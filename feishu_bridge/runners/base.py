"""Shared runner contract and streaming subprocess plumbing."""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from feishu_bridge.runners.scope import MemoryScope

LOGGER = logging.getLogger(__name__)
ProgressCallback = Callable[[str], None]
SessionCallback = Callable[[str], None]
LineCallback = Callable[[str], None]

# Access levels a run can be granted.
#   readonly: may read the workspace and answer; must not modify anything outside RunRequest.edit_dirs.
#   write:    may modify the workspace and run commands without asking.
#   ask:      like write, but each permission-requiring action is approved in the
#             Feishu topic first (Claude only; other agents treat it as write).
ACCESS_LEVELS = ("readonly", "write", "ask")

# Contract between the Claude runner and feishu_bridge.mcp_permission.
APPROVAL_MCP_SERVER = "feishu_bridge"
APPROVAL_TOOL = "approve"
APPROVAL_MODULE = "feishu_bridge.mcp_permission"

# Contract between the Claude runner and feishu_bridge.mcp_docs.
DOCS_MCP_SERVER = "feishu_docs"
DOCS_READ_TOOL = "read_doc"
DOCS_UPDATE_TOOL = "update_doc"
DOCS_MODULE = "feishu_bridge.mcp_docs"

# Contract between the Claude runner and feishu_bridge.mcp_files.
FILES_MCP_SERVER = "feishu_files"
FILES_RUN_TOOL = "run"
FILES_MODULE = "feishu_bridge.mcp_files"


@dataclass(frozen=True)
class ApprovalChannel:
    """Where an agent run sends permission requests (unix socket served by the bridge)."""

    socket_path: str
    token: str


@dataclass(frozen=True)
class DocAccess:
    """Feishu document tools for a non-owner's read-only Claude run (served by feishu_bridge.mcp_docs).

    Everything goes through lark-cli as the bot. `requester` may edit the documents they own; a document
    owned by one of `owners` needs an owner's approval through RunRequest.approval; nothing else is writable.
    """

    requester: str
    owners: tuple[str, ...]
    lark_cli: str


@dataclass(frozen=True)
class RunRequest:
    folder: Path
    prompt: str
    thread_id: str = ""  # non-empty: resume this session; empty: start a new one
    access: str = "readonly"  # one of ACCESS_LEVELS
    model: str = ""
    model_provider: str = ""  # codex only
    # Required when access == "ask" for claude; with `docs`, how owners approve edits of their documents.
    approval: ApprovalChannel | None = None
    cancel: threading.Event | None = None  # per-run stop signal (/stop); raises AgentCancelled
    # Directories outside `folder` the agent may use this run (inbound attachments, the outbox): Claude and
    # Cursor get --add-dir (Claude's --restricted readonly confines file tools to them plus the folder);
    # Codex gets --add-dir only under workspace-write, since its sandboxes already read the whole disk.
    extra_dirs: tuple[Path, ...] = ()
    docs: DocAccess | None = None  # readonly Claude runs only: add the Feishu document tools
    # readonly Claude runs only: the directories (some of extra_dirs) whose files the run may change, and whether it
    # may also run commands there (feishu_bridge.confine works on this host).
    edit_dirs: tuple[Path, ...] = ()
    edit_commands: bool = False


@dataclass(frozen=True)
class RunHooks:
    on_text: Callable[[str], None] | None = None  # latest assistant text; replaces the previous text
    on_step: Callable[[str], None] | None = None  # one short tool step, e.g. "命令: pytest -q"
    on_session: SessionCallback | None = None  # session id became known or changed


@dataclass(frozen=True)
class AgentResult:
    thread_id: str
    text: str
    cost_usd: float | None = None  # this run's cost
    # What the agent reports its whole session has cost so far (Claude: total_cost_usd, which keeps counting
    # across resumes); the bridge turns it into cost_usd with the total it saw after the session's previous run.
    session_cost_usd: float | None = None
    turns: int | None = None
    duration_seconds: float | None = None


class AgentError(RuntimeError):
    """An agent run failed; the message is shown to the user."""


class TransientAgentError(AgentError):
    """Retryable failure: model capacity/overload, rate limit, dropped stream."""


class AgentCancelled(AgentError):
    """The run was stopped by /stop or service shutdown."""


class AgentTimeout(AgentError):
    """The run exceeded its idle or total time limit."""


class AgentRunner(Protocol):
    """A coding agent that can start and resume persistent sessions."""

    name: str
    cancel_event: threading.Event  # global shutdown signal for every run of this runner

    def run(self, request: RunRequest, hooks: RunHooks) -> AgentResult: ...

    def resume_command(self, folder: Path, thread_id: str) -> str:
        """Shell command a user can run locally to continue this session."""
        ...


