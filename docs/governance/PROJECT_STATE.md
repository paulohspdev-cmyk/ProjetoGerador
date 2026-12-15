# Estado oficial do projeto

## IG4 200 — ampliação documental somente leitura (15/12/2026)

Base e9f23559 conferida na VM. Branch `fix/ig4-documented-telemetry`, domínio Controller Pack IG4. O export retido contém PF 1016–1018 e manutenção 1294–1296; seis canais novos em template dedicado do pack, preservados os 31 canais e template antigo. Timer 1 alimenta `maintenance_hours`; 2 e 3 permanecem métricas distintas. Escalas e limites do export rejeitam sentinelas e mantêm manutenção negativa válida. Nenhuma capability de escrita, sensor anteriormente inválido ou topologia alterados. Não promover novos campos a `validatedTelemetry`. Testes locais `ig4_extended_telemetry.py`, schema, resolução de alias, gates de fonte e alcance CI aprovados. Revisão de CI e conferência do export/firmware e visor por equipamento ainda necessárias; não implantar/reconciliar automaticamente a frota. Após aceite, reconciliar um dispositivo por vez pelo fluxo transacional, preservando os CnlNum anteriores, conferir dados e saúde por vários ciclos, depois prosseguir. Rollback: restaurar template/binding/configuração pelo journal/backup de reconcile e reverter revisão; manter histórico. VM inalterada.

## G-246 — D+ no card e no histórico (15/12/2026)

Base e9f23559 conferida na VM. Branch `fix/rapid-dplus-card-history`, domínio Rapid. O binding/pack existente publica `dplus_voltage`, mas o card pede `alternator_voltage`. Alias restrito ao modelo específico, reutilizando CnlNum e unidade/carimbo/estado originais sem substituir canal canônico existente, nem declarar N/D como zero. A consulta de tendência aplica também limites físicos documentados e PF adimensional por fase; considera `modbusMapping` quando `mapping` não existe. Testes `rapid_dplus_alias.py` e `rapid_overlay_resilience.py` aprovados localmente; sem mudança no cadastro, canal, template, comando ou produção. Rollback por revert. Próximo passo: CI e deploy revisado; após isso comparar o valor D+ com o visor do G-246 e confirmar histórico. Não altera a topologia sem rede.

## G-246 — correção para rede da rua (15/12/2026)

Base e9f23559 conferida na VM. Por confirmação do proprietário, somente G-246 alterado no cadastro de `genset_only` para `mains_genset` com transação auditada; quick_check ok; outros 22 preservados. Leitura única FC03 1029–1036 no G-246 confirmou frequência 60 Hz, 126/125/126 V LN, 217/218/217 V LL, bateria 14,2 V. Branch `fix/g246-mains-readonly`, domínio pack G-246: 32 → 39 canais, template próprio preservando grupos anteriores e sem comandos. Evidência em `controllers/production/comap/intelilite4-amf9/MAINS_READ_EVIDENCE_2026-12-15.md`. Teste `backend/tests/g246_amf9.py` com escala, schema e XML aprovado. Próximo passo após revisão/checks: instalação e reconcile direcionado ao G-246 com backup/journal, conferir aquisição contínua e visor; rollback do perfil sem desfazer cadastro verdadeiro da rede. Não alterar comandos, demais devices ou histórico. Até então, topologia está em produção, mas canais adicionais não estão provisionados.

## Semântica de leituras persistentes nos cards (15/12/2026)

Domínio semântica: helper dedicado exclusivamente a combustível, manutenção e horímetro, exige valor numérico com evidência de última leitura; mantém cores neutras e autonomia indisponível quando combustível antigo. Guardas de métricas atuais e comando intactos. Teste fe-offline-nd-regression aprovado e check funcional local aprovado. Rollback por revert; sem mudança de layout ou schema.

## Portal: últimas leituras autorizadas (15/12/2026)

Domínio API: permitir somente combustível, manutenção e horímetro marcados como last-known de geradores com locação vigente; não expor RPM antigo, histórico, inventário ou capacidades. Regressão customer_access passou localmente em banco isolado. Rollback por revert, sem schema. VM ainda sem esta revisão.

## Leituras persistentes durante perda de comunicação (15/12/2026)

Base e9f23559 conferida na VM. Inventário com 21/23 snapshots; valores ausentes não serão inventados. Domínio Rapid: reter combustível, manutenção e horímetro no cold start e nas leituras parciais IB-COM, sempre com carimbo original e fora de definedMetrics. Regressões rapid_overlay_resilience e rapid_overlay_scale; nenhuma mudança em canais, schema, comandos ou transporte. Rollback por revert e deploy da versão anterior. Validar CI antes de publicar; VM ainda sem esta revisão.

## Card vertical no portal do cliente (15/12/2026)

Base da VM conferida em 39aa8f3. O portal exibia uma lista simplificada. A API fornece medições atuais filtradas pelo vínculo e o portal reutiliza o card Vertical sem os controles, a navegação interna ou consultas à frota. O prazo ocupa a linha de comandos. Validar com backend/tests/customer_access.py, tests/fe-panel-vertical-regression.mjs e tests/e2e/customer-card.spec.ts. A tela móvel foi conferida com telemetria de teste. Após publicar a série, conferir /cliente, login e saúde da API. Reversão pelo deploy da revisão anterior, sem alteração de schema.

## Portal /cliente (15/12/2026, branch feat/cliente-gerador)

Sobre a revisão 64c427f, o gestor cria uma conta específica em Usuários → Cliente,
informa nome, senha e geradores com vencimento e copia o endereço comum /cliente.
O usuário digita a identificação completa de qualquer gerador vigente e a senha.
A conta enxerga todas as suas locações vigentes. Apenas um cliente ativo por gerador.
Na troca de locatário, desativar o anterior e criar uma conta nova com outra senha.
O login interno permanece em /login. Não houve nova versão de schema após v7.

Provas locais em banco temporário com backend/tests/customer_access.py, smoke,
production_hardening e npm run check. Chromium móvel com API local e telemetria simulada
validou cadastro sem e-mail, senha incorreta, entrada, leitura e saída. Base conferida na VM antes da implantação em 39e577d. O portal usa a unidade de combustível da controladora, inclusive litros no G-246. Conferir acesso direto a /cliente pelo proxy em homologação antes da publicação.
Para desfazer só o portal, reverter em conjunto os commits de interface, API e banco
desta etapa. Para desfazer o schema 7, seguir o procedimento abaixo.

