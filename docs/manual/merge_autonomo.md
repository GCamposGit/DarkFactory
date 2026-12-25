<!-- covers: core/git/app_token.py, core/git/autonomy.py -->
# Merge autonomo com GitHub App (USR-343)

Antes de preparar o commit, a autonomia Git confirma que a pasta recebida é a raiz
da worktree. Uma pasta sem checkout não pode incluir mudanças do repositório pai.

A fabrica faz push e merge com um token de curta duracao de uma GitHub App, sem a conta admin do owner.

## Variaveis (somente no processo executor da entrega, nunca no ambiente dos agentes de codigo)

| Variavel | Valor |
| --- | --- |
| `GH_APP_ID` | ID numerico da App (pagina da App, "App ID") |
| `GH_APP_INSTALLATION_ID` | numero final da URL de instalacao em Settings > Applications > Installed GitHub Apps |
| `GH_APP_PRIVATE_KEY` | conteudo do `.pem` gerado em "Generate a private key" (aceita `\n` literal) |

## Passo a passo (owner, uma vez)

1. GitHub > Settings > Developer settings > GitHub Apps > New GitHub App.
2. Nome `darkfac-factory`; Homepage qualquer URL; desmarque Webhook > Active.
3. Repository permissions: Contents = Read and write; Pull requests = Read and write; Metadata = Read-only.
4. "Where can this app be installed" = Only on this account. Create GitHub App.
5. Em "Private keys", clique Generate a private key e guarde o `.pem`.
6. Install App > escolha apenas o repositorio DarkFac.
7. Cadastre as tres variaveis no cofre de segredos da fabrica (processo executor).

## Comportamento

- `core/git/app_token.py` assina um JWT RS256 (9 min), troca por um token de instalacao restrito a
  `contents:write` e `pull_requests:write` e o guarda em cache ate 5 min antes de expirar.
- `core/git/autonomy.py` injeta o token como `GH_TOKEN` somente nos subprocessos `git push` e
  `gh pr create|merge`. Sem as tres variaveis (ou se a troca falhar) vale a autenticacao atual do `gh`.
- O padrao `^GH_APP_` em `.factory/config/agent_env_policy.json` mantem as variaveis fora dos agentes.
- Para o merge sem `--admin`, o ruleset do `main` deve listar a App como bypass actor (ou exigir apenas os checks).
- Repo de produto sem `user.name`/`user.email` (local ou global): `commit_ticket` commita como `DarkFac <darkfac@localhost>` via `git -c`; identidade configurada nunca é sobrescrita (USR-570). A varredura de segredos só acusa `private_key_block` quando o cabeçalho PEM é seguido de corpo base64; cabeçalho montado para fixture de sanitização passa (USR-571).
- `commit_ticket` em `core/git/autonomy.py` publica so a mudanca de produto e deixa o scratch de harness fora do commit, mesmo sem regra de ignore e mesmo com o scratch ja no indice (USR-429). `is_delivery_scratch` so e verdadeiro para o caminho relativo `.tmp` ou para o prefixo `.tmp/`; a barra invertida conta como separador. Caminho absoluto, `src/.tmp`, `.tmpfile` e qualquer segmento `..` ficam de fora: `src/.tmp/keep.txt` entra no commit. O scratch nao entra no stage; se ja estava no indice, `git update-index --force-remove` tira-o de la, o arquivo continua no disco com os mesmos bytes e `git ls-files -- .tmp` fica vazio. Se a unica sujeira e esse scratch, `commit_ticket` devolve o HEAD atual e nao cria commit. Um caminho ignorado fora de `.tmp` que tenha sido adicionado com `git add -f` continua recusado. Uma deleção já estagiada de um caminho ignorado, com o arquivo ainda no disco, entra no commit: `git add` recusa esse caminho, então `commit_ticket` não o repassa ao add e mantém a saída do índice. `commit` e `commit_paths` em `core/line/workspace.py` reutilizam `is_delivery_scratch`, `without_delivery_scratch` e `apply_drop_delivery_scratch`: com produto e scratch, staged ou nao e sem ignore, gravam so o produto; se a unica mudanca e o scratch, `commit` devolve o HEAD; `commit_paths` pedido so com scratch devolve `None`. Nos dois casos os bytes ficam no disco e o indice fica sem `.tmp`.

