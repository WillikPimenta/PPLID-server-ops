# Troca de supervisor: diagnóstico, implantação e recuperação

> Histórico da implementação anterior com sobreposição. O fluxo atual de novas atualizações é sequencial e aplica migrations automaticamente com manutenção. Para operação e recuperação atuais, consultar [AUTOMATIC_DEPLOY.md](AUTOMATIC_DEPLOY.md). A compatibilidade com diários antigos descrita abaixo continua preservada.

## Escopo e causa raiz

Investigação feita por código e reprodução local. Não foi consultado o MAIN;
os SHAs 27be8cb3 e 7b62eb8e são os informados no incidente, sem verificação
do estado ou dos logs daquele ambiente. As alterações anteriores no checkout
da aplicação foram preservadas; a implementação está em `.worktrees/supervisor-app`.

A promoção web e a troca de supervisor são transações distintas. O fluxo antigo
em `worker_update.py` fechava a admissão, esperava **todas** as unidades terminarem
e somente então iniciava a outra versão. Assim, qualquer lease residual impedia
também a entrada de novos trabalhos, mesmo após a promoção web.

`drain.cycle()` liberava registros em `finally`, mas uma interrupção de processo
no Windows não executa esse `finally`. O watcher do subprocesso contabilizava a
árvore, mas não relacionava os registros internos de execução ao processo
admitido. Esses registros continuavam no diretório `units` depois do cancelamento.
O watcher do SLA considerava esses registros como trabalho pendente e aguardava
antes de liberar `controle-sla-service`. O poller também não tinha finalização
explícita da sessão ao sair de seu loop, e cancelamentos removiam referências
a threads antes que a limpeza tivesse acabado. É a combinação reproduzida para
fila vazia, zero filhos e serviço ainda registrado.

PID ausente, fila vazia, heartbeat expirado e uma consulta sem filhos não provam
que uma árvore antiga terminou. O protocolo anterior preservava qualquer órfão
no mesmo boot. O teste real mostrou ainda que **nome de Job Object ausente não
prova árvore vazia**: o Windows pode remover o nome após fechar o último handle.

## Comportamento corrigido

* A candidata faz preflight e setup sem admitir trabalho. A publicação de
  readiness precede a liberação das threads e dos comandos de mutação.
* A admissão compartilhada conserva as gerações em drenagem e dá a posse de
  novas reservas à candidata pronta. A geração antiga não reabre a admissão.
  Seus jobs continuam executando seu código e liberando seus próprios registros.
* Serviços contínuos têm leases únicos entre gerações. Schedulers aguardam a
  liberação do predecessor. Cada robô capturado no checkpoint é transferido
  separadamente; um job longo não retém um robô que já terminou sua limpeza.
  As filas de sync mantêm os locks compartilhados por banco/lane e os claims
  transacionais existentes. Não há reenqueue por esta recuperação de processos.
* O checkpoint mantém apenas a intenção ativa verificada após fechar a admissão.
  A candidata não executa o autostart amplo dos robôs. Comandos de transferência
  conservam seus IDs entre tentativas; identidades de geração e journals são
  persistidos antes da publicação. Resultado desconhecido não recebe um novo ID.
* Cada subprocesso tem vínculo PID + criação, Job Object nomeado e capacidade
  herdada de uso único. O comando de drain consome essa capacidade; leases
  internos guardam o vínculo com o processo que os contém. Após cancelamento,
  a contabilidade vazia autoriza arquivar e liberar os registros internos mortos.
* O supervisor é iniciado suspenso, associado à contabilidade antes de executar
  código e acompanhado por `job_guardian.py`, processo externo à árvore de
  trabalho. Esse processo só consulta contabilidade; não encerra trabalhos.
  Mantém um handle e grava `accounting.json` quando toda a árvore termina.
  Assim, a prova sobrevive à morte do supervisor e da CLI.
* A recuperação no mesmo boot verifica PID + criação, árvore vazia ou recibo
  correspondente, geração e identidade dos registros. Arquiva evidência antes
  de remover cada lease. Repetição após interrupção mantém o arquivo original.
  Trabalho de web slots fora da árvore exige prova própria; a árvore vazia do
  supervisor não basta para removê-lo.
