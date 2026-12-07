#!/usr/bin/env python3
"""Dokploy redeploy CLI for DarkFac ("Deploy pos-merge").

Owner decision: after any DarkFac change lands on `main`, every harness
(Claude Code, Codex, Grok, Antigravity) redeploys every compose/application
service of the `darkfac-core` project on Dokploy (https://dokploy.ggcampos.com)
and waits for the result. This script is the single implementation of that
step; see AGENTS.md ("Deploy pos-merge") and
docs/HARNESS_INTEROP.md for the cross-harness contract, and
docs/runbooks/dokploy_redeploy.md for how the Owner provisions the API token.

Design notes:
- stdlib only (urllib), so it runs on a bare Python 3.12+ install with no
  extra dependencies, on both Windows and Linux.
- Domain logic (response-shape normalization, service selection, wait-loop
  decisions) is implemented as pure functions with no I/O, kept separate
  from the HTTP transport and the CLI wiring, so it is unit-testable without
  a live Dokploy instance -- see tests/test_dokploy_redeploy.py, which
  injects a fake transport (following the convention already used by
  core/orchestrator/deployment_adapter.py's DokployDeploymentAdapter).
- Credentials are read from DOKPLOY_API_URL / DOKPLOY_API_KEY in the
  environment, falling back on Windows to the User registry hive
  (HKEY_CURRENT_USER\\Environment) -- the same fallback convention used by
  core/execution/providers.py for OPENROUTER_API_KEY, needed because a
  long-lived shell/IDE process started before the Owner set the variable
  does not see it in os.environ. The key is never printed, logged, or
  echoed back in an exception message; HTTP error bodies are sanitized
  before being surfaced.
- Discovery responses (project.all, compose.one, application.one) contain
  service environment variables and other secrets. Only specific,
  allow-listed fields (name, id, status, deployment title/status/createdAt)
  are ever extracted and printed -- the raw payloads are never dumped.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import os
import sys
import subprocess
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("dokploy_redeploy")

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.git.safe_show import safe_show
from core.orchestrator.bluegreen import COLOR_PREFIX, BlueGreenError, has_serving_replica, is_bluegreen, run_bluegreen_via_dokploy
from core.orchestrator.bluegreen import parse_state as parse_bluegreen_state
from core.infra import deploy_classifier
from core.orchestrator.compose_render import (
    HUB_COMPOSE_PATH,
    SHA_PATTERN,
    IMAGE_SOURCE_GHCR,
    ComposeRenderError,
    GhcrImageUnavailableError,
    ghcr_image_ref,
    render_darkhub_compose as _shared_render_darkhub_compose,
    resolve_hub_image_source,
    wait_for_ghcr_image as _shared_wait_for_ghcr_image,
    _ghcr_manifest_status as _default_ghcr_probe,
)

DEFAULT_PROJECT = "darkfac-core"
DEFAULT_ENVIRONMENT = "production"
DEFAULT_TIMEOUT_SECONDS = 900.0
DEFAULT_POLL_INTERVAL_SECONDS = 5.0
DARKHUB_HEALTH_URL = "https://darkhub.ggcampos.com/health"
# `disk=true` makes DarkHub report the HOST disk (disk_percent/disk_free_gb/disk_total_gb). Without it the
# post-deploy disk alert of USR-122 never saw a value and never fired.
DARKHUB_HEALTH_DISK_URL = DARKHUB_HEALTH_URL + "?disk=true"

# Hard allowlist: this tool may only ever act on these Dokploy projects,
# regardless of --project. Claude Code's own permission config allows
# `python scripts/dokploy_redeploy.py *` with any arguments (it is a routine
# post-merge step -- see docs/HARNESS_INTEROP.md), so `--project` is not
# gated by a human approval prompt the way an arbitrary new command would
# be. Without this check, `--project "My First Project"` (or any other
# unrelated Dokploy project) could be redeployed by mistake or by a
# malicious/careless argument, with no confirmation step in between. Case-
# sensitive exact match only; extend this set deliberately if the Owner
# adds another project this tool should be allowed to touch.
ALLOWED_PROJECTS = frozenset({"darkfac-core"})

# Only these services have Dokploy deploy titles comparable with the deploy candidate.
# Darkhub's raw compose instead proves its commit through /health.
CODE_BEARING_SERVICES = frozenset({"darkfac-cloud"})
RUNTIME_REQUIRED_CLOUD_SERVICES = frozenset({"darkfac-backup-cron"})
# Required services that declare no Docker healthcheck: running on the exact image is the proof
# (health "unknown"); an explicit unhealthy/starting still fails closed.
CLOUD_SERVICES_WITHOUT_HEALTHCHECK = frozenset({"darkfac-backup-cron"})

# USR-369: n8n was removed from the lean VPS stack. Dokploy may still list a leftover n8n
# compose in the project; an "all services" redeploy must never bring it back. Restore
# steps live in docs/manual/frota.md; an explicit --only still reaches it.
EXCLUDED_FROM_DEFAULT = frozenset({"n8n", "darkfac-n8n", "n8n-postgres"})

# USR-369: images come from GHCR (built in CI), so the VPS builds nothing. If a build ever
# runs (opt-in DARKHUB_IMAGE_SOURCE=build), it is one at a time: triggers are sequential
# and this script must not introduce thread/process pools.
MAX_CONCURRENT_BUILDS = 1

TERMINAL_SUCCESS_STATUSES = {"done"}
TERMINAL_FAILURE_STATUSES = {"error", "failed"}

EXIT_OK = 0
EXIT_DEPLOY_FAILED = 1
EXIT_USAGE_ERROR = 2
EXIT_NODE_DIRTY = 3

# A transport takes (method, path, json_body) and returns the parsed JSON
# response (a dict or a list, depending on the endpoint). Production code
# builds one via make_urllib_transport(); tests inject a fake.
Transport = Callable[[str, str, Optional[Dict[str, Any]]], Any]


class DokployUsageError(Exception):
    """Usage, credential, or discovery error -> process exit code 2."""


def check_project_allowed(project: str) -> None:
    """Hard guard: raises DokployUsageError unless `project` is in
    ALLOWED_PROJECTS (exact, case-sensitive match). Called both in `main()`
    right after argument parsing -- before credentials are even resolved or
    any transport is built, so a disallowed --project never reaches the
    network -- and again in `_resolve_services()` as defense in depth for
    any other caller of the discovery/selection functions."""
    if project not in ALLOWED_PROJECTS:
        raise DokployUsageError(
            f"Refusing --project {project!r}: only {', '.join(sorted(ALLOWED_PROJECTS))} may be "
            "deployed by this tool. Ask the Owner to extend ALLOWED_PROJECTS in "
            "scripts/dokploy_redeploy.py if this is intentional."
        )


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def _read_windows_user_env(name: str) -> Optional[str]:
    """Best-effort read of a Windows *User* environment variable via the
    registry. Only used as a fallback when a variable is absent from
    ``os.environ`` (e.g. a shell/IDE process started before the Owner set
    it). Returns ``None`` on any failure, including on non-Windows
    platforms, so callers never need a platform check of their own."""
    if sys.platform != "win32":
        return None
    try:
        import winreg  # win32-only; imported lazily so the module still
        # imports cleanly on Linux/macOS.

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value)
    except Exception:
        return None


def resolve_credentials(
    env: Dict[str, str],
    registry_reader: Callable[[str], Optional[str]] = _read_windows_user_env,
) -> Tuple[str, str]:
    """Resolves (api_url, api_key) from `env`, falling back to
    `registry_reader` for whichever is missing. Raises DokployUsageError
    (naming only the variables, never a value) if either is still missing
    after the fallback."""
    api_url = (env.get("DOKPLOY_API_URL") or "").strip()
    if not api_url:
        api_url = (registry_reader("DOKPLOY_API_URL") or "").strip()
    api_key = (env.get("DOKPLOY_API_KEY") or "").strip()
    if not api_key:
        api_key = (registry_reader("DOKPLOY_API_KEY") or "").strip()

    missing = [name for name, value in (("DOKPLOY_API_URL", api_url), ("DOKPLOY_API_KEY", api_key)) if not value]
    if missing:
        raise DokployUsageError(
            "Missing Dokploy credentials: "
            + ", ".join(missing)
            + ". Set them as environment variables (Windows: User scope is also read "
            "automatically via the registry). See docs/runbooks/dokploy_redeploy.md."
        )
    return api_url.rstrip("/"), api_key


def _sanitize(text: str, *secrets: str) -> str:
    """Replaces every occurrence of any non-empty `secrets` value in `text`.
    Used on anything derived from an HTTP response or exception before it is
    printed or re-raised, so a credential can never leak through an error
    message even if a proxy or the API echoes a header back."""
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out


# ---------------------------------------------------------------------------
# Domain model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Service:
    """A single Dokploy compose or application service, scoped to one
    project/environment."""

    name: str
    kind: str  # "compose" | "application"
    service_id: str
    status: Optional[str] = None


@dataclass(frozen=True)
class Deployment:
    """One entry of a service's deployment history (allow-listed fields
    only -- never the full provider payload)."""

    deployment_id: str
    status: str
    title: str
    created_at: Optional[datetime]
    error_message: Optional[str] = None
    description: Optional[str] = None


class WaitOutcome:
    """String constants for the per-tick wait-loop decision."""

    CONTINUE = "continue"
    DONE = "done"
    ERROR = "error"
    TIMEOUT = "timeout"


@dataclass
class ServiceWaitResult:
    service: Service
    outcome: str
    deployment: Optional[Deployment]
    elapsed_seconds: float


def _parse_iso8601(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Pure domain functions: response-shape normalization
# ---------------------------------------------------------------------------


def _extract_services(container: Dict[str, Any]) -> List[Service]:
    services: List[Service] = []
    for compose in container.get("compose") or []:
        name = str(compose.get("name") or "")
        service_id = str(compose.get("composeId") or "")
        if name and service_id:
            services.append(
                Service(name=name, kind="compose", service_id=service_id, status=compose.get("composeStatus"))
            )
    for app in container.get("applications") or []:
        name = str(app.get("name") or "")
        service_id = str(app.get("applicationId") or "")
        if name and service_id:
            services.append(
                Service(name=name, kind="application", service_id=service_id, status=app.get("applicationStatus"))
            )
    return services


def normalize_project_services(
    projects: List[Dict[str, Any]],
    project: str,
    environment: str,
) -> List[Service]:
    """Extracts compose+application services for `project`/`environment`
    from a GET /api/project.all response.

    Handles both response shapes:
    - Current: each project has `environments: [{name, compose, applications,
      ...}, ...]`.
    - Older: `compose`/`applications` sit directly on the project (no
      `environments` list) -- these are only honored for the default
      ("production") environment, since the older shape has no explicit
      per-environment name to match against.

    Hard guard: only the project whose `name` equals `project` is ever
    inspected, and only its environment whose `name` equals `environment`.
    A same-named service (e.g. an unrelated project's own "n8n" compose) in
    a *different* project is structurally excluded -- it is never reached by
    this function regardless of `--only`.
    """
    for proj in projects:
        if str(proj.get("name") or "") != project:
            continue
        environments = proj.get("environments")
        if isinstance(environments, list) and environments:
            services: List[Service] = []
            for env in environments:
                if str(env.get("name") or "") != environment:
                    continue
                services.extend(_extract_services(env))
            return services
        # Older shape: no environments list at all.
        if environment != DEFAULT_ENVIRONMENT:
            return []
        return _extract_services(proj)
    return []


def select_services(services: Sequence[Service], only: Optional[Sequence[str]]) -> List[Service]:
    """Returns the subset of `services` matching `only` (case-insensitive
    name match, order follows `only`), or all of `services` when `only` is
    falsy. Raises DokployUsageError listing valid names if any requested
    name does not match."""
    if not only:
        return [svc for svc in services if svc.name.lower() not in EXCLUDED_FROM_DEFAULT]

    by_lower: Dict[str, Service] = {svc.name.lower(): svc for svc in services}
    selected: List[Service] = []
    unknown: List[str] = []
    seen: set[str] = set()
    for raw_name in only:
        name = raw_name.strip()
        if not name:
            continue
        svc = by_lower.get(name.lower())
        if svc is None:
            unknown.append(name)
        elif svc.name not in seen:
            selected.append(svc)
            seen.add(svc.name)

    if unknown:
        valid = ", ".join(sorted(svc.name for svc in services)) or "(none)"
        raise DokployUsageError(
            f"Unknown --only service name(s): {', '.join(unknown)}. Valid names: {valid}"
        )
    return selected


def latest_deployment(payload: Dict[str, Any]) -> Optional[Deployment]:
    """Extracts the most recent Deployment from a compose.one/application.one
    payload's `deployments` list. Only allow-listed fields are read -- the
    rest of `payload` (which includes service env vars/secrets) is never
    touched here."""
    raw_deployments = payload.get("deployments") or []
    parsed = [
        Deployment(
            deployment_id=str(item.get("deploymentId") or ""),
            status=str(item.get("status") or ""),
            title=str(item.get("title") or ""),
            created_at=_parse_iso8601(item.get("createdAt")),
            error_message=str(item.get("errorMessage") or item.get("error") or "") or None,
            description=str(item.get("description") or "") or None,
        )
        for item in raw_deployments
    ]
    if not parsed:
        return None
    with_timestamp = [d for d in parsed if d.created_at is not None]
    if with_timestamp:
        return max(with_timestamp, key=lambda d: d.created_at)
    # No parseable timestamps: fall back to list order (providers return it
    # oldest-first), so the just-triggered deployment is still found.
    return parsed[-1]


def _container_service_name(container: Dict[str, Any]) -> Optional[str]:
    """Extracts the allow-listed cloud component name from a Dokploy Docker row."""
    labels = container.get("Labels") or container.get("labels") or {}
    if isinstance(labels, dict):
        labelled = str(labels.get("com.docker.compose.service") or "").strip()
        if labelled in RUNTIME_REQUIRED_CLOUD_SERVICES:
            return labelled
    names = container.get("Names") or container.get("names") or []
    if isinstance(names, str):
        names = [names]
    candidates = (
        [container.get("Name"), container.get("name"), *names]
        if isinstance(names, list)
        else [container.get("Name"), container.get("name")]
    )
    for candidate in candidates:
        name = str(candidate or "").strip().strip("/").lower()
        for service_name in RUNTIME_REQUIRED_CLOUD_SERVICES:
            if (
                name == service_name
                or name.startswith(service_name + "-")
                or name.endswith("-" + service_name)
                or f"-{service_name}-" in f"-{name}-"
            ):
                return service_name
    return None


def verify_cloud_runtime_containers(payload: Any, image_sha: str) -> Tuple[bool, List[Dict[str, str]], str]:
    """Verifies the live required cloud containers (backup-cron) run the exact candidate image and are healthy.

    Dokploy's docker.getContainers returns Docker container rows; no deployment title is used as
    runtime evidence. Unknown or incomplete API shapes fail closed.
    """
    rows = payload.get("containers") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return False, [], "docker.getContainers returned an unexpected response"
    expected_image = f"ghcr.io/{CLOUD_IMAGE_REPOSITORY}:{image_sha}"
    found: Dict[str, List[Dict[str, str]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        service_name = _container_service_name(row)
        if service_name is None:
            continue
        image = str(row.get("Image") or row.get("image") or "").strip()
        state_data = row.get("State") or row.get("state") or ""
        health_data = row.get("Health") or row.get("health") or ""
        if isinstance(state_data, dict):
            health_data = health_data or state_data.get("Health") or state_data.get("health") or ""
            state_data = state_data.get("Status") or state_data.get("status") or ""
        state = str(state_data).strip().lower()
        status_text = str(row.get("Status") or row.get("status") or "").strip().lower()
        if isinstance(health_data, dict):
            health_data = health_data.get("Status") or health_data.get("status") or ""
        health = str(health_data).strip().lower()
        if not health:
            if "(unhealthy)" in status_text:
                health = "unhealthy"
            elif "(health: starting)" in status_text:
                health = "starting"
        if health != "healthy" and "(healthy)" in status_text and "(unhealthy)" not in status_text:
            health = "healthy"
        running = state == "running" or status_text.startswith("up ")
        if not running:
            continue
        container_name = str(row.get("Name") or row.get("name") or "").strip().strip("/")
        raw_names = row.get("Names") or row.get("names") or []
        if not container_name and isinstance(raw_names, list) and raw_names:
            container_name = str(raw_names[0]).strip().strip("/")
        found.setdefault(service_name, []).append({
            "image": image,
            "state": "running" if running else (state or status_text or "unknown"),
            "health": health or "unknown",
            "container": container_name or service_name,
        })
    evidence: List[Dict[str, str]] = []
    for service_name in sorted(RUNTIME_REQUIRED_CLOUD_SERVICES):
        service_rows = found.get(service_name, [])
        if not service_rows:
            evidence.append({"service": service_name, "image": "missing", "state": "missing", "health": "unknown"})
            continue
        evidence.extend({"service": service_name, **row} for row in service_rows)
    def _healthy(row: Dict[str, str]) -> bool:
        if row["health"] == "healthy":
            return True
        return row["health"] == "unknown" and row.get("service") in CLOUD_SERVICES_WITHOUT_HEALTHCHECK and row["image"] != "missing"

    valid = all(
        row["image"] == expected_image and row["state"] == "running" and _healthy(row)
        for row in evidence
    )
    reason = "verified" if valid else f"expected running containers (healthy when they declare a healthcheck) on {expected_image}"
    return valid, evidence, reason


def _missing_cloud_runtime_evidence() -> List[Dict[str, str]]:
    """Return safe per-service diagnostics when the runtime API gives no usable proof."""
    return [
        {"service": service_name, "image": "missing", "state": "missing", "health": "unknown"}
        for service_name in sorted(RUNTIME_REQUIRED_CLOUD_SERVICES)
    ]


def detect_disk_space_failure(deployment: Optional[Deployment]) -> Optional[str]:
    """Inspects deployment error fields for VPS disk space exhaustion signatures (USR-122)."""
    if not deployment:
        return None
    from core.infra.vps_cleanup import is_disk_space_failure

    for text in (deployment.error_message, deployment.description, deployment.title):
        match = is_disk_space_failure(text)
        if match:
            return text
    return None


def clean_dokploy_build_cache_and_images(transport: Transport) -> Dict[str, Any]:
    """Executes safe Docker build cache and unused image pruning via Dokploy API (USR-122)."""
    from core.infra.vps_cleanup import clean_vps_docker_cache

    return clean_vps_docker_cache("", "", transport=transport)


def fetch_vps_disk_usage(health: Optional[Callable[[], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Host disk usage as reported by DarkHub `/health?disk=true`; zeros when unavailable."""
    try:
        data = (health or (lambda: fetch_darkhub_health(DARKHUB_HEALTH_DISK_URL)))()
        total = float(data.get("disk_total_gb") or 0.0)
        free = float(data.get("disk_free_gb") or 0.0)
        pct = float(data.get("disk_percent") or 0.0)
        return {"total_gb": total, "used_gb": round(max(total - free, 0.0), 2), "free_gb": free, "disk_percent": pct}
    except Exception:
        return {"total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "disk_percent": 0.0}


def default_disk_hygiene_runner(
    transport: Transport,
    stage: str,
    *,
    health: Optional[Callable[[], Dict[str, Any]]] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Pre/post-deploy safe prune (core.infra.vps_cleanup.clean_vps_if_needed); never raises.

    pre-deploy: only when host free space < DARKFAC_VPS_MIN_FREE_GB (default 8 GB).
    post-deploy: unused images always, build cache only when space is short.
    on-disk-failure: everything, because a build just died of ENOSPC.
    """
    from core.infra.vps_cleanup import clean_vps_if_needed, min_free_gb_from_env

    return clean_vps_if_needed(
        transport=transport,
        disk_probe=lambda: fetch_vps_disk_usage(health),
        min_free_gb=min_free_gb_from_env(),
        force_images=force or stage == "post-deploy",
        force_builder=force,
        stage=stage,
    )


def evaluate_wait_state(
    baseline: Optional[Deployment],
    current: Optional[Deployment],
    elapsed_seconds: float,
    timeout_seconds: float,
) -> Tuple[str, Optional[Deployment]]:
    """Pure decision for a single wait-loop tick.

    A `current` deployment counts as "new" (the one just triggered) when
    there was no baseline, or its id differs from the baseline's, or its
    timestamp is strictly newer. Terminal states (`done`/`error`) on the new
    deployment end the loop immediately; otherwise the loop continues until
    `elapsed_seconds` reaches `timeout_seconds`.
    """
    is_new = current is not None and (
        baseline is None
        or current.deployment_id != baseline.deployment_id
        or (
            current.created_at is not None
            and baseline.created_at is not None
            and current.created_at > baseline.created_at
        )
    )
    if is_new:
        if current.status in TERMINAL_SUCCESS_STATUSES:
            return WaitOutcome.DONE, current
        if current.status in TERMINAL_FAILURE_STATUSES:
            return WaitOutcome.ERROR, current
    if elapsed_seconds >= timeout_seconds:
        return WaitOutcome.TIMEOUT, current
    return WaitOutcome.CONTINUE, current


def deploy_request_for(service: Service) -> Tuple[str, str, Dict[str, str]]:
    """Returns (method, path, json_body) to trigger `service`'s deploy."""
    if service.kind == "compose":
        return "POST", "/api/compose.deploy", {"composeId": service.service_id}
    return "POST", "/api/application.deploy", {"applicationId": service.service_id}


def status_request_for(service: Service) -> Tuple[str, str]:
    """Returns (method, path) to read `service`'s current status/history."""
    if service.kind == "compose":
        query = urllib.parse.urlencode({"composeId": service.service_id})
        return "GET", f"/api/compose.one?{query}"
    query = urllib.parse.urlencode({"applicationId": service.service_id})
    return "GET", f"/api/application.one?{query}"


# ---------------------------------------------------------------------------
# HTTP transport (I/O)
# ---------------------------------------------------------------------------


def make_urllib_transport(api_url: str, api_key: str, timeout: float = 30.0) -> Transport:
    """Builds a Transport backed by urllib against a live Dokploy API.

    The api_key is only ever placed in the `x-api-key` request header; any
    error text derived from the response (HTTPError body, URLError reason)
    is sanitized with `_sanitize()` before being wrapped in a
    DokployUsageError, so it can never leak through an exception message.
    """

    def transport(method: str, path: str, body: Optional[Dict[str, Any]]) -> Any:
        url = f"{api_url}{path}" if path.startswith("/") else f"{api_url}/{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"x-api-key": api_key, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        from core.infra.vps_cleanup import timeout_for_dokploy_path

        # Prune endpoints block inside Dokploy for up to 300s. The 30s default is for
        # status polls; applying it to cleanUnusedImages produced the USR-134 read timeout.
        call_timeout = timeout_for_dokploy_path(path, timeout)
        try:
            with urllib.request.urlopen(request, timeout=call_timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except TimeoutError as exc:
            raise TimeoutError(_sanitize(str(exc), api_key)) from None
        except urllib.error.HTTPError as exc:
            try:
                body_text = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body_text = ""
            raise DokployUsageError(
                f"Dokploy API returned HTTP {exc.code} for {method} {path}: "
                f"{_sanitize(body_text, api_key)[:500]}"
            ) from None
        except urllib.error.URLError as exc:
            raise DokployUsageError(
                f"Dokploy API request failed for {method} {path}: {_sanitize(str(exc.reason), api_key)}"
            ) from None

        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"raw": _sanitize(raw, api_key)[:500]}

    return transport


def fetch_project_all(transport: Transport) -> List[Dict[str, Any]]:
    result = transport("GET", "/api/project.all", None)
    if isinstance(result, list):
        return result
    if isinstance(result, dict) and isinstance(result.get("data"), list):
        return result["data"]
    raise DokployUsageError("Unexpected /api/project.all response shape (expected a list of projects).")


def fetch_service_status(transport: Transport, service: Service) -> Dict[str, Any]:
    method, path = status_request_for(service)
    result = transport(method, path, None)
    if not isinstance(result, dict):
        raise DokployUsageError(f"Unexpected status response shape for service {service.name!r}.")
    return result


def trigger_deploy(transport: Transport, service: Service) -> None:
    method, path, body = deploy_request_for(service)
    transport(method, path, body)


def wait_for_service(
    transport: Transport,
    service: Service,
    baseline: Optional[Deployment],
    timeout_seconds: float,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> ServiceWaitResult:
    """Polls `service`'s status until the deployment triggered after
    `baseline` reaches a terminal state or `timeout_seconds` elapses.
    `sleep_fn`/`clock_fn` are injectable so tests run this loop instantly
    with a fake clock instead of sleeping for real."""
    start = clock_fn()
    while True:
        payload = fetch_service_status(transport, service)
        current = latest_deployment(payload)
        elapsed = clock_fn() - start
        outcome, considered = evaluate_wait_state(baseline, current, elapsed, timeout_seconds)
        if outcome != WaitOutcome.CONTINUE:
            return ServiceWaitResult(service=service, outcome=outcome, deployment=considered, elapsed_seconds=elapsed)
        sleep_fn(poll_interval_seconds)


# ---------------------------------------------------------------------------
# Informational: local git state (never affects exit code)
# ---------------------------------------------------------------------------


def get_local_origin_main_subject(repo_root: Path = REPO_ROOT) -> Optional[str]:
    """Best-effort `git log -1 --format=%s origin/main` subject, for the
    compatibility helper for a checkout's current origin/main subject. Returns None on any
    failure (git missing, no such ref, not a repo, etc.)."""
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%s", "origin/main"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    subject = result.stdout.strip()
    return subject or None


def get_commit_subject(sha: str, repo_root: Path = REPO_ROOT) -> Optional[str]:
    """Best-effort subject for the immutable commit selected by this deploy."""
    if not SHA_PATTERN.fullmatch(sha):
        return None
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%s", sha], cwd=repo_root,
            capture_output=True, text=True, timeout=10, check=False,
        )
    except Exception:
        return None
    subject = result.stdout.strip()
    return subject if result.returncode == 0 and subject else None


def get_origin_main_sha(repo_root: Path = REPO_ROOT) -> Optional[str]:
    """Read the exact full commit that a DarkHub deployment must expose."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "origin/main"], cwd=repo_root,
            capture_output=True, text=True, timeout=10, check=False,
        )
    except Exception:
        return None
    sha = result.stdout.strip().lower()
    return sha if result.returncode == 0 and SHA_PATTERN.fullmatch(sha) else None


def resolve_deploy_candidate(
    explicit: Optional[str],
    env_value: Optional[str],
    *,
    read_origin: Optional[Callable[[], Optional[str]]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(sha, error)`` for one code deploy.

    A non-empty ``--expected-sha`` wins over ``DARKFAC_EXPECTED_SHA``. Either
    explicit value is validated and ``read_origin`` is not called. An invalid
    explicit value is an error. With no explicit value, ``read_origin`` runs
    at most once; ``None`` means this deploy has no code candidate to read.
    """
    flag = (explicit or "").strip()
    if flag:
        sha = flag.lower()
        if SHA_PATTERN.fullmatch(sha):
            return sha, None
        return None, f"Invalid --expected-sha {flag!r}; code deploy refused"
    raw_env = (env_value or "").strip()
    if raw_env:
        sha = raw_env.lower()
        if SHA_PATTERN.fullmatch(sha):
            return sha, None
        return None, f"Invalid DARKFAC_EXPECTED_SHA {raw_env!r}; code deploy refused"
    if read_origin is None:
        return None, None
    found = (read_origin() or "").strip().lower()
    if SHA_PATTERN.fullmatch(found):
        return found, None
    return None, None


def get_origin_main_compose(sha: str, repo_root: Path = REPO_ROOT) -> str:
    """Read the hub compose file from the exact commit selected for deployment."""
    if not SHA_PATTERN.fullmatch(sha):
        raise DokployUsageError("Darkhub build requires a full origin/main SHA")
    try:
        result = safe_show(sha, HUB_COMPOSE_PATH, cwd=repo_root)
    except Exception:
        raise DokployUsageError("Cannot read Darkhub compose from origin/main") from None
    if result.returncode != 0 or not result.stdout:
        raise DokployUsageError("Cannot read Darkhub compose from origin/main")
    return result.stdout


def render_darkhub_compose(source: str, sha: str, image_source: Optional[str] = None) -> str:
    """Bind both the Git build context and container environment to one SHA.

    Thin wrapper over the render shared with the line's deployment adapter
    (``core.orchestrator.compose_render``, USR-144).
    """
    try:
        return _shared_render_darkhub_compose(source, sha, image_source)
    except ComposeRenderError as exc:
        raise DokployUsageError(str(exc)) from None


GHCR_TAG_TIMEOUT_SECONDS = 900.0
GHCR_TAG_POLL_SECONDS = 15.0
# (repository, tag) -> HTTP status of the manifest lookup (200 = exists, 404 = not yet).
GhcrManifestProbe = Callable[[str, str], int]

def wait_for_ghcr_tag(
    sha: str, *, probe: Optional[GhcrManifestProbe] = None, timeout: float = GHCR_TAG_TIMEOUT_SECONDS,
    interval: float = GHCR_TAG_POLL_SECONDS, sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic, repository: str = "gcamposgit/darkhub",
) -> None:
    """CLI compatibility wrapper around the shared GHCR waiter; never falls back to build."""
    try:
        _shared_wait_for_ghcr_image(
            sha, probe=probe, timeout=timeout, interval=interval, sleep_fn=sleep_fn, clock_fn=clock_fn,
            repository=repository,
        )
    except GhcrImageUnavailableError as exc:
        raise DokployUsageError(str(exc)) from None


def set_compose_git_sha(
    transport: Transport, service: Service, payload: Dict[str, Any], sha: str, source: str,
    image_source: Optional[str] = None,
) -> None:
    """Install a raw compose file from main; preserve Dokploy's existing env."""
    if service.kind != "compose" or service.name.lower() != "darkhub":
        return
    if not isinstance(payload.get("env"), str):
        raise DokployUsageError("Darkhub compose.one has no string env; refusing to replace its settings")
    compose_file = render_darkhub_compose(source, sha, image_source)
    transport("POST", "/api/compose.update", {
        "composeId": service.service_id,
        "sourceType": "raw",
        "composePath": "docker-compose.yml",
        "composeFile": compose_file,
    })


CLOUD_SHA_ENV = "DARKFAC_GIT_SHA"
EXPECTED_SHA_ENV = "DARKFAC_EXPECTED_SHA"
CLOUD_IMAGE_REPOSITORY = "gcamposgit/darkfac-cloud"
# Serialize the last live-pin check with Dokploy's update and deploy trigger.
DEPLOY_PIN_LOCK = threading.Lock()


@contextmanager
def _deploy_pin_lock() -> Any:
    """Cross-process lock for the final pin check + Dokploy mutation."""
    lock_path = Path(tempfile.gettempdir()) / "darkfac-dokploy-image-pin.lock"
    fd: Optional[int] = None
    acquired = False
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        acquired = True
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        raise DokployUsageError(f"cannot acquire cloud pin lock: {exc}") from None
    try:
        with DEPLOY_PIN_LOCK:
            yield
    finally:
        if fd is not None:
            try:
                if acquired and os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                elif acquired:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError as exc:
                logger.warning("cloud pin lock release failed: %s", type(exc).__name__)
            os.close(fd)


def merge_env_var(env_text: str, name: str, value: str) -> str:
    """Return a Dokploy env string with ``name=value`` set once; other lines are untouched."""
    lines = [ln for ln in env_text.splitlines() if ln.split("=", 1)[0].strip() != name]
    lines.append(f"{name}={value}")
    return "\n".join(lines) + "\n"


def pin_cloud_git_sha(
    transport: Transport, service: Service, payload: Dict[str, Any], sha: Optional[str],
) -> None:
    """USR-397/369: the cloud compose pins ghcr.io/.../darkfac-cloud:${DARKFAC_GIT_SHA}.

    The factory writes the merged origin/main sha into the compose env before each deploy, so
    the owner never has to set it by hand. Preserves every other env line; fails closed.
    """
    if service.kind != "compose" or service.name.lower() != "darkfac-cloud":
        return
    if not sha or not SHA_PATTERN.fullmatch(sha):
        raise DokployUsageError("darkfac-cloud needs the full origin/main SHA to pin its GHCR image")
    env_text = payload.get("env")
    if not isinstance(env_text, str):
        raise DokployUsageError("darkfac-cloud compose.one has no string env; refusing to replace its settings")
    transport("POST", "/api/compose.update", {
        "composeId": service.service_id,
        "env": merge_env_var(env_text, CLOUD_SHA_ENV, sha),
    })


def fetch_darkhub_health(url: str = DARKHUB_HEALTH_URL) -> Dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    with urllib.request.urlopen(request, timeout=5) as response:
        data = json.load(response)
    return data if isinstance(data, dict) else {}


def wait_for_darkhub_sha(
    expected_sha: str, *, health: Callable[[], Dict[str, Any]], timeout: float,
    interval: float, sleep_fn: Callable[[float], None], clock_fn: Callable[[], float],
) -> bool:
    deadline = clock_fn() + timeout
    while True:
        try:
            observed = health().get("git_sha")
            if isinstance(observed, str) and observed.lower() == expected_sha:
                return True
        except Exception:
            pass
        remaining = deadline - clock_fn()
        if remaining <= 0:
            return False
        sleep_fn(min(interval, remaining))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# USR-207: at most one Hub deploy per merge, and no rebuild for data-only merges
# ---------------------------------------------------------------------------

# A Dokploy deployment still "running" younger than this is treated as in flight (autoDeploy on push).
INFLIGHT_MAX_AGE_SECONDS = 20 * 60
DEPLOY_TRIGGER = "trigger"
DEPLOY_SKIP = "skip"
DEPLOY_JOIN = "join"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def probe_deployed_sha() -> Optional[str]:
    """Full git_sha the running Hub reports on /health, or None when unknown/unreachable."""
    try:
        observed = fetch_darkhub_health().get("git_sha")
    except Exception:
        return None
    if isinstance(observed, str) and SHA_PATTERN.fullmatch(observed.strip().lower()):
        return observed.strip().lower()
    return None


def get_changed_paths(base: str, head: str, repo_root: Path = REPO_ROOT) -> Optional[List[str]]:
    """`git diff --name-only base head`; None on any failure (unknown commit, git missing)."""
    if not (SHA_PATTERN.fullmatch(base) and SHA_PATTERN.fullmatch(head)):
        return None
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", base, head], cwd=repo_root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def is_deployment_inflight(
    deployment: Optional[Deployment], now: datetime, max_age_seconds: float = INFLIGHT_MAX_AGE_SECONDS
) -> bool:
    """True when Dokploy already runs a deployment (e.g. autoDeploy started by the push to main)."""
    if deployment is None or deployment.status != "running" or deployment.created_at is None:
        return False
    created = deployment.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return 0 <= (now - created).total_seconds() <= max_age_seconds


def plan_darkhub_deploy(
    *,
    expected_sha: str,
    deployed_sha: Optional[str],
    baseline: Optional[Deployment],
    changed_paths_fn: Callable[[str, str], Optional[List[str]]],
    now: datetime,
    force: bool = False,
) -> Tuple[str, str]:
    """Decide (action, reason): skip, join an in-flight deployment, or trigger a fresh one."""
    if force:
        return DEPLOY_TRIGGER, "--force"
    if is_deployment_inflight(baseline, now):
        return DEPLOY_JOIN, "deploy ja em andamento no Dokploy (autoDeploy); nao dispara outro"
    if deployed_sha is None:
        return DEPLOY_TRIGGER, "sha implantado desconhecido"
    paths = changed_paths_fn(deployed_sha, expected_sha) if deployed_sha != expected_sha else []
    rebuild, reason = deploy_classifier.classify(deployed_sha, expected_sha, paths)
    return (DEPLOY_TRIGGER if rebuild else DEPLOY_SKIP), reason


def default_ops_notifier(message: str) -> bool:
    """Envia ao Telegram de ops pelo caminho de core.line.ops_notify (ops, depois owner)."""
    from core.line.ops_notify import notify_human

    return notify_human(message)


def _publish_convergence_best_effort(env: Any, err: Any) -> None:
    """USR-204: send node_sync_divergence.json to the cloud Hub; never affects the deploy result."""
    try:
        from core.infra.convergence_publish import publish_convergence_snapshot
        from core.paths import state_root

        key = str(env.get("DARKFAC_TELEMETRY_KEY") or "").strip().strip("\"'")
        if not key:
            try:
                for line in (REPO_ROOT / ".env").read_text(encoding="utf-8").splitlines():
                    name, sep, value = line.strip().removeprefix("export ").partition("=")
                    if sep and name.strip() == "DARKFAC_TELEMETRY_KEY":
                        key = value.strip().strip("\"'")
            except OSError:
                pass
        ok = publish_convergence_snapshot(
            state_root(), telemetry_key=key, target_url=env.get("DARKHUB_CLOUD_URL")
        )
        print(f"[NODE SYNC] convergence snapshot published to Hub: {ok}", file=err, flush=True)
    except Exception as exc:
        print(f"[NODE SYNC] convergence publish skipped: {type(exc).__name__}", file=err, flush=True)


def make_safe_ops_notifier(sender: Optional[Callable[[str], bool]] = None) -> Callable[[str], bool]:
    """Notifier para node_sync (USR-242): redige segredos e nunca levanta; falha de envio nao afeta o deploy."""
    send = sender or default_ops_notifier

    def _notify(message: str) -> bool:
        try:
            from core.line.agent_cli import redact_secrets

            return bool(send(redact_secrets(message)))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("ops notifier failed: %s", exc.__class__.__name__)
            return False

    return _notify


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dokploy_redeploy.py",
        description=(
            "Redeploy every compose/application service of a Dokploy project/environment "
            f"(default: {DEFAULT_PROJECT}/{DEFAULT_ENVIRONMENT}) and wait for the result."
        ),
    )
    parser.add_argument(
        "--project",
        default=DEFAULT_PROJECT,
        help=(
            f"Dokploy project name (default: {DEFAULT_PROJECT}). Hard-allowlisted: only "
            f"{', '.join(sorted(ALLOWED_PROJECTS))} may be deployed by this tool."
        ),
    )
    parser.add_argument(
        "--environment", default=DEFAULT_ENVIRONMENT, help=f"Dokploy environment name (default: {DEFAULT_ENVIRONMENT})"
    )
    parser.add_argument(
        "--only",
        action="append",
        default=None,
        metavar="NAME",
        help="Restrict to this service name (repeatable, case-insensitive). Default: all services.",
    )
    parser.add_argument("--list", action="store_true", help="List discovered services and exit; deploys nothing.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Print what would be deployed and exit; triggers nothing."
    )
    parser.add_argument(
        "--wait", dest="wait", action="store_true", default=True, help="Wait for each deployment to finish (default)."
    )
    parser.add_argument("--no-wait", dest="wait", action="store_false", help="Trigger deploys and exit without waiting.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Per-service wait timeout in seconds (default: {int(DEFAULT_TIMEOUT_SECONDS)}).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--skip-backup",
        action="store_true",
        help="Skip autonomous post-deploy 3-tier backup and restore drill.",
    )
    parser.add_argument(
        "--skip-node-sync",
        action="store_true",
        help="Skip the post-deploy 3-node verification/sync (used by node_sync itself to avoid re-entry).",
    )
    parser.add_argument(
        "--expected-sha",
        default=None,
        help=(
            "Immutable SHA for a code deploy (pin, GHCR, health, node sync and backup). "
            "Overrides DARKFAC_EXPECTED_SHA. Without either, origin/main is read once. "
            "An invalid explicit value refuses the deploy."
        ),
    )
    parser.add_argument(
        "--skip-check-main",
        action="store_true",
        help="Skip post-deploy check-main verification.",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Execute safe Docker builder cache and unused images cleanup on Dokploy before deploying (USR-122).",
    )
    parser.add_argument(
        "--skip-disk-hygiene",
        action="store_true",
        help="Skip the automatic pre/post-deploy disk cleanup policy (images always after a deploy; build "
        "cache only when host free space is below DARKFAC_VPS_MIN_FREE_GB).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="USR-207: trigger the Darkhub deploy even if the sha is already live, data-only, or in flight.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    return parser


def default_check_main_runner() -> Tuple[int, Dict[str, Any]]:
    """Probe base branch CI, open a defect ticket if red (USR-85) and keep the single
    OA-MAIN-CI owner-action alert in sync: raised (never duplicated) on red, closed on
    green (USR-247). This is the only automatic consultation of `check-main` today, so
    every deploy -- the one thing that already runs after each push -- doubles as the
    main-CI watchdog."""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from core.git.autonomy import run_check_main

        return run_check_main(open_ticket=True, notify=True, alert_owner=True)
    except Exception as exc:
        return 2, {"state": "unknown", "error": str(exc)}


def default_backup_runner(project_id: str = "darkfac") -> Dict[str, Any]:
    """Execute the real autonomous 3-tier backup cycle."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from core.infra.backup_cron import run_autonomous_backup_cycle

    return run_autonomous_backup_cycle(project_id=project_id)




def _print_service_list(transport: Transport, services: Sequence[Service], out: Any) -> None:
    header = f"{'NAME':<20} {'TYPE':<12} {'ID':<24} {'STATUS':<10} {'LAST_DEPLOY':<12} TITLE"
    print(header, file=out)
    for svc in services:
        try:
            payload = fetch_service_status(transport, svc)
            latest = latest_deployment(payload)
        except DokployUsageError as exc:
            print(
                f"{svc.name:<20} {svc.kind:<12} {svc.service_id:<24} {str(svc.status or ''):<10} "
                f"{'(error)':<12} {exc}",
                file=out,
            )
            continue
        last_status = latest.status if latest else "(none)"
        title = latest.title if latest else ""
        print(
            f"{svc.name:<20} {svc.kind:<12} {svc.service_id:<24} {str(svc.status or ''):<10} "
            f"{last_status:<12} {title}",
            file=out,
        )


def _resolve_services(
    transport: Transport, project: str, environment: str, only: Optional[Sequence[str]]
) -> List[Service]:
    check_project_allowed(project)  # defense in depth; main() already checked before this is reached
    projects = fetch_project_all(transport)
    services = normalize_project_services(projects, project, environment)
    if not services:
        raise DokployUsageError(
            f"No compose/application services found for project={project!r} environment={environment!r}. "
            "Check the names (project.all lists real values) or use --list on the unfiltered default project."
        )
    return select_services(services, only)


# b653a30 (#653) closed the public /api/session; a Hub older than it must never be revived by a rollback.
MIN_SECURE_HUB_SHA = "b653a305fe602c7afb6b82c2016d7197ebaf2a8f"


def hub_restore_is_secure(previous_compose: str, *, repo_root: Optional[Path] = None) -> bool:
    """True only if the colour active in ``previous_compose`` already contains MIN_SECURE_HUB_SHA."""
    state = parse_bluegreen_state(previous_compose)
    if state is None or not has_serving_replica(previous_compose):
        return False  # USR-388: an offline (zero-replica) compose is never a "previous" to restore
    try:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", MIN_SECURE_HUB_SHA, state.sha_of(state.active)],
            cwd=str(repo_root or REPO_ROOT), capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _bluegreen_serving(
    health_client: Optional[Callable[[], Dict[str, Any]]],
    log: Optional[Callable[[str], None]] = None,
) -> Callable[[str], bool]:
    probe = health_client or fetch_darkhub_health

    def serving(expected: str) -> bool:
        # During the overlap both colours are healthy and Traefik round-robins between them, so the
        # new sha alternates with the old one: require it in 2 of 6 probes, never 3 in a row.
        seen = 0
        observed: List[str] = []
        for _ in range(6):
            try:
                sha = str(probe().get("git_sha", "")).lower()
            except Exception as exc:  # noqa: BLE001 - recorded for the operator, never fatal
                observed.append(type(exc).__name__)
                continue
            observed.append(sha[:12] or "<empty>")
            if sha == expected:
                seen += 1
            if seen >= 2:
                return True
        if log is not None:
            log(f"[Darkhub] health probes (want {expected[:12]}): {', '.join(observed)}")
        return False

    return serving


DARKHUB_PUBLIC_ORIGIN = DARKHUB_HEALTH_URL.rsplit("/health", 1)[0]


def _bluegreen_color_serving(
    color_health: Optional[Callable[[str], Dict[str, Any]]] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Callable[[str, str], bool]:
    """USR-388: probe the NEW colour on its own Traefik route (``/__bg/<colour>/health``); 3 in a row."""
    probe = color_health or (lambda color: fetch_darkhub_health(f"{DARKHUB_PUBLIC_ORIGIN}{COLOR_PREFIX}{color}/health"))

    def serving(color: str, expected: str) -> bool:
        observed: List[str] = []
        for _ in range(3):
            try:
                sha = str(probe(color).get("git_sha", "")).lower()
            except Exception as exc:  # noqa: BLE001 - recorded for the operator, never fatal
                observed.append(type(exc).__name__)
                break
            observed.append(sha[:12] or "<empty>")
            if sha != expected:
                break
        else:
            return True
        if log is not None:
            log(f"[Darkhub] colour {color} probes (want {expected[:12]}): {', '.join(observed)}")
        return False

    return serving


CHECK_MAIN_TIMEOUT_SECONDS = 120.0


def run_check_main_bounded(
    runner: Callable[[], Tuple[int, Dict[str, Any]]], timeout: float = CHECK_MAIN_TIMEOUT_SECONDS,
) -> Tuple[int, Dict[str, Any]]:
    """USR-388: check-main (which may spawn ``run_ticket.py --create``) must never hang the deploy."""
    box: Dict[str, Any] = {}

    def target() -> None:
        try:
            box["result"] = runner()
        except Exception as exc:  # noqa: BLE001
            box["result"] = (2, {"state": "unknown", "error": str(exc)})

    worker = threading.Thread(target=target, name="check-main", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        return 2, {
            "state": "timeout",
            "error": f"check-main exceeded {timeout:.0f}s (red-CI ticket creation left in background); "
                     "deploy continues -- register the main-CI ticket via run_ticket.py --create --queue-only",
        }
    return box["result"]


def _git_text(args: Sequence[str], repo_root: Path, timeout: float = 30) -> Optional[subprocess.CompletedProcess[str]]:
    """Run git and return the completed process, or None when git cannot answer."""
    try:
        return subprocess.run(
            list(args), cwd=repo_root, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _is_ancestor(ancestor: str, descendant: str, repo_root: Path) -> Optional[bool]:
    result = _git_text(["git", "merge-base", "--is-ancestor", ancestor, descendant], repo_root)
    if result is None:
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def commit_changed_paths(sha: str, repo_root: Path = REPO_ROOT) -> Optional[List[str]]:
    """Paths this commit changed against its first parent, or None when git cannot show it."""
    if not SHA_PATTERN.fullmatch(sha):
        return None
    result = _git_text(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", sha],
        repo_root,
    )
    if result is None or result.returncode != 0:
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _paths_publish_image(paths: Sequence[str]) -> bool:
    """True when ``paths`` is a diff ``hub-image.yml`` publishes. Empty does not."""
    cleaned = [p for p in paths if p and p.strip()]
    if not cleaned:
        return False
    patterns = deploy_classifier.hub_image_paths()
    if not patterns:
        return True
    return deploy_classifier.touches_hub_image(cleaned, patterns)


def load_first_parent_commits(
    live_sha: str, target_sha: str, repo_root: Path = REPO_ROOT,
) -> Optional[List[deploy_classifier.CommitTouch]]:
    """Oldest-first first-parent line from ``live_sha`` through ``target_sha``.

    None when git cannot prove that line. A target behind live is returned as
    ``[target, live]`` so the classifier can refuse the rollback. The live
    commit's own paths are not required and stay empty.
    """
    live = (live_sha or "").strip().lower()
    target = (target_sha or "").strip().lower()
    if not (SHA_PATTERN.fullmatch(live) and SHA_PATTERN.fullmatch(target)):
        return None
    if live == target:
        return [deploy_classifier.CommitTouch(live, ())]
    ahead = _is_ancestor(live, target, repo_root)
    if ahead is None:
        return None
    if not ahead:
        behind = _is_ancestor(target, live, repo_root)
        if behind is not True:
            return None
        return [deploy_classifier.CommitTouch(target, ()), deploy_classifier.CommitTouch(live, ())]
    listed = _git_text(["git", "rev-list", "--first-parent", "--reverse", f"{live}..{target}"], repo_root)
    if listed is None or listed.returncode != 0:
        return None
    shas = [line.strip().lower() for line in listed.stdout.splitlines() if line.strip()]
    if not shas or shas[-1] != target:
        return None
    # ``rev-list --first-parent`` can begin at a merge whose first parent does
    # not include live when live is reachable only through the merge's second
    # parent.  Every candidate must still be strictly after live and before
    # target in the actual commit graph.
    for sha in shas:
        if _is_ancestor(live, sha, repo_root) is not True or _is_ancestor(sha, target, repo_root) is not True:
            return None
    commits = [deploy_classifier.CommitTouch(live, ())]
    for sha in shas:
        paths = commit_changed_paths(sha, repo_root)
        if paths is None:
            return None
        commits.append(deploy_classifier.CommitTouch(sha, tuple(paths)))
    return commits


def resolve_image_lag(
    live_sha: Optional[str], target_sha: str,
) -> Optional[deploy_classifier.ImageLagDecision]:
    """Image decision for one redeploy, or None when the target tag must be awaited.

    None means the line is unproven and the tip was not shown to be outside the
    workflow: the caller keeps the target SHA (fail closed to the previous wait).
    A proven tip outside the workflow never asks the caller to wait for that tag.
    """
    target = (target_sha or "").strip().lower()
    live = (live_sha or "").strip().lower() or None
    if not SHA_PATTERN.fullmatch(target):
        return None
    if live is None:
        tip = commit_changed_paths(target)
        if tip is None or _paths_publish_image(tip):
            return None
        return deploy_classifier.ImageLagDecision(
            action=deploy_classifier.ACTION_HOLD,
            published_sha=None,
            reach=tuple(tip),
            reason=deploy_classifier.REASON_LIVE_ABSENT,
            live_sha=None,
            target_sha=target,
        )
    if not SHA_PATTERN.fullmatch(live):
        return None
    target_ahead = _is_ancestor(live, target, REPO_ROOT)
    if target_ahead is False:
        return deploy_classifier.ImageLagDecision(
            action=deploy_classifier.ACTION_HOLD, published_sha=None, reach=(),
            reason=deploy_classifier.REASON_NOT_AHEAD, live_sha=live, target_sha=target,
        )
    commits = load_first_parent_commits(live, target)
    if commits is None:
        # The accumulated diff says only whether the target is outside the
        # image workflow; it cannot identify the latest published ancestor.
        diff = get_changed_paths(live, target) if target_ahead is True else None
        reason = (deploy_classifier.REASON_UNPROVEN if target_ahead is None
                  else deploy_classifier.REASON_NO_DIFF if diff is None
                  else deploy_classifier.REASON_PIN_PUBLISHED)
        return deploy_classifier.ImageLagDecision(
            action=deploy_classifier.ACTION_HOLD, published_sha=None,
            reach=tuple(diff or ()), reason=reason, live_sha=live, target_sha=target,
        )
    return deploy_classifier.classify_image_lag(live_sha=live, target_sha=target, commits=commits)


def validate_selected_image_pin(expected_sha: str, image_sha: str) -> None:
    """Refuse an ancestor pin that ceased to be current while GHCR was pending."""
    if image_sha == expected_sha:
        return
    current = resolve_image_lag(probe_deployed_sha(), expected_sha)
    still_current = bool(
        current and (
            current.pin_sha == image_sha
            or (current.action == deploy_classifier.ACTION_SKIP and current.published_sha == image_sha)
        )
    )
    if not still_current:
        raise DokployUsageError(
            f"image pin {image_sha} became stale while waiting for GHCR; "
            f"target={expected_sha} current_pin={current.pin_sha if current else 'unknown'}"
        )


def format_image_lag(decision: deploy_classifier.ImageLagDecision) -> str:
    """One stdout line: the published SHA and the lag paths (``reach``)."""
    published = decision.published_sha or "-"
    reach = ",".join(decision.reach) if decision.reach else "-"
    if decision.action == deploy_classifier.ACTION_SKIP:
        return (
            "sem mudanca de imagem (USR-515): "
            f"published={published} target={decision.target_sha} reach={reach}"
        )
    if decision.action == deploy_classifier.ACTION_HOLD:
        return (
            f"[IMAGE] recusado target={decision.target_sha} "
            f"published={published} reach={reach} reason={decision.reason}"
        )
    pin = decision.pin_sha or published
    return (
        f"[IMAGE] pin={pin} published={published} target={decision.target_sha} "
        f"reach={reach} reason={decision.reason}"
    )


def choose_image_sha(
    expected_sha: str, *, out: Any, err: Any,
) -> Tuple[str, Optional[int], Optional[str]]:
    """Apply the lag decision before any tag wait.

    ``(image_sha, None)`` deploys ``image_sha``. ``(sha, 0)`` exits with nothing
    to deploy. ``(sha, EXIT_DEPLOY_FAILED)`` names the refusal and posts nothing.
    """
    decision = resolve_image_lag(probe_deployed_sha(), expected_sha)
    if decision is None:
        return expected_sha, None, None
    line = format_image_lag(decision)
    print(line, file=out, flush=True)
    if decision.action == deploy_classifier.ACTION_SKIP:
        return decision.published_sha or expected_sha, EXIT_OK, decision.action
    if decision.action == deploy_classifier.ACTION_PIN_TARGET:
        return expected_sha, None, decision.action
    if decision.pin_sha:
        return decision.pin_sha, None, decision.action
    print(line, file=err, flush=True)
    return expected_sha, EXIT_DEPLOY_FAILED, decision.action


def _run_main(
    *,
    argv: Optional[Sequence[str]],
    env: Dict[str, str],
    registry_reader: Callable[[str], Optional[str]],
    transport_factory: Optional[Callable[[str, str], Transport]],
    health_client: Optional[Callable[[], Dict[str, Any]]],
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
    backup_runner: Optional[Callable[..., Any]],
    check_main_runner: Optional[Callable[[], Tuple[int, Dict[str, Any]]]],
    out: Any,
    err: Any,
    disk_hygiene_runner: Optional[Callable[..., Dict[str, Any]]] = None,
    ops_notifier: Optional[Callable[[str], bool]] = None,
    ghcr_probe: Optional[GhcrManifestProbe] = None,
    bluegreen_runner: Optional[Callable[..., Any]] = None,
    color_health_client: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format="%(message)s")

    check_project_allowed(args.project)
    api_url, api_key = resolve_credentials(env, registry_reader)

    factory = transport_factory or make_urllib_transport
    transport = factory(api_url, api_key)

    selected = _resolve_services(transport, args.project, args.environment, args.only)

    if args.list:
        _print_service_list(transport, selected, out)
        return EXIT_OK

    if args.dry_run:
        print(
            f"Dry run: would deploy {len(selected)} service(s) in {args.project}/{args.environment}:",
            file=out,
            flush=True,
        )
        for svc in selected:
            print(f"  - {svc.name} ({svc.kind}, id={svc.service_id})", file=out, flush=True)
        return EXIT_OK

    darkhub_selected = any(svc.name.lower() == "darkhub" and svc.kind == "compose" for svc in selected)
    code_selected = any(svc.name.lower() in CODE_BEARING_SERVICES for svc in selected)
    candidate_required = darkhub_selected or code_selected
    # The candidate (origin/main or --expected-sha) stays the node_sync target.
    # The image pin may be the published ancestor (USR-515) and is chosen
    # before any GHCR wait. An explicit SHA never falls through to origin/main.
    resolved_sha, candidate_error = resolve_deploy_candidate(
        getattr(args, "expected_sha", None),
        env.get(EXPECTED_SHA_ENV),
        read_origin=get_origin_main_sha if candidate_required else None,
    )
    if candidate_error:
        print(candidate_error, file=err, flush=True)
        return EXIT_USAGE_ERROR
    expected_sha = resolved_sha if candidate_required else None
    local_subject = get_commit_subject(expected_sha) if expected_sha else None
    if candidate_required and expected_sha is None:
        print("Cannot determine full origin/main SHA; code deploy refused", file=err, flush=True)
        return EXIT_DEPLOY_FAILED
    if darkhub_selected and not args.wait:
        print("Darkhub deploy requires --wait so /health can prove the fixed candidate SHA", file=err, flush=True)
        return EXIT_USAGE_ERROR
    darkhub_compose = None
    image_source = IMAGE_SOURCE_GHCR
    if darkhub_selected:
        try:
            image_source = resolve_hub_image_source(env)
        except ComposeRenderError as exc:
            print(f"Darkhub deploy refused: {exc}", file=err, flush=True)
            return EXIT_DEPLOY_FAILED
    image_sha = expected_sha
    image_lag_action: Optional[str] = None
    consult_image = bool(expected_sha) and not getattr(args, "force", False) and (
        code_selected or (darkhub_selected and image_source == IMAGE_SOURCE_GHCR)
    )
    if consult_image and expected_sha is not None:
        image_sha, early_exit, image_lag_action = choose_image_sha(expected_sha, out=out, err=err)
        # A no-image-change result cannot certify that darkfac-cloud itself
        # converged. Let its service history be inspected and repaired below.
        if early_exit is not None:
            if early_exit != EXIT_OK or not code_selected:
                return early_exit
            early_exit = None
    if darkhub_selected:
        try:
            if not image_sha:
                raise DokployUsageError("Darkhub build requires a full origin/main SHA")
            darkhub_compose = get_origin_main_compose(image_sha)
            render_darkhub_compose(darkhub_compose, image_sha, image_source)
            if image_source == IMAGE_SOURCE_GHCR and image_lag_action != deploy_classifier.ACTION_SKIP:
                print(f"Waiting for {ghcr_image_ref(image_sha)} on GHCR...", file=out, flush=True)
                wait_for_ghcr_tag(image_sha, probe=ghcr_probe, sleep_fn=sleep_fn, clock_fn=clock_fn)
        except (DokployUsageError, ComposeRenderError) as exc:
            print(f"Darkhub deploy refused: {exc}", file=err, flush=True)
            return EXIT_DEPLOY_FAILED
    if local_subject:
        print(f"Deploy candidate subject: {local_subject}", file=out, flush=True)

    print(
        f"Triggering redeploy for {len(selected)} service(s) in {args.project}/{args.environment}...",
        file=out,
        flush=True,
    )

    if getattr(args, "clean", False):
        try:
            print("[DOKPLOY CLEANUP] Pruning Docker builder cache and unused images on Dokploy...", file=out, flush=True)
            cleanup_res = clean_dokploy_build_cache_and_images(transport)
            builder_ok = cleanup_res.get("cleanDockerBuilder", False)
            images_ok = cleanup_res.get("cleanUnusedImages", False)
            status = cleanup_res.get("hygiene_status", "n/a")
            print(
                f"[DOKPLOY CLEANUP] Done: hygiene_status={status} "
                f"builder_cache={builder_ok}, unused_images={images_ok}",
                file=out,
                flush=True,
            )
            if cleanup_res.get("errors"):
                print(
                    "[DOKPLOY CLEANUP] Recorded: " + " | ".join(str(item) for item in cleanup_res["errors"]),
                    file=err,
                    flush=True,
                )
        except Exception as exc:
            print(f"[DOKPLOY CLEANUP] Warning: cleanup failed: {exc}", file=err, flush=True)

    hygiene_enabled = not getattr(args, "skip_disk_hygiene", False)
    hygiene_runner = disk_hygiene_runner or (
        lambda t, stage, **kw: default_disk_hygiene_runner(t, stage, health=health_client, **kw)
    )

    def _run_hygiene(stage: str, **kwargs: Any) -> None:
        if not hygiene_enabled:
            return
        try:
            res = hygiene_runner(transport, stage, **kwargs)
            res = res if isinstance(res, dict) else {}
            from core.infra.vps_cleanup import format_hygiene_record

            line = format_hygiene_record(stage, res)
            print(line, file=out, flush=True)
            # stderr keeps the same explicit record when the prune did not finish,
            # so a closeout log shows hygiene_status instead of only the raw timeout.
            if res.get("errors") or res.get("hygiene_status") in {"transient", "failed"} or res.get("action") == "incomplete":
                print(line, file=err, flush=True)
        except Exception as exc:  # housekeeping must never break a deploy
            print(f"[DISK HYGIENE] {stage}: failed: {exc}", file=err, flush=True)

    _run_hygiene("pre-deploy")

    def _start_darkhub(svc: Service, baseline_payload: Dict[str, Any]) -> None:
        """Blue-green (USR-339) or single-container render + trigger for the Darkhub compose."""
        if is_bluegreen(baseline_payload.get("composeFile"), env):
            # USR-339: never overwrite a blue-green compose with the single-container render.
            print(f"[{svc.name}] blue-green deploy (USR-339)", file=out, flush=True)
            (bluegreen_runner or run_bluegreen_via_dokploy)(
                request=transport, compose_id=svc.service_id, source=darkhub_compose,
                new_sha=image_sha,
                sha_is_serving=_bluegreen_serving(health_client, log=lambda m: print(m, file=err, flush=True)),
                color_is_serving=_bluegreen_color_serving(color_health_client, log=lambda m: print(m, file=err, flush=True)),
                restore_allowed=hub_restore_is_secure,
                deploy_timeout=args.timeout, poll_interval=args.poll_interval,
                sleep_fn=sleep_fn, clock_fn=clock_fn,
                wait_ghcr=lambda s: wait_for_ghcr_tag(s, probe=ghcr_probe, sleep_fn=sleep_fn, clock_fn=clock_fn),
            )
            print(f"[{svc.name}] blue-green ok", file=out, flush=True)
            return
        set_compose_git_sha(transport, svc, baseline_payload, image_sha or "", darkhub_compose, image_source)
        trigger_deploy(transport, svc)

    joined_darkhub = False
    all_ok = True
    other_failure = False
    node_sync_dirty = False
    triggered: List[Service] = []
    baselines: Dict[str, Optional[Deployment]] = {}
    for svc in selected:
        try:
            baseline_payload = fetch_service_status(transport, svc)
            baseline = latest_deployment(baseline_payload)
            if svc.name.lower() == "darkhub" and svc.kind == "compose":
                if image_lag_action == deploy_classifier.ACTION_SKIP:
                    print(f"[{svc.name}] deploy skipped (USR-515): no image change", file=out, flush=True)
                    continue
                action, reason = plan_darkhub_deploy(
                    expected_sha=expected_sha or "",
                    deployed_sha=probe_deployed_sha(),
                    baseline=baseline,
                    changed_paths_fn=get_changed_paths,
                    now=_utcnow(),
                    force=getattr(args, "force", False),
                )
                if action == DEPLOY_SKIP and image_sha and image_sha != expected_sha:
                    action, reason = DEPLOY_TRIGGER, deploy_classifier.REASON_PIN_PUBLISHED
                if action == DEPLOY_SKIP:
                    print(f"[{svc.name}] deploy skipped (USR-207): {reason}", file=out, flush=True)
                    continue
                if action == DEPLOY_JOIN:
                    print(f"[{svc.name}] joining in-flight deployment (USR-207): {reason}", file=out, flush=True)
                    triggered.append(svc)
                    baselines[svc.name] = None
                    joined_darkhub = True
                    continue
                with _deploy_pin_lock():
                    if consult_image and expected_sha and image_sha and image_sha != expected_sha:
                        validate_selected_image_pin(expected_sha, image_sha)
                    _start_darkhub(svc, baseline_payload)
                if is_bluegreen(baseline_payload.get("composeFile"), env):
                    continue
            else:
                if svc.name.lower() == "darkfac-cloud":
                    cloud_sha = image_sha or expected_sha
                    # Dokploy's service history is independent evidence from
                    # Hub /health. Skip only when the selected cloud service
                    # already completed a deploy for the exact image pin.
                    prior = latest_deployment(baseline_payload)
                    cloud_subject = get_commit_subject(cloud_sha) if cloud_sha else None
                    if (prior and prior.status.strip().lower() in {"done", "success", "successful"}
                            and cloud_subject and prior.title.splitlines()[0].strip() == cloud_subject.strip()):
                        print(f"[{svc.name}] deploy skipped: service already serves image pin {cloud_sha}", file=out, flush=True)
                        continue
                    # USR-397: never move DARKFAC_GIT_SHA (nor deploy) before the image exists;
                    # on timeout the previous sha keeps running.
                    print(f"Waiting for ghcr.io/{CLOUD_IMAGE_REPOSITORY}:{cloud_sha} on GHCR...", file=out, flush=True)
                    wait_for_ghcr_tag(cloud_sha or "", probe=ghcr_probe, sleep_fn=sleep_fn, clock_fn=clock_fn,
                                      repository=CLOUD_IMAGE_REPOSITORY)
                    # GHCR may take minutes to publish. Recheck that the fixed
                    # pin remains the latest published ancestor before writing
                    # Dokploy's env or triggering a deploy.
                    with _deploy_pin_lock():
                        if consult_image and expected_sha and cloud_sha != expected_sha:
                            validate_selected_image_pin(expected_sha, cloud_sha)
                        pin_cloud_git_sha(transport, svc, baseline_payload, cloud_sha)
                        trigger_deploy(transport, svc)
                else:
                    trigger_deploy(transport, svc)
        except (DokployUsageError, BlueGreenError) as exc:
            print(f"[{svc.name}] FAILED to trigger deploy: {exc}", file=err, flush=True)
            all_ok = False
            other_failure = True
            continue
        print(f"[{svc.name}] deploy triggered ({svc.kind}, id={svc.service_id})", file=out, flush=True)
        triggered.append(svc)
        baselines[svc.name] = baseline

    if not args.wait:
        print("Not waiting (--no-wait): triggered deploy(s) may still be in progress on Dokploy.", file=out, flush=True)
        return EXIT_OK if all_ok else EXIT_DEPLOY_FAILED

    completed: List[ServiceWaitResult] = []
    for svc in triggered:
        result = wait_for_service(
            transport,
            svc,
            baselines.get(svc.name),
            args.timeout,
            poll_interval_seconds=args.poll_interval,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )
        completed.append(result)
        # Git-sourced deployments are titled with the full commit message;
        # compare and print only its subject line.
        title = result.deployment.title.splitlines()[0] if result.deployment and result.deployment.title else "(unknown)"
        match_note = ""
        deploy_sha = image_sha if svc.name.lower() == "darkfac-cloud" else expected_sha
        deploy_subject = get_commit_subject(deploy_sha) if deploy_sha else local_subject
        if deploy_subject and result.deployment and result.deployment.title:
            if svc.name.lower() in CODE_BEARING_SERVICES:
                match_note = " [title informational; runtime image checked post-deploy]"
            else:
                match_note = (
                    " [matches deploy candidate]"
                    if title.strip() == deploy_subject.strip()
                    else " [does not match deploy candidate]"
                )
        print(
            f"[{svc.name}] status={result.outcome} title={title!r} elapsed={result.elapsed_seconds:.1f}s{match_note}",
            file=out,
            flush=True,
        )
        if result.outcome != WaitOutcome.DONE:
            all_ok = False
            other_failure = True
            disk_err = detect_disk_space_failure(result.deployment)
            if disk_err:
                print(
                    f"[{svc.name}] FALHA DE DISCO NO VPS: O build falhou por falta de espaço em disco no VPS CX23. "
                    f"Assinatura detectada: '{disk_err.strip()}'. "
                    "Causa raiz: esgotamento em /var/cache/apt/archives ou Docker builder cache. "
                    "Limpeza de emergencia executada automaticamente; rode o redeploy novamente.",
                    file=err,
                    flush=True,
                )
                _run_hygiene("on-disk-failure", force=True)

    if darkhub_selected and any(svc.name.lower() == "darkhub" for svc in triggered):
        if wait_for_darkhub_sha(
            image_sha or "", health=health_client or fetch_darkhub_health, timeout=args.timeout,
            interval=args.poll_interval, sleep_fn=sleep_fn, clock_fn=clock_fn,
        ):
            print(f"[NODE SYNC] VPS: converged sha={image_sha}", file=out, flush=True)
        else:
            recovered = False
            if joined_darkhub:
                # USR-207: a joined autoDeploy can finish "done" while the VPS keeps an older sha
                # (it built the previous push). Retrigger once with the exact expected sha.
                print("[NODE SYNC] VPS: joined deploy ended on a divergent sha; retriggering once (USR-207)", file=out, flush=True)
                try:
                    dh = next(x for x in triggered if x.name.lower() == "darkhub")
                    payload = fetch_service_status(transport, dh)
                    base = latest_deployment(payload)
                    with _deploy_pin_lock():
                        if consult_image and expected_sha and image_sha and image_sha != expected_sha:
                            validate_selected_image_pin(expected_sha, image_sha)
                        _start_darkhub(dh, payload)
                    if not is_bluegreen(payload.get("composeFile"), env):
                        wait_for_service(transport, dh, base, args.timeout,
                                         poll_interval_seconds=args.poll_interval,
                                         sleep_fn=sleep_fn, clock_fn=clock_fn)
                    recovered = wait_for_darkhub_sha(
                        image_sha or "", health=health_client or fetch_darkhub_health, timeout=args.timeout,
                        interval=args.poll_interval, sleep_fn=sleep_fn, clock_fn=clock_fn,
                    )
                except (DokployUsageError, BlueGreenError, StopIteration) as exc:
                    print(f"[NODE SYNC] VPS: recovery retrigger failed: {exc}", file=err, flush=True)
            if recovered:
                print(f"[NODE SYNC] VPS: converged sha={image_sha} (after recovery)", file=out, flush=True)
            else:
                print(f"[NODE SYNC] VPS: divergent; /health did not report candidate sha={image_sha}", file=err, flush=True)
                all_ok = False
                other_failure = True
        try:
            h_data = (health_client or (lambda: fetch_darkhub_health(DARKHUB_HEALTH_DISK_URL)))()
            if "disk_percent" in h_data:
                from core.infra.vps_cleanup import check_vps_disk_and_alert

                disk_pct = float(h_data["disk_percent"])
                if check_vps_disk_and_alert(disk_pct):
                    print(f"[ALERTA INFRA] VPS CX23 disk usage is high: {disk_pct}% (> 85.0%)", file=err, flush=True)
        except Exception:
            pass
    if all_ok:
        _run_hygiene("post-deploy")

    # A completed Dokploy job is not evidence that all running nodes use main.
    # Converge and verify the three execution nodes (Notebook ff-only when
    # clean on main, Desktop update+restart, VPS = the deploy just done). The
    # sync must not trigger another redeploy, and node_sync's own redeploy
    # passes --skip-node-sync, so there is no re-entry loop.
    # USR-196/USR-222: o backup pos-deploy depende so da convergencia da VPS (deploy + /health +
    # titulo do commit), nem da do Desktop nem da do Notebook. `backup_ok` espelha `all_ok` ate
    # aqui; so uma falha de VPS ainda o derruba -- Desktop e Notebook divergentes virao pendencia
    # explicita (desktop_pending / notebook_pending) sem bloquear o backup.
    backup_ok = all_ok
    desktop_pending: Optional[str] = None
    notebook_pending: Optional[str] = None
    if getattr(args, "skip_node_sync", False):
        print("[NODE SYNC] skipped (--skip-node-sync)", file=out, flush=True)
    elif expected_sha is None:
        # Non-code services have no deploy candidate to prove convergence against.
        # Do not let node_sync infer one from the moving origin/main ref, and do not
        # authorize a post-deploy VPS backup without candidate-bound evidence.
        print("[NODE SYNC] skipped: no immutable candidate SHA for this deployment", file=out, flush=True)
        backup_ok = False
    else:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from core.infra import node_sync

        sync_kwargs: Dict[str, Any] = {
            "desktop_url": env.get("DARKFAC_DESKTOP_URL") or node_sync.DESKTOP_URL,
            "vps_url": env.get("DARKFAC_VPS_HEALTH_URL") or node_sync.VPS_URL,
            "token": env.get("DARKFAC_WORKER_TOKEN"),
            "vps_redeploy": lambda: True,  # VPS was just deployed above; never redeploy again from here
            "clock": clock_fn,
            "sleep": sleep_fn,
            "notifier": make_safe_ops_notifier(ops_notifier),
            "expected_sha": expected_sha,
            "track_divergence": True,  # USR-562: sem isso node_sync_divergence.json nunca e escrito
            "disabled_hosts": {
                host.strip().casefold()
                for host in env.get("DARKFAC_FLEET_DISABLED_HOSTS", "").split(",")
                if host.strip()
            },
        }
        node_sync_dirty = False
        sync_report = node_sync.sync(**sync_kwargs)
        # USR-204: o /status do Telegram roda na VPS; publica o snapshot de convergencia no Hub (best effort).
        if not args.dry_run:
            _publish_convergence_best_effort(env, err)
        for node in sync_report.nodes:
            if (
                image_lag_action == deploy_classifier.ACTION_SKIP
                and node.name == "VPS"
                and node.state == "divergent"
                and image_sha
                and (node.git_sha or "").lower() == image_sha.lower()
            ):
                # USR-490: only tests/docs changed, so the VPS correctly keeps serving the live
                # published image; the candidate SHA never reaches it and that is not a divergence.
                node.state = "converged"
                node.reason = None
                print(f"[NODE SYNC] VPS: serves published image sha={image_sha} (no image change)", file=out, flush=True)
            if node.state == "converged":
                continue
            if node.state == "excluded":
                print(
                    f"[NODE SYNC] {node.name}: expected_sha={sync_report.expected_sha or '(unknown)'} "
                    f"state={node.state} reason={node.reason or 'disabled_by_policy'} "
                    f"target_sha={node.target_sha or sync_report.expected_sha or '(unknown)'}",
                    file=out,
                    flush=True,
                )
                continue
            all_ok = False
            if node.name == "Desktop":
                # USR-196: o backup da VPS nao depende do Desktop; a divergencia vira pendencia explicita.
                desktop_pending = node.reason or "(none)"
            elif node.name == "Notebook" and not getattr(node, "blocks_backup", True):
                # USR-222: o checkout compartilhado do Notebook esta em outra branch por uma sessao
                # paralela de outro ticket (nao uma arvore suja na propria main); isso nao e evidencia
                # de que o deploy em si divergiu, so vira pendencia explicita, sem derrubar o backup da
                # VPS. Um Notebook genuinamente sujo/divergente em `main` (dirty/ahead/diverged) continua
                # derrubando o backup, como antes.
                notebook_pending = node.reason or "(none)"
            else:
                backup_ok = False
            if node.name in ("Desktop", "Notebook"):
                # Worker checkout lagging, busy or offline: production is judged by the VPS, so this
                # is a node pending (exit 3), never a failed deploy. Exit 1 here froze the fleet.
                node_sync_dirty = True
                if sync_report.expected_sha and not args.dry_run:
                    # Name the lagging node for the dispatcher's deferral (it read "unknown" on 07/12).
                    node_sync.record_pending_convergence(
                        node.name, sync_report.expected_sha, f"{node.state}: {node.reason or '(none)'}"
                    )
            else:
                other_failure = True
            print(
                f"[NODE SYNC] {node.name}: {node.state} "
                f"sha={node.git_sha or '(unknown)'} expected={sync_report.expected_sha or '(unknown)'} "
                f"reason={node.reason or '(none)'}",
                file=err,
                flush=True,
            )
        # A backup is evidence about the deployed VPS. Excluded VPS policy is not
        # convergence and cannot satisfy that prerequisite.
        vps_status = next((node for node in sync_report.nodes if node.name == "VPS"), None)
        if vps_status is None or vps_status.state != "converged":
            # Divergent, unknown, offline or policy-excluded VPS is not convergence.
            backup_ok = False
            all_ok = False
    for svc in triggered:
        if svc.name.lower() in CODE_BEARING_SERVICES:
            service_sha = image_sha or expected_sha
            if not service_sha:
                runtime_ok, runtime_evidence, runtime_reason = (
                    False, _missing_cloud_runtime_evidence(), "no immutable image SHA"
                )
            else:
                try:
                    container_payload = transport("GET", "/api/docker.getContainers", None)
                    runtime_ok, runtime_evidence, runtime_reason = verify_cloud_runtime_containers(
                        container_payload, service_sha
                    )
                except Exception:
                    runtime_ok, runtime_evidence, runtime_reason = (
                        False, _missing_cloud_runtime_evidence(), "docker.getContainers request failed"
                    )
                if not runtime_evidence:
                    runtime_evidence = _missing_cloud_runtime_evidence()
            for item in runtime_evidence:
                print(
                    f"[RUNTIME IMAGE] service={item['service']} container={item.get('container', item['service'])} "
                    f"image={item['image']} "
                    f"state={item['state']} health={item['health']} expected_sha={service_sha or '(unknown)'}",
                    file=out if runtime_ok else err,
                    flush=True,
                )
            if runtime_ok:
                print(
                    f"[NODE SYNC] VPS service {svc.name}: running image SHA {service_sha} verified "
                    "(Dokploy container evidence)",
                    file=out,
                    flush=True,
                )
            else:
                all_ok = False
                backup_ok = False
                other_failure = True
                print(
                    f"[NODE SYNC] VPS service {svc.name}: runtime image not verified ({runtime_reason})",
                    file=err,
                    flush=True,
                )
        elif local_subject:
            result = next((r for r in completed if r.service.name == svc.name), None)
            title = result.deployment.title.splitlines()[0].strip() if result and result.deployment and result.deployment.title else ""
            service_subject = get_commit_subject(expected_sha) if expected_sha else local_subject
            if not service_subject or title != service_subject.strip():
                print(f"[{svc.name}] info: deploy title {title!r} is not a commit subject (not code-bearing; ignored)", file=out, flush=True)

    # Post-deploy check-main verification (USR-85 scope in USR-72)
    if getattr(args, "skip_check_main", False):
        print("[CHECK-MAIN] skipped (--skip-check-main)", file=out, flush=True)
    elif check_main_runner is not None:
        try:
            cm_code, cm_payload = run_check_main_bounded(check_main_runner)
            cm_state = cm_payload.get("state", "unknown") if isinstance(cm_payload, dict) else "unknown"
            print(f"[CHECK-MAIN] state={cm_state} code={cm_code} payload={json.dumps(cm_payload)}", file=out, flush=True)
        except Exception as exc:
            print(f"[CHECK-MAIN] failed: {exc}", file=err, flush=True)
    elif not getattr(args, "skip_node_sync", False) and not args.list and not args.dry_run:
        try:
            cm_code, cm_payload = run_check_main_bounded(default_check_main_runner)
            cm_state = cm_payload.get("state", "unknown") if isinstance(cm_payload, dict) else "unknown"
            print(f"[CHECK-MAIN] state={cm_state} code={cm_code} payload={json.dumps(cm_payload)}", file=out, flush=True)
        except Exception as exc:
            print(f"[CHECK-MAIN] failed: {exc}", file=err, flush=True)

    if getattr(args, "skip_backup", False):
        print("[BACKUP] skipped: --skip-backup flag provided", file=out, flush=True)
    elif not backup_ok:
        print("[BACKUP] skipped: deploy did not converge (all_ok is False)", file=out, flush=True)
    else:
        if desktop_pending is not None:
            print(
                "[BACKUP] VPS converged; running post-deploy backup despite pending Desktop convergence (USR-196)",
                file=out,
                flush=True,
            )
        if notebook_pending is not None:
            print(
                "[BACKUP] VPS converged; running post-deploy backup despite pending Notebook convergence (USR-222)",
                file=out,
                flush=True,
            )
        try:
            print("\n[AUTONOMOUS POST-DEPLOY BACKUP] Executing 3-tier backup & restore drill...", file=out, flush=True)
            runner = backup_runner or default_backup_runner
            summary = runner(project_id="darkfac")
            drill_v = summary.get("drill_verified", False) if isinstance(summary, dict) else True
            snap_id = summary.get("snapshot_id", "done") if isinstance(summary, dict) else "done"
            print(f"[BACKUP] ran: snapshot={snap_id}, drill_verified={drill_v}", file=out, flush=True)
            print(f"[AUTONOMOUS POST-DEPLOY BACKUP] Done: snapshot={snap_id}, drill_verified={drill_v}\n", file=out, flush=True)
        except Exception as exc:
            print(f"[BACKUP] failed: {exc}", file=err, flush=True)
            print(f"[AUTONOMOUS POST-DEPLOY BACKUP] Warning: autonomous backup cycle failed: {exc}", file=err, flush=True)

    if desktop_pending is not None:
        # Exit code decision (USR-196): permanece != 0 enquanto qualquer no divergir (all_ok False), mesmo que o
        # backup da VPS tenha rodado; o Desktop e declarado pendencia explicita para nao ser esquecido.
        print(
            f"[PENDING] Desktop divergent: {desktop_pending}; VPS backup "
            f"{'attempted' if backup_ok and not getattr(args, 'skip_backup', False) else 'not attempted'}; "
            "retry convergence with: python -m core.infra.node_sync retry (cwd C:\\dev\\DarkFac)",
            file=err,
            flush=True,
        )
    if notebook_pending is not None:
        # USR-222: o checkout compartilhado do Notebook pode estar em outra branch de outra sessao;
        # isso e uma pendencia de higiene do checkout, nao motivo para pular o backup da VPS.
        print(
            f"[PENDING] Notebook divergent: {notebook_pending}; VPS backup "
            f"{'attempted' if backup_ok and not getattr(args, 'skip_backup', False) else 'not attempted'}; "
            "retry convergence with: python -m core.infra.node_sync retry (cwd C:\\dev\\DarkFac)",
            file=err,
            flush=True,
        )
    if all_ok:
        return EXIT_OK
    if node_sync_dirty and not other_failure:
        return EXIT_NODE_DIRTY
    return EXIT_DEPLOY_FAILED


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Dict[str, str]] = None,
    registry_reader: Callable[[str], Optional[str]] = _read_windows_user_env,
    transport_factory: Optional[Callable[[str, str], Transport]] = None,
    health_client: Optional[Callable[[], Dict[str, Any]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    backup_runner: Optional[Callable[..., Any]] = None,
    check_main_runner: Optional[Callable[[], Tuple[int, Dict[str, Any]]]] = None,
    disk_hygiene_runner: Optional[Callable[..., Dict[str, Any]]] = None,
    ops_notifier: Optional[Callable[[str], bool]] = None,
    ghcr_probe: Optional[GhcrManifestProbe] = None,
    bluegreen_runner: Optional[Callable[..., Any]] = None,
    stdout: Any = None,
    stderr: Any = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    env = dict(os.environ) if env is None else dict(env)

    if hasattr(out, "reconfigure"):
        try:
            out.reconfigure(line_buffering=True)
        except Exception:
            pass
    if hasattr(err, "reconfigure"):
        try:
            err.reconfigure(line_buffering=True)
        except Exception:
            pass

    try:
        return _run_main(
            argv=argv,
            env=env,
            registry_reader=registry_reader,
            transport_factory=transport_factory,
            health_client=health_client,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
            backup_runner=backup_runner,
            check_main_runner=check_main_runner,
            out=out,
            err=err,
            disk_hygiene_runner=disk_hygiene_runner,
            ops_notifier=ops_notifier,
            ghcr_probe=ghcr_probe,
            bluegreen_runner=bluegreen_runner,
        )
    except DokployUsageError as exc:
        print(str(exc), file=err, flush=True)
        payload = {"error": str(exc), "error_type": "DokployUsageError", "exit_code": EXIT_USAGE_ERROR}
        print(f"[STRUCTURED_ERROR] {json.dumps(payload)}", file=err, flush=True)
        return EXIT_USAGE_ERROR
    except Exception as exc:
        print(f"Redeploy failed: {exc}", file=err, flush=True)
        payload = {"error": str(exc), "error_type": type(exc).__name__, "exit_code": EXIT_DEPLOY_FAILED}
        print(f"[STRUCTURED_ERROR] {json.dumps(payload)}", file=err, flush=True)
        return EXIT_DEPLOY_FAILED


EXIT_DEPLOY_BUSY = 75


def main_serialized() -> int:
    """One deploy at a time per host: the fleet dispatcher and a manual run share this lock.

    Two concurrent runs raced the blue-green colour probes on 07/12 and one of them exited 1.
    """
    from core.demands.store import DemandsLockTimeout, _PathMutex
    from core.paths import state_root

    try:
        with _PathMutex(state_root() / "runs" / "deploy", timeout=0.1):
            return main()
    except DemandsLockTimeout:
        print("[DEPLOY] outro deploy em andamento neste host; rode de novo quando ele terminar",
              file=sys.stderr, flush=True)
        return EXIT_DEPLOY_BUSY


if __name__ == "__main__":
    sys.exit(main_serialized())
