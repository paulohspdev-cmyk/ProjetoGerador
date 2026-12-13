"""RCG-09 CR-06: o cliente de provisão espera pelo menos o pior caso do serviço privilegiado.

O serviço (provision_service) encerra a operação em OPERATION_TIMEOUT e mata o processo
TERMINATE_GRACE depois (padrão 30 s, faixa 10–120). O cliente (domain_routes) somava a mesma
variável com padrão 5 s e faixa 1–60. Com RC_PROVISION_TERMINATE_GRACE acima de 60, o cliente
desistia antes do serviço terminar: falha reportada com a operação ainda em curso (o padrão
do G-113, FAB-0113/0116).
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = (
    "from app import domain_routes as d, provision_service as p;"
    "print(d.PROVISION_CLIENT_TIMEOUT, p.OPERATION_TIMEOUT, p.TERMINATE_GRACE)"
)
for grace in (None, "10", "45", "90", "120"):
    env = {k: v for k, v in os.environ.items() if k != "RC_PROVISION_TERMINATE_GRACE"}
    if grace is not None:
        env["RC_PROVISION_TERMINATE_GRACE"] = grace
    env["RC_PROVISION_OPERATION_TIMEOUT"] = "300"
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, text=True,
                         capture_output=True, timeout=120, check=False)
    assert out.returncode == 0, out.stderr
    client, operation, service_grace = (float(x) for x in out.stdout.split()[-3:])
    service_worst = operation + service_grace
    assert client >= service_worst + 30.0, (grace, client, service_worst)
    print(f"grace={grace or 'padrão'}: cliente {client:.0f}s >= serviço {service_worst:.0f}s + 30s: OK")
print("RCG-09 CR-06 prazo do cliente cobre o serviço: OK")
