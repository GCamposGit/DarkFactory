"""Tests for run_ticket.py (Skill 19-run-ticket)."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import run_ticket
from run_ticket import check_explicit_override, format_quota_report, inspect_quotas, main


def test_explicit_override_detection() -> None:
    """Explicit override must only be granted when force flag is set or prompt contains authorized keywords."""
    # Negative cases (no override)
    assert not check_explicit_override(None, force_flag=False)
    assert not check_explicit_override("", force_flag=False)
    assert not check_explicit_override("Implementar a feature USR-59 com testes", force_flag=False)
    assert not check_explicit_override("Por favor desenvolva este ticket", force_flag=False)

    # Positive cases via flag
    assert check_explicit_override(None, force_flag=True)
    assert check_explicit_override("qualquer prompt", force_flag=True)

    # Positive cases via prompt keywords
    assert check_explicit_override("por favor forçar execucao local", force_flag=False)
    assert check_explicit_override("forcar o desenvolvimento no codex", force_flag=False)
    assert check_explicit_override("force execution on current harness", force_flag=False)
    assert check_explicit_override("pode ignorar cota e implementar", force_flag=False)
    assert check_explicit_override("ignorar limite de tokens", force_flag=False)
    assert check_explicit_override("prossiga mesmo com cota critica", force_flag=False)
    assert check_explicit_override("allow-critical-quota", force_flag=False)


def test_format_quota_report() -> None:
    """Format quota report generates a human-readable table."""
    fake_quotas = {
        "antigravity": {"provider": "google", "headroom": 55.0, "is_critical": False, "status": "SAUDÁVEL"},
        "codex": {"provider": "openai", "headroom": 2.0, "is_critical": True, "status": "CRÍTICO (<= 15%)"},
        "claude": {"provider": "anthropic", "headroom": 3.0, "is_critical": True, "status": "CRÍTICO (<= 15%)"},
        "grok": {"provider": "xai", "headroom": 2.8, "is_critical": True, "status": "CRÍTICO (<= 15%)"},
    }
    report = format_quota_report(fake_quotas)
    assert "Telemetria de Cotas em Tempo Real" in report
    assert "antigravity" in report
    assert "SAUDÁVEL" in report
    assert "CRÍTICO" in report


def test_run_ticket_no_args_displays_quotas(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    """Calling run_ticket with no arguments prints the quota summary and exits cleanly (0)."""
    monkeypatch.setattr(run_ticket, "inspect_quotas", lambda: {})
    exit_code = main([])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Telemetria de Cotas em Tempo Real" in captured.out
    assert "Nenhum ticket especificado" in captured.out


def test_run_ticket_dry_run_auto_picks_a_write_capable_route(capsys: pytest.CaptureFixture[str]) -> None:
    """Dry-run reports the healthy write-capable route selected by the quota router (Antigravity cannot write)."""
    fake_quotas = {
        "claude": {"provider": "anthropic", "headroom": 50.0, "is_critical": False, "status": "SAUDÁVEL"},
    }
    with patch("run_ticket.inspect_quotas", return_value=fake_quotas), \
         patch("run_ticket.pick", return_value=("claude", "sonnet")) as picked:
        exit_code = main(["USR-01", "--dry-run"])
    assert exit_code == 0
    assert picked.call_args.kwargs["mode"] == "write"
    captured = capsys.readouterr()
    assert "claude" in captured.out.lower()
    assert "[DRY RUN]" in captured.out


def test_run_ticket_blocks_critical_harness_without_override(capsys: pytest.CaptureFixture[str]) -> None:
    """Explicitly requesting a critical harness without override must fail closed with exit code 2."""
    fake_quotas = {
        "codex": {"provider": "openai", "headroom": 2.0, "is_critical": True, "status": "CRÍTICO (<= 15%)"},
        "antigravity": {"provider": "google", "headroom": 50.0, "is_critical": False, "status": "SAUDÁVEL"},
    }
    with patch("run_ticket.inspect_quotas", return_value=fake_quotas), \
         patch("run_ticket.pick", return_value=("antigravity", None)):
        exit_code = main(["USR-01", "--harness", "codex", "--dry-run"])
        assert exit_code == 75
        captured = capsys.readouterr()
        assert "BLOQUEIO DE SEGURANÇA - FAIL-CLOSED" in captured.err
        assert "codex" in captured.err
        assert "Recomendação do Roteador" in captured.err


def test_run_ticket_allows_critical_harness_with_explicit_prompt_override(capsys: pytest.CaptureFixture[str]) -> None:
    """Requesting a critical harness WITH explicit prompt override must proceed and print a warning."""
    fake_quotas = {
        "codex": {"provider": "openai", "headroom": 2.0, "is_critical": True, "status": "CRÍTICO (<= 15%)"},
        "antigravity": {"provider": "google", "headroom": 50.0, "is_critical": False, "status": "SAUDÁVEL"},
    }
    with patch("run_ticket.inspect_quotas", return_value=fake_quotas):
        exit_code = main(["USR-01", "--harness", "codex", "--prompt", "por favor forçar execução mesmo sem cota", "--dry-run"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "Override explícito do usuário ativo" in captured.out
        assert "codex" in captured.out


def test_skills_synchronization_has_19_run_ticket() -> None:
    """Skill 19-run-ticket must be present in both .agents/skills and .claude/skills."""
    agent_skill = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "19-run-ticket" / "SKILL.md"
    claude_skill = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "19-run-ticket" / "SKILL.md"

    assert agent_skill.is_file(), f"Missing agent skill at {agent_skill}"
    assert claude_skill.is_file(), f"Missing claude skill at {claude_skill}"
    assert "19 - Run Ticket" in agent_skill.read_text(encoding="utf-8")
    assert agent_skill.read_text(encoding="utf-8") == claude_skill.read_text(encoding="utf-8")


def test_queue_only_registers_ticket_without_running_agent(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--create --queue-only files the ticket in the queue and never invokes an agent."""
    queued = run_ticket.UserTicket(id="USR-99", project_id="darkfac", title="Defeito X", problem_statement="p")
    with patch("run_ticket._queue_ticket_isolated", return_value=queued) as queue,          patch("run_ticket.run_agent") as agent,          patch("run_ticket.inspect_quotas", side_effect=AssertionError("queue-only nao sonda cota")):
        exit_code = main(["--create", "--queue-only", "--title", "Defeito X", "--problem", "p"])
    assert exit_code == 0
    queue.assert_called_once()
    agent.assert_not_called()
    assert "USR-99" in capsys.readouterr().out

    # USR-343: the real registration lands in the control store; no worktree/PR path is touched.
    from core.demands import queue_store

    monkeypatch.setenv("DARKFAC_STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("DARKFAC_HF02_DATABASE_URL", raising=False)
    queue_store._store.cache_clear()
    args = run_ticket.build_parser().parse_args(["--create", "--queue-only", "--title", "Defeito Y", "--project", "produto", "--priority", "8"])
    # USR-560: projeto fora do registro e recusado (exit 2) sem registrar nada.
    with patch("run_ticket.inspect_quotas", side_effect=AssertionError("sem sonda")):
        assert main(["--create", "--queue-only", "--title", "Z", "--project", "produto"]) == 2
    assert "produto" in capsys.readouterr().err and queue_store.list_queue_tickets() == []
    registry = MagicMock()
    registry.get_project.return_value = object()
    with patch("core.projects.registry.get_project_registry", return_value=registry), patch.object(run_ticket.DemandsStore, "next_ticket_id", return_value="USR-998"),             patch("core.git.ticket_workspace.create_workspace") as workspace:
        ticket = run_ticket._queue_ticket_isolated(args)
    workspace.assert_not_called()
    assert ticket is not None and ticket.id == "USR-998"
    assert ticket.project_id == "produto" and ticket.priority == 8
    queued_rows = queue_store.list_queue_tickets()
    assert [t.id for t in queued_rows] == ["USR-998"]
    assert queued_rows[0].project_id == "produto" and queued_rows[0].priority == 8
    queue_store._store.cache_clear()


def test_queue_only_fails_when_control_store_is_unavailable(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("run_ticket._queue_ticket_isolated", return_value=None):
        exit_code = main(["--create", "--queue-only", "--title", "Defeito X"])
    assert exit_code == 1
    assert "fila" in capsys.readouterr().err


def test_build_ticket_uses_next_sequential_id(tmp_path: Path) -> None:
    from core.demands.store import DemandsStore

    store = DemandsStore(tmp_path / "demands.json")
    store.save_ticket(run_ticket.UserTicket(id="USR-07", project_id="darkfac", title="alpha ticket", problem_statement="problema suficientemente longo"))
    args = run_ticket.build_parser().parse_args(["--create", "--title", "beta ticket", "--problem", "problema suficientemente longo", "--criteria", "c1"])
    ticket = run_ticket._build_ticket(args, store)
    assert ticket.id == "USR-08"
    assert ticket.acceptance_criteria == ["c1"]
    assert not [x for x in ticket.tags if x.startswith("channel:")]  # no channel is ever inferred
    hub = run_ticket.build_parser().parse_args(["--create", "--queue-only", "--channel", "hub", "--title", "pedido do hub"])
    assert "channel:hub" in run_ticket._build_ticket(hub, store).tags

@pytest.mark.parametrize(("cause", "stage", "expected"), [
    ("route_wait", "preflight", 75), ("context", "plan", 75),
    ("agent_timeout", "agent", 1), ("gate_timeout", "gate", 75),
    ("gate_remote_unavailable", "gate", 75), ("gate_dirty_worktree", "gate", 75),
    ("gate_infra_no_tests", "gate", 75), ("base_red_suspected", "gate", 75),
    ("gate_insufficient_ram", "gate", 75), ("network", "merge", 75),
    ("gate_failed", "gate", 1), ("review_changes_required", "review", 1),
    ("ci_red", "ci", 1), ("agent_no_changes", "agent", 1),
])
def test_all_launcher_stage_failures_write_outcome_and_charge_once(tmp_path, monkeypatch, cause, stage, expected):
    import run_ticket
    from core.line import run_outcome
    from core.line.admission_store import AdmissionStore
    from core.line.local_progress import ProgressPublisher
    from core.paths import state_root

    def failed(_argv, box):
        progress = ProgressPublisher(ticket_id="USR-99", project_id="darkfac", title="Failure", sink=None)
        box.append(progress)
        run_outcome.bind_attempt("USR-99", progress=progress)
        progress.phase(stage, "failed", "AssertionError: actual diagnostic", cause=cause)
        print("Quota summary: headroom 80%")
        return 1

    monkeypatch.setattr(run_ticket, "_main", failed)
    assert run_ticket.main(["USR-99"]) == expected
    path = run_outcome.outcome_path("USR-99")
    outcome = run_outcome.RunOutcome.model_validate_json(path.read_text(encoding="utf-8"))
    assert outcome.cause == cause and outcome.stage == stage
    assert outcome.detail == "AssertionError: actual diagnostic"
    assert outcome.exit_code == expected
    store = AdmissionStore(state_root() / "admission.sqlite3")
    store.record_attempt("darkfac", "USR-99", cause, run_id=outcome.run_id)
    budget = store.budget("darkfac", "USR-99")
    assert budget["candidate_failures"] == int(expected != 75)


def test_early_host_permission_error_has_outcome_and_infra_exit(tmp_path, monkeypatch):
    import run_ticket
    from core.line import run_outcome

    def denied(_argv, _box):
        run_outcome.bind_attempt("USR-99")
        raise PermissionError("host ACL denied")

    monkeypatch.setattr(run_ticket, "_main", denied)
    assert run_ticket.main(["USR-99"]) == 75
    outcome = run_outcome.RunOutcome.model_validate_json(run_outcome.outcome_path("USR-99").read_text(encoding="utf-8"))
    assert outcome.cause == "host_permission"
    assert outcome.detail == "host ACL denied"


def test_ci_exhaustion_in_two_runs_survives_context_deletion_and_counts_twice(tmp_path, monkeypatch):
    import run_ticket
    from core.line import run_outcome
    from core.line.admission_store import AdmissionStore
    from core.paths import state_root
    from types import SimpleNamespace

    ticket = SimpleNamespace(id="USR-99", project_id="darkfac")
    fixes = []
    monkeypatch.setattr(run_ticket, "_invoke_fix_agent", lambda *args: fixes.append(args))
    monkeypatch.setattr(run_ticket, "_commit_fix_agent_changes_safely", lambda *args: (True, None))
    progress = SimpleNamespace(phase=lambda *args: None)
    report = SimpleNamespace(delivery=SimpleNamespace(message="FAILED tests/test_real.py::test_behavior"))
    _, first = run_ticket._retry_red_ci(None, ticket, tmp_path, report, False, progress)
    assert first == "ci_fix_requires_revalidation"
    context = tmp_path / "context"
    context.mkdir()
    (context / "ci_recovery.json").write_text("{}", encoding="utf-8")
    (context / "ci_recovery.json").unlink()
    context.rmdir()

    class Store:
        def __init__(self, *args):
            self.status = None
        def requeue_ticket(self, *args, **kwargs):
            self.status = "planned"
        def get_ticket(self, *args):
            return SimpleNamespace(status=self.status)
    monkeypatch.setattr(run_ticket, "DemandsStore", Store)

    @run_outcome.tracked
    def exhausted_run():
        run_outcome.bind_attempt(ticket.id, ticket.project_id)
        _, reason = run_ticket._retry_red_ci(None, ticket, tmp_path, report, False, progress)
        assert reason.startswith("ci_recovery_budget_exhausted")
        assert run_ticket._reopen_after_ci_budget(ticket, tmp_path, reason)
        return {"exit_code": 1, "cause": "ci_red", "error": reason}

    for index in range(2):
        assert exhausted_run()["exit_code"] == 1
        assert AdmissionStore(state_root() / "admission.sqlite3").budget("darkfac", ticket.id)["candidate_failures"] == index + 1
    assert len(fixes) == 1


def test_ci_fix_without_changes_counts_candidate_instead_of_waiting_for_owner(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from core.line import run_outcome
    from core.line.admission_store import AdmissionStore
    from core.paths import state_root

    ticket = SimpleNamespace(id="USR-99", project_id="darkfac")
    requeues = []
    class Store:
        def __init__(self, *args):
            self.status = "planned"
        def requeue_ticket(self, *args, **kwargs):
            requeues.append(args)
        def get_ticket(self, *args):
            return SimpleNamespace(status=self.status)
    monkeypatch.setattr(run_ticket, "DemandsStore", Store)
    monkeypatch.setattr(run_ticket, "_park_waiting_human", lambda *args: pytest.fail("owner before third candidate failure"))
    progress = SimpleNamespace(phase=lambda *args, **kwargs: None, set_outcome=lambda *args: None)
    @run_outcome.tracked
    def failed_ci():
        run_outcome.bind_attempt(ticket.id)
        return run_ticket._ci_red_twice_result(ticket, "ci_fix_no_changes: FAILED behavior", tmp_path,
                                              "branch", "resume", progress, False, True)
    assert failed_ci()["exit_code"] == 1
    assert requeues == [("USR-99",)]
    assert AdmissionStore(state_root() / "admission.sqlite3").budget("darkfac", ticket.id)["candidate_failures"] == 1


def test_external_delivery_records_pack_in_darkfac_state_and_honest_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from core.learning_pack.delivery import LearningPackArtifact
    from core.line import ticket_engine, ticket_extras, v0_proof, workspace

    monkeypatch.setenv("DARKFAC_STATE_ROOT", str(tmp_path / "state"))
    product_repo = tmp_path / "product"
    product_repo.mkdir()
    ticket = run_ticket.UserTicket(id="EXT-01", project_id="produto", title="entrega externa", problem_statement="problema suficientemente longo")
    rws = ticket_engine.run_workspace(ticket)
    art = LearningPackArtifact(ticket="EXT-01", base_ref="origin/main", head_ref="HEAD", layman="Troca simples.", dev="Mudou a.py.")
    assert ticket_extras.publish_learning(rws, art, tmp_path / "state" / "learning_packs")
    assert v0_proof._has_learning_pack("EXT-01", tmp_path / "state" / "learning_packs")
    assert list(product_repo.iterdir()) == []  # never committed into the product repo

    def report(project: object, smoke_ran: bool) -> dict:
        run_ticket._stage_deploy_smoke(rws, ticket, project, "a" * 40, True, MagicMock(), smoke_ran)
        return json.loads((workspace.context_dir(rws) / ticket_engine.DEPLOY_REPORT_FILE).read_text(encoding="utf-8"))

    from core.line.stages import Stage, StageArtifactMissing, require_artifact

    none_ran = report(SimpleNamespace(deploy=object(), smoke=[]), False)  # deploy 'none' without smoke: nothing ran
    assert none_ran["smoke_ok"] is None and none_ran["smoke_applicable"] is False
    assert not ticket_engine.DeployReport(**none_ran).pending  # final: no merged_awaiting_deploy, no redeploy
    assert require_artifact(Stage.DEPLOY_SMOKE, rws).smoke_applicable is False
    ticket_engine.write_deploy(rws, "a" * 40, False, False, "smoke failed", smoke_applicable=False)
    with pytest.raises(StageArtifactMissing):
        require_artifact(Stage.DEPLOY_SMOKE, rws)
    assert report(SimpleNamespace(deploy=None, smoke=[object()]), True)["smoke_ok"] is True
    assert require_artifact(Stage.DEPLOY_SMOKE, rws).smoke_ok is True


def test_merged_external_delivery_closes_the_ticket_unless_it_awaits_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fleet re-dispatched PH-01 three times: the external merge never marked it completed."""
    from types import SimpleNamespace

    from core.demands import queue_store
    from core.git import autonomy

    ticket = run_ticket.UserTicket(id="PH-01", project_id="pilot-hello", title="entrega externa", problem_statement="problema suficientemente longo")
    saved: list = []
    monkeypatch.setattr(queue_store, "get_ticket", lambda _tid: ticket)
    monkeypatch.setattr(queue_store, "register_ticket", lambda t: saved.append(t) or t)
    monkeypatch.setattr(autonomy, "_run_git", lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=""))
    delivery = SimpleNamespace(ok=True, action="merged", merge_sha="c" * 40, pr_url="https://github.com/o/p/pull/1")
    git_mgr = SimpleNamespace(is_dirty=lambda **_kw: False, deliver_branch=lambda *_a, **_kw: delivery)

    smoked: list[str] = []
    smoke_result: list = [None]
    monkeypatch.setattr(run_ticket, "_smoke_merged_external", lambda _p, sha: smoked.append(sha) or smoke_result[0])

    def deliver(acceptance: bool) -> tuple:
        project = SimpleNamespace(id="pilot-hello", default_branch="main", requires_commercial_acceptance=acceptance,
                                  deploy=None, smoke=[], path=str(tmp_path), commands=SimpleNamespace(smoke=["python s.py"]))
        delivery.ok = True
        return run_ticket._deliver_external_project(git_mgr, ticket, tmp_path, False, MagicMock(), project)

    deliver(acceptance=True)
    assert saved == []
    # deploy null + local smoke: the smoke runs on the merge sha and counts as a real smoke.
    assert deliver(acceptance=False)[1] is True and smoked[-1] == "c" * 40
    assert [t.status.value for t in saved] == ["completed"]
    assert saved[0].delivery_evidence == f"{'c' * 40}:merged (https://github.com/o/p/pull/1)"
    # A red post-merge smoke fails the delivery and does not close the ticket.
    smoke_result[0] = "smoke falhou"
    report, ran = deliver(acceptance=False)
    assert report.ok is False and ran is False and len(saved) == 1

    # main moved during CI and the merge-time re-sync conflicted: resolve and deliver once more.
    smoke_result[0] = None
    conflict = SimpleNamespace(ok=False, action="conflict", conflict_files=["README.md"], merge_sha=None)
    replies = [conflict, delivery]
    git_mgr.deliver_branch = lambda *_a, **_kw: replies.pop(0)
    monkeypatch.setattr(run_ticket, "rebase_on_project_base", lambda *_a, **_kw: (False, ["README.md"], "conflict"))
    resolved: list = []
    monkeypatch.setattr(run_ticket, "resolve_rebase_conflict", lambda t, _wt, files, _m: resolved.append(files) or (True, [], "ok"))
    report, _ran = deliver(acceptance=False)
    assert report is delivery and resolved == [["README.md"]] and replies == []
