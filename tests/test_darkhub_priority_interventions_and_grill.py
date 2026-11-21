"""Test suite for DarkHub Priority Interventions and Interactive Grill (USR-58).

Validates:
1. Pydantic models for PriorityInterventionsReport and PriorityInterventionItem.
2. HubService aggregation of Grills, Dokploy G8 deploy gates, and WAITING_HUMAN tasks.
3. Automated Telegram notification dispatch for pending Grills with outbox resilience.
4. REST API endpoints (GET /api/interventions/priority and POST /api/interventions/notify-grill/{id}).
5. Interactive Grill lifecycle: session initiation, answer submission, and ticket refinement.
6. Frontend assets presence (Hero Strip, Grill Modal, and interventions.js in index.html).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from core.demands.models import (
    DemandOrigin,
    GrillAnswersPayload,
    LifecycleStage,
    PlanningHorizon,
    RoadmapItemType,
    UserTicket,
)
from core.demands.store import DemandsStore
from core.roadmap.models import DeliveryStatus
from hub.backend.main import app
from hub.backend.models import (
    PriorityInterventionItem,
    PriorityInterventionKind,
    PriorityInterventionsReport,
)
from hub.backend.api import get_hub_service
from hub.backend.service import HubService


@pytest.fixture
def temp_demands_store(tmp_path: Path) -> DemandsStore:
    """Fixture creating an isolated DemandsStore with test tickets."""
    store_file = tmp_path / "demands.json"
    store = DemandsStore(store_file)

    t1 = UserTicket(
        id="USR-TEST-01",
        project_id="darkfac",
        title="Demanda Normal sem Grill",
        origin=DemandOrigin.USER,
        status=DeliveryStatus.PLANNED,
        item_type=RoadmapItemType.FEATURE,
        lifecycle_stage=LifecycleStage.EXECUTION,
        tags=["user-demand", "core"],
        problem_statement="Problema simples",
    )
    t2 = UserTicket(
        id="USR-TEST-02",
        project_id="darkfac",
        title="Demanda com Grill Pendente",
        origin=DemandOrigin.USER,
        status=DeliveryStatus.PLANNED,
        item_type=RoadmapItemType.FEATURE,
        lifecycle_stage=LifecycleStage.EXECUTION,
        tags=["user-demand", "grill-pending"],
        problem_statement="Necessita desambiguação de escopo com o owner",
    )
    t3 = UserTicket(
        id="USR-TEST-03",
        project_id="darkfac",
        title="Demanda Bloqueada em WAITING_HUMAN",
        origin=DemandOrigin.USER,
        status=DeliveryStatus.PLANNED,
        item_type=RoadmapItemType.FEATURE,
        lifecycle_stage=LifecycleStage.EXECUTION,
        tags=["user-demand", "grill", "waiting-human"],
        problem_statement="Owner precisa decidir entre alternativa A e B",
    )
    store.save_ticket(t1)
    store.save_ticket(t2)
    store.save_ticket(t3)
    return store


@pytest.fixture
def mock_hub_service(temp_demands_store: DemandsStore, tmp_path: Path) -> HubService:
    """Fixture providing a HubService wired with isolated stores."""
    service = HubService(data_dir=tmp_path / "data")
    service.demands_store = temp_demands_store
    service.demands_service.store = temp_demands_store
    return service


@pytest.fixture
def client(mock_hub_service: HubService) -> TestClient:
    """FastAPI TestClient with overridden get_hub_service dependency."""
    app.dependency_overrides[get_hub_service] = lambda: mock_hub_service
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


# ==============================================================================
# 1. Pydantic Models & Contracts Tests
# ==============================================================================


def test_priority_interventions_models():
    """Ensure data contracts serialize and validate correctly."""
    item = PriorityInterventionItem(
        id="grill:USR-10",
        kind=PriorityInterventionKind.GRILL,
        title="Grill Pendente: Teste",
        description="Detalhes do grill",
        project_id="darkfac",
        urgency="high",
        action_type="modal_grill",
        action_target_id="USR-10",
        metadata={"tags": ["user-demand"]},
    )
    assert item.kind == PriorityInterventionKind.GRILL
    assert item.action_type == "modal_grill"

    report = PriorityInterventionsReport(
        total_count=1,
        grill_count=1,
        deploy_count=0,
        waiting_human_count=0,
        items=[item],
    )
    assert report.total_count == 1
    dumped = report.model_dump(mode="json")
    assert dumped["total_count"] == 1
    assert dumped["items"][0]["kind"] == "grill"


# ==============================================================================
# 2. HubService Aggregation Tests
# ==============================================================================


def test_hub_service_aggregates_grills(mock_hub_service: HubService):
    """Ensure get_priority_interventions gathers pending grills correctly."""
    report = mock_hub_service.get_priority_interventions()
    assert report.total_count >= 2
    assert report.grill_count >= 2

    # Verify USR-TEST-02 and USR-TEST-03 are collected
    target_ids = [it.action_target_id for it in report.items]
    assert "USR-TEST-02" in target_ids
    assert "USR-TEST-03" in target_ids


def test_hub_service_aggregates_waiting_human_tasks(mock_hub_service: HubService):
    """Ensure WAITING_HUMAN tasks from task dashboard queue are included."""
    fake_task = {
        "id": "job_blocked_99",
        "ticket_id": "USR-99",
        "title": "Build step failed",
        "status": "WAITING_HUMAN",
        "project_id": "darkfac",
        "cause_code": "ambiguous_contract",
    }
    with patch.object(mock_hub_service, "get_task_dashboard") as mock_dash:
        mock_dash.return_value = MagicMock(queue=[fake_task])
        report = mock_hub_service.get_priority_interventions()
        waiting_items = [it for it in report.items if it.kind == PriorityInterventionKind.WAITING_HUMAN]
        assert len(waiting_items) >= 1
        assert any(it.action_target_id == "USR-99" for it in waiting_items)


def test_waiting_human_intervention_reads_the_dashboard_task_id(mock_hub_service: HubService):
    """The task board exposes task_id, not id/ticket_id. The queue must still name the demand."""
    fake_task = {
        "task_id": "dem-722f8e52bd7c",
        "title": "Canário diário 2026-09-30",
        "status": "WAITING_HUMAN",
        "run_id": "run-d4d10d4aee94",
        "cause_code": "grill_pending",
        "evidence": [
            {"label": "projeto", "value": "darkfac-canary"},
            {"label": "evidência", "value": "grill_question_count:1"},
            {"label": "evidência", "value": "grill_deadline:2026-10-22T08:00:00+00:00"},
        ],
    }
    with patch.object(mock_hub_service, "get_task_dashboard") as mock_dash:
        mock_dash.return_value = MagicMock(queue=[fake_task])
        report = mock_hub_service.get_priority_interventions()
    waiting = [
        item for item in report.items
        if item.kind == PriorityInterventionKind.WAITING_HUMAN and item.action_target_id == "dem-722f8e52bd7c"
    ]
    assert len(waiting) == 1
    assert waiting[0].title == "Bloqueio WAITING_HUMAN: dem-722f8e52bd7c - Canário diário 2026-09-30"
    assert waiting[0].project_id == "darkfac-canary"
    assert waiting[0].metadata["task_id"] == "dem-722f8e52bd7c"
    assert waiting[0].metadata["run_id"] == "run-d4d10d4aee94"


def test_waiting_human_intervention_from_real_dashboard_payload(mock_hub_service: HubService):
    """USR-210: feed the intervention with the rows the real dashboard projection produces."""
    from core.workflow.job_board import JobBoardEntry
    from hub.backend.models import TaskDashboardItem

    entry = JobBoardEntry(
        run_id="run-d4d10d4aee94",
        ticket_id="darkfac-canary",
        project_id="darkfac-canary",
        demand_id="dem-722f8e52bd7c",
        mode="autonomous",
        run_status="active",
        stage="grill",
        status="waiting_human",
        role="grill_engine",
        iteration=0,
        evidence_refs=["grill_question_count:2", "grill_deadline:2026-10-22T08:00:00+00:00"],
    )
    row = HubService._control_dashboard_row(entry, {"dem-722f8e52bd7c": "Canario diario 2026-09-30"})
    item = TaskDashboardItem(
        task_id=row["task_id"], title=row["title"], status=row["status"], stage=row["stage"],
        priority=row["priority"], queue_position=1, run_id=row["run_id"], run_status=row["run_status"],
        step_index=row["step_index"], cost_usd=row["cost_usd"], updated_at=row["updated_at"],
        evidence=row["evidence"], exceptions=row["exceptions"],
        cause_code=row["cause_code"], diagnostic=row["diagnostic"],
    )
    with patch.object(mock_hub_service, "get_task_dashboard") as mock_dash:
        mock_dash.return_value = MagicMock(queue=[item])
        report = mock_hub_service.get_priority_interventions()
    waiting = [it for it in report.items if it.kind == PriorityInterventionKind.WAITING_HUMAN]
    assert len(waiting) == 1
    got = waiting[0]
    assert got.id == "waiting_human:dem-722f8e52bd7c"
    assert got.action_target_id == "dem-722f8e52bd7c"
    assert got.project_id == "darkfac-canary"
    assert got.metadata["task_id"] == "dem-722f8e52bd7c"
    assert got.metadata["run_id"] == "run-d4d10d4aee94"
    assert got.metadata["cause_code"] == "grill_pending"
    assert got.metadata["stage"] == "grill"
    assert any(ev["label"] == "projeto" for ev in got.metadata["evidence"])


def test_hub_service_aggregates_g8_deploy_gates(mock_hub_service: HubService):
    """Ensure projects requiring owner signoff are aggregated into G8 deploy gates."""
    from core.enterprise.policy import EnterprisePolicyGuard
    fake_cfg = MagicMock(
        project_id="paid-client-app",
        enabled=True,
        require_owner_signoff=True,
        data_residency="standard",
    )

    def fake_load(self):
        self._configs = {"paid-client-app": fake_cfg}

    with patch.object(EnterprisePolicyGuard, "_load", fake_load):
        report = mock_hub_service.get_priority_interventions()
        deploy_items = [it for it in report.items if it.kind == PriorityInterventionKind.DEPLOY_G8]
        assert len(deploy_items) >= 1
        assert deploy_items[0].action_target_id == "paid-client-app"
        assert deploy_items[0].urgency == "critical"


# ==============================================================================
# 3. Telegram Notification Tests
# ==============================================================================


def test_notify_pending_grill_success(mock_hub_service: HubService, monkeypatch: pytest.MonkeyPatch):
    """Ensure active Telegram notification is dispatched with formatted text and link."""
    # USR-184: the token no longer comes from a tracked .factory/telegram/config.json.
    monkeypatch.setenv("TELEGRAM_OPS_BOT_TOKEN", "unit-test-fake-token")
    with patch("core.integrations.telegram.TelegramGateway.send_message", return_value=True) as mock_send:
        res = mock_hub_service.notify_pending_grill("USR-TEST-02", hub_base_url="https://darkhub.test")
        assert res["ok"] is True
        assert res["sent"] is True
        assert "https://darkhub.test/#grill=USR-TEST-02" in res["action_link"]

        # Check call arguments
        mock_send.assert_called()
        args, kwargs = mock_send.call_args
        sent_text = kwargs.get("text") or (args[1] if len(args) > 1 else "")
        assert "USR-TEST-02" in sent_text
        assert "Grill Pendente" in sent_text


def test_notify_pending_grill_nonexistent_ticket(mock_hub_service: HubService):
    """Ensure notifying a nonexistent ticket fails closed gracefully."""
    res = mock_hub_service.notify_pending_grill("USR-UNKNOWN-404")
    assert res["ok"] is False
    assert res["sent"] is False
    assert "not found" in res["error"]


def test_auto_notification_on_ticket_creation(mock_hub_service: HubService):
    """Ensure create_demand_ticket automatically notifies when ticket has grill-pending tag."""
    new_ticket = UserTicket(
        id="USR-AUTO-GRILL",
        project_id="darkfac",
        title="Nova Demanda Grill",
        tags=["user-demand", "grill-pending"],
        problem_statement="Precisa de alinhamento",
    )
    with patch.object(mock_hub_service, "notify_pending_grill") as mock_notify, patch(
        "core.line.owner_intake._register_in_canonical_queue", return_value=True
    ) as mock_queue:
        mock_hub_service.create_demand_ticket(new_ticket)
        mock_notify.assert_called_once_with("USR-AUTO-GRILL")
    # The fleet only sees the canonical queue: the Hub form registers there like Telegram does.
    saved, source = mock_queue.call_args.args
    assert saved.id == "USR-AUTO-GRILL" and "channel:hub" in saved.tags and source == "hub"


# ==============================================================================
# 4. REST API Endpoint Tests
# ==============================================================================


def test_api_get_priority_interventions(client: TestClient):
    """Test GET /api/interventions/priority returns valid PriorityInterventionsReport."""
    resp = client.get("/api/interventions/priority")
    assert resp.status_code == 200
    data = resp.json()
    assert "total_count" in data
    assert "items" in data
    assert data["total_count"] >= 2
    assert any(it["action_target_id"] == "USR-TEST-02" for it in data["items"])


def test_api_notify_pending_grill(client: TestClient):
    """Test POST /api/interventions/notify-grill/{ticket_id}."""
    with patch("core.integrations.telegram.TelegramGateway.send_message", return_value=True):
        resp = client.post("/api/interventions/notify-grill/USR-TEST-02")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["ticket_id"] == "USR-TEST-02"


# ==============================================================================
# 5. Interactive Grill Lifecycle & Refinement
# ==============================================================================


def test_api_grill_lifecycle_resolves_pending_intervention(client: TestClient, mock_hub_service: HubService):
    """Test end-to-end: start grill, answer questions, submit, and observe resolution."""
    # 1. Start Grill
    start_resp = client.post("/api/demands/tickets/USR-TEST-02/grill?force_heuristic=true")
    assert start_resp.status_code == 200
    session = start_resp.json()
    assert session["ticket_id"] == "USR-TEST-02"
    assert len(session["questions"]) >= 1

    # 2. Pick answers
    answers = {}
    for q in session["questions"]:
        opt = q["options"][0]["label"]
        answers[q["id"]] = opt

    # 3. Submit Answers
    submit_resp = client.post(
        "/api/demands/tickets/USR-TEST-02/grill/submit",
        json={"answers": answers, "session": session},
    )
    assert submit_resp.status_code == 200
    refinement = submit_resp.json()
    assert refinement["ticket_id"] == "USR-TEST-02"
    assert len(refinement["applied_answers"]) >= 1

    # 4. Verify ticket was updated in store
    updated = mock_hub_service.get_demand_ticket("USR-TEST-02")
    assert updated is not None
    # Tags should no longer have grill-pending
    assert "grill-pending" not in updated.tags


def test_grill_submit_partial_answers_keeps_ticket_waiting_and_returns_session(client: TestClient):
    start_resp = client.post("/api/demands/tickets/USR-TEST-02/grill?force_heuristic=true")
    assert start_resp.status_code == 200
    session = start_resp.json()
    first = session["questions"][0]
    answers = {first["id"]: first["options"][0]["label"]} if len(session["questions"]) > 1 else {}
    assert client.post(
        "/api/demands/tickets/USR-TEST-02/grill/submit", json={"answers": answers}
    ).status_code == 422

    response = client.post(
        "/api/demands/tickets/USR-TEST-02/grill/submit",
        json={"answers": answers, "session": session},
    )

    assert response.status_code == 200
    result = response.json()
    assert result["applied_answers"] == answers
    assert result["status"] == "waiting_human"
    assert result["ready_for_spec"] is False
    assert result["next_session"] is not None
    assert result["next_session"]["ticket_id"] == session["ticket_id"]
    assert all(q["id"] not in answers for q in result["next_session"]["questions"])
    ticket = result["refined_ticket"]
    assert "grill-pending" in ticket["tags"]
    assert "grill-completed" not in ticket["tags"]


def test_grill_submit_tolerates_legacy_auto_accept_field_without_resolving_silence(
    client: TestClient,
):
    """A client still sending the retired auto_accept_unanswered field gets 200, not 422,
    and the field is ignored: only the explicitly answered question is applied, nothing
    is auto-resolved from its presence (USR-446 T2)."""
    start_resp = client.post("/api/demands/tickets/USR-TEST-02/grill?force_heuristic=true")
    assert start_resp.status_code == 200
    session = start_resp.json()
    assert len(session["questions"]) >= 1

    # Deliberately answer only the first question; leave the rest unanswered.
    first = session["questions"][0]
    answers = {first["id"]: first["options"][0]["label"]}

    submit_resp = client.post(
        "/api/demands/tickets/USR-TEST-02/grill/submit",
        json={"answers": answers, "session": session, "auto_accept_unanswered": True},
    )
    assert submit_resp.status_code == 200
    refinement = submit_resp.json()
    # The legacy field must not expand applied_answers beyond what was explicitly sent.
    assert refinement["applied_answers"] == answers
    assert refinement["status"] == "waiting_human"
    assert refinement["ready_for_spec"] is False


def test_grill_answers_payload_ignores_legacy_auto_accept_field():
    """GrillAnswersPayload drops the retired field instead of rejecting the request (extra=ignore)."""
    payload = GrillAnswersPayload.model_validate(
        {
            "answers": {"q0": "sim"},
            "session": {"ticket_id": "USR-01"},
            "auto_accept_unanswered": True,
        }
    )
    assert payload.answers == {"q0": "sim"}
    assert not hasattr(payload, "auto_accept_unanswered")
    assert "auto_accept_unanswered" not in payload.model_dump()


# ==============================================================================
# 6. Frontend Artifacts Presence Tests
# ==============================================================================


def test_frontend_index_html_has_hero_strip_and_modal():
    """Verify hub/frontend/index.html includes required DOM containers and scripts."""
    html_path = Path("hub/frontend/index.html")
    assert html_path.exists(), "index.html missing"
    html = html_path.read_text(encoding="utf-8")

    assert 'id="interventions-hero-strip"' in html
    assert 'id="grill-modal"' in html
    assert 'id="grill-modal-content"' in html
    assert 'id="grill-modal-title"' in html
    assert 'interventions.js' in html


def test_frontend_interventions_js_structure():
    """Verify hub/frontend/interventions.js implements required methods."""
    js_path = Path("hub/frontend/interventions.js")
    assert js_path.exists(), "interventions.js missing"
    js = js_path.read_text(encoding="utf-8")

    assert "loadPriorityInterventions" in js
    assert "renderInterventionsHeroStrip" in js
    assert "openGrillModal" in js
    assert "closeGrillModal" in js
    assert "submitGrillModalAnswers" in js
    demands_js = Path("hub/frontend/demands.js").read_text(encoding="utf-8")
    assert 'value="${escapeDemandsHtml(opt.label)}"' in demands_js
    assert '${opt.is_recommended ? "checked" : ""}' not in demands_js


def test_waiting_human_attempts_of_one_ticket_show_once_newest_wins(mock_hub_service: HubService):
    """USR-362: two attempts (two runs) of USR-343 must not list the block twice."""
    old = {"task_id": "dem-a", "ticket_id": "USR-343", "run_id": "run-old", "status": "WAITING_HUMAN",
           "title": "t", "project_id": "darkfac", "created_at": "2026-10-22T13:03:00+00:00"}
    new = {**old, "task_id": "dem-b", "run_id": "run-new", "created_at": "2026-10-22T20:42:00+00:00"}
    for queue in ([old, new], [new, old]):
        with patch.object(mock_hub_service, "get_task_dashboard") as mock_dash:
            mock_dash.return_value = MagicMock(queue=queue)
            report = mock_hub_service.get_priority_interventions()
        waiting = [i for i in report.items if i.kind == PriorityInterventionKind.WAITING_HUMAN]
        assert len(waiting) == 1 and waiting[0].metadata["run_id"] == "run-new"
        assert report.waiting_human_count == 1


@pytest.mark.parametrize("evidence", [[], ["grill_question_count:0", "grill_deadline:2026-10-22T08:00:00+00:00"]])
def test_orphan_grill_jobs_are_not_owner_interventions(mock_hub_service: HubService, evidence: list[str]):
    from core.workflow.job_board import JobBoardEntry

    entry = JobBoardEntry(
        run_id="run-orphan-grill", ticket_id="USR-ORPHAN", project_id="darkfac", demand_id="USR-ORPHAN",
        mode="autonomous", run_status="active", stage="grill", status="waiting_human",
        role="grill_engine", iteration=0, evidence_refs=evidence,
    )
    row = HubService._control_dashboard_row(entry, {})
    with patch.object(mock_hub_service, "get_task_dashboard") as mock_dash:
        mock_dash.return_value = MagicMock(queue=[row])
        report = mock_hub_service.get_priority_interventions()
    assert report.waiting_human_count == 0
    assert not any(item.kind == PriorityInterventionKind.WAITING_HUMAN for item in report.items)


def test_stale_interventions_are_filtered_out(mock_hub_service: HubService):
    """USR-407: planning-only tickets raise no WAITING_HUMAN; OA-HR of a dead run is hidden."""
    from types import SimpleNamespace

    from core.owner_actions.mirror import human_request_to_action

    def hr(run_id: str) -> object:
        return human_request_to_action(SimpleNamespace(
            run_id=run_id, blocking_stage="development", kind="secret", guide_md="1. Faca algo",
            probe_cmd="", created_at="2026-10-21T10:00:00+00:00",
        ))

    store = mock_hub_service.owner_action_store
    store.upsert(hr("run-dead"))
    store.upsert(hr("run-alive"))
    mock_hub_service.demands_store.save_ticket(UserTicket(
        id="USR-UMBRELLA", project_id="darkfac", title="Guarda-chuva", origin=DemandOrigin.USER,
        status=DeliveryStatus.PLANNED, item_type=RoadmapItemType.FEATURE,
        lifecycle_stage=LifecycleStage.EXECUTION, tags=["planning-only"], problem_statement="x",
    ))
    base = {
        "task_id": "j", "status": "WAITING_HUMAN", "title": "t", "project_id": "darkfac",
        "cause_code": "grill_pending", "evidence": [
            {"label": "evidência", "value": "grill_question_count:1"},
            {"label": "evidência", "value": "grill_deadline:2026-10-22T08:00:00+00:00"},
        ],
    }
    queue = [
        {**base, "ticket_id": "USR-UMBRELLA", "run_id": "run-umbrella", "run_status": "RUNNING"},
        {**base, "ticket_id": "USR-REAL", "run_id": "run-real", "run_status": "RUNNING"},
        {**base, "status": "RUNNING", "ticket_id": "USR-OLD", "run_id": "run-dead", "run_status": "expired"},
    ]
    with patch.object(mock_hub_service, "get_task_dashboard") as mock_dash:
        mock_dash.return_value = MagicMock(queue=queue)
        report = mock_hub_service.get_priority_interventions()
    waiting = {i.action_target_id for i in report.items if i.kind == PriorityInterventionKind.WAITING_HUMAN}
    assert waiting == {"USR-REAL"}
    oa_ids = {i.action_target_id for i in report.items if i.kind == PriorityInterventionKind.OWNER_ACTION}
    assert "OA-HR-run-alive-development" in oa_ids
    assert "OA-HR-run-dead-development" not in oa_ids
