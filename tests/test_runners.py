"""Runner command construction, event parsing, and real subprocess lifecycle."""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from feishu_bridge.mcp_files import DIRS_ENV
from feishu_bridge.runners import build_runners
from feishu_bridge.runners.base import (
    AgentCancelled,
    AgentError,
    AgentTimeout,
    ApprovalChannel,
    DocAccess,
    RunHooks,
    RunRequest,
    RunState,
    TransientAgentError,
    classify_error,
    filter_stderr,
    one_line,
    relative_path,
    run_streaming,
    step_label,
)
from feishu_bridge.runners.claude import READONLY_ARGS, ClaudeEventParser, SubprocessClaude, claude_step
from feishu_bridge.runners.codex import CodexEventParser, SubprocessCodex
from feishu_bridge.runners.cursor import CursorEventParser, SubprocessCursor, cursor_step

REPO = Path("/work/repo")

# Captured from `claude -p --output-format stream-json --verbose --model haiku` (claude 2.1.332),
# trimmed to the fields the parser reads. Paths were rewritten to /work/repo.
CLAUDE_TOOL_SAMPLE = [
    '{"type": "system", "subtype": "init", "cwd": "/work/repo", "session_id": "6c67414a-2784-4dbd-84aa-337fe651e042",'
    ' "tools": ["Glob", "Grep", "Read", "WebFetch", "WebSearch"], "model": "claude-haiku-5-5",'
    ' "permissionMode": "dontAsk"}',
    '{"type": "assistant", "message": {"id": "msg_011ChYce3Djn6DnsgRsgYDYe", "role": "assistant", "content":'
    ' [{"type": "tool_use", "id": "toolu_01KuYdyyXzbGUbCW1X1NQeA4", "name": "Read", "input":'
    ' {"file_path": "/work/repo/hello.txt"}}]}, "parent_tool_use_id": null,'
    ' "session_id": "6c67414a-2784-4dbd-84aa-337fe651e042"}',
    '{"type": "rate_limit_event", "session_id": "6c67414a-2784-4dbd-84aa-337fe651e042"}',
    '{"type": "user", "message": {"role": "user", "content": [{"tool_use_id": "toolu_01KuYdyyXzbGUbCW1X1NQeA4",'
    ' "type": "tool_result", "content": "1\\tbanana-42\\n2\\t"}]}, "parent_tool_use_id": null,'
    ' "session_id": "6c67414a-2784-4dbd-84aa-337fe651e042"}',
    '{"type": "assistant", "message": {"id": "msg_011ChYceAASZfoFiTikFkaNk", "role": "assistant", "content":'
    ' [{"type": "text", "text": "banana-42"}]}, "parent_tool_use_id": null,'
    ' "session_id": "6c67414a-2784-4dbd-84aa-337fe651e042"}',
    '{"type": "result", "subtype": "success", "is_error": false, "api_error_status": null, "duration_ms": 4746,'
    ' "num_turns": 2, "result": "banana-42", "session_id": "6c67414a-2784-4dbd-84aa-337fe651e042",'
    ' "total_cost_usd": 0.0007601900000000001, "terminal_reason": "completed"}',
]
# Same CLI with `--model not-a-real-model-xyz`: exit code 1, stderr `[claude-code:unrecognized_model] {...}`.
CLAUDE_ERROR_SAMPLE = [
    '{"type": "system", "subtype": "init", "cwd": "/work/repo", "session_id": "d13ada7f-b7c7-4ced-959b-2325bf04d1fb",'
    ' "model": "not-a-real-model-xyz", "permissionMode": "dontAsk"}',
    '{"type": "assistant", "message": {"id": "d957d10e-88ba-435c-b291-ded89aa60092", "role": "assistant", "content":'
    ' [{"type": "text", "text": "There\'s an issue with the selected model (not-a-real-model-xyz)."}]},'
    ' "parent_tool_use_id": null, "session_id": "d13ada7f-b7c7-4ced-959b-2325bf04d1fb"}',
    '{"type": "result", "subtype": "success", "is_error": true, "api_error_status": 404, "duration_ms": 3243,'
    ' "num_turns": 1, "result": "There\'s an issue with the selected model (not-a-real-model-xyz).",'
    ' "session_id": "d13ada7f-b7c7-4ced-959b-2325bf04d1fb", "total_cost_usd": 0, "terminal_reason": "api_error"}',
]

FAKE_CLI = """
import json, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
spec = json.loads((here / "spec.json").read_text())
(here / "argv.json").write_text(json.dumps(sys.argv[1:]))
if "-o" in sys.argv and spec.get("last_message") is not None:
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text(spec["last_message"])
for line in spec["lines"]:
    print(line if isinstance(line, str) else json.dumps(line), flush=True)
sys.stderr.write(spec.get("stderr", ""))
sys.stderr.flush()
time.sleep(spec.get("sleep", 0))
sys.exit(spec.get("exit", 0))
"""


