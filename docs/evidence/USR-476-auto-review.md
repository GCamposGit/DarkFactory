# Evidência do incidente de autorização do Auto-review (USR-476)

## Fatos documentados

- **Fonte disponível:** registro da demanda `.factory/demands/demands.json`, item `USR-476`, `created_at=2026-11-05T22:07:01.586040Z` (2026-11-05 UTC). Essa é a data do registro consultado; o timestamp original da resposta do revisor não foi incluído no registro.
- **Negativa, literalmente como consta na fonte disponível:** “Revisor externo negou dispatcher14tickets por falta de autorizacao explicita apesar de AGENTS6 e pedido de estabilizacao.” Essa frase é a síntese literal registrada no campo `problem_statement` da demanda, não uma transcrição do texto bruto do revisor.
- **Pergunta posterior:** o mesmo `problem_statement` registra literalmente “depois da negativa o agente foi obrigado pelo harness a perguntar.” A demanda não fornece o texto da pergunta nem seu timestamp.
- **Estado de configuração registrado:** o mesmo campo registra literalmente “Config Codex trusted paraDarkFac mas sem auto_review.extra_policy.” O registro descreve ausência da chave adicional naquele momento; não é uma leitura contemporânea do `config.toml`.

## Inferências, não fatos comprovados

- **Contexto compacto do revisor:** inferido da descrição “Contexto compacto do revisor e fronteira externa” no `problem_statement`; não há log do prompt ou do payload do revisor anexado para confirmar como o contexto foi truncado.
- **Fronteira externa:** inferida do rótulo “Revisor externo” na demanda; não há registro técnico da identidade do revisor ou da requisição original nesta evidência.

## Limite da evidência

A worktree e o registro consultados não contêm a mensagem bruta de negativa nem a pergunta posterior. Por isso esta evidência preserva literalmente a formulação disponível na demanda e identifica sua natureza de resumo, sem inventar ou reconstruir uma citação do revisor. Para registrar a negativa exata observada, é necessário anexar o log original com origem e timestamp.