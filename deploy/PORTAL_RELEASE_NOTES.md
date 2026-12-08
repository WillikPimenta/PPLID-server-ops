# Notas de atualização no deploy do Ops Console

## Fluxo real e integração

O Console chama `server_ops.action_redeploy` → `deploy/run_pipeline_locked.ps1`, que seleciona a estratégia antes de adquirir o mutex legado:

- **Blue-green:** `deploy.bluegreen.cli.pipeline` → `Manager.promote`. A publicação foi adicionada após a observação de saúde pública, sincronização da release ativa e conclusão dos workers. A repetição da mesma release também passa pelo hook. Para migrations, a chamada ocorre depois de `SchemaDeploy.execute/resume` concluir; a recuperação de transações interrompidas usa o mesmo ponto.
- **Primeira ativação:** `Manager.activate` confirma a saúde pública após a troca antes de publicar.
- **Legado:** `deploy/promote_release.ps1` chama o hook depois do health check, incluindo o retry de saúde já existente. Não depende de `scripts/deploy/deploy_env.ps1` do portal.
- **Rollback:** `Manager.rollback` e `deploy/rollback_release.ps1` usam o manifesto da versão restaurada após confirmar saúde. O comando do portal conserva a associação e o limite original de edições; o hook não apaga edições nem recibos.

Build, prepare, preview e falhas anteriores à conclusão não publicam. Falhas das notas ficam fora do tratamento de rollback do deploy.

## Artefato e execução

`deploy/portal_release.py` lê `frontend/dist/portal-updates.json`, `frontend/dist/version.json` e `meta.json` da release física ativa em `deploy/<ENV>/releases/<sha>`. Exige igualdade literal das versões frontend e correspondência com o `shaFull` do artefato. Passa exatamente a versão do manifesto a `--app-version`, sem converter entre SHA completo e abreviado.

O subprocesso usa `backend/.venv/Scripts/python.exe` da release ativa. `portal_release_runner.py` utiliza o mesmo `load_environment` do processo web: lê `backend/.env`, cria o snapshot para o bootstrap, define `PPLID_ENVIRONMENT` e `config.settings`, e executa:

```text
manage.py publish_portal_release --manifest <manifesto ativo> --environment <ENV> --app-version <versão literal> --skip-checks
```

As configurações e credenciais de banco vêm do destino. Os flags web-only evitam iniciar schedulers. As notas vêm integralmente do manifesto; não há interpretação de branches ou geração de conteúdo. Toda repetição chama o comando idempotente do portal, inclusive em rollback, sem substituir suas regras por um cache local.

## Empacotamento

`build_staging.ps1` constrói o frontend dentro da release. `deploy/lib/deps_cache.ps1::Copy-PplidCrossEnvArtifacts` já copia `frontend/dist` inteiro com `robocopy /E`, incluindo o manifesto e `version.json`. O hook não lê o diretório compartilhado de assets do Caddy.

`Test-PplidPortalManifest` confere os arquivos após build/cópia e na reutilização de release pronta quando o comando do portal existe. Arquivo ausente ou divergente impede validar esse build. O build fixa e restaura `VITE_APP_VERSION` com o SHA alvo. Releases históricas sem o comando continuam construíveis; se ativadas sem manifesto/comando, ficam com notas pendentes, sem desfazer o deploy.

## Pendência e retentativa

O estado independente fica em `deploy/<ENV>/portal-release.json`: `phase=published` ou `pending`. Em falha, registra **“deploy concluído, notas pendentes”**. O log fica em `logs/runs/<runId>/portal-release.log`; tentativas sem run ID usam `logs/portal-release.log`. O Console expõe os campos públicos do recibo e inclui o log das notas na consulta/download da execução.

Os detalhes do ambiente/deploy mostram a pendência e o botão **Tentar publicar notas novamente**, via `POST /api/v1/actions/notes-retry/<ENV>`, com sessão desbloqueada e auditoria. Alternativa no ambiente de validação:

```powershell
powershell.exe -NoProfile -File .\deploy\retry_portal_release.ps1 -Environment HOM
```

A ação adquire o mesmo mutex do deploy, lê a versão ativa e confirma saúde. Não executa build, troca de versão, migrations, start ou stop. No blue-green recusa transações de schema/workers incompletas; no legado exige estado idle e `current` correspondente a `activeSha`. A API não aceita SHA ou manifesto arbitrários.

