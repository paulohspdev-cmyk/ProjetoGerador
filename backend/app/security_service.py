import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from . import db, platform_store
from .auth import hash_password, request_remote_ip, verify_password
from .config import (
    LOGIN_ACCOUNT_MAX_FAILURES,
    LOGIN_IP_MAX_FAILURES,
    PASSWORD_RESET_TTL,
    PUBLIC_BASE_URL,
    SMTP_FROM,
    SMTP_HOST,
    TWO_FACTOR_ENFORCED,
)
from .secret_box import protect_secret, reveal_secret


def remote_ip(request) -> str:
    return request_remote_ip(request)


def reserve_login_slot(key: str, limit: int, window_seconds: int = 900):
    """FAB-0109 M8 (Q01 rev 73): reserva atômica de uma vaga (em curso + falhas) sob ``limit``.

    Mesma tabela login_attempts. Numa só transação BEGIN IMMEDIATE: bloqueio vigente ou
    ``failures >= limit`` recusam sem contar; senão a vaga é contada. Devolve (permitido,
    retry_s). Logins em paralelo nunca passam do limite: a contagem vem antes da senha.
    """
    now = int(time.time())
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM login_attempts WHERE attempt_key=?", (key,)).fetchone()
        if row and int(row["locked_until"]) > now:
            return False, int(row["locked_until"]) - now
        if row and now - int(row["window_started"]) > window_seconds:
            conn.execute("DELETE FROM login_attempts WHERE attempt_key=?", (key,))
            row = None
        if not row:
            conn.execute(
                "INSERT INTO login_attempts(attempt_key,window_started,failures,locked_until) VALUES (?,?,1,0)",
                (key, now),
            )
            return True, 0
        if int(row["failures"]) >= int(limit):
            return False, 1  # vagas ocupadas por tentativas em curso: tentar de novo em instantes
        conn.execute("UPDATE login_attempts SET failures=failures+1 WHERE attempt_key=?", (key,))
    return True, 0


def release_login_slot(key: str) -> None:
    """Devolve a vaga de uma tentativa que não deve contar (sucesso ou recusada adiante)."""
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE login_attempts SET failures=MAX(failures-1,0) WHERE attempt_key=?", (key,))


def settle_login_failure(key: str, limit: int, lock_seconds: int = 900) -> None:
    """A vaga reservada vira falha (fica contada); no limite, trava a chave."""
    now = int(time.time())
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM login_attempts WHERE attempt_key=?", (key,)).fetchone()
        if row and int(row["failures"]) >= int(limit) and int(row["locked_until"]) <= now:
            conn.execute("UPDATE login_attempts SET locked_until=? WHERE attempt_key=?", (now + lock_seconds, key))


def begin_login(email: str, request, max_failures: int, lock_seconds: int):
    """Reserva a tentativa ANTES do scrypt (FAB-0109 M8).

    Três contadores na tabela login_attempts (mesma janela e bloqueio):
    - par e-mail+IP (limite ``max_failures``) e conta, de qualquer IP (LOGIN_ACCOUNT_MAX_FAILURES):
      a tentativa é contada de forma atômica (BEGIN IMMEDIATE) antes de verificar a senha; a
      tentativa acima do limite trava a chave e recebe 429. Antes, só se lia o contador e a
      falha era gravada depois do scrypt: 30 logins paralelos testavam 23 senhas com limite 5;
    - IP, de qualquer conta (LOGIN_IP_MAX_FAILURES): Q01 rev 73 — a vaga também é reservada de
      forma atômica ANTES do scrypt (``reserve_login_slot``: em curso + falhas <= limite); antes, só
      a falha contava, depois do hash, e 20 logins paralelos de contas diferentes passavam com
      limite 4. Sucesso devolve a vaga do IP (login correto não consome o limite de quem divide
      o IP); falha a mantém e, no limite, trava o IP.
    O IP é reservado primeiro; se par ou conta recusarem, a vaga do IP é devolvida.
    Sucesso zera par e conta (``finish_login(..., ok=True)``).
    """
    email = str(email or "")
    ip = remote_ip(request)
    keys = {
        "pair": platform_store.login_key(email, ip),
        "account": platform_store.login_key(email, "*conta*"),
        "ip": platform_store.login_key("*origem*", ip),
    }
    limits = {"pair": max_failures, "account": LOGIN_ACCOUNT_MAX_FAILURES, "ip": LOGIN_IP_MAX_FAILURES}
    login = {"keys": keys, "limits": limits, "lock": lock_seconds}
    for name in ("pair", "account", "ip"):  # bloqueio vigente: nada é reservado
        allowed, retry = platform_store.login_allowed(keys[name], lock_seconds=lock_seconds)
        if not allowed:
            return login, False, retry
    allowed, retry = reserve_login_slot(keys["ip"], limits["ip"])
    if not allowed:
        return login, False, retry
    for name in ("pair", "account"):
        # Conta a tentativa já agora; a (limite+1)-ésima trava a chave.
        platform_store.record_login_failure(keys[name], max_failures=limits[name] + 1, lock_seconds=lock_seconds)
    for name in ("pair", "account"):
        allowed, retry = platform_store.login_allowed(keys[name], lock_seconds=lock_seconds)
        if not allowed:
            release_login_slot(keys["ip"])
            return login, False, retry
    return login, True, 0


def finish_login(login: dict, ok: bool) -> None:
    """Desfecho da tentativa reservada por ``begin_login``."""
    keys, limits = login["keys"], login["limits"]
    if ok:
        platform_store.clear_login_failures(keys["pair"])
        platform_store.clear_login_failures(keys["account"])
        release_login_slot(keys["ip"])
        return
    # Par, conta e IP já foram contados na reserva; a falha mantém a vaga do IP e trava no limite.
    settle_login_failure(keys["ip"], limits["ip"], lock_seconds=login["lock"])


