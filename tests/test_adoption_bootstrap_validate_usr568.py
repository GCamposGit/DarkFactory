from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from core.adoption.bootstrap import BootstrapBlockedError, bootstrap_project
from core.projects.models import ProjectCommands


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