## Acesso de clientes por locação (15/12/2026, em desenvolvimento)

Base main 3b6b7ba. Sem implantação ou validação direta do SHA da VM.
Mudanças separadas em commits de banco (db e migrations, schema 7), API
(auth, schemas e main) e painel (cadastro de usuários, autenticação e Meus geradores).
O gestor seleciona Cliente em Usuários e informa o último dia de cada gerador.
O acesso começa ao salvar e termina após o dia informado no fuso da operação.
Em devolução antecipada, desmarcar e salvar antes de realocar. Sem vínculo vigente,
a consulta retorna lista vazia. O perfil Visualização continua com acesso à frota.

Provas locais com dados isolados em backend/tests/customer_access.py e
telemetry_snapshot_metric_at.py, smoke e production_hardening. Navegador com API
simulada validou o envio do cadastro e a tela móvel. A suíte audit_regressions
parou por bloqueio de socket Unix datagrama em bridge_sd_notify.py.
Antes de publicar, repetir em ambiente compatível, conferir o SHA da VM, salvar
backup consistente e aplicar ops/migrate_db.py antes da API e do painel.
Validar com duas contas de teste. Para desfazer a migração, interromper escritas
e restaurar juntos a versão anterior e o backup compatível, preservando antes
os dados posteriores ao backup para reconciliação.

## G-246 · InteliLite 4 AMF 9 (15/12/2026)

Perfil de telemetria somente leitura em `controllers/production/comap/intelilite4-amf9`. G-246 usa Modbus TCP direto, unidade 1, firmware 1.8.0.34 e topologia genset_only. O modelo operacional é `InteliLite 4 AMF 9 (G-246)`. A referência genérica de laboratório permanece intacta. Conferir o mapa antes de reutilizar em outra instalação.

O driver da VM carregou o XML. Leituras com motor parado confirmaram 12,3 V, 407,7 h e 248 partidas. Os registros 1038 e 1039 usam décimos. Diesel em litros, sem conversão para porcentagem. Sinais de rede e avisos permanecem disponíveis como canais individuais. Teste com `python3 backend/tests/g246_amf9.py`. Sem comandos. Próximo passo de campo é comparar medições sob carga com o painel. Para reverter, desprovisionar apenas o G-246 pelo fluxo de ciclo de vida antes de remover o perfil. Manter cadastro e histórico.

## Navegação do repositório (15/12/2026)

O [índice](../README.md) reúne os guias de sistema, operação e desenvolvimento extraídos da página inicial. Conferir links e integridade dos três guias ao revisar o PR. Para voltar ao formato anterior, reverta o commit de documentação. Os caminhos de execução e a VM permanecem intactos.

## Organização do Git (15/12/2026)

Apenas main permanente. Consultar o [inventário e instruções de recuperação](BRANCH_INVENTORY_2026-12-15.md) antes de refazer trabalho. Foram verificadas 345 tags antes e depois da remoção das referências antigas. O workflow cleanup-merged.yml cuida dos próximos merges. Validar a limpeza após o primeiro PR e conferir se o SHA não mudou. Reversão por tag para branches antigas ou reversão do workflow para suspender a automação. Sem deploy ou mudança no funcionamento dos geradores.

## Nota para Claude — G-043, recuperação RTU (14/12/2026)

Branch `fix/rtu-recovery-read-function`. Domínio bridge RTU. Base GitHub ce562602, VM f940cd4f. Antes da mudança, o SHA-256 de `backend/app/bridge_runtime.py` era idêntico nos dois. Esta nota registra a proposta no Git. Não comprova implantação.

### Evidência de campo (horário de Brasília)

- G-043, ComAp InteliCompact NT, Unit 17, linha 115, dispositivo 220. Modem 14 RUT240, VPN 10.50.1.14. Conversor DR132 10.60.14.235, 57600 8N1, cliente TCP para 10.10.10.130 porta 15033. Não trocar com G-113/G-114.
- Última leitura consolidada às 14h33min56s. No ciclo seguinte, o Rapid recebeu estados, mas a consulta de modo expirou. A bridge descartou 7 bytes tardios. Isso não identifica a causa do atraso inicial.
- Em cinco ciclos completos anteriores, a primeira e a última expiração FC04 ficaram separadas por 4848 s. A sonda seguinte obteve resposta em 33–34 s. Em 14/12, FC04 chegou a 125 às 16h11min02s. A VM enviou FC03 às 16h11min36s, sem resposta. O modem ficou inacessível e a sessão caiu às 16h12min36s.
- Investigar a rede em separado. O RUT240 registrou reconexões móveis Claro perto de 05h47 e 17h47. Reinício periódico e por ping desativados. Amostra RSRP −112 dBm, RSRQ −12 dB, SINR 4,3 dB. Comparar eventos de rádio, energia e sessão PPTP no MikroTik antes de atribuir causa. Não há evidência suficiente para responsabilizar a operadora.

### Correção e verificação

- Em `backend/app/bridge_runtime.py`, manter a primeira sonda de função distinta. Se ambas as funções têm respostas pendentes, priorizar tamanhos pequenos, começando pela função solicitada pelo Rapid. Pular pares função/tamanho já pendentes. Não aceitar exceção ambígua nem publicar dados de sondas. Reabrir a sessão ao confirmar resposta distinguível. Vale para a bridge RTU compartilhada. Nenhuma mudança de escrita, backoff, cadastro ou firmware.
- Regressão em `backend/tests/rtu_session.py` falhou antes e passou depois. Também passaram rtu_privileged_barrier, bridge_etimedout_keepalive, bridge_metrics_contract, bridge_stale_session_takeover e bridge_readonly_check. Reproduzir a partir de backend com `PYTHONPATH=. python tests/rtu_session.py`.
- Após revisão, conferir o SHA vigente e o impacto do reinício da bridge compartilhada. Validar com o modem acessível. Comparar line115.log, logs da bridge na porta 15033 e avanço da data da telemetria por vários ciclos. Após a próxima falha natural, verificar retorno antecipado à FC03 e leituras novas na nova sessão. Conferir também um equipamento FC04. Não provocar queda em produção. Se houver regressão, reverter o commit da bridge e reimplantar a versão anterior pelo processo normal.

## DEIF AGC 150 GEN, produção documental somente leitura (14/12/2026, FAB-0139)