class FakeCli:
    """An executable that prints canned JSONL, records its argv and exits as told."""

    def __init__(self, test: unittest.TestCase) -> None:
        temp = tempfile.TemporaryDirectory()
        test.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.path = self.dir / "fake-agent"
        self.path.write_text(f"#!{sys.executable}\n{FAKE_CLI}")
        self.path.chmod(0o755)
        self.folder = self.dir / "work"
        self.folder.mkdir()

    def program(self, lines: list, *, exit: int = 0, stderr: str = "", sleep: float = 0, last_message=None) -> None:
        spec = {"lines": lines, "exit": exit, "stderr": stderr, "sleep": sleep, "last_message": last_message}
        (self.dir / "spec.json").write_text(json.dumps(spec))

    def argv(self) -> list[str]:
        return json.loads((self.dir / "argv.json").read_text())


class Recorder:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.steps: list[str] = []
        self.sessions: list[str] = []
        self.hooks = RunHooks(on_text=self.texts.append, on_step=self.steps.append, on_session=self.sessions.append)


def request(**kwargs) -> RunRequest:
    kwargs.setdefault("folder", REPO)
    kwargs.setdefault("prompt", "看看")
    return RunRequest(**kwargs)


def option(command: list[str], flag: str) -> str:
    return command[command.index(flag) + 1]


class ErrorHandlingTests(unittest.TestCase):
    def test_transient_classification(self) -> None:
        for message in (
            "Selected model is at capacity. Please try a different model.",
            'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}',
            "unexpected status 429 Too Many Requests",
            "Rate limit exceeded",
            "stream disconnected before completion: error sending request",
            "Reconnecting... 5/5",
            "unexpected status 503 Service Unavailable",
        ):
            with self.subTest(message=message):
                self.assertIsInstance(classify_error(message), TransientAgentError)
        for message in ("permission denied: /etc/shadow", "You've hit your usage limit (429)", "line 4290 failed"):
            with self.subTest(message=message):
                error = classify_error(message)
                self.assertIs(type(error), AgentError)
        self.assertIsInstance(classify_error("anything", transient=True), TransientAgentError)

    def test_filter_stderr_drops_noise_and_keeps_meaningful_tail(self) -> None:
        stderr = "\n".join(
            [
                "2026-10-01T08:00:00.12Z ERROR codex_models_manager::manager: failed to refresh available models: x",
                "2026-10-01T08:00:01.000000Z  INFO codex_core::codex: starting turn",
                "2026-10-01T08:00:02Z",
                "Reading prompt from stdin...",
                "\x1b[31merror:\x1b[0m authentication failed",
                "error: authentication failed",
                "2026-10-01T08:00:03.5Z ERROR codex_core::client: unexpected status 401",
                "",
            ]
        )
        self.assertEqual(
            filter_stderr(stderr), "error: authentication failed\nERROR codex_core::client: unexpected status 401"
        )
        long = "\n".join(f"line {index} " + "x" * 50 for index in range(100))
        tail = filter_stderr(long)
        self.assertLessEqual(len(tail), 1500)
        self.assertTrue(tail.endswith("line 99 " + "x" * 50))

    def test_helpers(self) -> None:
        self.assertEqual(relative_path("/work/repo/a/b.py", REPO), "a/b.py")
        self.assertEqual(relative_path("/etc/hosts", REPO), "/etc/hosts")
        self.assertEqual(relative_path("rel.py", REPO), "rel.py")
        self.assertEqual(one_line("\n  first   line \nsecond"), "first line")
        self.assertEqual(len(one_line("x" * 500)), 100)

    def test_run_state_survives_failing_hooks(self) -> None:
        def boom(value: str) -> None:
            raise RuntimeError("feishu down")

        state = RunState(RunHooks(on_text=boom, on_step=boom, on_session=boom), "old")
        with self.assertLogs("feishu_bridge.runners.base", "ERROR"):
            state.session("new")
            state.set_text("hi")
            state.step("命令: ls")
        self.assertEqual((state.thread_id, state.text, state.last_step), ("new", "hi", "命令: ls"))


