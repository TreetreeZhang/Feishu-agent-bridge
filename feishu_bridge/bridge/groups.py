"""Groups the bot is added to (`auto_bind`): each gets a folder of its own, without editing the config by hand.

- An owner adds the bot to a group, or @-mentions it in a group that is not bound: the group is bound at once.
- Someone else does: each owner gets a private card (开通 / 忽略) and the group hears that it waits for them.
  Until an owner agrees nobody there gets an answer; after 忽略, @-mentions stay unanswered.
- The bot is removed from a group: the group's binding goes. Its folder stays on disk and is used again, with the
  binding's options, if the group is bound again.

A new group's folder is `auto_bind.root/<name>`, named after the group in ASCII only (agents keep per-folder state,
such as Claude's project directory, under a name that replaces other characters, so two Chinese names could
collide), with the folders[] options of `auto_bind.folder`. The bridge rewrites the config file
(setup.append_folder / update_folder / remove_folder) and re-reads the bindings at once; nothing needs a restart.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from feishu_bridge import setup
from feishu_bridge.bridge.core import BridgeCore, Incoming, _file_stamp
from feishu_bridge.cards import (
    JOIN_ALLOW,
    JOIN_IGNORE,
    JOIN_OPEN,
    JOIN_OUTCOMES,
    JOIN_SOLO,
    JOIN_UNBIND,
    CardAction,
    group_card,
    group_unbound_card,
    join_request_card,
    join_result_card,
)
from feishu_bridge.config import FolderBinding, load_bindings
from feishu_bridge.events import BOT_ADDED, BOT_REMOVED
from feishu_bridge.lark import LarkError, chat_info, code_span, escape_markdown

LOGGER = logging.getLogger(__name__)

GROUP_NOTICE = "👋 已请主人确认，确认后就可以 @我 提问了。"
WAITING_REPLY = "本群还没开通，已请主人确认；确认后再 @我 就可以了。"
READ_ONLY = "主人的任务可以改工作目录里的文件；其他人只读：能读他们发来或引用的文件，不能改本地文件。"
# One membership change at a time: deciding a group's folder and writing the config must not interleave.
_LOCK = threading.RLock()


def folder_name(name: str, chat_id: str) -> str:
    """The ASCII words of a group's name, e.g. "Calibration & R2S" -> "calibration-r2s"; else group-<id tail>."""
    slug = "-".join(re.findall(r"[a-z0-9]+", name.lower()))[:48].strip("-")
    return slug or f"group-{chat_id.removeprefix('oc_')[-8:]}"


def _event_fields(event: dict[str, Any]) -> tuple[str, str, str, bool, str]:
    """(chat_id, name, operator open_id, external, event_id) of a bot added/removed event (raw envelope or flat)."""
    body = event.get("event") if isinstance(event.get("event"), dict) else event
    header = event.get("header") if isinstance(event.get("header"), dict) else {}
    names = body.get("i18n_names") if isinstance(body.get("i18n_names"), dict) else {}
    operator = body.get("operator_id")
    operator_id = operator.get("open_id") if isinstance(operator, dict) else operator
    return (
        str(body.get("chat_id") or ""),
        str(body.get("name") or names.get("zh_cn") or ""),
        str(operator_id or ""),
        bool(body.get("external")),
        str(header.get("event_id") or event.get("event_id") or ""),
    )


