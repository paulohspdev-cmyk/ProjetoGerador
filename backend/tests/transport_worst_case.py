"""FAB-0109 M4: o timeout do Rapid é comparado com o PIOR CASO real da bridge.

Defeito (FAB-0105 M4): o invariante "timeout do Rapid > timeout da bridge" comparava só com
RC_RAPID_BRIDGE_TIMEOUT (4 s) e ignorava a espera na fila da porta (QUEUE_TIMEOUT, 4 s), a
drenagem RTU até silêncio e o timeout RTU por porta (até 30 s). Pior caso MBAP 8 s contra
5,5 s do Rapid: chegam respostas atrasadas na sessão local, e o cadastro aceitava 4,5 s.

Esperado:
  1) pior caso MBAP = fila + timeout; RTU = fila + drenagem (timeout + 2 x silêncio, mín. 1 s)
     + timeout, com o timeout por porta RC_RAPID_BRIDGE_TIMEOUT_<porta>;
  2) set_transport_config recusa timeoutMs <= pior caso do gerador (antes aceitava 4,5 s);
  3) o valor é publicado na configuração (bridgeWorstCaseMs) com o aviso
     rapidTimeoutBelowBridgeWorstCase quando o efetivo não o cobre.
"""

import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-m4-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "m4.db")
for name in [k for k in os.environ if k.startswith("RC_RAPID_BRIDGE_TIMEOUT")] + [
    "RC_BRIDGE_QUEUE_TIMEOUT", "RC_RAPID_RTU_QUIET_MS", "RC_MODBUS_DEVICE_TIMEOUT_MS",
]:
    os.environ.pop(name, None)
os.environ["RC_RAPID_BRIDGE_TIMEOUT_15003"] = "10"

from app import db, transport_store  # noqa: E402

db.init_db()
transport_store.init_transport_db()
MBAP = {"id": "gen-mbap", "tag": "G-MB", "transport": "reverse_tcp", "listen_port": 15001,
        "controller_model": "InteliGen 200"}
RTU = {"id": "gen-rtu", "tag": "G-RT", "transport": "reverse_tcp", "listen_port": 15003,
       "controller_model": "InteliGen4 200"}
for g in (MBAP, RTU):
    db.create_generator({**g, "site": "Lab", "controller_type": "COMAP", "modbus_unit": 1})

# 1) Pior caso.
assert transport_store.bridge_worst_case_ms(MBAP) == 8000, transport_store.bridge_worst_case_ms(MBAP)
# RTU porta 15003: fila 4 + drenagem (10 + 2*0,3) + timeout 10 = 24,6 s.
assert transport_store.bridge_worst_case_ms(RTU) == 24600, transport_store.bridge_worst_case_ms(RTU)
direct = {"transport": "modbus_tcp_direct", "host": "10.0.0.9", "listen_port": 502}
assert transport_store.bridge_worst_case_ms(direct) is None  # sem bridge no caminho
print("Pior caso: MBAP 8000 ms; RTU com timeout por porta 10 s = 24600 ms; direto sem bridge: OK")

# 2) Cadastro recusa valor que não cobre o pior caso (antes aceitava 4,5 s).
transport_store._assert_not_actively_bound = lambda generator_id: None
for generator, bad, good in ((MBAP, 4500, 9000), (RTU, 20000, 25600)):
    try:
        transport_store.set_transport_config(generator["id"], {"timeoutMs": bad}, "teste")
        raise AssertionError(f"{generator['id']}: {bad} ms aceito")
    except ValueError as exc:
        assert "pior caso da bridge" in str(exc), exc
    saved = transport_store.set_transport_config(generator["id"], {"timeoutMs": good}, "teste")
    assert saved["timeoutMs"] == good
print("Cadastro recusa timeoutMs <= pior caso (4500 MBAP, 20000 RTU) e aceita acima: OK")

# 3) Publicação na configuração.
cfg = transport_store.get_transport_config("gen-mbap")
assert cfg["bridgeWorstCaseMs"] == 8000 and cfg["rapidTimeoutBelowBridgeWorstCase"] is False, cfg
with db.connect() as conn:
    conn.execute("DELETE FROM generator_transport_config WHERE generator_id='gen-mbap'")
