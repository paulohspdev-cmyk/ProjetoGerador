# Instalação e operação da VM

[Projeto](../README.md) · [Documentação](README.md)

Os caminhos usam a raiz do repositório como referência.

## Serviços da VM

Após a instalação:

```text
rc-geradores-bridge       reverse TCP + socket de controle homologado
rc-geradores-provision    helper root para provisionar/reconciliar/deprovisionar Rapid
rc-geradores-api          FastAPI; loopback por padrão, upstream NPM via drop-in protegido
rc-geradores-worker       alarmes, notificações, scheduler e automação não industrial
rc-geradores-frontend     TanStack/Node; loopback por padrão, upstream NPM via drop-in protegido
nginx                     somente no modo TLS local managed; external_proxy usa NPM + nftables
scadaserver6              Rapid SCADA Server
scadacomm6                Rapid SCADA Communicator
```

## Instalação em VM Ubuntu limpa

Clone o repositório em uma área temporária. Em uma instalação limpa, escolha
explicitamente a borda web. Para o padrão de fábrica com Nginx Proxy Manager,
informe o peer real do NPM e o hostname HTTPS publicado:

```bash
sudo apt-get update
sudo apt-get install -y git
git clone https://github.com/paulohspdev-cmyk/ProjetoGerador.git /tmp/ProjetoGerador
cd /tmp/ProjetoGerador
sudo bash ops/install.sh \
  --web-tls-mode external_proxy \
  --external-proxy-cidrs 10.10.10.131/32 \
  --public-base-url https://HOSTNAME_REAL \
  --rapid-sha256 SHA256_DO_ZIP_RAPID \
  --nodesource-sha256 SHA256_DO_SETUP_22X
```

O instalador confere o SHA-256 de tudo que baixa e executa como root (zip do Rapid,
`setup_22.x` da NodeSource quando o Node 22 falta, `packages-microsoft-prod.deb` quando o
apt não tem o .NET 8, este via `--ms-deb-sha256`). Os hashes não vêm embutidos: confira-os
na origem antes da instalação. Sem o hash de um download necessário, o instalador recusa
(saída 5) antes de alterar a VM.

Se a instalação não usa NPM, selecione deliberadamente o modo local gerenciado
(`--web-tls-mode managed`) em vez de depender de defaults.

O instalador:

1. instala dependências e garante **Node 22**, **.NET SDK 8** e **.NET Runtime 8**;
2. instala/valida Rapid SCADA 6.4.7;
3. instala o projeto em `/opt/rc-geradores`;
4. solicita a senha do primeiro administrador sem gravá-la em texto claro;
5. por padrão cria o primeiro IG200 e provisiona o Rapid usando o **cadastro real do banco**, não valores paralelos hardcoded;
6. compila o leitor oficial do Rapid SCADA;
7. compila o frontend para Linux/Node;
8. instala e inicia bridge, provisionador, API, worker, frontend e Rapid;
9. em `external_proxy`, exige a URL pública e o CIDR real do NPM, prepara 3000/8090 com drop-ins systemd e restringe essas portas via nftables; Nginx local não é usado;
10. valida API, política de rede, serviços, sockets, BaseDAT, bindings e executa o smoke test da VM.

### Instalação atrás do Nginx Proxy Manager

Em `external_proxy`, informe explicitamente o peer do NPM e a URL HTTPS que
o operador realmente acessará. Exemplo da topologia auditada; confirme os
endereços antes de usar:

```bash
sudo bash ops/install.sh \
  --web-tls-mode external_proxy \
  --external-proxy-cidrs 10.10.10.131/32 \
  --public-base-url https://HOSTNAME_REAL
```

O instalador não cria TLS local nesse modo. Ele expõe 3000/8090 somente após
aplicar uma tabela nftables que aceita loopback e o(s) CIDR(s) do NPM. O
procedimento de migração de uma VM já existente está em
`infrastructure/docs/NPM_EXTERNAL_PROXY.md`.

### Instalar sem gerador inicial

Em uma VM nova com NPM, mantenha também os parâmetros de borda:

```bash
sudo bash ops/install.sh \
  --skip-initial-generator \
  --web-tls-mode external_proxy \
  --external-proxy-cidrs 10.10.10.131/32 \
  --public-base-url https://HOSTNAME_REAL
```

