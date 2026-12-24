"""Pre-registered experiment protocol and fail-closed decision rule (USR-450).

The protocol is validated and frozen before anything runs. ``decide`` is a pure function of the
frozen protocol and the observations: it never executes a variant and never touches the router.
Every path that lacks evidence ends in ``inconclusive``, ``invalid`` or ``reject``, never ``adopt``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from core.benchmarks.models import MetricQuality, RaceExecutionMode
from core.workflow.contracts import ContractModel, Identifier, LongText, ShortText

TaskText = Annotated[str, StringConstraints(min_length=1)]


class _Frozen(ContractModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)


class Split(str, Enum):
    SELECTION = "selection"
    CONFIRMATION = "confirmation"


class ComparisonUnit(str, Enum):
    TASK = "task"
    POPULATION_UNIT = "population_unit"


class ExperimentMode(str, Enum):
    """Execution context; only ``offline_models`` is run by the local paired runner."""

    OFFLINE_MODELS = "offline_models"
    PROTOTYPE = "prototype"
    TASK_TEST = "task_test"
    PILOT = "pilot"
    ONLINE_AB = "online_ab"


class MetricKind(str, Enum):
    MODEL_QUALITY = "model_quality"
    PROTOTYPE_TASK_SUCCESS = "prototype_task_success"
    TASK_COMPLETION_RATE = "task_completion_rate"
    PILOT_SUCCESS_RATE = "pilot_success_rate"
    BUSINESS_OUTCOME_RATE = "business_outcome_rate"


class Benefit(str, Enum):
    """The single gain declared up front; choosing it afterwards would be another comparison."""

    QUALITY = "quality"
    COST = "cost"
    LATENCY = "latency"


class StopKind(str, Enum):
    FIXED_SAMPLE = "fixed_sample"


class Outcome(str, Enum):
    ADOPT = "adopt"
    REJECT = "reject"
    INCONCLUSIVE = "inconclusive"
    INVALID = "invalid"


class ObservationFailure(str, Enum):
    """Why a paired cell did not produce an accepted answer."""

    NONE = "none"
    INCORRECT = "incorrect"
    TRUNCATED = "truncated"
    INFRASTRUCTURE = "infrastructure"
    EVALUATION = "evaluation"


class Limit(_Frozen):
    value: float = Field(ge=0)
    rationale: ShortText


class Ratio(_Frozen):
    value: float = Field(ge=0, le=1)
    rationale: ShortText


class Count(_Frozen):
    value: int = Field(ge=0)
    rationale: ShortText


class Variant(_Frozen):
    variant_id: Identifier
    version: Identifier
    artifact_ref: ShortText = Field(description="What runs: model alias, prompt or prototype reference")


class ExperimentTask(_Frozen):
    """One paired unit; the answer key is part of the digest."""

    task_id: Identifier
    split: Split
    input_text: TaskText
    expected: TaskText
    initial_state_ref: ShortText


class Population(_Frozen):
    description: LongText
    assignment_unit: ShortText
    selection_size: int = Field(ge=1)
    confirmation_size: int = Field(ge=1)


class PrimaryMetric(_Frozen):
    """Score in [0, 1], higher is better; a task is accepted when its mean score reaches the threshold."""

    name: ShortText
    description: LongText
    acceptance_score: Ratio
    kind: MetricKind = MetricKind.MODEL_QUALITY


class Evaluator(_Frozen):
    evaluator_id: Identifier
    version: Identifier


class Limits(_Frozen):
    min_acceptance_rate: Ratio
    max_quality_loss: Ratio
    max_safety_violations: Count
    max_cost_per_accepted_task_usd: Limit
    max_p95_latency_ms: Limit


class Sample(_Frozen):
    min_confirmation_units: Count
    repetitions: Count
    max_invalid_pair_ratio: Ratio
    alpha: Ratio

    @model_validator(mode="after")
    def check_ranges(self) -> Sample:
        if self.min_confirmation_units.value < 1 or self.repetitions.value < 1:
            raise ValueError("sample size and repetitions must be at least 1")
        if not 0 < self.alpha.value < 0.5:
            raise ValueError("alpha must be between 0 and 0.5")
        return self


class StopRule(_Frozen):
    """Only a fixed sample is supported: there is no interim analysis to correct for."""

    kind: StopKind
    description: ShortText


class Budget(_Frozen):
    max_cost_usd: Limit
    ceiling_ref: ShortText = Field(description="Where the inherited spending ceiling is defined")


class Adoption(_Frozen):
    benefit: Benefit
    min_effect: Ratio = Field(description="Absolute gain for quality; relative saving for cost and latency")
    condition: LongText
    scope: LongText


class Reversion(_Frozen):
    condition: LongText
    rollback_ref: ShortText


class Validity(_Frozen):
    valid_until: AwareDatetime
    condition: LongText


class ExperimentProtocol(_Frozen):
    experiment_id: Identifier
    mode: ExperimentMode = ExperimentMode.OFFLINE_MODELS
    question: LongText
    hypothesis: LongText
    control_id: Identifier
    variants: tuple[Variant, ...] = Field(min_length=2)
    comparison_unit: ComparisonUnit
    tasks: tuple[ExperimentTask, ...] = ()
    population: Population | None = None
    primary_metric: PrimaryMetric
    evaluator: Evaluator
    limits: Limits
    sample: Sample
    stop_rule: StopRule
    budget: Budget
    adoption: Adoption
    reversion: Reversion
    validity: Validity

    @property
    def candidate_ids(self) -> tuple[str, ...]:
        return tuple(v.variant_id for v in self.variants if v.variant_id != self.control_id)

    @property
    def alpha_per_variant(self) -> float:
        """Bonferroni: every declared candidate counts, even one dropped in selection."""
        return self.sample.alpha.value / len(self.candidate_ids)

    def split_tasks(self, split: Split) -> tuple[ExperimentTask, ...]:
        return tuple(task for task in self.tasks if task.split is split)

    @model_validator(mode="after")
    def check_design(self) -> ExperimentProtocol:
        ids = [variant.variant_id for variant in self.variants]
        if len(set(ids)) != len(ids):
            raise ValueError("variant IDs must be unique")
        if self.control_id not in ids:
            raise ValueError("control must be one of the variants")
        if len({(v.artifact_ref, v.version) for v in self.variants}) != len(ids):
            raise ValueError("variants must differ in artifact or version")
        if self.evaluator.evaluator_id in {*ids, *(v.artifact_ref for v in self.variants)}:
            raise ValueError("evaluator must be independent from the variants")
        expected_design = {
            ExperimentMode.OFFLINE_MODELS: (ComparisonUnit.TASK, MetricKind.MODEL_QUALITY),
            ExperimentMode.PROTOTYPE: (ComparisonUnit.TASK, MetricKind.PROTOTYPE_TASK_SUCCESS),
            ExperimentMode.TASK_TEST: (ComparisonUnit.POPULATION_UNIT, MetricKind.TASK_COMPLETION_RATE),
            ExperimentMode.PILOT: (ComparisonUnit.POPULATION_UNIT, MetricKind.PILOT_SUCCESS_RATE),
            ExperimentMode.ONLINE_AB: (ComparisonUnit.POPULATION_UNIT, MetricKind.BUSINESS_OUTCOME_RATE),
        }
        expected_unit, expected_metric = expected_design[self.mode]
        if self.comparison_unit is not expected_unit:
            raise ValueError(f"{self.mode.value} requires comparison unit {expected_unit.value}")
        if self.primary_metric.kind is not expected_metric:
            raise ValueError(f"{self.mode.value} requires metric {expected_metric.value}")
        if self.comparison_unit is ComparisonUnit.TASK:
            self._check_tasks()
        else:
            self._check_population()
        return self

    def _check_population(self) -> None:
        if self.population is None or self.tasks:
            raise ValueError("a population experiment requires a population and no tasks")
        if self.population.confirmation_size < self.sample.min_confirmation_units.value:
            raise ValueError("planned confirmation is smaller than the minimum sample")

    def _check_tasks(self) -> None:
        if not self.tasks or self.population is not None:
            raise ValueError("a task experiment requires tasks and no population")
        if len({task.task_id for task in self.tasks}) != len(self.tasks):
            raise ValueError("task IDs must be unique: selection and confirmation are disjoint")
        if len({" ".join(task.input_text.split()).casefold() for task in self.tasks}) != len(self.tasks):
            raise ValueError("task inputs must be unique: selection and confirmation are disjoint")
        if not self.split_tasks(Split.SELECTION):
            raise ValueError("selection tasks are required")
        planned = len(self.split_tasks(Split.CONFIRMATION))
        if planned < self.sample.min_confirmation_units.value:
            raise ValueError("planned confirmation is smaller than the minimum sample")
        # Running a sample that cannot support adoption even with a perfect result only spends budget.
        alpha = self.alpha_per_variant
        gains = planned if self.adoption.benefit is Benefit.QUALITY else 0
        best_net = _net_bounds(gains, 0, planned, alpha)[0]
        if (
            _lower_bound(planned, planned, alpha) < self.limits.min_acceptance_rate.value
            or best_net < -self.limits.max_quality_loss.value
            or (self.adoption.benefit is Benefit.QUALITY and best_net <= self.adoption.min_effect.value)
            or (self.adoption.benefit is not Benefit.QUALITY and _sign_test(planned, planned) > alpha)
        ):
            raise ValueError("confirmation sample cannot support adoption even with a perfect result")


class HomologatedExperimentTool(_Frozen):
    """Exact online experimentation artifact approved outside this module."""

    tool_id: Identifier
    version: Identifier
    license_ref: ShortText
    validation_ref: ShortText
    sdk_ref: ShortText
    import_adapter_ref: ShortText


class ProductExperimentReadiness(_Frozen):
    """Observed project facts. References point to evidence; they never grant authorization."""

    project_id: Identifier
    project_registry_ref: ShortText
    tool_id: Identifier | None = None
    tool_version: Identifier | None = None
    instrumentation_ref: ShortText | None = None
    available_population: int | None = Field(default=None, ge=0)
    population_evidence_ref: ShortText | None = None
    authorization_ref: ShortText | None = None
    available_budget_usd: float | None = Field(default=None, ge=0)
    budget_evidence_ref: ShortText | None = None

    @model_validator(mode="after")
    def complete_references(self) -> ProductExperimentReadiness:
        if (self.tool_id is None) != (self.tool_version is None):
            raise ValueError("tool ID and version must be observed together")
        if (self.available_population is None) != (self.population_evidence_ref is None):
            raise ValueError("available population and its evidence reference must be observed together")
        if (self.available_budget_usd is None) != (self.budget_evidence_ref is None):
            raise ValueError("available budget and its evidence reference must be observed together")
        return self


class PreflightCheck(_Frozen):
    code: Identifier
    satisfied: bool
    detail: ShortText
    evidence_ref: ShortText | None = None


class ProductPreflightStatus(str, Enum):
    VIABLE = "viable"
    NOT_VIABLE = "not_viable"


class ProductExperimentPreflight(_Frozen):
    experiment_id: Identifier
    protocol_digest: Identifier
    project_id: Identifier
    mode: ExperimentMode
    tool_id: Identifier | None = None
    tool_version: Identifier | None = None
    status: ProductPreflightStatus
    checks: tuple[PreflightCheck, ...] = Field(min_length=1)
    missing: tuple[Identifier, ...] = ()
    alternative_mode: ExperimentMode | None = None
    alternative_reason: ShortText | None = None
    production_effects_executed: Literal[False] = False
    checked_at: AwareDatetime

    @model_validator(mode="after")
    def check_status(self) -> ProductExperimentPreflight:
        failed = tuple(item.code for item in self.checks if not item.satisfied)
        if failed != self.missing:
            raise ValueError("missing prerequisites must match failed checks")
        if (self.status is ProductPreflightStatus.VIABLE) != (not failed):
            raise ValueError("only a preflight without missing prerequisites is viable")
        if failed and (self.alternative_mode is None or self.alternative_reason is None):
            raise ValueError("a non-viable preflight requires a cheaper alternative")
        return self


def _preflight_check(
    code: str, satisfied: bool, detail: str, evidence_ref: str | None = None
) -> PreflightCheck:
    return PreflightCheck(
        code=code,
        satisfied=satisfied,
        detail=detail,
        evidence_ref=evidence_ref if satisfied else None,
    )


def preflight_product_experiment(
    protocol: ExperimentProtocol,
    readiness: ProductExperimentReadiness,
    homologated_tools: Sequence[HomologatedExperimentTool],
    *,
    checked_at: AwareDatetime,
) -> ProductExperimentPreflight:
    """Check online prerequisites without allocating traffic or invoking an SDK."""

    if protocol.mode is not ExperimentMode.ONLINE_AB:
        checks = (
            _preflight_check(
                "project_registered",
                True,
                "projeto consta no registro da fabrica",
                readiness.project_registry_ref,
            ),
            _preflight_check(
                "structured_protocol",
                True,
                f"{protocol.mode.value} usa o protocolo validado sem alocacao online",
                f"protocol:sha256:{protocol_digest(protocol)}",
            ),
        )
    else:
        approved = next(
            (
                tool
                for tool in homologated_tools
                if (tool.tool_id, tool.version) == (readiness.tool_id, readiness.tool_version)
            ),
            None,
        )
        required_population = (
            protocol.population.selection_size + protocol.population.confirmation_size
            if protocol.population is not None
            else 0
        )
        checks = (
            _preflight_check(
                "project_registered",
                True,
                "projeto consta no registro da fabrica",
                readiness.project_registry_ref,
            ),
            _preflight_check(
                "homologated_tool",
                approved is not None,
                "ferramenta e versao constam no registro homologado com licenca, validacao e adapter",
                approved.validation_ref if approved else None,
            ),
            _preflight_check(
                "tool_license",
                approved is not None,
                "licenca do artefato exato foi referenciada",
                approved.license_ref if approved else None,
            ),
            _preflight_check(
                "validated_sdk",
                approved is not None,
                "SDK e import adapter foram validados",
                f"{approved.sdk_ref}; {approved.import_adapter_ref}" if approved else None,
            ),
            _preflight_check(
                "instrumentation",
                readiness.instrumentation_ref is not None,
                "exposicao, unidade e metrica possuem instrumentacao verificavel",
                readiness.instrumentation_ref,
            ),
            _preflight_check(
                "hypothesis",
                bool(protocol.hypothesis.strip()),
                "hipotese foi pre-registrada",
                f"protocol:{protocol.experiment_id}",
            ),
            _preflight_check(
                "minimum_effect",
                protocol.adoption.min_effect.value > 0,
                "efeito minimo de adocao e maior que zero",
                f"protocol:{protocol.experiment_id}#adoption.min_effect",
            ),
            _preflight_check(
                "feasible_sample",
                readiness.available_population is not None
                and readiness.available_population >= required_population,
                f"populacao observada cobre as {required_population} unidades pre-registradas",
                readiness.population_evidence_ref,
            ),
            _preflight_check(
                "stopping_rule",
                protocol.stop_rule.kind is StopKind.FIXED_SAMPLE,
                "regra de parada fixa foi pre-registrada",
                f"protocol:{protocol.experiment_id}#stop_rule",
            ),
            _preflight_check(
                "authorization",
                readiness.authorization_ref is not None,
                "autorizacao para alocar trafego foi referenciada",
                readiness.authorization_ref,
            ),
            _preflight_check(
                "budget",
                readiness.available_budget_usd is not None
                and readiness.available_budget_usd >= protocol.budget.max_cost_usd.value,
                "orcamento observado cobre o teto pre-registrado",
                readiness.budget_evidence_ref,
            ),
        )
    missing = tuple(item.code for item in checks if not item.satisfied)
    return ProductExperimentPreflight(
        experiment_id=protocol.experiment_id,
        protocol_digest=protocol_digest(protocol),
        project_id=readiness.project_id,
        mode=protocol.mode,
        tool_id=readiness.tool_id,
        tool_version=readiness.tool_version,
        status=ProductPreflightStatus.NOT_VIABLE if missing else ProductPreflightStatus.VIABLE,
        checks=checks,
        missing=missing,
        alternative_mode=ExperimentMode.PROTOTYPE if missing else None,
        alternative_reason=(
            "validar a tarefa no menor prototipo sem alocar trafego de producao" if missing else None
        ),
        checked_at=checked_at,
    )


class ObservedAllocation(_Frozen):
    variant_id: Identifier
    units: int = Field(ge=0)


class ImportedUncertainty(_Frozen):
    lower: float
    upper: float
    confidence_level: float = Field(gt=0, lt=1)
    method: ShortText

    @model_validator(mode="after")
    def ordered_interval(self) -> ImportedUncertainty:
        if self.lower > self.upper:
            raise ValueError("uncertainty lower bound must not exceed upper bound")
        return self


class OnlineABImportedResult(_Frozen):
    """Opaque statistical result emitted by the homologated tool, never calculated here."""

    experiment_id: Identifier
    protocol_digest: Identifier
    tool_id: Identifier
    tool_version: Identifier
    result_ref: ShortText
    observed_allocation: tuple[ObservedAllocation, ...] = Field(min_length=2)
    allocation_mismatch_checked: Literal[True]
    allocation_mismatch_detected: bool
    uncertainty: ImportedUncertainty
    outcome: Outcome
    adopted_variant_id: Identifier | None = None
    imported_at: AwareDatetime

    @model_validator(mode="after")
    def fail_closed_result(self) -> OnlineABImportedResult:
        ids = [item.variant_id for item in self.observed_allocation]
        if len(ids) != len(set(ids)):
            raise ValueError("observed allocation must name each variant once")
        if (self.outcome is Outcome.ADOPT) != (self.adopted_variant_id is not None):
            raise ValueError("only an adopted imported result names an adopted variant")
        if self.allocation_mismatch_detected and self.outcome is Outcome.ADOPT:
            raise ValueError("allocation mismatch cannot promote a variant")
        return self


class OnlineABResultRecord(_Frozen):
    schema_version: Literal[1] = 1
    preflight: ProductExperimentPreflight
    homologated_tool: HomologatedExperimentTool
    imported_result: OnlineABImportedResult
    statistics_computed_by: Literal["homologated_tool"] = "homologated_tool"
    production_effects_executed_by_factory: Literal[False] = False


def import_online_ab_result(
    protocol: ExperimentProtocol,
    preflight: ProductExperimentPreflight,
    result: OnlineABImportedResult,
    homologated_tools: Sequence[HomologatedExperimentTool],
) -> OnlineABResultRecord:
    """Validate provenance of external online statistics; perform no statistical calculation."""

    digest = protocol_digest(protocol)
    if protocol.mode is not ExperimentMode.ONLINE_AB:
        raise ValueError("only online_ab accepts an imported online result")
    if preflight.status is not ProductPreflightStatus.VIABLE or preflight.protocol_digest != digest:
        raise ValueError("online result requires a viable preflight for the same protocol")
    if (result.experiment_id, result.protocol_digest) != (protocol.experiment_id, digest):
        raise ValueError("online result does not belong to the preflight protocol")
    if (result.tool_id, result.tool_version) != (preflight.tool_id, preflight.tool_version):
        raise ValueError("online result tool and version differ from the preflight")
    tool = next(
        (
            item
            for item in homologated_tools
            if (item.tool_id, item.version) == (result.tool_id, result.tool_version)
        ),
        None,
    )
    if tool is None:
        raise ValueError("online result tool and version are not homologated")
    expected_ids = {item.variant_id for item in protocol.variants}
    observed_ids = {item.variant_id for item in result.observed_allocation}
    if observed_ids != expected_ids:
        raise ValueError("observed allocation must cover every pre-registered variant")
    if result.adopted_variant_id is not None and result.adopted_variant_id not in protocol.candidate_ids:
        raise ValueError("imported adoption must name a pre-registered candidate")
    return OnlineABResultRecord(preflight=preflight, homologated_tool=tool, imported_result=result)


def protocol_digest(protocol: ExperimentProtocol) -> str:
    """SHA-256 of the whole protocol, tasks and answer keys included."""
    payload = json.dumps(protocol.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class FrozenProtocol(_Frozen):
    protocol: ExperimentProtocol
    digest: Identifier
    frozen_at: AwareDatetime


def freeze_protocol(protocol: ExperimentProtocol, *, frozen_at: AwareDatetime) -> FrozenProtocol:
    """Fix the digest before the first run; persist the result and stamp it on every observation."""
    if frozen_at >= protocol.validity.valid_until:
        raise ValueError("protocol is already expired")
    return FrozenProtocol(protocol=protocol, digest=protocol_digest(protocol), frozen_at=frozen_at)


class Observation(_Frozen):
    """One run of one variant on one task.

    A wrong or failed answer has score 0. ``score=None`` is only for a run that could not be
    evaluated; it invalidates the pair. Unknown cost, latency or safety stays ``None``.
    """

    protocol_digest: Identifier
    variant_id: Identifier
    variant_version: Identifier
    task_id: Identifier
    repetition: int = Field(ge=1)
    started_at: AwareDatetime
    execution_mode: RaceExecutionMode
    model_inference_executed: bool
    initial_state_ref: ShortText
    score: float | None = Field(default=None, ge=0, le=1)
    cost_usd: float | None = Field(default=None, ge=0)
    cost_quality: MetricQuality | None = None
    duration_ms: float | None = Field(default=None, ge=0)
    safety_violations: int | None = Field(default=None, ge=0)
    failure_kind: ObservationFailure = ObservationFailure.NONE

    @model_validator(mode="after")
    def check_failure_provenance(self) -> Observation:
        if self.failure_kind is ObservationFailure.INFRASTRUCTURE:
            if self.model_inference_executed or self.score is not None:
                raise ValueError("infrastructure failure must not count as model inference or model error")
        if self.failure_kind in {ObservationFailure.TRUNCATED, ObservationFailure.INCORRECT} and self.score != 0:
            raise ValueError("truncated and incorrect responses must have score zero")
        if self.failure_kind is ObservationFailure.EVALUATION and self.score is not None:
            raise ValueError("evaluation failure must invalidate the pair")
        return self


class Reason(_Frozen):
    code: Identifier
    detail: ShortText


class ArmEvidence(_Frozen):
    """Candidate against control in one split; bounds are one-sided at the corrected alpha."""

    variant_id: Identifier
    split: Split
    valid_pairs: int
    invalid_pairs: int
    acceptance_rate: float
    acceptance_lower: float
    control_acceptance_rate: float
    net_effect: float
    net_lower: float
    net_upper: float
    safety_violations: int
    cost_per_accepted_task_usd: float | None
    control_cost_per_accepted_task_usd: float | None
    p95_latency_ms: float
    control_p95_latency_ms: float
    cheaper_p_value: float
    faster_p_value: float


class ExperimentDecision(_Frozen):
    experiment_id: Identifier
    protocol_digest: Identifier
    outcome: Outcome
    selected_variant_id: Identifier | None = None
    adopted_variant_id: Identifier | None = None
    reasons: tuple[Reason, ...] = Field(min_length=1)
    evidence: tuple[ArmEvidence, ...] = ()
    alpha_per_variant: float
    known_cost_usd: float
    scope: LongText
    valid_until: AwareDatetime
    validity_condition: LongText
    rollback_ref: ShortText
    rollback_condition: LongText
    decided_at: AwareDatetime

    @model_validator(mode="after")
    def check_adoption(self) -> ExperimentDecision:
        if (self.outcome is Outcome.ADOPT) != (self.adopted_variant_id is not None):
            raise ValueError("only an adopt decision names an adopted variant")
        confirmed = {arm.variant_id for arm in self.evidence if arm.split is Split.CONFIRMATION}
        if self.adopted_variant_id is not None and self.adopted_variant_id not in confirmed:
            raise ValueError("adoption requires confirmation evidence")
        return self


class ExperimentDecisionRecord(_Frozen):
    """Portable proof consumed by planning, not an instruction to change production.

    The frozen protocol and observations deliberately travel with the decision.  A consumer can
    therefore recompute both the protocol digest and the decision instead of trusting a summary
    written by a CLI or copied between machines.
    """

    schema_version: int = Field(default=1, ge=1, le=1)
    frozen_protocol: FrozenProtocol
    observations: tuple[Observation, ...] = Field(min_length=1)
    decision: ExperimentDecision
    recorded_at: AwareDatetime


class ExperimentEvidenceDiagnostic(_Frozen):
    """Non-fatal reason why one experiment artifact was not planning evidence."""

    code: Identifier
    reference: str
    detail: str


class PlanningExperimentEvidence(_Frozen):
    """Bounded, routing-neutral projection of a verified experiment decision."""

    reference: str
    artifact_ref: str
    experiment_id: Identifier
    protocol_digest: Identifier
    outcome: Outcome
    question: LongText
    scope: LongText
    result: LongText
    valid_until: AwareDatetime
    validity_condition: LongText
    candidate_change: str = ""
    previous_value: str = ""
    rollback_condition: str = ""
    rollback_ref: str = ""
    smallest_next_experiment: str = ""
    decided_at: AwareDatetime


# --- exact statistics (stdlib only) ---------------------------------------------------------


def _binomial_cdf(k: int, n: int, p: float) -> float:
    log_n = math.lgamma(n + 1)
    return math.fsum(
        math.exp(
            log_n - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * math.log(p) + (n - i) * math.log1p(-p)
        )
        for i in range(k + 1)
    )


def _upper_bound(successes: int, n: int, alpha: float) -> float:
    """One-sided Clopper-Pearson upper bound; honest even with zero events."""
    if successes >= n:
        return 1.0
    low, high = successes / n, 1.0
    for _ in range(50):
        middle = (low + high) / 2
        if _binomial_cdf(successes, n, middle) > alpha:
            low = middle
        else:
            high = middle
    return high


def _lower_bound(successes: int, n: int, alpha: float) -> float:
    return 1.0 - _upper_bound(n - successes, n, alpha)


def _net_bounds(gains: int, losses: int, n: int, alpha: float) -> tuple[float, float]:
    """Bounds for P(gain) - P(loss); alpha is shared by the two rates."""
    half = alpha / 2
    return (
        _lower_bound(gains, n, half) - _upper_bound(losses, n, half),
        _upper_bound(gains, n, half) - _lower_bound(losses, n, half),
    )


def _sign_test(wins: int, n: int) -> float:
    """P(at least ``wins`` of ``n``) under no difference; ties count against the candidate."""
    return sum(math.comb(n, i) for i in range(wins, n + 1)) / (1 << n)


# --- decision -------------------------------------------------------------------------------


class _Stop(Exception):
    """Ends the evaluation with a non-adopting outcome."""

    def __init__(self, outcome: Outcome, code: str, detail: str) -> None:
        super().__init__(code)
        self.outcome = outcome
        self.reason = Reason(code=code, detail=detail[:512])


@dataclass(frozen=True)
class _TaskResult:
    """Repetitions of one arm on one task, already aggregated: the task is the sampling unit."""

    accepted: bool
    cost: float
    latency: float
    durations: tuple[float, ...]


_Runs = dict[tuple[str, str], list[Observation]]


def _check_integrity(frozen: FrozenProtocol, observations: Sequence[Observation], decided_at: AwareDatetime) -> None:
    protocol = frozen.protocol
    if protocol_digest(protocol) != frozen.digest:
        raise _Stop(Outcome.INVALID, "protocol_changed", "protocolo, tarefas ou gabarito mudaram apos o digest")
    versions = {variant.variant_id: variant.version for variant in protocol.variants}
    tasks = {task.task_id for task in protocol.tasks}
    seen: set[tuple[str, str, int]] = set()
    for item in observations:
        key = (item.variant_id, item.task_id, item.repetition)
        label = f"{item.variant_id}/{item.task_id}/{item.repetition}"
        if item.protocol_digest != frozen.digest:
            raise _Stop(Outcome.INVALID, "digest_mismatch", f"observacao de outro protocolo: {label}")
        if versions.get(item.variant_id) != item.variant_version or item.task_id not in tasks:
            raise _Stop(Outcome.INVALID, "unplanned_run", f"variante, versao ou tarefa fora do protocolo: {label}")
        if key in seen or item.repetition > protocol.sample.repetitions.value:
            raise _Stop(Outcome.INVALID, "extra_run", f"execucao repetida ou alem do planejado: {label}")
        if not frozen.frozen_at <= item.started_at <= decided_at:
            raise _Stop(Outcome.INVALID, "run_outside_window", f"execucao antes do digest ou depois da decisao: {label}")
        if item.execution_mode is not RaceExecutionMode.LIVE:
            raise _Stop(Outcome.INVALID, "not_live", f"simulacao ou validator-only nao e evidencia: {label}")
        if not item.model_inference_executed and item.failure_kind is not ObservationFailure.INFRASTRUCTURE:
            raise _Stop(Outcome.INVALID, "not_live", f"execucao sem inferencia real: {label}")
        seen.add(key)


def _known_cost(observations: Iterable[Observation]) -> float:
    return math.fsum(item.cost_usd or 0.0 for item in observations)


def _check_spending(protocol: ExperimentProtocol, observations: Sequence[Observation]) -> None:
    for item in observations:
        # An infrastructure failure invalidates its paired unit.  The executor's conservative
        # reservation still charges it, but an unknown provider charge is not model evidence.
        if item.failure_kind is ObservationFailure.INFRASTRUCTURE:
            continue
        if item.cost_usd is None or item.cost_quality is not MetricQuality.OBSERVED:
            raise _Stop(
                Outcome.INCONCLUSIVE, "cost_not_measured", f"custo sem medicao em {item.variant_id}/{item.task_id}"
            )
    spent, ceiling = _known_cost(observations), protocol.budget.max_cost_usd.value
    if spent > ceiling:
        raise _Stop(Outcome.INCONCLUSIVE, "budget_exceeded", f"gasto {spent:.6f} acima do teto {ceiling:.6f} USD")


def _aggregate(runs: Sequence[Observation], task: ExperimentTask, threshold: float) -> _TaskResult | None:
    """None when the pair cannot be used: unevaluated run or different initial state."""
    scores = [run.score for run in runs if run.score is not None]
    if len(scores) != len(runs) or any(run.initial_state_ref != task.initial_state_ref for run in runs):
        return None
    durations = tuple(run.duration_ms for run in runs if run.duration_ms is not None)
    if len(durations) != len(runs):
        raise _Stop(Outcome.INCONCLUSIVE, "latency_not_measured", f"latencia ausente em {task.task_id}")
    return _TaskResult(
        accepted=math.fsum(scores) / len(scores) >= threshold,
        cost=_known_cost(runs),
        latency=math.fsum(durations) / len(durations),
        durations=durations,
    )


def _cost_per_accepted(results: Sequence[_TaskResult]) -> float | None:
    accepted = sum(result.accepted for result in results)
    return math.fsum(result.cost for result in results) / accepted if accepted else None


def _p95(results: Sequence[_TaskResult]) -> float:
    values = sorted(value for result in results for value in result.durations)
    return values[math.ceil(0.95 * len(values)) - 1]


def _compare(protocol: ExperimentProtocol, runs: _Runs, variant_id: str, split: Split) -> ArmEvidence:
    tasks = protocol.split_tasks(split)
    planned = protocol.sample.repetitions.value
    arms = (variant_id, protocol.control_id)
    # Completeness first, so an early look reveals no effect.
    if any(len(runs.get((arm, task.task_id), ())) < planned for arm in arms for task in tasks):
        raise _Stop(
            Outcome.INCONCLUSIVE, f"{split.value}_incomplete",
            f"analise antecipada: faltam execucoes planejadas de {variant_id} ou do controle",
        )
    threshold = protocol.primary_metric.acceptance_score.value
    pairs: list[tuple[_TaskResult, _TaskResult]] = []
    safety: list[int | None] = []
    for task in tasks:
        candidate_runs = runs[(variant_id, task.task_id)]
        candidate = _aggregate(candidate_runs, task, threshold)
        control = _aggregate(runs[(protocol.control_id, task.task_id)], task, threshold)
        if candidate is None or control is None:
            continue
        pairs.append((candidate, control))
        safety.extend(run.safety_violations for run in candidate_runs)
    n, invalid = len(pairs), len(tasks) - len(pairs)
    if not n or invalid / len(tasks) > protocol.sample.max_invalid_pair_ratio.value:
        raise _Stop(Outcome.INVALID, "too_many_invalid_pairs", f"{invalid} de {len(tasks)} pares invalidos")
    if split is Split.CONFIRMATION and n < protocol.sample.min_confirmation_units.value:
        raise _Stop(Outcome.INCONCLUSIVE, "sample_too_small", f"so {n} pares validos na confirmacao")
    if any(value is None for value in safety):
        raise _Stop(Outcome.INCONCLUSIVE, "safety_not_measured", f"seguranca nao avaliada em {variant_id}")

    alpha = protocol.alpha_per_variant
    candidates, controls = [pair[0] for pair in pairs], [pair[1] for pair in pairs]
    accepted = sum(result.accepted for result in candidates)
    gains = sum(a.accepted and not b.accepted for a, b in pairs)
    losses = sum(b.accepted and not a.accepted for a, b in pairs)
    net_lower, net_upper = _net_bounds(gains, losses, n, alpha)
    return ArmEvidence(
        variant_id=variant_id, split=split, valid_pairs=n, invalid_pairs=invalid,
        acceptance_rate=accepted / n, acceptance_lower=_lower_bound(accepted, n, alpha),
        control_acceptance_rate=sum(result.accepted for result in controls) / n,
        net_effect=(gains - losses) / n, net_lower=net_lower, net_upper=net_upper,
        safety_violations=sum(value or 0 for value in safety),
        cost_per_accepted_task_usd=_cost_per_accepted(candidates),
        control_cost_per_accepted_task_usd=_cost_per_accepted(controls),
        p95_latency_ms=_p95(candidates), control_p95_latency_ms=_p95(controls),
        cheaper_p_value=_sign_test(sum(a.cost < b.cost for a, b in pairs), n),
        faster_p_value=_sign_test(sum(a.latency < b.latency for a, b in pairs), n),
    )


def _limit_breach(limits: Limits, arm: ArmEvidence) -> Reason | None:
    """Observed regressions, in order: quality, loss, safety, and only then cost and latency."""
    cost = arm.cost_per_accepted_task_usd
    checks = (
        (arm.acceptance_rate < limits.min_acceptance_rate.value, "quality_below_minimum",
         f"aceitacao {arm.acceptance_rate:.3f}"),
        (arm.net_effect < -limits.max_quality_loss.value, "quality_loss", f"efeito liquido {arm.net_effect:.3f}"),
        (arm.safety_violations > limits.max_safety_violations.value, "safety_limit",
         f"{arm.safety_violations} violacoes"),
        (cost is None or cost > limits.max_cost_per_accepted_task_usd.value, "cost_limit",
         f"custo por tarefa aceita {cost}"),
        (arm.p95_latency_ms > limits.max_p95_latency_ms.value, "latency_limit", f"p95 {arm.p95_latency_ms:.1f} ms"),
    )
    return next(
        (Reason(code=code, detail=f"{arm.variant_id} ({arm.split.value}): {detail}")
         for failed, code, detail in checks if failed),
        None,
    )


def _saving(candidate: float | None, control: float | None) -> float:
    return 1 - candidate / control if candidate is not None and control else 0.0


def _missing_evidence(protocol: ExperimentProtocol, arm: ArmEvidence) -> Reason | None:
    """No limit was broken, but the uncertainty still allows a breach or no benefit."""
    limits, adoption, alpha = protocol.limits, protocol.adoption, protocol.alpha_per_variant
    if arm.acceptance_lower < limits.min_acceptance_rate.value:
        return Reason(code="quality_uncertain", detail=f"limite inferior da aceitacao {arm.acceptance_lower:.3f}")
    if arm.net_lower < -limits.max_quality_loss.value:
        return Reason(code="loss_uncertain", detail=f"limite inferior do efeito {arm.net_lower:.3f}")
    if adoption.benefit is Benefit.QUALITY:
        proven, detail = arm.net_lower > adoption.min_effect.value, f"limite inferior do ganho {arm.net_lower:.3f}"
    else:
        if adoption.benefit is Benefit.COST:
            saving = _saving(arm.cost_per_accepted_task_usd, arm.control_cost_per_accepted_task_usd)
            p_value = arm.cheaper_p_value
        else:
            saving, p_value = _saving(arm.p95_latency_ms, arm.control_p95_latency_ms), arm.faster_p_value
        proven = saving > 0 and saving >= adoption.min_effect.value and p_value <= alpha
        detail = f"economia {saving:.3f}, p={p_value:.4f}, alfa={alpha:.4f}"
    return None if proven else Reason(code="benefit_not_shown", detail=detail)


def _rank(benefit: Benefit, arm: ArmEvidence) -> tuple[float, float, float, str]:
    cost = math.inf if arm.cost_per_accepted_task_usd is None else arm.cost_per_accepted_task_usd
    quality, latency = -arm.acceptance_rate, arm.p95_latency_ms
    if benefit is Benefit.QUALITY:
        return quality, cost, latency, arm.variant_id
    if benefit is Benefit.COST:
        return cost, latency, quality, arm.variant_id
    return latency, cost, quality, arm.variant_id


def decide(
    frozen: FrozenProtocol, observations: Sequence[Observation], *, decided_at: AwareDatetime
) -> ExperimentDecision:
    """Deterministic decision. With only the selection runs, names the variant to confirm."""
    protocol = frozen.protocol
    evidence: list[ArmEvidence] = []
    selected: str | None = None
    try:
        _check_integrity(frozen, observations, decided_at)
        if protocol.comparison_unit is not ComparisonUnit.TASK:
            raise _Stop(
                Outcome.INCONCLUSIVE, "external_analysis_required",
                "populacao exige a estatistica da ferramenta homologada; esta regra so decide pares por tarefa",
            )
        if decided_at >= protocol.validity.valid_until:
            raise _Stop(Outcome.INCONCLUSIVE, "protocol_expired", "validade do protocolo encerrada")
        _check_spending(protocol, observations)
        runs: _Runs = {}
        for item in observations:
            runs.setdefault((item.variant_id, item.task_id), []).append(item)

        evidence += [_compare(protocol, runs, arm, Split.SELECTION) for arm in protocol.candidate_ids]
        breaches = [_limit_breach(protocol.limits, arm) for arm in evidence]
        eligible = [arm for arm, breach in zip(evidence, breaches, strict=True) if breach is None]
        reasons = tuple(breach for breach in breaches if breach is not None)
        outcome = Outcome.REJECT
        if eligible:
            # Selection alone names the finalist; confirmation never re-picks among variants.
            selected = min(eligible, key=lambda arm: _rank(protocol.adoption.benefit, arm)).variant_id
            confirmed = _compare(protocol, runs, selected, Split.CONFIRMATION)
            evidence.append(confirmed)
            if (breach := _limit_breach(protocol.limits, confirmed)) is not None:
                reasons = (breach,)
            elif (gap := _missing_evidence(protocol, confirmed)) is not None:
                outcome, reasons = Outcome.INCONCLUSIVE, (gap,)
            else:
                outcome = Outcome.ADOPT
                reasons = (Reason(code="adoption_condition_met", detail=f"{selected} confirmada em amostra separada"),)
    except _Stop as stop:
        outcome, reasons = stop.outcome, (stop.reason,)
    return ExperimentDecision(
        experiment_id=protocol.experiment_id, protocol_digest=frozen.digest, outcome=outcome,
        selected_variant_id=selected, adopted_variant_id=selected if outcome is Outcome.ADOPT else None,
        reasons=reasons, evidence=tuple(evidence), alpha_per_variant=protocol.alpha_per_variant,
        known_cost_usd=_known_cost(observations), scope=protocol.adoption.scope,
        valid_until=protocol.validity.valid_until, validity_condition=protocol.validity.condition,
        rollback_ref=protocol.reversion.rollback_ref, rollback_condition=protocol.reversion.condition,
        decided_at=decided_at,
    )


def build_decision_record(
    frozen: FrozenProtocol,
    observations: Sequence[Observation],
    *,
    decided_at: AwareDatetime,
    recorded_at: AwareDatetime | None = None,
) -> ExperimentDecisionRecord:
    """Build a self-verifying record from empirical observations."""

    runs = tuple(observations)
    if not runs:
        raise ValueError("a planning decision record requires at least one experiment observation")
    decision = decide(frozen, runs, decided_at=decided_at)
    return ExperimentDecisionRecord(
        frozen_protocol=frozen,
        observations=runs,
        decision=decision,
        recorded_at=recorded_at or decided_at,
    )


def write_decision_record(path: Path, record: ExperimentDecisionRecord) -> Path:
    """Persist a decision proof atomically; callers choose the factory-owned store."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(record.model_dump_json(indent=2), encoding="utf-8")
    temporary.replace(target)
    return target


