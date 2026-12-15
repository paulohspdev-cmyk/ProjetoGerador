# Arquivo de branches de 15/12/2026

A única branch permanente é `main`. A base auditada foi `06369da67aa237500b8371027164e5387cebe1ed`. Os 345 nomes retirados foram preservados sob `refs/tags/arquivo/2026-12-15/<nome anterior>`. Os hashes remotos foram comparados antes e depois da remoção. Nenhuma alteração de aplicação foi integrada nesta limpeza.

## Como trabalhar a partir de agora

- Começar cada tarefa a partir da main atualizada. Abrir um PR por domínio, validar e integrar. A automação de limpeza só atua em PR integrado à main no próprio repositório, sem outro PR associado e sem alteração posterior no SHA. Conferir o resultado na aba Actions.
- Para trabalho abandonado, conferir a diferença, guardar o SHA em tag se houver trabalho a preservar, fechar o PR e eliminar a referência temporária. PR fechado sem merge não dispara exclusão automática.
- Para recuperar uma versão, buscar a tag e criar uma branch temporária. Exemplo para o formulário:

```sh
git fetch origin tag arquivo/2026-12-15/fix/rcg09-f2-form-two-options
git switch -c revisao/formulario arquivo/2026-12-15/fix/rcg09-f2-form-two-options
```

## Próximas revisões para Claude

1. Conferir o cadastro por IP, a pergunta sobre concessionária e a prévia do card. A tag de `fix/rcg09-f7-combinations` contém trabalho de várias fases, inclusive o formulário de duas opções. Examinar as dependências para não aplicar mudanças duas vezes. Validar também a recuperação de falhas de provisionamento.
2. Comparar os filtros e totais de conectados em FAB-0145 com os cards e a lista. Preservar a distinção entre telemetria recente, alarme e leitura vencida.
3. Seis PRs foram fechados sem merge. Revisar #433 (prazo de provisão), #301 e #302 (banco), #294 (alarmes), #292 (observabilidade) e #423 (DEIF de laboratório, comparar com #429). Apenas #433 teve simulação sem conflito. Nenhum foi homologado por esta auditoria.

## Critério da comparação

207 ancestrais da main. Outras 41 referências sem patch exclusivo segundo git cherry, o que não garante igualdade da árvore final. Entre as 97 com patches distintos, a simulação de merge encontrou 6 sem efeito, 67 com conflito e 24 com mudanças sem conflito. A fila prioritária de 24 trabalhos inclui 5 com conflito. A triagem usa histórico, patches, arquivos e simulação de merge. Não substitui a revisão funcional. Em branches com múltiplas bases, os caminhos indicativos abaixo usam uma delas.

## Índice de recuperação

O nome da tag é o prefixo `arquivo/2026-12-15/` seguido da branch indicada. A coluna de arquivos mostra até dois exemplos da diferença desde a base comum. A coluna PR identifica as propostas abertas na data do corte.

