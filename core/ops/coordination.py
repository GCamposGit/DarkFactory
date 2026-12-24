"""Deterministic entry point for interactive factory coordination."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel

from core.ops import briefing
from core.paths import project_root, state_root

logger = logging.getLogger(__name__)

HARNESS_NAMES = frozenset({"claude", "codex", "grok", "antigravity"})


class CoordinationReceipt(BaseModel):
    project_id: str
    harness: str
    role: str
    status: str
    in_flight: list[str]
    ticket_id: str | None = None
    first_action: str
    route: dict[str, str | None] | None = None
    route_event_id: str | None = None
    active_run: dict[str, Any] | None = None
    cost_available_usd: float | None = None
    stalls: list[dict[str, Any]] = []
    created_at: str


Runner = Callable[[list[str]], str]
_REFUSAL = "ja possui PR ativo"
_RED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
_GREEN = {"SUCCESS", "SKIPPED", "NEUTRAL"}


def _run(argv: list[str]) -> str:
    """Run gh or git read-only; any failure raises so callers can fail closed."""
    done = subprocess.run(argv, cwd=project_root(), capture_output=True, text=True, encoding="utf-8",
                          timeout=60, check=True)
    return done.stdout


def _ci_state(rollup: Any) -> str:
    states = [str((row or {}).get("conclusion") or (row or {}).get("state") or "").upper()
              for row in (rollup or []) if isinstance(row, dict)]
    if any(state in _RED for state in states):
        return "red"
    return "green" if states and all(state in _GREEN for state in states) else "pending"


def _is_terminal(ticket_id: str) -> bool:
    try:
        from core.demands.queue_store import get_ticket, is_terminal_ticket

        ticket = get_ticket(ticket_id)
        return ticket is not None and is_terminal_ticket(ticket)
    except Exception:  # noqa: BLE001 - unknown status keeps the PR visible
        return False


def _unavailable(source: str, exc: Exception) -> dict[str, Any]:
    logger.warning("Fonte de stall indisponivel: %s (%s)", source, type(exc).__name__)
    return {"kind": "source_unavailable", "source": source, "error": type(exc).__name__}


def _dispatcher_stalls() -> list[dict[str, Any]]:
    path = state_root() / "runs" / "fleet_dispatcher_state.json"
    try:
        if not path.is_file():
            return []
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("activity") == "blocked" and state.get("free_hosts"):
            return [{"kind": "dispatcher_blocked_with_free_host", "free_hosts": list(state["free_hosts"]),
                     "failures": list(state.get("recent_failures") or [])[-5:]}]
        return []
    except (OSError, ValueError, AttributeError) as exc:
        return [_unavailable("dispatcher_state", exc)]


def _deploy_deferral_stalls() -> list[dict[str, Any]]:
    """Surface exhausted node convergence. A missing file is idle, not a failure."""
    path = state_root() / "runs" / "deploy_deferrals.json"
    try:
        if not path.is_file():
            return []
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [_unavailable("deploy_deferrals", exc)]
    if not isinstance(loaded, dict):
        return [_unavailable("deploy_deferrals", ValueError("deploy_deferrals_not_object"))]
    stalls: list[dict[str, Any]] = []
    for key, record in loaded.items():
        if not isinstance(record, dict) or record.get("recovery_exhausted") is not True:
            continue
        stalls.append({
            "kind": "deploy_convergence_exhausted",
            "sha": str(record.get("target_sha") or key),
            "pending_node": record.get("pending_node"),
            "reason": record.get("reason"),
            "recovery_attempts": record.get("recovery_attempts"),
        })
    return stalls


def _deploy_exhausted_action(stall: dict[str, Any]) -> str:
    sha = str(stall.get("sha") or "desconhecido")
    node = stall.get("pending_node") or "desconhecido"
    reason = stall.get("reason") or "sem motivo registrado"
    attempts = stall.get("recovery_attempts")
    return (
        f"Stall deploy_convergence_exhausted: sha {sha}, nó {node}, "
        f"motivo {reason}, recovery_attempts={attempts}. "
        "Ler as linhas [NODE SYNC], limpar a causa e então executar "
        "python C:\\dev\\DarkFac\\scripts\\dokploy_redeploy.py."
    )


def _pr_stalls(runner: Runner) -> list[dict[str, Any]]:
    try:
        state = json.loads((state_root() / "runs" / "fleet_dispatcher_state.json").read_text(encoding="utf-8"))
        failures = state.get("recent_failures") or []
    except (OSError, ValueError, AttributeError):
        failures = []
    try:
        prs = json.loads(runner(["gh", "pr", "list", "--state", "open", "--json",
                                 "number,title,isDraft,headRefName,statusCheckRollup"]))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [_unavailable("gh_pr_list", exc)]
    stalls: list[dict[str, Any]] = []
    for pr in prs:
        found = re.search(r"\[(USR-\d+)\]", pr.get("title") or "") or re.search(
            r"usr-(\d+)", pr.get("headRefName") or "", re.IGNORECASE)
        if not found:
            continue
        ticket_id = found.group(1) if found.group(1).startswith("USR-") else f"USR-{found.group(1)}"
        if _is_terminal(ticket_id):
            continue
        loop = any(row.get("ticket") == ticket_id and _REFUSAL in str(row.get("reason") or "")
                   for row in failures if isinstance(row, dict))
        stalls.append({"kind": "ticket_pr_open", "ticket_id": ticket_id, "pr": pr.get("number"),
                       "draft": bool(pr.get("isDraft")), "ci": _ci_state(pr.get("statusCheckRollup")),
                       "refusal_loop": loop})
    return stalls


def _project_repo(project_id: str) -> tuple[list[str], str]:
    """Git arguments selecting the project's checkout, and its remote base branch."""
    if project_id == "darkfac":
        return [], "origin/main"
    from core.projects.registry import get_project_registry

    project = get_project_registry().get_project(project_id)
    path = project.resolve_path() if project is not None else None
    if path is None:
        raise ValueError(f"project_checkout_unknown:{project_id}")
    return ["-C", str(path)], f"origin/{project.default_branch}"


