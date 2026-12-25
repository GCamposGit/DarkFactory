"""run_ticket routing and failure diagnostics (USR-67 / USR-68).
Root cause: `run_ticket.py` asked the router for a harness by name and quota only, so the default path
elected Antigravity (most headroom, no headless write mode) and then failed with a blank message. The
launcher now asks for a `write` route, rejects an explicit harness that cannot write before consuming
anything, and runs the agent through the same retry policy as the production line.

No test here depends on the real `.factory/usage` snapshots, the demands backlog or the network: quotas,
tickets, cooldowns and agents are all injected.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

import run_ticket
_REAL_REVIEW_CANDIDATE = run_ticket._review_candidate
from core.line import admission, agent_retry, routing
from core.git.autonomy import GitAutonomyManager, SweepReport, TicketCompletionReport
from core.demands.store import DemandsStore
from core.enterprise import enforcement
from core.roadmap.models import DeliveryStatus


def test_recovery_line_lock_propagates_run_identity_and_single_slot(monkeypatch):
    monkeypatch.setenv("DARKFAC_FLEET_MODE", "0")
    args = run_ticket.build_parser().parse_args(
        ["USR-468", "--fleet", "--recovery", "--run-id", "fleet-run-468"]
    )
    observed = {}

    class AvailableGate:
        def __init__(self, **kwargs):
            observed["gate_timeout"] = kwargs["timeout_sec"]

        def acquire(self):
            observed["gate_checked"] = True

        def release(self):
            observed["gate_released"] = True

    monkeypatch.setattr("core.harness.suite_lock.SuiteLock", AvailableGate)

    @contextlib.contextmanager
    def fake_guard(ticket_id, **kwargs):
        observed["ticket_id"] = ticket_id
        observed.update(kwargs)
        yield object()

    monkeypatch.setattr(run_ticket.line_lock, "guard", fake_guard)
    with contextlib.ExitStack() as stack:
        assert run_ticket._stage_line_lock(args, stack, None) is None
    assert observed["gate_checked"] and observed["gate_released"]
    assert observed["run_id"] == "fleet-run-468"
    assert observed["max_fleet_slots"] == 1


def test_recovery_gate_busy_returns_structured_wait_before_line_lock(monkeypatch, capsys):
    from core.harness import suite_lock

    monkeypatch.setenv("DARKFAC_FLEET_MODE", "0")
    args = run_ticket.build_parser().parse_args(["USR-468", "--fleet", "--recovery", "--json"])

    class BusyGate:
        def __init__(self, **_kwargs):
            pass

        def acquire(self):
            raise suite_lock.SuiteLockTimeout("occupied")

    monkeypatch.setattr("core.harness.suite_lock.SuiteLock", BusyGate)
    monkeypatch.setattr(run_ticket.line_lock, "guard", lambda *_a, **_k: pytest.fail("line lock must not be acquired"))
    with contextlib.ExitStack() as stack:
        assert run_ticket._stage_line_lock(args, stack, None) == run_ticket.EXIT_ROUTE_WAIT
    payload = json.loads(capsys.readouterr().err)
    assert payload["status"] == "wait" and payload["cause"] == "gate_busy"


def test_recovery_unexpected_gate_probe_error_fails_closed(monkeypatch, capsys):
    monkeypatch.setenv("DARKFAC_FLEET_MODE", "0")
    args = run_ticket.build_parser().parse_args(["USR-468", "--fleet", "--recovery", "--json"])

    class BrokenGate:
        def __init__(self, **_kwargs):
            pass

        def acquire(self):
            raise OSError("probe unavailable")

    monkeypatch.setattr("core.harness.suite_lock.SuiteLock", BrokenGate)
    monkeypatch.setattr(run_ticket.line_lock, "guard", lambda *_a, **_k: pytest.fail("must fail closed"))
    with contextlib.ExitStack() as stack:
        assert run_ticket._stage_line_lock(args, stack, None) == run_ticket.EXIT_ROUTE_WAIT
    payload = json.loads(capsys.readouterr().err)
    assert payload["status"] == "wait" and payload["cause"] == "gate_probe_failed:OSError"
from core.git.ticket_workspace import TicketWorkspace
from core.line.agent_cli import AgentRequest, AgentResult
from core.line.routing import _HARNESS_TO_PROVIDER
from run_ticket import main

_TICKET = run_ticket.UserTicket(
    id="USR-99", project_id="darkfac", title="Ticket de teste", problem_statement="problema de teste"
)


def _quotas(**overrides: float) -> dict[str, dict[str, Any]]:
    """`inspect_quotas()` double: every harness healthy unless overridden (harness=headroom)."""
    quotas: dict[str, dict[str, Any]] = {}
    for harness, provider in _HARNESS_TO_PROVIDER.items():
        headroom = overrides.get(harness, 60.0)
        quotas[harness] = {
            "provider": provider, "headroom": headroom, "is_critical": headroom <= 15.0,
            "status": "SAUDÁVEL" if headroom > 15.0 else "CRÍTICO (<= 15%)",
        }
    return quotas


class _Store:
    def __init__(self, _path: Path) -> None:
        pass

    def get_ticket(self, ticket_id: str):
        return _TICKET if ticket_id == _TICKET.id else None

    def list_tickets(self):
        return [_TICKET]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Hermetic launcher environment: fake backlog and quotas, cooldowns in tmp, agent + sleep recorded."""
    monkeypatch.setattr(run_ticket, "DemandsStore", _Store)
    monkeypatch.setattr(run_ticket, "inspect_quotas", lambda: _quotas())
    # Routing policy is read from mutable machine state by default. Keep this
    # suite hermetic: the test ticket has no enterprise policy unless a test
    # explicitly supplies one.
    monkeypatch.setattr(enforcement, "_configs_file", lambda: tmp_path / "enterprise" / "configs.json")
    monkeypatch.setattr(routing, "default_cooldown_path", lambda: tmp_path / "cooldowns.json")
    # The retry backoff is recorded on the launcher's OWN `time` reference. Patching `time.sleep` on the
    # shared module would also record sleeps made by anything else in the process (stale-worktree cleanup
    # retries, leaked daemon threads) and made `sleeps == [...]` depend on the host.
    sleeps: list[float] = []
    monkeypatch.setattr(run_ticket, "time", SimpleNamespace(sleep=sleeps.append))
    # A successful agent run continues into the delivery phase (`resume_delivery`), which rebases the
    # worktree on origin/main, sweeps stale ticket worktrees of the real checkout and first probes the MCP
    # servers listed in the user's real ~/.claude.json. None of that is under test here, and all of it
    # depends on the host (the cloud worker container has leftover worktrees and different MCP config).
    monkeypatch.setattr(run_ticket, "check_optional_mcp_servers", lambda *a, **k: (True, []))
    monkeypatch.setattr(run_ticket, "rebase_on_origin_main", lambda cwd, **_k: (True, [], "already up to date"))
    monkeypatch.setattr(GitAutonomyManager, "sweep_stale", lambda self, *a, **k: SweepReport())
    agent = MagicMock(name="run_agent")
    monkeypatch.setattr(run_ticket, "run_agent", agent)
    # USR-69: the agent runs in the ticket's own worktree. Creating a real one would touch this
    # repository, so the launcher's workspace seam hands out a plain directory instead.
    workspace_dir = tmp_path / "ticket-workspace"
    workspace_dir.mkdir()
    # A short Windows temporary directory can be inside the source checkout.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))
    workspace = TicketWorkspace(
        ticket_id=_TICKET.id, path=workspace_dir, branch="ticket/usr-99", main_root=tmp_path,
        base_ref="origin/main", base_sha="0" * 40,
    )
    prepared: list[str] = []
    monkeypatch.setattr(run_ticket, "_prepare_workspace", lambda args, ticket: prepared.append(ticket.id) or workspace)
    # Existing routing tests use a plain directory, not a git repository. They exercise
    # successful routing with a synthetic implementation path; the real-git cases below
    # cover the no-changes boundary.
    monkeypatch.setattr(GitAutonomyManager, "changed_paths", lambda self, cwd: ["feature.py"])
    return {
        "agent": agent, "sleeps": sleeps, "cooldowns": tmp_path / "cooldowns.json",
        "workspace": workspace, "prepared": prepared,
    }