class RunStreamingTests(unittest.TestCase):
    def test_runners_refuse_readonly_bypass_directly(self) -> None:
        with self.assertRaises(PermissionError):
            SubprocessCodex("codex", 10, (), disable_sandbox=True).command(request(), Path("/tmp/out"))
        with self.assertRaises(PermissionError):
            SubprocessCursor("cursor", 10, disable_sandbox=True).command(request())

    def test_real_process_timeout(self) -> None:
        started = time.monotonic()
        with self.assertRaisesRegex(AgentTimeout, "运行超过"):
            run_streaming(
                [sys.executable, "-c", "import time; time.sleep(30)"], Path("/tmp"), 0.2, lambda line: None, "test"
            )
        self.assertLess(time.monotonic() - started, 3)

    def test_idle_timeout_kills_silent_process(self) -> None:
        seen = []
        started = time.monotonic()
        with self.assertRaisesRegex(AgentTimeout, "没有任何输出"):
            run_streaming(
                [sys.executable, "-c", 'import time; print("hi", flush=True); time.sleep(30)'],
                Path("/tmp"),
                None,
                seen.append,
                "test",
                idle_timeout_seconds=0.3,
            )
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(seen, ["hi\n"])

    def test_output_resets_idle_timer(self) -> None:
        seen = []
        script = "import time\nfor i in range(6):\n    print(i, flush=True); time.sleep(0.1)"
        run_streaming([sys.executable, "-c", script], Path("/tmp"), None, seen.append, "test", idle_timeout_seconds=0.3)
        self.assertEqual(len(seen), 6)

    def test_real_process_cancellation_and_group_cleanup(self) -> None:
        cancel = threading.Event()
        seen = []

        def on_line(line):
            seen.append(int(line.strip()))
            cancel.set()

        script = (
            "import subprocess,sys,time; "
            'p=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"]); '
            "print(p.pid,flush=True); p.wait()"
        )
        started = time.monotonic()
        with self.assertRaisesRegex(AgentCancelled, "关闭"):
            run_streaming([sys.executable, "-c", script], Path("/tmp"), None, on_line, "test", cancel)
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(seen)
        # A killed descendant can briefly remain as a zombie pending reaping.
        status = Path(f"/proc/{seen[0]}/stat")
        if status.exists():
            self.assertEqual(status.read_text().split()[2], "Z")

    def test_per_run_cancel(self) -> None:
        stop = threading.Event()
        threading.Timer(0.2, stop.set).start()
        started = time.monotonic()
        with self.assertRaisesRegex(AgentCancelled, "/stop"):
            run_streaming(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                Path("/tmp"),
                None,
                lambda line: None,
                "test",
                threading.Event(),
                run_cancel=stop,
            )
        self.assertLess(time.monotonic() - started, 3)

    def test_shutdown_wins_over_per_run_cancel(self) -> None:
        stop, shutdown = threading.Event(), threading.Event()
        stop.set()
        shutdown.set()
        with self.assertRaisesRegex(AgentCancelled, "服务正在关闭"):
            run_streaming(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                Path("/tmp"),
                None,
                lambda line: None,
                "test",
                shutdown,
                run_cancel=stop,
            )

    def test_callback_error_kills_child(self) -> None:
        def fail(line):
            raise ValueError("invalid event")

        with self.assertRaisesRegex(ValueError, "invalid event"):
            run_streaming(
                [sys.executable, "-c", 'import time; print("ready",flush=True); time.sleep(30)'],
                Path("/tmp"),
                None,
                fail,
                "test",
            )

    def test_nonzero_exit_reports_filtered_stderr(self) -> None:
        script = (
            "import sys; "
            "sys.stderr.write('2026-10-01T08:00:00Z ERROR codex_models_manager::manager: "
            "failed to refresh available models: timeout\\nfatal: not a git repository\\n'); sys.exit(2)"
        )
        with self.assertRaises(AgentError) as caught:
            run_streaming([sys.executable, "-c", script], Path("/tmp"), None, lambda line: None, "codex")
        self.assertIs(type(caught.exception), AgentError)
        self.assertEqual(str(caught.exception), "codex 异常退出（退出码 2）：\nfatal: not a git repository")

    def test_nonzero_exit_with_capacity_error_is_transient(self) -> None:
        script = "import sys; sys.stderr.write('Selected model is at capacity\\n'); sys.exit(1)"
        with self.assertRaises(TransientAgentError):
            run_streaming([sys.executable, "-c", script], Path("/tmp"), None, lambda line: None, "codex")


