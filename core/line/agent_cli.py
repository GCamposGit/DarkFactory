"""Real AgentCLI runner for the DarkFac production line (HF-27-03).

`run_agent()` invokes an actual coding-agent CLI (Claude Code, Codex,
Grok Build, Antigravity) or the OpenRouter gateway, in write mode (the
agent may edit files under `req.cwd`) or read mode (review/analysis
only), and returns a normalized `AgentResult` with measured cost/usage
when the underlying CLI reports it.

Design notes:
- Subprocesses are always invoked with argument lists (never
  `shell=True`); the prompt is sent via stdin for `claude` and `codex`,
  which both support it, mirroring what a human would pipe in.
  `grok` receives it in a temporary file through `--prompt-file`.
  `agentapi` has no such flag and no stdin input: its only channel is the
  positional argument, so `antigravity` fails closed without starting the
  CLI whenever the prompt cannot cross that argument intact
  (`antigravity_prompt_block`).
- Binary discovery is reused from `core.harness.remote_worker` so both
  the line and the ad hoc HTTP worker agree on where each CLI lives.
- Error classification is intentionally simple regex matching over
  combined stdout/stderr/JSON-error text, per the HF-27-03 spec:
  rate limit/usage limit/429 -> rate_limited; login/unauthorized/401/
  expired -> auth_expired; missing binary -> not_installed;
  subprocess.TimeoutExpired -> timeout; anything else -> crash.
- Capabilities are declared, never assumed: `HARNESS_CAPABILITIES` is the
  single table of which harness can run which mode (`read`/`write`), so the
  router (`core.line.routing.pick`) can refuse to elect a harness that would
  only fail the stage with `unsupported_mode`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import urlparse

from core.common.tempdirs import probe_sandbox
from core.line import cancellation
from core.models.registry import resolve as resolve_model
from core.paths import project_root, state_root

from pydantic import BaseModel, Field, field_validator

from core.harness.remote_worker import (
    find_antigravity_binary,
    find_claude_binary,
    find_codex_binary,
    find_grok_binary,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]

ErrorKind = Optional[
    Literal[
        "rate_limited",
        "auth_expired",
        "not_installed",
        "timeout",
        "crash",
        # A harness call that exited "ok" but produced no text (e.g. an
        # OpenRouter reasoning model returning `content: null`): a classified,
        # retryable failure instead of a pydantic crash downstream.
        "empty_output",
        # No route at all: no subscription harness is authenticated on this
        # worker and OpenRouter is unavailable for the stage.
        "no_authenticated_harness",
        # The harness exists and is installed but does not implement the
        # requested mode (e.g. `write` on a read-only harness). Distinct from
        # `not_installed` so a capability gap is never mistaken for a missing
        # binary.
        "unsupported_mode",
        # The run was cancelled by the owner while the agent ran (USR-152): the process tree was killed
        # and the result must not be retried, routed around or counted against a route.
        "cancelled",
        # Grok cancelled an edit of a guard.py protected path (USR-205). Not a transient crash:
        # the same prompt cancels again, so the launcher stops and asks the owner.
        "protected_path",
        # Chat denied an edit of the line motor (USR-494). Not a transient crash and not
        # protected_path: the same run must not repeat that edit.
        "self_modification",
        # The harness's own CLI tooling (sandbox/terminal setup, not the model or the quota) failed to
        # even start the call, e.g. Codex's `helper_unknown_error: setup refresh had errors` when the
        # Codex Desktop app holds a lock on a sandboxed runtime binary (USR-188). Distinct from `crash`
        # so the launcher can fail over to another harness even when this one was explicitly pinned.
        "harness_infra_error",
    ]
]

AgentMode = Literal["write", "read"]

# Declared capabilities per harness: `write` only where the runner below really
# implements a mode that lets the agent edit files under `req.cwd`.
# - claude: `--permission-mode bypassPermissions` (see `build_claude_argv`).
# - codex: `--sandbox workspace-write` or the documented bypass (`build_codex_argv`).
# - grok: `--permission-mode auto` plus `--prompt-file`/`--cwd` (see `build_grok_write_argv`).
# - antigravity: one-shot `new-conversation`. That call returns when the conversation
#   is created, not when the model finishes, and this adapter has no status/wait verb.
#   Headless review therefore skips it until `antigravity_verdict_wait` reports `block`
#   or `poll`. It has no reliable headless write mode on this host.
# - openrouter: a plain chat-completion gateway, it cannot touch the filesystem.
HARNESS_CAPABILITIES: dict[str, frozenset[str]] = {
    "claude": frozenset({"read", "write"}),
    "codex": frozenset({"read", "write"}),
    "grok": frozenset({"read", "write"}),
    "antigravity": frozenset({"read"}),
    "openrouter": frozenset({"read", "write"}),
}


HEADLESS_DEVELOPMENT_PREAMBLE = (
    "CONTEXTO DE EXECUCAO HEADLESS: O orquestrador/launcher ja fez o preflight de cota "
    "e roteou esta tarefa para o harness {harness}{headroom}. A regra de bloqueio de cota "
    "do chat interativo nao se aplica a este agente headless roteado. Nao repita o preflight "
    "nem peca override. Se nao conseguir implementar por qualquer motivo, diga isso "
    "claramente: a fabrica trata uma execucao sem alteracoes de implementacao como falha.\n\n"
)


def headless_development_preamble(harness: str, headroom: Optional[float] = None) -> str:
    """Explain the already completed routing decision to a headless development agent.

    Also lists ``PROTECTED_PATTERNS`` and tells the agent to deliver a proposal under
    ``docs/proposals`` instead of editing those paths (USR-205).
    """
    from core.line.protected_edit import protected_paths_notice

    quota = f" (headroom {headroom:.1f}%)" if headroom is not None else ""
    return HEADLESS_DEVELOPMENT_PREAMBLE.format(harness=harness, headroom=quota) + protected_paths_notice()


def supports(
    harness: str,
    mode: str,
    *,
    execution_context: Optional[str] = None,
    operating_harness: Optional[str] = None,
) -> bool:
    """True when `harness` declares `mode`. An unknown harness supports nothing (fail-closed).

    Antigravity writes only when operating interactively as the owner-facing harness (AGENTS.md §3/§10);
    it is strictly read-only in headless, fleet, and background contexts.
    """
    h = harness.lower().strip()
    from core.line.operating_harness import resolve_process_identity

    identity = resolve_process_identity(execution_context=execution_context)
    if (
        h == "antigravity"
        and mode == "write"
        and identity.execution_context != "headless"
    ):
        op = operating_harness or identity.harness
        if op == "antigravity":
            return True
    return mode in HARNESS_CAPABILITIES.get(h, frozenset())


class AgentRequest(BaseModel):
    """A single agent-CLI invocation request."""

    prompt: str
    cwd: Path
    mode: Literal["write", "read"]
    harness: str
    model: Optional[str] = None
    effort: Optional[str] = None
    timeout_s: int = 1800
    max_turns: Optional[int] = None
    # Optional provider-enforced shape for machine-consumed responses. Claude Code
    # receives this through --json-schema; absent means legacy text handling.
    output_schema: Optional[dict[str, Any]] = None
    # USR-370: ticket-granted env names exempted from the credential scrub (tolerant when absent).
    capabilities: list[str] = Field(default_factory=list)
    # USR-474: set by review when ``run_id`` is the ticket. Empty falls back to the env.
    ticket_id: Optional[str] = None


class AgentResult(BaseModel):
    """Normalized outcome of an agent-CLI invocation."""

    ok: bool
    text: str
    harness: str
    model: Optional[str] = None
    # `provider_reported` means the adapter extracted an identity from the executor's
    # response/events. `explicit_request` means only that a model was passed to the
    # harness; it must not be presented as independent provider confirmation.
    model_source: Optional[str] = None
    # Provider and execution parameters are captured from the selected adapter, not inferred
    # later from the route. Timestamps bracket the actual adapter invocation.
    provider: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    execution_parameters: dict[str, Any] = Field(default_factory=dict)
    # Effective reasoning effort: the value the CLI reported, or the one the request declared.
    effort: Optional[str] = None
    duration_s: float
    usage: Optional[dict[str, Any]] = None
    # OpenRouter ``finish_reason``. ``length`` means the completion hit the token cap.
    finish_reason: Optional[str] = None
    # A structured Grok response can contain an interim `text` update alongside a
    # schema-shaped but not yet final `structuredOutput` (USR-537).
    structured_output_incomplete: bool = False
    # True when that reason is ``length`` or ``completion_tokens`` reached the paid ceiling.
    truncated: bool = False
    cost_usd: Optional[float] = None
    # ``True`` only when the provider/CLI reported the charge. ``False`` means a price-derived
    # estimate; ``None`` means that no cost provenance was available.
    cost_is_measured: Optional[bool] = None
    error_kind: ErrorKind = None
    reset_at: Optional[datetime] = None
    # Subprocess diagnostics (claude/codex/grok/antigravity). `stderr_tail` is the redacted last
    # ~2000 characters of stderr; both stay at their defaults for non-subprocess results.
    exit_code: Optional[int] = None
    stderr_tail: str = ""
    # Set when ``error_kind`` is ``protected_path``: the repo-relative path the cancelled edit targeted.
    protected_path: Optional[str] = None

    @field_validator("text", mode="before")
    @classmethod
    def _none_text_is_empty(cls, value: Any) -> Any:
        """`text=None` (e.g. a provider `content: null`) must never crash the
        contract; `run_agent` classifies an empty successful result as
        `error_kind="empty_output"`."""
        return "" if value is None else value


# --------------------------------------------------------------------------
# Secret redaction (diagnostics must never leak a token into logs / detail)
# --------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]+"),
    re.compile(
        r"(?i)\b(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY|OPENAI_API_KEY|OPENROUTER_API_KEY"
        r"|ANTIGRAVITY_CSRF_TOKEN)\s*[=:]\s*\S+"
    ),
)
_REDACTED = "[REDACTED]"
_ENV_SECRET_NAMES = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTIGRAVITY_CSRF_TOKEN",
)


def redact_secrets(text: Optional[str]) -> str:
    """Strip token-like strings (sk-ant-..., sk-..., `Bearer ...`, `NAME=value`
    for known secret env names) and the literal value of any configured secret
    env var. Safe to call on any diagnostic text; never raises."""
    if not text:
        return ""
    out = str(text)
    for name in _ENV_SECRET_NAMES:
        value = os.environ.get(name, "")
        if len(value) >= 8:
            out = out.replace(value, _REDACTED)
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(_REDACTED, out)
    return out


def _partial_output(value: Any) -> str:
    """`TimeoutExpired.stdout/stderr` may be None, bytes or str."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


STDERR_TAIL_CHARS = 2000


def _stderr_tail(value: Any) -> str:
    """Redacted last `STDERR_TAIL_CHARS` characters of a stderr blob (str, bytes or None).

    Redaction runs before truncation so a token straddling the cut is never left half-visible.
    """
    return redact_secrets(_partial_output(value)).strip()[-STDERR_TAIL_CHARS:]


# --------------------------------------------------------------------------
# Error classification
# --------------------------------------------------------------------------

# USR-188: the Codex CLI's own terminal/sandbox setup failing to even start the call, independent of
# the model, the quota or the prompt. Seen on Windows as `helper_unknown_error: setup refresh had errors`
# when `codex-windows-sandbox-setup.exe` cannot refresh the ACL of a sandboxed runtime binary (e.g.
# `node_repl.exe`) that the Codex Desktop app's own MCP server keeps open (os error 32). The CLI may
# report this on stderr with a non-zero exit, or still exit 0 after giving up on the terminal, so the
# text is checked before the exit code is trusted.
_INFRA_ERROR_PATTERN = re.compile(r"helper_unknown_error|setup refresh had errors", re.IGNORECASE)
_RATE_LIMIT_PATTERN = re.compile(
    r"rate[\s_-]?limit|usage[\s_-]?limit|\b429\b"
    # Claude Code subscription messages: "You've hit your session limit", "weekly limit reached",
    # "Opus limit reached", "5-hour limit reached".
    r"|\b(?:session|weekly|monthly|daily|hourly|\d+[\s-]?hour|opus|sonnet)\s+limit"
    r"|hit\s+your\s+(?:\w+\s+){0,2}limit"
    r"|\blimit\s+(?:reached|exceeded|hit)\b",
    re.IGNORECASE,
)
_AUTH_PATTERN = re.compile(r"\blogin\b|unauthorized|\b401\b|\bexpired\b", re.IGNORECASE)
_RESET_ISO_PATTERN = re.compile(
    r'reset\w*["\']?\s*[:=]\s*["\']?(\d{4}-\d{2}-\d{2}T[0-9:.,+Zz-]+)',
    re.IGNORECASE,
)
_RESET_RELATIVE_PATTERN = re.compile(
    r"(?:reset[s]?|retry|try again|available again)(?:[^.\n\d]{0,40}?)(\d+)\s*"
    r"(hour|hr|h|minute|min|m|second|sec|s)s?\b",
    re.IGNORECASE,
)