def _fail(kind: str, harness: str, **kwargs: Any) -> AgentResult:
    defaults: dict[str, Any] = {"exit_code": 1, "stderr_tail": "", "duration_s": 1.0, "text": ""}
    defaults.update(kwargs)
    return AgentResult(ok=False, harness=harness, error_kind=kind, **defaults)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# Routing: the launcher asks for a `write` route
# --------------------------------------------------------------------------


def test_dry_run_asks_the_router_for_write_mode_and_shows_it(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pick = MagicMock(return_value=("claude", "sonnet"))
    monkeypatch.setattr(run_ticket, "pick", pick)

    assert main(["USR-99", "--dry-run"]) == 0

    assert pick.call_args.args[0] == "development" and pick.call_args.kwargs["mode"] == "write"
    out = capsys.readouterr().out
    assert "modo: write" in out and "CLAUDE" in out  # the auto-selection line
    assert "[DRY RUN]" in out and "Rota validada: claude (modo: write)" in out
    env["agent"].assert_not_called()


def test_dry_run_json_payload_carries_the_mode(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_ticket, "pick", MagicMock(return_value=("codex", None)))

    assert main(["USR-99", "--dry-run", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "write" and payload["selected_harness"] == "codex" and payload["dry_run"] is True


def test_the_real_router_no_longer_elects_antigravity_for_development(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The original defect: Antigravity has the most headroom, but it cannot write."""
    headroom = {"google": 90.0, "xai": 80.0, "anthropic": 40.0, "openai": 30.0}
    monkeypatch.setattr(routing, "_default_quota_headroom", lambda provider: headroom.get(provider))
    monkeypatch.setattr(routing, "_default_weekly_slack", lambda provider: headroom.get(provider))

    assert main(["USR-99", "--dry-run", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    # Antigravity cannot write; Grok (80%) is now a cascade member and wins on headroom (USR-378).
    assert payload["selected_harness"] == "grok"


def test_the_recommendation_for_a_blocked_critical_harness_is_also_write_capable(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_ticket, "inspect_quotas", lambda: _quotas(codex=2.0))
    pick = MagicMock(return_value=("claude", "sonnet"))
    monkeypatch.setattr(run_ticket, "pick", pick)

    assert main(["USR-99", "--harness", "codex", "--dry-run"]) == 75

    assert pick.call_args.kwargs["mode"] == "write"
    assert "Recomendação do Roteador: CLAUDE" in capsys.readouterr().err


# --------------------------------------------------------------------------
# Explicit --harness that cannot write fails early, consuming nothing
# --------------------------------------------------------------------------


@pytest.mark.parametrize("harness", ["antigravity", "Antigravity", "mystery"])
def test_an_explicit_harness_without_write_fails_early_with_exit_2_and_consumes_nothing(
    harness: str, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    quotas = MagicMock(side_effect=AssertionError("no quota probe before the capability check"))
    store = MagicMock(side_effect=AssertionError("no backlog access before the capability check"))
    monkeypatch.setattr(run_ticket, "inspect_quotas", quotas)
    monkeypatch.setattr(run_ticket, "DemandsStore", store)

    exit_code = main(["USR-99", "--harness", harness])

    assert exit_code == 2
    err = capsys.readouterr().err
    assert f"'{harness.lower()}'" in err and "não suporta o modo 'write'" in err
    assert "claude, codex" in err  # tells the operator which harnesses can
    env["agent"].assert_not_called()


def test_antigravity_is_rejected_even_with_an_explicit_quota_override(
    env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["USR-99", "--harness", "antigravity", "--force", "--dry-run"]) == 2
    assert "não suporta o modo 'write'" in capsys.readouterr().err  # --force overrides quota, never capability


@pytest.mark.parametrize("harness", ["claude", "codex", "grok"])  # grok declares write since USR-109
def test_a_write_capable_explicit_harness_is_accepted(
    harness: str, env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["USR-99", "--harness", harness, "--dry-run"]) == 0
    assert f"Rota validada: {harness} (modo: write)" in capsys.readouterr().out


def test_the_capability_check_does_not_block_queue_only_ticket_creation(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = MagicMock(return_value=_TICKET)
    monkeypatch.setattr(run_ticket, "_queue_ticket_isolated", queue)

    assert main(["--create", "--queue-only", "--title", "Defeito", "--harness", "antigravity"]) == 0
    queue.assert_called_once()


# --------------------------------------------------------------------------
# Execution: shared retry policy and a failure message that is never blank
# --------------------------------------------------------------------------


def test_run_ticket_executes_the_agent_through_the_shared_run_with_retry(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing = agent_retry.RetryReport(
        ok=False,
        result=_fail("timeout", "codex", exit_code=None, stderr_tail="stuck on login", duration_s=90.0),
        route=("codex", None),
        attempts=[agent_retry.AgentAttempt.from_result(1, _fail("timeout", "codex", exit_code=None, duration_s=90.0))],
    )
    shared = MagicMock(return_value=failing)
    monkeypatch.setattr(agent_retry, "run_with_retry", shared)

    assert main(["USR-99", "--harness", "codex", "--skip-validation", "--no-commit"]) == 1

    shared.assert_called_once()
    kwargs = shared.call_args.kwargs
    assert kwargs["mode"] == "write" and kwargs["stage"] == "development" and kwargs["pinned"] is True
    # USR-428: a --harness that stays above the floor stays pinned, and the route
    # carries the model declared for that harness (Codex pin), not an empty model.
    declared = run_ticket._development_harness_model("codex")
    assert declared not in (None, "sonnet")
    assert shared.call_args.args[1] == ("codex", declared)
    env["agent"].assert_not_called()  # the launcher never calls the agent outside the shared loop


def test_a_final_failure_prints_harness_model_kind_exit_code_duration_and_stderr_and_exits_nonzero(
    env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    env["agent"].side_effect = lambda req: _fail(
        "crash", req.harness, model=req.model, exit_code=3, duration_s=2.5,
        stderr_tail="panic: sandbox unavailable\nat exec.rs:42",
    )

    exit_code = main(["USR-99", "--harness", "codex", "--skip-validation", "--no-commit"])

    assert exit_code == 1
    err = capsys.readouterr().err
    assert "[FALHA NA EXECUÇÃO DO AGENTE]" in err and err.count("[FALHA NA EXECUÇÃO DO AGENTE]:") == 0
    for expected in (
        # USR-201: the Codex pin from the routing config (gpt-6-luna) reaches the request, so the
        # failure report names it instead of the CLI default ("padrão").
        "harness: codex", "modelo: gpt-6-luna", "error_kind: crash", "exit_code: 3", "duração: 2.5s",
        "panic: sandbox unavailable", "at exec.rs:42",
    ):
        assert expected in err
    assert env["sleeps"] == [30.0, 120.0]  # the explicit harness was retried with backoff, never swapped
    assert [c.args[0].harness for c in env["agent"].call_args_list] == ["codex"] * 3


def test_a_blank_codex_failure_is_no_longer_blank(env: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    """Codex returns empty text on failure; the report must still say what happened."""
    env["agent"].side_effect = lambda req: _fail("crash", req.harness, exit_code=1, stderr_tail="", text="")

    assert main(["USR-99", "--harness", "codex", "--skip-validation", "--no-commit"]) == 1

    err = capsys.readouterr().err
    assert "error_kind: crash" in err and "exit_code: 1" in err and "(vazio)" in err and "(vazia)" in err


def test_the_failure_is_also_reported_as_json_when_requested(
    env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    env["agent"].side_effect = lambda req: _fail("not_installed", req.harness, exit_code=None, text="missing")

    assert main(["USR-99", "--harness", "codex", "--skip-validation", "--no-commit", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and payload["ticket_id"] == "USR-99"
    assert payload["attempts"][0]["error_kind"] == "not_installed"


def test_an_auto_routed_ticket_falls_back_to_the_next_healthy_harness(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    routes = [("claude", "sonnet"), ("codex", None)]
    picks: list[dict[str, Any]] = []

    def _pick(stage, caps, exclude=(), mode=None, **kwargs):
        picks.append({"exclude": set(exclude), "mode": mode})
        return next((r for r in routes if r not in set(exclude)), None)

    monkeypatch.setattr(run_ticket, "pick", _pick)
    env["agent"].side_effect = lambda req: (
        _fail("not_installed", req.harness, exit_code=None)
        if req.harness == "claude"
        else AgentResult(ok=True, text="done", harness=req.harness, model=req.model, duration_s=4.0, exit_code=0)
    )

    assert main(["USR-99", "--skip-validation", "--no-commit", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["harness"] == "codex"  # the harness that actually did the work
    assert picks[-1] == {"exclude": {("claude", "sonnet")}, "mode": "write"}
    assert env["sleeps"] == []  # `not_installed` is skipped at once, without backoff
    requests: list[AgentRequest] = [c.args[0] for c in env["agent"].call_args_list]
    assert [r.harness for r in requests] == ["claude", "codex"] and all(r.mode == "write" for r in requests)
    assert all(f"harness {r.harness}" in r.prompt.splitlines()[0] for r in requests)


def test_json_payload_reports_the_effective_model_and_effort_from_the_cli(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """USR-201: the routing config's harness pin (codex -> gpt-6-luna/high) reaches the agent request, and
    the CLI's own reported model/effort -- not just the pin alias -- lands in the run's JSON record."""
    monkeypatch.setattr(run_ticket, "pick", MagicMock(return_value=("codex", None)))
    env["agent"].side_effect = lambda req: AgentResult(
        ok=True, text="done", harness=req.harness, model="gpt-6-luna-2026-10-01", effort="high", duration_s=4.0,
    )

    assert main(["USR-99", "--skip-validation", "--no-commit", "--json"]) == 0

    sent: AgentRequest = env["agent"].call_args.args[0]
    assert sent.harness == "codex"
    assert sent.model == "gpt-6-luna"  # the stage's harness_pins declaration reached the request
    assert sent.effort == "high"

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["model"] == "gpt-6-luna-2026-10-01"  # the CLI's own report, not only the pin alias
    assert payload["effort"] == "high"


def test_a_not_installed_harness_never_backs_off_in_fifty_runs_despite_sleeping_neighbours(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """USR-151 regression: the no-backoff fallback is deterministic, in any order, with a noisy process.

    The flaky CI run recorded `[0.001, 0.002, 0.004, ...]` as if it were the launcher's backoff: it was
    another component retrying inside the same process through the globally patched `time.sleep`
    (the launcher did not wait at all). The launcher now records on its own `time` reference, and the
    only path that makes it wait is `agent_retry.backoff_delay`, which is None for `not_installed`.

    This test forces the old scenario: a background thread keeps calling the REAL `time.sleep` with a
    doubling delay for the whole test, the unavailable harnesses answer in every adversarial order with a
    real delay, and the scenario repeats 50 times in the same process.
    """
    import itertools
    import threading
    import time as real_time

    from core.git.autonomy import GitAutonomyManager

    monkeypatch.setattr(GitAutonomyManager, "_current_branch", lambda self, cwd: "ticket/usr-99")
    # This stress test exercises routing; candidate binding has real-Git coverage in delivery tests.
    monkeypatch.setattr(run_ticket, "_stage_deliver", lambda *_args: (0, {"ok": True, "status": "delivered"}))
    monkeypatch.setattr(GitAutonomyManager, "get_current_sha", lambda self, cwd: "0" * 40)
    # The scenario under test is routing/backoff determinism, not delivery. Without this, each of
    # the 50 runs falls through to the real in-process delivery pipeline (docs_sync, review, git
    # rebase/diff) against a plain tmp dir that is not a repository: dozens of real `git` subprocess
    # spawns per run that add no coverage here and, under parallel load, pushed this test past the
    # suite's per-test timeout and crashed the xdist worker.
    monkeypatch.setattr(run_ticket, "resume_delivery", MagicMock(return_value={"exit_code": 0, "ok": True}))
    assert real_time.sleep.__module__ in {"time", "builtins"}  # the shared module is NOT patched

    stop = threading.Event()
    noise: list[float] = []

    def doubling_neighbour() -> None:
        delay = 0.001
        while not stop.is_set():
            real_time.sleep(delay)
            noise.append(delay)
            delay = 0.001 if delay >= 0.032 else delay * 2

    neighbour = threading.Thread(target=doubling_neighbour, name="usr-151-noise", daemon=True)
    neighbour.start()

    dead = [("claude", "sonnet"), ("grok", None)]
    healthy = ("codex", None)
    orders = list(itertools.permutations(dead))
    try:
        for run_no in range(50):
            order = orders[run_no % len(orders)]
            routes = [*order, healthy]
            picks: list[set[Any]] = []

            def _pick(stage, caps, exclude=(), mode=None, **kwargs):
                picks.append(set(exclude))
                return next((r for r in routes if r not in set(exclude)), None)

            def _agent(req: AgentRequest) -> AgentResult:
                if req.harness == healthy[0]:
                    return AgentResult(ok=True, text="done", harness=req.harness, model=req.model, duration_s=1.0, exit_code=0)
                real_time.sleep(0.002 if run_no % 2 else 0.0)  # late classification, in both orders
                return _fail("not_installed", req.harness, exit_code=None)

            monkeypatch.setattr(run_ticket, "pick", _pick)
            env["agent"].reset_mock()
            env["agent"].side_effect = _agent
            env["sleeps"].clear()
            # Each run is a fresh ticket: a relaunch would resume from the previous run's finished slices.
            run_ticket.ticket_engine.reset(run_ticket.ticket_engine.run_workspace(_TICKET))

            assert main(["USR-99", "--skip-validation", "--no-commit", "--json"]) == 0
            payload = json.loads(capsys.readouterr().out)

            assert payload["ok"] is True and payload["harness"] == "codex", run_no
            assert env["sleeps"] == [], f"run {run_no}: unexpected backoff {env['sleeps']}"
            assert [c.args[0].harness for c in env["agent"].call_args_list] == [r[0] for r in routes], run_no
            assert picks[-1] == set(order), run_no
    finally:
        stop.set()
        neighbour.join(timeout=5)
    assert noise, "the noisy neighbour never ran, so the scenario was not exercised"


def test_a_rate_limited_harness_gets_a_cooldown_recorded_by_the_launcher(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_ticket, "pick", MagicMock(return_value=("claude", "sonnet")))
    env["agent"].side_effect = lambda req: _fail("rate_limited", req.harness, model=req.model, text="usage limit")

    assert main(["USR-99", "--harness", "claude", "--skip-validation", "--no-commit"]) == 75

    entry = json.loads(env["cooldowns"].read_text(encoding="utf-8"))["claude"]
    assert entry["reason"] == "rate_limited"  # the next run (or stage) will skip it until the limit lifts


# --------------------------------------------------------------------------
# USR-69: the agent works in the ticket's own worktree, never in the shared checkout
# --------------------------------------------------------------------------


def test_the_agent_runs_in_the_ticket_worktree_not_the_shared_checkout(
    env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    env["agent"].side_effect = lambda req: AgentResult(
        ok=True, text="done", harness=req.harness, model=req.model, duration_s=1.0, exit_code=0
    )

    assert main(["USR-99", "--harness", "codex", "--skip-validation", "--no-commit", "--json"]) == 0

    request: AgentRequest = env["agent"].call_args.args[0]
    assert request.cwd == env["workspace"].path and request.cwd != run_ticket.PROJECT_ROOT
    assert "ticket/usr-99" in request.prompt  # the agent is told where it works
    assert env["prepared"] == ["USR-99"]
    payload = json.loads(capsys.readouterr().out)
    assert payload["workspace"] == str(env["workspace"].path) and payload["branch"] == "ticket/usr-99"


def test_a_dirty_shared_checkout_stops_the_run_before_any_agent_is_consumed(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(args: Any, ticket: Any) -> None:
        raise run_ticket.SharedCheckoutDirty(["core/other_ticket.py", "tests/test_other_ticket.py"])

    monkeypatch.setattr(run_ticket, "_prepare_workspace", refuse)

    assert main(["USR-99", "--harness", "codex", "--skip-validation"]) == 75  # infra: espera, nao gasta orcamento

    err = capsys.readouterr().err
    assert "core/other_ticket.py" in err and "checkout compartilhado" in err and "--allow-dirty-shared-checkout" in err
    env["agent"].assert_not_called()


def test_a_blocked_delivery_is_an_error_not_a_success(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A red CI (or any blocked delivery) leaves the PR open: the launcher must not print [SUCESSO]."""
    env["agent"].side_effect = lambda req: AgentResult(
        ok=True, text="done", harness=req.harness, model=req.model, duration_s=1.0, exit_code=0
    )
    seen: dict[str, Any] = {}

    def blocked(self: GitAutonomyManager, **kwargs: Any) -> TicketCompletionReport:
        seen.update(kwargs)
        return TicketCompletionReport(ok=False, ticket_id=kwargs["ticket_id"], message="CI failed on build")

    monkeypatch.setattr(GitAutonomyManager, "complete_ticket", blocked)

    assert main(["USR-99", "--harness", "codex", "--skip-validation"]) == 1

    captured = capsys.readouterr()
    assert "[SUCESSO]" not in captured.out
    assert "CI failed on build" in captured.err and str(env["workspace"].path) in captured.err
    assert seen["cwd"] == env["workspace"].path  # completion also happens inside the worktree


# Built at runtime so no tracked file contains a literal key-shaped string (test_no_tracked_secrets).
_FAKE_SECRET = "sk-" + "ant-api03-" + "SECRETSECRETSECRET"


def _win_kwargs() -> dict:
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def _git(repo: Path, *args: str) -> str:
    """Run local git against a disposable repository."""
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=True, **_win_kwargs(),
    )
    return proc.stdout.strip()


@pytest.fixture
def real_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TicketWorkspace:
    """Use a local bare origin and ticket worktree; never touch the checkout ledger."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "--quiet", "-b", "main")
    main_repo = tmp_path / "main"
    main_repo.mkdir()
    _git(main_repo, "init", "--quiet", "-b", "main")
    _git(main_repo, "config", "user.name", "DarkFac Test")
    _git(main_repo, "config", "user.email", "test@darkfac.internal")
    _git(main_repo, "config", "commit.gpgsign", "false")
    store = DemandsStore(main_repo / ".factory" / "demands" / "demands.json")
    store.save_ticket(_TICKET.model_copy(deep=True))
    _git(main_repo, "add", "-A")
    _git(main_repo, "commit", "--quiet", "-m", "seed")
    _git(main_repo, "remote", "add", "origin", str(bare))
    _git(main_repo, "push", "--quiet", "-u", "origin", "main")
    path = tmp_path / "ticket"
    _git(main_repo, "worktree", "add", "--quiet", "-b", "ticket/usr-99", str(path), "main")
    workspace = TicketWorkspace(
        ticket_id=_TICKET.id, path=path, branch="ticket/usr-99", main_root=main_repo,
        base_ref="origin/main", base_sha=_git(main_repo, "rev-parse", "HEAD"),
    )
    monkeypatch.setattr(run_ticket, "PROJECT_ROOT", main_repo)
    monkeypatch.setattr(run_ticket, "DemandsStore", DemandsStore)
    monkeypatch.setattr(run_ticket, "inspect_quotas", lambda: _quotas(codex=64.0))
    monkeypatch.setattr(run_ticket, "_prepare_workspace", lambda args, ticket: workspace)
    return workspace


@pytest.mark.parametrize("ledger_only", [False, True])
def test_ok_agent_without_implementation_is_rejected_before_delivery(
    real_workspace: TicketWorkspace, ledger_only: bool, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An ok agent cannot complete a ticket with no code, even if it edits the ledger."""
    def fake_agent(req: AgentRequest) -> AgentResult:
        if ledger_only:
            store = DemandsStore(req.cwd / ".factory" / "demands" / "demands.json")
            ticket = store.get_ticket(_TICKET.id)
            assert ticket is not None
            ticket.problem_statement = "ledger-only edit"
            store.save_ticket(ticket)
        return AgentResult(
            ok=True, text=f"{_FAKE_SECRET} nao implementei", harness=req.harness,
            duration_s=1.0,
        )

    monkeypatch.setattr(run_ticket, "check_optional_mcp_servers", lambda *_args, **_kwargs: (True, []))
    monkeypatch.setattr(run_ticket, "run_agent", fake_agent)
    delivery = MagicMock(side_effect=AssertionError("delivery must not run"))
    monkeypatch.setattr(GitAutonomyManager, "complete_ticket", delivery)
    assert main(["USR-99", "--harness", "codex", "--skip-validation", "--json"]) == 4
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False and payload["cause"] == "agent_no_changes"
    assert "sem alterar nenhum arquivo de implementacao" in captured.err
    assert "[REDACTED]" in captured.err and "SECRETSECRETSECRET" not in captured.err
    # Changes written to the ledger by the agent were not hash-registered for discard,
    # so cleanup preserves the worktree while still rejecting ledger-only completion.
    assert real_workspace.path.exists() if ledger_only else not real_workspace.path.exists()
    assert DemandsStore(real_workspace.main_root / ".factory" / "demands" / "demands.json").get_ticket(_TICKET.id).status == DeliveryStatus.PLANNED
    delivery.assert_not_called()


# --------------------------------------------------------------------------
# USR-109: the harness the owner operates through is reported and preferred
# --------------------------------------------------------------------------


def _real_router_with(monkeypatch: pytest.MonkeyPatch, **by_provider: float) -> None:
    monkeypatch.setattr(routing, "_default_quota_headroom", lambda provider: by_provider.get(provider, 50.0))
    monkeypatch.setattr(routing, "_default_weekly_slack", lambda _provider: None)
    monkeypatch.setenv("DARKFAC_CODEX_HEADLESS_ALLOWED", "1")  # USR-336: codex is blocked by default on Windows


def test_dry_run_json_reports_the_operating_harness_and_why_it_was_elected(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _real_router_with(monkeypatch, anthropic=90.0, openai=40.0)
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "codex")

    assert main(["USR-99", "--dry-run", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["selected_harness"] == "codex"
    assert payload["operating_harness"] == "codex" and payload["route_reason"] == "operating_harness_preferred"


def test_ticket_complexity_does_not_gate_the_interactive_operating_harness(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The operating chat is preferred for development at every ticket complexity."""
    _real_router_with(monkeypatch, anthropic=90.0, openai=40.0)
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "codex")
    selected = {}
    for complexity in ("high", "medium"):
        monkeypatch.setattr(_TICKET, "estimated_complexity", complexity, raising=False)
        assert main(["USR-99", "--dry-run", "--json"]) == 0
        selected[complexity] = json.loads(capsys.readouterr().out)["selected_harness"]
    assert selected == {"high": "codex", "medium": "codex"}


def test_dry_run_without_any_signal_reports_no_operating_harness_and_the_headroom_reason(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _real_router_with(monkeypatch, anthropic=90.0, openai=40.0)

    assert main(["USR-99", "--dry-run", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["selected_harness"] == "claude"
    assert payload["operating_harness"] is None and payload["route_reason"] == "headroom"


def test_dry_run_shows_the_detected_harness_and_the_preference_in_the_selection_line(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _real_router_with(monkeypatch, anthropic=90.0, openai=40.0)
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "codex")

    assert main(["USR-99", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "[+] Harness de operacao detectado: codex" in out
    assert "CODEX (Modelo:" in out and "preferencia: harness de operacao" in out


def test_fleet_dry_run_never_routes_to_antigravity_operator(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _real_router_with(monkeypatch, anthropic=90.0, openai=80.0, xai=70.0, google=30.0)
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "antigravity")

    assert main(["USR-99", "--fleet", "--host-id", "desktop", "--dry-run", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["selected_harness"] == "claude"
    assert payload["operating_harness"] == "antigravity" and payload["route_reason"] == "headroom"


def test_fleet_mode_env_repicks_by_quota_and_ignores_the_parent_preference(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """DARKFAC_FLEET_MODE is headless context even without --fleet on this process."""
    _real_router_with(monkeypatch, anthropic=90.0, openai=40.0, xai=80.0, google=95.0)
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "grok")
    monkeypatch.setenv("GROK_SESSION_ID", "parent-session")
    monkeypatch.setenv("DARKFAC_FLEET_MODE", "1")

    assert main(["USR-99", "--dry-run", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["selected_harness"] == "claude"
    assert payload["selected_model"] == "sonnet"
    assert payload["route_reason"] == "headroom"
    assert payload["operating_harness"] == "grok"

    fresh = run_ticket._fresh_development_pick(
        argparse.Namespace(fleet=False), _TICKET, _quotas(claude=90.0, codex=40.0, grok=80.0, antigravity=95.0),
    )
    assert fresh == ("claude", "sonnet")


def test_fleet_mode_env_rejects_explicit_antigravity(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DARKFAC_FLEET_MODE", "1")
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "antigravity")

    assert main(["USR-99", "--harness", "antigravity", "--dry-run"]) == 2
    assert "nao e elegivel para desenvolvimento headless/frota" in capsys.readouterr().err


def test_fleet_rejects_explicit_antigravity(
    env: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["USR-99", "--fleet", "--host-id", "desktop", "--harness", "antigravity", "--dry-run"]) == 2
    assert "nao e elegivel para desenvolvimento headless/frota" in capsys.readouterr().err


def test_a_critical_operating_harness_is_reported_but_not_preferred(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _real_router_with(monkeypatch, anthropic=70.0, openai=10.0)  # codex is under the 15% floor
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "codex")

    assert main(["USR-99", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "[+] Harness de operacao detectado: codex" in out
    assert "CLAUDE" in out and "preferencia" not in out

    assert main(["USR-99", "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["selected_harness"] == "claude" and payload["route_reason"] == "headroom"
    assert payload["operating_harness"] == "codex"


def test_an_explicit_harness_is_reported_as_the_reason_and_the_operating_harness_stays_visible(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "claude")

    assert main(["USR-99", "--harness", "codex", "--dry-run", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["selected_harness"] == "codex"
    assert payload["operating_harness"] == "claude" and payload["route_reason"] == "explicit_harness"


# --------------------------------------------------------------------------
# USR-256: a timeout with changes in the worktree goes on to validation
# --------------------------------------------------------------------------


def test_timeout_with_worktree_changes_advances_to_delivery_and_gate(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(agent_retry, "default_worktree_has_changes", lambda cwd: True)
    delivery = MagicMock(return_value={"exit_code": 0, "ok": True})
    monkeypatch.setattr(run_ticket, "resume_delivery", delivery)
    env["agent"].side_effect = lambda req: _fail(
        "timeout", req.harness, exit_code=None, duration_s=1800.0, text="parcial"
    )

    assert main(["USR-99", "--harness", "codex", "--skip-validation", "--no-commit"]) == 0

    assert env["agent"].call_count == 1  # no retry from scratch over the existing work
    delivery.assert_called_once()
    assert delivery.call_args.kwargs["worktree_path"] == env["workspace"].path
    err = capsys.readouterr().err
    assert "[i] Agente estourou o tempo com alterações na worktree; seguindo para validação" in err
    assert "[FALHA NA EXECUÇÃO DO AGENTE]" not in err


def test_timeout_without_changes_fails_with_cause_and_resume_command(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(agent_retry, "default_worktree_has_changes", lambda cwd: False)
    delivery = MagicMock(side_effect=AssertionError("delivery must not run"))
    monkeypatch.setattr(run_ticket, "resume_delivery", delivery)
    env["agent"].side_effect = lambda req: _fail("timeout", req.harness, exit_code=None, duration_s=5.0)

    assert main(["USR-99", "--harness", "codex", "--skip-validation", "--no-commit"]) == 1

    err = capsys.readouterr().err
    assert "[FALHA NA EXECUÇÃO DO AGENTE]" in err
    assert "agent_timeout" in err
    assert "run_ticket.py --resume-delivery USR-99 --worktree " + str(env["workspace"].path) in err
    delivery.assert_not_called()


def test_retry_report_flags_advance_only_when_timeout_left_changes() -> None:
    def build(harness: str, model: Optional[str]) -> AgentRequest:
        return AgentRequest(prompt="x", cwd=Path.cwd(), mode="write", harness=harness, model=model)

    def run(has_changes: bool) -> agent_retry.RetryReport:
        return agent_retry.run_with_retry(
            build, ("codex", None), host_caps=["harness:codex"], mode="write",
            run_func=lambda req: _fail("timeout", req.harness, exit_code=None),
            pick_func=lambda *a, **k: None, sleep_fn=lambda s: None, record_func=lambda *a, **k: None,
            has_changes_fn=lambda cwd: has_changes, pinned=True,
        )

    assert run(True).advance_to_validation is True
    assert run(False).advance_to_validation is False


def _wait_decision(*, cause: admission.DataPolicyCause | None = None) -> admission.AdmissionDecision:
    return admission.AdmissionDecision(
        outcome="wait",
        code="no_build_route",
        stage="build",
        resource="route:build",
        observed_at=datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc),
        evidence_ref="routing://development/none",
        not_before=datetime(2026, 11, 6, 15, 1, tzinfo=timezone.utc),
        cause=cause,
    )


def test_admission_wait_exits_75_before_the_worktree(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    order: list[str] = []
    decision = _wait_decision()

    def evaluate(_args: Any, _ticket: Any) -> admission.AdmissionDecision:
        order.append("admit")
        return decision

    real_prepare = run_ticket._prepare_workspace

    def prepare(args: Any, ticket: Any) -> Any:
        order.append("workspace")
        return real_prepare(args, ticket)

    monkeypatch.setattr(run_ticket, "evaluate_admission", evaluate)
    monkeypatch.setattr(run_ticket, "_prepare_workspace", prepare)

    assert main(["USR-99", "--json"]) == run_ticket.EXIT_ROUTE_WAIT

    assert order == ["admit"]
    assert env["prepared"] == []
    env["agent"].assert_not_called()
    captured = capsys.readouterr()
    payload = json.loads(next(line for line in captured.out.splitlines() if line.startswith("{")))
    assert payload["ok"] is False
    assert payload["cause"] == "route_wait"
    assert payload["policy_cause"] is None
    assert payload["error"] == decision.code
    assert payload["ticket_id"] == "USR-99"
    assert payload["exit_code"] == 75
    for field in ("code", "stage", "resource", "observed_at", "evidence_ref", "not_before", "outcome"):
        assert payload[field] == decision.public_dict()[field]
    assert "[AGUARDANDO]" in captured.err
    assert run_ticket.ROUTE_WAIT_MARKER in captured.err
    assert "[DRY RUN]" not in captured.out


def test_admission_wait_keeps_route_cause_and_exposes_policy_diagnostic(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    source_file = tmp_path / "state" / "enterprise" / "configs.json"
    decision = _wait_decision(cause=admission.DataPolicyCause(
        code="data_policy",
        project_id="darkfac",
        source_file=str(source_file),
        providers=["claude", "openrouter"],
        restriction={"residency_mode": "local_only", "allowed_providers": ["ollama_local"]},
        host_diagnostics=[{
            "code": "data_policy_host_divergence",
            "project_id": "darkfac",
            "shared_source_path": str(tmp_path / "shared" / "data_policies.json"),
            "local_source_path": str(source_file),
            "effective_source_path": str(source_file),
        }],
    ))
    monkeypatch.setattr(run_ticket, "evaluate_admission", lambda _args, _ticket: decision)

    assert main(["USR-99", "--json"]) == run_ticket.EXIT_ROUTE_WAIT

    payload = json.loads(next(line for line in capsys.readouterr().out.splitlines() if line.startswith("{")))
    assert payload["cause"] == "route_wait"
    assert payload["policy_cause"] == decision.public_dict()["cause"]
    assert payload["policy_cause"]["source_file"] == str(source_file)
    assert payload["policy_cause"]["host_diagnostics"][0]["code"] == "data_policy_host_divergence"
    assert payload["policy_cause"]["host_diagnostics"][0]["shared_source_path"].endswith("data_policies.json")


def test_admission_wait_requeues_an_implementing_ticket(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder: dict[str, Any] = {
        "ticket": _TICKET.model_copy(update={"status": DeliveryStatus.IMPLEMENTING}),
        "reasons": [],
    }

    class _RequeueStore:
        def __init__(self, _path: Path) -> None:
            pass

        def get_ticket(self, ticket_id: str) -> Any:
            ticket = holder["ticket"]
            return ticket if ticket_id == ticket.id else None

        def list_tickets(self) -> list[Any]:
            return [holder["ticket"]]

        def requeue_ticket(self, ticket_id: str, reason: str = "") -> tuple[Any, bool]:
            assert ticket_id == holder["ticket"].id
            holder["reasons"].append(reason)
            holder["ticket"] = holder["ticket"].model_copy(update={"status": DeliveryStatus.PLANNED})
            return holder["ticket"], True

    monkeypatch.setattr(run_ticket, "DemandsStore", _RequeueStore)
    monkeypatch.setattr(run_ticket, "evaluate_admission", lambda *_a, **_k: _wait_decision())

    assert main(["USR-99", "--json"]) == 75
    assert holder["reasons"] == ["development_no_route"]
    assert holder["ticket"].status == DeliveryStatus.PLANNED
    assert env["prepared"] == []


def test_admission_wait_leaves_an_already_planned_ticket_alone(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasons: list[str] = []

    class _PlannedStore(_Store):
        def requeue_ticket(self, ticket_id: str, reason: str = "") -> tuple[Any, bool]:
            reasons.append(reason)
            return _TICKET, False

    monkeypatch.setattr(run_ticket, "DemandsStore", _PlannedStore)
    monkeypatch.setattr(run_ticket, "evaluate_admission", lambda *_a, **_k: _wait_decision())

    assert main(["USR-99", "--json"]) == 75
    assert reasons == []
    assert _TICKET.status == DeliveryStatus.PLANNED
    assert env["prepared"] == []


def test_evaluate_admission_forwards_fleet_context_pin_and_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def spy(**kwargs: Any) -> admission.AdmissionDecision:
        captured.update(kwargs)
        return admission.allow_decision(datetime(2026, 11, 6, tzinfo=timezone.utc))

    monkeypatch.setattr(run_ticket.admission, "admit", spy)
    run_ticket._admission_impl(argparse.Namespace(fleet=True, harness="claude"), _TICKET)
    assert captured["execution_context"] == "headless"
    assert captured["build_caps"] == ["harness:claude", "harness:codex", "harness:grok"]
    assert "harness:antigravity" in captured["read_caps"]
    assert captured["pinned_harness"] == "claude"
    assert captured["operating_harness"] is None
    assert captured["project_id"] == _TICKET.project_id
    assert captured["complexity"] == run_ticket._routing_complexity(_TICKET)

    captured.clear()
    run_ticket._admission_impl(argparse.Namespace(fleet=False, harness=""), _TICKET)
    assert captured["execution_context"] == "interactive"
    assert captured["build_caps"] == [
        "harness:claude", "harness:codex", "harness:grok", "harness:antigravity",
    ]
    assert captured["read_caps"] == captured["build_caps"]
    assert captured["pinned_harness"] is None


def test_declared_headless_context_survives_resume_without_fleet_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DARKFAC_FLEET_MODE", raising=False)
    monkeypatch.setenv("DARKFAC_EXECUTION_CONTEXT", "headless")
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "antigravity")
    args = argparse.Namespace(fleet=False)

    assert run_ticket._execution_context(args) == "headless"
    identity = run_ticket._process_identity(args)
    assert identity.execution_context == "headless"
    assert identity.harness is None


def test_review_candidate_filters_antigravity_in_headless_without_ls_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen_caps: list[list[str]] = []

    class _FakeReviewStage:
        def __init__(self, *, host_caps: list[str] | tuple[str, ...] = (), **_kw: Any) -> None:
            seen_caps.append(list(host_caps))

        def run(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"ok": True}

    monkeypatch.setattr(run_ticket.stage_review, "ReviewStage", _FakeReviewStage)
    monkeypatch.setattr(run_ticket, "_resolve_project", lambda _t: SimpleNamespace(id="darkfac"))
    monkeypatch.setenv("DARKFAC_EXECUTION_CONTEXT", "headless")
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)

    _REAL_REVIEW_CANDIDATE(_TICKET, tmp_path, SimpleNamespace())
    assert "harness:antigravity" not in seen_caps[-1]

    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:5387")
    _REAL_REVIEW_CANDIDATE(_TICKET, tmp_path, SimpleNamespace())
    assert "harness:antigravity" in seen_caps[-1]


def test_stage_review_does_not_burn_review_rounds_on_route_fallback_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = iter([
        SimpleNamespace(outcome="retry", cause_code="retry:development"),
        SimpleNamespace(outcome="retry", cause_code="review_agent_crash"),
        SimpleNamespace(outcome="success", cause_code=None),
    ])
    calls = {"review": 0, "fix": 0, "commit": 0, "gate": 0, "refused": []}

    monkeypatch.setattr(run_ticket, "_reuse_current_approval", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        run_ticket,
        "load_routing_config",
        lambda: SimpleNamespace(run_caps=SimpleNamespace(review_rounds=2, review_required=True)),
    )

    def fake_review(*_a: Any, **_kw: Any) -> Any:
        calls["review"] += 1
        return next(outcomes)

    monkeypatch.setattr(run_ticket, "_review_candidate", fake_review)
    monkeypatch.setattr(run_ticket, "_latest_review_feedback", lambda _rws: "fix me")
    monkeypatch.setattr(run_ticket, "_invoke_fix_agent", lambda *_a, **_kw: calls.__setitem__("fix", calls["fix"] + 1))
    monkeypatch.setattr(
        run_ticket,
        "_commit_fix_agent_changes_safely",
        lambda *_a, **_kw: (calls.__setitem__("commit", calls["commit"] + 1) or (True, None)),
    )
    monkeypatch.setattr(
        run_ticket,
        "_run_gate_with_self_correction",
        lambda *_a, **_kw: calls.__setitem__("gate", calls["gate"] + 1),
    )
    monkeypatch.setattr(run_ticket, "_delivery_stage_refused", lambda *_a, **_kw: calls["refused"].append(_a[2]) or "REFUSED")

    res = run_ticket._stage_review(
        _TICKET, tmp_path, "ticket/usr-99", "deadbeef", "resume", True, False, True, MagicMock(), lambda: "CANCELLED", SimpleNamespace(path=tmp_path, run_id="USR-99")
    )
    assert res is None
    assert calls == {"review": 3, "fix": 1, "commit": 1, "gate": 1, "refused": []}

    outcomes = iter([
        SimpleNamespace(outcome="failed", cause_code="review_exhausted_changes_required:round=3"),
        SimpleNamespace(outcome="retry", cause_code="retry:development"),
        SimpleNamespace(outcome="success", cause_code=None),
    ])
    assert run_ticket._stage_review(
        _TICKET, tmp_path, "ticket/usr-99", "deadbeef", "resume", True, False, True,
        MagicMock(), lambda: "CANCELLED", SimpleNamespace(path=tmp_path, run_id="USR-99")
    ) is None
    assert calls == {"review": 6, "fix": 3, "commit": 3, "gate": 3, "refused": []}

    repeated = {"review": 0}
    monkeypatch.setattr(
        run_ticket,
        "_review_candidate",
        lambda *_a, **_kw: repeated.__setitem__("review", repeated["review"] + 1)
        or SimpleNamespace(outcome="retry", cause_code="review_agent_crash"),
    )
    res2 = run_ticket._stage_review(
        _TICKET, tmp_path, "ticket/usr-99", "deadbeef", "resume", True, False, True, MagicMock(), lambda: "CANCELLED", SimpleNamespace(path=tmp_path, run_id="USR-99")
    )
    assert res2 == "REFUSED"
    assert repeated["review"] == max(len(run_ticket.stage_review._DEFAULT_HOST_CAPS) * 2, 6)
    assert calls["refused"] == ["review_retry:review_agent_crash"]

    # Owner policy 29/11: with review_required=false the reviewer never runs and the verdict is written.
    skipped: list[Any] = []
    monkeypatch.setattr(
        run_ticket, "load_routing_config",
        lambda: SimpleNamespace(run_caps=SimpleNamespace(review_rounds=2, review_required=False)),
    )
    monkeypatch.setattr(run_ticket.ticket_engine, "ensure_approved_verdict", skipped.append)
    before = repeated["review"]
    rws = SimpleNamespace(path=tmp_path, run_id="USR-99")
    assert run_ticket._stage_review(
        _TICKET, tmp_path, "ticket/usr-99", "deadbeef", "resume", True, False, True, MagicMock(), lambda: "CANCELLED", rws
    ) is None
    assert repeated["review"] == before and skipped == [rws]

def _changes_required(round_num: int) -> SimpleNamespace:
    return SimpleNamespace(
        outcome="retry",
        cause_code=f"retry:development\nchanges_required:round={round_num}",
    )


def _plant_review_resume_artifacts(tmp_path: Path) -> dict[str, str]:
    """Candidate plus review artifacts a later resume must still find."""
    from core.line.workspace import RunWorkspace, context_dir, write_context

    rws = RunWorkspace(
        project_id="darkfac",
        run_id="USR-99",
        branch="ticket/usr-99",
        path=tmp_path,
        base_sha="abc123",
    )
    write_context(rws, "review-1.md", "# Review round 1\n\nVerdict: changes_required\n")
    write_context(rws, "review_state.json", '{"rounds":[{"round":1,"verdict":"changes_required"}]}\n')
    (tmp_path / "feature.py").write_text("print('candidate')\n", encoding="utf-8")
    ctx = context_dir(rws)
    return {
        "review": (ctx / "review-1.md").read_text(encoding="utf-8"),
        "state": (ctx / "review_state.json").read_text(encoding="utf-8"),
        "candidate": (tmp_path / "feature.py").read_text(encoding="utf-8"),
        "review_path": str(ctx / "review-1.md"),
        "state_path": str(ctx / "review_state.json"),
        "candidate_path": str(tmp_path / "feature.py"),
    }


def _bind_stage_review_doubles(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[SimpleNamespace],
    review_rounds: int,
    calls: dict[str, Any],
) -> None:
    pending = iter(outcomes)

    def fake_review(*_a: Any, **_kw: Any) -> Any:
        calls["review"] += 1
        calls["fix_before"].append(calls["fix"])
        calls["gate_before"].append(calls["gate"])
        return next(pending)

    monkeypatch.setattr(run_ticket, "_reuse_current_approval", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        run_ticket,
        "load_routing_config",
        lambda: SimpleNamespace(
            run_caps=SimpleNamespace(review_rounds=review_rounds, review_required=True)
        ),
    )
    monkeypatch.setattr(run_ticket, "_review_candidate", fake_review)
    monkeypatch.setattr(run_ticket, "_latest_review_feedback", lambda _rws: "fix me")
    monkeypatch.setattr(
        run_ticket, "_invoke_fix_agent", lambda *_a, **_kw: calls.__setitem__("fix", calls["fix"] + 1)
    )
    monkeypatch.setattr(
        run_ticket,
        "_commit_fix_agent_changes_safely",
        lambda *_a, **_kw: (calls.__setitem__("commit", calls["commit"] + 1) or (True, None)),
    )
    monkeypatch.setattr(
        run_ticket,
        "_run_gate_with_self_correction",
        lambda *_a, **_kw: calls.__setitem__("gate", calls["gate"] + 1),
    )


def _run_scripted_stage_review(tmp_path: Path) -> Any:
    return run_ticket._stage_review(
        _TICKET,
        tmp_path,
        "ticket/usr-99",
        "deadbeef",
        "python C:\\dev\\DarkFac\\run_ticket.py USR-99 --resume-delivery",
        True,
        False,
        True,
        MagicMock(),
        lambda: "CANCELLED",
        SimpleNamespace(path=tmp_path, run_id="USR-99"),
    )


def test_stage_review_refuses_last_changes_required_without_fix_or_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The review of the last allowed fix must not spend a fix no review will see."""
    calls: dict[str, Any] = {"review": 0, "fix": 0, "commit": 0, "gate": 0, "fix_before": [], "gate_before": []}
    planted = _plant_review_resume_artifacts(tmp_path)
    _bind_stage_review_doubles(
        monkeypatch,
        [
            _changes_required(1),
            SimpleNamespace(outcome="retry", cause_code="review_agent_crash"),
            _changes_required(2),
        ],
        review_rounds=1,
        calls=calls,
    )

    result = _run_scripted_stage_review(tmp_path)

    assert result["ok"] is False
    assert result["exit_code"] == 1
    assert result["cause"] == "review_changes_required"
    assert "changes_required:round=2" in result["error"]
    assert "review_agent_crash" not in result["error"]
    assert result["worktree"] == str(tmp_path)
    assert result["branch"] == "ticket/usr-99"
    assert result["resume_command"].endswith("--resume-delivery")
    assert calls["review"] == 3
    assert calls["fix"] == 1
    assert calls["commit"] == 1
    assert calls["gate"] == 1
    assert calls["fix_before"] == [0, 1, 1]
    assert calls["gate_before"] == [0, 1, 1]
    assert Path(planted["review_path"]).read_text(encoding="utf-8") == planted["review"]
    assert Path(planted["state_path"]).read_text(encoding="utf-8") == planted["state"]
    assert Path(planted["candidate_path"]).read_text(encoding="utf-8") == planted["candidate"]


def test_stage_review_infra_retry_does_not_consume_the_only_review_round(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A route crash does not consume the round budget; with no fix allowed nothing is fixed."""
    calls: dict[str, Any] = {"review": 0, "fix": 0, "commit": 0, "gate": 0, "fix_before": [], "gate_before": []}
    planted = _plant_review_resume_artifacts(tmp_path)
    _bind_stage_review_doubles(
        monkeypatch,
        [
            SimpleNamespace(outcome="retry", cause_code="review_agent_crash"),
            _changes_required(1),
        ],
        review_rounds=0,
        calls=calls,
    )

    result = _run_scripted_stage_review(tmp_path)

    assert result["cause"] == "review_changes_required"
    assert "changes_required:round=1" in result["error"]
    assert calls == {
        "review": 2,
        "fix": 0,
        "commit": 0,
        "gate": 0,
        "fix_before": [0, 0],
        "gate_before": [0, 0],
    }
    assert Path(planted["candidate_path"]).read_text(encoding="utf-8") == planted["candidate"]
    assert Path(planted["state_path"]).read_text(encoding="utf-8") == planted["state"]


def test_stage_review_real_exhaustion_persists_for_same_digest_and_resets_for_new_digest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_stage_review`` + ``ReviewStage`` agree on exhaustion across resume and fresh candidates."""
    from core.line import routing as routing_mod, workspace as ws_mod
    from core.projects.models import ProjectDescriptor
    from tests.line.conftest import copy_bare_origin

    origin = copy_bare_origin(tmp_path / "origin.git")
    wt = tmp_path / "wt"
    subprocess.run(["git", "clone", str(origin), str(wt)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@t.local"], check=True)
    subprocess.run(["git", "-C", str(wt), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(wt), "checkout", "-b", "ticket/usr-99", "origin/main"], check=True, capture_output=True)
    (wt / "feature.py").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", "feature.py"], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-m", "v1"], check=True, capture_output=True)

    monkeypatch.setenv("DARKFAC_ARTIFACTS_ROOT", str(tmp_path / "artifacts"))
    rws = ws_mod.RunWorkspace(project_id="darkfac", run_id="USR-99", branch="ticket/usr-99", path=wt, base_sha="abc")
    ws_mod.write_context(rws, "progress.json", json.dumps({"harness": "claude"}))
    ws_mod.write_context(rws, "SPEC.md", "# SPEC\n")
    ws_mod.write_context(
        rws,
        "tickets.json",
        json.dumps([{"id": "USR-99", "acceptance": ["revisao respeita limite e reinicia"]}]),
    )

    cfg = routing_mod.load_routing_config().model_copy(
        update={"run_caps": routing_mod.load_routing_config().run_caps.model_copy(update={"review_rounds": 1, "review_required": True})}
    )
    agent_calls: list[str] = []

    def fake_agent(req: AgentRequest) -> AgentResult:
        agent_calls.append(req.harness)
        payload = {
            "verdict": "changes_required",
            "blocking": [{"file": "feature.py", "line": 1, "issue": "defect", "fix": "repair"}],
            "non_blocking": [],
        }
        return AgentResult(ok=True, text=json.dumps(payload), harness=req.harness, model=req.model, duration_s=0.01)

    monkeypatch.setattr(run_ticket, "_reuse_current_approval", lambda *_a, **_kw: False)
    monkeypatch.setattr(run_ticket, "load_routing_config", lambda: cfg)
    monkeypatch.setattr(
        run_ticket,
        "_resolve_project",
        lambda _t: ProjectDescriptor(id="darkfac", name="DarkFac", repo_url=str(origin), default_branch="main"),
    )
    monkeypatch.setattr(
        run_ticket,
        "_review_candidate",
        lambda t, w, ws: run_ticket.stage_review.ReviewStage(
            run_agent_func=fake_agent,
            pick_func=lambda *_a, **_kw: ("codex", None),
            routing_config=cfg,
        ).run(run_ticket._resolve_project(t), t.id, ws=ws, repo_dir=w, publish=False),
    )

    fixes = {"count": 0}
    fix_changes_candidate = True

    def fix_commit(*_a: Any, **_kw: Any) -> tuple[bool, Optional[str]]:
        fixes["count"] += 1
        if not fix_changes_candidate:
            return True, None
        (wt / "feature.py").write_text(f"v{fixes['count'] + 1}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "commit", "-am", f"fix {fixes['count']}"], check=True, capture_output=True)
        return True, None

    monkeypatch.setattr(run_ticket, "_invoke_fix_agent", lambda *_a, **_kw: None)
    monkeypatch.setattr(run_ticket, "_commit_fix_agent_changes_safely", fix_commit)
    monkeypatch.setattr(run_ticket, "_run_gate_with_self_correction", lambda *_a, **_kw: None)

    first = run_ticket._stage_review(
        _TICKET, wt, "ticket/usr-99", "abc", "resume", True, False, True, MagicMock(), lambda: "CANCELLED", rws
    )
    assert first["cause"] == "review_changes_required"
    assert "round=2" in first["error"]
    assert fixes["count"] == 1
    assert len(agent_calls) == 2

    # Resume applies the recorded feedback once; a fix that changes nothing keeps the digest,
    # so the exhausted verdict is replayed without calling the reviewer again.
    fix_changes_candidate = False
    replayed = run_ticket._stage_review(
        _TICKET, wt, "ticket/usr-99", "abc", "resume", True, False, True, MagicMock(), lambda: "CANCELLED", rws
    )
    assert replayed["cause"] == "review_changes_required"
    assert "round=2" in replayed["error"]
    assert fixes["count"] == 2
    assert len(agent_calls) == 2

    (wt / "feature.py").write_text("v3_new_candidate\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "commit", "-am", "new candidate"], check=True, capture_output=True)
    fresh = run_ticket._stage_review(
        _TICKET, wt, "ticket/usr-99", "abc", "resume", True, False, True, MagicMock(), lambda: "CANCELLED", rws
    )
    assert fresh["cause"] == "review_changes_required"
    assert "round=3" in fresh["error"]
    assert fixes["count"] == 3
    assert len(agent_calls) == 3
