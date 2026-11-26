"""Quota-aware harness routing for the DarkFac production line (HF-27-03 / HF-23).

Implements the unified "subscription first, OpenRouter only with verified balance,
and fail-closed under critical pressure" policy.
`pick()` walks a stage cascade, filtering out ineligible accounts (not in host_caps,
in cooldown, forbidden models, unknown/stale quota, or remaining <= critical threshold 15%,
except that development degrades to unknown quota before OpenRouter),
and prioritizes eligible harnesses via Dynamic Headroom (highest remaining quota first)
or specialized intelligence tiers.

Capabilities are declared, never assumed (USR-67): a stage has a mode (`STAGE_MODES`: write for
development/integration, read otherwise) and `pick()` only elects harnesses that declare it in
`core.line.agent_cli.HARNESS_CAPABILITIES`, before ranking by headroom.

Operating harness (USR-109): when the owner drives the factory through a specific harness (explicit
argument, `DARKFAC_OPERATING_HARNESS` or autodetection, see `core.line.operating_harness`), that harness is
elected for the `development` stage whenever it survives the same filters and its quota is above the
critical floor, ahead of the headroom ranking. The 15% floor is never relaxed.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator

from core.line.agent_cli import AgentResult, _DEFAULT_OPENROUTER_MODEL, supports
from core.line.operating_harness import detect_operating_harness, resolve_operating_harness, resolve_process_identity
from core.models.registry import QUOTA_FLOOR_MIN, forbidden_markers, get_registry, resolve as resolve_model
from core.paths import project_root, state_root

logger = logging.getLogger(__name__)

_CANONICAL_REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = _CANONICAL_REPO_ROOT

# Critical pressure threshold: the single quota floor of the model registry (strict fail-closed)
_DEFAULT_PRESSURE_THRESHOLDS: dict[str, float] = {
    "guarded": 50.0,
    "stressed": 25.0,
    "critical": QUOTA_FLOOR_MIN,
}

# USR-185: the never-autonomous markers (fable, astra, ...) come from the model registry.
_DEFAULT_FORBIDDEN_AUTONOMOUS_MODELS: list[str] = forbidden_markers()


def _resolve_role_ref(value: Optional[str]) -> Optional[str]:
    """Map a registry role reference (``development.codex``) to its model id; aliases/other values stay intact."""
    if isinstance(value, str) and value.strip() in get_registry().roles:
        return resolve_model(value.strip())
    return value


def _resolve_cascade_model(value: Optional[str]) -> Optional[str]:
    """Resolve registry role refs (e.g. ``planning.codex``) and validate aliases/model ids without flattening aliases."""
    if isinstance(value, str) and value.strip() and value.strip().lower() not in {"dynamic", "pareto"}:
        cleaned = value.strip()
        if cleaned in get_registry().roles:
            return resolve_model(cleaned)
        from core.models.registry import id_of

        id_of(cleaned)
        return cleaned
    return value

_HARNESS_TO_PROVIDER: dict[str, str] = {
    "claude": "anthropic",
    "codex": "openai",
    "grok": "xai",
    "antigravity": "google",
}


# Opt-in bootstrap for a host that has no quota data for a subscription harness yet (the cloud worker
# before Codex has ever run). Unset (default) = unknown quota is ineligible, fail-closed.
UNKNOWN_QUOTA_ENV = "DARKFAC_ROUTING_UNKNOWN_QUOTA"
UNKNOWN_QUOTA_LAST_RESORT = "last_resort"


def unknown_quota_last_resort() -> bool:
    """True when `DARKFAC_ROUTING_UNKNOWN_QUOTA=last_resort` (set only on the cloud worker service)."""
    return os.environ.get(UNKNOWN_QUOTA_ENV, "").strip().lower() == UNKNOWN_QUOTA_LAST_RESORT


# Mode each stage needs from its agent. Stages not listed are read-only (text in, text out).
STAGE_MODES: dict[str, str] = {
    "development": "write",
    "integration": "write",
}
ExecutionContext = Literal["interactive", "headless"]
_DEFAULT_STAGE_MODE = "read"


def stage_mode(stage: str) -> str:
    """`write` when the stage's agent edits files under the worktree, else `read`."""
    return STAGE_MODES.get(stage, _DEFAULT_STAGE_MODE)


class HarnessPin(BaseModel):
    """CLI model and reasoning effort declared for one harness on a stage (USR-201).

    The cascade tuple stays the routing key (`pick()` still returns it). This pin is what the
    headless CLI is asked to run, so a harness whose cascade model is null does not silently
    inherit whatever the machine's CLI config happens to say today.
    """

    model: Optional[str] = None
    effort: Optional[str] = None

    @field_validator("model", mode="after")
    @classmethod
    def _model_role_ref(cls, value: Optional[str]) -> Optional[str]:
        return _resolve_role_ref(value)


class StageRoute(BaseModel):
    """Routing policy for a single production-line stage."""

    cascade: Union[Literal["other_family_than_development"], list[tuple[str, Optional[str]]]] = Field(
        default_factory=list
    )
    openrouter_ok: bool = False
    openrouter_model: Optional[str] = None
    effort: Optional[str] = None
    local_ok: bool = False
    harness_pins: dict[str, HarnessPin] = Field(default_factory=dict)
    complexity_pins: dict[str, dict[str, HarnessPin]] = Field(default_factory=dict)

    @field_validator("openrouter_model", mode="after")
    @classmethod
    def _openrouter_model_role_ref(cls, value: Optional[str]) -> Optional[str]:
        return _resolve_role_ref(value)


class RunCaps(BaseModel):
    """Per-run ceilings; exceeding these moves the run to WAITING_HUMAN, never a loop."""

    agent_calls: int = 14
    validate_iterations_per_ticket: int = 3
    review_rounds: int = 2
    # False skips the independent review stage (owner decision 29/11/2026: optional until the
    # line is stable). The gate, CI and smoke still bind every delivery.
    review_required: bool = True
    wall_clock_hours: float = 6.0
    openrouter_usd: float = 2.0
    openrouter_monthly_cap_usd: float = 10.0
    openrouter_alert_threshold: float = 0.80


class RoutingConfig(BaseModel):
    """Full `.factory/config/line_routing.json` contract."""

    pressure_thresholds: dict[str, float] = Field(default_factory=lambda: dict(_DEFAULT_PRESSURE_THRESHOLDS))
    cooldown_default_minutes: int = 60
    # A harness whose CLI crashes, or whose own terminal/sandbox tooling fails to start the call
    # (`harness_infra_error`, USR-188) — not a quota/login problem — sits out briefly, so the next
    # stage or job does not pick it again straight away.
    crash_cooldown_minutes: int = 10
    # USR-490 / USR-528: headless (fleet) routing never elects `claude` while its known remaining
    # quota is at or below this percent and an interactive coordinator session heartbeat is active
    # within `coordinator_heartbeat_ttl_minutes`. 0 disables the reserve.
    coordinator_reserve_pct: float = 35.0
    coordinator_heartbeat_ttl_minutes: int = 30
    forbidden_autonomous_models: list[str] = Field(
        default_factory=lambda: list(_DEFAULT_FORBIDDEN_AUTONOMOUS_MODELS)
    )
    stages: dict[str, StageRoute] = Field(default_factory=dict)
    run_caps: RunCaps = Field(default_factory=RunCaps)
    configuration_error: Optional[str] = None


# --------------------------------------------------------------------------
# Config loading
# --------------------------------------------------------------------------


def default_config_path() -> Path:
    return REPO_ROOT / ".factory" / "config" / "line_routing.json"


def default_cooldown_path() -> Path:
    return state_root() / "usage" / "cooldowns.json"


def default_coordinator_heartbeat_path() -> Path:
    return state_root() / "usage" / "coordinator_heartbeat.json"