* O poller fecha sessão/WebDriver ao sair do loop e mantém referências às threads
  de conexão e limpeza até terminarem. `service.stop()` é tentado mesmo quando
  `quit()` falha. Falha de limpeza preserva a posse; reconexão forçada aguarda a
  instância anterior para evitar navegadores simultâneos.
  O serviço Selenium do SLA é iniciado com sua própria contabilidade antes de
  executar código. Uma falha de transporte em `quit()` permite liberar a posse
  quando o evento de conclusão comprova que o driver e os descendentes saíram;
  a ausência dessa prova mantém a limpeza e a posse pendentes.

## Implantação em DEV/HOM

1. Integrar os commits de operações e aplicação em branches limpas. O checkout
   original da aplicação tem mudanças anteriores, inclusive no comando de drain;
   revisar conflitos desse arquivo ao integrar o commit da cópia isolada.
2. Distribuir os arquivos de operações juntos, incluindo `job_guardian.py`.
   O `worker_protocol.py` deve ser idêntico ao `automacoes/app/core/worker_drain.py`
   da release. Não editar uma release em execução para forçar compatibilidade.
3. Usar configuração explícita de laboratório/DEV/HOM, com banco e filas próprios.
   Executar o pipeline normal com o SHA integrado da aplicação:

   ```powershell
   python -m deploy.bluegreen.cli pipeline --machine-config C:\LAB\machine.json --environment DEV --sha <sha>
   python -m deploy.bluegreen.cli status --machine-config C:\LAB\machine.json --environment DEV
   ```

4. Conferir readiness, `background.json`, `worker-update.json`, `worker-control/state.json`
   e os arquivos por instância em `background/<id>/`. Durante sobreposição,
   `background.json` identifica a nova admissão; `fromRecord` no journal conserva
   a identidade da geração anterior. `overlap-transferring` pode coexistir com
   nova geração pronta e trabalhos antigos ainda em execução.
5. Conferir um dono por serviço/lane, conclusão dos jobs na release de origem e
   `phase=complete` quando os serviços selecionados e o predecessor terminarem.
   Rollback web preserva o supervisor já promovido, como no comportamento anterior.

A sobreposição só é usada quando **ambas** as releases têm o protocolo novo
revisado. Os dois hashes anteriores continuam aceitos para a migração, mas a
primeira troca a partir deles usa a drenagem sequencial conservadora. O novo
comportamento de sobreposição é validado na troca seguinte entre versões compatíveis.

## Recuperação

Repetir a recuperação do mesmo destino, sob o lock normal de ambiente:

```powershell
python -m deploy.bluegreen.cli recover --machine-config C:\LAB\machine.json --environment DEV
```

Se o job antigo ainda estiver vivo, ele continua. A nova geração já pronta
continua recebendo trabalho permitido; o timeout da transação apenas registra
o bloqueio da conclusão. Repetir `recover` depois que o job terminar conserva a
mesma candidata e os mesmos IDs de comando, sem reenviar os serviços transferidos.

Se o startup da candidata falhar antes de readiness, seu encerramento comprovado
é arquivado antes de criar a substituta. Se a candidata chegou a readiness e
depois morreu, a transferência permanece bloqueada para diagnóstico: não há
reinício/replay automático de robôs cujo resultado já possa ser desconhecido.

Para um supervisor independente morto, sem transação de promoção pendente, o
comando explícito de parada reconcilia a contabilidade antes de autorizar outro:

```powershell
python -m deploy.bluegreen.cli workers-stop --machine-config C:\LAB\machine.json --environment DEV
```

Preservar `worker-update.json`, journals de gerações, `units/*.json`, logs,
`recovery/*.json`, `accounting.json` e recibos de parada. Não apagar leases
manualmente, não matar por nome/PID isolado e não marcar job como concluído
apenas para destravar a troca. Este mecanismo recupera **admissão de processo**;
efeitos parciais e recuperação de jobs no banco continuam exigindo o fluxo
auditado da fila, sem replay automático.

Se houver AccessDenied, identidade incompleta, PID reutilizado sem prova da
árvore, vínculo herdado ausente, contabilidade inacessível ou falha do próprio
acompanhamento sem recibo, manter o bloqueio e a evidência. Um PID reutilizado
nunca é sinalizado nem tratado como a execução anterior.

