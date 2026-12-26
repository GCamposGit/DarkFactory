# Handoff operacional

Versao: 27
Atualizado em: 2026-12-26 (Claude Code, experimento do USR-450 executado)

## Estado em 26/12 (ler primeiro)

- **`USR-450` completo.** O owner autorizou o experimento (`OA-107`, opção B) e recarregou o OpenRouter (`OA-108`).
  160 chamadas reais, US$ 0,003, decisão `adopt` para o modelo mais barato em leitura curta com JSON. Nenhum papel de
  modelo mudou. Resultado e limites em `docs/manual/experimentos.md`.
- O `USR-451` fica livre para a frota assim que o `USR-450` for fechado no control store.

## Estado em 25/12

- **CI Linux é o portão de reserva** (decisão do owner, `#1027`). O Notebook segue primário. Se só o teto de 900 s
  estourar, sem teste falho, a entrega abre o PR e exige o job `pr-tests` aprovado. Regra em `docs/manual/portao.md`.
  O próprio `#1027` caiu no caso: 1.154 testes, 922 s no Notebook sem falha, 51 s no CI. A delegação automática numa
  entrega da frota ainda não ocorreu: falta um ticket com diff grande.
- `USR-449` entregue (`#1023`). O ciclo de qualidade dele abriu três tickets de "desvio de tempo" (`USR-594` a `596`)
  que eram alarme falso da própria sonda; as correções entraram (`#1024` a `#1026`) e a sonda não acusa mais nada.
- **Lacuna do ciclo de qualidade:** o domínio `security` não verifica nada no momento (`waiting_resource`, depois `retry_budget_exhausted`):
  falta quem gere o arquivo de avisos de vulnerabilidade `.factory/quality/advisories.json`.
- As sete worktrees vazadas do pilot-hello saíram na varredura diária.

## Estado em 24/12