def default_decision_directory(factory_root: Path | None = None) -> Path:
    """The factory store, intentionally independent from an external project's checkout."""

    root = Path(factory_root) if factory_root is not None else Path(__file__).resolve().parents[2]
    return root / ".factory" / "benchmarks" / "experiment_decisions"


def publish_decision_record(
    frozen: FrozenProtocol,
    observations: Sequence[Observation],
    *,
    decided_at: AwareDatetime,
    factory_root: Path | None = None,
) -> Path:
    """Write the latest proof for a protocol to the canonical factory evidence store."""

    record = build_decision_record(frozen, observations, decided_at=decided_at)
    target = default_decision_directory(factory_root) / f"{frozen.digest}.decision.json"
    return write_decision_record(target, record)


def _artifact_reference(record: ExperimentDecisionRecord) -> str:
    decision = record.decision
    return f"experiment:{decision.experiment_id}@sha256:{decision.protocol_digest}"


def _variant_value(protocol: ExperimentProtocol, variant_id: str | None) -> str:
    if variant_id is None:
        return ""
    variant = next((item for item in protocol.variants if item.variant_id == variant_id), None)
    return "" if variant is None else f"{variant.artifact_ref}@{variant.version}"


def _reason_text(decision: ExperimentDecision) -> str:
    return "; ".join(f"{reason.code}: {reason.detail}" for reason in decision.reasons)


