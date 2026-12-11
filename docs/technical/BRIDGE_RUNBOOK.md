# Runbook da bridge: instalacao, verificacao pos-deploy e rollback

- RCG-07, FAB-0091. Servico: `rc-geradores-bridge` (Python asyncio). Unit: `infrastructure/systemd/rc-geradores-bridge.service` (decisoes em `docs/technical/BRIDGE_SERVICE.md`).
- Escopo: a VM de producao (`/opt/rc-geradores`).
- **Executar so com autorizacao do diretor registrada para o deploy, em janela avisada.**
- Nunca enviar comando a gerador durante o procedimento. Nunca mudar a forma como os modems conectam (portas, NAT, VPN, modems).

## 0. Papeis e invariantes

- A bridge e o **servidor** das portas:
  - 150xx publicas: o modem conecta aqui;
  - 250xx locais (`127.0.0.1`, remota + `RC_RAPID_LOCAL_OFFSET`, padrao 10000): o Rapid `scadacomm6` conecta aqui.
- O Rapid e cliente e reconecta sozinho (`ReconnectAfter=2`).
- Reiniciar a bridge derruba todas as sessoes de modem. Os DTUs voltam em segundos ou minutos.
  - Por isso o deploy preserva a bridge quando o release nao muda o runtime dela (`ops/bridge_restart_deps.py`, quando instalado).
- Segredos (`/etc/rc-geradores.env`, senhas, tokens) nunca vao para relatorio. Registrar so nomes de chave.

## 1. Antes do deploy (somente leitura)

Registrar a linha de base para comparar depois.

- Ferramenta somente leitura: `ops/bridge_readonly_check.py`.
  - SQLite sempre com `mode=ro`; nao importa o app, entao nao migra.
  - So usa `systemctl show`, `ss`, `/proc` e o journal.
  - As portas vem do inventario (`generators` habilitados, `reverse_tcp`), nao de faixas fixas.

```sh
SHA_ATUAL=$(cat /var/lib/rc-geradores/deployed-commit)
sudo /opt/rc-geradores/backend/.venv/bin/python /opt/rc-geradores/ops/bridge_readonly_check.py check \
  --expected-sha "$SHA_ATUAL" --require-rapid | tee baseline-bridge.txt
systemctl show rc-geradores-bridge -p NRestarts,ExecMainStartTimestamp
```

**O `ops/vm-smoke.sh` ESCREVE e NAO e somente leitura.**

- Ele executa `db.init_db()`, que pode criar ou migrar o esquema, e cria e remove uma sessao temporaria.
- Ele ja roda dentro do deploy autorizado. Fora do deploy, so com autorizacao especifica para essa etapa.

Linha de base e pre-condicoes:

- Linha de base de 2026-12-10 (FAB-0086): 24 portas de admissao, 8 portas com modem ativo, 55 FDs e soft limit de 1024 FDs (antes desta unit).
- Guardar a lista de geradores online no painel (contagem e tags).
- Pre-condicoes:
  - `check` sem ERRO;
  - espaco em `/var/lib/rc-geradores/backups` e em `/var/backups/rc-geradores-deploy` (backups de deploy, root 0700);
  - nenhuma operacao de comando em andamento;
  - janela fora do horario do `apt-daily-upgrade` (06:0x-06:4x UTC; ver `PROPOSTA_UNATTENDED_UPGRADES.md`).

## 2. Instalacao

O deploy e transacional: backup, staging, preflight, troca e verificacao. Qualquer falha dispara rollback automatico.

```sh
sudo /opt/rc-geradores/ops/deploy_release.sh <SHA-ou-ref-autorizado>
```

Acompanhar no log:

- `Backup: /var/backups/rc-geradores-deploy/deploy-AAAAMMDD-HHMMSS`: anotar o caminho (antes do FAB-0109 ficava em `/var/lib/rc-geradores/backups`);
- `BRIDGE PRESERVADA` ou `BRIDGE SERA REINICIADA`, com os arquivos que motivaram. Conferir se bate com o que o release muda;
- `INSTALANDO UNIDADES SYSTEMD VERSIONADAS`: copia `infrastructure/systemd/*.service` e faz `daemon-reload`.
  - O template `rc-geradores-bridge@.service` e copiado mas nao e habilitado;
- `VM smoke: OK` e `RELEASE INSTALADA COM SUCESSO`.

Atencao:

- O deploy executa o `deploy_release_v2.sh` **ja instalado** na VM. Uma mudanca no proprio script so vale a partir do release seguinte.
- Uma unit com `LimitNOFILE` novo so vale depois do restart da bridge. Como o release muda a unit, a regra de deploy reinicia a bridge.

## 2A. Diario de pendencias de comando: so na 1a instalacao

O diario (`/var/lib/rc-geradores/command-state.json`, codigo do E01) guarda os comandos sem resultado conhecido.

