"""FAB-0106 (Q01 rev 53): prazos da bomba IB-COM sempre finitos e dentro de limites.

Antes, os valores vinham de ``float(os.environ...)`` só com mínimo:
- RC_IBCOM_SNAPSHOT_PUMP_STOP_SECONDS=inf -> ``thread.join(inf)`` lança OverflowError no stop do
  lifespan, ANTES de ``ibcom_web.stop_background()``;
- RC_IBCOM_SNAPSHOT_PUMP_SECONDS=inf -> ``stop.wait(inf)`` lança fora do try: a thread da bomba
  morre após a 1ª passada e o snapshot IB-COM envelhece (o sintoma do FAB-0099);
- valor não numérico -> ValueError no import de app.rapid (a API não sobe).
Cada caso roda num processo próprio (os valores são lidos no import).
"""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def child(case: str) -> None:
    from app import rapid

    if case == "inf":
        assert rapid.IBCOM_PUMP_SECONDS == 10.0, rapid.IBCOM_PUMP_SECONDS
        assert rapid.IBCOM_PUMP_STOP_SECONDS == 5.0, rapid.IBCOM_PUMP_STOP_SECONDS
        assert rapid.IBCOM_SNAPSHOT_MIN_SECONDS == 5.0, rapid.IBCOM_SNAPSHOT_MIN_SECONDS
        ticks = []
        assert rapid.start_ibcom_snapshot_pump(lambda: ticks.append(1) or [])
        time.sleep(0.3)
        stats = rapid.ibcom_snapshot_pump_stats()
        assert stats["running"] and stats["ticks"] >= 1, stats  # sobreviveu ao 1º wait
        assert rapid.stop_ibcom_snapshot_pump() is True  # sem OverflowError no join
    elif case == "huge":
        assert rapid.IBCOM_PUMP_SECONDS == 3600.0, rapid.IBCOM_PUMP_SECONDS
        assert rapid.IBCOM_PUMP_STOP_SECONDS == rapid.IBCOM_PUMP_STOP_MAX_SECONDS
        assert rapid.start_ibcom_snapshot_pump(lambda: [])
        time.sleep(0.2)
        assert rapid.ibcom_snapshot_pump_stats()["running"]
        assert rapid.stop_ibcom_snapshot_pump() is True
    elif case == "text":
        assert rapid.IBCOM_PUMP_SECONDS == 10.0 and rapid.IBCOM_PUMP_STOP_SECONDS == 5.0
    elif case == "explicit":
        assert rapid.start_ibcom_snapshot_pump(lambda: [])
        time.sleep(0.1)
        # prazo explícito infinito/NaN no stop: limitado ao teto, sem exceção.
        assert rapid.stop_ibcom_snapshot_pump(timeout=float("inf")) is True
        assert rapid.start_ibcom_snapshot_pump(lambda: [])
        time.sleep(0.1)
        assert rapid.stop_ibcom_snapshot_pump(timeout=float("nan")) is True
    else:
        raise SystemExit(f"caso desconhecido {case}")
    print(f"caso {case}: OK")


CASES = {
    "inf": {"RC_IBCOM_SNAPSHOT_PUMP_SECONDS": "inf", "RC_IBCOM_SNAPSHOT_PUMP_STOP_SECONDS": "inf",
            "RC_IBCOM_SNAPSHOT_MIN_SECONDS": "nan"},
    "huge": {"RC_IBCOM_SNAPSHOT_PUMP_SECONDS": "1e12", "RC_IBCOM_SNAPSHOT_PUMP_STOP_SECONDS": "1e10"},
    "text": {"RC_IBCOM_SNAPSHOT_PUMP_SECONDS": "dez", "RC_IBCOM_SNAPSHOT_PUMP_STOP_SECONDS": "cinco"},
    "explicit": {},
}


def main() -> None:
    failures = []
    for case, extra in CASES.items():
        with tempfile.TemporaryDirectory(prefix="rc-pump-env-") as tmp:
            env = {k: v for k, v in os.environ.items() if not k.startswith("RC_")}
            env.update({
                "PYTHONPATH": str(BACKEND),
                "RC_DATA_DIR": tmp,
                "RC_DB_FILE": str(Path(tmp) / "pump.db"),
                **extra,
            })
            proc = subprocess.run(
                [sys.executable, __file__, "--child", case], cwd=BACKEND, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120, check=False,
            )
        tail = proc.stdout.strip().splitlines()[-1:] or ["(sem saída)"]
        print(f"{case}: rc={proc.returncode} {tail[0]}")
        if proc.returncode != 0 or f"caso {case}: OK" not in proc.stdout:
            failures.append((case, proc.stdout[-1500:]))
    assert not failures, failures
    print("FAB-0106 rev 53 prazos da bomba IB-COM finitos e limitados: OK")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        child(sys.argv[2])
    else:
        main()
