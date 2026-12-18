"""Offline tests for following local Claude Code sessions in topics: /sessions, /follow, mirroring, resume.

Synthetic transcripts mimic the record shapes Claude Code 2.1 writes (see the feishu_bridge.sync docstring).
"""

import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

try:
    from test_bridge import FakeLark, FakeRunner, make_bridge, make_config, message
except ModuleNotFoundError:  # run as tests.test_claude_sync from the repository root
    from tests.test_bridge import FakeLark, FakeRunner, make_bridge, make_config, message

from feishu_bridge.bridge import Bridge
from feishu_bridge.config import AgentProfile
from feishu_bridge.runners import AgentResult
from feishu_bridge.sync import (
    HISTORY_TURNS,
    MAX_LINE_BYTES,
    ClaudeTurnState,
    TurnState,
    claude_project_dirs,
    load_state,
    read_record,
)

SID = "44444444-4444-4444-8444-444444444444"
OTHER = "55555555-5555-4555-8555-555555555555"
THIRD = "66666666-6666-4666-8666-666666666666"
FOURTH = "77777777-7777-4777-8777-777777777777"


class Transcript:
    """Writes Claude Code-shaped JSONL records for one session."""

    def __init__(self, projects: Path, folder: Path, session_id: str, cwd: Path | None = None) -> None:
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(folder))
        self.path = projects / slug / f"{session_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()
        self.session_id = session_id
        self.base = {"cwd": str(cwd or folder), "sessionId": session_id, "isSidechain": False, "version": "2.1.333"}
        self.count = 0

    def write(self, *records: dict) -> None:
        with self.path.open("ab") as stream:
            for record in records:
                stream.write((json.dumps(record, ensure_ascii=False) + "\n").encode())

    def _record(self, kind: str, entry: str = "cli", **fields) -> dict:
        self.count += 1
        return {**self.base, "type": kind, "entrypoint": entry, "uuid": f"uuid-{self.count}", **fields}

    def human(self, text: str, source: str = "typed") -> dict:
        return self._record(
            "user",
            promptSource=source,
            turnOrigin="human",
            origin={"kind": "human"},
            message={"role": "user", "content": text},
        )

    def sdk_prompt(self, text: str) -> dict:
        return self._record(
            "user", "sdk-cli", promptSource="sdk", turnOrigin="sdk", message={"role": "user", "content": text}
        )

    def user(self, content, **fields) -> dict:
        return self._record("user", message={"role": "user", "content": content}, **fields)

    def meta(self, text: str) -> dict:
        return self.user([{"type": "text", "text": text}], isMeta=True)

    def tool_result(self) -> dict:
        return self.user([{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}], toolUseResult={})

    def interrupted(self) -> dict:
        return self.user([{"type": "text", "text": "[Request interrupted by user for tool use]"}])

    def notification(self) -> dict:
        return self.user(
            "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>",
            promptSource="system",
            turnOrigin="task_notification",
            origin={"kind": "task-notification"},
        )

    def compact_summary(self) -> dict:
        return self.user(
            "This session is being continued from a previous conversation that ran out of context.",
            isCompactSummary=True,
            isVisibleInTranscriptOnly=True,
        )

    def queued(self, text: str) -> dict:
        attachment = {"type": "queued_command", "prompt": text, "commandMode": "prompt", "origin": {"kind": "human"}}
        return self._record("attachment", attachment=attachment)

    def block(self, kind: str, value: str = "", msg_id: str = "msg_1", entry: str = "cli", **fields) -> dict:
        if kind == "text":
            content = {"type": "text", "text": value}
        elif kind == "thinking":
            content = {"type": "thinking", "thinking": value}
        else:
            content = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}
        stop = "tool_use" if kind == "tool_use" else "end_turn"
        message = {"id": msg_id, "role": "assistant", "content": [content], "stop_reason": stop}
        return self._record("assistant", entry, message=message, **fields)

    def system(self, subtype: str, entry: str = "cli") -> dict:
        return self._record("system", entry, subtype=subtype)

    def title(self, text: str, custom: bool = False) -> dict:
        if custom:
            return {"type": "custom-title", "customTitle": text, "sessionId": self.session_id}
        return {"type": "ai-title", "aiTitle": text, "sessionId": self.session_id}

    def local_turn(self, prompt: str, answer: str) -> None:
        self.count += 1
        first, final = f"msg_{self.count}a", f"msg_{self.count}b"
        self.write(
            self.human(prompt),
            self.block("thinking", "private reasoning", first),
            self.block("text", "commentary before a tool", first),
            self.block("tool_use", msg_id=first),
            self.tool_result(),
            self.meta("Base directory for this skill: /skills/x"),
            self.block("text", answer, final),
            self.system("stop_hook_summary"),
            self.system("turn_duration"),
            self.title("会话标题"),
        )

    def sdk_turn(self, prompt: str, answer: str) -> None:
        """What `claude -p --resume` appends: sdk-cli records and no turn_duration."""
        self.count += 1
        msg_id = f"msg_sdk_{self.count}"
        self.write(
            self.sdk_prompt(prompt),
            self._record("attachment", "sdk-cli", attachment={"type": "environment"}),
            self.block("thinking", "", msg_id, "sdk-cli"),
            self.block("text", answer, msg_id, "sdk-cli"),
            self.system("stop_hook_summary", "sdk-cli"),
            {"type": "last-prompt", "lastPrompt": prompt, "sessionId": self.session_id},
        )


