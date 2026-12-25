"""The official affected gate self-corrects real candidate failures without a duplicate pre-check."""

from __future__ import annotations

import os
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.demands.models import DeliveryStatus, UserTicket
from core.demands.store import DemandsStore
from core.git.autonomy import GitAutonomyManager, TicketCompletionReport
from core.line.agent_cli import AgentResult, BoundedProcessResult

import run_ticket


def _init_git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@darkfac.local"], cwd=str(path), check=True, capture_output=True)
    (path / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(path), check=True, capture_output=True)


def _seed_ticket_ledger(repo: Path, ticket: UserTicket) -> None:
    demands_dir = repo / ".factory" / "demands"
    demands_dir.mkdir(parents=True)
    DemandsStore(demands_dir / "demands.json").save_ticket(ticket)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "ledger init"], cwd=str(repo), check=True, capture_output=True)


def _branch(repo: Path, name: str) -> None:
    subprocess.run(["git", "checkout", "-b", name], cwd=str(repo), check=True, capture_output=True)


def _commit_all(repo: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=str(repo), check=True, capture_output=True)


def test_gate_environment_resolves_candidate_and_preserves_fleet_state(tmp_path: Path, monkeypatch) -> None:
    """The actual project-root helper sees the delivery candidate in the gate environment."""
    shared = tmp_path / "shared"
    candidate = tmp_path / "candidate"
    shared.mkdir()
    candidate.mkdir()
    _init_git_repo(shared)
    _init_git_repo(candidate)
    (shared / "primary-checkout.py").write_text("owner changes\n", encoding="utf-8")

    fleet_state = tmp_path / "fleet-state"
    monkeypatch.setenv("DARKFAC_PROJECT_ROOT", str(shared))
    monkeypatch.setenv("DARKFAC_STATE_ROOT", str(fleet_state))
    env = run_ticket._gate_environment(candidate)
    from core.paths import project_root, state_root

    assert project_root() == shared.resolve()  # process environment itself is not mutated
    with patch.dict(os.environ, env):
        assert project_root() == candidate.resolve()
        assert state_root() == fleet_state.resolve()
        assert subprocess.run(
            ["git", "status", "--porcelain"], cwd=project_root(), capture_output=True,
            text=True, check=True,
        ).stdout.strip() == ""

        (candidate / "candidate-change.py").write_text("uncommitted candidate edit\n", encoding="utf-8")
        assert subprocess.run(
            ["git", "status", "--porcelain"], cwd=project_root(), capture_output=True,
            text=True, check=True,
        ).stdout.strip() == "?? candidate-change.py"

    assert subprocess.run(
        ["git", "status", "--porcelain"], cwd=shared, capture_output=True, text=True, check=True
    ).stdout.strip() == "?? primary-checkout.py"
    assert os.environ["DARKFAC_PROJECT_ROOT"] == str(shared)
    assert os.environ["DARKFAC_STATE_ROOT"] == str(fleet_state)


def test_remote_gate_retry_reuses_candidate_environment(tmp_path: Path, monkeypatch) -> None:
    candidate = tmp_path / "candidate"
    checkout = tmp_path / "operational"
    candidate.mkdir()
    checkout.mkdir()
    monkeypatch.setenv("DARKFAC_PROJECT_ROOT", str(checkout))
    monkeypatch.setenv("DARKFAC_STATE_ROOT", str(tmp_path / "fleet-state"))
    monkeypatch.setattr(run_ticket, "GATE_REMOTE_RETRIES", 1)
    monkeypatch.setattr(run_ticket.time, "sleep", lambda _delay: None)
    calls = []

    def fake_run_bounded(_cmd, **kwargs):
        calls.append(kwargs)
        return BoundedProcessResult(stdout="[HARNESS_PASS]", stderr="", returncode=0, duration_s=0.1)

    monkeypatch.setattr(run_ticket, "_run_bounded", fake_run_bounded)
    initial = BoundedProcessResult(
        stdout="[REMOTE_JOB_LOST] worker gone", stderr="", returncode=1, duration_s=0.1,
    )
    # Exercise actual retry path and its environment builder after a remote failure.
    with patch.object(run_ticket, "_gate_remote_unavailable", return_value=True), \
         patch.object(run_ticket, "_rotate_gate_workers", return_value=None):
        result = run_ticket._retry_gate_remote_unavailable(
            ["runner.py", "--remote-required"], initial, candidate, [], 1, True, lambda: False,
        )

    assert result.returncode == 0
    assert calls[0]["cwd"] == candidate
    assert calls[0]["env"]["DARKFAC_PROJECT_ROOT"] == str(candidate.resolve())
    assert calls[0]["env"]["DARKFAC_STATE_ROOT"] == str(tmp_path / "fleet-state")


