# Plano integrado: registros órfãos, supervisor sequencial e migrations automáticas

Data: 03/12/2026. Estado: implementação em worktrees isoladas, com validação local. O procedimento e os limites efetivos estão em [AUTOMATIC_DEPLOY.md](deploy/bluegreen/AUTOMATIC_DEPLOY.md).

Base de operações: `fix/supervisor-handoff`, commit `57f135b`, que integra `master` em `d056bb7`. Este documento substitui o plano apresentado nesta conversa, sem substituir os planos históricos do repositório.

## 1. Decisões e resultado esperado

- Substituir a sobreposição de supervisores também no deploy normal. Nenhuma nova geração começa antes da confirmação do encerramento da anterior.
- Disponibilizar a recuperação de registros órfãos aos administradores existentes do Ops Console, usando autenticação e auditoria normais do produto.
- Executar migrations automaticamente no pipeline, sem JSON de aprovação preparado por operador, confirmação por deploy ou execução manual de comandos Django.
- Havendo migrations pendentes, usar manutenção temporária automática do ambiente para evitar executar código antigo contra um esquema incompatível. A manutenção termina automaticamente após a validação da versão de destino.
- Sem migrations pendentes, manter a troca web blue-green; a troca do supervisor continua sequencial. Se o portal já estiver na versão de destino, preservar seu slot e o proxy durante a atualização exclusiva do supervisor.
- Manter parada cooperativa como padrão. Interromper trabalho remanescente somente quando houver autorização operacional explícita, registrada na transação.
- Reutilizar identidades de operações nas retomadas; não duplicar supervisores, jobs, robôs ou efeitos por repetição de comandos do orquestrador.
- Não reiniciar o Windows em nenhuma etapa.

Automático não significa declarar sucesso diante de erro: falhas definitivas devem encerrar a tentativa como falha ou recuperação necessária, com motivo e evidência. Não manter a interface eternamente em execução nem reaplicar às cegas código de migration com efeitos incertos.

## 2. Validação contra o código atualizado

| Item | Situação encontrada | Consequência para a implementação |
| --- | --- | --- |
| Integração com master | Merge `57f135b`, sem conflitos; árvore rastreada limpa antes deste documento | Implementar sobre essa base ou descendente, preservando os commits integrados |
| Migrations na promoção | `Manager.apply_reviewed_migrations` já executa antes de iniciar o candidato, mas depende de `reviewed-migrations/<sha>.json` | Evoluir a etapa existente; não criar um segundo migrador concorrente |
| Proteção de esquema | O preflight do slot e do supervisor recusa migrations pendentes | Preservar a verificação final; executar migrations antes desses preflights quando necessário |
| Limites atuais | Migrador revisado usa `lock_timeout=2000`, `statement_timeout=60000` e timeout do subprocesso | Manter limites configuráveis e acrescentar orçamento global, diagnóstico e recuperação |
| Compatibilidade atual | Aprovação vincula SHA de destino, web e supervisor | Substituir a aprovação humana por manifesto automático da operação, plano e hashes; não tratá-lo como prova de compatibilidade semântica |
| Atualização do supervisor | `WorkerUpdate.rotate` escolhe sobreposição para protocolos compatíveis | Alterar todas as novas transações para o fluxo sequencial |
| Recuperação periódica | Reconciliador exige `overlap`; DEV/HOM são os únicos ambientes permitidos | Acrescentar suporte sequencial e manter o limite de ambientes da rotina periódica |
| Portal já atualizado | `Manager.promote` chama apenas a atualização de workers quando o SHA web já é o alvo | Preservar esse comportamento, precedido da detecção de esquema pendente |
| Resultado do pipeline | Caminhos de reutilização de slots/releases retornam antes do bloco central de finalização | Unificar finalização, inclusive reutilização e erro, para evitar status antigo ou preso |
| Limpeza de unidades | Protocolo já contém identidades, Job Objects e arquivamento conservador | Reutilizar e estender; a recuperação atual não substitui a prova de lane e PostgreSQL exigida pela tela |
| Controle SLA | Exceção externa ao laço de acompanhamento pode encerrar a thread mantendo a lease | Repetir consultas transitórias e manter a finalização ativa |
| Cancelamento em massa | Já existe ação que cancela trabalhos e pode encerrar processos | Não reutilizar como implementação de arquivamento nem de interrupção de deploy |
| Permissões | Login normal exige `adm_portal`; ações exigem sessão desbloqueada, com caminhos emergenciais existentes | Aplicar a política administrativa do console no servidor e testar também sessões emergenciais conforme sua autorização atual |

