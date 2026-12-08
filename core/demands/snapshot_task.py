"""Safe periodic entry point for the daily queue snapshot (USR-591).

A long-lived host process calls :func:`tick` as often as it likes. ``scripts.snapshot_queue`` already
skips the rest of the day after a success; this module adds the host guarantees: never raise, one
structured log line, at most one alert per day and a backoff after an error.
"""

from __future__ import annotations

import importlib
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Optional

from core.notifications.service import redact_secrets
from core.paths import state_root

logger = logging.getLogger("darkfac.snapshot_queue")

BACKOFF_S = 3600.0
STATE_NAME = "queue_snapshot_task.json"
# In-process copy, so backoff and alert dedupe survive an unwritable state directory.
_memory: dict[str, Any] = {}


def _load_state() -> dict[str, Any]:
    try:
        stored = json.loads((state_root() / STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    return {**(stored if isinstance(stored, dict) else {}), **_memory}


def _save_state(**changes: Any) -> None:
    state = {**_load_state(), **changes}
    _memory.update(changes)
    try:
        path = state_root() / STATE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
    except OSError as exc:
        logger.warning("snapshot task state not written: %s", exc)


def _alert_once(day: str, message: str, notify: Optional[Callable[[str, str], None]]) -> None:
    if _load_state().get("alert_day") == day:
        return
    try:
        if notify is None:
            from core.infra.backup_cron import _notify_failure as notify
        notify("Falha no snapshot diario da fila", message)
        _save_state(alert_day=day)
    except Exception as exc:  # noqa: BLE001 - alerting must not take the host down
        logger.error("snapshot alert not sent: %s", exc.__class__.__name__)


def tick(
    repo_root: Path | None = None,
    *,
    notify: Optional[Callable[[str, str], None]] = None,
    now: Optional[float] = None,
) -> Any:
    """Run the daily snapshot if due. Returns its ``SnapshotResult``, or ``None`` (backoff or crash)."""
    moment = time.time() if now is None else now
    day = datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%d")
    try:
        if moment < float(_load_state().get("retry_after") or 0):
            return None
        snapshot = importlib.import_module("scripts.snapshot_queue")
        result = snapshot.run_snapshot(repo_root or snapshot.REPO_ROOT, today=day)
        action, message = result.action, redact_secrets(result.message)
        commit, pr_url, stale_since = result.commit, result.pr_url, result.stale_since
    except Exception as exc:  # noqa: BLE001 - the host process must keep running
        result, commit, pr_url, stale_since = None, None, None, None
        action, message = "error", redact_secrets(f"{exc.__class__.__name__}: {exc}")
    level = logging.ERROR if action == "error" else logging.DEBUG if action == "skipped" else logging.INFO
    logger.log(
        level, "queue_snapshot %s",
        json.dumps({"action": action, "message": message, "commit": commit, "pr": pr_url}),
    )
    if action == "error":
        _save_state(retry_after=moment + BACKOFF_S)
        _alert_once(day, f"{message}\n{pr_url or ''}".strip(), notify)
    elif stale_since:
        _alert_once(day, f"PR de snapshot aberto desde {stale_since} ainda nao entrou no main: {pr_url}", notify)
    return result
