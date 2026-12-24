"""Data contracts for Dark Factory Multi-Project Management."""

from __future__ import annotations

import re
import sys
from enum import Enum
from pathlib import Path
from typing import Optional
from datetime import datetime, timezone
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.roadmap.models import RoadmapProjectSummary

# Matches param keys that look like secrets. A key is only rejected when it
# looks secret-like AND does not end in "_ref" (a reference to a secret held
# elsewhere, e.g. an env var name or vault path — never the value itself).
_SECRET_LIKE_KEY = re.compile(r"(password|token|secret)", re.IGNORECASE)


class ProjectKind(str, Enum):
    """Categorization of managed projects."""
    CORE = "core"
    CLIENT_PORTFOLIO = "client_portfolio"
    INTERNAL_PRODUCT = "internal_product"
    SAAS_APP = "saas_app"


class DeployTargetType(str, Enum):
    """Supported deployment adapters for the production line (HF-27)."""
    DOKPLOY = "dokploy"
    HOSTINGER_FTP = "hostinger_ftp"
    LOCAL_SERVICE = "local_service"
    NONE = "none"


class ProjectCommands(BaseModel):
    """Explicit setup/validate/build/smoke commands for a project.

    Any empty list is autodetected at run time via `core.projects.detect`
    (see `core.projects.registry.resolve_commands`). A non-empty explicit
    list always wins over autodetection.
    """
    # `validate` is the field's public/JSON name (per HF-27-01 spec), but a
    # field literally named "validate" shadows BaseModel's own deprecated
    # `validate` classmethod (pydantic emits a UserWarning at class creation
    # time). The attribute is renamed to `validate_cmds` with alias="validate"
    # so the JSON/dict key and constructor keyword stay "validate" while the
    # Python attribute is collision-free; populate_by_name also accepts
    # "validate_cmds" as an input key.
    model_config = ConfigDict(populate_by_name=True)

    setup: list[str] = Field(default_factory=list, description="Commands to install dependencies")
    validate_cmds: list[str] = Field(
        default_factory=list, alias="validate", description="Commands to run the test suite"
    )
    build: list[str] = Field(default_factory=list, description="Commands to produce a deployable artifact")
    smoke: list[str] = Field(default_factory=list, description="Local smoke/sanity commands run before deploy")


class EnvironmentKind(str, Enum):
    """How a product's own execution environment is provided (USR-275)."""
    VENV = "venv"
    SYSTEM = "system"
    NONE = "none"


_FORBIDDEN_ENV_ALLOW = re.compile(r"^(DARKFAC_|PYTHONPATH$|PYTHONHOME$|VIRTUAL_ENV$|PATH$)", re.IGNORECASE)


class ProjectEnvironment(BaseModel):
    """Environment contract of a stand-alone product (USR-275).

    Absent (`None`) keeps the legacy behavior (inherit the process environment),
    which the internal `darkfac` project relies on. When present, setup/validate/
    build/smoke run with a minimal allowlisted environment that never carries the
    factory's Python, PYTHONPATH, DARKFAC_* variables or secrets.
    """
    model_config = ConfigDict(extra="forbid")

    kind: EnvironmentKind = Field(default=EnvironmentKind.SYSTEM, description="venv | system | none")
    path: str = Field(
        default=".venv", description="venv directory, relative to the product checkout (kind=venv only)"
    )
    setup: list[str] = Field(
        default_factory=list,
        description="Reproducible environment setup commands (e.g. create the venv, install deps)",
    )
    env_allow: list[str] = Field(
        default_factory=list,
        description="Names (never values) of host environment variables the product may receive",
    )

    @field_validator("env_allow")
    @classmethod
    def _check_env_allow(cls, value: list[str]) -> list[str]:
        for name in value:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or _FORBIDDEN_ENV_ALLOW.search(name):
                raise ValueError(f"env_allow name '{name}' is invalid or reserved for the factory")
        return value


class DeployConfig(BaseModel):
    """Deployment adapter selection and non-secret parameters."""
    type: DeployTargetType = Field(..., description="Deployment adapter identifier")
    params: dict[str, str] = Field(
        default_factory=dict,
        description="Adapter parameters. No secret values allowed; use a '*_ref' key to reference one held elsewhere.",
    )

    @field_validator("params")
    @classmethod
    def _reject_inline_secrets(cls, value: dict[str, str]) -> dict[str, str]:
        for key in value:
            if _SECRET_LIKE_KEY.search(key) and not key.endswith("_ref"):
                raise ValueError(
                    f"deploy.params key '{key}' looks like a secret; store it externally and "
                    "reference it with a key ending in '_ref' instead"
                )
        return value


class SmokeCheck(BaseModel):
    """A single post-deploy HTTP smoke check."""
    url: str = Field(..., description="URL to request after deploy")
    expect_status: int = Field(default=200, description="Expected HTTP status code")
    expect_text: Optional[str] = Field(default=None, description="Optional substring expected in the response body")