Inspeção principal: `deploy/bluegreen/manager.py`, `reviewed_migrations.py`, `cli.py`, `slot_worker.py`, `worker_control.py`, `worker_protocol.py`, `worker_update.py`, `worker_recovery.py`; fluxos de API, autenticação e interface do Ops Console; protocolo, fila e poller na aplicação local.

O checkout original da aplicação contém alterações locais de fila, incluindo `quality`, que não estão na cópia isolada antiga. Não incorporá-las ou descartá-las automaticamente. Descobrir as lanes pelo contrato da release, testar quatro lanes e preservar alterações alheias. A disponibilidade do comando `migrate_preserving_rbac` e de seu contrato deve ser verificada na release alvo, não presumida pela versão de operações.

Atualização durante a implementação: a worktree nova da aplicação integrou a `main` remota em `218ff8d6`, pelo merge local `045476c1`. As quatro lanes passam a vir dessa base commitada. As alterações não commitadas do checkout original continuam preservadas. A verificação `makemigrations --check --dry-run` da aplicação integrada não encontrou mudanças sem migration.

Validação já executada após o merge: 131 testes Python e 5 testes de interface passaram. Esses resultados validam a integração existente, não as funcionalidades futuras deste documento nem o incidente real do MAIN. Algumas execuções iniciais foram impedidas por permissões de temporários; as verificações finais passaram após ajuste do ambiente de execução.

## 3. Arquitetura compartilhada e coordenação

- Usar o lock de operação por ambiente já existente e um diário durável como fonte de verdade. Não permitir deploy, atualização exclusiva, arquivamento e cancelamento incompatíveis em paralelo.
- Persistir intenção antes de cada efeito externo. Registrar ambiente, operação, versão, geração, processo com PID e criação, etapa, parâmetros, início, término, evidências e resultado.
- Retomadas usam a mesma identidade. Parâmetros divergentes são recusados; autorização adicional de interrupção pode ser anexada explicitamente à mesma operação e auditada.
- Separar estado da tentativa, estado recuperável da transação e saúde do ambiente. Um subprocesso encerrado ou prazo excedido finaliza a tentativa; a transação pode continuar recuperável.
- Não manter locks de admissão em esperas longas, RPC ou loops de drenagem. Para arquivamento, a revalidação protegida terá consultas limitadas e tentativa não bloqueante da trava da lane; disputa libera recursos e preserva o registro.
- Usar arquivos atômicos e recibos recuperáveis. Ausência de resposta não autoriza novo processo ou novo job.
- Não expor tokens internos de admissão na interface ou nos logs públicos.

## 4. Registros de execução órfãos

### 4.1 Tela e interfaces

Adicionar a seção **Registros de execução órfãos** nos detalhes do ambiente, junto aos controles do supervisor. Mostrar ambiente, lane, tipo, geração, PID e horário de criação disponíveis, evidências e uma das classificações: **executor ativo**, **registro suspeito** ou **órfão confirmado**.

Adicionar às rotas normais:

- `GET /api/v1/supervisor/{ambiente}/orphan-records`: diagnóstico sem mutação de jobs ou registros.
- `POST /api/v1/actions/supervisor/{ambiente}/orphan-records/archive`: ação administrativa com identificador público, impressão digital da consulta e identidade idempotente da operação.

