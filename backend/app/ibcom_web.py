from __future__ import annotations

import hashlib
import html
import http.client
import http.cookiejar
import io
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import logging
import json
from pathlib import Path

from .config import DATA_DIR
from .env_values import env_float

LOG = logging.getLogger("rc.ibcom_web")
# RCG-08 F10-02: o padrão segue RC_DATA_DIR (em produção, /var/lib/rc-geradores, o mesmo caminho de
# antes); assim, um teste com RC_DATA_DIR temporário não grava no diretório real.
_STATUS_FILE = Path(os.environ.get("RC_IBCOM_WEB_STATUS_FILE", str(DATA_DIR / "ibcom-web-status.json")))

# FAB-0109 M16: valores do ambiente finitos e limitados (env_float).
_CACHE_TTL = env_float("RC_IBCOM_WEB_CACHE_TTL", 5.0, 3.0, 300.0)
_STALE_AFTER = max(_CACHE_TTL * 3, env_float("RC_IBCOM_WEB_STALE_SECONDS", 20.0, 5.0, 3600.0))
_RETRY_AFTER = env_float("RC_IBCOM_WEB_RETRY_SECONDS", 60.0, 10.0, 3600.0)
# Incidente FAB-0071: falhas seguidas espaçam a nova tentativa (60 s, 120 s, 240 s, ... até
# RC_IBCOM_WEB_RETRY_MAX_SECONDS) e cada página tem teto de bytes e de tempo total.
_RETRY_MAX = max(_RETRY_AFTER, env_float("RC_IBCOM_WEB_RETRY_MAX_SECONDS", 300.0, 10.0, 86400.0))
_PAGE_MAX_BYTES = 256 * 1024
# Prazo TOTAL por requisição (connect + cabeçalhos + corpo), monotônico. FAB-0076 mediu
# TTFB de até 3,61 s no G-127, acima do antigo timeout de 3,5 s por recv.
_PAGE_DEADLINE = env_float("RC_IBCOM_WEB_PAGE_DEADLINE_SECONDS", 8.0, 2.0, 60.0)
_RETRY_MAX_EXPONENT = 10
# "Too many other clients connected": IB-COM ocupado (slot de outro cliente), não falha de
# comunicação. Nova tentativa curta, sem contar como falha nem aumentar o backoff.
_BUSY_RETRY = env_float("RC_IBCOM_WEB_BUSY_RETRY_SECONDS", 15.0, 5.0, 600.0)
_host_locks: dict[str, threading.Lock] = {}
_host_locks_guard = threading.Lock()


class IbcomBusy(RuntimeError):
    """IB-COM sem slot de cliente disponível."""


def _host_lock(host: str) -> threading.Lock:
    """Uma conexão por vez por controladora, mesmo entre sessões (logout x nova leitura)."""
    with _host_locks_guard:
        return _host_locks.setdefault(host, threading.Lock())
_HTML_END = re.compile(rb"</html\s*>", re.I)

_cache: dict[str, dict] = {}
_sessions: dict[str, "_Session"] = {}
_guard = threading.Lock()
_background_stop = threading.Event()
_background_thread: threading.Thread | None = None
_suspended_until: dict[str, float] = {}

_GROUPS = ("values5.htm", "values6.htm", "values7.htm", "values17.htm", "values22.htm", "values23.htm")

_NUMERIC_MAP = {
    "RPM": "rpm",
    "Ubat": "battery_voltage",
    "Act power": "power_kw",
    "Pwr factor": "power_factor",
    "Gen freq": "frequency",
    "Gen V L1-N": "voltage_l1",
    "Gen V L2-N": "voltage_l2",
    "Gen V L3-N": "voltage_l3",
    "Gen curr L1": "current_l1",
    "Gen curr L2": "current_l2",
    "Gen curr L3": "current_l3",
    "Bus freq": "mains_frequency",
    "Bus V L1-N": "mains_voltage_l1",
    "Bus V L2-N": "mains_voltage_l2",
    "Bus V L3-N": "mains_voltage_l3",
    "Run hours": "run_hours",
    "Num starts": "number_starts",
}