# "resets 1:50am (UTC)", "resets 13:50 (UTC)", "resets 9am (America/Sao_Paulo)", "resets Oct 3, 9am (UTC)",
# "resets Oct 3 at 9:30am (UTC)". Date optional; time is 12h (am/pm) or 24h (HH:MM).
_RESET_CLOCK_PATTERN = re.compile(
    r"\bresets?\s+(?:at\s+)?"
    r"(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]\.?m\.?)?"
    r"(?:\s*\((?P<tz>[^)]{1,64})\))?",
    re.IGNORECASE,
)
_MONTHS = {
    name: index
    for index, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1
    )
}


def _resolve_tz(name: Optional[str]) -> Optional[Any]:
    """tzinfo for a `(UTC)` / `(America/Sao_Paulo)` suffix; None when it cannot be resolved."""
    if not name or not name.strip():
        return timezone.utc
    clean = name.strip()
    if clean.upper() in {"UTC", "GMT", "Z", "UTC+0", "UTC+00:00"}:
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(clean)
    except Exception:  # unknown zone or no tzdata on this host
        return None


def _extract_clock_reset_at(text: str, now: datetime) -> Optional[datetime]:
    """Next UTC instant matching a wall-clock reset such as `resets 1:50am (UTC)`; None if unparseable."""
    match = _RESET_CLOCK_PATTERN.search(text)
    if not match:
        return None
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    ampm = (match.group("ampm") or "").lower().replace(".", "")
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    elif match.group("minute") is None:
        return None  # a bare number ("resets 3") is not a clock time
    if hour > 23 or minute > 59:
        return None
    tz = _resolve_tz(match.group("tz"))
    if tz is None:
        return None
    local_now = now.astimezone(tz)
    mon_raw = match.group("mon")
    try:
        if mon_raw:
            month = _MONTHS.get(mon_raw[:3].lower())
            if month is None:
                return None
            candidate = datetime(local_now.year, month, int(match.group("day")), hour, minute, tzinfo=tz)
            if candidate < local_now - timedelta(days=1):
                candidate = candidate.replace(year=candidate.year + 1)
        else:
            candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= local_now:
                candidate += timedelta(days=1)
    except ValueError:
        return None
    return candidate.astimezone(timezone.utc)


def _classify_error(text: str) -> ErrorKind:
    """Classify a combined stdout/stderr/error-message blob into an ErrorKind."""
    if not text:
        return "crash"
    if _INFRA_ERROR_PATTERN.search(text):
        return "harness_infra_error"
    if _RATE_LIMIT_PATTERN.search(text):
        return "rate_limited"
    if _AUTH_PATTERN.search(text):
        return "auth_expired"
    from core.line.express_lane import CAUSE_SELF_MODIFICATION, classify_engine_denial

    if classify_engine_denial(text) == CAUSE_SELF_MODIFICATION:
        return "self_modification"
    return "crash"


def _extract_reset_at(text: str, *, now: Optional[datetime] = None) -> Optional[datetime]:
    """Best-effort extraction of a quota reset time from free-form CLI output."""
    if not text:
        return None
    iso_match = _RESET_ISO_PATTERN.search(text)
    if iso_match:
        raw = iso_match.group(1).replace("Z", "+00:00").replace("z", "+00:00")
        try:
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except ValueError:
            pass
    rel_match = _RESET_RELATIVE_PATTERN.search(text)
    if rel_match:
        amount = int(rel_match.group(1))
        unit = rel_match.group(2).lower()
        if unit.startswith("h"):
            delta = timedelta(hours=amount)
        elif unit.startswith("m"):
            delta = timedelta(minutes=amount)
        else:
            delta = timedelta(seconds=amount)
        return datetime.now(timezone.utc) + delta
    return _extract_clock_reset_at(text, now or datetime.now(timezone.utc))


# --------------------------------------------------------------------------
# Optional MCP Server Preflight & Fail-Fast (USR-125)
# --------------------------------------------------------------------------

DEFAULT_MCP_PROBE_TIMEOUT = 2.0


def check_optional_mcp_servers(
    config_path: Optional[Path] = None,
    timeout_sec: float = DEFAULT_MCP_PROBE_TIMEOUT,
) -> tuple[bool, list[str]]:
    """Probe optional MCP servers configured in user/project configs (e.g. ~/.claude.json).

    Returns (all_healthy, degraded_reasons).
    If any optional MCP server is offline or unreachable, returns (False, [...]) so
    Claude Code can be launched with --strict-mcp-config, failing fast in <= 2.0s rather than
    hanging for up to 1800s during MCP handshake (USR-125).
    """
    env_strict = os.environ.get("DARKFAC_STRICT_MCP_CONFIG", "").strip().lower()
    if env_strict in ("1", "true", "yes", "on"):
        return False, ["DARKFAC_STRICT_MCP_CONFIG explicitly forced strict MCP mode"]
    if env_strict in ("0", "false", "no", "off"):
        return True, []

    path = config_path or (Path.home() / ".claude.json")
    try:
        if not path.is_file():
            return True, []
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return True, []

    if not isinstance(data, dict):
        return True, []

    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict) or not mcp_servers:
        return True, []

    degraded_reasons: list[str] = []
    for name, server_cfg in mcp_servers.items():
        if not isinstance(server_cfg, dict):
            continue
        url = server_cfg.get("url") or server_cfg.get("serverUrl")
        if not url or not isinstance(url, str):
            continue

        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
        if not host:
            continue
        if port is None:
            port = 443 if parsed.scheme == "https" else 80

        try:
            with socket.create_connection((host, port), timeout=timeout_sec):
                pass
        except Exception as exc:
            safe_url = redact_secrets(url)
            logger.warning(
                "[MCP] Optional MCP server %r at %s unavailable within %.1fs: %s",
                name,
                safe_url,
                timeout_sec,
                redact_secrets(str(exc)),
            )
            degraded_reasons.append(
                f"MCP server '{name}' at {host}:{port} unreachable ({type(exc).__name__})"
            )

    if degraded_reasons:
        return False, degraded_reasons
    return True, []


# --------------------------------------------------------------------------
# Argv builders (shared with core.harness.remote_worker write mode)
# --------------------------------------------------------------------------