def touch_coordinator_heartbeat(
    path: Optional[Path] = None,
    *,
    harness: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Path:
    """Record a fresh interactive coordinator session heartbeat (USR-528)."""
    target = path or default_coordinator_heartbeat_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    payload = {
        "heartbeat_at": moment.isoformat(),
        "harness": harness or detect_operating_harness() or "interactive",
    }
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return target


def is_coordinator_session_active(
    path: Optional[Path] = None,
    *,
    ttl_minutes: float = 30.0,
    now: Optional[datetime] = None,
) -> bool:
    """True when an interactive coordinator heartbeat exists within ``ttl_minutes`` (USR-528)."""
    if ttl_minutes <= 0:
        return False
    target = path or default_coordinator_heartbeat_path()
    if not target.is_file():
        return False
    ts: Optional[datetime] = None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            raw = data.get("heartbeat_at") or data.get("checked_at")
            if isinstance(raw, str) and raw.strip():
                ts = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except (OSError, json.JSONDecodeError, ValueError):
        ts = None
    if ts is None:
        try:
            ts = datetime.fromtimestamp(target.stat().st_mtime, tz=timezone.utc)
        except OSError:
            return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    age_s = (current - ts).total_seconds()
    return 0.0 <= age_s <= ttl_minutes * 60.0


def _default_routing_config() -> RoutingConfig:
    cheap_model = os.environ.get("DARKFAC_OPENROUTER_CHEAP_MODEL", _DEFAULT_OPENROUTER_MODEL)
    return RoutingConfig(
        pressure_thresholds=dict(_DEFAULT_PRESSURE_THRESHOLDS),
        cooldown_default_minutes=60,
        forbidden_autonomous_models=list(_DEFAULT_FORBIDDEN_AUTONOMOUS_MODELS),
        stages={
            "grill": StageRoute(
                cascade=[("antigravity", None), ("claude", "sonnet"), ("codex", None)],
                openrouter_ok=True,
                openrouter_model=cheap_model,
            ),
            "planning": StageRoute(
                cascade=[
                    ("claude", "opus"),
                    ("codex", resolve_model("planning.codex")),
                    ("grok", resolve_model("development.grok")),
                    ("antigravity", None),
                ],
                effort="high",
                harness_pins={
                    "codex": HarnessPin(model=resolve_model("planning.codex"), effort="high"),
                    "antigravity": HarnessPin(model=resolve_model("planning.antigravity")),
                },
                openrouter_ok=True,
                openrouter_model=resolve_model("planning.openrouter"),
            ),
            "development": StageRoute(
                cascade=[("claude", "sonnet"), ("codex", None), ("grok", resolve_model("development.grok"))],
                openrouter_ok=True,
                openrouter_model=resolve_model("review.openrouter"),
                harness_pins={
                    "claude": HarnessPin(model="sonnet"),
                    "codex": HarnessPin(model=resolve_model("development.codex"), effort="high"),
                    "grok": HarnessPin(model=resolve_model("development.grok"), effort="high"),
                    "antigravity": HarnessPin(model=resolve_model("development.antigravity")),
                },
                complexity_pins={
                    "high": {
                        "claude": HarnessPin(model=resolve_model("development.high.claude"), effort="high"),
                        "codex": HarnessPin(model=resolve_model("development.high.codex"), effort="high"),
                        "antigravity": HarnessPin(model=resolve_model("development.high.antigravity")),
                    },
                    "critical": {
                        "claude": HarnessPin(model=resolve_model("development.high.claude"), effort="high"),
                        "codex": HarnessPin(model=resolve_model("development.high.codex"), effort="high"),
                        "antigravity": HarnessPin(model=resolve_model("development.high.antigravity")),
                    },
                },
            ),
            "review": StageRoute(
                cascade="other_family_than_development",
                openrouter_ok=True,
                openrouter_model=cheap_model,
                effort="high",
                harness_pins={
                    "claude": HarnessPin(model=resolve_model("development.high.claude"), effort="high"),
                    "codex": HarnessPin(model=resolve_model("review.codex"), effort="high"),
                    "grok": HarnessPin(model=resolve_model("review.grok"), effort="high"),
                    "antigravity": HarnessPin(model="flash"),
                },
                complexity_pins={
                    "high": {
                        "claude": HarnessPin(model=resolve_model("development.high.claude"), effort="high"),
                        "codex": HarnessPin(model=resolve_model("development.high.codex"), effort="high"),
                    },
                    "critical": {
                        "claude": HarnessPin(model=resolve_model("development.high.claude"), effort="high"),
                        "codex": HarnessPin(model=resolve_model("development.high.codex"), effort="high"),
                    },
                },
            ),
            "distill": StageRoute(
                cascade=[],
                openrouter_ok=True,
                local_ok=True,
                openrouter_model=cheap_model,
            ),
        },
        run_caps=RunCaps(),
    )


def validate_routing_config(config: RoutingConfig) -> list[str]:
    """Violations of the capability contract: a cascade candidate that cannot run its stage's mode.

    Empty list means consistent. Checks that every candidate declares its stage's mode. OpenRouter
    declares both read and write capabilities.
    """
    violations: list[str] = []
    for stage, stage_cfg in config.stages.items():
        mode = stage_mode(stage)
        for harness, model in _resolve_cascade(stage_cfg, None):
            if not supports(harness, mode):
                label = f"{harness}:{model}" if model else harness
                violations.append(f"stage '{stage}' needs '{mode}' but candidate '{label}' does not declare it")
        if stage_cfg.openrouter_ok and not supports("openrouter", mode):
            violations.append(
                f"stage '{stage}' needs '{mode}' but openrouter_ok is true and OpenRouter does not declare it"
            )
    return violations


def load_routing_config(path: Optional[Path] = None) -> RoutingConfig:
    """Load routing config; a missing file uses defaults, an invalid file fails closed."""
    target = path or default_config_path()
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            config = RoutingConfig.model_validate(raw)
            violations = validate_routing_config(config)
        except Exception as exc:  # malformed file, wrong schema, etc.
            cause = f"invalid_routing_config:{type(exc).__name__}"
            logger.error("route_failed cause=%s path=%s", cause, target, extra={"route_failure": {"cause": cause, "path": str(target)}})
            return RoutingConfig(stages={}, configuration_error=cause)
        else:
            for violation in violations:
                logger.warning("Routing config %s: %s (pick() will skip it)", target, violation)
            return config
    return _default_routing_config()


def harness_cli_pin(
    harness: str,
    route_model: Optional[str],
    *,
    stage: str = "development",
    config: Optional[RoutingConfig] = None,
    complexity: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Model and effort the stage declares for `harness`'s CLI, plus the cascade model as fallback.

    A pin model that is a forbidden autonomous model is ignored (the cascade model is kept).
    An absent pin keeps `route_model` and sends no effort. The cascade key itself does not change:
    `pick()` still returns `(harness, route_model)` for exclusion and ranking.
    """
    cfg = config or load_routing_config()
    stage_cfg = cfg.stages.get(stage)
    if stage_cfg is None:
        return route_model, None
    harness_key = harness.strip().lower()
    pin = stage_cfg.harness_pins.get(harness_key)
    complexity_pin_matched = False
    if complexity:
        complexity_pin = stage_cfg.complexity_pins.get(complexity.strip().lower(), {}).get(harness_key)
        if complexity_pin is not None:
            pin = complexity_pin
            complexity_pin_matched = True
    if pin is None:
        if harness_key == "antigravity":
            return route_model, None
        return route_model, stage_cfg.effort
    forbidden = {item.lower().strip() for item in cfg.forbidden_autonomous_models}
    pinned_model = pin.model.strip() if isinstance(pin.model, str) and pin.model.strip() else None
    if pinned_model and pinned_model.lower() in forbidden:
        logger.warning("Ignoring forbidden pinned model %s for harness %s", pinned_model, harness)
        pinned_model = None
    pinned_effort = pin.effort.strip() if isinstance(pin.effort, str) and pin.effort.strip() else None
    effective_model = (
        route_model
        if (stage == "review" and not complexity_pin_matched and route_model is not None)
        else (pinned_model or route_model)
    )
    if harness_key == "antigravity":
        # Its one-shot CLI accepts a model tier but has no reasoning-effort flag.
        return effective_model, None
    return effective_model, pinned_effort or stage_cfg.effort


# --------------------------------------------------------------------------
# Cooldown store — .factory/usage/cooldowns.json (path overridable for tests)
# --------------------------------------------------------------------------


def _load_cooldowns(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read cooldown store %s (%s); treating as empty", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _save_cooldowns(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_until(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _in_cooldown(harness: str, cooldowns: dict[str, Any], *, now: Optional[datetime] = None) -> bool:
    entry = cooldowns.get(harness)
    if not isinstance(entry, dict):
        return False
    until = _parse_until(entry.get("until"))
    if until is None:
        return False
    current = now or datetime.now(timezone.utc)
    return current < until


def record_result(
    result: AgentResult,
    *,
    config: Optional[RoutingConfig] = None,
    cooldown_path: Optional[Path] = None,
    reservation_id: Optional[str] = None,
) -> None:
    """Record execution outcome, releasing reservation and setting cooldown on rate limit."""
    if reservation_id:
        try:
            from core.usage.reservation import QuotaReservationManager

            QuotaReservationManager().release(reservation_id)
        except Exception as exc:
            logger.debug("Failed releasing quota reservation %s: %s", reservation_id, exc)

    if result.error_kind not in ("rate_limited", "crash", "harness_infra_error"):
        return
    cfg = config or load_routing_config()
    path = cooldown_path or default_cooldown_path()

    if result.error_kind in ("crash", "harness_infra_error"):
        if result.harness in ("", "none", "openrouter"):
            return
        until = datetime.now(timezone.utc) + timedelta(minutes=max(cfg.crash_cooldown_minutes, 0))
        existing = _load_cooldowns(path).get(result.harness)
        existing_until = _parse_until(existing.get("until")) if isinstance(existing, dict) else None
        if existing_until is not None and existing_until > until:
            return  # never shorten a longer (e.g. rate-limit) cooldown
    else:
        until = result.reset_at
        if until is None:
            until = datetime.now(timezone.utc) + timedelta(minutes=cfg.cooldown_default_minutes)
        elif until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)

    data = _load_cooldowns(path)
    data[result.harness] = {
        "until": until.astimezone(timezone.utc).isoformat(),
        "reason": result.error_kind,
        "model": result.model,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_cooldowns(path, data)


# --------------------------------------------------------------------------
# Quota headroom (strict fail-closed, reads .factory/usage/providers)
# --------------------------------------------------------------------------


_SNAPSHOT_MAX_AGE_SECONDS = 3600.0


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _snapshot_max_age(provider_dir: Path) -> float:
    resolved = provider_dir.resolve()
    if os.environ.get("PYTEST_CURRENT_TEST") and (
        resolved == (_CANONICAL_REPO_ROOT / ".factory" / "usage" / "providers").resolve()
        or resolved == (state_root() / "usage" / "providers").resolve()
    ):
        return 86400.0 * 30.0
    return _SNAPSHOT_MAX_AGE_SECONDS


# Credential-free reason behind a `None` headroom (or "healthy" for a verified, current reading);
# see `_quota_headroom_diagnosis`. Never carries raw probe output, tokens or account identifiers.
QuotaDiagnosisReason = Literal[
    "healthy", "stale_snapshot", "probe_unavailable", "probe_timeout", "suspicious_reading", "unknown"
]


PROBE_NEGATIVE_TTL_S = 600.0  # USR-404: a failed/expired probe is not repeated for 10 min


def _probe_negative_path(provider_dir: Path) -> Path:
    return provider_dir.parent / "probe_negative.json"


def _probe_negative_read(provider_dir: Path, provider_id: str) -> bool:
    try:
        data = json.loads(_probe_negative_path(provider_dir).read_text(encoding="utf-8"))
        return time.time() - float(data[provider_id]) < PROBE_NEGATIVE_TTL_S
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _probe_negative_write(provider_dir: Path, provider_id: str) -> None:
    path = _probe_negative_path(provider_dir)
    try:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data[provider_id] = time.time()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
    except OSError as exc:
        logger.debug("negative probe cache not written: %s", exc)


def _probe_negative_clear(provider_dir: Path, provider_id: str) -> None:
    path = _probe_negative_path(provider_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.pop(provider_id, None) is not None:
            path.write_text(json.dumps(data), encoding="utf-8")
    except (OSError, ValueError, AttributeError):
        pass


_STALE_RESET_MARGIN_POINTS = 10.0


_STALE_HOLD_MAX_SECONDS = 6 * 3600.0


def _stale_until_reset_headroom(snapshot_file: Path, now: datetime) -> Optional[float]:
    """Hold the last valid reading while the probe is stale, absent or timing out (all providers).

    Between sessions the last valid snapshot stays usable until its nearest window reset (at most 6 h
    after it was taken), with a pessimistic margin added to the used percentage. After that it is
    unknown again.
    """
    try:
        data = json.loads(snapshot_file.read_text(encoding="utf-8"))
        if data.get("plausibility_flags"):
            return None
        checked = _parse_iso_utc(data.get("checked_at")) if data.get("checked_at") else None
        if checked is not None and (now - checked).total_seconds() > _STALE_HOLD_MAX_SECONDS:
            return None
        all_windows = [w for w in data.get("windows", []) if isinstance(w, dict)]
        windows = [w for w in all_windows if w.get("metric") != "model_specific_pool"] or all_windows
        resets = [r for r in (_parse_iso_utc(w.get("resets_at")) for w in windows if w.get("resets_at")) if r is not None]
        if not resets or min(resets) <= now:
            return None
        values = []
        for window in windows:
            if window.get("used_percent") is None:
                continue
            window_reset = _parse_iso_utc(window.get("resets_at")) if window.get("resets_at") else None
            if window_reset is not None and window_reset <= now:
                continue
            values.append(max(0.0, 100.0 - min(100.0, float(window["used_percent"]) + _STALE_RESET_MARGIN_POINTS)))
        return min(values) if values else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _record_unknown_quota(provider_id: str, reason: str, provider_dir: Optional[Path] = None) -> None:
    """Request one durable re-sample; create a repair only after that sample was published."""
    try:
        from core.usage.refresh_requests import RefreshRequestStore, RefreshStatus

        provider_dir = provider_dir or (state_root() / "usage" / "providers")
        snapshot = provider_dir / f"{provider_id}.json"
        target_node = None
        try:
            payload = json.loads(snapshot.read_text(encoding="utf-8"))
            target_node = payload.get("source_node")
        except (OSError, ValueError, AttributeError):
            pass
        store = RefreshRequestStore(provider_dir.parent / "refresh_requests.json")
        latest = store.latest_for_provider(provider_id, target_node)
        if latest is None or latest.status in (RefreshStatus.PENDING, RefreshStatus.IN_PROGRESS):
            store.create(target_node, provider_id)
            return
        # DONE proves a publication later than the request. This diagnosis follows that publication.
        if latest.status == RefreshStatus.DONE:
            store.fail_provider_request(provider_id, reason)
        from core.line.quota_repair import ensure_quota_repair

        ensure_quota_repair(provider_id, reason)
    except Exception as exc:  # a repair registry outage must not make an unknown route usable
        logger.warning("Could not persist quota refresh/repair for %s (%s)", provider_id, type(exc).__name__)


def _quota_headroom_diagnosis(provider_id: str) -> tuple[Optional[float], QuotaDiagnosisReason]:
    """Real quota probe via core.usage.adapters reading providers. Fail-closed on stale/missing.

    A stale snapshot is not the end of the road: the adapter is asked again (`force=True`, a live probe
    or, for Codex inside the cloud container, the rate limits Codex logged in its own session files) and
    only a result whose `checked_at` is within the max age and passes the plausibility check counts.
    Anything older, unreadable, suspicious or absent is `(None, reason)`, which `pick()` treats as
    unknown (fail-closed); `reason` distinguishes, for observability only:
      * "stale_snapshot" — nothing on disk was recent enough and no re-probe was warranted (the disk
        reading itself was within the max age, or there was never one, but the adapter still came back
        with evidence older than the max age).
      * "probe_unavailable" — the disk snapshot WAS stale (or absent) so a re-probe was forced, but no
        current, verifiable evidence came back (probe timeout/crash, disconnected, no meter exposed).
      * "probe_timeout" — the probe exceeded the configured deadline (`DARKFAC_PROBE_DEADLINE_SEC`,
        default 10 s) and was abandoned; its process tree is killed. Quota stays unknown (fail-closed).
      * "suspicious_reading" — a reading came back inside the max age but failed the plausibility check
        (`ProviderAccountUsage.plausibility_flags`), so it is never trusted even though it is fresh.
      * "unknown" — no adapter is registered for `provider_id`, or a defensive failure occurred.
    A non-`None` headroom always comes with "healthy"; the caller (`pick()`) applies its own critical
    threshold to decide whether "healthy" is actually usable.
    """
    try:
        from core.router.token_budget import _quota_headroom
        from core.usage.adapters import build_default_adapters
        from core.usage.reservation import QuotaReservationManager

        mocked_dir = REPO_ROOT / ".factory" / "usage" / "providers"
        provider_dir = mocked_dir if (REPO_ROOT != project_root() and mocked_dir.is_dir()) else (state_root() / "usage" / "providers")
        max_age = _snapshot_max_age(provider_dir)
        snapshot_stale = False
        snapshot_file = provider_dir / f"{provider_id}.json"
        if snapshot_file.is_file():
            try:
                data = json.loads(snapshot_file.read_text(encoding="utf-8"))
                checked_at = _parse_iso_utc(data.get("checked_at")) if data.get("checked_at") else None
                if checked_at is not None:
                    age_seconds = (datetime.now(timezone.utc) - checked_at).total_seconds()
                    if age_seconds > max_age:
                        logger.info(
                            "Snapshot for %s is stale (%s s > %ss); re-probing", provider_id, round(age_seconds, 1), max_age
                        )
                        snapshot_stale = True
            except Exception as e:
                logger.debug("Failed parsing checked_at for provider %s: %s", provider_id, e)

        for adapter in build_default_adapters(provider_dir):
            if adapter.spec.provider_id != provider_id:
                continue
            from core.usage.probe_deadline import ProbeTimeout, run_with_deadline

            if (snapshot_stale or not snapshot_file.is_file()) and _probe_negative_read(provider_dir, provider_id):
                logger.info("Quota probe for %s skipped (negative cache); failing closed", provider_id)
                held = _stale_until_reset_headroom(snapshot_file, datetime.now(timezone.utc))
                if held is not None:
                    return max(0.0, held - QuotaReservationManager().get_active_reserved_percent(provider_id)), "healthy"
                _record_unknown_quota(provider_id, "probe_timeout", provider_dir)
                return None, "probe_timeout"
            try:
                usage = run_with_deadline(provider_id, lambda a=adapter: a.inspect(force=snapshot_stale))
            except ProbeTimeout as timeout_exc:
                logger.warning("Quota probe timed out %s; failing closed", timeout_exc.as_dict())
                _probe_negative_write(provider_dir, provider_id)
                held = _stale_until_reset_headroom(snapshot_file, datetime.now(timezone.utc))
                if held is not None:
                    return max(0.0, held - QuotaReservationManager().get_active_reserved_percent(provider_id)), "healthy"
                _record_unknown_quota(provider_id, "probe_timeout", provider_dir)
                return None, "probe_timeout"
            checked = _parse_iso_utc(usage.checked_at)
            if checked is None or (datetime.now(timezone.utc) - checked).total_seconds() > max_age:
                reason: QuotaDiagnosisReason = "probe_unavailable" if snapshot_stale else "stale_snapshot"
                held = _stale_until_reset_headroom(snapshot_file, datetime.now(timezone.utc))
                if held is not None:
                    logger.info("%s snapshot stale; holding last reading until reset (+margin)", provider_id)
                    reserved = QuotaReservationManager().get_active_reserved_percent(provider_id)
                    return max(0.0, held - reserved), "healthy"
                logger.warning(
                    "Quota data for %s is older than %ss (%s); failing closed", provider_id, max_age, reason
                )
                _record_unknown_quota(provider_id, reason, provider_dir)
                return None, reason
            raw_headroom = _quota_headroom(usage)
            if raw_headroom is None:
                reason = "suspicious_reading" if usage.plausibility_flags else "probe_unavailable"
                logger.info("Quota for %s is not usable (%s); failing closed", provider_id, reason)
                _record_unknown_quota(provider_id, reason, provider_dir)
                return None, reason
            _probe_negative_clear(provider_dir, provider_id)
            reserved = QuotaReservationManager().get_active_reserved_percent(provider_id)
            return max(0.0, raw_headroom - reserved), "healthy"
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Quota lookup failed for provider %s: %s", provider_id, exc)
        _record_unknown_quota(provider_id, "unknown", locals().get("provider_dir"))
        return None, "unknown"
    _record_unknown_quota(provider_id, "unknown", locals().get("provider_dir"))
    return None, "unknown"


def _default_quota_headroom(provider_id: str) -> Optional[float]:
    """Headroom-only view of `_quota_headroom_diagnosis`, matching the `quota_lookup` contract
    callers inject into `pick()` (`Callable[[str], Optional[float]]`).
    """
    return _quota_headroom_diagnosis(provider_id)[0]


def quota_remaining_percent(harness: str) -> Optional[float]:
    """Public, read-only view of the same quota reading `pick()` uses to route `harness`.

    Maps `harness` to its provider (`_HARNESS_TO_PROVIDER`) and reuses `_default_quota_headroom`
    (OpenRouter has no subscription quota and always reads as `None`). Observability callers
    (USR-471 T1: `core.models.audit.record_execution_sample`) must call this instead of standing
    up a new probe, so a sample's `quota_remaining_percent` always matches what `pick()` actually
    saw -- never a fresher or staler reading from a second probe.
    """
    if harness == "openrouter":
        return None
    return _default_quota_headroom(_HARNESS_TO_PROVIDER.get(harness, harness))


# --------------------------------------------------------------------------
# Cascade resolution + pick()
# --------------------------------------------------------------------------


def _resolve_cascade(
    stage_cfg: StageRoute, implementing_harness: Optional[str]
) -> list[tuple[str, Optional[str]]]:
    if stage_cfg.cascade == "other_family_than_development":
        if implementing_harness == "claude":
            return [("codex", None), ("grok", None), ("antigravity", None)]
        if implementing_harness == "codex":
            return [("claude", None), ("grok", None), ("antigravity", None)]
        # The reviewer never shares the implementer's family, including for Grok and Antigravity.
        if implementing_harness == "grok":
            return [("claude", None), ("codex", None), ("antigravity", None)]
        if implementing_harness == "antigravity":
            return [("claude", None), ("codex", None), ("grok", None)]
        return [("claude", None), ("codex", None), ("grok", None), ("antigravity", None)]
    # Registry role references (`planning.codex`) and aliases become concrete model ids here.
    return [(harness, _resolve_cascade_model(model)) for harness, model in stage_cfg.cascade]


def _split_exclude(
    exclude: Iterable[Any],
) -> tuple[set[str], set[tuple[str, Optional[str]]]]:
    harnesses: set[str] = set()
    pairs: set[tuple[str, Optional[str]]] = set()
    for item in exclude:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            pairs.add((item[0], item[1]))
        else:
            harnesses.add(str(item))
    return harnesses, pairs


def _extra_operating_candidate(
    cascade: list[tuple[str, Optional[str]]], operating_harness: Optional[str]
) -> Optional[tuple[str, Optional[str]]]:
    """`(operating_harness, None)` when that harness is not in `cascade` at all, else None."""
    if operating_harness and all(harness != operating_harness for harness, _ in cascade):
        return operating_harness, None
    return None


CODEX_HEADLESS_BLOCK_REASON = "codex_headless_opted_out"


def codex_headless_blocked() -> bool:
    """True only when the host explicitly opts out of headless codex (USR-347).

    The console-window issue of USR-336 was a one-off and is solved; owner decision of 23/10/2026:
    codex headless is allowed on every OS. Set `DARKFAC_CODEX_HEADLESS_ALLOWED=0` (false/no/off) to
    keep codex out of headless runs on a given host.
    """
    return os.environ.get("DARKFAC_CODEX_HEADLESS_ALLOWED", "").strip().lower() in ("0", "false", "no", "off")


def _resolve_execution_context(
    execution_context: Optional[ExecutionContext],
) -> tuple[Optional[ExecutionContext], ExecutionContext]:
    """Resolve effective execution context while preserving explicit mismatch checks."""
    if execution_context is None:
        return None, resolve_process_identity().execution_context  # type: ignore[return-value]
    if execution_context not in ("interactive", "headless"):
        raise ValueError(f"Unknown execution_context: {execution_context}")
    effective = resolve_process_identity(execution_context=execution_context).execution_context
    return execution_context, effective  # type: ignore[return-value]


def _routable_candidates(
    stage: str,
    stage_cfg: StageRoute,
    cfg: RoutingConfig,
    caps: set[str],
    required_mode: str,
    excluded_harnesses: set[str],
    excluded_pairs: set[tuple[str, Optional[str]]],
    implementing_harness: Optional[str],
    operating_harness: Optional[str] = None,
    execution_context: Optional[ExecutionContext] = None,
) -> list[tuple[str, Optional[str]]]:
    """Cascade candidates that could serve `stage` on this host, before cooldown/quota (pick() steps 0-1).

    Shared by `pick()` and `earliest_route_available_at()` so a candidate is "eligible" in exactly the
    same sense in both: not excluded, present in `host_caps`, declaring `required_mode`, not a
    forbidden model.

    `operating_harness` (USR-109) that is not in the stage cascade is appended as one EXTRA candidate
    (model None) after the cascade ones, through the very same filters; callers must treat it as electable
    by the operating-harness preference only (`_extra_operating_candidate`), never as a ranked cascade member.
    """
    explicit_context, effective_context = _resolve_execution_context(execution_context)
    forbidden_models = set(m.lower().strip() for m in cfg.forbidden_autonomous_models)
    candidates: list[tuple[str, Optional[str]]] = []
    cascade = _resolve_cascade(stage_cfg, implementing_harness)
    extra = _extra_operating_candidate(cascade, operating_harness)
    for harness, model in cascade + ([extra] if extra is not None else []):
        if stage == "development" and effective_context == "headless" and harness == "antigravity":
            logger.info("Skipping harness antigravity for stage development (headless_context)")
            continue
        if stage == "review" and effective_context == "headless" and harness == "antigravity":
            from core.line.agent_cli import (
                ANTIGRAVITY_HEADLESS_REVIEW_UNSUPPORTED,
                antigravity_headless_review_supported,
            )

            if not antigravity_headless_review_supported():
                # The CLI returns on conversation creation. Skipping here elects the next
                # reviewer inside this same pick, so no review round is opened.
                logger.info(
                    "Skipping harness antigravity for stage review (%s)",
                    ANTIGRAVITY_HEADLESS_REVIEW_UNSUPPORTED,
                )
                continue
        if harness in excluded_harnesses or (harness, model) in excluded_pairs:
            logger.info("Skipping harness %s for stage %s (excluded by caller)", harness, stage)
            continue
        if f"harness:{harness}" not in caps:
            logger.info("Skipping harness %s for stage %s (not in host_caps)", harness, stage)
            continue
        if harness == "codex" and codex_headless_blocked():
            logger.info(
                "Skipping harness codex for stage %s (%s; DARKFAC_CODEX_HEADLESS_ALLOWED=0 on this host)",
                stage, CODEX_HEADLESS_BLOCK_REASON,
            )
            continue
        if not supports(
            harness,
            required_mode,
            execution_context=explicit_context,
            operating_harness=operating_harness,
        ):
            logger.info(
                "Skipping harness %s for stage %s (does not declare '%s' mode)", harness, stage, required_mode
            )
            continue
        if model and model.lower().strip() in forbidden_models:
            logger.info("Skipping model %s for harness %s (forbidden autonomous model)", model, harness)
            continue
        candidates.append((harness, model))
    return candidates


_WEEKLY_WINDOW_MINUTES = 7 * 24 * 60
_MIN_HOURS_TO_RESET = 1.0  # avoids dividing by ~0 right before a reset


def _routing_windows(windows: Iterable[Any]) -> list[Any]:
    """Ignore model-specific quota pools when general subscription windows are present."""
    all_windows = list(windows)
    return [w for w in all_windows if getattr(w, "metric", None) != "model_specific_pool"] or all_windows


def _default_weekly_slack(provider_id: str) -> Optional[float]:
    """Weekly slack of `provider_id`: remaining % of its weekly window / hours until that window resets.

    Higher means more quota to spend per hour left before the reset. `None` when the account has no
    weekly window with a known reset (the ranking then falls back to the current headroom).
    """
    try:
        from core.usage.adapters import build_default_adapters

        for adapter in build_default_adapters(state_root() / "usage" / "providers"):
            if adapter.spec.provider_id != provider_id:
                continue
            now = datetime.now(timezone.utc)
            for window in _routing_windows(adapter.inspect().windows):
                weekly = (window.window_duration_minutes or 0) >= _WEEKLY_WINDOW_MINUTES or "weekly" in window.quota_id.lower()
                reset = _parse_until(window.resets_at) if window.resets_at else None
                if not weekly or window.remaining_percent is None or reset is None:
                    continue
                hours = max((_aware_utc(reset) - now).total_seconds() / 3600.0, _MIN_HOURS_TO_RESET)
                return float(window.remaining_percent) / hours
    except Exception as exc:  # pragma: no cover - defensive, only costs ranking precision
        logger.debug("Weekly slack lookup failed for provider %s: %s", provider_id, exc)
    return None


def _slack_by_candidate(
    stage: str, eligible: list[tuple[str, Optional[str], float]], slack_fn: Callable[[str], Optional[float]]
) -> dict[tuple[str, Optional[str]], float]:
    """Weekly slack per eligible `(harness, model)`; only the `development` stage ranks by slack."""
    if stage != "development":
        return {}
    values = {(h, m): slack_fn(_HARNESS_TO_PROVIDER.get(h, h)) for h, m, _ in eligible}
    return {key: value for key, value in values.items() if value is not None}


def _tier_model(
    harness: str, model: Optional[str], *, stage: str, complexity: Optional[str], cfg: Optional["RoutingConfig"],
) -> Optional[str]:
    """`model`'s tier-relevant identity: the complexity/harness pin effective for `harness` when `cfg` is
    given (a pin can raise a cascade entry into the high tier without changing the public route key —
    `harness_cli_pin`'s own contract), else `model` unchanged."""
    if cfg is None:
        return model
    effective, _effort = harness_cli_pin(harness, model, stage=stage, config=cfg, complexity=complexity)
    return effective


def _rank_eligible(
    stage: str,
    complexity: Optional[str],
    eligible: list[tuple[str, Optional[str], float]],
    slack: Optional[dict[tuple[str, Optional[str]], float]] = None,
    cfg: Optional["RoutingConfig"] = None,
) -> tuple[str, Optional[str]]:
    """Winner among eligible `(harness, model, remaining)` candidates: complexity tier, then slack/headroom.

    `slack` (weekly remaining % / hours to reset, keyed by `(harness, model)`) orders the pool when EVERY
    member has a value; otherwise the current headroom decides. Tier membership is evaluated on each
    candidate's effective (pin-resolved) model (`_tier_model`); the pool itself still carries the raw
    cascade model, which is what the winner tuple returns.
    """
    comp = (complexity or "").lower().strip()
    tier_models = {
        (harness, model): _tier_model(harness, model, stage=stage, complexity=complexity, cfg=cfg)
        for harness, model, _remaining in eligible
    }
    if comp in ("high", "critical") or stage in ("planning", "architecture"):
        # High Intelligence tier: prioritize Opus or Sol
        tier = [
            cand for cand in eligible
            if is_high_tier_model(tier_models[(cand[0], cand[1])])
        ]
    elif comp == "low":
        # Low complexity: prioritize Luna xhigh or Gemini Flash
        tier = [
            cand for cand in eligible
            if (not is_high_tier_model(tier_models[(cand[0], cand[1])]))
            or cand[0] == "antigravity"
        ]
    else:
        # Medium complexity / default: Headroom Dinâmico (maior cota primeiro)
        tier = []
    pool = tier or eligible
    if slack and all((item[0], item[1]) in slack for item in pool):
        pool.sort(key=lambda item: (slack[(item[0], item[1])], item[2]), reverse=True)
    else:
        pool.sort(key=lambda item: item[2], reverse=True)
    return pool[0][0], pool[0][1]


HIGH_TIER_ONLY_STAGES = frozenset({"planning"})
_HIGH_TIERS = frozenset({"high", "frontier"})


def is_high_tier_model(model: Optional[str]) -> bool:
    """True when `model` resolves to a registry entry of tier `high`/`frontier` with a known context size.

    A harness default (`None`), a name the registry does not know, or a registry lookup failure
    is never high: the cheap door only opens for a model the registry can vouch for.
    """
    if not model:
        return False
    try:
        from core.models.registry import get_registry, resolve_known

        try:
            resolved = resolve_known(model)
        except Exception:
            resolved = model

        low = resolved.strip().lower()
        for entry in get_registry().models:
            names = [entry.id, *entry.aliases, *entry.gateway_ids, *entry.cli_ids]
            if low in (n.strip().lower() for n in names):
                return entry.tier in _HIGH_TIERS and entry.context_tokens is not None
    except Exception as exc:  # registry trouble must not open the cheap door
        logger.debug("tier lookup failed for %s: %s", model, exc)
    return False


def _log_route_decision(
    *, stage: str, harness: str, model: Optional[str], complexity: Optional[str],
    operating_harness: Optional[str], quota_source: str, reason: str, effort: Optional[str],
) -> None:
    """Emit an auditable, credential-free record of the effective route decision."""
    logger.info(
        "route_selected stage=%s harness=%s role=%s model=%s effort=%s complexity=%s quota_source=%s reason=%s",
        stage, harness, f"{stage}.{harness}", model or "default", effort or "default",
        complexity or "medium", quota_source, reason,
        extra={"route": {
            "stage": stage, "harness": harness, "role": f"{stage}.{harness}",
            "model": model, "effort": effort, "complexity": complexity or "medium",
            "quota_source": quota_source, "reason": reason,
            "requested_harness": operating_harness, "effective_harness": harness,
        }},
    )


def _log_route_failure(stage: str, cause: str, **details: Any) -> None:
    """Emit a machine-readable fail-closed reason without exposing quota probe details."""
    failure = {"stage": stage, "cause": cause, **details}
    logger.warning("route_failed stage=%s cause=%s", stage, cause, extra={"route_failure": failure})


def _policy_allows(project_id: str, harness: str) -> bool:
    from core.enterprise.enforcement import provider_policy_rejection

    return provider_policy_rejection(project_id, harness) is None


def _policy_rejection(project_id: str, harness: str) -> Optional[dict[str, Any]]:
    from core.enterprise.enforcement import provider_policy_rejection

    return provider_policy_rejection(project_id, harness)


def _planning_high_tier_healthy(
    stage_cfg: StageRoute,
    implementing_harness: Optional[str],
    caps: set[str],
    excluded_harnesses: set[str],
    excluded_pairs: set[tuple[str, Optional[str]]],
    cooldowns: dict[str, Any],
    lookup: Callable[[str], Optional[float]],
    critical_threshold: float,
    project_id: Optional[str],
) -> bool:
    """True when Claude or Codex has healthy quota (> critical floor and not cooling) for planning."""
    for h, m in _resolve_cascade(stage_cfg, implementing_harness):
        if h not in ("claude", "codex"):
            continue
        if f"harness:{h}" not in caps:
            continue
        if h in excluded_harnesses or (h, m) in excluded_pairs:
            continue
        if h == "codex" and codex_headless_blocked():
            continue
        if project_id and not _policy_allows(project_id, h):
            continue
        if _in_cooldown(h, cooldowns):
            continue
        prov = _HARNESS_TO_PROVIDER.get(h, h)
        rem = lookup(prov)
        if rem is not None and rem > critical_threshold:
            return True
    return False


def resolve_pareto_openrouter_model(
    stage: str,
    fallback_model: Optional[str] = None,
    domain: str = "coding",
) -> str:
    """Dynamically resolves the optimal model from the daily Pareto frontier.

    Never hard-codes models; queries the daily updated benchmark ledger and selects
    non-dominated Pareto frontier models.
    For high-intelligence stages (planning, architecture):
      Requires frontier high-tier intelligence (coding/reasoning score >= 85.0),
      e.g. class GPT Sol, Claude Opus, DeepSeek Pro.
    For development stages:
      Selects the optimal coding Pareto model balancing capability and efficiency.
    """
    try:
        from core.benchmarks.fetcher import ensure_daily_benchmark
        from core.benchmarks.models import ModelTier

        ledger = ensure_daily_benchmark()
        if ledger and ledger.models:
            forbidden = set(_DEFAULT_FORBIDDEN_AUTONOMOUS_MODELS)
            candidates = [
                m for m in ledger.models.values()
                if not any(f in m.model_id.lower() for f in forbidden)
            ]
            if stage in ("planning", "architecture"):
                high_cands = [
                    m for m in candidates
                    if (m.coding_score or 0.0) >= 85.0
                    and (is_high_tier_model(m.model_id) or getattr(m, "tier", None) == ModelTier.FRONTIER_HIGH)
                ]
                if high_cands:
                    high_cands.sort(
                        key=lambda m: (m.is_pareto_coding, m.coding_score or 0.0),
                        reverse=True,
                    )
                    return high_cands[0].model_id
            elif stage in ("development", "coding"):
                dev_cands = [
                    m for m in candidates
                    if (m.coding_score or 0.0) >= 80.0
                    and getattr(m, "tier", None) in (
                        ModelTier.FRONTIER_HIGH,
                        ModelTier.BALANCED_MID,
                        "frontier_high",
                        "balanced_mid",
                        "high",
                        "mid",
                    )
                ]
                if dev_cands:
                    dev_cands.sort(
                        key=lambda m: (
                            m.is_pareto_coding,
                            (m.coding_score or 0.0) / max(getattr(m, "cost_per_task", 0.01) or 0.01, 0.001),
                        ),
                        reverse=True,
                    )
                    return dev_cands[0].model_id
    except Exception as exc:  # noqa: BLE001
        logger.debug("Dynamic Pareto model lookup failed (%s); using fallback %s", exc, fallback_model)

    return fallback_model or resolve_model("planning.openrouter")


_OPENROUTER_CARD_TTL_S = 120.0
_openrouter_card_cache: tuple[float, Any, Any] = (0.0, None, None)


def _openrouter_card() -> Any:
    """Credit card of the OpenRouter account (balance and month spend), cached briefly; None on failure."""
    global _openrouter_card_cache
    try:
        from core.usage.api_credits import ApiCreditsMonitor

        stamp, card, source = _openrouter_card_cache
        if card is not None and source is ApiCreditsMonitor and time.monotonic() - stamp < _OPENROUTER_CARD_TTL_S:
            return card
        card = ApiCreditsMonitor().inspect_openrouter()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to verify OpenRouter credits: %s", exc)
        return None
    _openrouter_card_cache = (time.monotonic(), card, ApiCreditsMonitor)
    return card


def _check_openrouter_monthly_budget(cfg: RoutingConfig) -> None:
    """Dispara alerta critico quando o gasto mensal do OpenRouter atinge o limiar do teto."""
    try:
        card = _openrouter_card()
        if card and card.current_month_spend_usd is not None:
            monthly_cap = getattr(cfg.run_caps, "openrouter_monthly_cap_usd", 10.0)
            threshold = getattr(cfg.run_caps, "openrouter_alert_threshold", 0.80)
            if card.current_month_spend_usd >= monthly_cap * threshold:
                from core.notifications.models import AlertCategory, AlertSeverity
                from core.notifications.service import NotificationService

                svc = NotificationService(cooldown_minutes=60)
                svc.dispatch(
                    title="Alerta de Orcamento OpenRouter",
                    message=(
                        f"O consumo mensal do OpenRouter atingiu US$ {card.current_month_spend_usd:.2f} "
                        f"(teto aprovado: US$ {monthly_cap:.2f}, {threshold * 100:.0f}% atingido).\n"
                        f"Credito disponivel: US$ {card.available_credit_usd or 0:.2f}."
                    ),
                    category=AlertCategory.EXECUTION_BUDGET,
                    severity=AlertSeverity.CRITICAL,
                )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falha ao checar alerta de orcamento OpenRouter: %s", exc)


def _elect_openrouter(
    stage: str,
    stage_cfg: StageRoute,
    cfg: RoutingConfig,
    balance_lookup: Optional[Callable[[], Optional[float]]],
) -> Optional[tuple[str, str]]:
    if _openrouter_has_credits(balance_lookup, cfg.run_caps.openrouter_monthly_cap_usd):
        _check_openrouter_monthly_budget(cfg)
        if stage != "review" and (stage_cfg.openrouter_model in (None, "pareto", "dynamic") or os.environ.get("DARKFAC_OPENROUTER_DYNAMIC_PARETO") == "1"):
            return "openrouter", resolve_pareto_openrouter_model(stage, fallback_model=stage_cfg.openrouter_model)
        return "openrouter", stage_cfg.openrouter_model
    logger.warning("OpenRouter fallback skipped: account disconnected, balance non-positive or monthly cap reached.")
    return None


def _independent_openrouter(route: Optional[tuple[str, str]], implementing_harness: Optional[str]) -> Optional[tuple[str, str]]:
    if route is None or implementing_harness is None:
        return route
    registry = get_registry()
    impl_id = registry.roles.get(f"development.{implementing_harness}")
    impl = next((m for m in registry.models if m.id == impl_id), None)
    reviewer_id = _resolve_role_ref(route[1])
    reviewer = next((m for m in registry.models
                     if reviewer_id in [m.id, *m.aliases, *m.gateway_ids, *m.cli_ids]), None)
    if impl is not None and reviewer is not None and impl.family == reviewer.family:
        for role in ("review.openrouter", "distill.openrouter"):
            fallback = next((m for m in registry.models if m.id == registry.roles.get(role)), None)
            if fallback is not None and fallback.family != impl.family and not fallback.forbidden_autonomous and fallback.status == "active":
                return route[0], fallback.id
    if impl is None or reviewer is None or impl.family == reviewer.family:
        logger.warning("OpenRouter review refused: independent model family not verified")
        return None
    return route


def _openrouter_has_credits(
    balance_lookup: Optional[Callable[[], Optional[float]]], monthly_cap_usd: Optional[float] = None
) -> bool:
    """OpenRouter needs a verified positive balance and a month spend under the monthly cap.

    Unknown month spend does not block while the balance is known and positive.
    """
    if balance_lookup is not None:
        bal = balance_lookup()
        return bal is not None and bal > 0.0
    card = _openrouter_card()
    if card is None or not (card.is_connected and card.available_credit_usd is not None and card.available_credit_usd > 0.0):
        return False
    spent = card.current_month_spend_usd
    if monthly_cap_usd is not None and spent is not None and spent >= monthly_cap_usd:
        logger.warning("OpenRouter monthly cap reached (spent=%.2f cap=%.2f)", spent, monthly_cap_usd)
        return False
    return True


def _openrouter_run_spend(ticket_id: Optional[str]) -> float:
    """Dollars the ticket's run already spent on OpenRouter, read from the usage ledger."""
    if not ticket_id:
        return 0.0
    try:
        from core.usage.ledger import ModelUsageLedger

        return ModelUsageLedger().spent_usd(ticket_id, "openrouter")
    except Exception as exc:  # noqa: BLE001
        logger.debug("OpenRouter run spend unavailable for %s: %s", ticket_id, exc)
        return 0.0


_OPENROUTER_EMPTY_EDITS_LIMIT = 2


def record_openrouter_edits(
    applied_files: int, *, config: Optional[RoutingConfig] = None, cooldown_path: Optional[Path] = None
) -> None:
    """Cool OpenRouter down after consecutive write runs that applied edits to 0 files."""
    path = cooldown_path or default_cooldown_path()
    counter = path.with_name("openrouter_empty_edits.json")
    try:
        count = int(json.loads(counter.read_text(encoding="utf-8")).get("count", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        count = 0
    count = 0 if applied_files > 0 else count + 1
    if count >= _OPENROUTER_EMPTY_EDITS_LIMIT:
        cfg = config or load_routing_config()
        until = datetime.now(timezone.utc) + timedelta(minutes=max(cfg.cooldown_default_minutes, 0))
        data = _load_cooldowns(path)
        data["openrouter"] = {
            "until": until.isoformat(), "reason": "no_edits_applied", "model": None,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_cooldowns(path, data)
        logger.warning("OpenRouter in cooldown until %s: %d runs applied edits to 0 files", until.isoformat(), count)
        count = 0
    try:
        counter.parent.mkdir(parents=True, exist_ok=True)
        counter.write_text(json.dumps({"count": count}), encoding="utf-8")
    except OSError as exc:
        logger.debug("openrouter empty-edits counter not written: %s", exc)


def _pick_winner(
    stage: str,
    complexity: Optional[str],
    operating: Optional[str],
    eligible: list[tuple[str, Optional[str], float]],
    extra_eligible: list[tuple[str, Optional[str], float]],
    preferred_unknown: list[tuple[str, Optional[str]]],
    unknown_quota: list[tuple[str, Optional[str]]],
    slack_fn: Callable[[str], Optional[float]],
    execution_context: ExecutionContext,
    unknown_quota_last_resort_ok: Optional[bool],
    quota_lookup: Optional[Callable[[str], Optional[float]]],
    cfg: Optional[RoutingConfig] = None,
) -> Optional[tuple[str, Optional[str]]]:
    preferred = ([cand for cand in eligible if cand[0] == operating] or extra_eligible) if operating else []
    if preferred:
        winner = _rank_eligible(stage, complexity, preferred, cfg=cfg)
        logger.info(
            "operating_harness_preferred harness=%s remaining=%.1f stage=%s",
            winner[0], next(item[2] for item in preferred if (item[0], item[1]) == winner), stage,
        )
        return winner
    if preferred_unknown:
        winner = preferred_unknown[0]
        provider_id = _HARNESS_TO_PROVIDER.get(winner[0], winner[0])
        reason: QuotaDiagnosisReason = "unknown"
        if quota_lookup is None:
            reason = _quota_headroom_diagnosis(provider_id)[1]
        logger.warning(
            "operating_harness_quota_degraded harness=%s state=unknown reason=%s policy=allow_interactive",
            winner[0], reason,
        )
        return winner
    if eligible:
        return _rank_eligible(stage, complexity, eligible, _slack_by_candidate(stage, eligible, slack_fn), cfg=cfg)

    if stage == "development":
        allow_unknown = True  # degrade, do not refuse: try the subscription before OpenRouter
    else:
        allow_unknown = unknown_quota_last_resort() if unknown_quota_last_resort_ok is None else unknown_quota_last_resort_ok
    if allow_unknown and unknown_quota:
        winner = unknown_quota[0]
        logger.warning(
            "route_degraded=unknown_quota stage=%s harness=%s: no known healthy quota; trying the subscription "
            "before OpenRouter (rate limits fall to the cooldown)",
            stage, winner[0],
        )
        return winner
    return None


def _with_coordinator_reserve(
    lookup: Callable[[str], Optional[float]],
    cfg: RoutingConfig,
    execution_context: str,
    cooldown_path: Optional[Path] = None,
    coordinator_heartbeat_path: Optional[Path] = None,
) -> Callable[[str], Optional[float]]:
    """USR-490 / USR-528: for the fleet, `claude` at or below reserve reads as exhausted while coordinator is active."""
    if execution_context != "headless" or cfg.coordinator_reserve_pct <= 0:
        return lookup
    hb_path = coordinator_heartbeat_path or (
        (cooldown_path.parent / "coordinator_heartbeat.json")
        if cooldown_path is not None
        else default_coordinator_heartbeat_path()
    )
    if not is_coordinator_session_active(hb_path, ttl_minutes=float(cfg.coordinator_heartbeat_ttl_minutes)):
        return lookup

    def reserved(provider_id: str) -> Optional[float]:
        remaining = lookup(provider_id)
        if provider_id == _HARNESS_TO_PROVIDER.get("claude") and remaining is not None and remaining <= cfg.coordinator_reserve_pct:
            logger.info("pick: claude held back for the coordinator reserve (remaining=%s)", remaining)
            return 0.0
        return remaining

    return reserved


@dataclass
class _PolicyAudit:
    candidates: int = 0
    nonblocked: int = 0
    barrier: bool = False
    refusals: list[dict[str, Any]] = field(default_factory=list)

    def record_candidate(self, refusal: Optional[dict[str, Any]] = None) -> None:
        """Count a route candidate and whether the data policy refused it."""
        self.candidates += 1
        if refusal is None:
            self.nonblocked += 1
        else:
            self.refusals.append(refusal)

    def record_independent_barrier(self) -> None:
        """Prevent a policy refusal from masking an independent route failure."""
        self.barrier = True

    def data_policy_cause(self, project_id: str) -> Optional[dict[str, Any]]:
        """Return a cause only when policy refusals explain every evaluated route candidate."""
        if not self.candidates or self.nonblocked or self.barrier or not self.refusals:
            return None

        first = self.refusals[0]
        host_diagnostics: dict[tuple[Any, ...], dict[str, Any]] = {}
        for refusal in self.refusals:
            for diagnostic in refusal.get("host_diagnostics", []):
                key = (
                    diagnostic.get("code"),
                    diagnostic.get("project_id"),
                    diagnostic.get("shared_source_path"),
                    diagnostic.get("local_source_path"),
                    diagnostic.get("effective_source_path"),
                )
                host_diagnostics[key] = diagnostic
        return {
            "code": "data_policy",
            "project_id": project_id,
            "source_file": first["source_file"],
            "providers": sorted({item["provider"] for item in self.refusals}),
            "restriction": first["restriction"],
            "host_diagnostics": list(host_diagnostics.values()),
        }


def _openrouter_fallback(
    stage: str,
    stage_cfg: StageRoute,
    cfg: RoutingConfig,
    required_mode: str,
    excluded_harnesses: set[str],
    no_local_available: bool,
    all_exhausted: bool,
    forbidden_models: set[str],
    cooldowns: dict[str, Any],
    spent_usd: float,
    ticket_id: Optional[str],
    openrouter_balance_lookup: Optional[Callable[[], Optional[float]]],
    implementing_harness: Optional[str],
    project_id: Optional[str],
    policy_diagnostic: Optional[dict[str, Any]],
    policy: _PolicyAudit,
) -> Optional[tuple[str, Optional[str]]]:
    """Try OpenRouter and report when data policy alone removed every usable provider."""
    allow_openrouter = stage_cfg.openrouter_ok or all_exhausted
    candidate = (
        supports("openrouter", required_mode)
        and "openrouter" not in excluded_harnesses
        and (stage not in HIGH_TIER_ONLY_STAGES or no_local_available or is_high_tier_model(stage_cfg.openrouter_model))
        and stage_cfg.openrouter_model
        and stage_cfg.openrouter_model.lower().strip() not in forbidden_models
        and allow_openrouter
        and not _in_cooldown("openrouter", cooldowns)
        and max(spent_usd, _openrouter_run_spend(ticket_id)) < cfg.run_caps.openrouter_usd
    )
    if candidate:
        refusal = _policy_rejection(project_id, "openrouter") if project_id else None
        if refusal is not None:
            # A policy denial is causal only when OpenRouter otherwise has verified credit.
            # Without credit, the missing route has an independent budget cause.
            if _openrouter_has_credits(openrouter_balance_lookup, cfg.run_caps.openrouter_monthly_cap_usd):
                policy.record_candidate(refusal)
            else:
                policy.record_independent_barrier()
        else:
            if project_id:
                policy.record_candidate()
            route = _elect_openrouter(stage, stage_cfg, cfg, openrouter_balance_lookup)
            if route is not None:
                return _independent_openrouter(route, implementing_harness) if stage == "review" else route

    if policy_diagnostic is not None and project_id:
        cause = policy.data_policy_cause(project_id)
        if cause is not None:
            policy_diagnostic.update(cause)
    return None


def _evaluate_pick_candidates(
    stage: str,
    stage_cfg: Any,
    cfg: RoutingConfig,
    caps: set[str],
    required_mode: str,
    excluded_harnesses: set[str],
    excluded_pairs: set[tuple[str, str]],
    implementing_harness: Optional[str],
    operating: Optional[str],
    execution_context: Optional[ExecutionContext],
    claude_or_codex_healthy: bool,
    cooldowns: dict[str, Any],
    lookup: Callable[[str], Optional[float]],
    critical_threshold: float,
    project_id: Optional[str],
    extra_candidate: Optional[tuple[str, Optional[str]]],
) -> tuple[
    list[tuple[str, Optional[str], bool, bool, Optional[float]]],
    list[tuple[str, Optional[str], float]],
    list[tuple[str, Optional[str], float]],
    list[tuple[str, Optional[str]]],
    list[tuple[str, Optional[str]]],
    _PolicyAudit,
]:
    """Evaluate all routable stage candidates against cooldown, policy, and quota thresholds."""
    evaluated: list[tuple[str, Optional[str], bool, bool, Optional[float]]] = []
    eligible: list[tuple[str, Optional[str], float]] = []
    extra_eligible: list[tuple[str, Optional[str], float]] = []
    preferred_unknown: list[tuple[str, Optional[str]]] = []
    unknown_quota: list[tuple[str, Optional[str]]] = []
    policy = _PolicyAudit()

    for harness, model in _routable_candidates(
        stage, stage_cfg, cfg, caps, required_mode, excluded_harnesses, excluded_pairs, implementing_harness,
        operating, execution_context,
    ):
        # Degrade, do not refuse: with no healthy high-tier subscription, a mid-tier one plans before OpenRouter.
        is_planning_contingency = stage == "planning" and not claude_or_codex_healthy and model is not None
        if stage in HIGH_TIER_ONLY_STAGES and not is_high_tier_model(model) and not is_planning_contingency:
            logger.info("pick: %s/%s skipped for stage %s (not a high-tier model)", harness, model, stage)
            continue
        cooling = _in_cooldown(harness, cooldowns)
        provider_id = _HARNESS_TO_PROVIDER.get(harness, harness)
        if project_id:
            refusal = _policy_rejection(project_id, harness)
            policy.record_candidate(refusal)
            if refusal is not None:
                continue  # USR-174: per-project data policy refuses this harness/provider
        remaining = None if cooling else lookup(provider_id)
        if cooling:
            logger.info("pick: harness %s skipped for stage %s (in cooldown)", harness, stage)

        is_critical = remaining is None or remaining <= critical_threshold
        if is_critical and not cooling:
            logger.info(
                "pick: harness %s quota is %s for stage %s (remaining=%s, floor=%.1f)",
                harness, "critical" if remaining is not None else "unknown", stage, remaining, critical_threshold,
            )

        if (harness, model) == extra_candidate:
            if not cooling and not is_critical and remaining is not None:
                extra_eligible.append((harness, model, remaining))
            elif not cooling and remaining is None and harness == operating:
                preferred_unknown.append((harness, model))
            continue

        evaluated.append((harness, model, cooling, is_critical, remaining))
        if not cooling and not is_critical and remaining is not None:
            eligible.append((harness, model, remaining))
        elif not cooling and remaining is None:
            unknown_quota.append((harness, model))
            if harness == operating:
                preferred_unknown.append((harness, model))

    return evaluated, eligible, extra_eligible, preferred_unknown, unknown_quota, policy


def _finalize_pick_winner(
    stage: str,
    winner: tuple[str, Optional[str]],
    *,
    complexity: Optional[str],
    operating: Optional[str],
    cfg: RoutingConfig,
    reserve_quota: bool,
    ticket_id: Optional[str],
    quota_lookup: Optional[Callable[[str], Optional[float]]],
) -> tuple[str, Optional[str]]:
    """Log, optionally reserve quota for, and return the winning route key."""
    if stage in HIGH_TIER_ONLY_STAGES and not is_high_tier_model(winner[1]):
        logger.warning("planning_degraded=true harness=%s: no high-tier subscription available", winner[0])
    if reserve_quota:
        try:
            from core.usage.reservation import QuotaReservationManager

            prov = _HARNESS_TO_PROVIDER.get(winner[0], winner[0])
            QuotaReservationManager().reserve(prov, winner[0], ticket_id=ticket_id)
        except Exception as exc:
            logger.debug("Failed reserving quota for %s: %s", winner, exc)
    selected_model, selected_effort = harness_cli_pin(
        winner[0], winner[1], stage=stage, config=cfg, complexity=complexity
    )
    reason = (
        "operating_harness_preference" if operating and winner[0] == operating
        else "complexity_tier" if (complexity or "").lower() in ("high", "critical") or stage in ("planning", "architecture")
        else "dynamic_headroom"
    )
    _log_route_decision(
        stage=stage, harness=winner[0], model=selected_model, effort=selected_effort,
        complexity=complexity, operating_harness=operating,
        quota_source="injected_lookup" if quota_lookup is not None else "live_usage_snapshot",
        reason=reason,
    )
    return winner[0], winner[1]


def pick(
    stage: str,
    host_caps: Iterable[str],
    exclude: Iterable[Any] = (),
    *,
    implementing_harness: Optional[str] = None,
    spent_usd: float = 0.0,
    config: Optional[RoutingConfig] = None,
    quota_lookup: Optional[Callable[[str], Optional[float]]] = None,
    cooldown_path: Optional[Path] = None,
    complexity: Optional[str] = None,
    reserve_quota: bool = False,
    ticket_id: Optional[str] = None,
    openrouter_balance_lookup: Optional[Callable[[], Optional[float]]] = None,
    mode: Optional[str] = None,
    unknown_quota_last_resort_ok: Optional[bool] = None,
    operating_harness: Optional[str] = None,
    project_id: Optional[str] = None,
    slack_lookup: Optional[Callable[[str], Optional[float]]] = None,
    execution_context: Optional[ExecutionContext] = None,
    coordinator_heartbeat_path: Optional[Path] = None,
    policy_diagnostic: Optional[dict[str, Any]] = None,
) -> Optional[tuple[str, Optional[str]]]:
    """Pick a (harness, model) for `stage`, or None if nothing is eligible right now.

    `mode` is the agent mode the caller will request (`read`/`write`); when None it is derived from
    the stage (`STAGE_MODES`).

    `execution_context` is `interactive` for an owner-operated chat and `headless` for fleet/worker
    routing. Headless development excludes Antigravity, even if present in host capabilities.
    Headless review also excludes it while `antigravity_headless_review_supported` is false
    (USR-582): the CLI cannot wait for a terminal verdict, and the skip does not open a review round.
    `operating_harness` is the owner-operated harness; when None it comes from
    `DARKFAC_OPERATING_HARNESS` or autodetection. It only matters in interactive development.

    Enforces:
    0. Filter out harnesses that do not declare `mode` (before any headroom ranking).
    1. Filter out accounts in cooldown, missing from host_caps, forbidden models,
       and accounts with unknown or CRITICAL quota (<= 15.0%, except for the explicitly logged
       interactive operating-harness degraded route).
    1b. Interactive operating-harness preference in development: an operator with known quota above
       the critical floor is elected ahead of ranking. Unknown/stale quota remains eligible with a
       structured warning; known quota at/below the floor, cooldown and other filters still exclude it.
    2. Dynamic Headroom prioritization:
       - High complexity / planning: prefers Claude Opus / GPT Sol if eligible,
         falling back to highest headroom.
       - Low complexity: prefers GPT Luna xhigh / Gemini Flash if eligible.
       - Medium complexity / default: development sorts by weekly slack (remaining % of the weekly window
         divided by hours until its reset, higher first; headroom when any candidate lacks a reset);
         other stages sort strictly by remaining headroom descending.
    2b. Development always accepts unknown quota in degraded mode (`route_degraded=unknown_quota`). Other stages retain the
       optional bootstrap (`DARKFAC_ROUTING_UNKNOWN_QUOTA=last_resort`, or
       `unknown_quota_last_resort_ok=True`):
       when no candidate has known healthy quota, a subscription harness whose quota is UNKNOWN (never
       one known critical, nor one in cooldown) is elected, in cascade order, before OpenRouter.
       Default off: unknown quota stays fail-closed for the subscription itself.
    3. OpenRouter contingency when it declares the required mode, a model is configured, confirmed
       credit is positive, the month spend is under `openrouter_monthly_cap_usd`, the run spend (the larger of
       `spent_usd` and the ticket's ledger total) is under the run cap, OpenRouter is not cooling down, and either the stage sets
       `openrouter_ok` or every evaluated subscription is known-exhausted. Unknown or critical
       subscription quota never elects that subscription; with credit, OpenRouter is the route.
    """
    cfg = config or load_routing_config()
    if policy_diagnostic is not None:
        policy_diagnostic.clear()
    stage_cfg = cfg.stages.get(stage)
    if stage_cfg is None:
        _log_route_failure(stage, cfg.configuration_error or "stage_not_configured")
        return None
    required_mode = mode or stage_mode(stage)

    explicit_context, effective_context = _resolve_execution_context(execution_context)
    caps = set(host_caps)
    excluded_harnesses, excluded_pairs = _split_exclude(exclude)
    cooldowns = _load_cooldowns(cooldown_path or default_cooldown_path())
    lookup = _with_coordinator_reserve(quota_lookup or _default_quota_headroom, cfg, effective_context, cooldown_path, coordinator_heartbeat_path)
    critical_threshold = cfg.pressure_thresholds.get("critical", _DEFAULT_PRESSURE_THRESHOLDS["critical"])
    forbidden_models = set(m.lower().strip() for m in cfg.forbidden_autonomous_models)

    operating = (
        resolve_operating_harness(operating_harness)
        if stage == "development" and effective_context == "interactive"
        else None
    )
    extra_candidate = _extra_operating_candidate(_resolve_cascade(stage_cfg, implementing_harness), operating)
    slack_fn = slack_lookup or (_default_weekly_slack if quota_lookup is None else (lambda _provider: None))
    claude_or_codex_healthy = (
        _planning_high_tier_healthy(
            stage_cfg, implementing_harness, caps, excluded_harnesses, excluded_pairs,
            cooldowns, lookup, critical_threshold, project_id,
        )
        if stage == "planning"
        else False
    )

    evaluated, eligible, extra_eligible, preferred_unknown, unknown_quota, policy = _evaluate_pick_candidates(
        stage, stage_cfg, cfg, caps, required_mode, excluded_harnesses, excluded_pairs, implementing_harness,
        operating, explicit_context, claude_or_codex_healthy, cooldowns, lookup, critical_threshold,
        project_id, extra_candidate,
    )

    winner = _pick_winner(
        stage, complexity, operating, eligible, extra_eligible, preferred_unknown,
        unknown_quota, slack_fn, effective_context, unknown_quota_last_resort_ok, quota_lookup,
        cfg=cfg,
    )

    if winner is not None:
        return _finalize_pick_winner(
            stage, winner, complexity=complexity, operating=operating, cfg=cfg,
            reserve_quota=reserve_quota, ticket_id=ticket_id, quota_lookup=quota_lookup,
        )

    all_exhausted = bool(evaluated) and all(
        cooling or (rem is not None and rem <= critical_threshold) for _, _, cooling, _, rem in evaluated
    )
    no_local_available = not evaluated or all_exhausted
    return _openrouter_fallback(
        stage, stage_cfg, cfg, required_mode, excluded_harnesses, no_local_available, all_exhausted,
        forbidden_models, cooldowns, spent_usd, ticket_id, openrouter_balance_lookup,
        implementing_harness, project_id, policy_diagnostic, policy,
    )


# --------------------------------------------------------------------------
# When can a route come back? (USR-87)
# --------------------------------------------------------------------------

# Never ask a job to wake up sooner than this: a cooldown that ends "in 5 seconds" would otherwise
# turn the wait into a busy loop of claims.
MIN_ROUTE_WAIT_SECONDS = 60.0

ResetLookup = Callable[[str], Optional[datetime]]


def _aware_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _default_quota_reset(provider_id: str, critical_threshold: float = QUOTA_FLOOR_MIN) -> Optional[datetime]:
    """When `provider_id` is expected back above the critical quota threshold, per `core.usage`.

    The account's snapshot lists quota windows with an optional `resets_at`; the account is usable
    again once EVERY window at or under the threshold has reset, so this is the latest of those
    resets. `None` when the account is not exhausted, a limiting window has no known reset, or the
    snapshot is unavailable (the caller then falls back to the default wait).
    """
    try:
        from core.usage.adapters import build_default_adapters

        provider_dir = state_root() / "usage" / "providers"
        for adapter in build_default_adapters(provider_dir):
            if adapter.spec.provider_id != provider_id:
                continue
            exhausted = [
                window
                for window in _routing_windows(adapter.inspect().windows)
                if window.remaining_percent is not None and window.remaining_percent <= critical_threshold
            ]
            resets = [_parse_until(window.resets_at) for window in exhausted]
            if not resets or any(reset is None for reset in resets):
                return None
            return max(reset for reset in resets if reset is not None)
    except Exception as exc:  # pragma: no cover - defensive, a snapshot problem only costs precision
        logger.debug("Quota reset lookup failed for provider %s: %s", provider_id, exc)
    return None


def earliest_route_available_at(
    stage: str,
    host_caps: Iterable[str],
    config: Optional[RoutingConfig] = None,
    *,
    now: Optional[datetime] = None,
    mode: Optional[str] = None,
    implementing_harness: Optional[str] = None,
    exclude: Iterable[Any] = (),
    cooldown_path: Optional[Path] = None,
    reset_lookup: Optional[ResetLookup] = None,
    operating_harness: Optional[str] = None,
    execution_context: Optional[ExecutionContext] = None,
) -> datetime:
    """When to look for a route again after `pick(stage, ...)` found none (timezone-aware UTC).

    The earliest of
      * the end of the cooldown of each cascade candidate that is eligible for this host/mode (the
        same filter `pick()` applies before cooldown/quota),
      * the next known quota reset of each eligible candidate that is not cooling but sits at or
        under the critical threshold (`reset_lookup(provider_id)`, default: the `core.usage`
        snapshot's `resets_at`),
      * `now + cooldown_default_minutes` (60 by default), which is therefore also the answer when
        nothing is known.

    For the `development` stage the operating harness (USR-109), when it is not in the cascade, counts as
    one more candidate, since `pick()` would elect it the moment it is usable again.

    Times in the past are ignored and the result is never sooner than `MIN_ROUTE_WAIT_SECONDS`
    from `now`. Callers turn it into `retry` with `not_before=<iso>` instead of parking the run on a
    human: no route is a condition of time, not a decision of the owner.
    """
    cfg = config or load_routing_config()
    current = _aware_utc(now or datetime.now(timezone.utc))
    fallback = current + timedelta(minutes=max(cfg.cooldown_default_minutes, 0))
    floor = current + timedelta(seconds=MIN_ROUTE_WAIT_SECONDS)

    stage_cfg = cfg.stages.get(stage)
    if stage_cfg is None:
        return max(fallback, floor)

    explicit_context, effective_context = _resolve_execution_context(execution_context)
    excluded_harnesses, excluded_pairs = _split_exclude(exclude)
    operating = (
        resolve_operating_harness(operating_harness)
        if stage == "development" and effective_context == "interactive"
        else None
    )
    candidates = _routable_candidates(
        stage, stage_cfg, cfg, set(host_caps), mode or stage_mode(stage),
        excluded_harnesses, excluded_pairs, implementing_harness, operating,
        execution_context=explicit_context,
    )
    cooldowns = _load_cooldowns(cooldown_path or default_cooldown_path())
    critical = cfg.pressure_thresholds.get("critical", _DEFAULT_PRESSURE_THRESHOLDS["critical"])
    lookup = reset_lookup or (lambda provider_id: _default_quota_reset(provider_id, critical))

    times: list[datetime] = [fallback]
    for harness, _model in candidates:
        entry = cooldowns.get(harness)
        until = _parse_until(entry.get("until")) if isinstance(entry, dict) else None
        if until is not None and until > current:
            times.append(until)
            continue
        try:
            reset = lookup(_HARNESS_TO_PROVIDER.get(harness, harness))
        except Exception as exc:  # a broken probe must not stop the wait from being scheduled
            logger.debug("Quota reset lookup failed for harness %s: %s", harness, exc)
            reset = None
        if reset is not None:
            reset = _aware_utc(reset)
            if reset > current:
                times.append(reset)
    return max(min(times), floor)
