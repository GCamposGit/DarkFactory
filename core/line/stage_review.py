"""Cross-family review stage for the DarkFac production line (HF-27-05).

Implements the "Review" section of `docs/handoffs/production-line/HF-27-05.md`:

1. Computes `git diff origin/<default>...HEAD` for the run's branch.
   The prompt carries that diff in full. The same bytes are written to
   `candidate.diff` in the tree the reviewer reads, and every changed
   path is listed so the reviewer can open the files.
2. Runs a read-mode agent from a *different family* than the one recorded
   in `progress.json` (written by `core.line.stage_build.DevelopmentStage`),
   via `core.line.routing.pick(stage="review", ...)`'s
   `other_family_than_development` cascade rule.
3. Parses the agent's JSON verdict (`approve` or `changes_required`) and
   commits `review-<n>.md`. `changes_required` maps to `retry` (back to
   development) up to `run_caps.review_rounds` (default 2). If the next
   independent review still requires changes, the run fails with a structured
   cause instead of silently approving or looping.

All round state lives in `.darkfac/runs/<run_id>/review_state.json` on the
run's branch, so review is resumable and idempotent exactly like
development: replaying an already-resolved round returns its recorded
outcome without invoking the agent again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Literal, NamedTuple, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from core.line import workspace
from core.line.agent_cli import (
    AgentRequest,
    AgentResult,
    _OPENROUTER_MAX_TOKENS,
    redact_secrets,
    run_agent,
)
from core.line.recovery_receipt import implementation_families, review_capabilities, review_context
from core.line.review_cascade import ADVERSARIAL_PROMPT, select_review_route
from core.line.review_payload import (
    ReviewPayload,
    build_review_payload,
    context_blocks_review,
    render_paid_context,
)
from core.line.route_wait import RouteWaiter
from core.line.routing import (
    RoutingConfig,
    harness_cli_pin,
    load_routing_config,
    pick,
    quota_remaining_percent,
    record_result,
)
from core.line.stage_build import fill_template
from core.line.workspace import RunWorkspace
from core.models.audit import ExecutionSample, record_execution_sample, reported_context_tokens
from core.models.review_benchmark import observe_measured_review
from core.projects.models import ProjectDescriptor
from core.workflow.control_contracts import StageResult

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
_PROMPTS_DIR = REPO_ROOT / "core" / "line" / "prompts"

_DEFAULT_HOST_CAPS: tuple[str, ...] = (
    "harness:claude",
    "harness:codex",
    "harness:grok",
    "harness:antigravity",
)

# The run's own context files (logs, reviews, progress) are not product code.
_DIFF_PATHSPEC = (".", ":(exclude).darkfac/runs")
_CANDIDATE_DIFF_NAME = "candidate.diff"


class _ReviewFacts(NamedTuple):
    """One review call bound to the ticket route and the candidate it judged."""

    run_id: str
    round_num: int
    harness: str
    implementing_harness: Optional[str]
    complexity: Optional[str]
    result: AgentResult
    context_sha256: str
    context_bytes: int
    expected_model: Optional[str]
    expected_effort: Optional[str]
    candidate_digest: Optional[str]
_REVIEW_CONTEXT_FILES = ("SPEC.md", "tickets.json")

_FALLBACK_REVIEW_TEMPLATE = """\
Voce e um revisor independente de codigo da DarkFac, de familia diferente de quem
implementou esta mudanca. Responda apenas com um objeto JSON no formato:
{{"verdict": "approve" ou "changes_required",
  "blocking": [{{"file": "...", "line": 0, "issue": "...", "fix": "..."}}],
  "non_blocking": [{{"file": "...", "line": 0, "issue": "...", "fix": "..."}}]}}

So marque como bloqueante: bug de correcao, teste que nao testa o aceite,
requisito do ticket nao atendido, ou quebra de contrato.

Julgue a arvore final (o diff), nao o processo. NAO e bloqueante, e vai em
`non_blocking`: a ordem em que o trabalho foi feito, a falta de uma execucao
"red" registrada ou de falha intencional previa, o historico de commits, ou
qualquer criterio de aceite sobre PROCESSO (registrar falha inicial, rodar
algo em estado antigo). Nunca peca ao autor para quebrar o codigo, reverter uma
constante ou reescrever historico para provar um teste: se o comportamento e os
testes presentes atendem o aceite e a validacao esta verde, aprove.

A SPEC e os tickets (com criterios de aceite) estao em `{context_dir}/SPEC.md`
e `{context_dir}/tickets.json` neste repositorio; leia-os antes de julgar.

O diff integral desta rodada tem {diff_bytes} bytes e sha256 {diff_sha256}.
Os mesmos bytes estao em `{context_dir}/candidate.diff` nesta worktree.
Leia esse arquivo por completo e abra cada arquivo alterado antes de julgar.
A lista abaixo e so um indice. O bloco Diff integral e o `git diff` completo:
nenhuma linha foi omitida e nada foi substituido por um aviso de tamanho.

## Arquivos alterados
{changed_files}

