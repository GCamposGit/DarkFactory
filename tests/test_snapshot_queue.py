"""USR-591: snapshot publication under the main ruleset and the safe periodic tick."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

import httpx
import pytest

from core.demands import snapshot_task
from scripts import snapshot_queue

TOKEN = "ghs_secret_token_value"
DAY = "2026-12-08"
FILES = {snapshot_queue.OWNER_ACTIONS_RELATIVE: '{"actions": []}\n'}
REJECTION = "remote: error: GH013: Repository rule violations found for refs/heads/main."


def _run(args: list[str], cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    remote, clone = tmp_path / "remote.git", tmp_path / "clone"
    _run(["init", "--bare", "-b", "main", str(remote)], tmp_path)
    _run(["clone", str(remote), str(clone)], tmp_path)
    _run(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "init"], clone)
    _run(["push", "origin", "HEAD:main"], clone)
    monkeypatch.setattr(snapshot_queue, "_marker_path", lambda: tmp_path / "marker.json")
    return clone


def _protect_main(monkeypatch: pytest.MonkeyPatch, stderr: str = REJECTION) -> None:
    real = snapshot_queue._git

    def fake(args: list[str], cwd: Path, *, token: str | None = None) -> subprocess.CompletedProcess[str]:
        if args == ["push", "origin", "HEAD:main"]:
            return subprocess.CompletedProcess(args, 1, "", f"{stderr} {token}")
        if args == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(args, 0, "https://github.com/acme/factory.git\n", "")
        return real(args, cwd, token=token)

    monkeypatch.setattr(snapshot_queue, "_git", fake)


def _github(calls: list[str], *, open_branch: str | None = None, graphql: dict | None = None) -> httpx.Client:
    def pr(branch: str) -> dict:
        return {"number": 7, "node_id": "PR_7", "html_url": "https://github.com/acme/factory/pull/7",
                "head": {"ref": branch}}

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/graphql":
            assert "mergeMethod: SQUASH" in json.loads(request.content)["query"]
            return httpx.Response(200, json=graphql or {"data": {}})
        if request.method == "GET":
            return httpx.Response(200, json=[pr(open_branch)] if open_branch else [])
        if request.method == "PUT":
            return httpx.Response(200, json={"merged": True})
        return httpx.Response(201, json=pr(json.loads(request.content)["head"]))

    return httpx.Client(transport=httpx.MockTransport(handle))


def _snapshot(repo: Path, http: httpx.Client | None = None) -> snapshot_queue.SnapshotResult:
    return snapshot_queue.run_snapshot(repo, files=FILES, token=TOKEN, today=DAY, http=http)


def test_direct_push_is_kept(repo: Path) -> None:
    result = _snapshot(repo)
    assert (result.ok, result.action) == (True, "pushed")
    assert _run(["ls-remote", "origin", "refs/heads/main"], repo).startswith(result.commit)
    assert snapshot_queue.already_done_today(DAY)


@pytest.mark.parametrize("stderr", [REJECTION, "protected branch hook declined", "Required status check is expected"])
def test_protected_main_opens_auto_merge_pr(repo: Path, monkeypatch: pytest.MonkeyPatch, stderr: str) -> None:
    _protect_main(monkeypatch, stderr)
    calls: list[str] = []
    result = _snapshot(repo, _github(calls))
    assert (result.ok, result.action, result.stale_since) == (True, "pr_opened", None)
    assert result.pr_url.endswith("/pull/7")
    assert calls == ["GET /repos/acme/factory/pulls", "POST /repos/acme/factory/pulls", "POST /graphql"]
    assert _run(["ls-remote", "origin", f"refs/heads/chore/queue-snapshot-{DAY}"], repo).startswith(result.commit)
    assert snapshot_queue.already_done_today(DAY)


def test_open_snapshot_pr_is_reused(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _protect_main(monkeypatch)
    calls: list[str] = []
    result = _snapshot(repo, _github(calls, open_branch="chore/queue-snapshot-2026-12-07"))
    assert (result.action, result.stale_since) == ("pr_opened", "2026-12-07")
    assert calls == ["GET /repos/acme/factory/pulls", "POST /graphql"]
    assert _run(["ls-remote", "origin", "refs/heads/chore/queue-snapshot-2026-12-07"], repo).startswith(result.commit)


def test_clean_pr_is_merged_and_disabled_auto_merge_is_an_error(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _protect_main(monkeypatch)
    calls: list[str] = []
    disabled = {"errors": [{"message": "Auto merge is not allowed for this repository"}]}
    result = _snapshot(repo, _github(calls, graphql=disabled))
    assert (result.ok, result.action) == (False, "error")
    assert "Allow auto-merge" in result.message and result.pr_url
    assert not snapshot_queue.already_done_today(DAY)

    clean = {"errors": [{"message": "Pull request is in clean status"}]}
    assert _snapshot(repo, _github(calls, graphql=clean)).action == "pr_opened"
    assert calls[-1] == "PUT /repos/acme/factory/pulls/7/merge"


def test_other_push_failure_is_a_redacted_error(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _protect_main(monkeypatch, "! [rejected] main -> main (non-fast-forward)")
    calls: list[str] = []
    result = _snapshot(repo, _github(calls))
    assert result.action == "error" and not calls
    assert TOKEN not in result.message


def test_tick_logs_alerts_once_a_day_and_backs_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(snapshot_task, "state_root", lambda: tmp_path)
    monkeypatch.setattr(snapshot_task, "_memory", {})
    attempts: list[str] = []

    def boom(*_args: object, **_kwargs: object) -> None:
        attempts.append("run")
        raise RuntimeError("falhou com ghp_" + "a" * 36)

    monkeypatch.setattr(snapshot_queue, "run_snapshot", boom)
    alerts: list[tuple[str, str]] = []
    notify = lambda title, message: alerts.append((title, message))  # noqa: E731
    start = 1_796_731_200.0  # 00:00 UTC, so the retry below stays in the same day

    with caplog.at_level(logging.INFO, logger="darkfac.snapshot_queue"):
        assert snapshot_task.tick(tmp_path, notify=notify, now=start) is None
        snapshot_task.tick(tmp_path, notify=notify, now=start + snapshot_task.BACKOFF_S - 1)
        assert len(attempts) == 1
        snapshot_task.tick(tmp_path, notify=notify, now=start + snapshot_task.BACKOFF_S)
    assert len(attempts) == 2
    assert len(alerts) == 1
    assert '"action": "error"' in caplog.text
    assert "a" * 36 not in caplog.text + alerts[0][1]


def test_tick_survives_a_broken_alert_and_logs_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(snapshot_task, "state_root", lambda: tmp_path)
    monkeypatch.setattr(snapshot_task, "_memory", {})
    results = [
        snapshot_queue.SnapshotResult(False, "error", "x"),
        snapshot_queue.SnapshotResult(True, "pr_opened", "ok", commit="abc", pr_url="https://pr/1"),
    ]
    monkeypatch.setattr(snapshot_queue, "run_snapshot", lambda *_a, **_k: results.pop(0))

    def broken(_title: str, _message: str) -> None:
        raise OSError("telegram fora")

    with caplog.at_level(logging.INFO, logger="darkfac.snapshot_queue"):
        assert snapshot_task.tick(tmp_path, notify=broken, now=0.0).action == "error"
        assert snapshot_task.tick(tmp_path, notify=broken, now=snapshot_task.BACKOFF_S).action == "pr_opened"
    assert '"commit": "abc", "pr": "https://pr/1"' in caplog.text
