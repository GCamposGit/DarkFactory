"""Continuous-quality cycle (USR-449): due rounds per project and domain, persisted in the control store.

Headless core of "observe -> qualify -> prioritize -> remediate -> measure". This module only decides
*whether* a round is due, claims it exactly once and records its outcome; the collectors (docs,
security advisories, efficiency telemetry) are plain callables plugged in by the caller. No scheduler,
queue or router of its own: the existing coordinator calls ``run_round`` and findings go to the single
ticket queue.

Determinism rules:
- A round is due when there is no valid evidence: first run, inputs digest changed (code, dependencies,
  relevant rules or an external advisory feed, even without a new commit) or evidence older than the
  domain cadence. Valid evidence is reused, never re-inferred.
- ``due_key`` = cadence window + inputs digest, so concurrent coordinators, repeats and resumes collapse
  into one row, and a host that was down for days produces ONE catch-up round, never a backlog.
- A ``running`` row whose lease went stale is resumable under the same key by another host.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

from core.projects.models import QualityPolicy

logger = logging.getLogger("darkfac.line.quality_cycle")

HISTORY_LIMIT = 50
# Bump when the meaning of the evidence key changes: every cached evidence is invalidated at once.
CACHE_KEY_VERSION = "qc-evidence-v1"
# Evidence key components (``<component>:<name>`` keys): what valid evidence depends on.
KEY_COMPONENTS = ("code", "dependencies", "rules", "advisory", "telemetry", "collector")


class QualityOutcome(StrEnum):
    RUNNING = "running"
    SUCCESS_NO_FINDINGS = "success_no_findings"
    SUCCESS_WITH_FINDINGS = "success_with_findings"
    PARTIAL = "partial"
    FAILED = "failed"
    WAITING_RESOURCE = "waiting_resource"
    NOT_APPLICABLE = "not_applicable"


# Outcomes whose evidence can be reused until it expires or its inputs change.
EVIDENCE_OUTCOMES = frozenset(
    {
        QualityOutcome.SUCCESS_NO_FINDINGS,
        QualityOutcome.SUCCESS_WITH_FINDINGS,
        QualityOutcome.PARTIAL,
        QualityOutcome.NOT_APPLICABLE,
    }
)
RETRYABLE_OUTCOMES = frozenset({QualityOutcome.FAILED, QualityOutcome.WAITING_RESOURCE})


class QualityFinding(BaseModel):
    """A finding is only admissible with a verifiable reference (file:line, advisory id, metric query)."""

    title: str = Field(min_length=1)
    reference: str = Field(min_length=1)
    target: str = Field(default="", description="What the finding is about (file, package, metric); part of the dedup key")
    dedup_ref: str = Field(default="", description="Stable id used instead of the reference in the dedup key")
    criteria: list[str] = Field(default_factory=list)
    severity: str = "medium"


class CollectorResult(BaseModel):
    outcome: QualityOutcome
    findings: list[QualityFinding] = Field(default_factory=list)
    coverage_checked: int = Field(default=0, ge=0)
    coverage_total: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0)
    inference_calls: int = Field(default=0, ge=0)
    context_chars: int = Field(default=0, ge=0)
    deferral_reason: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)


class ResourceUnavailableError(RuntimeError):
    """Raised by a collector when a host, route or quota it needs is not available now."""


@dataclass(frozen=True)
class CollectorContext:
    project_id: str
    domain: str
    inputs_digest: str
    max_cost_usd: float
    event: str | None = None
    max_evidence_items: int = 200
    max_context_chars: int = 24_000
    deviation_ratio: float = 1.5


Collector = Callable[[CollectorContext], CollectorResult]


class QualityRunStore(Protocol):
    def claim_quality_run(
        self, project_id: str, domain: str, due_key: str, payload: dict[str, Any], now: datetime, stale_before: datetime
    ) -> bool: ...

    def finish_quality_run(
        self, project_id: str, domain: str, due_key: str, status: str, payload: dict[str, Any], now: datetime
    ) -> None: ...

    def list_quality_runs(self, project_id: str, domain: str | None = None, limit: int = 20) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class DueDecision:
    due: bool
    reason: str
    due_key: str | None = None
    reused: dict[str, Any] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class RoundResult:
    decision: DueDecision
    record: dict[str, Any] | None = None
    reuse: dict[str, Any] | None = None  # evidence of a cache hit: no collector, no inference, cost 0


def inputs_digest(parts: Mapping[str, str]) -> str:
    """Versioned, stable digest of everything the evidence depends on (code, lockfiles, rules, advisory feed)."""
    blob = json.dumps({"_v": CACHE_KEY_VERSION, **dict(sorted(parts.items()))}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def key_component(name: str) -> str:
    """Component of an evidence-key entry (``dependencies:requirements.txt`` -> ``dependencies``)."""
    return name.split(":", 1)[0]


def changed_components(previous: Mapping[str, str] | None, current: Mapping[str, str]) -> list[str]:
    """Which key components differ between the last evidence and now (``unknown`` without stored inputs)."""
    if previous is None:
        return ["unknown"]
    names = set(previous) | set(current)
    return sorted({key_component(n) for n in names if previous.get(n) != current.get(n)}) or ["version"]


def advisory_inputs(source: str, identity: str | None, modified_at: str | None) -> dict[str, str]:
    """Advisory-feed part of the key: identity + timestamp; an unreadable feed is ``unavailable``, never stale-OK."""
    value = f"{identity}@{modified_at}" if identity and modified_at else "unavailable"
    return {f"advisory:{source}": value}


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _parse(value: str | None) -> datetime | None:
    return _utc(datetime.fromisoformat(value)) if value else None


def valid_evidence(history: list[dict[str, Any]], digest: str, cadence: timedelta, now: datetime) -> dict[str, Any] | None:
    """Latest reusable record for ``digest`` that has not expired; ``None`` forces a new round."""
    for record in history:
        if record.get("status") not in EVIDENCE_OUTCOMES:
            continue
        finished = _parse(record.get("finished_at"))
        if record.get("inputs_digest") == digest and finished and now - finished < cadence:
            return record
        return None  # only the latest evidence counts; older digests are superseded
    return None


def _stale_running(history: list[dict[str, Any]], now: datetime, lease: timedelta) -> tuple[dict[str, Any] | None, bool]:
    for record in history:
        if record.get("status") == QualityOutcome.RUNNING:
            started = _parse(record.get("heartbeat_at") or record.get("started_at"))
            return record, bool(started and now - started >= lease)
    return None, False


def _due_reason(history: list[dict[str, Any]], digest: str) -> str:
    last = next((r for r in history if r.get("status") in EVIDENCE_OUTCOMES), None)
    if last is None:
        return "first_run"
    return "input_changed" if last.get("inputs_digest") != digest else "evidence_expired"


def compute_due(
    policy: QualityPolicy,
    domain: str,
    digest: str,
    history: list[dict[str, Any]],
    now: datetime,
) -> DueDecision:
    """Pure, deterministic due decision for one project/domain (``history`` newest first)."""
    now = _utc(now)
    domain_policy = policy.domain(domain)
    if domain_policy is None:
        return DueDecision(False, "disabled")
    running, stale = _stale_running(history, now, timedelta(minutes=policy.running_lease_minutes))
    if running is not None:
        return DueDecision(True, "resume", running.get("due_key")) if stale else DueDecision(False, "in_progress")
    cadence = timedelta(hours=domain_policy.cadence_hours)
    reused = valid_evidence(history, digest, cadence, now)
    if reused is not None:
        return DueDecision(False, "evidence_valid", reused.get("due_key"), reused=reused)
    window = int(now.timestamp() // cadence.total_seconds())
    base_key = f"w{window}-{digest[:16]}"
    retries = sum(
        1 for r in history if str(r.get("due_key", "")).startswith(base_key) and r.get("status") in RETRYABLE_OUTCOMES
    )
    if retries > domain_policy.max_retries_per_window:
        return DueDecision(False, "retry_budget_exhausted", base_key)
    return DueDecision(True, _due_reason(history, digest), base_key if retries == 0 else f"{base_key}-r{retries}")


def _collect(collector: Collector, context: CollectorContext) -> CollectorResult:
    try:
        result = collector(context)
    except ResourceUnavailableError as exc:
        return CollectorResult(outcome=QualityOutcome.WAITING_RESOURCE, deferral_reason=str(exc) or "resource_unavailable")
    except Exception as exc:  # noqa: BLE001 - a broken collector is a recorded failure, never a crash of the cycle
        logger.warning("Quality collector %s/%s failed: %s", context.project_id, context.domain, type(exc).__name__)
        return CollectorResult(outcome=QualityOutcome.FAILED, deferral_reason=f"collector_error:{type(exc).__name__}")
    if result.outcome == QualityOutcome.SUCCESS_NO_FINDINGS and result.findings:
        result = result.model_copy(update={"outcome": QualityOutcome.SUCCESS_WITH_FINDINGS})
    if result.outcome == QualityOutcome.SUCCESS_WITH_FINDINGS and not result.findings:
        result = result.model_copy(update={"outcome": QualityOutcome.SUCCESS_NO_FINDINGS})
    if result.context_chars > context.max_context_chars:
        return result.model_copy(
            update={
                "outcome": QualityOutcome.FAILED,
                "findings": [],
                "deferral_reason": "model_context_limit_exceeded",
            }
        )
    if result.cost_usd > context.max_cost_usd:
        return result.model_copy(
            update={
                "outcome": QualityOutcome.FAILED,
                "findings": [],
                "deferral_reason": "policy_budget_exceeded",
            }
        )
    return result


def run_round(
    store: QualityRunStore,
    project_id: str,
    policy: QualityPolicy,
    domain: str,
    digest: str,
    collector: Collector,
    *,
    now: datetime | None = None,
    event: str | None = None,
    host: str | None = None,
    sink: TicketSink | None = None,
    inputs: Mapping[str, str] | None = None,
) -> RoundResult:
    """Decide, claim exactly once, collect and persist one round. Not due -> no collector call.

    ``inputs`` are the evidence-key parts behind ``digest``; stored so an invalidation names its cause.
    """
    clock = (lambda: _utc(now)) if now is not None else (lambda: datetime.now(UTC))
    started = clock()
    history = store.list_quality_runs(project_id, domain, HISTORY_LIMIT)
    decision = compute_due(policy, domain, digest, history, started)
    domain_policy = policy.domain(domain)
    if decision.reason == "evidence_valid" and decision.reused is not None and domain_policy is not None:
        return RoundResult(decision, reuse=_record_reuse(store, project_id, domain, decision.reused, domain_policy, started, event))
    if not decision.due or decision.due_key is None or domain_policy is None:
        return RoundResult(decision)
    record: dict[str, Any] = {
        "project_id": project_id,
        "domain": domain,
        "due_key": decision.due_key,
        "reason": decision.reason,
        "event": event,
        "host": host,
        "inputs_digest": digest,
        "cache_key_version": CACHE_KEY_VERSION,
        "status": QualityOutcome.RUNNING.value,
        "started_at": started.isoformat(),
        "max_cost_usd": domain_policy.max_cost_usd,
    }
    if inputs is not None:
        record["inputs"] = dict(inputs)
        if decision.reason == "input_changed":
            last = next((r for r in history if r.get("status") in EVIDENCE_OUTCOMES), None)
            record["invalidated_by"] = changed_components(last.get("inputs") if last else None, inputs)
    stale_before = started - timedelta(minutes=policy.running_lease_minutes)
    if not store.claim_quality_run(project_id, domain, decision.due_key, record, started, stale_before):
        return RoundResult(DueDecision(False, "claimed_elsewhere", decision.due_key))
    context = CollectorContext(
        project_id,
        domain,
        digest,
        domain_policy.max_cost_usd,
        event,
        domain_policy.max_evidence_items,
        domain_policy.max_context_chars,
        domain_policy.deviation_ratio,
    )
    result = _collect(collector, context)
    finished = clock()
    record.update(
        status=result.outcome.value,
        finished_at=finished.isoformat(),
        findings=[f.model_dump() for f in result.findings],
        coverage={"checked": result.coverage_checked, "total": result.coverage_total},
        cost_usd=result.cost_usd,
        inference_calls=result.inference_calls,
        model_context_chars=result.context_chars,
        budget_exceeded=result.cost_usd > domain_policy.max_cost_usd,
        deferral_reason=result.deferral_reason,
        evidence_refs=result.evidence_refs,
    )
    if sink is not None:
        try:
            record["tickets"] = admit_findings(store, sink, project_id, domain, result.findings, policy, decision.due_key, finished)
            full_recheck = (
                result.outcome in {QualityOutcome.SUCCESS_NO_FINDINGS, QualityOutcome.SUCCESS_WITH_FINDINGS}
                and result.coverage_total > 0
                and result.coverage_checked >= result.coverage_total
            )
            if full_recheck:
                resolved = resolved_tickets(sink, project_id, domain, result.findings)
                record["rechecked_resolved"] = resolved
                record["recheck_evidence"] = [
                    {
                        "ticket_id": ticket_id,
                        "outcome": "resolved",
                        "due_key": decision.due_key,
                        "inputs_digest": digest,
                        "evidence_refs": list(result.evidence_refs),
                        "observed_at": finished.isoformat(),
                    }
                    for ticket_id in resolved
                ]
        except Exception as exc:  # noqa: BLE001 - an unavailable queue retries the round, never loses the finding
            logger.warning("Quality admission %s/%s failed: %s", project_id, domain, type(exc).__name__)
            record.update(status=QualityOutcome.FAILED.value, deferral_reason=f"admission_error:{type(exc).__name__}")
    store.finish_quality_run(project_id, domain, decision.due_key, record["status"], record, finished)
    return RoundResult(decision, record)


def _record_reuse(
    store: QualityRunStore,
    project_id: str,
    domain: str,
    evidence: dict[str, Any],
    domain_policy: Any,
    now: datetime,
    event: str | None,
) -> dict[str, Any]:
    """Persist a cache hit on the reused evidence (counter only; ``finished_at`` and expiry stay untouched)."""
    finished = _parse(evidence.get("finished_at")) or now
    reuse = {
        "reused": True,
        "reused_due_key": evidence.get("due_key"),
        "status": evidence.get("status"),
        "evidence_finished_at": finished.isoformat(),
        "expires_at": (finished + timedelta(hours=domain_policy.cadence_hours)).isoformat(),
        "findings": len(evidence.get("findings") or []),
        "inference_calls": 0,
        "inference_cost_usd": 0.0,
        "event": event,
    }
    updated = dict(evidence, reuse_count=int(evidence.get("reuse_count") or 0) + 1, last_reused_at=now.isoformat())
    try:
        store.finish_quality_run(project_id, domain, str(evidence.get("due_key")), str(evidence.get("status")), updated, now)
        reuse["reuse_count"] = updated["reuse_count"]
    except Exception as exc:  # noqa: BLE001 - the hit is still valid; only its counter was not persisted
        logger.warning("Quality reuse %s/%s not persisted: %s", project_id, domain, type(exc).__name__)
        reuse["persist_error"] = type(exc).__name__
    return reuse


# --------------------------------------------------------------------------
# Findings -> single ticket queue, deduplicated by project+domain+target+fingerprint
# --------------------------------------------------------------------------

FINDING_TAG_PREFIX = "qc:"
QUALITY_TAG = "quality-cycle"
_SEVERITY_PRIORITY = {"critical": 90, "high": 70, "medium": 40, "low": 10}
_LAST_SEEN_PREFIX = "Ultima observacao do ciclo de qualidade:"


class TicketSink(Protocol):
    """The existing demand queue (``core.demands.store.DemandsStore`` satisfies it)."""

    def list_tickets(self, project_id: str | None = None) -> list[Any]: ...

    def save_ticket(self, ticket: Any) -> Any: ...

    def next_ticket_id(self, project_id: str = "darkfac") -> str: ...


def finding_key(project_id: str, domain: str, finding: QualityFinding) -> str:
    """Dedup key of a finding: same project, domain, target and reference (or dedup_ref) -> same ticket."""
    blob = "|".join((project_id, domain, finding.target or finding.reference, finding.dedup_ref or finding.reference))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def _quality_tickets(sink: TicketSink, project_id: str, domain: str) -> dict[str, Any]:
    tickets: dict[str, Any] = {}
    for ticket in sink.list_tickets(project_id=project_id):
        tags = list(getattr(ticket, "tags", []) or [])
        if f"quality:{domain}" not in tags:
            continue
        for tag in tags:
            if tag.startswith(FINDING_TAG_PREFIX):
                tickets[tag[len(FINDING_TAG_PREFIX):]] = ticket
    return tickets


def _with_last_seen(statement: str, line: str) -> str:
    kept = [row for row in statement.splitlines() if not row.startswith(_LAST_SEEN_PREFIX)]
    return "\n".join([*kept, line]).strip()


def _new_ticket(sink: TicketSink, project_id: str, domain: str, key: str, finding: QualityFinding, seen: str) -> Any:
    from core.demands.models import DemandOrigin, UserTicket

    criteria = finding.criteria or [
        f"Rechecagem do ciclo de qualidade ({domain}) nao encontra mais a referencia {finding.reference}."
    ]
    return sink.save_ticket(
        UserTicket(
            id=sink.next_ticket_id(project_id),
            project_id=project_id,
            title=f"[qualidade/{domain}] {finding.title}"[:200],
            origin=DemandOrigin.AGENT,
            priority=_SEVERITY_PRIORITY.get(finding.severity, 40),
            tags=[QUALITY_TAG, f"quality:{domain}", f"{FINDING_TAG_PREFIX}{key}"],
            problem_statement=_with_last_seen(
                f"Achado do ciclo de qualidade continua (USR-449).\n"
                f"Origem: dominio={domain}; evidencia={finding.reference}; fingerprint={key}\n"
                f"Alvo: {finding.target or finding.reference}",
                seen,
            ),
            non_goals=[
                "Nao ampliar o objetivo do projeto, o acesso externo nem o orcamento aprovado para corrigir o achado."
            ],
            reachability_contract=f"python -m core.line.quality_cycle tick --project {project_id}",
            acceptance_criteria=criteria,
        )
    )


def admit_findings(
    store: QualityRunStore,
    sink: TicketSink,
    project_id: str,
    domain: str,
    findings: list[QualityFinding],
    policy: QualityPolicy,
    due_key: str,
    now: datetime,
) -> list[dict[str, Any]]:
    """Create or update one ticket per distinct finding; concurrent admitters create it exactly once.

    The creation is claimed in ``quality_runs`` under ``finding:<domain>``/key, the same transactional
    primitive as rounds: a crash between claim and save leaves a ``running`` claim that is retaken after
    the lease. An existing ticket is updated (last observation); a completed one that regressed reopens.
    """
    from core.roadmap.models import DeliveryStatus

    existing = _quality_tickets(sink, project_id, domain)
    seen = f"{_LAST_SEEN_PREFIX} {now.isoformat()} (rodada {due_key})"
    stale_before = now - timedelta(minutes=policy.running_lease_minutes)
    outcomes: list[dict[str, Any]] = []
    for finding in findings:
        key = finding_key(project_id, domain, finding)
        if any(o["key"] == key for o in outcomes):
            continue
        ticket = existing.get(key)
        if ticket is not None:
            update: dict[str, Any] = {
                "problem_statement": _with_last_seen(ticket.problem_statement, seen),
                "updated_at": now,
            }
            action = "updated"
            if ticket.status == DeliveryStatus.COMPLETED:
                update["status"], action = DeliveryStatus.PLANNED, "reopened"
            sink.save_ticket(ticket.model_copy(update=update))
            outcomes.append({"key": key, "ticket_id": ticket.id, "action": action})
            continue
        claim = {"project_id": project_id, "domain": domain, "key": key, "due_key": due_key,
                 "reference": finding.reference, "status": QualityOutcome.RUNNING.value}
        if not store.claim_quality_run(project_id, f"finding:{domain}", key, claim, now, stale_before):
            outcomes.append({"key": key, "ticket_id": None, "action": "claimed_elsewhere"})
            continue
        created = _new_ticket(sink, project_id, domain, key, finding, seen)
        store.finish_quality_run(project_id, f"finding:{domain}", key, "ticketed",
                                 claim | {"status": "ticketed", "ticket_id": created.id}, now)
        outcomes.append({"key": key, "ticket_id": created.id, "action": "created"})
    return outcomes


def resolved_tickets(sink: TicketSink, project_id: str, domain: str, findings: list[QualityFinding]) -> list[str]:
    """Completed quality tickets whose finding a full-coverage recheck no longer observes."""
    from core.roadmap.models import DeliveryStatus

    current = {finding_key(project_id, domain, f) for f in findings}
    return sorted(
        t.id for key, t in _quality_tickets(sink, project_id, domain).items()
        if key not in current and t.status == DeliveryStatus.COMPLETED
    )


# --------------------------------------------------------------------------
# Coordinator tick: the fleet dispatcher's recurring hook calls ``maybe_tick``
# --------------------------------------------------------------------------

TICK_MIN_INTERVAL_SEC = 300.0
_DEPENDENCY_FILES = ("requirements.txt", "requirements-audio.txt", "pyproject.toml", "package-lock.json", "uv.lock")
_RULE_FILES = ("AGENTS.md", ".factory/config/line_routing.json", ".importlinter")


@dataclass(frozen=True)
class DomainCollector:
    """A domain collector plus what its evidence depends on beyond the repository."""

    collect: Collector
    version: str = "pending"
    inputs: Callable[[], Mapping[str, str]] = dict


def _bounded_records(
    records: Sequence[Any], max_items: int, max_chars: int
) -> tuple[list[Any], bool, int]:
    """Bound source material before it can become model context.

    The initial probes are deterministic and make no model call, but they use the same hard bound a
    later optional qualifier must obey. The returned character count is persisted with the round.
    """
    selected: list[Any] = []
    used = 0
    for record in records[:max_items]:
        size = len(json.dumps(record, ensure_ascii=False, sort_keys=True, default=str))
        if used + size > max_chars:
            break
        selected.append(record)
        used += size
    return selected, len(selected) < len(records), used


def _documentation_changed_paths(root: Path) -> list[str] | None:
    changed = _git(root, "diff", "--name-only", "HEAD")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard")
    if changed is None or untracked is None:
        return None
    return sorted({line.strip().replace("\\", "/") for line in (changed + untracked).splitlines() if line.strip()})


def _manual_section(root: Path, page: str) -> str:
    try:
        heading = next(
            line.lstrip("#").strip()
            for line in (root / page).read_text(encoding="utf-8").splitlines()
            if line.startswith("#")
        )
    except (OSError, StopIteration):
        heading = "covers"
    return heading


def documentation_probe(
    context: CollectorContext,
    *,
    root: Path | None = None,
    changed_paths: Sequence[str] | None = None,
) -> CollectorResult:
    """Compare manual coverage declarations with observed working-tree behaviour changes."""
    from core.harness.docs_sync import find_violations, load_pages

    project_root = (root or _repo_root()).resolve()
    pages = load_pages(project_root)
    if not pages or not any(pages.values()):
        return CollectorResult(
            outcome=QualityOutcome.NOT_APPLICABLE,
            deferral_reason="documentation_procedures_missing",
        )
    observed = list(changed_paths) if changed_paths is not None else _documentation_changed_paths(project_root)
    if observed is None:
        return CollectorResult(
            outcome=QualityOutcome.WAITING_RESOURCE,
            deferral_reason="git_observation_unavailable",
            coverage_total=sum(len(patterns) for patterns in pages.values()),
        )
    violations = find_violations(list(observed), pages)
    evidence = [
        {
            "procedure": violation.page,
            "section": _manual_section(project_root, violation.page),
            "observation": f"git:working-tree:{violation.covered_file}",
        }
        for violation in violations
    ]
    selected, truncated, context_chars = _bounded_records(
        evidence, context.max_evidence_items, context.max_context_chars
    )
    findings = [
        QualityFinding(
            title=f"Procedimento documental diverge de {item['observation'].removeprefix('git:working-tree:')}",
            reference=(
                f"{item['procedure']}#{item['section']} | observacao={item['observation']} "
                "sem atualizacao da pagina coberta"
            ),
            target=str(item["procedure"]),
            criteria=[
                f"Confrontar o procedimento em {item['procedure']} com {item['observation']}.",
                "Atualizar o procedimento ou comprovar, por observacao repetivel, que o comportamento nao mudou.",
            ],
        )
        for item in selected
    ]
    if truncated:
        outcome = QualityOutcome.PARTIAL
        reason = "evidence_context_limit"
    else:
        outcome = QualityOutcome.SUCCESS_WITH_FINDINGS if findings else QualityOutcome.SUCCESS_NO_FINDINGS
        reason = None
    references = sorted(
        {str(item["procedure"]) for item in selected}
        | {str(item["observation"]) for item in selected}
    )
    return CollectorResult(
        outcome=outcome,
        findings=findings,
        coverage_checked=len(observed),
        coverage_total=len(observed),
        cost_usd=0.0,
        inference_calls=0,
        context_chars=context_chars,
        deferral_reason=reason,
        evidence_refs=references,
    )


@dataclass(frozen=True)
class _Dependency:
    name: str
    version: str
    reference: str


_REQUIREMENT_RE = re.compile(r"^([A-Za-z0-9_.-]+)(?:\[[^]]+\])?\s*(.*)$")


def _normalise_package(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).casefold()


def _project_dependencies(root: Path) -> list[_Dependency]:
    dependencies: dict[str, _Dependency] = {}
    for filename in ("requirements.txt", "requirements-audio.txt"):
        path = root / filename
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for number, raw in enumerate(lines, 1):
            line = raw.split("#", 1)[0].split(";", 1)[0].strip()
            if not line or line.startswith(("-", "http:", "https:", "git+")):
                continue
            match = _REQUIREMENT_RE.match(line)
            if not match:
                continue
            declared, constraint = match.groups()
            exact = re.search(r"(?:^|,)\s*==\s*([^,\s*]+)", constraint)
            try:
                version = exact.group(1) if exact else importlib.metadata.version(declared)
            except importlib.metadata.PackageNotFoundError:
                continue
            key = _normalise_package(declared)
            dependencies[key] = _Dependency(key, version, f"{filename}:{number}")
    return sorted(dependencies.values(), key=lambda dependency: dependency.name)


def _version_key(value: str) -> tuple[tuple[int, int | str], ...]:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.findall(r"\d+|[A-Za-z]+", value)
    )


def _range_applies(version: str, events: Sequence[Mapping[str, Any]]) -> bool:
    current = _version_key(version)
    active = False
    for event in events:
        if "introduced" in event:
            introduced = str(event["introduced"])
            active = introduced == "0" or current >= _version_key(introduced)
        if "fixed" in event and current >= _version_key(str(event["fixed"])):
            active = False
        if "last_affected" in event and current > _version_key(str(event["last_affected"])):
            active = False
        if "limit" in event and current >= _version_key(str(event["limit"])):
            active = False
    return active


def _affected_package(advisory: Mapping[str, Any], dependency: _Dependency) -> bool:
    compact_package = advisory.get("package")
    if isinstance(compact_package, str) and _normalise_package(compact_package) == dependency.name:
        versions = advisory.get("affected_versions") or advisory.get("versions") or []
        return dependency.version in {str(value) for value in versions}
    affected = advisory.get("affected")
    if not isinstance(affected, list):
        return False
    for entry in affected:
        if not isinstance(entry, Mapping):
            continue
        package = entry.get("package")
        name = package.get("name") if isinstance(package, Mapping) else None
        ecosystem = str(package.get("ecosystem") or "PyPI").casefold() if isinstance(package, Mapping) else ""
        if (
            not isinstance(name, str)
            or _normalise_package(name) != dependency.name
            or ecosystem not in {"pypi", "python"}
        ):
            continue
        if dependency.version in {str(value) for value in (entry.get("versions") or [])}:
            return True
        for affected_range in entry.get("ranges") or []:
            range_type = (
                str(affected_range.get("type") or "ECOSYSTEM").upper()
                if isinstance(affected_range, Mapping)
                else ""
            )
            if (
                isinstance(affected_range, Mapping)
                and range_type in {"ECOSYSTEM", "SEMVER"}
                and _range_applies(dependency.version, affected_range.get("events") or [])
            ):
                return True
    return False


def _advisory_list(payload: Any) -> list[Mapping[str, Any]]:
    records = (
        payload
        if isinstance(payload, list)
        else payload.get("vulns", payload.get("advisories", []))
        if isinstance(payload, Mapping)
        else []
    )
    return [record for record in records if isinstance(record, Mapping)] if isinstance(records, list) else []


def _advisory_severity(advisory: Mapping[str, Any]) -> str:
    database_specific = advisory.get("database_specific")
    nested = database_specific.get("severity") if isinstance(database_specific, Mapping) else None
    value = str(advisory.get("severity_label") or nested or "high").casefold()
    return value if value in _SEVERITY_PRIORITY else "high"


def security_probe(
    context: CollectorContext,
    *,
    root: Path | None = None,
    advisory_path: Path | None = None,
) -> CollectorResult:
    """Report only advisories applicable to a declared dependency and its observed version."""
    project_root = (root or _repo_root()).resolve()
    source = advisory_path or _default_advisory_path()
    dependencies = _project_dependencies(project_root)
    if not dependencies:
        return CollectorResult(
            outcome=QualityOutcome.NOT_APPLICABLE,
            deferral_reason="identified_dependencies_missing",
        )
    try:
        advisories = _advisory_list(json.loads(source.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return CollectorResult(
            outcome=QualityOutcome.WAITING_RESOURCE,
            deferral_reason="advisory_source_missing",
            evidence_refs=[str(source)],
        )
    except (OSError, json.JSONDecodeError):
        return CollectorResult(
            outcome=QualityOutcome.WAITING_RESOURCE,
            deferral_reason="advisory_source_unreadable",
            evidence_refs=[str(source)],
        )
    selected, truncated, context_chars = _bounded_records(
        advisories, context.max_evidence_items, context.max_context_chars
    )
    findings: list[QualityFinding] = []
    seen: set[tuple[str, str]] = set()
    for advisory in selected:
        advisory_id = str(advisory.get("id") or "").strip()
        if not advisory_id:
            continue
        source_ref = str(advisory.get("url") or f"{source}#{advisory_id}")
        for dependency in dependencies:
            if (advisory_id, dependency.name) in seen or not _affected_package(advisory, dependency):
                continue
            seen.add((advisory_id, dependency.name))
            findings.append(
                QualityFinding(
                    title=f"{advisory_id} aplicavel a {dependency.name} {dependency.version}",
                    reference=(
                        f"advisory={advisory_id} source={source_ref}; dependency={dependency.name}=={dependency.version} "
                        f"declared_at={dependency.reference}"
                    ),
                    target=f"{dependency.name}=={dependency.version}",
                    severity=_advisory_severity(advisory),
                    criteria=[
                        f"Atualizar ou mitigar {dependency.name} para que {advisory_id} deixe de ser aplicavel.",
                        f"Reexecutar a sonda com {dependency.reference} e o advisory {source_ref}.",
                    ],
                )
            )
    outcome = QualityOutcome.PARTIAL if truncated else (
        QualityOutcome.SUCCESS_WITH_FINDINGS if findings else QualityOutcome.SUCCESS_NO_FINDINGS
    )
    return CollectorResult(
        outcome=outcome,
        findings=findings,
        coverage_checked=len(selected),
        coverage_total=len(advisories),
        cost_usd=0.0,
        inference_calls=0,
        context_chars=context_chars,
        deferral_reason="evidence_context_limit" if truncated else None,
        evidence_refs=[str(source), *sorted(dependency.reference for dependency in dependencies)],
    )


def _mean(records: Sequence[Mapping[str, Any]], field: str) -> float:
    return sum(float(record.get(field) or 0.0) for record in records) / len(records)


def _median(records: Sequence[Mapping[str, Any]], field: str) -> float:
    """Mediana robusta: latencias de agentes tem cauda longa e a media gera desvio falso."""
    values = sorted(float(record.get(field) or 0.0) for record in records)
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


_TIME_METRIC = "latency_ms/output_tokens"


def _timed_runs(records: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Execucoes concluidas com tokens de saida: unicas em que ms por token tem significado."""
    return [
        record for record in records
        if record.get("success") is True and float(record.get("output_tokens") or 0) > 0
    ]


