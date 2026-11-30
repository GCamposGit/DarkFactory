"""Bridge from owner demands (Telegram /demand, /linha, DarkHub action) into the production line.

No network, no real Postgres, no real Telegram: the control store is a temp-file
`SQLiteControlStore`, and Telegram updates are fed straight to `TelegramGateway`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.demands.models import UserTicket
from core.demands.store import DemandsStore
from core.integrations.telegram import TelegramConfig, TelegramGateway
from core.line import owner_intake
from core.workflow.control_contracts import IntakeCommand, StoreUnavailableError
from core.workflow.control_store import SQLiteControlStore
from hub.backend.api import get_hub_service
from hub.backend.main import app
from hub.backend.service import HubService


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*owner_intake.DATABASE_URL_ENVS, owner_intake.PROJECTS_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def store(tmp_path: Path) -> SQLiteControlStore:
    return SQLiteControlStore(db_path=tmp_path / "control.db")


@pytest.fixture
def demands(tmp_path: Path) -> DemandsStore:
    return DemandsStore(path=tmp_path / "demands.json")


def _ticket(demands: DemandsStore, ticket_id: str = "USR-62", project_id: str = "darkfac", **extra) -> UserTicket:
    return demands.save_ticket(
        UserTicket(
            id=ticket_id,
            project_id=project_id,
            title="Menu vertical esquerdo do DarkHub",
            problem_statement="Adicionar menu vertical a esquerda no DarkHub",
            core_journey=["Owner abre o DarkHub e ve o menu"],
            acceptance_criteria=["Menu visivel em desktop"],
            **extra,
        )
    )


def _run_count(store: SQLiteControlStore) -> int:
    conn = store._connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM runs")
        return cur.fetchone()[0]
    finally:
        conn.close()


# --------------------------------------------------------------------------
# submit_ticket_to_line
# --------------------------------------------------------------------------












def test_configured_but_unreachable_postgres_fails_closed_never_mock(monkeypatch) -> None:
    from core.orchestrator.adapters import control_postgres

    def _unreachable(self):
        raise StoreUnavailableError("connection refused")

    monkeypatch.setattr(control_postgres.PostgresControlStore, "_init_db", _unreachable)  # no network in tests
    monkeypatch.setenv("DARKFAC_HF02_DATABASE_URL", "postgresql://u:p@db.invalid:5432/none")
    with pytest.raises(StoreUnavailableError):
        owner_intake.open_line_store()
    with pytest.raises(StoreUnavailableError):
        owner_intake.open_line_store(url="postgresql://u:p@db.invalid:5432/none")


def test_line_store_falls_back_when_no_database_url(store) -> None:
    assert owner_intake.open_line_store(fallback=store) is store


def test_database_url_precedence(monkeypatch) -> None:
    assert owner_intake.line_database_url() is None
    monkeypatch.setenv("DARKHUB_CONTROL_DATABASE_URL", "postgresql://control")
    assert owner_intake.line_database_url() == "postgresql://control"
    monkeypatch.setenv("DARKFAC_HF02_DATABASE_URL", "postgresql://hf02")
    assert owner_intake.line_database_url() == "postgresql://hf02"
    monkeypatch.setenv("DARKHUB_LINE_DATABASE_URL", "postgresql://line")
    assert owner_intake.line_database_url() == "postgresql://line"


# --------------------------------------------------------------------------
# Hub: HubService + endpoint
# --------------------------------------------------------------------------


@pytest.fixture
def hub(tmp_path: Path, store: SQLiteControlStore):
    service = HubService(project_root=tmp_path, data_dir=tmp_path / "hub_data", control_store=store)
    app.dependency_overrides[get_hub_service] = lambda: service
    try:
        yield service, TestClient(app)
    finally:
        app.dependency_overrides.pop(get_hub_service, None)


def _hub_ticket(service: HubService, ticket_id: str = "USR-62") -> None:
    service.demands_store.save_ticket(
        UserTicket(id=ticket_id, title="Menu vertical esquerdo", problem_statement="Menu vertical no DarkHub")
    )






# --------------------------------------------------------------------------
# Telegram: /demand
# --------------------------------------------------------------------------


def _gateway(tmp_path: Path, service: HubService) -> TelegramGateway:
    config = TelegramConfig(bot_token="123:abc", authorized_user_ids=[42], authorized_chat_ids=[42], role="ops")
    gateway = service._build_telegram_gateway()
    gateway.config = config
    gateway.state_dir = tmp_path / "tg"
    gateway.state_dir.mkdir(parents=True, exist_ok=True)
    gateway.state_file = gateway.state_dir / "state.json"
    gateway.outbox_file = gateway.state_dir / "outbox.json"
    return gateway


def _update(update_id: int, text: str) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
            "chat": {"id": 42, "type": "private"},
            "date": 1_700_000_000,
            "text": text,
        },
    }






def test_telegram_demand_registers_a_ticket_and_never_touches_the_cloud_line(hub, store, tmp_path) -> None:
    service, _client = hub
    gateway = _gateway(tmp_path, service)

    result = gateway.process_update(_update(4, "/demand Adicionar um menu vertical esquerdo no DarkHub"))

    assert result.target_id and result.target_id.startswith("USR-")
    assert "Linha autonoma" not in (result.response_text or "")
    assert _run_count(store) == 0






# --------------------------------------------------------------------------
# Ticket retries: a dead run must not be replayed forever
# --------------------------------------------------------------------------


def _line_stages() -> list[str]:
    from core.workflow.line_live import LINE_STAGES

    return [stage for stage in LINE_STAGES if stage != "retrospective"]


def _set_run_jobs(store: SQLiteControlStore, run_id: str, statuses: dict[str, str]) -> None:
    """Replace the run's jobs with one job per stage in the given status."""
    now = datetime(2026, 9, 30, 9, tzinfo=UTC).isoformat()
    conn = store._connect()
    try:
        conn.execute("DELETE FROM jobs WHERE run_id = ?", (run_id,))
        for stage, status in statuses.items():
            conn.execute(
                "INSERT INTO jobs (run_id,ticket_id,plan_version,stage,iteration,status,role,required_capabilities,"
                "fencing_token,timeout_seconds,retry_count,max_retries,actual_cost,output_refs,evidence_refs,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,0,1800,0,3,0.0,'[]','[]',?,?)",
                (run_id, "darkfac", "1.0", stage, 0, status, "role", "[]", now, now),
            )
        conn.commit()
    finally:
        conn.close()


