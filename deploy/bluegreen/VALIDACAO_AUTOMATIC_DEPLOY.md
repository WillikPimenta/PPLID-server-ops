# Entrega e validação local — deploy automático

## Código entregue

Branch local nos dois repositórios: `feat/automatic-deploy`.

- Operações: implementação em `714abaf` e regressões adicionais em `c97cc0c`, sobre `57f135b` (master integrada em `d056bb7`).
- Aplicação: `62f8fa01`, seguido da integração da main remota `218ff8d6` pelo merge `045476c1` e da validação das quatro lanes em `076c561b`.
- Checkouts originais preservados. Nenhum push, deploy, migration, cancelamento ou consulta de banco do MAIN real foi executado.

Procedimento completo: [AUTOMATIC_DEPLOY.md](AUTOMATIC_DEPLOY.md). Plano atualizado: [PLANO_SUPERVISOR_FILAS_MIGRATIONS_AUTOMATICAS.md](../../PLANO_SUPERVISOR_FILAS_MIGRATIONS_AUTOMATICAS.md).

## Causas e correções

1. O caminho atualizado de migrations dependia de aprovação JSON por versão. O caminho antigo sem aprovação recusava o candidato no preflight. A promoção agora descobre o plano, gera manifesto e vínculo do banco automaticamente, faz manutenção, executa o comando protegido e só publica após validação. O executor antigo foi desabilitado para evitar dois caminhos concorrentes.
2. Alguns retornos por reaproveitamento de release não passavam pela finalização central do pipeline. Agora toda tentativa registra executor com PID/criação, resultado, término e passos. O console distingue controlador perdido de trabalho filho ainda possivelmente ativo.
3. O acompanhamento do SLA podia terminar por erro transitório de inspeção e abandonar a finalização da sessão/lease. Agora repete a inspeção sem desprender a sessão antes de comprovar a limpeza.
4. Registros de execução precisavam de correlação com a tentativa de negócio e de prova conjunta de processos, árvore, lane e banco. A nova consulta é sem mutação; a ação revalida e arquiva bytes originais e evidências, sem cancelar jobs ou processos.
5. A política nova exige troca sequencial. O supervisor anterior drena primeiro; a nova instância tem versão e identidade verificadas antes da retomada. Falha antes da prontidão pode ser recuperada pelo mesmo ID sem criar uma segunda instância viva.
6. A interrupção explicitamente autorizada usa Job Object e PID/criação da geração antiga. Os jobs afetados seguem a política existente de reprocessamento/falha com auditoria idempotente, nunca conclusão fictícia.

## Resultados

As linhas abaixo são conjuntos de validação, com sobreposição entre algumas regressões. Não somar como total de testes distintos.

| Conjunto | Resultado | Evidência local em `.local/` |
| --- | --- | --- |
| Protocolo, supervisor, órfãos, migrations, pipeline e console | 137 aprovados | `automatic-deploy-final-regression-15` |
| Proxy, manutenção, supervisor sequencial e controles manuais com processos reais | 10 aprovados | `automatic-final-runtime-17` |
| Arquivamento, autenticação, controlador perdido e recuperação da publicação | 19 aprovados | `automatic-final-edges-18` |
| PostgreSQL: DDL automático, exclusividade, timeout SQL/Python e resposta perdida | 7 aprovados, incluindo uma suíte encapsulada da aplicação | `automatic-postgresql-final-12` |
| PostgreSQL: efeito parcial de migration não atômica, sem replay | 1 aprovado | `automatic-nonatomic-14` |
| PostgreSQL: identidade do banco e regressões do manifesto | 6 aprovados | `automatic-database-binding-23` |
| Aplicação integrada à main: fila, quatro lanes e preservação de RBAC no PostgreSQL | 18 aprovados dentro da integração | `automatic-rbac-postgresql-19/test_real_application_queue_pr0/application-queue-tests.log` |
| Aplicação integrada à main: SLA e cancelamento em SQLite em memória | 8 aprovados | execução Django com `config.settings_supervisor_tests` |
| Interface: supervisor, órfãos, repetição em HTTP LAN e progresso | 13 aprovados | runner Node dos arquivos `supervisor-controls`, `worker-drain` e `deploy-progress` |
| Contrato de login administrativo e recusa de acesso à API de órfãos | 8 aprovados | `automatic-permission-http-28` |
| Inicialização de módulos sem PYTHONPATH e controlador encerrado | 5 aprovados | `automatic-console-import-22` |
| Estado público com campos privados ou diário inválido | 5 aprovados | `automatic-public-status-25` |
| Recuperação periódica DEV, roteamento, recursos, build e manutenção | 47 aprovados na rodada ampla; 3 expectativas antigas corrigidas e aprovadas na reexecução | `automatic-full-regression-26` e `automatic-routing-resource-29` |

