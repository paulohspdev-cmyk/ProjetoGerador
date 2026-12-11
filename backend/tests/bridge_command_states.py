"""RCG-07 FAB-0089 (Q01 B3 / E01 N08): estados explícitos do comando no socket da bridge.

Antes: qualquer exceção depois da escrita (eco inválido, timeout, modem caiu, falha ao gravar o
evento no SQLite) virava {"accepted": false, "error": ...} e o evento "Controle remoto IG200
falhou": a API respondia 409 e o operador reenviava um START que pode ter sido executado.
"""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-bridge-states-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "bridge-states.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "1"

from app import bridge, db  # noqa: E402

bridge.ENABLE_IG200_CONTROL = True
db.init_db()
# Decisão M01 (ciclo B3): o diário só nasce por ato explícito do instalador.
bridge.init_command_journal(confirm=True)
assert bridge.COMMAND_STATE_FILE == Path(tmp.name) / "command-state.json"

IG200 = db.create_generator({
    "tag": "GEN200", "name": "Gerador 200", "site": "LAB", "enabled": True,
    "controller_type": "COMAP", "controller_model": "InteliGen 200", "transport": "reverse_tcp",
    "listen_port": 15001, "modbus_unit": 1, "rapid_device_num": 200,
})
bridge.resolve_ig200 = lambda device: (IG200, 15001, 1)
calls = []
writes = []
behaviour = {"mode": "confirmed", "delay": 0.0, "gate": None, "entered": None, "rpm": 0}
reads = []


class FakePort:
    remote_writer = object()

    async def read_registers_privileged(self, unit, address, count):
        reads.append((unit, address, count))
        value = behaviour["rpm"]
        if isinstance(value, Exception):
            raise value
        return [value]

    async def execute_privileged_command(self, executor, unit, action, password=None):
        calls.append(action)
        mode = behaviour["mode"]
        if mode == "interlock":
            raise PermissionError("partida bloqueada: intertravamento")
        if behaviour["delay"]:
            await asyncio.sleep(behaviour["delay"])  # espera por trava/intertravamento
        bridge.authorize_command_write()  # como os executores reais, antes da 1ª escrita
        writes.append(action)
        if behaviour["entered"] is not None:
            behaviour["entered"].set()
        if behaviour["gate"] is not None:
            await behaviour["gate"].wait()
        if mode == "echo_error":
            raise ValueError("eco FC06 inválido: 0600")
        if mode == "no_feedback":
            return {"ok": False, "accepted": True, "feedback_confirmed": False,
                    "reason": "aceito, sem feedback", "return_value": "0x000001FF"}
        return {"ok": True, "accepted": True, "feedback_confirmed": True,
                "reason": "confirmado", "return_value": "0x000001FF"}


bridge.bridges[15001] = FakePort()


class Writer:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


def call(action="start", **extra) -> dict:
    async def run():
        reader = asyncio.StreamReader()
        request = {"confirm": "REMOTE_CONTROL_CONFIRMED", "action": action,
                   "executor": "ig200_privileged", "device": 200, **extra}
        reader.feed_data((json.dumps(request) + "\n").encode())
        reader.feed_eof()
        writer = Writer()
        await bridge.handle_control(reader, writer)
        return json.loads(writer.data.decode())
    return asyncio.run(run())


def settle_elapsed() -> None:
    """Simula a passagem do prazo de acomodação desde o envio (memória e arquivo)."""
    outcome = bridge._command_outcomes[IG200["id"]]
    outcome["at"] = int(time.time()) - bridge.COMMAND_STATE_SETTLE_SECONDS - 1
    assert bridge._save_command_outcomes()


def fresh_telemetry(offset: int, values=None) -> None:
    outcome = bridge._command_outcomes[IG200["id"]]
    values = {"rpm": 0} if values is None else values
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO generator_telemetry_snapshots(generator_id, values_json, "
            "defined_json, updated_at) VALUES (?, ?, ?, ?)",
            (IG200["id"], json.dumps(values), json.dumps(sorted(values)),
             int(outcome["at"]) + bridge.COMMAND_STATE_SETTLE_SECONDS + offset),
        )


# 1) Confirmado: todos os estágios.
r = call()
assert r["state"] == "confirmed" and r["written"] is True and r["resendBlocked"] is False, r
assert r["stages"] == ["requested", "authorized", "sent", "protocol_accepted", "feedback_confirmed"], r
print("Confirmado: requested -> authorized -> sent -> protocol_accepted -> feedback_confirmed: OK")

