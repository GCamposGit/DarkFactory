"""Canario diario da frota (owner, 29/11/2026).

Uma vez por dia, a partir das 06:00 de Brasilia, o despachante cria um ticket pequeno e fixo
no produto ficticio ``pilot-hello``. O ticket entra pela mesma fila e pelo mesmo
``run_ticket.py`` de toda demanda: plano, implementacao, portao, PR, merge e smoke. O canario
antigo (``core/line/canary.py``) roda na nuvem por outro caminho e ficou verde enquanto a
frota do Notebook estava quebrada; este mede o caminho que entrega de verdade.

O ticket nao leva tag ``channel:``: fica fora da prova da V0 e nao quebra a sequencia.
Quando o ticket conclui, o dia fica verde. Se nao concluir em ``DEADLINE``, o owner recebe
um alerta, uma vez por dia, com o status e o hold do ticket.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.paths import state_root

logger = logging.getLogger(__name__)

PROJECT_ID = "pilot-hello"
TAG = "fleet-canary"
START_HOUR = 6
DEADLINE = timedelta(hours=8)
_DONE = frozenset({"completed"})


def _tz() -> Any:
    from core.notifications.daily_digest import _tz as digest_tz

    return digest_tz()


def _state_path() -> Path:
    return state_root() / "runs" / "fleet_canary_state.json"


def demand_text(day: str) -> tuple[str, str]:
    """(title, problem) deterministic per day."""
    title = f"Canario da frota {day}: registrar o dia em CANARY.md"
    problem = (
        f"pilot-hello (canario diario da frota, {day}): acrescente a linha `- {day}` ao final de "
        "CANARY.md na raiz do repositorio. Se o arquivo nao existir, crie-o com o titulo "
        "`# Canario da frota` e a linha. Criterios de aceite: (1) so CANARY.md muda; "
        "(2) os testes existentes continuam passando; (3) nenhuma dependencia nova."
    )
    return title, problem


def _read_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"days": {}}
    return data if isinstance(data.get("days"), dict) else {"days": {}}


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def default_create(day: str) -> str:
    """Create the canary ticket in the ledger and the control-store queue; returns its id."""
    from core.demands.models import DemandInput
    from core.demands.service import DemandsService
    from core.line.owner_intake import _register_in_canonical_queue

    title, problem = demand_text(day)
    ticket = DemandsService().create_ticket_from_input(
        DemandInput(title=title, problem_statement=problem, project_id=PROJECT_ID, extra_tags=[TAG]),
        force_heuristic=True,
    )
    if not _register_in_canonical_queue(ticket, "fleet-canary"):
        logger.warning("canario %s criado sem registro na fila do control store", ticket.id)
    return ticket.id


def default_status(ticket_id: str) -> tuple[str, str]:
    """(status, hold cause or '') of ``ticket_id``; control store first, then the ledger."""
    ticket = None
    try:
        from core.demands import queue_store

        ticket = queue_store.get_ticket(ticket_id)
    except Exception:
        logger.warning("canario: control store indisponivel ao ler %s", ticket_id, exc_info=True)
    if ticket is None:
        from core.demands.store import DemandsStore

        ticket = DemandsStore().get_ticket(ticket_id)
    status = ticket.status.value if ticket is not None else "desconhecido"
    hold = ""
    try:
        from core.line.admission_store import AdmissionStore

        hold = next((str(h.get("cause") or "") for h in AdmissionStore(state_root() / "admission.sqlite3").ticket_holds()
                     if h.get("ticket_id") == ticket_id), "")
    except Exception:
        logger.warning("canario: holds indisponiveis", exc_info=True)
    return status, hold


def dispatcher_reason(path: Path | None = None) -> str:
    """Why the dispatcher's last cycle admitted nothing, read from its state file ('' if unknown)."""
    try:
        cycle = json.loads((path or state_root() / "runs" / "fleet_dispatcher_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if cycle.get("paused"):
        return "despachante em pausa operacional"
    if cycle.get("mode") == "resume_only":
        return "despachante em modo so-retomada"
    if cycle.get("delivery_wait"):
        return "despachante esperando o deploy de uma entrega anterior"
    blocked = cycle.get("blocked_causes") or {}
    return ("bloqueios: " + ", ".join(sorted(blocked))) if blocked else ""


def default_alert(day: str, ticket_id: str, status: str, hold: str) -> bool:
    from core.notifications.models import AlertCategory, AlertSeverity
    from core.notifications.service import NotificationService

    reason = dispatcher_reason()
    message = (
        f"O canario da frota de {day} ({ticket_id}, produto {PROJECT_ID}) nao foi entregue em "
        f"{int(DEADLINE.total_seconds() // 3600)} h.\n"
        f"Status: {status}" + (f"; hold: {hold}" if hold else "") + ".\n"
        + (f"Ultimo ciclo: {reason}.\n" if reason else "")
        + "A fabrica nao esta entregando sozinha: veja o log em .factory/runs/fleet_dispatcher_logs/."
    )
    return NotificationService(cooldown_minutes=60).notify(
        category=AlertCategory.SYSTEM_HEALTH,
        severity=AlertSeverity.CRITICAL,
        title="Canario da frota falhou",
        message=message,
        details={"ticket_id": ticket_id, "status": status, "hold": hold, "day": day, "dispatcher": reason},
    ) is not None


def tick(
    now: datetime | None = None,
    *,
    state_path: Path | None = None,
    create: Callable[[str], str] = default_create,
    status: Callable[[str], tuple[str, str]] = default_status,
    alert: Callable[[str, str, str, str], bool] = default_alert,
) -> dict[str, Any]:
    """Despachante: cria o canario do dia e julga os anteriores. Nunca levanta excecao."""
    try:
        return _tick(now or datetime.now(timezone.utc), state_path or _state_path(), create, status, alert)
    except Exception:
        logger.exception("canario da frota falhou")
        return {}


def _tick(now: datetime, path: Path, create: Callable[[str], str],
          status: Callable[[str], tuple[str, str]], alert: Callable[[str, str, str, str], bool]) -> dict[str, Any]:
    state = _read_state(path)
    days: dict[str, dict[str, Any]] = state["days"]
    local = now.astimezone(_tz())
    today = local.strftime("%Y-%m-%d")
    changed = False
    if today not in days and local.hour >= START_HOUR:
        ticket_id = create(today)
        days[today] = {"ticket_id": ticket_id, "created_at": now.isoformat(), "result": None}
        logger.info("canario da frota %s criado: %s", today, ticket_id)
        changed = True
    for day, row in sorted(days.items()):
        if row.get("result"):
            continue
        current, hold = status(str(row["ticket_id"]))
        if current in _DONE:
            row.update(result="green", judged_at=now.isoformat())
            logger.info("canario da frota %s verde (%s)", day, row["ticket_id"])
            changed = True
            continue
        created = datetime.fromisoformat(str(row["created_at"]))
        if now - created >= DEADLINE:
            row.update(result="red", status=current, hold=hold, judged_at=now.isoformat(),
                       alerted=alert(day, str(row["ticket_id"]), current, hold))
            logger.warning("canario da frota %s vermelho (%s): status=%s hold=%s",
                           day, row["ticket_id"], current, hold or "-")
            changed = True
    if changed:
        _write_state(path, state)
    return state


_TITLE_DAY = re.compile(r"Canario da frota (\d{4}-\d{2}-\d{2})")


def state_from_queue(tickets: list[Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Canary days rebuilt from the canonical queue (readable by the Hub on the VPS).

    The state file lives on the host that runs the dispatcher; the queue is shared. A day is green
    when its ticket completed, red after ``DEADLINE`` without completing, pending otherwise.
    """
    if tickets is None:
        from core.demands import queue_store

        tickets = queue_store.list_queue_tickets()
    moment = now or datetime.now(timezone.utc)
    days: dict[str, dict[str, Any]] = {}
    for ticket in tickets:
        match = _TITLE_DAY.search(str(getattr(ticket, "title", "")))
        if TAG not in (getattr(ticket, "tags", None) or []) or match is None:
            continue
        status = getattr(getattr(ticket, "status", None), "value", str(getattr(ticket, "status", "")))
        created = getattr(ticket, "created_at", None)
        if status in _DONE:
            result: str | None = "green"
        elif isinstance(created, datetime) and moment - created >= DEADLINE:
            result = "red"
        else:
            result = None
        day = match.group(1)
        if days.get(day, {}).get("result") != "green":
            days[day] = {"ticket_id": ticket.id, "result": result}
    return {"days": days}


def current_state() -> dict[str, Any]:
    """Queue-derived state when the queue has canary tickets, else the local state file."""
    queued = state_from_queue()
    return queued if queued["days"] else _read_state(_state_path())


def green_streak(state: dict[str, Any]) -> int:
    """Dias verdes seguidos, do mais recente para tras (dia pendente nao conta nem quebra)."""
    streak = 0
    for _day, row in sorted(state.get("days", {}).items(), reverse=True):
        result = row.get("result")
        if result is None:
            continue
        if result != "green":
            break
        streak += 1
    return streak


def main() -> int:
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    state = _read_state(_state_path())
    print(json.dumps({"green_streak": green_streak(state), "days": state["days"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
