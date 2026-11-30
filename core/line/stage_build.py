"""Shared command-execution helpers for the DarkFac production line.

`run_shell_commands` runs a project's setup/validate/build command list and returns a
`CommandRunResult`; `distill_log` shortens a noisy log; `fill_template` is the tolerant prompt
renderer shared with the review stage. The cloud development/validation stage classes were retired
with the cloud execution path: the fleet runs development through `run_ticket.py`.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from pydantic import BaseModel

logger = logging.getLogger(__name__)


class CommandRunResult(BaseModel):
    """Outcome of running a project's command list (setup/validate/build)."""

    ok: bool
    combined_output: str
    exit_code: int
    duration_s: float


class _KeepMissing(dict):
    """`format_map` mapping that leaves unknown `{name}` placeholders intact."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def fill_template(template: str, **values: str) -> str:
    """Tolerant `str.format`: a `prompts/*.md` with extra placeholders never raises."""
    return template.format_map(_KeepMissing(values))


def _win_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def run_shell_commands(
    commands: Iterable[str],
    cwd: Path,
    *,
    timeout_s: int = 1800,
    env: Optional[dict[str, str]] = None,
    capabilities: Iterable[str] = (),
) -> CommandRunResult:
    """Run each command in `commands` sequentially in `cwd`, stopping at the first failure.

    Commands are project-configured strings (e.g. `"npm test"`,
    `"python -m pytest -q"`); `shell=True` is required to support them as
    written, mirroring how a human or CI runner would invoke them.
    """
    if env is None:
        # USR-370: inherited host env is scrubbed of deploy/backup/DB/delivery credentials. An explicit
        # `env` is the product environment (declared secrets) and is passed through untouched.
        from core.line.agent_env import build_agent_env
        env = build_agent_env(capabilities=capabilities)
    combined: list[str] = []
    start = time.perf_counter()
    exit_code = 0
    for cmd in commands:
        combined.append(f"$ {cmd}")
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                env=env,
                **_win_kwargs(),
            )
        except subprocess.TimeoutExpired:
            combined.append(f"[timeout after {timeout_s}s]")
            exit_code = 124
            break
        except OSError as exc:
            combined.append(f"[failed to launch: {exc}]")
            exit_code = 127
            break
        combined.append(proc.stdout or "")
        if proc.stderr:
            combined.append(proc.stderr)
        exit_code = proc.returncode
        if proc.returncode != 0:
            break
    duration = round(time.perf_counter() - start, 3)
    return CommandRunResult(
        ok=exit_code == 0, combined_output="\n".join(combined), exit_code=exit_code, duration_s=duration
    )


def distill_log(combined_output: str, *, max_lines: int = 150) -> str:
    """Best-effort log distillation: last `max_lines` plus every FAIL|Error line.

    Mirrors the HF-27-05 fallback path for when
    `core.harness.test_subagent.TestSubagentEngine.parse_output` does not
    produce a usable report (e.g. output is not pytest-shaped).
    """
    lines = combined_output.splitlines()
    tail = lines[-max_lines:]
    flagged = [ln for ln in lines if ("FAIL" in ln or "Error" in ln) and ln not in tail]
    parts: list[str] = []
    if flagged:
        parts.append("## Linhas com FAIL|Error\n" + "\n".join(flagged))
    parts.append(f"## Ultimas {len(tail)} linhas\n" + "\n".join(tail))
    return "\n\n".join(parts)

