<!-- covers: core/benchmarks/experiment.py, core/benchmarks/experiment_runner.py -->
# Experimentos: protocolo e regra de decisao (USR-450)

Um experimento responde a uma incerteza que nem voce, nem a pesquisa, nem o modelo resolvem com seguranca (`empirical_uncertainty` em [`grill.md`](grill.md)). `core/benchmarks/experiment.py` valida o protocolo, congela o digest e calcula a decisao. O modulo nao executa variantes nem altera o roteador.

## Escolha do modo

O modo faz parte do protocolo e impede que evidencia de um contexto seja apresentada como se viesse
de outro. Use o menor modo capaz de mudar a decisao:

| Modo | Unidade e populacao | Metrica principal | Quando usar |
|---|---|---|---|
| `offline_models` | tarefa representativa pareada | `model_quality` | modelos ou prompts, sem efeitos no produto |
| `prototype` | tarefa representativa em estado isolado | `prototype_task_success` | fluxo ou UI ainda descartavel; e a alternativa mais barata |
| `task_test` | participante elegivel | `task_completion_rate` | observar se pessoas concluem uma tarefa definida |
| `pilot` | unidade elegivel do piloto | `pilot_success_rate` | validar uma feature limitada e reversivel antes de alocar trafego amplo |
| `online_ab` | unidade de alocacao instrumentada | `business_outcome_rate` | somente com plataforma, instrumentacao, amostra e autorizacao homologadas |

`offline_models` e `prototype` usam tarefas de selecao e confirmacao. `task_test`, `pilot` e
`online_ab` declaram uma populacao, a unidade de atribuicao e tamanhos separados. O protocolo recusa
combinacoes inadequadas de modo, unidade e metrica.

## Sequencia

1. Monte um `ExperimentProtocol`. Campo ausente, limite sem justificativa ou desenho inconsistente e recusado.
2. Chame `freeze_protocol(protocolo, frozen_at=...)` antes da primeira execucao e guarde o `FrozenProtocol`.
3. Execute as tarefas de selecao com o controle e todas as variantes. Grave uma `Observation` por execucao, com o digest congelado.
4. Chame `decide(...)`. So com a selecao, o resultado e `inconclusive` e `selected_variant_id` indica a finalista. Se nenhuma variante passar pelos limites, o resultado e `reject` e o experimento termina.
5. Execute a confirmacao com o controle e a finalista e chame `decide(...)` de novo com todas as observacoes.

## O que o protocolo exige

| Grupo | Campos |
|---|---|
| Pergunta | `question`, `hypothesis`, `control_id`, `variants` com versao |
| Amostra | `tasks` ou `population`, `comparison_unit`, `sample` (minimo, repeticoes, pares invalidos, alfa), `stop_rule` |
| Medicao | `primary_metric` (nota de 0 a 1, maior e melhor), `evaluator` diferente das variantes |
| Limites | `min_acceptance_rate`, `max_quality_loss`, `max_safety_violations`, `max_cost_per_accepted_task_usd`, `max_p95_latency_ms` |
| Gasto | `budget`, com referencia ao teto vigente em `ceiling_ref` |
| Uso do resultado | `adoption`, `reversion`, `validity` |

Todo limite tem `value` e `rationale`. Nao ha valor padrao: quem propoe o experimento escolhe e justifica.

Tarefas de selecao e de confirmacao nao podem repetir ID nem texto de entrada. O protocolo por tarefas tambem e recusado quando nem um resultado perfeito na confirmacao permitiria adotar; nesse caso, aumente a amostra ou reveja os limites.

O digest cobre o protocolo inteiro, com tarefas e gabarito. Qualquer mudanca posterior torna o resultado `invalid`. Para mudar algo, congele um protocolo novo e execute de novo.

## Resultados

| Resultado | Significado |
|---|---|
| `adopt` | A finalista passou por todos os limites e pelo ganho declarado, na confirmacao |
| `reject` | Um limite foi violado; o controle permanece |
| `inconclusive` | Falta evidencia: analise antecipada, amostra pequena, custo, latencia ou seguranca sem medicao, orcamento estourado, protocolo vencido, incerteza alta ou ganho nao demonstrado |
| `invalid` | Os dados nao servem: digest diferente, execucao fora do plano, simulacao, `validator_only` ou pares invalidos acima do limite |

