"""
Remote Headless Test Execution Daemon for DarkFac.

Designed to run on the on-premises dedicated server (desktop-g45ipem, Tailscale 100.78.181.90)
or inside a Docker container on Drive E: (3 TB), providing headless test offloading for agents
and developer workstations without cluttering the interactive laptop.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# Ensure repo root is in sys.path
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.harness import cache as harness_cache
from core.harness.markers import MARKER_HARNESS_RESULT
from core.harness.process_identity import proc_start_ticks, same_process
from core.harness.pytest_runtime import console_python
from core.harness.runner import _selected_steps as _harness_selected_steps
from core.harness.runner import config_for_profile as _harness_config_for_profile
from core.harness.runner import load_config as _load_harness_config
from core.harness.runner import effective_step_timeout
from core.harness.test_subagent import (
    DistilledTestReport,
    TestExecutionInstruction,
    TestSubagentEngine,
)
from core.infra.git_sha import current_git_sha
from core.infra.host_identity import NodeIdentity, resolve_node_identity
from core.infra.metrics import HardwareMetrics, collect_host_hardware_metrics
from core.models.registry import cli_id, id_of, resolve

logger = logging.getLogger("core.harness.remote_worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


def _cli_model_or_default(model: Optional[str], default: str) -> str:
    """Return a harness CLI slug for an override or its configured default."""
    return cli_id(model) if model else cli_id(default)

DEFAULT_WORKER_PORT = 8080
DEFAULT_WORKER_HOST = "0.0.0.0"
ENV_WORKER_TOKEN = "DARKFAC_WORKER_TOKEN"
ENV_WORKER_STATE_DIR = "DARKFAC_WORKER_STATE_DIR"
#: USR-141: scheduling priority of the job child (``runner.py --quick --local``
#: and, by inheritance, every pytest-xdist worker). ``below_normal`` (default)
#: keeps the worker's own HTTP server responsive while the suite saturates the
#: CPU; ``normal`` restores the previous behaviour.
ENV_WORKER_CHILD_PRIORITY = "DARKFAC_WORKER_CHILD_PRIORITY"
CHILD_PRIORITY_NORMAL = "normal"
CHILD_PRIORITY_BELOW_NORMAL = "below_normal"
POSIX_CHILD_NICE_INCREMENT = 5
#: ``subprocess.BELOW_NORMAL_PRIORITY_CLASS`` (Windows only attribute).
_WINDOWS_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
JOB_LOG_KEEP = 20
#: Worktrees of terminal jobs are only garbage-collected by startup recovery once the record is at
#: least this old; a freshly closed (e.g. ``worker_restarted``) job keeps its directory as evidence and
#: because its real owner may still be alive (VM freeze/restore, 15/10/2026).
WORKTREE_GC_MIN_AGE_SEC = 3600.0
JOB_WATCHDOG_POLL_SEC = 1.0
#: USR-183: how often the watchdog snapshots the runner's descendants (pytest-xdist workers and
#: their children), so they can still be killed after the runner itself is gone.
JOB_TREE_SNAPSHOT_SEC = 5.0
#: USR-183: how long the log reader may keep the stdout pipe open after the runner exited. A
#: grandchild that inherited the pipe keeps it open; past this grace the leftovers are killed.
JOB_PIPE_DRAIN_GRACE_SEC = 10.0
#: USR-186: how long the restart helper waits for the old listener to release the port (seconds,
#: exponential backoff 0.25 s -> 2 s), overridable through the environment.
ENV_WORKER_PORT_WAIT_SEC = "DARKFAC_WORKER_PORT_WAIT_SEC"
DEFAULT_PORT_WAIT_SEC = 60.0
PORT_WAIT_INITIAL_DELAY_SEC = 0.25
PORT_WAIT_MAX_DELAY_SEC = 2.0
#: Extra wait after a stale worker still holding the port was terminated.
PORT_REAP_SETTLE_SEC = 10.0
DEFAULT_JOB_TIMEOUT_SEC = 1800.0
JOB_TIMEOUT_BUFFER_SEC = 120.0
#: USR-253: time the runner spent queued on the host ``suite_lock`` ("[SUITE_LOCK] acquired slot N after
#: waiting Xs") is not execution time: the job deadline is extended by it, up to this cap in total.
ENV_SUITE_LOCK_WAIT_CAP_SEC = "DARKFAC_WORKER_SUITE_LOCK_WAIT_CAP_SEC"
DEFAULT_SUITE_LOCK_WAIT_CAP_SEC = 3600.0
#: USR-253: a ``[SUITE_LOCK] waiting`` line means the runner is queued: the job clock is paused while it stays so.
_SUITE_LOCK_WAITING_RE = re.compile(r"\[SUITE_LOCK\]\s+waiting\b")
#: USR-344: a running job whose process tree shows no log output and CPU below the threshold for this long
#: is declared lost, its tree is killed and the worker restarts itself (dispatcher retries with [REMOTE_RETRY]).
ENV_JOB_STALL_SEC = "DARKFAC_WORKER_JOB_STALL_SEC"
DEFAULT_JOB_STALL_SEC = 600.0
JOB_STALL_CPU_PERCENT = 5.0
#: ``error_code`` of a job killed by the stall detector (no verdict; retried by the dispatcher).
ERROR_CODE_JOB_LOST_ON_WORKER = "job_lost_on_worker"
_SUITE_LOCK_ACQUIRED_RE = re.compile(r"\[SUITE_LOCK\]\s+acquired\b.*?\bafter\s+waiting\s+([0-9]+(?:\.[0-9]+)?)\s*s\b")
#: USR-162: job state is persisted (``<state_dir>/jobs/<job_id>.json``) on every
#: transition, so a worker restart/crash leaves a terminal, queryable record
#: instead of an unknown job id (HTTP 404) that /health cannot explain.
JOBS_STATE_SUBDIR = "jobs"
#: ``error_code`` of a job whose worker process died/restarted while it was queued or running.
ERROR_CODE_WORKER_RESTARTED = "worker_restarted"
#: ``error_code`` of an unexpected failure of the worker's own job thread.
ERROR_CODE_WORKER_INTERNAL = "worker_internal_error"
#: ``error_code`` of a job that could not even start (e.g. ``git worktree add`` failed): no verdict.
ERROR_CODE_WORKER_SETUP = "worker_setup_failed"
#: USR-298: the runner (or one of its steps) was killed by a signal, or the job ended in seconds
#: without running a single test (VM freeze/restore): no verdict, never ``[HARNESS_FAIL]``.
ERROR_CODE_WORKER_SIGNAL_KILLED = "worker_signal_killed"
#: A job that ends sooner than this without executing any test is treated as killed from outside.
SIGNAL_KILLED_MAX_JOB_SEC = 15.0
#: ``DARKFAC_WORKER_SIGTERM_PROBE=off`` disables the SIGTERM sender probe wrapper (POSIX only).
ENV_WORKER_SIGTERM_PROBE = "DARKFAC_WORKER_SIGTERM_PROBE"
_TEST_COUNT_RE = re.compile(r"\[TEST_COUNT\]\s+count=(\d+)")
#: ``error_code`` of a poll for a job id this worker has no record of.
ERROR_CODE_JOB_NOT_FOUND = "job_not_found"
#: Tolerance when comparing a recorded process start time with the live one (pid reuse guard).
_PROCESS_START_TOLERANCE_SEC = 2.0  # create_time fallback only; Linux compares exact start ticks (USR-317)
_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class WorkerHealthStatus(BaseModel):
    """Health and operational capability status of the remote test runner node."""
    status: str = Field(default="ok", description="Health status string: ok, degraded, busy")
    node_id: str = Field(default="unknown-host", description="Canonical node identifier of the host answering this health request")
    configured_node_id: Optional[str] = Field(
        default=None,
        description="Node id configured by --node-id or DARKFAC_NODE_ID, if supplied",
    )
    node_id_source: Literal["cli", "env", "hostname", "fallback"] = Field(
        default="fallback",
        description="Evidence used to resolve node_id: cli, env, hostname, or fallback",
    )
    version: str = Field(default="1.0.0", description="Worker service version")
    docker_ready: bool = Field(default=True, description="Whether Docker runtime is accessible on Drive E:")
    project_root: str = Field(..., description="Root directory where tests execute")
    active_runs: int = Field(default=0, description="Currently running test jobs")
    available_harnesses: list[str] = Field(default_factory=list, description="Supported AI harnesses detected on this host")
    # HF-27-11: remote dispatch of the official validation harness -----------
    platform_family: str = Field(default="windows", description="'windows' or 'posix', for cache-key bundle negotiation")
    python_version: str = Field(default="", description="'major.minor' of the interpreter running this worker")
    hostname: str = Field(default="", description="socket.gethostname() of this worker, for self-dispatch detection")
    busy: bool = Field(default=False, description="True while a harness job is actively running (single worker thread)")
    queue_length: int = Field(default=0, description="Number of jobs queued or running on this worker")
    workers: int = Field(default=0, ge=0, description="Measured capacity for the validation gate")
    available_gib: float | None = Field(default=None, ge=0, description="Available RAM at measurement")
    observed_at: datetime | None = Field(default=None, description="UTC timestamp of the capacity measurement")
    known_shas: list[str] = Field(
        default_factory=list,
        description="origin/main SHA + recent validated candidate SHAs, for thin `git bundle --not` negotiation",
    )
    harness_version: str = Field(default="1", description="Remote harness job protocol version")
    supported_profiles: list[str] = Field(
        default_factory=lambda: ["full", "pr"],
        description="Gate profiles accepted by /harness/jobs on this worker",
    )
    git_sha: Optional[str] = Field(
        default=None,
        description="Full `git rev-parse HEAD` (40 hex) of project_root; null when it cannot be read (USR-65)",
    )
    restart_safe: bool = Field(
        default=True,
        description="True when /system/restart relaunches this HTTP daemon itself (USR-64), so node_sync may update+restart it",
    )
    instance_id: Optional[str] = Field(
        default=None,
        description="Random id of this worker process (USR-162); changes on every restart, so a client can tell its job was submitted to a previous instance",
    )
    started_at: Optional[float] = Field(
        default=None,
        description="Unix time at which this worker process created its JobManager (USR-162)",
    )


class CommandExecutionRequest(BaseModel):
    """Payload to execute an arbitrary system command on the remote node."""
    command: str = Field(..., description="Command string or script to run")
    cwd: Optional[str] = Field(default=None, description="Working directory (defaults to repo root)")
    timeout_seconds: int = Field(default=120, description="Command execution timeout in seconds")


class CommandExecutionResponse(BaseModel):
    """Result of command execution on remote worker node."""
    exit_code: int = Field(..., description="Process return code")
    stdout: str = Field(default="", description="Captured standard output")
    stderr: str = Field(default="", description="Captured standard error")
    duration_seconds: float = Field(..., description="Execution duration in seconds")
    success: bool = Field(..., description="True if exit code is 0")


class SystemUpdateRequest(BaseModel):
    """Request to update repo on worker node via git pull."""
    branch: Optional[str] = Field(default=None, description="Branch to checkout/pull (defaults to current)")


class SystemUpdateResponse(BaseModel):
    """Result of repo update on worker node."""
    success: bool = Field(..., description="True if git pull succeeded")
    output: str = Field(default="", description="Git command output")
    current_commit: str = Field(default="", description="Commit SHA after update")


class HarnessExecutionRequest(BaseModel):
    """Generic payload to execute a prompt on any supported headless harness."""
    harness: str = Field(default="codex", description="Target harness identifier: codex, grok, antigravity, claude, deepseek")
    prompt: str = Field(..., description="Prompt or instructions for the harness")
    system_prompt: Optional[str] = Field(default=None, description="Optional system instructions")
    timeout_seconds: int = Field(default=120, description="Execution timeout in seconds")
    model: Optional[str] = Field(default=None, description="Optional model override")
    cwd: Optional[str] = Field(default=None, description="Working directory")
    options: Dict[str, Any] = Field(default_factory=dict, description="Arbitrary harness options")


class HarnessExecutionResponse(BaseModel):
    """Standardized response from any headless harness execution."""
    success: bool = Field(..., description="True if harness executed successfully")
    harness: str = Field(..., description="Harness used for execution")
    text: str = Field(default="", description="Generated response content or code")
    model: str = Field(default="", description="Model identified by harness")
    tokens_used: int = Field(default=0, description="Tokens consumed")
    duration_seconds: float = Field(default=0.0, description="Execution duration in seconds")
    error: Optional[str] = Field(default=None, description="Error message if failed")
    node_id: str = Field(default="", description="Worker node ID where execution ran")


class CodexExecutionRequest(BaseModel):
    """Payload to execute prompt non-interactively using local Codex CLI."""
    prompt: str = Field(..., description="Prompt or instructions for Codex agent")
    system_prompt: Optional[str] = Field(default=None, description="Optional system instructions")
    timeout_seconds: int = Field(default=120, description="Execution timeout in seconds")
    model: Optional[str] = Field(default=None, description="Optional model override")
    cwd: Optional[str] = Field(default=None, description="Working directory")


class CodexExecutionResponse(BaseModel):
    """Result of Codex execution on the node."""
    success: bool = Field(..., description="True if Codex executed successfully")
    text: str = Field(default="", description="Generated text / code / patch")
    model: str = Field(default=cli_id("sol"), description="Actual model used by Codex CLI")
    tokens_used: int = Field(default=0, description="Tokens recorded by Codex CLI")
    duration_seconds: float = Field(..., description="Duration of execution in seconds")
    error: Optional[str] = Field(default=None, description="Error message if failed")


# --- HF-27-11: async harness job protocol (remote dispatch server half) ----


def _check_auth(request: Request) -> None:
    """Optional bearer-token auth for mutating endpoints. Constant-time
    compare; the token itself is never logged. A no-op when
    ``DARKFAC_WORKER_TOKEN`` is unset on this worker (``/health`` always
    stays open, regardless)."""

    token = os.environ.get(ENV_WORKER_TOKEN, "").strip()
    if not token:
        return
    provided = request.headers.get("authorization", "")
    expected = f"Bearer {token}"
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


def default_worker_state_dir() -> Path:
    """Machine-local scratch dir for bundles/worktrees/job logs (not inside
    the repo -- a stray worktree here must never pollute `git status`)."""

    configured = os.environ.get(ENV_WORKER_STATE_DIR)
    if configured:
        return Path(configured).expanduser()
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return base / "DarkFac" / "worker"
    xdg_state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg_state_home) if xdg_state_home else Path.home() / ".local" / "state"
    return base / "darkfac" / "worker"


def known_validated_shas(root_path: Path, *, limit: int = 20) -> list[str]:
    """origin/main SHA (if resolvable) + this host's most recently cached
    PASS candidate SHAs, for the client's thin ``git bundle --not`` bundle
    negotiation."""

    shas: list[str] = []
    proc = subprocess.run(
        ["git", "rev-parse", "origin/main"],
        cwd=str(root_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode == 0:
        sha = proc.stdout.strip().lower()
        if sha:
            shas.append(sha)

    with contextlib.suppress(Exception):
        store = harness_cache._read_local_store()  # noqa: SLF001 - worker-internal negotiation only
        dated: list[tuple[float, str]] = []
        for record in store.values():
            if not isinstance(record, dict):
                continue
            result = record.get("result") or {}
            candidate_sha = (result.get("candidate_sha") or record.get("candidate_sha") or "").lower()
            if candidate_sha:
                dated.append((float(record.get("created_at", 0.0)), candidate_sha))
        dated.sort(key=lambda item: item[0], reverse=True)
        for _created_at, candidate_sha in dated[:limit]:
            if candidate_sha not in shas:
                shas.append(candidate_sha)

    return shas[:limit]


def _extract_harness_result(log_text: str) -> Optional[Dict[str, Any]]:
    """Parse the last ``[HARNESS_RESULT] {...}`` line out of a job's log."""

    result: Optional[Dict[str, Any]] = None
    prefix = f"{MARKER_HARNESS_RESULT} "
    for line in log_text.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            with contextlib.suppress(json.JSONDecodeError):
                result = json.loads(stripped[len(prefix):])
    return result


