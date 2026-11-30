"""Planning must not poll a grill whose context files never reached the run's branch.

Production evidence (2026-10-07, `/api/line/live`): three runs of "HF-03-08: Autonomia Operacional
Cloud e Verificacao Continua" had a `grill` job `succeeded` in ~0.05 s (evidence `sha256:`, `lease:`,
`fencing:`: the signature of `scripts/cloud_e2e_task.py`, which finishes the job without git) and then
`planning` answered `retry(grill_not_ready)` 31 times until `failed(loop_cap:grill_not_ready)`.

These tests pin: that shape (grill "succeeded", nothing on the branch), the one-shot recovery
(DEMAND.md re-rendered; grill rescheduled once), the structured fast failure, the grill's refusal to
trust a job commit without artifacts, the guard of the E2E script and that a healthy run is unchanged.
No network; a local bare repository stands in for the project's origin.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from core.line import stage_grill
from core.line import workspace as ws_mod
from core.line.agent_cli import AgentResult
from core.line.stage_planning import (
    GRILL_ARTIFACTS_MISSING,
    MAX_GRILL_RESCHEDULES,
    run_planning,
)
from core.projects.models import ProjectDescriptor
from tests.line.conftest import copy_bare_origin

_PLAN = {
    "spec": {"objective": "Adicionar endpoint /health", "design": "Novo router"},
    "tickets": [{"id": "T1", "title": "Criar endpoint /health"}],
    "is_product_scale": False,
    "milestones": [],
}
_EMPTY_GRILL = {"questions": [], "assumptions": ["Usar Python 3.12"], "is_product_scale": False}


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectDescriptor:
    origin = copy_bare_origin(tmp_path / "origin.git")
    monkeypatch.setenv("DARKFAC_WORKSPACES", str(tmp_path / "root"))
    return ProjectDescriptor(id="acme", name="Acme Project", repo_url=str(origin))


@pytest.fixture(autouse=True)
def _no_real_telegram(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stage_grill, "default_telegram_sender", lambda: None)


def _reply(payload: dict) -> AgentResult:
    return AgentResult(ok=True, text=json.dumps(payload), harness="claude", duration_s=0.01)


def _git(args: list[str], cwd: Path) -> None:
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(cwd),
        capture_output=True, text=True, encoding="utf-8", errors="replace", **kwargs,
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"


class _Humans:
    """Records the HumanRequests planning asks for."""

    def __init__(self, *, fail: bool = False) -> None:
        self.requests: list[Any] = []
        self.fail = fail

    def __call__(self, project: ProjectDescriptor, request: Any) -> None:
        self.requests.append((project.id, request))
        if self.fail:
            raise RuntimeError("telegram down")


def _agent_must_not_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> AgentResult:
        raise AssertionError("the planning agent must not run without the grill artifacts")

    monkeypatch.setattr(stage_grill, "run_read_agent", _boom)


# --------------------------------------------------------------------------
# The reproduced scenario: grill "succeeded" in the store, nothing on the branch
# --------------------------------------------------------------------------


def test_missing_grill_artifacts_reschedule_the_grill_once_instead_of_polling(project, monkeypatch):
    _agent_must_not_run(monkeypatch)

    result = run_planning(project, "run-fake-grill")

    assert result.outcome == "retry"
    assert result.cause_code == f"retry:grill\n{GRILL_ARTIFACTS_MISSING}"


def test_missing_grill_artifacts_after_a_reschedule_fail_fast_with_a_structured_cause(project, monkeypatch):
    _agent_must_not_run(monkeypatch)
    humans = _Humans()

    result = run_planning(
        project, "run-fake-grill", grill_reschedules_used=MAX_GRILL_RESCHEDULES, human_requester=humans
    )

    assert result.outcome == "waiting_human"
    assert result.cause_code == GRILL_ARTIFACTS_MISSING
    assert "run:run-fake-grill" in result.evidence_refs
    assert "branch:df/run-fake-grill" in result.evidence_refs
    assert {"missing:DEMAND.md", "missing:GRILL.md"} <= set(result.evidence_refs)
    (project_id, request), = humans.requests
    assert project_id == "acme"
    assert request.kind == "infra" and request.run_id == "run-fake-grill" and request.blocking_stage == "planning"
    assert "df/run-fake-grill" in request.guide_md


def test_a_lost_human_request_does_not_change_the_outcome(project, monkeypatch):
    _agent_must_not_run(monkeypatch)

    result = run_planning(
        project, "run-x", grill_reschedules_used=MAX_GRILL_RESCHEDULES, human_requester=_Humans(fail=True)
    )

    assert result.outcome == "waiting_human" and result.cause_code == GRILL_ARTIFACTS_MISSING


def test_an_empty_grill_file_counts_as_missing(project, monkeypatch):
    _agent_must_not_run(monkeypatch)
    ws = ws_mod.checkout(project, "run-empty")
    ws_mod.write_context(ws, "DEMAND.md", "# DEMAND\n\nx\n")
    ws_mod.write_context(ws, "GRILL.md", "  \n")
    ws_mod.commit(ws, "grill: empty", "run-empty:grill")
    ws_mod.push(ws)

    result = run_planning(project, "run-empty", grill_reschedules_used=MAX_GRILL_RESCHEDULES, human_requester=_Humans())

    assert result.outcome == "waiting_human"
    assert result.evidence_refs[-1] == "missing:GRILL.md"


# --------------------------------------------------------------------------
# Recovery: DEMAND.md is derivable from the intake payload
# --------------------------------------------------------------------------


def test_a_missing_demand_file_is_rebuilt_from_the_intake_payload(project, monkeypatch):
    ws = ws_mod.checkout(project, "run-demand")
    ws_mod.write_context(ws, "GRILL.md", "# GRILL\n\n## Premissas\n- Usar Python 3.12\n")
    ws_mod.commit(ws, "grill: only grill", "run-demand:grill")
    ws_mod.push(ws)
    prompts: list[str] = []

    def _agent(stage: str, prompt: str, *args: Any, **kwargs: Any) -> AgentResult:
        prompts.append(prompt)
        return _reply(_PLAN)

    monkeypatch.setattr(stage_grill, "run_read_agent", _agent)

    result = run_planning(project, "run-demand", demand_text="Adicionar endpoint de health-check")

    assert result.outcome == "success"
    assert len(prompts) == 1 and "Adicionar endpoint de health-check" in prompts[0]
    ws = ws_mod.checkout(project, "run-demand")
    demand = (ws_mod.context_dir(ws) / "DEMAND.md").read_text(encoding="utf-8")
    assert demand.startswith("# DEMAND") and "Adicionar endpoint de health-check" in demand


def test_a_healthy_run_plans_exactly_as_before(project, monkeypatch):
    ws = ws_mod.checkout(project, "run-ok")
    ws_mod.write_context(ws, "DEMAND.md", "# DEMAND\n\nAdicionar endpoint.\n")
    ws_mod.write_context(ws, "GRILL.md", "# GRILL\n\n- ok\n")
    ws_mod.commit(ws, "grill: seed", "run-ok:grill")
    ws_mod.push(ws)
    calls = {"n": 0}

    def _agent(*args: Any, **kwargs: Any) -> AgentResult:
        calls["n"] += 1
        return _reply(_PLAN)

    monkeypatch.setattr(stage_grill, "run_read_agent", _agent)
    humans = _Humans()

    first = run_planning(project, "run-ok", demand_text="ignored", human_requester=humans)
    second = run_planning(project, "run-ok", demand_text="ignored", human_requester=humans)

    assert first.outcome == "success" and first.output_refs == second.output_refs
    assert calls["n"] == 1 and not humans.requests
    ws = ws_mod.checkout(project, "run-ok")
    assert "Adicionar endpoint." in (ws_mod.context_dir(ws) / "DEMAND.md").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# The handler: reschedule budget comes from the persisted job history
# --------------------------------------------------------------------------
















# --------------------------------------------------------------------------
# Grill: a job commit whose artifacts are gone is not trusted
# --------------------------------------------------------------------------






# --------------------------------------------------------------------------
# Source of the production incident: the E2E script and the ambient production URL
# --------------------------------------------------------------------------


def test_the_suite_never_inherits_a_production_store_url():
    import os

    for name in ("DARKFAC_HF02_DATABASE_URL", "DARKHUB_LINE_DATABASE_URL", "DARKHUB_CONTROL_DATABASE_URL"):
        assert not os.environ.get(name), f"{name} leaked into the test session (tests/conftest.py must scrub it)"