So `adopt` preenche `adopted_variant_id`. Toda decisao registra motivos, escopo, validade e referencia para reversao. Quando ha comparacao completa, registra tambem a evidencia com os limites de incerteza.

## Como a decisao e calculada

- As repeticoes viram uma media por tarefa. A tarefa e aceita quando a media alcanca `acceptance_score`; 30 tarefas com 2 repeticoes contam como 30, nao 60.
- O alfa e dividido pelo numero de variantes sem contar o controle, inclusive as descartadas na selecao.
- A selecao escolhe uma finalista. A confirmacao julga apenas essa finalista e nunca troca por outra.
- A ordem e fixa: qualidade minima, perda maxima, seguranca, custo por tarefa aceita, latencia e, por fim, o ganho declarado.
- Qualidade e perda usam limites exatos de Clopper-Pearson. Zero falhas em poucas tarefas ainda deixa incerteza.
- O ganho (`benefit`) e um so e declarado antes: `quality`, `cost` ou `latency`. Custo e latencia exigem a economia minima e um teste de sinais pareado; empate conta contra a variante.
- `max_safety_violations` vale para cada etapa, selecao e confirmacao, separadamente.

## Como preencher uma observacao

- Resposta errada, vazia ou com falha da variante recebe `score=0`. Use `score=None` apenas quando a avaliacao nao foi possivel; isso invalida o par.
- `initial_state_ref` diferente do declarado na tarefa tambem invalida o par.
- `cost_usd` precisa de `cost_quality=observed` nas inferencias avaliaveis. Custo estimado ou
  desconhecido impede a adocao; falha de infraestrutura sem inferencia invalida o par e fica fora da
  metrica de custo do modelo, embora sua reserva continue consumindo o teto operacional do executor.

## Executor offline pareado com inferencia real

`core.benchmarks.experiment_runner` executa protocolos por tarefa usando `run_agent` em modo `read`.
Ele nao usa a cascata especulativa: cada braco roda em cada tarefa e repeticao. Uma semente fixa
embaralha e rotaciona a ordem dos bracos, de modo que a diferenca entre as posicoes ocupadas por cada
braco seja no maximo uma. O prompt enviado ao agente e exatamente `input_text`; o gabarito fica somente
no objeto entregue ao avaliador, que nao contem modelo, harness nem `variant_id`.

Cada celula recebe um diretorio proprio. Sem `state_sources`, todos comecam vazios; quando o chamador
fornece uma fonte para `initial_state_ref`, o executor recusa links simbolicos, copia a arvore e registra
seu SHA-256 antes da inferencia. Assim, os estados sao isolados e sua equivalencia fica verificavel.

As rotas sao fixadas por `ExperimentArm` (variante, harness, modelo, esforco e custo maximo por chamada).
Antes de cada chamada, o executor:

1. confere o saldo conservador contra o maior custo permitido da chamada;
2. consulta a elegibilidade pelo roteador unico, incluindo cota, cooldown, modelo proibido, saldo do
   OpenRouter e seus tetos vigentes;
3. chama `run_agent` somente se a rota continuar elegivel.

O teto efetivo e o menor entre o orcamento pre-registrado e `routing.run_caps.openrouter_usd`. O plano
tambem e recusado se ultrapassar `routing.run_caps.agent_calls`. Custo desconhecido consome, para
controle do teto, todo o limite reservado da chamada. No resultado empirico, porem, so
`cost_is_measured=true` vira `cost_quality=observed`; preco calculado fica `estimated` e nao sustenta
adocao por custo.

O retorno do agente e gravado atomicamente antes da avaliacao. Uma retomada com o mesmo digest,
semente e rotas avalia o checkpoint e nao repete a chamada paga. Alterar protocolo, rota ou semente
recusa o ledger existente. Falha de infraestrutura gera `score=None` e invalida o par sem contar erro
do modelo; truncamento recebe zero com causa propria; resposta avaliada abaixo do limite fica
`incorrect`. Simulacao e `validator_only` nunca entram nesse executor.

O ledger do experimento e separado do ledger de racing. Ele nao chama `record_race`, nao muda Elo e
nao dispara efeitos de producao concorrentes. O comando legado `tournament` continua sendo uma fixture
de referencia e sua ajuda deixa explicito que nao compara inferencia pareada nem atualiza Elo ao vivo.