Registros legados do incidente, sem contabilidade ou vínculo de descendência
durável, não ganham retroativamente essa prova. Uma observação de zero filhos
não autoriza removê-los no mesmo boot. Requerem análise específica ou manutenção
com reboot comprovado, já suportado pelo caminho conservador existente.

## Validação reproduzível

Todos os processos foram locais e sintéticos; nenhum login corporativo, navegador
real autenticado, banco remoto ou configuração real de MAIN foi utilizado.
Fixtures históricas usam o nome MAIN **somente em árvores temporárias artificiais**,
com configurações construídas no teste e portas de loopback sorteadas.

```powershell
python -m pytest tests/bluegreen/test_worker_handoff.py tests/bluegreen/test_same_boot_recovery.py tests/bluegreen/test_worker_drain.py tests/bluegreen/test_worker_update.py tests/bluegreen/test_orphan_recovery.py tests/bluegreen/test_protocol_compatibility.py -q -p no:cacheprovider --basetemp=.local/supervisor-unit-new
python -m pytest tests/bluegreen/test_worker_update_integration.py tests/bluegreen/test_background.py -q -p no:cacheprovider --basetemp=.local/supervisor-integration-new
```

Na cópia da aplicação, com `PYTHONPATH=automacoes;backend`:

```powershell
python -m pytest backend/apps/controle_sla/tests/test_poller_drain.py backend/apps/common/tests/test_worker_drain.py backend/apps/common/tests/test_bi_sync_monitor.py backend/apps/controle_sla/tests/test_poller_gaps.py backend/apps/common/tests/test_worker_queue_cancel.py backend/apps/common/tests/test_bot_db_sync_queue.py --ds=config.settings_supervisor_tests -q -p no:cacheprovider
python -m pytest automacoes/tests/test_edge_driver.py -q -p no:cacheprovider
```

Resultados da correcao inicial em 03/12/2026:

| Conjunto | Resultado | Duração |
|---|---:|---:|
| Operações: protocolo, recuperação e nove integrações reais | 73 aprovados | 187,56 s |
| Aplicação: SLA, monitor, cancelamento e fila completa em SQLite | 54 aprovados | 12,33 s |
| Helpers do Edge e preservação da fábrica nos fallbacks | 11 aprovados | 1,57 s |
| Total | **138 aprovados** | |

Sem testes pulados nessas rodadas finais. Avisos existentes: depreciações do
Django e de `urllib3[secure]` usado pelo Selenium. As cópias do protocolo foram
comparadas após normalizar CRLF, e `git diff --check` passou nos dois repositórios.
O commit da aplicação é `1b408461`, na branch `fix/supervisor-handoff` da cópia
isolada. Os logs e journals das integrações finais ficaram em
`.local/supervisor-final-12/`, sem credenciais reais.

Cobertura: job longo durante deploy; cancelamento com registro interno residual;
navegador encerrado com flag conectada; limpeza de WebDriver com falha de transporte;
órfão com descendente vivo e depois concluído; PID reutilizado; contabilidade
ausente e recibo incorreto; falha real do startup; interrupção em cada gravação
de recuperação e antes da publicação; repetição sem duplicar jobs ou robôs;
rollback web e compatibilidade com protocolos anteriores.

## Extensao: diagnostico e recuperacao periodica no console

A recuperacao automatica e opt-in, exclusivamente em **DEV/HOM**. MAIN e
rejeitado pela nova CLI antes de carregar a configuracao da maquina e nunca e
incluido nos ciclos do novo monitor. Nenhum arquivo de configuracao real foi
alterado para ativar a funcionalidade nesta entrega.

Mesclar este bloco em `DEV.blueGreen` ou `HOM.blueGreen` da configuracao existente,
sem substituir portas, caminhos ou outras propriedades:

```json
{
  "workerRecovery": {
    "enabled": true,
    "intervalSeconds": 30,
    "warnAfterSeconds": 600,
    "criticalAfterSeconds": 1800
  }
}
```

O padrao de `enabled` e **false**. Reiniciar o console para carregar alteracoes
de configuracao. Com a automacao desligada, o diagnostico e os alertas locais
continuam ativos nos ambientes blue-green habilitados de DEV/HOM. Para pausar
novas tentativas, definir `enabled=false` e reiniciar o console. Trabalhos,
supervisores e uma passagem de recuperacao ja iniciada nao sao encerrados.