_MODE = {"OFF": 0, "MAN": 1, "SEM": 2, "AUT": 3}
_ENGINE = {
    "Init": 0, "Ready": 1, "NotReady": 2, "Prestart": 3, "Cranking": 4,
    "Pause": 5, "Starting": 6, "Running": 7, "Loaded": 8, "Soft unld": 9,
    "Cooling": 10, "Stop": 11, "Shutdown": 12, "Ventil": 13, "EmergMan": 14,
    "Cooldown": 15, "Offload": 16, "Soft load": 17, "WaitStop": 18,
    "Warming": 19, "SDVentil": 20,
}
_BREAKER = {
    "Init": 0, "BrksOff": 1, "IslOper": 2, "MainsOper": 3, "ParalOper": 4,
    "RevSync": 5, "Synchro": 6, "MainsFlt": 7, "ValidFlt": 8, "MainsRet": 9,
    "MultIslOp": 10, "MultParOp": 11, "EmergMan": 12, "StrUpSync": 13,
}


def _access_code(generator_id: str) -> str | None:
    key = "RC_IBCOM_ACCESS_CODE_" + re.sub(r"[^A-Za-z0-9]", "_", generator_id).upper()
    return os.environ.get(key)


def supports(generator: dict) -> bool:
    return (
        str(generator.get("controller_model") or "").strip().casefold()
        == "inteligen nt basebox"
        and str(generator.get("transport") or "").strip() == "modbus_tcp_direct"
        and bool(str(generator.get("host") or "").strip())
        and _access_code(str(generator.get("id") or "")) is not None
    )


# Mesmos tokens do parser antigo: abertura "<tr..."/"<td..."/"<th..." (sem exigir fim de
# palavra, como `<t[dh][^>]*>`) e fechamento exato "</tr>", "</td>", "</th>".
_TABLE_TAG = re.compile(r"<(?:(tr|td|th)[^<>]*|/(tr|td|th))>", re.I)


def _strip_tags(cell: str) -> str:
    """Mesmo resultado de ``re.sub(r"<[^>]+>", " ", cell)``, em tempo linear.

    O regex vai de cada ``<`` até o próximo ``>`` (ao menos 1 caractere entre eles); sem ``>``
    adiante, nenhum ``<`` posterior casa. Com ``find`` cada caractere é visitado O(1) vezes.
    """
    out: list[str] = []
    i = 0
    while True:
        lt = cell.find("<", i)
        if lt < 0:
            break
        gt = cell.find(">", lt + 1)
        if gt < 0:
            break
        if gt == lt + 1:  # "<>" não casa; o próximo início possível é depois do "<"
            out.append(cell[i:lt + 1])
            i = lt + 1
            continue
        out.append(cell[i:lt])
        out.append(" ")
        i = gt + 1
    out.append(cell[i:])
    return "".join(out)


def _strip(cell: str) -> str:
    value = _strip_tags(cell)
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def _rows(page: str) -> dict[str, str]:
    """Extrai pares (rótulo, valor) das linhas <tr> em tempo LINEAR.

    Incidente FAB-0071: a versão com ``<tr[^>]*>(.*?)</tr>`` era quadrática numa página com
    muitos ``<tr`` sem ``</tr>``. Esta reproduz a MESMA semântica do regex antigo (provado por
    teste diferencial e pelas páginas reais do FAB-0076, que têm tabelas aninhadas): a linha vai
    do primeiro ``<tr`` livre até o próximo ``</tr>`` (``<tr`` internos são ignorados); a célula
    vai do primeiro ``<td``/``<th`` livre até o próximo ``</td>``/``</th>`` dentro da linha.
    """
    out: dict[str, str] = {}
    row: list[str] | None = None
    cell_start: int | None = None
    for match in _TABLE_TAG.finditer(page):
        opening, closing = match.group(1), match.group(2)
        if opening:
            opening = opening.lower()
            if opening == "tr":
                if row is None:
                    row, cell_start = [], None
            elif row is not None and cell_start is None:
                cell_start = match.end()
            continue
        closing = closing.lower()
        if closing == "tr":
            if row is not None:
                cells = [cell for cell in row if cell]
                if len(cells) >= 2 and cells[0] not in {"Scada", "Groups"}:
                    out[cells[0]] = cells[1]
            row, cell_start = None, None
        elif row is not None and cell_start is not None:
            row.append(_strip(page[cell_start:match.start()]))
            cell_start = None
    return out


