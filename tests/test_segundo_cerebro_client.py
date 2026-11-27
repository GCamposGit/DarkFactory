"""USR-584: healthcheck MCP/HTTP do Segundo Cerebro e modo degradado."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from core.knowledge.cli import main
from core.knowledge.models import KnowledgeQuery
from core.knowledge.segundo_cerebro_client import (
    CANONICAL_MCP_URL,
    DEFAULT_MCP_HEALTH_TIMEOUT,
    SegundoCerebroClient,
    sanitize_diagnostic,
)

TOKEN = "sc-local-7f3a9c2e1b"


def _closed_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _assert_clean(*chunks: str) -> None:
    blob = "\n".join(chunks)
    assert TOKEN not in blob
    assert "Authorization" not in blob
    assert "Bearer" not in blob
    assert "X-Api-Key" not in blob
    assert f"api_key={TOKEN}" not in blob


class FakeMcp:
    """Local MCP/HTTP stand-in. Modes cover a valid handshake and each failure class."""

    def __init__(self, mode: str, token: str = "") -> None:
        self.mode = mode
        self.token = token
        self.requests: list[dict[str, Any]] = []
        self._seen = 0
        self.session_id = "sess-4b1d" if mode == "ok" else ""
        self._initialized = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, name=f"fake-mcp-{mode}", daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            with self._lock:
                self._seen += 1
                seen = self._seen
            if self.mode == "hang":
                self._stop.wait(5)
                return
            if self.mode == "garbage" or (self.mode == "init_then_drop" and seen > 1):
                conn.sendall(b"HELLO\n")
                return
            message, accept, has_auth, session = _read_request(conn)
            self.requests.append(
                {"body": message, "accept": accept, "has_auth": has_auth, "session": session}
            )
            status, content_type, body, extra = self._reply(message, session)
            head = (
                f"HTTP/1.1 {status} OK\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"{extra}"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii", errors="strict")
            if self.mode == "sse_open":
                head = head.replace(f"Content-Length: {len(body)}\r\n".encode(), b"")
                conn.sendall(head + body)
                self._stop.wait(5)
                return
            if self.mode == "sse_keepalive":
                sse_head = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/event-stream\r\n"
                    "Connection: close\r\n"
                    "\r\n"
                ).encode("ascii")
                conn.sendall(sse_head)
                for _ in range(25):
                    if self._stop.wait(0.06):
                        break
                    conn.sendall(b": ping\n\n")
                return
            conn.sendall(head + body)
        except Exception:
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _reply(self, message: dict[str, Any], session: str) -> tuple[int, str, bytes, str]:
        if self.mode == "plain":
            return 200, "text/plain", b"ok", ""
        if self.mode == "protocol":
            body = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "bad"}}
            ).encode("utf-8")
            return 200, "application/json", body, ""
        if self.mode == "no_version":
            body = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "x"}}}
            ).encode("utf-8")
            return 200, "application/json", body, ""
        if self.mode == "echo":
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {
                        "code": -32000,
                        "message": f"Authorization: Bearer {self.token} rejected",
                    },
                }
            ).encode("utf-8")
            return 200, "application/json", body, f"X-Api-Key: {self.token}\r\n"
        if self.mode in ("sse", "sse_open"):
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "serverInfo": {"name": "sc", "version": "1"},
                    },
                }
            )
            body = f"event: message\ndata: {payload}\n\n".encode("utf-8")
            return 200, "text/event-stream", body, ""
        method = message.get("method")
        if method != "initialize" and session != self.session_id:
            return 400, "text/plain", b"missing session", ""
        if method == "notifications/initialized":
            self._initialized = True
            return 202, "text/plain", b"", ""
        if method == "tools/call":
            if not self._initialized:
                return 400, "text/plain", b"not initialized", ""
            name = (message.get("params") or {}).get("name")
            if name == "search":
                result: dict[str, Any] = {
                    "trechos": [
                        {
                            "id": "c1",
                            "arquivo": "darkfac/nota.md",
                            "secao": "Regras",
                            "onde": "p.1",
                            "texto": "timeout do supervisor",
                            "score": 0.92,
                        }
                    ]
                }
            else:
                result = {"id": "c1", "documento": "darkfac/nota.md", "trechos": [{"id": "c1", "texto": "ok"}]}
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode("utf-8")
            return 200, "application/json", body, ""
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "serverInfo": {"name": "sc", "version": "1"},
                },
            }
        ).encode("utf-8")
        issued = f"Mcp-Session-Id: {self.session_id}\r\n" if self.session_id else ""
        return 200, "application/json", body, issued


def _read_request(conn: socket.socket) -> tuple[dict[str, Any], str, bool, str]:
    conn.settimeout(2)
    data = b""
    while b"\r\n\r\n" not in data:
        piece = conn.recv(4096)
        if not piece:
            break
        data += piece
    head, _, rest = data.partition(b"\r\n\r\n")
    length = 0
    accept = ""
    has_auth = False
    session = ""
    for line in head.decode("iso-8859-1", errors="replace").split("\r\n"):
        lower = line.lower()
        if lower.startswith("content-length:"):
            length = int(line.split(":", 1)[1].strip() or "0")
        elif lower.startswith("accept:"):
            accept = line.split(":", 1)[1].strip()
        elif lower.startswith("authorization:"):
            has_auth = True
        elif lower.startswith("mcp-session-id:"):
            session = line.split(":", 1)[1].strip()
    while len(rest) < length:
        piece = conn.recv(4096)
        if not piece:
            break
        rest += piece
    raw = rest[:length]
    try:
        message = json.loads(raw.decode("utf-8")) if raw else {}
    except json.JSONDecodeError:
        message = {}
    return message if isinstance(message, dict) else {}, accept, has_auth, session


@pytest.fixture
def mcp_server():
    servers: list[FakeMcp] = []

    def start(mode: str, token: str = "") -> FakeMcp:
        server = FakeMcp(mode, token=token)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


def _client(url: str, tmp_path: Path) -> SegundoCerebroClient:
    return SegundoCerebroClient(mcp_url=url, repo_root=tmp_path)


def test_health_timeout_budget_is_short() -> None:
    assert DEFAULT_MCP_HEALTH_TIMEOUT <= 2.0
    assert CANONICAL_MCP_URL == "http://127.0.0.1:18788/mcp"


def test_default_endpoint_is_canonical(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEGUNDO_CEREBRO_MCP_URL", raising=False)
    monkeypatch.delenv("DARKFAC_KNOWLEDGE_MOCK", raising=False)
    assert SegundoCerebroClient().mcp_url == CANONICAL_MCP_URL


def test_legacy_sentinel_skips_http(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SEGUNDO_CEREBRO_MCP_URL", "off")
    missing = tmp_path / "ausente"
    client = SegundoCerebroClient(repo_root=missing)
    status = client.check_health()
    assert client.mcp_url is None
    assert status.available is False
    assert "not found" in (status.error_message or "")


def test_initialize_handshake_marks_server_available(mcp_server, tmp_path: Path) -> None:
    server = mcp_server("ok")
    status = _client(server.url, tmp_path).check_health(timeout_sec=1.0)
    assert status.available is True
    assert status.error_message is None
    assert status.mcp_endpoint == server.url
    assert server.requests[0]["body"]["method"] == "initialize"
    accept = server.requests[0]["accept"]
    assert "application/json" in accept
    assert "text/event-stream" in accept


def test_sse_open_stream_without_content_length_is_healthy(mcp_server, tmp_path: Path) -> None:
    server = mcp_server("sse_open")
    started = time.monotonic()
    status = _client(server.url, tmp_path).check_health(timeout_sec=1.0)
    assert status.available is True
    assert time.monotonic() - started < 0.9


def test_sse_keepalives_respect_overall_deadline(mcp_server, tmp_path: Path) -> None:
    server = mcp_server("sse_keepalive")
    started = time.monotonic()
    status = _client(server.url, tmp_path).check_health(timeout_sec=0.25)
    elapsed = time.monotonic() - started
    assert status.available is False
    assert (status.error_message or "").startswith("timeout:")
    assert elapsed < 0.9


def test_sse_initialize_is_healthy(mcp_server, tmp_path: Path) -> None:
    server = mcp_server("sse")
    status = _client(server.url, tmp_path).check_health(timeout_sec=1.0)
    assert status.available is True
    assert status.registered_tools == []


def test_open_socket_without_mcp_is_unavailable(mcp_server, tmp_path: Path) -> None:
    server = mcp_server("garbage")
    status = _client(server.url, tmp_path).check_health(timeout_sec=1.0)
    assert status.available is False
    assert status.registered_tools == []
    assert (status.error_message or "").startswith("invalid_response:")


def test_http_without_mcp_message_is_unavailable(mcp_server, tmp_path: Path) -> None:
    server = mcp_server("plain")
    status = _client(server.url, tmp_path).check_health(timeout_sec=1.0)
    assert status.available is False
    assert (status.error_message or "").startswith("invalid_response:")


def test_protocol_failure_and_missing_version(mcp_server, tmp_path: Path) -> None:
    for mode in ("protocol", "no_version"):
        server = mcp_server(mode)
        status = _client(server.url, tmp_path).check_health(timeout_sec=1.0)
        assert status.available is False
        assert (status.error_message or "").startswith("protocol_failure:")


def test_connection_refused_is_structured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(self, method: str, url: str, body: Any = None, headers: Any = None, encode_chunked: bool = False) -> None:
        raise ConnectionRefusedError(10061, "No connection could be made")

    monkeypatch.setattr("http.client.HTTPConnection.request", refuse)
    status = _client("http://127.0.0.1:9/mcp", tmp_path).check_health(timeout_sec=1.0)
    assert status.available is False
    assert (status.error_message or "").startswith("connection_refused:")
    parsed = json.loads(status.model_dump_json())
    assert parsed["available"] is False
    assert parsed["registered_tools"] == []


def test_hanging_socket_times_out_quickly(mcp_server, tmp_path: Path) -> None:
    server = mcp_server("hang")
    started = time.perf_counter()
    status = _client(server.url, tmp_path).check_health(timeout_sec=0.5)
    elapsed = time.perf_counter() - started
    assert status.available is False
    assert (status.error_message or "").startswith("timeout:")
    assert elapsed < 2.0


def test_diagnosis_drops_token_header_and_url_secrets(
    mcp_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SEGUNDO_CEREBRO_API_KEY", TOKEN)
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    server = mcp_server("echo", token=TOKEN)
    url = f"http://user:{TOKEN}@127.0.0.1:{server.port}/mcp?api_key={TOKEN}"
    caplog.set_level(logging.WARNING, logger="darkfac.knowledge.segundo_cerebro")
    status = _client(url, tmp_path).check_health(timeout_sec=1.0)
    assert status.available is False
    assert status.mcp_endpoint == f"http://127.0.0.1:{server.port}/mcp"
    assert server.requests[0]["has_auth"] is True
    _assert_clean(status.model_dump_json(), caplog.text)


def test_probe_exception_stays_inside_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SEGUNDO_CEREBRO_API_KEY", TOKEN)

    def boom(*_args, **_kwargs):
        raise RuntimeError(f"Authorization: Bearer {TOKEN} X-Api-Key: {TOKEN}")

    monkeypatch.setattr("core.knowledge.segundo_cerebro_client._post_mcp", boom)
    caplog.set_level(logging.WARNING, logger="darkfac.knowledge.segundo_cerebro")
    url = f"http://user:{TOKEN}@127.0.0.1:9/mcp?api_key={TOKEN}"
    status = _client(url, tmp_path).check_health(timeout_sec=0.5)
    assert status.available is False
    assert (status.error_message or "").startswith("protocol_failure:")
    _assert_clean(status.model_dump_json(), caplog.text, status.mcp_endpoint)


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:bad/mcp", "http://127.0.0.1:99999/mcp", "http://[::1/mcp"]
)
def test_malformed_url_is_unavailable_without_raising(url: str, tmp_path: Path) -> None:
    status = _client(url, tmp_path).check_health(timeout_sec=0.5)
    assert status.available is False
    assert status.mcp_endpoint == CANONICAL_MCP_URL
    assert (status.error_message or "").startswith("invalid_response:")


def test_sanitize_diagnostic_strips_header_and_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEGUNDO_CEREBRO_API_KEY", TOKEN)
    raw = f"Authorization: Bearer {TOKEN}\nhttp://user:{TOKEN}@127.0.0.1/mcp?api_key={TOKEN}"
    _assert_clean(sanitize_diagnostic(raw))


def test_search_when_down_has_no_citations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    def spy(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        called.append(tool_name)
        raise AssertionError("tool should not run")

    monkeypatch.setattr(SegundoCerebroClient, "_execute_mcp_tool", spy)
    port = _closed_port()
    client = _client(f"http://127.0.0.1:{port}/mcp", tmp_path)
    result = client.search(KnowledgeQuery(query="regras de timeout", project_id="darkfac"))
    assert result.status == "INSUFFICIENT_EVIDENCE"
    assert result.citations == []
    assert result.total_found == 0
    assert called == []


def test_other_calls_return_structured_error_when_down(tmp_path: Path) -> None:
    port = _closed_port()
    client = _client(f"http://127.0.0.1:{port}/mcp", tmp_path)
    note = client.read_note("chunk-1")
    related = client.neighbors("darkfac/nota.md")
    for payload in (note, related):
        assert payload["available"] is False
        assert payload["code"] == "mcp_unavailable"
        assert isinstance(payload["error"], str) and payload["error"]
        assert "citations" not in payload
    json.loads(json.dumps(note))
    json.loads(json.dumps(related))


def test_search_after_broken_tool_call_stays_insufficient(mcp_server, tmp_path: Path) -> None:
    server = mcp_server("init_then_drop")
    result = _client(server.url, tmp_path).search(KnowledgeQuery(query="timeout", project_id="darkfac"))
    assert result.status == "INSUFFICIENT_EVIDENCE"
    assert result.citations == []


@pytest.mark.parametrize("mode", ["ok", "stateless"])
def test_live_search_completes_mcp_lifecycle(mcp_server, tmp_path: Path, mode: str) -> None:
    server = mcp_server(mode)
    result = _client(server.url, tmp_path).search(
        KnowledgeQuery(query="timeout do supervisor", project_id="darkfac", min_score=0.55)
    )
    assert result.status == "FOUND"
    assert len(result.citations) == 1
    assert result.citations[0].file_path == "darkfac/nota.md"
    methods = [item["body"].get("method") for item in server.requests]
    # First initialize is the healthcheck; the tool call then runs its own full session.
    assert methods == ["initialize", "initialize", "notifications/initialized", "tools/call"]
    assert [item["session"] for item in server.requests] == ["", "", server.session_id, server.session_id]


def test_mock_search_still_returns_citations() -> None:
    client = SegundoCerebroClient(mock_mode=True)
    client.set_mock_corpus(
        [{"id": "1", "arquivo": "darkfac/a.md", "texto": "timeout supervisor", "score": 0.9}]
    )
    result = client.search(KnowledgeQuery(query="timeout", project_id="darkfac", min_score=0.5))
    assert result.status == "FOUND"
    assert result.citations


def test_cli_status_json_is_valid_and_redacted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SEGUNDO_CEREBRO_API_KEY", TOKEN)
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    port = _closed_port()
    monkeypatch.setenv("SEGUNDO_CEREBRO_MCP_URL", f"http://user:{TOKEN}@127.0.0.1:{port}/mcp?api_key={TOKEN}")
    caplog.set_level(logging.WARNING)
    code = main(["status", "--json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 1
    assert payload["available"] is False
    assert payload["mcp_endpoint"] == f"http://127.0.0.1:{port}/mcp"
    assert payload["error_message"].split(":", 1)[0] in {"connection_refused", "timeout"}
    _assert_clean(captured.out, captured.err, caplog.text)


def test_cli_status_survives_health_exception(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SEGUNDO_CEREBRO_API_KEY", TOKEN)

    def boom(self, timeout_sec: float = 2.0):
        raise RuntimeError(f"Authorization: Bearer {TOKEN}")

    monkeypatch.setattr(SegundoCerebroClient, "check_health", boom)
    caplog.set_level(logging.WARNING)
    code = main(["status", "--json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 1
    assert payload["available"] is False
    _assert_clean(captured.out, captured.err, caplog.text)


def test_cli_search_and_read_json_when_down(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    port = _closed_port()
    monkeypatch.setenv("SEGUNDO_CEREBRO_MCP_URL", f"http://127.0.0.1:{port}/mcp")
    monkeypatch.delenv("SEGUNDO_CEREBRO_API_KEY", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    search_code = main(["search", "regras de timeout", "--json"])
    search_out = capsys.readouterr().out
    search_payload = json.loads(search_out)
    assert search_code == 0
    assert search_payload["status"] == "INSUFFICIENT_EVIDENCE"
    assert search_payload["citations"] == []

    read_code = main(["read", "chunk-1", "--json"])
    read_payload = json.loads(capsys.readouterr().out)
    assert read_code == 0
    assert read_payload["available"] is False
    assert read_payload["code"] == "mcp_unavailable"
    assert "citations" not in read_payload


def test_invalid_url_query_client_secret_is_redacted_from_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SEGUNDO_CEREBRO_API_KEY", TOKEN)
    caplog.set_level(logging.WARNING, logger="darkfac.knowledge.segundo_cerebro")
    url = f"http://127.0.0.1:9/mcp?client_secret={TOKEN}&invalid=unescaped space"
    status = _client(url, tmp_path).check_health(timeout_sec=0.5)
    assert status.available is False
    assert (status.error_message or "").startswith("invalid_response:")
    _assert_clean(status.model_dump_json(), caplog.text, status.mcp_endpoint)
