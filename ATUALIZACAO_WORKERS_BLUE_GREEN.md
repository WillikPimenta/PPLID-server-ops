# Atualização e recuperação dos workers no blue-green

## Escopo e diagnóstico

O fluxo anterior promovia somente os slots web. O supervisor era independente,
fixado em sua release, e exigia `workers-stop` e `workers-start` separados.
Essa separação explica a possibilidade de portal e supervisor terminarem em
versões diferentes; não confirma por si só todos os incidentes do servidor.

A correção da aplicação `0615bba6` já separa recursos de high/middle, compartilha
locks de drain por banco e fila, identifica o dono de trabalhos e fecha
conexões dos workers. Este complemento preserva essa implementação. Não cria
a quarta fila de Qualidade nem modifica regras de negócio dos jobs.

As mudanças deste documento estão no código-fonte de operações. Releases,
configurações e serviços instalados no servidor não foram alterados.

## Fluxo automático

1. Construir e validar a release pelo pipeline existente.
2. Promover e observar o portal, mantendo o slot anterior para rollback.
3. Havendo supervisor configurado e ativo em outra versão, registrar uma
   transação de atualização em `bluegreen/worker-update.json`.
4. Capturar a intenção de retomada dos robôs suportados, proteger sua
   configuração com DPAPI da conta Windows e fechar a admissão antiga.
5. Aguardar os trabalhos e descendentes terminarem e confirmar a parada.
6. Iniciar a geração nova sem o auto-start indiscriminado de robôs.
7. Retomar somente os robôs capturados e concluir a transação após validação.

Não configurar um supervisor pela primeira vez como efeito colateral de um
deploy web. Um supervisor parado intencionalmente permanece parado.
Configuração alterada durante a atualização e robô sem política de retomada
segura devem impedir a conclusão, preservando a evidência.

Falha de background após publicação não aciona rollback automático do portal.
O comando deve informar a pendência; portal disponível não significa atualização
completa. O journal dos workers é a fonte do estado dessa etapa.

A espera cooperativa usa `blueGreen.commandSeconds` (padrão de 600 segundos).
Esgotado o prazo, os trabalhos continuam e o deploy informa bloqueio. Não há
garantia de atualizar todo o background mais rápido que o job mais demorado;
o portal permanece atendendo durante essa espera.

## Operação e retomada

Usar o checkout do código-fonte de operações e o `machine.config.json` real.
Os caminhos abaixo são exemplos do servidor, não caminhos desta máquina:

```powershell
& .\deploy\bluegreen.ps1 -Action status -Environment MAIN -MachineConfig C:\PPLID\machine.config.json
& .\deploy\bluegreen.ps1 -Action pipeline -Environment MAIN -Sha <sha> -MachineConfig C:\PPLID\machine.config.json
```

Se o comando informar bloqueio, conferir `worker-update.json`, `background.json`,
o status de drenagem e os logs da instância. Corrigir a causa e usar:

```powershell
& .\deploy\bluegreen.ps1 -Action recover -Environment MAIN -MachineConfig C:\PPLID\machine.config.json
```

Não apagar leases, recibos ou journals para liberar execução. Não usar
`workers-start` para pular uma atualização incompleta. Não executar os
laboratórios nem testes de falha contra configurações de produção.

## Recuperação de supervisor encerrado

PID inexistente não prova ausência de descendentes. As identidades existentes
incluem horário de criação; o controle não deve assumir propriedade pelo número
do PID. Quando um reboot comprovado permite encerrar registros anteriores,
a recuperação preserva evidência durável antes de remover leases antigos.
Essa confirmação recupera admissão de processos: não declara jobs de banco
concluídos e não restaura banco de dados.

No mesmo boot, os Job Objects antigos sem nome não permitem provar a ausência
de todos os descendentes após a morte do supervisor. A recuperação automática
continua bloqueada quando essa propriedade não pode ser comprovada. Exige
diagnóstico dos processos e jobs; nunca encerramento silencioso à força.

Uma queda independente, sem transação de atualização previamente registrada,
também não fornece a intenção durável dos robôs que estavam ativos. `recover`
não inventa essa intenção nem reinicia automaticamente o supervisor nesse caso.
A reconciliação comprovada após reboot é feita por `workers-stop`; a decisão
de retomada precisa considerar os jobs e a configuração existentes.

## Conexões e rollback