### CLI

O JSON de especificacao contem `frozen_protocol`, `arms` e `seed`. Os comandos sao:

```powershell
python -m core.benchmarks.cli experiment validate --spec C:\caminho\experimento.json
python -m core.benchmarks.cli experiment execute --spec C:\caminho\experimento.json --ledger C:\caminho\run.json --workspace C:\caminho\cells
python -m core.benchmarks.cli experiment report --ledger C:\caminho\run.json --spec C:\caminho\experimento.json
```

`execute` recusa uma especificacao que nao esteja commitada ou que difira do commit, e grava o commit em
`protocol_commit`. O avaliador vem do protocolo: `exact@v1` compara texto e `json-exact@v1` compara o valor
JSON, ignorando espacos, ordem de chaves e uma cerca de codigo. Avaliador desconhecido e recusado.

Com `--spec`, `report` recalcula a decisao a partir das celulas salvas, sem chamar modelo, e mostra por braco
o modelo informado pelo provedor, os tokens e as tarefas em que as repeticoes divergiram.

`report` distingue custos cobrados conservadoramente de custos observados e sempre informa
`elo_updated: false`. Uma parada por orcamento ou rota inelegivel mantem os checkpoints para retomada.

## Evidencia para o planejamento

Depois de `experiment execute` produzir ao menos uma observacao, a CLI publica um
`ExperimentDecisionRecord` em `.factory/benchmarks/experiment_decisions/`. O registro contem o
protocolo congelado, as observacoes e a decisao. O planejador recalcula o digest e a decisao antes de
usar o arquivo; um resumo gravado isoladamente nunca e confiado.

O planejamento le esse diretorio na raiz da fabrica, inclusive quando a demanda pertence a um
repositorio externo. No maximo cinco resultados recentes entram no prompt, com referencia, escopo,
resultado e validade:

- `adopt` descreve apenas uma mudanca candidata no valor/configuracao existente, o valor anterior e
  a condicao de reversao. Nao muda configuracao e nao chama o roteador.
- `reject` registra a permanencia do controle e nao recomenda a variante.
- `inconclusive` vira uma incerteza e propoe completar a menor amostra pre-registrada capaz de mudar a
  decisao; nunca vira recomendacao.
- `invalid`, simulacao, `validator_only`, digest divergente e resultado vencido sao ignorados.

`SPEC.md` pode trazer as secoes `Decisoes` (tipo, origem e evidencia) e `Incertezas e menor
experimento`. Os campos sao opcionais, portanto planos JSON anteriores continuam validos. Uma adocao
na SPEC nao e autorizacao: `pick()` permanece o unico seletor, e modelos proibidos, autorizacao,
cota e orcamento continuam prevalecendo.

Ausencia, JSON corrompido, divergencia de digest e demais recusas nao bloqueiam o planejamento. O run
grava `experiment-evidence-diagnostics.json` ao lado da SPEC, com codigos e referencias dos artefatos
ignorados, para que a falta de evidencia nao seja confundida com resultado favoravel.

## Experimentos de produto e A/B online

O preflight de `online_ab` e fail-closed e nao chama SDK nem aloca trafego. Ele exige, com referencias
verificaveis:

- ferramenta e versao exatas no registro homologado, incluindo licenca, prova de validacao, SDK e
  adapter de importacao;
- instrumentacao de exposicao, unidade e metrica;
- hipotese e efeito minimo pre-registrados;
- populacao observada suficiente para selecao e confirmacao;
- regra de parada fixa;
- autorizacao para alocar trafego;
- saldo observado que cubra o teto do protocolo, sem ampliar o teto vigente.

Se qualquer item faltar, o estado e `not_viable`, a lista `missing` identifica cada verificacao e a
alternativa indicada e `prototype`. `production_effects_executed` permanece `false`. Ausencia de
trafego nunca vira amostra online e nao impede um prototipo, teste de tarefa, piloto ou comparacao
offline posterior.

Resultado online nao e calculado pela fabrica. `import_online_ab_result` aceita somente a exportacao
da ferramenta homologada para o mesmo digest e versao, com alocacao observada de todos os bracos,
confirmacao de que o desvio de alocacao foi verificado, intervalo de incerteza e referencia ao
resultado original. Desvio detectado nunca promove variante. Resultados `reject` e `inconclusive`
sao registros validos; falha de proveniencia e recusada.

