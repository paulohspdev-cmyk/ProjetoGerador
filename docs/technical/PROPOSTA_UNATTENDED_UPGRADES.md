# Proposta: atualizacoes automaticas sem reiniciar a producao fora de janela

- RCG-07, FAB-0091 item (f). Achado E02 P5 (FAB-0086).
- **Proposta escrita, NAO aplicada.** Mexer na VM exige autorizacao do diretor e janela avisada.

## 1. O que acontece hoje (medido na VM, FAB-0086)

- O `apt-daily-upgrade.service` roda o `unattended-upgrade`.
- Depois o hook do `needrestart` reinicia os servicos que usam bibliotecas atualizadas, sem perguntar. Em 7 dias:

| Data (UTC) | Efeito |
|---|---|
| 04/12 06:32 e 06:33 | reiniciou a bridge 2 vezes (systemd reload/reexec) |
| 08/12 06:58 | reiniciou o `scadacomm6` e a bridge; o journald tambem parou |
| 10/12 06:37 | systemd reexec; reiniciou a bridge, e o `scadacomm6` subiu as 06:39 |

- Cada reinicio derruba todas as sessoes reverse TCP. Os modems voltam em segundos ou minutos, conforme o DTU.
- `Unattended-Upgrade::Automatic-Reboot` esta desativado (comentado). Nao ha reboot automatico.

## 2. Objetivo

- Manter as atualizacoes de seguranca automaticas: baixar e instalar.
- Nunca reiniciar a bridge, o Rapid ou a API fora de uma janela combinada.
- O que ficar pendente aparece num alerta, e e aplicado na janela com verificacao.

## 3. Proposta

### 3.1 needrestart: listar, nao reiniciar, os servicos de producao

Arquivo novo `/etc/needrestart/conf.d/50-rc-geradores.conf`:

```perl
# RC Geradores: nunca reiniciar automaticamente os servicos de producao.
# Eles aparecem como pendentes em `needrestart -b` e sao reiniciados na janela.
$nrconf{override_rc}{qr(^rc-geradores-)} = 0;
$nrconf{override_rc}{qr(^scada(server|comm|agent|web)6)} = 0;
$nrconf{override_rc}{qr(^nginx)} = 0;
```

- Os demais servicos do sistema seguem como hoje.
- Alternativa mais conservadora: `$nrconf{restart} = 'l';`, que so lista e nao reinicia nada.

### 3.2 Horario fixo do apt-daily-upgrade

Drop-in `/etc/systemd/system/apt-daily-upgrade.timer.d/50-rc-geradores.conf`:

```ini
[Timer]
OnCalendar=
OnCalendar=*-*-* 06:00:00 UTC
RandomizedDelaySec=0
```

- 06:00 UTC = 03:00 local. Mantem a instalacao diaria num horario previsivel, de baixa operacao.
- O 3.1 governa **so os reinicios feitos pelo needrestart**. Ele nao impede:
  - o `postinst` de um pacote que reinicia o proprio servico (ex.: nginx);
  - um `daemon-reexec` do systemd atualizado.
- Os reinicios de bridge e Rapid de 04, 08 e 10/12 coincidem com o ciclo do `apt-daily-upgrade` e com o needrestart (FAB-0086). A atribuicao a cada mecanismo **nao foi medida** separadamente.
- Antes do aceite (P5), repetir um ciclo de atualizacao em ambiente isolado e autorizado, com a configuracao proposta. Registrar qualquer reinicio de `rc-geradores-*` ou `scada*6` e o mecanismo que o causou.

### 3.3 Janela semanal de reinicio controlado

