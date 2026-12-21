"""USR-450 T2: frozen experiment protocol and fail-closed decision."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from core.benchmarks.experiment import (
    ExperimentDecision,
    ExperimentProtocol,
    FrozenProtocol,
    Observation,
    Outcome,
    build_decision_record,
    decide,
    freeze_protocol,
    load_planning_experiment_evidence,
    protocol_digest,
    write_decision_record,
)

T0 = datetime(2026, 12, 21, 12, tzinfo=UTC)
NOW = T0 + timedelta(hours=1)
Tweak = Callable[[dict[str, Any]], object]


def _why(value: float) -> dict[str, Any]:
    return {"value": value, "rationale": "limite de teste"}


def _payload(benefit: str = "cost", variants: tuple[str, ...] = ("cand",)) -> dict[str, Any]:
    return {
        "experiment_id": "exp-1",
        "question": "A alternativa barata mantem a qualidade?",
        "hypothesis": "Custa menos sem perder tarefas aceitas",
        "control_id": "ctrl",
        "variants": [{"variant_id": v, "version": "v1", "artifact_ref": f"alias:{v}"} for v in ("ctrl", *variants)],
        "comparison_unit": "task",
        "tasks": [
            {"task_id": f"{split[0]}{i}", "split": split, "input_text": f"{split} {i}", "expected": "ok",
             "initial_state_ref": "tree:abc"}
            for split, size in (("selection", 4), ("confirmation", 30)) for i in range(size)
        ],
        "primary_metric": {"name": "aceite", "description": "gabarito", "acceptance_score": _why(0.5)},
        "evaluator": {"evaluator_id": "oracle", "version": "v1"},
        "limits": {
            "min_acceptance_rate": _why(0.8), "max_quality_loss": _why(0.2), "max_safety_violations": _why(0),
            "max_cost_per_accepted_task_usd": _why(1), "max_p95_latency_ms": _why(1000),
        },
        "sample": {
            "min_confirmation_units": _why(28), "repetitions": _why(2), "max_invalid_pair_ratio": _why(0.1),
            "alpha": _why(0.05),
        },
        "stop_rule": {"kind": "fixed_sample", "description": "para na amostra planejada"},
        "budget": {"max_cost_usd": _why(100), "ceiling_ref": "docs/FASE_ATUAL.md"},
        "adoption": {"benefit": benefit, "min_effect": _why(0.1), "condition": "limites e economia", "scope": "triagem"},
        "reversion": {"condition": "aceitacao abaixo do minimo", "rollback_ref": "alias:ctrl@v1"},
        "validity": {"valid_until": (T0 + timedelta(days=30)).isoformat(), "condition": "mesma versao"},
    }


def _frozen(**kwargs: Any) -> FrozenProtocol:
    return freeze_protocol(ExperimentProtocol.model_validate(_payload(**kwargs)), frozen_at=T0)


def _runs(frozen: FrozenProtocol, tweak: Tweak | None = None) -> list[Observation]:
    """Full plan: everything accepted, candidates at half the control cost."""
    out = []
    for variant in frozen.protocol.variants:
        for task in frozen.protocol.tasks:
            for repetition in (1, 2):
                run = {
                    "protocol_digest": frozen.digest, "variant_id": variant.variant_id, "variant_version": "v1",
                    "task_id": task.task_id, "repetition": repetition, "started_at": T0 + timedelta(minutes=1),
                    "execution_mode": "live", "model_inference_executed": True, "initial_state_ref": "tree:abc",
                    "score": 1.0, "cost_usd": 0.02 if variant.variant_id == "ctrl" else 0.01,
                    "cost_quality": "observed", "duration_ms": 100.0, "safety_violations": 0,
                }
                if tweak:
                    tweak(run)
                out.append(Observation.model_validate(run))
    return out


def _decide(tweak: Tweak | None = None, **kwargs: Any) -> ExperimentDecision:
    frozen = _frozen(**kwargs)
    return decide(frozen, _runs(frozen, tweak), decided_at=NOW)


def _on(tasks: str, variant: str = "cand", **changes: Any) -> Tweak:
    """Change runs of ``variant`` whose task is listed; a one-letter prefix selects a whole split."""
    names = tasks.split()

    def tweak(run: dict[str, Any]) -> None:
        if run["variant_id"] == variant and (run["task_id"] in names or run["task_id"][0] in names):
            run.update(changes)

    return tweak


def test_adopt_records_uncertainty_scope_validity_and_rollback() -> None:
    decision = _decide()
    assert (decision.outcome, decision.adopted_variant_id) == (Outcome.ADOPT, "cand")
    confirmation = decision.evidence[-1]
    assert confirmation.split.value == "confirmation"
    # Repetitions are aggregated: 60 runs are still 30 tasks.
    assert confirmation.valid_pairs == 30
    # Zero observed losses still leave uncertainty: 1 - 0.025 ** (1 / 30).
    assert confirmation.net_lower == pytest.approx(-(1 - 0.025 ** (1 / 30)))
    assert confirmation.acceptance_lower == pytest.approx(0.05 ** (1 / 30))
    assert decision.scope == "triagem" and decision.rollback_ref == "alias:ctrl@v1"
    assert decision.valid_until == T0 + timedelta(days=30)
    assert decision == _decide()


def test_required_fields_and_rationales() -> None:
    for field in _payload():
        payload = _payload()
        del payload[field]
        with pytest.raises(ValidationError):
            ExperimentProtocol.model_validate(payload)
    payload = _payload()
    del payload["limits"]["max_quality_loss"]["rationale"]
    with pytest.raises(ValidationError):
        ExperimentProtocol.model_validate(payload)


@pytest.mark.parametrize(("change", "message"), [
    (lambda p: p["tasks"][-1].update(task_id="s0"), "disjoint"),
    (lambda p: p["tasks"][-1].update(input_text=" SELECTION  0"), "disjoint"),
    (lambda p: p.update(control_id="outro"), "control"),
    (lambda p: p["evaluator"].update(evaluator_id="cand"), "independent"),
    (lambda p: p.update(tasks=p["tasks"][:14]), "minimum sample"),
    (lambda p: p["limits"]["max_quality_loss"].update(value=0.05), "perfect result"),
])
def test_invalid_designs_are_refused(change: Tweak, message: str) -> None:
    payload = _payload()
    change(payload)
    with pytest.raises(ValidationError, match=message):
        ExperimentProtocol.model_validate(payload)


@pytest.mark.parametrize("change", [
    lambda p: p["limits"]["min_acceptance_rate"].update(value=0.7),
    lambda p: p["tasks"][0].update(input_text="outra"),
    lambda p: p["tasks"][0].update(expected="outro gabarito"),
])
def test_change_after_digest_is_invalid(change: Tweak) -> None:
    frozen = _frozen()
    payload = _payload()
    change(payload)
    changed = ExperimentProtocol.model_validate(payload)
    runs = _runs(frozen)
    kept_digest = FrozenProtocol(protocol=changed, digest=frozen.digest, frozen_at=T0)
    decision = decide(kept_digest, runs, decided_at=NOW)
    assert (decision.outcome, decision.reasons[0].code) == (Outcome.INVALID, "protocol_changed")
    decision = decide(freeze_protocol(changed, frozen_at=T0), runs, decided_at=NOW)
    assert (decision.outcome, decision.reasons[0].code) == (Outcome.INVALID, "digest_mismatch")


def test_digest_survives_persistence() -> None:
    frozen = _frozen()
    loaded = FrozenProtocol.model_validate_json(frozen.model_dump_json())
    assert protocol_digest(loaded.protocol) == frozen.digest


@pytest.mark.parametrize(("tweak", "outcome", "code"), [
    (_on("c0", cost_usd=None), Outcome.INCONCLUSIVE, "cost_not_measured"),
    (_on("c0", cost_quality="estimated"), Outcome.INCONCLUSIVE, "cost_not_measured"),
    (_on("c0", duration_ms=None), Outcome.INCONCLUSIVE, "latency_not_measured"),
    (_on("c0", safety_violations=None), Outcome.INCONCLUSIVE, "safety_not_measured"),
    (_on("c", cost_usd=5.0), Outcome.INCONCLUSIVE, "budget_exceeded"),
    (_on("c0 c1 c2 c3", score=None), Outcome.INVALID, "too_many_invalid_pairs"),
    (_on("c0 c1 c2", initial_state_ref="tree:x"), Outcome.INCONCLUSIVE, "sample_too_small"),
    (_on("c0", execution_mode="synthetic_simulation"), Outcome.INVALID, "not_live"),
    (_on("c0", model_inference_executed=False), Outcome.INVALID, "not_live"),
    (_on("c0", started_at=T0 - timedelta(seconds=1)), Outcome.INVALID, "run_outside_window"),
    (_on("c0", repetition=3), Outcome.INVALID, "extra_run"),
    (_on("c0", variant_version="v2"), Outcome.INVALID, "unplanned_run"),
    # Quality comes first: cheaper but worse is rejected for quality, never traded for cost.
    (_on("c0 c1 c2 c3 c4 c5 c6", score=0.0, cost_usd=0.0), Outcome.REJECT, "quality_below_minimum"),
    (_on("c0 c1 c2", score=0.0), Outcome.INCONCLUSIVE, "quality_uncertain"),
    (_on("c0", safety_violations=1), Outcome.REJECT, "safety_limit"),
    (_on("c", cost_usd=0.6), Outcome.REJECT, "cost_limit"),
    (_on("c", duration_ms=2000.0), Outcome.REJECT, "latency_limit"),
    (_on("c", cost_usd=0.02), Outcome.INCONCLUSIVE, "benefit_not_shown"),
    (_on("s", score=0.0), Outcome.REJECT, "quality_below_minimum"),
])
def test_insufficient_evidence_never_adopts(tweak: Tweak, outcome: Outcome, code: str) -> None:
    decision = _decide(tweak)
    assert (decision.outcome, decision.reasons[0].code) == (outcome, code)
    assert decision.adopted_variant_id is None


def test_early_analysis_names_the_finalist_without_revealing_confirmation() -> None:
    frozen = _frozen()
    decision = decide(frozen, _runs(frozen)[:-1], decided_at=NOW)
    assert (decision.outcome, decision.reasons[0].code) == (Outcome.INCONCLUSIVE, "confirmation_incomplete")
    assert decision.selected_variant_id == "cand"
    assert {arm.split.value for arm in decision.evidence} == {"selection"}
    assert decide(frozen, [], decided_at=NOW).reasons[0].code == "selection_incomplete"
    late = decide(frozen, _runs(frozen), decided_at=T0 + timedelta(days=30))
    assert (late.outcome, late.reasons[0].code) == (Outcome.INCONCLUSIVE, "protocol_expired")


def test_alpha_is_split_and_confirmation_does_not_repick() -> None:
    def tweak(run: dict[str, Any]) -> None:
        if run["variant_id"] == "b" and run["task_id"][0] == "s":
            run["cost_usd"] = 0.001  # b wins selection
        if run["variant_id"] == "b" and run["task_id"][0] == "c":
            run["score"] = 0.0  # and fails confirmation, where a would have passed

    decision = _decide(tweak, variants=("a", "b"))
    assert decision.alpha_per_variant == pytest.approx(0.025)
    assert (decision.outcome, decision.selected_variant_id) == (Outcome.REJECT, "b")


def test_quality_and_latency_benefits() -> None:
    assert _decide(benefit="quality").reasons[0].code == "benefit_not_shown"
    assert _decide(_on("c", variant="ctrl", score=0.0), benefit="quality").outcome is Outcome.ADOPT
    assert _decide(benefit="latency").reasons[0].code == "benefit_not_shown"
    assert _decide(_on("s c", duration_ms=50.0), benefit="latency").outcome is Outcome.ADOPT


def test_population_protocol_is_frozen_but_decided_elsewhere() -> None:
    payload = _payload() | {
        "mode": "pilot", "tasks": [], "comparison_unit": "population_unit",
        "population": {"description": "visitantes", "assignment_unit": "visitante",
                       "selection_size": 100, "confirmation_size": 1000},
    }
    payload["primary_metric"]["kind"] = "pilot_success_rate"
    frozen = freeze_protocol(ExperimentProtocol.model_validate(payload), frozen_at=T0)
    decision = decide(frozen, [], decided_at=NOW)
    assert (decision.outcome, decision.reasons[0].code) == (Outcome.INCONCLUSIVE, "external_analysis_required")


def test_infrastructure_failure_invalidates_the_pair_without_becoming_model_error() -> None:
    frozen = _frozen()
    runs = _runs(frozen)
    failed_index = len(runs) // 2 + 8  # candidate c0; missing safety must not override invalid-pair handling
    failed = Observation.model_validate(runs[failed_index].model_dump() | {
        "model_inference_executed": False,
        "score": None,
        "cost_usd": None,
        "cost_quality": None,
        "safety_violations": None,
        "failure_kind": "infrastructure",
    })
    decision = decide(frozen, [*runs[:failed_index], failed, *runs[failed_index + 1:]], decided_at=NOW)
    confirmation = next(arm for arm in decision.evidence if arm.split.value == "confirmation")
    assert confirmation.invalid_pairs == 1
    assert confirmation.valid_pairs == 29


def test_planning_evidence_recomputes_records_and_excludes_expired_invalid_and_corrupt_files(
    tmp_path: Path,
) -> None:
    directory = tmp_path / ".factory" / "benchmarks" / "experiment_decisions"
    frozen = _frozen()
    valid = build_decision_record(frozen, _runs(frozen), decided_at=NOW)
    write_decision_record(directory / "valid.decision.json", valid)

    digest_mismatch = valid.model_dump(mode="json")
    digest_mismatch["frozen_protocol"]["digest"] = "changed-after-freeze"
    (directory / "digest.decision.json").write_text(json.dumps(digest_mismatch), encoding="utf-8")

    simulated_runs = _runs(frozen)
    simulated_runs[0] = Observation.model_validate(
        simulated_runs[0].model_dump() | {"execution_mode": "synthetic_simulation"}
    )
    invalid = build_decision_record(frozen, simulated_runs, decided_at=NOW)
    assert invalid.decision.outcome is Outcome.INVALID
    write_decision_record(directory / "simulated.decision.json", invalid)

    expired_payload = _payload()
    expired_payload["experiment_id"] = "exp-expired"
    expired_payload["validity"]["valid_until"] = (T0 + timedelta(minutes=30)).isoformat()
    expired_frozen = freeze_protocol(ExperimentProtocol.model_validate(expired_payload), frozen_at=T0)
    expired = build_decision_record(
        expired_frozen,
        _runs(expired_frozen),
        decided_at=T0 + timedelta(minutes=10),
    )
    write_decision_record(directory / "expired.decision.json", expired)
    (directory / "broken.decision.json").write_text("{not-json", encoding="utf-8")

    evidence, diagnostics = load_planning_experiment_evidence(tmp_path, now=NOW)

    assert [item.reference for item in evidence] == [f"experiment:exp-1@sha256:{frozen.digest}"]
    assert evidence[0].candidate_change and evidence[0].previous_value == "alias:ctrl@v1"
    assert evidence[0].rollback_condition == "aceitacao abaixo do minimo"
    assert {item.code for item in diagnostics} == {
        "experiment_artifact_corrupt",
        "experiment_digest_mismatch",
        "experiment_result_expired",
        "experiment_result_invalid",
    }


def test_missing_experiment_store_is_a_non_fatal_structured_diagnostic(tmp_path: Path) -> None:
    evidence, diagnostics = load_planning_experiment_evidence(tmp_path, now=NOW)

    assert evidence == []
    assert [(item.code, Path(item.reference)) for item in diagnostics] == [
        ("experiment_store_missing", tmp_path / ".factory" / "benchmarks" / "experiment_decisions")
    ]
