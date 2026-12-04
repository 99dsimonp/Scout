"""Read-only MCP diagnostics server (Streamable HTTP, JSON responses only).

The server is stateless: it has no sessions and no SSE streams. Every request
needs the bearer token.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

from . import __version__
from .config import AppConfig, ConfigError, CredentialStore
from .mcp_tools import DiagnosticTools, ToolError

LOG = logging.getLogger(__name__)

ENDPOINT = "/mcp"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MAX_BODY_BYTES = 65536
REQUEST_TIMEOUT_SECONDS = 30

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602


class McpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: Tuple[str, int], token: str, tools: DiagnosticTools):
        self.address_family = socket.AF_INET6 if ipaddress.ip_address(address[0]).version == 6 else socket.AF_INET
        self.token = token
        self.tools = tools
        super().__init__(address, McpRequestHandler)


def create_server(config: AppConfig, credentials: CredentialStore) -> McpServer:
    if not config.mcp.enabled:
        raise ConfigError("the MCP server is disabled; set enabled = true in the [mcp] section")
    token = credentials.read(config.mcp.token_credential)
    if not token:
        raise ConfigError("systemd credential {} is empty".format(config.mcp.token_credential))
    return McpServer((config.mcp.listen_address, config.mcp.port), token, DiagnosticTools(config))


def _loopback_origin(origin: str) -> bool:
    try:
        host = urlsplit(origin).hostname
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _error(message_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


def _result(message_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


class McpRequestHandler(BaseHTTPRequestHandler):
    server: McpServer
    timeout = REQUEST_TIMEOUT_SECONDS
    server_version = "scout-mcp/" + __version__

    def log_message(self, format: str, *args: Any) -> None:
        LOG.info("%s %s", self.address_string(), format % args)

    def do_POST(self) -> None:
        if not self._admitted():
            return
        version = self.headers.get("MCP-Protocol-Version")
        if version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
            self._send_json(400, _error(None, INVALID_REQUEST, "Unsupported MCP-Protocol-Version: {}".format(version)))
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._send_json(411, _error(None, INVALID_REQUEST, "Content-Length is necessary"))
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, _error(None, INVALID_REQUEST, "The request body is larger than {} bytes".format(MAX_BODY_BYTES)))
            return
        try:
            message = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, _error(None, PARSE_ERROR, "Parse error"))
            return
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            self._send_json(400, _error(None, INVALID_REQUEST, "The body must be one JSON-RPC 2.0 message"))
            return
        if "method" not in message:
            if "id" in message and ("result" in message or "error" in message):
                self._send_empty(202)
            else:
                self._send_json(400, _error(None, INVALID_REQUEST, "Invalid Request"))
            return
        if "id" not in message:
            self._send_empty(202)
            return
        message_id = message["id"]
        if isinstance(message_id, bool) or not isinstance(message_id, (str, int)) or not isinstance(message["method"], str):
            self._send_json(400, _error(None, INVALID_REQUEST, "Invalid Request"))
            return
        params = message.get("params", {})
        if not isinstance(params, dict):
            self._send_json(200, _error(message_id, INVALID_PARAMS, "params must be an object"))
            return
        self._send_json(200, self._dispatch(message_id, message["method"], params))

    def do_GET(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def _method_not_allowed(self) -> None:
        if self._admitted():
            self._send_empty(405, {"Allow": "POST"})

    def _admitted(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is not None and not _loopback_origin(origin):
            self._send_json(403, _error(None, INVALID_REQUEST, "Origin is not allowed"))
            return False
        if urlsplit(self.path).path != ENDPOINT:
            self._send_empty(404)
            return False
        authorization = self.headers.get("Authorization", "")
        scheme, _, token = authorization.partition(" ")
        expected = self.server.token.encode("utf-8")
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode("utf-8"), expected):
            self._send_empty(401, {"WWW-Authenticate": "Bearer"})
            return False
        return True

    def _dispatch(self, message_id: Any, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "initialize":
            requested = params.get("protocolVersion")
            return _result(message_id, {
                "protocolVersion": requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "scout", "version": __version__},
                "instructions": "Read-only diagnostics of one Scout host. The tools never change Scout state.",
            })
        if method == "ping":
            return _result(message_id, {})
        if method == "tools/list":
            return _result(message_id, {"tools": self.server.tools.definitions()})
        if method == "tools/call":
            return self._call_tool(message_id, params)
        return _error(message_id, METHOD_NOT_FOUND, "Method not found: {}".format(method))

    def _call_tool(self, message_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not self.server.tools.has(name):
            return _error(message_id, INVALID_PARAMS, "Unknown tool: {}".format(name))
        try:
            text = self.server.tools.call(name, params.get("arguments", {}))
            is_error = False
        except ToolError as exc:
            text, is_error = str(exc), True
        except Exception:
            LOG.exception("MCP tool failed tool=%s", name)
            text, is_error = "The tool failed. The server log has the details.", True
        return _result(message_id, {"content": [{"type": "text", "text": text}], "isError": is_error})

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int, headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", "0")
        self.end_headers()


def serve(config: AppConfig, credentials: CredentialStore) -> None:
    server = create_server(config, credentials)
    LOG.info("MCP diagnostics server listening address=%s port=%s", config.mcp.listen_address, config.mcp.port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
