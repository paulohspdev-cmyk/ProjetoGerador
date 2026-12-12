# Contrato de metricas da bridge v1

- RCG-07, FAB-0091 (observabilidade). Proposta do E02; implementacao no codigo pelo E01.
- Verificador: `ops/bridge_metrics_check.py`, chamado pelo `ops/vm-smoke.sh`. Teste: `backend/tests/bridge_metrics_contract.py`.
- Achados atendidos: FAB-0086 P1/P3/P4, insumos de H06-H09 e H12 (FAB-0092).

## 1. Transporte

- As metricas entram no **arquivo de status ja existente**: `RC_BRIDGE_STATUS_FILE`, padrao `/run/rc-geradores/bridge-status.json`.
  - Com varias instancias: `/run/rc-geradores/bridge-<instancia>-status.json`.
- Sem porta nova, sem HTTP e sem dependencia nova.
- Escrita atomica, como hoje (arquivo temporario + `os.replace`, modo 0640).
- **Fora do caminho critico** (H08): montar o JSON e escrever o arquivo nao pode bloquear o event loop por mais que alguns ms.
  - Se a escrita for lenta, ela vai para executor. O custo fica medido em `statusWriteMs`.
- Cadencia: pelo menos a cada 15 s. O verificador falha com `updatedAt` mais velho que 60 s.
- Os campos sao **aditivos**: os consumidores atuais (`api`, `status.sh`, `vm-smoke.sh`) continuam lendo `ports[].connected`, `bytesRx` etc.
- `metricsVersion` muda quando um campo muda de significado. Campo novo nao muda a versao.

Convencoes:

- **Tipos estritos.** `metricsVersion` e o inteiro `1`: `true`, `"1"` e `1.0` sao recusados.
- Booleano nunca vale como numero, e texto nunca vale como numero.
- Todo numero e finito. `NaN`, `Infinity` e `-Infinity` sao recusados: no JSON, que pelo padrao nao os admite, e na checagem numerica (`math.isfinite`).
- Campos anulaveis aceitam o tipo indicado ou `null`:
  - `instance`: texto nao vazio;
  - `lastValidResponseAt` e `lastOkAt`: epoch inteiro;
  - `backoffUntil`: epoch;
  - `waitMsP95` e percentis: numero >= 0.

- Contadores sao inteiros >= 0, monotonicos desde `process.startedAt`, e zeram no restart.
- Percentis (`p50`, `p95`, `max`) sao da janela movel dos ultimos 60 s, em ms. Sem amostra: `null`.
- Horarios em epoch, em segundos (inteiro).

**Proibido no status:** credenciais, AccessCode, tokens, PDU, frames ou payloads.

- O verificador recusa chaves contendo `password`, `senha`, `secret`, `token`, `credential` ou `accesscode` (substring), e chaves com um **segmento** de nome igual a `payload(s)`, `frame`, `raw`, `pdu(s)`, `hex`, `rawhex`, `rawframe`, `rawpdu`, `payloadhex` ou `framehex` (segmentos por camelCase, `_`, `-` ou `.`). Contadores como `rtuDiscardedFrames`/`rtuStaleFrames` sao permitidos; `rawFrame`, `lastFrame`, `lastPayloadHex` nao. Isso atende H10: "0 credenciais ou payloads sensiveis". (FAB-0095: a regra por substring reprovou contadores reais e causou rollback.)
- IP e porta do modem continuam, como hoje.

## 2. Topo do arquivo

| Campo | Tipo | Significado |
|---|---|---|
| `metricsVersion` | int | `1` |
| `instance` | str/null | `RC_BRIDGE_INSTANCE` (Setor 6). `null` na unit unica. |
| `updatedAt` | int | Ja existe. Frescor do status: falha se o atraso passar de 60 s. |

## 3. `process`: saude do processo (H08, H09, H12)

