# Troca de supervisor: diagnóstico, implantação e recuperação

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

Resultados finais locais em 03/12/2026:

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
