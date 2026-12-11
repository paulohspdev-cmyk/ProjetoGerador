"""FAB-0109: limite/rotação do arquivo de minutos do Rapid (configure_archive_retention.py).

Defeito (FAB-0096 B2): retenção de 365 dias no arquivo de minutos (~175 GB/ano com 1000
geradores, 40 GB livres) e nenhuma ferramenta versionada para limitá-la.

ScadaServerConfig.xml de teste com a estrutura lida na VM (FAB-0096): Archive Min/Hour
ModArcBasic com filhos <Option name value/>. Pastas MinAAAAMMDD de tamanhos conhecidos.
  1) dry-run (padrão): mede (média dos últimos 7 dias completos, hoje fora), mostra o plano, não
     grava;
  2) --days 30 --confirm: só o Retention do Min muda (Hour e o resto do XML idênticos, byte a
     byte); backup criado; sem --restart nada é reiniciado;
  3) --max-gb: dias = teto / média diária;
  4) estrutura inesperada (2 Retention, Archive ausente, módulo diferente): saída 3, sem gravar;
  5) faixa de dias, --restart sem --confirm: saída 2; --restart chama systemctl restart;
  6) projeção acima do disco: --confirm recusado (4);
  7) Q01 rev 73: desligado por padrão — --confirm sem RC_RAPID_ARCHIVE_RETENTION_POLICY: 6, nada
     gravado (dry-run segue funcionando);
  8) Q01 rev 73: restart falhou -> XML original reposto (byte a byte) e saída 5.
"""

import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "rapid" / "provisioning"))
import configure_archive_retention as car  # noqa: E402

XML = """<?xml version="1.0" encoding="utf-8"?>
<ScadaServerConfig>
  <!-- comentário preservado -->
  <Archives>
    <Archive active="true" code="Cur" name="Current data" kind="Current" module="ModArcBasic">
      <Option name="FlushPeriod" value="30" />
    </Archive>
    <Archive active="true" code="Min" name="Minute archive" kind="Historical" module="ModArcBasic">
      <Option name="IsPeriodic" value="true" />
      <Option name="Retention" value="365" />
      <Option name="WritingPeriod" value="1" />
    </Archive>
    <Archive active="true" code="Hour" name="Hourly archive" kind="Historical" module="ModArcBasic">
      <Option name="Retention" value="365" />
    </Archive>
    <Archive active="false" code="MinCopy" name="Minute archive copy" kind="Historical" module="ModArcPostgreSql">
      <Option name="Retention" value="365" />
    </Archive>
  </Archives>
</ScadaServerConfig>
"""
MB = 1024 * 1024
tmp = tempfile.TemporaryDirectory(prefix="rc-arc-", ignore_cleanup_errors=True)
root = Path(tmp.name)
config = root / "ScadaServerConfig.xml"
arc = root / "Archive" / "Min"
for i, size in enumerate([5, 10, 10, 10, 10, 10, 10, 10, 99]):  # 8 dias completos + hoje
    day = arc / f"Min202612{i + 1:02d}"
    day.mkdir(parents=True)
    (day / "data.dat").write_bytes(b"x" * (size * MB))
TODAY = "20261209"
real_measure = car.measure
car.measure = lambda archive_dir, code, today=None: real_measure(archive_dir, code, TODAY)
calls = []
real_run = subprocess.run


def fake_run(cmd, *a, **k):
    if cmd and cmd[0] == "systemctl":
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return real_run(cmd, *a, **k)


car.subprocess.run = fake_run


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    real_err = sys.stderr
    sys.stderr = err
    try:
        code = car.run(["--config", str(config), "--archive-dir", str(arc), *argv], out=out)
    finally:
        sys.stderr = real_err
    return code, out.getvalue(), err.getvalue()


import json  # noqa: E402

# 1) Dry-run.
config.write_text(XML, encoding="utf-8")
code, out, _ = run("--days", "30")
report = json.loads(out)
assert code == 0 and report["retentionNow"] == 365 and report["retentionNew"] == 30, report
assert report["measure"]["bytesPerDay"] == 10 * MB and report["measure"]["sampleDays"] == 7, report["measure"]
assert report["projectedBytes"] == 300 * MB and config.read_text(encoding="utf-8") == XML
print("Dry-run: 10 MB/dia (7 dias completos, hoje fora), projeção 300 MB, nada gravado: OK")

