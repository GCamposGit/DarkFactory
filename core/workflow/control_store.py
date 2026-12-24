"""Canonical persistence protocol and SQLite implementation for the HF-05 workflow boundary.

Normative implementation of CONTRACTS.md, HF-05-02 binding, and control.json.
Governed by ADR-HF-001.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from core.workflow.control_contracts import (
    FleetCapacityExceededError,
    FleetReservation,
    HostBusyError,
    IdempotencyConflict,
    IntakeCommand,
    IntakeReceipt,
    JobKey,
    ReservationConflictError,
    RuntimeOwner,
    StaleLeaseError,
    TicketAlreadyActiveError,
)


# Job statuses that keep a run open. `waiting_human` / `waiting_dependency` are
# parked-but-resumable (the owner still has to answer), so a run whose only
# non-terminal job is parked must NOT be closed as `completed`. `retry` and
# `replan` are deliberately absent: they are superseded markers (the retry /
# planning successor job is materialized as a new row). Terminal: succeeded,
# failed, cancelled.
RUN_OPEN_JOB_STATUSES: tuple[str, ...] = ("pending", "running", "waiting_human", "waiting_dependency")
_RUN_OPEN_JOB_STATUSES_SQL = ", ".join(f"'{s}'" for s in RUN_OPEN_JOB_STATUSES)


# Continuous-quality rounds (USR-449, core.line.quality_cycle): one row per (project, domain, due_key).
_QUALITY_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS quality_runs (
    project_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    due_key TEXT NOT NULL,
    status TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, domain, due_key)
);
CREATE INDEX IF NOT EXISTS idx_quality_runs_recent ON quality_runs (project_id, domain, updated_at);
"""