def _run_real_gate_for_candidate(candidate: Path, state_root: Path, *, dirty: bool = False):
    """Run this checkout's runner against a tiny candidate through the delivery gate.

    The runner module lives outside the candidate, so ``Path(__file__)`` would
    bind the harness to the wrong tree. Only ``DARKFAC_PROJECT_ROOT`` from
    ``_gate_environment`` can make the cleanliness check see the candidate.
    """
    from core.line import ticket_stages

    gate_config = candidate / "harness.config.json"
    gate_config.write_text(json.dumps({"steps": [{
        "name": "candidate_smoke",
        "cmd": "python -m pytest -q --color=no -c pytest.ini --noconftest -p no:cacheprovider tests/test_candidate_smoke.py",
        "quick": True,
        "kind": "test",
        "profiles": ["full"],
    }]}), encoding="utf-8")
    (candidate / "pytest.ini").write_text("[pytest]\naddopts =\n", encoding="utf-8")
    (candidate / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n*.pyc\n", encoding="utf-8")
    test_dir = candidate / "tests"
    test_dir.mkdir(exist_ok=True)
    (test_dir / "test_candidate_smoke.py").write_text(
        "def test_candidate_smoke():\n    assert 2 + 2 == 4\n", encoding="utf-8"
    )
    _commit_all(candidate, "add candidate harness fixture")
    if dirty:
        (candidate / "candidate-edit.py").write_text(
            "uncommitted candidate edit\n", encoding="utf-8"
        )

    runner = Path(run_ticket.__file__).resolve().parent / "core" / "harness" / "runner.py"
    gate_cmd = [
        sys.executable, str(runner), "--quick", "--local", "--no-cache",
        "--config", str(gate_config),
    ]
    attempts: list[dict] = []
    gate_state = ticket_stages.GateState()
    progress = SimpleNamespace(phase=lambda *_args, **_kwargs: None)
    with patch.dict(os.environ, {
        "DARKFAC_HARNESS_STATE_DIR": str(state_root.resolve()),
        "DARKFAC_SUITE_LOCK": "off",
    }), \
         patch.object(run_ticket, "_gate_build_command", return_value=gate_cmd), \
         patch.object(run_ticket, "_wait_gate_grokbox_if_needed"), \
         patch.object(run_ticket, "_wait_gate_ram_if_local", return_value=None):
        step, command, result = run_ticket._gate_run_official(
            gate_state, candidate, progress, attempts, True, "resume",
        )
    return gate_state, step, command, result


def test_real_gate_binds_clean_candidate_when_operational_checkout_is_dirty(
    tmp_path: Path, monkeypatch,
) -> None:
    shared = tmp_path / "shared"
    candidate = tmp_path / "candidate"
    shared.mkdir()
    candidate.mkdir()
    _init_git_repo(shared)
    _init_git_repo(candidate)
    (shared / "owner-change.py").write_text("keep this dirty change\n", encoding="utf-8")
    shared_before = subprocess.run(
        ["git", "status", "--porcelain"], cwd=shared, capture_output=True,
        text=True, check=True,
    ).stdout

    fleet_state = tmp_path / "fleet-state"
    fleet_state.mkdir()
    (fleet_state / "marker.txt").write_text("shared-fleet-state\n", encoding="utf-8")
    monkeypatch.setenv("DARKFAC_PROJECT_ROOT", str(shared))
    monkeypatch.setenv("DARKFAC_STATE_ROOT", str(fleet_state))
    gate_state, _step, _command, result = _run_real_gate_for_candidate(
        candidate, fleet_state,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "[HARNESS_PASS]" in result.stdout
    assert "[TEST_COUNT] count=1" in result.stdout
    assert "owner-change.py" not in result.stdout
    assert gate_state.last_cause != "gate_dirty_worktree"
    assert subprocess.run(
        ["git", "status", "--porcelain"], cwd=shared, capture_output=True,
        text=True, check=True,
    ).stdout == shared_before
    assert (shared / "owner-change.py").read_text(encoding="utf-8") == "keep this dirty change\n"
    assert (fleet_state / "marker.txt").read_text(encoding="utf-8") == "shared-fleet-state\n"
    assert os.environ["DARKFAC_STATE_ROOT"] == str(fleet_state)
    assert os.environ["DARKFAC_PROJECT_ROOT"] == str(shared)


def test_real_gate_classifies_dirty_candidate_and_reports_its_paths(
    tmp_path: Path, monkeypatch,
) -> None:
    from core.line import ticket_stages

    shared = tmp_path / "shared"
    candidate = tmp_path / "candidate"
    shared.mkdir()
    candidate.mkdir()
    _init_git_repo(shared)
    _init_git_repo(candidate)
    (shared / "owner-change.py").write_text("keep this dirty change\n", encoding="utf-8")
    fleet_state = tmp_path / "fleet-state"
    fleet_state.mkdir()
    (fleet_state / "marker.txt").write_text("shared-fleet-state\n", encoding="utf-8")
    monkeypatch.setenv("DARKFAC_PROJECT_ROOT", str(shared))
    monkeypatch.setenv("DARKFAC_STATE_ROOT", str(fleet_state))

    gate_state, step, command, result = _run_real_gate_for_candidate(
        candidate, fleet_state, dirty=True,
    )
    attempts: list[dict] = []
    should_stop = run_ticket._gate_classify_failure(
        gate_state, command, result, candidate, attempts, True, "resume",
    )

    assert step == ticket_stages.STEP_PROCEED
    assert should_stop is True
    assert gate_state.last_cause == "gate_dirty_worktree"
    assert "[TEST_COUNT] count=0" in result.stdout
    assert "[DIRTY_PATHS] candidate-edit.py" in result.stdout
    assert "owner-change.py" not in result.stdout
    assert attempts[-1]["cause"] == "gate_dirty_worktree"
    assert (shared / "owner-change.py").read_text(encoding="utf-8") == "keep this dirty change\n"
    assert (fleet_state / "marker.txt").read_text(encoding="utf-8") == "shared-fleet-state\n"


def test_gate_failure_reinvokes_agent_with_distilled_log_then_retries(tmp_path: Path) -> None:
    """Gate failure: the launcher reinvokes the agent in place and reruns the gate (USR-245, AC1)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    ticket = UserTicket(
        id="USR-245", project_id="darkfac", title="Test Ticket",
        problem_statement="Test problem", status=DeliveryStatus.PLANNED,
    )
    _seed_ticket_ledger(repo, ticket)

    _branch(repo, "ticket/usr-245")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "feat: code")

    gate_calls: list[list[str]] = []

    def fake_run_bounded(argv, **kwargs):
        gate_calls.append(argv)
        if len(gate_calls) == 1:
            return BoundedProcessResult(stdout="1 failed, 10 passed", stderr="", returncode=1, duration_s=5.0)
        return BoundedProcessResult(stdout="11 passed", stderr="", returncode=0, duration_s=5.0)

    fix_calls: list[str] = []

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        assert fixed_ticket.id == "USR-245"
        assert feedback  # the distilled gate log, never empty
        (Path(cwd) / "code.py").write_text("x = 2  # fixed\n", encoding="utf-8")  # edited, NOT committed
        return AgentResult(ok=True, text="fixed", harness="claude", duration_s=0.1)

    fake_success_report = TicketCompletionReport(
        ok=True, ticket_id="USR-245", commit_sha="cafebabe", message="Delivered successfully",
    )

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix), \
         patch.object(GitAutonomyManager, "complete_ticket", return_value=fake_success_report), \
         patch.object(GitAutonomyManager, "sweep_stale"):
        result = run_ticket.resume_delivery(
            "USR-245", worktree_path=repo, skip_validation=False, return_result=True
        )

    assert result["exit_code"] == 0
    assert len(gate_calls) == 2, "the gate must be rerun after the in-place fix"
    assert subprocess.run(
        ["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True
    ).stdout.strip() == "", "the agent's uncommitted edit must have been committed before the gate reran"
    assert "fix(autocorrecao): ajuste do agente apos falha em gate [USR-245]" in subprocess.run(
        ["git", "log", "--format=%s"], cwd=str(repo), capture_output=True, text=True
    ).stdout
    assert fix_calls == ["portao oficial (python core/harness/runner.py --profile pr)"]
    assert result["self_correction_log"] == [{
        "event": "reinvocation", "attempt": 1, "stage": "gate", "cause": "gate_failed",
        "duration_s": 0.1, "limit_s": run_ticket.FIX_AGENT_TIMEOUT_S, "changed": True,
    }], "the final report must list every reinvocation with cause, duration, and limit (USR-249, AC2)"


def test_gate_failure_gives_up_after_max_fix_attempts(tmp_path: Path, capsys) -> None:
    """A gate that never turns green exhausts GATE_FIX_ATTEMPTS, then fails with a resume command."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    ticket = UserTicket(
        id="USR-245", project_id="darkfac", title="Test Ticket",
        problem_statement="Test problem", status=DeliveryStatus.PLANNED,
    )
    _seed_ticket_ledger(repo, ticket)

    _branch(repo, "ticket/usr-245")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "feat: code")

    gate_calls: list[list[str]] = []

    def fake_run_bounded(argv, **kwargs):
        gate_calls.append(argv)
        return BoundedProcessResult(stdout="1 failed, 10 passed", stderr="", returncode=1, duration_s=5.0)

    fix_calls: list[str] = []

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        (Path(cwd) / "code.py").write_text(f"x = {len(fix_calls) + 10}\n", encoding="utf-8")
        return AgentResult(ok=True, text="tentei mas nao corrigi", harness="claude", duration_s=0.1)

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix):
        code = run_ticket.resume_delivery("USR-245", worktree_path=repo, skip_validation=False)

    assert code == 1
    assert len(gate_calls) == run_ticket.GATE_FIX_ATTEMPTS + 1, "initial attempt + GATE_FIX_ATTEMPTS retries"
    assert len(fix_calls) == run_ticket.GATE_FIX_ATTEMPTS, "no fix is attempted after the last gate run"

    captured = capsys.readouterr()
    assert "[ERRO NO PORTÃO OFICIAL]" in captured.err
    assert "Worktree preservada para diagnóstico" in captured.err
    assert "--resume-delivery USR-245" in captured.err