def _per_token(records: Sequence[Mapping[str, Any]]) -> list[dict[str, float]]:
    return [
        {"ms": float(record.get("latency_ms") or 0.0) / float(record["output_tokens"])}
        for record in records
    ]


def _retry_mean(records: Sequence[Mapping[str, Any]]) -> float | None:
    values = [_metadata(record).get("retry_count") for record in records]
    if not values or any(not isinstance(value, (int, float)) for value in values):
        return None
    return sum(float(value) for value in values) / len(values)


def _metadata(record: Mapping[str, Any]) -> Mapping[str, Any]:
    value = record.get("metadata")
    return value if isinstance(value, Mapping) else {}


def _is_deviation(baseline: float, recent: float, ratio: float) -> bool:
    return recent > 0 if baseline == 0 else recent / baseline >= ratio


def efficiency_probe(
    context: CollectorContext,
    *,
    runs: Sequence[Mapping[str, Any]] | None = None,
    telemetry_path: Path | None = None,
) -> CollectorResult:
    """Compare recent model telemetry with its preceding baseline for cost, time and retries."""
    source_path = telemetry_path or _default_telemetry_path()
    source_ref = f"{source_path}:model_telemetry_runs"
    if runs is None:
        if not source_path.is_file():
            return CollectorResult(
                outcome=QualityOutcome.WAITING_RESOURCE,
                deferral_reason="telemetry_source_missing",
                evidence_refs=[source_ref],
            )
        from core.telemetry.models import TelemetryFilters
        from core.telemetry.store import TelemetryStore

        queried = TelemetryStore(db_path=source_path).query_runs(
            TelemetryFilters(limit=context.max_evidence_items)
        )
        source_runs: list[Mapping[str, Any]] = [record.model_dump(mode="json") for record in queried.runs]
    else:
        source_runs = list(runs)
    project_runs = [
        record for record in source_runs
        if context.project_id == "darkfac" or _metadata(record).get("project_id") == context.project_id
    ]
    project_runs.sort(key=lambda record: str(record.get("timestamp") or ""))
    newest_first, truncated, context_chars = _bounded_records(
        project_runs[::-1], context.max_evidence_items, context.max_context_chars
    )
    selected = newest_first[::-1]
    if len(selected) < 4:
        return CollectorResult(
            outcome=QualityOutcome.NOT_APPLICABLE,
            coverage_checked=len(selected),
            coverage_total=4,
            context_chars=context_chars,
            deferral_reason="insufficient_telemetry_series",
            evidence_refs=[source_ref],
        )
    midpoint = len(selected) // 2
    baseline, recent = selected[:midpoint], selected[midpoint:]
    baseline_ok, recent_ok = _timed_runs(baseline), _timed_runs(recent)
    time_ok = len(baseline_ok) >= 2 and len(recent_ok) >= 2
    metrics: list[tuple[str, str, float | None, float | None, str]] = [
        ("cost", "cost_usd", _mean(baseline, "cost_usd"), _mean(recent, "cost_usd"), "mean"),
        (
            "time", _TIME_METRIC,
            _median(_per_token(baseline_ok), "ms") if time_ok else None,
            _median(_per_token(recent_ok), "ms") if time_ok else None,
            "median",
        ),
        ("retries", "metadata.retry_count", _retry_mean(baseline), _retry_mean(recent), "mean"),
    ]
    checked = 0
    findings: list[QualityFinding] = []
    series_ids = ",".join(str(record.get("id") or record.get("timestamp") or "unknown") for record in selected)
    for label, field, old, new, stat in metrics:
        if old is None or new is None:
            continue
        checked += 1
        if not _is_deviation(old, new, context.deviation_ratio):
            continue
        findings.append(
            QualityFinding(
                title=f"Desvio de eficiencia em {label}: {old:.4g} -> {new:.4g}",
                reference=(
                    f"telemetry={source_ref}; series=[{series_ids}]; metric={field}; "
                    f"baseline_{stat}={old:.6g}; recent_{stat}={new:.6g}; threshold_ratio={context.deviation_ratio:g}"
                ),
                target=field,
                dedup_ref=f"efficiency:{label}:{field}",
                severity="medium",
                criteria=[
                    f"Reduzir a {'mediana' if stat == 'median' else 'media'} recente de {field} abaixo de {context.deviation_ratio:g}x a linha de base.",
                    f"Rechecar a mesma serie na origem {source_ref}.",
                ],
            )
        )
    partial = truncated or checked < len(metrics)
    outcome = QualityOutcome.PARTIAL if partial else (
        QualityOutcome.SUCCESS_WITH_FINDINGS if findings else QualityOutcome.SUCCESS_NO_FINDINGS
    )
    reasons = []
    if truncated:
        reasons.append("evidence_context_limit")
    if not time_ok:
        reasons.append("latency_telemetry_missing")
    if metrics[2][2] is None or metrics[2][3] is None:
        reasons.append("retry_telemetry_missing")
    return CollectorResult(
        outcome=outcome,
        findings=findings,
        coverage_checked=checked,
        coverage_total=len(metrics),
        cost_usd=0.0,
        inference_calls=0,
        context_chars=context_chars,
        deferral_reason=",".join(reasons) or None,
        evidence_refs=[
            source_ref,
            f"latency_excluded_failures baseline={len(baseline) - len(baseline_ok)} "
            f"recent={len(recent) - len(recent_ok)}",
        ],
    )