class ControlStore(Protocol):
    """Canonical transactional control store interface abstracting storage backends."""

    def get_manual_ticket_owner(self, project_id: str, ticket_id: str, *, now: datetime) -> str | None:
        """Consult durable manual progress before admission; storage errors must raise."""
        ...

    def get_active_ticket_reservation(
        self, project_id: str, ticket_id: str, *, now: datetime
    ) -> FleetReservation | None:
        """Return the unexpired canonical execution reservation for this ticket, if any."""
        ...


    def accept(self, command: IntakeCommand, now: datetime) -> IntakeReceipt:
        """Accept an intake command transactionally with idempotency checking."""
        ...














    def list_active_run_ids(self) -> list[str]:
        """Ids of every run whose `runs.status` is `active`, oldest first (USR-142 orphan-run sweep)."""
        ...


    def cancel_run(
        self,
        run_id: str,
        *,
        reason: str = "owner_cancelled",
        actor: str = "owner",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Cancel an in-flight run and all its open jobs with audit logging (USR-123)."""
        ...

    def reserve_cycle(
        self,
        project_id: str,
        ticket_id: str,
        run_id: str,
        host_id: str,
        now: datetime,
        lease_duration_sec: int = 45,
        max_fleet_slots: int = 3,
        metadata: dict[str, Any] | None = None,
    ) -> FleetReservation:
        """Atomically reserve a demand cycle on a specific fleet host (USR-281)."""
        ...

    def heartbeat_reservation(
        self,
        reservation_id: str,
        fencing_token: int,
        now: datetime,
        lease_duration_sec: int | None = None,
    ) -> FleetReservation:
        """Extend active cycle reservation lease (USR-281)."""
        ...

    def release_reservation(
        self,
        reservation_id: str,
        fencing_token: int,
        status: str = "released",
        now: datetime | None = None,
    ) -> FleetReservation:
        """Release active cycle reservation (USR-281)."""
        ...

    def get_reservation(self, reservation_id: str) -> FleetReservation | None:
        """Retrieve reservation by ID (USR-281)."""
        ...

    def get_active_reservation_for_ticket(
        self, project_id: str, ticket_id: str
    ) -> FleetReservation | None:
        """Find active reservation for a project ticket (USR-281)."""
        ...

    def get_active_reservation_for_host(self, host_id: str) -> FleetReservation | None:
        """Find active reservation currently occupying a host (USR-281)."""
        ...

    def get_active_reservation_for_run(self, run_id: str) -> FleetReservation | None:
        """Find active reservation for a run (USR-282)."""
        ...

    def list_active_reservations(self) -> list[FleetReservation]:
        """List all active fleet reservations (USR-281)."""
        ...

    def drain_host(self, host_id: str, reason: str, now: datetime) -> int:
        """Mark host and any active reservations for drain (USR-281)."""
        ...

    def reconcile_fleet_reservations(self, now: datetime) -> list[FleetReservation]:
        """Sweep expired fleet reservations and release slots (USR-281)."""
        ...


def dependency_plan(parent_run_id: str | None, parent_status: str | None) -> tuple[str, str, str | None]:
    """Return (run_status, grill_job_status, cause_code) for a run that may depend on a parent run."""
    if not parent_run_id or parent_status == "completed":
        return "active", "pending", None
    if parent_status in ("failed", "cancelled"):
        return "cancelled", "cancelled", f"parent_run_terminal:{parent_run_id}:{parent_status}"
    return "active", "waiting_dependency", f"parent_run_pending:{parent_run_id}:{parent_status}"


class SQLiteControlStore:
    """Canonical SQLite implementation of ControlStore for local-first execution.

    Features:
    - Transactional WAL mode (PRAGMA journal_mode=WAL)
    - Short ACID transactions with BEGIN IMMEDIATE
    - Monotonic fencing tokens per job
    - Lease timeout enforcement (45s default)
    """

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        runtime_owner: str = RuntimeOwner.HF05_SQLITE.value,
        lease_duration_sec: int = 45,
    ) -> None:
        self.runtime_owner = runtime_owner
        self.lease_duration_sec = lease_duration_sec
        self._raw_path = str(db_path)
        self._is_memory = self._raw_path == ":memory:"

        if self._is_memory:
            # Use unique shared-memory URI with a persistent connection so tables persist
            self._mem_id = f"mem_hf05_{uuid4().hex}"
            self._conn_string = f"file:{self._mem_id}?mode=memory&cache=shared"
            self._is_uri = True
            self._keepalive_conn = sqlite3.connect(self._conn_string, uri=True)
        else:
            path_obj = Path(self._raw_path).resolve()
            path_obj.parent.mkdir(parents=True, exist_ok=True)
            self._conn_string = str(path_obj)
            self._is_uri = False
            self._keepalive_conn = None

        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        """Create a configured connection with WAL and busy timeout."""
        conn = sqlite3.connect(self._conn_string, timeout=5.0, uri=self._is_uri)
        conn.row_factory = sqlite3.Row
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        """Initialize the canonical schema."""
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    demand_id TEXT NOT NULL,
                    demand_version TEXT NOT NULL,
                    runtime_owner TEXT NOT NULL CHECK (runtime_owner IN ('hf05_sqlite', 'df11_legacy', 'cloud_dbos_postgres')),
                    mode TEXT NOT NULL CHECK (mode IN ('autonomous', 'documentary')),
                    status TEXT NOT NULL DEFAULT 'active',
                    plan_digest TEXT NOT NULL,
                    config_version TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    CONSTRAINT uq_runs_project_demand UNIQUE (project_id, demand_id, demand_version)
                );

                CREATE INDEX IF NOT EXISTS idx_runs_status ON runs (status);

                CREATE TABLE IF NOT EXISTS jobs (
                    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE RESTRICT,
                    ticket_id TEXT NOT NULL,
                    plan_version TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    iteration INTEGER NOT NULL CHECK (iteration >= 0),
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (
                        status IN ('pending', 'running', 'succeeded', 'retry', 'replan', 'waiting_dependency', 'waiting_human', 'cancelled', 'failed')
                    ),
                    role TEXT NOT NULL,
                    required_capabilities TEXT NOT NULL DEFAULT '[]',
                    fencing_token INTEGER NOT NULL DEFAULT 0,
                    current_lease_id TEXT,
                    timeout_seconds INTEGER NOT NULL DEFAULT 1800,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 3,
                    cause_code TEXT,
                    actual_cost REAL NOT NULL DEFAULT 0.0,
                    output_refs TEXT NOT NULL DEFAULT '[]',
                    evidence_refs TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    not_before TEXT,
                    ready_at TEXT,
                    PRIMARY KEY (run_id, ticket_id, plan_version, stage, iteration)
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_claim_lookup ON jobs (status, role);
                CREATE INDEX IF NOT EXISTS idx_jobs_run_id ON jobs (run_id);

                CREATE TABLE IF NOT EXISTS claims (
                    lease_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    plan_version TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    iteration INTEGER NOT NULL,
                    owner TEXT NOT NULL,
                    fencing_token INTEGER NOT NULL,
                    reservation_id TEXT NOT NULL,
                    route_ref TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released', 'expired', 'stolen')),
                    FOREIGN KEY (run_id, ticket_id, plan_version, stage, iteration)
                        REFERENCES jobs(run_id, ticket_id, plan_version, stage, iteration) ON DELETE RESTRICT,
                    CONSTRAINT uq_claims_job_fencing UNIQUE (run_id, ticket_id, plan_version, stage, iteration, fencing_token)
                );

                CREATE INDEX IF NOT EXISTS idx_claims_expiry_sweep ON claims (expires_at, status);

                CREATE TABLE IF NOT EXISTS outbox (
                    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    aggregate_type TEXT NOT NULL,
                    aggregate_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    target_system TEXT NOT NULL DEFAULT 'cloud_dbos',
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'published', 'failed', 'dead_letter')),
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    published_at TEXT,
                    error_message TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_outbox_pending_dispatch ON outbox (status, created_at);

                CREATE TABLE IF NOT EXISTS external_operations (
                    operation_key TEXT PRIMARY KEY,
                    request_digest TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    external_id TEXT,
                    status TEXT NOT NULL CHECK (status IN ('prepared', 'sent', 'unknown', 'succeeded', 'failed')),
                    claim_lease_id TEXT,
                    fencing_token INTEGER NOT NULL,
                    observed_at TEXT NOT NULL,
                    response_digest TEXT,
                    error_details TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_ext_ops_provider_status ON external_operations (provider, status);

                CREATE TABLE IF NOT EXISTS reconciliation_ledger (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    target_key TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('success', 'failed', 'skipped')),
                    recorded_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_recon_cycle_time ON reconciliation_ledger (cycle_id, recorded_at);

                CREATE TABLE IF NOT EXISTS intake_commands (
                    channel TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    policy_ref TEXT NOT NULL,
                    demand_id TEXT NOT NULL,
                    demand_version TEXT NOT NULL,
                    run_id TEXT,
                    initial_job_id TEXT,
                    committed_at TEXT NOT NULL,
                    PRIMARY KEY (channel, external_id)
                );

                CREATE TABLE IF NOT EXISTS grill_answers (
                    run_id TEXT NOT NULL,
                    question_id TEXT NOT NULL,
                    choice TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, question_id)
                );

                CREATE TABLE IF NOT EXISTS tickets (
                    project_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, ticket_id)
                );

                CREATE TABLE IF NOT EXISTS owner_actions (
                    action_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fleet_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    host_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released', 'expired', 'stolen', 'draining', 'completed', 'failed', 'cancelled')),
                    fencing_token INTEGER NOT NULL DEFAULT 1,
                    acquired_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}'
                );

                CREATE UNIQUE INDEX IF NOT EXISTS uq_fleet_reservations_active_ticket 
                    ON fleet_reservations (project_id, ticket_id) 
                    WHERE status = 'active';

                CREATE UNIQUE INDEX IF NOT EXISTS uq_fleet_reservations_active_host 
                    ON fleet_reservations (host_id) 
                    WHERE status = 'active';

                CREATE INDEX IF NOT EXISTS idx_fleet_reservations_run_id 
                    ON fleet_reservations (run_id);

                CREATE INDEX IF NOT EXISTS idx_fleet_reservations_expiry 
                    ON fleet_reservations (expires_at, status);
                """ + _QUALITY_RUNS_DDL
            )
            self._migrate_jobs_columns(conn)
            self._migrate_runs_columns(conn)

    def _migrate_runs_columns(self, conn: sqlite3.Connection) -> None:
        """Idempotent ALTER for `runs.budget_reset_at` (USR-355)."""
        existing = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "budget_reset_at" not in existing:
            conn.execute("ALTER TABLE runs ADD COLUMN budget_reset_at TEXT")

    def _migrate_jobs_columns(self, conn: sqlite3.Connection) -> None:
        """Idempotent ALTERs for columns added after the initial CREATE TABLE (HF-27-08).

        `CREATE TABLE IF NOT EXISTS` never retrofits an existing table, so a
        DB created before `not_before`/`ready_at` existed needs an explicit
        `ALTER TABLE`. Each is wrapped so an already-migrated DB (or a
        brand-new one where the CREATE above already included the column)
        is a silent no-op.
        """
        existing = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        for column in ("not_before", "ready_at"):
            if column not in existing:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")
        run_columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "parent_run_id" not in run_columns:
            conn.execute("ALTER TABLE runs ADD COLUMN parent_run_id TEXT")

    # HF-27-08 review item 9: attempted (see git history) to
    # stamp the initial grill job's required_capabilities from
    # the registered project, mirroring every later line stage.
    # REVERTED: ControlStore.accept() is the shared HF-05 intake
    # entrypoint, used by many non-line callers/tests with
    # project_id="darkfac" as a convenient default string, and
    # the *real* registered "darkfac" project (.factory/projects.json)
    # legitimately has its own repo_url/deploy/smoke config --
    # the factory manages itself through the line. There is no
    # reliable signal at accept() time to tell "a genuine line
    # demand for a line-capable project" apart from "a generic
    # HF-05 test/caller that happens to reuse project_id=darkfac
    # with no intention of the line's capability gating"; gating
    # unconditionally broke 25 pre-existing, unrelated tests
    # across test_control_store.py, test_public_autonomous_intake.py,
    # etc. Left as a documented gap for a future ticket to close
    # properly (e.g. an explicit is_line flag on IntakeCommand).
    def accept(self, command: IntakeCommand, now: datetime) -> IntakeReceipt:
        """Accept an intake command transactionally with idempotency checking."""
        now_iso = now.isoformat()
        digest = command.payload_digest

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute(
                "SELECT payload_digest, demand_id, demand_version, run_id, initial_job_id, mode, committed_at "
                "FROM intake_commands WHERE channel = ? AND external_id = ?",
                (command.channel, command.external_id),
            )
            existing = cur.fetchone()
            if existing:
                if existing["payload_digest"] != digest:
                    conn.rollback()
                    raise IdempotencyConflict(
                        f"Command with channel='{command.channel}' and external_id='{command.external_id}' "
                        f"already accepted with different payload digest."
                    )
                conn.commit()
                return IntakeReceipt(
                    demand_id=existing["demand_id"],
                    demand_version=existing["demand_version"],
                    run_id=existing["run_id"] if existing["mode"] == "autonomous" else None,
                    initial_job_id=existing["initial_job_id"] if existing["mode"] == "autonomous" else None,
                    mode=existing["mode"],
                    committed_at=existing["committed_at"],
                )

            # New intake
            demand_id = f"dem-{uuid4().hex[:12]}"
            demand_version = "1.0"

            if command.mode == "autonomous":
                run_id = f"run-{uuid4().hex[:12]}"
                initial_job_id = f"job-{uuid4().hex[:12]}"
                parent_run_id = str(command.payload.get("depends_on") or "").strip() or None
                parent = None
                if parent_run_id:
                    cur.execute("SELECT status FROM runs WHERE run_id = ?", (parent_run_id,))
                    parent = cur.fetchone()
                run_status, job_status, dependency_cause = dependency_plan(
                    parent_run_id, str(parent["status"]) if parent else "unknown"
                )

                cur.execute(
                    """
                    INSERT INTO runs (
                        run_id, project_id, demand_id, demand_version, runtime_owner,
                        mode, status, plan_digest, config_version, created_at, updated_at,
                        parent_run_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '1.0', ?, ?, ?)
                    """,
                    (
                        run_id,
                        command.project_id,
                        demand_id,
                        demand_version,
                        self.runtime_owner,
                        command.mode,
                        run_status,
                        digest,
                        now_iso,
                        now_iso,
                        parent_run_id,
                    ),
                )

                ticket_id = str(command.payload.get("ticket_id") or demand_id)
                cur.execute(
                    """
                    INSERT INTO jobs (
                        run_id, ticket_id, plan_version, stage, iteration, status,
                        role, required_capabilities, fencing_token, timeout_seconds,
                        retry_count, max_retries, actual_cost, output_refs, evidence_refs,
                        created_at, updated_at, ready_at
                    ) VALUES (?, ?, '1.0', 'grill', 0, ?, 'grill_engine', '[]', 0, 1800, 0, 3, 0.0, '[]', '[]', ?, ?, ?)
                    """,
                    (
                        run_id,
                        ticket_id,
                        job_status,
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )

                outbox_payload = json.dumps(
                    {
                        "run_id": run_id,
                        "project_id": command.project_id,
                        "demand_id": demand_id,
                        "stage": "grill",
                    }
                )
                if job_status == "pending":
                    cur.execute(
                        """
                        INSERT INTO outbox (
                            event_type, aggregate_type, aggregate_id, payload,
                            target_system, status, retry_count, created_at
                        ) VALUES ('intake_accepted', 'run', ?, ?, 'cloud_dbos', 'pending', 0, ?)
                        """,
                        (run_id, outbox_payload, now_iso),
                    )
                if dependency_cause:
                    cur.execute("UPDATE jobs SET cause_code = ? WHERE run_id = ?", (dependency_cause, run_id))
            else:
                # Documentary mode
                run_id = None
                initial_job_id = None
                cur.execute(
                    """
                    INSERT INTO runs (
                        run_id, project_id, demand_id, demand_version, runtime_owner,
                        mode, status, plan_digest, config_version, created_at, updated_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, '1.0', ?, ?, ?)
                    """,
                    (
                        f"doc-{demand_id}",
                        command.project_id,
                        demand_id,
                        demand_version,
                        self.runtime_owner,
                        command.mode,
                        digest,
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )

            cur.execute(
                """
                INSERT INTO intake_commands (
                    channel, external_id, project_id, payload_digest, payload,
                    mode, policy_ref, demand_id, demand_version, run_id,
                    initial_job_id, committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    command.channel,
                    command.external_id,
                    command.project_id,
                    digest,
                    json.dumps(command.payload),
                    command.mode,
                    command.policy_ref,
                    demand_id,
                    demand_version,
                    run_id,
                    initial_job_id,
                    now_iso,
                ),
            )
            conn.commit()
            return IntakeReceipt(
                demand_id=demand_id,
                demand_version=demand_version,
                run_id=run_id,
                initial_job_id=initial_job_id,
                mode=command.mode,
                committed_at=now_iso,
            )
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()















    def get_manual_ticket_owner(self, project_id: str, ticket_id: str, *, now: datetime) -> str | None:
        """Read the durable manual-run admission guard for one project/ticket."""
        from core.line.manual_ownership import active_manual_owner

        conn = self._connect()
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_run_events'"
            ).fetchone()
            if exists is None:
                return None  # Explicit compatibility with pre-local-progress databases.
            rows = conn.execute(
                "SELECT run_id, phase, status, at FROM local_run_events "
                "WHERE project_id = ? AND ticket_id = ? ORDER BY event_id DESC",
                (project_id, ticket_id),
            ).fetchall()
            return active_manual_owner((dict(row) for row in rows), now=now)
        finally:
            conn.close()

    def get_active_ticket_reservation(
        self, project_id: str, ticket_id: str, *, now: datetime
    ) -> FleetReservation | None:
        """Read the canonical, unexpired ownership row shared by launchers and fleet workers."""
        conn = self._connect()
        try:
            row = conn.execute(
                """SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                          acquired_at, heartbeat_at, expires_at, metadata
                   FROM fleet_reservations
                   WHERE project_id = ? AND ticket_id = ? AND status = 'active' AND expires_at > ?""",
                (project_id, ticket_id, now.isoformat()),
            ).fetchone()
            return self._row_to_reservation(row) if row is not None else None
        finally:
            conn.close()

    def get_run_status(self, run_id: str) -> dict[str, Any] | None:
        """Full status of a run and its jobs (HF-27-10 canary observer).

        Mirrors `PostgresControlStore.get_run_status`'s mock-mode branch so
        callers that only need read-only stage telemetry (timings, cost,
        retries, cause_code) can use either backend interchangeably without
        reimplementing the join.
        """
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,))
            run_row = cur.fetchone()
            if not run_row:
                return None
            cur.execute("SELECT * FROM jobs WHERE run_id = ? ORDER BY created_at ASC", (run_id,))
            jobs = []
            for j in cur.fetchall():
                job_d = dict(j)
                for ref_key in ("output_refs", "evidence_refs"):
                    if isinstance(job_d.get(ref_key), str):
                        try:
                            job_d[ref_key] = json.loads(job_d[ref_key])
                        except (TypeError, json.JSONDecodeError):
                            job_d[ref_key] = []
                jobs.append(job_d)
            res = dict(run_row)
            res["jobs"] = jobs
            return res
        finally:
            conn.close()

    def find_intake_runs(self, channel: str, external_id: str) -> list[tuple[str, str | None]]:
        """`(external_id, run_id)` of every intake for `channel` whose external id is `external_id`
        or one of its retry attempts (`<external_id>:a<n>`), oldest first.

        Used by the owner intake to find the latest attempt of a ticket without a second table.
        """
        escaped = external_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT external_id, run_id FROM intake_commands "
                "WHERE channel = ? AND (external_id = ? OR external_id LIKE ? ESCAPE '\\') ORDER BY committed_at, external_id",
                (channel, external_id, f"{escaped}:a%"),
            )
            return [(row["external_id"], row["run_id"]) for row in cur.fetchall()]
        finally:
            conn.close()


    def upsert_ticket(self, project_id: str, ticket_id: str, status: str, payload: dict[str, Any], now: datetime) -> None:
        """Idempotent write of one queue ticket (USR-343): source of truth for the development queue."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO tickets (project_id, ticket_id, status, payload, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, ticket_id) DO UPDATE SET status=excluded.status, "
                "payload=excluded.payload, updated_at=excluded.updated_at",
                (project_id, ticket_id, status, json.dumps(payload, ensure_ascii=False), now.isoformat()),
            )

    def list_tickets(self, project_id: str | None = None) -> list[dict[str, Any]]:
        sql, params = "SELECT payload FROM tickets", ()
        if project_id:
            sql, params = sql + " WHERE project_id = ?", (project_id,)
        with self._connect() as conn:
            return [json.loads(r["payload"]) for r in conn.execute(sql + " ORDER BY ticket_id", params)]

    def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        """Single-row lookup by ``ticket_id`` (same raw payload ``list_tickets`` returns)."""
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM tickets WHERE ticket_id = ? LIMIT 1", (ticket_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def upsert_owner_action(self, action_id: str, status: str, payload: dict[str, Any], now: datetime) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO owner_actions (action_id, status, payload, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(action_id) DO UPDATE SET status=excluded.status, "
                "payload=excluded.payload, updated_at=excluded.updated_at",
                (action_id, status, json.dumps(payload, ensure_ascii=False), now.isoformat()),
            )

    def list_owner_actions(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [json.loads(r["payload"]) for r in conn.execute("SELECT payload FROM owner_actions ORDER BY action_id")]


    def claim_quality_run(
        self, project_id: str, domain: str, due_key: str, payload: dict[str, Any], now: datetime, stale_before: datetime
    ) -> bool:
        """Atomically claim one due quality round (USR-449): new key, or a `running` row whose lease went stale."""
        body = json.dumps(payload, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO quality_runs (project_id, domain, due_key, status, payload, updated_at) "
                "VALUES (?, ?, ?, 'running', ?, ?) ON CONFLICT(project_id, domain, due_key) DO NOTHING",
                (project_id, domain, due_key, body, now.isoformat()),
            )
            if cur.rowcount:
                return True
            cur = conn.execute(
                "UPDATE quality_runs SET payload = ?, updated_at = ? WHERE project_id = ? AND domain = ? "
                "AND due_key = ? AND status = 'running' AND updated_at < ?",
                (body, now.isoformat(), project_id, domain, due_key, stale_before.isoformat()),
            )
            return bool(cur.rowcount)

    def finish_quality_run(
        self, project_id: str, domain: str, due_key: str, status: str, payload: dict[str, Any], now: datetime
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE quality_runs SET status = ?, payload = ?, updated_at = ? "
                "WHERE project_id = ? AND domain = ? AND due_key = ?",
                (status, json.dumps(payload, ensure_ascii=False), now.isoformat(), project_id, domain, due_key),
            )

    def list_quality_runs(self, project_id: str, domain: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Most recent quality rounds first (raw payloads)."""
        sql, params = "SELECT payload FROM quality_runs WHERE project_id = ?", [project_id]
        if domain:
            sql, params = sql + " AND domain = ?", [*params, domain]
        with self._connect() as conn:
            rows = conn.execute(sql + " ORDER BY updated_at DESC LIMIT ?", (*params, limit))
            return [json.loads(r["payload"]) for r in rows]

    def find_job(self, run_id: str, stage: str, status: str | None = None) -> JobKey | None:
        """The highest-iteration job for `(run_id, stage)`, optionally filtered by `status`.

        Used by `core.line.human` and the Telegram callback routing to
        resolve the exact `JobKey` (including its current `iteration`) to
        resume for a `waiting_human` job, without either side guessing it.
        """
        conn = self._connect()
        try:
            cur = conn.cursor()
            if status:
                cur.execute(
                    """
                    SELECT ticket_id, plan_version, iteration FROM jobs
                    WHERE run_id = ? AND stage = ? AND status = ?
                    ORDER BY iteration DESC LIMIT 1
                    """,
                    (run_id, stage, status),
                )
            else:
                cur.execute(
                    """
                    SELECT ticket_id, plan_version, iteration FROM jobs
                    WHERE run_id = ? AND stage = ?
                    ORDER BY iteration DESC LIMIT 1
                    """,
                    (run_id, stage),
                )
            row = cur.fetchone()
            if not row:
                return None
            return JobKey(
                run_id=run_id,
                ticket_id=row["ticket_id"],
                plan_version=row["plan_version"],
                stage=stage,
                iteration=row["iteration"],
            )
        finally:
            conn.close()

    def resume_job(self, job_key: JobKey, now: datetime) -> bool:
        """Transition a `waiting_human`/`waiting_dependency` job back to `pending` (HF-27-08 D-d).

        Sets `ready_at = now` so the resumed job's claim-wait is measured from
        this resume, not from its original `created_at`. Returns `True` if a
        matching job in a waiting state was found and resumed, `False`
        otherwise (already resumed, wrong stage, or unknown job).
        """
        now_iso = now.isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            # USR-355: a job parked on a missing route that gets resumed (probe saw a route) starts
            # a fresh wall-clock budget, else the old run clock re-parks it on the first miss.
            cur.execute(
                """
                SELECT cause_code FROM jobs
                WHERE run_id = ? AND ticket_id = ? AND plan_version = ? AND stage = ? AND iteration = ?
                  AND status IN ('waiting_human', 'waiting_dependency')
                """,
                (job_key.run_id, job_key.ticket_id, job_key.plan_version, job_key.stage, job_key.iteration),
            )
            parked = cur.fetchone()
            reset_budget = bool(parked) and str(parked[0] or "").startswith("no_route_available")
            cur.execute(
                """
                UPDATE jobs
                SET status = 'pending', ready_at = ?, not_before = NULL, updated_at = ?
                WHERE run_id = ? AND ticket_id = ? AND plan_version = ? AND stage = ? AND iteration = ?
                  AND status IN ('waiting_human', 'waiting_dependency')
                """,
                (now_iso, now_iso, job_key.run_id, job_key.ticket_id, job_key.plan_version, job_key.stage, job_key.iteration),
            )
            resumed = cur.rowcount > 0
            if resumed and reset_budget:
                cur.execute("UPDATE runs SET budget_reset_at = ? WHERE run_id = ?", (now_iso, job_key.run_id))
            if resumed:
                # Heal legacy rows: a run closed as `completed` while this job was
                # parked is live again (idempotent; same transaction).
                cur.execute(
                    "UPDATE runs SET status = 'active', completed_at = NULL, updated_at = ? "
                    "WHERE run_id = ? AND status = 'completed'",
                    (now_iso, job_key.run_id),
                )
            conn.commit()
            return resumed
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()



    def list_active_run_ids(self) -> list[str]:
        """Ids of every run whose `runs.status` is `active`, oldest first (USR-142 orphan-run sweep)."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT run_id FROM runs WHERE status = 'active' ORDER BY created_at ASC")
            return [str(row["run_id"]) for row in cur.fetchall()]
        finally:
            conn.close()



    def get_run_budget_started_at(self, run_id: str) -> str | None:
        """Start of the run's wall-clock budget: `created_at`, or the last no-route resume if later (USR-355)."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT created_at, budget_reset_at FROM runs WHERE run_id = ?", (run_id,))
            row = cur.fetchone()
        finally:
            conn.close()
        if not row:
            return None
        created, reset = row["created_at"], row["budget_reset_at"]
        if not reset:
            return created
        try:
            a = datetime.fromisoformat(str(created)); b = datetime.fromisoformat(str(reset))
            a = a if a.tzinfo else a.replace(tzinfo=UTC); b = b if b.tzinfo else b.replace(tzinfo=UTC)
            return reset if b > a else created
        except ValueError:
            return created

    def get_run_created_at(self, run_id: str) -> str | None:
        """ISO `created_at` of `run_id`'s `runs` row, or `None` if unknown.

        Used to bound `not_before`-carrying retries (e.g. `ci_pending`,
        transient deploy retries) by `RunCaps.wall_clock_hours` instead of a
        retry count (HF-27-08 review item 2).
        """
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT created_at FROM runs WHERE run_id = ?", (run_id,))
            row = cur.fetchone()
            return row["created_at"] if row else None
        finally:
            conn.close()





    def cancel_run(
        self,
        run_id: str,
        *,
        reason: str = "owner_cancelled",
        actor: str = "owner",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Cancels a line run and all its open jobs with audit logging (USR-123)."""
        current_time = now or datetime.now(UTC)
        now_iso = current_time.isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute("SELECT run_id, status FROM runs WHERE run_id = ?", (run_id,))
            run_row = cur.fetchone()
            if not run_row:
                conn.rollback()
                return {"ok": False, "error": f"run not found: {run_id}", "run_id": run_id}

            # 1. Cancel all open jobs (pending, running, waiting_human, waiting_dependency)
            cur.execute(
                f"""
                UPDATE jobs
                SET status = 'cancelled',
                    cause_code = ?,
                    finished_at = ?,
                    updated_at = ?,
                    current_lease_id = NULL
                WHERE run_id = ? AND status IN ({_RUN_OPEN_JOB_STATUSES_SQL})
                """,
                (reason, now_iso, now_iso, run_id),
            )
            jobs_cancelled = cur.rowcount

            # 2. Release active claims
            cur.execute(
                "UPDATE claims SET status = 'released' WHERE run_id = ? AND status = 'active'",
                (run_id,),
            )

            # 2b. Cancel active fleet reservations for this run (USR-281)
            cur.execute(
                "UPDATE fleet_reservations SET status = 'cancelled', heartbeat_at = ? WHERE run_id = ? AND status IN ('active', 'draining')",
                (now_iso, run_id),
            )

            # 3. Cancel the run
            cur.execute(
                "UPDATE runs SET status = 'cancelled', completed_at = ?, updated_at = ? WHERE run_id = ?",
                (now_iso, now_iso, run_id),
            )

            # 4. Record audit event
            audit_payload = json.dumps({
                "reason": reason,
                "actor": actor,
                "jobs_cancelled": jobs_cancelled,
            })
            cur.execute(
                """
                INSERT INTO outbox (
                    event_type, aggregate_type, aggregate_id, payload,
                    target_system, status, retry_count, created_at
                ) VALUES ('run_cancelled', 'run', ?, ?, 'audit', 'pending', 0, ?)
                """,
                (run_id, audit_payload, now_iso),
            )

            conn.commit()
            return {
                "ok": True,
                "run_id": run_id,
                "jobs_cancelled": jobs_cancelled,
                "message": f"Run {run_id} cancelado com sucesso ({jobs_cancelled} jobs cancelados).",
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _row_to_reservation(row: sqlite3.Row) -> FleetReservation:
        raw_meta = row["metadata"]
        try:
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
        except Exception:
            meta = {}
        return FleetReservation(
            reservation_id=row["reservation_id"],
            project_id=row["project_id"],
            ticket_id=row["ticket_id"],
            run_id=row["run_id"],
            host_id=row["host_id"],
            status=row["status"],
            fencing_token=row["fencing_token"],
            acquired_at=str(row["acquired_at"]),
            heartbeat_at=str(row["heartbeat_at"]),
            expires_at=str(row["expires_at"]),
            metadata=meta,
        )

    @staticmethod
    def _requeue_expired_fleet_run(cur: sqlite3.Cursor, run_id: str, now_iso: str) -> None:
        """Return in-flight jobs to pending when their owning fleet host loses its lease."""
        cur.execute(
            """
            UPDATE jobs
            SET status = 'pending', cause_code = 'FLEET_RESERVATION_EXPIRED',
                fencing_token = fencing_token + 1, current_lease_id = NULL,
                started_at = NULL, updated_at = ?
            WHERE run_id = ? AND status = 'running'
            """,
            (now_iso, run_id),
        )
        cur.execute(
            "UPDATE claims SET status = 'released' WHERE run_id = ? AND status = 'active'",
            (run_id,),
        )

    @staticmethod
    def _expire_fleet_reservations(cur: sqlite3.Cursor, now_iso: str) -> None:
        """Expire stale reservations and return their running work to the queue."""
        cur.execute(
            """
            SELECT run_id FROM fleet_reservations
            WHERE status IN ('active', 'draining') AND expires_at <= ?
            """,
            (now_iso,),
        )
        expiring_runs = [str(row["run_id"]) for row in cur.fetchall()]
        cur.execute(
            """
            UPDATE fleet_reservations
            SET status = 'expired'
            WHERE status IN ('active', 'draining') AND expires_at <= ?
            """,
            (now_iso,),
        )
        for run_id in expiring_runs:
            SQLiteControlStore._requeue_expired_fleet_run(cur, run_id, now_iso)

    def reserve_cycle(
        self,
        project_id: str,
        ticket_id: str,
        run_id: str,
        host_id: str,
        now: datetime,
        lease_duration_sec: int = 45,
        max_fleet_slots: int = 3,
        metadata: dict[str, Any] | None = None,
    ) -> FleetReservation:
        """Atomically reserve a demand cycle on a specific fleet host (USR-281)."""
        now_iso = now.isoformat()
        expires_at = (now + timedelta(seconds=lease_duration_sec)).isoformat()

        max_retries = 10
        for attempt in range(max_retries):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.cursor()

                # 1. Sweep expired active reservations to release slots
                self._expire_fleet_reservations(cur, now_iso)

                # 2. Check active ticket uniqueness
                cur.execute(
                    """
                    SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                           acquired_at, heartbeat_at, expires_at, metadata
                    FROM fleet_reservations
                    WHERE project_id = ? AND ticket_id = ? AND status = 'active'
                    """,
                    (project_id, ticket_id),
                )
                ticket_row = cur.fetchone()
                if ticket_row:
                    if ticket_row["run_id"] == run_id and ticket_row["host_id"] == host_id:
                        conn.commit()
                        return self._row_to_reservation(ticket_row)
                    conn.rollback()
                    raise TicketAlreadyActiveError(
                        f"Ticket '{ticket_id}' in project '{project_id}' already has active reservation "
                        f"'{ticket_row['reservation_id']}' on host '{ticket_row['host_id']}'.",
                        reservation_id=str(ticket_row["reservation_id"]), project_id=str(ticket_row["project_id"]),
                        ticket_id=str(ticket_row["ticket_id"]), run_id=str(ticket_row["run_id"]),
                        host_id=str(ticket_row["host_id"]),
                    )

                # 3. Check 1 cycle per host
                cur.execute(
                    """
                    SELECT reservation_id, ticket_id, run_id
                    FROM fleet_reservations
                    WHERE host_id = ? AND status = 'active'
                    """,
                    (host_id,),
                )
                host_row = cur.fetchone()
                if host_row:
                    conn.rollback()
                    raise HostBusyError(
                        f"Host '{host_id}' already has active reservation '{host_row['reservation_id']}' "
                        f"for ticket '{host_row['ticket_id']}'."
                    )

                # 4. Check fleet ceiling of max 3 active cycles
                cur.execute(
                    "SELECT COUNT(*) as count FROM fleet_reservations WHERE status = 'active'"
                )
                count = cur.fetchone()["count"]
                if count >= max_fleet_slots:
                    conn.rollback()
                    raise FleetCapacityExceededError(
                        f"Fleet capacity ceiling of {max_fleet_slots} active cycles reached (currently {count} active)."
                    )

                # 5. Insert new reservation
                reservation_id = f"fres-{uuid4().hex[:12]}"
                meta_json = json.dumps(metadata or {})
                cur.execute(
                    """
                    INSERT INTO fleet_reservations (
                        reservation_id, project_id, ticket_id, run_id, host_id,
                        status, fencing_token, acquired_at, heartbeat_at, expires_at, metadata
                    ) VALUES (?, ?, ?, ?, ?, 'active', 1, ?, ?, ?, ?)
                    """,
                    (
                        reservation_id,
                        project_id,
                        ticket_id,
                        run_id,
                        host_id,
                        now_iso,
                        now_iso,
                        expires_at,
                        meta_json,
                    ),
                )
                conn.commit()
                return FleetReservation(
                    reservation_id=reservation_id,
                    project_id=project_id,
                    ticket_id=ticket_id,
                    run_id=run_id,
                    host_id=host_id,
                    status="active",
                    fencing_token=1,
                    acquired_at=now_iso,
                    heartbeat_at=now_iso,
                    expires_at=expires_at,
                    metadata=metadata or {},
                )
            except sqlite3.IntegrityError as ie:
                conn.rollback()
                msg = str(ie).lower()
                if "host" in msg:
                    raise HostBusyError(f"Host '{host_id}' already has active reservation.") from ie
                elif "ticket" in msg:
                    raise TicketAlreadyActiveError(f"Ticket '{ticket_id}' in project '{project_id}' already has active reservation.") from ie
                raise ReservationConflictError(f"Fleet reservation integrity conflict: {ie}") from ie
            except sqlite3.OperationalError as oe:
                conn.rollback()
                err_msg = str(oe).lower()
                if ("locked" in err_msg or "busy" in err_msg) and attempt < max_retries - 1:
                    time.sleep(0.02 * (attempt + 1))
                    continue
                if "locked" in err_msg or "busy" in err_msg:
                    raise HostBusyError(f"Host '{host_id}' lock contention: {oe}") from oe
                raise
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def heartbeat_reservation(
        self,
        reservation_id: str,
        fencing_token: int,
        now: datetime,
        lease_duration_sec: int | None = None,
    ) -> FleetReservation:
        """Extend active cycle reservation lease (USR-281)."""
        now_iso = now.isoformat()
        dur = lease_duration_sec if lease_duration_sec is not None else self.lease_duration_sec
        new_expires_at = (now + timedelta(seconds=dur)).isoformat()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                       acquired_at, heartbeat_at, expires_at, metadata
                FROM fleet_reservations
                WHERE reservation_id = ?
                """,
                (reservation_id,),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                raise StaleLeaseError(f"Reservation '{reservation_id}' not found.")
            if row["status"] not in ("active", "draining"):
                conn.rollback()
                raise StaleLeaseError(f"Reservation '{reservation_id}' is in non-active status '{row['status']}'.")
            if row["fencing_token"] != fencing_token:
                conn.rollback()
                raise StaleLeaseError(
                    f"Fencing token mismatch on heartbeat: token={fencing_token}, active={row['fencing_token']}."
                )
            res_expires = datetime.fromisoformat(str(row["expires_at"]))
            if res_expires.tzinfo is None and now.tzinfo is not None:
                res_expires = res_expires.replace(tzinfo=now.tzinfo)
            elif res_expires.tzinfo is not None and now.tzinfo is None:
                now_comp = now.replace(tzinfo=res_expires.tzinfo)
            else:
                now_comp = now
            if res_expires <= now_comp:
                cur.execute("UPDATE fleet_reservations SET status = 'expired' WHERE reservation_id = ?", (reservation_id,))
                self._requeue_expired_fleet_run(cur, row["run_id"], now_iso)
                conn.commit()
                raise StaleLeaseError(f"Reservation '{reservation_id}' expired at {row['expires_at']}.")

            cur.execute(
                """
                UPDATE fleet_reservations
                SET heartbeat_at = ?, expires_at = ?
                WHERE reservation_id = ?
                """,
                (now_iso, new_expires_at, reservation_id),
            )
            conn.commit()
            return FleetReservation(
                reservation_id=row["reservation_id"],
                project_id=row["project_id"],
                ticket_id=row["ticket_id"],
                run_id=row["run_id"],
                host_id=row["host_id"],
                status=row["status"],
                fencing_token=row["fencing_token"],
                acquired_at=str(row["acquired_at"]),
                heartbeat_at=now_iso,
                expires_at=new_expires_at,
                metadata=json.loads(row["metadata"]) if isinstance(row["metadata"], str) else (row["metadata"] or {}),
            )
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def release_reservation(
        self,
        reservation_id: str,
        fencing_token: int,
        status: str = "released",
        now: datetime | None = None,
    ) -> FleetReservation:
        """Release active cycle reservation (USR-281)."""
        now_dt = now or datetime.now(UTC)
        now_iso = now_dt.isoformat()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                       acquired_at, heartbeat_at, expires_at, metadata
                FROM fleet_reservations
                WHERE reservation_id = ?
                """,
                (reservation_id,),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                raise StaleLeaseError(f"Reservation '{reservation_id}' not found.")
            if row["fencing_token"] != fencing_token:
                conn.rollback()
                raise StaleLeaseError(
                    f"Fencing token mismatch on release: token={fencing_token}, active={row['fencing_token']}."
                )
            if row["status"] in ("released", "completed", "failed", "cancelled"):
                conn.commit()
                return self._row_to_reservation(row)
            if row["status"] == "expired":
                conn.rollback()
                raise StaleLeaseError(f"Reservation '{reservation_id}' has already expired and cannot be released.")

            cur.execute(
                "UPDATE fleet_reservations SET status = ?, heartbeat_at = ? WHERE reservation_id = ?",
                (status, now_iso, reservation_id),
            )
            conn.commit()
            return FleetReservation(
                reservation_id=row["reservation_id"],
                project_id=row["project_id"],
                ticket_id=row["ticket_id"],
                run_id=row["run_id"],
                host_id=row["host_id"],
                status=status,
                fencing_token=row["fencing_token"],
                acquired_at=str(row["acquired_at"]),
                heartbeat_at=now_iso,
                expires_at=str(row["expires_at"]),
                metadata=json.loads(row["metadata"]) if isinstance(row["metadata"], str) else (row["metadata"] or {}),
            )
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_reservation(self, reservation_id: str) -> FleetReservation | None:
        """Retrieve reservation by ID (USR-281)."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                       acquired_at, heartbeat_at, expires_at, metadata
                FROM fleet_reservations
                WHERE reservation_id = ?
                """,
                (reservation_id,),
            )
            row = cur.fetchone()
            return self._row_to_reservation(row) if row else None
        finally:
            conn.close()

    def get_active_reservation_for_ticket(
        self, project_id: str, ticket_id: str
    ) -> FleetReservation | None:
        """Find active reservation for a project ticket (USR-281)."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                       acquired_at, heartbeat_at, expires_at, metadata
                FROM fleet_reservations
                WHERE project_id = ? AND ticket_id = ? AND status = 'active'
                """,
                (project_id, ticket_id),
            )
            row = cur.fetchone()
            return self._row_to_reservation(row) if row else None
        finally:
            conn.close()

    def get_active_reservation_for_host(self, host_id: str) -> FleetReservation | None:
        """Find active reservation currently occupying a host (USR-281)."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                       acquired_at, heartbeat_at, expires_at, metadata
                FROM fleet_reservations
                WHERE host_id = ? AND status = 'active'
                """,
                (host_id,),
            )
            row = cur.fetchone()
            return self._row_to_reservation(row) if row else None
        finally:
            conn.close()

    def get_active_reservation_for_run(self, run_id: str) -> FleetReservation | None:
        """Find active reservation for a run (USR-282)."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                       acquired_at, heartbeat_at, expires_at, metadata
                FROM fleet_reservations
                WHERE run_id = ? AND status IN ('active', 'draining')
                """,
                (run_id,),
            )
            row = cur.fetchone()
            return self._row_to_reservation(row) if row else None
        finally:
            conn.close()

    def list_active_reservations(self) -> list[FleetReservation]:
        """List all active fleet reservations (USR-281)."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                       acquired_at, heartbeat_at, expires_at, metadata
                FROM fleet_reservations
                WHERE status IN ('active', 'draining')
                ORDER BY acquired_at ASC
                """
            )
            return [self._row_to_reservation(row) for row in cur.fetchall()]
        finally:
            conn.close()

    def drain_host(self, host_id: str, reason: str, now: datetime) -> int:
        """Mark host and any active reservations for drain (USR-281)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, metadata
                FROM fleet_reservations
                WHERE host_id = ? AND status = 'active'
                """,
                (host_id,),
            )
            rows = cur.fetchall()
            for r in rows:
                meta = json.loads(r["metadata"]) if isinstance(r["metadata"], str) else (r["metadata"] or {})
                meta["drain_reason"] = reason
                cur.execute(
                    "UPDATE fleet_reservations SET status = 'draining', metadata = ? WHERE reservation_id = ?",
                    (json.dumps(meta), r["reservation_id"]),
                )
            conn.commit()
            return len(rows)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


    def reconcile_fleet_reservations(self, now: datetime) -> list[FleetReservation]:
        """Sweep expired fleet reservations and release slots (USR-281)."""
        now_iso = now.isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute(
                """
                SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                       acquired_at, heartbeat_at, expires_at, metadata
                FROM fleet_reservations
                WHERE status IN ('active', 'draining') AND expires_at <= ?
                """,
                (now_iso,),
            )
            rows = cur.fetchall()
            expired: list[FleetReservation] = []
            for r in rows:
                res = self._row_to_reservation(r)
                expired.append(res)
                cur.execute(
                    "UPDATE fleet_reservations SET status = 'expired' WHERE reservation_id = ?",
                    (r["reservation_id"],),
                )
                self._requeue_expired_fleet_run(cur, res.run_id, now_iso)
                cur.execute(
                    """
                    INSERT INTO reconciliation_ledger (
                        cycle_id, action_type, target_key, reason, status, recorded_at
                    ) VALUES (?, 'expire_fleet_reservation', ?, 'lease_expired', 'success', ?)
                    """,
                    (
                        f"recon-{uuid4().hex[:8]}",
                        json.dumps({"reservation_id": res.reservation_id, "ticket_id": res.ticket_id, "host_id": res.host_id}),
                        now_iso,
                    ),
                )
            conn.commit()
            return expired
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