O console tem uma thread por ambiente permitido, separada das requisicoes HTTP.
Um mutex de monitor impede dois consoles de executar o mesmo ciclo simultaneamente.
A CLI usa o mutex normal do deploy: ocupado significa tentativa adiada, sem
concorrer com deploy ou recuperacao manual. A espera de drenagem foi separada
do avanco da transacao: uma passagem nao fica esperando um job longo. Preflight
e startup continuam limitados pelos timeouts existentes; a chamada do console
tem limite de `2 * startupSeconds + 30` segundos, cobrindo preflight e readiness.
Desligar o console pausa o agendamento,
mas nao mata a CLI nem seus trabalhos. O proximo console retoma o journal.

A passagem explicita, compartilhada com a automacao, e:

```powershell
python -m deploy.bluegreen.cli workers-reconcile --machine-config C:\LAB\machine.config.json --environment DEV
```

O console resolve a configuracao em `<baseDir>/machine.config.json` e executa a
CLI com seu proprio Python, a partir do diretorio de operacoes. Distribuir os
modulos novos junto com os demais arquivos de operacoes. A release da aplicacao
deve conter o protocolo espelhado que acrescenta o horario imutavel de admissao.
Os hashes anteriores sao verificados usando bytes originais, normalizando apenas
CRLF; testes protegem as tres versoes revisadas anteriores. Nao editar releases
em execucao nem afrouxar a verificacao para permitir arquivos desconhecidos.

Somente uma transacao de sobreposicao ja aprovada pode avancar automaticamente.
O destino deve coincidir com a versao web ativa, e os caminhos e identidades
das geracoes devem pertencer ao mesmo ambiente. A operacao nao cria uma troca,
nao escolhe outro SHA, nao habilita um supervisor parado intencionalmente e nao
executa recuperacao ou rollback web. Apenas os campos de resumo dos workers no
estado web sao atualizados, preservando slots, proxy, trafego e intencao web.

Falhas transitorias de RPC mantem o mesmo ID de comando. Startup encerrado antes
de readiness pode ser repetido depois da prova de encerramento. Interrupcoes
transitorias de gravacao preservam a intencao para outra passagem. Candidata morta
depois da readiness, configuracao alterada, journal invalido, falta de prova e
transacoes do protocolo legado retornam `needs_operator`. Esse bloqueio permanece
ate uma intervencao manual alterar a revisao do journal pelo fluxo normal de
recuperacao. Inspecionar e corrigir a causa antes de usar o `recover` existente;
nao editar journals, gerar IDs novos ou apagar registros para limpar o alerta.
O `recover` tambem pode continuar bloqueado quando a prova ainda nao existir.

O detalhe da implantacao apresenta admissao, readiness, versoes, servicos
aguardando/transferidos e cada registro retido. Mostra PID e criacao, distinguindo
processo dono vivo de trabalho comprovadamente vivo. IDs publicos dos registros
sao derivados por hash: a capacidade herdada de admissao nao e exposta. A consulta
de status e somente leitura e nao dispara uma passagem de recuperacao. Credenciais,
configuracoes de robos, argumentos dos processos e caminhos privados nao integram
o novo snapshot publico.

Arquivos adicionais por ambiente/geracao:

* `worker-recovery-status.json`: resultado da ultima passagem, motivo, revisao
  que exige operador e ultimo avanco efetivo. Trafego da geracao nova, heartbeats
  e consultas nao contam como avanco da drenagem antiga.
* `worker-recovery-monitor.json`: agenda do console, observacoes iniciais para
  registros legados sem horario e baselines auxiliares dos alertas.
* `background/<id>/guardian-status.json`: heartbeat de cinco segundos, identidade
  do acompanhamento e da arvore, e quantidade de processos contabilizados.

O acompanhamento e classificado como ativo, iniciando, desatualizado apos quinze
segundos, morto, desconhecido ou concluido por recibo valido. O PID e a criacao
do acompanhamento sao registrados antes de liberar o supervisor. Heartbeat
vencido ou nome de Job Object ausente **nao autorizam limpeza**. Um acompanhamento
morto nao e recriado automaticamente, pois isso nao recuperaria a contabilidade.

