"""CLI interface for managing User Demands and Backlog tickets."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# Ensure UTF-8 on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.demands.models import DemandInput
from core.demands.service import build_default_demands_service
from core.paths import state_root
from core.roadmap.models import DeliveryStatus, PlanningHorizon, RoadmapItemType


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Dark Factory User Demands & Backlog CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # guide command
    guide_p = subparsers.add_parser("guide", help="Analyze and refine a user demand at zero cost ($0)")
    guide_p.add_argument("--title", required=True, help="Demand title")
    guide_p.add_argument("--problem", default="", help="Problem statement")
    guide_p.add_argument("--journey", default="", help="Core user journey")
    guide_p.add_argument("--non-goals", nargs="*", default=[], help="List of non-goals")
    guide_p.add_argument("--criteria", nargs="*", default=[], help="Acceptance criteria")
    guide_p.add_argument("--project", default="darkfac", help="Project identifier")
    guide_p.add_argument("--priority", type=int, default=0, help="Queue priority (larger values run first)")
    guide_p.add_argument("--force-heuristic", action="store_true", help="Force deterministic script without Ollama")
    guide_p.add_argument("--json", action="store_true", help="Output raw JSON")

    # create command
    create_p = subparsers.add_parser("create", help="Create and insert a specified ticket into the backlog")
    create_p.add_argument("--title", required=True, help="Demand title")
    create_p.add_argument("--problem", default="", help="Problem statement")
    create_p.add_argument("--journey", default="", help="Core user journey")
    create_p.add_argument("--non-goals", nargs="*", default=[], help="List of non-goals")
    create_p.add_argument("--criteria", nargs="*", default=[], help="Acceptance criteria")
    create_p.add_argument("--project", default="darkfac", help="Project identifier")
    create_p.add_argument("--priority", type=int, default=0, help="Queue priority (larger values run first)")
    create_p.add_argument("--horizon", default="now", choices=["now", "next", "later", "exploratory", "unscheduled"])
    create_p.add_argument("--type", default="feature", choices=["feature", "quality", "infrastructure", "operations", "documentation"])
    create_p.add_argument("--force-heuristic", action="store_true", help="Force deterministic script without Ollama")
    create_p.add_argument("--json", action="store_true", help="Output raw JSON")

    # list command
    list_p = subparsers.add_parser("list", help="List user demand tickets")
    list_p.add_argument("--project", default=None, help="Filter by project")
    list_p.add_argument("--status", default=None, help="Filter by status")
    list_p.add_argument("--json", action="store_true", help="Output raw JSON")

    # show command
    show_p = subparsers.add_parser("show", help="Show details of a ticket")
    show_p.add_argument("ticket_id", help="Ticket ID (e.g. USR-01)")
    show_p.add_argument("--json", action="store_true", help="Output raw JSON")

    # status command
    status_p = subparsers.add_parser("status", help="Update ticket status")
    status_p.add_argument("ticket_id", help="Ticket ID (e.g. USR-01)")
    status_p.add_argument("new_status", choices=[s.value for s in DeliveryStatus])
    status_p.add_argument("--notes", default=None, help="Status change notes")

    # grill command
    grill_p = subparsers.add_parser("grill", help="Conduct clarifying Q&A (Grill) to stress scope and refine a ticket")
    grill_p.add_argument("ticket_id", help="Ticket ID (e.g. USR-09)")
    grill_p.add_argument(
        "--auto-accept",
        action="store_true",
        help="Recusado: nao adota a opcao recomendada no lugar de uma resposta",
    )
    grill_p.add_argument("--force-heuristic", action="store_true", help="Force deterministic questions without Ollama")
    grill_p.add_argument("--answers", default=None, help="JSON string with custom answers dict")
    grill_p.add_argument("--json", action="store_true", help="Output raw JSON")

    complete_p = subparsers.add_parser("complete", help="Close a ticket delivered to origin/main, proving the sha")
    complete_p.add_argument("ticket_id", help="Ticket ID (e.g. USR-447)")
    complete_p.add_argument("--sha", required=True, help="Delivery commit sha, ancestor of origin/main")
    complete_p.add_argument("--evidence", required=True, help="Short evidence text")
    complete_p.add_argument("--project", default="darkfac", help="Project identifier")

    return parser


def _git(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *argv], cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8")


def complete_ticket(ticket_id: str, sha: str, evidence: str, project: str = "darkfac",
                    git: Callable[[list[str]], subprocess.CompletedProcess[str]] = _git) -> int:
    """Close ``ticket_id`` only when ``sha`` is on the project's origin base and its range cites the ticket."""
    from core.demands.queue_store import ControlStoreUnavailableError, get_ticket, register_ticket
    from core.line.admission_store import AdmissionStore

    base, prefix = "origin/main", []
    if project != "darkfac":  # the proof lives in the product's own repository
        from core.projects.registry import get_project_registry
        from core.projects.ticket_execution import ProjectExecutionError, project_checkout

        descriptor = get_project_registry().get_project(project)
        try:
            if descriptor is None:
                raise ProjectExecutionError(f"projeto {project} nao cadastrado")
            base, prefix = f"origin/{descriptor.default_branch}", ["-C", str(project_checkout(descriptor))]
        except ProjectExecutionError as exc:
            print(f"[RECUSA] {exc}", file=sys.stderr)
            return 2
    git([*prefix, "fetch", "-q", "origin"])
    if git([*prefix, "merge-base", "--is-ancestor", sha, base]).returncode != 0:
        print(f"[RECUSA] {sha} nao e ancestral de {base}.", file=sys.stderr)
        return 2
    cited = git([*prefix, "log", "-F", f"--grep=[{ticket_id}]", "--format=%H", f"{sha}~50..{sha}"])
    if cited.returncode != 0 or not cited.stdout.strip():
        cited = git([*prefix, "log", "-F", f"--grep=[{ticket_id}]", "--format=%H", "-n1", sha])
    if cited.returncode != 0 or not cited.stdout.strip():
        print(f"[RECUSA] nenhum commit ate {sha} cita [{ticket_id}].", file=sys.stderr)
        return 2
    try:
        ticket = get_ticket(ticket_id)
    except ControlStoreUnavailableError as exc:
        print(f"[ERRO] control store indisponivel ao buscar {ticket_id}: {exc}", file=sys.stderr)
        return 3
    if ticket is None:
        print(f"[ERRO] Ticket {ticket_id} nao encontrado na fila.", file=sys.stderr)
        return 1
    done = ticket.model_copy(update={"status": DeliveryStatus.COMPLETED, "delivery_evidence": f"{sha} {evidence}"})
    register_ticket(done, source="cli-complete")
    AdmissionStore(state_root() / "admission.sqlite3").reset_budget(project, ticket_id)
    print(f"[OK] {ticket_id} concluido com {sha}; hold e orcamento liberados.")
    return 0