# 2) Falha ao gravar o evento DEPOIS da escrita: continua confirmado (nunca "falhou").
original_add_event = db.add_event


def broken_add_event(*args, **kwargs):
    raise RuntimeError("database is locked")


bridge.db.add_event = broken_add_event
r = call()
bridge.db.add_event = original_add_event
assert r["state"] == "confirmed" and r["accepted"] is True and r["eventPersisted"] is False, r
assert r["resendBlocked"] is False
print("Falha de persistência do evento após a escrita: estado confirmado mantido: OK")

# 3) Intertravamento antes da escrita: rejeitado, sem bloqueio.
behaviour["mode"] = "interlock"
r = call()
assert r["state"] == "rejected" and r["written"] is False and r["resendBlocked"] is False, r
print("Intertravamento antes da escrita: rejected, written=false, sem bloqueio: OK")

# 4) Erro DEPOIS da escrita: indeterminado + bloqueio de reenvio, sem repetição automática.
behaviour["mode"] = "echo_error"
calls.clear()
r = call()
assert r["state"] == "indeterminate" and r["written"] is True and r["resendBlocked"] is True, r
assert "não reenvie" in r["error"], r
assert calls == ["start"], calls
behaviour["mode"] = "confirmed"
for action in ("start", "stop"):
    r = call(action)
    assert r["state"] == "rejected" and r["resendBlocked"] is True and "reenvio bloqueado" in r["error"], r
assert calls == ["start"], calls
print("Erro após a escrita: indeterminate, START/STOP seguintes bloqueados, 1 só escrita: OK")

# 5) Bloqueio persiste a restart da bridge.
saved = json.loads(bridge.COMMAND_STATE_FILE.read_text(encoding="utf-8"))
assert saved[IG200["id"]]["state"] == "indeterminate", saved
bridge._command_outcomes.clear()
r = call()
assert r["resendBlocked"] is True and calls == ["start"], r
print("Bloqueio de reenvio sobrevive ao restart (command-state.json): OK")

# 6) Revisão Q01 09: só uma leitura NOVA de RPM, finita e na faixa, feita pela bridge depois da
# acomodação, libera; snapshot de telemetria (cache) nunca libera.
reads.clear()
fresh_telemetry(5, values={"rpm": 1500})  # snapshot "novo" com rpm (last-known): não vale
r = call()
assert r["resendBlocked"] is True and "só depois de" in r["error"] and reads == [] and calls == ["start"], r
settle_elapsed()
for bad in (float("nan"), float("inf"), -1, 4001, True, ConnectionError("modem caiu")):
    behaviour["rpm"] = bad
    r = call()
    assert r["resendBlocked"] is True and r["stateRead"] is None and calls == ["start"], (bad, r)
assert len(reads) == 6 and all(item == (1, bridge.IG200_RPM_ADDRESS, 1) for item in reads), reads
behaviour["rpm"] = 0
r = call()
assert r["state"] == "rejected" and r["written"] is False and r["resendBlocked"] is False, r
assert r["stateRead"]["rpm"] == 0 and "reenvie somente se ainda necessário" in r["error"], r
assert calls == ["start"], calls  # a leitura libera, mas o pedido que a disparou NÃO é executado
assert IG200["id"] not in json.loads(bridge.COMMAND_STATE_FILE.read_text(encoding="utf-8"))
r = call()
assert r["state"] == "confirmed" and calls == ["start", "start"], r
with db.connect() as conn:
    conn.execute("DELETE FROM generator_telemetry_snapshots WHERE generator_id=?", (IG200["id"],))
print("Liberação só por leitura nova de RPM pós-acomodação (NaN/Inf/fora da faixa/falha/snapshot "
      "não liberam); a leitura não executa o pedido: OK")

# 7) Aceito sem feedback no prazo: expired + bloqueio.
behaviour["mode"] = "no_feedback"
r = call()
assert r["state"] == "expired" and r["stages"][-1] == "protocol_accepted" and r["resendBlocked"] is True, r
r = call()
assert r["resendBlocked"] is True and calls == ["start", "start", "start"], (r, calls)
settle_elapsed()
r = call()
assert r["stateRead"] is not None and r["resendBlocked"] is False, r
behaviour["mode"] = "confirmed"
print("Aceito sem feedback: expired e bloqueia reenvio até leitura de estado: OK")

