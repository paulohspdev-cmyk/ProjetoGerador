import os
from pathlib import Path

from .env_values import env_float

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENVIRONMENT = os.environ.get("RC_ENVIRONMENT", "development").strip().lower() or "development"
DATA_DIR = Path(os.environ.get("RC_DATA_DIR", "/var/lib/rc-geradores"))
DB_FILE = Path(os.environ.get("RC_DB_FILE", DATA_DIR / "rc-geradores.db"))
RAPID_BINDINGS_FILE = Path(os.environ.get("RC_RAPID_BINDINGS", DATA_DIR / "rapid-bindings.json"))
RAPID_READER_DLL = Path(os.environ.get("RC_RAPID_READER", "/opt/rc-geradores/.rapid-reader/RcRapidReader.dll"))
RAPID_SCADA_ROOT = Path(os.environ.get("RC_RAPID_SCADA_ROOT", "/opt/scada"))
RAPID_COMM_CONFIG = Path(os.environ.get("RC_RAPID_COMM_CONFIG", RAPID_SCADA_ROOT / "ScadaComm/Config/ScadaCommConfig.xml"))
RAPID_ARCHIVE_DIR = Path(os.environ.get("RC_RAPID_ARCHIVE_DIR", RAPID_SCADA_ROOT / "Archive"))
RAPID_CACHE_TTL = env_float("RC_RAPID_CACHE_TTL", 0.75, 0.05, 60.0)
CONTROL_SOCKET = os.environ.get("RC_RAPID_CONTROL_SOCKET", "/run/rc-geradores/control.sock")
BRIDGE_STATUS_FILE = Path(os.environ.get("RC_BRIDGE_STATUS_FILE", "/run/rc-geradores/bridge-status.json"))
APP_VERSION = os.environ.get("RC_APP_VERSION", "3.0.0").strip() or "3.0.0"

AUTH_COOKIE_NAME = os.environ.get("RC_AUTH_COOKIE", "rc_session")
AUTH_SESSION_TTL = int(os.environ.get("RC_AUTH_SESSION_TTL", "43200"))
AUTH_COOKIE_SECURE = os.environ.get("RC_AUTH_COOKIE_SECURE", "0").strip() == "1"
LOGIN_MAX_FAILURES = int(os.environ.get("RC_LOGIN_MAX_FAILURES", "5"))
LOGIN_LOCK_SECONDS = int(os.environ.get("RC_LOGIN_LOCK_SECONDS", "900"))
# FAB-0109 M8: limites por conta (qualquer IP) e por IP (qualquer conta) na mesma janela.
LOGIN_ACCOUNT_MAX_FAILURES = int(
    os.environ.get("RC_LOGIN_ACCOUNT_MAX_FAILURES", str(2 * LOGIN_MAX_FAILURES))
)
LOGIN_IP_MAX_FAILURES = int(os.environ.get("RC_LOGIN_IP_MAX_FAILURES", str(4 * LOGIN_MAX_FAILURES)))
PASSWORD_RESET_TTL = int(os.environ.get("RC_PASSWORD_RESET_TTL", "1800"))
PUBLIC_BASE_URL = os.environ.get("RC_PUBLIC_BASE_URL", "").rstrip("/")
TOTP_KEY_FILE = Path(os.environ.get("RC_TOTP_KEY_FILE", DATA_DIR / ".secrets" / "totp-fernet.key"))
TWO_FACTOR_ENFORCED = os.environ.get("RC_2FA_ENFORCED", "1").strip() == "1"

ADMIN_NAME = os.environ.get("RC_ADMIN_NAME", "Administrador")
ADMIN_EMAIL = os.environ.get("RC_ADMIN_EMAIL", "admin@rcgeradores.local").strip().lower()
ADMIN_PASSWORD = os.environ.get("RC_ADMIN_PASSWORD", "")
API_DOCS_ENABLED = os.environ.get("RC_API_DOCS", "0").strip() == "1"

SMTP_HOST = os.environ.get("RC_SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("RC_SMTP_PORT", "587"))
SMTP_USER = os.environ.get("RC_SMTP_USER", "").strip()
SMTP_PASSWORD = os.environ.get("RC_SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("RC_SMTP_FROM", "").strip()
SMTP_STARTTLS = os.environ.get("RC_SMTP_STARTTLS", "1").strip() == "1"
WHATSAPP_API_URL = os.environ.get("RC_WHATSAPP_API_URL", "").strip()
WHATSAPP_API_TOKEN = os.environ.get("RC_WHATSAPP_API_TOKEN", "")
ALLOW_PRIVATE_WEBHOOKS = os.environ.get("RC_ALLOW_PRIVATE_WEBHOOKS", "0").strip() == "1"
BACKUP_RETENTION = int(os.environ.get("RC_BACKUP_RETENTION", "14"))
BACKUP_OFFSITE_DIR = os.environ.get("RC_BACKUP_OFFSITE_DIR", "").strip()
BACKUP_OFFSITE_KEY_FILE = os.environ.get("RC_BACKUP_OFFSITE_KEY_FILE", "").strip()
BACKUP_OFFSITE_REQUIRED = os.environ.get("RC_BACKUP_OFFSITE_REQUIRED", "0").strip() == "1"
RETENTION_AUDIT_DAYS = int(os.environ.get("RC_RETENTION_AUDIT_DAYS", "730"))
RETENTION_PROCESS_DAYS = int(os.environ.get("RC_RETENTION_PROCESS_DAYS", "365"))
RETENTION_EVENT_DAYS = int(os.environ.get("RC_RETENTION_EVENT_DAYS", "365"))
RETENTION_NOTIFICATION_DAYS = int(os.environ.get("RC_RETENTION_NOTIFICATION_DAYS", "180"))

CORS_ORIGINS = [
    item.strip()
    for item in os.environ.get("RC_CORS_ORIGINS", "http://localhost,http://127.0.0.1").split(",")
    if item.strip()
]
TRUSTED_PROXY_CIDRS = [
    item.strip()
    for item in os.environ.get(
        "RC_TRUSTED_PROXY_CIDRS",
        "127.0.0.1/32,::1/128",
    ).split(",")
    if item.strip()
]
