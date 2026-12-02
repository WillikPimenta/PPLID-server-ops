# Conexoes PostgreSQL no blue-green

Os novos slots web usam `POSTGRES_CONN_MAX_AGE=0` no snapshot de ambiente.
Ao concluir ou fechar uma resposta, o wrapper fecha todos os aliases Django
na propria thread que atendeu a requisicao. A resposta em streaming termina
antes desse fechamento. Falhas da aplicacao e fechamento antes do primeiro
bloco tambem liberam os recursos. Readiness e verificacao inicial de migracoes
fecham suas conexoes em `finally`.

Assim, o processo anterior pode continuar aquecido para rollback sem manter
uma conexao ociosa por thread apos as requisicoes. Nao se encerra nenhuma sessao
PostgreSQL por PID. Sockets HTTP do Waitress nao sao conexoes de banco.

## Orcamento explicito

O objeto opcional `blueGreen.databaseConnectionBudget` aceita cinco inteiros:

| Campo | Significado |
| --- | --- |
| `maxConnections` | Limite real do PostgreSQL, confirmado no servidor |
| `reservedConnections` | Reserva para administracao e demais consumidores |
| `aliasesPerWebThread` | Aliases que podem abrir conexoes nesse PostgreSQL por thread, incluindo cache compartilhado |
| `backgroundConnections` | Pico agregado de supervisores, robos, workers, aliases, heartbeats e sessoes de advisory lock |
| `maintenanceConnections` | Build, migracoes, verificacoes e operacao durante o deploy |

A validacao reserva `2 * (backendThreads + 2 + 4) * aliasesPerWebThread` para os
dois slots com suas duas threads de readiness do backend e quatro threads do
frontend (que tambem podem executar a verificacao de banco), somando background, manutencao e
reserva. O carregamento da configuracao recusa a soma acima do limite informado.
E uma estimativa conservadora por instancia PostgreSQL, nao um pool nem uma
medicao do consumo real. Os limites de tarefas/robos devem corresponder ao valor
de background informado. Ausencia do objeto aparece como `configured: false`;
nao se presume limite 100 nem se considera a capacidade validada.

## Validacao isolada

Use um Python com Django, django-environ e psycopg instalados:

```powershell
python -m unittest deploy.bluegreen.test_connection_budget -v
python -m deploy.bluegreen.connection_lab --postgres-bin 'C:/Program Files/PostgreSQL/14/bin'
```

O segundo comando cria uma instancia PostgreSQL descartavel em `.local`, em
porta aleatoria de loopback e sem carregar configuracoes/credenciais do PPLID.
Abre 16 requisicoes com dois aliases, confirma 32 conexoes durante o trabalho e
zero depois das respostas e do readiness. Para somente essa instancia ao final
e conserva o relatorio e os logs.

## Limites

- Slots ja em execucao recebem a politica somente ao serem substituidos por
  processos iniciados com esse launcher. O primeiro deploy pode coexistir com
  um slot antigo que ainda conserva conexoes; observar seu consumo e retirar
  esse slot pelo fluxo normal antes de considerar a mitigacao completa.
- Requisicoes longas continuam com suas conexoes ate terminar. O fechamento
  nao desfaz trabalho ativo nem aborta transacoes deliberadamente.
- Threads de background devem fechar suas proprias conexoes; um fechamento
  feito pela thread HTTP ou pelo orquestrador nao fecha conexoes dessas threads.
- Pool externo, conexoes nativas fora do Django e outros aplicativos precisam
  de contabilizacao e politica de fechamento proprias.
- Reconectar por requisicao aumenta o custo de conexao; medir latencia e pico
  no piloto antes de ajustar a capacidade.
