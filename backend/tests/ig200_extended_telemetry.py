"""Verify supplementary IG200 telemetry against the retained export, no I/O to devices."""
import hashlib
import json
from pathlib import Path
from xml.etree import ElementTree as ET
import jsonschema

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'controllers/production/comap/inteligen-200'
p = json.loads((BASE / 'manifest.json').read_text())
jsonschema.validate(p, json.loads((ROOT / 'controllers/schema/controller-pack-v4.schema.json').read_text()))
m = p['modbusMapping']
assert hashlib.sha256((BASE / m['sourceFile']).read_bytes()).hexdigest() == m['sourceSha256']
xml = ET.parse(ROOT / p['rapid']['template'])
old = ET.parse(ROOT / 'rapid/templates/DrvModbus_RC_IG200.xml')
def specs(x):
    return [(g.attrib, [e.attrib for e in g]) for g in x.findall('.//ElemGroup')]
assert specs(xml)[:-1] == specs(old)
assert xml.findtext('Options/ZeroAddr') == 'true' and not xml.findall('.//Cmd')
expected = {'power_factor_l1': (1032, .01), 'power_factor_l2': (1033, .01), 'power_factor_l3': (1034, .01), 'maintenance_2_hours': (1242, 1), 'maintenance_3_hours': (1243, 1)}
channels = {c['tagCode']: c for c in p['rapid']['channels']}
for group in xml.findall('.//ElemGroup'):
    addr = int(group.attrib['address'])
    for e in group:
        assert e.attrib['readOnly'] == 'true'
        c = channels.get(e.attrib['tagCode'], {})
        k = c.get('key')
        if k in expected:
            r = m['registers'][k]
            assert (addr, c['scale']) == expected.pop(k)
            assert (r['address'], r['scale']) == (addr, c['scale'])
            assert not r['validMin'] <= -32768 * c['scale'] <= r['validMax']
            assert k in p['documentedTelemetry'] and k not in p['validatedTelemetry']
            assert e.attrib['type'] == 'short'
        addr += 2 if e.attrib['type'] in ('int','uint') else 1
assert not expected
assert len(channels) == 52
print('IG200: 5 canais documentais, grupos originais e somente leitura preservados: OK')
