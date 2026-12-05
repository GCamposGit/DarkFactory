"""Install DarkFac's Codex ``auto_review.extra_policy`` without touching other settings.

The policy file is the versioned additional text. The installer edits only that
one key, keeps the rest of ``config.toml`` byte-for-byte (comments, order,
encoding, newlines), and is idempotent when the decoded value already matches.

A separate Codex process then loads a copy of the written file from an isolated
``CODEX_HOME``. ``--strict-config`` must accept the file, and ``config/read``
must return the same policy as ``auto_review.extra_policy``. If either check
fails, the previous bytes are restored from the recover copy made before the
replace. The probe never points ``CODEX_HOME`` at the live Codex home, so it
does not attach to open sessions, workers, the dispatcher, or USR-473 artifacts.

On Codex 0.171 the key is rejected (``unknown configuration field
auto_review.extra_policy``) and ignored unless strict mode is on. The installer
then leaves the destination unchanged. It does not fall back to ``policy``
(that key replaces the default security policy) or to machine-wide
``requirements.toml``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

logger = logging.getLogger(__name__)

PROJECT_ID = "darkfac"
DARKFAC_ROOT = Path(r"C:\dev\DarkFac")
POLICY_PATH = Path(__file__).with_name("codex_auto_review_policy.md")
RECOVER_SUFFIX = ".darkfac-auto-review-recover"
_ABSENT = "absent"
_PRESENT = "present"
_EXTRA = "extra_policy"
_TABLE = "auto_review"

GitCommonDir = Callable[[Path], Path | None]


class CodexAutoReviewError(Exception):
    """Fail-closed installer error. The message must not quote config values."""


class AmbiguousConfigError(CodexAutoReviewError):
    """The TOML is duplicate, invalid, or not safe to edit surgically."""


@dataclass(frozen=True)
class InspectResult:
    eligible_root: bool
    present: bool
    digest: str | None


@dataclass(frozen=True)
class ProbeResult:
    strict_ok: bool
    loaded: bool
    denial: str


@dataclass(frozen=True)
class InstallResult:
    eligible_root: bool
    changed: bool
    installed: bool
    loaded: bool
    digest: str | None
    denial: str


@dataclass(frozen=True)
class _Scan:
    extra_spans: tuple[tuple[int, int], ...]
    header_ends: tuple[int, ...]
    inline_auto_review: bool


@dataclass(frozen=True)
class _Snapshot:
    existed: bool
    data: bytes


def load_policy() -> str:
    """Canonical policy text, UTF-8, newlines normalized to ``\\n``."""
    raw = POLICY_PATH.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    if not text.endswith("\n"):
        text += "\n"
    return text


def policy_digest(policy: str | None = None) -> str:
    body = load_policy() if policy is None else policy
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def default_config_path() -> Path:
    return Path.home() / ".codex" / "config.toml"


def is_eligible_root(
    path: Path,
    *,
    darkfac_root: Path = DARKFAC_ROOT,
    git_common_dir: GitCommonDir | None = None,
) -> bool:
    """True for the DarkFac checkout and for git worktrees of that repository."""
    root = darkfac_root.resolve()
    candidate = path.resolve()
    if _same_path(candidate, root) or _is_relative_to(candidate, root):
        return True
    common = (git_common_dir or _git_common_dir)(candidate)
    if common is None:
        return False
    common_resolved = common.resolve()
    git_dir = root / ".git"
    return _same_path(common_resolved, git_dir) or _same_path(common_resolved.parent, root)


def inspect_installation(
    config_path: Path,
    root: Path,
    *,
    darkfac_root: Path = DARKFAC_ROOT,
    git_common_dir: GitCommonDir | None = None,
) -> InspectResult:
    """Report eligibility, presence, and digest. Never returns other config keys."""
    eligible = is_eligible_root(root, darkfac_root=darkfac_root, git_common_dir=git_common_dir)
    if not eligible or not config_path.is_file():
        return InspectResult(eligible_root=eligible, present=False, digest=None)
    text, _encoding = _decode(config_path.read_bytes())
    present = _installed_policy(text) == load_policy()
    return InspectResult(
        eligible_root=True,
        present=present,
        digest=policy_digest() if present else None,
    )


def plan_edit(text: str, *, policy: str | None = None) -> str | None:
    """Return edited TOML, or None when ``extra_policy`` is already canonical.

    Raises ``AmbiguousConfigError`` when the file is not safe to edit in place.
    """
    canonical = load_policy() if policy is None else policy
    if _installed_policy(text) == canonical:
        return None
    scan = _scan(text)
    if scan.inline_auto_review or len(scan.extra_spans) > 1 or len(scan.header_ends) > 1:
        raise AmbiguousConfigError("auto_review.extra_policy is duplicated or ambiguous")
    newline = _newline_style(text)
    rendered = "extra_policy = " + _render_value(canonical, newline)
    if scan.extra_spans:
        start, end = scan.extra_spans[0]
        updated = text[:start] + _render_value(canonical, newline) + text[end:]
    elif scan.header_ends:
        insert_at = scan.header_ends[0]
        updated = text[:insert_at] + rendered + newline + text[insert_at:]
    else:
        updated = _append_section(text, newline, "[auto_review]" + newline + rendered)
    _assert_only_extra_changed(text, updated, canonical)
    return updated


def install(
    config_path: Path,
    root: Path,
    *,
    darkfac_root: Path = DARKFAC_ROOT,
    git_common_dir: GitCommonDir | None = None,
    codex_executable: str | Path | None = None,
    probe_timeout: float = 45.0,
) -> InstallResult:
    """Install the policy, probe Codex in another process, and roll back on failure."""
    if not is_eligible_root(root, darkfac_root=darkfac_root, git_common_dir=git_common_dir):
        return InstallResult(False, False, False, False, None, "root is not the DarkFac project")
    executable = resolve_codex_executable(codex_executable)
    original = config_path.read_bytes() if config_path.is_file() else None
    text = "" if original is None else _decode(original)[0]
    encoding = "utf-8" if original is None else _decode(original)[1]
    try:
        edited = plan_edit(text)
    except AmbiguousConfigError:
        logger.warning("codex extra_policy edit refused: ambiguous config")
        raise
    if edited is None:
        probe = probe_extra_policy(original or b"", executable, timeout=probe_timeout)
        digest = policy_digest() if probe.loaded else None
        return InstallResult(True, False, probe.loaded, probe.loaded, digest, probe.denial)
    new_bytes = _encode(edited, encoding)
    snapshot = _write_atomic(config_path, new_bytes)
    try:
        written = config_path.read_bytes()
        probe = probe_extra_policy(written, executable, timeout=probe_timeout)
        if probe.loaded:
            _discard_recover(config_path)
            logger.info("codex extra_policy installed digest=%s", policy_digest())
            return InstallResult(True, True, True, True, policy_digest(), "")
        _restore(config_path, snapshot)
        logger.warning("codex extra_policy probe denied; restored previous config")
        return InstallResult(True, False, False, False, None, probe.denial or "probe did not load extra_policy")
    except Exception:
        _restore(config_path, snapshot)
        raise
    finally:
        if _recover_path(config_path).exists() and config_path.is_file():
            current = config_path.read_bytes()
            if snapshot.existed and current == snapshot.data:
                _discard_recover(config_path)
            elif not snapshot.existed and not config_path.exists():
                _discard_recover(config_path)


def probe_extra_policy(
    config_bytes: bytes,
    executable: str | Path,
    *,
    timeout: float = 45.0,
    policy: str | None = None,
) -> ProbeResult:
    """Load ``config_bytes`` in an isolated CODEX_HOME and read the effective key."""
    expected = load_policy() if policy is None else policy
    with tempfile.TemporaryDirectory(prefix="darkfac-codex-probe-") as temp:
        home = Path(temp)
        (home / "config.toml").write_bytes(config_bytes)
        env = os.environ.copy()
        env["CODEX_HOME"] = str(home)
        strict_code, strict_out, strict_err = _run_codex(
            executable,
            ["app-server", "--strict-config", "--print-startup-config"],
            env,
            timeout=timeout,
        )
        strict_blob = f"{strict_err}\n{strict_out}"
        strict_ok = strict_code == 0 and "unknown configuration field" not in strict_blob
        if not strict_ok:
            return ProbeResult(False, False, _denial_text(strict_out, strict_err))
        rpc_out, rpc_err = _rpc_config_read(executable, env, timeout=timeout)
        effective = _extract_extra_policy(rpc_out)
        loaded = effective == expected
        denial = "" if loaded else _denial_text(rpc_out, rpc_err) or "effective extra_policy was not loaded"
        if effective is not None and not loaded:
            denial = "effective extra_policy did not match the DarkFac policy"
        return ProbeResult(True, loaded, denial)


def resolve_codex_executable(explicit: str | Path | None = None) -> Path:
    if explicit is not None and str(explicit).strip():
        path = Path(explicit)
        if not path.is_file():
            raise CodexAutoReviewError("codex executable was not found")
        return path
    hinted = os.environ.get("CODEX_CLI_PATH", "").strip()
    if hinted and Path(hinted).is_file():
        return Path(hinted)
    found = shutil.which("codex") or shutil.which("codex.cmd") or shutil.which("codex.exe")
    if not found:
        raise CodexAutoReviewError("codex executable was not found")
    return Path(found)


def _installed_policy(text: str) -> str | None:
    if not text.strip():
        return None
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise AmbiguousConfigError("config.toml is not valid TOML") from exc
    table = parsed.get(_TABLE, None)
    if table is None:
        return None
    if not isinstance(table, dict):
        raise AmbiguousConfigError("auto_review is not a table")
    value = table.get(_EXTRA, None)
    if value is None:
        return None
    if not isinstance(value, str):
        raise AmbiguousConfigError("auto_review.extra_policy is not a string")
    return value


def _assert_only_extra_changed(before: str, after: str, policy: str) -> None:
    try:
        new = tomllib.loads(after) if after.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise AmbiguousConfigError("edited config.toml is not valid TOML") from exc
    old = tomllib.loads(before) if before.strip() else {}
    if _without_extra(old) != _without_extra(new):
        raise AmbiguousConfigError("edit would change a key other than auto_review.extra_policy")
    table = new.get(_TABLE)
    if not isinstance(table, dict) or table.get(_EXTRA) != policy:
        raise AmbiguousConfigError("edited config.toml did not keep the canonical extra_policy")


def _without_extra(parsed: Mapping[str, object]) -> dict[str, object]:
    copied = {key: value for key, value in parsed.items() if key != _TABLE}
    table = parsed.get(_TABLE)
    if isinstance(table, dict):
        kept = {key: value for key, value in table.items() if key != _EXTRA}
        if kept:
            copied[_TABLE] = kept
    return copied


def _scan(text: str) -> _Scan:
    parser = _Scanner(text)
    parser.run()
    return parser.scan


class _Scanner:
    def __init__(self, text: str) -> None:
        self.text = text
        self.i = 0
        self.extra_spans: list[tuple[int, int]] = []
        self.header_ends: list[int] = []
        self.inline_auto_review = False

    @property
    def scan(self) -> _Scan:
        return _Scan(tuple(self.extra_spans), tuple(self.header_ends), self.inline_auto_review)

    def run(self) -> None:
        while self.i < len(self.text):
            self._skip_blank_and_comments()
            if self.i >= len(self.text):
                break
            if self.text.startswith("[[", self.i):
                self._array_header()
                continue
            if self.text.startswith("[", self.i):
                self._table_header()
                continue
            self._assignment(())

    def _skip_blank_and_comments(self) -> None:
        while self.i < len(self.text):
            if self.text[self.i] in " \t\r\n":
                self.i += 1
                continue
            if self.text[self.i] == "#":
                self._skip_to_eol()
                continue
            break

    def _skip_to_eol(self) -> None:
        while self.i < len(self.text) and self.text[self.i] not in "\r\n":
            self.i += 1

    def _table_header(self) -> None:
        end = self.text.find("]", self.i + 1)
        if end < 0:
            raise AmbiguousConfigError("unclosed TOML table header")
        body = self.text[self.i + 1 : end].strip()
        path = _key_path(body)
        self.i = end + 1
        self._skip_inline_comment()
        self._consume_newline()
        if path == (_TABLE,):
            self.header_ends.append(self.i)

    def _array_header(self) -> None:
        end = self.text.find("]]", self.i + 2)
        if end < 0:
            raise AmbiguousConfigError("unclosed TOML array table")
        body = self.text[self.i + 2 : end].strip()
        if _key_path(body)[:1] == (_TABLE,):
            raise AmbiguousConfigError("auto_review array table is ambiguous")
        self.i = end + 2
        self._skip_inline_comment()
        self._consume_newline()

    def _assignment(self, table: tuple[str, ...]) -> None:
        key_start = self.i
        key = self._parse_key()
        self._skip_spaces()
        if self.i >= len(self.text) or self.text[self.i] != "=":
            raise AmbiguousConfigError("TOML key is not followed by '='")
        self.i += 1
        self._skip_spaces()
        if self.i >= len(self.text):
            raise AmbiguousConfigError("TOML value is missing")
        path = table + key
        if path == (_TABLE,) and self.text[self.i] == "{":
            self.inline_auto_review = True
        value_start = self.i
        self._skip_value()
        if path == (_TABLE, _EXTRA):
            self.extra_spans.append((value_start, self.i))
        elif path[:1] == (_TABLE,) and self.inline_auto_review and path == (_TABLE,):
            pass
        self._skip_inline_comment()
        self._consume_newline()
        _ = key_start

    def _parse_key(self) -> tuple[str, ...]:
        parts: list[str] = []
        while self.i < len(self.text):
            self._skip_spaces()
            if self.text[self.i] in {'"', "'"}:
                parts.append(self._quoted_key())
            else:
                start = self.i
                while self.i < len(self.text) and self.text[self.i] not in " \t.=]#\r\n":
                    self.i += 1
                if start == self.i:
                    raise AmbiguousConfigError("empty TOML key")
                parts.append(self.text[start : self.i])
            self._skip_spaces()
            if self.i < len(self.text) and self.text[self.i] == ".":
                self.i += 1
                continue
            break
        return tuple(parts)

    def _quoted_key(self) -> str:
        quote = self.text[self.i]
        self.i += 1
        start = self.i
        while self.i < len(self.text) and self.text[self.i] != quote:
            if self.text[self.i] == "\\" and quote == '"':
                self.i += 2
                continue
            self.i += 1
        if self.i >= len(self.text):
            raise AmbiguousConfigError("unclosed quoted TOML key")
        value = self.text[start : self.i]
        self.i += 1
        return value

    def _skip_spaces(self) -> None:
        while self.i < len(self.text) and self.text[self.i] in " \t":
            self.i += 1

    def _skip_inline_comment(self) -> None:
        self._skip_spaces()
        if self.i < len(self.text) and self.text[self.i] == "#":
            self._skip_to_eol()

    def _consume_newline(self) -> None:
        if self.text.startswith("\r\n", self.i):
            self.i += 2
        elif self.i < len(self.text) and self.text[self.i] in "\r\n":
            self.i += 1

    def _skip_value(self) -> None:
        if self.text.startswith("'''", self.i) or self.text.startswith('"""', self.i):
            quote = self.text[self.i : self.i + 3]
            self.i += 3
            close = self.text.find(quote, self.i)
            if close < 0:
                raise AmbiguousConfigError("unclosed multiline TOML string")
            self.i = close + 3
            return
        if self.i < len(self.text) and self.text[self.i] in {'"', "'"}:
            self._skip_plain_string()
            return
        if self.i < len(self.text) and self.text[self.i] == "{":
            self._skip_brackets("{", "}")
            return
        if self.i < len(self.text) and self.text[self.i] == "[":
            self._skip_brackets("[", "]")
            return
        while self.i < len(self.text) and self.text[self.i] not in "\r\n#":
            self.i += 1
        while self.i > 0 and self.text[self.i - 1] in " \t":
            self.i -= 1

    def _skip_plain_string(self) -> None:
        quote = self.text[self.i]
        self.i += 1
        while self.i < len(self.text):
            char = self.text[self.i]
            if char == "\\" and quote == '"':
                self.i += 2
                continue
            self.i += 1
            if char == quote:
                return
        raise AmbiguousConfigError("unclosed TOML string")

    def _skip_brackets(self, open_ch: str, close_ch: str) -> None:
        depth = 0
        while self.i < len(self.text):
            if self.text.startswith("'''", self.i) or self.text.startswith('"""', self.i):
                self._skip_value()
                continue
            char = self.text[self.i]
            if char in {'"', "'"}:
                self._skip_plain_string()
                continue
            if char == open_ch:
                depth += 1
            elif char == close_ch:
                depth -= 1
                self.i += 1
                if depth == 0:
                    return
                continue
            self.i += 1
        raise AmbiguousConfigError("unclosed TOML collection")


