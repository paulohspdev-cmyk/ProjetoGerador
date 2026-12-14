"""RCG-09 CR-04: controllerType vem do fabricante do Controller Pack/catálogo, sem mudar comando.

Antes, a lista de marcadores de schemas.py não reconhecia "InteliCompact NT", "IG-NT" e
"InteliLite 4 AMF 25": o cadastro gravava GENERIC, o que desligava as sentinelas ComAp, a
ambiguidade do barramento de rede e a identidade ComAp.

Restrição da missão (M01): a correção NÃO pode mudar permissão de comando nem habilitar
comando em modelo sem homologação. A prova (seção 2): para todo modelo do catálogo e dos packs,
em todo transporte homologado, as capacidades efetivas são idênticas com a classificação antiga
e a nova, no pior caso (online, com binding, todas as flags RC_ENABLE_*_CONTROL ligadas e o
gerador em todas as allowlists).
"""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-cr04-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")
for flag in ("IG4_PROD", "IG4_LAB", "DSE_LAB", "IGNT_BASEBOX", "IL4_AMF25", "ICNT", "IG200"):
    os.environ[f"RC_ENABLE_{flag}_CONTROL"] = "1"

from app import controller_library, icnt, ig4_lab, ig4_prod, ignt_basebox, il4_amf25, dse_lab, rapid  # noqa: E402
from app import schemas  # noqa: E402
from app.schemas import GeneratorCreate  # noqa: E402

for module in (ig4_prod, ig4_lab, dse_lab, ignt_basebox, il4_amf25, icnt):
    module.allowlist = lambda: {"gen-cr04", "g-cr04"}  # pior caso: o alvo está em toda allowlist


def record(controller: str, transport: str, controller_type: str | None = None) -> dict:
    extra = {} if transport == "reverse_tcp" else {"ip": "10.0.0.1" if transport != "modbus_rtu_serial" else "/dev/ttyUSB0"}
    payload = GeneratorCreate(
        tag="G-CR04", site="T", controller=controller, transport=transport,
        listenPort=15000 if transport == "reverse_tcp" else 0, modbusUnit=1,
        controllerType=controller_type, **extra,
    )
    return payload.to_db()


# 1) classificação pelo fabricante do pack/catálogo
expected = {
    "InteliCompact NT": "COMAP", "IG-NT": "COMAP", "InteliLite 4 AMF 25": "COMAP",
    "InteliGen NT BaseBox": "COMAP", "InteliGen 200": "COMAP", "AMF 25": "COMAP",
    "DSE5210": "DSE", "DSE GenComm Genset": "DSE", "DSE8610 MKII": "DSE",
    "Controladora Sem Pack 9000": "GENERIC",
}
for controller, controller_type in expected.items():
    got = record(controller, "reverse_tcp")["controller_type"]
    assert got == controller_type, (controller, got)
assert record("IG-NT", "reverse_tcp", controller_type="generic")["controller_type"] == "GENERIC"
print("1) controllerType pelo fabricante do pack; explícito prevalece; sem pack = GENERIC: OK")

# 2) prova: nenhuma capacidade de comando muda, no pior caso, para nenhum modelo
models = {str(row.get("model")) for row in controller_library.controller_catalog_with_state() if row.get("model")}
models |= {str(pack.get("model")) for pack in controller_library.list_controller_packs() if pack.get("model")}
models |= {f"ComAp {m}" for m in ("IG4 200", "InteliGen4 200", "IG-NT", "InteliCompact NT")}
checked = changed_type = 0
for model in sorted(models):
    pack = controller_library.pack_for_model(model) or {}
    for transport in pack.get("transports") or ["reverse_tcp"]:
        legacy = record(model, transport, controller_type=schemas.legacy_controller_type(model))
        current = record(model, transport)
        changed_type += legacy["controller_type"] != current["controller_type"]
        for item in (legacy, current):
            item.update(id="gen-cr04", rapid_device_num=201, enabled=1, host=item.get("host") or "10.0.0.1")
        caps_legacy = rapid._effective_capabilities(legacy, "online", True)
        caps_current = rapid._effective_capabilities(current, "online", True)
        assert caps_legacy == caps_current, (model, transport, caps_legacy, caps_current)
        for module in (ig4_prod, ig4_lab, dse_lab, ignt_basebox, il4_amf25, icnt):
            assert module.is_target(legacy) == module.is_target(current), (model, transport, module.__name__)
        assert legacy["controller_model"] == current["controller_model"], (model, legacy, current)
        checked += 1
assert checked > 200 and changed_type > 0, (checked, changed_type)
print(f"2) {checked} combinações modelo×transporte: capacidades e alvos de comando idênticos "
      f"no pior caso ({changed_type} reclassificadas): OK")

# 3) Exceção travada (decisão M01; pendência do diretor: homologação de comando IG4 em campo).
#    Os nomes IG4 mantêm exatamente a classificação anterior, qualquer que seja; o nome do
#    catálogo "IG4 200" (formulário) segue GENERIC, fora dos alvos IG4 e sem START/STOP no pior
#    caso. Remover a exceção sem a homologação faz esta seção (e a seção 2) falhar.
for model in ("IG4 200", "InteliGen4 200", "ComAp IG4 200"):
    assert record(model, "reverse_tcp")["controller_type"] == schemas.legacy_controller_type(model), model
form_ig4 = record("IG4 200", "reverse_tcp")
assert form_ig4["controller_type"] == "GENERIC", form_ig4["controller_type"]
form_ig4.update(id="gen-cr04", rapid_device_num=201, enabled=1)
assert not ig4_prod.is_target(form_ig4) and not ig4_lab.is_target(form_ig4)
caps = rapid._effective_capabilities(form_ig4, "online", True)
assert not caps["start"] and not caps["stop"], caps
print("3) exceção IG4 travada: classificação anterior; 'IG4 200' do formulário GENERIC, fora dos "
      "alvos IG4 e sem START/STOP no pior caso (decisão M01; pendência do diretor): OK")
print("RCG-09 CR-04 controllerType sem mudança de comando: OK")
