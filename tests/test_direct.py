"""Owners' private chats with the bot (`direct_messages`): no @ needed, a scratch folder, owners only."""

import json
import tempfile
import unittest
from pathlib import Path

try:
    from test_bridge import FakeLark, make_bridge, make_config
except ModuleNotFoundError:  # run as tests.test_direct from the repository root
    from tests.test_bridge import FakeLark, make_bridge, make_config

from feishu_bridge.cards import CardCallbacks, action_value, parse_card_action


def direct(message_id: str, content: str, **extra) -> dict:
    """A message in a private chat with the bot, as `lark-cli event consume` prints it (no mentions)."""
    event = {
        "type": "im.message.receive_v1",
        "chat_id": "oc_dm",
        "chat_type": "p2p",
        "sender_id": "ou_user",
        "sender_type": "user",
        "message_id": message_id,
        "message_type": "text",
        "content": content,
    }
    return {**event, **extra}


class CardLark(FakeLark):
    def __init__(self) -> None:
        super().__init__()
        self.cards = []

    def reply_card(self, message_id, card, idempotency_key):
        self._record(self.cards, (message_id, card, idempotency_key))
        return f"om_card{len(self.cards)}"

    def update_card(self, message_id, card):
        pass


class DirectMessageTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.scratch = self.folder / "scratch"
        self.scratch.mkdir()

    def make(self, **overrides):
        config = make_config(self.folder, direct_path=self.scratch, **overrides)
        return make_bridge(config)

    def test_owner_message_runs_in_the_scratch_folder_and_replies_continue_it(self) -> None:
        bridge, runners, lark = self.make()
        bridge.handle_event(direct("om_1", "查一下明天的日程"))
        first = runners["codex"].requests[0]
        self.assertEqual(first.folder, self.scratch)
        self.assertEqual(first.access, "write")
        self.assertIn("飞书私聊", first.prompt)
        self.assertIn("查一下明天的日程", first.prompt)
        self.assertEqual(lark.replies[0][0], "om_1")  # status and answer go to the message's thread
        self.assertTrue(bridge.store.is_direct_chat("oc_dm"))
        self.assertEqual(bridge.store.get_session("oc_dm:om_1").folder_path, str(self.scratch))

        # A reply in that thread continues the session; a new message in the chat starts another one.
        bridge.handle_event(direct("om_2", "再加上后天", root_id="om_1"))
        follow_up = runners["codex"].requests[1]
        self.assertEqual(follow_up.thread_id, "codex-thread-1")
        self.assertIn("来自飞书私聊的新消息", follow_up.prompt)
        bridge.handle_event(direct("om_3", "另一件事"))
        self.assertEqual(runners["codex"].requests[2].thread_id, "")

    def test_commands_work_without_a_mention(self) -> None:
        bridge, runners, lark = self.make()
        self.assertTrue(bridge.is_control(direct("om_status", "/status")))
        bridge.handle_event(direct("om_status", "/status"))
        self.assertIn("任务：空闲", lark.replies[-1][1])
        self.assertTrue(bridge.store.is_direct_chat("oc_dm"))  # also remembered from a command
        self.assertFalse(runners["codex"].requests)

    def test_only_owners_and_only_when_configured(self) -> None:
        bridge, runners, lark = self.make()
        self.assertFalse(bridge.accepts(direct("om_1", "帮我删库", sender_id="ou_stranger")))
        bridge.handle_event(direct("om_1", "帮我删库", sender_id="ou_stranger"))
        self.assertFalse(bridge.accepts(direct("om_2", "hi", sender_type="bot")))
        self.assertEqual((lark.replies, runners["codex"].requests), ([], []))
        self.assertFalse(bridge.store.is_direct_chat("oc_dm"))

        off, runners, lark = make_bridge(make_config(self.folder))
        self.assertFalse(off.accepts(direct("om_3", "hi")))
        # Without owners nobody may use it: an empty allowed list would let everyone in.
        nobody, _, _ = self.make(write_senders=frozenset())
        self.assertFalse(nobody.accepts(direct("om_4", "hi")))
        self.assertIsNone(nobody.direct_binding("oc_dm"))

    def test_group_messages_are_unchanged(self) -> None:
        bridge, runners, _ = self.make()
        group = {**direct("om_g", "随便聊聊"), "chat_type": "group", "chat_id": "oc_other"}
        self.assertFalse(bridge.accepts(group))  # unbound group, no mention
        mentioned = {**group, "mentions": [{"id": "ou_bot"}]}
        self.assertFalse(bridge.accepts(mentioned))  # still unbound
        self.assertTrue(bridge.accepts({**mentioned, "chat_id": "oc_chat"}))  # the bound group

    def test_known_private_chats_resolve_for_clicks_and_resumes(self) -> None:
        bridge, _, _ = self.make()
        self.assertIsNone(bridge.binding_for("oc_dm"))  # never answered there
        bridge.handle_event(direct("om_status", "/status"))
        binding = bridge.binding_for("oc_dm")
        self.assertEqual((binding.path, binding.direct, binding.allowed_senders), (self.scratch, True, {"ou_user"}))
        self.assertFalse(bridge.binding_for("oc_chat").direct)
        # Turning direct_messages off later closes the chats it opened.
        bridge.config = make_config(self.folder)
        self.assertIsNone(bridge.binding_for("oc_dm"))

    def test_menu_card_buttons_work_in_a_private_chat(self) -> None:
        bridge, _, _ = self.make()
        lark = CardLark()
        bridge.lark = lark
        bridge.card_callbacks = CardCallbacks()
        bridge.card_callbacks.mark_ready()
        bridge.handle_event(direct("om_menu", "/menu"))
        menu_to, menu, _ = lark.cards[-1]
        self.assertEqual(menu_to, "om_menu")
        value = action_value("menu", "om_menu", "status")

        def click(operator: str, event_id: str):
            return parse_card_action(
                {
                    "type": "card.action.trigger",
                    "event_id": event_id,
                    "operator_id": operator,
                    "message_id": "om_card1",
                    "chat_id": "oc_dm",
                    "action_tag": "button",
                    "action_value": json.dumps(value),
                }
            )

        bridge.handle_card_action(click("ou_user", "ev_1"))
        self.assertEqual(lark.replies[-1][0::2], ("om_card1", "menu-ev_1-0"))
        self.assertIn("任务：空闲", lark.replies[-1][1])
        bridge.handle_card_action(click("ou_stranger", "ev_2"))  # not an owner: ignored like their messages
        self.assertEqual(len(lark.replies), 1)


if __name__ == "__main__":
    unittest.main()
