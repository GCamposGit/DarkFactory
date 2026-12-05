"""Resume the authorized documentary publication of PR 821.

The owner allowed one destination: Claude/Anthropic, read-only, for the pinned
documentary diff. Quota at or below the floor, or any other provider, stays a
resumable route wait. This module does not launch the gate, merge the PR, or
change USR-449, USR-450 or USR-451.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Callable, Literal, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field

from core.harness.markers import MARKER_HARNESS_PASS
from core.line.agent_cli import AgentRequest, AgentResult, run_agent
from core.line.recovery_receipt import route_family
from core.line.route_wait import RouteWaiter
from core.line.routing import pick
from core.line.stage_review import ReviewVerdict
from core.projects.models import ProjectDescriptor
from core.roadmap.quality_plan import reject_feature_status_writes
from core.workflow.control_contracts import StageResult

logger = logging.getLogger(__name__)

AUTHORIZED_PR_NUMBER = 821
AUTHORIZED_HEAD = "5b63ec680fb83a98bbff9e6bcbe9337284db65c8"
AUTHORIZED_DIFF_SHA256 = "75e7ac4da3278c2de978a3ef286df8acadad44d91f37d457367f51afc7f0231b"
AUTHORIZED_HARNESS = "claude"
IMPLEMENTING_HARNESS = "codex"
PUBLICATION_TICKET = "USR-453"
_EXCLUDED_HARNESSES = ("openrouter", "grok", "antigravity", "codex")
_GATE_ARGV = ("python", "core/harness/runner.py", "--profile", "full")
_DOCUMENTARY_PATHS = (
    ".factory/research/20261101_continuous_quality_loops/",
    ".factory/roadmap/darkfac.json",
    "docs/manual/dicionario_dados.md",
    "docs/FASE_ATUAL.md",
)
PublicationAction = Literal[
    "recovered",
    "reconcile_incomplete",
    "route_wait",
    "gate_wait",
    "scope_refused",
    "documentary_changes",
    "review_invalid",
    "wait_ci",
    "ready_to_merge",
]

PickFn = Callable[..., Optional[tuple[str, Optional[str]]]]
RunAgentFn = Callable[[AgentRequest], AgentResult]


class PublicationRefusal(RuntimeError):
    """The caller asked for an effect outside the authorized documentary PR."""


class PrObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: int
    head_sha: str
    diff_text: str
    merged: bool = False
    merge_sha: str | None = None
    draft: bool = True
    closed: bool = False
    ci_green: bool = False


class GateObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_sha: str
    tree_sha: str
    cache_valid: bool = False
    cache_tree_sha: str = ""
    cache_marker: str = ""
    checks_executed: int = 0
    discovered_count: int = 0
    local_can_run: bool = False
    suite_locked_on_host: bool = False


class GatePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["reuse", "wait_host", "remote_required", "local"]
    repeat_suite: bool = False
    argv: tuple[str, ...] = ()


class ReviewRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    harness: str
    model: str | None = None
    family: str
    diff_sha256: str
    verdict: Literal["approve", "changes_required"] | None = None
    transmitted: bool = False


class PublicationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: PublicationAction
    merge_sha: str | None = None
    effects: list[str] = Field(default_factory=list)
    outcome: str = ""
    cause_code: str = ""
    gate: GatePlan
    review: ReviewRecord | None = None
    feature_statuses: dict[str, str] = Field(default_factory=dict)


def diff_sha256(diff_text: str) -> str:
    return hashlib.sha256(diff_text.encode("utf-8")).hexdigest()


def paths_in_documentary_scope(paths: list[str]) -> bool:
    """True when every path belongs to the authorized documentary diff."""

    if not paths:
        return False
    for path in paths:
        normalized = _normalize_repo_path(path)
        if not any(
            normalized == allowed.rstrip("/") or normalized.startswith(allowed)
            for allowed in _DOCUMENTARY_PATHS
        ):
            return False
    return True


def _normalize_repo_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def plan_gate(observation: GateObservation) -> GatePlan:
    """Choose a full-gate action. A valid cached PASS is not run again."""

    reusable = (
        observation.cache_valid
        and observation.cache_tree_sha == observation.tree_sha
        and observation.cache_marker == MARKER_HARNESS_PASS
        and observation.checks_executed >= 1
        and observation.discovered_count > 0
    )
    if reusable:
        return GatePlan(action="reuse", repeat_suite=False, argv=())
    if observation.suite_locked_on_host:
        return GatePlan(action="wait_host", repeat_suite=False, argv=())
    if not observation.local_can_run:
        return GatePlan(action="remote_required", repeat_suite=False, argv=_GATE_ARGV + ("--remote-required",))
    return GatePlan(action="local", repeat_suite=False, argv=_GATE_ARGV)


def consult_documentary_review(
    *,
    project: ProjectDescriptor,
    run_id: str,
    pick_fn: PickFn | None = None,
    waiter: RouteWaiter | None = None,
) -> tuple[str, str | None] | StageResult:
    """Ask the official router for Claude only. Anything else is a route wait."""

    choose = pick_fn or pick
    route = choose(
        "review",
        ["harness:claude"],
        implementing_harness=IMPLEMENTING_HARNESS,
        mode="read",
        execution_context="headless",
        exclude=_EXCLUDED_HARNESSES,
    )
    if route is not None and _bare(route[0]) == AUTHORIZED_HARNESS:
        return AUTHORIZED_HARNESS, route[1]
    logger.info("documentary review has no eligible Claude route; waiting without another provider")
    hold = waiter or RouteWaiter()
    return hold.no_route_result(
        "review",
        project,
        run_id,
        host_caps=["harness:claude"],
        mode="read",
        implementing_harness=IMPLEMENTING_HARNESS,
        exclude=_EXCLUDED_HARNESSES,
    )


def resume_documentary_publication(
    pr: PrObservation,
    gate: GateObservation,
    *,
    project: ProjectDescriptor,
    run_id: str,
    cwd: Path,
    feature_statuses: Mapping[str, str],
    proposed_fix_paths: list[str] | None = None,
    allowed_diff_hashes: frozenset[str] | None = None,
    pick_fn: PickFn | None = None,
    run_agent_fn: RunAgentFn | None = None,
    waiter: RouteWaiter | None = None,
) -> PublicationDecision:
    """Reconcile PR 821 and return the next effect. Callers perform git and the gate."""

    statuses = dict(feature_statuses)
    gate_plan = plan_gate(gate)
    allowed = allowed_diff_hashes if allowed_diff_hashes is not None else frozenset({AUTHORIZED_DIFF_SHA256})

    if pr.number != AUTHORIZED_PR_NUMBER:
        return _decision("scope_refused", gate_plan, statuses, cause_code="pr_outside_authorization")
    if pr.merged:
        if not pr.merge_sha:
            return _decision("reconcile_incomplete", gate_plan, statuses, cause_code="merge_sha_missing")
        return _decision("recovered", gate_plan, statuses, merge_sha=pr.merge_sha, cause_code="already_on_main")

    consulted = consult_documentary_review(project=project, run_id=run_id, pick_fn=pick_fn, waiter=waiter)
    if isinstance(consulted, StageResult):
        return _decision(
            "route_wait",
            gate_plan,
            statuses,
            outcome=consulted.outcome,
            cause_code=consulted.cause_code or "no_route_available",
        )

    if gate_plan.action != "reuse":
        return _decision("gate_wait", gate_plan, statuses, cause_code=f"gate:{gate_plan.action}")

    observed = diff_sha256(pr.diff_text)
    if observed not in allowed or not pr.diff_text:
        return _decision("scope_refused", gate_plan, statuses, cause_code="diff_hash_mismatch")
    if proposed_fix_paths is not None and not paths_in_documentary_scope(proposed_fix_paths):
        return _decision("scope_refused", gate_plan, statuses, cause_code="fix_outside_documentary_scope")

    harness, model = consulted
    request = AgentRequest(
        prompt=_prompt(observed),
        cwd=cwd,
        mode="read",
        harness=harness,
        model=model,
        output_schema=ReviewVerdict.model_json_schema(),
        ticket_id=PUBLICATION_TICKET,
    )
    invoke = run_agent_fn or run_agent
    result = invoke(request)
    review = _review_record(result, model, observed)
    verdict = _parse_verdict(result.text)
    review = review.model_copy(update={"verdict": None if verdict is None else verdict.verdict})
    if verdict is None:
        return _decision("review_invalid", gate_plan, statuses, review=review, cause_code="verdict_unreadable")
    if verdict.verdict == "changes_required":
        return _decision("documentary_changes", gate_plan, statuses, review=review, cause_code="changes_required")
    if not pr.ci_green:
        return _decision("wait_ci", gate_plan, statuses, review=review, cause_code="ci_not_green")
    return _decision(
        "ready_to_merge",
        gate_plan,
        statuses,
        review=review,
        effects=_merge_effects(pr),
        cause_code="review_and_ci_green",
    )


def _merge_effects(pr: PrObservation) -> list[str]:
    effects: list[str] = []
    if pr.closed:
        effects.append("reopen")
    if pr.draft:
        effects.append("undraft")
    effects.append("squash_merge")
    return effects


def _review_record(result: AgentResult, route_model: str | None, digest: str) -> ReviewRecord:
    model = result.model or route_model
    return ReviewRecord(
        harness=AUTHORIZED_HARNESS,
        model=model,
        family=route_family(AUTHORIZED_HARNESS, model),
        diff_sha256=digest,
        transmitted=True,
    )


def _parse_verdict(text: str) -> ReviewVerdict | None:
    try:
        return ReviewVerdict.model_validate_json(text)
    except ValueError:
        return None


def _prompt(digest: str) -> str:
    return (
        "Revise somente o diff documental autorizado do PR 821. "
        f"O sha256 do diff e {digest}. "
        "Responda com o JSON ReviewVerdict. Nao peca codigo de produto."
    )


def _decision(
    action: PublicationAction,
    gate: GatePlan,
    statuses: Mapping[str, str],
    *,
    merge_sha: str | None = None,
    effects: list[str] | None = None,
    outcome: str = "",
    cause_code: str = "",
    review: ReviewRecord | None = None,
) -> PublicationDecision:
    if effects and ("bypass" in effects or "admin_merge" in effects):
        raise PublicationRefusal("squash merge cannot carry a bypass")
    published = dict(statuses)
    reject_feature_status_writes(statuses, published)
    return PublicationDecision(
        action=action,
        merge_sha=merge_sha,
        effects=list(effects or []),
        outcome=outcome,
        cause_code=cause_code,
        gate=gate,
        review=review,
        feature_statuses=published,
    )


def _bare(harness: str) -> str:
    return harness.split(":", 1)[1] if harness.startswith("harness:") else harness
