"""Tests for core.line.human (HF-27-08 item E / review item 11(e)).

No network, no real git remote beyond a local `git init --bare` origin, no
real Telegram, no real agent CLI (grill's own agent seam is faked exactly
like tests/line/test_stage_grill.py does).
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from core.line import stage_grill
from core.workflow.control_store import SQLiteControlStore
from tests.line.conftest import copy_bare_origin


def _win_kwargs() -> dict:
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def _git(args: list[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", **_win_kwargs(),
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    return proc


def _init_bare_origin(tmp_path: Path) -> Path:
    """Fresh local "origin" remote: a directory copy of the shared
    tests/line/conftest.py template (branch main, one README.md seed
    commit) instead of ~8 real git subprocess calls every time.
    """
    return copy_bare_origin(tmp_path / "origin.git")


def _seed_run_with_sibling(store: SQLiteControlStore, run_id: str, project_id: str, now: datetime) -> None:
    """Seed the run row plus an unrelated in-flight sibling job for `run_id`."""
    now_iso = now.isoformat()
    conn = store._connect()
    conn.execute(
        "INSERT OR IGNORE INTO runs (run_id, project_id, demand_id, demand_version, runtime_owner, mode, status, "
        "plan_digest, config_version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, project_id, "dem", "1.0", "hf05_sqlite", "autonomous", "active", "d", "1.0", now_iso, now_iso),
    )
    conn.execute(
        "INSERT INTO jobs (run_id,ticket_id,plan_version,stage,iteration,status,role,required_capabilities,"
        "fencing_token,timeout_seconds,retry_count,max_retries,actual_cost,output_refs,evidence_refs,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,0,1800,0,3,0.0,'[]','[]',?,?)",
        (run_id, project_id, "1.0", "integration", 0, "running", "integrator", "[]", now_iso, now_iso),
    )
    conn.commit()
    conn.close()


def _job_status(store: SQLiteControlStore, run_id: str, stage: str) -> str:
    conn = store._connect()
    cur = conn.cursor()
    cur.execute("SELECT status FROM jobs WHERE run_id = ? AND stage = ?", (run_id, stage))
    row = cur.fetchone()
    conn.close()
    assert row is not None
    return row["status"]


@pytest.fixture(autouse=True)
def _no_real_telegram(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(stage_grill, "default_telegram_sender", lambda: None)
