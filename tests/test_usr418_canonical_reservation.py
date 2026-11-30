"""USR-418 concurrent channel ownership regression tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.workflow.control_contracts import StaleLeaseError
from core.workflow.control_store import SQLiteControlStore






def test_postgres_canonical_ownership_lookup_is_scoped_and_returns_existing_run() -> None:
    from core.orchestrator.adapters.control_postgres import PostgresControlStore

    now = datetime.now(UTC)
    store = object.__new__(PostgresControlStore)
    store.mock_mode = False
    store.raw_url = "postgresql://example.invalid/control"
    store._psycopg = MagicMock()
    cursor = store._psycopg.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (
        "reservation-1", "darkfac", "USR-418", "run-418", "notebook", "active", 1,
        now, now, now, {},
    )

    reservation = store.get_active_ticket_reservation("darkfac", "USR-418", now=now)

    assert reservation is not None
    assert reservation.run_id == "run-418"
    assert cursor.execute.call_args.args[1] == ("darkfac", "USR-418", now)


def test_recovery_reservation_ceiling_is_global_and_expired_lease_is_recoverable(tmp_path: Path) -> None:
    from core.workflow.control_contracts import FleetCapacityExceededError

    store = SQLiteControlStore(db_path=tmp_path / "control.db")
    now = datetime.now(UTC)
    old = store.reserve_cycle(
        project_id="darkfac", ticket_id="USR-468", run_id="run-old", host_id="notebook",
        now=now, lease_duration_sec=10, max_fleet_slots=1,
    )
    with pytest.raises(FleetCapacityExceededError):
        store.reserve_cycle(
            project_id="darkfac", ticket_id="USR-469", run_id="run-second", host_id="desktop",
            now=now, lease_duration_sec=10, max_fleet_slots=1,
        )

    later = now + timedelta(seconds=11)
    replacement = store.reserve_cycle(
        project_id="darkfac", ticket_id="USR-469", run_id="run-recovered", host_id="desktop",
        now=later, lease_duration_sec=10, max_fleet_slots=1,
    )
    assert replacement.run_id == "run-recovered"
    # A stale fencing token cannot release the replacement reservation.
    with pytest.raises(StaleLeaseError):
        store.release_reservation(
            reservation_id=replacement.reservation_id, fencing_token=old.fencing_token + 1,
            status="released", now=later,
        )
    active = store.get_active_ticket_reservation("darkfac", "USR-469", now=later)
    assert active is not None and active.run_id == "run-recovered"
