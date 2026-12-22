"""Groups the bot is added to (`auto_bind`): bound by an owner, asked about otherwise, unbound when it leaves."""

import json
import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path

try:
    from test_bridge import make_bridge, make_config, message
    from test_cards_bridge import CardLark, buttons, card_title, text_of
except ModuleNotFoundError:  # run as tests.test_groups from the repository root
    from tests.test_bridge import make_bridge, make_config, message
    from tests.test_cards_bridge import CardLark, buttons, card_title, text_of

from feishu_bridge.bridge.groups import folder_name
from feishu_bridge.cards import CardCallbacks, card_json, parse_card_action
from feishu_bridge.config import AutoBind, load_config, unknown_keys
from feishu_bridge.events import BOT_ADDED, BOT_REMOVED, EventDispatcher, consume_events
from feishu_bridge.setup import SetupError, append_folder, remove_folder, update_folder, write_config

OWNER = "ou_user"  # the owner in make_config
MEMBER = "ou_member"


class GroupLark(CardLark):
    """CardLark that also posts new messages and cards (to a chat, or privately to a user)."""

    def __init__(self) -> None:
        super().__init__()
        self.sent = []  # (chat or user, text, key)
        self.posted = []  # (chat or user, card, key, message_id)

    def send(self, chat_id, text, idempotency_key):
        self._record(self.sent, (chat_id, text, idempotency_key))
        return f"om_sent{len(self.sent)}"

    def send_card(self, chat_id, card, idempotency_key):
        card_id = f"om_posted{len(self.posted) + 1}"
        self._record(self.posted, (chat_id, card, idempotency_key, card_id))
        return card_id

    def posted_to(self, chat_id):
        return [item for item in self.posted if item[0] == chat_id]


def bot_event(kind, chat_id="oc_new", name="Calibration & R2S", operator=OWNER, event_id="ev_add", external=False):
    """A bot added/removed event as lark-cli prints it (the raw envelope)."""
    return {
        "schema": "2.0",
        "header": {"event_id": event_id, "event_type": kind},
        "event": {
            "chat_id": chat_id,
            "name": name,
            "external": external,
            "operator_id": {"open_id": operator, "union_id": "on_x", "user_id": "u_x"},
        },
    }


def join_click(value, card_id, operator=OWNER, event_id="ev_click", chat_id="oc_dm", card=None):
    event = {
        "type": "card.action.trigger",
        "event_id": event_id,
        "operator_id": operator,
        "message_id": card_id,
        "chat_id": chat_id,
        "action_tag": "button",
        "action_value": json.dumps(value),
        "card_content": card_json(card) if card else "",
    }
    action = parse_card_action(event)
    assert action is not None, event
    return action


class GroupTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.project = self.home / "project"
        self.project.mkdir()
        self.root = self.home / "workspaces"  # made on first use
        self.config_path = self.home / "config.json"
        write_config(self.config_path, {"folders": [{"path": str(self.project), "chat_id": "oc_chat"}]})

    def make(self, folder_options=(), buttons_on=True):
        config = make_config(
            self.project, db_path=self.home / "bridge.sqlite3", auto_bind=AutoBind(self.root, tuple(folder_options))
        )
        bridge, runners, _ = make_bridge(config)
        bridge.lark = lark = GroupLark()
        bridge.card_callbacks = CardCallbacks()
        if buttons_on:
            bridge.card_callbacks.mark_ready()
        bridge.watch_config(self.config_path)
        bridge._chat_info = lambda chat_id: {"name": "Calibration & R2S", "external": False}
        return bridge, runners, lark

    def folders(self):
        return json.loads(self.config_path.read_text())["folders"]


