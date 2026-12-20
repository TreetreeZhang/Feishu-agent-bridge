"""Interactive cards: payloads, the card.action.trigger parser, card Markdown and the card builders."""

import json
import re
import unittest

from feishu_bridge.cards import (
    ACTIONS_ELEMENT_ID,
    MENU_MAX_PROFILES,
    NOTE_ELEMENT_ID,
    RESUME_ELEMENT_ID,
    CardAction,
    CardCallbacks,
    action_value,
    answer_card,
    approval_card,
    approval_result_card,
    card_json,
    card_markdown,
    card_mention,
    card_person,
    escape_card_text,
    menu_card,
    menu_command,
    parse_card_action,
    result_card,
    status_card,
    without_buttons,
)


def click(value, **overrides):
    """A card.action.trigger event as `lark-cli event consume` prints it (action_value is a JSON string)."""
    event = {
        "type": "card.action.trigger",
        "event_id": "ev_1",
        "timestamp": "1764000000000",
        "operator_id": "ou_owner",
        "message_id": "om_card",
        "chat_id": "oc_chat",
        "host": "im_message",
        "token": "c-token",
        "action_tag": "button",
        "action_value": json.dumps(value) if isinstance(value, dict) else value,
        "action_name": "",
        "form_value": "",
        "card_content": "",
    }
    event.update(overrides)
    return event


def walk(node):
    """Every dict inside a card."""
    if isinstance(node, dict):
        yield node
        for item in node.values():
            yield from walk(item)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


def buttons(card):
    return [item for item in walk(card) if item.get("tag") == "button"]


def markdown(card):
    return "\n".join(item["content"] for item in walk(card) if item.get("tag") == "markdown")


class PayloadTests(unittest.TestCase):
    def test_action_value_is_small_and_versioned(self):
        value = action_value("ok", "om_root", "a3")
        self.assertEqual(value, {"fb": 1, "a": "ok", "t": "om_root", "r": "a3"})
        self.assertEqual(action_value("stop", "om_root"), {"fb": 1, "a": "stop", "t": "om_root"})
        self.assertLess(len(json.dumps(value)), 80)
        with self.assertRaises(ValueError):
            action_value("rm", "om_root")

    def test_parse_button_click(self):
        action = parse_card_action(click(action_value("ok", "om_root", "a3")))
        self.assertEqual(action, CardAction("ok", "oc_chat", "om_root", "a3", "ou_owner", "om_card", "ev_1", "c-token"))
        self.assertEqual(action.key, "oc_chat:om_root")
        self.assertEqual(action.command, "/ok")
        self.assertFalse(action.queued)
        retry = parse_card_action(click(action_value("retry", "om_root")))
        self.assertTrue(retry.queued)
        self.assertEqual((retry.ref, retry.command), ("", "/retry"))

    def test_menu_clicks_stand_for_their_commands(self):
        status = parse_card_action(click(action_value("menu", "om_root", "status")))
        self.assertEqual((status.name, status.ref, status.command, status.queued), ("menu", "status", "/status", False))
        others = (("stop", "/stop"), ("projects", "/projects"), ("sessions", "/sessions"), ("cost", "/cost"))
        for ref, command in others:
            action = parse_card_action(click(action_value("menu", "om_root", ref)))
            self.assertEqual((action.command, action.queued), (command, False))
        # 重试 and 🔀 may run an agent, so they wait in the topic's queue like messages.
        retry = parse_card_action(click(action_value("menu", "om_root", "retry")))
        self.assertEqual((retry.command, retry.queued), ("/retry", True))
        use = parse_card_action(click(action_value("menu", "om_root", "use:cursor-fast")))
        self.assertEqual((use.command, use.queued), ("/use cursor-fast", True))
        for ref in ("", "use:", "help", "ok", "new", "follow"):
            with self.subTest(ref=ref):
                self.assertEqual(menu_command(ref), "")
                self.assertIsNone(parse_card_action(click({"fb": 1, "a": "menu", "t": "om_root", "r": ref})))

    def test_value_may_arrive_as_object(self):
        action = parse_card_action(click({"fb": 1, "a": "no", "t": "om_root"}))
        self.assertEqual(action.name, "no")

    def test_card_content_is_carried(self):
        content = '{"schema":"2.0","body":{"elements":[]}}'
        self.assertEqual(
            parse_card_action(click(action_value("retry", "om_root"), card_content=content)).card_content, content
        )
        as_object = parse_card_action(click(action_value("retry", "om_root"), card_content={"schema": "2.0"}))
        self.assertEqual(json.loads(as_object.card_content), {"schema": "2.0"})
        self.assertEqual(parse_card_action(click(action_value("retry", "om_root"), card_content=None)).card_content, "")

    def test_raw_callback_envelope_is_accepted(self):
        raw = {
            "schema": "2.0",
            "header": {"event_id": "ev_9", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_owner"},
                "token": "c-1",
                "action": {"tag": "button", "value": action_value("stop", "om_root")},
                "context": {"open_message_id": "om_card", "open_chat_id": "oc_chat"},
            },
        }
        action = parse_card_action(raw)
        self.assertEqual((action.name, action.key, action.event_id), ("stop", "oc_chat:om_root", "ev_9"))

    def test_foreign_or_malformed_clicks_are_ignored(self):
        good = action_value("ok", "om_root", "a3")
        cases = [
            click({"action": "ok"}),  # another app's value
            click({**good, "fb": 2}),  # unknown payload version
            click({**good, "a": "rm"}),
            click({**good, "t": ""}),
            click({**good, "t": "om root;x"}),
            click({**good, "r": 5}),
            click({**good, "r": "a" * 65}),
            click("not json"),
            click('["fb"]'),
            click(good, action_tag="select_static"),
            click(good, form_value='{"x": 1}'),
            click(good, type="im.message.receive_v1"),
            click(good, operator_id=""),
            click(good, operator_id="cli_bot"),
            click(good, chat_id="oc_a b"),
            click(good, message_id=""),
            click(good, event_id=""),
        ]
        for event in cases:
            with self.subTest(event=event):
                self.assertIsNone(parse_card_action(event))

    def test_callbacks_state(self):
        state = CardCallbacks()
        self.assertFalse(state.available)
        state.mark_ready()
        self.assertTrue(state.available)
        state.mark_unavailable("callback not subscribed")
        self.assertFalse(state.available)
        self.assertEqual(state.detail, "callback not subscribed")


