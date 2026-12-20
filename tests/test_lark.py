"""lark-cli plumbing, detection helpers, the live progress message and Markdown splitting."""

import json
import re
import subprocess
import time
import unittest

from feishu_bridge.cards import action_value, card_json
from feishu_bridge.lark import (
    MAX_EDITS_PER_MESSAGE,
    PAUSED_NOTE,
    LarkError,
    ProgressReply,
    SubprocessLark,
    close_open_fence,
    code_span,
    create_topic_chat,
    detect_bot_open_id,
    detect_user_open_id,
    escape_markdown,
    format_duration,
    group_steps,
    mention,
    neutralize_mentions,
    prepare_markdown,
    reply_card_or_text,
    split_text,
    tail_markdown,
)


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


class FakeRun:
    """subprocess.run stand-in: returns queued results and records commands."""

    def __init__(self, *results):
        self.results = list(results)
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        result = self.results.pop(0) if self.results else completed(json.dumps({"ok": True, "data": {}}))
        if isinstance(result, BaseException):
            raise result
        return result


def ok(data):
    return completed(json.dumps({"ok": True, "identity": "bot", "data": data}))


def api_error(code, message="bad"):
    return completed(json.dumps({"ok": False, "error": {"type": "api", "code": code, "message": message}}), 1)


def network_error(message='API call failed: Post "https://accounts.feishu.cn/oauth/v3/token": EOF'):
    """What lark-cli 1.0.92 prints (to stderr, exit 4) when Feishu cannot be reached."""
    error = {"type": "network", "subtype": "transport", "message": message}
    return completed("", 4, json.dumps({"ok": False, "identity": "bot", "error": error}, indent=2))


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeMessenger:
    def __init__(self):
        self.replies = []
        self.edits = []
        self.fail_edits_with = None

    def reply(self, message_id, text, idempotency_key):
        self.replies.append((message_id, text, idempotency_key))
        return f"om_reply{len(self.replies)}"

    def edit(self, message_id, text):
        if self.fail_edits_with is not None:
            raise self.fail_edits_with
        self.edits.append((message_id, text))

    def add_reaction(self, message_id, emoji_type):
        return "r"

    def remove_reaction(self, message_id, reaction_id):
        pass


class FakeCardMessenger(FakeMessenger):
    """A messenger with card support; card failures are switchable like edit failures."""

    def __init__(self):
        super().__init__()
        self.cards = []  # (message_id, card, idempotency_key)
        self.card_updates = []  # (message_id, card)
        self.fail_cards_with = None
        self.fail_updates_with = None

    def reply_card(self, message_id, card, idempotency_key):
        if self.fail_cards_with is not None:
            raise self.fail_cards_with
        self.cards.append((message_id, card, idempotency_key))
        return f"om_card{len(self.cards)}"

    def update_card(self, message_id, card):
        if self.fail_updates_with is not None:
            raise self.fail_updates_with
        self.card_updates.append((message_id, card))


def card_buttons(card):
    found = []
    stack = [card]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("tag") == "button":
                found.append(node["behaviors"][0]["value"])
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


def card_text(card):
    return json.dumps(card, ensure_ascii=False)


class MarkupTests(unittest.TestCase):
    def test_mention_syntax(self):
        self.assertEqual(mention("ou_abc"), '<at user_id="ou_abc"></at>')
        self.assertEqual(mention(""), "")
        self.assertEqual(mention('ou_a"><b'), '<at user_id="ou_ab"></at>')

    def test_neutralize_mentions(self):
        text = 'hi <at user_id="all"></at> and <AT user_id="ou_x">x</AT>; <attr> kept'
        out = neutralize_mentions(text)
        self.assertNotRegex(out, r"(?i)<at\b")
        self.assertNotRegex(out, r"(?i)</at\b")
        self.assertEqual(out.replace("\u200b", ""), text)
        self.assertIn("<attr>", out)

    def test_escape_and_code_span(self):
        self.assertEqual(escape_markdown("rm *.py <x>"), r"rm \*.py \<x\>")
        self.assertEqual(code_span("ls -la"), "`ls -la`")
        self.assertEqual(code_span("echo `date`"), "`` echo `date` ``")

    def test_prepare_markdown_turns_images_into_links_outside_code(self):
        text = "see ![shot](https://x/a.png) and ![k](img_v3_1)\n```\n![raw](https://x)\n```"
        self.assertEqual(
            prepare_markdown(text), "see [shot](https://x/a.png) and ![k](img_v3_1)\n```\n![raw](https://x)\n```"
        )

    def test_format_duration(self):
        self.assertEqual(format_duration(5), "5s")
        self.assertEqual(format_duration(125), "2m05s")
        self.assertEqual(format_duration(3700), "1h01m")