A ação **Cancelar registro órfão** aparece apenas para registros confirmados e administradores autorizados; o servidor aplica a mesma restrição. A confirmação explica que arquiva o registro e pode liberar a fila, sem cancelar o job de negócio, matar processos ou reiniciar serviços.

### 4.2 Prova e revalidação

- Combinar geração e conteúdo do registro, identidade do executor, filho e descendentes, contenção por Job Object ou prova equivalente persistida, exclusividade da lane e estado de execução no PostgreSQL.
- Distinguir proprietário supervisor de executor: o supervisor pode estar vivo sem que aquela execução exista. A identidade de cada papel precisa estar comprovada.
- PID ausente, PID reutilizado, heartbeat antigo, lista instantânea de filhos vazia ou arquivo de trava existente não comprovam orfandade isoladamente. Job Object inacessível ou desaparecido sem recibo também não comprova encerramento.
- Registros legados sem contenção ou prova suficiente ficam suspeitos. Não generalizar para eles a recuperação comprovada de unidades novas.
- Sob a trava de admissão, conferir novamente geração e impressão digital; obter exclusividade da lane e consultar o banco com prazo limitado. Atividade, transação incerta, mudança concorrente ou job ainda em execução preservam o registro e devolvem motivo específico.
- Vincular cada `db-sync-job` à tentativa/lane correspondente. Se essa relação não puder ser demonstrada, não confirmar a limpeza. Considerar bloqueadores relacionados sem removê-los implicitamente.
- A inspeção não chama reconciliadores que alteram status de jobs. A ação de arquivar também não altera jobs pendentes ou em execução.

### 4.3 Arquivo, auditoria e retorno

Preservar os bytes originais do JSON, hash e evidências em `worker-control/recovery`, com ambiente, operador obtido da sessão, horário e resultado. Persistir intenção e arquivo antes da remoção, conferir o conteúdo novamente e permitir concluir uma operação interrompida. Colisões de conteúdo preservam o registro para análise.

Cliques repetidos e concorrentes retornam o mesmo resultado, sem duplicar auditoria de efeito ou remover uma nova unidade. Registrar tentativas recusadas separadamente. O arquivo é recuperável como evidência; sua restauração não será oferecida como ação automática que possa recriar uma posse antiga.

Atualizar a lista e mostrar separadamente registro arquivado, bloqueadores restantes e retomada observada. Só afirmar retomada com nova tentativa ou progresso posterior no PostgreSQL. Sem pendências elegíveis, mostrar que não havia trabalho para demonstrar retomada. A ação não inicia executor para fabricar essa evidência.

## 5. Supervisor sequencial e interrupção autorizada

### 5.1 Fluxo para novas operações

1. Validar artefato imutável, versão, protocolo, recursos e capacidade de retomada antes de fechar a admissão.
2. Identificar serviços ativos e configurações; persistir os pontos de retomada efetivamente suportados e fechar a admissão sob a mesma proteção.
3. Verificar intenções concorrentes de parada/configuração aceitas antes do fechamento. Não reativar algo que o usuário parou.
4. Solicitar drenagem cooperativa. Trabalhos finitos continuam na geração que os iniciou; serviços contínuos encerram seus ciclos e liberam sessões e unidades.
5. Reconciliar apenas unidades com encerramento comprovado; arquivar evidências. Aplicar a política de interrupção somente se autorizada.
6. Confirmar encerramento do supervisor anterior, de seus executores e descendentes responsáveis por trabalho; não confundir guardian de contabilidade com executor de negócio.
7. Após a etapa de esquema/web, quando aplicável, iniciar exatamente uma geração nova; validar SHA completo, instância, prontidão e abertura de admissão.
8. Retomar cada serviço elegível com identidade de comando estável e conferir que permaneceu ativo. Não reiniciar uma segunda vez por perda de resposta.

O checkpoint preserva configuração e retomada suportada, não inventa um cursor interno de negócio. GED e outros robôs sem retomada segura exigem parada explícita antes da operação e ficam indicados para reativação manual. A automação de migrations não remove essa restrição preexistente.

