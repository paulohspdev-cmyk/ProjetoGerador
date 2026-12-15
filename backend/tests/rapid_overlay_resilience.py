from app import rapid
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path
import tempfile


generator = {
    "id": "gen-test",
    "tag": "GEN001",
    "name": "Gerador 1",
    "customer": "",
    "site": "Unidade Teste",
    "controller_type": "COMAP",
    "controller_model": "InteliGen 200",
    "transport": "reverse_tcp",
    "host": "",
    "listen_port": 15001,
    "modbus_unit": 1,
    "rapid_device_num": 200,
    "nominal_power_kw": 500.0,
    "fuel_capacity_l": 550.0,
    "enabled": True,
}

binding = {
    "generator_id": generator["id"],
    "tag": generator["tag"],
    "controller_type": "COMAP",
    "controller_model": "InteliGen 200",
    "transport": "reverse_tcp",
    "listen_port": 15001,
    "modbus_unit": 1,
    "rapid_device_num": 200,
    "channels": {
        "rpm": {"cnl": 1001, "scale": 1},
        "frequency": {"cnl": 1002, "scale": 1},
        "fuel_level": {"cnl": 1003, "scale": 1},
        "maintenance_hours": {"cnl": 1004, "scale": 1},
        "run_hours": {"cnl": 1005, "scale": 1},
        "nominal_power_kw": {"cnl": 1006, "scale": 1},
        "fuel_capacity_l": {"cnl": 1007, "scale": 1},
    },
}

original_load_bindings = rapid.load_bindings
original_read_channels = rapid.read_channels
original_bridge_status = rapid._load_bridge_status
original_get_snapshot = rapid.db.get_telemetry_snapshot
original_save_snapshot = rapid.db.save_telemetry_snapshot
snapshots = {}