class SubprocessLarkTests(unittest.TestCase):
    def test_reply_sends_markdown_in_thread(self):
        run = FakeRun(ok({"message_id": "om_new"}))
        lark = SubprocessLark("lark-cli", "bot", run=run)
        self.assertEqual(lark.reply("om_src", "## hi\n\n- a", "key-1"), "om_new")
        command = run.commands[0]
        self.assertEqual(command[:3], ["lark-cli", "im", "+messages-reply"])
        self.assertIn("--markdown=## hi\n\n- a", command)
        self.assertIn("--reply-in-thread", command)
        self.assertEqual(command[command.index("--idempotency-key") + 1], "key-1")
        self.assertEqual(command[-4:], ["--as", "bot", "--format", "json"])
        self.assertNotIn("--text", " ".join(command))

    def test_send_posts_markdown_to_chat(self):
        run = FakeRun(ok({"message_id": "om_sent"}))
        self.assertEqual(
            SubprocessLark("lark-cli", "bot", run=run).send("oc_x", "**hi**", "welcome-" + "a" * 60), "om_sent"
        )
        command = run.commands[0]
        self.assertEqual(command[:5], ["lark-cli", "im", "+messages-send", "--chat-id", "oc_x"])
        self.assertIn("--markdown=**hi**", command)
        self.assertLessEqual(len(command[command.index("--idempotency-key") + 1]), 50)

    def test_reply_falls_back_to_plain_text_with_same_key(self):
        run = FakeRun(api_error(230001), ok({"message_id": "om_new"}))
        lark = SubprocessLark("lark-cli", "bot", run=run)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            self.assertEqual(lark.reply("om_src", "**x**", "key-1"), "om_new")
        self.assertIn("--text=**x**", run.commands[1])
        self.assertEqual(run.commands[1][run.commands[1].index("--idempotency-key") + 1], "key-1")

    def test_rate_limited_reply_is_retried_once_as_markdown(self):
        sleeps = []
        run = FakeRun(api_error(230020, "frequency limit"), ok({"message_id": "om_new"}))
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            self.assertEqual(
                SubprocessLark("lark-cli", "bot", run=run, sleep=sleeps.append).reply("om", "x", "k"), "om_new"
            )
        self.assertEqual(run.commands[0], run.commands[1])
        self.assertEqual(sleeps, [1.5])
        run = FakeRun(api_error(230020), api_error(230020))
        with self.assertLogs("feishu_bridge.lark", "WARNING"), self.assertRaises(LarkError) as caught:
            SubprocessLark("lark-cli", "bot", run=run, sleep=sleeps.append).reply("om", "x", "k")
        self.assertEqual(caught.exception.code, 230020)

    def test_long_idempotency_key_is_shortened(self):
        run = FakeRun(ok({"message_id": "om_new"}))
        SubprocessLark("lark-cli", "bot", run=run).reply("om_src", "x", "final-" + "a" * 60)
        key = run.commands[0][run.commands[0].index("--idempotency-key") + 1]
        self.assertLessEqual(len(key), 50)

    def test_edit_sends_markdown(self):
        run = FakeRun(ok({"message_id": "om_x"}))
        SubprocessLark("lark-cli", "bot", run=run).edit("om_x", "**bold**")
        self.assertEqual(run.commands[0][:5], ["lark-cli", "im", "+messages-edit", "--message-id", "om_x"])
        self.assertIn("--markdown=**bold**", run.commands[0])

    def test_errors_carry_feishu_code(self):
        run = FakeRun(api_error(230072, "The message has reached the number of times it can be edited."))
        with self.assertRaises(LarkError) as caught:
            SubprocessLark("lark-cli", "bot", run=run).edit("om_x", "x")
        self.assertEqual(caught.exception.code, 230072)
        run = FakeRun(completed("", 1, "boom 230075"))
        with self.assertRaises(LarkError) as caught:
            SubprocessLark("lark-cli", "bot", run=run).edit("om_x", "x")
        self.assertEqual(caught.exception.code, 230075)

    def test_missing_cli(self):
        run = FakeRun(FileNotFoundError("lark-cli"))
        with self.assertRaisesRegex(LarkError, "找不到 lark-cli"):
            SubprocessLark("lark-cli", "bot", run=run).edit("om_x", "x")

    def test_network_errors_are_retried_with_the_same_arguments(self):
        sleeps = []
        run = FakeRun(network_error(), network_error(), ok({"message_id": "om_new"}))
        lark = SubprocessLark("lark-cli", "bot", run=run, sleep=sleeps.append)
        with self.assertLogs("feishu_bridge.lark", "WARNING") as logs:
            self.assertEqual(lark.reply("om_src", "**x**", "key-1"), "om_new")
        self.assertEqual(len(run.commands), 3)
        self.assertTrue(all(command == run.commands[0] for command in run.commands))  # same Markdown, same key
        self.assertIn("--markdown=**x**", run.commands[0])
        self.assertEqual(sleeps, [2.0, 5.0])
        self.assertIn("attempt 1/4", logs.output[0])

    def test_network_error_is_raised_after_the_last_retry(self):
        sleeps = []
        run = FakeRun(network_error(), network_error(), network_error())
        lark = SubprocessLark("lark-cli", "bot", run=run, sleep=sleeps.append, network_retry_delays=(1, 3))
        with self.assertLogs("feishu_bridge.lark", "WARNING"), self.assertRaises(LarkError) as caught:
            lark.edit("om_x", "x")
        self.assertEqual(caught.exception.kind, "network")
        self.assertEqual(len(run.commands), 3)
        self.assertEqual(sleeps, [1, 3])

    def test_other_errors_are_not_retried(self):
        for result, kind in ((api_error(230072), "api"), (completed("", 1, "boom"), "")):
            sleeps = []
            run = FakeRun(result)
            with self.assertRaises(LarkError) as caught:
                SubprocessLark("lark-cli", "bot", run=run, sleep=sleeps.append).edit("om_x", "x")
            self.assertEqual(caught.exception.kind, kind)
            self.assertEqual((len(run.commands), sleeps), (1, []))