def _print_grill_result(result, as_json: bool) -> int:
    pending = "grill-pending" in result.refined_ticket.tags
    if as_json:
        print(result.model_dump_json(indent=2))
    elif pending:
        print(f"\n[PENDENTE] Ticket {result.ticket_id} segue aguardando resposta explicita.")
        for change in result.summary_of_changes:
            print(f"  - {change}")
        nxt = result.continued_session
        if nxt is not None:
            for question in nxt.questions:
                print(f"  ? {question.question}")
    else:
        print(f"\n[OK] Ticket {result.ticket_id} refinado com sucesso!")
        for change in result.summary_of_changes:
            print(f"  - {change}")
    return 2 if pending else 0


def _explicit_cli_answer(question) -> str | None:
    print(f"\n- {question.question}")
    if question.context_reason:
        print(f"    (Motivo: {question.context_reason})")
    for index, option in enumerate(question.options, 1):
        mark = " [RECOMENDADO]" if option.is_recommended else ""
        print(f"    {index}. {option.label}{mark}")
    try:
        choice = input("    Numero da opcao ou texto (vazio deixa pendente): ").strip()
    except (EOFError, KeyboardInterrupt):
        print("    (entrada encerrada; a pergunta continua pendente)")
        return None
    if not choice:
        return None
    if choice.isdigit() and 1 <= int(choice) <= len(question.options):
        return question.options[int(choice) - 1].label
    return choice


