"""Adapter from a UserTicket and its grill session to the strict HF-04 ``GrillRecord`` contract."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from core.demands.models import GrillQuestion, UserTicket
from core.workflow.contracts import (
    DecisionType,
    GrillAlternative,
    GrillDecision,
    GrillFact,
    GrillPendingQuestion,
    GrillRecord,
)

__all__ = [
    "DecisionType", "GrillDecision", "GrillPendingQuestion", "GrillRecord", "build_grill_record",
    "factory_decision", "merge_decisions", "normalized_question", "owner_decision", "pending_question",
]

_CONSERVATIVE = ("fallback", "Adotar padrão conservador da Dark Factory", "Mantém execução mínima segura")
_OWNER_TEXT = ("fallback_b", "Resposta explicita do owner", "Sem opcao predefinida; o owner responde por texto")
_KEEP_CURRENT = ("fallback_b", "Manter o comportamento atual", "Nenhuma mudanca ate haver evidencia")


def normalized_question(text: str) -> str:
    """Comparison key: the same question asked again differs at most in case, spacing or final mark."""
    return " ".join(text.lower().split()).rstrip(" ?.:")


def _alternatives(q: GrillQuestion, second: tuple[str, str, str]) -> list[GrillAlternative]:
    """Options of the question, completed to the two alternatives the contract requires."""
    found = [
        GrillAlternative(
            alternative_id=o.id, label=o.label[:240], consequence=(o.description or o.label)[:240]
        )
        for o in q.options
    ]
    for suffix, label, consequence in (_CONSERVATIVE, second)[: max(0, 2 - len(found))]:
        found.append(GrillAlternative(alternative_id=f"{q.id}_{suffix}", label=label, consequence=consequence))
    return found


def owner_decision(ticket_id: str, q: GrillQuestion, answer: str = "") -> GrillDecision:
    """Material decision of the owner; without an explicit answer it stays pending."""
    answer = answer.strip()
    chosen = next((o.id for o in q.options if answer in (o.id, o.label)), None) if answer else None
    return GrillDecision(
        decision_id=f"dec_{q.id}",
        decision_type=DecisionType.OWNER_CHOICE,
        question=q.question,
        alternatives=_alternatives(q, _OWNER_TEXT),
        selected_alternative_id=chosen,
        response=answer or None,
        decision_source="human_response" if answer else "pending_grill",
        is_material=True,
        evidence_refs=[f"{ticket_id}/grill/{q.id}"] if answer else [],
    )


def pending_question(q: GrillQuestion) -> GrillPendingQuestion:
    return GrillPendingQuestion(
        question_id=q.id,
        question=q.question,
        impact=(q.context_reason or "Define escopo e validação")[:240],
        depends_on_human=True,
    )


def factory_decision(q: GrillQuestion, engine: str) -> GrillDecision:
    """Record a question kept out of the owner queue.

    Only a reversible technical choice is settled here, with the recommended option. A fact or an
    empirical uncertainty stays open: the recommendation of a model is not evidence.
    """
    kind = q.decision_type or DecisionType.REVERSIBLE_TECHNICAL
    alternatives = _alternatives(q, _KEEP_CURRENT)
    technical = kind is DecisionType.REVERSIBLE_TECHNICAL
    recommended = next((o.id for o in q.options if o.is_recommended), alternatives[0].alternative_id)
    return GrillDecision(
        decision_id=f"dec_{q.id}",
        decision_type=kind,
        question=q.question,
        alternatives=alternatives,
        selected_alternative_id=recommended if technical else None,
        decision_source=f"{'factory_decision' if technical else 'factory_open_question'}:{engine}"[:240],
        is_material=False,
        validity="Reversivel: rever se surgir evidencia contraria" if technical else None,
    )


def merge_decisions(existing: Sequence[GrillDecision], incoming: Sequence[GrillDecision]) -> list[GrillDecision]:
    """Accumulate decisions by question; a settled one is only replaced by the owner."""
    merged = list(existing)
    for item in incoming:
        key = normalized_question(item.question)
        index = next((i for i, d in enumerate(merged) if normalized_question(d.question) == key), None)
        if index is not None:
            by_owner = item.decision_type is DecisionType.OWNER_CHOICE
            was_owner = merged[index].decision_type is DecisionType.OWNER_CHOICE
            takes_over = by_owner and not was_owner
            if takes_over or (item.is_answered() and (by_owner or not merged[index].is_answered())):
                merged[index] = item.model_copy(update={"decision_id": merged[index].decision_id})
            continue
        used = {d.decision_id for d in merged}
        new_id, n = item.decision_id, 2
        while new_id in used:
            new_id, n = f"{item.decision_id}_{n}", n + 1
        merged.append(item.model_copy(update={"decision_id": new_id}))
    return merged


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