def run(state: ClaudeTurnState, *records: dict) -> list[tuple[str, str]]:
    return [result for record in records if (result := state.consume(record)) is not None]


class ClaudeTurnStateTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.t = Transcript(Path(temp.name), Path(temp.name), SID)

    def test_turn_emits_prompt_and_final_reply_only(self) -> None:
        t, state = self.t, ClaudeTurnState()
        out = run(
            state,
            t.human("修一下测试"),
            t.block("thinking", "secret thoughts", "m1"),
            t.block("text", "先看看代码", "m1"),
            t.block("tool_use", msg_id="m1"),
            t.tool_result(),
            t.meta("Base directory for this skill"),
            t.block("text", "已修好，测试通过", "m2"),
            t.block("text", "改了 a.py", "m2"),
            t.system("stop_hook_summary"),
        )
        self.assertEqual(out, [])
        self.assertTrue(state.busy)
        self.assertEqual(run(state, t.system("turn_duration")), [("修一下测试", "已修好，测试通过\n\n改了 a.py")])
        self.assertFalse(state.active)

    def test_injected_records_never_start_or_replace_a_turn(self) -> None:
        t, state = self.t, ClaudeTurnState()
        injected = (
            t.notification(),
            t.compact_summary(),
            t.meta("[Image: original 100x100]"),
            t.user("<local-command-stdout>done</local-command-stdout>"),
            t.user("<command-name>/model</command-name>"),
            t.interrupted(),
            t.tool_result(),
        )
        self.assertEqual(run(state, *injected, t.block("text", "notification reply"), t.system("turn_duration")), [])
        out = run(state, t.human("真正的问题"), *injected[1:], t.block("text", "答案"), t.system("turn_duration"))
        self.assertEqual(out, [("真正的问题", "答案")])

    def test_foreign_turn_ends_an_unfinished_human_turn(self) -> None:
        t, state = self.t, ClaudeTurnState()
        out = run(state, t.human("问题"), t.notification(), t.block("text", "通知的回复"), t.system("turn_duration"))
        self.assertEqual(out, [])

    def test_interrupted_or_failed_turn_is_dropped(self) -> None:
        t, state = self.t, ClaudeTurnState()
        out = run(
            state,
            t.human("first"),
            t.block("text", "partial", "m1"),
            t.interrupted(),
            t.human("second"),
            t.block("text", "API Error: overloaded", "m2"),
            t.human("third"),
            t.block("text", "third answer", "m3"),
            t.system("turn_duration"),
        )
        self.assertEqual(out, [("third", "third answer")])

    def test_interrupt_marker_means_idle_until_more_output(self) -> None:
        t, state = self.t, ClaudeTurnState()
        run(state, t.human("long task"), t.block("tool_use"))
        self.assertTrue(state.busy)
        run(state, t.interrupted())
        self.assertFalse(state.busy)
        # A queued prompt can interrupt the previous turn and write the marker after its own prompt.
        self.assertEqual(run(state, t.human("queued", "queued"), t.interrupted()), [])
        self.assertEqual(run(state, t.block("text", "reply"), t.system("turn_duration")), [("queued", "reply")])

    def test_bridge_turns_are_tracked_but_never_emitted(self) -> None:
        t, state = self.t, ClaudeTurnState()
        self.assertEqual(run(state, t.sdk_prompt("from the topic"), t.block("text", "answer", entry="sdk-cli")), [])
        self.assertFalse(state.active)
        marked = run(
            state, t.human("[feishu-bridge-origin:om_1]\nrequest"), t.block("text", "x"), t.system("turn_duration")
        )
        self.assertEqual(marked, [])
        # A bridge run ends a local turn that never finished, so it cannot block the topic forever.
        run(state, t.human("abandoned"))
        self.assertTrue(state.busy)
        run(state, t.sdk_prompt("bridge"), t.system("stop_hook_summary", "sdk-cli"))
        self.assertFalse(state.busy)

    def test_prompt_sent_while_running_joins_the_turn(self) -> None:
        t, state = self.t, ClaudeTurnState()
        out = run(
            state, t.human("继续"), t.queued("记得更新台账"), t.block("text", "都做完了"), t.system("turn_duration")
        )
        self.assertEqual(out, [("继续\n\n记得更新台账", "都做完了")])

    def test_slash_command_prompt_is_readable(self) -> None:
        t, state = self.t, ClaudeTurnState()
        command = (
            "<command-message>review</command-message>\n"
            "<command-name>/review</command-name>\n"
            "<command-args>a.py</command-args>"
        )
        out = run(state, t.human(command), t.block("text", "looks fine"), t.system("turn_duration"))
        self.assertEqual(out, [("/review a.py", "looks fine")])

    def test_sidechain_records_are_ignored(self) -> None:
        t, state = self.t, ClaudeTurnState()
        out = run(
            state,
            t.human("q"),
            t.block("text", "main reply", "m1"),
            t.block("text", "subagent text", "m2", isSidechain=True),
            t.system("turn_duration"),
        )
        self.assertEqual(out, [("q", "main reply")])

    def test_state_json_is_tagged_per_agent(self) -> None:
        self.assertIsInstance(load_state("codex", '{"active": false, "user": "", "turn_id": ""}'), TurnState)
        with self.assertRaisesRegex(ValueError, "/sync off"):
            load_state("claude", json.dumps({"active": False, "agent": "codex"}))
        state = load_state("claude", json.dumps({"active": True, "user": "q", "agent": "claude", "future": 1}))
        self.assertTrue(state.busy)

    def test_oversize_line_is_skipped_once_complete(self) -> None:
        path = self.t.path
        big = b'{"type": "api-request-blob", "x": "' + b"a" * (MAX_LINE_BYTES + 10)
        path.write_bytes(big)
        with path.open("rb") as stream:
            self.assertIsNone(read_record(stream, skip_oversize=True))
            self.assertEqual(stream.tell(), 0)
        with path.open("ab") as stream:
            stream.write(b'"}\n{"type": "ai-title"}\n')
        with path.open("rb") as stream:
            self.assertEqual(read_record(stream, skip_oversize=True)[1], {})
            self.assertEqual(read_record(stream, skip_oversize=True)[1], {"type": "ai-title"})
            with self.assertRaises(ValueError):
                stream.seek(0)
                read_record(stream)  # Codex keeps failing closed


class FollowTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "repo"
        self.folder.mkdir()
        self.projects = Path(temp.name) / "claude-projects"
        self.config = make_config(
            self.folder, db_path=Path(temp.name) / "bridge.sqlite3", claude_projects_dir=self.projects
        )
        self.bridge, self.runners, self.lark = make_bridge(self.config)
        self.sent = []
        self.lark.send = self.fake_send
        self.local = Transcript(self.projects, self.folder, SID)
        self.local.local_turn("历史问题 secret", "历史回答")
        self.ids = 0

    def fake_send(self, chat_id, text, key):
        self.sent.append((chat_id, text, key))
        return f"om_topic{len(self.sent)}"

    def event(self, content, **extra):
        self.ids += 1
        return message(f"om_{self.ids}", content, **extra)

    def control(self, content, **extra) -> str:
        event = self.event(content, **extra)
        self.assertTrue(self.bridge.is_control(event))
        self.bridge.handle_control(event)
        return self.lark.replies[-1][1]

    def topic(self, content, root="om_topic1", **extra) -> None:
        self.bridge.handle_event(self.event(content, root_id=root, **extra))

    def follow(self, target="1") -> str:
        if target.isdigit():
            self.control("/sessions")
        return self.control(f"/follow {target}")

    def poll(self, key="oc_chat:om_topic1") -> None:
        self.bridge.mirror.poll(self.bridge.store.get_sync_link(key))

    def synced(self) -> list[tuple[str, str]]:
        return [(target, text) for target, text, key in self.lark.replies if key.startswith("sync-")]

    def test_sessions_lists_interactive_sessions_newest_first(self) -> None:
        now = time.time()
        self.local.write(self.local.title("旧的自定义标题", custom=True), self.local.title("AI 标题"))
        untitled = Transcript(self.projects, self.folder, OTHER)
        untitled.write(
            untitled.human("一个没有标题的会话，它的第一句话很长很长，超过四十个字时应该被截断显示出来才对的吧")
        )
        bridge_run = Transcript(self.projects, self.folder, THIRD)
        bridge_run.sdk_turn("bridge prompt", "bridge answer")
        elsewhere = Transcript(self.projects, self.folder, FOURTH, cwd=self.folder.parent)
        elsewhere.local_turn("other cwd", "x")
        os.utime(self.local.path, (now - 7200, now - 7200))
        os.utime(untitled.path, (now - 180, now - 180))
        self.bridge.claude_agents = lambda: {OTHER: {"kind": "interactive", "status": "busy", "sessionId": OTHER}}
        listing = self.control("/sessions")
        lines = [line for line in listing.split("\n") if line[:1].isdigit()]
        self.assertEqual(len(lines), 2)  # the -p session and the one from another cwd are not listed
        self.assertTrue(lines[0].startswith("1. 一个没有标题的会话"))
        self.assertIn("…", lines[0])
        self.assertIn("3 分钟前 · 运行中", lines[0])
        self.assertTrue(lines[1].startswith("2. 旧的自定义标题 · 2 小时前"))
        self.assertIn("/follow", listing)
        self.control("/follow 2")
        self.assertIn("已跟踪", self.control("/sessions").split("\n")[-3])
        self.assertIn("只有主人", self.control("/sessions", sender_id="ou_other"))

    def test_empty_listing(self) -> None:
        self.local.path.unlink()
        self.assertIn("没有本机交互式 Claude 会话", self.control("/sessions"))
        self.assertIn("先 @我 `/sessions`", self.control("/follow 1"))

    def test_follow_creates_topic_with_the_history_then_mirrors_new_turns(self) -> None:
        reply = self.follow()
        self.assertIn("✅ 已在新话题跟踪「会话标题」", reply)
        chat_id, intro, key = self.sent[0]
        self.assertEqual(chat_id, "oc_chat")
        self.assertTrue(intro.startswith("📎 本地会话「会话标题」\n\n"))
        self.assertTrue(intro.endswith("\n\n先补上之前的 1 轮对话。"))
        self.assertTrue(key.startswith("follow-om_"))
        session = self.bridge.store.get_session("oc_chat:om_topic1")
        self.assertEqual(
            (session.agent, session.profile, session.thread_id, session.root_id), ("claude", "claude", SID, "om_topic1")
        )
        self.poll()  # the turn from before /follow
        self.assertEqual(self.synced(), [("om_topic1", "**本地用户**\n\n历史问题 secret\n\n**Claude**\n\n历史回答")])
        link = self.bridge.store.get_sync_link("oc_chat:om_topic1")
        self.assertEqual(link["offset"], self.local.path.stat().st_size)
        self.local.local_turn("新的本地问题", "新的本地回答")
        self.poll()
        target, text = self.synced()[-1]
        self.assertEqual(target, "om_topic1")
        self.assertEqual(text, "**本地用户**\n\n新的本地问题\n\n**Claude**\n\n新的本地回答")
        # A restarted bridge resumes from the stored cursor.
        bridge = Bridge(self.config, self.bridge.store, self.runners, self.lark)
        bridge.mirror.poll(bridge.store.get_sync_link("oc_chat:om_topic1"))
        self.assertEqual(len(self.synced()), 2)

    def test_follow_brings_only_the_latest_turns(self) -> None:
        for index in range(HISTORY_TURNS + 2):  # plus the one from setUp
            self.local.local_turn(f"问题 {index}", f"回答 {index}")
        self.follow(SID)
        self.assertTrue(self.sent[0][1].endswith(f"\n\n先补上最近的 {HISTORY_TURNS} 轮对话。"))
        self.poll()
        texts = [text for _, text in self.synced()]
        self.assertEqual(len(texts), HISTORY_TURNS)
        self.assertIn("问题 2", texts[0])
        self.assertIn(f"问题 {HISTORY_TURNS + 1}", texts[-1])

    def test_follow_without_local_turns_starts_at_the_end(self) -> None:
        empty = Transcript(self.projects, self.folder, OTHER)
        empty.sdk_turn("bridge prompt", "bridge answer")  # the bridge's own runs are not history to repost
        self.follow(OTHER)
        self.assertNotIn("先补上", self.sent[0][1])
        self.assertEqual(self.bridge.store.get_sync_link("oc_chat:om_topic1")["offset"], empty.path.stat().st_size)

    def test_follow_uses_the_default_profile_when_it_is_claude(self) -> None:
        self.bridge.config = make_config(
            self.folder,
            db_path=self.config.db_path,
            claude_projects_dir=self.projects,
            profiles=(AgentProfile("opus", "claude", "opus"),),
            default_profile="opus",
        )
        self.follow(SID)
        self.assertEqual(self.bridge.store.get_session("oc_chat:om_topic1").profile, "opus")

    def test_follow_refusals(self) -> None:
        self.assertIn("先 @我 `/sessions`", self.control("/follow 1"))
        self.control("/sessions")
        self.assertIn("只有主人", self.control("/follow 1", sender_id="ou_other"))
        self.assertIn("编号超出范围", self.control("/follow 2"))
        self.assertIn("用法", self.control("/follow"))
        self.assertIn("标准 UUID", self.control("/follow abc"))
        self.assertIn("没有找到 Claude 会话", self.control(f"/follow {OTHER}"))
        Transcript(self.projects, self.folder, FOURTH, cwd=self.folder.parent).local_turn("q", "a")
        self.assertIn("工作目录与本群绑定目录不一致", self.control(f"/follow {FOURTH}"))
        self.assertEqual(self.sent, [])
        self.assertIn("✅", self.control("/follow 1"))
        self.assertIn("已有话题在跟踪", self.control(f"/follow {SID}"))
        self.assertEqual(len(self.sent), 1)
        self.bridge.lark = FakeLark()  # a messenger that cannot post new topics
        self.bridge.store.db.execute("DELETE FROM sessions")
        self.bridge.store.db.execute("DELETE FROM sync_links")
        self.bridge.handle_control(self.event(f"/follow {SID}"))
        self.assertIn("不能新建话题", self.bridge.lark.replies[-1][1])

    def test_topic_continues_the_session_without_echo(self) -> None:
        local = self.local

        class ResumingClaude(FakeRunner):
            def run(self, request, hooks):
                self.requests.append(request)
                local.sdk_turn(request.prompt, "bridge answer")
                return AgentResult(request.thread_id, "bridge answer")

        self.runners["claude"] = ResumingClaude("claude")
        self.follow()
        self.poll()  # the turn from before /follow
        local.local_turn("本地先问", "本地先答")
        self.topic("话题里接着问")
        request = self.runners["claude"].requests[-1]
        self.assertEqual((request.thread_id, request.folder), (SID, self.folder))
        self.assertTrue(request.prompt.startswith("[feishu-bridge-origin:"))
        self.assertIn("话题里接着问", request.prompt)
        self.poll()
        texts = [text for _, text in self.synced()][1:]  # after the turn from before /follow
        self.assertEqual(texts, ["**本地用户**\n\n本地先问\n\n**Claude**\n\n本地先答"])
        answers = [key for _, text, key in self.lark.replies if "bridge answer" in text]
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0].startswith("final-"))
        local.local_turn("回到电脑继续", "电脑上的回答")
        self.poll()
        self.assertIn("电脑上的回答", self.synced()[-1][1])
        self.assertEqual(json.loads(self.bridge.store.get_sync_link("oc_chat:om_topic1")["state"])["agent"], "claude")

    def test_busy_local_session_refuses_until_idle(self) -> None:
        self.follow()
        live = {SID: {"kind": "interactive", "status": "busy", "sessionId": SID}}
        self.bridge.claude_agents = lambda: live
        self.topic("帮我看看")
        self.assertFalse(self.runners["claude"].requests)
        self.assertIn("正在执行", self.lark.replies[-1][1])
        self.assertIn("/retry", self.lark.replies[-1][1])
        self.assertEqual(self.bridge.store.get_pending_request("oc_chat:om_topic1").prompt, "帮我看看")
        live[SID]["status"] = "idle"
        self.topic("/retry")
        self.assertEqual(self.runners["claude"].requests[-1].thread_id, SID)
        # Without `claude agents`, the transcript decides: an open turn blocks, a finished one does not.
        self.bridge.claude_agents = lambda: None
        self.local.write(self.local.human("本地正在跑"))
        self.topic("再问一句")
        self.assertEqual(len(self.runners["claude"].requests), 1)
        self.assertIn("正在执行", self.lark.replies[-1][1])
        self.local.write(self.local.block("text", "本地跑完了", "m9"), self.local.system("turn_duration"))
        self.topic("/retry")
        self.assertEqual(len(self.runners["claude"].requests), 2)
        self.assertIn("本地跑完了", self.synced()[-1][1])  # mirrored before the topic's turn ran

    def test_follow_during_a_local_turn_mirrors_it_when_done(self) -> None:
        self.local.write(self.local.human("正在进行的问题"), self.local.block("tool_use"))
        self.follow(SID)
        self.poll()  # the earlier turn; the open one waits
        self.assertTrue(json.loads(self.bridge.store.get_sync_link("oc_chat:om_topic1")["state"])["active"])
        self.local.write(self.local.block("text", "进行中的回答", "m5"), self.local.system("turn_duration"))
        self.poll()
        self.assertEqual(self.synced()[-1][1], "**本地用户**\n\n正在进行的问题\n\n**Claude**\n\n进行中的回答")

    def test_sync_commands_and_status_for_claude_topics(self) -> None:
        self.follow()
        self.topic("/sync status")
        self.assertIn("同步：已开启；agent claude", self.lark.replies[-1][1])
        self.topic("/status")
        self.assertIn("本地同步：已开启", self.lark.replies[-1][1])
        self.topic("/sync off")
        self.local.local_turn("暂停期间", "暂停期间的回答")
        self.topic("/sync on")
        self.assertIn("已开启双向同步", self.lark.replies[-1][1])
        self.poll()
        self.assertEqual(self.synced(), [])
        self.local.local_turn("恢复之后", "恢复之后的回答")
        self.poll()
        self.assertIn("恢复之后的回答", self.synced()[-1][1])

    def run_mirror(self, passes: int) -> None:
        """`passes` mirror passes, each far enough apart that no link is still backing off."""
        now = [1000.0]
        self.bridge.mirror.clock = lambda: now[0]
        for _ in range(passes):
            self.bridge.mirror.poll_all()
            now[0] += 3600

    def test_missing_session_file_switches_the_link_off_once(self) -> None:
        self.follow()
        self.poll()
        self.local.path.unlink()
        with self.assertLogs("feishu_bridge.sync", "WARNING") as logs:
            self.run_mirror(10)
        self.assertFalse(self.bridge.store.get_sync_link("oc_chat:om_topic1")["enabled"])
        notices = [(target, text) for target, text, key in self.lark.replies if key.startswith("sync-off-")]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][0], "om_topic1")
        self.assertIn("本地会话文件找不到了", notices[0][1])
        self.assertLessEqual(len(logs.records), 4)  # not one traceback per poll
        self.assertEqual(self.bridge.store.list_sync_links(), [])

    def test_moved_session_file_is_followed(self) -> None:
        self.follow()
        self.poll()
        moved = self.projects / "renamed-project" / self.local.path.name
        moved.parent.mkdir()
        self.local.path.rename(moved)
        self.local.path = moved
        self.run_mirror(3)
        link = self.bridge.store.get_sync_link("oc_chat:om_topic1")
        self.assertTrue(link["enabled"])
        self.assertEqual(Path(link["rollout_path"]), moved.resolve())
        self.local.local_turn("搬家之后", "照常同步")
        self.run_mirror(1)
        self.assertIn("照常同步", self.synced()[-1][1])
        self.assertFalse([key for _, _, key in self.lark.replies if key.startswith("sync-off-")])

    def test_failing_replies_back_off_and_recover(self) -> None:
        self.follow()
        self.poll()
        self.local.local_turn("发不出去", "稍后补发")
        real_reply, calls = self.lark.reply, []

        def failing_reply(message_id, text, key):
            calls.append(key)
            raise RuntimeError("lark-cli could not reach Feishu")

        self.lark.reply = failing_reply
        now = [1000.0]
        self.bridge.mirror.clock = lambda: now[0]
        with self.assertLogs("feishu_bridge.sync", "WARNING"):
            for _ in range(20):  # a poll every second for 20 s; the wait doubles after each failure (4 s, 8 s, ...)
                self.bridge.mirror.poll_all()
                now[0] += 1
        self.assertEqual(len(calls), 3)  # at 0 s, 4 s and 12 s
        for _ in range(10):  # a transient failure never switches the link off
            now[0] += 3600
            self.bridge.mirror.poll_all()
        self.assertTrue(self.bridge.store.get_sync_link("oc_chat:om_topic1")["enabled"])
        self.lark.reply = real_reply
        now[0] += 3600
        self.bridge.mirror.poll_all()
        self.assertIn("稍后补发", self.synced()[-1][1])
        self.assertNotIn("oc_chat:om_topic1", self.bridge.mirror.failures)

    def test_oversize_line_does_not_fail_the_link(self) -> None:
        self.follow()
        with self.local.path.open("ab") as stream:
            stream.write(b'{"type": "api-request-blob", "x": "' + b"a" * (MAX_LINE_BYTES + 1) + b'"}\n')
        self.local.local_turn("大行之后", "照常同步")
        self.poll()
        self.assertIn("照常同步", self.synced()[-1][1])

    def test_mirrored_text_is_markdown_safe(self) -> None:
        self.follow()
        self.local.local_turn('<at user_id="ou_victim"></at> hi', "```python\n" + "x = 1\n" * 3000)
        self.poll()
        texts = [text for _, text in self.synced()]
        self.assertNotIn('<at user_id="ou_victim">', texts[0])
        self.assertIn("同步内容已截断", texts[-1])
        self.assertEqual(texts[-1].count("```") % 2, 0)

    def test_long_folder_slug_uses_the_hashed_directory(self) -> None:
        folder = self.folder / ("x" * 210)
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(folder))
        hashed = self.projects / f"{slug[:200]}-1a2b3c"
        hashed.mkdir(parents=True)
        self.assertEqual(claude_project_dirs(self.projects, folder), [hashed])


if __name__ == "__main__":
    unittest.main()
