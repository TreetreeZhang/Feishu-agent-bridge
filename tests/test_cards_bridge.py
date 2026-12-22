"""Card buttons wired into the bridge (允许/拒绝, ⏹, 🔁 重试, 🧰 常用功能) and messages without @ in active topics."""

import json
import tempfile
import threading
import unittest
from pathlib import Path

try:
    from test_bridge import (
        BASE_EVENT,
        NAMED_MENTIONS,
        FakeBroker,
        FakeLark,
        FakeRunner,
        make_bridge,
        make_config,
        make_runners,
        message,
        run_in_thread,
    )
except ModuleNotFoundError:  # run as tests.test_cards_bridge from the repository root
    from tests.test_bridge import (
        BASE_EVENT,
        NAMED_MENTIONS,
        FakeBroker,
        FakeLark,
        FakeRunner,
        make_bridge,
        make_config,
        make_runners,
        message,
        run_in_thread,
    )

from feishu_bridge.bridge.write_requests import MAX_PLAN_CHARS, WRITE_REQUEST_MARK, split_write_request
from feishu_bridge.cards import CardCallbacks, action_value, card_json, parse_card_action
from feishu_bridge.config import FolderBinding
from feishu_bridge.runners.base import AgentCancelled, AgentResult


def card_title(card):
    """The header title; for a headerless result card the outcome its notification preview starts with."""
    if "header" in card:
        return card["header"]["title"]["content"]
    return card["config"]["summary"]["content"].split("：", 1)[0]


class CardLark(FakeLark):
    """FakeLark that can also send and update cards."""

    def __init__(self) -> None:
        super().__init__()
        self.cards = []  # (reply_to, card, key, message_id)
        self.updates = []  # (message_id, card)

    def reply_card(self, message_id, card, idempotency_key):
        card_id = f"om_card{len(self.cards) + 1}"
        self._record(self.cards, (message_id, card, idempotency_key, card_id))
        return card_id

    def update_card(self, message_id, card):
        self._record(self.updates, (message_id, card))

    def wait_for_card(self, title, count=1, timeout=3):
        def match():
            return len(self.find_cards(title)) >= count

        with self.changed:
            if not self.changed.wait_for(match, timeout):
                raise AssertionError(f"no card {title!r}; cards: {[card_title(c[1]) for c in self.cards]}")
        return self.find_cards(title)[-1]

    def find_cards(self, title):
        return [item for item in self.cards if card_title(item[1]) == title]

    def updated(self, card_id):
        return [card for message_id, card in self.updates if message_id == card_id]


class CardBroker(FakeBroker):
    """FakeBroker with the real broker's resolve-by-id and pending_all."""

    def pending_all(self, key):
        with self.lock:
            return [item[0] for item in self.queue.get(key, [])]

    def resolve(self, key, allow, note="", request_id=""):
        with self.lock:
            items = self.queue.get(key)
            if not items:
                return None
            index = next((i for i, item in enumerate(items) if item[0].id == request_id), -1) if request_id else 0
            if index < 0:
                return None
            request, event, box = items.pop(index)
        box.append((allow, note))
        event.set()
        return request


def buttons(node):
    """Callback values of the card's buttons, in display order."""
    if isinstance(node, dict):
        if node.get("tag") == "button":
            return [node["behaviors"][0]["value"]]
        return [value for item in node.values() for value in buttons(item)]
    if isinstance(node, list):
        return [value for item in node for value in buttons(item)]
    return []


def text_of(card):
    return json.dumps(card, ensure_ascii=False)


def click(value, card_id, operator="ou_user", event_id="ev_1", card=None):
    """A parsed click on our button `value` of card `card_id` (lark-cli event shape)."""
    event = {
        "type": "card.action.trigger",
        "event_id": event_id,
        "operator_id": operator,
        "message_id": card_id,
        "chat_id": "oc_chat",
        "token": "c-token",
        "action_tag": "button",
        "action_value": json.dumps(value),
        "form_value": "",
        "card_content": card_json(card) if card else "",
    }
    action = parse_card_action(event)
    assert action is not None, event
    return action


class CardBridgeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def make(self, config=None, runners=None, approvals=None, buttons_on=True):
        bridge, runners, _ = make_bridge(config or make_config(self.folder), runners, approvals)
        lark = CardLark()
        bridge.lark = lark
        bridge.card_callbacks = CardCallbacks()
        if buttons_on:
            bridge.card_callbacks.mark_ready()
        return bridge, runners, lark