def _key_path(body: str) -> tuple[str, ...]:
    scanner = _Scanner(body)
    try:
        return scanner._parse_key()
    except AmbiguousConfigError:
        raise
    finally:
        if scanner.i < len(body.strip()) and body[scanner.i :].strip():
            raise AmbiguousConfigError("TOML table name is ambiguous")


def _newline_style(text: str) -> str:
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    used = [style for style, count in (("\r\n", crlf), ("\n", lf), ("\r", cr)) if count]
    if len(used) > 1:
        raise AmbiguousConfigError("config.toml mixes newline styles")
    return used[0] if used else "\n"


def _render_value(policy: str, newline: str) -> str:
    if "'''" in policy:
        raise CodexAutoReviewError("policy text is not encodable as a TOML literal")
    body = policy.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)
    return "'''" + newline + body + "'''"


def _append_section(text: str, newline: str, section: str) -> str:
    if text and not text.endswith(("\n", "\r")):
        text += newline
    if text and not text.endswith(newline * 2) and text.strip():
        text += newline
    return text + section + newline


def _decode(raw: bytes) -> tuple[str, str]:
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le"), "utf-16-le"
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be"), "utf-16-be"
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as exc:
        raise AmbiguousConfigError("config.toml encoding is not UTF-8 or UTF-16") from exc