Perda comprovada do acompanhamento gera aviso imediato. Drenagem prolongada gera
aviso apos dez minutos. Apenas impedimentos de seguranca/diagnostico persistentes
escalam para critico apos trinta minutos; trabalho vivo ou registrado com dono
vivo nao se torna critico apenas pela duracao. Eventos aparecem no monitoramento
existente, na categoria deploy, e nos logs locais; nao ha notificacao externa.

O SQLite de operacoes recebe a tabela aditiva `worker_alert_state`. Mudanca de
severidade, episodio e evento de monitoramento sao gravados na mesma transacao.
O banco conserva o inicio da condicao mesmo se o console morrer antes de publicar
seu JSON. A repeticao ou reinicio nao duplica o alerta; a resolucao e registrada
uma vez. Nenhuma migration ou alteracao do banco de negocio e necessaria.

### Validacao da extensao

Executar os testes novos `test_worker_reconciliation.py`,
`test_worker_auto_integration.py` e `ops-console/tests/test_worker_recovery.py`,
alem das regressoes anteriores, `lib/test_ops_store.py` e os testes Node do drawer.
As integracoes novas usam configuracao DEV construida no teste, proxy em loopback,
SQLite e processos sinteticos. Cobrem disputa de lock com deploy, duas instancias
de console, parada do agendador, falha anterior a readiness, publicacao interrompida,
guardian realmente encerrado, deduplicacao apos perda do JSON, isolamento do estado
web, preservacao de journals invalidos e rejeicao de MAIN antes de qualquer I/O.

Resultados da extensao, em 03/12/2026:

| Conjunto | Resultado |
|---|---:|
| Protocolo, recuperacao, armazenamento, seguranca e console | 106 aprovados em 29,62 s |
| Integracoes reais do supervisor e automacao DEV | 12 aprovados, incluidos na rodada de 116 testes em 284,90 s |
| Aplicacao: SLA, drenagem e cancelamento com SQLite descartavel | 15 aprovados em 7,99 s |
| Interface do drawer e regressoes de progresso | 7 aprovados |
| Total de testes distintos | **140 aprovados** |

As regressoes de observacao e alertas foram reexecutadas depois dos ajustes finais;
nao ha testes pulados nessas rodadas. Avisos da aplicacao continuam restritos as
depreciacoes existentes do Django/Selenium. `git diff --check` e a comparacao das
copias do protocolo passaram. O commit adicional da aplicacao e `0f4baea4`, na
copia isolada; o checkout original e suas alteracoes anteriores foram preservados.
Evidencias das integracoes ficaram em `.local/worker-recovery-final-12/`; as
regressoes finais em `.local/worker-recovery-verified-15/`.

## Controles manuais no console, inclusive MAIN

Os detalhes do ambiente (aba Resumo) e do deploy apresentam tres controles:

* **Ligar supervisor**: usa a release registrada em `background.json`. Se nao ha
  registro, usa a versao web ativa ja instalada. Um supervisor pronto e reutilizado.
* **Reiniciar supervisor**: fecha admissao e aguarda drenagem e saida comprovadas
  antes de iniciar outra instancia na mesma release. Nao interrompe jobs longos.
* **Cancelar todos os trabalhos**: exige confirmacao explicita do ambiente,
  fecha admissao, solicita parada dos robos e cancela os jobs BI da fotografia
  inicial. O supervisor fica em drenagem/parado, sem retomada automatica.

Essas sao acoes **manuais autenticadas**, permitidas em MAIN/DEV/HOM. A automacao
`workers-reconcile` continua restrita a DEV/HOM. Nenhum MAIN real foi acessado
durante a implementacao ou os testes. Para disponibilizar os botoes, atualizar
somente os arquivos de operacoes/console e reiniciar o console; nao executar
pipeline, build, migracoes ou deploy da aplicacao por causa destes controles.