try:
    rapid.load_bindings = lambda: [binding]
    rapid.db.get_telemetry_snapshot = lambda generator_id: snapshots.get(generator_id)
    rapid.db.save_telemetry_snapshot = lambda generator_id, values, defined: snapshots.update(
        {
            generator_id: {
                "values": {**snapshots.get(generator_id, {}).get("values", {}), **values},
                "defined": sorted(
                    set(snapshots.get(generator_id, {}).get("defined", [])) | set(defined)
                ),
                "updated_at": 123456789,
            }
        }
    )
    rapid._load_bridge_status = lambda: {
        "updatedAt": 9999999999,
        "ports": [
            {
                "remotePort": 15001,
                "connected": True,
                "lastRxAt": 9999999999,
                "lastTxAt": 9999999999,
                "timeouts": 0,
                "errors": 0,
            }
        ],
    }

    # Um canal periférico válido não pode declarar a controladora ONLINE quando
    # a métrica de saúde configurada (RPM) está inválida.
    rapid.read_channels = lambda _nums: (
        {
            1001: {"val": None, "stat": 1, "defined": True},
            1002: {"val": 60.0, "stat": 1, "defined": True},
        },
        "",
    )
    rows = rapid.overlay_generators([generator])
    assert len(rows) == 1
    assert rows[0]["tag"] == "GEN001"
    assert rows[0]["status"] == "alerta"
    assert rows[0]["frequency"] == 60.0
    assert rows[0]["health"]["transport"] == "connected"
    assert rows[0]["health"]["controller"] == "partial"
    assert "rpm" in rows[0]["lastError"]

    # Com uma métrica de saúde válida, o mesmo equipamento pode ficar ONLINE.
    rapid.read_channels = lambda _nums: (
        {
            1001: {"val": 1500, "stat": 1, "defined": True},
            1002: {"val": 60.0, "stat": 1, "defined": True},
            1003: {"val": 516, "stat": 1, "defined": True},
            1004: {"val": 159, "stat": 1, "defined": True},
            1005: {"val": 1294.2, "stat": 1, "defined": True},
            1006: {"val": 600, "stat": 1, "defined": True},
            1007: {"val": 600, "stat": 1, "defined": True},
        },
        "",
    )
    rows = rapid.overlay_generators([generator])
    assert rows[0]["status"] == "online"
    assert rows[0]["health"]["controller"] == "responding"
    assert rows[0]["nominalPower"] == 600
    assert rows[0]["nominalPowerConfigured"] == 500
    assert rows[0]["nominalPowerSource"] == "telemetry"
    assert rows[0]["fuelCapacityLiters"] == 600
    assert rows[0]["fuelCapacityConfigured"] == 550
    assert rows[0]["fuelCapacitySource"] == "telemetry"

    # Ao perder comunicação, somente combustível, manutenção e horímetro
    # permanecem no card. Métricas instantâneas devem voltar a N/D.
    rapid.read_channels = lambda _nums: ({}, "falha de comunicação sintética")
    rows = rapid.overlay_generators([generator])
    assert rows[0]["status"] in {"offline", "alerta"}
    assert rows[0]["rpm"] is None
    assert rows[0]["frequency"] is None
    assert rows[0]["fuelLevel"] == 516
    assert rows[0]["maintenance"] == 159
    assert rows[0]["runHours"] == 1294.2
    assert rows[0]["nominalPower"] == 500
    assert rows[0]["nominalPowerConfigured"] == 500
    assert rows[0]["nominalPowerSource"] == "cadastral"
    assert rows[0]["fuelCapacityLiters"] == 550
    assert rows[0]["fuelCapacityConfigured"] == 550
    assert rows[0]["fuelCapacitySource"] == "cadastral"
    assert rows[0]["telemetryStale"] is True
    assert rows[0]["definedMetrics"] == []
    assert rows[0]["telemetrySource"] == "last_known"

    # Durante a primeira consulta após restart, manter apenas os três últimos
    # valores conhecidos como stale, sem simular uma amostra atual.
    rapid.read_channels = lambda _nums: ({}, "")
    rows = rapid.overlay_generators([generator])
    assert rows[0]["telemetryPending"] is True
    assert rows[0]["definedMetrics"] == []
    assert set(rows[0]["metrics"]) == {"fuel_level", "maintenance_hours", "run_hours"}
    assert set(rows[0]["staleMetrics"]) == set(rows[0]["metrics"])

    # Ausência de `val` nunca pode virar zero físico na normalização do reader.
    parsed = rapid._parse_reader_channels(
        {"channels": [{"cnl": 1001, "defined": True, "stat": 1}]}
    )
    assert parsed[1001]["defined"] is False
    assert parsed[1001]["val"] is None

    # Um pack sem métrica de health explícita permanece parcial, ainda que
    # algum canal periférico esteja definido.
    assert rapid._has_controller_health({"fuel_level": 50}, ["fuel_level"]) is False

    # Cold start sem snapshot não pode parecer telemetria atual nem last-known.
    # (Processo novo: também sem o snapshot em memória do gravador de fundo.)
    snapshots.clear()
    rapid._snapshot_latest.clear()
    rapid.read_channels = lambda _nums: ({}, "falha de comunicação sintética")
    rows = rapid.overlay_generators([generator])
    assert rows[0]["telemetryStale"] is True
    assert rows[0]["telemetrySource"] == "none"
    assert rows[0]["definedMetrics"] == []

    # Dashboard jamais pode repromover availableMetrics/última leitura quando
    # definedMetrics está explicitamente vazio ou a telemetria está expirada.
    stale_dashboard = rapid.dashboard(
        [
            {
                "status": "offline",
                "telemetryStale": True,
                "definedMetrics": [],
                "availableMetrics": ["rpm", "power_kw"],
                "rpm": 1500,
                "load": 50,
            }
        ]
    )
    assert stale_dashboard["running"] == 0
    assert stale_dashboard["loadKw"] == 0

    ig4_generator = {
        **generator,
        "controller_model": "IG4 200",
        "controller_type": "COMAP",
    }
    # O máximo 682 do export é configuracional daquele equipamento, não capacidade
    # universal do tanque. Leituras de outros IG4 (ex.: 991 L) continuam válidas.
    assert rapid._metric_value_in_documented_range(ig4_generator, "fuel_level", 682)
    assert rapid._metric_value_in_documented_range(ig4_generator, "fuel_level", 683)
    assert rapid._metric_value_in_documented_range(ig4_generator, "fuel_level", 1041)
    assert not rapid._metric_value_in_documented_range(ig4_generator, "fuel_level", -1)

    # Um binding pertencente a outro generator_id jamais pode ser adotado só por
    # coincidir porta, Unit e Rapid Device.
    foreign = {**binding, "generator_id": "gen-other"}
    assert rapid.binding_for(generator, [foreign]) is None

    # Binding legado sem dono continua migrável quando a identidade inteira bate.
    legacy = {**binding}
    legacy.pop("generator_id")
    assert rapid.binding_for(generator, [legacy]) is legacy

    # Defined channels remain cached after collector/transport loss. They must
    # not refresh snapshot timestamps or declare the controller online.
    rapid.read_channels = lambda _nums: ({1001: {"val": 0, "stat": 1, "defined": True}, 1002: {"val": 60, "stat": 1, "defined": True}}, "")
    before = dict(snapshots)
    with patch.object(rapid, "_collector_error", return_value="Coletor parado"):
        row = rapid.overlay_generators([generator])[0]
        assert row["telemetryStale"] is True and row["status"] != "online"
        assert snapshots == before
    rapid._load_bridge_status = lambda: {"updatedAt": rapid.time.time(), "ports": [{"remotePort": 15001, "connected": False}]}
    row = rapid.overlay_generators([generator])[0]
    assert row["telemetryStale"] is True and row["status"] == "offline"
    assert snapshots == before
    with patch.object(rapid, "production_mode", return_value=True), patch.object(rapid.subprocess, "run", return_value=SimpleNamespace(returncode=3, stdout="failed")):
        rapid._collector_cache.update(at=0.0, error="")
        assert rapid._collector_error()
    with patch.object(rapid, "production_mode", return_value=True), patch.object(rapid.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="active")):
        rapid._collector_cache.update(at=0.0, error="")
        assert rapid._collector_error() == ""
    with tempfile.TemporaryDirectory() as logdir, patch.dict(rapid.os.environ, {"RC_RAPID_COMM_LOG_DIR": logdir}), patch.object(rapid, "production_mode", return_value=True):
        log = Path(logdir) / "device200.txt"
        now = int(rapid.time.time())
        stamp = rapid.datetime.fromtimestamp(now).strftime("%d/%m/%Y %H:%M:%S")
        log.write_text(f"Status : Normal\nSession time : {stamp}\n")
        assert rapid._device_collection_at(generator) == (now, "")
        # Identical values with a current session remain fresh; HTTP calls do
        # not change the source timestamp. Old/undefined sessions fail closed.
        assert rapid._device_collection_at(generator) == (now, "")
        old = rapid.datetime.fromtimestamp(now - 120).strftime("%d/%m/%Y %H:%M:%S")
        log.write_text(f"Status : Normal\nSession time : {old}\n")
        assert rapid._device_collection_at(generator)[1]
        log.write_text(f"Status : Undefined\nSession time : {stamp}\n")
        assert rapid._device_collection_at(generator)[1]
        log.unlink()
        assert rapid._device_collection_at(generator)[1]

    # Mesmo uma exceção inesperada de binding/leitor deve preservar o inventário.
    rapid.load_bindings = lambda: (_ for _ in ()).throw(RuntimeError("falha sintética"))
    rows = rapid.overlay_generators([generator])
    assert len(rows) == 1
    assert rows[0]["tag"] == "GEN001"
    assert rows[0]["status"] == "offline"
    assert "Telemetria Rapid indisponível" in rows[0]["lastError"]
