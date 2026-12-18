"""Codex CLI runner (codex exec --json)."""

from __future__ import annotations

import logging
import re
import shlex
import tempfile
import threading
from pathlib import Path
from typing import Any

from feishu_bridge.runners.base import (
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

_TOOL_ITEMS = {"command_execution", "file_change", "mcp_tool_call", "web_search", "todo_list"}
_SHELL_WRAPPER = re.compile(r"^(?:/usr)?(?:/bin/)?(?:ba|z)?sh\s+-l?c\s+")


class SubprocessCodex:
    name = "codex"

    def __init__(
        self,
        cli: str,
        timeout_seconds: float | None,
        extra_args: tuple[str, ...] = (),
        *,
        idle_timeout_seconds: float | None = None,
        disable_sandbox: bool = False,
        scope: MemoryScope | None = None,
    ) -> None:
        self.cli = cli
        self.timeout_seconds = timeout_seconds
        self.idle_timeout_seconds = idle_timeout_seconds
        self.extra_args = extra_args
        self.disable_sandbox = disable_sandbox
        self.scope = scope
        self.cancel_event = threading.Event()
        # Do not let config-provided flags override the sender's sandbox.
        options = iter(extra_args)
        for option in options:
            if option in {"--skip-git-repo-check", "--ephemeral"}:
                continue
            if option in {"-m", "--model"} and next(options, ""):
                continue
            raise ValueError(f"unsupported defaults.codex_args option: {option}")

    def resume_command(self, folder: Path, thread_id: str) -> str:
        if not thread_id:
            return ""
        return f"cd {shlex.quote(str(folder))} && {shlex.quote(self.cli)} resume {shlex.quote(thread_id)}"

    def command(self, request: RunRequest, output_path: Path) -> list[str]:
        check_access(request.access)
        allow_write = request.access != "readonly"
        if self.disable_sandbox and not allow_write:
            raise PermissionError("read-only execution requires an enabled agent sandbox")
        profile_args: list[str] = []
        if request.model_provider:
            profile_args.extend(["-c", f'model_provider="{request.model_provider}"'])
        if request.model:
            profile_args.extend(["-m", request.model])
        # Resume does not expose --sandbox after the subcommand; keep all exec flags first.
        args = [self.cli, "exec", "--json", "-C", str(request.folder), *self.extra_args, *profile_args]
        if self.disable_sandbox:
            # Explicit trusted-user mode; no filesystem isolation is provided.
            args.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            args.extend(
                ["--sandbox", "workspace-write" if allow_write else "read-only", "-c", 'approval_policy="never"']
            )
            if allow_write:
                # Both sandboxes read the whole disk; workspace-write only writes the workspace and these
                # (the outbox). Never passed to read-only, where --add-dir would mean writable directories.
                for directory in request.extra_dirs:
                    args.extend(["--add-dir", str(directory)])
        args.extend(["-o", str(output_path)])
        if request.thread_id:
            args.extend(["resume", request.thread_id])
        return [*args, "--", request.prompt]

    def run(self, request: RunRequest, hooks: RunHooks) -> AgentResult:
        LOGGER.info("running Codex session")
        with tempfile.NamedTemporaryFile(prefix="codex-last-", suffix=".txt", delete=False) as stream:
            output_path = Path(stream.name)
        try:
            command = self.command(request, output_path)
            parser = CodexEventParser(request.folder, RunState(hooks, request.thread_id))
            try:
                run_streaming(
                    command,
                    request.folder,
                    self.timeout_seconds,
                    parser.feed,
                    "codex",
                    self.cancel_event,
                    idle_timeout_seconds=self.idle_timeout_seconds,
                    run_cancel=request.cancel,
                    scope=self.scope,
                )
            except AgentError as exc:
                # A reported error event explains a non-zero exit better than the stderr tail.
                if parser.error and not isinstance(exc, (AgentCancelled, AgentTimeout)):
                    raise classify_error(parser.error) from exc
                raise
            text = output_path.read_text(encoding="utf-8").strip() or parser.state.text
            if not text and parser.error:
                raise classify_error(parser.error)
            if not parser.state.thread_id:
                raise AgentError("Codex 输出中没有会话 ID")
            if not text:
                raise AgentError("Codex 没有返回结果")
            return AgentResult(thread_id=parser.state.thread_id, text=text)
        finally:
            output_path.unlink(missing_ok=True)


class CodexEventParser:
    """Maps `codex exec --json` events to RunState updates."""

    def __init__(self, folder: Path, state: RunState) -> None:
        self.folder = folder
        self.state = state
        self.error = ""  # last non-reconnect error event; fatal only if the run fails
        self._started: set[str] = set()

    def feed(self, line: str) -> None:
        event = parse_json_line(line)
        if event is None:
            return
        event_type = event.get("type")
        if event_type == "thread.started":
            self.state.session(event.get("thread_id") or event.get("id"))
            return
        if event_type == "error":
            message = json_text(event.get("message") or event.get("error")) or "Codex 返回错误"
            if "reconnecting" in message.lower():
                attempt = re.search(r"\d+/\d+", message)
                self.state.step(f"连接中断，正在重连（{attempt.group(0)}）" if attempt else "连接中断，正在重连")
            else:
                self.error = message
            return
        if event_type == "turn.failed":
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            self.error = json_text(message) or self.error or "Codex 任务失败"
            raise classify_error(self.error)
        item = event.get("item")
        if event_type not in {"item.started", "item.updated", "item.completed"} or not isinstance(item, dict):
            return
        item_type = item.get("type")
        if item_type in {"agent_message", "assistant_message"}:
            self.state.set_text(_agent_text(item))
            return
        if item_type not in _TOOL_ITEMS:
            return
        item_id = str(item.get("id") or "")
        if event_type == "item.started":
            self._started.add(item_id)
        elif item_id in self._started or event_type == "item.updated":
            return
        # Some items (file changes) only ever arrive as item.completed; show those once.
        self.state.step(codex_step(item, self.folder))


def codex_step(item: dict[str, Any], folder: Path) -> str:
    item_type = item.get("type")
    if item_type == "command_execution":
        return step_label("命令", _unwrap_shell(str(item.get("command") or "")))
    if item_type == "file_change":
        changes = item.get("changes") or []
        paths = [change.get("path") for change in changes if isinstance(change, dict)]
        return paths_label("修改", paths, folder)
    if item_type == "mcp_tool_call":
        name = ".".join(str(part) for part in (item.get("server"), item.get("tool")) if part)
        return step_label("工具", name or "MCP")
    if item_type == "web_search":
        return step_label("搜索网页", item.get("query") or "")
    if item_type == "todo_list":
        return "更新待办"
    return ""


def _unwrap_shell(command: str) -> str:
    """`bash -lc 'pytest -q'` -> `pytest -q`."""
    if not _SHELL_WRAPPER.match(command):
        return command
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    return parts[-1] if len(parts) >= 3 else command


def _agent_text(item: dict[str, Any]) -> str:
    text = item.get("text") or item.get("content")
    if isinstance(text, list):
        text = "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in text)
    return str(text) if text else ""
