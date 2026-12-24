<!-- covers: core/line/quality_cycle.py, core/projects/models.py, core/line/fleet_dispatcher.py -->
# Qualidade continua: ciclo recorrente por projeto (USR-449)

Nucleo headless (`core/line/quality_cycle.py`) que decide quando uma rodada de qualidade e devida,
reivindica a rodada uma unica vez e grava o resultado no control store (tabela `quality_runs`, SQLite
local ou PostgreSQL; nenhum arquivo de estado novo). Nao tem agendador, fila nem roteador proprios: o
coordenador existente chama `run_round` e os achados seguem para a fila unica de tickets.

## Politica por projeto

`ProjectDescriptor.quality` (`QualityPolicy` em `core/projects/models.py`), com defaults tecnicos:

| Dominio | Cadencia (validade da evidencia) | Teto por rodada |
|---|---|---|
| `security` (avisos aplicaveis a dependencias) | 24 h | US$ 0 (so checagem local/gratuita) |
| `efficiency` (telemetria de custo, tempo, retries) | 24 h | US$ 0 |
| `docs` (lacunas documentais) | 168 h (semanal) | US$ 0 |

Campos: `enabled` (chave mestre), `running_lease_minutes` (60), e por dominio `enabled`,
`cadence_hours`, `max_cost_usd`, `max_retries_per_window` (2), `max_evidence_items` (200),
`max_context_chars` (24.000) e `deviation_ratio` (1,5). Os dois limites de evidencia valem antes de
qualquer contexto de modelo; as sondas iniciais sao deterministicas, registram `inference_calls: 0` e
custo zero. Resultado acima de `max_context_chars` ou de `max_cost_usd` falha fechado, limpa achados e
nao os admite na fila. Acionamento recorrente nao autoriza gasto, acesso ou objetivo novo. Desligar o
dominio (ou o ciclo) so impede novas admissoes: rodadas e tickets ja gravados permanecem.

## Quando uma rodada e devida

Decisao deterministica (`compute_due`), a partir do digest dos insumos (`inputs_digest`: sha do codigo,
hash das dependencias, regras relevantes, feed de advisories):

- `first_run`: sem evidencia anterior;
- `input_changed`: digest mudou (inclusive advisory externo novo, sem commit);
- `evidence_expired`: evidencia mais velha que a cadencia;
- `evidence_valid`: evidencia reaproveitada sem nova inferencia (o coletor nao e chamado);
- `in_progress` / `resume`: rodada `running` de outro host; com lease vencido, retoma a mesma chave;
- `retry_budget_exhausted`, `disabled`, `claimed_elsewhere`.

### Cache de evidencia

A chave da evidencia e versionada (`CACHE_KEY_VERSION`) e composta por componentes nomeados
`<componente>:<nome>`, gravados na rodada em `inputs`:

- `code:tree` (arvore do `HEAD`) e `code:worktree` (diff nao commitado + arquivos nao rastreados), para
  que edicao na arvore de trabalho invalide sem commit novo;
- `dependencies:*` (hash de `requirements*.txt`, `pyproject.toml`, lockfiles);
- `rules:*` (`AGENTS.md`, `line_routing.json`, `.importlinter`);
- `advisory:<fonte>` (identidade + timestamp do feed, via `advisory_inputs`; feed ilegivel vira
  `unavailable` e nunca casa com evidencia anterior);
- `collector:version`.

Mudanca em qualquer componente torna a rodada devida (`input_changed`) e a nova rodada registra
`invalidated_by` com os componentes alterados. Acerto de cache nao chama coletor nem modelo: o resultado
da passada traz `reuse` (`inference_calls: 0`, `inference_cost_usd: 0`, `expires_at`, `reuse_count`) e a
linha reaproveitada ganha `reuse_count`/`last_reused_at` sem alterar `finished_at` (o reuso nunca estende
a validade). Vencida a cadencia do dominio na politica do projeto, a rodada volta a ser devida
(`evidence_expired`).

`due_key` = janela da cadencia + digest. Repeticao, concorrencia e retomada caem na mesma linha
(`INSERT ... ON CONFLICT DO NOTHING`); host fora do ar por dias gera uma unica rodada de recuperacao,
sem avalanche de rodadas atrasadas.

