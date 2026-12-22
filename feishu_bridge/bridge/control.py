"""Fast-path commands, answered on the control executor outside the topic queue and lock.

/help /menu /status /stop /ok /no for everyone; /new /projects /sessions /follow /cost for owners.
"""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from feishu_bridge.bridge.core import BridgeCore, Incoming
from feishu_bridge.cards import menu_card
from feishu_bridge.config import FolderBinding
from feishu_bridge.lark import code_span, escape_markdown, format_duration, reply_card_or_text
from feishu_bridge.setup import display_path
from feishu_bridge.store import Session
from feishu_bridge.sync import (
    canonical_uuid,
    find_claude_session,
    list_claude_sessions,
    live_busy,
    summarize_transcript,
)

LOGGER = logging.getLogger(__name__)

HELP_COMMANDS = {"/help"}
MENU_COMMANDS = {"/menu", "/菜单"}
STATUS_COMMANDS = {"/status"}
STOP_COMMANDS = {"/stop"}
APPROVE_COMMANDS = {"/ok", "/approve", "/允许"}
DENY_COMMANDS = {"/no", "/deny", "/拒绝"}
NEW_PROJECT_COMMANDS = {"/new"}
PROJECT_LIST_COMMANDS = {"/projects"}
SESSIONS_COMMANDS = {"/sessions"}
FOLLOW_COMMANDS = {"/follow"}
COST_COMMANDS = {"/cost", "/花费"}
# Handled immediately on the control executor, never behind the topic queue or lock.
CONTROL_COMMANDS = (
    HELP_COMMANDS
    | MENU_COMMANDS
    | STATUS_COMMANDS
    | STOP_COMMANDS
    | APPROVE_COMMANDS
    | DENY_COMMANDS
    | NEW_PROJECT_COMMANDS
    | PROJECT_LIST_COMMANDS
    | SESSIONS_COMMANDS
    | FOLLOW_COMMANDS
    | COST_COMMANDS
)

ACCESS_LABELS = {"readonly": "只读", "write": "可写", "ask": "可写（敏感操作需 `/ok` 批准）"}
FOLLOW_INTRO = (
    "📎 本地会话「{title}」\n\n本地每轮完成后同步到这里；在本话题 @我 可接着同一个 session 继续。两端请轮流使用。"
)
SESSION_LIST_LIMIT = 10
COST_DEFAULT_DAYS = 7
COST_MAX_DAYS = 365
COST_TOP_RUNS = 3

# Replies are Feishu Markdown: a single newline is only a soft break, so multi-line replies use list
# items or blank lines, and command syntax sits in code spans (<...>, | and _ are markup otherwise).
HELP_TEXT = "\n\n".join(
    [
        "**命令**（先 @我）",
        "\n".join(
            [
                "- `/menu` 常用功能按钮（只 @我 也可以）",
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
                "- `/cost [天数]` 最近几天的花费：按项目、按模型、最贵的几次（主人，默认 7 天）",
            ]
        ),
        "其他消息直接交给 agent 处理。",
    ]
)


def relative_age(seconds: float) -> str:
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