# 8) Pedido com prazo vencido: expired antes do envio, nada escrito, sem bloqueio.
calls.clear()
r = call(deadline=time.time() - 1)
assert r["state"] == "expired" and r["written"] is False and calls == [], r
r = call(deadline=time.time() + 30)
assert r["state"] == "confirmed" and calls == ["start"], r
print("Prazo do pedido vencido: expired antes do envio, nada escrito: OK")

def clear_telemetry():
    with db.connect() as conn:
        conn.execute("DELETE FROM generator_telemetry_snapshots WHERE generator_id=?", (IG200["id"],))


def request_line(action="start", **extra) -> bytes:
    return (json.dumps({"confirm": "REMOTE_CONTROL_CONFIRMED", "action": action,
                        "executor": "ig200_privileged", "device": 200, **extra}) + "\n").encode()


async def handler_call(action="start", **extra) -> dict:
    reader = asyncio.StreamReader()
    reader.feed_data(request_line(action, **extra))
    reader.feed_eof()
    writer = Writer()
    await bridge.handle_control(reader, writer)
    return json.loads(writer.data.decode())


# 9) Revisão Q01 05 (contraprova): A escreve e espera; B concorrente é recusado SEM escrever; A
# perde o eco -> indeterminate; B depois disso continua bloqueado. Intenção persistida antes.
clear_telemetry()
writes.clear()
calls.clear()


async def concurrent():
    behaviour.update(mode="echo_error", gate=asyncio.Event(), entered=asyncio.Event())
    first = asyncio.create_task(handler_call())
    await behaviour["entered"].wait()
    on_disk = json.loads(bridge.COMMAND_STATE_FILE.read_text(encoding="utf-8"))
    assert on_disk[IG200["id"]]["state"] == "sent", on_disk  # reservado ANTES do desfecho
    second = await handler_call()
    behaviour["gate"].set()
    first_result = await first
    behaviour.update(gate=None, entered=None, mode="confirmed")
    third = await handler_call()
    return first_result, second, third


a, b, c = asyncio.run(concurrent())
assert a["state"] == "indeterminate" and a["resendBlocked"] is True, a
assert b["state"] == "rejected" and "em andamento" in b["error"] and b["written"] is False, b
assert c["state"] == "rejected" and c["resendBlocked"] is True, c
assert writes == ["start"], writes
print("Concorrência: 2º pedido recusado sem escrever enquanto o 1º está em curso; 1 só escrita; "
      "intenção 'sent' persistida antes do desfecho: OK")

# 10) Morte da bridge depois da escrita e antes do desfecho: o 'sent' persistido bloqueia no restart.
bridge._command_outcomes.clear()
bridge._command_outcomes[IG200["id"]] = {
    "state": "sent", "action": "start", "at": int(time.time()),
    "identity": bridge.command_identity("ig200_privileged", IG200, 15001, 1),
}
assert bridge._save_command_outcomes()
bridge._command_outcomes.clear()
writes.clear()
r = call()
assert r["resendBlocked"] is True and "terminou sent" in r["error"] and writes == [], r
settle_elapsed()
r = call()
assert r["stateRead"] is not None and writes == [], r
r = call()
assert r["state"] == "confirmed" and writes == ["start"], r
print("Intenção 'sent' sem desfecho (processo morreu) bloqueia após o restart até leitura de estado: OK")

# 11) Prazo vence ENQUANTO o executor espera: expired no ponto da escrita, nada escrito, sem bloqueio.
writes.clear()
behaviour["delay"] = 0.4
r = call(deadline=time.time() + 0.2)
behaviour["delay"] = 0.0
assert r["state"] == "expired" and r["written"] is False and writes == [] and r["resendBlocked"] is False, r
assert IG200["id"] not in bridge._command_outcomes
print("Prazo vencido durante a espera do executor: expired no ponto da escrita, nada escrito: OK")

# 12) Sem persistir a intenção, nada é despachado.
real_save = bridge._save_command_outcomes
bridge._save_command_outcomes = lambda: False  # diário legível, mas a gravação falha
calls.clear()
r = call()
bridge._save_command_outcomes = real_save
assert r["state"] == "rejected" and "não pôde ser persistida" in r["error"] and calls == [], r
print("Falha ao persistir a intenção: rejected, executor não chamado: OK")

# 13) Leitura de estado dos executores TCP diretos (IL4 AMF25 e BaseBox) contra um servidor Modbus
# TCP local: FC16 só no AccessCode do BaseBox (autenticação), FC03 para o RPM; valor fora da faixa
# (IL4) e RPM negativo (BaseBox) não liberam.
import struct  # noqa: E402

