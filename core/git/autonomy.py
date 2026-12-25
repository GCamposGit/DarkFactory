#!/usr/bin/env python3
"""DarkFac Git Autonomy Engine (USR-57).

Empowers the Dark Factory with 100% autonomous Git operations:
- Atomic commits bound to demands/tickets with standardized metadata.
- Multi-environment synchronization between notebook, desktop worker, and cloud VPS.
- Automated status progression in the demand backlog upon green gate verification.
- Zero Human Touch post-Grill for internal factory development.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Literal, Optional, Sequence

from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.demands.models import DemandOrigin, TAG_USER_DEMAND, UserTicket
from core.demands.id_allocator import title_collisions
from core.demands.merge import merge_demands_3way
from core.demands.store import DemandsStore
from core.git import app_token, main_ci_alert, queue_registration, secret_scan, ticket_workspace
from core.git.safe_show import safe_show
from core.git.state_guard import DEFAULT_PROTECTED_STATE_PATHS, check_staged_state_files
from core.line import cancellation
from core.git.ci_checks import (
    DEFAULT_MAIN_WORKFLOW,
    CiVerdict,
    MainStatus,
    check_main,
    ensure_green,
    is_ledger_only,
    pending_check_labels,
    sanitize,
)
from core.owner_actions.merge import merge_owner_actions_3way
from core.owner_actions.dedupe import OWNER_ACTIONS_RELATIVE, renumber_duplicate_owner_actions
from core.owner_actions.store import OwnerActionStore
from core.roadmap.models import DeliveryStatus, LifecycleStage, PlanningHorizon, RoadmapItemType

logger = logging.getLogger("darkfac.git.autonomy")

_POLICY_BLOCK_MARKER = "base branch policy prohibits"

# Re-syncs (and CI re-runs) attempted when `gh pr merge` reports the PR as not mergeable (USR-238).
_MERGE_RESYNC_ATTEMPTS = 3
# Confirming the merge sha on origin/base: fetch can fail or lag right after GitHub reports MERGED.
_MERGE_CONFIRM_ATTEMPTS = 4
_MERGE_CONFIRM_DELAY_S = 5.0


def _is_unmergeable(text: str) -> bool:
    """True when a lower-cased `gh pr merge` output means main moved under the PR."""
    return "not mergeable" in text or "conflict" in text or "out of date" in text

_LEDGER_RELATIVE = ".factory/demands/demands.json"

PhaseCallback = Callable[[str, str, str, Optional[str]], None]


class GitSyncResult(BaseModel):
    """Normalized outcome of an environment sync operation."""

    ok: bool
    action: str = Field(description="up_to_date, merged_fast_forward, pushed, or error")
    local_sha: Optional[str] = None
    remote_sha: Optional[str] = None
    message: str = ""


class DeliveryReport(BaseModel):
    """Outcome of delivering a ticket branch (push, PR, merge, cleanup)."""

    ok: bool
    action: str = Field(
        description=(
            "merged, conflict, awaiting_commercial_acceptance, no_changes, staged_inspect_failed "
            "(the index could not be read for the secret scan; resumable), ci_pending "
            "(checks still pending after the wait), ci_failed (a check is red), base_red "
            "(every red check is already red on the base branch), merge_blocked (the base branch policy "
            "still refused the merge after update-branch and a CI re-gate) or error; ci_pending, "
            "ci_failed and base_red never merge and leave the PR and branch open"
        )
    )
    pr_url: Optional[str] = None
    merge_sha: Optional[str] = None
    cleaned: bool = False
    worktree_cleanup_attempted: bool = False
    branch: Optional[str] = None
    conflict_files: list[str] = Field(default_factory=list)
    message: str = ""


class SweepReport(BaseModel):
    """Outcome of sweeping stale (already merged) branches and worktrees (USR-69)."""

    removed_branches: list[str] = Field(default_factory=list)
    removed_worktrees: list[str] = Field(default_factory=list)
    trashed_worktrees: list[str] = Field(
        default_factory=list, description="merged worktrees that could not be deleted and were moved to the trash"
    )
    orphans_trashed: list[str] = Field(
        default_factory=list, description="unregistered directories without .git moved to the recoverable trash"
    )
    trash_purged: list[str] = Field(
        default_factory=list, description="trash entries older than the retention that were deleted"
    )
    skipped: list[str] = Field(default_factory=list)


# Paths per `git add` call when staging a ticket's changed files (command-line length on Windows).
_ADD_CHUNK = 100
# USR-264: ``git show :path`` on the index can fail transiently under git contention right after
# the gate. Retry a few times with a short pause before giving up on the delivery.
_STAGED_SHOW_ATTEMPTS = 3
_STAGED_SHOW_PAUSE_S = 1.0
STAGED_INSPECT_FAILED = "staged_inspect_failed"

GhRunner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]


# Subcommands that publish work: refused once the run is cancelled (USR-166). Read-only calls stay allowed.
_PUBLISHING_GIT = frozenset({"commit", "push"})
_PUBLISHING_GH = frozenset({"create", "merge"})


def _refuse_if_cancelled(args: Sequence[str], publishing: frozenset[str]) -> None:
    """Raise ``RunCancelledError`` when ``args`` would publish and the active run was cancelled.

    No-op outside a cancellation scope (cloud worker run scope, or the launcher's ``local_cancel.watch``).
    The check re-verifies the scope's probe, so a request written a moment ago is honoured at once.
    """
    words = [a for a in args if not str(a).startswith("-")]
    if publishing.intersection(words[:2]):
        cancellation.ensure_not_cancelled()


def _app_env(args: Sequence[str], publishing: frozenset[str]) -> Optional[dict[str, str]]:
    """Env with the GitHub App token as GH_TOKEN for publishing calls only; ``None`` keeps ambient auth (USR-343)."""
    words = [a for a in args if not str(a).startswith("-")]
    if not publishing.intersection(words[:2]):
        return None
    token = app_token.get_app_token()
    return {**os.environ, "GH_TOKEN": token} if token else None


def _run_gh(args: Sequence[str], cwd: Path = PROJECT_ROOT) -> subprocess.CompletedProcess[str]:
    """Execute the GitHub CLI; never raises (missing gh yields returncode 127)."""
    _refuse_if_cancelled(args, _PUBLISHING_GH)
    cmd = ["gh", *args]
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120.0,
            env=_app_env(args, _PUBLISHING_GH),
            **_win_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(cmd, 124, "", f"gh timed out: {exc}")
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", f"OS error invoking gh: {exc}")


class TicketCompletionReport(BaseModel):
    """Normalized outcome of completing a ticket through autonomous Git lifecycle."""

    ok: bool
    ticket_id: str
    commit_sha: Optional[str] = None
    sync_result: Optional[GitSyncResult] = None
    delivery: Optional[DeliveryReport] = None
    cause: Optional[str] = None
    message: str = ""


class TicketAbsentError(LookupError):
    """The ticket id is in neither the worktree ledger nor the durable queue."""

    def __init__(self, ticket_id: str) -> None:
        self.ticket_id = ticket_id
        super().__init__(
            f"Ticket '{ticket_id}' is absent from the worktree ledger and the durable queue."
        )


def absent_ticket_report(ticket_id: str) -> TicketCompletionReport:
    """Structured refusal: do not allocate an id, a queue row, or a commit."""
    return TicketCompletionReport(
        ok=False,
        ticket_id=ticket_id,
        cause="ticket_absent",
        message=str(TicketAbsentError(ticket_id)),
    )


def _win_kwargs() -> dict[str, Any]:
    """Provide CREATE_NO_WINDOW flag on Windows to prevent console flashing."""
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


FACTORY_GIT_NAME = "DarkFac"
FACTORY_GIT_EMAIL = "darkfac@localhost"


def _fallback_identity_args(cwd: Path) -> list[str]:
    """Factory identity for repos with no configured author (USR-570); never overrides one."""
    if _run_git(["config", "user.name"], cwd=cwd).stdout.strip() and _run_git(
        ["config", "user.email"], cwd=cwd
    ).stdout.strip():
        return []
    return ["-c", f"user.name={FACTORY_GIT_NAME}", "-c", f"user.email={FACTORY_GIT_EMAIL}"]


def _run_git(
    args: Sequence[str],
    cwd: Path = PROJECT_ROOT,
    timeout_s: float = 60.0,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute a git command with UTF-8 encoding and sanitized error handling."""
    _refuse_if_cancelled(args, _PUBLISHING_GIT)
    cmd = ["git", *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=check,
            env=_app_env(args, frozenset({"push"})),
            **_win_kwargs(),
        )
        return proc
    except subprocess.TimeoutExpired as exc:
        logger.error("Git command timed out after %ss: %s", timeout_s, " ".join(cmd))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=124,
            stdout="",
            stderr=f"Git command timed out after {timeout_s}s: {exc}",
        )
    except OSError as exc:
        logger.error("Failed to invoke git: %s", exc)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=127,
            stdout="",
            stderr=f"OS error invoking git: {exc}",
        )


class StagedInspectError(RuntimeError):
    """The index blob of a staged path could not be read even after retries (USR-264)."""

    def __init__(self, path: str, returncode: int, stderr: str, attempts: int) -> None:
        self.path = path
        self.returncode = returncode
        self.stderr = stderr
        self.attempts = attempts
        super().__init__(
            f"{STAGED_INSPECT_FAILED}: Cannot inspect staged content: {path} "
            f"(git show :{path} exit {returncode} after {attempts} attempt(s)): {stderr or '<no stderr>'}"
        )


_REGISTRY_LEDGER_FILES = frozenset({".factory/config/model_registry.json", ".factory/models/lifecycle_ledger.jsonl"})


def registry_allowlist() -> frozenset[str]:
    """Paths a ``registry`` delivery may change: the registry, the model ledger and the docgen targets."""
    from core.models.docgen import TARGETS

    return _REGISTRY_LEDGER_FILES | frozenset(TARGETS)


def registry_disallowed(changed: "Sequence[str] | set[str]") -> list[str]:
    allowed = registry_allowlist()
    return sorted(p for p in (c.replace("\\", "/").strip() for c in changed) if p and p not in allowed)


def _registry_title(title: str) -> str:
    text = title.strip().replace(chr(10), " ")
    return text if text.startswith("chore(models):") else f"chore(models): {text}"


def _delivery_pr_title(kind: str, ticket_id: str, title: str) -> str:
    if kind == "queue":
        return f"chore(backlog): registrar {ticket_id} - {title.strip()}"
    if kind == "registry":
        return _registry_title(title)
    return f"feat(core): {title.strip()} [{ticket_id}]"


def _nul_paths(stdout: str) -> list[str]:
    return [path for path in stdout.split("\0") if path]


def _ignored_staged_deletions(paths: Sequence[str], cwd: Path) -> set[str]:
    """Staged deletions whose path an ignore rule also matches.

    ``git add`` exits non-zero for those paths while the worktree file still
    exists. The deletion is already in the index, so the caller must not pass
    the path to ``git add``.
    """
    if not paths:
        return set()
    listed = _run_git(["diff", "--cached", "--no-renames", "--name-only", "--diff-filter=D", "-z"], cwd=cwd)
    if listed.returncode != 0:
        raise RuntimeError("Cannot list staged deletions")
    staged = set(_nul_paths(listed.stdout))
    ignored: set[str] = set()
    for path in paths:
        if path not in staged:
            continue
        check = _run_git(["check-ignore", "--no-index", "--quiet", "--", path], cwd=cwd)
        if check.returncode == 0:
            ignored.add(path)
        elif check.returncode != 1:
            raise RuntimeError(f"Cannot check ignore rules for {path}: {check.stderr.strip()}")
    return ignored


def _stage_ticket_paths(paths: Sequence[str], cwd: Path, *, update: bool) -> None:
    """Stage ``paths``. Leave an already-staged deletion of an ignored path untouched."""
    if not paths:
        return
    kept = _ignored_staged_deletions(paths, cwd)
    if kept:
        logger.info("Leaving staged deletion of %d ignored path(s) out of git add", len(kept))
    stageable = [path for path in paths if path not in kept]
    for start in range(0, len(stageable), _ADD_CHUNK):
        chunk = stageable[start : start + _ADD_CHUNK]
        args = ["--literal-pathspecs", "add", "-A", "--", *chunk] if update else ["add", "--", *chunk]
        add = _run_git(args, cwd=cwd)
        if add.returncode != 0:
            raise RuntimeError(f"Git add failed for {chunk[:3]}: {add.stderr.strip()}")


