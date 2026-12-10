# Servico systemd da bridge (RCG-07, FAB-0091)

Arquivo: `infrastructure/systemd/rc-geradores-bridge.service`.
Teste de regressao: `backend/tests/bridge_service_unit.py`, que roda em `ops/run_backend_tests.sh`.
Origem dos achados: FAB-0086 (producao), P1, P2, P7 e P8.

## (a) LimitNOFILE=16384

Descritores por porta reverse ativa:

| Item | Descritores |
|---|---|
| Listener publico 150xx | 1 |
| Listener local 250xx (127.0.0.1) | 1 |
| Socket do modem | 1 |
| Rapid (1 conexao; 2 durante a reconexao) | 1 a 2 |
| Troca de peer (protecao de sessao ativa) | +1 transitorio |
| **Total** | **ate ~5** |

- Producao (FAB-0086): 55 descritores para 8 portas ativas e 24 de admissao. Bate com a conta: 32 listeners + 8 modems + 8 Rapid + 7 de base.
- Meta de 500 modems: 500 x 5 = 2.500, mais portas de admissao, SQLite, journal e sockets de controle.
- O padrao do systemd (soft 1024) estoura perto de 200-250 portas ativas. O resultado seria `EMFILE` no accept: modems e Rapid sem conexao.
- **16384** da cerca de 6 vezes de margem sobre 500 modems, cobre reconexoes em rajada (CGNAT) e fica muito abaixo de `fs.nr_open` (1048576).
- `LimitNOFILE=N` define soft e hard iguais.

## (b) Ordem com o Rapid: a bridge sobe antes

- A bridge e o **servidor** das portas locais 250xx. O `scadacomm6` e **cliente** TCP (`ReconnectAfter=2`, `StayConnected=true`).
- A bridge nao depende do Rapid: le o SQLite e aceita conexoes.
- Por isso: `Before=scadacomm6.service` na unit da bridge.
  - Na partida, as portas 250xx ja existem quando o Communicator inicia.
  - No desligamento a ordem se inverte: o Rapid fecha antes e a bridge para sem clientes pendurados.
- So ordenacao: **sem** `Wants`/`Requires`/`BindsTo`. Parar ou falhar a bridge nunca derruba o Rapid, e vice-versa.
- A unit do `scadacomm6` (instalada pelo Rapid SCADA) nao recebe `After=` da bridge, entao **nao ha ciclo**.
- Medido no deploy de 2026-12-10 15:34: com a ordem antiga, o Rapid reconectou sozinho em 0-9 s. A ordem nova evita essa janela no boot.
- Com `Type=simple` a ordem vale ate o processo ser criado, nao ate as portas abrirem. Ela so fica exata com o item (d).

## (c) Reinicio sem desistir

| Diretiva | Valor | Efeito |
|---|---|---|
| `Restart` | `always` | Reinicia tambem em saida 0 inesperada e por sinal. `systemctl stop` continua parando. |
| `RestartSec` | 2 | Primeira espera |
| `RestartSteps` / `RestartMaxDelaySec` | 6 / 60 | Backoff progressivo de 2 s ate 60 s. Exige systemd 254 ou mais; a VM roda 255. |
| `StartLimitIntervalSec` | 0 | Sem limite de partidas. Antes eram 5 falhas em 10 s e a bridge ficava parada para sempre. |
| `TimeoutStopSec` | 30 | Uma parada travada nao segura o reinicio pelos 90 s padrao. A bridge usa 5 s por porta (`RC_RAPID_BRIDGE_STOP_TIMEOUT`). |

Alerta: cada reinicio fica no journal e no contador `NRestarts`:

    systemctl show -p NRestarts rc-geradores-bridge

Expor isso no painel e trabalho do setor de observabilidade.

Erro de configuracao (N19): o processo falha na importacao e reinicia com backoff ate 60 s. Nao entra em laco de 3 s.

## (d) Watchdog e readiness (preparado, NAO ativo)

Ativar so quando o codigo da bridge enviar `READY=1` e `WATCHDOG=1` (sd_notify, E01):

    Type=notify
    NotifyAccess=main
    WatchdogSec=30

O teste bloqueia `WatchdogSec` ou `Type=notify` sem `sd_notify` no codigo. Sem isso o systemd nunca concluiria o start, ou mataria a bridge a cada 30 s.

## Instalacao

- O `ops/deploy_release_v2.sh` ja instala as units do release e faz `daemon-reload`.
- A mudanca da unit dispara o restart da bridge pela regra atual do deploy.
- Rollback: o deploy guarda a unit anterior em `${BACKUP}/systemd`.
