<!-- covers: core/workflow/*.py -->
# Arquitetura do modulo workflow

Apos USR-375 S1, `core/workflow/` nao contem mais os handlers por estagio
(`development`, `quality`, `release`, `evolution`, `learning`): eles nao tinham
chamador em codigo de producao. O desenho da esteira vive em `core/line`.

Layout atual:

- Contratos: `contracts.py`, `control_contracts.py`.
- Persistencia: `control_store.py` (`ControlStore` e o Protocol; `SQLiteControlStore` a implementacao).
- Execucao: `runtime.py` (usado pelo intake integrado de demandas). `handlers.py`, `successors.py` e `cycle.py` foram removidos com a esteira da nuvem.
- Jobs: `job_board.py`, `execution_registry.py`.
- Politica: `effective_policy.py`.
- Apoio: `readiness.py`, `reconciliation.py`, `verification.py`, `line_live.py`. `safe_export.py` e `cli.py` foram removidos em USR-377 S2. O snapshot da frota em `line_live.py` publica os hosts de `line_fleet.json` na ordem Notebook (prioridade 1), Grokbox (2) e Desktop (3).

Nota: `materialize` aparece em `ControlStore` (declaracao do Protocol) e em
`SQLiteControlStore` (implementacao); nao e duplicata. Em `successors.materialize_result`,
a checagem `is_postgres` precede `sqlite_backend` porque `PostgresControlStore` tambem
implementa `_connect()` (`USR-455`).

## Exclusao de ciclos da frota (USR-418)

`reserve_cycle` reserva atomicamente um ciclo por ticket/projeto, um por host e respeita o teto da frota. Na
mesma transacao, antes dessas verificacoes, `SQLiteControlStore` expira reservas vencidas e devolve jobs em
execucao a fila, invalidando os claims ativos. Colisoes de ticket e host retornam conflitos tipados; a linha e
o launcher usam essa propriedade persistida para recusar uma segunda execucao. A reserva duravel complementa
a guarda local do launcher, que nao representa sessoes em outros hosts.

O launcher, o intake do owner e a etapa de desenvolvimento tambem consultam PRs abertos do repositorio GitHub
pelo identificador exato do ticket em branch, titulo ou corpo. Encontrar um PR produz recusa com sua URL;
indisponibilidade da consulta falha fechado. Projetos com remoto conhecido fora do GitHub nao fazem essa consulta.
No dispatch, a etapa de desenvolvimento consulta tambem a reserva canonica: bloqueia uma reserva pertencente a
outro run e falha fechado se nao conseguir verificar a propriedade; o run que possui a reserva pode continuar.
Esse sinal persiste depois que o lease do processo termina e impede que um PR ativo seja confundido com ausencia
de trabalho. Antes de aceitar outro run, o intake tambem consulta a reserva canonica ativa e
retorna o run e o host que a possuem. A consulta e informativa; a exclusao entre canais e garantida pela
reserva transacional unica em `reserve_cycle`, liberada ao encerrar a execucao.

O despachante da frota nao deixa essa recusa virar laco (USR-545): antes de reservar admissao ou host, consulta o
PR aberto do ticket (`core.line.active_pull_request.classify_pull_request_disposition`) e, em vez de lancar BUILD,
encaminha PR com CI verde ou vermelho para a retomada de entrega (`pending_delivery.schedule(..., 'review',
resume_delivery=True)` numa worktree no head do PR) ou registra espera persistida com o numero do PR.

## ReadinessGate (USR-385)

`ReadinessGate.evaluate` avalia o handoff com o `VerificationContext` recebido, sem rede e sem arquivo. `require_delivery` e `mark_delivered` passam por ele. USR-385 partiu `evaluate` nos passos abaixo; o `ReadinessReport` (elegibilidade, razoes, evidencia faltante e dependencias bloqueantes) permanece o contrato publico.

1. Estado e Grill (`_check_state_and_grill`): transicao pedida via `validate_transition`; workflow `cancelled` ou `failed`; contexto ausente (`CONTEXT_REQUIRED`); Grill sem `ready_for_spec`; decisao material sem resposta ou sem origem.
2. Dependencias manuais (`_check_manual_dependencies`): ignora dependencia de outro ticket ou de estagio que o estado pedido nao bloqueia. Dependencia nao `resolved`, sem contexto, sem `resolution_receipt_ref` ou com recibo ausente entra em `blocking_dependency_ids`. O recibo precisa estar `passed`, bater probe/sujeito/ambiente/config/papel e estar dentro da idade maxima (politica ou 86400 s).
3. Aprovacao do plano (`_check_plan_approval`): o digest do plano precisa coincidir; tier `economy` no handoff ou na aprovacao reprova; quando a politica lista papeis, o papel do aprovador precisa estar habilitado.
4. Evidencia (`_check_evidence`): une os ids da politica do estagio com os do handoff aplicaveis. Com contexto, vale o recibo do supervisor (isencao expirada ou operacional na entrega reprova). Sem contexto, vale a evidencia carregada no handoff (ambiente, resultado, identidade, frescor e referencia de auditoria). Entrega sem nenhum id e sem evidencia operacional reprova.
5. Entrega (`_check_delivery`), somente com estado pedido `delivered`: o handoff precisa estar em `independent_review` ou `delivered`, o ambiente precisa ser `target_environment` (`mock_only` nao autoriza) e, com contexto, precisa haver recibo de revisao de um sujeito distinto do implementador e prova `passed` em `target_environment`.

`require_delivery` chama `evaluate` com alvo `delivered` e levanta `ReadinessError` quando `eligible` e falso. O estado de prontidao sai de `_readiness_state`: `operationally_verified` (entrega elegivel), `blocked` (entrega inelegivel, ou workflow cancelado/falho), `waiting_human` (ha dependencia bloqueante), `not_ready`, `validated_in_simulation` (ambiente `mock_only`), `ready_for_spec`, `ready_for_handoff` ou `ready_for_release`.

# Arquitetura

## Modulos removidos (USR-377 S1)

Sem uso em producao (nenhum import fora de testes), removidos em 2026-10-24:
`core/planning/`, `core/pilots/`, `core/security/`, `core/marketing/` e
`scripts/run_practical_activations.py`, junto com seus testes dedicados.
`core/knowledge` (CLI documentada na skill 18 e ligacao com o Segundo Cerebro) e `core/workflow` permanecem.

## Modulos removidos (USR-377 S2)

Sem chamador em producao (apenas testes ou documentos historicos), removidos junto com seus testes dedicados:

- `spikes/` inteiro (laboratorio HF-02 `runtime_choice` e `check_local_usage.py`).
- `core/game/` (motor do Echo Garden; nenhum importador fora de testes).
- `core/models/` do autopilot de modelos: `autopilot`, `discovery`, `discovery_sources`, `grill_policy`,
  `lifecycle`, `openrouter_qualifier`, `pending`, `pr`, `qualification`, `telemetry`; e os scripts
  `discover_models.py`, `model_lifecycle.py`, `qualify_model.py`, `test_openrouter.py`.
- CLIs sem uso: `core/{archetypes,catalog,evolution,infra,notifications,projects,telemetry,workflow,execution,enterprise,portfolio}/cli.py`,
  `core/integrations/telegram_n8n_cli.py`, `core/harness/live_preflight.py`, `core/git/worktree_gc.py`,
  `core/infra/availability_probe.py`, `core/workflow/safe_export.py`.
- Scripts: `backfill_catalog.py`, `download_artworks.py`, `download_expanded_artworks.py`, `probe_production.py`.

## Orquestrador

O pacote `core/orchestrator` guarda a infraestrutura de execução e entrega que a esteira
(`core/line`) e o Hub usam. Ele não decide o fluxo de um ticket: quem decide é `core/line`.

Módulos que permanecem, todos com chamador em produção:

| Módulo | Para que serve | Quem usa |
| --- | --- | --- |
| `guard.py` | Lista de arquivos de governança protegidos | `core/line/protected_edit.py` |
| `delivery.py` | Contratos de entrega e integração | `hub/backend/webhooks.py` |
| `build_artifacts.py`, `deployment_adapter.py`, `compose_render.py`, `bluegreen.py` | Artefatos imutáveis, deploy e blue-green | `core/line/stage_release.py`, `scripts/dokploy_*.py` |
| `release_pipeline.py` | Pipeline de release (build, staging, produção, backup) | `core/workflow/release_handlers.py`, `hub/backend/service.py` |
| `cloud_db.py`, `adapters/control_postgres.py` | Banco de controle (Postgres) e fila canônica; o coordenador, o worker e os artefatos da nuvem foram aposentados (a execução é da frota: `run_ticket.py` + `core/line/fleet_dispatcher.py`) | `scripts/start_fleet_worker.py` (probe), `core/line/*` |
| `context.py` | Contexto de aprendizado | `core/learning/service.py` |

A reserva de ciclo da frota (`LineLock`) passa o horário ao control store. SQLite e PostgreSQL usam esse
horário para filtrar novas admissões por `not_before` e deixam expirar as reservas que só têm
jobs pendentes com prazo futuro.

Removidos em USR-377 (S3), por não terem nenhum importador em produção, apenas testes:
`cli.py` (CLI vertical DF-15), `release_cli.py`, `state.py` e `models.py` (máquina de estados DF-01,
substituída pelo estado da esteira em `core/line`), `target_journey.py` (a etapa foi fundida em
`build_deploy`) e o arquivo `factory_vertical.config.json`.

Removidos em USR-377 (S2): `runtime.py` e `store.py` (runtime SQLite do experimento HF-02, só usado por
`spikes/runtime_choice`), junto com todo o diretório `spikes/`.

Removidos no enxugamento de 30/11/2026, sem nenhum importador em produção: os handlers antigos
`core/workflow/{integration_handler,planning_jobs,research_handler,catalog_jobs,supervisor,capacity_policy,policy_binding,qualified_routes}.py`
(a execucao vive em `run_ticket.py` e `core/line/ticket_engine.py`), `core/orchestrator/delivery_executor.py`,
`core/benchmarks/qualification.py`, `core/learning/research_dispatch.py`, `core/archetypes/scaffolder.py`,
`core/portfolio/router_optimizer.py`, `core/demands/backfill.py`, `core/roadmap/cli.py` e os CLIs do ensaio
HF-15 (`core/acceptance/cli.py`, `core/harness/hf15_acceptance.py`, com o `docs/OPERACAO_FABRICA_ONDA1.md`).

Removidos junto com a aposentadoria da esteira da nuvem (enxugamento fatia C, 30/11/2026): a camada de handlers de
estagio (`core/line/bindings.py`, `stage_integration.py`, `retrospective.py`, `core/workflow/{successors,handlers,cycle}.py`),
as classes `DevelopmentStage`, `ValidationStage` e o grill de dois turnos (`run_grill`) em `stage_build.py`/`stage_grill.py`,
`core/line/{base_sync,base_probe}.py`, `submit_ticket_to_line`/`cancel_line_run` (e o `/cancelar` do Telegram, os endpoints de
cancelamento do Hub e o botao do modal de intervencao), `BacklogFeeder.feed_next`/`reconcile_and_feed` e
`workspace.sweep_stale_workspaces`. Permanecem `control_store`/`control_postgres` (fila, reservas, leitura do Hub),
`runtime.py` (intake integrado de demandas) e `autonomous_intake.py` (CLI `demands create --mode autonomous`).

Regra para novos módulos: todo módulo em `core/orchestrator` precisa ter um chamador fora de
`tests/`; uma varredura de código morto semanal abre ticket de limpeza quando isso deixa de valer.

## Roteamento (USR-378)

O unico roteador de producao e `core/line/routing.pick`. Os roteadores
paralelos `core/router/model_router.py` e `core/router/harness_router.py` foram
removidos (sem chamador fora de testes). `core/router/token_budget.py` fica
porque `pick` e o monitor de tokens usam `_quota_headroom`;
`core/benchmarks/router.py` permanece por ter chamador vivo; `core/portfolio/router_optimizer.py` e
`core/workflow/qualified_routes.py` foram removidos em 30/11/2026 (sem chamador).

## Backend do Hub (USR-377 S7b)

`hub/backend/service.py` e fachada fina: `HubService` (construtor, `get_line_live`) e
reexports. A logica vive em mixins por dominio: `service_line`, `service_interventions`,
`service_progress`, `service_catalog`, `service_usage`, `service_ai`, `service_integrations`
e a guarda SSRF em `service_net`.

## DarkHub remoto: login pelo rodape (USR-406)

Sem sessao, o Hub remoto mostra "Modo leitura" no rodape. Tocar nele ja chama `POST /api/auth/telegram-link`, que cria um pedido pendente (token de consulta secreto, guardado so no navegador que pediu; vale 5 min) e envia ao Telegram do owner a mensagem com o botao "Aprovar" (callback `hublogin:<id>`, aceito so de chat/usuario autorizado) e um link. O navegador consulta `GET /api/auth/telegram-poll` a cada 2 s; ao aprovar, recebe a sessao uma unica vez, guarda e recarrega em modo edicao. Abrir o link no celular tambem libera o celular e o navegador que pediu. `/api/session` agora confirma (200) quem ja envia o token valido; antes devolvia 401 e o frontend apagava o token recem-obtido, deixando o Hub em somente leitura.

- `core/common/time.py` concentra `utc_now`/`utc_now_iso`; modulos importam em vez de redefinir (USR-386).

## Projecao da Esteira ao vivo (`core/workflow/line_live.py`, USR-533)

- `_normalize_stage_progression` marca como `succeeded` etapas anteriores a etapa em andamento ou barreira atingida (`failed`, `cancelled`, `waiting_human`, `waiting_dependency`, `retry`, `replan`), sem preencher etapas posteriores a falha antes de `retrospective`, e fecha etapas `running` residuais em runs terminais.
- `_reconcile_superseded_run` encerra runs ativos cujo ticket canonico ja esta `completed` ou `cancelled` (descartando fantasmas fora da janela de 7 dias), respeitando janela de carencia para `run_ticket`.
- `_resolve_run_reservation` vincula reservas ativas da frota por `(project_id, ticket_id)` quando `run_id` difere (`fleet-...` vs `local-...`), e `_local_execution_stall` detecta runs `run_ticket` parados quando o heartbeat no `execution_registry` passa a `lost` sem reserva com batimento recente.
- `_OFF_LINE_STATUSES` inclui `validating` alem de `implementing` e `in_progress`.

O control store registra `parent_run_id` (vindo de `depends_on` no intake). Run filho de pai `failed`/`cancelled` nasce `cancelled` com causa `parent_run_terminal:<pai>:<status>`; filho de pai ainda aberto nasce com job `waiting_dependency`. A liberacao de filhos e o claim/finish de jobs eram do worker da nuvem, aposentado: a frota executa tickets por reserva (`reserve_cycle`) e o store nao tem mais `claim`, `finish`, `heartbeat` de job, `reconcile` nem outbox de leitura.

## Rodadas de qualidade continua (USR-449)

O control store (SQLite e PostgreSQL) guarda `quality_runs` (`project_id`, `domain`, `due_key`, `status`,
`payload`). `claim_quality_run` insere a rodada como `running` ou retoma uma `running` com lease vencido,
de forma atomica; `finish_quality_run` grava o resultado; `list_quality_runs` devolve as mais recentes.
Regras do ciclo em `qualidade_continua.md`.
