"""Segundo Cérebro MCP Client for Dark Factory (HF-22).

Connects to the mature Segundo Cérebro MCP server (C:\\dev\\SegundoCerebro), providing
typed retrieval, strict fail-closed anti-hallucination checks, and multi-project segregation.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from core.line.agent_cli import redact_secrets

from .models import (
    KnowledgeCitation,
    KnowledgeQuery,
    KnowledgeQueryResult,
    SecondBrainStatus,
)

logger = logging.getLogger("darkfac.knowledge.segundo_cerebro")

DEFAULT_SEGUNDO_CEREBRO_ROOT = Path(r"C:\dev\SegundoCerebro")
DEFAULT_VENV_PYTHON = DEFAULT_SEGUNDO_CEREBRO_ROOT / ".venv" / "Scripts" / "python.exe"
CANONICAL_MCP_URL = "http://127.0.0.1:18788/mcp"
DEFAULT_MCP_HEALTH_TIMEOUT = 2.0
DEFAULT_MCP_HTTP_TIMEOUT = DEFAULT_MCP_HEALTH_TIMEOUT
MCP_PROTOCOL_VERSION = "2025-03-26"
_LOCAL_URL_SENTINELS = {"", "off", "stdio", "local", "0", "false", "none"}
_SECRET_ENV_NAMES = (
    "SEGUNDO_CEREBRO_API_KEY",
    "MCP_AUTH_TOKEN",
    "SEGUNDO_CEREBRO_TOKEN",
)
_HEADER_ASSIGNMENT = re.compile(
    r"(?i)\b(?:authorization|proxy-authorization|x-api-key|api-key)\b\s*[:=][^\n\r]+"
)
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")
_USERINFO = re.compile(r"(?i)(https?://)(?:[^/\s@]+)@")
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:[a-z0-9._-]*?(?:token|secret|key|auth|password|passwd|pwd|credential|signature|sig|jwt)|sid)=)[^&\s'\"]+"
)
_DIAGNOSIS = {
    "connection_refused": "connection_refused: MCP recusou a conexao em {endpoint}",
    "timeout": "timeout: MCP nao respondeu em {timeout:.1f}s ({endpoint})",
    "invalid_response": "invalid_response: resposta HTTP sem mensagem MCP valida em {endpoint}",
    "protocol_failure": "protocol_failure: handshake MCP rejeitado em {endpoint}",
}


def resolve_mcp_url(explicit: Optional[str]) -> Optional[str]:
    """Resolve the MCP URL. Empty sentinels keep the legacy local runner."""
    if explicit is not None:
        cleaned = explicit.strip()
        return None if cleaned.lower() in _LOCAL_URL_SENTINELS else cleaned
    env = os.getenv("SEGUNDO_CEREBRO_MCP_URL")
    if env is None:
        return CANONICAL_MCP_URL
    cleaned = env.strip()
    return None if cleaned.lower() in _LOCAL_URL_SENTINELS else cleaned


def sanitize_diagnostic(text: Optional[str]) -> str:
    """Drop tokens, header assignments and URL secrets from a diagnostic string."""
    if not text:
        return ""
    out = redact_secrets(str(text))
    for name in _SECRET_ENV_NAMES:
        value = os.environ.get(name, "")
        if len(value) >= 6:
            out = out.replace(value, "[REDACTED]")
    out = _HEADER_ASSIGNMENT.sub("[REDACTED]", out)
    out = _BEARER.sub("[REDACTED]", out)
    out = _USERINFO.sub(r"\1", out)
    out = _QUERY_SECRET.sub(r"\1[REDACTED]", out)
    return out


def _public_endpoint(url: str) -> str:
    """Return scheme/host/port/path only. Userinfo and query never leave this function."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port_number = parsed.port  # raises ValueError on a non-numeric or out-of-range port
    except ValueError:
        return CANONICAL_MCP_URL
    if parsed.scheme not in ("http", "https") or not host:
        return CANONICAL_MCP_URL
    if ":" in host:
        host = f"[{host}]"
    port = f":{port_number}" if port_number else ""
    path = parsed.path or ""
    return sanitize_diagnostic(f"{parsed.scheme}://{host}{port}{path}")