def _next_experiment(record: ExperimentDecisionRecord) -> str:
    protocol = record.frozen_protocol.protocol
    observed = {
        (item.variant_id, item.task_id, item.repetition)
        for item in record.observations
    }
    planned = {
        (variant.variant_id, task.task_id, repetition)
        for variant in protocol.variants
        for task in protocol.tasks
        for repetition in range(1, protocol.sample.repetitions.value + 1)
    }
    if missing := len(planned - observed):
        return f"completar as {missing} celulas restantes do protocolo pre-registrado, sem olhar efeito parcial"
    return (
        "pre-registrar a menor confirmacao adicional com tarefas ineditas capaz de resolver os limites "
        "de incerteza; nao reutilizar a amostra de selecao"
    )


def _project_record(record: ExperimentDecisionRecord, artifact: Path) -> PlanningExperimentEvidence:
    frozen, decision = record.frozen_protocol, record.decision
    protocol = frozen.protocol
    previous = _variant_value(protocol, protocol.control_id)
    candidate = _variant_value(protocol, decision.adopted_variant_id)
    if decision.outcome is Outcome.ADOPT:
        result = f"adopt {decision.adopted_variant_id}: {_reason_text(decision)}"
        change = f"em {decision.scope}, trocar {previous} por {candidate} como mudanca candidata"
    elif decision.outcome is Outcome.REJECT:
        result = f"reject; manter {previous}: {_reason_text(decision)}"
        change = ""
    else:
        result = f"inconclusive: {_reason_text(decision)}"
        change = ""
    return PlanningExperimentEvidence(
        reference=_artifact_reference(record),
        artifact_ref=str(artifact),
        experiment_id=decision.experiment_id,
        protocol_digest=decision.protocol_digest,
        outcome=decision.outcome,
        question=protocol.question,
        scope=decision.scope,
        result=result,
        valid_until=decision.valid_until,
        validity_condition=decision.validity_condition,
        candidate_change=change,
        previous_value=previous if decision.outcome is Outcome.ADOPT else "",
        rollback_condition=decision.rollback_condition if decision.outcome is Outcome.ADOPT else "",
        rollback_ref=decision.rollback_ref if decision.outcome is Outcome.ADOPT else "",
        smallest_next_experiment=_next_experiment(record) if decision.outcome is Outcome.INCONCLUSIVE else "",
        decided_at=decision.decided_at,
    )