bridge._ignt_basebox_access_code = lambda generator_id: "0000"


async def direct_probe(executor, rpm_raw):
    seen = []

    async def serve(reader, writer):
        try:
            while True:
                header = await reader.readexactly(7)
                tid, _proto, length, unit = struct.unpack(">HHHB", header)
                pdu = await reader.readexactly(length - 1)
                seen.append(pdu[0])
                if pdu[0] == 16:
                    reply = pdu[:5]
                else:
                    reply = bytes([3, 2]) + struct.pack(">H", rpm_raw & 0xFFFF)
                writer.write(struct.pack(">HHHB", tid, 0, len(reply) + 1, unit) + reply)
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    tcp_port = server.sockets[0].getsockname()[1]
    original = asyncio.open_connection

    async def redirect(host, port, *args, **kwargs):
        return await original("127.0.0.1", tcp_port, *args, **kwargs)

    bridge.asyncio.open_connection = redirect
    try:
        generator = {"id": "gen-direct", "host": "192.0.2.10", "listen_port": 502, "modbus_unit": 1}
        try:
            return await bridge.read_command_feedback_rpm(executor, generator, None, 1), seen
        except ValueError as exc:
            return exc, seen
    finally:
        bridge.asyncio.open_connection = original
        server.close()
        await server.wait_closed()


rpm, seen = asyncio.run(direct_probe("il4_amf25_privileged", 1500))
assert rpm == 1500 and seen == [3], (rpm, seen)
bad, _seen = asyncio.run(direct_probe("il4_amf25_privileged", 5000))
assert isinstance(bad, ValueError), bad
rpm, seen = asyncio.run(direct_probe("ignt_basebox_privileged", 0))
assert rpm == 0 and seen[0] == 16 and set(seen[1:]) == {3}, (rpm, seen)
bad, _seen = asyncio.run(direct_probe("ignt_basebox_privileged", -5))
assert isinstance(bad, ValueError), bad
print("Leitura de estado TCP direta (IL4/BaseBox): só FC03 (+AccessCode no BaseBox); fora da faixa "
      "não libera: OK")

# 14) Revisão Q01 12: pendência presa à identidade FÍSICA do envio. Remapeado com pendência aberta =
# bloqueio mantido, sem leitura automática (leria outro alvo), até intervenção do operador.
behaviour.update(mode="echo_error", rpm=0, delay=0.0)
writes.clear()
r = call()
assert r["state"] == "indeterminate" and r["resendBlocked"] is True, r
behaviour["mode"] = "confirmed"
pending = json.loads(bridge.COMMAND_STATE_FILE.read_text(encoding="utf-8"))[IG200["id"]]
assert pending["identity"] == bridge.command_identity("ig200_privileged", IG200, 15001, 1), pending
settle_elapsed()
bridge.resolve_ig200 = lambda device: (IG200, 15001, 2)  # mesmo ID, agora Unit 2
reads.clear()
r = call()
assert r["resendBlocked"] is True and "remapeado" in r["error"] and reads == [] and writes == ["start"], r
assert IG200["id"] in json.loads(bridge.COMMAND_STATE_FILE.read_text(encoding="utf-8"))
print("Remapeamento com pendência aberta: bloqueio mantido, sem leitura do novo Unit, intervenção: OK")

# 15) Outro cadastro apontando para o mesmo controlador físico também fica bloqueado.
OTHER = {**IG200, "id": "gen-outro-cadastro", "tag": "GEN-X"}
bridge.resolve_ig200 = lambda device: (OTHER, 15001, 1)
r = call()
assert r["resendBlocked"] is True and "mesmo controlador físico" in r["error"] and writes == ["start"], r
print("Outro cadastro no mesmo controlador físico com pendência aberta: bloqueado: OK")

# Intervenção do operador: remove a entrada no arquivo; a bridge relê sem reiniciar.
state_now = json.loads(bridge.COMMAND_STATE_FILE.read_text(encoding="utf-8"))
state_now.pop(IG200["id"])
bridge.COMMAND_STATE_FILE.write_text(json.dumps(state_now), encoding="utf-8")
bridge.resolve_ig200 = lambda device: (IG200, 15001, 1)
r = call()
assert r["state"] == "confirmed" and writes == ["start", "start"], r
print("Intervenção (entrada removida do arquivo) vale sem reiniciar a bridge: OK")