Enquanto este manual foi atualizado, **nenhuma ferramenta de A/B online estava homologada**. Assim,
qualquer preflight `online_ab` deve retornar `not_viable` ate existir uma entrada com todas as
referencias acima; instalar um SDK ou citar uma ferramenta nao equivale a homologacao.

### CLI de produto

O arquivo de entrada contem `protocol`, `readiness` e `homologated_tools`:

```powershell
python -m core.benchmarks.cli experiment product-preflight --spec C:\caminho\produto.json --output C:\caminho\preflight.json
python -m core.benchmarks.cli experiment import-online --spec C:\caminho\produto.json --result C:\caminho\exportacao.json --output C:\caminho\importacao.json
```

O preflight real do produto ficticio `pilot-hello` esta em
[`../evidence/USR-450-T5-pilot-hello-preflight.json`](../evidence/USR-450-T5-pilot-hello-preflight.json).
Ele encontrou apenas o projeto registrado e o protocolo estruturado. Registrou os demais
pre-requisitos como ausentes, indicou prototipo e nao alegou trafego, usuarios ou resultado.

## Comparacao offline do USR-450: executada em 26/12/2026

O protocolo em `.factory/experiments/USR-450-offline-models/protocol.json` compara os modelos dos papeis
`review.openrouter` (controle, `gpt-6-luna`) e `distill.openrouter` (candidato, `deepseek/deepseek-v4.1-flash`)
em 10 tarefas de selecao e 30 de confirmacao, com 2 repeticoes: 160 chamadas reais, nenhuma falha.

| Medida na confirmacao (30 tarefas) | Controle | Candidato |
|---|---|---|
| Tarefas aceitas | 30 de 30 | 30 de 30 |
| Custo por tarefa aceita | US$ 0,0000546 | US$ 0,0000219 (60% menor) |
| Latencia p95 | 2,8 s | 1,0 s |

Decisao: **`adopt`** para o candidato. Custo total medido pelo provedor: US$ 0,003029, contra o teto de US$ 0,72.

**O que o resultado permite dizer:**

- A aceitacao do candidato e de pelo menos 90% e a perda liquida de no maximo 11,6 pontos, com alfa de 5%.
- Os dois acertaram tudo. As tarefas foram faceis demais para separar a qualidade dos modelos; a diferenca provada
  e de custo e latencia.
- Vale so para leitura curta em portugues com resposta JSON. As tarefas sao sinteticas e os gabaritos foram escritos
  por um modelo de outra familia; os 13 de defeito foram conferidos por execucao, e os de classificacao, por leitura.
- **Nenhum papel mudou.** `review.openrouter` revisa codigo real, fora do escopo medido, e continua com o controle.
  O papel `distill.openrouter` ja usa o candidato.

As celulas estao em `run.json`, na pasta do protocolo, e a decisao em `.factory/benchmarks/experiment_decisions/`, que
o planejamento le. Para recalcular sem chamar modelo:

```powershell
python -m core.benchmarks.cli experiment report --ledger .factory\experiments\USR-450-offline-models\run.json --spec .factory\experiments\USR-450-offline-models\protocol.json
```

### Plano acima do teto de chamadas

`run_caps.agent_calls` continua em 14, e a CLI recusa um plano maior. O owner autorizou as 160 chamadas na `OA-107`,
so para esta execucao. Ela usou `ExperimentRunner` com `routing_config` proprio (160 chamadas, US$ 0,72), sem mudar o
arquivo de configuracao. Um experimento novo acima de 14 chamadas exige outra decisao do owner.

## Limites conhecidos

- So ha regra de parada por amostra fixa. Chamar `decide` antes do fim nao mostra o efeito da confirmacao.
- Protocolo com `population` pode ser validado e congelado, mas `decide` devolve `inconclusive` (`external_analysis_required`): a analise cabe a ferramenta de experimentacao homologada. A fabrica apenas valida e importa o recibo online.
- O modulo nao guarda historico. Quem propoe um protocolo novo deve usar tarefas de confirmacao ineditas; a reutilizacao entre protocolos nao e detectada.
