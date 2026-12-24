"""USR-450 T5: structured product experiments and fail-closed online imports."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from core.benchmarks.experiment import (
    ExperimentProtocol,
    HomologatedExperimentTool,
    OnlineABImportedResult,
    Outcome,
    ProductExperimentReadiness,
    ProductPreflightStatus,
    import_online_ab_result,
    preflight_product_experiment,
    protocol_digest,
)

NOW = datetime(2026, 12, 21, 15, tzinfo=UTC)


def _why(value: float) -> dict[str, Any]:
    return {"value": value, "rationale": "limite justificado para o produto"}


def _payload(mode: str = "online_ab") -> dict[str, Any]:
    population_modes = {
        "task_test": "task_completion_rate",
        "pilot": "pilot_success_rate",
        "online_ab": "business_outcome_rate",
    }
    task_metric = "model_quality" if mode == "offline_models" else "prototype_task_success"
    population = mode in population_modes
    return {
        "experiment_id": f"product-{mode}",
        "mode": mode,
        "question": "A variante melhora a tarefa sem violar os limites?",
        "hypothesis": "A variante melhora a metrica principal pelo efeito minimo declarado",
        "control_id": "control",
        "variants": [
            {"variant_id": "control", "version": "v1", "artifact_ref": "feature:control"},
            {"variant_id": "candidate", "version": "v2", "artifact_ref": "feature:candidate"},
        ],
        "comparison_unit": "population_unit" if population else "task",
        "tasks": [] if population else [
            {
                "task_id": f"{prefix}{index}",
                "split": split,
                "input_text": f"{split} tarefa {index}",
                "expected": "conclusao verificavel",
                "initial_state_ref": "prototype:v1",
            }
            for split, prefix, size in (("selection", "s", 4), ("confirmation", "c", 30))
            for index in range(size)
        ],
        "population": (
            {
                "description": "visitantes elegiveis do produto",
                "assignment_unit": "visitante",
                "selection_size": 100,
                "confirmation_size": 900,
            }
            if population else None
        ),
        "primary_metric": {
            "name": "sucesso",
            "description": "resultado principal pre-registrado",
            "acceptance_score": _why(0.5),
            "kind": population_modes.get(mode, task_metric),
        },
        "evaluator": {"evaluator_id": "independent-evaluator", "version": "v1"},
        "limits": {
            "min_acceptance_rate": _why(0.8),
            "max_quality_loss": _why(0.2),
            "max_safety_violations": _why(0),
            "max_cost_per_accepted_task_usd": _why(1),
            "max_p95_latency_ms": _why(1000),
        },
        "sample": {
            "min_confirmation_units": _why(28),
            "repetitions": _why(1),
            "max_invalid_pair_ratio": _why(0.1),
            "alpha": _why(0.05),
        },
        "stop_rule": {"kind": "fixed_sample", "description": "para na amostra pre-registrada"},
        "budget": {"max_cost_usd": _why(50), "ceiling_ref": "docs/FASE_ATUAL.md#orcamento"},
        "adoption": {
            "benefit": "quality",
            "min_effect": _why(0.05),
            "condition": "limites, incerteza e efeito minimo aprovados",
            "scope": "somente a feature avaliada",
        },
        "reversion": {"condition": "qualquer limite regredir", "rollback_ref": "feature:control@v1"},
        "validity": {
            "valid_until": (NOW + timedelta(days=30)).isoformat(),
            "condition": "mesma versao, populacao e instrumentacao",
        },
    }


def _tool() -> HomologatedExperimentTool:
    return HomologatedExperimentTool(
        tool_id="approved-ab",
        version="2.1.0",
        license_ref="licenses/approved-ab-2.1.0.txt",
        validation_ref="evidence/approved-ab-2.1.0.json",
        sdk_ref="sdk:approved-ab@2.1.0",
        import_adapter_ref="adapter:approved-ab@v1",
    )


def _readiness(**changes: Any) -> ProductExperimentReadiness:
    data: dict[str, Any] = {
        "project_id": "pilot-hello",
        "project_registry_ref": ".factory/projects.json#pilot-hello",
        "tool_id": "approved-ab",
        "tool_version": "2.1.0",
        "instrumentation_ref": "evidence/pilot-events-v1.json",
        "available_population": 1000,
        "population_evidence_ref": "evidence/pilot-population-v1.json",
        "authorization_ref": "authorization:owner-online-1",
        "available_budget_usd": 50,
        "budget_evidence_ref": "budget:current-ceiling",
    }
    data.update(changes)
    return ProductExperimentReadiness.model_validate(data)


@pytest.mark.parametrize(
    ("mode", "unit", "metric"),
    [
        ("offline_models", "task", "model_quality"),
        ("prototype", "task", "prototype_task_success"),
        ("task_test", "population_unit", "task_completion_rate"),
        ("pilot", "population_unit", "pilot_success_rate"),
        ("online_ab", "population_unit", "business_outcome_rate"),
    ],
)
def test_modes_require_an_adequate_population_and_primary_metric(
    mode: str, unit: str, metric: str
) -> None:
    protocol = ExperimentProtocol.model_validate(_payload(mode))
    assert protocol.comparison_unit.value == unit
    assert protocol.primary_metric.kind.value == metric

    invalid = _payload(mode)
    invalid["primary_metric"]["kind"] = "business_outcome_rate" if mode != "online_ab" else "model_quality"
    with pytest.raises(ValidationError, match="requires metric"):
        ExperimentProtocol.model_validate(invalid)


def test_online_preflight_lists_verifiable_missing_prerequisites_and_cheapest_alternative() -> None:
    protocol = ExperimentProtocol.model_validate(_payload())
    readiness = ProductExperimentReadiness(
        project_id="pilot-hello",
        project_registry_ref=".factory/projects.json#pilot-hello",
    )

    preflight = preflight_product_experiment(protocol, readiness, (), checked_at=NOW)

    assert preflight.status is ProductPreflightStatus.NOT_VIABLE
    assert preflight.missing == (
        "homologated_tool",
        "tool_license",
        "validated_sdk",
        "instrumentation",
        "feasible_sample",
        "authorization",
        "budget",
    )
    assert preflight.alternative_mode.value == "prototype"
    assert preflight.production_effects_executed is False
    assert all(item.evidence_ref is None for item in preflight.checks if not item.satisfied)


def test_online_preflight_requires_exact_homologated_version_and_feasible_budget() -> None:
    protocol = ExperimentProtocol.model_validate(_payload())
    wrong_version = _readiness(tool_version="2.0.0", available_budget_usd=49)
    blocked = preflight_product_experiment(protocol, wrong_version, (_tool(),), checked_at=NOW)
    assert {"homologated_tool", "tool_license", "validated_sdk", "budget"}.issubset(blocked.missing)

    viable = preflight_product_experiment(protocol, _readiness(), (_tool(),), checked_at=NOW)
    assert viable.status is ProductPreflightStatus.VIABLE
    assert viable.missing == ()
    assert all(item.satisfied and item.evidence_ref for item in viable.checks)


def _result(protocol: ExperimentProtocol, **changes: Any) -> OnlineABImportedResult:
    payload: dict[str, Any] = {
        "experiment_id": protocol.experiment_id,
        "protocol_digest": protocol_digest(protocol),
        "tool_id": "approved-ab",
        "tool_version": "2.1.0",
        "result_ref": "approved-ab://exports/run-42",
        "observed_allocation": [
            {"variant_id": "control", "units": 503},
            {"variant_id": "candidate", "units": 497},
        ],
        "allocation_mismatch_checked": True,
        "allocation_mismatch_detected": False,
        "uncertainty": {
            "lower": -0.01,
            "upper": 0.03,
            "confidence_level": 0.95,
            "method": "intervalo exportado pela ferramenta homologada",
        },
        "outcome": "inconclusive",
        "imported_at": NOW.isoformat(),
    }
    payload.update(changes)
    return OnlineABImportedResult.model_validate(payload)


def test_online_result_is_only_an_opaque_import_from_the_homologated_tool() -> None:
    protocol = ExperimentProtocol.model_validate(_payload())
    preflight = preflight_product_experiment(protocol, _readiness(), (_tool(),), checked_at=NOW)

    record = import_online_ab_result(protocol, preflight, _result(protocol), (_tool(),))

    assert record.statistics_computed_by == "homologated_tool"
    assert record.production_effects_executed_by_factory is False
    assert record.imported_result.outcome is Outcome.INCONCLUSIVE
    assert record.imported_result.uncertainty.lower == -0.01


def test_negative_online_results_are_valid_but_srm_or_missing_provenance_never_promotes() -> None:
    protocol = ExperimentProtocol.model_validate(_payload())
    preflight = preflight_product_experiment(protocol, _readiness(), (_tool(),), checked_at=NOW)
    negative = _result(protocol, outcome="reject")
    assert import_online_ab_result(protocol, preflight, negative, (_tool(),)).imported_result.outcome is Outcome.REJECT

    with pytest.raises(ValidationError, match="allocation mismatch"):
        _result(
            protocol,
            outcome="adopt",
            adopted_variant_id="candidate",
            allocation_mismatch_detected=True,
        )
    with pytest.raises(ValueError, match="not homologated"):
        import_online_ab_result(protocol, preflight, _result(protocol), ())
    with pytest.raises(ValidationError):
        OnlineABImportedResult.model_validate(
            _result(protocol).model_dump(exclude={"allocation_mismatch_checked"})
        )