@pytest.mark.parametrize("gate_stdout", [
    "[STEP_FAIL] unit_and_integration_tests_parallel (timeout exceeded)\n",
    "[STEP_TIMEOUT] affected tests phase=collection\n",  # EC-02: affected.py budget hit, exit 75, no fix agent
    "[STEP_TIMEOUT] affected tests phase=execution\n",
])
def test_gate_timeout_fails_immediately_without_reinvoking_the_agent(
    tmp_path: Path, capsys, gate_stdout: str
) -> None:
    """USR-249 (USR-239 incident): the official gate reprova por timeout interno do passo (3000s),
    nao por um teste de verdade -- `runner.py::run_step` retorna ao processo normalmente (0/1/2, nunca
    124), com `[STEP_FAIL] ... (timeout exceeded)` no stdout. A autocorrecao do USR-245 reinvocou o
    agente duas vezes mesmo assim (~28 min extras sem nada para o agente consertar). Agora o run termina
    na hora, com causa explicita `gate_timeout`, worktree preservada e o agente nunca e reinvocado."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    ticket = UserTicket(
        id="USR-245", project_id="darkfac", title="Test Ticket",
        problem_statement="Test problem", status=DeliveryStatus.PLANNED,
    )
    _seed_ticket_ledger(repo, ticket)

    _branch(repo, "ticket/usr-245")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "feat: code")

    gate_calls: list[list[str]] = []

    def fake_run_bounded(argv, **kwargs):
        gate_calls.append(argv)
        return BoundedProcessResult(
            stdout=gate_stdout,
            stderr="", returncode=1, duration_s=3000.1, timed_out=False,
        )

    fix_calls: list[str] = []

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        return AgentResult(ok=True, text="fixed", harness="claude", duration_s=0.1)

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix):
        result = run_ticket.resume_delivery(
            "USR-245", worktree_path=repo, skip_validation=False, return_result=True
        )

    assert len(gate_calls) == 1, "a timeout/infra gate failure must stop on the first attempt"
    assert fix_calls == [], "the agent must never be reinvoked after a gate timeout (USR-249)"
    assert result["ok"] is False
    assert result["cause"] == "gate_timeout"
    assert result["exit_code"] == 75
    assert result["self_correction_log"] == [{
        "event": "timeout", "attempt": 1, "stage": "gate", "cause": "gate_timeout",
        "duration_s": 3000.1, "limit_s": run_ticket.GATE_TIMEOUT_S,
    }]

    captured = capsys.readouterr()
    assert "[TIMEOUT/INFRA NO PORTÃO OFICIAL]" in captured.err
    assert "Worktree preservada para diagnóstico" in captured.err
    assert "--resume-delivery USR-245" in captured.err
    assert "NAO reinvocado" in captured.err


def _time_cap_output(progress: str = "....s...  [ 68%]\n......C:/x/main.py:365: Warning", **codes: int) -> str:
    result = {"discovered_count": 1051, "exit_codes": {"static_types": 0, "affected_tests": 124, **codes}}
    return (
        f"[TEST_PHASE] execution marker=not serial workers=3\n{progress}\n"
        '[AFFECTED_TIME_CAP] {"cap_sec": 900, "phase": "execution"}\n'
        f"[STEP_TIMEOUT] affected tests phase=execution\n[HARNESS_RESULT] {json.dumps(result)}\n[HARNESS_FAIL]\n"
    )


@pytest.mark.parametrize(("output", "expected"), [
    (_time_cap_output(), True),
    (_time_cap_output("tests/test_a.py ....s..  [ 5%]"), True),
    (_time_cap_output("....F...  [ 68%]"), False),  # killed pytest prints no FAILED summary
    (_time_cap_output("tests/test_a.py ..E..  [ 5%]"), False),
    (_time_cap_output("....  [ 9%]\nF"), False),
    (_time_cap_output("....  [ 9%]\nFor more information see x"), True),
    (_time_cap_output("FAILED tests/test_a.py::test_x - boom"), False),
    (_time_cap_output(static_types=1), False),
    (_time_cap_output().replace("[AFFECTED_TIME_CAP]", "tests/t.py::t[[AFFECTED_TIME_CAP]]"), False),
    ("[STEP_TIMEOUT] affected tests phase=execution\n", False),
])
def test_only_a_time_cap_without_failing_tests_is_left_to_the_ci(output: str, expected: bool) -> None:
    assert run_ticket._gate_cap_without_failure(output) is expected


@pytest.mark.parametrize("no_push", [False, True])
def test_local_time_cap_delivers_only_with_the_pr_tests_required(tmp_path: Path, no_push: bool) -> None:
    """Owner, 25/12/2026: the Linux CI is the gate when this host only ran out of time. The requirement
    must survive a resume that reuses the validation, and no PR (--no-push) means no fallback."""
    repo = _repo_on_ticket_branch(tmp_path)
    gate_calls: list[list[str]] = []
    required: list[str | None] = []

    def fake_run_bounded(argv, **kwargs):
        gate_calls.append(argv)
        return BoundedProcessResult(stdout=_time_cap_output(), stderr="", returncode=1, duration_s=905.0)

    def fake_complete(self, **kwargs):
        required.append(self.required_ci_check)
        return TicketCompletionReport(ok=True, ticket_id="USR-249", commit_sha="cafebabe", message="ok")

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._candidate_binding", return_value=("digest", "policy")), \
         patch.object(GitAutonomyManager, "complete_ticket", new=fake_complete), \
         patch.object(GitAutonomyManager, "sweep_stale"):
        results = [
            run_ticket.resume_delivery("USR-249", worktree_path=repo, no_push=no_push, return_result=True)
            for _ in range(2)
        ]

    if no_push:
        assert [r["cause"] for r in results] == ["gate_timeout"] * 2 and required == []
        return
    assert [r["exit_code"] for r in results] == [0, 0]
    assert required == ["pr-tests", "pr-tests"]
    assert len(gate_calls) == 1, "the second delivery reuses the validation and still requires the CI"
    assert results[0]["self_correction_log"][-1]["event"] == "ci_delegated"


def test_test_level_timeout_expired_is_a_test_failure_not_gate_infra() -> None:
    """EC-02: a `subprocess.TimeoutExpired` raised inside a failing test has no STEP_TIMEOUT summary."""
    out = "FAILED tests/test_x.py::test_a - subprocess.TimeoutExpired: Command 'x' timed out\n1 failed in 3s\n"
    res = BoundedProcessResult(stdout=out, stderr="", returncode=1, duration_s=3.0, timed_out=False)
    assert run_ticket._gate_failure_is_timeout(res) is False


def test_gate_suite_lock_contention_fails_immediately_without_reinvoking_the_agent(
    tmp_path: Path, capsys
) -> None:
    """USR-249: reproduced live while diagnosing this very ticket's own delivery -- a sibling worktree
    on the same host held `core/harness/suite_lock.py`'s machine-wide lock for the whole step budget, so
    `unit_and_integration_tests_parallel` never reached collection (`[SUITE_LOCK] waiting: held by pid
    ...]`, `discovered_count=0`, exit 124 on the *outer* harness run). Nothing in the diff caused this,
    so it must be classified the same as `(timeout exceeded)`: stop immediately, never reinvoke."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    ticket = UserTicket(
        id="USR-245", project_id="darkfac", title="Test Ticket",
        problem_statement="Test problem", status=DeliveryStatus.PLANNED,
    )
    _seed_ticket_ledger(repo, ticket)

    _branch(repo, "ticket/usr-245")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "feat: code")

    gate_calls: list[list[str]] = []

    def fake_run_bounded(argv, **kwargs):
        gate_calls.append(argv)
        return BoundedProcessResult(
            stdout="[SUITE_LOCK] waiting: held by pid 261036 on AI_Notebook since 01:38:34\n"
                   "[SUITE_LOCK] timed out after 3000s waiting for the machine-wide lock\n",
            stderr="", returncode=124, duration_s=3000.0, timed_out=False,
        )

    fix_calls: list[str] = []

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        return AgentResult(ok=True, text="fixed", harness="claude", duration_s=0.1)

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix):
        result = run_ticket.resume_delivery(
            "USR-245", worktree_path=repo, skip_validation=False, return_result=True
        )

    assert len(gate_calls) == 1, "suite-lock contention must stop on the first attempt"
    assert fix_calls == [], "the agent must never be reinvoked after suite-lock contention (USR-249)"
    assert result["ok"] is False
    assert result["cause"] == "gate_timeout"
    assert result["self_correction_log"] == [{
        "event": "timeout", "attempt": 1, "stage": "gate", "cause": "gate_timeout",
        "duration_s": 3000.0, "limit_s": run_ticket.GATE_TIMEOUT_S,
    }]

    captured = capsys.readouterr()
    assert "[TIMEOUT/INFRA NO PORTÃO OFICIAL]" in captured.err
    assert "NAO reinvocado" in captured.err