class OwnerAddsTheBotTests(GroupTestCase):
    def test_the_group_gets_a_folder_and_members_can_ask_read_only(self) -> None:
        bridge, runners, lark = self.make(folder_options=(("approvals", False),))
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED))
        folder = self.root / "calibration-r2s"
        self.assertTrue(folder.is_dir())
        self.assertEqual(
            self.folders()[-1], {"path": str(folder), "chat_id": "oc_new", "approvals": False}
        )  # the options of auto_bind.folder ride along
        self.assertEqual(bridge.binding_for("oc_new").path, folder)
        ((chat, card, _, _),) = lark.posted
        self.assertEqual((chat, card_title(card)), ("oc_new", "👋 本群已接入"))
        self.assertIn("所有成员都可以 @我 提问", text_of(card))
        self.assertFalse(lark.sent)  # nobody had to be asked

        bridge.handle_event(message("om_q", "这个方案怎么样", chat_id="oc_new", sender_id=MEMBER))
        request = runners["codex"].requests[-1]
        self.assertEqual((request.folder, request.access), (folder, "readonly"))
        bridge.handle_event(message("om_w", "改一下", chat_id="oc_new"))
        self.assertEqual(runners["codex"].requests[-1].access, "write")

    def test_an_owner_at_in_a_group_that_is_not_bound_binds_it_and_is_answered(self) -> None:
        bridge, runners, lark = self.make()
        event = message("om_hi", "帮我看看", chat_id="oc_new")
        self.assertTrue(bridge.accepts(event))
        self.assertFalse(bridge.is_control(event))
        bridge.handle_event(event)
        self.assertEqual(bridge.binding_for("oc_new").path, self.root / "calibration-r2s")
        self.assertEqual(runners["codex"].requests[-1].folder, self.root / "calibration-r2s")
        self.assertEqual(card_title(lark.posted[0][1]), "👋 本群已接入")

    def test_nothing_changes_without_auto_bind_or_for_a_bound_group(self) -> None:
        bridge, runners, lark = self.make()
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, chat_id="oc_chat"))
        self.assertEqual((len(self.folders()), lark.posted), (1, []))
        bridge.config = make_config(self.project, db_path=self.home / "bridge.sqlite3")  # auto_bind off
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, event_id="ev_2"))
        event = message("om_hi", "帮我看看", chat_id="oc_new")
        self.assertFalse(bridge.accepts(event))
        bridge.handle_event(event)
        self.assertEqual((len(self.folders()), lark.posted, runners["codex"].requests), (1, [], []))

    def test_folder_names_are_ascii_and_never_reuse_another_folder(self) -> None:
        self.assertEqual(folder_name("Calibration & R2S", "oc_1"), "calibration-r2s")
        self.assertEqual(folder_name("仿真real2sim宣发", "oc_1"), "real2sim")
        self.assertEqual(folder_name("机器人日报", "oc_0123456789abcdef"), "group-89abcdef")
        bridge, _, _ = self.make()
        (self.root / "calibration-r2s").mkdir(parents=True)  # someone else's folder
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED))
        self.assertEqual(bridge.binding_for("oc_new").path, self.root / "calibration-r2s-2")

    def test_a_redelivered_event_is_handled_once(self) -> None:
        bridge, _, lark = self.make()
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, operator=MEMBER))
        _, card, _, card_id = lark.posted[0]
        bridge.handle_card_action(join_click(buttons(card)[1], card_id))  # 忽略
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, operator=MEMBER))  # same event id
        self.assertEqual(len(lark.posted), 1)


