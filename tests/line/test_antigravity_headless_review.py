"""USR-582 T2: headless review skips Antigravity until the CLI can wait for a verdict."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from core.line.routing import RoutingConfig, StageRoute, pick


_CAPS = ["harness:claude", "harness:codex", "harness:grok", "harness:antigravity"]


def _config() -> RoutingConfig:
    return RoutingConfig(
        stages={
            "development": StageRoute(cascade=[("claude", "sonnet"), ("codex", None)]),
            "review": StageRoute(cascade="other_family_than_development"),
        }
    )


def _pick(tmp_path: Path, **kwargs: object) -> object:
    kwargs.setdefault("config", _config())
    kwargs.setdefault("cooldown_path", tmp_path / "cooldowns.json")
    kwargs.setdefault("openrouter_balance_lookup", lambda: 0.0)
    kwargs.setdefault(
        "quota_lookup",
        lambda provider: 90.0 if provider == "google" else 40.0,
    )
    return pick("review", _CAPS, implementing_harness="codex", **kwargs)  # type: ignore[arg-type]


def test_headless_review_elects_the_next_family_and_records_the_reason(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="core.line.routing"):
        choice = _pick(tmp_path, execution_context="headless")

    assert choice == ("claude", None)
    assert any(
        "antigravity_headless_review_unsupported" in record.getMessage() for record in caplog.records
    )


def test_interactive_review_still_elects_antigravity_by_headroom(tmp_path: Path) -> None:
    assert _pick(tmp_path, execution_context="interactive") == ("antigravity", None)


def test_headless_review_keeps_antigravity_when_polling_is_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "core.line.agent_cli.antigravity_verdict_wait", lambda _executable=None: "poll",
    )
    assert _pick(tmp_path, execution_context="headless") == ("antigravity", None)


def test_interactive_operating_antigravity_remains_the_development_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """USR-109 / USR-433: headless-review exclusion does not change the operating harness."""
    monkeypatch.setenv("DARKFAC_OPERATING_HARNESS", "antigravity")
    choice = pick(
        "development",
        _CAPS,
        config=_config(),
        cooldown_path=tmp_path / "cooldowns.json",
        quota_lookup=lambda _provider: 30.0,
        openrouter_balance_lookup=lambda: 0.0,
        execution_context="interactive",
        operating_harness="antigravity",
        complexity="high",
    )
    assert choice is not None and choice[0] == "antigravity"