- Pack em [controllers/production/deif/agc150-gen](../../controllers/production/deif/agc150-gen/MODEL_EVIDENCE.md): 15 registradores FC04 da planilha oficial DEIF 4189341212, coluna GEN. Nenhum comando.
- Autorizado pelo diretor com a comparação no visor pendente. Não é homologação de campo.
- Modo, estado do motor, disjuntor, combustível, óleo e temperatura ficam N/D. Rollback: deprovisionar o gerador e reverter o PR.

## Frontend: controles administrativos de geradores (13/11/2026; PR encadeado)

- A caixa "Cadastro ativo" da tela Editar gerador agora é interativa apenas para administradores. O perfil "cadastro", que pode editar nome, unidade e dados cadastrais, vê o estado como leitura e não solicita reconfiguração industrial.
- A proteção do frontend complementa o bloqueio real na API/DB do PR #255; não substitui autorização do backend.
- Novo E2E testa ambos os perfis: administrador visualiza a caixa de ativação; perfil cadastro não a visualiza, consegue editar o nome e preserva `enabled=true`.
- Testes em cópia descartável: `npm run check` e `npm audit --audit-level=high` aprovados. CI/E2E no GitHub ainda necessários.
- Domínio exclusivo: frontend de edição de geradores. Nenhuma mudança de comando, Rapid, modem, DB de produção ou VM. Rollback: reverter PR de frontend.

## Persistência de estado industrial — CAD-13-DB (13/11/2026; PR encadeado)

- Camada `db.update_generator` impede mudança de `enabled` fora de fluxos com `allow_industrial_identity=True`, mesmo se um chamador interno ignorar a restrição HTTP. O fluxo `lifecycle/reconfigure` continua usando a autorização administrativa e o rollback existentes.
- Teste `backend/tests/reconfigure_transaction.py` reproduz tentativa de alteração direta, verifica recusa com `sqlite3.IntegrityError` e mantém a reconfiguração privilegiada funcional.
- Domínio primário exclusivo `backend:database`. Não altera tabelas, migrações, dados de produção, permissões Modbus ou serviços da VM. Rollback: reverter PR.

## Correção de cadastro backend — CAD-05 e CAD-13 (13/11/2026; PR isolado)

- O backend rejeita tag/site/controladora (criação) e tag/nome/site (edição) vazios após remoção de espaços. APIs retornam HTTP 422 e não persistem cadastros inválidos.
- O PATCH genérico `/api/generators/{id}` rejeita alterações de `enabled` com HTTP 409; o fluxo administrativo específico de reconfiguração permanece o único meio autorizado de alterar o ciclo de vida industrial.
- Testes backend smoke simulam valores em branco, edição permitida sem mudança de estado, recusa de alteração de enabled. Reconfiguração privilegiada coberta por teste próprio.
- Domínio: backend/API do cadastro. Não modifica redes, bridge, Rapid, firmware, modems, 2FA, comandos START/STOP, banco de produção ou VM. Rollback: reverter PR após revisão de CI e segurança.

## Resultado da organização GitHub — encerramento da rodada de 12/11/2026

- Main em `8f292d5fd6e7d39b62fafc568cef23ed3078832f` após PRs #249 (CAD-01), #250 (SYS-006), #251 (consolidado auditável), #237 (catálogo AGC150), #252 (LAB), #253 (sonda read-only), além dos PRs anteriores de CI e dependências. Os testes Quality and Security e E2E independentes do commit passaram; CI validate passou e E2E duplicado da execução CI deve ser confirmado antes da publicação de release.
- `npm audit` chegou a zero vulnerabilidades (todas as severidades) nas versões testadas e integradas; as notas anteriores sobre sete alertas moderados são **fotografias de antes do PR #248**.
- PRs antigos #62, #235 e #236 encerrados administrativamente, **sem merge e sem exclusão das branches**. Auditores CAD/SYS consolidados em `docs/audit/AUDIT_CONSOLIDATED_2026-11-12.md`, com defeitos ainda abertos na issue #106.
- PRs abertos: **zero** antes de iniciar este PR exclusivamente documental. Issues abertas: **12**, por corresponderem a tarefas industriais, backend, rede, segurança e deploy ainda sem evidências de conclusão.
- Inventário completo de **149 branches** (incluindo a branch temporária deste PR), registrado em `docs/governance/BRANCH_INVENTORY_2026-11-12.md`. Nenhuma exclusão. Branch protection ainda não foi aplicada (`main.protected=false` na API).
- O checkout/build/marcador de deploy da **VM dedicada permanecem fora de sincronia verificada**; nenhum deploy, DB migration, reinício, START/STOP ou escrita Modbus foi efetuado nesta rodada. Field tests DEIF e demais controladoras ainda são requisitos separados.
- Próximo aceite de governança: ativar PR+review+checks obrigatórios em Settings → Rules; revisar branches históricas individualmente; executar deploy separado com backup, smoke e rollback. Rastreio na issue #238.

## DEIF AGC 150 — sonda FC04 somente leitura (12/11/2026)

- Domínio controller-tooling. Inclui utilitário Modbus/TCP que aceita host, port e Unit ID por CLI, limita a FC04 (input registers), valida MBAP, exceções, signed-int16 e exige confirmação externa de escalas e variante.
- Testes locais: seis cenários de framing, signed, exceção, Unit ID e no broadcast. Os registros exemplificativos são candidatos documentais, não homologação de campo.
- DEPENDÊNCIAS: catálogo PR #237 e documentação LAB PR #252. Nenhum comando de escrita, alteração Rapid, banco, serviço ou VM. Rollback: reverter PR de tooling.

## DEIF AGC 150 — plano LAB de homologação FC04 (12/11/2026)

- Domínio exclusivo controller-pack:lab. Documenta variantes DEIF, leitura FC04 candidata, requisitos de firmware, Unit ID, escalas e comparação com o display físico. Não publica mapa homologado nem declara equipamento online.
- Requer catálogo técnico PR #237 previamente integrado, sonda FC04 em PR separado de tooling e testes de leitura exclusivamente read-only. Sem START/STOP, sem provisioning e sem deploy.
- Rollback: reverter PR de documentação LAB.

## DEIF AGC 150 — catalogação somente técnica (12/11/2026; PR #237)

- Domínio exclusivo controller-catalog. Adiciona o modelo AGC 150 com status inventory_only, supportState registration_only, provisionable=false, sem Controller Pack de produção, sem provisioning automático e sem qualquer capacidade de START/STOP.
- Esta etapa não contém sonda nem mapa FC04 nem documentação LAB; essas superfícies ficam em PRs encadeados próprios para respeitar fronteiras.
- Firmware, variante, Unit ID, endereço de campo, escala e retorno real permanecem não homologados. Sem deploy da VM. Rollback por revert do PR #237.