def _gate_first_output_reinvokes(tmp_path: Path, stdout: str, returncode: int = 1) -> tuple[list[str], dict]:
    """Run resume_delivery with a fake gate whose first run prints `stdout`; the second passes."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    ticket = UserTicket(
        id="USR-249", project_id="darkfac", title="Test Ticket",
        problem_statement="Test problem", status=DeliveryStatus.PLANNED,
    )
    _seed_ticket_ledger(repo, ticket)
    _branch(repo, "ticket/usr-249")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "feat: code")

    gate_calls: list[list[str]] = []

    def fake_run_bounded(argv, **kwargs):
        gate_calls.append(argv)
        if len(gate_calls) == 1:
            return BoundedProcessResult(stdout=stdout, stderr="", returncode=returncode, duration_s=5.0)
        return BoundedProcessResult(stdout="11 passed", stderr="", returncode=0, duration_s=5.0)

    fix_calls: list[str] = []

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        (Path(cwd) / "code.py").write_text("x = 3  # fixed\n", encoding="utf-8")
        return AgentResult(ok=True, text="fixed", harness="claude", duration_s=0.1)

    report = TicketCompletionReport(ok=True, ticket_id="USR-249", commit_sha="cafebabe", message="ok")
    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix), \
         patch.object(GitAutonomyManager, "complete_ticket", return_value=report), \
         patch.object(GitAutonomyManager, "sweep_stale"):
        result = run_ticket.resume_delivery(
            "USR-249", worktree_path=repo, skip_validation=False, return_result=True
        )
    return fix_calls, result


def test_suite_lock_acquired_then_real_pytest_failure_reinvokes_the_agent(tmp_path: Path) -> None:
    out = "[SUITE_LOCK] acquired slot 1 after waiting 42s\nFAILED tests/x.py::t - assert 0\n1 failed, 3 passed\n"
    fix_calls, result = _gate_first_output_reinvokes(tmp_path, out)
    assert len(fix_calls) == 1
    assert result["exit_code"] == 0


def test_remote_fallback_with_real_pytest_failure_reinvokes_the_agent(tmp_path: Path) -> None:
    out = "[REMOTE_JOB_LOST] worker gone\n[REMOTE_FALLBACK] running locally\nFAILED tests/x.py::t - assert 0\n"
    fix_calls, result = _gate_first_output_reinvokes(tmp_path, out)
    assert len(fix_calls) == 1
    assert result["exit_code"] == 0


def test_suite_lock_timed_out_does_not_reinvoke_the_agent(tmp_path: Path) -> None:
    fix_calls, result = _gate_first_output_reinvokes(
        tmp_path, "[SUITE_LOCK] timed out after 3000s waiting for the lock\n"
    )
    assert fix_calls == []
    assert result["cause"] == "gate_timeout"


def test_remote_job_lost_without_pytest_failure_does_not_reinvoke_the_agent(tmp_path: Path) -> None:
    fix_calls, result = _gate_first_output_reinvokes(tmp_path, "[REMOTE_JOB_LOST] worker gone\n")
    assert fix_calls == []
    assert result["cause"] == "gate_timeout"


def _repo_on_ticket_branch(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    ticket = UserTicket(
        id="USR-249", project_id="darkfac", title="Test Ticket",
        problem_statement="Test problem", status=DeliveryStatus.PLANNED,
    )
    _seed_ticket_ledger(repo, ticket)
    _branch(repo, "ticket/usr-249")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "feat: code")
    return repo


def test_fix_agent_that_edits_without_committing_is_committed_and_gate_reruns_clean(tmp_path: Path) -> None:
    """USR-249: the gate refuses a dirty candidate, so the loop commits the agent's edit before rerunning."""
    repo = _repo_on_ticket_branch(tmp_path)
    dirty_at_gate: list[bool] = []

    def fake_run_bounded(argv, **kwargs):
        dirty = bool(subprocess.run(
            ["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True
        ).stdout.strip())
        dirty_at_gate.append(dirty)
        if dirty:
            return BoundedProcessResult(
                stdout="[ERROR] Candidate worktree is dirty; commit or use a clean checkout\n[HARNESS_FAIL]",
                stderr="", returncode=1, duration_s=0.1,
            )
        if len(dirty_at_gate) == 1:
            return BoundedProcessResult(stdout="1 failed", stderr="", returncode=1, duration_s=0.1)
        return BoundedProcessResult(stdout="11 passed", stderr="", returncode=0, duration_s=0.1)

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        (Path(cwd) / "code.py").write_text("x = 99  # fixed\n", encoding="utf-8")
        return AgentResult(ok=True, text="fixed", harness="claude", duration_s=0.1)

    report = TicketCompletionReport(ok=True, ticket_id="USR-249", commit_sha="cafebabe", message="ok")
    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix), \
         patch.object(GitAutonomyManager, "complete_ticket", return_value=report), \
         patch.object(GitAutonomyManager, "sweep_stale"):
        result = run_ticket.resume_delivery("USR-249", worktree_path=repo, skip_validation=False, return_result=True)

    assert result["exit_code"] == 0
    assert dirty_at_gate == [False, False]
    assert result["self_correction_log"][0]["changed"] is True


