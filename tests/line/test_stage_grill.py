"""Grill helpers that survived the cloud line, plus the USR-446 owner-answer rule.

The cloud ``run_grill`` handler was removed. Material decisions now live in
``core.demands.grill``: a round shows at most three questions, the rest stay
queued, and silence never selects the recommended option.
"""

from __future__ import annotations

import io
import json
import urllib.request
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.demands.grill import (
    DemandGrillEngine,
    advance_grill_round,
    filter_owner_questions,
)
from core.demands.integrated_service import IntegratedIntakeService
from core.demands.models import GrillQuestion, GrillQuestionOption, GrillSession, UserTicket
from core.demands.service import DemandsService
from core.demands.store import DemandsStore
from core.line import stage_grill, ticket_engine, workspace
from core.workflow.contracts import DecisionType, GrillDecision


def _option(question_id: str, label: str, recommended: bool = False) -> GrillQuestionOption:
    return GrillQuestionOption(id=f"{question_id}_{label}", label=label, is_recommended=recommended)


def _question(question_id: str, category: str = "business", with_options: bool = True) -> GrillQuestion:
    options = [_option(question_id, "sim", True), _option(question_id, "nao")] if with_options else []
    return GrillQuestion(
        id=question_id,
        question=f"Decisao {question_id}?",
        category=category,
        options=options,
    )


def _ticket() -> UserTicket:
    return UserTicket(
        id="USR-446",
        title="Painel de vendas do mes",
        problem_statement="Quero um painel",
        non_goals=["nao mexer no billing"],
        tags=["user-demand", "needs-grill"],
    )


def _session(count: int = 5) -> GrillSession:
    questions = [_question(f"q{index}") for index in range(1, count + 1)]
    active, queued = questions[:3], questions[3:]
    return GrillSession(ticket_id="USR-446", questions=active, queued_questions=queued)


def test_render_prompt_unescapes_braces_and_keeps_values_literal():
    rendered = stage_grill.render_prompt('{demand} -> {{"a":{{"b":1}}}} {unknown}', demand="x {grill} {{y}}")
    assert rendered == 'x {grill} {{y}} -> {"a":{"b":1}} {unknown}'


def test_shipped_prompts_render_valid_json_examples():
    for name in ("grill.md", "planning.md"):
        rendered = stage_grill.render_prompt(
            stage_grill.load_prompt(name), demand="d", grill="g", commands="c", lessons="l"
        )
        assert "{{" not in rendered and "}}" not in rendered
        example = rendered.split("```json", 1)[1].split("```", 1)[0]
        json.loads(example)


def test_planning_prompt_forbids_red_only_tickets():
    rendered = stage_grill.render_prompt(
        stage_grill.load_prompt("planning.md"), demand="d", grill="g", commands="c", lessons="l"
    )
    assert "Todo ticket termina verde" in rendered
    assert "nunca crie um ticket" in rendered.lower() and "red" in rendered
    assert "UM mesmo ticket" in rendered


def test_question_cap_keeps_material_decisions_and_drops_technical_ones():
    questions = [_question(f"q{index}") for index in range(1, 6)]
    questions.append(_question("tech", category="architecture"))
    questions.append(_question("secret", category="new_secret", with_options=False))
    kept, dropped = filter_owner_questions(questions)
    assert [item.id for item in kept] == ["q1", "q2", "q3", "q4", "q5", "secret"]
    assert [item.id for item in dropped] == ["tech"]
    assert dropped[0].decision_type is DecisionType.REVERSIBLE_TECHNICAL


@pytest.mark.parametrize(
    ("question", "category", "label", "expected"),
    [
        ("Por que mudar?", "Objective", "reversible_technical", "objective"),
        ("Como medir?", "success", "empirical_uncertainty", "success"),
        ("Qual a regra de negócio do desconto?", "technical", "empirical_uncertainty", "business"),
        ("Qual API key usar?", "technical", "reversible_technical", "new_secret"),
        ("Quem aprova a entrega?", "validation", "reversible_technical", "acceptance"),
        ("Quais perfis podem ver?", "permissions", "owner_choice", "business"),
    ],
)
def test_owner_question_stays_with_the_owner_whatever_the_model_labels(question, category, label, expected):
    item = GrillQuestion(id="q_1", question=question, category=category, decision_type=DecisionType(label))
    kept, dropped = filter_owner_questions([item])
    assert dropped == []
    assert (kept[0].category, kept[0].decision_type) == (expected, DecisionType.OWNER_CHOICE)


