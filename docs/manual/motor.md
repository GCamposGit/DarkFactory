<!-- covers: run_ticket.py, core/line/stages.py, core/line/ticket_engine.py, core/line/ticket_stages.py, core/line/ticket_extras.py, core/line/route_wait.py, core/line/admission.py, core/line/review_payload.py, core/line/stage_review.py, core/line/rebase_recovery.py, core/line/documentary_publication.py -->
# Motor da esteira

Quando a revisão é obrigatória, o limite de rodadas conta correções. O motor submete
a última alteração ao revisor. Uma retomada com parecer esgotado pode usar o parecer
salvo para corrigir o candidato e validá-lo novamente.

Tickets validam pelo perfil `pr`: local por padrão (`--local`) ou via worker remoto da frota com `--remote-required` quando `DARKFAC_FLEET_GATE_REMOTE=1` (sem bloquear na RAM do Notebook antes do envio remoto). O comando do portão sempre usa o `python.exe` de console, mesmo quando o `run_ticket.py` roda sob `pythonw.exe` (ver `docs/manual/frota.md`). O perfil executa afetados contra o merge-base de
`origin/main`, contratos e fumaça fixa, sem pré-teste focal duplicado. Seleção
incerta registra `scope=affected_fallback` e roda fumaça, deixando a suíte
completa para Linux/CI. Em execução local, com 1,5 GiB livres o portão degrada para `-n 0`; abaixo
disso espera até 300s e retorna 75 (`gate_insufficient_ram`), sem chamar o agente
de correção. `DARKFAC_GATE_SCOPE=full` restaura o caminho anterior com `--quick`
e despacho remoto estrito. A admissão prévia permanece regida pelo seu contrato.
`_build_candidate_digest` ignora `.factory/demands/demands.json` em projetos externos (`project_id != "darkfac"`), mantendo-o incluído no `darkfac`; entregas externas válidas (`delivered` ou `awaiting_commercial_acceptance`) emitem `[DELIVERY_EXTERNAL]` em vez de `[DELIVERY_MERGED]`. Merge externo sem aceite comercial fecha o ticket como `completed` na fila canônica (`_complete_external_ticket`, evidência `<sha>:merged (<PR>)`): sem isso o ticket ficava `planned` e a frota o despachava de novo (PH-01, 29/11/2026). Conflito no merge de produto externo (o main andou durante o CI e a ressincronizacao do `deliver_branch` parou em `conflict`) passa pelo mesmo `resolve_rebase_conflict` da sincronizacao antes do portao e tenta a entrega uma vez mais; antes o ticket parava em `rebase_conflict` com o PR aberto (PH-06 contra PH-07 no README, 29/11/2026).
Detalhes de seleção, prazo e recuperação de crash em [portao.md](portao.md).

## Identidade headless e recibo de execução (USR-471)

O launcher fixa o harness da execução por processo e encaminha identidade de projeto/estado
para o bootstrap da frota. A preferência `DARKFAC_OPERATING_HARNESS` da sessão interativa
não deve ser herdada por serviços headless; quando `admit()` e `pick()` são chamados sem
`execution_context` explícito, assumem `resolve_process_identity().execution_context` (em vez
de forçar `"interactive"`), mantendo o erro `execution context mismatch` apenas quando o
chamador exige explicitamente um contexto incompatível com o ambiente. A etapa de revisão conserva no recibo o modelo,
família, duração e o resultado validado; modelo divergente, schema inválido ou revisão da
mesma família não contam como entrega real.

O launcher prioriza o `[HARNESS_RESULT]` final ao classificar um gate falho
(USR-452). Com testes descobertos e saída1 da suíte, mensagens de timeout ou
worker indisponível citadas dentro de um traceback não autorizam repetir a suíte
como falha de transporte. Timeout real continua identificado pela saída124.
Se só o teto de tempo local estourou, sem teste falho, o motor entrega com o CI Linux como portão: ver
"CI Linux como portão de reserva" em `portao.md`.
Na entrega em recuperação (USR-468), `merge.json` preserva o digest do candidato
validado. A revisão grava as famílias efetivamente utilizadas em
`review_execution.json`. O dispatcher usa esses vínculos após o deploy para
construir o recibo; não aceita um recibo arbitrário emitido em log pelo filho.

## Wake do grokbox no preflight (USR-456)

`run_ticket.py` sempre consulta `/health` do grokbox no preflight. O email de wake só é enviado quando a
execução recebe autorização explícita (`--allow-grokbox-wake-email`); texto livre, variáveis de ambiente e
autorização de outros canais não concedem essa permissão. Sem autorização, a sonda e o launcher seguem
normalmente e o log registra `provider=grokbox_wake_email outcome=suppressed` com causa estruturada.

O throttle de 30 minutos usa `.factory/grokbox_wake/state.json` no checkout comum a todas as worktrees
ligadas ao mesmo repositório. `DARKFAC_STATE_ROOT` explícito continua apontando para a raiz configurada,
inclusive em testes e execuções isoladas. Um lock entre processos cobre leitura, decisão, reserva do
intervalo, envio e gravação. A reserva é persistida antes do envio para manter a garantia de no máximo
uma tentativa por janela mesmo quando o provedor aceita o email e a resposta expira. Raiz compartilhada
indisponível, estado ilegível, gravação impossível ou lock indisponível suprime o email
(`shared_state_root_unavailable`, `state_unreadable`, `state_write_failed` ou `lock_unavailable`);
sondagem e launcher continuam operantes.
 
## Retomada por rota (USR-473)

Em `route_wait`, o launcher grava a etapa e a worktree em
`.factory/pending_delivery/` antes de sair. O dispatcher existente retoma a entrega
automaticamente, mesmo depois de reiniciar. REVIEW continua na mesma worktree pelo
`--resume-delivery`, preservando gate válido para o candidato. A regra de contingência
OpenRouter e o modo de recuperação sem novos BUILDs estão em [frota.md](frota.md).

## Recuperação de Grill órfão (USR-550 T3)

Um job `grill` só representa uma espera legítima do owner quando o estado `GRILL_PENDING.json`
está persistido, contém ao menos uma pergunta e tem prazo. O job grava também as evidências
`grill_question_count:<n>` e `grill_deadline:<ISO-8601>`, usadas pelo DarkHub para exibir a
intervenção. Linhas antigas sem essas provas não aparecem como bloqueio humano.

O sweep mantém uma sessão válida em `waiting_human` até o prazo e não duplica notificação.
Sessão ausente, vazia ou inválida retoma o job uma vez para reconstrução; falha nessa
reconstrução encerra com `grill_session_unrecoverable`. Ao vencer o prazo, o sweep retoma o
mesmo job para aplicar respostas/defaults (ou concluir estruturadamente quando não há default).

## Admissão antes da worktree (USR-468)

`_stage_preflight` chama `evaluate_admission` (`core.line.admission.admit`) depois da estimativa de
tamanho e antes de `_stage_route`, do dry run, da worktree e do PLAN. A consulta é somente leitura:
`pick` com `reserve_quota=False`, sem agente e sem arquivo de candidato.

A decisão traz `outcome` (`allow` ou `wait`), `code`, `stage`, `resource`, `observed_at`,
`evidence_ref` e `not_before` (`null` quando o outcome é `allow`).

A admissão exige apenas uma rota de `development` (assinatura com cota conhecida, cota desconhecida em
contingência ou OpenRouter) e, enquanto a run ainda não tem plano (`SPEC.md`/`tickets.json` na run ou na
worktree preservada, argumento `plan_exists`), uma rota de `planning`. Revisão e portão não entram na
admissão: a cascata de revisão (`docs/manual/roteamento.md`) e o portão tratam a própria ausência quando
chegam a vez. Sem a rota exigida, o launcher
encerra com exit 75 (`EXIT_ROUTE_WAIT`) com `no_planning_route` ou `no_build_route`. O `not_before` é o
reset de cota mais próximo conhecido, no máximo 30 minutos à frente e nunca antes de 60 segundos. O stdout recebe um JSON com `ok` false, `cause` `route_wait`,
`error` igual ao `code`, `ticket_id`, `exit_code` 75 e os campos da decisão. O stderr recebe
`[AGUARDANDO]` e `harness_infra_error: route_wait`. O ticket volta a `planned` quando estava
`discovered`, `accepted`, `implementing` ou `validating`. Um ticket que já estava `planned` permanece
na fila. A worktree não é criada e o dry run não imprime `[DRY RUN]`.