cfg = transport_store.get_transport_config("gen-mbap")
# Q01 rev 73: o padrão cobre o pior caso + 1 s (antes 5500 < 8000).
assert cfg["timeoutMs"] == 9000 and cfg["rapidTimeoutBelowBridgeWorstCase"] is False, cfg
assert transport_store.DEFAULT_DEVICE_TIMEOUT_MS == 9000
with db.connect() as conn:
    conn.execute("DELETE FROM generator_transport_config WHERE generator_id='gen-rtu'")
cfg = transport_store.get_transport_config("gen-rtu")  # RTU, timeout por porta 10 s: 24,6 + 1
assert cfg["timeoutMs"] == 25600 and cfg["rapidTimeoutBelowBridgeWorstCase"] is False, cfg
RTU2 = {"id": "gen-rtu2", "tag": "G-RT2", "transport": "reverse_tcp", "listen_port": 15004,
        "controller_model": "InteliGen4 200"}
db.create_generator({**RTU2, "site": "Lab", "controller_type": "COMAP", "modbus_unit": 1})
assert transport_store.get_transport_config("gen-rtu2")["timeoutMs"] == 13600  # 12,6 s + 1 s
assert transport_store.validate_for_transport(RTU2, {}) is True
print("Padrão = pior caso + 1 s: MBAP 9000, RTU 13600, RTU com porta a 10 s 25600: OK")

# Configuração legada gravada abaixo do pior caso continua sinalizada (decisão operacional).
with db.connect() as conn:
    conn.execute(
        "INSERT INTO generator_transport_config(generator_id,config_json,updated_by,updated_at) "
        "VALUES ('gen-mbap','{\"timeoutMs\": 5500}','legado',0)"
    )
cfg = transport_store.get_transport_config("gen-mbap")
assert cfg["timeoutMs"] == 5500 and cfg["rapidTimeoutBelowBridgeWorstCase"] is True, cfg
print("Configuração publica bridgeWorstCaseMs e avisa quando o timeout gravado não o cobre: OK")

# FAB-0109 M16: ambiente inválido não derruba o import nem gera prazo infinito.
import json as _json  # noqa: E402
import subprocess as _subprocess  # noqa: E402
import sys as _sys  # noqa: E402