finally:
    rapid.load_bindings = original_load_bindings
    rapid.read_channels = original_read_channels
    rapid._load_bridge_status = original_bridge_status
    rapid.db.get_telemetry_snapshot = original_get_snapshot
    rapid.db.save_telemetry_snapshot = original_save_snapshot

# FAB-0097 R2: overlay em escala + produtor único + carimbo por métrica (processo isolado).
import os as _os
import subprocess as _subprocess
import sys as _sys

_env = {k: v for k, v in _os.environ.items() if not k.startswith("RC_") or k.startswith("RC_TEST_")}
_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
_scale = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "rapid_overlay_scale.py")],
    cwd=Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _scale.returncode == 0, _scale.stdout
print("\n".join(line for line in _scale.stdout.splitlines() if "mediana" in line))
print("Overlay em escala e snapshot com carimbo por métrica (FAB-0097 R2): OK")

# FAB-0099: IB-COM persistido pela API (coletor) e lido pelo worker em modo snapshot.
_ibcom = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "ibcom_snapshot_producer.py")],
    cwd=Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _ibcom.returncode == 0, _ibcom.stdout
print("Produtor de snapshot inclui IB-COM (FAB-0099): OK")

# RCG-08 Fase 05 (FAB-0125-L121): IB-COM sem medição nunca vira 0 até a API.
_absent = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "ibcom_absent_not_zero.py")],
    cwd=Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _absent.returncode == 0, _absent.stdout
print("IB-COM ausência ≠ zero (RCG-08 Fase 05): OK")

# FAB-0106 A7: janela de mutação gravada pelo provision (root) legível pela API/worker.
_mode = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "rapid_mutation_window_mode.py")],
    cwd=Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _mode.returncode == 0, _mode.stdout
print("Janela de mutação legível pela API/worker (FAB-0106 A7): OK")

print("RC Geradores overlay Rapid resiliente: OK")

# FAB-0109 M7: retirada do Rapid resistente a SIGTERM (processo separado).
_fab0109m7 = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "rapid_deprovision_sigterm.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _fab0109m7.returncode == 0, _fab0109m7.stdout
print("Retirada do Rapid resistente a SIGTERM (FAB-0109 M7): OK")

# FAB-0123: DSE comunicando com alarme não é offline; alarme ativo explicado (processo separado).
_fab0123 = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "dse_alarm_state.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _fab0123.returncode == 0, _fab0123.stdout
print("DSE comunicando com alarme explicado (FAB-0123): OK")

# G-246: reuse D+ source for the canonical alternator card and history.
_f10_alias = _subprocess.run(
    [_sys.executable, str(Path(__file__).with_name("rapid_dplus_alias.py"))],
    cwd=Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=60, check=False,
)
assert _f10_alias.returncode == 0, _f10_alias.stdout
print(_f10_alias.stdout.strip())