def _run_grill_command(service, args) -> int:
    if args.auto_accept and not args.answers:
        print(
            "[RECUSA] --auto-accept nao responde decisao material. Envie --answers com o texto escolhido.",
            file=sys.stderr,
        )
        return 2
    try:
        session = service.start_grill_session(args.ticket_id, force_heuristic=args.force_heuristic)
    except KeyError as exc:
        print(f"[ERRO] {exc}", file=sys.stderr)
        return 1
    if args.answers:
        try:
            parsed = json.loads(args.answers)
        except json.JSONDecodeError as exc:
            print(f"[ERRO] Formato de answers invalido (JSON esperado): {exc}", file=sys.stderr)
            return 1
        if not isinstance(parsed, dict):
            print("[ERRO] answers deve ser um objeto JSON.", file=sys.stderr)
            return 1
        result = service.submit_grill_answers(
            args.ticket_id,
            {str(key): str(value) for key, value in parsed.items()},
            session=session,
        )
        return _print_grill_result(result, args.json)
    while True:
        answers: dict[str, str] = {}
        for question in session.questions:
            chosen = _explicit_cli_answer(question)
            if chosen:
                answers[question.id] = chosen
        if session.questions and not answers:
            print("[PENDENTE] Nenhuma resposta explicita. O Grill continua aberto.")
            return 2
        result = service.submit_grill_answers(args.ticket_id, answers, session=session)
        nxt = result.continued_session
        moved = nxt is not None and [item.id for item in nxt.questions] != [item.id for item in session.questions]
        if not moved:
            return _print_grill_result(result, args.json)
        session = nxt
        print("\nProxima rodada:")