## Validação sem produção

Testes sintéticos, sem banco do portal ou serviços reais:

```powershell
python -m pytest tests/bluegreen/test_portal_release.py -q -p no:cacheprovider
$env:PYTHONPATH = "$PWD\ops-console"
python -m pytest ops-console/tests/test_portal_release_retry.py ops-console/tests/test_bluegreen_safety.py ops-console/tests/test_overview_actions.py -q -p no:cacheprovider
node ops-console/tests/supervisor-controls.test.mjs
node ops-console/tests/portal-notes.test.mjs
```

Cobrem versões completa/abreviada, ambiente e Python, bootstrap com configuração sintética, falha/timeout, divergências de artefato, saúde negativa, transações incompletas, ordem após ativação/saúde/workers, migrations, repetição e rollback. A idempotência real no banco é responsabilidade do comando do portal e deve ser homologada em banco isolado; estes testes simulam o comando.

Em HOM isolado com o portal da branch `feat/notas-atualizacao-20261208` e banco de testes:

1. **Publicação:** registrar contagens de `PortalRelease`, `PortalReleaseEntry`, `PortalReleaseDeployment` e `PortalReleaseRead` para `hom`; fazer um deploy autorizado no laboratório. Confirmar saúde, `phase=published`, versão literal em `frontend_version` e notas inéditas no portal.
2. **Repetição:** tentar publicar novamente e repetir o deploy da mesma release. Contagens de edições, entradas, associações e recibos devem permanecer iguais.
3. **Sem notas novas:** outra versão com apenas IDs conhecidos deve registrar sua associação sem criar edição ou repetir aviso.
4. **Falha:** em artefato de laboratório, provocar falha do comando, por exemplo mais de 50 notas inéditas. Confirmar deploy saudável, pendência e log. Resolver a causa conforme o contrato do portal e usar a retentativa, sem novo build ou troca de slot. Timeout e indisponibilidade também são simulados nos testes automatizados.
5. **Rollback:** restaurar versão anteriormente publicada; confirmar que associação, limite de edições e recibos originais permanecem iguais.
6. **Barreiras:** build isolado/preview e deploy com saúde negativa não podem publicar o manifesto candidato.

Esta implementação não executa deploy, merge, publicação em produção ou alteração de processos existentes.

## Laboratório executado em 08/12/2026

Foi gerado um build Vite real do portal no commit `841e6ebc5d662ea136b493d9f066a1d00a0051bf`, com versão literal `841e6ebc` e 7 notas. Em um cluster PostgreSQL 14 exclusivo, o hook executou o comando real e criou 1 edição, 7 entradas e 1 associação de versão para HOM. A repetição preservou essas contagens e um recibo de leitura. Ao interromper somente o banco temporário, a publicação ficou pendente; após reiniciá-lo, a retentativa concluiu sem duplicações e sem novo build. O manifesto permaneceu inalterado.

O laboratório usa configurações Django mínimas, com os modelos, migrations e comando reais de notificações. Não executa o deploy completo nem importa as configurações ou credenciais dos ambientes reais. O checkout original permaneceu intacto. A primeira preparação identificou uma dependência do catálogo de rotas, incluída na cópia isolada antes da execução aprovada.

Scripts opcionais para reproduzir em um novo diretório dentro de `.local`:

```powershell
python tests/bluegreen/run_portal_release_lab.py --source C:/Users/c93123a/PPLID --lab .local/portal-release-lab-novo
python tests/bluegreen/serve_portal_release_demo.py --lab .local/portal-release-lab-novo --port 5188
```

O primeiro script usa o commit em `FETCH_HEAD` do repositório de origem, as dependências frontend já instaladas e os binários PostgreSQL 14 locais; encerra seu banco ao terminar. O segundo recompõe os componentes Vue originais do histórico/modal, expõe o status e a retentativa do Console em uma página identificada como laboratório e mantém o banco temporário ativo durante a demonstração. A API visual é um adaptador local, sem a autenticação/navegação do portal completo. Dados, relatórios, imagens, perfis de navegador e artefatos gerados ficam em `.local` e não são versionados.