# --- error classification -------------------------------------------------------------------

_TRANSIENT = re.compile(
    r"capacity|overloaded|rate[ _-]?limit|too many requests|\b(?:429|529)\b|stream disconnected|reconnecting"
    r"|internal server error|service unavailable|temporarily unavailable|bad gateway|gateway timeout"
    r"|connection reset|econnreset|socket hang up",
    re.IGNORECASE,
)
# Quota exhaustion also reports 429/"rate limit" but does not clear within a retry delay.
_NOT_TRANSIENT = re.compile(r"usage limit|hit your limit|limit reached|quota|insufficient credit", re.IGNORECASE)


def is_transient(message: str) -> bool:
    return bool(_TRANSIENT.search(message)) and not _NOT_TRANSIENT.search(message)


def classify_error(message: str, *, transient: bool = False) -> AgentError:
    """Build the AgentError for a terminal agent failure; retryable causes become TransientAgentError."""
    if _NOT_TRANSIENT.search(message):
        return AgentError(message)
    if transient or _TRANSIENT.search(message):
        return TransientAgentError(message)
    return AgentError(message)


# --- stderr filtering -----------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# `2026-10-16T05:52:13.898933Z  INFO codex_cli::login: ...` (tracing) and similar timestamped logs.
_LOG_LINE = re.compile(
    r"^\[?\d{4}-\d{2}-\d{2}[T ][\d:.,]+(?:Z|[+-]\d{2}:?\d{2})?\]?\s*"
    r"(?:(TRACE|DEBUG|INFO|WARN|WARNING|ERROR)\b)?\s*(.*)$"
)
_STDERR_NOISE = (
    re.compile(r"codex_models_manager\S*:? failed to refresh available models"),
    re.compile(r"Reading (?:additional )?(?:input|prompt) from stdin"),
)


def filter_stderr(text: str, limit: int = 1500) -> str:
    """Keep the last meaningful stderr lines: drop known noise, low-level logs and bare timestamps."""
    kept: list[str] = []
    for raw in text.splitlines():
        line = _ANSI.sub("", raw).strip()
        if not line or any(pattern.search(line) for pattern in _STDERR_NOISE):
            continue
        log = _LOG_LINE.match(line)
        if log:
            level, rest = log.groups()
            if level in {"TRACE", "DEBUG", "INFO"} or not rest.strip():
                continue
            line = f"{level} {rest}" if level else rest
        if kept and kept[-1] == line:
            continue
        kept.append(line)
    tail: list[str] = []
    size = 0
    for line in reversed(kept):
        if tail and size + len(line) + 1 > limit:
            break
        tail.append(line if len(line) <= limit else "…" + line[-limit:])
        size += len(line) + 1
    return "\n".join(reversed(tail))


# --- progress helpers -----------------------------------------------------------------------


def one_line(text: Any, limit: int = 100) -> str:
    """First non-empty line, whitespace collapsed, truncated."""
    for line in str(text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= limit else line[: limit - 1] + "…"
    return ""


def relative_path(path: Any, folder: Path) -> str:
    """Show a path relative to the workspace folder when it lies inside it."""
    text = str(path or "")
    if not text or not os.path.isabs(text):
        return text
    for base in (folder, folder.resolve()):
        try:
            return str(Path(text).relative_to(base)) or "."
        except ValueError:
            continue
    return text


def step_label(kind: str, detail: Any = "") -> str:
    detail = one_line(detail)
    return f"{kind}: {detail}" if detail else kind


def paths_label(kind: str, paths: Iterable[Any], folder: Path, shown: int = 3) -> str:
    unique: list[str] = []
    for path in paths:
        text = relative_path(path, folder)
        if text and text not in unique:
            unique.append(text)
    if not unique:
        return kind
    detail = ", ".join(unique[:shown])
    if len(unique) > shown:
        detail += f" 等 {len(unique)} 个"
    return step_label(kind, detail)


def json_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False)


