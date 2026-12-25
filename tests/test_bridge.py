import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from feishu_bridge.approval import ApprovalRequest
from feishu_bridge.bridge import HANDOFF_PROMPT, Bridge
from feishu_bridge.bridge.core import BOT_MESSAGES_PER_HOUR
from feishu_bridge.commands import extract_command, is_retry_command, strip_mention
from feishu_bridge.config import ALL_MEMBERS, AgentProfile, BridgeConfig, FolderBinding
from feishu_bridge.events import EventDispatcher
from feishu_bridge.lark import ProgressReply, mention, split_text
from feishu_bridge.runners.base import (
    AgentCancelled,
    AgentResult,
    ApprovalChannel,
    DocAccess,
    RunHooks,
    RunRequest,
    TransientAgentError,
)
from feishu_bridge.setup import write_config
from feishu_bridge.store import Session, Store

BUILTINS = tuple(AgentProfile(agent, agent) for agent in ("claude", "codex", "cursor"))
OWNER_MENTION = mention("ou_user")


def make_config(folder: Path, **overrides) -> BridgeConfig:
    values = dict(
        lark_cli="lark-cli",
        codex_cli="codex",
        cursor_cli="cursor-agent",
        identity="bot",
        event_key="im.message.receive_v1",
        event_timeout="20m",
        restart_delay_seconds=1,
        agent_timeout_seconds=10,
        codex_args=(),
        db_path=folder / "bridge.sqlite3",
        bindings=(FolderBinding(folder, "oc_chat", frozenset()),),
        bot_open_id="ou_bot",
        write_senders=frozenset({"ou_user"}),
        stream_update_interval_seconds=60,
        profiles=BUILTINS,
        default_profile="codex",
        claude_projects_dir=folder / "claude-projects",
    )
    values.update(overrides)
    return BridgeConfig(**values)


class FakeRunner:
    """Runner speaking the run() contract. `script` items run in order, one per call:
    an exception is raised; a callable(request, hooks) may return an AgentResult or None (continue normally)."""

    def __init__(self, name: str = "codex", script=()) -> None:
        self.name = name
        self.cancel_event = threading.Event()
        self.requests: list[RunRequest] = []
        self.script = list(script)
        self.sessions = 0
        self.lock = threading.Lock()

    def run(self, request: RunRequest, hooks: RunHooks) -> AgentResult:
        with self.lock:
            self.requests.append(request)
            action = self.script.pop(0) if self.script else None
        if hooks.on_step:
            hooks.on_step("Bash: ls")
        if isinstance(action, BaseException):
            raise action
        if callable(action):
            outcome = action(request, hooks)
            if isinstance(outcome, AgentResult):
                return outcome
        thread_id = request.thread_id
        if not thread_id:
            with self.lock:
                self.sessions += 1
                thread_id = f"{self.name}-thread-{self.sessions}"
            if hooks.on_session:
                hooks.on_session(thread_id)
        if hooks.on_text:
            hooks.on_text("partial answer")
        return AgentResult(thread_id, "resumed" if request.thread_id else "started", cost_usd=0.42, turns=12)

    def resume_command(self, folder: Path, thread_id: str) -> str:
        return f"cd {folder} && {self.name} --resume {thread_id}"


class FakeLark:
    def __init__(self) -> None:
        self.replies = []
        self.edits = []
        self.reactions = []
        self.removed = []
        self.changed = threading.Condition()

    def _record(self, target: list, item) -> None:
        with self.changed:
            target.append(item)
            self.changed.notify_all()

    def reply(self, message_id: str, text: str, idempotency_key: str) -> str:
        self._record(self.replies, (message_id, text, idempotency_key))
        return f"reply-{len(self.replies)}"

    def edit(self, message_id: str, text: str) -> None:
        self._record(self.edits, (message_id, text))

    def add_reaction(self, message_id: str, emoji_type: str) -> str:
        reaction_id = f"reaction-{len(self.reactions) + 1}"
        self._record(self.reactions, (message_id, emoji_type, reaction_id))
        return reaction_id

    def remove_reaction(self, message_id: str, reaction_id: str) -> None:
        self._record(self.removed, (message_id, reaction_id))

    def wait_for_reply(self, needle: str, count: int = 1, timeout: float = 3) -> str:
        found = []

        def match() -> bool:
            found[:] = [text for _, text, _ in self.replies if needle in text]
            return len(found) >= count

        with self.changed:
            if not self.changed.wait_for(match, timeout):
                raise AssertionError(f"no reply containing {needle!r}; replies: {self.replies}")
        return found[-1]

    def texts(self) -> list[str]:
        return [text for _, text, _ in self.replies]

    def reacted(self) -> list[tuple[str, str]]:
        return [(message_id, emoji) for message_id, emoji, _ in self.reactions]


