"""Which Feishu events the bridge handles and how they are routed.

Group messages: the bot is mentioned (or it is a reply in a topic it works in), the chat is bound, the sender allowed.
With `auto_bind`, an @ in a group that is not bound is taken too: it binds the group or asks the owners (groups.py).
Private chats with the bot (chat_type "p2p"): from an owner, when `direct_messages` is set; no mention needed.
Other bots: only in a folder whose `bots` admits them, and only when they @-mention this bot.
"""

from __future__ import annotations

import logging
from typing import Any

from feishu_bridge.attachments import parse_content
from feishu_bridge.bridge.control import CONTROL_COMMANDS
from feishu_bridge.bridge.core import BridgeCore, Incoming
from feishu_bridge.commands import parse_command, strip_mention
from feishu_bridge.config import ALL_MEMBERS

LOGGER = logging.getLogger(__name__)


class Routing(BridgeCore):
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

    def _in_active_topic(self, event: dict[str, Any], content: str) -> bool:
        """A message without @bot is for the bridge only as a reply in a topic it already works in.

        A new topic still needs @bot, and a message that @-mentions someone (or everyone) but not the bot
        is meant for them.
        """
        if not event.get("root_id") or event.get("mentions") or "@_all" in content or "@所有人" in content:
            return False
        key, _ = self._topic_key(event)
        return self._known_topic(key)

    def _known_topic(self, key: str) -> bool:
        return self.store.get_session(key) is not None or self.store.get_pending_request(key) is not None

    def _topic_key(self, event: dict[str, Any]) -> tuple[str, str]:
        """(session key, root id) of the conversation a message belongs to.

        Usually its root's. A request that quotes another message outside a thread is keyed by that message,
        but the bot answers in a thread under the request itself; messages in that thread are keyed by the
        request, which _handle_incoming recorded as an alias of the conversation.
        """
        key, root_id = self.session_key(event)
        if not self._known_topic(key):
            target = self.store.session_alias(key)
            if target and ":" in target:
                return target, target.split(":", 1)[1]
        return key, root_id

    @staticmethod
    def session_key(event: dict[str, Any]) -> tuple[str, str]:
        chat_id = str(event.get("chat_id", ""))
        root_id = str(event.get("root_id") or event.get("thread_id") or event.get("message_id") or event.get("id", ""))
        return f"{chat_id}:{root_id}", root_id

    def _incoming(self, event: dict[str, Any]) -> Incoming | None:
        if event.get("type") not in {None, "im.message.receive_v1"}:
            return None
        bot_mentions = self._bot_mentions(event)
        direct = event.get("chat_type") == "p2p"
        from_bot = event.get("sender_type") == "bot"
        if from_bot and (direct or not bot_mentions or event.get("sender_id") == self.config.bot_open_id):
            return None
        # Without an @ only replies in an active topic count (needs the receive-all-group-messages scope),
        # and those arrive for every group the bot is in, so their rejections are logged at DEBUG.
        log = LOGGER.info if bot_mentions or direct else LOGGER.debug
        message_id = str(event.get("message_id") or event.get("id") or "")
        chat_id = str(event.get("chat_id") or "")
        sender_id = str(event.get("sender_id") or "")
        content = str(event.get("content") or "").strip()
        if not message_id or not chat_id or not content:
            LOGGER.debug("skipping incomplete event: %s", event)
            return None
        binding = self.direct_binding(chat_id) if direct else self.binding_for(chat_id)
        if binding is None:
            if direct:
                log("ignoring private message: direct_messages is off (or no owners are known)")
            else:
                log("ignoring message from unbound chat: %s", chat_id)
            return None
        if from_bot:
            if not sender_id or not (ALL_MEMBERS in binding.bots or sender_id in binding.bots):
                log("ignoring bot %s in chat %s: not in the folder's bots", sender_id, chat_id)
                return None
        elif not sender_id or (binding.allowed_senders and sender_id not in binding.allowed_senders):
            log("ignoring unauthorized sender in chat %s", chat_id)
            return None
        if not bot_mentions and not direct and not self._in_active_topic(event, content):
            LOGGER.debug("ignoring message without a mention of the bridge bot")
            return None
        tokens = []
        for item in bot_mentions:
            if item.get("key"):
                tokens.append(str(item["key"]))
            if item.get("name"):
                tokens.append(f"@{item['name']}")
        key, root_id = self._topic_key(event)
        # Image/file markers ("[Image: img_x]" is non-empty content) become [附件N] placeholders.
        text, attachments = parse_content(str(event.get("message_type") or ""), content)
        return Incoming(
            binding=binding,
            message_id=message_id,
            chat_id=chat_id,
            root_id=root_id,
            key=key,
            sender_id=sender_id,
            # Without a bot mention there is nothing to strip; a literal leading "@param" stays text.
            text=strip_mention(text, tokens) if bot_mentions else text.strip(),
            owner=sender_id in self.config.write_senders,
            attachments=attachments,
            reply_to=str(event.get("reply_to") or ""),
            reply_to_root=bool(event.get("reply_to")) and event.get("reply_to") == event.get("root_id"),
            bot=from_bot,
        )

    @staticmethod
    def _command(incoming: Incoming) -> tuple[str, str] | None:
        if not incoming.text:
            return None if incoming.attachments else ("/help", "")  # attachments alone are a request
        return parse_command(incoming.text)

    def _is_control(self, incoming: Incoming) -> bool:
        command = self._command(incoming)
        return command is not None and command[0] in CONTROL_COMMANDS

    def accepts(self, event: dict[str, Any]) -> bool:
        """True when the bot is mentioned in a bound chat by an allowed sender, or would bind one (no side effects)."""
        return self._incoming(event) is not None or self._join_request(event)

    def _join_request(self, event: dict[str, Any]) -> bool:
        """An @ of the bot in a group that is not bound, while auto_bind is on (no side effects)."""
        if self.config.auto_bind is None or event.get("chat_type") == "p2p" or event.get("sender_type") == "bot":
            return False
        if event.get("type") not in {None, "im.message.receive_v1"}:
            return False
        chat_id = str(event.get("chat_id") or "")
        if not chat_id or not event.get("sender_id") or not (event.get("message_id") or event.get("id")):
            return False
        return self.binding_for(chat_id) is None and self.bot_mentioned(event)

    def is_control(self, event: dict[str, Any]) -> bool:
        """True for accepted fast-path commands: /help /status /stop /ok /no and aliases."""
        incoming = self._incoming(event)
        return incoming is not None and self._is_control(incoming)
