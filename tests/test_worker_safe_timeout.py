"""USR-589: a per-test timeout must fail the item, not kill the xdist worker.

Run 47489970566, job ``main-tests (windows-latest 4/4)``, lost the hosted runner
after ~49 minutes with no test log. ``timeout_method = thread`` calls
``os._exit(1)``; under xdist that takes the worker down and the controller
waits until the runner itself is gone. The same shard passed in about four
minutes on the following push.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import _worker_safe_timeout as timeout_guard

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_timeout_callback_does_not_call_os_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    exits: list[int] = []
    raised: list[type[BaseException]] = []
    monkeypatch.setattr(os, "_exit", lambda code: exits.append(code))
    monkeypatch.setattr(timeout_guard, "_raise_in_main_thread", lambda exc: raised.append(exc) or True)
    item = SimpleNamespace(nodeid="tests/test_slow.py::test_hangs")
    settings = SimpleNamespace(timeout=120, method="thread", disable_debugger_detection=True)

    timeout_guard._fire(item, settings)

    assert raised == [timeout_guard.WorkerSafeTimeout]
    assert exits == []


def test_failed_interrupt_still_does_not_call_os_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    exits: list[int] = []
    monkeypatch.setattr(os, "_exit", lambda code: exits.append(code))
    monkeypatch.setattr(timeout_guard, "_raise_in_main_thread", lambda _exc: False)
    item = SimpleNamespace(nodeid="tests/test_slow.py::test_hangs")
    settings = SimpleNamespace(timeout=120, method="thread", disable_debugger_detection=True)

    timeout_guard._fire(item, settings)

    captured = capsys.readouterr()
    assert exits == []
    assert "refusing os._exit" in captured.err
    assert "tests/test_slow.py::test_hangs" in captured.err


def test_frozen_vm_time_does_not_consume_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """USR-584: a 200s freeze counts as one capped tick, so the 120s limit is not spent."""

    clock = [0.0]
    steps: list[float] = []

    def wait(_seconds: float) -> bool:
        steps.append(200.0 if not steps else 1.0)
        clock[0] += steps[-1]
        return False

    monkeypatch.setattr(timeout_guard.time, "monotonic", lambda: clock[0])

    assert timeout_guard._wait_running_time(120.0, SimpleNamespace(wait=wait))
    assert clock[0] == 200.0 + 120.0 - timeout_guard._MAX_TICK_SEC


@pytest.mark.parametrize("workers", ["0", "2"])
def test_timed_out_test_fails_and_the_worker_runs_the_next_test(tmp_path: Path, workers: str) -> None:
    """A 1s limit on a 3s sleep must not skip the following test or hang the session."""

    suite = tmp_path / "test_timeout_sample.py"
    suite.write_text(
        textwrap.dedent(
            """
            import time

            def test_hangs():
                time.sleep(3)

            def test_continues():
                assert True
            """
        ),
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUTF8"] = "1"
    env["PY_COLORS"] = "0"
    command = [
        sys.executable,
        "-m",
        "pytest",
        str(suite),
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "tests._worker_safe_timeout",
        "-o",
        "timeout=1",
        "-o",
        "timeout_method=thread",
        "-o",
        "addopts=",
        "--noconftest",
        "-n",
        workers,
    ]

    completed = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 1, output
    assert "1 failed, 1 passed" in output or "1 error, 1 passed" in output, output
    assert "WorkerSafeTimeout" in output or "worker was kept alive" in output, output
