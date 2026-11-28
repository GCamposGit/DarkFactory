"""Dispatch eligibility contract on ProjectRegistry (USR-568 T1)."""

from __future__ import annotations

import json
from pathlib import Path

from core.demands.models import UserTicket
from core.projects.models import ProjectCommands, ProjectDescriptor
from core.projects.registry import (
    CAUSE_PROJECT_NOT_REGISTERED,
    CAUSE_PROJECT_REGISTRY_UNAVAILABLE,
    CAUSE_PROJECT_VALIDATE_MISSING,
    ProjectRegistry,
)
from core.roadmap.models import DeliveryStatus


def _registry(tmp_path: Path, *projects: ProjectDescriptor) -> ProjectRegistry:
    registry = ProjectRegistry(projects_file=tmp_path / "projects.json")
    for project in projects:
        # Seed legacy/malformed registry rows from disk; register_project is
        # intentionally stricter for all new or updated entries.
        if any(command.strip() for command in project.commands.validate_cmds):
            registry.register_project(project)
        else:
            rows = []
            if registry.projects_file.is_file():
                rows = json.loads(registry.projects_file.read_text(encoding="utf-8"))
            rows.append(project.model_dump(by_alias=True))
            registry.projects_file.write_text(json.dumps(rows), encoding="utf-8")
            registry = ProjectRegistry(projects_file=registry.projects_file)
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


def test_register_project_without_validate_fails_before_persisting(tmp_path: Path) -> None:
    invalid_projects = [
        ProjectDescriptor(id="acme", name="Acme"),
        ProjectDescriptor(id="acme", name="Acme", commands=ProjectCommands(validate=["  ", ""])),
    ]
    for index, project in enumerate(invalid_projects):
        path = tmp_path / f"projects-{index}.json"
        registry = ProjectRegistry(projects_file=path)

        try:
            registry.register_project(project)
        except ValueError as exc:
            message = str(exc)
        else:
            raise AssertionError("project registration without commands.validate must fail")

        assert "Project Adoption Gateway" in message
        assert "commands.validate" in message
        assert registry.get_project("acme") is None
        assert not path.exists()


def test_register_project_with_validate_persists_public_validate_key(tmp_path: Path) -> None:
    path = tmp_path / "projects.json"
    registry = ProjectRegistry(projects_file=path)
    registry.register_project(ProjectDescriptor(
        id="acme", name="Acme", commands=ProjectCommands(validate=["python -m pytest"]),
    ))

    data = json.loads(path.read_text(encoding="utf-8"))
    item = next(project for project in data if project["id"] == "acme")
    assert item["commands"]["validate"] == ["python -m pytest"]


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


def test_ticket_without_project_id_is_held_to_the_darkfac_contract(tmp_path: Path) -> None:
    registry = _registry(tmp_path, ProjectDescriptor(id="darkfac", name="Core"))

    refusals = registry.dispatch_contract([
        {"id": "USR-1", "status": "planned"},
        {"id": "USR-2", "project_id": "", "status": "planned"},
    ])

    assert [(item.project_id, item.cause) for item in refusals] == [
        ("darkfac", CAUSE_PROJECT_VALIDATE_MISSING),
    ]


def test_partially_invalid_registry_refuses_every_project_and_is_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "projects.json"
    valid = ProjectDescriptor(
        id="acme", name="Acme", commands=ProjectCommands(validate=["python -m pytest"]),
    )
    rows = [valid.model_dump(by_alias=True)]
    for content in (json.dumps(rows + [{"name": "sem id"}]), "{not json", json.dumps({"id": "acme"})):
        path.write_text(content, encoding="utf-8")

        registry = ProjectRegistry(projects_file=path)

        assert registry.get_project("acme") is None
        for project_id in ("acme", "darkfac"):
            verdict = registry.dispatch_eligibility(project_id)
            assert verdict.eligible is False
            assert verdict.cause == CAUSE_PROJECT_REGISTRY_UNAVAILABLE
        try:
            registry.register_project(valid)
        except ValueError:
            pass
        else:
            raise AssertionError("an unavailable registry must refuse writes")
        assert path.read_text(encoding="utf-8") == content

    path.write_text(json.dumps(rows), encoding="utf-8")
    assert ProjectRegistry(projects_file=path).dispatch_eligibility("acme").eligible is True
