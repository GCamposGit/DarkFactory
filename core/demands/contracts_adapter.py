"""Adapter from a UserTicket and its grill session to the strict HF-04 ``GrillRecord`` contract."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from core.demands.models import UserTicket
from core.workflow.contracts import (
    GrillAlternative,
    GrillDecision,
    GrillFact,
    GrillPendingQuestion,
    GrillRecord,
)

__all__ = ["GrillAlternative", "GrillDecision", "GrillPendingQuestion", "GrillRecord", "build_grill_record"]


def build_grill_record(
    ticket: UserTicket,
    *,
    doc_insights: Sequence[str] | None = None,
    decisions: Sequence[GrillDecision] | None = None,
    pending_questions: Sequence[GrillPendingQuestion] | None = None,
    assumptions: Sequence[str] | None = None,
    ready_for_spec: bool | None = None,
    readiness_justification: str | None = None,
    demand_version: int = 1,
) -> GrillRecord:
    """Construct an auditable, strict GrillRecord for a UserTicket."""
    facts: list[GrillFact] = []

    # Inject baseline facts from project doc insights
    if doc_insights:
        for idx, insight in enumerate(doc_insights, start=1):
            facts.append(
                GrillFact(
                    fact_id=f"fact_doc_{idx}",
                    statement=insight[:240],
                    source="project_documentation",
                    locator=f"doc_insight_{idx}",
                )
            )

    # Fact for problem statement
    if ticket.problem_statement:
        facts.append(
            GrillFact(
                fact_id="fact_problem_statement",
                statement=ticket.problem_statement[:240],
                source="user_demand",
                locator=f"{ticket.id}/problem",
            )
        )

    # Invariants for criteria
    example_criteria = [c[:240] for c in ticket.acceptance_criteria if c.strip()]
    if not example_criteria:
        example_criteria = [f"Validação headless determinística de {ticket.title[:80]}"]

    # Assumptions
    effective_assumptions = list(assumptions or [])
    if not effective_assumptions:
        effective_assumptions = [
            "Execução local com custo zero ($0.00) por padrão",
            "Separação estrita entre lógica de negócios e apresentação",
        ]

    # Decisions and pending questions
    effective_decisions = list(decisions or [])
    effective_pending = list(pending_questions or [])

    # If readiness is not explicitly passed, evaluate deterministically
    is_ready = ready_for_spec
    if is_ready is None:
        unanswered_materials = [
            d for d in effective_decisions if d.is_material and not d.is_answered()
        ]
        is_ready = (
            len(effective_pending) == 0
            and len(unanswered_materials) == 0
            and bool(ticket.problem_statement.strip())
            and len(ticket.non_goals) > 0
            and len(example_criteria) > 0
        )

    # Guardrails: if ready_for_spec is True, pending questions MUST be empty
    if is_ready:
        effective_pending = []
        justification = (
            readiness_justification
            or "Demanda clara e contextualizada; critérios, escopo e non-goals validados sem pendências."
        )
    else:
        justification = (
            readiness_justification
            or f"Grill em andamento; {len(effective_pending)} questão(ões) pendente(s) de esclarecimento."
        )

    return GrillRecord(
        demand_id=ticket.id,
        demand_version=demand_version,
        intent_summary=f"{ticket.title}: {ticket.problem_statement or 'Implementação orientada a testes'}"[:240],
        known_facts=facts,
        decisions=effective_decisions,
        assumptions=effective_assumptions,
        pending_questions=effective_pending,
        example_criteria=example_criteria,
        ready_for_spec=is_ready,
        readiness_justification=justification[:240],
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