## Diff integral (rodada {round_num})
{diff_text}
"""


class ReviewFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file: str = ""
    line: Optional[int] = None
    issue: str = ""
    fix: str = ""


class ReviewVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approve", "changes_required"]
    blocking: list[ReviewFinding] = Field(default_factory=list)
    non_blocking: list[ReviewFinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def _reject_approval_with_blockers(self) -> "ReviewVerdict":
        if self.verdict == "approve" and self.blocking:
            raise ValueError("approve cannot include blocking findings")
        return self


class ReviewRound(BaseModel):
    round: int
    verdict: str
    sha: Optional[str] = None
    forced: bool = False
    # USR-171: binding of the verdict to the reviewed candidate and review policy.
    candidate_digest: Optional[str] = None
    policy_digest: Optional[str] = None
    # USR-488: cascade level, model, persona and reason of the reviewer that produced this round.
    route: Optional[dict] = None


# Same name as `core.line.stages.VERDICT_FILE` (stages imports this module, so no import back).
VERDICT_FILE = "review_verdict.json"
_TICKET_RUN_ID = re.compile(r"^USR-\d+$", re.IGNORECASE)
_PAID_REVIEW_HARNESS = "openrouter"
# Cancellation and owner stops stay on the route that produced them. Every other agent
# failure is infrastructure: drop that route and try the next compatible one (USR-512).
_KEEP_ROUTE_ERRORS = frozenset({"cancelled", "protected_path", "self_modification"})


class ReviewState(BaseModel):
    rounds: list[ReviewRound] = Field(default_factory=list)
    agent_error_streak: int = 0
    # USR-328: harnesses whose review hit the deadline without a verdict; the next pick skips them.
    timed_out_harnesses: list[str] = Field(default_factory=list)
    # USR-426: invalid structured output is scoped to the exact candidate and review policy.
    invalid_response_routes: list[dict[str, str]] = Field(default_factory=list)
    # USR-512: infrastructure failures are scoped the same way, one harness/model pair at a time.
    failed_routes: list[dict[str, str]] = Field(default_factory=list)
    # USR-537: a Grok progress envelope is a real delivery, but not a final verdict.
    incomplete_response_routes: list[dict[str, str]] = Field(default_factory=list)


def _load_prompt_template(name: str, fallback: str) -> str:
    """Read `core/line/prompts/<name>` if HF-27-04 has landed it; else use `fallback`."""
    candidate = _PROMPTS_DIR / name
    if candidate.is_file():
        try:
            return candidate.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("Failed to read prompt template %s (%s); using fallback", candidate, exc)
    return fallback


def _read_progress_harness(ws: RunWorkspace) -> Optional[str]:
    path = workspace.context_dir(ws) / "progress.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, dict):
        harness = data.get("harness")
        return str(harness) if harness else None
    return None


def _load_review_state(ws: RunWorkspace) -> ReviewState:
    path = workspace.context_dir(ws) / "review_state.json"
    if not path.is_file():
        return ReviewState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ReviewState()
    try:
        return ReviewState.model_validate(raw)
    except ValidationError:
        return ReviewState()


def _write_review_state(ws: RunWorkspace, state: ReviewState) -> None:
    workspace.write_context(ws, "review_state.json", state.model_dump_json(indent=2))


def _review_budget_exhausted(
    ws: RunWorkspace, state: ReviewState, cur_candidate: str, max_rounds: int,
) -> bool:
    """True when ``review_rounds`` ran out for the current candidate.

    If the code changed after the budget ran out (gate self-correction, rebase, coordinator
    fix), the exhausted ``changes_required`` round is invalidated so exactly one fresh review
    of the current candidate runs; a second ``changes_required`` exhausts again. Without this
    a held ticket never leaves REVIEW once its candidate moves.
    """
    last = state.rounds[-1] if state.rounds else None
    if last is None or last.verdict == "invalidated" or len(state.rounds) <= max_rounds:
        return False
    if last.verdict == "changes_required" and last.candidate_digest and last.candidate_digest != cur_candidate:
        logger.warning("Review budget exhausted on another candidate (round %s); reviewing once", last.round)
        last.verdict = "invalidated"
        _write_review_state(ws, state)
        return False
    return True


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _diff_args(default_branch: str, *extra: str) -> list[str]:
    return ["diff", *extra, f"origin/{default_branch}...HEAD", "--", *_DIFF_PATHSPEC]


def _get_diff(ws: RunWorkspace, default_branch: str) -> str:
    """Full `git diff origin/<default>...HEAD`. Never a summary and never truncated."""
    proc = workspace._run_git(_diff_args(default_branch), cwd=ws.path, check=False)
    return proc.stdout or ""


def _changed_paths(ws: RunWorkspace, default_branch: str) -> list[str]:
    """Repo-relative paths in the same diff the reviewer receives."""
    proc = workspace._run_git(
        _diff_args(default_branch, "--name-only"), cwd=ws.path, check=False
    )
    if getattr(proc, "returncode", 0) != 0:
        return []
    return [line.strip().replace("\\", "/") for line in (proc.stdout or "").splitlines() if line.strip()]


def _review_context_dir(git_ws: RunWorkspace, run_id: str) -> Path:
    """Directory the reviewer can open from its cwd (the candidate worktree)."""
    return git_ws.path / ".darkfac" / "runs" / run_id


def _same_file(left: Path, right: Path) -> bool:
    try:
        return left.is_file() and right.is_file() and left.resolve() == right.resolve()
    except OSError:
        return False


def _stage_bytes(path: Path, content: bytes) -> tuple[Path, Optional[bytes]]:
    """Write ``content`` and remember the previous bytes so the tree can be restored."""
    previous = path.read_bytes() if path.is_file() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path, previous


def _restore_staged(staged: list[tuple[Path, Optional[bytes]]]) -> None:
    """Put staged paths back. A path that did not exist is removed."""
    for path, previous in reversed(staged):
        try:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(previous)
        except OSError as exc:
            logger.warning("Could not restore review input %s (%s)", path, exc)


def _materialize_review_sources(
    git_ws: RunWorkspace,
    artifact_ws: RunWorkspace,
    run_id: str,
    diff_text: str,
) -> list[tuple[Path, Optional[bytes]]]:
    """Put the full diff, SPEC and tickets where the reviewer (cwd = candidate tree) can read them.

    Delivery keeps those files outside the worktree. The line keeps them in the
    worktree already; the same path is left untouched. Every write is restored
    after the reviewer returns so the candidate tree does not stay dirty.
    """
    directory = _review_context_dir(git_ws, run_id)
    staged = [_stage_bytes(directory / _CANDIDATE_DIFF_NAME, diff_text.encode("utf-8"))]
    source_dir = workspace.context_dir(artifact_ws)
    for name in _REVIEW_CONTEXT_FILES:
        src = source_dir / name
        dest = directory / name
        if not src.is_file() or _same_file(src, dest):
            continue
        try:
            payload = src.read_bytes()
        except OSError as exc:
            logger.warning("Could not copy review context %s (%s)", src, exc)
            continue
        staged.append(_stage_bytes(dest, payload))
    return staged


def _diff_payload(stdout: object) -> Optional[bytes]:
    """UTF-8 bytes of a successful diff.

    ``None`` and ``""`` are an empty diff and stay computable. Any other
    non-text value cannot be hashed, so the digest stays unavailable.
    """
    if stdout is None:
        return b""
    if isinstance(stdout, str):
        return stdout.encode("utf-8")
    if isinstance(stdout, bytes):
        return stdout
    if isinstance(stdout, bytearray):
        return bytes(stdout)
    return None


def _candidate_digest(ws: RunWorkspace, default_branch: str) -> Optional[str]:
    """sha256 of the full (never summarized) candidate diff; None when it cannot be computed."""
    proc = workspace._run_git(
        ["diff", f"origin/{default_branch}...HEAD", "--", *_DIFF_PATHSPEC], cwd=ws.path, check=False
    )
    if getattr(proc, "returncode", 0) != 0:
        return None
    payload = _diff_payload(getattr(proc, "stdout", None))
    if payload is None:
        return None
    return hashlib.sha256(payload).hexdigest()


def _policy_digest(routing_config: RoutingConfig) -> str:
    """sha256 of the review policy: round cap, review route and prompt template."""
    route = routing_config.stages.get("review")
    material = {
        "review_rounds": routing_config.run_caps.review_rounds,
        "route": route.model_dump(mode="json") if route is not None else None,
        "template": _load_prompt_template("review.md", _FALLBACK_REVIEW_TEMPLATE),
    }
    blob = json.dumps(material, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def approval_binding_valid(
    rnd: ReviewRound, candidate_digest: Optional[str], policy_digest: Optional[str]
) -> bool:
    """Fail-closed: an approval is reusable only for the same candidate and policy digests."""
    return bool(
        candidate_digest
        and policy_digest
        and rnd.candidate_digest == candidate_digest
        and rnd.policy_digest == policy_digest
    )


def _render_review_md(round_num: int, verdict: ReviewVerdict) -> str:
    lines = [f"# Review round {round_num}", "", f"Verdict: {verdict.verdict}"]
    if verdict.blocking:
        lines.append("")
        lines.append("## Bloqueantes")
        for item in verdict.blocking:
            lines.append(f"- `{item.file}:{item.line}` — {item.issue} (fix: {item.fix})")
    if verdict.non_blocking:
        lines.append("")
        lines.append("## Nao-bloqueantes")
        for item in verdict.non_blocking:
            lines.append(f"- `{item.file}:{item.line}` — {item.issue} (fix: {item.fix})")
    lines.append("")
    return "\n".join(lines)


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate JSON object keys instead of silently trusting the last value."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _parse_verdict_with_reason(text: str) -> tuple[Optional[ReviewVerdict], str]:
    """Parse one verdict and return a stable diagnostic reason when it is invalid."""
    try:
        raw = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError:
        return None, "json_decode_error"
    except ValueError as exc:
        if "duplicate JSON key" in str(exc):
            return None, "duplicate_key"
        return None, "json_value_error"
    if not isinstance(raw, dict):
        return None, "schema_validation_error"
    try:
        return ReviewVerdict.model_validate(raw), ""
    except ValidationError:
        return None, "schema_validation_error"


def _parse_verdict(text: str) -> Optional[ReviewVerdict]:
    """Parse exactly one JSON verdict object; prose, fences and duplicate keys fail closed."""
    return _parse_verdict_with_reason(text)[0]


def _review_ticket_id(run_id: str) -> Optional[str]:
    """``run_id`` when it is a ticket, otherwise ``DARKFAC_TICKET_ID``. No id stays null."""
    text = run_id.strip()
    if _TICKET_RUN_ID.fullmatch(text):
        return text.upper()
    env = os.environ.get("DARKFAC_TICKET_ID", "").strip()
    return env or None


def _review_ticket_complexity(ws: RunWorkspace, ticket_id: Optional[str]) -> Optional[str]:
    """Read the planning-declared complexity for this ticket; never infer a tier."""
    if not ticket_id:
        return None
    path = workspace.context_dir(ws) / "tickets.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rows = payload.get("tickets") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and str(row.get("id", "")).upper() == ticket_id.upper():
            value = row.get("complexity")
            return value.strip().lower() if isinstance(value, str) and value.strip() else None
    return None


def _compose_review_prompt(
    ws: RunWorkspace, harness: str, template_prompt: str, payload: ReviewPayload,
) -> str:
    """Filesystem reviewers keep today's prompt. OpenRouter carries the sanitized SPEC once."""
    if harness != _PAID_REVIEW_HARNESS:
        return template_prompt + review_context(ws)
    body = template_prompt + review_context(ws, skip=("SPEC.md",)) + render_paid_context(payload)
    return redact_secrets(body)


