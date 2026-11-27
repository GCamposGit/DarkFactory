<!-- covers: core/ops/briefing.py, core/ops/turn_guard.py, core/line/operating_harness.py, core/line/routing.py, core/line/express_lane.py, core/line/sentinel.py, run_ticket.py, core/notifications/telegram_delivery.py, scripts/telegram_delivery_check.py, core/integrations/telegram.py, core/line/failure_alerts.py, core/line/human.py, core/notifications/service.py, core/knowledge/segundo_cerebro_client.py, core/knowledge/cli.py -->
# Operacao interativa por Claude Code, Codex, Grok Build e Antigravity (USR-431, USR-433, USR-539)

## Assumir a coordenação

O pedido curto e a entrada explícita pela skill executam `python -m core.ops.coordination` e recebem o mesmo recibo persistido em `DARKFAC_STATE_ROOT/coordination/last_receipt.json`. Use `--entry skill-file` para declarar a segunda entrada e `--harness` somente quando o harness não puder ser detectado. O recibo contém projeto, papel, trabalho em voo, run/etapa/evidências recuperados, primeira ação, ticket, decisão de rota, referência de uso quando disponível e custo disponível. Se existir run em voo, a coordenação aguarda essa retomada antes de rotear outro ticket. O briefing e as lições são contexto complementar, lidos após a persistência do recibo. A seleção lê a elegibilidade pelo feeder canônico. Fila sem trabalho elegível persiste `idle` (ou `in_flight` durante recuperação), e rota indisponível persiste `wait`; esses estados não iniciam agente nem repetem chamadas de LLM.

**Fábrica parada (stalls).** O recibo traz `stalls`, lidos de forma somente leitura e que falham fechados: `dispatcher_blocked_with_free_host` (estado do despachante `blocked` com host livre), `ticket_pr_open` (PR aberto de ticket não terminal, com `draft`, CI `green`/`red`/`pending` e `refusal_loop` quando o `run_ticket` recusa por "ja possui PR ativo"), `hold_already_delivered` (hold cujo `[TICKET]` já está em `origin/main`, com o sha), `hold` (demais, com a causa), `deploy_convergence_exhausted` (registro em `DARKFAC_STATE_ROOT/runs/deploy_deferrals.json` com `recovery_exhausted=true`, expondo `sha`, `pending_node`, `reason` e `recovery_attempts`; arquivo ausente fica omisso, conteúdo inválido ou inacessível vira `source_unavailable` da fonte `deploy_deferrals`) e `source_unavailable` (gh, git, admissão ou adiamento de deploy fora do ar; nunca derruba o recibo). Com stall acionável e sem run em voo, o status vira `stalled` e a `first_action` vem antes de admitir trabalho novo: revisar e mesclar o PR com CI verde, corrigir o CI vermelho, fechar o hold já entregue (`complete`, ver [fila.md](fila.md)), diagnosticar o despachante ou, na convergência esgotada, ler as linhas `[NODE SYNC]`, limpar a causa e executar `python C:\dev\DarkFac\scripts\dokploy_redeploy.py`. Se `delivery_wait` mantiver uma entrega em voo na etapa deploy, o recibo preserva `status=in_flight` e os dados do run, mas a ação de convergência passa a ser a `first_action`; a retomada do deploy continua prioritária e nenhum trabalho novo é admitido.

Abra o checkout da fábrica ou do produto adotado e diga **“assuma a fábrica”** em uma sessão com descoberta da skill `coordenar-fabrica`. Para qualquer harness com acesso ao checkout da DarkFac, a entrada explícita é **“Leia `.agents/skills/coordenar-fabrica/SKILL.md` e assuma a coordenação deste projeto”**. As duas entradas iniciam `python -m core.ops.coordination`, leem `DARKFAC_STATE_ROOT/coordination/last_receipt.json` antes de despachar e usam briefing e lições para contexto complementar. A execução fora do chat depende do modo e da disponibilidade do despachante. [Guia do coordenador](../../.agents/skills/coordenar-fabrica/SKILL.md)


O briefing le OAs apenas da fonte configurada pelo `OwnerActionStore`: control store
em producao, arquivo com modo local explicito. Nao consulta `dynamic.json` nem
`resolutions.json`. Banco indisponivel aparece como erro na secao de OAs do briefing.

Tickets validam pelo perfil `pr` local: afetados contra o merge-base de
`origin/main`, contratos e fumaça fixa, sem pré-teste focal duplicado. Seleção
incerta registra `scope=affected_fallback` e roda fumaça, deixando a suíte
completa para Linux/CI. Com 1,5 GiB livres, o portão degrada para `-n 0`; abaixo
disso espera até 300s e retorna 75 (`gate_insufficient_ram`), sem chamar o agente
de correção. `DARKFAC_GATE_SCOPE=full` restaura o caminho anterior com `--quick`
e despacho remoto estrito. A admissão prévia permanece regida pelo seu contrato.
Detalhes de seleção, prazo e recuperação de crash em [portao.md](portao.md).

