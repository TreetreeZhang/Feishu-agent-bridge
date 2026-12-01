"""Offline tests for topic binding, transcript mirroring, and echo suppression."""

import json
import tempfile
import unittest
from pathlib import Path

try:
    from test_bridge import BASE_EVENT, FakeRunner, make_bridge, make_config
except ModuleNotFoundError:  # run as tests.test_sync from the repository root
    from tests.test_bridge import BASE_EVENT, FakeRunner, make_bridge, make_config

from feishu_bridge.config import AgentProfile
from feishu_bridge.runners import AgentResult
from feishu_bridge.sync import CodexRollouts

THREAD = "11111111-1111-4111-8111-111111111111"


def event(kind, **kwargs):
    return {"type": "event_msg", "payload": {"type": kind, **kwargs}}


def append(path, *records):
    with path.open("ab") as stream:
        for record in records:
            stream.write((json.dumps(record) + "\n").encode())


def turn(path, user="local request", answer="local answer", turn_id="local-turn"):
    append(
        path,
        event("task_started", turn_id=turn_id),
        event("user_message", message=user),
        event("task_complete", turn_id=turn_id, last_agent_message=answer),
    )


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.logs = self.folder / "rollouts"
        self.logs.mkdir()
        self.path = self.logs / f"rollout-{THREAD}.jsonl"
        append(self.path, {"type": "session_meta", "payload": {"id": THREAD, "cwd": str(self.folder)}})
        self.config = make_config(
            self.folder,
            codex_sessions_dir=self.logs,
            profiles=(AgentProfile("default"), AgentProfile("cursor", "cursor")),
            default_profile="default",
        )
        self.bridge, self.runners, self.lark = make_bridge(self.config)

    def send(self, text, **extra):
        self.bridge.handle_event(
            {
                **BASE_EVENT,
                "root_id": "topic",
                "message_id": f"msg-{len(self.lark.replies)}-{len(self.lark.edits)}",
                "content": text,
                **extra,
            }
        )

    def bind(self):
        self.send(f"/bind default {THREAD}")
        link = self.bridge.store.get_sync_link("oc_chat:topic")
        self.assertIsNotNone(link)
        return link

    def poll(self):
        self.bridge.mirror.poll(self.bridge.store.get_sync_link("oc_chat:topic"))

    def test_bind_skips_history_and_resumes_same_session(self):
        turn(self.path, "historical secret", "old answer")
        self.bind()
        self.poll()
        self.assertEqual(len(self.lark.replies), 1)
        self.send("new question")
        self.assertEqual(self.runners["codex"].requests[-1].thread_id, THREAD)
        self.assertNotIn("historical secret", str(self.lark.replies))

    def test_local_turn_is_mirrored_once_across_restart(self):
        self.bind()
        turn(self.path)
        self.poll()
        self.assertIn("local request", self.lark.replies[-1][1])
        self.assertIn("local answer", self.lark.replies[-1][1])
        count = len(self.lark.replies)
        self.poll()
        # Recreating the bridge/watcher retains the SQLite cursor.
        from feishu_bridge.bridge import Bridge

        bridge = Bridge(self.config, self.bridge.store, self.runners, self.lark)
        bridge.mirror.poll(bridge.store.get_sync_link("oc_chat:topic"))
        self.assertEqual(len(self.lark.replies), count)

    def test_current_item_schema_uses_last_user_and_final_only(self):
        self.bind()
        append(
            self.path,
            event("task_started", turn_id="t"),
            event("item_completed", item={"type": "UserMessage", "content": [{"text": "instructions"}]}),
            event("item_completed", item={"type": "UserMessage", "content": [{"text": "actual question"}]}),
            event("item_completed", item={"type": "Reasoning", "raw_content": "private reasoning"}),
            event("item_completed", item={"type": "AgentMessage", "content": [{"text": "commentary"}]}),
            event("task_complete", turn_id="t", last_agent_message="final answer"),
        )
        self.poll()
        text = self.lark.replies[-1][1]
        self.assertIn("actual question", text)
        self.assertIn("final answer", text)
        self.assertNotIn("instructions", text)
        self.assertNotIn("private reasoning", text)
        self.assertNotIn("commentary", text)

    def test_partial_line_is_not_lost(self):
        self.bind()
        append(self.path, event("task_started"), event("user_message", message="question"))
        line = (json.dumps(event("task_complete", last_agent_message="answer")) + "\n").encode()
        with self.path.open("ab") as stream:
            stream.write(line[:20])
        self.poll()
        self.assertEqual(len(self.lark.replies), 1)
        with self.path.open("ab") as stream:
            stream.write(line[20:])
        self.poll()
        self.assertIn("answer", self.lark.replies[-1][1])

    def test_failed_delivery_retains_cursor_and_reuses_idempotency_key(self):
        self.bind()
        turn(self.path)
        original = self.lark.reply
        keys = []

        def fail(message_id, text, key):
            keys.append(key)
            raise RuntimeError("delivery failed")

        self.lark.reply = fail
        with self.assertRaisesRegex(RuntimeError, "delivery failed"):
            self.poll()

        def succeed(message_id, text, key):
            keys.append(key)
            return original(message_id, text, key)

        self.lark.reply = succeed
        self.poll()
        self.assertEqual(keys[0], keys[1])

    def test_bridge_originated_turn_does_not_echo(self):
        path = self.path

        class RecordingRunner(FakeRunner):
            def run(self, request, hooks):
                self.requests.append(request)
                turn(path, request.prompt, "bridge answer", "bridge-turn")
                return AgentResult(request.thread_id, "bridge answer")

        self.runners["codex"] = RecordingRunner()
        self.bind()
        turn(self.path, "local before request", "local before answer")
        self.send("group request")
        self.poll()
        texts = [reply[1] for reply in self.lark.replies]
        self.assertEqual(sum("local before answer" in text for text in texts), 1)
        self.assertTrue(self.runners["codex"].requests[-1].prompt.startswith("[feishu-bridge-origin:"))
        # The answer arrives once, as the run's final reply; the watcher does not echo it.
        answers = [(text, key) for _, text, key in self.lark.replies if "bridge answer" in text]
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0][1].startswith("final-"))

    def test_origin_marker_prevents_echo_after_process_crash(self):
        self.bind()
        turn(self.path, "[feishu-bridge-origin:group-message]\nrequest", "already sent to group")
        self.poll()
        self.assertEqual(len(self.lark.replies), 1)
        turn(self.path, "next local request", "next local answer")
        self.poll()
        self.assertIn("next local answer", self.lark.replies[-1][1])

    def test_busy_local_session_rejects_resume_and_keeps_retry(self):
        self.bind()
        append(self.path, event("task_started", turn_id="busy"))
        self.send("do work")
        self.assertFalse(self.runners["codex"].requests)
        self.assertIn("正在执行", self.lark.replies[-1][1])
        self.assertEqual(self.bridge.store.get_pending_request("oc_chat:topic").prompt, "do work")
        append(self.path, event("task_complete", turn_id="busy", last_agent_message="done"))
        self.send("/retry")
        self.assertEqual(self.runners["codex"].requests[-1].thread_id, THREAD)
        self.assertIn("do work", self.runners["codex"].requests[-1].prompt)

    def test_cannot_bind_active_session(self):
        append(self.path, event("task_started"))
        self.send(f"/bind default {THREAD}")
        self.assertIn("正在执行", self.lark.replies[-1][1])
        self.assertIsNone(self.bridge.store.get_session("oc_chat:topic"))

    def test_directory_mismatch_and_path_escape_rejected(self):
        logs = CodexRollouts(self.logs)
        with self.assertRaisesRegex(ValueError, "工作目录与本群绑定目录不一致"):
            logs.find(THREAD, self.folder / "other")
        outside = self.folder / f"{THREAD}.jsonl"
        outside.write_bytes(self.path.read_bytes())
        self.path.unlink()
        self.path.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "codex_sessions_dir"):
            logs.find(THREAD, self.folder)

    def test_binding_requires_authorization_and_empty_topic(self):
        self.send(f"/bind default {THREAD}", sender_id="ou_other")
        self.assertIsNone(self.bridge.store.get_session("oc_chat:topic"))
        self.bind()
        self.send(f"/bind default {THREAD}")
        self.assertIn("已有会话", self.lark.replies[-1][1])

    def test_same_session_cannot_bind_another_topic(self):
        self.bind()
        self.send(f"/bind default {THREAD}", root_id="another")
        self.assertIn("其他话题", self.lark.replies[-1][1])
        self.assertIsNone(self.bridge.store.get_session("oc_chat:another"))

    def test_cursor_binding_is_explicitly_unsupported(self):
        self.send(f"/bind cursor {THREAD}")
        self.assertIn("仅支持 Claude 和 Codex", self.lark.replies[-1][1])
        self.assertIsNone(self.bridge.store.get_session("oc_chat:topic"))

    def test_pause_resume_skips_paused_history_and_status(self):
        self.bind()
        self.send("/sync off")
        turn(self.path, "paused", "paused answer")
        self.send("/sync on")
        self.poll()
        self.assertNotIn("paused answer", str(self.lark.replies))
        self.send("/sync status")
        self.assertIn("已开启", self.lark.replies[-1][1])

    def test_bind_without_profile_detects_codex(self):
        self.send(f"/bind {THREAD}")
        session = self.bridge.store.get_session("oc_chat:topic")
        self.assertEqual((session.agent, session.thread_id), ("codex", THREAD))
        self.assertIsNotNone(self.bridge.store.get_sync_link("oc_chat:topic"))

    def test_unknown_session_reports_missing(self):
        self.send("/bind 99999999-9999-4999-8999-999999999999")
        self.assertIn("没有找到", self.lark.replies[-1][1])

    def test_mirrored_text_is_markdown_safe(self):
        self.bind()
        turn(self.path, '<at user_id="ou_victim"></at> hi', "```python\n" + "x = 1\n" * 3000)
        self.poll()
        first = self.lark.replies[1][1]
        self.assertTrue(first.startswith("**本地用户**\n\n"))
        self.assertNotIn('<at user_id="ou_victim">', first)
        self.assertIn("**Codex**", first)
        mirrored = "".join(text for _, text, key in self.lark.replies if key.startswith("sync-"))
        self.assertIn("同步内容已截断", mirrored)
        last = [text for _, text, key in self.lark.replies if key.startswith("sync-")][-1]
        self.assertEqual(last.count("```") % 2, 0)  # the truncated code block is closed

    def test_truncation_fails_closed(self):
        self.bind()
        self.path.write_bytes(b"")
        with self.assertRaises(ValueError):
            self.poll()

    def test_migration_requires_sync_off(self):
        self.bind()
        self.send("/migrate cursor")
        self.assertIn("/sync off", self.lark.replies[-1][1])
        self.assertFalse(self.runners["codex"].requests)