def _encode(text: str, encoding: str) -> bytes:
    if encoding == "utf-8-sig":
        return text.encode("utf-8-sig")
    if encoding == "utf-16-le":
        return b"\xff\xfe" + text.encode("utf-16-le")
    if encoding == "utf-16-be":
        return b"\xfe\xff" + text.encode("utf-16-be")
    return text.encode("utf-8")


def _recover_path(path: Path) -> Path:
    return path.with_name(path.name + RECOVER_SUFFIX)


def _meta_path(path: Path) -> Path:
    return path.with_name(path.name + RECOVER_SUFFIX + ".meta")


def _write_atomic(path: Path, new_bytes: bytes) -> _Snapshot:
    recover = _recover_path(path)
    meta = _meta_path(path)
    if recover.exists() or meta.exists():
        raise CodexAutoReviewError("a recover copy is already present; refusing to overwrite it")
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.is_file()
    previous = path.read_bytes() if existed else b""
    recover.write_bytes(previous)
    meta.write_text(_PRESENT if existed else _ABSENT, encoding="utf-8")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(new_bytes)
        os.replace(temporary, path)
    except Exception:
        _restore(path, _Snapshot(existed, previous))
        raise
    finally:
        temporary.unlink(missing_ok=True)
    return _Snapshot(existed, previous)


