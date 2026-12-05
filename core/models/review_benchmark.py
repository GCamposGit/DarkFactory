"""Observed review measurements. Historical latencies are data, never pass/fail gates."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from core.paths import state_root


class ReviewObservation(BaseModel):
    """One measured or intake-reported review call. Latency is recorded, not scored."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(min_length=1)
    harness: str = Field(min_length=1)
    model: Optional[str] = None
    latency_ms: int = Field(ge=0)
    schema_valid: bool
    real_delivery: bool
    delivery_nonempty: bool
    reviewer_family: Optional[str] = None
    implementer_family: Optional[str] = None
    source: str = Field(min_length=1)
    note: Optional[str] = None


def observation_label(harness: str, model: Optional[str], expected_model: Optional[str] = None) -> str:
    """Stable label for a measured call. Sonnet and Grok keep their names; everyone else uses the harness."""
    text = " ".join(part for part in (model, expected_model) if part).lower()
    if "sonnet" in text:
        return "sonnet"
    if harness.strip().lower() == "grok":
        return "grok"
    return harness.strip().lower() or "unknown"


def benchmark_log_path(root: Optional[Path] = None) -> Path:
    """Append-only log of measured review calls under the state root."""
    base = root if root is not None else state_root()
    return base / "runs" / "review_benchmark.jsonl"


def append_review_observation(
    observation: ReviewObservation,
    *,
    runs_dir: Optional[Path] = None,
) -> None:
    """Append one observation. Does not compare it with any historical latency."""
    target = (runs_dir / "review_benchmark.jsonl") if runs_dir is not None else benchmark_log_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(observation.model_dump_json() + "\n")


def observe_measured_review(
    *,
    harness: str,
    model: Optional[str],
    expected_model: Optional[str],
    latency_ms: int,
    schema_valid: bool,
    real_delivery: bool,
    delivery_nonempty: bool,
    implementing_harness: Optional[str],
    runs_dir: Optional[Path] = None,
) -> None:
    """Record one live review call, including family when the registry can resolve it."""
    implementer_family: Optional[str] = None
    reviewer_family: Optional[str] = None
    try:
        from core.line.recovery_receipt import route_family

        if implementing_harness:
            implementer_family = route_family(implementing_harness, None)
        reviewer_family = route_family(harness, model)
    except ValueError:
        pass
    append_review_observation(
        ReviewObservation(
            label=observation_label(harness, model, expected_model),
            harness=harness,
            model=model,
            latency_ms=max(0, latency_ms),
            schema_valid=schema_valid,
            real_delivery=real_delivery,
            delivery_nonempty=delivery_nonempty,
            reviewer_family=reviewer_family,
            implementer_family=implementer_family,
            source="measured",
        ),
        runs_dir=runs_dir,
    )