Também passaram: verificação de sintaxe Python/JavaScript, `git diff --check`, comparação normalizada dos protocolos dos dois repositórios e `makemigrations --check --dry-run --noinput` da aplicação integrada à main, sem mudanças detectadas.

Falhas iniciais de fixtures foram corrigidas: representação de AutoField no projeto mínimo de migrations, expectativa histórica de sobreposição, captura de saída do pg_ctl no Windows, preflights simulados de testes exclusivos de roteamento e exigência antiga de não gerar resumo de tentativa quando recursos são insuficientes. O novo contrato exige registrar também essa recusa, preservando a proibição de iniciar processos/build. Os dois laboratórios PostgreSQL interrompidos durante o ajuste da captura foram encerrados pelo diretório exclusivo; os laboratórios finais encerram seus clusters em fixture de teardown.

## Cobertura de comportamento

- Job longo preservado na versão de origem; nova geração só começa após a saída comprovada.
- Cancelamento sem recriar o job e reprocessamento de tentativa interrompida sem incrementar tentativas repetidamente ou marcar sucesso.
- Órfão confirmado, PID reutilizado, descendente vivo, lane ocupada, job em execução, mudança de geração/conteúdo, acesso negado e clique repetido.
- Arquivo escrito antes da remoção; recuperação após interrupção entre as duas etapas; cliques concorrentes referenciam o mesmo efeito.
- Falha transitória do poller, navegador encerrado com registro ativo e limpeza com prova de descendentes.
- Falha ao iniciar candidato, resposta RPC perdida, interrupção do controlador e retomada com a mesma instância/comando.
- HTTP 503 temporário durante alteração de esquema, proxy preservado, retorno validado e restauração da manutenção quando a publicação perde confirmação.
- PostgreSQL com advisory lock ocupado, linha de posse travada, job running, tentativa alterada e quatro lanes descobertas pelo contrato da release.
- Migration parcialmente aplicada ou com efeito externo incerto não é repetida cegamente; mudança de banco após planejamento recusa DDL.

## Limites e implantação

- Não houve validação no ambiente de produção nem recuperação dos registros reais dos incidentes. Unidades legadas sem prova suficiente continuam bloqueadas.
- Banco compartilhado com outro ambiente ativo é recusado por este deploy isolado. Orquestração conjunta de múltiplos ambientes não foi habilitada. O plano registra esse ajuste conservador.
- GED continua exigindo parada explícita e reativação manual. Na transição a partir de releases sem recuperação de tentativas interrompidas, jobs BI devem drenar cooperativamente.
- Antes de produção: integrar os commits dos dois repositórios, homologar o pacote e alinhar o caminho/revisão dos wrappers fixados no servidor. Não editar a release em execução.
- Migrations automáticas não exigem variável nova ou aprovação por deploy. Os limites opcionais ficam em `blueGreen.migrations`. Erros reais de dados ou identidade terminam com falha/recuperação necessária, não sucesso artificial.

## Como distinguir os resultados

| Resultado | Evidência |
| --- | --- |
| Concluído | Status `done` da tentativa no painel/fila BI, com horário de término |
| Interrompido | Recibo em `worker-control/recovery/interruptions` e resultado correspondente em `BotDbSyncRecovery` |
| Reenfileirado | Auditoria `requeued`, tentativa original preservada e job `pending`; a próxima claim segue a fila normal |
| Falho | Política existente retornou `failed`; não há status de conclusão artificial |
| Serviço retomado | Nome em `worker-update.json.resumed` e validação de atividade na geração nova |
| Pendente | Job ainda pendente ou bloqueador preservado, com motivo no console/diário |
| Fila retomou | Nova tentativa ou progresso posterior ao arquivamento, observado no PostgreSQL; arquivar sozinho não comprova retomada |

O console mostra a ação nos detalhes do ambiente, seção **Registros de execução órfãos**. Para homologar a retomada, enfileirar apenas jobs sintéticos identificados, executar a recuperação autorizada de um registro confirmado e observar início/progresso posterior na mesma lane, sem reiniciar o PC ou iniciar jobs extras pela ação de arquivamento.

## Correção posterior: diagnóstico de inicialização do console

O checkout local não possuía `OPS_SESSION_SECRET`, já obrigatória para sessões administrativas. A falha era escondida pelo uso de `pythonw.exe`, e o PowerShell mostrava apenas exit code 1. A chave foi configurada somente no arquivo local ignorado pelo Git, sem exibir seu valor.

O launcher agora redireciona a saída do processo oculto para logs com rotação de 2 MiB e duas cópias, incluindo exceções de importação e configuração. O script informa o caminho e as últimas linhas quando a inicialização falha. Não altera ou regenera chaves existentes.

Validação: 15 testes aprovados de launcher Python/Pythonw, execução do PowerShell com servidor falso, restart e autenticação. A configuração e a chave locais foram validadas sem iniciar coletores, pois o arquivo local tem MAIN habilitado. Nenhum acesso ao MAIN foi necessário.
