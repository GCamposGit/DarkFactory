"""Behavioral gate of the continuous-quality cycle (USR-449 T2 core, T3 coordinator trigger and dedup)."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta

import pytest

from core.demands.models import UserTicket
from core.line import quality_cycle
from core.line.backlog_feeder import BacklogFeeder
from core.line.quality_cycle import (
    CollectorResult,
    DomainCollector,
    QualityFinding,
    QualityOutcome,
    ResourceUnavailableError,
    admit_findings,
    compute_due,
    finding_key,
    inputs_digest,
    main,
    run_round,
    tick,
)
from core.projects.models import ProjectDescriptor, QualityDomainPolicy, QualityPolicy
from core.roadmap.models import DeliveryStatus
from core.workflow.control_store import SQLiteControlStore

T0 = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    return SQLiteControlStore(db_path=tmp_path / "control.db")


class Counter:
    def __init__(self, result: CollectorResult | None = None, exc: Exception | None = None) -> None:
        self.calls = 0
        self.result = result or CollectorResult(outcome=QualityOutcome.SUCCESS_NO_FINDINGS, coverage_checked=3, coverage_total=3)
        self.exc = exc

    def __call__(self, context):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.result


def test_default_policy_cadences_and_project_field():
    policy = ProjectDescriptor(id="darkfac", name="DarkFac").quality
    assert policy.domains["security"].cadence_hours == 24
    assert policy.domains["efficiency"].cadence_hours == 24
    assert policy.domains["docs"].cadence_hours == 168
    assert all(d.max_cost_usd == 0 for d in policy.domains.values())  # recurring trigger authorizes no new spend
    assert all(d.max_evidence_items == 200 and d.max_context_chars == 24_000 for d in policy.domains.values())


def test_round_persists_outcome_coverage_cost_and_reuses_valid_evidence(store):
    policy, digest, collector = QualityPolicy(), inputs_digest({"code": "abc", "deps": "lock1"}), Counter()
    first = run_round(store, "darkfac", policy, "security", digest, collector, now=T0, host="notebook")
    assert first.decision.reason == "first_run" and collector.calls == 1
    [row] = store.list_quality_runs("darkfac", "security")
    assert row["status"] == "success_no_findings" and row["coverage"] == {"checked": 3, "total": 3}
    assert row["cost_usd"] == 0 and row["host"] == "notebook" and row["deferral_reason"] is None

    again = run_round(store, "darkfac", policy, "security", digest, collector, now=T0 + timedelta(hours=5))
    assert again.decision.reason == "evidence_valid" and again.record is None
    assert again.decision.reused["due_key"] == row["due_key"] and collector.calls == 1


KEY = {
    "code:tree": "t1",
    "code:worktree": "clean",
    "dependencies:requirements.txt": "lock1",
    "rules:AGENTS.md": "r1",
    "advisory:osv": "osv-2026-12-01@2026-12-01T00:00:00Z",
    "collector:version": "v1",
}


@pytest.mark.parametrize(
    ("change", "after", "reason", "invalidated_by"),
    [
        ({"code:worktree": "dirty-edit"}, timedelta(hours=1), "input_changed", ["code"]),
        ({"dependencies:requirements.txt": "lock2"}, timedelta(hours=1), "input_changed", ["dependencies"]),
        ({"rules:AGENTS.md": "r2"}, timedelta(hours=1), "input_changed", ["rules"]),
        ({"advisory:osv": "osv-2026-12-02@2026-12-02T00:00:00Z"}, timedelta(hours=1), "input_changed", ["advisory"]),
        ({}, timedelta(hours=25), "evidence_expired", None),
    ],
)
def test_evidence_cache_reuse_and_invalidation_per_key_component(store, change, after, reason, invalidated_by):
    policy, collector = QualityPolicy(), Counter()
    run_round(store, "darkfac", policy, "security", inputs_digest(KEY), collector, now=T0, inputs=KEY)
    hit = run_round(store, "darkfac", policy, "security", inputs_digest(KEY), collector,
                    now=T0 + timedelta(minutes=30), inputs=KEY, event="coordinator_tick")
    assert collector.calls == 1 and hit.record is None
    assert hit.reuse["reused"] and hit.reuse["inference_calls"] == 0 and hit.reuse["inference_cost_usd"] == 0
    assert hit.reuse["expires_at"] == (T0 + timedelta(hours=24)).isoformat() and hit.reuse["reuse_count"] == 1
    [row] = store.list_quality_runs("darkfac", "security")
    assert row["reuse_count"] == 1 and row["finished_at"] == T0.isoformat()  # reuse never extends validity

    key = KEY | change
    result = run_round(store, "darkfac", policy, "security", inputs_digest(key), collector, now=T0 + after, inputs=key)
    assert result.decision.reason == reason and collector.calls == 2 and result.reuse is None
    assert result.record.get("invalidated_by") == invalidated_by
    assert result.record["cache_key_version"] == quality_cycle.CACHE_KEY_VERSION


def test_cache_key_is_versioned_and_unreadable_advisory_never_matches():
    assert inputs_digest(KEY) != inputs_digest(KEY | {"advisory:osv": "x@y"})
    assert quality_cycle.advisory_inputs("osv", None, "2026-12-01") == {"advisory:osv": "unavailable"}
    assert quality_cycle.changed_components(None, KEY) == ["unknown"]


def test_repository_inputs_change_with_worktree_edit_without_commit(tmp_path):
    import subprocess

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("pydantic==2.0\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
    clean = quality_cycle.repository_inputs(tmp_path)
    assert clean["code:worktree"] == "clean" and clean["dependencies:uv.lock"] == "absent"

    (tmp_path / "requirements.txt").write_text("pydantic==2.9\n", encoding="utf-8")
    deps = quality_cycle.repository_inputs(tmp_path)
    assert quality_cycle.changed_components(clean, deps) == ["code", "dependencies"]
    (tmp_path / "new_module.py").write_text("y = 2\n", encoding="utf-8")
    untracked = quality_cycle.repository_inputs(tmp_path)
    assert untracked["code:worktree"] != deps["code:worktree"] and untracked["code:tree"] == clean["code:tree"]


def test_concurrent_coordinators_claim_one_execution(store):
    policy, digest, collector = QualityPolicy(), inputs_digest({"code": "x"}), Counter()
    barrier, results = threading.Barrier(4), []

    def worker():
        barrier.wait()
        results.append(run_round(store, "darkfac", policy, "docs", digest, collector, now=T0))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert collector.calls == 1 and len(store.list_quality_runs("darkfac", "docs")) == 1
    assert sum(r.record is not None for r in results) == 1


def test_host_crash_resumes_same_key_and_downtime_does_not_backfill(store):
    policy, digest = QualityPolicy(), inputs_digest({"code": "x"})
    crashed = {"project_id": "darkfac", "domain": "efficiency", "due_key": "w1-dead", "status": "running",
               "started_at": T0.isoformat(), "inputs_digest": digest}
    assert store.claim_quality_run("darkfac", "efficiency", "w1-dead", crashed, T0, T0 - timedelta(hours=1))
    collector = Counter()
    busy = run_round(store, "darkfac", policy, "efficiency", digest, collector, now=T0 + timedelta(minutes=10))
    assert busy.decision.reason == "in_progress" and collector.calls == 0

    later = T0 + timedelta(days=9)  # host was down 9 daily windows
    resumed = run_round(store, "darkfac", policy, "efficiency", digest, collector, now=later)
    assert resumed.decision.reason == "resume" and resumed.decision.due_key == "w1-dead"
    assert run_round(store, "darkfac", policy, "efficiency", digest, collector, now=later).decision.reason == "evidence_valid"
    assert collector.calls == 1 and len(store.list_quality_runs("darkfac", "efficiency")) == 1


def test_outcome_taxonomy_and_bounded_retries(store):
    policy = QualityPolicy(domains={"security": QualityDomainPolicy(max_retries_per_window=1)})
    digest = inputs_digest({"code": "x"})
    waiting = run_round(store, "darkfac", policy, "security", digest, Counter(exc=ResourceUnavailableError("no_host")), now=T0)
    assert waiting.record["status"] == "waiting_resource" and waiting.record["deferral_reason"] == "no_host"
    failed = run_round(store, "darkfac", policy, "security", digest, Counter(exc=ValueError("boom")), now=T0)
    assert failed.record["status"] == "failed" and failed.decision.due_key.endswith("-r1")
    exhausted = run_round(store, "darkfac", policy, "security", digest, Counter(), now=T0)
    assert exhausted.decision.reason == "retry_budget_exhausted"

    finding = QualityFinding(title="CVE-2026-1 in requests", reference="GHSA-xxxx:requests==2.0")
    found = run_round(store, "darkfac", QualityPolicy(), "docs", digest,
                      Counter(CollectorResult(outcome=QualityOutcome.SUCCESS_NO_FINDINGS, findings=[finding])), now=T0)
    assert found.record["status"] == "success_with_findings" and found.record["findings"][0]["reference"]
    na = run_round(store, "darkfac", QualityPolicy(), "efficiency", digest,
                   Counter(CollectorResult(outcome=QualityOutcome.NOT_APPLICABLE, deferral_reason="no_telemetry")), now=T0)
    assert na.record["status"] == "not_applicable"
    with pytest.raises(ValueError):
        QualityFinding(title="invented", reference="")


def test_disabled_domain_stops_admission_and_keeps_evidence(store):
    digest = inputs_digest({"code": "x"})
    run_round(store, "darkfac", QualityPolicy(), "docs", digest, Counter(), now=T0)
    off = QualityPolicy(domains={"docs": QualityDomainPolicy(enabled=False, cadence_hours=168)})
    collector = Counter()
    result = run_round(store, "darkfac", off, "docs", inputs_digest({"code": "y"}), collector, now=T0 + timedelta(days=30))
    assert result.decision.reason == "disabled" and collector.calls == 0
    assert len(store.list_quality_runs("darkfac", "docs")) == 1
    assert compute_due(QualityPolicy(enabled=False), "security", digest, [], T0).reason == "disabled"


def test_cli_due_and_status(store, monkeypatch, capsys):
    monkeypatch.setattr("core.line.quality_cycle._cli_store", lambda: store)
    monkeypatch.setattr("core.line.quality_cycle._cli_policy", lambda project_id: QualityPolicy())
    assert main(["due", "--project", "darkfac", "--domain", "docs", "--digest", "abc"]) == 0
    assert '"reason": "first_run"' in capsys.readouterr().out
    assert main(["status", "--project", "darkfac"]) == 0
    assert '"runs": []' in capsys.readouterr().out


# --- T3: coordinator trigger, finding dedup, concurrency and resume -----------------------------------

class FakeQueue:
    """Thread-safe stand-in for the demand queue (same three calls DemandsStore offers)."""

    def __init__(self) -> None:
        self.tickets: dict[str, UserTicket] = {}
        self.lock = threading.Lock()
        self.fail = False

    def list_tickets(self, project_id=None):
        if self.fail:
            raise RuntimeError("store down")
        with self.lock:
            return [t for t in self.tickets.values() if project_id in (None, t.project_id)]

    def save_ticket(self, ticket):
        with self.lock:
            self.tickets[ticket.id] = ticket
        return ticket

    def next_ticket_id(self, project_id="darkfac"):
        with self.lock:
            return f"USR-{900 + len(self.tickets)}"


FINDING = QualityFinding(title="requests vulneravel", reference="GHSA-aaaa-bbbb", target="requests==2.0",
                         severity="high", criteria=["pip-audit nao lista GHSA-aaaa-bbbb"])


def _found(*findings, checked=1, total=1):
    return Counter(CollectorResult(outcome=QualityOutcome.SUCCESS_WITH_FINDINGS, findings=list(findings),
                                   coverage_checked=checked, coverage_total=total))


def _tick(store, queue, collector, *, now=T0, inputs=None, policy=None, gate=lambda: None, quota_ok=lambda: True):
    return tick(store=store, sink=queue, policy=policy or QualityPolicy(), now=now, host="notebook",
                collectors={"security": DomainCollector(collector, version="t3")},
                base_inputs=inputs or {"code_tree": "t1"}, gate=gate, quota_ok=quota_ok)


def test_dispatcher_recurring_hook_runs_quality_tick(monkeypatch, tmp_path):
    from argparse import Namespace

    from core.line import fleet_dispatcher

    calls, captured = [], {}

    class FakeDispatcher:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        def run_cycle(self):
            return {}

    monkeypatch.setattr(fleet_dispatcher, "FleetDispatcher", FakeDispatcher)
    monkeypatch.setattr("core.line.sentinel.maybe_run_sentinel", lambda: calls.append("sentinel"))
    monkeypatch.setattr("core.line.quality_cycle.maybe_tick", lambda: calls.append("quality"))
    args = Namespace(recovery_tickets=[], cycle_sec=30.0, progress_window_sec=0.0, resume_only=False,
                     dry_run=True, loop=False, once=True)
    assert fleet_dispatcher._run_dispatcher(args, [], tmp_path) == 0
    captured["sentinel_hook"]()
    assert calls == ["sentinel", "quality"]


def test_tick_persists_round_and_dedups_finding_across_rounds(store):
    queue, collector = FakeQueue(), _found(FINDING)
    first = _tick(store, queue, collector)
    entry = first["domains"]["security"]
    assert entry["status"] == "success_with_findings" and entry["tickets"][0]["action"] == "created"
    [ticket] = queue.tickets.values()
    assert f"qc:{finding_key('darkfac', 'security', FINDING)}" in ticket.tags and ticket.priority == 70
    assert "GHSA-aaaa-bbbb" in ticket.problem_statement and ticket.acceptance_criteria == FINDING.criteria
    [row] = store.list_quality_runs("darkfac", "security")
    assert row["host"] == "notebook" and row["event"] == "coordinator_tick"

    hit = _tick(store, queue, collector, now=T0 + timedelta(hours=1))["domains"]["security"]
    assert hit["reason"] == "evidence_valid" and hit["reuse"]["inference_cost_usd"] == 0 and hit["reuse"]["findings"] == 1
    changed = _tick(store, queue, collector, now=T0 + timedelta(hours=2), inputs={"code_tree": "t2"})
    assert changed["domains"]["security"]["tickets"][0]["action"] == "updated"
    assert len(queue.tickets) == 1 and collector.calls == 2


def test_concurrent_admission_of_same_finding_creates_one_ticket(store):
    queue, barrier, results = FakeQueue(), threading.Barrier(5), []

    def worker():
        barrier.wait()
        results.extend(admit_findings(store, queue, "darkfac", "security", [FINDING, FINDING], QualityPolicy(), "w1", T0))

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(queue.tickets) == 1 and sum(r["action"] == "created" for r in results) == 1
    assert len(results) == 5  # the duplicate inside one round is collapsed too


def test_crash_between_claim_and_ticket_is_retaken_after_lease(store):
    queue, key = FakeQueue(), finding_key("darkfac", "security", FINDING)
    store.claim_quality_run("darkfac", "finding:security", key, {"status": "running"}, T0, T0 - timedelta(hours=1))
    busy = admit_findings(store, queue, "darkfac", "security", [FINDING], QualityPolicy(), "w1", T0 + timedelta(minutes=5))
    assert busy[0]["action"] == "claimed_elsewhere" and not queue.tickets
    later = admit_findings(store, queue, "darkfac", "security", [FINDING], QualityPolicy(), "w2", T0 + timedelta(hours=2))
    assert later[0]["action"] == "created" and len(queue.tickets) == 1


def test_finding_crosses_feeder_then_recheck_resolves_and_regression_reopens(store):
    queue = FakeQueue()
    _tick(store, queue, _found(FINDING))
    [ticket] = queue.tickets.values()
    assert "dominio=security" in ticket.problem_statement
    assert f"fingerprint={finding_key('darkfac', 'security', FINDING)}" in ticket.problem_statement
    assert ticket.non_goals and ticket.reachability_contract

    feeder = BacklogFeeder(queue, control_store=store)
    assert [candidate.id for candidate in feeder.list_eligible_tickets(now=T0)] == [ticket.id]

    disabled = QualityPolicy(domains={"security": QualityDomainPolicy(enabled=False)})
    blocked = _tick(
        store,
        queue,
        _found(QualityFinding(title="novo", reference="GHSA-new")),
        now=T0 + timedelta(minutes=30),
        inputs={"code_tree": "disabled-change"},
        policy=disabled,
    )
    assert blocked["domains"]["security"]["reason"] == "disabled"
    assert list(queue.tickets) == [ticket.id]
    assert [candidate.id for candidate in feeder.list_eligible_tickets(now=T0 + timedelta(minutes=30))] == [ticket.id]

    queue.save_ticket(ticket.model_copy(update={"status": DeliveryStatus.COMPLETED, "delivery_evidence": "sha:abc"}))
    clean = Counter(
        CollectorResult(
            outcome=QualityOutcome.SUCCESS_NO_FINDINGS,
            coverage_checked=1,
            coverage_total=1,
            evidence_refs=["osv:snapshot-2026-12-01"],
        )
    )
    _tick(store, queue, clean, now=T0 + timedelta(hours=1), inputs={"code_tree": "fixed"})
    latest = store.list_quality_runs("darkfac", "security")[0]
    assert latest["rechecked_resolved"] == [ticket.id]
    assert latest["recheck_evidence"] == [{
        "ticket_id": ticket.id,
        "outcome": "resolved",
        "due_key": latest["due_key"],
        "inputs_digest": latest["inputs_digest"],
        "evidence_refs": ["osv:snapshot-2026-12-01"],
        "observed_at": latest["finished_at"],
    }]
    again = _tick(store, queue, _found(FINDING), now=T0 + timedelta(hours=2), inputs={"code_tree": "regressed"})
    assert again["domains"]["security"]["tickets"][0]["action"] == "reopened"
    assert queue.tickets[ticket.id].status == DeliveryStatus.PLANNED and len(queue.tickets) == 1


def test_queue_outage_fails_round_for_retry_without_losing_finding(store):
    queue, collector = FakeQueue(), _found(FINDING)
    queue.fail = True
    first = _tick(store, queue, collector)
    assert first["domains"]["security"]["status"] == "failed"
    assert store.list_quality_runs("darkfac", "security")[0]["deferral_reason"] == "admission_error:RuntimeError"
    queue.fail = False
    retry = _tick(store, queue, collector, now=T0 + timedelta(minutes=1))
    assert retry["domains"]["security"]["due_key"].endswith("-r1") and len(queue.tickets) == 1


def test_tick_respects_pause_disabled_domain_and_quota_floor(store):
    queue, collector = FakeQueue(), _found(FINDING)
    assert _tick(store, queue, collector, gate=lambda: "fleet_paused")["skipped"] == "fleet_paused"
    paid = QualityPolicy(domains={"security": QualityDomainPolicy(max_cost_usd=1.0)})
    assert _tick(store, queue, collector, policy=paid, quota_ok=lambda: False)["domains"]["security"]["reason"] == "quota_floor"
    off = QualityPolicy(domains={"security": QualityDomainPolicy(enabled=False)})
    assert _tick(store, queue, collector, policy=off)["domains"]["security"]["reason"] == "disabled"
    assert collector.calls == 0 and not queue.tickets and not store.list_quality_runs("darkfac")


def test_default_gate_and_default_collectors_are_connected(monkeypatch):
    monkeypatch.setattr("core.line.fleet_dispatcher.read_pause", lambda: None)
    monkeypatch.setenv("DARKFAC_HOST_ID", "Notebook")
    monkeypatch.setenv("DARKFAC_FLEET_DISABLED_HOSTS", "desktop, notebook")
    assert quality_cycle.default_gate() == "host_disabled"
    monkeypatch.setenv("DARKFAC_FLEET_DISABLED_HOSTS", "desktop")
    assert quality_cycle.default_gate() is None
    assert set(quality_cycle.DEFAULT_COLLECTORS) == {"docs", "security", "efficiency"}
    assert all(collector.version != "pending" for collector in quality_cycle.DEFAULT_COLLECTORS.values())


def test_maybe_tick_throttles_dispatcher_cycles(monkeypatch):
    seen = []
    monkeypatch.setattr(quality_cycle, "_last_tick_at", 0.0)
    monkeypatch.setattr(quality_cycle, "tick", lambda **kw: seen.append(kw) or {"ok": True})
    assert quality_cycle.maybe_tick(clock=lambda: 1000.0) == {"ok": True}
    assert quality_cycle.maybe_tick(clock=lambda: 1100.0) is None
    assert quality_cycle.maybe_tick(clock=lambda: 1400.0) == {"ok": True} and len(seen) == 2


# --- T5: deterministic documentation, applicable-security and efficiency probes -----------------------


def _context(domain, *, max_items=200, max_chars=24_000, ratio=1.5, budget=0.0):
    return quality_cycle.CollectorContext(
        "darkfac", domain, "digest", budget, max_evidence_items=max_items,
        max_context_chars=max_chars, deviation_ratio=ratio,
    )


def test_documentation_probe_cites_procedure_section_and_divergent_observation(tmp_path):
    page = tmp_path / "docs" / "manual" / "worker.md"
    page.parent.mkdir(parents=True)
    page.write_text("<!-- covers: core/worker.py -->\n# Operacao do worker\nO worker faz X.\n", encoding="utf-8")
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "worker.py").write_text("BEHAVIOUR = 'Y'\n", encoding="utf-8")

    result = quality_cycle.documentation_probe(
        _context("docs"), root=tmp_path, changed_paths=["core/worker.py"]
    )

    assert result.outcome == QualityOutcome.SUCCESS_WITH_FINDINGS
    assert result.cost_usd == 0 and result.inference_calls == 0
    [finding] = result.findings
    assert "docs/manual/worker.md#Operacao do worker" in finding.reference
    assert "observacao=git:working-tree:core/worker.py" in finding.reference
    assert result.evidence_refs == ["docs/manual/worker.md", "git:working-tree:core/worker.py"]

    reconciled = quality_cycle.documentation_probe(
        _context("docs"), root=tmp_path,
        changed_paths=["core/worker.py", "docs/manual/worker.md"],
    )
    assert reconciled.outcome == QualityOutcome.SUCCESS_NO_FINDINGS
    assert reconciled.findings == []


def test_documentation_probe_fails_closed_without_procedure_evidence(tmp_path):
    result = quality_cycle.documentation_probe(_context("docs"), root=tmp_path, changed_paths=[])
    assert result.outcome == QualityOutcome.NOT_APPLICABLE
    assert result.deferral_reason == "documentation_procedures_missing"
    assert result.findings == []


def test_security_probe_only_reports_advisory_applicable_to_declared_version(tmp_path):
    (tmp_path / "requirements.txt").write_text("widget==1.2.0\nother==4.0\n", encoding="utf-8")
    advisories = tmp_path / "advisories.json"
    advisories.write_text(
        json.dumps(
            {
                "vulns": [
                    {
                        "id": "GHSA-applicable",
                        "url": "https://example.test/GHSA-applicable",
                        "affected": [{"package": {"ecosystem": "PyPI", "name": "widget"}, "versions": ["1.2.0"]}],
                    },
                    {
                        "id": "GHSA-fixed",
                        "affected": [{
                            "package": {"ecosystem": "PyPI", "name": "other"},
                            "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "4.0"}]}],
                        }],
                    },
                    {
                        "id": "GHSA-wrong-ecosystem",
                        "affected": [{"package": {"ecosystem": "npm", "name": "widget"}, "versions": ["1.2.0"]}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    result = quality_cycle.security_probe(_context("security"), root=tmp_path, advisory_path=advisories)

    assert result.outcome == QualityOutcome.SUCCESS_WITH_FINDINGS
    assert result.coverage_checked == result.coverage_total == 3
    [finding] = result.findings
    assert finding.target == "widget==1.2.0"
    assert "GHSA-applicable" in finding.reference
    assert "dependency=widget==1.2.0" in finding.reference
    assert "declared_at=requirements.txt:1" in finding.reference
    assert "GHSA-fixed" not in finding.reference and result.cost_usd == 0


def test_security_probe_missing_or_non_applicable_evidence_never_invents_finding(tmp_path):
    (tmp_path / "requirements.txt").write_text("widget==2.0\n", encoding="utf-8")
    missing = quality_cycle.security_probe(
        _context("security"), root=tmp_path, advisory_path=tmp_path / "missing.json"
    )
    assert missing.outcome == QualityOutcome.WAITING_RESOURCE
    assert missing.deferral_reason == "advisory_source_missing" and missing.findings == []

    source = tmp_path / "advisories.json"
    source.write_text(json.dumps([{"id": "CVE-X", "package": "widget", "affected_versions": ["1.0"]}]), encoding="utf-8")
    clean = quality_cycle.security_probe(_context("security"), root=tmp_path, advisory_path=source)
    assert clean.outcome == QualityOutcome.SUCCESS_NO_FINDINGS and clean.findings == []


def _telemetry_run(run_id, timestamp, cost, latency, retries=None, success=True, tokens=100):
    metadata = {} if retries is None else {"retry_count": retries}
    return {
        "id": run_id, "timestamp": timestamp, "cost_usd": cost, "latency_ms": latency,
        "success": success, "output_tokens": tokens, "metadata": metadata,
    }


def test_efficiency_probe_reports_observed_cost_time_and_retry_deviations():
    runs = [
        _telemetry_run("b1", "2026-12-01T00:00:00Z", 1.0, 100, 0),
        _telemetry_run("b2", "2026-12-01T01:00:00Z", 1.0, 100, 0),
        _telemetry_run("r1", "2026-12-02T00:00:00Z", 2.0, 200, 2),
        _telemetry_run("r2", "2026-12-02T01:00:00Z", 2.0, 200, 2),
    ]

    result = quality_cycle.efficiency_probe(_context("efficiency"), runs=runs)

    assert result.outcome == QualityOutcome.SUCCESS_WITH_FINDINGS
    assert result.coverage_checked == result.coverage_total == 3
    assert {finding.target for finding in result.findings} == {"cost_usd", "latency_ms/output_tokens", "metadata.retry_count"}
    assert all("series=[b1,b2,r1,r2]" in finding.reference for finding in result.findings)
    assert all("baseline_" in finding.reference and "recent_" in finding.reference for finding in result.findings)
    assert result.cost_usd == 0 and result.inference_calls == 0


def test_efficiency_probe_latency_ignores_outlier_runs_but_catches_shift():
    outlier = [
        _telemetry_run("b1", "1", 1.0, 100, 0), _telemetry_run("b2", "2", 1.0, 100, 0),
        _telemetry_run("r1", "3", 1.0, 100, 0), _telemetry_run("r2", "4", 1.0, 100, 0),
        _telemetry_run("r3", "5", 1.0, 100, 0), _telemetry_run("r4", "6", 1.0, 9_000_000, 0),
    ]
    assert quality_cycle.efficiency_probe(_context("efficiency"), runs=outlier).findings == []

    shifted = [_telemetry_run(f"b{i}", str(i), 1.0, 100, 0) for i in range(3)] + [
        _telemetry_run(f"r{i}", str(i + 3), 1.0, 300, 0) for i in range(3)
    ]
    findings = quality_cycle.efficiency_probe(_context("efficiency"), runs=shifted).findings
    assert [f.target for f in findings] == ["latency_ms/output_tokens"]
    assert "baseline_median=1;" in findings[0].reference
    assert "mediana recente de latency_ms/output_tokens" in findings[0].criteria[0]


def test_efficiency_probe_time_ignores_timeouts_and_reports_exclusions():
    runs = [
        _telemetry_run("b1", "1", 1.0, 100, 0), _telemetry_run("b2", "2", 1.0, 100, 0),
        _telemetry_run("r1", "3", 1.0, 100, 0), _telemetry_run("r2", "4", 1.0, 100, 0),
        _telemetry_run("r3", "5", 1.0, 9_000_000, 0, success=False, tokens=0),
    ]
    result = quality_cycle.efficiency_probe(_context("efficiency"), runs=runs)
    assert result.findings == [] and result.outcome == QualityOutcome.SUCCESS_NO_FINDINGS
    assert any("baseline=0 recent=1" in ref for ref in result.evidence_refs)


def test_efficiency_probe_few_eligible_runs_marks_latency_missing_and_real_shift_is_found():
    runs = [
        _telemetry_run("b1", "1", 1.0, 100, 0), _telemetry_run("b2", "2", 1.0, 100, 0, success=False),
        _telemetry_run("r1", "3", 1.0, 100, 0), _telemetry_run("r2", "4", 1.0, 100, 0),
    ]
    result = quality_cycle.efficiency_probe(_context("efficiency"), runs=runs)
    assert result.outcome == QualityOutcome.PARTIAL
    assert result.deferral_reason == "latency_telemetry_missing"

    slower = [_telemetry_run(f"b{i}", str(i), 1.0, 100, 0) for i in range(3)] + [
        _telemetry_run(f"r{i}", str(i + 3), 1.0, 160, 0) for i in range(3)
    ]
    assert [f.target for f in quality_cycle.efficiency_probe(_context("efficiency"), runs=slower).findings] == [
        "latency_ms/output_tokens"
    ]


def test_efficiency_probe_longer_outputs_do_not_count_as_latency_regression():
    # USR-596: latency_ms bruta dobra porque as saidas ficaram 2x maiores; ms por token e estavel.
    runs = [_telemetry_run(f"b{i}", str(i), 1.0, 1000, 0, tokens=100) for i in range(3)] + [
        _telemetry_run(f"r{i}", str(i + 3), 1.0, 2200, 0, tokens=200) for i in range(3)
    ]
    result = quality_cycle.efficiency_probe(_context("efficiency"), runs=runs)
    assert result.findings == []
    assert result.outcome == QualityOutcome.SUCCESS_NO_FINDINGS


def test_efficiency_probe_truncation_keeps_newest_runs_in_order():
    latencies = [100] * 6 + [100, 100, 300, 300]
    runs = [_telemetry_run(f"x{i}", f"{i:02d}", 1.0, v, 0) for i, v in enumerate(latencies)]
    result = quality_cycle.efficiency_probe(_context("efficiency", max_items=4), runs=runs)
    assert result.outcome == QualityOutcome.PARTIAL
    assert "evidence_context_limit" in result.deferral_reason
    assert [f.target for f in result.findings] == ["latency_ms/output_tokens"]
    assert "series=[x6,x7,x8,x9]" in result.findings[0].reference


def test_efficiency_probe_insufficient_series_is_not_applicable_and_missing_retries_is_partial():
    insufficient = quality_cycle.efficiency_probe(
        _context("efficiency"), runs=[_telemetry_run("one", "1", 1, 1)]
    )
    assert insufficient.outcome == QualityOutcome.NOT_APPLICABLE
    assert insufficient.deferral_reason == "insufficient_telemetry_series"
    assert insufficient.findings == []

    no_retries = [
        _telemetry_run("b1", "1", 1, 100), _telemetry_run("b2", "2", 1, 100),
        _telemetry_run("r1", "3", 1, 100), _telemetry_run("r2", "4", 1, 100),
    ]
    partial = quality_cycle.efficiency_probe(_context("efficiency"), runs=no_retries)
    assert partial.outcome == QualityOutcome.PARTIAL
    assert partial.coverage_checked == 2 and partial.coverage_total == 3
    assert partial.deferral_reason == "retry_telemetry_missing" and partial.findings == []


def test_round_fails_closed_when_collector_exceeds_context_or_cost_policy(store):
    finding = QualityFinding(title="unsupported", reference="source:1")
    over_context = Counter(CollectorResult(
        outcome=QualityOutcome.SUCCESS_WITH_FINDINGS, findings=[finding], context_chars=2_000,
    ))
    context_policy = QualityPolicy(domains={"docs": QualityDomainPolicy(max_context_chars=1_000)})
    context_result = run_round(store, "darkfac", context_policy, "docs", "context", over_context, now=T0)
    assert context_result.record["status"] == "failed"
    assert context_result.record["deferral_reason"] == "model_context_limit_exceeded"
    assert context_result.record["findings"] == []

    over_cost = Counter(CollectorResult(
        outcome=QualityOutcome.SUCCESS_WITH_FINDINGS, findings=[finding], cost_usd=0.01,
    ))
    cost_result = run_round(store, "darkfac", QualityPolicy(), "security", "cost", over_cost, now=T0)
    assert cost_result.record["status"] == "failed"
    assert cost_result.record["deferral_reason"] == "policy_budget_exceeded"
    assert cost_result.record["budget_exceeded"] and cost_result.record["findings"] == []


def test_efficiency_deviation_across_rounds_dedups_by_metric_and_keeps_cost_separate(store):
    queue = FakeQueue()

    def round_findings(prefix, start):
        runs = [_telemetry_run(f"{prefix}b{i}", f"{start + i:03d}", 1.0, 100, 0) for i in range(3)] + [
            _telemetry_run(f"{prefix}r{i}", f"{start + 3 + i:03d}", 5.0, 400, 0) for i in range(3)
        ]
        return quality_cycle.efficiency_probe(_context("efficiency"), runs=runs).findings

    first, second = round_findings("a", 0), round_findings("c", 100)
    assert first[0].reference != second[0].reference
    assert {f.dedup_ref for f in first} == {f.dedup_ref for f in second}
    assert all("series" not in f.dedup_ref and "baseline" not in f.dedup_ref for f in first)
    out1 = admit_findings(store, queue, "darkfac", "efficiency", first, QualityPolicy(), "w1", T0)
    assert len(queue.tickets) == 2 and {o["action"] for o in out1} == {"created"}
    out2 = admit_findings(store, queue, "darkfac", "efficiency", second, QualityPolicy(), "w2", T0 + timedelta(hours=1))
    assert {o["action"] for o in out2} == {"updated"} and len(queue.tickets) == len(out1)
    assert any("series=[a" in t.problem_statement for t in queue.tickets.values())

    from core.roadmap.models import DeliveryStatus
    for tid, t in list(queue.tickets.items()):
        queue.tickets[tid] = t.model_copy(update={"status": DeliveryStatus.COMPLETED})
    out3 = admit_findings(store, queue, "darkfac", "efficiency", second, QualityPolicy(), "w3", T0 + timedelta(hours=2))
    assert {o["action"] for o in out3} == {"reopened"} and len(queue.tickets) == len(out1)


def test_finding_key_without_dedup_ref_is_unchanged():
    import hashlib
    blob = "|".join(("darkfac", "security", FINDING.target or FINDING.reference, FINDING.reference))
    assert finding_key("darkfac", "security", FINDING) == hashlib.sha256(blob.encode()).hexdigest()[:20]