### 5.2 Comando e política

Adicionar ação `workers-update` ao CLI e ao wrapper PowerShell, com parâmetros equivalentes na API/console:

```text
workers-update --environment HOM --sha <versao> --command-id <id> --drain-timeout 600
```

`--interrupt-after-timeout` autoriza explicitamente interromper remanescentes após o prazo. Sem a opção, prazo excedido encerra a tentativa com bloqueadores visíveis e transação recuperável; não inicia a geração nova. O deploy normal usa o mesmo motor e padrão cooperativo.

Revalidar PID, criação e vínculo com a geração imediatamente antes do encerramento; preferir handles de processo validados e contenção existente para reduzir a corrida de reutilização de PID. Nunca usar encerramento por nome ou porta. Proteger slots web, proxy, PostgreSQL e outras gerações.

Após uma sincronização interrompida, confirmar o fim do executor e aplicar a política existente de reprocessamento ou falha à tentativa correta, sob as proteções do banco. Nunca marcar como concluída. Repetir o comando não aumenta tentativas nem duplica efeitos. Jobs com política sem repetição segura ficam falhos ou pendentes de ação conforme o contrato da fila.

### 5.3 SLA e compatibilidade

Corrigir o acompanhamento do poller para repetir falhas transitórias por iteração, com espera limitada e diagnóstico. A limpeza da sessão e do WebDriver deve continuar independente de uma consulta transitória; a unidade só é liberada após prova de encerramento. Falha definitiva ou identidade incerta mantém evidências e motivo, sem sumir com o acompanhamento.

Atualizar o reconciliador periódico para fases sequenciais e manter sua restrição atual a DEV/HOM. Não habilitar um novo watchdog autônomo no MAIN. Operações explícitas usam o mesmo diário e podem ser retomadas sem novo deploy.

Diários antigos em sobreposição recebem tratamento compatível: não iniciar novas gerações, não converter campos silenciosamente e concluir/reconciliar as instâncias existentes pelo estado real antes de abrir uma transação sequencial. Atualizar hashes e testes de compatibilidade do protocolo nos dois repositórios.

## 6. Migrations automáticas sem aprovação por deploy

### 6.1 Descoberta e preparação

- Evoluir o migrador existente para obter automaticamente o plano Django da release alvo e as migrations já aplicadas; recusar plano reverso, histórico inconsistente ou artefato diferente do esperado.
- Remover a exigência operacional de `reviewed-migrations/<sha>.json`. O pipeline gera seu próprio manifesto contendo plano ordenado, hashes dos arquivos envolvidos, SHAs e estado observado. Um JSON legado não pode contornar as novas proteções.
- Sem pendências, registrar etapa dispensada e continuar. Executar essa descoberta também em reutilização de release e quando o web já estiver no SHA alvo.
- Conferir previamente a disponibilidade e o contrato de `migrate_preserving_rbac` na aplicação; manter suas proteções de RBAC, menus, grants e catálogos. Não substituir por `migrate` simples em caso de erro.
- Não executar `makemigrations`, `--fake`, `--fake-initial`, prune ou reversões automáticas no servidor. Alterações de modelo sem migration devem falhar na validação do artefato.

### 6.2 Ordem quando houver pendências