def _default_advisory_path() -> Path:
    from core.paths import state_root

    configured = os.environ.get("DARKFAC_QUALITY_ADVISORIES_PATH")
    return Path(configured).expanduser().resolve() if configured else state_root() / "quality" / "advisories.json"


def _default_telemetry_path() -> Path:
    from core.telemetry.store import default_db_path

    return default_db_path()


def _security_inputs() -> Mapping[str, str]:
    path = _default_advisory_path()
    try:
        stat = path.stat()
    except OSError:
        return advisory_inputs("snapshot", None, None)
    return advisory_inputs("snapshot", _file_digest(path), str(stat.st_mtime_ns))


def _efficiency_inputs() -> Mapping[str, str]:
    path = _default_telemetry_path()
    return {
        "telemetry:model-runs": _file_fingerprint(path),
        "telemetry:model-runs-wal": _file_fingerprint(Path(f"{path}-wal")),
    }


DEFAULT_COLLECTORS: dict[str, DomainCollector] = {
    "docs": DomainCollector(documentation_probe, version="docs-sync-v1"),
    "security": DomainCollector(security_probe, version="advisory-applicability-v1", inputs=_security_inputs),
    "efficiency": DomainCollector(efficiency_probe, version="telemetry-regression-v2", inputs=_efficiency_inputs),
}


