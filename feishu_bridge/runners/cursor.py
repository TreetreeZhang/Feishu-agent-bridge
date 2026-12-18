"""Cursor Agent CLI runner (cursor-agent --print --output-format stream-json)."""

from __future__ import annotations

import logging
import shlex
import threading
from pathlib import Path
from typing import Any

from feishu_bridge.runners.base import (
    AgentError,
    AgentResult,
    RunHooks,
    RunRequest,
    RunState,
    check_access,
    classify_error,
    json_text,
    parse_json_line,
    paths_label,
    run_streaming,
    step_label,
)
from feishu_bridge.runners.scope import MemoryScope

LOGGER = logging.getLogger(__name__)

# tool_call key -> label; args.path is shown relative to the folder.
_PATH_TOOLS = {
    "readToolCall": "读取",
    "editToolCall": "修改",
    "writeToolCall": "写入",
    "deleteToolCall": "删除",
    "lsToolCall": "列目录",
}
# tool_call key -> (label, candidate args fields for the detail).
_DETAIL_TOOLS = {
    "shellToolCall": ("命令", ("command",)),
    "grepToolCall": ("搜索", ("pattern",)),
    "globToolCall": ("查找文件", ("globPattern", "pattern")),
    "semSearchToolCall": ("搜索", ("query",)),
    "webSearchToolCall": ("搜索网页", ("searchTerm", "query")),
    "webFetchToolCall": ("抓取", ("url",)),
    "taskToolCall": ("子任务", ("description",)),
}


class SubprocessCursor:
    name = "cursor"

    def __init__(
        self,
        cli: str,
        timeout_seconds: float | None,
        *,
        idle_timeout_seconds: float | None = None,
        disable_sandbox: bool = False,
        scope: MemoryScope | None = None,
    ) -> None:
        self.cli = cli
        self.timeout_seconds = timeout_seconds
        self.idle_timeout_seconds = idle_timeout_seconds
        self.disable_sandbox = disable_sandbox
        self.scope = scope
        self.cancel_event = threading.Event()

    def resume_command(self, folder: Path, thread_id: str) -> str:
        if not thread_id:
            return ""
        return f"cd {shlex.quote(str(folder))} && {shlex.quote(self.cli)} --resume {shlex.quote(thread_id)}"

    def command(self, request: RunRequest) -> list[str]:
        check_access(request.access)
        allow_write = request.access != "readonly"
        if self.disable_sandbox and not allow_write:
            raise PermissionError("read-only execution requires an enabled agent sandbox")
        args = [self.cli, "--print", "--output-format", "stream-json", "--workspace", str(request.folder), "--trust"]
        if self.disable_sandbox:
            args.extend(["--sandbox", "disabled"])
        for directory in request.extra_dirs:
            # Extra workspace roots (attachments, outbox); read-only runs stay in --mode ask.
            args.extend(["--add-dir", str(directory)])
        if request.model:
            args.extend(["--model", request.model])
        if request.thread_id:
            args.extend(["--resume", request.thread_id])
        # Ask mode keeps the agent read-only; --force mirrors Codex's
        # workspace-write with approval_policy=never for trusted senders.
        args.extend(["--force"] if allow_write else ["--mode", "ask"])
        return [*args, "--", request.prompt]

    def run(self, request: RunRequest, hooks: RunHooks) -> AgentResult:
        if request.model_provider:
            raise ValueError("the cursor agent does not support model_provider")
        LOGGER.info("running Cursor Agent session")
        parser = CursorEventParser(request.folder, RunState(hooks, request.thread_id))
        run_streaming(
            self.command(request),
            request.folder,
            self.timeout_seconds,
            parser.feed,
            "cursor-agent",
            self.cancel_event,
            idle_timeout_seconds=self.idle_timeout_seconds,
            run_cancel=request.cancel,
            scope=self.scope,
        )
        if not parser.state.thread_id:
            raise AgentError("Cursor Agent 输出中没有会话 ID")
        text = parser.result or parser.state.text
        if not text:
            raise AgentError("Cursor Agent 没有返回结果")
        return AgentResult(thread_id=parser.state.thread_id, text=text, duration_seconds=parser.duration_seconds)


class CursorEventParser:
    """Maps cursor-agent stream-json events to RunState updates."""

    def __init__(self, folder: Path, state: RunState) -> None:
        self.folder = folder
        self.state = state
        self.result = ""
        self.duration_seconds: float | None = None

    def feed(self, line: str) -> None:
        event = parse_json_line(line)
        if event is None:
            return
        self.state.session(event.get("session_id"))
        event_type = event.get("type")
        subtype = event.get("subtype")
        if event_type == "result":
            if event.get("is_error"):
                raise classify_error(json_text(event.get("result")) or "Cursor Agent 返回错误")
            self.result = str(event.get("result") or "")
            if isinstance(event.get("duration_ms"), (int, float)):
                self.duration_seconds = event["duration_ms"] / 1000
        elif event_type == "assistant":
            self.state.set_text(_assistant_text(event))
        elif event_type == "tool_call" and subtype == "started":
            self.state.step(cursor_step(event.get("tool_call"), self.folder))
        elif event_type == "connection" and subtype == "reconnecting":
            self.state.step(f"连接中断，正在重连（第 {event.get('attempt') or 1} 次）")
        elif event_type == "retry" and subtype == "starting":
            self.state.step(f"请求失败，正在重试（第 {event.get('attempt') or 1} 次）")


def _assistant_text(event: dict[str, Any]) -> str:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return ""
    return "".join(
        str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"
    )


def cursor_step(tool_call: Any, folder: Path) -> str:
    """`{"shellToolCall": {"args": {"command": "ls"}}}` -> `命令: ls`."""
    if not isinstance(tool_call, dict) or not tool_call:
        return "工具"
    key, value = next(iter(tool_call.items()))
    body = value if isinstance(value, dict) else {}
    args = body.get("args") if isinstance(body.get("args"), dict) else {}
    if key in _PATH_TOOLS:
        return paths_label(_PATH_TOOLS[key], [args.get("path")], folder)
    if key in _DETAIL_TOOLS:
        label, fields = _DETAIL_TOOLS[key]
        detail = next((args[field] for field in fields if args.get(field)), "")
        return step_label(label, detail)
    if key == "updateTodosToolCall":
        return "更新待办"
    if key == "readLintsToolCall":
        return paths_label("检查诊断", args.get("paths") or [], folder)
    if key == "mcpToolCall":
        parts = (args.get("providerIdentifier"), args.get("toolName") or args.get("name"))
        name = ".".join(str(part) for part in parts if part)
        return step_label("工具", name or "MCP")
    if key == "function":
        return step_label("工具", body.get("name") or "")
    name = key[: -len("ToolCall")] if key.endswith("ToolCall") else key
    return step_label("工具", name)