def _kill(store: SQLiteControlStore, run_id: str) -> None:
    _set_run_jobs(store, run_id, {"grill": "succeeded", "planning": "succeeded", "development": "failed"})


def _deliver(store: SQLiteControlStore, run_id: str) -> None:
    _set_run_jobs(store, run_id, {stage: "succeeded" for stage in _line_stages()})


def _external_ids(store: SQLiteControlStore) -> list[str]:
    conn = store._connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT external_id FROM intake_commands ORDER BY committed_at, external_id")
        return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
















def test_attempt_cap_default_and_invalid_values(monkeypatch) -> None:
    monkeypatch.delenv(owner_intake.MAX_ATTEMPTS_ENV, raising=False)
    assert owner_intake.DEFAULT_MAX_TICKET_ATTEMPTS == 10
    assert owner_intake.max_ticket_attempts_from_env() == 10
    for bad in ("0", "-1", "abc"):
        monkeypatch.setenv(owner_intake.MAX_ATTEMPTS_ENV, bad)
        assert owner_intake.max_ticket_attempts_from_env() == 10
    monkeypatch.setenv(owner_intake.MAX_ATTEMPTS_ENV, "7")
    assert owner_intake.max_ticket_attempts_from_env() == 7




def test_run_state_reads_the_jobs(store) -> None:
    run_id = store.accept(
        IntakeCommand(
            project_id="darkfac", channel="test", external_id="state-1", mode="autonomous", policy_ref="p",
            payload={"title": "t", "problem": "p", "journey": "j", "non_goals": [], "criteria": []},
        ),
        datetime(2026, 9, 30, 9, tzinfo=UTC),
    ).run_id
    assert owner_intake.run_state(store, run_id) == "in_flight"  # initial grill job pending
    _set_run_jobs(store, run_id, {"grill": "succeeded", "development": "running"})
    assert owner_intake.run_state(store, run_id) == "in_flight"
    _set_run_jobs(store, run_id, {"grill": "waiting_human"})
    assert owner_intake.run_state(store, run_id) == "in_flight"
    _kill(store, run_id)
    assert owner_intake.run_state(store, run_id) == "failed"
    _deliver(store, run_id)
    assert owner_intake.run_state(store, run_id) == "succeeded"
    assert owner_intake.run_state(store, None) == "in_flight"  # unknown: never start a duplicate
    assert owner_intake.run_state(object(), "run-x") == "in_flight"


def test_find_intake_runs_matches_only_the_ticket_and_its_attempts(store) -> None:
    now = datetime(2026, 9, 30, 9, tzinfo=UTC)
    for external_id in ("ticket:USR-6", "ticket:USR-62", "ticket:USR-62:a2", "ticket:USR-62:a10", "ticket:USR_62:a2", "ticket:USR-62:b2"):
        store.accept(
            IntakeCommand(
                project_id="darkfac", channel="owner", external_id=external_id, mode="autonomous",
                policy_ref="p", payload={"title": "t", "problem": "p", "journey": "j", "non_goals": [], "criteria": []},
            ),
            now,
        )
    store.accept(
        IntakeCommand(
            project_id="darkfac", channel="other", external_id="ticket:USR-62:a3", mode="autonomous",
            policy_ref="p", payload={"title": "t", "problem": "p", "journey": "j", "non_goals": [], "criteria": []},
        ),
        now,
    )
    found = [external_id for external_id, _run in store.find_intake_runs("owner", "ticket:USR-62")]
    assert sorted(found) == ["ticket:USR-62", "ticket:USR-62:a10", "ticket:USR-62:a2"]






# --------------------------------------------------------------------------
# Grill reuse across attempts: which earlier runs may a retry adopt from?
# --------------------------------------------------------------------------









