"""Environment builder for development-agent subprocesses (USR-172).

The agent process receives only what it needs (harness auth, PATH, ...). Deploy, backup, DB and
delivery credentials are removed; the delivery executor keeps its own environment untouched.

Runner-scoped names (USR-582) are granted only to that runner's subprocess. They stay out of
``agent_env_policy.json``. Any other runner drops them, even when the parent environment or the
ticket capabilities list them.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

POLICY_PATH = Path(__file__).resolve().parents[2] / ".factory" / "config" / "agent_env_policy.json"

_FALLBACK: dict = {
    "keep_names": ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "OPENROUTER_API_KEY"],
    "allow_names": ["PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "HOME",
                    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "USERNAME", "COMPUTERNAME", "OS", "LANG", "TERM"],
    "allow_patterns": ["^PROGRAMFILES", "^PROCESSOR_", "^LC_", "^PYTHON(?!STARTUP$)", "^(CLAUDE|ANTHROPIC|CODEX|GROK)_"],
    "deny_names": ["GH_TOKEN", "GITHUB_TOKEN", "DATABASE_URL"],
    "deny_patterns": ["^DOKPLOY", "BACKUP", "^GH_ADMIN", "^POSTGRES", "^TELEGRAM", "^GH_APP_", "^AWS_", "(PASSWORD|PASSWD)$", "_SECRET(_KEY)?$", "SIGNING_KEY", "^SOPS_", "^AGE_"],
}


def load_policy(path: Optional[Path] = None) -> dict:
    """Load the policy; fail closed to the built-in denylist if the file is missing or invalid."""
    try:
        data = json.loads((path or POLICY_PATH).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("deny_patterns"), list):
            return data
    except (OSError, ValueError):
        pass
    return dict(_FALLBACK)


_ALWAYS_DENY = re.compile(r"^(SOPS_|AGE_|GH_APP_)", re.IGNORECASE)

# Env names that belong to one harness subprocess. They are intentionally absent from the global
# policy: ``TOKEN$`` would deny the CSRF token for everyone, and an allow-pattern would leak the
# language-server address to Claude, Codex and Grok (USR-582).
RUNNER_SCOPED_ENV: dict[str, tuple[str, ...]] = {
    "antigravity": ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS"),
}


def _scoped_names(runner: Optional[str]) -> set[str]:
    key = (runner or "").strip().lower()
    return {name.upper() for name in RUNNER_SCOPED_ENV.get(key, ())}


def _foreign_scoped_names(runner: Optional[str]) -> set[str]:
    own = _scoped_names(runner)
    return {name.upper() for names in RUNNER_SCOPED_ENV.values() for name in names} - own


def build_agent_env(
    base: Optional[Mapping[str, str]] = None,
    *,
    capabilities: Iterable[str] = (),
    policy: Optional[Mapping] = None,
    runner: Optional[str] = None,
) -> dict[str, str]:
    """Return the ALLOWLISTED subset of `base` (default os.environ) (USR-343 S6).

    Kept: `keep_names` (harness auth), `allow_names`/`allow_patterns` (OS + non-secret runtime) unless a
    deny rule matches, ticket `capabilities` (explicit, per ticket), and names scoped to `runner`.
    SOPS_/AGE_/GH_APP_ are never passed, not even via capabilities. Names scoped to a different runner
    are dropped even if a ticket capability or the policy would have kept them. Everything else is
    dropped (names logged at debug only).
    """
    pol = policy if policy is not None else load_policy()
    keep = {n.upper() for n in pol.get("keep_names", [])}
    caps = {str(c).upper() for c in capabilities} | _scoped_names(runner)
    foreign = _foreign_scoped_names(runner)
    allow = {n.upper() for n in pol.get("allow_names", [])}
    allow_pat = [re.compile(p, re.IGNORECASE) for p in pol.get("allow_patterns", [])]
    deny = {n.upper() for n in pol.get("deny_names", [])}
    deny_pat = [re.compile(p, re.IGNORECASE) for p in pol.get("deny_patterns", [])]
    src = os.environ if base is None else base
    out: dict[str, str] = {}
    dropped: list[str] = []
    for name, value in src.items():
        upper = name.upper()
        if _ALWAYS_DENY.search(name) or upper in foreign:
            ok = False
        elif upper in keep or upper in caps:
            ok = True
        elif upper in deny or any(p.search(name) for p in deny_pat):
            ok = False
        else:
            ok = upper in allow or any(p.search(name) for p in allow_pat)
        if ok:
            out[name] = value
        else:
            dropped.append(name)
    if dropped:
        logger.debug("agent env dropped %d variable names: %s", len(dropped), sorted(dropped))
    return out
