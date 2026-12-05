"""Authorized documentary resume for PR 821 stays on Claude and does not repeat effects."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.harness.markers import MARKER_HARNESS_PASS
from core.line.agent_cli import AgentRequest, AgentResult
from core.line.documentary_publication import (
    AUTHORIZED_DIFF_SHA256,
    AUTHORIZED_HEAD,
    AUTHORIZED_PR_NUMBER,
    GateObservation,
    PrObservation,
    consult_documentary_review,
    diff_sha256,
    paths_in_documentary_scope,
    plan_gate,
    resume_documentary_publication,
)
from core.line.route_wait import RouteWaiter
from core.line.stage_review import ReviewVerdict
from core.projects.models import ProjectDescriptor
from core.roadmap.quality_plan import FeatureStatusDrift, reject_feature_status_writes

ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)
STATUSES = {"USR-449": "implementing", "USR-450": "planned", "USR-451": "planned"}


def _project() -> ProjectDescriptor:
    return ProjectDescriptor(id="darkfac", name="DarkFac")


def _waiter() -> RouteWaiter:
    def _human(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("route wait must not park on a human")

    return RouteWaiter(
        clock=lambda: NOW,
        run_started_at=lambda _run: NOW - timedelta(minutes=5),
        earliest=lambda *_args, **_kwargs: NOW + timedelta(minutes=20),
        request_human=_human,
    )


def _gate(**overrides: object) -> GateObservation:
    payload: dict[str, object] = {
        "candidate_sha": AUTHORIZED_HEAD,
        "tree_sha": "tree-1",
        "cache_valid": True,
        "cache_tree_sha": "tree-1",
        "cache_marker": MARKER_HARNESS_PASS,
        "checks_executed": 3,
        "discovered_count": 12,
        "local_can_run": False,
        "suite_locked_on_host": False,
    }
    payload.update(overrides)
    return GateObservation.model_validate(payload)


def _pr(**overrides: object) -> PrObservation:
    payload: dict[str, object] = {
        "number": AUTHORIZED_PR_NUMBER,
        "head_sha": AUTHORIZED_HEAD,
        "diff_text": "documentary-diff",
        "draft": True,
        "closed": True,
        "ci_green": True,
    }
    payload.update(overrides)
    return PrObservation.model_validate(payload)


def _resume(pr: PrObservation, gate: GateObservation, *, pick_fn, run_agent_fn=None, **kwargs: object):
    return resume_documentary_publication(
        pr,
        gate,
        project=_project(),
        run_id="USR-453",
        cwd=ROOT,
        feature_statuses=STATUSES,
        allowed_diff_hashes=frozenset({diff_sha256(pr.diff_text)}),
        pick_fn=pick_fn,
        run_agent_fn=run_agent_fn,
        waiter=_waiter(),
        **kwargs,
    )


def test_merged_pr_returns_sha_without_asking_for_a_route() -> None:
    def _pick(*_args: object, **_kwargs: object) -> tuple[str, str]:
        raise AssertionError("pick")

    decision = _resume(
        _pr(merged=True, merge_sha="abc123", diff_text="ignored"),
        _gate(),
        pick_fn=_pick,
    )

    assert decision.action == "recovered"
    assert decision.merge_sha == "abc123"
    assert decision.effects == []
    assert decision.feature_statuses == STATUSES


def test_merged_pr_without_sha_does_not_invent_a_result() -> None:
    decision = _resume(_pr(merged=True, merge_sha=None), _gate(), pick_fn=lambda *_a, **_k: ("claude", "m"))
    assert decision.action == "reconcile_incomplete"
    assert decision.effects == []


def test_review_pick_is_claude_only_and_waits_without_a_human() -> None:
    seen: dict[str, object] = {}

    def _pick(*args: object, **kwargs: object) -> None:
        seen["args"] = args
        seen["kwargs"] = kwargs
        return None

    decision = _resume(_pr(), _gate(), pick_fn=_pick)

    assert seen["args"] == ("review", ["harness:claude"])
    kwargs = seen["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["implementing_harness"] == "codex"
    assert kwargs["mode"] == "read"
    assert kwargs["execution_context"] == "headless"
    assert "openrouter" in kwargs["exclude"]
    assert decision.action == "route_wait"
    assert decision.outcome == "retry"
    assert decision.cause_code.startswith("no_route_available")
    assert "waiting_human" not in decision.outcome
    assert decision.review is None


def test_other_provider_is_not_consumed() -> None:
    def _run(_request: AgentRequest) -> AgentResult:
        raise AssertionError("agent")

    decision = _resume(_pr(), _gate(), pick_fn=lambda *_a, **_k: ("openrouter", "other"), run_agent_fn=_run)

    assert decision.action == "route_wait"
    assert decision.review is None


def test_hash_mismatch_blocks_transmission() -> None:
    def _run(_request: AgentRequest) -> AgentResult:
        raise AssertionError("agent")

    decision = resume_documentary_publication(
        _pr(diff_text="not-the-authorized-diff"),
        _gate(),
        project=_project(),
        run_id="USR-453",
        cwd=ROOT,
        feature_statuses=STATUSES,
        pick_fn=lambda *_a, **_k: ("claude", "claude-opus"),
        run_agent_fn=_run,
        waiter=_waiter(),
    )

    assert decision.action == "scope_refused"
    assert decision.cause_code == "diff_hash_mismatch"
    assert AUTHORIZED_DIFF_SHA256 != diff_sha256("not-the-authorized-diff")


def test_valid_cache_review_records_family_and_merge_has_no_bypass() -> None:
    calls: list[AgentRequest] = []

    def _run(request: AgentRequest) -> AgentResult:
        calls.append(request)
        return AgentResult(
            ok=True,
            text='{"verdict":"approve"}',
            harness="claude",
            model="claude-opus",
            model_source="provider_reported",
            duration_s=0.2,
        )

    decision = _resume(_pr(), _gate(local_can_run=False), pick_fn=lambda *_a, **_k: ("harness:claude", "claude-opus"), run_agent_fn=_run)

    assert decision.action == "ready_to_merge"
    assert decision.effects == ["reopen", "undraft", "squash_merge"]
    assert "bypass" not in decision.effects
    assert decision.gate.action == "reuse"
    assert decision.gate.repeat_suite is False
    assert decision.review is not None
    assert decision.review.family == "anthropic"
    assert decision.review.model == "claude-opus"
    assert decision.review.verdict == "approve"
    assert decision.review.transmitted is True
    assert decision.feature_statuses == STATUSES
    request = calls[0]
    assert request.mode == "read"
    assert request.harness == "claude"
    assert request.output_schema == ReviewVerdict.model_json_schema()
    assert request.ticket_id == "USR-453"


def test_changes_required_do_not_merge_and_product_paths_stay_out_of_scope() -> None:
    def _run(_request: AgentRequest) -> AgentResult:
        return AgentResult(ok=True, text='{"verdict":"changes_required"}', harness="claude", model="claude-opus", duration_s=0.1)

    decision = _resume(
        _pr(),
        _gate(),
        pick_fn=lambda *_a, **_k: ("claude", "claude-opus"),
        run_agent_fn=_run,
        proposed_fix_paths=["core/line/documentary_publication.py"],
    )

    assert decision.action == "scope_refused"
    assert decision.cause_code == "fix_outside_documentary_scope"
    assert decision.effects == []
    assert not paths_in_documentary_scope(["core/roadmap/quality_plan.py"])
    assert paths_in_documentary_scope([".factory/research/20261101_continuous_quality_loops/COBERTURA_PLANO.json"])


def test_documentary_fix_revalidates_before_merge() -> None:
    def _run(_request: AgentRequest) -> AgentResult:
        return AgentResult(ok=True, text='{"verdict":"changes_required"}', harness="claude", model="claude-opus", duration_s=0.1)

    decision = _resume(
        _pr(),
        _gate(),
        pick_fn=lambda *_a, **_k: ("claude", "claude-opus"),
        run_agent_fn=_run,
        proposed_fix_paths=[".factory/research/20261101_continuous_quality_loops/PLANO_IMPLANTACAO.md"],
    )

    assert decision.action == "documentary_changes"
    assert decision.effects == []
    assert decision.review is not None
    assert decision.review.verdict == "changes_required"


def test_gate_reuses_cache_and_does_not_repeat_a_locked_suite() -> None:
    locked = plan_gate(_gate(cache_valid=False, suite_locked_on_host=True, local_can_run=True))
    remote = plan_gate(_gate(cache_valid=False, local_can_run=False, discovered_count=0))
    empty = plan_gate(_gate(discovered_count=0, checks_executed=0))
    other_tree = plan_gate(_gate(cache_tree_sha="other"))

    assert locked.action == "wait_host"
    assert locked.argv == ()
    assert locked.repeat_suite is False
    assert remote.action == "remote_required"
    assert remote.argv[-1] == "--remote-required"
    assert "--quick" not in remote.argv
    assert "--local" not in remote.argv
    assert empty.action != "reuse"
    assert other_tree.action != "reuse"

    def _run(_request: AgentRequest) -> AgentResult:
        raise AssertionError("agent")

    waiting = _resume(_pr(), _gate(cache_valid=False, suite_locked_on_host=True), pick_fn=lambda *_a, **_k: ("claude", "m"), run_agent_fn=_run)
    assert waiting.action == "gate_wait"
    assert waiting.gate.repeat_suite is False


def test_ci_must_be_green_and_unreadable_verdict_does_not_merge() -> None:
    approved = _resume(
        _pr(ci_green=False, closed=False, draft=False),
        _gate(),
        pick_fn=lambda *_a, **_k: ("claude", "claude-opus"),
        run_agent_fn=lambda _request: AgentResult(ok=True, text='{"verdict":"approve"}', harness="claude", model="claude-opus", duration_s=0.1),
    )
    invalid = _resume(
        _pr(),
        _gate(),
        pick_fn=lambda *_a, **_k: ("claude", "claude-opus"),
        run_agent_fn=lambda _request: AgentResult(ok=True, text="not-json", harness="claude", model="claude-opus", duration_s=0.1),
    )

    assert approved.action == "wait_ci"
    assert approved.effects == []
    assert invalid.action == "review_invalid"
    assert invalid.effects == []


def test_foreign_pr_is_outside_the_authorization() -> None:
    def _pick(*_args: object, **_kwargs: object) -> tuple[str, str]:
        raise AssertionError("pick")

    decision = _resume(_pr(number=1), _gate(), pick_fn=_pick)
    assert decision.action == "scope_refused"


def test_publication_does_not_close_feature_tickets() -> None:
    def _pick(*_args: object, **_kwargs: object) -> tuple[str, str]:
        raise AssertionError("pick")

    decision = _resume(_pr(merged=True, merge_sha="abc123"), _gate(), pick_fn=_pick)
    assert decision.feature_statuses["USR-449"] == "implementing"
    with pytest.raises(FeatureStatusDrift):
        reject_feature_status_writes(decision.feature_statuses, {"USR-450": "completed"})


def test_consult_refuses_a_non_claude_route_as_a_wait() -> None:
    result = consult_documentary_review(
        project=_project(),
        run_id="USR-453",
        pick_fn=lambda *_a, **_k: ("grok", "grok"),
        waiter=_waiter(),
    )
    assert getattr(result, "outcome", None) == "retry"