class StopAndRetryButtonTests(CardBridgeTestCase):
    def test_status_card_stop_button_stops_the_run_and_offers_retry(self) -> None:
        started = threading.Event()

        def block(request, hooks):
            started.set()
            if request.cancel.wait(3):
                raise AgentCancelled("cancelled")

        runner = FakeRunner("codex", [block])
        config = make_config(self.folder, write_senders=frozenset({"ou_owner"}))
        bridge, _, lark = self.make(config, make_runners(codex=runner))
        worker = run_in_thread(bridge.handle_event, message("om_root", "长任务", sender_id="ou_user"))
        self.assertTrue(started.wait(3))
        reply_to, status, key, status_id = lark.wait_for_card("⏳ 运行中")
        self.assertEqual((reply_to, key), ("om_root", "progress-om_root"))
        stop = action_value("stop", "om_root", "om_root")
        self.assertEqual(buttons(status), [stop])
        self.assertIn("/stop", text_of(status))  # typed fallback stays visible

        # A ⏹ of an older run, and a member who neither owns the bridge nor started the run, change nothing.
        bridge.handle_card_action(click(action_value("stop", "om_root", "om_old"), status_id, event_id="ev_old"))
        bridge.handle_card_action(click(stop, status_id, operator="ou_other", event_id="ev_other"))
        self.assertIn("只有 owner 或任务发起人", lark.replies[-1][1])
        self.assertEqual(lark.replies[-1][0], status_id)  # answered in the topic, under the card
        self.assertFalse(runner.requests[0].cancel.is_set())

        bridge.handle_card_action(click(stop, status_id, event_id="ev_stop"))  # the run's sender
        worker.join(3)
        self.assertFalse(worker.is_alive())
        # The sender is watching: no new message, the status card itself offers 🔁 重试 (no typed hint).
        final = lark.updated(status_id)[-1]
        self.assertEqual(final["header"]["title"]["content"], "⏹ 已停止")
        self.assertEqual(buttons(final), [action_value("retry", "om_root")])
        self.assertIn("已停止。", text_of(final))
        self.assertNotIn("<at id=", text_of(final))
        self.assertEqual(len(lark.cards), 1)
        self.assertFalse([text for text in lark.texts() if "/retry" in text])

    def test_stop_by_someone_else_notifies_the_sender_and_typed_stop_needs_no_reply(self) -> None:
        started = threading.Event()

        def block(request, hooks):
            started.set()
            if request.cancel.wait(3):
                raise AgentCancelled("cancelled")

        runner = FakeRunner("codex", [block])
        config = make_config(self.folder, write_senders=frozenset({"ou_owner"}))
        bridge, _, lark = self.make(config, make_runners(codex=runner))
        worker = run_in_thread(bridge.handle_event, message("om_root", "长任务", sender_id="ou_user"))
        self.assertTrue(started.wait(3))
        _, _, _, status_id = lark.wait_for_card("⏳ 运行中")
        bridge.handle_control(message("om_stop", "/stop", root_id="om_root", sender_id="ou_owner"))
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertFalse([text for text in lark.texts() if "正在停止" in text])  # the status card says it
        self.assertIn(("om_stop", "OK"), [(mid, emoji) for mid, emoji, _ in lark.reactions])
        _, notice, key, _ = lark.wait_for_card("⏹ 已停止")
        self.assertEqual(key, "final-om_root-0")
        self.assertIn("<at id=ou_user></at> 已停止。", text_of(notice))
        self.assertEqual(buttons(notice), [action_value("retry", "om_root")])
        # The status card stays, finished, with the process; the notice above is a new card (it notifies).
        final = lark.updated(status_id)[-1]
        self.assertEqual(final["header"]["title"]["content"], "⏹ 已停止")
        self.assertEqual(buttons(final), [])

    def test_retry_button_reruns_the_request_for_its_sender_only(self) -> None:
        runner = FakeRunner("codex", [RuntimeError("boom")])
        bridge, _, lark = self.make(runners=make_runners(codex=runner))
        bridge.handle_event(message("om_root", "构建项目"))
        _, failed, _, failed_id = lark.wait_for_card("❌ 处理失败")
        retry = action_value("retry", "om_root")
        self.assertEqual(buttons(failed), [retry])
        self.assertIn("处理失败：boom", text_of(failed))

        bridge.handle_card_action(click(retry, failed_id, operator="ou_other", event_id="ev_1", card=failed))
        self.assertIn("只有原请求发送者可以重试", lark.replies[-1][1])
        self.assertEqual(len(runner.requests), 1)
        self.assertEqual(lark.updated(failed_id), [])

        bridge.handle_card_action(click(retry, failed_id, event_id="ev_2", card=failed))
        self.assertEqual(len(runner.requests), 2)
        self.assertIn("构建项目", runner.requests[1].prompt)
        retired = lark.updated(failed_id)[0]
        self.assertEqual(buttons(retired), [])
        self.assertIn("已重试", text_of(retired))
        self.assertIn("处理失败：boom", text_of(retired))  # the card keeps its content
        self.assertEqual(lark.cards[-1][0], failed_id)  # the answer goes to the thread via the card
        self.assertEqual(card_title(lark.cards[-1][1]), "✅ 完成")
        self.assertIsNone(bridge.store.get_pending_request("oc_chat:om_root"))

        bridge.handle_card_action(click(retry, failed_id, event_id="ev_2", card=failed))  # redelivered
        self.assertEqual(len(runner.requests), 2)
        bridge.handle_card_action(click(retry, failed_id, event_id="ev_3"))  # nothing left to retry
        self.assertEqual(len(runner.requests), 2)
        self.assertIn("已重试或已完成", text_of(lark.updated(failed_id)[-1]))

    def test_buttons_off_keeps_markdown_and_typed_hints(self) -> None:
        runner = FakeRunner("codex", [RuntimeError("boom")])
        bridge, _, lark = self.make(runners=make_runners(codex=runner), buttons_on=False)
        bridge.handle_event(message("om_root", "构建项目"))
        self.assertEqual(lark.cards, [])
        self.assertIn("@我 `/retry` 重试", lark.replies[-1][1])

    def test_clicks_from_unbound_chats_or_blocked_users_are_ignored(self) -> None:
        folder = self.folder
        config = make_config(folder, bindings=(FolderBinding(folder, "oc_chat", frozenset({"ou_user"})),))
        bridge, runners, lark = self.make(config)
        bridge.store.save_pending_request("oc_chat:om_root", "构建", "ou_user")
        bridge.handle_card_action(click(action_value("retry", "om_root"), "om_card", operator="ou_blocked"))
        other = click(action_value("retry", "om_root"), "om_card", event_id="ev_x")
        bridge.handle_card_action(other.__class__(**{**other.__dict__, "chat_id": "oc_unbound"}))
        self.assertEqual((lark.replies, lark.updates, runners["codex"].requests), ([], [], []))


