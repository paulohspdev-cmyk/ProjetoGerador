"""FAB-0123: DSE comunicando com alarme não é offline, e o alarme ativo é explicado.

Caso real (FAB-0122): G-191 (DSE6120 MKII) com Rapid Normal, 0 erros, telemetria fresca e
controller_status_flags_raw = 4096 (0x1000) -> "alerta" sem explicação.

Prova:
1. bitfield page 3/offset 6: cada bit de alarme (0x0400/0x0800/0x1000/0x2000) vira texto e
   severidade; 0x0200 (telemetry alarm) e bits fora da máscara não são alarme;
   valor não inteiro ou fora de 16 bits não afirma nada (bitfield não tem sentinela);
2. page 154 (DSE61xx MKII): palavra com 4 condições de 4 bits decodifica o alarme exato
   (ex.: "Emergency stop (parada)"), alarm_count = quantidade real; condição 5 (reservada)
   ignorada e 10 (indicação) só informativa, nunca alarme (Q01 rev 92); página incompleta ou
   modelo sem mapa não decodifica por nome (nada inventado);
3. card do G-191: status "alerta", communicating=True, communication="online",
   alarmState com o texto do Shutdown; sem a page 154 diz que o alarme específico não foi lido;
4. telemetria antiga (stale) ou sem resposta da controladora não é "comunicando";
5. dashboard: o G-191 conta em communicating e onlineWithAlarm, e continua em alerts.
6. só leitura: o módulo não tem caminho de escrita (nenhum FC05/06/15/16 nem write/reset).
"""
import os
import re
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-dse-alarm-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "dse-alarm.db")

from app import db, domain_store, rapid  # noqa: E402
from app import rapid as dse_alarms  # decodificador DSE vive em rapid.py  # noqa: E402

db.init_db()
domain_store.init_domain_db()

G191 = {
    "id": "gen-191",
    "tag": "G-191",
    "enabled": 1,
    "controller_type": "DSE",
    "controller_model": "DSE6120 MKII",
    "listen_port": 15191,
}

# 1) bitfield
assert dse_alarms.dse_status_flag_alarms(4096) == [
    {"code": "0x1000", "kind": "shutdown", "severity": "fault", "text": "Parada por alarme (Shutdown)"}
]
assert [a["kind"] for a in dse_alarms.dse_status_flag_alarms(0x3C00)] == [
    "control_unit_failure", "shutdown", "electrical_trip", "warning"
]
assert dse_alarms.dse_status_flag_alarms(0x0200) == [] and dse_alarms.dse_status_flag_alarms(0x0001) == []
assert len(dse_alarms.dse_status_flag_alarms(65535)) == 4  # bitfield: 0xFFFF é valor, como na main
for bad in (12.5, "x", None, -1, 0x10000, float("nan")):
    assert dse_alarms.dse_status_flag_alarms(bad) is None, bad
print("1) bitfield page 3/offset 6: Warning/Electrical Trip/Shutdown/Control Unit Failure com texto e "
      "severidade; 0x0200 e valor não inteiro/fora de 16 bits não são alarme: OK")


# 2) page 154
def page154(**words):
    values = {f"dse_named_alarm_{i}": 0x1111 for i in range(1, 16)}  # tudo "inactive"
    values["dse_named_alarm_count"] = 60
    values.update(words)
    return values


assert dse_alarms.dse_named_alarms(G191, page154()) == []
named = dse_alarms.dse_named_alarms(G191, page154(dse_named_alarm_1=0x3111, dse_named_alarm_3=0x1121))
assert [(a["name"], a["condition"]) for a in named] == [
    ("Emergency stop", "shutdown"), ("Battery low voltage", "warning")
], named
assert named[0]["text"] == "Emergency stop (parada)" and named[1]["severity"] == "warning"
incomplete = page154(); incomplete.pop("dse_named_alarm_9")
assert dse_alarms.dse_named_alarms(G191, incomplete) is None
assert dse_alarms.dse_named_alarms(G191, page154(dse_named_alarm_2=0xFFFF)) == []  # 0xF = unimplemented
assert dse_alarms.dse_named_alarms(G191, page154(dse_named_alarm_2="x")) is None
# o filtro de sentinela do overlay não descarta as palavras da page 154 nem o bitfield
for key in ("dse_named_alarm_2", "dse_named_alarm_count", "controller_status_flags_raw"):
    assert not rapid._is_undefined_raw(G191, key, 65535), key
