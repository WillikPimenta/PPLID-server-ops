# Supervisor sequencial, registros órfãos e migrations automáticas

Implementação desenvolvida em worktrees isoladas, sem acessar MAIN. Não houve push nem implantação. A ativação em produção depende da integração dos dois repositórios e da homologação do pacote final.

## O que muda

- Novas atualizações encerram a geração antiga antes de iniciar a nova. Diários antigos em sobreposição continuam reconhecidos para concluir a recuperação sem iniciar outra geração.
- O deploy descobre e aplica migrations automaticamente; não exige `reviewed-migrations/<sha>.json`. A proteção de RBAC, menus, grants e catálogos continua obrigatória.
- Com migrations pendentes, a operação drena workers, publica manutenção HTTP 503, drena o web, migra o PostgreSQL e valida a versão nova antes de reabrir atendimento. O processo do proxy permanece ativo.
- Sem migrations, a troca web continua blue-green. Se o portal já estiver no alvo, atualizar apenas o supervisor preserva os slots e o proxy.
- Timeout e falha encerram a tentativa com erro e deixam um diário recuperável. O console não deve continuar apresentando o controlador encerrado como execução ativa.

## Pré-requisitos

Atualizar operações e aplicação como um pacote compatível. O protocolo de `deploy/bluegreen/worker_protocol.py` deve corresponder ao `automacoes/app/core/worker_drain.py` da aplicação; hashes históricos conhecidos continuam aceitos para a transição conservadora.

Manter a configuração blue-green e a confirmação de propriedade já existentes. Conferir se os wrappers usados no servidor apontam para o caminho e revisão homologados de operações: os wrappers versionados de MAIN usam `C:\PPLID\ops` e exigem uma revisão que inclua `01e673f`, com a compatibilidade do protocolo de workers. Se a tarefa do servidor chama uma cópia em `C:\PPLID\config`, atualize essa cópia com o wrapper versionado.

O comando `migrate_preserving_rbac` deve existir na release. Não existe fallback para migration sem proteção. Modelos sem migration, histórico inconsistente e plano reverso impedem o deploy antes da parada.

GED e robôs sem retomada segura exigem parada explícita e reativação manual. A opção de interrupção não transforma uma execução sem checkpoint em retomada segura.

## Comandos

Usar sempre a configuração explícita do ambiente. Exemplos abaixo são de HOM, para configuração de homologação isolada:

```powershell
python -m deploy.bluegreen.cli pipeline --machine-config C:\LAB\machine.json --environment HOM --sha <sha> --run-id <run>
python -m deploy.bluegreen.cli status --machine-config C:\LAB\machine.json --environment HOM
python -m deploy.bluegreen.cli recover --machine-config C:\LAB\machine.json --environment HOM
```

Atualização exclusiva de supervisor, com release já construída e esquema atualizado:

```powershell
python -m deploy.bluegreen.cli workers-update --machine-config C:\LAB\machine.json --environment HOM --sha <sha> --command-id <32-hex> --drain-timeout 600
```

Para autorizar a interrupção dos remanescentes depois do prazo, acrescentar `--interrupt-after-timeout`. A autorização é gravada no diário. Sem essa opção o timeout preserva o trabalho e não inicia a geração seguinte. O mesmo parâmetro está disponível no pipeline e no wrapper `deploy/bluegreen.ps1` como `-InterruptAfterTimeout`.

Após perda de resposta ou timeout, consultar e repetir a mesma versão e identidade. Não criar outro ID para contornar uma execução incerta. A autorização de interrupção pode ser acrescentada explicitamente ao mesmo comando. Parâmetros conflitantes são recusados.

O término forçado valida PID, criação, geração e associação ao Job Object antes de sinalizar. Pode encerrar o supervisor antigo preso em limpeza, além de seus subprocessos comprovadamente contidos. Não encerra Windows, PostgreSQL, proxy, slots web ou outra geração.