# 16) Revisão Q01 12: arquivo ilegível/corrompido = TODOS os comandos bloqueados (falha fechada),
# arquivo preservado; restaurado, volta a operar.
for label, content in (("json inválido", "{nao-e-json"), ("estrutura inválida", '{"gen-a": "sent"}'),
                       ("lista", "[]"), ("sem carimbo", '{"gen-a": {"state": "sent"}}')):
    bridge.COMMAND_STATE_FILE.write_text(content, encoding="utf-8")
    calls.clear()
    for resolver in ((IG200, 15001, 1), (OTHER, 15001, 3)):
        bridge.resolve_ig200 = lambda device, resolver=resolver: resolver
        r = call()
        assert r["state"] == "rejected" and r["resendBlocked"] is True and "bloqueados até intervenção" in r["error"], (label, r)
    assert calls == [] and bridge.COMMAND_STATE_FILE.read_text(encoding="utf-8") == content, label
real_file = bridge.COMMAND_STATE_FILE
bridge.COMMAND_STATE_FILE = Path(tmp.name)  # diretório no lugar do arquivo: ilegível
r = call()
bridge.COMMAND_STATE_FILE = real_file
assert r["resendBlocked"] is True and "ilegível" in r["error"] and calls == [], r
real_file.write_text("{}", encoding="utf-8")  # intervenção: diário restaurado
bridge.resolve_ig200 = lambda device: (IG200, 15001, 1)
r = call()
assert r["state"] == "confirmed" and calls == ["start"], r
print("Arquivo de pendências ilegível/corrompido: todos os geradores bloqueados, arquivo preservado; "
      "restaurado, volta a operar: OK")

# 17) Revisão Q01 13 (contraprova 1): JSON válido com estado/campo fora do schema/enum depois de
# uma pendência indeterminada = bloqueio de todos (falha fechada), arquivo preservado.
identity = bridge.command_identity("ig200_privileged", IG200, 15001, 1)
good = {"state": "indeterminate", "action": "start", "at": int(time.time()), "identity": identity}
variants = {
    "estado desconhecido": {**good, "state": "resolved"},
    "estado confirmed": {**good, "state": "confirmed"},
    "ação inválida": {**good, "action": "test"},
    "carimbo NaN": {**good, "at": float("nan")},
    "carimbo futuro": {**good, "at": time.time() + 86400},
    "carimbo bool": {**good, "at": True},
    "campo extra": {**good, "extra": 1},
    "sem identidade": {k: v for k, v in good.items() if k != "identity"},
    "identidade com unit texto": {**good, "identity": {**identity, "unit": "1"}},
    "executor desconhecido": {**good, "identity": {**identity, "executor": "x"}},
    # Q01 rev.18: tipos não hashable não podem virar exceção fora do bloqueio.
    "state lista": {**good, "state": ["indeterminate"]},
    "state dict": {**good, "state": {"x": 1}},
    "action lista": {**good, "action": ["start"]},
    "action dict": {**good, "action": {"start": True}},
    "executor lista": {**good, "identity": {**identity, "executor": ["ig200_privileged"]}},
}
for label, entry in variants.items():
    content = json.dumps({IG200["id"]: entry}, allow_nan=True)
    real_file.write_text(content, encoding="utf-8")
    calls.clear()
    r = call()
    assert r["resendBlocked"] is True and "fora do schema/enum" in r["error"] and calls == [], (label, r)
    assert real_file.read_text(encoding="utf-8") == content, label
real_file.write_text(json.dumps({IG200["id"]: good}), encoding="utf-8")
r = call()
assert r["resendBlocked"] is True and "terminou indeterminate" in r["error"], r  # válido: bloqueio normal
print(f"Schema/enum estritos ({len(variants)} desvios): todos bloqueiam com o arquivo preservado: OK")

# Q01 rev.18: qualquer exceção na leitura/validação (aqui RecursionError do json com aninhamento
# profundo, e uma exceção injetada no validador) = bloqueio de todos, arquivo preservado.
deep = "[" * 100000 + "]" * 100000
real_file.write_text(deep, encoding="utf-8")
calls.clear()
r = call()
assert r["resendBlocked"] is True and calls == [], r
assert real_file.read_text(encoding="utf-8") == deep
real_file.write_text(json.dumps({IG200["id"]: good}), encoding="utf-8")
real_checked = bridge._valid_command_entry_checked
real_load = bridge._load_command_outcomes_unchecked


def boom(*args, **kwargs):
    raise TypeError("falha inesperada injetada")


