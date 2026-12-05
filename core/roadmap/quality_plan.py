"""Projection of the authorized continuous-quality plan into the factory roadmap.

The composition CQ-20261101 and the twenty requirement groups come from the
documentary matrix. Planning coverage stays planned: this source never marks
USR-449, USR-450 or USR-451 completed.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Mapping

from core.roadmap.models import (
    ConfidenceLevel,
    DeliveryStatus,
    LifecycleStage,
    PlanningHorizon,
    RoadmapCandidate,
    RoadmapEvidenceRef,
    RoadmapFlag,
    RoadmapItemType,
    RoadmapSourceRef,
    RoadmapSourceState,
)
from core.roadmap.sources import RoadmapSourceResult

logger = logging.getLogger(__name__)

EPIC_ID = "CQ-20261101"
INITIATIVE = "continuous-quality-20261101"
PLAN_DIR_NAME = "20261101_continuous_quality_loops"
COVERAGE_NAME = "COBERTURA_PLANO.json"
REGISTRY_NAME = "REGISTRO_IMPLANTACAO.json"
REQUIREMENT_IDS = tuple(f"Q{number:02d}" for number in range(1, 21))
COMPOSITION_TICKETS = ("USR-449", "USR-450", "USR-451")
FEATURE_TICKETS = COMPOSITION_TICKETS
REUSED_TICKETS = ("USR-446",)
SUPPORT_TICKETS = ("USR-452", "USR-453")
SOURCE_ID = "continuous-quality-20261101"


class FeatureStatusDrift(RuntimeError):
    """A publication tried to close a product ticket that has its own delivery."""

    def __init__(self, ticket_id: str) -> None:
        super().__init__(f"feature ticket status is owned by its own delivery: {ticket_id}")
        self.ticket_id = ticket_id


def plan_dir(repository_root: Path) -> Path:
    return repository_root / ".factory" / "research" / PLAN_DIR_NAME


def reject_feature_status_writes(before: Mapping[str, str], proposed: Mapping[str, str]) -> None:
    """Refuse any publication effect that changes the live status of a feature ticket."""

    for ticket_id in FEATURE_TICKETS:
        if ticket_id in proposed and proposed[ticket_id] != before.get(ticket_id):
            raise FeatureStatusDrift(ticket_id)


def coverage_gaps(payload: Mapping[str, object], registry: Mapping[str, object] | None) -> list[str]:
    """Return stable gap codes. An empty list means the twenty groups are registered."""

    gaps: list[str] = []
    if payload.get("epic_id") != EPIC_ID:
        gaps.append("epic_id")
    if payload.get("initiative") != INITIATIVE:
        gaps.append("initiative")
    raw_requirements = payload.get("requirements")
    by_id: dict[str, Mapping[str, object]] = {}
    if not isinstance(raw_requirements, list):
        gaps.append("requirements_missing")
    else:
        for raw in raw_requirements:
            if not isinstance(raw, dict):
                gaps.append("requirement_not_object")
                continue
            requirement_id = str(raw.get("id", "")).strip()
            if not requirement_id:
                gaps.append("requirement_without_id")
                continue
            if requirement_id in by_id:
                gaps.append(f"duplicate:{requirement_id}")
            by_id[requirement_id] = raw
            if not _string_list(raw.get("tickets")):
                gaps.append(f"{requirement_id}:no_tickets")
            if not _string_list(raw.get("acceptance_refs")):
                gaps.append(f"{requirement_id}:no_acceptance")
            if not str(raw.get("evidence", "")).strip():
                gaps.append(f"{requirement_id}:no_evidence")
    for requirement_id in REQUIREMENT_IDS:
        if requirement_id not in by_id:
            gaps.append(f"missing:{requirement_id}")
    extra = sorted(set(by_id) - set(REQUIREMENT_IDS))
    gaps.extend(f"unknown:{requirement_id}" for requirement_id in extra)
    if registry is None:
        gaps.append("registry_missing")
    else:
        tickets = registry.get("tickets")
        found: list[str] = []
        if isinstance(tickets, list):
            for item in tickets:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    found.append(item["id"])
        if tuple(found) != COMPOSITION_TICKETS:
            gaps.append("registry_composition")
    return gaps


class ContinuousQualityPlanSource:
    """Read the documentary matrix and project the epic plus Q01-Q20."""

    def __init__(
        self,
        path: Path,
        *,
        source_id: str = SOURCE_ID,
        label: str = "Plano de qualidade continua CQ-20261101",
        priority: int = 40,
    ) -> None:
        self.path = Path(path)
        self.source_id = source_id
        self.label = label
        self.priority = priority

    def read(self, project_id: str) -> RoadmapSourceResult:
        coverage_path = self.path / COVERAGE_NAME
        locator = coverage_path.as_posix()
        if not coverage_path.is_file():
            return RoadmapSourceResult(
                state=_state(self, locator, status="unavailable", error="coverage matrix not found"),
                records=[],
                content="",
            )
        try:
            content = coverage_path.read_text(encoding="utf-8")
            payload = json.loads(content)
            if not isinstance(payload, dict):
                raise ValueError("coverage matrix must be a JSON object")
            registry = _read_registry(self.path / REGISTRY_NAME)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("continuous quality plan unreadable: %s", type(exc).__name__)
            return RoadmapSourceResult(
                state=_state(self, locator, status="unavailable", error=type(exc).__name__),
                records=[],
                content="",
            )
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        gaps = coverage_gaps(payload, registry)
        records = _records(project_id, payload, digest, gaps, self.source_id, self.label, self.priority, locator)
        return RoadmapSourceResult(
            state=_state(self, locator, revision=digest, content_hash=digest),
            records=records,
            content=content,
        )


def _read_registry(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    registry = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(registry, dict):
        raise ValueError("implantation registry must be a JSON object")
    return registry


def _records(
    project_id: str,
    payload: Mapping[str, object],
    digest: str,
    gaps: list[str],
    source_id: str,
    label: str,
    priority: int,
    locator: str,
) -> list[RoadmapCandidate]:
    raw_requirements = payload.get("requirements")
    requirements = [item for item in raw_requirements if isinstance(item, dict)] if isinstance(raw_requirements, list) else []
    by_id = {str(item.get("id", "")).strip(): item for item in requirements}
    records = [_epic(project_id, digest, gaps, source_id, label, priority, locator)]
    for requirement_id in REQUIREMENT_IDS:
        raw = by_id.get(requirement_id)
        if raw is None:
            continue
        records.append(_requirement(project_id, requirement_id, raw, digest, source_id, label, priority, locator))
    return records


def _epic(
    project_id: str,
    digest: str,
    gaps: list[str],
    source_id: str,
    label: str,
    priority: int,
    locator: str,
) -> RoadmapCandidate:
    at_risk = [RoadmapFlag.AT_RISK] if gaps else []
    rationale = "Cobertura de planejamento dos 20 grupos. Nao conclui USR-449, USR-450 ou USR-451."
    if gaps:
        rationale = f"{rationale} Lacunas: {', '.join(gaps)}."
    return _candidate(
        project_id=project_id,
        item_id=EPIC_ID,
        title="Qualidade, valor e experimentacao continuos",
        description=(
            "Composicao CQ-20261101 de USR-449, USR-450 e USR-451. "
            "Reaproveita USR-446. USR-452 e USR-453 sao suporte de validacao e publicacao. "
            "O epico acompanha o plano e nao abre outra fila."
        ),
        state_rationale=rationale,
        criteria=[
            "Q01 a Q20 presentes no roadmap com ticket e referencia de aceite.",
            "Tickets de produto permanecem no estado real da fila.",
        ],
        tags=[
            INITIATIVE,
            "composition",
            *(f"ticket:{ticket_id}" for ticket_id in (*COMPOSITION_TICKETS, *REUSED_TICKETS, *SUPPORT_TICKETS)),
        ],
        digest=digest,
        source_id=source_id,
        label=label,
        priority=priority,
        locator=locator,
        parent_id=None,
        flags=at_risk,
    )


def _requirement(
    project_id: str,
    requirement_id: str,
    raw: Mapping[str, object],
    digest: str,
    source_id: str,
    label: str,
    priority: int,
    locator: str,
) -> RoadmapCandidate:
    tickets = _string_list(raw.get("tickets"))
    refs = _string_list(raw.get("acceptance_refs"))
    evidence = str(raw.get("evidence", "")).strip()
    requirement = str(raw.get("requirement", "")).strip() or requirement_id
    return _candidate(
        project_id=project_id,
        item_id=requirement_id,
        title=requirement,
        description=(
            f"{requirement}\nTickets: {', '.join(tickets)}\n"
            f"Aceite: {', '.join(refs)}\nEvidencia observavel: {evidence}\n"
            "Cobertura de planejamento nao significa implementacao concluida."
        ),
        state_rationale="Requisito registrado no plano. A entrega continua no ticket citado.",
        criteria=[evidence] if evidence else [],
        tags=[INITIATIVE, f"requirement:{requirement_id}", *(f"ticket:{ticket_id}" for ticket_id in tickets)],
        digest=digest,
        source_id=source_id,
        label=label,
        priority=priority,
        locator=f"{locator}#{requirement_id}",
        parent_id=EPIC_ID,
        flags=[],
    )


def _candidate(
    *,
    project_id: str,
    item_id: str,
    title: str,
    description: str,
    state_rationale: str,
    criteria: list[str],
    tags: list[str],
    digest: str,
    source_id: str,
    label: str,
    priority: int,
    locator: str,
    parent_id: str | None,
    flags: list[RoadmapFlag],
) -> RoadmapCandidate:
    source_ref = RoadmapSourceRef(
        source_id=source_id,
        source_kind="document",
        label=f"{label} — {item_id}",
        locator=locator,
        revision=digest,
        produced_by="continuous-quality-plan",
    )
    evidence = RoadmapEvidenceRef(
        evidence_id=f"plan:{item_id}",
        evidence_kind="documentary_unverified",
        label=f"Matriz documental {item_id}",
        locator=locator,
        verified=False,
    )
    return RoadmapCandidate(
        id=item_id,
        project_id=project_id,
        title=title,
        description=description,
        state_rationale=state_rationale,
        item_type=RoadmapItemType.QUALITY,
        lifecycle_stage=LifecycleStage.EXECUTION,
        delivery_status=DeliveryStatus.PLANNED,
        horizon=PlanningHorizon.NOW,
        confidence=ConfidenceLevel.MEDIUM,
        parent_id=parent_id,
        tags=tags,
        completion_criteria=criteria,
        source_refs=[source_ref],
        evidence_refs=[evidence],
        source_revision=digest,
        operational_flags=flags,
        source_id=source_id,
        source_priority=priority,
    )


def _state(
    source: ContinuousQualityPlanSource,
    locator: str,
    *,
    status: str = "available",
    revision: str | None = None,
    content_hash: str | None = None,
    error: str | None = None,
) -> RoadmapSourceState:
    return RoadmapSourceState(
        source_id=source.source_id,
        label=source.label,
        source_kind="document",
        locator=locator,
        status=status,
        revision=revision,
        content_hash=content_hash,
        error=error,
    )


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]
