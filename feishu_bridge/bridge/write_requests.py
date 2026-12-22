"""A member's (read-only) run that needs more asks the owners: a card with 允许/不允许 that waits for days.

The agent ends its answer with WRITE_REQUEST_MARK and what it would do. The bridge takes that part out, posts it as a
card that mentions the owners, and the run is over: nothing blocks the topic meanwhile. An owner's 允许 then starts
an ordinary run of that owner in the topic (same queue, access, journal and outbox as if they had written "可以改"),
told to do what the card showed. Each request is answered once.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace

from feishu_bridge.bridge.core import QUEUED_REACTION, BridgeCore, Incoming
from feishu_bridge.cards import CardAction, card_person, notice_card, write_request_card
from feishu_bridge.lark import escape_markdown, mention, reply_card_or_text

LOGGER = logging.getLogger(__name__)

WRITE_REQUEST_MARK = "[需要主人批准]"
WRITE_REQUEST_SECONDS = 7 * 86400  # like the attachments the request may be about
MAX_PLAN_CHARS = 1500  # the card shows all of what an owner allows, so a longer plan is cut for the run too
MAX_SHOWN_REQUEST = 300
OWNERS_ONLY = "只有 owner 可以批准"
ASKED = "这一步需要主人批准，已在下面发出请求。"

ASK_PROMPT = (
    "如果请求人要求的操作超出上面的权限（比如修改项目文件、运行这里没有的程序），先完成权限内能做的部分，"
    f"再在回答的最后另起一行写 {WRITE_REQUEST_MARK}，后面用简短的纯文本写清楚要做什么、会改哪些文件、"
    f"运行什么（{MAX_PLAN_CHARS} 字以内，不用 Markdown）。桥接会把这一段做成审批卡片发给主人，"
    "主人允许后由你以可写权限继续；不需要这类操作时不要写。"
)
GRANTED_PROMPT = (
    "主人已批准 {member} 的请求，这一轮你有可写权限。只做下面批准的操作，不要扩大范围；"
    "其他成员在提出请求之后发来的消息不在批准范围内。\n\n批准的操作：\n{plan}\n\n原来的请求：\n{request}"
)

_MARK_RE = re.compile(rf"^[ \t>*]*{re.escape(WRITE_REQUEST_MARK)}[*：: \t]*", re.MULTILINE)


def split_write_request(text: str) -> tuple[str, str]:
    """(answer without the request, what the agent asks to do); the latter is "" when it asks nothing."""
    match = _MARK_RE.search(text)
    if match is None:
        return text, ""
    plan = text[match.end() :].strip()
    if len(plan) > MAX_PLAN_CHARS:
        plan = plan[:MAX_PLAN_CHARS] + "\n…（太长，后面已省略，不在批准范围内）"
    return text[: match.start()].rstrip(), plan


class WriteRequests(BridgeCore):
    def _may_ask_owner(self, incoming: Incoming, access: str) -> bool:
        """Read-only because of who asks (not because approvals are down), with an owner to answer."""
        may_write = self._may_write(incoming)  # type: ignore[attr-defined]
        return access == "readonly" and not may_write and bool(self._owners_here(incoming))

    def _owners_here(self, incoming: Incoming) -> list[str]:
        """Owners whose click counts in this folder's group."""
        allowed = incoming.binding.allowed_senders
        return sorted(owner for owner in self.config.write_senders if not allowed or owner in allowed)

    def _post_write_request(self, incoming: Incoming, run_id: str, request: str, plan: str) -> None:
        """After the answer: remember the request and show it to the owners."""
        shown = request if len(request) <= MAX_SHOWN_REQUEST else request[:MAX_SHOWN_REQUEST] + "…"
        owners = self._owners_here(incoming)
        try:
            self.store.add_write_request(run_id, incoming.key, incoming.sender_id, request, plan)
            card = None
            if self._buttons_on():  # type: ignore[attr-defined]
                card = write_request_card(
                    shown, plan, root_id=incoming.root_id, ref=run_id, requester=incoming.sender_id, owners=owners
                )
            who = " ".join(mention(owner) for owner in owners)
            text = (
                f"{who} 🔐 {mention(incoming.sender_id)} 的请求需要你批准：\n\n{escape_markdown(plan)}\n\n"
                "同意的话，在本话题 @我 回复“可以改”。"
            )
            reply_card_or_text(self.lark, incoming.message_id, card, text, f"ask-{run_id}")
        except Exception:  # noqa: BLE001 - the answer is already delivered
            LOGGER.warning("could not ask the owners for %s", run_id, exc_info=True)

    def notify_click_queued(self, action: CardAction) -> None:
        """允许 while the topic is busy: a ⏳ reaction on the card until its turn comes."""
        with self.queued_lock:
            if action.name != "grant" or action.message_id in self.queued_reactions:
                return
        reaction_id = self._add_reaction(action.message_id, QUEUED_REACTION)  # type: ignore[attr-defined]
        if not reaction_id:
            return
        with self.queued_lock:  # its turn may have come meanwhile
            asked = self.store.get_write_request(action.ref)
            waiting = asked is not None and asked.state == "open"
            if waiting:
                self.queued_reactions[action.message_id] = reaction_id
        if not waiting:
            self._clear_reaction(action.message_id, reaction_id)  # type: ignore[attr-defined]

    def _write_request_click(self, incoming: Incoming, action: CardAction, claim: str) -> None:
        """允许 (on the topic's worker: it starts a run) or 不允许."""
        if self.store.message_status(claim) is not None:
            LOGGER.info("ignoring duplicate card click %s", action.event_id)
            return
        self._clear_queued_reaction(action.message_id)  # type: ignore[attr-defined]
        granted = action.name == "grant"
        try:
            if not incoming.owner:
                raise PermissionError(OWNERS_ONLY)
            state = "granted" if granted else "refused"
            settled = self.store.settle_write_request(action.ref, incoming.key, state, WRITE_REQUEST_SECONDS)
            asked = self.store.get_write_request(action.ref)
            if not settled or asked is None:
                if asked is None or asked.state == "open":  # otherwise the card shows the answer already
                    self._close_write_request(action, "⌛ 已过期", "grey", "⌛ 已过期，请重新提出请求")
                return
            member = mention(asked.sender_id)
            note = f"🔓 已允许 {member} 的请求，开始执行" if granted else f"🚫 主人没有同意 {member} 的请求"
            try:
                anchor = self.lark.reply(action.message_id, note, f"ask-{state}-{action.ref}")
            except Exception:
                self.store.reopen_write_request(action.ref)  # nothing ran: the buttons still work
                raise
        except Exception as exc:  # noqa: BLE001 - answered in the topic like a command
            self._click_failure(action, claim, exc)  # type: ignore[attr-defined]
            return
        title, template = ("✅ 已允许", "green") if granted else ("🚫 已拒绝", "red")
        self._close_write_request(action, title, template, f"{title}，由 {card_person(incoming.sender_id)} 处理")
        if not granted:
            return
        text = GRANTED_PROMPT.format(member=member, plan=asked.plan, request=asked.request)
        self._handle_incoming(  # type: ignore[attr-defined]
            replace(incoming, message_id=anchor, text=text), claim_id=claim, react=False
        )

    def _close_write_request(self, action: CardAction, title: str, template: str, note: str) -> None:
        self._retire_card(action, note, notice_card(title, template, note))  # type: ignore[attr-defined]