def _number(value: str):
    value = str(value or "").strip()
    if not value or "#" in value:
        return None
    try:
        number = float(value.replace(",", "."))
    except ValueError:
        return None
    if not (number == number and abs(number) != float("inf")):
        return None
    return int(number) if number.is_integer() else number


def _ibcom_base_url(host: str) -> str:
    """Base http://host[:porta]/ do IB-COM. Só HTTP puro é suportado (o webserver do IB-COM
    não usa TLS); "https://" ou outro esquema é recusado explicitamente, nunca rebaixado."""
    value = host.strip()
    if "://" in value:
        scheme, _, rest = value.partition("://")
        if scheme.lower() != "http":
            raise ValueError(f"IB-COM com esquema {scheme.lower()!r} não suportado (somente http)")
        value = rest
    value = value.strip("/")
    if not value or "/" in value or "@" in value:
        raise ValueError("host IB-COM inválido")
    return f"http://{value}/"


def _remaining(deadline: float, path: str) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"página IB-COM {path} excedeu o prazo de {_PAGE_DEADLINE:.0f}s")
    return remaining


class _DeadlineRaw(io.RawIOBase):
    def __init__(self, owner: "_DeadlineSocket"):
        self._owner = owner

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        sock = self._owner._sock
        sock.settimeout(_remaining(self._owner._deadline, self._owner._path))
        return sock.recv_into(buffer)


class _DeadlineSocket:
    """Socket cujo envio/recv usa sempre o tempo que RESTA do prazo total da requisição."""

    def __init__(self, sock, deadline: float, path: str):
        self._sock, self._deadline, self._path = sock, deadline, path

    def sendall(self, data) -> None:
        self._sock.settimeout(_remaining(self._deadline, self._path))
        self._sock.sendall(data)

    def makefile(self, mode="rb", *args, **kwargs):
        return io.BufferedReader(_DeadlineRaw(self))

    def close(self) -> None:
        # http.client "fecha" a conexão ao entregar o socket à resposta (HTTP/1.0); o socket
        # real é fechado explicitamente por _Session._open no finally.
        pass

    def __getattr__(self, name):
        return getattr(self._sock, name)


def _read_page(response, path: str) -> str:
    chunks: list[bytes] = []
    size = 0
    tail = b""
    while True:
        chunk = response.read1(16384)
        if not chunk:
            break
        size += len(chunk)
        if size > _PAGE_MAX_BYTES:
            raise RuntimeError(f"página IB-COM {path} excede {_PAGE_MAX_BYTES} bytes")
        chunks.append(chunk)
        window = tail + chunk
        if _HTML_END.search(window):
            break  # página completa: não espera o IB-COM fechar o socket
        tail = window[-16:]
    return b"".join(chunks).decode("latin1", "ignore")