1. Concluir build e verificações que não dependem do esquema novo, antes de interromper atendimento.
2. Executar o checkpoint e a drenagem sequencial do supervisor conforme a seção 5. Se houver bloqueio, não começar a migration.
3. Ativar uma resposta temporária de manutenção no proxy existente, com HTTP 503 e `Retry-After`. Preservar processo do proxy e seus endpoints de controle/saúde; não usar `Manager.shutdown`, que desliga o proxy.
4. Drenar requisições e parar os backends web ativos e de rollback que usam o banco, preservando descritores e intenção para recuperação. Encerrar conexões próprias após a drenagem. Não cancelar sessões do PostgreSQL nem processos externos indiscriminadamente.
5. Adquirir exclusividade de migration por identidade real do banco usando advisory lock de sessão no PostgreSQL, além do lock de ambiente. A sessão que detém a trava pertence ao processo migrador, não somente ao console, para que a perda do controlador não libere exclusividade enquanto a migration continua. Mantê-la até a confirmação do fim do migrador, inclusive quando a resposta for perdida. Isso serializa também dois ambientes que apontem ao mesmo banco.
6. Reconsultar o plano sob a exclusividade e executar automaticamente o comando protegido com schedulers, robôs e hooks de background desabilitados.
7. Confirmar ausência de pendências. Iniciar/validar o web alvo sob manutenção, iniciar o supervisor novo e retomar os serviços elegíveis; somente então devolver o atendimento público.

No caminho exclusivo de supervisor com portal já no alvo e sem pendências, não ativar manutenção nem tocar nos slots web. Se houver pendências, a manutenção é necessária, mas o slot lógico e a versão web já selecionados permanecem os mesmos; processos reiniciados recebem identidades novas. Sem pendências, um deploy web continua usando a troca blue-green normal.

Se o cadastro de ambientes indicar banco compartilhado, coordenar a manutenção e a drenagem dos consumidores gerenciados desse banco antes do DDL. Consumidor não gerenciado conhecido sem contrato de compatibilidade impede a alteração; não presumir que advisory lock serializa leitores ou prova compatibilidade. Registrar sessões bloqueadoras disponíveis e falhar dentro do orçamento se não puder obter a exclusividade SQL necessária, sem finalizar sessões externas.

### 6.3 Limites, repetição e falhas

Adicionar configurações de migration: conexão de 5 s, espera de advisory lock de 30 s, lock SQL de 2 s, instrução SQL de 60 s e orçamento total de 900 s por tentativa. Permitir ajuste pela configuração normal, sem aprovação por release. O orçamento cobre subprocessos, confirmação de término e espera; não depender apenas de `statement_timeout`, pois migrations podem executar Python ou abrir outras conexões.

Aplicar parâmetros no ambiente e conexão do migrador; impor o orçamento ao Job Object do subprocesso. Ao esgotar prazo, cancelar cooperativamente e, após até 15 s, encerrar somente a árvore validada do migrador. Não liberar exclusividade ou começar outro migrador enquanto a identidade/execução anterior estiver incerta. A tentativa registra separadamente tempo excedido e encerramento ainda não confirmado.

Para contenção transitória, permitir até três tentativas, com intervalos de 2 s e 5 s, dentro do orçamento total. Reconsultar `django_migrations` e o plano antes de cada repetição. Só repetir automaticamente erros reconhecidos de contenção/conexão em migrations cuja transação tenha revertido ou cuja aplicação já esteja confirmada.

Uma migration não atômica interrompida ou `RunPython`/`RunSQL` com efeitos externos incertos não será repetida cegamente. Essas migrations devem ter retomada idempotente implementada e testada na aplicação; sem prova, finalizar a tentativa em recuperação necessária e preservar a manutenção. Não prometer exatamente uma execução de efeitos externos arbitrários.

Após alteração de esquema, não restaurar automaticamente o web ou supervisor antigo sem prova de compatibilidade. A recuperação prioriza concluir a versão alvo. Antes de qualquer alteração, um rollback confirmado da tentativa pode restaurar a origem capturada, respeitando paradas manuais e serviços não retomáveis. Rollback de código nunca desfaz banco automaticamente.

O deploy não dependerá de alguém para autorizar ou disparar migrations normais. Erros de migration, conflito de dados, indisponibilidade persistente ou identidade ambígua continuam sendo falhas reais: devem terminar com diagnóstico e recuperação definida, não com sucesso fictício ou espera infinita.

## 7. Finalização do serviço de deploy e observabilidade

