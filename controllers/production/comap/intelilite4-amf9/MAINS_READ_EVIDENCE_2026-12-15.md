# G-246 — rede da rua, 15/12/2026

O proprietário confirmou que esta unidade possui rede da rua. Cadastro `power_topology` corrigido somente para G-246 (`mains_genset`), com auditoria e quick_check ok; outros 22 equipamentos continuam `genset_only`.

Fonte suplementar: `controllers/lab/comap/amf-09/modbus/source-export.txt`, formato 2.3, SHA-256 `07bb56594676bc41c072a62f7b453d99a244a82c6a39dfeadfdc72d5a39be4e8`. O arquivo original `mapa.txt` deste pack permanece intacto. Para a checagem documental do pack, `mapa-com-rede.txt` consolida o mapa original e as sete linhas copiadas literalmente do export suplementar, sem mudar os endereços.

Uma única leitura direta FC03 (Unit 1, 1029–1036) no próprio G-246, 17h43 de Brasília, com VM em e9f23559: retorno normal de 8 palavras. Sem escrita industrial, sem mudança de firmware ou comando. O endereço 1036, bateria, já faz parte do pack e serve como checagem adjacente.

| Endereço | Grandeza | Palavra | Escala | Valor observado |
|---|---|---:|---:|---:|
| 1029 | frequência rede | 600 | 0,1 | 60 Hz |
| 1030 | rede L1-N | 126 | 1 | 126 V |
| 1031 | rede L2-N | 125 | 1 | 125 V |
| 1032 | rede L3-N | 126 | 1 | 126 V |
| 1033 | rede L1-L2 | 217 | 1 | 217 V |
| 1034 | rede L2-L3 | 218 | 1 | 218 V |
| 1035 | rede L3-L1 | 217 | 1 | 217 V |
| 1036 | bateria (controle adjacente) | 142 | 0,1 | 14,2 V |

Valores coerentes, não são setpoints nem limites de proteção. Os sete canais são de leitura e não autorizam nenhum comando. O template novo mantém os 32 canais existentes no mesmo formato e acrescenta sete; o anterior continua intacto. A confirmação com visor e coleta contínua pós-reconcile ainda são pendentes. Fazer reconcile pelo fluxo transacional normal, preservando CnlNum dos canais existentes e backup. Não alterar os outros equipamentos. Se falhar, voltar ao template anterior via rollback do reconcile, mantendo histórico e cadastro da rede. Não deduzir feedback físico de disjuntor a partir de tensão/alarme.