## Auditorias históricas consolidadas (12/11/2026; documentação)

- As constatações dos PRs de outubro #235 (CAD-01–CAD-14) e #236 (SYS-001/002/003/006/007) foram sintetizadas em `docs/audit/AUDIT_CONSOLIDATED_2026-11-12.md`, sem importar inventários brutos de produção potencialmente sensíveis.
- Os relatórios de outubro são fotografias do SHA afec24a; suas contagens não são uma declaração sobre a main atual. As pendências permanecem rastreadas na issue #106.
- CAD-01: frontend corrigido no PR #249 e integrado à main com CI/E2E; SYS-006: PR #250 de backend com regressão 401, conferir integração no GitHub.
- As branches e PRs originais seguem preservados como referências históricas. Consolidar documentos **não** significa declarar resolvidos CAD-02–CAD-14 ou os SYS restantes.
- Não foi executado deploy, modificação de banco/SCADA/Modbus, nem alteração de controladoras nesta triagem. Rollback: reverter PR documental.

## API externa — cabeçalho Bearer vazio (12/11/2026; PR isolado)

- Domínio: backend/API de autenticação externa. A auditoria de 14/10 identificou dois formatos de header Bearer vazio que geravam HTTP 500; contrato correto é 401 sem autenticação.
- Corrige extração do token com checagem explícita de scheme, separador e credencial não vazia antes de solicitar autenticação. Permissões, autenticação real, scopes, allowlists e rate limiting permanecem inalterados.
- Regressão no teste audit_regressions.py verifica oito formatos inválidos, incluindo espaços e tabulações, sempre HTTP 401. Não envia nenhum comando industrial.
- Risco: nenhum token válido deve perder acesso; requer suíte backend e CI antes de integrar. Rollback: reverter PR. Nenhum deploy na VM nesta alteração.

## Cadastro de geradores — confirmação explícita (12/11/2026; PR isolado)

- Domínio: frontend de cadastro/edição (CAD-01 da auditoria de 14/10). A etapa 2 de Comunicação deve somente avançar para Confirmação; não cria cadastro nem inicia provisionamento antes de clicar no botão final.
- Mudança proposta: botões Continuar e Confirmar usam identidades React distintas, submit exige step 3 e evento de envio exclusivamente do botão final, sem alterar contrato da API, banco, transportes nem packs.
- Prova: teste E2E existente de cadastro registration-only valida que nenhum POST /api/generators foi disparado após clicar em Continuar; após confirmação única, exige um POST. CI/E2E do PR obrigatórios.
- Risco/rollback: apenas formulário de novo gerador; reverter PR se o cadastro não concluir. Nenhum deploy na VM, alteração de controladora, Modbus de escrita ou automação física nesta alteração.

## Situação da organização GitHub — 12/11/2026 (pós-integração)

- PRs #243, #242, #247, #245 e #246 integrados à `main` até o commit `fd8c5c478433801af45fbb3361d5099ded77ca82`. As alterações tratam fronteiras CI, layout de geradores, validação documental restrita de packs, dependências e tipagem da rota de erro.
- Antes da integração, a branch final foi validada por `npm run check`, `npm audit --audit-level=high`, CI, Quality and Security e E2E aprovados. Restam 7 vulnerabilidades moderadas no ecossistema `typescript-eslint`/`minimatch`; sem erros altos/críticos na auditoria.
- Os registros abaixo de `ab39aba` e 135 branches são uma fotografia **anterior** às integrações. A VM de produção não foi atualizada neste trabalho; seu SHA de checkout e marcador devem ser reconciliados por deploy separado, com backup e homologação.
- Backup do código original: `backup/main-before-ci-security-fixes-20261112`. Branches históricas preservadas, sem exclusão ou limpeza destrutiva.

## Auditoria de organização GitHub — 2026-11-12 (somente documentação)

