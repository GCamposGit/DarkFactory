"""Daily snapshot of the control-store queue into the git-tracked ledgers (USR-343 S4b).

The control store is the source of truth for tickets and owner actions. Once a day this script
writes ``.factory/demands/demands.json`` and ``.factory/owner_actions/owner_actions.json`` from it in
ONE commit pushed to ``main`` with the GitHub App token (``core.git.app_token``). When the ``main``
ruleset rejects the push, the commit goes to ``chore/queue-snapshot-<date>`` with a squash auto-merge PR
(REST/GraphQL API, no ``gh`` needed). It works in a throwaway detached worktree of ``origin/main`` so
the caller's checkout is never touched. Long-lived hosts call ``core.demands.snapshot_task.tick``.

Idempotent: a marker in the state root skips the rest of the day; an unchanged ledger creates no commit.

    python C:\\dev\\DarkFac\\scripts\\snapshot_queue.py [--force]
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

logger = logging.getLogger("darkfac.snapshot_queue")

DEMANDS_RELATIVE = ".factory/demands/demands.json"
OWNER_ACTIONS_RELATIVE = ".factory/owner_actions/owner_actions.json"
COMMIT_TITLE = "chore(ledger): snapshot diario da fila do control store [USR-343]"
MARKER_NAME = "queue_snapshot.json"
PR_BRANCH_PREFIX = "chore/queue-snapshot-"
API_ROOT = "https://api.github.com"
# Push stderr of a branch rule rejection (a non-fast-forward is NOT one and stays an error).
_PROTECTION_MARKERS = ("gh013", "protected branch", "required status check")
_AUTO_MERGE_MUTATION = (
    "mutation($id: ID!) { enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH}) "
    "{ clientMutationId } }"
)


@dataclass
class SnapshotResult:
    ok: bool
    action: str  # skipped | no_changes | pushed | pr_opened | error
    message: str = ""
    commit: Optional[str] = None
    pr_url: Optional[str] = None
    stale_since: Optional[str] = None  # date of an earlier snapshot PR that never merged


def _git(args: list[str], cwd: Path, *, token: str | None = None) -> subprocess.CompletedProcess[str]:
    prefix: list[str] = []
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        prefix = ["-c", f"http.extraheader=AUTHORIZATION: basic {basic}"]
    return subprocess.run(
        ["git", *prefix, *args], cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # host roda sem console
    )


def _redact(text: str, token: str | None) -> str:
    return text.replace(token, "***") if token else text


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _ledger_rows(text: str) -> list[dict[str, Any]]:
    """Rows of a ledger file (a list, or ``{"actions": [...]}``); unreadable text yields no rows."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    rows = data.get("actions", []) if isinstance(data, dict) else data
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _shrunk_ledgers(wt: Path, content: dict[str, str]) -> list[str]:
    """Ledgers whose id count would drop or lose existing IDs versus origin/main (USR-419, USR-434)."""
    violations: list[str] = []
    for rel, text in content.items():
        if rel == OWNER_ACTIONS_RELATIVE:
            continue  # OA exports reflect the database, including removed rows.
        before_rows = _ledger_rows(_read_text(wt / rel))
        after_rows = _ledger_rows(text)
        before_ids = {str(r.get("id")) for r in before_rows if isinstance(r, dict) and "id" in r}
        after_ids = {str(r.get("id")) for r in after_rows if isinstance(r, dict) and "id" in r}
        missing_ids = before_ids - after_ids
        if missing_ids:
            violations.append(f"{rel}: lost IDs ({', '.join(sorted(missing_ids)[:5])})")
        elif len(after_rows) < len(before_rows):
            violations.append(f"{rel}: {len(before_rows)} -> {len(after_rows)}")
    return violations


def distinguish_duplicate_titles(tickets: list[dict[str, Any]]) -> None:
    """Make every exported title unique: the snapshot pushes to main without CI, so it must not turn it red.

    A live ticket keeps its title over a cancelled one; among equals the lowest id keeps it.
    """
    used: set[str] = set()
    for ticket in sorted(tickets, key=lambda t: (t["status"] in {"cancelled", "canceled"}, t["id"])):
        title = ticket["title"]
        if title in used:
            label = "cancelado " if ticket["status"] in {"cancelled", "canceled"} else ""
            suffix = f" [{label}{ticket['id']}]"
            ticket["title"] = title[:200 - len(suffix)].rstrip() + suffix
        used.add(ticket["title"])


