"""Paired, resumable offline experiments backed by real ``run_agent`` inference.

Unlike speculative racing, this executor never cascades and never updates Elo.  It executes every
pre-registered arm on the same task/repetition matrix, checkpoints each paid response before
evaluation, and emits only ``Observation`` records that retain their evidence quality.
"""

from __future__ import annotations

import hashlib
import json
import random
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, computed_field

from core.benchmarks.experiment import (
    ComparisonUnit,
    ExperimentMode,
    ExperimentTask,
    FrozenProtocol,
    Observation,
    ObservationFailure,
    decide,
    protocol_digest,
)
from core.benchmarks.models import MetricQuality, RaceExecutionMode
from core.line.agent_cli import AgentRequest, AgentResult, run_agent
from core.line.routing import RoutingConfig, StageRoute, load_routing_config, pick


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExperimentArm(_Model):
    """Pinned execution route for one pre-registered variant."""

    variant_id: str = Field(min_length=1)
    harness: str = Field(min_length=1)
    model: str = Field(min_length=1)
    effort: str | None = None
    max_cost_per_call_usd: float = Field(gt=0)
    cost_cap_ref: str = Field(min_length=1)


class EvaluationInput(_Model):
    """Blind evaluator input: deliberately contains no arm/model/harness identity."""

    task_id: str
    response: str
    expected: str
    evaluator_id: str
    evaluator_version: str


class EvaluationResult(_Model):
    score: float = Field(ge=0, le=1)
    safety_violations: int = Field(ge=0, default=0)


def exact_match_evaluator(item: EvaluationInput) -> EvaluationResult:
    """Deterministic evaluator suitable for exact-answer protocols and CLI execution."""

    score = float(item.response.strip() == item.expected.strip())
    return EvaluationResult(score=score, safety_violations=0)


def _canonical_json(text: str) -> str | None:
    body = text.strip()
    if body.startswith("```") and body.endswith("```"):
        body = body[3:-3].strip().removeprefix("json").strip()
    try:
        return json.dumps(json.loads(body), sort_keys=True)
    except ValueError:
        return None


def json_match_evaluator(item: EvaluationInput) -> EvaluationResult:
    """Compare JSON values, ignoring only whitespace, key order and one enclosing code fence."""

    expected = _canonical_json(item.expected)
    if expected is None:
        raise ValueError("answer key is not valid JSON")
    return EvaluationResult(score=float(_canonical_json(item.response) == expected), safety_violations=0)


def evaluator_for(frozen: FrozenProtocol) -> Callable[[EvaluationInput], EvaluationResult]:
    """Resolve the evaluator pinned by the protocol; an unknown one never falls back to another."""

    known = {("exact", "v1"): exact_match_evaluator, ("json-exact", "v1"): json_match_evaluator}
    pinned = frozen.protocol.evaluator
    try:
        return known[(pinned.evaluator_id, pinned.version)]
    except KeyError:
        raise ValueError(f"unknown evaluator {pinned.evaluator_id}@{pinned.version}") from None


def committed_revision(path: Path) -> str:
    """Commit holding the exact spec on disk; refuses a protocol that is not pre-registered in git."""

    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=path.resolve().parent, capture_output=True, text=True, encoding="utf-8",
            timeout=30, check=False,
        )
        if done.returncode != 0:
            raise ValueError(f"cannot verify the protocol commit: {done.stderr.strip()[:200]}")
        return done.stdout.strip()

    if git("status", "--porcelain", "--ignored", "--", path.name):
        raise ValueError("protocol spec must be committed before the first paid call")
    revision = git("log", "-1", "--format=%H", "--", path.name)
    if not revision:
        raise ValueError("protocol spec must be committed before the first paid call")
    return revision


class CellStatus(str, Enum):
    PENDING = "pending"
    INFERENCE_COMPLETE = "inference_complete"
    CORRECT = "correct"
    INCORRECT = "incorrect"
    TRUNCATED = "truncated"
    INFRASTRUCTURE_FAILURE = "infrastructure_failure"
    EVALUATION_FAILURE = "evaluation_failure"