- Inventário da `main`: `ab39aba32da77cd559ad9fd6d29d0cad058561ca`; 432 arquivos. Branch da VM: `feat/g113-ignt-readonly-preflight` em `e3f20c7ad8979234f2fbbba2ace5123628160f8d`, checkout limpo, 1 commit de pré-homologação somente leitura à frente da `main`.
- Marcador de implantação informado pela VM: `afec24a685e23707d7d2c230f6a3e373a8cd8ff6`, divergente; não foi modificado nesta etapa. Requer auditoria de build, runtime e deploy antes de reconciliação.
- GitHub com 135 branches e quatro PRs draft (#62, #235, #236, #237). Nenhuma branch removida; critérios de triagem e governança registrados em `docs/governance/REPOSITORY_ORGANIZATION_2026-11-12.md`.
- No run mais recente da `main` em 29/10/2026, CI falha no limite de tamanho de `GeneratorsBoard.tsx` e Quality and Security acusa 8 vulnerabilidades npm (5 críticas/3 altas); E2E separado passou. Acompanhamento nas issues #238, #239 e #240. É preciso revalidar em branch isolada antes de correção.
- Domínio: documentação/governança. Não houve alteração de runtime, frontend compilado, banco, Rapid operacional, serviços ou controladoras; nenhuma escrita Modbus ou comando físico foi enviada. Rollback: reverter PR documental. Próximos passos: PRs distintos por segurança, frontend, drift e higiene de branches, com CI e aprovação.

## Revisão de validadores de Controller Pack — 2026-11-12 (CI, sem mudança industrial)

- Domínio: governança/CI. Origem: issue #244, incompatibilidade entre verificador antigo e documentação ComAp BaseBox e InteliLite4 G-1000. Branch `fix/controller-validator-document-evidence-20261112`, encadeada ao refactor frontend PR #242.
- Validação de fonte passa a reconhecer holding-register em duas colunas (40001+address e address) com nome exato, ou endereços/ranges das assinaturas **read-only** documentadas do G-1000. As fontes e seus SHA-256 continuam obrigatórios.
- Aceita apenas os dois modelos conhecidos no estado de *primeira homologação física de comandos pendente*, quando runtime mantém flag desligada por padrão, allowlist por ID, telemetria somente leitura, condições e feedback declarados. Não declara comandos homologados em campo, não muda capabilities, manifests, registradores, comandos ou ambientes.
- Testes realizados isoladamente: verificador passou com 9 packs production/10 LAB. Ao trocar endereço IG-NT 314 por 9999 e ao mudar flag padrão do executor de desligado para ligado, o mesmo verificador rejeitou ambas as mudanças.
- CI completo e E2E devem ser conferidos no GitHub antes de merge. Nenhuma VM alterada, nenhum comando Modbus executado. Rollback: reverter PR de CI.

## Governança de domínios: helper de layout da tela Geradores — 2026-11-12

- Branch `fix/board-layout-boundary-20261112` baseada em `ab39aba32da77cd559ad9fd6d29d0cad058561ca`. Domínio exclusivo: **governança/CI**, sem alteração de runtime.
- Classifica `frontend/src/features/generators/vertical-board-layout.ts` no mesmo domínio de `GeneratorsBoard.tsx` para permitir extração de matemática pura por PR encadeado; mantém rejeição de mistura com Vertical, Compacto, Lista, Provider e transportes.
- Regressão: `node scripts/validation/check-change-boundaries.mjs --self-test` verifica classificação; o guardrail geral continua estrito. CI da `main` já estava vermelho por tamanho de `GeneratorsBoard.tsx`; o reparo real fica no PR frontend separado (issue #239).
- Não alterou VM, compilação, Rapid, bridge, banco, modems, 2FA ou capacidades industriais. Rollback: reverter PR de governança.

## Frontend — extração de cálculo do layout vertical (2026-11-12; PR em rascunho)

- Domínio: **Layout da tela Geradores**, sem modificar cards Vertical, Compacto ou Lista. Base `main` em `ab39aba32da77cd559ad9fd6d29d0cad058561ca`.
- Motivo: CI da `main` falhou em `check:architecture` porque `GeneratorsBoard.tsx` ultrapassou 20 KiB. O cálculo puro do layout vertical foi movido para `frontend/src/features/generators/vertical-board-layout.ts`. O Board passou de 21.354 para 19.185 bytes.
- Regras matemáticas, paginação, resolução, viewport, grid e estilos foram preservados; o novo módulo não faz leitura industrial, filtragem de geradores nem comando. Verificar comportamento com CI/TypeScript/build e E2E antes de integrar.
- Mudança somente no GitHub, não aplicada na VM. Sem reinício, deploy, alteração de modem, Rapid, bridge, banco, Controller Pack ou 2FA.
- Regressão requerida: `npm run check:architecture`, `npm run check`, E2E de responsividade, fullscreen e cards, e revisão do diff. Falha preexistente de dependências em Quality and Security é tratada isoladamente na issue #240.
- Rollback: reverter este PR de frontend. Continuidade: após testes e aprovação, integrar na `main` e implantar pelo procedimento transacional; não alterar marcador de implantação antes do deploy validado.

## Evidência de implantação dedicada — 2026-10-11

- Domínio: governança/documentação. Branch `docs/production-release-evidence-20261011`, base e release funcional `e0fc6a551e0c0432aae6002d956a8cd328766f08`; PRs #225–#233 integrados. Este registro modifica somente esta documentação e não altera runtime.
- Release funcional implantada pelo procedimento transacional existente em 2026-10-11 09:46 UTC. HEAD e `/var/lib/rc-geradores/deployed-commit` conferidos iguais ao SHA acima; checkout rastreado limpo. Backup de rollback: `/var/lib/rc-geradores/backups/deploy-20261011-094612`. Smoke de infraestrutura aprovado; banco integrity_check=ok, zero violações FK e 17 geradores preservados.
- API, frontend, worker, provision, bridge, Communicator e SCADA Server ativos. Health interno e público e página pública respondem HTTP 200. `RC_2FA_ENFORCED=0`, `RC_ENABLE_IG4_LAB_CONTROL=0` e `RC_ENABLE_DSE_LAB_CONTROL=0` preservados. Instalação independente por cliente conforme decisão do proprietário.
- Validação do SHA funcional final: `npm run check`, 14 suítes backend, regressão do cliente de comando e gates de fonte aprovados; GitHub CI, E2E e Quality and Security concluídos com sucesso. E2E isolado completo: 25 testes, incluindo responsividade e videowall até 5760x2160. Não equivale a homologação em Safari ou hardware físico.
- API autenticada de produção retorna os 17 geradores. G-194 observado com `telemetryStale=false`; G-237 com `telemetryStale=true`. Smoke encontrou 1/17 devices Normal naquele instante; os demais exigem diagnóstico de conectividade/energização em campo, sem presumir defeito de software nem comunicação saudável. Contadores nativos de comando permanecem zero. Nenhum START/STOP ou escrita industrial foi enviado nesta remediação.
- RBAC restritivo aprovado em regressão isolada com usuários não administradores. A instalação atual não possui usuário ativo desses perfis para prova HTTP em produção; nenhum usuário foi criado para testar. Sessões administrativas temporárias de verificação foram removidas.
- Limites mantidos: backup off-site sem destino externo configurado; hardening do NPM depende do proxy separado não exposto pela conexão atual; nominais/tanques/firmwares e contatos exigem dados reais. Idempotência persistente, contratos tipados completos, ensaio de carga e validação física de controladoras/telas permanecem próximos trabalhos. 2FA continua adiado por autorização expressa.
- Próximo passo operacional deste registro: integrar o PR documental, conferir seus checks e alinhar o SHA documental na VM pelo mesmo deploy transacional, sem alterar configuração industrial. Comparar HEAD/marker ao release esperado ao iniciar trabalho novo. Próximo passo de produto: obter destino off-site e dados técnicos reais e validar equipamentos energizados com procedimento de campo autorizado.
- Rollback: backup transacional acima e release anterior `6a4a3fa4ad28e042608638469ba75bd0e0571ec3`; reversão por domínio, sem reprovisionar equipamentos.

## Consolidação para instalações dedicadas — 2026-10-11

- Domínio desta alteração: governança/CI, com documentação auxiliar. Branch `docs/dedicated-release-validation-20261011`, base `e8352cc589176936761f787f8a2b998fb06649e1`.
- PRs #225–#232 integrados por domínio: executor IG200/feedback, permissões de bootstrap, frescor Rapid, resposta de comando, timeout HTTP, gates de fonte do CI e Vertical. O teste real do cliente HTTP passa a rodar continuamente no CI; README passa a refletir os sete packs reais.
- E2E completo isolado na VM aprovado: 25/25, incluindo GCB desconhecido sob carga, TTL de 2 s, CRUD, auth/RBAC, menus, responsividade e videowall até 5760x2160. `npm run check` aprovado por domínio frontend; suíte backend combinada com 14 arquivos aprovada. Teste de concorrência da bridge aprovado em suíte completa; #232 integrado.
- Prova read-only com cadastro real e persistência bloqueada: G-194 atual por sessão recente, G-237 stale sem sessão; simulação de coletor perdido produz 17/17 stale e nenhum snapshot renovado. Preflight da VM aprovado. Banco quick_check=ok e zero violações FK; backup completo diário mais recente de 2026-10-10, cerca de 17 h na inspeção.
- Decisões do proprietário: uma instalação independente por cliente; 2FA desativado. Guia em `docs/product/DEDICATED_INSTALLATIONS.md`. Não criar arquitetura SaaS compartilhada nem habilitar capabilities adicionais nesta remediação.
- Produção ainda no baseline de código `6a4a3fa` antes do deploy desta série; Communicator já retomado em operação read-only e contadores de comando continuam 0/0. Deploy final deve usar SHA exato aprovado, backup transacional e smoke; nenhum START/STOP de campo será executado como teste automatizado.
- Limites: nenhum comando físico foi homologado novamente nesta sessão. Backup off-site depende de destino externo real; hardening do NPM depende de acesso ao proxy separado (a conexão disponível expõe somente a VM SCADA); nominais/tanques/firmwares e destinatários de notificações dependem de dados reais. Safari/hardware físico, idempotência persistente e ensaio de carga continuam pendentes. 2FA é adiamento autorizado, não evidência de readiness completa.
- Rollback: deploy transacional existente e backup anterior; reverter PR do domínio afetado, sem reprovisionar equipamentos.
- Próximo passo exato: conferir checks do SHA final, implantar e verificar HEAD/marker, serviços, banco, RBAC, sessões Rapid e 2FA preservado.


## Concorrência de comandos na bridge — 2026-10-11

- Branch `fix/bridge-command-concurrency-20261011`, base `e54d1bfde9e6b8c3c90b329a4d0da7310876f63d`. Domínio: bridge/transporte.
- Gate por Unit permanece ocupado até finalizar feedback físico. Segundo START/STOP na mesma controladora é recusado antes de escrita, inclusive entre executores; outras Units continuam disponíveis. Gate libera em falha/cancelamento. Não substitui futura idempotência persistente por operation ID.
- Arquivos: `backend/app/bridge.py`, `backend/tests/control_multi_device.py`, esta documentação. Suíte backend completa (14 arquivos) aprovada; regressão concorrente usa Events e transporte simulado, verifica ausência da segunda escrita, independência entre Units e liberação em falha.
- Produção ainda no baseline `6a4a3fa`; release consolidada será implantada transacionalmente após checks. Nenhum comando industrial enviado; 2FA desativado. Rollback: revert e deploy transacional.
- Próximo passo: consolidar com #231 e validar SHA final/smoke de produção.


## Vertical: verdade do disjuntor e TTL — 2026-10-11

- Branch `fix/vertical-truth-feedback-20261011`, base `a6452e9de7c68d84c95573d8bc6356cd9f99b4d6`. Domínio exclusivo Vertical.
- GCB conhecido exige canal gcb_closed fresco; potência/corrente não fabricam FECHADO no frontend. Feedback transitório some em 2 s; falhas continuam disponíveis na auditoria/eventos backend. Sem confirmação explícita do executor, texto de fallback não afirma confirmação física.
- Arquivos: `PowerFlowCard.tsx`, E2E Vertical e esta documentação. `npm run check` aprovado; regressão E2E adicionada com dados sob carga sem feedback GCB e comando interceptado, relógio controlado. Execução E2E isolada da VM pendente na abertura do PR.
- Compacto, Lista, CSS, geometria, Controller Packs e 2FA preservados. Produção não alterada por este PR. Rollback: revert e deploy transacional.
- Próximo passo: executar E2E e integrar após checks verdes.


## Gates de fonte do CI — 2026-10-11

- Branch `fix/ci-source-security-gates-20261011`, domínio governança/CI; base `6a4a3fa4ad28e042608638469ba75bd0e0571ec3`.
- Scans de dados demonstrativos e Google Fonts apontam para `frontend/src`, exigem diretório existente e recusam erros do grep (código 2), em vez de tratá-los como ausência de match.
- Arquivos: dois workflows, `tests/ci_source_gates.py`, esta documentação. Regressão executa os blocos reais dos workflows contra fonte limpa, padrão proibido e diretório ausente; aprovada e incluída no CI. Self-test de fronteiras aprovado.
- Não altera runtime/produção/2FA. Rollback: revert.
- Operação separada observada em 2026-10-11: Communicator retomado após conferir 17 devices em linhas com CmdEnabled=false e fila por arquivo vazia; serviço ativo, G-194 sessão Normal avançando, contador de comandos 0/0. Nenhum template, binding ou comando alterado. G-237 ainda sem sessão; não deve ser mostrado como atual até evidência positiva.
- Próximo passo: integrar domínios após checks verdes e validar release na VM isolada antes de deploy.



## Timeout HTTP de comandos — 2026-10-11

- Branch `fix/frontend-command-timeout-20261011`, base `6a4a3fa4ad28e042608638469ba75bd0e0571ec3`. Domínio: API/frontend.
- Cliente de comando passa deadline HTTP de 45 s, superior ao timeout máximo homologado atual (STOP 35 s) com margem de conexão; não aborta mais o feedback aos 15 s. Tipo CommandResult inclui feedback_confirmed e estados terminais da API. Sem retry automático.
- Arquivos: `frontend/src/lib/api.ts`, `tests/command-client-timeout.mjs`, esta documentação.
- Validação: `node --experimental-vm-modules tests/command-client-timeout.mjs` executa o cliente real com transporte simulado e compara deadline com o pack; confirmação explícita, URL escapada e resposta failed são preservadas. `npm run check` aprovado (arquitetura, superfícies, lint, tipos e build).
- Produção não alterada por este PR; rollback por revert e deploy transacional. Instalação independente por cliente, 2FA desativado.
- Próximo passo: feedback transitório e semântica do disjuntor no Vertical, em PR separado.



## Frescor Rapid — 2026-10-11

- Branch `fix/rapid-unavailable-freshness-20261011`, base `6a4a3fa4ad28e042608638469ba75bd0e0571ec3`. Domínio: integração Rapid/telemetria.
- Em produção, cache do Server não pode provar coleta: exigir Communicator ativo, transporte não desconectado e sessão Normal recente por device. Timestamp vem de `Session time` no diagnóstico nativo do Communicator, não da hora HTTP. Valores constantes continuam válidos se a sessão avança. Sessão expirada/ausente, erro de verificação e coletor parado tornam dados stale e não renovam snapshots.
- Integração observada na VM Rapid 6.4.7: `/var/log/scada/ScadaComm/Log/deviceNNN.txt`, cabeçalho em inglês e timestamp `dd/MM/yyyy HH:mm:ss` no fuso local do host; arquivo 0644, diretório 0755 acessíveis ao usuário API. Parametrização: `RC_RAPID_COMM_LOG_DIR`, `RC_RAPID_DEVICE_STALE_SECONDS` (padrão 60 s). Outros ambientes/layouts de diagnóstico devem ser validados; ausência falha conservadoramente.
- Arquivos: `backend/app/rapid.py`, `backend/tests/rapid_overlay_resilience.py`, esta documentação. Suíte completa backend (14 arquivos) aprovada após guardas de coletor/transporte; parser de sessão coberto por regressões de sessão atual, constante, expirada, indefinida e ausente.
- Sem alteração de schema, templates, comandos ou 2FA. Produção ainda não alterada. Rollback: revert e deploy transacional existente.
- Próximo passo: validar em cópia isolada da VM e preparar deploy; corrigir timeout HTTP e apresentação de feedback em domínio API/frontend separado.



## Contrato de resposta de comando — 2026-10-11

- Branch `fix/command-api-confirmation-20261011`, encadeada à correção da bridge #225. Domínio: comando industrial/API de controle.
- Resposta terminal diferencia `confirmed` (aceito e feedback confirmado), `failed` (aceito sem confirmação) e `rejected` (não aceito). `ok` somente quando accepted e feedback_confirmed; resposta inconsistente de executor não produz sucesso. Nenhum estado intermediário é fabricado no protocolo síncrono existente.
- Arquivos: `backend/app/control.py`, `backend/tests/control_multi_device.py`, esta documentação. Teste simulado cobre as três respostas e aceitação antiga sem feedback.
- Produção não alterada, sem comando real, sem alteração de 2FA. Rollback: revert e deploy transacional.
- Próximo passo: integrar após #225 e ajustar timeout HTTP separadamente no cliente frontend.

## Remediação de comandos — 2026-10-11

- Escopo autorizado pelo proprietário: instalação independente por cliente, sem arquitetura SaaS compartilhada; manter 2FA desativado nesta etapa.
- Base conferida: produção, marker e checkout em `6a4a3fa4ad28e042608638469ba75bd0e0571ec3`, checkout de produção limpo. Communicator continua parado; investigação em domínio separado.
- Branch: `fix/ig200-physical-feedback-20261011`. Domínio: bridge/transporte (executor privilegiado).
- IG200 START exige RPM >100 em até 15 s; STOP exige RPM <=100 em até 30 s, conforme pack existente. Escrita aceita sem feedback retorna `ok=false` e `feedback_confirmed=false`; confirmação retorna `feedback_confirmed=true`. Normalização de state na API será PR encadeado separado. Falhas ficam registradas como ERROR no histórico.
- Arquivos: `backend/app/bridge.py`, `backend/tests/control_multi_device.py` e esta documentação.
- Validação: suíte backend completa, 14 arquivos, aprovada; regressões simulam START/STOP confirmado, timeout, perda de conexão, rejeição e aceitação sem feedback. Teste exige igualdade com o contrato RPM/timeout do pack.
- Produção não alterada por esta branch; nenhum comando industrial executado. Confirmação física em campo não realizada.
- Rollback: reverter o commit desta branch e usar o deploy transacional existente, preservando banco e bindings.
- Próximo passo: revisar/integrar esta mudança isolada; corrigir acesso administrativo no bootstrap e frescor de telemetria em branches separadas.


## Permissões da API operacional — 2026-10-11

- Branch `fix/ops-bootstrap-rbac-20261011`, base `6a4a3fa4ad28e042608638469ba75bd0e0571ec3`. Domínio: backend de produto/RBAC.
- Bootstrap deixa de expor backups e webhooks a usuários sem permissão administrativa. Configurações privadas ficam restritas a administradores tanto no bootstrap quanto em GET settings; apenas switches booleanos de UI são compartilhados. GET webhooks exige admin.
- Arquivos: `backend/app/main.py`, `backend/tests/smoke.py`, esta documentação.
- Validação: suíte backend completa (14 arquivos) aprovada; regressão de visualização nas rotas reais, verificação dos demais perfis na filtragem de configurações e preservação de acesso administrativo.
- Produção permanece inalterada; nenhum schema, binding, capability ou opção 2FA alterado. Modelo autorizado: uma instalação independente por cliente, sem SaaS compartilhado.
- Rollback: revert desta mudança e deploy transacional existente.
- Próximo passo: PR separado para bloquear frescor falso quando coletor/transporte estão indisponíveis. Comandos tratados separadamente no PR #225.

Atualizado em: 2026-10-06  
Baseline de governança integrada: `a3991670a78564d514de95fa1d500b53a32f6f7e`  
Produção observada durante a Auditoria Zero: `20a68c2d0e146addcca708290a1564c63ffa305e`  
Fotografia congelada: `production/observed-2026-09-29`  
PR de fechamento da Auditoria Zero: #105  
Contexto operacional privado mais recente: `sentinelx_context_sxc_48T4HH71`

## Remediação operacional validada em 2026-10-06

Estado corrente observado e validado:

- `main`, `HEAD` de produção e `/var/lib/rc-geradores/deployed-commit` alinhados após o deploy de `037c97568b289a3d23bd224d7d39aa7a28c2a923`;
- GitHub Actions do `main`: CI, E2E e Quality and Security verdes;
- vulnerabilidade HIGH de `source-map-js` corrigida em `1.2.2`; `npm audit --audit-level=high` retorna zero vulnerabilidades;
- auditoria Python com `pip-audit` sem vulnerabilidades conhecidas;
- backup completo periódico restaurado com job diário idempotente `job-daily-full-backup`;
- backup completo imediato executado com sucesso após a correção;
- retenção de backups transacionais de deploy permanece em 30;
- banco SQLite validado por `quick_check`, `integrity_check` e `foreign_key_check`;
- `vm-smoke.sh` e `preflight_vm.sh` aprovados;
- 13/13 bindings Rapid conferem com cadastro e Controller Pack;
- serviços RC e Rapid essenciais ativos e sem unidades systemd falhas;
- inconsistência de versão do `fwupd` da VM corrigida;
- 98 branches Git já mescladas foram removidas; branches não mescladas, releases, backups, checkpoints e auditorias foram preservados;
- E2E dedicado do Compacto está presente e ativo.

Pendências que dependem de infraestrutura/administrador externo ao código:

- backup off-site continua sem destino externo montado/configurado; não deve ser simulado em diretório do mesmo disco;
- proteção obrigatória de `main` contra merge com checks vermelhos depende de configuração administrativa no GitHub. O código já possui os gates, mas a integração disponível nesta sessão não possui permissão de administração do repositório.

Relatório desta remediação:

`docs/audit/AUDIT_REMEDIATION_2026-10-06.md`

## Estado da Auditoria Zero

**CONCLUÍDA COMO FASE DE DIAGNÓSTICO.**

A auditoria mapeou o sistema atual, a produção observada, os gaps de contrato, a arquitetura de frontend, Rapid, comandos, banco, backup, bridge, segurança e testes.

Isto não significa que os bugs estejam corrigidos. A próxima fase é **Remediação Controlada**, um domínio por PR.

Relatório de fechamento:

`docs/audit/AUDIT_ZERO_FINAL_2026-09-30.md`

## Baseline histórica de maior impacto da Auditoria Zero

- produção observada estava em SHA de PR ainda aberto, diferente da main consolidada;
- GEN163/DSE4520 possuía Controller Pack com 40 canais e binding runtime com 26;
- sinais de warning observados pelo executor não chegavam integralmente ao card;
- contrato genérico ainda mistura accepted/pending/confirmed em alguns caminhos;
- IG200 não aplica integralmente o feedback RPM declarado no pack;
- DSE/IG4 possuem timeouts de executor divergentes dos contratos declarados;
- mensagem de comando do Vertical não possui TTL;
- Vertical muda geometria conforme quantidade de cards visíveis;
- filtro de status e status exibido podem divergir quando stale;
- Compacto e gauges possuem semântica de cor não totalmente fundamentada em estado industrial;
- backup/restore é tecnicamente robusto, mas a política periódica observada requer restauração operacional;
- deploy possui rollback/SHA/smoke, mas falta gate exato Controller Pack x binding;
- bridge possui proteção e deploy preserva sessões em mudanças não relacionadas à comunicação;
- segurança possui controles técnicos relevantes e hardenings operacionais pendentes, com detalhes mantidos fora do repositório público.

## Artefatos canônicos

- `AGENTS.md`
- `docs/governance/PRODUCTION_CONTRACT.md`
- `docs/governance/CHANGE_BOUNDARIES.md`
- `docs/governance/REGRESSION_MATRIX.md`
- `docs/governance/BUG_LEDGER.md`
- `docs/governance/AI_HANDOFF.md`
- `docs/audit/AUDIT_ZERO_FINAL_2026-09-30.md`

## Plano histórico da Remediação Controlada — consultar a seção de 2026-10-06 antes de executar

Ordem:

1. checker read-only pack x binding;
2. gate de deploy para mismatch;
3. dry-run de reconcile Rapid;
4. restaurar política de backup periódico;
5. fixtures reais read-only;
6. separar submitted/accepted/pending/confirmed/failed;
7. corrigir feedback IG200;
8. alinhar timeouts DSE/IG4 ao pack;
9. TTL visual de ~2 s;
10. corrigir semântica de cores/status;
11. estabilizar e separar layouts Vertical/Compacto;
12. reconciliar GEN163 em procedimento controlado;
13. homologações adicionais somente depois;
14. hardening final de segurança/operação.

## Regra de continuidade

Qualquer agente deve iniciar por `AGENTS.md`, este arquivo e o relatório final.

Se uma tarefa não declarar um único domínio primário, ela não deve começar.

## Implantação modem-first em produção — 2026-09-30

Estado funcional implantado: `76d241eb08f2dc9c386fdff31837f3a1e5e08d4a`  
PR de correção do gate de migração: #117

### Resultado do deploy

- fluxo modem-first dos PRs #113, #114, #115 e #116 implantado na VM;
- primeiro deploy de `d00e53aa424257b9bcb4dde8063f350a7b0f37d1` foi abortado e revertido transacionalmente porque o banco legado de produção ainda não possuía `field_devices.listen_port`;
- PR #117 corrigiu a ordem da migração: colunas legadas são adicionadas antes da criação de `idx_field_devices_modem_port`;
- regressão específica de schema legado passou;
- a correção também foi validada contra uma cópia consistente do banco real antes do segundo deploy;
- segundo deploy via `ops/deploy_release_v2.sh` concluído com sucesso;
- `vm-smoke.sh` pós-deploy: APROVADO;
- banco pós-deploy: `quick_check=ok`, zero violações de FK.

### Admissão de modems

- `RC_MODEM_ADMISSION_PORTS=15001-15020`;
- `RC_RAPID_REQUIRE_ALLOWLIST=1`;
- allowlist global continua configurada; CIDRs não são publicados neste documento;
- bridge expõe 20 portas de admissão passiva e zero listeners industriais reverse-TCP neste momento;
- admissão continua passiva: não cria gerador, Rapid Device, binding ou comando industrial;
- inventário de `field_devices` continuava vazio imediatamente após o deploy.

### Preservação do gerador existente

O gerador serial cadastrado após o reset foi preservado sem alteração de binding:

- id `gen-cdbb775a2bed`;
- tag `TESTE`;
- nome `G-152`;
- controladora `InteliGen 200`;
- transporte `modbus_rtu_serial`;
- Unit ID `16`;
- Rapid line/device `100/200`;
- binding runtime preservado e conferente com o cadastro.

Nenhum comando START/STOP/MAN/AUTO/TEST, FC03/FC06/FC16 de validação de campo ou reprovisionamento deliberado foi executado nesta implantação.

### Próximo passo operacional

Aguardar um modem real conectar em uma porta de admissão. A sequência esperada é:

1. chegada aparece em Comunicação → Modems → Aguardando aprovação;
2. operador aprova ou rejeita;
3. dados como serial/IMEI/ICCID são preenchidos apenas quando conhecidos;
4. modem aprovado permanece sem gerador até o cadastro explícito;
5. cadastro `reverse_tcp` seleciona modem aprovado, herda a porta e exige Unit ID;
6. provisionamento industrial só ocorre depois de Controller Pack/homologação aplicáveis.

Observação separada: o smoke de infraestrutura preservou o binding do gerador serial, mas o device Rapid não estava em estado Normal no momento da validação. Isso não foi tratado neste deploy e deve ser investigado em domínio separado se o equipamento deveria estar online.