bridge._valid_command_entry_checked = boom
r = call()
assert r["resendBlocked"] is True and "fora do schema/enum" in r["error"] and calls == [], r
bridge._valid_command_entry_checked = real_checked
bridge._load_command_outcomes_unchecked = boom
r = call()
bridge._load_command_outcomes_unchecked = real_load
assert r["resendBlocked"] is True and "falha inesperada" in r["error"] and calls == [], r
print("Exceção inesperada na leitura/validação do diário (aninhamento profundo, TypeError "
      "injetado): bloqueio de todos, arquivo preservado: OK")

# 18) Decisão M01 / Q01 rev.15: diário AUSENTE = todos bloqueados, SEMPRE — inclusive a perda
# conjunta (diário + sentinela + registro no banco), indistinguível de 1ª instalação. A bridge nunca
# recria o diário; só o init explícito libera, e ele recusa com histórico recente sem --force.
real_file.unlink()
calls.clear()
for resolver in ((IG200, 15001, 1), (OTHER, 15001, 3)):
    bridge.resolve_ig200 = lambda device, resolver=resolver: resolver
    r = call()
    assert r["resendBlocked"] is True and "ausente" in r["error"] and calls == [], r
marker = bridge._command_state_marker()
marker.unlink()
with db.connect() as conn:
    conn.execute("DELETE FROM audit_log WHERE action=?", (bridge.COMMAND_STATE_INIT_AUDIT_ACTION,))
bridge._journal_db_marker_confirmed = False  # processo novo
bridge.resolve_ig200 = lambda device: (IG200, 15001, 1)
r = call()  # perda conjunta: continua bloqueado e não cria nada
assert r["resendBlocked"] is True and "ausente" in r["error"] and calls == [], r
assert not real_file.exists() and not marker.exists() and not bridge._journal_initialized_in_db()
bridge._journal_db_marker_confirmed = False
print("Perda conjunta (diário + sentinela + registro): todos bloqueados, nada recriado: OK")

# init explícito: sem --confirm recusa; com histórico recente de comando sem --force recusa;
# --force com justificativa curta recusa; com justificativa libera e fica auditado.
for kwargs, fragment in (({"confirm": False}, "--confirm"), ({"confirm": True}, "evento(s) de comando"),
                         ({"confirm": True, "force_after_loss": "curta"}, "10 caracteres")):
    try:
        bridge.init_command_journal(**kwargs)
        raise AssertionError(f"init deveria recusar: {kwargs}")
    except PermissionError as exc:
        assert fragment in str(exc), (kwargs, exc)
assert not real_file.exists()
bridge.init_command_journal(confirm=True, force_after_loss="estado dos geradores conferido no local")
with db.connect() as conn:
    forced = conn.execute("SELECT detail FROM audit_log WHERE action=?",
                          (bridge.COMMAND_STATE_FORCE_AUDIT_ACTION,)).fetchall()
assert len(forced) == 1 and "conferido no local" in forced[0][0], forced
assert json.loads(real_file.read_text(encoding="utf-8")) == {} and marker.exists()
assert bridge._journal_initialized_in_db()
try:
    bridge.init_command_journal(confirm=True)
    raise AssertionError("init com diário existente deveria recusar")
except PermissionError as exc:
    assert "já existe" in str(exc)
r = call()
assert r["state"] == "confirmed" and calls == ["start"], r
print("init explícito: recusa sem --confirm, com histórico recente sem --force e com justificativa "
      "curta; --force justificado é auditado e libera; diário existente não é sobrescrito: OK")

# Sem histórico recente, init simples (1ª instalação) libera.
real_file.unlink()
with db.connect() as conn:  # banco de instalação nova: nenhum histórico de comando
    conn.execute("DELETE FROM events")
    conn.execute("DELETE FROM audit_log WHERE substr(action,1,8)='command_'")
assert bridge.recent_command_activity(bridge.COMMAND_STATE_INIT_RECENT_HOURS) == 0
bridge.init_command_journal(confirm=True)
assert json.loads(real_file.read_text(encoding="utf-8")) == {}
print("1ª instalação (sem histórico de comando na janela): init explícito libera: OK")

# 19) Revisão Q01 14 — cenário EXATO de upgrade: diário válido com pendência, de uma versão sem
# marcadores. A 1ª chamada ADOTA o diário (marcadores gravados antes de liberar) e bloqueia pela
# pendência; removido só o diário, a próxima chamada é PERDA (não inicializa vazio nem escreve).
def wipe_markers():
    with db.connect() as conn:
        conn.execute("DELETE FROM audit_log WHERE action=?", (bridge.COMMAND_STATE_INIT_AUDIT_ACTION,))
    bridge._command_state_marker().unlink(missing_ok=True)
    bridge._journal_db_marker_confirmed = False