def test_fix_agent_that_changes_nothing_stops_with_fix_agent_no_changes(tmp_path: Path) -> None:
    repo = _repo_on_ticket_branch(tmp_path)
    gate_calls: list[list[str]] = []
    fix_calls: list[str] = []

    def fake_run_bounded(argv, **kwargs):
        gate_calls.append(argv)
        return BoundedProcessResult(stdout="1 failed, 10 passed", stderr="", returncode=1, duration_s=0.1)

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        return AgentResult(ok=True, text="nada a fazer", harness="claude", duration_s=0.1)

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix):
        result = run_ticket.resume_delivery("USR-249", worktree_path=repo, skip_validation=False, return_result=True)

    assert result["ok"] is False
    assert result["cause"] == "fix_agent_no_changes"
    assert len(fix_calls) == 1 and len(gate_calls) == 1
    assert result["self_correction_log"][0]["changed"] is False


def test_failed_gate_test_ids_reach_delivery_child_console_report(tmp_path: Path, capsys) -> None:
    repo = _repo_on_ticket_branch(tmp_path)
    gate_output = "\n".join([
        "=========================== short test summary info ===========================",
        "FAILED tests/test_alpha.py::test_first - AssertionError",
        "FAILED tests/test_beta.py::test_second - RuntimeError",
        "========================= 2 failed in 0.1s ==========================",
    ])

    def fake_run_bounded(argv, **kwargs):
        return BoundedProcessResult(stdout=gate_output, stderr="", returncode=1, duration_s=0.1)

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        return AgentResult(ok=True, text="nada a fazer", harness="claude", duration_s=0.1)

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix):
        result = run_ticket.resume_delivery("USR-249", worktree_path=repo, skip_validation=False, return_result=True)

    run_ticket._report_delivery_child_failure(
        BoundedProcessResult(returncode=1), result, True, "USR-249", repo
    )
    console = capsys.readouterr().err
    assert result["failed_tests"] == [
        "tests/test_alpha.py::test_first", "tests/test_beta.py::test_second",
    ]
    assert "Testes reprovados: tests/test_alpha.py::test_first, tests/test_beta.py::test_second" in console
    assert "Cauda do log do portao:" in console
    assert "2 failed in 0.1s" in console