def _output_truncated(result: AgentResult) -> bool:
    """OpenRouter output that hit the token ceiling or stopped for length."""
    if (result.harness or "").lower() != _PAID_REVIEW_HARNESS:
        return False
    if result.truncated:
        return True
    if (result.finish_reason or "").strip().lower() == "length":
        return True
    raw = (result.usage or {}).get("completion_tokens")
    try:
        completion = int(raw)
    except (TypeError, ValueError):
        return False
    return completion >= _OPENROUTER_MAX_TOKENS


def _scoped_routes(routes: list[dict[str, str]], candidate: str, policy: str) -> list[dict[str, str]]:
    """Routes recorded for this candidate and review policy only."""
    return [
        item for item in routes
        if item.get("candidate_digest") == candidate and item.get("policy_digest") == policy
    ]


def _activate_exclusions(state: ReviewState, candidate: str, policy: str) -> bool:
    """Drop exclusions from another candidate or policy. True when the state changed."""
    invalid = _scoped_routes(state.invalid_response_routes, candidate, policy)
    failed = _scoped_routes(state.failed_routes, candidate, policy)
    incomplete = _scoped_routes(state.incomplete_response_routes, candidate, policy)
    changed = (
        invalid != state.invalid_response_routes
        or failed != state.failed_routes
        or incomplete != state.incomplete_response_routes
    )
    state.invalid_response_routes = invalid
    state.failed_routes = failed
    state.incomplete_response_routes = incomplete
    return changed


