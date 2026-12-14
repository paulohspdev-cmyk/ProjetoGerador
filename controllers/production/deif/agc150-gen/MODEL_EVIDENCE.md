# DEIF AGC 150 (controlador GEN): evidência da leitura

Situação: **documentado, somente leitura**. A comparação com o visor está pendente.

## Decisão

Em 14/12/2026 o diretor autorizou publicar e instalar o AGC 150 só leitura pela planilha oficial da DEIF, com a comparação no visor pendente. A decisão não cobre comandos.

## Fonte

DEIF 4189341212 UK, revisão Z, aba Input register (04), coluna GEN. Os 15 registradores usados estão em `modbus/source-registers.txt`. O endereço é o da coluna Modbus address, base zero.

A revisão Z declara o software 1.39.0. O equipamento informou AGC150GEN 1.35.0. Não foi encontrada a revisão da tabela para a 1.35.0.

## Leituras no equipamento (14/12/2026, FC04)

| Endereço | Grandeza | Leitura | Conferência |
|---|---|---|---|
| 500 | versão | 1350 | igual ao visor, 1.35.0; fora dos canais |
| 554 | horas | 87 | confirmada pelo operador |
| 567 | alimentação DC | 243 = 24,3 V | alimentação confirmada pelo operador |
| 501 a 503, 507, 513 a 515, 519, 576 | tensão, frequência, corrente, potência, RPM | 0 | motor parado; zero não comprova escala |
| 504 a 506, 558 | tensão fase-neutro, número de alarmes | não lido | ler antes de provisionar |

## O que fica N/D

- **Modo, estado do motor e disjuntor:** a planilha só os documenta como FC02 (endereços 0 a 12), ainda não lidos neste equipamento. Um grupo recusado pela controladora deixa o gerador inteiro sem leitura; por isso só entram depois de uma leitura FC02 de teste.
- **Combustível, pressão de óleo e temperatura:** não há registrador fixo comprovado. Nível depende da configuração das entradas; os valores do motor dependem da ECU e a unidade não é única na planilha.

## Pendências

1. Ler 504, 505, 506 e 558 uma vez antes do provisionamento. Se algum for recusado, o provisionamento não deve seguir.
2. Comparar todos os valores com o visor, motor parado e em carga.
3. Testar perda e retorno de comunicação.

## Limites

- Nos tipos MAINS, BTB e ATS os mesmos endereços têm outro significado. Confirmar no visor que o controlador é GEN.
- Nenhum comando: sem contrato, sem template de escrita e com recusa testada em `backend/tests/fab0139_deif_agc150_read_only.py`.