class DetectionTests(unittest.TestCase):
    def test_detect_bot_open_id_from_raw_body(self):
        body = {"bot": {"app_name": "B", "open_id": "ou_bot"}, "code": 0, "msg": "ok"}
        run = FakeRun(completed(json.dumps(body) + "\n"))
        self.assertEqual(detect_bot_open_id("lark-cli", run=run), "ou_bot")
        self.assertEqual(
            run.commands[0], ["lark-cli", "api", "GET", "/open-apis/bot/v3/info", "--as", "bot", "--format", "ndjson"]
        )

    def test_detect_bot_open_id_falls_back_to_json_data(self):
        run = FakeRun(api_error(1), ok({"bot": {"open_id": "ou_bot2"}}))
        self.assertEqual(detect_bot_open_id("lark-cli", run=run), "ou_bot2")

    def test_detect_bot_open_id_failure(self):
        run = FakeRun(ok({}), ok({}))
        with self.assertRaisesRegex(LarkError, "bot_open_id"):
            detect_bot_open_id("lark-cli", run=run)

    def test_detect_user_open_id_from_auth_status(self):
        status = {
            "appId": "cli_x",
            "identities": {"bot": {"status": "ready"}, "user": {"status": "ready", "openId": "ou_me", "userName": "x"}},
        }
        run = FakeRun(completed(json.dumps(status)))
        self.assertEqual(detect_user_open_id("lark-cli", run=run), "ou_me")
        self.assertEqual(run.commands[0], ["lark-cli", "auth", "status"])

    def test_detect_user_open_id_when_not_logged_in(self):
        run = FakeRun(completed(json.dumps({"identities": {"user": {"status": "not_logged_in"}}})))
        with self.assertRaisesRegex(LarkError, "auth login"):
            detect_user_open_id("lark-cli", run=run)

    def test_create_topic_chat(self):
        run = FakeRun(ok({"chat_id": "oc_new", "name": "Agent · repo"}))
        self.assertEqual(create_topic_chat("lark-cli", "Agent · repo", "ou_me", run=run), "oc_new")
        command = run.commands[0]
        self.assertEqual(command[:3], ["lark-cli", "im", "+chat-create"])
        for flag, value in (("--chat-mode", "topic"), ("--type", "private"), ("--as", "bot"), ("--users", "ou_me")):
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertIn("--set-bot-manager", command)
        self.assertEqual(command[command.index("--owner") + 1], "ou_me")
        self.assertNotIn("--dry-run", command)

    def test_create_topic_chat_without_chat_id(self):
        with self.assertRaises(LarkError):
            create_topic_chat("lark-cli", "x", "ou_me", run=FakeRun(ok({})))


