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
cfg = transport_store.get_transport_config("gen-mbap")  # padrão 5500 < 8000
assert cfg["timeoutMs"] == 5500 and cfg["rapidTimeoutBelowBridgeWorstCase"] is True, cfg
print("Configuração publica bridgeWorstCaseMs e avisa quando o timeout efetivo não o cobre: OK")
print("RC Geradores timeout do Rapid contra o pior caso da bridge (FAB-0109 M4): OK")
