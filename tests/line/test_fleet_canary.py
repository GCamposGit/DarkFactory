from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.line import fleet_canary


def test_daily_canary_is_created_once_judged_and_alerts_only_when_late(tmp_path: Path) -> None:
    created: list[str] = []
    alerts: list[tuple[str, str, str, str]] = []
    statuses = {"PH-10": ("in_progress", ""), "PH-11": ("planned", "gate_failed")}
    path = tmp_path / "state.json"

    def run(now: datetime) -> dict:
        return fleet_canary.tick(
            now=now, state_path=path,
            create=lambda day: created.append(day) or f"PH-{9 + len(created)}",
            status=lambda tid: statuses[tid],
            alert=lambda *a: alerts.append(a) or True,
        )

    # 05:30 in Brasilia (08:30 UTC): too early, nothing created.
    day1 = datetime(2026, 11, 30, 8, 30, tzinfo=timezone.utc)
    assert run(day1) == {"days": {}}
    # 06:10 Brasilia: created once, a second cycle does not duplicate it.
    run(day1 + timedelta(minutes=40))
    run(day1 + timedelta(hours=1))
    assert created == ["2026-11-30"]
    # Completed within the deadline: green, no alert.
    statuses["PH-10"] = ("completed", "")
    state = run(day1 + timedelta(hours=3))
    assert state["days"]["2026-11-30"]["result"] == "green" and not alerts

    # Next day the ticket stalls in a hold: red after the deadline, alerted exactly once.
    day2 = day1 + timedelta(days=1, minutes=40)
    run(day2)
    run(day2 + fleet_canary.DEADLINE - timedelta(minutes=1))
    assert not alerts
    state = run(day2 + fleet_canary.DEADLINE)
    run(day2 + fleet_canary.DEADLINE + timedelta(hours=1))
    assert alerts == [("2026-12-01", "PH-11", "planned", "gate_failed")]
    assert state["days"]["2026-12-01"]["result"] == "red"
    assert fleet_canary.green_streak(state) == 0

    # A crashing dependency never escapes into the dispatcher cycle.
    assert fleet_canary.tick(now=day2, state_path=tmp_path / "fresh.json", create=lambda _d: 1 / 0) == {}

    # The Hub (VPS) rebuilds the same judgement from the shared queue, without the state file.
    from types import SimpleNamespace

    def ticket(tid: str, day: str, status: str, age: timedelta) -> SimpleNamespace:
        return SimpleNamespace(id=tid, title=f"Canario da frota {day}: registrar o dia em CANARY.md",
                               tags=[fleet_canary.TAG], status=SimpleNamespace(value=status),
                               created_at=day2 - age)

    queued = fleet_canary.state_from_queue(
        [ticket("PH-10", "2026-11-30", "completed", timedelta(days=1)),
         ticket("PH-11", "2026-12-01", "planned", fleet_canary.DEADLINE),
         ticket("PH-12", "2026-12-02", "planned", timedelta(hours=1)),
         SimpleNamespace(id="PH-13", title="outra demanda", tags=[], status=SimpleNamespace(value="completed"))],
        now=day2,
    )
    assert {d: r["result"] for d, r in queued["days"].items()} == {
        "2026-11-30": "green", "2026-12-01": "red", "2026-12-02": None}