class ProgressReplyTests(unittest.TestCase):
    def make(self, **kwargs):
        self.clock = FakeClock()
        self.lark = FakeMessenger()
        # interval=3600: the worker thread never fires during a test; _tick() is driven by hand.
        progress = ProgressReply(self.lark, "om_src", 3600, clock=self.clock, **kwargs)
        self.addCleanup(progress.stop.set)
        return progress

    def advance(self, seconds):
        self.clock.now += seconds

    def test_initial_status_message(self):
        self.make(title="claude · opus")
        message_id, text, key = self.lark.replies[0]
        self.assertEqual((message_id, key), ("om_src", "progress-om_src"))
        self.assertIn("**⏳ 运行中**", text)
        self.assertIn("claude · opus", text)

    def test_edits_wait_for_the_gap_and_render_markdown(self):
        progress = self.make()
        progress.step("Bash: pytest -q")
        progress.text("Looking at the tests")
        self.advance(0.5)
        self.assertFalse(progress._tick())
        self.advance(0.5)
        self.assertTrue(progress._tick())
        text = self.lark.edits[-1][1]
        self.assertIn("1 步", text)
        self.assertIn("- `Bash: pytest -q`", text)
        self.assertTrue(text.endswith("Looking at the tests"))
        self.assertIn("\n\n", text)  # blocks are separate Markdown paragraphs

    def test_unchanged_content_refreshes_elapsed_time_rarely(self):
        progress = self.make()
        progress.step("Read: a.py")
        self.advance(1)
        self.assertTrue(progress._tick())
        self.advance(14)
        self.assertFalse(progress._tick())  # only the clock changed
        self.advance(1)
        self.assertTrue(progress._tick())
        self.assertIn("16s", self.lark.edits[-1][1])

    def test_status_line_is_escaped_quote(self):
        progress = self.make()
        progress.status("等待批准：Bash rm -rf *.o")
        self.advance(1)
        progress._tick()
        self.assertIn(r"> 等待批准：Bash rm -rf \*.o", self.lark.edits[-1][1])
        progress.status("")
        self.advance(5)
        progress._tick()
        self.assertNotIn("等待批准", self.lark.edits[-1][1])

    def test_steps_are_grouped_and_only_the_latest_rows_shown(self):
        progress = self.make()
        for index in range(5):
            progress.step(f"读取: f{index}.py")
        progress.step("命令: pytest -q")
        progress.step("命令: ruff check .")
        self.advance(1)
        progress._tick()
        text = self.lark.edits[-1][1]
        self.assertIn("7 步", text)
        self.assertIn("- `读取 ×5: f0.py, f1.py, f2.py 等 5 个`\n- `命令 ×2: ruff check .`", text)
        self.assertNotIn("省略", text)
        for index in range(12):
            progress.step(f"工具{index}: x")
        self.advance(5)
        progress._tick()
        text = self.lark.edits[-1][1]
        self.assertIn("19 步", text)  # the header keeps the total
        self.assertIn("工具11: x", text)
        self.assertIn("工具4: x", text)
        self.assertNotIn("工具3: x", text)  # 8 rows
        self.assertNotIn("读取", text)

    def test_group_steps(self):
        self.assertEqual(
            group_steps(["读取: a.py", "读取: a.py", "更新待办", "更新待办", "命令: ls", "修改: b.py", "修改: c.py"]),
            ["读取 ×2: a.py", "更新待办 ×2", "命令: ls", "修改 ×2: b.py, c.py"],
        )
        self.assertEqual(group_steps(["命令: a", "命令: " + "x" * 300]), [("命令 ×2: " + "x" * 300)[:160]])

    def test_process_keeps_each_narration_between_steps(self):
        progress = self.make()
        progress.text("one")
        progress.step("命令: a")
        progress.text("two")
        progress.text("three")  # a new message without a step in between
        self.assertEqual(progress.timeline, [("text", "one"), ("step", "命令: a"), ("text", "two"), ("text", "three")])

    def test_live_text_is_a_fence_balanced_tail(self):
        progress = self.make()
        progress.text("intro\n```python\n" + "x = 1\n" * 1000)  # streaming, fence still open
        self.advance(1)
        progress._tick()
        text = self.lark.edits[-1][1]
        self.assertLess(len(text), 2000)
        self.assertIn("```python", text)
        self.assertEqual(len(re.findall(r"^```", text, re.M)) % 2, 0)

    def test_edit_budget_is_respected_and_final_edit_reserved(self):
        progress = self.make()
        for index in range(200):
            progress.step(f"step {index}")
            self.advance(30)
            progress._tick()
        self.assertEqual(len(self.lark.edits), MAX_EDITS_PER_MESSAGE - 1)
        self.assertIn(PAUSED_NOTE, self.lark.edits[-1][1])
        self.assertFalse(progress.live)
        progress.finish("done", summary="$0.10")
        self.assertEqual(len(self.lark.edits), MAX_EDITS_PER_MESSAGE)
        self.assertIn("**✅ 完成**", self.lark.edits[-1][1])

    def test_gaps_grow_with_each_edit(self):
        progress = self.make()
        times = []
        for _ in range(600):
            progress.step("x")
            self.advance(1)
            if progress._tick():
                times.append(self.clock.now - 1000)
        gaps = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
        self.assertEqual(gaps, sorted(gaps))
        self.assertGreaterEqual(gaps[-1], 120)

    def test_server_refusing_edits_stops_live_updates_and_final_edit(self):
        progress = self.make()
        self.lark.fail_edits_with = LarkError("reached the number of times", 230072)
        progress.step("x")
        self.advance(1)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            self.assertFalse(progress._tick())
        self.assertFalse(progress.live)
        self.lark.fail_edits_with = None
        progress.finish("answer")
        self.assertEqual(self.lark.edits, [])
        self.assertEqual(self.lark.replies[-1][1], "answer")

    def test_failed_edits_back_off_without_using_the_budget(self):
        progress = self.make()
        self.lark.fail_edits_with = LarkError("frequency limit", 230020)
        progress.step("x")
        self.advance(1)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            progress._tick()
            self.advance(1)
            self.assertFalse(progress._tick())  # waits 2 s now
            self.advance(1)
            progress._tick()
        self.assertTrue(progress.live)
        self.assertEqual((progress.backoff, progress.edits), (4.0, 0))
        self.lark.fail_edits_with = None
        self.advance(4)
        self.assertTrue(progress._tick())
        self.assertEqual((progress.backoff, progress.edits), (2.0, 1))

    def test_finish_collapses_status_and_sends_new_reply_with_mention(self):
        progress = self.make(title="codex")
        progress.step("Bash: make")
        progress.text("partial")
        self.advance(75)
        progress.finish("All good.", outcome="done", summary="$0.42 · 12 轮", mention=mention("ou_me"))
        final_status = self.lark.edits[-1][1]
        self.assertTrue(final_status.startswith("**✅ 完成** · 1m15s · 1 步 · codex · $0.42 · 12 轮"))
        self.assertIn("- `Bash: make`", final_status)
        self.assertNotIn("partial", final_status)
        self.assertEqual(self.lark.replies[-1], ("om_src", '<at user_id="ou_me"></at> All good.', "final-om_src-0"))

    def test_mention_gets_own_paragraph_before_block_markdown(self):
        progress = self.make()
        progress.finish("# Title\n\nbody", mention=mention("ou_me"))
        self.assertEqual(self.lark.replies[-1][1], '<at user_id="ou_me"></at>\n\n# Title\n\nbody')

    def test_failed_and_stopped_outcomes(self):
        progress = self.make()
        progress.finish("处理失败：boom\n\n@我 /retry 重试", outcome="failed")
        self.assertIn("❌ 失败", self.lark.edits[-1][1])
        progress = self.make()
        progress.finish("", outcome="stopped")
        self.assertIn("⏹ 已停止", self.lark.edits[-1][1])
        self.assertEqual(self.lark.replies[-1][1], "（代理没有返回文本结果）")

    def test_long_answer_is_split_into_numbered_replies(self):
        progress = self.make()
        answer = "\n\n".join(f"paragraph {index} " + "word " * 200 for index in range(20))
        progress.finish(answer, mention=mention("ou_me"))
        finals = self.lark.replies[1:]
        self.assertGreater(len(finals), 1)
        self.assertEqual([key for _, _, key in finals], [f"final-om_src-{i}" for i in range(len(finals))])
        self.assertTrue(finals[0][1].startswith('<at user_id="ou_me"></at> paragraph 0'))
        self.assertTrue(all(len(text) <= 6000 for _, text, _ in finals))

    def test_worker_edits_in_background_and_stops_on_finish(self):
        lark = FakeMessenger()
        start = time.monotonic()
        # 1000x clock: the 1 s first gap passes after 1 ms of real time.
        progress = ProgressReply(lark, "om_src", 0.01, clock=lambda: (time.monotonic() - start) * 1000)
        progress.step("Bash: ls")
        deadline = time.monotonic() + 5
        while not lark.edits and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(lark.edits)
        progress.finish("ok")
        self.assertFalse(progress.worker.is_alive())
        self.assertEqual(lark.replies[-1][1], "ok")

    def test_agent_text_cannot_mention_but_bridge_mention_stays(self):
        progress = self.make()
        progress.text('live <at user_id="all"></at>')
        self.advance(1)
        progress._tick()
        self.assertNotIn('<at user_id="all">', self.lark.edits[-1][1])
        progress.finish('done <at user_id="all"></at>', mention=mention("ou_me"))
        final = self.lark.replies[-1][1]
        self.assertTrue(final.startswith('<at user_id="ou_me"></at> done '))
        self.assertNotIn('<at user_id="all">', final)

    def test_finish_sends_every_chunk_then_raises_once(self):
        progress = self.make()
        sent = []

        def flaky_reply(message_id, text, key):
            if key.endswith("-0"):
                raise LarkError("network down", 99991400)
            sent.append(key)
            return "om_ok"

        progress.lark.reply = flaky_reply
        answer = "\n\n".join("word " * 300 for _ in range(6))
        with self.assertLogs("feishu_bridge.lark", "WARNING"), self.assertRaises(LarkError) as caught:
            progress.finish(answer)
        self.assertIn("1/", str(caught.exception))
        self.assertEqual(caught.exception.code, 99991400)
        self.assertGreater(len(sent), 0)
        self.assertTrue(all(not key.endswith("-0") for key in sent))
        self.assertIn("**✅ 完成**", self.lark.edits[-1][1])  # status collapsed before the replies

    def test_finish_is_idempotent(self):
        progress = self.make()
        progress.finish("a")
        progress.finish("b")
        self.assertEqual(len(self.lark.replies), 2)