## Entrega da branch (USR-385)

`GitAutonomyManager.deliver_branch` continua o contrato publico: commit, push, abertura de PR, merge squash e limpeza. `merge=False` abre o PR e retem merge e limpeza (aceite comercial). USR-385 partiu essa sequencia; o `DeliveryReport` (ok, action, pr_url, branch, message) permanece o mesmo.

1. `_prepare_delivery` valida o tipo e garante a branch `ticket/<id>` quando o trabalho esta em `main`, `HEAD` ou detached. `queue` so aceita arquivos de ledger e commita se a arvore esta suja. `implementation` recusa diff so de ledger e registra a conclusao. `registry` recusa arquivo fora da allowlist de modelos e commita sem mexer no ledger de demandas.
2. `_synchronize_delivery` faz fetch de `origin`, recusa colisao de ledger, alinha a base local quando ela ja esta contida na branch e sincroniza com `origin/<base>`. Branch sem commit alem da base devolve `no_changes` (e limpa se `merge` esta ligado). Depois do sync, o diff volta a ser conferido contra o contrato do tipo.
3. `_open_delivery_pr` faz push (`--force-with-lease`; `--force` so para atualizar a head de um PR de fila ja aberto com o mesmo titulo) e cria ou reaproveita o PR. Ajusta titulo e label (`queue`, `implementation` ou `registry`). Implementacao tambem registra o catalogo.
4. Com `merge` ligado, `_deliver` so chama `gh pr merge --squash --delete-branch` depois do portao de CI no head exato. Qualquer check em `fail` bloqueia o merge, incluindo `ledger-fast` e `pr-validation`; o caminho leve de ledger nao ignora os checks. Se nao houver workflow configurado, a ausencia de checks so e aceita depois da janela de tolerancia. Se o ruleset bloquear, o portao roda de novo e ha uma segunda tentativa de merge. Se o PR nao estiver mergeable, a branch e reaplicada em `origin/<base>` e o portao roda de novo, ate 3 vezes. O SHA do merge precisa aparecer em `origin/<base>` antes da limpeza da branch. Quando o portao local deixou o veredito para o CI (`required_ci_check`, ver `portao.md`), o job `pr-tests` precisa ter passado: pulado, ausente ou "sem checks" nao libera o merge.

### PR em rascunho na adocao (USR-545)

Quando a entrega reaproveita um PR que esta em rascunho, `core/git/autonomy.py` o promove com
`gh pr ready` somente depois do portao de CI e antes do `gh pr merge`. O estado vem de
`gh pr view --json isDraft`. Se a leitura falhar, devolver JSON invalido ou nao trouxer um
`isDraft` booleano, ou se `gh pr ready` falhar, a entrega devolve `error`, nao tenta o merge e
mantem PR e branch abertos. A mensagem do relatorio registra a promocao quando ela ocorre.

## Limpeza de worktree ao concluir (USR-500)

Depois do merge, `deliver_branch` tenta remover a worktree secundaria e a branch local pelo
fluxo seguro de `ticket_workspace.cleanup`. O mesmo fluxo e usado para uma entrega `no_changes`
quando `merge=True`. `DeliveryReport.worktree_cleanup_attempted` informa se essa tentativa
ocorreu; `cleaned` informa se a limpeza da entrega terminou com sucesso. Em `complete_ticket`,
os caminhos de conclusao que ainda nao tentaram a remocao chamam
`cleanup_terminal_ticket_worktree` depois das provas de entrega. Bloqueios preservam a
worktree e geram registro em `.factory/runs/cleanup_pending/`; esses registros ficam fora
da classificação de órfãos e não são retentados pela varredura diária.

## Ledger de acoes do owner