- **Sem diario, a bridge bloqueia TODOS os comandos.**
- Ela nunca cria o diario sozinha: uma perda e indistinguivel de uma instalacao nova.
- A criacao e um ato explicito, feito **somente na 1a instalacao, e nunca em upgrade**. Em upgrade o diario ja existe e e preservado.

1. Classificar, somente leitura:

   ```sh
   sudo /opt/rc-geradores/backend/.venv/bin/python /opt/rc-geradores/ops/bridge_readonly_check.py journal
   ```

   | Resultado | Significado | Acao |
   |---|---|---|
   | `DIARIO OK` | Diario presente e TODAS as entradas no schema/enum estrito da bridge (mesma regra do codigo do E01) | Nada a fazer. **Nao** rodar `init`. |
   | `DIARIO PRIMEIRA_INSTALACAO` | Sem diario, sem sentinela, sem registro de init e sem nenhum evento de comando no banco | Passo 2 |
   | `DIARIO PERDA_SUSPEITA` ou `DIARIO ILEGIVEL` | Ha historico de comando ou marcador, mas o diario sumiu; ou o diario nao e JSON objeto; ou alguma entrada esta fora do schema/enum (a bridge bloqueia todos os comandos) | **Nao** e 1a instalacao. Ir para a secao 5. |

2. So com `PRIMEIRA_INSTALACAO`, numa 1a instalacao autorizada: criar o diario vazio como usuario do servico, com o env de producao, sem expor segredos na linha de comando.

   ```sh
   sudo systemd-run --quiet --wait --pipe --collect --uid=rcgeradores --gid=rcgeradores \
     -p EnvironmentFile=/etc/rc-geradores.env -p WorkingDirectory=/opt/rc-geradores/backend \
     /opt/rc-geradores/backend/.venv/bin/python -m app.bridge command-state init --confirm
   ```

   - Saida 0: `diario de pendencias inicializado em ...`.
   - Saida 2: `RECUSADO: ...` (diario ja existe, ou houve atividade de comando recente). **Nao insistir**: ir para a secao 5.
   - O comando grava, nesta ordem: o registro no `audit_log` (`command_state_journal_initialized`), a sentinela `command-state.json.initialized` e o diario `{}`.
3. Rodar o `journal` de novo, que deve dar `DIARIO OK`. **Nao testar comando em gerador real.**

**1a instalacao:** depois do deploy, executar a secao 2A (diario de pendencias). Em upgrade, so conferir o `journal`, que deve dar `DIARIO OK`.

## 3. Verificacao pos-deploy (somente leitura)

Executar logo apos o deploy e de novo apos 15 minutos:

```sh
sudo /opt/rc-geradores/backend/.venv/bin/python /opt/rc-geradores/ops/bridge_readonly_check.py check \
  --expected-sha <SHA-instalado> --require-rapid
```

O `check` compara com o **release esperado**. Apos um rollback, passe o SHA anterior; os valores da unit vem do arquivo desse release.

| # | Verificacao do `check` | Aceite |
|---|---|---|
| 1 | `deployed-commit` | Comeca com o SHA esperado |
| 2 | `systemctl show` | `active/running` |
| 3 | `Restart`, `LimitNOFILE`, `Type`, `NotifyAccess` e `Before=scadacomm6` carregados | Iguais aos da unit do release instalado (`Type=notify`: a partida so conclui com READY) |
| 4 | `/proc/<PID>/limits` | Soft NOFILE efetivo igual ao da unit |
| 5 | `/proc/<PID>/fd` | No maximo 75% do soft limit |
| 6 | Portas reverse do inventario (SQLite `mode=ro`) | 150xx e 250xx (+`RC_RAPID_LOCAL_OFFSET`) em `ss -Hlnt` |
| 7 | Sessoes Rapid (`--require-rapid`) | Uma sessao 250xx por porta com modem conectado |
| 8 | Arquivo de status | Atualizado em ate 60 s. E um teto operacional; o aceite H08 (loop p95 < 20 ms, max < 150 ms) e medido no simulador, nao aqui. |
| 9 | Journal dos ultimos 15 min | Sem `Traceback`, `EMFILE` ou `Address already in use` |

Manual:

- `NRestarts` nao cresce entre as duas execucoes.
- Os modems conectados (`INFO`) voltam a linha de base em ate 10 min.
- O painel mostra os mesmos geradores online em 5-10 min.
- **Nao testar comando em gerador real.**

Se o release trouxer `Type=notify`/`WatchdogSec` (item d, quando ativado):

- `systemctl show rc-geradores-bridge -p Type,WatchdogUSec,NotifyAccess`
- `journalctl -u rc-geradores-bridge | grep -i watchdog`: nao pode aparecer nenhum "watchdog timeout".

