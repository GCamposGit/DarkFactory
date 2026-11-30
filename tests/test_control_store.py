"""Automated test suite for HF-05-03: Canonical Persistence and Control Stores.

Governed by ADR-HF-001, CONTRACTS.md, and control.json.
Validates:
1. Full job lifecycle: accept -> claim -> heartbeat -> finish -> outbox materialize.
2. Concurrent claim contention (only one worker acquires the job).
3. Idempotent intake submission and detection of payload conflicts.
4. Stale lease detection, fencing token monotonically increasing, and lease steal on expiry.
5. Idempotent external operations ledger (deduplication by operation_key).
6. Reconciliation sweep of expired leases.
7. Verification on both SQLiteControlStore and PostgresControlStore.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
import pytest

from core.workflow.control_contracts import (
    IdempotencyConflict,
    IntakeCommand,
    RuntimeOwner,
)
from core.workflow.control_store import ControlStore, SQLiteControlStore
from core.orchestrator.adapters.control_postgres import PostgresControlStore


@pytest.fixture(params=["sqlite", "postgres_mock"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> ControlStore:
    """Provides a fresh ControlStore instance for each backend."""
    if request.param == "sqlite":
        db_file = tmp_path / f"control_{request.node.name}.db"
        return SQLiteControlStore(
            db_path=db_file,
            runtime_owner=RuntimeOwner.HF05_SQLITE.value,
            lease_duration_sec=45,
        )
    elif request.param == "postgres_mock":
        return PostgresControlStore(
            mock_mode=True,
            runtime_owner=RuntimeOwner.CLOUD_DBOS_POSTGRES.value,
            lease_duration_sec=45,
        )
    raise ValueError(f"Unknown store backend: {request.param}")


def _sample_intake_command(
    channel: str = "cli",
    external_id: str = "ext-001",
    payload_text: str = "Run continuous autonomy unit test",
    project_id: str = "darkfac",
    mode: str = "autonomous",
) -> IntakeCommand:
    return IntakeCommand(
        channel=channel,
        external_id=external_id,
        project_id=project_id,
        payload={
            "title": "Continuous Autonomy Task",
            "problem": payload_text,
            "journey": "Unit testing the control store persistence",
            "non_goals": ["No manual deployment"],
            "criteria": ["Test must pass deterministically"],
        },
        mode=mode,
        policy_ref="policy-v1",
    )






def test_idempotent_intake_and_conflict_detection(store: ControlStore) -> None:
    now = datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC)
    cmd = _sample_intake_command(channel="webhook", external_id="idemp-1")

    r1 = store.accept(cmd, now)
    assert r1.run_id is not None

    r2 = store.accept(cmd, now + timedelta(seconds=1))
    assert r2.run_id == r1.run_id
    assert r2.initial_job_id == r1.initial_job_id

    conflicting_cmd = _sample_intake_command(
        channel="webhook",
        external_id="idemp-1",
        payload_text="Completely different divergent payload text",
    )
    with pytest.raises(IdempotencyConflict):
        store.accept(conflicting_cmd, now + timedelta(seconds=2))






def _store_rows(store: ControlStore, run_id: str) -> tuple[str, list[tuple[str, str]]]:
    backend = store._backend if isinstance(store, PostgresControlStore) else store
    with backend._connect() as conn:
        run = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        jobs = conn.execute("SELECT stage, status FROM jobs WHERE run_id = ? ORDER BY stage", (run_id,)).fetchall()
    return str(run["status"]), [(str(job["stage"]), str(job["status"])) for job in jobs]


def _dependent_intake(parent_run_id: str, external_id: str) -> IntakeCommand:
    command = _sample_intake_command(channel="line", external_id=external_id)
    return command.model_copy(update={"payload": {**command.payload, "depends_on": parent_run_id}})










@pytest.mark.parametrize("ticket_id", [None, "USR-550"])
def test_postgres_grill_identity_and_idempotent_replay(ticket_id: str | None) -> None:
    now = datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC)
    cmd = _sample_intake_command(channel="webhook", external_id=f"postgres-identity-{ticket_id}")
    if ticket_id is not None:
        cmd = cmd.model_copy(update={"payload": {**cmd.payload, "ticket_id": ticket_id}})

    conn = MagicMock()
    cursor = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchone.return_value = None
    store = object.__new__(PostgresControlStore)
    store.mock_mode = False
    store.runtime_owner = RuntimeOwner.CLOUD_DBOS_POSTGRES.value
    store._connect = lambda: conn

    receipt = store.accept(cmd, now)
    job_insert = next(call for call in cursor.execute.call_args_list if "INSERT INTO jobs" in call.args[0])
    assert job_insert.args[1][1] == (ticket_id or receipt.demand_id)

    cursor.fetchone.return_value = (
        cmd.payload_digest,
        receipt.demand_id,
        receipt.demand_version,
        receipt.run_id,
        receipt.initial_job_id,
        receipt.mode,
        now,
    )
    replay = store.accept(cmd, now + timedelta(seconds=1))
    assert replay.demand_id == receipt.demand_id
    assert replay.run_id == receipt.run_id
    assert replay.initial_job_id == receipt.initial_job_id

















