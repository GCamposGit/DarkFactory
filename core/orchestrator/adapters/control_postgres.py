"""PostgreSQL and Cloud DBOS adapter for the HF-05 ControlStore protocol.

Governed by ADR-HF-001, CONTRACTS.md, and control.json.
Provides production PostgreSQL execution with transactional outbox,
SELECT FOR UPDATE SKIP LOCKED, monotonic fencing, and explicitly configured test mocks.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any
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
    StoreUnavailableError,
    TicketAlreadyActiveError,
    normalize_cause_code,
)
from core.workflow.control_store import (
    ControlStore, SQLiteControlStore, RUN_OPEN_JOB_STATUSES, dependency_plan,
)
from core.orchestrator.cloud_db import resolve_control_database

logger = logging.getLogger(__name__)

POSTGRES_DDL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id VARCHAR(160) PRIMARY KEY,
    project_id VARCHAR(160) NOT NULL,
    demand_id VARCHAR(160) NOT NULL,
    demand_version VARCHAR(64) NOT NULL,
    runtime_owner VARCHAR(32) NOT NULL CHECK (runtime_owner IN ('hf05_sqlite', 'df11_legacy', 'cloud_dbos_postgres')),
    mode VARCHAR(32) NOT NULL CHECK (mode IN ('autonomous', 'documentary')),
    status VARCHAR(32) NOT NULL DEFAULT 'active',
    plan_digest VARCHAR(64) NOT NULL,
    config_version VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMPTZ,
    parent_run_id VARCHAR(160),
    CONSTRAINT uq_runs_project_demand UNIQUE (project_id, demand_id, demand_version)
);

ALTER TABLE runs ADD COLUMN IF NOT EXISTS budget_reset_at TIMESTAMPTZ;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS parent_run_id VARCHAR(160);

CREATE INDEX IF NOT EXISTS idx_runs_status ON runs (status);

CREATE TABLE IF NOT EXISTS jobs (
    run_id VARCHAR(160) NOT NULL REFERENCES runs(run_id) ON DELETE RESTRICT,
    ticket_id VARCHAR(64) NOT NULL,
    plan_version VARCHAR(64) NOT NULL,
    stage VARCHAR(64) NOT NULL,
    iteration INTEGER NOT NULL CHECK (iteration >= 0),
    status VARCHAR(32) NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'running', 'succeeded', 'retry', 'replan', 'waiting_dependency', 'waiting_human', 'cancelled', 'failed')
    ),
    role VARCHAR(64) NOT NULL,
    required_capabilities JSONB NOT NULL DEFAULT '[]'::jsonb,
    fencing_token INTEGER NOT NULL DEFAULT 0,
    current_lease_id VARCHAR(160),
    timeout_seconds INTEGER NOT NULL DEFAULT 1800,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    cause_code VARCHAR(64),
    actual_cost NUMERIC(10, 4) NOT NULL DEFAULT 0.0000,
    output_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    not_before TIMESTAMPTZ,
    ready_at TIMESTAMPTZ,
    PRIMARY KEY (run_id, ticket_id, plan_version, stage, iteration)
);

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS not_before TIMESTAMPTZ;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS ready_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_jobs_claim_lookup ON jobs (status, role) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_jobs_run_id ON jobs (run_id);

CREATE TABLE IF NOT EXISTS claims (
    lease_id VARCHAR(160) PRIMARY KEY,
    run_id VARCHAR(160) NOT NULL,
    ticket_id VARCHAR(64) NOT NULL,
    plan_version VARCHAR(64) NOT NULL,
    stage VARCHAR(64) NOT NULL,
    iteration INTEGER NOT NULL,
    owner VARCHAR(160) NOT NULL,
    fencing_token INTEGER NOT NULL,
    reservation_id VARCHAR(160) NOT NULL,
    route_ref VARCHAR(160) NOT NULL,
    acquired_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released', 'expired', 'stolen')),
    FOREIGN KEY (run_id, ticket_id, plan_version, stage, iteration)
        REFERENCES jobs(run_id, ticket_id, plan_version, stage, iteration) ON DELETE RESTRICT,
    CONSTRAINT uq_claims_job_fencing UNIQUE (run_id, ticket_id, plan_version, stage, iteration, fencing_token)
);

CREATE INDEX IF NOT EXISTS idx_claims_expiry_sweep ON claims (expires_at, status) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS outbox (
    outbox_id BIGSERIAL PRIMARY KEY,
    event_type VARCHAR(64) NOT NULL,
    aggregate_type VARCHAR(64) NOT NULL,
    aggregate_id VARCHAR(160) NOT NULL,
    payload JSONB NOT NULL,
    target_system VARCHAR(64) NOT NULL DEFAULT 'cloud_dbos',
    status VARCHAR(32) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'published', 'failed', 'dead_letter')),
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    published_at TIMESTAMPTZ,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_outbox_pending_dispatch ON outbox (status, created_at) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS external_operations (
    operation_key VARCHAR(256) PRIMARY KEY,
    request_digest VARCHAR(64) NOT NULL,
    provider VARCHAR(64) NOT NULL,
    external_id VARCHAR(256),
    status VARCHAR(32) NOT NULL CHECK (status IN ('prepared', 'sent', 'unknown', 'succeeded', 'failed')),
    claim_lease_id VARCHAR(160),
    fencing_token INTEGER NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    response_digest VARCHAR(64),
    error_details TEXT
);

CREATE INDEX IF NOT EXISTS idx_ext_ops_provider_status ON external_operations (provider, status);

CREATE TABLE IF NOT EXISTS reconciliation_ledger (
    entry_id BIGSERIAL PRIMARY KEY,
    cycle_id VARCHAR(160) NOT NULL,
    action_type VARCHAR(64) NOT NULL,
    target_key JSONB NOT NULL,
    reason VARCHAR(256) NOT NULL,
    status VARCHAR(32) NOT NULL CHECK (status IN ('success', 'failed', 'skipped')),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_recon_cycle_time ON reconciliation_ledger (cycle_id, recorded_at);

CREATE TABLE IF NOT EXISTS intake_commands (
    channel VARCHAR(64) NOT NULL,
    external_id VARCHAR(256) NOT NULL,
    project_id VARCHAR(160) NOT NULL,
    payload_digest VARCHAR(64) NOT NULL,
    payload JSONB NOT NULL,
    mode VARCHAR(32) NOT NULL,
    policy_ref VARCHAR(160) NOT NULL,
    demand_id VARCHAR(160) NOT NULL,
    demand_version VARCHAR(64) NOT NULL,
    run_id VARCHAR(160),
    initial_job_id VARCHAR(160),
    committed_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (channel, external_id)
);

CREATE TABLE IF NOT EXISTS grill_answers (
    run_id VARCHAR(160) NOT NULL,
    question_id VARCHAR(160) NOT NULL,
    choice TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (run_id, question_id)
);

CREATE TABLE IF NOT EXISTS tickets (
    project_id VARCHAR(160) NOT NULL,
    ticket_id VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (project_id, ticket_id)
);

CREATE TABLE IF NOT EXISTS owner_actions (
    action_id VARCHAR(64) PRIMARY KEY,
    status VARCHAR(32) NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS quality_runs (
    project_id VARCHAR(160) NOT NULL,
    domain VARCHAR(32) NOT NULL,
    due_key VARCHAR(160) NOT NULL,
    status VARCHAR(32) NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (project_id, domain, due_key)
);

CREATE INDEX IF NOT EXISTS idx_quality_runs_recent ON quality_runs (project_id, domain, updated_at);

CREATE TABLE IF NOT EXISTS fleet_reservations (
    reservation_id VARCHAR(160) PRIMARY KEY,
    project_id VARCHAR(160) NOT NULL,
    ticket_id VARCHAR(64) NOT NULL,
    run_id VARCHAR(160) NOT NULL,
    host_id VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released', 'expired', 'stolen', 'draining', 'completed', 'failed', 'cancelled')),
    fencing_token INTEGER NOT NULL DEFAULT 1,
    acquired_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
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
    ON fleet_reservations (expires_at, status) 
    WHERE status = 'active';
"""