## 4. Rollback

### 4.1 Automatico (falha durante o deploy)

- O proprio deploy restaura codigo, venv, leitor Rapid, units (`${BACKUP}/systemd`), banco (snapshot) e o marcador `deployed-commit`, e reinicia os servicos.
- Conferir com a secao 3, itens 1-11, contra o SHA anterior.

### 4.2 Manual, depois de um deploy concluido (regressao observada)

Gatilhos:

- modems que nao voltam em 10 min;
- `NRestarts` crescendo;
- `EMFILE`;
- status parado ha mais de 60 s;
- leituras erradas no painel.

Reinstalar o codigo anterior **nao** devolve o banco anterior. O esquema precisa ser conferido **antes** de qualquer partida do codigo anterior.

1. Identificar o backup do deploy problematico, `B=/var/lib/rc-geradores/backups/deploy-AAAAMMDD-HHMMSS`, e o SHA anterior, `$B/deployed-commit-before`.
2. Conferir o snapshot e comparar o esquema completo (somente leitura):

   ```sh
   sudo /opt/rc-geradores/backend/.venv/bin/python /opt/rc-geradores/ops/bridge_readonly_check.py schema \
     --snapshot "$B/product-db-before.sqlite3"
   ```

   O `schema` confere a integridade do snapshot (`SNAPSHOT INTEGRO`). Depois compara, objeto a objeto:
   - colunas: tipo, NOT NULL, DEFAULT, PK e oculta;
   - SQL de tabelas, indices, views e triggers;
   - `user_version`.

   **Qualquer diferenca nao reconhecida e INCOMPATIVEL.**

   **Decisao M01, apos a revisao 08 do Q01:** o esquema so e `IGUAL` quando:
   - o SQL bruto de cada objeto do `sqlite_master` e identico byte a byte;
   - as colunas (`table_xinfo`) sao as mesmas;
   - o `user_version` e o mesmo;
   - nao ha objeto a mais nem a menos.

   **Qualquer diferenca** e `INCOMPATIVEL`: espaco, comentario, caractere invisivel, coluna, tabela ou indice novo. Nao ha normalizacao nem lexico. O pior caso e uma restauracao desnecessaria, nunca um falso `IGUAL`.

   | Resultado | Acao |
   |---|---|
   | `SNAPSHOT CORROMPIDO` | **Parar.** Nao fazer rollback de banco; levar ao M01. |
   | `ESQUEMA IGUAL` | Rollback so de codigo: passo 3. |
   | `ESQUEMA INCOMPATIVEL` | Rollback coordenado: passo 4. O codigo anterior **nunca** sobe sobre o esquema novo. |

3. **Esquema igual: so codigo.**

   ```sh
   sudo /opt/rc-geradores/ops/deploy_release.sh <SHA-anterior>
   ```

   Depois, seguir para o passo 5.

4. **Esquema mudou: rollback coordenado.** ESCREVE e exige autorizacao do diretor para a restauracao. Ordem obrigatoria: parar, preservar os dados recentes, restaurar o banco e so entao instalar e subir o codigo anterior.
   1. Parar os servicos RC que leem ou escrevem o banco:

      ```sh
      systemctl stop rc-geradores-worker rc-geradores-api rc-geradores-frontend \
        rc-geradores-bridge rc-geradores-provision
      ```

      Conferir que nenhum ficou ativo (`systemctl is-active ...`). O Rapid pode continuar: ele nao usa este banco e reconecta sozinho as 250xx depois.
   2. Preservar os dados gravados desde o deploy:
      - copiar com a API de backup do SQLite para `$B/product-db-after-rollback.sqlite3`;
      - rodar `PRAGMA integrity_check` na copia (deve dar `ok`);
      - registrar o `sha256sum`.

      **Sem copia integra, nao seguir.** A reconciliacao desses dados e uma tarefa separada.
   3. Restaurar `$B/product-db-before.sqlite3` com a mesma rotina do `rollback()` do `ops/deploy_release_v2.sh`:
      - copia temporaria;
      - `quick_check` e `integrity_check`;
      - remover `-wal`/`-shm`;
      - `os.replace`;
      - `chown rcgeradores` e modo `0640`.
   4. Repetir o `schema` do passo 2. Agora deve dar `ESQUEMA IGUAL`. Se nao der, **parar** e levar ao M01, sem subir codigo.
   5. Instalar o codigo anterior, que sobe ja sobre o banco restaurado:

      ```sh
      sudo /opt/rc-geradores/ops/deploy_release.sh <SHA-anterior>
      ```

   6. Se o deploy **preservar** a bridge, ela continua parada desde o passo 4.1, porque o grafo nao mudou. Nesse caso:
      - `systemctl start rc-geradores-bridge`;
      - validar os listeners com `check --expected-sha <SHA-anterior>` (sem `--require-rapid`).
   7. Se o deploy do passo 4.5 **falhar**, o rollback automatico dele volta o codigo novo sobre o banco restaurado, e o `init_db` novo migra outra vez.
      - **Parar** e levar ao M01. Nao repetir tentativas.
      - Os dados recentes estao na copia do passo 4.2.