def _file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "absent"


def _file_fingerprint(path: Path) -> str:
    """Cheap external-input identity; includes WAL changes without hashing a live database."""
    try:
        stat = path.stat()
        return f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        return "absent"


def _git(root: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True, timeout=30, check=True
        ).stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None


def code_inputs(root: Path) -> dict[str, str]:
    """Committed tree plus uncommitted edits, so a working-tree change invalidates evidence without a commit."""
    tree = (_git(root, "rev-parse", "HEAD^{tree}") or "").strip() or "unknown"
    diff = _git(root, "diff", "HEAD", "--no-ext-diff", "--binary")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if diff is None or untracked is None:
        return {"code:tree": tree, "code:worktree": "unknown"}
    hasher = hashlib.sha256(diff.encode("utf-8"))
    for name in sorted(n for n in untracked.split("\0") if n):
        hasher.update(f"\0{name}\0{_file_digest(root / name)}".encode())
    return {"code:tree": tree, "code:worktree": hasher.hexdigest() if diff or untracked else "clean"}


def repository_inputs(root: Path) -> dict[str, str]:
    """Evidence-key parts from the repository: code, dependency lockfiles and relevant rules (read from disk)."""
    return {
        **code_inputs(root),
        **{f"dependencies:{name}": _file_digest(root / name) for name in _DEPENDENCY_FILES},
        **{f"rules:{name}": _file_digest(root / name) for name in _RULE_FILES},
    }