class ControlCommands(BridgeCore):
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
        self._remember_direct_chat(incoming)
        self._seen(incoming)
        try:
            text = self._control(incoming, *command)
            if text:
                self._reply(incoming.message_id, text)
            elif text == "":  # answered elsewhere (e.g. on the status card): acknowledge the command itself
                self._add_reaction(incoming.message_id, "OK")
        except Exception as exc:  # noqa: BLE001 - report every failure to the topic
            self._report_failure(incoming, exc)
            return
        self.store.finish_message(incoming.message_id, "completed")

    def _control(self, incoming: Incoming, name: str, argument: str) -> str | None:
        """The reply text; "" when the command shows elsewhere (gets an OK reaction), None when already answered."""
        if name in HELP_COMMANDS | MENU_COMMANDS:
            # A bare @ (no text) is /help too; it and /menu fold the command list under the buttons.
            return self._menu(incoming, expanded=name in HELP_COMMANDS and bool(incoming.text))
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
        if name in COST_COMMANDS:
            return self._cost(incoming, argument)
        return self._decide(incoming, name in APPROVE_COMMANDS, argument)

    def _menu(self, incoming: Incoming, *, expanded: bool) -> str | None:
        """The 🧰 常用功能 card while button clicks reach the bridge, else the command list as text."""
        if not self._buttons_on():
            return HELP_TEXT
        profiles = [profile.name for profile in self.all_profiles()]
        card = menu_card(incoming.root_id, profiles, HELP_TEXT, expanded=expanded)
        message_id = incoming.message_id
        reply_card_or_text(self.lark, message_id, card, HELP_TEXT, f"command-{message_id}-0")
        return None

    def status_text(self, incoming: Incoming) -> str:
        session = self.store.get_session(incoming.key)
        profile = self.profile_for(session, incoming.binding)
        agent = self._agent_for(session, profile)
        model = (session.model_override if session is not None else "") or profile.model or "默认模型"
        thread_id = session.thread_id if session is not None else ""
        access = self.access_for(incoming, agent)
        access_label = ACCESS_LABELS[access]
        if self._approvals_unavailable(incoming, agent):
            access_label = "只读（审批服务不可用）"
        elif self._readonly_unavailable(access, agent):
            access_label += "（沙箱已关闭，当前 agent 不能只读运行）"
        elif self._may_edit_attachments(incoming, agent, access):
            access_label += "（可以改本话题的附件）"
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
        """The terminal command that continues `thread_id`; "" before the session exists."""
        if not thread_id:
            return ""
        try:
            return self.runner_for(agent).resume_command(folder, thread_id)
        except Exception:  # noqa: BLE001 - optional detail in /status and under results
            LOGGER.debug("no resume command for %s", agent, exc_info=True)
            return ""

    def _stop(self, incoming: Incoming) -> str:
        task = self._running_task(incoming.key)
        if task is None:
            return "当前没有运行中的任务。"
        if not incoming.owner and incoming.sender_id != task.sender_id:
            raise PermissionError("只有 owner 或任务发起人可以 `/stop`")
        task.user_stopped = True
        task.stopped_by = incoming.sender_id
        task.cancel.set()
        mark_stopping = getattr(task.progress, "mark_stopping", None)
        if callable(mark_stopping):
            mark_stopping()  # "正在停止…" on the status message; its ⏹ button goes away
        if getattr(task.progress, "card", False) is True:
            return ""  # the live status card already says so
        return "⏹ 正在停止当前任务…"

    def _decide(self, incoming: Incoming, allow: bool, note: str, request_id: str = "") -> str:
        """/ok or /no answers the oldest pending request; a card button (`request_id`) answers its own."""
        if not incoming.owner:
            raise PermissionError("只有 owner 可以批准或拒绝 agent 的操作")
        # Also shows the decision on the request's card, if it was sent as one (buttons.py).
        request = self._resolve_approval(incoming, allow, note, request_id) if self.approvals is not None else None
        if request is None:
            return "当前没有待批准的请求。"
        task = self._running_task(incoming.key)
        if task is not None:
            self._sync_approval_status(task)
        label = code_span(request.summary or request.tool_name)
        if allow:
            return f"✅ 已允许：{label}"
        return f"🚫 已拒绝：{label}" + (f"（{escape_markdown(note)}）" if note.strip() else "")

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
        with self.config_lock:  # a reload of the file project_creator just wrote may have added it already
            if all(binding.chat_id != chat_id for binding in self.config.bindings):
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

    # ------------------------------------------------------- spending

    def _cost(self, incoming: Incoming, argument: str) -> str:
        """/cost [days]: what the agent runs of the last days cost, by project and by model, and the dearest runs."""
        if not incoming.owner:
            raise PermissionError("只有主人可以查看花费")
        value = argument.strip() or str(COST_DEFAULT_DAYS)
        if not value.isdigit() or not 1 <= int(value) <= COST_MAX_DAYS:
            raise ValueError(f"用法：`/cost [天数]`，天数 1–{COST_MAX_DAYS}，默认 {COST_DEFAULT_DAYS}")
        days = int(value)
        since = time.time() - days * 86400
        runs = self.store.runs_since(since)
        period = f"最近 {days} 天（{time.strftime('%m-%d', time.localtime(since))} 起）"
        if not runs:
            return f"**花费** · {period}\n\n没有运行记录（从本版本起开始记录）。"
        priced = [run for run in runs if run["cost_usd"] is not None]
        total = sum(run["cost_usd"] for run in priced)
        summary = f"合计 **{_usd(total)}**，运行 {len(runs)} 次"
        if len(priced) < len(runs):
            summary += f"（{len(runs) - len(priced)} 次没有花费数据：失败、中止或 agent 不报告花费）"
        blocks = [f"**花费** · {period}", summary]

        def project(run: dict) -> str:
            return "私聊" if run["direct"] else Path(run["folder_path"]).name

        def model(run: dict) -> str:
            return f"{run['agent']} · {run['model'] or '默认模型'}"

        for title, label in (("按项目", project), ("按模型", model)):
            groups: dict[str, list[dict]] = {}
            for run in runs:
                groups.setdefault(label(run), []).append(run)
            ranked = sorted(groups.items(), key=lambda item: (-_spent(item[1]), item[0]))
            lines = [f"- {escape_markdown(name)}：{_usd(_spent(items))} · {len(items)} 次" for name, items in ranked]
            blocks.append(f"**{title}**\n\n" + "\n".join(lines))
        dearest = sorted(priced, key=lambda run: -run["cost_usd"])[:COST_TOP_RUNS]
        if dearest:
            lines = []
            for run in dearest:
                when = time.strftime("%m-%d", time.localtime(run["ended_at"]))
                request = escape_markdown(run["request"]) or "（无内容）"
                lines.append(f"- {when} {escape_markdown(project(run))} {_usd(run['cost_usd'])}：{request}")
            blocks.append(f"**最贵的 {len(dearest)} 次**\n\n" + "\n".join(lines))
        return "\n\n".join(blocks)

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
            # The topic starts with the latest local turns; the mirror posts them on its next poll.
            offset, state, history, more = self.mirror.transcripts.recent(path)
            intro = FOLLOW_INTRO.format(title=escape_markdown(title))
            if history:
                intro += f"\n\n先补上{'最近' if more else '之前'}的 {history} 轮对话。"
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


def _spent(runs: list[dict]) -> float:
    return sum(run["cost_usd"] for run in runs if run["cost_usd"] is not None)


def _usd(amount: float) -> str:
    return f"${amount:.2f}" if amount >= 0.01 or amount == 0 else f"${amount:.3f}"