5. Rodar `check --expected-sha <SHA-anterior> --require-rapid`.
6. Registrar no relatorio:
   - horario e gatilho;
   - SHA de/para;
   - resultado do `schema` antes e depois;
   - se houve restauracao, a copia e o sha256;
   - resultado final.

Nao medido: ensaio deste roteiro em systemd real. Ensaiar em ambiente isolado antes do uso em campo.

### 4.3 Emergencia: so a unit (o codigo esta ok, a unit nova nao)

Exemplo de sintoma: o servico nao sobe por diretiva nao suportada.

```sh
B=/var/lib/rc-geradores/backups/deploy-AAAAMMDD-HHMMSS   # do log do deploy
sudo install -m 0644 "$B/systemd/rc-geradores-bridge.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart rc-geradores-bridge
```

- Depois, a secao 3.
- O proximo deploy reinstala a unit do repositorio. Corrigir no repositorio antes.

### 4.4 Ponto de recuperacao da missao

- RCG-06: `/var/backups/rcg06-deploy2-20261210T153345Z` (conferido intacto em FAB-0086).
- RCG-07: bundle de `c8bd070` em `56-BACKUP-E-RECUPERACAO/RCG07-PONTO-RECUPERACAO` (FAB-0084).

## 5. Incidente: diario de pendencias perdido ou ilegivel

**Sintoma:** todos os comandos sao recusados com `diario de pendencias ausente`, `ilegivel`, `corrompido` ou `fora do schema`. Ou o `journal` (secao 2A) da `PERDA_SUSPEITA` ou `ILEGIVEL`.

Isso e falha fechada e intencional: a bridge nao sabe se algum comando ficou sem resultado.

1. **Nao inicializar de imediato.** Nao enviar comandos. A leitura continua normal.
2. **Preservar evidencias** em `/var/lib/rc-geradores/backups/diario-AAAAMMDD-HHMMSS/`:
   - copia do diario (se existir, mesmo ilegivel) e da sentinela;
   - `journalctl -u rc-geradores-bridge --since '-7 days'`;
   - saida do `bridge_readonly_check.py journal`.
3. **Investigar a causa:** restauracao de banco ou disco, remocao manual, disco cheio ou falha de escrita.
   - Se houver backup integro e recente do diario, restaura-lo e a opcao preferida. Restaurar e escrita: exige autorizacao.
4. **Conferir o estado real de cada gerador** com evento de comando no periodo:
   - o `journal` mostra a contagem; listar pelo `audit_log`/`events`, somente leitura;
   - conferir pelo painel ou em campo, por quem tem autorizacao;
   - nenhum comando pendente pode ficar sem estado conhecido.
5. **Autorizacao:** M01, com registro do diretor. Executar so depois dela.
6. Se o diario existir mas estiver ilegivel: move-lo para a pasta de evidencias. O `init` recusa diario existente.
7. Inicializar com justificativa (>= 10 caracteres), que fica no `audit_log`:

   ```sh
   sudo systemd-run --quiet --wait --pipe --collect --uid=rcgeradores --gid=rcgeradores \
     -p EnvironmentFile=/etc/rc-geradores.env -p WorkingDirectory=/opt/rc-geradores/backend \
     /opt/rc-geradores/backend/.venv/bin/python -m app.bridge command-state init --confirm \
     --force-after-loss "INC-AAAAMMDD: diario perdido em <causa>; estado de <geradores> conferido por <quem> em <data>"
   ```

8. Verificar: o `journal` da `DIARIO OK`, e o log da bridge deixa de recusar comandos por diario. **Nao testar comando em gerador real.**
9. Registrar no relatorio: causa, evidencias, geradores conferidos, autorizacao e a justificativa usada.

**Nunca:**
- usar `--force-after-loss` para "destravar" sem os passos 2-5;
- apagar a sentinela ou o registro de init;
- editar o diario a mao sem autorizacao.

## 6. Nao fazer

- `systemctl restart scadacomm6` para "ajudar" a reconexao: ele reconecta sozinho em 2 s.
- Editar o SQLite, o BaseDAT ou o XML do Rapid a mao.
- `kill -9` na bridge: use `systemctl restart`. O `TimeoutStopSec=30` ja limita a parada.
- Repetir restart da bridge em sequencia: cada um derruba todos os modems.
- Testar comando em gerador para "provar" o deploy.
- Rodar `command-state init` em upgrade, ou para destravar comandos sem o procedimento da secao 5.
