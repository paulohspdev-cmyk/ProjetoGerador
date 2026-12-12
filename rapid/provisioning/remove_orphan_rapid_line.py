#!/usr/bin/env python3
"""Remove uma Line/Device ÓRFÃO específico do ScadaComm e do BaseDAT (FAB-0115 item 5).

Caso (FAB-0113 seção 6): a provisão do G-114 cortada pelo prazo às 23:52:53 deixou a Line 120
"RC G-114" (TcpPort 25032) com o Device 226 (numAddress 11) no ScadaCommConfig.xml e no BaseDAT,
fora de qualquer binding; o Rapid seguiu lendo FC03 do Unit 11 na 15032. A retirada oficial
(deprovision_generator) trabalha por generator_id e mexeria na Line 121, que é a válida; edição
manual do XML/BaseDAT é proibida.

Padrão: SOMENTE LEITURA (dry-run). Mostra cada checagem e o que faria.
``--confirm --expect-line N --expect-device M`` (root): remove o Device M (XML e device.dat),
desativa os canais dele no cnl.dat (histórico preservado, como a retirada) e remove a Line N
só se ela ficar sem Devices. Escrita atômica com o Rapid rodando, reinício mínimo do escopo que
mudou, backup antes e rollback em qualquer falha ou sinal; auditoria. Toda a remoção roda sob
o MESMO lock de arquivo da provisão e da retirada (rapid_lock); as checagens são REFEITAS dentro
dele, então uma provisão concorrente que torne a Line válida faz a remoção recusar.

Recusa (nada é alterado) se qualquer checagem falhar:
1. arquivos do Rapid presentes e bindings ativos legíveis;
2. a Line N existe (XML ou commline.dat) e o Device M está nela (XML ou device.dat), e não em
   outra Line;
3. nenhum binding ATIVO usa a Line N nem o Device M;
4. nenhum cadastro de gerador tem rapid_device_num = M;
5. nenhum canal do Device M é usado por binding ativo.
Bindings retirados que citem a Line/Device são só listados (informativo). Nunca escreve em
bindings, na bridge, em portas ou em cadastros de gerador.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

BASE = Path(os.environ.get("RC_PROJECT_ROOT", "/opt/rc-geradores"))
sys.path.insert(0, str(BASE / "backend"))
sys.path.insert(0, str(BASE / "rapid/provisioning"))

from app import db  # noqa: E402
from app.binding_store import BindingStoreError, load_runtime_bindings  # noqa: E402
import deprovision_generator as dg  # noqa: E402
from provision_generator import _backup  # noqa: E402
from rapid_apply import apply_with_minimal_restart, restore_file, write_xml_if_changed  # noqa: E402
from rapid_dat import delete_row, read_table, update_row  # noqa: E402
from rapid_lock import rapid_mutation_lock  # noqa: E402

ACTOR = "rapid-provisioner"
ACTION = "remove_orphan_rapid_line"


def _check(checks: list[dict], name: str, ok: bool, detail: str) -> bool:
    checks.append({"check": name, "ok": bool(ok), "detail": detail})
    return bool(ok)


def _xml_lines(cfg: Path) -> dict[int, dict]:
    root = ET.parse(cfg).getroot()
    lines: dict[int, dict] = {}
    for line in root.iter("Line"):
        try:
            number = int(line.get("number") or 0)
        except ValueError:
            continue
        options = {}
        channel = line.find("Channel")
        if channel is not None:
            options = {opt.get("name") or "": opt.get("value") for opt in channel.findall("Option")}
        devices = []
        for device in line.iter("Device"):
            try:
                devices.append({"number": int(device.get("number") or 0), "name": device.get("name"),
                                "numAddress": device.get("numAddress")})
            except ValueError:
                continue
        lines[number] = {"name": line.get("name"), "tcpPort": options.get("TcpPort"), "devices": devices}
    return lines


def inspect(line_num: int, device_num: int) -> dict:
    """Somente leitura: avalia todas as checagens e devolve o relatório."""
    db.init_db()
    checks: list[dict] = []
    report = {"line": line_num, "device": device_num, "checks": checks, "eligible": False}
    for path in (dg.CFG, dg.DAT / "commline.dat", dg.DAT / "device.dat", dg.DAT / "cnl.dat"):
        if not path.exists():
            _check(checks, "arquivos_rapid_presentes", False, f"ausente: {path}")
            return report
    try:
        active = load_runtime_bindings(dg.RUNTIME_BINDINGS)
    except BindingStoreError as exc:
        _check(checks, "bindings_ativos_legiveis", False, str(exc))
        return report

    xml = _xml_lines(dg.CFG)
    _, line_rows = read_table(str(dg.DAT / "commline.dat"))
    _, device_rows = read_table(str(dg.DAT / "device.dat"))
    _, cnl_rows = read_table(str(dg.DAT / "cnl.dat"))
    line_in_dat = next((r for r in line_rows if int(r.get("CommLineNum") or 0) == line_num), None)
    line_xml = xml.get(line_num)
    report["lineInfo"] = {"xml": line_xml, "commlineDat": bool(line_in_dat),
                          "name": (line_xml or {}).get("name") or (line_in_dat or {}).get("Name")}
    _check(checks, "line_existe", line_xml is not None or line_in_dat is not None,
           f"XML={'presente' if line_xml else 'ausente'}; commline.dat={'presente' if line_in_dat else 'ausente'}")

    device_row = next((r for r in device_rows if int(r.get("DeviceNum") or 0) == device_num), None)
    xml_homes = [n for n, info in xml.items() if any(d["number"] == device_num for d in info["devices"])]
    in_line_xml = line_num in xml_homes
    dat_line = int(device_row.get("CommLineNum") or 0) if device_row else None
    elsewhere = [n for n in xml_homes if n != line_num] + (
        [dat_line] if device_row and dat_line not in (None, 0, line_num) else [])
    _check(checks, "device_na_line", (in_line_xml or (device_row is not None and dat_line == line_num)) and not elsewhere,
           f"XML na Line {line_num}={'sim' if in_line_xml else 'não'}; device.dat CommLineNum="
           f"{dat_line if device_row else 'ausente'}; em outra Line={elsewhere or 'não'}")

    users = [b.get("tag") or b.get("generator_id") for b in active
             if int(b.get("rapid_line_num") or 0) == line_num or int(b.get("rapid_device_num") or 0) == device_num]
    _check(checks, "sem_binding_ativo", not users, f"bindings ativos com a Line/Device: {users or 'nenhum'}")

    registered = [g["tag"] for g in db.list_generators() if int(g.get("rapid_device_num") or 0) == device_num]
    _check(checks, "sem_cadastro", not registered, f"cadastros com Device {device_num}: {registered or 'nenhum'}")

    bound_cnls = {int((cfg or {}).get("cnl") or 0) for b in active for cfg in (b.get("channels") or {}).values()}
    device_cnls = [int(r.get("CnlNum") or 0) for r in cnl_rows if int(r.get("DeviceNum") or 0) == device_num]
    shared = sorted(set(device_cnls) & bound_cnls)
    _check(checks, "canais_fora_de_binding", not shared,
           f"{len(device_cnls)} canal(is) do Device {device_num}; usados por binding ativo: {shared or 'nenhum'}")
    report["channels"] = {"total": len(device_cnls),
                          "active": [int(r.get("CnlNum") or 0) for r in cnl_rows
                                     if int(r.get("DeviceNum") or 0) == device_num and r.get("Active")]}

    others_xml = [d["number"] for d in (line_xml or {}).get("devices", []) if d["number"] != device_num]
    others_dat = [int(r.get("DeviceNum") or 0) for r in device_rows
                  if int(r.get("CommLineNum") or 0) == line_num and int(r.get("DeviceNum") or 0) != device_num]
    report["otherDevicesOnLine"] = sorted(set(others_xml + others_dat))
    report["lineWillBeRemoved"] = not report["otherDevicesOnLine"]
    try:
        retired = dg._load_retired()
    except ValueError:
        retired = []
    report["retiredMentions"] = [
        {"tag": b.get("tag"), "line": b.get("rapid_line_num"), "device": b.get("rapid_device_num")}
        for b in retired
        if int(b.get("rapid_line_num") or 0) == line_num or int(b.get("rapid_device_num") or 0) == device_num
    ]
    report["eligible"] = all(item["ok"] for item in checks)
    return report


def _refuse_unless_eligible(report: dict, when: str) -> None:
    if not report["eligible"]:
        raise ValueError(f"Remoção recusada ({when}): " + "; ".join(
            f"{c['check']}: {c['detail']}" for c in report["checks"] if not c["ok"]))


def remove(line_num: int, device_num: int) -> dict:
    """Remove o Device (e a Line, se vazia) se, e somente se, inspect() aprovar tudo DENTRO do lock."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise PermissionError("--confirm exige root (mesmo contexto do provisionador)")
    _refuse_unless_eligible(inspect(line_num, device_num), "antes do lock")  # recusa cedo, sem esperar
    with rapid_mutation_lock("remoção de órfão"):
        # Q01 rev 86: revalida binding/Line/Device com o lock; só então apaga.
        report = inspect(line_num, device_num)
        _refuse_unless_eligible(report, "revalidação sob o lock")
        return {**_remove_locked(line_num, device_num, report), "revalidatedUnderLock": True}


