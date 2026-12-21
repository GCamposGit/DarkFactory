"""Grill helpers that survived the cloud line, plus the USR-446 owner-answer rule.

The cloud ``run_grill`` handler was removed. Material decisions now live in
``core.demands.grill``: a round shows at most three questions, the rest stay
queued, and silence never selects the recommended option.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from core.demands.grill import (
    DemandGrillEngine,
    advance_grill_round,
    filter_owner_questions,
    render_adr,
)
from core.demands.integrated_service import IntegratedIntakeService
from core.demands.models import GrillQuestion, GrillQuestionOption, GrillSession, UserTicket
from core.demands.service import DemandsService
from core.demands.store import DemandsStore
from core.line import stage_grill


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
    assert "origem=factory_decision" in render_adr(dropped)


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
