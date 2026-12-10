"""RCG-07 Setor 4 (9) / RK05 (H12): admissão com >= 1000 portas.

Achado RK05: teto fixo de 256 portas de admissão (e faixa de 256): o caso 1:1 de H12 com 500
portas reais de escuta e a meta de 1000 geradores não iniciavam. Aqui: parser aceita 1000/1024
(padrão), recusa 1025 com mensagem clara e respeita RC_BRIDGE_ADMISSION_MAX_PORTS; a
reconciliação abre 1000 listeners reais de admissão; teto global de espera pelo orçamento de FDs
(75 %) recusa o excedente e não deixa resíduo; log compacto.
"""

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-adm-scale-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "adm-scale.db")
os.environ["RC_BRIDGE_STATUS_FILE"] = str(Path(tmp.name) / "bridge-status.json")
os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "0"
os.environ["RC_RAPID_CONNECT_RATE_LIMIT"] = "1000"
os.environ["RC_RAPID_REMOTE_BIND"] = "127.0.0.1"
os.environ["RC_RAPID_LOCAL_BIND"] = "127.0.0.1"
for _name in [k for k in os.environ if k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS")]:
    os.environ.pop(_name)
for _name in ("RC_MODEM_ADMISSION_PORTS", "RC_BRIDGE_ADMISSION_MAX_PORTS",
              "RC_BRIDGE_ADMISSION_MAX_TOTAL_PEERS"):
    os.environ.pop(_name, None)

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
logged: list[str] = []
_real_log = bridge.log
bridge.log = lambda message: (logged.append(message), _real_log(message))


def free_block(size: int) -> int:
    for base in range(42000, 60000, 1000):
        ok = True
        for port in range(base, base + size):
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError:
                    ok = False
                    break
        if ok:
            return base
    raise RuntimeError("sem bloco livre de portas")


# (1) Parser: 1000 e 1024 aceitos; 1025 recusado com mensagem; env amplia.
assert rt.ADMISSION_MAX_PORTS == 1024
assert len(rt._parse_admission_ports("40000-40999")) == 1000
assert len(rt._parse_admission_ports("40000-41023")) == 1024
for raw in ("40000-41024", ",".join(str(p) for p in range(40000, 41025))):
    try:
        rt._parse_admission_ports(raw)
        raise AssertionError("1025 portas deveriam ser recusadas")
    except RuntimeError as exc:
        assert "RC_BRIDGE_ADMISSION_MAX_PORTS" in str(exc), exc
code = ("from app import bridge_runtime as rt; "
        "assert len(rt._parse_admission_ports('40000-41499')) == 1500; print('ok')")
env = {**os.environ, "RC_BRIDGE_ADMISSION_MAX_PORTS": "2000"}
out = subprocess.run([sys.executable, "-c", code], env=env, cwd=Path(__file__).resolve().parents[1],
                     capture_output=True, text=True, timeout=60)
assert out.returncode == 0 and "ok" in out.stdout, out.stdout + out.stderr
print("Parser: 1000 e 1024 portas aceitas, 1025 recusadas com orientação; "
      "RC_BRIDGE_ADMISSION_MAX_PORTS=2000 aceita 1500: OK")

# (2) Orçamento de FDs.
assert rt.admission_total_peer_cap(fd_limit=65536, listeners=1000) == 2048
assert rt.admission_total_peer_cap(fd_limit=4096, listeners=1000) == 4096 * 3 // 4 - 1000 - 256
# Q01 rev.42: orçamento <= 0 = teto 0 (antes max(1) dava 1 com 512 FDs e 200 listeners).
assert rt.admission_total_peer_cap(fd_limit=512, listeners=200) == 0
assert rt.admission_total_peer_cap(fd_limit=640, listeners=224) == 0  # orçamento exatamente 0
assert rt.admission_fd_warning(1024, 1000) and rt.admission_fd_warning(65536, 1000) is None
assert rt.compact_ports({15001, 15002, 15003, 15010}) == "15001-15003,15010"
print("Teto global = min(configurado, 75% dos FDs - listeners - reserva); alerta com LimitNOFILE "
      "baixo; log compacto de portas: OK")


class Modem:
    def __init__(self, port):
        self.port = port

    async def open(self):
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        return self

    async def closed_by_peer(self):
        try:
            return await asyncio.wait_for(self.reader.read(), 2) == b""
        except Exception:
            return True


async def wait_until(predicate, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def main():
    # (3) 1000 listeners reais de admissão abertos pela reconciliação.
    base = free_block(1000)
    rt.ADMISSION_PORTS = set(range(base, base + 1000))
    started = time.monotonic()
    await rt.reconcile_once()
    opened = time.monotonic() - started
    listening = [p for p in rt.admission_ports.values() if p.server is not None]
    assert len(listening) == 1000, len(listening)
    adm_lines = [x for x in logged if "admissão passiva" in x]
    assert len(adm_lines) == 1 and f"{base}-{base + 999}" in adm_lines[0], adm_lines
    print(f"Reconciliação abriu 1000 listeners reais de admissão em {opened:.1f} s (antes: o "
          f"processo nem iniciava acima de 256): OK")

    # (4) Teto global: 3 em espera somando portas; o 4º é recusado; ao sair um, entra outro.
    rt.ADMISSION_MAX_TOTAL_PEERS = 3
    modems = [await Modem(base + i * 300).open() for i in range(3)]
    assert await wait_until(lambda: rt.admission_waiting_total == 3), rt.admission_waiting_total
    extra = await Modem(base + 999).open()
    assert await extra.closed_by_peer(), "4º modem deveria ser recusado"
    assert rt.admission_ports[base + 999].global_cap_rejections == 1
    modems[0].writer.close()
    assert await wait_until(lambda: rt.admission_waiting_total == 2), rt.admission_waiting_total
    again = await Modem(base + 500).open()
    assert await wait_until(lambda: rt.admission_waiting_total == 3), rt.admission_waiting_total
    await rt.publish_status(rt._last_status_generators if hasattr(rt, "_last_status_generators") else {})
    import json
    limits = json.loads(Path(os.environ["RC_BRIDGE_STATUS_FILE"]).read_text(encoding="utf-8"))["admissionLimits"]
    assert limits["configuredPorts"] in (0, 1000) and limits["waitingTotal"] == 3, limits
    print("Teto global de espera: 4º modem recusado (globalCapRejections), vaga liberada ao sair "
          "um modem, status com admissionLimits: OK")

    # (5) Q01 rev.42: orçamento de FDs encolhe com os listeners abrindo aos poucos. Com 3 modems
    #     já em espera, cada listener aberto reavalia o teto; ao passar do teto: alerta de
    #     sobrecarga, as 3 sessões continuam abertas e novas admissões são recusadas (teto 0).
    rt.ADMISSION_MAX_TOTAL_PEERS = 2048
    logged.clear()
    # Limite de FDs que comporta exatamente os 1000 listeners + reserva + 3 em espera:
    rt.FD_SOFT_LIMIT = int((1000 + 256 + 3) / 0.75) + 2
    assert rt.reevaluate_admission_cap("teste") >= 3 and not rt.admission_overload["active"]
    # Fecha 10 portas e reabre: a cada abertura o teto é reavaliado; força teto 0 encolhendo o limite.
    rt.FD_SOFT_LIMIT = int((1000 + 256) / 0.75)  # orçamento esgotado pelos listeners
    for port in list(range(base + 900, base + 910)):
        item = rt.admission_ports.pop(port)
        await item.stop()
    rt.ADMISSION_PORTS = set(range(base, base + 1000))
    await rt.reconcile_once()  # reabre as 10 portas, reavaliando a cada uma
    assert rt.admission_overload["active"] and rt.admission_overload["cap"] == 0, rt.admission_overload
    alerts = [x for x in logged if "sobrecarga de admissão" in x]
    assert len(alerts) == 1, alerts  # 1 alerta por transição, não 1 por listener
    assert rt.admission_waiting_total == 3, rt.admission_waiting_total
    for m in modems[1:] + [again]:
        assert not m.reader.at_eof(), "sessão já admitida não pode ser derrubada"
    refused = await Modem(base + 10).open()
    assert await refused.closed_by_peer(), "teto 0: nova admissão recusada"
    assert rt.admission_waiting_total == 3
    print("Orçamento de FDs esgotado com listeners abrindo: teto 0 reavaliado a cada listener, 1 "
          "alerta de sobrecarga, 3 sessões admitidas mantidas, nova admissão recusada: OK")
    # Q01 rev.43: modem saindo (sem mudança de listener) reavalia o estado de sobrecarga.
    modems[1].writer.close()
    assert await wait_until(lambda: rt.admission_overload["waiting"] == 2), rt.admission_overload
    assert rt.admission_overload["active"]  # teto 0 continua: segue em sobrecarga, com estado atual
    print("Modem saindo em sobrecarga: estado reavaliado (waiting 3 -> 2) sem mudança de listener: OK")
    rt.FD_SOFT_LIMIT = None
    rt.reevaluate_admission_cap("teste")
    assert not rt.admission_overload["active"]

    for m in modems[1:] + [again, extra, refused]:
        m.writer.close()
    await asyncio.gather(*(p.stop() for p in list(rt.admission_ports.values())), return_exceptions=True)
    rt.admission_ports.clear()
    assert await wait_until(lambda: rt.admission_waiting_total == 0), rt.admission_waiting_total
    print("Parada das 1000 portas: 0 modems em espera contados (sem resíduo): OK")


asyncio.run(main())
print("RC Geradores admissão com >= 1000 portas (RCG-07 Setor 4.9 / RK05): OK")