assert rapid._is_undefined_raw(G191, "oil_pressure", 65535)  # instrumentação continua filtrada
other = {**G191, "controller_model": "DSE7320 MKII"}
assert dse_alarms.dse_named_alarms(other, page154(dse_named_alarm_1=0x3111)) is None
values = {"controller_status_flags_raw": 4096, **page154(dse_named_alarm_1=0x3111)}
assert rapid._derive_dse_status(G191, values) == ["alarm_active", "alarm_count"]
assert values["alarm_active"] == 1 and values["alarm_count"] == 1
state = dse_alarms.dse_alarm_state(G191, values)
assert state["source"] == "dse_page154" and state["text"] == "Emergency stop (parada)", state
# Q01 rev 92: condição 5 é RESERVADA (ignorada) e 10 é INDICAÇÃO (só informativa, não é alarme).
reserved_and_indication = page154(dse_named_alarm_1=0x5111, dse_named_alarm_9=0x111A)  # Emergency stop=5, Maintenance=10
assert dse_alarms.dse_named_alarms(G191, reserved_and_indication) == []
indications = dse_alarms.dse_named_indications(G191, reserved_and_indication)
assert [(i["name"], i["condition"], i["severity"]) for i in indications] == [
    ("Maintenance alarm", "active_indication", "info")
], indications
values = {"controller_status_flags_raw": 0, **reserved_and_indication}
rapid._derive_dse_status(G191, values)
assert values["alarm_active"] == 0 and values["alarm_count"] == 0, values
state = dse_alarms.dse_alarm_state(G191, values)
assert not state["active"] and state["named"] == [] and state["text"] == "", state
assert state["indications"][0]["text"] == "Maintenance alarm (indicação)"
values = {"controller_status_flags_raw": 0, **page154(dse_named_alarm_1=0x5311, dse_named_alarm_9=0x111A)}
rapid._derive_dse_status(G191, values)  # só o Low oil pressure (3) conta: 1 alarme, não 3
assert values["alarm_active"] == 1 and values["alarm_count"] == 1, values
assert [a["name"] for a in dse_alarms.dse_named_alarms(G191, values)] == ["Low oil pressure"]
print("2b) page 154: condição 5 (reservada) ignorada e 10 (indicação) só informativa, fora de "
      "alarm_active/alarm_count/texto do alarme: OK")
print("2) page 154 (DSE61xx MKII): alarme exato por nome e condição, alarm_count real; página "
      "incompleta, palavra inválida ou modelo sem mapa não decodifica por nome: OK")


# 3) card do G-191 (dados do FAB-0122)
def card(values, *, controller="responding", stale=False, status=None):
    values = dict(values)
    rapid._derive_dse_status(G191, values)
    if status is None:
        status = "fault" if values.get("alarm_active") else "online"
    return rapid._frontend_generator(
        G191,
        values,
        status,
        defined=sorted(values),
        configured_metrics=sorted(values),
        binding_present=True,
        health={"transport": "connected", "controller": controller, "telemetry": "fresh"},
        telemetry_at=1,
        telemetry_stale=stale,
    )


