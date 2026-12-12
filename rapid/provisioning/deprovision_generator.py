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
import provision_generator as _pg  # noqa: E402
import rollback_journal  # noqa: E402
from provision_generator import (  # noqa: E402
    _backup,
    _find_line,
    _confirm_services,
    _db_entry,
    generator_rapid_device_matches,
    _save_bindings,
    restore_generator_rapid_device,
    resume_interrupted_rollback,
)
from rapid_apply import xml_bytes  # noqa: E402
from rapid_dat import _atomic_replace  # noqa: E402
from service_guard import (  # noqa: E402
    TerminatedBySignal,
    ensure_stopped_for_mutation,
    install_signal_handlers as _install_signal_handlers,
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


def install_signal_handlers() -> None:
    """FAB-0109 M7: SIGTERM/SIGHUP/SIGINT viram TerminatedBySignal (service_guard, compartilhado)."""
    _install_signal_handlers("retirada")


def _clear_generator_rapid_device(generator_id: str) -> None:
    now = int(time.time())
    with db.connect() as conn:
        conn.execute("UPDATE generators SET rapid_device_num=NULL, updated_at=? WHERE id=?", (now, generator_id))


def deprovision(generator_id: str, restart: bool = True) -> dict:
    if os.geteuid() != 0:
        raise PermissionError("Deprovisionamento do Rapid SCADA exige root")
    db.init_db()
    resume_interrupted_rollback()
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
    original_error: BaseException | None = None
    rollback_error: BaseException | None = None
    changes: list[str] = []
    restore_targets = [
        ("commline.dat", DAT / "commline.dat"),
        ("device.dat", DAT / "device.dat"),
        ("cnl.dat", DAT / "cnl.dat"),
        ("ScadaCommConfig.xml", CFG),
        (RUNTIME_BINDINGS.name, RUNTIME_BINDINGS),
        (RETIRED_BINDINGS.name, RETIRED_BINDINGS),
    ]
    # FAB-0115 (Q01 rev 86): journal ANTES de parar/escrever; um SIGKILL no meio é retomado.
    rollback_journal.begin(
        _pg.STATE, operation="deprovision", generator_id=generator["id"], backup=backup, restore=restore_targets,
        delete=[p for p, existed in ((RUNTIME_BINDINGS, runtime_existed), (RETIRED_BINDINGS, retired_existed))
                if not existed],
        db_restore=_db_entry(generator),
    )

    try:
        if restart:
            service_state = stop_for_mutation()
            rollback_journal.note_service_state(_pg.STATE, service_state)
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

        _atomic_replace(str(CFG), xml_bytes(tree))  # atômico: um corte não deixa XML pela metade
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
        rollback_journal.commit(_pg.STATE)  # consolidado: um corte daqui em diante só religa serviços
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
        original_error = exc
        try:
            # Q01 rev 90: pelo journal (estrito: backup ausente de alvo que existia = falha). Os retirados
            # que não existiam constam como "não existia" e são apagados.
            rollback_journal.apply_rollback(rollback_journal.load(_pg.STATE))
            restore_generator_rapid_device(_db_entry(generator))  # o clear do banco pode já ter ocorrido
        except Exception as rb_exc:  # noqa: BLE001 - vira RollbackIncomplete no finally, journal mantido
            rollback_error = rb_exc
        raise
    finally:
        reload_error: BaseException | None = None
        if restart and service_state is not None:
            try:
                try:
                    restore_after_mutation(service_state, no_block=terminated)
                except TerminatedBySignal:
                    # Sinal durante a restauração normal: só enfileira, sem esperar; o journal fica.
                    terminated = mutation_failed = True
                    restore_after_mutation(service_state, no_block=True)
                    raise
                if terminated:
                    reload_error = RuntimeError("serviços só enfileirados para religar (sinal); não confirmado")
                else:
                    _confirm_services(service_state)
            except TerminatedBySignal:
                raise
            except Exception as restore_exc:  # noqa: BLE001 - religar que falha nunca é engolido
                reload_error = restore_exc
        # Q01 rev 89/90: qualquer exceção ou verificação negativa no rollback/religar = journal fica.
        if mutation_failed:
            if rollback_error is not None and reload_error is not None:
                combined: BaseException | None = RuntimeError(f"{rollback_error}; {reload_error}")
            else:
                combined = rollback_error or reload_error
            rollback_journal.finish_after_rollback(
                _pg.STATE, check_db=generator_rapid_device_matches, error=combined, original=original_error
            )
        elif reload_error is not None:
            raise RuntimeError(
                f"retirada consolidada, mas os serviços não confirmaram ({reload_error}); journal mantido em "
                f"{rollback_journal.journal_path(_pg.STATE)} para a próxima operação religar"
            ) from reload_error
        else:
            rollback_journal.finish(_pg.STATE)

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
