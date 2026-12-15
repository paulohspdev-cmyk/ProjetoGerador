"""Documentary IG4 expansion: no controller or network access."""
import hashlib
import json
from pathlib import Path
from xml.etree import ElementTree as ET

import jsonschema

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'controllers/production/comap/ig4-200'
pack = json.loads((BASE / 'manifest.json').read_text())
jsonschema.validate(pack, json.loads((ROOT / 'controllers/schema/controller-pack-v4.schema.json').read_text()))
assert hashlib.sha256((BASE / pack['mapping']['sourceFile']).read_bytes()).hexdigest() == pack['mapping']['sourceSha256']
assert {k for k, v in pack['capabilities'].items() if v} == {'telemetry'}
xml = ET.parse(ROOT / pack['rapid']['template'])
old = ET.parse(ROOT / 'rapid/templates/DrvModbus_RC_IG4_200.xml')
assert xml.findtext('Options/ZeroAddr') == 'true' and not xml.findall('.//Cmd')
def group_spec(g):
    return g.attrib, [e.attrib for e in g]

assert [group_spec(g) for g in xml.findall('.//ElemGroup')[:len(old.findall('.//ElemGroup'))]] == [group_spec(g) for g in old.findall('.//ElemGroup')]
channels = {c['tagCode']: c for c in pack['rapid']['channels']}
assert len(channels) == len(xml.findall('.//Elem')) == 37
assert set(channels) == {e.attrib['tagCode'] for e in xml.findall('.//Elem')}
expected = {'power_factor_l1': (1016, .01, -1, 1), 'power_factor_l2': (1017, .01, -1, 1), 'power_factor_l3': (1018, .01, -1, 1), 'maintenance_hours': (1294, 1, -10000, 10000), 'maintenance_2_hours': (1295, 1, -10000, 10000), 'maintenance_3_hours': (1296, 1, -10000, 10000)}
for g in xml.findall('.//ElemGroup'):
    address = int(g.attrib['address'])
    for e in g:
        assert e.attrib['readOnly'] == 'true'
        c = channels[e.attrib['tagCode']]
        k = c['key']
        if k in expected:
            r = pack['mapping']['registers'][k]
            assert (address, c['scale'], r['validMin'], r['validMax']) == expected.pop(k)
            assert r['address'] == address and r['scale'] == c['scale'] and r['count'] == 1
            assert e.attrib['type'] == 'short' and g.attrib['dataBlock'] == 'HoldingRegisters'
            assert k in pack['documentedTelemetry'] and k not in pack['validatedTelemetry']
            assert not r['validMin'] <= -32768 * c['scale'] <= r['validMax']
        address += 2 if e.attrib['type'] in ('int', 'uint') else 1
assert not expected
print('IG4: 6 registros documentados, preservação dos 31 anteriores e somente leitura: OK')
