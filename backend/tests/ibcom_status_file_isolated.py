"""RCG-08 F10-02: o arquivo de status IB-COM segue RC_DATA_DIR quando RC_IBCOM_WEB_STATUS_FILE não
é definido. Antes ia sempre para /var/lib/rc-geradores, e testes com RC_DATA_DIR temporário
gravavam no diretório real (no Windows de desenvolvimento, D:/var)."""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-f10-ibcom-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
os.environ.pop("RC_IBCOM_WEB_STATUS_FILE", None)

from app import ibcom_web  # noqa: E402
from app.config import DATA_DIR  # noqa: E402

assert ibcom_web._STATUS_FILE == DATA_DIR / "ibcom-web-status.json", ibcom_web._STATUS_FILE
assert Path(tmp.name) in ibcom_web._STATUS_FILE.parents
print("1) sem RC_IBCOM_WEB_STATUS_FILE, o status IB-COM fica em RC_DATA_DIR: OK")
print("RCG-08 F10-02 isolamento do status IB-COM: OK")
