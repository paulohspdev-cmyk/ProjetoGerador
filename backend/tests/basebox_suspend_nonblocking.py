"""FAB-0106 A1 (auditoria FAB-0105): o comando BaseBox não congela o event loop da API.

``send_homologated_command`` (async) chamava ``ibcom_web.suspend_for_control`` de forma
síncrona. Essa função faz logout do IB-COM e espera o lock da sessão, preso enquanto uma
leitura de fundo percorre as páginas do controlador (até ~8 s por página). Com o loop
bloqueado, a API inteira parava; e o prazo do pedido (TTL 15 s) era calculado ANTES da espera,
chegando à bridge já consumido.

Aqui o logout fica preso 2 s (lock da sessão ocupado por uma "leitura"). Um ticker mede a
maior lacuna do loop durante o comando e o pedido entregue à bridge deve ter o TTL inteiro.
"""

import asyncio
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

tmp = tempfile.TemporaryDirectory(prefix="rc-basebox-suspend-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "basebox-suspend.db")

from app import control, ibcom_web  # noqa: E402

LOGOUT_HOLD = 2.0
GENERATOR = {"id": "g-basebox", "rapid_device_num": 7, "name": "BaseBox teste"}


class BusySession:
    """Sessão IB-COM cujo lock está ocupado por uma leitura em curso."""

    def __init__(self):
        self.lock = threading.Lock()
        self.logged_out = False

    def logout(self):
        with self.lock:
            time.sleep(LOGOUT_HOLD)  # exit.htm atrás de uma leitura lenta do controlador
            self.logged_out = True


sent = {}


async def fake_send(payload, wait_seconds):
    sent["payload"] = dict(payload)
    sent["at"] = time.time()
    return {"ok": True, "result": "confirmed", "stages": ["sent"]}


async def main():
    session = BusySession()
    with ibcom_web._guard:
        ibcom_web._sessions[GENERATOR["id"]] = session
    fresh = {"at": int(time.time()), "values": {
        "controller_mode_raw": 1, "rpm": 0, "engine_state_raw": 1, "breaker_state_raw": 1,
    }}
    gaps = []
    stop = asyncio.Event()

    async def ticker():
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    tick = asyncio.create_task(ticker())
    await asyncio.sleep(0.1)
    with patch.object(control, "command_contract",
                      return_value=({}, {"executor": "ignt_basebox_privileged", "timeoutSeconds": 20})), \
         patch.object(control.ignt_basebox, "is_target", return_value=True), \
         patch.object(control.ibcom_web, "telemetry", return_value=(fresh, "")), \
         patch.object(control, "_audit_field_validation_use", return_value=None), \
         patch.object(control, "_send_or_pending", side_effect=fake_send):
        started = time.monotonic()
        await control.send_homologated_command(GENERATOR, "start")
        elapsed = time.monotonic() - started
    stop.set()
    await tick

    worst = max(gaps)
    print(f"comando {elapsed:.2f}s; maior lacuna do loop {worst:.3f}s")
    assert session.logged_out, "o logout do IB-COM precisa terminar antes do envio"
    assert elapsed >= LOGOUT_HOLD, elapsed  # o comando ainda espera a suspensão concluir
    assert worst < 0.5, f"event loop congelado {worst:.2f}s durante suspend_for_control"
    remaining = sent["payload"]["deadline"] - sent["at"]
    assert remaining > control.COMMAND_REQUEST_TTL_SECONDS - 0.5, (
        f"pedido chegou à bridge com {remaining:.2f}s de prazo (TTL "
        f"{control.COMMAND_REQUEST_TTL_SECONDS}s): o prazo foi calculado antes da espera"
    )
    print("FAB-0106 A1 comando BaseBox sem bloquear o loop e com prazo inteiro: OK")


asyncio.run(main())