# 7) Desligado por padrão: sem política aprovada, --confirm não grava.
os.environ.pop(car.POLICY_ENV, None)
config.write_text(XML, encoding="utf-8")
code, _out, err = run("--days", "30", "--confirm")
assert code == car.EXIT_DISABLED and config.read_text(encoding="utf-8") == XML and calls == [], (code, err)
assert car.POLICY_ENV in err, err
assert not list(config.parent.glob("*.bak-retention-*")), "backup criado sem política"
print("Sem RC_RAPID_ARCHIVE_RETENTION_POLICY: --confirm recusado (6), nada gravado: OK")
os.environ[car.POLICY_ENV] = "TESTE-POLITICA-SINTETICA"

# 2) --confirm.
code, out, _ = run("--days", "30", "--confirm")
report = json.loads(out)
new = config.read_text(encoding="utf-8")
assert code == 0 and report["result"] == "gravado" and calls == [], (code, out)
assert new == XML.replace('<Option name="Retention" value="365" />\n      <Option name="WritingPeriod"',
                          '<Option name="Retention" value="30" />\n      <Option name="WritingPeriod"', 1), new
assert car.read_retention(config, "Hour")[0] == 365 and car.read_retention(config, "Min")[0] == 30
assert Path(report["backup"]).read_text(encoding="utf-8") == XML
assert report["policy"] == "TESTE-POLITICA-SINTETICA", report
print("--confirm --days 30: só o Retention do Min mudou; Hour/comentário/resto idênticos; backup: OK")

# 3) --max-gb.
config.write_text(XML, encoding="utf-8")
code, out, _ = run("--max-gb", str(200 / 1024))
assert code == 0 and json.loads(out)["retentionNew"] == 20, out
print("--max-gb: 200 MB / 10 MB por dia = 20 dias: OK")

# 4) Estrutura inesperada.
for bad in (XML.replace('<Option name="WritingPeriod" value="1" />', '<Option name="Retention" value="9" />'),
            XML.replace('code="Min"', 'code="Minx"'),
            XML.replace('code="Min" name="Minute archive" kind="Historical" module="ModArcBasic"',
                        'code="Min" name="Minute archive" kind="Historical" module="ModArcPostgreSql"')):
    config.write_text(bad, encoding="utf-8")
    code, _out, err = run("--days", "30", "--confirm")
    assert code == car.EXIT_STRUCTURE and config.read_text(encoding="utf-8") == bad, (code, err)
print("Estrutura inesperada (2 Retention, Archive ausente, módulo diferente): recusada sem gravar: OK")

# 5) Uso e --restart.
config.write_text(XML, encoding="utf-8")
assert run("--days", "3")[0] == car.EXIT_USAGE
assert run("--days", "30", "--restart")[0] == car.EXIT_USAGE and config.read_text(encoding="utf-8") == XML
code, out, _ = run("--days", "60", "--confirm", "--restart")
assert code == 0 and calls == [["systemctl", "restart", "scadaserver6.service"]], (code, calls)
print("Faixa de dias e --restart sem --confirm: 2; --restart reinicia só o scadaserver6: OK")

# 6) Disco insuficiente.
config.write_text(XML, encoding="utf-8")
real_disk = car.shutil.disk_usage
car.shutil.disk_usage = lambda path: real_disk(path)._replace(free=100 * MB)
try:
    code, _out, err = run("--days", "365", "--confirm")
finally:
    car.shutil.disk_usage = real_disk
assert code == car.EXIT_DISK and config.read_text(encoding="utf-8") == XML, (code, err)
print("Projeção acima de 80% do disco: --confirm recusado (4), nada gravado: OK")
# 8) Restart falhou: o XML volta ao original (nada armado para a próxima partida).
config.write_text(XML, encoding="utf-8")
calls.clear()


def failing_run(cmd, *a, **k):
    if cmd and cmd[0] == "systemctl":
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "Job for scadaserver6.service failed")
    return real_run(cmd, *a, **k)


car.subprocess.run = failing_run
try:
    code, _out, err = run("--days", "45", "--confirm", "--restart")
finally:
    car.subprocess.run = fake_run
assert code == car.EXIT_RESTART, (code, err)
assert config.read_text(encoding="utf-8") == XML, config.read_text(encoding="utf-8")
assert "XML original reposto (Retention=365)" in err, err
assert calls == [["systemctl", "restart", "scadaserver6.service"]], calls
print("Restart falhou: XML original reposto byte a byte, saída 5: OK")
print("RC Geradores retenção do arquivo histórico do Rapid (FAB-0109): OK")