## Resultado de cada rodada

`success_no_findings`, `success_with_findings`, `partial`, `failed`, `waiting_resource`,
`not_applicable`, com `coverage` (verificado/total), `cost_usd`, `budget_exceeded`, `deferral_reason`,
`evidence_refs`, `inference_calls`, `model_context_chars` e `findings`. Achado sem referencia
verificavel (`reference`) e rejeitado; coletor que levanta `ResourceUnavailableError` vira
`waiting_resource`, outra excecao vira `failed`.

## Sondas iniciais e referencias

As tres sondas padrao nao usam texto gerado para preencher lacunas. Fonte ausente ou insuficiente
resulta em `waiting_resource`, `not_applicable` ou `partial`, sempre sem inventar achado:

- **documentacao** reutiliza `core.harness.docs_sync`: le `<!-- covers: ... -->` do manual e confronta
  cada procedimento com arquivos cujo comportamento observado mudou no working tree. Um achado cita
  `docs/manual/<pagina>.md#<secao>` e a observacao `git:working-tree:<arquivo>`. Se a propria pagina
  mudou junto, nao ha divergencia;
- **seguranca** le o snapshot JSON configurado em `DARKFAC_QUALITY_ADVISORIES_PATH` (padrao
  `STATE_ROOT/quality/advisories.json`) e cruza IDs OSV/GHSA/CVE somente com pacotes declarados em
  `requirements.txt`/`requirements-audio.txt`. A versao vem de um pin `==` ou da distribuicao instalada.
  A referencia traz ID e fonte do advisory, `pacote==versao` e `requirements*.txt:linha`. Advisory de
  outro pacote ou fora da faixa afetada nao gera achado. Mudanca no snapshot altera `advisory:snapshot`
  da chave de evidencia mesmo sem commit;
- **eficiencia** reutiliza `core.telemetry.store.TelemetryStore` e compara a metade recente da serie com
  a metade anterior. Custo medio (`cost_usd`), tempo medio (`latency_ms`) e retries medios
  (`metadata.retry_count`) so viram achado ao atingir `deviation_ratio`; cada referencia inclui banco,
  tabela, IDs da serie, medias e limiar. Sem quatro amostras fica `not_applicable`; sem telemetria de
  retries a cobertura e `partial`. Mudancas no SQLite ou no WAL invalidam o cache pela chave
  `telemetry:model-runs*`.

## Acionamento pelo coordenador

O despachante da frota (`core/line/fleet_dispatcher.py`) chama `maybe_tick` no mesmo gancho recorrente
do sentinela, a cada ciclo (com piso de 5 min entre passadas; a decisao de "devida" fica no store). Cada
passada (`tick`) percorre os dominios habilitados do projeto `darkfac`:

- para sem admitir nada com a frota pausada (`fleet_paused`) ou o host em
  `DARKFAC_FLEET_DISABLED_HOSTS` (`host_disabled`); store indisponivel vira `unavailable:<erro>`;
- dominio com `max_cost_usd > 0` respeita o piso de cota de 15% (`quota_floor`); rodada gratuita nao
  consulta cota nem ocupa slot da frota (roda no processo do despachante);
- o digest inclui a arvore do codigo (`HEAD^{tree}`), `AGENTS.md`, `requirements*.txt`,
  `line_routing.json`, os insumos proprios do coletor (ex.: versao do feed de advisories) e a versao do
  coletor. Os coletores padrao sao `docs-sync-v1`, `advisory-applicability-v1` e
  `telemetry-regression-v2`; fonte real ausente e explicitada no resultado, nunca convertida em sucesso
  ou achado inventado.

## Achados na fila unica

`admit_findings` grava cada achado distinto como ticket da fila de demandas (`origin: agent`, tags
`quality-cycle`, `quality:<dominio>`, `qc:<chave>`), com a referencia verificavel no problema e
criterios de aceite verificaveis. Chave = projeto + dominio + alvo + referencia (`finding_key`). O
contrato do ticket tambem grava `dominio`, `evidencia` e `fingerprint`, delimita `non_goals` e fornece
o comando headless de rechecagem; por isso o `BacklogFeeder` existente o admite pelo G1 sem tratamento
especial nem uma segunda fila.

