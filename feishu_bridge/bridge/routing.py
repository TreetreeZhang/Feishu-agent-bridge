"""Which Feishu events the bridge handles (bot mentioned, bound chat, allowed sender) and how they are routed."""

from __future__ import annotations

import logging
from typing import Any

from feishu_bridge.bridge.control import CONTROL_COMMANDS
from feishu_bridge.bridge.core import BridgeCore, Incoming
from feishu_bridge.commands import parse_command, strip_mention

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