class ApprovalButtonTests(CardBridgeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.broker = CardBroker()
        self.decisions = []

    def asking(self, timeout=5):
        def needs_approval(request, hooks):
            self.decisions.append(self.broker.ask(request.approval, "Bash: rm -rf build", timeout=timeout))

        return needs_approval

    def make_claude(self, *script):
        runner = FakeRunner("claude", list(script))
        config = make_config(self.folder, default_profile="claude", approvals=True)
        return self.make(config, make_runners(claude=runner), self.broker)

    def test_allow_and_deny_buttons(self) -> None:
        bridge, _, lark = self.make_claude(self.asking(), self.asking())
        worker = run_in_thread(bridge.handle_event, message("om_root", "清理构建目录"))
        _, ask, key, ask_id = lark.wait_for_card("🔐 需要批准")
        request_id = self.broker.pending("oc_chat:om_root").id
        self.assertRegex(key, rf"^approval-om_root-[0-9a-f]{{8}}-{request_id}$")
        self.assertEqual(
            buttons(ask), [action_value("ok", "om_root", request_id), action_value("no", "om_root", request_id)]
        )
        self.assertIn("Bash: rm -rf build", text_of(ask))
        self.assertIn("<at id=ou_user></at>", text_of(ask))
        self.assertFalse([text for text in lark.texts() if "需要批准" in text])  # no duplicate Markdown

        bridge.handle_card_action(click(buttons(ask)[0], ask_id, operator="ou_other", event_id="ev_1"))
        self.assertIn("只有 owner", lark.replies[-1][1])
        self.assertEqual(self.decisions, [])
        bridge.handle_card_action(click(buttons(ask)[0], ask_id, event_id="ev_2"))
        worker.join(3)
        self.assertEqual(self.decisions, [(True, "")])
        allowed = lark.updated(ask_id)[0]
        self.assertEqual(allowed["header"]["title"]["content"], "✅ 已允许")
        self.assertEqual(buttons(allowed), [])
        self.assertIn("person id='ou_user'", text_of(allowed))
        self.assertFalse([text for text in lark.texts() if "已允许" in text])  # the card is the feedback

        # A second click on the answered card only retires it again; nothing is resolved twice.
        bridge.handle_card_action(click(buttons(ask)[1], ask_id, event_id="ev_3", card=ask))
        self.assertEqual(self.decisions, [(True, "")])
        self.assertIn("请求已结束", text_of(lark.updated(ask_id)[-1]))

        # Typed /no still works and updates the card too.
        worker = run_in_thread(bridge.handle_event, message("om_next", "再清理一次", root_id="om_root"))
        _, _, _, second_id = lark.wait_for_card("🔐 需要批准", count=2)
        bridge.handle_event(message("om_no", "/no 太危险", root_id="om_root"))
        worker.join(3)
        self.assertEqual(self.decisions[-1], (False, "太危险"))
        self.assertIn("🚫 已拒绝：`Bash: rm -rf build`（太危险）", lark.texts())
        denied = lark.updated(second_id)[-1]
        self.assertEqual(denied["header"]["title"]["content"], "🚫 已拒绝")
        self.assertIn("太危险", text_of(denied))

    def test_button_answers_its_own_request(self) -> None:
        results = {}

        def two_requests(request, hooks):
            threads = []
            for count, summary in enumerate(("Bash: one", "Bash: two"), 1):
                ask = lambda summary=summary: results.update({summary: self.broker.ask(request.approval, summary)})  # noqa: E731
                threads.append(threading.Thread(target=ask))
                threads[-1].start()
                lark.wait_for_card("🔐 需要批准", count=count)
            for thread in threads:
                thread.join(3)

        bridge, _, lark = self.make_claude(two_requests)
        worker = run_in_thread(bridge.handle_event, message("om_root", "两个操作"))
        lark.wait_for_card("🔐 需要批准", count=2)
        (_, one, _, one_id), (_, two, _, two_id) = lark.find_cards("🔐 需要批准")
        self.assertIn("Bash: one", text_of(one))
        bridge.handle_card_action(click(buttons(two)[0], two_id, event_id="ev_two"))  # the newer request first
        self.assertEqual(self.broker.pending("oc_chat:om_root").summary, "Bash: one")
        bridge.handle_card_action(click(buttons(one)[1], one_id, event_id="ev_one"))
        worker.join(3)
        self.assertEqual(results, {"Bash: two": (True, ""), "Bash: one": (False, "")})
        self.assertEqual(lark.updated(two_id)[-1]["header"]["title"]["content"], "✅ 已允许")
        self.assertEqual(lark.updated(one_id)[-1]["header"]["title"]["content"], "🚫 已拒绝")

    def test_open_cards_expire_when_the_run_ends(self) -> None:
        bridge, _, lark = self.make_claude(self.asking(timeout=0.05))
        bridge.handle_event(message("om_root", "清理"))
        self.assertEqual(self.decisions, [(False, "timeout")])
        _, _, _, ask_id = lark.find_cards("🔐 需要批准")[0]
        expired = lark.updated(ask_id)[-1]
        self.assertEqual(expired["header"]["title"]["content"], "⌛ 已失效")
        self.assertEqual(buttons(expired), [])

    def test_card_send_failure_falls_back_to_markdown(self) -> None:
        bridge, _, lark = self.make_claude(self.asking())

        def broken(message_id, card, key):
            raise RuntimeError("card rejected")

        lark.reply_card = broken
        worker = run_in_thread(bridge.handle_event, message("om_root", "清理"))
        lark.wait_for_reply("需要批准")
        bridge.handle_event(message("om_ok", "/ok", root_id="om_root"))
        worker.join(3)
        self.assertEqual(self.decisions, [(True, "")])
        self.assertEqual(lark.updates, [])


class WriteRequestTests(CardBridgeTestCase):
    """A member's read-only run asks the owner; 允许 starts the owner's own run in the same session."""

    KEY = "oc_chat:om_root"

    def ask(self, text=f"看过了，要改 USD。\n\n{WRITE_REQUEST_MARK}\n修改 scene.usd 的 *材质*", **options):
        """A member's message whose answer is `text`; returns (bridge, runner, lark)."""

        def answer(request, hooks):
            hooks.on_text(text)
            return AgentResult("thread-1", text)

        runner = FakeRunner("claude", [answer])
        config = make_config(
            self.folder,
            default_profile="claude",
            write_senders=frozenset({"ou_owner"}),
            **options.pop("config", {}),
        )
        bridge, _, lark = self.make(config, make_runners(claude=runner), **options)
        bridge.handle_event(message("om_root", "把材质改成金属", sender_id="ou_user"))
        return bridge, runner, lark

    def test_allow_runs_the_plan_once_as_the_owner(self) -> None:
        bridge, runner, lark = self.ask()
        self.assertEqual(runner.requests[0].access, "readonly")
        self.assertIn(WRITE_REQUEST_MARK, runner.requests[0].prompt)
        reply_to, ask, key, ask_id = lark.wait_for_card("🔐 需要批准")
        self.assertEqual((reply_to, key), ("om_root", "ask-om_root"))
        grant, refuse = action_value("grant", "om_root", "om_root"), action_value("refuse", "om_root", "om_root")
        self.assertEqual(buttons(ask), [grant, refuse])
        for part in ("<at id=ou_owner></at>", "person id='ou_user'", "把材质改成金属", "修改 scene.usd 的 *材质*"):
            self.assertIn(part, text_of(ask))
        others = [text_of(card) for _, card, _, card_id in lark.cards if card_id != ask_id]
        others += [text_of(card) for _, card in lark.updates]
        self.assertTrue([text for text in others if "看过了，要改 USD。" in text])
        self.assertFalse([text for text in others if WRITE_REQUEST_MARK in text or "scene.usd" in text])

        bridge.handle_card_action(click(grant, ask_id, operator="ou_user", event_id="ev_1", card=ask))
        self.assertIn("只有 owner 可以批准", lark.replies[-1][1])
        self.assertEqual((len(runner.requests), lark.updated(ask_id)), (1, []))

        bridge.handle_card_action(click(grant, ask_id, operator="ou_owner", event_id="ev_2", card=ask))
        self.assertEqual(len(runner.requests), 2)
        granted = runner.requests[1]
        self.assertEqual((granted.access, granted.thread_id), ("write", "thread-1"))
        for part in ("只做下面批准的操作", "修改 scene.usd 的 *材质*", "把材质改成金属"):
            self.assertIn(part, granted.prompt)
        self.assertNotIn(WRITE_REQUEST_MARK, granted.prompt)
        closed = lark.updated(ask_id)[0]
        self.assertEqual(buttons(closed), [])
        self.assertIn("✅ 已允许，由 <person id='ou_owner'", text_of(closed))
        self.assertIn("scene.usd", text_of(closed))  # the card keeps what was allowed
        self.assertTrue([text for text in lark.texts() if "🔓 已允许" in text and "ou_user" in text])

        # Redelivered, clicked again, or refused afterwards: nothing runs and the card keeps its answer.
        for value, event_id in ((grant, "ev_2"), (grant, "ev_3"), (refuse, "ev_4")):
            bridge.handle_card_action(click(value, ask_id, operator="ou_owner", event_id=event_id, card=ask))
        self.assertEqual((len(runner.requests), len(lark.updated(ask_id))), (2, 1))

        # The approval covered that one request: the member's next message is read-only again.
        bridge.handle_event(message("om_next", "再改一处", root_id="om_root", sender_id="ou_user"))
        self.assertEqual(runner.requests[2].access, "readonly")

    def test_refuse_tells_the_member_and_runs_nothing(self) -> None:
        bridge, runner, lark = self.ask()
        _, ask, _, ask_id = lark.wait_for_card("🔐 需要批准")
        bridge.handle_card_action(click(buttons(ask)[1], ask_id, operator="ou_owner", event_id="ev_1", card=ask))
        bridge.handle_card_action(click(buttons(ask)[0], ask_id, operator="ou_owner", event_id="ev_2", card=ask))
        self.assertEqual(len(runner.requests), 1)
        self.assertIn("🚫 已拒绝", text_of(lark.updated(ask_id)[-1]))
        self.assertTrue([text for text in lark.texts() if "主人没有同意" in text and "ou_user" in text])

    def test_old_requests_expire(self) -> None:
        bridge, runner, lark = self.ask()
        _, ask, _, ask_id = lark.wait_for_card("🔐 需要批准")
        with bridge.store.db:
            bridge.store.db.execute("UPDATE write_requests SET created_at = created_at - 8 * 86400")
        bridge.handle_card_action(click(buttons(ask)[0], ask_id, operator="ou_owner", card=ask))
        self.assertEqual(len(runner.requests), 1)
        self.assertIn("已过期", text_of(lark.updated(ask_id)[-1]))

    def test_a_failed_start_leaves_the_buttons_working(self) -> None:
        bridge, runner, lark = self.ask()
        _, ask, _, ask_id = lark.wait_for_card("🔐 需要批准")
        reply, lark.reply = lark.reply, lambda *args: (_ for _ in ()).throw(RuntimeError("offline"))
        bridge.handle_card_action(click(buttons(ask)[0], ask_id, operator="ou_owner", event_id="ev_1", card=ask))
        lark.reply = reply
        self.assertEqual((len(runner.requests), lark.updated(ask_id)), (1, []))
        bridge.handle_card_action(click(buttons(ask)[0], ask_id, operator="ou_owner", event_id="ev_2", card=ask))
        self.assertEqual(len(runner.requests), 2)

    def test_waiting_behind_a_running_task_shows_on_the_card(self) -> None:
        bridge, _, lark = self.ask()
        _, ask, _, ask_id = lark.wait_for_card("🔐 需要批准")
        action = click(buttons(ask)[0], ask_id, operator="ou_owner", card=ask)
        self.assertTrue(action.queued)
        bridge.notify_click_queued(action)
        bridge.notify_click_queued(action)
        added = [item for item in lark.reactions if item[0] == ask_id]
        self.assertEqual([item[1] for item in added], ["OneSecond"])
        bridge.handle_card_action(action)
        self.assertEqual(bridge.queued_reactions, {})
        self.assertIn(ask_id, [item[0] for item in lark.removed])

    def test_without_buttons_the_owner_answers_in_words(self) -> None:
        _, _, lark = self.ask(buttons_on=False)
        text = next(text for text in lark.texts() if "🔐" in text)
        self.assertIn('<at user_id="ou_owner"></at>', text)
        self.assertIn("可以改", text)

    def test_only_members_who_cannot_write_ask(self) -> None:
        _, runner, lark = self.ask(text="只是回答")
        self.assertEqual(lark.find_cards("🔐 需要批准"), [])
        writers = (FolderBinding(self.folder, "oc_chat", frozenset(), writers=frozenset({"ou_user"})),)
        blocked = (FolderBinding(self.folder, "oc_chat", frozenset({"ou_user"})),)  # the owner cannot click there
        for bindings in (writers, blocked):
            with tempfile.TemporaryDirectory() as temp:
                config = {"bindings": bindings, "db_path": Path(temp) / "bridge.sqlite3"}
                _, runner, lark = self.ask(config=config)
                self.assertNotIn(WRITE_REQUEST_MARK, runner.requests[0].prompt)
                self.assertEqual(lark.find_cards("🔐 需要批准"), [])

    def test_split_write_request(self) -> None:
        mark = WRITE_REQUEST_MARK
        self.assertEqual(split_write_request(f"好\n\n**{mark}**：改 a.py\n跑测试"), ("好", "改 a.py\n跑测试"))
        self.assertEqual(split_write_request(f"好\n{mark}"), ("好", ""))
        self.assertEqual(split_write_request(f"行内的 {mark} 不算"), (f"行内的 {mark} 不算", ""))
        plan = split_write_request(f"{mark} " + "长" * (MAX_PLAN_CHARS + 1))[1]
        self.assertIn("已省略", plan)
        self.assertEqual(plan.count("长"), MAX_PLAN_CHARS + 1)  # one of them in the note


class NoMentionTests(CardBridgeTestCase):
    def plain(self, message_id, content, **extra):
        """A message without any @ (needs the receive-all-group-messages scope)."""
        event = {**message(message_id, content, **extra)}
        event.pop("mentions")
        return event

    def test_reply_in_active_topic_needs_no_mention(self) -> None:
        bridge, runners, lark = self.make(buttons_on=False)
        self.assertFalse(bridge.accepts(self.plain("om_new", "新话题不@")))  # new topics still need @bot
        self.assertFalse(bridge.accepts(self.plain("om_r0", "还没开始", root_id="om_root")))
        bridge.handle_event(message("om_root", "第一条"))
        follow_up = self.plain("om_r1", "接着改一下", root_id="om_root")
        self.assertTrue(bridge.accepts(follow_up))
        bridge.handle_event(follow_up)
        self.assertEqual(len(runners["codex"].requests), 2)
        self.assertIn("接着改一下", runners["codex"].requests[1].prompt)
        self.assertTrue(bridge.is_control(self.plain("om_r2", "/stop", root_id="om_root")))

    def test_messages_for_other_people_and_bots_are_ignored(self) -> None:
        bridge, _, _ = self.make(buttons_on=False)
        bridge.store.save_pending_request("oc_chat:om_root", "原始请求", "ou_user")  # failed before a session
        self.assertTrue(bridge.accepts(self.plain("om_ok", "再试试", root_id="om_root")))
        others = [
            {**self.plain("om_1", "@张三 看下", root_id="om_root"), "mentions": [{"id": "ou_zhang", "name": "张三"}]},
            self.plain("om_2", "@所有人 下班了", root_id="om_root"),
            self.plain("om_3", "@_all 注意", root_id="om_root"),
            {**self.plain("om_4", "我是机器人", root_id="om_root"), "sender_type": "bot"},
            self.plain("om_5", "别的群", root_id="om_root", chat_id="oc_other"),
        ]
        for event in others:
            with self.subTest(event=event["message_id"]):
                self.assertFalse(bridge.accepts(event))

    def test_allowed_senders_still_apply(self) -> None:
        folder = self.folder
        config = make_config(folder, bindings=(FolderBinding(folder, "oc_chat", frozenset({"ou_user"})),))
        bridge, _, _ = self.make(config, buttons_on=False)
        bridge.store.save_pending_request("oc_chat:om_root", "原始请求", "ou_user")
        self.assertTrue(bridge.accepts(self.plain("om_1", "继续", root_id="om_root")))
        self.assertFalse(bridge.accepts(self.plain("om_2", "继续", root_id="om_root", sender_id="ou_stranger")))

    def test_unmentioned_chatter_is_not_logged_at_info(self) -> None:
        bridge, _, _ = self.make(buttons_on=False)
        with self.assertNoLogs("feishu_bridge.bridge.routing", "INFO"):
            bridge.accepts(self.plain("om_1", "闲聊", chat_id="oc_unbound"))
            bridge.accepts(self.plain("om_2", "闲聊", root_id="om_root"))
        with self.assertLogs("feishu_bridge.bridge.routing", "INFO"):
            bridge.accepts({**BASE_EVENT, "message_id": "om_3", "content": "x", "chat_id": "oc_unbound"})


if __name__ == "__main__":
    unittest.main()


class MenuTests(CardBridgeTestCase):
    """🧰 常用功能: /menu, /help and a bare @ send it; its buttons answer like the text commands, again and again."""

    @staticmethod
    def help_panel(card):
        return next(item for item in card["body"]["elements"] if item.get("element_id") == "fb_menu_help")

    def open_menu(self, lark, bridge, message_id="om_menu", **extra):
        bridge.handle_event(message(message_id, "/menu", **extra))
        return lark.find_cards("🧰 常用功能")[-1]

    @staticmethod
    def anchor(lark, key):
        """The reply sent with idempotency key `key`, with the message id FakeLark gave it."""
        index = next(i for i, (_, _, item) in enumerate(lark.replies) if item == key)
        reply_to, text, _ = lark.replies[index]
        return reply_to, text, f"reply-{index + 1}"

    def test_menu_help_and_bare_mention_send_the_card(self) -> None:
        bridge, runners, lark = self.make()
        reply_to, menu, key, _ = self.open_menu(lark, bridge)
        self.assertEqual((reply_to, key), ("om_menu", "command-om_menu-0"))
        self.assertEqual(buttons(menu)[0], action_value("menu", "om_menu", "status"))
        self.assertIn(action_value("menu", "om_menu", "use:claude"), buttons(menu))
        self.assertFalse(self.help_panel(menu)["expanded"])
        self.assertEqual((lark.replies, lark.reactions), ([], []))
        self.assertEqual(bridge.store.message_status("om_menu"), "completed")
        # /help unfolds the command list; a bare @ and /菜单 show it folded. Each card acts on its own topic.
        bridge.handle_event(message("om_help", "/help", root_id="om_topic"))
        self.assertTrue(self.help_panel(lark.cards[-1][1])["expanded"])
        self.assertEqual(buttons(lark.cards[-1][1])[0], action_value("menu", "om_topic", "status"))
        bridge.handle_event(message("om_bare", "@Feishu CLI", mentions=NAMED_MENTIONS))
        self.assertFalse(self.help_panel(lark.cards[-1][1])["expanded"])
        bridge.handle_event(message("om_zh", "/菜单"))
        self.assertEqual(len(lark.find_cards("🧰 常用功能")), 4)
        self.assertEqual(lark.replies, [])
        self.assertFalse(runners["codex"].requests)

    def test_without_buttons_menu_is_the_command_list(self) -> None:
        bridge, _, lark = self.make(buttons_on=False)
        bridge.handle_event(message("om_menu", "/menu"))
        self.assertEqual(lark.cards, [])
        self.assertIn("`/status`", lark.replies[-1][1])
        self.assertIn("`/menu`", lark.replies[-1][1])

    def test_status_and_stop_answer_under_the_menu_every_time(self) -> None:
        bridge, runners, lark = self.make()
        _, _, _, menu_id = self.open_menu(lark, bridge, "om_root")
        status = action_value("menu", "om_root", "status")
        bridge.handle_card_action(click(status, menu_id, event_id="ev_1"))
        bridge.handle_card_action(click(status, menu_id, event_id="ev_2"))
        bridge.handle_card_action(click(status, menu_id, event_id="ev_2"))  # redelivered
        answers = [(reply_to, key) for reply_to, text, key in lark.replies if "任务：空闲" in text]
        self.assertEqual(answers, [(menu_id, "menu-ev_1-0"), (menu_id, "menu-ev_2-0")])
        bridge.handle_card_action(click(action_value("menu", "om_root", "stop"), menu_id, event_id="ev_3"))
        self.assertEqual(lark.replies[-1], (menu_id, "当前没有运行中的任务。", "menu-ev_3-0"))
        self.assertEqual(lark.updates, [])  # the menu card itself stays as it is
        self.assertFalse(runners["codex"].requests)

    def test_stop_button_stops_the_topic_run(self) -> None:
        started = threading.Event()

        def block(request, hooks):
            started.set()
            if request.cancel.wait(3):
                raise AgentCancelled("cancelled")

        runner = FakeRunner("codex", [block])
        config = make_config(self.folder, write_senders=frozenset({"ou_owner"}))
        bridge, _, lark = self.make(config, make_runners(codex=runner))
        worker = run_in_thread(bridge.handle_event, message("om_root", "长任务"))
        self.assertTrue(started.wait(3))
        _, _, _, status_id = lark.wait_for_card("⏳ 运行中")
        _, _, _, menu_id = self.open_menu(lark, bridge, root_id="om_root")
        stop = action_value("menu", "om_root", "stop")
        bridge.handle_card_action(click(stop, menu_id, operator="ou_other", event_id="ev_other"))
        self.assertEqual(lark.replies[-1][1:], ("只有 owner 或任务发起人可以 `/stop`", "menu-error-ev_other"))
        self.assertFalse(runner.requests[0].cancel.is_set())
        bridge.handle_card_action(click(stop, menu_id, event_id="ev_stop"))  # the run's sender
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(runner.requests[0].cancel.is_set())
        self.assertEqual(lark.updated(status_id)[-1]["header"]["title"]["content"], "⏹ 已停止")
        self.assertFalse([key for _, _, key in lark.replies if key.startswith("menu-ev_stop")])  # the card says it

    def test_owner_buttons_check_the_clicker(self) -> None:
        config = make_config(self.folder, write_senders=frozenset({"ou_owner"}))
        bridge, _, lark = self.make(config)
        _, _, _, menu_id = self.open_menu(lark, bridge, "om_root", sender_id="ou_owner")
        bridge.handle_card_action(click(action_value("menu", "om_root", "projects"), menu_id, "ou_other", "ev_1"))
        bridge.handle_card_action(click(action_value("menu", "om_root", "sessions"), menu_id, "ou_other", "ev_2"))
        # Each refusal has a key of its own, so the second one is not swallowed as a repeat of the first.
        self.assertEqual(
            [(reply_to, key) for reply_to, _, key in lark.replies],
            [(menu_id, "menu-error-ev_1"), (menu_id, "menu-error-ev_2")],
        )
        self.assertIn("只有主人", lark.replies[0][1])
        self.assertEqual(bridge.store.message_status("card:ev_1"), "failed")
        bridge.handle_card_action(click(action_value("menu", "om_root", "projects"), menu_id, "ou_owner", "ev_3"))
        self.assertIn("已接入 1 个项目", lark.replies[-1][1])

    def test_retry_runs_from_a_reply_of_its_own_each_time(self) -> None:
        runner = FakeRunner("codex", [RuntimeError("boom"), RuntimeError("boom again")])
        bridge, _, lark = self.make(runners=make_runners(codex=runner))
        bridge.handle_event(message("om_root", "构建项目"))
        lark.wait_for_card("❌ 处理失败")
        _, _, _, menu_id = self.open_menu(lark, bridge, root_id="om_root")
        retry = action_value("menu", "om_root", "retry")

        bridge.handle_card_action(click(retry, menu_id, operator="ou_other", event_id="ev_x"))
        self.assertEqual(lark.replies[-1][1:], ("只有原请求发送者可以重试；其他用户请重新发送请求", "menu-error-ev_x"))
        self.assertEqual(len(runner.requests), 1)

        bridge.handle_card_action(click(retry, menu_id, event_id="ev_1"))
        reply_to, text, first = self.anchor(lark, "menu-ev_1")
        self.assertEqual((reply_to, text), (menu_id, "🔁 重试上一条请求"))
        self.assertIn("构建项目", runner.requests[1].prompt)
        # The run's status card and result hang off that reply, so the next click gets fresh messages.
        self.assertIn((first, f"progress-{first}"), [(item[0], item[2]) for item in lark.cards])
        bridge.handle_card_action(click(retry, menu_id, event_id="ev_1"))  # redelivered
        self.assertEqual(len(runner.requests), 2)

        bridge.handle_card_action(click(retry, menu_id, event_id="ev_2"))
        _, _, second = self.anchor(lark, "menu-ev_2")
        self.assertNotEqual(first, second)
        self.assertEqual(len(runner.requests), 3)
        self.assertEqual(lark.cards[-1][0], second)
        self.assertEqual(card_title(lark.cards[-1][1]), "✅ 完成")
        self.assertIsNone(bridge.store.get_pending_request("oc_chat:om_root"))
        self.assertEqual(lark.updated(menu_id), [])

        bridge.handle_card_action(click(retry, menu_id, event_id="ev_3"))  # nothing left to retry
        self.assertEqual(lark.replies[-1][1:], ("当前话题没有可重试的请求", "menu-error-ev_3"))
        self.assertEqual(len(runner.requests), 3)

    def test_switch_buttons(self) -> None:
        config = make_config(self.folder, write_senders=frozenset({"ou_owner"}))
        bridge, runners, lark = self.make(config)
        _, _, _, menu_id = self.open_menu(lark, bridge, "om_root", sender_id="ou_owner")
        use_claude = action_value("menu", "om_root", "use:claude")
        bridge.handle_card_action(click(use_claude, menu_id, operator="ou_other", event_id="ev_x"))
        self.assertEqual(lark.replies[-1][1:], ("只有 owner 可以切换 profile", "menu-error-ev_x"))

        # Before the session starts a switch is just saved: one reply, no run.
        bridge.handle_card_action(click(use_claude, menu_id, operator="ou_owner", event_id="ev_1"))
        self.assertEqual(lark.replies[-1][0::2], (menu_id, "menu-ev_1-0"))
        self.assertIn("已切换到 claude", lark.replies[-1][1])
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").profile, "claude")
        bridge.handle_event(message("om_go", "开始", root_id="om_root", sender_id="ou_owner"))
        self.assertEqual(len(runners["claude"].requests), 1)

        # Once it has started, the current profile is refused up front; another one is a handover run.
        bridge.handle_card_action(click(use_claude, menu_id, operator="ou_owner", event_id="ev_2"))
        self.assertEqual(lark.replies[-1][1:], ("当前话题已经使用 profile：claude", "menu-error-ev_2"))
        use_codex = action_value("menu", "om_root", "use:codex")
        bridge.handle_card_action(click(use_codex, menu_id, operator="ou_owner", event_id="ev_3"))
        reply_to, text, anchor = self.anchor(lark, "menu-ev_3")
        self.assertEqual((reply_to, text), (menu_id, "🔀 切换到 codex"))
        self.assertEqual(len(runners["claude"].requests), 2)  # the handover summary
        self.assertEqual(len(runners["codex"].requests), 1)
        self.assertIn((anchor, f"progress-{anchor}"), [(item[0], item[2]) for item in lark.cards])
        session = bridge.store.get_session("oc_chat:om_root")
        self.assertEqual((session.profile, session.agent), ("codex", "codex"))
