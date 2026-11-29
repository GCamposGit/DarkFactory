"""Tests for per-ticket worktrees and reliable cleanup (USR-69).

Root cause: ``run_ticket`` ran the agent in the SHARED checkout and ``commit_ticket`` did
``git add -A`` there, so two simultaneous sessions swept each other's files into one commit
(USR-60/USR-64); on Windows ``git worktree remove`` also left dead directories behind.

Every repository here is a temporary one under ``tmp_path``: nothing touches the checkout that runs
the suite, and nothing here ever sweeps the real ``.worktrees`` directories.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence

import pytest

import run_ticket
from core.demands.models import UserTicket
from core.demands.store import DemandsStore
from core.git import autonomy, ticket_workspace
from core.git.autonomy import GitAutonomyManager
from core.git.ticket_workspace import (
    TicketWorkspace,
    WorkspaceError,
    cleanup,
    create_workspace,
    ensure_local_excludes,
    ensure_pr_delivery_workspace,
    find_orphan_dirs,
    purge_trash,
    shared_checkout_dirty_paths,
)
from tests.test_git_delivery import FakeGh

NOW = datetime(2026, 9, 30, 12, 0, 0, tzinfo=timezone.utc)
STAMP = "20260930T120000Z"


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace", check=True
    )
    return res.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> SimpleNamespace:
    """A bare origin plus a clone on main (no .gitignore: the workspace must protect itself)."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "--quiet", "-b", "main")
    local = tmp_path / "local"
    local.mkdir()
    _git(local, "init", "--quiet", "-b", "main")
    _git(local, "config", "user.name", "DarkFac Test")
    _git(local, "config", "user.email", "test@darkfac.internal")
    _git(local, "config", "commit.gpgsign", "false")
    (local / "README.md").write_text("base\n", encoding="utf-8")
    _git(local, "add", "README.md")
    _git(local, "commit", "--quiet", "-m", "chore: initial")
    _git(local, "remote", "add", "origin", str(bare))
    _git(local, "push", "--quiet", "-u", "origin", "main")
    return SimpleNamespace(local=local, bare=bare, tmp=tmp_path)


def _registered(local: Path) -> list[str]:
    return [
        os.path.normcase(os.path.realpath(entry["worktree"]))
        for entry in ticket_workspace.list_worktrees(local)
    ]


def _locked_rmtree(_path: Path) -> None:
    raise PermissionError("[WinError 32] the process cannot access the file because it is in use")


