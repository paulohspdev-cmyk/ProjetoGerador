#!/usr/bin/env python3
"""Retira um gerador da configuração ativa do Rapid SCADA com preservação histórica.

O deprovisionamento é deliberadamente conservador:
- exige root e um cadastro de gerador existente;
- faz backup antes de qualquer alteração;
- desativa canais no cnl.dat, mas NÃO os apaga nem renumera;
- remove apenas o Device ativo e a Line se ela ficar sem Devices;
- arquiva o binding retirado para rastreabilidade;
- possui rollback dos arquivos alterados;
- não envia nenhum comando industrial ao controlador.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

BASE = Path(os.environ.get("RC_PROJECT_ROOT", "/opt/rc-geradores"))
SCADA = Path("/opt/scada")
DAT = SCADA / "BaseDAT"
CFG = SCADA / "ScadaComm/Config/ScadaCommConfig.xml"
RUNTIME_BINDINGS = Path(os.environ.get("RC_RAPID_BINDINGS", "/var/lib/rc-geradores/rapid-bindings.json"))
RETIRED_BINDINGS = Path(os.environ.get("RC_RAPID_RETIRED_BINDINGS", "/var/lib/rc-geradores/rapid-retired-bindings.json"))

sys.path.insert(0, str(BASE / "backend"))
sys.path.insert(0, str(BASE / "rapid/provisioning"))

from app import db  # noqa: E402
from app.binding_store import BindingStoreError, load_runtime_bindings  # noqa: E402
from rapid_dat import delete_row, read_table, update_row  # noqa: E402
from provision_generator import (  # noqa: E402
    _backup,
    _find_line,
    _restore_backup,
    _save_bindings,
)
from service_guard import (  # noqa: E402
    ensure_stopped_for_mutation,
    restore_after_mutation,
    stop_for_mutation,
)


def _load_retired() -> list[dict]:
    if not RETIRED_BINDINGS.exists():
        return []
    try:
        value = json.loads(RETIRED_BINDINGS.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Arquivo de bindings retirados está corrompido: {RETIRED_BINDINGS}: {exc}") from exc
    if not isinstance(value, list):
        raise ValueError(f"Arquivo de bindings retirados deve conter uma lista JSON: {RETIRED_BINDINGS}")
    if not all(isinstance(item, dict) for item in value):
        raise ValueError(f"Arquivo de bindings retirados contém entrada inválida: {RETIRED_BINDINGS}")
    return value


def _save_retired(items: list[dict]) -> None:
    RETIRED_BINDINGS.parent.mkdir(parents=True, exist_ok=True)
    tmp = RETIRED_BINDINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with tmp.open("rb") as fh:
        os.fsync(fh.fileno())
    os.replace(tmp, RETIRED_BINDINGS)


def _all_bound_channels(binding: dict) -> dict[str, dict]:
    values: dict[str, dict] = {}
    for source in (binding.get("channels") or {}, binding.get("orphaned_channels") or {}):
        if not isinstance(source, dict):
            continue
        for key, cfg in source.items():
            if isinstance(cfg, dict) and int(cfg.get("cnl") or 0) > 0:
                values[str(key)] = cfg
    return values


class TerminatedBySignal(RuntimeError):
    """FAB-0109 M7: SIGTERM/SIGHUP/SIGINT viram exceção para o rollback e o finally rodarem."""


def _raise_on_signal(signum, _frame):
    # A limpeza (rollback + religar o Rapid) não pode ser interrompida por um 2º sinal.
    for sig in _HANDLED_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    raise TerminatedBySignal(f"retirada interrompida pelo sinal {signum}")


_HANDLED_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGHUP", "SIGINT") if hasattr(signal, name)
)


def install_signal_handlers() -> None:
    """O provision_service manda SIGTERM ao grupo no prazo (90 s) e SIGKILL 5 s depois.

    Com o tratamento padrão o processo morria sem except/finally: BaseDAT meio alterado e
    scadaserver6/scadacomm6 parados até intervenção.
    """
    for sig in _HANDLED_SIGNALS:
        signal.signal(sig, _raise_on_signal)


def _clear_generator_rapid_device(generator_id: str) -> None:
    now = int(time.time())
    with db.connect() as conn:
        conn.execute("UPDATE generators SET rapid_device_num=NULL, updated_at=? WHERE id=?", (now, generator_id))


def deprovision(generator_id: str, restart: bool = True) -> dict:
    if os.geteuid() != 0:
        raise PermissionError("Deprovisionamento do Rapid SCADA exige root")
    db.init_db()
    generator = db.get_generator(generator_id)
    if not generator:
        raise ValueError("Gerador não encontrado")

    try:
        bindings = load_runtime_bindings(RUNTIME_BINDINGS)
    except BindingStoreError as exc:
        raise ValueError(
            "Deprovisionamento bloqueado: estado dos bindings Rapid não é confiável. "
            "Corrija/reconcilie os bindings antes de retirar qualquer equipamento."
        ) from exc

    binding = next((item for item in bindings if str(item.get("generator_id") or "") == generator["id"]), None)
    if not binding:
        if int(generator.get("rapid_device_num") or 0) > 0:
            raise ValueError(
                "Deprovisionamento bloqueado: o cadastro ainda possui Rapid Device, mas o binding ativo está ausente. "
                "Reconcilie o estado industrial antes da retirada para não deixar configuração órfã."
            )
        return {"ok": True, "existing": False, "deprovisioned": False, "reason": "binding ativo inexistente"}

    line_num = int(binding.get("rapid_line_num") or 0)
    device_num = int(binding.get("rapid_device_num") or 0)
    if line_num <= 0 or device_num <= 0:
        raise ValueError("Binding ativo possui identidade Rapid inválida")

    required = [DAT / "commline.dat", DAT / "device.dat", DAT / "cnl.dat", CFG]
    for path in required:
        if not path.exists():
            raise FileNotFoundError(path)

    retired_existed = RETIRED_BINDINGS.exists()
    runtime_existed = RUNTIME_BINDINGS.exists()
    backup = _backup([*required, RUNTIME_BINDINGS, RETIRED_BINDINGS])
    service_state: dict[str, bool] | None = None
    mutation_failed = False
    terminated = False
    changes: list[str] = []

    try:
        if restart:
            service_state = stop_for_mutation()
        else:
            ensure_stopped_for_mutation()

        for key, cfg in _all_bound_channels(binding).items():
            cnl = int(cfg.get("cnl") or 0)
            _, channel_rows = read_table(str(DAT / "cnl.dat"))
            row = next((item for item in channel_rows if int(item.get("CnlNum") or 0) == cnl), None)
            if row is None:
                changes.append(f"channel.absent:{key}@{cnl}")
                continue
            if int(row.get("DeviceNum") or 0) not in {0, device_num}:
                raise ValueError(
                    f"CnlNum {cnl} de {key} pertence ao Device {row.get('DeviceNum')}, esperado {device_num}; "
                    "deprovisionamento bloqueado para evitar afetar outro gerador"
                )
            result = update_row(str(DAT / "cnl.dat"), "CnlNum", cnl, {"Active": False})
            if result["status"] == "updated":
                changes.append(f"channel.disabled:{key}@{cnl}")

        tree = ET.parse(CFG)
        root = tree.getroot()
        line = _find_line(root, line_num)
        line_removed = False
        if line is not None:
            polling = line.find("DevicePolling")
            if polling is not None:
                for dev in list(polling.findall("Device")):
                    if int(dev.get("number") or 0) == device_num:
                        polling.remove(dev)
                        changes.append(f"xml.device.removed:{device_num}")
                if not polling.findall("Device"):
                    lines = root.find("Lines")
                    if lines is not None:
                        lines.remove(line)
                        line_removed = True
                        changes.append(f"xml.line.removed:{line_num}")

        device_result = delete_row(str(DAT / "device.dat"), "DeviceNum", device_num)
        if device_result["status"] == "deleted":
            changes.append(f"device.dat.removed:{device_num}")

        if line_removed:
            line_result = delete_row(str(DAT / "commline.dat"), "CommLineNum", line_num)
            if line_result["status"] == "deleted":
                changes.append(f"commline.dat.removed:{line_num}")

        ET.indent(tree, space="  ")
        tree.write(CFG, encoding="utf-8", xml_declaration=True)
        ET.parse(CFG)
        read_table(str(DAT / "commline.dat"))
        read_table(str(DAT / "device.dat"))
        read_table(str(DAT / "cnl.dat"))

        active = [item for item in bindings if item is not binding]
        retired = _load_retired()
        archived = {
            **binding,
            "retired_at": int(time.time()),
            "retired_reason": "operator_deprovision",
            "retired_channels_preserved": True,
        }
        retired.append(archived)
        _save_bindings(active)
        _save_retired(retired)
        _clear_generator_rapid_device(generator["id"])
        db.add_audit(
            "rapid-provisioner",
            "deprovision",
            "generator",
            generator["id"],
            f"line={line_num};device={device_num};channels_preserved=true;backup={backup}",
        )
    except Exception as exc:
        mutation_failed = True
        terminated = isinstance(exc, TerminatedBySignal)
        _restore_backup(
            backup,
            [
                ("commline.dat", DAT / "commline.dat"),
                ("device.dat", DAT / "device.dat"),
                ("cnl.dat", DAT / "cnl.dat"),
                ("ScadaCommConfig.xml", CFG),
                (RUNTIME_BINDINGS.name, RUNTIME_BINDINGS),
                (RETIRED_BINDINGS.name, RETIRED_BINDINGS),
            ],
            runtime_existed,
            True,
            CFG,
        )
        if not retired_existed:
            RETIRED_BINDINGS.unlink(missing_ok=True)
        raise
    finally:
        if restart and service_state is not None:
            try:
                try:
                    restore_after_mutation(service_state, no_block=terminated)
                except TerminatedBySignal:
                    # Sinal durante a restauração normal: só enfileira, sem esperar.
                    terminated = mutation_failed = True
                    restore_after_mutation(service_state, no_block=True)
                    raise
            except TerminatedBySignal:
                raise
            except Exception as restore_exc:
                if not mutation_failed:
                    raise
                print(
                    json.dumps(
                        {"warning": "falha ao restaurar serviços após rollback", "error": str(restore_exc)},
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )

    return {
        "ok": True,
        "existing": True,
        "deprovisioned": True,
        "changes": changes,
        "retiredBinding": str(RETIRED_BINDINGS),
        "backup": str(backup),
        "historyPreserved": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("generator_id")
    parser.add_argument("--no-restart", action="store_true")
    args = parser.parse_args()
    install_signal_handlers()
    print(json.dumps(deprovision(args.generator_id, restart=not args.no_restart), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        from rapid_lock import rapid_mutation_lock  # FAB-0115 (5): mesmo lock da remoção de órfão

        with rapid_mutation_lock("retirada"):
            main()
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2)
