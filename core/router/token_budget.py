"""Deterministic token forecasting and quota-aware execution policy."""

from __future__ import annotations

from enum import Enum
from typing import Optional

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