- A criacao e reivindicada em `quality_runs` (`finding:<dominio>`/chave): admissores concorrentes criam
  um unico ticket; queda entre a reivindicacao e o ticket e retomada depois do lease.
- Achado repetido atualiza o ticket existente (linha "Ultima observacao"); ticket concluido cujo achado
  volta e reaberto (`reopened`).
- Depois de a esteira normal marcar a correcao como concluida (incluindo seus portoes de revisao, CI,
  deploy e smoke), rechecagem com cobertura total que nao observa mais o achado lista o ticket em
  `rechecked_resolved` e grava `recheck_evidence` com ticket, rodada, digest, referencias e instante.
  Cobertura ausente ou parcial nunca fecha achado. Se uma rodada posterior volta a observar o mesmo
  fingerprint, o ticket e reaberto como `planned` e conserva o historico de entrega anterior.
- Desligar o dominio no projeto impede a coleta e qualquer nova admissao, mas nao apaga rodadas nem
  tickets existentes; esses tickets continuam sendo consumidos normalmente pelo `BacklogFeeder`.
- Fila indisponivel marca a rodada `failed` (`admission_error:<erro>`) e ela e repetida na janela, sem
  perder o achado.

## CLI

```powershell
Set-Location C:\dev\DarkFac; python -m core.line.quality_cycle status --project darkfac
Set-Location C:\dev\DarkFac; python -m core.line.quality_cycle due --project darkfac --domain docs --digest <sha>
Set-Location C:\dev\DarkFac; python -m core.line.quality_cycle tick --project darkfac
```

## Sonda de eficiencia (`telemetry-regression-v2`)

- **Janela**: quando `max_context_chars` ou `max_evidence_items` trunca a serie, ficam as execucoes mais recentes, em ordem cronologica; a rodada segue `partial` com `evidence_context_limit`.
- **Tempo**: mediana de `latency_ms / output_tokens` em cada metade da janela, so com execucoes concluidas (`success`) e `output_tokens > 0`. Timeouts e falhas sem tokens nao geram achado; `evidence_refs` informa quantas foram excluidas em cada metade (`latency_excluded_failures baseline=N recent=M`).
- **Cobertura**: com menos de 2 execucoes elegiveis em alguma metade, o tempo nao conta como verificado e o motivo inclui `latency_telemetry_missing`. `retry_telemetry_missing` aparece somente quando faltam retries.
- **Custo e retries**: continuam calculados sobre todas as execucoes da janela.
- **Rechecagem USR-595** (somente leitura, 42 IDs em `.factory/telemetry.db`): media de `latency_ms` das execucoes concluidas em 1,46x a base (< 1,5x) e nenhum achado na nova metrica (1,03x). A media com falhas incluidas segue em 1,85x por ser historico imutavel.

- **Chave de dedup**: `QualityFinding.dedup_ref` (opcional) substitui a referencia na chave `projeto|dominio|alvo|referencia`. Sem ele a chave e identica a anterior (documentacao e seguranca nao mudam). A sonda de eficiencia usa `efficiency:<rotulo>:<metrica>`, sem IDs de serie nem valores; o mesmo desvio em janelas diferentes atualiza (ou reabre, se concluido) um unico ticket, e custo e tempo seguem em tickets separados. A referencia completa com os IDs da serie fica no problema do ticket.
- **Rechecagem USR-596** (somente leitura, `.factory/telemetry.db`): o achado nasceu da sonda v1 (mediana de `latency_ms` bruta, 4,877e+05 -> 1,064e+06), emitido antes do merge da v2 (#1025). A sonda v2 sobre a mesma origem retorna zero achados (`partial`, `evidence_context_limit,retry_telemetry_missing`; 0 excluidas por falha), pois a latencia bruta cresce com o tamanho da saida, nao com ms por token. Teste de regressao: `test_efficiency_probe_longer_outputs_do_not_count_as_latency_regression`.
