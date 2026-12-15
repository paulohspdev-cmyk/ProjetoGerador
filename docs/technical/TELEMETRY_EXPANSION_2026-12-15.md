# Ampliação de telemetria da frota, 15/12/2026

Base Git/VM `e9f2355953dd99a307e5f681907f89a2f1572404`, diagnóstico em sessão read-only. 23 geradores, 22 bindings, sete snapshots recentes, 15 devices Rapid com erro, G-169 sem vínculo; cinco devices Rapid Normal e dois BaseBox via IB-COM Web. Fotografia do momento, não declaração de estado atual. Na fotografia inicial todos os cadastros eram `genset_only`; depois o proprietário confirmou a rede do G-246 e apenas este cadastro passou para `mains_genset`. Sem comandos, escritas Modbus ou alterações de campo nesta rodada.

## Propostas de código (PRs 458–461; consultar estado antes de implantar)

- `fix/rapid-dplus-card-history`: alias de D+ do G-246 para `alternator_voltage`, conserva CnlNum, histórico, data e validade; filtro físico também em tendências e PF por fase. Integrar antes das extensões de packs.
- `fix/ig4-documented-telemetry`: 31 → 37 canais (1016–1018 PF por fase, 1294–1296 temporizadores de manutenção). Timer 1 é `maintenance_hours`, demais são independentes. Arquivo original `controllers/production/comap/ig4-200/modbus/source-export.txt`. Os canais 1053/1054 têm nomes vazios e retorno inválido nos ensaios históricos; não os ativar sem evidência.
- `fix/ig200-documented-telemetry`: 47 → 52 canais (1032–1034 PF por fase, 1242–1243 temporizadores 2/3 já consultados pelo XML). Fonte `controllers/production/comap/inteligen-200/modbus/source-export.txt`. Os canais existentes óleo/temperatura/consumo devem ser checados após retorno da comunicação.
- Nenhum dos canais documentais novos foi marcado como `validatedTelemetry`. Os templates novos têm nomes próprios, para não substituir outros devices antes de uma reconciliação.

## Fila por equipamento e evidência faltante

| Família | Tags | Próxima condição de aceite |
|---|---|---|
| IG4 200 | G-1000KVA, G-157, G-167, G-202, G-203 | Confirmar export e firmware de cada unidade; observar PF e timers no visor, reconciliar individualmente em janela de manutenção; temperatura/óleo 1053/1054 exigem mapa nomeado e comparação no visor. |
| IG200 | G-152, G-153, G-154 | Restabelecer comunicação; comparar 1004/1005/1007 com visor e os novos PF/timers. |
| InteliCompact NT | G-043, G-132, G-169 | 61 temperatura removida por sentinela, combustível instantâneo não confirmado; extrair mapa exato. Canal 3278 é consumo acumulado, não volume do tanque. |
| IG-NT | G-113, G-114 | 15/16/17 foram testados e retornaram 0x8000; conferir sensores, variante e mapa. |
| NT BaseBox | G-127, G-204 | IB-COM Web já coleta horímetro. O parser atual não documenta rótulos de óleo, temperatura, nível ou manutenção; obter export específico e amostra sanitizada das páginas de leitura sem alterar controlador. |
| DSE6120 MKII | G-163, G-191, G-194, G-237 | 1024/1025 retornaram códigos de não implementação em G-191/G-237; revisar configuração dos sensores e instrumentação estendida, não confundir valor inválido com zero. |
| DSE GenComm genérico | G-256, G-257 | Identificar modelo/firmware exato e fonte ECU; códigos 65531 e 32763 significam dado inválido. Não extrapolar mapa de modelo distinto. |
| InteliLite 4 AMF 9 (G-246) | G-246 | D+ já provisionado, alias proposto. Mapa de produção não inclui 1268–1270; LAB genérico possui candidatos, mas não comprova configuração do G-246. Comparar óleo (1038), temperatura (1039) e timers no visor/export. |
| AGC 150 | G-1001 | Identificar ECU e revisão de firmware. Manual DEIF Engine communication 4189341302, capítulo MTU J1939, contém candidatos FC04 594/595/597/602, mas só para essa integração; não usar genericamente. Nível de diesel depende da entrada configurada. |

## G-169: causa do vínculo ausente

Auditoria do cadastro mostra reconfiguração que excedeu 90 s em 30/10, seguida de rollback falho. Em 11/12 houve reconciliação administrativa do device órfão, removendo referência 224 do cadastro sem restaurar binding. Na inspeção atual, G-169 habilitado, sem Rapid Device, compartilha barramento reverse TCP com G-132 (Unit IDs distintos); modem estava desconectado. Não provisionar cegamente sobre o barramento compartilhado. Após retomar comunicação, conferir identidade, linha, contrato de provisionamento e dados históricos dos canais desprovisionados, executar fluxo de ciclo de vida com rollback e verificar que G-132 permanece intacto.

## Aceite e rollback

Validar CI, preservar backup consistente, conferir SHA, export, firmware e valor no visor por equipamento. Aplicar um reconcile transacional por vez, com histórico e CnlNum anteriores preservados e janela aprovada. Verificar vários ciclos de comunicação, valores válidos e manutenção/horas/diesel após perda natural de rede. Se ocorrer falha, restaurar configuração/binding pelo journal e reverter revisão. Não enviar comandos ou provocar parada/partida para validação; não inventar dados. Não atribuir defeitos de comunicação à operadora sem evidência de campo.
