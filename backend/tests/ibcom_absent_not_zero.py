"""RCG-08 Fase 05 / FAB-0125-L121: ausência de medição no IB-COM nunca vira 0.

Caso da auditoria: G-127 mostrava "0,0 V / 0,00 Hz" na rede. Validação com dados de teste:
- célula vazia, "####", "---", "N/A" ou ausente -> métrica AUSENTE (nunca 0);
- "0" / "0,0" lido da controladora -> 0 medido (valor recebido da fonte, exibido como tal);
- a API repassa ausente como None em mains/gen (sem default 0).
Se "0 V" na barra significa rede caída ou entrada não ligada depende da instalação: pendente de
homologação em campo (a controladora reporta 0 nos dois casos).
"""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-ibcom-absent-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "absent.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-status.json")

from app import ibcom_web, rapid  # noqa: E402


def page(rows):
    body = "".join(f"<tr><td>{label}</td><td>{value}</td></tr>" for label, value in rows)
    return f"<html><body><table><tr><th>Scada</th><th>x</th></tr>{body}</table></body></html>"


PAGES = {
    "values5.htm": page([("RPM", "1500"), ("Gen freq", "60,0"), ("Gen V L1-N", "127")]),
    "values6.htm": page([("Bus V L1-N", ""), ("Bus V L2-N", "####"), ("Bus V L3-N", "---")]),
    "values7.htm": page([("Bus freq", "N/A"), ("Gen V L2-N", "0"), ("Gen V L3-N", "0,0")]),
}


class FakeSession(ibcom_web._Session):
    def page(self, path):  # dados de teste; nenhuma rede
        if path in PAGES:
            return PAGES[path]
        raise RuntimeError(f"{path}: página de teste ausente")


session = FakeSession({"id": "g-test", "host": "192.0.2.10"})
data = session.read()
values = data["values"]
for absent in ("mains_voltage_l1", "mains_voltage_l2", "mains_voltage_l3", "mains_frequency"):
    assert absent not in values, (absent, values[absent])
print("1) célula vazia / #### / --- / N/A na barra (rede) = métrica ausente, nunca 0: OK")

assert values["voltage_l2"] == 0 and values["voltage_l3"] == 0, values
assert values["voltage_l1"] == 127 and values["frequency"] == 60.0 and values["rpm"] == 1500
assert "current_l1" not in values  # rótulo ausente na página
print("2) '0' e '0,0' lidos da controladora = 0 medido; rótulo ausente = sem métrica: OK")

for raw in ("", " ", "####", "---", "N/A", "nan", "inf", "-inf", None):
    assert ibcom_web._number(raw) is None, raw
assert ibcom_web._number("0") == 0 and ibcom_web._number("0,0") == 0
print("3) _number: vazio/marcador/NaN/inf = None; zero só quando a fonte envia zero: OK")

# a API (forma do frontend) não preenche ausência com 0
source = Path(rapid.__file__).read_text(encoding="utf-8")
block = source[source.index('"mains": {'):source.index('"gen": {') + 400]
for key in ("mains_voltage_l1", "mains_voltage_l2", "mains_voltage_l3", "voltage_l1"):
    assert f'values.get("{key}")' in block, key
assert "or 0" not in block and ", 0)" not in block, "ausência preenchida com 0"
print("4) API: mains/gen = values.get(...) (ausente -> None), sem default 0: OK")
print("RCG-08 Fase 05 IB-COM ausência ≠ zero: OK")