def _restore(path: Path, snapshot: _Snapshot) -> None:
    if not snapshot.existed:
        path.unlink(missing_ok=True)
    else:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.restore")
        temporary.write_bytes(snapshot.data)
        os.replace(temporary, path)
    _discard_recover(path)


def _discard_recover(path: Path) -> None:
    _recover_path(path).unlink(missing_ok=True)
    _meta_path(path).unlink(missing_ok=True)


def _run_codex(
    executable: str | Path,
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    timeout: float,
    stdin: str | None = None,
) -> tuple[int, str, str]:
    proc = _popen(executable, args, env)
    try:
        stdout, stderr = proc.communicate(None if stdin is None else stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        stdout, stderr = proc.communicate()
        return proc.returncode or 1, stdout or "", stderr or ""
    return proc.returncode or 0, stdout or "", stderr or ""


def _rpc_config_read(executable: str | Path, env: Mapping[str, str], *, timeout: float) -> tuple[str, str]:
    payload = "".join(
        json.dumps(message) + "\n"
        for message in (
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "darkfac-codex-auto-review", "version": "1"}},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "config/read", "params": {"includeLayers": False}},
        )
    )
    proc = _popen(executable, ["app-server", "--strict-config", "--listen", "stdio://"], env)
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def read_stdout() -> None:
        assert proc.stdout is not None
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            stdout_chunks.append(line)

    def read_stderr() -> None:
        assert proc.stderr is not None
        chunk = proc.stderr.read()
        if chunk:
            stderr_chunks.append(chunk)

    out_thread = threading.Thread(target=read_stdout, daemon=True)
    err_thread = threading.Thread(target=read_stderr, daemon=True)
    out_thread.start()
    err_thread.start()
    proc.stdin.write(payload)
    proc.stdin.close()
    deadline = threading.Event()

    def stop() -> None:
        deadline.set()

    timer = threading.Timer(timeout, stop)
    timer.start()
    while not deadline.is_set():
        if any('"id": 2' in chunk or '"id":2' in chunk for chunk in stdout_chunks):
            break
        if proc.poll() is not None:
            break
        deadline.wait(0.05)
    _kill_tree(proc.pid)
    timer.cancel()
    out_thread.join(timeout=2)
    err_thread.join(timeout=2)
    return "".join(stdout_chunks), "".join(stderr_chunks)