Em uma VM já configurada, o instalador pode reutilizar
`RC_EXTERNAL_PROXY_ALLOWED_CIDRS` e `RC_PUBLIC_BASE_URL` do
`/etc/rc-geradores.env`.

### Configurar o primeiro IG200

```bash
sudo bash ops/install.sh \
  --ig200-tag GEN001 \
  --ig200-name "Gerador 01" \
  --ig200-site "Principal" \
  --ig200-port 16001 \
  --ig200-unit 3 \
  --ig200-device 210
```

Porta, Unit ID e Rapid Device são identidades de comunicação/provisionamento. O provisionador impede identidade Modbus duplicada na mesma sessão reverse TCP e o controle usa o binding real, não um número de Device hardcoded.

Se a tag já existir, o instalador **preserva a identidade industrial existente** em vez de sobrescrever silenciosamente porta, Unit ID ou Rapid Device. O provisionador também recusa reutilizar um runtime binding que tenha divergido do cadastro.

### Bootstrap automatizado de administrador

```bash
sudo install -m 600 /dev/null /root/rc-admin-password
sudo sh -c 'printf "%s\n" "SENHA_FORTE_AQUI" > /root/rc-admin-password'
sudo bash ops/install.sh --admin-password-file /root/rc-admin-password
sudo rm -f /root/rc-admin-password
```

O arquivo deve ser regular, pertencente ao root e `chmod 600` quando o bootstrap é executado como root.

## Controle remoto

Por segurança, START/STOP ficam desabilitados na primeira instalação. Depois de confirmar telemetria, identidade e comunicação do equipamento de campo, a configuração pode ser reaplicada explicitamente com:

```bash
cd /opt/rc-geradores
sudo bash ops/install.sh --enable-control
```

Esse comando vale só numa **VM limpa**, com `/opt/rc-geradores` ausente ou vazio. O `install.sh`
recusa com código 4, sem alterar nada, nestes casos:
- VM já instalada: marcador `/var/lib/rc-geradores/deployed-commit` ou checkout git;
- destino com qualquer conteúdo.

O instalador nunca apaga o destino. Para habilitar o controle depois da instalação:

1. Defina `RC_ENABLE_IG200_CONTROL=1` em `/etc/rc-geradores.env`.
2. Aplique com `sudo bash /opt/rc-geradores/ops/deploy_release.sh <SHA-implantado>`. O deploy é
   transacional, com backup e rollback, e os serviços leem o env pelo `EnvironmentFile`.

O procedimento operacional está em `docs/technical/BRIDGE_RUNBOOK.md`. Se algum serviço não parar,
o deploy e o rollback abortam sem alterar runtime, código ou banco, religam só os serviços que
estavam ativos antes do deploy e saem com erro. Um rollback incompleto sai com código 70 e lista o que falhou.

Isso habilita o executor privilegiado atualmente homologado para o **InteliGen 200**. A autorização não é inferida pela tela nem pelo modelo: cada ação exige simultaneamente `capabilities.<ação>=true`, contrato `commands.<ação>` no Controller Pack v4, pack `field_validated`, binding coerente, equipamento alcançável, RBAC e confirmação explícita. A infraestrutura reconhece START, STOP, AUTO, MANUAL, TEST, MCB OPEN/CLOSE, GCB OPEN/CLOSE e paralelismo, mas qualquer ação sem contrato físico homologado permanece fail-closed.

## Provisionamento e ciclo de vida

O provisionador é idempotente e possui reconcile:

- preserva números de canais existentes;
- adiciona canais novos do pack sem renumerar históricos;
- reconcilia Device/Unit/XML/template quando a identidade cadastrada é comprovada;
- faz backup e rollback antes de alterar Rapid SCADA;
- mantém `CmdEnabled=false` no Communicator.

A retirada de um gerador provisionado deve usar o fluxo de **retirada segura** do painel. Esse fluxo:

1. exige confirmação explícita;
2. faz backup;
3. desativa os canais sem apagar/renumerar o histórico;
4. remove Device e Line quando ela fica vazia;
5. arquiva o binding retirado;
6. só depois remove o cadastro do produto.

