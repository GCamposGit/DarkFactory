"""USR-582 T1: Antigravity CSRF/LS env stays on that runner, and the prompt is delivered whole or not at all."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from core.line import agent_cli
from core.line.agent_cli import AgentRequest, BoundedProcessResult, run_agent
from core.line.agent_env import POLICY_PATH, build_agent_env

_CSRF = "ANTIGRAVITY_CSRF_TOKEN"
_LS = "ANTIGRAVITY_LS_ADDRESS"
_TOKEN = "csrf-9f3a7c1e-plain-value"
_ADDRESS = "127.0.0.1:4242"
_SCOPED = (_CSRF, _LS)


def _grant(monkeypatch: pytest.MonkeyPatch, *, token: str = _TOKEN, address: str = _ADDRESS) -> None:
    monkeypatch.setenv(_CSRF, token)
    monkeypatch.setenv(_LS, address)


def _request(tmp_path: Path, prompt: str = "review the diff", **extra: object) -> AgentRequest:
    return AgentRequest(prompt=prompt, cwd=tmp_path, mode="read", harness="antigravity", **extra)  # type: ignore[arg-type]


def _install_recorder(tmp_path: Path) -> tuple[str, Path]:
    """A .cmd/.sh shim that records argv, stdin and the scoped env."""
    record_path = tmp_path / "child_record.json"
    script = tmp_path / "record_env.py"
    script.write_text(
        "import json, os, sys\n"
        "argv = sys.argv[1:]\n"
        "try:\n"
        "    stdin_data = sys.stdin.read()\n"
        "except Exception:\n"
        "    stdin_data = ''\n"
        "found = {}\n"
        "for key, value in os.environ.items():\n"
        "    if key.upper() in ('ANTIGRAVITY_CSRF_TOKEN', 'ANTIGRAVITY_LS_ADDRESS') or 'CSRF' in key.upper():\n"
        "        found[key] = value\n"
        f"destination = {str(record_path)!r}\n"
        "with open(destination, 'w', encoding='utf-8') as handle:\n"
        "    json.dump({'argv': argv, 'stdin': stdin_data, 'found': found}, handle)\n"
        "sys.stdout.write('ok\\n')\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        shim = tmp_path / "record_env.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        shim = tmp_path / "record_env.sh"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    return str(shim), record_path


def _refuse_spawn(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("Antigravity CLI must not start")


def test_scoped_env_comes_from_the_runner_not_the_policy_file() -> None:
    before = POLICY_PATH.read_bytes()
    base = {
        "PATH": "p",
        _CSRF: _TOKEN,
        _LS: _ADDRESS,
        "DOKPLOY_TOKEN": "nope",
    }
    caps = [_CSRF, _LS]

    granted = build_agent_env(base, capabilities=caps, runner="antigravity")
    assert granted[_CSRF] == _TOKEN
    assert granted[_LS] == _ADDRESS
    assert "DOKPLOY_TOKEN" not in granted

    for runner in ("claude", "codex", "grok", None):
        denied = build_agent_env(base, capabilities=caps, runner=runner)
        assert _CSRF not in denied and _LS not in denied
        assert denied["PATH"] == "p"

    assert POLICY_PATH.read_bytes() == before
    assert _CSRF.encode("ascii") not in before
    assert _LS.encode("ascii") not in before


def test_prompt_that_fits_is_the_positional_argument_with_the_scoped_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_before = POLICY_PATH.read_bytes()
    shim, record_path = _install_recorder(tmp_path)
    _grant(monkeypatch)
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", lambda: shim)

    result = run_agent(_request(tmp_path, "review the diff", timeout_s=30))

    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert result.ok is True
    assert record["argv"] == ["new-conversation", "--model=flash", "review the diff"]
    assert record["stdin"] == ""
    assert record["found"][_CSRF] == _TOKEN
    assert record["found"][_LS] == _ADDRESS
    assert POLICY_PATH.read_bytes() == policy_before


@pytest.mark.parametrize(
    ("executable", "prompt"),
    [
        ("agentapi.bat", "Z" * (170 * 1024)),
        ("agentapi", "Z" * (170 * 1024)),
        ("agentapi.bat", "Z" * (agent_cli._MAX_ARGV_CHARS - 200)),
        ("agentapi.bat", "review\nthe diff"),
        ("agentapi.BAT", "review %PATH% now"),
        ("agentapi.cmd", "a&whoami"),
        ("agentapi", "--help"),
        ("agentapi", "nul\0byte"),
    ],
    ids=["large-bat", "large-native", "bat-margin", "newline", "percent", "ampersand", "flag", "nul"],
)
def test_undeliverable_prompt_fails_closed_without_starting_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executable: str, prompt: str
) -> None:
    _grant(monkeypatch)
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", lambda: executable)
    monkeypatch.setattr(agent_cli, "_run_bounded", _refuse_spawn)

    result = run_agent(_request(tmp_path, prompt))

    assert result.ok is False
    assert result.error_kind == "harness_infra_error"
    assert agent_cli.ANTIGRAVITY_PROMPT_UNDELIVERABLE in result.text


def test_native_executable_receives_a_multiline_prompt_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = 'review "this"\n100% & more'
    captured: list[list[str]] = []
    _grant(monkeypatch)
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", lambda: "agentapi")

    def _capture(argv: list[str], **_kwargs: object) -> BoundedProcessResult:
        captured.append(list(argv))
        return _bounded("final review body")

    monkeypatch.setattr(agent_cli, "_run_bounded", _capture)

    assert run_agent(_request(tmp_path, prompt)).ok is True
    assert captured[0][-1] == prompt


@pytest.mark.parametrize("harness", ["claude", "codex", "grok"])
def test_claude_codex_and_grok_drop_antigravity_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    work = tmp_path / harness
    work.mkdir()
    shim, record_path = _install_recorder(work)
    _grant(monkeypatch)
    monkeypatch.setenv("DARKFAC_STRICT_MCP_CONFIG", "0")
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "empty-grok"))
    monkeypatch.setattr(agent_cli, "find_claude_binary", lambda: shim)
    monkeypatch.setattr(agent_cli, "find_codex_binary", lambda: shim)
    monkeypatch.setattr(agent_cli, "find_grok_binary", lambda: shim)
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", _refuse_spawn)

    run_agent(AgentRequest(
        prompt="review",
        cwd=tmp_path,
        mode="read",
        harness=harness,  # type: ignore[arg-type]
        timeout_s=30,
        capabilities=[_CSRF, _LS],
    ))

    found = json.loads(record_path.read_text(encoding="utf-8"))["found"]
    assert found == {}


@pytest.mark.parametrize("missing", [_CSRF, _LS])
def test_missing_scoped_env_does_not_start_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    present = {_CSRF: _TOKEN, _LS: _ADDRESS}
    for name, value in present.items():
        if name == missing:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", _refuse_spawn)
    monkeypatch.setattr(agent_cli, "_run_bounded", _refuse_spawn)

    result = run_agent(_request(tmp_path))

    assert result.ok is False
    assert result.error_kind == "crash"
    assert missing in result.text
    assert _TOKEN not in result.text
    other = _LS if missing == _CSRF else _CSRF
    assert other not in result.text


def test_blank_scoped_env_is_treated_as_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_CSRF, "   ")
    monkeypatch.setenv(_LS, " \t")
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", _refuse_spawn)
    monkeypatch.setattr(agent_cli, "_run_bounded", _refuse_spawn)

    result = run_agent(_request(tmp_path))

    assert result.ok is False and result.error_kind == "crash"
    assert _CSRF in result.text and _LS in result.text
    assert _TOKEN not in result.text


def test_token_is_redacted_after_timeout_and_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _grant(monkeypatch)
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", lambda: "agentapi.bat")
    monkeypatch.setattr(
        agent_cli, "_run_bounded",
        lambda *_args, **_kwargs: BoundedProcessResult(timed_out=True, duration_s=1.0, stderr=f"tail {_TOKEN}"),
    )
    timed = run_agent(_request(tmp_path, timeout_s=1))
    assert timed.ok is False and timed.error_kind == "timeout"
    assert _TOKEN not in timed.text and _TOKEN not in timed.stderr_tail

    def _explode(*_args: object, **_kwargs: object) -> None:
        raise OSError(f"spawn failed {_TOKEN}")

    monkeypatch.setattr(agent_cli, "_run_bounded", _explode)
    crashed = run_agent(_request(tmp_path))
    assert crashed.ok is False and crashed.error_kind == "crash"
    assert _TOKEN not in crashed.text and _TOKEN not in crashed.stderr_tail


def test_token_value_is_redacted_from_text_and_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shim, record_path = _install_recorder(tmp_path)
    _grant(monkeypatch)
    script = tmp_path / "record_env.py"
    # The recorder already ran its own write; replace it with a CLI that echoes the secret.
    script.write_text(
        "import sys\n"
        f"sys.stdout.write({_TOKEN!r} + '\\nANTIGRAVITY_CSRF_TOKEN=another-secret-value\\n')\n"
        f"sys.stderr.write('err ' + {_TOKEN!r} + '\\n')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", lambda: shim)

    result = run_agent(_request(tmp_path, timeout_s=30))

    assert result.ok is True
    assert _TOKEN not in result.text and "another-secret-value" not in result.text
    assert _TOKEN not in result.stderr_tail
    assert "[REDACTED]" in result.text and "[REDACTED]" in result.stderr_tail
    assert not record_path.exists()


def _bounded(stdout: str, *, returncode: int = 0, duration_s: float = 0.1) -> BoundedProcessResult:
    return BoundedProcessResult(stdout=stdout, stderr="", returncode=returncode, duration_s=duration_s)


def _install_bounded(
    monkeypatch: pytest.MonkeyPatch, stdout: str, *, duration_s: float = 0.1,
) -> None:
    _grant(monkeypatch)
    monkeypatch.setattr(agent_cli, "find_antigravity_binary", lambda: "agentapi.bat")
    monkeypatch.setattr(
        agent_cli, "_run_bounded",
        lambda *_args, **_kwargs: _bounded(stdout, duration_s=duration_s),
    )


@pytest.mark.parametrize(
    ("stdout", "label"),
    [
        ("", "empty output"),
        ("   \n", "empty output"),
        ("11111111-2222-3333-4444-555555555555", "only a conversation id"),
        ("conversation_id: conv-9", "only a conversation id"),
        ('{"conversation_id": "conv-9", "status": "created"}', "only a creation acknowledgement"),
        ("Conversation created: conv-9", "only a creation acknowledgement"),
        ('{"ok": true}', "only a creation acknowledgement"),
        ('{"conversation_id": "conv-9", "message": "Conversation created"}', "only a creation acknowledgement"),
        ('{"message": "Conversation created successfully."}', "only a creation acknowledgement"),
        ('{"response": {"newConversation": {"conversationId": "conv-9"}}}', "only a creation acknowledgement"),
        ('{"response": {}, "error": "failed to fetch available models"}', "only a creation acknowledgement"),
    ],
)
def test_non_terminal_antigravity_output_is_not_a_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, label: str,
) -> None:
    _install_bounded(monkeypatch, stdout)
    result = run_agent(_request(tmp_path))

    assert result.ok is False
    assert result.error_kind == "harness_infra_error"
    assert agent_cli.ANTIGRAVITY_HEADLESS_REVIEW_UNSUPPORTED in result.text
    assert label in result.text


def test_review_json_without_a_lifecycle_status_stays_a_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = '{"verdict": "approve", "blocking": [], "non_blocking": []}'
    _install_bounded(monkeypatch, payload)
    result = run_agent(_request(tmp_path))
    assert result.ok is True
    assert result.error_kind is None
    assert result.text == payload


def test_poll_returns_only_the_terminal_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_bounded(monkeypatch, '{"conversation_id": "conv-1", "status": "created"}', duration_s=0.2)
    monkeypatch.setattr(agent_cli, "antigravity_verdict_wait", lambda _executable=None: "poll")
    snapshots = iter([
        ("running", "PARTIAL draft that must not become the verdict"),
        ("completed", "final review body"),
    ])
    monkeypatch.setattr(agent_cli, "_antigravity_poll_once", lambda *_args, **_kwargs: next(snapshots))
    clock = {"t": 0.0}
    monkeypatch.setattr(agent_cli, "_antigravity_clock", lambda: clock["t"])

    def _sleep(seconds: float) -> None:
        clock["t"] += seconds

    monkeypatch.setattr(agent_cli, "_antigravity_sleep", _sleep)
    result = run_agent(_request(tmp_path, timeout_s=30))

    assert result.ok is True
    assert result.text == "final review body"
    assert "PARTIAL" not in result.text
    assert result.error_kind is None
    assert clock["t"] > 0


def test_poll_timeout_is_timeout_and_drops_partial_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_bounded(monkeypatch, '{"id": "conv-1", "status": "running"}', duration_s=0.4)
    monkeypatch.setattr(agent_cli, "antigravity_verdict_wait", lambda _executable=None: "poll")
    monkeypatch.setattr(
        agent_cli, "_antigravity_poll_once",
        lambda *_args, **_kwargs: ("running", "PARTIAL still running"),
    )
    clock = {"t": 0.0}
    monkeypatch.setattr(agent_cli, "_antigravity_clock", lambda: clock["t"])
    monkeypatch.setattr(agent_cli, "_antigravity_sleep", lambda seconds: clock.__setitem__("t", clock["t"] + seconds))

    result = run_agent(_request(tmp_path, timeout_s=1))

    assert result.ok is False
    assert result.error_kind == "timeout"
    assert "PARTIAL" not in result.text
    assert "timed out after 1s" in result.text


def test_poll_does_not_burn_the_timeout_when_status_is_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_bounded(monkeypatch, "conversation_id: conv-1")
    monkeypatch.setattr(agent_cli, "antigravity_verdict_wait", lambda _executable=None: "poll")
    calls = {"n": 0}

    def _unsupported(*_args: object, **_kwargs: object) -> tuple[str, str]:
        calls["n"] += 1
        return "unsupported", ""

    monkeypatch.setattr(agent_cli, "_antigravity_poll_once", _unsupported)
    clock = {"t": 0.0}
    monkeypatch.setattr(agent_cli, "_antigravity_clock", lambda: clock["t"])
    monkeypatch.setattr(
        agent_cli, "_antigravity_sleep",
        lambda seconds: clock.__setitem__("t", clock["t"] + seconds),
    )

    result = run_agent(_request(tmp_path, timeout_s=30))

    assert calls["n"] == 1
    assert clock["t"] == 0.0
    assert result.ok is False
    assert result.error_kind == "harness_infra_error"
    assert agent_cli.ANTIGRAVITY_HEADLESS_REVIEW_UNSUPPORTED in result.text


def test_block_mode_still_rejects_an_ack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_bounded(monkeypatch, "Conversation created: conv-9")
    monkeypatch.setattr(agent_cli, "antigravity_verdict_wait", lambda _executable=None: "block")
    result = run_agent(_request(tmp_path))
    assert result.ok is False
    assert result.error_kind == "harness_infra_error"
    assert agent_cli.ANTIGRAVITY_HEADLESS_REVIEW_UNSUPPORTED in result.text
