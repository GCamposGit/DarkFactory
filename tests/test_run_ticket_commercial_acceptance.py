"""USR-584 T1: external commercial acceptance parks the queue row as waiting_human."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import run_ticket
from core.demands.models import UserTicket
from core.git.autonomy import DeliveryReport
from core.line.fleet_dispatcher import select_tickets
from core.line.ticket_stages import delivery_success_result
from core.roadmap.models import DeliveryStatus

PR_URL = "https://github.com/GCamposGit/Site_Mansaodolago/pull/17"


class _Git:
    def __init__(self, delivery: DeliveryReport | None) -> None:
        self.delivery = delivery
        self.calls: list[dict[str, Any]] = []

    def is_dirty(self, cwd: object = None) -> bool:
        return False

    def _current_branch(self, cwd: object) -> str:
        return "ticket/mdl-17"

    def deliver_branch(self, *args: object, **kwargs: object) -> DeliveryReport:
        self.calls.append({"args": args, "kwargs": kwargs})
        assert self.delivery is not None
        return self.delivery


def _ticket(**updates: object) -> UserTicket:
    fields: dict[str, object] = {
        "id": "MDL-17",
        "project_id": "mansaodolago",
        "title": "Aceite comercial",
        "problem_statement": "PR externo aguarda o owner",
        "status": DeliveryStatus.PLANNED,
    }
    fields.update(updates)
    return UserTicket(**fields)  # type: ignore[arg-type]


def _project(*, accept: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        id="mansaodolago",
        default_branch="darkfac/m1-seo",
        requires_commercial_acceptance=accept,
        deploy=None,
        smoke=[],
        commands=SimpleNamespace(smoke=[]),
        path=None,
    )


def _report(**updates: object) -> DeliveryReport:
    fields: dict[str, object] = {
        "ok": True,
        "action": "awaiting_commercial_acceptance",
        "pr_url": PR_URL,
        "branch": "ticket/mdl-17",
        "message": "PR opened; merge and cleanup withheld pending commercial acceptance.",
    }
    fields.update(updates)
    return DeliveryReport(**fields)  # type: ignore[arg-type]


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("DARKFAC_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("DARKFAC_HF02_DATABASE_URL", raising=False)
    monkeypatch.delenv("DARKFAC_DEMANDS_PATH", raising=False)
    from core.demands import queue_store

    queue_store._store.cache_clear()

    def run_git(args, cwd=None, timeout_s=60.0, check=False):  # noqa: ANN001
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("core.git.autonomy._run_git", run_git)
    yield queue_store
    queue_store._store.cache_clear()


def _deliver(git: _Git, ticket: UserTicket, worktree, project, *, no_push: bool = False):
    return run_ticket._deliver_external_project(
        git, ticket, worktree, no_push, SimpleNamespace(), project,
    )


def test_commercial_acceptance_parks_waiting_human_before_success(queue, tmp_path) -> None:
    ticket = _ticket()
    queue.register_ticket(ticket)
    git = _Git(_report())

    report, smoke_ran = _deliver(git, ticket, tmp_path, _project())

    assert smoke_ran is False
    assert report.ok is True
    assert report.action == "awaiting_commercial_acceptance"
    assert report.pr_url == PR_URL
    assert git.calls[0]["kwargs"]["merge"] is False
    saved = queue.get_ticket(ticket.id)
    assert saved is not None
    assert saved.status == DeliveryStatus.WAITING_HUMAN
    assert saved.delivery_evidence == PR_URL
    chosen, skipped = select_tickets([saved.model_dump(mode="json")], busy_ids=set())
    assert chosen == []
    assert ticket.id not in skipped
    file_row = ticket.model_copy(update={"status": DeliveryStatus.PLANNED, "delivery_evidence": None})
    merged = queue.merge_tickets([file_row], [saved])
    assert merged[0].status == DeliveryStatus.WAITING_HUMAN
    payload = delivery_success_result(
        ticket, report, tmp_path, "ticket/mdl-17", "a" * 40, [], True, True, SimpleNamespace(),
    )
    assert payload["ok"] is True
    assert payload["status"] == "awaiting_commercial_acceptance"
    assert payload["pr_url"] == PR_URL


def test_commercial_acceptance_from_implementing_is_not_redispatchable(queue, tmp_path) -> None:
    ticket = _ticket(status=DeliveryStatus.IMPLEMENTING, delivery_evidence="candidate:" + "ab" * 20)
    queue.register_ticket(ticket)

    report, _smoke = _deliver(_Git(_report()), ticket, tmp_path, _project())

    assert report.ok is True
    saved = queue.get_ticket(ticket.id)
    assert saved is not None
    assert saved.status == DeliveryStatus.WAITING_HUMAN
    assert saved.delivery_evidence.splitlines() == ["candidate:" + "ab" * 20, PR_URL]


def test_commercial_acceptance_reexecution_is_idempotent(queue, tmp_path) -> None:
    ticket = _ticket(delivery_evidence="candidate:" + "cd" * 20)
    queue.register_ticket(ticket)
    project = _project()

    first, _smoke = _deliver(_Git(_report()), ticket, tmp_path, project)
    parked = queue.get_ticket(ticket.id)
    assert parked is not None
    second, _smoke = _deliver(_Git(_report()), ticket, tmp_path, project)
    again = queue.get_ticket(ticket.id)

    assert first.ok is True and second.ok is True
    assert second.action == "awaiting_commercial_acceptance"
    assert again is not None
    assert again.status == DeliveryStatus.WAITING_HUMAN
    assert again.updated_at == parked.updated_at
    assert again.delivery_evidence == parked.delivery_evidence
    assert again.delivery_evidence.splitlines().count(PR_URL) == 1


@pytest.mark.parametrize("merged", [True, False])
def test_retry_after_merge_runs_smoke_and_closes_only_with_a_merged_commit(
    queue, tmp_path, monkeypatch, merged: bool,
) -> None:
    """PH-26: the merge landed, smoke died on the network, and the retry said SUCCESS without closing."""
    ticket = _ticket()
    queue.register_ticket(ticket)
    log = f"{'b' * 40}\tfix: cita [{ticket.id}0]\n" + (f"{'a' * 40}\tfeat: x [{ticket.id}] (#26)\n" if merged else "")
    monkeypatch.setattr("core.git.autonomy._run_git", lambda args, **_k: SimpleNamespace(
        returncode=0, stdout=log if args[0] == "log" else "", stderr=""))
    smoked: list[str] = []
    monkeypatch.setattr(run_ticket, "_smoke_merged_external", lambda _p, sha: smoked.append(sha))
    project = _project(accept=False)
    project.commands.smoke, project.path = ["pytest"], str(tmp_path)
    git = _Git(_report(action="no_changes", pr_url=None))
    git.root = tmp_path  # type: ignore[attr-defined]

    report, smoke_ran = _deliver(git, ticket, tmp_path, project)

    assert (report.ok, smoke_ran, smoked) == (merged, merged, ["a" * 40] if merged else [])
    expected = DeliveryStatus.COMPLETED if merged else DeliveryStatus.PLANNED
    assert queue.get_ticket(ticket.id).status == expected


def test_missing_queue_row_is_created_as_waiting_human(queue, tmp_path) -> None:
    ticket = _ticket()

    report, _smoke = _deliver(_Git(_report()), ticket, tmp_path, _project())

    assert report.ok is True
    saved = queue.get_ticket(ticket.id)
    assert saved is not None
    assert saved.status == DeliveryStatus.WAITING_HUMAN
    assert saved.project_id == "mansaodolago"
    assert saved.delivery_evidence == PR_URL


@pytest.mark.parametrize(
    ("updates", "accept", "message"),
    [
        ({"pr_url": None}, True, "commercial_acceptance_missing_pr_url"),
        ({"pr_url": "  "}, True, "commercial_acceptance_missing_pr_url"),
    ],
)
def test_commercial_acceptance_without_pr_url_is_not_success(queue, tmp_path, updates, accept, message) -> None:
    ticket = _ticket()
    queue.register_ticket(ticket)

    report, _smoke = _deliver(_Git(_report(**updates)), ticket, tmp_path, _project(accept=accept))

    assert report.ok is False
    assert report.action == "error"
    assert report.message == message
    assert queue.get_ticket(ticket.id).status == DeliveryStatus.PLANNED


def test_persist_failure_does_not_report_success(queue, tmp_path, monkeypatch) -> None:
    ticket = _ticket()
    queue.register_ticket(ticket)

    def boom(*_args, **_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(queue, "register_ticket", boom)
    report, _smoke = _deliver(_Git(_report()), ticket, tmp_path, _project())

    assert report.ok is False
    assert report.action == "error"
    assert report.message == "commercial_acceptance_persist_failed"
    assert report.pr_url == PR_URL
    assert queue.get_ticket(ticket.id).status == DeliveryStatus.PLANNED


def test_readback_mismatch_does_not_report_success(queue, tmp_path, monkeypatch) -> None:
    ticket = _ticket()
    queue.register_ticket(ticket)
    real_get = queue.get_ticket
    calls = {"n": 0}

    def flaky(ticket_id: str):
        calls["n"] += 1
        row = real_get(ticket_id)
        if calls["n"] == 1 or row is None:
            return row
        return row.model_copy(update={"status": DeliveryStatus.PLANNED, "delivery_evidence": None})

    monkeypatch.setattr(queue, "get_ticket", flaky)
    report, _smoke = _deliver(_Git(_report()), ticket, tmp_path, _project())

    assert report.ok is False
    assert report.message == "commercial_acceptance_persist_failed"


def test_control_store_outage_does_not_report_success(queue, tmp_path, monkeypatch) -> None:
    ticket = _ticket()
    queue.register_ticket(ticket)
    real_get = queue.get_ticket

    def down(_ticket_id: str):
        raise queue.ControlStoreUnavailableError("control store unavailable")

    monkeypatch.setattr(queue, "get_ticket", down)
    report, _smoke = _deliver(_Git(_report()), ticket, tmp_path, _project())

    assert report.ok is False
    assert report.message == "commercial_acceptance_persist_failed"
    assert real_get(ticket.id).status == DeliveryStatus.PLANNED


@pytest.mark.parametrize(
    ("delivery", "accept", "no_push"),
    [
        (_report(ok=False, action="error", message="push failed"), True, False),
        (_report(action="merged", merge_sha="a" * 40, message="merged"), True, False),
        (_report(action="no_changes", pr_url=None, message="Branch has no commits beyond base."), True, False),
        (_report(), False, False),
        (_report(), True, True),
    ],
)
def test_non_acceptance_paths_are_not_parked(queue, tmp_path, delivery, accept, no_push) -> None:
    ticket = _ticket()
    queue.register_ticket(ticket)
    git = _Git(delivery)

    report, _smoke = _deliver(git, ticket, tmp_path, _project(accept=accept), no_push=no_push)

    saved = queue.get_ticket(ticket.id)
    assert saved is not None
    assert saved.status == DeliveryStatus.PLANNED
    assert saved.delivery_evidence is None
    if no_push:
        assert report is None
        assert git.calls == []
    else:
        assert report.ok is delivery.ok
        assert report.action == delivery.action


def test_terminal_row_is_not_rewritten(queue, tmp_path) -> None:
    completed = _ticket(status=DeliveryStatus.COMPLETED, delivery_evidence="ab" * 20 + ":merged")
    queue.register_ticket(completed)

    refused, _smoke = _deliver(_Git(_report()), completed, tmp_path, _project())

    assert refused.ok is False
    assert refused.message == "commercial_acceptance_persist_failed"
    saved = queue.get_ticket(completed.id)
    assert saved is not None
    assert saved.status == DeliveryStatus.COMPLETED
    assert saved.delivery_evidence == "ab" * 20 + ":merged"


def test_other_project_row_is_not_rewritten(queue, tmp_path) -> None:
    other = _ticket(project_id="outro")
    queue.register_ticket(other)

    mismatch, _smoke = _deliver(_Git(_report()), _ticket(), tmp_path, _project())

    assert mismatch.ok is False
    assert mismatch.message == "commercial_acceptance_persist_failed"
    saved = queue.get_ticket(other.id)
    assert saved is not None
    assert saved.project_id == "outro"
    assert saved.status == DeliveryStatus.PLANNED