def _popen(executable: str | Path, args: Sequence[str], env: Mapping[str, str]) -> subprocess.Popen[str]:
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(
        [str(executable), *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )


def _kill_tree(pid: int) -> None:
    if pid <= 0:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return
    try:
        os.kill(pid, 15)
    except OSError:
        return


def _extract_extra_policy(stdout: str) -> str | None:
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            message = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if message.get("id") != 2:
            continue
        result = message.get("result")
        if not isinstance(result, dict):
            return None
        config = result.get("config")
        if not isinstance(config, dict):
            return None
        table = config.get(_TABLE)
        if not isinstance(table, dict):
            return None
        value = table.get(_EXTRA)
        return value if isinstance(value, str) else None
    return None


def _denial_text(stdout: str, stderr: str) -> str:
    blob = f"{stderr}\n{stdout}"
    chosen: list[str] = []
    for line in blob.splitlines():
        if any(
            token in line
            for token in (
                "unknown configuration field",
                "is ignored",
                "failed to load",
                "Error:",
                "error:",
            )
        ):
            chosen.append(line.strip())
    text = " | ".join(chosen) if chosen else blob.strip()
    policy = load_policy()
    if policy and policy in text:
        text = text.replace(policy, "[policy]")
    return text[:800]


def _git_common_dir(path: Path) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    return Path(raw) if raw else None


def _same_path(left: Path, right: Path) -> bool:
    if os.name == "nt":
        return os.path.normcase(str(left)) == os.path.normcase(str(right))
    return left == right


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True