def test_failed_gate_without_pytest_failure_lines_shows_redacted_log_tail(tmp_path: Path, capsys) -> None:
    repo = _repo_on_ticket_branch(tmp_path)
    secret = "sk-abcdefghijklmnopqrs"
    gate_output = (
        "runner infrastructure failed\n[HARNESS_FAIL] worker unavailable\n"
        f"OPENAI_API_KEY={secret}"
    )

    def fake_run_bounded(argv, **kwargs):
        return BoundedProcessResult(stdout=gate_output, stderr="", returncode=1, duration_s=0.1)

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        return AgentResult(ok=True, text="nada a fazer", harness="claude", duration_s=0.1)

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix):
        result = run_ticket.resume_delivery("USR-249", worktree_path=repo, skip_validation=False, return_result=True)

    run_ticket._report_delivery_child_failure(
        BoundedProcessResult(returncode=1), result, True, "USR-249", repo
    )
    console = capsys.readouterr().err
    assert result["failed_tests"] == []
    assert "Cauda do log do portao:" in console
    assert "runner infrastructure failed\n[HARNESS_FAIL] worker unavailable" in console
    assert secret not in result["gate_log_tail"]
    assert result["gate_log_tail"].endswith("[REDACTED]")


def test_gate_reporting_dirty_worktree_stops_without_reinvoking_the_agent(tmp_path: Path) -> None:
    repo = _repo_on_ticket_branch(tmp_path)
    fix_calls: list[str] = []

    def fake_run_bounded(argv, **kwargs):
        return BoundedProcessResult(
            stdout="[ERROR] Candidate worktree is dirty; commit or use a clean checkout before running "
                   "the official harness\n[HARNESS_FAIL]",
            stderr="", returncode=1, duration_s=0.1,
        )

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        return AgentResult(ok=True, text="fixed", harness="claude", duration_s=0.1)

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix):
        result = run_ticket.resume_delivery("USR-249", worktree_path=repo, skip_validation=False, return_result=True)

    assert fix_calls == []
    assert result["ok"] is False
    assert result["cause"] == "gate_dirty_worktree"


