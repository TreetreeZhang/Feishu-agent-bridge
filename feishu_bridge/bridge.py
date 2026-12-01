"""Core orchestration: route Feishu topic messages to agent sessions."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from feishu_bridge.commands import is_retry_text, parse_command, strip_mention
from feishu_bridge.config import AgentProfile, BridgeConfig, FolderBinding
from feishu_bridge.lark import (
    MAX_MESSAGE_CHARS,
    LarkMessenger,
    ProgressReply,
    code_span,
    escape_markdown,
    format_duration,
    mention,
    split_text,
)
from feishu_bridge.runners.base import (
    AgentCancelled,
    AgentResult,
    AgentRunner,
    ApprovalChannel,
    RunHooks,
    RunRequest,
    TransientAgentError,
)
from feishu_bridge.setup import display_path
from feishu_bridge.store import Session, Store
from feishu_bridge.sync import (
    SessionMirror,
    canonical_uuid,
    claude_live_sessions,
    claude_session_files,
    find_claude_session,
    list_claude_sessions,
    live_busy,
    summarize_transcript,
)

if TYPE_CHECKING:
    from feishu_bridge.approval import ApprovalBroker, ApprovalRequest

LOGGER = logging.getLogger(__name__)

HELP_COMMANDS = {"/help"}
STATUS_COMMANDS = {"/status"}
STOP_COMMANDS = {"/stop"}
APPROVE_COMMANDS = {"/ok", "/approve", "/允许"}
DENY_COMMANDS = {"/no", "/deny", "/拒绝"}
NEW_PROJECT_COMMANDS = {"/new"}
PROJECT_LIST_COMMANDS = {"/projects"}
SESSIONS_COMMANDS = {"/sessions"}
FOLLOW_COMMANDS = {"/follow"}
# Handled immediately on the control executor, never behind the topic queue or lock.
CONTROL_COMMANDS = (
    HELP_COMMANDS
    | STATUS_COMMANDS
    | STOP_COMMANDS
    | APPROVE_COMMANDS
    | DENY_COMMANDS
    | NEW_PROJECT_COMMANDS
    | PROJECT_LIST_COMMANDS
    | SESSIONS_COMMANDS
    | FOLLOW_COMMANDS
)
USE_COMMANDS = {"/use", "/migrate", "/agent", "/api", "/switch-api"}
MODEL_COMMANDS = {"/model"}
PROFILE_LIST_COMMANDS = {"/profiles", "/models", "/agents"}
DEFAULT_MODEL_WORDS = {"default", "默认"}

ACCESS_LABELS = {"readonly": "只读", "write": "可写", "ask": "可写（敏感操作需 `/ok` 批准）"}
MESSAGE_STATUS = {"done": "completed", "failed": "failed", "stopped": "stopped"}
QUEUED_NOTICE = "⏳ 已排队（前面还有 {ahead} 个），当前任务完成后自动处理；@我 `/stop` 可中止当前任务。"
RETRY_HINT = "\n\n@我 `/retry` 重试"
DELIVERY_FAILED = "结果已生成，但发送到飞书失败：{error}。@我 `/retry` 重新执行"
LOCAL_BUSY = "本地会话正在执行，请等待完成后 `/retry`；避免两端同时续聊"
FOLLOW_INTRO = (
    "📎 本地会话「{title}」\n\n本地每轮完成后同步到这里；在本话题 @我 可接着同一个 session 继续。两端请轮流使用。"
)
SESSION_LIST_LIMIT = 10

# Replies are Feishu Markdown: a single newline is only a soft break, so multi-line replies use list
# items or blank lines, and command syntax sits in code spans (<...>, | and _ are markup otherwise).
HELP_TEXT = "\n\n".join(
    [
        "**命令**（先 @我）",
        "\n".join(
            [
                "- `/status` 话题状态和运行进度",
                "- `/stop` 中止运行中的任务",
                "- `/ok`、`/no [原因]` 批准或拒绝 agent 的操作请求",
                "- `/use <profile>` 切换 agent，如 `/use claude`",
                "- `/model [名称|default]` 查看或切换模型",
                "- `/profiles` 列出可用 profile",
                "- `/retry` 重试上一条失败的请求",
                "- `/sessions` 列出本机最近的 Claude 会话（主人）",
                "- `/follow <编号|session-id>` 新开话题跟踪本机 Claude 会话，可在话题里接着聊（主人）",
                "- `/bind [profile] <session-id>` 在新话题接管本地会话",
                "- `/sync on|off|status` 本地会话同步（实验）",
                "- `/new <路径或项目名> [群名]` 接入新项目：自动建群并拉你进群（主人）",
                "- `/projects` 列出已接入的项目（主人）",
            ]
        ),
        "其他消息直接交给 agent 处理。",
    ]
)

HANDOFF_PROMPT = (
    "请为当前工作生成一份交接摘要，供另一个 agent/session 继续使用。"
    "不要修改文件、创建文件或运行命令。只输出必要的事实：用户目标、已完成工作、"
    "关键决定、当前状态、未完成事项、相关文件和下一步建议。"
)


def relative_age(seconds: float) -> str:
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


@dataclass(frozen=True)
class Incoming:
    """An accepted topic message: mentions the bot, comes from a bound chat and an allowed sender."""

    binding: FolderBinding
    message_id: str
    chat_id: str
    root_id: str
    key: str
    sender_id: str
    text: str  # content without the leading bot mention
    owner: bool


@dataclass
class RunningTask:
    """An agent run in progress for one topic; read by /status and /stop from other threads.

    Progress is tracked here rather than read back from the status message, which stops updating
    once Feishu's per-message edit cap is reached.
    """

    key: str
    message_id: str
    sender_id: str
    title: str
    cancel: threading.Event
    progress: Any
    started: float = field(default_factory=time.monotonic)
    step_count: int = 0
    last_step: str = ""
    approval_shown: bool = False  # the status line currently shows "等待批准：…"


class Bridge:
    def __init__(
        self,
        config: BridgeConfig,
        store: Store,
        runners: dict[str, AgentRunner],
        lark: LarkMessenger,
        approvals: ApprovalBroker | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runners = runners
        self.lark = lark
        self.approvals = approvals
        self.progress_factory: Callable[..., ProgressReply] = ProgressReply
        self.retry_delay_seconds: float = 20
        # Replaced by the EventDispatcher so /status can report queued messages per topic.
        self.queue_depth: Callable[[str], int] = lambda _key: 0
        self.locks: dict[str, threading.Lock] = {}
        self.locks_guard = threading.Lock()
        self.lock_users: dict[str, int] = {}
        self.running: dict[str, RunningTask] = {}
        self.running_lock = threading.Lock()
        self.shutting_down = threading.Event()
        # Set by the CLI: (folder, group name, owner open_id) -> chat_id; creates the group and saves the config.
        self.project_creator: Callable[[Path, str, str], str] | None = None
        self.config_lock = threading.Lock()
        self.mirror = SessionMirror(self)
        # Live local Claude sessions by id (`claude agents --json`); None when unknown. Replaced in tests.
        self.claude_agents: Callable[[], dict[str, dict] | None] = lambda: claude_live_sessions(self.config.claude_cli)
        self.session_listings: dict[str, list[str]] = {}  # chat_id -> session ids of its last /sessions
        self.listings_lock = threading.Lock()
        self.follow_lock = threading.Lock()  # one /follow at a time: ownership check, new topic, binding

    # ----------------------------------------------------------------- routing

    def binding_for(self, chat_id: str) -> FolderBinding | None:
        for binding in self.config.bindings:
            if binding.chat_id == chat_id:
                return binding
        return None

    def runner_for(self, agent: str) -> AgentRunner:
        name = agent or "codex"
        runner = self.runners.get(name)
        if runner is None:
            known = ", ".join(sorted(self.runners))
            raise ValueError(f"未知 agent：{name}；可用 agent：{known}")
        return runner

    def _bot_mentions(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        mentions = event.get("mentions")
        if not isinstance(mentions, list) or not self.config.bot_open_id:
            return []
        found = []
        for item in mentions:
            if not isinstance(item, dict):
                continue
            mention_id = item.get("id")
            ids = {str(value) for value in mention_id.values()} if isinstance(mention_id, dict) else {str(mention_id)}
            if self.config.bot_open_id in ids:
                found.append(item)
        return found

    def bot_mentioned(self, event: dict[str, Any]) -> bool:
        return bool(self._bot_mentions(event))

    @staticmethod
    def session_key(event: dict[str, Any]) -> tuple[str, str]:
        chat_id = str(event.get("chat_id", ""))
        root_id = str(event.get("root_id") or event.get("thread_id") or event.get("message_id") or event.get("id", ""))
        return f"{chat_id}:{root_id}", root_id

    def _incoming(self, event: dict[str, Any]) -> Incoming | None:
        if event.get("type") not in {None, "im.message.receive_v1"}:
            return None
        if event.get("sender_type") == "bot":
            return None
        bot_mentions = self._bot_mentions(event)
        if not bot_mentions:
            LOGGER.debug("ignoring message without a mention of the bridge bot")
            return None
        message_id = str(event.get("message_id") or event.get("id") or "")
        chat_id = str(event.get("chat_id") or "")
        sender_id = str(event.get("sender_id") or "")
        content = str(event.get("content") or "").strip()
        if not message_id or not chat_id or not content:
            LOGGER.debug("skipping incomplete event: %s", event)
            return None
        binding = self.binding_for(chat_id)
        if binding is None:
            LOGGER.info("ignoring message from unbound chat: %s", chat_id)
            return None
        if not sender_id or (binding.allowed_senders and sender_id not in binding.allowed_senders):
            LOGGER.info("ignoring unauthorized sender in chat %s", chat_id)
            return None
        tokens = []
        for item in bot_mentions:
            if item.get("key"):
                tokens.append(str(item["key"]))
            if item.get("name"):
                tokens.append(f"@{item['name']}")
        key, root_id = self.session_key(event)
        return Incoming(
            binding=binding,
            message_id=message_id,
            chat_id=chat_id,
            root_id=root_id,
            key=key,
            sender_id=sender_id,
            text=strip_mention(content, tokens),
            owner=sender_id in self.config.write_senders,
        )

    @staticmethod
    def _command(incoming: Incoming) -> tuple[str, str] | None:
        if not incoming.text:
            return "/help", ""
        return parse_command(incoming.text)

    def _is_control(self, incoming: Incoming) -> bool:
        command = self._command(incoming)
        return command is not None and command[0] in CONTROL_COMMANDS

    def accepts(self, event: dict[str, Any]) -> bool:
        """True when the bot is mentioned in a bound chat by an allowed sender (no side effects)."""
        return self._incoming(event) is not None

    def is_control(self, event: dict[str, Any]) -> bool:
        """True for accepted fast-path commands: /help /status /stop /ok /no and aliases."""
        incoming = self._incoming(event)
        return incoming is not None and self._is_control(incoming)

    # --------------------------------------------------------------- profiles

    def all_profiles(self) -> list[AgentProfile]:
        """Configured profiles plus a built-in profile per available agent that the config does not name."""
        profiles = list(self.config.profiles)
        names = {profile.name for profile in profiles}
        profiles.extend(AgentProfile(agent, agent) for agent in self.runners if agent not in names)
        return profiles

    def find_profile(self, name: str) -> AgentProfile:
        for profile in self.all_profiles():
            if profile.name == name:
                return profile
        known = "、".join(escape_markdown(profile.name) for profile in self.all_profiles())
        raise ValueError(f"未知 profile：{escape_markdown(name)}；可用：{known}")

    def _builtin_profile(self, agent: str) -> AgentProfile:
        try:
            return self.find_profile(agent)
        except ValueError:
            return AgentProfile(agent, agent)

    def profile_for(self, session: Session | None) -> AgentProfile:
        """The session's profile; unknown names (removed from config) degrade to the agent's built-in."""
        name = session.profile if session is not None else self.config.default_profile
        try:
            return self.find_profile(name)
        except ValueError:
            agent = session.agent if session is not None and session.agent else "codex"
            return self._builtin_profile(agent)

    @staticmethod
    def _agent_for(session: Session | None, profile: AgentProfile) -> str:
        # A started session belongs to the agent that created it, even if the profile changed since.
        if session is not None and session.thread_id and session.agent:
            return session.agent
        return profile.agent

    def describe_profiles(self, session: Session | None) -> str:
        current = self.profile_for(session).name
        items = []
        for profile in self.all_profiles():
            details = [profile.agent]
            if profile.model:
                details.append(profile.model)
            if profile.model_provider:
                details.append(f"provider {profile.model_provider}")
            marker = "（当前）" if profile.name == current else ""
            items.append(f"- {escape_markdown(profile.name)}：{escape_markdown(' · '.join(details))}{marker}")
        blocks = ["可用 profile（`/use <名称>` 切换）：", "\n".join(items)]
        if session is not None and session.model_override:
            blocks.append(f"当前模型覆盖：{code_span(session.model_override)}（`/model default` 还原）")
        return "\n\n".join(blocks)

    def _approvals_on(self, binding: FolderBinding) -> bool:
        return self.config.approvals if binding.approvals is None else binding.approvals

    def _approvals_unavailable(self, incoming: Incoming, agent: str) -> bool:
        """Approvals are required for this owner's Claude run but the broker did not start."""
        return incoming.owner and agent == "claude" and self._approvals_on(incoming.binding) and self.approvals is None

    def access_for(self, incoming: Incoming, agent: str) -> str:
        if not incoming.owner:
            return "readonly"
        if agent == "claude" and self._approvals_on(incoming.binding):
            # Fail closed: without a broker nobody could approve, so never fall back to unattended write.
            return "ask" if self.approvals is not None else "readonly"
        return "write"

    def _readonly_unavailable(self, access: str, agent: str) -> bool:
        # Claude enforces readonly with tool restrictions; Codex/Cursor need the OS sandbox.
        return access == "readonly" and agent != "claude" and self.config.disable_agent_sandbox

    def _handoff_access(self, agent: str) -> str:
        return "readonly" if agent == "claude" or not self.config.disable_agent_sandbox else "write"

    # -------------------------------------------------------------- fast path

    def handle_control(self, event: dict[str, Any]) -> None:
        incoming = self._incoming(event)
        if incoming is None:
            return
        command = self._command(incoming)
        if command is None or command[0] not in CONTROL_COMMANDS:
            return
        if not self.store.claim_message(incoming.message_id):
            LOGGER.info("ignoring duplicate message: %s", incoming.message_id)
            return
        try:
            text = self._control(incoming, *command)
            self._reply(incoming.message_id, text)
        except Exception as exc:  # noqa: BLE001 - report every failure to the topic
            self._report_failure(incoming, exc)
            return
        self.store.finish_message(incoming.message_id, "completed")

    def _control(self, incoming: Incoming, name: str, argument: str) -> str:
        if name in HELP_COMMANDS:
            return HELP_TEXT
        if name in STATUS_COMMANDS:
            return self.status_text(incoming)
        if name in STOP_COMMANDS:
            return self._stop(incoming)
        if name in NEW_PROJECT_COMMANDS:
            return self._new_project(incoming, argument)
        if name in PROJECT_LIST_COMMANDS:
            return self._projects(incoming)
        if name in SESSIONS_COMMANDS:
            return self._sessions(incoming)
        if name in FOLLOW_COMMANDS:
            return self._follow(incoming, argument)
        return self._decide(incoming, name in APPROVE_COMMANDS, argument)

    # ------------------------------------------------------------- projects

    def _new_project(self, incoming: Incoming, argument: str) -> str:
        """/new <path|name> [group name]: create a topic group for a folder and start routing it right away."""
        if not incoming.owner:
            raise PermissionError("只有主人可以接入新项目")
        if self.project_creator is None:
            raise ValueError("当前运行方式不支持 `/new`；请在终端执行 `feishu-bridge add <路径>`")
        parts = argument.split(maxsplit=1)
        if not parts:
            raise ValueError("用法：`/new <路径或项目名> [群名]`，例如 `/new ~/gitlab/my-repo`")
        folder = self._resolve_project(parts[0])
        for binding in self.config.bindings:
            if binding.path == folder:
                here = "（就是本群）" if binding.chat_id == incoming.chat_id else ""
                raise ValueError(f"{code_span(self._show_path(folder))} 已经接入过了{here}")
        name = parts[1].strip() if len(parts) == 2 else f"Agent · {folder.name}"
        chat_id = self.project_creator(folder, name, incoming.sender_id)
        with self.config_lock:
            self.config = replace(
                self.config, bindings=(*self.config.bindings, FolderBinding(folder, chat_id, frozenset()))
            )
        LOGGER.info("project added from Feishu: %s -> %s", folder, chat_id)
        self._welcome(chat_id, folder)
        return (
            f"✅ 已创建群「{escape_markdown(name)}」并拉你进群，对应 {code_span(self._show_path(folder))}。\n\n"
            "在新群里新建话题 @我 描述任务即可开始。"
        )

    def _resolve_project(self, value: str) -> Path:
        """A ~ or / path, or a bare folder name looked up next to the projects already connected."""
        if value.startswith(("~", "/")):
            folder = Path(value).expanduser().resolve()
            if not folder.is_dir():
                raise ValueError(f"目录不存在：{code_span(str(folder))}")
            return folder
        if "/" in value or value in {".", ".."}:
            raise ValueError("请写项目名，或 `~`、`/` 开头的完整路径")
        roots = sorted({binding.path.parent for binding in self.config.bindings})
        matches = sorted({(root / value).resolve() for root in roots if (root / value).is_dir()})
        if len(matches) == 1:
            return matches[0]
        if not matches:
            where = "、".join(code_span(self._show_path(root)) for root in roots) or "已接入项目的上级目录"
            raise ValueError(f"在 {where} 下没找到 {code_span(value)}；请写完整路径")
        found = "、".join(code_span(self._show_path(path)) for path in matches)
        raise ValueError(f"找到多个 {code_span(value)}：{found}；请写完整路径")

    @staticmethod
    def _show_path(path: Path) -> str:
        return display_path(path, Path.home())

    def _welcome(self, chat_id: str, folder: Path) -> None:
        send = getattr(self.lark, "send", None)
        if send is None:
            return
        profile = self.profile_for(None)
        text = (
            f"👋 本群对应 {code_span(self._show_path(folder))}，默认 agent：{escape_markdown(profile.name)}。\n\n"
            "新建话题 @我 描述任务即可；@我 `/help` 查看命令。"
        )
        try:
            send(chat_id, text, f"welcome-{chat_id}")
        except Exception:  # noqa: BLE001 - the group works without the welcome message
            LOGGER.warning("failed to post welcome message to %s", chat_id, exc_info=True)

    def _projects(self, incoming: Incoming) -> str:
        if not incoming.owner:
            raise PermissionError("只有主人可以查看已接入的项目")
        lines = []
        for binding in self.config.bindings:
            here = "（本群）" if binding.chat_id == incoming.chat_id else ""
            lines.append(f"- {code_span(self._show_path(binding.path))}{here}")
        return f"**已接入 {len(lines)} 个项目**（`/new <路径或项目名>` 接入新项目）\n\n" + "\n".join(lines)

    # ------------------------------------------------------- local Claude sessions

    def _sessions(self, incoming: Incoming) -> str:
        """/sessions: recent interactive Claude Code sessions of this group's folder, numbered for /follow."""
        if not incoming.owner:
            raise PermissionError("只有主人可以查看本地会话")
        folder = incoming.binding.path
        sessions = list_claude_sessions(self.config.claude_projects_dir, folder, SESSION_LIST_LIMIT)
        with self.listings_lock:
            self.session_listings[incoming.chat_id] = [item.session_id for item in sessions]
        where = code_span(self._show_path(folder))
        if not sessions:
            return f"{where} 下没有本机交互式 Claude 会话。"
        live = self.claude_agents() or {}
        now = time.time()
        lines = []
        for number, item in enumerate(sessions, 1):
            parts = [escape_markdown(item.title) or "（无标题）", relative_age(now - item.mtime)]
            entry = live.get(item.session_id)
            if entry is not None:
                parts.append("运行中" if live_busy(entry) else "终端空闲")
            if self.store.session_owner(item.session_id, "claude", ""):
                parts.append("已跟踪")
            lines.append(f"{number}. " + " · ".join(parts))
        return (
            f"**本机 Claude 会话**（{where}，最近 {len(sessions)} 个）\n\n"
            + "\n".join(lines)
            + "\n\n@我 `/follow <编号>` 新开话题跟踪该会话"
        )

    def _follow(self, incoming: Incoming, argument: str) -> str:
        """/follow <n|session-id>: mirror a local Claude session into a new topic that can also continue it."""
        if not incoming.owner:
            raise PermissionError("只有主人可以跟踪本地会话")
        value = argument.strip()
        if not value or len(value.split()) != 1:
            raise ValueError("用法：`/follow <编号|session-id>`；先 @我 `/sessions` 查看编号")
        if value.isdigit():
            with self.listings_lock:
                listing = list(self.session_listings.get(incoming.chat_id, ()))
            if not listing:
                raise ValueError("请先 @我 `/sessions` 列出本机会话，再按编号跟踪")
            if not 1 <= int(value) <= len(listing):
                raise ValueError(f"编号超出范围，请写 1–{len(listing)}")
            thread_id = listing[int(value) - 1]
        else:
            thread_id = canonical_uuid(value)
        self.runner_for("claude")
        send = getattr(self.lark, "send", None)
        if send is None:
            raise ValueError("当前运行方式不能新建话题；请在新话题里 @我 `/bind claude <session-id>`")
        folder = incoming.binding.path
        path = find_claude_session(self.config.claude_projects_dir, thread_id, folder)
        title = summarize_transcript(path).title or thread_id[:8]
        profile = self._bind_profile("claude")
        with self.follow_lock:
            if self.store.session_owner(thread_id, "claude", ""):
                raise ValueError(f"「{escape_markdown(title)}」已有话题在跟踪，请到那个话题里继续")
            offset, state = self.mirror.transcripts.snapshot(path)
            intro = FOLLOW_INTRO.format(title=escape_markdown(title))
            root_id = send(incoming.chat_id, intro, f"follow-{incoming.message_id}")
            if not root_id:
                raise RuntimeError("新建话题失败：飞书没有返回消息 ID")
            session = Session(
                key=f"{incoming.chat_id}:{root_id}",
                folder_path=str(folder),
                chat_id=incoming.chat_id,
                root_id=root_id,
                thread_id=thread_id,
                profile=profile.name,
                agent="claude",
            )
            self.store.bind_sync_session(session, path, offset, state)
        LOGGER.info("following local Claude session %s in topic %s", thread_id, session.key)
        return f"✅ 已在新话题跟踪「{escape_markdown(title)}」"

    def _running_task(self, key: str) -> RunningTask | None:
        with self.running_lock:
            return self.running.get(key)

    def _stop(self, incoming: Incoming) -> str:
        task = self._running_task(incoming.key)
        if task is None:
            return "当前没有运行中的任务。"
        if not incoming.owner and incoming.sender_id != task.sender_id:
            raise PermissionError("只有 owner 或任务发起人可以 `/stop`")
        task.cancel.set()
        return "⏹ 正在停止当前任务…"

    def _decide(self, incoming: Incoming, allow: bool, note: str) -> str:
        if not incoming.owner:
            raise PermissionError("只有 owner 可以批准或拒绝 agent 的操作")
        request = self.approvals.resolve(incoming.key, allow, note) if self.approvals is not None else None
        if request is None:
            return "当前没有待批准的请求。"
        task = self._running_task(incoming.key)
        if task is not None:
            self._sync_approval_status(task)
        label = code_span(request.summary or request.tool_name)
        if allow:
            return f"✅ 已允许：{label}"
        return f"🚫 已拒绝：{label}" + (f"（{escape_markdown(note)}）" if note.strip() else "")

    def _sync_approval_status(self, task: RunningTask) -> None:
        """Show the oldest pending approval on the status line, or clear one that is no longer pending.

        Requests can also end without /ok or /no (timeout, agent hang-up) and the broker has no callback
        for that, so the hooks re-check while an approval is shown.
        """
        pending = self.approvals.pending(task.key) if self.approvals is not None else None
        if pending is not None:
            task.approval_shown = True
            task.progress.status(f"等待批准：{pending.summary or pending.tool_name}")
        elif task.approval_shown:
            task.approval_shown = False
            task.progress.status("")

    def _hooks(
        self, task: RunningTask, on_session: Callable[[str], None] | None = None, *, text: bool = True
    ) -> RunHooks:
        """Run hooks that feed the status message and the task's own progress tracking."""

        def on_step(label: str) -> None:
            label = " ".join(label.split())
            if label:
                task.step_count += 1
                task.last_step = label[:160]
            if task.approval_shown:
                self._sync_approval_status(task)
            task.progress.step(label)

        def on_text(value: str) -> None:
            if task.approval_shown:
                self._sync_approval_status(task)
            task.progress.text(value)

        return RunHooks(on_text=on_text if text else None, on_step=on_step, on_session=on_session)

    def status_text(self, incoming: Incoming) -> str:
        session = self.store.get_session(incoming.key)
        profile = self.profile_for(session)
        agent = self._agent_for(session, profile)
        model = (session.model_override if session is not None else "") or profile.model or "默认模型"
        thread_id = session.thread_id if session is not None else ""
        access = self.access_for(incoming, agent)
        access_label = ACCESS_LABELS[access]
        if self._approvals_unavailable(incoming, agent):
            access_label = "只读（审批服务不可用）"
        elif self._readonly_unavailable(access, agent):
            access_label += "（沙箱已关闭，当前 agent 不能只读运行）"
        header = f"**{escape_markdown(profile.name)}** · {escape_markdown(agent)} · {escape_markdown(model)}"
        items = [f"会话：{code_span(thread_id) if thread_id else '未开始'}", f"你的权限：{access_label}"]
        task = self._running_task(incoming.key)
        if task is None:
            items.append("任务：空闲")
        else:
            parts = [f"任务：运行中 {format_duration(time.monotonic() - task.started)}"]
            if task.step_count:
                parts.append(f"{task.step_count} 步")
            if task.last_step:
                parts.append(f"最近：{code_span(task.last_step)}")
            items.append(" · ".join(parts))
        queued = self.queue_depth(incoming.key)
        if queued:
            items.append(f"排队：{queued} 条")
        pending = self.approvals.pending(incoming.key) if self.approvals is not None else None
        if pending is not None:
            items.append(f"待批准：{code_span(pending.summary or pending.tool_name)}（@我 `/ok` 或 `/no`）")
        link = self.store.get_sync_link(incoming.key)
        if link and link["enabled"]:
            items.append("本地同步：已开启")
        if thread_id:
            command = self._resume_command(agent, incoming.binding.path, thread_id)
            if command:
                items.append(f"本地继续：{code_span(command)}")
        return header + "\n\n" + "\n".join(f"- {item}" for item in items)

    def _resume_command(self, agent: str, folder: Path, thread_id: str) -> str:
        try:
            return self.runner_for(agent).resume_command(folder, thread_id)
        except Exception:  # noqa: BLE001 - optional detail in /status
            LOGGER.debug("no resume command for %s", agent, exc_info=True)
            return ""

    def notify_queued(self, event: dict[str, Any], ahead: int) -> None:
        """Tell the sender once that their message waits behind `ahead` tasks of the same topic."""
        incoming = self._incoming(event)
        if incoming is None or ahead <= 0:
            return
        if self.store.message_status(incoming.message_id) is not None:
            return  # already processed or in progress (redelivery)
        try:
            self.lark.reply(incoming.message_id, QUEUED_NOTICE.format(ahead=ahead), f"queued-{incoming.message_id}")
        except Exception:  # noqa: BLE001 - the notice is best effort
            LOGGER.warning("failed to send queued notice for %s", incoming.message_id, exc_info=True)

    def cancel_all(self) -> None:
        """Stop every running task (service shutdown)."""
        self.shutting_down.set()
        with self.running_lock:
            tasks = list(self.running.values())
        for task in tasks:
            task.cancel.set()

    # ------------------------------------------------------------ queued path

    def handle_event(self, event: dict[str, Any]) -> None:
        incoming = self._incoming(event)
        if incoming is None:
            return
        if self._is_control(incoming):
            self.handle_control(event)
            return
        message_id = incoming.message_id
        if not self.store.claim_message(message_id):
            LOGGER.info("ignoring duplicate message: %s", message_id)
            return
        working_reaction = ""
        heartbeat_stop = threading.Event()

        def renew_lease() -> None:
            while not heartbeat_stop.wait(30):
                try:
                    self.store.renew_message(message_id)
                except Exception:
                    LOGGER.exception("failed to renew message lease")

        heartbeat = threading.Thread(target=renew_lease, daemon=True)
        heartbeat.start()
        try:
            with self._session_lock(incoming.key):
                working_reaction = self._add_reaction(message_id, "OnIt")
                outcome, error = self._process(incoming)
                self._replace_reaction(message_id, working_reaction, "DONE" if outcome == "done" else "No")
                self.store.finish_message(message_id, MESSAGE_STATUS[outcome], error)
        except Exception as exc:  # noqa: BLE001 - the bridge must report failures to the thread
            self._report_failure(incoming, exc, working_reaction)
        finally:
            heartbeat_stop.set()
            heartbeat.join()

    def _report_failure(self, incoming: Incoming, exc: Exception, working_reaction: str | None = None) -> None:
        """Direct reply for failures before any status message exists (commands, refused requests)."""
        if isinstance(exc, (PermissionError, ValueError)):
            LOGGER.info("rejected message %s: %s", incoming.message_id, exc)
            text = str(exc)
        else:
            LOGGER.exception("failed to handle message %s", incoming.message_id)
            text = f"处理失败：{escape_markdown(str(exc))}"
        self.store.finish_message(incoming.message_id, "failed", str(exc))
        try:
            self.lark.reply(incoming.message_id, text, f"bridge-error-{incoming.message_id}")
            if working_reaction is not None:
                self._replace_reaction(incoming.message_id, working_reaction, "No")
        except Exception:  # noqa: BLE001 - preserve the original failure
            LOGGER.exception("failed to report error to Feishu")

    def _reply(self, message_id: str, text: str) -> None:
        for index, chunk in enumerate(split_text(text, MAX_MESSAGE_CHARS - 100) or ["（空）"]):
            self.lark.reply(message_id, chunk, f"command-{message_id}-{index}")

    def _process(self, incoming: Incoming) -> tuple[str, str]:
        """Handle one queued message under the topic lock; returns (outcome, error)."""
        name, argument = self._command(incoming) or ("", "")
        session = self.store.get_session(incoming.key)
        if name in USE_COMMANDS and argument and session is not None and session.thread_id:
            return self._migrate(incoming, session, argument)
        if name in USE_COMMANDS:
            text = self._use(incoming, session, argument)
        elif name in MODEL_COMMANDS:
            text = self._model(incoming, session, argument)
        elif name in PROFILE_LIST_COMMANDS:
            text = self.describe_profiles(session)
        elif name == "/bind":
            text = self._bind(incoming, session, argument)
        elif name == "/sync":
            text = self._sync_command(incoming, session, argument)
        else:
            return self._run_agent(incoming, session)
        self._reply(incoming.message_id, text)
        return "done", ""

    # --------------------------------------------------------------- commands

    def _new_session(
        self, incoming: Incoming, thread_id: str, profile: AgentProfile, model_override: str = ""
    ) -> Session:
        return Session(
            key=incoming.key,
            folder_path=str(incoming.binding.path),
            chat_id=incoming.chat_id,
            root_id=incoming.root_id,
            thread_id=thread_id,
            profile=profile.name,
            agent=profile.agent,
            model_override=model_override,
        )

    def _use(self, incoming: Incoming, session: Session | None, argument: str) -> str:
        """/use on a topic that has not started an agent session yet (started ones migrate)."""
        if not argument:
            return self.describe_profiles(session)
        if not incoming.owner:
            raise PermissionError("只有 owner 可以切换 profile")
        target = self.find_profile(argument)
        self.runner_for(target.agent)
        self.store.save_session(self._new_session(incoming, "", target))
        title = escape_markdown(self._title(target, target.model))
        return f"已切换到 {title}。下一条消息将用它开始新 session。"

    def _model(self, incoming: Incoming, session: Session | None, argument: str) -> str:
        profile = self.profile_for(session)
        current = (session.model_override if session is not None else "") or profile.model or "默认模型"
        if not argument:
            return (
                f"当前模型：{escape_markdown(current)}（profile {escape_markdown(profile.name)}）\n\n"
                "`/model <名称>` 切换，`/model default` 还原"
            )
        if not incoming.owner:
            raise PermissionError("只有 owner 可以切换模型")
        override = "" if argument.lower() in DEFAULT_MODEL_WORDS else argument
        if session is None:
            updated = self._new_session(incoming, "", profile, override)
        else:
            updated = replace(session, model_override=override)
        self.store.save_session(updated)
        effective = escape_markdown(override or profile.model or "默认模型")
        if updated.thread_id:
            return f"已切换模型：{effective}。后续消息将使用该模型继续当前 session。"
        return f"已切换模型：{effective}。下一条消息将用它开始新 session。"

    def _migrate(self, incoming: Incoming, session: Session, target_name: str) -> tuple[str, str]:
        """Hand a started session over to another profile through a summary from the old session."""
        if not incoming.owner:
            raise PermissionError("只有 owner 可以切换 profile")
        target = self.find_profile(target_name)
        current = self.profile_for(session)
        if target.name == current.name:
            raise ValueError(f"当前话题已经使用 profile：{escape_markdown(target.name)}")
        link = self.store.get_sync_link(incoming.key)
        if link and link["enabled"]:
            raise ValueError("请先 `/sync off` 再迁移 profile")
        old_agent = self._agent_for(session, current)
        old_runner = self.runner_for(old_agent)
        target_runner = self.runner_for(target.agent)
        folder = incoming.binding.path

        def body(task: RunningTask) -> AgentResult:
            progress, cancel = task.progress, task.cancel
            progress.status(f"正在从 {current.name} 生成交接摘要…")
            handoff = old_runner.run(
                RunRequest(
                    folder=folder,
                    prompt=HANDOFF_PROMPT,
                    thread_id=session.thread_id,
                    access=self._handoff_access(old_agent),
                    model=session.model_override or current.model,
                    model_provider=current.model_provider,
                    cancel=cancel,
                ),
                self._hooks(task, text=False),
            )
            summary = handoff.text.strip()
            if not summary:
                raise RuntimeError("旧 session 没有生成有效的交接摘要")
            progress.status(f"正在用 {target.name} 创建新 session…")
            prompt = (
                f"你正在接管来自 profile {current.name} 的编码代理工作。"
                "以下是旧 session 生成的交接摘要。请以它为上下文继续当前话题，"
                "直接处理用户后续请求；不要重复介绍迁移过程。\n\n"
                f"--- 交接摘要开始 ---\n{summary}\n--- 交接摘要结束 ---"
            )
            result = target_runner.run(
                RunRequest(
                    folder=folder,
                    prompt=prompt,
                    access=self._handoff_access(target.agent),
                    model=target.model,
                    model_provider=target.model_provider,
                    cancel=cancel,
                ),
                self._hooks(task),
            )
            progress.status("")
            self.store.record_migration(session, summary)
            self.store.save_session(self._new_session(incoming, result.thread_id, target))
            return result

        return self._run_with_progress(incoming, self._title(target, target.model), body, retry_hint=False)

    def _sync_command(self, incoming: Incoming, session: Session | None, argument: str) -> str:
        if not incoming.owner:
            raise PermissionError("只有 owner 可以管理会话同步")
        if session is None or not session.thread_id:
            raise ValueError("请先用 `/bind <session-id>` 绑定本地会话，或在话题外 `/follow`")
        mode = argument.strip() or "status"
        link = self.store.get_sync_link(session.key)
        if mode == "status":
            enabled = bool(link and link["enabled"])
            state = "已开启" if enabled else "已关闭"
            return f"同步：{state}；agent {escape_markdown(session.agent)}；session {code_span(session.thread_id)}"
        if mode == "off":
            self.store.disable_sync(session.key)
            return "已关闭本地→话题同步。话题仍绑定该会话，@我 可继续；不再监听本地活动。"
        if mode != "on":
            raise ValueError("用法：`/sync on|off|status`")
        if session.agent not in {"codex", "claude"}:
            raise ValueError("同步仅支持 Claude 和 Codex 会话")
        if link and link["enabled"]:
            return "同步已经开启"
        path = self.mirror.find(session, Path(session.folder_path))
        offset, state = self.mirror.link_target(session, path)
        if session.agent == "codex" and state.active:
            raise RuntimeError("本地会话正在执行，请等待完成后再开启同步")
        self.store.save_sync_link(session.key, path, offset, state)
        return "已开启双向同步：只同步今后的完整对话；两端请轮流操作，避免并发续聊。"

    def _bind(self, incoming: Incoming, session: Session | None, argument: str) -> str:
        if not incoming.owner:
            raise PermissionError("只有 owner 可以绑定本地会话")
        parts = argument.split()
        if len(parts) not in {1, 2}:
            raise ValueError("用法：`/bind [profile] <session-id>`；请在新话题执行")
        if session is not None and session.thread_id:
            raise ValueError("当前话题已有会话，请新建话题绑定，避免覆盖上下文")
        thread_id = canonical_uuid(parts[-1])
        if len(parts) == 2:
            profile = self.find_profile(parts[0])
        elif claude_session_files(self.config.claude_projects_dir, thread_id):
            profile = self._bind_profile("claude")
        else:
            profile = self._bind_profile("codex")
        if profile.agent == "claude":
            return self._bind_claude(incoming, profile, thread_id)
        if profile.agent == "codex":
            return self._bind_codex(incoming, profile, thread_id)
        raise ValueError("绑定仅支持 Claude 和 Codex 会话")

    def _bind_profile(self, agent: str) -> AgentProfile:
        default = self.profile_for(None)
        return default if default.agent == agent else self._builtin_profile(agent)

    def _bind_claude(self, incoming: Incoming, profile: AgentProfile, thread_id: str) -> str:
        self.runner_for("claude")
        path = find_claude_session(self.config.claude_projects_dir, thread_id, incoming.binding.path)
        # An open local turn is kept in the state and mirrored once it completes.
        offset, state = self.mirror.transcripts.snapshot(path)
        self.store.bind_sync_session(self._new_session(incoming, thread_id, profile), path, offset, state)
        return (
            f"已绑定 Claude 会话 {code_span(thread_id)}，双向同步已开启。"
            "不导入历史；本地每轮完成后同步到本话题，@我 可续聊。"
            "两端请轮流操作；`/sync off` 可暂停本地消息同步。"
        )

    def _bind_codex(self, incoming: Incoming, profile: AgentProfile, thread_id: str) -> str:
        path = self.mirror.rollouts.find(thread_id, incoming.binding.path)
        offset, state = self.mirror.rollouts.snapshot(path)
        if state.active:
            raise RuntimeError("本地会话正在执行，请等待完成后再绑定")
        self.store.bind_sync_session(self._new_session(incoming, thread_id, profile), path, offset, state)
        return (
            f"已绑定 Codex 会话 {thread_id}，双向同步已开启。"
            "不导入历史；本地完成的对话会同步到本话题，@我 可续聊。"
            "两端请轮流操作；`/sync off` 可暂停本地消息同步。"
        )

    # -------------------------------------------------------------- agent run

    def _run_agent(self, incoming: Incoming, session: Session | None) -> tuple[str, str]:
        key = incoming.key
        profile = self.profile_for(session)
        agent = self._agent_for(session, profile)
        runner = self.runner_for(agent)
        access = self.access_for(incoming, agent)
        if self._readonly_unavailable(access, agent):
            raise PermissionError(
                f"沙箱已关闭，{agent} 无法保证只读运行。"
                "请让 owner 发起，或由 owner `/use claude` 切换到 Claude（支持只读）。"
            )
        if is_retry_text(incoming.text):
            pending = self.store.get_pending_request(key)
            if pending is None:
                raise ValueError("当前话题没有可重试的原始请求")
            if pending.sender_id != incoming.sender_id:
                raise PermissionError("只有原请求发送者可以重试；其他用户请重新发送请求")
            request_text = pending.prompt
        else:
            request_text = incoming.text
            self.store.save_pending_request(key, request_text, incoming.sender_id)
        model_override = session.model_override if session is not None else ""
        model = model_override or profile.model
        known_thread = [session.thread_id if session is not None else ""]

        link = self.store.get_sync_link(key)
        syncing = bool(link and link["enabled"])
        if syncing and self.mirror.local_busy(link, self.claude_agents):
            raise RuntimeError(LOCAL_BUSY)

        def save(thread_id: str) -> None:
            self.store.save_session(
                replace(self._new_session(incoming, thread_id, profile, model_override), agent=agent)
            )

        def on_session(thread_id: str) -> None:
            if thread_id and thread_id != known_thread[0]:
                known_thread[0] = thread_id
                save(thread_id)

        def body(task: RunningTask) -> AgentResult:
            channel = self._open_approvals(incoming, task) if access == "ask" else None
            hooks = self._hooks(task, on_session)

            def make_request() -> RunRequest:
                thread_id = known_thread[0]
                return RunRequest(
                    folder=incoming.binding.path,
                    prompt=self._prompt(
                        incoming.binding,
                        request_text,
                        is_new=not thread_id,
                        access=access,
                        origin=incoming.message_id if syncing else "",
                    ),
                    thread_id=thread_id,
                    access=access,
                    model=model,
                    model_provider=profile.model_provider,
                    approval=channel,
                    cancel=task.cancel,
                )

            try:
                result = self._run_with_retry(runner, make_request, hooks, task)
            finally:
                if channel is not None and self.approvals is not None:
                    self.approvals.close_channel(channel)
                if syncing:
                    # Bridge-originated turns already have a progress/final reply in this topic.
                    # Advance the watcher past them to prevent echoing them back.
                    self.mirror.skip_to_end(key)
            save(result.thread_id or known_thread[0])
            return result

        return self._run_with_progress(
            incoming,
            self._title(profile, model),
            body,
            retry_hint=True,
            on_delivered=lambda: self.store.clear_pending_request(key),
        )

    def _run_with_retry(
        self,
        runner: AgentRunner,
        make_request: Callable[[], RunRequest],
        hooks: RunHooks,
        task: RunningTask,
    ) -> AgentResult:
        """Run once; after a TransientAgentError wait (cancel-aware) and retry once, resuming if possible."""
        progress, cancel = task.progress, task.cancel
        retried = False
        while True:
            try:
                return runner.run(make_request(), hooks)
            except TransientAgentError as exc:
                if retried or cancel.is_set():
                    raise
                retried = True
                delay = self.retry_delay_seconds
                LOGGER.warning("transient agent failure, retrying in %ss: %s", delay, exc)
                progress.status(f"模型繁忙或连接中断，{delay:g} 秒后自动重试…")
                if cancel.wait(delay):
                    raise AgentCancelled("已停止") from exc
                progress.status("")

    def _open_approvals(self, incoming: Incoming, task: RunningTask) -> ApprovalChannel:
        assert self.approvals is not None
        nonce = secrets.token_hex(4)  # request ids restart at a1 with the broker; keep keys unique per run

        def on_request(request: ApprovalRequest) -> None:  # runs on a broker thread
            label = code_span(request.summary or request.tool_name)
            text = f"{mention(incoming.sender_id)} 🔐 需要批准：{label}\n\n@我 `/ok` 允许，`/no` 拒绝"
            try:
                self.lark.reply(incoming.message_id, text, f"approval-{incoming.message_id}-{nonce}-{request.id}")
            except Exception:  # noqa: BLE001 - the status line still shows the request
                LOGGER.warning("failed to post approval request for %s", incoming.message_id, exc_info=True)
            self._sync_approval_status(task)

        return self.approvals.open_channel(incoming.key, on_request)

    def _run_with_progress(
        self,
        incoming: Incoming,
        title: str,
        body: Callable[[RunningTask], AgentResult],
        *,
        retry_hint: bool,
        on_delivered: Callable[[], None] | None = None,
    ) -> tuple[str, str]:
        """Run `body` with a live status message, registered for /status and /stop; returns (outcome, error).

        `on_delivered` runs once the answer reached Feishu (e.g. to drop the pending /retry request).
        """
        cancel = threading.Event()
        progress = self.progress_factory(
            self.lark, incoming.message_id, self.config.stream_update_interval_seconds, title=title
        )
        task = RunningTask(incoming.key, incoming.message_id, incoming.sender_id, title, cancel, progress)
        with self.running_lock:
            self.running[incoming.key] = task
        if self.shutting_down.is_set():
            cancel.set()
        notify = mention(incoming.sender_id)
        try:
            try:
                result = body(task)
            except Exception as exc:  # noqa: BLE001 - every failure is reported in the topic
                hint = retry_hint and self.store.get_pending_request(incoming.key) is not None
                if cancel.is_set() or isinstance(exc, AgentCancelled):
                    LOGGER.info("task %s stopped: %s", incoming.message_id, exc)
                    reason = "服务重启，任务已中止。" if self.shutting_down.is_set() else "已停止。"
                    self._finish_quietly(progress, reason + (RETRY_HINT if hint else ""), "stopped", notify)
                    return "stopped", str(exc) or "stopped"
                LOGGER.warning("task %s failed: %s", incoming.message_id, exc, exc_info=True)
                text = f"处理失败：{escape_markdown(str(exc))}" + (RETRY_HINT if hint else "")
                self._finish_quietly(progress, text, "failed", notify)
                return "failed", str(exc)
            try:
                progress.finish(result.text, outcome="done", summary=self._summary(result), mention=notify)
            except Exception as exc:  # noqa: BLE001 - keep the answer recoverable and /retry possible
                LOGGER.warning(
                    "answer for %s could not be delivered (%s); full text follows:\n%s",
                    incoming.message_id,
                    exc,
                    result.text,
                )
                try:
                    text = DELIVERY_FAILED.format(error=escape_markdown(str(exc)))
                    self.lark.reply(
                        incoming.message_id, f"{notify} {text}".strip(), f"undelivered-{incoming.message_id}"
                    )
                except Exception:  # noqa: BLE001 - Feishu is failing; the journal has the answer
                    LOGGER.warning("delivery-failure notice for %s failed too", incoming.message_id, exc_info=True)
                return "failed", f"answer not delivered: {exc}"
            if on_delivered is not None:
                on_delivered()
            return "done", ""
        finally:
            with self.running_lock:
                if self.running.get(incoming.key) is task:
                    del self.running[incoming.key]

    @staticmethod
    def _finish_quietly(progress: ProgressReply, text: str, outcome: str, notify: str) -> None:
        """Finish a failed/stopped run; a delivery error must not hide the original outcome."""
        try:
            progress.finish(text, outcome=outcome, mention=notify)
        except Exception:  # noqa: BLE001
            LOGGER.warning("could not deliver the %s notice", outcome, exc_info=True)

    @staticmethod
    def _title(profile: AgentProfile, model: str) -> str:
        return profile.name if not model or model == profile.name else f"{profile.name} · {model}"

    @staticmethod
    def _summary(result: AgentResult) -> str:
        parts = []
        if result.cost_usd is not None:
            parts.append(f"${result.cost_usd:.2f}" if result.cost_usd >= 0.01 else f"${result.cost_usd:.3f}")
        if result.turns:
            parts.append(f"{result.turns} 轮")
        return " · ".join(parts)

    @staticmethod
    def _prompt(binding: FolderBinding, text: str, *, is_new: bool, access: str, origin: str = "") -> str:
        if access == "readonly":
            permission = "你只能读取工作目录并回答，禁止修改、创建、删除或移动任何本地文件。"
        elif access == "ask":
            permission = "你可以按请求修改工作目录并运行验证；需要权限的操作会先请飞书话题里的 owner 批准。"
        else:
            permission = "你可以按请求修改工作目录并运行验证。"
        prefix = (
            f"你正在处理工作目录 {binding.path}。这是一个由飞书话题驱动的编码代理 session。"
            f"{permission}直接完成用户请求，必要时检查仓库和运行验证；回复应简洁说明完成情况（飞书支持 Markdown）。\n\n"
            if is_new
            else f"继续当前 session。{permission}处理下面来自飞书话题的新消息：\n\n"
        )
        marker = f"[feishu-bridge-origin:{origin}]\n" if origin else ""
        return marker + prefix + text.strip()

    # ----------------------------------------------------------------- helpers

    def _add_reaction(self, message_id: str, emoji_type: str) -> str:
        try:
            return self.lark.add_reaction(message_id, emoji_type)
        except Exception:
            LOGGER.warning("failed to add %s reaction to %s", emoji_type, message_id, exc_info=True)
            return ""

    def _replace_reaction(self, message_id: str, current_id: str, emoji_type: str) -> None:
        if current_id:
            try:
                self.lark.remove_reaction(message_id, current_id)
            except Exception:
                LOGGER.warning("failed to remove working reaction from %s", message_id, exc_info=True)
        self._add_reaction(message_id, emoji_type)

    @contextmanager
    def _session_lock(self, key: str, *, blocking: bool = True):
        with self.locks_guard:
            lock = self.locks.setdefault(key, threading.Lock())
            self.lock_users[key] = self.lock_users.get(key, 0) + 1
        acquired = lock.acquire(blocking=blocking)
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()
            with self.locks_guard:
                self.lock_users[key] -= 1
                if not self.lock_users[key]:
                    del self.lock_users[key]
                    del self.locks[key]