| Branch anterior | SHA | Triagem | Simulação | Patches distintos | Arquivos de referência | PR |
|---|---|---|---|---:|---|---|
| `feat/deif-agc150gen-lab-fc04-1350` | `e8cd88291304dc74b311f425efe50031281d92f7` | Revisar | conflito | 8 | `controllers/lab/deif/agc150-gen/DrvModbus_RC_AGC150GEN_LAB.xml`, `controllers/lab/deif/agc150-gen/README.md` | [#423](https://github.com/paulohspdev-cmyk/ProjetoGerador/pull/423) |
| `fix/fab0139-vertical-missing-nd` | `4a142bf5fe5ab1c06792d370934d14dfcde9b4b6` | Revisar | altera a main | 1 | `frontend/src/features/generators/PowerFlowCard.tsx`, `frontend/src/features/generators/vertical-card/VerticalPowerFlow.tsx` | — |
| `fix/fab0145-board-online-filter` | `3a6a6c3a9f5f61cb65e19157e8a510726786ad28` | Revisar | altera a main | 1 | `frontend/src/features/generators/GeneratorsBoard.tsx`, `tests/e2e/online-with-alarm-board.spec.ts` | — |
| `fix/fab0145-kpi-online` | `3e33cd33476e50cdee6f88a1754667be91b433ba` | Revisar | altera a main | 1 | `frontend/src/features/generators/KpiStrip.tsx`, `tests/fe-panel-shared-regression.mjs` | — |
| `fix/fab0145-scada-online` | `187cc6bf11a8e3253a4d2bda385bcb5f88e597e2` | Revisar | altera a main | 1 | `frontend/src/features/scada/ManagementClientsUnitsScreens.tsx`, `frontend/src/features/scada/MapScreen.tsx` | — |
| `fix/rcg06-be-api-alarms-guard` | `4be574df25c507fdaec59dd1f62b3778ba50839b` | Revisar | conflito | 6 | `backend/app/industrial_routes.py`, `backend/app/main.py` | [#294](https://github.com/paulohspdev-cmyk/ProjetoGerador/pull/294) |
| `fix/rcg06-be-rtu-observability` | `10bf633e1dccce969ae9b76be6c1076626176c9a` | Revisar | conflito | 1 | `backend/app/bridge_runtime.py`, `backend/tests/audit_regressions.py` | [#292](https://github.com/paulohspdev-cmyk/ProjetoGerador/pull/292) |
| `fix/rcg06-db-alarms-escalate` | `14c73f28c2670279ed1d2a8b32e4c8bc4c8f566c` | Revisar | conflito | 1 | `backend/app/industrial_store.py`, `backend/tests/alarms_escalate_split.py` | [#302](https://github.com/paulohspdev-cmyk/ProjetoGerador/pull/302) |
| `fix/rcg06-db-domain-sync-immediate` | `6f914d071655536069f23c1997c6cc5e5fa2d4ec` | Revisar | conflito | 2 | `backend/app/db.py`, `backend/app/domain_store.py` | [#301](https://github.com/paulohspdev-cmyk/ProjetoGerador/pull/301) |
| `fix/rcg09-cr02-form-provision-recovery` | `5eb1754ae98387663b0cf7cd8ab1235da28c3917` | Revisar | altera a main | 1 | `frontend/src/features/generators/GeneratorConnectionFields.tsx`, `frontend/src/features/generators/GeneratorEditDialog.tsx` | — |
| `fix/rcg09-cr05-fe-awaiting-pill` | `3d09e2be1900297a88a19a42b889a4089a887253` | Revisar | altera a main | 1 | `frontend/src/features/generators/StatusPill.tsx`, `frontend/src/features/generators/dse-alarm-display.ts` | — |
| `fix/rcg09-cr05-fe-awaiting-state` | `a2b487027e9f2f0979d82a7a8f603f2400c6c765` | Revisar | altera a main | 4 | `frontend/src/data/generators.ts`, `frontend/src/features/generators/PowerFlowCard.tsx` | — |
| `fix/rcg09-cr05-fe-awaiting-vertical` | `874cae31f1f6a5a3cd1c5183a38d1610bac81761` | Revisar | altera a main | 2 | `frontend/src/features/generators/PowerFlowCard.tsx`, `tests/fe-panel-vertical-regression.mjs` | — |
| `fix/rcg09-cr05-rapid-awaiting-first-sample` | `413015d8a847a9d72ff4629b900864d244687261` | Revisar | altera a main | 1 | `backend/app/rapid.py`, `backend/tests/audit_regressions.py` | — |
| `fix/rcg09-cr06-api-provision-grace` | `ded13661a32ab77b8e82492c5e35234566b7b9bc` | Revisar | altera a main | 1 | `backend/app/domain_routes.py`, `backend/tests/lifecycle_no_false_success.py` | [#433](https://github.com/paulohspdev-cmyk/ProjetoGerador/pull/433) |
| `fix/rcg09-f2-form-two-options` | `37bd3372dcf987b2fededa916d7f1a803b3c7f88` | Revisar | altera a main | 2 | `frontend/src/features/generators/GeneratorConnectionFields.tsx`, `frontend/src/features/generators/GeneratorEditDialog.tsx` | — |
| `fix/rcg09-f3-form-mains-question` | `90ac06d90e373aa4cb409125932ad6e0936a834f` | Revisar | altera a main | 3 | `frontend/src/features/generators/GeneratorConnectionFields.tsx`, `frontend/src/features/generators/GeneratorEditDialog.tsx` | — |
| `fix/rcg09-f4-compact-no-mains` | `538a78bc2c824d23e9a4e99ccb1132f7e9fdff2a` | Revisar | altera a main | 1 | `frontend/src/features/generators/CompactCard.tsx`, `tests/fe-rcg09-compact-mains.mjs` | — |
| `fix/rcg09-f4-detail-no-mains` | `8559e509661ae82f98ce9ad618d40fff9e3214e7` | Revisar | altera a main | 2 | `frontend/src/features/generators/detail/detail-readings.ts`, `frontend/src/features/generators/detail/generator-detail-model.ts` | — |
| `fix/rcg09-f4-list-no-mains` | `8dc59db36d25c4b0a11a90bdb886a80957193e90` | Revisar | altera a main | 1 | `frontend/src/features/generators/GeneratorTable.tsx`, `tests/fe-rcg09-list-mains.mjs` | — |
| `fix/rcg09-f4-vertical-no-mains-rows` | `b3d91f797897e327704d86886907b29b7670c084` | Revisar | altera a main | 1 | `frontend/src/features/generators/PowerFlowCard.tsx`, `tests/e2e/vertical-card-reference.spec.ts` | — |
| `fix/rcg09-f5-form-card-preview` | `8260606fa3c0bde627adaacaaee6586059fe403a` | Revisar | altera a main | 4 | `frontend/src/features/generators/GeneratorCardPreview.tsx`, `frontend/src/features/generators/GeneratorConnectionFields.tsx` | — |
| `fix/rcg09-f6-form-activation-progress` | `cd4e5cc3908ab03cfd29a1bcaf003007f3973528` | Revisar | altera a main | 6 | `frontend/src/features/generators/ActivationProgressPanel.tsx`, `frontend/src/features/generators/GeneratorCardPreview.tsx` | — |
| `fix/rcg09-f7-combinations` | `aed1a129195d1aaee224cb8babb2d1ec26f045c6` | Revisar | altera a main | 11 | `backend/app/main.py`, `backend/app/schemas.py` | — |
| `__ignore__` | `ffe8947796661380d7307744d6d6f5a42bc0d5bf` | Arquivar | altera a main | 101 | `.github/workflows/gateway-umbrella.yml`, `gateway-umbrella/README.md` | — |
| `audit/frontend-responsive-20260918` | `e6a3e1b8deeea0e4e31c6e125c49a62f9733c470` | Arquivar | conflito | 1 | `e2e/responsive.spec.ts` | — |
| `audit/generator-registration-20261014` | `54ac69fbf531edd429152fc1327f72c897d60968` | Arquivar | conflito | 1 | `docs/audit/REGISTRATION_AUDIT_2026-10-14.md`, `docs/audit/probes/registration-audit.spec.ts` | — |
| `audit/system-matrix-20261014` | `27caa91c21899ea67f96a4e409fb5bdad36c58ab` | Arquivar | conflito | 1 | `docs/audit/SYSTEM_AUDIT_2026-10-14.md`, `docs/audit/system-2026-10-14/api_inventory.json` | — |
| `audit/zero-baseline-governance` | `73f481dadc1bbed774024e85d074303004be40f3` | Arquivar | conflito | 13 | `.github/PULL_REQUEST_TEMPLATE.md`, `.github/copilot-instructions.md` | — |
| `chore/dse6120-promotion-finalize-20261002` | `3384d5ebc44f3f21707a5087c4b0a01f0866d7ed` | Arquivar | conflito | 5 | `controllers/catalog/DSE_COVERAGE_MATRIX.json`, `controllers/catalog/catalog-v1.json` | — |
| `docs/repository-organization-20261112` | `48470d110ffcd421c8951ec4fa8290996df32a5e` | Arquivar | conflito | 5 | `README.md`, `docs/governance/BRANCH_INVENTORY_2026-11-12.md` | — |
| `factory/generator-detail-scada-20260929` | `698677ce4f78eb4bbfaaa27674836f44d84b4bae` | Arquivar | conflito | 10 | `frontend/src/features/generators/GeneratorDetailScreen.tsx`, `frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx` | — |
| `feat/dse6120-catalog-pending-20261002` | `d341a50e4c422f5740894b0f06c81b8b66c4e551` | Arquivar | conflito | 2 | `controllers/catalog/DSE_COVERAGE_MATRIX.json`, `controllers/catalog/catalog-v1.json` | — |
| `feat/dse6120-pack-readonly-20261002` | `7f8c27bc8bb94a51298a2412db84610d8c133568` | Arquivar | conflito | 2 | `controllers/catalog/DSE_COVERAGE_MATRIX.json`, `controllers/catalog/catalog-v1.json` | — |
| `feat/g113-ignt-readonly-preflight` | `e3f20c7ad8979234f2fbbba2ace5123628160f8d` | Arquivar | altera a main | 1 | `controllers/lab/comap/ig-nt/g113-homologation-preflight.json`, `controllers/tools/ignt_preflight_readonly.py` | — |
| `feat/g132-intelicompact-pack` | `035845f07dcc43c271d175c18be789d878bae735` | Arquivar | conflito | 2 | `controllers/production/comap/intelicompact-nt/manifest.json`, `controllers/production/comap/intelicompact-nt/modbus/validated-map.txt` | — |
| `feat/gateway-umbrella-foundation` | `0555ae6db28407e7f7aee8cd4636a7acf1fcd633` | Arquivar | altera a main | 135 | `.github/workflows/gateway-source-bundle.yml`, `.github/workflows/gateway-umbrella.yml` | — |
| `feat/ig4-prod-start-stop-203-204` | `47514f52f6ccd04b5a5f4fcd6af4e323065ff188` | Arquivar | conflito | 1 | `backend/app/bridge.py`, `backend/app/bridge_runtime.py` | — |
| `feat/libera-catalogo-controladoras` | `e3eca53a33ed6bf3b30c1006354af8d0fe3ebbe3` | Arquivar | conflito | 2 | `backend/app/controller_library.py`, `backend/tests/domain_v3.py` | — |
| `feature/gen163-dse-start-4-8` | `20a68c2d0e146addcca708290a1564c63ffa305e` | Arquivar | conflito | 41 | `backend/app/bridge.py`, `backend/app/bridge_runtime.py` | — |
| `feature/generator-approved-modem-gate` | `9dc21d1739af800689559d64bcfe1f30510cc9a9` | Arquivar | conflito | 4 | `backend/app/main.py`, `backend/tests/domain_v3.py` | — |
| `feature/generator-selects-approved-modem` | `b41017ed439327a81c2e41e84ad8863b14f34254` | Arquivar | conflito | 2 | `frontend/src/features/generators/GeneratorConnectionFields.tsx`, `frontend/src/features/generators/GeneratorEquipmentFields.tsx` | — |
| `feature/modem-admission-api` | `c1bc654aab3d4f2bd6107089d19158c57f1cd8a5` | Arquivar | conflito | 4 | `backend/app/domain_routes.py`, `backend/app/extra_routes.py` | — |
| `feature/modem-admission-client` | `6d0b7af300b16d2f8611839cecbd5b8e31c62190` | Arquivar | conflito | 2 | `backend/app/domain_routes.py`, `backend/app/extra_routes.py` | — |
| `feature/modem-admission-ui` | `5266f5ba297c5313e809f4fbb344f68b9dc6fbd0` | Arquivar | conflito | 3 | `backend/app/domain_routes.py`, `backend/app/extra_routes.py` | — |
| `fix/auditoria-funcional-profissional` | `4967a84d7d79dee12f9125aed844b72a58177471` | Arquivar | conflito | 5 | `.github/workflows/ci.yml`, `backend/app/db.py` | — |
| `fix/auditoria-total-20260908` | `76a0787b20a811018599bd77b45c0cb24254eb4f` | Arquivar | conflito | 61 | `backend/app/control.py`, `backend/app/dse_control.py` | — |
| `fix/cards-vertical-grid-consistency` | `ff10a3a92efd388e5c9cccbc173258de73bfb3b1` | Arquivar | conflito | 2 | `src/components/generators/GeneratorsBoard.tsx`, `src/components/generators/powerflow-card-v2.css` | — |
| `fix/comandos-homologados-reconexao` | `6b6c8e7013e2abe6161d2aea0e1c2f9c5e04ea23` | Arquivar | conflito | 3 | `scripts/check-decision-ui.mjs`, `src/components/generators/GeneratorDetailScreen.tsx` | — |
| `fix/comap-mains-bus-topology` | `a9c5a646e4400b015047ad4a7318b3d006a671d2` | Arquivar | conflito | 2 | `backend/app/power_topology.py`, `backend/tests/power_topology.py` | — |
| `fix/compact-pointer-match-20261001` | `228a3966372b60f3758dd53fe96edfd9dfe20aeb` | Arquivar | conflito | 2 | `frontend/src/features/generators/CompactCard.tsx`, `frontend/src/features/generators/compact-card.css` | — |
| `fix/compact-pointer-visible-20261001b` | `fc85be820da148a0f990463dc038f5fb1fa4fdf7` | Arquivar | conflito | 2 | `frontend/src/features/generators/CompactCard.tsx`, `frontend/src/features/generators/compact-card.css` | — |
| `fix/deploy-backup-retention-20261002` | `6630b984b0ca0eb8794fabcedf2703382623b3f9` | Arquivar | conflito | 3 | `ops/deploy_release_v2.sh`, `ops/prune_deploy_backups.sh` | — |
| `fix/dse-gcb-controller-pack-20261001` | `aecbce8818d204c3ab6223bf78f30fa43449ed8b` | Arquivar | conflito | 2 | `controllers/production/dse/dse-gencomm-v1/manifest.json`, `controllers/production/dse/dse-gencomm-v1/modbus/source-registers.txt` | — |
| `fix/dse-gcb-feedback-20261001` | `9bdc7e2d3f584321e4c91e7d194ae52f206ec1b7` | Arquivar | conflito | 2 | `controllers/production/dse/dse-gencomm-v1/manifest.json`, `controllers/production/dse/dse-gencomm-v1/modbus/source-registers.txt` | — |
| `fix/dse-gcb-truth-20261002` | `44c0037df4a5c23be77206312be9c4487889ab87` | Arquivar | conflito | 2 | `frontend/src/features/generators/PowerFlowCard.tsx` | — |
| `fix/dse4520-gencomm-readonly` | `c8c4a8bdad8a4fc10b1ae4f2006237695ac124e3` | Arquivar | conflito | 2 | `controllers/production/dse/dse-gencomm-v1/manifest.json`, `scripts/check-controller-profiles.mjs` | — |
| `fix/dse6120-mkii-model-alias-20261002` | `344fda890a6efd2fe8cac432364fadb96fe92277` | Arquivar | conflito | 5 | `controllers/catalog/DSE_COVERAGE_MATRIX.json`, `controllers/catalog/catalog-v1.json` | — |
| `fix/generator-card-needles-20261001` | `e4326cff0c7b91e8733bdde4d4175c18972af4e4` | Arquivar | conflito | 4 | `frontend/src/features/generators/CompactCard.tsx`, `frontend/src/features/generators/RpmGauge.tsx` | — |
| `fix/generator-detail-layout-gauges-20261001` | `94a960cda0ed8a25e9177ec2ab5659025ba358b5` | Arquivar | conflito | 5 | `frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx`, `frontend/src/features/generators/detail/GeneratorDetailProfessionalPrimitives.tsx` | — |
| `fix/generator-detail-visible-pass-20261001` | `6b957456e274f343dd135e8709c83e5ebe18e838` | Arquivar | conflito | 6 | `frontend/src/features/generators/detail/GeneratorDetailProfessionalPrimitives.tsx`, `frontend/src/features/generators/detail/GeneratorDetailProfessionalTop.tsx` | — |
| `fix/generator-overview-cards` | `93b83c9aabf00b476ec2427001a1a6b5d02f7bc1` | Arquivar | conflito | 4 | `src/components/generators/GeneratorOverviewCard.tsx`, `src/components/generators/GeneratorsBoard.tsx` | — |
| `fix/modem-first-direct-vpn-20261002` | `c7e12dedb5a3c06ebcfa05c81aea356e21f58fc4` | Arquivar | conflito | 7 | `backend/app/main.py`, `backend/app/platform_store.py` | — |
| `fix/preserve-runtime-sockets` | `970ca956ff035b3a2a3b97d0e7c87e64849c53f3` | Arquivar | conflito | 4 | `.github/workflows/ci.yml`, `ops/systemd/rc-geradores-bridge.service` | — |
| `fix/remove-card-summary-metrics` | `3a5c39296299bbcef5b275e0bc0e685831015ae3` | Arquivar | conflito | 4 | `frontend/src/features/generators/PowerFlowCard.tsx`, `frontend/src/features/generators/vertical-card/VerticalTelemetrySections.tsx` | — |
| `fix/remover-inventario-controladoras` | `481207455ecdad1cc3e71d05eeef5c5020c27f1b` | Arquivar | conflito | 2 | `backend/app/controller_library.py`, `backend/tests/domain_v3.py` | — |
| `fix/shared-rpm-tapered-pointer-20261001` | `5b264ad2cd5ff82e06aec27b9a5f6c97316b96e0` | Arquivar | conflito | 2 | `frontend/src/features/generators/RpmGauge.tsx` | — |
| `fix/six-vertical-cards-header-logo` | `4c74510f129466b55da2264168e48e70631d58d3` | Arquivar | conflito | 2 | `src/components/generators/GeneratorsBoard.tsx`, `src/components/generators/generator-six-card.css` | — |
| `fix/start-stop-below-mode-buttons` | `4d4960e4f54793555373faafdfe96b733996f6a2` | Arquivar | conflito | 5 | `frontend/src/features/generators/PowerFlowCard.tsx`, `frontend/src/features/generators/vertical-card/VerticalControls.tsx` | — |
| `fix/vertical-dse-flow-gcb-20261001` | `17d5d6370786faf163938f54c2858463ba6da04b` | Arquivar | conflito | 3 | `frontend/src/features/generators/PowerFlowCard.tsx`, `frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx` | — |
| `fix/vertical-dse-pointer-gcb-20261001b` | `70e0d24ad0d965d619fa783ff2c7c44f5ea89a55` | Arquivar | conflito | 3 | `frontend/src/features/generators/PowerFlowCard.tsx`, `frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx` | — |
| `fix/vertical-gauge-color-flow-speed-20261001` | `0a9c6b1fcfcfaa66e6fd7c96351e88533bddfada` | Arquivar | conflito | 3 | `frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx`, `frontend/src/features/generators/vertical-card/vertical-reference-card.css` | — |
| `fix/vertical-kw-tapered-pointer-flow-20261001` | `6fc5143930ee3e86e07deed86f09a749cd4c101c` | Arquivar | conflito | 2 | `frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx`, `frontend/src/features/generators/vertical-card/vertical-reference-card.css` | — |
| `fix/vertical-reference-fit` | `f93cba616730650ec7f4803a634aa11da1b00933` | Arquivar | conflito | 2 | `e2e/vertical-card-reference.spec.ts`, `src/components/generators/GeneratorsBoard.tsx` | — |
| `fix/vm-frontend-build-deps` | `98bf876ac8c5e9a5014ad8bccce8af302ebf4fc4` | Arquivar | conflito | 2 | `.github/workflows/ci.yml`, `ops/install.sh` | — |
| `fix/vm-production-readiness` | `3fcc48dbd8323dee22fac5fbb0723b541900fbe0` | Arquivar | conflito | 21 | `.github/workflows/ci.yml`, `README.md` | — |
| `hotfix/api-polling-stability` | `5c05ff061806041b18a4aa1c0ea4fa575674a4b4` | Arquivar | conflito | 6 | `backend/app/controller_library.py`, `backend/app/rapid.py` | — |
| `hotfix/tv-4k-modem-stability` | `28f2b688777d07b1786d9ededd6d2e7b15633d90` | Arquivar | conflito | 9 | `backend/app/controller_library.py`, `backend/app/rapid.py` | — |
| `hotfix/tv-4k-modem-stability-v2` | `c75afdad5422994596bca57867b49f7546848bf5` | Arquivar | conflito | 8 | `backend/tests/control_multi_device.py`, `backend/tests/homologation.py` | — |
| `lab/ig4-command-homologation` | `13efb5cd17a3da915400d684d4e496b583e7c8df` | Arquivar | altera a main | 3 | `ops/ig4_homologate_stopped_stop.py`, `ops/ig4_homologation_probe.py` | — |
| `noop-temp` | `ffe8947796661380d7307744d6d6f5a42bc0d5bf` | Arquivar | altera a main | 101 | `.github/workflows/gateway-umbrella.yml`, `gateway-umbrella/README.md` | — |
| `ops/empty-fleet-baseline-2026-09-30` | `7eb3091aea063e3e84405de26188f141f28f8546` | Arquivar | conflito | 1 | `docs/governance/PROJECT_STATE.md` | — |
| `prod-hardening-v4` | `cec3133b303b0663fb1384508d61e0b403dff0bb` | Arquivar | conflito | 5 | `.github/workflows/ci.yml`, `.github/workflows/quality-security.yml` | — |
| `production/observed-2026-09-29` | `20a68c2d0e146addcca708290a1564c63ffa305e` | Arquivar | conflito | 41 | `backend/app/bridge.py`, `backend/app/bridge_runtime.py` | — |
| `refactor/frontend-architecture-10-10` | `232e8715427947d898d43229fe37aaa227fedd09` | Arquivar | conflito | 13 | `.github/workflows/quality-security.yml`, `components.json` | — |
| `refactor/gauge-compact-20261002` | `c0180d2f5814fa55f5633dcfeb2993f686193c03` | Arquivar | conflito | 2 | `frontend/src/features/generators/CompactCard.tsx`, `frontend/src/features/generators/GaugeNeedle.tsx` | — |
| `refactor/gauge-detail-20261002` | `c23315702223fecd5c4d29edd53dc5d448233836` | Arquivar | conflito | 2 | `frontend/src/features/generators/CompactCard.tsx`, `frontend/src/features/generators/GaugeNeedle.tsx` | — |
| `refactor/gauge-shared-core-20261002` | `d831095820146796437a1909b7de0ea01d9cd51c` | Arquivar | conflito | 2 | `frontend/src/features/generators/GaugeNeedle.tsx`, `frontend/src/features/generators/RpmGauge.tsx` | — |
| `refactor/gauge-vertical-20261002` | `231c0f285833b8be0eab3492ebafa6b148ce6ca9` | Arquivar | conflito | 2 | `frontend/src/features/generators/GaugeNeedle.tsx`, `frontend/src/features/generators/RpmGauge.tsx` | — |
| `refactor/shared-gauge-needle-cleanup-20261002` | `3f4e00113e571d498c213afaa76de19d08d364f5` | Arquivar | conflito | 2 | `frontend/src/features/generators/CompactCard.tsx`, `frontend/src/features/generators/GaugeNeedle.tsx` | — |
| `release/modem-first-production-2026-09-30` | `20a68c2d0e146addcca708290a1564c63ffa305e` | Arquivar | conflito | 41 | `backend/app/bridge.py`, `backend/app/bridge_runtime.py` | — |
| `audit/cleanup-20260919` | `556f5713c228e2e6b9252f5b354a584803776792` | Equivalente | conflito | 0 | `.github/workflows/ci.yml`, `.gitignore` | — |
| `audit/zero-evidence-2026-09-29` | `c354f68b19ab4252d4a9e8c2149425d5ef770467` | Equivalente | conflito | 0 | `docs/audit/AUDIT_ZERO_FINAL_2026-09-30.md`, `docs/audit/AUDIT_ZERO_MASTER.md` | — |
| `chore/fix-brace-expansion-audit` | `2369f6832ebd364a1feca0bec46a8d7d02cbd999` | Equivalente | conflito | 0 | `package-lock.json` | — |
| `feat/dse-controller-library` | `5c6ad4d35c1600dc05ebc473c5474f3f7e9e2573` | Equivalente | conflito | 0 | `controllers/lab/dse/README.md`, `controllers/lab/dse/dse8610-mkii/manifest.json` | — |
| `feat/generator-fullscreen-auto-rotate` | `d85b48249f42a3489b0c77b7e304718ff78ecaee` | Equivalente | conflito | 0 | `frontend/src/features/generators/GeneratorsBoard.tsx` | — |
| `feat/ig4-prod-bridge` | `ef6bb4af39f4ba8504ae9649ab48cdd90fbc0291` | Equivalente | conflito | 0 | `backend/app/bridge.py`, `backend/app/bridge_runtime.py` | — |
| `feat/ig4-prod-capabilities` | `9d55501f1d390465d74c020cd68048fa3e9a8ac3` | Equivalente | conflito | 0 | `backend/app/bridge.py`, `backend/app/bridge_runtime.py` | — |
| `feat/ig4-prod-control` | `30dda0ae516ab5d800a4a3d6306d3dacfbe96817` | Equivalente | conflito | 0 | `backend/app/bridge.py`, `backend/app/bridge_runtime.py` | — |
| `feat/ig4-prod-policy` | `3a999423c5ad1a670cfdaa3b5fd8e6b39541e4bb` | Equivalente | sem efeito | 0 | `backend/app/ig4_prod.py` | — |
| `feature/modem-admission-store` | `48559e119a9b823b56e4513a35e85666f5c324cb` | Equivalente | conflito | 0 | `backend/app/platform_store.py`, `backend/tests/domain_v3.py` | — |
| `fix/card-bars-responsive` | `2a2db90b6cfe0641ed626673899aad5d612c1e48` | Equivalente | conflito | 0 | `scripts/check-decision-ui.mjs`, `src/components/generators/GeneratorsBoard.tsx` | — |
| `fix/card-original-size` | `bb0cfe6503f355aa13e9b7368d6304bd599aad0f` | Equivalente | conflito | 0 | `scripts/check-decision-ui.mjs`, `src/components/generators/GeneratorsBoard.tsx` | — |
| `fix/card-zero-fallback-and-density` | `5d9ce6e32b068277dcad73dded9f9f28df820fb5` | Equivalente | conflito | 0 | `src/components/generators/generator-six-card.css` | — |
| `fix/cards-operational-truth` | `5156a027ea4e4b444c1c63b0c0378574e9a27b15` | Equivalente | conflito | 0 | `e2e/responsive.spec.ts`, `e2e/vertical-card-reference.spec.ts` | — |
| `fix/compact-kw-tapered-pointer-20261001` | `4db305ef62c10519eaabfe444dc57673fcc70b8c` | Equivalente | conflito | 0 | `frontend/src/features/generators/CompactCard.tsx` | — |
| `fix/compact-old-pointer-20261001` | `96fa4f5753e89412ef59846459a2c06aad1e32da` | Equivalente | conflito | 0 | `frontend/src/features/generators/CompactCard.tsx` | — |
| `fix/control-row-two-lines` | `7859cf5237fad1526ba3053c36db4b5ba5bd6209` | Equivalente | conflito | 0 | `frontend/src/features/generators/vertical-card/vertical-reference-card.css` | — |
| `fix/controller-packs-audit` | `76ca7f2766d94dc210746ae5f0358d2d59bdb455` | Equivalente | conflito | 0 | `controllers/lab/comap/amf-09/manifest.json`, `controllers/lab/comap/amf-09/modbus/source-export.txt` | — |
| `fix/detail-kw-gauge-fallback-20261001` | `5c74b3246038c2e9053244c9cbc8dcd5d6a41f85` | Equivalente | sem efeito | 0 | `frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx` | — |
| `fix/detail-old-pointer-20261001` | `8648ff07ba0ad1392b7056216f92d30b9a5e5ed8` | Equivalente | conflito | 0 | `frontend/src/features/generators/detail/GeneratorDetailProfessionalPrimitives.tsx` | — |
| `fix/detail-tapered-pointer-20261001` | `f76479baddfef5cc204a4d4591197b81b2d70475` | Equivalente | conflito | 0 | `frontend/src/features/generators/detail/GeneratorDetailProfessionalPrimitives.tsx` | — |
| `fix/dse-gcb-rapid-template-20261001` | `2d401a1cd4abbce145f38ee916fa23e4e10f4c2d` | Equivalente | altera a main | 0 | `rapid/templates/DrvModbus_RC_DSE_GenComm_Core.xml` | — |
| `fix/dse-remove-rapid-led-feedback-20261001` | `b60b2b7d5b334adbda92d47e9432c634da5c8b7e` | Equivalente | sem efeito | 0 | `rapid/templates/DrvModbus_RC_DSE_GenComm_Core.xml` | — |
| `fix/gauge-needle-unified-20261002` | `f1dd75d16c388c7e149f0d8074febdd02031edc3` | Equivalente | sem efeito | 0 | `frontend/src/features/generators/CompactCard.tsx`, `frontend/src/features/generators/GaugeNeedle.tsx` | — |
| `fix/generator-compact-kw-needle-20261001` | `4753b2f57b2134532b85aec235d90b6fa1a2db29` | Equivalente | conflito | 0 | `frontend/src/features/generators/CompactCard.tsx` | — |
| `fix/generator-rpm-needle-20261001` | `802dde55a44bc1b7d855b578ef97790585821ca3` | Equivalente | conflito | 0 | `frontend/src/features/generators/RpmGauge.tsx` | — |
| `fix/generator-vertical-kw-needle-20261001` | `41a08173d5268d4235659c2adc363f23b4b23988` | Equivalente | conflito | 0 | `frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx` | — |
| `fix/hide-mains-history-genset-only` | `8768037ec3b97f638e2d94e00d4fb71bc2bb8053` | Equivalente | sem efeito | 0 | `frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx` | — |
| `fix/hide-mains-history-genset-only-v2` | `709c1e1e109aa70a3b825ba5f9387695f04bc4ce` | Equivalente | sem efeito | 0 | `frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx` | — |
| `fix/ig4-fuel-capacity-truth` | `f311ad9d219159655a45bbabe9dd69895974c775` | Equivalente | conflito | 0 | `controllers/production/comap/ig4-200/manifest.json`, `scripts/check-controller-profiles.mjs` | — |
| `fix/ig4-stop-operational-breaker-states` | `22eaa69410a2e1419a7e9fa7a8b3a3b40f18fe18` | Equivalente | sem efeito | 0 | `backend/app/bridge.py` | — |
| `fix/lab-controller-onboarding` | `be3427e075a778f60398c94332b36c7267d9ae8e` | Equivalente | conflito | 0 | `backend/app/controller_library.py`, `backend/tests/domain_v3.py` | — |
| `fix/modem-first-frontend-api-20261002` | `f60592d4d2182129ac417f0d8de951d053edf760` | Equivalente | sem efeito | 0 | `backend/app/main.py`, `frontend/src/lib/api.ts` | — |
| `fix/modem-first-frontend-ui-20261002` | `085e352e51d7d8e8d7886c89cb00331e3ddf369d` | Equivalente | sem efeito | 0 | `backend/app/main.py`, `frontend/src/features/generators/GeneratorConnectionFields.tsx` | — |
| `fix/rapid-pack-binding-release-gate-20261002` | `35fcab5d2f272e6e7f857d87f09edfa1fba43f90` | Equivalente | sem efeito | 0 | `ops/vm-smoke.sh` | — |
| `fix/rcg06-be-asset-sync` | `87e18628a08cde92cf151c9c8b27f271d1e34325` | Equivalente | sem efeito | 0 | — | — |
| `fix/remove-dead-dse-fc16-runtime-20261002` | `b48bcc7b4aa8ff611e0250566f6df9477431ff8d` | Equivalente | sem efeito | 0 | `backend/app/dse_control.py`, `controllers/homologation/controller_readonly_homologation_probe.py` | — |
| `fix/restore-zip-ui` | `b9604c358a8a0ad9f7f4ff9bd44c71c1b031c8ac` | Equivalente | conflito | 0 | `src/components/generators/PowerFlowCard.tsx` | — |
| `fix/shared-rpm-old-pointer-20261001` | `9dcd0a9dec66c0529a13b11581c115f29062e1bb` | Equivalente | conflito | 0 | `frontend/src/features/generators/RpmGauge.tsx` | — |
| `fix/shared-rpm-pointer-20261001` | `dbe7e1e3e4b28b32d72140a651355acfb305fb50` | Equivalente | conflito | 0 | `frontend/src/features/generators/RpmGauge.tsx` | — |
| `fix/vertical-kw-size-old-pointer-20261001` | `3df391484a71eb22df9bc3877e659e843b01c700` | Equivalente | conflito | 0 | `frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx` | — |
| `backup/main-before-ci-security-fixes-20261112` | `ab39aba32da77cd559ad9fd6d29d0cad058561ca` | Integrada | ancestral | 0 | — | — |
| `backup/main-pre-vm-sync-20260910` | `3470cd9271acc7df620dc0d2ffe512d17d067c78` | Integrada | ancestral | 0 | — | — |
| `backup/vm-installed-c6a48bc-20260901` | `c6a48bc8b96dacf6bd6fae3c9a1d6d51f496023b` | Integrada | ancestral | 0 | — | — |
| `checkpoint/pre-complete-system-20260828` | `d3156d550443c2edb4071f541d2f7aeb1548f0f3` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-auth-dead` | `2fa06e8ca62d7f6a6aca887db1a3ff3973c384b8` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-backend-dead` | `d3456bdffc52bef7fad6f6645aedec8a5142582e` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-database-dead` | `e2b03027aace930d598bc3e22b4d7304d5863236` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-detail-dead` | `df63e88d391427b878ac13ca9005d59d5e684b33` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-generators-dead` | `a7beed2461a712a046714f882224c0b4b06bb200` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-identity-fields-dead` | `283e843d36cc8551fa369b0ba0b15e0ece1654a7` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-lib-dead` | `3dec794001341edd6912fae8590916c4649d4016` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-scada-dead` | `9cf1336d337a8b47b0830b3e39c67db72790d7d4` | Integrada | ancestral | 0 | — | — |
| `chore/rcg08-f09-theme-dead` | `5ed9766adba6abb3cea8fa9af40d1f5100246243` | Integrada | ancestral | 0 | — | — |
| `ci/rcg07-guard-dse-window` | `c6c780ecc0023219f757133672d7d21f46840c16` | Integrada | ancestral | 0 | — | — |
| `docs/dedicated-release-validation-20261011` | `a41dbc94260e04c7fedc4bbbe3b3c572218263d9` | Integrada | ancestral | 0 | — | — |
| `docs/deif-agc150-readonly-homologation-20261112` | `d4bfcf61be6ec1850ec636e0a016513c7eb74f76` | Integrada | ancestral | 0 | — | — |
| `docs/fab0139-agc150-homologation-status` | `14ff83b5d0ffba22776be19581456b825215228a` | Integrada | ancestral | 0 | — | — |
| `docs/legacy-audits-triage-20261112` | `a38836b6d4bbc818b0b6657cf74746fc27100878` | Integrada | ancestral | 0 | — | — |
| `docs/production-release-evidence-20261011` | `e15fea81e7d75c4111c1b93ec28ed5e88a16a42d` | Integrada | ancestral | 0 | — | — |
| `docs/repository-final-status-20261112` | `f14785bd769a1d6585e652122ebf00960911014b` | Integrada | ancestral | 0 | — | — |
| `export/frontend-isolado-20260908` | `3470cd9271acc7df620dc0d2ffe512d17d067c78` | Integrada | ancestral | 0 | — | — |
| `factory/auditoria-producao` | `903716ec7463bee84a54856cdd27b94e78531fe4` | Integrada | ancestral | 0 | — | — |
| `feat/deif-agc150-catalog-20261105` | `16c9c12728da2209c629a06dd73486d415c28f23` | Integrada | ancestral | 0 | — | — |
| `feat/deif-agc150-probe-readonly-20261112` | `91774dfd6ea282c6d5a542e9065547eee03db11f` | Integrada | ancestral | 0 | — | — |
| `feat/fab0139-catalog-agc150-read-only` | `8ce53bd9db4f01a074ae6e3ee9942054c9cb5f9d` | Integrada | ancestral | 0 | — | — |
| `feat/fab0139-deif-agc150-pack-read-only` | `04288bbd43c8d0e17ccdd40886a97855d1fc0a0a` | Integrada | ancestral | 0 | — | — |
| `feat/rapid-inventory-readonly-audit-20261113` | `c9235210066f9f20a669aa76846801c963ec0e23` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-cli-generator-provision` | `7e56be26cac084d6b0a80fee70bd3182f852bdaf` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-cli-generator-remap` | `d9e13d9ff9a676371c82f134bc305ef929376690` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-dse-alarm-backend` | `62abc0ea4341554edca2529f5c8af1f25c900706` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-dse-alarm-fe-detail` | `22b89620346153d99f72216b579790d5005365de` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-dse-alarm-fe-list` | `7ba75ead4da8f88a0bf9f53d237bcc99ac19e9f8` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-dse-alarm-fe-scada` | `7c19e00c0f612b5bf68c7f2303df285fd467da68` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-dse-alarm-fe-semantics` | `bbeda4e7c220261cc73151f3d87a417d663ea130` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-dse-alarm-fe-shared` | `ae20b528f4a515cb75ef828d19b72af6aac7e5e2` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-dse-alarm-fe-vertical` | `69f310d386b60ff35d67429e885eea78f2b4e32b` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-panel-fe-detail` | `bb9ce6006f5a554603264b180bfeb32ff9b1bccd` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-panel-fe-list` | `4d91ea3f4e15b3f336f8a54454e3b6ba6f2f30ef` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-panel-fe-scada` | `0a1e083029a1569f52218a6980a4ac4d8200e6d3` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-panel-fe-semantics` | `8de11b0c815490124dfd0bf26a7fae4698479537` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-panel-fe-shared` | `5be96a84b2db567328d058addef8376ca403d252` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-panel-fe-vertical` | `905fcc73e42ad99c352919028636039ecf1b0069` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-panel-guardrail` | `3c6470e3f78157ff66a667d2bfa72628993bee9a` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-rapid-archive-retention` | `92141d21270d4e5334dbf9318c8739e546ea6d2d` | Integrada | ancestral | 0 | — | — |
| `feat/rcg07-remove-orphan-rapid-line` | `6df2676e111005453993b7106395fee647178f12` | Integrada | ancestral | 0 | — | — |
| `fix/api-bearer-empty-header-20261112` | `656b7c88caaeca0df52ffd254e5943b950fb6b22` | Integrada | ancestral | 0 | — | — |
| `fix/automacao-ui-20261113` | `1ffdcf801f924f4c21b00dca134dcf3d48caf4aa` | Integrada | ancestral | 0 | — | — |
| `fix/backend-bridge-traffic-readonly-store-20261113` | `958070d3f50e25bc32db488268608eaa21b71545` | Integrada | ancestral | 0 | — | — |
| `fix/backend-diagnostics-readonly-20261113` | `1b43cb8a41a81c8353484401b6ca74b830c9bf57` | Integrada | ancestral | 0 | — | — |
| `fix/board-layout-boundary-20261112` | `ed16a17e7ff806c151fd64792c50785af2aff7b9` | Integrada | ancestral | 0 | — | — |
| `fix/bridge-command-concurrency-20261011` | `d9d2c210ef438eb9654d7aacb6799ca13ea80fc8` | Integrada | ancestral | 0 | — | — |
| `fix/ci-source-security-gates-20261011` | `bfa9b88eb9444d5553d6fbf266742d48d2ac1e6c` | Integrada | ancestral | 0 | — | — |
| `fix/command-api-confirmation-20261011` | `a16ce1b5b8f5915bcb7763c643c3355bdb4da5d6` | Integrada | ancestral | 0 | — | — |
| `fix/comunicacao-admissao-backend-20261113` | `5458401247ec28ec5cfea3013acb4559b29cb606` | Integrada | ancestral | 0 | — | — |
| `fix/comunicacao-admissao-persistencia-20261113` | `c94404bce35c51616f04dd9bb5fb05bb3e01c9f0` | Integrada | ancestral | 0 | — | — |
| `fix/comunicacao-interface-20261113` | `a00ec121c1e7d8d01b8db385096580dd18c368b0` | Integrada | ancestral | 0 | — | — |
| `fix/controller-validator-document-evidence-20261112` | `4ca2542fb620073046532378b7d026d646b41f4b` | Integrada | ancestral | 0 | — | — |
| `fix/energia-cinco-telas-20261113` | `ace24e931dde3a62bbdf36f9a2d564dd23fa9dc8` | Integrada | ancestral | 0 | — | — |
| `fix/fab0139-rapid-unknown-mode` | `787cf557acbfdaad32f88850a3b650068e2048f5` | Integrada | ancestral | 0 | — | — |
| `fix/frontend-command-timeout-20261011` | `0729c3d52062c769d8af636620df3259556724c3` | Integrada | ancestral | 0 | — | — |
| `fix/generator-crud-input-lifecycle-20261113` | `c1a07529d52a9089c3ad2cdaacd181ca310ff39c` | Integrada | ancestral | 0 | — | — |
| `fix/generator-edit-admin-controls-20261113` | `2494e5b0b3b1ba0e5e2e8773ad223eb39782db7f` | Integrada | ancestral | 0 | — | — |
| `fix/generator-enabled-persistence-guard-20261113` | `acb67b91b41b43c038d5186f18282a660cf37b54` | Integrada | ancestral | 0 | — | — |
| `fix/gestao-clientes-unidades-20261113` | `004dd5891e4dd7439339aa9da29cba3c10e2b7a9` | Integrada | ancestral | 0 | — | — |
| `fix/ig200-physical-feedback-20261011` | `c1e94a1eca5f6d15b7924afa6cae940b3cd9ed86` | Integrada | ancestral | 0 | — | — |
| `fix/manutencao-sete-telas-20261113` | `676e0b508afff8eac5d5dc3becf248c79f9951d9` | Integrada | ancestral | 0 | — | — |
| `fix/operacao-cadastro-gerador-20261113` | `d886df7b95482fe35c62b90b1688981f73509861` | Integrada | ancestral | 0 | — | — |
| `fix/operacao-filtros-geradores-20261113` | `a9bc2bf7f8971cecf6ec2e9d8e329bba31a82d75` | Integrada | ancestral | 0 | — | — |
| `fix/operacao-status-confiavel-20261113` | `f079f0eae3cfbfcce0f9f57a2a7696c9f35db4a4` | Integrada | ancestral | 0 | — | — |
| `fix/ops-bootstrap-rbac-20261011` | `5f10e3d07394f07088c3d857ec76e8a3803c36a7` | Integrada | ancestral | 0 | — | — |
| `fix/rapid-unavailable-freshness-20261011` | `1d310c581f5a95a6f2ed7e98bf590d026f08818b` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-be-api-convoy` | `1bd60852aeea67eb0b44a414f061a23f617ea539` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-be-bridge-stop` | `36e5ccb7f637e57e8b5234158b4ee8c36d17b75b` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-be-cmd-budget` | `1c90b984454cc2221b71a14b2f424501b042d613` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-be-cmd-guards` | `2fd66e3dc1078287320b80c20e09a7059c97c533` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-be-cmd-timeout` | `a8803c1128a10c1e4e84c063aa9b034f515fb58d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-be-ibcom-cpu` | `a8f04f90cf7418517bc4a6d8b87b08592c38e0e1` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-be-rtu-session` | `ba725e5030c9b2fe94365fecdacc2f0e963d27d1` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-be-tag-guard` | `6866a2bc461808091f475dd3ac4277b4e0497b36` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-db-alarms-fence` | `e74a16e6190d77159e4e71d85992ad4d1b0664eb` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-alarms-hook` | `734a69030796fa1c068809eeff0ba4c6366fded4` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-alarms-screen` | `0088e64f543bbabdbc049e130a706b8d40a0b79f` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-card-alarms-err` | `d3cd7a62b0228252817792d0a94587f6ab0b55f8` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-cmd-card` | `198b8af81c54d47084a684d4c1fd7c868b11006c` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-cmd-detail` | `9925e9fa2eb1a5774e752799fcdc69cd470472e3` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-deps` | `00060a6c139175618b02ff9e6bb8b02c865e5ba3` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-http-client` | `3eef066efc77232ab9d2122813a142b52d834ba5` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-inprog-api` | `772704ae6f04919a50c24a7fa211092e6b2112c5` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-inprog-card` | `0de28bf00d0abf084f4a2e4fbf6ae29af0ab224b` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-inprog-detail` | `114e706c2b41d04896f2b30249012185a56abe1d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-offline-nd` | `d7121b309074d19232526481eb2ce14234d94677` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-poll-generators` | `16c63a9c01a435815021702b8ecca97dfabcf11d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-poll-scada` | `b6ee226feeba9ad9aea83ff7811d99c93acbef23` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-scada-coherence` | `650f1db55b7b759b057168c526cb01356f39185d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-scada-fixes` | `36db4286fef0ad1128bf24a081baee6636d9cdb7` | Integrada | ancestral | 0 | — | — |
| `fix/rcg06-fe-server-ssr` | `c1e49d6921161477c3ba602f4265e2781437a1be` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-backup-rapid-config` | `035448376c3900b462940d2ecfdb3055c0f14e94` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-basebox-suspend-async` | `849f56f775a79feb8675c831e5847feaab708750` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-admissao-residuo` | `4387d0478df5250563f1571c6c482f5886c1b777` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-allowlist-production` | `ec248bfcfee855657129e91ad15b6818073b37ff` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-audit-off-loop` | `cc78becf403bf6ab673671cf8525b081ba157cda` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-cache-pack` | `19273d50b0c1679295bab94e56bc0d10e3fed41d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-discard-log` | `9dc2f575f6f7b244abe3c5dd7ab9c35d269c233d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-env-floats` | `43ffe66969cecbd1f76af6395c5e82215809a128` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-etimedout` | `d44aa2bf32510f828507021c35fe094d7b726baa` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-final` | `eca256884da88af2c9033a5c663769dda2880868` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-persistence-close` | `085fc3ae80488c28efad3b9c04a74b99ea286cc1` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-persistencia-comandos` | `809f40b6e29e2bfc1c862fb4fb252daf4a3e63b2` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-bridge-stale-session-takeover` | `a73d7eba9e7d0b22b37e9146b52be8cf53b435be` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-ci-orphans` | `159ef25635b187a9db18e872c49c46b78148d847` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-comandos-estados-api` | `a9d0b7fa1c156087d2e5fe18fbfc9a0b28ddf101` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-comandos-estados-bridge` | `503c12f8a046b1e874c78ba01977ab3b4f768b1c` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-comandos-estados-rotas` | `fdbce254673164f840d37ed36742a09af7596141` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-comandos-gate-homologacao` | `fe53a2e8bcb3631a3751da2bb455f43d86316ded` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-comandos-regra-pack` | `c09ccff488840951c0b8a290393efca7856396c2` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-db-generator-cas` | `fef70f05070e5c0ccda0f908e18049018494d543` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-deploy-backup-root-only` | `2dc61c417b2f924a752e0bc1eb4fbd595a1a9ba5` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-deploy-safety` | `78a2006e274b127b596a068035404597b2a197d7` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-generator-patch-modem` | `7d786b6f05b8f06bc484ac01dd7c14e7b94cf5c2` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-ibcom-bomba-api` | `435872bbb5fc643b32ea2ef2fe04b8650d94f9bb` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-ibcom-produtor` | `17a4058af904c1d36c6028c42280c13f3f941fac` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-ibcom-pump-env` | `f972fb9a8446a84db0b3e80203f830b444554491` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-install-download-hashes` | `8006573f9f43eedef9835a15b6670bb91aea4b67` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-lifecycle-no-false-success` | `9ef28878699edb0e0795c73020747e873b642e6d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-login-reserve` | `5fa7fdd4a842a9d3317f0b6556f989836cef35b2` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-metrics-chave-segmento` | `73e3b120096896e2b1135d53eba7f4f235669bba` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-panel-be-localtime` | `d0b8b05c5e258dcaffefb365e4274f71fe1d028d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-panel-be-rapid-lines` | `ee8da958cfadf96530f96be617b9c606fc6bed86` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-panel-fe-timezone` | `dd81006d406ebc2225dedd40aaca0aa74fdbaab1` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-panel-fe-timezone-lib` | `8b6e159f1ea226d99c7f630adab4276cd2cf7844` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-product-env-floats` | `e05ded6c19eab410969e9a25c52c320f3b4bb576` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-provision-sigterm-rollback` | `b6c721da2e81cffb2e988bdb32695fc1d8ff9643` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-provision-terminate-grace` | `9375d2395c9bc485d68495b6af090c9f37b80b8e` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-provision-unit-stop-timeout` | `d107eff674103eec2ea09dadb75c0f49726e675a` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-r-rapid-orfao` | `7c66d8656b11858b78be3343c02f7cc7480e5947` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-r-rapid-overlay` | `9fcaa66bd65db52d2230179efec2beb568c2fed3` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-r-rapid-provisao` | `34c60af1e1a5b8a0a147063db3ff065a2bbf03e4` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-r-snapshot-db` | `7f501cd4d6ff2d77bfd91adc89528ee6c8205dd0` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-r-topologia-cache` | `9936e72f7d85e0161f2674ce0e411d7c43ec50f7` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-rapid-deprovision-sigterm` | `2cfd68609579fd9fed01336559433a57c3bd73e2` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-rapid-dse-batch-window` | `0f4caa4ebf374a330fad81d78d750dbee4a3e8db` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-rapid-env-floats` | `159a50bc7b97a42acbf1667af0dafdf856319ddc` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-rapid-mutation-perm` | `7c8f65f2a908f942bb03176f64fb4411348dd993` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-rapid-network-noop` | `6d192b1e4ea2abcbe233b256e1a09552627cf65e` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-rapid-secrets-rotation` | `6e8603e8157c5d39a5ede5c1940b6d77b0cc6056` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-remove-2fa` | `92918d7f3804e82c176f24318a176fadfadb9671` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-restore-stop-rollback` | `e6aaeec7ecfd3d13b73019e1a3a9e070ac8de23d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-servico-deploy-restart-graph` | `ca5f46d31b34f0f136ca8a021e39b7eda5b53c49` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-servico-metricas-contrato` | `6fe4ac2c556e9e97e17ba08176d4a185a64194e2` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-servico-runbook` | `7e7ff9b924b7ea63cb9d1264f9251b695a2a90c2` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-servico-unattended-proposta` | `ea14db1bd464b50a438964a900e1870d2c7a93eb` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-servico-unit-notify` | `c84f2061cdeefef21300d6b9332aae7863bdc388` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-servico-unit-systemd` | `0f2d986fa9618407bb7aa686009f20c5fafa6075` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-set-env-quoting` | `07d3500e74e8f65445a9a20eb958671c21b0e719` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-sim-bridge-simulator` | `e981f6634d8452d6b8fee468dace2e9072a83112` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-traffic-bridge-down` | `34eb83a760cb6d854125e8b467ec252ab431bb8e` | Integrada | ancestral | 0 | — | — |
| `fix/rcg07-transport-worst-case` | `76f6fa66697c1ac718bcd9e22ef327c3385bb743` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f05-ig200-sentinel` | `81d054d03018710d8e75cabe24512971101cb4cc` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f06-alarms-nd` | `a198706018b0c6fcae8a47b7a5422c76356c26a2` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f06-alarms-nd-fe` | `115df592e18f4cffaba075fa8dc93394c73f5fad` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f06-alarms-nd-fe-semantics` | `05d5c8d36469eecf459dd3ceb2f2b3e8398eb784` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f06-alarms-nd-fe-vertical` | `7949a12b868fc73e87318d5695dc9b286c337b3c` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f06-detail-unknown-not-ok` | `62af9619545bbdbc63fa6fda19e5a1bb1c52b07d` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f06-maintenance-unknown` | `0cd6604967fc160257f1d536fb1984299f333808` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f07-card-command-gate` | `533c3217d6db91c18c5934b9c35a1a34c4caf01f` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f08-layout-brand` | `2602074b09e9ea04e8ff2c9b094f5d4db2a9d16e` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f08-layout-brand-font-fallback` | `c168d927138696174fdd85c4bbe9a7f925f9308c` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f08-scada-work-labels` | `4e7deb4d7a89d9672cbf902d7f9c7ba52641ab44` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f08-theme-toast` | `6fce037d367b1767574d3d8c644d8a9264e3e474` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f09-guardrail-lab` | `c57d3c49a1499c5394a3051cf7aeede8d519ca0f` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f10-ibcom-status-isolation` | `2253b4bc5c64731f0744b7400a2a413ed4f8767b` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f11-webhook-url-redaction` | `6e756e50c2770aeeef37e0cd6c2d4a62759e9018` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f129-dse-stale-rows` | `e7fe3eec77834c646f56159a0c633270302de261` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-f129-scada-alarm-reason` | `4cadf79dfbbcebca5b9eac743197ee17a9ff0d0f` | Integrada | ancestral | 0 | — | — |
| `fix/rcg08-test-ibcom-status-isolation` | `19686649305f5e81ad0cb8ed4b9d41e722b4ae08` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-cr01-api-device-num` | `198e10f3d380c49561f9913f7f58f748dae4683f` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-cr01-form-no-device-num` | `28ccab2e5ac91493e0b86a629bc67ff1bcc69a46` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-cr02-api-auto-provision` | `30a407d58e90277ecca06e1a15382624ec238c19` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-cr02-api-follow-operation` | `ca0fc0df48c8e0ea14c8d82c7ac342b48c4d40c0` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-cr02-db-active-operation` | `221296bdab32f3e0463c49098251c5af5d342a6b` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-cr03-api-connection-refusal` | `bcc5a8c9075ed974234e4744b50f8f1c8b07a612` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-cr03-db-write-guard` | `0137935c51bbdb3c1000f2aed40821dbdc5c7a6f` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-cr04-api-controller-type` | `592739dcdc4869907fa94f62beda01a54d58635f` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-f2-api-direct-ip-no-modem` | `b440f64b444f39f66f6de32ff066d727b24f4e49` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-fab0133-api-rename-tag` | `41bf62f49c98c85036fc0191aa4edbde94b9babd` | Integrada | ancestral | 0 | — | — |
| `fix/rcg09-fab0133-db-rename-tag` | `49be354b71bb96dd2596f8a78dde0136f17949cd` | Integrada | ancestral | 0 | — | — |
| `fix/register-generator-explicit-confirm-20261112` | `873b1db949ccd5424411c153450093432ab29e08` | Integrada | ancestral | 0 | — | — |
| `fix/router-error-props-20261112` | `5fd26e0af8502e70c924eed4d0d6bfaf600109d1` | Integrada | ancestral | 0 | — | — |
| `fix/rtu-recovery-read-function` | `2db26ae00ceebc0316d69f4288760fe2acd379eb` | Integrada | ancestral | 0 | — | — |
| `fix/sistema-auditoria-ui-20261113` | `412156740530a546b66ff43852a263abd55a81d6` | Integrada | ancestral | 0 | — | — |
| `fix/vertical-truth-feedback-20261011` | `a0f77d046d3693ea1db8be6e37253250adabb77b` | Integrada | ancestral | 0 | — | — |
| `perf/rcg08-f10-api-gzip` | `51346124588ee1a536242055068872a1b5913258` | Integrada | ancestral | 0 | — | — |
| `refactor/vertical-board-layout-20261112` | `cc247a9f9e30f015cfe07bc72d027e9f7a4ece34` | Integrada | ancestral | 0 | — | — |
| `release/ig4-200-readonly-20260901` | `753f249454ec5eb0550283d955380ef410e744cb` | Integrada | ancestral | 0 | — | — |
| `release/production-2026-09-02` | `7ccd961db48549e7f4bbbd7c244a80fcadd961b0` | Integrada | ancestral | 0 | — | — |
| `release/production-2026-09-02-card-layout` | `025cabae7a5c83759e153eb09a4a1d85b87ae3d9` | Integrada | ancestral | 0 | — | — |
| `release/production-2026-09-02-card-ui` | `7b7ed84e4fbfc202d1314b71dc8808a99b025c5e` | Integrada | ancestral | 0 | — | — |
| `release/production-2026-09-02-control` | `4ea1209d7ad3b29072b13be1a253fa7e63f7cdb9` | Integrada | ancestral | 0 | — | — |
| `release/stabilizacao-scada-20260901` | `9881e88d669e4e550d41eddb842c571bbdd5ce0d` | Integrada | ancestral | 0 | — | — |
| `security/dependency-patches-20261112` | `8afbbef63e2e292e3da987e61cf2a55b9cd890e9` | Integrada | ancestral | 0 | — | — |
| `security/fix-eslint-minimatch-moderate-20261112` | `1ecbb64e7dcddd516cef44fa532f0249db428b7f` | Integrada | ancestral | 0 | — | — |
| `test/rcg08-e2e-fixture-comm-proof` | `69844b20dba8482c2e040ce8ffe79fa7d491dc59` | Integrada | ancestral | 0 | — | — |
| `test/rcg08-f05-ibcom-absent-not-zero` | `486a62a73a7a54508801d81fc1aecd5e4e50256f` | Integrada | ancestral | 0 | — | — |
| `test/rcg08-f08-layout-brand-font-names` | `11a433d88690ebb7f31ed5fe8e5562304a6d2995` | Integrada | ancestral | 0 | — | — |
| `test/rcg08-f08-layout-legibility` | `53868f0116469ef10b699fcff7911bb2e04566e3` | Integrada | ancestral | 0 | — | — |
| `test/rcg09-cli-heartbeat-wait` | `d7360422be8edf821032f8e865e41d2697ca6e89` | Integrada | ancestral | 0 | — | — |
| `test/rcg09-cr01-e2e-no-device-num` | `d60afd20c410fd67e91d455804f5e438a94c3fca` | Integrada | ancestral | 0 | — | — |
| `feat/dse6120-catalog-final-20261002` | `f0c10484b5f69109447552533eafd88ee6b59252` | Sem efeito | sem efeito | 4 | `controllers/catalog/DSE_COVERAGE_MATRIX.json`, `controllers/catalog/catalog-v1.json` | — |
| `fix/dse-remove-generic-led-feedback-20261001` | `4878a8def4895d4dc479eede6d02887187e60cd8` | Sem efeito | sem efeito | 2 | `controllers/production/dse/dse-gencomm-v1/manifest.json`, `controllers/production/dse/dse-gencomm-v1/modbus/source-registers.txt` | — |
| `fix/frontend-proxy-cache-poison-20260930` | `6fd54fd54c1cd03f1ef7923d305ba146c6420203` | Sem efeito | sem efeito | 3 | `vite.config.ts` | — |
| `fix/login-opens-generators` | `649b59d661541b04701a19c06d8a6ef2c052e06d` | Sem efeito | sem efeito | 3 | `frontend/src/features/auth/LoginScreen.tsx`, `tests/e2e/auth.spec.ts` | — |
| `fix/refine-card-controls-spacing` | `8bd2344d075a621a9f70a8f6f32ac9f07605a8b8` | Sem efeito | sem efeito | 2 | `frontend/src/features/generators/vertical-card/VerticalPowerFlow.tsx`, `frontend/src/features/generators/vertical-card/vertical-reference-card.css` | — |
| `fix/remove-power-gauge-source-label` | `e072376eba7f99f5c8254a681a498123bd545509` | Sem efeito | sem efeito | 2 | `frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx` | — |