def parse_json_line(line: str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


class RunState:
    """Tracks session/text for one run and forwards changes to the hooks.

    Hook failures (e.g. a Feishu edit error) are logged and never abort the agent run.
    """

    def __init__(self, hooks: RunHooks, thread_id: str = "") -> None:
        self.hooks = hooks
        self.thread_id = thread_id
        self.text = ""
        self.last_step = ""

    def session(self, session_id: Any) -> None:
        session_id = str(session_id or "")
        if session_id and session_id != self.thread_id:
            self.thread_id = session_id
            self._call(self.hooks.on_session, session_id)

    def set_text(self, text: Any) -> None:
        text = str(text or "").strip()
        if text and text != self.text:
            self.text = text
            self._call(self.hooks.on_text, text)

    def step(self, label: str) -> None:
        if label:
            self.last_step = label
            self._call(self.hooks.on_step, label)

    @staticmethod
    def _call(callback: Callable[[str], None] | None, value: str) -> None:
        if callback is None:
            return
        try:
            callback(value)
        except Exception:
            LOGGER.exception("run hook failed")


def check_access(access: str) -> None:
    if access not in ACCESS_LEVELS:
        raise ValueError(f"unknown access level: {access!r}")


def format_seconds(seconds: float) -> str:
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{int(seconds // 3600)} 小时"
    if seconds >= 120:
        return f"{round(seconds / 60)} 分钟"
    return f"{seconds:g} 秒"


# --- subprocess streaming -------------------------------------------------------------------


def run_streaming(
    command: list[str],
    folder: Path,
    timeout_seconds: float | None,
    on_line: LineCallback,
    agent_name: str,
    cancel_event: threading.Event | None = None,
    *,
    idle_timeout_seconds: float | None = None,
    run_cancel: threading.Event | None = None,
    scope: MemoryScope | None = None,
) -> None:
    """Run a JSONL-emitting agent CLI, feeding each stdout line to on_line (in its own memory-limited `scope`).

    Raises AgentTimeout when there is no stdout line for idle_timeout_seconds or the run exceeds
    timeout_seconds (None disables either limit), AgentCancelled when run_cancel (/stop) or
    cancel_event (shutdown) is set, and AgentError/TransientAgentError with a filtered stderr tail
    when the process exits non-zero. The whole process group is killed on every exit path.
    """

    def check_limits(now: float, last_output: float) -> None:
        # Shutdown also sets every per-run cancel; report it as shutdown, not /stop.
        if cancel_event is not None and cancel_event.is_set():
            raise AgentCancelled("服务正在关闭，任务已中止")
        if run_cancel is not None and run_cancel.is_set():
            raise AgentCancelled("任务已被 /stop 中止")
        if deadline is not None and now >= deadline:
            raise AgentTimeout(f"{agent_name} 运行超过 {format_seconds(timeout_seconds or 0)}，已终止")
        if idle_timeout_seconds is not None and now - last_output >= idle_timeout_seconds:
            raise AgentTimeout(f"{agent_name} 已 {format_seconds(idle_timeout_seconds)}没有任何输出，已终止")

    def wait_slice(now: float, last_output: float) -> float:
        limits = [0.2]
        if deadline is not None:
            limits.append(deadline - now)
        if idle_timeout_seconds is not None:
            limits.append(last_output + idle_timeout_seconds - now)
        return max(0.01, min(limits))

    with tempfile.TemporaryFile(mode="w+b") as stderr:
        process = subprocess.Popen(
            command if scope is None else scope.wrap(command),
            stdout=subprocess.PIPE,
            stderr=stderr,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
            cwd=folder,
        )
        assert process.stdout is not None
        lines: queue.Queue[str | None] = queue.Queue(maxsize=256)
        reader_stop = threading.Event()

        def enqueue(line: str | None) -> None:
            while not reader_stop.is_set():
                try:
                    lines.put(line, timeout=0.1)
                    return
                except queue.Full:
                    continue

        def read_stdout() -> None:
            try:
                for line in process.stdout:
                    enqueue(line)
            finally:
                enqueue(None)

        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()
        started = time.monotonic()
        deadline = None if timeout_seconds is None else started + timeout_seconds
        last_output = started
        try:
            while True:
                now = time.monotonic()
                check_limits(now, last_output)
                try:
                    line = lines.get(timeout=wait_slice(now, last_output))
                except queue.Empty:
                    continue
                if line is None:
                    break
                last_output = time.monotonic()
                on_line(line)
            while process.poll() is None:
                now = time.monotonic()
                check_limits(now, last_output)
                try:
                    process.wait(timeout=wait_slice(now, last_output))
                except subprocess.TimeoutExpired:
                    continue
            code = process.returncode
            if code:
                stderr.seek(0, os.SEEK_END)
                stderr.seek(max(0, stderr.tell() - 65536))
                tail = filter_stderr(stderr.read().decode("utf-8", errors="replace"))
                if code < 0:
                    summary = f"{agent_name} 被信号 {-code} 终止"
                    if scope is not None and code == -signal.SIGKILL:
                        summary += f"（每次运行的内存上限是 {scope.limit}，可能用满后被系统终止）"
                else:
                    summary = f"{agent_name} 异常退出（退出码 {code}）"
                raise classify_error(f"{summary}：\n{tail}" if tail else summary)
        finally:
            reader_stop.set()
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            # The leader may exit while descendants retain stdout or ignore TERM.
            # Terminate the remaining group before closing a possibly blocked pipe.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            reader.join(timeout=5)
            process.stdout.close()
