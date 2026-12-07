# Runbook - Canario diario da frota

O canario da nuvem (HF-27-10: repositorio `darkfac-canary`, servico `darkfac-canary`, `core/line/canary.py`,
`core/line/dogfood.py`) foi aposentado junto com a esteira da nuvem (o app do Dokploy foi removido em 07/12/2026): ele ficou verde enquanto a frota estava
parada. A prova de entrega e o canario da frota (`core/line/fleet_canary.py`).

## Como funciona

- A partir das 06:00 de Brasilia, o gancho diario do despachante (`core/line/fleet_dispatcher.py`) cria um
  ticket fixo no produto ficticio `pilot-hello` (`Canario da frota <dia>: registrar o dia em CANARY.md`, tag
  `fleet-canary`, sem tag `channel:`; fora da prova da V0).
- O ticket passa pela fila canonica e por `run_ticket.py`: plano, implementacao, portao, PR, merge e smoke.
- Ticket `completed` = dia verde. Sem conclusao em 8 h, o dia fica vermelho e o owner recebe um alerta
  (uma vez por dia) com o status e o hold do ticket.
- Estado: `.factory/runs/fleet_canary_state.json`. Consulta: `python -m core.line.fleet_canary`
  (imprime `green_streak` e os dias).

## Onde o streak aparece

O Hub (`/api/line/status`) e o criterio V2 da aceitacao (`core/line/acceptance.py::verify_v2`) leem o
streak desse estado; nao ha mais relatorios `.factory/reports/canary/` nem volume
`darkfac-canary-reports-v2`.

## O que fazer quando o dia fica vermelho

Ler o alerta (status e hold), abrir o log em `.factory/runs/fleet_dispatcher_logs/` e corrigir a causa da
frota (host, cota, portao). Nao ha repositorio, DNS ou compose de canario para manter.
