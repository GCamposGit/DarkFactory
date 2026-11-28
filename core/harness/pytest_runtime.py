"""Memory-safe pytest arguments and a single recovery from xdist infrastructure failure."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, TextIO


def console_python(executable: str | None = None) -> str:
    """Interpretador de console para filhos: nunca ``pythonw.exe``.

    Sob ``pythonw`` (app GUI) a CRT nao atualiza os handles padrao no ``dup2``; a captura
    de fd do pytest deixa STD_INPUT apontando para handle fechado e todo ``subprocess``
    seguinte falha com ``WinError 6`` ou trava. O despachante roda sob ``pythonw``.
    """
    exe = Path(executable or sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return str(exe.with_name("python.exe"))
    return str(exe)


def with_workers(command: list[str], workers: int) -> list[str]:
    """Replace xdist options, using in-process pytest for zero or one worker."""
    result: list[str] = []
    tokens = iter(command)
    for token in tokens:
        if token in ("-n", "--numprocesses", "--dist", "--maxprocesses"):
            value = next(tokens, None)
            if token == "--dist" and workers > 1 and value is not None:
                result.extend([token, value])
        elif token.startswith("--dist=") and workers > 1:
            result.append(token)
        elif not token.startswith(("-n=", "--numprocesses=", "--dist=", "--maxprocesses=")):
            result.append(token)
    return [*result, "-n", str(workers if workers > 1 else 0)]


def _last_failed_cache_exists(root: Path) -> bool:
    from tests._cache_dir import external_cache_dir

    try:
        cached = json.loads((external_cache_dir(root) / "v/cache/lastfailed").read_text(encoding="utf-8"))
        return isinstance(cached, dict) and bool(cached)
    except (OSError, ValueError):
        return False


class StreamedTimeout(subprocess.TimeoutExpired):
    """Timeout whose output was already echoed live; callers must not print it again."""


def run_streaming(
    command: list[str], *, cwd: Path, timeout: float, heartbeat_s: float = 30.0,
    out: TextIO | None = None, **_ignored: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a command echoing its output line by line (flushed) while still capturing it."""
    sink = out or sys.stdout
    # stdin explicito: um handle herdado invalido (portao headless no Windows) quebra todo subprocess do filho.
    process = subprocess.Popen(
        command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    chunks: list[str] = []

    def pump() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            chunks.append(line)
            try:
                sink.write(line)
            except UnicodeEncodeError:
                # Console sem UTF-8: sem isto a thread morre, o pipe enche e o filho trava.
                sink.write(line.encode("ascii", "backslashreplace").decode("ascii"))
            sink.flush()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    started = time.monotonic()
    while True:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            process.kill()
            reader.join(5)
            process.wait()
            raise StreamedTimeout(command, timeout, output="".join(chunks))
        reader.join(min(heartbeat_s, remaining))
        if not reader.is_alive():
            break
        print(f"[TEST_PROGRESS] running elapsed_sec={time.monotonic() - started:.0f} output_lines={len(chunks)}",
              file=sink, flush=True)
    process.wait()
    result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(command, process.returncode, stdout="".join(chunks))
    result.streamed = True  # type: ignore[attr-defined]
    return result


def run_with_serial_retry(
    command: list[str], *, cwd: Path, timeout: float,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None, **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Retry a crashed parallel pytest once, sharing its original time budget."""
    run = runner or subprocess.run
    started = time.monotonic()
    result = run(command, cwd=cwd, timeout=timeout, **kwargs)
    parallel = any(token == "-n" and command[i + 1] not in ("0", "1")
                   for i, token in enumerate(command[:-1]))
    output = result.stdout or ""
    crashed = result.returncode == 3 or re.search(r"INTERNALERROR|EOFError|worker.*crash", output, re.IGNORECASE)
    if result.returncode == 0 or not parallel or not crashed:
        return result
    print("[XDIST_RETRY] worker crash; retrying once with -n 0")
    retry = with_workers(command, 0)
    if _last_failed_cache_exists(cwd):
        retry.append("--lf")
    remaining = timeout - (time.monotonic() - started)
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, timeout, output=output)
    # Keep the first crash out of the verdict; the serial attempt is authoritative.
    return run(retry, cwd=cwd, timeout=remaining, **kwargs)
