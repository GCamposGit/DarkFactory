"""Demand Clarification Grill Engine.

Provides automated Q&A clarification between the user and the Dark Factory
prior to entering the PIV development loop.

Key capabilities:
1. ProjectDocScout: Reads repository documentation (MISSION.md, README.md, docs/)
   to educate the engine on existing architecture and inviolable boundaries.
2. DemandGrillEngine: Formulates 2 to 4 essential, surgical questions with
   pre-filled recommended alternatives and open write-in text ($0.00 cost guaranteed).
3. TicketRefiner: Applies answers into the UserTicket (problem, non-goals,
   acceptance criteria, reachability) and produces a transparent audit trail.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from core.demands.contracts_adapter import (
    GrillAlternative,
    GrillDecision,
    GrillPendingQuestion,
    GrillRecord,
    build_grill_record,
)
from core.demands.models import (
    GrillQuestion,
    GrillQuestionOption,
    GrillRefinementResult,
    GrillSession,
    UserTicket,
)
from core.demands.readiness import (
    MSG_PROBLEM_PLACEHOLDER,
    MSG_PROBLEM_SHORT,
    MSG_SUCCESS,
    ReadinessReport,
    evaluate_readiness,
    is_small_fix,
)
from core.demands.specifier import DemandSpecifier, _extract_json_object
from core.roadmap.models import utc_now

logger = logging.getLogger(__name__)

# Closed set of questions the owner may be asked (USR-375 S6). Anything else is technical:
# it is decided by the factory and recorded as an ADR in the run workspace.
OWNER_CATEGORIES: frozenset[str] = frozenset({"objective", "success", "business", "new_secret", "acceptance"})
MAX_OWNER_QUESTIONS = 3


def _owner_question(qid: str, category: str, text: str, reason: str, labels: list[str]) -> GrillQuestion:
    return GrillQuestion(
        id=qid,
        question=text,
        context_reason=reason,
        category=category,
        options=[
            GrillQuestionOption(id=f"{qid}_{i + 1}", label=lab, is_recommended=(i == 0))
            for i, lab in enumerate(labels)
        ],
        allow_custom_input=True,
    )


def filter_owner_questions(questions: list[GrillQuestion]) -> tuple[list[GrillQuestion], list[GrillQuestion]]:
    """Split into (all owner questions, technical questions decided by the factory).

    MAX_OWNER_QUESTIONS limits presentation per round; it never changes ownership
    or drops a material decision from the queue.
    """
    kept: list[GrillQuestion] = []
    dropped: list[GrillQuestion] = []
    for q in questions:
        if q.category not in OWNER_CATEGORIES:
            dropped.append(q)
            continue
        if q.options and not any(o.is_recommended for o in q.options):
            q.options[0].is_recommended = True
        kept.append(q)
    return kept, dropped


def _paginate_owner_questions(questions: list[GrillQuestion]) -> tuple[list[GrillQuestion], list[GrillQuestion]]:
    """Separate the active owner round from the preserved remainder of the queue."""
    return questions[:MAX_OWNER_QUESTIONS], questions[MAX_OWNER_QUESTIONS:]


def advance_grill_round(session: GrillSession, answers: dict[str, str]) -> GrillSession:
    """Merge explicit answers and open the next round only after this one is complete.

    A recommended option is context for the owner. It is never copied into the answer map.
    """
    known = {question.id for question in session.all_questions}
    merged = dict(session.answers)
    for question_id, raw in answers.items():
        text = str(raw).strip()
        if question_id in known and text:
            merged[question_id] = text

    resolved = list(session.resolved_questions)
    active = list(session.questions)
    queued = list(session.queued_questions)
    if not active and queued:
        active = queued[:MAX_OWNER_QUESTIONS]
        queued = queued[MAX_OWNER_QUESTIONS:]
    while active and queued and all(question.id in merged for question in active):
        resolved.extend(active)
        active = queued[:MAX_OWNER_QUESTIONS]
        queued = queued[MAX_OWNER_QUESTIONS:]
    finished = all(question.id in merged for question in (*resolved, *active, *queued))
    return session.model_copy(
        update={
            "resolved_questions": resolved,
            "questions": active,
            "queued_questions": queued,
            "answers": merged,
            "status": "answered" if finished else "pending",
        }
    )


def render_adr(dropped: list[GrillQuestion]) -> str:
    """Short ADR text for technical questions the factory decided on its own."""
    lines = ["# ADR (decisoes tecnicas da fabrica; origem=factory_decision)"]
    for q in dropped:
        rec = next((o.label for o in q.options if o.is_recommended), q.options[0].label if q.options else "padrao conservador")
        lines.append(f"- {q.question} -> {rec}")
    return "\n".join(lines)


class ProjectDocScout:
    """Fast, lightweight document scanner that educates the grill engine on project context."""

    def __init__(self, root_dir: Path | str | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir else Path.cwd()

    def scout_insights(self, limit: int = 5) -> list[str]:
        """Inspect key documentation files to synthesize foundational project insights."""
        insights: list[str] = []

        # 1. Inspect MISSION.md
        mission_file = self.root_dir / "MISSION.md"
        if mission_file.exists():
            try:
                text = mission_file.read_text(encoding="utf-8", errors="replace")
                for line in text.splitlines():
                    cleaned = line.strip(" -*#")
                    if cleaned and len(cleaned) > 20 and not cleaned.startswith("http"):
                        insights.append(f"Missão: {cleaned}")
                        break
            except Exception as exc:
                logger.debug(f"Error reading MISSION.md: {exc}")

        # 2. Inspect FACTORY_RULES.md / AGENTS.md
        rules_file = self.root_dir / "FACTORY_RULES.md"
        if not rules_file.exists():
            rules_file = self.root_dir / "AGENTS.md"
        if rules_file.exists():
            try:
                text = rules_file.read_text(encoding="utf-8", errors="replace")
                for line in text.splitlines():
                    cleaned = line.strip(" -*#")
                    if any(k in cleaned.lower() for k in ("headless", "validação", "reachability", "teste", "custo")):
                        insights.append(f"Regra de Arquitetura: {cleaned}")
                        if len(insights) >= 3:
                            break
            except Exception as exc:
                logger.debug(f"Error reading rules: {exc}")

        # 3. Inspect docs/ directory
        docs_dir = self.root_dir / "docs"
        if docs_dir.exists() and docs_dir.is_dir():
            try:
                for doc in sorted(docs_dir.glob("*.md"))[:3]:
                    name = doc.stem.replace("_", " ").title()
                    insights.append(f"Documento existente: {name} ({doc.name})")
            except Exception as exc:
                logger.debug(f"Error scanning docs: {exc}")

        if not insights:
            insights = [
                "Arquitetura: Separação estrita entre lógica headless e apresentação",
                "Validação: Toda funcionalidade deve possuir contrato determinístico de teste",
                "Operação: Prioridade para execução local com custo zero ($0.00)",
            ]

        return insights[:limit]


class DemandGrillEngine:
    """Generates clarifying questions and refines tickets through targeted user feedback."""

    def __init__(
        self,
        doc_scout: ProjectDocScout | None = None,
        specifier: DemandSpecifier | None = None,
    ) -> None:
        self.doc_scout = doc_scout or ProjectDocScout()
        self.specifier = specifier or DemandSpecifier()

    def start_grill(
        self,
        ticket: UserTicket,
        *,
        force_heuristic: bool = False,
        timeout: float | None = None,
    ) -> GrillSession:
        """Analyze ticket and documentation to formulate 2 to 4 essential clarifying questions."""
        doc_insights = self.doc_scout.scout_insights()

        if not force_heuristic:
            model = self.specifier.get_available_local_model()
            if model:
                try:
                    return self._generate_with_ollama(model, ticket, doc_insights, timeout=timeout)
                except Exception as exc:
                    logger.warning(f"Ollama grill generation failed ({exc}); falling back to heuristic grill.")

        return self._generate_heuristic(ticket, doc_insights)

    def _generate_heuristic(self, ticket: UserTicket, doc_insights: list[str]) -> GrillSession:
        """Deterministic owner-only questions (max 3), driven by what readiness finds missing."""
        report = evaluate_readiness(ticket.problem_statement, ticket.non_goals, ticket.acceptance_criteria)
        questions: list[GrillQuestion] = []
        if not report.is_clear and not is_small_fix(ticket.problem_statement):
            reasons = report.human_decision_reasons
            if any(r in (MSG_PROBLEM_SHORT, MSG_PROBLEM_PLACEHOLDER) for r in reasons):
                questions.append(_owner_question(
                    "q_objective", "objective",
                    f"Qual e o objetivo de '{ticket.title}' em uma frase, do ponto de vista de quem usa?",
                    "Sem objetivo claro a entrega pode resolver o problema errado.",
                    ["Entregar exatamente o descrito no titulo, no menor escopo util",
                     "Descrever o objetivo com minhas palavras"],
                ))
            if MSG_SUCCESS in reasons:
                questions.append(_owner_question(
                    "q_success", "success",
                    "Como saberemos que deu certo? Qual resultado concreto voce vai conferir?",
                    "O criterio de sucesso vira o teste de aceite da entrega.",
                    ["Eu abro o resultado e vejo os dados corretos na tela, sem erro",
                     "Um relatorio ou numero de referencia que eu informo bate com o resultado"],
                ))
            questions.append(_owner_question(
                "q_acceptance", "acceptance",
                "Quem aprova a entrega final?",
                "Define se a fabrica conclui sozinha ao passar nos testes ou espera voce.",
                ["auto: a fabrica conclui quando os testes de aceite passarem",
                 "owner: eu confirmo o resultado antes de concluir"],
            ))
        return GrillSession(
            ticket_id=ticket.id,
            project_id=ticket.project_id,
            status="pending",
            doc_insights=doc_insights,
            questions=questions[:MAX_OWNER_QUESTIONS],
            queued_questions=questions[MAX_OWNER_QUESTIONS:],
            engine_used="heuristic_script",
            created_at=utc_now(),
        )

    def _generate_with_ollama(
        self,
        model: str,
        ticket: UserTicket,
        doc_insights: list[str],
        timeout: float | None = None,
    ) -> GrillSession:
        """Query local Ollama to craft tailored clarifying questions based on doc context."""
        import urllib.request

        effective_timeout = timeout or self.specifier.timeout
        system_prompt = (
            "Você é o Arquiteto Líder da Dark Factory conduzindo uma sessão de Q&A rápida (Grill) "
            "com o originador da demanda para estressar escopo, non-goals e reachability. "
            "Formule no maximo 3 perguntas, SOMENTE ao dono do produto (objetivo, sucesso, negocio, segredo novo, aceite); nunca perguntas tecnicas. Cada pergunta DEVE conter de 2 a 3 opções "
            "prováveis (a melhor marcada com 'is_recommended': true). "
            "Responda APENAS em JSON estrito no formato:\n"
            "{\n"
            '  "questions": [\n'
            "    {\n"
            '      "id": "q_1",\n'
            '      "question": "...",\n'
            '      "context_reason": "...",\n'
            '      "category": "objective|success|business|new_secret|acceptance",\n'
            '      "options": [\n'
            '        {"id": "opt_1", "label": "...", "is_recommended": true, "description": "..."},\n'
            '        {"id": "opt_2", "label": "...", "is_recommended": false, "description": "..."}\n'
            "      ]\n"
            "    }\n"
            "  ]\n"
            "}"
        )

        user_content = (
            f"Demanda do usuário para refinar:\n"
            f"- Título: {ticket.title}\n"
            f"- Problema: {ticket.problem_statement}\n"
            f"- Non-goals atuais: {', '.join(ticket.non_goals)}\n"
            f"- Insights da documentação do projeto: {'; '.join(doc_insights)}\n"
        )

        payload = {
            "model": model,
            "prompt": user_content,
            "system": system_prompt,
            "stream": False,
            "format": "json",
            "keep_alive": self.specifier.keep_alive,
            "options": {"temperature": 0.3},
        }

        req = urllib.request.Request(
            f"{self.specifier.ollama_url}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            raw = data.get("response", "").strip()
            parsed = _extract_json_object(raw)

            questions: list[GrillQuestion] = []
            for item in parsed.get("questions", []):
                options = [
                    GrillQuestionOption(
                        id=opt.get("id", f"opt_{idx}"),
                        label=opt.get("label", ""),
                        is_recommended=bool(opt.get("is_recommended", False)),
                        description=opt.get("description"),
                    )
                    for idx, opt in enumerate(item.get("options", []))
                    if opt.get("label")
                ]
                if options:
                    questions.append(
                        GrillQuestion(
                            id=item.get("id", f"q_{len(questions)+1}"),
                            question=item.get("question", ""),
                            context_reason=item.get("context_reason", ""),
                            category=item.get("category", "technical"),
                            options=options,
                            allow_custom_input=True,
                        )
                    )

            questions, dropped = filter_owner_questions(questions)
            if dropped:
                logger.info("grill: %d technical question(s) dropped\n%s", len(dropped), render_adr(dropped))
            if not questions:
                return self._generate_heuristic(ticket, doc_insights)

            active_questions, queued_questions = _paginate_owner_questions(questions)
            return GrillSession(
                ticket_id=ticket.id,
                project_id=ticket.project_id,
                status="pending",
                doc_insights=doc_insights,
                questions=active_questions,
                queued_questions=queued_questions,
                engine_used=f"ollama:{model}",
                created_at=utc_now(),
            )

    def refine_ticket(
        self,
        ticket: UserTicket,
        answers: dict[str, str],
        session: GrillSession | None = None,
    ) -> GrillRefinementResult:
        """Apply clarified answers into ticket attributes and produce an updated UserTicket."""
        changes: list[str] = []
        applied_answers: dict[str, str] = {}

        # Only answers explicitly supplied by the owner can refine the ticket.
        allowed_ids = {q.id for q in session.all_questions} if session else None
        supplied = dict(session.answers) if session is not None else {}
        supplied.update(answers)
        effective_answers = {
            qid: answer for qid, answer in supplied.items()
            if (allowed_ids is None or qid in allowed_ids) and str(answer).strip()
        }

        # 1. Process scope / non-goals answers
        non_goals = list(ticket.non_goals)
        for q_id, answer in effective_answers.items():
            ans_clean = answer.strip()
            if not ans_clean:
                continue
            applied_answers[q_id] = ans_clean

            if "success" in q_id.lower() or "acceptance" in q_id.lower():
                crit = f"Sucesso/aceite acordado no Grill: {ans_clean}"
                if crit not in ticket.acceptance_criteria:
                    ticket.acceptance_criteria.append(crit)
                    changes.append(f"Criterio de sucesso refinado: {ans_clean}")
            elif "scope" in q_id.lower() or "non_goal" in q_id.lower():
                if ans_clean not in non_goals:
                    non_goals.append(ans_clean)
                    changes.append(f"Adicionado non-goal: {ans_clean}")
            elif "reachability" in q_id.lower() or "validation" in q_id.lower():
                # Append to acceptance criteria
                crit = f"Validação alinhada no Grill: {ans_clean}"
                if crit not in ticket.acceptance_criteria:
                    ticket.acceptance_criteria.append(crit)
                    changes.append(f"Critério de validação refinado: {ans_clean}")
            elif "resilience" in q_id.lower() or "failure" in q_id.lower():
                crit = f"Tolerância a falha acordada: {ans_clean}"
                if crit not in ticket.acceptance_criteria:
                    ticket.acceptance_criteria.append(crit)
                    changes.append(f"Comportamento de resiliência: {ans_clean}")
            else:
                changes.append(f"Esclarecimento registrado ({q_id}): {ans_clean}")

        # Ensure non-goals aren't empty
        if not non_goals:
            non_goals = ["Não modificar arquivos ou componentes fora do escopo desta demanda"]

        # If answers provided new details, enrich the problem statement
        refined_problem = ticket.problem_statement
        if applied_answers:
            refinements_text = "; ".join([f"{k}: {v}" for k, v in applied_answers.items()])
            if "Refinamentos acordados no Grill:" not in refined_problem:
                refined_problem = (
                    f"{refined_problem}\n\n[Refinamentos acordados no Grill]:\n"
                    + "\n".join([f"- {v}" for v in applied_answers.values()])
                ).strip()
                changes.append("Problem statement enriquecido com decisões do Grill")

        # Keep the ticket pending until every material item in the full queue has
        # an explicit response. Recommendations are context, never consent.
        answered_ids = set(session.answers if session else ()) | set(effective_answers)
        has_pending = bool(session and any(q.id not in answered_ids for q in session.all_questions))
        updated_tags = [t for t in ticket.tags if t != "grill-completed"]
        if has_pending:
            if "grill-pending" not in updated_tags:
                updated_tags.append("grill-pending")
        else:
            updated_tags = [t for t in updated_tags if t not in ("grill-pending", "needs-grill")]
            updated_tags.append("grill-completed")

        refined_ticket = ticket.model_copy(
            update={
                "problem_statement": refined_problem,
                "non_goals": non_goals,
                "acceptance_criteria": list(ticket.acceptance_criteria),
                "tags": updated_tags,
                "updated_at": utc_now(),
            }
        )

        return GrillRefinementResult(
            ticket_id=ticket.id,
            original_title=ticket.title,
            refined_ticket=refined_ticket,
            applied_answers=applied_answers,
            summary_of_changes=changes,
        )

    def evaluate_ambiguity(
        self,
        ticket: UserTicket,
        doc_insights: list[str] | None = None,
    ) -> tuple[bool, list[str]]:
        """Evaluate if demand has material ambiguities requiring human clarification (Scenario G1).

        Returns (is_clear, reasons).
        """
        report = evaluate_readiness(
            ticket.problem_statement, ticket.non_goals, ticket.acceptance_criteria
        )
        return report.is_clear, report.reasons

    def classify_readiness(self, ticket: UserTicket) -> ReadinessReport:
        """Canonical readiness classification (ready / documentary gap / human decision)."""
        return evaluate_readiness(
            ticket.problem_statement, ticket.non_goals, ticket.acceptance_criteria
        )

    def conduct_integrated_grill(
        self,
        ticket: UserTicket,
        *,
        force_heuristic: bool = False,
        timeout: float | None = None,
    ) -> tuple[GrillRecord, GrillSession | None]:
        """Conduct integrated Grill returning strict GrillRecord and optional pending GrillSession (Scenario G1).

        If demand is already clear, returns (GrillRecord(ready_for_spec=True), None) without redundant questions.
        If ambiguous, returns (GrillRecord(ready_for_spec=False), GrillSession) and suspends for human input.
        """
        doc_insights = self.doc_scout.scout_insights()
        is_clear, reasons = self.evaluate_ambiguity(ticket, doc_insights)

        if is_clear:
            logger.info(f"Demand {ticket.id} is unambiguous. Passing Grill without redundant questions (Scenario G1).")
            record = build_grill_record(
                ticket,
                doc_insights=doc_insights,
                ready_for_spec=True,
                readiness_justification="Demanda clara pelo contexto; requisitos, escopo e non-goals delimitados.",
            )
            return record, None

        logger.info(f"Demand {ticket.id} has material ambiguities: {reasons}. Initiating clarifying Grill questions.")
        session = self.start_grill(ticket, force_heuristic=force_heuristic, timeout=timeout)

        pending_questions: list[GrillPendingQuestion] = []
        candidate_decisions: list[GrillDecision] = []

        for q in session.all_questions:
            pending_questions.append(
                GrillPendingQuestion(
                    question_id=q.id,
                    question=q.question[:240],
                    impact=(q.context_reason or "Define escopo e validação")[:240],
                    depends_on_human=True,
                )
            )
            alternatives = [
                GrillAlternative(
                    alternative_id=opt.id,
                    label=opt.label[:240],
                    consequence=(opt.description or opt.label)[:240],
                )
                for opt in q.options
            ]
            extras = (
                (f"{q.id}_fallback", "Adotar padrão conservador da Dark Factory", "Mantém execução mínima segura"),
                (f"{q.id}_fallback_b", "Resposta explicita do owner", "Sem opcao predefinida; o owner responde por texto"),
            )
            for alt_id, label, consequence in extras:
                if len(alternatives) >= 2:
                    break
                alternatives.append(
                    GrillAlternative(alternative_id=alt_id, label=label, consequence=consequence)
                )
            candidate_decisions.append(
                GrillDecision(
                    decision_id=f"dec_{q.id}",
                    question=q.question[:240],
                    alternatives=alternatives,
                    selected_alternative_id=None,
                    response=None,
                    decision_source="pending_grill",
                    is_material=True,
                )
            )

        record = build_grill_record(
            ticket,
            doc_insights=doc_insights,
            decisions=candidate_decisions,
            pending_questions=pending_questions,
            ready_for_spec=False,
            readiness_justification=f"Demanda aguardando esclarecimento de {len(pending_questions)} questão(ões) pelo owner.",
        )
        return record, session

    def resolve_grill_answers(
        self,
        ticket: UserTicket,
        session: GrillSession,
        answers: dict[str, str],
        *,
        auto_accept_unanswered: bool = True,
    ) -> tuple[UserTicket, GrillRecord, GrillRefinementResult]:
        """Apply answers to session and produce refined ticket and completed GrillRecord."""
        if auto_accept_unanswered:
            logger.debug(
                "auto_accept_unanswered ignored for %s; a missing answer is not a decision",
                ticket.id,
            )
        session = advance_grill_round(session, answers)
        explicit_answers = dict(session.answers)
        refinement = self.refine_ticket(ticket, explicit_answers, session=session)
        effective_answers = dict(refinement.applied_answers)

        decisions: list[GrillDecision] = []
        pending_questions: list[GrillPendingQuestion] = []
        for q in session.all_questions:
            ans = effective_answers.get(q.id, "").strip()
            matched_opt = next((opt for opt in q.options if opt.id == ans or opt.label == ans), None)

            alternatives = [
                GrillAlternative(
                    alternative_id=opt.id,
                    label=opt.label[:240],
                    consequence=(opt.description or opt.label)[:240],
                )
                for opt in q.options
            ]
            extras = (
                (f"{q.id}_fallback", "Padrão conservador DarkFac", "Execução headless mínima"),
                (f"{q.id}_fallback_b", "Resposta explicita do owner", "Sem opcao predefinida; o owner responde por texto"),
            )
            for alt_id, label, consequence in extras:
                if len(alternatives) >= 2:
                    break
                alternatives.append(
                    GrillAlternative(alternative_id=alt_id, label=label, consequence=consequence)
                )

            answered = bool(ans)
            selected_id = matched_opt.id if matched_opt else None
            source = "human_response" if answered else "pending_grill"
            if not answered:
                pending_questions.append(
                    GrillPendingQuestion(
                        question_id=q.id,
                        question=q.question[:240],
                        impact=(q.context_reason or "Define escopo e validação")[:240],
                        depends_on_human=True,
                    )
                )

            decisions.append(
                GrillDecision(
                    decision_id=f"dec_{q.id}",
                    question=q.question[:240],
                    alternatives=alternatives,
                    selected_alternative_id=selected_id,
                    response=ans or None,
                    decision_source=source,
                    is_material=True,
                )
            )

        grill_record = build_grill_record(
            refinement.refined_ticket,
            doc_insights=session.doc_insights,
            decisions=decisions,
            pending_questions=pending_questions,
            ready_for_spec=not pending_questions,
            readiness_justification=(
                "Grill concluído com respostas explícitas para todas as decisões materiais."
                if not pending_questions else
                f"Grill aguardando resposta explícita para {len(pending_questions)} decisão(ões) material(is)."
            ),
        )
        if session.status != "answered":
            refinement = refinement.model_copy(update={"continued_session": session})
        return refinement.refined_ticket, grill_record, refinement


GrillService = DemandGrillEngine