O processo interativo identifica o harness do operador. Serviços headless criam seu próprio
contexto de execução e não usam a preferência interativa como preferência de desenvolvimento.
O pin de modelo e esforço é resolvido por stage, harness e complexidade; a auditoria compara
o modelo esperado ao reportado e grava contexto efetivo, latência e entrega em recibo.
Na classificação de tier e família, o roteador reconhece o id canônico, aliases, wire IDs
OpenRouter (`gateway_ids`) e nomes de CLI (`cli_ids`). Isso mantém a checagem de alta capacidade
e a revisão por família corretas quando uma rota chega com o slug usado pelo CLI; `cli_ids` não
são wire IDs e não declaram a disponibilidade de um gateway OpenRouter.

Sem assinatura elegível, usar a contingência OpenRouter com saldo e orçamento
confirmados, preservando revisão por outra família. `route_wait` fica persistido
para o dispatcher retomar automaticamente; o operador não precisa voltar ao chat.
Durante recuperação manter `--resume-only` ativo, conforme [frota.md](frota.md),
em vez de desligar o controlador junto com os heartbeats de LLM (USR-473).

## Inicio e roteamento

Antigravity e Codex atuam como interfaces de operacao interativa para coordenar a fabrica pelo chat. No inicio de uma sessao:

```powershell
$env:DARKFAC_OPERATING_HARNESS = 'antigravity' # ou 'codex'
python -m core.ops.coordination --harness antigravity --entry short-request
Get-Content "$env:DARKFAC_STATE_ROOT/coordination/last_receipt.json"
python -m core.ops.briefing
python -m core.learning.cli prime --domain coordenacao
```

O briefing e UTF-8 e somente leitura. Mostra a fila do control store, acoes abertas do backlog e fontes dinamicas, estado dos workers sem executar atualizacao/convergencia, PRs abertos, snapshots de quota e o handoff versionado em `docs/operacao/HANDOFF.md`. Cada secao tem fallback independente: falha do banco usa a fila local em memoria; `gh` ausente, sem autenticacao, com erro ou timeout informa que PRs estao indisponiveis. Falha de uma secao nao interrompe as demais. O briefing nao executa probes de quota.

Com `DARKFAC_OPERATING_HARNESS=antigravity`, o roteador pode eleger Antigravity para `development` somente nesta interface interativa e somente quando a cota conhecida excede o piso de 15%. Quando o harness do Antigravity for usado, adota-se o **Gemini 4 Neon** (idealmente **Orchestrator (Neon)**) como modelo principal para coordenação da fábrica e tarefas de alta inteligência, e o **Gemini 4 Hydrogen High** ou **Gemini 4 Argon High** para tarefas específicas em subagentes. Se eleito, implemente no proprio chat. Quando outro harness for eleito, encaminhe o ticket ao fluxo canonico:

```powershell
python C:\dev\DarkFac\run_ticket.py USR-XXX
```

A frota tambem nao elege `claude` quando a cota conhecida do plano esta em `coordinator_reserve_pct` (35) ou menos e ha heartbeat ativo de sessao interativa (`coordinator_heartbeat.json`, TTL de 30 min, renovado por `scripts/claude_statusline.py` e `scripts/live_run.py`) (USR-490 / USR-528), reservando o plano ao chat do operador; sem sessao ativa, a frota volta a usar `claude` acima de 15%. Antigravity nunca e elegivel em modo headless ou frota: `fleet_dispatcher`, workers, `--fleet` e pump nao podem usa-lo. Esses caminhos seguem a rota de desenvolvimento do despachante. Se harnesses locais de alta capacidade estiverem esgotados para o estagio `planning` ou `development`, o roteador aciona dinamicamente a contingencia OpenRouter via Fronteira de Pareto (`resolve_pareto_openrouter_model`, USR-440/USR-444) sem modelos hard-coded, garantindo classe GPT Sol / Claude Opus para planejamento, resolucao automatica de wire IDs de API e governanca estrita de orcamento.

O `run_ticket.py` revalida a cota de `development` antes de cada fatia do plano, com um `pick` fresco sobre a leitura daquele momento. Um plano de uma fatia faz esse pick uma vez. Um plano de várias fatias repete o pick antes de cada agente, e a leitura pode trocar o harness write entre fatias. O pin `--harness` e o `--force` do preflight nao iniciam, numa fatia, um harness com headroom conhecido de 15% ou menos, ou sem leitura. Com `--fleet`, esse pick usa `execution_context` headless: Antigravity nao inicia a fatia mesmo sendo o harness de operacao, com Google acima de 15% e os demais no piso. Sem rota elegivel o processo espera (codigo 75, JSON com `cause` `route_wait`, `stage` `BUILD` e o caminho da worktree), nao chama o agente da fatia, nao comeca a entrega e a worktree permanece, inclusive um arquivo gravado durante o PLAN e o trabalho das fatias anteriores. `_discard_untouched_workspace` e `_report_workspace_fate` nao removem esse diretorio.

Depois da worktree e antes de PLAN, o mesmo launcher recusa o interpretador fora do contrato do portao (USR-489): Python anterior a 3.12, modulo ausente em `requirements.txt` (incluindo `importlinter`, pacote `import-linter`) ou arquivo ilegivel. A saida e 2, PLAN nao comeca, e o stderr traz `host_preflight_failed` com o comando de correcao.

Antes dessa worktree e do PLAN, a admissao (`core.line.admission`) confirma rota de planning, de development e de review em outra familia, alem de um worker de gate com capacidade explicita (`workers` inteiro maior que zero, `busy` false e leitura com menos de 90 segundos). Falta de rota, capacidade zero, worker ocupado, leitura stale, colecao vazia ou health generico (`status=ok` sem esses campos) encerra com exit 75, JSON `route_wait` e o ticket em `planned`, sem criar worktree. Um `allow` nao substitui o `pick` de cada estagio. Com `--fleet`, a admissao de build tambem e headless e deixa Antigravity fora das caps de escrita.

