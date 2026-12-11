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

## (d) Watchdog e readiness (ATIVO; codigo do E01 em `fix/rcg07-bridge-sd-notify` f23dbba)

```ini
Type=notify
NotifyAccess=main
WatchdogSec=30
TimeoutStartSec=60
```

| Mensagem | Quando o codigo envia | Efeito |
|---|---|---|
| `READY=1` | Depois do socket de controle, do socket IG4 LAB e dos listeners da 1a reconciliacao. **Sem READY** se a 1a reconciliacao falhar, ou se houver portas configuradas e 0 listeners: o `TimeoutStartSec=60` derruba e o `Restart=always` tenta de novo com backoff (2 s ate 60 s). | O start so conclui com as portas abertas. Com `Before=scadacomm6`, o Rapid so parte depois disso (H09: "0 READY antes dos listeners"). |
| `WATCHDOG=1` | Task do proprio event loop, a cada min(`WatchdogSec`/3, 10 s) = 10 s | Loop travado por 30 s: o systemd aborta (SIGABRT) e o `Restart=always` sobe de novo (H09: reacao <= 30 s). |
| `STATUS=degraded:<portas>` | Parte das portas sem listener: READY e enviado, com as portas faltantes no STATUS e alerta/metrica | `systemctl status` mostra o degradado; o servico fica ativo para as portas que abriram. |
| `STOPPING=1` | No encerramento | Parada registrada |

- `NotifyAccess=main`: so o processo principal notifica. No template, o `env` do `ExecStart` faz exec do python, que mantem o mesmo PID.
- `TimeoutStartSec=60`: sem READY em 60 s, a partida falha e reinicia com backoff. Esta acima do `WatchdogSec`, para que um start lento nao seja confundido com loop travado.
- **Deploy:** a mudanca da unit reinicia a bridge, e com `Type=notify` o `systemctl restart` espera o READY. Release com codigo sem sd_notify e unit notify falharia no start, e o deploy faria rollback. O teste `backend/tests/bridge_service_unit.py` impede essa combinacao no repositorio: exige `READY=1`, `WATCHDOG=1` e `NOTIFY_SOCKET` no codigo.
- **Ordem de merge:** esta branch (`fix/rcg07-servico-unit-notify`) contem o merge de `f23dbba` (que inclui `1181b27`). Ela entra depois, ou junto, da branch do E01.
- **Nao medido:**
  - em systemd real: tempo ate o READY com 500 portas, reacao do watchdog e recuperacao em <= 45 s;
  - se o temporizador do watchdog arma antes do READY. Se armar, a partida precisa terminar em menos de 30 s;
  - esses itens ficam para o ensaio H09.

## Instalacao

- O `ops/deploy_release_v2.sh` ja instala as units do release e faz `daemon-reload`.
- A mudanca da unit dispara o restart da bridge pela regra atual do deploy.
- Rollback: o deploy guarda a unit anterior em `${BACKUP}/systemd`.

## (e) Varias instancias: `rc-geradores-bridge@.service` (Setor 6, preparado, NAO ativo)

- Uma instancia por grupo de portas remotas, para dividir 500 modems em processos independentes.
- Nao muda a forma como os modems conectam: cada modem continua na mesma porta 150xx.
- A unit unica `rc-geradores-bridge.service` continua sendo o padrao.
  - O deploy instala o template em `/etc/systemd/system`, mas nao habilita nem inicia nenhuma instancia.

### Contrato com o codigo (combinado com o E01)

| Variavel | Origem | Significado |
|---|---|---|
| `RC_BRIDGE_INSTANCE` | `%i`, fixado no `ExecStart` | Nome do grupo |
| `RC_BRIDGE_STATUS_FILE` | `/run/rc-geradores/bridge-%i-status.json`, fixado no `ExecStart` | Status por instancia |
| `RC_BRIDGE_PORT_GROUP` | `/etc/rc-geradores/bridge-%i.env` | Faixas de portas remotas, ex. `15001-15020,15030`. Vazio = todas (comportamento atual). |
| `RC_BRIDGE_CONTROL` | `/etc/rc-geradores/bridge-%i.env` | 1 = esta instancia abre `control.sock` e as portas de admissao. So uma instancia pode ter 1. Padrao: 1 se o grupo for vazio, 0 se nao for. |