def _diagnosis(kind: str, endpoint: str, timeout_sec: float) -> str:
    template = _DIAGNOSIS.get(kind, _DIAGNOSIS["protocol_failure"])
    return sanitize_diagnostic(
        template.format(endpoint=_public_endpoint(endpoint), timeout=timeout_sec)
    )


def _failure_kind(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        err_no = getattr(exc, "errno", None)
        refused = {errno.ECONNREFUSED, getattr(errno, "WSAECONNREFUSED", 10061), 10061, 1225}
        timed_out = {errno.ETIMEDOUT, getattr(errno, "WSAETIMEDOUT", 10060), 10060}
        if winerror in refused or err_no in refused:
            return "connection_refused"
        if winerror in timed_out or err_no in timed_out:
            return "timeout"
        return "invalid_response"
    if isinstance(exc, (http.client.HTTPException, json.JSONDecodeError, UnicodeError, ValueError)):
        return "invalid_response"
    return "protocol_failure"


def _tool_timeout() -> float:
    raw = os.getenv("SEGUNDO_CEREBRO_TIMEOUT", "5")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 5.0
    if value <= 0:
        return 5.0
    return value


def _auth_headers() -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
    }
    token = os.getenv("SEGUNDO_CEREBRO_API_KEY") or os.getenv("MCP_AUTH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _parse_mcp_body(raw: bytes, content_type: str) -> Optional[dict]:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    lowered = content_type.lower()
    streamed = "text/event-stream" in lowered or text.startswith(("data:", "event:", ":"))
    if streamed:
        decoded: Optional[dict] = None
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("data:"):
                continue
            data = stripped[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                item = json.loads(data)
            except json.JSONDecodeError:
                return None
            if isinstance(item, dict):
                decoded = item
        return decoded
    try:
        item = json.loads(text)
    except json.JSONDecodeError:
        return None
    return item if isinstance(item, dict) else None


def _classify_message(payload: dict, *, expect: str) -> str:
    if payload.get("jsonrpc") != "2.0":
        return "invalid_response"
    if "error" in payload and "result" not in payload:
        return "protocol_failure"
    result = payload.get("result")
    if not isinstance(result, dict):
        return "protocol_failure"
    if expect == "initialize":
        version = result.get("protocolVersion")
        if not isinstance(version, str) or not version.strip():
            return "protocol_failure"
    return "ok"


def _apply_remaining_timeout(resp: http.client.HTTPResponse, deadline: float) -> float:
    """Enforce wall-clock ``deadline`` across keepalives by clamping socket timeout and checking expiry."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("mcp_read_deadline_exceeded")
    raw = getattr(getattr(resp, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        try:
            sock.settimeout(max(0.01, remaining))
        except OSError:
            pass
    return remaining


def _read_mcp_body(resp: http.client.HTTPResponse, *, deadline: Optional[float] = None) -> bytes:
    content_type = resp.getheader("Content-Type") or ""
    buf = bytearray()
    while len(buf) < 65536:
        if deadline is not None:
            _apply_remaining_timeout(resp, deadline)
        want = min(4096, 65536 - len(buf))
        # read1 devolve o que ja chegou; read(n) bloquearia em SSE aberto sem Content-Length.
        chunk = resp.read1(want) if hasattr(resp, "read1") else resp.read(want)
        if not chunk:
            break
        buf.extend(chunk)
        if _parse_mcp_body(bytes(buf), content_type) is not None:
            break
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("mcp_read_deadline_exceeded")
    return bytes(buf)


@dataclass(frozen=True)
class _McpHttpResult:
    kind: str
    payload: Optional[dict]
    http_status: Optional[int]
    session_id: Optional[str] = None


def _post_mcp(
    url: str,
    message: Dict[str, Any],
    timeout_sec: float,
    *,
    expect: str,
    session_id: Optional[str] = None,
) -> _McpHttpResult:
    """POST one JSON-RPC message and classify the MCP/HTTP reply. Never raises.

    ``expect="notification"`` accepts any 2xx without a body, as the server owes no reply.
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        if parsed.scheme not in ("http", "https") or not host:
            return _McpHttpResult("invalid_response", None, None)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        body = json.dumps(message).encode("utf-8")
        deadline = time.monotonic() + max(0.05, float(timeout_sec))
        connection_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = connection_cls(host, port, timeout=timeout_sec)
        headers = _auth_headers()
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            if expect == "notification":
                kind = "ok" if 200 <= status < 300 else "protocol_failure"
                return _McpHttpResult(kind, None, status)
            raw = _read_mcp_body(resp, deadline=deadline)
            issued_session = resp.getheader("Mcp-Session-Id")
            content_type = resp.getheader("Content-Type") or ""
        finally:
            conn.close()
    except Exception as exc:
        kind = _failure_kind(exc)
        detail = "invalid_url" if isinstance(exc, http.client.InvalidURL) else sanitize_diagnostic(str(exc))
        logger.warning(
            "[MCP] POST %s falhou (%s): %s",
            _public_endpoint(url),
            type(exc).__name__,
            detail,
        )
        return _McpHttpResult(kind, None, None)

    payload = _parse_mcp_body(raw, content_type)
    if payload is None:
        return _McpHttpResult("invalid_response", None, status)
    kind = _classify_message(payload, expect=expect)
    if kind == "ok" and not (200 <= status < 300):
        kind = "protocol_failure"
    return _McpHttpResult(kind, payload, status, issued_session)


def _initialize_message() -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "darkfac-knowledge", "version": "1"},
        },
    }


