"""Development queue in the control store (USR-343 S4a).

The control store (Postgres when ``DARKFAC_HF02_DATABASE_URL`` is set, else the local SQLite
``control.db``) is the source of truth for tickets registered by ``run_ticket.py --create --queue-only``
and the Telegram intake. No ``ticket/queue-*`` worktree or PR is involved. Readers merge these rows with
``.factory/demands/demands.json`` (fallback and history).
"""

from __future__ import annotations

import functools
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.demands.models import UserTicket

logger = logging.getLogger("darkfac.demands.queue_store")

class ControlStoreUnavailableError(RuntimeError):
    """The control store is configured but could not be read (distinct from an absent ticket)."""


_TERMINAL = frozenset({"completed", "cancelled", "canceled"})


@functools.lru_cache(maxsize=4)
def _store(database_url: str, db_path: str):  # noqa: ANN202 - ControlStore, imported lazily
    from core.line.store_selection import default_control_store

    return default_control_store(sqlite_db_path=db_path or None)


def control_store():  # noqa: ANN201
    from core.paths import state_root

    return _store(os.environ.get("DARKFAC_HF02_DATABASE_URL", ""), str(state_root() / "control.db"))


def register_ticket(ticket: UserTicket, *, source: str | None = None) -> UserTicket:
    """Upsert ``ticket`` in the control store (``source`` = intake channel, informational). Raises when the store is unavailable."""
    if source:
        logger.debug("Registering %s in the control store (source=%s)", ticket.id, source)
    payload = ticket.model_dump(mode="json")
    control_store().upsert_ticket(
        ticket.project_id, ticket.id, str(payload.get("status") or "planned"), payload, datetime.now(UTC)
    )
    return ticket


def list_queue_tickets(*, strict: bool = False) -> list[UserTicket]:
    """Tickets held by the control store; ``[]`` when it does not exist yet.

    An unreachable store yields ``[]`` (readers fall back to demands.json) unless ``strict``, which
    raises ``ControlStoreUnavailableError`` so an API never serves a file snapshot as the queue.
    """
    from core.paths import state_root

    if not os.environ.get("DARKFAC_HF02_DATABASE_URL") and not (state_root() / "control.db").exists():
        return []
    try:
        rows = control_store().list_tickets()
    except Exception as exc:  # noqa: BLE001 - readers fall back to demands.json
        if strict:
            raise ControlStoreUnavailableError(f"control store unavailable listing tickets: {exc}") from exc
        logger.warning("Control store unavailable for the ticket queue (%s); using demands.json", exc)
        return []
    tickets: list[UserTicket] = []
    for raw in rows:
        try:
            tickets.append(UserTicket.model_validate(raw))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Skipping corrupted control-store ticket row: %s", exc)
    return tickets


def get_ticket(ticket_id: str) -> UserTicket | None:
    """Return the control-store ``UserTicket`` for ``ticket_id`` (single-row lookup).

    ``None`` when the id is absent or the store does not exist yet; does not create the store.
    Raises ``ControlStoreUnavailableError`` when the store is configured but the read fails, so
    callers never mistake an outage for an absent ticket.
    """
    from core.paths import state_root

    if not ticket_id:
        return None
    if not os.environ.get("DARKFAC_HF02_DATABASE_URL") and not (state_root() / "control.db").exists():
        return None
    try:
        raw = control_store().get_ticket(ticket_id)
    except Exception as exc:  # noqa: BLE001
        raise ControlStoreUnavailableError(f"control store unavailable reading {ticket_id}: {exc}") from exc
    if raw is None:
        return None
    try:
        return UserTicket.model_validate(raw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Corrupted control-store ticket row for %s: %s", ticket_id, exc)
        return None


def is_terminal_ticket(ticket: UserTicket) -> bool:
    """True when the ledger row is closed (``completed`` / ``cancelled``)."""
    return str(getattr(ticket.status, "value", ticket.status)) in _TERMINAL


def is_default_ledger(path: Path) -> bool:
    from core.paths import project_root

    try:
        return path.resolve() == (project_root() / ".factory" / "demands" / "demands.json").resolve()
    except OSError:
        return False


def resolve_queue[T: (UserTicket, dict[str, Any])](history: list[T], active: list[T]) -> list[T]:
    """One precedence rule for the launcher, API and fleet, including legacy rows."""
    def key(item: T) -> str:
        return item.id if isinstance(item, UserTicket) else str(item.get("id"))

    merged = {key(item): item for item in history}
    for item in active:
        current = merged.get(key(item))
        if current is not None:
            terminal = (is_terminal_ticket(current) if isinstance(current, UserTicket)
                        else current.get("status") in _TERMINAL)
            if terminal:
                continue
        merged[key(item)] = item
    return list(merged.values())


def merge_tickets(file_rows: list[UserTicket], control_rows: list[UserTicket]) -> list[UserTicket]:
    return sorted(resolve_queue(file_rows, control_rows), key=lambda t: t.id)
