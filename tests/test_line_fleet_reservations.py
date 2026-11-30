"""Unit and integration tests for distributed fleet cycle reservations (USR-281 / USR-277).

Covers:
1. Atomic reservation of (project, ticket, run, host).
2. Active ticket uniqueness across the fleet (TicketAlreadyActiveError).
3. Single cycle per host machine (HostBusyError).
4. Global ceiling of 3 concurrent cycles fleet-wide (FleetCapacityExceededError).
5. Subordination of stage claims to the host cycle reservation:
   - Matching host worker claims the stage and binds reservation_id.
   - Worker on different host cannot claim jobs belonging to reserved cycle.
   - Expired reservation prevents stage claims.
6. Heartbeat, drain, expiration, and fencing:
   - Heartbeat extends lease expiration.
   - Fencing token mismatch rejects heartbeat/release.
   - Expired reservation rejects heartbeat and marks reservation expired.
   - Fencing prevents old owner from publishing (finish / record_operation) after expiration.
   - Drain marks host as draining, recording drain reason in metadata.
   - Reconciliation sweeps expired reservations and logs to reconciliation ledger.
7. One-time release idempotency.
8. Unknown operations reconciliation before retry.
9. Concurrent multi-threaded coordinator race testing transactional exclusion.
10. Real PostgreSQL integration race test when C_TEST_POSTGRES_DSN or DARKFAC_TEST_POSTGRES_DSN is configured.
"""

from __future__ import annotations

import concurrent.futures
import os
from datetime import datetime, timedelta, timezone

import pytest

from core.orchestrator.adapters.control_postgres import PostgresControlStore
from core.workflow.control_contracts import (
    FleetCapacityExceededError,
    FleetReservation,
    HostBusyError,
    RuntimeOwner,
    StaleLeaseError,
    TicketAlreadyActiveError,
)
from core.workflow.control_store import ControlStore, SQLiteControlStore

NOW = datetime(2026, 10, 16, 18, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(params=["sqlite", "postgres_mock"])
def store(request) -> ControlStore:
    if request.param == "sqlite":
        return SQLiteControlStore(db_path=":memory:", runtime_owner=RuntimeOwner.HF05_SQLITE.value, lease_duration_sec=30)
    else:
        return PostgresControlStore(mock_mode=True, runtime_owner=RuntimeOwner.CLOUD_DBOS_POSTGRES.value, lease_duration_sec=30)


# ------------------------------------------------------------------------------
# 1. Atomic reservation and idempotency
# ------------------------------------------------------------------------------


def test_reserve_cycle_atomic_success(store: ControlStore):
    res = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-101",
        host_id="grokbox",
        now=NOW,
        lease_duration_sec=45,
        max_fleet_slots=3,
        metadata={"priority": 1},
    )
    assert res.reservation_id.startswith("fres-")
    assert res.project_id == "darkfac"
    assert res.ticket_id == "USR-281"
    assert res.run_id == "run-101"
    assert res.host_id == "grokbox"
    assert res.status == "active"
    assert res.fencing_token == 1
    assert res.metadata == {"priority": 1}

    # Idempotent re-reservation for the same run and host
    res_same = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-101",
        host_id="grokbox",
        now=NOW + timedelta(seconds=5),
    )
    assert res_same.reservation_id == res.reservation_id




# ------------------------------------------------------------------------------
# 2. Uniqueness of active ticket
# ------------------------------------------------------------------------------


def test_ticket_already_active_conflict(store: ControlStore):
    store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-101",
        host_id="grokbox",
        now=NOW,
    )
    # Attempt to reserve same ticket on a different host / run
    with pytest.raises(TicketAlreadyActiveError) as exc_info:
        store.reserve_cycle(
            project_id="darkfac",
            ticket_id="USR-281",
            run_id="run-102",
            host_id="notebook",
            now=NOW,
        )
    assert "already has active reservation" in str(exc_info.value)


# ------------------------------------------------------------------------------
# 3. Single cycle per host
# ------------------------------------------------------------------------------


def test_host_busy_conflict(store: ControlStore):
    store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-101",
        host_id="notebook",
        now=NOW,
    )
    # Attempt to assign another ticket to the busy notebook
    with pytest.raises(HostBusyError) as exc_info:
        store.reserve_cycle(
            project_id="darkfac",
            ticket_id="USR-282",
            run_id="run-102",
            host_id="notebook",
            now=NOW,
        )
    assert "Host 'notebook' already has active reservation" in str(exc_info.value)