- Sugestao: domingo 03:00-04:00 local.
- Procedimento, executado pelo E02 com autorizacao vigente:
  1. `needrestart -b -r l` lista os pendentes.
  2. Se houver pendentes: backup curto (env, db e sha).
  3. Reinicio coordenado (a bridge e o servidor das 250xx e a unit a ordena antes do Rapid):
     1. Parar o Rapid (`systemctl stop scadacomm6`).
     2. Parar a bridge (`systemctl stop rc-geradores-bridge`).
     3. Iniciar a bridge (`systemctl start rc-geradores-bridge`).
     4. Validar **so os listeners da bridge**, sem depender do Rapid. O `ops/vm-smoke.sh` NAO serve aqui: ele reprova com o `scadacomm6` parado.
        - Para cada porta reverse do inventario (`listen_port`), a 150xx e a 250xx correspondente (+`RC_RAPID_LOCAL_OFFSET`) aparecem em `ss -Hlnt`.
        - `systemctl is-active rc-geradores-bridge` = `active`, com `NRestarts` igual ao lido antes da janela.
     5. So entao iniciar o Rapid (`systemctl start scadacomm6`).
     6. Smoke completo depois do Rapid ativo: `ops/vm-smoke.sh` e as verificacoes do item 4 abaixo.
     - Nao iniciar o Rapid antes da bridge: ele ficaria reconectando a portas fechadas.
  4. Verificar: 24 listeners, modems reconectados, linhas do Rapid Normal e os geradores que estavam online voltam em 5-10 min.
  5. Registrar.
- Kernel novo: reboot so na janela, com o mesmo roteiro.

### 3.4 Alerta de pendencia

- Expor `needrestart -b` (linhas `NEEDRESTART-SVC:`) e `/var/run/reboot-required` no diagnostico.
- O `backend/app/diagnostics.py` ja lista os servicos. Isso fica para o setor de observabilidade, em PR proprio.
- Enquanto o alerta nao existe: conferir os pendentes na janela semanal.

### 3.5 Pacotes que nao devem atualizar sozinhos

**Nenhum bloqueio proposto.** O .NET (Rapid) e o Python recebem correcoes de seguranca.

O risco esta no reinicio, nao na instalacao, e ele fica coberto pelo 3.1. Um processo em execucao continua com a biblioteca antiga ate a janela.

## 4. Riscos e limites

- **Atraso nas correcoes:** entre a instalacao e a janela (ate 7 dias), os servicos de producao rodam com a biblioteca antiga ainda carregada.
  - Mitigacao: em vulnerabilidade critica, antecipar a janela, com o diretor avisado.
- **Atualizacao com mudanca de ABI:** uma mudanca de ABI em pacote de que o servico depende pode fazer o servico falhar so no proximo reinicio.
  - Por isso a janela tem verificacao e rollback.
- O `systemd` atualizado faz `daemon-reexec`. Isso nao deveria reiniciar servicos, mas fica a confirmar no ensaio isolado do 3.2.
- **Limite do filtro:** o 3.1 nao cobre reinicios por `postinst` de pacote nem por outra etapa da atualizacao. P5 continua **nao medido** ate o ensaio isolado.

## 5. Rollback

Remover **somente** os arquivos que esta proposta cria (lista explicita). O diretorio `apt-daily-upgrade.timer.d/` e outros drop-ins existentes ficam intactos.

```sh
for f in \
  /etc/needrestart/conf.d/50-rc-geradores.conf \
  /etc/systemd/system/apt-daily-upgrade.timer.d/50-rc-geradores.conf; do
  rm -f -- "$f"
done
rmdir --ignore-fail-on-non-empty /etc/systemd/system/apt-daily-upgrade.timer.d 2>/dev/null || true
systemctl daemon-reload
systemctl list-timers apt-daily-upgrade.timer   # volta ao horario do pacote
```

- Antes de instalar: guardar `ls -la` dos dois diretorios no backup da janela, para conferir que o rollback nao removeu nada alheio.
- **Nunca sobrescrever.** Se algum dos dois caminhos ja existir antes da instalacao, ele nao e desta proposta:
  - **parar** a instalacao;
  - guardar o conteudo no backup da janela;
  - levar ao M01.
  
  Com isso, o rollback por lista explicita so remove arquivos que a propria proposta criou.
- O `rmdir` so remove o diretorio se estiver vazio, ou seja, se a proposta o criou e nao havia outro drop-in.

## 6. Como aplicar (quando autorizado)

1. Versionar os dois arquivos em `infrastructure/` e instala-los pelo `ops/install.sh` (PR de infraestrutura).
2. Instalar na VM numa janela avisada.
3. Verificar a configuracao do needrestart:
   - **Nao rodar `needrestart -r l` como teste em producao com a configuracao antiga:** o `-r l` so lista, mas a configuracao antiga ainda pode reiniciar.
   - Usar `needrestart -b`, que so lista.
4. Verificar o timer: `systemctl list-timers apt-daily-upgrade.timer`.
5. Acompanhar o proximo ciclo das 06:00 UTC no journal. A bridge nao pode ter "Stopping".
