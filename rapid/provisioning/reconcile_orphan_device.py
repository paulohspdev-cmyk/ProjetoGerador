#!/usr/bin/env python3
"""Reconcilia cadastro com rapid_device_num órfão (FAB-0097 R3; caso G-169 do FAB-0098).

Situação: o gerador foi deprovisionado (Device fora do Rapid, binding arquivado em
rapid-retired-bindings.json), mas o cadastro manteve ``rapid_device_num``. A retirada oficial
(painel/deprovision) recusa corretamente esse estado. Este comando só limpa o vínculo quando o
estado é comprovadamente órfão.

Padrão: SOMENTE LEITURA (dry-run). Mostra cada checagem e o que faria.
``--confirm --expect-device N`` (root): limpa ``rapid_device_num`` deste gerador, numa transação
que reconfirma o valor, com auditoria na mesma transação.

Checagens (todas precisam passar):
1. o gerador existe e tem rapid_device_num = N (> 0);
2. nenhum binding ATIVO pertence ao gerador nem usa o Device N;
3. o Device N não existe no ScadaCommConfig.xml (nenhuma Line) nem no device.dat;
4. existe binding RETIRADO do mesmo gerador com o mesmo Device N (rastreabilidade);
5. nenhum canal do cnl.dat ligado ao Device N está ativo;
6. nenhum OUTRO cadastro usa o Device N.

Nunca escreve no Rapid, em bindings, na bridge, em portas ou em outro gerador. Geradores que
compartilham a porta são apenas listados (informativo).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

BASE = Path(os.environ.get("RC_PROJECT_ROOT", "/opt/rc-geradores"))
sys.path.insert(0, str(BASE / "backend"))
sys.path.insert(0, str(BASE / "rapid/provisioning"))

from app import db  # noqa: E402
from app.binding_store import BindingStoreError, load_runtime_bindings  # noqa: E402
import deprovision_generator as dg  # noqa: E402
from rapid_dat import read_table  # noqa: E402

ACTOR = "rapid-provisioner"
ACTION = "reconcile_orphan_device"


def _check(checks: list[dict], name: str, ok: bool, detail: str) -> bool:
    checks.append({"check": name, "ok": bool(ok), "detail": detail})
    return bool(ok)


def _xml_devices(cfg: Path) -> dict[int, int]:
    """Device -> Line no ScadaCommConfig.xml (todas as Lines, ativas ou não)."""
    root = ET.parse(cfg).getroot()
    found: dict[int, int] = {}
    for line in root.iter("Line"):
        for device in line.iter("Device"):
            try:
                found[int(device.get("number") or 0)] = int(line.get("number") or 0)
            except ValueError:
                continue
    return found


def inspect(generator_id: str) -> dict:
    """Somente leitura: avalia todas as checagens e devolve o relatório."""
    db.init_db()
    checks: list[dict] = []
    report = {"generatorId": generator_id, "checks": checks, "eligible": False}
    generator = db.get_generator(generator_id)
    if not _check(checks, "gerador_existe", generator is not None, generator_id):
        return report
    device = int(generator.get("rapid_device_num") or 0)
    report.update(tag=generator.get("tag"), deviceNum=device, listenPort=generator.get("listen_port"),
                  modbusUnit=generator.get("modbus_unit"))
    if not _check(checks, "device_no_cadastro", device > 0, f"rapid_device_num={device or 'vazio'}"):
        return report

    try:
        active = load_runtime_bindings(dg.RUNTIME_BINDINGS)
    except BindingStoreError as exc:
        _check(checks, "bindings_ativos_legiveis", False, str(exc))
        return report
    own = [b for b in active if str(b.get("generator_id") or "") == generator_id]
    same_device = [b for b in active if int(b.get("rapid_device_num") or 0) == device]
    _check(checks, "sem_binding_ativo", not own and not same_device,
           f"do gerador={len(own)}; com Device {device}={[b.get('generator_id') or b.get('tag') for b in same_device]}")

    for path in (dg.CFG, dg.DAT / "device.dat", dg.DAT / "cnl.dat"):
        if not path.exists():
            _check(checks, "arquivos_rapid_presentes", False, f"ausente: {path}")
            return report
    in_xml = _xml_devices(dg.CFG)
    _, device_rows = read_table(str(dg.DAT / "device.dat"))
    in_dat = [row for row in device_rows if int(row.get("DeviceNum") or 0) == device]
    _check(checks, "device_fora_do_rapid", device not in in_xml and not in_dat,
           f"XML={'Line ' + str(in_xml[device]) if device in in_xml else 'ausente'}; "
           f"device.dat={'presente' if in_dat else 'ausente'}")

    try:
        retired = dg._load_retired()
    except ValueError as exc:
        _check(checks, "binding_retirado", False, str(exc))
        retired = []
    else:
        matches = [
            b for b in retired
            if str(b.get("generator_id") or "") == generator_id and int(b.get("rapid_device_num") or 0) == device
        ]
        _check(checks, "binding_retirado", bool(matches),
               f"{len(matches)} binding(s) retirado(s) do gerador com Device {device}"
               + (f" (Line {matches[-1].get('rapid_line_num')})" if matches else ""))

    _, cnl_rows = read_table(str(dg.DAT / "cnl.dat"))
    device_cnls = [row for row in cnl_rows if int(row.get("DeviceNum") or 0) == device]
    active_cnls = [int(row.get("CnlNum") or 0) for row in device_cnls if row.get("Active")]
    _check(checks, "canais_inativos", not active_cnls,
           f"{len(device_cnls)} canal(is) do Device {device}; ativos: {active_cnls[:20] or 'nenhum'}")

    others = [g for g in db.list_generators() if g["id"] != generator_id]
    same_num = [g["tag"] for g in others if int(g.get("rapid_device_num") or 0) == device]
    _check(checks, "device_exclusivo_do_cadastro", not same_num, f"outros cadastros com Device {device}: {same_num or 'nenhum'}")
    port = int(generator.get("listen_port") or 0)
    report["sharedPort"] = [
        {"tag": g["tag"], "modbusUnit": g.get("modbus_unit")}
        for g in others
        if port and g.get("transport") == generator.get("transport") and int(g.get("listen_port") or 0) == port
    ]
    report["eligible"] = all(item["ok"] for item in checks)
    return report


def clear(generator_id: str, expect_device: int) -> dict:
    """Limpa rapid_device_num do gerador se, e somente se, inspect() aprovar tudo."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise PermissionError("--confirm exige root (mesmo contexto do provisionador)")
    report = inspect(generator_id)
    if not report["eligible"]:
        raise ValueError("Reconciliação recusada: " + "; ".join(
            f"{c['check']}: {c['detail']}" for c in report["checks"] if not c["ok"]))
    device = int(report["deviceNum"])
    if device != int(expect_device):
        raise ValueError(f"--expect-device {expect_device} não confere com o cadastro (Device {device})")
    now = int(time.time())
    detail = json.dumps(
        {"rapid_device_num": [device, None], "checks": [c["check"] for c in report["checks"]],
         "sharedPortUntouched": report["sharedPort"]},
        ensure_ascii=False, separators=(",", ":"),
    )
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Reconfirma dentro da transação: só limpa se ainda é exatamente o valor inspecionado.
        cur = conn.execute(
            "UPDATE generators SET rapid_device_num=NULL, updated_at=? WHERE id=? AND rapid_device_num=?",
            (now, generator_id, device),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Cadastro mudou durante a reconciliação; nada foi alterado")
        conn.execute(
            "INSERT INTO audit_log(created_at, actor, action, entity_type, entity_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (now, ACTOR, ACTION, "generator", generator_id, detail),
        )
    return {**report, "cleared": True, "deviceNumBefore": device}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("generator_id")
    parser.add_argument("--confirm", action="store_true", help="limpa o vínculo (padrão: somente leitura)")
    parser.add_argument("--expect-device", type=int, help="obrigatório com --confirm: Device esperado")
    args = parser.parse_args(argv)
    try:
        if args.confirm:
            if args.expect_device is None:
                raise ValueError("--confirm exige --expect-device N")
            result = clear(args.generator_id, args.expect_device)
        else:
            result = {**inspect(args.generator_id), "dryRun": True}
    except Exception as exc:  # noqa: BLE001 - saída JSON e código de erro
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0 if result.get("eligible") else 1


if __name__ == "__main__":
    raise SystemExit(main())
