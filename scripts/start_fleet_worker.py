"""Fleet host inventory probe (USR-286 / USR-277).

Reports capabilities of a host of the three-host DarkFac fleet topology:
- Notebook (Windows, Priority 1, Capacity 1)
- Grokbox (Linux, Priority 2, Capacity 1)
- Desktop (Windows, Priority 3, Capacity 1)

Execution of tickets is done by `run_ticket.py` + the fleet dispatcher (`core/line/fleet_dispatcher.py`);
the old per-host cloud worker daemon (start/drain/stop/rollback) was retired.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from core.infra.host_identity import resolve_host_id_detail  # noqa: E402

_FLEET_CONFIG_PATH = _REPO_ROOT / ".factory" / "config" / "line_fleet.json"

FLEET_HOST_PRIORITIES: dict[str, int] = {
    "notebook": 1,
    "grokbox": 2,
    "desktop": 3,
}


class HostInventory(BaseModel):
    """Static and detected capabilities of a fleet host machine."""

    host_id: str = Field(description="Logical host identifier: grokbox, notebook, desktop")
    hostname: str = Field(description="Host machine network name")
    platform: str = Field(description="OS platform: linux or windows")
    priority: int = Field(ge=1, description="Host priority: 1=Notebook, 2=Grokbox, 3=Desktop")
    max_slots: int = Field(default=1, description="Capacity ceiling: 1 cycle per host")
    database_connected: bool = Field(default=False, description="Postgres control store connectivity")
    database_status: str = Field(default="unknown", description="Postgres probe status: ready, blocked, or error")
    database_diagnostic: Optional[str] = Field(default=None, description="Sanitized diagnostic message")
    projects_accessible: dict[str, bool] = Field(default_factory=dict, description="Project path reachability")
    tooling: dict[str, bool] = Field(default_factory=dict, description="Availability of git, gh, node, python")
    harnesses: dict[str, bool] = Field(default_factory=dict, description="Detected CLI harnesses on PATH")
    tags: list[str] = Field(default_factory=list, description="Host descriptive tags")
    probed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def discover_local_host_id() -> str:
    """Infer logical host_id from environment, hostname, or OS family."""
    return resolve_host_id_detail(
        env_host_id=os.environ.get("DARKFAC_HOST_ID"),
        hostname=platform.node(),
        fleet_compat=True,
        platform_name=sys.platform,
    ).host_id


def probe_host_inventory(
    host_id: Optional[str] = None,
    database_url: Optional[str] = None,
    repo_root: Optional[Path] = None,
) -> HostInventory:
    """Perform a structured probe of the host machine's capabilities and tooling."""
    root = repo_root or _REPO_ROOT
    hid = host_id or discover_local_host_id()
    plat = "linux" if hid == "grokbox" else "windows"
    priority = FLEET_HOST_PRIORITIES.get(hid, 2)

    # 1. Tooling check
    tooling = {
        "git": bool(shutil.which("git")),
        "gh": bool(shutil.which("gh")),
        "node": bool(shutil.which("node")),
        "python": bool(shutil.which("python")),
    }

    # 2. Harnesses check (presence on PATH, unpinned)
    harnesses = {
        "claude": bool(shutil.which("claude")),
        "codex": bool(shutil.which("codex")),
        "grok": bool(shutil.which("grok")),
        "antigravity": bool(shutil.which("antigravity")),
    }

    # 3. Database connectivity
    db_url = database_url or os.environ.get("DARKFAC_HF02_DATABASE_URL")
    db_connected = False
    db_status = "blocked"
    db_diagnostic: Optional[str] = None
    try:
        from core.orchestrator.cloud_db import probe_cloud_database, sanitize_database_url

        probe = probe_cloud_database(db_url)
        db_status = getattr(probe, "status", "error")
        db_connected = (db_status == "ready")
        if not db_connected:
            err_msg = getattr(probe, "error_message", None)
            db_diagnostic = sanitize_database_url(str(err_msg or f"database probe status: {db_status}"))
    except Exception as exc:
        from core.orchestrator.cloud_db import sanitize_database_url

        db_status = "error"
        db_connected = False
        db_diagnostic = sanitize_database_url(str(exc))

    # 4. Project accessibility
    projects_acc: dict[str, bool] = {"darkfac": root.exists()}
    projects_json = root / ".factory" / "projects.json"
    if projects_json.exists():
        try:
            data = json.loads(projects_json.read_text(encoding="utf-8"))
            for p in data.get("projects", []):
                pid = p.get("id")
                path_str = p.get("path")
                if pid and path_str:
                    projects_acc[pid] = Path(path_str).exists()
        except Exception:
            pass

    tags = ["fleet", hid, plat]
    if hid == "desktop":
        tags.append("test_worker")
    elif hid == "grokbox":
        tags.append("remote_linux")

    return HostInventory(
        host_id=hid,
        hostname=platform.node(),
        platform=plat,
        priority=priority,
        max_slots=1,
        database_connected=db_connected,
        database_status=db_status,
        database_diagnostic=db_diagnostic,
        projects_accessible=projects_acc,
        tooling=tooling,
        harnesses=harnesses,
        tags=tags,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="DarkFac Fleet Host Probe CLI (USR-286)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_probe = subparsers.add_parser("probe", help="Probe host inventory and tooling")
    p_probe.add_argument("--host", choices=["grokbox", "notebook", "desktop"], default=None)
    p_probe.add_argument("--json", action="store_true", help="Output JSON format")

    args = parser.parse_args()

    if args.command == "probe":
        inv = probe_host_inventory(args.host)
        if args.json:
            print(inv.model_dump_json(indent=2))
        else:
            print(f"Host ID             : {inv.host_id}")
            print(f"Platform            : {inv.platform} ({inv.hostname})")
            print(f"Priority / MaxSlots : {inv.priority} / {inv.max_slots}")
            print(f"Database Connected  : {inv.database_connected}")
            print(f"Tooling (git/gh/py) : {inv.tooling}")
            print(f"Harnesses Detected  : {inv.harnesses}")
            print(f"Projects Reachable  : {inv.projects_accessible}")


if __name__ == "__main__":
    main()