def _remove_locked(line_num: int, device_num: int, report: dict) -> dict:
    files = [dg.DAT / "commline.dat", dg.DAT / "device.dat", dg.DAT / "cnl.dat", dg.CFG]
    backup = _backup(files)

    def restore() -> None:
        for path in files:
            source = backup / path.name
            if source.exists():
                restore_file(source, path)

    changes: list[str] = []
    try:
        tree = ET.parse(dg.CFG)
        root = tree.getroot()
        line_removed = False
        for line in list(root.iter("Line")):
            if int(line.get("number") or 0) != line_num:
                continue
            for polling in line.iter("DevicePolling"):
                for dev in list(polling.findall("Device")):
                    if int(dev.get("number") or 0) == device_num:
                        polling.remove(dev)
                        changes.append(f"xml.device.removed:{device_num}")
            if not any(True for _ in line.iter("Device")):
                lines = root.find("Lines")
                if lines is not None and line in list(lines):
                    lines.remove(line)
                    line_removed = True
                    changes.append(f"xml.line.removed:{line_num}")
        _, cnl_rows = read_table(str(dg.DAT / "cnl.dat"))
        for row in cnl_rows:
            if int(row.get("DeviceNum") or 0) == device_num and row.get("Active"):
                update_row(str(dg.DAT / "cnl.dat"), "CnlNum", int(row["CnlNum"]), {"Active": False})
                changes.append(f"channel.disabled:{row['CnlNum']}")
        if delete_row(str(dg.DAT / "device.dat"), "DeviceNum", device_num)["status"] == "deleted":
            changes.append(f"device.dat.removed:{device_num}")
        if report["lineWillBeRemoved"]:
            if delete_row(str(dg.DAT / "commline.dat"), "CommLineNum", line_num)["status"] == "deleted":
                changes.append(f"commline.dat.removed:{line_num}")
                line_removed = True
        write_xml_if_changed(tree, dg.CFG)
        ET.parse(dg.CFG)
        for path in files[:3]:
            read_table(str(path))
        applied = apply_with_minimal_restart(
            generator_id=f"rapid-line-{line_num}", operation=ACTION, backup=backup,
            dat_files=files[:3], comm_files=[dg.CFG], restore=restore,
        )
        db.add_audit(
            ACTOR, ACTION, "rapid_line", str(line_num),
            json.dumps({"line": line_num, "device": device_num, "lineRemoved": line_removed,
                        "changes": changes, "backup": str(backup), "restart": applied},
                       ensure_ascii=False, separators=(",", ":")),
        )
    except BaseException:
        restore()
        raise
    return {**report, "removed": True, "changes": changes, "backup": str(backup), "restart": applied}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--line", type=int, required=True, help="Line órfã do ScadaComm")
    parser.add_argument("--device", type=int, required=True, help="Device órfão nessa Line")
    parser.add_argument("--confirm", action="store_true", help="remove (padrão: somente leitura)")
    parser.add_argument("--expect-line", type=int, help="obrigatório com --confirm: repete a Line")
    parser.add_argument("--expect-device", type=int, help="obrigatório com --confirm: repete o Device")
    args = parser.parse_args(argv)
    try:
        if args.confirm:
            if args.expect_line != args.line or args.expect_device != args.device:
                raise ValueError("--confirm exige --expect-line/--expect-device iguais a --line/--device")
            dg.install_signal_handlers()  # SIGTERM vira rollback (arquivos do backup)
            result = remove(args.line, args.device)
        else:
            result = {**inspect(args.line, args.device), "dryRun": True}
    except BaseException as exc:  # noqa: BLE001 - saída JSON e código de erro
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0 if result.get("eligible") else 1


if __name__ == "__main__":
    raise SystemExit(main())