def render_ledgers(worktree: Path | None = None) -> dict[str, str]:
    """File contents (relative path -> text) rendered from the control store plus the current files.

    With ``worktree`` the demands file is read from that throwaway checkout, so the store never
    creates or rewrites ``demands.json`` in the caller's (shared) checkout (USR-414).
    """
    from core.demands import queue_store
    from core.demands.store import DemandsStore
    from core.owner_actions.store import SCHEMA_VERSION, OwnerActionStore

    if worktree is None:
        stored = DemandsStore().list_tickets()
    else:
        stored = queue_store.merge_tickets(
            DemandsStore(worktree / DEMANDS_RELATIVE).list_tickets(), queue_store.list_queue_tickets()
        )
    tickets = [json.loads(t.model_dump_json()) for t in sorted(stored, key=lambda t: t.id)]
    distinguish_duplicate_titles(tickets)

    actions = sorted(
        (a.to_record() for a in OwnerActionStore(control=True).list_actions()),
        key=lambda action: str(action["id"]),
    )
    return {
        DEMANDS_RELATIVE: json.dumps(tickets, indent=2, ensure_ascii=False) + "\n",
        OWNER_ACTIONS_RELATIVE: json.dumps(
            {"schema_version": SCHEMA_VERSION, "actions": actions}, indent=2, ensure_ascii=False
        ) + "\n",
    }


def _marker_path() -> Path:
    from core.paths import state_root

    return state_root() / MARKER_NAME


def already_done_today(today: str) -> bool:
    try:
        return json.loads(_marker_path().read_text(encoding="utf-8")).get("date") == today
    except (OSError, ValueError):
        return False


def _repo_slug(wt: Path) -> str:
    url = _git(["remote", "get-url", "origin"], wt).stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if not match:
        raise RuntimeError("origin nao e um repositorio do GitHub")
    return match.group(1)


def _api(http: httpx.Client, token: str, method: str, path: str, **kwargs: Any) -> Any:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "darkfac-factory",
    }
    response = http.request(method, f"{API_ROOT}{path}", headers=headers, **kwargs)
    if response.status_code >= 400:
        raise RuntimeError(f"GitHub {method} {path} -> {response.status_code}: {response.text[:300]}")
    return response.json()


def _publish_pr(wt: Path, token: str, day: str, sha: str, http: httpx.Client) -> SnapshotResult:
    """Publish the snapshot commit as the single open snapshot PR, with squash auto-merge."""
    slug = _repo_slug(wt)
    open_prs = _api(http, token, "GET", f"/repos/{slug}/pulls", params={"state": "open", "base": "main", "per_page": 100})
    pr = next((p for p in open_prs if str(p["head"]["ref"]).startswith(PR_BRANCH_PREFIX)), None)
    branch = str(pr["head"]["ref"]) if pr else f"{PR_BRANCH_PREFIX}{day}"
    # The commit sits on today's origin/main, so forcing the bot-owned branch also refreshes a stale PR.
    push = _git(["push", "--force", "origin", f"HEAD:refs/heads/{branch}"], wt, token=token)
    if push.returncode != 0:
        return SnapshotResult(False, "error", _redact(f"push da branch {branch} falhou: {push.stderr.strip()}", token))
    if pr is None:
        pr = _api(http, token, "POST", f"/repos/{slug}/pulls", json={
            "title": COMMIT_TITLE, "head": branch, "base": "main",
            "body": "Export diario do control store.\n\nDarkFac-Autonomy: zero-human-touch",
        })
    url = str(pr["html_url"])
    reply = _api(http, token, "POST", "/graphql", json={"query": _AUTO_MERGE_MUTATION, "variables": {"id": pr["node_id"]}})
    errors = "; ".join(str(e.get("message")) for e in reply.get("errors") or [])
    if "clean status" in errors.lower():  # nothing left to wait for: GitHub refuses auto-merge, so merge now
        _api(http, token, "PUT", f"/repos/{slug}/pulls/{pr['number']}/merge", json={"merge_method": "squash"})
    elif errors:
        message = f"PR aberto sem auto-merge ({errors}). Confira 'Allow auto-merge' nas configuracoes do repositorio."
        return SnapshotResult(False, "error", _redact(message, token), commit=sha, pr_url=url)
    since = branch.removeprefix(PR_BRANCH_PREFIX)
    return SnapshotResult(
        True, "pr_opened", f"main protegido; PR com auto-merge: {url}", commit=sha, pr_url=url,
        stale_since=since if since < day else None,
    )


