#!/usr/bin/env python3
"""DarkFac Canonical Ticket Runner (Skill 19-run-ticket).

Executes development tickets using the unified Model Router with Dynamic Headroom,
15% fail-closed quota protection, explicit user override handling, and deterministic
validation gate enforcement.

Inner delivery cycle (USR-69): every ticket runs in its OWN worktree
(``.worktrees/<id>-<timestamp>`` on ``ticket/<id>``, created from ``origin/main``), never in the
shared checkout. The agent, the official gate, the commit and the delivery all happen there.
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import replace
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

# Ensure UTF-8 output on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.demands.models import UserTicket
from core.demands.store import DemandsStore
from core.line import agent_retry, cancellation, line_lock, local_cancel, run_outcome
from core.line.failure_taxonomy import classify, canonical_cause
from core.line.rebase_recovery import LEDGER_CONFLICT_FILES as _LEDGER_CONFLICT_FILES
from core.line.active_pull_request import PullRequestLookupError, find_active_pull_request
from core.line.agent_cli import (
    HARNESS_CAPABILITIES,
    AgentRequest,
    AgentResult,
    check_optional_mcp_servers,
    _run_bounded,
    headless_development_preamble,
    redact_secrets,
    run_agent,
    supports,
)
from core.line import (
    admission, gate_ram, grokbox_wake, stage_planning, stage_review, ticket_engine, ticket_extras, ticket_stages,
)
from core.line.stages import Stage, StageArtifactMissing, require_artifact
from core.line.diagnostics import failed_test_ids, redacted_head
from core.line.local_progress import ENV_RUN_ID, ENV_WARNED, ProgressPublisher, open_progress
from core.workflow import execution_registry
from core.models.registry import QUOTA_FLOOR_MIN
from core.line.operating_harness import (
    ProcessHarnessIdentity,
    detect_operating_harness,
    resolve_process_identity,
)
from core.line.routing import (
    _HARNESS_TO_PROVIDER,
    _default_quota_headroom,
    _resolve_role_ref,
    harness_cli_pin,
    load_routing_config,
    pick,
)
from core.line.stage_build import distill_log
from core.usage.history import history_path, read_history
from core.usage.ticket_cost import format_ticket_quota_summary, record_ticket_quota_cost
from core.roadmap.models import DeliveryStatus

if TYPE_CHECKING:
    from core.git.ticket_workspace import TicketWorkspace

logger = logging.getLogger("darkfac.run_ticket")

# The launcher asks the agent to edit files in the checkout, so the route must declare `write`.
DEVELOPMENT_MODE = "write"

# Exit code of a run cancelled by the owner (USR-166): the conventional 128 + SIGINT.
EXIT_CANCELLED = 130
# Upper bound of the official gate; it also lets a cancellation kill the gate's process tree.
GATE_TIMEOUT_S = 7200.0
# Upper bound of the delivery subprocess (gate, PR, CI wait, merge): same as the board's "presumed dead".
DELIVERY_TIMEOUT_S = 6 * 3600.0
# How many times the delivery phase reinvokes the agent in-place after a gate failure,
# before giving the ticket back with a resume command (USR-245). 2 reinvocations = 3 total attempts.
GATE_FIX_ATTEMPTS = 2
# Harnesses the in-place fix agent (USR-245) may be routed to; same set `_run()` offers development.
_DEV_HOST_CAPS: tuple[str, ...] = ("harness:claude", "harness:codex", "harness:grok", "harness:antigravity")
# Upper bound of one in-place fix-agent reinvocation (USR-245's `_invoke_fix_agent`); reported alongside
# every reinvocation in `attempts_log` (USR-249) the same way `GATE_TIMEOUT_S` are.
FIX_AGENT_TIMEOUT_S = 1800.0
# USR-375 S4: PLAN/REVIEW without an eligible route WAIT (route_wait semantics): the run ends with the
# fleet's requeue code (fleet_dispatcher.INFRA_EXIT_CODES), the ticket stays `planned` and is retried
# after the cooldown; never a hard failure.
EXIT_ROUTE_WAIT = 75
ROUTE_WAIT_MARKER = "harness_infra_error: route_wait"
# USR-375 S4: in-process attempts of PLAN and REVIEW for a transient `retry` outcome (agent hiccup).
PLAN_ATTEMPTS = 2


def _routing_complexity(ticket: UserTicket) -> Optional[str]:
    """Ticket `estimated_complexity` normalized for `pick(complexity=...)`; unknown/absent => None (USR-399)."""
    value = (ticket.estimated_complexity or "").lower().strip()
    return value if value in ("low", "medium", "high") else None


def estimate_ticket_size(ticket: UserTicket) -> tuple[str, list[str]]:
    """Classify ticket as 'small', 'medium', or 'large' based on complexity, criteria, and text volume (USR-113)."""
    reasons: list[str] = []
    complexity = (ticket.estimated_complexity or "").lower().strip()
    if complexity in ("large", "huge", "xl"):
        reasons.append(f"complexidade estimada declarada como '{complexity}'")

    criteria_count = len(ticket.acceptance_criteria)
    if criteria_count >= 5:
        reasons.append(f"elevado número de critérios de aceite ({criteria_count} critérios >= 5)")

    problem_len = len(ticket.problem_statement or "")
    if problem_len >= 1000:
        reasons.append(f"descrição do problema extensa ({problem_len} caracteres >= 1000)")

    total_text = problem_len + sum(len(c) for c in ticket.acceptance_criteria)
    if total_text >= 1500 and not reasons:
        reasons.append(f"volume textual total extenso ({total_text} caracteres >= 1500)")

    for tag in ticket.tags:
        clean = tag.lower().strip()
        if clean in ("epic", "size:large", "complex"):
            reasons.append(f"tag de escopo amplo '{clean}'")

    if reasons:
        return "large", reasons
    return complexity or "medium", []


_OVERRIDE_PATTERNS = [
    re.compile(r"\b(?:forcar|forçar|force)\b", re.IGNORECASE),
    re.compile(r"\bignorar\s+(?:cota|limite|quota)\b", re.IGNORECASE),
    re.compile(r"\b(?:sem\s+cota|cota\s+critica|cota\s+crítica)\b", re.IGNORECASE),
    re.compile(r"\b(?:allow[-_]critical[-_]quota|override)\b", re.IGNORECASE),
]


def check_explicit_override(prompt_text: Optional[str] = None, force_flag: bool = False) -> bool:
    """Check if the user explicitly authorized running below the 15% quota threshold."""
    if force_flag:
        return True
    if not prompt_text:
        return False
    return any(pattern.search(prompt_text) for pattern in _OVERRIDE_PATTERNS)


def inspect_quotas() -> dict[str, dict[str, Any]]:
    """Inspect current quota headroom across all registered harnesses."""
    quotas: dict[str, dict[str, Any]] = {}
    for harness, provider in _HARNESS_TO_PROVIDER.items():
        headroom = _default_quota_headroom(provider)
        rows = read_history(history_path(PROJECT_ROOT / ".factory" / "usage" / "providers", provider))
        latest = rows[-1] if rows else {}
        snapshot_file = PROJECT_ROOT / ".factory" / "usage" / "providers" / f"{provider}.json"
        if snapshot_file.is_file():
            try:
                snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                snapshot = {}
        else:
            snapshot = {}
        source = snapshot.get("adapter") or latest.get("adapter") or "sem fonte"
        checked_at = snapshot.get("checked_at") or latest.get("checked_at")
        try:
            from datetime import datetime, timezone
            age_seconds = max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))).total_seconds())
            age = f"{age_seconds / 60:.0f} min" if age_seconds < 3600 else f"{age_seconds / 3600:.1f} h"
        except (TypeError, ValueError):
            age = "idade desconhecida"
        raw = snapshot.get("raw_fields") or latest.get("raw_fields") or {}
        from core.usage.history import sanitize_raw
        raw = sanitize_raw(provider, raw)
        flags = snapshot.get("plausibility_flags") or latest.get("flags") or []
        # Unknown remains ineligible for the launch guard, while the report
        # labels it separately from a measured critical percentage. bool is not a percent.
        measured = _numeric_headroom(headroom)
        is_critical = measured is None or measured <= QUOTA_FLOOR_MIN
        quotas[harness] = {
            "provider": provider,
            "headroom": measured,
            "is_critical": is_critical,
            "status": "SEM MEDIDOR / SUSPEITA" if measured is None else ("CRÍTICO (<= 15%)" if is_critical else "SAUDÁVEL"),
            "source": source, "age": age, "raw_fields": raw, "flags": flags,
        }
    return quotas


def format_quota_report(quotas: dict[str, dict[str, Any]]) -> str:
    """Format human-readable quota report table."""
    lines = [
        "=" * 68,
        " [DARKFAC] Telemetria de Cotas em Tempo Real (Skill 19-run-ticket)",
        "=" * 68,
    ]
    for harness, info in sorted(quotas.items()):
        val_str = f"{info['headroom']:.1f}%" if info["headroom"] is not None else "DESCONHECIDO / STALE"
        raw = ", ".join(
            f"{key}={value}" + (" usado" if info.get("provider") == "xai" and key == "usagePercent" else "")
            for key, value in info.get("raw_fields", {}).items()
        ) or "sem leitura bruta"
        flags = "; ".join(info.get("flags", []))
        lines.append(f" - {harness:<12} ({info['provider']:<10}): {val_str:<10} [{info['status']}] "
                     f"[{info.get('source', 'sem fonte')}, {info.get('age', 'idade desconhecida')}, raw {raw}]"
                     + (f" ALERTA: {flags}" if flags else ""))
    lines.append("=" * 68)
    return "\n".join(lines)


def _format_optional(value: Any, empty: str = "-") -> str:
    return empty if value is None or value == "" else str(value)


def format_agent_failure(report: agent_retry.RetryReport) -> str:
    """Human-readable failure report: never empty, always harness/model/error kind/exit code/duration/stderr."""
    final = report.attempts[-1] if report.attempts else None
    if final is None and report.result is not None:
        final = agent_retry.AgentAttempt.from_result(0, report.result)
    lines = [
        "[FALHA NA EXECUÇÃO DO AGENTE] nenhuma tentativa concluiu com sucesso "
        f"({len(report.attempts)} tentativa(s), {report.total_duration_s}s no total)."
    ]
    if final is not None:
        stderr = final.stderr_tail.strip()
        lines += [
            f"  harness: {final.harness}",
            f"  modelo: {_format_optional(final.model, 'padrão')}",
            f"  error_kind: {_format_optional(final.error_kind)}",
            f"  exit_code: {_format_optional(final.exit_code, 'n/d')}",
            f"  duração: {final.duration_s}s",
            "  stderr (final):",
            *[f"    {line}" for line in (stderr.splitlines() if stderr else ["(vazio)"])],
            f"  saída do agente: {_format_optional(final.output_head.strip(), '(vazia)')}",
        ]
    if len(report.attempts) > 1:
        lines.append("  histórico:")
        lines += [
            f"    {a.number}. {a.harness}/{_format_optional(a.model, 'padrão')} error_kind={_format_optional(a.error_kind)} "
            f"exit_code={_format_optional(a.exit_code, 'n/d')} duração={a.duration_s}s"
            for a in report.attempts
        ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DarkFac Canonical Ticket Runner (Skill 19-run-ticket)")
    parser.add_argument("ticket_id", nargs="?", default=None, help="Ticket ID to run (e.g. USR-59)")
    parser.add_argument(
        "--harness", default=None,
        help=(
            "Explicitly requested harness (must support write mode: claude, codex, grok). "
            "On each plan slice the pin is kept only when that reading has a known headroom above 15%%; "
            "at or below the floor, or unknown, the fresh development pick decides. "
            "--force does not keep a harness that pick refuses. During the run, a pinned harness "
            "still does not fall through, except on harness_infra_error (USR-188)."
        ),
    )
    parser.add_argument("--force", action="store_true", help="Explicit override to allow running on a critical quota harness")
    parser.add_argument("--prompt", default="", help="User natural language prompt (checked for explicit override)")
    parser.add_argument("--create", action="store_true", help="Create a new ticket before running")
    parser.add_argument("--title", default="", help="Title for newly created ticket")
    parser.add_argument("--problem", default="", help="Problem statement for newly created ticket")
    parser.add_argument("--priority", type=int, default=0, help="Queue priority (larger values run first)")
    parser.add_argument("--criteria", nargs="*", default=[], help="Acceptance criteria for newly created ticket")
    parser.add_argument(
        "--non-goal",
        dest="non_goals",
        action="append",
        default=[],
        help="Explicit scope limit for newly created ticket (repeatable). Never invented: omit when unknown.",
    )
    parser.add_argument("--project", default="darkfac", help="Project identifier (default: darkfac)")
    parser.add_argument(
        "--channel", choices=("telegram", "hub", "chat"), default=None,
        help="With --create: channel of the owner demand (tag channel:<x>, read by the V0 proof). "
        "Default: none (no channel is inferred; factory-made tickets are not owner demands)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Inspect quotas and resolve route without modifying code")
    parser.add_argument("--skip-validation", action="store_true", help="Skip running runner.py --quick after development")
    parser.add_argument("--no-commit", action="store_true", help="Do not automatically commit after validation pass")
    parser.add_argument("--no-push", action="store_true", help="Do not automatically push to remote after validation pass")
    parser.add_argument("--json", action="store_true", help="Output raw JSON result")
    parser.add_argument(
        "--allow-grokbox-wake-email",
        action="store_true",
        help="Explicitly authorize the grokbox preflight to send its wake email",
    )
    parser.add_argument(
        "--queue-only",
        action="store_true",
        help="With --create: register the ticket in the development queue (control store, no PR) without running it",
    )
    parser.add_argument(
        "--allow-dirty-shared-checkout",
        action="store_true",
        help="Run even when the shared checkout has uncommitted changes of another ticket (they are never included)",
    )
    parser.add_argument(
        "--resume-delivery",
        nargs="?",
        const=True,
        default=None,
        metavar="TICKET_ID",
        help="Reaplicar rebase em origin/main, portão oficial e entrega para uma worktree já desenvolvida (USR-116)",
    )
    parser.add_argument(
        "--cancel",
        nargs="?",
        const=True,
        default=None,
        metavar="TICKET_ID",
        help="Cancelar o run_ticket em andamento deste ticket (grava o arquivo de controle; USR-166)",
    )
    parser.add_argument(
        "--worktree",
        default=None,
        help="Caminho da worktree para retomar entrega (padrão: busca automática da worktree ativa do ticket)",
    )
    parser.add_argument(
        "--fleet",
        action="store_true",
        default=False,
        help="Habilitar coordenacao na frota e reserva duravel de ciclo no host (USR-284)",
    )
    parser.add_argument(
        "--host-id",
        type=str,
        default=None,
        help="Identificador do host na frota (grokbox, notebook, desktop)",
    )
    parser.add_argument("--run-id", type=str, default=None, help="Identidade durável do run da frota")
    parser.add_argument("--recovery", action="store_true", help="Ativar limite global de uma reserva (recovery)")
    return parser


class UnknownProjectError(ValueError):
    """``--project`` names a project absent from the registry (USR-560)."""

    def __init__(self, project_id: str, known: list[str]) -> None:
        self.project_id = project_id
        self.known = known
        super().__init__(project_id)


def _build_ticket(args: argparse.Namespace, store: DemandsStore) -> UserTicket:
    """Build the next sequential planned ticket from CLI arguments."""
    if args.project != "darkfac":
        from core.projects.registry import get_project_registry

        registry = get_project_registry()
        if registry.get_project(args.project) is None:
            raise UnknownProjectError(args.project, [p.id for p in registry.list_projects()])
    return UserTicket(
        id=store.next_ticket_id(args.project),
        project_id=args.project,
        priority=args.priority,
        title=args.title,
        problem_statement=args.problem,
        core_journey=[args.problem] if args.problem else [],
        non_goals=[g.strip() for g in (getattr(args, "non_goals", None) or []) if g and g.strip()],
        acceptance_criteria=list(args.criteria),
        status=DeliveryStatus.PLANNED,
        tags=[f"channel:{channel}"] if (channel := _demand_channel(args)) else [],
    )


def _demand_channel(args: argparse.Namespace) -> Optional[str]:
    """Owner channel of a created ticket: only an explicit `--channel` (tickets made by the factory
    itself, defects and meta, never count as owner demands)."""
    return getattr(args, "channel", None)


def _queue_ticket_isolated(args: argparse.Namespace) -> Optional[UserTicket]:
    """Register a planned ticket in the control store (USR-343): no worktree, no PR, no merge."""
    from core.demands.queue_store import register_ticket

    ticket = _build_ticket(args, DemandsStore(PROJECT_ROOT / ".factory" / "demands" / "demands.json"))
    try:
        return register_ticket(ticket)
    except Exception as exc:  # noqa: BLE001 - reported to the caller as a failed registration
        logger.error("Queue registration of %s failed in the control store: %s", ticket.id, exc)
        return None


# Runtime state that git reports as modified in the shared checkout without being another
# ticket's work (tracked-but-ignored files, see USR-102): never a reason to refuse a run.
VOLATILE_STATE_PREFIXES: tuple[str, ...] = (
    ".factory/telegram/",
    ".factory/reports/",
    ".factory/usage/",
    ".factory/test_logs/",
    ".factory/tmp/",
    ".factory/pids/",
    ".factory/line_lock/",
    ".factory/local_cancel/",
    ".factory/executions/active/",
    ".factory/hub_availability.json",
)

# Evidencias de runtime das OA (capturas/logs/scripts gerados), nunca versionadas (USR-352).
_OA_EVIDENCE_RE = re.compile(r"^\.factory/owner_actions/OA-[^/]+\.(?:png|jsonl|ps1)$")


def is_runtime_artifact(path: str) -> bool:
    """True para arquivo gerado pela propria fabrica que nao conta como trabalho de outro ticket."""
    return path.startswith(VOLATILE_STATE_PREFIXES) or bool(_OA_EVIDENCE_RE.match(path))


LEDGER_RELATIVE = ".factory/demands/demands.json"


class SharedCheckoutDirty(RuntimeError):
    """The shared checkout holds uncommitted changes that belong to somebody else."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        shown = "\n".join(f"    {p}" for p in paths[:15])
        more = f"\n    ... (+{len(paths) - 15})" if len(paths) > 15 else ""
        super().__init__(
            "O checkout compartilhado tem alterações não commitadas de outro ticket/sessão:\n"
            f"{shown}{more}\n"
            "Cada ticket roda numa worktree própria e nada disso seria incluído no seu commit, mas "
            "rodar a partir de um checkout sujo esconde o trabalho de outra sessão. Commite ou descarte "
            "essas alterações, rode a partir da sua própria worktree, ou use --allow-dirty-shared-checkout "
            "para prosseguir assumindo o risco."
        )


def _resume_preserved_workspace(
    ticket: UserTicket, *, as_json: bool, cwd: Optional[Path] = None, base: str = "main"
) -> Optional[TicketWorkspace]:
    """Worktree an interrupted earlier attempt of this ticket left behind, or None (USR-225).

    A run that timed out keeps its worktree (and the agent's partial work); a second `run_ticket <ID>`
    must continue there instead of starting from scratch in a new worktree. A classified BUILD
    checkpoint's exact eligible worktree takes precedence; otherwise the most recent preserved
    worktree with work is reused. The others are only listed. Lookup failures never block a fresh start.
    """
    from core.git.ticket_workspace import find_preserved_workspaces

    preferred_build_path: Optional[Path] = None
    try:
        from core.line.stages import BUILD_FILE, BuildReport

        artifact_ws = ticket_engine.run_workspace(ticket)
        checkpoint_path = ticket_engine.workspace.context_dir(artifact_ws) / BUILD_FILE
        raw_checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        checkpoint = BuildReport.model_validate(raw_checkpoint)
        # A classified BUILD checkpoint names the only worktree whose candidate digest it proves.
        # Prefer that exact registered worktree even if another attempt is newer, or if the first
        # slice has not written files yet and the worktree is otherwise clean.
        if (
            checkpoint.ticket_id in ("", ticket.id)
            and checkpoint.plan_digest
            and checkpoint.candidate_digest
            and checkpoint.worktree
        ):
            preferred_build_path = Path(checkpoint.worktree)
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        # The stage validator below reports malformed evidence with the canonical cause. Workspace
        # discovery must still be able to preserve any independently useful in-flight worktree.
        logger.debug("BUILD checkpoint cannot select a worktree for %s: %s", ticket.id, exc)

    try:
        lookup = find_preserved_workspaces(
            ticket.id, cwd=cwd or PROJECT_ROOT, base=base, ignore_paths=(LEDGER_RELATIVE,),
            preferred_path=preferred_build_path,
        )
    except Exception as exc:  # noqa: BLE001 - a lookup problem falls back to a new worktree
        logger.warning("Could not look for a preserved worktree of %s: %s", ticket.id, exc)
        return None
    for note in lookup.notes:
        logger.info("Preserved-worktree candidate skipped: %s", note)
    chosen = lookup.chosen
    if chosen is None:
        return None
    logger.info("Reusing preserved worktree %s for %s", chosen.workspace.path, ticket.id)
    if not as_json:
        print(
            f"[+] Reaproveitando a worktree preservada de uma tentativa anterior: {chosen.workspace.path} "
            f"(branch {chosen.workspace.branch}; {len(chosen.changed_paths)} arquivo(s) alterado(s), "
            f"{chosen.commits_ahead} commit(s) fora da base)",
            file=sys.stderr,
        )
        for other in lookup.others:
            print(
                f"[i] Outra worktree preservada do mesmo ticket (nao usada, nada foi apagado): {other.workspace.path} "
                f"({len(other.changed_paths)} arquivo(s), {other.commits_ahead} commit(s))",
                file=sys.stderr,
            )
    return chosen.workspace


def _prepare_workspace(args: argparse.Namespace, ticket: UserTicket) -> TicketWorkspace:
    """Refuse a dirty shared checkout, then create the ticket's own worktree from origin/main (USR-69).

    The ticket row is copied into the worktree's ledger when origin/main does not have it yet
    (a ticket created by this very run), so the implementation commit carries it.
    """
    from core.git.ticket_workspace import create_workspace, shared_checkout_dirty_paths

    if ticket.project_id != "darkfac":
        from core.projects.registry import get_project_registry
        from core.projects.ticket_execution import project_checkout, setup_project

        project = get_project_registry().get_project(ticket.project_id)
        if project is None:
            raise RuntimeError(f"Projeto '{ticket.project_id}' não existe em .factory/projects.json")
        if not project.commands.validate_cmds:
            raise RuntimeError(
                f"Projeto {project.id} não declara commands.validate. Execute o Project Adoption Gateway "
                "(skill 07) no onboarding e declare comandos de validação antes de executar tickets."
            )
        project_root = project_checkout(project)
        workspace = _resume_preserved_workspace(
            ticket, as_json=bool(getattr(args, "json", False)), cwd=project_root, base=project.default_branch
        )
        if workspace is not None:
            # Reused worktree: setup already ran and the previous attempt's commits/diff stay intact.
            return workspace
        workspace = create_workspace(ticket.id, cwd=project_root, base=project.default_branch)
        setup = setup_project(project, workspace.path)
        if not setup.ok:
            from core.git.ticket_workspace import cleanup

            cleanup(workspace.path, workspace.main_root)
            raise RuntimeError(f"commands.setup do projeto {project.id} falhou:\n{setup.combined_output}")
        # External repositories do not carry DarkFac's central demand ledger.
        return workspace

    # A prior attempt's eligible worktree is already isolated from the shared checkout. Resume it
    # before checking the checkout: the latter may have unrelated user edits that must remain intact.
    workspace = _resume_preserved_workspace(ticket, as_json=bool(getattr(args, "json", False)))
    if workspace is not None:
        ledger = DemandsStore(workspace.path / ".factory" / "demands" / "demands.json")
        if ledger.get_ticket(ticket.id) is None:
            ledger.save_ticket(ticket)
        return workspace

    if not args.allow_dirty_shared_checkout:
        dirty = [
            p
            for p in shared_checkout_dirty_paths(PROJECT_ROOT, ignore_prefixes=VOLATILE_STATE_PREFIXES)
            if not is_runtime_artifact(p)
        ]
        if dirty:
            raise SharedCheckoutDirty(dirty)
    workspace = create_workspace(ticket.id, cwd=PROJECT_ROOT)
    is_new_workspace = True
    ledger = DemandsStore(workspace.path / ".factory" / "demands" / "demands.json")
    generated_discard_hashes: dict[str, str] = {}
    if ledger.get_ticket(ticket.id) is None:
        ledger.save_ticket(ticket)
        if is_new_workspace:
            ledger_path = workspace.path / LEDGER_RELATIVE
            generated_discard_hashes[LEDGER_RELATIVE] = hashlib.sha256(ledger_path.read_bytes()).hexdigest()
    return replace(workspace, discard_path_hashes=generated_discard_hashes)


