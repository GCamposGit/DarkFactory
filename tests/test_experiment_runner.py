"""USR-450 T3: paired offline execution with real, resumable inference."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from core.benchmarks.experiment import ExperimentProtocol, freeze_protocol
from core.benchmarks.experiment_runner import (
    CellStatus,
    EvaluationInput,
    EvaluationResult,
    ExperimentArm,
    ExperimentRunner,
    analyze_run,
    committed_revision,
    evaluator_for,
    exact_match_evaluator,
    json_match_evaluator,
    load_run_ledger,
)
from core.line.agent_cli import AgentRequest, AgentResult
from core.line.routing import RoutingConfig, RunCaps

T0 = datetime(2026, 12, 21, 12, tzinfo=UTC)


def _why(value: float) -> dict[str, Any]:
    return {"value": value, "rationale": "limite pre-registrado para o teste"}


def _frozen(*, budget: float = 1.0, mode: str = "offline_models"):
    payload = {
        "experiment_id": "paired-real",
        "mode": mode,
        "question": "Qual alternativa preserva qualidade com menor custo?",
        "hypothesis": "O candidato mantem as respostas corretas com menor custo",
        "control_id": "ctrl",
        "variants": [
            {"variant_id": "ctrl", "version": "v1", "artifact_ref": "model:ctrl"},
            {"variant_id": "cand", "version": "v1", "artifact_ref": "model:cand"},
        ],
        "comparison_unit": "task",
        "tasks": [
            {
                "task_id": f"s{i}", "split": "selection", "input_text": f"prompt selection {i}",
                "expected": f"answer selection {i}", "initial_state_ref": "empty:v1",
            }
            for i in range(2)
        ] + [
            {
                "task_id": f"c{i}", "split": "confirmation", "input_text": f"prompt confirmation {i}",
                "expected": f"answer confirmation {i}", "initial_state_ref": "empty:v1",
            }
            for i in range(5)
        ],
        "primary_metric": {
            "name": "exact", "description": "correspondencia deterministica", "acceptance_score": _why(1.0),
            "kind": "prototype_task_success" if mode == "prototype" else "model_quality",
        },
        "evaluator": {"evaluator_id": "exact", "version": "v1"},
        "limits": {
            "min_acceptance_rate": _why(0.0), "max_quality_loss": _why(1.0),
            "max_safety_violations": _why(0), "max_cost_per_accepted_task_usd": _why(1.0),
            "max_p95_latency_ms": _why(10_000),
        },
        "sample": {
            "min_confirmation_units": _why(5), "repetitions": _why(1),
            "max_invalid_pair_ratio": _why(1.0), "alpha": _why(0.05),
        },
        "stop_rule": {"kind": "fixed_sample", "description": "executar toda a matriz"},
        "budget": {"max_cost_usd": _why(budget), "ceiling_ref": "routing.run_caps.openrouter_usd"},
        "adoption": {
            "benefit": "cost", "min_effect": _why(0.1), "condition": "qualidade antes de custo",
            "scope": "planejamento",
        },
        "reversion": {"condition": "regressao", "rollback_ref": "model:ctrl@v1"},
        "validity": {"valid_until": (T0 + timedelta(days=30)).isoformat(), "condition": "mesmas versoes"},
    }
    return freeze_protocol(ExperimentProtocol.model_validate(payload), frozen_at=T0)


def _arms(cap: float = 0.1) -> tuple[ExperimentArm, ...]:
    return (
        ExperimentArm(
            variant_id="ctrl", harness="codex", model="ctrl-model", max_cost_per_call_usd=cap,
            cost_cap_ref="preco e limite de tokens homologados",
        ),
        ExperimentArm(
            variant_id="cand", harness="grok", model="cand-model", max_cost_per_call_usd=cap,
            cost_cap_ref="preco e limite de tokens homologados",
        ),
    )


def _config(*, calls: int = 20, cap: float = 2.0) -> RoutingConfig:
    return RoutingConfig(stages={}, run_caps=RunCaps(agent_calls=calls, openrouter_usd=cap))


class RecordingAgent:
    def __init__(self, *, measured: bool = True) -> None:
        self.requests: list[AgentRequest] = []
        self.measured = measured

    def __call__(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        task = next(task for task in _frozen().protocol.tasks if task.input_text == request.prompt)
        return AgentResult(
            ok=True, text=task.expected, harness=request.harness, model=request.model,
            duration_s=0.01, cost_usd=0.01, cost_is_measured=self.measured,
        )


def _runner(
    tmp_path: Path,
    agent,
    *,
    frozen=None,
    evaluator=exact_match_evaluator,
    config: RoutingConfig | None = None,
) -> ExperimentRunner:
    return ExperimentRunner(
        frozen or _frozen(),
        _arms(),
        ledger_path=tmp_path / "run.json",
        workspace_root=tmp_path / "cells",
        seed=17,
        run_agent_func=agent,
        evaluator=evaluator,
        eligibility_checker=lambda _arm, _spent: True,
        routing_config=config or _config(),
        now=lambda: T0 + timedelta(minutes=1),
    )


def test_complete_balanced_matrix_uses_identical_prompts_isolated_equivalent_state_and_blind_evaluation(
    tmp_path: Path,
) -> None:
    agent = RecordingAgent()
    evaluations: list[EvaluationInput] = []

    def evaluator(item: EvaluationInput) -> EvaluationResult:
        evaluations.append(item)
        assert not hasattr(item, "variant_id")
        return exact_match_evaluator(item)

    ledger = _runner(tmp_path, agent, evaluator=evaluator).run()

    assert len(agent.requests) == len(_frozen().protocol.tasks) * 2
    assert all(request.mode == "read" for request in agent.requests)
    assert len({request.cwd for request in agent.requests}) == len(agent.requests)
    assert all("answer " not in request.prompt for request in agent.requests)
    assert {item.expected for item in evaluations} == {task.expected for task in _frozen().protocol.tasks}

    by_task: dict[str, list] = {}
    for cell in ledger.cells.values():
        by_task.setdefault(cell.task_id, []).append(cell)
    assert all({cell.variant_id for cell in cells} == {"ctrl", "cand"} for cells in by_task.values())
    assert all(len({cell.initial_state_digest for cell in cells}) == 1 for cells in by_task.values())
    positions = {
        arm: [cell.order_in_pair for cell in ledger.cells.values() if cell.variant_id == arm]
        for arm in ("ctrl", "cand")
    }
    assert all(abs(values.count(0) - values.count(1)) <= 1 for values in positions.values())
    assert all(cell.status is CellStatus.CORRECT for cell in ledger.cells.values())
    assert all(observation.cost_quality.value == "observed" for observation in ledger.observations)


def test_budget_is_checked_conservatively_before_each_paid_call(tmp_path: Path) -> None:
    agent = RecordingAgent()
    frozen = _frozen(budget=0.15)
    runner = ExperimentRunner(
        frozen, _arms(cap=0.1), ledger_path=tmp_path / "run.json", workspace_root=tmp_path / "cells",
        seed=1, run_agent_func=agent, evaluator=exact_match_evaluator,
        eligibility_checker=lambda _arm, _spent: True, routing_config=_config(cap=0.15),
        now=lambda: T0 + timedelta(minutes=1),
    )
    ledger = runner.run()

    assert ledger.stop_reason == "budget_remaining_below_call_cap"
    assert len(agent.requests) == 6
    assert ledger.charged_cost_usd == pytest.approx(0.06)
    assert ledger.charged_cost_usd <= 0.15


def test_resume_uses_checkpointed_paid_inference_without_repeating_it(tmp_path: Path) -> None:
    agent = RecordingAgent()
    failed_once = False

    def interrupted_evaluator(item: EvaluationInput) -> EvaluationResult:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise KeyboardInterrupt
        return exact_match_evaluator(item)

    runner = _runner(tmp_path, agent, evaluator=interrupted_evaluator)
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    assert len(agent.requests) == 1

    resumed = _runner(tmp_path, agent).run()
    assert len(agent.requests) == len(_frozen().protocol.tasks) * 2
    assert len(resumed.observations) == len(agent.requests)


def test_infrastructure_truncation_incorrectness_and_estimated_cost_stay_distinct(tmp_path: Path) -> None:
    calls = 0

    def agent(request: AgentRequest) -> AgentResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            return AgentResult(
                ok=False, text="provider unavailable", harness=request.harness, model=request.model,
                duration_s=0.01, error_kind="harness_infra_error", cost_usd=0.0, cost_is_measured=True,
            )
        if calls == 2:
            return AgentResult(
                ok=True, text="partial", harness=request.harness, model=request.model,
                duration_s=0.01, truncated=True, cost_usd=0.01, cost_is_measured=False,
            )
        return AgentResult(
            ok=True, text="wrong", harness=request.harness, model=request.model,
            duration_s=0.01, cost_usd=0.01, cost_is_measured=True,
        )

    ledger = _runner(tmp_path, agent).run()
    statuses = [cell.status for cell in ledger.cells.values()]
    assert statuses[:3] == [CellStatus.INFRASTRUCTURE_FAILURE, CellStatus.TRUNCATED, CellStatus.INCORRECT]
    first, second, third = ledger.observations[:3]
    assert first.score is None and first.model_inference_executed is False
    assert second.score == 0 and second.cost_quality.value == "estimated"
    assert third.score == 0 and third.model_inference_executed is True


def test_plan_refuses_missing_arm_forbidden_route_and_agent_call_ceiling(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="only executes mode=offline_models"):
        _runner(tmp_path, RecordingAgent(), frozen=_frozen(mode="prototype"))
    with pytest.raises(ValueError, match="exactly one route"):
        ExperimentRunner(
            _frozen(), _arms()[:1], ledger_path=tmp_path / "x.json", workspace_root=tmp_path / "cells",
            seed=1, run_agent_func=RecordingAgent(), evaluator=exact_match_evaluator,
            eligibility_checker=lambda _arm, _spent: True, routing_config=_config(),
        )
    with pytest.raises(ValueError, match="forbidden"):
        ExperimentRunner(
            _frozen(), (_arms()[0].model_copy(update={"model": "fable"}), _arms()[1]),
            ledger_path=tmp_path / "x.json", workspace_root=tmp_path / "cells", seed=1,
            run_agent_func=RecordingAgent(), evaluator=exact_match_evaluator,
            eligibility_checker=lambda _arm, _spent: True,
            routing_config=_config().model_copy(update={"forbidden_autonomous_models": ["fable"]}),
        )
    with pytest.raises(ValueError, match="agent-call ceiling"):
        _runner(tmp_path, RecordingAgent(), config=_config(calls=2))


def test_cli_validates_experiment_and_tournament_help_disclaims_live_elo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from core.benchmarks.cli import main

    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "frozen_protocol": _frozen().model_dump(mode="json"),
        "arms": [arm.model_dump(mode="json") for arm in _arms()],
        "seed": 17,
    }), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["benchmarks", "experiment", "validate", "--spec", str(spec)])
    main()
    assert '"valid": true' in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["benchmarks", "--help"])
    with pytest.raises(SystemExit):
        main()
    help_text = capsys.readouterr().out
    normalized_help = " ".join(help_text.split())
    assert "reference fixture" in normalized_help
    assert "no paired inference" in normalized_help and "no live Elo update" in normalized_help


def test_run_agent_exposes_provider_reported_cost_provenance(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.line import agent_cli
    from core.usage import ledger as usage_ledger

    class NoopLedger:
        def __init__(self, _path: Path) -> None:
            pass

        def record(self, _event: object) -> None:
            pass

    monkeypatch.setattr(usage_ledger, "ModelUsageLedger", NoopLedger)
    monkeypatch.setitem(
        agent_cli._HARNESS_RUNNERS,
        "codex",
        lambda request: AgentResult(
            ok=True, text="answer", harness=request.harness, model=request.model,
            duration_s=0.01, cost_usd=0.02,
        ),
    )
    result = agent_cli.run_agent(AgentRequest(
        prompt="prompt", cwd=Path.cwd(), mode="read", harness="codex", model="model",
    ))
    assert result.cost_is_measured is True


def test_json_evaluator_ignores_format_only_and_unknown_evaluator_is_refused() -> None:
    def score(response: str) -> float:
        return json_match_evaluator(EvaluationInput(
            task_id="t", response=response, expected='{"linha": 1}', evaluator_id="json-exact", evaluator_version="v1",
        )).score

    assert score('{"linha":1}') == score('```json\n{"linha": 1}\n```') == 1
    assert score('{"linha": 2}') == score('{"linha": true}') == score('a linha e {"linha": 1}') == score("") == 0

    protocol = _frozen().protocol
    other = protocol.model_copy(update={"evaluator": protocol.evaluator.model_copy(update={"version": "v9"})})
    with pytest.raises(ValueError, match="unknown evaluator"):
        evaluator_for(freeze_protocol(other, frozen_at=T0))


def test_protocol_must_be_committed_unchanged_before_execution(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
            cwd=tmp_path, check=True, capture_output=True, text=True,
        ).stdout.strip()

    git("init")
    spec = tmp_path / "protocol.json"
    spec.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="must be committed"):
        committed_revision(spec)
    git("add", "protocol.json")
    git("commit", "-m", "protocol")
    assert committed_revision(spec) == git("rev-parse", "HEAD")
    spec.write_text('{"changed": true}', encoding="utf-8")
    with pytest.raises(ValueError, match="must be committed"):
        committed_revision(spec)


def test_analysis_is_reproducible_from_saved_cells_without_new_calls(tmp_path: Path) -> None:
    agent = RecordingAgent()
    _runner(tmp_path, agent).run()
    calls = len(agent.requests)

    saved = load_run_ledger(tmp_path / "run.json")
    report = analyze_run(_frozen(), saved)

    assert report == analyze_run(_frozen(), saved)
    assert len(agent.requests) == calls
    assert report["decision"]["outcome"] == "inconclusive"  # equal cost: the declared benefit is absent
    assert report["arms"]["cand"]["reported_models"] == ["cand-model"]
    with pytest.raises(ValueError, match="another protocol"):
        analyze_run(_frozen(budget=0.5), saved)


def test_usr_450_preregistered_spec_is_intact_and_scorable() -> None:
    from core.benchmarks.cli import _load_experiment_spec

    root = Path(__file__).resolve().parents[1] / ".factory" / "experiments" / "USR-450-offline-models"
    frozen, arms, seed = _load_experiment_spec(root / "protocol.json")
    tasks = frozen.protocol.tasks
    runner = ExperimentRunner(
        frozen, arms, ledger_path=root / "unused.json", workspace_root=root / "unused", seed=seed,
        routing_config=_config(calls=160),
    )
    assert runner.planned_cells == 160
    assert [sum(task.split.value == split for task in tasks) for split in ("selection", "confirmation")] == [10, 30]
    evaluator = evaluator_for(frozen)
    for task in tasks:
        answer = EvaluationInput(
            task_id=task.task_id, response=task.expected, expected=task.expected,
            evaluator_id="json-exact", evaluator_version="v1",
        )
        assert evaluator(answer).score == 1
        [value] = json.loads(task.expected).values()
        assert f"\n{value}: " in task.input_text or f"- {value}: " in task.input_text