class GroupJoins(BridgeCore):
    # ------------------------------------------------------------- events

    def handle_group_event(self, kind: str, event: dict[str, Any]) -> None:
        """The bot was added to (BOT_ADDED) or removed from (BOT_REMOVED) a group; from the event dispatcher."""
        if self.config.auto_bind is None:
            return
        chat_id, name, operator_id, external, event_id = _event_fields(event)
        if not chat_id.startswith("oc_"):
            LOGGER.info("ignoring %s without a chat id", kind)
            return
        claim = f"group:{event_id}" if event_id else ""
        if claim and not self.store.claim_message(claim):
            LOGGER.info("ignoring duplicate %s for %s", kind, chat_id)
            return
        try:
            if kind == BOT_ADDED:
                self._bot_added(chat_id, name, operator_id, external)
            elif kind == BOT_REMOVED:
                self._bot_removed(chat_id)
        except Exception:  # noqa: BLE001 - one bad event must not stop the others
            LOGGER.exception("failed to handle %s for %s", kind, chat_id)
        if claim:
            self.store.finish_message(claim, "completed")

    def _bot_added(self, chat_id: str, name: str, operator_id: str, external: bool) -> None:
        if self.binding_for(chat_id) is not None:
            LOGGER.info("bot added to %s, which is bound already", chat_id)
            return
        if operator_id in self.config.write_senders:
            self._bind_group(chat_id, name)
            return
        if self._ask_owners(chat_id, name, operator_id, external, again=True):
            self._send_text(chat_id, GROUP_NOTICE, f"join-notice-{chat_id}-{int(time.time())}")

    def _bot_removed(self, chat_id: str) -> None:
        with _LOCK:
            self.refresh_bindings()
            binding = next((item for item in self.config.bindings if item.chat_id == chat_id), None)
            request = self.store.group_join(chat_id)
            if binding is not None:
                self._unbind_folder(chat_id, binding, "left")
                LOGGER.info("bot removed from %s: unbound %s (the folder stays)", chat_id, binding.path)
            elif request is not None:
                self.store.settle_join(chat_id, "left")
        if request is not None and request.status == "pending":
            self._update_cards(request.cards, join_result_card(request.name, "left"))

    # ------------------------------------------------------------- an @ in a group that is not bound

    def _join_from_message(self, event: dict[str, Any]) -> Incoming | None:
        """An owner's @ binds the group and is then handled as usual; anyone else's asks the owners (once)."""
        chat_id = str(event.get("chat_id") or "")
        sender_id = str(event.get("sender_id") or "")
        message_id = str(event.get("message_id") or event.get("id") or "")
        info = self._chat_info(chat_id)
        name = str(info.get("name") or "")
        if sender_id in self.config.write_senders:
            try:
                self._bind_group(chat_id, name)
            except Exception as exc:  # noqa: BLE001 - told in the group instead
                LOGGER.warning("failed to bind %s", chat_id, exc_info=True)
                self._reply(message_id, f"❌ 接入本群失败：{escape_markdown(str(exc))}", f"join-failed-{message_id}")
                return None
            return self._incoming(event)
        self._ask_owners(chat_id, name, sender_id, bool(info.get("external")), again=False)
        request = self.store.group_join(chat_id)
        if request is not None and request.status == "pending":
            self._reply(message_id, WAITING_REPLY, f"join-waiting-{message_id}")
        return None

    def _chat_info(self, chat_id: str) -> dict[str, Any]:
        """The group's name and whether it is external, as the bot sees it; {} when that fails."""
        try:
            return chat_info(self.config.lark_cli, chat_id)
        except (LarkError, OSError) as exc:
            LOGGER.warning("could not look up group %s: %s", chat_id, exc)
            return {}

    # ------------------------------------------------------------- binding

    def _bind_group(self, chat_id: str, name: str) -> FolderBinding:
        """Bind the group to a folder of its own (made if needed) and post the 👋 card there."""
        auto = self.config.auto_bind
        if auto is None:
            raise RuntimeError("auto_bind 未开启")
        with _LOCK:
            binding = self.binding_for(chat_id)
            if binding is not None:
                return binding
            folder, options = self._group_folder(chat_id, name)
            folder.mkdir(parents=True, exist_ok=True)
            self._change_config(lambda path: setup.append_folder(path, folder, chat_id, options=options))
            binding = self.binding_for(chat_id)
            if binding is None:  # the file was rewritten by someone else in between
                raise RuntimeError("配置已写入，但重新读取时没有这个群")
            self.store.settle_join(chat_id, "bound", folder=str(folder), options=options, name=name)
        LOGGER.info("bound group %s (%s) to %s", chat_id, name, folder)
        self._post_group_card(binding)
        return binding

    def _group_folder(self, chat_id: str, name: str) -> tuple[Path, dict]:
        """(folder, folders[] options): what the group had before, if that folder is still there and free;
        else a new folder under auto_bind.root with the options of auto_bind.folder."""
        auto = self.config.auto_bind
        assert auto is not None
        taken = {binding.path for binding in self.config.bindings}
        previous = self.store.group_join(chat_id)
        if previous is not None and previous.folder:
            folder = Path(previous.folder)
            if folder.is_dir() and folder not in taken:
                return folder, previous.options
        base = folder_name(name, chat_id)
        folder, number = auto.root / base, 2
        while folder.exists() or folder in taken:
            folder, number = auto.root / f"{base}-{number}", number + 1
        return folder, dict(auto.folder)

    def _unbind_folder(self, chat_id: str, binding: FolderBinding, status: str) -> None:
        """Drop the group's folders[] entry; remember its folder and options for when it is bound again."""
        entry = self._change_config(lambda path: setup.remove_folder(path, chat_id)) or {}
        options = {key: value for key, value in entry.items() if key not in ("path", "chat_id")}
        self.store.settle_join(chat_id, status, folder=str(binding.path), options=options)

    def _change_config(self, change: Callable[[Path], Any]) -> Any:
        """Apply `change` to the config file, then adopt its folders[] at once (raises when the file is invalid)."""
        path = self.config_path
        if path is None:
            raise RuntimeError("bridge 没有配置文件，无法改动群的绑定")
        result = change(path)
        bindings = load_bindings(path)
        with self.config_lock:
            self.config = replace(self.config, bindings=bindings)
            self.config_stamp = _file_stamp(path)
        return result

    def _access(self, binding: FolderBinding) -> str:
        owners = self.config.write_senders
        if not binding.allowed_senders:
            who = "所有成员都可以 @我 提问。"
        elif binding.allowed_senders <= owners:
            who = "只有主人可以 @我。"
        else:
            who = "名单里的成员可以 @我 提问。"
        return who + READ_ONLY

    def _post_group_card(self, binding: FolderBinding) -> None:
        folder = self._show_path(binding.path)
        key = f"group-{binding.chat_id}-{int(time.time())}"
        send_card = getattr(self.lark, "send_card", None)
        if self._buttons_on() and send_card is not None:
            card = group_card(binding.chat_id, folder, self._access(binding), solo=bool(binding.allowed_senders))
            try:
                send_card(binding.chat_id, card, key)
            except Exception:  # noqa: BLE001 - the group works without it
                LOGGER.warning("failed to post the group card to %s", binding.chat_id, exc_info=True)
            return
        text = (
            f"👋 本群已接入，工作目录 {code_span(folder)}。{self._access(binding)}\n\n"
            "新建话题 @我 描述任务即可；@我 `/help` 查看命令。"
        )
        self._send_text(binding.chat_id, text, key)

    # ------------------------------------------------------------- asking the owners

    def _ask_owners(self, chat_id: str, name: str, operator_id: str, external: bool, *, again: bool) -> bool:
        """Send each owner a private 开通/忽略 card for the group; False when they were not asked (see ask_join)."""
        owners = sorted(self.config.write_senders)
        if not owners:
            LOGGER.warning("nobody to ask about group %s: no owners are known", chat_id)
            return False
        if not self.store.ask_join(chat_id, name, operator_id, external, again=again):
            return False
        folder, options = self._group_folder(chat_id, name)
        who = "只有名单里的成员可以 @我 提问。" if options.get("allowed_senders") else "群成员都可以 @我 提问。"
        access = who + READ_ONLY
        folder_text = self._show_path(folder)
        send_card = getattr(self.lark, "send_card", None)
        cards: list[str] = []
        stamp = int(time.time())
        for owner in owners:
            key = f"join-{chat_id}-{owner}-{stamp}"
            try:
                if self._buttons_on() and send_card is not None:
                    card = join_request_card(chat_id, name, operator_id, folder_text, access, external=external)
                    cards.append(send_card(owner, card, key))
                else:
                    where = f"群「{escape_markdown(name)}」" if name else f"群 {code_span(chat_id)}"
                    warning = "（外部群）" if external else ""
                    self._send_text(
                        owner,
                        f"🔔 有成员把我拉进了{where}{warning}。要开通就在那个群里 @我 一下；不开通则不用理会。",
                        key,
                    )
            except Exception:  # noqa: BLE001 - the other owners can still answer
                LOGGER.warning("failed to ask owner %s about group %s", owner, chat_id, exc_info=True)
        self.store.set_join_cards(chat_id, cards)
        LOGGER.info("asked %d owner(s) whether to bind group %s (%s)", len(owners), chat_id, name)
        return True

    # ------------------------------------------------------------- clicks

    def _join_click(self, action: CardAction) -> None:
        """开通/忽略 on an owner's card, or 仅主人可用/所有成员可用/解除绑定 on a group's 👋 card: owners only."""
        if action.operator_id not in self.config.write_senders:
            LOGGER.info("ignoring %s on a group card: the clicker is not an owner", action.ref)
            return
        claim = f"card:{action.event_id}"
        if not self.store.claim_message(claim):
            LOGGER.info("ignoring duplicate card click %s", action.event_id)
            return
        chat_id = action.root_id
        try:
            with _LOCK:
                if action.ref in (JOIN_ALLOW, JOIN_IGNORE):
                    self._answer_join(action, chat_id)
                elif action.ref in (JOIN_SOLO, JOIN_OPEN):
                    self._switch_access(action, chat_id)
                elif action.ref == JOIN_UNBIND:
                    self._unbind(action, chat_id)
        except Exception as exc:  # noqa: BLE001 - answered under the card
            # A refusal (ValueError: the group changed meanwhile) needs no traceback.
            LOGGER.warning("group card click %s failed: %s", action.ref, exc, exc_info=not isinstance(exc, ValueError))
            self.store.finish_message(claim, "failed", str(exc))
            try:
                self._reply(
                    action.message_id, f"❌ 操作失败：{escape_markdown(str(exc))}", f"join-failed-{action.event_id}"
                )
            except Exception:  # noqa: BLE001 - nothing more to do
                LOGGER.warning("failed to report a group card failure", exc_info=True)
            return
        self.store.finish_message(claim, "completed")

    def _answer_join(self, action: CardAction, chat_id: str) -> None:
        request = self.store.group_join(chat_id)
        if request is None or request.status != "pending":
            # Decided already (by another owner, or by an @ in the group), or the bot was removed.
            status = request.status if request is not None and request.status in JOIN_OUTCOMES else "left"
            folder = self._show_path(Path(request.folder)) if request is not None and request.folder else ""
            self._update_cards(
                [action.message_id], join_result_card(request.name if request else "", status, folder=folder)
            )
            return
        if action.ref == JOIN_IGNORE:
            self.store.settle_join(chat_id, "ignored")
            self._update_cards(request.cards, join_result_card(request.name, "ignored", operator=action.operator_id))
            return
        binding = self._bind_group(chat_id, request.name)
        result = join_result_card(
            request.name, "bound", folder=self._show_path(binding.path), operator=action.operator_id
        )
        self._update_cards(request.cards, result)

    def _switch_access(self, action: CardAction, chat_id: str) -> None:
        binding = self.binding_for(chat_id)
        if binding is None or binding.direct:
            raise ValueError("本群已不在绑定中；在群里 @我 可重新开通")
        allowed = None if action.ref == JOIN_OPEN else sorted(self.config.write_senders)
        self._change_config(lambda path: setup.update_folder(path, chat_id, {"allowed_senders": allowed}))
        binding = self.binding_for(chat_id)
        assert binding is not None
        folder = self._show_path(binding.path)
        card = group_card(chat_id, folder, self._access(binding), solo=bool(binding.allowed_senders))
        self._update_cards([action.message_id], card)
        LOGGER.info("group %s: %s", chat_id, "owners only" if allowed else "open to all members")

    def _unbind(self, action: CardAction, chat_id: str) -> None:
        binding = self.binding_for(chat_id)
        if binding is None or binding.direct:
            raise ValueError("本群已经解除绑定")
        # Members' @ in the group stay unanswered, as after 忽略; an owner's @ binds it again.
        self._unbind_folder(chat_id, binding, "ignored")
        self._update_cards([action.message_id], group_unbound_card(self._show_path(binding.path), action.operator_id))
        LOGGER.info("group %s unbound by an owner (the folder %s stays)", chat_id, binding.path)

    # ------------------------------------------------------------- sending

    def _send_text(self, chat_id: str, text: str, key: str) -> None:
        """A new message to a chat, or privately to a user (ou_); failures are logged."""
        send = getattr(self.lark, "send", None)
        if send is None:
            return
        try:
            send(chat_id, text, key)
        except Exception:  # noqa: BLE001 - a notice only
            LOGGER.warning("failed to send a message to %s", chat_id, exc_info=True)

    def _update_cards(self, message_ids: list[str] | tuple[str, ...], card: dict[str, Any]) -> None:
        update = getattr(self.lark, "update_card", None)
        if update is None:
            return
        for message_id in message_ids:
            try:
                update(message_id, card)
            except Exception:  # noqa: BLE001 - the decision itself stands
                LOGGER.warning("failed to update card %s", message_id, exc_info=True)