class MemberAddsTheBotTests(GroupTestCase):
    def ask(self, bridge, lark):
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, operator=MEMBER, external=True))
        ((owner, card, _, card_id),) = lark.posted
        self.assertEqual((owner, card_title(card)), (OWNER, "🔔 新群等你确认"))
        return card, card_id

    def test_owners_are_asked_privately_and_the_group_waits(self) -> None:
        bridge, runners, lark = self.make()
        card, card_id = self.ask(bridge, lark)
        self.assertIn("外部群", text_of(card))
        self.assertIn("calibration-r2s", text_of(card))
        self.assertEqual(
            [(chat, text) for chat, text, _ in lark.sent], [("oc_new", "👋 已请主人确认，确认后就可以 @我 提问了。")]
        )
        self.assertIsNone(bridge.binding_for("oc_new"))
        self.assertEqual(len(self.folders()), 1)

        # A member's @ meanwhile is told to wait, and asks nobody again.
        bridge.handle_event(message("om_q", "在吗", chat_id="oc_new", sender_id=MEMBER))
        self.assertIn("已请主人确认", lark.replies[-1][1])
        self.assertEqual((len(lark.posted), runners["codex"].requests), (1, []))

        allow, ignore = buttons(card)
        self.assertEqual((allow["a"], allow["t"], allow["r"], ignore["r"]), ("join", "oc_new", "allow", "ignore"))
        bridge.handle_card_action(join_click(allow, card_id, operator=MEMBER))  # only owners decide
        self.assertIsNone(bridge.binding_for("oc_new"))
        bridge.handle_card_action(join_click(allow, card_id))
        self.assertEqual(bridge.binding_for("oc_new").path, self.root / "calibration-r2s")
        self.assertEqual(card_title(lark.updated(card_id)[-1]), "✅ 已开通")
        self.assertEqual(card_title(lark.posted_to("oc_new")[0][1]), "👋 本群已接入")

        bridge.handle_event(message("om_q2", "在吗", chat_id="oc_new", sender_id=MEMBER))
        self.assertEqual(runners["codex"].requests[-1].access, "readonly")

        # A late second click (another owner, a stale card) only shows the outcome.
        bridge.handle_card_action(join_click(ignore, card_id, event_id="ev_late"))
        self.assertEqual(card_title(lark.updated(card_id)[-1]), "✅ 已开通")
        self.assertEqual(bridge.binding_for("oc_new").path, self.root / "calibration-r2s")

    def test_after_ignore_members_get_no_answer_but_an_owner_can_still_bind(self) -> None:
        bridge, runners, lark = self.make()
        card, card_id = self.ask(bridge, lark)
        bridge.handle_card_action(join_click(buttons(card)[1], card_id))
        self.assertEqual(card_title(lark.updated(card_id)[-1]), "已忽略")
        replies = len(lark.replies)
        bridge.handle_event(message("om_q", "在吗", chat_id="oc_new", sender_id=MEMBER))
        self.assertEqual((len(lark.replies), len(lark.posted), runners["codex"].requests), (replies, 1, []))
        bridge.handle_event(message("om_o", "开工", chat_id="oc_new"))
        self.assertEqual(runners["codex"].requests[-1].folder, self.root / "calibration-r2s")

    def test_without_buttons_owners_get_a_text_that_says_how_to_bind(self) -> None:
        bridge, _, lark = self.make(buttons_on=False)
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, operator=MEMBER))
        self.assertEqual(lark.posted, [])
        owner_text = [text for chat, text, _ in lark.sent if chat == OWNER]
        self.assertEqual(len(owner_text), 1)
        self.assertIn("在那个群里 @我", owner_text[0])

    def test_a_member_at_asks_the_owners_when_the_added_event_was_missed(self) -> None:
        bridge, _, lark = self.make()
        bridge.handle_event(message("om_q", "在吗", chat_id="oc_new", sender_id=MEMBER))
        self.assertEqual([(item[0], card_title(item[1])) for item in lark.posted], [(OWNER, "🔔 新群等你确认")])
        self.assertIn("已请主人确认", lark.replies[-1][1])