def _describe_signal(signum: int) -> str:
    try:
        return f"{signal.Signals(signum).name} ({signum})"
    except ValueError:
        return str(signum)


def classify_signal_kill(
    returncode: Optional[int],
    result_json: Optional[Dict[str, Any]],
    log_text: str,
    duration_sec: float,
) -> Optional[str]:
    """USR-298: why a finished job has NO test verdict because something outside killed it, or ``None``.

    Covered: the runner subprocess ended with a negative return code (killed by a signal); a harness
    step recorded a negative exit code inside a runner that itself ended normally; or the job lasted
    less than :data:`SIGNAL_KILLED_MAX_JOB_SEC` without executing a single test and without any step
    reporting a positive exit code (a real failure, e.g. a syntax error, keeps its verdict)."""

    if returncode is not None and returncode < 0:
        return (
            f"runner subprocess was terminated by signal {_describe_signal(-returncode)} "
            f"(return code {returncode}); no test verdict exists"
        )
    exit_codes: Dict[str, Any] = {}
    if isinstance(result_json, dict) and isinstance(result_json.get("exit_codes"), dict):
        exit_codes = result_json["exit_codes"]
    for step, code in exit_codes.items():
        if isinstance(code, int) and not isinstance(code, bool) and code < 0:
            return (
                f"harness step {step!r} was terminated by signal {_describe_signal(-code)} "
                f"(exit code {code}); no test verdict exists"
            )
    counts = [int(match) for match in _TEST_COUNT_RE.findall(log_text)]
    executed_tests = max(counts) if counts else 0
    has_positive_exit = any(isinstance(code, int) and code > 0 for code in exit_codes.values())
    if duration_sec < SIGNAL_KILLED_MAX_JOB_SEC and executed_tests == 0 and not has_positive_exit:
        return (
            f"job ended after {duration_sec:.1f}s (< {SIGNAL_KILLED_MAX_JOB_SEC:g}s) without executing any "
            f"test (return code {returncode}); treated as killed from outside, no test verdict exists"
        )
    return None


def _wrap_with_sigterm_probe(cmd: list[str], worktree_path: Path) -> list[str]:
    """USR-298: on POSIX run the runner under ``core.harness.sigterm_probe`` so a SIGTERM aimed at the
    job records who sent it (PID/UID/time) in the job log. No-op on Windows, without
    ``signal.sigwaitinfo``, when disabled by env, or when the candidate tree lacks the module."""

    if os.name == "nt" or not hasattr(signal, "sigwaitinfo"):
        return cmd
    if os.environ.get(ENV_WORKER_SIGTERM_PROBE, "").strip().lower() in ("off", "0", "false"):
        return cmd
    if not (worktree_path / "core" / "harness" / "sigterm_probe.py").is_file():
        return cmd
    return [sys.executable, "-m", "core.harness.sigterm_probe", "--", *cmd]


def child_priority_mode() -> str:
    """Resolve ``DARKFAC_WORKER_CHILD_PRIORITY``; invalid values -> ``below_normal``."""

    raw = os.environ.get(ENV_WORKER_CHILD_PRIORITY, "").strip().lower()
    if raw in (CHILD_PRIORITY_NORMAL, CHILD_PRIORITY_BELOW_NORMAL):
        return raw
    if raw:
        logger.warning(
            "Ignoring invalid %s=%r (expected 'normal' or 'below_normal'); using 'below_normal'",
            ENV_WORKER_CHILD_PRIORITY,
            raw,
        )
    return CHILD_PRIORITY_BELOW_NORMAL


def apply_child_priority(cmd: list[str]) -> tuple[list[str], dict[str, Any]]:
    """Return ``(cmd, extra_popen_kwargs)`` lowering the job child's priority.

    Windows uses ``BELOW_NORMAL_PRIORITY_CLASS`` via ``creationflags``; POSIX
    prefixes the command with ``nice -n 5`` (``preexec_fn`` is avoided: it is
    unsafe in a multi-threaded process such as this worker). Both are
    inherited by grandchildren (pytest-xdist workers). With mode ``normal``
    (or no ``nice`` binary on POSIX) the command is returned unchanged.
    """

    if child_priority_mode() == CHILD_PRIORITY_NORMAL:
        return cmd, {}
    if os.name == "nt":
        flag = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", _WINDOWS_BELOW_NORMAL_PRIORITY_CLASS)
        return cmd, {"creationflags": flag}
    nice = shutil.which("nice")
    if nice is None:
        return cmd, {}
    return [nice, "-n", str(POSIX_CHILD_NICE_INCREMENT), *cmd], {}


def _job_command_and_timeout(worktree_path: Path, job: HarnessJob) -> tuple[list[str], float]:
    """Resolve the runner CLI command and wall-clock timeout for a remote job."""
    profile = job.profile if job.profile in ("full", "pr") else "full"
    timeout_sec = _job_timeout_sec(
        worktree_path, quick=job.quick, include_holdout=job.include_holdout, profile=profile
    )
    python = console_python()  # worker sob pythonw: o portao nao pode herdar o app GUI
    if profile == "pr":
        return [python, "core/harness/runner.py", "--profile", "pr", "--local"], timeout_sec
    cmd = [python, "core/harness/runner.py", "--quick", "--local"]
    if job.include_holdout:
        cmd.append("--holdout")
    return cmd, timeout_sec


def _job_timeout_sec(
    worktree_path: Path, *, quick: bool, include_holdout: bool, profile: str = "full"
) -> float:
    try:
        config, _config_hash = _load_harness_config(worktree_path / "harness.config.json")
        config = _harness_config_for_profile(config, profile if profile in ("full", "pr") else "full")
        steps = _harness_selected_steps(config, quick=quick, include_holdout=include_holdout)
        if steps:
            return sum(effective_step_timeout(step) for step in steps) + JOB_TIMEOUT_BUFFER_SEC
    except Exception as exc:  # noqa: BLE001 - never let timeout computation crash a job
        logger.warning("Could not compute job timeout from worktree config: %s", exc)
    return DEFAULT_JOB_TIMEOUT_SEC