class GitAutonomyManager:
    """Manages autonomous Git operations for the Dark Factory."""

    def __init__(
        self,
        root: Path = PROJECT_ROOT,
        *,
        ci_timeout_s: Optional[float] = None,
        ci_poll_s: Optional[float] = None,
        ci_sleep_fn: Optional[Callable[[float], None]] = None,
        ci_clock_fn: Optional[Callable[[], float]] = None,
        cleanup_sleep_fn: Optional[Callable[[float], None]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        sweep_grace_s: float = ticket_workspace.ORPHAN_MIN_AGE_S,
        trash_retention_days: float = ticket_workspace.TRASH_RETENTION_DAYS,
        protected_state_paths: Sequence[str] = DEFAULT_PROTECTED_STATE_PATHS,
        on_phase: Optional[PhaseCallback] = None,
        staged_show_sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.root = root
        # Worktrees whose demands ledger was not versioned when first seen (USR-577).
        self._standalone_ledgers: set[Path] = set()
        # Pause between retries of a failed index read (USR-264); injectable so tests never sleep.
        self.staged_show_sleep_fn = staged_show_sleep_fn or time.sleep
        # Optional best-effort progress hook (USR-140): called as (phase, status, message, cause) on
        # commit/pr/ci/merge transitions. It can never affect delivery: errors are swallowed.
        self.on_phase = on_phase
        self._open_phase: Optional[str] = None
        # CI gate tuning (USR-85); None keeps the ci_checks defaults
        # (DARKFAC_CI_WAIT_SECONDS, 20 s poll, real clock). Injectable for tests.
        self.ci_timeout_s = ci_timeout_s
        self.ci_poll_s = ci_poll_s
        self.ci_sleep_fn = ci_sleep_fn
        self.ci_clock_fn = ci_clock_fn
        # Check name prefix that must have really passed before merging, set by the launcher when the
        # local gate left its verdict to the CI. None keeps the plain "every reported check is green".
        self.required_ci_check: Optional[str] = None
        # Worktree cleanup / trash tuning (USR-69); injectable so tests never really sleep
        # or wait for a directory to age.
        self.cleanup_sleep_fn = cleanup_sleep_fn
        self.now_fn = now_fn
        # A directory or commit-less worktree touched within this window is never swept: it
        # may be a worktree that is being created right now.
        self.sweep_grace_s = sweep_grace_s
        self.trash_retention_days = trash_retention_days
        self.protected_state_paths = tuple(protected_state_paths)

    def _phase(self, phase: str, status: str, message: str = "", cause: Optional[str] = None) -> None:
        """Report a delivery phase transition to ``on_phase``; never raises."""
        if status == "running":
            self._open_phase = phase
        elif self._open_phase == phase:
            self._open_phase = None
        if self.on_phase is None:
            return
        try:
            self.on_phase(phase, status, message, cause)
        except Exception as exc:  # noqa: BLE001 - progress reporting must not alter delivery
            logger.warning("on_phase hook failed for %s/%s: %s", phase, status, type(exc).__name__)

    def _child_manager(self, root: Path) -> "GitAutonomyManager":
        """A manager for a disposable worktree (e.g. the queue-registration alert's own commit).

        Shares this manager's injectable clock/sleep/timeout settings (USR-246): without this, a
        manager built with ``GitAutonomyManager(root)`` falls back to real ``time.sleep`` for its
        CI gate even when the delivery that triggered it is running under a test's fake clock,
        turning a deterministic test into one that really waits out the CI poll/backoff loop.
        """
        return GitAutonomyManager(
            root,
            ci_timeout_s=self.ci_timeout_s,
            ci_poll_s=self.ci_poll_s,
            ci_sleep_fn=self.ci_sleep_fn,
            ci_clock_fn=self.ci_clock_fn,
            cleanup_sleep_fn=self.cleanup_sleep_fn,
            now_fn=self.now_fn,
            staged_show_sleep_fn=self.staged_show_sleep_fn,
        )

    def _close_open_phase(self, report: DeliveryReport) -> None:
        """A delivery that returned early leaves its phase open: close it with the outcome."""
        phase = self._open_phase
        if phase is None:
            return
        if report.ok:
            self._phase(phase, "skipped", report.message)
        else:
            self._phase(phase, "failed", report.message, report.action)

    def _check_staged_state_files(self, cwd: Path) -> None:
        check_staged_state_files(
            cwd,
            lambda args, directory: _run_git(args, cwd=directory),
            self.protected_state_paths,
        )

    def _check_staged_secrets(self, cwd: Path) -> None:
        """Inspect index blobs, including content staged before this commit call."""
        names = _run_git(["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"], cwd=cwd)
        if names.returncode != 0:
            raise RuntimeError("Cannot inspect staged paths for secrets")
        paths = [path for path in names.stdout.split("\0") if path]
        findings: list[secret_scan.Finding] = []
        for path in paths:
            blob = self._show_staged_blob(path, cwd)
            if Path(path).suffix.lower() in secret_scan.BINARY_EXTENSIONS:
                continue
            if len(blob.stdout.encode("utf-8")) > secret_scan.MAX_FILE_BYTES or "\0" in blob.stdout[:8192]:
                continue
            findings.extend(secret_scan.scan_text(path, blob.stdout))
        # Temporary exceptions are for the repository gate only. A new commit
        # must never re-introduce the already exposed credential.
        permitted = tuple(entry for entry in secret_scan.ALLOWLIST if not entry.ticket)
        violations = secret_scan.apply_allowlist(findings, permitted)
        if violations:
            details = "\n".join(f"  - {finding.render()}" for finding in violations)
            raise RuntimeError(f"Staged content contains potential secrets:\n{details}")

    def _show_staged_blob(self, path: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        """Read ``:path`` from the index, retrying transient failures (USR-264)."""
        blob: Optional[subprocess.CompletedProcess[str]] = None
        for attempt in range(1, _STAGED_SHOW_ATTEMPTS + 1):
            blob = safe_show("", path, cwd=cwd, runner=lambda args, directory: _run_git(args, cwd=directory))
            if blob.returncode == 0:
                if attempt > 1:
                    logger.info("git show :%s succeeded on attempt %d", path, attempt)
                return blob
            logger.warning(
                "git show :%s failed (attempt %d/%d, exit %s): %s",
                path, attempt, _STAGED_SHOW_ATTEMPTS, blob.returncode, (blob.stderr or "").strip(),
            )
            if attempt < _STAGED_SHOW_ATTEMPTS:
                self.staged_show_sleep_fn(_STAGED_SHOW_PAUSE_S)
        assert blob is not None
        raise StagedInspectError(path, blob.returncode, (blob.stderr or "").strip(), _STAGED_SHOW_ATTEMPTS)

    def _check_ignored_staged_additions(self, cwd: Path) -> None:
        added = _run_git(["diff", "--cached", "--name-only", "--diff-filter=A", "-z"], cwd=cwd)
        if added.returncode != 0:
            raise RuntimeError("Cannot inspect staged additions")
        for path in filter(None, added.stdout.split("\0")):
            ignored = _run_git(["check-ignore", "--no-index", "--quiet", "--", path], cwd=cwd)
            if ignored.returncode == 0:
                raise RuntimeError(f"Refusing staged ignored path: {path}")
            if ignored.returncode != 1:
                raise RuntimeError(f"Cannot check ignore rules for staged path: {path}")

    def _drop_delivery_scratch(self, cwd: Path) -> None:
        """Take repository-root ``.tmp`` paths out of the index. Worktree bytes stay."""
        ticket_workspace.apply_drop_delivery_scratch(lambda args: _run_git(list(args), cwd=cwd))

    def get_current_sha(self, cwd: Optional[Path] = None) -> str:
        """Return the current HEAD commit SHA."""
        target_dir = cwd or self.root
        res = _run_git(["rev-parse", "HEAD"], cwd=target_dir)
        return res.stdout.strip()

    def is_dirty(self, cwd: Optional[Path] = None) -> bool:
        """Check if working tree has any unstaged, staged, or untracked changes."""
        target_dir = cwd or self.root
        res = _run_git(["status", "--porcelain=v1", "--untracked-files=all"], cwd=target_dir)
        return bool(res.stdout.strip())

    def changed_paths(self, cwd: Optional[Path] = None) -> list[str]:
        """Repository-relative paths changed in ``cwd`` (staged, unstaged, untracked, deleted).

        Read from ``git status --porcelain=v1 -z`` run INSIDE ``cwd``: in a ticket
        worktree that is exactly the ticket's own change set (USR-69).
        """
        target_dir = cwd or self.root
        res = _run_git(["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=target_dir)
        if res.returncode != 0:
            logger.warning("git status failed in %s: %s", target_dir, res.stderr.strip())
            return []
        paths: list[str] = []
        tokens = res.stdout.split("\0")
        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1
            if len(token) < 4 or token[2] != " ":
                continue
            status, path = token[:2], token[3:]
            paths.append(path)
            if "R" in status or "C" in status:  # `XY <to>\0<from>\0`: stage both sides of a rename
                if index < len(tokens) and tokens[index]:
                    paths.append(tokens[index])
                index += 1
        return list(dict.fromkeys(paths))

    def commit_ticket(
        self,
        ticket_id: str,
        title: str,
        scope: str = "core",
        paths: Optional[Sequence[str | Path]] = None,
        cwd: Optional[Path] = None,
        custom_message: Optional[str] = None,
        kind: Literal["queue", "implementation", "registry"] = "implementation",
        *,
        exclude_ledger: bool = False,
    ) -> Optional[str]:
        """Stage changes and produce a deterministic atomic commit bound to the ticket.

        Without ``paths`` only the paths changed IN ``cwd`` are staged (see
        :meth:`changed_paths`); a bare ``git add -A`` is never issued (USR-69).
        ``exclude_ledger`` keeps a versioned ``.factory/demands/demands.json`` out of the commit
        and out of the index (USR-577): delivery commits never carry the ledger, the
        control store holds the ticket status.
        Repository-root ``.tmp`` delivery scratch is never staged. Paths already
        in the index are removed from it and left on disk with the same bytes
        (USR-429). When that scratch is the only change, the current HEAD is
        returned. A staged deletion of an ignored path stays in the index:
        ``git add`` refuses that path while the worktree file still exists.

        Returns the new commit SHA, or the current HEAD if working tree is clean.
        """
        target_dir = cwd or self.root
        # Git walks up from a missing checkout into its parent repository.
        # Never stage the parent's files on behalf of a ticket.
        top = self._git_out(["rev-parse", "--show-toplevel"], target_dir)
        if not top or Path(top).resolve() != target_dir.resolve():
            raise RuntimeError(f"Ticket {ticket_id}: expected a Git worktree root at {target_dir}")
        exclude_ledger = exclude_ledger and self._ledger_versioned(target_dir)

        # 1. Stage product changes. Drop harness scratch before the ignore check so a
        # force-added ``.tmp`` file cannot block the product commit, and again after
        # add in case a directory pathspec swept it back in.
        self._drop_delivery_scratch(target_dir)
        self._check_ignored_staged_additions(target_dir)
        if paths:
            stageable = ticket_workspace.without_delivery_scratch(str(p) for p in paths)
            if exclude_ledger:
                stageable = ticket_workspace.without_ledger_projection(stageable)
            _stage_ticket_paths(stageable, target_dir, update=False)
        else:
            changed = ticket_workspace.without_delivery_scratch(self.changed_paths(target_dir))
            if exclude_ledger:
                changed = ticket_workspace.without_ledger_projection(changed)
            _stage_ticket_paths(changed, target_dir, update=True)
        self._drop_delivery_scratch(target_dir)
        if exclude_ledger:
            _run_git(["reset", "-q", "--", _LEDGER_RELATIVE], cwd=target_dir)

        # 2. Check if anything is staged
        staged_check = _run_git(["diff", "--cached", "--quiet"], cwd=target_dir)
        if staged_check.returncode == 0:
            logger.info("No staged changes to commit for ticket %s.", ticket_id)
            return self.get_current_sha(cwd=target_dir)
        if staged_check.returncode != 1:
            raise RuntimeError(f"Cannot inspect staged changes: {staged_check.stderr.strip()}")

        self._check_staged_state_files(target_dir)
        self._check_ignored_staged_additions(target_dir)
        self._check_staged_secrets(target_dir)

        # 3. Format message
        clean_title = title.strip().replace("\n", " ")
        if custom_message:
            commit_msg = custom_message
        else:
            if kind == "registry":
                subject = _registry_title(clean_title)
            elif kind == "queue":
                subject = f"chore(backlog): registrar {ticket_id} - {clean_title}"
            else:
                subject = f"feat({scope}): {clean_title} [{ticket_id}]"
            commit_msg = (
                f"{subject}\n\n"
                f"DarkFac-Ticket: {ticket_id}\n"
                f"DarkFac-Autonomy: zero-human-touch\n"
            )

        if kind == "implementation":
            from core.harness import docs_sync

            try:
                trailer = docs_sync.internal_only_trailer(target_dir, commit_msg)
            except Exception as exc:  # o trailer e conveniencia: sem ele a entrega segue
                logger.warning("Docs-Unchanged automatico ignorado para %s: %s", ticket_id, exc)
                trailer = ""
            if trailer:
                commit_msg = f"{commit_msg.rstrip()}\n\n{trailer}\n"

        # 4. Commit
        res = _run_git([*_fallback_identity_args(target_dir), "commit", "-m", commit_msg], cwd=target_dir)
        if res.returncode != 0:
            logger.error("Git commit failed: %s", res.stderr)
            raise RuntimeError(f"Git commit failed: {res.stderr.strip()}")

        new_sha = self.get_current_sha(cwd=target_dir)
        logger.info("Committed ticket %s at %s", ticket_id, new_sha[:8])
        return new_sha

    def sync_environment(
        self,
        remote: str = "origin",
        branch: str = "main",
        cwd: Optional[Path] = None,
        allow_push: bool = True,
    ) -> GitSyncResult:
        """Synchronize the local branch with remote repository.

        Handles fetch, fast-forward when remote is ahead, and push when local is ahead.
        """
        target_dir = cwd or self.root

        # 1. Fetch remote tracking
        fetch_res = _run_git(["fetch", remote, branch], cwd=target_dir)
        if fetch_res.returncode != 0:
            logger.warning("Git fetch %s %s returned code %s: %s", remote, branch, fetch_res.returncode, fetch_res.stderr)
            # Fetch may fail if remote is not configured or network down
            return GitSyncResult(
                ok=False,
                action="error",
                message=f"Git fetch failed: {fetch_res.stderr.strip()}",
            )

        local_sha = self.get_current_sha(cwd=target_dir)
        remote_ref = f"{remote}/{branch}"
        remote_sha_res = _run_git(["rev-parse", remote_ref], cwd=target_dir)
        if remote_sha_res.returncode != 0:
            return GitSyncResult(
                ok=False,
                action="error",
                local_sha=local_sha,
                message=f"Cannot resolve remote ref {remote_ref}: {remote_sha_res.stderr.strip()}",
            )
        remote_sha = remote_sha_res.stdout.strip()

        # 2. Check if already identical
        if local_sha == remote_sha:
            return GitSyncResult(
                ok=True,
                action="up_to_date",
                local_sha=local_sha,
                remote_sha=remote_sha,
                message="Local branch is perfectly aligned with remote.",
            )

        # 3. Check if remote is ahead of local (fast-forward candidate)
        ancestor_check = _run_git(["merge-base", "--is-ancestor", local_sha, remote_sha], cwd=target_dir)
        if ancestor_check.returncode == 0:
            merge_res = _run_git(["merge", "--ff-only", remote_ref], cwd=target_dir)
            if merge_res.returncode == 0:
                new_local = self.get_current_sha(cwd=target_dir)
                return GitSyncResult(
                    ok=True,
                    action="merged_fast_forward",
                    local_sha=new_local,
                    remote_sha=remote_sha,
                    message="Fast-forwarded local branch to remote tip.",
                )
            return GitSyncResult(
                ok=False,
                action="error",
                local_sha=local_sha,
                remote_sha=remote_sha,
                message=f"Fast-forward merge failed: {merge_res.stderr.strip()}",
            )

        # 4. Check if local is ahead of remote (push candidate)
        local_ahead_check = _run_git(["merge-base", "--is-ancestor", remote_sha, local_sha], cwd=target_dir)
        if local_ahead_check.returncode == 0:
            if not allow_push:
                return GitSyncResult(
                    ok=True,
                    action="local_ahead_push_skipped",
                    local_sha=local_sha,
                    remote_sha=remote_sha,
                    message="Local is ahead of remote; push skipped as requested.",
                )

            push_res = _run_git(["push", remote, branch], cwd=target_dir)
            if push_res.returncode == 0:
                return GitSyncResult(
                    ok=True,
                    action="pushed",
                    local_sha=local_sha,
                    remote_sha=local_sha,
                    message="Successfully pushed local commits to remote.",
                )
            return GitSyncResult(
                ok=False,
                action="error",
                local_sha=local_sha,
                remote_sha=remote_sha,
                message=f"Git push failed: {push_res.stderr.strip()}",
            )

        # 5. Diverged branches
        return GitSyncResult(
            ok=False,
            action="diverged",
            local_sha=local_sha,
            remote_sha=remote_sha,
            message="Local and remote branches have diverged; automatic non-linear reconciliation required.",
        )

    # ------------------------------------------------------------------
    # Branch delivery (commit -> push -> PR -> merge -> cleanup)
    # ------------------------------------------------------------------

    def _git_out(self, args: Sequence[str], cwd: Path) -> str:
        res = _run_git(args, cwd=cwd)
        return res.stdout.strip() if res.returncode == 0 else ""

    def _current_branch(self, cwd: Path) -> str:
        return self._git_out(["rev-parse", "--abbrev-ref", "HEAD"], cwd)

    def _conflict_files(self, cwd: Path) -> list[str]:
        out = self._git_out(["diff", "--name-only", "--diff-filter=U"], cwd)
        return [line for line in out.splitlines() if line.strip()]

    def _main_root(self, cwd: Path) -> tuple[Path, bool]:
        """Return (main checkout root, cwd_is_secondary_worktree)."""
        common = self._git_out(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd)
        gitdir = self._git_out(["rev-parse", "--path-format=absolute", "--git-dir"], cwd)
        if not common or not gitdir:
            return cwd, False
        common_p, gitdir_p = Path(common).resolve(), Path(gitdir).resolve()
        if common_p == gitdir_p:
            top = self._git_out(["rev-parse", "--show-toplevel"], cwd)
            return (Path(top) if top else cwd), False
        return common_p.parent, True

    def gh_ready(self, cwd: Optional[Path] = None, gh_runner: Optional[GhRunner] = None) -> bool:
        """True when origin is a GitHub remote and gh is installed and authenticated."""
        target = cwd or self.root
        runner = gh_runner or _run_gh
        url = self._git_out(["config", "--get", "remote.origin.url"], target)
        if "github.com" not in url:
            return False
        return runner(["auth", "status"], target).returncode == 0

    def _resolve_known_conflicts(self, cwd: Path, remote_ref: str, files: Sequence[str]) -> tuple[bool, str]:
        """Resolve conflicts limited to the demands ledger and/or owner_actions.json (USR-312)."""
        known = {_LEDGER_RELATIVE, OWNER_ACTIONS_RELATIVE}
        if not files or not set(files) <= known:
            return False, "conflict outside the auto-resolvable files"
        if _LEDGER_RELATIVE in files:
            resolved, msg = self._resolve_ledger_conflict(cwd, remote_ref, commit=OWNER_ACTIONS_RELATIVE not in files)
            if not resolved:
                return False, msg
        if OWNER_ACTIONS_RELATIVE in files:
            resolved, msg = self._resolve_owner_actions_conflict(cwd, remote_ref)
            if not resolved:
                return False, msg
        return True, "merged"

    def _resolve_owner_actions_conflict(self, cwd: Path, remote_ref: str) -> tuple[bool, str]:
        """3-way merge of owner_actions.json by id, then renumber id collisions and commit (USR-312)."""
        target = cwd / OWNER_ACTIONS_RELATIVE
        mb = self._git_out(["merge-base", "HEAD", remote_ref], cwd)
        base_raw = ""
        if mb:
            res_base = safe_show(mb, OWNER_ACTIONS_RELATIVE, cwd=cwd)
            if res_base.returncode == 0:
                base_raw = res_base.stdout
        res_ours = safe_show("HEAD", OWNER_ACTIONS_RELATIVE, cwd=cwd)
        res_theirs = safe_show(remote_ref, OWNER_ACTIONS_RELATIVE, cwd=cwd)
        if res_ours.returncode != 0 or res_theirs.returncode != 0:
            return False, "failed to read owner_actions.json revisions for 3-way merge"
        ok, merged_text, err = merge_owner_actions_3way(base_raw, res_ours.stdout, res_theirs.stdout)
        if not ok:
            return False, err or "owner_actions.json 3-way merge failed"
        target.write_text(merged_text, encoding="utf-8")
        changes = renumber_duplicate_owner_actions(cwd, remote_ref=remote_ref)
        if changes:
            logger.info("owner_actions: colisao de id resolvida no merge: %s", "; ".join(changes))
        add_res = _run_git(["add", OWNER_ACTIONS_RELATIVE], cwd=cwd)
        if add_res.returncode != 0:
            return False, f"git add {OWNER_ACTIONS_RELATIVE} failed: {add_res.stderr.strip()}"
        commit_res = _run_git(["commit", "--no-edit"], cwd=cwd)
        if commit_res.returncode != 0:
            return False, f"git commit --no-edit failed: {commit_res.stderr.strip()}"
        return True, "merged"

    def _resolve_ledger_conflict(self, cwd: Path, remote_ref: str, *, commit: bool = True) -> tuple[bool, str]:
        """Attempt a 3-way line/ticket merge of .factory/demands/demands.json (USR-112)."""
        ledger_path = cwd / _LEDGER_RELATIVE
        if not ledger_path.is_file():
            return False, "ledger file not found"
        mb = self._git_out(["merge-base", "HEAD", remote_ref], cwd)
        base_raw = ""
        if mb:
            res_base = safe_show(mb, _LEDGER_RELATIVE, cwd=cwd)
            if res_base.returncode == 0:
                base_raw = res_base.stdout
        res_ours = safe_show("HEAD", _LEDGER_RELATIVE, cwd=cwd)
        res_theirs = safe_show(remote_ref, _LEDGER_RELATIVE, cwd=cwd)
        if res_ours.returncode != 0 or res_theirs.returncode != 0:
            return False, "failed to read demands.json revisions for 3-way merge"

        ok, merged_text, err = merge_demands_3way(base_raw, res_ours.stdout, res_theirs.stdout)
        if not ok:
            return False, err or "demands.json 3-way merge failed"

        ledger_path.write_text(merged_text, encoding="utf-8")
        add_res = _run_git(["add", _LEDGER_RELATIVE], cwd=cwd)
        if add_res.returncode != 0:
            return False, f"git add {_LEDGER_RELATIVE} failed: {add_res.stderr.strip()}"
        if not commit:
            return True, "staged"
        commit_res = _run_git(["commit", "--no-edit"], cwd=cwd)
        if commit_res.returncode != 0:
            return False, f"git commit --no-edit failed: {commit_res.stderr.strip()}"
        return True, "merged"

    def _sync_with_base(
        self, base: str, cwd: Path, *, preserve_commits: bool = False
    ) -> tuple[bool, list[str], str]:
        """Bring HEAD up to date with origin/base. Returns (ok, conflict_files, message)."""
        remote_ref = f"origin/{base}"
        if _run_git(["rev-parse", "--verify", remote_ref], cwd=cwd).returncode != 0:
            if _run_git(["rev-parse", "--verify", base], cwd=cwd).returncode == 0:
                remote_ref = base
        if _run_git(["merge-base", "--is-ancestor", remote_ref, "HEAD"], cwd=cwd).returncode == 0:
            return True, [], "up to date"
        if preserve_commits:
            # A rebase would rewrite the implementation SHA already recorded in the ledger.
            merge = _run_git(["merge", "--no-edit", remote_ref], cwd=cwd)
            if merge.returncode == 0:
                return True, [], "merged"
            files = self._conflict_files(cwd)
            if files and set(files) <= {_LEDGER_RELATIVE, OWNER_ACTIONS_RELATIVE}:
                resolved, msg = self._resolve_known_conflicts(cwd, remote_ref, files)
                if resolved:
                    return True, [], "merged"
                _run_git(["merge", "--abort"], cwd=cwd)
                return False, files, msg
            _run_git(["merge", "--abort"], cwd=cwd)
            return False, files, (merge.stderr or merge.stdout).strip()
        rebase = _run_git(["rebase", remote_ref], cwd=cwd)
        if rebase.returncode == 0:
            return True, [], "rebased"
        files = self._conflict_files(cwd)
        _run_git(["rebase", "--abort"], cwd=cwd)
        merge = _run_git(["merge", "--no-edit", remote_ref], cwd=cwd)
        if merge.returncode == 0:
            return True, [], "merged"
        files = self._conflict_files(cwd) or files
        if files and set(files) <= {_LEDGER_RELATIVE, OWNER_ACTIONS_RELATIVE}:
            resolved, msg = self._resolve_known_conflicts(cwd, remote_ref, files)
            if resolved:
                return True, [], "merged"
            _run_git(["merge", "--abort"], cwd=cwd)
            return False, files, msg
        _run_git(["merge", "--abort"], cwd=cwd)
        return False, files, (merge.stderr or merge.stdout).strip()

    def _repair_owner_action_duplicates(self, ticket_id: str, cwd: Path, remote_ref: str) -> list[str]:
        """Renumber any OA-NNN this branch collided on with ``remote_ref`` (USR-255).

        Runs right after the sync, before the branch is pushed and gated: a rebase/merge can leave
        the same id twice in ``owner_actions.json`` without a textual conflict (two branches each
        picked the next free number before either saw the other's commit). Left alone, the official
        gate fails with "item OA-NNN duplicado ignorado" well after the sync already succeeded.
        """
        try:
            changes = renumber_duplicate_owner_actions(cwd, remote_ref=remote_ref)
        except Exception:  # pragma: no cover - a repair attempt must never block delivery
            logger.exception("owner_actions: dedupe apos sync falhou para %s", ticket_id)
            return []
        if not changes:
            return []
        logger.info("owner_actions: renumerado apos sync com %s para %s: %s", remote_ref, ticket_id, "; ".join(changes))
        message = (
            f"fix(owner-actions): renumera OA duplicado apos sync com {remote_ref} [{ticket_id}]\n\n"
            + "\n".join(changes)
            + f"\n\nDarkFac-Ticket: {ticket_id}\nDarkFac-Autonomy: zero-human-touch\n"
        )
        try:
            self.commit_ticket(
                ticket_id, "renumera OA duplicado apos sync", cwd=cwd,
                paths=[OWNER_ACTIONS_RELATIVE], custom_message=message,
            )
        except Exception:  # pragma: no cover - the file fix stands even if this commit fails
            logger.exception("owner_actions: commit da renumeracao falhou para %s", ticket_id)
        return changes

    def _ledger_collision(self, cwd: Path, remote_ref: str) -> str:
        """Reject conflicting ticket identities before Git can resolve ledger rows."""
        candidate = cwd / _LEDGER_RELATIVE
        if not candidate.is_file():
            return ""
        shown = safe_show(remote_ref, _LEDGER_RELATIVE, cwd=cwd)
        if shown.returncode != 0:
            return ""
        collisions = title_collisions(shown.stdout, candidate.read_text(encoding="utf-8"))
        if not collisions:
            return ""
        return "demands.json ticket ID collision; merge blocked: " + "; ".join(collisions)

    def _find_open_pr(self, branch: str, cwd: Path, runner: GhRunner) -> Optional[tuple[int, str]]:
        res = runner(["pr", "list", "--head", branch, "--state", "open", "--json", "number,url"], cwd)
        if res.returncode != 0:
            return None
        try:
            items = json.loads(res.stdout or "[]")
        except json.JSONDecodeError:
            return None
        if items:
            return int(items[0]["number"]), str(items[0]["url"])
        return None

    def _find_open_queue_duplicate(
        self, pr_title: str, branch: str, cwd: Path, runner: GhRunner
    ) -> Optional[tuple[int, str, str]]:
        """Open ``queue`` PR with exactly ``pr_title`` on a branch other than ``branch`` (USR-307).

        Returns ``(number, url, head_branch)`` of the oldest match, or ``None`` (also when ``gh``
        fails: dedupe is best effort and must never block a registration).
        """
        try:
            res = runner(
                ["pr", "list", "--label", "queue", "--state", "open", "--limit", "100",
                 "--json", "number,url,title,headRefName"],
                cwd,
            )
            if res.returncode != 0:
                return None
            rows = json.loads(res.stdout or "[]")
            matches = [
                r for r in rows
                if isinstance(r, dict) and r.get("title") == pr_title and r.get("headRefName")
                and r.get("headRefName") != branch
            ]
        except Exception as exc:  # noqa: BLE001
            logger.warning("queue duplicate lookup failed: %s", exc)
            return None
        if not matches:
            return None
        first = min(matches, key=lambda r: int(r["number"]))
        return int(first["number"]), str(first["url"]), str(first["headRefName"])

    def _pr_state(self, number: int, cwd: Path, runner: GhRunner) -> tuple[str, Optional[str]]:
        res = runner(["pr", "view", str(number), "--json", "state,mergeCommit"], cwd)
        if res.returncode != 0:
            return "", None
        try:
            data = json.loads(res.stdout or "{}")
        except json.JSONDecodeError:
            return "", None
        merge_commit = data.get("mergeCommit") or {}
        oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
        return str(data.get("state", "")), oid

    def _pr_is_draft(self, number: int, cwd: Path, runner: GhRunner) -> tuple[Optional[bool], str]:
        """Read the PR draft state before merging; errors must fail closed."""
        res = runner(["pr", "view", str(number), "--json", "isDraft"], cwd)
        if res.returncode != 0:
            detail = sanitize((res.stderr or res.stdout).strip()) or "command failed"
            return None, f"gh pr view failed while checking draft state: {detail}"
        try:
            data = json.loads(res.stdout or "{}")
        except json.JSONDecodeError:
            return None, "gh pr view returned invalid JSON while checking draft state"
        is_draft = data.get("isDraft") if isinstance(data, dict) else None
        if not isinstance(is_draft, bool):
            return None, "gh pr view did not return a valid isDraft value"
        return is_draft, ""

    def _changed_files(self, base: str, cwd: Path) -> list[str]:
        """Files the branch changes relative to its merge base with origin/base.

        ``--no-renames`` lists both sides of a rename so a file moved into the
        ledger directories cannot hide the path it left.
        """
        res = _run_git(["diff", "--name-only", "--no-renames", f"origin/{base}...HEAD"], cwd=cwd)
        if res.returncode != 0:
            return []
        return [line for line in res.stdout.splitlines() if line.strip()]

    def _record_completion(
        self, ticket_id: str, title: str, cwd: Path, custom_message: str | None = None,
        project_id: Optional[str] = None,
    ) -> str:
        """Commit implementation and record its candidate SHA without closing the ticket.

        The canonical row is the worktree ledger or, when that id is missing, the
        durable queue (USR-424). A missing ledger file with no queue row keeps the
        standalone-repo path: commit the tree and do not invent a ticket.

        The delivery commit never carries ``demands.json`` (USR-577): the candidate
        evidence lives in the control store and the worktree ledger goes back to HEAD,
        so a merge or rebase over origin/main cannot conflict on the ledger.
        """
        ledger = cwd / _LEDGER_RELATIVE
        is_explicit_external = project_id is not None and project_id != "darkfac"
        queued = None if is_explicit_external else _durable_queue_ticket(ticket_id)
        is_queued_external = queued is not None and queued.project_id != "darkfac"
        if is_explicit_external or is_queued_external:
            ext_project = project_id if is_explicit_external else (queued.project_id if queued else "external")
            ledger_dirty = _run_git(["status", "--porcelain", "--", _LEDGER_RELATIVE], cwd=cwd)
            if ledger_dirty.returncode != 0 or (ledger_dirty.stdout or "").strip():
                raise RuntimeError(
                    f"External project {ext_project} has dirty or untracked {_LEDGER_RELATIVE}; refusing to commit."
                )
            if self.is_dirty(cwd):
                self.commit_ticket(ticket_id, title, cwd=cwd, custom_message=custom_message)
            return self.get_current_sha(cwd)
        if not ledger.is_file() and queued is None:
            if self.is_dirty(cwd):
                self.commit_ticket(ticket_id, title, cwd=cwd, custom_message=custom_message, exclude_ledger=True)
            return self.get_current_sha(cwd)
        store = DemandsStore(ledger)
        ticket = store.resolve_for_delivery(ticket_id)
        if ticket is None:
            raise TicketAbsentError(ticket_id)
        evidence = ticket.delivery_evidence or ""
        has_merge_proof = bool(re.match(r"^[0-9a-fA-F]{40}:merged(?=[:\n]|$)", evidence))
        has_live_proof = any(marker in evidence for marker in ("live_converged", "live_verified"))
        if ticket.status == DeliveryStatus.COMPLETED and has_merge_proof and (
            not ticket.is_live_deploy or has_live_proof
        ):
            if self.is_dirty(cwd):
                self.commit_ticket(ticket_id, title, cwd=cwd, custom_message=custom_message, exclude_ledger=True)
            self.settle_ledger_projection(ticket, cwd)
            return self.get_current_sha(cwd)
        if self.is_dirty(cwd):
            self.commit_ticket(ticket_id, title, cwd=cwd, custom_message=custom_message, exclude_ledger=True)
        implementation_sha = self.get_current_sha(cwd)
        if ticket.status == DeliveryStatus.COMPLETED:
            # A legacy terminal row without merge/deploy proof is not canonical completion.
            ticket.status = DeliveryStatus.PLANNED
        ticket.delivery_evidence = f"candidate:{implementation_sha}"
        ticket.updated_at = datetime.now(timezone.utc)
        store.save_ticket(ticket)
        if not self._ledger_versioned(cwd):
            return self.commit_ticket(ticket_id, title, cwd=cwd, custom_message=custom_message) or implementation_sha
        self.settle_ledger_projection(ticket, cwd)
        return implementation_sha

    def _ledger_versioned(self, cwd: Path) -> bool:
        """True when the ledger was already in HEAD before this manager committed anything in ``cwd``.

        A "no" is remembered: the standalone delivery commits the ledger itself, and a later call
        must not mistake that commit for a versioned ledger and revert the candidate evidence.
        """
        key = cwd.resolve()
        if key in self._standalone_ledgers:
            return False
        if _run_git(["cat-file", "-e", f"HEAD:{_LEDGER_RELATIVE}"], cwd=cwd).returncode == 0:
            return True
        self._standalone_ledgers.add(key)
        return False

    def settle_ledger_projection(self, ticket: UserTicket, cwd: Path) -> None:
        """Move the ticket row to the control store and return a tracked ledger to HEAD (USR-577).

        The row is always upserted before the file is discarded. Among the file row, ``ticket``
        and the stored row, a terminal one wins, then one with evidence, then the newest.

        A ledger absent from HEAD (a standalone repository with no versioned ledger) is left
        alone and still ships with its delivery commit. When the control store cannot take the row the file is kept
        modified rather than losing the evidence.
        """
        if not self._ledger_versioned(cwd):
            return
        from core.demands import queue_store

        try:
            rows = [
                row for row in (
                    DemandsStore(cwd / _LEDGER_RELATIVE)._file_ticket(ticket.id),
                    ticket,
                    queue_store.get_ticket(ticket.id),
                ) if row is not None
            ]
            queue_store.register_ticket(max(rows, key=lambda row: (
                queue_store.is_terminal_ticket(row), bool((row.delivery_evidence or "").strip()), row.updated_at,
            )))
        except Exception as exc:  # noqa: BLE001 - keep the file projection instead of losing the row
            logger.warning("Control store did not take %s; ledger projection kept in %s: %s", ticket.id, cwd, exc)
            return
        restored = _run_git(["checkout", "HEAD", "--", _LEDGER_RELATIVE], cwd=cwd)
        if restored.returncode != 0:
            logger.warning("Could not restore the ledger projection in %s: %s", cwd, restored.stderr.strip())

    def _ci_gate(
        self, number: int, pr_url: str, branch: str, base: str, cwd: Path, runner: GhRunner,
        kind: Literal["queue", "implementation", "registry"] = "implementation",
    ) -> tuple[Optional[DeliveryReport], str]:
        """Decide whether the PR may be merged (USR-85).

        Returns ``(blocking_report, note)``. ``blocking_report`` is ``None`` when
        the merge may proceed; ``note`` is the ``ci_gate=...`` marker for the
        final message. Ledger-only implementation PRs are rejected. Ledger-only
        queue PRs are gated like any other PR: the repository ruleset on the base
        branch requires status checks, so merging before they settle is refused.
        """
        changed = self._changed_files(base, cwd)
        if kind == "implementation" and is_ledger_only(changed):
            return DeliveryReport(
                ok=False, action="no_changes", pr_url=pr_url, branch=branch,
                message="Implementation PR changes only the ledger; merge withheld.",
            ), "ci_gate=rejected_ledger_only"
        if kind == "queue" and is_ledger_only(changed):
            logger.info("PR #%s touches only ledger/roadmap files; waiting for required checks", number)
        self._phase("ci", "running", f"aguardando checks obrigatorios do PR #{number}")
        verdict = ensure_green(
            number,
            cwd,
            runner,
            timeout_s=self.ci_timeout_s,
            poll_s=self.ci_poll_s,
            sleep_fn=self.ci_sleep_fn,
            clock_fn=self.ci_clock_fn,
            base_branch=base,
            require_no_workflows=True,
            required_check=self.required_ci_check,
        )
        note = f"ci_gate={verdict.status}"
        if verdict.passed:
            self._phase("ci", "succeeded", note)
            return None, note
        blocked = self._blocked_report(verdict, pr_url, branch, base)
        self._phase("ci", "failed", blocked.message, verdict.status)
        return blocked, note

    @staticmethod
    def _blocked_report(verdict: CiVerdict, pr_url: str, branch: str, base: str) -> DeliveryReport:
        """Build the no-merge report for a pending_timeout/failed verdict."""
        if verdict.status == "pending_timeout":
            waiting = ", ".join(verdict.pending_checks) or "no result"
            return DeliveryReport(
                ok=False,
                action="ci_pending",
                pr_url=pr_url,
                branch=branch,
                message=(
                    f"CI still pending after {verdict.waited_s:.0f}s ({waiting}; {verdict.detail}); "
                    "merge withheld, PR and branch left open. ci_gate=pending_timeout"
                ),
            )
        checks = ", ".join(verdict.failed_checks)
        if verdict.base_red:
            headline = f"CI failed on {checks}; the same checks are already red on {base} (pre-existing failure)"
        else:
            headline = f"CI failed on {checks}"
        message = f"{headline}; merge withheld, PR and branch left open. ci_gate=failed"
        if verdict.log_tail:
            message += f"\n--- failed job log tail ---\n{verdict.log_tail}"
        return DeliveryReport(
            ok=False,
            action="base_red" if verdict.base_red else "ci_failed",
            pr_url=pr_url,
            branch=branch,
            message=message,
        )

    def deliver_branch(
        self,
        ticket_id: str,
        title: str,
        cwd: Optional[Path] = None,
        base: str = "main",
        gh_runner: Optional[GhRunner] = None,
        merge: bool = True,
        kind: Literal["queue", "implementation", "registry"] = "implementation",
        *,
        supervise_queue: bool = True,
        project_id: str = "darkfac",
    ) -> DeliveryReport:
        """Commit, push, open PR, merge (squash) and clean up a ticket branch.

        With merge=False (commercial acceptance required) the PR is opened but
        neither merged nor cleaned up. ``supervise_queue=False`` skips the stuck-PR watchdog and
        alert below: :mod:`core.git.queue_registration` sets it when this delivery IS the stuck-PR
        alert's own commit, so landing it never recurses into supervising itself (USR-246).
        """
        target = cwd or self.root
        runner = gh_runner or _run_gh
        try:  # USR-174: per-project data policy gates every delivery (fail-closed, structured)
            from core.enterprise.enforcement import DELIVERY_PROVIDER, DataPolicyError, enforce_data_policy

            enforce_data_policy(project_id, "delivery", provider=DELIVERY_PROVIDER)
        except DataPolicyError as exc:
            logger.error("deliver_branch refused by data policy: %s", exc)
            return DeliveryReport(ok=False, action="error", message=f"Delivery refused by data policy: {exc}")
        if kind == "queue" and merge and supervise_queue:
            # USR-238: every registration also reports queue PRs that stayed open too long.
            queue_registration.check_stalled_queue_prs(target, runner, manager_factory=self._child_manager)
        try:
            if kind not in ("queue", "implementation", "registry"):
                raise ValueError(f"Unknown delivery kind: {kind}")
            report = self._deliver(ticket_id, title, target, base, runner, merge, kind, project_id=project_id)
        except Exception as exc:  # fail-closed report instead of crashing the pipeline
            logger.exception("deliver_branch failed for %s", ticket_id)
            report = DeliveryReport(ok=False, action="error", message=str(exc))
        if kind == "queue" and not report.ok and report.pr_url and supervise_queue:
            queue_registration.alert_queue_pr_stuck(
                ticket_id, report.pr_url, report.message, cwd=target, gh_runner=runner,
                manager_factory=self._child_manager,
            )
        self._close_open_phase(report)
        return report

    def _prepare_delivery(
        self, ticket_id: str, title: str, cwd: Path, base: str,
        kind: Literal["queue", "implementation", "registry"],
        project_id: Optional[str] = None,
    ) -> tuple[Optional[DeliveryReport], str]:
        """Apply delivery-kind validation and ensure work is on a ticket branch."""
        # (a) commit if dirty
        if kind == "registry":
            changed = set(self._changed_files(base, cwd)) | set(self.changed_paths(cwd))
            outside = registry_disallowed(changed)
            if outside:
                return DeliveryReport(
                    ok=False, action="error",
                    message=f"Registry delivery refused: files outside the model allowlist: {', '.join(outside[:5])}",
                ), ""
            if not changed:
                return DeliveryReport(ok=False, action="no_changes", message="Registry delivery has no changes."), ""
            if self.is_dirty(cwd=cwd):  # never touches the demands ledger: no ticket is completed
                self.commit_ticket(ticket_id, title, cwd=cwd, kind="registry")
        elif kind == "implementation":
            changed = set(self._changed_files(base, cwd)) | set(self.changed_paths(cwd))
            if is_ledger_only(list(changed)):
                return DeliveryReport(ok=False, action="no_changes", message="Implementation changes only the ledger."), ""
            self._record_completion(ticket_id, title, cwd, project_id=project_id)
        else:
            changed = set(self._changed_files(base, cwd)) | set(self.changed_paths(cwd))
            if not is_ledger_only(list(changed)):
                return DeliveryReport(ok=False, action="error", message="Queue registration must change only ledger files."), ""
            if self.is_dirty(cwd=cwd):
                self.commit_ticket(ticket_id, title, cwd=cwd, kind="queue")

        # (b) never work on base directly
        branch = self._current_branch(cwd)
        if branch in ("", "HEAD", base):
            branch = f"ticket/{ticket_id.lower()}"
            co = _run_git(["checkout", "-B", branch], cwd=cwd)
            if co.returncode != 0:
                return DeliveryReport(ok=False, action="error", message=f"checkout failed: {co.stderr.strip()}"), ""
        return None, branch

    def _synchronize_delivery(
        self, ticket_id: str, cwd: Path, base: str, branch: str,
        kind: Literal["queue", "implementation", "registry"], merge: bool,
    ) -> Optional[DeliveryReport]:
        """Fetch and synchronize the ticket branch, enforcing its delivery contract."""
        # (c) fetch + sync with base
        fetch = _run_git(["fetch", "origin"], cwd=cwd)
        if fetch.returncode != 0:
            return DeliveryReport(
                ok=False, action="error", branch=branch, message=f"fetch failed: {fetch.stderr.strip()}"
            )
        remote_ref = f"origin/{base}"
        collision = self._ledger_collision(cwd, remote_ref)
        if collision:
            return DeliveryReport(ok=False, action="conflict", branch=branch, message=collision)
        # Local base is only realigned when fully contained in the branch (nothing is lost).
        if _run_git(["merge-base", "--is-ancestor", base, "HEAD"], cwd=cwd).returncode == 0:
            _run_git(["branch", "-f", base, remote_ref], cwd=cwd)

        ok, files, msg = self._sync_with_base(base, cwd, preserve_commits=kind != "queue")
        if not ok:
            return DeliveryReport(
                ok=False,
                action="conflict",
                branch=branch,
                conflict_files=files,
                message=f"Conflict with {remote_ref}: {', '.join(files) or msg}",
            )
        if kind == "implementation":
            # Queue PRs only ever touch the ledger (enforced below); the OA backlog collision this
            # guards against is only introduced by implementation branches (USR-255).
            self._repair_owner_action_duplicates(ticket_id, cwd, remote_ref)

        ahead = self._git_out(["rev-list", "--count", f"{remote_ref}..HEAD"], cwd)
        if ahead == "0":
            cleaned = False
            worktree_cleanup_attempted = False
            if merge:
                cleaned, worktree_cleanup_attempted = self._cleanup(branch, base, cwd)
            return DeliveryReport(
                ok=True, action="no_changes", branch=branch, cleaned=cleaned,
                worktree_cleanup_attempted=worktree_cleanup_attempted,
                message="Branch has no commits beyond base.",
            )
        if kind == "implementation" and is_ledger_only(self._changed_files(base, cwd)):
            return DeliveryReport(ok=False, action="no_changes", branch=branch, message="Implementation changes only the ledger.")
        if kind == "queue" and not is_ledger_only(self._changed_files(base, cwd)):
            return DeliveryReport(ok=False, action="error", branch=branch, message="Queue PR changes non-ledger files.")
        if kind == "registry":
            outside = registry_disallowed(self._changed_files(base, cwd))
            if outside:
                return DeliveryReport(
                    ok=False, action="error", branch=branch,
                    message=f"Registry PR changes files outside the model allowlist: {', '.join(outside[:5])}",
                )

        return None

    def _open_delivery_pr(
        self, ticket_id: str, title: str, cwd: Path, base: str, branch: str,
        runner: GhRunner, kind: Literal["queue", "implementation", "registry"],
    ) -> tuple[Optional[DeliveryReport], str, int, str]:
        """Push the branch and create or update its PR, returning PR identity."""

        # (d) push. USR-307: a queue registration is identified by its PR title (ticket + title). When
        # an open queue PR with the same identity already exists on ANOTHER branch (replay of the same
        # operation, e.g. a second oa-queue-watchdog sweep), its head is updated in place instead of
        # opening a parallel chain of PRs.
        remote_branch = branch
        duplicate: Optional[tuple[int, str, str]] = None
        if kind == "queue":
            duplicate = self._find_open_queue_duplicate(
                f"chore(backlog): registrar {ticket_id} - {title.strip()}", branch, cwd, runner
            )
        self._phase("pr", "running", "push da branch e abertura do PR")
        if duplicate:
            remote_branch = duplicate[2]
            push = _run_git(["push", "--force", "origin", f"HEAD:refs/heads/{remote_branch}"], cwd=cwd, timeout_s=180.0)
        else:
            push = _run_git(["push", "--force-with-lease", "-u", "origin", branch], cwd=cwd, timeout_s=180.0)
        if push.returncode != 0:
            return DeliveryReport(
                ok=False, action="error", branch=branch, message=f"push failed: {push.stderr.strip()}"
            ), remote_branch, 0, ""

        # (e) PR (reuse existing)
        existing = (duplicate[:2] if duplicate else None) or self._find_open_pr(branch, cwd, runner)
        if existing:
            number, pr_url = existing
        else:
            body = f"{'Registro de fila' if kind == 'queue' else 'Entrega autonoma'} do ticket {ticket_id}.\n\nDarkFac-Ticket: {ticket_id}"
            if kind == "registry":
                body = "Atualizacao autonoma do registro de modelos (sem ticket a concluir).\n\nDarkFac-Autonomy: zero-human-touch"
            pr_title = _delivery_pr_title(kind, ticket_id, title)
            pr = runner(
                [
                    "pr", "create", "--base", base, "--head", branch,
                    "--title", pr_title, "--body", body,
                ],
                cwd,
            )
            if pr.returncode != 0:
                return DeliveryReport(
                    ok=False, action="error", branch=branch, message=f"gh pr create failed: {pr.stderr.strip()}"
                ), remote_branch, 0, ""
            pr_url = pr.stdout.strip().splitlines()[-1] if pr.stdout.strip() else ""
            m = re.search(r"/pull/(\d+)", pr_url)
            if not m:
                return DeliveryReport(
                    ok=False, action="error", branch=branch, pr_url=pr_url, message="cannot parse PR number"
                ), remote_branch, 0, pr_url
            number = int(m.group(1))

        pr_title = _delivery_pr_title(kind, ticket_id, title)
        title_update = runner(["pr", "edit", str(number), "--title", pr_title], cwd)
        if title_update.returncode != 0:
            return (
                DeliveryReport(
                    ok=False, action="error", pr_url=pr_url, branch=branch,
                    message=f"Could not set {kind} PR title: {title_update.stderr.strip()}",
                ),
                remote_branch, number, pr_url,
            )
        label = runner(["pr", "edit", str(number), "--add-label", kind], cwd)
        if label.returncode != 0:
            color = {"queue": "D4C5F9", "registry": "FBCA04"}.get(kind, "0E8A16")
            description = {"queue": "Ticket registered in backlog", "registry": "Model registry update"}.get(
                kind, "Ticket implementation")
            created = runner(["label", "create", kind, "--color", color,
                              "--description", description, "--force"], cwd)
            if created.returncode != 0:
                return (
                    DeliveryReport(
                        ok=False, action="error", pr_url=pr_url, branch=branch,
                        message=f"Could not create {kind} label: {created.stderr.strip()}",
                    ),
                    remote_branch, number, pr_url,
                )
            label = runner(["pr", "edit", str(number), "--add-label", kind], cwd)
            if label.returncode != 0:
                return (
                    DeliveryReport(
                        ok=False, action="error", pr_url=pr_url, branch=branch,
                        message=f"Could not label {kind} PR: {label.stderr.strip()}",
                    ),
                    remote_branch, number, pr_url,
                )

        self._phase("pr", "succeeded", pr_url)
        if kind == "implementation":
            self._register_catalog(ticket_id, title, cwd, base, pr_url)
        return None, remote_branch, number, pr_url

    def _deliver(
        self, ticket_id: str, title: str, cwd: Path, base: str, runner: GhRunner, merge: bool,
        kind: Literal["queue", "implementation", "registry"],
        project_id: Optional[str] = None,
    ) -> DeliveryReport:
        prepared, branch = self._prepare_delivery(ticket_id, title, cwd, base, kind, project_id=project_id)
        if prepared is not None:
            return prepared
        synchronized = self._synchronize_delivery(ticket_id, cwd, base, branch, kind, merge)
        if synchronized is not None:
            return synchronized
        opened, remote_branch, number, pr_url = self._open_delivery_pr(
            ticket_id, title, cwd, base, branch, runner, kind,
        )
        if opened is not None:
            return opened
        if not merge:
            return DeliveryReport(
                ok=True,
                action="awaiting_commercial_acceptance",
                pr_url=pr_url,
                branch=branch,
                message="PR opened; merge and cleanup withheld pending commercial acceptance.",
            )

        # (f) CI gate, then merge (retrying once after re-sync when not mergeable).
        # `gh pr merge` must never be reached without the gate approving the exact
        # head being merged (USR-85); the retry below re-runs the gate because the
        # re-sync pushes a new head.
        remote_ref = f"origin/{base}"
        blocked, gate_note = self._ci_gate(number, pr_url, branch, base, cwd, runner, kind)
        if blocked is not None:
            return blocked
        is_draft, draft_error = self._pr_is_draft(number, cwd, runner)
        if is_draft is None:
            return DeliveryReport(ok=False, action="error", pr_url=pr_url, branch=branch, message=draft_error)
        promotion_note = ""
        if is_draft:
            ready_res = runner(["pr", "ready", str(number)], cwd)
            if ready_res.returncode != 0:
                detail = sanitize((ready_res.stderr or ready_res.stdout).strip()) or "command failed"
                return DeliveryReport(
                    ok=False,
                    action="error",
                    pr_url=pr_url,
                    branch=branch,
                    message=f"gh pr ready failed; merge withheld: {detail}",
                )
            promotion_note = f" PR #{number} draft promoted with gh pr ready."
        merge_args = ["pr", "merge", str(number), "--squash", "--delete-branch"]
        self._phase("merge", "running", f"squash merge do PR {pr_url}")
        merge_res = runner(merge_args, cwd)
        state, merge_sha = self._pr_state(number, cwd, runner)
        if state != "MERGED" and merge_res.returncode != 0:
            err = f"{merge_res.stderr}{merge_res.stdout}".lower()
            if _POLICY_BLOCK_MARKER in err:
                # The ruleset on the base branch still lacks its required checks:
                # re-run the gate once (it waits for them) and try the merge again.
                # A branch behind the base is brought up to date first (USR-475).
                _run_git(["fetch", "origin"], cwd=cwd)
                if _run_git(["merge-base", "--is-ancestor", remote_ref, "HEAD"], cwd=cwd).returncode != 0:
                    runner(["pr", "update-branch", str(number)], cwd)
                blocked, gate_note = self._ci_gate(number, pr_url, branch, base, cwd, runner, kind)
                if blocked is not None:
                    return blocked
                merge_res = runner(merge_args, cwd)
                state, merge_sha = self._pr_state(number, cwd, runner)
                if state != "MERGED" and merge_res.returncode != 0:
                    pending = pending_check_labels(number, cwd, runner)
                    return DeliveryReport(
                        ok=False, action="merge_blocked", pr_url=pr_url, branch=branch,
                        message=(
                            "gh pr merge failed: the base branch policy still prohibits the merge after "
                            f"re-running the CI gate ({gate_note}); pending required checks: "
                            f"{', '.join(pending) or 'none reported'}; PR and branch left open. "
                            f"gh said: {(merge_res.stderr or merge_res.stdout).strip()}{promotion_note}"
                        ),
                    )
            elif _is_unmergeable(err):
                # USR-238: every re-sync pushes a new head that needs a fresh CI run, and main keeps
                # moving (most merges touch demands.json) while that run is in flight, so a single
                # retry loses the race. Re-apply onto the newest origin/main up to
                # _MERGE_RESYNC_ATTEMPTS times; the 3-way ledger merge keeps every ticket on both sides.
                for attempt in range(1, _MERGE_RESYNC_ATTEMPTS + 1):
                    _run_git(["fetch", "origin"], cwd=cwd)
                    collision = self._ledger_collision(cwd, remote_ref)
                    if collision:
                        return DeliveryReport(ok=False, action="conflict", pr_url=pr_url, branch=branch, message=collision)
                    ok, files, msg = self._sync_with_base(base, cwd, preserve_commits=kind != "queue")
                    if not ok:
                        return DeliveryReport(
                            ok=False, action="conflict", pr_url=pr_url, branch=branch, conflict_files=files,
                            message=f"Conflict on retry {attempt}: {', '.join(files) or msg}",
                        )
                    if remote_branch != branch:
                        _run_git(["push", "--force", "origin", f"HEAD:refs/heads/{remote_branch}"], cwd=cwd, timeout_s=180.0)
                    else:
                        _run_git(["push", "--force-with-lease", "origin", branch], cwd=cwd, timeout_s=180.0)
                    blocked, gate_note = self._ci_gate(number, pr_url, branch, base, cwd, runner, kind)
                    if blocked is not None:
                        return blocked
                    merge_res = runner(merge_args, cwd)
                    state, merge_sha = self._pr_state(number, cwd, runner)
                    if state == "MERGED" or merge_res.returncode == 0:
                        break
                    if not _is_unmergeable(f"{merge_res.stderr}{merge_res.stdout}".lower()):
                        break
                    logger.warning(
                        "PR #%s still unmergeable after re-sync %s/%s; main moved during CI",
                        number, attempt, _MERGE_RESYNC_ATTEMPTS,
                    )
        if state != "MERGED":
            return DeliveryReport(
                ok=False, action="error", pr_url=pr_url, branch=branch,
                message=f"gh pr merge failed: {(merge_res.stderr or merge_res.stdout).strip()}{promotion_note}",
            )

        # (g) confirm merge sha reached origin/base
        # GitHub already reports MERGED: a failed or not-yet-propagated fetch must not turn into a false error.
        reached = False
        for attempt in range(_MERGE_CONFIRM_ATTEMPTS):
            _run_git(["fetch", "origin"], cwd=cwd)
            if merge_sha and _run_git(["merge-base", "--is-ancestor", merge_sha, remote_ref], cwd=cwd).returncode == 0:
                reached = True
                break
            if attempt + 1 < _MERGE_CONFIRM_ATTEMPTS:
                (self.ci_sleep_fn or time.sleep)(_MERGE_CONFIRM_DELAY_S)
        if not reached:
            return DeliveryReport(
                ok=False, action="error", pr_url=pr_url, branch=branch, merge_sha=merge_sha,
                message=f"merge commit {merge_sha} not found in {remote_ref}",
            )

        self._phase("merge", "succeeded", f"merge {merge_sha}")

        # (h) cleanup
        cleaned, worktree_cleanup_attempted = self._cleanup(branch, base, cwd)
        return DeliveryReport(
            ok=True, action="merged", pr_url=pr_url, merge_sha=merge_sha, cleaned=cleaned,
            worktree_cleanup_attempted=worktree_cleanup_attempted, branch=branch,
            message=f"PR {pr_url} merged into {base}. {gate_note}.{promotion_note}",
        )

    def _register_catalog(self, ticket_id: str, title: str, cwd: Path, base: str, pr_url: str) -> None:
        """Best-effort cross-project catalog/evolution registration (USR-220).

        Writes only to git-ignored runtime state, so it never adds files to the PR. Any failure is
        logged and swallowed: it must not change the delivery outcome.
        """
        try:
            from core.catalog.delivery import read_from_worktree, register_delivery

            res = _run_git(["diff", "--name-status", "--no-renames", f"origin/{base}...HEAD"], cwd=cwd)
            if res.returncode != 0:
                return
            changes = [(parts[0], parts[-1]) for parts in (ln.split(chr(9)) for ln in res.stdout.splitlines()) if len(parts) >= 2]
            tags: list[str] = []
            ledger = cwd / _LEDGER_RELATIVE
            if ledger.is_file():
                ticket = DemandsStore(ledger).get_ticket(ticket_id)
                tags = list(ticket.tags) if ticket else []
            register_delivery(ticket_id, title, changes, read_from_worktree(cwd), tags, pr_url, push=True)
        except Exception as exc:  # noqa: BLE001 - advisory only
            logger.warning("catalog registration failed for %s: %s", ticket_id, exc)

    def _cleanup(self, branch: str, base: str, cwd: Path) -> tuple[bool, bool]:
        """Prune, fast-forward the main checkout, delete local branch, remove secondary worktree."""
        main_root, is_secondary = self._main_root(cwd)
        _run_git(["fetch", "--prune", "origin"], cwd=main_root)
        ok = True
        if is_secondary:
            # Retry/backoff, robust rmtree and the recoverable-trash fallback (USR-69):
            # a plain `git worktree remove` leaves the directory behind on Windows.
            removal = ticket_workspace.cleanup(
                cwd, main_root, sleep_fn=self.cleanup_sleep_fn, now_fn=self.now_fn
            )
            if not removal.removed:
                logger.warning(
                    "worktree cleanup failed for %s: outcome=%s reason=%s detail=%s",
                    cwd, removal.outcome, removal.reason, removal.detail or removal.errors,
                )
                ok = False
            elif removal.method == "trash":
                logger.warning("worktree %s could not be deleted; moved to %s", cwd, removal.trash_path)
        elif self._current_branch(main_root) == branch:
            co = _run_git(["checkout", base], cwd=main_root)
            if co.returncode != 0:
                logger.warning("checkout %s failed: %s", base, co.stderr.strip())
                return False, False
        own = re.match(r"ticket/([a-z]+-\d+)", branch)
        if self._current_branch(main_root) == base and not self.is_dirty(cwd=main_root) and not (
            ticket_workspace.fast_forward_deferral(
                f"origin/{base}", ignore_ticket=own.group(1).upper() if own else ""
            )
        ):
            ff = _run_git(["merge", "--ff-only", f"origin/{base}"], cwd=main_root)
            if ff.returncode != 0:
                logger.warning("ff-only failed: %s", ff.stderr.strip())
                ok = False
        if branch != base:
            db = _run_git(["branch", "-D", branch], cwd=main_root)
            if db.returncode != 0:
                logger.warning("branch -D failed: %s", db.stderr.strip())
                ok = False
        return ok, is_secondary

    def sweep_stale(
        self, base: str = "main", gh_runner: Optional[GhRunner] = None, cwd: Optional[Path] = None
    ) -> SweepReport:
        """Remove ticket/*, df/* branches and .worktrees/.claude/worktrees already merged in origin/base.

        A branch counts as merged when it is an ancestor of origin/base, or when GitHub
        reports a merged PR whose head is exactly the branch tip (squash merges).
        Never removes branches with unmerged commits or dirty worktrees.
        """
        main_root, _ = self._main_root(cwd or self.root)
        report = SweepReport()
        _run_git(["fetch", "--prune", "origin"], cwd=main_root)
        remote_ref = f"origin/{base}"
        use_gh = gh_runner is not None or self.gh_ready(main_root)
        runner = gh_runner or _run_gh

        def merged(branch: str) -> bool:
            if _run_git(["merge-base", "--is-ancestor", branch, remote_ref], cwd=main_root).returncode == 0:
                return True
            if not use_gh:
                return False
            tip = self._git_out(["rev-parse", branch], main_root)
            res = runner(
                ["pr", "list", "--head", branch, "--state", "merged", "--json", "number,headRefOid"], main_root
            )
            if res.returncode != 0:
                return False
            try:
                return any(i.get("headRefOid") == tip for i in json.loads(res.stdout or "[]"))
            except (json.JSONDecodeError, AttributeError):
                return False

        wt_roots = [(main_root / rel).resolve() for rel in ticket_workspace.WORKTREE_ROOTS]
        entries = ticket_workspace.parse_worktree_list(self._git_out(["worktree", "list", "--porcelain"], main_root))
        remote_sha = self._git_out(["rev-parse", remote_ref], main_root)
        running_in = (cwd or self.root).resolve()
        now = (self.now_fn or ticket_workspace.utc_now)().timestamp()
        occupied: set[str] = set()
        for entry in entries:
            path = Path(entry["worktree"]).resolve()
            br = entry.get("branch", "").removeprefix("refs/heads/")
            if path == main_root.resolve() or not any(root in path.parents for root in wt_roots):
                if br:
                    occupied.add(br)
                continue
            head = entry.get("HEAD", "")
            if br:
                is_merged = merged(br)
            else:
                is_merged = (
                    bool(head)
                    and _run_git(["merge-base", "--is-ancestor", head, remote_ref], cwd=main_root).returncode == 0
                )
            if br:
                occupied.add(br)
            if not is_merged:
                report.skipped.append(f"worktree:{path} (not merged)")
                continue
            if "locked" in entry:
                report.skipped.append(f"worktree:{path} (locked: in use)")
                continue
            if path == running_in or path in running_in.parents:
                report.skipped.append(f"worktree:{path} (current working directory)")
                continue
            if self.is_dirty(cwd=path):
                report.skipped.append(f"worktree:{path} (dirty)")
                continue
            if head and head == remote_sha and now - ticket_workspace.latest_mtime(path) < self.sweep_grace_s:
                # No commit of its own yet and just touched: most likely a worktree being set up.
                report.skipped.append(f"worktree:{path} (fresh, no commits yet)")
                continue
            removal = ticket_workspace.cleanup(path, main_root, sleep_fn=self.cleanup_sleep_fn, now_fn=self.now_fn)
            if removal.removed:
                report.removed_worktrees.append(str(path))
                if removal.method == "trash":
                    report.trashed_worktrees.append(str(path))
                occupied.discard(br)
            else:
                report.skipped.append(
                    f"worktree:{path} (outcome={removal.outcome}, reason={removal.reason}; "
                    f"{removal.detail or '; '.join(removal.errors)})"
                )

        current = self._current_branch(main_root)
        out = self._git_out(["branch", "--format=%(refname:short)", "--list", "ticket/*", "df/*"], main_root)
        for br in (b.strip() for b in out.splitlines() if b.strip()):
            if br == current or br in occupied:
                report.skipped.append(f"branch:{br} (in use)")
                continue
            if not merged(br):
                report.skipped.append(f"branch:{br} (not merged)")
                continue
            if _run_git(["branch", "-D", br], cwd=main_root).returncode == 0:
                report.removed_branches.append(br)
        _run_git(["worktree", "prune"], cwd=main_root)

        # Directories no worktree owns (dead leftovers of failed removals): recoverable trash,
        # never a direct delete; then drop trash entries past the retention.
        orphans, notes = ticket_workspace.find_orphan_dirs(
            main_root, min_age_s=self.sweep_grace_s, now_fn=self.now_fn
        )
        report.skipped.extend(f"orphan:{note}" for note in notes)
        for orphan in orphans:
            try:
                target = ticket_workspace.trash_directory(orphan, main_root, now_fn=self.now_fn)
            except OSError as exc:
                report.skipped.append(f"orphan:{orphan} (could not move to trash: {exc})")
                continue
            report.orphans_trashed.append(f"{orphan} -> {target}")
        purged = ticket_workspace.purge_trash(
            main_root, retention_days=self.trash_retention_days, now_fn=self.now_fn
        )
        report.trash_purged.extend(purged.purged)
        report.skipped.extend(f"trash:{failure}" for failure in purged.failed)
        return report

    @staticmethod
    def _requires_commercial_acceptance(project_id: str) -> bool:
        """Look up the project descriptor; unknown projects are treated as internal."""
        try:
            from core.projects.registry import get_project_registry

            project = get_project_registry().get_project(project_id)
        except Exception as exc:
            logger.warning("Project registry lookup failed for %s: %s", project_id, exc)
            return False
        return bool(project and project.requires_commercial_acceptance)

    def complete_ticket(
        self,
        ticket_id: str,
        cwd: Optional[Path] = None,
        auto_push: bool = True,
        auto_commit: bool = True,
        custom_message: Optional[str] = None,
        gh_runner: Optional[GhRunner] = None,
        live_verifier: Optional[Callable[[str], Any]] = None,
    ) -> TicketCompletionReport:
        """Commit the candidate and record completion only after verified delivery.

        The row is the worktree ledger or the durable queue. An id in neither place
        returns ``cause=ticket_absent`` without allocating a ticket.
        """
        target_dir = cwd or self.root
        store_path = target_dir / ".factory" / "demands" / "demands.json"
        store = DemandsStore(store_path)

        ticket = store.canonical_ticket(ticket_id)
        if ticket is None:
            return absent_ticket_report(ticket_id)
        inspection_error = self._inspect_completion_changes(ticket_id, target_dir)
        if inspection_error:
            return inspection_error
        commit_sha, commit_error = self._commit_completion(
            ticket.id, ticket.title, ticket_id, target_dir, auto_commit, custom_message, ticket.project_id,
        )
        if commit_error:
            return commit_error
        if not auto_commit:
            return TicketCompletionReport(
                ok=False, ticket_id=ticket_id,
                message="Cannot complete a ticket without committing delivery evidence.",
            )
        sync_result: Optional[GitSyncResult] = None
        delivery: Optional[DeliveryReport] = None
        if auto_push:
            sync_result, delivery, delivery_error = self._deliver_completion(
                ticket.id, ticket.title, ticket.project_id, target_dir, gh_runner, commit_sha,
            )
            if delivery_error:
                return delivery_error
        if delivery and delivery.ok and delivery.action == "awaiting_commercial_acceptance":
            return TicketCompletionReport(
                ok=True, ticket_id=ticket.id, commit_sha=commit_sha, sync_result=sync_result,
                delivery=delivery, cause=delivery.action, message=delivery.message,
            )
        if not delivery or not delivery.ok or delivery.action != "merged" or not delivery.merge_sha:
            cause = delivery.action if delivery else (sync_result.action if sync_result else "merge_evidence_missing")
            return TicketCompletionReport(
                ok=False, ticket_id=ticket.id, commit_sha=commit_sha, sync_result=sync_result,
                delivery=delivery, cause="merge_evidence_missing",
                message=(f"Ticket {ticket.id} candidate {commit_sha} preserved; completion withheld: "
                         f"verified PR merge evidence is missing (delivery cause: {cause})."),
            )

        proof_error = self._verify_live_completion(
            ticket, store, target_dir, delivery, commit_sha, sync_result, live_verifier,
        )
        if proof_error:
            return proof_error

        current = store.canonical_ticket(ticket.id)
        if current is not None:
            evidence = f"{delivery.merge_sha}:merged"
            if current.is_live_deploy:
                existing = current.delivery_evidence or ""
                if "live_converged" not in existing:
                    evidence = f"{delivery.merge_sha}:merged"
                else:
                    evidence = f"{delivery.merge_sha}:merged\n{existing}"
            current.status = DeliveryStatus.COMPLETED
            current.delivery_evidence = evidence
            current.updated_at = datetime.now(timezone.utc)
            # The canonical queue survives cleanup of a linked worktree. Do not
            # recreate its ledger after deliver_branch has removed that worktree.
            from core.demands import queue_store
            if queue_store.get_ticket(current.id) is not None:
                queue_store.register_ticket(current)
            elif target_dir.exists():
                store.save_ticket(current)

        # Delivery can already have attempted cleanup on this exact secondary worktree.
        # Do not retry a blocked attempt in the same finalization flow; its durable
        # cleanup_pending record is for a later sweep. Other completion paths still
        # clean the ticket's linked worktree here.
        if not (delivery and delivery.worktree_cleanup_attempted):
            from core.git.ticket_lifecycle import cleanup_terminal_ticket_worktree

            cleanup_terminal_ticket_worktree(
                ticket.id,
                root=target_dir,
                sleep_fn=self.cleanup_sleep_fn,
                now_fn=self.now_fn,
            )

        return TicketCompletionReport(
            ok=True,
            ticket_id=ticket.id,
            commit_sha=commit_sha,
            sync_result=sync_result,
            delivery=delivery,
            message=f"Ticket {ticket.id} successfully completed and recorded.",
        )

    def _inspect_completion_changes(self, ticket_id: str, target_dir: Path) -> Optional[TicketCompletionReport]:
        """Require implementation changes before recording ticket completion."""
        base_ref = "origin/main"
        diff = _run_git(["diff", "--name-only", "-z", f"{base_ref}...HEAD"], cwd=target_dir)
        if diff.returncode != 0:
            return TicketCompletionReport(
                ok=False, ticket_id=ticket_id,
                message=f"Could not inspect ticket changes against {base_ref}: {diff.stderr.strip()}",
            )
        changed = set(diff.stdout.split("\0")) | set(self.changed_paths(target_dir))
        if any(path and path != ".factory/demands/demands.json" for path in changed):
            return None
        message = "Ticket branch has no implementation changes outside the demands ledger."
        return TicketCompletionReport(
            ok=False, ticket_id=ticket_id,
            delivery=DeliveryReport(
                ok=False, action="no_changes", branch=self._current_branch(target_dir), message=message,
            ),
            message=message,
        )

    def _commit_completion(
        self, ticket_id: str, title: str, report_ticket_id: str, target_dir: Path,
        auto_commit: bool, custom_message: Optional[str], project_id: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[TicketCompletionReport]]:
        if not auto_commit:
            return None, None
        self._phase("commit", "running", "commit da implementacao e do registro de conclusao")
        try:
            sha = self._record_completion(
                ticket_id, title, target_dir, custom_message, project_id=project_id,
            )
        except TicketAbsentError as exc:
            self._phase("commit", "failed", str(exc), "ticket_absent")
            return None, absent_ticket_report(report_ticket_id)
        except StagedInspectError as exc:
            self._phase("commit", "failed", str(exc), STAGED_INSPECT_FAILED)
            error = TicketCompletionReport(
                ok=False, ticket_id=report_ticket_id,
                delivery=DeliveryReport(
                    ok=False, action=STAGED_INSPECT_FAILED,
                    branch=self._current_branch(target_dir), message=str(exc),
                ),
                message=str(exc),
            )
            return None, error
        except Exception as exc:
            self._phase("commit", "failed", str(exc), type(exc).__name__)
            raise
        self._phase("commit", "succeeded", sha or "")
        return sha, None

    def _deliver_completion(
        self, ticket_id: str, title: str, project_id: str, target_dir: Path,
        gh_runner: Optional[GhRunner], commit_sha: Optional[str],
    ) -> tuple[Optional[GitSyncResult], Optional[DeliveryReport], Optional[TicketCompletionReport]]:
        if not self.gh_ready(cwd=target_dir, gh_runner=gh_runner):
            return None, None, TicketCompletionReport(
                ok=False, ticket_id=ticket_id, commit_sha=commit_sha, cause="merge_evidence_missing",
                message=f"Ticket {ticket_id} candidate {commit_sha} preserved; authenticated PR delivery is unavailable.",
            )
        needs_acceptance = self._requires_commercial_acceptance(project_id)
        delivery = self.deliver_branch(
            ticket_id, title, cwd=target_dir, gh_runner=gh_runner,
            merge=not needs_acceptance, kind="implementation",
        )
        sync = GitSyncResult(
            ok=delivery.ok, action=delivery.action, remote_sha=delivery.merge_sha, message=delivery.message,
        )
        if delivery.ok:
            return sync, delivery, None
        error = TicketCompletionReport(
            ok=False, ticket_id=ticket_id, commit_sha=commit_sha, sync_result=sync, delivery=delivery,
            message=f"Ticket {ticket_id} recorded but delivery failed: {delivery.message}",
        )
        return sync, delivery, error

    def _verify_live_completion(
        self, ticket: UserTicket, store: DemandsStore, target_dir: Path,
        delivery: Optional[DeliveryReport], commit_sha: Optional[str],
        sync_result: Optional[GitSyncResult], live_verifier: Optional[Callable[[str], Any]],
    ) -> Optional[TicketCompletionReport]:
        if not ticket.is_live_deploy:
            return None
        target_sha = (delivery.merge_sha if delivery and delivery.merge_sha else None) or commit_sha or self.get_current_sha(target_dir)
        try:
            result = live_verifier(target_sha) if live_verifier is not None else self._default_live_verify(target_sha, target_dir)
            verified = bool(getattr(result, "ok", False) or (isinstance(result, dict) and result.get("ok")))
        except Exception as exc:
            result = f"live verification exception: {type(exc).__name__}: {exc}"
            verified = False
        if verified:
            current = store.get_ticket(ticket.id)
            if current:
                current.delivery_evidence = f"{target_sha}:live_converged"
                current.updated_at = datetime.now(timezone.utc)
                store.save_ticket(current)
            return None
        evidence = f"[LIVE_CONVERGENCE_FAILURE] Failed at {datetime.now(timezone.utc).isoformat()} on SHA {target_sha}: {result}"
        if store.get_ticket(ticket.id):
            store.requeue_ticket(ticket.id, reason=evidence, reopen=True)
        defect_id = store.next_ticket_id(ticket.project_id)
        defect = UserTicket(
            id=defect_id, project_id=ticket.project_id,
            title=f"Defeito: Falha de convergência ao vivo pós-deploy de {ticket.id}",
            origin=DemandOrigin.AGENT, status=DeliveryStatus.PLANNED,
            item_type=RoadmapItemType.INFRASTRUCTURE, lifecycle_stage=LifecycleStage.EXECUTION,
            horizon=PlanningHorizon.NOW,
            tags=[TAG_USER_DEMAND, "defect", "deploy-live-failure", "auto-generated"],
            problem_statement=(
                f"O ticket {ticket.id} ({ticket.title}) falhou na prova de convergência ao vivo "
                f"pós-deploy no SHA {target_sha}.\nEvidência:\n{evidence}"
            ),
            core_journey=[f"Investigar e restaurar convergência dos 3 nós após deploy do ticket {ticket.id}"],
            acceptance_criteria=["Todos os 3 nós (Notebook, Desktop, VPS) convergem para o SHA em produção"],
            dependencies=[ticket.id],
        )
        store.save_ticket(defect)
        return TicketCompletionReport(
            ok=False, ticket_id=ticket.id, commit_sha=commit_sha, sync_result=sync_result,
            delivery=delivery,
            message=f"Live convergence proof failed for {ticket.id}. Reverted to planned; defect ticket {defect_id} opened. {result}",
        )

    @staticmethod
    def _default_live_verify(target_sha: str, target_dir: Path) -> Any:
        try:
            from core.infra import node_sync
            return node_sync.verify(root=target_dir, expected_sha=target_sha)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


# ----------------------------------------------------------------------
# check-main: detect a red base branch (USR-85)
# ----------------------------------------------------------------------

TicketFinder = Callable[[str], Optional[str]]
TicketCreator = Callable[[str, str, Sequence[str]], Optional[str]]
OpenTicketFinder = Callable[[], Optional[str]]
TicketUpdater = Callable[[str, str, str], bool]
MAIN_RED_TITLE_PREFIX = "CI vermelho no "
_CLOSED_TICKET_STATUSES = frozenset({"completed", "cancelled"})
Notifier = Callable[[str, str], bool]

_LEDGER_RELATIVE = ".factory/demands/demands.json"
_TICKET_ID_PATTERN = re.compile(r"\bUSR-\d+\b")


def _durable_queue_ticket(ticket_id: str) -> UserTicket | None:
    """Queue row for ``ticket_id``, or ``None`` without creating the control store."""
    from core.demands import queue_store

    return queue_store.get_ticket(ticket_id)


def _ledger_entries(raw: str) -> list[dict[str, Any]]:
    """Decode a ``demands.json`` payload (list, or ``{"demands": [...]}``)."""
    try:
        payload = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(payload, dict):
        payload = payload.get("demands", [])
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


def find_ticket_for_sha(short_sha: str, root: Path = PROJECT_ROOT) -> Optional[str]:
    """Return the id of an existing ticket whose title or tags mention ``short_sha``.

    Looks at the local ledger and at ``origin/main`` (after a best-effort fetch):
    a ticket queued from another machine only exists locally after a pull.
    """
    needle = short_sha.strip().lower()
    if not needle:
        return None
    _run_git(["fetch", "origin", "main"], cwd=root)
    sources: list[str] = []
    shown = safe_show("origin/main", _LEDGER_RELATIVE, cwd=root, runner=lambda args, directory: _run_git(args, cwd=directory))
    if shown.returncode == 0:
        sources.append(shown.stdout)
    local = root / ".factory" / "demands" / "demands.json"
    try:
        sources.append(local.read_text(encoding="utf-8"))
    except OSError:
        pass
    for raw in sources:
        for item in _ledger_entries(raw):
            tags = item.get("tags")
            parts = [str(item.get("title") or "")]
            if isinstance(tags, list):
                parts.extend(t for t in tags if isinstance(t, str))
            if needle in " ".join(parts).lower():
                return str(item.get("id") or "") or None
    return None


def find_open_main_red_ticket(root: Path = PROJECT_ROOT) -> Optional[str]:
    """Id of the open (not completed/cancelled) ticket titled ``CI vermelho no ...``, if any.

    Reads the local ledger, ``origin/main`` and the durable queue, so a ticket queued
    from another machine or still only in the control store is found too.
    """
    sources: list[dict[str, Any]] = []
    shown = safe_show("origin/main", _LEDGER_RELATIVE, cwd=root, runner=lambda args, directory: _run_git(args, cwd=directory))
    if shown.returncode == 0:
        sources.extend(_ledger_entries(shown.stdout))
    try:
        sources.extend(_ledger_entries((root / ".factory" / "demands" / "demands.json").read_text(encoding="utf-8")))
    except OSError:
        pass
    try:
        sources.extend(t.model_dump(mode="json") for t in DemandsStore(root / ".factory" / "demands" / "demands.json").list_tickets())
    except Exception as exc:  # noqa: BLE001 - the queue is best-effort evidence
        logger.warning("Could not list the durable queue for main-red dedup: %s", sanitize(str(exc)))
    open_ids: dict[str, bool] = {}
    for item in sources:
        ticket_id = str(item.get("id") or "")
        if ticket_id and str(item.get("title") or "").startswith(MAIN_RED_TITLE_PREFIX):
            closed = str(item.get("status") or "").lower() in _CLOSED_TICKET_STATUSES
            open_ids[ticket_id] = open_ids.get(ticket_id, True) and not closed
    return next((tid for tid, is_open in sorted(open_ids.items()) if is_open), None)


def refresh_main_red_ticket(ticket_id: str, title: str, problem: str, root: Path = PROJECT_ROOT) -> bool:
    """Point an open red-main ticket at the current sha and jobs; False when it cannot be updated."""
    try:
        store = DemandsStore(root / ".factory" / "demands" / "demands.json")
        ticket = store.get_ticket(ticket_id)
        if ticket is None or ticket.status.value in _CLOSED_TICKET_STATUSES:
            return False
        store.save_ticket(ticket.model_copy(update={
            "title": title, "problem_statement": problem, "updated_at": datetime.now(timezone.utc),
        }))
        return True
    except Exception as exc:  # noqa: BLE001 - refreshing is best-effort; the ticket already exists
        logger.warning("Could not refresh %s: %s", ticket_id, sanitize(str(exc)))
        return False


def close_main_red_ticket(ticket_id: str, short_sha: str, root: Path = PROJECT_ROOT) -> bool:
    """Cancel a red-main ticket once main is green with no fix of its own, stopping any run in flight.

    A ticket whose fix already landed on ``origin/main`` (commit tagged ``[ID]``) is left to its
    delivery. Without this, a flake that went green on re-run still cost the fleet a run (USR-590, 07/12).
    """
    landed = _run_git(["log", "origin/main", "-F", f"--grep=[{ticket_id}]", "--format=%h", "-n", "1"], cwd=root)
    if landed.returncode != 0 or landed.stdout.strip():
        return False
    try:
        store = DemandsStore(root / ".factory" / "demands" / "demands.json")
        ticket = store.get_ticket(ticket_id)
        if ticket is None or ticket.status.value in _CLOSED_TICKET_STATUSES:
            return False
        store.update_status(ticket_id, DeliveryStatus.CANCELLED, notes=f"main voltou a ficar verde em {short_sha}")
    except Exception as exc:  # noqa: BLE001 - closing is best-effort; the next green probe retries
        logger.warning("Could not cancel %s: %s", ticket_id, sanitize(str(exc)))
        return False
    from core.line import local_cancel

    local_cancel.request_cancel(ticket_id, reason="main_green")
    return True


def create_defect_ticket(
    title: str, problem: str, criteria: Sequence[str], root: Path = PROJECT_ROOT
) -> Optional[str]:
    """Register a planned defect ticket through ``run_ticket.py --create --queue-only``."""
    cmd = [
        sys.executable,
        str(root / "run_ticket.py"),
        "--create",
        "--queue-only",
        "--title",
        title,
        "--problem",
        problem,
        "--criteria",
        *criteria,
    ]
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900.0,
            env=env,
            **_win_kwargs(),
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("Could not queue the defect ticket: %s", exc)
        return None
    if proc.returncode != 0:
        logger.warning("run_ticket --create --queue-only failed: %s", sanitize(proc.stderr.strip()))
        return None
    match = _TICKET_ID_PATTERN.search(proc.stdout)
    return match.group(0) if match else None


def notify_main_red(title: str, message: str) -> bool:
    """Send the red-main alert through the notification service; never raises."""
    try:
        from core.notifications import AlertCategory, AlertSeverity, NotificationService

        event = NotificationService().notify(
            category=AlertCategory.SYSTEM_HEALTH,
            severity=AlertSeverity.CRITICAL,
            title=title,
            message=message,
            force=True,
        )
    except Exception as exc:  # alerting is best-effort; Telegram may be unconfigured
        logger.warning("Red-main alert not delivered: %s", sanitize(str(exc)))
        return False
    return event is not None


def build_main_red_ticket(status: MainStatus) -> tuple[str, str, list[str]]:
    """Title, problem statement and acceptance criteria of the defect ticket."""
    jobs = ", ".join(name for name, _ in status.red_jobs) or status.workflow
    title = f"CI vermelho no {status.branch} @{status.short_sha}: {jobs}"
    if len(title) > 120:
        title = f"{title[:117].rstrip()}..."
    problem = (
        f"O ultimo run concluido do workflow '{status.workflow}' em {status.branch} "
        f"(SHA {status.sha}) terminou em '{status.conclusion}'. "
        f"Jobs vermelhos: {jobs}. Run: {status.run_url}. "
        "Detectado por 'python -m core.git.autonomy check-main' (USR-85); PRs com CI vermelho "
        "nao sao mais mesclados automaticamente, entao ate corrigir este defeito a entrega "
        "de codigo fica bloqueada."
    )
    criteria = [
        f"O workflow '{status.workflow}' volta a ficar verde em {status.branch} "
        f"(novo run concluido com sucesso depois de {status.short_sha}).",
        "A causa raiz esta corrigida ou coberta por teste de regressao.",
    ]
    return title, problem, criteria


def run_check_main(
    *,
    runner: Optional[GhRunner] = None,
    root: Path = PROJECT_ROOT,
    branch: str = "main",
    workflow: str = DEFAULT_MAIN_WORKFLOW,
    open_ticket: bool = False,
    notify: bool = False,
    alert_owner: bool = False,
    ticket_finder: Optional[TicketFinder] = None,
    ticket_creator: Optional[TicketCreator] = None,
    open_ticket_finder: Optional[OpenTicketFinder] = None,
    ticket_updater: Optional[TicketUpdater] = None,
    ticket_closer: Optional[Callable[[str, str], bool]] = None,
    notifier: Optional[Notifier] = None,
    owner_action_store: Optional[OwnerActionStore] = None,
    owner_action_notifier: Optional[main_ci_alert.Notifier] = None,
) -> tuple[int, dict[str, Any]]:
    """Probe the base branch CI. Exit code: 0 green, 1 red, 2 unknown (gh failure).

    ``open_ticket`` keeps at most ONE open ``CI vermelho no ...`` ticket (idempotent: a
    ticket mentioning the short SHA, or any other still-open one, is reused and
    refreshed with the current sha and jobs instead of opening another). ``notify`` sends an alert on every
    invocation where the branch is red, so schedule it with a sensible cadence.
    ``alert_owner`` keeps the single ``OA-MAIN-CI`` owner-action alert (DarkHub +
    Telegram ops/owner) in sync (USR-247): raised, never duplicated, on red; closed
    on green. With no ``owner_action_store`` the write lands on ``main`` through its
    own autonomous ``queue`` PR (``core.git.main_ci_alert``), using ``root`` as the
    checkout to branch the throwaway worktree from.
    """
    status = check_main(runner or _run_gh, root, branch=branch, workflow=workflow)
    payload: dict[str, Any] = status.to_dict()
    if status.state == "green":
        stale = (open_ticket_finder or (lambda: find_open_main_red_ticket(root)))() if open_ticket else None
        if stale:
            closer = ticket_closer or (lambda tid, sha: close_main_red_ticket(tid, sha, root))
            payload["ticket"] = {"id": stale, "cancelled": bool(closer(stale, status.short_sha))}
        if alert_owner:
            resolved = main_ci_alert.sync_main_ci_status(
                status, store=owner_action_store, cwd=root, gh_runner=runner or _run_gh,
                notifier=owner_action_notifier,
            )
            payload["owner_action"] = {"id": resolved.id, "closed": True} if resolved else None
        return 0, payload
    if status.state == "unknown":
        return 2, payload

    if open_ticket:
        finder = ticket_finder or (lambda sha: find_ticket_for_sha(sha, root))
        creator = ticket_creator or (lambda t, p, c: create_defect_ticket(t, p, c, root))
        open_finder = open_ticket_finder or (lambda: find_open_main_red_ticket(root))
        updater = ticket_updater or (lambda tid, t, p: refresh_main_red_ticket(tid, t, p, root))
        title, problem, criteria = build_main_red_ticket(status)
        existing = finder(status.short_sha) or open_finder()
        if existing:
            refreshed = bool(updater(existing, title, problem))
            payload["ticket"] = {"id": existing, "created": False, "refreshed": refreshed}
        else:
            created = creator(title, problem, criteria)
            payload["ticket"] = (
                {"id": created, "created": True}
                if created
                else {"id": None, "created": False, "error": "could not queue the defect ticket"}
            )
    if notify:
        alert = notifier or notify_main_red
        jobs = ", ".join(f"{name} ({url})" if url else name for name, url in status.red_jobs)
        text = (
            f"O CI '{status.workflow}' esta vermelho em {status.branch} (SHA {status.short_sha}, "
            f"conclusao {status.conclusion}). Jobs: {jobs or 'desconhecidos'}. Run: {status.run_url}"
        )
        try:
            payload["notified"] = bool(alert(f"CI vermelho em {status.branch} ({status.short_sha})", text))
        except Exception as exc:  # never fatal
            logger.warning("Red-main alert failed: %s", sanitize(str(exc)))
            payload["notified"] = False
    if alert_owner:
        raised = main_ci_alert.sync_main_ci_status(
            status, store=owner_action_store, cwd=root, gh_runner=runner or _run_gh,
            notifier=owner_action_notifier,
        )
        payload["owner_action"] = {"id": raised.id, "closed": False} if raised else None
    return 1, payload


def format_check_main(payload: dict[str, Any]) -> str:
    """Plain-text (ASCII) rendering of a check-main payload."""
    head = f"{payload['workflow']} on {payload['branch']}"
    if payload["state"] == "green":
        line = f"[MAIN_GREEN] {head} is green (sha {payload['short_sha']})."
        owner_action = payload.get("owner_action")
        if owner_action:
            line += f"\n  owner action: {owner_action['id']} closed"
        return line
    if payload["state"] == "unknown":
        return f"[MAIN_UNKNOWN] {head}: {payload.get('detail') or 'state could not be determined'}"
    lines = [
        f"[MAIN_RED] {head}: conclusion={payload['conclusion']} sha={payload['sha']}",
        f"  run: {payload['run_url']}",
    ]
    for job in payload["red_jobs"]:
        lines.append(f"  red job: {job['name']} -> {job['url']}")
    ticket = payload.get("ticket")
    if ticket:
        if ticket.get("id"):
            lines.append(f"  ticket: {ticket['id']} ({'created' if ticket['created'] else 'already exists'})")
        else:
            lines.append(f"  ticket: not created ({ticket.get('error')})")
    if "notified" in payload:
        lines.append(f"  alert: {'sent' if payload['notified'] else 'not delivered'}")
    owner_action = payload.get("owner_action")
    if owner_action:
        lines.append(f"  owner action: {owner_action['id']} open")
    return "\n".join(lines)


def _configure_stdio() -> None:
    """Force UTF-8 on the standard streams (Windows consoles default to cp1252)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="DarkFac Git Autonomy CLI (USR-57)")
    subparsers = parser.add_subparsers(dest="command")

    # Command: sync
    sync_parser = subparsers.add_parser("sync", help="Synchronize local branch with remote repository")
    sync_parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    sync_parser.add_argument("--branch", default="main", help="Git branch name (default: main)")
    sync_parser.add_argument("--no-push", action="store_true", help="Do not push local commits to remote")

    # Command: commit
    commit_parser = subparsers.add_parser("commit", help="Commit current changes bound to a ticket")
    commit_parser.add_argument("ticket_id", help="Ticket ID (e.g. USR-57)")
    commit_parser.add_argument("--title", required=True, help="Title/summary of the change")
    commit_parser.add_argument("--scope", default="core", help="Conventional commit scope")

    # Command: complete
    comp_parser = subparsers.add_parser("complete", help="Complete ticket lifecycle: mark completed, commit, and push")
    comp_parser.add_argument("ticket_id", help="Ticket ID (e.g. USR-57)")
    comp_parser.add_argument("--no-push", action="store_true", help="Do not push after completing")
    comp_parser.add_argument("--no-commit", action="store_true", help="Do not commit working tree")

    deliver_parser = subparsers.add_parser("deliver", help="Push branch, open PR, merge and clean up")
    deliver_parser.add_argument("ticket_id", help="Ticket ID (e.g. USR-57)")
    deliver_parser.add_argument("--title", required=True, help="Title/summary of the change")
    deliver_parser.add_argument("--base", default="main", help="Base branch (default: main)")
    deliver_parser.add_argument("--kind", choices=("queue", "implementation", "registry"), default="implementation",
                                help="Delivery type (default: implementation)")
    deliver_parser.add_argument("--no-merge", action="store_true", help="Open PR only (commercial acceptance)")

    subparsers.add_parser("sweep", help="Remove merged ticket/df branches and stale worktrees")

    cm_parser = subparsers.add_parser(
        "check-main",
        help="Report whether CI is green on the base branch (exit 0 green, 1 red, 2 unknown)",
    )
    cm_parser.add_argument("--branch", default="main", help="Base branch to probe (default: main)")
    cm_parser.add_argument(
        "--workflow", default=DEFAULT_MAIN_WORKFLOW, help=f"Workflow name (default: {DEFAULT_MAIN_WORKFLOW})"
    )
    cm_parser.add_argument("--json", action="store_true", help="Print the result as JSON")
    cm_parser.add_argument(
        "--open-ticket", action="store_true", help="File one defect ticket per red SHA (idempotent)"
    )
    cm_parser.add_argument("--notify", action="store_true", help="Send an alert when the branch is red")
    cm_parser.add_argument(
        "--alert-owner", action="store_true",
        help="Raise/close the single OA-MAIN-CI owner-action alert (DarkHub + Telegram) to match the branch state",
    )

    args = parser.parse_args(argv)

    if args.command == "check-main":
        code, payload = run_check_main(
            branch=args.branch, workflow=args.workflow, open_ticket=args.open_ticket, notify=args.notify,
            alert_owner=args.alert_owner,
        )
        print(json.dumps(payload, indent=2, ensure_ascii=False) if args.json else format_check_main(payload))
        return code

    manager = GitAutonomyManager()

    if args.command == "sync":
        result = manager.sync_environment(
            remote=args.remote,
            branch=args.branch,
            allow_push=not args.no_push,
        )
        print(f"[{result.action.upper()}] {result.message}")
        return 0 if result.ok else 1

    if args.command == "commit":
        sha = manager.commit_ticket(
            ticket_id=args.ticket_id,
            title=args.title,
            scope=args.scope,
        )
        print(f"[COMMITTED] Ticket {args.ticket_id} at {sha}")
        return 0

    if args.command == "deliver":
        rep = manager.deliver_branch(args.ticket_id, args.title, base=args.base,
                                     merge=not args.no_merge, kind=args.kind)
        print(f"[{rep.action.upper()}] {rep.message} {rep.pr_url or ''}".rstrip())
        return 0 if rep.ok else 1

    if args.command == "sweep":
        sw = manager.sweep_stale()
        print(
            f"[SWEEP] branches={sw.removed_branches} worktrees={sw.removed_worktrees} "
            f"trashed={len(sw.trashed_worktrees)} orphans_trashed={len(sw.orphans_trashed)} "
            f"trash_purged={len(sw.trash_purged)} skipped={len(sw.skipped)}"
        )
        return 0

    if args.command == "complete":
        rep = manager.complete_ticket(
            ticket_id=args.ticket_id,
            auto_push=not args.no_push,
            auto_commit=not args.no_commit,
        )
        if rep.ok:
            print(f"[COMPLETED] Ticket {rep.ticket_id} (Commit: {rep.commit_sha})")
            if rep.sync_result:
                print(f"  -> Sync: [{rep.sync_result.action.upper()}] {rep.sync_result.message}")
            return 0
        else:
            print(f"[ERROR] Failed to complete ticket {args.ticket_id}: {rep.message}", file=sys.stderr)
            return 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