class CodexRunnerTests(unittest.TestCase):
    def test_resume_command_places_sandbox_before_resume(self) -> None:
        runner = SubprocessCodex("codex", 10, ("--skip-git-repo-check",))
        command = runner.command(request(prompt="继续", thread_id="thread-1"), Path("/tmp/out"))
        self.assertLess(command.index("--sandbox"), command.index("resume"))
        self.assertEqual(option(command, "--sandbox"), "read-only")
        self.assertEqual(command[-3:], ["thread-1", "--", "继续"])

    def test_access_levels(self) -> None:
        runner = SubprocessCodex("codex", 10, ())
        for access, sandbox in (("readonly", "read-only"), ("write", "workspace-write"), ("ask", "workspace-write")):
            with self.subTest(access=access):
                command = runner.command(request(access=access), Path("/tmp/out"))
                self.assertEqual(option(command, "--sandbox"), sandbox)
                self.assertIn('approval_policy="never"', command)
        with self.assertRaises(ValueError):
            runner.command(request(access="admin"), Path("/tmp/out"))

    def test_extra_dirs_are_writable_only_for_workspace_write(self) -> None:
        runner = SubprocessCodex("codex", 10, ())
        dirs = (Path("/state/inbox/t"), Path("/state/outbox/om_1"))
        write = runner.command(request(access="write", thread_id="th", extra_dirs=dirs), Path("/tmp/out"))
        added = [write[index + 1] for index, arg in enumerate(write) if arg == "--add-dir"]
        self.assertEqual(added, ["/state/inbox/t", "/state/outbox/om_1"])
        self.assertLess(write.index("--add-dir"), write.index("resume"))  # exec flags stay before resume
        # Read-only reads the whole disk anyway; --add-dir there would grant writes.
        self.assertNotIn("--add-dir", runner.command(request(extra_dirs=dirs), Path("/tmp/out")))
        bypass = SubprocessCodex("codex", 10, (), disable_sandbox=True)
        self.assertNotIn("--add-dir", bypass.command(request(access="write", extra_dirs=dirs), Path("/tmp/out")))

    def test_disable_sandbox_uses_bypass_flag(self) -> None:
        runner = SubprocessCodex("codex", 10, (), disable_sandbox=True)
        command = runner.command(request(access="write"), Path("/tmp/out"))
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", command)
        self.assertNotIn("--sandbox", command)

    def test_model_and_provider_become_cli_flags(self) -> None:
        runner = SubprocessCodex("codex", 10, ())
        command = runner.command(request(access="write", model="gpt-test", model_provider="custom"), Path("/o"))
        self.assertEqual(option(command, "-m"), "gpt-test")
        self.assertIn('model_provider="custom"', command)

    def test_resume_command_for_users(self) -> None:
        runner = SubprocessCodex("codex", 10, ())
        self.assertEqual(runner.resume_command(Path("/my repo"), "t-1"), "cd '/my repo' && codex resume t-1")
        self.assertEqual(runner.resume_command(REPO, ""), "")

    def test_parser_maps_events_to_hooks(self) -> None:
        recorder = Recorder()
        parser = CodexEventParser(REPO, RunState(recorder.hooks))
        events = [
            {"type": "thread.started", "thread_id": "thread-42"},
            {
                "type": "item.started",
                "item": {"id": "i1", "type": "command_execution", "command": "bash -lc 'pytest -q'"},
            },
            {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "x"}},
            {"type": "error", "message": "Reconnecting... 1/5 (stream disconnected before completion)"},
            {
                "type": "item.completed",
                "item": {"id": "i2", "type": "file_change", "changes": [{"path": "/work/repo/a.py"}, {"path": "b.py"}]},
            },
            {"type": "item.started", "item": {"id": "i3", "type": "mcp_tool_call", "server": "srv", "tool": "query"}},
            {"type": "item.started", "item": {"id": "i4", "type": "web_search", "query": "python asyncio"}},
            {"type": "item.completed", "item": {"id": "i5", "type": "reasoning", "text": "thinking"}},
            {"type": "item.completed", "item": {"id": "i6", "type": "agent_message", "text": "完成检查"}},
        ]
        for event in events:
            parser.feed(json.dumps(event))
        self.assertEqual(recorder.sessions, ["thread-42"])
        self.assertEqual(
            recorder.steps,
            [
                "命令: pytest -q",
                "连接中断，正在重连（1/5）",
                "修改: a.py, b.py",
                "工具: srv.query",
                "搜索网页: python asyncio",
            ],
        )
        self.assertEqual(recorder.texts, ["完成检查"])
        self.assertEqual(parser.error, "")

    def test_turn_failed_stream_disconnect_is_transient(self) -> None:
        parser = CodexEventParser(REPO, RunState(RunHooks()))
        event = {"type": "turn.failed", "error": {"message": "stream disconnected before completion"}}
        with self.assertRaises(TransientAgentError):
            parser.feed(json.dumps(event))

    def test_run_with_fake_cli(self) -> None:
        fake = FakeCli(self)
        fake.program(
            [
                {"type": "thread.started", "thread_id": "thread-9"},
                {"type": "item.started", "item": {"id": "a", "type": "command_execution", "command": "ls"}},
                {"type": "item.completed", "item": {"id": "b", "type": "agent_message", "text": "中间"}},
                {"type": "turn.completed", "usage": {"input_tokens": 1}},
            ],
            last_message="最终答案",
        )
        recorder = Recorder()
        result = SubprocessCodex(str(fake.path), None, ()).run(
            request(folder=fake.folder, prompt="查一下"), recorder.hooks
        )
        self.assertEqual((result.thread_id, result.text), ("thread-9", "最终答案"))
        self.assertEqual((recorder.sessions, recorder.steps, recorder.texts), (["thread-9"], ["命令: ls"], ["中间"]))
        argv = fake.argv()
        self.assertEqual(option(argv, "--sandbox"), "read-only")
        self.assertEqual(argv[-2:], ["--", "查一下"])

    def test_run_error_event_explains_nonzero_exit(self) -> None:
        fake = FakeCli(self)
        fake.program(
            [{"type": "thread.started", "thread_id": "t"}, {"type": "error", "message": "model is at capacity"}],
            exit=1,
            stderr="2026-10-01T08:00:00Z ERROR codex_models_manager::manager: failed to refresh available models\n",
        )
        with self.assertRaisesRegex(TransientAgentError, "^model is at capacity$"):
            SubprocessCodex(str(fake.path), None, ()).run(request(folder=fake.folder), RunHooks())


