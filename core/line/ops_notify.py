"""Best-effort owner notification over Telegram for operational scripts (deploy, disk guard).

Sends to the ops chat first, then the owner chat; every failure mode (no chat configured,
Telegram unreachable) returns False instead of raising.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

logger = logging.getLogger(__name__)


def notify_human(message: str, notifier: Optional[Callable[[str], bool]] = None) -> bool:
    """Send `message` to the owner's ops chat. Defaults to the Telegram gateway."""
    if notifier is not None:
        try:
            return notifier(message)
        except Exception as exc:
            logger.warning("Custom notifier failed: %s", exc)
            return False
    try:
        from core.integrations.telegram import TelegramGateway

        config = _load_notify_config()
        if config is None:
            logger.warning("No Telegram chat configured for ops notification: %s", message)
            return False
        gateway = TelegramGateway(config)
        return gateway.send_message(config.authorized_chat_ids[0], message)
    except Exception as exc:
        logger.warning("Failed to notify human via Telegram: %s", exc)
        return False


def _load_notify_config():  # type: ignore[no-untyped-def]
    """First Telegram config (ops, then owner) that has a chat to write to.

    A host that only has the OWNER bot env (TELEGRAM_OWNER_BOT_TOKEN/_AUTHORIZED_*) still
    reaches the owner: an ops-only lookup would find no chat and drop the message.
    """
    from core.integrations.telegram import load_telegram_config

    for role in ("ops", "owner"):
        try:
            config = load_telegram_config(role=role)
        except Exception as exc:
            logger.debug("Telegram config for role %s unavailable: %s", role, exc)
            continue
        if config.authorized_chat_ids:
            return config
    return None
