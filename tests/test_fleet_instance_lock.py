"""USR-587: um unico despachante ``--loop`` por host."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from core.line import fleet_dispatcher as fd
from core.line import instance_lock

ROOT = Path(__file__).resolve().parents[1]

_HOLDER = """
import time
from core.line.instance_lock import InstanceLock
lock = InstanceLock()  # a referencia mantem o arquivo aberto, e com ele a trava
assert lock.acquire()
print("locked", flush=True)
time.sleep(60)
"""


@pytest.fixture
def started(tmp_path: Path, monkeypatch) -> list[str]:
    """Trava isolada e despachante falso; devolve o que chegou a rodar."""
    monkeypatch.setenv(instance_lock.LOCK_PATH_ENV, str(tmp_path / "dispatcher.lock"))
    monkeypatch.delenv(instance_lock.HANDOFF_ENV, raising=False)
    monkeypatch.setattr(fd, "configure_logging", lambda *_a, **_k: None)
    runs: list[str] = []

    class Dispatcher:
        def __init__(self, _config: object, **_kwargs: object) -> None:
            runs.append("built")

        def run_forever(self) -> None:
            assert instance_lock.HANDOFF_ENV not in os.environ
            assert not instance_lock.InstanceLock().acquire(), "o loop roda sem segurar a trava"
            runs.append("forever")

    monkeypatch.setattr(fd, "FleetDispatcher", Dispatcher)
    return runs


def test_second_instance_exits_and_dead_holder_frees_the_lock(started, caplog) -> None:
    caplog.set_level(logging.INFO, logger="darkfac.line.fleet_dispatcher")
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"

        assert fd.main(["--loop"]) == 0
        assert started == []
        assert '"event": "dispatcher_instance_refused"' in caplog.text
        assert f'"holder_pid": {instance_lock.InstanceLock().owner_pid()}' in caplog.text
    finally:
        holder.kill()
        holder.wait(timeout=30)
        holder.stdout.close()

    # Morte forcada, sem release: o SO solta e a proxima instancia sobe (com folga para o Windows).
    probe = instance_lock.InstanceLock()
    assert probe.acquire(wait_sec=10)
    probe.release()
    assert fd.main(["--loop"]) == 0
    assert started == ["built", "forever"]
    assert fd.main(["--loop"]) == 0, "a saida normal tambem solta a trava"
    assert started.count("forever") == 2


def test_exec_successor_waits_for_the_predecessor_lock(started, monkeypatch) -> None:
    predecessor = instance_lock.InstanceLock()
    assert predecessor.acquire()
    seen: list[str | None] = []
    dispatcher = object.__new__(_REAL_DISPATCHER)
    dispatcher._exec_fn = lambda *_a: seen.append(os.environ.get(instance_lock.HANDOFF_ENV))
    dispatcher._exec_successor([sys.executable])
    assert seen == [str(os.getpid())]
    assert instance_lock.HANDOFF_ENV not in os.environ
    assert not instance_lock.InstanceLock().acquire(), "o exec nao solta a trava antes de sair"

    monkeypatch.setenv(instance_lock.HANDOFF_ENV, str(os.getpid()))
    exiting = threading.Timer(0.5, predecessor.release)
    exiting.start()
    try:
        assert fd.main(["--loop"]) == 0
    finally:
        exiting.join()
        predecessor.release()
    assert started == ["built", "forever"]


def test_unreachable_lock_fails_closed(started, tmp_path: Path, monkeypatch) -> None:
    blocker = tmp_path / "arquivo"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(instance_lock.LOCK_PATH_ENV, str(blocker / "dispatcher.lock"))
    assert fd.main(["--loop"]) == 1
    assert started == []


_REAL_DISPATCHER = fd.FleetDispatcher
