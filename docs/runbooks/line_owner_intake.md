# Runbook - Demanda do Owner entrando na fila canonica

Uma demanda do Owner (Telegram, DarkHub ou chat) vira um ticket e entra na fila canonica
(`core/line/owner_intake.py::submit_owner_demand`). Nada e empurrado para uma esteira na nuvem: a esteira
da nuvem (coordenador, worker e canario da VPS) foi aposentada. A execucao e da frota:
`python C:\dev\DarkFac\run_ticket.py <TICKET_ID>` e o despachante (`core/line/fleet_dispatcher.py`).

## 1. Como disparar

| Acao | Como |
|---|---|
| Demanda nova por texto ou voz | No Telegram (`@darkfac_ops_bot`), mande `/demand <descricao>` (ou uma nota de voz). Cria o ticket `USR-NN` com a tag `channel:telegram` e o registra na fila canonica. |
| Demanda de outro projeto | Prefixo do projeto na mensagem do `/demand` (roteamento por `core.demands`), por exemplo `PH-..` no produto ficticio. |
| Pelo chat do coordenador | `submit_owner_demand(..., source="chat")` ou `python C:\dev\DarkFac\run_ticket.py --create --queue-only ...`. |

Os comandos `/linha` e `POST /api/demands/tickets/<id>/line` e o endpoint `POST /api/demands/intake`
foram removidos, assim como `DARKFAC_LINE_AUTOSUBMIT`. O Grill da frota e local (`run_ticket.py`).

## 2. Configuracao

No Dokploy, compose do DarkHub, aba **Environment**: `DARKHUB_LINE_DATABASE_URL` (ou
`DARKFAC_HF02_DATABASE_URL`) aponta para o Postgres da fila canonica; a role precisa de INSERT.
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_AUTHORIZED_USERS`, `TELEGRAM_AUTHORIZED_CHATS` e
`TELEGRAM_WEBHOOK_SECRET` sao os do webhook do Hub.

## 3. Bots do Telegram

| Bot | Papel |
|---|---|
| `@darkfac_bot` (Owner, `TELEGRAM_OWNER_BOT_TOKEN`) | Somente ALERTAS (falha do canario da frota, pedidos de acao humana). Nao trata comandos nem demandas. |
| `@darkfac_ops_bot` (Orchestrator, `TELEGRAM_OPS_BOT_TOKEN`) | `/demand`, voz, `/grill`, `/approve`, `/cancelar` e os botoes inline de Grill (`cb:grill:<ticket>:<opcao>`). |

Rotas do Hub: `POST /api/webhooks/telegram/ops` e `POST /api/webhooks/telegram/owner`.
Os botoes `cb:grill:<run>#...` e `cb:accept:<run>` da esteira da nuvem nao existem mais.