wipe_markers()
pending_entry = {"state": "indeterminate", "action": "start", "at": int(time.time()),
                 "identity": bridge.command_identity("ig200_privileged", IG200, 15001, 1)}
real_file.write_text(json.dumps({IG200["id"]: pending_entry}), encoding="utf-8")
calls.clear()
r = call()
assert r["resendBlocked"] is True and "terminou indeterminate" in r["error"] and calls == [], r
assert bridge._command_state_marker().exists()
bridge._journal_db_marker_confirmed = False
assert bridge._journal_initialized_in_db()
real_file.unlink()
r = call()
assert r["resendBlocked"] is True and "ausente" in r["error"] and calls == [], r
assert not real_file.exists()
print("Upgrade: diário válido sem marcadores adotado (marcadores gravados antes de liberar); "
      "removido o diário depois disso = perda, sem inicializar vazio: OK")

# 20) Adoção que não consegue gravar o marcador no banco: bloqueio, diário intacto.
wipe_markers()
real_file.write_text("{}", encoding="utf-8")
real_add_audit = bridge.db.add_audit


def audit_down(*args, **kwargs):
    raise RuntimeError("database is locked")


bridge.db.add_audit = audit_down
r = call()
bridge.db.add_audit = real_add_audit
assert r["resendBlocked"] is True and "marcadores" in r["error"] and calls == [], r
assert real_file.read_text(encoding="utf-8") == "{}" and not bridge._command_state_marker().exists()
r = call()  # banco de volta: adota e libera
assert r["state"] == "confirmed" and calls == ["start"], r
assert bridge._command_state_marker().exists() and bridge._journal_initialized_in_db()
print("Adoção sem conseguir gravar marcador no banco: bloqueio; com o banco de volta, adota e "
      "libera: OK")

# 21) CLI do operador/instalador: python -m app.bridge command-state init.
import subprocess  # noqa: E402
import sys  # noqa: E402

cli_dir = Path(tmp.name) / "cli"
cli_dir.mkdir()
cli_env = {**os.environ, "RC_DATA_DIR": str(cli_dir), "RC_DB_FILE": str(cli_dir / "cli.db"),
           "RC_COMMAND_STATE_FILE": str(cli_dir / "command-state.json")}


def cli(*args):
    return subprocess.run([sys.executable, "-m", "app.bridge", "command-state", "init", *args],
                          cwd=Path(__file__).resolve().parents[1], env=cli_env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)


done = cli()
assert done.returncode == 2 and "--confirm" in done.stdout, done.stdout
done = cli("--confirm")
assert done.returncode == 0 and (cli_dir / "command-state.json").read_text(encoding="utf-8") == "{}", done.stdout
done = cli("--confirm")
assert done.returncode == 2 and "já existe" in done.stdout, done.stdout
# Revisão Q01 16 — cenário reproduzido: START recente + diário ausente; reduzir a janela
# (-1, 0, 71, texto, fração) não pode contornar --force-after-loss. Valor inválido = exit 2.
import sqlite3  # noqa: E402

(cli_dir / "command-state.json").unlink()
cli_conn = sqlite3.connect(cli_dir / "cli.db")
with cli_conn:
    cli_conn.execute("INSERT INTO audit_log(created_at, actor, action, entity_type, entity_id, detail) "
                     "VALUES (?, 'admin', 'command_start', 'generator', 'g1', '')", (int(time.time()),))
cli_conn.close()  # Windows: conexão aberta impede apagar o diretório temporário
for bad in ("-1", "0", "71", "abc", "72.5"):
    done = cli("--confirm", "--recent-hours", bad)
    assert done.returncode == 2 and not (cli_dir / "command-state.json").exists(), (bad, done.stdout)
done = cli("--confirm")
assert done.returncode == 2 and "evento(s) de comando" in done.stdout, done.stdout
done = cli("--confirm", "--recent-hours", "96")  # janela maior é permitida, e ainda vê o START
assert done.returncode == 2 and "evento(s) de comando" in done.stdout, done.stdout
assert not (cli_dir / "command-state.json").exists()
for bad in (-1, 0, 71, 72.0, True, "72"):
    try:
        bridge.init_command_journal(confirm=True, recent_hours=bad)
        raise AssertionError(f"recent_hours={bad!r} deveria recusar")
    except PermissionError as exc:
        assert "inteiro >= 72" in str(exc), (bad, exc)