Se a política de dados do host remover as rotas, `cause` continua sendo `route_wait` e `policy_cause` informa `data_policy`, os provedores bloqueados e `source_file`. Quando o host divergir, `policy_cause.host_diagnostics` mostra `data_policy_host_divergence` e os caminhos compartilhado e local. Compare a fonte efetiva com `.factory/config/data_policies.json`; um arquivo legado divergente em `.factory/enterprise/configs.json` permanece ativo.

### Worktree preservada e recibo de admissao (USR-520)

No projeto `darkfac`, antes de examinar o checkout compartilhado, o launcher procura uma worktree preservada elegivel do mesmo ticket e a reaproveita; alteracoes pendentes em `C:\dev\DarkFac` nao bloqueiam essa retomada. Sem worktree elegivel, checkout sujo continua encerrando como `shared_checkout_dirty`, salvo `--allow-dirty-shared-checkout`.

Escolhida a worktree, e antes do PLAN, o `run_ticket.py` publica o recibo de admissao em `.factory/tmp/launch_receipts/<launch_id>.json` (o id vem de `DARKFAC_LAUNCH_RECEIPT_ID`, quando definido). Falha ao gravar o recibo gera um aviso no log e a execucao segue. Na via expressa do owner (`python -m core.line.express_lane run --ticket <ID>`), so a linha `admitido: <ticket>; worktree: <caminho>` indica sucesso; `recusado: ...` e `recibo de admissao ausente: ...` encerram com exit 1. O contrato completo esta em [frota.md](frota.md).

### Wake do grokbox e comunicacao externa (USR-456)

No preflight, o launcher consulta a saude do grokbox. Se estiver indisponivel, registra a supressao com a causa `external_communication_not_authorized` e continua a execucao sem enviar email. Prompt, variavel de ambiente e outras opcoes nao concedem autorizacao. O envio exige o opt-in dedicado na propria chamada:

```powershell
python C:\dev\DarkFac\run_ticket.py USR-XXX --allow-grokbox-wake-email
```

Esse argumento autoriza somente o email de wake do grokbox. Envios autorizados continuam limitados a uma tentativa por janela compartilhada de 30 minutos entre worktrees; falha no estado do throttle ou no envio suprime o email sem interromper o launcher.

## Raiz do portao na worktree candidata (USR-516)

Na entrega em frota, `run_ticket.py` executa o portao oficial com a raiz do projeto apontada explicitamente para a worktree candidata (`DARKFAC_PROJECT_ROOT`). Isso impede que um valor herdado do checkout compartilhado direcione o runner para outra arvore. As configuracoes de estado da frota, como `DARKFAC_STATE_ROOT`, continuam no ambiente do processo filho. O portao valida a candidata e falha fechado se ela estiver suja.