class LeavingAndOwnerButtonsTests(GroupTestCase):
    def test_removing_the_bot_unbinds_and_adding_it_again_reuses_the_folder(self) -> None:
        bridge, _, lark = self.make()
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED))
        folder = bridge.binding_for("oc_new").path
        (folder / "notes.md").write_text("keep me")
        _, card, _, card_id = lark.posted[0]
        bridge.handle_card_action(join_click(buttons(card)[0], card_id, chat_id="oc_new"))  # 仅主人可用
        bridge.handle_group_event(BOT_REMOVED, bot_event(BOT_REMOVED, event_id="ev_rm", operator=MEMBER))
        self.assertIsNone(bridge.binding_for("oc_new"))
        self.assertEqual([item["chat_id"] for item in self.folders()], ["oc_chat"])
        self.assertEqual((folder / "notes.md").read_text(), "keep me")
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, name="改了名字", event_id="ev_back"))
        self.assertEqual(bridge.binding_for("oc_new").path, folder)
        self.assertEqual(self.folders()[-1]["allowed_senders"], [OWNER])  # its options come back too
        self.assertIn("只有主人可以 @我", text_of(lark.posted[-1][1]))

    def test_removing_the_bot_while_owners_are_asked_closes_their_cards(self) -> None:
        bridge, _, lark = self.make()
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, operator=MEMBER))
        card_id = lark.posted[0][3]
        bridge.handle_group_event(BOT_REMOVED, bot_event(BOT_REMOVED, event_id="ev_rm", operator=MEMBER))
        self.assertEqual(card_title(lark.updated(card_id)[-1]), "机器人已被移出群")
        bridge.handle_card_action(join_click(buttons(lark.posted[0][1])[0], card_id))
        self.assertIsNone(bridge.binding_for("oc_new"))
        # Added again by a member later: the owners are asked again.
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED, operator=MEMBER, event_id="ev_again"))
        self.assertEqual([card_title(item[1]) for item in lark.posted_to(OWNER)], ["🔔 新群等你确认"] * 2)

    def test_owners_switch_who_may_ask_and_unbind_from_the_group_card(self) -> None:
        bridge, runners, lark = self.make()
        bridge.handle_group_event(BOT_ADDED, bot_event(BOT_ADDED))
        _, card, _, card_id = lark.posted[0]
        solo, unbind = buttons(card)
        self.assertEqual((solo["r"], unbind["r"]), ("solo", "unbind"))
        bridge.handle_card_action(join_click(solo, card_id, chat_id="oc_new", operator=MEMBER))
        self.assertNotIn("allowed_senders", self.folders()[-1])  # members' clicks do nothing

        bridge.handle_card_action(join_click(solo, card_id, chat_id="oc_new"))
        self.assertEqual(self.folders()[-1]["allowed_senders"], [OWNER])
        self.assertFalse(bridge.accepts(message("om_q", "在吗", chat_id="oc_new", sender_id=MEMBER)))
        updated = lark.updated(card_id)[-1]
        self.assertIn("只有主人可以 @我", text_of(updated))
        reopen = buttons(updated)[0]
        self.assertEqual(reopen["r"], "open")
        bridge.handle_card_action(join_click(reopen, card_id, chat_id="oc_new", event_id="ev_open"))
        self.assertNotIn("allowed_senders", self.folders()[-1])
        self.assertTrue(bridge.accepts(message("om_q", "在吗", chat_id="oc_new", sender_id=MEMBER)))

        bridge.handle_card_action(join_click(unbind, card_id, chat_id="oc_new", event_id="ev_unbind"))
        self.assertIsNone(bridge.binding_for("oc_new"))
        self.assertEqual(card_title(lark.updated(card_id)[-1]), "已解除绑定")
        bridge.handle_event(message("om_q3", "在吗", chat_id="oc_new", sender_id=MEMBER))
        self.assertEqual((runners["codex"].requests, len(lark.posted)), ([], 1))  # unbound: members get nothing
        # A second 解除绑定 is answered under the card.
        bridge.handle_card_action(join_click(unbind, card_id, chat_id="oc_new", event_id="ev_unbind2"))
        self.assertIn("已经解除绑定", lark.replies[-1][1])


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.path = self.home / "config.json"

    def load(self, **raw):
        write_config(self.path, {"folders": [{"path": str(self.home), "chat_id": "oc_chat"}], **raw})
        return load_config(self.path, which=lambda name: name, sandbox_probe=lambda: True)

    def test_auto_bind_is_off_unless_configured(self) -> None:
        self.assertIsNone(self.load().auto_bind)
        self.assertIsNone(self.load(auto_bind=False).auto_bind)
        self.assertEqual(self.load(auto_bind=True).auto_bind.root, Path("~/bridge-workspaces").expanduser())
        auto = self.load(auto_bind={"root": str(self.home / "ws"), "folder": {"approvals": False}}).auto_bind
        self.assertEqual(auto, AutoBind(self.home / "ws", (("approvals", False),)))

    def test_auto_bind_options_are_checked_like_a_folder(self) -> None:
        for value, needle in (
            ("yes", "auto_bind 必须是对象"),
            ({"root": ""}, "auto_bind.root"),
            ({"root": str(self.path)}, "不是目录"),
            ({"folder": []}, "auto_bind.folder 必须是对象"),
            ({"folder": {"path": "/tmp"}}, "不能写 path"),
            ({"folder": {"approvals": "maybe"}}, "auto_bind.folder.approvals"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, needle):
                self.load(auto_bind=value)
        raw = {"folders": [], "auto_bind": {"root": "~/ws", "rooot": 1, "folder": {"aprovals": True}}}
        self.assertEqual(unknown_keys(raw), ["auto_bind.rooot", "auto_bind.folder.aprovals"])

    def test_folder_entries_are_added_changed_and_removed_in_place(self) -> None:
        other = self.home / "other"
        other.mkdir()
        write_config(self.path, {"folders": [{"path": str(self.home), "chat_id": "oc_chat"}], "owners": ["ou_x"]})
        append_folder(self.path, other, "oc_other", home=self.home, options={"approvals": False})
        update_folder(self.path, "oc_other", {"allowed_senders": ["ou_x"], "approvals": None})
        raw = json.loads(self.path.read_text())
        self.assertEqual(raw["folders"][1], {"path": "~/other", "chat_id": "oc_other", "allowed_senders": ["ou_x"]})
        self.assertEqual(remove_folder(self.path, "oc_other")["path"], "~/other")
        self.assertIsNone(remove_folder(self.path, "oc_other"))
        self.assertEqual(json.loads(self.path.read_text())["owners"], ["ou_x"])
        with self.assertRaisesRegex(SetupError, "唯一的文件夹"):
            remove_folder(self.path, "oc_chat")
        with self.assertRaisesRegex(SetupError, "没有群"):
            update_folder(self.path, "oc_gone", {"approvals": True})


FAKE_CLI = """#!{python}
import json, sys, time
key = sys.argv[3]
with open({log!r}, "a") as log:
    log.write(key + "\\n")
if key == {added!r}:
    print("[event] ready event_key=" + key, file=sys.stderr, flush=True)
    print(json.dumps({event}), flush=True)
    time.sleep(0.2)
time.sleep(0.05)
"""


class GroupTarget:
    """Bridge stand-in that records group events."""

    def __init__(self) -> None:
        self.runners = {}
        self.events = []
        self.seen = threading.Event()

    def accepts(self, event):
        return False

    def is_control(self, event):
        return False

    def cancel_all(self):
        pass

    def handle_group_event(self, kind, event):
        self.events.append((kind, event, threading.current_thread().name))
        self.seen.set()


class GroupConsumerTests(unittest.TestCase):
    def run_consumers(self, auto_bind):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        log = folder / "starts.log"
        log.touch()
        fake_cli = folder / "lark"
        event = bot_event(BOT_ADDED)
        fake_cli.write_text(FAKE_CLI.format(python=sys.executable, log=str(log), added=BOT_ADDED, event=repr(event)))
        fake_cli.chmod(0o755)
        config = make_config(folder, lark_cli=str(fake_cli), restart_delay_seconds=0.01, auto_bind=auto_bind)
        target = GroupTarget()
        stop = threading.Event()
        worker = threading.Thread(target=consume_events, args=(config, target, stop))
        with self.assertLogs("feishu_bridge.events", logging.INFO):
            worker.start()
            target.seen.wait(3) if auto_bind else threading.Event().wait(0.5)
            stop.set()
            worker.join(15)
        self.assertFalse(worker.is_alive())
        return target, set(log.read_text().split())

    def test_group_consumers_run_only_with_auto_bind(self) -> None:
        target, keys = self.run_consumers(AutoBind(Path("/tmp")))
        self.assertTrue({"im.message.receive_v1", BOT_ADDED, BOT_REMOVED} <= keys)
        kind, event, thread = target.events[0]
        self.assertEqual((kind, event["event"]["chat_id"]), (BOT_ADDED, "oc_new"))
        self.assertTrue(thread.startswith("bridge-control"))
        _, keys = self.run_consumers(None)
        self.assertEqual(keys, {"im.message.receive_v1"})

    def test_dispatcher_ignores_group_events_for_bridges_without_a_handler(self) -> None:
        plain = EventDispatcher(type("Plain", (), {})(), 1)
        self.addCleanup(plain.shutdown)
        plain.submit_group_event(BOT_ADDED, bot_event(BOT_ADDED))  # nothing to call, nothing raised


if __name__ == "__main__":
    unittest.main()
