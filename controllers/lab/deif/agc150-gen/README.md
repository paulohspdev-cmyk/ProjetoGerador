# DEIF AGC150GEN 1.35.0 · evidência de leitura em laboratório

Perfil restrito a GEN em Modbus TCP direto. O catálogo usa o nome genérico AGC 150. Verificar a variante no visor antes de interpretar medições. A identificação pelo nome não autoriza outras variantes.

## Referência e amostras

[DEIF, planilha 4189341212](https://documentation.deif.com/v/u/agc-150-modbus-server-tables-4189341212-uk), aba Input register (04), coluna GEN. O XML usa endereço PDU decimal iniciado em zero, inteiros de 16 bits com sinal e escala aplicada uma vez pelo canal.

Em 14/12/2026, o visor informou AGC150GEN 1.35.0 e a leitura FC04 do endereço 500 retornou 1350. A alimentação DC dos terminais 1 e 2 registrou 243, equivalente a 24,3 V. O operador confirmou a alimentação e as 87 horas observadas no contador absoluto. O contador de 32 bits foi mantido fora do XML até validar a ordem das palavras no driver.

Tensões, correntes, frequência, potência e RPM vieram zeradas. Os zeros não comprovam a calibração em operação. Não inferir estado, alarmes ou posição de disjuntor a partir deles. O aviso Ethernet conn. error informado anteriormente precisa ser verificado na IHM.

## Testes

Na raiz do projeto, com o ambiente Python do backend, executar

    python controllers/lab/deif/agc150-gen/test_agc150_lab.py
    python -m unittest discover -s controllers/tools -p 'test_deif_agc150_probe_readonly.py'
    node scripts/validation/check-controller-profiles.mjs

O carregador DeviceTemplate da biblioteca DrvModbus instalada aceitou 10 grupos InputRegisters com um elemento Short somente leitura por grupo, sem comandos. O teste de carregamento foi isolado. Não houve instalação de linha, dispositivo ou canais no Rapid em produção.

## Pendências para homologação

Comparar os dez canais com medições simultâneas da IHM em bancada ou durante operação autorizada. Registrar horário, qualidade do dado e referência de cada ponto. Validar perda de comunicação, expiração, retorno, card sem torre e reversão em ambiente isolado antes de qualquer promoção. Não reutilizar canais ComAp.

START e STOP permanecem bloqueados. Exigem contrato próprio, homologação do executor e validação presencial de permissivos, intertravamentos e retorno físico. Nenhum teste de escrita foi realizado.