def _publish_admission_receipt(ticket: UserTicket, workspace: TicketWorkspace) -> Path:
    """Atomically publish this launch's admission after routing and worktree selection (USR-520 T1)."""
    receipt_dir = PROJECT_ROOT / ".factory" / "tmp" / "launch_receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt_id = os.environ.get("DARKFAC_LAUNCH_RECEIPT_ID") or uuid.uuid4().hex
    receipt_path = receipt_dir / f"{receipt_id}.json"
    payload = {
        "ticket": ticket.id,
        "pid": os.getpid(),
        "worktree": str(workspace.path.resolve()),
        "launch_id": receipt_id,
    }
    fd, temporary_name = tempfile.mkstemp(prefix=f".{receipt_id}-", suffix=".tmp", dir=receipt_dir)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as receipt_file:
            json.dump(payload, receipt_file, ensure_ascii=False, sort_keys=True)
            receipt_file.write("\n")
            receipt_file.flush()
            os.fsync(receipt_file.fileno())
        # Hard-link creation is atomic and fails if a same-name receipt already exists.
        os.link(temporary_path, receipt_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return receipt_path


def _discard_untouched_workspace(workspace: TicketWorkspace) -> bool:
    """Remove a worktree/branch the agent never changed (a failed run leaves nothing behind)."""
    from core.git.autonomy import GitAutonomyManager, _run_git
    from core.git.ticket_workspace import cleanup

    mgr = GitAutonomyManager(workspace.main_root)
    head = _run_git(["rev-parse", "HEAD"], cwd=workspace.path).stdout.strip()
    if not head or head != workspace.base_sha:
        return False
    # The ledger row of a ticket created by this very run is the only change the harness itself makes.
    if [p for p in mgr.changed_paths(workspace.path) if p != LEDGER_RELATIVE]:
        return False
    if not cleanup(
        workspace.path,
        workspace.main_root,
        discard_path_hashes=workspace.discard_path_hashes,
    ).removed:
        return False
    _run_git(["branch", "-D", workspace.branch], cwd=workspace.main_root)
    return True


def _report_workspace_fate(workspace: TicketWorkspace, as_json: bool) -> None:
    """After a failed agent run: drop the worktree if untouched, otherwise say where the work is."""
    try:
        discarded = _discard_untouched_workspace(workspace)
    except Exception as exc:  # cleanup must never mask the agent failure
        logger.warning("Could not inspect/discard %s: %s", workspace.path, exc)
        discarded = False
    if as_json:
        return
    if discarded:
        print(f"[i] Worktree sem alterações removida: {workspace.path}", file=sys.stderr)
    else:
        print(f"[i] Worktree preservada para diagnóstico: {workspace.path}", file=sys.stderr)


def rebase_on_origin_main(cwd: Path, keep_conflict: bool = False) -> tuple[bool, list[str], str]:
    """Rebase current branch on origin/main with automatic conflict cleanup (USR-116).

    Returns (ok, conflict_files, message).
    If a conflict occurs, unmerged files are parsed and the rebase is cleanly aborted.
    """
    from core.git.autonomy import _run_git

    if not _restore_interrupted_replay(cwd):
        return False, [], "interrupted_replay_restore_failed"
    if _rebase_in_progress(cwd):
        conflicts = _unmerged_files(cwd)
        return False, conflicts, "rebase already in progress; continuing preserved worktree state"

    _run_git(["fetch", "origin", "main"], cwd=cwd)
    remote_ref = "origin/main"
    if _run_git(["rev-parse", "--verify", remote_ref], cwd=cwd).returncode != 0:
        if _run_git(["rev-parse", "--verify", "main"], cwd=cwd).returncode == 0:
            remote_ref = "main"
        else:
            return True, [], "no base branch found"

    is_anc = _run_git(["merge-base", "--is-ancestor", remote_ref, "HEAD"], cwd=cwd)
    if is_anc.returncode == 0:
        return True, [], "already up to date"

    rebase = _run_git(["rebase", remote_ref], cwd=cwd)
    if rebase.returncode == 0:
        return True, [], "rebased successfully"

    # Conflict occurred
    diff_u = _run_git(["diff", "--name-only", "--diff-filter=U"], cwd=cwd)
    conflict_files = [f.strip() for f in diff_u.stdout.splitlines() if f.strip()]
    if not keep_conflict:
        _run_git(["rebase", "--abort"], cwd=cwd)
    return False, conflict_files, rebase.stderr.strip() or rebase.stdout.strip()


def rebase_on_project_base(cwd: Path, base: str, keep_conflict: bool = False) -> tuple[bool, list[str], str]:
    """Synchronize a client ticket branch with the project's registered default branch."""
    from core.git.autonomy import _run_git

    if not _restore_interrupted_replay(cwd):
        return False, [], "interrupted_replay_restore_failed"
    if _rebase_in_progress(cwd):
        conflicts = _unmerged_files(cwd)
        return False, conflicts, "rebase already in progress; continuing preserved worktree state"

    _run_git(["fetch", "origin", base], cwd=cwd)
    remote_ref = f"origin/{base}"
    if _run_git(["rev-parse", "--verify", remote_ref], cwd=cwd).returncode != 0:
        return False, [], f"base registrada não encontrada: {remote_ref}"
    if _run_git(["merge-base", "--is-ancestor", remote_ref, "HEAD"], cwd=cwd).returncode == 0:
        return True, [], "already up to date"
    rebase = _run_git(["rebase", remote_ref], cwd=cwd)
    if rebase.returncode == 0:
        return True, [], "rebased successfully"
    diff_u = _run_git(["diff", "--name-only", "--diff-filter=U"], cwd=cwd)
    conflicts = [f.strip() for f in diff_u.stdout.splitlines() if f.strip()]
    if not keep_conflict:
        _run_git(["rebase", "--abort"], cwd=cwd)
    return False, conflicts, rebase.stderr.strip() or rebase.stdout.strip()


# USR-412: ledgers regenerated by the factory itself; on a rebase conflict origin/main's copy wins.
_LEDGER_CONFLICT_FILES = frozenset({
    ".factory/demands/demands.json", ".factory/owner_actions/owner_actions.json", "docs/FASE_ATUAL.md",
})


def _rebase_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Git for an in-progress rebase. ``GIT_EDITOR`` from the parent must not block ``--continue``."""
    from core.git.autonomy import _win_kwargs

    env = os.environ.copy()
    # ``true`` is not reliably available in the Git for Windows shell. The
    # POSIX no-op builtin is portable there and prevents --continue from
    # waiting for an interactive commit-message editor.
    env["GIT_EDITOR"] = ":"
    env["GIT_SEQUENCE_EDITOR"] = ":"
    return subprocess.run(
        ["git", "-c", "core.editor=:", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **_win_kwargs(),
    )


def _unmerged_files(cwd: Path) -> list[str]:
    from core.git.autonomy import _run_git

    out = _run_git(["diff", "--name-only", "--diff-filter=U"], cwd=cwd).stdout
    return [f.strip() for f in out.splitlines() if f.strip()]


def _reapply_ticket_row(ledger: Path, ticket: UserTicket) -> None:
    """Put the ticket's own row back after taking origin/main's ledger (USR-475)."""
    try:
        parsed = json.loads(ledger.read_text(encoding="utf-8"))
        if not (isinstance(parsed, list) or (isinstance(parsed, dict) and isinstance(parsed.get("demands"), list))):
            return
        DemandsStore(ledger).save_ticket(ticket)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("Linha de %s nao reaplicada no ledger: %s", ticket.id, exc)


def _rebase_in_progress(cwd: Path) -> bool:
    """True when a prior process left the worktree inside a rebase."""
    from core.git.autonomy import _run_git

    git_dir = Path(_run_git(["rev-parse", "--git-dir"], cwd=cwd).stdout.strip())
    git_dir = git_dir if git_dir.is_absolute() else cwd / git_dir
    return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()


def _continue_rebase_taking_ledgers(cwd: Path, ticket: Optional[UserTicket] = None) -> list[str]:
    """Resolve ledger-only conflicts with origin/main's version and continue; return the files still conflicted.

    During a rebase `--ours` is the branch being rebased onto (origin/main). Empty list = rebase finished.
    """
    from core.git.autonomy import _run_git

    git_dir = Path(_run_git(["rev-parse", "--git-dir"], cwd=cwd).stdout.strip())
    git_dir = git_dir if git_dir.is_absolute() else cwd / git_dir
    for _ in range(200):  # one iteration per replayed commit
        if not ((git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()):
            return []
        conflicts = _unmerged_files(cwd)
        for name in conflicts:
            if name in _LEDGER_CONFLICT_FILES:
                _run_git(["checkout", "--ours", "--", name], cwd=cwd)
                if name == LEDGER_RELATIVE and ticket is not None:
                    _reapply_ticket_row(cwd / name, ticket)
                _run_git(["add", "--", name], cwd=cwd)
        remaining = [f for f in conflicts if f not in _LEDGER_CONFLICT_FILES]
        if remaining:
            return remaining
        cont = _rebase_git(cwd, "rebase", "--continue")
        if cont.returncode != 0 and not _unmerged_files(cwd):
            # Skip only an empty replay (ledger taken from origin/main). A non-empty
            # resolution must stay; skipping it would drop the candidate commit.
            if _run_git(["diff", "--cached", "--quiet"], cwd=cwd).returncode != 0:
                logger.warning("rebase --continue falhou com resolucao nao vazia: %s", cont.stderr.strip())
                return ["<rebase nao concluiu>"]
            if _rebase_git(cwd, "rebase", "--skip").returncode != 0:
                return ["<rebase nao concluiu>"]
    return ["<rebase nao concluiu>"]


def _abort_rebase(cwd: Path) -> None:
    from core.git.autonomy import _run_git

    _run_git(["rebase", "--abort"], cwd=cwd)


_REPLAY_MARKER = "darkfac-replay-candidate"


def _try_cherry_pick_ticket_commits(
    ticket: UserTicket, cwd: Path, *, route: Optional[tuple[str, str]] = None,
    reserve_inference: Optional[Callable[[], bool]] = None,
) -> tuple[bool, list[str], str, bool]:
    """Replay a small ticket diff on the current rebase base, resolving only its own paths.

    The candidate SHA is retained until the replay completes, so a failed attempt can restore
    the original branch exactly. The boolean indicates whether this bounded path was eligible.
    """
    from core.git.autonomy import _run_git

    git_dir = Path(_run_git(["rev-parse", "--git-dir"], cwd=cwd).stdout.strip())
    if not git_dir.is_absolute():
        git_dir = cwd / git_dir
    rebase_dir = git_dir / "rebase-merge"
    if not rebase_dir.is_dir():
        rebase_dir = git_dir / "rebase-apply"
    try:
        candidate = (rebase_dir / "orig-head").read_text(encoding="utf-8").strip()
        upstream = (rebase_dir / "onto").read_text(encoding="utf-8").strip()
    except OSError:
        return False, [], "", False
    if not candidate or not upstream:
        return False, [], "", False

    base_result = _run_git(["merge-base", upstream, candidate], cwd=cwd)
    if base_result.returncode != 0:
        return False, [], "", False
    base = base_result.stdout.strip()
    commits_result = _run_git(["rev-list", "--reverse", f"{base}..{candidate}"], cwd=cwd)
    if commits_result.returncode != 0:
        return False, [], "", False
    commits = [sha.strip() for sha in commits_result.stdout.splitlines() if sha.strip()]
    if not commits or len(commits) > 2:
        return False, [], "", False
    paths_result = _run_git(["diff", "--name-only", "-z", base, candidate], cwd=cwd)
    if paths_result.returncode != 0:
        return False, [], "", False
    ticket_paths = sorted({path for path in paths_result.stdout.split("\0") if path})
    if not ticket_paths:
        return False, [], "", False
    if set(ticket_paths) & _LEDGER_CONFLICT_FILES:
        return False, [], "", False
    from core.orchestrator.guard import audit_paths

    if any(audit_paths([path]) for path in ticket_paths):
        return False, [], "", False

    # Persist the candidate before leaving the rebase: a crash mid-replay is restored by
    # _restore_interrupted_replay on the next delivery instead of keeping a partial HEAD.
    marker = git_dir / _REPLAY_MARKER
    marker.write_text(candidate, encoding="utf-8")

    def restore(paths: list[str], reason: str) -> tuple[bool, list[str], str, bool]:
        _run_git(["cherry-pick", "--abort"], cwd=cwd)
        if _run_git(["reset", "--hard", candidate], cwd=cwd).returncode == 0:
            marker.unlink(missing_ok=True)
        else:  # keep the marker so the next delivery restores the candidate before anything else
            reason = f"{reason}+candidate_restore_failed"
        return False, paths, reason, True

    _abort_rebase(cwd)
    if _run_git(["reset", "--hard", upstream], cwd=cwd).returncode != 0:
        return restore(ticket_paths, "cherry_pick_reset_failed")

    agent_used = False
    for commit in commits:
        picked = _run_git(["cherry-pick", commit], cwd=cwd)
        if picked.returncode == 0:
            continue
        conflicts = _unmerged_files(cwd)
        if not conflicts or any(path not in ticket_paths for path in conflicts):
            return restore(conflicts or ticket_paths, "cherry_pick_conflict_outside_ticket_diff")
        if agent_used:
            # One inference per fingerprint: a second conflicting commit is not resolved here.
            return restore(conflicts, "rebase_conflict_recovery_exhausted")

        chosen_route = route or _rebase_development_route(ticket)
        if chosen_route is None:
            return restore(conflicts, "cherry_pick_conflict_no_route")

        try:
            reserved = reserve_inference() if reserve_inference is not None else True
        except Exception as exc:  # noqa: BLE001 - never launch an untracked model attempt
            logger.warning("cherry-pick inference reservation failed for %s: %s", ticket.id, exc)
            reserved = False
        if not reserved:
            return restore(conflicts, "rebase_conflict_inference_already_spent")
        agent_used = True

        allowed_paths = set(ticket_paths)
        feedback = (
            f"Resolva o cherry-pick do ticket {ticket.id} sobre origin/main.\n"
            "Escopo permitido: somente arquivos que pertencem ao diff deste ticket.\n"
            f"Arquivos do diff do ticket: {', '.join(ticket_paths)}\n"
            f"Arquivos em conflito agora: {', '.join(conflicts)}\n"
            "Nao altere nenhum outro arquivo, nao crie commits e nao execute cherry-pick --continue/--abort. "
            "Resolva os marcadores e deixe os arquivos resolvidos staged com git add."
        )
        try:
            _invoke_fix_agent(cwd, ticket, "rebase-conflito", feedback, route=chosen_route)
        except Exception as exc:  # noqa: BLE001 - always leave the ticket branch recoverable
            logger.warning("cherry-pick conflict resolution failed for %s: %s", ticket.id, exc)
            return restore(conflicts, "cherry_pick_resolution_failed")
        status = _run_git(["status", "--porcelain", "-z"], cwd=cwd)
        changed_paths: set[str] = set()
        entries = status.stdout.split("\0")
        for entry in entries:
            if len(entry) >= 4:
                changed_paths.add(entry[3:])
        unresolved = _unmerged_files(cwd)
        marker_paths = [
            path for path in conflicts
            if (cwd / path).is_file()
            and "<<<<<<<" in (cwd / path).read_text(encoding="utf-8", errors="replace")
        ]
        if changed_paths - allowed_paths or unresolved or marker_paths:
            # Same failure vocabulary as the rebase path: an untouched conflict exhausts the
            # recovery, staged markers are rejected, anything else is out of the ticket scope.
            reason = (
                "rebase_conflict_recovery_exhausted" if unresolved
                else "rebase_conflict_unresolved_markers" if marker_paths
                else "cherry_pick_resolution_out_of_scope"
            )
            return restore(sorted(set(conflicts + unresolved + marker_paths)), reason)

        for path in conflicts:
            _run_git(["add", "--", path], cwd=cwd)
        if _rebase_git(cwd, "cherry-pick", "--continue").returncode != 0:
            return restore(conflicts, "cherry_pick_continue_failed")

    marker.unlink(missing_ok=True)
    logger.info("rebase recovered for %s by replaying %d ticket commit(s)", ticket.id, len(commits))
    return True, [], "rebased successfully", True


def _restore_interrupted_replay(cwd: Path) -> bool:
    """Put the ticket branch back on its candidate if a cherry-pick replay was interrupted.

    Returns False only when a replay marker exists and the candidate could not be restored.
    """
    from core.git.autonomy import _run_git

    git_dir_text = _run_git(["rev-parse", "--git-dir"], cwd=cwd).stdout.strip()
    if not git_dir_text:
        return True
    git_dir = Path(git_dir_text)
    if not git_dir.is_absolute():
        git_dir = cwd / git_dir
    marker = git_dir / _REPLAY_MARKER
    try:
        candidate = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return True
    _run_git(["cherry-pick", "--abort"], cwd=cwd)
    if candidate and _run_git(["reset", "--hard", candidate], cwd=cwd).returncode == 0:
        marker.unlink(missing_ok=True)
        logger.warning("interrupted cherry-pick replay restored to candidate %s in %s", candidate[:12], cwd)
        return True
    logger.error("interrupted cherry-pick replay could not be restored in %s; marker kept", cwd)
    return False


def _default_rebase_resume(ticket: UserTicket, cwd: Path) -> str:
    return (
        f"python C:\\dev\\DarkFac\\run_ticket.py --resume-delivery {ticket.id} "
        f"--worktree {cwd}"
    )


def _registered_ticket_rebase_worktree(ticket: UserTicket, cwd: Path) -> bool:
    """Require the recorded ticket branch in Git's worktree registry before recovery."""
    from core.git.ticket_workspace import list_worktrees, main_checkout_root

    slug = str(ticket.id).strip().lower()
    expected = f"ticket/{slug}"
    try:
        entries = list_worktrees(main_checkout_root(cwd))
        target = cwd.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    registered = False
    branch = ""
    for entry in entries:
        path = entry.get("worktree", "")
        if not path:
            continue
        try:
            if Path(path).resolve() == target:
                registered = True
                branch = entry.get("branch", "").removeprefix("refs/heads/").lower()
                break
        except OSError:
            continue
    if not registered:
        return False
    if not branch:
        # Git detaches HEAD while replaying commits. The worktree's own rebase
        # metadata still names the registered ticket branch during that interval.
        from core.git.autonomy import _run_git

        git_dir = Path(_run_git(["rev-parse", "--git-dir"], cwd=cwd).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = cwd / git_dir
        rebase_dir = git_dir / "rebase-merge"
        if not rebase_dir.is_dir():
            rebase_dir = git_dir / "rebase-apply"
        head_name = rebase_dir / "head-name"
        try:
            branch = head_name.read_text(encoding="utf-8").strip().removeprefix("refs/heads/").lower()
        except OSError:
            return False
    return branch == expected or branch.startswith(expected + "-")


def resolve_rebase_conflict(
    ticket: UserTicket,
    cwd: Path,
    conflict_files: list[str],
    msg: str,
    resume_command: str = "",
    *,
    _recovery_steps: int = 0,
) -> tuple[bool, list[str], str]:
    """Settle a rebase left in progress (USR-412, USR-475).

    Ledgers take origin/main. Compatible technical hunks keep both sides with no model
    call. Anything still open gets at most one inference for that fingerprint, and only
    when a development route exists. The rebase is then aborted, the candidate stays,
    and a technical hold is recorded. This never marks ``waiting_human``.
    """
    global _rebase_fix_skipped_no_route

    from core.line.rebase_recovery import (
        conflict_fingerprint,
        conflict_marker_baseline,
        recovery_store,
        repair_compatible_conflicts,
        unresolved_conflict_markers,
    )

    remaining = _unmerged_files(cwd) or list(conflict_files)
    if _rebase_in_progress(cwd) or any(f in _LEDGER_CONFLICT_FILES for f in remaining):
        resolved_remaining = _continue_rebase_taking_ledgers(cwd, ticket)
        if not resolved_remaining:
            return True, [], "rebased successfully"
        remaining = resolved_remaining

    try:
        fingerprint = conflict_fingerprint(
            ticket,
            cwd,
            remaining,
            evidence={"reported_conflicts": sorted(set(conflict_files))},
        )
        store = recovery_store()
        state = store.rebase_recovery_state(fingerprint)
    except Exception as exc:  # noqa: BLE001 - a dark store must not launch an unbounded repair
        logger.warning("rebase recovery unavailable for %s: %s", ticket.id, exc)
        _abort_rebase(cwd)
        return False, remaining, msg

    def technical_failure(reason: str) -> tuple[bool, list[str], str]:
        _abort_rebase(cwd)
        resume = resume_command or _default_rebase_resume(ticket, cwd)
        persisted: dict[str, Any] = {}
        try:
            persisted = store.record_rebase_technical_hold(
                fingerprint,
                cause="rebase_conflict",
                resume_command=resume,
            )
        except Exception as exc:  # noqa: BLE001 - preserve worktree even if the state store is unavailable
            logger.warning("could not record rebase technical hold for %s: %s", ticket.id, exc)
        try:
            from core.line.failure_alerts import notify_deterministic_failure

            files = ", ".join(sorted(remaining)[:8]) or "rebase state"
            notify_deterministic_failure(
                ticket.id,
                "rebase_conflict",
                f"fingerprint:{fingerprint.sha256}",
                phase="delivery",
                attempts=int((persisted or state or {}).get("inferred") or 0),
                next_step=(
                    f"Recovery stopped ({reason[:180]}). Inspect {files} in {cwd} and resume with: {resume}"
                ),
                transition="technical_hold",
            )
        except Exception as exc:  # noqa: BLE001 - notification failure must not mask the technical hold
            logger.warning("could not notify technical rebase hold for %s: %s", ticket.id, exc)
        return False, remaining, reason

    if not _registered_ticket_rebase_worktree(ticket, cwd):
        return technical_failure("rebase_worktree_unregistered_or_ticket_branch_mismatch")

    if _recovery_steps >= 8:
        return technical_failure("rebase_conflict_recovery_attempt_limit:8")

    result = str((state or {}).get("recovery_result") or "")
    if result in {"technical_hold", "interrupted"}:
        return technical_failure(
            f"rebase_conflict_recovery_exhausted:{fingerprint.sha256[:16]}"
        )
    if result == "resolved":
        remaining = _continue_rebase_taking_ledgers(cwd, ticket)
        if not remaining:
            return True, [], "rebased successfully"
        return technical_failure(
            f"rebase_conflict_recovery_incomplete:{fingerprint.sha256[:16]}"
        )
    if state and not result:
        # A restart found a reservation without an outcome. Retrying this exact input
        # could repeat deterministic work or another harness call, so fail closed.
        return technical_failure(
            f"rebase_conflict_recovery_interrupted:{fingerprint.sha256[:16]}"
        )

    if not state:
        try:
            claimed = store.begin_rebase_recovery(fingerprint)
            if not claimed:
                state = store.rebase_recovery_state(fingerprint)
        except Exception as exc:  # noqa: BLE001 - no recovery without a durable attempt cap
            logger.warning("rebase recovery attempt could not be reserved for %s: %s", ticket.id, exc)
            return technical_failure(f"rebase_recovery_store_unavailable:{type(exc).__name__}")
        if not claimed:
            # A concurrent process or a restart saw the same fingerprint first. Do not race it.
            return technical_failure(f"rebase_recovery_already_claimed:{fingerprint.sha256[:16]}")
        replay_ok, replay_files, replay_reason, replay_eligible = _try_cherry_pick_ticket_commits(
            ticket, cwd, reserve_inference=lambda: store.reserve_rebase_inference(fingerprint),
        )
        if replay_eligible:
            if replay_ok:
                try:
                    store.record_rebase_recovery_result(fingerprint, result="resolved")
                except Exception as exc:  # noqa: BLE001 - the cherry-pick already completed safely
                    logger.warning("could not persist cherry-pick recovery for %s: %s", ticket.id, exc)
                return True, [], replay_reason
            if replay_reason == "cherry_pick_conflict_no_route":
                # The candidate was restored by the bounded replay helper. Keep
                # this fingerprint retryable when a development route becomes
                # available; route exhaustion is not a technical failure.
                _rebase_fix_skipped_no_route = True
                try:
                    store.record_rebase_recovery_result(fingerprint, result="route_wait")
                except Exception as exc:  # noqa: BLE001 - retain the conflict for the next eligible route
                    logger.warning("could not persist rebase route wait for %s: %s", ticket.id, exc)
                return False, replay_files or remaining, (
                    f"rebase_conflict_route_wait:{fingerprint.sha256[:16]}"
                )
            return technical_failure(
                f"{replay_reason}:{','.join(sorted(set(replay_files)))}"
            )
        try:
            repair_compatible_conflicts(cwd)
            remaining = _continue_rebase_taking_ledgers(cwd, ticket)
        except Exception as exc:  # noqa: BLE001 - recovery failure stays technical and bounded
            logger.warning("deterministic rebase repair failed for %s: %s", ticket.id, exc)
            remaining = _unmerged_files(cwd) or remaining
        if not remaining:
            try:
                store.record_rebase_recovery_result(fingerprint, result="resolved")
            except Exception as exc:  # noqa: BLE001 - a finished rebase stays finished
                logger.warning("could not persist deterministic rebase result for %s: %s", ticket.id, exc)
            return True, [], "rebased successfully"
        next_fingerprint = conflict_fingerprint(
            ticket, cwd, remaining, evidence={"reported_conflicts": sorted(set(remaining))},
        )
        if next_fingerprint.sha256 != fingerprint.sha256:
            try:
                store.record_rebase_recovery_result(fingerprint, result="resolved")
            except Exception as exc:  # noqa: BLE001 - do not repeat the previous conflict's repair
                logger.warning("could not persist resolved rebase step for %s: %s", ticket.id, exc)
                return technical_failure("rebase_recovery_store_unavailable:result_write")
            return resolve_rebase_conflict(
                ticket, cwd, remaining, msg, resume_command, _recovery_steps=_recovery_steps + 1,
            )

    # Protected files can only be changed through the signed owner authorization flow.
    # Never include them in a development harness prompt.
    from core.orchestrator.guard import audit_paths

    protected = [path for path in remaining if audit_paths([path])]
    if protected:
        return technical_failure("protected_path_conflict:" + ",".join(sorted(protected)))

    route = _rebase_development_route(ticket)
    if route is None:
        _rebase_fix_skipped_no_route = True
        try:
            store.record_rebase_recovery_result(fingerprint, result="route_wait")
        except Exception as exc:  # noqa: BLE001 - retain the same fingerprint for the next eligible route
            logger.warning("could not persist rebase route wait for %s: %s", ticket.id, exc)
        _abort_rebase(cwd)
        return False, remaining, f"rebase_conflict_route_wait:{fingerprint.sha256[:16]}"

    try:
        reserved = store.reserve_rebase_inference(fingerprint)
    except Exception as exc:  # noqa: BLE001 - never launch an untracked model attempt
        logger.warning("rebase inference reservation failed for %s: %s", ticket.id, exc)
        return technical_failure(f"rebase_recovery_store_unavailable:{type(exc).__name__}")
    if not reserved:
        return technical_failure(f"rebase_conflict_inference_already_spent:{fingerprint.sha256[:16]}")

    try:
        marker_baseline = conflict_marker_baseline(cwd, remaining)
    except Exception as exc:  # noqa: BLE001 - do not ask a harness to work without validation inputs
        return technical_failure(f"rebase_conflict_validation_unavailable:{type(exc).__name__}")
    _rebase_fix_skipped_no_route = False
    _invoke_fix_agent(
        cwd, ticket, "rebase-conflito",
        "O rebase da branch em origin/main parou com conflito (rebase em andamento nesta worktree). "
        "Arquivos em conflito:\n" + "\n".join(f"- {f}" for f in remaining)
        + "\nMantenha as duas alteracoes quando forem adicoes compativeis. "
        "Resolva os marcadores e execute `git add` em cada arquivo resolvido. "
        "Nao execute `git rebase --continue` nem `git rebase --abort`; o controlador valida "
        "os arquivos resolvidos antes de continuar o rebase.",
        route=route,
    )
    still_unmerged = set(_unmerged_files(cwd))
    resolved_paths = [path for path in remaining if path not in still_unmerged]
    marker_paths = unresolved_conflict_markers(cwd, resolved_paths, marker_baseline)
    if marker_paths:
        return technical_failure(
            "rebase_conflict_unresolved_markers:" + ",".join(sorted(marker_paths))
        )
    try:
        remaining = _continue_rebase_taking_ledgers(cwd, ticket)
    except Exception as exc:  # noqa: BLE001 - keep any post-agent failure bounded and actionable
        logger.warning("rebase continuation failed for %s: %s", ticket.id, exc)
        return technical_failure(f"rebase_conflict_continue_failed:{type(exc).__name__}")
    if not remaining:
        try:
            store.record_rebase_recovery_result(fingerprint, result="resolved")
        except Exception as exc:  # noqa: BLE001 - the rebase itself is already safely complete
            logger.warning("could not record resolved rebase recovery for %s: %s", ticket.id, exc)
        return True, [], "rebased successfully"

    next_fingerprint = conflict_fingerprint(
        ticket, cwd, remaining, evidence={"reported_conflicts": sorted(set(remaining))},
    )
    if next_fingerprint.sha256 != fingerprint.sha256:
        try:
            store.record_rebase_recovery_result(fingerprint, result="resolved")
        except Exception as exc:  # noqa: BLE001 - do not rerun a completed conflict repair
            logger.warning("could not persist resolved rebase step for %s: %s", ticket.id, exc)
            return technical_failure("rebase_recovery_store_unavailable:result_write")
        return resolve_rebase_conflict(
            ticket, cwd, remaining, msg, resume_command, _recovery_steps=_recovery_steps + 1,
        )

    # The exact inputs remain unresolved after the one eligible inference.
    return technical_failure(f"rebase_conflict_recovery_exhausted:{fingerprint.sha256[:16]}")


def repair_owner_action_duplicates_before_gate(git_mgr: Any, ticket_id: str, cwd: Path) -> list[str]:
    """Renumber OA-NNN collisions with origin/main right after the rebase, before the gate (USR-255).

    A rebase can merge two branches that each picked the next free OA-NNN (neither had seen the
    other's commit) without a textual conflict, leaving the same id twice in
    ``owner_actions.json``. Left alone, that is only caught once the official gate's
    ``tests/test_owner_actions_core.py::test_seeded_backlog_is_valid_and_complete`` fails with
    "item OA-NNN duplicado ignorado" -- well after the rebase already succeeded (~25min lost on
    USR-249's delivery on 2026-10-14). Returns the ``"OLD -> NEW"`` lines, or ``[]`` when nothing
    collided; never raises.
    """
    from core.owner_actions.dedupe import OWNER_ACTIONS_RELATIVE, renumber_duplicate_owner_actions

    try:
        changes = renumber_duplicate_owner_actions(cwd, remote_ref="origin/main")
    except Exception as exc:  # a repair attempt must never block the delivery
        logger.warning("owner_actions: dedupe pre-portao falhou para %s: %s", ticket_id, exc)
        return []
    if not changes:
        return []
    logger.info("owner_actions: renumerado pre-portao para %s: %s", ticket_id, "; ".join(changes))
    message = (
        f"fix(owner-actions): renumera OA duplicado apos sync com origin/main [{ticket_id}]\n\n"
        + "\n".join(changes)
        + f"\n\nDarkFac-Ticket: {ticket_id}\nDarkFac-Autonomy: zero-human-touch\n"
    )
    try:
        git_mgr.commit_ticket(
            ticket_id, "renumera OA duplicado apos sync", cwd=cwd,
            paths=[OWNER_ACTIONS_RELATIVE], custom_message=message,
        )
    except Exception as exc:
        logger.warning("owner_actions: commit da renumeracao pre-portao falhou para %s: %s", ticket_id, exc)
    return changes


def _implementation_diff_paths(cwd: Path) -> list[str]:
    """Repo-relative paths this ticket touched: the committed diff since the rebased base, plus any
    still-uncommitted edit (e.g. one just made by an in-place self-correction agent call, USR-245)."""
    from core.git.autonomy import GitAutonomyManager, _run_git

    base_ref = "origin/main"
    if _run_git(["rev-parse", "--verify", base_ref], cwd=cwd).returncode != 0:
        base_ref = "main"
    committed = _run_git(["diff", "--name-only", f"{base_ref}...HEAD"], cwd=cwd)
    committed_paths = (
        [p.strip() for p in committed.stdout.splitlines() if p.strip()] if committed.returncode == 0 else []
    )
    dirty_paths = GitAutonomyManager(PROJECT_ROOT).changed_paths(cwd)
    merged = list(dict.fromkeys([*committed_paths, *dirty_paths]))
    return [p for p in merged if p != LEDGER_RELATIVE]


def _build_gate_fix_prompt(ticket: UserTicket, stage_label: str, feedback: str) -> str:
    return (
        f"Voce e o agente de desenvolvimento autonomo da DarkFac corrigindo o ticket {ticket.id} "
        f"('{ticket.title}') depois que a fase de entrega reprovou nos {stage_label}.\n"
        f"NAO encerre o turno esperando uma tarefa em segundo plano (ex.: 'vou esperar o pytest terminar'): "
        f"a correcao so conta como concluida quando os testes abaixo passarem de fato, de forma sincrona, "
        f"antes de voce terminar o turno.\n\n"
        f"## Log destilado da falha\n{feedback}\n\n"
        f"Corrija o codigo e/ou os testes nesta mesma worktree (nao crie outra, nao faca checkout de outra "
        f"branch). Nao faca commit, push nem merge: a fabrica entrega.\n"
    )


# Set only for a rebase repair that found no development route, so that attempt is not spent.
_rebase_fix_skipped_no_route = False


def _rebase_development_route(ticket: UserTicket) -> Optional[tuple[str, str]]:
    """Choose a write-capable headless harness once, before reserving recovery."""
    return pick(
        "development", [cap for cap in _DEV_HOST_CAPS if cap != "harness:antigravity"],
        mode=DEVELOPMENT_MODE, project_id=ticket.project_id,
        complexity=_routing_complexity(ticket), execution_context="headless",
    )


def _invoke_fix_agent(
    target_worktree: Path,
    ticket: UserTicket,
    stage_label: str,
    feedback: str,
    *,
    route: Optional[tuple[str, str]] = None,
) -> Optional[AgentResult]:
    """Reinvoke the development agent in-place with the distilled failure, for self-correction (USR-245).

    Best-effort: if no route is available or the call itself fails, the next focal/gate attempt simply
    fails again for the same reason, which the caller already treats as an (eventually final) failure.
    A rebase repair with no route sets ``_rebase_fix_skipped_no_route`` and does not count as inference.
    """
    global _rebase_fix_skipped_no_route
    if stage_label == "rebase-conflito":
        _rebase_fix_skipped_no_route = False
    route = route or _rebase_development_route(ticket)
    if route is None:
        if stage_label == "rebase-conflito":
            _rebase_fix_skipped_no_route = True
        logger.warning("No route available to reinvoke the agent for %s after a delivery failure", ticket.id)
        return None
    harness, model = route
    cli_model, cli_effort = harness_cli_pin(
        harness, model, stage="development", config=load_routing_config(),
        complexity=_routing_complexity(ticket),
    )
    headroom = inspect_quotas().get(harness, {}).get("headroom")
    request = AgentRequest(
        prompt=headless_development_preamble(harness, headroom) + _build_gate_fix_prompt(ticket, stage_label, feedback),
        cwd=target_worktree,
        mode=DEVELOPMENT_MODE,
        harness=harness,
        model=cli_model,
        effort=cli_effort,
        timeout_s=int(FIX_AGENT_TIMEOUT_S),
    )
    try:
        result = run_agent(request)
        from core.line.recovery_receipt import record_implementation
        record_implementation(ticket_engine.run_workspace(ticket), result.harness, result.model)
        return result
    except Exception as exc:  # noqa: BLE001 - a crashed correction attempt must not crash the delivery
        logger.warning("Fix agent invocation failed for %s: %s", ticket.id, exc)
        return None


# Substrings in the official gate's combined stdout/stderr that mean a failure was a timeout or an
# infrastructure hiccup, not something a reinvoked agent could fix by editing code (USR-249): a harness
# step hitting its own internal budget (`core/harness/runner.py::run_step`, `[STEP_FAIL] ... (timeout
# exceeded)`), a remote test worker lost mid-run whose local fallback then runs out of road the same
# way (`core/harness/remote_dispatch.py`, USR-178: `[REMOTE_JOB_LOST]`/`[REMOTE_FALLBACK]`), and the
# machine-wide suite lock (`core/harness/suite_lock.py`, USR-249) spending the whole step budget queued
# behind a sibling session's run on the same host instead of ever reaching collection -- reproduced live
# while diagnosing USR-249's own delivery: a concurrent worktree held the lock for the full window,
# leaving `discovered_count=0` with no code-level failure to fix.
# A `TimeoutExpired` traceback inside a failing test is NOT here: that is a test failure (EC-02).
_GATE_TIMEOUT_RE = re.compile(
    r"^\s*(?:\[STEP_FAIL\] .*\(timeout exceeded\)|\[SUITE_LOCK\] timed out)", re.MULTILINE
)
# `core/harness/affected.py` prints this (any `phase=`, collection or execution) when pytest hit the step
# budget and exits 124; it is always infra, even with zero tests discovered. Both patterns match only at
# line start: this repo has parametrized test ids containing the marker text, and the gate lists them, so a
# plain substring search turned two real test failures into a gate_timeout hold (USR-450, 24/12).
_GATE_STEP_TIMEOUT_RE = re.compile(r"^\s*\[STEP_TIMEOUT\]", re.MULTILINE)
# Remote-worker loss markers are infra only when the output carries no real pytest failure: if the
# worker dropped and the local fallback then ran and reprovou a real test, that is fixable by the agent.
# `[SUITE_LOCK] acquired slot`/`waiting` also appear in normal runs and are NOT infra signals.
_GATE_REMOTE_INFRA_MARKERS = ("[REMOTE_JOB_LOST]", "[REMOTE_FALLBACK]")
_PYTEST_REAL_FAILURE_RE = re.compile(r"^(?:FAILED|ERROR) |\b\d+ (?:failed|errors?)\b", re.MULTILINE)
# `TestSubagentEngine.execute_local` (core/harness/test_subagent.py) sets this exit code only from
# `subprocess.TimeoutExpired`; any other nonzero code is an actual pytest failure the agent can act on.


def _gate_failure_is_timeout(gate_res: Any) -> bool:
    """True when an official-gate failure was a timeout or infra issue, not a real test failure.

    Covers the outer `_run_bounded` deadline (`timed_out`) as well as the text markers above, which
    show up with the gate's own internal step budget still returning 0/1/2 (never 124) to this process.
    """
    if getattr(gate_res, "timed_out", False):
        return True
    combined = f"{gate_res.stdout}\n{gate_res.stderr}"
    if _GATE_STEP_TIMEOUT_RE.search(combined):
        return True
    payload = _parse_harness_result(combined)
    if payload and payload.get("discovered_count", 0) > 0:
        return 124 in (payload.get("exit_codes") or {}).values()
    if _GATE_TIMEOUT_RE.search(combined):
        return True
    if any(marker in combined for marker in _GATE_REMOTE_INFRA_MARKERS):
        return _PYTEST_REAL_FAILURE_RE.search(combined) is None
    return False


# Owner decision 25/12/2026: when this host only runs out of the affected-tests time cap, the PR's Linux
# CI is the gate. Value of `validation.json::gate` and prefix of the check the delivery then requires.
CI_FALLBACK_CHECK = "pr-tests"
CI_FALLBACK_GATE = f"ci:{CI_FALLBACK_CHECK}"
_AFFECTED_TIME_CAP_RE = re.compile(r"^\s*\[AFFECTED_TIME_CAP\]", re.MULTILINE)
# A killed pytest never prints its FAILED summary: the only trace of a failure is an F/E among the progress dots.
_PYTEST_PROGRESS_FAILURE_RE = re.compile(r"^(?:\S+\.py )?(?:[.sxX]+[FE]|[FE](?![a-z]))", re.MULTILINE)


def _gate_cap_without_failure(output: str) -> bool:
    """True when the affected-tests time cap is the only thing that stopped the gate.

    Any other failed step, or any sign of a failing test, keeps the regular (blocking) path.
    """
    codes = (_parse_harness_result(output) or {}).get("exit_codes")
    if not isinstance(codes, dict) or {k: v for k, v in codes.items() if v} != {"affected_tests": 124}:
        return False
    failed = _PYTEST_REAL_FAILURE_RE.search(output) or _PYTEST_PROGRESS_FAILURE_RE.search(output)
    return failed is None and _AFFECTED_TIME_CAP_RE.search(output) is not None


def _validated_by_ci(rws: Any) -> bool:
    """True when the current validation artifact leaves the verdict to the PR's CI."""
    try:
        report = require_artifact(Stage.VALIDATE, rws)
    except StageArtifactMissing:
        return False
    return getattr(report, "gate", "") == CI_FALLBACK_GATE


def _validation_gate(attempts_log: list[dict[str, Any]], default: str) -> str:
    delegated = bool(attempts_log) and attempts_log[-1]["event"] == "ci_delegated"
    return CI_FALLBACK_GATE if delegated else default


# USR-308: two more gate failures a reinvoked agent cannot (or must not) fix.
GATE_CAUSE_INFRA_NO_TESTS = "gate_infra_no_tests"
GATE_CAUSE_BASE_RED = "base_red_suspected"
# USR-354: remote slot whose worker stayed busy, with a local RAM that cannot run 2+ xdist workers.
GATE_CAUSE_REMOTE_UNAVAILABLE = "gate_remote_unavailable"
_GATE_REMOTE_REQUIRED_MARKER = "--remote-required:"
_HARNESS_RESULT_PREFIX = "[HARNESS_RESULT]"
_FAILED_FILE_RE = re.compile(r"^(?:FAILED|ERROR)[ \t]+(\S+?\.py)(?:::|\s|$)", re.MULTILINE)
_FAILED_LINE_RE = re.compile(r"^(?:FAILED|ERROR)[ \t]+\S+", re.MULTILINE)
# A diff touching any of these can change test behaviour without being imported by name.
_GLOBAL_TEST_CONFIG_NAMES = frozenset(
    {"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "harness.config.json"}
)


def _parse_harness_result(output: str) -> Optional[dict[str, Any]]:
    """The `[HARNESS_RESULT] {json}` payload printed by the official gate, or None."""
    for line in reversed((output or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith(_HARNESS_RESULT_PREFIX):
            try:
                payload = json.loads(stripped[len(_HARNESS_RESULT_PREFIX):].strip())
            except ValueError:
                return None
            return payload if isinstance(payload, dict) else None
    return None


def _gate_execution_worker(output: str) -> str | None:
    """Return the runner-reported host for the gate, if it ran on a remote worker."""
    payload = _parse_harness_result(output)
    executed_on = payload.get("executed_on") if payload is not None else None
    if not isinstance(executed_on, dict):
        return None
    host = executed_on.get("host")
    return host.strip()[:160] if isinstance(host, str) and host.strip() else None


def _gate_failure_is_infra_no_tests(output: str) -> bool:
    """True when the gate ran zero tests because a step was killed (e.g. SIGTERM, exit -15), USR-308.

    `discovered_count == 0` plus a negative exit code (signal death), or a tests step that exited 0
    without discovering anything, means the candidate was never exercised: not a code defect. A positive
    exit code (syntax/type error) with zero tests is a real failure and stays fixable by the agent.
    """
    payload = _parse_harness_result(output)
    if payload is None or payload.get("discovered_count") != 0:
        return False
    exit_codes = payload.get("exit_codes")
    if not isinstance(exit_codes, dict):
        return False
    codes = {k: v for k, v in exit_codes.items() if isinstance(v, int) and not isinstance(v, bool)}
    if any(code < 0 for code in codes.values()):
        return True
    return any("test" in name.lower() and code == 0 for name, code in codes.items())


def _gate_failure_is_base_red(output: str, diff_paths: list[str], cwd: Path) -> bool:
    """True when every failed test file is untouched by the candidate diff, USR-308 (cheap + conservative).

    Requires parseable `FAILED path::test` lines (all of them), no failed file in the diff, no diff file
    that is global test config, and no failed file referencing (import/attr/call) a module the diff
    touches. Anything undeterminable returns False so the current reinvoke behaviour stays.
    """
    if not diff_paths:
        return False
    lines = _FAILED_LINE_RE.findall(output or "")
    files = _FAILED_FILE_RE.findall(output or "")
    if not lines or len(files) != len(lines):
        return False
    failed_files = {f.replace("\\", "/") for f in files}
    diff_norm = [p.replace("\\", "/") for p in diff_paths]
    if failed_files & set(diff_norm):
        return False
    if any(Path(p).name in _GLOBAL_TEST_CONFIG_NAMES for p in diff_norm):
        return False
    stems = [Path(p).stem for p in diff_norm if p.endswith(".py") and Path(p).stem not in ("", "__init__")]
    pattern = None
    if stems:
        pattern = re.compile("(?:" + "|".join(
            rf"\bimport\s+{re.escape(s)}\b|\b{re.escape(s)}\s+import\b|\b{re.escape(s)}\.\w|\b{re.escape(s)}\("
            for s in dict.fromkeys(stems)
        ) + ")")
    for failed in failed_files:
        path = cwd / failed
        if not path.is_file():
            return False
        if pattern is not None:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return False
            if pattern.search(text):
                return False
    return True






# Output of the official gate (`core/harness/runner.py`) when it refuses a dirty candidate worktree. It is
# a loop-infrastructure error (the previous fix-agent edit was never committed), never something another
# agent reinvocation can fix (USR-249).
_GATE_DIRTY_WORKTREE_LINE = re.compile(
    r"^\[ERROR\] Candidate worktree is dirty; commit or use a clean checkout before "
    r"running the official harness\s*$",
    re.MULTILINE,
)


def _commit_fix_agent_changes(target_worktree: Path, ticket: UserTicket, stage: str) -> bool:
    """Commit whatever the fix agent left uncommitted in the ticket worktree; True if it changed anything.

    The official gate refuses a dirty candidate, and the fix prompt tells the agent not to commit, so the
    loop itself commits the adjustment (reusing `GitAutonomyManager.commit_ticket`) before the next
    focal/gate round (USR-249).
    """
    from core.git.autonomy import GitAutonomyManager

    from core.git.ticket_workspace import main_checkout_root
    try:
        git_root = main_checkout_root(target_worktree)
    except Exception:
        git_root = PROJECT_ROOT
    git_mgr = GitAutonomyManager(git_root)
    if not git_mgr.is_dirty(cwd=target_worktree):
        return False
    git_mgr.commit_ticket(
        ticket_id=ticket.id,
        title=ticket.title,
        cwd=target_worktree,
        custom_message=(
            f"fix(autocorrecao): ajuste do agente apos falha em {stage} [{ticket.id}]\n\n"
            f"DarkFac-Ticket: {ticket.id}\n"
            f"DarkFac-Autonomy: zero-human-touch\n"
        ),
        exclude_ledger=True,
    )
    return True


def _commit_fix_agent_changes_safely(
    target_worktree: Path, ticket: UserTicket, stage: str
) -> tuple[bool, Optional[str]]:
    """`_commit_fix_agent_changes` that turns a commit failure (secret scan, staged state...) into an
    error message instead of a traceback, so the loop can end with `fix_commit_failed` (USR-249)."""
    try:
        changed = _commit_fix_agent_changes(target_worktree, ticket, stage)
    except Exception as exc:  # noqa: BLE001 - commit_ticket raises RuntimeError; any failure ends the loop cleanly
        logger.warning("Could not commit the fix agent's changes for %s: %s", ticket.id, exc)
        return False, str(exc)
    if changed:
        _rebind_build_candidate(ticket, target_worktree)
    return changed, None


def _render_self_correction_log(attempts_log: list[dict[str, Any]]) -> str:
    """Human-readable summary of every agent reinvocation and every timeout hit during the delivery
    gate loop, so a rescue session knows what happened without opening logs (USR-249)."""
    lines = ["[AUTOCORREÇÃO] Resumo de tentativas:"]
    for entry in attempts_log:
        if entry["event"] == "reinvocation":
            lines.append(
                f"  {entry['attempt']}. reinvocação do agente apos falha em '{entry['stage']}' (causa: {entry['cause']}), "
                f"levou {entry['duration_s']:.1f}s (limite {entry['limit_s']:.0f}s), "
                f"alterou arquivos: {'sim' if entry.get('changed') else 'nao'}"
            )
        elif entry["event"] == "infra_error":
            detail = f": {entry['error']}" if entry.get("error") else ""
            lines.append(
                f"  {entry['attempt']}. ERRO DE INFRAESTRUTURA ({entry['cause']}) em '{entry['stage']}'{detail} -- agente NAO reinvocado"
            )
        elif entry["event"] == "gate_remote_retry":
            lines.append(
                f"  {entry['attempt']}. portao repetido em outro host ({entry['cause']}, "
                f"retry {entry['retry']}, backoff {entry['backoff_s']:.0f}s)"
            )
        elif entry["event"] == "ci_delegated":
            lines.append(
                f"  {entry['attempt']}. teto de tempo local estourado apos {entry['duration_s']:.1f}s sem teste "
                f"falho; o merge exige o check '{CI_FALLBACK_CHECK}' do PR"
            )
        else:
            lines.append(
                f"  {entry['attempt']}. TIMEOUT ({entry['cause']}) em '{entry['stage']}' apos "
                f"{entry['duration_s']:.1f}s (limite {entry['limit_s']:.0f}s) -- agente NAO reinvocado"
            )
    return "\n".join(lines)


def _tail_lines(text: str | None, count: int = 20) -> str:
    """Last `count` lines of `text`, redacted of secrets (USR-257)."""
    lines = (text or "").splitlines()[-count:]
    return redacted_head(chr(10).join(lines), 4000) if lines else "(vazio)"


def _report_delivery_child_failure(
    proc: Any,
    completion_info: dict[str, Any],
    stdout_was_json: bool,
    ticket_id: str,
    worktree: Path,
    stream: Any = None,
) -> None:
    """Human-mode console report for a failed delivery child: the child ran with --json so its own
    human messages were suppressed; without this the console only shows the resume hint (USR-257)."""
    out = stream if stream is not None else sys.stderr
    exit_code = getattr(proc, "returncode", None)
    if stdout_was_json:
        parts = [f"causa: {completion_info.get('cause') or 'desconhecida'}"]
        parts.append(f"erro: {completion_info.get('error') or '(sem detalhe)'}")
        if completion_info.get("exit_code") is not None:
            parts.append(f"codigo de saida do filho: {completion_info['exit_code']}")
        print("[ERRO NA ENTREGA] " + "; ".join(parts), file=out)
        failed_tests = completion_info.get("failed_tests")
        if isinstance(failed_tests, list) and failed_tests:
            print("Testes reprovados: " + ", ".join(str(test_id) for test_id in failed_tests), file=out)
        gate_log_tail = completion_info.get("gate_log_tail")
        if isinstance(gate_log_tail, str) and gate_log_tail:
            print("Cauda do log do portao:", file=out)
            print(gate_log_tail, file=out)
        log = completion_info.get("self_correction_log") or completion_info.get("attempts_log")
        if log and isinstance(log, list):
            try:
                print(_render_self_correction_log(log), file=out)
            except Exception:
                print(f"[AUTOCORREÇÃO] {len(log)} tentativa(s) registrada(s)", file=out)
        resume = completion_info.get("resume_command")
    else:
        duration = getattr(proc, "duration_s", 0.0) or 0.0
        flags = []
        if getattr(proc, "timed_out", False):
            flags.append("timeout")
        if getattr(proc, "cancelled", False):
            flags.append("cancelado")
        extra = f" ({', '.join(flags)})" if flags else ""
        print(
            f"[ERRO NA ENTREGA] processo filho terminou sem JSON valido{extra}: "
            f"codigo de saida {exit_code}; duracao {duration:.1f}s",
            file=out,
        )
        print("--- ultimas linhas do stdout do filho ---", file=out)
        print(_tail_lines(getattr(proc, "stdout", "")), file=out)
        print("--- ultimas linhas do stderr do filho ---", file=out)
        print(_tail_lines(getattr(proc, "stderr", "")), file=out)
        resume = None
    if not resume:
        resume = f"python {PROJECT_ROOT / 'run_ticket.py'} --resume-delivery {ticket_id} --worktree {worktree}"
    print("[i] Comando para retomar entrega:", file=out)
    print(f"  {resume}", file=out)


def _gate_should_require_remote() -> bool:
    """USR-354: True when the gate is configured for remote workers but the local host cannot take
    2+ xdist workers; then a busy worker must requeue (``--remote-required``) instead of running a
    1-worker local gate that blows through GATE_TIMEOUT_S."""
    if os.environ.get("DARKFAC_GATE_SCOPE") != "full" or not gate_ram.remote_workers_configured():
        return False
    try:
        return gate_ram.measure_workers().workers < gate_ram.MIN_GATE_WORKERS
    except Exception:
        return True


def _wait_gate_ram_if_local(as_json: bool) -> "gate_ram.RamWaitResult | None":
    """USR-262: only when the gate would run locally (no idle remote worker); None = nothing to wait for."""
    if line_lock.is_fleet_mode() and os.environ.get("DARKFAC_FLEET_GATE_REMOTE") == "1":
        return None
    full = os.environ.get("DARKFAC_GATE_SCOPE") == "full"
    if full and (gate_ram.remote_worker_available() or _gate_should_require_remote()):
        return None
    return gate_ram.wait_for_gate_ram(announce=None if not as_json else (lambda _msg: None),
                                      scope="full" if full else "pr")


def _wait_gate_grokbox_if_needed(as_json: bool) -> None:
    """USR-310: if the grokbox was down at pre-flight, give it a window to come back
    online before the official gate runs. A no-op when it was already up; any probe
    failure here only logs -- the existing worker fallback still decides the gate.
    Skipped under pytest: same rationale as the preflight guard above -- this call
    never originates the "down" state itself, it only ever consumes one a real
    preflight wrote, so skipping it here is just belt-and-suspenders against stray
    state from a previous real run on the same checkout."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        grokbox_wake.wait_if_down(announce=None if as_json else (lambda msg: print(msg, file=sys.stderr)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Grokbox wake wait failed: %s", exc)


GATE_REMOTE_RETRIES = 2
GATE_REMOTE_BACKOFF_S = (15.0, 45.0)
_GATE_WORKER_URL_RE = re.compile(r"https?://[\w.\-]+:\d+")


def _gate_remote_unavailable(gate_cmd: list[str], output: str) -> bool:
    payload = _parse_harness_result(output)
    if payload and payload.get("discovered_count", 0) > 0:
        return False  # pytest traceback may quote the remote-unavailable marker
    return "--remote-required" in gate_cmd and _GATE_REMOTE_REQUIRED_MARKER in output


def _rotate_gate_workers(failed_output: str) -> str | None:
    """USR-372: DARKFAC_TEST_WORKERS for the next attempt, without the host(s) that just failed.

    Returns the previous env value (or None) so the caller can restore it; the new value only
    ever excludes hosts named in the failure output, falling back to the default pool."""
    from core.harness import remote_dispatch as rd

    failed = set(_GATE_WORKER_URL_RE.findall(failed_output))
    current = os.environ.get(rd.ENV_TEST_WORKERS) or rd.DEFAULT_WORKERS
    pool = [u.strip() for u in current.split(",") if u.strip()]
    for u in rd.DEFAULT_WORKERS.split(","):
        if u not in pool:
            pool.append(u)
    # USR-430: Never re-add workers on hosts disabled by DARKFAC_FLEET_DISABLED_HOSTS
    disabled = rd.disabled_hosts()
    pool = [u for u in pool if not rd.is_worker_disabled(u, disabled)]
    kept = [u for u in pool if u not in failed] or pool
    previous = os.environ.get(rd.ENV_TEST_WORKERS)
    os.environ[rd.ENV_TEST_WORKERS] = ",".join(kept)
    return previous


def _retry_gate_remote_unavailable(
    gate_cmd: list[str], gate_res: Any, target_worktree: Path, attempts_log: list[dict[str, Any]],
    attempt: int, as_json: bool, cancelled: Any,
) -> Any:
    """USR-372: re-run the gate on another worker (bounded retries, backoff) while the cause is
    gate_remote_unavailable; returns the last gate result."""
    from core.harness import remote_dispatch as rd

    for retry in range(GATE_REMOTE_RETRIES):
        out = f"{gate_res.stdout or ''}\n{gate_res.stderr or ''}"
        if not _gate_remote_unavailable(gate_cmd, out) or cancelled():
            break
        delay = GATE_REMOTE_BACKOFF_S[min(retry, len(GATE_REMOTE_BACKOFF_S) - 1)]
        attempts_log.append({
            "event": "gate_remote_retry", "attempt": attempt + 1, "stage": "gate",
            "cause": GATE_CAUSE_REMOTE_UNAVAILABLE, "retry": retry + 1, "backoff_s": delay,
        })
        if not as_json:
            print(f"[WORKER REMOTO INDISPONIVEL] nova tentativa {retry + 1}/{GATE_REMOTE_RETRIES} "
                  f"em outro host apos {delay:.0f}s (USR-372).", file=sys.stderr)
        time.sleep(delay)
        previous = _rotate_gate_workers(out)
        try:
            gate_res = _run_bounded(
                gate_cmd,
                cwd=target_worktree,
                timeout_s=GATE_TIMEOUT_S,
                env=_gate_environment(target_worktree),
            )
        finally:
            if previous is None:
                os.environ.pop(rd.ENV_TEST_WORKERS, None)
            else:
                os.environ[rd.ENV_TEST_WORKERS] = previous
    return gate_res


def _gate_after_fix(
    st: ticket_stages.GateState,
    target_worktree: Path,
    ticket: UserTicket,
    stage: str,
    fix_result: Any,
    attempts_log: list[dict[str, Any]],
) -> str:
    """Commits the fix agent's changes and logs the reinvocation; decides how the loop proceeds."""
    attempt = st.attempt
    fix_changed, commit_error = _commit_fix_agent_changes_safely(target_worktree, ticket, stage)
    if commit_error is not None:
        st.last_cause = "fix_commit_failed"
        st.last_output = commit_error
        attempts_log.append(ticket_stages.infra_error_entry(attempt, stage, st.last_cause, error=commit_error))
        return ticket_stages.STEP_BREAK
    attempts_log.append(
        ticket_stages.reinvocation_entry(attempt, stage, st.last_cause, fix_result, FIX_AGENT_TIMEOUT_S, fix_changed)
    )
    if _cancelled():
        return ticket_stages.STEP_CANCEL
    if not fix_changed:
        st.last_cause = "fix_agent_no_changes"
        return ticket_stages.STEP_BREAK
    return ticket_stages.STEP_CONTINUE


def _gate_build_command(target_worktree: Path) -> list[str]:
    from core.harness.pytest_runtime import console_python

    runner = str(target_worktree / "core" / "harness" / "runner.py")
    python = console_python()
    if os.environ.get("DARKFAC_GATE_SCOPE") != "full":
        gate_cmd = [python, runner, "--profile", "pr"]
        if line_lock.is_fleet_mode() and os.environ.get("DARKFAC_FLEET_GATE_REMOTE") == "1":
            gate_cmd.append("--remote-required")
        else:
            gate_cmd.append("--local")
        return gate_cmd
    gate_cmd = [python, runner, "--quick"]
    if line_lock.is_fleet_mode() and os.environ.get("DARKFAC_FLEET_GATE_REMOTE") == "1":
        # USR-366: o despachante da frota fixa o worker remoto do host (DARKFAC_TEST_WORKERS).
        gate_cmd.append("--remote-required")
    elif line_lock.is_fleet_mode():
        gate_cmd.append("--local")
    elif _gate_should_require_remote():
        gate_cmd.append("--remote-required")
    return gate_cmd


def _gate_environment(target_worktree: Path) -> dict[str, str]:
    """Bind the harness project root to this ticket while retaining fleet state settings."""
    return {**os.environ, "DARKFAC_PROJECT_ROOT": str(target_worktree.resolve())}


def _gate_run_official(
    st: ticket_stages.GateState,
    target_worktree: Path,
    progress: ProgressPublisher,
    attempts_log: list[dict[str, Any]],
    as_json: bool,
    resume_cmd: str,
) -> tuple[str, Any, Any]:
    """Waits for grokbox/RAM, then runs the official gate. Returns (step, gate_cmd, gate_res)."""
    attempt = st.attempt
    # USR-310: grokbox estava fora no pre-flight -- da uma janela para ele acordar antes do portao.
    if os.environ.get("DARKFAC_GATE_SCOPE") == "full":
        _wait_gate_grokbox_if_needed(as_json)

    # PR degrades to in-process pytest; full retains its memory-based worker threshold.
    ram_wait = _wait_gate_ram_if_local(as_json)
    if ram_wait is not None and not ram_wait.ok:
        st.last_cause = gate_ram.CAUSE_INSUFFICIENT_RAM
        st.last_exit_code = 75
        st.last_output = (
            f"{st.last_cause}: RAM livre {ram_wait.reading.available_gib:.1f} GiB, "
            f"{ram_wait.reading.workers} workers possiveis (PR: minimo {gate_ram.MIN_SERIAL_AVAILABLE_GIB} GiB) "
            f"apos {ram_wait.waited_s:.0f} s de espera; portao NAO executado. Retome com: {resume_cmd}"
        )
        attempts_log.append(ticket_stages.infra_error_entry(attempt, "gate", st.last_cause, error=st.last_output))
        if not as_json:
            print(f"[RAM INSUFICIENTE PARA O PORTAO]: {st.last_output}", file=sys.stderr)
        return ticket_stages.STEP_BREAK, None, None

    gate_cmd = _gate_build_command(target_worktree)
    progress.phase("gate", "running", "portao oficial (" + " ".join(gate_cmd[1:]) + ")")
    if not as_json:
        print("\n--> Executando portão oficial da fábrica: " + " ".join(gate_cmd))
    # Bounded runner: a cancellation (USR-166) kills the gate's whole process tree.
    gate_res = _run_bounded(
        gate_cmd,
        cwd=target_worktree,
        timeout_s=GATE_TIMEOUT_S,
        env=_gate_environment(target_worktree),
    )
    if getattr(gate_res, "cancelled", False) is True or _cancelled():
        return ticket_stages.STEP_CANCEL, gate_cmd, gate_res
    gate_res = _retry_gate_remote_unavailable(
        gate_cmd, gate_res, target_worktree, attempts_log, attempt, as_json, _cancelled
    )
    if getattr(gate_res, "cancelled", False) is True or _cancelled():
        return ticket_stages.STEP_CANCEL, gate_cmd, gate_res
    return ticket_stages.STEP_PROCEED, gate_cmd, gate_res


def _gate_classify_failure(
    st: ticket_stages.GateState,
    gate_cmd: list[str],
    gate_res: Any,
    target_worktree: Path,
    attempts_log: list[dict[str, Any]],
    as_json: bool,
    resume_cmd: str,
) -> bool:
    """Records the failed gate output and detects infra failures. True = stop the loop (no reinvocation)."""
    attempt = st.attempt
    st.last_output = f"{gate_res.stdout}\n{gate_res.stderr}"
    st.last_exit_code = gate_res.returncode
    # Keep the latest official gate diagnostics in the final payload, including when the
    # in-place fixer makes no changes or exits with an infrastructure error.
    st.failed_tests = failed_test_ids(st.last_output)
    st.gate_log_tail = _tail_lines(st.last_output, count=40)
    if not as_json:
        print(f"[ERRO NO PORTÃO OFICIAL]:\n{gate_res.stdout}\n{gate_res.stderr}", file=sys.stderr)

    def _infra(cause: str, message: str) -> bool:
        st.last_cause = cause
        extra: dict[str, Any] = {}
        if cause == "gate_dirty_worktree":
            path_report = next(
                (line for line in st.last_output.splitlines() if line.startswith("[DIRTY_PATHS] ")),
                "[DIRTY_PATHS] unavailable",
            )
            extra["error"] = (
                "Candidate worktree is dirty; commit or use a clean checkout before "
                f"running the official harness\n{path_report}"
            )
        attempts_log.append(ticket_stages.infra_error_entry(attempt, "gate", cause, **extra))
        if not as_json:
            print(message, file=sys.stderr)
        return True

    codes = (_parse_harness_result(st.last_output) or {}).get("exit_codes")
    if gate_res.returncode == 75 or (isinstance(codes, dict) and 75 in codes.values()):
        st.last_exit_code = 75
        return _infra(gate_ram.CAUSE_INSUFFICIENT_RAM, "[GATE_RESOURCE_WAIT] Nenhum worker cabe na RAM; aguardar recurso sem reinvocar modelo.")
    if _gate_remote_unavailable(gate_cmd, st.last_output):
        return _infra(
            GATE_CAUSE_REMOTE_UNAVAILABLE,
            "[WORKER REMOTO INDISPONIVEL]: RAM local nao comporta 2+ workers; portao local "
            f"evitado. Reenfileire/retome com: {resume_cmd} (USR-354).",
        )
    if _GATE_DIRTY_WORKTREE_LINE.search(st.last_output):
        return _infra(
            "gate_dirty_worktree",
            "[WORKTREE SUJA NO PORTÃO OFICIAL]: o portao recusou o candidato sujo. Nao reinvocando "
            "o agente: e erro de infraestrutura do laco de autocorrecao (USR-249).",
        )
    if _gate_failure_is_timeout(gate_res):
        st.last_cause = "gate_timeout"
        attempts_log.append({
            "event": "timeout",
            "attempt": attempt + 1,
            "stage": "gate",
            "cause": st.last_cause,
            "duration_s": round(gate_res.duration_s, 1),
            "limit_s": GATE_TIMEOUT_S,
        })
        if not as_json:
            print(
                f"[TIMEOUT/INFRA NO PORTÃO OFICIAL]: {gate_res.duration_s:.1f}s "
                f"(limite {GATE_TIMEOUT_S:.0f}s). Nao reinvocando o agente: timeout ou falha de "
                f"infraestrutura nao e algo que uma correcao de codigo resolva (USR-249).",
                file=sys.stderr,
            )
        return True
    if _gate_failure_is_infra_no_tests(st.last_output):
        return _infra(
            GATE_CAUSE_INFRA_NO_TESTS,
            "[INFRA NO PORTÃO OFICIAL]: zero testes descobertos e um passo morto por sinal "
            "(exit code negativo, ex.: SIGTERM). Nao reinvocando o agente: o candidato nao foi "
            "exercitado; e falha de infraestrutura (USR-308).",
        )
    if _gate_failure_is_base_red(st.last_output, _implementation_diff_paths(target_worktree), target_worktree):
        return _infra(
            GATE_CAUSE_BASE_RED,
            "[BASE VERMELHA SUSPEITA]: todos os testes reprovados estao em arquivos que o diff do "
            "ticket nao toca nem referencia (base_red_suspected). Nao reinvocando o agente: "
            "corrija a main e retome a entrega com o comando abaixo (USR-308).",
        )
    return False


def _gate_reinvoke_for_gate(
    st: ticket_stages.GateState,
    gate_res: Any,
    target_worktree: Path,
    ticket: UserTicket,
    progress: ProgressPublisher,
    attempts_log: list[dict[str, Any]],
    as_json: bool,
) -> str:
    st.last_cause = "gate_failed"
    if st.attempt >= GATE_FIX_ATTEMPTS:
        return ticket_stages.STEP_BREAK
    attempt = st.attempt
    progress.phase(
        "gate", "failed",
        f"portao oficial falhou (tentativa {attempt + 1}/{GATE_FIX_ATTEMPTS + 1}, codigo {gate_res.returncode}): "
        f"{redacted_head((gate_res.stdout or gate_res.stderr or '')[-600:], 300)}",
        cause="gate_failed",
        worker=st.last_gate_worker,
    )
    if not as_json:
        print("\n--> Reinvocando o agente na mesma worktree com o log destilado do portao...")
    fix_result = _invoke_fix_agent(
        target_worktree, ticket,
        "portao oficial (python core/harness/runner.py "
        + ("--quick" if os.environ.get("DARKFAC_GATE_SCOPE") == "full" else "--profile pr") + ")",
        distill_log(st.last_output)
    )
    return _gate_after_fix(st, target_worktree, ticket, "gate", fix_result, attempts_log)


def _gate_official_step(
    st: ticket_stages.GateState,
    target_worktree: Path,
    ticket: UserTicket,
    resume_cmd: str,
    skip_validation: bool,
    as_json: bool,
    progress: ProgressPublisher,
    attempts_log: list[dict[str, Any]],
    ci_fallback: bool = False,
) -> str:
    """Official gate of one attempt: STEP_PASS when approved/skipped/left to the CI, else loop control."""
    if skip_validation:
        progress.phase("gate", "skipped", "validacao pulada (--skip-validation)")
        return ticket_stages.STEP_PASS

    step, gate_cmd, gate_res = _gate_run_official(st, target_worktree, progress, attempts_log, as_json, resume_cmd)
    if step != ticket_stages.STEP_PROCEED:
        return step

    gate_output = f"{gate_res.stdout or ''}\n{gate_res.stderr or ''}"
    st.last_gate_worker = _gate_execution_worker(gate_output)

    if gate_res.returncode == 0:
        progress.phase("gate", "succeeded", "portao oficial aprovado", worker=st.last_gate_worker)
        if not as_json:
            print("[+] Portão oficial aprovado com sucesso: [HARNESS_PASS]!")
        return ticket_stages.STEP_PASS

    if ci_fallback and _gate_cap_without_failure(gate_output):
        attempts_log.append({
            "event": "ci_delegated", "attempt": st.attempt + 1, "stage": "gate",
            "cause": "affected_time_cap", "duration_s": round(gate_res.duration_s, 1),
        })
        message = f"teto de tempo local estourado sem teste falho; o merge exige '{CI_FALLBACK_CHECK}' verde no PR"
        progress.phase("gate", "skipped", message, cause="affected_time_cap", worker=st.last_gate_worker)
        if not as_json:
            print(f"[PORTAO DELEGADO AO CI]: {message}.")
        return ticket_stages.STEP_PASS

    if _gate_classify_failure(st, gate_cmd, gate_res, target_worktree, attempts_log, as_json, resume_cmd):
        return ticket_stages.STEP_BREAK
    return _gate_reinvoke_for_gate(st, gate_res, target_worktree, ticket, progress, attempts_log, as_json)


def _gate_exhausted_result(
    st: ticket_stages.GateState,
    target_worktree: Path,
    current_branch: str,
    current_sha: str,
    ticket: UserTicket,
    resume_cmd: str,
    as_json: bool,
    return_result: bool,
    progress: ProgressPublisher,
    attempts_log: list[dict[str, Any]],
) -> Any:
    print(f"[i] Worktree preservada para diagnóstico: {target_worktree}", file=sys.stderr)
    print(f"[i] Comando para retomar entrega após correção:\n  {resume_cmd}", file=sys.stderr)
    if attempts_log and not as_json:
        print(_render_self_correction_log(attempts_log), file=sys.stderr)
    attempts_tried = st.attempt + 1
    progress.phase(
        "gate", "failed",
        f"{st.last_cause} apos {attempts_tried} tentativa(s): {redacted_head(st.last_output[-600:], 300)}",
        cause=st.last_cause,
        worker=st.last_gate_worker,
    )
    gate_payload = {
        "exit_code": 75 if classify(st.last_cause) == "infra" else st.last_exit_code,
        "ok": False,
        "cause": st.last_cause,
        "ticket_id": ticket.id,
        "branch": current_branch,
        "current_sha": current_sha,
        "worktree": str(target_worktree),
        "resume_command": resume_cmd,
        "self_correction_log": attempts_log,
        "failed_tests": st.failed_tests,
        "gate_log_tail": st.gate_log_tail,
    }
    progress.set_outcome(run_outcome.error_detail(st.last_output, st.last_cause), st.last_cause)
    if as_json and not return_result:
        print(json.dumps(gate_payload, indent=2, ensure_ascii=False))
    return gate_payload if return_result else gate_payload["exit_code"]


def _run_gate_with_self_correction(
    target_worktree: Path,
    current_branch: str,
    current_sha: str,
    ticket: UserTicket,
    resume_cmd: str,
    skip_validation: bool,
    as_json: bool,
    return_result: bool,
    progress: ProgressPublisher,
    cancelled_payload: Any,
    attempts_log: list[dict[str, Any]],
    ci_fallback: bool = False,
) -> Any:
    """Run the official gate and self-correct genuine candidate failures.

    The PR profile owns affected tests; no duplicate focal pre-check runs here.
    Infrastructure failures preserve the candidate without invoking a fix agent.
    ``ci_fallback`` (the caller will open a PR and require its CI) accepts a local time cap
    without failing tests and records ``ci_delegated`` as the last ``attempts_log`` entry.
    """
    if ticket.project_id != "darkfac":
        # Client delivery always fails closed without its declared project gate (skip_validation ignored).
        return ticket_stages.external_project_gate(
            ticket, target_worktree, skip_validation, as_json, progress, GATE_TIMEOUT_S
        )[1]

    st = ticket_stages.GateState()
    for attempt in range(GATE_FIX_ATTEMPTS + 1):
        st.attempt = attempt
        if _cancelled():
            return cancelled_payload()

        step = _gate_official_step(
            st, target_worktree, ticket, resume_cmd, skip_validation, as_json, progress, attempts_log,
            ci_fallback,
        )
        if step == ticket_stages.STEP_PASS:
            return None
        if step == ticket_stages.STEP_CANCEL:
            return cancelled_payload()
        if step == ticket_stages.STEP_BREAK:
            break

    return _gate_exhausted_result(
        st, target_worktree, current_branch, current_sha, ticket, resume_cmd, as_json, return_result,
        progress, attempts_log,
    )


def _cancelled() -> bool:
    """True when the run in this process was cancelled (control file, signal or the line's token)."""
    token = cancellation.current_token()
    return token is not None and token.refresh()


def _cancel_message() -> str:
    token = cancellation.current_token()
    reason = token.reason if token is not None else cancellation.CANCELLED_CAUSE
    how = "sinal" if reason == local_cancel.SIGNAL_REASON else "arquivo de controle"
    return f"execucao cancelada pelo owner ({how})"


def _abort_cancelled(
    progress: ProgressPublisher,
    ticket_id: str,
    as_json: bool,
    *,
    workspace: Optional[TicketWorkspace] = None,
) -> int:
    """Close a cancelled launcher run (USR-166): live board `cancelada`, no delivery, exit 130."""
    message = _cancel_message()
    progress.cancel(message)
    print(
        f"[CANCELADO] Ticket {ticket_id}: {message}. "
        f"Nenhum commit, push ou PR foi feito apos o cancelamento.",
        file=sys.stderr,
    )
    if workspace is not None:
        _report_workspace_fate(workspace, as_json)
    if as_json:
        print(json.dumps({"ok": False, "cause": "cancelled", "ticket_id": ticket_id, "reason": message},
                         indent=2, ensure_ascii=False))
    return EXIT_CANCELLED


def _finish_protected_path(
    progress: ProgressPublisher,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    report: agent_retry.RetryReport,
    *,
    as_json: bool,
    harness: str,
    before_headroom: Optional[float],
    ticket_size: str,
) -> int:
    """Stop a protected-path block on the first attempt and register the owner action (USR-205).

    The worktree is kept even when git reports no implementation diff: discarding it is what made
    the repeated cancellations look like a ticket that was never tried. The protected file is not
    edited; the owner action points at ``docs/proposals``.
    """
    from core.line.protected_edit import register_protected_path_owner_action

    result = report.result
    protected = (result.protected_path if result is not None and result.protected_path else "") or "caminho protegido"
    owner_action_id = ""
    try:
        action = register_protected_path_owner_action(
            ticket_id=ticket.id,
            protected_path=protected,
            workspace_path=workspace.path,
            checkout_root=workspace.main_root,
        )
        owner_action_id = action.id
    except Exception as exc:  # still a human block: do not retry the agent because the backlog write failed
        logger.warning("Could not register the protected-path owner action for %s: %s", ticket.id, exc)

    message = (
        f"[BLOQUEIO HUMANO] Ticket {ticket.id}: edicao em caminho protegido ({protected}) "
        f"cancelada na primeira tentativa (error_kind=protected_path). "
        f"Nenhum outro harness sera tentado com o mesmo escopo. "
        f"Entregue a proposta e o patch em docs/proposals (modelo "
        f"docs/proposals/USR-141-147-harness-resilience.md) e nao edite o arquivo protegido. "
        f"Acao do owner: {owner_action_id or 'nao registrada'}."
    )
    progress.phase("agent", "failed", message, cause="protected_path", harness=harness)
    print(message, file=sys.stderr)
    print(f"[i] Worktree preservada: {workspace.path}", file=sys.stderr)
    cost_record = record_ticket_quota_cost(
        ticket_id=ticket.id,
        harness=harness,
        before_headroom=before_headroom,
        after_headroom=inspect_quotas().get(harness, {}).get("headroom"),
        duration_s=report.total_duration_s,
        success=False,
    )
    if not as_json:
        print(f"\n{format_ticket_quota_summary(cost_record)}", file=sys.stderr)
    else:
        print(json.dumps({
            "ok": False,
            "cause": "protected_path",
            "ticket_id": ticket.id,
            "protected_path": protected,
            "owner_action": owner_action_id or None,
            "estimated_size": ticket_size,
            "quota_usage": cost_record,
            "workspace": str(workspace.path),
            "branch": workspace.branch,
            "attempts": [a.model_dump() for a in report.attempts],
        }, indent=2, ensure_ascii=False))
    return 1


def _finish_self_modification(
    progress: ProgressPublisher,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    report: agent_retry.RetryReport,
    *,
    as_json: bool,
    harness: str,
    before_headroom: Optional[float],
    ticket_size: str,
) -> int:
    """Record the motor denial and stop. This run does not edit that path again (USR-494)."""
    from core.line.express_lane import (
        official_cause_line,
        record_self_modification,
        register_express_owner_action,
    )

    try:
        record_self_modification(ticket.id, project_id=ticket.project_id)
    except Exception as exc:  # the denial still stops the run when the store write fails
        logger.warning("Could not record the motor denial for %s: %s", ticket.id, exc)
    try:
        register_express_owner_action(ticket.id)
    except Exception as exc:  # the official line still prints when the backlog write fails
        logger.warning("Could not open the express owner action for %s: %s", ticket.id, exc)
    message = official_cause_line(ticket.id)
    progress.phase("agent", "failed", message, cause="self_modification", harness=harness)
    print(message, file=sys.stderr)
    print(f"[i] Worktree: {workspace.path}", file=sys.stderr)
    cost_record = record_ticket_quota_cost(
        ticket_id=ticket.id,
        harness=harness,
        before_headroom=before_headroom,
        after_headroom=inspect_quotas().get(harness, {}).get("headroom"),
        duration_s=report.total_duration_s,
        success=False,
    )
    if not as_json:
        print(f"\n{format_ticket_quota_summary(cost_record)}", file=sys.stderr)
    else:
        print(json.dumps({
            "ok": False,
            "cause": "self_modification",
            "ticket_id": ticket.id,
            "estimated_size": ticket_size,
            "quota_usage": cost_record,
            "workspace": str(workspace.path),
            "branch": workspace.branch,
            "attempts": [a.model_dump() for a in report.attempts],
        }, indent=2, ensure_ascii=False))
    return 1


@run_outcome.tracked
def resume_delivery(
    ticket_id: str,
    worktree_path: Optional[Path | str] = None,
    skip_validation: bool = False,
    no_commit: bool = False,
    no_push: bool = False,
    as_json: bool = False,
    return_result: bool = False,
    progress: Optional[ProgressPublisher] = None,
) -> Any:
    """Execute the rebase, validation gate, and Git autonomy delivery phase for a ticket (USR-116).

    Runs in a fresh process with fresh module imports from disk.
    Preserves worktree and outputs exact diagnosis if any phase fails.

    Phase progress (USR-140) goes to the live line board: through ``progress`` when the caller passes
    its own publisher, otherwise through one opened here (joining the parent run when the launcher
    exported ``DARKFAC_LOCAL_RUN_ID``). A publisher opened here for a standalone resume closes its run.
    """
    holder: list[ProgressPublisher] = [progress] if progress is not None else []
    code = 1
    try:
        result = _resume_delivery(
            ticket_id, worktree_path, skip_validation, no_commit, no_push, as_json, return_result, holder
        )
        code = int(result.get("exit_code", 1)) if isinstance(result, dict) else int(result)
        return result
    finally:
        if progress is None and holder:
            if code == EXIT_CANCELLED:
                holder[0].cancel(_cancel_message())
            else:
                holder[0].finish(code == 0, "" if code == 0 else f"entrega terminou com codigo {code}")
            # USR-455 T3: one credential-free line on the launcher's own stderr, so a silent publish
            # failure (or a confirmed publication) is visible without reading a log file.
            print(ticket_stages.publish_status_line(ticket_stages.publish_status(holder[0])), file=sys.stderr)


def _resume_delivery(
    ticket_id: str,
    worktree_path: Optional[Path | str],
    skip_validation: bool,
    no_commit: bool,
    no_push: bool,
    as_json: bool,
    return_result: bool,
    holder: list[ProgressPublisher],
) -> Any:
    with contextlib.ExitStack() as stack:
        return _resume_delivery_scoped(
            ticket_id, worktree_path, skip_validation, no_commit, no_push, as_json, return_result, holder, stack
        )


def _dispatched_ticket(ticket_id: str) -> Optional[UserTicket]:
    """Ticket version the fleet dispatcher selected and handed over (DARKFAC_DISPATCH_TICKET), if valid.

    The local ledger may lag origin/main; the dispatcher's record wins. Unreadable or foreign files are ignored.
    """
    raw = os.environ.get("DARKFAC_DISPATCH_TICKET", "").strip()
    if not raw:
        return None
    try:
        ticket = UserTicket.model_validate_json(Path(raw).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("DARKFAC_DISPATCH_TICKET ilegivel (%s): %s", raw, exc)
        return None
    return ticket if ticket.id == ticket_id else None


def _ticket_from_origin_main(ticket_id: str, worktree: Path) -> Optional[UserTicket]:
    """USR-314: look the ticket up in the ledger of ``origin/main`` (registered after the worktree was cut).

    The later rebase onto ``origin/main`` brings the ledger entry into the worktree, so finding it here
    is enough to proceed. Returns None when the fetch/show fails or the ticket is absent.
    """
    import tempfile

    git = ["git", "-C", str(worktree)]
    try:
        fetched = subprocess.run(git + ["fetch", "origin", "-q"], capture_output=True, timeout=120, check=False)
        if fetched.returncode != 0:
            logger.warning("Fetch de origin falhou (offline?); usando origin/main local para %s", ticket_id)
        shown = subprocess.run(
            git + ["show", "origin/main:.factory/demands/demands.json"],
            capture_output=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Lookup do ticket %s em origin/main falhou: %s", ticket_id, exc)
        return None
    if shown.returncode != 0:
        return None
    with tempfile.TemporaryDirectory(prefix="darkfac-origin-ledger-") as tmp:
        ledger = Path(tmp) / "demands.json"
        ledger.write_bytes(shown.stdout)
        return DemandsStore(ledger).get_ticket(ticket_id)


def _ledger_file_ticket(store: Any, ticket_id: str) -> Optional[UserTicket]:
    """One row from the ledger file, without the durable-queue merge.

    ``DemandsStore.get_ticket`` merges the queue. Resume must not treat that merge as a file
    hit (USR-424): a queue-only id is materialized, and a shared-checkout hit must not write
    the worktree or the queue. A double that only implements ``get_ticket`` keeps that public
    contract. The launcher tests inject ``DemandsStore`` and do not grow a private reader.
    """
    reader = getattr(type(store), "_file_ticket", None)
    if reader is None:
        return store.get_ticket(ticket_id)
    return reader(store, ticket_id)


def _resolve_resume_ticket(ticket_id: str, target_worktree: Path) -> Optional[UserTicket]:
    """Row the delivery will close. A queue-only id is materialized into the worktree ledger.

    Order: worktree file, durable queue (same id, no ``next_ticket_id``), shared checkout file,
    then ``origin/main`` (USR-314). A miss creates no ticket, no ledger file and no control store.
    The worktree file is read on its own: ``get_ticket`` merges the queue when this worktree is
    the project root and would return the row without writing a ledger line.
    """
    from core.demands import queue_store

    ledger = target_worktree / ".factory" / "demands" / "demands.json"
    store: Optional[Any] = DemandsStore(ledger) if ledger.is_file() else None
    if store is not None:
        ticket = _ledger_file_ticket(store, ticket_id)
        if ticket is not None:
            return ticket
    try:
        queued = queue_store.get_ticket(ticket_id)
    except queue_store.ControlStoreUnavailableError:
        queued = None
    if queued is not None:
        if queued.project_id != "darkfac":
            return queued
        writer = store if store is not None else DemandsStore(ledger)
        return writer.resolve_for_delivery(ticket_id)
    shared_ledger = PROJECT_ROOT / ".factory" / "demands" / "demands.json"
    if shared_ledger.is_file() and not _same_ledger(shared_ledger, ledger):
        shared = _ledger_file_ticket(DemandsStore(shared_ledger), ticket_id)
        if shared is not None:
            return shared
    return _ticket_from_origin_main(ticket_id, target_worktree)


def _same_ledger(left: Path, right: Path) -> bool:
    """True when both paths are the same ledger. A missing file still compares."""
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def _ticket_absent_result(
    ticket_id: str, target_worktree: Path, *, as_json: bool, return_result: bool
) -> Any:
    """Structured refusal: the id is not in the worktree, the queue, the shared checkout or origin/main."""
    worktree_ledger = target_worktree / ".factory" / "demands" / "demands.json"
    shared_ledger = PROJECT_ROOT / ".factory" / "demands" / "demands.json"
    print(
        f"[ERRO] Ticket {ticket_id} não encontrado no ledger de demandas. Locais procurados: "
        f"(1) ledger da worktree ({worktree_ledger}); "
        f"(2) fila durável (control store); "
        f"(3) checkout compartilhado ({shared_ledger}); "
        f"(4) origin/main (.factory/demands/demands.json, após git fetch).",
        file=sys.stderr,
    )
    payload = {
        "exit_code": 1,
        "ok": False,
        "cause": "ticket_absent",
        "error": f"Ticket {ticket_id} not found in demands store",
    }
    if as_json and not return_result:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    if return_result:
        return payload
    return 1


def _candidate_binding(rws: Any, repo: Path, default_branch: str) -> tuple[Optional[str], str]:
    """``(candidate_digest, policy_digest)`` of the tree the review stage would bind."""
    git_ws = rws.model_copy(update={"path": repo})
    return (
        stage_review._candidate_digest(git_ws, default_branch),
        stage_review._policy_digest(load_routing_config()),
    )


def _review_base_branch(ticket: UserTicket) -> str:
    """Default branch ``ReviewStage`` uses to hash the candidate. ``main`` if the project is unreadable."""
    try:
        project = _resolve_project(ticket)
    except Exception as exc:  # noqa: BLE001 - a missing project must not skip a real review
        logger.warning("projeto de %s indisponivel para o binding da revisao: %s", ticket.id, exc)
        return "main"
    branch = getattr(project, "default_branch", None)
    return branch if isinstance(branch, str) and branch else "main"


def _reuse_current_approval(ticket: UserTicket, rws: Any, repo: Path, default_branch: str) -> bool:
    """True when the last review round already approves this candidate. The reviewer agent must not run."""
    if ticket.project_id != "darkfac":
        return False
    candidate_digest, policy_digest = _candidate_binding(rws, repo, default_branch)
    if not ticket_engine.review_approves(rws, candidate_digest, policy_digest):
        return False
    ticket_engine.ensure_approved_verdict(rws)
    return True


def _resume_delivery_scoped(
    ticket_id: str,
    worktree_path: Optional[Path | str],
    skip_validation: bool,
    no_commit: bool,
    no_push: bool,
    as_json: bool,
    return_result: bool,
    holder: list[ProgressPublisher],
    stack: contextlib.ExitStack,
) -> Any:
    from core.git.autonomy import GitAutonomyManager
    from core.git.ticket_workspace import find_ticket_worktree

    target_worktree: Optional[Path] = None
    if worktree_path:
        target_worktree = Path(worktree_path).resolve()
        if not target_worktree.is_dir():
            print(f"[ERRO] Worktree especificada não existe: {target_worktree}", file=sys.stderr)
            if return_result:
                return {"exit_code": 1, "ok": False, "error": f"Worktree not found: {target_worktree}"}
            return 1
    else:
        target_worktree = find_ticket_worktree(ticket_id, PROJECT_ROOT)
        if not target_worktree:
            print(
                f"[ERRO] Nenhuma worktree encontrada para o ticket {ticket_id}. "
                f"Especifique o caminho via --worktree <caminho>.",
                file=sys.stderr,
            )
            if return_result:
                return {"exit_code": 1, "ok": False, "error": f"Worktree not found for {ticket_id}"}
            return 1

    from core.git.ticket_workspace import main_checkout_root
    try:
        git_root = main_checkout_root(target_worktree)
    except Exception:
        git_root = PROJECT_ROOT
    git_mgr = GitAutonomyManager(git_root)
    ticket = _resolve_resume_ticket(ticket_id, target_worktree)
    if ticket is None:
        return _ticket_absent_result(
            ticket_id, target_worktree, as_json=as_json, return_result=return_result
        )

    run_outcome.bind_attempt(ticket.id, ticket.project_id)

    session_probe_path = os.environ.get("DARKFAC_CODEX_SESSION_PATH", "").strip()
    if session_probe_path:  # USR-79: aviso somente leitura de chamada de ferramenta orfa
        from core.line.codex_session_probe import warn_if_unanswered

        warn_if_unanswered(session_probe_path, logger)

    # A resume typed by an operator (no launcher in this process, no parent launcher): the only case in
    # which a worktree cut before USR-375 S4 (no stage artifacts at all) gets its plan/build backfilled.
    standalone = not holder and not os.environ.get(local_cancel.ENV_PARENT)
    if holder:
        progress = holder[0]
    else:
        progress = open_progress(ticket.id, ticket.project_id, ticket.title)
        holder.append(progress)
        execution_registry.attach_progress(progress, ticket.id, title=ticket.title)  # USR-208
    run_outcome.bind_attempt(ticket.id, ticket.project_id, progress=progress)
    # USR-166: honour the ticket's cancel request (control file or signal). Reuses the launcher's scope
    # when the delivery runs in-process; a delivery subprocess joins the parent's run and never erases
    # the request it did not create.
    stack.enter_context(
        local_cancel.watch(
            ticket.id,
            progress.run_id,
            fresh=progress.owns_run and not os.environ.get(local_cancel.ENV_PARENT),
            not_before=local_cancel.LAUNCHED_AT,
        )
    )
    git_mgr.on_phase = lambda phase, status, message, cause: progress.phase(  # type: ignore[arg-type]
        phase, status, message, cause=cause
    )

    current_branch = git_mgr._current_branch(target_worktree)
    resume_cmd = (
        f"python C:\\dev\\DarkFac\\run_ticket.py --resume-delivery {ticket.id} "
        f"--worktree {target_worktree}"
    )

    if not as_json:
        print(f"\n[+] Retomando entrega do ticket {ticket.id}...")
        print(f"    Worktree: {target_worktree}")
        print(f"    Branch: {current_branch}")

    def cancelled_payload() -> Any:
        """Nothing is committed, pushed or merged after the cancellation (USR-166)."""
        message = _cancel_message()
        progress.cancel(message)
        print(f"[CANCELADO] Entrega do ticket {ticket.id} interrompida: {message}.", file=sys.stderr)
        print(f"[i] Worktree preservada: {target_worktree}", file=sys.stderr)
        payload = {
            "exit_code": EXIT_CANCELLED,
            "ok": False,
            "cause": "cancelled",
            "ticket_id": ticket.id,
            "branch": current_branch,
            "worktree": str(target_worktree),
            "resume_command": resume_cmd,
        }
        if as_json and not return_result:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        return payload if return_result else EXIT_CANCELLED

    try:
        return _deliver_worktree(
            git_mgr, ticket, target_worktree, current_branch, resume_cmd,
            skip_validation, no_commit, no_push, as_json, return_result, progress, cancelled_payload,
            standalone=standalone,
        )
    except cancellation.RunCancelledError:
        return cancelled_payload()


def _deliver_sync(
    git_mgr: Any,
    ticket: UserTicket,
    target_worktree: Path,
    current_branch: str,
    resume_cmd: str,
    no_commit: bool,
    as_json: bool,
    return_result: bool,
    progress: ProgressPublisher,
    cancelled_payload: Any,
    external_project: bool,
    base_branch: str,
) -> tuple[bool, Any]:
    """Commit pending changes and rebase on the base branch (steps 1-2 of the delivery).

    Returns (True, result) when the delivery must stop here, else (False, current_sha).
    """
    progress.phase("gate", "running", f"sincronizando com origin/{base_branch} antes do portao")
    # An interrupted cherry-pick replay must be undone before committing a half-resolved tree.
    replay_restored = _restore_interrupted_replay(target_worktree)
    if replay_restored and not no_commit and git_mgr.is_dirty(cwd=target_worktree):
        if not as_json:
            print("[+] Comitando alterações pendentes antes do rebase...")
        git_mgr.commit_ticket(
            ticket_id=ticket.id,
            title=ticket.title,
            scope="core" if not ticket.tags else ticket.tags[0].replace("user-", ""),
            cwd=target_worktree,
            exclude_ledger=not external_project,
        )
    if not external_project and not no_commit:
        git_mgr.settle_ledger_projection(ticket, target_worktree)

    current_sha = git_mgr.get_current_sha(target_worktree)

    # 2. Rebase on origin/main
    if _cancelled():
        return True, cancelled_payload()
    if not as_json:
        print(f"--> Sincronizando e rebaseando branch em origin/{base_branch}...")
    if external_project:
        ok, conflict_files, msg = rebase_on_project_base(target_worktree, base_branch, keep_conflict=True)
    else:
        ok, conflict_files, msg = rebase_on_origin_main(target_worktree, keep_conflict=True)
    if not ok:
        ok, conflict_files, msg = resolve_rebase_conflict(
            ticket, target_worktree, conflict_files, msg, resume_command=resume_cmd,
        )
    if not ok:
        _park_waiting_human(ticket, f"rebase_conflict: {', '.join(conflict_files) or msg}")
        return True, ticket_stages.rebase_conflict_result(
            ticket, target_worktree, current_branch, current_sha, resume_cmd, base_branch,
            conflict_files, msg, progress, as_json, return_result,
        )

    current_sha = git_mgr.get_current_sha(target_worktree)

    owner_action_changes = (
        repair_owner_action_duplicates_before_gate(git_mgr, ticket.id, target_worktree)
        if not external_project else []
    )
    if owner_action_changes:
        if not as_json:
            print(f"[+] OA renumerada apos sync com origin/main: {'; '.join(owner_action_changes)}")
        current_sha = git_mgr.get_current_sha(target_worktree)
    if not external_project:
        _record_build_binding(ticket, target_worktree, current_sha)
    return False, current_sha


_TERMINAL_QUEUE_STATUSES = frozenset({"completed", "cancelled", "canceled"})


def _commercial_acceptance_evidence(current: str | None, pr_url: str) -> str:
    """Keep prior evidence and record ``pr_url`` once, on its own line."""
    text = (current or "").strip()
    if not text:
        return pr_url
    if pr_url in text.splitlines():
        return text
    return f"{text}\n{pr_url}"


def _queue_status_value(ticket: UserTicket | None) -> str:
    if ticket is None:
        return ""
    status = ticket.status
    return str(getattr(status, "value", status) or "")


def _park_commercial_acceptance(ticket: UserTicket, pr_url: str) -> Optional[str]:
    """Persist ``waiting_human`` and the PR URL in the queue store.

    ``None`` means the row is confirmed. A string is a stable error code: the
    delivery must not report success. A second call with the same URL does not
    append another line and does not rewrite an already parked row.
    """
    from core.common.time import utc_now
    from core.demands import queue_store

    url = pr_url.strip()
    if not url:
        return "commercial_acceptance_missing_pr_url"
    try:
        current = queue_store.get_ticket(ticket.id)
    except queue_store.ControlStoreUnavailableError:
        logger.warning("Control store unavailable while parking %s for commercial acceptance", ticket.id)
        return "commercial_acceptance_persist_failed"
    except Exception:  # noqa: BLE001 - a queue outage must not look like a parked delivery
        logger.warning("Could not read %s before commercial-acceptance park", ticket.id, exc_info=True)
        return "commercial_acceptance_persist_failed"
    if current is not None and current.project_id != ticket.project_id:
        logger.warning(
            "Refusing to park %s: queue project_id %s does not match %s",
            ticket.id, current.project_id, ticket.project_id,
        )
        return "commercial_acceptance_persist_failed"
    status_value = _queue_status_value(current)
    if status_value in _TERMINAL_QUEUE_STATUSES:
        logger.warning("Refusing to park %s: queue status is %s", ticket.id, status_value)
        return "commercial_acceptance_persist_failed"
    base = current if current is not None else ticket
    evidence = _commercial_acceptance_evidence(base.delivery_evidence, url)
    if (
        current is not None
        and status_value == DeliveryStatus.WAITING_HUMAN.value
        and (current.delivery_evidence or "").strip() == evidence
    ):
        return None
    updated = base.model_copy(update={
        "status": DeliveryStatus.WAITING_HUMAN,
        "delivery_evidence": evidence,
        "updated_at": utc_now(),
    })
    try:
        queue_store.register_ticket(updated)
        confirmed = queue_store.get_ticket(ticket.id)
    except queue_store.ControlStoreUnavailableError:
        logger.warning("Control store unavailable while writing commercial acceptance for %s", ticket.id)
        return "commercial_acceptance_persist_failed"
    except Exception:  # noqa: BLE001 - a queue outage must not look like a parked delivery
        logger.warning("Could not park %s for commercial acceptance", ticket.id, exc_info=True)
        return "commercial_acceptance_persist_failed"
    confirmed_evidence = (confirmed.delivery_evidence or "") if confirmed is not None else ""
    confirmed_ok = (
        _queue_status_value(confirmed) == DeliveryStatus.WAITING_HUMAN.value
        and url in confirmed_evidence.splitlines()
    )
    if not confirmed_ok:
        logger.warning("Commercial acceptance park for %s did not read back", ticket.id)
        return "commercial_acceptance_persist_failed"
    return None


def _gate_commercial_acceptance_park(ticket: UserTicket, project: Any, delivery: Any) -> Any:
    """Failed report when a commercial-acceptance PR could not be parked; otherwise None."""
    if not getattr(delivery, "ok", False):
        return None
    if not getattr(project, "requires_commercial_acceptance", False):
        return None
    if getattr(delivery, "action", None) != "awaiting_commercial_acceptance":
        return None
    error = _park_commercial_acceptance(ticket, str(getattr(delivery, "pr_url", None) or ""))
    if error is None:
        return None
    from core.git.autonomy import DeliveryReport

    return DeliveryReport(
        ok=False,
        action="error",
        pr_url=getattr(delivery, "pr_url", None),
        branch=getattr(delivery, "branch", None),
        message=error,
    )


def _deliver_external_project(
    git_mgr: Any,
    ticket: UserTicket,
    target_worktree: Path,
    no_push: bool,
    progress: ProgressPublisher,
    project: Any,
) -> tuple[Any, bool]:
    """Branch delivery (PR/merge/deploy/smoke) of an external project: (report, a smoke really ran)."""
    from core.git.autonomy import DeliveryReport, _run_git

    ledger_dirty = _run_git(["status", "--porcelain", "--", LEDGER_RELATIVE], cwd=target_worktree)
    if ledger_dirty.returncode != 0 or (ledger_dirty.stdout or "").strip():
        return DeliveryReport(
            ok=False,
            action="staged_inspect_failed",
            branch=git_mgr._current_branch(target_worktree),
            message=f"External project {ticket.project_id} has dirty or untracked {LEDGER_RELATIVE}; refusing to commit.",
        ), False
    if git_mgr.is_dirty(cwd=target_worktree):
        git_mgr.commit_ticket(
            ticket_id=ticket.id, title=ticket.title, cwd=target_worktree,
            custom_message=f"feat: {ticket.title} [{ticket.id}]",
        )
    if no_push:
        return None, False
    smoke_ran = False
    delivery = git_mgr.deliver_branch(
        ticket.id, ticket.title, cwd=target_worktree, base=project.default_branch,
        merge=not project.requires_commercial_acceptance, kind="implementation",
        project_id=ticket.project_id,
    )
    if delivery.action == "conflict" and getattr(delivery, "conflict_files", None):
        # main moved while CI ran (PH-06 vs PH-07 on README.md): the merge-time re-sync gives
        # up on any conflict. Settle it like the pre-gate sync and deliver once more.
        ok, files, msg = rebase_on_project_base(target_worktree, project.default_branch, keep_conflict=True)
        if not ok:
            ok, files, msg = resolve_rebase_conflict(ticket, target_worktree, files, msg)
        if ok:
            delivery = git_mgr.deliver_branch(
                ticket.id, ticket.title, cwd=target_worktree, base=project.default_branch,
                merge=not project.requires_commercial_acceptance, kind="implementation",
                project_id=ticket.project_id,
            )
    if delivery.ok and delivery.action == "no_changes" and not project.requires_commercial_acceptance:
        # An earlier attempt merged and then failed (e.g. network during smoke). Nothing is left to push, but
        # smoke and closing the ticket still are; without a merged commit this is not a delivery at all.
        delivery.merge_sha = _merged_ticket_sha(ticket.id, project.default_branch, git_mgr.root)
        if not delivery.merge_sha:
            delivery.ok = False
            delivery.message = f"Nothing to deliver and no commit cites [{ticket.id}] on origin/{project.default_branch}."
    if delivery.ok and delivery.merge_sha and project.deploy is not None:
        progress.phase("deploy", "running", f"deploy pós-merge do projeto {project.id}")
        release_error, smoke_ran = _release_external_project(
            project, ticket, delivery, progress, git_mgr.root
        )
        if release_error:
            progress.phase("deploy", "failed", release_error, cause="project_release_failed")
            delivery.ok = False
            delivery.action = "error"
            delivery.message = release_error
        else:
            progress.phase("deploy", "succeeded", f"deploy e smoke do projeto {project.id} aprovados")
    elif delivery.ok and delivery.merge_sha and (project.smoke or (project.commands.smoke and project.path)):
        smoke_error = (_smoke_external_project(project) if project.smoke
                       else _smoke_merged_external(project, delivery.merge_sha))
        if smoke_error:
            progress.phase("deploy", "failed", smoke_error, cause="project_smoke_failed")
            delivery.ok = False
            delivery.action = "error"
            delivery.message = smoke_error
        else:
            smoke_ran = True
    if delivery.ok and delivery.merge_sha and not project.requires_commercial_acceptance:
        _complete_external_ticket(ticket, delivery.merge_sha, getattr(delivery, "pr_url", None))

    parked = _gate_commercial_acceptance_park(ticket, project, delivery)
    if parked is not None:
        return parked, smoke_ran
    return delivery, smoke_ran


def _merged_ticket_sha(ticket_id: str, base: str, cwd: Path) -> Optional[str]:
    """Newest commit on ``origin/<base>`` whose subject cites ``[ticket_id]``, or None."""
    from core.git.autonomy import _run_git

    log = _run_git(["log", f"origin/{base}", "-F", f"--grep=[{ticket_id}]", "--format=%H%x09%s"], cwd=cwd)
    if log.returncode != 0:
        return None
    rows = (line.partition("\t") for line in (log.stdout or "").splitlines())
    return next((sha for sha, _tab, subject in rows if f"[{ticket_id}]" in subject), None)


def _smoke_merged_external(project: Any, merge_sha: str) -> Optional[str]:
    """Local ``commands.smoke`` on a detached checkout of the merge sha (project without deploy).

    Returns the failure detail, or None when setup and smoke passed. Without this a product with
    ``deploy: null`` finished with ``smoke_ok=null`` and never counted for the V0 proof.
    """
    import tempfile

    from core.git.autonomy import _run_git
    from core.line.agent_cli import redact_secrets
    from core.projects.ticket_execution import ProjectExecutionError, run_project_commands, setup_project

    repo = Path(project.path)
    checkout = Path(tempfile.mkdtemp(prefix=f"smoke-{project.id}-"))
    _run_git(["fetch", "origin", "-q"], cwd=repo)
    added = _run_git(["worktree", "add", "--detach", str(checkout), merge_sha], cwd=repo)
    if added.returncode != 0:
        return f"smoke: checkout de {merge_sha[:12]} falhou: {(added.stderr or '').strip()[:200]}"
    try:
        report = setup_project(project, checkout, timeout_s=900)
        if report.ok:
            report = run_project_commands(project.commands.smoke, checkout, timeout_s=600, project=project)
        return None if report.ok else redact_secrets(report.combined_output)[-600:]
    except ProjectExecutionError as exc:
        return str(exc)
    finally:
        _run_git(["worktree", "remove", "--force", str(checkout)], cwd=repo)


def _complete_external_ticket(ticket: UserTicket, merge_sha: str, pr_url: Optional[str]) -> None:
    """Close a merged external ticket in the canonical queue (`complete_ticket` only runs for darkfac).

    Without this the ticket stayed `planned` after the merge and the fleet dispatched it again.
    """
    from datetime import datetime, timezone

    evidence = f"{merge_sha}:merged" + (f" ({pr_url})" if pr_url else "")
    try:
        from core.demands import queue_store

        current = queue_store.get_ticket(ticket.id)
        if current is not None:
            queue_store.register_ticket(current.model_copy(update={
                "status": DeliveryStatus.COMPLETED, "delivery_evidence": evidence,
                "updated_at": datetime.now(timezone.utc),
            }))
            return
        DemandsStore(PROJECT_ROOT / ".factory" / "demands" / "demands.json").update_status(
            ticket.id, DeliveryStatus.COMPLETED, delivery_evidence=evidence,
        )
    except Exception as exc:  # noqa: BLE001 - the merge already happened; the dispatcher still sees the marker
        logger.warning("Could not mark external ticket %s completed: %s", ticket.id, exc)


def _publish_resumed_prior_phases(
    progress: Any, rws: Any, target_worktree: Path, current_branch: str
) -> None:
    """Emit preflight/workspace/agent as succeeded when delivery opens a fresh progress run."""
    if not getattr(progress, "owns_run", False):
        return
    events = getattr(progress, "events", ()) or ()
    seen = {getattr(ev, "phase", None) for ev in events}
    if "agent" in seen:
        return
    try:
        build_harness = getattr(require_artifact(Stage.BUILD, rws), "harness", None) or None
    except Exception:  # noqa: BLE001
        build_harness = None
    if "preflight" not in seen:
        progress.phase(
            "preflight",
            "succeeded",
            "retomada de entrega: preflight anterior concluido",
            harness=build_harness,
        )
    if "workspace" not in seen:
        progress.phase(
            "workspace",
            "succeeded",
            f"worktree preservada: {target_worktree.name} ({current_branch})",
            harness=build_harness,
        )
    progress.phase(
        "agent",
        "succeeded",
        "BUILD preservado aproveitado na retomada de entrega",
        harness=build_harness,
    )


def _deliver_worktree(
    git_mgr: Any,
    ticket: UserTicket,
    target_worktree: Path,
    current_branch: str,
    resume_cmd: str,
    skip_validation: bool,
    no_commit: bool,
    no_push: bool,
    as_json: bool,
    return_result: bool,
    progress: ProgressPublisher,
    cancelled_payload: Any,
    standalone: bool = False,
) -> Any:
    """VALIDATE, REVIEW, MERGE and DEPLOY_SMOKE of one worktree (USR-375 S4).

    Each stage writes its artifact and `require_artifact` validates it before the next stage; the
    cancel request is checked before every step.
    """
    rws = ticket_engine.run_workspace(ticket, current_branch)

    def refused(stage: Stage, reason: str) -> Any:
        return _delivery_stage_refused(
            ticket, stage, reason, target_worktree, current_branch, resume_cmd, progress, as_json, return_result
        )

    try:
        _require_plan_and_build(ticket, rws, standalone, target_worktree)
    except StageArtifactMissing as exc:
        return refused(exc.stage, exc.reason)
    _publish_resumed_prior_phases(progress, rws, target_worktree, current_branch)
    ticket_engine.clear_delivery(rws, keep_validation=True)

    # 1. Commit uncommitted changes in worktree if any (required before rebase)
    if _cancelled():
        return cancelled_payload()
    external_project = ticket.project_id != "darkfac"
    project = None
    if external_project:
        from core.projects.registry import get_project_registry
        project = get_project_registry().get_project(ticket.project_id)
    base_branch = project.default_branch if project is not None else "main"
    finished, synced = _deliver_sync(
        git_mgr, ticket, target_worktree, current_branch, resume_cmd, no_commit, as_json,
        return_result, progress, cancelled_payload, external_project, base_branch,
    )
    if finished:
        return synced
    current_sha = synced

    # 3. Focal tests + Official Validation Gate, with in-place self-correction (USR-245).
    # A passed validation.json for this same candidate is kept and the gate does not run (USR-424).
    if _cancelled():
        return cancelled_payload()
    attempts_log: list[dict[str, Any]] = []
    candidate_digest, policy_digest = _candidate_binding(rws, target_worktree, _review_base_branch(ticket))
    reuse_validation = (
        ticket.project_id == "darkfac"
        and ticket_engine.keep_reusable_validation(rws, candidate_digest, policy_digest)
    )
    if reuse_validation:
        progress.phase("gate", "succeeded", "validacao vigente reutilizada para este candidato")
        if not as_json:
            print("[+] Validacao vigente para este candidato; portao nao reexecutado.")
    else:
        gate_outcome = _run_gate_with_self_correction(
            target_worktree, current_branch, current_sha, ticket, resume_cmd,
            skip_validation, as_json, return_result, progress, cancelled_payload,
            attempts_log, ci_fallback=not (no_commit or no_push),
        )
        if gate_outcome is not None:
            return gate_outcome
        if attempts_log and not as_json:
            print(_render_self_correction_log(attempts_log))
        ticket_engine.write_validation(
            rws, True,
            "skip_validation" if skip_validation
            else _validation_gate(attempts_log, "core/harness/runner.py --quick"),
            f"{len(attempts_log)} autocorrecao(oes)",
            candidate_digest=_candidate_binding(rws, target_worktree, _review_base_branch(ticket))[0] or "",
        )

    docs_outcome = _stage_docs_sync(
        ticket, target_worktree, current_branch, resume_cmd, as_json, return_result, progress, external_project
    )
    if docs_outcome is not None:
        return docs_outcome

    # REVIEW by another model family than the implementer; a change request goes back to the agent.
    if _cancelled():
        return cancelled_payload()
    review_outcome = _stage_review(
        ticket, target_worktree, current_branch, current_sha, resume_cmd, skip_validation, as_json,
        return_result, progress, cancelled_payload, rws,
    )
    if review_outcome is not None:
        return review_outcome
    if ticket.project_id == "darkfac" and load_routing_config().run_caps.review_required:
        bound_digest, bound_policy = _candidate_binding(
            rws, target_worktree, _review_base_branch(ticket),
        )
        if bound_digest and not ticket_engine.review_approves(rws, bound_digest, bound_policy):
            return refused(Stage.REVIEW, "review_not_bound_to_candidate")
    learning = ticket_extras.build_learning(target_worktree, ticket.id, f"origin/{base_branch}")
    try:
        require_artifact(Stage.VALIDATE, rws)
        require_artifact(Stage.REVIEW, rws)
    except StageArtifactMissing as exc:
        return refused(exc.stage, exc.reason)

    # 4. Autonomous Git Lifecycle Completion (PR, merge, cleanup)
    if _cancelled():
        return cancelled_payload()
    completion_report = None
    smoke_ran = False
    if external_project and project is not None and not no_commit:
        completion_report, smoke_ran = _deliver_external_project(
            git_mgr, ticket, target_worktree, no_push, progress, project
        )
    elif not no_commit:
        if _validated_by_ci(rws):  # also true for a validation reused by a later resume
            if no_push:
                return refused(Stage.VALIDATE, "validation_delegated_to_ci_requires_push")
            git_mgr.required_ci_check = CI_FALLBACK_CHECK
        completion_report = git_mgr.complete_ticket(
            ticket_id=ticket.id,
            cwd=target_worktree,
            auto_push=not no_push,
            auto_commit=True,
        )
        if _cancelled() and (completion_report is None or not completion_report.ok):
            return cancelled_payload()

    if _ci_is_red(completion_report) and not _cancelled():
        completion_report, red_twice = _retry_red_ci(
            git_mgr, ticket, target_worktree, completion_report, no_push, progress
        )
        if red_twice in {"ci_fix_requires_revalidation", "ci_fix_route_wait"}:
            return _delivery_route_wait(ticket, red_twice, target_worktree, current_branch,
                                        resume_cmd, progress, as_json, return_result)
        if red_twice is not None:
            return _ci_red_twice_result(
                ticket, red_twice, target_worktree, current_branch, resume_cmd, progress, as_json, return_result
            )

    delivered = completion_report is None or completion_report.ok
    current_sha = git_mgr.get_current_sha(target_worktree) if target_worktree.exists() else current_sha

    if not delivered:
        return ticket_stages.delivery_failure_result(
            ticket, completion_report, external_project, target_worktree, current_branch, current_sha,
            resume_cmd, progress, as_json, return_result,
        )

    awaiting_deploy = False
    if completion_report is not None and not no_push:
        pr_url, merge_sha = ticket_engine.merge_receipt_from(completion_report, current_branch, current_sha)
        try:
            ticket_engine.write_merge(rws, pr_url, merge_sha)
            require_artifact(Stage.MERGE, rws)
            run_outcome.merged(ticket.id, ticket.project_id)
            _stage_deploy_smoke(rws, ticket, project, merge_sha, external_project, progress, smoke_ran)
            awaiting_deploy = bool(getattr(require_artifact(Stage.DEPLOY_SMOKE, rws), "pending", False))
            ticket_extras.publish_learning(rws, learning)
        except (StageArtifactMissing, ValueError) as exc:
            stage = exc.stage if isinstance(exc, StageArtifactMissing) else Stage.MERGE
            return refused(stage, getattr(exc, "reason", str(exc)))
    else:
        progress.phase("deploy", "skipped", "merge e deploy desligados por --no-commit/--no-push")
    return ticket_stages.delivery_success_result(
        ticket, completion_report, target_worktree, current_branch, current_sha, attempts_log,
        as_json, return_result, progress, awaiting_deploy=awaiting_deploy,
        artifact_directory=ticket_engine.workspace.context_dir(rws),
    )


def _stage_docs_sync(
    ticket: UserTicket,
    target_worktree: Path,
    current_branch: str,
    resume_cmd: str,
    as_json: bool,
    return_result: bool,
    progress: ProgressPublisher,
    external_project: bool,
) -> Any:
    """DOCS stage (USR-376): None when manual, complexity ratchet and lint-imports pass, else a refusal.

    A violation sends the development agent back once to update the manual (same pattern as the gate's
    self-correction); if the manual is still out of sync the delivery is refused. A failure of the
    version-control query is infra, not a violation: it is logged and the stage passes. USR-398: the same
    pass runs the complexity ratchet and `lint-imports`, so fleet PRs do not go red in CI.
    """
    if external_project:
        return None
    feedback: Optional[str] = None
    for attempt in range(2):
        try:
            feedback = ticket_extras.pre_review_feedback(target_worktree)
        except RuntimeError as exc:
            logger.warning("docs-sync de %s nao verificado: %s", ticket.id, exc)
            return None
        if feedback is None:
            return None
        if attempt == 0:
            _invoke_fix_agent(target_worktree, ticket, "docs-sync", feedback)
            _changed, commit_error = _commit_fix_agent_changes_safely(target_worktree, ticket, "docs-sync")
            if commit_error:
                feedback = f"{feedback}\nfix_commit_failed: {commit_error}"
                break
    return _delivery_stage_refused(
        ticket, Stage.DOCS, feedback or "docs_sync", target_worktree, current_branch, resume_cmd,
        progress, as_json, return_result,
    )


_CI_LOG_KEYWORDS = ("FAILED", "Error", "assert", "docs-sync")
_CI_LOG_LIMIT = 3000


def _ci_is_red(report: Any) -> bool:
    delivery = getattr(report, "delivery", None)
    return report is not None and not report.ok and delivery is not None and delivery.action == "ci_failed"


def _ci_failure_feedback(message: str) -> str:
    """Last ~3000 chars of the failed-job log, keeping only the lines that name the failure (USR-409)."""
    lines = [ln for ln in message.splitlines() if any(k in ln for k in _CI_LOG_KEYWORDS)]
    return ("\n".join(lines) or message)[-_CI_LOG_LIMIT:]


def _retry_red_ci(
    git_mgr: Any, ticket: UserTicket, target_worktree: Path, report: Any, no_push: bool, progress: ProgressPublisher
) -> tuple[Any, Optional[str]]:
    """Repair CI once, persist the budget, and resume the entire validation path before publishing."""
    feedback = _ci_failure_feedback(report.delivery.message)
    record = run_outcome.ci_recovery_path(ticket.id)
    previous = json.loads(record.read_text(encoding="utf-8")) if record.exists() else {}
    if previous.get("attempts", 0) >= 1:
        record.parent.mkdir(parents=True, exist_ok=True)
        temporary = record.with_suffix(".tmp")
        temporary.write_text(json.dumps({**previous, "attempts": 1, "exhausted": True}), encoding="utf-8")
        os.replace(temporary, record)
        return report, f"ci_recovery_budget_exhausted: {feedback}"
    progress.phase("ci", "running", "CI vermelho: devolvendo o log ao agente (1x)")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"attempts": 1}), encoding="utf-8")
    result = _invoke_fix_agent(target_worktree, ticket, "ci-vermelho", feedback)
    _changed, commit_error = _commit_fix_agent_changes_safely(target_worktree, ticket, "ci-vermelho")
    if commit_error:
        return report, f"{feedback}\nfix_commit_failed: {commit_error}"
    if result is None and not _changed:
        return report, "ci_fix_route_wait"
    record.parent.mkdir(parents=True, exist_ok=True)
    temporary = record.with_suffix(".tmp")
    temporary.write_text(json.dumps({"attempts": 1}), encoding="utf-8")
    os.replace(temporary, record)
    return report, "ci_fix_requires_revalidation" if _changed else f"ci_fix_no_changes: {feedback}"


def _reopen_after_ci_budget(ticket: UserTicket, target_worktree: Path, reason: str) -> bool:
    """Charge exhausted CI to the durable ticket budget before any ledger requeue."""
    from core.line.admission_store import AdmissionStore
    from core.paths import state_root

    run_outcome.record_failure(ticket.id, ticket.project_id, "ci_red", reason, repo=target_worktree)
    admission_store = AdmissionStore(state_root() / "admission.sqlite3")
    if admission_store.ticket_hold(project_id=ticket.project_id, ticket_id=ticket.id):
        return True
    try:
        store = DemandsStore(PROJECT_ROOT / ".factory" / "demands" / "demands.json")
        store.requeue_ticket(ticket.id, reason=reason, reopen=True)
        durable = store.get_ticket(ticket.id)
        status = getattr(durable, "status", None)
        return str(getattr(status, "value", status)) == "planned"
    except Exception as exc:
        logger.warning("Could not requeue %s after CI failure: %s", ticket.id, exc)
        return False


def _park_waiting_human(ticket: UserTicket, evidence: str) -> None:
    """Record a technical rebase failure. Never sets ``waiting_human`` and never asks the owner."""
    try:
        DemandsStore(PROJECT_ROOT / ".factory" / "demands" / "demands.json").update_status(
            ticket.id, DeliveryStatus.VALIDATING, delivery_evidence=f"technical_hold: {evidence}"
        )
    except Exception as exc:  # noqa: BLE001 - failure recording must not mask the CI failure
        logger.warning("Could not record CI failure for %s (%s): %s", ticket.id, evidence[:80], exc)


def _ci_red_twice_result(
    ticket: UserTicket, log: str, target_worktree: Path, current_branch: str, resume_cmd: str,
    progress: ProgressPublisher, as_json: bool, return_result: bool,
) -> Any:
    """Account all failed CI repairs without resetting the durable ticket budget."""
    if "fix_commit_failed:" in log and classify(log.split("fix_commit_failed:", 1)[1]) == "infra":
        cause = canonical_cause(log.split("fix_commit_failed:", 1)[1])
        result = _delivery_route_wait(ticket, cause, target_worktree, current_branch,
                                      resume_cmd, progress, as_json, return_result)
        progress.set_outcome(log, cause)
        return result
    exhausted = log.startswith("ci_recovery_budget_exhausted")
    cause = "ci_recovery_budget_exhausted" if exhausted else "ci_red_twice"
    message = f"CI vermelho duas vezes no PR: {log}"
    progress.phase("ci", "failed", message, cause=cause)
    progress.set_outcome(message, cause)
    _reopen_after_ci_budget(ticket, target_worktree, cause)
    print(f"[ERRO] Ticket {ticket.id}: {cause}. Worktree: {target_worktree}", file=sys.stderr)
    payload = {
        "exit_code": 1, "ok": False, "cause": cause, "error": log, "ticket_id": ticket.id,
        "branch": current_branch, "worktree": str(target_worktree), "resume_command": resume_cmd,
    }
    if as_json and not return_result:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return payload if return_result else 1


def _require_plan_and_build(ticket: UserTicket, rws: Any, standalone: bool, worktree: Path) -> None:
    """Delivery never starts without PLAN and BUILD artifacts (raises `StageArtifactMissing`).

    Exception: an operator's standalone `--resume-delivery` of a worktree cut before USR-375 S4 (no
    artifact at all) records a minimal plan/build so the old worktree can still go through VALIDATE,
    REVIEW and MERGE; the launcher and the fleet always produce both stages themselves.
    """
    if standalone and not ticket_engine.has_any(rws):
        logger.warning("resume-delivery de %s sem artefatos de estagio: plano/build minimos registrados", ticket.id)
        ticket_engine.write_demand(rws, ticket)
        ticket_engine.write_minimal_plan(rws, ticket)
        ticket_engine.write_research(rws, ticket_extras.legacy_research(ticket.id))
        ticket_engine.write_build(
            rws, None, [ticket.id],
            plan_digest=ticket_engine.plan_digest(rws),
            candidate_digest=_build_candidate_digest(ticket.id, worktree, project_id=ticket.project_id),
            worktree=str(worktree),
        )
    require_artifact(Stage.PLAN, rws)
    require_artifact(Stage.RESEARCH, rws)
    require_artifact(Stage.BUILD, rws)


def _delivery_stage_refused(
    ticket: UserTicket,
    stage: Stage,
    reason: str,
    target_worktree: Path,
    current_branch: str,
    resume_cmd: str,
    progress: ProgressPublisher,
    as_json: bool,
    return_result: bool,
) -> Any:
    """A delivery stage without its artifact: nothing further runs and the ticket is not delivered."""
    # DOCS: o texto do docs-sync lista nomes de arquivos (ex.: "quota"), entao so a cauda de commit pode ser infra.
    probe = reason.split("fix_commit_failed:", 1)[1] if stage == Stage.DOCS and "fix_commit_failed:" in reason else (
        "" if stage == Stage.DOCS else reason)
    cause = (canonical_cause(probe) if classify(probe) == "infra" else
             "review_changes_required" if stage == Stage.REVIEW else
             "docs_sync_failed" if stage == Stage.DOCS else f"stage_artifact_missing:{stage.value}")
    message = f"estagio {stage.value} sem artefato valido: {reason}"
    progress.phase("merge" if stage.value in ("MERGE", "DEPLOY_SMOKE") else "gate", "failed", message, cause=cause)
    progress.set_outcome(message, cause)
    print(f"[ERRO] Ticket {ticket.id}: {message}. Entrega interrompida.", file=sys.stderr)
    print(f"[i] Worktree preservada: {target_worktree}\n[i] Para retomar: {resume_cmd}", file=sys.stderr)
    payload = {
        "exit_code": 1, "ok": False, "cause": cause, "error": reason, "ticket_id": ticket.id,
        "branch": current_branch, "worktree": str(target_worktree), "resume_command": resume_cmd,
    }
    if as_json and not return_result:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return payload if return_result else 1


def _delivery_route_wait(
    ticket: UserTicket,
    cause: str,
    target_worktree: Path,
    current_branch: str,
    resume_cmd: str,
    progress: ProgressPublisher,
    as_json: bool,
    return_result: bool,
) -> Any:
    """No other-family reviewer now: keep the worktree, requeue (fleet requeue code), no failure."""
    message = f"estagio REVIEW aguardando revisor de outra familia: {cause}"
    from core.line.pending_delivery import schedule
    schedule(ticket.id, target_worktree, "review", resume_delivery=True, cause=cause)
    progress.phase("gate", "skipped", message, cause="route_wait")
    progress.set_outcome(message, "route_wait")
    print(f"[AGUARDANDO] Ticket {ticket.id}: {message} ({ROUTE_WAIT_MARKER}).", file=sys.stderr)
    print(f"[i] Worktree preservada: {target_worktree}\n[i] Para retomar: {resume_cmd}", file=sys.stderr)
    payload = {
        "exit_code": EXIT_ROUTE_WAIT, "ok": False, "cause": "route_wait", "error": cause, "ticket_id": ticket.id,
        "branch": current_branch, "worktree": str(target_worktree), "resume_command": resume_cmd,
    }
    if as_json and not return_result:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return payload if return_result else EXIT_ROUTE_WAIT


def _review_candidate(ticket: UserTicket, target_worktree: Path, rws: Any) -> Any:
    """One `stage_review.ReviewStage` round over the ticket diff; writes `review_verdict.json` on approve."""
    review_caps = list(stage_review._DEFAULT_HOST_CAPS)
    if (
        resolve_process_identity().execution_context == "headless"
        and not os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    ):
        review_caps = [c for c in review_caps if c != "harness:antigravity"]
    return stage_review.ReviewStage(host_caps=review_caps).run(
        _resolve_project(ticket), ticket.id, ws=rws, repo_dir=target_worktree, publish=False
    )


def _latest_review_feedback(rws: Any) -> str:
    from core.line import workspace as line_workspace

    reviews = sorted(line_workspace.context_dir(rws).glob("review-*.md"))
    return reviews[-1].read_text(encoding="utf-8", errors="replace") if reviews else ""


def _apply_review_fix_and_revalidate(
    ticket: UserTicket,
    target_worktree: Path,
    current_branch: str,
    current_sha: str,
    resume_cmd: str,
    skip_validation: bool,
    as_json: bool,
    return_result: bool,
    progress: ProgressPublisher,
    cancelled_payload: Any,
    rws: Any,
) -> tuple[Any, Optional[str]]:
    """Apply development autofix after `changes_required` and re-run the validation gate."""
    feedback = _latest_review_feedback(rws)
    _invoke_fix_agent(target_worktree, ticket, "revisao independente", feedback)
    _changed, commit_error = _commit_fix_agent_changes_safely(target_worktree, ticket, "revisao")
    if commit_error:
        return None, f"fix_commit_failed: {commit_error}"
    attempts_log: list[dict[str, Any]] = []
    gate_outcome = _run_gate_with_self_correction(
        target_worktree, current_branch, current_sha, ticket, resume_cmd,
        skip_validation, as_json, return_result, progress, cancelled_payload, attempts_log,
        ci_fallback=_validated_by_ci(rws),
    )
    if gate_outcome is not None:
        return gate_outcome, None
    if not skip_validation:
        ticket_engine.write_validation(
            rws,
            True,
            _validation_gate(attempts_log, "core/harness/runner.py --quick"),
            candidate_digest=_candidate_binding(rws, target_worktree, _review_base_branch(ticket))[0] or "",
        )
    return None, None


def _stage_review(
    ticket: UserTicket,
    target_worktree: Path,
    current_branch: str,
    current_sha: str,
    resume_cmd: str,
    skip_validation: bool,
    as_json: bool,
    return_result: bool,
    progress: ProgressPublisher,
    cancelled_payload: Any,
    rws: Any,
) -> Any:
    """REVIEW stage: None once the verdict is `approve`; otherwise the refusal/failure payload.

    `changes_required` reinvokes the development agent with the review, commits its fix and re-runs
    the gate before the next round. `run_caps.review_rounds` caps the fixes, and the final corrected
    candidate is always reviewed; when that review still returns `changes_required` the stage refuses
    without `fix_agent` or the gate, keeping the worktree and the review artifacts for resume.
    Infra route-fallback retries (`review_agent_crash`, timeouts, invalid JSON) switch routes
    without consuming `review_rounds`, bounded separately so they never loop forever.

    An approval whose binding still matches this candidate is reused: the reviewer agent does not run
    (USR-424). ``merge.json`` and the previous deploy report were already removed by ``clear_delivery``.
    """
    if not load_routing_config().run_caps.review_required:
        ticket_engine.ensure_approved_verdict(rws)
        progress.phase("review", "skipped", "revisao independente opcional (run_caps.review_required=false)")
        logger.info("estagio REVIEW: pulado por politica (run_caps.review_required=false)")
        if not as_json:
            print("--> Estagio REVIEW: pulado por politica (run_caps.review_required=false).")
        return None
    if _reuse_current_approval(ticket, rws, target_worktree, _review_base_branch(ticket)):
        logger.info("estagio REVIEW: aprovacao vigente para este candidato; revisor nao reexecutado")
        if not as_json:
            print("--> Estagio REVIEW: aprovacao vigente para este candidato; revisor nao reexecutado.")
        return None
    max_rounds = load_routing_config().run_caps.review_rounds
    max_route_retries = max(len(stage_review._DEFAULT_HOST_CAPS) * 2, 6)
    rounds_used = 0
    route_retries = 0
    cause = "review_not_attempted"
    # The cap counts fixes. Always review the final corrected candidate.
    while route_retries < max_route_retries:
        if _cancelled():
            return cancelled_payload()
        logger.info("estagio REVIEW: revisao por outra familia de modelo")
        if not as_json:
            print("--> Estagio REVIEW: revisao independente por outra familia de modelo...")
        try:
            result = _review_candidate(ticket, target_worktree, rws)
        except Exception as exc:  # noqa: BLE001 - a crashed review is a refused stage, never an approval
            logger.warning("Review of %s crashed: %s", ticket.id, exc)
            cause = f"review_error:{type(exc).__name__}: {exc}"
            break
        if result.outcome == "success":
            logger.info("revisao independente aprovada")
            return None
        cause = f"review_{result.outcome}:{result.cause_code or ''}"
        if _is_route_wait(result):
            return _delivery_route_wait(
                ticket, cause, target_worktree, current_branch, resume_cmd, progress, as_json, return_result
            )
        code = result.cause_code or ""
        # A previous run can leave the same rejected candidate at its round cap.
        # Apply its recorded feedback once on resume, never manufacture approval.
        resume_fix = rounds_used == 0 and code.startswith("review_exhausted_changes_required:")
        if (result.outcome != "retry" and not resume_fix) or "not_before" in code:
            break
        if resume_fix or code.startswith("retry:development"):
            if rounds_used >= max_rounds:
                break
            rounds_used += 1
            route_retries = 0
            gate_outcome, fix_error = _apply_review_fix_and_revalidate(
                ticket, target_worktree, current_branch, current_sha, resume_cmd,
                skip_validation, as_json, return_result, progress, cancelled_payload, rws,
            )
            if gate_outcome is not None:
                return gate_outcome
            if fix_error:
                cause = fix_error
                break
        else:
            route_retries += 1
    progress.set_outcome(cause, "review_changes_required")
    return _delivery_stage_refused(
        ticket, Stage.REVIEW, cause, target_worktree, current_branch, resume_cmd, progress, as_json, return_result
    )


def _stage_deploy_smoke(
    rws: Any, ticket: UserTicket, project: Any, merge_sha: str, external_project: bool, progress: ProgressPublisher,
    smoke_ran: bool = False,
) -> None:
    """DEPLOY_SMOKE artifact. An external project's deploy/smoke already ran in the delivery (a failure
    never reaches here); the factory's own deploy is the fleet's single post-merge redeploy."""
    if external_project and project is not None:
        if smoke_ran:  # a failing smoke never reaches here (the delivery failed)
            ticket_engine.write_deploy(
                rws, merge_sha, True, project.deploy is not None, "deploy e smoke do projeto aprovados"
            )
        else:  # final, not pending: the delivery completes and v0_proof does not count a smoke
            ticket_engine.write_deploy(
                rws, merge_sha, None, False, "nenhum smoke executado na entrega do projeto", smoke_applicable=False
            )
        return
    # Not run here: smoke_ok None = deploy pending (merged-awaiting-deploy), never a claimed smoke.
    ticket_engine.write_deploy(
        rws, merge_sha, None, False,
        "deploy pos-merge pendente: unico pelo fleet_dispatcher/scripts/dokploy_redeploy.py (fora do run_ticket)",
    )
    progress.phase(
        "deploy", "skipped", "deploy pos-merge nao faz parte do run_ticket (scripts/dokploy_redeploy.py)"
    )


def _describe_workspace(workspace: TicketWorkspace) -> str:
    """One-line description for the live board; progress text must never raise into the launcher."""
    try:
        return f"{workspace.path.name} ({workspace.branch}@{workspace.base_sha[:12]})"
    except Exception:  # noqa: BLE001
        return "worktree criada"


def _release_external_project(
    project: Any, ticket: UserTicket, report: Any, progress: ProgressPublisher, project_root: Path
) -> tuple[Optional[str], bool]:
    """Run the project's post-merge deploy/smoke flow, if declared: (error, a smoke really ran)."""
    if project.deploy is None or not getattr(report, "merge_sha", None):
        return None, False
    from core.line.stage_release import ReleaseStageHandler
    from core.workflow.control_contracts import Claim, JobKey, StageContext
    from datetime import datetime, timezone

    release_project = project.model_copy(update={"path": str(project_root)})
    handler = ReleaseStageHandler(release_project)
    run_id = progress.run_id or f"run-ticket-{ticket.id}"
    claim = Claim(
        job_key=JobKey(run_id=run_id, ticket_id=ticket.id, plan_version="run-ticket", stage="release", iteration=0),
        lease_id=f"run-ticket-{ticket.id}", owner="run_ticket", fencing_token=1,
        expires_at=datetime.now(timezone.utc).isoformat(),
    )
    context = StageContext(
        claim=claim, plan_ref=ticket.id, plan_digest=report.merge_sha, config_version="run-ticket",
        environment_ref="production", identity="run_ticket", route_ref="run_ticket", memory_version="0",
        input_refs=[report.pr_url or "", report.merge_sha],
    )
    result = handler.handle(context)
    if result.outcome != "success":
        return f"release do projeto {project.id} terminou em {result.outcome}: {result.cause_code or ''}", False
    return None, handler.smoke_ran


def _smoke_external_project(project: Any) -> Optional[str]:
    """Run registered HTTP smoke checks for a project without a deployment adapter."""
    if project.deploy is not None or not project.smoke:
        return None
    from core.line.stage_release import _run_smoke_http

    failures: list[str] = []
    for check in project.smoke:
        ok, detail = _run_smoke_http(check, retries=1, delay_s=0, sleep=lambda _seconds: None)
        if not ok:
            failures.append(detail)
    return "\n".join(failures) if failures else None


def _emit_delivery_marker(
    args: argparse.Namespace,
    ticket: UserTicket,
    completion_info: dict[str, Any],
    progress: ProgressPublisher,
    *,
    delivered: bool,
) -> None:
    if not delivered:
        return
    stream = sys.stderr if args.json else sys.stdout
    status = completion_info.get("status")
    if ticket.project_id != "darkfac":
        if args.no_commit or args.no_push:
            return
        if status == "awaiting_commercial_acceptance":
            progress.set_outcome("PR externo aberto aguardando aceite comercial", "awaiting_commercial_acceptance")
            print("[DELIVERY_EXTERNAL]", file=stream)
        elif status == "delivered":
            progress.set_outcome("entrega externa concluida", "delivered")
            print("[DELIVERY_EXTERNAL]", file=stream)
    elif status == "merged_awaiting_deploy":
        progress.set_outcome("mergeado, aguardando deploy pos-merge", "merged_awaiting_deploy")
        print("[DELIVERY_MERGED]", file=stream)


@run_outcome.tracked
def main(argv: Optional[list[str]] = None) -> int:
    """Run the launcher and report its phases to the live line board (USR-140, best-effort)."""
    box: list[ProgressPublisher] = []
    code = 1
    try:
        code = _main(argv, box)
        return code
    finally:
        if box:
            box[0].release()
            if code == EXIT_CANCELLED:
                box[0].cancel(_cancel_message())
            else:
                if code != 0:
                    box[0].set_outcome(f"run_ticket terminou com codigo {code}", f"exit_{code}", only_if_unset=True)
                box[0].finish(code == 0)
            # USR-455 T3: one credential-free line on the launcher's own stderr, so a silent publish
            # failure (or a confirmed publication) is visible without reading a log file.
            print(ticket_stages.publish_status_line(ticket_stages.publish_status(box[0])), file=sys.stderr)


def _main(argv: Optional[list[str]], box: list[ProgressPublisher]) -> int:
    """Parse the arguments and run; the cancellation scope of the run lives as long as this call."""
    with contextlib.ExitStack() as stack:
        return _run(argv, box, stack)


def _request_cancel(args: argparse.Namespace) -> int:
    """`--cancel TICKET_ID`: ask the run in progress for that ticket to stop (USR-166)."""
    target = args.cancel if isinstance(args.cancel, str) and args.cancel.strip() else args.ticket_id
    if not target:
        print("[ERRO] --cancel requer um TICKET_ID.", file=sys.stderr)
        return 1
    path = local_cancel.request_cancel(target.strip())
    print(
        f"[+] Cancelamento do ticket {target.strip()} solicitado ({path}). "
        f"O run_ticket em andamento encerra o agente (e a arvore de processos) em ate alguns segundos "
        f"e nao faz commit nem push depois disso."
    )
    return 0


def _needs_line_lock(args: argparse.Namespace) -> bool:
    """False for invocations that never touch pytest/the Desktop worker/the agent (USR-250).

    ``--dry-run`` only inspects quotas/routing, ``--create --queue-only`` only registers a ticket row
    (its own throwaway worktree, no agent, no gate), and no ticket at all just prints the quota report;
    none of these is the contention this guards against.
    """
    if args.dry_run:
        return False
    if args.create and args.queue_only:
        return False
    if not args.resume_delivery and not args.ticket_id and not args.create:
        return False
    return True


def _resume_delivery_target(args: argparse.Namespace) -> Optional[str]:
    if not args.resume_delivery:
        return None
    return (
        args.resume_delivery
        if isinstance(args.resume_delivery, str) and args.resume_delivery.strip()
        else args.ticket_id
    )


def _report_pre_receipt_refusal(args: argparse.Namespace, cause: str, error: str) -> None:
    """Official cause line for a run that stops before publishing its admission receipt (USR-520 T2).

    The owner express lane reads this line from the child log. ``--json`` runs keep their structured
    payload as the only machine output.
    """
    if args.json:
        return
    from core.line.agent_cli import redact_secrets

    detail = redact_secrets(" ".join(str(error).split()))[:500]
    print(f"[ERRO NA ENTREGA] causa: {cause}; erro: {detail}", file=sys.stderr)


def _stage_line_lock(args: argparse.Namespace, stack: contextlib.ExitStack, resume_target: Optional[str]) -> Optional[int]:
    """Line lock (USR-250): one run_ticket at a time per shared checkout. Returns an exit code on refusal."""
    # 000. Line lock (USR-250): one run_ticket (this main flow, or a standalone --resume-delivery) at a
    # time per shared checkout. Acquired before anything else -- quota probe, ticket creation, worktree --
    # so a second launch is refused on the spot instead of discovering the collision after paying for it.
    # The delivery subprocess this same run later spawns for itself inherits the lock (ENV_INHERITED,
    # set on its environment below) instead of trying to acquire it a second time.
    if not _needs_line_lock(args):
        return None
    recovery = bool(getattr(args, "recovery", False) or os.environ.get("DARKFAC_RECOVERY_MODE") == "1")
    if recovery:
        # This admission probe is best-effort: it reserves no slot and another run can
        # acquire one immediately afterward. The official runner acquires the same lock
        # again at gate time and remains authoritative if capacity changes meanwhile.
        from core.harness import suite_lock

        try:
            probe = suite_lock.SuiteLock(timeout_sec=0)
            probe.acquire()
            probe.release()
        except suite_lock.SuiteLockTimeout as exc:
            if args.json:
                print(json.dumps({"status": "wait", "cause": "gate_busy", "stage": "GATE",
                                  "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
            else:
                print(f"[WAIT] gate_busy: {exc}", file=sys.stderr)
            _report_pre_receipt_refusal(args, "gate_busy", str(exc))
            return EXIT_ROUTE_WAIT
        except Exception as exc:  # noqa: BLE001 - unknown probe state is a structured wait
            cause = f"gate_probe_failed:{type(exc).__name__}"
            if args.json:
                print(json.dumps({"status": "wait", "cause": cause, "stage": "GATE"},
                                 ensure_ascii=False), file=sys.stderr)
            else:
                print(f"[WAIT] {cause}", file=sys.stderr)
            _report_pre_receipt_refusal(args, "gate_probe_failed", cause)
            return EXIT_ROUTE_WAIT
    lock_label = resume_target or args.ticket_id or (f"novo:{args.title}" if args.create else "desconhecido")
    fleet_mode = getattr(args, "fleet", False) or line_lock.is_fleet_mode()
    host_id = getattr(args, "host_id", None) or line_lock.resolve_host_id()
    project_id = getattr(args, "project", "darkfac") or "darkfac"
    if fleet_mode:
        os.environ["DARKFAC_FLEET_MODE"] = "1"
    try:
        stack.enter_context(
            line_lock.guard(
                lock_label,
                fleet_mode=fleet_mode,
                host_id=host_id,
                project_id=project_id,
                run_id=getattr(args, "run_id", None) or os.environ.get("DARKFAC_RUN_ID"),
                max_fleet_slots=1 if recovery else 3,
                # USR-330: a manual start reserves ticket/project in the canonical store (the same
                # unique-active-ticket reservation the line's admission takes) before any effect.
                require_reservation=bool(resume_target or args.ticket_id),
            )
        )
    except line_lock.LineLockHeld as exc:
        if args.json:
            print(json.dumps({
                "status": "refused", "reason": "canonical_ownership_conflict",
                "ticket_id": lock_label, "existing_execution": exc.info.to_dict(), "message": str(exc),
            }, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"\n{exc}\n", file=sys.stderr)
        _report_pre_receipt_refusal(args, "canonical_ownership_conflict", str(exc))
        return 2
    except line_lock.ReservationConflictError as exc:
        if args.json:
            print(json.dumps({
                "status": "refused", "reason": "canonical_ownership_conflict",
                "ticket_id": lock_label,
                "existing_execution": getattr(exc, "existing_execution", None) or {"details": str(exc)},
                "message": f"[RESERVA DE FROTA] {exc}",
            }, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"\n[RESERVA DE FROTA] {exc}\n", file=sys.stderr)
        _report_pre_receipt_refusal(args, "canonical_ownership_conflict", str(exc))
        return 2
    return None


def _execution_context(args: argparse.Namespace) -> str:
    """Resolve this process role from its launch contract before legacy fleet signals."""
    if getattr(args, "fleet", False) or line_lock.is_fleet_mode():
        return "headless"
    declared = os.environ.get("DARKFAC_EXECUTION_CONTEXT", "").strip().lower()
    if declared:
        return declared
    return "interactive"


def _process_identity(args: argparse.Namespace) -> ProcessHarnessIdentity:
    """This run's harness identity (USR-471): the single path every headless/interactive stage
    uses instead of calling ``detect_operating_harness`` directly. A fleet/``--fleet`` run never
    inherits the parent chat's ``DARKFAC_OPERATING_HARNESS``/autodetection signals -- only an
    explicit declaration passed to this very process would count, and none exists here yet."""
    return resolve_process_identity(execution_context=_execution_context(args))


def _stage_check_harness(args: argparse.Namespace) -> Optional[int]:
    if args.harness:
        requested = args.harness.lower().strip()
        if _execution_context(args) == "headless" and requested == "antigravity":
            print("[ERRO] Antigravity nao e elegivel para desenvolvimento headless/frota.", file=sys.stderr)
            _report_pre_receipt_refusal(args, "headless_context", "antigravity indisponivel em contexto headless")
            return 2
    # Fail before any side effect (quota probe, ticket creation, agent call) when the requested harness
    # cannot do what development needs: capabilities are declared, never assumed.
    if args.harness and not (args.create and args.queue_only) and not supports(args.harness, DEVELOPMENT_MODE):
        requested = args.harness.lower().strip()
        declared = ", ".join(sorted(HARNESS_CAPABILITIES.get(requested, frozenset()))) or "nenhuma (harness desconhecido)"
        writers = ", ".join(sorted(h for h, modes in HARNESS_CAPABILITIES.items() if DEVELOPMENT_MODE in modes))
        print(
            f"[ERRO] O harness '{requested}' não suporta o modo '{DEVELOPMENT_MODE}' exigido pelo desenvolvimento "
            f"(capacidades declaradas: {declared}).\n"
            f"Harnesses com escrita: {writers}. Nenhum agente foi consumido.",
            file=sys.stderr,
        )
        _report_pre_receipt_refusal(args, "harness_unsupported", f"harness {requested} sem modo de escrita")
        return 2
    return None


def _stage_intake(args: argparse.Namespace) -> tuple[Optional[UserTicket], int]:
    """Ticket resolution or creation. Returns (ticket, 0) to continue, or (None, exit_code) to stop."""
    store = DemandsStore(PROJECT_ROOT / ".factory" / "demands" / "demands.json")
    if args.create:
        if not args.title:
            print("[ERRO] --title é obrigatório para criar um novo ticket.", file=sys.stderr)
            return None, 1
        try:
            if args.queue_only:
                queued = _queue_ticket_isolated(args)
            else:
                # The row is NOT written to the shared checkout's ledger: it is added to the ticket's own
                # worktree ledger below and travels in the implementation commit (USR-69/USR-75).
                ticket = _build_ticket(args, store)
        except UnknownProjectError as exc:
            print(
                f"[ERRO] Projeto '{exc.project_id}' não está no registro; nenhum ticket foi registrado. "
                f"Projetos conhecidos: {', '.join(exc.known)}.",
                file=sys.stderr,
            )
            return None, 2
        if args.queue_only:
            if queued is None:
                print("[ERRO] Não foi possível registrar o ticket na fila (control store indisponível).", file=sys.stderr)
                return None, 1
            print(f"[+] Ticket {queued.id} registrado na fila de desenvolvimento: '{queued.title}'")
            return None, 0
        if not args.json:
            print(f"\n[+] Novo ticket criado: {ticket.id} - '{ticket.title}'")
        return ticket, 0
    if args.ticket_id:
        ticket = _dispatched_ticket(args.ticket_id) or store.get_ticket(args.ticket_id)
        if ticket is None:  # USR-335: checkout compartilhado atrasado; procurar no ledger de origin/main
            ticket = _ticket_from_origin_main(args.ticket_id, PROJECT_ROOT)
        if ticket is None:
            print(f"[ERRO] Ticket {args.ticket_id} não encontrado no backlog.", file=sys.stderr)
            _report_pre_receipt_refusal(args, "ticket_not_found", f"ticket {args.ticket_id} ausente no backlog")
            return None, 1
        if not args.json:
            print(f"\n[+] Ticket carregado: {ticket.id} - '{ticket.title}'")
        return ticket, 0
    # No ticket specified; display quota report and exit
    if not args.json:
        print("\nNenhum ticket especificado. Use: python run_ticket.py <TICKET_ID> ou python run_ticket.py --create --title '...'")
    return None, 0


_DEV_CAPS = ["harness:claude", "harness:codex", "harness:grok", "harness:antigravity"]


def _stage_route(
    args: argparse.Namespace,
    ticket: UserTicket,
    quotas: dict[str, Any],
    override_granted: bool,
    progress: ProgressPublisher,
    identity: ProcessHarnessIdentity,
) -> Any:
    """Routing decision. Returns (harness, model, reason) or an int exit code."""
    execution_context = identity.execution_context
    effective_operating = identity.harness
    caps = [cap for cap in _DEV_CAPS if execution_context != "headless" or cap != "harness:antigravity"]
    if args.harness:
        target_harness = args.harness.lower().strip()
        if execution_context == "headless" and target_harness == "antigravity":
            print("[ERRO] Antigravity nao e elegivel para desenvolvimento headless/frota.", file=sys.stderr)
            progress.phase("preflight", "failed", "antigravity indisponivel em contexto headless", cause="headless_context")
            _report_pre_receipt_refusal(args, "headless_context", "antigravity indisponivel em contexto headless")
            return 2
        harness_info = quotas.get(target_harness)
        if harness_info and harness_info["is_critical"] and not override_granted:
            quota_reason = ("sem medidor verificável" if harness_info["headroom"] is None
                            else f"cota crítica ({harness_info['headroom']}% restante <= 15.0%)")
            print(
                f"\n[BLOQUEIO DE SEGURANÇA - FAIL-CLOSED]\n"
                f"O harness solicitado '{target_harness}' está {quota_reason}.\n"
                f"Execução recusada para proteger o saldo da conta.\n"
                f"Para forçar mesmo assim, forneça --force ou inclua autorização explícita no prompt.\n",
                file=sys.stderr,
            )
            progress.phase(
                "preflight", "failed", f"harness {target_harness} recusado: {quota_reason}", cause="quota_critical"
            )
            # Find recommended healthy harness
            rec_route = pick(
                "development", caps, mode=DEVELOPMENT_MODE, project_id=ticket.project_id,
                complexity=_routing_complexity(ticket), execution_context=execution_context,
            )
            if rec_route:
                print(f"--> Recomendação do Roteador: {rec_route[0].upper()}", file=sys.stderr)
            _report_pre_receipt_refusal(args, "quota_critical", f"harness {target_harness} recusado: {quota_reason}")
            return 2

        if not args.json:
            if harness_info and harness_info["is_critical"] and override_granted:
                print(f"[AVISO] Override explícito do usuário ativo: executando em {target_harness} com quota crítica ou desconhecida.")
            else:
                print(f"[+] Harness explicitamente selecionado: {target_harness}")
        return target_harness, None, "explicit_harness"

    # Automatic router resolution via Dynamic Headroom, among harnesses that can write.
    # A fleet executor re-picks from the current quota. The parent chat's preference is not a route.
    if effective_operating and not args.json:
        print(f"[+] Harness de operacao detectado: {effective_operating}")
    route = pick(
        "development", caps, mode=DEVELOPMENT_MODE, operating_harness=effective_operating,
        project_id=ticket.project_id, complexity=_routing_complexity(ticket),
        execution_context=execution_context,
    )
    if route is None:
        progress.phase("preflight", "failed", "nenhuma rota disponivel (cotas <= 15%)", cause="no_route")
        print(
            "\n[ERRO] Nenhuma rota disponível: todas as contas de assinatura estão <= 15% e OpenRouter sem saldo confirmado.",
            file=sys.stderr,
        )
        _report_pre_receipt_refusal(args, "no_route", "nenhuma rota disponivel (cotas <= 15%)")
        return 2
    selected_harness, selected_model = route
    preferred_operating = effective_operating is not None and selected_harness == effective_operating
    if not args.json:
        print(
            f"[+] Roteador selecionou automaticamente: {selected_harness.upper()} "
            f"(Modelo: {selected_model or 'default'}, modo: {DEVELOPMENT_MODE})"
            + (" (preferencia: harness de operacao)" if preferred_operating else "")
        )
    return selected_harness, selected_model, ("operating_harness_preferred" if preferred_operating else "headroom")


def _stage_workspace(
    args: argparse.Namespace, ticket: UserTicket, progress: ProgressPublisher
) -> tuple[Optional[TicketWorkspace], int]:
    """Own worktree (USR-69): the agent, the gate and the commit never touch the shared checkout."""
    from core.git.ticket_workspace import WorkspaceError

    progress.phase("workspace", "running", "criando worktree propria a partir de origin/main")
    try:
        workspace = _prepare_workspace(args, ticket)
    except SharedCheckoutDirty as exc:
        progress.phase("workspace", "failed", "checkout compartilhado sujo", cause="shared_checkout_dirty")
        print(f"[ERRO] {exc}", file=sys.stderr)
        _report_pre_receipt_refusal(args, "shared_checkout_dirty", ", ".join(exc.paths[:15]))
        return None, 3
    except (WorkspaceError, RuntimeError) as exc:
        progress.phase("workspace", "failed", str(exc), cause="workspace_error")
        print(f"[ERRO] Não foi possível criar a worktree do ticket {ticket.id}: {exc}", file=sys.stderr)
        _report_pre_receipt_refusal(args, "workspace_error", str(exc))
        return None, 1
    progress.phase("workspace", "succeeded", _describe_workspace(workspace))
    if not args.json:
        print(
            f"[+] Worktree própria: {workspace.path} "
            f"(branch {workspace.branch}, base {workspace.base_ref}@{workspace.base_sha[:12]})"
        )
    return workspace, 0


def _run_dev_agent(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    quotas: dict[str, Any],
    selected_harness: Optional[str],
    selected_model: Optional[str],
    progress: ProgressPublisher,
    extra_prompt: str = "",
    pinned: Optional[bool] = None,
) -> Any:
    """Runs the development agent with the line's retry policy; returns the retry report.

    `extra_prompt` scopes the run to one sub-ticket of a multi-ticket plan (USR-375 S4).
    `pinned` overrides ``bool(args.harness)``: after PLAN a critical or unknown pin is discarded
    and the fresh route must be allowed to fall through (USR-428)."""
    dev_prompt = ticket_stages.build_dev_prompt(ticket, workspace) + extra_prompt

    def _build_request(harness: str, model: Optional[str]) -> AgentRequest:
        continuation = ticket_stages.continuation_prompt(workspace, LEDGER_RELATIVE)
        cli_model, cli_effort = harness_cli_pin(
            harness, model, stage="development", config=load_routing_config(),
            complexity=_routing_complexity(ticket),
        )
        return AgentRequest(
            prompt=headless_development_preamble(
                harness, quotas.get(harness, {}).get("headroom")
            ) + dev_prompt + continuation,
            cwd=workspace.path,
            mode=DEVELOPMENT_MODE,
            harness=harness,
            model=cli_model,
            effort=cli_effort,
            timeout_s=1800,
        )

    def _report_progress(message: str) -> None:
        progress.phase("agent", "running", message)
        if not args.json:
            print(f"[!] {message}", file=sys.stderr)

    progress.phase("agent", "running", f"desenvolvimento via {selected_harness}", harness=selected_harness)

    # Same failure policy as the production line (core.line.agent_retry): transient failures repeat with
    # backoff, then the harness is excluded and the next healthy one is tried. An explicit --harness is
    # honoured: it may retry but never falls through to another harness.
    return agent_retry.run_with_retry(
        _build_request,
        (selected_harness, selected_model),
        host_caps=_DEV_CAPS,
        stage="development",
        mode=DEVELOPMENT_MODE,
        config=load_routing_config(),
        run_func=run_agent,
        pick_func=pick,
        sleep_fn=time.sleep,
        pinned=bool(args.harness) if pinned is None else pinned,
        on_event=_report_progress,
    )


def _stage_agent_failure(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    report: Any,
    selected_harness: Optional[str],
    before_headroom: Any,
    ticket_size: str,
    progress: ProgressPublisher,
) -> int:
    failure = format_agent_failure(report)
    timed_out = (
        report.result is not None and report.result.error_kind == "timeout"
    )
    failure_cause = "agent_timeout" if timed_out else "agent_failed"
    if timed_out:
        # USR-256: no ledger field exists for a failure reason; the cause goes to the progress
        # board and the resume command to stderr (the ticket stays `planned`).
        failure += (
            f"\n[i] Causa: agent_timeout. Worktree preservada: {workspace.path}\n"
            f"[i] Para retomar: python C:\\dev\\DarkFac\\run_ticket.py --resume-delivery "
            f"{ticket.id} --worktree {workspace.path}"
        )
    progress.phase("agent", "failed", failure, cause=failure_cause)
    print(failure, file=sys.stderr)
    quotas_after = inspect_quotas()
    after_headroom = quotas_after.get(selected_harness, {}).get("headroom")
    cost_record = record_ticket_quota_cost(
        ticket_id=ticket.id,
        harness=selected_harness,
        before_headroom=before_headroom,
        after_headroom=after_headroom,
        duration_s=report.total_duration_s,
        success=False,
    )
    if not args.json:
        print(f"\n{format_ticket_quota_summary(cost_record)}", file=sys.stderr)
    _report_workspace_fate(workspace, args.json)
    if args.json:
        print(json.dumps({
            "ok": False,
            "ticket_id": ticket.id,
            "estimated_size": ticket_size,
            "quota_usage": cost_record,
            "attempts": [a.model_dump() for a in report.attempts],
        }, indent=2, ensure_ascii=False))
    return 1


def _stage_agent_early_exit(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    report: Any,
    selected_harness: Optional[str],
    before_headroom: Any,
    ticket_size: str,
    progress: ProgressPublisher,
) -> Optional[int]:
    """Cancellation, protected-path block and agent failure after the agent returned; None to proceed."""
    cancelled_by_owner = (
        report.result is not None and report.result.error_kind == "cancelled"
    ) or _cancelled()
    if cancelled_by_owner and (not report.ok or report.result is None):
        # The agent was cancelled (its process tree is already dead): record the quota it burned and stop.
        cost_record = record_ticket_quota_cost(
            ticket_id=ticket.id,
            harness=selected_harness,
            before_headroom=before_headroom,
            after_headroom=inspect_quotas().get(selected_harness, {}).get("headroom"),
            duration_s=report.total_duration_s,
            success=False,
        )
        if not args.json:
            print(f"\n{format_ticket_quota_summary(cost_record)}", file=sys.stderr)
        return _abort_cancelled(progress, ticket.id, args.json, workspace=workspace)
    if report.result is not None and agent_retry.is_protected_path_block(report.result):
        return _finish_protected_path(
            progress,
            ticket,
            workspace,
            report,
            as_json=args.json,
            harness=report.result.harness or selected_harness or "unknown",
            before_headroom=before_headroom,
            ticket_size=ticket_size,
        )
    if report.result is not None and agent_retry.is_self_modification_block(report.result):
        return _finish_self_modification(
            progress,
            ticket,
            workspace,
            report,
            as_json=args.json,
            harness=report.result.harness or selected_harness or "unknown",
            before_headroom=before_headroom,
            ticket_size=ticket_size,
        )
    advance_after_timeout = (
        not report.ok and report.result is not None and report.advance_to_validation
    )
    if advance_after_timeout:
        # USR-256: timeout with work already in the worktree is not a failure; validate what exists.
        progress.phase(
            "agent", "running",
            "agente estourou o tempo com alteracoes na worktree; seguindo para validacao",
            cause="agent_timeout_with_changes",
        )
        print(
            "[i] Agente estourou o tempo com alterações na worktree; seguindo para validação",
            file=sys.stderr,
        )
    if (not report.ok or report.result is None) and not advance_after_timeout:
        return _stage_agent_failure(
            args, ticket, workspace, report, selected_harness, before_headroom, ticket_size, progress
        )
    return None


def _stage_agent_no_changes(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    agent_result: Any,
    selected_harness: Optional[str],
    ticket_size: str,
    cost_record: Any,
    progress: ProgressPublisher,
) -> int:
    reason = (
        "[ERRO] O agente terminou sem alterar nenhum arquivo de implementacao; "
        "o ticket NAO foi marcado como concluido."
    )
    agent_tail = redact_secrets(agent_result.text).strip()[-1500:]
    progress.phase(
        "agent", "failed", "o agente terminou sem alterar nenhum arquivo de implementacao",
        cause="agent_no_changes", harness=selected_harness,
    )
    print(reason, file=sys.stderr)
    print(f"[i] Saida final do agente: {agent_tail or '(vazia)'}", file=sys.stderr)
    _report_workspace_fate(workspace, args.json)
    if args.json:
        print(json.dumps({
            "ok": False, "cause": "agent_no_changes", "ticket_id": ticket.id,
            "estimated_size": ticket_size,
            "quota_usage": cost_record,
            "workspace": str(workspace.path), "branch": workspace.branch,
            "agent_tail": agent_tail,
        }, indent=2, ensure_ascii=False))
    return 4


def _stage_deliver(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    progress: ProgressPublisher,
    exec_tracker: Any,
) -> tuple[int, dict[str, Any]]:
    """Delivery phase (4b, 5, 6) in a fresh, isolated Python process (USR-116), or in-process under tests.

    Spawning a fresh process ensures all modules (DemandsStore, UserTicket, GitAutonomyManager)
    are loaded from current disk state, preventing in-memory schema drift or ValueError
    caused by background commits to the shared checkout during long agent runs.
    """
    run_script = PROJECT_ROOT / "run_ticket.py"
    use_subprocess = run_script.is_file() and not os.environ.get("PYTEST_CURRENT_TEST")

    if not use_subprocess:
        # In-process execution (for tests or embedded environments)
        res = resume_delivery(
            ticket_id=ticket.id,
            worktree_path=workspace.path,
            skip_validation=args.skip_validation,
            no_commit=args.no_commit,
            no_push=args.no_push,
            as_json=args.json,
            return_result=True,
            progress=progress,
        )
        exit_code = res.get("exit_code", 0) if isinstance(res, dict) else int(res)
        return exit_code, (res if isinstance(res, dict) else {"ok": exit_code == 0})

    if not args.json:
        print("\n--> Disparando fase de entrega em processo novo isolado (USR-116)...")
    delivery_cmd = ticket_stages.delivery_command(run_script, ticket.id, workspace.path, args)
    child_env = ticket_stages.delivery_child_env(progress, exec_tracker)
    # Bounded runner (USR-166): a cancellation of this launcher also kills the delivery's process tree.
    delivery_proc = _run_bounded(
        delivery_cmd,
        cwd=PROJECT_ROOT,
        env=child_env,
        timeout_s=DELIVERY_TIMEOUT_S,
    )
    exit_code = delivery_proc.returncode
    if not args.json and delivery_proc.stderr:
        print(delivery_proc.stderr, file=sys.stderr, end="")
    completion_info, stdout_was_json = ticket_stages.parse_delivery_output(delivery_proc, exit_code)
    if not args.json and not (exit_code == 0 and completion_info.get("ok", False)) \
            and exit_code != EXIT_CANCELLED and completion_info.get("cause") != "cancelled":
        _report_delivery_child_failure(
            delivery_proc, completion_info, stdout_was_json, ticket.id, workspace.path
        )
    return exit_code, completion_info


def evaluate_admission(args: argparse.Namespace, ticket: UserTicket) -> admission.AdmissionDecision:
    """Read-only proof of planning, build, review and gate capacity.

    The allow decision is not stored and does not replace the ``pick`` each stage runs later.
    """
    identity = _process_identity(args)
    execution_context = identity.execution_context
    build_caps = [cap for cap in _DEV_CAPS if execution_context != "headless" or cap != "harness:antigravity"]
    pinned = str(getattr(args, "harness", "") or "").strip() or None
    return admission.admit(
        build_caps=build_caps,
        read_caps=list(_DEV_CAPS),
        execution_context=execution_context,
        operating_harness=identity.harness,
        project_id=ticket.project_id,
        complexity=_routing_complexity(ticket),
        pinned_harness=pinned,
        plan_exists=ticket_engine.reusable_plan(ticket_engine.run_workspace(ticket), ticket),
    )


def _stage_admission(
    args: argparse.Namespace,
    ticket: UserTicket,
    progress: ProgressPublisher,
) -> Optional[int]:
    """Exit 75 before the worktree and PLAN when a required route or the gate is unusable."""
    decision = evaluate_admission(args, ticket)
    if decision.outcome == "allow":
        return None
    _requeue_after_route_wait(ticket)
    message = (
        f"admissao em espera: {decision.code} "
        f"(stage={decision.stage}, resource={decision.resource}, not_before={decision.not_before})"
    )
    progress.phase("preflight", "skipped", message, cause="route_wait")
    progress.set_outcome(message, "route_wait")
    print(
        f"[AGUARDANDO] {message}. Ticket segue planned e volta a fila depois ({ROUTE_WAIT_MARKER}).",
        file=sys.stderr,
    )
    decision_fields = decision.public_dict()
    policy_cause = decision_fields.pop("cause")
    payload = {
        **decision_fields,
        "ok": False,
        "cause": "route_wait",
        "policy_cause": policy_cause,
        "error": decision.code,
        "ticket_id": ticket.id,
        "exit_code": EXIT_ROUTE_WAIT,
    }
    print(json.dumps(payload, ensure_ascii=False))
    _report_pre_receipt_refusal(args, "route_wait", message)
    return EXIT_ROUTE_WAIT


def _stage_preflight(
    args: argparse.Namespace,
    ticket: UserTicket,
    quotas: dict[str, Any],
    override_granted: bool,
    progress: ProgressPublisher,
) -> Any:
    """Grokbox probe, size estimation, admission, routing and dry run. Returns a route dict, or an int exit code."""
    # 1a. Grokbox health probe + optionally authorized wake email (USR-310/456): a dead probe or a failed email
    # only logs -- it never blocks or changes this run's outcome. Skipped under pytest
    # (same guard as the delivery subprocess bypass below): the probe/email are already
    # offline-safe on their own, but leaving "down" state in the real .factory of the
    # checkout the suite runs from would make an unrelated test's gate wait for real.
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            grokbox_wake.preflight_check(
                allow_external_communication=args.allow_grokbox_wake_email is True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Grokbox preflight check failed: %s", exc)

    # 1b. Ticket size and quota risk estimation (USR-113)
    ticket_size, size_reasons = estimate_ticket_size(ticket)
    if ticket_size == "large" and not args.json:
        ticket_stages.print_large_ticket_warning(ticket, size_reasons)

    # Admission is read-only and runs before the worktree and PLAN. An allow does not
    # replace the route revalidation below or the pick each later stage performs.
    waiting = _stage_admission(args, ticket, progress)
    if waiting is not None:
        return waiting

    # 2. Routing Decision
    # The harness the owner operates the factory through is the preferred developer while its quota is
    # above the critical floor (USR-109); None when no signal exists (pump, worker, cloud) or this run
    # is headless (USR-471: a fleet executor never inherits the parent chat's preference). The RAW
    # detection (ignoring execution_context) is kept only for the dry-run report below: audit visibility
    # into what the environment carries, separate from what `_stage_route` actually used to pick.
    identity = _process_identity(args)
    routed = _stage_route(args, ticket, quotas, override_granted, progress, identity)
    if isinstance(routed, int):
        return routed
    selected_harness, selected_model, route_reason = routed

    if args.dry_run:
        progress.discard()
        result_payload = ticket_stages.dry_run_payload(
            ticket, ticket_size, size_reasons, selected_harness, selected_model, DEVELOPMENT_MODE,
            override_granted, detect_operating_harness(), route_reason,
        )
        if args.json:
            print(json.dumps(result_payload, indent=2))
        else:
            print(
                f"\n[DRY RUN] Execução concluída sem alterações. "
                f"Rota validada: {selected_harness} (modo: {DEVELOPMENT_MODE})"
            )
        return 0
    return {
        "harness": selected_harness, "model": selected_model, "reason": route_reason,
        "ticket_size": ticket_size,
    }


def _resolve_project(ticket: UserTicket) -> Any:
    from core.projects.registry import get_project_registry

    project = get_project_registry().get_project(ticket.project_id)
    if project is None:
        raise RuntimeError(f"projeto {ticket.project_id} nao registrado")
    return project


def _plan_with_agent(ticket: UserTicket, workspace: TicketWorkspace, rws: Any) -> Optional[str]:
    """PLAN through `stage_planning.run_planning` (high-tier model only); None on success, else the cause."""
    cause = "plan_not_attempted"
    for _attempt in range(PLAN_ATTEMPTS):
        try:
            result = stage_planning.run_planning(
                _resolve_project(ticket), ticket.id, ws=rws, repo_dir=workspace.path, publish=False,
                host_caps=_DEV_HOST_CAPS, demand_text=ticket.problem_statement,
            )
        except Exception as exc:  # noqa: BLE001 - a crashed planner is a refused stage, not a traceback
            return f"plan_error:{type(exc).__name__}: {exc}"
        if result.outcome == "success":
            return None
        cause = f"plan_{result.outcome}:{result.cause_code or ''}"
        if _is_route_wait(result):
            return cause
        if result.outcome != "retry" or "not_before" in (result.cause_code or ""):
            break
    return cause


def _is_route_wait(result: Any) -> bool:
    """`RouteWaiter.no_route_result` outcome (retry with not_before, or parked) for "no eligible model"."""
    from core.line.route_wait import NO_ROUTE_CAUSE

    return NO_ROUTE_CAUSE in str(getattr(result, "cause_code", "") or "")


def _stage_wait(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: Optional[TicketWorkspace],
    progress: ProgressPublisher,
    stage: Stage,
    cause: str,
) -> int:
    """No route for a stage right now: requeue later (ticket stays planned), never a failure."""
    message = f"estagio {stage.value} aguardando rota elegivel: {cause}"
    from core.line.pending_delivery import schedule
    routing_stage = {Stage.PLAN: "planning", Stage.GRILL: "grill", Stage.BUILD: "development"}.get(stage)
    if routing_stage:
        schedule(ticket.id, workspace.path if workspace else PROJECT_ROOT, routing_stage, cause=cause)
    progress.phase("agent", "skipped", message, cause="route_wait")
    progress.set_outcome(message, "route_wait")
    print(f"[AGUARDANDO] {message}. Ticket segue planned e volta a fila depois ({ROUTE_WAIT_MARKER}).",
          file=sys.stderr)
    if workspace is not None:
        _report_workspace_fate(workspace, args.json)
    if args.json:
        print(json.dumps({
            "ok": False, "cause": "route_wait", "stage": stage.value, "error": cause, "ticket_id": ticket.id,
        }, indent=2, ensure_ascii=False))
    return EXIT_ROUTE_WAIT


def _stage_refused(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    progress: ProgressPublisher,
    stage: Stage,
    cause: str,
) -> int:
    """A launcher stage that did not leave its artifact stops the ticket before the next stage."""
    message = f"estagio {stage.value} nao produziu o artefato: {cause}"
    progress.phase("agent", "failed", message, cause=f"stage_{stage.value.lower()}_refused")
    progress.set_outcome(message, f"stage_{stage.value.lower()}_refused")
    print(f"[ERRO] {message}. O ticket NAO segue para o desenvolvimento nem para o merge.", file=sys.stderr)
    _report_workspace_fate(workspace, args.json)
    if args.json:
        print(json.dumps({
            "ok": False, "cause": f"stage_artifact_missing:{stage.value}", "error": cause,
            "ticket_id": ticket.id, "workspace": str(workspace.path),
        }, indent=2, ensure_ascii=False))
    return 1


def _refuse_plan_outside_host_contract(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    progress: ProgressPublisher,
) -> Optional[int]:
    """Exit 2 before PLAN when this interpreter is outside the gate's Python contract."""
    from core.orchestrator.manual_host_preflight import enforce_manual_host_contract

    if enforce_manual_host_contract():
        return None
    message = "preflight do host recusou Python ou dependencia do portao antes de PLAN"
    progress.phase("agent", "failed", message, cause="host_preflight_failed")
    progress.set_outcome(message, "host_preflight_failed")
    print(f"[ERRO] {message}.", file=sys.stderr)
    _report_workspace_fate(workspace, args.json)
    if args.json:
        print(json.dumps({
            "ok": False,
            "cause": "host_preflight_failed",
            "error": message,
            "ticket_id": ticket.id,
            "workspace": str(workspace.path),
        }, ensure_ascii=False))
    return 2


def _is_git_worktree(path: Path) -> bool:
    """Fast local check so non-git test sandboxes avoid spawning `git` repeatedly."""
    if os.environ.get("GIT_DIR"):
        return True
    return (path / ".git").exists()


def _non_git_candidate_digest(ticket_id: str, root: Path, *, exclude_ledger: bool = False) -> str:
    """Deterministic digest for isolated non-git test sandboxes that mock `_prepare_workspace`."""
    import hashlib

    from core.line.admission_store import safe_digest
    from core.paths import state_root

    resolved_state_root = state_root().resolve()
    files: list[tuple[str, str]] = []
    for source_path in sorted(root.rglob("*")):
        if not source_path.is_file():
            continue
        if source_path.resolve().is_relative_to(resolved_state_root):
            continue
        rel = source_path.relative_to(root).as_posix()
        if rel.startswith(".darkfac/") or (exclude_ledger and rel == LEDGER_RELATIVE):
            continue
        files.append((rel, hashlib.sha256(source_path.read_bytes()).hexdigest()))
    return safe_digest({"ticket": ticket_id, "worktree": str(root), "git": False, "files": files})


def _build_candidate_digest(ticket_id: str, worktree: Path, *, project_id: str = "darkfac") -> str:
    """Identity of registered candidate plus this worktree's exact local BUILD contents.

    BUILD does not commit between slices, so HEAD alone cannot detect an interrupted in-flight
    slice or a manual edit after the last completed slice. Include the tracked diff and hashes of
    non-ignored untracked files. The digest stores no source text.
    """
    import hashlib

    from core.git.autonomy import _run_git
    from core.line.admission_store import safe_digest
    from core.line.fleet_dispatcher import ticket_candidate_digest

    exclude_ledger = project_id != "darkfac"
    root = worktree.resolve()
    if not _is_git_worktree(root):
        return _non_git_candidate_digest(ticket_id, root, exclude_ledger=exclude_ledger)
    head = _run_git(["rev-parse", "HEAD"], cwd=root)
    diff_args = ["diff", "--binary", "HEAD"]
    if exclude_ledger:
        diff_args.extend(["--", ".", f":!{LEDGER_RELATIVE}"])
    tracked = _run_git(diff_args, cwd=root)
    untracked = _run_git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=root)
    if head.returncode or tracked.returncode or untracked.returncode:
        raise ticket_engine.BuildEvidenceMismatch(
            "nao foi possivel ler HEAD/diff do candidato "
            f"(rev-parse={head.returncode}, diff={tracked.returncode}, untracked={untracked.returncode}) "
            f"na worktree {root}"
        )
    untracked_rows: list[tuple[str, str]] = []
    for relative in (untracked.stdout or "").split("\0"):
        if not relative:
            continue
        normalized_rel = relative.replace("\\", "/")
        if exclude_ledger and normalized_rel == LEDGER_RELATIVE:
            continue
        source_path = root / relative
        resolved_path = source_path.resolve()
        if not resolved_path.is_relative_to(root):
            raise ticket_engine.BuildEvidenceMismatch(
                f"caminho untracked escapou da worktree durante checkpoint: {relative!r}"
            )
        try:
            if source_path.is_symlink():
                content_digest = hashlib.sha256(os.readlink(source_path).encode("utf-8", errors="replace")).hexdigest()
            else:
                content_digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise ticket_engine.BuildEvidenceMismatch(
                f"nao foi possivel ler evidencia untracked {relative!r} ({type(exc).__name__})"
            ) from exc
        untracked_rows.append((normalized_rel, content_digest))
    try:
        registered_candidates = ticket_candidate_digest(ticket_id)
    except Exception as exc:  # noqa: BLE001 - unavailable candidate identity must fail closed
        raise ticket_engine.BuildEvidenceMismatch(
            f"nao foi possivel ler candidatos registrados ({type(exc).__name__})"
        ) from exc
    return safe_digest({
        "ticket": ticket_id,
        "registered_candidates": registered_candidates,
        "worktree": str(root),
        "head": (head.stdout or "").strip(),
        "tracked_diff": hashlib.sha256((tracked.stdout or "").encode("utf-8")).hexdigest(),
        "untracked": sorted(untracked_rows),
    })


def _stage_build_evidence_mismatch(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    progress: ProgressPublisher,
    detail: str,
) -> int:
    """A preserved BUILD artifact no longer matches the plan/candidate/worktree (USR-475 T1).

    Fails closed without touching anything: the worktree, the PLAN artifact and the BUILD
    progress already on disk are left exactly as found, so an operator (or a later, correct
    resume) can still inspect or reuse them. Never `waiting_human`: this is a technical
    divergence, not a decision for the owner.
    """
    message = f"BUILD preservado diverge do plano/candidato atual: {detail}"
    progress.phase("agent", "failed", message, cause="build_evidence_mismatch")
    progress.set_outcome(message, "build_evidence_mismatch")
    print(f"[ERRO] {message}. Worktree preservada: {workspace.path}", file=sys.stderr)
    try:
        from core.line.failure_alerts import notify_deterministic_failure

        notify_deterministic_failure(ticket.id, "build_evidence_mismatch", detail, str(workspace.path))
    except Exception:
        logger.exception("build_evidence_mismatch alert failed for %s", ticket.id)
    if args.json:
        print(json.dumps({
            "ok": False, "cause": "build_evidence_mismatch", "error": detail,
            "ticket_id": ticket.id, "workspace": str(workspace.path),
        }, indent=2, ensure_ascii=False))
    return 1


def _clean_worktree_failure_reason(workspace: TicketWorkspace) -> Optional[str]:
    """Verify a worktree without canonical PLAN/BUILD artifacts has no unexplained changes."""
    from core.git.autonomy import _run_git
    from core.git.ticket_workspace import _status_paths

    if not _is_git_worktree(workspace.path):
        return None
    status = _run_git(
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=workspace.path,
    )
    ahead = _run_git(["rev-list", "--count", f"{workspace.base_sha}..HEAD"], cwd=workspace.path)
    if status.returncode != 0 or ahead.returncode != 0 or not (ahead.stdout or "").strip().isdigit():
        return (
            "nao foi possivel provar que a worktree sem artefatos PLAN/BUILD esta limpa "
            f"(git status={status.returncode}, rev-list={ahead.returncode}); arquivos preservados"
        )
    changed = [path for path in _status_paths(status.stdout or "") if path != LEDGER_RELATIVE]
    commits_ahead = int(ahead.stdout.strip())
    if changed or commits_ahead:
        return (
            "worktree tem alteracoes ou commits sem artefatos PLAN/BUILD que os expliquem "
            f"(arquivos: {', '.join(changed[:12]) or 'nenhum'}; commits fora da base: {commits_ahead}); "
            "candidato preservado"
        )
    return None


def _archive_empty_build(ticket: UserTicket, workspace: TicketWorkspace, rws: Any) -> bool:
    """Set aside a BUILD checkpoint that describes work this worktree does not have; True when done.

    `build_evidence_mismatch` protects unexplained implementation. A checkpoint written by this host for
    this very worktree, which is provably clean and has no commit of its own, protects nothing: holding the
    ticket only repeats the same refusal forever (USR-449 17x, PH-26 8x). The file is kept as `.orphaned`.
    A worktree is also empty right after its merge: when the base already cites the ticket, nothing is
    archived, so delivered work is never rebuilt and the coordination receipt offers to close it.
    """
    import socket

    path = ticket_engine.workspace.context_dir(rws) / ticket_engine.BUILD_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if (
        not isinstance(raw, dict)
        or raw.get("worktree") != str(workspace.path)
        or raw.get("host") != socket.gethostname()
        or not _is_git_worktree(workspace.path)
        or _clean_worktree_failure_reason(workspace) is not None
        or _merged_ticket_sha(ticket.id, _review_base_branch(ticket), workspace.path) is not None
    ):
        return False
    os.replace(path, path.with_name(path.name + ".orphaned"))
    logger.warning(
        "BUILD preservado sem trabalho na worktree limpa; BUILD reiniciado: ticket=%s fatias=%s worktree=%s",
        rws.run_id, raw.get("tickets_done"), workspace.path,
    )
    return True


def _stage_plan(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    route: dict[str, Any],
    progress: ProgressPublisher,
) -> Optional[int]:
    """INTAKE, GRILL (skipped for a small fix) and PLAN, each validated before the next; None to proceed.

    A preserved BUILD artifact that still matches this plan, candidate and worktree (USR-475 T1)
    skips INTAKE/GRILL/PLAN/RESEARCH entirely instead of resetting them: `_stage_build` picks up
    only the slices `tickets_done` does not already cover. A preserved artifact that no longer
    matches ends the attempt with `build_evidence_mismatch` instead of silently discarding it.
    """
    refused = _refuse_plan_outside_host_contract(args, ticket, workspace, progress)
    if refused is not None:
        return refused
    rws = ticket_engine.run_workspace(ticket, workspace.branch, workspace.base_sha)
    plan_reused = False
    try:
        resumed = ticket_engine.resumable_build(
            rws, _build_candidate_digest(ticket.id, workspace.path, project_id=ticket.project_id), str(workspace.path)
        )
    except ticket_engine.BuildEvidenceMismatch as exc:
        if not _archive_empty_build(ticket, workspace, rws):
            return _stage_build_evidence_mismatch(args, ticket, workspace, progress, str(exc))
        resumed = None
    if resumed is not None and resumed.tickets_done and resumed.tickets_done == [
        item.id for item in ticket_engine.plan_tickets(rws)
    ] and _archive_empty_build(ticket, workspace, rws):
        resumed = None
    if resumed is not None:
        try:
            for stage in (Stage.INTAKE, Stage.PLAN, Stage.RESEARCH):
                require_artifact(stage, rws)
            planned = ticket_engine.plan_tickets(rws)
        except StageArtifactMissing as exc:
            return _stage_refused(args, ticket, workspace, progress, exc.stage, exc.reason)
        if not args.json:
            print(
                f"[+] Plano preservado reaproveitado: {len(planned)} sub-ticket(s), "
                f"{len(resumed.tickets_done)} ja concluido(s)."
            )
        return None
    if ticket_engine.has_any(rws):
        context_dir = ticket_engine.workspace.context_dir(rws)
        plan_present = (context_dir / ticket_engine.SPEC_FILE).is_file() or (
            context_dir / ticket_engine.TICKETS_FILE
        ).is_file()
        # INTAKE/GRILL can be persisted before PLAN starts. If that attempt stopped before
        # writing either PLAN artifact, and the candidate is provably untouched, those files
        # carry no implementation evidence and can be reset for a fresh planning pass.
        # Failed-attempt telemetry (`agent-attempts-<stage>.json`) is not implementation evidence:
        # a planner that timed out before PLAN must not pin the ticket in build_evidence_mismatch.
        early_artifacts = {
            entry.name for entry in context_dir.iterdir()
            if entry.is_file() and not (entry.name.startswith("agent-attempts-") and entry.name.endswith(".json"))
        }
        if not plan_present and early_artifacts.issubset({ticket_engine.DEMAND_FILE, ticket_engine.GRILL_FILE}):
            dirty_reason = _clean_worktree_failure_reason(workspace)
            if dirty_reason:
                return _stage_build_evidence_mismatch(args, ticket, workspace, progress, dirty_reason)
            ticket_engine.reset(rws)
        else:
            # Older attempts could leave a valid PLAN without `progress.json` (for example, a
            # restart after PLAN before RESEARCH or BUILD). Reuse it only if the worktree has no
            # uncheckpointed implementation; otherwise there is no proof which slices produced the diff.
            try:
                from core.git.autonomy import GitAutonomyManager
                changed = [p for p in GitAutonomyManager(workspace.main_root).changed_paths(workspace.path)
                           if p != LEDGER_RELATIVE]
            except Exception as exc:  # noqa: BLE001 - never erase an incomplete legacy attempt
                return _stage_build_evidence_mismatch(
                    args, ticket, workspace, progress,
                    f"nao foi possivel verificar worktree com artefatos existentes ({type(exc).__name__}); "
                    f"preservados em {ticket_engine.workspace.context_dir(rws)}",
                )
            if not changed and ticket_engine.reusable_plan(rws, ticket):
                try:
                    for stage in (Stage.INTAKE, Stage.PLAN, Stage.RESEARCH):
                        require_artifact(stage, rws)
                    planned = ticket_engine.plan_tickets(rws)
                    ticket_engine.write_build(
                        rws, route.get("harness"), [],
                        plan_digest=ticket_engine.plan_digest(rws),
                        candidate_digest=_build_candidate_digest(ticket.id, workspace.path, project_id=ticket.project_id),
                        worktree=str(workspace.path),
                    )
                    if not args.json:
                        print(f"[+] Plano legado preservado: {len(planned)} sub-ticket(s); BUILD ainda nao iniciou.")
                    return None
                except StageArtifactMissing as exc:
                    if exc.stage == Stage.RESEARCH:
                        ticket_engine.reset_keeping_plan(rws)
                        plan_reused = True
                    else:
                        return _stage_build_evidence_mismatch(
                            args, ticket, workspace, progress,
                            f"artefatos existentes sem checkpoint valido ({type(exc).__name__}); "
                            f"preservados em {ticket_engine.workspace.context_dir(rws)}",
                        )
            else:
                if changed:
                    return _stage_build_evidence_mismatch(
                        args, ticket, workspace, progress,
                        "worktree tem alteracoes de implementacao sem checkpoint BUILD "
                        f"(arquivos: {', '.join(changed[:12])}); plano e worktree preservados",
                    )
                return _stage_build_evidence_mismatch(
                    args, ticket, workspace, progress,
                    f"artefatos existentes sem checkpoint valido; preservados em {ticket_engine.workspace.context_dir(rws)}",
                )
    if not plan_reused:
        # Empty canonical artifacts do not prove that a reused worktree is untouched. A prior
        # attempt may have lost or replaced its PLAN/BUILD files after writing implementation code
        # or committing it. Refuse before reset/PLAN so those candidate changes cannot be silently
        # detached from their evidence and overwritten by a fresh run.
        dirty_reason = _clean_worktree_failure_reason(workspace)
        if dirty_reason:
            return _stage_build_evidence_mismatch(args, ticket, workspace, progress, dirty_reason)
        ticket_engine.reset(rws)
    stage = Stage.INTAKE
    try:
        ticket_engine.write_demand(rws, ticket)
        require_artifact(Stage.INTAKE, rws)
        stage = Stage.PLAN
        if plan_reused:
            logger.info("estagio PLAN: plano valido de tentativa anterior reaproveitado (sem chamar o modelo)")
            if not args.json:
                print("\n--> Estagio PLAN: plano de tentativa anterior reaproveitado (SPEC.md + tickets.json).")
        elif route.get("ticket_size") == "small":
            # A small fix skips only GRILL; it still leaves a (minimal) plan artifact.
            logger.info("estagio PLAN: plano minimo de correcao pequena (sem grill)")
            ticket_engine.write_minimal_plan(rws, ticket)
        else:
            stage = Stage.GRILL
            ticket_engine.write_grill(rws, ticket)
            require_artifact(Stage.GRILL, rws)
            stage = Stage.PLAN
            logger.info("estagio PLAN: planejamento por modelo de nivel alto")
            if not args.json:
                print("\n--> Estagio PLAN: planejamento (SPEC.md + tickets.json)...")
            cause = _plan_with_agent(ticket, workspace, rws)
            if cause is not None and "no_route" in cause:
                return _stage_wait(args, ticket, workspace, progress, Stage.PLAN, cause)
            if cause is not None:
                return _stage_refused(args, ticket, workspace, progress, Stage.PLAN, cause)
        planned = ticket_engine.plan_tickets(rws)
        stage = Stage.RESEARCH
        research = ticket_extras.run_research(ticket, rws, workspace.main_root)
        require_artifact(Stage.RESEARCH, rws)
        logger.info("estagio RESEARCH: %s", research.kind)
    except StageArtifactMissing as exc:
        return _stage_refused(args, ticket, workspace, progress, exc.stage, exc.reason)
    except (OSError, ValueError) as exc:
        return _stage_refused(args, ticket, workspace, progress, stage, f"{type(exc).__name__}: {exc}")
    # Bind the canonical plan to this worktree/candidate before the first BUILD agent runs.
    # This empty-prefix checkpoint makes a restart after a crash in slice 1 retain PLAN and
    # detect any uncheckpointed local edits instead of silently starting over.
    ticket_engine.write_build(
        rws, route.get("harness"), [],
        plan_digest=ticket_engine.plan_digest(rws),
        candidate_digest=_build_candidate_digest(ticket.id, workspace.path, project_id=ticket.project_id),
        worktree=str(workspace.path),
    )
    if not args.json:
        print(f"[+] Plano validado: {len(planned)} sub-ticket(s).")
    return None


def _can_resume_invalid_review(
    ticket: UserTicket, workspace: TicketWorkspace
) -> bool:
    """Reuse a preserved candidate only when green validation and invalid review share its digest.

    The independent review stage records the exact candidate and policy that produced an invalid
    response. That binding, together with the green validation artifact, is enough to resume review
    without rebuilding or trusting a stale validation result.
    """
    if ticket.project_id != "darkfac":
        return False
    from core.git.autonomy import _run_git

    status = _run_git(["status", "--porcelain"], cwd=workspace.path)
    if status.returncode != 0 or (status.stdout or "").strip():
        return False
    rws = ticket_engine.run_workspace(ticket, workspace.branch, workspace.base_sha)
    try:
        for stage in (Stage.PLAN, Stage.RESEARCH, Stage.BUILD, Stage.VALIDATE):
            require_artifact(stage, rws)
    except StageArtifactMissing:
        return False

    from core.line import workspace as line_workspace

    context_dir = line_workspace.context_dir(rws)
    state_path = context_dir / "review_state.json"
    diagnostic_path = context_dir / "review_invalid_response.json"
    if not state_path.is_file() or not diagnostic_path.is_file():
        return False
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(state, dict) or not isinstance(state.get("invalid_response_routes"), list):
        return False
    candidate_ws = rws.model_copy(update={"path": workspace.path})
    candidate_digest = stage_review._candidate_digest(candidate_ws, "main")
    policy_digest = stage_review._policy_digest(load_routing_config())
    if candidate_digest is None:
        return False
    return any(
        item.get("candidate_digest") == candidate_digest
        and item.get("policy_digest") == policy_digest
        for item in state.get("invalid_response_routes", [])
        if isinstance(item, dict)
    )


def _can_resume_built_candidate(ticket: UserTicket, workspace: TicketWorkspace) -> bool:
    """Resume only a clean candidate bound to the exact HEAD and stage artifact hashes."""
    if ticket.project_id != "darkfac":
        return False
    from core.git.autonomy import _run_git

    status = _run_git(["status", "--porcelain", "-z"], cwd=workspace.path)
    if status.returncode != 0:
        return False
    from core.git.ticket_workspace import _status_paths

    if any(p != LEDGER_RELATIVE for p in _status_paths(status.stdout or "")):
        return False
    ahead = _run_git(["rev-list", "--count", f"{workspace.base_sha}..HEAD"], cwd=workspace.path)
    if ahead.returncode != 0 or not (ahead.stdout or "").strip().isdigit() or int(ahead.stdout.strip()) < 1:
        return False
    rws = ticket_engine.run_workspace(ticket, workspace.branch, workspace.base_sha)
    try:
        for stage in (Stage.PLAN, Stage.RESEARCH, Stage.BUILD):
            require_artifact(stage, rws)
    except StageArtifactMissing:
        return False
    try:
        from core.line import workspace as line_workspace

        binding = json.loads((line_workspace.context_dir(rws) / "build_binding.json").read_text(encoding="utf-8"))
        head = _run_git(["rev-parse", "HEAD"], cwd=workspace.path)
        return (head.returncode == 0 and binding == _build_binding(rws, head.stdout.strip()))
    except (OSError, ValueError):
        return False


def _build_binding(rws: Any, head: str) -> dict[str, Any]:
    import hashlib
    from core.line import workspace as line_workspace

    context = line_workspace.context_dir(rws)
    files = ("SPEC.md", "tickets.json", "research.json", "progress.json")
    return {"head": head, "artifacts": {
        name: hashlib.sha256((context / name).read_bytes()).hexdigest() for name in files
    }}


def _rebind_build_candidate(ticket: UserTicket, path: Path) -> None:
    """Regrava o vinculo de build no novo HEAD apos commit do agente de conserto (USR-447).

    So acompanha candidato que ja tinha vinculo; assim o candidato reparado continua retomavel.
    """
    from core.git.autonomy import _run_git
    from core.line import workspace as line_workspace

    if not (line_workspace.context_dir(ticket_engine.run_workspace(ticket)) / "build_binding.json").is_file():
        return
    head = _run_git(["rev-parse", "HEAD"], cwd=path)
    if head.returncode == 0 and head.stdout.strip():
        _record_build_binding(ticket, path, head.stdout.strip())


def _record_build_binding(ticket: UserTicket, path: Path, head: str) -> None:
    from core.line import workspace as line_workspace

    rws = ticket_engine.run_workspace(ticket)
    try:
        binding = _build_binding(rws, head)
        line_workspace.write_context(rws, "build_binding.json", json.dumps(binding))
    except OSError as exc:
        logger.warning("Build binding unavailable for %s: %s", path, exc)


def _resumed_build_result(ticket: UserTicket, workspace: TicketWorkspace, progress: ProgressPublisher) -> dict[str, Any]:
    """Return the normal build summary shape when a validated candidate resumes at REVIEW."""
    rws = ticket_engine.run_workspace(ticket, workspace.branch, workspace.base_sha)
    build_report = require_artifact(Stage.BUILD, rws)
    harness = getattr(build_report, "harness", None) or "unknown"
    progress.phase("agent", "succeeded", "worktree validada retomada no estagio REVIEW", harness=harness)
    return {
        "agent_result": AgentResult(ok=True, harness=harness, text="candidate resumed at review", duration_s=0.0),
        "harness": harness,
        "model": None,
        "effort": None,
        "cost_record": {},
        "agent_summary": "worktree validada retomada no estagio REVIEW",
    }


def _numeric_headroom(headroom: Any) -> Optional[float]:
    """A measured percent. `bool` is not a percent: True/False must not pass as 1/0."""
    if isinstance(headroom, bool) or not isinstance(headroom, (int, float)):
        return None
    return float(headroom)


def _quota_above_floor(headroom: Any) -> bool:
    """Known headroom strictly above the development floor. The floor, unknown and bool do not pass."""
    number = _numeric_headroom(headroom)
    return number is not None and number > QUOTA_FLOOR_MIN


def _quota_lookup_from_reading(quotas: dict[str, Any]) -> Any:
    """Provider headroom from one `inspect_quotas()` reading. Missing or non-numeric stays unknown.

    The closure snapshots this reading. A later probe does not change a pick that already closed over it.
    """
    by_provider: dict[str, Optional[float]] = {}
    for harness, info in quotas.items():
        if not isinstance(info, dict):
            continue
        provider = str(info.get("provider") or _HARNESS_TO_PROVIDER.get(str(harness), harness))
        by_provider[provider] = _numeric_headroom(info.get("headroom"))

    def lookup(provider_id: str) -> Optional[float]:
        return by_provider.get(provider_id)

    return lookup


def _development_harness_model(harness: str, complexity: Optional[str] = None) -> Optional[str]:
    """Model the development stage declares for this harness.

    The pin wins, then that harness's own cascade entry. Never the model of a different harness
    the fresh pick happened to elect.
    """
    cfg = load_routing_config()
    stage_cfg = cfg.stages.get("development")
    cascade_model: Optional[str] = None
    cascade = getattr(stage_cfg, "cascade", None)
    if isinstance(cascade, list):
        for name, model in cascade:
            if name == harness:
                cascade_model = _resolve_role_ref(model)
                break
    cli_model, _effort = harness_cli_pin(
        harness, cascade_model, stage="development", config=cfg, complexity=complexity
    )
    return _resolve_role_ref(cli_model)


def _fresh_development_pick(
    args: argparse.Namespace,
    ticket: UserTicket,
    quotas: dict[str, Any],
) -> Optional[tuple[str, Optional[str]]]:
    """Development pick on this reading. No override flag and no previous route (USR-428)."""
    identity = _process_identity(args)
    caps = [cap for cap in _DEV_CAPS if identity.execution_context != "headless" or cap != "harness:antigravity"]
    return pick(
        "development",
        caps,
        mode=DEVELOPMENT_MODE,
        operating_harness=identity.harness,
        project_id=ticket.project_id,
        complexity=_routing_complexity(ticket),
        execution_context=identity.execution_context,
        quota_lookup=_quota_lookup_from_reading(quotas),
    )


def _development_route_after_plan(
    args: argparse.Namespace,
    quotas: dict[str, Any],
    fresh: Optional[tuple[str, Optional[str]]],
    complexity: Optional[str] = None,
) -> Optional[tuple[str, Optional[str], bool]]:
    """`(harness, model, pinned)` for one development slice, or None to wait.

    An explicit `--harness` is kept only when this reading has a known headroom above the floor.
    The model is the one declared for that harness, not the fresh pick's model when the pick elected
    someone else. `--force` and a prompt authorization are not consulted: a harness the fresh pick
    refuses does not start.
    """
    pinned_name = str(getattr(args, "harness", "") or "").lower().strip()
    if pinned_name:
        info = quotas.get(pinned_name) or {}
        headroom = info.get("headroom") if isinstance(info, dict) else None
        if _quota_above_floor(headroom):
            return pinned_name, _development_harness_model(pinned_name, complexity), True
        logger.info(
            "pin %s descartado apos o PLAN (headroom=%s); o pick fresco decide",
            pinned_name, headroom,
        )
    if fresh is None:
        return None
    return fresh[0], fresh[1], False


def _resolve_development_slice(
    args: argparse.Namespace,
    ticket: UserTicket,
    *,
    index: int,
    total: int,
    preflight_harness: Optional[str],
) -> Optional[tuple[str, Optional[str], bool, dict[str, Any]]]:
    """Fresh `(harness, model, pinned, quotas)` for plan slice `index`, or None to wait.

    Each slice repeats the post-PLAN revalidation (USR-428): a new `development` pick on the
    reading of that moment, with no override and no preflight tuple. `_stage_build` calls this only
    after `plan_tickets` has required the PLAN artifact, so the probe below is not the preflight
    reading and is not cached. An explicit pin is kept only while this reading has a known headroom
    above the floor, with the model declared for that harness.
    """
    quotas = inspect_quotas()
    fresh = _fresh_development_pick(args, ticket, quotas)
    decided = _development_route_after_plan(args, quotas, fresh, _routing_complexity(ticket))
    if decided is None:
        return None
    harness, model, follow_pin = decided
    logger.info(
        "development fatia %s/%s: harness %s (preflight era %s)",
        index, total, harness, preflight_harness,
    )
    return harness, model, follow_pin, quotas


# Statuses a route wait may put back on the planned queue. waiting_human stays a human decision;
# completed and cancelled are never reopened here.
_ROUTE_WAIT_REQUEUE_FROM = frozenset({
    DeliveryStatus.DISCOVERED,
    DeliveryStatus.ACCEPTED,
    DeliveryStatus.IMPLEMENTING,
    DeliveryStatus.VALIDATING,
})


def _requeue_after_route_wait(ticket: UserTicket) -> None:
    """Put the ticket back on the planned queue. Does not touch the worktree.

    Exit 75 is the fleet requeue signal. A ticket that is already `planned` stays there (no ledger
    write). One that the line had moved to implementing or validating goes back to `planned`, which
    is the only status the dispatcher selects.
    """
    try:
        store = DemandsStore(PROJECT_ROOT / ".factory" / "demands" / "demands.json")
        current = store.get_ticket(ticket.id)
        if current is None or current.status == DeliveryStatus.PLANNED:
            return
        if current.status not in _ROUTE_WAIT_REQUEUE_FROM:
            logger.info(
                "route_wait leaves %s as %s", ticket.id, getattr(current.status, "value", current.status),
            )
            return
        store.requeue_ticket(ticket.id, reason="development_no_route")
    except Exception as exc:  # noqa: BLE001 - requeue must not hide the wait itself
        logger.warning("Could not requeue %s after route_wait: %s", ticket.id, exc)


def _stage_development_route_wait(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    progress: ProgressPublisher,
    *,
    slice_index: int = 1,
    slice_total: int = 1,
) -> int:
    """No writable harness above the floor for this slice. Keep the worktree and requeue.

    Does not call `_report_workspace_fate` or `_discard_untouched_workspace`. `_run` returns this
    exit code before delivery, so those cleanups do not run later either.
    """
    _requeue_after_route_wait(ticket)
    from core.line.pending_delivery import schedule
    schedule(ticket.id, workspace.path, "development", cause="development_no_route")
    cause = "development_no_route"
    floor = f"{QUOTA_FLOOR_MIN:g}"
    message = f"development apos o PLAN sem rota com cota acima de {floor}%"
    if slice_index > 1:
        message = (
            f"development da fatia {slice_index}/{slice_total} sem rota com cota acima de {floor}%; "
            "o trabalho das fatias anteriores permanece na worktree"
        )
    progress.phase("agent", "skipped", message, cause="route_wait")
    progress.set_outcome(message, "route_wait")
    print(
        f"[AGUARDANDO] {message}. Ticket segue planned e volta a fila depois ({ROUTE_WAIT_MARKER}).",
        file=sys.stderr,
    )
    print(f"[i] Worktree preservada: {workspace.path}", file=sys.stderr)
    if args.json:
        print(json.dumps({
            "ok": False, "cause": "route_wait", "stage": "BUILD", "error": cause,
            "ticket_id": ticket.id, "workspace": str(workspace.path),
        }, indent=2, ensure_ascii=False))
    return EXIT_ROUTE_WAIT


def _stage_build_fully_resumed(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    progress: ProgressPublisher,
    implementer: str,
    plan_items: list[Any],
) -> Any:
    """Every plan slice was already `tickets_done` in the preserved BUILD artifact (USR-475 T1).

    No agent call is needed; the candidate is whatever the worktree already carries. The worktree
    must still show the implementation (BUILD never commits, so this is its own uncommitted diff);
    an empty diff means the preserved artifact's claim does not match reality, which fails closed
    the same way a real plan/candidate divergence does, instead of silently proceeding as if
    nothing had ever been built.
    """
    from core.git.autonomy import GitAutonomyManager

    git_mgr = GitAutonomyManager(workspace.main_root)
    implementation_paths = [p for p in git_mgr.changed_paths(workspace.path) if p != LEDGER_RELATIVE]
    if not implementation_paths and not _completed_build_is_merged(workspace):
        return _stage_build_evidence_mismatch(
            args, ticket, workspace, progress,
            "progress.json preservado marca todas as fatias concluidas mas a worktree nao tem alteracoes",
        )
    harness = implementer or "unknown"
    message = f"BUILD retomado: {len(plan_items)} fatia(s) ja concluida(s), {len(implementation_paths)} arquivo(s) alterado(s)"
    progress.phase("agent", "succeeded", message, harness=harness)
    if not args.json:
        print(f"[+] {message}.")
    return {
        "agent_result": AgentResult(ok=True, harness=harness, text="build resumed: all slices already done", duration_s=0.0),
        "harness": harness, "model": None, "effort": None, "cost_record": {},
        "agent_summary": message,
    }


def _completed_build_is_merged(workspace: TicketWorkspace) -> bool:
    """Prove a completed ticket branch is clean and already contained in ``origin/main``."""
    from core.git.autonomy import _run_git

    status = _run_git(["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=workspace.path)
    ahead = _run_git(["rev-list", "--count", f"{workspace.base_sha}..HEAD"], cwd=workspace.path)
    merged = _run_git(["merge-base", "--is-ancestor", "HEAD", "origin/main"], cwd=workspace.path)
    return (
        status.returncode == 0
        and not (status.stdout or "").strip()
        and ahead.returncode == 0
        and (ahead.stdout or "").strip().isdigit()
        and int(ahead.stdout.strip()) > 0
        and merged.returncode == 0
    )


def _merged_completed_build_report(
    rws: Any,
    workspace: TicketWorkspace,
    plan_items: list[Any],
    worktree_key: str,
) -> Any:
    """Keep a complete BUILD checkpoint when its clean committed candidate is already merged.

    Committing a finished worktree changes the candidate digest even though the exact commit is now
    part of ``origin/main``. In that case the immutable checkpoint remains trustworthy only when
    its plan/worktree identity and complete ordered slice list still match.
    """
    try:
        report = require_artifact(Stage.BUILD, rws)
    except StageArtifactMissing:
        return None
    planned_ids = [item.id for item in plan_items]
    if (
        report.ticket_id != rws.run_id
        or report.tickets_done != planned_ids
        or report.completed_slice_count != len(planned_ids)
        or report.plan_digest != ticket_engine.plan_digest(rws)
        or report.worktree != worktree_key
        or not report.candidate_digest
        or not _completed_build_is_merged(workspace)
    ):
        return None
    return report


def _stage_build(
    args: argparse.Namespace,
    ticket: UserTicket,
    workspace: TicketWorkspace,
    _quotas: dict[str, Any],
    route: dict[str, Any],
    progress: ProgressPublisher,
) -> Any:
    """Development agent run. Returns an int exit code, or a dict with the agent outcome.

    The preflight tuple in `route` is not a license to start an agent. Each plan slice picks again
    on the quota reading of that moment, before its agent (USR-428). A slice with no route waits
    and leaves the worktree, including whatever earlier slices already wrote.

    A preserved, coherent BUILD artifact (USR-475 T1) seeds `tickets_done` and only the slices it
    does not cover run; each finished slice persists `progress.json` immediately, so an interruption
    right after loses at most the slice in flight, never a completed one. Divergent evidence fails
    closed with `build_evidence_mismatch` instead of silently replaying or discarding work.
    """
    ticket_size = route["ticket_size"]
    # 4. Execution Phase
    mcp_healthy, mcp_reasons = check_optional_mcp_servers()
    if not mcp_healthy and not args.json:
        print(f"[!] Integração opcional MCP indisponível ({'; '.join(mcp_reasons)}). Continuando em modo degradado.")

    rws = ticket_engine.run_workspace(ticket, workspace.branch, workspace.base_sha)
    plan_items = ticket_engine.plan_tickets(rws)
    # A multi-ticket plan runs its sub-tickets sequentially inside this same ticket (USR-375 S4).
    # Every slice revalidates development before run_agent; a one-slice plan does this once (USR-428).
    sequential = len(plan_items) > 1
    worktree_key = str(workspace.path)
    try:
        candidate_digest = _build_candidate_digest(ticket.id, workspace.path, project_id=ticket.project_id)
        resumed = ticket_engine.resumable_build(rws, candidate_digest, worktree_key)
    except ticket_engine.BuildEvidenceMismatch as exc:
        resumed = _merged_completed_build_report(rws, workspace, plan_items, worktree_key)
        if resumed is None:
            return _stage_build_evidence_mismatch(args, ticket, workspace, progress, str(exc))
    if resumed is None:
        # Covers direct/test entry into BUILD as well as a valid plan that predates the
        # checkpoint marker. Bind before invoking an agent, then prove the atomic write landed.
        ticket_engine.write_build(
            rws, route.get("harness"), [],
            plan_digest=ticket_engine.plan_digest(rws),
            candidate_digest=candidate_digest,
            worktree=worktree_key,
        )
        try:
            resumed = ticket_engine.resumable_build(rws, candidate_digest, worktree_key)
        except ticket_engine.BuildEvidenceMismatch as exc:
            return _stage_build_evidence_mismatch(args, ticket, workspace, progress, str(exc))
    done_ids = set(resumed.tickets_done) if resumed is not None else set()
    tickets_done: list[str] = list(resumed.tickets_done) if resumed is not None else []
    implementer = str((resumed.harness if resumed is not None else None) or route.get("harness") or "")
    if resumed is not None and not args.json:
        print(f"[+] BUILD retomado: {len(done_ids)}/{len(plan_items)} fatia(s) ja concluida(s).")
    if resumed is not None and done_ids.issuperset(item.id for item in plan_items):
        return _stage_build_fully_resumed(args, ticket, workspace, progress, implementer, plan_items)
    total_duration = 0.0
    selected_harness = implementer
    selected_model: Optional[str] = None
    cost_before: Any = None
    cost_harness: Optional[str] = None
    report: Any = None
    preflight_harness = route.get("harness") if isinstance(route.get("harness"), str) else None
    for index, item in enumerate(plan_items, start=1):
        if item.id in done_ids:
            logger.info("estagio BUILD: fatia %s ja concluida em tentativa anterior, pulada", item.id)
            if not args.json:
                print(f"--> Sub-ticket {index}/{len(plan_items)} do plano: {item.id} ja concluido, pulado.")
            continue
        resolved = _resolve_development_slice(
            args, ticket, index=index, total=len(plan_items), preflight_harness=preflight_harness,
        )
        if resolved is None:
            return _stage_development_route_wait(
                args, ticket, workspace, progress, slice_index=index, slice_total=len(plan_items),
            )
        selected_harness, selected_model, follow_pin, quotas = resolved
        slice_before = quotas.get(selected_harness, {}).get("headroom")
        if cost_harness != selected_harness:
            cost_before = slice_before
            cost_harness = selected_harness
        if sequential and not args.json:
            print(f"--> Sub-ticket {index}/{len(plan_items)} do plano: {item.id} {item.title}")
        if not args.json:
            print(f"\n--> Iniciando desenvolvimento via {selected_harness.upper()}...")
        extra = ticket_engine.sub_ticket_prompt(item, index, len(plan_items)) if sequential else ""
        report = _run_dev_agent(
            args, ticket, workspace, quotas, selected_harness, selected_model, progress,
            extra_prompt=extra, pinned=follow_pin,
        )
        from core.line.recovery_receipt import record_implementation
        if report.result is not None:
            record_implementation(rws, report.result.harness or selected_harness, report.result.model or selected_model)
        early = _stage_agent_early_exit(
            args, ticket, workspace, report, selected_harness, slice_before, ticket_size, progress
        )
        if early is not None:
            return early
        total_duration += float(report.total_duration_s or 0.0)
        tickets_done.append(item.id)
        implementer = selected_harness
        if report.route is not None:
            implementer = report.route[0]
        # Persist this slice now (USR-475 T1), not only after the whole plan finishes: a resume
        # right after this point replays neither this slice nor any earlier one.
        ticket_engine.write_build(
            rws, implementer, tickets_done,
            plan_digest=ticket_engine.plan_digest(rws),
            candidate_digest=_build_candidate_digest(ticket.id, workspace.path, project_id=ticket.project_id),
            worktree=worktree_key,
        )

    agent_result = report.result
    if report.route is not None:
        selected_harness, selected_model = report.route  # the harness that actually did the work
    if agent_result.model:
        selected_model = agent_result.model  # the model the CLI reported, not only the cascade alias

    quotas_after = inspect_quotas()
    after_headroom = quotas_after.get(selected_harness, {}).get("headroom")
    cost_record = record_ticket_quota_cost(
        ticket_id=ticket.id,
        harness=selected_harness,
        before_headroom=cost_before,
        after_headroom=after_headroom,
        duration_s=total_duration if sequential else report.total_duration_s,
        success=True,
    )
    if not args.json:
        print(f"\n{format_ticket_quota_summary(cost_record)}")

    if _cancelled():  # cancelled right as the agent finished: do not even look at its output
        return _abort_cancelled(progress, ticket.id, args.json, workspace=workspace)

    # Trabalho ja commitado por uma tentativa anterior conta: sem isso a worktree preservada
    # virava "agente sem alteracoes" e o ticket ia para hold com a implementacao pronta.
    implementation_paths = _implementation_diff_paths(workspace.path)
    if not implementation_paths:
        return _stage_agent_no_changes(
            args, ticket, workspace, agent_result, selected_harness, ticket_size, cost_record, progress
        )

    # BUILD artifact: already written per-slice above (last slice's call covers the final state);
    # the implementer family REVIEW must differ from (stage_review reads `harness`).
    require_artifact(Stage.BUILD, rws)
    agent_summary = redacted_head(agent_result.text, 800)
    progress.phase(
        "agent", "succeeded", f"{len(implementation_paths)} arquivo(s) alterado(s)", harness=selected_harness
    )
    if not args.json:
        print(f"[+] Desenvolvimento concluído pelo {selected_harness.upper()}.")
        print(f"[i] Resumo do agente: {agent_summary or '(vazio)'}")
    return {
        "agent_result": agent_result, "harness": selected_harness, "model": selected_model,
        "effort": agent_result.effort, "cost_record": cost_record, "agent_summary": agent_summary,
    }


def _run(argv: Optional[list[str]], box: list[ProgressPublisher], stack: contextlib.ExitStack) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    run_outcome.bind_attempt(
        str(_resume_delivery_target(args) or args.ticket_id or ""), args.project or "darkfac",
        run_id=args.run_id, enabled=not (args.dry_run or args.cancel),
    )

    # 00. Cancel mode (USR-166): only writes the control file the running launcher watches
    if args.cancel:
        return _request_cancel(args)

    resume_target = _resume_delivery_target(args)
    locked = _stage_line_lock(args, stack, resume_target)
    if locked is not None:
        return locked

    # 0. Resume delivery mode (USR-116): rebase, validate, and deliver an existing worktree in a fresh process
    if args.resume_delivery:
        target_ticket_id = resume_target
        if not target_ticket_id:
            print("[ERRO] --resume-delivery requer um TICKET_ID.", file=sys.stderr)
            return 1
        return resume_delivery(
            ticket_id=target_ticket_id,
            worktree_path=Path(args.worktree) if args.worktree else None,
            skip_validation=args.skip_validation,
            no_commit=args.no_commit,
            no_push=args.no_push,
            as_json=args.json,
        )

    refused = _stage_check_harness(args)
    if refused is not None:
        return refused

    if args.create and args.queue_only:
        # USR-560: registering in the control store needs no quota probe (10 s+ per provider).
        quotas: dict[str, Any] = {}
    else:
        quotas = inspect_quotas()
        if not args.json:
            print(format_quota_report(quotas))

    override_granted = check_explicit_override(args.prompt, args.force)

    # 1. Ticket resolution or creation
    ticket, intake_exit = _stage_intake(args)
    if ticket is None:
        return intake_exit
    run_outcome.bind_attempt(ticket.id, ticket.project_id, enabled=not (args.dry_run or args.queue_only))

    # An open PR outlives the process lease. Refuse before creating a second worktree or routing an
    # agent, and identify the existing execution for both humans and machine callers.
    if not args.dry_run:
        try:
            from core.projects.registry import ProjectRegistry

            active_pr = find_active_pull_request(
                ticket.project_id,
                ticket.id,
                project_registry=ProjectRegistry(PROJECT_ROOT / ".factory" / "projects.json"),
            )
        except PullRequestLookupError as exc:
            refusal = {"status": "refused", "reason": "pull_request_lookup_unavailable", "ticket_id": ticket.id,
                       "project_id": ticket.project_id, "message": str(exc)}
            print(json.dumps(refusal, ensure_ascii=False) if args.json else f"[RECUSA] {exc}", file=sys.stderr)
            _report_pre_receipt_refusal(args, "pull_request_lookup_unavailable", str(exc))
            return 2
        if active_pr is not None:
            refusal = {"status": "refused", "reason": "active_pull_request", "ticket_id": ticket.id,
                       "project_id": ticket.project_id, "existing_execution": active_pr.to_dict()}
            print(json.dumps(refusal, ensure_ascii=False) if args.json else
                  f"[RECUSA] Ticket {ticket.id} ja possui PR ativo #{active_pr.number}: {active_pr.url}", file=sys.stderr)
            _report_pre_receipt_refusal(args, "active_pull_request", f"PR ativo #{active_pr.number}")
            return 2

    # Live line board (USR-140): best-effort phase events. Held until the run is known not to be a dry
    # run; a publishing failure can never block or change the outcome of this launcher.
    progress = open_progress(ticket.id, ticket.project_id, ticket.title)
    progress.hold()
    box.append(progress)
    run_outcome.bind_attempt(ticket.id, ticket.project_id, progress=progress)
    progress.phase("preflight", "running", "cota, tamanho do ticket e roteamento")

    route = _stage_preflight(args, ticket, quotas, override_granted, progress)
    if isinstance(route, int):
        return route

    progress.phase(
        "preflight",
        "succeeded",
        f"rota {route['harness']} (modelo {route['model'] or 'default'}, motivo {route['reason']})",
        harness=route["harness"],
    )
    progress.release()
    # USR-208: every ticket and phase is an execution with its own id in Hub Live (best effort, never raises).
    exec_tracker = execution_registry.attach_progress(
        progress, ticket.id, harness=route["harness"], model=route["model"], title=ticket.title
    )

    # Cancellation scope (USR-166): the same token/guards the line uses (USR-152), fed by the per-ticket
    # control file and termination signals. `_run_bounded` kills the agent's process tree when it fires.
    stack.enter_context(
        local_cancel.watch(
            ticket.id, progress.run_id, fresh=progress.owns_run, not_before=local_cancel.LAUNCHED_AT
        )
    )
    if _cancelled():
        _report_pre_receipt_refusal(args, "cancelled", _cancel_message())
        return _abort_cancelled(progress, ticket.id, args.json)

    # 3. Own worktree (USR-69)
    workspace, ws_exit = _stage_workspace(args, ticket, progress)
    if workspace is None:
        return ws_exit
    try:
        _publish_admission_receipt(ticket, workspace)
    except OSError as exc:
        # The receipt is an internal hand-off for the owner express lane. Keep execution behavior
        # intact if local runtime storage is unavailable, while making the loss observable.
        logger.warning("Could not publish admission receipt for %s: %s", ticket.id, exc)
    if _cancelled():
        return _abort_cancelled(progress, ticket.id, args.json, workspace=workspace)

    resume_review = _can_resume_invalid_review(ticket, workspace) or _can_resume_built_candidate(ticket, workspace)
    if resume_review:
        # Preserve the validated plan/build/review diagnostics and resume at REVIEW.
        built = _resumed_build_result(ticket, workspace, progress)
    else:
        # INTAKE -> GRILL -> PLAN: BUILD never starts without a validated plan artifact.
        plan_refused = _stage_plan(args, ticket, workspace, route, progress)
        if plan_refused is not None:
            return plan_refused
        if _cancelled():
            return _abort_cancelled(progress, ticket.id, args.json, workspace=workspace)
        built = _stage_build(args, ticket, workspace, quotas, route, progress)
    if isinstance(built, int):
        # EXIT_ROUTE_WAIT is one of these ints. The waiting stage already requeued the ticket.
        # Delivery does not start, and this return does not call `_report_workspace_fate` or
        # `_discard_untouched_workspace`: the worktree, including the PLAN file and earlier slices, stays.
        return built

    exit_code, completion_info = _stage_deliver(args, ticket, workspace, progress, exec_tracker)

    delivery_done = exit_code == 0 and completion_info.get("ok", False)
    if (
        exit_code == EXIT_CANCELLED
        or completion_info.get("cause") == "cancelled"
        or (_cancelled() and not delivery_done)  # e.g. the delivery process was killed with this launcher
    ):
        return _abort_cancelled(progress, ticket.id, args.json, workspace=workspace)

    delivered = exit_code == 0 and completion_info.get("ok", False)
    _emit_delivery_marker(args, ticket, completion_info, progress, delivered=delivered)
    if exit_code == EXIT_ROUTE_WAIT:
        pass  # requeue: the outcome was already recorded by the waiting stage
    elif not delivered:
        failure_text = completion_info.get("error") or completion_info.get("cause") or f"codigo {exit_code}"
        progress.set_outcome(f"entrega falhou: {failure_text}", str(completion_info.get("cause") or "delivery_failed"))

    if args.json:
        payload = ticket_stages.final_json_payload(
            ticket, route["ticket_size"], built["cost_record"], built["harness"], built["model"],
            built["effort"], built["agent_result"], workspace, built["agent_summary"], delivered,
            completion_info, progress,
        )
        print(json.dumps(payload, indent=2, ensure_ascii=False))

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