Se a entrega de um ticket antigo encontrar conflito no rebase, a recuperacao tenta
reaplicar ate dois commits do ticket sobre a base atualizada. A resolucao fica
restrita ao diff do ticket; sem rota ou quando o cherry-pick falha, o candidato
original permanece preservado em hold tecnico. O fluxo completo esta em
[merge autonomo](merge_autonomo.md#recuperacao-de-conflitos-de-rebase-pequenos-usr-548).

## Entrega de ticket so na fila (USR-424)

`run_ticket.py --create` so marca `channel:<x>` com `--channel chat|hub|telegram` explicito (EC-05); defeitos e tickets da fabrica nunca levam canal.

`--resume-delivery` resolve o id antes de exigir o `demands.json` da worktree, nesta ordem: ledger da worktree, fila duravel do control store, arquivo do checkout compartilhado e `origin/main`. Para `darkfac`, a fila materializa o mesmo id no ledger da worktree, sem `next_ticket_id`, sem o agente de correcao e sem copiar o ledger compartilhado; para projetos externos (`project_id != "darkfac"`), o ticket retornado do control store nao cria `.factory/demands/demands.json` no repositorio externo. O arquivo do checkout compartilhado segue para a entrega sem gravar a worktree e sem criar linha na fila. Id so em `origin/main` continua encontrado; o rebase posterior traz a linha. Id ausente nos quatro locais encerra com exit 1, `ok=false`, `cause=ticket_absent` e `error` no formato `Ticket <ID> not found in demands store`. O stderr cita o ledger da worktree, a control store, o checkout compartilhado e `origin/main`. O ledger e o `control.db` permanecem como estavam. `run_ticket.py USR-XXX` carrega o id no ledger do checkout (a fila entra nessa leitura) e, se faltar, em `origin/main`.

No projeto `darkfac`, validacao e revisao ja vigentes para o mesmo candidato nao rodam de novo. `ValidationReport.candidate_digest` fica em `validation.json`. Um relatorio `passed` cujo digest coincide com o candidato atual permanece e o portao nao roda, tambem quando so a politica de revisao mudou. Digest vazio permanece so quando a ultima rodada de `review_state` e `approve`, `approval_binding_valid` aceita o candidato e a politica, e `forced` e false. Digest diferente, `passed=false`, veredito diferente de `approve` ou digest vazio sem esse binding apagam `validation.json` e o portao roda. O veredito so apaga digest vazio; digest coincidente permanece. Aprovacao vigente nao chama o revisor: `review_verdict.json` approve e mantido ou reescrito como `approve`. `merge.json` e o relatorio de deploy do attempt anterior sao removidos mesmo quando a validacao e reaproveitada. Mudanca de `candidate_digest` roda o portao e a revisao de novo.

## Cota ausente ou antiga

O briefing le apenas snapshots locais e mostra idade e causa estruturada quando disponiveis. Snapshot ausente, invalido ou `STALE` nao confirma percentual. Na rota interativa, o harness de operacao Antigravity continua elegivel com aviso explicito de cota desconhecida/antiga enquanto a telemetria e reparada; esse fail-open e restrito a preferencia do operador no chat e nao muda o piso para qualquer snapshot atual conhecido. A causa da falha fica registrada pelo medidor `antigravity_rpc`. Execucao headless continua excluida mesmo que a cota esteja atual.

Para solicitar uma leitura atualizada fora do briefing, use o comando de contas autenticado conforme o runbook de quota; nao interprete uma falha do probe como percentual zero ou como amostra nova.

## Guardas de fim de turno agnosticas (USR-431)

Para garantir a disciplina de entrega e continuidade independentemente do harness (Claude Code, Codex, Antigravity ou Grok Build), as guardas de fim de turno sao centralizadas em `core/ops/turn_guard.py`:

```powershell
# Verificar invariantes de encerramento de turno (learning pack, handoff e sessao)
python -m core.ops.turn_guard --check

# Encerramento de sessao no registro unificado de execucoes
python -m core.ops.turn_guard --finish-session --harness codex --status succeeded --evidence "PR #810"
```

O `turn_guard` valida se alteracoes em arquivos de codigo (`core/`, `hub/`, `scripts/`, `tests/`, `run_ticket.py`) possuem o respectivo learning pack em `.factory/learning_packs/`. Em caso de violacao, encerra com codigo de saida `2` e mensagem orientando a geracao do artefato. O hook `stop_hook_artifacts.py` delega a mesma verificacao ao `turn_guard`, assegurando fonte unica das regras.

O `turn_guard` tambem valida o conteudo de `<ID>.json` (USR-522). Com mudancas detectaveis no diff contra a base ou na worktree (fora de `.factory/learning_packs/`), `files` vazio, JSON malformado ou sem a lista `files` encerra com codigo `2` e o comando para regerar o pack, mesmo quando as mudancas estao fora das pastas de codigo. Sem mudancas detectaveis, a checagem passa. A exigencia de existencia do pack continua restrita a alteracoes de codigo. Detalhes da geracao em [learning_pack.md](learning_pack.md).

## Encerramento e continuidade

Antes de encerrar uma sessao, atualize `docs/operacao/HANDOFF.md`: incremente a versao, atualize a data e registre estado, decisoes, pendencias e o proximo passo para o operador seguinte. Nao inclua segredos, prompts ou dados pessoais. Mantenha `docs/FASE_ATUAL.md` alinhado quando mudar um fato operacional persistente.

## Respeito a hosts desabilitados (USR-430)

O operador interativo e os scripts de esteira (`run_ticket.py`) honram `DARKFAC_FLEET_DISABLED_HOSTS` tanto na frota de execucao quanto no despacho de workers remotos para teste oficial, prevenindo envio de jobs ou sondas a maquinas dedicadas a outras tarefas (ex.: Desktop indexando o Segundo Cerebro).

## Sentinela da Linha e monitoramento autonomo a cada 45m (USR-439)

O monitoramento da fabrica opera de forma agnostica e centralizada em `core/line/sentinel.py`, garantindo deteccao perene de deadlocks e estagnacoes sem depender exclusivamente da sessao interativa do chat:

- **Intervalo deterministico de 45 minutos (2700s)**: calculado por delta de timestamp (`last_run_epoch`), eliminando a assimetria do cron standard 5-campos (`*/45` que dispararia aos :00 e :45, gerando intervalo de 15m).
- **Cobertura multi-harness**:
  - `fleet_dispatcher.py`: executa `sentinel_hook` a cada ciclo (com guarda temporal de 45m) na frota headless contínua 24/7.
  - `core/ops/briefing.py`: exibe a secao `## Sentinela da Linha` e dispara verificacao automatica no inicio de sessao para Claude Code, Codex, Antigravity e Grok.
  - `core/ops/turn_guard.py`: executa checagem nao-bloqueante nos encerramentos de turno.
  - `scripts/run_sentinel.ps1`: script PowerShell para execucao direta ou agendamento no Task Scheduler do Windows.
- **Alertas claros no Telegram**: em caso de parada por falta de rota (todas as contas <= 15%) ou jobs travados em voo sem escrita em log ha mais de 45m, dispara notificacao clara em linguagem para leigo conforme padrao USR-438 via `NotificationService`.
- **Fila ociosa (USR-501)**: host livre, rota de desenvolvimento e ticket elegivel (`select_tickets` ou `queue_remaining` do ciclo da frota), com `running_fleet_runs` e `in_flight` vazios, gravam `idle_since_epoch`. O achado `idle_queue` e o alerta no Hub e no Telegram (`NotificationService`, canal ALL) saem so depois de passar de 15 minutos (900s). A mesma chave de episodio nao reenvia. Com a condicao zerada, um episodio novo pode alertar. A fila integralmente retida por hold/backoff/falha por mais de dois ciclos, sem execução e com host livre, recebe `stalled_blocked` e causas agregadas, com um alerta por episódio. A amostra leve também atualiza esse estado sem sondar cotas.
- **Amostra leve (USR-501 T2)**: dentro dos 2700s, `maybe_run_sentinel` nao chama `check_factory_status`, `pick` nem `read_quotas`. O relogio de 15 min avanca com o estado do despachante, a rota em cache e `running_fleet_runs`. O ticket elegivel dessa amostra sai de `queue_remaining`; estado ausente nao faz `git fetch` nem trata `pending_tickets` como fila. A sonda de 45 min e `--force` seguem com o relatorio de rotas e cotas.
- **Status ativo sem processo (USR-501 T3)**: `in_flight` de host local, `pending_delivery` com status `running` e reserva local com status `active` geram o achado `status_without_process` quando o ticket e o pid nao estao em `running_fleet_runs` e o heartbeat passou de 120s. Processo vivo ou heartbeat com ate 120s nao alerta. Run cujo host esta fora de grokbox, notebook e desktop nao entra na amostra. O alerta vai ao Hub e ao Telegram (`NotificationService`, canal ALL) uma vez por episodio. O sentinela nao grava reserva, entrega pendente, trava nem estado do despachante, e nao muda o status da linha. No briefing esse achado aparece como `active_without_process`.
- **Trava anterior ao merge (USR-501 T4)**: `line.lock` e `line.fleet-*.lock` geram o achado `stale_lock` quando `LineLockInfo.started_at` e anterior ao committer time do `merge_sha` em `merge.json` do mesmo ticket. Trava adquirida depois desse merge, trava sem merge resolvivel e merge de outro ticket ficam em silencio. Se a leitura de git falha, o mtime do arquivo nao substitui o committer time. O alerta vai ao Hub e ao Telegram (`NotificationService`, canal ALL) uma vez por episodio e nao apaga a trava.
- **Amostra de 15 minutos sem sonda de cota (USR-501)**: dentro da janela de 45 minutos, a amostra leve avalia `idle_queue`, o status ativo sem processo e `stale_lock` sem `pick` nem `read_quotas`. O briefing lista `idle_queue`, `active_without_process` e `stale_lock` quando esses achados estao presentes.

## Capacidade de escrita interativa no roteador (USR-436)

O roteador valida as capacidades com `agent_cli.supports(harness, mode)` antes de ranquear candidatos para o estagio `development`. Com `operating_harness=antigravity` em sessao interativa (fora do modo headless), o Antigravity declara capacidade de escrita para desenvolvimento no chat, viabilizando sua eleicao quando a cota estiver saudavel acima do piso de 15%. Em execucao headless, na frota ou com outro operador, Antigravity permanece estritamente somente-leitura.

Na recuperacao USR-452, uma falha real de teste com contagem no HARNESS_RESULT nao e tratada como worker indisponivel por conter essa mensagem no traceback. O launcher corrige o candidato antes de repetir o portao; nao chama o owner para resolver essa classificacao tecnica.

## Negação ao alterar o motor no chat (USR-494 T2)

Self-Modification, ou `permission denied` ao editar `core/line`, `core/harness`, `run_ticket.py` ou `scripts/line_validate.py`, grava `self_modification` e a tag `line-block` no control store, uma vez. O run não relança essa edição. `protected_path` e `permission denied` de banco ou ACL não entram nessa causa. A linha impressa é `[ERRO NA ENTREGA] causa: self_modification`. A fábrica abre uma ação do owner com um único comando, `python -m core.line.express_lane run --ticket <ID>`. Registrar de novo devolve a mesma ação aberta. O comando lista todas as falhas do host, inclusive o piso de cota, e só então executa o ticket.

## Diagnostico de holds por ticket (USR-484)

`python -m core.ops.briefing` inclui holds duraveis por ticket com a causa e a
quantidade de ocorrencias. Um hold por três falhas de candidato fica restrito ao ticket
afetado e persiste mesmo com novo candidato, contexto, host ou main. Infraestrutura
não cria hold por repetição: usa backoff persistido de 10 minutos até 2 horas. O briefing tambem continua
mostrando o estado da recuperacao global separadamente, para distinguir um ticket
retido de uma frota em recuperacao serial.

## Recuperacao de CI sem repetir BUILD (USR-473)

CI vermelho permite uma correcao tecnica na mesma worktree. O orcamento fica em
`ci_recovery.json` e sobrevive a retomadas. Uma alteracao retorna codigo 75 e
retoma a entrega pelo portao completo e pela revisao independente do novo candidato;
nenhum push ou merge da correcao acontece antes dessas provas. Sem rota, a worktree
fica preservada para retomada automatica. Esgotar essa tentativa registra falha
tecnica e tenta reabrir o ticket em `planned` com causa `ci_recovery_budget_exhausted`.
O comentario no PR, com a causa e o ID, so sai depois que essa reabertura ficou
duravel em `planned` ou `hold`. Se `requeue_ticket` falha, o marcador `exhausted`
sai de `ci_recovery.json`, o comentario de sucesso nao e publicado e a espera
continua reintentavel. A espera so encerra como terminal depois dessa transicao,
sem exigir evidencia de deploy.
`run_ticket.py --recovery --run-id <id>` ativa a reserva canonica de uma entrega global e usa a identidade recebida do dispatcher. O launcher verifica o gate antes de iniciar qualquer agente; `gate_busy` retorna como espera estruturada.

## Revisao sem outra familia disponivel

**Revisao desligada (29/11/2026).** Enquanto `run_caps.review_required=false` em `.factory/config/line_routing.json`, a cascata abaixo nao roda: `run_ticket.py` grava o veredito `approve`, marca a fase `review` como `skipped` e segue para o PR. Para religar, volte o campo para `true`.

A sessao interativa e a frota usam a mesma cascata de revisao (USR-488): outra familia por harness, outra familia pelo OpenRouter, mesma familia com outro modelo e, por fim, o mesmo modelo com persona adversarial. O nivel usado fica registrado no veredito; a admissao nao exige mais rota de revisao nem de portao (so `development` e, sem plano, `planning`). Cota desconhecida degrada para tentar a assinatura antes do OpenRouter (USR-504). Detalhes em [roteamento](roteamento.md).

### Falha de rota e retomada da revisao (USR-512)

Durante REVIEW, uma falha de infraestrutura ou resposta JSON invalida torna a rota
inelegivel para o mesmo candidato e a mesma politica de revisao. Falha de infraestrutura
exclui o par harness/modelo; JSON invalido exclui o harness. Assim, um modelo Grok
declarado por um harness Codex nao e tentado novamente como se fosse outra rota. Timeout
tambem registra o harness em `timed_out_harnesses`. Cancelamento, caminho protegido e
`self_modification` encerram pela causa correspondente, sem trocar de rota.

Se restar uma rota compativel, REVIEW a tenta. Quando todas as rotas falham ou ficam
indisponiveis, `run_ticket.py` grava uma espera retomavel (`no_route_available`) e
preserva a worktree e a validacao do candidato. O dispatcher pode reabrir essa espera
quando uma rota surgir, retomando com `--resume-delivery` na mesma worktree, sem repetir
PLAN ou BUILD. A retomada exige que o gate continue ligado ao digest atual e que ainda
nao exista revisao/aprovacao para esse candidato; evidencia ausente ou divergente
permanece bloqueada. As exclusoes de rota deixam de valer quando muda o candidato ou a
politica de revisao.

No rebase da entrega (USR-475), conflito so em `.factory/demands/demands.json`, `.factory/owner_actions/owner_actions.json` ou `docs/FASE_ATUAL.md` e resolvido com a versao do `origin/main`, e a linha do proprio ticket volta ao ledger.
Etapa DOCS reprovada após a reinvocação única encerra com causa `docs_sync_failed` (candidato): atualize a página do manual indicada pelo docs-sync e retome.

Relancamento de ticket (USR-447): com plano valido para a mesma demanda o launcher nao replaneja, pula as fatias ja concluidas e, se todas estao prontas e ha diff, vai direto ao portao. Detalhes em `docs/manual/motor.md`.

O commit do agente de conserto regrava o vinculo de build (USR-447): o candidato reparado continua retomavel por `--resume-delivery`.

## Resultado da publicacao na esteira ao vivo (USR-455)

Toda chamada de `run_ticket.py` (ticket completo, `--resume-delivery` isolado, ou a entrega em processo filho) e toda chamada de `scripts/live_run.py` termina com uma linha no stderr informando se as fases desta execucao chegaram ao Postgres da nuvem que o DarkHub le:

```
[ESTEIRA] progresso publicado no Hub (darkhub.ggcampos.com/live).
[ESTEIRA] progresso mudo - <motivo curto, sem senha e sem URL>
```

O operador ve esse veredito sem abrir log algum. Publicacao mudo preserva o exit code. Com `--json` a linha continua so no stderr (o stdout permanece um JSON unico) e o mesmo veredito tambem fica em `live_progress` no payload JSON (`published`, `warning`, `cause_code` e, em falha, `failure` com fase, categoria e mensagem sanitizada). A linha e o JSON nao trazem senha nem URL de banco. Em retomada isolada (`--resume-delivery`), `run_ticket.py` publica `preflight`, `workspace` e `agent` como `succeeded` (e `gate` como `succeeded` em `reuse_validation`), e `scripts/live_run.py` encerra a fase anterior quando a seguinte recebe `--status succeeded` (USR-533).

O sink resolve a mesma URL (`DARKFAC_HF02_DATABASE_URL`) que o control store, incluindo host, porta e
`sslmode` da URL/`PGSSLMODE`, mas com limites proprios e mais largos que os 5 s de conexao do control
store. Cada timeout aceita um valor positivo; vazio ou invalido cai no padrao, e o valor e limitado ao teto.
O numero de retries aceita `0` a `2` (padrao `1`).

| Limite do sink | Variavel | Padrao | O que limita |
| --- | --- | --- | --- |
| `connect_timeout` | `DARKFAC_LOCAL_PROGRESS_CONNECT_TIMEOUT_S` | 10 s (max. 30) | abrir a conexao |
| `statement_timeout` | `DARKFAC_LOCAL_PROGRESS_STATEMENT_TIMEOUT_S` | 10 s (max. 30) | cada comando PostgreSQL |
| limite total da publicacao | `DARKFAC_LOCAL_PROGRESS_WRITE_TIMEOUT_S` | 30 s (max. 120) | cada chamada de publicacao |
| retries | `DARKFAC_LOCAL_PROGRESS_RETRIES` | 1 (max. 2; 0 desliga) | novas tentativas depois de descartar a conexao que falhou |

Tabela de `cause_code` do publicador (classifica uma tentativa de escrita que falhou):

| `cause_code` | Quando |
| --- | --- |
| `no_url` | nenhuma variavel de banco (nem `control.db`) |
| `missing_driver` | `psycopg` ausente |
| `dns_error` | o host da URL nao resolveu |
| `tcp_timeout` | a rede nao respondeu no tempo configurado |
| `connection_refused` | porta fechada ou servico fora |
| `auth_failed` | usuario ou senha incorretos |
| `missing_table` | `local_run_events` ausente e sem `CREATE` |
| `read_only` | sem `INSERT` em `local_run_events` |
| `unknown` | excecao fora da lista |

Para comparar o control store e o sink sem rede ou escrita (host, porta, `sslmode`, timeout e presenca de credenciais, sempre redigidos): `python C:\dev\DarkFac\scripts\live_progress_doctor.py`. A `causa` desse doctor (`dsn_divergente`, `timeout_curto`, `credencial_ausente`, `host_sem_rota`, `no_url`, `ok`) e um codigo distinto do `cause_code` acima: compara os dois destinos, nao classifica uma excecao. Detalhe operacional: `docs/runbooks/live_progress.md`.

## Limpeza de tentativa sem implementacao (USR-500)

Se o agente falhar sem gravar implementacao, o launcher remove a worktree apenas quando
ela continua na base e a unica alteracao e o ledger criado pela propria tentativa. Qualquer
outro arquivo alterado, processo ativo, lock ou estado de processo nao verificavel mantem a
worktree para diagnostico. A espera `route_wait` continua preservada para retomada.

## Preflight de MCP opcional

O preflight do Claude consulta os servidores opcionais em `~/.claude.json`. Arquivo ausente
ou inacessivel, inclusive quando a consulta de existencia recebe `PermissionError`, e tratado
como configuracao opcional indisponivel e nao interrompe a execucao do ticket. Para exigir o
modo MCP estrito explicitamente, use `DARKFAC_STRICT_MCP_CONFIG=1`.

## Diagnostico e replay de alerta no Telegram (USR-536)

O canal Telegram do owner entrega o alerta operacional pelo bot `owner` ao primeiro destino efetivo: `authorized_chat_ids` e, se a lista ficar vazia, `authorized_user_ids`. Zero nao e destino. O comando localiza o `NotificationEvent` pelo `notification_id`. Sem token ou sem destino a execucao e recusada (codigo 2) e a saida nao traz token, chat, titulo nem texto.

Diagnostico, sem chamar `sendMessage`:

```powershell
python C:\dev\DarkFac\scripts\telegram_delivery_check.py --notification-id notif_3e46d90ee946
```

Replay. A segunda execucao do mesmo `notification_id` devolve `already_delivered` e nao chama `sendMessage` de novo. Falha transitoria permanece no outbox; timeout ambiguo fica `uncertain` e tambem nao e reenviado.

```powershell
python C:\dev\DarkFac\scripts\telegram_delivery_check.py --notification-id notif_3e46d90ee946 --replay
```

Estado consolidado do canal Telegram: o alerta usa o bot owner e o primeiro destino efetivo de `load_telegram_config` (ambiente do processo ou `.env` do checkout; id zero fica de fora). Sem token ou sem destino o comando recusa e nao chama `sendMessage`. O diagnostico de `notif_3e46d90ee946` neste processo encontrou o evento e recusou com `missing_token`, sem imprimir titulo, texto, token ou chat. Quando token e destino existem, o replay imprime `notification_id`, `role`, `message_id` e `timestamp`; a execucao seguinte do mesmo id devolve `already_delivered`.

## Saude do MCP Segundo Cerebro (USR-584)

O conector auxiliar em `core/knowledge/segundo_cerebro_client.py` sonda o endpoint canonico `http://127.0.0.1:18788/mcp`. `SEGUNDO_CEREBRO_MCP_URL` troca o endereco. `off` (ou vazio) mantem o runner local legado. A sonda faz POST JSON-RPC `initialize` e so considera o servidor no ar quando a resposta HTTP e uma mensagem MCP valida, em JSON ou SSE, dentro de 2 segundos. Porta TCP aberta, sem essa resposta, fica indisponivel.

Conexao recusada, timeout, corpo invalido e handshake rejeitado devolvem `SecondBrainStatus.available=false` com diagnostico sanitizado. Nenhuma dessas falhas escapa como excecao. `search` devolve `INSUFFICIENT_EVIDENCE` e `citations` vazio. `read`, `neighbors` e as demais chamadas devolvem erro estruturado com `code` `mcp_unavailable` ou `mcp_request_failed` e `available` falso.

O diagnostico da CLI continua sendo um JSON valido, tambem com o servidor fora:

```powershell
python -m core.knowledge.cli status --json
```

Token, valor de header e segredo de `SEGUNDO_CEREBRO_API_KEY` ou `MCP_AUTH_TOKEN` nao entram no JSON nem no log. O campo `mcp_endpoint` fica so com esquema, host, porta e caminho.

## Alertas de hold (USR-549)

Falhas técnicas recuperáveis e episódios de fila bloqueada ficam no DarkHub.
As regras de Telegram abaixo se aplicam aos bloqueios que exigem decisão e às causas
ainda sem classificação.

Alertas operacionais do bot owner usam `TELEGRAM_OWNER_CHAT_ID` primeiro e, quando nao configurado, podem recorrer a `TELEGRAM_AUTHORIZED_CHATS`/`TELEGRAM_ALLOWED_CHATS` e a `authorized_chat_ids` do JSON local. Holds de ticket (`notify_ticket_hold`) exigem o destino dedicado: nao recorrem a chats nem usuarios compartilhados (`TELEGRAM_AUTHORIZED_USERS`/`TELEGRAM_ALLOWED_USERS`). Configure `TELEGRAM_OWNER_CHAT_ID` como ID numerico do chat privado do owner no ambiente do servico que executa a linha. Se estiver ausente ou invalido, o evento permanece no DarkHub com essa instrucao visivel, registra `missing_destination` e nao declara entrega Telegram nem cria item de outbox.

Para conferir o caminho ponta a ponta, configure temporariamente `TELEGRAM_OWNER_CHAT_ID` no ambiente e provoque um hold de ticket; confirme uma chamada `sendMessage` ao chat dedicado e `telegram` em `delivered_channels`. Sem a variavel, confirme o alerta no DarkHub com a instrucao de correcao, `delivered_channels` sem `telegram`, log `missing_destination` e nenhuma chamada HTTP ou entrada no outbox. O ID do chat nao deve aparecer no evento nem nos logs.

## Checkpoint de BUILD e recuperacao de rebase (USR-475)

Na operacao interativa e na retomada pelo launcher, `run_ticket.py` vincula `progress.json` ao
digest de plano, candidato e worktree (`build_evidence_mismatch` preserva os artefatos sem
resetar plano ou fatias). Em conflito tecnico de rebase na entrega, `core/line/rebase_recovery.py`
aplica primeiro ajuste deterministico e limita a inferencia pelo fingerprint antes de registrar
`technical_hold`, preservando arquivos protegidos e a worktree para retomada. No calculo
de digest sem Git (`_non_git_candidate_digest`), arquivos dentro de `state_root()` sao
ignorados para que artefatos de stage nao alterem `candidate_digest`. Na etapa `REVIEW`,
`run_ticket.py` remove `harness:antigravity` das caps em contexto `headless` sem
`ANTIGRAVITY_LS_ADDRESS` configurado (USR-519, USR-531).

`run_ticket.py --create` recusa `--project` desconhecido com exit 2 e `--queue-only` nao sonda cota (USR-560).

Retomada de ticket (USR-547): worktree preservada so com DEMAND/GRILL e sem alteracoes e resetada e replanejada; ticket com todas as fatias concluidas cujo commit ja esta em `origin/main` segue para entrega. Detalhes em [motor.md](motor.md). EC-02: a retentativa de projeto externo tambem reaproveita a worktree preservada, e `[STEP_TIMEOUT]` no portao sai com 75 sem reinvocar o agente de correcao. Merge externo sem aceite comercial marca o ticket `completed` na fila canonica com o sha e o PR; conflito no merge externo passa pelo resolvedor de rebase e tenta a entrega mais uma vez.

## Política adicional do Codex Auto-review (USR-476)

A autorização permanente do owner evita repetir o mesmo aceite operacional apenas no projeto `darkfac` e no checkout `C:\dev\DarkFac` ou worktree dessa mesma origem. Ela se aplica somente como texto adicional em `auto_review.extra_policy`; não substitui a política padrão, não altera sandbox, cotas, tetos de gasto ou destinos aprovados e não dispensa revisão independente, gates, deploy checks ou governança assinada. Negativa real da política externa ou padrão deve ser respeitada sem repetir a operação por outra rota. Continue somente trabalho independente que permaneça autorizado.

Antes de operações sujeitas ao Auto-review, faça cópia de segurança do arquivo e instale a política pelo módulo versionado. O instalador só grava `auto_review.extra_policy`, preserva as demais configurações e executa um probe isolado do Codex com `--strict-config` e `config/read`; em falha, restaura a configuração anterior.

```powershell
Copy-Item "$HOME\.codex\config.toml" "$HOME\.codex\config.toml.usr-476-backup"
python -c "from pathlib import Path; from core.line.codex_auto_review import install; print(install(Path.home()/'.codex'/'config.toml', Path.cwd()))"
python -c "from pathlib import Path; from core.line.codex_auto_review import inspect_installation; print(inspect_installation(Path.home()/'.codex'/'config.toml', Path.cwd()))"
```

Considere ativo somente o resultado com `eligible_root=True`, `installed=True`, `loaded=True` no recibo de instalação e `present=True` no check. Não publique o conteúdo da configuração, que pode conter outros dados locais. Para rollback, encerre os processos Codex que possam estar usando o arquivo e restaure a cópia feita antes da instalação:

```powershell
Copy-Item -Force "$HOME\.codex\config.toml.usr-476-backup" "$HOME\.codex\config.toml"
```

Codex carrega configuração ao iniciar o processo. Sessões já abertas não recebem a nova política automaticamente; inicie um novo processo Codex. Se a operação exigir continuar na sessão atual, só a trate como ativa após uma leitura comprovada da configuração efetiva nessa sessão. Consulte também [política versionada](../../core/line/codex_auto_review_policy.md).