class FlakyGit:
    """`git` runner whose ``worktree remove`` fails (a locked file) before delegating to real git."""

    def __init__(self, fail_first: int = 0, always: bool = False) -> None:
        self.fail_first = fail_first
        self.always = always
        self.remove_calls = 0
        self.commands: list[list[str]] = []

    def __call__(self, args: Sequence[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
        self.commands.append(list(args))
        if list(args[:2]) == ["worktree", "remove"]:
            self.remove_calls += 1
            if self.always or self.remove_calls <= self.fail_first:
                return subprocess.CompletedProcess(
                    ["git", *args], 1, "", "error: failed to delete: Permission denied (file in use)"
                )
        return ticket_workspace._git(args, cwd)


# ---------------------------------------------------------------------------
# Creation and isolation
# ---------------------------------------------------------------------------


def test_two_simultaneous_tickets_get_isolated_worktrees_and_commits(repo: SimpleNamespace) -> None:
    local = repo.local
    ws_a = create_workspace("USR-201", cwd=local, now_fn=lambda: NOW)
    ws_b = create_workspace("USR-202", cwd=local, now_fn=lambda: NOW)

    assert ws_a.path != ws_b.path
    assert ws_a.path.parent == ws_b.path.parent == (local / ".worktrees")
    assert ws_a.path.name == f"usr-201-{STAMP}" and ws_b.path.name == f"usr-202-{STAMP}"
    assert (ws_a.branch, ws_b.branch) == ("ticket/usr-201", "ticket/usr-202")
    assert ws_a.base_ref == "origin/main" and ws_a.base_sha == _git(local, "rev-parse", "origin/main")

    # Three sessions edit at the same time: A, B and somebody in the shared checkout
    (ws_a.path / "a.txt").write_text("a\n", encoding="utf-8")
    (ws_b.path / "b.txt").write_text("b\n", encoding="utf-8")
    (local / "shared.txt").write_text("someone else's work\n", encoding="utf-8")

    mgr = GitAutonomyManager(local)
    mgr.commit_ticket("USR-201", "Feature A", cwd=ws_a.path)
    mgr.commit_ticket("USR-202", "Feature B", cwd=ws_b.path)

    assert _git(ws_a.path, "show", "--name-only", "--format=", "HEAD").splitlines() == ["a.txt"]
    assert _git(ws_b.path, "show", "--name-only", "--format=", "HEAD").splitlines() == ["b.txt"]
    assert _git(ws_a.path, "log", "-1", "--format=%s") == "feat(core): Feature A [USR-201]"
    # The shared checkout was never swept into either commit and still holds its own file
    assert _git(local, "status", "--porcelain") == "?? shared.txt"
    assert not (ws_a.path / "shared.txt").exists() and not (ws_b.path / "shared.txt").exists()
    assert not (ws_a.path / "b.txt").exists() and not (ws_b.path / "a.txt").exists()


def test_a_worktree_name_is_never_reused_and_the_branch_stays_unique(repo: SimpleNamespace) -> None:
    first = create_workspace("USR-203", cwd=repo.local, now_fn=lambda: NOW)
    second = create_workspace("USR-203", cwd=repo.local, now_fn=lambda: NOW)  # same ticket, same second
    assert second.path != first.path and second.path.name == f"usr-203-{STAMP}-2"
    assert first.branch == "ticket/usr-203"
    assert second.branch != first.branch and second.branch.startswith("ticket/usr-203-")
    assert first.path.exists() and second.path.exists()


def test_queue_labels_get_a_timestamped_branch(repo: SimpleNamespace) -> None:
    ws = create_workspace("queue", cwd=repo.local, unique_branch=True, now_fn=lambda: NOW)
    assert ws.branch == f"ticket/queue-{STAMP}"


def _push_pr_branch(repo: SimpleNamespace, branch: str, filename: str = "pr.txt") -> str:
    """Publish ``branch`` (one commit ahead of main) on origin and leave no local branch behind."""
    local = repo.local
    _git(local, "switch", "--quiet", "-c", branch)
    (local / filename).write_text("pr\n", encoding="utf-8")
    _git(local, "add", filename)
    _git(local, "commit", "--quiet", "-m", "feat: pr work")
    _git(local, "push", "--quiet", "origin", branch)
    sha = _git(local, "rev-parse", "HEAD")
    _git(local, "switch", "--quiet", "main")
    _git(local, "branch", "--quiet", "-D", branch)
    return sha


def _attach_pr_worktree(repo: SimpleNamespace, branch: str) -> TicketWorkspace:
    """Worktree registered on a local copy of the PR branch, at the remote head."""
    _git(repo.local, "fetch", "--quiet", "origin", f"{branch}:{branch}")
    path = repo.local / ".worktrees" / f"usr-545-{STAMP}"
    _git(repo.local, "worktree", "add", "--quiet", str(path), branch)
    return TicketWorkspace(
        ticket_id="USR-545", path=path, branch=branch, main_root=repo.local, base_ref="origin/main", base_sha=""
    )


def test_pr_delivery_workspace_is_cut_from_the_remote_head_and_then_reused(repo: SimpleNamespace) -> None:
    head = _push_pr_branch(repo, "ticket/usr-545")
    ws = ensure_pr_delivery_workspace("USR-545", "ticket/usr-545", cwd=repo.local, now_fn=lambda: NOW)

    assert ws is not None
    assert ws.path == repo.local / ".worktrees" / f"usr-545-{STAMP}" and ws.branch == "ticket/usr-545"
    assert _git(ws.path, "rev-parse", "HEAD") == head and _git(ws.path, "status", "--porcelain") == ""
    assert ws.base_ref == "origin/main" and ws.base_sha == _git(repo.local, "rev-parse", "origin/main")

    again = ensure_pr_delivery_workspace("USR-545", "ticket/usr-545", cwd=repo.local, now_fn=lambda: NOW)
    assert again is not None and again.path == ws.path
    assert sorted(p.name for p in (repo.local / ".worktrees").iterdir()) == [f"usr-545-{STAMP}"]


def test_pr_delivery_workspace_reuses_a_worktree_registered_for_the_branch(repo: SimpleNamespace) -> None:
    _push_pr_branch(repo, "ticket/usr-545")
    existing = _attach_pr_worktree(repo, "ticket/usr-545")

    ws = ensure_pr_delivery_workspace("USR-545", "ticket/usr-545", cwd=repo.local, now_fn=lambda: NOW)
    assert ws is not None and ws.path == existing.path
    assert sorted(p.name for p in (repo.local / ".worktrees").iterdir()) == [existing.path.name]


def test_pr_delivery_workspace_refuses_dirty_or_divergent_trees_and_keeps_local_work(repo: SimpleNamespace) -> None:
    _push_pr_branch(repo, "ticket/usr-545")
    existing = _attach_pr_worktree(repo, "ticket/usr-545")

    (existing.path / "wip.txt").write_text("local work\n", encoding="utf-8")  # dirty
    assert ensure_pr_delivery_workspace("USR-545", "ticket/usr-545", cwd=repo.local, now_fn=lambda: NOW) is None
    (existing.path / "wip.txt").unlink()

    (existing.path / "extra.txt").write_text("unpushed\n", encoding="utf-8")  # diverges from the PR head
    _git(existing.path, "add", "extra.txt")
    _git(existing.path, "commit", "--quiet", "-m", "wip: unpushed")
    local_head = _git(existing.path, "rev-parse", "HEAD")
    assert ensure_pr_delivery_workspace("USR-545", "ticket/usr-545", cwd=repo.local, now_fn=lambda: NOW) is None

    assert _git(existing.path, "rev-parse", "HEAD") == local_head and (existing.path / "extra.txt").exists()
    assert sorted(p.name for p in (repo.local / ".worktrees").iterdir()) == [existing.path.name]


def test_pr_delivery_workspace_refuses_a_divergent_unattached_local_branch(repo: SimpleNamespace) -> None:
    _push_pr_branch(repo, "ticket/usr-545")
    _git(repo.local, "branch", "ticket/usr-545", "main")  # same name, different commit, no worktree
    assert ensure_pr_delivery_workspace("USR-545", "ticket/usr-545", cwd=repo.local, now_fn=lambda: NOW) is None
    assert _git(repo.local, "rev-parse", "ticket/usr-545") == _git(repo.local, "rev-parse", "main")
    assert not (repo.local / ".worktrees" / f"usr-545-{STAMP}").exists()


@pytest.mark.parametrize(
    ("head_ref", "kwargs"),
    [
        ("ticket/usr-545", {"cross_repository": True}),  # fork head
        ("ticket/usr-5450", {}),  # another ticket's branch
        ("feature/other", {}),
        ("ticket/usr-545-missing", {}),  # fetch fails: not on origin
    ],
)
def test_pr_delivery_workspace_returns_none_without_creating_anything(
    repo: SimpleNamespace, head_ref: str, kwargs: dict[str, bool]
) -> None:
    _push_pr_branch(repo, "ticket/usr-545")
    _push_pr_branch(repo, "ticket/usr-5450", "other.txt")
    _push_pr_branch(repo, "feature/other", "feature.txt")
    assert ensure_pr_delivery_workspace("USR-545", head_ref, cwd=repo.local, now_fn=lambda: NOW, **kwargs) is None
    assert not (repo.local / ".worktrees").exists() or not list((repo.local / ".worktrees").iterdir())


def test_creation_keeps_worktrees_out_of_git_even_without_a_gitignore(repo: SimpleNamespace) -> None:
    create_workspace("USR-204", cwd=repo.local)
    scratch = repo.local / ".tmp" / "harness-state-usr-423"
    scratch.mkdir(parents=True)
    timings = scratch / "run_timings.jsonl"
    lock = scratch / "suite-0.lock"
    timings.write_text('{"run":1}\n', encoding="utf-8")
    lock.write_bytes(b"")
    before = (timings.read_bytes(), lock.read_bytes())
    # The fixture has no .gitignore: info/exclude alone must hide harness scratch.
    assert _git(repo.local, "status", "--porcelain") == ""
    _git(repo.local, "add", "-A")
    assert _git(repo.local, "diff", "--cached", "--name-only") == ""
    assert (timings.read_bytes(), lock.read_bytes()) == before
    ignored = _git(
        repo.local,
        "check-ignore",
        "--no-index",
        "--",
        ".tmp/harness-state-usr-423/run_timings.jsonl",
        ".tmp/harness-state-usr-423/suite-0.lock",
    )
    assert ignored.splitlines() == [
        ".tmp/harness-state-usr-423/run_timings.jsonl",
        ".tmp/harness-state-usr-423/suite-0.lock",
    ]
    nested = repo.local / "src" / ".tmp" / "keep.txt"
    nested.parent.mkdir(parents=True)
    nested.write_text("keep\n", encoding="utf-8")
    nested_before = nested.read_bytes()
    visible = subprocess.run(
        ["git", "check-ignore", "--no-index", "--", "src/.tmp/keep.txt"],
        cwd=repo.local,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert visible.returncode == 1, visible.stdout
    _git(repo.local, "add", "-A")
    assert _git(repo.local, "diff", "--cached", "--name-only") == "src/.tmp/keep.txt"
    assert (timings.read_bytes(), lock.read_bytes()) == before
    assert nested.read_bytes() == nested_before
    ensure_local_excludes(repo.local)  # idempotent
    exclude = (repo.local / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert exclude.count("/.worktrees/") == 1
    assert exclude.count("/.factory/backups/") == 1
    assert exclude.count("/.tmp/") == 1


def test_creation_works_from_inside_another_worktree(repo: SimpleNamespace) -> None:
    ws_a = create_workspace("USR-205", cwd=repo.local)
    ws_b = create_workspace("USR-206", cwd=ws_a.path)
    assert ws_b.main_root == ws_a.main_root
    assert ws_b.path.parent == (repo.local / ".worktrees")  # always under the MAIN checkout


def test_creation_fails_clearly_without_a_remote(tmp_path: Path) -> None:
    lone = tmp_path / "lone"
    lone.mkdir()
    _git(lone, "init", "--quiet", "-b", "main")
    with pytest.raises(WorkspaceError, match="fetch origin main failed"):
        create_workspace("USR-207", cwd=lone)


def test_commit_in_a_worktree_stages_explicit_paths_never_add_all(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = create_workspace("USR-208", cwd=repo.local)
    (ws.path / "one.txt").write_text("1\n", encoding="utf-8")
    (ws.path / "dir").mkdir()
    (ws.path / "dir" / "two[1].txt").write_text("2\n", encoding="utf-8")  # glob characters stay literal
    (ws.path / "README.md").unlink()  # deletions are staged too

    calls: list[list[str]] = []
    real = autonomy._run_git

    def spy(args: Sequence[str], *a: object, **kw: object) -> "subprocess.CompletedProcess[str]":
        calls.append(list(args))
        return real(args, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(autonomy, "_run_git", spy)
    GitAutonomyManager(repo.local).commit_ticket("USR-208", "Estagiar so o necessario", cwd=ws.path)

    adds = [c for c in calls if "add" in c[:2]]
    assert adds, "nothing was staged"
    for call in adds:
        assert "--" in call and call[call.index("--") + 1 :], f"bare add without explicit paths: {call}"
    changed = sorted(_git(ws.path, "show", "--name-only", "--format=", "HEAD").splitlines())
    assert changed == ["README.md", "dir/two[1].txt", "one.txt"]


# ---------------------------------------------------------------------------
# Cleanup: retry, robust rmtree, recoverable trash
# ---------------------------------------------------------------------------


def test_cleanup_retries_a_transient_failure_with_backoff(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-210", cwd=repo.local)
    flaky, sleeps = FlakyGit(fail_first=2), []

    result = cleanup(
        ws.path, ws.main_root, sleep_fn=sleeps.append, run_git=flaky, holder_probe=lambda _path: ()
    )

    assert result.removed and result.method == "git" and result.outcome == "removed" and result.attempts == 3
    assert all("--force" not in args for args in flaky.commands if args[:2] == ["worktree", "remove"])
    assert sleeps == [0.5, 1.0]  # backoff between the failed attempts, never after the last one
    assert not ws.path.exists()
    assert os.path.normcase(os.path.realpath(ws.path)) not in _registered(repo.local)

    repeated = cleanup(ws.path, ws.main_root)
    assert repeated.removed and repeated.method == "absent" and repeated.outcome == "removed"


def test_cleanup_falls_back_to_rmtree_and_clears_read_only_files(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-211", cwd=repo.local)
    locked = ws.path / "readonly.txt"
    locked.write_text("r\n", encoding="utf-8")
    _git(ws.path, "add", "readonly.txt")
    _git(ws.path, "commit", "--quiet", "-m", "add readonly file")
    os.chmod(locked, 0o444)

    result = cleanup(
        ws.path, ws.main_root, sleep_fn=lambda _s: None, run_git=FlakyGit(always=True), retries=2,
        holder_probe=lambda _path: (),
    )

    assert result.removed and result.method == "rmtree" and result.outcome == "removed"
    assert not ws.path.exists()
    assert os.path.normcase(os.path.realpath(ws.path)) not in _registered(repo.local)  # pruned


def test_rmtree_retry_continues_when_chmod_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    attempts: list[str] = []

    def fail_chmod(_target: str, _mode: int) -> None:
        raise PermissionError("read-only file")

    monkeypatch.setattr(ticket_workspace.os, "chmod", fail_chmod)
    ticket_workspace._chmod_and_retry(attempts.append, str(tmp_path / "locked.txt"), PermissionError("remove"))

    assert attempts == [str(tmp_path / "locked.txt")]


def test_cleanup_moves_an_undeletable_worktree_to_the_recoverable_trash(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-212", cwd=repo.local)
    (ws.path / "precious.txt").write_text("keep me\n", encoding="utf-8")
    _git(ws.path, "add", "precious.txt")
    _git(ws.path, "commit", "--quiet", "-m", "add recoverable content")

    result = cleanup(
        ws.path, ws.main_root, sleep_fn=lambda _s: None, run_git=FlakyGit(always=True),
        rmtree_fn=_locked_rmtree, now_fn=lambda: NOW, holder_probe=lambda _path: (),
    )

    expected = repo.local / ".factory" / "backups" / "trash" / f"{ws.path.name}-{STAMP}"
    assert result.removed and result.method == "trash" and result.outcome == "removed" and result.trash_path == expected
    assert not ws.path.exists()
    assert (expected / "precious.txt").read_text(encoding="utf-8") == "keep me\n"  # recoverable
    assert os.path.normcase(os.path.realpath(ws.path)) not in _registered(repo.local)
    assert _git(repo.local, "status", "--porcelain") == ""  # the trash is excluded too


def test_cleanup_reports_failure_when_even_the_rename_fails(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = create_workspace("USR-213", cwd=repo.local)

    def refuse(path: Path, main_root: Path, **_kw: object) -> Path:
        raise PermissionError("rename blocked")

    monkeypatch.setattr(ticket_workspace, "trash_directory", refuse)
    result = cleanup(
        ws.path, ws.main_root, sleep_fn=lambda _s: None, run_git=FlakyGit(always=True),
        rmtree_fn=_locked_rmtree, holder_probe=lambda _path: (),
    )
    assert not result.removed and result.method == "failed" and result.outcome == "error"
    assert ws.path.exists() and "rename blocked" in "; ".join(result.errors)  # nothing was lost


@pytest.mark.parametrize("change_kind", ["tracked", "untracked", "staged", "ledger"])
def test_cleanup_preserves_worktrees_with_any_git_changes(
    repo: SimpleNamespace, change_kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    ws = create_workspace(f"USR-217-{change_kind}", cwd=repo.local)
    if change_kind == "tracked":
        (ws.path / "README.md").write_text("changed\n", encoding="utf-8")
    elif change_kind == "ledger":
        added = ws.path / ".factory" / "demands" / "demands.json"
        added.parent.mkdir(parents=True)
        added.write_text("[]\n", encoding="utf-8")
    else:
        added = ws.path / "precious.txt"
        added.write_text("keep me\n", encoding="utf-8")
        if change_kind == "staged":
            _git(ws.path, "add", "precious.txt")

    result = cleanup(ws.path, ws.main_root, holder_probe=lambda _path: ())

    assert not result.removed and result.method == "preserved" and result.outcome == "blocked_changes"
    assert result.reason == "worktree_dirty"
    assert "changes" in result.detail
    assert any("preserved because the worktree has" in record.getMessage() for record in caplog.records)
    pending = ticket_workspace.list_cleanup_pending(ws.main_root)
    assert len(pending) == 1
    assert pending[0]["path"] == str(ws.path.resolve())
    assert pending[0]["outcome"] == "blocked_changes"
    assert ws.path.exists()
    if change_kind == "tracked":
        assert (ws.path / "README.md").read_text(encoding="utf-8") == "changed\n"
    elif change_kind == "ledger":
        assert (ws.path / ".factory" / "demands" / "demands.json").read_text(encoding="utf-8") == "[]\n"
    else:
        assert (ws.path / "precious.txt").exists()
    assert os.path.normcase(os.path.realpath(ws.path)) in _registered(repo.local)


def test_cleanup_discards_only_hash_verified_tracked_generated_paths(repo: SimpleNamespace) -> None:
    ledger = repo.local / ticket_workspace.TICKET_LEDGER_RELATIVE
    ledger.parent.mkdir(parents=True)
    ledger.write_text("[]\n", encoding="utf-8")
    _git(repo.local, "add", ticket_workspace.TICKET_LEDGER_RELATIVE)
    _git(repo.local, "commit", "--quiet", "-m", "seed ticket ledger")
    _git(repo.local, "push", "--quiet", "origin", "main")
    ws = create_workspace("USR-500-ledger-cleanup", cwd=repo.local)
    workspace_ledger = ws.path / ticket_workspace.TICKET_LEDGER_RELATIVE
    generated_content = '[{"id":"USR-500"}]\n'
    workspace_ledger.write_text(generated_content, encoding="utf-8")
    generated_hash = hashlib.sha256(workspace_ledger.read_bytes()).hexdigest()
    unexpected = ws.path / "precious.txt"
    unexpected.write_text("keep me\n", encoding="utf-8")

    blocked = cleanup(
        ws.path,
        ws.main_root,
        discard_path_hashes={ticket_workspace.TICKET_LEDGER_RELATIVE: generated_hash},
        holder_probe=lambda _path: (),
    )

    assert not blocked.removed and blocked.outcome == "blocked_changes"
    assert workspace_ledger.read_text(encoding="utf-8") == '[{"id":"USR-500"}]\n'
    assert unexpected.read_text(encoding="utf-8") == "keep me\n"

    unexpected.unlink()
    removed = cleanup(
        ws.path,
        ws.main_root,
        discard_path_hashes={ticket_workspace.TICKET_LEDGER_RELATIVE: generated_hash},
        holder_probe=lambda _path: (),
    )

    assert removed.removed and not ws.path.exists()
    assert ticket_workspace.list_cleanup_pending(ws.main_root) == []


def test_cleanup_preserves_generated_path_changed_after_its_hash_was_recorded(repo: SimpleNamespace) -> None:
    ledger = repo.local / ticket_workspace.TICKET_LEDGER_RELATIVE
    ledger.parent.mkdir(parents=True)
    ledger.write_text("[]\n", encoding="utf-8")
    _git(repo.local, "add", ticket_workspace.TICKET_LEDGER_RELATIVE)
    _git(repo.local, "commit", "--quiet", "-m", "seed ticket ledger")
    _git(repo.local, "push", "--quiet", "origin", "main")
    ws = create_workspace("USR-500-ledger-edited", cwd=repo.local)
    workspace_ledger = ws.path / ticket_workspace.TICKET_LEDGER_RELATIVE
    generated_content = '[{"id":"USR-500-ledger-edited"}]\n'
    workspace_ledger.write_text(generated_content, encoding="utf-8")
    generated_hash = hashlib.sha256(workspace_ledger.read_bytes()).hexdigest()
    edited_content = '[{"id":"USR-500-ledger-edited"},{"id":"USR-999","status":"planned"}]\n'
    workspace_ledger.write_text(edited_content, encoding="utf-8")

    result = cleanup(
        ws.path,
        ws.main_root,
        discard_path_hashes={ticket_workspace.TICKET_LEDGER_RELATIVE: generated_hash},
        holder_probe=lambda _path: (),
    )

    assert not result.removed and result.outcome == "blocked_changes"
    assert result.reason == "discard_path_changed"
    assert workspace_ledger.read_text(encoding="utf-8") == edited_content
    assert ws.path.exists()


def test_cleanup_preserves_staged_generated_path_even_when_worktree_bytes_match_hash(repo: SimpleNamespace) -> None:
    ledger = repo.local / ticket_workspace.TICKET_LEDGER_RELATIVE
    ledger.parent.mkdir(parents=True)
    ledger.write_text("[]\n", encoding="utf-8")
    _git(repo.local, "add", ticket_workspace.TICKET_LEDGER_RELATIVE)
    _git(repo.local, "commit", "--quiet", "-m", "seed ticket ledger")
    _git(repo.local, "push", "--quiet", "origin", "main")
    ws = create_workspace("USR-500-ledger-staged", cwd=repo.local)
    workspace_ledger = ws.path / ticket_workspace.TICKET_LEDGER_RELATIVE
    generated_content = '[{"id":"USR-500-ledger-staged"}]\n'
    workspace_ledger.write_text(generated_content, encoding="utf-8")
    generated_hash = hashlib.sha256(workspace_ledger.read_bytes()).hexdigest()
    staged_content = '[{"id":"USR-500-ledger-staged","status":"completed"}]\n'
    workspace_ledger.write_text(staged_content, encoding="utf-8")
    _git(ws.path, "add", ticket_workspace.TICKET_LEDGER_RELATIVE)
    workspace_ledger.write_text(generated_content, encoding="utf-8")

    result = cleanup(
        ws.path,
        ws.main_root,
        discard_path_hashes={ticket_workspace.TICKET_LEDGER_RELATIVE: generated_hash},
        holder_probe=lambda _path: (),
    )

    assert not result.removed and result.outcome == "blocked_changes"
    assert result.reason == "discard_path_staged"
    assert workspace_ledger.read_text(encoding="utf-8") == generated_content
    assert _git(ws.path, "show", f":{ticket_workspace.TICKET_LEDGER_RELATIVE}") == staged_content.strip()
    assert ws.path.exists()


def test_cleanup_preserves_a_worktree_with_a_live_process(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-218", cwd=repo.local)

    result = cleanup(ws.path, ws.main_root, holder_probe=lambda _path: ("python (pid 42)",))

    assert not result.removed and result.method == "preserved" and result.outcome == "blocked_process"
    assert result.reason == "live_process"
    assert "python (pid 42)" in result.detail
    assert ws.path.exists()
    pending = ticket_workspace.list_cleanup_pending(ws.main_root)
    assert len(pending) == 1 and pending[0]["reason"] == "live_process"


def test_cleanup_preserves_when_a_process_cannot_be_inspected(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = create_workspace("USR-218-access-denied", cwd=repo.local)

    class AccessDenied(Exception):
        pass

    fake_psutil = SimpleNamespace(
        process_iter=lambda _attrs: (_ for _ in ()).throw(AccessDenied()),
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        ZombieProcess=type("ZombieProcess", (Exception,), {}),
        AccessDenied=AccessDenied,
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    result = cleanup(ws.path, ws.main_root)

    assert not result.removed and result.method == "preserved" and result.outcome == "error"
    assert result.reason == "process_state_unknown"
    assert ws.path.exists()
    assert len(ticket_workspace.list_cleanup_pending(ws.main_root)) == 1


def test_cleanup_skips_per_process_access_denied_metadata(repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = create_workspace("USR-218-access-denied-process", cwd=repo.local)

    class AccessDenied(Exception):
        pass

    inaccessible_cwd = SimpleNamespace(
        cwd=lambda: (_ for _ in ()).throw(AccessDenied()),
        open_files=lambda: [],
        info={"name": "protected", "pid": 2718},
    )
    inaccessible_files = SimpleNamespace(
        cwd=lambda: str(repo.local),
        open_files=lambda: (_ for _ in ()).throw(AccessDenied()),
        info={"name": "another-process", "pid": 2719},
    )
    unrelated = SimpleNamespace(
        cwd=lambda: str(repo.tmp / "other-checkout"),
        open_files=lambda: (_ for _ in ()).throw(AssertionError("unrelated process must not be scanned")),
        info={"name": "unrelated", "pid": 2720},
    )
    fake_psutil = SimpleNamespace(
        process_iter=lambda _attrs: [inaccessible_cwd, inaccessible_files, unrelated],
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        ZombieProcess=type("ZombieProcess", (Exception,), {}),
        AccessDenied=AccessDenied,
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    result = cleanup(ws.path, ws.main_root)

    assert result.removed and not ws.path.exists()


def test_probe_holders_skips_the_machine_wide_scan_when_the_repo_root_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worktree with no discoverable ``.git`` ancestor must not degrade into scanning every process.

    Regression for a bug where an unresolved ``repository_root`` made every process with a cwd
    look "related", forcing ``open_files()`` (expensive, sometimes hangs on Windows) on the whole
    machine -- exactly the "machine-wide handle scan" the function's docstring says it avoids.
    """
    orphan = tmp_path / "no-git-ancestor-here"
    orphan.mkdir()
    unrelated = SimpleNamespace(
        cwd=lambda: str(tmp_path / "other-process-cwd"),
        open_files=lambda: (_ for _ in ()).throw(AssertionError("unrelated process must not be scanned")),
        info={"name": "unrelated", "pid": 4242},
    )
    fake_psutil = SimpleNamespace(
        process_iter=lambda _attrs: [unrelated],
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        ZombieProcess=type("ZombieProcess", (Exception,), {}),
        AccessDenied=type("AccessDenied", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    assert ticket_workspace.probe_worktree_holders(orphan) == ()


def test_cleanup_skips_windows_open_files_handle_buffer_overflow_only(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ws_overflow = create_workspace("USR-win-overflow", cwd=repo.local)
    overflow_proc = SimpleNamespace(
        cwd=lambda: str(repo.local),
        open_files=lambda: (_ for _ in ()).throw(RuntimeError("SystemExtendedHandleInformation buffer too big")),
        cmdline=lambda: ["codex.exe", "--help"],
        info={"name": "codex.exe", "pid": 9001},
    )
    fake_psutil = SimpleNamespace(
        process_iter=lambda _attrs: [overflow_proc],
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        ZombieProcess=type("ZombieProcess", (Exception,), {}),
        AccessDenied=type("AccessDenied", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    with caplog.at_level("WARNING"):
        ok_res = cleanup(ws_overflow.path, ws_overflow.main_root)
    assert ok_res.removed and not ws_overflow.path.exists()
    assert any("open_files() handle buffer overflow" in rec.message for rec in caplog.records)

    ws_cmdline_held = create_workspace("USR-win-overflow-cmdline", cwd=repo.local)
    holding_proc = SimpleNamespace(
        cwd=lambda: str(repo.local),
        open_files=lambda: (_ for _ in ()).throw(RuntimeError("SystemExtendedHandleInformation buffer too big")),
        cmdline=lambda: ["python.exe", str(ws_cmdline_held.path / "script.py")],
        info={"name": "python.exe", "pid": 9003},
    )
    fake_psutil.process_iter = lambda _attrs: [holding_proc]
    held_res = cleanup(ws_cmdline_held.path, ws_cmdline_held.main_root)
    assert not held_res.removed and held_res.outcome == "blocked_process"
    assert held_res.reason == "live_process"
    assert ws_cmdline_held.path.exists()

    ws_other_err = create_workspace("USR-win-other-err", cwd=repo.local)
    other_proc = SimpleNamespace(
        cwd=lambda: str(repo.local),
        open_files=lambda: (_ for _ in ()).throw(RuntimeError("unexpected handle error")),
        cmdline=lambda: ["broken.exe"],
        info={"name": "broken.exe", "pid": 9002},
    )
    fake_psutil.process_iter = lambda _attrs: [other_proc]
    fail_res = cleanup(ws_other_err.path, ws_other_err.main_root)
    assert not fail_res.removed and fail_res.outcome == "error"
    assert fail_res.reason == "process_state_unknown"
    assert ws_other_err.path.exists()

    ws_unreadable_cmd = create_workspace("USR-win-overflow-denied", cwd=repo.local)
    denied_proc = SimpleNamespace(
        cwd=lambda: str(repo.local),
        open_files=lambda: (_ for _ in ()).throw(RuntimeError("SystemExtendedHandleInformation buffer too big")),
        cmdline=lambda: (_ for _ in ()).throw(fake_psutil.AccessDenied()),
        info={"name": "protected.exe", "pid": 9004},
    )
    fake_psutil.process_iter = lambda _attrs: [denied_proc]
    denied_res = cleanup(ws_unreadable_cmd.path, ws_unreadable_cmd.main_root)
    assert not denied_res.removed and denied_res.outcome == "error"
    assert denied_res.reason == "process_state_unknown"
    assert ws_unreadable_cmd.path.exists()

    ws_posix_flag = create_workspace("USR-win-posix-flag", cwd=repo.local)
    posix_flag_proc = SimpleNamespace(
        cwd=lambda: str(repo.local),
        open_files=lambda: (_ for _ in ()).throw(RuntimeError("SystemExtendedHandleInformation buffer too big")),
        cmdline=lambda: ["tool.exe", f"--log={ws_posix_flag.path.as_posix()}/out.log"],
        info={"name": "tool.exe", "pid": 9006},
    )
    fake_psutil.process_iter = lambda _attrs: [posix_flag_proc]
    posix_res = cleanup(ws_posix_flag.path, ws_posix_flag.main_root)
    assert not posix_res.removed and posix_res.outcome == "blocked_process"
    assert posix_res.reason == "live_process"
    assert ws_posix_flag.path.exists()


def test_cleanup_pending_is_idempotent_and_cleared_after_a_successful_retry(
    repo: SimpleNamespace,
) -> None:
    ws = create_workspace("USR-218-pending-retry", cwd=repo.local)
    dirty = ws.path / "keep.txt"
    dirty.write_text("work in progress\n", encoding="utf-8")

    first = cleanup(ws.path, ws.main_root, holder_probe=lambda _path: ())
    second = cleanup(ws.path, ws.main_root, holder_probe=lambda _path: ())

    assert first.outcome == second.outcome == "blocked_changes"
    assert len(ticket_workspace.list_cleanup_pending(ws.main_root)) == 1

    dirty.unlink()
    removed = cleanup(ws.path, ws.main_root, holder_probe=lambda _path: ())
    repeated = cleanup(ws.path, ws.main_root, holder_probe=lambda _path: ())

    assert removed.removed and repeated.removed and repeated.method == "absent"
    assert ticket_workspace.list_cleanup_pending(ws.main_root) == []


def test_cleanup_preserves_a_worktree_opened_by_a_process_with_an_external_cwd(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = create_workspace("USR-218-open-file", cwd=repo.local)
    held_file = SimpleNamespace(path=str(ws.path / "README.md"))
    process = SimpleNamespace(
        cwd=lambda: str(repo.local),
        open_files=lambda: [held_file],
        info={"name": "worker", "pid": 314},
    )
    fake_psutil = SimpleNamespace(
        process_iter=lambda _attrs: [process],
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        ZombieProcess=type("ZombieProcess", (Exception,), {}),
        AccessDenied=type("AccessDenied", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    result = cleanup(ws.path, ws.main_root)

    assert not result.removed and result.method == "preserved" and result.outcome == "blocked_process"
    assert result.reason == "live_process"
    assert "worker (pid 314)" in result.detail
    assert ws.path.exists()


@pytest.mark.parametrize("field", ["cwd", "exe"])
def test_probe_holders_uses_cheap_worktree_metadata_before_open_files(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    ws = create_workspace(f"USR-569-direct-{field}", cwd=repo.local)
    info = {"name": "editor", "pid": 569, "cwd": str(repo.tmp), "exe": None, "cmdline": ["editor"]}
    info[field] = str(ws.path / "tool")
    process = SimpleNamespace(
        open_files=lambda: (_ for _ in ()).throw(AssertionError("direct holder must not scan open files")),
        info=info,
    )
    fake_psutil = SimpleNamespace(
        process_iter=lambda _attrs: [process],
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        ZombieProcess=type("ZombieProcess", (Exception,), {}),
        AccessDenied=type("AccessDenied", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    assert ticket_workspace.probe_worktree_holders(ws.path) == ("editor (pid 569)",)

    # A bare pseudo-process exe name is not a location, even while we stand in the worktree.
    process.info = {**info, "cwd": str(repo.tmp), "exe": "Registry"}
    process.open_files = lambda: []
    monkeypatch.chdir(ws.path)
    assert ticket_workspace.probe_worktree_holders(ws.path) == ()


def test_probe_holders_opens_files_only_for_checkout_cwd_or_cmdline_candidates(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ws = create_workspace("USR-569-candidates", cwd=repo.local)
    scanned: list[int] = []

    def _proc(pid: int, cwd: Path, *args: str) -> SimpleNamespace:
        return SimpleNamespace(
            open_files=lambda: scanned.append(pid) or [],
            info={"name": "p", "pid": pid, "cwd": str(cwd), "exe": None, "cmdline": ["tool", *args]},
        )

    processes = [
        _proc(1, repo.tmp),  # generic ancestor of the repository
        _proc(2, Path(repo.tmp.anchor)),  # filesystem root
        _proc(3, repo.tmp / "elsewhere", "--secret-token"),
        _proc(4, repo.local),
        _proc(5, repo.local / "sub"),
        _proc(6, repo.tmp / "elsewhere", f"--log={ws.path.as_posix()}/out.log"),
    ]
    fake_psutil = SimpleNamespace(
        process_iter=lambda _attrs: processes,
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        ZombieProcess=type("ZombieProcess", (Exception,), {}),
        AccessDenied=type("AccessDenied", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    with caplog.at_level("INFO"):
        assert ticket_workspace.probe_worktree_holders(ws.path) == ()

    assert scanned == [4, 5, 6]
    assert "processes=6 candidates=3 open_files_calls=3" in caplog.text
    assert "--secret-token" not in caplog.text


def test_cleanup_blocks_on_a_real_open_file_and_succeeds_after_the_holder_exits(repo: SimpleNamespace) -> None:
    pytest.importorskip("psutil")
    ws = create_workspace("USR-569-real-holder", cwd=repo.local)
    # cwd is the checkout and the argument is relative: only open_files() can tie it to the worktree.
    relative = (ws.path / "README.md").relative_to(ws.main_root)
    script = "import sys; f = open(sys.argv[1], 'rb'); print('ready', flush=True); sys.stdin.read()"
    holder = subprocess.Popen(
        [sys.executable, "-c", script, str(relative)],
        cwd=ws.main_root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        blocked = cleanup(ws.path, ws.main_root)
        assert (blocked.outcome, blocked.reason) == ("blocked_process", "live_process")
        assert ws.path.exists()
    finally:
        holder.communicate(timeout=30)

    removed = cleanup(ws.path, ws.main_root)
    assert removed.removed and not ws.path.exists()


def test_cleanup_preserves_when_process_state_cannot_be_inspected(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-219", cwd=repo.local)

    result = cleanup(ws.path, ws.main_root, holder_probe=lambda _path: None)

    assert not result.removed and result.method == "preserved" and result.outcome == "error"
    assert result.reason == "process_state_unknown"
    assert "process state is unknown" in result.detail
    assert ws.path.exists()


def test_cleanup_revalidates_changes_before_a_retry_or_fallback(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-220-cleanup-recheck", cwd=repo.local)
    calls = 0

    def dirty_after_first_remove(args: Sequence[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
        nonlocal calls
        if list(args[:2]) == ["worktree", "remove"]:
            calls += 1
            if calls == 1:
                (ws.path / "late-work.txt").write_text("keep me\n", encoding="utf-8")
                return subprocess.CompletedProcess(["git", *args], 1, "", "temporary lock")
        return ticket_workspace._git(args, cwd)

    result = cleanup(
        ws.path,
        ws.main_root,
        sleep_fn=lambda _s: None,
        retries=2,
        run_git=dirty_after_first_remove,
        holder_probe=lambda _path: (),
    )

    assert calls == 1  # the next removal attempt sees the newly created untracked file
    assert not result.removed and result.method == "preserved" and result.outcome == "blocked_changes"
    assert "changes" in result.detail
    assert (ws.path / "late-work.txt").read_text(encoding="utf-8") == "keep me\n"
    assert os.path.normcase(os.path.realpath(ws.path)) in _registered(repo.local)


def test_cleanup_does_not_force_remove_changes_created_after_the_final_check(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-220-cleanup-race", cwd=repo.local)
    remove_commands: list[list[str]] = []

    def add_change_before_git_remove(args: Sequence[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
        if list(args[:2]) == ["worktree", "remove"]:
            remove_commands.append(list(args))
            (ws.path / "late-work.txt").write_text("keep me\n", encoding="utf-8")
        return ticket_workspace._git(args, cwd)

    result = cleanup(
        ws.path,
        ws.main_root,
        retries=1,
        run_git=add_change_before_git_remove,
        holder_probe=lambda _path: (),
    )

    assert len(remove_commands) == 1 and "--force" not in remove_commands[0]
    assert not result.removed and result.outcome == "blocked_changes"
    assert result.reason == "worktree_dirty"
    assert (ws.path / "late-work.txt").read_text(encoding="utf-8") == "keep me\n"
    assert os.path.normcase(os.path.realpath(ws.path)) in _registered(repo.local)


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("ignore_ledgers", [False, True])
def test_cleanup_reports_git_status_errors_without_attempting_removal(
    repo: SimpleNamespace, ignore_ledgers: bool, raises: bool
) -> None:
    ws = create_workspace("USR-220-cleanup-status-error", cwd=repo.local)
    mutations: list[Sequence[str]] = []

    def fail_status(args: Sequence[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
        if list(args[:1]) == ["status"]:
            if raises:
                raise OSError("index unavailable")
            return subprocess.CompletedProcess(["git", *args], 1, "", "index unavailable")
        if list(args[:2]) == ["worktree", "remove"]:
            mutations.append(args)
        return ticket_workspace._git(args, cwd)

    result = cleanup(
        ws.path, ws.main_root, run_git=fail_status, holder_probe=lambda _path: (),
        ignore_generated_ledgers=ignore_ledgers,
    )

    assert not result.removed and result.outcome == "error" and result.reason == "git_status_error"
    assert "index unavailable" in result.detail
    assert not mutations and ws.path.exists()


def test_cleanup_converts_runner_exceptions_into_error_results(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-220-cleanup-runner-error", cwd=repo.local)

    def broken_remove(args: Sequence[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
        if list(args[:2]) == ["worktree", "remove"]:
            raise RuntimeError("git process failed")
        return ticket_workspace._git(args, cwd)

    result = cleanup(ws.path, ws.main_root, run_git=broken_remove, holder_probe=lambda _path: ())

    assert not result.removed and result.method == "failed"
    assert result.outcome == "error" and result.reason == "cleanup_exception"
    assert "git process failed" in result.detail and ws.path.exists()


def test_cleanup_never_touches_a_locked_worktree(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-214", cwd=repo.local)
    _git(repo.local, "worktree", "lock", "--reason", "agent running", str(ws.path))
    sleeps: list[float] = []

    result = cleanup(ws.path, ws.main_root, sleep_fn=sleeps.append, holder_probe=lambda _path: ())

    assert not result.removed and result.outcome == "error" and "locked" in result.detail
    assert ws.path.exists() and sleeps == []


def test_cleanup_of_an_absent_directory_just_prunes(repo: SimpleNamespace) -> None:
    ws = create_workspace("USR-215", cwd=repo.local)
    ticket_workspace.robust_rmtree(ws.path)  # the directory vanished behind git's back
    result = cleanup(ws.path, ws.main_root)
    assert result.removed and result.method == "absent" and result.outcome == "removed"
    assert os.path.normcase(os.path.realpath(ws.path)) not in _registered(repo.local)


def test_delivery_cleanup_uses_the_robust_removal(repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """`deliver_branch` removes the ticket worktree through cleanup(): a transient lock is retried."""
    gh = FakeGh(repo.bare)
    ws = create_workspace("USR-216", cwd=repo.local)
    (ws.path / "w.txt").write_text("w\n", encoding="utf-8")
    sleeps: list[float] = []
    mgr = GitAutonomyManager(repo.local, cleanup_sleep_fn=sleeps.append, now_fn=lambda: NOW)

    real_cleanup = ticket_workspace.cleanup

    def stubborn(path: Path, main_root: Path, **kwargs: object) -> object:
        kwargs["run_git"] = FlakyGit(fail_first=1)  # one transient lock, then git succeeds
        kwargs["holder_probe"] = lambda _path: ()
        return real_cleanup(path, main_root, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ticket_workspace, "cleanup", stubborn)
    rep = mgr.deliver_branch("USR-216", "Entrega com worktree", cwd=ws.path, gh_runner=gh)

    assert rep.ok and rep.action == "merged" and rep.cleaned, rep.message
    assert not ws.path.exists() and sleeps == [0.5]
    assert _git(repo.local, "branch", "--list", ws.branch) == ""


# ---------------------------------------------------------------------------
# sweep_stale: orphans, trash retention, and what must NOT be touched
# ---------------------------------------------------------------------------


def _age(path: Path, days: float) -> None:
    """Back-date a directory tree to ``days`` before the frozen NOW (orphan detection looks at mtimes)."""
    past = NOW.timestamp() - days * 86400
    for dirpath, dirnames, filenames in os.walk(path, topdown=False):
        for name in (*filenames, *dirnames):
            os.utime(os.path.join(dirpath, name), (past, past))
    os.utime(path, (past, past))


def _no_gh(args: Sequence[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess(list(args), 1, "", "gh is not used here")


def test_sweep_moves_orphan_directories_to_the_trash_never_deleting_them(repo: SimpleNamespace) -> None:
    local = repo.local
    dead_a = local / ".worktrees" / "dead-a"
    dead_b = local / ".claude" / "worktrees" / "dead-b"
    for dead in (dead_a, dead_b):
        (dead / "src").mkdir(parents=True)
        (dead / "src" / "module.py").write_text("print('left behind')\n", encoding="utf-8")
        _age(dead, days=10)
    reserved = local / ".worktrees" / "harness_state"  # machine state next to worktrees
    reserved.mkdir(parents=True)
    (reserved / "verdicts.json").write_text("{}", encoding="utf-8")
    _age(reserved, days=10)
    broken = local / ".worktrees" / "broken-with-git"  # has .git but git does not know it
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
    _age(broken, days=10)
    live = create_workspace("USR-220", cwd=local, now_fn=lambda: NOW)
    (live.path / "wip.txt").write_text("not committed\n", encoding="utf-8")

    report = GitAutonomyManager(local, now_fn=lambda: NOW).sweep_stale(gh_runner=_no_gh)

    trash = local / ".factory" / "backups" / "trash"
    assert sorted(p.name for p in trash.iterdir()) == [f"dead-a-{STAMP}", f"dead-b-{STAMP}"]
    assert (trash / f"dead-a-{STAMP}" / "src" / "module.py").read_text(encoding="utf-8") == "print('left behind')\n"
    assert not dead_a.exists() and not dead_b.exists()
    assert len(report.orphans_trashed) == 2
    # Untouched: reserved state dir, the unregistered-but-.git directory, the live worktree
    assert reserved.exists() and broken.exists() and live.path.exists()
    assert any("broken-with-git" in item and "left alone" in item for item in report.skipped)
    assert str(live.path) not in report.removed_worktrees


def test_sweep_leaves_recently_touched_orphan_candidates_alone(repo: SimpleNamespace) -> None:
    fresh = repo.local / ".worktrees" / "being-created"
    fresh.mkdir(parents=True)
    (fresh / "file.txt").write_text("x\n", encoding="utf-8")

    report = GitAutonomyManager(repo.local).sweep_stale(gh_runner=_no_gh)  # default one-hour grace

    assert fresh.exists() and report.orphans_trashed == []
    assert any("being-created" in item and "recently" in item for item in report.skipped)


def test_sweep_purges_only_trash_entries_past_the_retention(repo: SimpleNamespace) -> None:
    trash = repo.local / ".factory" / "backups" / "trash"
    old_stamp = (NOW - timedelta(days=8)).strftime("%Y%m%dT%H%M%SZ")
    new_stamp = (NOW - timedelta(days=6)).strftime("%Y%m%dT%H%M%SZ")
    for name in (f"old-{old_stamp}", f"fresh-{new_stamp}"):
        (trash / name).mkdir(parents=True)
        (trash / name / "f.txt").write_text("f\n", encoding="utf-8")

    report = GitAutonomyManager(repo.local, now_fn=lambda: NOW).sweep_stale(gh_runner=_no_gh)

    assert report.trash_purged == [f"old-{old_stamp}"]
    assert not (trash / f"old-{old_stamp}").exists()
    assert (trash / f"fresh-{new_stamp}" / "f.txt").exists()  # still recoverable


def test_purge_trash_falls_back_to_mtime_for_unstamped_entries(repo: SimpleNamespace) -> None:
    trash = repo.local / ".factory" / "backups" / "trash"
    odd = trash / "no-timestamp-here"
    odd.mkdir(parents=True)
    _age(odd, days=30)
    report = purge_trash(repo.local, now_fn=lambda: NOW)
    assert report.purged == ["no-timestamp-here"] and not odd.exists()


def test_sweep_does_not_touch_dirty_worktrees_or_unmerged_branches(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This fixture repository has no external processes; avoid querying unrelated host processes.
    monkeypatch.setattr(ticket_workspace, "probe_worktree_holders", lambda _path: ())
    local = repo.local
    # merged branch + dirty worktree: must stay
    dirty = create_workspace("USR-221", cwd=local, now_fn=lambda: NOW)
    (dirty.path / "unsaved.txt").write_text("precious uncommitted work\n", encoding="utf-8")
    # unmerged commits: must stay (worktree AND branch)
    unmerged = create_workspace("USR-222", cwd=local, now_fn=lambda: NOW)
    (unmerged.path / "feature.txt").write_text("f\n", encoding="utf-8")
    GitAutonomyManager(local).commit_ticket("USR-222", "Ainda nao mergeado", cwd=unmerged.path)
    # locked (agent running): must stay
    locked = create_workspace("USR-223", cwd=local, now_fn=lambda: NOW)
    _git(local, "worktree", "lock", str(locked.path))
    # merged, clean and idle: the only one that goes
    idle = create_workspace("USR-224", cwd=local, now_fn=lambda: NOW)
    # a loose, unmerged branch with no worktree
    _git(local, "checkout", "-q", "-b", "ticket/loose-unmerged")
    (local / "loose.txt").write_text("l\n", encoding="utf-8")
    _git(local, "add", "loose.txt")
    _git(local, "commit", "--quiet", "-m", "wip")
    _git(local, "checkout", "-q", "main")

    report = GitAutonomyManager(local, sweep_grace_s=0).sweep_stale(gh_runner=_no_gh)

    assert dirty.path.exists() and (dirty.path / "unsaved.txt").exists()
    assert unmerged.path.exists() and locked.path.exists()
    assert not idle.path.exists() and str(idle.path.resolve()) in report.removed_worktrees
    assert _git(local, "branch", "--list", dirty.branch, unmerged.branch, "ticket/loose-unmerged").count("\n") == 2
    assert _git(local, "branch", "--list", idle.branch) == ""  # its merged branch is removed with it
    assert any("usr-221" in s and s.endswith("(dirty)") for s in report.skipped)
    assert any("not merged" in s and "usr-222" in s for s in report.skipped)
    assert any("locked" in s and "usr-223" in s for s in report.skipped)
    assert any("branch:ticket/loose-unmerged (not merged)" == s for s in report.skipped)


def test_sweep_spares_a_fresh_worktree_without_commits_and_the_one_it_runs_in(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_workspace, "probe_worktree_holders", lambda _path: ())
    fresh = create_workspace("USR-225", cwd=repo.local)
    current = create_workspace("USR-226", cwd=repo.local)

    default_grace = GitAutonomyManager(repo.local).sweep_stale(gh_runner=_no_gh)
    assert fresh.path.exists() and any("fresh, no commits yet" in s for s in default_grace.skipped)

    # sweeping FROM inside a worktree never removes that worktree
    report = GitAutonomyManager(repo.local, sweep_grace_s=0).sweep_stale(gh_runner=_no_gh, cwd=current.path)
    assert current.path.exists() and any("current working directory" in s for s in report.skipped)
    assert not fresh.path.exists()  # grace 0: the idle fresh one is swept


def test_orphan_finder_ignores_registered_worktrees_and_files(repo: SimpleNamespace) -> None:
    live = create_workspace("USR-227", cwd=repo.local)
    (repo.local / ".worktrees" / "stray.json").write_text("{}", encoding="utf-8")
    orphans, notes = find_orphan_dirs(repo.local, min_age_s=0)
    assert orphans == [] and notes == []
    assert live.path.exists()


# ---------------------------------------------------------------------------
# run_ticket: refuses a dirty shared checkout, prepares the worktree
# ---------------------------------------------------------------------------


def test_shared_checkout_dirty_paths_only_reports_the_primary_checkout(repo: SimpleNamespace) -> None:
    (repo.local / "other_ticket.py").write_text("x = 1\n", encoding="utf-8")
    (repo.local / ".factory" / "telegram").mkdir(parents=True)
    (repo.local / ".factory" / "telegram" / "state.json").write_text("{}", encoding="utf-8")

    assert shared_checkout_dirty_paths(repo.local) == [".factory/telegram/state.json", "other_ticket.py"]
    assert shared_checkout_dirty_paths(repo.local, ignore_prefixes=run_ticket.VOLATILE_STATE_PREFIXES) == [
        "other_ticket.py"
    ]
    ws = create_workspace("USR-230", cwd=repo.local)
    assert shared_checkout_dirty_paths(ws.path) == []  # a ticket worktree is never "shared"


def test_run_ticket_refuses_to_start_from_a_dirty_shared_checkout(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_ticket, "PROJECT_ROOT", repo.local)
    (repo.local / "other_ticket.py").write_text("x = 1\n", encoding="utf-8")
    args = run_ticket.build_parser().parse_args(["USR-231"])
    ticket = UserTicket(id="USR-231", project_id="darkfac", title="Ticket de teste")

    with pytest.raises(run_ticket.SharedCheckoutDirty) as excinfo:
        run_ticket._prepare_workspace(args, ticket)

    message = str(excinfo.value)
    assert "other_ticket.py" in message and "checkout compartilhado" in message
    assert not (repo.local / ".worktrees").exists()  # nothing was created

    allowed = run_ticket.build_parser().parse_args(["USR-231", "--allow-dirty-shared-checkout"])
    workspace = run_ticket._prepare_workspace(allowed, ticket)
    assert workspace.path.exists() and not (workspace.path / "other_ticket.py").exists()  # never carried over


def test_prepare_workspace_adds_a_new_ticket_to_the_worktree_ledger_not_the_shared_one(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_ticket, "PROJECT_ROOT", repo.local)
    args = run_ticket.build_parser().parse_args(["--create", "--title", "Novo"])
    ticket = UserTicket(id="USR-232", project_id="darkfac", title="Ticket novo")

    workspace = run_ticket._prepare_workspace(args, ticket)

    in_worktree = DemandsStore(workspace.path / ".factory" / "demands" / "demands.json").get_ticket("USR-232")
    assert in_worktree is not None and in_worktree.title == "Ticket novo"
    assert not (repo.local / ".factory").exists()  # the shared checkout stayed untouched


def test_discarding_an_untouched_workspace_removes_worktree_and_branch(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_workspace, "probe_worktree_holders", lambda _path: ())
    monkeypatch.setattr(run_ticket, "PROJECT_ROOT", repo.local)
    untouched = create_workspace("USR-233", cwd=repo.local)
    touched = create_workspace("USR-234", cwd=repo.local)
    (touched.path / "agent_output.py").write_text("x = 1\n", encoding="utf-8")

    assert run_ticket._discard_untouched_workspace(untouched) is True
    assert not untouched.path.exists() and _git(repo.local, "branch", "--list", untouched.branch) == ""
    assert run_ticket._discard_untouched_workspace(touched) is False  # the agent's work is never dropped
    assert touched.path.exists()

    bogus = TicketWorkspace(
        ticket_id="USR-9", path=repo.tmp, branch="ticket/usr-9", main_root=repo.tmp, base_ref="origin/main", base_sha="0" * 40
    )
    assert run_ticket._discard_untouched_workspace(bogus) is False  # not a worktree: never deleted
    assert repo.tmp.exists()


def _github_like_origin(repo: SimpleNamespace) -> None:
    """Make `origin` look like a GitHub remote (so the PR path is taken) while it stays a local bare repo."""
    _git(repo.local, "remote", "set-url", "origin", "https://github.com/x/y.git")
    _git(repo.local, "config", f"url.{repo.bare.as_posix()}.insteadOf", "https://github.com/x/y.git")


def _seed_ledger_ticket(repo: SimpleNamespace, ticket_id: str) -> str:
    ledger = repo.local / ".factory" / "demands" / "demands.json"
    DemandsStore(ledger).save_ticket(
        UserTicket(
            id=ticket_id, project_id="darkfac", title="Ticket de ponta a ponta", problem_statement="p",
            acceptance_criteria=["c"],
        )
    )
    _git(repo.local, "add", ".factory/demands/demands.json")
    _git(repo.local, "commit", "--quiet", "-m", "chore(backlog): seed")
    _git(repo.local, "push", "--quiet", "origin", "main")
    return _git(repo.local, "rev-parse", "HEAD")


def _launcher_env(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, agent: object, gh: FakeGh
) -> None:
    from core.line import routing

    healthy = {
        name: {"provider": provider, "headroom": 80.0, "is_critical": False, "status": "SAUDAVEL"}
        for name, provider in routing._HARNESS_TO_PROVIDER.items()
    }
    monkeypatch.setattr(run_ticket, "PROJECT_ROOT", repo.local)
    monkeypatch.setattr(run_ticket, "inspect_quotas", lambda: healthy)
    monkeypatch.setattr(run_ticket, "run_agent", agent)
    monkeypatch.setattr(autonomy, "_run_gh", gh)
    monkeypatch.setattr(routing, "default_cooldown_path", lambda: repo.tmp / "cooldowns.json")


def test_run_ticket_main_exits_3_and_creates_nothing_when_the_shared_checkout_is_dirty(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import MagicMock

    _github_like_origin(repo)
    _seed_ledger_ticket(repo, "USR-98")
    (repo.local / "other_ticket.py").write_text("x = 1\n", encoding="utf-8")
    agent = MagicMock(name="run_agent")
    _launcher_env(repo, monkeypatch, agent, FakeGh(repo.bare))

    assert run_ticket.main(["USR-98", "--harness", "codex", "--skip-validation"]) == 75

    assert "other_ticket.py" in capsys.readouterr().err
    agent.assert_not_called()
    assert not (repo.local / ".worktrees").exists()


def test_run_ticket_removes_the_worktree_when_the_agent_fails_without_touching_anything(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.line.agent_cli import AgentResult

    monkeypatch.setattr(ticket_workspace, "probe_worktree_holders", lambda _path: ())
    _github_like_origin(repo)
    _seed_ledger_ticket(repo, "USR-97")
    seen: dict[str, Path] = {}

    def agent(request: object) -> AgentResult:
        seen["cwd"] = request.cwd  # type: ignore[attr-defined]
        return AgentResult(ok=False, text="", harness="codex", error_kind="not_installed", exit_code=None, duration_s=1.0)

    _launcher_env(repo, monkeypatch, agent, FakeGh(repo.bare))

    assert run_ticket.main(["USR-97", "--harness", "codex", "--skip-validation", "--json"]) == 1

    assert not seen["cwd"].exists()  # nothing to keep: the worktree and its branch are gone
    assert _git(repo.local, "branch", "--list", "ticket/*") == ""


def test_run_ticket_keeps_the_worktree_when_a_failed_agent_left_work_behind(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.line.agent_cli import AgentResult

    _github_like_origin(repo)
    _seed_ledger_ticket(repo, "USR-96")
    seen: dict[str, Path] = {}

    def agent(request: object) -> AgentResult:
        seen["cwd"] = request.cwd  # type: ignore[attr-defined]
        (request.cwd / "half_done.py").write_text("x = ", encoding="utf-8")  # type: ignore[attr-defined]
        return AgentResult(ok=False, text="", harness="codex", error_kind="timeout", exit_code=None, duration_s=1.0)

    _launcher_env(repo, monkeypatch, agent, FakeGh(repo.bare))
    monkeypatch.setattr(run_ticket.time, "sleep", lambda _s: None)  # the retry backoff must not really wait
    # USR-256 gave the launcher a *separate* path for a timeout with changes already in the worktree
    # (advance straight to the focal pre-test/gate/self-correction loop instead of failing); that path is
    # covered on its own in tests/test_run_ticket_routing.py. This test is about the older, more general
    # policy -- a failed agent run must never destroy partial work it leaves behind -- so it forces the
    # plain failure branch here regardless of the real on-disk changes.
    monkeypatch.setattr(run_ticket.agent_retry, "default_worktree_has_changes", lambda cwd: False)

    assert run_ticket.main(["USR-96", "--harness", "codex", "--skip-validation", "--json"]) == 1

    assert (seen["cwd"] / "half_done.py").exists()  # the partial work is never destroyed


# ----------------------------------------------------------------------
# USR-224: trash purge -- read-only entries, one summary line, unremovable listed once
# ----------------------------------------------------------------------

_OLD_STAMP = (NOW - timedelta(days=30)).strftime("%Y%m%dT%H%M%SZ")


def _old_entry(local: Path, name: str) -> Path:
    entry = local / ".factory" / "backups" / "trash" / f"{name}-{_OLD_STAMP}"
    entry.mkdir(parents=True)
    return entry


def _purge_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "darkfac.git.ticket_workspace"]


@pytest.mark.skipif(os.name != "nt", reason="read-only attribute semantics of Windows")
def test_purge_trash_removes_readonly_entry_without_error(
    repo: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    entry = _old_entry(repo.local, "usr-65")
    objects = entry / "objs" / "pack"
    objects.mkdir(parents=True)
    packed = objects / "pack-1.idx"
    packed.write_text("x", encoding="utf-8")
    (entry / "top.txt").write_text("y", encoding="utf-8")
    for read_only in (packed, entry / "top.txt"):
        os.chmod(read_only, 0o444)  # FILE_ATTRIBUTE_READONLY
    os.chmod(objects, 0o555)  # the attribute on a directory as well
    assert not os.access(packed, os.W_OK)

    with caplog.at_level("INFO", logger="darkfac.git.ticket_workspace"):
        report = purge_trash(repo.local, now_fn=lambda: NOW)

    assert report.purged == [entry.name] and report.failed == []
    assert not entry.exists()
    messages = _purge_records(caplog)
    assert len(messages) == 1 and "1 purged" in messages[0]
    assert not any(r.levelname == "WARNING" for r in caplog.records)


def test_purge_trash_unremovable_entries_are_one_summary_line_with_reason(
    repo: SimpleNamespace, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck = [_old_entry(repo.local, f"usr-{n}") for n in (65, 66, 67)]
    free = _old_entry(repo.local, "usr-94")
    for entry in stuck:
        (entry / ".pytest_cache").mkdir()
    real_purge = ticket_workspace._purge_tree

    def fake_purge(path: Path) -> list[tuple[str, OSError]]:
        if (path / ".pytest_cache").exists():  # emulates a protected ACL that nothing can clear
            denied = PermissionError(13, "Access is denied", str(path / ".pytest_cache"))
            denied.winerror = 5  # type: ignore[attr-defined]
            return [(str(path / ".pytest_cache"), denied)]
        return real_purge(path)

    monkeypatch.setattr(ticket_workspace, "_purge_tree", fake_purge)
    reclaimed: list[Path] = []

    with caplog.at_level("INFO", logger="darkfac.git.ticket_workspace"):
        report = purge_trash(
            repo.local, now_fn=lambda: NOW, reclaim_fn=lambda p: reclaimed.append(p) or False
        )

    assert report.purged == [free.name]
    assert [f.split(":")[0] for f in report.failed] == [e.name for e in stuck]
    assert all("WinError 5" in f and ".pytest_cache" in f for f in report.failed)
    assert all(e.exists() for e in stuck)  # nothing is lost when it cannot be removed
    assert len(reclaimed) == 3  # one reclaim attempt per stuck entry
    messages = _purge_records(caplog)
    assert len(messages) == 1  # ONE line, not one warning per entry
    assert "3 unremovable" in messages[0] and "1 purged" in messages[0]
    assert all(e.name in messages[0] for e in stuck)


def test_purge_trash_reclaim_unblocks_the_retry(
    repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _old_entry(repo.local, "usr-76")
    (entry / ".pytest_cache").mkdir()
    state = {"reclaimed": False}

    def fake_purge(path: Path) -> list[tuple[str, OSError]]:
        if not state["reclaimed"]:
            denied = PermissionError(13, "Access is denied", str(path / ".pytest_cache"))
            denied.winerror = 5  # type: ignore[attr-defined]
            return [(str(path / ".pytest_cache"), denied)]
        for child in path.iterdir():
            child.rmdir()
        path.rmdir()
        return []

    def reclaim(_path: Path) -> bool:
        state["reclaimed"] = True
        return True

    monkeypatch.setattr(ticket_workspace, "_purge_tree", fake_purge)
    report = purge_trash(repo.local, now_fn=lambda: NOW, reclaim_fn=reclaim)

    assert report.purged == [entry.name] and report.failed == [] and not entry.exists()


def test_purge_trash_keeps_walking_past_a_blocked_path(repo: SimpleNamespace) -> None:
    entry = _old_entry(repo.local, "usr-80-fix")
    (entry / "a").mkdir()
    (entry / "a" / "f.txt").write_text("1", encoding="utf-8")
    (entry / "z.txt").write_text("2", encoding="utf-8")
    blocked = ticket_workspace._purge_tree(entry)
    assert blocked == [] and not entry.exists()


def test_purge_trash_summary_is_silent_when_there_is_nothing_to_do(
    repo: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    (repo.local / ".factory" / "backups" / "trash").mkdir(parents=True)
    with caplog.at_level("DEBUG", logger="darkfac.git.ticket_workspace"):
        report = purge_trash(repo.local, now_fn=lambda: NOW)
    assert report.purged == [] and report.failed == [] and _purge_records(caplog) == []
