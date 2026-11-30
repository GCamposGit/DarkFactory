"""Trava de instancia unica do despachante da frota, uma por host (USR-587).

E um lock de SO (``msvcrt.locking`` no Windows, ``fcntl.flock`` no POSIX) num arquivo fora de
qualquer checkout: o sistema operacional o solta quando o processo morre, entao nao existe trava
velha para limpar. O arquivo ``.json`` ao lado so informa o PID de quem segura, para o log.

``DARKFAC_DISPATCHER_LOCK_PATH`` troca o caminho (testes e hosts sem acesso ao padrao).
``DARKFAC_DISPATCHER_LOCK_HANDOFF`` e gravada pelo despachante que se substitui por ``exec``: o
sucessor espera o antecessor soltar a trava em vez de desistir na primeira recusa. No Windows o
``exec`` cria outro processo, que pode subir antes de o antigo terminar de sair.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any

from core.harness.suite_lock import _try_lock_file, _unlock_file

LOCK_PATH_ENV = "DARKFAC_DISPATCHER_LOCK_PATH"
HANDOFF_ENV = "DARKFAC_DISPATCHER_LOCK_HANDOFF"
HANDOFF_TIMEOUT_SEC = 60.0
_POLL_SEC = 0.2


def default_lock_path() -> Path:
    """Caminho unico no host, igual para qualquer checkout, raiz de estado ou conta."""
    configured = os.environ.get(LOCK_PATH_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        base = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
        return Path(base) / "DarkFac" / "fleet" / "dispatcher.lock"
    return Path("/tmp/darkfac-fleet-dispatcher.lock")


class InstanceLock:
    """Trava exclusiva mantida pela vida do processo."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_lock_path()
        self._handle: Any = None

    @property
    def _owner_path(self) -> Path:
        return self.path.with_suffix(".json")

    def acquire(self, wait_sec: float = 0.0) -> bool:
        """True com a trava obtida; False se outra instancia a segura apos ``wait_sec``.

        Falta de acesso ao arquivo levanta (``OSError`` ou ``SuiteLockUnwritable``): sem trava
        nao ha como provar que a instancia e unica.
        """
        if self._handle is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + wait_sec
        while True:
            self._handle = _try_lock_file(self.path)
            if self._handle is not None:
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_SEC)
        # Diagnostico apenas: a exclusao ja vale mesmo se esta escrita falhar.
        with contextlib.suppress(OSError):
            self._owner_path.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        return True

    def owner_pid(self) -> int | None:
        try:
            return int(json.loads(self._owner_path.read_text(encoding="utf-8"))["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            _unlock_file(handle)