A identidade fica no `ExecStart` (via `env`) porque `EnvironmentFile=` sobrepoe `Environment=`. Um `RC_BRIDGE_STATUS_FILE` em `/etc/rc-geradores.env` faria todas as instancias escreverem no mesmo arquivo.

### Falha fechada (pre-condicao executavel)

O `ExecCondition` roda `ops/bridge_instance_check.py %i` antes de qualquer listener. Recusa, e o systemd pula a partida com o motivo no journal, sem estado de falha e sem laco de reinicio, quando:

- o codigo instalado nao declara `BRIDGE_PORT_GROUP_CONTRACT = <int >= 1>`. E uma atribuicao real de modulo em `backend/app`, lida por AST: comentario ou texto nao contam;
- `RC_BRIDGE_PORT_GROUP` esta vazio ou invalido: faixa invertida, porta fora de 1-65535 ou portas repetidas;
- o grupo se sobrepoe ao de outra instancia (`/etc/rc-geradores/bridge-*.env`). Arquivo ilegivel tambem recusa;
- outra instancia ja tem `RC_BRIDGE_CONTROL=1`;
- a unit unica `rc-geradores-bridge.service` nao esta inequivocamente parada. Libera so com `ActiveState` `inactive` ou `failed`, lido por `systemctl show` com codigo 0. Unit ativa, em transicao, saida vazia ou desconhecida, `systemctl` com erro e qualquer excecao do verificador recusam (falha fechada).

Outras protecoes:

- Sem `/etc/rc-geradores/bridge-%i.env`, o `AssertPathExists` recusa a partida.
- Os arquivos de grupo ficam em `0640 root:rcgeradores`: o verificador roda como `rcgeradores`.
- **Sem `Conflicts=`.** Com ele, uma tentativa de `start` pararia a unit unica de producao na mesma transacao, mesmo que a instancia fosse recusada depois. Q01, revisao 02.
- Contrato para o runtime (E01): com `RC_BRIDGE_INSTANCE` definido, recusar grupo vazio ou invalido antes de abrir qualquer listener, como defesa em profundidade.
- O teste exige o template, executa o verificador nos casos de recusa e de aceite, e impede divergencia de restart, limite, usuario e hardening com a unit unica.

### Migracao (quando autorizada, em janela; nao medida em systemd real)

1. Criar `/etc/rc-geradores/bridge-<grupo>.env` (`0640 root:rcgeradores`):
   - faixas sem sobreposicao, cobrindo todas as portas;
   - exatamente um arquivo com `RC_BRIDGE_CONTROL=1`.
2. Conferir os arquivos com o verificador, sem subir nada. O resultado esperado e a recusa "unit unica ativa": isso prova que o resto passou.

   ```sh
   sudo -u rcgeradores env $(cat /etc/rc-geradores/bridge-<grupo>.env) \
     /opt/rc-geradores/backend/.venv/bin/python /opt/rc-geradores/ops/bridge_instance_check.py <grupo>
   ```

3. `systemctl disable --now rc-geradores-bridge.service`. A partir daqui as portas ficam fechadas.
4. `systemctl enable --now rc-geradores-bridge@<grupo>.service` para cada grupo. Depois, as verificacoes do runbook (`docs/technical/BRIDGE_RUNBOOK.md`) por instancia.
5. Rollback:

   ```sh
   systemctl disable --now 'rc-geradores-bridge@*'
   systemctl enable --now rc-geradores-bridge.service
   ```

Pendente para a migracao: `ops/deploy_release_v2.sh` e `ops/vm-smoke.sh` ainda tratam so a unit unica (`SWAP_SERVICES`). Quando o codigo do Setor 6 existir, entram em PR proprio, junto com o restart das instancias ativas.
