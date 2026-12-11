"""Simulador de carga, falhas e integridade para a bridge reverse TCP (RCG-07).

Localização escolhida: ``backend/tests/sim/``
Justificativa:
- Fica no domínio auxiliar ``backend/tests/`` em ``check-change-boundaries.mjs``,
  sem tocar ``backend/app/``, ``ops/`` ou ``infrastructure/``;
- Reaproveita ``PYTHONPATH=backend`` já usado pelos demais testes do backend;
- 100% Python stdlib (zero dependências externas novas);
- Isolado em ``127.0.0.1`` e ``TemporaryDirectory`` (nunca toca VM, MikroTik ou
  controladoras reais).
"""