- Envolver todos os caminhos do pipeline na mesma finalização: build novo, artefato reutilizado, alvo já ativo, falha antes de promover, migrations, drenagem, cancelamento e exceção inesperada.
- Atualizar consistentemente `run-summary.json`, `deploy-state.json`, `steps.json`, diário blue-green e resposta da API. Não sobrescrever falha de workers com sucesso web ou marcar passos pendentes como sucesso indiscriminadamente.
- Registrar estados terminais da tentativa: sucesso, falha, timeout, cancelamento ou recuperação necessária. Manter a etapa recuperável no diário sem apresentar a tentativa encerrada como ainda executando.
- O dono do lock pode seguir ativo enquanto executa trabalho; lock órfão não será inferido apenas por idade. Na inicialização do console, reconciliar tentativas sem executor por PID/criação e diário, sem lançar outra operação se o executor estiver incerto.
- Expor no console: fase, prazo restante, migrations aplicadas/pendentes, manutenção, bloqueadores, logs e identidade da operação. Consultar a mesma operação após perda de conexão.
- Auditar separadamente jobs concluídos, interrompidos, reenfileirados/falhos, serviços retomados e pendências manuais. Logs não incluem credenciais ou tokens.

## 8. Implementação e validação por etapas

1. Criar worktrees separadas dos dois repositórios a partir das bases commitadas atuais e registrar SHAs. Preservar trabalho local, sem incluir dados, configurações pessoais ou alterações de terceiros.
2. Implementar o diagnóstico compartilhado, recibos e API/tela de arquivamento; validar antes de oferecer a ação.
3. Implementar supervisor sequencial, retomada, SLA e interrupção autorizada; adaptar reconciliador e compatibilidade de diários antigos.
4. Implementar coordenador de manutenção/migrations automáticas e finalização única do pipeline; integrar com o motor sequencial, sem caminhos alternativos que ignorem migrations.
5. Executar testes unitários, API, interface e integrações Windows com Job Objects e PostgreSQL exclusivo de teste. SQLite não substitui testes de travas e DDL.
6. Atualizar runbook, comandos, configurações e relatório de evidências. Entregar commits separados por etapa e repositório, prontos para revisão, sem push ou implantação automática.

### Matriz mínima de testes

| Área | Cenários e resultado obrigatório |
| --- | --- |
| Órfãos | Confirmado, PID reutilizado, descendente vivo, trava ocupada, job em execução, banco indisponível, registro legado sem prova: somente confirmação completa permite arquivar |
| Concorrência | Geração/conteúdo alterado entre consulta e clique; dois operadores; clique repetido; falha entre arquivo e remoção: preservar unidade nova e concluir um único efeito |
| Autorização | Administrador válido, sessão bloqueada, usuário não autorizado e caminhos emergenciais: servidor aplica política vigente e atribui operador real |
| Lanes | `high`, `middle`, `low`, `quality`, lane descoberta pelo contrato e registro sem correlação: nenhuma liberação baseada em lista fixa ou suposição |
| Supervisor | Job longo termina na geração original; nova só inicia após encerramento; timeout sem autorização não mata; timeout autorizado só interrompe geração antiga |
| Cancelamento de job | Job cancelado libera sua unidade somente após encerramento comprovado; não bloqueia a drenagem nem é recriado pela retomada |
| Identidades | PID reutilizado antes do clique/encerramento, processo inacessível, descendente escapado ou sem prova: preservar bloqueio e terceiros |
| SLA | Falha transitória de consulta, falha de quit/stop, navegador encerrado com lease ativa: limpeza continua e registro só sai com prova |
| Retomada | Novo supervisor falha ao iniciar, RPC perde resposta, diário falha após efeito, orquestrador é interrompido: mesma identidade sem duplicar |
| Robôs | GED ativo bloqueia preparação; parada manual não vira retomada automática; configurações e pontos suportados são preservados |
| Sem migrations | Plano vazio, release reutilizada e portal já no alvo: finaliza tentativa e preserva slots/proxy no caminho exclusivo de supervisor |
| Migrations normais | Criação/alteração de tabela, dependências e preservação de RBAC/catálogos: aplicação automática sem arquivo de aprovação, sem pendências ao iniciar |
| Manutenção | Requisição longa e conexão ociosa próprias são drenadas; proxy permanece ativo; tráfego só volta após prontidão; supervisor antigo não reabre conexões |
| Banco concorrente | Dois deploys para o mesmo banco, trava transitória e sessão externa bloqueadora: um migrador, retries limitados e diagnóstico sem matar sessão externa |
| Falhas SQL | Lock timeout, statement timeout, erro de dados e queda de conexão: tentativa termina com erro e estado de recuperação consistente |
| Efeitos parciais | Resposta perdida após commit, migration atômica revertida, não atômica interrompida e efeito externo incerto: não duplicar nem fingir conclusão |
| Orçamento | Migration Python travada, subprocesso filho, timeout e interrupção do console: término por identidade, sem migrador concorrente e sem status eterno |
| Rollback | Esquema alterado seguido de falha de candidato: impedir retorno automático incompatível; manutenção e evidências permanecem |
| Legado | Diário antigo em sobreposição e aprovação JSON antiga: compatibilidade explícita sem iniciar terceira geração ou ignorar proteções |
| Resultado | Todos os caminhos do pipeline atualizam status, timestamps, passos, erro, logs e recibos, inclusive retornos antecipados |

