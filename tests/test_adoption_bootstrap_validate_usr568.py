from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from core.adoption.bootstrap import BootstrapBlockedError, LocalBareProvider, bootstrap_project
from core.projects.models import ProjectCommands, ProjectDescriptor
from core.projects.registry import ProjectRegistry, declares_validation_contract


class _Provider:
    def __init__(self) -> None:
        self.credentials_checked = False
        self.repository_requested = False

    def check_credentials(self) -> None:
        self.credentials_checked = True

    def ensure_repository(self, owner: str, name: str) -> None:
        self.repository_requested = True
        raise AssertionError("invalid validation commands must fail before remote setup")


def test_bootstrap_rejects_blank_validate_before_remote_side_effects(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    subprocess.run(
        ["git", "init", str(project_root)], check=True, capture_output=True, text=True,
    )
    provider = _Provider()

    with pytest.raises(BootstrapBlockedError) as caught:
        bootstrap_project(
            project_root,
            project_id="acme",
            owner="owner",
            provider=provider,
            registry_file=tmp_path / "projects.json",
            require_tests=False,
            project_commands=ProjectCommands(validate=["  ", ""]),
        )

    assert caught.value.code == "missing_validate_commands"
    assert "commands.validate" in caught.value.message
    assert "Project Adoption Gateway" in caught.value.message
    assert provider.credentials_checked is False
    assert provider.repository_requested is False
    assert not (tmp_path / "projects.json").exists()


def test_blank_explicit_validate_falls_back_to_validate_commands(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    for args in (
        ["init", "-b", "main"],
        ["-c", "user.name=Test", "-c", "user.email=test@example.com",
         "commit", "--allow-empty", "-m", "initial"],
    ):
        subprocess.run(["git", "-C", str(project_root), *args], check=True, capture_output=True, text=True)
    registry_file = tmp_path / "projects.json"

    result = bootstrap_project(
        project_root,
        project_id="acme",
        owner="owner",
        provider=LocalBareProvider(tmp_path / "remotes"),
        registry_file=registry_file,
        validate_commands=["python -m pytest"],
        require_tests=False,
        project_commands=ProjectCommands(validate=["  ", ""]),
    )

    registered = ProjectRegistry(registry_file).get_project("acme")
    assert registered is not None
    assert registered.commands.validate_cmds == ["python -m pytest"]
    assert result.validate_commands == ("python -m pytest",)


def test_bootstrap_repairs_legacy_blank_validate_on_resume(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main", str(project_root)], check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "-C", str(project_root), "config", "user.name", "Test"],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "-C", str(project_root), "config", "user.email", "test@example.com"],
        check=True, capture_output=True, text=True,
    )
    (project_root / "README.md").write_text("project\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(project_root), "add", "README.md"], check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "-C", str(project_root), "commit", "-m", "initial"],
        check=True, capture_output=True, text=True,
    )

    provider = LocalBareProvider(tmp_path / "remotes")
    remote = provider.ensure_repository("owner", "acme")
    registry_file = tmp_path / "projects.json"
    legacy_project = ProjectDescriptor(
        id="acme",
        name="Acme",
        path=str(project_root),
        repo_url=remote.url,
        commands=ProjectCommands(validate=["  ", ""]),
    )
    registry_file.write_text(
        json.dumps([legacy_project.model_dump(by_alias=True)]), encoding="utf-8"
    )

    result = bootstrap_project(
        project_root,
        project_id="acme",
        owner="owner",
        provider=provider,
        registry_file=registry_file,
        validate_commands=["python -m pytest"],
        require_tests=False,
    )

    registered = ProjectRegistry(registry_file).get_project("acme")
    assert registered is not None
    assert declares_validation_contract(registered)
    assert registered.commands.validate_cmds == ["python -m pytest"]
    assert result.validate_commands == ("python -m pytest",)