Na primeira atualização a partir de uma release antiga sem `recover_interrupted_attempt`, interrupções de jobs BI são recusadas antes de sinalizar os processos. Usar drenagem cooperativa nessa transição. Não inferir recuperação de tentativas legadas sem correlação. Depois de comprovado o encerramento, a implementação nova usa a política existente da fila para reprocessar ou falhar a tentativa; nunca a marca concluída.

## Console e API

Em detalhes do ambiente, junto aos controles do supervisor:

- **Atualizar supervisor** recebe o SHA de uma release instalada. A autorização de interrupção após 600 s é uma opção explícita, desligada por padrão.
- **Registros de execução órfãos** permite consultar unidades `db-sync-lane:*` e `db-sync-job` sob demanda. Mostra classificação, geração, identidade e evidências.
- **Cancelar registro órfão** é oferecido somente para órfão confirmado e executado sob a autorização administrativa normal do console. Arquiva o registro; não cancela o job de negócio, não termina processos e não reinicia serviços.

Rotas autenticadas:

```text
GET  /api/v1/supervisor/{ambiente}/orphan-records
POST /api/v1/actions/supervisor/{ambiente}/orphan-records/archive
POST /api/v1/actions/supervisor/{ambiente}  (operation: update)
```

O arquivamento recebe `commandId`, `recordId` e `fingerprint`. A impressão digital inclui a geração observada. O servidor revalida sob admissão, trava de arquivo e advisory locks PostgreSQL de todos os slots suportados da lane, além dos registros de posse e jobs. Ocupação ou dúvida preserva a unidade.

Arquivo e auditoria contêm os bytes originais em base64, hash, operador e evidências. A evidência de árvore vazia também é persistida para liberar registros descendentes sem depender da presença posterior do nome do Job Object. Cliques repetidos retornam o resultado existente.

A consulta posterior distingue arquivamento, outros bloqueadores e retomada observada por uma tentativa com início posterior no PostgreSQL. Sem essa observação, não declara que a fila retomou. Não inicia executores para produzir a evidência.

## Limites de migrations

Opcionalmente ajustar `blueGreen.migrations` da configuração normal:

```json
{
  "connectSeconds": 5,
  "advisorySeconds": 30,
  "lockMilliseconds": 2000,
  "statementMilliseconds": 60000,
  "totalSeconds": 900
}
```

Esses são os padrões; não é necessário ativar variável nova para migrations automáticas. A sessão do migrador mantém o advisory lock, inclusive quando o controlador desaparece. Aliases de rede do mesmo banco usam a mesma chave PostgreSQL.

Contenção transitória reconhecida pode ter até três tentativas, com intervalos de 2 s e 5 s, dentro do orçamento. O plano e o histórico são reconsultados. Não repetir automaticamente migrations não atômicas ou com efeitos de dados/externos incertos. Aplicação parcial fica documentada e a manutenção permanece até recuperação segura.

Ao exceder o orçamento, solicitar cancelamento, aguardar até 15 s e encerrar apenas o Job Object comprovado do migrador. Descendentes sem confirmação impedem outro migrador. Nenhum caminho usa `--fake` ou desfaz automaticamente esquema/dados.

Um deploy de ambiente isolado recusa bancos compartilhados com outro ambiente ativo conhecido. A implementação não para nem atualiza outro ambiente implicitamente. Ambientes que compartilham banco exigem definir e homologar um procedimento conjunto; essa orquestração de múltiplos ambientes não está habilitada por esta entrega. Consumidores externos e locks persistentes também podem impedir a conclusão, com falha limitada e evidência preservada.

## Recuperação e evidências

### Ensaio antes da manutenção

Configure `blueGreen.migrations.rehearsal` no ambiente que deve executar o ensaio. O PostgreSQL de teste deve escutar em `127.0.0.1` e pertencer a um cluster separado dos ambientes ativos. Use um template sanitizado com o mesmo esquema e as mesmas migrações aplicadas que o banco alvo. Inclua registros sintéticos representativos de perfis, permissões e catálogos. Atualize o template quando o histórico do alvo mudar. O usuário do ensaio precisa de permissão para clonar o template e remover os bancos que ele próprio criar.

