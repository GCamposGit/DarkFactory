<!-- covers: core/line/stage_grill.py, core/demands/grill.py, core/demands/service.py, core/demands/models.py, core/demands/integrated_service.py, hub/backend/api.py, hub/frontend/demands.js, hub/frontend/interventions.js -->
# Grill: o que a fabrica pergunta a voce

O Grill faz perguntas apenas sobre decisoes materiais que cabem a voce (owner). A fabrica preserva todas as pendencias materiais e mostra ate tres por rodada. Decisoes tecnicas reversiveis sao tomadas automaticamente e registradas como ADR curto no workspace da execucao (`GRILL.md`, secao Premissas), com a origem da decisao.

## Categorias permitidas (conjunto fechado)

| Codigo | Pergunta tipica |
|---|---|
| `objective` | Qual e o objetivo, em uma frase? |
| `success` | Como saberemos que deu certo? (resultado que voce confere) |
| `business` | Regra de negocio que muda o resultado (preco, prazo, limite) |
| `new_secret` | Preciso de um segredo/conta nova que so voce tem |
| `acceptance` | Quem aprova o final: `auto` (testes passam) ou `owner` (voce confirma) |

Perguntas tecnicas reversiveis (arquitetura, biblioteca, teste, resiliencia) sao resolvidas pela fabrica e registradas como ADR; elas nao substituem nem descartam decisoes materiais.

## Regras

- Ate 3 perguntas materiais sao exibidas por rodada. As demais permanecem na fila para as rodadas seguintes, sem limite de quantidade.
- Uma pergunta material so e resolvida por resposta explicita do owner. Silencio, timeout ou ausencia de resposta nunca seleciona uma opcao recomendada nem conclui o Grill. Decisoes de produto e de negocio, inclusive `new_secret`, permanecem `waiting_human` mesmo depois do prazo.
- A submissao parcial grava a tag `grill-pending` e devolve `continued_session` e `next_session` com a rodada seguinte. A tag so sai quando todas as decisoes materiais tiverem resposta explicita. Silencio e prazo nao retomam o planejamento; o run so segue para `PLANNING_HIGH` depois dessas respostas.
- Decisoes tecnicas reversiveis continuam automaticas; a fabrica registra a escolha e sua origem no ADR.
- Um canario so e automatico quando existe politica explicita que o autoriza. A escolha e a origem dessa politica ficam registradas.
- Correcoes e ajustes pequenos ("corrigir o erro de digitacao no menu") nao geram perguntas.
- Uma demanda vaga como "Quero um painel que mostre minhas vendas do mes" so segue depois de objetivo, criterio de sucesso verificavel e modo de aceite (`auto` ou `owner`) definidos.
- A submissao de respostas (`POST /api/demands/tickets/{id}/grill/submit`) exige a sessao completa retornada ao iniciar o Grill, incluindo a fila de perguntas. Respostas parciais mantem `grill-pending` e retornam a sessao atualizada/proxima rodada. O campo `auto_accept_unanswered` e ignorado e nao altera o resultado.

**Esteira da nuvem aposentada**: o grill em dois turnos com `GRILL_PENDING.json`, o reenvio por Telegram e os botoes inline do grill da nuvem (`run_grill`, `inspect_pending_grill`, `AUTO_GRILL_PROJECT_IDS`) foram removidos; o grill da frota e o Gate G1 (`core/demands/grill.py`) e `stage_grill.py` guarda so os auxiliares usados pelo PLAN (`run_planning`).
