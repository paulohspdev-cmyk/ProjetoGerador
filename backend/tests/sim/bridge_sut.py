"""Launcher isolado da bridge real (SUT) em subprocesso, sem editar backend/app/.

Garantias de segurança:
- Bind estritamente em 127.0.0.1 (recusa qualquer endereço fora de 127.0.0.0/8);
- Todos os arquivos (SQLite, bridge-status.json, sockets, telemetria) em TemporaryDirectory;
- Todos os comandos privilegiados (START/STOP) explicitamente desabilitados;
- Compatível com Linux (usa start_control_server Unix real) e Windows (pula start_unix_server
  que não existe no asyncio Windows e registra a limitação no relatório).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

FORBIDDEN_PREFIXES = ("/opt/rc-geradores", "/run/rc-geradores", "/var/lib/rc-geradores")


@dataclass
class PortTopology:
    remote_port: int
    local_port: int
    framing: str  # "modbus_tcp" | "modbus_rtu"
    units: list[int]


def _assert_safe_loopback(host: str) -> None:
    addr = ipaddress.ip_address(host)
    if not addr.is_loopback:
        raise RuntimeError(f"Simulador bloqueado: bind fora de loopback não é permitido ({host})")


def _assert_safe_dir(path: Path) -> None:
    text = str(path).replace("\\", "/")
    for prefix in FORBIDDEN_PREFIXES:
        if text.startswith(prefix):
            raise RuntimeError(f"Simulador bloqueado: caminho de produção proibido ({text})")


def populate_sim_database(db_file: Path, topology: list[PortTopology]) -> int:
    """Cria schema da bridge e insere geradores reverse_tcp para a topologia informada."""
    # Inicializa via app.db para garantir schema idêntico ao da bridge real
    os.environ["RC_DB_FILE"] = str(db_file)
    os.environ["RC_DATA_DIR"] = str(db_file.parent)
    from app import db  # noqa: WPS433

    db.DB_FILE = Path(db_file)
    db.init_db()
    now = int(time.time())
    count = 0
    conn = sqlite3.connect(str(db_file))
    try:
        for port_cfg in topology:
            model = "InteliGen 4 200" if port_cfg.framing == "modbus_rtu" else "InteliGen 200"
            for unit in port_cfg.units:
                count += 1
                gen_id = f"sim-gen-{count:04d}"
                tag = f"SIM-{count:04d}"
                conn.execute(
                    """
                    INSERT INTO generators (
                        id, tag, name, customer, site,
                        controller_type, controller_model, transport,
                        host, listen_port, modbus_unit, rapid_device_num,
                        enabled, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'reverse_tcp', '', ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        gen_id,
                        tag,
                        f"Gerador Simulado {count}",
                        "SIM",
                        "LAB-SIM",
                        "comap",
                        model,
                        port_cfg.remote_port,
                        unit,
                        count,
                        now,
                        now,
                    ),
                )
        conn.commit()
    finally:
        conn.close()
    return count