_child = (
    "import json; from app import transport_store as t; "
    "print(json.dumps([t.BRIDGE_TIMEOUT_MS, t.bridge_worst_case_ms({'transport': 'reverse_tcp', "
    "'listen_port': 15003, 'controller_model': 'InteliGen4 200'})]))"
)
for bad in ("inf", "nan", "abc", "1e400"):
    env = {k: v for k, v in os.environ.items() if not k.startswith("RC_RAPID_BRIDGE_TIMEOUT")}
    env.update({"RC_RAPID_BRIDGE_TIMEOUT": bad, "RC_RAPID_BRIDGE_TIMEOUT_15003": bad,
                "RC_RAPID_RTU_QUIET_MS": bad, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
    proc = _subprocess.run([_sys.executable, "-c", _child], cwd=Path(__file__).resolve().parents[1], env=env,
                           stdout=_subprocess.PIPE, stderr=_subprocess.STDOUT, text=True, timeout=120)
    assert proc.returncode == 0, (bad, proc.stdout[-1500:])
    assert _json.loads(proc.stdout.strip().splitlines()[-1]) == [4000, 12600], (bad, proc.stdout)
_env = {k: v for k, v in os.environ.items() if not k.startswith("RC_RAPID_BRIDGE_TIMEOUT")}
_env.update({"RC_MODBUS_DEVICE_TIMEOUT_MS": "5500", "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
_proc = _subprocess.run([_sys.executable, "-c", "from app import transport_store as t; print(t.DEFAULT_DEVICE_TIMEOUT_MS)"],
                        cwd=Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
                        stderr=_subprocess.STDOUT, text=True, timeout=120)
assert _proc.stdout.strip().splitlines()[-1] == "9000", _proc.stdout  # env não baixa abaixo do pior caso
print("RC_RAPID_BRIDGE_TIMEOUT/_<porta>/RTU_QUIET inválidos (inf, nan, abc, 1e400): padrão, sem quebrar: OK")

# Q01 rev 74: topo da faixa aceita (bridge 30 s + fila 60 s = 90 s) passa do teto do Rapid (30 s):
# o provisionamento (validate_for_transport) recusa e diz o que reduzir; nenhum timeoutMs cabe.
_top = (
    "import json; from app import db, transport_store as t; db.init_db(); t.init_transport_db(); "
    "g = {'id': 'g-top', 'tag': 'G-TOP', 'transport': 'reverse_tcp', 'listen_port': 15001, "
    "'controller_model': 'InteliGen 200'}; db.create_generator({**g, 'site': 'Lab', 'controller_type': 'COMAP', 'modbus_unit': 1}); "
    "out = {'worst': t.bridge_worst_case_ms(g), 'default': t.default_timeout_ms(g)}\n"
    "try:\n t.validate_for_transport(g, t.get_transport_config('g-top')); out['validate'] = 'aceito'\n"
    "except ValueError as e:\n out['validate'] = str(e)\n"
    "t._assert_not_actively_bound = lambda i: None\n"
    "try:\n t.set_transport_config('g-top', {'timeoutMs': 30000}, 'x'); out['set'] = 'aceito'\n"
    "except ValueError as e:\n out['set'] = str(e)\n"
    "out['flag'] = t.get_transport_config('g-top')['rapidTimeoutBelowBridgeWorstCase']\n"
    "print(json.dumps(out, ensure_ascii=False))"
)
with tempfile.TemporaryDirectory(prefix="rc-m4top-", ignore_cleanup_errors=True) as _tmp_top:
    _env = {k: v for k, v in os.environ.items() if not k.startswith("RC_RAPID_BRIDGE_TIMEOUT")}
    _env.update({"RC_RAPID_BRIDGE_TIMEOUT": "30", "RC_BRIDGE_QUEUE_TIMEOUT": "60",
                 "RC_DATA_DIR": _tmp_top, "RC_DB_FILE": str(Path(_tmp_top) / "top.db"),
                 "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
    _proc = _subprocess.run([_sys.executable, "-c", _top], cwd=Path(__file__).resolve().parents[1], env=_env,
                            stdout=_subprocess.PIPE, stderr=_subprocess.STDOUT, text=True, timeout=120)
    assert _proc.returncode == 0, _proc.stdout[-2000:]
    _out = _json.loads(_proc.stdout.strip().splitlines()[-1])
assert _out["worst"] == 90000 and _out["default"] == 30000, _out
assert "excede o teto do timeout do Rapid (30000 ms)" in _out["validate"], _out
assert "RC_BRIDGE_QUEUE_TIMEOUT" in _out["validate"] and "provisionamento recusado" in _out["validate"], _out
assert "timeout da bridge" in _out["set"] or "pior caso da bridge" in _out["set"], _out  # nenhum valor cabe
assert _out["flag"] is True, _out
print("Bridge 30 s + fila 60 s (pior caso 90 s > teto 30 s): provisionamento recusado com o que reduzir: OK")

# Pior caso que cabe no teto mas timeout gravado abaixo dele: provisionamento também recusa.
with db.connect() as conn:
    conn.execute("DELETE FROM generator_transport_config WHERE generator_id='gen-mbap'")
    conn.execute(
        "INSERT INTO generator_transport_config(generator_id,config_json,updated_by,updated_at) "
        "VALUES ('gen-mbap','{\"timeoutMs\": 5500}','legado',0)"
    )
try:
    transport_store.validate_for_transport(MBAP, transport_store.get_transport_config("gen-mbap"))
    raise AssertionError("provisionamento aceito com timeout gravado 5500 < pior caso 8000")
except ValueError as exc:
    assert "não cobre o pior caso da bridge (8000 ms)" in str(exc), exc
assert transport_store.validate_for_transport(MBAP, {}) is True  # padrão 9000 cobre
print("Timeout gravado abaixo do pior caso: provisionamento recusado; padrão cobre: OK")
print("RC Geradores timeout do Rapid contra o pior caso da bridge (FAB-0109 M4): OK")