def _model_item(text: str, category: str, kind: str, options: int = 2) -> dict[str, object]:
    labels = [{"id": "a b", "label": f"{text} {n}", "is_recommended": n == 0} for n in range(options)]
    return {"id": "q 1", "question": text, "category": category, "decision_type": kind, "options": labels}


def _model_service(tmp_path, monkeypatch, items):
    """Service whose local model always returns ``items`` (every id repeated on purpose)."""
    body = json.dumps({"response": json.dumps({"questions": items})}).encode("utf-8")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: io.BytesIO(body))
    store = DemandsStore(tmp_path / "demands.json")
    store.save_ticket(_ticket())
    service = DemandsService(store=store)
    monkeypatch.setattr(service.specifier, "get_available_local_model", lambda: "fake")
    return service, store


def test_model_grill_records_every_type_and_reaches_the_planning_artifact(tmp_path, monkeypatch):
    service, store = _model_service(tmp_path, monkeypatch, [
        _model_item("Qual a meta?", "success", "owner_choice"),
        _model_item("Qual o limite mensal?", "business", "owner_choice"),
        _model_item("Qual conta usar?", "new_secret", "owner_choice", options=0),
        _model_item("Qual o limite da API do fornecedor?", "technical", "researchable_fact"),
        _model_item("Qual biblioteca?", "technical", "reversible_technical"),
        _model_item("Qual prompt acerta mais?", "technical", "empirical_uncertainty"),
    ])
    session = service.start_grill_session("USR-446")
    assert [q.id for q in session.questions] == ["q_success", "q_business", "q_new_secret"]

    # Persisted before any answer, and an uncertainty has no chosen side.
    saved = {d.decision_type: d for d in store.get_ticket("USR-446").grill_decisions}
    assert set(saved) == set(DecisionType) - {DecisionType.OWNER_CHOICE}
    assert saved[DecisionType.REVERSIBLE_TECHNICAL].is_answered()
    assert not saved[DecisionType.EMPIRICAL_UNCERTAINTY].is_answered()
    assert not saved[DecisionType.RESEARCHABLE_FACT].is_answered()

    # Reopening resumes the pending round without the confirmed answer.
    service.submit_grill_answers("USR-446", {"q_success": "vender 10"}, session=session)
    resumed = service.start_grill_session("USR-446")
    assert [q.id for q in resumed.questions] == ["q_business", "q_new_secret"]

    # A client session that lost a question cannot close the grill.
    trimmed = resumed.model_copy(update={"questions": resumed.questions[:1], "resolved_questions": [], "answers": {}})
    partial = service.submit_grill_answers("USR-446", {"q_business": "100"}, session=trimmed)
    assert partial.status == "waiting_human"
    assert [q.id for q in partial.next_session.questions] == ["q_new_secret"]
    done = service.submit_grill_answers("USR-446", {"q_new_secret": "conta X"}, session=partial.next_session)
    assert done.ready_for_spec is True

    ws = workspace.RunWorkspace(
        project_id="darkfac", run_id="USR-446", branch="b", base_sha="0" * 40, path=tmp_path / "ws"
    )
    ticket_engine.write_grill(ws, store.get_ticket("USR-446"))
    text = (workspace.context_dir(ws) / "GRILL.md").read_text(encoding="utf-8")
    owner, rest = text.split("### Fatos pesquisaveis")
    fact, rest = rest.split("### Decisoes tecnicas reversiveis")
    technical, empirical = rest.split("### Incertezas empiricas")
    assert "Decisao: vender 10" in owner and "Decisao: conta X" in owner
    assert "Evidencia: USR-446/grill/q_success" in owner and "Origem: human_response" in owner
    assert "PENDENTE: pesquisar" in fact
    assert "Decisao: Qual biblioteca? 0" in technical and "Origem: factory_decision:ollama:fake" in technical
    assert "Validade:" in technical
    assert "Decisao: PENDENTE A EXPERIMENTAR" in empirical and "Alternativas: " in empirical

    # The model asks the same things again after the grill: nothing confirmed comes back.
    again = service.start_grill_session("USR-446")
    asked = {q.question for q in again.all_questions}
    assert not asked & {"Qual a meta?", "Qual o limite mensal?", "Qual conta usar?"}
    assert "q_success" not in {q.id for q in again.all_questions}
    assert len(store.get_ticket("USR-446").grill_decisions) == 6


