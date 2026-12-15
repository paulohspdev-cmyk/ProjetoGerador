"""G-246 alias regression, entirely local and mocked."""
from app import rapid
from unittest.mock import patch
from types import SimpleNamespace

generator = {"id": "gen-test", "tag": "TEST", "enabled": True, "controller_type": "COMAP", "controller_model": "IG-NT", "transport": "modbus_tcp_direct", "modbus_unit": 1, "rapid_device_num": 230, "listen_port": 0}
binding = {"generator_id": "gen-test", "controller_type": "COMAP", "controller_model": "IG-NT", "transport": "modbus_tcp_direct", "modbus_unit": 1, "rapid_device_num": 230, "listen_port": 0}

# G-246 has an established D+ register and historical channel; the cards use the
# canonical alternator key. Do not change the physical channel or invent freshness.
g246 = {**generator, "controller_model": "InteliLite 4 AMF 9 (G-246)"}
source = {"dplus_voltage": 14.2}
row = rapid._frontend_generator(g246, source, "online", defined=["dplus_voltage"],
    configured_metrics=["dplus_voltage"], binding_present=True,
    health={"controller": "responding"}, metric_at={"dplus_voltage": 123456789})
assert row["alternatorVoltage"] == 14.2
assert row["metrics"]["alternator_voltage"] == 14.2
assert row["metricStates"]["alternator_voltage"]["at"] == 123456789
assert row["metricUnits"]["alternator_voltage"] == "V"
assert "alternator_voltage" in row["definedMetrics"]
assert source == {"dplus_voltage": 14.2}
row = rapid._frontend_generator(g246, {}, "offline", configured_metrics=["dplus_voltage"], binding_present=True)
assert row["alternatorVoltage"] is None and "alternator_voltage" not in row["definedMetrics"]
row = rapid._frontend_generator(g246, source, "offline", configured_metrics=["dplus_voltage"],
    stale_metrics=["dplus_voltage"], telemetry_stale=True, binding_present=True)
assert row["metricStates"]["alternator_voltage"]["lastKnown"] and not row["metricStates"]["alternator_voltage"]["defined"]
row = rapid._frontend_generator(g246, {**source, "alternator_voltage": 13.0}, "online",
    defined=["dplus_voltage", "alternator_voltage"], configured_metrics=["dplus_voltage", "alternator_voltage"], binding_present=True)
assert row["alternatorVoltage"] == 13.0
assert rapid._display_metric_alias(generator, ["dplus_voltage"]) == {}
# Trend must resolve the same physical channel and reject documented invalid values.
import json as _alias_json
alias_binding = {**binding, "controller_model": g246["controller_model"], "channels": {"dplus_voltage": {"cnl": 9876, "scale": .1}}}
with patch.object(rapid, "load_bindings", return_value=[alias_binding]), patch.object(rapid, "_reader_ready", return_value=""), patch.object(rapid.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=_alias_json.dumps({"points": [{"defined": True, "val": 142}, {"defined": True, "val": -32768}, {"defined": True, "val": 400}]}))) as reader:
    offered = {x["key"]: x["cnl"] for x in rapid.available_metrics(g246)}
    assert offered == {"dplus_voltage": 9876, "alternator_voltage": 9876}
    trend = rapid.trend_for_generator(g246, "alternator_voltage")
    assert trend["cnl"] == 9876 and trend["metric"] == "alternator_voltage"
    assert [p["value"] for p in trend["points"]] == [14.2]
    assert reader.call_args.args[0][5] == "9876"
print("G-246 D+ alias: metric state, stale, history channel and invalid values OK")

# Factor de potência por fase também é adimensional; rejeitar sentinela/escala
# errada no card e no histórico.
for key in ("power_factor_l1", "power_factor_l2", "power_factor_l3"):
    assert rapid._metric_value_in_documented_range(generator, key, -0.95)
    assert not rapid._metric_value_in_documented_range(generator, key, 327.67)
