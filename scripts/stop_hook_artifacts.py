"""Hook Stop do Claude Code: bloqueia sessao que alterou codigo sem learning pack (USR-401).

Le o JSON do hook no stdin. Se o diff contra origin/main toca codigo e a branch
ou o ultimo commit cita USR-NNN, exige `.factory/learning_packs/<USR-NNN>.md|.json`
(gerado por `python -m core.learning_pack.delivery --ticket USR-NNN --out .factory/learning_packs`).
Saida 2 + motivo em stderr bloqueia; qualquer falha inesperada libera (exit 0).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

# Como script, sys.path[0] e scripts/: sem a raiz o `core` nao e importavel.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def missing_artifact(cwd: Path) -> str | None:
    """Retorna o motivo do bloqueio ou None se a sessao pode encerrar (USR-431)."""
    # The shared guard treats unreadable Git output as an empty diff. This CLI
    # must surface that as an unexpected hook failure so the fail-open warning
    # is visible, instead of silently treating a non-repository as clean.
    subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, timeout=20, check=True
    )
    from core.ops.turn_guard import check_learning_pack

    return check_learning_pack(cwd)


def main() -> int:
    try:
        data = json.loads(sys.stdin.read() or "{}")
        if data.get("stop_hook_active") or data.get("permission_mode") in ("plan", "read_only", "read"):
            return 0
        reason = missing_artifact(Path(data.get("cwd") or "."))
    except Exception as exc:  # noqa: BLE001 - o hook nunca pode travar o owner
        print(f"stop_hook_artifacts: ignorado por falha inesperada: {exc}", file=sys.stderr)
        return 0
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
