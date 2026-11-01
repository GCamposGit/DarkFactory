"""Shared helpers of the grill/planning stages (prompts, read-only agent calls, Telegram sender).

The cloud `run_grill` handler, its pending-question state and the Telegram resend were retired with
the cloud execution path; the fleet grills through the owner intake (Gate G1) and
`core.demands.grill`. What remains here is what `stage_planning.run_planning` and the notification
code still import. Material owner decisions stay pending until an explicit answer; that rule lives
in `core.demands.grill`, not in this helper module.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional


from core.line import workspace
from core.line import diagnostics
from core.line.agent_cli import AgentRequest, AgentResult, run_agent
from core.line.routing import RoutingConfig, harness_cli_pin, pick, record_result
from core.projects.models import ProjectDescriptor
from core.workflow.control_contracts import StageResult

logger = logging.getLogger(__name__)

STAGE = "grill"

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
GRILL_FILE = "GRILL.md"


TelegramSender = Callable[[str, list[list[dict[str, str]]]], bool]


# --------------------------------------------------------------------------
# Agent-facing contracts
# --------------------------------------------------------------------------










# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _job_key(run_id: str) -> str:
    return f"{run_id}:grill"






def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


_PROMPT_TOKEN = re.compile(r"\{\{|\}\}|\{(\w+)\}")


def render_prompt(template: str, **values: str) -> str:
    """Fill `{name}` placeholders and unescape `{{`/`}}` in a single pass.

    Single pass so braces inside substituted values (e.g. JSON in a demand)
    are never re-interpreted; unknown `{name}` tokens are left untouched.
    """

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token == "{{":
            return "{"
        if token == "}}":
            return "}"
        name = match.group(1)
        return values[name] if name in values else token

    return _PROMPT_TOKEN.sub(_replace, template)


def read_lessons(repo_path: Path, max_lines: int = 20) -> str:
    """Last `max_lines` of `.darkfac/LESSONS.md` in the target repo, or ''."""
    lessons_file = repo_path / ".darkfac" / "LESSONS.md"
    if not lessons_file.is_file():
        return ""
    try:
        text = lessons_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = text.splitlines()
    return "\n".join(lines[-max_lines:])


def extract_json_object(text: str, expected_keys: Iterable[str] = ()) -> str:
    """The first top-level JSON object embedded in an agent reply.

    Tolerates code fences, leading/trailing prose, several objects and stray braces in the prose:
    every `{` is tried with `JSONDecoder.raw_decode`, nested objects of an already decoded one are
    skipped, and the first decoded object carrying one of `expected_keys` wins (the first decodable
    object when none does). Raises `ValueError` when nothing decodes.
    """
    source = (text or "").strip()
    decoder = json.JSONDecoder()
    wanted = set(expected_keys)
    first: Optional[str] = None
    index = source.find("{")
    while index != -1:
        try:
            value, end = decoder.raw_decode(source, index)
        except ValueError:
            index = source.find("{", index + 1)
            continue
        if isinstance(value, dict):
            candidate = source[index:end]
            if not wanted or wanted & set(value):
                return candidate
            if first is None:
                first = candidate
        index = source.find("{", end)
    if first is not None:
        return first
    raise ValueError("no JSON object found in agent output")








# Agent failures that only a human/ops action can fix (log a harness in, set a
# token). Retrying immediately would just burn iterations, so the retry carries
# a `not_before=<iso>` token that also bounds the wait by
# the run's wall clock instead of the same-stage count cap.
_WAIT_FOR_AUTH_KINDS = frozenset({"no_authenticated_harness", "auth_expired"})
AUTH_RETRY_BACKOFF_MINUTES = 10


def retry_for_agent_failure(
    result: AgentResult,
    fallback_cause: str,
    *,
    now: Optional[datetime] = None,
    on_no_route: Optional[Callable[[], StageResult]] = None,
) -> StageResult:
    """`retry` StageResult for a failed agent call, with a short cause code.

    `<error_kind>` normally; for auth-type failures
    `<error_kind> not_before=<iso>` (<= 64 chars, the persisted column width).

    `on_no_route` (USR-87) answers the "`pick()` found nothing routable" result of `run_read_agent`
    (`no_authenticated_harness`, `harness="none"`): the stage hands over its `RouteWaiter`, which
    waits for the earliest cooldown/quota reset (`no_route_available not_before=<iso>`) and only
    parks the run past its wall-clock budget. Without it the legacy 10-minute auth wait applies.
    """
    kind = result.error_kind or fallback_cause
    if on_no_route is not None and result.error_kind == "no_authenticated_harness":
        return on_no_route()
    if kind in _WAIT_FOR_AUTH_KINDS:
        when = (now or datetime.now(timezone.utc)) + timedelta(minutes=AUTH_RETRY_BACKOFF_MINUTES)
        return StageResult(
            outcome="retry", cause_code=f"{kind} not_before={when.replace(microsecond=0).isoformat()}"
        )
    return StageResult(outcome="retry", cause_code=kind)


def run_read_agent(
    stage: str,
    prompt: str,
    cwd: Path,
    *,
    host_caps: Iterable[str],
    routing_config: Optional[RoutingConfig],
    max_attempts: int = 4,
    exclude: Iterable[tuple[str, Optional[str]]] = (),
) -> AgentResult:
    """Run one read-mode agent call, trying the stage's cascade until one answers.

    Shared by grill and planning: walks `routing.pick()` excluding harnesses
    that already failed in this call, recording cooldowns for rate-limited
    accounts. Returns the last (failing) `AgentResult` if nothing worked.
    """
    excluded: set[tuple[str, Optional[str]]] = set(exclude)
    last_result: Optional[AgentResult] = None
    for _ in range(max_attempts):
        choice = pick(
            stage,
            host_caps,
            exclude=excluded,
            config=routing_config,
        )
        if choice is None and last_result is None and excluded:
            # Every route was excluded by earlier failed attempts: better to retry one than wait forever.
            excluded = set()
            choice = pick(stage, host_caps, exclude=excluded, config=routing_config)
        if choice is None:
            break
        harness, model = choice
        cli_model, cli_effort = harness_cli_pin(harness, model, stage=stage, config=routing_config)
        req = AgentRequest(prompt=prompt, cwd=cwd, mode="read", harness=harness, model=cli_model, effort=cli_effort)
        result = run_agent(req)
        last_result = result
        if result.ok:
            return result
        record_result(result, config=routing_config)
        excluded.add((harness, model))
    if last_result is not None:
        return last_result
    # pick() found nothing routable at all: no `harness:*` cap survived the
    # auth probe on this worker AND OpenRouter is unavailable/uncredited for
    # the stage. Clear, short, retryable cause code (never a pydantic crash).
    return AgentResult(
        ok=False,
        text="no authenticated harness available for this stage",
        harness="none",
        duration_s=0.0,
        error_kind="no_authenticated_harness",
    )


# Attempts (per stage, recorded on the run branch) after which bad JSON is a terminal failure.
MAX_INVALID_JSON_ATTEMPTS = 3
INVALID_JSON_RETRY_MINUTES = 1
# Failures that are not the harness's fault (login, quota, missing binary) and retry on their own
# schedule: recording each of them would only spam the run branch.
_QUIET_FAILURE_KINDS = frozenset({"rate_limited", "auth_expired", "not_installed", "no_authenticated_harness"})


def _record_failed_agent(
    ws: workspace.RunWorkspace, run_id: str, stage: str, result: AgentResult, note: str = ""
) -> list[dict[str, Any]]:
    """Record + publish one failed agent attempt (skipped for login/quota/missing-binary kinds)."""
    if result.error_kind in _QUIET_FAILURE_KINDS:
        return diagnostics.load_attempts(ws, stage)
    attempts = diagnostics.record_attempt(
        ws, stage, harness=result.harness, model=result.model, error_kind=result.error_kind or note or "failed",
        duration_s=result.duration_s, output=result.text, note=note,
    )
    diagnostics.persist(ws, f"chore(line): {stage} agent attempt {len(attempts)} failed", f"{run_id}:{stage}:diag")
    return attempts


def invalid_json_outcome(
    ws: workspace.RunWorkspace,
    run_id: str,
    stage: str,
    result: AgentResult,
    cause_code: str,
    *,
    now: Optional[datetime] = None,
) -> StageResult:
    """Outcome for an agent reply that is not valid JSON: retry (other harness, short delay), then fail.

    The first bad outputs are `retry` (the store's retry count also caps it), with the offending
    harness excluded next time through the attempts file; only after
    `MAX_INVALID_JSON_ATTEMPTS` recorded attempts is it terminal.
    """
    attempts = _record_failed_agent(ws, run_id, stage, result, note="invalid_json")
    invalid = sum(1 for a in attempts if a.get("note") == "invalid_json")
    if invalid >= MAX_INVALID_JSON_ATTEMPTS:
        return StageResult(outcome="failed", cause_code=cause_code)
    when = (now or datetime.now(timezone.utc)) + timedelta(minutes=INVALID_JSON_RETRY_MINUTES)
    return StageResult(outcome="retry", cause_code=f"{cause_code} not_before={when.replace(microsecond=0).isoformat()}")
























# --------------------------------------------------------------------------
# submit_grill_answers — entry point for the (future, HF-27-08) Telegram callback
# --------------------------------------------------------------------------




# --------------------------------------------------------------------------
# Telegram (best-effort default sender; always injectable for tests)
# --------------------------------------------------------------------------


def default_telegram_sender() -> Optional[TelegramSender]:
    """Best-effort sender of the grill message; returns `None` (no-op) if unconfigured.

    Grill questions and their inline buttons belong to the ops bot (@darkfac_ops_bot), so the
    ops token is used whenever `TELEGRAM_OPS_BOT_TOKEN` is set; otherwise the owner bot is the
    fallback. Alerts (canary failures, human requests) stay on the owner bot elsewhere.
    """
    try:
        from core.integrations.telegram import TelegramGateway, load_telegram_config
    except Exception:  # pragma: no cover - defensive import guard
        return None
    role = "ops" if os.environ.get("TELEGRAM_OPS_BOT_TOKEN", "").strip() else "owner"
    try:
        config = load_telegram_config(role=role)
    except Exception:  # pragma: no cover - defensive
        return None
    if not config.bot_token or not config.authorized_chat_ids:
        return None
    gateway = TelegramGateway(config=config)
    chat_id = config.authorized_chat_ids[0]

    def _send(text: str, buttons: list[list[dict[str, str]]]) -> bool:
        try:
            return gateway.send_message(chat_id, text, buttons)
        except Exception as exc:  # pragma: no cover - never let notification break the stage
            logger.warning("Telegram grill notification failed: %s", exc)
            return False

    return _send
















# --------------------------------------------------------------------------
# run_grill
# --------------------------------------------------------------------------
















def _render_demand_markdown(project: ProjectDescriptor, channel: str, demand_text: str) -> str:
    return (
        f"# DEMAND\n\n"
        f"- projeto: {project.id}\n"
        f"- canal: {channel}\n\n"
        f"## Texto original\n\n{demand_text}\n"
    )