class _Session:
    def __init__(self, generator: dict):
        self.generator_id = str(generator["id"])
        self.base = _ibcom_base_url(str(generator["host"]))
        self.code = _access_code(self.generator_id) or ""
        self.jar = http.cookiejar.CookieJar()
        self.lock = _host_lock(str(generator["host"]).strip())

    def _open(self, path: str, data: bytes | None = None) -> str:
        """GET/POST com prazo TOTAL monotônico (connect, cabeçalhos e corpo).

        FAB-0076: o IB-COM envia a página inteira e mantém o socket aberto por ~10 s; o antigo
        ``response.read()`` esperava o fechamento e estourava o timeout, descartando a página.
        Aqui a leitura termina em ``</html>`` (ou EOF), e cada recv usa o tempo que resta.
        """
        deadline = time.monotonic() + _PAGE_DEADLINE
        url = self.base + path
        method = "POST" if data is not None else "GET"
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"Connection": "close", "User-Agent": "RC-Geradores/IBCOM-readonly"},
        )
        self.jar.add_cookie_header(request)
        parts = urllib.parse.urlsplit(url)
        conn = http.client.HTTPConnection(
            parts.hostname, parts.port or 80, timeout=_remaining(deadline, path)
        )
        raw_sock = None
        try:
            conn.connect()
            raw_sock = conn.sock
            conn.sock = _DeadlineSocket(raw_sock, deadline, path)
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            headers = {k: v for k, v in request.header_items()}
            if data is not None:
                headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
            conn.request(method, target, body=data, headers=headers)
            response = conn.getresponse()
            self.jar.extract_cookies(response, request)
            if 300 <= response.status < 400:
                # Redirecionamento NUNCA é seguido: um 307/308 reenviaria o POST de login
                # (hash do AccessCode) para outro host/esquema.
                raise RuntimeError(f"IB-COM {path}: redirecionamento HTTP {response.status} recusado")
            if response.status >= 400:
                raise RuntimeError(f"IB-COM {path}: HTTP {response.status}")
            return _read_page(response, path)
        finally:
            conn.close()
            if raw_sock is not None:
                raw_sock.close()  # sempre: o IB-COM tem poucos slots de cliente

    @staticmethod
    def _needs_login(page: str) -> bool:
        return "IB-COM access verification" in page or 'name="pA"' in page

    def _login(self, path: str, page: str | None = None) -> str:
        page = page if page is not None else self._open(path)
        nonce_match = re.search(r'name="pA" value="([A-Fa-f0-9]+)"', page)
        if not nonce_match:
            raise RuntimeError("IB-COM não forneceu nonce de autenticação")
        digest = hashlib.md5((nonce_match.group(1) + self.code).encode("ascii")).hexdigest().upper()
        body = urllib.parse.urlencode({"q": "", "pA": digest}).encode()
        authenticated = self._open(path.upper(), body)
        if self._needs_login(authenticated):
            raise RuntimeError("AccessCode rejeitado pelo IB-COM")
        if "Too many other clients connected" in authenticated:
            raise IbcomBusy("IB-COM sem slot de cliente disponível")
        return authenticated

    def page(self, path: str) -> str:
        page = self._open(path)
        if "Too many other clients connected" in page:
            raise IbcomBusy("IB-COM sem slot de cliente disponível")
        if self._needs_login(page):
            return self._login(path, page)
        return page

    def logout(self) -> None:
        with self.lock:
            try:
                self._open("exit.htm")
            except Exception:
                pass
            self.jar.clear()

    def read(self) -> dict:
        with self.lock:
            merged: dict[str, str] = {}
            page_errors: list[str] = []
            pages_ok: list[str] = []
            for path in _GROUPS:
                try:
                    merged.update(_rows(self.page(path)))
                    pages_ok.append(path)
                except Exception as exc:
                    page_errors.append(f"{path}: {exc}")
                    # A slot rejection applies to the whole web session. Do not
                    # hammer the remaining pages in the same cycle.
                    if "sem slot de cliente" in str(exc).casefold():
                        break

            values: dict[str, float | int] = {}
            for source, target in _NUMERIC_MAP.items():
                number = _number(merged.get(source, ""))
                if number is not None:
                    values[target] = number

            mode = merged.get("ControllerMode")
            engine = merged.get("Engine state")
            breaker = merged.get("Breaker state")
            sw_version = str(
                merged.get("SW version")
                or merged.get("SW Version")
                or merged.get("FW version")
                or merged.get("Firmware version")
                or ""
            ).strip()
            sw_branch = str(
                merged.get("SW branch")
                or merged.get("SW Branch")
                or merged.get("FW branch")
                or merged.get("Firmware branch")
                or ""
            ).strip()
            if mode in _MODE:
                values["controller_mode_raw"] = _MODE[mode]
            if engine in _ENGINE:
                values["engine_state_raw"] = _ENGINE[engine]
            if breaker in _BREAKER:
                values["breaker_state_raw"] = _BREAKER[breaker]

            if "rpm" not in values:
                suffix = ("; " + " | ".join(page_errors[:3])) if page_errors else ""
                if any("sem slot de cliente" in error.casefold() for error in page_errors):
                    raise IbcomBusy("IB-COM ocupado: sem slot de cliente disponível" + suffix)
                raise RuntimeError("IB-COM respondeu sem RPM; telemetria não comprovada" + suffix)
            return {
                "values": values,
                "at": int(time.time()),
                "detail": {
                    "controllerMode": mode,
                    "engineState": engine,
                    "breakerState": breaker,
                    "swVersion": sw_version,
                    "swBranch": sw_branch,
                    "pagesOk": pages_ok,
                    "pageErrors": page_errors,
                },
            }