O adaptador BI e um script de operacoes executado com o Python e as APIs da
release ja instalada. Seu processo usa `PPLID_WEB_ONLY=1`, ambiente dedicado e
autostarts desativados. Nao altera fontes ou `.env` da release. Cancela pendentes
pelo fluxo existente e usa a interrupcao auditada da aplicacao para execucoes
ativas. Recusas por worker paralelo/compartilhado, host externo, identidade
ausente, API indisponivel ou proprietario de outro ambiente aparecem como
bloqueios; nao sao contornadas. Gravacoes parciais podem exigir revisao pelo
fluxo de recuperacao de BI. Nenhum job interrompido e marcado como sucesso.

Robos registrados pelo supervisor somente recebem sinais depois de conferir
PID e criacao do processo e de seus descendentes observados. Registros e provas
sao mantidos ate confirmar o encerramento. Robos nativos do console recebem
pedidos cooperativos pelo arquivo de parada da instancia **do ambiente selecionado**;
uma nova execucao identificada depois do snapshot nao e cancelada por repeticao
do pedido anterior. Nao se chama a parada global que abrange outros ambientes.

As operacoes rodam em background sob o lock de implantacao. A CLI serializa
passagens com outros consoles e com deploy. Um cancelamento pode superseder
um inicio/reinicio que ainda aguarda drenagem. Estado persistente em
`supervisor-actions/<id>.json` e polling
autenticado permitem acompanhar drenagem sem prender a requisicao HTTP. O ID
permanece no navegador em caso de timeout; repeticao reutiliza o journal, sem
reiniciar novamente uma instancia que ja foi criada. O resultado e suas contagens
tambem ficam visiveis no painel como ultima solicitacao deste navegador.

O resultado distingue concluido, ainda encerrando, parcial e bloqueado. Conferir
os numeros de BI cancelados/interrompidos/bloqueados, robos sinalizados, pedidos
cooperativos pendentes e registros sem confirmacao. Nao considerar "parcial"
como "todos encerrados". Revise os bloqueios e confirme outro cancelamento
quando necessario; registros ambiguos nao sao apagados pelo botao.

Um cancelamento posterior invalida pedidos anteriores de ligar/reiniciar, inclusive
quando outro console estava aguardando drenagem. Checkpoints de blue-green recebem
`operatorCancelled`: recuperacao manual/automatica nao pode reproduzir a intencao
anterior de retomar robos. Uma nova solicitacao explicita de ligar pode encerrar
esse checkpoint cancelado somente depois de cancelamento concluido e recibos
validos de todas as geracoes. O checkpoint original e arquivado antes da mudanca;
a partida manual suprime o autostart amplo de robos. Eles podem ser iniciados
separadamente pelo operador quando apropriado.

Precondicoes de exclusividade, compatibilidade da release, identidade de processo
e recibo de parada continuam obrigatorias. Supervisor ausente com encerramento
anterior nao comprovado permanece bloqueado. O controle nao usa `taskkill` por
nome, nao reabre admissao em quiescing e nao forca substituicao de registros orfaos.

Os journals completos e `*-bi-runtime/action.log` sao evidencias privadas do
ambiente; o endpoint publico apresenta apenas fase, versao, mensagem e contagens.
Solicitacoes sao auditadas com usuario, ambiente, operacao e ID. Nenhuma acao
destes botoes foi executada no MAIN durante esta entrega.

Validacao dos controles manuais: **81 testes distintos aprovados** — 62 testes
de logica, seguranca e regressao; quatro integracoes reais em DEV sintetico;
cinco testes BI com SQLite descartavel; dez testes Node de interface. As
integracoes confirmam ausencia de build/alteracao de `.env`, espera por job longo,
cancelamento por PID+criacao e recusa explicita quando a API BI nao esta instalada.
Testes adicionais cobrem outro ambiente preservado, PID reutilizado, pausa sem
alarme critico indevido, repeticao sem atingir jobs novos, cancelamento que
supersede restart e partida manual apos checkpoint cancelado comprovadamente limpo.

Evidencias locais: `.local/supervisor-buttons-real-final-9/`,
`.local/supervisor-cancel-sqlite-verified-10/` e os testes unitarios de controles.
O arquivo `test_cancel_queue_adapter.py` exige explicitamente o perfil
`config.settings_supervisor_tests`; a coleta sem esse perfil o ignora para nunca
usar configuracao de banco real. Nenhuma alteracao na aplicacao ou migration
e necessaria para instalar os controles no console.
