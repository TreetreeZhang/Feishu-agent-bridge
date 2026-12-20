"""Feishu 标记 for the lark-cli user (`flag_topics`): topics where a run they started has ended.

A flagged topic is listed under 标记 in the Feishu client, across all groups, one click from the topic. The user's next
message in the topic removes the flag. Flags are personal, so only the lark-cli user's own runs are flagged, as that
user. The calls run on one worker thread, in order, and never hold up a run; a failure is logged and dropped,
and a missing scope pauses flagging for a while (it is tried again, so granting the scope needs no restart).
"""

from __future__ import annotations

import logging
import queue
import subprocess
import threading
import time
from collections.abc import Callable

from feishu_bridge.lark import LarkError, Runner, _call, chat_info
from feishu_bridge.store import Store

LOGGER = logging.getLogger(__name__)

TOPIC_ITEM = "thread"  # a topic in a topic group (chat_mode "topic")
REPLY_THREAD_ITEM = "msg_thread"  # a reply thread in an ordinary group or a private chat
STOP_WAIT_SECONDS = 10
PAUSE_SECONDS = 600  # after a missing scope: no calls for this long, then try again (it may have been granted)


class TopicFlags:
    """Flags topics in the lark-cli user's 标记 list (see the module docstring)."""

    def __init__(self, cli: str, user_id: str, store: Store, *, run: Runner = subprocess.run) -> None:
        self.cli = cli
        self.user_id = user_id
        self.store = store
        self.run = run
        self.jobs: queue.Queue[Callable[[], None] | None] = queue.Queue()
        self.thread: threading.Thread | None = None
        self.modes: dict[str, str] = {}  # chat_id -> feed item type of its threads
        self.paused_until = float("-inf")  # monotonic time; set when the user lacks the scope
        # Storing or taking a flag and queueing its call happen together, so the calls run in the stored order.
        self.lock = threading.Lock()

    def start(self) -> None:
        self.thread = threading.Thread(target=self._work, name="topic-flags", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.thread is not None:
            self.jobs.put(None)
            self.thread.join(STOP_WAIT_SECONDS)

    def answered(self, key: str, chat_id: str, root_id: str, message_id: str, sender_id: str, direct: bool) -> None:
        """A run that `sender_id` started in the topic ended: flag the topic if they are the lark-cli user."""
        if sender_id != self.user_id or self.paused():
            return
        # The flag goes on the topic's root message; a topic known only by its thread id gets it on the request.
        target = root_id if root_id.startswith("om_") else message_id
        with self.lock:  # stored now, so a reply before the call still finds (and clears) it
            flagged_at = self.store.flag_topic(key, target, chat_id, direct)
            self._submit(lambda: self._call("+flag-create", target, chat_id, direct, (key, flagged_at)))

    def seen(self, key: str, sender_id: str) -> None:
        """The lark-cli user wrote in the topic: remove its flag, if it has one."""
        if sender_id != self.user_id:
            return
        with self.lock:
            flag = self.store.take_topic_flag(key)
            if flag is not None and not self.paused():
                self._submit(lambda: self._call("+flag-cancel", *flag))

    def paused(self) -> bool:
        return time.monotonic() < self.paused_until

    def _item_type(self, chat_id: str) -> str:
        """Topics of a topic group are `thread` items; reply threads elsewhere `msg_thread` (looked up once)."""
        if chat_id not in self.modes:
            try:
                mode = str(chat_info(self.cli, chat_id, run=self.run).get("chat_mode") or "")
            except LarkError as exc:
                LOGGER.warning("chat mode of %s unknown, flagging its topics as topic-group threads: %s", chat_id, exc)
                mode = "topic"
            self.modes[chat_id] = REPLY_THREAD_ITEM if mode and mode != "topic" else TOPIC_ITEM
        return self.modes[chat_id]

    def _submit(self, job: Callable[[], None]) -> None:
        if self.thread is None:
            job()  # not started (tests, one-off use): run inline, under the lock
        else:
            self.jobs.put(job)

    def _work(self) -> None:
        while (job := self.jobs.get()) is not None:
            try:
                job()
            except Exception:  # noqa: BLE001 - flags are best effort
                LOGGER.warning("topic flag call failed", exc_info=True)

    def _call(
        self, command: str, message_id: str, chat_id: str, direct: bool, created: tuple[str, float] | None = None
    ) -> None:
        """Create or cancel one feed flag. A failed create forgets its flag (`created`); a missing scope pauses."""
        item_type = REPLY_THREAD_ITEM if direct else self._item_type(chat_id)
        args = ["im", command, "--message-id", message_id, "--flag-type", "feed", "--item-type", item_type]
        try:
            _call(self.cli, [*args, "--as", "user", "--format", "json"], run=self.run)
        except LarkError as exc:
            if created is not None:
                self.store.drop_topic_flag(*created)
            if exc.kind == "authorization" or "scope" in str(exc).lower():
                if not self.paused():
                    LOGGER.warning(
                        "标记 paused for %ds: the lark-cli user cannot flag topics (%s); grant it with "
                        'lark-cli auth login --scope "im:feed.flag:write"',
                        PAUSE_SECONDS,
                        exc,
                    )
                self.paused_until = time.monotonic() + PAUSE_SECONDS
            else:
                LOGGER.warning("%s on %s failed: %s", command, message_id, exc)