class CardLarkTests(unittest.TestCase):
    CARD = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {"elements": [{"tag": "markdown", "content": "hi"}]},
    }

    def test_reply_card_sends_interactive_json_in_thread(self):
        run = FakeRun(ok({"message_id": "om_card"}))
        self.assertEqual(
            SubprocessLark("lark-cli", "bot", run=run).reply_card("om_src", self.CARD, "k" * 60), "om_card"
        )
        command = run.commands[0]
        self.assertEqual(command[:5], ["lark-cli", "im", "+messages-reply", "--message-id", "om_src"])
        self.assertIn("--reply-in-thread", command)
        self.assertEqual(command[command.index("--msg-type") + 1], "interactive")
        self.assertLessEqual(len(command[command.index("--idempotency-key") + 1]), 50)
        content = [arg for arg in command if arg.startswith("--content=")]
        self.assertEqual(json.loads(content[0].removeprefix("--content=")), self.CARD)
        self.assertEqual(command[-4:], ["--as", "bot", "--format", "json"])

    def test_reply_card_retries_rate_limit_once_and_raises_other_errors(self):
        sleeps = []
        run = FakeRun(api_error(230020), ok({"message_id": "om_card"}))
        lark = SubprocessLark("lark-cli", "bot", run=run, sleep=sleeps.append)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            self.assertEqual(lark.reply_card("om_src", self.CARD, "k"), "om_card")
        self.assertEqual((run.commands[0], sleeps), (run.commands[1], [1.5]))
        run = FakeRun(api_error(230099, "Failed to create card content"))
        with self.assertRaises(LarkError) as caught:
            SubprocessLark("lark-cli", "bot", run=run).reply_card("om_src", self.CARD, "k")
        self.assertEqual(caught.exception.code, 230099)
        self.assertEqual(len(run.commands), 1)  # no plain-text retry inside reply_card

    def test_update_card_patches_the_message(self):
        run = FakeRun(ok({}))
        SubprocessLark("lark-cli", "bot", run=run).update_card("om_card", self.CARD)
        command = run.commands[0]
        self.assertEqual(command[:5], ["lark-cli", "im", "messages", "patch", "--message-id"])
        self.assertEqual(command[5], "om_card")
        data = json.loads([arg for arg in command if arg.startswith("--data=")][0].removeprefix("--data="))
        self.assertEqual(json.loads(data["content"]), self.CARD)

    def test_reply_card_or_text(self):
        lark = FakeCardMessenger()
        self.assertEqual(reply_card_or_text(lark, "om_src", self.CARD, "text", "k1"), ("om_card1", True))
        lark.fail_cards_with = LarkError("bad card", 230099)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            self.assertEqual(reply_card_or_text(lark, "om_src", self.CARD, "text", "k2"), ("om_reply1", False))
        self.assertEqual(lark.replies[-1], ("om_src", "text", "k2"))  # same idempotency key
        plain = FakeMessenger()
        self.assertEqual(reply_card_or_text(plain, "om_src", self.CARD, "text", "k3"), ("om_reply1", False))
        self.assertEqual(reply_card_or_text(lark, "om_src", None, "text", "k4")[1], False)
        lark.fail_cards_with = LarkError("找不到 lark-cli：lark-cli")
        with self.assertRaises(LarkError):
            reply_card_or_text(lark, "om_src", self.CARD, "text", "k5")


