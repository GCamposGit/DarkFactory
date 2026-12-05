"""CQ-20261101 planning coverage stays visible and does not close product tickets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.roadmap.compiler import RoadmapCompiler
from core.roadmap.models import DeliveryStatus, RoadmapFlag
from core.roadmap.quality_plan import (
    COMPOSITION_TICKETS,
    COVERAGE_NAME,
    EPIC_ID,
    FEATURE_TICKETS,
    REGISTRY_NAME,
    REQUIREMENT_IDS,
    ContinuousQualityPlanSource,
    FeatureStatusDrift,
    coverage_gaps,
    plan_dir,
    reject_feature_status_writes,
)
from core.roadmap.service import build_repository_roadmap_service

ROOT = Path(__file__).parents[1]


def test_repository_matrix_projects_every_requirement_as_planned() -> None:
    source = ContinuousQualityPlanSource(plan_dir(ROOT))
    result = source.read("darkfac")

    assert result.state.status == "available"
    assert [record.id for record in result.records] == [EPIC_ID, *REQUIREMENT_IDS]
    assert all(record.delivery_status == DeliveryStatus.PLANNED for record in result.records)
    assert all(not ref.verified for record in result.records for ref in record.evidence_refs)
    assert not any(record.id in FEATURE_TICKETS for record in result.records)
    epic = result.records[0]
    assert RoadmapFlag.AT_RISK not in epic.operational_flags
    assert all(f"ticket:{ticket_id}" in epic.tags for ticket_id in COMPOSITION_TICKETS)

    payload = json.loads(result.content)
    registry = json.loads((plan_dir(ROOT) / REGISTRY_NAME).read_text(encoding="utf-8"))
    assert coverage_gaps(payload, registry) == []


def test_missing_requirement_stays_a_gap_and_does_not_complete_the_epic(tmp_path: Path) -> None:
    directory = tmp_path / "plan"
    directory.mkdir()
    payload = json.loads((plan_dir(ROOT) / COVERAGE_NAME).read_text(encoding="utf-8"))
    payload["requirements"] = [item for item in payload["requirements"] if item["id"] != "Q20"]
    registry = {"tickets": [{"id": "USR-449"}]}
    (directory / COVERAGE_NAME).write_text(json.dumps(payload), encoding="utf-8")
    (directory / REGISTRY_NAME).write_text(json.dumps(registry), encoding="utf-8")

    gaps = coverage_gaps(payload, registry)
    assert "missing:Q20" in gaps
    assert "registry_composition" in gaps

    result = ContinuousQualityPlanSource(directory).read("darkfac")
    by_id = {record.id: record for record in result.records}
    assert "Q20" not in by_id
    assert by_id[EPIC_ID].delivery_status == DeliveryStatus.PLANNED
    assert RoadmapFlag.AT_RISK in by_id[EPIC_ID].operational_flags

    snapshot = RoadmapCompiler([ContinuousQualityPlanSource(directory)]).compile("darkfac")
    compiled = {item.id: item for item in snapshot.items}
    assert compiled[EPIC_ID].delivery_status == DeliveryStatus.PLANNED
    assert "missing_evidence" not in {issue.code for issue in snapshot.issues}


def test_feature_status_write_is_refused() -> None:
    with pytest.raises(FeatureStatusDrift) as raised:
        reject_feature_status_writes({"USR-449": "implementing"}, {"USR-449": "completed"})
    assert raised.value.ticket_id == "USR-449"


def test_factory_roadmap_keeps_the_plan_planned() -> None:
    snapshot = build_repository_roadmap_service(ROOT).get_snapshot("darkfac")
    by_id = {item.id: item for item in snapshot.items}

    assert "continuous-quality-20261101" in {state.source_id for state in snapshot.sources_consulted}
    assert by_id[EPIC_ID].delivery_status == DeliveryStatus.PLANNED
    for requirement_id in REQUIREMENT_IDS:
        assert by_id[requirement_id].parent_id == EPIC_ID
        assert by_id[requirement_id].delivery_status == DeliveryStatus.PLANNED
    assert "orphan_dependency" not in {issue.code for issue in snapshot.issues}
