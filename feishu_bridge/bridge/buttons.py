"""Card buttons: 允许/拒绝 on approval requests, ⏹ on the status card, 🔁 重试 on failed or stopped results,
and the 🧰 常用功能 card (/menu, /help, a bare @).

A click (feishu_bridge.cards.CardAction, from the card.action.trigger consumer) is handled like the text
command it stands for, with the same owner/sender checks; the text commands keep working. Buttons are only
sent while clicks can reach the bridge (`card_callbacks.available`); otherwise replies stay Markdown with
the `@我 /ok` style hints.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from feishu_bridge.bridge.core import BridgeCore, Incoming, RunningTask
from feishu_bridge.cards import (
    CardAction,
    CardCallbacks,
    approval_card,
    approval_result_card,
    card_person,
    notice_card,
    without_buttons,
)
from feishu_bridge.commands import parse_command
from feishu_bridge.lark import escape_markdown, reply_card_or_text

if TYPE_CHECKING:
    from feishu_bridge.approval import ApprovalRequest

LOGGER = logging.getLogger(__name__)

APPROVERS_ONLY = "只有 owner 可以批准或拒绝 agent 的操作"
RETRY_SENDER_ONLY = "只有原请求发送者可以重试；其他用户请重新发送请求"
NOTHING_TO_RETRY = "当前话题没有可重试的请求"
SWITCH_OWNERS_ONLY = "只有 owner 可以切换 profile"


class CardButtons(BridgeCore):
    # Set by events.consume_events when the click consumer runs; None (no buttons) in tests and `check`.
    card_callbacks: CardCallbacks | None = None

    def _buttons_on(self) -> bool:
        """Clicks can reach the bridge and the messenger can send cards."""
        callbacks = self.card_callbacks
        return callbacks is not None and callbacks.available and callable(getattr(self.lark, "reply_card", None))

    # ------------------------------------------------------------- clicks

    def handle_card_action(self, action: CardAction) -> None:
        """One click, from the EventDispatcher: queued in the topic if it starts a run, else on the control executor."""
        if action.name == "join":  # an owner's private card, or a group's 👋 card, which may no longer be bound
            self._join_click(action)  # type: ignore[attr-defined]
            return
        binding = self.binding_for(action.chat_id)
        if binding is None:
            LOGGER.info("ignoring card click from unbound chat %s", action.chat_id)
            return
        if binding.allowed_senders and action.operator_id not in binding.allowed_senders:
            LOGGER.info("ignoring card click by an unauthorized user in chat %s", action.chat_id)
            return
        incoming = Incoming(
            binding=binding,
            message_id=action.message_id,  # replies go to the card, inside the topic
            chat_id=action.chat_id,
            root_id=action.root_id,
            key=action.key,
            sender_id=action.operator_id,
            text=action.command,
            owner=action.operator_id in self.config.write_senders,
        )
        claim = f"card:{action.event_id}"
        if action.name == "menu":
            self._menu_click(incoming, action, claim)
            return
        if action.name == "retry":
            self._retry_click(incoming, action, claim)
            return
        if action.name in ("grant", "refuse"):
            self._write_request_click(incoming, action, claim)  # type: ignore[attr-defined]
            return
        if not self.store.claim_message(claim):
            LOGGER.info("ignoring duplicate card click %s", action.event_id)
            return
        try:
            if action.name == "stop":
                self._stop_click(incoming, action)
            else:
                self._decision_click(incoming, action)
        except Exception as exc:  # noqa: BLE001 - e.g. PermissionError: answered in the thread like a command
            self._report_failure(incoming, exc)
            self.store.finish_message(claim, "failed", str(exc))
            return
        self.store.finish_message(claim, "completed")

    def _stop_click(self, incoming: Incoming, action: CardAction) -> None:
        task = self._running_task(incoming.key)
        if task is None or (action.ref and task.message_id != action.ref):
            LOGGER.info("ignoring ⏹ on %s: its run already ended", action.message_id)
            return
        self._stop(incoming)  # owner or the run's sender; the status card then shows "正在停止…"

    def _decision_click(self, incoming: Incoming, action: CardAction) -> None:
        if not incoming.owner:
            raise PermissionError(APPROVERS_ONLY)
        pending_all = getattr(self.approvals, "pending_all", None)
        live = {request.id for request in pending_all(incoming.key)} if callable(pending_all) else set()
        if not action.ref or action.ref not in live:  # timed out, run ended, or answered by /ok or /no
            self._retire_card(action, "⌛ 请求已结束，无需再处理", notice_card("⌛ 已失效", "grey", ""))
            return
        self._decide(incoming, action.name == "ok", "", request_id=action.ref)  # updates the card

    def _retry_click(self, incoming: Incoming, action: CardAction, claim: str) -> None:
        """Runs on the topic's worker, after whatever ran before it in the topic."""
        pending = self.store.get_pending_request(incoming.key)
        if pending is None:
            self._retire_card(action, "已重试或已完成", notice_card("🔁 已处理", "grey", "已重试或已完成"))
            return
        if pending.sender_id != incoming.sender_id:
            self._report_failure(incoming, PermissionError(RETRY_SENDER_ONLY))
            return
        note = f"🔁 {card_person(incoming.sender_id)} 已重试"
        self._retire_card(action, note, notice_card("🔁 已重试", "grey", note))
        self._handle_incoming(incoming, claim_id=claim, react=False)  # /retry: same checks and run as the text

    # ------------------------------------------------------------- 🧰 常用功能

    def _menu_click(self, incoming: Incoming, action: CardAction, claim: str) -> None:
        """A 常用功能 button: answered like its text command, under the menu card, which stays as it is.

        Replies are keyed by the click, so a button works again and again. 重试 and 🔀 arrive in the topic's queue.
        """
        name, argument = parse_command(action.command) or ("", "")
        incoming = replace(incoming, text=action.command)
        if action.queued:
            self._menu_queued(incoming, action, claim, name, argument)
            return
        if not self.store.claim_message(claim):
            LOGGER.info("ignoring duplicate card click %s", action.event_id)
            return
        try:
            text = self._control(incoming, name, argument)  # /status /stop /projects /sessions
            if text:  # "" for ⏹ while the status card already says 正在停止
                self._reply(action.message_id, text, f"menu-{action.event_id}")
        except Exception as exc:  # noqa: BLE001 - answered in the topic like a command
            self._click_failure(action, claim, exc)
            return
        self.store.finish_message(claim, "completed")

    def _menu_queued(self, incoming: Incoming, action: CardAction, claim: str, name: str, argument: str) -> None:
        """重试 or 🔀, on the topic's worker. A run is anchored on a short reply of its own: its status card,
        journal and answer key off that message, which the menu card (clicked again and again) cannot be."""
        if self.store.message_status(claim) is not None:
            LOGGER.info("ignoring duplicate card click %s", action.event_id)
            return
        try:
            if name == "/retry":
                pending = self.store.get_pending_request(incoming.key)
                if pending is None:
                    raise ValueError(NOTHING_TO_RETRY)
                if pending.sender_id != incoming.sender_id:
                    raise PermissionError(RETRY_SENDER_ONLY)
                note = "🔁 重试上一条请求"
            else:
                if not incoming.owner:
                    raise PermissionError(SWITCH_OWNERS_ONLY)
                if self._switch_before_session(incoming, action, claim, argument):
                    return
                note = f"🔀 切换到 {escape_markdown(argument)}"  # a handover run follows (see _migrate)
            anchor = self.lark.reply(action.message_id, note, f"menu-{action.event_id}")
        except Exception as exc:  # noqa: BLE001 - answered in the topic like a command
            self._click_failure(action, claim, exc)
            return
        self._handle_incoming(replace(incoming, message_id=anchor), claim_id=claim, react=False)

    def _switch_before_session(self, incoming: Incoming, action: CardAction, claim: str, profile: str) -> bool:
        """🔀 in a topic whose agent session has not started: switch like `/use` (no run, so no anchor).

        False when the session has started: switching then hands it over through a run (checked here first for an
        unknown or the current profile, so those are refused without an anchor).
        """
        with self._session_lock(incoming.key):
            session = self.store.get_session(incoming.key)
            if session is not None and session.thread_id:
                if self.find_profile(profile).name == self.profile_for(session).name:
                    raise ValueError(f"当前话题已经使用 profile：{escape_markdown(profile)}")
                return False
            if not self.store.claim_message(claim):
                return True
            text = self._use(incoming, session, profile)
        self._reply(action.message_id, text, f"menu-{action.event_id}")
        self.store.finish_message(claim, "completed")
        return True

    def _click_failure(self, action: CardAction, claim: str, exc: Exception) -> None:
        """A refused or failed click, answered under its card with a key of its own (the card gets many clicks)."""
        text = self._failure_text(exc, f"card click {action.event_id}")
        self.store.finish_message(claim, "failed", str(exc))
        try:
            self.lark.reply(action.message_id, text, f"menu-error-{action.event_id}")
        except Exception:  # noqa: BLE001 - preserve the original failure
            LOGGER.exception("failed to report a card click failure to Feishu")

    # ------------------------------------------------------------- helpers

    def _retire_card(self, action: CardAction, note: str, fallback: dict) -> None:
        """Drop the clicked card's buttons (keeping its content when lark-cli fetched it) and add a note."""
        card = without_buttons(action.card_content, note) or fallback
        try:
            self.lark.update_card(action.message_id, card)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - the click itself was handled
            LOGGER.warning("failed to update card %s", action.message_id, exc_info=True)

    # ------------------------------------------------------------- approval cards

    def _post_approval(
        self, incoming: Incoming, task: RunningTask, request: ApprovalRequest, text: str, key: str
    ) -> None:
        """The approval request as a card with 允许/拒绝 while clicks can arrive, else the Markdown `text`."""
        summary = request.summary or request.tool_name
        card = None
        if self._buttons_on():
            card = approval_card(
                summary,
                root_id=incoming.root_id,
                request_id=request.id,
                requester=incoming.sender_id,
                timeout=self._approval_timeout(),
            )
        message_id, is_card = reply_card_or_text(self.lark, incoming.message_id, card, text, key)
        if is_card:
            task.approval_cards[request.id] = (message_id, summary)

    def _approval_timeout(self) -> str:
        seconds = getattr(self.approvals, "timeout_seconds", None)
        if not isinstance(seconds, (int, float)) or seconds <= 0:
            return ""
        return f"{int(seconds // 60)} 分钟" if seconds % 60 == 0 else f"{int(seconds)} 秒"

    def _resolve_approval(
        self, incoming: Incoming, allow: bool, note: str, request_id: str = ""
    ) -> ApprovalRequest | None:
        """Answer the oldest pending request of the topic, or `request_id` (a button), and show it on its card.

        The card is taken before answering: the agent may finish right after the answer, and the end of the
        run would otherwise mark the card as expired first.
        """
        assert self.approvals is not None
        task = self._running_task(incoming.key)
        target = request_id
        if not target:
            oldest = self.approvals.pending(incoming.key)
            target = oldest.id if oldest is not None else ""
        entry = task.approval_cards.pop(target, None) if task is not None and target else None
        if request_id:
            request = self.approvals.resolve(incoming.key, allow, note, request_id=request_id)
        else:
            request = self.approvals.resolve(incoming.key, allow, note)
        outcome = "allowed" if allow else "denied"
        if entry is not None and task is not None:
            if request is not None and request.id == target:
                self._show_approval_result(entry, outcome, incoming.sender_id, note)
            else:
                task.approval_cards.setdefault(target, entry)  # not the request answered here
        if request is not None and request.id != target and task is not None:
            self._close_approval_card(task, request.id, outcome, incoming.sender_id, note)
        return request

    def _close_approval_card(
        self, task: RunningTask, request_id: str, outcome: str, operator: str = "", note: str = ""
    ) -> None:
        """Show the outcome on the request's card (no buttons); each card is closed once."""
        entry = task.approval_cards.pop(request_id, None)
        if entry is not None:
            self._show_approval_result(entry, outcome, operator, note)

    def _show_approval_result(self, entry: tuple[str, str], outcome: str, operator: str, note: str) -> None:
        message_id, summary = entry
        try:
            self.lark.update_card(  # type: ignore[attr-defined]
                message_id, approval_result_card(summary, outcome, operator=operator, note=note)
            )
        except Exception:  # noqa: BLE001 - the decision itself went through
            LOGGER.warning("failed to update approval card %s", message_id, exc_info=True)

    def _expire_approval_cards(self, task: RunningTask) -> None:
        """At the end of a run every still-open approval card loses its buttons (the broker denied them)."""
        for request_id in list(task.approval_cards):
            self._close_approval_card(task, request_id, "expired")