class PostgresControlStore:
    """PostgreSQL implementation of ControlStore; connection failures never enable mocks."""

    def __init__(
        self,
        database_url: str | None = None,
        mock_mode: bool = False,
        runtime_owner: str = RuntimeOwner.CLOUD_DBOS_POSTGRES.value,
        lease_duration_sec: int = 45,
    ) -> None:
        self.runtime_owner = runtime_owner
        self.lease_duration_sec = lease_duration_sec
        self.raw_url = database_url or os.environ.get("DARKFAC_HF02_DATABASE_URL")
        self._resolved_database = resolve_control_database(database_url=self.raw_url)
        self._psycopg = None

        if mock_mode or not self.raw_url or self.raw_url.startswith("mock"):
            self.mock_mode = True
            self._backend: ControlStore = SQLiteControlStore(
                db_path=":memory:",
                runtime_owner=self.runtime_owner,
                lease_duration_sec=self.lease_duration_sec,
            )
        else:
            # Fail closed: a configured PostgreSQL that cannot be reached is an error, never a
            # silent swap to an ephemeral in-memory engine (mutations would "succeed" and vanish).
            try:
                import psycopg  # type: ignore[import-not-found]
            except ImportError as exc:
                raise StoreUnavailableError(f"psycopg is not installed: {exc}") from exc
            self._psycopg = psycopg
            self.mock_mode = False
            self._init_db()

    def _connect(self) -> Any:
        """Open the canonical control-store connection with its shared bounded settings.

        Tests that build a store with ``object.__new__`` and assign ``raw_url``/``_psycopg``
        directly (bypassing ``__init__``) never populate ``_resolved_database``; resolve it
        lazily from ``raw_url`` in that case rather than treating the store as unconfigured.
        """
        resolved = getattr(self, "_resolved_database", None) or resolve_control_database(
            database_url=getattr(self, "raw_url", None)
        )
        if self._psycopg is None or resolved is None:
            raise RuntimeError("PostgreSQL control store is not configured")
        return self._psycopg.connect(resolved.url, **resolved.psycopg_kwargs())

    def _init_db(self) -> None:
        """Initialize PostgreSQL tables if running against a live database."""
        if self.mock_mode:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(POSTGRES_DDL)
                conn.commit()
        except Exception as exc:
            raise StoreUnavailableError(
                f"Failed to initialize PostgreSQL schema ({type(exc).__name__})"
            ) from exc

        # HF-27-08 review item 9: reverted -- see the
        # matching (detailed) comment in
        # core.workflow.control_store.SQLiteControlStore.accept().
        # Stamping the shared grill job broke 25 pre-existing,
        # unrelated tests that reuse project_id="darkfac" as a
        # generic default with no line intent, since the real
        # registered "darkfac" project legitimately has its
        # own repo_url/deploy config.
    def accept(self, command: IntakeCommand, now: datetime) -> IntakeReceipt:
        if self.mock_mode:
            return self._backend.accept(command, now)

        now_utc = now.astimezone(UTC)
        digest = command.payload_digest
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT payload_digest, demand_id, demand_version, run_id, initial_job_id, mode, committed_at "
                        "FROM intake_commands WHERE channel = %s AND external_id = %s FOR UPDATE",
                        (command.channel, command.external_id),
                    )
                    row = cur.fetchone()
                    if row:
                        p_digest, d_id, d_ver, r_id, j_id, m_mode, c_at = row
                        if p_digest != digest:
                            raise IdempotencyConflict(
                                f"Command with channel='{command.channel}' and external_id='{command.external_id}' "
                                f"already accepted with different payload digest."
                            )
                        return IntakeReceipt(
                            demand_id=d_id,
                            demand_version=d_ver,
                            run_id=r_id if m_mode == "autonomous" else None,
                            initial_job_id=j_id if m_mode == "autonomous" else None,
                            mode=m_mode,
                            committed_at=c_at.isoformat() if hasattr(c_at, "isoformat") else str(c_at),
                        )

                    demand_id = f"dem-{uuid4().hex[:12]}"
                    demand_version = "1.0"

                    if command.mode == "autonomous":
                        run_id = f"run-{uuid4().hex[:12]}"
                        initial_job_id = f"job-{uuid4().hex[:12]}"
                        parent_run_id = str(command.payload.get("depends_on") or "").strip() or None
                        parent = None
                        if parent_run_id:
                            cur.execute("SELECT status FROM runs WHERE run_id = %s", (parent_run_id,))
                            parent = cur.fetchone()
                        run_status, job_status, dependency_cause = dependency_plan(
                            parent_run_id, str(parent[0]) if parent else "unknown"
                        )

                        cur.execute(
                            """
                            INSERT INTO runs (
                                run_id, project_id, demand_id, demand_version, runtime_owner,
                                mode, status, plan_digest, config_version, created_at, updated_at, parent_run_id
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, '1.0', %s, %s, %s)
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
                                now_utc,
                                now_utc,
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
                            ) VALUES (%s, %s, '1.0', 'grill', 0, %s, 'grill_engine', '[]'::jsonb, 0, 1800, 0, 3, 0.0, '[]'::jsonb, '[]'::jsonb, %s, %s, %s)
                            """,
                            (run_id, ticket_id, job_status, now_utc, now_utc, now_utc),
                        )

                        outbox_payload = json.dumps(
                            {"run_id": run_id, "project_id": command.project_id, "demand_id": demand_id, "stage": "grill"}
                        )
                        if job_status == "pending":
                            cur.execute(
                                """
                                INSERT INTO outbox (
                                    event_type, aggregate_type, aggregate_id, payload,
                                    target_system, status, retry_count, created_at
                                ) VALUES ('intake_accepted', 'run', %s, %s::jsonb, 'cloud_dbos', 'pending', 0, %s)
                                """,
                                (run_id, outbox_payload, now_utc),
                            )
                        if dependency_cause:
                            cur.execute("UPDATE jobs SET cause_code = %s WHERE run_id = %s", (dependency_cause, run_id))
                    else:
                        run_id = None
                        initial_job_id = None
                        cur.execute(
                            """
                            INSERT INTO runs (
                                run_id, project_id, demand_id, demand_version, runtime_owner,
                                mode, status, plan_digest, config_version, created_at, updated_at, completed_at
                            ) VALUES (%s, %s, %s, %s, %s, %s, 'completed', %s, '1.0', %s, %s, %s)
                            """,
                            (
                                f"doc-{demand_id}",
                                command.project_id,
                                demand_id,
                                demand_version,
                                self.runtime_owner,
                                command.mode,
                                digest,
                                now_utc,
                                now_utc,
                                now_utc,
                            ),
                        )

                    cur.execute(
                        """
                        INSERT INTO intake_commands (
                            channel, external_id, project_id, payload_digest, payload,
                            mode, policy_ref, demand_id, demand_version, run_id,
                            initial_job_id, committed_at
                        ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s)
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
                            now_utc,
                        ),
                    )
                    conn.commit()

                    return IntakeReceipt(
                        demand_id=demand_id,
                        demand_version=demand_version,
                        run_id=run_id,
                        initial_job_id=initial_job_id,
                        mode=command.mode,
                        committed_at=now_utc.isoformat(),
                    )
        except IdempotencyConflict:
            raise
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL accept failed: {exc}") from exc














    def get_manual_ticket_owner(self, project_id: str, ticket_id: str, *, now: datetime) -> str | None:
        """Read manual ownership from the shared progress table, failing closed on outages."""
        from core.line.manual_ownership import active_manual_owner

        if self.mock_mode:
            return self._backend.get_manual_ticket_owner(project_id, ticket_id, now=now)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT to_regclass('local_run_events')")
                    if cur.fetchone()[0] is None:
                        return None  # Explicit pre-local-progress compatibility.
                    cur.execute(
                        "SELECT run_id, phase, status, at FROM local_run_events "
                        "WHERE project_id = %s AND ticket_id = %s ORDER BY event_id DESC",
                        (project_id, ticket_id),
                    )
                    rows = [dict(zip(("run_id", "phase", "status", "at"), row)) for row in cur.fetchall()]
                    return active_manual_owner(rows, now=now)
        except Exception as exc:
            raise StoreUnavailableError("Manual ownership lookup unavailable") from exc

    def get_active_ticket_reservation(
        self, project_id: str, ticket_id: str, *, now: datetime
    ) -> FleetReservation | None:
        """Read the canonical, unexpired execution lease shared by launchers and fleet workers."""
        if self.mock_mode:
            return self._backend.get_active_ticket_reservation(project_id, ticket_id, now=now)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                                  acquired_at, heartbeat_at, expires_at, metadata
                           FROM fleet_reservations
                           WHERE project_id = %s AND ticket_id = %s AND status = 'active' AND expires_at > %s""",
                        (project_id, ticket_id, now),
                    )
                    row = cur.fetchone()
                    return self._row_to_reservation(row) if row is not None else None
        except Exception as exc:
            raise StoreUnavailableError("Canonical ticket ownership lookup unavailable") from exc

    def get_run_status(self, run_id: str) -> dict[str, Any] | None:
        """Query full status of a run and its jobs."""
        if self.mock_mode:
            conn = self._backend._connect()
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
                    if isinstance(job_d.get("output_refs"), str):
                        try:
                            job_d["output_refs"] = json.loads(job_d["output_refs"])
                        except Exception:
                            job_d["output_refs"] = []
                    if isinstance(job_d.get("evidence_refs"), str):
                        try:
                            job_d["evidence_refs"] = json.loads(job_d["evidence_refs"])
                        except Exception:
                            job_d["evidence_refs"] = []
                    jobs.append(job_d)
                res = dict(run_row)
                res["jobs"] = jobs
                return res
            finally:
                conn.close()

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT run_id, project_id, demand_id, demand_version, runtime_owner,
                               mode, status, plan_digest, config_version, created_at, updated_at, completed_at
                        FROM runs
                        WHERE run_id = %s
                        """,
                        (run_id,),
                    )
                    r = cur.fetchone()
                    if not r:
                        return None
                    run_info = {
                        "run_id": r[0],
                        "project_id": r[1],
                        "demand_id": r[2],
                        "demand_version": r[3],
                        "runtime_owner": r[4],
                        "mode": r[5],
                        "status": r[6],
                        "plan_digest": r[7],
                        "config_version": r[8],
                        "created_at": r[9].isoformat() if hasattr(r[9], "isoformat") else str(r[9]),
                        "updated_at": r[10].isoformat() if hasattr(r[10], "isoformat") else str(r[10]),
                        "completed_at": r[11].isoformat() if r[11] and hasattr(r[11], "isoformat") else (str(r[11]) if r[11] else None),
                    }
                    cur.execute(
                        """
                        SELECT ticket_id, plan_version, stage, iteration, status, role,
                               fencing_token, current_lease_id, actual_cost, output_refs, evidence_refs,
                               created_at, updated_at, started_at, finished_at,
                               cause_code, retry_count
                        FROM jobs
                        WHERE run_id = %s
                        ORDER BY created_at ASC
                        """,
                        (run_id,),
                    )
                    jobs = []
                    for j in cur.fetchall():
                        o_refs = j[9] if isinstance(j[9], list) else (json.loads(j[9]) if j[9] else [])
                        e_refs = j[10] if isinstance(j[10], list) else (json.loads(j[10]) if j[10] else [])
                        jobs.append({
                            "ticket_id": j[0],
                            "plan_version": j[1],
                            "stage": j[2],
                            "iteration": j[3],
                            "status": j[4],
                            "role": j[5],
                            "fencing_token": j[6],
                            "current_lease_id": j[7],
                            "actual_cost": float(j[8]) if j[8] is not None else 0.0,
                            "output_refs": o_refs,
                            "evidence_refs": e_refs,
                            "created_at": j[11].isoformat() if hasattr(j[11], "isoformat") else str(j[11]),
                            "updated_at": j[12].isoformat() if hasattr(j[12], "isoformat") else str(j[12]),
                            "started_at": j[13].isoformat() if j[13] and hasattr(j[13], "isoformat") else (str(j[13]) if j[13] else None),
                            "finished_at": j[14].isoformat() if j[14] and hasattr(j[14], "isoformat") else (str(j[14]) if j[14] else None),
                            # jobs.cause_code / retry_count were never selected here, so every
                            # Postgres-backed reader (the canary alert: "cause_code=None") lost why
                            # a stage failed even though the row carries it.
                            "cause_code": j[15],
                            "retry_count": j[16],
                        })
                    run_info["jobs"] = jobs
                    return run_info
        except Exception as exc:
            logger.warning("PostgreSQL get_run_status failed: %s", exc)
            return None




    def find_intake_runs(self, channel: str, external_id: str) -> list[tuple[str, str | None]]:
        """`(external_id, run_id)` of every intake for `channel` whose external id is `external_id`
        or one of its retry attempts (`<external_id>:a<n>`), oldest first."""
        if self.mock_mode:
            return self._backend.find_intake_runs(channel, external_id)

        escaped = external_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT external_id, run_id FROM intake_commands "
                        "WHERE channel = %s AND (external_id = %s OR external_id LIKE %s) ORDER BY committed_at, external_id",
                        (channel, external_id, f"{escaped}:a%"),
                    )
                    return [(row[0], row[1]) for row in cur.fetchall()]
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL find_intake_runs failed: {exc}") from exc


    def upsert_ticket(self, project_id: str, ticket_id: str, status: str, payload: dict[str, Any], now: datetime) -> None:
        if self.mock_mode:
            return self._backend.upsert_ticket(project_id, ticket_id, status, payload, now)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO tickets (project_id, ticket_id, status, payload, updated_at) "
                        "VALUES (%s, %s, %s, %s::jsonb, %s) ON CONFLICT (project_id, ticket_id) DO UPDATE "
                        "SET status = EXCLUDED.status, payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at",
                        (project_id, ticket_id, status, json.dumps(payload, ensure_ascii=False), now.astimezone(UTC)),
                    )
                conn.commit()
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL upsert_ticket failed: {exc}") from exc

    def list_tickets(self, project_id: str | None = None) -> list[dict[str, Any]]:
        if self.mock_mode:
            return self._backend.list_tickets(project_id)
        sql, params = "SELECT payload::text FROM tickets", ()
        if project_id:
            sql, params = sql + " WHERE project_id = %s", (project_id,)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql + " ORDER BY ticket_id", params)
                    return [json.loads(row[0]) for row in cur.fetchall()]
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL list_tickets failed: {exc}") from exc

    def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        if self.mock_mode:
            return self._backend.get_ticket(ticket_id)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT payload::text FROM tickets WHERE ticket_id = %s LIMIT 1", (ticket_id,))
                    row = cur.fetchone()
                    return json.loads(row[0]) if row else None
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL get_ticket failed: {exc}") from exc

    def upsert_owner_action(self, action_id: str, status: str, payload: dict[str, Any], now: datetime) -> None:
        if self.mock_mode:
            return self._backend.upsert_owner_action(action_id, status, payload, now)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO owner_actions (action_id, status, payload, updated_at) "
                        "VALUES (%s, %s, %s::jsonb, %s) ON CONFLICT (action_id) DO UPDATE "
                        "SET status = EXCLUDED.status, payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at",
                        (action_id, status, json.dumps(payload, ensure_ascii=False), now.astimezone(UTC)),
                    )
                conn.commit()
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL upsert_owner_action failed: {exc}") from exc

    def list_owner_actions(self) -> list[dict[str, Any]]:
        if self.mock_mode:
            return self._backend.list_owner_actions()
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT payload::text FROM owner_actions ORDER BY action_id")
                    return [json.loads(row[0]) for row in cur.fetchall()]
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL list_owner_actions failed: {exc}") from exc


    def claim_quality_run(
        self, project_id: str, domain: str, due_key: str, payload: dict[str, Any], now: datetime, stale_before: datetime
    ) -> bool:
        """Atomically claim one due quality round (USR-449); see the SQLite twin."""
        if self.mock_mode:
            return self._backend.claim_quality_run(project_id, domain, due_key, payload, now, stale_before)
        body = json.dumps(payload, ensure_ascii=False)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO quality_runs (project_id, domain, due_key, status, payload, updated_at) "
                        "VALUES (%s, %s, %s, 'running', %s::jsonb, %s) ON CONFLICT DO NOTHING",
                        (project_id, domain, due_key, body, now.astimezone(UTC)),
                    )
                    claimed = bool(cur.rowcount)
                    if not claimed:
                        cur.execute(
                            "UPDATE quality_runs SET payload = %s::jsonb, updated_at = %s WHERE project_id = %s "
                            "AND domain = %s AND due_key = %s AND status = 'running' AND updated_at < %s",
                            (body, now.astimezone(UTC), project_id, domain, due_key, stale_before.astimezone(UTC)),
                        )
                        claimed = bool(cur.rowcount)
                conn.commit()
                return claimed
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL claim_quality_run failed: {exc}") from exc

    def finish_quality_run(
        self, project_id: str, domain: str, due_key: str, status: str, payload: dict[str, Any], now: datetime
    ) -> None:
        if self.mock_mode:
            return self._backend.finish_quality_run(project_id, domain, due_key, status, payload, now)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE quality_runs SET status = %s, payload = %s::jsonb, updated_at = %s "
                        "WHERE project_id = %s AND domain = %s AND due_key = %s",
                        (status, json.dumps(payload, ensure_ascii=False), now.astimezone(UTC), project_id, domain, due_key),
                    )
                conn.commit()
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL finish_quality_run failed: {exc}") from exc

    def list_quality_runs(self, project_id: str, domain: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        if self.mock_mode:
            return self._backend.list_quality_runs(project_id, domain, limit)
        sql, params = "SELECT payload::text FROM quality_runs WHERE project_id = %s", [project_id]
        if domain:
            sql, params = sql + " AND domain = %s", [*params, domain]
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql + " ORDER BY updated_at DESC LIMIT %s", (*params, limit))
                    return [json.loads(row[0]) for row in cur.fetchall()]
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL list_quality_runs failed: {exc}") from exc

    def find_job(self, run_id: str, stage: str, status: str | None = None) -> JobKey | None:
        """The highest-iteration job for `(run_id, stage)`, optionally filtered by `status`."""
        if self.mock_mode:
            return self._backend.find_job(run_id, stage, status=status)

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    if status:
                        cur.execute(
                            """
                            SELECT ticket_id, plan_version, iteration FROM jobs
                            WHERE run_id = %s AND stage = %s AND status = %s
                            ORDER BY iteration DESC LIMIT 1
                            """,
                            (run_id, stage, status),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT ticket_id, plan_version, iteration FROM jobs
                            WHERE run_id = %s AND stage = %s
                            ORDER BY iteration DESC LIMIT 1
                            """,
                            (run_id, stage),
                        )
                    row = cur.fetchone()
                    if not row:
                        return None
                    return JobKey(run_id=run_id, ticket_id=row[0], plan_version=row[1], stage=stage, iteration=row[2])
        except Exception as exc:
            logger.warning("PostgreSQL find_job failed: %s", exc)
            return None

    def _parked_on_missing_route(self, job_key: JobKey) -> bool:
        """True if the waiting job's cause is `no_route_available*`; any failure reads as False (USR-355)."""
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT cause_code FROM jobs WHERE run_id = %s AND ticket_id = %s AND plan_version = %s "
                        "AND stage = %s AND iteration = %s AND status IN ('waiting_human', 'waiting_dependency')",
                        (job_key.run_id, job_key.ticket_id, job_key.plan_version, job_key.stage, job_key.iteration),
                    )
                    row = cur.fetchone()
                    return bool(row) and str(row[0] or "").startswith("no_route_available")
        except Exception as exc:
            logger.warning("PostgreSQL could not read the park cause of %s: %s", job_key.run_id, exc)
            return False

    def _reset_run_budget(self, run_id: str, now_utc: datetime) -> None:
        """Restart the run's wall-clock budget (USR-355); a failure only degrades to `created_at`."""
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE runs SET budget_reset_at = %s WHERE run_id = %s", (now_utc, run_id))
                conn.commit()
        except Exception as exc:
            logger.warning("PostgreSQL could not reset the wall-clock budget of %s: %s", run_id, exc)

    def get_run_budget_started_at(self, run_id: str) -> str | None:
        """Later of `created_at` and `budget_reset_at`; degrades to `created_at` on any column failure."""
        if self.mock_mode:
            return self._backend.get_run_budget_started_at(run_id)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT GREATEST(created_at, budget_reset_at) FROM runs WHERE run_id = %s", (run_id,))
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        return row[0].isoformat() if hasattr(row[0], "isoformat") else str(row[0])
                    if row:
                        return self.get_run_created_at(run_id)
                    return None
        except Exception as exc:
            logger.warning("PostgreSQL get_run_budget_started_at failed, using created_at: %s", exc)
            return self.get_run_created_at(run_id)

    def resume_job(self, job_key: JobKey, now: datetime) -> bool:
        """Transition a `waiting_human`/`waiting_dependency` job back to `pending` (HF-27-08 D-d)."""
        if self.mock_mode:
            return self._backend.resume_job(job_key, now)

        now_utc = now.astimezone(UTC)
        reset_budget = self._parked_on_missing_route(job_key)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE jobs
                        SET status = 'pending', ready_at = %s, not_before = NULL, updated_at = %s
                        WHERE run_id = %s AND ticket_id = %s AND plan_version = %s AND stage = %s AND iteration = %s
                          AND status IN ('waiting_human', 'waiting_dependency')
                        """,
                        (
                            now_utc,
                            now_utc,
                            job_key.run_id,
                            job_key.ticket_id,
                            job_key.plan_version,
                            job_key.stage,
                            job_key.iteration,
                        ),
                    )
                    resumed = cur.rowcount > 0
                    if resumed:
                        # Heal legacy rows: a run closed as `completed` while this job
                        # was parked is live again (idempotent; same transaction).
                        cur.execute(
                            "UPDATE runs SET status = 'active', completed_at = NULL, updated_at = %s "
                            "WHERE run_id = %s AND status = 'completed'",
                            (now_utc, job_key.run_id),
                        )
                    conn.commit()
                    if resumed and reset_budget:
                        self._reset_run_budget(job_key.run_id, now_utc)
                    return resumed
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL resume_job failed: {exc}") from exc



    def list_active_run_ids(self) -> list[str]:
        """Ids of every run whose `runs.status` is `active`, oldest first (USR-142 orphan-run sweep)."""
        if self.mock_mode:
            return self._backend.list_active_run_ids()

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT run_id FROM runs WHERE status = 'active' ORDER BY created_at ASC")
                    return [str(row[0]) for row in cur.fetchall()]
        except Exception as exc:
            logger.warning("PostgreSQL list_active_run_ids failed: %s", exc)
            return []



    def get_run_created_at(self, run_id: str) -> str | None:
        """ISO `created_at` of `run_id`'s `runs` row, or `None` if unknown."""
        if self.mock_mode:
            return self._backend.get_run_created_at(run_id)

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT created_at FROM runs WHERE run_id = %s", (run_id,))
                    row = cur.fetchone()
                    if not row or row[0] is None:
                        return None
                    return row[0].isoformat() if hasattr(row[0], "isoformat") else str(row[0])
        except Exception as exc:
            logger.warning("PostgreSQL get_run_created_at failed: %s", exc)
            return None



    def cancel_run(
        self,
        run_id: str,
        *,
        reason: str = "owner_cancelled",
        actor: str = "owner",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Cancels a line run and all its open jobs with audit logging (USR-123)."""
        if self.mock_mode:
            return self._backend.cancel_run(run_id, reason=reason, actor=actor, now=now)

        current_time = now or datetime.now(UTC)
        now_utc = current_time.astimezone(UTC)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT run_id, status FROM runs WHERE run_id = %s", (run_id,))
                    row = cur.fetchone()
                    if not row:
                        return {"ok": False, "error": f"run not found: {run_id}", "run_id": run_id}

                    cur.execute(
                        """
                        UPDATE jobs
                        SET status = 'cancelled',
                            cause_code = %s,
                            finished_at = %s,
                            updated_at = %s,
                            current_lease_id = NULL
                        WHERE run_id = %s AND status = ANY(%s)
                        """,
                        (normalize_cause_code(reason), now_utc, now_utc, run_id, list(RUN_OPEN_JOB_STATUSES)),
                    )
                    jobs_cancelled = cur.rowcount

                    cur.execute(
                        "UPDATE claims SET status = 'released' WHERE run_id = %s AND status = 'active'",
                        (run_id,),
                    )

                    # 2b. Cancel active fleet reservations for this run (USR-281)
                    cur.execute(
                        "UPDATE fleet_reservations SET status = 'cancelled', heartbeat_at = %s WHERE run_id = %s AND status IN ('active', 'draining')",
                        (now_utc, run_id),
                    )

                    cur.execute(
                        "UPDATE runs SET status = 'cancelled', completed_at = %s, updated_at = %s WHERE run_id = %s",
                        (now_utc, now_utc, run_id),
                    )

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
                        ) VALUES ('run_cancelled', 'run', %s, %s, 'audit', 'pending', 0, %s)
                        """,
                        (run_id, audit_payload, now_utc),
                    )
                    conn.commit()
                    return {
                        "ok": True,
                        "run_id": run_id,
                        "jobs_cancelled": jobs_cancelled,
                        "message": f"Run {run_id} cancelado com sucesso ({jobs_cancelled} jobs cancelados).",
                    }
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL cancel_run failed: {exc}") from exc

    @staticmethod
    def _row_to_reservation(row: tuple) -> FleetReservation:
        res_id, p_id, t_id, r_id, h_id, st, f_tok, ac_at, hb_at, exp_at, meta = row
        return FleetReservation(
            reservation_id=res_id,
            project_id=p_id,
            ticket_id=t_id,
            run_id=r_id,
            host_id=h_id,
            status=st,
            fencing_token=f_tok,
            acquired_at=ac_at.isoformat() if hasattr(ac_at, "isoformat") else str(ac_at),
            heartbeat_at=hb_at.isoformat() if hasattr(hb_at, "isoformat") else str(hb_at),
            expires_at=exp_at.isoformat() if hasattr(exp_at, "isoformat") else str(exp_at),
            metadata=meta if isinstance(meta, dict) else {},
        )

    @staticmethod
    def _requeue_expired_fleet_run(cur: Any, run_id: str, now_utc: datetime) -> None:
        """Return in-flight jobs to pending when their owning fleet host loses its lease."""
        cur.execute(
            """
            UPDATE jobs
            SET status = 'pending', cause_code = 'FLEET_RESERVATION_EXPIRED',
                fencing_token = fencing_token + 1, current_lease_id = NULL,
                started_at = NULL, updated_at = %s
            WHERE run_id = %s AND status = 'running'
            """,
            (now_utc, run_id),
        )
        cur.execute(
            "UPDATE claims SET status = 'released' WHERE run_id = %s AND status = 'active'",
            (run_id,),
        )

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
        if self.mock_mode:
            return self._backend.reserve_cycle(
                project_id=project_id,
                ticket_id=ticket_id,
                run_id=run_id,
                host_id=host_id,
                now=now,
                lease_duration_sec=lease_duration_sec,
                max_fleet_slots=max_fleet_slots,
                metadata=metadata,
            )

        now_utc = now.astimezone(UTC)
        expires_at_utc = now_utc + timedelta(seconds=lease_duration_sec)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    # Advisory transaction lock serializes concurrent ceiling checks
                    cur.execute("SELECT pg_advisory_xact_lock(hashtext('darkfac_fleet_reservation_lock'))")

                    # 1. Sweep expired reservations and return their in-flight jobs to pending.
                    cur.execute(
                        """
                        SELECT run_id FROM fleet_reservations
                        WHERE status IN ('active', 'draining') AND expires_at <= %s
                        """,
                        (now_utc,),
                    )
                    expiring_runs = [row[0] for row in cur.fetchall()]
                    cur.execute(
                        """
                        UPDATE fleet_reservations
                        SET status = 'expired'
                        WHERE status IN ('active', 'draining') AND expires_at <= %s
                        """,
                        (now_utc,),
                    )
                    for expiring_run_id in expiring_runs:
                        self._requeue_expired_fleet_run(cur, expiring_run_id, now_utc)

                    # 2. Check active ticket uniqueness
                    cur.execute(
                        """
                        SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                               acquired_at, heartbeat_at, expires_at, metadata
                        FROM fleet_reservations
                        WHERE project_id = %s AND ticket_id = %s AND status = 'active'
                        FOR UPDATE
                        """,
                        (project_id, ticket_id),
                    )
                    ticket_row = cur.fetchone()
                    if ticket_row:
                        if ticket_row[3] == run_id and ticket_row[4] == host_id:
                            return self._row_to_reservation(ticket_row)
                        raise TicketAlreadyActiveError(
                            f"Ticket '{ticket_id}' in project '{project_id}' already has active reservation "
                            f"'{ticket_row[0]}' on host '{ticket_row[4]}'.",
                            reservation_id=str(ticket_row[0]), project_id=str(ticket_row[1]),
                            ticket_id=str(ticket_row[2]), run_id=str(ticket_row[3]), host_id=str(ticket_row[4]),
                        )

                    # 3. Check 1 cycle per host
                    cur.execute(
                        """
                        SELECT reservation_id, ticket_id, run_id
                        FROM fleet_reservations
                        WHERE host_id = %s AND status = 'active'
                        FOR UPDATE
                        """,
                        (host_id,),
                    )
                    host_row = cur.fetchone()
                    if host_row:
                        raise HostBusyError(
                            f"Host '{host_id}' already has active reservation '{host_row[0]}' "
                            f"for ticket '{host_row[1]}'."
                        )

                    # 4. Check fleet ceiling of max 3 active cycles
                    cur.execute(
                        "SELECT COUNT(*) FROM fleet_reservations WHERE status = 'active'"
                    )
                    count = cur.fetchone()[0]
                    if count >= max_fleet_slots:
                        raise FleetCapacityExceededError(
                            f"Fleet capacity ceiling of {max_fleet_slots} active cycles reached (currently {count} active)."
                        )

                    # 5. Insert new reservation
                    reservation_id = f"fres-{uuid4().hex[:12]}"
                    cur.execute(
                        """
                        INSERT INTO fleet_reservations (
                            reservation_id, project_id, ticket_id, run_id, host_id,
                            status, fencing_token, acquired_at, heartbeat_at, expires_at, metadata
                        ) VALUES (%s, %s, %s, %s, %s, 'active', 1, %s, %s, %s, %s::jsonb)
                        """,
                        (
                            reservation_id,
                            project_id,
                            ticket_id,
                            run_id,
                            host_id,
                            now_utc,
                            now_utc,
                            expires_at_utc,
                            json.dumps(metadata or {}),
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
                        acquired_at=now_utc.isoformat(),
                        heartbeat_at=now_utc.isoformat(),
                        expires_at=expires_at_utc.isoformat(),
                        metadata=metadata or {},
                    )
        except ReservationConflictError:
            raise
        except Exception as exc:
            msg = str(exc).lower()
            if "uq_fleet_reservations_active_host" in msg or "host_id" in msg:
                raise HostBusyError(f"Host '{host_id}' already has active reservation (race condition).") from exc
            if "uq_fleet_reservations_active_ticket" in msg or "ticket_id" in msg:
                raise TicketAlreadyActiveError(
                    f"Ticket '{ticket_id}' in project '{project_id}' already has active reservation (race condition).",
                    project_id=project_id, ticket_id=ticket_id,
                ) from exc
            raise StoreUnavailableError(f"PostgreSQL reserve_cycle failed: {exc}") from exc

    def heartbeat_reservation(
        self,
        reservation_id: str,
        fencing_token: int,
        now: datetime,
        lease_duration_sec: int | None = None,
    ) -> FleetReservation:
        """Extend active cycle reservation lease (USR-281)."""
        if self.mock_mode:
            return self._backend.heartbeat_reservation(
                reservation_id=reservation_id,
                fencing_token=fencing_token,
                now=now,
                lease_duration_sec=lease_duration_sec,
            )

        now_utc = now.astimezone(UTC)
        dur = lease_duration_sec if lease_duration_sec is not None else self.lease_duration_sec
        new_expires_utc = now_utc + timedelta(seconds=dur)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                               acquired_at, heartbeat_at, expires_at, metadata
                        FROM fleet_reservations
                        WHERE reservation_id = %s
                        FOR UPDATE
                        """,
                        (reservation_id,),
                    )
                    row = cur.fetchone()
                    if not row:
                        raise StaleLeaseError(f"Reservation '{reservation_id}' not found.")
                    st, f_tok, exp_at = row[5], row[6], row[9]
                    if st not in ("active", "draining"):
                        raise StaleLeaseError(f"Reservation '{reservation_id}' is in non-active status '{st}'.")
                    if f_tok != fencing_token:
                        raise StaleLeaseError(
                            f"Fencing token mismatch on heartbeat: token={fencing_token}, active={f_tok}."
                        )
                    res_expires = exp_at if hasattr(exp_at, "astimezone") else datetime.fromisoformat(str(exp_at))
                    res_expires = res_expires.astimezone(UTC) if res_expires.tzinfo else res_expires.replace(tzinfo=UTC)
                    if res_expires <= now_utc:
                        cur.execute("UPDATE fleet_reservations SET status = 'expired' WHERE reservation_id = %s", (reservation_id,))
                        self._requeue_expired_fleet_run(cur, row[3], now_utc)
                        conn.commit()
                        raise StaleLeaseError(f"Reservation '{reservation_id}' expired at {res_expires.isoformat()}.")

                    cur.execute(
                        """
                        UPDATE fleet_reservations
                        SET heartbeat_at = %s, expires_at = %s
                        WHERE reservation_id = %s
                        """,
                        (now_utc, new_expires_utc, reservation_id),
                    )
                    conn.commit()
                    return FleetReservation(
                        reservation_id=row[0],
                        project_id=row[1],
                        ticket_id=row[2],
                        run_id=row[3],
                        host_id=row[4],
                        status=row[5],
                        fencing_token=row[6],
                        acquired_at=row[7].isoformat() if hasattr(row[7], "isoformat") else str(row[7]),
                        heartbeat_at=now_utc.isoformat(),
                        expires_at=new_expires_utc.isoformat(),
                        metadata=row[10] if isinstance(row[10], dict) else {},
                    )
        except StaleLeaseError:
            raise
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL heartbeat_reservation failed: {exc}") from exc

    def release_reservation(
        self,
        reservation_id: str,
        fencing_token: int,
        status: str = "released",
        now: datetime | None = None,
    ) -> FleetReservation:
        """Release active cycle reservation (USR-281)."""
        if self.mock_mode:
            return self._backend.release_reservation(
                reservation_id=reservation_id,
                fencing_token=fencing_token,
                status=status,
                now=now,
            )

        now_dt = (now or datetime.now(UTC)).astimezone(UTC)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                               acquired_at, heartbeat_at, expires_at, metadata
                        FROM fleet_reservations
                        WHERE reservation_id = %s
                        FOR UPDATE
                        """,
                        (reservation_id,),
                    )
                    row = cur.fetchone()
                    if not row:
                        raise StaleLeaseError(f"Reservation '{reservation_id}' not found.")
                    st, f_tok = row[5], row[6]
                    if f_tok != fencing_token:
                        raise StaleLeaseError(
                            f"Fencing token mismatch on release: token={fencing_token}, active={f_tok}."
                        )
                    if st in ("released", "completed", "failed", "cancelled"):
                        return self._row_to_reservation(row)
                    if st == "expired":
                        raise StaleLeaseError(f"Reservation '{reservation_id}' has already expired and cannot be released.")

                    cur.execute(
                        "UPDATE fleet_reservations SET status = %s, heartbeat_at = %s WHERE reservation_id = %s",
                        (status, now_dt, reservation_id),
                    )
                    conn.commit()
                    return FleetReservation(
                        reservation_id=row[0],
                        project_id=row[1],
                        ticket_id=row[2],
                        run_id=row[3],
                        host_id=row[4],
                        status=status,
                        fencing_token=row[6],
                        acquired_at=row[7].isoformat() if hasattr(row[7], "isoformat") else str(row[7]),
                        heartbeat_at=now_dt.isoformat(),
                        expires_at=row[9].isoformat() if hasattr(row[9], "isoformat") else str(row[9]),
                        metadata=row[10] if isinstance(row[10], dict) else {},
                    )
        except StaleLeaseError:
            raise
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL release_reservation failed: {exc}") from exc

    def get_reservation(self, reservation_id: str) -> FleetReservation | None:
        """Retrieve reservation by ID (USR-281)."""
        if self.mock_mode:
            return self._backend.get_reservation(reservation_id)

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                               acquired_at, heartbeat_at, expires_at, metadata
                        FROM fleet_reservations
                        WHERE reservation_id = %s
                        """,
                        (reservation_id,),
                    )
                    row = cur.fetchone()
                    return self._row_to_reservation(row) if row else None
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL get_reservation failed: {exc}") from exc

    def get_active_reservation_for_ticket(
        self, project_id: str, ticket_id: str
    ) -> FleetReservation | None:
        """Find active reservation for a project ticket (USR-281)."""
        if self.mock_mode:
            return self._backend.get_active_reservation_for_ticket(project_id, ticket_id)

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                               acquired_at, heartbeat_at, expires_at, metadata
                        FROM fleet_reservations
                        WHERE project_id = %s AND ticket_id = %s AND status = 'active'
                        """,
                        (project_id, ticket_id),
                    )
                    row = cur.fetchone()
                    return self._row_to_reservation(row) if row else None
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL get_active_reservation_for_ticket failed: {exc}") from exc

    def get_active_reservation_for_host(self, host_id: str) -> FleetReservation | None:
        """Find active reservation currently occupying a host (USR-281)."""
        if self.mock_mode:
            return self._backend.get_active_reservation_for_host(host_id)

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                               acquired_at, heartbeat_at, expires_at, metadata
                        FROM fleet_reservations
                        WHERE host_id = %s AND status = 'active'
                        """,
                        (host_id,),
                    )
                    row = cur.fetchone()
                    return self._row_to_reservation(row) if row else None
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL get_active_reservation_for_host failed: {exc}") from exc

    def get_active_reservation_for_run(self, run_id: str) -> FleetReservation | None:
        """Find active reservation for a run (USR-282)."""
        if self.mock_mode:
            return self._backend.get_active_reservation_for_run(run_id)

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                               acquired_at, heartbeat_at, expires_at, metadata
                        FROM fleet_reservations
                        WHERE run_id = %s AND status IN ('active', 'draining')
                        """,
                        (run_id,),
                    )
                    row = cur.fetchone()
                    return self._row_to_reservation(row) if row else None
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL get_active_reservation_for_run failed: {exc}") from exc

    def list_active_reservations(self) -> list[FleetReservation]:
        """List all active fleet reservations (USR-281)."""
        if self.mock_mode:
            return self._backend.list_active_reservations()

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                               acquired_at, heartbeat_at, expires_at, metadata
                        FROM fleet_reservations
                        WHERE status IN ('active', 'draining')
                        ORDER BY acquired_at ASC
                        """
                    )
                    rows = cur.fetchall()
                    return [self._row_to_reservation(r) for r in rows]
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL list_active_reservations failed: {exc}") from exc

    def drain_host(self, host_id: str, reason: str, now: datetime) -> int:
        """Mark host and any active reservations for drain (USR-281)."""
        if self.mock_mode:
            return self._backend.drain_host(host_id=host_id, reason=reason, now=now)

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE fleet_reservations
                        SET status = 'draining',
                            metadata = metadata || jsonb_build_object('drain_reason', %s)
                        WHERE host_id = %s AND status = 'active'
                        """,
                        (reason, host_id),
                    )
                    count = cur.rowcount
                    conn.commit()
                    return count
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL drain_host failed: {exc}") from exc


    def reconcile_fleet_reservations(self, now: datetime) -> list[FleetReservation]:
        """Sweep expired fleet reservations and release slots (USR-281)."""
        if self.mock_mode:
            return self._backend.reconcile_fleet_reservations(now=now)

        now_utc = now.astimezone(UTC)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE fleet_reservations
                        SET status = 'expired'
                        WHERE status IN ('active', 'draining') AND expires_at <= %s
                        RETURNING reservation_id, project_id, ticket_id, run_id, host_id, status, fencing_token,
                                  acquired_at, heartbeat_at, expires_at, metadata
                        """,
                        (now_utc,),
                    )
                    rows = cur.fetchall()
                    expired: list[FleetReservation] = []
                    for row in rows:
                        res = self._row_to_reservation(row)
                        expired.append(res)
                        self._requeue_expired_fleet_run(cur, res.run_id, now_utc)
                        cur.execute(
                            """
                            INSERT INTO reconciliation_ledger (
                                cycle_id, action_type, target_key, reason, status, recorded_at
                            ) VALUES (%s, 'expire_fleet_reservation', %s::jsonb, 'lease_expired', 'success', %s)
                            """,
                            (
                                f"recon-{uuid4().hex[:8]}",
                                json.dumps({"reservation_id": res.reservation_id, "ticket_id": res.ticket_id, "host_id": res.host_id}),
                                now_utc,
                            ),
                        )
                    conn.commit()
                    return expired
        except Exception as exc:
            raise StoreUnavailableError(f"PostgreSQL reconcile_fleet_reservations failed: {exc}") from exc


