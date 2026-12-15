# Ambiente local e integração contínua

[Projeto](../README.md) · [Documentação](README.md)

Os caminhos usam a raiz do repositório como referência.

## Desenvolvimento

Frontend:

```bash
npm ci
npx tsc --noEmit
npm run build
```

Backend:

```bash
cd backend
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export RC_DATA_DIR="$PWD/.data"
uvicorn app.main:app --host 127.0.0.1 --port 8090 --reload
```

A documentação OpenAPI é desabilitada por padrão em produção. Para desenvolvimento, configure `RC_API_DOCS=1` e acesse `/api/docs`.

## CI

O workflow valida, entre outros pontos:

- TypeScript;
- build cliente + SSR/Node;
- smoke test do servidor frontend;
- backend, autenticação e RBAC;
- domínio v3, catálogo e operações industriais;
- alarmes, manutenção e escalonamento;
- ciclo de vida/reconcile/deprovision;
- sintaxe e contrato dos instaladores;
- ausência de `node_modules`, bytecode Python e artefatos de runtime no Git;
- ausência de séries/dados industriais demonstrativos conhecidos;
- Controller Packs v4, contratos de comando e fail-closed por capability;
- bridge apenas para reverse TCP;
- compartilhamento reverse TCP com Unit IDs distintos;
- binding runtime materializado antes de ser reutilizado;
- `CmdEnabled=false` no provisionamento Rapid.

O CI não substitui o teste em uma VM Linux real com Rapid SCADA e equipamento de campo. Antes de considerar uma implantação homologada, a `main` deve estar verde e a VM deve passar `ops/vm-smoke.sh`.
