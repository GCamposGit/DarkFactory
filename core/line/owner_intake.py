"""Owner demands (Telegram, DarkHub) into the canonical queue, plus read access to the line store.

`submit_owner_demand` registers an owner demand in the canonical ticket queue that the fleet
(`run_ticket.py` + `core.line.fleet_dispatcher`) consumes. The cloud intake that pushed a ticket
into the Postgres job board (`submit_ticket_to_line`) and cancelled cloud runs was retired with the
cloud execution path. `open_line_store` and `run_state` remain as read access for Hub views,
acceptance checks and the coordinator briefing.

Environment: `DARKHUB_LINE_DATABASE_URL` / `DARKFAC_HF02_DATABASE_URL` /
`DARKHUB_CONTROL_DATABASE_URL` (first one set wins) select the control store;
`DARKFAC_LINE_INTAKE_PROJECTS` lists the projects the owner may submit to (default `darkfac`).
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel

from core.demands.models import UserTicket
from core.workflow.control_contracts import StoreUnavailableError
from core.workflow.control_store import ControlStore

logger = logging.getLogger(__name__)

OWNER_CHANNEL = "owner"
DATABASE_URL_ENVS: tuple[str, ...] = (
    "DARKHUB_LINE_DATABASE_URL",
    "DARKFAC_HF02_DATABASE_URL",
    "DARKHUB_CONTROL_DATABASE_URL",
)
PROJECTS_ENV = "DARKFAC_LINE_INTAKE_PROJECTS"
DEFAULT_PROJECTS = "darkfac"
MAX_ATTEMPTS_ENV = "DARKFAC_LINE_MAX_TICKET_ATTEMPTS"
DEFAULT_MAX_TICKET_ATTEMPTS = 10






def line_database_url() -> str | None:
    for name in DATABASE_URL_ENVS:
        value = os.environ.get(name, "").strip()
        if value and not value.startswith("mock"):
            return value
    return None


def allowed_projects() -> frozenset[str]:
    raw = os.environ.get(PROJECTS_ENV, "").strip() or DEFAULT_PROJECTS
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def open_line_store(fallback: ControlStore | None = None, *, url: str | None = None) -> ControlStore:
    """The control store the line's workers read.

    Postgres when a line database URL is configured (raising `StoreUnavailableError`
    if it cannot be reached, never the silent in-memory mock); otherwise `fallback`
    (e.g. the Hub's local SQLite store) or the canary's `default_control_store()`.
    """
    url = url or line_database_url()
    if url:
        from core.orchestrator.adapters.control_postgres import PostgresControlStore
        from core.workflow.control_contracts import RuntimeOwner

        store = PostgresControlStore(
            database_url=url,
            runtime_owner=RuntimeOwner.CLOUD_DBOS_POSTGRES.value,
            lease_duration_sec=300,
        )
        if getattr(store, "mock_mode", False):
            raise StoreUnavailableError(
                "Line Postgres control store is unreachable (would have used an in-memory mock "
                "no worker reads); demand NOT submitted"
            )
        return store
    if fallback is not None:
        return fallback
    from core.line.store_selection import default_control_store

    return default_control_store()


def ticket_external_id(ticket_id: str, attempt: int = 1) -> str:
    """`ticket:<id>` for attempt 1 (the historical id, unchanged), `ticket:<id>:a<n>` after."""
    if attempt <= 1:
        return f"ticket:{ticket_id}"
    return f"ticket:{ticket_id}:a{attempt}"


def max_ticket_attempts_from_env() -> int:
    """`DARKFAC_LINE_MAX_TICKET_ATTEMPTS`; unset/invalid/<1 falls back to 10."""
    raw = os.environ.get(MAX_ATTEMPTS_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_TICKET_ATTEMPTS
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using %d", MAX_ATTEMPTS_ENV, raw, DEFAULT_MAX_TICKET_ATTEMPTS)
        return DEFAULT_MAX_TICKET_ATTEMPTS
    return value if value >= 1 else DEFAULT_MAX_TICKET_ATTEMPTS




def _attempt_number(base_external_id: str, external_id: str) -> int:
    if external_id == base_external_id:
        return 1
    suffix = external_id[len(base_external_id) :]
    if suffix.startswith(":a") and suffix[2:].isdigit():
        return int(suffix[2:])
    return 0


def _ticket_attempts(store: Any, ticket_id: str) -> list[tuple[int, str | None]]:
    """`[(attempt, run_id)]` already accepted for this ticket, ascending. Empty if unknown/none."""
    finder = getattr(store, "find_intake_runs", None)
    base = ticket_external_id(ticket_id)
    if finder is None:
        return []
    attempts = [
        (_attempt_number(base, external_id), run_id) for external_id, run_id in finder(OWNER_CHANNEL, base)
    ]
    return sorted((a for a in attempts if a[0] >= 1), key=lambda item: item[0])




RunState = str  # "in_flight" | "succeeded" | "failed"


def _expired_no_route_wait(
    status: dict[str, Any], *, now: datetime | None = None, wall_clock_hours: float | None = None,
) -> bool:
    """A lone no-route wait beyond the run budget cannot make useful progress."""
    from core.workflow.control_store import RUN_OPEN_JOB_STATUSES

    open_jobs = [job for job in status.get("jobs", []) if job.get("status") in RUN_OPEN_JOB_STATUSES]
    if len(open_jobs) != 1:
        return False
    job = open_jobs[0]
    if job.get("status") != "waiting_human" or job.get("cause_code") != "no_route_available":
        return False
    raw_created = status.get("created_at")
    if not raw_created:
        return False
    try:
        created = raw_created if isinstance(raw_created, datetime) else datetime.fromisoformat(str(raw_created))
        if wall_clock_hours is None:
            from core.line.routing import load_routing_config

            wall_clock_hours = load_routing_config().run_caps.wall_clock_hours
        if wall_clock_hours <= 0:
            return False
        started = created.replace(tzinfo=UTC) if created.tzinfo is None else created.astimezone(UTC)
        current = now or datetime.now(UTC)
        current = current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)
        return current - started > timedelta(hours=wall_clock_hours)
    except (TypeError, ValueError, OSError) as exc:
        logger.warning("Could not determine whether no-route wait expired: %s", exc)
        return False


def run_state(
    store: Any, run_id: str | None, *, now: datetime | None = None, wall_clock_hours: float | None = None,
) -> RunState:
    """Coarse state of a line run from its jobs.

    `succeeded`: every required line stage has a succeeded job; `in_flight`: anything is still
    pending/running/waiting (or the state cannot be read: never duplicate a run we cannot see
    the end of); `failed`: nothing is in flight and the run did not deliver.

    `retry`/`replan` rows are history, not work: the successor is written as a new row and the
    old one keeps that status forever, so they never make a run look alive.
    """
    getter = getattr(store, "get_run_status", None)
    if not run_id or getter is None:
        return "in_flight"
    try:
        status = getter(run_id)
    except Exception as exc:  # unreadable: assume alive rather than start a duplicate
        logger.warning("Could not read status of run %s: %s", run_id, exc)
        return "in_flight"
    if (status or {}).get("status") == "cancelled":
        logger.info("Run %s was cancelled; a new attempt may start", run_id)
        return "failed"
    jobs = (status or {}).get("jobs") or []
    if not jobs:
        return "in_flight"
    from core.workflow.line_live import LINE_STAGES

    required = [stage for stage in LINE_STAGES if stage != "retrospective"]
    succeeded = {job.get("stage") for job in jobs if job.get("status") == "succeeded"}
    if all(stage in succeeded for stage in required):
        return "succeeded"
    if _expired_no_route_wait(status, now=now, wall_clock_hours=wall_clock_hours):
        logger.info("Run %s exhausted its clock while waiting for a route; a new attempt may start", run_id)
        return "failed"
    from core.workflow.control_store import RUN_OPEN_JOB_STATUSES

    if any(job.get("status") in RUN_OPEN_JOB_STATUSES for job in jobs):
        return "in_flight"
    return "failed"




def extract_run_delivery_evidence(store: Any, run_id: str | None) -> str:
    """Extract PR URL and merge SHA evidence from a succeeded line run."""
    if not run_id:
        return "line:delivered"
    getter = getattr(store, "get_run_status", None)
    if getter is not None:
        try:
            status = getter(run_id) or {}
            jobs = status.get("jobs") or []
            for job in jobs:
                if job.get("stage") == "integration" and job.get("status") == "succeeded":
                    refs = job.get("output_refs") or []
                    if len(refs) >= 2 and refs[0] and refs[1]:
                        return f"{refs[0]} (commit {refs[1]})"
                    elif len(refs) == 1 and refs[0]:
                        return str(refs[0])
            for job in jobs:
                for ref in (job.get("output_refs") or []):
                    if isinstance(ref, str) and ("pull" in ref or "commit" in ref or len(ref) == 40):
                        return ref
        except Exception as exc:
            logger.warning("Could not extract delivery evidence for run %s: %s", run_id, exc)
    return f"line:run:{run_id}"









# --------------------------------------------------------------------------
# Entrada unica (USR-375 S7): Telegram, Hub and chat submit through one function
# --------------------------------------------------------------------------


class OwnerDemandResult(BaseModel):
    """Outcome of `submit_owner_demand`."""

    ticket_id: str
    title: str = ""
    status: str = ""
    source: str = ""
    queue_registered: bool = False


def _register_in_canonical_queue(ticket: UserTicket, source: str) -> bool:
    """Write the ticket to the control-store queue (USR-343 S4a) when that module exists.

    TODO(USR-343 S4a): `core.demands.queue_store.register_ticket` is not on main yet; until it
    lands the durable `DemandsStore` (demands.json under the shared state dir) is the canonical
    queue. Once present this hook is picked up with no further change here.
    """
    try:
        from core.demands.queue_store import register_ticket  # type: ignore[import-not-found]
    except ImportError:
        return False
    try:
        register_ticket(ticket, source=source)
    except Exception:  # noqa: BLE001 - control store down or ticket not serializable: DemandsStore stays canonical
        logger.warning("Control-store registration of the owner demand failed; DemandsStore remains canonical", exc_info=True)
        return False
    return True


def submit_owner_demand(
    text: str,
    *,
    source: str,
    demands_service: Any,
    project_id: str = "darkfac",
    title_prefix: str = "",
) -> OwnerDemandResult:
    """The single entry for owner demands (Telegram `/demand`, DarkHub, chat).

    Creates the ticket through `demands_service` (durable `DemandsStore`) and registers it in the
    canonical queue; the fleet (`run_ticket.py`) picks it from there. Nothing is pushed to a
    cloud line.

    `source` is stamped onto the ticket as a `channel:<source>` tag (USR-279): the V0 proof
    collector (`core.line.v0_proof`) reads it back from `UserTicket.tags` to tell a Telegram,
    Hub or chat demand apart without a second channel store.
    """
    from core.demands.models import DemandInput

    ticket = demands_service.create_ticket_from_input(
        DemandInput(
            title=f"{title_prefix}{text[:60].strip()}",
            problem_statement=text,
            project_id=project_id,
            extra_tags=[f"channel:{source}"] if source.strip() else [],
        ),
        force_heuristic=True,
    )
    return OwnerDemandResult(
        ticket_id=ticket.id,
        title=ticket.title,
        status=ticket.status.value,
        source=source,
        queue_registered=_register_in_canonical_queue(ticket, source),
    )