class FakeBroker:
    """In-memory ApprovalBroker: `ask` blocks the agent until /ok, /no, or close_channel."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.channels = {}
        self.queue = {}
        self.closed = []
        self.counter = 0

    def open_channel(self, key, on_request) -> ApprovalChannel:
        with self.lock:
            self.counter += 1
            channel = ApprovalChannel(f"/tmp/fake-{self.counter}.sock", f"token-{self.counter}")
            self.channels[channel.token] = (key, on_request)
        return channel

    def close_channel(self, channel: ApprovalChannel) -> None:
        with self.lock:
            key, _ = self.channels.pop(channel.token)
            items = self.queue.pop(key, [])
            self.closed.append(channel)
        for _, event, box in items:
            box.append((False, "closed"))
            event.set()

    def ask(self, channel: ApprovalChannel, summary: str, timeout: float = 5):
        with self.lock:
            key, on_request = self.channels[channel.token]
            self.counter += 1
            request = ApprovalRequest(str(self.counter), key, "Bash", {}, summary)
            event, box = threading.Event(), []
            self.queue.setdefault(key, []).append((request, event, box))
        on_request(request)
        if not event.wait(timeout):
            with self.lock:
                items = self.queue.get(key, [])
                items[:] = [item for item in items if item[0] is not request]
        return box[0] if box else (False, "timeout")

    def pending(self, key):
        with self.lock:
            items = self.queue.get(key)
            return items[0][0] if items else None

    def resolve(self, key, allow, note=""):
        with self.lock:
            items = self.queue.get(key)
            if not items:
                return None
            request, event, box = items.pop(0)
        box.append((allow, note))
        event.set()
        return request


def recording_progress(instances: list):
    class RecordingProgress(ProgressReply):
        def __init__(self, *args, **kwargs) -> None:
            self.status_log = []
            self.finish_log = []
            super().__init__(*args, **kwargs)
            instances.append(self)

        def status(self, label: str) -> None:
            self.status_log.append(label)
            super().status(label)

        def finish(self, text: str, **kwargs) -> None:
            self.finish_log.append((text, kwargs))
            super().finish(text, **kwargs)

    return RecordingProgress


def make_runners(**overrides):
    runners = {name: FakeRunner(name) for name in ("codex", "cursor", "claude")}
    runners.update(overrides)
    return runners


def make_bridge(config: BridgeConfig, runners=None, approvals=None):
    runners = runners or make_runners()
    lark = FakeLark()
    store = Store(config.db_path)
    store.db.execute("PRAGMA synchronous = OFF")  # tests only: skip fsync per transaction
    unittest.addModuleCleanup(store.close)
    bridge = Bridge(config, store, runners, lark, approvals)
    bridge.retry_delay_seconds = 0
    bridge.claude_agents = lambda: {}  # never run the real `claude agents --json`
    return bridge, runners, lark


BASE_EVENT = {
    "type": "im.message.receive_v1",
    "chat_id": "oc_chat",
    "sender_id": "ou_user",
    "sender_type": "user",
    "mentions": [{"id": "ou_bot"}],
}
NAMED_MENTIONS = [{"id": {"open_id": "ou_bot"}, "key": "@_user_1", "name": "Feishu CLI"}]


def message(message_id: str, content: str, **extra) -> dict:
    return {**BASE_EVENT, "message_id": message_id, "content": content, **extra}


def run_in_thread(target, *args) -> threading.Thread:
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


def bridge_notice(ahead: int) -> str:
    return f"⏳ 已排队（前面还有 {ahead} 个），当前任务完成后自动处理；@我 `/stop` 可中止当前任务。"


class DispatcherTarget:
    def __init__(self, barrier: threading.Barrier | None = None) -> None:
        self.barrier = barrier
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.events = []
        self.done = threading.Event()

    def accepts(self, event) -> bool:
        return True

    def is_control(self, event) -> bool:
        return False

    def notify_queued(self, event, ahead) -> None:
        pass

    def handle_event(self, event) -> None:
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.events.append(event["message_id"])
        try:
            if self.barrier:
                self.barrier.wait(timeout=3)
            time.sleep(0.02)
        finally:
            with self.lock:
                self.active -= 1
                if self.active == 0:
                    self.done.set()


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_split_text_prefers_line_boundaries(self) -> None:
        self.assertEqual(split_text("第一行\n第二行", 4), ["第一行", "第二行"])

    def test_first_message_creates_session_and_duplicate_is_ignored(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        event = message("om_root", "检查这个目录")
        bridge.handle_event(event)
        bridge.handle_event(event)
        self.assertEqual(len(runners["codex"].requests), 1)
        request = runners["codex"].requests[0]
        self.assertEqual((request.thread_id, request.access, request.folder), ("", "write", self.folder))
        self.assertIn("检查这个目录", request.prompt)
        self.assertIsNotNone(request.cancel)
        status = lark.replies[0]
        self.assertIn("运行中", status[1])
        self.assertIn("codex", status[1])
        self.assertNotIn("默认模型", status[1])
        # The answer is a new reply (Feishu notifies) that mentions the sender.
        # Below it, the terminal command that continues the session.
        resume = f"本地继续：`cd {self.folder} && codex --resume codex-thread-1`"
        self.assertEqual(lark.replies[-1][1:], (f"{OWNER_MENTION} started\n\n{resume}", "final-om_root-0"))
        session = bridge.store.get_session("oc_chat:om_root")
        self.assertEqual((session.thread_id, session.agent, session.profile), ("codex-thread-1", "codex", "codex"))
        self.assertEqual(bridge.store.message_status("om_root"), "completed")
        self.assertEqual([item[1] for item in lark.reactions], ["OnIt", "DONE"])

    def test_steps_and_summary_reach_the_status_message(self) -> None:
        bridge, _, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(message("om_root", "开始"))
        final_status = lark.edits[-1][1]
        self.assertEqual(lark.edits[-1][0], "reply-1")
        self.assertIn("完成", final_status)
        self.assertIn("1 步", final_status)
        self.assertIn("$0.42 · 12 轮", final_status)
        self.assertIn("Bash: ls", final_status)

    def test_summary_formats_cost_and_turns(self) -> None:
        self.assertEqual(Bridge._summary(AgentResult("t", "x", cost_usd=0.4249, turns=3)), "$0.42 · 3 轮")
        self.assertEqual(Bridge._summary(AgentResult("t", "x", cost_usd=0.0042)), "$0.004")
        self.assertEqual(Bridge._summary(AgentResult("t", "x")), "")

    def test_title_omits_missing_or_repeated_model(self) -> None:
        self.assertEqual(Bridge._title(AgentProfile("codex", "codex"), ""), "codex")
        self.assertEqual(Bridge._title(AgentProfile("haiku", "claude", "haiku"), "haiku"), "haiku")
        self.assertEqual(Bridge._title(AgentProfile("fast", "cursor"), "composer-2.5"), "fast · composer-2.5")

    def test_live_status_message_renders_steps_and_text(self) -> None:
        release = threading.Event()

        def slow(request, hooks):
            hooks.on_step("Edit: README.md")
            hooks.on_text("正在修改 README")
            release.wait(3)

        runners = make_runners(codex=FakeRunner("codex", [slow]))
        bridge, _, lark = make_bridge(make_config(self.folder, stream_update_interval_seconds=0.01), runners)
        # Feishu edits are spaced out (>= 1 s); run the status clock 100x faster.
        bridge.progress_factory = lambda *args, **kwargs: ProgressReply(
            *args, clock=lambda: time.monotonic() * 100, **kwargs
        )
        worker = run_in_thread(bridge.handle_event, message("om_root", "改 README"))
        with lark.changed:
            self.assertTrue(lark.changed.wait_for(lambda: any("正在修改 README" in e[1] for e in lark.edits), 3))
        live = next(text for _, text in lark.edits if "正在修改 README" in text)
        self.assertIn("运行中", live)
        self.assertIn("Edit: README.md", live)
        release.set()
        worker.join(3)

    def test_failure_offers_the_resume_command_once_the_session_exists(self) -> None:
        def fail_after_session(request, hooks):
            hooks.on_session("codex-t9")
            raise RuntimeError("boom")

        runners = make_runners(codex=FakeRunner("codex", [RuntimeError("early"), fail_after_session]))
        bridge, _, lark = make_bridge(make_config(self.folder), runners)
        with self.assertLogs("feishu_bridge.bridge.runs", "WARNING"):
            bridge.handle_event(message("om_root", "第一次"))
        self.assertIn("处理失败：early", lark.replies[-1][1])
        self.assertNotIn("本地继续", lark.replies[-1][1])  # no session yet: nothing to continue
        with self.assertLogs("feishu_bridge.bridge.runs", "WARNING"):
            bridge.handle_event(message("om_root2", "第二次", root_id="om_root"))
        self.assertIn("处理失败：boom", lark.replies[-1][1])
        self.assertIn(f"本地继续：`cd {self.folder} && codex --resume codex-t9`", lark.replies[-1][1])

    def test_thread_messages_resume_same_session(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_reply", "继续", root_id="om_root", thread_id="omt_root"))
        requests = runners["codex"].requests
        self.assertEqual([request.thread_id for request in requests], ["", "codex-thread-1"])
        self.assertTrue(requests[1].prompt.startswith("继续当前 session"))
        self.assertEqual(lark.replies[-1][1].split("\n\n")[0], f"{OWNER_MENTION} resumed")

    def test_message_without_bot_mention_is_ignored(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(
            {"message_id": "om_plain", "chat_id": "oc_chat", "sender_id": "ou_user", "content": "没有@机器人"}
        )
        self.assertFalse(runners["codex"].requests)
        self.assertFalse(lark.replies)

    def test_leading_bot_mention_is_stripped_from_prompt_and_commands(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(message("om_root", "@Feishu CLI 帮我看看 README", mentions=NAMED_MENTIONS))
        prompt = runners["codex"].requests[0].prompt
        self.assertTrue(prompt.endswith("\n\n帮我看看 README"))
        self.assertNotIn("@Feishu CLI", prompt)
        self.assertIsNone(bridge.store.get_pending_request("oc_chat:om_root"))
        bridge.handle_event(message("om_status", "@Feishu CLI /status", root_id="om_root", mentions=NAMED_MENTIONS))
        self.assertIn("会话：`codex-thread-1`", lark.replies[-1][1])
        # A leading mention of somebody else is part of the request.
        bridge.handle_event(message("om_other", "@张三 /status", root_id="om_root", mentions=NAMED_MENTIONS))
        self.assertIn("@张三 /status", runners["codex"].requests[-1].prompt)

    def bot_event(self, message_id, content, sender_id="ou_aindy", **extra):
        return message(message_id, content, sender_id=sender_id, sender_type="bot", **extra)

    def test_other_bots_are_answered_only_where_the_folder_admits_them(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        self.assertFalse(bridge.accepts(self.bot_event("om_b0", "看看这条")))  # no `bots`: ignored
        binding = FolderBinding(self.folder, "oc_chat", frozenset({"ou_user"}), bots=frozenset({"ou_aindy"}))
        bridge, runners, lark = make_bridge(make_config(self.folder, bindings=(binding,)))
        self.assertFalse(bridge.accepts(self.bot_event("om_b1", "别的机器人", sender_id="ou_millo")))
        self.assertFalse(bridge.accepts(self.bot_event("om_b2", "我自己", sender_id="ou_bot")))
        bridge.handle_event(self.bot_event("om_b3", "帮我看第三版"))
        self.assertIn("帮我看第三版", runners["codex"].requests[0].prompt)
        answer = lark.replies[-1][1]
        self.assertNotIn("<at", answer)  # an @ would invite the bot to answer back
        # Without an @ of this bot, a bot's reply in the topic is not a request, unlike a member's.
        self.assertFalse(bridge.accepts(self.bot_event("om_b4", "收到", root_id="om_b3", mentions=[])))
        self.assertTrue(bridge.accepts(message("om_u1", "继续", root_id="om_b3", mentions=[])))
        self.assertFalse(bridge.accepts(self.bot_event("om_b5", "私聊", chat_type="p2p")))

    def test_writers_all_lets_admitted_bots_write(self) -> None:
        binding = FolderBinding(
            self.folder, "oc_chat", frozenset(), writers=frozenset({ALL_MEMBERS}), bots=frozenset({ALL_MEMBERS})
        )
        bridge, runners, _ = make_bridge(make_config(self.folder, bindings=(binding,), disable_agent_sandbox=True))
        bridge.handle_event(self.bot_event("om_b1", "改一下文档"))
        self.assertEqual(runners["codex"].requests[0].access, "write")

    def test_a_topic_takes_a_few_bot_messages_an_hour(self) -> None:
        binding = FolderBinding(self.folder, "oc_chat", frozenset(), bots=frozenset({ALL_MEMBERS}))
        bridge, runners, lark = make_bridge(make_config(self.folder, bindings=(binding,)))
        bridge.handle_event(self.bot_event("om_root", "第一条"))
        for index in range(1, BOT_MESSAGES_PER_HOUR):
            bridge.handle_event(self.bot_event(f"om_b{index}", f"第 {index + 1} 条", root_id="om_root"))
        self.assertEqual(len(runners["codex"].requests), BOT_MESSAGES_PER_HOUR)
        replies = len(lark.replies)
        with self.assertLogs("feishu_bridge.bridge", "WARNING"):
            bridge.handle_event(self.bot_event("om_over", "再来", root_id="om_root"))
        self.assertEqual(len(runners["codex"].requests), BOT_MESSAGES_PER_HOUR)
        self.assertEqual(len(lark.replies), replies)  # silently: an answer would keep the bots going
        bridge.handle_event(message("om_user", "我来问", root_id="om_root"))  # members are not limited
        self.assertEqual(len(runners["codex"].requests), BOT_MESSAGES_PER_HOUR + 1)
        bridge.handle_event(self.bot_event("om_new", "新话题"))  # the limit is per topic
        self.assertEqual(len(runners["codex"].requests), BOT_MESSAGES_PER_HOUR + 2)

    def test_bare_mention_shows_help(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(message("om_root", "@Feishu CLI", mentions=NAMED_MENTIONS))
        self.assertFalse(runners["codex"].requests)
        self.assertIn("/stop", lark.replies[-1][1])

    def test_help_is_a_single_direct_reply(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(message("om_help", "/help"))
        bridge.handle_event(message("om_help", "/help"))
        self.assertEqual(len(lark.replies), 1)
        for command in (
            "/status",
            "/stop",
            "/ok",
            "/use",
            "/model",
            "/profiles",
            "/retry",
            "/bind",
            "/sessions",
            "/follow",
        ):
            self.assertIn(command, lark.replies[0][1])
        self.assertFalse(lark.reactions)
        self.assertFalse(runners["codex"].requests)
        self.assertEqual(bridge.store.message_status("om_help"), "completed")

    def test_other_sender_is_read_only(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder, write_senders=frozenset({"ou_owner"})))
        bridge.handle_event(message("om_read", "读取文件", sender_id="ou_other"))
        self.assertEqual(runners["codex"].requests[0].access, "readonly")
        self.assertIn("只能读取", runners["codex"].requests[0].prompt)
        self.assertEqual([item[1] for item in lark.reactions], ["OnIt", "DONE"])

    def test_readonly_codex_refused_without_sandbox_but_claude_allowed(self) -> None:
        config = make_config(self.folder, disable_agent_sandbox=True)
        bridge, runners, lark = make_bridge(config)
        bridge.handle_event(message("om_read", "读取文件", sender_id="ou_other"))
        self.assertFalse(runners["codex"].requests)
        self.assertIn("沙箱已关闭", lark.replies[-1][1])
        self.assertIn("/use claude", lark.replies[-1][1])
        self.assertEqual(len(lark.replies), 1)  # refused before any status message
        self.assertIsNone(bridge.store.get_pending_request("oc_chat:om_read"))
        self.assertEqual(lark.reactions[-1][1], "No")

        config = make_config(
            self.folder, default_profile="claude", disable_agent_sandbox=True, db_path=self.folder / "b.sqlite3"
        )
        bridge, runners, lark = make_bridge(config)
        bridge.handle_event(message("om_read2", "读取文件", sender_id="ou_other"))
        self.assertEqual(runners["claude"].requests[0].access, "readonly")

    def test_failed_request_is_replayed_by_retry(self) -> None:
        runner = FakeRunner("codex", [RuntimeError("Selected model is at capacity")])
        bridge, _, lark = make_bridge(make_config(self.folder), make_runners(codex=runner))
        first = message("om_first", "原始命令", root_id="om_topic")
        bridge.handle_event(first)
        failure = lark.replies[-1][1]
        self.assertTrue(failure.startswith(f"{OWNER_MENTION} 处理失败：Selected model is at capacity"))
        self.assertIn("@我 `/retry` 重试", failure)
        self.assertIn("失败", lark.edits[-1][1])
        self.assertEqual(bridge.store.message_status("om_first"), "failed")
        bridge.handle_event({**first, "message_id": "om_retry", "content": "@Feishu CLI 重试"})
        self.assertEqual(len(runner.requests), 2)
        self.assertIn("原始命令", runner.requests[-1].prompt)
        self.assertIsNone(bridge.store.get_pending_request("oc_chat:om_topic"))

    def test_retry_without_pending_request_reports_error(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(message("om_retry", "重试"))
        self.assertFalse(runners["codex"].requests)
        self.assertIn("没有可重试", lark.replies[-1][1])
        self.assertEqual(lark.reactions[-1][1], "No")

    def test_failure_uses_no_reaction(self) -> None:
        runners = make_runners(codex=FakeRunner("codex", [RuntimeError("失败测试")]))
        bridge, _, lark = make_bridge(make_config(self.folder), runners)
        bridge.handle_event(message("om_fail", "失败"))
        self.assertEqual([item[1] for item in lark.reactions], ["OnIt", "No"])

    def test_transient_error_retries_once_and_resumes(self) -> None:
        def drop_after_session(request, hooks):
            hooks.on_session("thread-t1")
            raise TransientAgentError("stream disconnected")

        instances = []
        runner = FakeRunner("codex", [drop_after_session])
        bridge, _, lark = make_bridge(make_config(self.folder), make_runners(codex=runner))
        bridge.progress_factory = recording_progress(instances)
        bridge.handle_event(message("om_root", "开始"))
        self.assertEqual([request.thread_id for request in runner.requests], ["", "thread-t1"])
        self.assertTrue(runner.requests[1].prompt.startswith("继续当前 session"))
        self.assertEqual(instances[0].status_log, ["模型繁忙或连接中断，0 秒后自动重试…", ""])
        self.assertEqual(instances[0].finish_log[0][1]["outcome"], "done")
        self.assertEqual(lark.replies[-1][1].split("\n\n")[0], f"{OWNER_MENTION} resumed")
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").thread_id, "thread-t1")

    def test_second_transient_error_fails(self) -> None:
        runner = FakeRunner("codex", [TransientAgentError("overloaded"), TransientAgentError("overloaded")])
        bridge, _, lark = make_bridge(make_config(self.folder), make_runners(codex=runner))
        bridge.handle_event(message("om_root", "开始"))
        self.assertEqual(len(runner.requests), 2)
        self.assertIn("处理失败：overloaded", lark.replies[-1][1])
        self.assertEqual(bridge.store.message_status("om_root"), "failed")

    def test_retry_wait_is_cancel_aware(self) -> None:
        instances = []
        runner = FakeRunner("codex", [TransientAgentError("overloaded")])
        bridge, _, lark = make_bridge(make_config(self.folder), make_runners(codex=runner))
        bridge.retry_delay_seconds = 30
        bridge.progress_factory = recording_progress(instances)
        worker = run_in_thread(bridge.handle_event, message("om_root", "开始"))
        deadline = time.monotonic() + 3
        while not (instances and instances[0].status_log) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn("30 秒后自动重试", instances[0].status_log[0])
        bridge.handle_event(message("om_stop", "/stop", root_id="om_root"))
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(runner.requests), 1)
        self.assertEqual(instances[0].finish_log[0][1]["outcome"], "stopped")
        self.assertEqual(bridge.store.message_status("om_root"), "stopped")

    def test_cancelled_run_is_reported_as_stopped(self) -> None:
        runner = FakeRunner("codex", [AgentCancelled("cancelled")])
        bridge, _, lark = make_bridge(make_config(self.folder), make_runners(codex=runner))
        bridge.handle_event(message("om_root", "开始"))
        self.assertIn("已停止", lark.edits[-1][1])
        self.assertTrue(lark.replies[-1][1].startswith(f"{OWNER_MENTION} 已停止。"))
        self.assertIn("/retry", lark.replies[-1][1])
        self.assertEqual(lark.reactions[-1][1], "No")
        self.assertEqual(bridge.store.message_status("om_root"), "stopped")
        self.assertFalse(bridge.store.claim_message("om_root"))

    def test_shutdown_stops_running_task(self) -> None:
        started = threading.Event()

        def block(request, hooks):
            started.set()
            if request.cancel.wait(3):
                raise AgentCancelled("cancelled")

        runner = FakeRunner("codex", [block])
        bridge, _, lark = make_bridge(make_config(self.folder), make_runners(codex=runner))
        worker = run_in_thread(bridge.handle_event, message("om_root", "开始"))
        self.assertTrue(started.wait(3))
        bridge.cancel_all()
        worker.join(3)
        self.assertIn("服务重启", lark.replies[-1][1])

    def test_stop_by_task_sender_and_refusal_for_others(self) -> None:
        started = threading.Event()

        def block(request, hooks):
            started.set()
            if request.cancel.wait(5):
                raise AgentCancelled("cancelled")

        runner = FakeRunner("codex", [block])
        config = make_config(self.folder, write_senders=frozenset({"ou_owner"}))
        bridge, _, lark = make_bridge(config, make_runners(codex=runner))
        worker = run_in_thread(bridge.handle_event, message("om_root", "开始", sender_id="ou_reader"))
        self.assertTrue(started.wait(3))
        bridge.handle_event(message("om_stop1", "/stop", root_id="om_root", sender_id="ou_stranger"))
        self.assertIn("只有 owner 或任务发起人", lark.replies[-1][1])
        self.assertIn("oc_chat:om_root", bridge.running)
        bridge.handle_event(message("om_stop2", "/stop", root_id="om_root", sender_id="ou_reader"))
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("oc_chat:om_root", bridge.running)
        self.assertEqual(bridge.store.message_status("om_root"), "stopped")
        bridge.handle_event(message("om_stop3", "/stop", root_id="om_root"))
        self.assertIn("没有运行中的任务", lark.replies[-1][1])

    def test_status_reports_session_access_and_resume_command(self) -> None:
        config = make_config(self.folder, disable_agent_sandbox=True)
        bridge, _, lark = make_bridge(config)
        bridge.handle_event(message("om_s1", "/status", root_id="om_root"))
        status = lark.replies[-1][1]
        self.assertIn("**codex** · codex · 默认模型", status)
        self.assertTrue(status.startswith("**codex** · codex · 默认模型\n\n- 会话：未开始\n"))
        self.assertIn("- 你的权限：可写", status)
        self.assertIn("- 任务：空闲", status)
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_s2", "/status", root_id="om_root", sender_id="ou_other"))
        status = lark.replies[-1][1]
        self.assertIn("- 会话：`codex-thread-1`", status)
        self.assertIn("你的权限：只读（沙箱已关闭", status)
        self.assertIn(f"本地继续：`cd {self.folder} && codex --resume codex-thread-1`", status)

    def test_stop_and_status_bypass_busy_workers(self) -> None:
        started = threading.Event()

        def block(request, hooks):
            hooks.on_step("Bash: pytest -q")
            started.set()
            if request.cancel.wait(5):
                raise AgentCancelled("cancelled")
            return AgentResult("unused", "not stopped")

        runner = FakeRunner("codex", [block])
        bridge, _, lark = make_bridge(make_config(self.folder), make_runners(codex=runner))
        dispatcher = EventDispatcher(bridge, max_workers=1)
        try:
            dispatcher.submit(message("om_run", "长任务"))
            self.assertTrue(started.wait(3))
            dispatcher.submit(message("om_other", "另一个话题"))  # waits for the only worker
            dispatcher.submit(message("om_queued", "排队的请求", root_id="om_run"))
            with lark.changed:  # a ⏳ reaction instead of a notice message
                self.assertTrue(lark.changed.wait_for(lambda: ("om_queued", "OneSecond") in lark.reacted(), 3))
            dispatcher.submit(message("om_status", "/status", root_id="om_run"))
            status = lark.wait_for_reply("任务：运行中")
            self.assertIn("2 步", status)
            self.assertIn("最近：`Bash: pytest -q`", status)
            self.assertIn("排队：1 条", status)
            dispatcher.submit(message("om_stop", "/stop", root_id="om_run"))
            lark.wait_for_reply("正在停止")
            lark.wait_for_reply("已停止。")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and {
                bridge.store.message_status(mid) for mid in ("om_queued", "om_other")
            } != {"completed"}:
                time.sleep(0.01)
        finally:
            dispatcher.shutdown()
        self.assertEqual(bridge.store.message_status("om_run"), "stopped")
        self.assertEqual(bridge.store.message_status("om_queued"), "completed")
        self.assertEqual(bridge.store.message_status("om_other"), "completed")
        self.assertFalse([text for text in lark.texts() if "已排队" in text])
        queued = [rid for mid, emoji, rid in lark.reactions if (mid, emoji) == ("om_queued", "OneSecond")]
        self.assertIn(("om_queued", queued[0]), lark.removed)  # dropped once its turn came
        self.assertIn(("om_queued", "DONE"), lark.reacted())

    def test_queued_messages_get_a_reaction_once_and_known_messages_none(self) -> None:
        bridge, _, lark = make_bridge(make_config(self.folder))
        bridge.notify_queued(message("om_new", "请求"), 2)
        bridge.notify_queued(message("om_new", "请求"), 2)  # redelivered
        self.assertEqual(lark.reacted(), [("om_new", "OneSecond")])
        bridge.store.claim_message("om_seen")
        bridge.notify_queued(message("om_seen", "请求"), 1)
        self.assertEqual(lark.reacted(), [("om_new", "OneSecond")])
        self.assertEqual(lark.replies, [])

    def test_queued_notice_is_the_fallback_when_reactions_fail(self) -> None:
        bridge, _, lark = make_bridge(make_config(self.folder))

        def refuse(message_id, emoji_type):
            raise RuntimeError("no reactions")

        lark.add_reaction = refuse
        with self.assertLogs("feishu_bridge.bridge.core", "WARNING"):
            bridge.notify_queued(message("om_new", "请求"), 2)
        self.assertEqual(lark.replies[-1][1:], (bridge_notice(2), "queued-om_new"))

    def test_approval_flow_with_ok_and_no(self) -> None:
        broker = FakeBroker()
        decisions = []

        def needs_approval(request, hooks):
            decisions.append(broker.ask(request.approval, "Bash: rm -rf build"))

        runner = FakeRunner("claude", [needs_approval, needs_approval])
        config = make_config(self.folder, default_profile="claude", approvals=True)
        bridge, _, lark = make_bridge(config, make_runners(claude=runner), approvals=broker)
        instances = []
        bridge.progress_factory = recording_progress(instances)

        worker = run_in_thread(bridge.handle_event, message("om_root", "清理构建目录"))
        ask = lark.wait_for_reply("需要批准")
        self.assertEqual(ask, f"{OWNER_MENTION} 🔐 需要批准：`Bash: rm -rf build`\n\n@我 `/ok` 允许，`/no` 拒绝")
        self.assertEqual(instances[0].status_log[-1], "等待批准：Bash: rm -rf build")
        self.assertEqual((runner.requests[0].access, runner.requests[0].approval is not None), ("ask", True))
        bridge.handle_event(message("om_status", "/status", root_id="om_root"))
        self.assertIn("待批准：`Bash: rm -rf build`", lark.replies[-1][1])
        bridge.handle_event(message("om_ok_other", "/ok", root_id="om_root", sender_id="ou_other"))
        self.assertIn("只有 owner", lark.replies[-1][1])
        bridge.handle_event(message("om_ok", "/approve", root_id="om_root"))
        self.assertEqual(lark.replies[-1][1], "✅ 已允许：`Bash: rm -rf build`")
        worker.join(3)
        self.assertEqual(decisions, [(True, "")])
        self.assertEqual(instances[0].status_log[-1], "")
        self.assertEqual(len(broker.closed), 1)

        worker = run_in_thread(bridge.handle_event, message("om_next", "再清理一次", root_id="om_root"))
        lark.wait_for_reply("需要批准", count=2)
        bridge.handle_event(message("om_no", "/no 太危险", root_id="om_root"))
        self.assertEqual(lark.replies[-1][1], "🚫 已拒绝：`Bash: rm -rf build`（太危险）")
        worker.join(3)
        self.assertEqual(decisions[-1], (False, "太危险"))
        bridge.handle_event(message("om_ok_none", "/ok", root_id="om_root"))
        self.assertIn("没有待批准", lark.replies[-1][1])
        keys = [key for _, text, key in lark.replies if "需要批准" in text]
        self.assertEqual(len(keys), 2)
        self.assertRegex(keys[0], r"^approval-om_root-[0-9a-f]{8}-\d+$")
        self.assertNotEqual(keys[0].split("-")[2], keys[1].split("-")[2])  # per-run nonce

    def test_member_docs_give_members_document_tools(self) -> None:
        broker = FakeBroker()
        decisions = []

        def edits_owner_doc(request, hooks):
            decisions.append(broker.ask(request.approval, "修改主人的文档《计划》（append）"))

        runner = FakeRunner("claude", [edits_owner_doc])
        docs_folder = (FolderBinding(self.folder, "oc_chat", frozenset(), member_docs=True),)
        config = make_config(self.folder, default_profile="claude", bindings=docs_folder)
        bridge, _, lark = make_bridge(config, make_runners(claude=runner), approvals=broker)

        worker = run_in_thread(bridge.handle_event, message("om_member", "在计划文档末尾加一段", sender_id="ou_other"))
        ask = lark.wait_for_reply("需要批准")
        member = runner.requests[0]
        self.assertEqual((member.access, member.docs), ("readonly", DocAccess("ou_other", ("ou_user",), "lark-cli")))
        self.assertIsNotNone(member.approval)
        self.assertIn("feishu_docs", member.prompt)
        self.assertEqual(
            ask,
            f"{OWNER_MENTION} {mention('ou_other')} 的任务 🔐 需要批准：`修改主人的文档《计划》（append）`"
            "\n\n@我 `/ok` 允许，`/no` 拒绝",
        )
        bridge.handle_event(message("om_ok_member", "/ok", root_id="om_member", sender_id="ou_other"))
        self.assertIn("只有 owner", lark.replies[-1][1])  # a member cannot approve their own request
        bridge.handle_event(message("om_ok", "/ok", root_id="om_member"))
        worker.join(3)
        self.assertEqual(decisions, [(True, "")])

        bridge.handle_event(message("om_owner", "整理一下", sender_id="ou_user"))
        owner = runner.requests[-1]
        self.assertEqual((owner.access, owner.docs), ("write", None))

    def test_members_get_no_document_tools_without_member_docs(self) -> None:
        bridge, runners, _ = make_bridge(make_config(self.folder, default_profile="claude"), approvals=FakeBroker())
        bridge.handle_event(message("om_member", "读一下文档", sender_id="ou_other"))
        request = runners["claude"].requests[0]
        self.assertEqual((request.access, request.docs, request.approval), ("readonly", None, None))
        self.assertNotIn("feishu_docs", request.prompt)

    def test_expired_approval_clears_status_on_next_step(self) -> None:
        broker = FakeBroker()

        def times_out(request, hooks):
            self.assertEqual(broker.ask(request.approval, "Bash: make clean", timeout=0.05), (False, "timeout"))
            hooks.on_step("Read: Makefile")

        runner = FakeRunner("claude", [times_out])
        config = make_config(self.folder, default_profile="claude", approvals=True)
        bridge, _, _ = make_bridge(config, make_runners(claude=runner), approvals=broker)
        instances = []
        bridge.progress_factory = recording_progress(instances)
        bridge.handle_event(message("om_root", "清理"))
        self.assertEqual(instances[0].status_log, ["等待批准：Bash: make clean", ""])

    def test_status_progress_comes_from_run_tracking(self) -> None:
        class PausedProgress(ProgressReply):
            def step(self, label: str) -> None:  # the status message stopped updating (edit cap)
                pass

        started = threading.Event()

        def block(request, hooks):
            hooks.on_step("Edit: app.py")
            started.set()
            if request.cancel.wait(3):
                raise AgentCancelled("cancelled")

        runner = FakeRunner("codex", [block])
        bridge, _, lark = make_bridge(make_config(self.folder), make_runners(codex=runner))
        bridge.progress_factory = PausedProgress
        worker = run_in_thread(bridge.handle_event, message("om_root", "改代码"))
        self.assertTrue(started.wait(3))
        bridge.handle_event(message("om_status", "/status", root_id="om_root"))
        self.assertIn("2 步 · 最近：`Edit: app.py`", lark.replies[-1][1])
        bridge.handle_event(message("om_stop", "/stop", root_id="om_root"))
        worker.join(3)

    def test_undelivered_answer_keeps_retry_and_logs_text(self) -> None:
        class FlakyLark(FakeLark):
            fail_final = True

            def reply(self, message_id, text, idempotency_key):
                if self.fail_final and idempotency_key.startswith("final-"):
                    raise RuntimeError("network down")
                return super().reply(message_id, text, idempotency_key)

        bridge, runners, _ = make_bridge(make_config(self.folder))
        lark = bridge.lark = FlakyLark()
        with self.assertLogs("feishu_bridge.bridge", "WARNING") as logs:
            bridge.handle_event(message("om_root", "开始"))
        self.assertTrue(any("started" in record.getMessage() for record in logs.records))  # full answer text
        notice = lark.replies[-1]
        self.assertEqual(notice[2], "undelivered-om_root")
        self.assertIn("结果已生成，但发送到飞书失败", notice[1])
        self.assertIn("`/retry`", notice[1])
        self.assertFalse(any("处理失败" in text for text in lark.texts()))
        self.assertEqual(bridge.store.message_status("om_root"), "failed")
        self.assertEqual(lark.reactions[-1][1], "No")
        self.assertEqual(bridge.store.get_pending_request("oc_chat:om_root").prompt, "开始")
        lark.fail_final = False
        bridge.handle_event(message("om_retry", "/retry", root_id="om_root"))
        self.assertEqual(runners["codex"].requests[-1].thread_id, "codex-thread-1")
        self.assertIsNone(bridge.store.get_pending_request("oc_chat:om_root"))

    def test_access_levels(self) -> None:
        broker = FakeBroker()
        config = make_config(self.folder, approvals=True)
        bridge, _, _ = make_bridge(config, approvals=broker)
        owner = bridge._incoming(message("om_1", "x"))
        reader = bridge._incoming(message("om_2", "x", sender_id="ou_other"))
        self.assertEqual(bridge.access_for(owner, "claude"), "ask")
        self.assertEqual(bridge.access_for(owner, "codex"), "write")
        self.assertEqual(bridge.access_for(reader, "claude"), "readonly")
        bridge.approvals = None  # approvals configured but the broker failed to start: fail closed
        self.assertEqual(bridge.access_for(owner, "claude"), "readonly")
        self.assertEqual(bridge.access_for(owner, "codex"), "write")
        bridge.config = make_config(self.folder, approvals=True, default_profile="claude")
        bridge.handle_event(message("om_status", "/status", root_id="om_x"))
        self.assertIn("你的权限：只读（审批服务不可用）", bridge.lark.replies[-1][1])
        bridge.approvals = broker
        bridge.config = make_config(
            self.folder, approvals=True, bindings=(FolderBinding(self.folder, "oc_chat", frozenset(), False),)
        )
        self.assertEqual(bridge.access_for(bridge._incoming(message("om_3", "x")), "claude"), "write")

    def test_folder_writers_write_only_in_their_chat(self) -> None:
        other = self.folder / "other"
        other.mkdir()
        bindings = (
            FolderBinding(self.folder, "oc_chat", frozenset(), writers=frozenset({"ou_writer"})),
            FolderBinding(other, "oc_other", frozenset()),
        )
        bridge, runners, lark = make_bridge(make_config(self.folder, bindings=bindings))
        bridge.handle_event(message("om_1", "改一下 README", sender_id="ou_writer"))
        self.assertEqual(runners["codex"].requests[-1].access, "write")
        bridge.handle_event(message("om_2", "改一下 README", sender_id="ou_writer", chat_id="oc_other"))
        self.assertEqual(runners["codex"].requests[-1].access, "readonly")  # not a writer there
        bridge.handle_event(message("om_3", "/model opus", sender_id="ou_writer", root_id="om_1"))
        self.assertIn("只有 owner 可以切换模型", lark.replies[-1][1])  # owner commands stay owner-only
        writer = bridge._incoming(message("om_4", "x", sender_id="ou_writer"))
        bridge.config = make_config(self.folder, bindings=bindings, approvals=True)
        bridge.approvals = FakeBroker()
        self.assertEqual(bridge.access_for(writer, "claude"), "ask")  # an owner approves, as for owners

    def test_all_members_writers_write_in_their_chat(self) -> None:
        other = self.folder / "other"
        other.mkdir()
        bindings = (
            FolderBinding(self.folder, "oc_chat", frozenset(), writers=frozenset({"*"})),
            FolderBinding(other, "oc_other", frozenset()),
        )
        bridge, runners, lark = make_bridge(make_config(self.folder, bindings=bindings))
        bridge.handle_event(message("om_1", "改一下 README", sender_id="ou_anyone"))
        self.assertEqual(runners["codex"].requests[-1].access, "write")
        bridge.handle_event(message("om_2", "改一下 README", sender_id="ou_anyone", chat_id="oc_other"))
        self.assertEqual(runners["codex"].requests[-1].access, "readonly")
        bridge.handle_event(message("om_3", "/model opus", sender_id="ou_anyone", root_id="om_1"))
        self.assertIn("只有 owner 可以切换模型", lark.replies[-1][1])

    def test_folder_profile_starts_its_chats_topics(self) -> None:
        other = self.folder / "other"
        other.mkdir()
        config = make_config(
            self.folder,
            profiles=(*BUILTINS, AgentProfile("astra", agent="codex", model="gpt-astra")),
            default_profile="claude",
            bindings=(
                FolderBinding(self.folder, "oc_chat", frozenset(), profile="astra"),
                FolderBinding(other, "oc_other", frozenset()),
            ),
        )
        bridge, runners, lark = make_bridge(config)
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_reply", "继续", root_id="om_root"))
        requests = runners["codex"].requests
        self.assertEqual([request.model for request in requests], ["gpt-astra", "gpt-astra"])
        self.assertEqual([request.thread_id for request in requests], ["", "codex-thread-1"])
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").profile, "astra")
        bridge.handle_event(message("om_status", "/status", root_id="om_new"))
        self.assertIn("astra", lark.replies[-1][1])
        bridge.handle_event(message("om_other", "开始", chat_id="oc_other"))
        self.assertEqual(len(runners["claude"].requests), 1)  # other chats keep the default profile
        self.assertEqual(len(runners["codex"].requests), 2)

    def test_profile_selects_agent_and_model(self) -> None:
        config = make_config(
            self.folder,
            profiles=(*BUILTINS, AgentProfile("cursor-fast", agent="cursor", model="composer-2.5")),
            default_profile="cursor-fast",
        )
        bridge, runners, lark = make_bridge(config)
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_reply", "继续", root_id="om_root"))
        self.assertFalse(runners["codex"].requests)
        requests = runners["cursor"].requests
        self.assertEqual([request.thread_id for request in requests], ["", "cursor-thread-1"])
        self.assertEqual([request.model for request in requests], ["composer-2.5", "composer-2.5"])
        self.assertIn("cursor-fast · composer-2.5", lark.replies[0][1])
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").agent, "cursor")

    def test_codex_profile_passes_model_and_provider(self) -> None:
        config = make_config(
            self.folder,
            profiles=(AgentProfile("custom", agent="codex", model="gpt-test", model_provider="custom"),),
            default_profile="custom",
        )
        bridge, runners, _ = make_bridge(config)
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_reply", "继续", root_id="om_root"))
        for request in runners["codex"].requests:
            self.assertEqual((request.model, request.model_provider), ("gpt-test", "custom"))

    def test_unknown_stored_profile_degrades_to_builtin(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.store.save_session(Session("oc_chat:om_root", str(self.folder), "oc_chat", "om_root", "old", "default"))
        bridge.handle_event(message("om_reply", "继续", root_id="om_root"))
        self.assertEqual(runners["codex"].requests[0].thread_id, "old")
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").profile, "codex")
        bridge.handle_event(message("om_status", "/status", root_id="om_root"))
        self.assertIn("**codex**", lark.replies[-1][1])

    def test_model_command_overrides_profile_model(self) -> None:
        config = make_config(
            self.folder, profiles=(*BUILTINS, AgentProfile("base", "codex", "gpt-base")), default_profile="base"
        )
        bridge, runners, lark = make_bridge(config)
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_model", "/model gpt-alt", root_id="om_root"))
        self.assertIn("已切换模型：gpt-alt", lark.replies[-1][1])
        self.assertEqual(lark.replies[-1][2], "command-om_model-0")
        bridge.handle_event(message("om_next", "继续", root_id="om_root"))
        request = runners["codex"].requests[-1]
        self.assertEqual((request.thread_id, request.model), ("codex-thread-1", "gpt-alt"))
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").model_override, "gpt-alt")
        bridge.handle_event(message("om_reset", "/model default", root_id="om_root"))
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").model_override, "")
        bridge.handle_event(message("om_show", "/model", root_id="om_root", sender_id="ou_other"))
        self.assertIn("当前模型：gpt-base", lark.replies[-1][1])

    def test_model_command_requires_owner(self) -> None:
        bridge, _, lark = make_bridge(make_config(self.folder, write_senders=frozenset({"ou_owner"})))
        bridge.handle_event(message("om_root", "开始", sender_id="ou_owner"))
        bridge.handle_event(message("om_model", "/model gpt-alt", root_id="om_root", sender_id="ou_other"))
        self.assertIn("只有 owner", lark.replies[-1][1])
        self.assertEqual(lark.reactions[-1][1], "No")
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").model_override, "")

    def test_model_and_use_before_first_message(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(message("om_model", "/model gpt-x", root_id="om_a"))
        self.assertIn("下一条消息将用它开始新 session", lark.replies[-1][1])
        session = bridge.store.get_session("oc_chat:om_a")
        self.assertEqual((session.thread_id, session.profile, session.model_override), ("", "codex", "gpt-x"))
        bridge.handle_event(message("om_status", "/status", root_id="om_a"))
        self.assertIn("会话：未开始", lark.replies[-1][1])
        self.assertIn("gpt-x", lark.replies[-1][1])
        bridge.handle_event(message("om_first", "开始", root_id="om_a"))
        request = runners["codex"].requests[-1]
        self.assertEqual((request.thread_id, request.model), ("", "gpt-x"))
        session = bridge.store.get_session("oc_chat:om_a")
        self.assertEqual((session.thread_id, session.model_override), ("codex-thread-1", "gpt-x"))

        bridge.handle_event(message("om_use", "/use cursor", root_id="om_b"))
        self.assertIn("已切换到 cursor", lark.replies[-1][1])
        self.assertEqual(len(runners["codex"].requests), 1)
        bridge.handle_event(message("om_b_first", "开始", root_id="om_b"))
        self.assertEqual(runners["cursor"].requests[-1].thread_id, "")
        session = bridge.store.get_session("oc_chat:om_b")
        self.assertEqual((session.agent, session.profile, session.thread_id), ("cursor", "cursor", "cursor-thread-1"))

    def test_profiles_command_with_leading_mention(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder))
        bridge.handle_event(message("om_list2", "@机器人 /profiles"))
        self.assertFalse(runners["codex"].requests)
        self.assertEqual(len(lark.replies), 1)
        self.assertIn("可用 profile", lark.replies[0][1])

    def test_profiles_command_lists_configuration(self) -> None:
        config = make_config(
            self.folder,
            profiles=(AgentProfile("default", agent="codex"), AgentProfile("cursor-fast", "cursor", "composer-2.5")),
            default_profile="default",
        )
        bridge, runners, lark = make_bridge(config)
        bridge.handle_event(message("om_list", "/profiles"))
        self.assertFalse(runners["codex"].requests)
        listing = lark.replies[-1][1]
        self.assertIn("- cursor-fast：cursor · composer-2.5", listing)
        self.assertIn("- default：codex（当前）", listing)
        self.assertIn("- claude：claude", listing)  # built-in added for every available agent

    def test_use_on_started_session_hands_off(self) -> None:
        config = make_config(
            self.folder,
            profiles=(
                AgentProfile("old", agent="codex", model="old-model", model_provider="old-provider"),
                AgentProfile("new", agent="cursor", model="new-model"),
            ),
            default_profile="old",
        )
        bridge, runners, lark = make_bridge(config)
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_migrate", "/migrate new", root_id="om_root"))
        session = bridge.store.get_session("oc_chat:om_root")
        self.assertEqual((session.profile, session.agent, session.thread_id), ("new", "cursor", "cursor-thread-1"))
        history = bridge.store.db.execute("SELECT profile, agent, codex_thread_id FROM session_history").fetchone()
        self.assertEqual(tuple(history), ("old", "codex", "codex-thread-1"))
        summary_request = runners["codex"].requests[-1]
        self.assertEqual(summary_request.thread_id, "codex-thread-1")
        self.assertEqual(summary_request.prompt, HANDOFF_PROMPT)
        self.assertEqual(summary_request.access, "readonly")
        self.assertEqual((summary_request.model, summary_request.model_provider), ("old-model", "old-provider"))
        start = runners["cursor"].requests[-1]
        self.assertEqual((start.thread_id, start.model, start.access), ("", "new-model", "readonly"))
        self.assertIn("交接摘要", start.prompt)
        self.assertIn("new · new-model", lark.replies[2][1])  # the migration's status message
        self.assertEqual(lark.replies[-1][1], f"{OWNER_MENTION} started")

    def test_handoff_access_without_sandbox(self) -> None:
        bridge, runners, _ = make_bridge(make_config(self.folder, disable_agent_sandbox=True))
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_use", "/use claude", root_id="om_root"))
        self.assertEqual(runners["codex"].requests[-1].access, "write")  # codex cannot be readonly here
        self.assertEqual(runners["claude"].requests[-1].access, "readonly")
        bridge.handle_event(message("om_back", "/use codex", root_id="om_root"))
        self.assertEqual(runners["claude"].requests[-1].access, "readonly")
        self.assertEqual(bridge.store.get_session("oc_chat:om_root").agent, "codex")

    def test_use_same_profile_and_owner_only(self) -> None:
        bridge, runners, lark = make_bridge(make_config(self.folder, write_senders=frozenset({"ou_owner"})))
        bridge.handle_event(message("om_root", "开始", sender_id="ou_owner"))
        bridge.handle_event(message("om_m1", "/use cursor", root_id="om_root", sender_id="ou_other"))
        self.assertIn("只有 owner", lark.replies[-1][1])
        self.assertEqual(lark.reactions[-1][1], "No")
        bridge.handle_event(message("om_m2", "/use codex", root_id="om_root", sender_id="ou_owner"))
        self.assertIn("已经使用", lark.replies[-1][1])
        bridge.handle_event(message("om_m3", "/use nope", root_id="om_root", sender_id="ou_owner"))
        self.assertIn("未知 profile", lark.replies[-1][1])
        self.assertEqual(len(runners["codex"].requests), 1)
        self.assertFalse(runners["cursor"].requests)


class ClaudeBindTests(unittest.TestCase):
    SESSION = "22222222-2222-4222-8222-222222222222"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.projects = self.folder / "claude-projects"
        self.bridge, self.runners, self.lark = make_bridge(make_config(self.folder))

    def transcript(self, session_id: str, cwd: Path | str) -> None:
        project = self.projects / "-some-project"
        project.mkdir(parents=True, exist_ok=True)
        records = [{"type": "summary", "summary": "x"}, {"type": "user", "cwd": str(cwd), "sessionId": session_id}]
        (project / f"{session_id}.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))

    def send(self, content: str, root_id: str = "topic") -> str:
        self.bridge.handle_event(message(f"om_{len(self.lark.replies)}", content, root_id=root_id))
        return self.lark.replies[-1][1]

    def test_bind_detects_claude_session_and_resumes_it(self) -> None:
        self.transcript(self.SESSION, self.folder)
        self.assertIn("已绑定 Claude 会话", self.send(f"/bind {self.SESSION}"))
        session = self.bridge.store.get_session("oc_chat:topic")
        self.assertEqual((session.agent, session.profile, session.thread_id), ("claude", "claude", self.SESSION))
        link = self.bridge.store.get_sync_link("oc_chat:topic")  # /bind claude also mirrors local turns
        self.assertTrue(link["enabled"])
        self.assertEqual(json.loads(link["state"])["agent"], "claude")
        self.send("继续")
        self.assertEqual(self.runners["claude"].requests[-1].thread_id, self.SESSION)
        self.assertIn("该会话已绑定其他话题", self.send(f"/bind claude {self.SESSION}", root_id="other"))

    def test_bind_rejects_other_directory_missing_and_bad_ids(self) -> None:
        self.transcript(self.SESSION, "/somewhere/else")
        self.assertIn("工作目录与本群绑定目录不一致", self.send(f"/bind claude {self.SESSION}"))
        missing = "33333333-3333-4333-8333-333333333333"
        self.assertIn("没有找到 Claude 会话", self.send(f"/bind claude {missing}"))
        self.assertIn("标准 UUID", self.send("/bind not-a-uuid"))
        self.assertIsNone(self.bridge.store.get_session("oc_chat:topic"))

    def test_bind_allowed_after_model_but_not_after_start(self) -> None:
        self.transcript(self.SESSION, self.folder)
        self.send("/model opus")
        self.assertIn("已绑定", self.send(f"/bind claude {self.SESSION}"))
        self.assertIn("已有会话", self.send(f"/bind claude {self.SESSION}"))


class DispatcherTests(unittest.TestCase):
    def test_different_topics_run_in_parallel(self) -> None:
        target = DispatcherTarget(threading.Barrier(2))
        dispatcher = EventDispatcher(target, 2)
        dispatcher.submit({"chat_id": "oc_one", "root_id": "om_one", "message_id": "om_one"})
        dispatcher.submit({"chat_id": "oc_two", "root_id": "om_two", "message_id": "om_two"})
        self.assertTrue(target.done.wait(3))
        dispatcher.shutdown()
        self.assertEqual(target.max_active, 2)

    def test_same_topic_is_fifo_serial(self) -> None:
        target = DispatcherTarget()
        dispatcher = EventDispatcher(target, 2)
        dispatcher.submit({"chat_id": "oc_one", "root_id": "om_one", "message_id": "first"})
        dispatcher.submit({"chat_id": "oc_one", "root_id": "om_one", "message_id": "second"})
        deadline = time.monotonic() + 3
        while len(target.events) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        dispatcher.shutdown()
        self.assertEqual(target.events, ["first", "second"])
        self.assertEqual(target.max_active, 1)

    def test_rejected_events_are_not_queued(self) -> None:
        target = DispatcherTarget()
        target.accepts = lambda event: False
        dispatcher = EventDispatcher(target, 1)
        dispatcher.submit({"chat_id": "oc_one", "root_id": "om_one", "message_id": "first"})
        dispatcher.shutdown()
        self.assertEqual(target.events, [])


class CommandTests(unittest.TestCase):
    def test_extract_command_from_mention_prefix(self) -> None:
        self.assertEqual(extract_command("@机器人 /profiles"), ("/profiles", ""))
        self.assertEqual(extract_command("/model gpt-alt"), ("/model", "gpt-alt"))
        self.assertEqual(extract_command("/OK"), ("/ok", ""))
        self.assertIsNone(extract_command("普通消息"))

    def test_retry_command_accepts_feishu_mention_prefix(self) -> None:
        self.assertTrue(is_retry_command("@Feishu CLI 重试"))
        self.assertTrue(is_retry_command("/retry"))
        self.assertFalse(is_retry_command("请重试一下"))

    def test_strip_mention_prefers_known_bot_tokens(self) -> None:
        tokens = ["@_user_1", "@Feishu CLI"]
        self.assertEqual(strip_mention("@Feishu CLI /status", tokens), "/status")
        self.assertEqual(strip_mention("@_user_1 修复测试", tokens), "修复测试")
        self.assertEqual(strip_mention("@张三 看看", tokens), "@张三 看看")
        self.assertEqual(strip_mention("@Feishu CLI", tokens), "")
        self.assertEqual(strip_mention("@_user_1 @_user_2 /model x"), "/model x")
        self.assertEqual(strip_mention("@机器人"), "")


class NewProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "gitlab"
        self.bound = self.root / "bound"
        self.fresh = self.root / "fresh"
        self.bound.mkdir(parents=True)
        self.fresh.mkdir()
        config = make_config(self.bound, db_path=Path(temp.name) / "bridge.sqlite3")
        self.bridge, self.runners, self.lark = make_bridge(config)
        self.created = []
        self.sent = []

        def creator(folder, name, owner):
            self.created.append((folder, name, owner))
            return f"oc_new{len(self.created)}"

        self.bridge.project_creator = creator
        self.lark.send = lambda chat_id, text, key: self.sent.append((chat_id, text, key)) or "om_welcome"

    def control(self, message_id, content, **extra):
        event = message(message_id, content, **extra)
        self.assertTrue(self.bridge.is_control(event))
        self.bridge.handle_control(event)
        return self.lark.replies[-1][1]

    def test_new_by_name_creates_group_and_routes_it_immediately(self):
        reply = self.control("om_new", "/new fresh")
        self.assertEqual(self.created, [(self.fresh, "Agent · fresh", "ou_user")])
        self.assertIn("已创建群「Agent · fresh」", reply)
        self.assertEqual(self.bridge.binding_for("oc_new1").path, self.fresh)
        self.assertEqual(self.sent[0][0], "oc_new1")
        self.assertIn("/help", self.sent[0][1])
        self.bridge.handle_event(message("om_task", "看看 README", chat_id="oc_new1"))
        self.assertEqual(self.runners["codex"].requests[-1].folder, self.fresh)

    def test_new_with_path_and_custom_name(self):
        reply = self.control("om_new", f"/new {self.fresh} 新项目群")
        self.assertEqual(self.created[0][1], "新项目群")
        self.assertIn("新项目群", reply)

    def test_new_refuses_non_owner_duplicates_and_unknown_folders(self):
        self.assertIn("只有主人", self.control("om_1", "/new fresh", sender_id="ou_other"))
        self.assertIn("已经接入过了", self.control("om_2", "/new bound"))
        self.assertIn("没找到", self.control("om_3", "/new nowhere"))
        self.assertIn("目录不存在", self.control("om_4", "/new ~/definitely-not-here-xyz"))
        self.assertIn("用法", self.control("om_5", "/new"))
        self.assertEqual(self.created, [])

    def test_new_reports_creator_failure_and_keeps_bindings(self):
        def broken(folder, name, owner):
            raise RuntimeError("建群失败：no permission")

        self.bridge.project_creator = broken
        self.assertIn("建群失败", self.control("om_new", "/new fresh"))
        self.assertEqual(len(self.bridge.config.bindings), 1)

    def test_new_without_creator_points_to_cli(self):
        self.bridge.project_creator = None
        self.assertIn("feishu-bridge add", self.control("om_new", "/new fresh"))

    def test_projects_lists_bindings_for_owners_only(self):
        self.control("om_new", "/new fresh")
        listing = self.control("om_list", "/projects")
        self.assertIn("已接入 2 个项目", listing)
        self.assertIn("bound", listing)
        self.assertIn("fresh", listing)
        self.assertIn("只有主人", self.control("om_list2", "/projects", sender_id="ou_other"))


class ConfigReloadTests(unittest.TestCase):
    """Folders written to the config file (feishu-bridge add, hand edits) take effect without a restart."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bound = Path(temp.name) / "bound"
        self.fresh = Path(temp.name) / "fresh"
        self.bound.mkdir()
        self.fresh.mkdir()
        self.config_path = Path(temp.name) / "config.json"
        self.write({"path": str(self.bound), "chat_id": "oc_chat"})
        config = make_config(self.bound, db_path=Path(temp.name) / "bridge.sqlite3")
        self.bridge, self.runners, self.lark = make_bridge(config)
        self.bridge.watch_config(self.config_path)
        self.bridge.config_check_seconds = 0

    def write(self, *folders, extra=""):
        write_config(self.config_path, {"folders": list(folders), "note": extra})

    def test_added_folder_is_routed_without_restart(self):
        self.bridge.handle_event(message("om_before", "看看 README", chat_id="oc_new"))
        self.assertEqual(self.runners["codex"].requests, [])
        self.write({"path": str(self.bound), "chat_id": "oc_chat"}, {"path": str(self.fresh), "chat_id": "oc_new"})
        self.bridge.handle_event(message("om_after", "看看 README", chat_id="oc_new"))
        self.assertEqual(self.runners["codex"].requests[-1].folder, self.fresh)
        self.assertEqual(self.bridge.binding_for("oc_chat").path, self.bound)

    def test_removed_folder_and_allowed_senders_follow_the_file(self):
        self.write({"path": str(self.bound), "chat_id": "oc_chat", "allowed_senders": ["ou_other"]})
        self.assertFalse(self.bridge.accepts(message("om_1", "hi")))
        self.assertTrue(self.bridge.accepts(message("om_2", "hi", sender_id="ou_other")))
        self.write({"path": str(self.fresh), "chat_id": "oc_new"})
        self.assertIsNone(self.bridge.binding_for("oc_chat"))
        self.assertEqual(self.bridge.binding_for("oc_new").path, self.fresh)

    def test_invalid_file_keeps_bindings_until_fixed(self):
        self.config_path.write_text("{not json", encoding="utf-8")
        with self.assertLogs("feishu_bridge.bridge.core", "WARNING"):
            self.assertEqual(self.bridge.binding_for("oc_chat").path, self.bound)
        self.write({"path": str(self.bound / "missing"), "chat_id": "oc_chat"})
        with self.assertLogs("feishu_bridge.bridge.core", "WARNING"):
            self.assertEqual(self.bridge.binding_for("oc_chat").path, self.bound)
        self.write({"path": str(self.fresh), "chat_id": "oc_chat"})
        self.assertEqual(self.bridge.binding_for("oc_chat").path, self.fresh)

    def test_file_is_checked_at_most_every_interval(self):
        self.bridge.config_check_seconds = 3600
        self.bridge.binding_for("oc_chat")  # the first look starts the interval
        self.write({"path": str(self.bound), "chat_id": "oc_chat"}, {"path": str(self.fresh), "chat_id": "oc_new"})
        self.assertIsNone(self.bridge.binding_for("oc_new"))
        self.bridge.config_checked = float("-inf")
        self.assertEqual(self.bridge.binding_for("oc_new").path, self.fresh)

    def test_new_project_does_not_duplicate_a_binding_the_reload_added(self):
        def creator(folder, name, owner):
            # like project_creator: write the file; another thread's message reloads it before /new updates memory
            self.write({"path": str(self.bound), "chat_id": "oc_chat"}, {"path": str(folder), "chat_id": "oc_new"})
            self.bridge.refresh_bindings()
            return "oc_new"

        self.bridge.project_creator = creator
        self.lark.send = lambda chat_id, text, key: "om_welcome"
        self.bridge.handle_control(message("om_new", f"/new {self.fresh}"))
        self.assertEqual([binding.chat_id for binding in self.bridge.config.bindings], ["oc_chat", "oc_new"])

    def test_without_a_config_path_nothing_is_read(self):
        self.bridge.config_path = None
        self.write({"path": str(self.fresh), "chat_id": "oc_new"})
        self.assertIsNone(self.bridge.binding_for("oc_new"))


if __name__ == "__main__":
    unittest.main()