### Aceite em homologação isolada

Usar jobs sintéticos identificados, filas com pendências conhecidas e migrations de teste. Demonstrar um deploy com mudança de tabela sem preparação manual de aprovação, manutenção automática e retorno do atendimento. Repetir após timeout com a mesma identidade e demonstrar ausência de duplicação. Comprovar retomada da fila por tentativa/progresso posterior no banco e distinguir do simples arquivamento.

## 9. Entrega e limites operacionais

- Documentar o comando normal, atualização exclusiva, autorização de interrupção, consulta da operação e recuperação com o mesmo ID.
- Documentar prazos, manutenção temporária, resultados terminais e como localizar `migrations.log`, recibos e auditoria.
- Registrar claramente testes executados, falhos, bloqueados ou não executados; anexar evidências sem dados reais.
- Nenhum teste ou implementação acessa o MAIN, seu banco, filas ou processos. Configurações com o nome MAIN em fixtures devem apontar exclusivamente para diretórios, portas e banco sintéticos.
- Não publicar no MAIN, não fazer push automaticamente, não instalar serviços ou reiniciar o Windows. A implementação foi autorizada posteriormente pelo usuário; publicação e implantação continuam fora desta execução.

### Ajuste de escopo conservador na implementação

A execução automática de migrations cobre o ambiente selecionado. Se for detectado outro ambiente ativo conhecido no mesmo banco, a operação recusa a alteração antes da manutenção. Não foi habilitada a atualização conjunta de múltiplos ambientes nem foi presumida compatibilidade do código dos demais consumidores. Esse cenário exige um procedimento conjunto homologado; o restante do plano não autoriza interromper outro ambiente implicitamente.

## 10. Conferência de completude

- [x] Decisão do usuário: supervisor sequencial também no deploy normal.
- [x] Decisão do usuário: ação de órfãos para administradores do console.
- [x] Decisão do usuário: migrations automáticas sem aprovação operacional por deploy.
- [x] Reavaliação do plano sobre `57f135b`, incluindo migrador trazido pela master.
- [x] Arquivamento distinto de cancelamento de jobs e de encerramento de processos.
- [x] Prova por PID/criação, descendentes, contenção, lane e PostgreSQL; ambiguidade preservada.
- [x] Supervisor, SLA, interrupção autorizada, exclusividade e retomada cobertos.
- [x] Migrations ordenadas antes do novo código; manutenção, limites, efeitos parciais e rollback cobertos.
- [x] Finalização do serviço de deploy em todos os caminhos, incluindo reutilização.
- [x] Testes e procedimento de homologação definidos; nenhuma validação futura apresentada como já executada.