live = {"controller_mode_raw": 0, "controller_status_flags_raw": 4096, "battery_voltage": 12.4, "fuel_level": 100}
row = card(live)
assert row["status"] == "alerta" and row["communicating"] is True and row["communication"] == "online", row
assert row["alarms"] == 1
alarm = row["alarmState"]
assert alarm["active"] and alarm["source"] == "dse_status_flags" and alarm["acknowledgeLocally"]
assert alarm["flags"][0]["kind"] == "shutdown" and alarm["named"] is None
assert alarm["text"].startswith("Parada por alarme (Shutdown)") and "page 154 não lida" in alarm["text"], alarm
with_page = card({**live, **page154(dse_named_alarm_4=0x1311)})  # Fail to start = shutdown
assert with_page["alarmState"]["text"] == "Fail to start (parada)" and with_page["alarms"] == 1, with_page["alarmState"]
healthy = card({**live, "controller_status_flags_raw": 0})
assert healthy["status"] == "online" and healthy["communicating"] and not healthy["alarmState"]["active"]
assert healthy["alarms"] == 0
print("3) G-191 com 0x1000: status 'alerta' + communicating=True (comunicação online), texto "
      "'Parada por alarme (Shutdown)' e aviso de que o alarme específico exige a page 154; com a "
      "page 154 o card diz o alarme exato: OK")

# 4) sem comunicação comprovada não é "comunicando"
assert card(live, stale=True, status="fault")["communicating"] is False
assert card(live, stale=True, status="fault")["alarmState"] is None  # alarme antigo não é afirmado
assert card(live, controller="unknown", status="fault")["communicating"] is False
off = card(live, controller="unknown", status="offline")
assert off["communicating"] is False and off["communication"] == "offline"
comap = rapid._frontend_generator(
    {**G191, "controller_type": "ComAp"}, {"rpm": 0}, "online", defined=["rpm"], configured_metrics=["rpm"],
    binding_present=True, health={"controller": "responding"}, telemetry_at=1,
)
assert comap["communicating"] is True and comap["alarmState"] is None
print("4) telemetria stale ou controladora sem resposta: communicating=False e alarme antigo não "
      "afirmado; outros fabricantes sem alarmState: OK")

# 5) dashboard
summary = rapid.dashboard([row, healthy, off])
assert summary["online"] == 1 and summary["alerts"] == 1 and summary["offline"] == 1, summary
assert summary["communicating"] == 2 and summary["onlineWithAlarm"] == 1, summary
print("5) dashboard: G-191 em communicating e onlineWithAlarm (não some como offline) e "
      "continua em alerts: OK")

# 6) só leitura: o decodificador não tem caminho de escrita
import inspect  # noqa: E402

source = "\n".join(
    inspect.getsource(fn)
    for fn in (rapid._dse_word, rapid.dse_status_flag_alarms, rapid.dse_named_alarms, rapid.dse_alarm_state,
               rapid._derive_dse_status)
)
code = re.sub(r'"""[\s\S]*?"""', "", source)
code = re.sub(r"#[^\n]*", "", code)  # comentários não são código
assert not re.search(r"write|reset|FC0?[56]\b|FC1[56]\b|socket|subprocess|requests", code, re.I), "caminho de escrita"
print("6) o decodificador DSE só decodifica valores já lidos por FC03; nenhuma escrita/reset ao gerador: OK")
print("FAB-0123 estado de alarme DSE: OK")

# RCG-08 F05-02: sentinela documentada do InteliGen 200 = N/D (mesma família de filtro).
import subprocess as _f0502_subprocess  # noqa: E402
import sys as _f0502_sys  # noqa: E402
from pathlib import Path as _F0502Path  # noqa: E402

_f0502 = _f0502_subprocess.run(
    [_f0502_sys.executable, str(_F0502Path(__file__).resolve().parent / "ig200_sentinel_nd.py")],
    cwd=_F0502Path(__file__).resolve().parents[1], stdout=_f0502_subprocess.PIPE,
    stderr=_f0502_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _f0502.returncode == 0, _f0502.stdout
print("IG200 sentinela = N/D (RCG-08 F05-02): OK")

# RCG-08 F06-03: sem canal de alarme, a API envia alarms=None (N/D), nunca 0.
import subprocess as _f0603_subprocess  # noqa: E402
import sys as _f0603_sys  # noqa: E402

_f0603 = _f0603_subprocess.run(
    [_f0603_sys.executable, str(Path(__file__).resolve().parent / "alarms_absent_null.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_f0603_subprocess.PIPE,
    stderr=_f0603_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _f0603.returncode == 0, _f0603.stdout
print("alarms ausente = None (RCG-08 F06-03): OK")
