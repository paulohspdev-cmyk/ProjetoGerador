import asyncio
import os
import signal
import sys
import time

from app import provision_service


async def main() -> None:
    original_grace = provision_service.TERMINATE_GRACE
    provision_service.TERMINATE_GRACE = 0.2
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        start_new_session=True,
    )
    started = time.monotonic()
    try:
        await provision_service._terminate_process(proc)
        elapsed = time.monotonic() - started
        assert proc.returncode is not None
        assert elapsed < 5, elapsed
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("grupo do processo privilegiado permaneceu vivo")
    finally:
        provision_service.TERMINATE_GRACE = original_grace
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()


asyncio.run(main())

# FAB-0097 R1: provisionar/reconciliar com parada mínima (processo e Rapid simulado isolados).
import subprocess as _subprocess  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_env = {k: v for k, v in os.environ.items() if not k.startswith("RC_")}
_env["PYTHONPATH"] = str(_Path(__file__).resolve().parents[1])
_r1 = _subprocess.run(
    [sys.executable, str(_Path(__file__).resolve().parent / "rapid_provision_minimal_restart.py")],
    cwd=_Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _r1.returncode == 0, _r1.stdout
print("Provisionamento com parada mínima (FAB-0097 R1): OK")
print("RC Geradores provision timeout smoke: OK")