class MenuCardTests(unittest.TestCase):
    COMMANDS = "**命令**（先 @我）\n\n- `/status` 话题状态\n- `/use <profile>` 切换 agent"

    @staticmethod
    def panel(card):
        return next(item for item in walk(card) if item.get("tag") == "collapsible_panel")

    def test_buttons_stand_for_commands_of_the_topic(self):
        card = menu_card("om_root", ["claude", "codex", "a b", "名字"], self.COMMANDS)
        self.assertEqual(card["header"]["title"]["content"], "🧰 常用功能")
        values = [item["behaviors"][0]["value"] for item in buttons(card)]
        refs = [value["r"] for value in values]
        # Profile names that cannot ride in a button value get no 🔀 button.
        self.assertEqual(refs, ["status", "stop", "retry", "use:claude", "use:codex", "projects", "sessions", "cost"])
        self.assertEqual(values, [action_value("menu", "om_root", ref) for ref in refs])
        self.assertEqual(
            [menu_command(ref) for ref in refs],
            ["/status", "/stop", "/retry", "/use claude", "/use codex", "/projects", "/sessions", "/cost"],
        )
        # Feishu rejects a card whose element ids repeat or break the format.
        ids = [item["element_id"] for item in walk(card) if "element_id" in item]
        self.assertEqual(len(ids), len(set(ids)))
        for element_id in ids:
            self.assertRegex(element_id, re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,19}$"))
        self.assertIn("/use <profile>", markdown(card))  # the full command list, folded
        self.assertFalse(self.panel(card)["expanded"])
        self.assertTrue(self.panel(menu_card("om_root", ["codex"], self.COMMANDS, expanded=True))["expanded"])
        self.assertLess(len(card_json(card).encode()), 30_000)

    def test_switch_row_needs_two_profiles_and_is_capped(self):
        single = menu_card("om_root", ["codex"], self.COMMANDS)
        self.assertFalse([item for item in buttons(single) if item["behaviors"][0]["value"]["r"].startswith("use:")])
        self.assertNotIn("切换 agent（主人）", markdown(single))
        many = menu_card("om_root", [f"p{index}" for index in range(10)], self.COMMANDS)
        switches = [item for item in buttons(many) if item["behaviors"][0]["value"]["r"].startswith("use:")]
        self.assertEqual(len(switches), MENU_MAX_PROFILES)