def _hold_stalls(runner: Runner) -> list[dict[str, Any]]:
    try:
        from core.line.admission_store import AdmissionStore

        holds = AdmissionStore(state_root() / "admission.sqlite3").ticket_holds()
    except Exception as exc:  # noqa: BLE001 - store errors must not break the receipt
        return [_unavailable("admission_store", exc)]
    stalls: list[dict[str, Any]] = []
    for hold in holds:
        ticket_id = str(hold.get("ticket_id") or "")
        project = str(hold.get("project_id") or "darkfac")
        try:
            repo, base = _project_repo(project)
            rows = runner(["git", *repo, "log", base, "-F", f"--grep=[{ticket_id}]", "--format=%H%x09%s"])
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            stalls.append(_unavailable("git_log", exc))
            stalls.append({"kind": "hold", "ticket_id": ticket_id, "cause": hold.get("cause")})
            continue
        sha = next((line.split("\t", 1)[0] for line in rows.splitlines() if f"[{ticket_id}]" in line), "")
        stalls.append({"kind": "hold_already_delivered", "ticket_id": ticket_id, "sha": sha,
                       "project_id": hold.get("project_id")} if sha
                      else {"kind": "hold", "ticket_id": ticket_id, "cause": hold.get("cause")})
    return stalls


def detect_stalls(runner: Runner | None = None) -> list[dict[str, Any]]:
    """Read-only scan for a stopped factory; every external source fails closed."""
    run = runner or _run
    return _dispatcher_stalls() + _deploy_deferral_stalls() + _pr_stalls(run) + _hold_stalls(run)


def _stall_action(stalls: list[dict[str, Any]]) -> str | None:
    prs = [s for s in stalls if s["kind"] == "ticket_pr_open"]
    for stall in prs:
        if stall["ci"] == "green":
            return (f"Revisar (outra familia), promover e mesclar o PR #{stall['pr']} do ticket "
                    f"{stall['ticket_id']}.")
    for stall in prs:
        if stall["ci"] == "red":
            return f"Corrigir o CI do PR #{stall['pr']} do ticket {stall['ticket_id']}."
    for stall in stalls:
        if stall["kind"] == "hold_already_delivered":
            return (f"Conferir o aceite de {stall['ticket_id']} contra o diff de {stall['sha'][:8]}; se cumprido: "
                    f"python -m core.demands.cli complete "
                    f"{stall['ticket_id']} --sha {stall['sha']} --evidence \"<texto>\""
                    + (f" --project {stall['project_id']}" if stall.get("project_id") not in (None, "darkfac") else ""))
    holds = [f"{s['ticket_id']} ({s.get('cause')})" for s in stalls if s["kind"] == "hold"]
    for stall in stalls:
        if stall["kind"] == "dispatcher_blocked_with_free_host":
            if holds:
                return f"Fila parada por hold: tratar a causa de {', '.join(holds)}."
            return "Despachante bloqueado com host livre: diagnosticar recent_failures do estado."
    for stall in stalls:
        if stall["kind"] == "deploy_convergence_exhausted":
            return _deploy_exhausted_action(stall)
    return None