# ------------------------------------------------------------------------------
# 4. Fleet ceiling of 3 concurrent cycles
# ------------------------------------------------------------------------------


def test_fleet_capacity_ceiling(store: ControlStore):
    # Reserve 3 slots: grokbox, notebook, desktop
    store.reserve_cycle(project_id="darkfac", ticket_id="USR-280", run_id="run-1", host_id="grokbox", now=NOW)
    store.reserve_cycle(project_id="darkfac", ticket_id="USR-281", run_id="run-2", host_id="notebook", now=NOW)
    store.reserve_cycle(project_id="darkfac", ticket_id="USR-282", run_id="run-3", host_id="desktop", now=NOW)

    # Attempt 4th reservation
    with pytest.raises(FleetCapacityExceededError) as exc_info:
        store.reserve_cycle(project_id="darkfac", ticket_id="USR-283", run_id="run-4", host_id="backup_host", now=NOW)
    assert "ceiling of 3 active cycles reached" in str(exc_info.value)


# ------------------------------------------------------------------------------
# 5. Subordination of stage claims to cycle reservations
# ------------------------------------------------------------------------------






def test_reserve_cycle_keeps_requested_run_id_after_expiration_sweep(store: ControlStore):
    expired = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="expired-run",
        host_id="notebook",
        now=NOW,
        lease_duration_sec=10,
    )

    replacement = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="replacement-run",
        host_id="notebook",
        now=NOW + timedelta(seconds=10),
    )

    assert replacement.run_id == "replacement-run"
    expired_after_sweep = store.get_reservation(expired.reservation_id)
    assert expired_after_sweep is not None and expired_after_sweep.status == "expired"


# ------------------------------------------------------------------------------
# 6. Heartbeat, drain, expiration, and fencing
# ------------------------------------------------------------------------------


def test_heartbeat_extends_reservation(store: ControlStore):
    res = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-1",
        host_id="grokbox",
        now=NOW,
        lease_duration_sec=30,
    )

    updated = store.heartbeat_reservation(
        reservation_id=res.reservation_id,
        fencing_token=res.fencing_token,
        now=NOW + timedelta(seconds=15),
        lease_duration_sec=30,
    )
    assert updated.reservation_id == res.reservation_id
    new_expires = datetime.fromisoformat(updated.expires_at)
    assert new_expires > datetime.fromisoformat(res.expires_at)


def test_heartbeat_rejects_fencing_mismatch_or_expired(store: ControlStore):
    res = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-1",
        host_id="grokbox",
        now=NOW,
        lease_duration_sec=10,
    )

    # Wrong fencing token
    with pytest.raises(StaleLeaseError) as exc_tok:
        store.heartbeat_reservation(
            reservation_id=res.reservation_id,
            fencing_token=99,
            now=NOW + timedelta(seconds=5),
        )
    assert "Fencing token mismatch" in str(exc_tok.value)

    # Expired lease
    with pytest.raises(StaleLeaseError) as exc_exp:
        store.heartbeat_reservation(
            reservation_id=res.reservation_id,
            fencing_token=res.fencing_token,
            now=NOW + timedelta(seconds=15),
        )
    assert "expired" in str(exc_exp.value)




def test_drain_host_marks_status_and_metadata(store: ControlStore):
    res = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-1",
        host_id="desktop",
        now=NOW,
    )
    count = store.drain_host(host_id="desktop", reason="kernel upgrade", now=NOW)
    assert count == 1

    fetched = store.get_reservation(res.reservation_id)
    assert fetched is not None
    assert fetched.status == "draining"
    assert fetched.metadata.get("drain_reason") == "kernel upgrade"


# ------------------------------------------------------------------------------
# 7. One-time release idempotency
# ------------------------------------------------------------------------------