def build_claude_argv(
    executable: str,
    req: AgentRequest,
    strict_mcp_config: bool = False,
) -> list[str]:
    """Build the Claude Code CLI argv for read or write mode. Prompt goes on stdin."""
    argv = [executable, "-p", "--output-format", "json"]
    if req.model:
        argv += ["--model", req.model]
    if req.output_schema is not None:
        schema_json = json.dumps(req.output_schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        argv += ["--json-schema", schema_json]
    permission_mode = "bypassPermissions" if req.mode == "write" else "plan"
    argv += ["--permission-mode", permission_mode]
    if req.max_turns:
        argv += ["--max-turns", str(req.max_turns)]
    if strict_mcp_config:
        argv += ["--strict-mcp-config"]
    return argv


CODEX_SANDBOX_ENV = "DARKFAC_CODEX_SANDBOX_MODE"
_CODEX_SANDBOX_MODES = ("auto", "danger-full-access", "bypass")


def codex_sandbox_mode() -> str:
    """`DARKFAC_CODEX_SANDBOX_MODE`: `auto` (default), `danger-full-access` or `bypass`.

    Codex's own Linux sandbox (landlock/seccomp) is unavailable inside an unprivileged container,
    so every `codex exec --sandbox ...` call can fail there. In the cloud worker the container IS
    the isolation boundary, so its compose sets `bypass`; on the Desktop/Notebook the variable is
    unset and Codex keeps sandboxing exactly as before. Unknown values fall back to `auto`.
    """
    raw = os.environ.get(CODEX_SANDBOX_ENV, "").strip().lower()
    if not raw:
        return "auto"
    if raw not in _CODEX_SANDBOX_MODES:
        logger.warning("Invalid %s=%r; using 'auto'", CODEX_SANDBOX_ENV, raw)
        return "auto"
    return raw


def _codex_cli_slug(model: str) -> str:
    """Codex CLI slug for a registry model: the declared ``cli_ids`` entry when present.

    The registry id of the planning model (role ``planning.codex``) is not a slug the Codex CLI knows.
    Models without a declared CLI slug are passed through unchanged.
    """
    try:
        from core.models.registry import cli_id, get_registry

        low = model.strip().lower()
        for entry in get_registry().models:
            if entry.provider != "openai":
                continue
            names = (entry.id, *entry.aliases, *entry.cli_ids)
            if low not in (name.strip().lower() for name in names):
                continue
            if not entry.cli_ids:
                return model
            slug = cli_id(entry.id)
            if "/" in slug:
                return model
            return slug
    except Exception as exc:  # registry trouble must not break the call
        logger.debug("codex slug lookup failed for %s: %s", model, exc)
    return model


_CODEX_OPENROUTER_OVERRIDES = (
    'model_provider="openrouter"',
    'model_providers.openrouter.name="OpenRouter"',
    'model_providers.openrouter.base_url="https://openrouter.ai/api/v1"',
    'model_providers.openrouter.env_key="OPENROUTER_API_KEY"',
    'model_providers.openrouter.wire_api="responses"',
)


def build_codex_argv(
    executable: str, req: AgentRequest, tmp_out: Path, *, gateway_model: Optional[str] = None,
) -> list[str]:
    """Build the Codex CLI argv for read or write mode. Prompt goes on stdin via trailing '-'.

    Flags verified against codex-cli 0.159.3 (`codex-rs/exec/src/cli.rs` and
    `codex-rs/utils/cli/src/shared_options.rs` at tag `rust-v0.159.3`):
    `auto` keeps `--sandbox workspace-write|read-only`; `danger-full-access` passes
    `--sandbox danger-full-access`; `bypass` passes `--dangerously-bypass-approvals-and-sandbox`
    (alias `--yolo`) and no `--sandbox` (the flag exists to run in an externally sandboxed
    environment).
    """
    mode = codex_sandbox_mode()
    argv = [executable, "exec"]
    if mode == "bypass":
        argv += ["--dangerously-bypass-approvals-and-sandbox"]
    else:
        if mode == "danger-full-access":
            sandbox = "danger-full-access"
        else:
            sandbox = "workspace-write" if req.mode == "write" else "read-only"
        argv += ["--sandbox", sandbox]
    argv += ["--skip-git-repo-check", "--json"]
    if gateway_model:
        # Contingencia paga: o mesmo agente, com o OpenRouter como provedor (chave em OPENROUTER_API_KEY).
        argv += ["-m", gateway_model]
        for override in _CODEX_OPENROUTER_OVERRIDES:
            argv += ["-c", override]
    elif req.model:
        argv += ["-m", _codex_cli_slug(req.model)]
    # codex-cli 0.162.0 has no --effort flag (`codex exec --help`). The documented override is
    # `-c key=value`, and this build's config schema names the key `model_reasoning_effort`.
    # The value is parsed as TOML, so a quoted string matches the help example `-c model="o3"`.
    # Sandbox flags above are unchanged.
    effort = _effort_cli_token(req.effort)
    if effort:
        argv += ["-c", f'model_reasoning_effort="{effort}"']
    argv += ["-o", str(tmp_out), "-"]
    return argv


GROK_PERMISSION_ENV = "DARKFAC_GROK_PERMISSION_MODE"
_GROK_PERMISSION_MODES = ("default", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan")
_GROK_PERMISSION_BY_LOWER = {mode.lower(): mode for mode in _GROK_PERMISSION_MODES}
GROK_DEFAULT_PERMISSION_MODE = "auto"


def grok_permission_mode() -> str:
    """`DARKFAC_GROK_PERMISSION_MODE` for Grok *write* runs: one of the six `--permission-mode` values.

    Default `auto`, the least-privileged mode that works headless (Grok Build 1.0.46, measured on this
    Windows host in throwaway git repos with `--max-turns` capped; the headless prompt never has a human
    to approve a tool call, so anything that would ask is auto-cancelled):
    - `acceptEdits`: FAILS. The very first edit is cancelled (`stopReason: "cancelled"`, exit 0, no file).
    - `dontAsk`: FAILS the same way. `default` was not run: it asks for every edit, so it cannot work headless.
    - `auto`: WORKS. Created files, edited several files, ran `python -m pytest` and `git`/`pip --dry-run`
      shell commands; nothing legitimate was blocked. A call its safety classifier refuses is reported
      to the model instead of aborting the run.
    - `bypassPermissions` (= `--always-approve`): WORKS, it is Grok's documented mode for CI/agents.
    Set `bypassPermissions` here if `auto` ever blocks a routine command; the OS sandbox (`--sandbox`)
    is Landlock/Seatbelt only, so it does not exist on Windows. Case-insensitive; an invalid value logs a
    WARNING and falls back to the default. Read mode never uses this setting.
    """
    raw = os.environ.get(GROK_PERMISSION_ENV, "").strip()
    if not raw:
        return GROK_DEFAULT_PERMISSION_MODE
    mode = _GROK_PERMISSION_BY_LOWER.get(raw.lower())
    if mode is None:
        logger.warning(
            "Invalid %s=%r (valid: %s); using %r",
            GROK_PERMISSION_ENV, raw, ", ".join(_GROK_PERMISSION_MODES), GROK_DEFAULT_PERMISSION_MODE,
        )
        return GROK_DEFAULT_PERMISSION_MODE
    return mode


_EFFORT_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


def _effort_cli_token(effort: Optional[str]) -> Optional[str]:
    """A reasoning-effort token safe to place in argv, or None when it must not be sent.

    Grok 1.0.50 accepts `--reasoning-effort` (alias `--effort`). Anything that is not a single
    token is dropped so a value cannot smuggle another flag. Empty means "leave the CLI default".
    """
    if not isinstance(effort, str):
        return None
    token = effort.strip()
    if not token:
        return None
    if _EFFORT_TOKEN.fullmatch(token) is None:
        logger.warning("Ignoring reasoning effort %r: not a single CLI token", effort)
        return None
    return token


def _prefer_reported(reported: Optional[str], requested: Optional[str]) -> Optional[str]:
    """The CLI's own value when it reported one, otherwise what the request declared."""
    if isinstance(reported, str) and reported.strip():
        return reported.strip()
    if isinstance(requested, str) and requested.strip():
        return requested.strip()
    return None


def build_grok_write_argv(executable: str, req: AgentRequest, prompt_file: Path) -> list[str]:
    """Build the Grok Build argv for write mode (verified against grok 1.0.50 `--help`).

    The prompt goes through `--prompt-file` (never on the command line: Windows caps it at ~32k
    characters and a long ticket prompt would also show up in process listings), the working directory
    is passed both as `--cwd` and as the subprocess cwd, and `--output-format json` yields one JSON
    object with the final text, `usage` and `total_cost_usd` (see `_run_grok_write`).
    `--reasoning-effort` is passed only when the request declares one. The permission mode is unchanged.
    """
    argv = [
        executable, "--prompt-file", str(prompt_file), "--cwd", str(req.cwd),
        "--output-format", "json", "--permission-mode", grok_permission_mode(),
    ]
    if req.model:
        argv += ["-m", req.model]
    effort = _effort_cli_token(req.effort)
    if effort:
        argv += ["--reasoning-effort", effort]
    if req.max_turns:
        argv += ["--max-turns", str(req.max_turns)]
    return argv


def hidden_creationflags(extra: int = 0) -> int:
    """`creationflags` for a headless child: CREATE_NO_WINDOW on Windows (plus `extra`), 0 elsewhere (USR-336)."""
    if sys.platform != "win32":
        return 0
    return int(extra) | subprocess.CREATE_NO_WINDOW


def hidden_popen_kwargs(extra_flags: int = 0) -> dict[str, Any]:
    """Popen/run kwargs hiding the console window of a headless child on Windows; `{}` elsewhere (USR-336).

    Besides CREATE_NO_WINDOW it passes a STARTUPINFO with SW_HIDE so a shell or a grandchild that
    inherits the startup info does not flash a window either.
    """
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {"creationflags": hidden_creationflags(extra_flags)}
    try:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = startupinfo
    except AttributeError:  # pragma: no cover - non-Windows interpreter emulating win32
        pass
    return kwargs


def _win_kwargs() -> dict[str, Any]:
    return hidden_popen_kwargs()


_ORIGINAL_SUBPROCESS_RUN = subprocess.run


@dataclass
class BoundedProcessResult:
    """Outcome of a process run bounded by timeout and grace period (USR-114)."""

    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    duration_s: float = 0.0
    timed_out: bool = False
    cancelled: bool = False


def _descendant_pids(pid: int) -> list[int]:
    try:
        import psutil

        return [c.pid for c in psutil.Process(pid).children(recursive=True)]
    except Exception:
        return []


def _surviving_pids(pids: list[int]) -> list[int]:
    """PIDs from `pids` that are still alive (USR-328: no ghost execution after a deadline)."""
    try:
        import psutil
    except Exception:
        return []
    alive: list[int] = []
    for p in pids:
        try:
            if psutil.pid_exists(p) and psutil.Process(p).status() != psutil.STATUS_ZOMBIE:
                alive.append(p)
        except Exception:
            continue
    return alive


def _kill_process_tree(pid: int) -> list[int]:
    """Terminate `pid` and its descendants; return PIDs that survived (USR-114, USR-328)."""
    if pid <= 0:
        return []
    # Only descendants are verified/force-killed: the direct child belongs to the caller's Popen, which
    # must reap it itself (psutil.wait_procs here would steal its exit status on POSIX).
    descendants = _descendant_pids(pid)
    _kill_process_tree_once(pid)
    survivors = _surviving_pids(descendants)
    if survivors:
        try:
            import psutil

            for p in survivors:
                try:
                    psutil.Process(p).kill()
                except Exception:
                    pass
            deadline = time.monotonic() + 3
            while _surviving_pids(survivors) and time.monotonic() < deadline:
                time.sleep(0.1)
        except Exception:
            pass
        survivors = _surviving_pids(survivors)
        if survivors:
            logger.error("deadline kill left surviving PIDs: %s", survivors)
    return survivors


def _kill_process_tree_once(pid: int) -> None:
    if sys.platform == "win32":
        try:
            # /F: forcefully terminate
            # /T: terminate the tree (process and all child processes)
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                **hidden_popen_kwargs(),
            )
        except Exception as exc:
            logger.debug("taskkill failed for PID %s: %s", pid, exc)
        try:
            import psutil

            parent = psutil.Process(pid)
            for child in parent.children(recursive=True):
                try:
                    child.kill()
                except Exception:
                    pass
            parent.kill()
        except Exception:
            pass
    else:
        try:
            import signal

            pgid = os.getpgid(pid)
            if pgid == os.getpgid(0):
                # A child sharing our process group: killpg would take down this process (and the
                # gate worker running it). Kill only the target's own tree instead (USR-326).
                for p in [*_descendant_pids(pid), pid]:
                    try:
                        os.kill(p, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                return
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception as exc:
            try:
                import signal

                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
            logger.debug("killpg failed for PID %s: %s", pid, exc)


def _run_bounded_monkeypatched(
    argv: list[str],
    *,
    start: float,
    input_text: Optional[str],
    cwd: Optional[Path | str],
    timeout_s: float,
    grace_s: float,
    stdin: Optional[Any],
    env: Optional[dict[str, str]],
) -> BoundedProcessResult:
    """Delegate to `subprocess.run` when tests monkeypatch `agent_cli.subprocess.run`."""
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_s,
        "cwd": str(cwd) if cwd is not None else None,
        **hidden_popen_kwargs(),
    }
    if stdin is not None:
        kwargs["stdin"] = stdin
    elif input_text is not None:
        kwargs["input"] = input_text
    if env is not None:
        kwargs["env"] = env
    try:
        proc = subprocess.run(argv, **kwargs)
        duration = round(time.perf_counter() - start, 3)
        return BoundedProcessResult(
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            returncode=proc.returncode,
            duration_s=duration,
            timed_out=False,
        )
    except subprocess.TimeoutExpired as exc:
        duration = round(min(time.perf_counter() - start, float(timeout_s + grace_s)), 3)
        return BoundedProcessResult(
            stdout=_partial_output(exc.stdout),
            stderr=_partial_output(exc.stderr),
            returncode=-1,
            duration_s=duration,
            timed_out=True,
        )


def _communicate_bounded(
    proc: subprocess.Popen[str],
    argv: list[str],
    *,
    input_text: Optional[str],
    timeout_s: float,
    grace_s: float,
) -> tuple[str, str, int, bool, bool]:
    """Wait on `proc` with cancellation polling and process-tree termination on timeout."""
    stdout, stderr = "", ""
    timed_out = False
    returncode = 0
    token = cancellation.current_token()
    cancelled = False
    try:
        if token is None:
            stdout, stderr = proc.communicate(input=input_text, timeout=timeout_s)
        else:
            deadline = time.monotonic() + float(timeout_s)
            pending_input: Optional[str] = input_text
            while True:
                if token.is_cancelled():
                    cancelled = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout_s)
                try:
                    stdout, stderr = proc.communicate(
                        input=pending_input, timeout=min(cancellation.RUNNER_POLL_INTERVAL_S, remaining)
                    )
                    break
                except subprocess.TimeoutExpired:
                    pending_input = None
        if cancelled:
            logger.warning("run %s cancelled: terminating agent process tree (pid %s)", token.run_id, proc.pid)
            _kill_process_tree(proc.pid)
            try:
                stdout, stderr = proc.communicate(timeout=grace_s)
            except (subprocess.TimeoutExpired, Exception):
                for stream in (proc.stdout, proc.stderr):
                    try:
                        if stream:
                            stream.close()
                    except Exception:
                        pass
            returncode = proc.returncode if proc.returncode is not None else -1
        else:
            returncode = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        _kill_process_tree(proc.pid)
        try:
            extra_out, extra_err = proc.communicate(timeout=grace_s)
            stdout = extra_out or _partial_output(exc.stdout)
            stderr = extra_err or _partial_output(exc.stderr)
        except (subprocess.TimeoutExpired, Exception):
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            stdout = _partial_output(exc.stdout)
            stderr = _partial_output(exc.stderr)
        returncode = proc.returncode if proc.returncode is not None else -1
    return stdout, stderr, returncode, timed_out, cancelled


def _run_bounded(
    argv: list[str],
    *,
    input_text: Optional[str] = None,
    cwd: Optional[Path | str] = None,
    timeout_s: float = 1800,
    grace_s: float = 10.0,
    stdin: Optional[Any] = None,
    env: Optional[dict[str, str]] = None,
    scrub_env: bool = True,
    capabilities: tuple[str, ...] = (),
    process_harness: Optional[str] = None,
) -> BoundedProcessResult:
    """Execute `argv` with a hard timeout and tree termination (USR-114).

    On Windows, `subprocess.run(timeout=...)` only terminates the root process, leaving
    grandchildren alive holding pipe handles, which blocks communicate() indefinitely.
    This helper starts the process in a new process group, catches TimeoutExpired on
    communicate(), terminates the entire process tree (/T /F or killpg), and gathers
    partial output within a short grace period (default 10s).
    """
    start = time.perf_counter()
    if scrub_env:  # USR-172: agents never inherit deploy/backup/DB/delivery credentials
        from core.line.agent_env import build_agent_env
        env = build_agent_env(env, capabilities=capabilities, runner=process_harness)

    if process_harness is not None:
        from core.line.operating_harness import harness_executor_env, resolve_process_identity

        parent_env = os.environ if env is None else env
        parent_identity = resolve_process_identity(environ=parent_env)
        env = harness_executor_env(
            parent_env,
            process_harness=process_harness,
            project_root=cwd or parent_identity.project_root,
            state_root=parent_identity.state_root,
            execution_context=parent_identity.execution_context,
        )

    # Backwards-compatibility for existing tests monkeypatching agent_cli.subprocess.run:
    if subprocess.run is not _ORIGINAL_SUBPROCESS_RUN:
        return _run_bounded_monkeypatched(
            argv, start=start, input_text=input_text, cwd=cwd,
            timeout_s=timeout_s, grace_s=grace_s, stdin=stdin, env=env,
        )

    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
    }
    if sys.platform == "win32":
        kwargs.update(hidden_popen_kwargs(subprocess.CREATE_NEW_PROCESS_GROUP))
    else:
        kwargs["start_new_session"] = True

    if stdin is not None:
        kwargs["stdin"] = stdin
    elif input_text is not None:
        kwargs["stdin"] = subprocess.PIPE
    else:
        kwargs["stdin"] = subprocess.DEVNULL

    proc = subprocess.Popen(argv, **kwargs)
    stdout, stderr, returncode, timed_out, cancelled = _communicate_bounded(
        proc, argv, input_text=input_text, timeout_s=timeout_s, grace_s=grace_s,
    )

    elapsed = time.perf_counter() - start
    max_allowed = float(timeout_s + grace_s)
    duration_s = round(min(elapsed, max_allowed), 3) if timed_out else round(elapsed, 3)

    return BoundedProcessResult(
        stdout=stdout or "",
        stderr=stderr or "",
        returncode=returncode,
        duration_s=duration_s,
        timed_out=timed_out,
        cancelled=cancelled,
    )


# --------------------------------------------------------------------------
# Per-harness execution
# --------------------------------------------------------------------------


