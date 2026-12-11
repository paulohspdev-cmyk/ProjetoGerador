from app.power_topology import (
    POWER_TOPOLOGY_GENSET_ONLY,
    POWER_TOPOLOGY_MAINS,
    topology_from_configured_metrics,
)

assert topology_from_configured_metrics([], False) is None
assert topology_from_configured_metrics([], True) is None
assert topology_from_configured_metrics(["rpm", "frequency", "gcb_closed"], True) == (
    POWER_TOPOLOGY_GENSET_ONLY,
    "binding",
)
assert topology_from_configured_metrics(["rpm", "mains_frequency"], True) == (
    POWER_TOPOLOGY_MAINS,
    "binding",
)
assert topology_from_configured_metrics(["mcb_closed", "gcb_closed"], True) == (
    POWER_TOPOLOGY_MAINS,
    "binding",
)

assert topology_from_configured_metrics(
    ["rpm", "mains_frequency", "mains_voltage_l1"],
    True,
    mains_bus_ambiguous=True,
) is None

# FAB-0097 R2: topologia/catálogo em cache (processo e banco isolados).
import os as _os
import subprocess as _subprocess
import sys as _sys
from pathlib import Path as _Path

_env = {k: v for k, v in _os.environ.items() if not k.startswith("RC_")}
_env["PYTHONPATH"] = str(_Path(__file__).resolve().parents[1])
_cache = _subprocess.run(
    [_sys.executable, str(_Path(__file__).resolve().parent / "overlay_topology_cache.py")],
    cwd=_Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _cache.returncode == 0, _cache.stdout
print("Topologia/catálogo em cache (FAB-0097 R2): OK")

print("power topology: ok")

# FAB-0109: retenção do arquivo histórico do Rapid (processo separado).
_fab0109 = _subprocess.run(
    [_sys.executable, str(_Path(__file__).resolve().parent / "rapid_archive_retention.py")],
    cwd=_Path(__file__).resolve().parents[1], stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=120, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Retenção do arquivo histórico do Rapid (FAB-0109): OK")