def main() -> int:
    args = _build_parser().parse_args()
    if args.command == "complete":
        return complete_ticket(args.ticket_id, args.sha, args.evidence, args.project)
    service = build_default_demands_service(PROJECT_ROOT)

    if args.command == "guide":
        inp = DemandInput(
            project_id=args.project,
            priority=args.priority,
            title=args.title,
            problem_statement=args.problem,
            core_journey=args.journey,
            non_goals=args.non_goals,
            acceptance_criteria=args.criteria,
        )
        guidance = service.guide_demand(inp, force_heuristic=args.force_heuristic)
        if args.json:
            print(guidance.model_dump_json(indent=2))
        else:
            print(f"=== Orientações de Demanda (Motor: {guidance.engine_used} - Custo: ${guidance.cost_usd:.2f}) ===")
            print(f"Score de Prontidão: {guidance.readiness_score}/100 {'[PRONTO]' if guidance.is_ready else '[INCOMPLETO]'}")
            if guidance.missing_elements:
                print("\nPendências identificadas:")
                for m in guidance.missing_elements:
                    print(f"  - {m}")
            if guidance.suggestions:
                print("\nSugestões:")
                for s in guidance.suggestions:
                    print(f"  * {s}")
            if guidance.suggested_ticket:
                t = guidance.suggested_ticket
                print(f"\nTicket sugerido: [{t.id}] {t.title}")
                print(f"Tags: {', '.join(t.tags)}")
                print(f"Reachability: {t.reachability_contract}")
        return 0

    elif args.command == "create":
        inp = DemandInput(
            project_id=args.project,
            priority=args.priority,
            title=args.title,
            problem_statement=args.problem,
            core_journey=args.journey,
            non_goals=args.non_goals,
            acceptance_criteria=args.criteria,
        )
        guidance = service.guide_demand(inp, force_heuristic=args.force_heuristic)
        if args.json:
            print(guidance.model_dump_json(indent=2))
        else:
            print(f"=== Orientações de Demanda (Motor: {guidance.engine_used} - Custo: ${guidance.cost_usd:.2f}) ===")
            print(f"Score de Prontidão: {guidance.readiness_score}/100 {'[PRONTO]' if guidance.is_ready else '[INCOMPLETO]'}")
            if guidance.missing_elements:
                print("\nPendências identificadas:")
                for m in guidance.missing_elements:
                    print(f"  - {m}")
            if guidance.suggestions:
                print("\nSugestões:")
                for s in guidance.suggestions:
                    print(f"  * {s}")
            if guidance.suggested_ticket:
                t = guidance.suggested_ticket
                print(f"\nTicket sugerido: [{t.id}] {t.title}")
                print(f"Tags: {', '.join(t.tags)}")
                print(f"Reachability: {t.reachability_contract}")
        return 0

    elif args.command == "create":
        inp = DemandInput(
            project_id=args.project,
            priority=args.priority,
            title=args.title,
            problem_statement=args.problem,
            core_journey=args.journey,
            non_goals=args.non_goals,
            acceptance_criteria=args.criteria,
            horizon=PlanningHorizon(args.horizon),
            item_type=RoadmapItemType(args.type),
        )
        ticket = service.create_ticket_from_input(inp, force_heuristic=args.force_heuristic)
        if args.json:
            print(ticket.model_dump_json(indent=2))
        else:
            print(f"[OK] Ticket {ticket.id} criado com sucesso e incluído no backlog!")
            print(f"Título: {ticket.title}")
            print(f"Tags: {', '.join(ticket.tags)}")
            print(f"Status: {ticket.status.value}")
        return 0

    elif args.command == "list":
        tickets = service.list_tickets(
            project_id=args.project,
            status=DeliveryStatus(args.status) if args.status else None,
        )
        if args.json:
            print(json.dumps([t.model_dump(mode="json") for t in tickets], indent=2))
        else:
            print(f"Demandas do Usuário ({len(tickets)} encontradas):")
            for t in tickets:
                print(f"  [{t.id}] ({t.status.value}) {t.title} [Tags: {', '.join(t.tags)}]")
        return 0

    elif args.command == "show":
        ticket = service.get_ticket(args.ticket_id)
        if not ticket:
            print(f"[ERRO] Ticket {args.ticket_id} não encontrado.", file=sys.stderr)
            return 1
        if args.json:
            print(ticket.model_dump_json(indent=2))
        else:
            print(f"=== Ticket {ticket.id} ===")
            print(f"Título: {ticket.title}")
            print(f"Status: {ticket.status.value} | Horizonte: {ticket.horizon.value} | Tipo: {ticket.item_type.value}")
            print(f"Tags: {', '.join(ticket.tags)}")
            print(f"Problema: {ticket.problem_statement}")
            print("Non-Goals:")
            for ng in ticket.non_goals:
                print(f"  - {ng}")
            print("Critérios de Aceitação:")
            for ac in ticket.acceptance_criteria:
                print(f"  * {ac}")
            print(f"Reachability: {ticket.reachability_contract}")
        return 0

    elif args.command == "status":
        new_stat = DeliveryStatus(args.new_status)
        try:
            updated = service.update_ticket_status(args.ticket_id, new_stat, notes=args.notes)
            print(f"[OK] Ticket {updated.id} atualizado para status: {updated.status.value}")
            return 0
        except (KeyError, ValueError) as exc:  # ValueError: completed without delivery_evidence (USR-94)
            print(f"[ERRO] {exc}", file=sys.stderr)
            return 1

    elif args.command == "grill":
        return _run_grill_command(service, args)

    return 0


if __name__ == "__main__":
    sys.exit(main())