| Campo | Tipo | Significado / como medir |
|---|---|---|
| `startedAt` | int | Inicio do processo |
| `fds` | int | `len(os.listdir('/proc/self/fd'))` |
| `fdLimit` | int | Soft de `resource.getrlimit(RLIMIT_NOFILE)` |
| `tasks` | int | `len(asyncio.all_tasks())` |
| `rssBytes` | int | `VmRSS` de `/proc/self/status` |
| `loopLagMs` | pct | Sonda no proprio loop a cada 50 ms: atraso entre o horario agendado e o real (H08) |
| `statusWriteMs` | pct | Duracao de montar e gravar o status |
| `reloads` | int | Ciclos de reconciliacao de configuracao concluidos |
| `reloadErrors` | int | Ciclos com erro. A configuracao anterior continua (H09). |

Limites no smoke:

- `fds` acima de 75% de `fdLimit` e **ERRO** (H12).
- `loopLagMs` com p95 >= 20 ms ou max >= 150 ms e **ALERTA** (H08). Nao falha o deploy: o aceite de H08 e medido no simulador.

## 4. `ports[].metrics`: por porta reverse (modem)

| Campo | Significado |
|---|---|
| `sessions.accepted` | Sessoes de modem aceitas |
| `sessions.rejected.allowlist` / `.rateLimit` / `.activeProtected` / `.identity` / `.other` | Recusas por motivo (H04, H07) |
| `sessions.replaced` | Substituicoes autorizadas da sessao ativa |
| `sessions.staleTakeover.probed` / `.replacedDead` / `.keptAlive` / `.inconclusive` / `.candidateGone` / `.heldReplaced` / `.heldRejected` | FAB-0114: conexao nova de outro IP com sessao antiga ABERTA (qualquer idade do ultimo RX; o atalho de 30 s da main foi removido na rev 85) fica EM ESPERA (sem frame, sem recusa) enquanto a bridge envia na antiga uma SONDA DE LEITURA: uma leitura FC03/FC04 que o Rapid fez na porta (de preferencia a ultima respondida; mesmo Unit/registradores; nunca escrita), ignorando o backoff da Unit e fora das metricas do Rapid. Resposta, qualquer byte de volta ou correlacao/barreira RTU que mantem a sessao = viva, a nova e fechada; qualquer byte que chegue na sessao antiga desde a chegada da candidata (inclusive frame parcial no buffer, de qualquer Unit) tambem = viva; correlacao/barreira que limpa a sessao, 2 leituras consecutivas sem nenhum byte na sessao inteira (da sonda ou do proprio Rapid, em 2x o prazo da requisicao) ou erro REAL de socket (SocketSessionLost, RST, EOF, OSError de transporte) = morta, antiga fechada e nova promovida (so se a candidata ainda estiver aberta; senao `candidateGone` e a antiga fica intocada). Limite aceito (decisao M01, Q01 rev 83): nao ha autenticacao fisica do peer; mitigacao = allowlist por porta + sonda. Sem leitura conhecida (bridge recem-iniciada) ou Unit RTU bloqueada: a espera continua ate a 1a leitura do Rapid / a liberacao, dentro de `RC_BRIDGE_TAKEOVER_WINDOW` (padrao 120 s); so ao fim da janela sem prova a nova e fechada (`inconclusive`). Uma em espera por porta: outra do mesmo IP substitui (`heldReplaced`), de outro IP e recusada (`heldRejected`); `candidateGone` = a nova desistiu |
| `sessions.closedFin` / `.closedRst` / `.closedIdle` | Encerramentos por FIN, RST/erro e ociosidade/half-open (H09; FAB-0086 P3) |
| `requests.total` | Pedidos do Rapid recebidos na porta |
| `requests.ok` | Respostas validas entregues ao Rapid |
| `requests.exception` | Respostas de excecao Modbus (ex.: 0x0B) |
| `requests.timeout` | Sem resposta do modem no prazo |
| `requests.expired` | Descartados por prazo antes do envio (H06) |
| `requests.rejectedQueueFull` | Recusados com a fila cheia (H06) |
| `requests.framingError` | Resposta truncada, com CRC/MBAP/TID/Unit/FC divergente ou descartada (H01, H02) |
| `queue.depth` / `.max` / `.limit` | Pedidos esperando agora, maximo desde o start e limite configurado. `limit` finito e <= 8 (H06). |
| `queue.waitMsP95` | Espera na fila, p95 |
| `latencyMs` | Do envio ao modem ate o ultimo byte da resposta (pct) |
| `lastValidResponseAt` | Ultima resposta valida (epoch) ou `null` |
| `rapidClients` | Sessoes Rapid conectadas na 250xx |