def test_decision_contract_reads_old_records_and_requires_evidence_for_open_types():
    old = {
        "decision_id": "dec_1", "question": "Q?", "decision_source": "human_response", "response": "sim",
        "alternatives": [{"alternative_id": i, "label": i, "consequence": i} for i in ("a", "b")],
    }
    assert GrillDecision.model_validate(old).decision_type is DecisionType.OWNER_CHOICE
    assert UserTicket.model_validate({"id": "USR-1", "title": "Antigo"}).grill_decisions == []
    assert GrillSession.model_validate({"ticket_id": "USR-1"}).factory_decisions == []
    for kind in ("empirical_uncertainty", "researchable_fact"):
        with pytest.raises(ValidationError, match="requires evidence"):
            GrillDecision.model_validate({**old, "decision_type": kind})
        settled = GrillDecision.model_validate({**old, "decision_type": kind, "evidence_refs": ["exp:1"]})
        assert settled.is_answered()


def test_silence_does_not_select_the_recommended_option(tmp_path):
    store = DemandsStore(tmp_path / "demands.json")
    store.save_ticket(_ticket())
    service = DemandsService(store=store, grill_engine=DemandGrillEngine())
    session = GrillSession(ticket_id="USR-446", questions=[_question("q_success", category="success")])
    result = service.submit_grill_answers("USR-446", {}, session=session)
    assert result.applied_answers == {}
    assert "grill-pending" in result.refined_ticket.tags
    assert "grill-completed" not in result.refined_ticket.tags
    assert all("sim" not in item for item in result.refined_ticket.acceptance_criteria)
    assert result.continued_session is not None
    assert [item.id for item in result.continued_session.questions] == ["q_success"]


def test_answered_round_promotes_the_queued_material_decisions(tmp_path):
    store = DemandsStore(tmp_path / "demands.json")
    store.save_ticket(_ticket())
    service = DemandsService(store=store, grill_engine=DemandGrillEngine())
    first = service.submit_grill_answers(
        "USR-446",
        {"q1": "sim", "q2": "nao", "q3": "sim"},
        session=_session(),
    )
    assert "grill-pending" in first.refined_ticket.tags
    assert first.continued_session is not None
    assert [item.id for item in first.continued_session.questions] == ["q4", "q5"]

    second = service.submit_grill_answers("USR-446", {"q4": "nao", "q5": "sim"})
    assert "grill-completed" in second.refined_ticket.tags
    assert "grill-pending" not in second.refined_ticket.tags
    assert second.continued_session is None
    saved = store.get_ticket("USR-446")
    assert saved is not None and "grill-completed" in saved.tags


def test_one_shot_answers_for_the_whole_queue_finish_the_grill():
    session = advance_grill_round(
        _session(),
        {"q1": "sim", "q2": "nao", "q3": "sim", "q4": "nao", "q5": "sim"},
    )
    assert session.status == "answered"
    assert session.queued_questions == []


def test_auto_accept_and_timeout_do_not_resume_before_every_answer(tmp_path):
    store = DemandsStore(tmp_path / "demands.json")
    store.save_ticket(_ticket())
    facade = IntegratedIntakeService(store=store, grill_engine=DemandGrillEngine())
    runtime = SimpleNamespace(calls=[], get_run=lambda run_id: {"run_id": run_id})
    runtime.transition_run = lambda **kwargs: runtime.calls.append(kwargs)

    waiting = facade.submit_grill_answers(
        "USR-446",
        {"q1": "sim"},
        _session(),
        runtime=runtime,
        auto_accept_unanswered=True,
    )
    assert waiting["status"] == "waiting_human"
    assert waiting["grill_record"] is not None and waiting["grill_record"].ready_for_spec is False
    assert runtime.calls == []
    assert waiting["grill_session"] is not None
    assert [item.id for item in waiting["grill_session"].questions] == ["q1", "q2", "q3"]

    done = facade.submit_grill_answers(
        "USR-446",
        {"q1": "sim", "q2": "nao", "q3": "sim", "q4": "nao", "q5": "sim"},
        _session(),
        runtime=runtime,
        auto_accept_unanswered=True,
    )
    assert done["status"] == "ready_for_spec"
    assert done["grill_session"] is None
    assert runtime.calls and runtime.calls[0]["target_state"] == "planning_high"
    assert "sim" not in json.dumps(runtime.calls)


def test_cli_auto_accept_refuses_to_invent_answers():
    from core.demands.cli import _run_grill_command

    code = _run_grill_command(
        None,
        SimpleNamespace(auto_accept=True, answers=None, force_heuristic=True, json=False, ticket_id="USR-446"),
    )
    assert code == 2
