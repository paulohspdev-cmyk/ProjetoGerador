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

Registrar a linha de base para comparar depois. Os comandos abaixo nao alteram nada.

```sh
cat /var/lib/rc-geradores/deployed-commit                 # SHA em producao
git -C /opt/rc-geradores log -1 --format='%H %s'
systemctl show rc-geradores-bridge -p ActiveState,SubState,MainPID,NRestarts,ExecMainStartTimestamp
systemctl show scadacomm6 -p ActiveState,SubState,NRestarts
sudo /opt/rc-geradores/ops/status.sh                      # servicos, portas, bindings
sudo /opt/rc-geradores/ops/vm-smoke.sh                    # deve terminar sem ERRO
ss -Htn state established '( sport >= :15001 and sport <= :15099 )' | wc -l   # modems conectados
ls /proc/$(systemctl show -p MainPID --value rc-geradores-bridge)/fd | wc -l  # FDs da bridge
grep 'open files' /proc/$(systemctl show -p MainPID --value rc-geradores-bridge)/limits
```

- Linha de base de 2026-12-10 (FAB-0086): 24 portas de admissao, 8 portas com modem ativo, 55 FDs e soft limit de 1024 FDs (antes desta unit).
- Guardar a lista de geradores online no painel (contagem e tags).

Pre-condicoes:

- `vm-smoke.sh` sem ERRO;
- espaco em `/var/lib/rc-geradores/backups`;
- nenhuma operacao de comando em andamento;
- janela fora do horario do `apt-daily-upgrade` (06:0x-06:4x UTC; ver `PROPOSTA_UNATTENDED_UPGRADES.md`).

## 2. Instalacao

O deploy e transacional: backup, staging, preflight, troca e verificacao. Qualquer falha dispara rollback automatico.

```sh
sudo /opt/rc-geradores/ops/deploy_release.sh <SHA-ou-ref-autorizado>
```

Acompanhar no log:

- `Backup: /var/lib/rc-geradores/backups/deploy-AAAAMMDD-HHMMSS`: anotar o caminho;
- `BRIDGE PRESERVADA` ou `BRIDGE SERA REINICIADA`, com os arquivos que motivaram. Conferir se bate com o que o release muda;
- `INSTALANDO UNIDADES SYSTEMD VERSIONADAS`: copia `infrastructure/systemd/*.service` e faz `daemon-reload`.
  - O template `rc-geradores-bridge@.service` e copiado mas nao e habilitado;
- `VM smoke: OK` e `RELEASE INSTALADA COM SUCESSO`.

Atencao:

- O deploy executa o `deploy_release_v2.sh` **ja instalado** na VM. Uma mudanca no proprio script so vale a partir do release seguinte.
- Uma unit com `LimitNOFILE` novo so vale depois do restart da bridge. Como o release muda a unit, a regra de deploy reinicia a bridge.

## 3. Verificacao pos-deploy (somente leitura)

Executar logo apos o deploy e de novo apos 15 minutos.

| # | Verificacao | Comando | Aceite |
|---|---|---|---|
| 1 | Release | `cat /var/lib/rc-geradores/deployed-commit` | SHA autorizado |
| 2 | Servico ativo | `systemctl show rc-geradores-bridge -p ActiveState,SubState,NRestarts` | `active/running`; `NRestarts` nao cresce entre as duas leituras |
| 3 | Unit carregada | `systemctl show rc-geradores-bridge -p Restart,LimitNOFILE,StartLimitIntervalUSec,Before` | `always`, `16384`, `0`, contem `scadacomm6.service` |
| 4 | Limite efetivo | `grep 'open files' /proc/<PID>/limits` | `16384 16384` |
| 5 | Listeners | `sudo ops/vm-smoke.sh` | sem ERRO; cada porta reverse e local 250xx escutando |
| 6 | Modems | contagem de `established` nas 150xx (secao 1) | volta a linha de base em ate 10 min |
| 7 | Rapid | `ss -Htn state established '( dport >= :25001 and dport <= :25099 )' \| wc -l` | uma sessao por porta com modem |
| 8 | Status | `stat -c %y /run/rc-geradores/bridge-status.json` | atualizado nos ultimos 60 s |
| 9 | FDs | `ls /proc/<PID>/fd \| wc -l` | proximo da linha de base; menos de 75% do limite |
| 10 | Erros | `journalctl -u rc-geradores-bridge --since '-15 min' -p warning` | sem `Traceback`, `EMFILE`, `Address already in use` |
| 11 | Geradores | painel | mesmos geradores online da linha de base em 5-10 min |
| 12 | Comando | — | **nao testar comando em gerador real** |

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

1. Anotar o SHA anterior: `${BACKUP}/deployed-commit-before` do deploy problematico.
2. Reinstalar o release anterior pelo mesmo caminho transacional:

   ```sh
   sudo /opt/rc-geradores/ops/deploy_release.sh <SHA-anterior>
   ```

   Isso restaura tambem a unit anterior, porque as units vem do release.
3. Repetir a secao 3.
4. Registrar no relatorio: horario, gatilho, SHA de/para, resultado.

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

## 5. Nao fazer

- `systemctl restart scadacomm6` para "ajudar" a reconexao: ele reconecta sozinho em 2 s.
- Editar o SQLite, o BaseDAT ou o XML do Rapid a mao.
- `kill -9` na bridge: use `systemctl restart`. O `TimeoutStopSec=30` ja limita a parada.
- Repetir restart da bridge em sequencia: cada um derruba todos os modems.
- Testar comando em gerador para "provar" o deploy.
