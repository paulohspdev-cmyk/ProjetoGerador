"""Linha de comando administrativa (root), sem sessão web (FAB-0110).

    python -m app.cli generator remap --id <gerador|tag> --port <p> --unit <u> --reason <texto>
                                      [--dry-run (padrão) | --confirm] [--timeout 300]
    python -m app.cli generator remap --revert <id_da_auditoria> --reason <texto> [--confirm]
    python -m app.cli generator provision --id <gerador|tag> --reason <texto> [--dry-run | --confirm]
    python -m app.cli generator rename-tag --id <id do gerador> --from <tag atual> --to <tag nova>
                                          --reason <texto> [--dry-run (padrão) | --confirm]
    python -m app.cli operation show <operationId>

O remapeamento NÃO tem caminho próprio: com ``--confirm`` ele enfileira a MESMA operação
"reconfigure" que a API (POST /api/generators/{id}/reconfigure) enfileira, executada pelo
lifecycle worker com as mesmas validações, a mesma auditoria e a mesma reprovisão incremental
do Rapid (retirada + provisionamento pelo serviço privilegiado, com rollback). Transporte, host
e habilitação ficam como estão; só porta TCP reversa e Unit mudam.

``generator provision`` (FAB-0115 item 4) enfileira a MESMA operação "provision" da API
(POST /api/generators/{id}/provision): lifecycle worker, uma operação ativa por gerador,
auditoria e provisionamento incremental do Rapid pelo serviço privilegiado (que restaura o
backup em falha). Caso: G-113 com cadastro 15031/Unit 12, rapid_device_num NULL e sem
Line/Device no Rapid depois do remap 1765.

``generator rename-tag`` (FAB-0133) troca só a tag do gerador e do asset, na mesma transação da API
(POST /api/generators/{id}/rename-tag). Não usa a fila nem o worker e não toca no Rapid: nada
reinicia. O ``--dry-run`` executa a transação e a desfaz. Desfazer é trocar ``--from`` e ``--to``.

Nenhum comando é enviado a geradores: este módulo não importa bridge nem control.

Segurança:
- exige root; carrega o ambiente de ``/etc/rc-geradores.env`` (parser sem shell) e troca para o
  dono do banco (o usuário do serviço) ANTES de abrir o SQLite, para não deixar arquivos do banco
  como root;
- ``--dry-run`` é o padrão: mostra o plano e roda as validações de cadastro sem gravar nada;
- ``--confirm`` exige ``--reason`` e o lifecycle worker vivo (heartbeat < 60 s);
- cada pedido grava a auditoria ``cli_remap`` (JSON com de/para/motivo/operação); o id dela é o
  argumento de ``--revert``, que só volta se o cadastro ainda estiver como o pedido deixou.

Saída: 0 ok; 2 uso; 64 validação; 65 reversão recusada; 69 worker indisponível; 70 operação
falhou; 75 operação ainda em andamento no prazo; 77 não é root.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

ENV_FILE = "/etc/rc-geradores.env"
HEARTBEAT_MAX_AGE = 60
EXIT_USAGE, EXIT_INVALID, EXIT_REVERT, EXIT_WORKER = 2, 64, 65, 69
EXIT_FAILED, EXIT_PENDING, EXIT_NOT_ROOT = 70, 75, 77


class CliError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def load_env_file(path: str) -> int:
    """KEY=VALUE sem shell (aspas simples/duplas externas removidas); não sobrescreve o ambiente."""
    file = Path(path)
    if not file.is_file():
        return 0
    loaded = 0
    for raw in file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not key.replace("_", "").isalnum() or key[0].isdigit():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded


def _db_file() -> Path:
    data_dir = Path(os.environ.get("RC_DATA_DIR", "/var/lib/rc-geradores"))
    return Path(os.environ.get("RC_DB_FILE", data_dir / "rc-geradores.db"))


def require_root_and_drop(geteuid=None) -> str:
    """Exige root e passa para o dono do banco. Devolve o nome de quem pediu (SUDO_USER)."""
    geteuid = geteuid or getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        raise CliError(EXIT_NOT_ROOT, "app.cli exige root (sudo); nada foi feito")
    requester = os.environ.get("SUDO_USER") or "root"
    db_file = _db_file()
    try:
        st = db_file.stat()
    except OSError as exc:
        raise CliError(EXIT_INVALID, f"banco não encontrado: {db_file} ({exc})") from exc
    if st.st_uid != 0:
        os.setgroups([])
        os.setgid(st.st_gid)
        os.setuid(st.st_uid)
    return requester


def _identity(generator: dict) -> dict:
    return {
        "transport": str(generator.get("transport") or "reverse_tcp"),
        "host": str(generator.get("host") or ""),
        "listen_port": int(generator.get("listen_port") or 0),
        "modbus_unit": int(generator.get("modbus_unit") or 1),
    }


def _fmt(identity: dict) -> str:
    return f"{identity['transport']}:{identity['listen_port']}/Unit {identity['modbus_unit']}"


def _print(out, payload: dict) -> None:
    out.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _validate(generator: dict, port: int, unit: int) -> dict:
    """As validações da API para este pedido, sem gravar. Devolve a identidade-alvo."""
    from fastapi import HTTPException
    from pydantic import ValidationError

    from . import db
    from .domain_routes import (
        GeneratorReconfigureRequest,
        _active_binding,
        _assert_industrial_state_consistent,
    )

    current = _identity(generator)
    if current["transport"] != "reverse_tcp":
        raise CliError(
            EXIT_INVALID,
            f"{generator['tag']} usa {current['transport']}; o remapeamento de porta/Unit pela CLI "
            "é só para TCP reverso (use o fluxo de reconfiguração da API)",
        )
    try:
        GeneratorReconfigureRequest(
            transport=current["transport"], ip=current["host"], listenPort=port, modbusUnit=unit,
            confirmation=f"RECONFIGURAR {generator['tag']}",
        )
    except ValidationError as exc:
        raise CliError(EXIT_INVALID, f"pedido inválido: {exc.errors()[0].get('msg')}") from exc
    if not 1 <= int(port) <= 65535:
        raise CliError(EXIT_INVALID, "Informe uma porta TCP válida")
    target = {**current, "listen_port": int(port), "modbus_unit": int(unit)}
    try:
        binding = _active_binding(generator["id"])
        _assert_industrial_state_consistent(generator, binding)
    except HTTPException as exc:
        raise CliError(EXIT_INVALID, str(exc.detail)) from exc
    prospective = {**generator, **target}
    try:
        db._validate_generator_network_identity(prospective)
        with db.connect() as conn:
            conn.execute("BEGIN")
            try:
                db._validate_domain_connection_conflicts(conn, prospective)
            finally:
                conn.rollback()
    except Exception as exc:  # noqa: BLE001 - toda recusa do cadastro vira erro de validação
        raise CliError(EXIT_INVALID, f"cadastro recusaria a mudança: {exc}") from exc
    return {"target": target, "provisioned": binding is not None}


def _worker_alive() -> tuple[bool, int | None]:
    from . import db

    with db.connect() as conn:
        row = conn.execute(
            "SELECT status,updated_at FROM worker_heartbeats WHERE name='lifecycle'"
        ).fetchone()
    if not row:
        return False, None
    age = int(time.time()) - int(row["updated_at"])
    return age <= HEARTBEAT_MAX_AGE and str(row["status"]) != "stopped", age


def _wait(operation_id: str, timeout: float, poll: float) -> dict:
    from . import platform_store

    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        operation = platform_store.get_lifecycle_operation(operation_id)
        if operation and operation["status"] in {"succeeded", "failed"}:
            return operation
        if time.monotonic() >= deadline:
            return operation or {"operationId": operation_id, "status": "unknown"}
        time.sleep(poll)


def _revert_target(audit_id: int, generator_hint: str | None) -> tuple[dict, dict]:
    from . import db

    with db.connect() as conn:
        row = conn.execute(
            "SELECT id,action,entity_type,entity_id,detail FROM audit_log WHERE id=?", (int(audit_id),)
        ).fetchone()
    if not row or row["action"] != "cli_remap" or row["entity_type"] != "generator":
        raise CliError(EXIT_REVERT, f"auditoria {audit_id} não é um pedido cli_remap de gerador")
    try:
        detail = json.loads(row["detail"])
        before, after = detail["from"], detail["to"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CliError(EXIT_REVERT, f"auditoria {audit_id} sem de/para legível") from exc
    generator = db.get_generator(str(row["entity_id"]))
    if not generator:
        raise CliError(EXIT_REVERT, f"gerador {row['entity_id']} não existe mais")
    if generator_hint and db.get_generator(generator_hint) != generator:
        raise CliError(EXIT_REVERT, f"--id {generator_hint} não é o gerador da auditoria {audit_id}")
    current = _identity(generator)
    if current != after:
        raise CliError(
            EXIT_REVERT,
            f"reversão recusada: {generator['tag']} está em {_fmt(current)}, não em {_fmt(after)} "
            f"(estado deixado pela auditoria {audit_id}); nada foi feito",
        )
    return generator, before


def remap(args, requester: str, out) -> int:
    from . import db, platform_store

    if args.revert is not None:
        generator, before = _revert_target(args.revert, args.id)
        port, unit = int(before["listen_port"]), int(before["modbus_unit"])
    else:
        if not args.id or args.port is None or args.unit is None:
            raise CliError(EXIT_USAGE, "informe --id, --port e --unit (ou --revert <id_da_auditoria>)")
        generator = db.get_generator(args.id)
        if not generator:
            raise CliError(EXIT_INVALID, f"gerador não encontrado: {args.id}")
        port, unit = int(args.port), int(args.unit)
    current = _identity(generator)
    checked = _validate(generator, port, unit)
    target = checked["target"]
    plan = {
        "generator": generator["id"], "tag": generator["tag"], "from": _fmt(current), "to": _fmt(target),
        "rapid": ("retirada + provisionamento incremental (serviço privilegiado)"
                  if checked["provisioned"] else "sem binding ativo: só cadastro"),
        "revertOf": args.revert, "mode": "confirm" if args.confirm else "dry-run",
    }
    if current == target:
        _print(out, {**plan, "result": "sem mudança"})
        return 0
    if not args.confirm:
        _print(out, {**plan, "result": "validações OK; nada gravado (use --confirm --reason ...)"})
        return 0
    reason = str(args.reason or "").strip()
    if len(reason) < 5:
        raise CliError(EXIT_USAGE, "--confirm exige --reason com ao menos 5 caracteres")
    alive, age = _worker_alive()
    if not alive:
        raise CliError(
            EXIT_WORKER,
            f"lifecycle worker sem heartbeat recente ({age if age is not None else 'nunca'} s); "
            "nada enfileirado",
        )
    actor = f"cli:{requester}"
    operation_id = f"cli-remap-{uuid.uuid4()}"
    payload = {
        "operationId": operation_id, "transport": target["transport"], "ip": target["host"],
        "listenPort": target["listen_port"], "modbusUnit": target["modbus_unit"], "enabled": None,
        "confirmation": f"RECONFIGURAR {generator['tag']}",
        # Q01 rev 63: compare-and-swap no worker (remap: estado validado; revert: estado
        # deixado pela auditoria). Mudou no meio do caminho = operação recusada, nada feito.
        "expectedIdentity": current,
    }
    audit_id = db.add_audit(
        actor, "cli_remap", "generator", generator["id"],
        json.dumps({"from": current, "to": target, "reason": reason, "operation": operation_id,
                    "revertOf": args.revert}, ensure_ascii=False, sort_keys=True),
    )
    try:
        platform_store.enqueue_lifecycle_operation(
            operation_id, generator["id"], "reconfigure", payload, actor, "administrador"
        )
    except ValueError as exc:
        db.add_audit(actor, "cli_remap_result", "generator", generator["id"],
                     f"auditoria={audit_id}; não enfileirado: {exc}")
        raise CliError(EXIT_INVALID, f"não enfileirado: {exc}") from exc
    db.add_audit(actor, "reconfigure_queued", "generator", generator["id"], f"operation={operation_id}")
    operation = _wait(operation_id, args.timeout, args.poll)
    status = operation.get("status")
    db.add_audit(actor, "cli_remap_result", "generator", generator["id"],
                 f"auditoria={audit_id}; operation={operation_id}; status={status}; "
                 f"erro={operation.get('error') or '-'}")
    _print(out, {**plan, "auditId": audit_id, "operation": operation,
                 "revert": f"python -m app.cli generator remap --revert {audit_id} --reason <texto> --confirm"})
    if status == "succeeded":
        return 0
    if status == "failed":
        return EXIT_FAILED
    return EXIT_PENDING


def _provision_checks(generator: dict) -> dict:
    """Validações do provisionamento sem gravar (as mesmas recusas do fluxo do worker/script)."""
    from fastapi import HTTPException

    from .domain_routes import _active_binding, _assert_industrial_state_consistent, pack_refusal
    from .rapid import load_bindings

    if not generator.get("enabled"):
        raise CliError(EXIT_INVALID, f"{generator['tag']} está desabilitado; provisionamento recusado")
    try:
        binding = _active_binding(generator["id"])
        _assert_industrial_state_consistent(generator, binding)
    except HTTPException as exc:
        raise CliError(EXIT_INVALID, str(exc.detail)) from exc
    if binding:
        return {"provisioned": True, "binding": binding}
    refusal = pack_refusal(generator)
    if refusal:
        raise CliError(EXIT_INVALID, refusal)
    current = _identity(generator)
    if current["transport"] == "reverse_tcp":
        try:
            active_bindings = load_bindings()
        except Exception as exc:  # noqa: BLE001 - bindings corrompidos bloqueiam (como o worker)
            raise CliError(EXIT_INVALID, f"bindings do Rapid ilegíveis: {exc}") from exc
        for other in active_bindings:
            if (str(other.get("generator_id") or "") != generator["id"]
                    and other.get("transport") == "reverse_tcp"
                    and int(other.get("listen_port") or 0) == current["listen_port"]
                    and int(other.get("modbus_unit") or 0) == current["modbus_unit"]):
                raise CliError(
                    EXIT_INVALID,
                    f"porta {current['listen_port']}/Unit {current['modbus_unit']} já provisionada para "
                    f"{other.get('tag') or other.get('generator_id')}",
                )
    return {"provisioned": False, "binding": None}


def provision(args, requester: str, out) -> int:
    from . import db, platform_store

    if not args.id:
        raise CliError(EXIT_USAGE, "informe --id")
    generator = db.get_generator(args.id)
    if not generator:
        raise CliError(EXIT_INVALID, f"gerador não encontrado: {args.id}")
    checked = _provision_checks(generator)
    plan = {
        "generator": generator["id"], "tag": generator["tag"], "identity": _fmt(_identity(generator)),
        "rapidDevice": generator.get("rapid_device_num"),
        "rapid": "provisionamento incremental (serviço privilegiado, rollback por backup)",
        "mode": "confirm" if args.confirm else "dry-run",
    }
    if checked["provisioned"]:
        _print(out, {**plan, "result": "já provisionado (binding ativo); nada a fazer"})
        return 0
    if not args.confirm:
        _print(out, {**plan, "result": "validações OK; nada gravado (use --confirm --reason ...)"})
        return 0
    reason = str(args.reason or "").strip()
    if len(reason) < 5:
        raise CliError(EXIT_USAGE, "--confirm exige --reason com ao menos 5 caracteres")
    alive, age = _worker_alive()
    if not alive:
        raise CliError(
            EXIT_WORKER,
            f"lifecycle worker sem heartbeat recente ({age if age is not None else 'nunca'} s); nada enfileirado",
        )
    actor = f"cli:{requester}"
    operation_id = f"cli-provision-{uuid.uuid4()}"
    audit_id = db.add_audit(
        actor, "cli_provision", "generator", generator["id"],
        json.dumps({"identity": _identity(generator), "reason": reason, "operation": operation_id},
                   ensure_ascii=False, sort_keys=True),
    )
    try:
        platform_store.enqueue_lifecycle_operation(
            operation_id, generator["id"], "provision",
            {"operationId": operation_id, "confirmation": "PROVISION"}, actor, "administrador",
        )
    except ValueError as exc:
        db.add_audit(actor, "cli_provision_result", "generator", generator["id"],
                     f"auditoria={audit_id}; não enfileirado: {exc}")
        raise CliError(EXIT_INVALID, f"não enfileirado: {exc}") from exc
    operation = _wait(operation_id, args.timeout, args.poll)
    status = operation.get("status")
    db.add_audit(actor, "cli_provision_result", "generator", generator["id"],
                 f"auditoria={audit_id}; operation={operation_id}; status={status}; "
                 f"erro={operation.get('error') or '-'}")
    _print(out, {**plan, "auditId": audit_id, "operation": operation})
    if status == "succeeded":
        return 0
    if status == "failed":
        return EXIT_FAILED
    return EXIT_PENDING


def rename_tag(args, requester: str, out) -> int:
    from . import tag_rename

    reason = str(args.reason or "").strip()
    if args.confirm and len(reason) < 5:
        raise CliError(EXIT_USAGE, "--confirm exige --reason com ao menos 5 caracteres")
    try:
        renamed = tag_rename.rename(
            args.id, args.current_tag, args.new_tag, actor=f"cli:{requester}",
            reason=reason or "dry-run", dry_run=not args.confirm,
        )
    except (LookupError, ValueError) as exc:
        raise CliError(EXIT_INVALID, f"{exc}; nada gravado") from exc
    _print(out, {
        "generator": renamed["id"], "from": args.current_tag.strip().upper(), "to": renamed["tag"],
        "identity": _fmt(_identity(renamed)), "rapidDevice": renamed.get("rapid_device_num"),
        "rapid": "não tocado; nenhum serviço reinicia",
        "mode": "confirm" if args.confirm else "dry-run",
        "result": "tag trocada no gerador e no asset" if args.confirm
                  else "validações OK; nada gravado (use --confirm --reason ...)",
    })
    return 0


def show_operation(args, out) -> int:
    from . import platform_store

    operation = platform_store.get_lifecycle_operation(args.operation_id)
    if not operation:
        raise CliError(EXIT_INVALID, f"operação não encontrada: {args.operation_id}")
    _print(out, operation)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="group", required=True)
    gen = sub.add_parser("generator").add_subparsers(dest="command", required=True)
    rm = gen.add_parser("remap", help="remapeia porta TCP reversa/Unit (dry-run por padrão)")
    rm.add_argument("--id", help="id ou tag do gerador")
    rm.add_argument("--port", type=int)
    rm.add_argument("--unit", type=int)
    rm.add_argument("--revert", type=int, metavar="ID_AUDITORIA",
                    help="volta ao cadastro anterior registrado na auditoria cli_remap")
    mode = rm.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="padrão: só valida e mostra")
    mode.add_argument("--confirm", action="store_true", help="enfileira a reconfiguração")
    rm.add_argument("--reason", default="")
    rm.add_argument("--timeout", type=float, default=300.0, help="espera pela operação (s)")
    rm.add_argument("--poll", type=float, default=1.0, help=argparse.SUPPRESS)
    pv = gen.add_parser("provision", help="provisiona no Rapid pela fila do worker (dry-run por padrão)")
    pv.add_argument("--id", required=True, help="id ou tag do gerador")
    pv_mode = pv.add_mutually_exclusive_group()
    pv_mode.add_argument("--dry-run", action="store_true", default=True, help="padrão: só valida e mostra")
    pv_mode.add_argument("--confirm", action="store_true", help="enfileira o provisionamento")
    pv.add_argument("--reason", default="")
    pv.add_argument("--timeout", type=float, default=600.0, help="espera pela operação (s)")
    pv.add_argument("--poll", type=float, default=1.0, help=argparse.SUPPRESS)
    rt = gen.add_parser("rename-tag", help="troca a tag no cadastro, sem tocar no Rapid (dry-run por padrão)")
    rt.add_argument("--id", required=True, help="id do gerador (gen-...), nunca a tag")
    rt.add_argument("--from", dest="current_tag", required=True, help="tag atual")
    rt.add_argument("--to", dest="new_tag", required=True, help="tag nova")
    rt_mode = rt.add_mutually_exclusive_group()
    rt_mode.add_argument("--dry-run", action="store_true", default=True, help="padrão: só valida e mostra")
    rt_mode.add_argument("--confirm", action="store_true", help="grava a troca")
    rt.add_argument("--reason", default="")
    op = sub.add_parser("operation").add_subparsers(dest="command", required=True)
    show = op.add_parser("show")
    show.add_argument("operation_id")
    return parser


def run(argv: list[str] | None = None, *, requester: str = "root", out=None) -> int:
    """Executa sem checar root (a entrada ``main`` checa); usado também pelos testes."""
    out = out or sys.stdout
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else 0
    try:
        if args.group == "generator" and args.command == "remap":
            return remap(args, requester, out)
        if args.group == "generator" and args.command == "provision":
            return provision(args, requester, out)
        if args.group == "generator" and args.command == "rename-tag":
            return rename_tag(args, requester, out)
        return show_operation(args, out)
    except CliError as exc:
        print(f"ERRO: {exc}", file=sys.stderr)
        return exc.code


def main(argv: list[str] | None = None) -> int:
    try:
        build_parser().parse_args(argv)  # --help e erro de uso sem exigir root
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else 0
    load_env_file(os.environ.get("RC_ENV_FILE", ENV_FILE))
    try:
        requester = require_root_and_drop()
    except CliError as exc:
        print(f"ERRO: {exc}", file=sys.stderr)
        return exc.code
    return run(argv, requester=requester)


if __name__ == "__main__":
    sys.exit(main())