class CursorRunnerTests(unittest.TestCase):
    def test_access_levels(self) -> None:
        runner = SubprocessCursor("cursor-agent", 10)
        read_only = runner.command(request())
        self.assertEqual(option(read_only, "--mode"), "ask")
        self.assertNotIn("--force", read_only)
        for access in ("write", "ask"):
            with self.subTest(access=access):
                writable = runner.command(request(access=access))
                self.assertIn("--force", writable)
                self.assertNotIn("--mode", writable)

    def test_extra_dirs_become_workspace_roots(self) -> None:
        runner = SubprocessCursor("cursor-agent", 10)
        dirs = (Path("/state/inbox/t"), Path("/state/outbox/om_1"))
        for access in ("readonly", "write"):
            with self.subTest(access=access):
                command = runner.command(request(access=access, extra_dirs=dirs))
                added = [command[index + 1] for index, arg in enumerate(command) if arg == "--add-dir"]
                self.assertEqual(added, ["/state/inbox/t", "/state/outbox/om_1"])
                self.assertEqual(command[-2:], ["--", "看看"])
        self.assertEqual(option(runner.command(request(extra_dirs=dirs)), "--mode"), "ask")

    def test_resume_and_model_flags(self) -> None:
        runner = SubprocessCursor("cursor-agent", 10)
        command = runner.command(request(prompt="继续", thread_id="session-1", model="composer-2.5"))
        self.assertEqual(option(command, "--resume"), "session-1")
        self.assertEqual(option(command, "--model"), "composer-2.5")
        self.assertEqual(command[-2:], ["--", "继续"])
        self.assertEqual(runner.resume_command(REPO, "session-1"), "cd /work/repo && cursor-agent --resume session-1")

    def test_disable_sandbox_adds_disabled_flag(self) -> None:
        runner = SubprocessCursor("cursor-agent", 10, disable_sandbox=True)
        self.assertEqual(option(runner.command(request(access="write")), "--sandbox"), "disabled")

    def test_tool_call_steps(self) -> None:
        cases = [
            ({"shellToolCall": {"args": {"command": "pytest -q\necho done"}}}, "命令: pytest -q"),
            (
                {"readToolCall": {"args": {"path": "/work/repo/feishu_bridge/bridge.py"}}},
                "读取: feishu_bridge/bridge.py",
            ),
            ({"editToolCall": {"args": {"path": "/work/repo/a.py"}}}, "修改: a.py"),
            ({"deleteToolCall": {"args": {"path": "/tmp/x"}}}, "删除: /tmp/x"),
            ({"grepToolCall": {"args": {"pattern": "def run", "path": "."}}}, "搜索: def run"),
            ({"globToolCall": {"args": {"globPattern": "**/*.py"}}}, "查找文件: **/*.py"),
            ({"webSearchToolCall": {"args": {"searchTerm": "feishu api"}}}, "搜索网页: feishu api"),
            ({"mcpToolCall": {"args": {"providerIdentifier": "srv", "toolName": "query"}}}, "工具: srv.query"),
            ({"updateTodosToolCall": {"args": {"todos": []}}}, "更新待办"),
            ({"function": {"name": "custom", "arguments": "{}"}}, "工具: custom"),
            ({"generateImageToolCall": {"args": {}}}, "工具: generateImage"),
        ]
        for tool_call, label in cases:
            with self.subTest(label=label):
                self.assertEqual(cursor_step(tool_call, REPO), label)

    def test_parser_emits_steps_only_for_started_tool_calls(self) -> None:
        recorder = Recorder()
        parser = CursorEventParser(REPO, RunState(recorder.hooks, "s1"))
        read = {"readToolCall": {"args": {"path": "/work/repo/x.py"}}}
        for event in (
            {"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "你好"}]}, "session_id": "s1"},
            {"type": "tool_call", "subtype": "started", "tool_call": read, "session_id": "s1"},
            {"type": "tool_call", "subtype": "completed", "tool_call": read, "session_id": "s1"},
            {"type": "connection", "subtype": "reconnecting", "attempt": 2, "session_id": "s1"},
        ):
            parser.feed(json.dumps(event))
        self.assertEqual(recorder.sessions, [])  # resumed session id is already known
        self.assertEqual(recorder.texts, ["你好"])
        self.assertEqual(recorder.steps, ["读取: x.py", "连接中断，正在重连（第 2 次）"])

    def test_model_provider_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            SubprocessCursor("cursor-agent", 10).run(request(model_provider="custom"), RunHooks())

    def test_run_with_fake_cli(self) -> None:
        fake = FakeCli(self)
        fake.program(
            [
                {"type": "system", "subtype": "init", "session_id": "c-1"},
                {
                    "type": "tool_call",
                    "subtype": "started",
                    "tool_call": {"shellToolCall": {"args": {"command": "ls"}}},
                },
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "看完了"}]}},
                {"type": "result", "subtype": "success", "is_error": False, "result": "看完了", "duration_ms": 2500},
            ]
        )
        recorder = Recorder()
        result = SubprocessCursor(str(fake.path), None).run(request(folder=fake.folder), recorder.hooks)
        self.assertEqual((result.thread_id, result.text, result.duration_seconds), ("c-1", "看完了", 2.5))
        self.assertEqual((recorder.sessions, recorder.steps), (["c-1"], ["命令: ls"]))
        self.assertEqual(fake.argv()[-3:], ["ask", "--", "看看"])

    def test_run_error_result_is_classified(self) -> None:
        fake = FakeCli(self)
        fake.program(
            [
                {"type": "system", "subtype": "init", "session_id": "c-1"},
                {"type": "result", "subtype": "error", "is_error": True, "result": "Rate limit exceeded"},
            ]
        )
        with self.assertRaises(TransientAgentError):
            SubprocessCursor(str(fake.path), None).run(request(folder=fake.folder), RunHooks())


