"""Stdio MCP server that forwards Claude permission prompts to the bridge's approval broker.

Claude Code (`--permission-prompt-tool mcp__<server>__<tool>`) calls the tool with
`{"tool_name": ..., "input": {...}, "tool_use_id": ...}` and expects one text content block holding
`{"behavior": "allow", "updatedInput": {...}}` or `{"behavior": "deny", "message": "..."}`.
Anything that goes wrong on the way to the broker is answered with deny (fail closed).

This module imports nothing from feishu_bridge at import time so the Claude runner can import it
without an import cycle through feishu_bridge.runners.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

if TYPE_CHECKING:
    from feishu_bridge.runners.base import ApprovalChannel

SOCKET_ENV = "FEISHU_BRIDGE_APPROVAL_SOCKET"
TOKEN_ENV = "FEISHU_BRIDGE_APPROVAL_TOKEN"

# "default": reads and read-only commands (ls, git status, grep) run without asking; edits, writes and
# other commands ask. "acceptEdits" would also auto-run workspace edits and rm/mv/mkdir, so `rm -rf build`
# would never reach the owner.
ASK_PERMISSION_MODE = "default"

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_ANSWER_BYTES = 1 << 20

DENIED_BY_USER = "用户在飞书拒绝了该操作"
DENIED_UNREACHABLE = "无法连接飞书审批服务，操作已拒绝"
DENIED_NOT_CONFIGURED = "未配置飞书审批通道，操作已拒绝"
DENIED_BAD_ANSWER = "飞书审批服务返回了无效结果，操作已拒绝"
DENIED_BAD_REQUEST = "审批请求格式错误，操作已拒绝"


def claude_permission_args(channel: ApprovalChannel) -> list[str]:
    """Extra `claude -p` arguments that route permission prompts through this server (access="ask")."""
    from feishu_bridge.runners.base import APPROVAL_MCP_SERVER, APPROVAL_MODULE, APPROVAL_TOOL

    # `python -m` would put the agent's workspace first on sys.path, so a repo with its own json.py or
    # socket.py could break (or replace) the approval gate. Drop cwd entries and make this package importable
    # even when the bridge runs from a source checkout.
    package_root = str(Path(__file__).resolve().parent.parent)
    bootstrap = (
        "import sys; sys.path[:] = [p for p in sys.path if p not in ('', '.')]; "
        f"sys.path.insert(0, {package_root!r}); from {APPROVAL_MODULE} import main; main()"
    )
    config = {
        "mcpServers": {
            APPROVAL_MCP_SERVER: {
                "type": "stdio",
                "command": sys.executable,
                "args": ["-c", bootstrap],
                "env": {SOCKET_ENV: channel.socket_path, TOKEN_ENV: channel.token},
            }
        }
    }
    return [
        "--permission-mode",
        ASK_PERMISSION_MODE,
        "--mcp-config",
        json.dumps(config, ensure_ascii=False),
        "--permission-prompt-tool",
        f"mcp__{APPROVAL_MCP_SERVER}__{APPROVAL_TOOL}",
    ]


def _allow(tool_input: dict[str, Any]) -> dict[str, Any]:
    return {"behavior": "allow", "updatedInput": tool_input}


def _deny(message: str) -> dict[str, Any]:
    return {"behavior": "deny", "message": message}


def ask_broker(
    socket_path: str,
    token: str,
    tool_name: str,
    tool_input: dict[str, Any],
    on_connect: Callable[[socket.socket], None] | None = None,
) -> dict[str, Any]:
    """Ask the broker and block for the answer; returns the permission payload."""
    if not socket_path or not token:
        return _deny(DENIED_NOT_CONFIGURED)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(socket_path)
        if on_connect is not None:
            on_connect(sock)
        line = json.dumps({"token": token, "tool_name": tool_name, "input": tool_input}, ensure_ascii=False)
        sock.sendall(line.encode("utf-8") + b"\n")
        buffer = b""
        while b"\n" not in buffer and len(buffer) <= MAX_ANSWER_BYTES:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buffer += chunk
    except OSError as exc:
        return _deny(f"{DENIED_UNREACHABLE}（{exc.strerror or exc}）")
    finally:
        sock.close()
    if not buffer:
        return _deny(DENIED_UNREACHABLE)
    try:
        answer = json.loads(buffer.split(b"\n", 1)[0])
    except ValueError:
        return _deny(DENIED_BAD_ANSWER)
    if not isinstance(answer, dict) or not isinstance(answer.get("allow"), bool):
        return _deny(DENIED_BAD_ANSWER)
    if answer["allow"] is True:
        return _allow(tool_input)
    message = answer.get("message")
    return _deny(message.strip() if isinstance(message, str) and message.strip() else DENIED_BY_USER)


class PermissionServer:
    """Newline-delimited JSON-RPC 2.0 over stdio (the MCP stdio transport)."""

    def __init__(self, reader: TextIO, writer: TextIO, environ: dict[str, str] | None = None) -> None:
        from feishu_bridge.runners.base import APPROVAL_MCP_SERVER, APPROVAL_TOOL

        environ = os.environ if environ is None else environ
        self.tool_name = APPROVAL_TOOL
        self.server_name = APPROVAL_MCP_SERVER
        self.socket_path = environ.get(SOCKET_ENV, "")
        self.token = environ.get(TOKEN_ENV, "")
        self.reader = reader
        self.writer = writer
        self._write_lock = threading.Lock()
        self._inflight_lock = threading.Lock()
        self._inflight: dict[Any, socket.socket] = {}
        self._cancelled: set[Any] = set()
        self._workers: list[threading.Thread] = []

    def serve(self) -> None:
        for line in self.reader:
            line = line.strip()
            if line:
                self.handle_line(line)

    def join(self, timeout: float | None = None) -> None:
        for worker in list(self._workers):
            worker.join(timeout)

    def handle_line(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self._send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        if not isinstance(message, dict):
            self._send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            return
        method = message.get("method")
        if not isinstance(method, str):
            return  # a response to a request we never sent
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if "id" not in message:
            if method == "notifications/cancelled":
                self._cancel(params.get("requestId"))
            return
        request_id = message["id"]
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            self._result(
                request_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.server_name, "version": _version()},
                },
            )
        elif method == "ping":
            self._result(request_id, {})
        elif method == "tools/list":
            self._result(request_id, {"tools": self.tool_definitions()})
        elif method == "tools/call":
            name = params.get("name")
            if name not in {tool["name"] for tool in self.tool_definitions()}:
                self._error(request_id, -32602, f"Unknown tool: {name}")
                return
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            worker = threading.Thread(target=self.call_tool, args=(request_id, name, arguments), daemon=True)
            self._workers = [w for w in self._workers if w.is_alive()] + [worker]
            worker.start()
        else:
            self._error(request_id, -32601, f"Method not found: {method}")

    def tool_definitions(self) -> list[dict[str, Any]]:
        """The tools this server offers (subclasses offer others)."""
        return [self._tool_definition()]

    def call_tool(self, request_id: Any, name: str, arguments: dict[str, Any]) -> None:
        """Answer one tools/call on a worker thread; `name` is one of tool_definitions()."""
        self._call(request_id, arguments)

    def _tool_definition(self) -> dict[str, Any]:
        return {
            "name": self.tool_name,
            "description": "Ask the Feishu topic owner to approve a tool call before it runs.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tool_name": {"type": "string", "description": "Tool that needs permission"},
                    "input": {"type": "object", "description": "Input the tool would run with"},
                    "tool_use_id": {"type": "string"},
                },
                "required": ["tool_name", "input"],
            },
        }

    def _call(self, request_id: Any, arguments: dict[str, Any]) -> None:
        tool_name = arguments.get("tool_name")
        tool_input = arguments.get("input", {})
        if not isinstance(tool_name, str) or not tool_name or not isinstance(tool_input, dict):
            payload = _deny(DENIED_BAD_REQUEST)
        else:
            try:
                payload = ask_broker(
                    self.socket_path,
                    self.token,
                    tool_name,
                    tool_input,
                    on_connect=lambda sock: self._track(request_id, sock),
                )
            except Exception as exc:  # fail closed on anything unexpected
                payload = _deny(f"{DENIED_UNREACHABLE}（{exc}）")
        with self._inflight_lock:
            self._inflight.pop(request_id, None)
            if request_id in self._cancelled:
                self._cancelled.discard(request_id)
                return  # the client cancelled this request and expects no response
        text = json.dumps(payload, ensure_ascii=False)
        self._result(request_id, {"content": [{"type": "text", "text": text}]})

    def _track(self, request_id: Any, sock: socket.socket) -> None:
        with self._inflight_lock:
            self._inflight[request_id] = sock

    def _cancel(self, request_id: Any) -> None:
        """Hang up on the broker so it withdraws the pending approval."""
        with self._inflight_lock:
            sock = self._inflight.get(request_id)
            if sock is None:
                return
            self._cancelled.add(request_id)
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _result(self, request_id: Any, result: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _error(self, request_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    def _send(self, message: dict[str, Any]) -> None:
        data = json.dumps(message) + "\n"
        with self._write_lock:
            try:
                self.writer.write(data)
                self.writer.flush()
            except (OSError, ValueError):
                pass  # client went away


def _version() -> str:
    try:
        from feishu_bridge import __version__

        return __version__
    except ImportError:
        return "0"


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    server = PermissionServer(sys.stdin, sys.stdout)
    server.serve()


if __name__ == "__main__":
    main()