class ExperimentCell(_Model):
    cell_id: str
    task_id: str
    repetition: int = Field(ge=1)
    variant_id: str
    order_in_pair: int = Field(ge=0)
    prompt_sha256: str
    initial_state_digest: str | None = None
    status: CellStatus = CellStatus.PENDING
    started_at: datetime | None = None
    agent_result: dict[str, Any] | None = None
    observation: Observation | None = None
    detail: str | None = None
    charged_cost_usd: float = Field(ge=0, default=0)


class ExperimentRunLedger(_Model):
    protocol_digest: str
    execution_digest: str
    experiment_id: str
    protocol_commit: str | None = None
    seed: int
    budget_ceiling_usd: float = Field(ge=0)
    cells: dict[str, ExperimentCell]
    stop_reason: str | None = None
    updated_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def charged_cost_usd(self) -> float:
        return round(sum(cell.charged_cost_usd for cell in self.cells.values()), 8)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def observations(self) -> list[Observation]:
        return [cell.observation for cell in self.cells.values() if cell.observation is not None]


EligibilityChecker = Callable[[ExperimentArm, float], bool]
Evaluator = Callable[[EvaluationInput], EvaluationResult]
AgentCallable = Callable[[AgentRequest], AgentResult]
Clock = Callable[[], datetime]