def _open_mcp_session(url: str, timeout_sec: float) -> _McpHttpResult:
    """Run the MCP lifecycle: initialize, then notifications/initialized. Never raises.

    On success ``session_id`` holds the server's Mcp-Session-Id, or None for stateless servers.
    """
    opened = _post_mcp(url, _initialize_message(), timeout_sec, expect="initialize")
    if opened.kind != "ok":
        return opened
    notified = _post_mcp(
        url,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        timeout_sec,
        expect="notification",
        session_id=opened.session_id,
    )
    return opened if notified.kind == "ok" else notified


def _registered_tools(payload: Optional[dict]) -> List[str]:
    if not isinstance(payload, dict):
        return []
    result = payload.get("result")
    if not isinstance(result, dict):
        return []
    tools = result.get("tools")
    if not isinstance(tools, list):
        return []
    names: List[str] = []
    for item in tools:
        if isinstance(item, str) and item:
            names.append(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
    return names


def _structured_error(kind: str, endpoint: str, timeout_sec: float, *, code: str) -> Dict[str, Any]:
    return {
        "error": _diagnosis(kind, endpoint, timeout_sec),
        "code": code,
        "available": False,
    }


def _unwrap_tool_payload(payload: dict) -> Dict[str, Any]:
    if "error" in payload and "result" not in payload:
        return {
            "error": "protocol_failure: handshake MCP rejeitado",
            "code": "mcp_request_failed",
            "available": False,
        }
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    if not isinstance(result, dict):
        return {
            "error": "invalid_response: resposta HTTP sem mensagem MCP valida",
            "code": "mcp_request_failed",
            "available": False,
        }
    content = result.get("content")
    if isinstance(content, list):
        texts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        joined = "\n".join(texts).strip()
        if result.get("isError") is True:
            return {
                "error": sanitize_diagnostic(joined) or "protocol_failure: handshake MCP rejeitado",
                "code": "mcp_request_failed",
                "available": False,
            }
        if joined.startswith("{"):
            try:
                parsed = json.loads(joined)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
    return result


class SegundoCerebroClient:
    """Headless MCP client for Segundo Cérebro retrieval and provenance audit."""

    def __init__(
        self,
        repo_root: Optional[Path] = None,
        python_exe: Optional[Path] = None,
        mock_mode: bool = False,
        mcp_url: Optional[str] = None,
    ) -> None:
        self.repo_root = repo_root or Path(
            os.getenv("SEGUNDO_CEREBRO_ROOT", str(DEFAULT_SEGUNDO_CEREBRO_ROOT))
        )
        self.python_exe = python_exe or Path(
            os.getenv("SEGUNDO_CEREBRO_PYTHON", str(DEFAULT_VENV_PYTHON))
        )
        self.mcp_url = resolve_mcp_url(mcp_url)
        # Mock mode allows deterministic testing in headless environments without dependencies
        self.mock_mode = mock_mode or os.getenv("DARKFAC_KNOWLEDGE_MOCK", "0") in ("1", "true", "yes")
        self._mock_corpus: List[Dict[str, Any]] = []

    def set_mock_corpus(self, items: List[Dict[str, Any]]) -> None:
        """Inject test documents for offline mock testing."""
        self._mock_corpus = items
        self.mock_mode = True

    def check_health(self, timeout_sec: float = DEFAULT_MCP_HEALTH_TIMEOUT) -> SecondBrainStatus:
        """Probe the MCP/HTTP endpoint. An open socket without a valid MCP reply is down."""
        try:
            return self._check_health(timeout_sec)
        except Exception as exc:
            endpoint = _public_endpoint(self.mcp_url or CANONICAL_MCP_URL)
            logger.warning(
                "[MCP] Segundo Cerebro healthcheck falhou (%s): %s",
                type(exc).__name__,
                sanitize_diagnostic(str(exc)),
            )
            return SecondBrainStatus(
                available=False,
                mcp_endpoint=endpoint,
                registered_tools=[],
                corpus_root=None,
                error_message=_diagnosis("protocol_failure", endpoint, timeout_sec),
            )

    def _check_health(self, timeout_sec: float) -> SecondBrainStatus:
        if timeout_sec <= 0:
            timeout_sec = DEFAULT_MCP_HEALTH_TIMEOUT
        if self.mock_mode:
            return SecondBrainStatus(
                available=True,
                mcp_endpoint="mock://segundocerebro",
                registered_tools=["search", "read_note", "neighbors", "list_folder", "outline", "get_document"],
                corpus_root=str(self.repo_root),
                error_message=None,
            )

        if self.mcp_url:
            endpoint = _public_endpoint(self.mcp_url)
            probed = _post_mcp(self.mcp_url, _initialize_message(), timeout_sec, expect="initialize")
            if probed.kind == "ok":
                return SecondBrainStatus(
                    available=True,
                    mcp_endpoint=endpoint,
                    registered_tools=_registered_tools(probed.payload),
                    corpus_root=str(self.repo_root) if self.repo_root.exists() else None,
                    error_message=None,
                )
            logger.warning("[MCP] Segundo Cerebro indisponivel em %s (%s)", endpoint, probed.kind)
            return SecondBrainStatus(
                available=False,
                mcp_endpoint=endpoint,
                registered_tools=[],
                corpus_root=None,
                error_message=_diagnosis(probed.kind, endpoint, timeout_sec),
            )

        if not self.repo_root.exists():
            return SecondBrainStatus(
                available=False,
                mcp_endpoint=str(self.python_exe),
                registered_tools=[],
                corpus_root=None,
                error_message=f"SegundoCerebro root not found at '{self.repo_root}'",
            )

        python_binary = self.python_exe if self.python_exe.exists() else Path(sys.executable)
        server_script = self.repo_root / "src" / "segundocerebro" / "mcp" / "server.py"
        if not server_script.exists():
            return SecondBrainStatus(
                available=False,
                mcp_endpoint=str(python_binary),
                registered_tools=[],
                corpus_root=str(self.repo_root),
                error_message=f"Server entrypoint not found at '{server_script}'",
            )

        return SecondBrainStatus(
            available=True,
            mcp_endpoint=f"{python_binary} -m segundocerebro.mcp.server",
            registered_tools=["search", "read_note", "neighbors", "list_folder", "outline", "get_document", "pack_folder"],
            corpus_root=str(self.repo_root),
            error_message=None,
        )

    def _execute_mcp_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a tool on the Segundo Cérebro MCP server via HTTP, stdio, or direct import."""
        if self.mock_mode:
            return self._mock_execute(tool_name, arguments)

        if self.mcp_url:
            return self._call_http_tool(tool_name, arguments)

        # Build execution environment
        python_bin = str(self.python_exe) if self.python_exe.exists() else sys.executable
        src_path = str(self.repo_root / "src")

        # Command runner that invokes tool directly or via JSON-RPC
        # We invoke a minimal Python runner that leverages segundocerebro library directly if available
        # or initiates the stdio MCP session
        script = f"""
import sys, json, os
from pathlib import Path
sys.path.insert(0, r'{src_path}')
try:
    from segundocerebro.config import carregar
    from segundocerebro.mcp.busca import _registrar_search
    # Fast query execution helper
    from segundocerebro.index.store import Store
    from segundocerebro.index.embeddings import Embedder, MODELOS
    from segundocerebro.retrieve.hybrid import BuscaHibrida

    cfg = carregar()
    base = cfg.bases[0] if cfg and cfg.bases else None
    
    indice_target = os.environ.get("SEGUNDO_CEREBRO_INDICE")
    if not indice_target:
        local_idx = Path(r'{self.repo_root}') / "index"
        if local_idx.exists():
            indice_target = str(local_idx)
        elif base:
            indice_target = base.indice
        else:
            indice_target = "index"

    modelo_nome = getattr(base, "modelo", "e5-large") if base else "e5-large"
    embedder = Embedder(modelo_nome, threads=4)
    store = Store(indice_target, embedder.dim)
    busca = BuscaHibrida(store, embedder)

    args = json.loads(sys.argv[1])
    tool = sys.argv[2]

    if tool == "search":
        acertos = busca.buscar_chunks(
            args.get("consulta", ""),
            k=args.get("k", 8),
            contexto=args.get("contexto", 1),
            pasta=args.get("pasta", "")
        )
        trechos = []
        for a in acertos:
            trechos.append({{
                "id": getattr(a, "id", getattr(a, "chunk_id", "")),
                "arquivo": a.path,
                "secao": a.trilha or "",
                "onde": a.locator or "",
                "texto": a.texto,
                "score": round(float(a.score), 5),
                "achado_por": getattr(a, "origem", "hybrid"),
            }})
        print(json.dumps({{"trechos": trechos}}))
    else:
        print(json.dumps({{"error": f"Tool '{{tool}}' not implemented in direct runner"}}))
except Exception as exc:
    print(json.dumps({{"error": str(exc)}}))
"""

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = src_path

        try:
            cmd = [python_bin, "-c", script, json.dumps(arguments), tool_name]
            timeout_sec = int(os.getenv("SEGUNDO_CEREBRO_TIMEOUT", "60"))
            result = subprocess.run(
                cmd,
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                check=False,
            )
            if result.returncode != 0:
                detail = sanitize_diagnostic(result.stderr.strip() or f"Process exited with {result.returncode}")
                logger.warning("Segundo Cerebro command failed: %s", detail)
                return {"error": detail, "code": "mcp_request_failed", "available": False}

            raw_out = result.stdout.strip()
            # Extract last json line in case of warnings
            for line in reversed(raw_out.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    parsed = json.loads(line)
                    if isinstance(parsed, dict) and "error" in parsed:
                        parsed["error"] = sanitize_diagnostic(str(parsed["error"]))
                        parsed.setdefault("code", "mcp_request_failed")
                        parsed.setdefault("available", False)
                    return parsed
            detail = sanitize_diagnostic(f"Invalid json output from server: {raw_out}")
            return {"error": detail, "code": "mcp_request_failed", "available": False}

        except Exception as exc:
            detail = sanitize_diagnostic(f"{type(exc).__name__}")
            logger.error("Failed to invoke Segundo Cerebro MCP tool: %s", detail)
            return {"error": detail, "code": "mcp_request_failed", "available": False}

    def _call_http_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Call one MCP tool over HTTP. Failures become a structured error and never raise."""
        timeout = _tool_timeout()
        endpoint = _public_endpoint(self.mcp_url or CANONICAL_MCP_URL)
        message = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        probed = _open_mcp_session(self.mcp_url or "", timeout)
        if probed.kind == "ok":
            probed = _post_mcp(
                self.mcp_url or "", message, timeout, expect="tool", session_id=probed.session_id
            )
        if probed.kind != "ok" or not isinstance(probed.payload, dict):
            code = "mcp_unavailable" if probed.kind in {"connection_refused", "timeout"} else "mcp_request_failed"
            logger.warning("[MCP] tool %s degradada em %s (%s)", tool_name, endpoint, probed.kind)
            return _structured_error(probed.kind, endpoint, timeout, code=code)
        unwrapped = _unwrap_tool_payload(probed.payload)
        if "error" in unwrapped and isinstance(unwrapped["error"], str):
            unwrapped["error"] = sanitize_diagnostic(unwrapped["error"])
        return unwrapped

    def _degraded_tool_response(self) -> Optional[Dict[str, Any]]:
        """Structured error when the remote MCP is down. None means the call may proceed."""
        if self.mock_mode or not self.mcp_url:
            return None
        health = self.check_health()
        if health.available:
            return None
        return {
            "error": health.error_message or "mcp_unavailable: MCP indisponivel",
            "code": "mcp_unavailable",
            "available": False,
        }

    def _mock_execute(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Simulate MCP server responses for tests."""
        if tool_name == "search":
            query = arguments.get("consulta", "").lower()
            k = arguments.get("k", 5)
            pasta = arguments.get("pasta", "")

            results = []
            for doc in self._mock_corpus:
                doc_text = doc.get("texto", "")
                doc_path = doc.get("arquivo", "")
                if pasta and not doc_path.startswith(pasta):
                    continue

                # Calculate naive overlap score
                words = set(query.split())
                doc_words = set(doc_text.lower().split())
                overlap = len(words.intersection(doc_words))
                score = min(1.0, overlap / max(1, len(words))) if words else 0.0

                # Override with preset score if present
                if "score" in doc:
                    score = float(doc["score"])

                if score > 0.0 or "score" in doc:
                    results.append({
                        "id": doc.get("id", f"chk-{len(results)+1}"),
                        "arquivo": doc_path,
                        "secao": doc.get("secao", ""),
                        "onde": doc.get("onde", "p.1"),
                        "texto": doc_text,
                        "score": score,
                        "achado_por": "mock",
                    })

            results.sort(key=lambda x: x["score"], reverse=True)
            return {"trechos": results[:k]}

        if tool_name == "read_note":
            target_id = arguments.get("id", "")
            for doc in self._mock_corpus:
                if doc.get("id") == target_id:
                    return {
                        "id": target_id,
                        "documento": doc.get("arquivo", ""),
                        "trechos": [{"id": target_id, "texto": doc.get("texto", "")}],
                    }
            return {"error": "trecho_nao_encontrado"}

        return {"error": f"Tool '{tool_name}' not supported in mock"}

    def _insufficient(self, query: KnowledgeQuery, elapsed_ms: float = 0.0) -> KnowledgeQueryResult:
        return KnowledgeQueryResult(
            status="INSUFFICIENT_EVIDENCE",
            query=query.query,
            project_id=query.project_id,
            citations=[],
            total_found=0,
            execution_time_ms=elapsed_ms,
        )

    def search(self, query: KnowledgeQuery) -> KnowledgeQueryResult:
        """
        Execute knowledge query with strict fail-closed anti-hallucination and project isolation.
        """
        try:
            return self._search(query)
        except Exception as exc:
            logger.warning("[MCP] busca degradada (%s)", type(exc).__name__)
            return self._insufficient(query)

    def _search(self, query: KnowledgeQuery) -> KnowledgeQueryResult:
        degraded = self._degraded_tool_response()
        if degraded is not None:
            logger.warning(
                "[MCP] Segundo Cerebro MCP endpoint unavailable (%s); failing fast in degraded state.",
                sanitize_diagnostic(str(degraded.get("error") or "")),
            )
            return self._insufficient(query)

        start_time = time.perf_counter()

        # Build tool arguments
        pasta_filter = query.root_folder or ""

        args = {
            "consulta": query.query,
            "k": query.k,
            "contexto": 1 if query.include_neighbors else 0,
            "pasta": pasta_filter,
        }

        mcp_res = self._execute_mcp_tool("search", args)
        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)

        if "error" in mcp_res:
            logger.warning(
                "Retrieval returned error: %s",
                sanitize_diagnostic(str(mcp_res.get("error"))),
            )
            return self._insufficient(query, elapsed_ms)

        trechos = mcp_res.get("trechos", [])
        citations: List[KnowledgeCitation] = []

        for item in trechos:
            raw_score = float(item.get("score", 0.0))
            # Normalize RRF scores (typically 0.01 - 0.035) to 0.0 - 1.0 scale
            score = raw_score if raw_score >= 0.1 else min(1.0, round(raw_score * 30.0, 4))
            
            # Fail-Closed Rule: Strictly reject any chunk below min_score
            if score < query.min_score:
                continue

            doc_path = item.get("arquivo", "")
            # Project Segregation Rule:
            # If query is for a specific project, ensure doc belongs to project or is shared/global
            detected_project = "shared"
            parts = Path(doc_path).parts
            if parts and parts[0] in ("darkfac", "atrium", "jarvis"):
                detected_project = parts[0]

            if query.project_id not in ("shared", "global", "all"):
                if detected_project != "shared" and detected_project != query.project_id:
                    # Isolated: cannot access other tenant's private documents
                    continue

            content = item.get("texto", "").strip()
            provenance_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

            citation = KnowledgeCitation(
                id=str(item.get("id", "")),
                file_path=doc_path,
                section=item.get("secao", ""),
                locator=item.get("onde", ""),
                content=content,
                score=score,
                provenance_hash=provenance_hash,
                project_id=detected_project,
            )
            citations.append(citation)

        status = "FOUND" if citations else "INSUFFICIENT_EVIDENCE"

        return KnowledgeQueryResult(
            status=status,
            query=query.query,
            project_id=query.project_id,
            citations=citations,
            total_found=len(trechos),
            execution_time_ms=elapsed_ms,
        )

    def _safe_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Run a non-search tool. MCP outages become a structured error and never raise."""
        try:
            blocked = self._degraded_tool_response()
            if blocked is not None:
                return blocked
            result = self._execute_mcp_tool(tool_name, arguments)
            if not isinstance(result, dict):
                return _structured_error(
                    "invalid_response",
                    self.mcp_url or CANONICAL_MCP_URL,
                    DEFAULT_MCP_HEALTH_TIMEOUT,
                    code="mcp_request_failed",
                )
            if result.get("available") is False and "error" in result:
                result["error"] = sanitize_diagnostic(str(result["error"]))
                result.setdefault("code", "mcp_request_failed")
            return result
        except Exception as exc:
            logger.warning("[MCP] %s degradada (%s)", tool_name, type(exc).__name__)
            return _structured_error(
                "protocol_failure",
                self.mcp_url or CANONICAL_MCP_URL,
                DEFAULT_MCP_HEALTH_TIMEOUT,
                code="mcp_request_failed",
            )

    def read_note(self, chunk_id: str, janela: int = 1) -> Dict[str, Any]:
        """Read full surrounding context of a chunk by ID."""
        return self._safe_tool("read_note", {"id": chunk_id, "janela": janela})

    def neighbors(self, file_path: str, limite: int = 5) -> Dict[str, Any]:
        """Traverse relationship graph for cited entities and related docs."""
        return self._safe_tool("neighbors", {"arquivo": file_path, "limite": limite})