def test_fix_commit_failure_ends_the_loop_with_fix_commit_failed(tmp_path: Path, capsys) -> None:
    repo = _repo_on_ticket_branch(tmp_path)
    fix_calls: list[str] = []

    def fake_run_bounded(argv, **kwargs):
        return BoundedProcessResult(stdout="1 failed, 10 passed", stderr="", returncode=1, duration_s=0.1)

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        (Path(cwd) / "code.py").write_text("x = 7\n", encoding="utf-8")
        return AgentResult(ok=True, text="fixed", harness="claude", duration_s=0.1)

    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix), \
         patch.object(GitAutonomyManager, "commit_ticket", side_effect=RuntimeError("secret detected")):
        result = run_ticket.resume_delivery("USR-249", worktree_path=repo, skip_validation=False, return_result=True)

    assert result["ok"] is False
    assert result["cause"] == "fix_commit_failed"
    assert len(fix_calls) == 1
    assert result["self_correction_log"][-1] == {
        "event": "infra_error", "attempt": 1, "stage": "gate", "cause": "fix_commit_failed",
        "error": "secret detected",
    }
    err = capsys.readouterr().err
    assert "Worktree preservada" in err
    assert "secret detected" in err


def test_gate_requires_remote_when_configured_and_local_ram_cannot_fit_two_workers(monkeypatch) -> None:
    monkeypatch.setenv("DARKFAC_GATE_SCOPE", "full")
    """USR-354: busy_timeout on a remote slot must requeue, not fall to a 1-worker local gate."""
    ga = run_ticket.gate_ram
    low = ga.RamReading(3.4, 0)
    ok = ga.RamReading(16.0, 3)
    with patch.object(ga, "remote_workers_configured", return_value=True), \
         patch.object(ga, "measure_workers", return_value=low):
        assert run_ticket._gate_should_require_remote() is True
        assert run_ticket._wait_gate_ram_if_local(True) is None
    with patch.object(ga, "remote_workers_configured", return_value=True), \
         patch.object(ga, "measure_workers", return_value=ok):
        assert run_ticket._gate_should_require_remote() is False
    with patch.object(ga, "remote_workers_configured", return_value=False), \
         patch.object(ga, "measure_workers", return_value=low):
        assert run_ticket._gate_should_require_remote() is False


def test_gate_remote_busy_timeout_requeues_without_agent_or_local_fallback(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """USR-354: busy_timeout on the remote slot (RAM local < 2 workers) -> gate_remote_unavailable."""
    monkeypatch.setenv("DARKFAC_GATE_SCOPE", "full")
    # Fleet mode forces --local; CI runners may have it on, so pin the non-fleet path.
    from core.line import line_lock

    monkeypatch.delenv("DARKFAC_FLEET_MODE", raising=False)
    monkeypatch.setattr(line_lock, "is_fleet_mode", lambda *a, **k: False)
    monkeypatch.setattr(run_ticket.time, "sleep", lambda s: None)
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    ticket = UserTicket(
        id="USR-354", project_id="darkfac", title="Test Ticket",
        problem_statement="Test problem", status=DeliveryStatus.PLANNED,
    )
    _seed_ticket_ledger(repo, ticket)
    _branch(repo, "ticket/usr-354")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "feat: code")

    gate_calls: list[list[str]] = []

    def fake_run_bounded(argv, **kwargs):
        gate_calls.append(list(argv))
        return BoundedProcessResult(
            stdout="", stderr="RemoteRequiredError: --remote-required: all workers busy among ['http://desktop']\n",
            returncode=1, duration_s=52.0, timed_out=False,
        )

    fix_calls: list[str] = []

    def fake_fix(cwd, fixed_ticket, stage_label, feedback):
        fix_calls.append(stage_label)
        return AgentResult(ok=True, text="fixed", harness="claude", duration_s=0.1)

    # A failure traceback may contain exactly the infrastructure marker.
    real_failure = "--remote-required: all workers busy\n[HARNESS_RESULT] " + json.dumps({
        "discovered_count": 3, "exit_codes": {"unit_and_integration_tests_parallel": 1},
    })
    assert not run_ticket._gate_remote_unavailable(["--remote-required"], real_failure)
    assert not run_ticket._gate_failure_is_timeout(BoundedProcessResult(
        stdout=real_failure + "\n(timeout exceeded)", stderr="", returncode=1, duration_s=1.0,
    ))
    # USR-450: the gate lists the ids of THIS file, which carry the markers in the middle of the line.
    listed_ids = (
        "tests/test_x.py::test_gate_timeout[[STEP_TIMEOUT] affected tests phase=execution\\n]\n"
        "tests/test_x.py::test_gate_timeout[[STEP_FAIL] unit (timeout exceeded)\\n]\n"
        "FAILED tests/test_y.py::test_real - AssertionError\n"
    )
    for tail in ("", real_failure):
        assert not run_ticket._gate_failure_is_timeout(BoundedProcessResult(
            stdout=listed_ids + tail, stderr="", returncode=1, duration_s=572.7,
        ))

    ga = run_ticket.gate_ram
    with patch("run_ticket.PROJECT_ROOT", repo), \
         patch.object(ga, "remote_workers_configured", return_value=True), \
         patch.object(ga, "measure_workers", return_value=ga.RamReading(3.4, 0)), \
         patch("run_ticket._run_bounded", new=fake_run_bounded), \
         patch("run_ticket._invoke_fix_agent", new=fake_fix):
        result = run_ticket.resume_delivery(
            "USR-354", worktree_path=repo, skip_validation=False, return_result=True
        )
        no_ram = BoundedProcessResult(stdout="[HARNESS_RESULT] " + json.dumps({
            "discovered_count": 0, "exit_codes": {"unit_and_integration_tests_parallel": 75},
        }), stderr="", returncode=1, duration_s=0.1)
        with patch("run_ticket._run_bounded", return_value=no_ram):
            resource_wait = run_ticket.resume_delivery(
                "USR-354", worktree_path=repo, skip_validation=False, return_result=True)

    assert len(gate_calls) == 1 + run_ticket.GATE_REMOTE_RETRIES  # USR-372 bounded retries
    assert "--remote-required" in gate_calls[0] and "--local" not in gate_calls[0]
    assert fix_calls == []
    assert result["ok"] is False
    assert result["cause"] == run_ticket.GATE_CAUSE_REMOTE_UNAVAILABLE
    assert resource_wait["exit_code"] == 75 and resource_wait["cause"] == ga.CAUSE_INSUFFICIENT_RAM
    assert "--resume-delivery USR-354" in capsys.readouterr().err


