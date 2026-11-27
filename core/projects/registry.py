"""Project registry and discovery for Dark Factory."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

from core.paths import project_root
from .detect import detect_commands
from .models import ProjectCommands, ProjectDescriptor, ProjectKind

logger = logging.getLogger(__name__)

# Fleet selection (`select_tickets`) only elects this status. A legacy descriptor
# with no ticket in this status stays loadable and is not a dispatch refusal.
DISPATCHABLE_TICKET_STATUS = "planned"
CAUSE_PROJECT_NOT_REGISTERED = "project_not_registered"
CAUSE_PROJECT_VALIDATE_MISSING = "project_validate_missing"
CAUSE_PROJECT_REGISTRY_UNAVAILABLE = "project_registry_unavailable"
# A ticket that names no project belongs to the factory itself (same default as
# the ticket models, the fleet selection and the launcher).
DEFAULT_TICKET_PROJECT_ID = "darkfac"

_ADOPTION_GATEWAY_HINT = (
    "Execute o Project Adoption Gateway (skill 07) no onboarding e declare "
    "comandos de validação antes de executar tickets."
)


@dataclass(frozen=True)
class ProjectDispatchEligibility:
    """Whether one project may receive a dispatched ticket.

    ``eligible`` is true only when the project is registered and declares
    ``commands.validate``. ``cause`` keeps a missing project
    (``project_not_registered``) distinct from a missing validation contract
    (``project_validate_missing``) and from a registry that could not be read
    in full (``project_registry_unavailable``).
    """

    project_id: str
    eligible: bool
    cause: str | None = None
    message: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "project_id": self.project_id,
            "eligible": self.eligible,
            "cause": self.cause,
            "message": self.message,
        }


def declares_validation_contract(project: ProjectDescriptor) -> bool:
    """True when ``commands.validate`` lists at least one non-blank command."""
    return any(command.strip() for command in project.commands.validate_cmds)


def _ticket_value(ticket: object, *names: str) -> object:
    if isinstance(ticket, Mapping):
        for name in names:
            if name in ticket:
                value = ticket[name]
                if value is not None and value != "":
                    return value
        return None
    for name in names:
        value = getattr(ticket, name, None)
        if value is not None and value != "":
            return value
    return None


def _ticket_status(ticket: object) -> str:
    status = _ticket_value(ticket, "status")
    if status is None:
        return ""
    value = getattr(status, "value", status)
    return str(value)


def ticket_is_dispatchable(ticket: object) -> bool:
    """True when the fleet would consider the ticket for dispatch (status ``planned``)."""
    return _ticket_status(ticket) == DISPATCHABLE_TICKET_STATUS


def ticket_project_id(ticket: object) -> str:
    """Project that owns a ticket; an absent or empty id means ``darkfac``."""
    return str(_ticket_value(ticket, "project_id", "project") or DEFAULT_TICKET_PROJECT_ID)


def _registry_unavailable(project_id: str, detail: str) -> ProjectDispatchEligibility:
    return ProjectDispatchEligibility(
        project_id=project_id,
        eligible=False,
        cause=CAUSE_PROJECT_REGISTRY_UNAVAILABLE,
        message=f"Registro de projetos indisponível; corrija o arquivo antes de despachar. {detail}",
    )


def _missing_project(project_id: str) -> ProjectDispatchEligibility:
    return ProjectDispatchEligibility(
        project_id=project_id,
        eligible=False,
        cause=CAUSE_PROJECT_NOT_REGISTERED,
        message=f"Projeto '{project_id}' não existe em .factory/projects.json.",
    )


def _missing_validate(project_id: str) -> ProjectDispatchEligibility:
    return ProjectDispatchEligibility(
        project_id=project_id,
        eligible=False,
        cause=CAUSE_PROJECT_VALIDATE_MISSING,
        message=(
            f"Projeto {project_id} não declara commands.validate. {_ADOPTION_GATEWAY_HINT}"
        ),
    )

DEFAULT_PROJECTS = [
    ProjectDescriptor(
        id="darkfac",
        name="Dark Factory (Core)",
        description="Núcleo compartilhado da fábrica autônoma e do DarkHub.",
        path=str(project_root()),
        kind=ProjectKind.CORE,
        prefix="DF",
        domain="darkhub.ggcampos.com",
    ),
]


class ProjectRegistry:
    """Central registry of software projects and clients managed by Dark Factory."""

    def __init__(self, projects_file: Optional[Path] = None) -> None:
        self.projects_file = projects_file or (project_root() / ".factory" / "projects.json")
        self._projects: Dict[str, ProjectDescriptor] = {}
        self._load_error: Optional[str] = None
        self._load()

    def _load(self) -> None:
        """Load projects from disk or initialize with defaults.

        The load is all-or-nothing: entries are published only after every one
        of them validates. A file that cannot be read in full leaves just the
        defaults and marks the registry unavailable, which refuses dispatch and
        writes until a later load succeeds.
        """
        projects = {p.id: p for p in DEFAULT_PROJECTS}
        self._projects = dict(projects)
        self._load_error = None

        if not self.projects_file.exists():
            return
        try:
            data = json.loads(self.projects_file.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("the registry root must be a JSON list")
            for item in data:
                proj = ProjectDescriptor.model_validate(item)
                projects[proj.id] = proj
        except Exception as exc:
            # The exception text may echo file values; the refusal carries only its type.
            self._load_error = f"Falha ao ler {self.projects_file} ({type(exc).__name__})."
            logger.error(f"Failed to load projects from {self.projects_file}: {exc}")
            return
        self._projects = projects

    def save(self) -> None:
        """Persist registered projects to disk.

        Refused while the registry is unavailable, so a partial view never
        overwrites the file that still has to be repaired.
        """
        if self._load_error:
            raise ValueError(_registry_unavailable("", self._load_error).message)
        self.projects_file.parent.mkdir(parents=True, exist_ok=True)
        # by_alias=True keeps ProjectCommands.validate_cmds serialized under
        # its public JSON key "validate" (see models.ProjectCommands).
        items = [p.model_dump(by_alias=True) for p in self.list_projects()]
        self.projects_file.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")

    def list_projects(self) -> List[ProjectDescriptor]:
        """Return all managed projects sorted by ID."""
        return [self._projects[k] for k in sorted(self._projects.keys())]

    def get_project(self, project_id: str) -> Optional[ProjectDescriptor]:
        """Look up a project by slug ID."""
        return self._projects.get(project_id)

    def register_project(self, project: ProjectDescriptor) -> None:
        """Register or update an executable project and save.

        Legacy descriptors remain readable through ``_load`` so existing
        registries can be repaired in place. New registrations must declare
        at least one validation command, which prevents creating a project
        that the fleet would refuse as soon as it receives a planned ticket.
        """
        if self._load_error:
            raise ValueError(_registry_unavailable(project.id, self._load_error).message)
        if not declares_validation_contract(project):
            raise ValueError(_missing_validate(project.id).message)
        self._projects[project.id] = project
        self.save()

    def get_ticket_prefix(self, project_id: str) -> str:
        """Get the ticket prefix for demand IDs (e.g. 'SIT', 'SC', 'USR')."""
        if project_id == "darkfac":
            return "USR"
        proj = self.get_project(project_id)
        if proj and proj.prefix:
            return proj.prefix.upper()
        return "USR"

    def dispatch_eligibility(self, project_id: str) -> ProjectDispatchEligibility:
        """Reusable dispatch gate for one registered project.

        A project that declares ``commands.validate`` produces no block.
        A project without that contract returns a structured error whose
        message points at the Project Adoption Gateway. An unknown id uses
        a different cause from a missing contract. Loading the registry does
        not call this: a legacy descriptor stays readable either way.
        When the registry file could not be read in full, every project is
        refused.
        """
        if self._load_error:
            return _registry_unavailable(project_id, self._load_error)
        project = self.get_project(project_id)
        if project is None:
            return _missing_project(project_id)
        if declares_validation_contract(project):
            return ProjectDispatchEligibility(project_id=project.id, eligible=True)
        return _missing_validate(project.id)

    def dispatch_contract(self, tickets: Sequence[object]) -> list[ProjectDispatchEligibility]:
        """Refusals for projects that have a dispatchable ticket and no validation contract.

        Tickets whose status is not ``planned`` do not make their project a
        refusal, so a legacy descriptor with no dispatchable ticket stays
        loadable and is absent from the result. Each project is reported once.
        A missing project and a project without ``commands.validate`` keep
        distinct causes.
        """
        refused: list[ProjectDispatchEligibility] = []
        seen: set[str] = set()
        for ticket in tickets:
            if not ticket_is_dispatchable(ticket):
                continue
            project_id = ticket_project_id(ticket)
            if project_id in seen:
                continue
            seen.add(project_id)
            verdict = self.dispatch_eligibility(project_id)
            if not verdict.eligible:
                refused.append(verdict)
        return refused


def resolve_commands(project: ProjectDescriptor, repo_dir: Path) -> ProjectCommands:
    """Merge a project's explicit commands with offline autodetection.

    Each of setup/validate/build/smoke is resolved independently: an explicit,
    non-empty list on `project.commands` always wins; an empty one falls back
    to whatever `core.projects.detect.detect_commands` finds in `repo_dir`.
    """
    explicit = project.commands
    detected = detect_commands(repo_dir)
    return ProjectCommands(
        setup=list(explicit.setup) if explicit.setup else list(detected.setup),
        validate=list(explicit.validate_cmds) if explicit.validate_cmds else list(detected.validate_cmds),
        build=list(explicit.build) if explicit.build else list(detected.build),
        smoke=list(explicit.smoke) if explicit.smoke else list(detected.smoke),
    )


_SSH_REMOTE = re.compile(r"^git@([^:]+):(.+)$")


def normalize_repo_url(url: str) -> str:
    """Normalize a git remote URL to the HTTPS form DarkFac clones over on the VPS.

    Converts SSH shorthand (`git@host:owner/repo.git`) to `https://host/owner/repo.git`.
    Any other form (already HTTPS, or unrecognized) is returned unchanged.
    """
    match = _SSH_REMOTE.match(url)
    if not match:
        return url
    host, path = match.groups()
    return f"https://{host}/{path}"


_GLOBAL_REGISTRY: Optional[ProjectRegistry] = None


def get_project_registry() -> ProjectRegistry:
    """Return the global ProjectRegistry singleton."""
    global _GLOBAL_REGISTRY
    if _GLOBAL_REGISTRY is None:
        _GLOBAL_REGISTRY = ProjectRegistry()
    return _GLOBAL_REGISTRY