class QualityDomainPolicy(BaseModel):
    """One continuous-quality domain of a project (USR-449)."""
    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Admit new rounds of this domain")
    cadence_hours: float = Field(
        default=24.0, gt=0, description="Evidence validity; a round is due once evidence is older than this"
    )
    max_cost_usd: float = Field(
        default=0.0, ge=0, description="Spend ceiling per round; 0 = only free/local checks (no new spend)"
    )
    max_retries_per_window: int = Field(default=2, ge=0, description="Retries of a failed/waiting round per window")
    max_evidence_items: int = Field(
        default=200,
        ge=1,
        le=500,
        description="Maximum source observations admitted into one deterministic collector/model context",
    )
    max_context_chars: int = Field(
        default=24_000,
        ge=1_000,
        le=200_000,
        description="Hard ceiling for any model context assembled by a domain collector",
    )
    deviation_ratio: float = Field(
        default=1.5,
        gt=1.0,
        description="Recent/baseline ratio that qualifies an efficiency regression",
    )


def _default_quality_domains() -> dict[str, QualityDomainPolicy]:
    # Cheap daily consolidation of advisories/telemetry; weekly documentation gap review.
    return {
        "security": QualityDomainPolicy(cadence_hours=24.0),
        "efficiency": QualityDomainPolicy(cadence_hours=24.0),
        "docs": QualityDomainPolicy(cadence_hours=168.0),
    }


class QualityPolicy(BaseModel):
    """Per-project continuous-quality policy (USR-449). Disabling never deletes evidence or tickets."""
    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Master switch for new quality admissions")
    running_lease_minutes: float = Field(
        default=60.0, gt=0, description="A 'running' round older than this is resumable by another host"
    )
    domains: dict[str, QualityDomainPolicy] = Field(default_factory=_default_quality_domains)

    def domain(self, name: str) -> QualityDomainPolicy | None:
        """Effective policy of ``name``; ``None`` when the domain or the whole cycle is disabled."""
        policy = self.domains.get(name)
        return policy if self.enabled and policy is not None and policy.enabled else None


class ProjectDescriptor(BaseModel):
    """Canonical model for a project managed by Dark Factory."""
    id: str = Field(..., min_length=2, max_length=64, description="Unique project slug identifier")
    name: str = Field(..., min_length=2, max_length=120, description="Human-readable project title")
    description: str = Field(default="", description="High-level project scope or client description")
    path: Optional[str] = Field(default=None, description="Filesystem absolute path to workspace")
    paths: dict[str, str] = Field(
        default_factory=dict,
        description="Platform-specific paths, e.g. {'windows': 'C:\\dev\\...', 'linux': '/app/...'}",
    )
    kind: ProjectKind = Field(default=ProjectKind.CLIENT_PORTFOLIO, description="Project architectural kind")
    prefix: str = Field(default="PRJ", max_length=10, description="Ticket ID prefix for demands (e.g. SIT, SC)")
    domain: Optional[str] = Field(default=None, description="Primary public domain if applicable")
    deploy_target: Optional[str] = Field(default=None, description="Primary deployment pipeline/target")
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    # HF-27-01: executable registry fields. All optional/defaulted so existing
    # JSON without them still loads unchanged.
    repo_url: Optional[str] = Field(
        default=None, description="Git remote URL for clone, e.g. https://github.com/<owner>/<repo>.git"
    )
    default_branch: str = Field(default="main", description="Default branch used for df/<run_id> workspaces")
    commands: ProjectCommands = Field(
        default_factory=ProjectCommands,
        description="Explicit setup/validate/build/smoke commands; empty entries fall back to autodetection",
    )
    environment: Optional[ProjectEnvironment] = Field(
        default=None,
        description="Own execution environment contract; None keeps the legacy inherited environment",
    )
    deploy: Optional[DeployConfig] = Field(
        default=None, description="Deployment adapter configuration; params must not carry secret values"
    )
    smoke: list[SmokeCheck] = Field(default_factory=list, description="HTTP smoke checks run after deploy")
    exec_affinity: list[str] = Field(
        default_factory=list,
        description="Extra required capabilities for job routing (e.g. 'target:local_service', 'gpu')",
    )
    requires_commercial_acceptance: bool = Field(
        default=False, description="Blocks automatic deploy until commercial/business acceptance is given"
    )
    quality: QualityPolicy = Field(
        default_factory=QualityPolicy, description="Continuous-quality cycle policy (USR-449)"
    )

    @field_validator("commands", mode="before")
    @classmethod
    def _empty_commands_when_unconfigured(cls, value: object) -> object:
        """Older project registries may spell unconfigured commands as JSON null."""
        return ProjectCommands() if value is None else value

    def resolve_path(self, platform_name: Optional[str] = None) -> Optional[Path]:
        """Resolve workspace path for the current OS platform or darkfac core (USR-101)."""
        if self.id == "darkfac":
            from core.paths import project_root
            return project_root()

        target_platform = platform_name or ("windows" if sys.platform == "win32" else "linux")

        if self.paths:
            if target_platform in self.paths:
                return Path(self.paths[target_platform])
            if "posix" in self.paths and target_platform != "windows":
                return Path(self.paths["posix"])
            if "default" in self.paths:
                return Path(self.paths["default"])

        if self.path:
            # Incompatible Windows drive-letter paths when running on Linux/POSIX
            if target_platform != "windows" and re.match(r"^[a-zA-Z]:[/\\]", self.path):
                return None
            # Incompatible root POSIX paths when running on Windows (unless it exists)
            if target_platform == "windows" and self.path.startswith("/") and not Path(self.path).exists():
                return None
            return Path(self.path)

        return None

    def to_roadmap_summary(self) -> RoadmapProjectSummary:
        """Convert to the standard RoadmapProjectSummary used across DarkHub."""
        return RoadmapProjectSummary(
            id=self.id,
            name=self.name,
            description=self.description,
        )
