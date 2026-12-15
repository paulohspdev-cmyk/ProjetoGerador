# RC Geradores

O RC Geradores reúne telemetria, alarmes e estado de comunicação dos grupos geradores em um painel web. O Rapid SCADA faz a coleta industrial. A API entrega os dados ao painel e controla as permissões de acesso.

[Documentação](docs/README.md) · [Desenvolvimento local](docs/desenvolvimento.md) · [Instalação e operação](docs/operacao.md) · [Estado do projeto](docs/governance/PROJECT_STATE.md)

## Onde encontrar cada parte

| Área | Responsabilidade |
| --- | --- |
| [Painel](frontend/) | Cards, listas e telas de gestão |
| [API](backend/) | Autenticação, permissões e processamento de dados |
| [Controladoras](controllers/) | Catálogo, perfis homologados e modelos em estudo |
| [Rapid SCADA](rapid/) | Leitura, modelos e provisionamento de canais |
| [Infraestrutura](infrastructure/) | Serviços Linux e proxy |
| [Operação](ops/) | Instalação, publicação e diagnóstico da VM |
| [Scripts](scripts/) | Automação e validação do projeto |
| [Testes](tests/) | Cenários de regressão e testes de interface |

## Como contribuir

Comece pela versão atual da `main`, a única branch permanente. Use uma branch temporária por tarefa e abra um pull request com as mudanças e os resultados dos testes. Após a integração, a [limpeza automática](.github/workflows/cleanup-merged.yml) trata a branch de origem do próprio repositório.

Consulte as [regras de contribuição para agentes](AGENTS.md) e o [contrato de produção](docs/governance/PRODUCTION_CONTRACT.md). Para recuperar versões anteriores, veja o [inventário de tags](docs/governance/BRANCH_INVENTORY_2026-12-15.md).