def _project_id(root: Path) -> str:
    explicit = os.environ.get("DARKFAC_PROJECT_ID", "").strip()
    if explicit:
        return explicit
    if (root / "MISSION.md").is_file():
        return "darkfac"
    return root.name


def _candidates() -> list[Any]:
    """Use the canonical feeder eligibility checks; this read path never admits work."""
    from core.demands.store import DemandsStore
    from core.line.backlog_feeder import BacklogFeeder
    from core.line.owner_intake import open_line_store

    demands = DemandsStore(project_root() / ".factory" / "demands" / "demands.json")
    return BacklogFeeder(demands, control_store=open_line_store()).list_candidates()


def _in_flight() -> list[str]:
    try:
        from core.line.fleet_dispatcher import running_fleet_tickets

        return sorted(running_fleet_tickets())
    except Exception:  # noqa: BLE001 - receipt remains useful when fleet telemetry is offline
        return []


def _active_run_details(active: list[str]) -> dict[str, Any] | None:
    """Recover the durable run boundary and evidence before admitting another ticket."""
    try:
        from core.paths import state_root

        journal = state_root() / "runs" / "pending_deliveries.json"
        if journal.is_file():
            rows = json.loads(journal.read_text(encoding="utf-8"))
            pending = [row for row in rows if isinstance(row, dict) and row.get("status") == "awaiting_deploy"] \
                if isinstance(rows, list) else []
            for row in pending:
                if not active or row.get("ticket_id") in active:
                    return {
                        "ticket_id": row["ticket_id"], "run_id": row["run_id"],
                        "stage": row.get("stage", "deploy"),
                        "evidence_refs": list(row.get("evidence_refs") or []),
                    }
        from core.line.live_run import state_directory, load_state

        if not active:
            return None
        ticket_id = sorted(active)[0]
        live_path = state_directory(state_root()) / f"{ticket_id}.json"
        live = load_state(state_directory(state_root()), ticket_id)
        if live:
            return {
                "ticket_id": live.ticket_id, "run_id": live.run_id,
                "stage": live.active_phase or live.last_phase or "in_flight",
                "evidence_refs": [str(live_path)] if live_path.is_file() else [],
            }
    except (OSError, ValueError, TypeError):
        logger.warning("Could not recover the active delivery journal")
    if not active:
        return None
    return {"ticket_id": sorted(active)[0], "run_id": None, "stage": "in_flight", "evidence_refs": []}


def _route(ticket: Any, harness: str, stage: str) -> tuple[dict[str, str | None] | None, float | None, str | None]:
    """Ask the stage router once, passing the ticket so route logs and budget share identity."""
    from core.line.routing import pick
    from core.usage.ledger import ModelUsageLedger

    spent = ModelUsageLedger().spent_usd(ticket.id, "openrouter")
    route = pick(
        stage, [f"harness:{name}" for name in sorted(HARNESS_NAMES - {"antigravity"})],
        ticket_id=ticket.id, project_id=ticket.project_id, spent_usd=spent,
        execution_context="interactive", operating_harness=harness,
    )
    if route is None:
        return None, None, None
    available: float | None = None
    try:
        from core.line.routing import load_routing_config

        available = max(0.0, load_routing_config().run_caps.openrouter_usd - spent)
    except (AttributeError, OSError, ValueError):
        pass
    # `pick` does not issue a durable route-event id. Link to the actual usage event
    # when one exists; otherwise leave the reference absent instead of inventing a UUID.
    try:
        events = ModelUsageLedger()._store.read().get("events", [])
        matching = [event for event in events if event.get("ticket_id") == ticket.id
                    and event.get("project_id") == ticket.project_id]
        event_id = matching[-1].get("invocation_id") if matching else None
    except (AttributeError, OSError, TypeError, ValueError):
        event_id = None
    return {"stage": stage, "harness": route[0], "model": route[1]}, available, event_id


