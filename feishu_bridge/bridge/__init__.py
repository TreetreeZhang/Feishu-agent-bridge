"""Route Feishu topic messages to agent sessions.

`Bridge` combines the mixins of this package: routing (which messages), control (fast-path commands),
topic_commands (queued commands), runs (agent runs), resume (continuing runs a restart interrupted),
approvals (approval requests), write_requests (members asking the owners for a writable run), profiles
(profiles and access), groups (binding groups the bot is added to), all built on core (shared state); prompts
holds the agent prompt text.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from feishu_bridge.bridge.approvals import ApprovalRelay
from feishu_bridge.bridge.buttons import CardButtons
from feishu_bridge.bridge.control import ControlCommands
from feishu_bridge.bridge.core import MESSAGE_STATUS, QUEUED_REACTION, BridgeCore, Incoming, RunningTask
from feishu_bridge.bridge.groups import GroupJoins
from feishu_bridge.bridge.profiles import Profiles
from feishu_bridge.bridge.prompts import HANDOFF_PROMPT
from feishu_bridge.bridge.resume import Resumption
from feishu_bridge.bridge.routing import Routing
from feishu_bridge.bridge.runs import AgentRuns
from feishu_bridge.bridge.topic_commands import (
    MODEL_COMMANDS,
    PROFILE_LIST_COMMANDS,
    USE_COMMANDS,
    TopicCommands,
)
from feishu_bridge.bridge.write_requests import WriteRequests

__all__ = ["HANDOFF_PROMPT", "Bridge", "BridgeCore", "Incoming", "RunningTask"]

LOGGER = logging.getLogger(__name__)

QUEUED_NOTICE = "⏳ 已排队（前面还有 {ahead} 个），当前任务完成后自动处理；@我 `/stop` 可中止当前任务。"


class Bridge(
    Routing,
    ControlCommands,
    TopicCommands,
    AgentRuns,
    Resumption,
    ApprovalRelay,
    WriteRequests,
    CardButtons,
    Profiles,
    GroupJoins,
):
    """Routes topic messages to agent sessions; the queued path lives here, everything else in the mixins.

    The event dispatcher calls accepts / is_control, then handle_control (fast path) or handle_event
    (queued per topic), plus notify_queued, queue_depth and cancel_all; at startup resume_interrupted;
    handle_card_action for button clicks; handle_group_event when the bot is added to or removed from a group.
    """

    def handle_event(self, event: dict[str, Any]) -> None:
        incoming = self._incoming(event)
        if incoming is None and self._join_request(event):
            incoming = self._join_from_message(event)  # an owner's @ binds the group; others ask the owners
        if incoming is None:
            return
        if self._is_control(incoming):
            self.handle_control(event)
            return
        self._remember_direct_chat(incoming)
        self._handle_incoming(incoming)

    def _handle_incoming(self, incoming: Incoming, *, claim_id: str = "", react: bool = True) -> None:
        """Process one queued message (or a 重试 click) under the topic lock.

        `claim_id` dedupes it (default: the message id); `react` puts OnIt/DONE reactions on the message.
        """
        message_id = incoming.message_id
        claim_id = claim_id or message_id
        if not self.store.claim_message(claim_id):
            LOGGER.info("ignoring duplicate message: %s", claim_id)
            return
        if incoming.bot and not self._bot_budget(incoming.key):
            # No notice: an answer to a bot is what keeps two bots going.
            LOGGER.warning("ignoring bot message %s: its topic took enough bot messages this hour", message_id)
            self.store.finish_message(claim_id, "stopped", "bot message limit")
            return
        if message_id != incoming.root_id:
            # The answer opens a thread under this message; replies there must reach this conversation.
            self.store.alias_session(f"{incoming.chat_id}:{message_id}", incoming.key)
        self._seen(incoming)
        working_reaction = ""
        heartbeat_stop = threading.Event()

        def renew_lease() -> None:
            while not heartbeat_stop.wait(30):
                try:
                    self.store.renew_message(claim_id)
                    if claim_id != message_id:  # 重试 click: the run is journaled under the card's message id
                        self.store.renew_message(message_id)
                except Exception:
                    LOGGER.exception("failed to renew message lease")

        heartbeat = threading.Thread(target=renew_lease, daemon=True)
        heartbeat.start()
        try:
            with self._session_lock(incoming.key):
                self._clear_queued_reaction(message_id)
                working_reaction = self._add_reaction(message_id, "OnIt") if react else ""
                outcome, error = self._process(incoming)
                if react:
                    self._replace_reaction(message_id, working_reaction, "DONE" if outcome == "done" else "No")
                self.store.finish_message(claim_id, MESSAGE_STATUS[outcome], error)
        except Exception as exc:  # noqa: BLE001 - the bridge must report failures to the thread
            self._report_failure(incoming, exc, working_reaction if react else None)
            if claim_id != message_id:
                self.store.finish_message(claim_id, "failed", str(exc))
        finally:
            heartbeat_stop.set()
            heartbeat.join()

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
            text = self.describe_profiles(session, incoming.binding)
        elif name == "/bind":
            text = self._bind(incoming, session, argument)
        elif name == "/sync":
            text = self._sync_command(incoming, session, argument)
        else:
            return self._run_agent(incoming, session)
        self._reply(incoming.message_id, text)
        return "done", ""

    def notify_queued(self, event: dict[str, Any], ahead: int) -> None:
        """Mark a message that waits behind `ahead` tasks of its topic with a ⏳ reaction (a notice if that fails)."""
        incoming = self._incoming(event)
        if incoming is None or ahead <= 0:
            return
        if self.store.message_status(incoming.message_id) is not None:
            return  # already processed or in progress (redelivery)
        with self.queued_lock:
            if incoming.message_id in self.queued_reactions:
                return
        reaction_id = self._add_reaction(incoming.message_id, QUEUED_REACTION)
        if reaction_id:
            with self.queued_lock:  # its turn may have come meanwhile (claimed before _clear_queued_reaction)
                started = self.store.message_status(incoming.message_id) is not None
                if not started:
                    self.queued_reactions[incoming.message_id] = reaction_id
            if started:
                self._clear_reaction(incoming.message_id, reaction_id)
            return
        try:
            self.lark.reply(incoming.message_id, QUEUED_NOTICE.format(ahead=ahead), f"queued-{incoming.message_id}")
        except Exception:  # noqa: BLE001 - the notice is best effort
            LOGGER.warning("failed to send queued notice for %s", incoming.message_id, exc_info=True)

    def _clear_queued_reaction(self, message_id: str) -> None:
        """Its turn came: drop the ⏳ reaction (the working reaction follows)."""
        with self.queued_lock:
            reaction_id = self.queued_reactions.pop(message_id, "")
        if reaction_id:
            self._clear_reaction(message_id, reaction_id)

    def _clear_reaction(self, message_id: str, reaction_id: str) -> None:
        try:
            self.lark.remove_reaction(message_id, reaction_id)
        except Exception:  # noqa: BLE001 - cosmetic
            LOGGER.warning("failed to remove queued reaction from %s", message_id, exc_info=True)