- A soma dos resultados (`ok` + `exception` + `timeout` + `expired` + `rejectedQueueFull` + `framingError`) nunca passa de `total`. A diferenca sao os pedidos em andamento.
- Com isso, o log repetitivo "conexao perdida" a cada 30 s (FAB-0086 P4) pode virar contador mais uma linha agregada por porta e motivo a cada 60 s (H10).

## 5. `ports[].units[]`: por controladora (Unit Modbus)

| Campo | Significado |
|---|---|
| `unit` | Unit Modbus. Liga a `ports[].generators[].unit` e dai ao gerador e ao pack. |
| `requests` / `ok` / `exception` / `timeout` / `crcError` | Iguais aos da porta, por Unit |
| `lastOkAt` | Ultima leitura valida da Unit |
| `consecutiveFailures` | Falhas seguidas. Zera na primeira resposta valida. |
| `backoffUntil` | Fim do backoff da Unit (epoch) ou `null` (`RC_RAPID_UNIT_BACKOFF_*`) |

- Todo gerador listado em `ports[].generators` precisa ter a sua Unit em `units`. Isso atende H10: "100% das portas de teste mapeaveis".

## 6. `admissionPorts[].metrics` (opcional na v1)

- `accepted`, `rejected` e `identified`.
- O verificador ainda nao exige.

## 7. O que o `vm-smoke.sh` faz

1. Le o status da unit unica e de cada instancia (`/run/rc-geradores/bridge-*-status.json`).
2. Status ausente: **ERRO**.
3. Bridge anterior ao contrato (sem `metricsVersion`): **INFO**.
   - E compatibilidade operacional, e **nao** evidencia do contrato v1.
   - Na homologacao, rodar com `--require-bridge-metrics`: o verificador recebe `--require-v1` e o status legado vira ERRO.
   - Nesse modo, a **ausencia do verificador** no release tambem e ERRO. Sem o modo estrito, e so INFO.
4. Contrato v1, violacao e **ERRO**. O verificador confere:
   - forma de cada objeto e lista (item `null` ou de outro tipo e ERRO, sem traceback);
   - `ports` presente e nao vazio;
   - `remotePort` valido;
   - `fdLimit > 0`;
   - `updatedAt` com ate 60 s de atraso e ate 5 s no futuro;
   - `startedAt` valido;
   - campos e tipos, FDs ate 75%, fila finita (<= 8), coerencia dos contadores e cobertura por Unit;
   - chaves proibidas e porta publicada por duas instancias.
5. Atraso do loop e reloads com erro: **ALERTA**.
6. Codigos de saida:
   - so 0 (ok) e 3 (legado) passam;
   - o codigo 1 falha **sempre**, mesmo sem linha ERRO;
   - qualquer excecao interna vira `ERRO verificador de metricas falhou` com codigo 1.

## 8. Nomes para exportacao futura (Prometheus, opcional)

Sem dependencia nesta fase. Se um dia houver exportador textfile:

| Nome | Origem |
|---|---|
| `rc_bridge_requests_total{port,result}` | `ports[].metrics.requests.*` |
| `rc_bridge_unit_requests_total{port,unit,result}` | `ports[].units[]` |
| `rc_bridge_sessions_total{port,event}` | `ports[].metrics.sessions` |
| `rc_bridge_queue_depth{port}` | `queue.depth` |
| `rc_bridge_latency_ms{port,quantile}` | `latencyMs` |
| `rc_bridge_loop_lag_ms{quantile}` | `process.loopLagMs` |
| `rc_bridge_open_fds` / `rc_bridge_fd_limit` | `process.fds` / `process.fdLimit` |