def test_gate_remote_unavailable_retries_on_other_host_then_passes(tmp_path: Path, monkeypatch) -> None:
    """USR-372: gate_remote_unavailable is retried automatically on another worker."""
    monkeypatch.setenv("DARKFAC_GATE_SCOPE", "full")
    from core.line import line_lock

    monkeypatch.delenv("DARKFAC_FLEET_MODE", raising=False)
    monkeypatch.setattr(line_lock, "is_fleet_mode", lambda *a, **k: False)
    monkeypatch.setattr(run_ticket.time, "sleep", lambda s: None)
    monkeypatch.setenv("DARKFAC_TEST_WORKERS", "http://100.77.130.5:8080")
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    ticket = UserTicket(
        id="USR-372", project_id="darkfac", title="Test Ticket",
        problem_statement="Test problem", status=DeliveryStatus.PLANNED,
    )
    _seed_ticket_ledger(repo, ticket)
    _branch(repo, "ticket/usr-372")
    (repo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo, "feat: code")

    seen_workers: list[str] = []

    def fake_run_bounded(argv, **kwargs):
        if not any("runner.py" in str(a) for a in argv):
            return BoundedProcessResult(stdout="", stderr="", returncode=0, duration_s=0.1, timed_out=False)
        seen_workers.append(os.environ.get("DARKFAC_TEST_WORKERS", ""))
        if len(seen_workers) == 1:
            return BoundedProcessResult(
                stdout="", stderr="RemoteRequiredError: --remote-required: unreachable http://100.77.130.5:8080\n",
                returncode=1, duration_s=5.0, timed_out=False,
            )
        return BoundedProcessResult(stdout="[HARNESS_PASS]", stderr="", returncode=0, duration_s=5.0, timed_out=False)

    ga = run_ticket.gate_ram
    with patch("run_ticket.PROJECT_ROOT", repo),          patch.object(ga, "remote_workers_configured", return_value=True),          patch.object(ga, "measure_workers", return_value=ga.RamReading(3.4, 0)),          patch("run_ticket._run_bounded", new=fake_run_bounded):
        run_ticket.resume_delivery("USR-372", worktree_path=repo, skip_validation=False, return_result=True)

    assert len(seen_workers) == 2
    assert "100.77.130.5" in seen_workers[0]
    assert "100.77.130.5" not in seen_workers[1] and "100.78.181.90" in seen_workers[1]
    assert os.environ["DARKFAC_TEST_WORKERS"] == "http://100.77.130.5:8080"


def test_fleet_pr_gate_uses_remote_required_without_local_ram_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.line import line_lock

    monkeypatch.delenv("DARKFAC_GATE_SCOPE", raising=False)
    monkeypatch.setattr(line_lock, "is_fleet_mode", lambda: True)
    monkeypatch.setenv("DARKFAC_FLEET_GATE_REMOTE", "1")
    monkeypatch.setattr(
        run_ticket.gate_ram,
        "wait_for_gate_ram",
        lambda **_kw: pytest.fail("fleet remote PR gate must not block on local RAM"),
    )
    assert run_ticket._wait_gate_ram_if_local(as_json=True) is None
    cmd = run_ticket._gate_build_command(tmp_path)
    assert cmd[-3:] == ["--profile", "pr", "--remote-required"]

    monkeypatch.delenv("DARKFAC_FLEET_GATE_REMOTE", raising=False)
    cmd_local = run_ticket._gate_build_command(tmp_path)
    assert cmd_local[-3:] == ["--profile", "pr", "--local"]