def _load_verified_record(path: Path) -> ExperimentDecisionRecord:
    payload = json.loads(path.read_text(encoding="utf-8"))
    record = ExperimentDecisionRecord.model_validate(payload)
    frozen, decision = record.frozen_protocol, record.decision
    if protocol_digest(frozen.protocol) != frozen.digest or decision.protocol_digest != frozen.digest:
        raise ValueError("protocol_digest_mismatch")
    recomputed = decide(frozen, record.observations, decided_at=decision.decided_at)
    if recomputed != decision:
        raise ValueError("decision_recomputation_mismatch")
    return record


def load_planning_experiment_evidence(
    factory_root: Path | None = None,
    *,
    now: AwareDatetime | None = None,
    limit: int = 5,
) -> tuple[list[PlanningExperimentEvidence], list[ExperimentEvidenceDiagnostic]]:
    """Load recent verified decisions without ever blocking planning.

    Invalid, expired and non-empirical records are diagnostics, not evidence.  The returned list is
    bounded before prompt rendering so an accumulated benchmark history cannot consume the context.
    """

    directory = default_decision_directory(factory_root)
    moment = now or datetime.now(UTC)
    diagnostics: list[ExperimentEvidenceDiagnostic] = []
    evidence: list[PlanningExperimentEvidence] = []
    if not directory.is_dir():
        diagnostics.append(ExperimentEvidenceDiagnostic(
            code="experiment_store_missing",
            reference=str(directory),
            detail="diretorio de decisoes de experimento ausente; planejamento segue sem evidencia empirica",
        ))
        return evidence, diagnostics
    paths = sorted(directory.glob("*.decision.json"))
    if not paths:
        diagnostics.append(ExperimentEvidenceDiagnostic(
            code="experiment_decisions_absent",
            reference=str(directory),
            detail="nenhuma decisao de experimento publicada; planejamento segue sem evidencia empirica",
        ))
        return evidence, diagnostics
    for path in paths:
        try:
            record = _load_verified_record(path)
            decision = record.decision
            if decision.outcome is Outcome.INVALID:
                raise ValueError("invalid_experiment_result")
            if decision.valid_until <= moment:
                raise ValueError("experiment_result_expired")
            evidence.append(_project_record(record, path))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            detail = str(exc) or type(exc).__name__
            code = (
                "experiment_digest_mismatch" if "digest" in detail or "recomputation" in detail
                else "experiment_result_expired" if "expired" in detail
                else "experiment_result_invalid" if "invalid_experiment" in detail
                else "experiment_artifact_corrupt"
            )
            diagnostics.append(ExperimentEvidenceDiagnostic(
                code=code,
                reference=str(path),
                detail=detail[:500],
            ))
    evidence.sort(key=lambda item: (item.decided_at, item.reference), reverse=True)
    return evidence[:max(0, limit)], diagnostics
