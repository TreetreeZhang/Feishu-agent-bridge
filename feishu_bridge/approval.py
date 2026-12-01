"""Approval broker: agents ask over a unix socket, topic owners answer with /ok or /no.

Wire protocol (one connection per permission prompt, one JSON line each way):
  agent  -> broker  {"token": "...", "tool_name": "Bash", "input": {...}}
  broker -> agent   {"id": "a1", "allow": true|false, "message": "..."}
`message` is the text Claude sees when the action is denied.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import secrets
import select
import socket
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from feishu_bridge.runners.base import ApprovalChannel

LOGGER = logging.getLogger(__name__)

SUMMARY_LIMIT = 200
MAX_REQUEST_BYTES = 1 << 20
REQUEST_READ_SECONDS = 10.0
POLL_SECONDS = 0.2

DENIED_BY_USER = "用户在飞书拒绝了该操作"
DENIED_TIMEOUT = "超时未批准"
DENIED_CLOSED = "任务已结束，审批已取消"
DENIED_STOPPED = "飞书桥接服务已停止，审批已取消"
DENIED_BAD_TOKEN = "审批令牌无效，操作已拒绝"
DENIED_BAD_REQUEST = "审批请求格式错误，操作已拒绝"


@dataclass(frozen=True)
class ApprovalRequest:
    id: str  # short id shown to users, unique per broker
    key: str  # topic session key the request belongs to
    tool_name: str
    tool_input: dict[str, Any] = field(default_factory=dict)
    summary: str = ""  # one line for humans, e.g. "Bash: rm -rf build"


@dataclass
class _Channel:
    key: str
    on_request: Callable[[ApprovalRequest], None]


@dataclass(eq=False)
class _Pending:
    request: ApprovalRequest
    token: str
    done: threading.Event = field(default_factory=threading.Event)
    allow: bool = False
    message: str = ""


_PATH_FIELDS = {
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Read": "file_path",
    "NotebookEdit": "notebook_path",
    "WebFetch": "url",
    "WebSearch": "query",
    "Glob": "pattern",
    "Grep": "pattern",
    "Task": "description",
    "Agent": "description",
}


def summarize(tool_name: str, tool_input: dict[str, Any]) -> str:
    """One human-readable line, at most SUMMARY_LIMIT characters."""
    name = tool_name or "未知工具"
    detail: Any = None
    if tool_name == "Bash":
        detail = tool_input.get("command")
    elif tool_name in _PATH_FIELDS:
        detail = tool_input.get(_PATH_FIELDS[tool_name])
    if not isinstance(detail, str) or not detail.strip():
        detail = json.dumps(tool_input, ensure_ascii=False, separators=(",", ":"), default=str) if tool_input else ""
    text = f"{name}: {' '.join(detail.split())}" if detail else name
    if len(text) > SUMMARY_LIMIT:
        text = text[: SUMMARY_LIMIT - 1] + "…"
    return text


def _deny_message(note: str) -> str:
    note = note.strip()
    return f"{DENIED_BY_USER}：{note}" if note else DENIED_BY_USER


class ApprovalBroker:
    def __init__(self, socket_path: Path, timeout_seconds: float = 600) -> None:
        # Absolute: the MCP server connects from the agent's working directory.
        self.socket_path = Path(socket_path).expanduser().absolute()
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._channels: dict[str, _Channel] = {}
        self._pending: dict[str, list[_Pending]] = {}
        self._ids = itertools.count(1)
        self._stopping = threading.Event()
        self._server: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._handlers: set[threading.Thread] = set()

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Start serving the socket (background thread)."""
        if self._server is not None:
            return
        path = self.socket_path
        if len(os.fsencode(str(path))) > 107:
            raise ValueError(f"approval socket path too long for AF_UNIX (max 107 bytes): {path}")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._remove_stale_socket(path)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(path))
            os.chmod(path, 0o600)
            server.listen(16)
            server.settimeout(POLL_SECONDS)
        except BaseException:
            server.close()
            raise
        self._stopping.clear()
        self._server = server
        self._accept_thread = threading.Thread(target=self._accept_loop, name="approval-broker", daemon=True)
        self._accept_thread.start()
        LOGGER.info("approval broker listening on %s", path)

    def stop(self) -> None:
        """Deny everything pending, close the socket, join threads."""
        if self._server is None:
            return
        self._stopping.set()
        with self._lock:
            for items in self._pending.values():
                for item in items:
                    self._decide(item, False, DENIED_STOPPED)
            self._pending.clear()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=5)
        self._server.close()
        self._server = None
        self._accept_thread = None
        try:
            if stat.S_ISSOCK(os.lstat(self.socket_path).st_mode):
                os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        with self._lock:
            handlers = list(self._handlers)
        for thread in handlers:
            thread.join(timeout=5)

    @staticmethod
    def _remove_stale_socket(path: Path) -> None:
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(mode):
            raise FileExistsError(f"approval socket path exists and is not a socket: {path}")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(1)
            probe.connect(str(path))
        except OSError:
            os.unlink(path)  # nobody is listening: stale file from a previous run
            return
        finally:
            probe.close()
        raise RuntimeError(f"another approval broker is already serving {path}")

    # ------------------------------------------------------------------ public API

    def open_channel(self, key: str, on_request: Callable[[ApprovalRequest], None]) -> ApprovalChannel:
        """Register one agent run for topic `key`; on_request is called when the agent asks."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._channels[token] = _Channel(key, on_request)
        return ApprovalChannel(socket_path=str(self.socket_path), token=token)

    def close_channel(self, channel: ApprovalChannel) -> None:
        """Unregister the run and deny its pending requests."""
        with self._lock:
            registered = self._channels.pop(channel.token, None)
            if registered is None:
                return
            items = self._pending.get(registered.key, [])
            for item in [item for item in items if item.token == channel.token]:
                items.remove(item)
                self._decide(item, False, DENIED_CLOSED)
            if not items:
                self._pending.pop(registered.key, None)

    def pending(self, key: str) -> ApprovalRequest | None:
        """Oldest unanswered request for topic `key`."""
        with self._lock:
            items = self._pending.get(key)
            return items[0].request if items else None

    def pending_all(self, key: str) -> list[ApprovalRequest]:
        """Every unanswered request for topic `key`, oldest first."""
        with self._lock:
            return [item.request for item in self._pending.get(key, ())]

    def resolve(self, key: str, allow: bool, note: str = "", request_id: str = "") -> ApprovalRequest | None:
        """Answer the oldest pending request for `key`, or exactly `request_id` (a card button) when given.

        Returns the answered request, or None when nothing (or not that request) was pending.
        """
        with self._lock:
            items = self._pending.get(key)
            if not items:
                return None
            index = next((i for i, item in enumerate(items) if item.request.id == request_id), -1) if request_id else 0
            if index < 0:
                return None
            item = items.pop(index)
            if not items:
                del self._pending[key]
            self._decide(item, allow, "" if allow else _deny_message(note))
        LOGGER.info("approval %s %s", item.request.id, "allowed" if allow else "denied")
        return item.request

    # ------------------------------------------------------------------ internals

    @staticmethod
    def _decide(item: _Pending, allow: bool, message: str) -> None:
        """Record the answer; callers hold self._lock and have removed `item` from the queue."""
        item.allow = allow
        item.message = message
        item.done.set()

    def _withdraw(self, item: _Pending) -> bool:
        """Remove an unanswered item; False when someone already answered it."""
        with self._lock:
            items = self._pending.get(item.request.key)
            if not items or item not in items:
                return False
            items.remove(item)
            if not items:
                del self._pending[item.request.key]
            return True

    def _accept_loop(self) -> None:
        server = self._server
        assert server is not None
        while not self._stopping.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                if self._stopping.is_set():
                    return
                LOGGER.exception("approval broker accept failed")
                time.sleep(POLL_SECONDS)
                continue
            thread = threading.Thread(target=self._handle, args=(conn,), name="approval-request", daemon=True)
            with self._lock:
                self._handlers.add(thread)
            thread.start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            with conn:
                self._serve(conn)
        except Exception:
            LOGGER.exception("approval request handler failed")
        finally:
            with self._lock:
                self._handlers.discard(threading.current_thread())

    def _serve(self, conn: socket.socket) -> None:
        raw = self._read_line(conn)
        if raw is None:
            return
        try:
            message = json.loads(raw)
            token = message["token"]
            tool_name = message["tool_name"]
            tool_input = message.get("input") or {}
            if not isinstance(token, str) or not isinstance(tool_name, str) or not isinstance(tool_input, dict):
                raise TypeError("bad field types")
        except (ValueError, KeyError, TypeError, AttributeError):
            self._send(conn, "", False, DENIED_BAD_REQUEST)
            return
        with self._lock:
            stopping = self._stopping.is_set()
            channel = None if stopping else self._channels.get(token)
            if channel is not None:
                request = ApprovalRequest(
                    id=f"a{next(self._ids)}",
                    key=channel.key,
                    tool_name=tool_name,
                    tool_input=tool_input,
                    summary=summarize(tool_name, tool_input),
                )
                item = _Pending(request, token)
                self._pending.setdefault(channel.key, []).append(item)
        if channel is None:
            if not stopping:
                LOGGER.warning("approval request with unknown token denied")
            self._send(conn, "", False, DENIED_STOPPED if stopping else DENIED_BAD_TOKEN)
            return
        LOGGER.info("approval %s requested for %s: %s", request.id, request.key, request.summary)
        try:
            channel.on_request(request)
        except Exception:
            LOGGER.exception("approval on_request callback failed for %s", request.id)
        if not self._wait(item, conn):
            LOGGER.info("approval %s abandoned: agent disconnected", request.id)
            return
        self._send(conn, request.id, item.allow, item.message)

    def _wait(self, item: _Pending, conn: socket.socket) -> bool:
        """Block until answered or timed out; False when the agent hung up first."""
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if item.done.wait(max(0.0, min(POLL_SECONDS, remaining))):
                return True
            if self._peer_closed(conn):
                if self._withdraw(item):
                    return False
                return True
            if remaining <= 0:
                if self._withdraw(item):
                    item.allow, item.message = False, DENIED_TIMEOUT
                    LOGGER.info("approval %s timed out", item.request.id)
                    item.done.set()
                return True

    @staticmethod
    def _peer_closed(conn: socket.socket) -> bool:
        try:
            readable, _, _ = select.select([conn], [], [], 0)
            if not readable:
                return False
            return conn.recv(4096, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def _read_line(self, conn: socket.socket) -> bytes | None:
        conn.settimeout(POLL_SECONDS)
        deadline = time.monotonic() + REQUEST_READ_SECONDS
        buffer = b""
        while b"\n" not in buffer:
            if self._stopping.is_set() or time.monotonic() > deadline or len(buffer) > MAX_REQUEST_BYTES:
                return None
            try:
                chunk = conn.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                return None
            if not chunk:
                break
            buffer += chunk
        line = buffer.split(b"\n", 1)[0].strip()
        return line or None

    @staticmethod
    def _send(conn: socket.socket, request_id: str, allow: bool, message: str) -> None:
        payload = json.dumps({"id": request_id, "allow": allow, "message": message}, ensure_ascii=False) + "\n"
        try:
            conn.settimeout(5)
            conn.sendall(payload.encode("utf-8"))
        except OSError:
            LOGGER.warning("could not deliver approval answer %s", request_id or "(rejected)")
