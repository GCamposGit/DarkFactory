"""Deterministic token forecasting and quota-aware execution policy."""

from __future__ import annotations

import math
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field
from core.models.registry import QUOTA_FLOOR_MIN

from core.usage.models import (
    ProviderAccountUsage,
    snapshot_age_seconds,
)


class TokenPressure(str, Enum):
    """Pressure applied to subscription token windows."""

    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    GUARDED = "guarded"
    STRESSED = "stressed"
    CRITICAL = "critical"


class TaskTokenEstimate(BaseModel):
    """Small, explainable estimate used before a task starts."""

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    confidence: float = Field(ge=0.0, le=1.0)
    method: str


class TokenStressPlan(BaseModel):
    """Execution controls selected from task cost and account headroom."""

    pressure: TokenPressure
    remaining_percent: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    selected_provider: Optional[str] = None
    selected_account_label: Optional[str] = None
    evaluated_accounts: int = Field(ge=0)
    failover_required: bool = False
    use_paid_api: bool = False
    prefer_local: bool = False
    prefer_scripts: bool = False
    defer_frontier_work: bool = False
    modular_delivery: bool = False
    reasoning_effort: str
    max_output_tokens: int = Field(ge=128)
    block_output_tokens: int = Field(ge=128)
    task_priority: str
    selection_objective: str
    estimate: TaskTokenEstimate
    rationale: str


_BASE_TOKENS = {
    "architecture": (2200, 1600),
    "plan": (1900, 1300),
    "prd": (2100, 1500),
    "research": (2600, 1300),
    "topic_research": (3200, 1700),
    "coding": (1600, 1200),
    "implement": (1600, 1200),
    "review": (1800, 900),
    "testing": (700, 450),
    "test": (700, 450),
    "validate": (500, 300),
    "anti_slop": (650, 500),
    "content": (900, 1000),
    "visual": (500, 350),
}
_COMPLEXITY_FACTOR = {"low": 0.65, "medium": 1.0, "high": 1.55, "critical": 2.15}
_LOCAL_FRIENDLY_TASKS = {
    "anti_slop",
    "anti_slop_scrub",
    "boilerplate",
    "lint_content",
    "script",
    "testing",
    "test",
    "validate",
}
_FRONTIER_HEAVY_TASKS = {"architecture", "plan", "prd", "research", "topic_research", "papers"}
_PAID_API_PROVIDERS = {"deepseek", "openrouter", "siliconflow"}


def estimate_task_tokens(
    task_type: str,
    complexity: str = "medium",
    description: str = "",
    expected_steps: int = 1,
) -> TaskTokenEstimate:
    """Forecast token use with a cheap deterministic heuristic.

    The estimate intentionally needs no tokenizer or model call. It combines a
    task-class baseline, roughly four characters per prompt token, complexity,
    and a bounded multi-step penalty. Runtime telemetry can replace the
    baselines later without changing the public contract.
    """

    normalized_task = task_type.strip().lower()
    normalized_complexity = complexity.strip().lower()
    base_input, base_output = _BASE_TOKENS.get(normalized_task, (1200, 800))
    factor = _COMPLEXITY_FACTOR.get(normalized_complexity, 1.0)
    prompt_tokens = math.ceil(len(description) / 4)
    bounded_steps = max(1, min(expected_steps, 12))
    input_multiplier = 1.0 + (bounded_steps - 1) * 0.12
    output_multiplier = 1.0 + (bounded_steps - 1) * 0.08
    input_tokens = max(128, math.ceil((base_input + prompt_tokens) * factor * input_multiplier))
    output_tokens = max(128, math.ceil(base_output * factor * output_multiplier))
    confidence = 0.72 if normalized_task in _BASE_TOKENS else 0.55
    return TaskTokenEstimate(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        confidence=confidence,
        method="task baseline + chars/4 + complexity + bounded step multiplier",
    )


_DEGRADED_MAX_AGE_SECONDS = 6 * 3600
_DEGRADED_MARGIN_POINTS = 10.0


def _quota_headroom(account: ProviderAccountUsage) -> Optional[float]:
    """Return the most restrictive known quota window.

    A healthy short window cannot compensate for an exhausted weekly/monthly
    window (or vice versa), so routing must respect both horizons.
    """
    status = account.status.value
    routing_windows = [w for w in account.windows if w.metric != "model_specific_pool"] or list(account.windows)
    known = [float(w.remaining_percent) for w in routing_windows if w.remaining_percent is not None]
    if status == "degraded":
        # A degraded probe with filled windows (younger than 6 h) is read pessimistically, not ignored.
        age = snapshot_age_seconds(account.checked_at)
        if not known or age is None or age >= _DEGRADED_MAX_AGE_SECONDS:
            return None
        return max(0.0, min(known) - _DEGRADED_MARGIN_POINTS)
    if status not in {"connected", "limited"} or account.plausibility_flags:
        return None
    if status == "limited":
        return 0.0
    return min(known) if known else None


def _pressure_for(remaining_percent: Optional[float]) -> TokenPressure:
    if remaining_percent is None:
        return TokenPressure.UNKNOWN
    if remaining_percent <= QUOTA_FLOOR_MIN:
        return TokenPressure.CRITICAL
    if remaining_percent <= 25.0:
        return TokenPressure.STRESSED
    if remaining_percent <= 50.0:
        return TokenPressure.GUARDED
    return TokenPressure.HEALTHY


_PROVIDER_TOKEN_RATES: dict[str, tuple[float, float]] = {
    # (input_rate_per_million, output_rate_per_million) in USD
    "google": (0.10, 0.40),
    "gemini": (0.10, 0.40),
    "anthropic": (3.00, 15.00),
    "claude": (3.00, 15.00),
    "openai": (2.50, 10.00),
    "openrouter": (0.55, 2.19),
    "deepseek": (0.14, 0.28),
    "ollama": (0.0, 0.0),
    "local": (0.0, 0.0),
}


def estimate_cost_from_tokens(
    estimate: TaskTokenEstimate,
    provider: str = "google",
) -> float:
    """Calculate an estimated financial cost in USD from a token forecast."""
    normalized_provider = provider.strip().lower()
    in_rate, out_rate = _PROVIDER_TOKEN_RATES.get(normalized_provider, (0.50, 2.00))
    cost = (estimate.input_tokens / 1_000_000.0) * in_rate + (estimate.output_tokens / 1_000_000.0) * out_rate
    return round(max(0.000001 if (in_rate + out_rate > 0) else 0.0, cost), 6)