## Validação da VM

```bash
sudo /opt/rc-geradores/ops/vm-smoke.sh
```

Quando a VM deve obrigatoriamente ter pelo menos um gerador provisionado:

```bash
sudo /opt/rc-geradores/ops/vm-smoke.sh --require-generator
```

Quando os geradores/controladoras estiverem energizados e a validação também precisar exigir comunicação Rapid saudável:

```bash
sudo /opt/rc-geradores/ops/vm-smoke.sh --require-generator --require-healthy-devices
```

Sem `--require-healthy-devices`, o estado atual das controladoras é reportado como informação e não reprova a infraestrutura. Isso permite auditar a VM em janelas nas quais modem, gateway ou gerador estejam propositalmente desligados.

O smoke verifica, entre outros pontos:

- Node 22+;
- .NET SDK 8 e Runtime 8;
- serviços RC e Rapid SCADA;
- API e frontend locais;
- Nginx/TLS local somente quando `RC_WEB_TLS_MODE` não for `external_proxy`;
- sockets privilegiados;
- integridade BaseDAT;
- leitor oficial do Rapid;
- correspondência entre runtime bindings e cadastro do banco;
- listeners reverse TCP e porta local usada pelo Rapid quando aplicável.

Diagnóstico detalhado:

```bash
sudo /opt/rc-geradores/ops/status.sh
```

Para instalações com Nginx Proxy Manager, siga o cutover em
`infrastructure/docs/NPM_EXTERNAL_PROXY.md` antes de remover/desabilitar qualquer proxy local.

## Runtime e dados persistentes

```text
/etc/rc-geradores.env                              configuração da VM
/var/lib/rc-geradores/rc-geradores.db             banco do produto
/var/lib/rc-geradores/rapid-bindings.json         bindings Rapid ativos
/var/lib/rc-geradores/rapid-retired-bindings.json bindings retirados
/var/lib/rc-geradores/backups/                    backups
/var/lib/rc-geradores/reports/                    relatórios
/var/lib/rc-geradores/rapid-provision/            checkpoints do provisionador
/run/rc-geradores/control.sock                    controle IG200 local
/run/rc-geradores/provision.sock                  ciclo de vida Rapid local
/opt/scada                                         Rapid SCADA
```

`rapid/bindings.json` no repositório é apenas referência canônica. Uma VM limpa não é considerada provisionada por causa desse arquivo; o runtime só é adotado quando a configuração correspondente existe de fato no Rapid SCADA.

O banco SQLite guarda cadastro, alarmes/estado e dados do produto; **não substitui o historiador Rapid SCADA para séries analógicas**.

## Segurança

- login por sessão HTTP-only, RBAC e auditoria;
- rate limiting de login e TOTP/2FA; em `RC_ENVIRONMENT=production` Administrador e Operador precisam de 2FA para ações privilegiadas;
- API externa por token, escopos por ação, allowlist de geradores e CIDRs de origem;
- provisionador Rapid isolado em socket Unix local;
- bridge industrial de leitura bloqueia funções Modbus de escrita no caminho normal;
- automação aceita somente ações não industriais (`notify` e `work_order`);
- escalonamento de alarmes somente enfileira notificações;
- todo comando industrial passa por confirmação explícita, Controller Pack v4 homologado, contrato da ação, binding real, socket privilegiado e retorno do controlador;
- capacidades não homologadas (incluindo modos, MCB/GCB e paralelismo) ficam visíveis como indisponíveis e não podem ser promovidas por variável LAB;
- bindings divergentes não são reutilizados silenciosamente;
- retirada de equipamento preserva canais/histórico antes de excluir cadastro;
- SMTP, WhatsApp e acesso público devem receber credenciais/configuração reais antes do uso;
- quando HTTPS estiver no Nginx Proxy Manager, use `RC_WEB_TLS_MODE=external_proxy`, configure `RC_TRUSTED_PROXY_CIDRS` com o IP/CIDR real do NPM e não mantenha uma segunda terminação TLS local; veja `infrastructure/docs/NPM_EXTERNAL_PROXY.md`. Mantenha `RC_AUTH_COOKIE_SECURE=1` no acesso público HTTPS.