class IsolatedBridgeProcess:
    """Gerencia o ciclo de vida de um subprocesso isolado da bridge real."""

    def __init__(
        self,
        topology: list[PortTopology],
        *,
        bind_host: str = "127.0.0.1",
        local_offset: int = 10000,
        bridge_timeout_s: float = 1.5,
        reconcile_seconds: float = 5.0,
        replace_active_after_s: int = 30,
        connect_rate_limit: int = 30,
        rtu_quiet_ms: int = 120,
        unit_backoff_base_s: float = 5.0,
        admission_ports: list[int] | None = None,
    ) -> None:
        _assert_safe_loopback(bind_host)
        self.topology = topology
        self.bind_host = bind_host
        self.local_offset = int(local_offset)
        self.bridge_timeout_s = float(bridge_timeout_s)
        self.reconcile_seconds = float(reconcile_seconds)
        self.replace_active_after_s = int(replace_active_after_s)
        self.connect_rate_limit = int(connect_rate_limit)
        self.rtu_quiet_ms = int(rtu_quiet_ms)
        self.unit_backoff_base_s = float(unit_backoff_base_s)
        self.admission_ports = sorted({int(p) for p in (admission_ports or [])})

        self._tmp = tempfile.TemporaryDirectory(prefix="rc-bridge-sim-", ignore_cleanup_errors=True)
        self.data_dir = Path(self._tmp.name)
        _assert_safe_dir(self.data_dir)
        self.db_file = self.data_dir / "sim-bridge.db"
        self.status_file = self.data_dir / "bridge-status.json"
        self.telemetry_file = self.data_dir / "sut-telemetry.json"
        self.control_socket = self.data_dir / "control.sock"
        self.ig4_lab_socket = self.data_dir / "ig4-lab.sock"
        self.log_file = self.data_dir / "bridge-sut.log"
        self.proc: subprocess.Popen | None = None
        self.unix_control_socket_skipped = platform.system() == "Windows"

    async def start(self, ready_timeout_s: float = 30.0) -> int:
        populate_sim_database(self.db_file, self.topology)

        env = os.environ.copy()
        backend_dir = str(Path(__file__).resolve().parents[2])
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = backend_dir if not existing_pp else f"{backend_dir}{os.pathsep}{existing_pp}"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["RC_DATA_DIR"] = str(self.data_dir)
        env["RC_DB_FILE"] = str(self.db_file)
        env["RC_BRIDGE_STATUS_FILE"] = str(self.status_file)
        env["RC_RAPID_CONTROL_SOCKET"] = str(self.control_socket)
        env["RC_IG4_LAB_CONTROL_SOCKET"] = str(self.ig4_lab_socket)
        env["RC_RAPID_REMOTE_BIND"] = self.bind_host
        env["RC_RAPID_LOCAL_BIND"] = self.bind_host
        env["RC_RAPID_LOCAL_OFFSET"] = str(self.local_offset)
        env["RC_RAPID_BRIDGE_TIMEOUT"] = str(self.bridge_timeout_s)
        env["RC_RAPID_RECONCILE_SECONDS"] = str(self.reconcile_seconds)
        env["RC_RAPID_REPLACE_ACTIVE_AFTER"] = str(self.replace_active_after_s)
        env["RC_RAPID_CONNECT_RATE_LIMIT"] = str(self.connect_rate_limit)
        env["RC_RAPID_RTU_QUIET_MS"] = str(self.rtu_quiet_ms)
        env["RC_RAPID_UNIT_BACKOFF_BASE"] = str(self.unit_backoff_base_s)
        env["RC_RAPID_REQUIRE_ALLOWLIST"] = "1"
        env["RC_RAPID_REMOTE_ALLOWED_CIDRS"] = "127.0.0.0/8"
        env["RC_RAPID_BRIDGE_STOP_TIMEOUT"] = "2"
        env["RC_SIM_TELEMETRY_FILE"] = str(self.telemetry_file)
        env["RC_ENABLE_IG200_CONTROL"] = "0"
        env["RC_ENABLE_IG4_PROD_CONTROL"] = "0"
        env["RC_ENABLE_IG4_LAB_CONTROL"] = "0"
        env["RC_ENABLE_IGNT_BASEBOX_CONTROL"] = "0"
        env["RC_ENABLE_IL4_AMF25_CONTROL"] = "0"
        env["RC_ENABLE_ICNT_CONTROL"] = "0"
        if self.admission_ports:
            env["RC_MODEM_ADMISSION_PORTS"] = ",".join(str(p) for p in self.admission_ports)
        else:
            env.pop("RC_MODEM_ADMISSION_PORTS", None)

        self._log_fh = open(self.log_file, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tests.sim.bridge_sut_entry"],
            env=env,
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
        )

        # Aguarda bridge-status.json listar todas as portas esperadas
        expected_ports = len(self.topology)
        deadline = time.monotonic() + ready_timeout_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                log_tail = self.read_log_tail()
                raise RuntimeError(
                    f"Bridge SUT encerrou prematuramente (rc={self.proc.returncode}):\n{log_tail}"
                )
            if self.status_file.exists():
                try:
                    data = json.loads(self.status_file.read_text(encoding="utf-8"))
                    if len(data.get("ports", [])) >= expected_ports:
                        # No Windows, sys.executable dentro de venv pode ser um launcher
                        # que faz spawn do python.exe filho; o PID real está em bridge-status.json.
                        return int(data.get("pid") or self.proc.pid)
                except Exception:
                    pass
            await asyncio.sleep(0.1)

        log_tail = self.read_log_tail()
        raise TimeoutError(
            f"Bridge SUT não abriu {expected_ports} portas em {ready_timeout_s}s:\n{log_tail}"
        )

    def read_status(self) -> dict:
        if not self.status_file.exists():
            return {}
        try:
            return json.loads(self.status_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def read_log_tail(self, lines: int = 30) -> str:
        if not self.log_file.exists():
            return ""
        try:
            content = self.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(content[-lines:])
        except Exception:
            return ""

    async def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                await asyncio.to_thread(self.proc.wait, 5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                await asyncio.to_thread(self.proc.wait, 2)
        if hasattr(self, "_log_fh") and self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
        self._tmp.cleanup()
