"""Owner-answer gate kept after the cloud intake facade was removed.

``WorkflowRuntime`` and the rest of the cloud intake facade are gone. What remains
is the USR-446 rule: a material Grill decision stays open until the owner answers
it. A deadline, a question cap, or the recommended option never closes it.
"""

from __future__ import annotations

import logging
from typing import Any

from core.demands.models import GrillSession
from core.demands.service import DemandsService
from core.demands.store import DemandsStore

logger = logging.getLogger(__name__)


class IntegratedIntakeService:
    """Apply Grill answers without resuming work while a material decision is open."""

    def __init__(
        self,
        store: DemandsStore | None = None,
        grill_engine: Any = None,
        specifier: Any = None,
    ) -> None:
        self.store = store or DemandsStore()
        self.demands = DemandsService(store=self.store, specifier=specifier, grill_engine=grill_engine)

    def submit_grill_answers(
        self,
        ticket_id: str,
        answers: dict[str, str],
        session: GrillSession,
        *,
        runtime: Any = None,
        auto_accept_unanswered: bool = True,
    ) -> dict[str, Any]:
        """Record explicit answers. Resume ``runtime`` only when every material decision is answered."""
        result, record = self.demands.settle_grill(
            ticket_id,
            answers,
            session=session,
            auto_accept_unanswered=auto_accept_unanswered,
        )
        ready = record is not None and bool(record.ready_for_spec)
        run_id = f"run_{ticket_id.lower().replace('-', '_')}"
        run_record = None
        if runtime is not None and ready:
            try:
                runtime.transition_run(
                    run_id=run_id,
                    target_state="planning_high",
                    idempotency_key=f"resume_after_grill:{ticket_id}",
                )
            except Exception as exc:
                logger.warning("Could not transition run %s: %s", run_id, exc)
            getter = getattr(runtime, "get_run", None)
            if callable(getter):
                run_record = getter(run_id)
        return {
            "ticket": result.refined_ticket,
            "run_id": run_id,
            "run_record": run_record,
            "grill_record": record,
            "grill_session": result.continued_session,
            "refinement_result": result,
            "status": "ready_for_spec" if ready else "waiting_human",
        }