def local_host_id() -> str:
    return (os.environ.get("DARKFAC_HOST_ID") or socket.gethostname()).strip().casefold()


def default_gate() -> str | None:
    """Why the tick must not admit anything now (``None`` = go). Mirrors the dispatcher's own stops."""
    from core.line.fleet_dispatcher import read_pause

    if read_pause() is not None:
        return "fleet_paused"
    disabled = {h.strip().casefold() for h in os.environ.get("DARKFAC_FLEET_DISABLED_HOSTS", "").split(",") if h.strip()}
    host = local_host_id()
    if host in disabled or host.split(".")[0] in disabled:
        return "host_disabled"
    return None


def default_quota_ok() -> bool:
    """Spend-bearing rounds respect the 15% floor; free rounds (max_cost 0) never ask."""
    from core.line.routing import quota_remaining_percent
    from core.models.registry import QUOTA_FLOOR_MIN

    readings = [quota_remaining_percent(h) for h in ("claude", "codex", "grok")]
    return any(r is not None and r > QUOTA_FLOOR_MIN for r in readings)


def tick(
    *,
    project_id: str = "darkfac",
    store: QualityRunStore | None = None,
    sink: TicketSink | None = None,
    policy: QualityPolicy | None = None,
    collectors: Mapping[str, DomainCollector] | None = None,
    base_inputs: Mapping[str, str] | None = None,
    gate: Callable[[], str | None] = default_gate,
    quota_ok: Callable[[], bool] = default_quota_ok,
    now: datetime | None = None,
    host: str | None = None,
    event: str = "coordinator_tick",
) -> dict[str, Any]:
    """One coordinator pass over every enabled domain of ``project_id``. Never raises."""
    summary: dict[str, Any] = {"event": "quality_cycle_tick", "project_id": project_id, "domains": {}}
    blocked = gate()
    if blocked:
        summary["skipped"] = blocked
        return summary
    try:
        store = store or _cli_store()
        policy = policy or _cli_policy(project_id)
        sink = sink or _default_sink()
        base = dict(base_inputs) if base_inputs is not None else repository_inputs(_repo_root())
    except Exception as exc:  # noqa: BLE001 - the coordinator keeps running; the outage is logged
        summary["skipped"] = f"unavailable:{type(exc).__name__}"
        return summary
    for domain, collector in (collectors or DEFAULT_COLLECTORS).items():
        domain_policy = policy.domain(domain)
        if domain_policy is None:
            summary["domains"][domain] = {"reason": "disabled"}
            continue
        if domain_policy.max_cost_usd > 0 and not quota_ok():
            summary["domains"][domain] = {"reason": "quota_floor"}
            continue
        try:
            key = base | dict(collector.inputs()) | {"collector:version": collector.version}
            result = run_round(store, project_id, policy, domain, inputs_digest(key), collector.collect,
                               now=now, event=event, host=host or local_host_id(), sink=sink, inputs=key)
        except Exception as exc:  # noqa: BLE001 - one broken domain never stops the others
            summary["domains"][domain] = {"reason": f"error:{type(exc).__name__}"}
            continue
        entry: dict[str, Any] = {"reason": result.decision.reason, "due_key": result.decision.due_key}
        if result.record is not None:
            entry.update(status=result.record["status"], tickets=result.record.get("tickets", []),
                         cost_usd=result.record.get("cost_usd", 0.0))
            if result.record.get("invalidated_by"):
                entry["invalidated_by"] = result.record["invalidated_by"]
        if result.reuse is not None:
            entry["reuse"] = result.reuse
        summary["domains"][domain] = entry
    return summary


