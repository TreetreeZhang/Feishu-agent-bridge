"""State and helpers shared by the Bridge mixins: message types, lookups, replies, reactions, topic locks."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from feishu_bridge.attachments import Attachment, AttachmentStore, files_root
from feishu_bridge.config import AgentProfile, BridgeConfig, FolderBinding
from feishu_bridge.lark import MAX_MESSAGE_CHARS, LarkMessenger, ProgressReply, escape_markdown, split_text
from feishu_bridge.runners.base import AgentRunner
from feishu_bridge.store import Session, Store
from feishu_bridge.sync import SessionMirror, claude_live_sessions

if TYPE_CHECKING:
    from feishu_bridge.approval import ApprovalBroker

LOGGER = logging.getLogger(__name__)

# messages.status for each outcome of a queued message.
MESSAGE_STATUS = {"done": "completed", "failed": "failed", "stopped": "stopped"}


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
        self.shutting_down = threading.Event()
        # Set by the CLI: (folder, group name, owner open_id) -> chat_id; creates the group and saves the config.
        self.project_creator: Callable[[Path, str, str], str] | None = None
        self.config_lock = threading.Lock()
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

    def _reply(self, message_id: str, text: str) -> None:
        for index, chunk in enumerate(split_text(text, MAX_MESSAGE_CHARS - 100) or ["（空）"]):
            self.lark.reply(message_id, chunk, f"command-{message_id}-{index}")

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
