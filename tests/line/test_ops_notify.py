"""Tests for core.line.ops_notify (best-effort Telegram notification)."""

from __future__ import annotations

from core.line import ops_notify


def test_notify_human_without_telegram_config_returns_false(monkeypatch):
    # Force an unconfigured Telegram gateway (no chat ids) regardless of any
    # local .env on the machine running the suite, so this never dials out.
    from core.integrations.telegram import TelegramConfig

    monkeypatch.setattr(
        "core.integrations.telegram.load_telegram_config",
        lambda *args, **kwargs: TelegramConfig(),
    )
    result = ops_notify.notify_human("test message")
    assert result is False
