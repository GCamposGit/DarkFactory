# USR-569: varredura de 20 worktrees no Notebook

Medido em 27/11/2026 no Notebook (`AI_Notebook`, Windows 11, Python 3.12.10, psutil 7.2.2,
28 CPUs lógicas, 31,7 GiB), com o código da branch `ticket/usr-569` (commit base `d0bbeccb`
mais as correções da revisão, ainda não commitadas na hora da medição).

## Comando

```powershell
python $env:TEMP/usr569/bench.py C:/dev/DarkFac/.worktrees/usr-569-20261125T042052Z C:/dev/DarkFac
```

O script (abaixo) cria um repositório descartável com 20 worktrees registradas, limpas, de
ticket `completed` e com mais de 48 h, e cronometra **somente** `sweep_orphan_worktrees`
(a criação das worktrees fica fora do tempo), com a sonda `psutil` real. Depois faz 20 sondas
somente leitura contra o checkout real, para medir o custo com os candidatos de produção.

## Resultado

| Medição | Duração | Sondas | Processos lidos | Candidatos | Chamadas a `open_files()` |
| --- | --- | --- | --- | --- | --- |
| Varredura controlada (20 removidas, 0 restantes, 0 falhas) | **6,39 s** (sondas: 2,40 s) | 20 | 6385 (~320 por sonda) | 0 | 0 |
| 20 sondas no checkout real (somente leitura) | **16,76 s** | 20 | 6393 | 244 | 244 |

Meta do ticket: menos de 600 s para 20 remoções. Linha de base de 24/11: 21 remoções em 3558 s.

## Limites da medição

- No repositório descartável nenhum processo tem `cwd` nele, por isso não há candidatos; a
  segunda linha cobre esse custo (cerca de 0,84 s por sonda no checkout real).
- As worktrees descartáveis têm um único arquivo. A exclusão em disco de uma worktree completa
  da DarkFac não está incluída em nenhuma das duas linhas.

## Saída

```text
2026-11-27 17:16:40,165 INFO orphan worktree sweep: removed=20 preserved=1 failures=0 (blocked=0 ignored=1) duration_s=6.39 probes=20 probe_duration_s=2.40 processes=6385 candidates=0 open_files_calls=0
CONTROLLED {"removed": 20, "blocked": 0, "ignored": 1, "errors": 0, "metrics": {"probes": 20, "processes": 6385, "candidates": 0, "open_files_calls": 0, "duration_s": 6.38874560000022, "probe_duration_s": 2.397134200000437}, "preserved": 1, "failures": 0, "remaining": 0, "live_processes": 320}
ENV {"host": "AI_Notebook", "os": "Windows-11-10.0.26200-SP0", "python": "3.12.10", "psutil": "7.2.2", "logical_cpus": 28, "ram_gib": 31.7}
REAL_CHECKOUT {"probes": 20, "processes": 6393, "candidates": 244, "open_files_calls": 244, "duration_s": 16.76039509999964, "wall_s": 16.76194170000008, "unknown": 0}
```

## Script

```python
"""USR-569 controlled benchmark: 20 registered, clean, discardable worktrees, live psutil probe.

Usage: python bench.py <darkfac-code-root>. Only the throwaway repository is removed from;
the optional real-checkout section calls the read-only holder probe.
"""

import json
import logging
import platform
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

code_root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(code_root))

import psutil  # noqa: E402

from core.git import orphan_worktree_cleanup as sweeper  # noqa: E402
from core.git import ticket_workspace  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
born = datetime(2026, 11, 1, tzinfo=timezone.utc)


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


with tempfile.TemporaryDirectory(prefix="usr569-bench-", ignore_cleanup_errors=True) as raw:
    base = Path(raw).resolve()
    bare, local = base / "origin.git", base / "local"
    bare.mkdir()
    local.mkdir()
    git(bare, "init", "--bare", "--quiet", "-b", "main")
    git(local, "init", "--quiet", "-b", "main")
    for key, value in (("user.name", "Bench"), ("user.email", "bench@example.invalid"), ("commit.gpgsign", "false")):
        git(local, "config", key, value)
    (local / "README.md").write_text("base\n", encoding="utf-8")
    git(local, "add", "README.md")
    git(local, "commit", "--quiet", "-m", "chore: initial")
    git(local, "remote", "add", "origin", str(bare))
    git(local, "push", "--quiet", "-u", "origin", "main")
    tickets = [f"USR-{number}" for number in range(900, 920)]
    paths = [ticket_workspace.create_workspace(t, cwd=local, now_fn=lambda: born).path for t in tickets]
    live = len(psutil.pids())
    summary = sweeper.sweep_orphan_worktrees(local, statuses={t: "completed" for t in tickets})
    result = summary.to_dict()
    result.pop("details")
    print("CONTROLLED " + json.dumps({**result, "remaining": sum(p.exists() for p in paths), "live_processes": live}))

print("ENV " + json.dumps({
    "host": platform.node(), "os": platform.platform(), "python": platform.python_version(),
    "psutil": psutil.__version__, "logical_cpus": psutil.cpu_count(),
    "ram_gib": round(psutil.virtual_memory().total / 2**30, 1),
}))

if len(sys.argv) > 2:  # read-only: 20 live probes against the real checkout's candidate set
    target = Path(sys.argv[2]) / ".worktrees" / "usr-569-benchmark-absent"
    started = time.perf_counter()
    with ticket_workspace.collect_probe_stats() as stats:
        unknown = sum(ticket_workspace.probe_worktree_holders(target) is None for _ in range(20))
    print("REAL_CHECKOUT " + json.dumps({**vars(stats), "wall_s": time.perf_counter() - started, "unknown": unknown}))
```