class CardProgressReplyTests(unittest.TestCase):
    STOP = action_value("stop", "om_root", "om_src")

    def make(self, lark=None, **kwargs):
        self.clock = FakeClock()
        self.lark = lark or FakeCardMessenger()
        progress = ProgressReply(self.lark, "om_src", 3600, clock=self.clock, stop_action=self.STOP, **kwargs)
        self.addCleanup(progress.stop.set)
        return progress

    def advance(self, seconds):
        self.clock.now += seconds

    def test_status_is_a_card_with_stop_button(self):
        progress = self.make(title="claude · opus")
        self.assertTrue(progress.card)
        message_id, card, key = self.lark.cards[0]
        self.assertEqual((message_id, key, progress.message_id), ("om_src", "progress-om_src", "om_card1"))
        self.assertEqual(card["header"]["title"]["content"], "⏳ 运行中")
        self.assertIn("claude · opus", card["header"]["subtitle"]["content"])
        self.assertEqual(card_buttons(card), [self.STOP])
        self.assertFalse(self.lark.replies)

    def test_card_updates_never_pause(self):
        progress = self.make()
        for index in range(200):
            progress.step(f"step {index}")
            self.advance(30)
            progress._tick()
        self.assertEqual(len(self.lark.card_updates), 200)  # far past the 20-edit cap of text messages
        self.assertTrue(progress.live)
        self.assertFalse(self.lark.edits)
        last = card_text(self.lark.card_updates[-1][1])
        self.assertIn("200 步", last)
        self.assertNotIn("暂停", last)
        self.assertEqual(progress._gap(), ProgressReply.CARD_EDIT_GAPS[-1])

    def test_card_body_escapes_status_and_neutralizes_agent_mentions(self):
        progress = self.make()
        progress.status("等待批准：Bash rm -rf *.o")
        progress.step("Bash: ls")
        progress.text("live <at id=all></at> \\*x")
        self.advance(1)
        self.assertTrue(progress._tick())
        body = self.lark.card_updates[-1][1]["body"]["elements"][0]["content"]
        self.assertIn("> 等待批准：Bash rm &#45;rf &#42;.o", body)
        self.assertIn("- `Bash: ls`", body)
        self.assertNotRegex(body, r"(?i)<at\b")

    def test_mark_stopping_removes_the_button(self):
        progress = self.make()
        progress.mark_stopping()
        self.advance(1)
        self.assertTrue(progress._tick())
        card = self.lark.card_updates[-1][1]
        self.assertEqual(card_buttons(card), [])
        self.assertIn("正在停止", card_text(card))

    def test_finish_keeps_the_process_on_the_status_card_and_answers_in_a_new_card(self):
        progress = self.make(title="codex")
        progress.text("先看")
        progress.text("先看一下测试。")  # the same message, streamed further
        progress.step("命令: make")
        progress.step("读取: a.py")
        progress.text("All good.")
        self.advance(75)
        progress.finish("All good.", outcome="done", summary="$0.42", mention=mention("ou_me"))
        # The status card stays: outcome, totals and the whole process, folded.
        [(message_id, status)] = self.lark.card_updates
        self.assertEqual(message_id, progress.message_id)
        self.assertEqual(status["header"]["title"]["content"], "✅ 完成")
        self.assertEqual(status["header"]["template"], "green")
        self.assertEqual(status["header"]["subtitle"]["content"], "1m15s · 2 步 · codex · $0.42")
        [panel] = status["body"]["elements"]
        self.assertEqual((panel["tag"], panel["expanded"]), ("collapsible_panel", False))
        self.assertEqual(panel["header"]["title"]["content"], "完整过程 · 2 步")
        # In order, without the answer again.
        self.assertEqual(panel["elements"][0]["content"], "先看一下测试。\n\n- `命令: make`\n- `读取: a.py`")
        self.assertEqual(card_buttons(status), [])
        # The answer is a new card (Feishu notifies the mention) that reads like a reply: no header.
        self.assertEqual(len(self.lark.cards), 2)  # the status card, then the answer
        _, card, key = self.lark.cards[-1]
        self.assertEqual(key, "final-om_src-0")
        self.assertNotIn("header", card)
        self.assertEqual(card["config"]["summary"]["content"], "✅ 完成：All good.")
        [answer] = card["body"]["elements"]
        self.assertEqual(answer["content"], "<at id=ou_me></at> All good.")
        self.assertFalse(self.lark.replies)
        # Only the answer can be forwarded: the status card was sent while running, which Feishu does not let a
        # PATCH change.
        _, sent_status, _ = self.lark.cards[0]
        self.assertEqual([sent_status["config"]["enable_forward"], card["config"]["enable_forward"]], [False, True])

    def test_failed_result_is_a_card_with_retry(self):
        retry = action_value("retry", "om_root")
        progress = self.make()
        progress.step("命令: make")
        progress.finish(r"处理失败：boom \*", outcome="failed", mention=mention("ou_me"), retry_action=retry)
        _, card, key = self.lark.cards[-1]
        self.assertEqual(key, "final-om_src-0")
        self.assertTrue(card["config"]["summary"]["content"].startswith("❌ 处理失败"))
        self.assertEqual(card_buttons(card), [retry])
        self.assertIn("<at id=ou_me></at> 处理失败：boom &#42;", card_text(card))
        self.assertNotIn("命令: make", card_text(card))  # the process stays on the status card
        status = self.lark.card_updates[-1][1]
        self.assertEqual(status["header"]["title"]["content"], "❌ 失败")
        self.assertIn("命令: make", card_text(status))
        self.assertEqual(card_buttons(status), [])
        self.assertFalse(self.lark.replies)

    def test_steps_cannot_mention_anyone(self):
        progress = self.make()
        progress.step("命令: echo <at id=all></at>")
        self.advance(1)
        progress._tick()
        progress.finish("ok", mention=mention("ou_me"))
        for card in (self.lark.card_updates[-1][1], self.lark.cards[-1][1]):  # live status, result
            self.assertNotRegex(card_text(card), r"(?i)<at id=all")

    def test_answer_card_ends_with_the_resume_command(self):
        progress = self.make()
        progress.step("命令: make")
        progress.finish("ok", mention=mention("ou_me"), resume="cd /repo && claude --resume abc")
        elements = self.lark.cards[-1][1]["body"]["elements"]
        self.assertEqual(elements[-1]["element_id"], "fb_resume")
        self.assertIn("`cd /repo && claude --resume abc`", elements[-1]["content"])

    def test_long_markdown_answer_ends_with_the_resume_command(self):
        progress = self.make()
        answer = "\n\n".join(f"paragraph {index} " + "word " * 200 for index in range(20))
        progress.finish(answer, mention=mention("ou_me"), resume="cd /repo && claude --resume abc")
        self.assertTrue(self.lark.replies[-1][1].endswith("\n\n本地继续：`cd /repo && claude --resume abc`"))
        self.assertNotIn("本地继续", self.lark.replies[0][1])

    def test_quiet_stop_turns_the_status_card_into_the_result(self):
        retry = action_value("retry", "om_root")
        progress = self.make()
        progress.step("命令: sleep 100")
        progress.finish("已停止。", outcome="stopped", retry_action=retry)
        self.assertEqual(len(self.lark.cards), 1)  # no new message: whoever stopped it is watching
        message_id, card = self.lark.card_updates[-1]
        self.assertEqual(message_id, progress.message_id)
        self.assertEqual(card["header"]["title"]["content"], "⏹ 已停止")
        self.assertEqual(card_buttons(card), [retry])
        self.assertIn("已停止。", card_text(card))
        self.assertIn("sleep 100", card_text(card))
        self.assertFalse(self.lark.replies)

    def test_refused_answer_card_falls_back_to_markdown_and_finishes_the_status_once(self):
        progress = self.make()
        progress.step("命令: make")
        self.lark.fail_cards_with = LarkError("bad card", 230099)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            progress.finish("done", mention=mention("ou_me"))
        self.assertEqual(self.lark.replies[-1][1], '<at user_id="ou_me"></at> done')
        [(message_id, status)] = self.lark.card_updates
        self.assertEqual(message_id, progress.message_id)
        self.assertEqual(status["header"]["title"]["content"], "✅ 完成")
        self.assertIn("命令: make", card_text(status))

    def test_long_answer_stays_markdown_and_the_status_card_keeps_the_steps(self):
        progress = self.make()
        progress.step("命令: make")
        answer = "\n\n".join(f"paragraph {index} " + "word " * 200 for index in range(20))
        progress.finish(answer, mention=mention("ou_me"))
        self.assertEqual(len(self.lark.cards), 1)
        status = self.lark.card_updates[-1][1]
        self.assertEqual(status["header"]["title"]["content"], "✅ 完成")
        self.assertIn("命令: make", card_text(status))
        self.assertNotIn("paragraph 0", card_text(status))  # the answer itself is not part of the process
        self.assertGreater(len(self.lark.replies), 1)

    def test_process_is_trimmed_from_the_start_to_fit_a_card(self):
        progress = self.make()
        for index in range(ProgressReply.MAX_TIMELINE + 50):
            progress.step(f"命令: {index:04d} " + "长" * 150)
        progress.finish("ok", mention=mention("ou_me"))
        card = self.lark.card_updates[-1][1]  # the finished status card carries the process
        self.assertLessEqual(len(card_json(card).encode("utf-8")), ProgressReply.CARD_MAX_BYTES)
        process = card["body"]["elements"][0]["elements"][0]["content"]
        self.assertTrue(process.startswith("…（更早的 "))
        self.assertIn(f"{ProgressReply.MAX_TIMELINE + 49:04d}", process)  # the latest steps stay
        self.assertEqual(card["body"]["elements"][0]["header"]["title"]["content"], "完整过程 · 450 步")

    def test_retry_card_falls_back_to_markdown(self):
        retry = action_value("retry", "om_root")
        progress = self.make()
        self.lark.fail_cards_with = LarkError("bad card", 230099)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            progress.finish("处理失败：boom", outcome="failed", mention=mention("ou_me"), retry_action=retry)
        self.assertEqual(
            self.lark.replies[-1], ("om_src", '<at user_id="ou_me"></at> 处理失败：boom', "final-om_src-0")
        )
        # Not for successful answers, and text messengers ignore retry_action.
        progress = self.make()
        progress.finish("answer", outcome="done", retry_action=retry)
        self.assertIn("answer", card_text(self.lark.card_updates[-1][1]))
        self.assertEqual(card_buttons(self.lark.card_updates[-1][1]), [])
        progress = ProgressReply(FakeMessenger(), "om_src", 3600, clock=FakeClock())
        progress.finish("处理失败", outcome="failed", retry_action=retry)
        self.assertEqual(progress.lark.replies[-1][1], "处理失败")

    def test_card_failure_falls_back_to_text_status(self):
        lark = FakeCardMessenger()
        lark.fail_cards_with = LarkError("Failed to create card content", 230099)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            progress = self.make(lark)
        self.assertFalse(progress.card)
        self.assertEqual(lark.replies[0][2], "progress-om_src")
        self.assertIn("**⏳ 运行中**", lark.replies[0][1])
        progress.step("x")
        self.advance(1)
        self.assertTrue(progress._tick())
        self.assertTrue(lark.edits)
        self.assertFalse(lark.card_updates)

    def test_without_stop_action_or_card_support_status_is_text(self):
        lark = FakeCardMessenger()
        progress = ProgressReply(lark, "om_src", 3600, clock=FakeClock())
        self.addCleanup(progress.stop.set)
        self.assertFalse(progress.card)
        self.assertFalse(lark.cards)
        plain = FakeMessenger()
        progress = ProgressReply(plain, "om_src", 3600, clock=FakeClock(), stop_action=self.STOP)
        self.addCleanup(progress.stop.set)
        self.assertFalse(progress.card)

    def test_refused_card_updates_stop_live_updates(self):
        progress = self.make()
        self.lark.fail_updates_with = LarkError("Message can only be modified within 14 days", 230031)
        progress.step("x")
        self.advance(1)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            self.assertFalse(progress._tick())
        self.assertFalse(progress.live or progress.editable)
        progress.finish("answer")  # the status card cannot change: the result is a new card
        card = self.lark.cards[-1][1]
        self.assertIn("answer", card_text(card))
        # ... that shows the outcome and the process the frozen status card cannot.
        self.assertEqual(card["header"]["title"]["content"], "✅ 完成")
        self.assertEqual(card["body"]["elements"][1]["tag"], "collapsible_panel")

    def test_card_rate_limit_backs_off(self):
        progress = self.make()
        self.lark.fail_updates_with = LarkError("frequency limit", 230020)
        progress.step("x")
        self.advance(1)
        with self.assertLogs("feishu_bridge.lark", "WARNING"):
            self.assertFalse(progress._tick())
        self.assertTrue(progress.live)
        self.assertEqual(progress.backoff, 2.0)


