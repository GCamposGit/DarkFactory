<!-- covers: core/git/app_token.py, core/infra/node_sync.py, scripts/sync_usage_to_cloud.py, scripts/snapshot_queue.py, core/demands/snapshot_task.py, core/owner_actions/*.py, hub/backend/service*.py, hub/backend/api.py, hub/backend/main.py, hub/backend/models.py, hub/frontend/interventions.js, core/orchestrator/adapters/control_postgres.py, core/ops/briefing.py, deploy/dokploy/docker-compose.hub.yml, .env.example, core/demands/queue_store.py, core/demands/store.py, core/projects/registry.py -->
# Fila de tickets (USR-343)

No snapshot, título repetido recebe o ID no fim do título (o snapshot grava em `main` sem CI).
Fica com o título original o ticket não cancelado de menor ID; IDs e estados não mudam.

O despachante e o leitor de demandas usam `resolve_queue` para combinar o histórico
do Git e a fila operacional. O registro operacional decide os casos ativos. Um
encerramento ou cancelamento registrado no histórico impede reabertura por uma cópia antiga.

Na fila de etapas, `not_before` define quando uma nova tentativa volta a disputar a capacidade da
frota. Uma etapa pendente com prazo futuro não renova a reserva atual nem causa nova admissão.
O run e o prazo ficam no control store. No horário marcado, a etapa volta a disputar uma reserva
pelo coordenador. Os workers continuam renovando as reservas de etapas em execução.

A fila de desenvolvimento vive no control store: Postgres quando `DARKFAC_HF02_DATABASE_URL`
está definida, senão o SQLite local `.factory/control.db`. Tabelas (criadas com
`CREATE TABLE IF NOT EXISTS`):

- `tickets (project_id, ticket_id, status, payload, updated_at)`
- `owner_actions (action_id, status, payload, updated_at)`

No Hub em produção, o compose preenche `DARKFAC_HF02_DATABASE_URL` com
`DARKHUB_CONTROL_DATABASE_URL` quando a primeira está vazia: as duas apontam para o mesmo
Postgres. Com `DARKFAC_OWNER_ACTIONS_MODE=control` e nenhum banco configurado, a fila do owner
responde "indisponível" (503) em vez de aparecer vazia.

## Registrar um ticket

```powershell
python C:\dev\DarkFac\run_ticket.py --create --queue-only --title "Titulo" --problem "Problema" --criteria "Criterio"
```

O comando grava o ticket (status `planned`) no control store e termina. Não cria worktree
`ticket/queue-*`, PR nem merge. O Telegram usa o mesmo caminho.
`--project` precisa existir em `.factory/projects.json` (ou ser `darkfac`); projeto desconhecido sai com código 2 sem registrar ticket. O registro não sonda cota.

## Canal da demanda (EC-05)

Demanda do owner nasce com a tag `channel:<telegram|hub|chat>` (Hub em `create_demand_ticket`, Telegram no `/demand`, intake autonomo pelo canal do comando); a prova da V0 so conta tickets com ela. Ticket da propria fabrica nao recebe a tag, nem os marcos filhos de uma demanda dividida. A demanda do formulario do Hub tambem e registrada na fila do control store (`_register_in_canonical_queue`), como a do Telegram.

## Elegibilidade de despacho do projeto (USR-568)

A leitura de `.factory/projects.json` continua aceitando um descritor legado sem `commands.validate`, para permitir recuperação de registros já existentes. Novos registros e atualizações por `ProjectRegistry.register_project()` exigem ao menos um comando não vazio em `commands.validate`; sem ele, a operação falha com uma mensagem que aponta o Project Adoption Gateway (skill 07), antes de gravar o arquivo. Assim, projetos novos não chegam ao registro executável sem o contrato usado pela frota.

O bootstrap aplica a mesma regra antes de consultar credenciais ou criar o remoto. Listas vazias ou compostas apenas por espaços são recusadas. Ao retomar um projeto já registrado com validação em branco, o bootstrap atualiza o contrato com os comandos válidos fornecidos ou detectados e grava o registro reparado antes de concluir.

`ProjectRegistry.dispatch_eligibility(project_id)` é a validação reutilizável de despacho:

- Projeto registrado com ao menos um comando não vazio em `commands.validate`: resultado `eligible=true`, sem causa e sem bloqueio.
- Projeto registrado sem esse contrato: erro estruturado `cause=project_validate_missing`. A `message` cita o Project Adoption Gateway (skill 07) e pede o comando de validação no onboarding.
- Projeto ausente do registro: `cause=project_not_registered`. A causa é outra e a mensagem não cita o gateway.

`ProjectRegistry.dispatch_contract(tickets)` aplica a mesma decisão só aos projetos que têm ticket `planned`. Cada projeto entra uma vez. Ticket sem `project_id` (ou com ele vazio) pertence a `darkfac` e passa pela mesma regra. Ticket concluído, cancelado ou em outro status não gera recusa. Projeto com contrato de validação e ticket `planned` não entra na lista.

A carga do registro é integral: se o arquivo não puder ser lido, a raiz não for uma lista ou qualquer entrada for inválida, nenhuma entrada do arquivo é publicada. Todo projeto é recusado com `cause=project_registry_unavailable`, e `register_project()`/`save()` falham sem sobrescrever o arquivo, até uma leitura completa válida.

## Leitura

`core.demands.store.DemandsStore` (usado pelo despachante, Hub e `/tickets`) lê o control store
primeiro e complementa com `.factory/demands/demands.json` (fallback e histórico). Em conflito
de ID vale o control store, exceto quando o ledger já marca o ticket como `completed` ou
`cancelled`. Se o control store estiver inacessível, a leitura cai para o `demands.json`.
Com `DARKFAC_DEMANDS_PATH` definida, só o arquivo indicado é lido.

`DemandsStore.get_ticket(id)` faz leitura de uma linha só (`queue_store.get_ticket`), sem
listar a fila inteira. Com `strict=True` (e em `list_tickets(strict=True)`), um store
inacessível levanta `ControlStoreUnavailableError` em vez de cair para o arquivo.

O Hub lê sempre em modo estrito (USR-449 T1): `GET /api/demands/tickets/<id>` devolve 200 para
um ticket que está no control store, na mesma rodada em que ele foi registrado e sem depender de
snapshot do `demands.json`. A rota devolve 404 só quando o id não está nem na fila nem no ledger.
Se o store cair, `GET /api/demands/tickets[/<id>]` devolve 503 com
`detail.code = "control_store_unavailable"` e registra o erro no log `darkhub.api.demands`;
o `/status <id>` do Telegram responde "fila indisponível". Leitores da frota (despachante,
`run_ticket.py`) continuam com o fallback para o arquivo.

Consumidores reais da fila, mapeados no USR-449 T1: `run_ticket.py --create --queue-only`, o
intake do Telegram e do Hub (`_register_in_canonical_queue`) gravam via
`queue_store.register_ticket`; o despachante (`fleet_dispatcher`) lê via
`queue_store.list_queue_tickets`; `BacklogFeeder`, `run_ticket.py`, a entrega
(`core.git.autonomy`) e o Hub leem via `DemandsStore`/`queue_store.get_ticket`.
Causa provável do 404 relatado no baseline: uma falha do store tratada como lista vazia, com o
ticket ainda ausente do `demands.json`. Com o Hub no sha `56739c9e`, ele já lia a fila
(USR-578..593, que estão só no control store, respondiam 200 em 24/12); a correção fecha o
mascaramento da falha.

## Resolver para entrega (USR-424)

`queue_store.get_ticket(ticket_id)` devolve o `UserTicket` da control store.
Retorna `None` sem exceção quando o id não existe ou quando o store ainda não
foi criado, e não cria `control.db` nesse caminho.

`DemandsStore.materialize_ticket(ticket_id)` e `resolve_for_delivery(ticket_id)`
copiam esse mesmo id para o `demands.json` da worktree, uma única vez, sem
chamar `next_ticket_id`. A segunda chamada não acrescenta linha. Uma linha
local aberta com o mesmo id é substituída no lugar pela linha da fila. Uma
linha local já `completed` ou `cancelled` permanece no arquivo, sem regravar,
quando a fila ainda não está terminal, mesmo que a linha não tenha
`created_at` nem `updated_at`. A fila aberta continua aberta. No checkout
compartilhado (ledger control-only, USR-415) a materialização não altera
`demands.json` nem o git status. Id ausente nos dois lados devolve `None` e
não cria linha na fila nem no arquivo.

`DemandsStore.save_ticket` no ledger da worktree atualiza a linha
`(project_id, ticket_id)` que já está na fila. Não cria linha para um ticket
que existe só no arquivo, mesmo quando o `demands.json` da worktree é o ledger
padrão daquele checkout (`.git` é arquivo). Com `DARKFAC_DEMANDS_PATH`
definida, a gravação permanece só no arquivo: a fila não é criada nem
atualizada.

`complete_ticket` consulta esse registro antes de exigir o id no `demands.json`
da worktree e sem usar o ledger compartilhado. Ao concluir, a mesma linha
`(project_id, ticket_id)` da fila fica `completed` com `delivery_evidence`.
Id ausente na worktree e na fila devolve `TicketCompletionReport` com
`ok=false` e `cause=ticket_absent`, sem linha nova e sem commit. Ticket que
já está só no ledger local conclui sem criar o control store. Branch sem
mudança fora do ledger continua recusada com `no_changes`.

`--resume-delivery` usa a mesma resolucao antes de chamar a entrega, nesta
ordem: ledger da worktree, fila do control store (materializa o mesmo id, sem
`next_ticket_id` e sem o agente de correcao), arquivo do checkout compartilhado
(sem gravar a worktree e sem criar linha na fila) e `origin/main` (o rebase
posterior traz a linha). Nao depende do ledger compartilhado. Nao copie o
ledger compartilhado para a worktree so para a entrega passar. Id ausente nos
quatro devolve exit 1, `ok=false`, `cause=ticket_absent` e `error` no formato
`Ticket <ID> not found in demands store`. O stderr cita o ledger da worktree, a
control store, o checkout compartilhado e `origin/main`. O ledger e o
`control.db` permanecem como estavam. Gate e revisao ja validos para o
candidato atual nao sao reexecutados; `merge.json` e o relatorio de deploy do
attempt anterior sao apagados.

## Reentrada na fila (USR-498)

`DemandsStore.requeue_ticket` continua o unico caminho que devolve um ticket a `planned`.
`completed` e `cancelled` seguem recusados quando `reopen` nao e pedido. Com `reopen=True`,
o completed exige motivo, a evidencia anterior e limpa e o motivo entra em
`problem_statement`; `cancelled` nao reabre. O argumento `evidence` e ignorado nesse
caminho.

Na transicao comum, `evidence` e acrescentado ao `delivery_evidence` que ja existia,
numa linha nova. A linha igual nao e repetida. Ticket que ja esta `planned` nao e
regravado e nao ganha outra linha. Branch, worktree e trava de linha nao entram
nesse metodo.

## Fechar entrega com prova (USR-539)

`python -m core.demands.cli complete USR-447 --sha <sha> --evidence "<texto>" [--project darkfac]` fecha um ticket cujo commit já está no main. Faz `git fetch -q origin` e recusa com código 2 se o sha não for ancestral de `origin/main` ou se nenhum commit do intervalo citar `[USR-447]`. Se passar, grava `completed` com `delivery_evidence` iniciado pelo sha e libera hold e orçamento (`AdmissionStore.reset_budget`).
Para ticket de produto, passe `--project <id>`: a prova é feita no checkout e na branch padrão do próprio produto.

## Limpeza ao encerrar ticket (USR-500)

`DemandsStore.update_status` primeiro persiste a transicao e libera o lock do ledger. Ao
marcar o ticket como `completed` ou `cancelled`, tenta remover sua worktree mais recente
por `core.git.ticket_workspace.cleanup`. Uma worktree com alteracoes, lock, processo em
execucao ou estado de processo desconhecido e preservada; a falha de limpeza nao desfaz
nem bloqueia o status terminal. Tentativas que nao removeram o diretorio ficam registradas
em `.factory/runs/cleanup_pending/` para observabilidade e ficam fora da classificacao de
orfaos pela varredura diaria.

## Reconciliação no ciclo do despachante (USR-498)

No início de cada ciclo, antes de montar a fila (`select_tickets`), o despachante chama `reconcile_stale_active`. O limiar default é 24 horas: ticket `implementing` ou `validating` sem vida além desse prazo volta a `planned` e pode ser despachado no mesmo ciclo. A causa fica no ticket (`delivery_evidence`) e a ação fica em `cycle["reconciled"]`, gravado em `.factory/runs/fleet_dispatcher_state.json`.

`--resume-only` não reconcilia. `--dry-run` do despachante só lista (`would_requeue`) e não grava. Ticket em `in_flight` deste despachante fica de fora. Falha do sweep vira ação `error` (`stale_active_reconcile_failed`) e o ciclo segue.

```powershell
python -m core.line.stale_active --dry-run
```

`--dry-run` lista o que voltaria a `planned` e não grava o ledger. `--max-actions` (padrão 25) e `--idle-hours` (padrão 24) limitam o sweep manual.

## Acoes do owner e status (S4b)

- Escritores de `owner_actions` (respostas e cliques do Hub, espelhos, alertas de CI, CLI)
  gravam no control store (`OwnerActionStore` no ledger padrao). Nao existem mais PRs `chore/oa-*`
  nem `ticket/queue-*`; o PostgreSQL e a unica fonte de leitura e escrita de OAs. `owner_actions.json` e apenas exportacao.
- `DemandsStore.save_ticket` e `update_status` gravam a linha em `tickets` do control store no ledger do checkout compartilhado. No ledger da worktree a mesma chamada só atualiza a linha `(project_id, ticket_id)` já presente na fila. `DARKFAC_DEMANDS_PATH` deixa a gravação só no arquivo.
- Snapshot diario: `python C:\dev\DarkFac\scripts\snapshot_queue.py` (a flag `--force` ignora o
  marcador do dia) escreve `demands.json` e `owner_actions.json` a partir do control store em UM
  commit, publicado em `main` com o token do GitHub App (`core/git/app_token.py`). A App nao e bypass actor do
  ruleset do `main`: quando o push e recusado por regra (`GH013`, `protected branch`, `required status check`),
  o commit vai para `chore/queue-snapshot-<data>` e um PR com auto-merge squash e aberto (ou o PR de snapshot
  ja aberto e atualizado), o que exige `Allow auto-merge` ligado no repositorio. `core/demands/snapshot_task.py`
  (`tick()`) e a entrada para processos de longa duracao: nunca levanta excecao, registra log JSON no logger
  `darkfac.snapshot_queue`, alerta no maximo uma vez por dia (erro ou PR de dia anterior ainda aberto) e espera
  1 h depois de um erro. E idempotente
  (marcador `queue_snapshot.json` no diretorio de estado; ledger igual nao gera commit). O agendamento vive no
  `daily_hooks` do despachante da frota (`core/line/fleet_dispatcher.py`): cada ciclo chama
  `snapshot_task.tick()`, que publica uma vez por dia (fallback por PR com auto-merge quando o ruleset rejeita
  o push, alerta em falha), sem tarefa agendada propria; com `--resume-only` ou `--dry-run` nao roda. O
  `--force` do script serve para repetir a mao. Le e escreve so numa worktree
  descartavel de `origin/main`: o checkout de quem chama nunca fica sujo (USR-414). O export de OAs reflete somente o control store e nunca importa linhas do Git. A protecao contra perda de ids continua valendo para demandas. O fetch sincroniza a ref `origin/main` antes do checkout da worktree e `next-id` respeita os ids gravados em todo o historico git para evitar reutilizacao de ids.
- `core/infra/node_sync.py` adia o fast-forward do checkout do Notebook enquanto houver `run_ticket.py` da frota em voo (EC-02), para o filho não misturar módulos de dois commits; o próximo ciclo repete.
- `core/infra/node_sync.py` trata os dois ledgers como arquivos gerados: antes do pull do Desktop
  (`/system/update`) e na remediacao do Notebook, edicoes locais sao copiadas para
  `<estado>/ledger_backups/` e revertidas (`git checkout`), entao o update nao aborta mais (USR-374).
  USR-394: no `/system/update` a edicao local e guardada e reaplicada apos o pull se o arquivo nao mudou no
  upstream; se mudou, vale o upstream e a copia local vai para `.factory/runs/node_sync_conflicts/`.
  Antes de avançar o Notebook, a checagem final do Git permite somente os artefatos não rastreados
  de runtime já reconhecidos pela classificação do checkout. Arquivos rastreados com alterações e
  os demais arquivos não rastreados continuam bloqueando o avanço. USR-535: os ledgers gerados
  (`GENERATED_LEDGER_FILES`, incluindo o ledger de aprendizagem que o `record-turn` grava) não sujam
  o Notebook; o avanço guarda a edição local antes do `merge --ff-only` e a reaplica depois, com a
  mesma regra de conflito do USR-394. USR-561: qualquer arquivo ou
  diretorio NAO rastreado sob `.factory/runs/` e runtime da frota (`FLEET_RUNTIME_UNTRACKED_PREFIX`,
  e uma unica entrada `.factory/runs/` no `.gitignore`), nunca codigo; um novo arquivo de estado do
  despachante nao bloqueia mais a convergencia. Arquivo rastreado ali com alteracao continua `dirty`.
- USR-420: convergencia e backup usam o SHA da execucao (`--expected-sha` ou `DARKFAC_EXPECTED_SHA`).
  O alvo imutavel e somente `^[0-9a-f]{40}$` (40 hex minusculos; maiuscula nao e normalizada).
  `classify_checkout` e `verify` comparam HEAD e `/health` a esse SHA. `origin/main` que avancou
  depois nao substitui o alvo. Sem SHA valido, `node_sync` nao sonda e nao le `origin/main`.
  Se `rev-list` nao resolve o candidato, a classe nao e `converged` e nao ha `fetch`, salvo quando
  `HEAD` ja e esse SHA. So `main` limpa e `behind` faz
  `git fetch origin <sha>` e `git merge --ff-only <sha>`; worktree, outra branch, sujo, adiantado
  ou divergente nao recebem `fetch`, `merge`, `reset`, `checkout`, `clean` nem `restore`.
  `DARKFAC_FLEET_DISABLED_HOSTS` e lida uma vez por `verify`/`sync` (virgula, borda e caixa ignoradas).
  Host sai `excluded` (`disabled_by_policy`, `target_sha`) sem git, health, update, restart ou redeploy.
  `ok` exige a VPS incluida e os nos incluidos convergidos. VPS excluida deixa `ok` falso; Desktop
  excluido nao esconde VPS divergente. No redeploy, a flag vence o env e vale para o alvo do
  sync e do backup; SHA explicito invalido recusa sem POST. Sem os dois, `origin/main` e
  lido uma vez. Backup so com a VPS `converged` nesse SHA. `check-main` nao troca o candidato.
  USR-491: `classify_checkout` ignora, ao contar nao rastreados, apenas os arquivos e diretorios
  de runtime da frota explicitamente listados em `.factory/runs` (incluindo
  `fleet_policy_snapshot.json` e `model_audit_receipt.json`). Codigo e outros arquivos nao
  rastreados continuam classificando o checkout como `dirty`. Quando os nos convergem no SHA
  fixado, esses artefatos de runtime nao impedem o fluxo normal do backup pos-deploy.
  USR-515: antes da espera de tag, o pin de GHCR, compose, blue-green, `darkfac-cloud` e `/health`
  pode ser o ancestral publicado quando o alvo esta fora dos paths de `hub-image.yml` e ha runtime
  no intervalo. O sync permanece no SHA alvo. O stdout traz `published=` e `reach=`.
- USR-562: o redeploy passa `track_divergence=True` ao sync; `record_divergence_cycle` grava `node_sync_divergence.json` a cada ciclo (alerta no 2o ciclo divergente seguido) e falhas viram `logger.warning`, nao silencio.

# Fila de demandas (entrada)

## Entrada unica

Toda demanda do owner (Telegram `/demand`, DarkHub, chat) entra por UMA funcao:
`core.line.owner_intake.submit_owner_demand(texto, source=..., demands_service=...)`.
Nao ha mais entrada para o job board da nuvem (`submit_ticket_to_line`) nem cancelamento de run da nuvem
(`/cancelar`, endpoints `.../line/cancel`): a fila canonica e consumida so pela frota.

1. Cria o ticket no armazenamento duravel (`DemandsStore`, `demands.json` no diretorio de estado
   compartilhado), nunca em arquivo efemero de container.
2. Registra o ticket na fila canonica. Quando `core.demands.queue_store.register_ticket`
   (USR-343 S4a) estiver em `main`, o gancho `_register_in_canonical_queue` passa a usa-lo sem
   outra mudanca; ate la o `DemandsStore` e a fila canonica.
Nada e empurrado para uma esteira na nuvem: a frota (`run_ticket.py` + `fleet_dispatcher`) le a fila
canonica. O coordenador, o `FeederCycle` e o `autosubmit` foram aposentados.

Antes de admitir trabalho, o launcher e o intake da linha consultam os PRs abertos no repositorio
do projeto (`ProjectRegistry`). Um PR que identifica o mesmo ticket pela branch, titulo ou corpo
bloqueia uma segunda implementacao e retorna o numero e o link da execucao existente. Se o GitHub
nao puder ser consultado, a admissao falha fechada. Enquanto nao ha PR, a reserva unica por
`project_id` e `ticket_id` no control store arbitra concorrencia entre launcher e linha; a reserva
e liberada no encerramento, permitindo nova tentativa, e tickets diferentes continuam independentes.

## Grill de um toque

O grill da frota e local (`run_ticket.py`); a resposta chega por `/grill` ou pelos botoes legados
`cb:grill:<ticket_id>:<opcao>` (`record_telegram_grill_reply`). Os botoes `cb:grill:<run_id>#...` e
`cb:accept:<run_id>` da esteira da nuvem foram removidos. No DarkHub a opcao recomendada e so uma
sugestao: o radio nao vem marcado. Enviar sem escolha deixa a pergunta pendente e, se ainda houver
rodada, o submit devolve `continued_session` com o modal aberto.

No DarkHub, o modal envia somente as respostas que o owner selecionou explicitamente.
Respostas parciais mantem as demais decisoes materiais pendentes para a rodada seguinte;
silencio ou fechamento do modal nao aceita alternativas automaticamente. Clientes antigos
podem continuar enviando `auto_accept_unanswered`, mas esse campo e ignorado pela API.


### Fonte unica de OAs no DarkHub

Em producao, defina `DARKFAC_OWNER_ACTIONS_MODE=control` e
`DARKFAC_HF02_DATABASE_URL` com a URL PostgreSQL de escrita usada pela fabrica.
Nao use uma URL somente leitura. A conexao deve alcancar a mesma base e schema
dos workers. `DARKHUB_CONTROL_DATABASE_URL` sozinho nao configura a fila de OAs.
Para desenvolvimento/testes isolados, selecione `DARKFAC_OWNER_ACTIONS_MODE=file`;
`DARKFAC_OWNER_ACTIONS_PATH` escolhe o arquivo. Falha de conexao nunca seleciona arquivo
nem SQLite em memoria. O SQLite local continua disponivel no control store da fabrica.

Na inicializacao, o Hub importa `hub/data/owner_actions/resolutions.json` e `dynamic.json`
uma unica vez e grava `control_migration_v1.json` no mesmo volume depois de persistir tudo.
Done no banco e terminal; a migracao pode ser retomada apos falha parcial. Resolucao sem
definicao e arquivo corrompido impedem a migracao e deixam a fila indisponivel, com erro
no log. Preserve o volume e os arquivos legados ate confirmar a migracao. Depois do
marcador, eles sao ignorados. Nao existe RemoteLedger nem reconciliacao por `answer_sync`.

GET de OAs/intervencoes e mutacoes devolvem HTTP 503, `available=false`, `ok=false`
quando nao ha conexao com o control store. O painel remove a lista anterior e mostra
"Fila indisponivel: sem conexao com o banco". `read_at` identifica a ultima leitura
concluida e aparece no topo da fila, inclusive quando vazia.

Validacao apos deploy: verificar o marcador de migracao no volume, comparar ids/status
do Hub com o banco, fechar uma OA de teste e conferir persistencia apos reinicio. Durante
indisponibilidade controlada do banco, GET e POST devem devolver 503 e nenhuma mutacao
pode afirmar sucesso. Este procedimento nao foi executado em producao nesta entrega.

## Conexao compartilhada do control store (USR-455)

`PostgresControlStore._connect()` centraliza toda abertura de conexao (antes espalhada por
`self._psycopg.connect(self.raw_url)` em cada metodo) usando `resolve_control_database` e seus
limites padronizados de `connect_timeout`/`statement_timeout`. Semantica de fila e reservas nao
mudou; apenas a conexao passou a ser unica e consistente. `_connect()` resolve `raw_url` sob
demanda quando `_resolved_database` nao foi preenchido (construcao manual em teste), em vez de
tratar o store como desconfigurado.

## Politica de frota e auditoria de modelos no Hub (USR-471)

- `GET /line/fleet-policy` (`LineDemandsMixin.get_fleet_policy`) expoe o mesmo snapshot de
  `python -m core.line.fleet_policy --effective` (`effective_policy_snapshot()`), com
  configuracao por host, leituras vivas de recursos, exclusoes de configuracao/ambiente e
  elegibilidade resultante. Falhas de leitura degradam por linha ou retornam snapshot vazio
  com `error` sem HTTP 500.
- `GET /line/model-audit` (`LineDemandsMixin.get_model_audit(ticket)`) recomputa a auditoria de
  execucao real (`audit_recorded(ticket)`) a partir do ledger de `ExecutionSample`, nunca de
  recibo em cache. Sem amostras ou em erro de leitura retorna HTTP 200 com `passed: false` e
  `violations` explicitas (`audit_unavailable`).

## Higiene de `node_sync` e caminhos absolutos em `OwnerActionDraft` (USR-532)

- `GENERATED_LEDGER_FILES` em `core/infra/node_sync.py` inclui `.factory/learning/learning_ledger.json`
  (alem de `.factory/demands/demands.json` e `.factory/owner_actions/owner_actions.json`), garantindo que
  alteracoes locais de aprendizagem nao travem `git pull --ff-only` nos nos secundarios (`USR-394`);
  `.factory/runs/model_audit/` e `.factory/runs/review_benchmark.jsonl` ficam registrados em
  `FLEET_RUNTIME_UNTRACKED_*` (fora do `.gitignore`, preservando a visibilidade exigida por USR-471 T6).
- `OwnerActionDraft` (`core/owner_actions/models.py`) valida comandos em passos destinados ao owner para
  rejeitar invocacoes relativas dependentes de `CWD` (`git <subcmd>` sem `-C <abs>`, script `.py` relativo
  ou `python -m core.*` sem `Set-Location <abs>`), mantendo leitura retrocompatível de `OwnerAction` historicas.
# Prioridade explícita na entrada

Demandas podem carregar `priority` numérico. O intake autônomo do Hub encaminha esse valor ao registro da demanda, e `run_ticket.py --create --priority <valor>` permite defini-lo na criação pela CLI (padrão `0`). Valores maiores indicam prioridade maior. A prioridade afeta a ordem de seleção do dispatcher entre tickets elegíveis; não remove dependências nem critérios de admissão.


A leitura de um ticket (`queue_store.get_ticket`) consulta uma unica linha no control store e levanta `ControlStoreUnavailableError` quando o store configurado esta inacessivel, distinguindo falha de ticket ausente (`None`); `demands cli complete` sai com codigo 3 nesse caso.

O DarkHub so lista um job `grill` como bloqueio do owner quando as evidencias `grill_question_count` (> 0) e `grill_deadline` estao presentes; Grill `waiting_human` sem sessao de perguntas nao aparece como pendencia (o sweep o retoma, ver `motor.md`).

Rodadas do ciclo de qualidade continua ficam em `quality_runs` no mesmo control store (`claim_quality_run`, `finish_quality_run`, `list_quality_runs`); ver `qualidade_continua.md`.
