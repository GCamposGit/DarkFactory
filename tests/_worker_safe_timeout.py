"""Per-test timeout that keeps the xdist worker alive (USR-589).

``pytest-timeout``'s ``thread`` method (forced in ``pytest.ini``) dumps stacks
and calls ``os._exit(1)``. Under pytest-xdist that kills the worker. The
controller then sits in the execnet read until the harness step budget (~3000s)
and, on the GitHub-hosted Windows runner, the agent dies with it: the job
``main-tests (windows-latest 4/4)`` of run 47489970566 ended as "The hosted
runner lost communication with the server" with no test log. Sibling shards
finished in a few minutes; the same shard passed in ~4 minutes on the next push.

This plugin wins ``pytest_timeout_set_timer`` (``firstresult``, ``tryfirst``)
for the thread method and raises in the test thread instead. A test that
exceeds the limit fails; the worker reports it and keeps running the rest.

The limit counts time the process was running, not wall clock (USR-584): a
worker VM that froze for ~3 minutes mid-suite (heartbeats at 30s, then 239s)
failed a 2s test with the 120s limit.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from typing import Any

import pytest

_TICK_SEC = 1.0
#: Most one tick may count. A longer gap means the process was not running.
_MAX_TICK_SEC = 5.0

_INTERRUPT_FAILED = (
    "[TIMEOUT] {nodeid} exceeded {timeout}s; could not interrupt the test thread; refusing os._exit"
)


class WorkerSafeTimeout(BaseException):
    """Raised in the test thread when the per-test limit is exceeded.

    ``BaseException`` so ``except Exception`` inside a test cannot swallow it.
    It is not ``SystemExit`` and not ``KeyboardInterrupt``: pytest records the
    item and continues the session, including other xdist workers.
    """

    def __init__(self, message: str = "per-test timeout exceeded; worker was kept alive") -> None:
        super().__init__(message)


def _raise_in_main_thread(exc_type: type[BaseException]) -> bool:
    """Ask the main thread to raise ``exc_type``. False when it cannot be delivered.

    ``PyThreadState_SetAsyncExc`` only arms the exception. A thread blocked in a
    C call (``subprocess``) receives it when that call returns, so the worker
    process stays up. ``os._exit`` is intentionally not a fallback.
    """

    ident = threading.main_thread().ident
    if not isinstance(ident, int) or ident <= 0:
        return False
    setter = ctypes.pythonapi.PyThreadState_SetAsyncExc
    setter.argtypes = (ctypes.c_ulong, ctypes.py_object)
    setter.restype = ctypes.c_int
    targeted = setter(ctypes.c_ulong(ident), ctypes.py_object(exc_type))
    if targeted == 1:
        return True
    if targeted > 1:
        setter(ctypes.c_ulong(ident), None)
    return False


def _fire(item: Any, settings: Any) -> None:
    """Interrupt ``item`` without terminating the process."""

    try:
        from pytest_timeout import is_debugging
    except Exception:
        is_debugging = None  # type: ignore[assignment]
    if is_debugging is not None and not getattr(settings, "disable_debugger_detection", False):
        try:
            if is_debugging():
                return
        except Exception:
            pass
    timeout = getattr(settings, "timeout", "?")
    nodeid = getattr(item, "nodeid", "<unknown>")
    if not _raise_in_main_thread(WorkerSafeTimeout):
        print(_INTERRUPT_FAILED.format(nodeid=nodeid, timeout=timeout), file=sys.stderr, flush=True)


def _wait_running_time(limit: float, cancelled: threading.Event) -> bool:
    """Wait until ``limit`` seconds of running time pass. False when cancelled first."""

    counted = 0.0
    last = time.monotonic()
    while counted < limit:
        if cancelled.wait(min(_TICK_SEC, limit - counted)):
            return False
        now = time.monotonic()
        counted += min(now - last, _MAX_TICK_SEC)
        last = now
    return True


def _use_builtin_signal(settings: Any) -> bool:
    """True when pytest-timeout's SIGALRM path is available and selected.

    That path calls ``pytest.fail`` and does not ``os._exit``. Windows has no
    ``setitimer``, and ``pytest.ini`` pins ``timeout_method = thread``.
    """

    if getattr(settings, "method", None) != "signal":
        return False
    if threading.current_thread() is not threading.main_thread():
        return False
    import signal

    return hasattr(signal, "setitimer")


@pytest.hookimpl(tryfirst=True)
def pytest_timeout_set_timer(item: Any, settings: Any) -> bool | None:
    """Install a thread timer that does not kill the worker. ``True`` blocks ``os._exit``."""

    if _use_builtin_signal(settings):
        return None
    cancelled = threading.Event()

    def watch() -> None:
        if _wait_running_time(float(settings.timeout), cancelled):
            _fire(item, settings)

    timer = threading.Thread(target=watch, daemon=True)
    timer.name = f"darkfac-timeout {getattr(item, 'nodeid', '')}"

    def cancel() -> None:
        cancelled.set()
        if threading.current_thread() is not timer:
            timer.join(timeout=1.0)

    item._darkfac_timeout_cancel = cancel  # noqa: SLF001 - read back by our cancel hook
    timer.start()
    return True


@pytest.hookimpl(tryfirst=True)
def pytest_timeout_cancel_timer(item: Any) -> bool | None:
    """Cancel the timer installed above. ``None`` leaves the builtin signal timer alone."""

    cancel = getattr(item, "_darkfac_timeout_cancel", None)
    if cancel is None:
        return None
    cancel()
    return True
