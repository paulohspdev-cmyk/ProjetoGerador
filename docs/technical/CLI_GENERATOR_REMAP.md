# CLI `generator remap` (FAB-0110)

Remapeia a porta TCP reversa e o Unit de um gerador **sem sessão web**, como root, na VM.
Não tem caminho próprio: com `--confirm`, enfileira a mesma operação `reconfigure` que a API
(`POST /api/generators/{id}/reconfigure`) enfileira. O lifecycle worker a executa com as mesmas
validações, a mesma auditoria e a mesma reprovisão incremental do Rapid (retirada e
provisionamento pelo serviço privilegiado, com rollback se falhar).

**Nenhum comando é enviado a geradores.** O módulo não importa a bridge nem o controle.

## Uso

```bash
cd /opt/rc-geradores/backend
# 1) plano e validações (padrão: --dry-run; nada é gravado)
sudo .venv/bin/python -m app.cli generator remap --id G-114 --port 15032 --unit 11
# 2) aplicar (exige --reason e lifecycle worker vivo)
sudo .venv/bin/python -m app.cli generator remap --id G-114 --port 15032 --unit 11 \
  --confirm --reason "teste G-114 na 15032/Unit 11 por 10 min"
# a saída traz "auditId": N
# 3) voltar ao cadastro anterior
sudo .venv/bin/python -m app.cli generator remap --revert N --reason "fim do teste" --confirm
# operação ainda em andamento no prazo (saída 75):
sudo .venv/bin/python -m app.cli operation show <operationId>
```

## Comportamento

- **Ambiente:** carrega `/etc/rc-geradores.env` com um parser sem shell. Depois troca para o dono
  do banco (o usuário do serviço) antes de abrir o SQLite.
- **Escopo:** só TCP reverso. Transporte, host e habilitação ficam como estão.
- **Auditoria:** `cli_remap` grava de/para, motivo e operação. Depois vêm `reconfigure_queued`,
  `reconfigure` (pela API), `cli_remap_result`. O ator é `cli:<SUDO_USER>`.
- **`--revert N`:** só executa se o cadastro ainda estiver no estado deixado pela auditoria N.
  Caso contrário, recusa e não faz nada.
- **Saídas:**

  | Código | Significado |
  |---|---|
  | 0 | ok |
  | 2 | uso |
  | 64 | validação |
  | 65 | reversão recusada |
  | 69 | lifecycle worker sem heartbeat |
  | 70 | operação falhou (cadastro restaurado pela API) |
  | 75 | ainda em andamento |
  | 77 | não é root |

- **Bridge:** a bridge abre o listener da porta nova na próxima reconciliação, com as mesmas
  regras de allowlist. O modem precisa ser apontado para a porta nova à parte. Isso não é feito
  por este comando.