```json
{
  "requireRehearsal": true,
  "rehearsal": {
    "port": 55467,
    "user": "pplid_trial",
    "template": "main_sanitized",
    "passwordEnv": "PPLID_REHEARSAL_MAIN_PASSWORD"
  }
}
```

`passwordEnv` é opcional quando a instância local usa outra autenticação. Configure a variável na conta que executa o pipeline. Mantenha o cluster isolado e sem credenciais ou acesso a serviços de produção. O subprocesso valida o histórico e o plano, aplica o comando protegido em um banco temporário e descarta o clone. Falhas bloqueiam a promoção com o portal e os workers ainda em atendimento. Com `requireRehearsal: true`, configuração ausente também bloqueia. Ambientes que ainda não têm template configurado exibem a etapa como ignorada.

O arquivo `migration-rehearsal.log` aparece no Console. Se houver encerramento forçado do processo, confira `migration-operations/<id>/rehearsal/clone.json` para localizar um eventual clone remanescente no cluster isolado.

### Retorno da versão anterior

Após falha no banco alvo, o retorno automático exige uma falha com código SQL identificável, operações de esquema nativas e atômicas no plano inteiro, o fim comprovado do migrador e duas leituras concordantes da identidade, histórico e plano. O Console mantém a tentativa como falha, restaura o web anterior e reutiliza o checkpoint do supervisor, quando houver. Falhas com aplicação parcial, operações Python/SQL arbitrárias ou evidência incompleta preservam a manutenção e o diário para recuperação.

- `worker-update.json`: fase sequencial, origem/destino, autorização, serviços capturados e retomados.
- `schema-deploy.json`: ponto exato da manutenção e atualização de esquema, sem voltar automaticamente a código antigo após mudança de banco.
- `migration-operations/<id>/`: manifesto automático, hash das migrations, identidades do processo, contabilidade, resultado e log. Resposta perdida após commit reutiliza o recibo.
- `worker-control/recovery/`: originais de unidades, resultados de arquivamento e interrupções por geração.
- `queue-interruption/<id>/`: reconciliação de jobs interrompidos, com auditoria de negócio em `BotDbSyncRecovery`.
- `logs/runs/<run>/run-summary.json`, `steps.json` e `migrations.log`: resultado da tentativa e saída da migration, disponíveis pelo fluxo normal de logs do console após a etapa.

Os snapshots de ambiente e arquivos completos são privados: não copiar para tickets ou logs públicos. A API expõe apenas o resumo permitido e evidências sem tokens de admissão.

Na inicialização, o console identifica controladores encerrados por PID/criação e finaliza a tentativa como perdida, sem declarar que o trabalho filho terminou. A retomada consulta os diários e a contabilidade antes de qualquer novo lançamento.

Não apagar JSONs, reabrir admissão em quiescing ou mudar SHA para escapar de um bloqueio. Em falha de migration posterior a DDL, conservar manutenção e concluir a versão alvo; rollback de código não reverte banco. Erros de dados e efeitos incertos precisam ser corrigidos na aplicação ou recuperados com evidência, não ocultados por sucesso fictício.

## Validação local

Testes abrangem protocolo, registros órfãos, geração alterada, PID reutilizado, autorização, idempotência, SLA, cancelamento, atualização sequencial, falha de startup, manutenção/retomada do portal e interrupção autorizada de árvores Windows.

Integrações PostgreSQL usam cluster próprio em `127.0.0.1`, porta exclusiva, usuário e bancos sintéticos, incluindo modelos reais da fila. Cobrem DDL automático, disputa entre migradores, locks de lane e linha, recuperação após timeout, resposta perdida após commit, SQL demorado e migration Python travada. Os comandos de encerramento usam exclusivamente o diretório do cluster criado pelo teste.

O relatório de execução desta entrega registra os resultados finais e os caminhos dos laboratórios. A homologação do pacote integrado em servidor continua sendo necessária antes de produção.