def _run_claude(req: AgentRequest) -> AgentResult:
    executable = find_claude_binary()
    if not executable:
        return AgentResult(
            ok=False,
            text="Claude Code executable not found on PATH or known install locations.",
            harness="claude",
            model=req.model,
            duration_s=0.0,
            error_kind="not_installed",
        )
    mcp_healthy, degraded_reasons = check_optional_mcp_servers()
    strict_mcp = not mcp_healthy
    if strict_mcp and degraded_reasons:
        logger.warning(
            "[MCP] Optional MCP server(s) unavailable (%s); launching Claude with --strict-mcp-config in degraded mode.",
            "; ".join(degraded_reasons),
        )
    argv = build_claude_argv(executable, req, strict_mcp_config=strict_mcp)
    try:
        res = _run_bounded(
            argv,
            input_text=req.prompt,
            cwd=req.cwd,
            timeout_s=req.timeout_s,
            capabilities=tuple(req.capabilities),
            process_harness=req.harness,
        )
    except OSError as exc:
        return AgentResult(
            ok=False, text=redact_secrets(str(exc)), harness="claude", model=req.model,
            duration_s=0.0, error_kind="crash",
        )

    if res.timed_out:
        partial = redact_secrets(f"{res.stdout}\n{res.stderr}".strip())
        return AgentResult(
            ok=False, text=f"timed out after {req.timeout_s}s" + (f": {partial}" if partial else ""),
            harness="claude", model=req.model,
            duration_s=res.duration_s, error_kind="timeout",
            stderr_tail=_stderr_tail(res.stderr),
        )

    duration = res.duration_s
    stdout = res.stdout.strip()
    stderr = res.stderr
    diag: dict[str, Any] = {"exit_code": res.returncode, "stderr_tail": _stderr_tail(stderr)}

    parsed: Optional[dict[str, Any]] = None
    if stdout:
        try:
            candidate = json.loads(stdout)
            if isinstance(candidate, dict):
                parsed = candidate
        except json.JSONDecodeError:
            parsed = None

    if parsed is not None:
        is_error = bool(parsed.get("is_error"))
        if req.output_schema is not None and "structured_output" in parsed:
            # Claude Code 2.1.278 wraps schema-constrained output in this field;
            # `result` remains a display string and must not be parsed as verdict.
            result_text = json.dumps(
                parsed["structured_output"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
        else:
            result_text = str(parsed.get("result") or "")
        usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else None
        reported_model = _string_field(parsed, _MODEL_KEYS)
        if reported_model is None and isinstance(parsed.get("modelUsage"), dict):
            reported_model = _grok_reported_identity(parsed)[0]
        model = _prefer_reported(reported_model, req.model)
        model_source = "provider_reported" if reported_model else ("explicit_request" if req.model else "harness_default")
        cost_raw = parsed.get("total_cost_usd")
        cost_usd = float(cost_raw) if isinstance(cost_raw, (int, float)) else None
        if is_error or res.returncode != 0:
            combined = f"{result_text}\n{stderr}"
            return AgentResult(
                ok=False, text=redact_secrets(result_text or stderr.strip()), harness="claude", model=model,
                model_source=model_source,
                duration_s=duration, usage=usage, cost_usd=cost_usd,
                error_kind=_classify_error(combined), reset_at=_extract_reset_at(combined), **diag,
            )
        return AgentResult(
            ok=True, text=result_text, harness="claude", model=model, model_source=model_source,
            duration_s=duration, usage=usage, cost_usd=cost_usd, **diag,
        )

    combined = f"{stdout}\n{stderr}"
    if res.returncode == 0 and stdout:
        return AgentResult(
            ok=True, text=stdout, harness="claude", model=req.model,
            model_source="explicit_request" if req.model else "harness_default",
            duration_s=duration, **diag,
        )
    return AgentResult(
        ok=False, text=redact_secrets(stdout or stderr.strip()), harness="claude", model=req.model,
        duration_s=duration,
        error_kind=_classify_error(combined), reset_at=_extract_reset_at(combined), **diag,
    )


_MODEL_KEYS = ("model", "model_id", "modelId", "primaryModelId", "primary_model_id")
_EFFORT_KEYS = ("reasoning_effort", "reasoningEffort", "model_reasoning_effort", "effort")
_THREAD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,80}$")


def _string_field(obj: Any, keys: tuple[str, ...]) -> Optional[str]:
    if not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _json_events(blob: str) -> list[dict[str, Any]]:
    """JSON object, JSON array of objects, or JSONL. Non-JSON lines are skipped."""
    text = (blob or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def _event_identity(event: dict[str, Any]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Model, effort and thread id carried by one Codex event (stdout JSONL or session rollout)."""
    model = _string_field(event, _MODEL_KEYS)
    effort = _string_field(event, _EFFORT_KEYS)
    thread_id = _string_field(event, ("thread_id", "threadId"))
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else None
    if payload is not None:
        model = model or _string_field(payload, _MODEL_KEYS)
        effort = effort or _string_field(payload, _EFFORT_KEYS)
        settings = payload.get("thread_settings")
        if isinstance(settings, dict):
            model = model or _string_field(settings, _MODEL_KEYS)
            effort = effort or _string_field(settings, _EFFORT_KEYS)
        state = payload.get("state")
        if isinstance(state, dict):
            model = model or _string_field(state, _MODEL_KEYS)
            effort = effort or _string_field(state, _EFFORT_KEYS)
        if event.get("type") in {"session_meta", "thread.started"}:
            thread_id = thread_id or _string_field(payload, ("id", "thread_id", "threadId"))
    item = event.get("item")
    if isinstance(item, dict):
        model = model or _string_field(item, _MODEL_KEYS)
        effort = effort or _string_field(item, _EFFORT_KEYS)
    if event.get("type") == "thread.started":
        thread_id = thread_id or _string_field(event, ("thread_id", "threadId"))
    return model, effort, thread_id


def _first_identity(events: list[dict[str, Any]]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    model: Optional[str] = None
    effort: Optional[str] = None
    thread_id: Optional[str] = None
    for event in events:
        found_model, found_effort, found_thread = _event_identity(event)
        if model is None and found_model:
            model = found_model
        if effort is None and found_effort:
            effort = found_effort
        if thread_id is None and found_thread:
            thread_id = found_thread
        if model and effort and thread_id:
            break
    return model, effort, thread_id


def _last_usage_and_cost(events: list[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], Optional[float]]:
    usage: Optional[dict[str, Any]] = None
    cost_usd: Optional[float] = None
    for event in events:
        candidate = event.get("usage")
        if isinstance(candidate, dict):
            usage = candidate
        raw_cost = event.get("total_cost_usd")
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
            cost_usd = float(raw_cost)
    return usage, cost_usd


def _codex_sessions_root() -> Path:
    raw = os.environ.get("CODEX_HOME", "").strip()
    base = Path(raw) if raw else (Path.home() / ".codex")
    return base / "sessions"


def _codex_rollout_identity(thread_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Model and effort from the Codex session rollout when `exec --json` omitted them.

    codex-cli 0.162.0 emits `thread.started` with only `thread_id`. The session JSONL
    (`event_msg` / `thread_settings_applied`, `turn_context`) is where this build records the
    model and `reasoning_effort`. Only those two fields are read, and only from today's or
    yesterday's session folder. A missing file leaves the gap empty.
    """
    if not thread_id or _THREAD_ID.fullmatch(thread_id) is None:
        return None, None
    root = _codex_sessions_root()
    if not root.is_dir():
        return None, None
    today = datetime.now()
    candidates: list[Path] = []
    for offset in (0, 1):
        day = today - timedelta(days=offset)
        folder = root / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
        if not folder.is_dir():
            continue
        candidates.extend(path for path in folder.glob(f"*{thread_id}*.jsonl") if path.is_file())
    if not candidates:
        return None, None
    path = max(candidates, key=lambda item: item.stat().st_mtime)
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            blob = handle.read(256 * 1024)
    except OSError as exc:
        logger.debug("Could not read Codex session %s: %s", path.name, exc)
        return None, None
    model, effort, _thread = _first_identity(_json_events(blob))
    return model, effort


def _grok_reported_identity(parsed: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Effective model and effort from a Grok `--output-format json` object.

    The model is `primaryModelId` when present, otherwise the `modelUsage` key with the
    highest cost (then token count). Effort is read when the object carries it; grok 1.0.50's
    documented JSON object does not always include it.
    """
    model = _string_field(parsed, ("primaryModelId", "primary_model_id"))
    usage = parsed.get("modelUsage")
    if model is None and isinstance(usage, dict):
        best_name: Optional[str] = None
        best_score: Optional[tuple[float, int]] = None
        for name, row in usage.items():
            if not isinstance(name, str) or not name.strip():
                continue
            cost = 0.0
            tokens = 0
            if isinstance(row, dict):
                raw_cost = row.get("costUSD", row.get("cost_usd"))
                if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                    cost = float(raw_cost)
                for key in ("outputTokens", "output_tokens", "inputTokens", "input_tokens"):
                    raw_tokens = row.get(key)
                    if isinstance(raw_tokens, int) and not isinstance(raw_tokens, bool):
                        tokens += raw_tokens
            score = (cost, tokens)
            if best_score is None or score > best_score:
                best_score = score
                best_name = name.strip()
        model = best_name
    effort = _string_field(parsed, _EFFORT_KEYS)
    if effort is None and isinstance(usage, dict) and model:
        row = usage.get(model)
        if isinstance(row, dict):
            effort = _string_field(row, _EFFORT_KEYS)
    return model, effort


def _run_codex(
    req: AgentRequest, *, gateway_model: Optional[str] = None, env: Optional[dict[str, str]] = None,
) -> AgentResult:
    executable = find_codex_binary()
    if not executable:
        return AgentResult(
            ok=False,
            text="Codex executable not found on PATH or known install locations.",
            harness="codex",
            model=req.model,
            duration_s=0.0,
            error_kind="not_installed",
        )

    mocked_tmp = REPO_ROOT / ".factory" / "tmp"
    tmp_dir = mocked_tmp if (REPO_ROOT != project_root()) else (state_root() / "tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_out = tmp_dir / f"codex_line_{uuid.uuid4().hex[:8]}.json"
    # O argumento so vai quando ha gateway: chamadores e testes que trocam o construtor seguem validos.
    gateway_kwargs = {"gateway_model": gateway_model} if gateway_model else {}
    argv = build_codex_argv(executable, req, tmp_out, **gateway_kwargs)

    try:
        res = _run_bounded(
            argv,
            input_text=req.prompt,
            cwd=req.cwd,
            timeout_s=req.timeout_s,
            env=env,
            capabilities=tuple(req.capabilities),
            process_harness=req.harness,
        )
    except OSError as exc:
        return AgentResult(
            ok=False, text=str(exc), harness="codex", model=req.model,
            duration_s=0.0, error_kind="crash",
        )

    if res.timed_out:
        partial_from_file = ""
        if tmp_out.is_file():
            try:
                partial_from_file = tmp_out.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                pass
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        partial_stdout = res.stdout.strip()
        partial_stderr = res.stderr.strip()
        combined_parts = [p for p in (partial_from_file or partial_stdout, partial_stderr) if p]
        combined_partial = redact_secrets("\n".join(combined_parts)) if combined_parts else ""
        return AgentResult(
            ok=False,
            text=f"timed out after {req.timeout_s}s" + (f": {combined_partial}" if combined_partial else ""),
            harness="codex",
            model=req.model,
            duration_s=res.duration_s,
            error_kind="timeout",
            stderr_tail=_stderr_tail(res.stderr),
        )

    duration = res.duration_s
    file_text = ""
    if tmp_out.is_file():
        try:
            file_text = tmp_out.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            file_text = ""
        try:
            tmp_out.unlink(missing_ok=True)
        except OSError:
            pass
    stdout_text = (res.stdout or "").strip()
    # `-o` is the last message (the text the line already stores). `--json` events are on stdout.
    # Parse both: older fakes put the JSONL in the `-o` file, and this CLI prints events on stdout.
    output_text = file_text or stdout_text
    events = _json_events(file_text) + _json_events(stdout_text)
    usage, cost_usd = _last_usage_and_cost(events)
    reported_model, reported_effort, thread_id = _first_identity(events)
    if reported_model is None or reported_effort is None:
        rollout_model, rollout_effort = _codex_rollout_identity(thread_id)
        reported_model = reported_model or rollout_model
        reported_effort = reported_effort or rollout_effort
    model = _prefer_reported(reported_model, req.model)
    model_source = "provider_reported" if reported_model else ("explicit_request" if req.model else "harness_default")
    effort = _prefer_reported(reported_effort, req.effort)

    stderr = res.stderr
    combined = f"{output_text}\n{stderr}"
    diag: dict[str, Any] = {"exit_code": res.returncode, "stderr_tail": _stderr_tail(stderr)}
    if _INFRA_ERROR_PATTERN.search(combined):
        # USR-188: the CLI may still exit 0 after giving up on its own sandboxed terminal, so this check
        # runs before the exit-code branch below and overrides whatever verdict the exit code implies.
        return AgentResult(
            ok=False, text=redact_secrets(output_text), harness="codex", model=model, effort=effort,
            model_source=model_source,
            duration_s=duration, usage=usage, cost_usd=cost_usd,
            error_kind="harness_infra_error", **diag,
        )
    if res.returncode != 0:
        return AgentResult(
            ok=False, text=output_text, harness="codex", model=model, effort=effort, duration_s=duration,
            model_source=model_source,
            usage=usage, cost_usd=cost_usd,
            error_kind=_classify_error(combined), reset_at=_extract_reset_at(combined), **diag,
        )
    return AgentResult(
        ok=True, text=output_text, harness="codex", model=model, effort=effort, duration_s=duration,
        model_source=model_source,
        usage=usage, cost_usd=cost_usd, **diag,
    )


def _parse_json_object(stdout: str) -> Optional[dict[str, Any]]:
    """The whole stdout as a JSON object, or None when it is empty, not JSON or not an object."""
    if not stdout:
        return None
    try:
        candidate = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return candidate if isinstance(candidate, dict) else None


def _run_grok_write(req: AgentRequest, executable: str) -> AgentResult:
    """Grok Build in write mode: headless `--prompt-file` run with cwd = `req.cwd`.

    `--output-format json` prints one object: `{"text", "stopReason", "sessionId", "requestId",
    "usage": {input_tokens, output_tokens, ...}, "num_turns", "total_cost_usd", "modelUsage"}`; a failed
    run prints `{"type": "error", "message": ...}` and exits non-zero. A call that needs approval the
    headless run cannot give ends with `stopReason: "cancelled"` and exit 0, which is reported as a crash
    (never as a silent success) with the permission mode in the message. When the cancelled call is an
    edit of a path in ``PROTECTED_PATTERNS`` (read from the Grok session), the kind is ``protected_path``
    and the path is in the diagnosis (USR-205).
    """
    mocked_tmp = REPO_ROOT / ".factory" / "tmp"
    tmp_dir = mocked_tmp if (REPO_ROOT != project_root()) else (state_root() / "tmp")
    prompt_file = tmp_dir / f"grok_line_{uuid.uuid4().hex[:8]}.prompt.txt"
    start = time.perf_counter()
    try:
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            prompt_file.write_text(req.prompt, encoding="utf-8")
        except OSError as exc:
            return AgentResult(
                ok=False, text=redact_secrets(f"could not write the Grok prompt file: {exc}"),
                harness="grok", model=req.model,
                duration_s=round(time.perf_counter() - start, 3), error_kind="crash",
            )
        argv = build_grok_write_argv(executable, req, prompt_file)
        try:
            res = _run_bounded(
                argv,
                stdin=subprocess.DEVNULL,
                cwd=req.cwd,
                timeout_s=req.timeout_s,
                capabilities=tuple(req.capabilities),
                process_harness=req.harness,
            )
        except OSError as exc:
            return AgentResult(
                ok=False, text=redact_secrets(str(exc)), harness="grok", model=req.model,
                duration_s=0.0, error_kind="crash",
            )
    finally:
        try:
            prompt_file.unlink(missing_ok=True)
        except OSError:
            pass

    if res.timed_out:
        partial = redact_secrets(f"{res.stdout}\n{res.stderr}".strip())
        return AgentResult(
            ok=False, text=f"timed out after {req.timeout_s}s" + (f": {partial}" if partial else ""),
            harness="grok", model=req.model,
            duration_s=res.duration_s, error_kind="timeout",
            stderr_tail=_stderr_tail(res.stderr),
        )

    duration = res.duration_s
    stdout = (res.stdout or "").strip()
    stderr = res.stderr or ""
    diag: dict[str, Any] = {"exit_code": res.returncode, "stderr_tail": _stderr_tail(stderr)}

    parsed = _parse_json_object(stdout)
    usage: Optional[dict[str, Any]] = None
    cost_usd: Optional[float] = None
    stop_reason: Optional[str] = None
    is_error = False
    if parsed is None:
        result_text = stdout
        error_text = stdout  # unstructured output: it may be the only place the failure is described
    else:
        is_error = parsed.get("type") == "error"
        result_text = str(parsed.get("message" if is_error else "text") or "")
        error_text = result_text if is_error else ""  # never classify the agent's own prose
        if isinstance(parsed.get("usage"), dict):
            usage = parsed["usage"]
        cost_raw = parsed.get("total_cost_usd")
        cost_usd = float(cost_raw) if isinstance(cost_raw, (int, float)) and not isinstance(cost_raw, bool) else None
        stop_reason = parsed.get("stopReason") if isinstance(parsed.get("stopReason"), str) else None

    reported_model, reported_effort = _grok_reported_identity(parsed) if isinstance(parsed, dict) else (None, None)
    model = _prefer_reported(reported_model, req.model)
    model_source = "provider_reported" if reported_model else ("explicit_request" if req.model else "harness_default")
    effort = _prefer_reported(reported_effort, req.effort)

    if res.returncode != 0 or is_error:
        combined = f"{error_text}\n{stderr}"
        return AgentResult(
            ok=False, text=redact_secrets(result_text or stderr.strip()), harness="grok",
            model=model, model_source=model_source, effort=effort,
            duration_s=duration, usage=usage, cost_usd=cost_usd,
            error_kind=_classify_error(combined), reset_at=_extract_reset_at(combined), **diag,
        )
    if stop_reason == "cancelled":
        from core.line.express_lane import cancelled_edit_kind
        from core.line.protected_edit import diagnose_grok_cancellation, load_grok_chat_rows

        session_id = parsed.get("sessionId") if isinstance(parsed, dict) else None
        if not isinstance(session_id, str):
            session_id = None
        try:
            rows = load_grok_chat_rows(req.cwd, session_id)
        except Exception as exc:  # a broken session stays on the ordinary diagnosis
            logger.warning("Could not read the Grok session for a motor denial: %s", type(exc).__name__)
            rows = None
        diagnosis = diagnose_grok_cancellation(
            cwd=req.cwd,
            session_id=session_id,
            permission_mode=grok_permission_mode(),
            agent_text=result_text,
            rows=rows,
        )
        kind = cancelled_edit_kind(
            diagnosis_kind=diagnosis.error_kind,
            diagnosis_text=diagnosis.text,
            stderr=stderr,
            rows=rows,
        )
        return AgentResult(
            ok=False, text=redact_secrets(diagnosis.text), harness="grok", model=model,
            model_source=model_source, effort=effort,
            duration_s=duration, usage=usage, cost_usd=cost_usd,
            error_kind=kind,  # type: ignore[arg-type]
            protected_path=diagnosis.protected_path,
            **diag,
        )
    return AgentResult(
        ok=True, text=redact_secrets(result_text), harness="grok", model=model,
        model_source=model_source, effort=effort,
        duration_s=duration, usage=usage, cost_usd=cost_usd, **diag,
    )


# --------------------------------------------------------------------------
# Grok read mode: optional MCP isolation (USR-271)
# --------------------------------------------------------------------------
# Grok Build 1.0.50 has no `--strict-mcp-config` equivalent. `GROK_CONFIG` overlays cannot touch
# `mcp_servers` (allowlist: models/features/toolset/shell_environment_policy) and a per-server
# `startup_timeout_sec` beats `GROK_MCP_STARTUP_TIMEOUT_SECS`. The mechanism the CLI really supports
# is `$GROK_HOME` (documented env var): a read run gets a throwaway home whose `config.toml` is the
# user's minus the unreachable MCP servers, plus a copy of `auth.json`.

_GROK_MCP_FAILURE_PATTERN = re.compile(
    r"init failed\s+\S+\s+https?://\S+|mcp[^\n]{0,80}(?:ConnectionRefused|connection refused)", re.IGNORECASE
)
_TOML_TABLE_HEADER = re.compile(r"^\s*\[+\s*([^\]]+?)\s*\]+\s*(?:#.*)?$")


def _grok_home() -> Path:
    raw = os.environ.get("GROK_HOME", "").strip()
    return Path(raw) if raw else Path.home() / ".grok"


def check_grok_optional_mcp_servers(
    config_path: Optional[Path] = None,
    timeout_sec: float = DEFAULT_MCP_PROBE_TIMEOUT,
) -> tuple[list[str], list[str]]:
    """Probe the enabled HTTP MCP servers of the Grok `config.toml`.

    Returns ``(unreachable_server_names, reasons)``. Fail-open: a missing/unreadable config yields no
    names. ``DARKFAC_STRICT_MCP_CONFIG`` follows the Claude semantics (on = drop every URL server).
    """
    import tomllib

    path = config_path or (_grok_home() / "config.toml")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return [], []
    servers = data.get("mcp_servers")
    if not isinstance(servers, dict):
        return [], []
    disabled = data.get("disabled_mcp_servers")
    disabled_set = {str(n) for n in disabled} if isinstance(disabled, list) else set()
    env_strict = os.environ.get("DARKFAC_STRICT_MCP_CONFIG", "").strip().lower()
    names: list[str] = []
    reasons: list[str] = []
    for name, cfg in servers.items():
        if not isinstance(cfg, dict) or cfg.get("enabled") is False or name in disabled_set:
            continue
        url = cfg.get("url")
        if not isinstance(url, str) or not url:
            continue
        parsed = urlparse(url)
        host = parsed.hostname
        if not host:
            continue
        if env_strict in ("1", "true", "yes", "on"):
            names.append(name)
            reasons.append(f"MCP server '{name}' dropped (DARKFAC_STRICT_MCP_CONFIG)")
            continue
        if env_strict in ("0", "false", "no", "off"):
            continue
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            with socket.create_connection((host, port), timeout=timeout_sec):
                pass
        except Exception as exc:
            names.append(name)
            reasons.append(f"MCP server '{name}' at {host} unreachable ({type(exc).__name__})")
    return names, reasons


def filter_grok_config_text(text: str, drop: list[str]) -> str:
    """Remove the `[mcp_servers.<name>]` tables (and sub-tables) of ``drop`` from TOML ``text``."""
    prefixes = tuple(f"mcp_servers.{n}" for n in drop)
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        m = _TOML_TABLE_HEADER.match(line)
        if m:
            header = m.group(1).replace('"', "").replace("'", "").replace(" ", "")
            skipping = any(header == p or header.startswith(p + ".") for p in prefixes)
        if not skipping:
            out.append(line)
    return "".join(out)


def prepare_isolated_grok_home(drop: list[str], dest: Path, source: Optional[Path] = None) -> Path:
    """Build a throwaway ``$GROK_HOME`` at ``dest`` without the unreachable MCP servers."""
    src = source or _grok_home()
    dest.mkdir(parents=True, exist_ok=True)
    try:
        text = (src / "config.toml").read_text(encoding="utf-8")
    except OSError:
        text = ""
    (dest / "config.toml").write_text(filter_grok_config_text(text, drop), encoding="utf-8")
    for extra in ("auth.json", "mcp_credentials.json", "agent_id"):
        try:
            shutil.copyfile(src / extra, dest / extra)
        except OSError:
            pass
    return dest


def _build_grok_read_argv(executable: str, req: AgentRequest) -> list[str]:
    """Build Grok Build argv for read mode; structured JSON mode avoids prose/JSON mixups."""
    if req.output_schema is not None:
        schema_json = json.dumps(req.output_schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        argv = [executable, "--output-format", "json", "--json-schema", schema_json]
    else:
        argv = [executable, "--output-format", "plain"]
    if req.model:
        argv += ["-m", req.model]
    if req.output_schema is not None:
        effort = _effort_cli_token(req.effort)
        if effort:
            argv += ["--reasoning-effort", effort]
    return argv


def _grok_structured_output_is_incomplete(parsed: dict[str, Any], structured: Any) -> bool:
    """Fail closed unless the envelope's `text` confirms `structuredOutput` (USR-537).

    Grok's JSON envelope has both a user-facing `text` and `structuredOutput`, and
    the latter can validate while the agent is still reading. The only evidence of
    a completed response is a JSON object in `text` semantically equal to it;
    progress prose, a missing `text` or a divergent verdict is not final.
    """
    text = parsed.get("text")
    if not isinstance(text, str):
        return True
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            candidate, _end = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if candidate == structured:
            return False
    return True


def _parse_grok_structured_read(
    req: AgentRequest,
    output_text: str,
    stderr: str,
    returncode: int,
    duration: float,
    diag: dict[str, Any],
) -> AgentResult:
    """Extract schema-constrained JSON output and telemetry from `grok --output-format json`."""
    parsed = _parse_json_object(output_text)
    if parsed is None:
        if returncode != 0:
            combined = f"{output_text}\n{stderr}"
            return AgentResult(
                ok=False, text=redact_secrets(output_text or stderr.strip()), harness="grok",
                model=req.model, duration_s=duration,
                error_kind=_classify_error(combined), reset_at=_extract_reset_at(combined), **diag,
            )
        return AgentResult(ok=True, text=output_text, harness="grok", model=req.model, duration_s=duration, **diag)

    is_error = parsed.get("type") == "error"
    structured = parsed.get("structuredOutput") if "structuredOutput" in parsed else parsed.get("structured_output")
    structured_incomplete = (
        _grok_structured_output_is_incomplete(parsed, structured)
        if structured is not None and not is_error else False
    )
    if structured is not None and not is_error:
        result_text = json.dumps(structured, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    else:
        result_text = str(parsed.get("message" if is_error else "text") or "")
    usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else None
    cost_raw = parsed.get("total_cost_usd")
    cost_usd = float(cost_raw) if isinstance(cost_raw, (int, float)) and not isinstance(cost_raw, bool) else None
    reported_model, reported_effort = _grok_reported_identity(parsed)
    model = _prefer_reported(reported_model, req.model)
    model_source = "provider_reported" if reported_model else ("explicit_request" if req.model else "harness_default")
    effort = _prefer_reported(reported_effort, req.effort)
    if returncode != 0 or is_error:
        combined = f"{result_text if is_error else ''}\n{stderr}"
        return AgentResult(
            ok=False, text=redact_secrets(result_text or stderr.strip()), harness="grok",
            model=model, model_source=model_source, effort=effort,
            duration_s=duration, usage=usage, cost_usd=cost_usd,
            error_kind=_classify_error(combined), reset_at=_extract_reset_at(combined), **diag,
        )
    return AgentResult(
        ok=True, text=redact_secrets(result_text), harness="grok",
        model=model, model_source=model_source, effort=effort,
        duration_s=duration, usage=usage, cost_usd=cost_usd,
        structured_output_incomplete=structured_incomplete, **diag,
    )


def _run_grok(req: AgentRequest) -> AgentResult:
    executable = find_grok_binary()
    if not executable:
        return AgentResult(
            ok=False, text="Grok executable not found on PATH or known install locations.",
            harness="grok", model=req.model, duration_s=0.0, error_kind="not_installed",
        )
    if req.mode == "write":
        return _run_grok_write(req, executable)
    # Read mode: one-shot prompt-file call (plain text by default, or JSON schema when requested).
    # USR-271: optional MCP servers that are down are left out of a throwaway $GROK_HOME.
    argv = _build_grok_read_argv(executable, req)
    dropped, mcp_reasons = check_grok_optional_mcp_servers()
    env: Optional[dict[str, str]] = None
    isolated: Optional[Path] = None
    if dropped:
        logger.warning("[MCP] Grok read launched without unavailable MCP server(s): %s", "; ".join(mcp_reasons))
        try:
            isolated = prepare_isolated_grok_home(dropped, Path(tempfile.mkdtemp(prefix="grok_read_home_")))
            env = {**os.environ, "GROK_HOME": str(isolated)}
        except OSError as exc:
            logger.warning("[MCP] could not build an isolated GROK_HOME (%s); running with the user config", exc)
    try:
        try:
            # Windows limits argv length; keep private prompt contents off process listings.
            with probe_sandbox(prefix="grok_read_prompt_") as directory:
                prompt_file = directory / "prompt.txt"
                prompt_file.write_bytes(req.prompt.encode("utf-8"))
                res = _run_bounded(
                    [*argv, "--prompt-file", str(prompt_file)],
                    cwd=req.cwd, timeout_s=req.timeout_s, env=env,
                    capabilities=tuple(req.capabilities),
                    process_harness=req.harness,
                )
        except OSError as exc:
            return AgentResult(
                ok=False, text=redact_secrets(str(exc)), harness="grok", model=req.model,
                duration_s=0.0, error_kind="crash",
            )
    finally:
        if isolated is not None:
            shutil.rmtree(isolated, ignore_errors=True)
    if res.timed_out:
        partial = redact_secrets(f"{res.stdout}\n{res.stderr}".strip())
        mcp_hit = bool(_GROK_MCP_FAILURE_PATTERN.search(partial)) or (bool(dropped) and env is None)
        return AgentResult(
            ok=False,
            text=("mcp_unavailable: " if mcp_hit else "") + f"timed out after {req.timeout_s}s"
            + (f": {partial}" if partial else ""),
            harness="grok", model=req.model,
            duration_s=res.duration_s, error_kind="harness_infra_error" if mcp_hit else "timeout",
            stderr_tail=_stderr_tail(res.stderr),
        )
    duration = res.duration_s
    output_text = (res.stdout or "").strip()
    stderr = res.stderr or ""
    diag: dict[str, Any] = {"exit_code": res.returncode, "stderr_tail": _stderr_tail(stderr)}
    if _GROK_MCP_FAILURE_PATTERN.search(f"{output_text}\n{stderr}") and (res.returncode != 0 or not output_text):
        # Infrastructure failure, never a verdict: no review text is returned (USR-271).
        return AgentResult(
            ok=False, text="mcp_unavailable: " + redact_secrets(stderr.strip() or output_text)[:500],
            harness="grok", model=req.model, duration_s=duration, error_kind="harness_infra_error", **diag,
        )
    if req.output_schema is not None:
        return _parse_grok_structured_read(req, output_text, stderr, res.returncode, duration, diag)
    if res.returncode != 0 and not output_text:
        combined = f"{output_text}\n{stderr}"
        return AgentResult(
            ok=False, text="", harness="grok", model=req.model, duration_s=duration,
            error_kind=_classify_error(combined), reset_at=_extract_reset_at(combined), **diag,
        )
    return AgentResult(ok=True, text=output_text, harness="grok", model=req.model, duration_s=duration, **diag)


# Printed by the CLI when the language server is unreachable (USR-230). The preflight below refuses
# to spawn when the variable itself is missing; this marker still classifies a server that is down.
_ANTIGRAVITY_LS_ENV = "ANTIGRAVITY_LS_ADDRESS"
# cmd.exe and a `.bat` `%*` wrapper raise WinError 206 once the command line reaches this length.
_MAX_ARGV_CHARS = 8191
# `agentapi.bat` forwards `%*` through cmd.exe, which cuts the argument at a newline, expands `%VAR%`
# and executes metacharacters. The wrapper also expands into a longer line (interpreter path).
_BATCH_UNSAFE_CHARS = frozenset('\r\n"%!&|<>^()')
_BATCH_EXPANSION_MARGIN = 512
ANTIGRAVITY_PROMPT_UNDELIVERABLE = "antigravity_prompt_undeliverable"


def _command_line_chars(argv: list[str]) -> int:
    """Characters of the command line Windows builds for `argv` (quotes included)."""
    if not argv:
        return 0
    return len(subprocess.list2cmdline(argv))


def _antigravity_env_names() -> tuple[str, ...]:
    from core.line.agent_env import RUNNER_SCOPED_ENV

    return RUNNER_SCOPED_ENV["antigravity"]


def _missing_antigravity_env() -> list[str]:
    """Scoped names that are absent or blank. The CLI is not started when this is non-empty."""
    missing: list[str] = []
    for name in _antigravity_env_names():
        if not os.environ.get(name, "").strip():
            missing.append(name)
    return missing


def _antigravity_unavailable(req: AgentRequest, missing: list[str]) -> AgentResult:
    detail = "; ".join(f"{name} is not set" for name in missing)
    return AgentResult(
        ok=False,
        text=redact_secrets(f"Antigravity harness unavailable: {detail}; the call did not run."),
        harness="antigravity",
        model=req.model,
        duration_s=0.0,
        error_kind="crash",
    )


# `new-conversation` returns an id or a creation ack. Headless review must not treat that as a verdict.
ANTIGRAVITY_HEADLESS_REVIEW_UNSUPPORTED = "antigravity_headless_review_unsupported"
_ANTIGRAVITY_POLL_INTERVAL_S = 0.25
_ANTIGRAVITY_ID_KEYS = {"id", "conversation_id", "conversationid", "thread_id", "threadid"}
_ANTIGRAVITY_ACK_KEYS = {"status", "state", "ok", "created", "accepted", "queued"}
_ANTIGRAVITY_BODY_KEYS = ("text", "content", "message", "response", "output")
_ANTIGRAVITY_NONTERMINAL = frozenset({
    "created", "queued", "pending", "accepted", "started", "running", "submitted", "in_progress",
})
_ANTIGRAVITY_TERMINAL = frozenset({
    "completed", "complete", "done", "finished", "succeeded", "success",
})
_ANTIGRAVITY_FAILED = frozenset({"failed", "error", "cancelled", "canceled"})
_ANTIGRAVITY_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ANTIGRAVITY_ID_LINE = re.compile(
    r"(?is)^(?:conversation[_\s-]?id|thread[_\s-]?id|id)\s*[:=]\s*(\S+)\s*$"
)
_ANTIGRAVITY_ACK_LINE = re.compile(
    r"(?is)^(?:new\s+)?conversation\s+(?:was\s+)?(?:created|started|queued|accepted|submitted)\b"
    r"(?:\s+successfully\b)?(?:\s+with\s+id\b)?[.!:\s#-]*(?P<id>\S+)?\s*$"
)
_ANTIGRAVITY_NON_VERDICT_LABEL = {
    "empty": "empty output",
    "id": "only a conversation id",
    "ack": "only a creation acknowledgement",
}


def antigravity_verdict_wait(executable: Optional[str] = None) -> str:
    """How this CLI waits for a finished conversation: ``unsupported``, ``block`` or ``poll``.

    The adapter only runs ``new-conversation``. That process exits on creation. The CLI's
    read verb, ``get-conversation-metadata``, has not been validated as a source of a terminal
    state and final text. A host or a test that grows a real wait replaces this function.
    ``executable`` is accepted so a future probe can look at one binary; it is unused today.
    """
    del executable
    return "unsupported"


def antigravity_headless_review_supported() -> bool:
    """True when a headless review can block or poll until the conversation is terminal."""
    return antigravity_verdict_wait(None) in {"block", "poll"}


def _antigravity_clock() -> float:
    return time.monotonic()


def _antigravity_sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def _antigravity_json_object(text: str) -> Optional[dict[str, Any]]:
    if not text.startswith("{"):
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _antigravity_status(payload: dict[str, Any]) -> str:
    raw = payload.get("status", payload.get("state", ""))
    return str(raw or "").strip().lower()


def _antigravity_string_body(payload: dict[str, Any]) -> str:
    folded = {key.lower(): value for key, value in payload.items()}
    for key in _ANTIGRAVITY_BODY_KEYS:
        value = folded.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def antigravity_conversation_id(raw: str) -> Optional[str]:
    """Id carried by an ack, or None when the output is not an envelope."""
    stripped = (raw or "").strip()
    if _ANTIGRAVITY_UUID.fullmatch(stripped):
        return stripped
    id_line = _ANTIGRAVITY_ID_LINE.fullmatch(stripped)
    if id_line:
        return id_line.group(1)
    ack_line = _ANTIGRAVITY_ACK_LINE.fullmatch(stripped)
    if ack_line and ack_line.group("id"):
        return ack_line.group("id").strip(".,;")
    payload = _antigravity_json_object(stripped)
    if payload is None:
        return None
    return _antigravity_payload_id(payload)


def _antigravity_payload_id(payload: dict[str, Any]) -> Optional[str]:
    for key, value in payload.items():
        if key.lower() in _ANTIGRAVITY_ID_KEYS and isinstance(value, str) and value.strip():
            return value.strip()
    for value in payload.values():
        if isinstance(value, dict):
            nested = _antigravity_payload_id(value)
            if nested:
                return nested
    return None


def _antigravity_ack_only(payload: dict[str, Any]) -> bool:
    """True when nothing in the envelope is more than an id, an ack flag or an ack sentence."""
    for key, value in payload.items():
        if key.lower() in _ANTIGRAVITY_ID_KEYS | _ANTIGRAVITY_ACK_KEYS:
            continue
        if isinstance(value, dict) and _antigravity_ack_only(value):
            continue
        if isinstance(value, str) and (not value.strip() or _ANTIGRAVITY_ACK_LINE.fullmatch(value.strip())):
            continue
        return False
    return True


def antigravity_terminal_text(raw: str) -> Optional[str]:
    """Final conversation text. None for empty output, an id, or a creation ack.

    A JSON review document (for example a ``verdict`` object) is returned whole.
    A status envelope returns its body only when the status is already terminal.
    Partial text attached to ``running`` or ``created`` is not a verdict. Neither is a JSON
    envelope that carries an error, only acknowledges the creation, or pairs a conversation
    id with a message without a terminal status.
    """
    stripped = (raw or "").strip()
    if not stripped:
        return None
    if _ANTIGRAVITY_UUID.fullmatch(stripped) or _ANTIGRAVITY_ID_LINE.fullmatch(stripped):
        return None
    if _ANTIGRAVITY_ACK_LINE.fullmatch(stripped):
        return None
    payload = _antigravity_json_object(stripped)
    if payload is None:
        return stripped
    status = _antigravity_status(payload)
    body = _antigravity_string_body(payload)
    if status in _ANTIGRAVITY_NONTERMINAL or status in _ANTIGRAVITY_FAILED or payload.get("error"):
        return None
    if _ANTIGRAVITY_ACK_LINE.fullmatch(body):
        return None
    if status in _ANTIGRAVITY_TERMINAL:
        return body or None
    if _antigravity_ack_only(payload):
        return None
    meaningful = {key.lower() for key in payload}
    if meaningful <= (_ANTIGRAVITY_ID_KEYS | _ANTIGRAVITY_ACK_KEYS | set(_ANTIGRAVITY_BODY_KEYS)):
        if meaningful & _ANTIGRAVITY_ID_KEYS:
            return None
        return body or stripped
    return stripped


def _antigravity_non_verdict_kind(raw: str) -> str:
    stripped = (raw or "").strip()
    if not stripped:
        return "empty"
    if _ANTIGRAVITY_UUID.fullmatch(stripped) or _ANTIGRAVITY_ID_LINE.fullmatch(stripped):
        return "id"
    payload = _antigravity_json_object(stripped)
    if payload is not None:
        if _antigravity_status(payload) in _ANTIGRAVITY_NONTERMINAL:
            return "ack"
        if {key.lower() for key in payload} <= _ANTIGRAVITY_ID_KEYS:
            return "id"
    return "ack"


def _antigravity_non_verdict_result(
    req: AgentRequest,
    tier: str,
    raw: str,
    duration: float,
    diag: dict[str, Any],
) -> AgentResult:
    kind = _antigravity_non_verdict_kind(raw)
    label = _ANTIGRAVITY_NON_VERDICT_LABEL[kind]
    detail = (
        f"{ANTIGRAVITY_HEADLESS_REVIEW_UNSUPPORTED}: Antigravity returned {label} "
        "and no final conversation text. This CLI does not wait for a terminal verdict, "
        "so the output is not a review result."
    )
    snippet = redact_secrets(raw).strip()
    if snippet:
        detail = f"{detail} Output: {snippet[:500]}"
    return AgentResult(
        ok=False, text=detail, harness="antigravity", model=tier, duration_s=duration,
        error_kind="harness_infra_error", **diag,
    )


def _antigravity_poll_once(
    executable: str,
    conversation_id: str,
    *,
    cwd: Path,
    timeout_s: float,
    capabilities: tuple[str, ...],
    process_harness: str,
) -> tuple[str, str]:
    """One status read: ``(state, text)``. The shipped CLI has no status verb.

    ``poll`` mode is the only caller. The default answers ``unsupported`` immediately
    so a missing verb cannot burn ``timeout_s``. A CLI that grows a status command
    replaces this function; tests do the same.
    """
    del executable, conversation_id, cwd, timeout_s, capabilities, process_harness
    return "unsupported", ""


def _await_antigravity_poll(
    req: AgentRequest,
    executable: str,
    conversation_id: str,
    *,
    tier: str,
    elapsed_s: float,
    diag: dict[str, Any],
) -> AgentResult:
    """Poll until a terminal state, the status verb is missing, or ``req.timeout_s`` elapses.

    Text observed while the state is still running is discarded. The caller receives
    conversation text only from a terminal state.
    """
    budget = max(0.0, float(req.timeout_s) - max(0.0, elapsed_s))
    started = _antigravity_clock()
    deadline = started + budget

    def _duration() -> float:
        return round(max(0.0, elapsed_s) + max(0.0, _antigravity_clock() - started), 3)

    while True:
        remaining = deadline - _antigravity_clock()
        if remaining <= 0:
            return AgentResult(
                ok=False,
                text=f"timed out after {req.timeout_s}s waiting for the Antigravity conversation to finish",
                harness="antigravity", model=tier, duration_s=float(req.timeout_s), error_kind="timeout",
                **diag,
            )
        state, text = _antigravity_poll_once(
            executable, conversation_id, cwd=req.cwd, timeout_s=remaining,
            capabilities=tuple(req.capabilities), process_harness=req.harness,
        )
        normalized = (state or "").strip().lower()
        if normalized == "unsupported":
            return _antigravity_non_verdict_result(req, tier, text or conversation_id, _duration(), diag)
        if normalized in _ANTIGRAVITY_FAILED:
            detail = redact_secrets(text).strip()
            message = (
                f"{ANTIGRAVITY_HEADLESS_REVIEW_UNSUPPORTED}: Antigravity conversation ended in "
                f"{normalized} without a review verdict."
            )
            if detail:
                message = f"{message} Output: {detail[:500]}"
            return AgentResult(
                ok=False, text=message, harness="antigravity", model=tier, duration_s=_duration(),
                error_kind="harness_infra_error", **diag,
            )
        if normalized in _ANTIGRAVITY_TERMINAL:
            body = antigravity_terminal_text(text)
            if not body:
                return _antigravity_non_verdict_result(req, tier, text, _duration(), diag)
            return AgentResult(
                ok=True, text=redact_secrets(body), harness="antigravity", model=tier,
                duration_s=_duration(), **diag,
            )
        # Still running: the snapshot's text is not the verdict, whatever it says.
        _antigravity_sleep(min(_ANTIGRAVITY_POLL_INTERVAL_S, remaining))


def build_antigravity_argv(executable: str, model: str, prompt: str) -> list[str]:
    """Argv for one read-only conversation.

    `agentapi new-conversation` accepts the prompt only as its positional argument: it has no
    `--prompt-file` flag and does not read stdin. Check `antigravity_prompt_block` before spawning.
    """
    return [executable, "new-conversation", f"--model={model}", prompt]


def antigravity_prompt_block(argv: list[str]) -> Optional[str]:
    """Why the prompt (last element of `argv`) cannot reach the CLI intact, or None when it can (USR-582)."""
    executable, prompt = argv[0], argv[-1]
    batch = executable.lower().endswith((".bat", ".cmd"))
    if prompt.startswith("-"):
        return "it starts with '-' and would be read as a flag"
    if "\0" in prompt:
        return "it contains a NUL character"
    if batch and _BATCH_UNSAFE_CHARS.intersection(prompt):
        return "it contains line breaks or cmd.exe metacharacters that the batch wrapper would alter"
    limit = _MAX_ARGV_CHARS - (_BATCH_EXPANSION_MARGIN if batch else 0)
    if _command_line_chars(argv) >= limit:
        return f"the command line would reach the {limit} character limit"
    return None


def _antigravity_result(
    req: AgentRequest, tier: str, res: BoundedProcessResult, *, executable: str,
) -> AgentResult:
    if res.timed_out:
        partial = redact_secrets(f"{res.stdout}\n{res.stderr}".strip())
        return AgentResult(
            ok=False, text=f"timed out after {req.timeout_s}s" + (f": {partial}" if partial else ""),
            harness="antigravity", model=tier,
            duration_s=res.duration_s, error_kind="timeout",
            stderr_tail=_stderr_tail(res.stderr),
        )
    duration = res.duration_s
    output_text = (res.stdout or "").strip()
    stderr = res.stderr or ""
    diag: dict[str, Any] = {"exit_code": res.returncode, "stderr_tail": _stderr_tail(stderr)}
    if res.returncode != 0:
        # USR-230: the CLI writes its errors to STDOUT, so a non-zero exit is a failure even when stdout
        # holds text; that text is diagnostic output, never a verdict. Keep it (redacted) for diagnosis.
        combined = f"{output_text}\n{stderr}"
        failure_text = redact_secrets(output_text)
        if _ANTIGRAVITY_LS_ENV in combined:
            # No language server behind the CLI: the harness is unavailable on this host. `crash` is the
            # kind routing records as a short cooldown, so the router stops re-electing it for review.
            failure_text = (
                f"Antigravity harness unavailable: language server not reachable ({_ANTIGRAVITY_LS_ENV} "
                f"is not set); the call did not run."
                + (f" Output: {failure_text}" if failure_text else "")
            )
            return AgentResult(
                ok=False, text=failure_text, harness="antigravity", model=tier, duration_s=duration,
                error_kind="crash", **diag,
            )
        return AgentResult(
            ok=False, text=failure_text, harness="antigravity", model=tier, duration_s=duration,
            error_kind=_classify_error(combined), reset_at=_extract_reset_at(combined), **diag,
        )
    body = antigravity_terminal_text(output_text)
    if body is None and antigravity_verdict_wait(executable) == "poll":
        conversation_id = antigravity_conversation_id(output_text)
        if conversation_id:
            return _await_antigravity_poll(
                req, executable, conversation_id, tier=tier, elapsed_s=duration, diag=diag,
            )
    if body is None:
        return _antigravity_non_verdict_result(req, tier, output_text, duration, diag)
    return AgentResult(
        ok=True, text=redact_secrets(body), harness="antigravity", model=tier,
        duration_s=duration, **diag,
    )


def _run_antigravity(req: AgentRequest) -> AgentResult:
    # Read-only: `run_agent` refuses `write` via HARNESS_CAPABILITIES before reaching this runner.
    missing = _missing_antigravity_env()
    if missing:
        return _antigravity_unavailable(req, missing)
    executable = find_antigravity_binary()
    if not executable:
        return AgentResult(
            ok=False, text="Antigravity executable/agentapi not found on PATH or known install locations.",
            harness="antigravity", model=req.model, duration_s=0.0, error_kind="not_installed",
        )
    tier = req.model or "flash"
    argv = build_antigravity_argv(executable, tier, req.prompt)
    blocked = antigravity_prompt_block(argv)
    if blocked:
        # This rung cannot take this prompt: `harness_infra_error` lets the cascade move on.
        return AgentResult(
            ok=False,
            text=(
                f"{ANTIGRAVITY_PROMPT_UNDELIVERABLE}: agentapi takes the prompt only as a command "
                f"line argument and {blocked}; the call did not run."
            ),
            harness="antigravity", model=tier, duration_s=0.0, error_kind="harness_infra_error",
        )
    try:
        res = _run_bounded(
            argv,
            input_text=None,
            cwd=req.cwd,
            timeout_s=req.timeout_s,
            capabilities=tuple(req.capabilities),
            process_harness=req.harness,
        )
    except OSError as exc:
        return AgentResult(
            ok=False, text=redact_secrets(str(exc)), harness="antigravity", model=req.model,
            duration_s=0.0, error_kind="crash",
        )
    return _antigravity_result(req, tier, res, executable=executable)


_DEFAULT_OPENROUTER_MODEL = resolve_model("distill.openrouter")  # USR-185: from the model registry
_OPENROUTER_MAX_TOKENS = 4096


def _openrouter_reasoning_enabled() -> bool:
    """Reasoning is OFF by default; DARKFAC_OPENROUTER_REASONING=on|true|1 re-enables it."""
    return os.environ.get("DARKFAC_OPENROUTER_REASONING", "").strip().lower() in {"on", "true", "1"}


_OPENROUTER_WRITE_PROMPT_APPENDIX = (
    "\n\n====================================================================\n"
    "INSTRUCAO DE MODIFICACAO DE CODIGO (OPENROUTER WRITE MODE):\n"
    "Para criar ou modificar arquivos no workspace (req.cwd), produza as alteracoes usando\n"
    "blocos de codigo markdown com o caminho relativo do arquivo no formato:\n"
    "```file:caminho/do/arquivo.ext\n"
    "<conteudo completo do arquivo>\n"
    "```\n"
    "ou para substituicao cirurgica:\n"
    "```patch:caminho/do/arquivo.ext\n"
    "<<<<<<< SEARCH\n"
    "<conteudo original exato>\n"
    "=======\n"
    "<novo conteudo>\n"
    ">>>>>>> REPLACE\n"
    "```\n"
    "Voce pode criar ou editar multiplos arquivos. Nao produza codigo fora desses blocos.\n"
    "====================================================================\n"
)


def _apply_openrouter_write_blocks(text: str, cwd: Path) -> list[str]:
    """Parse and apply ```file:path and ```patch:path blocks from model text to cwd."""
    modified_paths: list[str] = []
    # 1. Match ```file:path\ncontent```
    file_pattern = re.compile(r"```file:([^\n\r]+)[\r\n]+(.*?)```", re.DOTALL)
    for match in file_pattern.finditer(text):
        rel_path = match.group(1).strip()
        content = match.group(2)
        if content.startswith("\n"):
            content = content[1:]
        target = (cwd / rel_path).resolve()
        if not str(target).startswith(str(cwd.resolve())):
            logger.warning("Refusing path outside workspace: %s", rel_path)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        modified_paths.append(rel_path)

    # 2. Match ```patch:path\n<<<<<<< SEARCH...=======...>>>>>>> REPLACE```
    patch_pattern = re.compile(r"```patch:([^\n\r]+)[\r\n]+(.*?)```", re.DOTALL)
    for match in patch_pattern.finditer(text):
        rel_path = match.group(1).strip()
        body = match.group(2)
        target = (cwd / rel_path).resolve()
        if not str(target).startswith(str(cwd.resolve())) or not target.exists():
            continue
        search_part, _, replace_part = body.partition("=======")
        if "<<<<<<< SEARCH" in search_part and ">>>>>>> REPLACE" in replace_part:
            search_str = search_part.split("<<<<<<< SEARCH", 1)[1]
            if search_str.startswith("\r\n"):
                search_str = search_str[2:]
            elif search_str.startswith("\n"):
                search_str = search_str[1:]
            if search_str.endswith("\r\n"):
                search_str = search_str[:-2]
            elif search_str.endswith("\n"):
                search_str = search_str[:-1]

            replace_str = replace_part.split(">>>>>>> REPLACE", 1)[0]
            if replace_str.startswith("\r\n"):
                replace_str = replace_str[2:]
            elif replace_str.startswith("\n"):
                replace_str = replace_str[1:]
            if replace_str.endswith("\r\n"):
                replace_str = replace_str[:-2]
            elif replace_str.endswith("\n"):
                replace_str = replace_str[:-1]

            try:
                original = target.read_text(encoding="utf-8")
                if search_str in original:
                    target.write_text(original.replace(search_str, replace_str, 1), encoding="utf-8")
                    modified_paths.append(rel_path)
            except Exception as exc:
                logger.warning("Failed applying patch to %s: %s", rel_path, exc)

    return modified_paths


def resolve_call_ticket_id(req: AgentRequest) -> str | None:
    """Ticket stamped on the request, else ``DARKFAC_TICKET_ID``. Absent stays null.

    The prompt and the model text are not read.
    """
    from core.execution.providers import explicit_ticket_id

    return explicit_ticket_id(req.ticket_id)


def _finish_reason(response: Any) -> str | None:
    metadata = getattr(response, "metadata", None) or {}
    if not isinstance(metadata, dict):
        return None
    finish = metadata.get("finish_reason")
    if not isinstance(finish, str):
        return None
    text = finish.strip()
    return text or None


def _completion_tokens(response: Any) -> int | None:
    raw = getattr(response, "tokens_completion", None)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _openrouter_truncated(response: Any) -> bool:
    """Length stop or a completion at the paid ceiling, including a provider stamp."""
    from core.execution.providers import completion_truncated

    derived = completion_truncated(
        finish_reason=_finish_reason(response),
        completion_tokens=_completion_tokens(response),
    )
    return bool(getattr(response, "truncated", False)) or derived


def _changed_paths(cwd: Path | str | None) -> set[str]:
    """Paths git reports as changed in ``cwd``; empty when git cannot answer."""
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain"], cwd=cwd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    return {line[3:].strip() for line in res.stdout.splitlines() if len(line) > 3}


def _run_openrouter_agent(req: AgentRequest, model: str) -> Optional[AgentResult]:
    """Write mode through the Codex CLI agent loop billed to OpenRouter.

    A single completion cannot read the worktree, so it edited nothing. The agent reads files
    and applies patches itself. None when the CLI or the key is missing: the caller falls back.
    """
    from core.execution.providers import get_openrouter_api_key

    key = get_openrouter_api_key()
    if not key or not find_codex_binary():
        return None
    if "/" not in model:  # nome do registro: o gateway exige "fornecedor/modelo"
        try:
            from core.models.registry import gateway_id

            model = gateway_id(model)
        except Exception:  # noqa: BLE001 - sem id de gateway nao ha agente; o chamador usa a resposta unica
            return None
    before = _changed_paths(req.cwd)
    result = _run_codex(req, gateway_model=model, env={**os.environ, "OPENROUTER_API_KEY": key})
    edited = _changed_paths(req.cwd) - before
    logger.info("OpenRouter agent write mode changed %d files", len(edited))
    from core.line.routing import record_openrouter_edits  # local import: routing imports agent_cli

    record_openrouter_edits(len(edited))
    # `run_agent` grava este resultado no ModelUsageLedger com `ticket_id` e `cost_usd`: sem custo aqui o
    # teto por execucao (`run_caps.openrouter_usd`) nao enxerga o gasto do agente.
    return result.model_copy(update={
        "harness": "openrouter",
        "model": model,
        "cost_usd": _openrouter_agent_cost(result, model),
        "cost_is_measured": False,
    })


def _openrouter_agent_cost(result: AgentResult, model: str) -> Optional[float]:
    """Estimated dollars of an agent run from its token usage and the registry price; None if unpriced.

    Cached input tokens are already inside `input_tokens` and are charged as normal input (conservative).
    """
    from core.execution.providers import priced_openrouter_cost

    usage = result.usage or {}

    def _tokens(*names: str) -> int:
        for name in names:
            value = usage.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return int(value)
        return 0

    prompt_tokens = _tokens("input_tokens", "prompt_tokens")
    completion_tokens = _tokens("output_tokens", "completion_tokens")
    cost = priced_openrouter_cost(model, prompt_tokens, completion_tokens) if (prompt_tokens or completion_tokens) else None
    if cost is None:
        logger.warning("OpenRouter agent cost unknown for model=%s (no usage or no price); recorded as null", model)
    return cost


def _run_openrouter(req: AgentRequest) -> AgentResult:
    # OpenRouter gateway runner supporting read and write (via patch application) modes
    from core.execution.providers import OpenRouterModelProvider  # local import: keeps agent_cli import-light

    model_raw = req.model or os.environ.get("DARKFAC_OPENROUTER_CHEAP_MODEL") or _DEFAULT_OPENROUTER_MODEL
    try:
        from core.models.registry import gateway_id

        model = gateway_id(model_raw)
    except Exception:
        try:
            model = resolve_model(model_raw)
        except Exception:
            model = model_raw
    if req.mode == "write":
        agent_result = _run_openrouter_agent(req, model)
        if agent_result is not None:
            return agent_result
    provider = OpenRouterModelProvider()
    start = time.perf_counter()
    prompt = req.prompt + _OPENROUTER_WRITE_PROMPT_APPENDIX if req.mode == "write" else req.prompt
    reasoning = {"effort": "low"} if model.startswith("anthropic/") else None
    if model.startswith("deepseek/") and not _openrouter_reasoning_enabled():
        reasoning = {"enabled": False}
    try:
        # Reasoning models (deepseek-v4.1-flash) can spend the whole completion
        # budget thinking and return `content: null` (finish_reason=length), even
        # at 16384 tokens. Disabling reasoning fixes it (1.5k tokens, valid JSON),
        # so 4096 is ample; raising max_tokens does not help.
        response = provider.generate(
            prompt,
            model=model,
            max_tokens=_OPENROUTER_MAX_TOKENS,
            reasoning=reasoning,
            ticket_id=resolve_call_ticket_id(req),
        )
    except Exception as exc:  # network/auth/model errors all surface here
        duration = round(time.perf_counter() - start, 3)
        message = str(exc)
        return AgentResult(
            ok=False, text=message, harness="openrouter", model=model, duration_s=duration,
            error_kind=_classify_error(message), reset_at=_extract_reset_at(message),
        )
    duration = round(time.perf_counter() - start, 3)
    usage = {
        "prompt_tokens": response.tokens_prompt,
        "completion_tokens": response.tokens_completion,
        "total_tokens": response.total_tokens,
    }
    cost_usd = response.measured_cost if response.is_measured else response.estimated_cost
    response_metadata = getattr(response, "metadata", None)
    metadata = response_metadata if isinstance(response_metadata, dict) else {}
    reported_effort = metadata.get("reasoning_effort") or metadata.get("effort")
    if not (response.text or "").strip():
        logger.warning(
            "openrouter empty content: model=%s completion_tokens=%s max_tokens=%s%s",
            model, response.tokens_completion, _OPENROUTER_MAX_TOKENS,
            " (finish_reason=length or completion at the ceiling)" if _openrouter_truncated(response) else "",
        )
    if req.mode == "write":
        modified_files = _apply_openrouter_write_blocks(response.text or "", req.cwd)
        logger.info("OpenRouter write mode applied edits to %d files: %s", len(modified_files), modified_files)
        from core.line.routing import record_openrouter_edits  # local import: routing imports agent_cli

        record_openrouter_edits(len(modified_files))
        if not modified_files and not (response.text or "").strip():
            logger.warning("OpenRouter write mode produced no file edits and empty text")
    return AgentResult(
        ok=True, text=response.text or "", harness="openrouter", model=response.model,
        model_source="provider_reported" if response.model else "gateway_request",
        effort=str(reported_effort) if reported_effort else None,
        duration_s=duration, usage=usage, cost_usd=cost_usd,
        cost_is_measured=response.is_measured,
        finish_reason=_finish_reason(response),
        truncated=_openrouter_truncated(response),
        execution_parameters={
            "gateway_model": model,
            "max_tokens": _OPENROUTER_MAX_TOKENS,
            "reasoning": reasoning or {},
        },
    )


_HARNESS_RUNNERS: dict[str, Callable[[AgentRequest], AgentResult]] = {
    "claude": _run_claude,
    "codex": _run_codex,
    "grok": _run_grok,
    "antigravity": _run_antigravity,
    "openrouter": _run_openrouter,
}

_HARNESS_PROVIDER = {
    "claude": "anthropic",
    "codex": "openai",
    "grok": "xai",
    "antigravity": "google",
    "openrouter": "openrouter",
}


def _unsupported_mode_result(harness: str, req: AgentRequest) -> AgentResult:
    """Refusal for a mode the harness does not declare; no binary is looked up or spawned."""
    declared = sorted(HARNESS_CAPABILITIES.get(harness, frozenset()))
    detail = "read-only" if declared == ["read"] else f"capabilities: {', '.join(declared) or 'none'}"
    return AgentResult(
        ok=False,
        text=f"Harness '{harness}' does not support '{req.mode}' mode ({detail}).",
        harness=harness, model=req.model, duration_s=0.0, error_kind="unsupported_mode",
    )


def _cancelled_result(req: AgentRequest, duration_s: float) -> AgentResult:
    return AgentResult(
        ok=False,
        text="agent call aborted: the run was cancelled (owner_cancelled)",
        harness=req.harness,
        model=req.model,
        duration_s=duration_s,
        error_kind="cancelled",
    )


def run_agent(req: AgentRequest) -> AgentResult:
    """Run a single agent-CLI invocation and return a normalized result."""
    harness = req.harness.lower().strip()
    runner = _HARNESS_RUNNERS.get(harness)
    if runner is None:
        return AgentResult(
            ok=False,
            text=f"Unsupported harness '{req.harness}'. Supported: {', '.join(sorted(_HARNESS_RUNNERS))}",
            harness=req.harness, model=req.model, duration_s=0.0, error_kind="not_installed",
        )
    if not supports(harness, req.mode):
        return _unsupported_mode_result(harness, req)
    token = cancellation.current_token()
    if token is not None and token.refresh():
        return _cancelled_result(req, 0.0)
    started_at = datetime.now(timezone.utc)
    res = runner(req)
    finished_at = datetime.now(timezone.utc)
    if res.cost_usd is not None and res.cost_is_measured is None:
        # Claude/Codex/Grok CLI costs come from their provider result payload. OpenRouter's two
        # adapters set this field explicitly because one path is price-derived.
        res = res.model_copy(update={"cost_is_measured": True})
    if token is not None and token.is_cancelled():
        # The runner's own verdict (partial output, a crash from the kill) is meaningless: the owner
        # cancelled the run, so the call is reported as `cancelled` and nothing downstream retries it.
        res = _cancelled_result(req, res.duration_s)
    # Read mode exists to *return text* (grill/planning/review answers), so an
    # "ok" result with none is a failure to retry, not a success to parse. Write
    # mode legitimately edits files and may print nothing.
    if res.ok and req.mode == "read" and not (res.text or "").strip():
        logger.warning("Harness %s returned no text for a successful read call; classifying as empty_output", harness)
        res = res.model_copy(update={"ok": False, "error_kind": "empty_output"})

    execution_parameters = dict(res.execution_parameters)
    execution_parameters.setdefault("requested_model", req.model)
    execution_parameters.setdefault("requested_effort", req.effort)
    execution_parameters.setdefault(
        "reasoning", {"effort": req.effort} if req.effort else {},
    )
    model_source = res.model_source or (
        "explicit_request" if req.model
        else "harness_default" if harness == "antigravity"
        else "provider_reported" if res.model
        else "harness_default"
    )
    res = res.model_copy(update={
        "provider": _HARNESS_PROVIDER.get(harness, harness),
        "model_source": model_source,
        "started_at": started_at,
        "finished_at": finished_at,
        "execution_parameters": execution_parameters,
    })

    # Telemetria ponta a ponta: Registrar evento no ModelUsageLedger
    try:
        from core.usage.ledger import ModelUsageLedger, infer_model_tier
        from core.usage.models import ModelCallEvent, ModelModality, ModelTier

        prov = _HARNESS_PROVIDER.get(harness, harness)
        model_name = res.model or (req.model or "unknown")
        effort_name = res.effort or req.effort
        tier_val = infer_model_tier(prov, model_name)

        input_toks = None
        output_toks = None
        if res.usage and isinstance(res.usage, dict):
            input_toks = res.usage.get("prompt_tokens") or res.usage.get("input_tokens")
            output_toks = res.usage.get("completion_tokens") or res.usage.get("output_tokens")

        mocked_usage = REPO_ROOT / ".factory" / "usage"
        usage_dir = mocked_usage if (REPO_ROOT != project_root()) else (state_root() / "usage")
        ledger = ModelUsageLedger(usage_dir)
        ledger.record(
            ModelCallEvent(
                provider=prov,
                model=model_name,
                tier=ModelTier(tier_val),
                harness=harness,
                modality=ModelModality.TEXT,
                success=res.ok,
                input_tokens=input_toks,
                output_tokens=output_toks,
                cost_usd=res.cost_usd,
                latency_ms=round(res.duration_s * 1000, 1),
                source=f"agent_cli.{harness}",
                reasoning_effort=effort_name,
                ticket_id=resolve_call_ticket_id(req),
            )
        )
    except Exception as exc:
        logger.debug("Failed recording agent_cli call to ModelUsageLedger: %s", exc)

    return res