def _write_status(generator_id: str, *, ok: bool, error: str = "", data: dict | None = None) -> None:
    try:
        payload = {
            "generatorId": generator_id,
            "ok": bool(ok),
            "updatedAt": int(time.time()),
            "error": error,
            "metrics": sorted(((data or {}).get("values") or {}).keys()),
            "detail": dict((data or {}).get("detail") or {}),
        }
        _STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATUS_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + chr(10),
            encoding="utf-8",
        )
        os.replace(tmp, _STATUS_FILE)
    except OSError:
        pass


def _retry_after(failures: int) -> float:
    # Expoente saturado ANTES da potência: muitas falhas nunca geram OverflowError.
    exponent = min(_RETRY_MAX_EXPONENT, max(0, int(failures) - 1))
    return min(_RETRY_MAX, _RETRY_AFTER * float(2 ** exponent))


def _refresh(generator: dict) -> None:
    generator_id = str(generator["id"])
    entry = {"at": time.monotonic(), "data": None, "error": "refresh IB-COM interrompido", "refreshing": False}
    try:
        with _guard:
            session = _sessions.get(generator_id)
            if session is None:
                session = _Session(generator)
                _sessions[generator_id] = session
        data = session.read()
        entry = {"at": time.monotonic(), "data": data, "error": "", "refreshing": False}
        _write_status(generator_id, ok=True, data=data)
        LOG.info("IB-COM telemetry refreshed for %s", generator_id)
    except IbcomBusy as exc:
        entry = {"at": time.monotonic(), "data": None, "error": str(exc), "refreshing": False, "busy": True}
        _write_status(generator_id, ok=False, error=str(exc))
    except Exception as exc:
        # Preserve the CookieJar/session on transient read failures. Old IB-COM
        # firmware can keep a server-side web slot reserved even after a socket
        # timeout; creating a new client on every failure eventually exhausts
        # the available slots. The same session can re-authenticate itself when
        # the controller asks for login again.
        entry = {"at": time.monotonic(), "data": None, "error": str(exc), "refreshing": False}
        _write_status(generator_id, ok=False, error=str(exc))
    finally:
        # Sempre grava a entrada e libera 'refreshing', mesmo em erro inesperado; falhas
        # seguidas aumentam o intervalo até a próxima tentativa (backoff).
        with _guard:
            previous = _cache.get(generator_id) or {}
            if entry["data"] is None:
                if entry.get("busy"):
                    # Ocupado não é falha: mantém o contador e tenta de novo em pouco tempo.
                    entry["failures"] = int(previous.get("failures") or 0)
                    entry["retry_after"] = _BUSY_RETRY
                else:
                    entry["failures"] = int(previous.get("failures") or 0) + 1
                    entry["retry_after"] = _retry_after(entry["failures"])
                if previous.get("data"):
                    entry["data"] = previous["data"]
                    entry["data_at"] = previous.get("data_at", previous.get("at"))
                else:
                    entry["data_at"] = entry["at"]
            else:
                entry["failures"] = 0
                entry["data_at"] = entry["at"]
            entry["refreshing"] = False
            _cache[generator_id] = entry
        if entry.get("busy"):
            LOG.info("IB-COM ocupado para %s; nova tentativa em %.0fs", generator_id, entry["retry_after"])
        elif entry["error"]:
            LOG.warning(
                "IB-COM telemetry refresh failed for %s (%d seguidas; nova tentativa em %.0fs): %s",
                generator_id, entry["failures"], entry["retry_after"], entry["error"],
            )


