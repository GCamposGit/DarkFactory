"""High-level domain service for User Demands."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from core.demands.contracts_adapter import merge_decisions
from core.demands.grill import MAX_OWNER_QUESTIONS, DemandGrillEngine
from core.demands.models import (
    DemandInput,
    DemandSpecificationGuidance,
    GrillRefinementResult,
    GrillSession,
    UserTicket,
)
from core.demands.specifier import DemandSpecifier
from core.demands.store import DemandsStore
from core.roadmap.models import DeliveryStatus

logger = logging.getLogger(__name__)


def _grill_session_file(store_path: Path) -> Path:
    return Path(store_path).with_name("grill_sessions.json")


def _read_grill_sessions(store_path: Path) -> dict[str, GrillSession]:
    path = _grill_session_file(store_path)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("grill session file unreadable (%s): %s", path, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    loaded: dict[str, GrillSession] = {}
    for ticket_id, item in raw.items():
        try:
            loaded[str(ticket_id)] = GrillSession.model_validate(item)
        except Exception as exc:
            logger.warning("skipping grill session %s: %s", ticket_id, exc)
    return loaded


def _followup_session(session: GrillSession, applied_answers: dict[str, str]) -> GrillSession | None:
    """Next owner round for the hub. Answered items leave the active list; a finished round opens the queue."""
    accumulated = {**session.answers, **applied_answers}
    answered_ids = set(accumulated)
    active_complete = bool(session.questions) and all(question.id in answered_ids for question in session.questions)
    if active_complete and session.queued_questions:
        followup = session.model_copy(update={
            "status": "pending",
            "resolved_questions": [*session.resolved_questions, *session.questions],
            "questions": session.queued_questions[:MAX_OWNER_QUESTIONS],
            "queued_questions": session.queued_questions[MAX_OWNER_QUESTIONS:],
            "answers": accumulated,
        })
    else:
        answered_active = [question for question in session.questions if question.id in answered_ids]
        unanswered_active = [question for question in session.questions if question.id not in answered_ids]
        still_open = any(question.id not in answered_ids for question in session.all_questions)
        followup = session.model_copy(update={
            "status": "pending" if still_open else "refined",
            "resolved_questions": [*session.resolved_questions, *answered_active],
            "questions": unanswered_active,
            "answers": accumulated,
        })
    if any(question.id not in answered_ids for question in followup.all_questions):
        return followup
    return None


def _with_stored_round(session: GrillSession, stored: GrillSession | None) -> GrillSession:
    """Restore questions and answers a stale or trimmed client session left out."""
    if stored is None:
        return session
    known = {question.id for question in session.all_questions}
    missing = [question for question in stored.all_questions if question.id not in known]
    return session.model_copy(update={
        "queued_questions": [*session.queued_questions, *missing],
        "answers": {**stored.answers, **session.answers},
    })


def _write_grill_sessions(store_path: Path, sessions: dict[str, GrillSession]) -> None:
    path = _grill_session_file(store_path)
    if not sessions and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: json.loads(value.model_dump_json()) for key, value in sessions.items()}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class DemandsService:
    """Facade providing headless business logic for user demands and backlog insertion."""

    def __init__(
        self,
        store: DemandsStore | None = None,
        specifier: DemandSpecifier | None = None,
        grill_engine: DemandGrillEngine | None = None,
    ) -> None:
        self.store = store or DemandsStore()
        self.specifier = specifier or DemandSpecifier()
        self.grill_engine = grill_engine or DemandGrillEngine(specifier=self.specifier)

    def guide_demand(
        self,
        demand: DemandInput,
        *,
        force_heuristic: bool = False,
        timeout: float | None = None,
    ) -> DemandSpecificationGuidance:
        """Run zero-credit specification assistance (Ollama or Heuristic Script)."""
        ticket_id = self.store.next_ticket_id(demand.project_id)
        return self.specifier.guide_demand(
            demand,
            ticket_id=ticket_id,
            force_heuristic=force_heuristic,
            timeout=timeout,
        )

    def get_next_ticket_id(self, project_id: str = "darkfac") -> str:
        """Return the next sequential user demand ticket ID."""
        return self.store.next_ticket_id(project_id)

    def create_ticket(self, ticket: UserTicket) -> UserTicket:
        """Persist a fully specified user ticket into the durable backlog."""
        existing = self.store.get_ticket(ticket.id)
        if ticket.id in ("USR-AUTO", "AUTO", "USR-DRAFT", ""):
            if existing is not None and existing.title != ticket.title:
                new_id = self.store.next_ticket_id(ticket.project_id)
                logger.info(f"Auto-assigning next ticket ID {new_id} to avoid collision with {ticket.id}")
                ticket = ticket.model_copy(update={"id": new_id})
            elif existing is None and ticket.id in ("AUTO", "USR-DRAFT", ""):
                new_id = self.store.next_ticket_id(ticket.project_id)
                ticket = ticket.model_copy(update={"id": new_id})

        logger.info(f"Inserting new user demand ticket into backlog: {ticket.id} - {ticket.title}")
        return self.store.save_ticket(ticket)

    def create_ticket_from_input(
        self,
        demand: DemandInput,
        *,
        force_heuristic: bool = False,
        timeout: float | None = None,
    ) -> UserTicket:
        """Helper to guide and immediately create a ticket from raw user input."""
        guidance = self.guide_demand(demand, force_heuristic=force_heuristic, timeout=timeout)
        if not guidance.suggested_ticket:
            raise ValueError("Failed to formulate a valid ticket from input")
        return self.create_ticket(guidance.suggested_ticket)

    def list_tickets(
        self,
        project_id: str | None = None,
        status: DeliveryStatus | None = None,
        *,
        strict: bool = False,
    ) -> list[UserTicket]:
        """``strict`` raises ``ControlStoreUnavailableError`` instead of serving the ledger file alone."""
        if strict:
            return self.store.list_tickets(project_id=project_id, status=status, strict=True)
        return self.store.list_tickets(project_id=project_id, status=status)

    def get_ticket(self, ticket_id: str, *, strict: bool = False) -> UserTicket | None:
        """``strict`` raises ``ControlStoreUnavailableError`` instead of reporting an outage as ``None``."""
        if strict:
            return self.store.get_ticket(ticket_id, strict=True)
        return self.store.get_ticket(ticket_id)

    def update_ticket_status(
        self,
        ticket_id: str,
        status: DeliveryStatus,
        notes: str | None = None,
    ) -> UserTicket:
        logger.info(f"Updating user demand ticket {ticket_id} status to {status.value}")
        return self.store.update_status(ticket_id, status, notes=notes)

    def start_grill_session(
        self,
        ticket_id: str,
        *,
        force_heuristic: bool = False,
        timeout: float | None = None,
    ) -> GrillSession:
        """Start the clarifying Q&A of a ticket, or resume it while a material question is open."""
        ticket = self.get_ticket(ticket_id)
        if not ticket:
            raise KeyError(f"Ticket '{ticket_id}' not found")
        stored = _read_grill_sessions(self.store.path)
        resumed = _followup_session(stored[ticket_id], {}) if ticket_id in stored else None
        if resumed is not None:
            return resumed
        session = self.grill_engine.start_grill(
            ticket, force_heuristic=force_heuristic, timeout=timeout
        )
        decisions = merge_decisions(ticket.grill_decisions, session.factory_decisions)
        if decisions != ticket.grill_decisions:
            self.store.save_ticket(ticket.model_copy(update={"grill_decisions": decisions}))
        stored[session.ticket_id] = session
        _write_grill_sessions(self.store.path, stored)
        return session

    def settle_grill(
        self,
        ticket_id: str,
        answers: dict[str, str],
        session: GrillSession | None = None,
        *,
        auto_accept_unanswered: bool = False,
    ) -> tuple[GrillRefinementResult, object | None]:
        """Apply explicit answers. Silence leaves the material queue pending."""
        ticket = self.get_ticket(ticket_id)
        if not ticket:
            raise KeyError(f"Ticket '{ticket_id}' not found")
        saved = _read_grill_sessions(self.store.path).get(ticket_id)
        active = _with_stored_round(session, saved) if session is not None else saved
        record = None
        if active is None:
            result = self.grill_engine.refine_ticket(ticket, answers, session=None)
        else:
            _refined, record, result = self.grill_engine.resolve_grill_answers(
                ticket,
                active,
                answers,
                auto_accept_unanswered=auto_accept_unanswered,
            )
        self.store.save_ticket(result.refined_ticket)
        if active is not None:
            stored = _read_grill_sessions(self.store.path)
            if result.continued_session is not None:
                stored[ticket_id] = result.continued_session
            else:
                stored.pop(ticket_id, None)
            _write_grill_sessions(self.store.path, stored)
        logger.info("Refined ticket %s with grill answers: %s changes", ticket_id, len(result.summary_of_changes))
        return result, record

    def submit_grill_answers(
        self,
        ticket_id: str,
        answers: dict[str, str],
        session: GrillSession | None = None,
    ) -> GrillRefinementResult:
        """Apply answers from a grill session and update the persisted ticket."""
        if session is not None and session.ticket_id != ticket_id:
            raise ValueError("Grill session ticket_id does not match request ticket_id")
        ticket = self.get_ticket(ticket_id)
        if not ticket:
            raise KeyError(f"Ticket '{ticket_id}' not found")
        result, _record = self.settle_grill(ticket_id, answers, session=session)
        open_round = result.continued_session
        followup = _followup_session(open_round, result.applied_answers) if open_round is not None else None
        pending = followup is not None
        return result.model_copy(update={
            "status": "waiting_human" if pending else "completed",
            "ready_for_spec": not pending,
            "next_session": followup,
        })


def build_default_demands_service(repository_root: Path | str | None = None) -> DemandsService:
    override = os.environ.get("DARKFAC_DEMANDS_PATH")
    if override:
        return DemandsService(store=DemandsStore(Path(override)))
    root = Path(repository_root) if repository_root else Path.cwd()
    store_path = root / ".factory" / "demands" / "demands.json"
    return DemandsService(store=DemandsStore(store_path))
