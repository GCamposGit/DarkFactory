"""Dispatch eligibility contract on ProjectRegistry (USR-568 T1)."""

from __future__ import annotations

import json
from pathlib import Path

from core.demands.models import UserTicket
from core.projects.models import ProjectCommands, ProjectDescriptor
from core.projects.registry import (
    CAUSE_PROJECT_NOT_REGISTERED,
    CAUSE_PROJECT_VALIDATE_MISSING,
    ProjectRegistry,
)
from core.roadmap.models import DeliveryStatus


def _registry(tmp_path: Path, *projects: ProjectDescriptor) -> ProjectRegistry:
    registry = ProjectRegistry(projects_file=tmp_path / "projects.json")
    for project in projects:
        registry.register_project(project)
    return registry


def test_registered_project_with_validate_has_no_dispatch_block(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        ProjectDescriptor(
            id="acme",
            name="Acme",
            commands=ProjectCommands(validate=["python -m pytest -q", "  "]),
        ),
    )

    verdict = registry.dispatch_eligibility("acme")

    assert verdict.eligible is True
    assert verdict.cause is None
    assert verdict.message == ""
    assert verdict.as_dict()["eligible"] is True
    refusals = registry.dispatch_contract([
        {"id": "ACM-1", "project_id": "acme", "status": "planned"},
    ])
    assert refusals == []


def test_project_without_validate_is_a_structured_gateway_error(tmp_path: Path) -> None:
    registry = _registry(tmp_path, ProjectDescriptor(id="acme", name="Acme"))

    verdict = registry.dispatch_eligibility("acme")

    assert verdict.eligible is False
    assert verdict.cause == CAUSE_PROJECT_VALIDATE_MISSING
    assert "Project Adoption Gateway" in verdict.message
    assert "commands.validate" in verdict.message
    payload = verdict.as_dict()
    assert payload["cause"] == CAUSE_PROJECT_VALIDATE_MISSING
    assert payload["project_id"] == "acme"
    assert payload["eligible"] is False


def test_blank_validate_commands_do_not_satisfy_the_contract(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        ProjectDescriptor(id="acme", name="Acme", commands=ProjectCommands(validate=["  ", ""])),
    )

    verdict = registry.dispatch_eligibility("acme")

    assert verdict.eligible is False
    assert verdict.cause == CAUSE_PROJECT_VALIDATE_MISSING
    assert "Project Adoption Gateway" in verdict.message


def test_missing_project_and_missing_validate_stay_distinct(tmp_path: Path) -> None:
    registry = _registry(tmp_path, ProjectDescriptor(id="acme", name="Acme"))

    missing = registry.dispatch_eligibility("no-such-project")
    invalid = registry.dispatch_eligibility("acme")

    assert missing.eligible is False and invalid.eligible is False
    assert missing.cause == CAUSE_PROJECT_NOT_REGISTERED
    assert invalid.cause == CAUSE_PROJECT_VALIDATE_MISSING
    assert missing.cause != invalid.cause
    assert "Project Adoption Gateway" not in missing.message
    assert "Project Adoption Gateway" in invalid.message
    assert missing.as_dict()["cause"] != invalid.as_dict()["cause"]


def test_legacy_descriptor_without_dispatchable_tickets_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "projects.json"
    path.write_text(
        json.dumps([
            {"id": "legado", "name": "Legado sem comandos"},
            {"id": "legado-null", "name": "Legado nulo", "commands": None},
        ]),
        encoding="utf-8",
    )

    registry = ProjectRegistry(projects_file=path)

    legado = registry.get_project("legado")
    legado_null = registry.get_project("legado-null")
    assert legado is not None and legado.name == "Legado sem comandos"
    assert legado_null is not None
    assert legado.commands.validate_cmds == []
    assert legado_null.commands.validate_cmds == []
    assert {item.id for item in registry.list_projects()} >= {"legado", "legado-null"}
    assert registry.dispatch_contract([]) == []
    assert registry.dispatch_contract([
        {"id": "LEG-1", "project_id": "legado", "status": "completed"},
        {"id": "LEG-2", "project": "legado-null", "status": "cancelled"},
        UserTicket(id="LEG-3", project_id="legado", title="Fechado", status=DeliveryStatus.COMPLETED),
    ]) == []


def test_dispatch_contract_refuses_only_projects_with_dispatchable_tickets(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        ProjectDescriptor(
            id="ok",
            name="Com validacao",
            commands=ProjectCommands(validate=["python -m pytest -q"]),
        ),
        ProjectDescriptor(id="aberto", name="Sem validacao"),
        ProjectDescriptor(id="quieto", name="Sem ticket despachavel"),
    )
    tickets = [
        {"id": "OK-1", "project_id": "ok", "status": "planned"},
        {"id": "AB-1", "project_id": "aberto", "status": "planned"},
        {"id": "AB-2", "project_id": "aberto", "status": "planned"},
        {"id": "QT-1", "project_id": "quieto", "status": "implementing"},
        UserTicket(id="GH-1", project_id="fantasma", title="Ausente", status=DeliveryStatus.PLANNED),
        {"id": "AB-3", "project_id": "aberto", "status": "waiting_human"},
    ]

    refusals = registry.dispatch_contract(tickets)

    by_project = {item.project_id: item for item in refusals}
    assert set(by_project) == {"aberto", "fantasma"}
    assert by_project["aberto"].cause == CAUSE_PROJECT_VALIDATE_MISSING
    assert "Project Adoption Gateway" in by_project["aberto"].message
    assert by_project["fantasma"].cause == CAUSE_PROJECT_NOT_REGISTERED
    assert by_project["aberto"].cause != by_project["fantasma"].cause
    assert registry.get_project("quieto") is not None
    assert registry.get_project("aberto") is not None