def run_snapshot(
    repo_root: Path = REPO_ROOT,
    *,
    files: dict[str, str] | None = None,
    token: str | None = None,
    force: bool = False,
    today: str | None = None,
    use_marker: bool = True,
    http: httpx.Client | None = None,
) -> SnapshotResult:
    """Write ``files`` (default: rendered from the store) as ONE commit on ``origin/main``. Never raises."""
    day = today or datetime.now(UTC).strftime("%Y-%m-%d")
    if use_marker and not force and already_done_today(day):
        return SnapshotResult(True, "skipped", f"snapshot de {day} ja feito")
    work = Path(tempfile.mkdtemp(prefix="darkfac-snapshot-"))
    attached = False
    try:
        if token is None:
            from core.git import app_token

            token = app_token.get_app_token()
        fetch = _git(["fetch", "origin", "+refs/heads/main:refs/remotes/origin/main"], repo_root, token=token)
        if fetch.returncode != 0:
            return SnapshotResult(False, "error", _redact(f"fetch falhou: {fetch.stderr.strip()}", token))
        add = _git(["worktree", "add", "--detach", str(work / "wt"), "origin/main"], repo_root)
        if add.returncode != 0:
            return SnapshotResult(False, "error", f"worktree falhou: {add.stderr.strip()}")
        attached = True
        wt = work / "wt"
        content = files if files is not None else render_ledgers(wt)
        shrunk = _shrunk_ledgers(wt, content)
        if shrunk:
            return SnapshotResult(False, "error", "snapshot abortado: ledger perderia ids (" + "; ".join(shrunk) + ")")
        for rel, text in content.items():
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")
        _git(["add", "--", *content], wt)
        if not _git(["status", "--porcelain"], wt).stdout.strip():
            _write_marker(day)
            return SnapshotResult(True, "no_changes", "ledgers ja iguais ao control store")
        commit = _git(
            ["-c", "user.name=DarkFac", "-c", "user.email=darkfac@users.noreply.github.com",
             "commit", "-m", COMMIT_TITLE],
            wt,
        )
        if commit.returncode != 0:
            return SnapshotResult(False, "error", f"commit falhou: {commit.stderr.strip()}")
        sha = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        push = _git(["push", "origin", "HEAD:main"], wt, token=token)
        if push.returncode == 0:
            result = SnapshotResult(True, "pushed", "snapshot publicado em main", commit=sha)
        elif token and any(marker in push.stderr.lower() for marker in _PROTECTION_MARKERS):
            client = http or httpx.Client(timeout=30.0)
            try:
                result = _publish_pr(wt, token, day, sha, client)
            finally:
                if http is None:
                    client.close()
        else:
            return SnapshotResult(False, "error", _redact(f"push falhou: {push.stderr.strip()}", token))
        if result.ok:
            _write_marker(day)
        return result
    except Exception as exc:  # noqa: BLE001 - runs inside a long-lived loop
        return SnapshotResult(False, "error", _redact(f"{exc.__class__.__name__}: {exc}", token))
    finally:
        if attached:
            _git(["worktree", "remove", "--force", str(work / "wt")], repo_root)
        shutil.rmtree(work, ignore_errors=True)


def _write_marker(day: str) -> None:
    try:
        path = _marker_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"date": day}), encoding="utf-8")
    except OSError as exc:
        logger.warning("snapshot marker not written: %s", exc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="ignore the once-per-day marker")
    args = parser.parse_args(argv)
    result = run_snapshot(force=args.force)
    print(f"{result.action}: {result.message}")  # noqa: T201
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