- **A linha básica está saudável:** canário verde em 19 dos 21 dias em que rodou (29/11 a 24/12) e CI do `main` verde.
- **A fila da própria fábrica estava parada com o Notebook livre**, por três holds que não refletiam a causa real:
  - `PH-26`: entregue em 22/12 (pilot-hello PR #26). O merge entrou, o smoke caiu por rede no PyPI, e a retomada
    declarou sucesso sem smoke e sem fechar o ticket. A frota o relançou até o hold (8 falhas).
  - `USR-449`: o BUILD marcava 6 de 6 fatias prontas numa worktree vazia; 17 recusas `build_evidence_mismatch`.
    O PR #846 (núcleo da fatia 1) foi fechado sem merge: o ticket **não** está entregue.
  - `USR-450`: 4,5 mil linhas prontas e dois testes reais falhando (`test_model_id_ratchet_usr185` e
    `test_clock_bomb_guard`). O portão os leu como timeout porque ids de teste contêm `[STEP_TIMEOUT]`, e o agente
    de correção nunca foi chamado. `USR-451` depende dele.
- Correções no mesmo PR: classificador de timeout ancorado no início da linha; retomada externa roda smoke e fecha o
  ticket; checkpoint sobre worktree vazia recomeça o BUILD; `complete --project` prova no repo do produto; recibo de
  coordenação acha entrega de produto; a varredura limpa worktrees de produtos; retentativa horária do Desktop
  desligado não ocupa mais `recent_failures`.
- Desktop e Grokbox estão fora do ar. O Desktop não segura a frota.
- **Depois do `#1020` (deploy feito, CI do `main` verde):**
  - `PH-26` fechado com prova no pilot-hello.
  - `USR-449` voltou a andar no Notebook com BUILD real, a partir da fatia 1.
  - `USR-450` entrou como entrega **parcial** no `#1021`: grill por evidência e protocolo de experimentos. O critério
    de comparação real pareada não foi cumprido (OpenRouter sem saldo; 160 chamadas contra o teto de 14 por run).
    O ticket está em `waiting_human` pela `OA-107`, e o `USR-451` continua dependendo dele.
- **Gargalo do portão afetado no Notebook:** resolvido em 25/12, ver acima.

## Estado em 07/12 (ler primeiro)

- **Impasse de 05-07/12 resolvido.** A frota ficou dois dias sem despachar (canários PH-10 e PH-11 parados). Uma
  entrega no diário (`USR-453`) esperava um deploy que saía 3 (VPS ok, Desktop atrasado), e a recuperação
  esgotada segurava a admissão. Correções, todas com portão `[HARNESS_PASS]`, CI verde e deploy:
  - `#1003`: exit 3 fecha o diário (`deployed` + `pending_convergence_node`); adiamento superado por SHA novo
    reabre o deploy completo; a recuperação nunca desiste (tenta a cada 3600 s); o alerta do canário diz por que
    o despachante não admitiu nada.
  - `#1004`: a saída do deploy do despachante vai para `fleet_dispatcher_logs/canonical-deploy.log`, com trechos
    no log do despachante; um deploy por host (o segundo sai 75 e é tentado no ciclo seguinte).
  - `#1005`: main verde cancela o ticket "CI vermelho" que ficou aberto (salvo se a correção `[ID]` já entrou);
    o deploy grava qual nó atrasou (`node_sync_pending.json`), em vez de `unknown`.
- **Simulações sintéticas na frota real (sem o owner), 07/12:** `PH-10` (canário de 06/12, grokbox, cerca de 6 min),
  `PH-11` (canário de 07/12, Notebook) e `PH-12` (demanda de chat simulada: rota `GET /echo` no pilot-hello)
  entregues no `main` do pilot-hello (PRs #10, #11 e #12). O `/echo?msg=ola%20fabrica` respondeu 200 num servidor
  real, e os 38 testes passaram. O teste do impasse virou regressão (`test_node_pending_convergence_never_blocks_admission`).
- `USR-590` ("CI vermelho no main @8b216e1") rodou com o main já verde e entregou um teste de regressão para a
  tolerância de 2 s do recibo de admissão (`express_lane`). Com o `#1005`, um ticket desses é cancelado no próximo
  `check-main` verde.
- Deploy de `08462329`: Hub em blue-green ok, `darkfac-cloud` no SHA verificado, backup com restauração verificada;
  saída 3 porque o Desktop está offline (pendência nomeada, recuperação em backoff, sem segurar a admissão).
- Pendente do owner: decidir se remove o app `darkfac-canary` (aposentado no `#991`) do Dokploy; o deploy ainda o
  dispara a cada execução.

## Estado em 05/12

- O Notebook ficou desligado de 30/11 à tarde até 05/12 0h: o canário não rodou de 01/12 a 04/12 e a fila ficou
  parada. Não é defeito da linha. Já os timeouts do Postgres eram defeito: com ping de ~420 ms na tailnet, conectar
  leva 3,3-5,5 s e o prazo era 5 s; subiu para 15 s (`DEFAULT_CONTROL_CONNECT_TIMEOUT_S` em `core/orchestrator/cloud_db.py`).
- `USR-476` entrou em loop de `build_evidence_mismatch`: a tentativa de planejamento de 09/11 deixou só
  `DEMAND.md`, `GRILL.md` e `agent-attempts-planning.json`, e a telemetria de tentativa não contava como artefato
  inicial descartável. Corrigido em `run_ticket._stage_plan`; cada recusa alertava o owner como crítico.
- Teto mensal do OpenRouter voltou a US$ 10,00 (`run_caps.openrouter_monthly_cap_usd`).
- `DARKFAC_FLEET_RESUME_ONLY=1` continua no ambiente do usuário (o agente foi negado ao limpar): OA-104. Até o
  owner limpar, não reinicie a tarefa do despachante, que voltaria ao modo só-retomada sem canário.
- Enxugamento: com liberação do owner, saíram as funções sem chamador em portão, sandbox, cancelamento e infra
  (e os testes dedicados a elas) e os imports sem uso do `core/`. `core/` com 114.184 linhas (−9,4%); o USR-476
  somou 814 linhas (`core/line/codex_auto_review.py`). Sem ele, 113.370 (−10,0%). O owner decidiu deixar esse instalador fora da
  conta (05/12): a meta de −10% da Frente 6 está cumprida.

## Estado em 30/11 (ler primeiro)

Enxugamento (Frente 6 do Plano V0): `core/` foi de 142.151 para 114.089 linhas em quatro PRs, todos com portão
`[HARNESS_PASS]`, CI verde e deploy convergido (backup com restauração verificada).

| PR | O que mudou |
|---|---|
| `#990` | 17 módulos sem importador em produção (handlers antigos de `core/workflow`, `delivery_executor`, `qualification`, CLIs do ensaio HF-15 etc.). |
| `#991` | Esteira da nuvem aposentada: coordenador, worker e canário saíram do VPS (ficam Hub, `darkfac-backup-cron`, Postgres e o forwarder da tailnet). Hub e Telegram só registram demandas na fila canônica; o streak do canário no Hub e na V2 vem do canário da frota, lido da fila. |
| `#992` | Camada de handlers que só o worker da nuvem executava (`bindings`, `stage_integration`, `successors`, `handlers`), `/cancelar` e os endpoints de cancelamento de runs da nuvem. |
| `#993` | Metade "job board" do control store (claim/finish/outbox/reconcile), `WorkflowRuntime`, `integrated_service` e funções sem uso. Nenhuma tabela removida. |

- Canário da frota verde em 29/11 (PH-02) e 30/11 (PH-08); o Hub mostra streak 2 com fonte `fleet_canary`.
- `USR-587` na fila: o despachante não tem trava de instância única (o auto-exec por HEAD novo seguido de reinício da tarefa deixou dois processos em 30/11). Até a correção, depois de mudar o `main` não reinicie a tarefa `DarkFac-Fleet-Dispatcher`: ela se troca sozinha.
- Falta ~1,1 mil linhas para a meta de −10%; as maiores fontes restantes são funcionalidades em uso pelo Hub (conteúdo, visual, benchmarks), que dependem de decisão do owner.

## Estado em 29/11 manhã (ler primeiro)

Decisões do owner (valem até a fábrica estabilizar): o Notebook é dedicado e segue primário; a fábrica testa só com produtos fictícios (`pilot-hello`, prefixo `PH`); a revisão adversarial é opcional (`run_caps.review_required=false`).

| PR | O que mudou |
|---|---|
| `#982` | Revisão independente opcional por `run_caps.review_required` (código `true`, config `false`). O estágio REVIEW grava o veredito `approve` e publica a fase como `skipped`; portão, CI, merge e smoke continuam. Aviso de `STATE_ROOT` ausente sai uma vez por processo. |
| `#983` | Canário diário da frota (`core/line/fleet_canary.py`): às 06:00 de Brasília, o gancho diário do despachante cria um ticket fixo no `pilot-hello` pelo caminho real da frota; alerta o owner se não concluir em 8 h. O canário antigo da nuvem ficou verde 11 dias com a frota parada. |
| `#984` | Três defeitos que impediam qualquer entrega de produto de fechar: (1) o merge externo não marcava o ticket `completed` e a frota repetia o ticket (PH-01 despachado 3 vezes depois do merge); (2) produto sem deploy nunca rodava smoke, então nenhuma entrega contava para a V0; agora o `commands.smoke` roda num checkout destacado do sha mesclado; (3) o formulário do Hub não registrava a demanda na fila canônica. |

- Entregas autônomas no `pilot-hello` em 29/11: PH-01 (`/version`), PH-02 (canário), PH-04 (404 JSON), PH-03 (`/time`; a primeira tentativa caiu por PyPI inacessível, causa `resource`, e foi reenfileirada sem hold). Cada uma levou de 4 a 10 minutos, do pedido ao merge. PH-05 (`PILOT_GREETING`).
- Prova da V0 em `5/5` com `criterion_met=True` (29/11, noite): chat (PH-03/04/05), Telegram (PH-06) e Hub (PH-07), projeto `pilot-hello`. Defeitos corrigidos no caminho: colisão de IDs entre hosts (#986), conflito no merge externo e adoção do PR no checkout do produto (#987), entrega pendente de produto externo (#988 e o PR seguinte).
- Canário da frota: verde em 29/11 (PH-02, 5 minutos). Consulta: `python -m core.line.fleet_canary`.
- Holds `review_changes_required` de USR-446/582/584 continuam: os achados da revisão eram legítimos e a revisão opcional não os torna aceitáveis.
- Negações do classificador nesta sessão (não contornar): `git push --force-with-lease` (use merge com `origin/main`), gravar `HKCU\Environment`.

## Estado em 28/11 noite (ler primeiro)

A frota estava parada: os 7 tickets pendentes estavam em hold e o main estava vermelho. Seis correções entraram no main, todas com CI verde e deploy feito:

| PR | Defeito corrigido |
|---|---|
| `#973` | **Causa raiz dos `[STEP_TIMEOUT]` no Notebook.** A tarefa `DarkFac-Fleet-Dispatcher` roda sob `pythonw.exe` e lançava `run_ticket.py` com `sys.executable`, então a árvore inteira do portão rodava como app GUI. A captura de fd do pytest deixava o stdin padrão inválido: `WinError 6 Identificador inválido`, workers xdist em `node down` / `OSError [Errno 22]` e `git`/`gh` travando. Agora `core.harness.pytest_runtime.console_python()` usa sempre o `python.exe`. Reproduzido: `tests/line/test_context_retention.py` falha no teste 16 sob pythonw; com a correção, os 34 passam. |
| `#974` | Main vermelho desde `2a20b1e6`: o teste de foco do `fleet_dispatcher` estourava 110 s no Windows CI. Ganhou teto próprio (300 s). |
| `#975` | Arquivos não rastreados em `.darkfac/runs/<ticket>/` contavam como alteração e impediam o `--resume-delivery`. A entrega pronta caía num BUILD novo e no hold `build_evidence_mismatch` (USR-569). |
| `#976` | Depois de um reinício por troca de SHA, os runs órfãos terminavam e o host ficava ocioso até o TTL de 1 h da reserva de admissão. Agora o despachante solta, a cada ciclo, as reservas `fleet-*` sem `run_ticket` vivo. |
| `#977` | Revisão esgotada grudava mesmo com candidato novo: o USR-568 passou no portão e morreu em REVIEW em segundos. Agora candidato diferente do da última rodada esgotada ganha exatamente uma revisão nova (item 2 do USR-584). |
| `#978` | O aviso `PROJECT_ROOT is not configured` saía 243 vezes por run; agora sai uma vez por processo. |

- Holds `gate_timeout_repeated` / `build_evidence_mismatch` de USR-568 e USR-569 liberados; os dois voltaram a rodar pela via `--resume-delivery`, em `python.exe`.
- Seguem em hold `review_changes_required` legítimo: USR-446, USR-582, USR-584. O USR-584 mistura escopo do Segundo Cérebro, que o owner mandou ignorar; o item 2 dele já entrou pelo `#977`, e o item 1 só afeta projetos externos (nenhum na fila).
- USR-586 (alerta automático de CI vermelho) cancelado: resolvido pelo `#974`.
- Grokbox segue sem health.
- Se voltar `WinError 6` ou `node down` num portão da frota, confira primeiro se algum filho voltou a herdar `pythonw.exe` (cmdline via `psutil`). Hipóteses já descartadas: heap de desktop oculto, RAM/commit, hooks git, fsmonitor.

## Estado do plano EC-2026-11 em 26/11 tarde

| Bloco | Estado | Evidência |
|---|---|---|
| `EC-01` | parcial | checkout `C:\dev\DarkFac` limpo no `main`; worktrees 108 → 36; holds de 9 tickets cancelados liberados; OA-099/100/101 `done`; Desktop saudável em `100.78.181.90:8080` e convergido. Pausa do despachante (`Stop/Disable-ScheduledTask DarkFac-Fleet-Dispatcher`) negada pelo classificador e limpeza de `.factory/backups/trash` / `.factory/tmp` seguem pendentes. Holds `gate_timeout_repeated` de `USR-520`, `USR-537`, `USR-545`, `USR-568`, `USR-569` e `USR-577` agendados para liberação após este PR, mantendo `USR-446` em hold `review_changes_required`. |
| `EC-02` | concluído | `#954` → `0d7fba51` |
| `EC-03` | parcial | `#956` → `2f15816c` (overlay `.factory/learning/learning_ledger.live.json`, gitignored); `#958` → `d12422b3` (`Docs-Unchanged` automático conservador, superfície por AST); `#961` → `9dac33f9` (isolamento de `demands.json` em projeto externo). O item interno "não mexer em `demands.json` na worktree" conflita com o contrato de entrega e segue em redesenho no `USR-577`. |
| `EC-04` | concluído | `#953` → `a20de752` (OA-101 resolvida e sonda de cota ativa); `#962` / `USR-578` → `2bf0b839` (unificação de `find_claude_binary()` e `/health` sem sonda). |
| `EC-05` | aguardando aceite comercial | `#957` → `4cf09fd8` (`v0_proof` com recibos reais e ancestralidade remota); `#959` → `3134fd5f` (learning pack externo e smoke honesto); `#963` / `USR-579` → `ade26fb1` (`_stage_review` preserva `review_rounds` em falhas de rota e invoca `importlinter` via python); `#964` / `USR-580` → `96ffa4c0` (`DEPLOY_SMOKE` aceita `smoke_applicable=False`); `#965` / `USR-581` → `61073c46` (`stage_review` popula `output_refs` com `publish=False`). Entregas `mansaodolago` abertas contra `darkfac/m1-seo` (`origin/master` intocado em `04c87a24`): `MDL-01` → `Site_Mansaodolago#1`, `MDL-02` → `#2`, `MDL-03` → `#3`, Learning Packs `lp-mdl-01..03` gerados e tickets em `waiting_human`. |

- `core.line.v0_proof`: `streak=0/5`, `criterion_met=False` (`MDL-01..03` aguardam aceite/merge do owner em `darkfac/m1-seo` e não carregam tag `channel:` — decisão aberta para o owner).
- Ticket agrupado dos residuais de 25/11: `USR-577` (`demands.json` na entrega interna, superfície `*_ENV`, `affected --run` lento, evidência externa na frota, pausa do despachante).
- Follow-ups de defeitos encontrados na sessão de 26/11 (enfileirados como `USR-*` após este PR): revisão CLI headless do Antigravity (`ANTIGRAVITY_CSRF_TOKEN` / limite de linha de comando / espera síncrona ou exclusão explícita), auto-reserva do `fleet_dispatcher` no Desktop empurrando `runner.py --profile pr --remote-required` para execução local, e transição automática para `waiting_human` em projeto externo com `requires_commercial_acceptance: true` + guarda pós-rodada final/novo commit no `stage_review` + endurecimento de saúde MCP `segundocerebro`.
- `USR-279` segue como `accepted` (placar real `0/5`; não vai para a frota).
- `OA-102` ignorada por instrução explícita do owner (execução conduzida diretamente na sessão interativa).

## Prioridade imediata da coordenação: Plano `EC-2026-11` (`EC-01` → `EC-05`)

O owner aprovou e priorizou o **Plano de Estabilização Cirúrgica** salvo em [`docs/plans/PLANO_ESTABILIZACAO_CIRURGICA_2026-11-25.md`](../plans/PLANO_ESTABILIZACAO_CIRURGICA_2026-11-25.md) e registrado no roadmap operacional (`.factory/roadmap/darkfac.json`, épico `EC-2026-11`, itens `EC-01` a `EC-05` em horizonte `now` e `EC-06` em horizonte `next`).

**Diretriz obrigatória ao assumir a fábrica (`coordenar-fabrica`):**

1. **Zero abertura de meta-tickets fragmentados.** Não abra novos tickets `USR-*` por sintoma nem redespache a fila antiga antes de concluir `EC-01` e `EC-02`.
2. **Inicie imediatamente por `EC-01` (higiene operacional do coordenador):**
   - Pausar o processo `core.line.fleet_dispatcher --loop` durante a cirurgia `EC-01..04` para cessar a criação de `fleet-dispatch-*` duplos e novos holds no Notebook.
   - Podar as ~75 worktrees órfãs/`fleet-dispatch-*` e limpar `.factory/backups/trash/` e `.factory/tmp/`, **preservando obrigatoriamente** as 3 worktrees com código pronto em `C:\dev\Site_Mansaodolago\.worktrees\`: `mdl-01-20261124T181425Z`, `mdl-02-20261124T181931Z` e `mdl-03-20261124T183555Z` (15+15+12 arquivos e 71 testes passando).
   - Limpar os holds espúrios em `.factory/admission.sqlite3` (`MDL-01..03` por `build_evidence_mismatch` e tickets trancados em `fix_agent_no_changes` por `[STEP_TIMEOUT]`), absorver/cancelar os meta-tickets cobertos pelo plano (`USR-572`, `USR-554`, `USR-557`, `USR-563`) e encerrar/arquivar o PR `#912` (`USR-483`, segurado por fluxo paralelo) para destravar `detect_stalls()` em `core.ops.coordination`.
3. **Executar na sequência estrita (1 PR limpo por bloco):**
   - **`EC-02`:** Reuso universal de worktrees (`project_checkout(project)`) em `run_ticket.py` e `fleet_dispatcher.py` + reset limpo de `progress.json` órfão em `ticket_engine.py`; fim do checkout efêmero `fleet-dispatch-*` com `DARKFAC_STATE_ROOT` explícito; classificação de `[STEP_TIMEOUT]` e `phase=collection` em `_gate_failure_is_timeout()` como código `75` sem chamar `_invoke_fix_agent` (absorve `USR-572`).
   - **`EC-03`:** Eventos de turno de `learning_ledger` fora do Git (`STATE_ROOT`), zero mutação de `demands.json` em branches de código e `Docs-Unchanged:` automático em ajustes estritamente internos.
   - **`EC-04`:** Descoberta do binário mais recente do Claude Code em `adapters.py`, sonda resiliente por alias curto (`haiku` / fallback) e reuso de snapshot fresco (< 5 min) entre fatias (absorve `USR-554`).
   - **`EC-05`:** Habilitar Learning Pack para `external_project` em `run_ticket.py`, alinhar `core/line/v0_proof.py` aos artefatos reais do motor único (absorve `USR-557`), religar a frota saudável e resgatar/entregar `MDL-01`, `MDL-02` e `MDL-03` na branch `darkfac/m1-seo` (jamais em `master`/FTP).
4. **Atualizar `.factory/roadmap/darkfac.json`** a cada bloco `EC-01..05` entregue (marcando `delivery_status: "completed"` com `commit:<ID>:<sha>` e `"verified": true`).

## Estado observado na manhã de 25/11

- Fase: V0 da Dark Factory (`docs/FASE_ATUAL.md`), `core.line.v0_proof` em `0/5`.
- `origin/main` verde após `#944`, `#946`, `#948`, `#949`, `#950` e `#951`; serviços `darkfac-cloud` (`coordinator` e `worker`) saudáveis.
- Ocorrências da madrugada (24/11 23h → 25/11 10h45 UTC) que confirmaram o diagnóstico de `EC-02` e `EC-04`:
  - `MDL-03` entrou em hold `build_evidence_mismatch` (`01:42Z`) pelo mesmo bug de nova worktree por tentativa que já havia travado `MDL-01` e `MDL-02`.
  - `USR-572` (`02:10Z`), `USR-554` (`09:49Z`) e `USR-563` (`10:45Z`) caíram em hold `fix_agent_no_changes` após `[STEP_TIMEOUT]` sob contenção local do `fleet_dispatcher --loop` no Notebook (`18` holds totais na tabela `ticket_holds`).
- PR aberto remanescente: `#912` (`USR-483`, segurado desde 20/11 após revisão cruzada apontar segundo fluxo paralelo a `core.ops.coordination`).

## Histórico recente entregue em 24/11

- `#921` (`USR-538`): `completed` exige prova `<sha>:merged`.
- `#944` (`USR-574`): testes de higiene alinhados ao `USR-561`.
- `#946` (`USR-570`/`571`/`575`): identidade git de fallback em repo de produto, PEM sem corpo base64 e testes citados por mudança não-Python no fallback do PR.
- `#949` (`USR-548`): rebase por cherry-pick para tickets com 1 ou 2 commits.
- `#950` (`USR-547`): reset de artefato só com DEMAND/GRILL em worktree limpa.
- `#948` (`USR-550`): grill órfão, dependência terminal e sessão sem perguntas.

## Armadilhas ativas (até conclusão de `EC-01..05`)

1. Para fechar entrega feita fora do launcher, use `Set-Location C:\dev\DarkFac; python -m core.demands.cli complete <TICKET> --sha <sha completo do origin/main> --evidence "..."`.
2. Desde o `#956`, `learning.cli record-turn` grava o runtime em `.factory/learning/learning_ledger.live.json` (gitignored), mantendo `C:\dev\DarkFac` limpo no `main`.
3. `dokploy_redeploy.py` sai com código 3 quando só o Notebook não converge por árvore suja. Confira as linhas `[NODE SYNC]` e `[RUNTIME IMAGE]`.
4. Identificador literal de modelo neste arquivo ou no roadmap quebra `tests/test_model_id_ratchet_usr185.py`. Cite apenas aliases (`opus`, `sonnet`, `haiku`, `sol`, `luna`, `neon`, `flash`).
5. `MDL-01..03` (`mansaodolago`, cliente real) miram exclusivamente a branch `darkfac/m1-seo` (`requires_commercial_acceptance: true`). Nada vai para `master` ou FTP sem aceite expresso do owner.