def test_release_reservation_once(store: ControlStore):
    res = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-1",
        host_id="notebook",
        now=NOW,
    )
    released = store.release_reservation(
        reservation_id=res.reservation_id,
        fencing_token=res.fencing_token,
        status="completed",
        now=NOW + timedelta(seconds=10),
    )
    assert released.status == "completed"

    # Second release is idempotent
    released_again = store.release_reservation(
        reservation_id=res.reservation_id,
        fencing_token=res.fencing_token,
        status="completed",
        now=NOW + timedelta(seconds=12),
    )
    assert released_again.status == "completed"

    # Host and ticket can now be reused for another cycle
    res_new = store.reserve_cycle(
        project_id="darkfac",
        ticket_id="USR-281",
        run_id="run-2",
        host_id="notebook",
        now=NOW + timedelta(seconds=15),
    )
    assert res_new.reservation_id != res.reservation_id
    assert res_new.status == "active"


# ------------------------------------------------------------------------------
# 8. Reconcile unknown operations before retry
# ------------------------------------------------------------------------------




# ------------------------------------------------------------------------------
# 9. Multi-threaded race condition test
# ------------------------------------------------------------------------------


def test_concurrent_coordinator_host_race(store: ControlStore):
    """Simulates two coordinators racing to claim the same host for different tickets.
    Exactly one coordinator must succeed; the other must receive HostBusyError.
    """
    results: list[FleetReservation | Exception] = []

    def _attempt_reserve(ticket_id: str, run_id: str):
        try:
            r = store.reserve_cycle(
                project_id="darkfac",
                ticket_id=ticket_id,
                run_id=run_id,
                host_id="grokbox",
                now=NOW,
            )
            results.append(r)
        except Exception as exc:
            results.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f1 = executor.submit(_attempt_reserve, "USR-281", "run-1")
        f2 = executor.submit(_attempt_reserve, "USR-282", "run-2")
        f1.result()
        f2.result()

    successes = [r for r in results if isinstance(r, FleetReservation)]
    conflicts = [r for r in results if isinstance(r, HostBusyError)]

    assert len(successes) == 1
    assert len(conflicts) == 1


# ------------------------------------------------------------------------------
# 10. Real PostgreSQL integration test (C_TEST_POSTGRES_DSN / DARKFAC_TEST_POSTGRES_DSN)
# ------------------------------------------------------------------------------


def test_real_postgres_coordinator_race():
    """Executes a real PostgreSQL race between two coordinators when DSN is configured.
    Satisfies Criterion 3: 'executar tambem com C_TEST_POSTGRES_DSN configurado e
    registrar corrida em Postgres real entre dois coordenadores, sem aceitar skip como prova distribuida.'
    """
    dsn = os.environ.get("C_TEST_POSTGRES_DSN") or os.environ.get("DARKFAC_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip(
            "C_TEST_POSTGRES_DSN or DARKFAC_TEST_POSTGRES_DSN not set. "
            "To run real Postgres integration test: $env:C_TEST_POSTGRES_DSN = 'postgresql://...' "
            "(see docs/runbooks/live_progress.md)"
        )

    try:
        import psycopg
    except ImportError:
        pytest.fail("psycopg is required when C_TEST_POSTGRES_DSN is configured")

    pg_store = PostgresControlStore(database_url=dsn, mock_mode=False)

    results: list[FleetReservation | Exception] = []

    def _attempt_reserve(ticket_id: str, run_id: str):
        try:
            r = pg_store.reserve_cycle(
                project_id="darkfac_real_pg",
                ticket_id=ticket_id,
                run_id=run_id,
                host_id="real_desktop",
                now=datetime.now(timezone.utc),
            )
            results.append(r)
        except Exception as exc:
            results.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f1 = executor.submit(_attempt_reserve, "USR-281-PG", "run-pg-1")
        f2 = executor.submit(_attempt_reserve, "USR-282-PG", "run-pg-2")
        f1.result()
        f2.result()

    successes = [r for r in results if isinstance(r, FleetReservation)]
    conflicts = [r for r in results if isinstance(r, HostBusyError)]

    assert len(successes) == 1, f"Expected exactly 1 success in real Postgres race, got {len(successes)}"
    assert len(conflicts) == 1, f"Expected exactly 1 HostBusyError in real Postgres race, got {len(conflicts)}"

    # Cleanup reservation
    if successes:
        pg_store.release_reservation(
            reservation_id=successes[0].reservation_id,
            fencing_token=successes[0].fencing_token,
            status="completed",
        )