def _remember_route(
    routes: list[dict[str, str]],
    *,
    harness: str,
    model: Optional[str],
    candidate: str,
    policy: str,
) -> None:
    record = {"harness": harness, "candidate_digest": candidate, "policy_digest": policy}
    if model:
        record["model"] = model
    if record not in routes:
        routes.append(record)


def _exclude_tokens(state: ReviewState, candidate: str, policy: str) -> list[Any]:
    """Harness names and `(harness, model)` pairs the next review pick must skip."""
    tokens: list[Any] = []
    seen: set[Any] = set()

    def add(token: Any) -> None:
        key = token if isinstance(token, str) else (str(token[0]), token[1])
        if key in seen:
            return
        seen.add(key)
        tokens.append(token)

    for name in state.timed_out_harnesses:
        add(name)
    for item in _scoped_routes(state.invalid_response_routes, candidate, policy):
        if item.get("harness"):
            add(item["harness"])
    for item in _scoped_routes(state.failed_routes, candidate, policy):
        harness = item.get("harness") or ""
        if not harness:
            continue
        model = item.get("model") or ""
        add((harness, model) if model else harness)
    for item in _scoped_routes(state.incomplete_response_routes, candidate, policy):
        harness = item.get("harness") or ""
        model = item.get("model") or ""
        if harness:
            add((harness, model) if model else harness)
    return tokens


def _route_blocked(route: Any, tokens: list[Any]) -> bool:
    """True when this cascade result is a route already excluded for the candidate."""
    if route.harness in tokens:
        return True
    return any(
        isinstance(token, tuple) and token[0] == route.harness and token[1] == route.model
        for token in tokens
    )


def _record_invalid_response(ws: RunWorkspace, *, harness: str, text: str, reason: str) -> None:
    """Persist a bounded, sanitized diagnostic without retaining the raw response."""
    encoded = text.encode("utf-8", errors="replace")
    diagnostic = {
        "harness": harness,
        "reason": reason,
        "size_bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "sanitized_excerpt": redact_secrets(text)[:500],
    }
    workspace.write_context(
        ws,
        "review_invalid_response.json",
        json.dumps(diagnostic, ensure_ascii=False, sort_keys=True, indent=2),
    )
    logger.warning(
        "Review returned an invalid structured response (harness=%s, reason=%s, size_bytes=%d, sha256=%s)",
        diagnostic["harness"], diagnostic["reason"], diagnostic["size_bytes"], diagnostic["sha256"],
    )