Os slots novos fecham todos os aliases Django na thread que atendeu a
requisição, após fechar a resposta, inclusive streaming e erros. Readiness e
preflight também liberam suas conexões. O slot anterior pode continuar aquecido
sem reter uma sessão ociosa por thread após cada resposta.

Ver [orçamento e laboratório de conexões](deploy/bluegreen/CONNECTIONS.md).
O limite real do PostgreSQL e o pico agregado dos workers ainda precisam ser
confirmados no servidor. O orçamento opcional valida a soma informada;
sem configuração, a capacidade aparece explicitamente como não verificada.

Na primeira atualização, processos iniciados pelo launcher antigo ainda podem
reter conexões. Retirá-los pelo fluxo normal e observar o banco; não encerrar
sessões PostgreSQL indiscriminadamente. Reconectar por requisição tem custo de
latência que deve ser acompanhado no piloto.

Rollback web preserva a geração de background já iniciada. Reverter código
web exige compatibilidade com os jobs, contratos e migrações atuais. Nunca
reiniciar automaticamente workers antigos depois que a geração nova possa
ter iniciado trabalhos, nem restaurar automaticamente o banco.

## Limites de automação

- A retomada automática cobre somente os robôs com política explicitamente
  revisada; robôs desconhecidos ou execuções pontuais exigem revisão.
- Credenciais salvas e sua validação continuam necessárias. Não contornar Okta
  nem gravar credenciais em texto no journal.
- Processo vivo e heartbeat recente não garantem progresso. Travamentos devem
  ser diagnosticados sem reexecutar automaticamente trabalho ainda pertencente
  a outro processo.
- A API antiga não fornece snapshot atômico de configuração e intenção. Uma
  verificação após fechar a admissão precisa confirmar os comandos previamente
  aceitos. Se o supervisor antigo fechar o canal antes dessa confirmação, a
  primeira rotação fica bloqueada e exige migração assistida. Supervisores
  iniciados com o código novo mantêm leituras disponíveis durante a drenagem.
- Os testes locais não comprovam os limites reais do banco nem todas as cargas
  de negócio. O piloto no servidor permanece uma etapa separada.

## Evidências locais de validação

| Grupo | Resultado |
| --- | --- |
| Rotação, recuperação, conexões e resumo seguro no painel | 49 testes passaram; `.local/worker-update-tests/final-focused.xml` |
| Rotação com processos reais sintéticos, RPC DPAPI, Caddy, retomada de Production/Prioridades NH, rollback web e retirada com filho ativo | 2 testes passaram; `.local/worker-update-tests/rotation-final-01.log` |
| Contratos de admissão, drenagem e threads reservadas de health | 19 testes passaram |
| Regressão final: ciclo de vida do supervisor, falhas de roteamento e recusa por falta de commit de memória | 9 testes passaram; `.local/worker-update-tests/regression-final.xml` |
| PostgreSQL 14 descartável, 16 requisições com dois aliases | 32 conexões durante trabalho; zero após respostas e readiness; instância encerrada |

O laboratório PostgreSQL registrou o resultado em
`.local/connections-lab-20261201-213302-618973/report.json`.
Os grupos têm sobreposição; seus números não representam um total de casos únicos.
Os jobs e robôs da integração são sintéticos: nenhuma automação de negócio,
credencial corporativa ou banco instalado foi usado.

A primeira rodada de regressões ocorreu durante a implementação e registrou
falhas em fixtures que ainda presumiam promoção exclusivamente web e no acesso
à configuração antes da recusa por falta de recursos. A guarda de recursos e
as fixtures foram corrigidas; o teste de rotação completa cobre a nova política.
Os nove casos da seleção final passaram depois das correções. O histórico de
falhas foi preservado em `.local/worker-update-tests/lifecycle-01.log`.

Para reproduzir a seleção focada, definir `PYTHONPATH=ops-console` e executar:

```powershell
python -m pytest tests/bluegreen/test_worker_update.py tests/bluegreen/test_orphan_recovery.py deploy/bluegreen/test_connection_budget.py ops-console/tests/test_bluegreen_worker_status.py ops-console/tests/test_bluegreen_safety.py -q
python -m pytest tests/bluegreen/test_worker_update_integration.py -q
```

Rodar testes que iniciam supervisor real sequencialmente: o mutex de propriedade
do ambiente é compartilhado inclusive entre laboratórios. Usar somente uma
máquina isolada, sem supervisor MAIN instalado ativo; fixtures sintéticas não
devem disputar esse mutex com produção.
