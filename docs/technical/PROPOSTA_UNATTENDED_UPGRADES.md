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
- Com o 3.1, a instalacao nao reinicia a producao.
- O systemd reexec do proprio pacote systemd nao reinicia servicos. Os reinicios observados vieram do needrestart.

### 3.3 Janela semanal de reinicio controlado

- Sugestao: domingo 03:00-04:00 local.
- Procedimento, executado pelo E02 com autorizacao vigente:
  1. `needrestart -b -r l` lista os pendentes.
  2. Se houver pendentes: backup curto (env, db e sha).
  3. Reiniciar o Rapid e depois a bridge, na ordem da unit (a bridge e servidor das 250xx).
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
- O `systemd` atualizado faz `daemon-reexec` sem reiniciar servicos. Aceitavel.

## 5. Rollback

```sh
rm /etc/needrestart/conf.d/50-rc-geradores.conf
rm -r /etc/systemd/system/apt-daily-upgrade.timer.d/
systemctl daemon-reload
```

## 6. Como aplicar (quando autorizado)

1. Versionar os dois arquivos em `infrastructure/` e instala-los pelo `ops/install.sh` (PR de infraestrutura).
2. Instalar na VM numa janela avisada.
3. Verificar a configuracao do needrestart:
   - **Nao rodar `needrestart -r l` como teste em producao com a configuracao antiga:** o `-r l` so lista, mas a configuracao antiga ainda pode reiniciar.
   - Usar `needrestart -b`, que so lista.
4. Verificar o timer: `systemctl list-timers apt-daily-upgrade.timer`.
5. Acompanhar o proximo ciclo das 06:00 UTC no journal. A bridge nao pode ter "Stopping".
