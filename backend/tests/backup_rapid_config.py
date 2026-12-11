"""FAB-0109: o backup completo inclui a configuração do Rapid Server, Web e Agent.

Defeito (FAB-0096 / FAB-0105 I8): o backup diário levava BaseDAT, Config e ScadaComm/Config,
mas NÃO ScadaServer/Config (arquivos, retenção, módulos), ScadaWeb/config nem
ScadaAgent/Config. Um restore deixava esses três com a configuração da instalação nova.

Esperado: as três pastas entram no .tar.gz (rapid-scada/ScadaServerConfig, ScadaWebConfig,
ScadaAgentConfig); restore_archive(restore_rapid=True) as repõe; ausentes não quebram o backup;
restore_rapid=False não toca nelas.
"""

import os
import tarfile
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-bkrapid-", ignore_cleanup_errors=True)
root = Path(tmp.name)
scada = root / "scada"
os.environ["RC_DATA_DIR"] = str(root / "data")
os.environ["RC_DB_FILE"] = str(root / "data" / "bk.db")
os.environ["RC_ENV_FILE"] = str(root / "rc-geradores.env")
os.environ["RC_RAPID_SCADA_ROOT"] = str(scada)
os.environ["RC_RAPID_ARCHIVE_DIR"] = str(root / "no-archive")
os.environ["RC_RAPID_BINDINGS"] = str(root / "data" / "rapid-bindings.json")
os.environ["RC_BACKUP_INCLUDE_SECRETS"] = "0"
for name in ("RC_BACKUP_OFFSITE_DIR", "RC_BACKUP_OFFSITE_REQUIRED", "RC_BACKUP_OFFSITE_KEY_FILE"):
    os.environ.pop(name, None)

FILES = {
    "ScadaServer/Config/ScadaServerConfig.xml": "<ScadaServerConfig retention='30'/>",
    "ScadaWeb/config/ScadaWebConfig.xml": "<ScadaWebConfig/>",
    "ScadaAgent/Config/ScadaAgentConfig.xml": "<ScadaAgentConfig/>",
    "BaseDAT/cnl.dat": "dat",
    "ScadaComm/Config/ScadaCommConfig.xml": "<ScadaCommConfig/>",
}
for rel, text in FILES.items():
    (scada / rel).parent.mkdir(parents=True, exist_ok=True)
    (scada / rel).write_text(text, encoding="utf-8")

from app import db, ops_store, platform_store  # noqa: E402
from app.backup_manager import create_full_backup, restore_archive  # noqa: E402

db.init_db()
ops_store.init_ops_db()
platform_store.init_platform_db()
backup = create_full_backup("teste", retention=3)
assert backup["result"] == "OK", backup
with tarfile.open(backup["path"], "r:gz") as tar:
    names = set(tar.getnames())
for member in ("rapid-scada/ScadaServerConfig/ScadaServerConfig.xml",
               "rapid-scada/ScadaWebConfig/ScadaWebConfig.xml",
               "rapid-scada/ScadaAgentConfig/ScadaAgentConfig.xml"):
    assert member in names, (member, sorted(n for n in names if n.startswith("rapid-scada")))
print("Backup inclui ScadaServer/Config, ScadaWeb/config e ScadaAgent/Config: OK")

for rel in list(FILES)[:3]:
    (scada / rel).write_text("alterado depois do backup", encoding="utf-8")
restore_archive(backup["path"], restore_rapid=False)
assert (scada / "ScadaServer/Config/ScadaServerConfig.xml").read_text(encoding="utf-8") == "alterado depois do backup"
restore_archive(backup["path"], restore_rapid=True)
for rel in list(FILES)[:3]:
    assert (scada / rel).read_text(encoding="utf-8") == FILES[rel], rel
print("restore_rapid=True repõe as três pastas; restore_rapid=False não as toca: OK")

import shutil  # noqa: E402

shutil.rmtree(scada / "ScadaAgent")
backup2 = create_full_backup("teste-sem-agent", retention=3)
assert backup2["result"] == "OK", backup2
print("Pasta ausente (Agent) não quebra o backup: OK")

# Q01 rev 73: coerência de segredos. Sem marcador de segredo, o backup segue "sem segredos".
import stat  # noqa: E402

from app import db as _db  # noqa: E402


def last_backup_audit() -> str:
    with _db.connect() as conn:
        row = conn.execute(
            "SELECT detail FROM audit_log WHERE action='backup' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    return row[0]


assert backup2["secretsIncluded"] is False and backup2["rapidConfigSecretFiles"] == [], backup2
assert "secrets=excluded" in last_backup_audit(), last_backup_audit()
if os.name != "nt":
    assert stat.S_IMODE(os.stat(backup2["path"]).st_mode) == 0o640, oct(os.stat(backup2["path"]).st_mode)
print("Configuração sem segredo: secretsIncluded=false, auditoria 'excluded': OK")

# Arquivo confidencial sintético no Web (SecretKey) e senha no Server, com INCLUDE_SECRETS=0.
(scada / "ScadaWeb/config/ScadaWebConfig.xml").write_text(
    "<ScadaWebConfig><ClientConnection><SecretKey>SEGREDO-SINTETICO-123</SecretKey>"
    "</ClientConnection></ScadaWebConfig>", encoding="utf-8")
(scada / "ScadaServer/Config/Db.xml").write_text("<Db Password='sintetica'/>", encoding="utf-8")
backup3 = create_full_backup("teste-segredo", retention=3)
assert backup3["result"] == "OK", backup3
assert backup3["productSecretsIncluded"] is False, backup3
assert backup3["secretsIncluded"] is True, backup3
assert backup3["rapidConfigSecretFiles"] == [
    "rapid-scada/ScadaServerConfig/Db.xml", "rapid-scada/ScadaWebConfig/ScadaWebConfig.xml",
], backup3["rapidConfigSecretFiles"]
audit = last_backup_audit()
assert "secrets=rapid-config(2)" in audit and "excluded" not in audit, audit
if os.name != "nt":
    assert stat.S_IMODE(os.stat(backup3["path"]).st_mode) == 0o600, oct(os.stat(backup3["path"]).st_mode)
with tarfile.open(backup3["path"], "r:gz") as tar:
    assert "product/rc-geradores.env" not in tar.getnames()  # segredos do produto seguem fora
print("Configuração Rapid com segredo: secretsIncluded=true com a lista, auditoria "
      "'rapid-config(2)', arquivo 0600; env do produto continua fora: OK")
print("RC Geradores backup da configuração Rapid Server/Web/Agent (FAB-0109): OK")