class ClaudeRunnerTests(unittest.TestCase):
    def test_readonly_command(self) -> None:
        command = SubprocessClaude("claude", None).command(request(prompt="--help me"))
        self.assertEqual(command[:5], ["claude", "-p", "--output-format", "stream-json", "--verbose"])
        self.assertEqual(option(command, "--permission-mode"), "dontAsk")
        self.assertEqual(option(command, "--tools"), "Read,Grep,Glob,WebFetch,WebSearch")
        self.assertEqual(option(command, "--allowedTools"), "WebFetch,WebSearch")
        self.assertEqual(option(command, "--disallowedTools"), "Bash,Edit,Write,MultiEdit,NotebookEdit")
        self.assertIn("--strict-mcp-config", command)
        self.assertIn("--restricted", command)
        self.assertNotIn("bypassPermissions", command)
        self.assertEqual(command[-2:], ["--", "--help me"])
        self.assertEqual(tuple(command[5:-2]), READONLY_ARGS)

    def test_readonly_command_with_document_tools(self) -> None:
        docs = DocAccess("ou_member", ("ou_owner",), "lark-cli")
        command = SubprocessClaude("claude", None).command(
            request(prompt="改我的文档", docs=docs, approval=ApprovalChannel("/tmp/a.sock", "tok"))
        )
        self.assertIn("--restricted", command)
        self.assertEqual(option(command, "--permission-mode"), "dontAsk")
        self.assertEqual(option(command, "--tools"), "Read,Grep,Glob,WebFetch,WebSearch")
        self.assertEqual(
            option(command, "--allowedTools"),
            "WebFetch,WebSearch,mcp__feishu_docs__read_doc,mcp__feishu_docs__update_doc",
        )
        self.assertEqual(option(command, "--disallowedTools"), "Bash,Edit,Write,MultiEdit,NotebookEdit")
        self.assertIn("--strict-mcp-config", command)
        self.assertNotIn("--permission-prompt-tool", command)  # the approval channel only serves the doc tools
        servers = json.loads(option(command, "--mcp-config"))["mcpServers"]
        self.assertEqual(list(servers), ["feishu_docs"])
        self.assertEqual(command[-2:], ["--", "改我的文档"])
        # Without docs the read-only arguments are unchanged.
        plain = SubprocessClaude("claude", None).command(request(approval=ApprovalChannel("/tmp/a.sock", "tok")))
        self.assertEqual(tuple(plain[5:-2]), READONLY_ARGS)

    def test_readonly_command_that_may_edit_the_attachments(self) -> None:
        dirs = (Path("/state/inbox/topic"), Path("/state/outbox/om_1"))
        claude = SubprocessClaude("claude", None)
        command = claude.command(request(extra_dirs=dirs, edit_dirs=dirs))
        rules = "Edit(//state/inbox/topic/**),Edit(//state/outbox/om_1/**)"
        self.assertEqual(option(command, "--tools"), "Read,Grep,Glob,WebFetch,WebSearch,Edit,Write")
        self.assertEqual(option(command, "--allowedTools"), f"WebFetch,WebSearch,{rules}")
        self.assertEqual(option(command, "--disallowedTools"), "Bash,MultiEdit,NotebookEdit")
        self.assertEqual(option(command, "--permission-mode"), "dontAsk")
        self.assertIn("--restricted", command)
        self.assertNotIn("--mcp-config", command)
        docs = DocAccess("ou_member", ("ou_owner",), "lark-cli")
        command = claude.command(request(extra_dirs=dirs, edit_dirs=dirs, edit_commands=True, docs=docs))
        self.assertEqual(
            option(command, "--allowedTools"),
            f"WebFetch,WebSearch,{rules},"
            "mcp__feishu_docs__read_doc,mcp__feishu_docs__update_doc,mcp__feishu_files__run",
        )
        servers = json.loads(option(command, "--mcp-config"))["mcpServers"]
        self.assertEqual(list(servers), ["feishu_docs", "feishu_files"])
        self.assertEqual(json.loads(servers["feishu_files"]["env"][DIRS_ENV]), [str(path) for path in dirs])
        # Commands without directories to confine them to are never offered.
        self.assertEqual(tuple(claude.command(request(edit_commands=True))[5:-2]), READONLY_ARGS)
        for odd in ("/state/a b", "/state/x)", "/state/*", "/state/a,Edit", "relative"):
            with self.subTest(odd), self.assertRaises(ValueError):
                claude.command(request(edit_dirs=(Path(odd),)))

    def test_document_tool_steps(self) -> None:
        folder = Path("/repo")
        read = claude_step("mcp__feishu_docs__read_doc", {"doc": "https://x/docx/abc"}, folder)
        self.assertEqual(read, step_label("读取文档", "https://x/docx/abc"))
        update = claude_step("mcp__feishu_docs__update_doc", {"doc": "https://x/docx/abc"}, folder)
        self.assertEqual(update, step_label("修改文档", "https://x/docx/abc"))

    def test_write_command_with_resume_and_model(self) -> None:
        command = SubprocessClaude("claude", None).command(
            request(access="write", thread_id="sess-1", model="sonnet", prompt="改")
        )
        self.assertEqual(
            command,
            [
                "claude",
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--resume",
                "sess-1",
                "--model",
                "sonnet",
                "--permission-mode",
                "bypassPermissions",
                "--",
                "改",
            ],
        )

    def test_extra_dirs_become_add_dir_flags(self) -> None:
        dirs = (Path("/state/inbox/topic"), Path("/state/outbox/om_1"))
        readonly = SubprocessClaude("claude", None).command(request(prompt="看图", extra_dirs=dirs))
        self.assertEqual(readonly[5:9], ["--add-dir", "/state/inbox/topic", "--add-dir", "/state/outbox/om_1"])
        # The restricted read-only arguments are unchanged and still follow, so --add-dir ends at a flag.
        self.assertEqual(tuple(readonly[9:-2]), READONLY_ARGS)
        self.assertEqual(readonly[-2:], ["--", "看图"])
        write = SubprocessClaude("claude", None).command(request(access="write", model="haiku", extra_dirs=dirs[:1]))
        self.assertEqual(
            write[5:],
            [
                "--model",
                "haiku",
                "--add-dir",
                "/state/inbox/topic",
                "--permission-mode",
                "bypassPermissions",
                "--",
                "看看",
            ],
        )
        self.assertNotIn("--add-dir", SubprocessClaude("claude", None).command(request()))

    def test_ask_command_uses_approval_args(self) -> None:
        channel = ApprovalChannel("/run/bridge.sock", "tok")
        extra = ["--permission-mode", "default", "--permission-prompt-tool", "mcp__feishu_bridge__approve"]
        with mock.patch("feishu_bridge.mcp_permission.claude_permission_args", return_value=extra) as args:
            command = SubprocessClaude("claude", None).command(request(access="ask", approval=channel))
        args.assert_called_once_with(channel)
        self.assertEqual(command[5:-2], extra)
        with self.assertRaisesRegex(ValueError, "approval channel"):
            SubprocessClaude("claude", None).command(request(access="ask"))

    def test_ask_command_with_real_approval_args(self) -> None:
        command = SubprocessClaude("claude", None).command(
            request(access="ask", approval=ApprovalChannel("/run/bridge.sock", "tok"), prompt="改")
        )
        self.assertEqual(command.count("--permission-mode"), 1)
        self.assertEqual(option(command, "--permission-prompt-tool"), "mcp__feishu_bridge__approve")
        self.assertNotIn("--strict-mcp-config", command)
        self.assertEqual(command[-2:], ["--", "改"])

    def test_rejects_model_provider_and_unknown_access(self) -> None:
        runner = SubprocessClaude("claude", None)
        with self.assertRaises(ValueError):
            runner.command(request(model_provider="custom"))
        with self.assertRaises(ValueError):
            runner.command(request(access="root"))

    def test_resume_command(self) -> None:
        runner = SubprocessClaude("claude", None)
        self.assertEqual(runner.resume_command(Path("/a b"), "s-1"), "cd '/a b' && claude --resume s-1")

    def test_parser_on_captured_tool_sample(self) -> None:
        recorder = Recorder()
        parser = ClaudeEventParser(REPO, RunState(recorder.hooks))
        for line in CLAUDE_TOOL_SAMPLE:
            parser.feed(line)
        self.assertEqual(recorder.sessions, ["6c67414a-2784-4dbd-84aa-337fe651e042"])
        self.assertEqual(recorder.steps, ["读取: hello.txt"])
        self.assertEqual(recorder.texts, ["banana-42"])
        self.assertEqual((parser.result, parser.turns, parser.duration_seconds), ("banana-42", 2, 4.746))
        self.assertAlmostEqual(parser.session_cost_usd, 0.00076019)
        self.assertIsNone(parser.error)

    def test_parser_on_captured_error_sample(self) -> None:
        parser = ClaudeEventParser(REPO, RunState(RunHooks()))
        for line in CLAUDE_ERROR_SAMPLE:
            parser.feed(line)
        self.assertIs(type(parser.error), AgentError)
        self.assertIn("not-a-real-model-xyz", str(parser.error))

    def test_overloaded_result_is_transient(self) -> None:
        parser = ClaudeEventParser(REPO, RunState(RunHooks()))
        parser.feed(json.dumps({"type": "result", "is_error": True, "api_error_status": 529, "result": "API Error"}))
        self.assertIsInstance(parser.error, TransientAgentError)
        parser.feed(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "errors": ["max"]}))
        self.assertIs(type(parser.error), AgentError)
        self.assertEqual(str(parser.error), "max")

    def test_text_blocks_of_one_message_are_joined(self) -> None:
        recorder = Recorder()
        parser = ClaudeEventParser(REPO, RunState(recorder.hooks))
        for text, message_id in (("一", "m1"), ("二", "m1"), ("三", "m2")):
            message = {"id": message_id, "content": [{"type": "text", "text": text}]}
            parser.feed(json.dumps({"type": "assistant", "message": message}))
        sub = {"id": "m3", "content": [{"type": "text", "text": "子代理"}]}
        parser.feed(json.dumps({"type": "assistant", "message": sub, "parent_tool_use_id": "toolu_1"}))
        self.assertEqual(recorder.texts, ["一", "一\n\n二", "三"])

    def test_tool_steps(self) -> None:
        cases = [
            ("Bash", {"command": "pytest -q\n  && echo ok"}, "命令: pytest -q"),
            ("Read", {"file_path": "/work/repo/feishu_bridge/bridge.py"}, "读取: feishu_bridge/bridge.py"),
            ("Edit", {"file_path": "/work/repo/a.py"}, "修改: a.py"),
            ("MultiEdit", {"file_path": "/elsewhere/b.py"}, "修改: /elsewhere/b.py"),
            ("Write", {"file_path": "/work/repo/new.txt"}, "写入: new.txt"),
            ("NotebookEdit", {"notebook_path": "/work/repo/n.ipynb"}, "修改: n.ipynb"),
            ("Grep", {"pattern": "def run"}, "搜索: def run"),
            ("Glob", {"pattern": "**/*.py"}, "查找文件: **/*.py"),
            ("WebFetch", {"url": "https://example.com", "prompt": "title"}, "抓取: https://example.com"),
            ("WebSearch", {"query": "claude code"}, "搜索网页: claude code"),
            ("Task", {"description": "Explore repo"}, "子任务: Explore repo"),
            ("Agent", {"description": "Review"}, "子任务: Review"),
            ("TodoWrite", {"todos": []}, "更新待办"),
            ("mcp__feishu__send_message", {}, "工具: feishu.send_message"),
            ("mcp__feishu_bridge__approve", {"tool_name": "Bash"}, ""),
            ("ExitPlanMode", {}, "工具: ExitPlanMode"),
        ]
        for name, tool_input, label in cases:
            with self.subTest(name=name):
                self.assertEqual(claude_step(name, tool_input, REPO), label)

    def _captured_sample_for(self, folder: Path) -> list[str]:
        return [line.replace("/work/repo", str(folder)) for line in CLAUDE_TOOL_SAMPLE]

    def test_run_with_fake_cli(self) -> None:
        fake = FakeCli(self)
        fake.program(self._captured_sample_for(fake.folder))
        recorder = Recorder()
        result = SubprocessClaude(str(fake.path), None, idle_timeout_seconds=5).run(
            request(folder=fake.folder, prompt="读 hello.txt"), recorder.hooks
        )
        self.assertEqual(result.thread_id, "6c67414a-2784-4dbd-84aa-337fe651e042")
        self.assertEqual(result.text, "banana-42")
        self.assertEqual((result.turns, result.duration_seconds), (2, 4.746))
        self.assertAlmostEqual(result.session_cost_usd, 0.00076019)
        self.assertIsNone(result.cost_usd)  # the bridge works out the run's share
        self.assertEqual(recorder.steps, ["读取: hello.txt"])
        self.assertEqual(fake.argv()[-2:], ["--", "读 hello.txt"])

    def test_run_prefers_result_error_over_stderr(self) -> None:
        fake = FakeCli(self)
        fake.program(
            CLAUDE_ERROR_SAMPLE,
            exit=1,
            stderr='[claude-code:unrecognized_model] {"model":"not-a-real-model-xyz","query_source":"sdk"}\n',
        )
        with self.assertRaises(AgentError) as caught:
            SubprocessClaude(str(fake.path), None).run(request(folder=fake.folder), RunHooks())
        self.assertIs(type(caught.exception), AgentError)
        self.assertEqual(str(caught.exception), "There's an issue with the selected model (not-a-real-model-xyz).")

    def test_run_overloaded_exit_is_transient(self) -> None:
        fake = FakeCli(self)
        overloaded = {"type": "result", "is_error": True, "api_error_status": 529, "result": "API Error: Overloaded"}
        fake.program([CLAUDE_TOOL_SAMPLE[0], overloaded], exit=1)
        with self.assertRaisesRegex(TransientAgentError, "Overloaded"):
            SubprocessClaude(str(fake.path), None).run(request(folder=fake.folder), RunHooks())

    def test_run_without_result_fails(self) -> None:
        fake = FakeCli(self)
        fake.program([CLAUDE_TOOL_SAMPLE[0]])
        with self.assertRaisesRegex(AgentError, "没有返回结果"):
            SubprocessClaude(str(fake.path), None).run(request(folder=fake.folder), RunHooks())

    def test_run_idle_timeout(self) -> None:
        fake = FakeCli(self)
        fake.program([CLAUDE_TOOL_SAMPLE[0]], sleep=30)
        started = time.monotonic()
        with self.assertRaises(AgentTimeout):
            SubprocessClaude(str(fake.path), None, idle_timeout_seconds=0.3).run(
                request(folder=fake.folder), RunHooks()
            )
        self.assertLess(time.monotonic() - started, 3)

    def test_run_stop_from_hook(self) -> None:
        fake = FakeCli(self)
        fake.program(self._captured_sample_for(fake.folder)[:2], sleep=30)
        stop = threading.Event()
        started = time.monotonic()
        with self.assertRaises(AgentCancelled):
            SubprocessClaude(str(fake.path), None).run(
                request(folder=fake.folder, cancel=stop), RunHooks(on_step=lambda label: stop.set())
            )
        self.assertLess(time.monotonic() - started, 3)


class BuildRunnersTests(unittest.TestCase):
    def test_builds_all_three_runners_from_config(self) -> None:
        config = SimpleNamespace(
            claude_cli="/opt/claude",
            codex_cli="codex",
            cursor_cli="cursor-agent",
            agent_timeout_seconds=None,
            idle_timeout_seconds=3600,
            disable_agent_sandbox=True,
            codex_args=("--skip-git-repo-check",),
        )
        runners = build_runners(config)
        self.assertEqual(sorted(runners), ["claude", "codex", "cursor"])
        self.assertEqual({name: runner.name for name, runner in runners.items()}, {n: n for n in runners})
        for runner in runners.values():
            self.assertIsNone(runner.timeout_seconds)
            self.assertEqual(runner.idle_timeout_seconds, 3600)
        self.assertEqual(runners["claude"].cli, "/opt/claude")
        self.assertTrue(runners["codex"].disable_sandbox and runners["cursor"].disable_sandbox)
        # Claude's read-only mode is tool-level, so it still works without the OS sandbox.
        self.assertIn("dontAsk", runners["claude"].command(request()))


if __name__ == "__main__":
    unittest.main()
