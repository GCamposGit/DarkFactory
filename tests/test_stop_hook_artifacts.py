"""Stop hook de learning pack: ticket correto na branch e durante rebase (USR-593)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from core.ops.turn_guard import detect_ticket

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "stop_hook_artifacts.py"


def _git(cwd: Path, *args: str, check: bool = True) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True)


def _commit(repo: Path, content: str, message: str) -> None:
    (repo / "core").mkdir(exist_ok=True)
    (repo / "core" / "a.py").write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", message)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    """Branch ticket/usr-584 que conflita com um commit USR-582 da origin/main."""
    monkeypatch.delenv("DARKFAC_TICKET_ID", raising=False)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    _commit(tmp_path, "base\n", "base")
    _git(tmp_path, "checkout", "-qb", "ticket/usr-584")
    _commit(tmp_path, "branch\n", "feat: trabalho")
    _git(tmp_path, "checkout", "-q", "main")
    _commit(tmp_path, "main\n", "feat: outro [USR-582]")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(tmp_path, "checkout", "-q", "ticket/usr-584")
    return tmp_path


def _hook(cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps({"cwd": str(cwd)}),
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("backend", [None, "--merge", "--apply"])
def test_hook_uses_branch_ticket(repo: Path, backend: str | None):
    if backend:
        _git(repo, "rebase", backend, "origin/main", check=False)  # para no conflito

    assert detect_ticket(repo) == "USR-584"
    blocked = _hook(repo)
    assert blocked.returncode == 2, blocked.stderr
    assert "--head " + ("ticket/usr-584" if backend else "HEAD") + " --ticket USR-584" in blocked.stderr
    assert "USR-582" not in blocked.stderr

    packs = repo / ".factory" / "learning_packs"
    packs.mkdir(parents=True, exist_ok=True)
    (packs / "USR-584.md").write_text("pack", encoding="utf-8")
    assert _hook(repo).returncode == 0


def test_hook_fails_open_outside_a_repository(tmp_path: Path):
    result = _hook(tmp_path)
    assert result.returncode == 0 and "ignorado" in result.stderr
