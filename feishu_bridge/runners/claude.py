"""Claude Code CLI runner (claude -p --output-format stream-json)."""

from __future__ import annotations

import json
import logging
import re
import shlex
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from feishu_bridge.runners.base import (
    APPROVAL_MCP_SERVER,
    APPROVAL_TOOL,
    DOCS_MCP_SERVER,
    DOCS_READ_TOOL,
    DOCS_UPDATE_TOOL,
    FILES_MCP_SERVER,
    FILES_RUN_TOOL,
    AgentCancelled,
    AgentError,
    AgentResult,
    AgentTimeout,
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

# Read-only without an OS sandbox, verified against claude 2.1.332:
# - `--tools` limits the built-in tool set to non-mutating tools (no Bash, Edit, Write, Task, Skill, ...);
# - `--disallowedTools` repeats the denial as deny rules, which beat any allow rule in user settings
#   (`dontAsk` alone is not enough: an allow rule such as `Bash(conda run *)` would still run);
# - `dontAsk` denies anything that would otherwise prompt; WebFetch/WebSearch are pre-approved explicitly;
# - `--strict-mcp-config` drops user/project MCP servers, whose tools could have side effects;
# - `--restricted` confines the file tools to the workspace plus any `--add-dir` directories (the run's
#   attachments), so a non-owner cannot read credentials elsewhere on disk; it also ignores
#   user/project/local settings files (hooks, allow rules, env, model).
# With `edit_dirs` (the topic's attachments) Edit and Write are added, pre-approved by path rules for those
# directories only: `dontAsk` denies them everywhere else, the workspace included.
READONLY_TOOLS = ("Read", "Grep", "Glob", "WebFetch", "WebSearch")
READONLY_DENIED_TOOLS = ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit")
EDIT_TOOLS = ("Edit", "Write")


def can_limit_edits(directory: Path) -> bool:
    """Whether a permission rule can name `directory`: other characters could widen the rule or its pattern."""
    return re.fullmatch(r"(/[\w.@+-]+)+", str(directory)) is not None


def edit_rules(directories: Sequence[Path]) -> list[str]:
    """Permission rules for changing files below `directories` ("Edit" rules cover Write too)."""
    if not all(can_limit_edits(directory) for directory in directories):
        raise ValueError("附件目录的路径含有权限规则不支持的字符")
    return [f"Edit(/{directory}/**)" for directory in directories]


def readonly_args(
    allowed: Sequence[str] = (), servers: dict[str, Any] | None = None, edit_dirs: Sequence[Path] = ()
) -> list[str]:
    """Read-only arguments; `allowed` pre-approves extra tools, served by the MCP `servers`."""
    editing = EDIT_TOOLS if edit_dirs else ()
    args = [
        "--restricted",
        "--permission-mode",
        "dontAsk",
        "--tools",
        ",".join((*READONLY_TOOLS, *editing)),
        "--allowedTools",
        ",".join(("WebFetch", "WebSearch", *edit_rules(edit_dirs), *allowed)),
        "--disallowedTools",
        ",".join(tool for tool in READONLY_DENIED_TOOLS if tool not in editing),
        "--strict-mcp-config",
    ]
    if servers:
        args.extend(["--mcp-config", json.dumps({"mcpServers": servers}, ensure_ascii=False)])
    return args


READONLY_ARGS = tuple(readonly_args())
WRITE_ARGS = ("--permission-mode", "bypassPermissions")
APPROVAL_PROMPT_TOOL = f"mcp__{APPROVAL_MCP_SERVER}__{APPROVAL_TOOL}"
DOCS_READ_STEP = f"mcp__{DOCS_MCP_SERVER}__{DOCS_READ_TOOL}"
DOCS_UPDATE_STEP = f"mcp__{DOCS_MCP_SERVER}__{DOCS_UPDATE_TOOL}"
FILES_RUN_STEP = f"mcp__{FILES_MCP_SERVER}__{FILES_RUN_TOOL}"

# HTTP statuses / API error types reported in the result event that are worth one retry.
_TRANSIENT_STATUS = {429, 500, 502, 503, 504, 529}
_TRANSIENT_TYPES = {"overloaded_error", "rate_limit_error", "api_error"}


class SubprocessClaude:
    name = "claude"

    def __init__(
        self,
        cli: str,
        timeout_seconds: float | None,
        *,
        idle_timeout_seconds: float | None = None,
        scope: MemoryScope | None = None,
    ) -> None:
        self.cli = cli
        self.timeout_seconds = timeout_seconds
        self.idle_timeout_seconds = idle_timeout_seconds
        self.scope = scope
        self.cancel_event = threading.Event()

    def resume_command(self, folder: Path, thread_id: str) -> str:
        if not thread_id:
            return ""
        return f"cd {shlex.quote(str(folder))} && {shlex.quote(self.cli)} --resume {shlex.quote(thread_id)}"

    def permission_args(self, request: RunRequest) -> list[str]:
        check_access(request.access)
        if request.access == "readonly":
            allowed: list[str] = []
            servers: dict[str, Any] = {}
            if request.docs is not None:
                from feishu_bridge.mcp_docs import docs_server

                servers[DOCS_MCP_SERVER] = docs_server(request.docs, request.approval)
                allowed += [DOCS_READ_STEP, DOCS_UPDATE_STEP]
            if request.edit_dirs and request.edit_commands:
                from feishu_bridge.mcp_files import files_server

                servers[FILES_MCP_SERVER] = files_server(request.edit_dirs)
                allowed.append(FILES_RUN_STEP)
            return readonly_args(allowed, servers, request.edit_dirs)
        if request.access == "write":
            return list(WRITE_ARGS)
        if request.approval is None:
            raise ValueError("ask access requires an approval channel")
        from feishu_bridge.mcp_permission import claude_permission_args

        return list(claude_permission_args(request.approval))

    def command(self, request: RunRequest) -> list[str]:
        if request.model_provider:
            raise ValueError("the claude agent does not support model_provider")
        args = [self.cli, "-p", "--output-format", "stream-json", "--verbose"]
        if request.thread_id:
            args.extend(["--resume", request.thread_id])
        if request.model:
            args.extend(["--model", request.model])
        for directory in request.extra_dirs:
            # One value per flag: --add-dir is variadic, and the flag after it ends the list.
            args.extend(["--add-dir", str(directory)])
        args.extend(self.permission_args(request))
        # Several options are variadic (--tools, --allowedTools, --mcp-config); `--` ends them.
        return [*args, "--", request.prompt]

    def run(self, request: RunRequest, hooks: RunHooks) -> AgentResult:
        command = self.command(request)
        LOGGER.info("running Claude Code session")
        parser = ClaudeEventParser(request.folder, RunState(hooks, request.thread_id))
        try:
            run_streaming(
                command,
                request.folder,
                self.timeout_seconds,
                parser.feed,
                "claude",
                self.cancel_event,
                idle_timeout_seconds=self.idle_timeout_seconds,
                run_cancel=request.cancel,
                scope=self.scope,
            )
        except AgentError as exc:
            # claude exits 1 after an is_error result; that result explains more than the stderr tail.
            if parser.error is not None and not isinstance(exc, (AgentCancelled, AgentTimeout)):
                raise parser.error from exc
            raise
        if parser.error is not None:
            raise parser.error
        if not parser.state.thread_id:
            raise AgentError("Claude 输出中没有会话 ID")
        if not parser.finished:
            raise AgentError("Claude 没有返回结果就退出了")
        text = parser.result or parser.state.text
        if not text:
            raise AgentError("Claude 没有返回结果")
        return AgentResult(
            thread_id=parser.state.thread_id,
            text=text,
            session_cost_usd=parser.session_cost_usd,
            turns=parser.turns,
            duration_seconds=parser.duration_seconds,
        )


class ClaudeEventParser:
    """Maps `claude -p --output-format stream-json --verbose` events to RunState updates."""

    def __init__(self, folder: Path, state: RunState) -> None:
        self.folder = folder
        self.state = state
        self.finished = False
        self.result = ""
        self.error: AgentError | None = None
        self.session_cost_usd: float | None = None  # total_cost_usd: the whole session's, not this run's
        self.turns: int | None = None
        self.duration_seconds: float | None = None
        self._message_id = ""
        self._message_texts: list[str] = []

    def feed(self, line: str) -> None:
        event = parse_json_line(line)
        if event is None:
            return
        event_type = event.get("type")
        if event_type == "system":
            if event.get("subtype") == "init":
                self.state.session(event.get("session_id"))
            elif event.get("subtype") == "api_retry":
                self.state.step("模型接口出错，正在重试")
        elif event_type == "assistant":
            self.state.session(event.get("session_id"))
            self._assistant(event)
        elif event_type == "result":
            self._result(event)

    def _assistant(self, event: dict[str, Any]) -> None:
        message = event.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            return
        from_subagent = bool(event.get("parent_tool_use_id"))
        for block in message["content"]:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and not from_subagent:
                # Claude streams one content block per event; join the text blocks of one message.
                message_id = str(message.get("id") or "")
                if message_id != self._message_id:
                    self._message_id, self._message_texts = message_id, []
                self._message_texts.append(str(block.get("text") or ""))
                self.state.set_text("\n\n".join(text for text in self._message_texts if text.strip()))
            elif block.get("type") == "tool_use":
                self.state.step(claude_step(str(block.get("name") or ""), block.get("input"), self.folder))

    def _result(self, event: dict[str, Any]) -> None:
        self.finished = True
        self.state.session(event.get("session_id"))
        if isinstance(event.get("total_cost_usd"), (int, float)):
            self.session_cost_usd = float(event["total_cost_usd"])
        if isinstance(event.get("num_turns"), int):
            self.turns = event["num_turns"]
        if isinstance(event.get("duration_ms"), (int, float)):
            self.duration_seconds = event["duration_ms"] / 1000
        subtype = str(event.get("subtype") or "")
        if event.get("is_error") or subtype.startswith("error"):
            errors = event.get("errors")
            message = json_text(event.get("result")) or (
                "; ".join(json_text(error) for error in errors) if isinstance(errors, list) else ""
            )
            transient = (
                event.get("api_error_status") in _TRANSIENT_STATUS or event.get("api_error_type") in _TRANSIENT_TYPES
            )
            self.error = classify_error(message or f"Claude 返回错误（{subtype or 'unknown'}）", transient=transient)
            return
        self.result = str(event.get("result") or "")


def claude_step(name: str, tool_input: Any, folder: Path) -> str:
    args = tool_input if isinstance(tool_input, dict) else {}
    if name == "Bash":
        return step_label("命令", args.get("command") or "")
    if name == "Read":
        return paths_label("读取", [args.get("file_path")], folder)
    if name in {"Edit", "MultiEdit"}:
        return paths_label("修改", [args.get("file_path")], folder)
    if name == "Write":
        return paths_label("写入", [args.get("file_path")], folder)
    if name == "NotebookEdit":
        return paths_label("修改", [args.get("notebook_path")], folder)
    if name == "Grep":
        return step_label("搜索", args.get("pattern") or "")
    if name == "Glob":
        return step_label("查找文件", args.get("pattern") or "")
    if name == "WebFetch":
        return step_label("抓取", args.get("url") or "")
    if name == "WebSearch":
        return step_label("搜索网页", args.get("query") or "")
    if name in {"Task", "Agent"}:
        return step_label("子任务", args.get("description") or "")
    if name == "TodoWrite":
        return "更新待办"
    if name == DOCS_READ_STEP:
        return step_label("读取文档", args.get("doc") or "")
    if name == DOCS_UPDATE_STEP:
        return step_label("修改文档", args.get("doc") or "")
    if name == FILES_RUN_STEP:
        return step_label("命令", args.get("command") or "")
    if name == APPROVAL_PROMPT_TOOL:
        return ""  # internal permission gate (access="ask"), not a step the user asked for
    if name.startswith("mcp__"):
        server, _, tool = name[len("mcp__") :].partition("__")
        return step_label("工具", f"{server}.{tool}" if tool else server)
    return step_label("工具", name)