Quando os provedores elegíveis são removidos por uma política empresarial, o JSON mantém
`cause: "route_wait"` para o dispatcher e coloca o diagnóstico sanitizado em `policy_cause`.
O caminho `policy_cause.source_file` identifica o arquivo local ou compartilhado que decidiu a rota.
Se houver divergência, `policy_cause.host_diagnostics` informa `data_policy_host_divergence` e
os caminhos compartilhado, local e efetivo.

`allow` não é gravado. `_stage_route`, o PLAN, cada fatia de development e o REVIEW chamam `pick` de
novo na leitura daquele momento.

## Retomar candidato apos falha de entrega (USR-484)

Depois de uma falha na entrega, o launcher pode reutilizar a worktree preservada
quando ela contem commits alem da base e os artefatos de PLAN, RESEARCH e BUILD sao
validos. O ledger do ticket pode ser a unica diferenca local. Nesse caso, a retomada
segue para a entrega sem repetir PLAN ou BUILD. Worktree suja em outro caminho,
ausencia de commit ou artefato invalido mantem o fluxo normal de planejamento e
implementacao.

Se o rebase de entrega encontrar conflito, tickets com ate dois commits podem ser
reaplicados por cherry-pick sobre `origin/main` atualizado. A recuperacao fica
limitada aos arquivos do diff do ticket; caminhos protegidos e ledgers ficam fora
da resolucao automatica. Sem rota ou se o cherry-pick falhar, a esteira preserva
o candidato e registra hold tecnico. Veja [merge autonomo](merge_autonomo.md#recuperacao-de-conflitos-de-rebase-pequenos-usr-548).

## Retomada na etapa certa (USR-447)

Um ticket relancado nao refaz o que ja esta pronto. Se o diretorio de artefatos do run guarda um
`SPEC.md` e um `tickets.json` validos e o `DEMAND.md` e igual a demanda atual, o PLAN reaproveita o
plano: `reset_keeping_plan` apaga so os artefatos de etapas posteriores e nenhum modelo de
planejamento e chamado; a admissao recebe `plan_exists=True` e nao exige rota de planejamento. O BUILD
grava `progress.json` a cada fatia concluida; na retomada as fatias registradas sao puladas (so conta
se a worktree tem diff de implementacao) e, com todas concluidas, o launcher segue ao portao sem
chamar o agente. Plano invalido ou de outra demanda replaneja como antes, e ticket novo nao muda.

## Checkpoint duravel de BUILD (USR-475 T1)

`progress.json` e gravado antes da primeira fatia e substituido atomicamente quando cada fatia termina. O checkpoint liga o prefixo ordenado de `tickets_done` ao digest de `SPEC.md` + `tickets.json`, ao candidato (HEAD, diff rastreado e conteudo de arquivos untracked nao ignorados) e ao caminho da worktree. A proxima fatia so comeca depois da gravacao.

Na retomada, PLAN, RESEARCH, candidato e worktree precisam continuar iguais. A lista concluida precisa ser um prefixo exato do plano; a esteira pula esse prefixo e executa so as fatias restantes na mesma worktree. Alteracao local depois do ultimo checkpoint, plano trocado, arquivo de progresso ilegivel ou identificadores fora de ordem falham com `build_evidence_mismatch` e preservam os artefatos para diagnostico.

Excecao: se o checkpoint foi gravado por este host para esta mesma worktree, e ela esta limpa e sem commit proprio, nao ha trabalho a proteger. `_archive_empty_build` guarda o arquivo como `progress.json.orphaned`, mantem o plano e recomeca o BUILD, salvo se a branch base ja citar `[ID]` (ticket entregue nao e refeito). Isso vale tambem quando todas as fatias constam como concluidas e a worktree esta vazia.

Entrega externa retomada depois do merge (por exemplo, o smoke caiu por rede) nao tem mais commit para enviar. A esteira procura em `origin/<base>` o commit cujo titulo cita `[ID]`, roda o smoke nele e fecha o ticket. Sem esse commit, a entrega falha em vez de declarar sucesso.

Checkpoint legado so migra automaticamente se comprovar que todas as fatias do plano atual ja estao concluidas, na mesma ordem. Plano legado valido sem progresso pode ser adotado se a worktree nao tiver alteracao de implementacao. Estado parcial sem prova nao e resetado.

Se `SPEC.md`, `tickets.json` ou `progress.json` estiverem ausentes e a worktree tiver diff fora do ledger ou commits alem da base, a retomada falha fechada antes de `reset` ou novo PLAN. Sem prova de candidato e plano, os arquivos e commits preservados nao viram uma tentativa nova.

## Worktree preservada antes do checkout sujo, e recibo de admissao (USR-520)

`_prepare_workspace` tenta reaproveitar uma worktree preservada elegivel do mesmo ticket
(mesma busca de `_resume_preserved_workspace` usada na retomada pos-timeout) antes de checar
se o checkout compartilhado (`C:\dev\DarkFac`) esta sujo. Uma worktree elegivel ja e um
diretorio isolado; o checkout principal com mudancas do usuario so e inspecionado, e so pode
bloquear o lancamento com `SharedCheckoutDirty`, quando nao ha nada elegivel para retomar.

Logo depois de `_stage_workspace` escolher essa worktree (nova ou reaproveitada), o launcher
publica um recibo de admissao em `.factory/tmp/launch_receipts/<launch_id>.json` (arquivo
temporario com `fsync`, promovido por hard link atomico). Esse recibo e o unico sinal que a
via expressa do owner aceita como prova de que o lancamento foi admitido, nao so disparado;
o contrato completo (disparo vs. admissao vs. recusa) esta em
[`docs/manual/frota.md`](frota.md).
## Sequencia canonica de estagios (USR-375 S2)

`core/line/stages.py` define a ordem: INTAKE, GRILL, PLAN, RESEARCH, BUILD, VALIDATE, REVIEW, MERGE, DEPLOY_SMOKE, DOCS, LEARNING.

Cada estagio deixa um artefato em `.darkfac/runs/<run_id>/`, validado por `require_artifact(stage, ws)`:

| Estagio | Artefato | Modelo |
|---|---|---|
| INTAKE | `DEMAND.md` | texto nao vazio |
| GRILL | `GRILL.md` | texto nao vazio |
| PLAN | `SPEC.md` + `tickets.json` | `PlanningPlan` |
| BUILD | `progress.json` | `BuildReport` |
| VALIDATE | `validation.json` | `ValidationReport` (`passed` true) |
| REVIEW | `review_verdict.json` | `ReviewVerdict` (`approve`, sem bloqueios) |
| MERGE | `merge.json` | `MergeReceipt` |
| DEPLOY_SMOKE | `deploy_report.json` | `DeployReport` (`smoke_ok` true) |
| RESEARCH | `research.json` | `ResearchArtifact` (`research_skipped` com motivo, `research_done` ou `research_reused` com fontes) |
| DOCS, LEARNING | opcionais | retornam `None`: nunca bloqueiam uma entrega ja mesclada |

Artefato ausente, vazio ou invalido levanta `StageArtifactMissing` (com `stage` e `reason`). O contrato esta ligado ao `run_ticket`, ao `fleet_dispatcher` e a linha (slice S4, abaixo).

## run_ticket executa a sequencia canonica (USR-375 S4)

Nao existe mais caminho direto agente -> portao -> merge. O `run_ticket` (e o `fleet_dispatcher`, que so
lanca `run_ticket.py <ID> --fleet`) executa os estagios em ordem e chama `require_artifact` antes de avancar:

1. **INTAKE** grava `DEMAND.md`; **GRILL** grava `GRILL.md` com as decisoes do intake (G1 semantico, S6), separadas por tipo, com origem e evidencia (ver `grill.md`).
   Correcao pequena (`estimate_ticket_size == small`) pula SOMENTE o GRILL.
2. **PLAN** chama `stage_planning.run_planning` (modelo de nivel alto) e grava `SPEC.md` + `tickets.json`;
   correcao pequena grava um plano minimo (um sub-ticket igual a demanda), sem agente.
3. **RESEARCH** (USR-376, entre PLAN e BUILD) chama `research.policy.run_research_stage` com o ledger
   `.factory/research/` do checkout principal e grava `research.json`. Sem busca web deterministica neste
   processo o estagio registra `research_skipped` com o motivo "busca web indisponivel neste host"; nunca
   inventa fontes. A politica (R1..R7) dispensa correcoes, docs e mudancas pequenas. Sem `research.json`
   valido o ticket nao chega ao BUILD nem a entrega (`_require_plan_and_build` exige PLAN, RESEARCH e BUILD).
4. **BUILD** roda o agente de desenvolvimento uma vez por sub-ticket do plano, em sequencia, na mesma
   worktree, e grava `progress.json` (`harness` = familia do implementador) antes da proxima fatia.
   Antes de cada fatia, o launcher relê a cota e chama `pick` de novo (`development`, modo `write`),
   sem override e sem a tupla do preflight (USR-428). Um plano de uma fatia, inclusive o plano mínimo
   de correção pequena, faz esse pick uma vez. Um plano de várias fatias repete esse pick antes do
   agente de cada uma; a leitura pode trocar o harness write (Codex acima de 15% numa fatia, Claude
   na seguinte quando o Codex está no piso de 15%). Com `--fleet`, o pick da fatia usa `execution_context`
   headless: Antigravity não inicia o agente mesmo como harness de operação, com Google acima de 15%
   e os demais no piso.
   `--harness` só segue naquela fatia se a leitura nova tiver headroom conhecido acima de 15%; 15.0, abaixo
   ou desconhecido descarta o pin e usa o pick fresco. O modelo passado ao agente é o declarado para esse
   harness na etapa development, não o modelo de outro harness que o pick fresco tenha elegido.
   `--force` e a autorização no prompt não iniciam um harness que esse pick recusa. Se o pick de uma fatia
   devolve `None`, essa fatia não chama o agente, a entrega não começa, o processo sai com 75
   (`EXIT_ROUTE_WAIT`) e o JSON traz `cause` `route_wait`, `stage` `BUILD` e o caminho da worktree. O
   diretório permanece, com o arquivo que o PLAN gravou nele e com o que as fatias anteriores já gravaram.
   `_discard_untouched_workspace` e `_report_workspace_fate` não rodam nesse caminho e portanto não removem
   a worktree. O ticket volta a `planned` se estava `implementing` ou `validating`; um ticket que já estava
   `planned` permanece na fila.
5. Na entrega (`--resume-delivery`, processo novo): exige PLAN, RESEARCH e BUILD. O id e resolvido nesta
   ordem: arquivo do ledger da worktree; fila duravel do control store (mesmo id, uma linha materializada
   no ledger da worktree, sem `next_ticket_id` e sem o agente de correcao); arquivo do checkout
   compartilhado (segue para a entrega sem gravar a worktree e sem criar linha na fila); `origin/main`
   (o rebase posterior traz a linha). Id ausente nos quatro devolve exit 1, `ok=false`,
   `cause=ticket_absent` e `error` no formato `Ticket <ID> not found in demands store`. O stderr cita o
   ledger da worktree, a control store, o checkout compartilhado e `origin/main`. O ledger e o
   `control.db` permanecem como estavam. Nao copie o ledger compartilhado para a worktree so para a
   entrega passar.
   **VALIDATE** grava `validation.json` (`ValidationReport`, campo `candidate_digest`) depois do portao.
   No resume do projeto `darkfac`, um `validation.json` ja `passed` cujo `candidate_digest` coincide com
   o candidato atual permanece e o portao nao roda, tambem quando so a politica de revisao mudou.
   Digest vazio permanece somente quando a ultima rodada de `review_state` e `approve`,
   `approval_binding_valid` aceita esse candidato e essa politica, e `forced` e false. Digest diferente,
   `passed=false`, veredito diferente de `approve` ou digest vazio sem esse binding apagam
   `validation.json` e o portao roda. O veredito so entra nessa decisao quando o digest gravado esta
   vazio: um digest coincidente permanece mesmo se a ultima rodada nao for `approve`. **REVIEW** roda `stage_review.ReviewStage`
   com familia diferente do implementador e grava `review_verdict.json` so na aprovacao. Falha de
   infraestrutura ou JSON invalido exclui essa rota para o mesmo candidato e a mesma politica. Sem outra
   rota compativel, a espera e `no_route_available` (codigo 75), sem `review_verdict.json`, sem
   `review_execution.json` e sem alterar o portao nem o digest. A DarkFac so faz merge com aprovacao
   ligada a esse digest. Aprovacao
   vigente (ultima rodada `approve`, binding valido, sem `forced`) nao chama o agente revisor:
   `review_verdict.json` approve e mantido ou reescrito como `approve`. Mudanca de candidato (digest
   diferente) segue o fluxo normal de gate e revisao. Mudanca so de politica, com digest coincidente,
   nao reexecuta o portao e a revisao segue o fluxo normal. O prompt leva o `git diff` inteiro, grava
   os mesmos bytes em `candidate.diff` na arvore do revisor e lista cada arquivo alterado.
   `changes_required` reinvoca o agente, comita e repete o portao, ate `run_caps.review_rounds`
   correcoes; o candidato da ultima correcao sempre passa por revisao. Se ela ainda exigir mudancas,
   a recusa e estruturada (`review_changes_required`), sem `fix_agent` e sem portao; worktree,
   candidato e artefatos de revisao ficam para a retomada. Retentativa de infraestrutura nao consome rodada.
   **MERGE** grava `merge.json` (PR e SHA); **DEPLOY_SMOKE** grava `deploy_report.json`. Na DarkFac o deploy
   pos-merge continua unico, pelo `fleet_dispatcher`/`scripts/dokploy_redeploy.py`, entao o relatorio sai com
   `deployed=false` e `smoke_ok=null`: `require_artifact` aceita isso SO como "deploy pendente" e o ticket e
   reportado como `merged_awaiting_deploy` (`[MERGE] ... aguardando deploy`), nunca como entregue. Um
   `smoke_ok=null` com `deployed=true` e invalido. Sem plano ou veredito nao ha merge; na DarkFac, veredito
   approve de outro `candidate_digest` tambem nao chega ao merge. Sem relatorio de deploy a execucao falha.
   O fechamento pos-merge remove apenas a worktree da propria entrega (responsabilidade do ciclo Git) e nao
   executa varredura global de worktrees. O launcher grava o resumo final com URL do PR, SHA de merge,
   estado do deploy e caminho de `deploy_report.json`; `merge.json` e o relatorio ficam no state root, fora
   do checkout removivel. Deploy ainda pendente encerra como `merged_awaiting_deploy`, sem declarar entrega
   completa.
   **DOCS** (`_stage_docs_sync`, so projetos internos) roda `core/harness/docs_sync.py` sobre o diff
   `origin/main...HEAD` depois do portao e antes do REVIEW: se uma pagina do manual ficou desatualizada, o
   agente de desenvolvimento e reinvocado uma vez com a mensagem (mesmo padrao da autocorrecao do portao);
   persistindo a violacao, a entrega e recusada (`stage_docs_refused`). Falha de infraestrutura do
   controle de versao apenas registra aviso. Alem do docs-sync, o mesmo passo roda o ratchet de
   complexidade e o `lint-imports` e devolve ao agente uma vez com a saida combinada (USR-398); cada checagem so roda se a ferramenta existir no repositorio do ticket (`scripts/complexity_ratchet.py`, `.importlinter`). **LEARNING**: o learning pack
   (`learning_pack.delivery.build_for_delivery`) e calculado antes do merge e, depois do merge
   bem-sucedido, gravado em `learning_pack.json` e no `LearningPackStore` (`.factory/learning_packs/`,
   `packs_index.json`), de onde o Hub (`/api/learning-packs/<id>/html`) e o resumo diario o leem; falha na
   geracao ou na gravacao so e registrada e nao derruba a entrega. Projeto externo tambem gera o pack (base `origin/<default_branch>`), gravado so no estado da DarkFac, nunca no repositorio do produto. DEPLOY_SMOKE de projeto externo grava `smoke_ok=true` so quando um smoke (comando local ou probe HTTP) realmente executou e passou (`ReleaseStageHandler.smoke_ran` ou o smoke HTTP do projeto); deploy `none` sem smoke nao conta. Projeto sem `deploy` com `commands.smoke` roda esse smoke depois do merge num checkout destacado do sha mesclado, com o setup do ambiente do projeto (`_smoke_merged_external`); smoke vermelho falha a entrega e nao fecha o ticket. Sem smoke grava `smoke_ok=null` com `smoke_applicable=false`: estado final, nao pendente (sem `merged_awaiting_deploy`, sem `[DELIVERY_MERGED]`, sem redeploy da DarkFac) e que a prova da V0 nao conta.
   **PR rascunho na entrega autonoma:** na fase MERGE da entrega Git, o gate de CI precisa aprovar
   o candidato antes de qualquer promocao. Depois do gate verde, `core/git/autonomy.py` consulta
   `isDraft` no PR. Se estiver em rascunho, executa `gh pr ready <numero>` e registra a promocao no
   relatorio antes de chamar `gh pr merge`. Um PR ja pronto segue direto ao merge, sem chamada a
   `gh pr ready`; gate pendente ou vermelho mantem o PR em rascunho e aberto. Falha ao consultar ou
   promover o PR encerra a entrega como erro estruturado, sem tentar o merge.

6. **Sem rota elegivel** (nenhum modelo de nivel alto para PLAN, nenhum revisor de outra familia para REVIEW):
   o resultado do `RouteWaiter` (`no_route_available not_before=...`) vira espera, nao falha. O `run_ticket`
   sai com o codigo 75 (`EXIT_ROUTE_WAIT`, de `fleet_dispatcher.INFRA_EXIT_CODES`), com o marcador
   `harness_infra_error: route_wait`; o despachante reenfileira com cooldown e o ticket continua `planned`
   (no REVIEW a worktree e preservada para o `--resume-delivery`).

Os artefatos do ticket ficam fora da worktree (que o merge remove), em
`<state_root>/artifacts/ticket_runs/<ID>/.darkfac/runs/<ID>/` (`core/line/ticket_engine.py`). Uma execucao
nova do launcher normalmente apaga os artefatos anteriores. A entrega apaga `merge.json` e o relatorio de
deploy do attempt anterior mesmo quando `validation.json` e reaproveitado. `validation.json` `passed` com
o mesmo `candidate_digest` fica, inclusive se so a politica de revisao mudou. Digest vazio fica so quando
a ultima rodada de `review_state` e `approve`, `approval_binding_valid` aceita o candidato e a politica, e
`forced` e false. Digest diferente, `passed=false`, veredito diferente de `approve` ou digest vazio sem
esse binding apagam a validacao e o portao roda de novo. Veredito diferente de `approve` apaga so o
digest vazio; digest coincidente fica. Aprovacao vigente nao chama o revisor
(`review_verdict.json` approve e mantido ou reescrito). Mudanca de `candidate_digest` roda o portao e a
revisao de novo.
Excecao de retomada (USR-426): se a worktree preservada estiver limpa, PLAN, RESEARCH, BUILD e VALIDATE
forem validos, VALIDATE estiver verde e `review_state.json` registrar resposta JSON invalida para o mesmo
digest de candidato e politica de REVIEW, o launcher preserva esses artefatos e retoma sem reinvocar BUILD.
A entrega reexecuta a validacao quando o `candidate_digest` nao cobre o candidato atual, quando
`passed` e falso, ou quando o digest esta vazio e a revisao nao aprova esse candidato. Com digest
coincidente, o portao nao roda de novo. Quando o portao roda, o runner so reutiliza o veredito cacheado
se o hash da arvore, a configuracao e as etapas selecionadas ainda correspondem. Worktree suja,
digest/politica diferentes ou artefato ausente/invalido seguem pelo fluxo normal de planejamento e desenvolvimento.
Um `--resume-delivery` digitado pelo operador numa worktree anterior ao S4 (sem nenhum artefato) registra
plano/build minimos e segue por VALIDATE, REVIEW e MERGE.

O `ReviewStage` grava `review_verdict.json` ao aprovar; a entrega da frota recusa o merge
(`stage_artifact_missing:<ESTAGIO>`) sem `SPEC.md`/`tickets.json` e sem esse veredito.

### Transporte do veredito independente

O estágio REVIEW envia ao Claude Code o schema JSON de `ReviewVerdict` com `--json-schema` e consome
o campo `structured_output` do envelope JSON da CLI. Chamadas sem schema mantêm o tratamento legado
do campo `result`. O parser da revisão exige exatamente um objeto JSON compatível (sem prosa, cercas,
chaves duplicadas ou campos extras); uma resposta inválida retorna `review_invalid_json` e registra
`review_invalid_response.json` com harness, motivo, tamanho em bytes, SHA-256 e trecho sanitizado limitado.
O motivo distingue erro de sintaxe JSON, chave duplicada e falha de schema.
Esse diagnóstico não é um veredito e não cria `review_verdict.json`. A aprovação exige `verdict=approve`
sem itens bloqueantes e continua vinculada ao digest do candidato e à política de revisão.

Uma falha de formato registra o harness como inelegível para a combinação atual de `candidate_digest` e
`policy_digest`. O retry pede outra rota ao roteador, mantendo o modo `read`, o limite de cota e a família
independente já aplicados por `pick()`. Crash, timeout, saída vazia, cota, autenticação e as demais
falhas de infraestrutura do agente entram na mesma espera: o par harness/modelo fica inelegível para
esse candidato e essa política, e o timeout também tira o harness da lista. Cancelamento, caminho
protegido e self-modification não excluem a rota. Se não houver outra rota compatível, REVIEW devolve
`no_route_available` (`RouteWaiter`), não `review_agent_exhausted`. Essa espera não cria
`review_verdict.json` nem `review_execution.json` e não reescreve `validation.json` nem o digest do
candidato. O launcher agenda `pending_delivery` e sai com o código 75. Uma alteração no candidato ou na
política descarta a exclusão anterior e exige uma nova revisão independente. Sem aprovação ligada ao
mesmo `candidate_digest`, a retomada da DarkFac não chega ao merge.

Uma resposta intermediária do Grok (`structured_output_incomplete`) não é veredito. O padrão é
incompleto: só é final a resposta cujo `text` traz um objeto JSON semanticamente igual a
`structuredOutput`; texto de progresso, `text` ausente ou veredito divergente ficam incompletos. REVIEW grava o diagnóstico em
`review_invalid_response.json`, exclui o par harness/modelo em `incomplete_response_routes` para o
mesmo `candidate_digest` e `policy_digest` e retorna `review_incomplete_response` com a próxima rota
(ou `no_route_available`). Não consome rodada, não cria `review-N.md` nem `review_verdict.json` e não
volta ao BUILD. Veredito final `changes_required` com achados segue bloqueante.

### Reabertura da espera de revisão (USR-512 T3)

Uma espera de REVIEW em `blocked` com causa retomável volta a ser consultada quando o `next_check` vence.
Causas retomáveis trazem `no_route_available`, `review_agent_exhausted` ou `route_wait`. Se nesse ciclo
existe rota compatível, o status passa a `running` e o processo é

```powershell
python C:\dev\DarkFac\run_ticket.py --resume-delivery <TICKET> --worktree <mesma worktree>
```

Esse comando não inicia PLAN nem BUILD. Sem rota, a espera continua `blocked`, com a mesma causa, até o
próximo ciclo.

`deploy_evidence_missing`, `deploy_evidence_mismatch` e `implementing_family_unknown` não reabrem, mesmo
com rota disponível. Outros `launcher_exit:*` e esperas que não são REVIEW também ficam bloqueadas.

O `launcher_exit:1` preservado por USR-467 é a exceção estreita. Ele só reabre depois de três
confirmações no artefato do ticket: existe `progress.json` do BUILD, `validation.json` está `passed` com
`candidate_digest` igual ao digest atual da worktree, e a revisão desse digest ainda não existe
(`review_verdict.json`, `review_execution.json` ou rodada `approve` ligada ao digest). Faltando qualquer
uma, o bloqueio e a causa permanecem. A publicação só ocorre depois que a retomada grava a rota elegível
e a revisão ligada a esse mesmo digest. Até lá, o digest, o BUILD e o `validation.json` vigente ficam
iguais.

### Payload verificável da revisão (USR-474 T1)

`core.line.review_payload.build_review_payload` lê, sem rede e sem agente, o `SPEC.md`, os critérios de `tickets.json` (`acceptance`, `acceptance_criteria` ou `criteria`) e os bytes dos arquivos alterados dentro da worktree. Os arquivos entram em ordem de caminho, independente da ordem recebida. Cada item do manifesto traz o caminho relativo, o sha256 da fonte, os bytes incluídos depois de `redact_secrets` e se houve corte. A redação ocorre antes do corte. O limite por item e o total contam bytes UTF-8 e param num caractere inteiro. SPEC ou tickets ausentes, vazios, inválidos ou ilegíveis deixam `complete` falso e registram o motivo. Se o corte deixar a SPEC só com espaço em branco, o motivo é `spec_not_included`. Contexto vazio não sai pronto. Caminho absoluto, travessia para fora da árvore e duplicata não são lidos fora da raiz.

### Revisão paga sem filesystem (USR-474 T2)

O revisor com filesystem continua recebendo o diff integral no prompt e os mesmos bytes em `candidate.diff` na worktree. O OpenRouter não lê disco: `provider.generate` recebe no prompt os critérios, o trecho sanitizado e os sha256 do manifesto. A SPEC sanitizada entra uma vez; `review_context` deixa de repetir o `SPEC.md` cru nesse transporte. SPEC ou tickets ausentes, vazios ou ilegíveis devolvem `review_context_unavailable`, sem chamar o modelo e sem gravar `review_verdict.json` com approve. A revisão continua recusando a mesma família do implementador e não escreve nem apaga `validation.json`. O `ticket_id` do `generate` é o `run_id` quando ele é um ticket `USR-N`; senão vem de `DARKFAC_TICKET_ID`. Sem um desses dois, o evento de uso fica nulo. O texto do prompt e o corpo da resposta não são lidos para descobrir o ticket. A resposta normalizada guarda `finish_reason`, a contagem `completion_tokens` e `truncated`. `truncated` fica verdadeiro quando `finish_reason` é `length` ou quando `completion_tokens` chega a 4096. Esse caso devolve `review_output_truncated` e nunca aprova. Não trate uma resposta cortada como um veredito aproveitável; uma nova tentativa precisa receber saída completa.


### Negação ao alterar o motor (USR-494 T2)

Self-Modification, ou `permission denied` em `core/line`, `core/harness`, `run_ticket.py` ou `scripts/line_validate.py`, grava a causa `self_modification` e a tag `line-block` no control store. A mesma gravação não duplica tag nem causa. O launcher imprime `[ERRO NA ENTREGA] causa: self_modification` e o run não relança essa edição. `protected_path` e `permission denied` de banco ou ACL seguem nas causas deles. O classificador lê a causa na linha oficial, não na cauda do log. A parada abre uma ação do owner com um único comando, `python -m core.line.express_lane run --ticket <ID>` (`core/line/express_lane.py`). Registrar de novo devolve a ação aberta. O comando lista todas as falhas do host, inclusive o piso de cota, e não lança o ticket enquanto faltar alguma. Com o host válido, lança `run_ticket.py <ID> --fleet --host-id <host>`. Ticket já em voo ou terminal termina sem outro processo.

## Publicacao documental do PR 821 (USR-453)

`core.line.documentary_publication.resume_documentary_publication` retoma o PR 821 ja autorizado. A consulta de revisao e `pick("review", ["harness:claude"], implementing_harness="codex", mode="read")`, com OpenRouter e os outros harnesses excluidos. Sem rota Claude acima do piso, o resultado e `retry` com `no_route_available`, nao `waiting_human`. O diff so segue para um `AgentRequest` em modo `read` com o schema `ReviewVerdict` quando o sha256 confere com o diff autorizado. O portao completo reutiliza PASS em cache da mesma arvore, com checagem e descoberta positivas; host ocupado nao repete a suite; sem capacidade local o plano pede `--remote-required` e nao usa `--quick`. Merge squash, sem bypass, so depois de veredito `approve` e CI verde. PR ja integrado devolve o SHA e nao repete efeito. USR-449, USR-450 e USR-451 nao mudam de estado. A composicao `CQ-20261101` e os requisitos Q01-Q20 entram no roadmap pela matriz `.factory/research/20261101_continuous_quality_loops/COBERTURA_PLANO.json` (`core.roadmap.quality_plan`). Cobertura de planejamento permanece `planned`.

## Planejamento

Rotas de planejamento: Claude (role `planning.claude`) ou Codex (role `planning.codex`), ambos com modelo tier `high` no registro.
O Codex roda com esforco `high` (pin do estagio) e o slug do CLI vem de `cli_ids` do modelo no registro.

O estagio `planning` so roteia para modelos de nivel alto (`tier` `high` ou `frontier` em
`.factory/config/model_registry.json`, lido por `core.models.registry`). Um harness sem modelo
explicito (padrao do CLI) nao tem nivel declarado e nao e elegivel. O fallback do OpenRouter
(modelo barato) tambem e desligado para este estagio (`routing.HIGH_TIER_ONLY_STAGES`).

Sem modelo alto disponivel (cota, cooldown ou capacidade do host), `pick()` devolve `None` e o estagio
espera pela semantica de `core/line/route_wait.py` (`retry` com `not_before`, e `waiting_human` somente
apos o orcamento de relogio). Nunca ha queda para modelo barato e nenhum agente e invocado.

## Contrato Python antes de PLAN (USR-489)

`_stage_plan` chama `enforce_manual_host_contract` (`core/orchestrator/manual_host_preflight.py`) antes de INTAKE, GRILL e PLAN. Python anterior a 3.12, modulo ausente ou `requirements.txt` ilegivel encerra com exit 2 e nao chama PLAN. As dependencias sao as linhas desse arquivo, o mesmo que o portao instala; `import-linter` e conferido como o modulo `importlinter`. A mensagem traz `host_preflight_failed` e o comando de correcao (`py -3.12 -m pip install -r requirements.txt` no Windows, ou `pip install` da distribuicao ausente no interpretador selecionado).

## Estrutura do run_ticket (USR-375 S3)

`run_ticket.py` e o launcher headless; `_run` agora so orquestra estagios, cada um com no maximo 150 linhas:
`_stage_line_lock`, `_stage_check_harness`, `_stage_intake`, `_stage_preflight` (sonda do grokbox, tamanho,
admissão de rotas e do gate, `_stage_route`, dry run), `_stage_workspace`, `_stage_build` (agente + retry), `_stage_deliver` (subprocesso
`--resume-delivery`). O portao de autocorrecao e dividido em `_gate_focal_step`, `_gate_official_step`
(`_gate_run_official`, `_gate_classify_failure`, `_gate_reinvoke_for_gate`) e `_gate_exhausted_result`, e a
entrega em `_deliver_sync`, `_deliver_external_project` e `_deliver_worktree`.

Antes da rota e da criacao de worktree, `_run` adquire a guarda canonica do ticket e consulta os PRs abertos
do repositorio. Se encontrar um PR que mencione o ticket exato no branch, titulo ou corpo, a execucao termina
com recusa estruturada `active_pull_request` e referencia ao PR existente. Se a consulta ao GitHub falhar,
tambem recusa com `pull_request_lookup_unavailable`; nao inicia uma segunda implementacao sem confirmar o estado.
O intake da linha aplica a mesma verificacao e consulta a propriedade manual persistida antes de aceitar uma nova
tentativa. Assim, o PR continua protegendo o ticket mesmo depois que o processo que abriu o PR encerra.

`core/line/ticket_stages.py` guarda os helpers sem dependencia de globais substituidas pelos testes
(construtores de prompt, comando/ambiente da entrega, payloads e relatorios de falha, `GateState`).
O fluxo que chama `pick`, `inspect_quotas`, `_run_bounded` etc. fica em `run_ticket.py` para que os
`monkeypatch` existentes continuem valendo. Refatoracao pura: CLI, codigos de saida e mensagens inalterados.

## Aceite comercial na fila (USR-584)

`_deliver_external_project`, com `requires_commercial_acceptance`, abre o PR e não faz merge.
Antes de devolver esse sucesso, grava o ticket no `queue_store` como `waiting_human` e guarda a URL
do PR em `delivery_evidence` (uma linha; evidência anterior permanece). A frota só despacha `planned`,
então o ticket não volta para a fila. Repetir a entrega com a mesma URL confirma a linha e não duplica
a evidência. O resultado bem-sucedido continua `awaiting_commercial_acceptance`.

Sem o flag, com falha de entrega, com ação diferente de `awaiting_commercial_acceptance` ou com
`--no-push`, a fila não muda. Falha de leitura, de escrita ou de releitura devolve
`commercial_acceptance_persist_failed`; PR sem URL devolve `commercial_acceptance_missing_pr_url`.
Nesses casos a entrega não informa sucesso. Linha terminal (`completed`/`cancelled`) ou de outro
`project_id` também não é reescrita.

## Rodadas de revisão esgotadas (USR-584)

Quando `review_state` já tem mais rodadas do que `run_caps.review_rounds` e a última não é aprovação,
o mesmo digest de candidato falha de novo com `review_exhausted_changes_required` sem chamar o revisor.
Um digest diferente invalida a última rodada `changes_required` e roda exatamente uma revisão nova,
conservando o histórico das rodadas. Rodada sem digest gravado não conta como candidato novo.

## Conflito de rebase na entrega (USR-412, USR-475)

Em `_deliver_sync` o rebase em origin/main deixa o conflito em andamento (`keep_conflict=True`). `resolve_rebase_conflict` classifica e recupera na worktree preservada:

- Ledger (`.factory/demands/demands.json`, `.factory/owner_actions/owner_actions.json`) fica com a copia de origin/main (`--ours` durante o rebase).
- Arquivo tecnico com base comum, fora da lista protegida, e reparado sem modelo quando cada hunk e uma insercao compativel dos dois lados, um lado igual a base, ou um lado contem o outro em linhas completas. As duas alteracoes compativeis permanecem e o rebase segue. Caminho protegido nao e reescrito nem enviado ao agente.
- A tentativa deterministica e reservada antes de comecar. Um conflito ainda aberto chama o agente no estagio `rebase-conflito` no maximo uma vez por fingerprint, somente com rota elegivel de `development`, e a inferencia e reservada antes da chamada. Sem rota, registra `route_wait` e nao gasta inferencia. Um reinicio reconhece um rebase ainda em andamento; se a reserva ficou sem resultado, registra interrupcao tecnica e nao repete o reparo ou a inferencia.
- O fingerprint liga projeto/ticket e prompt, caminho da worktree, branch, HEAD, candidato (`orig-head`), upstream, arquivos e estagios Git em conflito e evidencias informadas. A mesma entrada nao repete recuperacao. Mudanca verificavel nesses dados cria outra tentativa controlada. O resultado (`resolved`, `route_wait`, `interrupted` ou `technical_hold`) fica em `rebase_recovery` em `admission.sqlite3`.
- Se o conflito continua depois do limite, o rebase e abortado, o candidato e a worktree ficam, e o hold guarda a causa `rebase_conflict` e o comando `--resume-delivery`. A classe em `core.line.failure_taxonomy` e `candidate`, nao `owner`. O ticket permanece em `validating`, com evidencia `technical_hold`; a falha e acionavel e nao pede uma decisao do owner. Merge comprovado apaga essas linhas junto com o orcamento do ticket.

Desde o USR-475, `docs/FASE_ATUAL.md` tambem fica com a versao de origin/main, e no ledger `demands.json` a linha do proprio
ticket e reaplicada por `DemandsStore.save_ticket` depois de tomar a versao de origin/main. `rebase_conflict` e causa de candidato
na taxonomia (nao mais `unknown`). Quando `gh pr merge` recusa por politica da branch, a entrega roda `gh pr update-branch` se a
branch estiver atras do main, espera as verificacoes e tenta o merge uma vez; persistindo, devolve `merge_blocked`, causa de infra
(exit 75, espera com backoff e nao gasta tentativa).

## Harness de Operacao Interativo e Restricao Headless (USR-433)

`run_ticket.py` detecta o harness de operacao ativo (`DARKFAC_OPERATING_HARNESS` ou contexto do terminal). Se for passado `--fleet` com `--harness antigravity`, a execucao e recusada na inicializacao (`_stage_check_harness`) antes de qualquer efeito colateral (`[ERRO] Antigravity nao e elegivel para desenvolvimento headless/frota.`). O briefing agnostico de sessao `python -m core.ops.briefing` e o handoff versionado `docs/operacao/HANDOFF.md` sincronizam o estado entre sessoes.

## Rotacao de workers remotos com hosts desabilitados (USR-430)

Durante a validacao pelo portao oficial, `run_ticket.py` rotaciona os workers remotos quando uma tentativa falha (`_rotate_gate_workers`). Essa rotacao filtra estritamente hosts listados em `DARKFAC_FLEET_DISABLED_HOSTS` (ex.: `desktop` ocupado com indexacao), garantindo que nos desabilitados nao sejam reinseridos no pool ativo de validacao.

## Raiz do candidato no portao de entrega (USR-516)

O portao oficial de uma entrega parte da worktree do ticket e tambem fixa
`DARKFAC_PROJECT_ROOT` para essa mesma worktree em cada tentativa, inclusive
nos retries de worker remoto. Isso e necessario porque o runner resolve sua
raiz por essa variavel antes de consultar o Git; herdar o valor do executor da
frota pode fazer um checkout compartilhado sujo parecer o candidato e gerar
`gate_dirty_worktree` com `TEST_COUNT=0`. A raiz de estado da frota e mantida
pelas demais variaveis de ambiente. Um candidato realmente sujo continua sendo
recusado pelo runner, que informa os caminhos da worktree do ticket.


## Recuperacao de CI sem repetir BUILD (USR-473)

CI vermelho permite uma correção técnica na mesma worktree. O limite fica em
`DARKFAC_STATE_ROOT/runs/ci_recovery/<TICKET>.json`, fora do contexto que o PLAN pode apagar.
Uma alteração retorna código 75 e retoma gate e revisão independente do novo candidato antes
de publicar. Esgotar o conserto conta uma falha `ci_red` por tentativa no mesmo orçamento
durável usado pela revisão. Reabrir `planned` conserva esse contador. Não há novo ticket nem
comentário automático no PR; o terceiro fracasso de candidato coloca o ticket em hold terminal.

`run_caps.review_required` (padrão do código `true`) liga ou desliga a revisão independente. Por
decisão do owner em 29/11/2026, `.factory/config/line_routing.json` traz `false` até a linha ficar
estável: o estágio REVIEW grava `review_verdict.json` aprovado, publica a fase `review` como
`skipped` e segue para o PR sem chamar revisor. Portão, CI, merge e smoke continuam obrigatórios.
Para religar, volte o campo para `true`; o recibo de recuperação (`core/line/recovery_receipt.py`)
continua exigindo revisão aprovada e não serve para entregas feitas com a revisão desligada.

O launcher lê `run_caps.review_rounds` da configuração (atualmente 2), sem limite paralelo de
quatro rodadas. Esgotar a revisão conta `review_changes_required` uma vez por `run_id`.
Se o candidato muda depois do esgotamento (autocorreção do portão numa entrega retomada,
rebase ou correção do coordenador), a última rodada `changes_required` é invalidada e roda
exatamente uma revisão nova do candidato atual; outro `changes_required` esgota de novo.
Com o mesmo candidato, o replay segue `review_exhausted_changes_required` sem chamar o revisor.
Falhas de infraestrutura da revisão continuam classificadas como infraestrutura.

Toda tentativa real, inclusive uma recusa antes de PLAN ou falha do agente, deixa
`runs/outcomes/<TICKET>.json` na raiz de estado compartilhada: ticket, `run_id`, `exit_code`,
`cause`, `cause_class`, `stage`, `detail` sanitizado em uma linha e `ts` UTC. O resultado
estruturado precede o log no dispatcher. As classes vêm de `core.line.failure_taxonomy`;
infraestrutura sai com 75, aplica backoff de 10 minutos dobrando até 2 horas e não gasta
tentativas de candidato. Candidato e causa desconhecida têm limite durável de três por ticket,
independentemente de host e fingerprint. Merge comprovado limpa os contadores.
Veja [frota.md](frota.md) para hold, alerta único e a sentinela de fila bloqueada.

USR-473: espera de deploy exige SHA do recibo de merge e evidencia coincidente
do candidato validado e aprovado. Recibo inconsistente permanece visivel como
falha de verificacao. O smoke registra o SHA do ticket e a versao saudavel que
o contem, sem substituir identidade do candidato.

USR-473: identidade de implementacao ausente e provas de deploy ausentes ou
inconsistentes ficam bloqueadas com causa persistida. Contencao do mutex de
retomada impede novas admissoes naquele ciclo; nenhuma cota e consumida em espera.
## Recovery serial do dispatcher (USR-468 T3)

Falhas determinísticas repetidas acima de `recovery_failure_threshold` persistem o estado `recovery` no SQLite de admission, incluindo causa e fingerprint. Nesse modo o dispatcher mantém uma única reserva global durável por `AdmissionStore.reserve_recovery()`, transmite `run_id` e `candidate_digest` ao `run_ticket.py` e limita recovery a uma entrega em voo na frota. A expiração da lease libera o slot pelo reconciliador; tokens de fencing antigos não liberam uma lease substituta. Antes de iniciar um agente, recovery tenta adquirir e liberar o `suite_lock` oficial: gate ocupado retorna espera estruturada `gate_busy`. Só um `[RECOVERY_RECEIPT]` válido, recente e vinculado ao mesmo candidato e `run_id` limpa recovery; `[DELIVERY_MERGED]` é evidência de merge para agendar deploy, não prova de sucesso de recovery. Espera, idle, falha ou receipt recusado mantém o latch ativo.

As familias de todas as fatias ficam em implementation_families.json. A revisao exclui todos esses provedores, recebe DEMAND, GRILL e SPEC no payload e grava as familias efetivas. Apos autocorrecao, o digest do gate e recalculado. O learning pack e gerado depois da revisao e seu indice preserva o digest; um pack de outro candidato nao libera recovery.

USR-468: admissao remota combina `/health` (ocupacao) com `/metrics/hardware`
(RAM, CPUs e instante de coleta). Saude generica nunca vira capacidade; RAM
insuficiente continua zero. Corretores de falhas tambem registram sua familia
para impedir revisao pelo mesmo provedor de qualquer implementador.

USR-468 integra o controlador de retomadas USR-473 ao breaker de admissao.
O candidato composto exige revisao independente e portao integral proprios;
rodadas recusadas do USR-473 permanecem preservadas. Completed sem recibo de
deploy nao remove espera; uma retomada ativa impede readmissao do mesmo ticket
mesmo que o inventario externo de processos esteja vazio.

## Recuperacao integrada USR-477

O corretivo preserva as revisoes recusadas de USR-473/468. Completed sem report
de deploy usa merge, gate e revisao coincidentes para retomar o deploy; prova
ausente ou divergente permanece bloqueada. Falha do deploy fica no historico
com codigo e proxima tentativa, sem supervisor LLM. Runtime do harness nao entra
no candidato. O revisor pago usa o alias sonnet, de familia diferente dos
implementadores; familias tambem reconhecem os ids de gateway do registro. A
mudanca responde aos JSONs truncados e achados contraditorios da rota anterior,
sem aumentar rodadas, cota ou orcamento. Resultado real ainda exige gate e deploy.

USR-477: o workaround que desativa raciocinio fica restrito ao DeepSeek.
Endpoints Anthropic exigem raciocinio; o adaptador usa effort low,
opcao confirmada no catalogo do provedor, dentro dos 4096 tokens totais. HTTP400 e resposta vazia nao sao
aprovacao nem entrega. Contrato: https://openrouter.ai/docs/guides/best-practices/reasoning-tokens

USR-477: saida zero sem entrega em recovery registra falha e causa persistida.
Retomada de deploy exige prova da familia independente. Se a validacao for
corrompida apos merge, o recibo preserva SHA/PR reais sem digest autorizado;
a ausencia desse digest bloqueia release ate a recuperacao da evidencia.

USR-477: quando o revisor pago configurado pertence a uma familia que escreveu
o candidato, a rota tenta o alias distill.openrouter ja registrado e exige
independencia novamente. Se nenhuma familia independente estiver disponivel,
a revisao continua fechada, sem autorizar merge.

## Deploy limitado e cancelamento remoto durável (USR-475 T5)

`default_deploy` (`core/line/fleet_dispatcher.py`) espera `scripts/dokploy_redeploy.py`
com um teto configuravel (`DARKFAC_DEPLOY_TIMEOUT_SEC`, padrao 3600 s). Estourado o
prazo, a subarvore inteira do processo e encerrada (`core.execution.sandbox.kill_process_tree`)
e a chamada devolve o codigo convencional de timeout (124); `_maybe_deploy` trata isso
como qualquer outra falha de deploy, reenfileirando para a proxima janela de silencio.

O cancelamento de um job remoto do gate de validacao (`core.harness.remote_dispatch`)
e durável: `durable_cancel_job` grava a intencao (job, worker, motivo, chave de
idempotencia) em `<harness state>/cancel_intents/` antes do `DELETE` autenticado.
Uma resposta 404 (worker sem registro do job) conta como cancelamento ja confirmado;
um job ja confirmado nunca dispara um segundo `DELETE`. `resume_pending_cancellations`,
chamada no inicio de `maybe_dispatch_remote`, tenta de novo qualquer intencao deixada
sem confirmacao por um reinicio ou queda. Nem o token do worker nem o corpo bruto de um
erro HTTP chegam ao registro persistido ou a linha `[REMOTE_JOB_CANCELLED]`.

## Encerramento sem entrega e recuperacao de CI (USR-479)

Retorno zero sem prova de merge gera causa persistida e cooldown nos modos
normal e recovery. O ticket nao ganha uma nova execucao imediatamente.
A correcao de CI e unica por tentativa: o contador permanece consumido ao
retomar, inclusive depois de gate e revisao verdes. Retomar a entrega segue
gate, revisao independente, novo CI e merge; BUILD nao e repetido. O teste
comportamental cobre esse ciclo inteiro na mesma worktree. Revisoes recusadas
de candidatos anteriores permanecem preservadas; o novo candidato exige suas
proprias provas de portao, revisao e producao.

Na admissao, "mesma familia" compara a familia do modelo, nao o nome do harness: escritor e revisor via OpenRouter com modelos de familias diferentes sao independentes.

Recusa da etapa DOCS: o launcher reinvoca o agente uma vez com a mensagem do docs-sync; persistindo, a causa é `docs_sync_failed` (candidato, exit 1), não infra (exit 75).

Cada commit do agente de conserto regrava `build_binding.json` no novo HEAD (quando o candidato ja tinha vinculo), para o candidato reparado continuar retomavel por `--resume-delivery` sem replanejar nem reconstruir (USR-447).

## Resultado da publicacao na esteira ao vivo (USR-455 T3)

`core/line/ticket_stages.py` expoe `publish_status(progress, completion_info=None)` e
`publish_status_line(status)`: o primeiro devolve `{"published": bool, "warning": str | None,
"cause_code": str | None}` a partir do `ProgressPublisher.publish_status()` do processo atual (o
`cause_code`, USR-455 T2, e a classificacao estruturada do mesmo aviso -- ver `docs/runbooks/live_progress.md`),
preferindo `completion_info["live_progress"]`
quando a entrega rodou num processo filho (USR-116); o segundo formata a linha `[ESTEIRA] progresso
publicado/mudo` impressa no stderr pelos dois pontos de encerramento do launcher (`main`, `resume_delivery`)
e incluida no payload JSON final (`live_progress`) por `delivery_success_result`, `delivery_failure_result`
e `final_json_payload`. Detalhe operacional e exemplos: `docs/runbooks/live_progress.md`.

A mesma linha sai no stderr do fluxo completo (`main`) e do `--resume-delivery` isolado. `scripts/live_run.py`
imprime a mesma linha em cada comando. Publicacao mudo nao muda o exit code. Com `--json` o stdout continua
um unico JSON; `live_progress` traz `published`, `warning` e `cause_code`; em falha inclui `failure`
com fase, categoria e mensagem sanitizada, sem senha e sem URL de banco.

O sink resolve a mesma URL do control store (`DARKFAC_HF02_DATABASE_URL`), inclusive `sslmode` da
URL/`PGSSLMODE`, mas com limites proprios e mais largos que os 5 s de conexao do control store --
exatamente o cenario do USR-454, em que a leitura do control store funcionou e a publicacao do sink
expirou na mesma rede. Cada limite aceita um valor positivo nas variaveis abaixo; vazio ou invalido
cai no padrao.

| Limite do sink | Variavel | Padrao | O que limita |
| --- | --- | --- | --- |
| `connect_timeout` | `DARKFAC_LOCAL_PROGRESS_CONNECT_TIMEOUT_S` | 10 s (max. 30) | abrir a conexao |
| `statement_timeout` | `DARKFAC_LOCAL_PROGRESS_STATEMENT_TIMEOUT_S` | 10 s (max. 30) | cada comando PostgreSQL |
| limite total da publicacao | `DARKFAC_LOCAL_PROGRESS_WRITE_TIMEOUT_S` | 30 s (max. 120) | cada chamada de publicacao |
| retries | `DARKFAC_LOCAL_PROGRESS_RETRIES` | 1 (max. 2; 0 desliga) | novas tentativas depois de descartar a conexao que falhou |

`cause_code` do publicador (classifica uma tentativa de escrita que falhou; usado por
`live_progress.cause_code` e pelo aviso `[AVISO] Esteira ao vivo`):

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

Para comparar a configuracao dos destinos antes de reexecutar um ticket, rode o diagnostico offline
(nao acessa rede nem banco; imprime host, porta, `sslmode` e timeout efetivos sem usuario, senha ou URL):
`python C:\dev\DarkFac\scripts\live_progress_doctor.py`. A `causa` desse diagnostico
(`dsn_divergente`, `timeout_curto`, `credencial_ausente`, `host_sem_rota`, `no_url`, `ok`) compara os
dois destinos e usa um codigo proprio, distinto do `cause_code` acima.

## Limpeza apos falha sem implementacao (USR-500)

Quando uma tentativa termina sem erro recuperavel do agente, `_report_workspace_fate`
remove a worktree e a branch somente se `HEAD` ainda e a base e o ledger do proprio ticket
e a unica alteracao local. O ledger e passado como caminho descartavel explicito; a rotina
so o restaura se for a unica alteracao rastreada. Qualquer outra alteracao, processo ativo,
lock ou estado de processo que nao possa ser verificado preserva a worktree para diagnostico.
Espera por falta de rota continua preservada para retomada e nao entra nesse descarte.

## Integracao na nuvem aposentada (USR-470)

A integracao da esteira da nuvem (`core/line/bindings.py`, `stage_integration.py`, o strip de contexto e o
preflight do canario da nuvem) foi removida; o merge da frota passa por `run_ticket.py` e `core.git.autonomy`.
O canario diario e o da frota (`core/line/fleet_canary.py`, detalhes em [canary runbook](../runbooks/canary.md)).

## Isolamento de `state_root` no digest e filtro de revisao headless (USR-531 / USR-519)

- `_non_git_candidate_digest` em `run_ticket.py` ignora caminhos sob `state_root().resolve()`, evitando que
  um `DARKFAC_STATE_ROOT` temporario criado dentro do diretorio de sandbox altere o `candidate_digest` entre
  `_stage_plan` e `_stage_build`.
- `_review_candidate` em `run_ticket.py` remove `"harness:antigravity"` de `host_caps` quando o processo
  executa em contexto `"headless"` sem `ANTIGRAVITY_LS_ADDRESS` configurado, impedindo acionamento de rota
  incompativel durante a revisao independente da frota.
- Em retomada direta (`--resume-delivery` / `_deliver_worktree` com `progress.owns_run`),
  `_publish_resumed_prior_phases` emite `preflight`, `workspace` e `agent` como `succeeded` depois de
  validar `PLAN`, `RESEARCH` e `BUILD`; quando `reuse_validation` reaproveita o portao vigente, a
  entrega emite `gate` como `succeeded` (USR-533).
# Prioridade ao criar uma demanda pela CLI

`run_ticket.py --create` aceita `--priority <inteiro>` (padrão `0`) e persiste o valor no ticket criado. Use valores maiores para colocar trabalho elegível antes na fila. O dispatcher aplica a prioridade depois de seus filtros de dependência, reserva e recuperação; o argumento não força a execução de um ticket bloqueado.

`run_ticket.py --create --queue-only` (USR-560) recusa `--project` fora do registro (exit 2, nenhum ticket) e pula a sonda de cota, pois so registra no control store.

## build_evidence_mismatch falso (USR-547)

Artefatos de INTAKE/GRILL sem PLAN, com worktree limpa e 0 commits, nao sao evidencia de implementacao: `_stage_plan` faz `ticket_engine.reset` e replaneja sem contar falha (worktree suja continua em mismatch). A telemetria de tentativa falha (`agent-attempts-<estagio>.json`) tambem nao conta: um planejador que caiu antes do PLAN nao prende o ticket em mismatch (caso do USR-476 em 05/12/2026). Quando todas as fatias do `progress.json` estao concluidas, a worktree esta limpa e o commit do ticket ja e ancestral de `origin/main`, o BUILD segue para entrega em vez de mismatch (`_completed_build_is_merged`). Retentativa que abre worktree nova contra `progress.json` de outra worktree que ainda existe continua em mismatch; se a worktree do checkpoint sumiu do disco, `resumable_build` arquiva o arquivo como `progress.json.orphaned`, registra `logger.warning` estruturado e reinicia o BUILD (EC-02). A retentativa de projeto externo reaproveita a worktree preservada no checkout do projeto. `[STEP_TIMEOUT]` do portão é espera de infra: sai com 75 sem reinvocar o agente de correção.