class CardMarkdownTests(unittest.TestCase):
    def test_mention_and_person(self):
        self.assertEqual(card_mention("ou_abc"), "<at id=ou_abc></at>")
        self.assertEqual(card_mention('ou_a"><b'), "<at id=ou_ab></at>")
        self.assertEqual(card_mention(""), "")
        self.assertIn("person id='ou_abc'", card_person("ou_abc"))
        self.assertEqual(card_person(""), "")

    def test_escape_card_text_uses_html_entities(self):
        self.assertEqual(escape_card_text("rm -rf *.o <at id=all>"), "rm &#45;rf &#42;.o &#60;at id=all&#62;")
        self.assertEqual(escape_card_text("a\n  b"), "a b")
        self.assertNotIn("<", escape_card_text("<x>&#60;"))

    def test_card_markdown_converts_backslash_escapes_outside_code(self):
        text = r"处理失败：rm \*.o \<x\> `a\*b` done"
        self.assertEqual(card_markdown(text), r"处理失败：rm &#42;.o &#60;x&#62; `a\*b` done")
        fenced = "```\nx = \\*y\n```\n\\# not a heading"
        self.assertEqual(card_markdown(fenced), "```\nx = \\*y\n```\n&#35; not a heading")

    def test_card_markdown_neutralizes_mentions_and_images(self):
        out = card_markdown('hi <at id=all></at> <at user_id="ou_x"></at> ![s](img_v3_x) ![u](https://x/a.png)')
        self.assertNotRegex(out, r"(?i)<at\b")
        self.assertIn("[s](img_v3_x)", out)
        self.assertIn("[u](https://x/a.png)", out)
        self.assertNotIn("![", out)


