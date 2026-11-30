# Alimentador de backlog (USR-304, absorve USR-221)

O ciclo periodico do alimentador (`core/line/feeder_cycle.py`, que rodava dentro do coordenador da
nuvem) foi aposentado junto com a esteira da nuvem. Quem admite tickets e a frota
(`core/line/fleet_dispatcher.py` + `run_ticket.py`), a partir da fila canonica.

O que permanece: `core/line/backlog_feeder.py` (`BacklogFeeder.list_candidates`) segue como leitura de
candidatos elegiveis (projeto registrado, G1, dependencias, tentativas) usada por `core/ops/coordination.py`
para o briefing do coordenador. Nao ha mais log `feeder_cycle`, nem as variaveis `DARKFAC_FEEDER_*`.
O piso de cota de 15% e aplicado pelo roteador (`core.line.routing.pick`) e pelo preflight do express lane
(`core/line/express_lane.py::default_quota_gate`).