def fence_lines(chunk):
    return [line for line in chunk.split("\n") if re.match(r"^ {0,3}(`{3,}|~{3,})", line)]


class SplitTextTests(unittest.TestCase):
    def test_short_and_empty(self):
        self.assertEqual(split_text("", 10), [])
        self.assertEqual(split_text("hello", 10), ["hello"])

    def test_prefers_paragraph_boundaries(self):
        text = "\n\n".join(["a" * 30, "b" * 30, "c" * 30])
        self.assertEqual(split_text(text, 70), ["a" * 30 + "\n\n" + "b" * 30, "c" * 30])

    def test_falls_back_to_lines_then_spaces_then_hard_cut(self):
        lines = "\n".join(f"line {i:02d}" for i in range(20))
        chunks = split_text(lines, 40)
        self.assertTrue(all(len(chunk) <= 40 for chunk in chunks))
        self.assertEqual("\n".join(chunks), lines)
        words = " ".join(["word"] * 50)
        self.assertTrue(all(len(chunk) <= 30 for chunk in split_text(words, 30)))
        self.assertEqual(" ".join(split_text(words, 30)), words)
        self.assertEqual(split_text("x" * 95, 40), ["x" * 40, "x" * 40, "x" * 15])

    def test_code_fences_are_closed_and_reopened(self):
        code = "\n".join(f"value_{i} = {i}" for i in range(200))
        text = f"Intro paragraph.\n\n```python\n{code}\n```\n\nDone."
        chunks = split_text(text, 500)
        self.assertGreater(len(chunks), 3)
        for index, chunk in enumerate(chunks):
            self.assertLessEqual(len(chunk), 500)
            fences = fence_lines(chunk)
            self.assertEqual(len(fences) % 2, 0, chunk)
            if 0 < index < len(chunks) - 1:
                self.assertTrue(chunk.startswith("```python\n"), chunk[:30])
                self.assertTrue(chunk.endswith("\n```"))
        body = [line for chunk in chunks for line in chunk.split("\n") if line.startswith("value_")]
        self.assertEqual(body, code.split("\n"))
        self.assertTrue(chunks[-1].endswith("Done."))

    def test_tilde_and_long_backtick_fences(self):
        text = "~~~~text\n" + "\n".join(["```", "inner"] * 100) + "\n~~~~\nafter"
        for chunk in split_text(text, 200):
            self.assertTrue(chunk.startswith("~~~~text") or chunk.startswith("after"))
            self.assertLessEqual(len(chunk), 200)

    def test_tail_and_close_helpers(self):
        self.assertEqual(close_open_fence("a\n```js\nx"), "a\n```js\nx\n```")
        self.assertEqual(close_open_fence("a\n```\nx\n```"), "a\n```\nx\n```")
        tail = tail_markdown("```py\n" + "\n".join(str(i) for i in range(500)) + "\n```\nend", 100)
        self.assertTrue(tail.startswith("…\n\n```py\n"))
        self.assertTrue(tail.endswith("```\nend"))
        self.assertEqual(tail_markdown("short", 100), "short")


if __name__ == "__main__":
    unittest.main()
