"""Feishu 标记 for the lark-cli user (feishu_bridge.flags), alone and in the bridge."""

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

try:
    from test_bridge import FakeRunner, make_bridge, make_config, make_runners, message
except ModuleNotFoundError:  # run as tests.test_flags from the repository root
    from tests.test_bridge import FakeRunner, make_bridge, make_config, make_runners, message

from feishu_bridge.flags import TopicFlags
from feishu_bridge.runners.base import AgentError
from feishu_bridge.store import Store

USER = "ou_user"  # the lark-cli user (also the owner in make_config)


class FakeCli:
    def __init__(self, chat_mode: str = "topic") -> None:
        self.calls: list[list[str]] = []
        self.chat_mode = chat_mode
        self.error: dict | None = None  # the next flag call fails with this lark-cli error

    def __call__(self, command, **_kwargs) -> subprocess.CompletedProcess:
        command = list(command)
        if command[1:4] == ["im", "chats", "get"]:
            return self.answer({"ok": True, "data": {"chat_mode": self.chat_mode}})
        self.calls.append(command)
        if self.error is not None:
            return self.answer({"ok": False, "error": self.error}, 1)
        return self.answer({"ok": True, "data": {}})

    @staticmethod
    def answer(body: dict, code: int = 0) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], code, json.dumps(body), "")

    def flags(self) -> list[tuple[str, str, str]]:
        """(command, message id, item type) of each flag call."""
        return [(c[2], c[c.index("--message-id") + 1], c[c.index("--item-type") + 1]) for c in self.calls]


class TopicFlagsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "bridge.sqlite3")
        self.addCleanup(self.store.close)
        self.cli = FakeCli()
        self.flags = TopicFlags("lark-cli", USER, self.store, run=self.cli)

    def test_flags_the_users_own_finished_topics_and_clears_them_when_they_write(self) -> None:
        self.flags.answered("oc_chat:om_root", "oc_chat", "om_root", "om_req", USER, direct=False)
        self.flags.answered("oc_chat:om_theirs", "oc_chat", "om_theirs", "om_req2", "ou_member", direct=False)
        self.flags.seen("oc_chat:om_root", "ou_member")  # someone else writing does not clear it
        self.flags.seen("oc_chat:om_root", USER)
        self.flags.seen("oc_chat:om_root", USER)  # nothing left to clear
        self.assertEqual(
            self.cli.flags(), [("+flag-create", "om_root", "thread"), ("+flag-cancel", "om_root", "thread")]
        )
        for call in self.cli.calls:
            self.assertEqual(call[call.index("--as") + 1], "user")
            self.assertEqual(call[call.index("--flag-type") + 1], "feed")

    def test_reply_threads_outside_topic_groups_are_msg_thread_items(self) -> None:
        self.cli.chat_mode = "group"
        self.flags.answered("oc_group:om_a", "oc_group", "om_a", "om_a", USER, direct=False)
        self.flags.answered("oc_p2p:om_b", "oc_p2p", "om_b", "om_b", USER, direct=True)
        self.flags.answered("oc_chat:omt_c", "oc_topics", "omt_c", "om_req", USER, direct=False)  # thread id only
        self.assertEqual(
            self.cli.flags(),
            [
                ("+flag-create", "om_a", "msg_thread"),
                ("+flag-create", "om_b", "msg_thread"),
                ("+flag-create", "om_req", "msg_thread"),  # a thread id is no message: the flag goes on the request
            ],
        )

    def test_a_missing_scope_pauses_flags_until_it_may_have_been_granted(self) -> None:
        self.cli.error = {"type": "authorization", "message": "missing required scope(s): im:feed.flag:write"}
        with self.assertLogs("feishu_bridge.flags", "WARNING") as logs:
            self.flags.answered("oc_chat:om_root", "oc_chat", "om_root", "om_req", USER, direct=False)
        self.assertIn("auth login", "\n".join(logs.output))
        self.assertIsNone(self.store.take_topic_flag("oc_chat:om_root"))  # never flagged, nothing to clear
        self.flags.answered("oc_chat:om_next", "oc_chat", "om_next", "om_req", USER, direct=False)
        self.assertEqual(len(self.cli.calls), 1)  # paused
        self.cli.error = None
        self.flags.paused_until = 0  # the pause is over
        self.flags.answered("oc_chat:om_next", "oc_chat", "om_next", "om_req", USER, direct=False)
        self.assertEqual(self.cli.flags()[-1], ("+flag-create", "om_next", "thread"))

    def test_a_failed_create_does_not_forget_a_newer_flag(self) -> None:
        older = self.store.flag_topic("oc_chat:om_root", "om_root", "oc_chat", False)
        time.sleep(0.001)
        self.store.flag_topic("oc_chat:om_root", "om_root", "oc_chat", False)  # the topic's next run flagged it again
        self.cli.error = {"type": "api", "message": "boom"}
        with self.assertLogs("feishu_bridge.flags", "WARNING"):
            self.flags._call("+flag-create", "om_root", "oc_chat", False, ("oc_chat:om_root", older))
        self.assertIsNotNone(self.store.take_topic_flag("oc_chat:om_root"))

    def test_the_worker_thread_keeps_flag_and_clear_in_order(self) -> None:
        self.flags.start()
        self.flags.answered("oc_chat:om_root", "oc_chat", "om_root", "om_req", USER, direct=False)
        self.flags.seen("oc_chat:om_root", USER)  # a reply before the flag call ran still clears it
        self.flags.stop()
        self.assertEqual([command for command, _, _ in self.cli.flags()], ["+flag-create", "+flag-cancel"])


class RecordingFlags:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def answered(self, key, chat_id, root_id, message_id, sender_id, direct) -> None:
        self.events.append(("answered", key, sender_id))

    def seen(self, key, sender_id) -> None:
        self.events.append(("seen", key, sender_id))


class BridgeFlagTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_finished_runs_are_flagged_and_messages_clear_them(self) -> None:
        runners = make_runners(codex=FakeRunner("codex", [None, AgentError("boom")]))
        bridge, _, _ = make_bridge(make_config(self.folder), runners)
        flags = bridge.flags = RecordingFlags()
        bridge.handle_event(message("om_root", "开始"))
        with self.assertLogs("feishu_bridge", "WARNING"):
            bridge.handle_event(message("om_2", "继续", root_id="om_root"))
        bridge.handle_control(message("om_3", "/status", root_id="om_root"))
        key = "oc_chat:om_root"
        self.assertEqual(
            flags.events,
            [
                ("seen", key, USER),
                ("answered", key, USER),
                ("seen", key, USER),
                ("answered", key, USER),  # a failure also waits for the user
                ("seen", key, USER),
            ],
        )

    def test_a_broken_flag_does_not_break_the_run(self) -> None:
        bridge, _, lark = make_bridge(make_config(self.folder))
        flags = bridge.flags = RecordingFlags()

        def broken(*_args):
            raise OSError("boom")

        flags.answered = flags.seen = broken
        with self.assertLogs("feishu_bridge", "WARNING"):
            bridge.handle_event(message("om_root", "开始"))
        self.assertTrue(any("started" in text for _, text, _ in lark.replies))
