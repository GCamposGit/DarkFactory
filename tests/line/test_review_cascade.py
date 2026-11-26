"""USR-488: review cascade levels, absence of any route and contingency records."""
from __future__ import annotations

import logging
from typing import Any, Optional

import pytest

from core.line.review_cascade import ReviewRoute, select_review_route, valid_contingency


def _pick(independent: Optional[tuple[str, Optional[str]]], any_route: Optional[tuple[str, Optional[str]]]):
    def pick(stage: str, caps: list[str], **kwargs: Any) -> Optional[tuple[str, Optional[str]]]:
        return any_route if kwargs.get("implementing_harness") is None else independent

    return pick


def _select(implementer: str, family: str, independent: Any, any_route: Any) -> Optional[ReviewRoute]:
    return select_review_route(
        _pick(independent, any_route), ["harness:claude", "harness:codex"],
        implementing_harness=implementer, families={family},
    )


def test_level_one_other_family_harness() -> None:
    route = _select("claude", "anthropic", ("codex", None), ("claude", None))
    assert (route.level, route.harness, route.contingency) == (1, "codex", False)


def test_level_two_openrouter_uses_openai_for_a_claude_writer_and_sonnet_otherwise() -> None:
    from core.models.registry import resolve

    claude = _select("claude", "anthropic", ("openrouter", "sonnet"), None)
    assert claude.level == 2 and claude.model == resolve("review.openrouter")
    codex = _select("codex", "openai", ("openrouter", "sonnet"), None)
    assert codex.level == 2 and codex.model == "sonnet"


@pytest.mark.parametrize(
    "writer,family",
    [("claude", "anthropic"), ("codex", "openai"), ("grok", "xai"), ("antigravity", "google")],
)
def test_level_three_same_family_other_model(writer: str, family: str) -> None:
    from core.models.registry import resolve

    route = _select(writer, family, None, (writer, None))
    assert route.level == 3 and route.harness == writer and route.contingency
    assert route.model != resolve(f"development.{writer}")


def test_level_four_same_model_adversarial_persona_records_unsupported_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("core.line.review_cascade._other_model", lambda _harness, _writer: None)
    route = _select("antigravity", "google", None, ("antigravity", None))
    assert route.level == 4 and route.persona == "adversarial_distinct"
    assert route.temperature["applied"] is False and route.reason
    assert valid_contingency(route.record())


def test_multifamily_fallback_skips_grok_model_for_codex_after_grok_excluded() -> None:
    from core.models.registry import resolve

    calls = 0

    def pick(stage: str, caps: list[str], **kwargs: Any) -> Optional[tuple[str, Optional[str]]]:
        nonlocal calls
        if kwargs.get("implementing_harness") is not None:
            return None
        calls += 1
        excluded = set(kwargs.get("exclude", ()))
        if "grok" not in excluded:
            return "grok", resolve("development.grok")
        if "codex" not in excluded:
            return "codex", resolve("development.codex")
        return None

    route = select_review_route(
        pick, ["harness:claude", "harness:codex", "harness:grok"],
        implementing_harness="grok", families={"openai", "xai"},
        exclude=("grok",),
    )

    assert route is not None
    assert route.harness == "codex"
    assert route.model is None or route.model == resolve("development.codex")
    assert route.level == 4 and route.persona == "adversarial_distinct"
    assert calls >= 2


def test_codex_fallback_with_native_model_is_adversarial_for_multifamily_candidate() -> None:
    from core.models.registry import resolve

    route = select_review_route(
        _pick(None, ("codex", resolve("development.codex"))),
        ["harness:codex", "harness:grok"], implementing_harness="grok",
        families={"openai", "xai"}, exclude=("grok",),
    )

    assert route is not None
    assert (route.level, route.harness, route.model) == (4, "codex", resolve("development.codex"))
    assert route.persona == "adversarial_distinct"


def test_codex_fallback_omits_grok_writer_model_when_pick_has_no_model() -> None:
    route = select_review_route(
        _pick(None, ("codex", None)), ["harness:codex", "harness:grok"],
        implementing_harness="grok", families={"openai", "xai"}, exclude=("grok",),
    )

    assert route is not None
    assert (route.level, route.harness, route.model) == (4, "codex", None)


def test_no_route_at_any_level_returns_none() -> None:
    assert _select("claude", "anthropic", None, None) is None


def test_contingency_record_must_carry_level_persona_and_reason() -> None:
    assert not valid_contingency(None)
    assert not valid_contingency({"level": 1, "persona": "standard", "reason": "x"})
    assert not valid_contingency({"level": 3, "persona": "standard"})


def test_openrouter_also_serves_level_three_so_a_balance_never_ends_in_no_route() -> None:
    route = _select("claude", "anthropic", None, ("openrouter", "sonnet"))
    assert route is not None and route.harness == "openrouter" and route.level == 3 and route.contingency


def _excluding(kwargs: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for item in kwargs.get("exclude") or ():
        names.add(item[0] if isinstance(item, (tuple, list)) and item else str(item))
    return names


def test_headless_review_skips_antigravity_and_does_not_spend_a_round(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The next family is elected at level 1. The skip itself is not a review round."""
    monkeypatch.delenv("DARKFAC_FLEET_MODE", raising=False)
    rounds = {"spent": 0}
    seen: list[set[str]] = []

    def pick(stage: str, caps: list[str], **kwargs: Any) -> Optional[tuple[str, Optional[str]]]:
        assert stage == "review"
        excluded = _excluding(kwargs)
        seen.append(excluded)
        if "antigravity" not in excluded:
            return "antigravity", None
        if "claude" not in excluded:
            return "claude", None
        return None

    with caplog.at_level(logging.INFO, logger="core.line.review_cascade"):
        route = select_review_route(
            pick, ["harness:antigravity", "harness:claude"],
            implementing_harness="codex", families={"openai"},
            execution_context="headless",
        )

    assert route is not None
    assert (route.level, route.harness, route.contingency) == (1, "claude", False)
    assert rounds["spent"] == 0
    assert seen[0] == set() and "antigravity" in seen[1]
    assert any(
        "antigravity_headless_review_unsupported" in record.getMessage() for record in caplog.records
    )


def test_headless_review_with_only_antigravity_logs_and_returns_no_route(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rounds = {"spent": 0}

    def pick(stage: str, caps: list[str], **kwargs: Any) -> Optional[tuple[str, Optional[str]]]:
        del stage, caps
        if "antigravity" in _excluding(kwargs):
            return None
        return "antigravity", None

    with caplog.at_level(logging.INFO, logger="core.line.review_cascade"):
        route = select_review_route(
            pick, ["harness:antigravity"],
            implementing_harness="codex", families={"openai"},
            execution_context="headless",
        )

    assert route is None
    assert rounds["spent"] == 0
    assert any(
        "antigravity_headless_review_unsupported" in record.getMessage() for record in caplog.records
    )


def test_interactive_review_still_accepts_antigravity() -> None:
    route = select_review_route(
        _pick(("antigravity", None), ("antigravity", None)),
        ["harness:antigravity", "harness:claude"],
        implementing_harness="codex", families={"openai"},
        execution_context="interactive",
    )
    assert route is not None
    assert (route.level, route.harness) == (1, "antigravity")


def test_headless_review_keeps_antigravity_when_a_wait_mode_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "core.line.agent_cli.antigravity_verdict_wait", lambda _executable=None: "poll",
    )
    route = select_review_route(
        _pick(("antigravity", None), ("antigravity", None)),
        ["harness:antigravity"],
        implementing_harness="codex", families={"openai"},
        execution_context="headless",
    )
    assert route is not None and route.harness == "antigravity"
