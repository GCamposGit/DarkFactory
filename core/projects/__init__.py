"""Dark Factory Multi-Project Management subsystem."""

from .detect import detect_commands
from .models import (
    DeployConfig,
    DeployTargetType,
    ProjectCommands,
    ProjectDescriptor,
    ProjectKind,
    SmokeCheck,
)
from .registry import (
    CAUSE_PROJECT_NOT_REGISTERED,
    CAUSE_PROJECT_REGISTRY_UNAVAILABLE,
    CAUSE_PROJECT_VALIDATE_MISSING,
    ProjectDispatchEligibility,
    ProjectRegistry,
    declares_validation_contract,
    get_project_registry,
    normalize_repo_url,
    resolve_commands,
)

__all__ = [
    "CAUSE_PROJECT_NOT_REGISTERED",
    "CAUSE_PROJECT_REGISTRY_UNAVAILABLE",
    "CAUSE_PROJECT_VALIDATE_MISSING",
    "DeployConfig",
    "DeployTargetType",
    "ProjectCommands",
    "ProjectDescriptor",
    "ProjectDispatchEligibility",
    "ProjectKind",
    "SmokeCheck",
    "ProjectRegistry",
    "declares_validation_contract",
    "get_project_registry",
    "detect_commands",
    "normalize_repo_url",
    "resolve_commands",
]