def totp_code(secret_base32: str, at: int | None = None, step: int = 30, digits: int = 6) -> str:
    at = int(at or time.time())
    secret = base64.b32decode(secret_base32.upper() + "=" * ((8 - len(secret_base32) % 8) % 8))
    counter = at // step
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(value).zfill(digits)


def verify_totp(secret_base32: str, code: str) -> bool:
    clean = str(code or "").strip()
    if len(clean) != 6 or not clean.isdigit():
        return False
    now = int(time.time())
    return any(hmac.compare_digest(totp_code(secret_base32, now + delta), clean) for delta in (-30, 0, 30))


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_secret(user_id: str, item: dict) -> str:
    secret, legacy_plaintext = reveal_secret(item["secret_base32"])
    if legacy_plaintext:
        platform_store.set_totp(user_id, protect_secret(secret), bool(item.get("enabled")))
        db.add_audit("security-migration", "encrypt_2fa_secret", "user", user_id, "TOTP secret migrated")
    return secret


def setup_totp(user: dict):
    current = platform_store.get_totp(user["id"])
    if current and current.get("enabled"):
        raise ValueError(
            "2FA já está ativo. Desative-o com o código atual antes de configurar um novo fator."
        )
    secret = new_totp_secret()
    platform_store.set_totp(user["id"], protect_secret(secret), False)
    issuer = quote("RC Geradores")
    account = quote(user.get("email") or user["id"])
    uri = f"otpauth://totp/{issuer}:{account}?secret={secret}&issuer={issuer}&digits=6&period=30"
    return {"secret": secret, "otpauthUri": uri}


def enable_totp(user: dict, code: str):
    item = platform_store.get_totp(user["id"])
    if not item:
        raise ValueError("2FA ainda não configurado")
    secret = _totp_secret(user["id"], item)
    if not verify_totp(secret, code):
        raise ValueError("Código TOTP inválido")
    platform_store.set_totp(user["id"], protect_secret(secret), True)
    db.add_audit(user.get("email") or user["id"], "enable_2fa", "user", user["id"], "TOTP")
    return True


def disable_totp(user: dict, code: str, current_password: str):
    auth_user = db.get_user_auth(user["email"])
    if not auth_user or not verify_password(current_password, auth_user.get("password_hash") or ""):
        raise ValueError("Senha atual inválida")
    item = platform_store.get_totp(user["id"])
    if not item or not item.get("enabled"):
        raise ValueError("2FA não está habilitado")
    secret = _totp_secret(user["id"], item)
    if not verify_totp(secret, code):
        raise ValueError("Código TOTP inválido")
    platform_store.set_totp(user["id"], protect_secret(secret), False)
    db.add_audit(user.get("email") or user["id"], "disable_2fa", "user", user["id"], "TOTP")
    return True


def totp_required(user: dict) -> bool:
    if not TWO_FACTOR_ENFORCED:
        return False
    item = platform_store.get_totp(user["id"])
    return bool(item and item.get("enabled"))


def verify_user_totp(user: dict, code: str | None) -> bool:
    if not TWO_FACTOR_ENFORCED:
        return True
    item = platform_store.get_totp(user["id"])
    if not item or not item.get("enabled"):
        return True
    return verify_totp(_totp_secret(user["id"], item), code or "")


def change_password(user: dict, current_password: str, new_password: str):
    auth_user = db.get_user_auth(user["email"])
    if not auth_user or not verify_password(current_password, auth_user.get("password_hash") or ""):
        raise ValueError("Senha atual inválida")
    db.update_user(user["id"], {"password_hash": hash_password(new_password)}, actor=user["email"])
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
    db.add_audit(user["email"], "change_password", "user", user["id"], "sessões revogadas")


def request_password_reset(email: str, remote_ip: str = ""):
    normalized = email.strip().lower()
    if not platform_store.password_reset_allowed(normalized, remote_ip):
        return None
    user = db.get_user_auth(normalized)
    if not user or not user.get("active"):
        return None
    token = platform_store.create_password_reset(user["id"], PASSWORD_RESET_TTL)
    if PUBLIC_BASE_URL and SMTP_HOST and SMTP_FROM:
        reset_url = f"{PUBLIC_BASE_URL}/reset-password?token={quote(token)}"
        platform_store.enqueue_notification(
            "auth.password_reset",
            "email",
            destination=user["email"],
            subject="RC Geradores — recuperação de senha",
            body=f"Use este link para redefinir sua senha. Ele expira em {PASSWORD_RESET_TTL // 60} minutos:\n\n{reset_url}",
            payload={"userId": user["id"]},
        )
    return True


def confirm_password_reset(token: str, new_password: str):
    password_hash = hash_password(new_password)
    result = platform_store.complete_password_reset(token, password_hash)
    if not result:
        raise ValueError("Token inválido ou expirado")


def list_sessions(user_id: str):
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT token_hash,user_id,expires_at,created_at,last_seen,remote_ip,user_agent FROM sessions WHERE user_id=? ORDER BY last_seen DESC",
            (user_id,),
        ).fetchall()
    return [
        {
            "id": r["token_hash"][:16],
            "expiresAt": r["expires_at"],
            "createdAt": r["created_at"],
            "lastSeen": r["last_seen"],
            "remoteIp": r["remote_ip"],
            "userAgent": r["user_agent"],
        }
        for r in rows
    ]


def revoke_all_sessions(user_id: str):
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