_last_tick_at = 0.0


def maybe_tick(*, clock: Callable[[], float] = time.monotonic, **kwargs: Any) -> dict[str, Any] | None:
    """Throttled ``tick`` for the dispatcher loop (cycle ~30 s); due logic itself lives in the store."""
    global _last_tick_at
    current = clock()
    if _last_tick_at and current - _last_tick_at < TICK_MIN_INTERVAL_SEC:
        return None
    _last_tick_at = current
    summary = tick(**kwargs)
    logger.info(json.dumps(summary, ensure_ascii=False, sort_keys=True, default=str))
    return summary


def _repo_root() -> Path:
    from core.paths import project_root

    return project_root()


def _default_sink() -> TicketSink:
    from core.demands.service import build_default_demands_service

    return build_default_demands_service().store


def _cli_store() -> QualityRunStore:
    from core.demands.queue_store import control_store

    return control_store()


def _cli_policy(project_id: str) -> QualityPolicy:
    from core.projects.registry import get_project_registry

    project = get_project_registry().get_project(project_id)
    return project.quality if project is not None else QualityPolicy()


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Continuous-quality cycle (USR-449)")
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="Policy and most recent rounds of a project")
    status.add_argument("--project", default="darkfac")
    status.add_argument("--domain")
    status.add_argument("--limit", type=int, default=10)
    due = sub.add_parser("due", help="Due decision for a project/domain and inputs digest (read-only)")
    due.add_argument("--project", default="darkfac")
    due.add_argument("--domain", required=True)
    due.add_argument("--digest", required=True)
    run = sub.add_parser("tick", help="Run one coordinator pass now (same path as the dispatcher hook)")
    run.add_argument("--project", default="darkfac")
    args = parser.parse_args(argv)
    if args.command == "tick":
        print(json.dumps(tick(project_id=args.project, event="cli_tick"), ensure_ascii=False, indent=2, default=str))
        return 0

    policy = _cli_policy(args.project)
    store = _cli_store()
    if args.command == "status":
        runs = store.list_quality_runs(args.project, args.domain, args.limit)
        print(json.dumps({"policy": policy.model_dump(), "runs": runs}, ensure_ascii=False, indent=2))
        return 0
    history = store.list_quality_runs(args.project, args.domain, HISTORY_LIMIT)
    decision = compute_due(policy, args.domain, args.digest, history, datetime.now(UTC))
    print(json.dumps({"due": decision.due, "reason": decision.reason, "due_key": decision.due_key}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