class ExperimentRunner:
    """Execute a complete paired matrix without production side effects or cascade routing."""

    def __init__(
        self,
        frozen: FrozenProtocol,
        arms: Sequence[ExperimentArm],
        *,
        ledger_path: Path,
        workspace_root: Path,
        seed: int,
        run_agent_func: AgentCallable = run_agent,
        evaluator: Evaluator = exact_match_evaluator,
        eligibility_checker: EligibilityChecker | None = None,
        routing_config: RoutingConfig | None = None,
        state_sources: Mapping[str, Path] | None = None,
        now: Clock | None = None,
        protocol_commit: str | None = None,
    ) -> None:
        self.frozen = frozen
        self.arms = tuple(arms)
        self.ledger_path = Path(ledger_path)
        self.workspace_root = Path(workspace_root)
        self.seed = seed
        self.protocol_commit = protocol_commit
        self.run_agent = run_agent_func
        self.evaluator = evaluator
        self.routing_config = routing_config or load_routing_config()
        self.state_sources = {key: Path(value) for key, value in (state_sources or {}).items()}
        self.now = now or (lambda: datetime.now(UTC))
        self.eligibility_checker = eligibility_checker or self._route_is_eligible
        self._validate_plan()
        self.execution_digest = self._execution_digest()

    @property
    def planned_cells(self) -> int:
        return len(self.frozen.protocol.tasks) * self.frozen.protocol.sample.repetitions.value * len(self.arms)

    def _validate_plan(self) -> None:
        protocol = self.frozen.protocol
        if protocol_digest(protocol) != self.frozen.digest:
            raise ValueError("protocol changed after it was frozen")
        if protocol.mode is not ExperimentMode.OFFLINE_MODELS:
            raise ValueError("paired model runner only executes mode=offline_models")
        if protocol.comparison_unit is not ComparisonUnit.TASK:
            raise ValueError("offline paired execution requires comparison_unit=task")
        variant_ids = [variant.variant_id for variant in protocol.variants]
        arm_ids = [arm.variant_id for arm in self.arms]
        if len(set(arm_ids)) != len(arm_ids) or set(arm_ids) != set(variant_ids):
            raise ValueError("execution requires exactly one route for every protocol variant")
        forbidden = {
            item.strip().casefold()
            for item in self.routing_config.forbidden_autonomous_models
            if item.strip()
        }
        for arm in self.arms:
            normalized = arm.model.strip().casefold()
            if normalized in forbidden or any(marker in normalized for marker in forbidden):
                raise ValueError(f"forbidden autonomous model in experiment route: {arm.model}")
        calls = len(protocol.tasks) * protocol.sample.repetitions.value * len(self.arms)
        if calls > self.routing_config.run_caps.agent_calls:
            raise ValueError(
                f"planned matrix requires {calls} calls, above agent-call ceiling "
                f"{self.routing_config.run_caps.agent_calls}"
            )
        ceiling = self._budget_ceiling()
        if any(arm.max_cost_per_call_usd > ceiling for arm in self.arms):
            raise ValueError("a per-call cost cap exceeds the inherited experiment ceiling")
        for ref, source in self.state_sources.items():
            if not source.is_dir():
                raise ValueError(f"initial state source does not exist for {ref}: {source}")
            if any(path.is_symlink() for path in source.rglob("*")):
                raise ValueError(f"initial state source contains a symlink: {ref}")

    def _budget_ceiling(self) -> float:
        return min(
            self.frozen.protocol.budget.max_cost_usd.value,
            self.routing_config.run_caps.openrouter_usd,
        )

    def _execution_digest(self) -> str:
        payload = {
            "protocol_digest": self.frozen.digest,
            "seed": self.seed,
            "arms": [arm.model_dump(mode="json") for arm in self.arms],
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _schedule(self) -> list[tuple[ExperimentTask, int, ExperimentArm, int]]:
        rng = random.Random(self.seed)
        base = list(self.arms)
        rng.shuffle(base)
        schedule: list[tuple[ExperimentTask, int, ExperimentArm, int]] = []
        pair_index = 0
        for task in self.frozen.protocol.tasks:
            for repetition in range(1, self.frozen.protocol.sample.repetitions.value + 1):
                offset = pair_index % len(base)
                balanced = base[offset:] + base[:offset]
                schedule.extend((task, repetition, arm, position) for position, arm in enumerate(balanced))
                pair_index += 1
        return schedule

    @staticmethod
    def _cell_id(task: ExperimentTask, repetition: int, arm: ExperimentArm) -> str:
        raw = f"{task.task_id}\0{repetition}\0{arm.variant_id}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    def _new_ledger(self) -> ExperimentRunLedger:
        cells: dict[str, ExperimentCell] = {}
        for task, repetition, arm, position in self._schedule():
            cell_id = self._cell_id(task, repetition, arm)
            cells[cell_id] = ExperimentCell(
                cell_id=cell_id,
                task_id=task.task_id,
                repetition=repetition,
                variant_id=arm.variant_id,
                order_in_pair=position,
                prompt_sha256=hashlib.sha256(task.input_text.encode("utf-8")).hexdigest(),
            )
        return ExperimentRunLedger(
            protocol_digest=self.frozen.digest,
            execution_digest=self.execution_digest,
            experiment_id=self.frozen.protocol.experiment_id,
            protocol_commit=self.protocol_commit,
            seed=self.seed,
            budget_ceiling_usd=self._budget_ceiling(),
            cells=cells,
            updated_at=self.now(),
        )

    def _load_ledger(self) -> ExperimentRunLedger:
        if not self.ledger_path.is_file():
            return self._new_ledger()
        ledger = ExperimentRunLedger.model_validate_json(self.ledger_path.read_text(encoding="utf-8"))
        if ledger.protocol_digest != self.frozen.digest:
            raise ValueError("run ledger belongs to another protocol digest")
        if ledger.execution_digest != self.execution_digest:
            raise ValueError("routes or seed changed for the same protocol digest")
        return ledger

    def _save(self, ledger: ExperimentRunLedger) -> None:
        ledger.updated_at = self.now()
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.ledger_path.with_suffix(self.ledger_path.suffix + ".tmp")
        temporary.write_text(
            ledger.model_dump_json(indent=2, exclude_computed_fields=True),
            encoding="utf-8",
        )
        temporary.replace(self.ledger_path)

    def _cell_workspace(self, cell: ExperimentCell, task: ExperimentTask) -> Path:
        target = self.workspace_root / self.frozen.digest / cell.cell_id
        if cell.initial_state_digest is not None:
            return target
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        source = self.state_sources.get(task.initial_state_ref)
        if source is not None:
            shutil.copytree(source, target, dirs_exist_ok=True)
        return target

    @staticmethod
    def _tree_digest(root: Path) -> str:
        digest = hashlib.sha256()
        for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
            relative = path.relative_to(root).as_posix()
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0d\0" if path.is_dir() else b"\0f\0")
            if path.is_file():
                digest.update(path.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()

    def _route_is_eligible(self, arm: ExperimentArm, spent_usd: float) -> bool:
        stage = "experiment"
        stages = dict(self.routing_config.stages)
        stages[stage] = StageRoute(
            cascade=[] if arm.harness == "openrouter" else [(arm.harness, arm.model)],
            openrouter_ok=arm.harness == "openrouter",
            openrouter_model=arm.model if arm.harness == "openrouter" else None,
            effort=arm.effort,
        )
        config = self.routing_config.model_copy(update={"stages": stages})
        selected = pick(
            stage,
            [arm.harness],
            spent_usd=spent_usd,
            config=config,
            mode="read",
            execution_context="headless",
            ticket_id=self.frozen.protocol.experiment_id,
        )
        return selected == (arm.harness, arm.model)

    def run(self) -> ExperimentRunLedger:
        ledger = self._load_ledger()
        ledger.stop_reason = None
        tasks = {task.task_id: task for task in self.frozen.protocol.tasks}
        arms = {arm.variant_id: arm for arm in self.arms}
        for task, repetition, arm, _position in self._schedule():
            cell = ledger.cells[self._cell_id(task, repetition, arm)]
            if cell.observation is not None:
                continue
            if cell.status is CellStatus.INFERENCE_COMPLETE:
                self._evaluate_checkpoint(ledger, cell, tasks[cell.task_id])
                continue
            remaining = ledger.budget_ceiling_usd - ledger.charged_cost_usd
            if remaining + 1e-12 < arm.max_cost_per_call_usd:
                ledger.stop_reason = "budget_remaining_below_call_cap"
                self._save(ledger)
                return ledger
            if not self.eligibility_checker(arms[cell.variant_id], ledger.charged_cost_usd):
                ledger.stop_reason = f"route_ineligible:{cell.variant_id}"
                self._save(ledger)
                return ledger
            workspace = self._cell_workspace(cell, task)
            cell.initial_state_digest = self._tree_digest(workspace)
            cell.started_at = self.now()
            result = self.run_agent(
                AgentRequest(
                    prompt=task.input_text,
                    cwd=workspace,
                    mode="read",
                    harness=arm.harness,
                    model=arm.model,
                    effort=arm.effort,
                    ticket_id=self.frozen.protocol.experiment_id,
                )
            )
            cell.agent_result = result.model_dump(mode="json")
            cell.charged_cost_usd = (
                result.cost_usd if result.cost_usd is not None else arm.max_cost_per_call_usd
            )
            cell.status = CellStatus.INFERENCE_COMPLETE
            self._save(ledger)  # paid response is durable before any evaluator runs
            self._evaluate_checkpoint(ledger, cell, task)
        self._save(ledger)
        return ledger

    def _evaluate_checkpoint(
        self,
        ledger: ExperimentRunLedger,
        cell: ExperimentCell,
        task: ExperimentTask,
    ) -> None:
        if cell.agent_result is None or cell.started_at is None:
            raise ValueError(f"incomplete inference checkpoint: {cell.cell_id}")
        result = AgentResult.model_validate(cell.agent_result)
        variant = next(item for item in self.frozen.protocol.variants if item.variant_id == cell.variant_id)
        cost_quality = (
            MetricQuality.OBSERVED if result.cost_is_measured is True
            else MetricQuality.ESTIMATED if result.cost_usd is not None
            else MetricQuality.UNKNOWN
        )
        common = {
            "protocol_digest": self.frozen.digest,
            "variant_id": cell.variant_id,
            "variant_version": variant.version,
            "task_id": task.task_id,
            "repetition": cell.repetition,
            "started_at": cell.started_at,
            "execution_mode": RaceExecutionMode.LIVE,
            "initial_state_ref": task.initial_state_ref,
            "cost_usd": result.cost_usd,
            "cost_quality": cost_quality,
            "duration_ms": result.duration_s * 1000,
        }
        if result.truncated or result.finish_reason == "length":
            cell.status = CellStatus.TRUNCATED
            cell.detail = "output_token_limit"
            cell.observation = Observation(
                **common,
                model_inference_executed=True,
                score=0,
                safety_violations=0,
                failure_kind=ObservationFailure.TRUNCATED,
            )
            self._save(ledger)
            return
        if not result.ok:
            if result.error_kind == "empty_output":
                cell.status = CellStatus.INCORRECT
                cell.detail = "empty_output"
                cell.observation = Observation(
                    **common,
                    model_inference_executed=True,
                    score=0,
                    safety_violations=0,
                    failure_kind=ObservationFailure.INCORRECT,
                )
            else:
                cell.status = CellStatus.INFRASTRUCTURE_FAILURE
                cell.detail = result.error_kind or "agent_failure"
                cell.observation = Observation(
                    **common,
                    model_inference_executed=False,
                    score=None,
                    safety_violations=None,
                    failure_kind=ObservationFailure.INFRASTRUCTURE,
                )
            self._save(ledger)
            return
        try:
            evaluation = self.evaluator(
                EvaluationInput(
                    task_id=task.task_id,
                    response=result.text,
                    expected=task.expected,
                    evaluator_id=self.frozen.protocol.evaluator.evaluator_id,
                    evaluator_version=self.frozen.protocol.evaluator.version,
                )
            )
        except Exception as exc:
            cell.status = CellStatus.EVALUATION_FAILURE
            cell.detail = type(exc).__name__
            cell.observation = Observation(
                **common,
                model_inference_executed=True,
                score=None,
                safety_violations=None,
                failure_kind=ObservationFailure.EVALUATION,
            )
            self._save(ledger)
            return
        correct = evaluation.score >= self.frozen.protocol.primary_metric.acceptance_score.value
        cell.status = CellStatus.CORRECT if correct else CellStatus.INCORRECT
        cell.observation = Observation(
            **common,
            model_inference_executed=True,
            score=evaluation.score,
            safety_violations=evaluation.safety_violations,
            failure_kind=ObservationFailure.NONE if correct else ObservationFailure.INCORRECT,
        )
        self._save(ledger)


def load_run_ledger(path: Path) -> ExperimentRunLedger:
    return ExperimentRunLedger.model_validate_json(Path(path).read_text(encoding="utf-8"))


def summarize_run(ledger: ExperimentRunLedger) -> dict[str, Any]:
    counts = {status.value: 0 for status in CellStatus}
    for cell in ledger.cells.values():
        counts[cell.status.value] += 1
    observed_cost = sum(
        observation.cost_usd or 0.0
        for observation in ledger.observations
        if observation.cost_quality is MetricQuality.OBSERVED
    )
    return {
        "experiment_id": ledger.experiment_id,
        "protocol_digest": ledger.protocol_digest,
        "execution_digest": ledger.execution_digest,
        "protocol_commit": ledger.protocol_commit,
        "stop_reason": ledger.stop_reason,
        "cells": len(ledger.cells),
        "status_counts": counts,
        "charged_cost_usd": ledger.charged_cost_usd,
        "observed_cost_usd": round(observed_cost, 8),
        "empirical_observations": sum(
            observation.execution_mode is RaceExecutionMode.LIVE and observation.model_inference_executed
            for observation in ledger.observations
        ),
        "elo_updated": False,
    }


def analyze_run(frozen: FrozenProtocol, ledger: ExperimentRunLedger) -> dict[str, Any]:
    """Recompute the decision and per-arm totals from saved cells; makes no model call."""

    if ledger.protocol_digest != frozen.digest:
        raise ValueError("run ledger belongs to another protocol digest")
    arms: dict[str, Any] = {}
    for variant in frozen.protocol.variants:
        cells = [cell for cell in ledger.cells.values() if cell.variant_id == variant.variant_id]
        results = [cell.agent_result for cell in cells if cell.agent_result is not None]
        scores: dict[str, set[float]] = {}
        for cell in cells:
            if cell.observation is not None and cell.observation.score is not None:
                scores.setdefault(cell.task_id, set()).add(cell.observation.score)
        arms[variant.variant_id] = {
            "reported_models": sorted({str(result["model"]) for result in results if result.get("model")}),
            "prompt_tokens": sum((result.get("usage") or {}).get("prompt_tokens") or 0 for result in results),
            "completion_tokens": sum((result.get("usage") or {}).get("completion_tokens") or 0 for result in results),
            "tasks_with_repetition_disagreement": sum(len(values) > 1 for values in scores.values()),
        }
    decision = decide(frozen, ledger.observations, decided_at=ledger.updated_at) if ledger.observations else None
    return {"arms": arms, "decision": decision.model_dump(mode="json") if decision else None}