class BuilderTests(unittest.TestCase):
    def assert_card(self, card):
        self.assertEqual(card["schema"], "2.0")
        self.assertIs(card["config"]["update_multi"], True)  # required for PATCH updates
        self.assertIsInstance(card["config"]["enable_forward"], bool)
        self.assertNotIn("enable_forward_interaction", card["config"])  # forwarded copies' buttons stay dead
        self.assertLess(len(card_json(card).encode()), 30 * 1024)
        for item in walk(card):
            if "element_id" in item:
                self.assertRegex(item["element_id"], r"^[A-Za-z][A-Za-z0-9_]{0,19}$")
        json.loads(card_json(card))

    def test_approval_card(self):
        card = approval_card(
            "Bash: rm -rf *.o", root_id="om_root", request_id="a3", requester="ou_owner", timeout="10 分钟"
        )
        self.assert_card(card)
        self.assertEqual(card["header"]["template"], "orange")
        values = [item["behaviors"][0]["value"] for item in buttons(card)]
        self.assertEqual(values, [action_value("ok", "om_root", "a3"), action_value("no", "om_root", "a3")])
        self.assertEqual([item["text"]["content"] for item in buttons(card)], ["允许", "拒绝"])
        # The summary is plain text: no Markdown interpretation, no escaping needed.
        plain = [item for item in walk(card) if item.get("tag") == "plain_text"]
        self.assertIn("Bash: rm -rf *.o", [item["content"] for item in plain])
        self.assertIn("<at id=ou_owner></at>", markdown(card))
        self.assertIn("/ok", markdown(card))
        self.assertIn("10 分钟", markdown(card))
        for button in buttons(card):
            self.assertEqual(button["behaviors"][0]["type"], "callback")

    def test_approval_result_card_has_no_buttons(self):
        card = approval_result_card("Bash: rm", "denied", operator="ou_owner", note="too *risky*")
        self.assert_card(card)
        self.assertEqual(card["header"]["title"]["content"], "🚫 已拒绝")
        self.assertFalse(buttons(card))
        self.assertIn("person id='ou_owner'", markdown(card))
        self.assertIn("too &#42;risky&#42;", markdown(card))
        self.assertNotIn("<at", markdown(card))  # a decision does not notify anyone again
        for outcome in ("allowed", "expired"):
            self.assert_card(approval_result_card("x", outcome))

    def test_cards_sent_while_still_changing_cannot_be_forwarded(self):
        """Recipients of an unforwardable card see 不支持查看; Feishu decides on sending, a PATCH cannot change it."""
        stop = action_value("stop", "om_root", "om_src")
        unforwardable = {
            "running": status_card("⏳ 运行中", "1m", "- `Bash: ls`", stop_value=stop),
            "finished status": status_card("✅ 完成", "2m", "", outcome="done", stop_value=stop),  # a PATCH of it
            "approval": approval_card("Bash: rm", root_id="om_root", request_id="a1"),
        }
        forwardable = {
            "answer": answer_card("done", "答案", mention_id="ou_owner"),
            "headless answer": answer_card("done", "答案", header=False),  # below the status card
            "result": result_card("failed", "boom", retry_value=action_value("retry", "om_root")),
            "decided": approval_result_card("Bash: rm", "allowed"),
            "menu": menu_card("om_root", ["claude"], "- `/help`"),
        }
        for name, built in {**unforwardable, **forwardable}.items():
            with self.subTest(card=name):
                self.assertIs(built["config"]["enable_forward"], name in forwardable)

    def test_status_card_stop_button_only_while_running(self):
        stop = action_value("stop", "om_root", "om_src")
        running = status_card("⏳ 运行中", "1m · 3 步 · claude", "- `Bash: ls`", stop_value=stop)
        self.assert_card(running)
        self.assertEqual(running["header"]["subtitle"]["content"], "1m · 3 步 · claude")
        self.assertEqual([item["behaviors"][0]["value"] for item in buttons(running)], [stop])
        self.assertIn("<font color='grey'>也可 @我 /stop</font>", markdown(running))  # usable without clicks
        done = status_card("✅ 完成", "2m", "", outcome="done", stop_value=stop)
        self.assert_card(done)
        self.assertFalse(buttons(done))
        self.assertEqual(done["header"]["template"], "green")
        self.assertEqual(done["body"]["elements"], [])

    def test_result_card_mentions_and_offers_retry(self):
        retry = action_value("retry", "om_root")
        card = result_card("failed", r"处理失败：boom \*", mention_id="ou_owner", retry_value=retry)
        self.assert_card(card)
        self.assertEqual(card["header"]["template"], "red")
        self.assertTrue(markdown(card).startswith("<at id=ou_owner></at> 处理失败：boom &#42;"))
        self.assertEqual([item["behaviors"][0]["value"] for item in buttons(card)], [retry])
        self.assertIn("/retry", markdown(card))
        block = result_card("stopped", "- a\n- b", mention_id="ou_owner")
        self.assertTrue(markdown(block).startswith("<at id=ou_owner></at>\n\n- a"))
        self.assertFalse(buttons(block))

    def test_result_card_neutralizes_agent_mentions(self):
        card = result_card("failed", "error from <at id=all></at>")
        self.assertNotRegex(markdown(card), r"(?i)<at\b")

    def test_without_buttons_drops_actions_and_adds_note(self):
        card = result_card("failed", "boom", retry_value=action_value("retry", "om_root"))
        updated = without_buttons(card_json(card), "🔁 已由 X 重试")
        self.assertFalse(buttons(updated))
        notes = [item for item in walk(updated) if item.get("element_id") == NOTE_ELEMENT_ID]
        self.assertEqual([item["content"] for item in notes], ["<font color='grey'>🔁 已由 X 重试</font>"])
        person = without_buttons(card, f"🔁 {card_person('ou_x')} 已重试")
        self.assertNotIn("<font", markdown(person).split("\n")[-1])  # <font> cannot wrap <person>
        self.assertFalse([item for item in walk(updated) if item.get("element_id") == ACTIONS_ELEMENT_ID])
        self.assertIs(updated["config"]["update_multi"], True)
        self.assertIn("boom", markdown(updated))
        self.assertIsNone(without_buttons(""))
        self.assertIsNone(without_buttons('{"elements": []}'))  # Card 1.0 / not ours
        self.assertIsNone(without_buttons({"schema": "2.0", "body": {"elements": "x"}}))

    def test_answer_card_shows_the_resume_command_above_the_buttons(self):
        retry = action_value("retry", "om_root")
        command = "cd /repo && claude --resume abc-123"
        card = answer_card("failed", "boom", process="- `命令: make`", retry_value=retry, resume=command)
        tags = [item.get("element_id") or item["tag"] for item in card["body"]["elements"]]
        self.assertEqual(tags, ["markdown", "fb_process", RESUME_ELEMENT_ID, ACTIONS_ELEMENT_ID, NOTE_ELEMENT_ID])
        line = card["body"]["elements"][2]
        self.assertEqual(line["text_size"], "notation")
        self.assertEqual(line["content"], f"<font color='grey'>本地继续：</font>`{command}`")
        # A 重试 click drops the buttons but keeps the command.
        clicked = without_buttons(card_json(card), "🔁 已重试")
        self.assertIn(RESUME_ELEMENT_ID, [item.get("element_id") for item in clicked["body"]["elements"]])
        self.assertNotIn(RESUME_ELEMENT_ID, [item.get("element_id") for item in walk(answer_card("done", "ok"))])
        failed = result_card("failed", "boom", retry_value=retry, resume=command)
        self.assertIn(RESUME_ELEMENT_ID, [item.get("element_id") for item in walk(failed)])


if __name__ == "__main__":
    unittest.main()
