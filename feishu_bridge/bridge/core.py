"""State and helpers shared by the Bridge mixins: message types, lookups, replies, reactions, topic locks."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from feishu_bridge import confine
from feishu_bridge.attachments import Attachment, AttachmentStore, files_root
from feishu_bridge.config import AgentProfile, BridgeConfig, FolderBinding, load_bindings
from feishu_bridge.lark import MAX_MESSAGE_CHARS, LarkMessenger, ProgressReply, escape_markdown, split_text
from feishu_bridge.runners.base import AgentRunner
from feishu_bridge.store import Session, Store
from feishu_bridge.sync import SessionMirror, claude_live_sessions

if TYPE_CHECKING:
    from feishu_bridge.approval import ApprovalBroker
    from feishu_bridge.dashboard import DashboardSync, Running
    from feishu_bridge.flags import TopicFlags

LOGGER = logging.getLogger(__name__)

# messages.status for each outcome of a queued message.
QUEUED_REACTION = "OneSecond"  # "稍等" on a message that waits for the topic's running task
MESSAGE_STATUS = {"done": "completed", "failed": "failed", "stopped": "stopped"}

CONFIG_CHECK_SECONDS = 2.0  # how often binding_for looks whether the config file changed
# Two bots that answer each other's @ would never stop: a topic takes this many bot messages per rolling hour.
BOT_MESSAGES_PER_HOUR = 6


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
    # Images/files the message carries; their markers in `text` became [附件N] placeholders.
    attachments: tuple[Attachment, ...] = ()
    reply_to: str = ""  # the message this one replies to (quotes); the agent also gets its text and files
    reply_to_root: bool = False  # reply_to is just the thread's root, as for every plain message in a thread
    bot: bool = False  # sent by another bot that the folder's `bots` admits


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
    approval_cards: dict[str, tuple[str, str]] = field(default_factory=dict)  # request id -> (card id, summary)
    user_stopped: bool = False  # stopped by /stop, so a shutdown at the same time does not continue it later
    stopped_by: str = ""  # open_id of whoever sent /stop or pressed ⏹


class BridgeCore:
    """State of one bridge; `Bridge` combines the mixins built on it, which call each other through `self`."""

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
        # Replaced by the EventDispatcher: queue internal work (a continuation) in a topic's FIFO. Runs inline here.
        self.enqueue_job: Callable[[str, Callable[[], None]], None] = lambda _key, job: job()
        self.locks: dict[str, threading.Lock] = {}
        self.locks_guard = threading.Lock()
        self.lock_users: dict[str, int] = {}
        self.running: dict[str, RunningTask] = {}
        self.running_lock = threading.Lock()
        self.bot_messages: dict[str, list[float]] = {}  # topic -> monotonic times of the bot messages it took
        self.shutting_down = threading.Event()
        # Set by the CLI: (folder, group name, owner open_id) -> chat_id; creates the group and saves the config.
        self.project_creator: Callable[[Path, str, str], str] | None = None
        self.config_lock = threading.Lock()
        # Set by the CLI (watch_config): the config file whose folders[] are re-read when it changes.
        self.config_path: Path | None = None
        self.config_stamp: tuple[int, int, int] | None = None
        self.config_checked = float("-inf")
        self.config_check_seconds = CONFIG_CHECK_SECONDS
        self.mirror = SessionMirror(self)
        # Live local Claude sessions by id (`claude agents --json`); None when unknown. Replaced in tests.
        self.claude_agents: Callable[[], dict[str, dict] | None] = lambda: claude_live_sessions(self.config.claude_cli)
        self.session_listings: dict[str, list[str]] = {}  # chat_id -> session ids of its last /sessions
        self.listings_lock = threading.Lock()
        # Messages waiting behind a running task of their topic: message id -> id of their ⏳ reaction.
        self.queued_reactions: dict[str, str] = {}
        self.queued_lock = threading.Lock()
        self.follow_lock = threading.Lock()  # one /follow at a time: ownership check, new topic, binding
        # Inbound attachment downloads and the per-run outbox, next to the database. Replaced in tests.
        self.attachments = AttachmentStore(files_root(config.db_path), config.lark_cli, config.identity)
        # Whether members' runs may run commands on their topic's attachments. Replaced in tests.
        self.confined_commands = not confine.unavailable()
        # Set by the CLI when configured: the Base mirror of topics and runs, and 标记 for the lark-cli user.
        self.dashboard: DashboardSync | None = None
        self.flags: TopicFlags | None = None

    def watch_config(self, path: Path) -> None:
        """Re-read the folder bindings from `path` whenever it changes (see refresh_bindings)."""
        self.config_path = path
        self.config_stamp = _file_stamp(path)

    def refresh_bindings(self) -> None:
        """Adopt the config file's folders[] if the file changed since the last look.

        Covers groups added by `feishu-bridge add` or edited by hand: new and removed folders, allowed_senders and
        the approvals switch. Other settings still need a restart. An invalid file keeps the current bindings until
        it changes again. Looks at the file at most every `config_check_seconds`.
        """
        path = self.config_path
        if path is None:
            return
        with self.config_lock:
            now = time.monotonic()
            if now - self.config_checked < self.config_check_seconds:
                return
            self.config_checked = now
            stamp = _file_stamp(path)
            if stamp is None or stamp == self.config_stamp:
                return
            self.config_stamp = stamp
            try:
                bindings = load_bindings(path)
            except (OSError, ValueError) as exc:
                LOGGER.warning("config file changed but is invalid, keeping the current folders: %s", exc)
                return
            old = self.config.bindings
            if bindings == old:
                return
            self.config = replace(self.config, bindings=bindings)
        before = {binding.chat_id: binding for binding in old}
        after = {binding.chat_id: binding for binding in bindings}
        for chat_id, binding in after.items():
            if chat_id not in before:
                LOGGER.info("config reloaded: added %s -> %s", binding.path, chat_id)
            elif binding != before[chat_id]:
                LOGGER.info("config reloaded: changed %s -> %s", binding.path, chat_id)
        for chat_id, binding in before.items():
            if chat_id not in after:
                LOGGER.info("config reloaded: removed %s -> %s", binding.path, chat_id)
        if self.approvals is None and any(
            binding.member_docs or (self.config.approvals if binding.approvals is None else binding.approvals)
            for binding in bindings
        ):
            LOGGER.warning(
                "approvals or member_docs need the approval service, which did not start; restart the bridge"
            )

    def binding_for(self, chat_id: str) -> FolderBinding | None:
        """The folder of a bound group, or of an owner's private chat the bridge has answered before."""
        self.refresh_bindings()
        for binding in self.config.bindings:
            if binding.chat_id == chat_id:
                return binding
        if self.config.direct_path is not None and self.store.is_direct_chat(chat_id):
            return self.direct_binding(chat_id)
        return None

    def direct_binding(self, chat_id: str) -> FolderBinding | None:
        """A private chat with the bot: the direct_messages folder, for owners only; None when that is off.

        Without owners nobody may use it (an empty allowed_senders would let everyone in).
        """
        path, owners = self.config.direct_path, self.config.write_senders
        if path is None or not owners or not chat_id:
            return None
        return FolderBinding(path, chat_id, frozenset(owners), direct=True)

    def _remember_direct_chat(self, incoming: Incoming) -> None:
        """Note a private chat once its message is handled; its card clicks and resumes carry no chat type."""
        if incoming.binding.direct:
            try:
                self.store.remember_direct_chat(incoming.chat_id, incoming.sender_id)
            except Exception:  # noqa: BLE001 - the message itself is still handled
                LOGGER.warning("failed to remember private chat %s", incoming.chat_id, exc_info=True)

    def runner_for(self, agent: str) -> AgentRunner:
        name = agent or "codex"
        runner = self.runners.get(name)
        if runner is None:
            known = ", ".join(sorted(self.runners))
            raise ValueError(f"未知 agent：{name}；可用 agent：{known}")
        return runner

    def dashboard_running(self) -> dict[str, Running]:
        """Runs in progress by topic, for the dashboard: who asked what, and since when (from the run journal)."""
        from feishu_bridge.dashboard import Running

        with self.running_lock:
            tasks = dict(self.running)
        journal = {record.session_key: record for record in self.store.unfinished_runs()}
        now, clock = time.time(), time.monotonic()
        running = {}
        for key, task in tasks.items():
            record = journal.get(key)
            started = record.started_at if record is not None else now - (clock - task.started)
            running[key] = Running(task.sender_id, record.prompt if record is not None else "", started)
        return running

    def _dashboard_changed(self) -> None:
        if self.dashboard is not None:
            self.dashboard.changed()

    def _seen(self, incoming: Incoming) -> None:
        """A message reached the topic: it is no longer waiting in its sender's 标记 list."""
        if self.flags is not None:
            try:
                self.flags.seen(incoming.key, incoming.sender_id)
            except Exception:  # noqa: BLE001 - flags are best effort
                LOGGER.warning("could not clear the flag of %s", incoming.key, exc_info=True)

    def _bot_budget(self, key: str) -> bool:
        """Count a bot message against its topic; False once the topic took BOT_MESSAGES_PER_HOUR this hour."""
        now = time.monotonic()
        with self.running_lock:
            recent = [at for at in self.bot_messages.get(key, []) if now - at < 3600]
            if len(recent) >= BOT_MESSAGES_PER_HOUR:
                self.bot_messages[key] = recent
                return False
            self.bot_messages[key] = [*recent, now]
            return True

    def _running_task(self, key: str) -> RunningTask | None:
        with self.running_lock:
            return self.running.get(key)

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

    def _reply(self, message_id: str, text: str, key: str = "") -> None:
        """Reply in parts; `key` (default: one per message) makes the idempotency keys, so a resend is no repeat."""
        key = key or f"command-{message_id}"
        for index, chunk in enumerate(split_text(text, MAX_MESSAGE_CHARS - 100) or ["（空）"]):
            self.lark.reply(message_id, chunk, f"{key}-{index}")

    @staticmethod
    def _failure_text(exc: Exception, what: str) -> str:
        """The topic's wording for a failure: refusals as they are, anything else as 处理失败 (logged with trace)."""
        if isinstance(exc, (PermissionError, ValueError)):
            LOGGER.info("rejected %s: %s", what, exc)
            return str(exc)
        LOGGER.exception("failed to handle %s", what)
        return f"处理失败：{escape_markdown(str(exc))}"

    def _report_failure(self, incoming: Incoming, exc: Exception, working_reaction: str | None = None) -> None:
        """Direct reply for failures before any status message exists (commands, refused requests)."""
        text = self._failure_text(exc, f"message {incoming.message_id}")
        self.store.finish_message(incoming.message_id, "failed", str(exc))
        try:
            self.lark.reply(incoming.message_id, text, f"bridge-error-{incoming.message_id}")
            if working_reaction is not None:
                self._replace_reaction(incoming.message_id, working_reaction, "No")
        except Exception:  # noqa: BLE001 - preserve the original failure
            LOGGER.exception("failed to report error to Feishu")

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


def _file_stamp(path: Path) -> tuple[int, int, int] | None:
    """(inode, mtime, size) of `path`, or None when it cannot be read; an atomic rewrite changes the inode."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size