def coordinate(*, harness: str | None = None, entry: str = "short-request",
               runner: Runner | None = None) -> CoordinationReceipt:
    """Run the shared short-request or explicit-skill-file coordination entry."""
    from core.line.operating_harness import resolve_operating_harness

    selected_harness = (harness or resolve_operating_harness() or "codex").strip().lower()
    if selected_harness not in HARNESS_NAMES:
        raise ValueError(f"harness invalido: {selected_harness}")
    if entry not in {"short-request", "skill-file"}:
        raise ValueError(f"entrada invalida: {entry}")
    # Both entry modes deliberately share this exact read and recovery path.
    root = project_root()
    candidates = _candidates()
    eligible = [item for item in candidates if item.eligible and item.ticket is not None]
    active = _in_flight()
    active_run = _active_run_details(active)
    if active_run and active_run.get("ticket_id") not in active:
        active.append(str(active_run["ticket_id"]))
    if active or active_run:
        status = "in_flight"
        first = (f"Retomar o run {active_run['run_id']} do ticket {active_run['ticket_id']} "
                 f"na etapa {active_run['stage']}; preservar as evidencias existentes." if active_run and active_run.get("run_id")
                 else "Aguardar a retomada do trabalho em voo antes de admitir outro ticket.")
        ticket = None
        route = None
        cost = None
        route_event_id = None
    elif not eligible:
        status = "idle"
        first = "Fila sem trabalho elegível; aguardar evento do despachante."
        ticket = None
        route = None
        cost = None
        route_event_id = None
    else:
        # The feeder preserves creation order for admission. Interactive coordination must
        # honor the dispatcher's explicit priority among the already eligible candidates.
        eligible.sort(key=lambda item: (
            -int(getattr(item.ticket, "priority", 0)),
            getattr(item.ticket, "created_at", datetime.min.replace(tzinfo=timezone.utc)),
            item.ticket.id,
        ))
        candidate = eligible[0]
        ticket = candidate.ticket
        status = "ready"
        ticket_status = getattr(ticket, "status", "implementing")
        status_name = str(getattr(ticket_status, "value", ticket_status)).lower()
        stage = {
            "planned": "planning", "implementing": "development",
            "validating": "review", "reviewing": "review",
        }.get(status_name, "development")
        route, cost, route_event_id = _route(ticket, selected_harness, stage)
        first = (f"Delegar {ticket.id} na etapa {stage} pelo roteador." if route
                 else f"Aguardar rota para {ticket.id} no despachante.")
        if route is None:
            status = "wait"
    stalls = detect_stalls(runner)
    stall_action = _stall_action(stalls)
    deploy_action = _stall_action([
        stall for stall in stalls if stall["kind"] == "deploy_convergence_exhausted"
    ])
    # delivery_wait leaves the deploy run in flight after recovery is exhausted.
    # The run stays on the receipt; the next action is the convergence itself.
    deploy_in_flight = status == "in_flight" and (active_run or {}).get("stage") == "deploy"
    if deploy_in_flight and deploy_action:
        first = deploy_action
    elif stall_action and status != "in_flight":
        first, status = stall_action, "stalled"
    receipt = CoordinationReceipt(
        project_id=(
            ticket.project_id if ticket else
            next((item.ticket.project_id for item in eligible
                  if getattr(item.ticket, "project_id", None)), _project_id(root))
        ),
        harness=selected_harness,
        role="coordinator", status=status, in_flight=active, ticket_id=ticket.id if ticket else None,
        first_action=first, route=route, route_event_id=route_event_id,
        active_run=active_run, cost_available_usd=cost, stalls=stalls, created_at=datetime.now(timezone.utc).isoformat(),
    )
    target = state_root() / "coordination" / "last_receipt.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(receipt.model_dump_json(indent=2) + "\n", encoding="utf-8")
    briefing.render_briefing()
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inicia a coordenacao autonoma da DarkFac")
    parser.add_argument("--harness", choices=sorted(HARNESS_NAMES))
    parser.add_argument("--entry", choices=("short-request", "skill-file"), default="short-request")
    args = parser.parse_args(argv)
    receipt = coordinate(harness=args.harness, entry=args.entry)
    sys.stdout.write(receipt.model_dump_json(indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