done = cli("--confirm", "--force-after-loss", "estado conferido no local pelo operador")
assert done.returncode == 0 and (cli_dir / "command-state.json").exists(), done.stdout
print("--recent-hours: -1/0/71/texto/fração = exit 2 sem criar diário; com START recente, init só "
      "com --force-after-loss justificado: OK")
legacy = subprocess.run([sys.executable, "-m", "app.bridge"], cwd=Path(__file__).resolve().parents[1],
                        env=cli_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
assert legacy.returncode != 0 and "runtime legado desativado" in legacy.stdout, legacy.stdout
print("CLI command-state init: sem --confirm = 2; cria diário = 0; repetido = 2; sem subcomando "
      "mantém o aviso do runtime legado: OK")

# 22) Setor 4.4 / Q01 rev.34: persistência fora do loop (fila de prioridade) nunca troca o
#     desfecho executado. DEPOIS do envio: fila cheia ou banco falhando = desfecho mantido,
#     eventPersisted=false, ALERTA. ANTES do envio: falha de gravação = recusa sem envio.
real_file.write_text("{}", encoding="utf-8")
bridge.resolve_ig200 = lambda device: (IG200, 15001, 1)
behaviour.update(mode="confirmed", delay=0.0, gate=None, entered=None)
real_submit = bridge.persistence.submit_priority


def queue_full(*args, **kwargs):
    raise bridge.PersistenceQueueFull("fila de persistência de comando/auditoria cheia (1024)")


bridge.persistence.submit_priority = queue_full
calls.clear()
r = call()
bridge.persistence.submit_priority = real_submit
assert r["state"] == "confirmed" and r["ok"] is True and r["accepted"] is True, r
assert r["eventPersisted"] is False and calls == ["start"], r
print("Depois do envio, fila de auditoria cheia: desfecho confirmed mantido, eventPersisted=false: OK")

real_add_event = bridge.db.add_event


def db_locked(*args, **kwargs):
    raise RuntimeError("database is locked")


bridge.db.add_event = db_locked
calls.clear()
r = call()
assert r["state"] == "confirmed" and r["accepted"] is True and r["eventPersisted"] is False, r
print("Depois do envio, db.add_event falhando na thread de persistência: desfecho mantido: OK")

behaviour["mode"] = "echo_error"  # falha DEPOIS da escrita
bridge.persistence.submit_priority = queue_full
calls.clear()
r = call()
bridge.persistence.submit_priority = real_submit
bridge.db.add_event = real_add_event
assert r["state"] == "indeterminate" and r["resendBlocked"] is True and r["accepted"] is False, r
assert r["written"] is True and calls == ["start"], r
r = call()
assert r["resendBlocked"] is True and calls == ["start"], r  # reenvio bloqueado
print("Escrita feita e resultado perdido + fila cheia: indeterminate, reenvio bloqueado: OK")
real_file.write_text("{}", encoding="utf-8")
behaviour["mode"] = "confirmed"

# ANTES do envio: a reserva da intenção falha (com a fila também cheia) -> recusa sem envio.
real_save = bridge._save_command_outcomes
bridge._save_command_outcomes = lambda: False
bridge.persistence.submit_priority = queue_full
calls.clear()
r = call()
bridge.persistence.submit_priority = real_submit
bridge._save_command_outcomes = real_save
assert r["state"] == "rejected" and r["written"] is False and calls == [], r
print("Antes do envio, gravação falhando (reserva + fila cheia): recusa sem envio: OK")

# Confirmado, mas a limpeza do diário falha: o "sent" reservado continua -> reenvio bloqueado.
saves = {"n": 0}


def save_then_fail():
    saves["n"] += 1
    return real_save() if saves["n"] == 1 else False


bridge._save_command_outcomes = save_then_fail
calls.clear()
r = call()
bridge._save_command_outcomes = real_save
assert r["state"] == "confirmed" and r["resendBlocked"] is True, r
calls.clear()
r = call()
assert r["resendBlocked"] is True and calls == [], r
real_file.write_text("{}", encoding="utf-8")
print("Confirmado com o diário sem limpar: reenvio informado e mantido bloqueado: OK")
print("RC Geradores estados explícitos do comando na bridge (FAB-0089 B3/N08): OK")