def _suite_lock_wait_cap_sec() -> float:
    """Total seconds of suite_lock queue time the job deadline may absorb (env override, default 3600)."""

    raw = os.environ.get(ENV_SUITE_LOCK_WAIT_CAP_SEC, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = -1.0
        if value >= 0.0 and value != float("inf"):
            return value
        logger.warning("Ignoring invalid %s=%r", ENV_SUITE_LOCK_WAIT_CAP_SEC, raw)
    return DEFAULT_SUITE_LOCK_WAIT_CAP_SEC


def parse_suite_lock_wait_sec(line: str) -> Optional[float]:
    """Seconds reported by a ``[SUITE_LOCK] acquired ... after waiting Xs`` line, else ``None``."""

    match = _SUITE_LOCK_ACQUIRED_RE.search(line)
    if match is None:
        return None
    try:
        return float(match.group(1))
    except ValueError:  # pragma: no cover - the regex only admits plain decimals
        return None


class _JobDeadline:
    """Monotonic job deadline; suite_lock queue time does not count against it (USR-253).

    While a ``[SUITE_LOCK] waiting`` line is the latest lock state the clock is paused (up to the
    cap); the ``acquired ... after waiting Xs`` line then settles the extension.
    """

    def __init__(self, timeout_sec: float, *, clock: Any = time.monotonic, cap_sec: Optional[float] = None) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._deadline = clock() + timeout_sec
        self._cap_sec = _suite_lock_wait_cap_sec() if cap_sec is None else cap_sec
        self._extended_sec = 0.0
        self._waiting_since: Optional[float] = None

    def extend_for_line(self, line: str) -> float:
        """Handle a suite_lock line; returns the seconds added by an ``acquired`` line (0.0 otherwise)."""

        if _SUITE_LOCK_WAITING_RE.search(line):
            with self._lock:
                if self._waiting_since is None:
                    self._waiting_since = self._clock()
            return 0.0
        waited = parse_suite_lock_wait_sec(line)
        if waited is None:
            return 0.0
        with self._lock:
            self._waiting_since = None
            add = max(0.0, min(waited, self._cap_sec - self._extended_sec))
            self._deadline += add
            self._extended_sec += add
        return add

    def expired(self) -> bool:
        with self._lock:
            pending = 0.0
            if self._waiting_since is not None:
                pending = max(0.0, min(self._clock() - self._waiting_since, self._cap_sec - self._extended_sec))
            return self._clock() > self._deadline + pending


def _job_stall_sec() -> float:
    raw = os.environ.get(ENV_JOB_STALL_SEC, "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0.0 and value != float("inf"):
                return value
        except ValueError:
            pass
        logger.warning("Ignoring invalid %s=%r", ENV_JOB_STALL_SEC, raw)
    return DEFAULT_JOB_STALL_SEC


class _StallDetector:
    """Declares a job stalled after ``stall_sec`` without log output and without CPU use (USR-344)."""

    def __init__(
        self, stall_sec: float, *, clock: Any = time.monotonic, cpu_percent: float = JOB_STALL_CPU_PERCENT
    ) -> None:
        self._clock = clock
        self._stall_sec = stall_sec
        self._cpu_threshold = cpu_percent
        self._last_progress = clock()
        self._lock = threading.Lock()

    def note_output(self) -> None:
        with self._lock:
            self._last_progress = self._clock()

    def check(self, cpu_percent: Optional[float]) -> bool:
        """Feed a CPU sample (``None`` = unknown, counted as active); True when the job is stalled."""

        with self._lock:
            now = self._clock()
            if cpu_percent is None or cpu_percent >= self._cpu_threshold:
                self._last_progress = now
            return now - self._last_progress >= self._stall_sec


def _process_started_at(pid: Optional[int] = None) -> float:
    """Start time (unix) of ``pid`` (default: this process); falls back to ``time.time()``."""

    try:
        import psutil

        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 - psutil missing, no such process, access denied
        return time.time()


#: Start time of the process that hosts this module's JobManagers (a pid-reuse guard).
_THIS_PROCESS_STARTED_AT = _process_started_at()
#: Linux starttime in clock ticks (immune to boot_time drift after VM freeze/restore); None elsewhere.
_THIS_PROCESS_START_TICKS = proc_start_ticks()


def _process_alive(pid: Optional[int], started_at: Optional[float], start_ticks: Optional[int] = None) -> bool:
    """True unless ``pid`` is provably gone or was recycled by a younger process.

    Unknown (no psutil, access denied) counts as alive: recovery must never
    declare a job of a still-running worker dead.
    """

    if not pid:
        return False
    try:
        import psutil
    except ImportError:
        return True
    try:
        proc = psutil.Process(int(pid))
        if not same_process(proc, started_at, start_ticks, tolerance_sec=_PROCESS_START_TOLERANCE_SEC):
            return False
        return proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except Exception:  # noqa: BLE001 - AccessDenied & co: cannot prove it is dead
        return True


def _stop_processes(victims: list[Any], *, force: bool) -> None:
    """Terminate ``victims`` (psutil processes), then kill whoever survives 3 s; ``force`` kills at once."""

    import psutil

    pending = list(victims)
    if not force:
        for victim in pending:
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                victim.terminate()
        _gone, pending = psutil.wait_procs(pending, timeout=3.0)
    for victim in pending:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            victim.kill()


def _terminate_process_tree(
    pid: Optional[int], started_at: Optional[float], *, force: bool = False, start_ticks: Optional[int] = None
) -> None:
    """Best-effort kill of ``pid`` and its descendants (pytest-xdist workers),
    only when ``pid`` still is the process we recorded."""

    if not pid:
        return
    try:
        import psutil

        proc = psutil.Process(int(pid))
        if not same_process(proc, started_at, start_ticks, tolerance_sec=_PROCESS_START_TOLERANCE_SEC):
            return
        _stop_processes([*proc.children(recursive=True), proc], force=force)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not terminate process tree of pid %s: %s", pid, exc)


class _ProcessTree:
    """The runner process and every descendant seen while it lived (USR-183).

    Killing only the top process is not enough: once the runner dies its pytest-xdist workers are
    reparented, can no longer be found through the runner, and keep the stdout pipe (and the suite
    lock) alive. Snapshots taken while the runner is alive keep them reachable; psutil's process
    identity includes the creation time, so a recycled pid is never killed by mistake.
    """

    def __init__(self, pid: Optional[int], started_at: Optional[float], start_ticks: Optional[int] = None) -> None:
        self.pid = int(pid) if pid else None
        self.started_at = started_at
        self.start_ticks = start_ticks
        self._known: Dict[int, Any] = {}
        #: Linux starttime of each known process, to tell it from a recycled pid without create_time.
        self._ticks: Dict[int, Optional[int]] = {}
        self._lock = threading.Lock()

    def refresh(self) -> None:
        """Add the runner and its current descendants to the known set (never raises)."""

        if not self.pid:
            return
        try:
            import psutil

            root = psutil.Process(self.pid)
            if not same_process(root, self.started_at, self.start_ticks, tolerance_sec=_PROCESS_START_TOLERANCE_SEC):
                return
            found = {proc.pid: proc for proc in [root, *root.children(recursive=True)]}
            found_ticks = {pid: proc_start_ticks(pid) for pid in found}
        except Exception as exc:  # noqa: BLE001 - runner already gone, access denied, psutil missing
            logger.debug("Could not snapshot process tree of pid %s: %s", self.pid, exc)
            return
        with self._lock:
            self._known.update(found)
            self._ticks.update(found_ticks)

    def cpu_seconds(self) -> Optional[float]:
        """Total CPU seconds (user+system) of the live known processes, ``None`` if unavailable."""

        self.refresh()
        with self._lock:
            known = list(self._known.values())
        total, seen = 0.0, False
        for proc in known:
            try:
                times = proc.cpu_times()
                total += float(times.user) + float(times.system)
                seen = True
            except Exception:  # noqa: BLE001 - vanished or inaccessible
                continue
        return total if seen else None

    def kill(self, *, force: bool = True) -> int:
        """Stop every still-running process of the tree; returns how many were targeted."""

        self.refresh()
        with self._lock:
            known = list(self._known.values())
            ticks = dict(self._ticks)
        victims: list[Any] = []
        for proc in known:
            try:
                if proc.pid == os.getpid():
                    continue
                recorded = ticks.get(proc.pid)
                # psutil's is_running() compares create_time, which drifts with boot_time on Linux.
                running = proc_start_ticks(proc.pid) == recorded if recorded is not None else proc.is_running()
                if running:
                    victims.append(proc)
            except Exception:  # noqa: BLE001 - vanished or inaccessible
                continue
        if victims:
            try:
                _stop_processes(victims, force=force)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not stop process tree of pid %s: %s", self.pid, exc)
        return len(victims)


@dataclass
class HarnessJob:
    """One remote-dispatched harness run: queued -> running -> done|failed|cancelled."""

    job_id: str
    candidate_sha: str
    tree_sha: str
    quick: bool
    include_holdout: bool
    requesting_host: str
    ref_name: str
    #: USR-342: optional client-chosen idempotency key (candidate_sha + config_hash); a live job with the
    #: same key is returned by ``submit`` instead of creating a duplicate.
    client_dispatch_key: str = ""
    profile: str = "full"
    status: str = "queued"  # queued | running | done | failed | cancelled
    log_chunks: list[str] = dataclass_field(default_factory=list)
    result_json: Optional[Dict[str, Any]] = None
    returncode: Optional[int] = None
    error: Optional[str] = None
    #: Machine-readable cause of a ``failed`` job that is NOT a test verdict (USR-162).
    error_code: Optional[str] = None
    worktree_path: Optional[Path] = None
    process: Optional["subprocess.Popen[str]"] = None
    cancel_requested: bool = False
    #: Set when the worker itself ends the job (restart); the run thread must not overwrite that verdict.
    interrupted: bool = False
    #: Set by the stall detector (USR-344) with the reason the running job was declared lost.
    stalled_reason: Optional[str] = None
    created_at: float = dataclass_field(default_factory=time.time)
    updated_at: float = dataclass_field(default_factory=time.time)
    #: Process that owns the job (pid + start time): a dead owner means an orphaned job.
    owner_pid: int = dataclass_field(default_factory=os.getpid)
    owner_started_at: float = dataclass_field(default_factory=lambda: _THIS_PROCESS_STARTED_AT)
    owner_start_ticks: Optional[int] = dataclass_field(default_factory=lambda: _THIS_PROCESS_START_TICKS)
    child_pid: Optional[int] = None
    child_started_at: Optional[float] = None
    child_start_ticks: Optional[int] = None
    #: Runner + descendants snapshot (USR-183); in memory only, never persisted.
    process_tree: Optional[_ProcessTree] = dataclass_field(default=None, repr=False)
    lock: threading.Lock = dataclass_field(default_factory=threading.Lock)
    log_fh: Any = dataclass_field(default=None, repr=False)

    def append_log(self, text: str) -> None:
        with self.lock:
            self.log_chunks.append(text)

    def log_slice(self, offset: int) -> tuple[str, int]:
        with self.lock:
            full = "".join(self.log_chunks)
        return full[offset:], len(full)

    def is_terminal(self) -> bool:
        return self.status in ("done", "failed", "cancelled")

    def to_record(self) -> Dict[str, Any]:
        """JSON-able persisted form (the log itself lives in ``logs/<job_id>.log``)."""

        return {
            "job_id": self.job_id,
            "candidate_sha": self.candidate_sha,
            "tree_sha": self.tree_sha,
            "quick": self.quick,
            "include_holdout": self.include_holdout,
            "requesting_host": self.requesting_host,
            "ref_name": self.ref_name,
            "client_dispatch_key": self.client_dispatch_key,
            "profile": self.profile,
            "status": self.status,
            "result_json": self.result_json,
            "returncode": self.returncode,
            "error": self.error,
            "error_code": self.error_code,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "owner_pid": self.owner_pid,
            "owner_started_at": self.owner_started_at,
            "owner_start_ticks": self.owner_start_ticks,
            "child_pid": self.child_pid,
            "child_started_at": self.child_started_at,
            "child_start_ticks": self.child_start_ticks,
            "worktree_path": str(self.worktree_path) if self.worktree_path else None,
        }

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "HarnessJob":
        worktree = record.get("worktree_path")
        return cls(
            job_id=str(record["job_id"]),
            candidate_sha=str(record.get("candidate_sha", "")),
            tree_sha=str(record.get("tree_sha", "")),
            quick=bool(record.get("quick", True)),
            include_holdout=bool(record.get("include_holdout", False)),
            requesting_host=str(record.get("requesting_host", "unknown")),
            ref_name=str(record.get("ref_name", "")),
            client_dispatch_key=str(record.get("client_dispatch_key") or ""),
            profile=(str(record.get("profile") or "full") if str(record.get("profile") or "full") in ("full", "pr") else "full"),
            status=str(record.get("status", "failed")),
            result_json=record.get("result_json"),
            returncode=record.get("returncode"),
            error=record.get("error"),
            error_code=record.get("error_code"),
            worktree_path=Path(worktree) if worktree else None,
            created_at=float(record.get("created_at") or time.time()),
            updated_at=float(record.get("updated_at") or time.time()),
            owner_pid=int(record.get("owner_pid") or 0),
            owner_started_at=float(record.get("owner_started_at") or 0.0),
            owner_start_ticks=record.get("owner_start_ticks"),
            child_pid=record.get("child_pid"),
            child_started_at=record.get("child_started_at"),
            child_start_ticks=record.get("child_start_ticks"),
        )


class JobManager:
    """Single FIFO worker thread executing one harness job at a time on this
    node (the runner's own machine-wide `suite_lock` also serialises any
    OTHER pytest/harness invocation on the box against these jobs)."""

    def __init__(self, root_path: Path, state_dir: Optional[Path] = None) -> None:
        self.root_path = root_path
        self.state_dir = state_dir or default_worker_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "logs").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "worktrees").mkdir(parents=True, exist_ok=True)
        (self.state_dir / JOBS_STATE_SUBDIR).mkdir(parents=True, exist_ok=True)
        #: Changes on every worker (re)start; lets a client tell that its job
        #: was submitted to a previous incarnation of this daemon (USR-162).
        self.instance_id = uuid.uuid4().hex
        self.started_at = time.time()
        self.jobs: Dict[str, HarnessJob] = {}
        self._jobs_lock = threading.Lock()
        self._persist_lock = threading.Lock()
        self._queue: "queue.Queue[str]" = queue.Queue()
        #: USR-344: called after a stalled job was closed, to restart the worker (wired by ``create_worker_app``).
        self.on_stall_restart: Optional[Any] = None
        self._recover_persisted_jobs()
        self._worker_thread = threading.Thread(
            target=self._worker_loop, daemon=True, name="darkfac-worker-jobs"
        )
        self._worker_thread.start()

    # --- persistence + recovery (USR-162) -------------------------------------

    def _jobs_dir(self) -> Path:
        return self.state_dir / JOBS_STATE_SUBDIR

    def _log_path(self, job_id: str) -> Path:
        return self.state_dir / "logs" / f"{job_id}.log"

    def _persist(self, job: HarnessJob) -> None:
        """Atomically write the job record. Never raises: persistence is
        evidence, it must not be able to fail a job."""

        try:
            job.updated_at = time.time()
            path = self._jobs_dir() / f"{job.job_id}.json"
            tmp_path = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
            payload = json.dumps(job.to_record(), ensure_ascii=False)
            with self._persist_lock:
                tmp_path.write_text(payload, encoding="utf-8")
                os.replace(tmp_path, path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not persist state of job %s: %s", job.job_id, exc)

    def _register(self, job: HarnessJob) -> None:
        with self._jobs_lock:
            self.jobs[job.job_id] = job
        self._persist(job)

    def _set_status(self, job: HarnessJob, status: str, **fields: Any) -> None:
        """Move ``job`` to ``status`` (plus extra fields) and persist the transition.

        A job the worker already closed itself (``interrupted``) keeps that verdict.
        """

        if job.interrupted and job.is_terminal():
            return
        for name, value in fields.items():
            setattr(job, name, value)
        job.status = status
        self._persist(job)
        if job.is_terminal():
            self._close_log(job)

    def _append_log(self, job: HarnessJob, text: str) -> None:
        """Append to the in-memory log AND the on-disk log, flushed per call, so
        a crash/restart still leaves the evidence gathered so far."""

        job.append_log(text)
        try:
            if job.log_fh is None:
                job.log_fh = open(self._log_path(job.job_id), "a", encoding="utf-8")  # noqa: SIM115 - closed on terminal
            job.log_fh.write(text)
            job.log_fh.flush()
        except (OSError, ValueError) as exc:
            logger.debug("Could not write log of job %s: %s", job.job_id, exc)

    def _close_log(self, job: HarnessJob) -> None:
        fh, job.log_fh = job.log_fh, None
        if fh is not None:
            with contextlib.suppress(OSError, ValueError):
                fh.close()

    def _recover_persisted_jobs(self) -> None:
        """Load job records written by previous worker processes.

        Terminal records come back as they are (the result stays queryable).
        A queued/running record whose owner process is gone is closed as a
        structured ``worker_restarted`` failure (its log is kept) and its child
        process tree is terminated. Its worktree is PRESERVED: the owner may
        still be alive on a frozen/restored VM and still be using it. Only the
        worktrees of OLD terminal jobs are removed (``WORKTREE_GC_MIN_AGE_SEC``).
        Records whose owner is still alive belong to another live manager and
        are left strictly alone.
        """

        try:
            record_paths = sorted(
                self._jobs_dir().glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True
            )[: JOB_LOG_KEEP * 2]
        except OSError:
            return
        for record_path in record_paths:
            try:
                record = json.loads(record_path.read_text(encoding="utf-8"))
                job = HarnessJob.from_record(record)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.warning("Ignoring unreadable job record %s: %s", record_path.name, exc)
                continue
            if not job.is_terminal():
                if _process_alive(job.owner_pid, job.owner_started_at, job.owner_start_ticks):
                    continue  # owned by a live worker process: not ours to touch
                self._close_orphan(job)
            try:
                log_text = self._log_path(job.job_id).read_text(encoding="utf-8", errors="replace")
            except OSError:
                log_text = ""
            if log_text:
                job.log_chunks.append(log_text)
            with self._jobs_lock:
                self.jobs.setdefault(job.job_id, job)
            self._gc_old_terminal_worktree(job)

    def _gc_old_terminal_worktree(self, job: HarnessJob) -> None:
        """Remove the worktree of a terminal job only when its record is old enough."""

        if not job.is_terminal() or job.worktree_path is None or not job.worktree_path.exists():
            return
        if time.time() - job.updated_at < WORKTREE_GC_MIN_AGE_SEC:
            return
        with contextlib.suppress(Exception):
            self._cleanup_worktree(job)

    def _close_orphan(self, job: HarnessJob) -> None:
        was = job.status
        _terminate_process_tree(job.child_pid, job.child_started_at, start_ticks=job.child_start_ticks)
        message = (
            f"worker process (pid {job.owner_pid}) ended while the job was {was}; "
            f"job state recovered by worker instance {self.instance_id} "
            f"(started {time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(self.started_at))}). "
            "The test run did not finish: no verdict exists for this job."
        )
        job.status = "failed"
        job.error_code = ERROR_CODE_WORKER_RESTARTED
        job.error = message
        job.interrupted = True
        self._persist(job)
        try:
            with open(self._log_path(job.job_id), "a", encoding="utf-8") as fh:
                fh.write(f"[WORKER {ERROR_CODE_WORKER_RESTARTED}] {message}\n")
        except OSError as exc:
            logger.debug("Could not append recovery note to log of job %s: %s", job.job_id, exc)
        # The worktree is deliberately NOT removed here (see _recover_persisted_jobs).
        logger.warning("Recovered orphaned job %s (%s -> failed/%s)", job.job_id, was, job.error_code)

    def mark_interrupted(self, reason: str) -> list[str]:
        """Close every queued/running job as ``worker_restarted`` because the
        worker is about to exit (``POST /system/restart``). The job child is
        terminated (not left orphaned holding the suite lock). Returns the ids."""

        with self._jobs_lock:
            active = [job for job in self.jobs.values() if job.status in ("queued", "running")]
        closed: list[str] = []
        for job in active:
            message = f"worker restarting ({reason}); the test run was interrupted and has no verdict"
            self._append_log(job, f"[WORKER {ERROR_CODE_WORKER_RESTARTED}] {message}\n")
            process = job.process
            job.interrupted = True
            self._set_status(job, "failed", error_code=ERROR_CODE_WORKER_RESTARTED, error=message)
            if job.process_tree is not None:
                # USR-183: also when the runner already exited, its leftover descendants hold the pipe.
                job.process_tree.kill(force=False)
            elif process is not None and process.poll() is None:
                # Descendants first: once the runner dies, its pytest-xdist workers are orphans.
                _terminate_process_tree(job.child_pid, job.child_started_at, start_ticks=job.child_start_ticks)
            if process is not None and process.poll() is None:
                with contextlib.suppress(Exception):
                    process.terminate()
            closed.append(job.job_id)
        return closed

    # --- introspection for /health -----------------------------------------

    def is_busy(self) -> bool:
        with self._jobs_lock:
            return any(job.status == "running" for job in self.jobs.values())

    def queue_length(self) -> int:
        with self._jobs_lock:
            return sum(1 for job in self.jobs.values() if job.status in ("queued", "running"))

    # --- submit / status / cancel -------------------------------------------

    def submit(self, bundle_bytes: bytes, metadata: Dict[str, Any]) -> tuple[int, Dict[str, Any]]:
        candidate_sha = str(metadata.get("candidate_sha", "")).strip().lower()
        if not re.fullmatch(r"[0-9a-f]{7,64}", candidate_sha or ""):
            return 400, {"error": "invalid or missing candidate_sha"}

        profile = str(metadata.get("profile") or "full").strip().lower()
        if profile not in ("full", "pr"):
            return 400, {"error": f"invalid profile: {profile}"}

        dispatch_key = str(metadata.get("client_dispatch_key") or "").strip()[:200]
        existing = self._live_job_for_key(dispatch_key)
        if existing is not None:
            return 200, self._submit_body(existing, deduplicated=True)

        bundle_path = self.state_dir / f"bundle-{uuid.uuid4().hex}.bundle"
        bundle_path.write_bytes(bundle_bytes)
        try:
            # `git bundle verify` fails BOTH for a genuinely corrupt bundle
            # AND for a well-formed *thin* bundle whose prerequisite commits
            # this repo doesn't have yet -- the two are indistinguishable
            # from the exit code alone. Don't hard-reject here: fall through
            # to the actual fetch attempt below, which fails the same way
            # for both cases and is handled uniformly (retry after `git
            # fetch origin`, else 409 so the client resends a full bundle).
            verify = subprocess.run(
                ["git", "bundle", "verify", str(bundle_path)],
                cwd=str(self.root_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if verify.returncode != 0:
                logger.info("git bundle verify (non-fatal, may just be thin): %s", verify.stderr.strip()[:500])

            ref_name = f"refs/darkfac/validate/{candidate_sha}"
            fetch = subprocess.run(
                ["git", "fetch", str(bundle_path), f"HEAD:{ref_name}"],
                cwd=str(self.root_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if fetch.returncode != 0:
                subprocess.run(
                    ["git", "fetch", "origin"],
                    cwd=str(self.root_path),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                fetch_retry = subprocess.run(
                    ["git", "fetch", str(bundle_path), f"HEAD:{ref_name}"],
                    cwd=str(self.root_path),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if fetch_retry.returncode != 0:
                    return 409, {
                        "missing_prerequisites": True,
                        "detail": fetch_retry.stderr.strip()[:500],
                    }
        finally:
            with contextlib.suppress(OSError):
                bundle_path.unlink()

        job = HarnessJob(
            job_id=uuid.uuid4().hex,
            candidate_sha=candidate_sha,
            tree_sha=str(metadata.get("tree_sha", "")),
            quick=bool(metadata.get("quick", True)),
            include_holdout=bool(metadata.get("include_holdout", False)),
            requesting_host=str(metadata.get("requesting_host", "unknown")),
            ref_name=ref_name,
            client_dispatch_key=dispatch_key,
            profile=profile,
        )
        with self._jobs_lock:
            existing = self._live_job_for_key(dispatch_key, locked=True)
            if existing is None:
                self.jobs[job.job_id] = job
        if existing is not None:
            return 200, self._submit_body(existing, deduplicated=True)
        self._persist(job)
        self._queue.put(job.job_id)
        logger.info(
            "Queued harness job %s for candidate %s (from %s)",
            job.job_id, candidate_sha[:12], job.requesting_host,
        )
        return 200, self._submit_body(job)

    def _submit_body(self, job: HarnessJob, *, deduplicated: bool = False) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "job_id": job.job_id,
            "worker_instance_id": self.instance_id,
            "worker_started_at": self.started_at,
        }
        if deduplicated:
            body["deduplicated"] = True
        return body

    def _live_job_for_key(self, key: str, *, locked: bool = False) -> Optional[HarnessJob]:
        """USR-342: the queued/running job submitted with ``key``, if any (``None`` for an empty key)."""

        if not key:
            return None

        def _find() -> Optional[HarnessJob]:
            for candidate in self.jobs.values():
                if candidate.client_dispatch_key == key and candidate.status in ("queued", "running"):
                    return candidate
            return None

        if locked:
            return _find()
        with self._jobs_lock:
            return _find()

    def status(self, job_id: str, offset: int) -> Optional[Dict[str, Any]]:
        """Read-only snapshot of a job. Takes only that job's own (short-held)
        log lock -- never ``_jobs_lock``, never disk, never a subprocess -- so
        the query path cannot stall behind a busy run (USR-162)."""

        job = self.jobs.get(job_id)
        if job is None:
            return None
        log_chunk, next_offset = job.log_slice(offset)
        return {
            "job_id": job.job_id,
            "status": job.status,
            "log_chunk": log_chunk,
            "next_offset": next_offset,
            "result_json": job.result_json,
            "returncode": job.returncode,
            "error": job.error,
            "error_code": job.error_code,
            "worker_instance_id": self.instance_id,
        }

    def not_found_body(self, job_id: str) -> Dict[str, Any]:
        """Structured body of the 404 for an id this worker has no record of."""

        return {
            "detail": "job not found",
            "error_code": ERROR_CODE_JOB_NOT_FOUND,
            "job_id": job_id,
            "worker_instance_id": self.instance_id,
            "worker_started_at": self.started_at,
        }

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None:
            return False
        job.cancel_requested = True
        if job.status == "queued":
            self._set_status(job, "cancelled")
        process = job.process
        if process is not None and process.poll() is None:
            with contextlib.suppress(Exception):
                process.terminate()
        return True

    # --- worker thread --------------------------------------------------------

    def _worker_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            job = self.jobs.get(job_id)
            if job is None:
                continue
            if job.cancel_requested:
                self._set_status(job, "cancelled")
                continue
            try:
                self._run_job(job)
            except BaseException as exc:  # noqa: BLE001 - the worker thread must never die silently
                logger.error("Unhandled error running job %s: %s", job_id, exc, exc_info=True)
                self._set_status(job, "failed", error=str(exc), error_code=ERROR_CODE_WORKER_INTERNAL)

    def _run_job(self, job: HarnessJob) -> None:
        self._set_status(job, "running")
        worktree_path = self.state_dir / "worktrees" / job.job_id
        job.worktree_path = worktree_path
        self._persist(job)

        try:
            add = subprocess.run(
                ["git", "worktree", "add", "--detach", str(worktree_path), job.ref_name],
                cwd=str(self.root_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if add.returncode != 0:
                error = f"git worktree add failed: {add.stderr.strip()[:1000]}"
                self._append_log(job, error)
                self._set_status(job, "failed", error=error, error_code=ERROR_CODE_WORKER_SETUP)
                return

            # Only a worktree that really existed after `git worktree add` can later "disappear".
            worktree_was_created = worktree_path.exists()
            self._sync_requirements(worktree_path, job)

            cmd, timeout_sec = _job_command_and_timeout(worktree_path, job)
            cmd = _wrap_with_sigterm_probe(cmd, worktree_path)
            env = dict(os.environ)
            env["DARKFAC_HARNESS_WORKER_JOB"] = "1"
            # Stream step output to the client as it happens instead of in
            # block-buffered bursts (stdout is a pipe here, not a console).
            env["PYTHONUNBUFFERED"] = "1"

            cmd, priority_kwargs = apply_child_priority(cmd)
            process = subprocess.Popen(
                cmd,
                cwd=str(worktree_path),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **priority_kwargs,
            )
            job_started_monotonic = time.monotonic()
            job.process = process
            child_pid = getattr(process, "pid", None)
            if isinstance(child_pid, int):
                # Recorded so a successor worker can reap an orphaned run (USR-162).
                job.child_pid = child_pid
                job.child_started_at = _process_started_at(child_pid)
                job.child_start_ticks = proc_start_ticks(child_pid)
            tree = _ProcessTree(job.child_pid, job.child_started_at, job.child_start_ticks)
            job.process_tree = tree
            self._persist(job)
            deadline = _JobDeadline(timeout_sec)
            stop_watchdog = threading.Event()
            stall = _StallDetector(_job_stall_sec())

            def _watchdog() -> None:
                last_snapshot = float("-inf")
                last_cpu: Optional[tuple[float, float]] = None
                while not stop_watchdog.wait(JOB_WATCHDOG_POLL_SEC):
                    if time.monotonic() - last_snapshot >= JOB_TREE_SNAPSHOT_SEC:
                        last_snapshot = time.monotonic()
                        tree.refresh()
                        cpu_now = tree.cpu_seconds()
                        percent: Optional[float] = None
                        if cpu_now is not None:
                            if last_cpu is not None and last_snapshot > last_cpu[0]:
                                percent = max(0.0, cpu_now - last_cpu[1]) / (last_snapshot - last_cpu[0]) * 100.0
                            last_cpu = (last_snapshot, cpu_now)
                        if stall.check(percent):
                            job.stalled_reason = (
                                f"job made no progress (no log output, CPU < {JOB_STALL_CPU_PERCENT:g}%) "
                                f"for {_job_stall_sec():g}s"
                            )
                            tree.kill(force=True)
                            with contextlib.suppress(Exception):
                                process.kill()
                            return
                    if job.cancel_requested or deadline.expired():
                        # USR-183: the whole tree, not just the runner (xdist workers keep the pipe open).
                        tree.kill(force=True)
                        with contextlib.suppress(Exception):
                            process.kill()
                        return

            def _pump_output() -> None:
                stream = process.stdout
                if stream is None:
                    return
                try:
                    for line in stream:
                        self._append_log(job, line)
                        stall.note_output()
                        extended = deadline.extend_for_line(line)
                        if extended > 0.0:
                            self._append_log(
                                job,
                                f"[WORKER] job deadline extended by {extended:.1f}s (suite_lock queue time)\n",
                            )
                except (OSError, ValueError) as exc:  # pipe broken or closed under us
                    logger.debug("Log reader of job %s stopped: %s", job.job_id, exc)

            watchdog = threading.Thread(target=_watchdog, daemon=True)
            watchdog.start()
            # The reader runs in its own thread: if the runner is gone but a grandchild still holds
            # the pipe, this thread must not block on it forever (USR-183).
            reader = threading.Thread(target=_pump_output, daemon=True, name=f"darkfac-job-log-{job.job_id}")
            reader.start()
            try:
                process.wait()
                reader.join(JOB_PIPE_DRAIN_GRACE_SEC)
                if reader.is_alive():
                    leftovers = tree.kill(force=True)
                    self._append_log(
                        job,
                        f"[WORKER] output pipe still open {JOB_PIPE_DRAIN_GRACE_SEC:g}s after the runner exited; "
                        f"terminated {leftovers} leftover process(es)\n",
                    )
                    reader.join(JOB_PIPE_DRAIN_GRACE_SEC)
                    if reader.is_alive():
                        self._append_log(job, "[WORKER] output pipe still open; stopped reading it\n")
            finally:
                stop_watchdog.set()

            if job.interrupted:
                return  # the worker closed this job itself (restart); keep that verdict

            lost_reason = self._lost_underfoot_reason(job, worktree_path, expect_worktree=worktree_was_created)
            if lost_reason is not None:
                # Another worker instance closed the job as worker_restarted: the outcome of this run is
                # not a verdict.
                job.interrupted = True
                self._append_log(job, f"[WORKER {ERROR_CODE_WORKER_RESTARTED}] {lost_reason}\n")
                self._set_status(job, "failed", error=lost_reason, error_code=ERROR_CODE_WORKER_RESTARTED)
                return

            if job.stalled_reason is not None:
                self._report_stall(job, job.stalled_reason)
                return

            if job.cancel_requested:
                self._set_status(job, "cancelled", returncode=process.returncode)
                return

            full_log = "".join(job.log_chunks)
            result_json = _extract_harness_result(full_log)
            kill_reason = classify_signal_kill(
                process.returncode, result_json, full_log, time.monotonic() - job_started_monotonic
            )
            if kill_reason is not None:
                self._append_log(
                    job,
                    f"[WORKER {ERROR_CODE_WORKER_SIGNAL_KILLED}] {kill_reason}; "
                    f"runner returncode={process.returncode}\n",
                )
                self._set_status(
                    job,
                    "failed",
                    returncode=process.returncode,
                    error=kill_reason,
                    error_code=ERROR_CODE_WORKER_SIGNAL_KILLED,
                )
                return
            self._set_status(
                job,
                "done" if process.returncode == 0 and result_json is not None else "failed",
                returncode=process.returncode,
                result_json=result_json,
            )
        except Exception as exc:  # noqa: BLE001
            self._append_log(job, f"[WORKER ERROR] {exc}")
            self._set_status(job, "failed", error=str(exc), error_code=ERROR_CODE_WORKER_INTERNAL)
        finally:
            self._cleanup_worktree(job)
            self._prune_old_job_logs()

    def _report_stall(self, job: HarnessJob, reason: str) -> None:
        """USR-344: close a stalled job as lost (retried by the dispatcher), record the event, alert, restart."""

        self._append_log(job, f"[WORKER {ERROR_CODE_JOB_LOST_ON_WORKER}] {reason}; worker is restarting\n")
        self._set_status(job, "failed", error=reason, error_code=ERROR_CODE_JOB_LOST_ON_WORKER)
        logger.error("Job %s declared lost: %s", job.job_id, reason)
        event = {"event": "worker_job_stalled", "job_id": job.job_id, "reason": reason, "at": time.time()}
        with contextlib.suppress(Exception):
            with open(self.state_dir / "worker_events.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event) + "\n")
        try:
            from core.line.stage_grill import default_telegram_sender

            sender = default_telegram_sender()
            if sender is not None:
                sender(f"Worker de teste: job {job.job_id} perdido ({reason}). Reiniciando; o dispatcher reenfileira.", [])
        except Exception as exc:  # noqa: BLE001 - alerting must never break recovery
            logger.warning("Stall alert failed: %s", exc)
        callback = self.on_stall_restart
        if callback is not None:
            with contextlib.suppress(Exception):
                callback()

    def _lost_underfoot_reason(
        self, job: HarnessJob, worktree_path: Path, *, expect_worktree: bool = True
    ) -> Optional[str]:
        """Why this job's run cannot be trusted (or ``None``): its worktree is gone (only when it was
        expected to exist), or the on-disk record was closed as ``worker_restarted`` by a successor
        worker instance."""

        if expect_worktree and not worktree_path.exists():
            return f"worktree {worktree_path} disappeared while the job ran; the test run has no verdict"
        try:
            record = json.loads((self._jobs_dir() / f"{job.job_id}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (
            isinstance(record, dict)
            and record.get("status") == "failed"
            and record.get("error_code") == ERROR_CODE_WORKER_RESTARTED
        ):
            return "another worker instance recovered this job as worker_restarted; the test run has no verdict"
        return None

    def _cleanup_worktree(self, job: HarnessJob) -> None:
        if job.worktree_path is not None and job.worktree_path.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(job.worktree_path)],
                cwd=str(self.root_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        subprocess.run(
            ["git", "update-ref", "-d", job.ref_name],
            cwd=str(self.root_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def _prune_old_job_logs(self) -> None:
        logs_dir = self.state_dir / "logs"
        try:
            log_files = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return
        for stale in log_files[JOB_LOG_KEEP:]:
            with contextlib.suppress(OSError):
                stale.unlink()
            with contextlib.suppress(OSError):
                (self._jobs_dir() / f"{stale.stem}.json").unlink()

    def _sync_requirements(self, worktree_path: Path, job: HarnessJob) -> None:
        """HF-27-11: Ensure worker venv dependencies match worktree requirements.txt."""
        req_file = worktree_path / "requirements.txt"
        if not req_file.exists():
            return
        try:
            content = req_file.read_bytes()
            current_hash = hashlib.sha256(content).hexdigest()
            hash_file = self.state_dir / ".requirements.sha256"
            if hash_file.exists() and hash_file.read_text(encoding="utf-8").strip() == current_hash:
                return
            logger.info("Requirements change detected in job %s. Installing dependencies...", job.job_id)
            res = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "-r", str(req_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
            )
            if res.returncode == 0:
                hash_file.write_text(current_hash, encoding="utf-8")
                logger.info("Successfully updated requirements for job %s", job.job_id)
            else:
                warn_msg = f"[WORKER WARNING] Failed to install requirements (exit {res.returncode}): {res.stderr.strip()[:500]}"
                logger.warning(warn_msg)
                job.append_log(warn_msg + "\n")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error syncing requirements in job %s: %s", job.job_id, exc)


def _safe_is_file(path: Path) -> bool:
    """Safely check if a path is a file without raising PermissionError on Windows."""
    try:
        return path.is_file()
    except (OSError, PermissionError):
        return False


def find_codex_binary() -> Optional[str]:
    """Locate official Codex CLI executable on Windows or Linux."""
    executable = shutil.which("codex") or shutil.which("codex.cmd") or shutil.which("codex.exe")
    if executable:
        return executable
    user_profile = Path.home()

    # 1. Inspect ~/.codex/config.toml for explicit CODEX_CLI_PATH
    config_toml = user_profile / ".codex" / "config.toml"
    if _safe_is_file(config_toml):
        try:
            for line in config_toml.read_text(encoding="utf-8", errors="replace").splitlines():
                if "CODEX_CLI_PATH" in line and "=" in line:
                    parts = line.split("=", 1)
                    raw_val = parts[1].strip().strip("'\"")
                    if raw_val:
                        candidate_p = Path(raw_val)
                        if _safe_is_file(candidate_p):
                            return str(candidate_p)
        except Exception as exc:
            logger.debug("Failed reading ~/.codex/config.toml: %s", exc)

    # 2. Check AppData/Local/OpenAI/Codex/bin/*/codex.exe
    openai_bin = user_profile / "AppData" / "Local" / "OpenAI" / "Codex" / "bin"
    try:
        if openai_bin.is_dir():
            for p in openai_bin.glob("*/codex.exe"):
                if _safe_is_file(p):
                    return str(p)
    except Exception as exc:
        logger.debug("Error probing OpenAI Codex bin dir: %s", exc)

    # 3. Known standard install locations
    candidates = [
        user_profile / ".codex" / "environment" / "bin" / "codex.cmd",
        user_profile / ".codex" / ".sandbox-bin" / "codex.exe",
        user_profile / ".codex" / "plugins" / ".plugin-appserver" / "codex.exe",
    ]
    for c in candidates:
        if _safe_is_file(c):
            return str(c)
    return None


def find_grok_binary() -> Optional[str]:
    """Locate official Grok CLI executable on Windows or Linux."""
    executable = shutil.which("grok") or shutil.which("grok.exe")
    if executable:
        return executable
    user_profile = Path.home()
    candidates = [
        user_profile / ".grok" / "bin" / "grok.exe",
        user_profile / ".grok" / "bin" / "grok.EXE",
    ]
    for c in candidates:
        if _safe_is_file(c):
            return str(c)
    return None


def find_antigravity_binary() -> Optional[str]:
    """Locate Antigravity CLI executable or agentapi wrapper on Windows or Linux."""
    executable = shutil.which("agentapi") or shutil.which("agentapi.bat")
    if executable:
        return executable
    user_profile = Path.home()
    candidates = [
        user_profile / ".gemini" / "antigravity" / "bin" / "agentapi.bat",
        user_profile / "AppData" / "Roaming" / "Antigravity" / "bin" / "agy-node.cmd",
        user_profile / "AppData" / "Local" / "Programs" / "antigravity" / "resources" / "bin" / "language_server.exe",
    ]
    for c in candidates:
        if _safe_is_file(c):
            return str(c)
    return None


def find_claude_binary() -> Optional[str]:
    """Locate the newest installed Claude Code CLI executable on Windows or Linux."""
    from core.usage.adapters import ClaudeCodeAccountAdapter

    return ClaudeCodeAccountAdapter._find_claude()


def _has_claude_binary() -> bool:
    """Cheap existence check for /health without spawning `--version` subprocesses."""
    from core.usage.adapters import ClaudeCodeAccountAdapter

    return bool(ClaudeCodeAccountAdapter._claude_candidates(rank=False))


def find_deepseek_binary() -> Optional[str]:
    """Locate DeepSeek CLI executable on Windows or Linux."""
    executable = shutil.which("deepseek") or shutil.which("deepseek.exe")
    if executable:
        return executable
    user_profile = Path.home()
    candidates = [
        user_profile / ".deepseek" / "bin" / "deepseek.exe",
    ]
    for c in candidates:
        if _safe_is_file(c):
            return str(c)
    return None


def get_available_harnesses() -> list[str]:
    """Return list of supported AI harnesses installed and ready on this node."""
    available: list[str] = []
    finders = [
        ("codex", find_codex_binary),
        ("grok", find_grok_binary),
        ("antigravity", find_antigravity_binary),
        ("claude", _has_claude_binary),
        ("deepseek", find_deepseek_binary),
    ]
    for name, fn in finders:
        try:
            if fn():
                available.append(name)
        except Exception as exc:
            logger.warning("Error detecting %s harness on this host: %s", name, exc)
    return available



def _port_is_free(host: str, port: int) -> bool:
    """True when ``host:port`` can be bound right now (nobody is listening on it)."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        if sys.platform != "win32":
            # Like uvicorn: a TIME_WAIT leftover must not look like a live listener. Never on
            # Windows, where SO_REUSEADDR would let the probe bind over a live listener.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def _port_wait_timeout_sec() -> float:
    """Seconds the restart helper waits for the old listener (``DARKFAC_WORKER_PORT_WAIT_SEC``, default 60)."""
    raw = os.environ.get(ENV_WORKER_PORT_WAIT_SEC, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_PORT_WAIT_SEC
    except ValueError:
        return DEFAULT_PORT_WAIT_SEC
    return value if value > 0 else DEFAULT_PORT_WAIT_SEC


def _poll_port_free(
    host: str, port: int, timeout_sec: float, *, sleep: Any = time.sleep, clock: Any = time.monotonic
) -> bool:
    """Poll :func:`_port_is_free` with exponential backoff (0.25 s -> 2 s) for up to ``timeout_sec``."""
    deadline = clock() + timeout_sec
    delay = PORT_WAIT_INITIAL_DELAY_SEC
    while True:
        if _port_is_free(host, port):
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        sleep(min(delay, remaining))
        delay = min(delay * 1.5, PORT_WAIT_MAX_DELAY_SEC)


def _worker_answers_health(port: int) -> bool:
    """True when a worker already answers ``GET /health`` on this machine's ``port``."""
    import http.client

    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        try:
            conn.request("GET", "/health")
            return conn.getresponse().status == 200
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - refused, timed out, not HTTP
        return False


def _reap_stale_worker_listener(port: int) -> int:
    """Terminate OTHER processes of this worker script that listen on ``port`` yet do not serve
    (a hung predecessor). Returns how many were terminated; never raises."""
    terminated = 0
    try:
        import psutil

        me = os.getpid()
        script = Path(__file__).name
        for conn in psutil.net_connections(kind="inet"):
            if conn.status != psutil.CONN_LISTEN or not conn.laddr or conn.laddr.port != port:
                continue
            if not conn.pid or conn.pid == me:
                continue
            try:
                proc = psutil.Process(conn.pid)
                if script not in " ".join(proc.cmdline()):
                    continue
                logger.warning("Terminating stale worker pid %s that still holds port %s", conn.pid, port)
                _terminate_process_tree(proc.pid, proc.create_time(), start_ticks=proc_start_ticks(proc.pid))
                terminated += 1
            except psutil.Error:
                continue
    except Exception as exc:  # noqa: BLE001 - psutil missing or net_connections denied
        logger.debug("Could not look for a stale worker on port %s: %s", port, exc)
    return terminated


def _wait_for_released_port(
    host: str, port: int, *, timeout_sec: Optional[float] = None, sleep: Any = time.sleep, clock: Any = time.monotonic
) -> bool:
    """Wait for the old HTTP listener to release its address (USR-186).

    Polls with backoff for ``DARKFAC_WORKER_PORT_WAIT_SEC`` (default 60 s; it used to give up after
    10 s and leave the worker down with ``[Errno 10048]``). If the port is still held: a worker that
    answers ``/health`` is already serving (nothing to relaunch -> False); a stale worker process
    that does not answer is terminated and the port is awaited once more.
    """
    limit = _port_wait_timeout_sec() if timeout_sec is None else timeout_sec
    if _poll_port_free(host, port, limit, sleep=sleep, clock=clock):
        return True
    if _worker_answers_health(port):
        logger.warning("Port %s is held by a worker that answers /health; nothing to relaunch", port)
        return False
    if _reap_stale_worker_listener(port) == 0:
        return False
    return _poll_port_free(host, port, PORT_REAP_SETTLE_SEC, sleep=sleep, clock=clock)


def _detached_popen_kwargs(root_path: Path) -> Dict[str, Any]:
    """Popen kwargs for a detached daemon child: no std handles and, explicitly, no inherited
    descriptors -- so the child can never keep this daemon's listening socket (port 8080) alive
    after this process exits (USR-186)."""
    kwargs: Dict[str, Any] = {"cwd": str(root_path), "stdin": subprocess.DEVNULL,
                              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                              "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    return kwargs


def _restart_after_exit(root_path: Path, host: str, port: int, node_id: str | None) -> None:
    """Run in a detached helper, after the previous daemon releases the port."""
    if not _wait_for_released_port(host, port):
        logger.error("Worker port %s remained occupied; refusing duplicate launch", port)
        return

    subp_kwargs = _detached_popen_kwargs(root_path)
    if sys.platform == "win32":
        task = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             "if (Get-ScheduledTask -TaskName 'DarkFac Test Worker' -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"],
            capture_output=True, cwd=str(root_path), stdin=subprocess.DEVNULL,
        )
        if task.returncode == 0:
            started = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", "Start-ScheduledTask -TaskName 'DarkFac Test Worker'"],
                capture_output=True, cwd=str(root_path),
            )
            if started.returncode == 0:
                return
            logger.warning("Scheduled Task start failed; relaunching worker directly")

    command = [sys.executable, str(Path(__file__).resolve()), "--host", host, "--port", str(port)]
    if node_id:
        command.extend(["--node-id", node_id])
    command.extend(["--project-root", str(root_path)])
    subprocess.Popen(command, **subp_kwargs)


def trigger_daemon_restart(root_path: Path, host: str = DEFAULT_WORKER_HOST,
                           port: int = DEFAULT_WORKER_PORT,
                           node_id: str | None = None) -> None:
    """Start a detached restart helper, then terminate this daemon."""
    def _deferred() -> None:
        time.sleep(1.0)
        subp_kwargs = _detached_popen_kwargs(root_path)
        command = [sys.executable, str(Path(__file__).resolve()), "--restart-wait", "--project-root", str(root_path),
                   "--host", host, "--port", str(port)]
        if node_id:
            command.extend(["--node-id", node_id])
        subprocess.Popen(command, **subp_kwargs)
        os._exit(0)

    t = threading.Thread(target=_deferred, daemon=True)
    t.start()


#: USR-196: where local copies of files that upstream stopped versioning are preserved.
WORKER_UPDATE_BACKUP_SUBDIR = Path(".factory") / "backups" / "worker_update"
_UPDATE_GIT_CHUNK = 50


def _git_capture(args: list[str], root_path: Path, subp_kwargs: Dict[str, Any]) -> Optional[str]:
    """Run ``git <args>`` without a shell; stdout on success, ``None`` on any failure."""
    try:
        res = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(root_path),
            timeout=60,
            **subp_kwargs,
        )
    except Exception:
        return None
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return None
    return res.stdout


def preserve_files_unversioned_upstream(root_path: Path, subp_kwargs: Optional[Dict[str, Any]] = None) -> list[str]:
    """Make ``git pull`` survive tracked files that upstream stopped versioning (USR-196).

    When upstream removes a file from the index (``git rm --cached`` + ``.gitignore``) while the
    worker checkout still tracks it with local modifications, ``git pull`` aborts with "would be
    overwritten by merge" and the node never converges. For exactly those files (deleted upstream
    since the merge base AND modified locally) this copies the working file to
    ``.factory/backups/worker_update/<timestamp>/<path>`` and only then restores it to ``HEAD`` so the
    pull can delete it. A file that stays versioned upstream is never touched, and a file whose copy
    fails is never discarded. Never raises; returns human-readable notes for the update output.
    """
    kwargs = subp_kwargs or {}
    notes: list[str] = []
    try:
        upstream = (_git_capture(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], root_path, kwargs) or "").strip()
        if not upstream or _git_capture(["fetch", "--quiet"], root_path, kwargs) is None:
            return notes
        base = (_git_capture(["merge-base", "HEAD", upstream], root_path, kwargs) or "").strip()
        if not base:
            return notes
        removed_raw = _git_capture(
            ["diff", "--name-only", "--no-renames", "--diff-filter=D", "-z", base, upstream], root_path, kwargs
        )
        modified_raw = _git_capture(["diff", "--name-only", "--no-renames", "-z", "HEAD"], root_path, kwargs)
        if not removed_raw or not modified_raw:
            return notes
        removed = {item for item in removed_raw.split("\0") if item}
        candidates = sorted(item for item in modified_raw.split("\0") if item in removed)
        if not candidates:
            return notes

        root_resolved = root_path.resolve()
        backup_dir = root_resolved / WORKER_UPDATE_BACKUP_SUBDIR / time.strftime("%Y%m%dT%H%M%S")
        saved: list[str] = []
        for rel in candidates:
            source = (root_resolved / rel).resolve()
            try:
                source.relative_to(root_resolved)
            except ValueError:
                notes.append(f"[USR-196] skipped {rel}: path outside the checkout")
                continue
            if not source.is_file():
                continue
            target = backup_dir / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            except Exception as exc:
                notes.append(f"[USR-196] kept local changes of {rel}: backup failed ({exc})")
                continue
            saved.append(rel)
        for start in range(0, len(saved), _UPDATE_GIT_CHUNK):
            chunk = saved[start : start + _UPDATE_GIT_CHUNK]
            if _git_capture(["checkout", "HEAD", "--", *chunk], root_path, kwargs) is None:
                notes.append(f"[USR-196] could not restore {len(chunk)} file(s) to HEAD; backup kept in {backup_dir}")
        if saved:
            notes.insert(
                0,
                f"[USR-196] {len(saved)} file(s) no longer versioned upstream: local copy kept in "
                f"{backup_dir}, local modification discarded: {', '.join(saved)}",
            )
    except Exception as exc:  # pragma: no cover - defensive: the update must never fail because of the prep
        logger.warning("USR-196 pre-pull preparation failed: %s", exc)
    return notes


def _worker_health_status(
    job_manager: JobManager,
    root_path: Path,
    node_id: str,
    identity: NodeIdentity,
) -> WorkerHealthStatus:
    """Build the worker health response from its resolved host identity."""
    # Detect Docker Desktop availability on Windows / Linux
    docker_available = False
    try:
        import shutil

        docker_available = shutil.which("docker") is not None
    except Exception:
        docker_available = False

    from core.line import gate_ram

    try:
        reading = gate_ram.measure_workers()
    except (ImportError, OSError, RuntimeError) as exc:
        logger.warning("Could not measure worker capacity: %s", type(exc).__name__)
        reading = None
    busy = job_manager.is_busy()
    return WorkerHealthStatus(
        status="busy" if busy else "ok",
        node_id=node_id,
        configured_node_id=identity.configured_node_id,
        node_id_source=identity.source,
        version="1.0.0",
        docker_ready=docker_available,
        project_root=str(root_path),
        active_runs=1 if busy else 0,
        available_harnesses=get_available_harnesses(),
        platform_family=harness_cache.platform_family(),
        python_version=harness_cache.python_version_tag(),
        hostname=socket.gethostname(),
        busy=busy,
        queue_length=job_manager.queue_length(),
        workers=reading.workers if reading else 0,
        available_gib=reading.available_gib if reading else None,
        observed_at=datetime.now(timezone.utc) if reading else None,
        known_shas=known_validated_shas(root_path),
        harness_version="1",
        supported_profiles=["full", "pr"],
        git_sha=current_git_sha(root_path),
        instance_id=job_manager.instance_id,
        started_at=job_manager.started_at,
    )


def create_worker_app(
    project_root: Optional[Path] = None,
    node_id: str | None = None,
    host: str = DEFAULT_WORKER_HOST,
    port: int = DEFAULT_WORKER_PORT,
) -> FastAPI:
    """Instantiate and configure the FastAPI application for the remote test worker."""
    root_path = project_root or REPO_ROOT
    configured_cli_node_id = node_id
    hostname = socket.gethostname()
    identity: NodeIdentity = resolve_node_identity(node_id, hostname=hostname)
    if identity.corrected:
        logger.warning(
            "Configured node id %r belongs to host %s, but hostname %r resolves to %s; reporting %s",
            identity.configured_node_id,
            identity.configured_logical_host,
            identity.hostname,
            identity.logical_host,
            identity.node_id,
        )
    node_id = identity.node_id
    engine = TestSubagentEngine(project_root=root_path)
    job_manager = JobManager(root_path)

    worker_app = FastAPI(
        title="DarkFac Remote Test Execution Worker",
        version="1.0.0",
        description="Headless distributed test runner for Dark Factory infrastructure nodes.",
    )
    worker_app.state.job_manager = job_manager
    worker_app.state.node_identity = identity
    job_manager.on_stall_restart = lambda: trigger_daemon_restart(
        root_path, host, port, configured_cli_node_id
    )

    @worker_app.get("/health", response_model=WorkerHealthStatus)
    def get_health() -> WorkerHealthStatus:
        """Lightweight health check endpoint used by TestSubagentEngine (and
        core.harness.remote_dispatch) for fast probing. Always open, even
        when DARKFAC_WORKER_TOKEN is set -- a client must be able to tell a
        worker is alive before it has anything to authenticate."""
        return _worker_health_status(job_manager, root_path, node_id, identity)

    @worker_app.get("/metrics/hardware", response_model=HardwareMetrics)
    def get_hardware_metrics() -> HardwareMetrics:
        """Expose live CPU, memory, disk, and uptime metrics without a UI dependency."""
        return collect_host_hardware_metrics(node_id=node_id)

    @worker_app.post("/harness/jobs")
    async def submit_harness_job(request: Request) -> JSONResponse:
        """Async job submission: client sends a `git bundle` as the raw
        binary body plus base64 JSON job metadata in the `X-Job-Meta`
        header. Returns `{job_id}` on 200, or 409
        `{missing_prerequisites: true}` when the bundle is too thin for
        this worker's repo state (client retries with a full bundle)."""
        _check_auth(request)
        meta_header = request.headers.get("x-job-meta", "")
        try:
            metadata = json.loads(base64.b64decode(meta_header).decode("utf-8")) if meta_header else {}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid X-Job-Meta header: {exc}") from exc

        bundle_bytes = await request.body()
        if not bundle_bytes:
            raise HTTPException(status_code=400, detail="empty bundle body")

        status_code, body = job_manager.submit(bundle_bytes, metadata)
        return JSONResponse(status_code=status_code, content=body)

    @worker_app.get("/harness/jobs/{job_id}")
    def get_harness_job(job_id: str, request: Request, offset: int = 0) -> JSONResponse:
        """Poll a job's status; returns a log chunk starting at `offset`
        plus `next_offset` for the following poll (streams without holding
        one HTTP request open for the whole run)."""
        _check_auth(request)
        payload = job_manager.status(job_id, offset)
        if payload is None:
            return JSONResponse(status_code=404, content=job_manager.not_found_body(job_id))
        return JSONResponse(status_code=200, content=payload)

    @worker_app.delete("/harness/jobs/{job_id}")
    def cancel_harness_job(job_id: str, request: Request) -> JSONResponse:
        """Cancel a queued or running job (client-side Ctrl+C/timeout)."""
        _check_auth(request)
        if not job_manager.cancel(job_id):
            raise HTTPException(status_code=404, detail="job not found")
        return JSONResponse(status_code=200, content={"status": "cancelled"})

    @worker_app.post("/execute", response_model=DistilledTestReport)
    def execute_test(instruction: TestExecutionInstruction, request: Request) -> DistilledTestReport:
        """Receive a test instruction, execute pytest headless, and return distilled report."""
        _check_auth(request)
        try:
            # Force local execution within this node
            local_instruction = instruction.model_copy(update={"worker_mode": "local"})
            report = engine.execute(local_instruction)
            # Annotate with worker metadata
            report.worker_id = node_id
            report.execution_mode = "remote_onprem_offload"
            return report
        except Exception as exc:
            logger.error("Error executing test remotely: %s", exc, exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Remote worker test execution failed: {exc}",
            ) from exc

    @worker_app.post("/system/exec", response_model=CommandExecutionResponse)
    def execute_command(req: CommandExecutionRequest, request: Request) -> CommandExecutionResponse:
        """Execute a shell command headless on the worker node."""
        _check_auth(request)
        target_cwd = Path(req.cwd).resolve() if req.cwd else root_path
        start_t = time.perf_counter()
        logger.info("Executing remote command on node %s: %s (cwd: %s)", node_id, req.command, target_cwd)

        subp_kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            subp_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        try:
            res = subprocess.run(
                req.command,
                shell=True,
                capture_output=True,
                text=True,
                cwd=str(target_cwd),
                timeout=req.timeout_seconds,
                encoding="utf-8",
                errors="replace",
                **subp_kwargs,
            )
            dur = round(time.perf_counter() - start_t, 3)
            return CommandExecutionResponse(
                exit_code=res.returncode,
                stdout=res.stdout or "",
                stderr=res.stderr or "",
                duration_seconds=dur,
                success=res.returncode == 0,
            )
        except subprocess.TimeoutExpired as exc:
            dur = round(time.perf_counter() - start_t, 3)
            return CommandExecutionResponse(
                exit_code=124,
                stdout=exc.stdout or "" if isinstance(exc.stdout, str) else "",
                stderr=(exc.stderr or "") + "\n[COMMAND TIMEOUT]",
                duration_seconds=dur,
                success=False,
            )
        except Exception as exc:
            dur = round(time.perf_counter() - start_t, 3)
            return CommandExecutionResponse(
                exit_code=1,
                stdout="",
                stderr=f"[EXECUTION ERROR]: {exc}",
                duration_seconds=dur,
                success=False,
            )

    @worker_app.post("/system/update", response_model=SystemUpdateResponse)
    def update_system(request: Request, req: Optional[SystemUpdateRequest] = None) -> SystemUpdateResponse:
        """Perform git fetch and pull to update worker codebase."""
        _check_auth(request)
        subp_kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            subp_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        try:
            target_branch = req.branch if req and req.branch else ""
            if target_branch:
                subprocess.run(
                    f"git checkout {target_branch}",
                    shell=True,
                    capture_output=True,
                    text=True,
                    cwd=str(root_path),
                    **subp_kwargs,
                )
            from core.infra.node_sync import restore_runtime_state, stash_runtime_state

            runtime_saved = stash_runtime_state(root_path)  # USR-374/394: never raises
            preserved_notes = preserve_files_unversioned_upstream(root_path, subp_kwargs)
            pull_res = subprocess.run(
                "git pull",
                shell=True,
                capture_output=True,
                text=True,
                cwd=str(root_path),
                **subp_kwargs,
            )
            rev_res = subprocess.run(
                "git rev-parse HEAD",
                shell=True,
                capture_output=True,
                text=True,
                cwd=str(root_path),
                **subp_kwargs,
            )
            commit = rev_res.stdout.strip() if rev_res.returncode == 0 else "unknown"
            output = (pull_res.stdout or "") + ("\n" + pull_res.stderr if pull_res.stderr else "")
            preserved_notes = [*preserved_notes, *restore_runtime_state(root_path, runtime_saved)]
            if preserved_notes:
                output = "\n".join(preserved_notes) + "\n" + output
            return SystemUpdateResponse(
                success=pull_res.returncode == 0,
                output=output.strip(),
                current_commit=commit,
            )
        except Exception as exc:
            return SystemUpdateResponse(
                success=False,
                output=f"Update failed: {exc}",
                current_commit="",
            )

    @worker_app.post("/system/restart")
    def restart_daemon(request: Request) -> Dict[str, str]:
        """Spawns a new headless daemon process and terminates this instance."""
        _check_auth(request)
        # USR-162: close in-flight jobs with a cause (and reap their child) BEFORE
        # the process exits, instead of leaving an unexplained, unknown job id.
        job_manager.mark_interrupted("POST /system/restart")
        trigger_daemon_restart(root_path, host, port, configured_cli_node_id)
        return {"status": "restarting", "node_id": node_id, "message": "Worker is restarting headless in background."}

    def _run_codex_headless(req_data: HarnessExecutionRequest) -> HarnessExecutionResponse:
        import uuid

        executable = find_codex_binary()
        if not executable:
            return HarnessExecutionResponse(
                success=False,
                harness="codex",
                error="Codex executable not found on host. Check PATH or installation in ~/.codex/",
                duration_seconds=0.0,
                node_id=node_id,
            )

        full_prompt = req_data.prompt
        if req_data.system_prompt:
            full_prompt = f"System Instructions:\n{req_data.system_prompt}\n\nUser Prompt:\n{req_data.prompt}"

        tmp_dir = root_path / ".factory" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_out = tmp_dir / f"codex_out_{uuid.uuid4().hex[:8]}.txt"

        subp_kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            subp_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        start_t = time.perf_counter()
        target_cwd = Path(req_data.cwd).resolve() if req_data.cwd else root_path
        model_flag = f'-m "{cli_id(req_data.model)}"' if req_data.model else ""
        cmd = f'"{executable}" exec --sandbox read-only --ephemeral --skip-git-repo-check {model_flag} -o "{tmp_out}" -'

        try:
            logger.info("Executing Codex non-interactively on node %s (prompt length: %d)", node_id, len(full_prompt))
            proc = subprocess.run(
                cmd,
                shell=True,
                input=full_prompt,
                capture_output=True,
                text=True,
                cwd=str(target_cwd),
                timeout=req_data.timeout_seconds,
                encoding="utf-8",
                errors="replace",
                **subp_kwargs,
            )
            duration = round(time.perf_counter() - start_t, 3)

            output_text = ""
            if tmp_out.is_file():
                try:
                    output_text = tmp_out.read_text(encoding="utf-8").strip()
                except Exception as exc:
                    logger.debug("Failed to read tmp_out: %s", exc)

            if not output_text and proc.stdout.strip():
                output_text = proc.stdout.strip()

            detected_model = _cli_model_or_default(req_data.model, "sol")
            tokens_used = 0
            if proc.stderr:
                for line in proc.stderr.splitlines():
                    if line.startswith("model:"):
                        detected_model = line.split(":", 1)[1].strip()
            detected_model = cli_id(detected_model)

            if proc.returncode != 0 and not output_text:
                return HarnessExecutionResponse(
                    success=False,
                    harness="codex",
                    text="",
                    model=detected_model,
                    tokens_used=tokens_used,
                    duration_seconds=duration,
                    error=f"Codex exited with code {proc.returncode}: {proc.stderr[:500]}",
                    node_id=node_id,
                )

            return HarnessExecutionResponse(
                success=True,
                harness="codex",
                text=output_text,
                model=detected_model,
                tokens_used=tokens_used,
                duration_seconds=duration,
                node_id=node_id,
            )
        except subprocess.TimeoutExpired:
            dur = round(time.perf_counter() - start_t, 3)
            return HarnessExecutionResponse(
                success=False,
                harness="codex",
                error=f"Codex execution timed out after {req_data.timeout_seconds}s",
                duration_seconds=dur,
                node_id=node_id,
            )
        except Exception as exc:
            dur = round(time.perf_counter() - start_t, 3)
            return HarnessExecutionResponse(
                success=False,
                harness="codex",
                error=f"Codex execution error: {exc}",
                duration_seconds=dur,
                node_id=node_id,
            )
        finally:
            if tmp_out.exists():
                try:
                    tmp_out.unlink()
                except Exception:
                    pass

    def _run_grok_headless(req_data: HarnessExecutionRequest) -> HarnessExecutionResponse:
        executable = find_grok_binary()
        if not executable:
            return HarnessExecutionResponse(
                success=False,
                harness="grok",
                error="Grok executable not found on host. Check PATH or installation in ~/.grok/bin/grok.exe",
                duration_seconds=0.0,
                node_id=node_id,
            )

        full_prompt = req_data.prompt
        if req_data.system_prompt:
            full_prompt = f"{req_data.system_prompt}\n\n{req_data.prompt}"

        subp_kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            subp_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        start_t = time.perf_counter()
        target_cwd = Path(req_data.cwd).resolve() if req_data.cwd else root_path
        cmd_args = [executable, "-p", full_prompt, "--output-format", "plain"]
        if req_data.model:
            cmd_args.extend(["-m", cli_id(req_data.model)])

        try:
            logger.info("Executing Grok non-interactively on node %s (prompt length: %d)", node_id, len(full_prompt))
            proc = subprocess.run(
                cmd_args,
                capture_output=True,
                text=True,
                cwd=str(target_cwd),
                timeout=req_data.timeout_seconds,
                encoding="utf-8",
                errors="replace",
                **subp_kwargs,
            )
            duration = round(time.perf_counter() - start_t, 3)
            output_text = proc.stdout.strip()
            detected_model = _cli_model_or_default(req_data.model, resolve("review.grok"))

            if proc.returncode != 0 and not output_text:
                err_msg = proc.stderr.strip() or f"Grok exited with code {proc.returncode}"
                return HarnessExecutionResponse(
                    success=False,
                    harness="grok",
                    text="",
                    model=detected_model,
                    duration_seconds=duration,
                    error=err_msg[:500],
                    node_id=node_id,
                )

            return HarnessExecutionResponse(
                success=True,
                harness="grok",
                text=output_text,
                model=detected_model,
                duration_seconds=duration,
                node_id=node_id,
            )
        except subprocess.TimeoutExpired:
            dur = round(time.perf_counter() - start_t, 3)
            return HarnessExecutionResponse(
                success=False,
                harness="grok",
                error=f"Grok execution timed out after {req_data.timeout_seconds}s",
                duration_seconds=dur,
                node_id=node_id,
            )
        except Exception as exc:
            dur = round(time.perf_counter() - start_t, 3)
            return HarnessExecutionResponse(
                success=False,
                harness="grok",
                error=f"Grok execution error: {exc}",
                duration_seconds=dur,
                node_id=node_id,
            )

    def _run_antigravity_headless(req_data: HarnessExecutionRequest) -> HarnessExecutionResponse:
        executable = find_antigravity_binary()
        if not executable:
            return HarnessExecutionResponse(
                success=False,
                harness="antigravity",
                error="Antigravity executable or agentapi not found on host. Check ~/.gemini/antigravity/bin/",
                duration_seconds=0.0,
                node_id=node_id,
            )

        full_prompt = req_data.prompt
        if req_data.system_prompt:
            full_prompt = f"{req_data.system_prompt}\n\n{req_data.prompt}"

        subp_kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            subp_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        start_t = time.perf_counter()
        target_cwd = Path(req_data.cwd).resolve() if req_data.cwd else root_path
        tier = req_data.model or "flash"
        cmd_args = [executable, "new-conversation", f"--model={tier}", full_prompt]

        try:
            logger.info("Executing Antigravity on node %s (model: %s, prompt length: %d)", node_id, tier, len(full_prompt))
            proc = subprocess.run(
                cmd_args,
                capture_output=True,
                text=True,
                cwd=str(target_cwd),
                timeout=req_data.timeout_seconds,
                encoding="utf-8",
                errors="replace",
                **subp_kwargs,
            )
            duration = round(time.perf_counter() - start_t, 3)
            stdout = proc.stdout.strip()

            if proc.returncode != 0 and not stdout:
                err_msg = proc.stderr.strip() or f"Antigravity exited with code {proc.returncode}"
                return HarnessExecutionResponse(
                    success=False,
                    harness="antigravity",
                    text=stdout,
                    model=tier,
                    duration_seconds=duration,
                    error=err_msg[:500],
                    node_id=node_id,
                )

            return HarnessExecutionResponse(
                success=True,
                harness="antigravity",
                text=stdout,
                model=tier,
                duration_seconds=duration,
                node_id=node_id,
            )
        except subprocess.TimeoutExpired:
            dur = round(time.perf_counter() - start_t, 3)
            return HarnessExecutionResponse(
                success=False,
                harness="antigravity",
                error=f"Antigravity execution timed out after {req_data.timeout_seconds}s",
                duration_seconds=dur,
                node_id=node_id,
            )
        except Exception as exc:
            dur = round(time.perf_counter() - start_t, 3)
            return HarnessExecutionResponse(
                success=False,
                harness="antigravity",
                error=f"Antigravity execution error: {exc}",
                duration_seconds=dur,
                node_id=node_id,
            )

    def _run_claude_headless(req_data: HarnessExecutionRequest) -> HarnessExecutionResponse:
        executable = find_claude_binary()
        if not executable:
            return HarnessExecutionResponse(
                success=False,
                harness="claude",
                error="Claude Code executable not installed on this host. Pending account/CLI activation.",
                duration_seconds=0.0,
                node_id=node_id,
            )
        full_prompt = req_data.prompt if not req_data.system_prompt else f"{req_data.system_prompt}\n\n{req_data.prompt}"
        subp_kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            subp_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        start_t = time.perf_counter()
        target_cwd = Path(req_data.cwd).resolve() if req_data.cwd else root_path
        cmd_args = [executable, "-p", full_prompt]
        if req_data.model:
            cmd_args.extend(["--model", cli_id(req_data.model)])
        try:
            logger.info("Executing Claude Code on node %s (prompt length: %d)", node_id, len(full_prompt))
            proc = subprocess.run(
                cmd_args,
                capture_output=True,
                text=True,
                cwd=str(target_cwd),
                timeout=req_data.timeout_seconds,
                encoding="utf-8",
                errors="replace",
                **subp_kwargs,
            )
            duration = round(time.perf_counter() - start_t, 3)
            output_text = proc.stdout.strip()
            if proc.returncode != 0 and not output_text:
                return HarnessExecutionResponse(
                    success=False,
                    harness="claude",
                    text="",
                    model=_cli_model_or_default(req_data.model, "sonnet"),
                    duration_seconds=duration,
                    error=proc.stderr.strip()[:500] or f"Claude exited with code {proc.returncode}",
                    node_id=node_id,
                )
            return HarnessExecutionResponse(
                success=True,
                harness="claude",
                text=output_text,
                model=_cli_model_or_default(req_data.model, "sonnet"),
                duration_seconds=duration,
                node_id=node_id,
            )
        except Exception as exc:
            return HarnessExecutionResponse(
                success=False,
                harness="claude",
                error=f"Claude execution error: {exc}",
                duration_seconds=round(time.perf_counter() - start_t, 3),
                node_id=node_id,
            )

    def _run_deepseek_headless(req_data: HarnessExecutionRequest) -> HarnessExecutionResponse:
        executable = find_deepseek_binary()
        if not executable:
            return HarnessExecutionResponse(
                success=False,
                harness="deepseek",
                error="DeepSeek CLI executable not installed on this host. Pending account/CLI activation.",
                duration_seconds=0.0,
                node_id=node_id,
            )
        full_prompt = req_data.prompt if not req_data.system_prompt else f"{req_data.system_prompt}\n\n{req_data.prompt}"
        subp_kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            subp_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        start_t = time.perf_counter()
        target_cwd = Path(req_data.cwd).resolve() if req_data.cwd else root_path
        cmd_args = [executable, "-p", full_prompt]
        try:
            logger.info("Executing DeepSeek on node %s (prompt length: %d)", node_id, len(full_prompt))
            proc = subprocess.run(
                cmd_args,
                capture_output=True,
                text=True,
                cwd=str(target_cwd),
                timeout=req_data.timeout_seconds,
                encoding="utf-8",
                errors="replace",
                **subp_kwargs,
            )
            duration = round(time.perf_counter() - start_t, 3)
            output_text = proc.stdout.strip()
            if proc.returncode != 0 and not output_text:
                return HarnessExecutionResponse(
                    success=False,
                    harness="deepseek",
                    text="",
                    model=req_data.model or id_of("coder-legacy"),
                    duration_seconds=duration,
                    error=proc.stderr.strip()[:500] or f"DeepSeek exited with code {proc.returncode}",
                    node_id=node_id,
                )
            return HarnessExecutionResponse(
                success=True,
                harness="deepseek",
                text=output_text,
                model=req_data.model or id_of("coder-legacy"),
                duration_seconds=duration,
                node_id=node_id,
            )
        except Exception as exc:
            return HarnessExecutionResponse(
                success=False,
                harness="deepseek",
                error=f"DeepSeek execution error: {exc}",
                duration_seconds=round(time.perf_counter() - start_t, 3),
                node_id=node_id,
            )

    def _dispatch_harness(req_data: HarnessExecutionRequest) -> HarnessExecutionResponse:
        h = req_data.harness.lower().strip()
        if h == "codex":
            return _run_codex_headless(req_data)
        elif h == "grok":
            return _run_grok_headless(req_data)
        elif h == "antigravity":
            return _run_antigravity_headless(req_data)
        elif h == "claude":
            return _run_claude_headless(req_data)
        elif h == "deepseek":
            return _run_deepseek_headless(req_data)
        else:
            return HarnessExecutionResponse(
                success=False,
                harness=h,
                error=f"Unsupported harness identifier: '{req_data.harness}'. Supported: codex, grok, antigravity, claude, deepseek",
                node_id=node_id,
            )

    @worker_app.post("/harness/execute", response_model=HarnessExecutionResponse)
    def execute_generic_harness(req: HarnessExecutionRequest, request: Request) -> HarnessExecutionResponse:
        """Unified endpoint to execute any supported headless AI harness."""
        _check_auth(request)
        return _dispatch_harness(req)

    @worker_app.post("/harness/codex", response_model=CodexExecutionResponse)
    def execute_codex(req: CodexExecutionRequest, request: Request) -> CodexExecutionResponse:
        """Backward-compatible endpoint specifically executing Codex."""
        _check_auth(request)
        gen_req = HarnessExecutionRequest(
            harness="codex",
            prompt=req.prompt,
            system_prompt=req.system_prompt,
            timeout_seconds=req.timeout_seconds,
            model=req.model,
            cwd=req.cwd,
        )
        res = _run_codex_headless(gen_req)
        return CodexExecutionResponse(
            success=res.success,
            text=res.text,
            model=res.model or cli_id("sol"),
            tokens_used=res.tokens_used,
            duration_seconds=res.duration_seconds,
            error=res.error,
        )

    @worker_app.post("/harness/grok", response_model=HarnessExecutionResponse)
    def execute_grok(req: HarnessExecutionRequest, request: Request) -> HarnessExecutionResponse:
        """Dedicated endpoint specifically executing Grok Build CLI."""
        _check_auth(request)
        req.harness = "grok"
        return _run_grok_headless(req)

    @worker_app.post("/harness/antigravity", response_model=HarnessExecutionResponse)
    def execute_antigravity(req: HarnessExecutionRequest, request: Request) -> HarnessExecutionResponse:
        """Dedicated endpoint specifically executing Antigravity CLI / agentapi."""
        _check_auth(request)
        req.harness = "antigravity"
        return _run_antigravity_headless(req)

    return worker_app


_LAZY_APP: Any = None
_LAZY_APP_LOCK = threading.Lock()


def __getattr__(name: str) -> Any:
    """Build the module-level ``app`` on first access, not on import (USR-317).

    Importing this module (e.g. a supervisor readiness check) must not create a
    JobManager on the real worker state dir and run orphan recovery.
    ``uvicorn core.harness.remote_worker:app`` and ``from ... import app`` still work.
    """

    global _LAZY_APP
    if name == "app":
        with _LAZY_APP_LOCK:
            if _LAZY_APP is None:
                _LAZY_APP = create_worker_app()
            return _LAZY_APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


WORKER_DAEMON_LOG_MAX_BYTES = 10 * 1024 * 1024


def ensure_console_streams(log_path: Path) -> Optional[Path]:
    """Give a console-less daemon real stdout/stderr streams.

    `pythonw.exe` and "run whether the user is logged on or not" (S4U)
    scheduled tasks start with ``sys.stdout``/``sys.stderr`` set to ``None``;
    uvicorn's logging ``dictConfig`` then fails (``Unable to configure
    formatter 'default'``) and the worker exits with code 1 before binding.
    Both streams are redirected to ``log_path`` (rotated once past 10 MiB),
    and root handlers created at import time with a ``None`` stream are
    re-pointed at it. Returns the log path when a redirect happened.
    """

    if sys.stdout is not None and sys.stderr is not None:
        return None
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists() and log_path.stat().st_size > WORKER_DAEMON_LOG_MAX_BYTES:
        log_path.replace(log_path.with_suffix(log_path.suffix + ".1"))
    stream = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)  # noqa: SIM115 - lives for the process
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) is None:
            handler.setStream(sys.stderr)
    return log_path


def main() -> int:
    """CLI entrypoint to launch the worker daemon directly via PowerShell or terminal."""
    ensure_console_streams(default_worker_state_dir() / "daemon.log")
    parser = argparse.ArgumentParser(description="DarkFac On-Premises Remote Test Worker Daemon")
    parser.add_argument("--host", default=DEFAULT_WORKER_HOST, help=f"Host address to bind (default: {DEFAULT_WORKER_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_WORKER_PORT, help=f"Port to listen on (default: {DEFAULT_WORKER_PORT})")
    parser.add_argument("--node-id", default=None, help="Node ID name (defaults to this host's identity)")
    parser.add_argument("--project-root", type=Path, default=REPO_ROOT, help="Project root directory")
    parser.add_argument("--restart-wait", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.restart_wait:
        _restart_after_exit(args.project_root, args.host, args.port, args.node_id)
        return 0

    import uvicorn

    worker_instance = create_worker_app(project_root=args.project_root, node_id=args.node_id,
                                        host=args.host, port=args.port)
    resolved_node_id = worker_instance.state.node_identity.node_id
    print("=" * 70)
    print(f" [DarkFac Test Worker Daemon] Node: {resolved_node_id}")
    print(f" --> Listening on: http://{args.host}:{args.port}")
    print(f" --> Health check: http://{args.host}:{args.port}/health")
    print(f" --> Execution endpoint: http://{args.host}:{args.port}/execute")
    print("=" * 70)

    uvicorn.run(worker_instance, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
