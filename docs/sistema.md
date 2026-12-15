# Arquitetura e controladoras

[Projeto](../README.md) · [Documentação](README.md)

Os caminhos usam a raiz do repositório como referência.

## Arquitetura

```text
Controladora / ativo
        │
        ├─ Modbus TCP direto ───────────────┐
        ├─ Modbus RTU serial ───────────────┤
        ├─ RTU over TCP / gateway ──────────┤
        │                                    ▼
        └─ modem/DTU TCP Client ─► RC Reverse TCP Bridge
                                             │
                                             ▼
                                      Rapid SCADA
                                   Server + Communicator
                                             │
                              canais / histórico / estado
                                             │
                                             ▼
                                      Backend FastAPI
                                             │
                                             ▼
                                      Frontend TanStack
```

O domínio v3 separa as entidades industriais:

```text
Cliente / Site
      │
      ▼
    Asset ───────────────┐
      │                  │ relações de topologia
      ▼                  ▼
Controller Instance ── Asset (rede / ATS / bus / BESS / gerador ...)
      │
      ▼
 Connection
      │
      ▼
Controller Pack
      │
      ▼
Rapid Device / Channels
```

Isso permite representar geradores, rede, ATS, barramento, BESS, motores, switchgear, torres, gateways e instalações com várias controladoras no mesmo site.

Regras de arquitetura:

- **Rapid SCADA é o mestre industrial e a fonte de telemetria/histórico.**
- A **RC Reverse TCP Bridge existe somente para `reverse_tcp`**, quando o modem/DTU inicia a conexão.
- Modbus TCP direto, RTU-over-TCP e serial são provisionados no Communicator e não abrem listener reverso na bridge.
- O caminho normal Rapid → controladora aceita somente leitura Modbus FC03/FC04 pela bridge.
- O frontend não inventa telemetria. Canal não homologado aparece como **N/D**.
- Comandos genéricos são proibidos. O Controller Pack determina capacidades liberadas.
- Estar presente no catálogo não significa estar homologado: somente Controller Packs `production` podem provisionar operação industrial.

## Controller Packs de produção

O estado atual do repositório possui sete packs em `controllers/production/`. O lifecycle de produção autoriza provisionamento, mas **não libera comandos automaticamente**: cada capacidade continua declarada no manifest do pack.

| Modelo              | Estado do pack    | Telemetria                                                      | START/STOP  | AUTO / MAN / TEST | MCB / GCB  |
| ------------------- | ----------------- | --------------------------------------------------------------- | ----------- | ----------------- | ---------- |
| ComAp InteliGen 200 | `field_validated` | validada em campo                                               | habilitados | bloqueados        | bloqueados |
| ComAp IG-NT         | `field_validated` | validada em campo                                               | bloqueados  | bloqueados        | bloqueados |
| ComAp IG4 200       | `field_validated` | validada em campo                                               | bloqueados  | bloqueados        | bloqueados |
| ComAp InteliCompact NT | `field_validated` | validada em campo | bloqueados | bloqueados | bloqueados |
| DSE GenComm Genset  | `production`      | pack de leitura; canais ainda sem `validatedTelemetry` de campo | bloqueados  | bloqueados        | bloqueados |
| DSE5210             | `production`      | pack de leitura; canais ainda sem `validatedTelemetry` de campo | bloqueados  | bloqueados        | bloqueados |
| DSE5xx GenComm | `production` | pack de leitura; canais ainda sem `validatedTelemetry` de campo | bloqueados | bloqueados | bloqueados |

No InteliGen 200, START/STOP são os únicos comandos atualmente homologados. AUTO, MANUAL, TEST, MCB, GCB e paralelismo permanecem bloqueados até homologação específica por modelo.

A configuração de campo original do primeiro InteliGen 200 utilizou:

```text
Reverse TCP externo: 15001
Bridge local Rapid:   127.0.0.1:25001
Modbus Unit ID:       2
Rapid Device:         200
Rapid Channels:       2001..2008
```

O runtime multi-device resolve a identidade pelo binding real do equipamento. Rapid Device não é usado como autorização de segurança. Qualquer comando exige simultaneamente Controller Pack de produção, capacidade explicitamente habilitada no manifest, binding coerente com cadastro/porta/Unit/Device, controle explicitamente habilitado e retorno válido do controlador.

## Catálogo de controladoras

`controllers/catalog/catalog-v1.json` mantém o catálogo de modelos alvo ComAp e DSE. O catálogo é separado dos Controller Packs:

```text
CATÁLOGO  → modelo conhecido pelo produto; sem polling/comando automático
LAB       → pack em investigação; não provisionável em produção
PRODUCTION→ pack homologado e autorizado pelo provisionador
```

Essa separação evita transformar uma lista de compatibilidade desejada em suporte industrial não testado.

## Operação industrial v3

A plataforma possui módulos persistentes para:

- alarmes industriais ativos e reconhecimento;
- histórico de processo separado da auditoria administrativa;
- tendências analógicas pelo archive do Rapid SCADA;
- planos preventivos por horímetro e/ou calendário;
- histórico de manutenção;
- escalonamento de alarmes somente para notificações;
- topologia entre assets;
- relatórios CSV/XLSX/PDF;
- scheduler de backup, relatório e notificação;
- tokens de API e integrações.

Alarmes nativos individuais da controladora só são exibidos quando seus códigos/bitfields forem homologados no Controller Pack. Enquanto isso, a plataforma registra apenas condições que consegue provar (por exemplo, perda de comunicação, estado de alerta ou `alarm_count` quando o canal existe).

## Estrutura

```text
frontend/src/                         frontend React/TanStack
frontend/public/                      ativos visuais
backend/                     API FastAPI, auth, RBAC, worker e integrações
controllers/catalog/         catálogo alvo, sem poder industrial
controllers/production/      Controller Packs homologados
controllers/lab/             controladoras em investigação
rapid/reader/                leitor oficial do Rapid SCADA Server
rapid/templates/             templates do Communicator
rapid/provisioning/          provisionamento/reconcile/deprovision seguro
infrastructure/systemd/                 serviços Linux
infrastructure/nginx/                   proxy da aplicação
ops/install.sh               instalação/reaplicação da VM
ops/deploy_release.sh         deploy controlado por commit
ops/status.sh                diagnóstico detalhado
ops/vm-smoke.sh              teste de aceitação pós-instalação
docs/                        arquitetura e auditorias
.github/workflows/ci.yml     validação de build e política industrial
```