`core/owner_actions/store.py` trata leituras de forma tolerante para manter a fila disponivel, mas toda mutacao valida o documento completo antes de gravar. Cada item precisa obedecer ao contrato de `OwnerAction` (incluindo `kind=action|decision`), e IDs duplicados, envelopes invalidos ou linhas malformadas fazem a escrita falhar sem substituir o arquivo. Assim, um item legado invalido como `OA-071` com `kind=approval` nao pode ser propagado por uma nova gravacao. As mesmas validacoes se aplicam ao ledger de controle e ao overlay de resolucoes.

`complete_ticket` entrega a branch com `auto_push` e fecha o ticket após confirmar o merge. A sequência interna:

1. `DemandsStore.canonical_ticket` resolve o registro sem gravar: a linha do `demands.json` da worktree ou, se esse id nao estiver no arquivo, a fila do control store. Nao depende do ledger compartilhado do checkout. Id ausente nos dois lados devolve `TicketCompletionReport` com `ok=false` e `cause=ticket_absent`, sem criar linha e sem commit.
2. `_inspect_completion_changes` exige, contra `origin/main`, algum arquivo alem de `.factory/demands/demands.json`. Branch so de ledger continua `no_changes` e nao fecha o ticket.
3. `_commit_completion` e `_record_completion` materializam o mesmo ID da fila, se necessário, e gravam `candidate:<SHA>` como evidência provisória. Em projetos externos (`project_id != "darkfac"`), `_record_completion` commita diretamente sem criar ou alterar `.factory/demands/demands.json` no repositório do cliente. O status continua aberto. Sem `auto_commit`, o fluxo recusa concluir.
4. `_deliver_completion` chama `deliver_branch`. Projetos com `requires_commercial_acceptance` recebem o status de espera após a abertura do PR. Sem `gh` autenticado, o fluxo preserva o candidato e registra a falha de entrega.
5. `_verify_live_completion` roda so com `is_live_deploy` (USR-420). O SHA fica fixo e `node_sync.verify` recebe esse `expected_sha`. Host `excluded` nao conta como convergido; VPS excluida deixa `ok` falso. Falha reabre o ticket e abre um defeito `planned`.

6. A conclusão exige um recibo de merge com SHA e, quando aplicável, a verificação em produção. O registro canônico recebe `completed` e `<SHA>:merged`, com a evidência de produção quando disponível. Uma nova tentativa preserva uma conclusão já comprovada.

Bloqueio pela politica da branch (USR-475): com a branch atras do `origin/main` a entrega roda `gh pr update-branch`, reespera o CI e tenta o merge mais uma vez; se continuar bloqueado devolve a acao `merge_blocked`.
`check-main --open-ticket` mantém no máximo um ticket aberto com título `CI vermelho no ...`: se já existe (outro sha ou mesmo sha), ele é atualizado com o sha e os jobs atuais em vez de abrir outro; só tickets `completed` ou `cancelled` liberam um novo. Com o main verde de novo (flake que passou ao re-rodar), o ticket aberto é cancelado e o run em voo recebe pedido de cancelamento, a menos que a correção dele (commit `[ID]`) já esteja em `origin/main`; antes disso a frota gastava um run num main verde (USR-590, 07/12).

### Recuperacao de conflitos de rebase pequenos (USR-548)

Quando o rebase de entrega conflita, `run_ticket.py` tenta reaplicar por `cherry-pick` os commits da branch do ticket sobre a nova base se o candidato tiver um ou dois commits desde o ancestral comum. O caminho e limitado aos arquivos do diff do ticket e recusa arquivos protegidos ou do ledger. Se o cherry-pick tambem conflitar, o agente recebe apenas esses caminhos como escopo e a automacao valida o resultado antes de continuar. Sem rota ou se a resolucao falhar, o candidato original e restaurado e o conflito permanece em hold com os arquivos identificados; tickets com mais de dois commits continuam pelo fluxo de recuperacao existente.

O fast-forward do checkout compartilhado depois do merge (`_cleanup`) é adiado enquanto houver `run_ticket.py` de outro ticket da frota em voo (EC-02); o run do próprio ticket não bloqueia.

O commit de implementacao (`commit_ticket`) acrescenta o trailer `Docs-Unchanged` automatico para ajuste interno sem mudanca de flag, rota ou contrato do owner (detalhes em [docs_sync.md](docs_sync.md)).