class ReviewStage:
    """Runs an independent-family, read-mode review of the run's diff."""

    def __init__(
        self,
        *,
        run_agent_func: Callable[[AgentRequest], AgentResult] = run_agent,
        pick_func: Callable[..., Optional[tuple[str, Optional[str]]]] = pick,
        host_caps: list[str] | tuple[str, ...] = _DEFAULT_HOST_CAPS,
        routing_config: Optional[RoutingConfig] = None,
        agent_timeout_s: int = 1800,
        route_waiter: Optional[RouteWaiter] = None,
    ) -> None:
        self.run_agent_func = run_agent_func
        self.pick_func = pick_func
        self.host_caps = list(host_caps)
        self.routing_config = routing_config or load_routing_config()
        self.agent_timeout_s = agent_timeout_s
        self.route_waiter = route_waiter or RouteWaiter()

    def _invoke_reviewer(
        self,
        ws: RunWorkspace,
        git_ws: RunWorkspace,
        run_id: str,
        default_branch: str,
        round_num: int,
        harness: str,
        model: Optional[str],
        complexity: Optional[str] = None,
        persona_prompt: str = "",
    ) -> tuple[AgentResult, str, int] | StageResult:
        """Build the prompt, refuse a missing SPEC or tickets, and call the reviewer."""
        diff_text = _get_diff(git_ws, default_branch)
        changed = _changed_paths(git_ws, default_branch)
        payload = build_review_payload(git_ws.path, workspace.context_dir(ws), changed)
        if context_blocks_review(payload):
            logger.warning(
                "Review context unavailable for %s (%s)", run_id, ",".join(payload.reasons),
            )
            return StageResult(
                outcome="failed", cause_code="review_context_unavailable", output_refs=[],
            )
        template = _load_prompt_template("review.md", _FALLBACK_REVIEW_TEMPLATE)
        prompt = persona_prompt + _compose_review_prompt(
            ws,
            harness,
            fill_template(
                template,
                round_num=str(round_num),
                diff_text=diff_text,
                context_dir=f".darkfac/runs/{run_id}",
                diff_bytes=str(_utf8_len(diff_text)),
                diff_sha256=hashlib.sha256(diff_text.encode("utf-8")).hexdigest(),
                changed_files="\n".join(f"- `{path}`" for path in changed) or "- (nenhum)",
            ),
            payload,
        )
        staged_inputs = _materialize_review_sources(git_ws, ws, run_id, diff_text)
        cli_model, pinned_effort = harness_cli_pin(
            harness, model, stage="review", config=self.routing_config, complexity=complexity,
        )
        try:
            result = self.run_agent_func(
                AgentRequest(
                    prompt=prompt,
                    cwd=git_ws.path,
                    mode="read",
                    harness=harness,
                    model=cli_model,
                    effort=pinned_effort,
                    timeout_s=self.agent_timeout_s,
                    output_schema=ReviewVerdict.model_json_schema(),
                    ticket_id=_review_ticket_id(run_id),
                )
            )
            prompt_bytes = prompt.encode("utf-8")
            return result, hashlib.sha256(prompt_bytes).hexdigest(), len(prompt_bytes)
        finally:
            _restore_staged(staged_inputs)

    def _select_route(
        self,
        ws: RunWorkspace,
        *,
        implementing_harness: Optional[str],
        excluded: list[Any],
    ) -> Any:
        return select_review_route(
            self.pick_func,
            self.host_caps,
            independent_caps=review_capabilities(ws, self.host_caps),
            implementing_harness=implementing_harness,
            families=implementation_families(ws, implementing_harness),
            exclude=excluded,
            openrouter_fallbacks=("review.openrouter", "distill.openrouter"),
            config=self.routing_config,
        )

    def _compatible_next(
        self,
        ws: RunWorkspace,
        *,
        implementing_harness: Optional[str],
        excluded: list[Any],
    ) -> Any:
        """Next cascade route that is not already excluded for this candidate."""
        route = self._select_route(ws, implementing_harness=implementing_harness, excluded=excluded)
        if route is None or not _route_blocked(route, excluded):
            return route
        if route.harness in excluded:
            return None
        wider = [*excluded, route.harness]
        route = self._select_route(ws, implementing_harness=implementing_harness, excluded=wider)
        if route is None or _route_blocked(route, wider):
            return None
        return route

    def _retry_or_wait(
        self,
        project: ProjectDescriptor,
        run_id: str,
        *,
        ws: RunWorkspace,
        implementing_harness: Optional[str],
        excluded: list[Any],
        cause_for: Callable[[Any], str],
    ) -> StageResult:
        """Retry when another compatible route exists; otherwise a structured route wait."""
        nxt = self._compatible_next(
            ws, implementing_harness=implementing_harness, excluded=excluded,
        )
        if nxt is None:
            return self.route_waiter.no_route_result(
                "review", project, run_id, host_caps=self.host_caps,
                config=self.routing_config, mode="read",
                implementing_harness=implementing_harness, exclude=excluded,
            )
        return StageResult(outcome="retry", cause_code=cause_for(nxt), output_refs=[])

    @staticmethod
    def _record_review_attempt(
        ws: RunWorkspace,
        *,
        run_id: str,
        candidate_digest: str,
        result: AgentResult,
        context_sha256: str,
        context_bytes: int,
        structured_result: Optional[dict[str, Any]],
        failure: Optional[str] = None,
    ) -> None:
        """Persist measured provider output and the exact transported prompt binding."""
        context_dir = workspace.context_dir(ws)
        path = context_dir / "review_attempts.json"
        try:
            attempts = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
            if not isinstance(attempts, list):
                attempts = []
        except (OSError, json.JSONDecodeError):
            attempts = []
        attempts.append({
            "run_id": run_id,
            "ticket_id": _review_ticket_id(run_id),
            "candidate_digest": candidate_digest,
            "harness": result.harness,
            "model": result.model,
            "effort": result.effort,
            "duration_s": result.duration_s,
            "usage": result.usage,
            "cost_usd": result.cost_usd,
            "context_sha256": context_sha256,
            "context_bytes": context_bytes,
            "provider_ok": result.ok,
            "error_kind": result.error_kind,
            "truncated": _output_truncated(result),
            "structured_result": structured_result,
            "failure": failure,
        })
        workspace.write_context(ws, "review_attempts.json", json.dumps(attempts, indent=2))

    def _record_execution_sample(
        self,
        *,
        run_id: str,
        round_num: int,
        harness: str,
        implementing_harness: Optional[str],
        complexity: Optional[str],
        result: AgentResult,
        context_sha256: str,
        context_bytes: int,
        schema_valid: bool,
        real_delivery: bool,
        expected_model: Optional[str] = None,
        expected_effort: Optional[str] = None,
        candidate_digest: Optional[str] = None,
    ) -> None:
        """Observe a real review-agent call for the model-route auditor (USR-471 T1/T5).

        `schema_valid` distinguishes a malformed-but-real reply from a crash/timeout/truncation
        (`real_delivery=False`); a write failure here is logged and swallowed, never raised into
        the review outcome. Expected model and effort are the route pin, not the provider report.
        """
        ticket_id = _review_ticket_id(run_id)
        if not ticket_id:
            return
        try:
            sample = ExecutionSample(
                execution_id=f"{run_id}:review:{round_num}",
                ticket_id=ticket_id,
                stage="review",
                harness=harness,
                provider=result.provider,
                model_source=result.model_source,
                started_at=result.started_at,
                finished_at=result.finished_at,
                execution_parameters=result.execution_parameters,
                reported_model=result.model,
                complexity=complexity,
                implementing_harness=implementing_harness,
                quota_remaining_percent=quota_remaining_percent(harness),
                latency_ms=max(0, round(result.duration_s * 1000)),
                timeout_sec=float(self.agent_timeout_s),
                timed_out=result.error_kind == "timeout",
                cost_usd=result.cost_usd or 0.0,
                reported_context_tokens=reported_context_tokens(result.usage),
                context_sha256=context_sha256,
                context_bytes=context_bytes,
                reported_effort=result.effort,
                expected_model=expected_model,
                expected_effort=expected_effort,
                candidate_digest=candidate_digest,
                schema_valid=schema_valid,
                real_delivery=real_delivery,
                error_kind=result.error_kind,
                finish_reason=result.finish_reason,
            )
            record_execution_sample(sample, ticket_id=ticket_id)
        except Exception as exc:  # noqa: BLE001 - observation only, never blocks the stage
            logger.warning("model_audit: failed to record execution sample for %s: %s", ticket_id, exc)

    def _review_facts(
        self,
        run_id: str,
        round_num: int,
        harness: str,
        routed_model: Optional[str],
        implementing_harness: Optional[str],
        complexity: Optional[str],
        result: AgentResult,
        context_sha256: str,
        context_bytes: int,
        candidate_digest: Optional[str],
    ) -> _ReviewFacts:
        """Bind the call to the configured review pin and the candidate digest."""
        expected_model, expected_effort = harness_cli_pin(
            harness, routed_model, stage="review", config=self.routing_config, complexity=complexity,
        )
        return _ReviewFacts(
            run_id=run_id,
            round_num=round_num,
            harness=harness,
            implementing_harness=implementing_harness,
            complexity=complexity,
            result=result,
            context_sha256=context_sha256,
            context_bytes=context_bytes,
            expected_model=expected_model or routed_model or result.model,
            expected_effort=expected_effort,
            candidate_digest=candidate_digest,
        )

    def _observe_review_turn(
        self,
        ws: RunWorkspace,
        facts: _ReviewFacts,
        *,
        schema_valid: bool,
        real_delivery: bool,
        failure: Optional[str] = None,
        structured_result: Optional[dict[str, Any]] = None,
    ) -> None:
        """Record the attempt, the audit sample and one measured benchmark row."""
        self._record_review_attempt(
            ws,
            run_id=facts.run_id,
            candidate_digest=facts.candidate_digest or "",
            result=facts.result,
            context_sha256=facts.context_sha256,
            context_bytes=facts.context_bytes,
            structured_result=structured_result,
            failure=failure,
        )
        self._record_execution_sample(
            run_id=facts.run_id,
            round_num=facts.round_num,
            harness=facts.harness,
            implementing_harness=facts.implementing_harness,
            complexity=facts.complexity,
            result=facts.result,
            context_sha256=facts.context_sha256,
            context_bytes=facts.context_bytes,
            schema_valid=schema_valid,
            real_delivery=real_delivery,
            expected_model=facts.expected_model,
            expected_effort=facts.expected_effort,
            candidate_digest=facts.candidate_digest,
        )
        try:
            observe_measured_review(
                harness=facts.harness,
                model=facts.result.model,
                expected_model=facts.expected_model,
                latency_ms=max(0, round(facts.result.duration_s * 1000)),
                schema_valid=schema_valid,
                real_delivery=real_delivery,
                delivery_nonempty=bool((facts.result.text or "").strip()),
                implementing_harness=facts.implementing_harness,
            )
        except Exception as exc:  # noqa: BLE001 - benchmark observation never blocks review
            logger.warning("review_benchmark: failed to record %s: %s", facts.run_id, exc)

    def _persist_approved_review(
        self, ws: RunWorkspace, facts: _ReviewFacts, *, route: Optional[dict[str, Any]] = None,
    ) -> None:
        """Receipt for an approved review: measured latency, schema, family and nonempty text."""
        from core.line.recovery_receipt import record_review_execution

        record_review_execution(
            ws,
            facts.candidate_digest or "",
            facts.implementing_harness or "",
            facts.harness,
            facts.result.model,
            ticket_id=_review_ticket_id(facts.run_id),
            latency_ms=max(0, round(facts.result.duration_s * 1000)),
            schema_valid=True,
            real_delivery=True,
            delivery_nonempty=bool((facts.result.text or "").strip()),
            context_sha256=facts.context_sha256,
            context_bytes=facts.context_bytes,
            route=route,
        )

    def _retry_invalid_response(
        self,
        ws: RunWorkspace,
        state: ReviewState,
        *,
        project: ProjectDescriptor,
        run_id: str,
        harness: str,
        model: Optional[str],
        text: str,
        reason: str,
        candidate_digest: str,
        policy_digest: str,
        implementing_harness: Optional[str],
    ) -> StageResult:
        """Record malformed output and route another compatible reviewer."""
        _record_invalid_response(ws, harness=harness, text=text, reason=reason)
        _remember_route(
            state.invalid_response_routes, harness=harness, model=model,
            candidate=candidate_digest, policy=policy_digest,
        )
        _write_review_state(ws, state)
        excluded = _exclude_tokens(state, candidate_digest, policy_digest)
        return self._retry_or_wait(
            project, run_id, ws=ws, implementing_harness=implementing_harness, excluded=excluded,
            cause_for=lambda nxt: f"review_invalid_json:harness={harness}:next={nxt.harness}",
        )

    def _retry_incomplete_response(
        self,
        ws: RunWorkspace,
        state: ReviewState,
        *,
        project: ProjectDescriptor,
        run_id: str,
        harness: str,
        model: Optional[str],
        text: str,
        candidate_digest: str,
        policy_digest: str,
        implementing_harness: Optional[str],
    ) -> StageResult:
        """Record a real progress-only delivery and route around that exact route."""
        _record_invalid_response(
            ws, harness=harness, text=text, reason="structured_output_incomplete",
        )
        _remember_route(
            state.incomplete_response_routes, harness=harness, model=model,
            candidate=candidate_digest, policy=policy_digest,
        )
        _write_review_state(ws, state)
        excluded = _exclude_tokens(state, candidate_digest, policy_digest)
        return self._retry_or_wait(
            project, run_id, ws=ws, implementing_harness=implementing_harness,
            excluded=excluded,
            cause_for=lambda nxt: f"review_incomplete_response:harness={harness}:next={nxt.harness}",
        )

    def _handle_agent_failure(
        self,
        ws: RunWorkspace,
        state: ReviewState,
        result: AgentResult,
        *,
        project: ProjectDescriptor,
        run_id: str,
        harness: str,
        model: Optional[str],
        candidate_digest: str,
        policy_digest: str,
        implementing_harness: Optional[str],
    ) -> StageResult:
        """Exclude a failed route, then try the next compatible one or wait."""
        if result.error_kind in _KEEP_ROUTE_ERRORS:
            # Persist the current candidate/policy scope even though these owner or
            # safety stops do not count as an infrastructure failure or exclude a route.
            _write_review_state(ws, state)
            return StageResult(
                outcome="failed", cause_code=f"review_agent_{result.error_kind}", output_refs=[],
            )

        state.agent_error_streak += 1
        _remember_route(
            state.failed_routes, harness=harness, model=model,
            candidate=candidate_digest, policy=policy_digest,
        )
        if result.error_kind == "timeout" and harness not in state.timed_out_harnesses:
            state.timed_out_harnesses.append(harness)
        _write_review_state(ws, state)
        excluded = _exclude_tokens(state, candidate_digest, policy_digest)

        def cause_for(nxt: Any) -> str:
            if result.error_kind == "timeout":
                label = f"{nxt.harness}/{nxt.model or '-'}"
                return (
                    f"review_timeout:harness={harness}:duration_s={result.duration_s}"
                    f":next_route={label}"
                )
            return f"review_agent_{result.error_kind}"

        return self._retry_or_wait(
            project, run_id, ws=ws, implementing_harness=implementing_harness,
            excluded=excluded, cause_for=cause_for,
        )

    def run(
        self,
        project: ProjectDescriptor,
        run_id: str,
        *,
        ws: Optional[RunWorkspace] = None,
        repo_dir: Optional[Path] = None,
        publish: bool = True,
    ) -> StageResult:
        """Review `run_id`. `run_ticket` (USR-375 S4) passes its artifact `ws`, the ticket worktree as
        `repo_dir` (diff and agent cwd) and `publish=False` (no commit/push of the review files)."""
        ws = ws or workspace.checkout(project, run_id)
        git_ws = ws if repo_dir is None else ws.model_copy(update={"path": Path(repo_dir)})
        state = _load_review_state(ws)
        max_rounds = self.routing_config.run_caps.review_rounds

        default_branch = project.default_branch or "main"
        cur_candidate = _candidate_digest(git_ws, default_branch)
        cur_policy = _policy_digest(self.routing_config)

        # A failed diff command is not an empty candidate. Without a digest we
        # cannot bind the review evidence to the tree that will be resumed or
        # integrated, so do not ask the reviewer to approve an unverifiable
        # snapshot.
        if cur_candidate is None:
            return StageResult(
                outcome="retry",
                cause_code="review_candidate_digest_unavailable",
                output_refs=[],
            )

        # A parser/schema failure or an infrastructure failure only makes that route
        # ineligible for the exact inputs it saw. A changed candidate or policy starts fresh.
        if _activate_exclusions(state, cur_candidate, cur_policy):
            _write_review_state(ws, state)

        if (
            state.rounds
            and state.rounds[-1].verdict == "approve"
            and not state.rounds[-1].forced
            and not approval_binding_valid(state.rounds[-1], cur_candidate, cur_policy)
        ):
            # USR-171: changed candidate/policy or missing evidence -> new independent review.
            logger.warning(
                "Review approval of round %s invalidated (digest mismatch)", state.rounds[-1].round
            )
            state.rounds[-1].verdict = "invalidated"
            _write_review_state(ws, state)

        if state.rounds and state.rounds[-1].verdict == "approve":
            last = state.rounds[-1]
            last_sha = last.sha or (
                workspace.find_commit_by_job(ws, f"{run_id}:review:{last.round}") if publish else None
            )
            if last.forced:
                return StageResult(
                    outcome="failed", cause_code="review_forced_approval_legacy",
                    output_refs=[last_sha] if last_sha else [],
                )
            return StageResult(outcome="success", output_refs=[last_sha or f"review:{run_id}:{last.round}"])

        if _review_budget_exhausted(ws, state, cur_candidate, max_rounds):
            last = state.rounds[-1]
            last_sha = last.sha or (
                workspace.find_commit_by_job(ws, f"{run_id}:review:{last.round}") if publish else None
            )
            return StageResult(
                outcome="failed",
                cause_code=f"review_exhausted_changes_required:round={last.round}",
                output_refs=[last_sha] if last_sha else [],
            )

        round_num = len(state.rounds) + 1
        implementing_harness = _read_progress_harness(ws)
        ticket_id = _review_ticket_id(run_id)
        complexity = _review_ticket_complexity(ws, ticket_id)

        excluded_harnesses = _exclude_tokens(state, cur_candidate, cur_policy)
        review_route = select_review_route(
            self.pick_func,
            self.host_caps,
            independent_caps=review_capabilities(ws, self.host_caps),
            implementing_harness=implementing_harness,
            families=implementation_families(ws, implementing_harness),
            exclude=excluded_harnesses,
            openrouter_fallbacks=("review.openrouter", "distill.openrouter"),
            config=self.routing_config,
            complexity=complexity,
        )
        if review_route is None:
            # No route at any cascade level is a matter of time, not of the owner (USR-87).
            return self.route_waiter.no_route_result(
                "review", project, run_id,
                host_caps=self.host_caps, config=self.routing_config, mode="read",
                implementing_harness=implementing_harness,
            )
        harness, model = review_route.harness, review_route.model
        workspace.write_context(ws, "review_route.json", json.dumps(review_route.record()))

        agent_result = self._invoke_reviewer(
            ws, git_ws, run_id, default_branch, round_num, harness, model,
            complexity=complexity,
            persona_prompt=ADVERSARIAL_PROMPT if review_route.level == 4 else "",
        )
        if isinstance(agent_result, StageResult):
            return agent_result
        agent_result, context_sha256, context_bytes = agent_result
        record_result(agent_result, config=self.routing_config)
        observed = self._review_facts(run_id, round_num, harness, model, implementing_harness, complexity, agent_result, context_sha256, context_bytes, cur_candidate)
        if _output_truncated(agent_result):
            self._observe_review_turn(ws, observed, schema_valid=False, real_delivery=False, failure="truncated_output")
            return StageResult(
                outcome="failed", cause_code="review_output_truncated", output_refs=[],
            )

        if not agent_result.ok:
            self._observe_review_turn(ws, observed, schema_valid=False, real_delivery=False, failure=agent_result.error_kind or "provider_failure")
            return self._handle_agent_failure(
                ws, state, agent_result, project=project, run_id=run_id,
                harness=harness, model=model, candidate_digest=cur_candidate,
                policy_digest=cur_policy, implementing_harness=implementing_harness,
            )

        if agent_result.structured_output_incomplete:
            self._observe_review_turn(
                ws, observed, schema_valid=False, real_delivery=True,
                failure="structured_output_incomplete",
            )
            return self._retry_incomplete_response(
                ws, state, project=project, run_id=run_id, harness=harness, model=model,
                text=agent_result.text, candidate_digest=cur_candidate,
                policy_digest=cur_policy, implementing_harness=implementing_harness,
            )

        if state.agent_error_streak != 0:
            state.agent_error_streak = 0
            _write_review_state(ws, state)

        verdict, invalid_reason = _parse_verdict_with_reason(agent_result.text)
        if verdict is None:
            self._observe_review_turn(ws, observed, schema_valid=False, real_delivery=True, failure=f"invalid_structured_result:{invalid_reason}")
            return self._retry_invalid_response(
                ws, state, project=project, run_id=run_id, harness=harness, model=model,
                text=agent_result.text, reason=invalid_reason, candidate_digest=cur_candidate,
                policy_digest=cur_policy, implementing_harness=implementing_harness,
            )

        self._observe_review_turn(ws, observed, schema_valid=True, real_delivery=True, structured_result=verdict.model_dump(mode="json"))

        approved = verdict.verdict == "approve"
        exhausted = round_num > max_rounds and not approved
        content = _render_review_md(round_num, verdict)
        workspace.write_context(ws, f"review-{round_num}.md", content)

        state.rounds.append(
            ReviewRound(
                round=round_num,
                verdict="approve" if approved else "changes_required",
                candidate_digest=cur_candidate,
                policy_digest=cur_policy,
                route=review_route.record(),
            )
        )
        state.agent_error_streak = 0
        _write_review_state(ws, state)
        if approved:
            # USR-375 S4: the stage contract artifact `stages.require_artifact(REVIEW)` validates.
            workspace.write_context(ws, VERDICT_FILE, verdict.model_dump_json(indent=2))
            self._persist_approved_review(ws, observed, route=review_route.record())

        job_key = f"{run_id}:review:{round_num}"
        if publish:
            sha = workspace.commit(
                ws,
                f"docs: review round {round_num}" + (" (changes requested)" if not approved else ""),
                job_key=job_key,
            )
            workspace.push(ws)
        else:
            sha = f"review:{run_id}:{round_num}"

        if approved:
            return StageResult(outcome="success", output_refs=[sha])
        if exhausted:
            return StageResult(
                outcome="failed",
                cause_code=f"review_exhausted_changes_required:round={round_num}",
                output_refs=[sha],
            )
        # HF-27-08 D-b (review fix item 1): route back to development, not
        # to another review round. The blocking log itself is not carried in
        # the cause_code -- it is `review-{round_num}.md`, committed on the
        # branch above and already consumed by
        # DevelopmentStage._pending_fixup()/_latest_review_log().
        return StageResult(
            outcome="retry",
            cause_code=f"retry:development\nchanges_required:round={round_num}",
            output_refs=[sha],
        )