def telemetry(generator: dict) -> tuple[dict | None, str]:
    if not supports(generator):
        return None, ""
    generator_id = str(generator["id"])
    now = time.monotonic()
    with _guard:
        entry = _cache.get(generator_id)
        suspended = now < float(_suspended_until.get(generator_id) or 0)
        if suspended:
            data = (entry or {}).get("data")
            if data:
                data_age = now - float((entry or {}).get("data_at") or (entry or {}).get("at") or 0)
                if data_age <= _STALE_AFTER:
                    return data, ""
            return None, "IB-COM reservado para controle remoto"
        if entry and entry.get("data"):
            data_age = now - float(entry.get("data_at") or entry.get("at") or 0)
            if data_age <= _CACHE_TTL:
                return entry["data"], ""
        retry_blocked = bool(
            entry
            and entry.get("error")
            and entry.get("at")
            and now - float(entry["at"]) < float(entry.get("retry_after") or _RETRY_AFTER)
        )
        if not retry_blocked and (not entry or not entry.get("refreshing")):
            if entry:
                entry["refreshing"] = True
            else:
                _cache[generator_id] = {"at": 0.0, "data": None, "error": "", "refreshing": True}
            threading.Thread(target=_refresh, args=(dict(generator),), daemon=True).start()
        entry = _cache.get(generator_id) or {}
        data = entry.get("data")
        if data:
            data_age = now - float(entry.get("data_at") or entry.get("at") or 0)
            if data_age <= _STALE_AFTER:
                # A última leitura continua válida até STALE_AFTER. Uma falha
                # isolada de refresh não deve fazer o card oscilar online/offline.
                return data, ""
        return None, entry.get("error") or "Leitura IB-COM em inicialização"


def start_background(generator_provider) -> None:
    global _background_thread
    with _guard:
        if _background_thread is not None and _background_thread.is_alive():
            return
        _background_stop.clear()

        def run() -> None:
            while not _background_stop.is_set():
                try:
                    generators = list(generator_provider())
                except Exception as exc:
                    LOG.warning("IB-COM background inventory failed: %s", exc)
                    _background_stop.wait(5.0)
                    continue
                for generator in generators:
                    try:
                        if supports(generator):
                            telemetry(generator)
                    except Exception as exc:  # noqa: BLE001 - o laço de fundo nunca morre
                        LOG.warning("IB-COM background telemetry failed: %s", exc)
                _background_stop.wait(max(1.0, _CACHE_TTL))

        _background_thread = threading.Thread(
            target=run,
            name="rc-ibcom-web",
            daemon=True,
        )
        _background_thread.start()


def stop_background() -> None:
    global _background_thread
    _background_stop.set()
    thread = _background_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)
    _background_thread = None
    with _guard:
        sessions = list(_sessions.values())
        _sessions.clear()
    for session in sessions:
        try:
            session.logout()
        except Exception:
            pass


def suspend_for_control(generator_id: str, seconds: float = 45.0) -> None:
    generator_id = str(generator_id or "")
    session = None
    with _guard:
        _suspended_until[generator_id] = time.monotonic() + max(5.0, float(seconds))
        session = _sessions.pop(generator_id, None)
    if session is not None:
        session.logout()


def resume_after_control(generator_id: str, delay_seconds: float = 2.0) -> None:
    generator_id = str(generator_id or "")
    with _guard:
        _suspended_until[generator_id] = time.monotonic() + max(0.0, float(delay_seconds))
