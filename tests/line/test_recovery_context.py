"""A rollback can read the run's planning inputs after the product merge."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from core.line import recovery_context, workspace
from core.projects.models import ProjectDescriptor
from tests.line.conftest import pin_context


def _git(args: list[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", check=True,
    )
    return result.stdout.strip()


def _project(tmp_path: Path) -> ProjectDescriptor:
    origin = tmp_path / "origin.git"
    _git(["init", "--bare", str(origin)], tmp_path)
    seed = tmp_path / "seed"
    _git(["clone", str(origin), str(seed)], tmp_path)
    _git(["checkout", "-B", "main"], seed)
    (seed / "README.md").write_text("product\n", encoding="utf-8")
    _git(["add", "."], seed)
    _git(["-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "seed"], seed)
    _git(["push", "origin", "main"], seed)
    return ProjectDescriptor(id="sample", name="Sample", repo_url=str(origin), default_branch="main")


def _planned_workspace(project: ProjectDescriptor, run_id: str) -> workspace.RunWorkspace:
    ws = workspace.checkout(project, run_id)
    workspace.write_context(ws, "SPEC.md", "# Original specification\n")
    workspace.write_context(ws, "tickets.json", json.dumps([{"id": "T1", "title": "Repair smoke"}]))
    workspace.write_context(ws, "progress.json", '{"failed_candidate": true}')
    workspace.commit(ws, "test: planning context", f"{run_id}:planning")
    workspace.push(ws)
    return ws


def test_context_ref_survives_branch_deletion_and_new_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    monkeypatch.setenv("DARKFAC_WORKSPACES", str(tmp_path / "worker-a"))
    ws = _planned_workspace(project, "run-134")
    pin_context(ws)
    _git(["push", "origin", "--delete", ws.branch], ws.path)

    # A new worker has only the remote default branch and the recovery ref.
    monkeypatch.setenv("DARKFAC_WORKSPACES", str(tmp_path / "worker-b"))
    resumed = workspace.checkout(project, "run-134")
    assert not workspace.context_dir(resumed).exists()
    assert recovery_context.restore_context(resumed)
    directory = workspace.context_dir(resumed)
    assert (directory / "SPEC.md").read_text(encoding="utf-8") == "# Original specification\n"
    assert json.loads((directory / "tickets.json").read_text(encoding="utf-8"))[0]["id"] == "T1"
    assert not (directory / "progress.json").exists()
    main_tree = _git(["ls-tree", "-r", "--name-only", "origin/main"], resumed.path)
    assert ".darkfac/runs/" not in main_tree
