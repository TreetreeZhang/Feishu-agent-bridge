"""Approval broker, stdio MCP permission server, and the claude argument contract."""

import io
import json
import os
import queue
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from feishu_bridge.approval import (
    DENIED_BAD_REQUEST,
    DENIED_BAD_TOKEN,
    DENIED_BY_USER,
    DENIED_CLOSED,
    DENIED_STOPPED,
    DENIED_TIMEOUT,
    ApprovalBroker,
    ApprovalRequest,
    summarize,
)
from feishu_bridge.mcp_permission import (
    DENIED_BAD_ANSWER,
    DENIED_NOT_CONFIGURED,
    DENIED_UNREACHABLE,
    SOCKET_ENV,
    TOKEN_ENV,
    PermissionServer,
    claude_permission_args,
)
from feishu_bridge.runners.base import APPROVAL_MCP_SERVER, APPROVAL_TOOL, ApprovalChannel

WAIT = 5.0


def ask(channel: ApprovalChannel, tool_name: str, tool_input: dict, raw: bytes | None = None) -> dict:
    """Send one request the way the MCP server does and return the broker's answer."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(WAIT)
        sock.connect(channel.socket_path)
        if raw is None:
            raw = json.dumps({"token": channel.token, "tool_name": tool_name, "input": tool_input}).encode() + b"\n"
        sock.sendall(raw)
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


class AsyncAsk:
    def __init__(self, channel: ApprovalChannel, tool_name: str, tool_input: dict) -> None:
        self.answer: dict | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(channel, tool_name, tool_input), daemon=True)
        self.thread.start()

    def _run(self, channel: ApprovalChannel, tool_name: str, tool_input: dict) -> None:
        try:
            self.answer = ask(channel, tool_name, tool_input)
        except BaseException as exc:  # surfaced by result()
            self.error = exc

    def result(self) -> dict:
        self.thread.join(WAIT)
        if self.error is not None:
            raise self.error
        assert self.answer is not None, "no answer from broker"
        return self.answer


class Recorder:
    """on_request callback that records requests and lets tests wait for them."""

    def __init__(self) -> None:
        self.requests: queue.Queue[ApprovalRequest] = queue.Queue()

    def __call__(self, request: ApprovalRequest) -> None:
        self.requests.put(request)

    def next(self) -> ApprovalRequest:
        return self.requests.get(timeout=WAIT)


def wait_until(predicate, timeout: float = WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class BrokerTestCase(unittest.TestCase):
    timeout_seconds = 5.0

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="fb-appr-")
        self.socket_path = Path(self.tmp.name) / "approval.sock"
        self.broker = ApprovalBroker(self.socket_path, timeout_seconds=self.timeout_seconds)
        self.broker.start()

    def tearDown(self) -> None:
        self.broker.stop()
        self.tmp.cleanup()


class ApprovalBrokerTests(BrokerTestCase):
    def test_allow_answers_agent_and_clears_pending(self) -> None:
        recorder = Recorder()
        channel = self.broker.open_channel("topic-1", recorder)
        pending = AsyncAsk(channel, "Bash", {"command": "rm -rf build"})
        request = recorder.next()
        self.assertEqual(request.key, "topic-1")
        self.assertEqual(request.tool_name, "Bash")
        self.assertEqual(request.tool_input, {"command": "rm -rf build"})
        self.assertEqual(request.summary, "Bash: rm -rf build")
        self.assertRegex(request.id, r"^a\d+$")
        self.assertEqual(self.broker.pending("topic-1"), request)

        self.assertEqual(self.broker.resolve("topic-1", True), request)
        self.assertEqual(pending.result(), {"id": request.id, "allow": True, "message": ""})
        self.assertIsNone(self.broker.pending("topic-1"))
        self.assertIsNone(self.broker.resolve("topic-1", True))

    def test_deny_carries_the_owner_reason(self) -> None:
        recorder = Recorder()
        channel = self.broker.open_channel("topic-1", recorder)
        pending = AsyncAsk(channel, "Bash", {"command": "git push --force"})
        recorder.next()
        self.broker.resolve("topic-1", False, "  先别推  ")
        answer = pending.result()
        self.assertFalse(answer["allow"])
        self.assertEqual(answer["message"], f"{DENIED_BY_USER}：先别推")

    def test_deny_without_reason_uses_default_message(self) -> None:
        recorder = Recorder()
        channel = self.broker.open_channel("topic-1", recorder)
        pending = AsyncAsk(channel, "Write", {"file_path": "/repo/a.py", "content": "x"})
        self.assertEqual(recorder.next().summary, "Write: /repo/a.py")
        self.broker.resolve("topic-1", False)
        self.assertEqual(pending.result()["message"], DENIED_BY_USER)

    def test_invalid_token_is_denied_without_asking(self) -> None:
        recorder = Recorder()
        channel = self.broker.open_channel("topic-1", recorder)
        forged = ApprovalChannel(channel.socket_path, "not-the-token")
        with self.assertLogs("feishu_bridge.approval", level="WARNING"):
            answer = ask(forged, "Bash", {"command": "id"})
        self.assertEqual(answer, {"id": "", "allow": False, "message": DENIED_BAD_TOKEN})
        self.assertTrue(recorder.requests.empty())
        self.assertIsNone(self.broker.pending("topic-1"))

    def test_malformed_request_is_denied(self) -> None:
        channel = self.broker.open_channel("topic-1", Recorder())
        for raw in (b"not json\n", b'{"tool_name": "Bash"}\n', b'{"token": 1, "tool_name": "Bash"}\n'):
            answer = ask(channel, "", {}, raw=raw)
            self.assertEqual(answer["message"], DENIED_BAD_REQUEST, raw)
            self.assertFalse(answer["allow"])

    def test_close_channel_denies_its_pending_requests_only(self) -> None:
        recorder = Recorder()
        first = self.broker.open_channel("topic-1", recorder)
        second = self.broker.open_channel("topic-1", recorder)
        a = AsyncAsk(first, "Bash", {"command": "make"})
        recorder.next()
        b = AsyncAsk(second, "Bash", {"command": "make test"})
        request_b = recorder.next()

        self.broker.close_channel(first)
        self.assertEqual(a.result()["message"], DENIED_CLOSED)
        self.assertEqual(self.broker.pending("topic-1"), request_b)
        # A closed channel's token no longer works.
        with self.assertLogs("feishu_bridge.approval", level="WARNING"):
            self.assertEqual(ask(first, "Bash", {"command": "ls"})["message"], DENIED_BAD_TOKEN)
        self.broker.close_channel(first)  # idempotent

        self.broker.resolve("topic-1", True)
        self.assertTrue(b.result()["allow"])

    def test_pending_is_oldest_first_and_per_topic(self) -> None:
        recorder = Recorder()
        one = self.broker.open_channel("topic-1", recorder)
        two = self.broker.open_channel("topic-2", recorder)
        first = AsyncAsk(one, "Bash", {"command": "step 1"})
        r1 = recorder.next()
        other = AsyncAsk(two, "Bash", {"command": "elsewhere"})
        r_other = recorder.next()
        second = AsyncAsk(one, "Bash", {"command": "step 2"})
        r2 = recorder.next()
        self.assertEqual(len({r1.id, r2.id, r_other.id}), 3)

        self.assertEqual(self.broker.pending("topic-1"), r1)
        self.assertEqual(self.broker.pending("topic-2"), r_other)
        self.assertEqual(self.broker.resolve("topic-1", False, "no"), r1)
        self.assertEqual(self.broker.pending("topic-1"), r2)
        self.assertEqual(self.broker.resolve("topic-1", True), r2)
        self.assertFalse(first.result()["allow"])
        self.assertTrue(second.result()["allow"])
        self.assertEqual(self.broker.pending("topic-2"), r_other)
        self.assertIsNone(self.broker.pending("topic-3"))
        self.broker.resolve("topic-2", True)
        self.assertTrue(other.result()["allow"])

    def test_resolve_by_request_id_answers_only_that_request(self) -> None:
        recorder = Recorder()
        channel = self.broker.open_channel("topic-1", recorder)
        first = AsyncAsk(channel, "Bash", {"command": "step 1"})
        r1 = recorder.next()
        second = AsyncAsk(channel, "Bash", {"command": "step 2"})
        r2 = recorder.next()
        # A card button names its request; the newer one is answered even though r1 is older.
        self.assertEqual(self.broker.pending_all("topic-1"), [r1, r2])
        self.assertEqual(self.broker.pending_all("topic-2"), [])
        self.assertEqual(self.broker.resolve("topic-1", True, request_id=r2.id), r2)
        self.assertEqual(self.broker.pending_all("topic-1"), [r1])
        self.assertTrue(second.result()["allow"])
        self.assertEqual(self.broker.pending("topic-1"), r1)
        # A stale button (already answered, unknown, or another topic's id) answers nothing.
        self.assertIsNone(self.broker.resolve("topic-1", True, request_id=r2.id))
        self.assertIsNone(self.broker.resolve("topic-1", True, request_id="a999"))
        self.assertIsNone(self.broker.resolve("topic-2", True, request_id=r1.id))
        self.assertEqual(self.broker.pending("topic-1"), r1)
        self.assertEqual(self.broker.resolve("topic-1", False, "no", request_id=r1.id), r1)
        self.assertEqual(first.result()["message"], f"{DENIED_BY_USER}：no")
        self.assertIsNone(self.broker.pending("topic-1"))

    def test_callback_exception_does_not_break_the_broker(self) -> None:
        calls: list[ApprovalRequest] = []

        def explode(request: ApprovalRequest) -> None:
            calls.append(request)
            raise RuntimeError("feishu is down")

        channel = self.broker.open_channel("topic-1", explode)
        with self.assertLogs("feishu_bridge.approval", level="ERROR") as logs:
            pending = AsyncAsk(channel, "Bash", {"command": "make"})
            self.assertTrue(wait_until(lambda: len(logs.records) == 1))
            self.assertEqual(len(calls), 1)
            self.assertIsNotNone(self.broker.pending("topic-1"))
            self.broker.resolve("topic-1", True)
            self.assertTrue(pending.result()["allow"])
            # Still serving afterwards.
            again = AsyncAsk(channel, "Bash", {"command": "make install"})
            self.assertTrue(wait_until(lambda: len(logs.records) == 2))
            self.broker.resolve("topic-1", False)
            self.assertFalse(again.result()["allow"])

    def test_callback_may_resolve_synchronously(self) -> None:
        channel = self.broker.open_channel("topic-1", lambda request: self.broker.resolve(request.key, True))
        self.assertTrue(ask(channel, "Bash", {"command": "true"})["allow"])

    def test_agent_hangup_withdraws_pending_request(self) -> None:
        recorder = Recorder()
        channel = self.broker.open_channel("topic-1", recorder)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(channel.socket_path)
        sock.sendall(json.dumps({"token": channel.token, "tool_name": "Bash", "input": {}}).encode() + b"\n")
        recorder.next()
        self.assertIsNotNone(self.broker.pending("topic-1"))
        sock.close()
        self.assertTrue(wait_until(lambda: self.broker.pending("topic-1") is None))
        self.assertIsNone(self.broker.resolve("topic-1", True))

    def test_stop_denies_pending_and_removes_socket(self) -> None:
        recorder = Recorder()
        channel = self.broker.open_channel("topic-1", recorder)
        pending = AsyncAsk(channel, "Bash", {"command": "sleep 1"})
        recorder.next()
        self.broker.stop()
        self.assertEqual(pending.result()["message"], DENIED_STOPPED)
        self.assertFalse(self.socket_path.exists())
        self.assertIsNone(self.broker.pending("topic-1"))
        self.broker.stop()  # idempotent

    def test_socket_is_private(self) -> None:
        mode = os.stat(self.socket_path).st_mode
        self.assertTrue(stat.S_ISSOCK(mode))
        self.assertEqual(stat.S_IMODE(mode), 0o600)

    def test_tokens_are_unique_and_unguessable(self) -> None:
        tokens = {self.broker.open_channel("topic-1", Recorder()).token for _ in range(20)}
        self.assertEqual(len(tokens), 20)
        self.assertTrue(all(len(token) >= 32 for token in tokens))


class ApprovalTimeoutTests(BrokerTestCase):
    timeout_seconds = 0.3

    def test_unanswered_request_times_out_as_deny(self) -> None:
        recorder = Recorder()
        channel = self.broker.open_channel("topic-1", recorder)
        started = time.monotonic()
        answer = ask(channel, "Bash", {"command": "make deploy"})
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(answer["message"], DENIED_TIMEOUT)
        self.assertFalse(answer["allow"])
        self.assertIsNone(self.broker.pending("topic-1"))
        self.assertIsNone(self.broker.resolve("topic-1", True))


class BrokerStartupTests(unittest.TestCase):
    def test_stale_socket_file_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fb-appr-") as tmp:
            path = Path(tmp) / "approval.sock"
            stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stale.bind(str(path))
            stale.close()  # leaves the file behind with nobody listening
            broker = ApprovalBroker(path, timeout_seconds=1)
            broker.start()
            try:
                channel = broker.open_channel("k", lambda request: broker.resolve("k", True))
                self.assertTrue(ask(channel, "Bash", {"command": "true"})["allow"])
            finally:
                broker.stop()

    def test_refuses_to_replace_live_socket_or_regular_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fb-appr-") as tmp:
            path = Path(tmp) / "approval.sock"
            live = ApprovalBroker(path)
            live.start()
            try:
                with self.assertRaises(RuntimeError):
                    ApprovalBroker(path).start()
            finally:
                live.stop()
            path.write_text("not a socket")
            with self.assertRaises(FileExistsError):
                ApprovalBroker(path).start()
            self.assertEqual(path.read_text(), "not a socket")

    def test_overlong_socket_path_is_rejected_clearly(self) -> None:
        with self.assertRaisesRegex(ValueError, "too long"):
            ApprovalBroker(Path("/tmp") / ("x" * 120) / "approval.sock").start()


class SummaryTests(unittest.TestCase):
    def test_known_tools(self) -> None:
        self.assertEqual(summarize("Bash", {"command": "pytest -q\n  && ruff check"}), "Bash: pytest -q && ruff check")
        self.assertEqual(summarize("Edit", {"file_path": "/r/a.py", "old_string": "a"}), "Edit: /r/a.py")
        self.assertEqual(
            summarize("WebFetch", {"url": "https://example.com", "prompt": "x"}), "WebFetch: https://example.com"
        )
        self.assertEqual(summarize("NotebookEdit", {"notebook_path": "/r/n.ipynb"}), "NotebookEdit: /r/n.ipynb")

    def test_other_tools_use_compact_json(self) -> None:
        self.assertEqual(
            summarize("mcp__db__query", {"sql": "select 1", "n": 2}), 'mcp__db__query: {"sql":"select 1","n":2}'
        )
        self.assertEqual(summarize("Bash", {}), "Bash")
        self.assertEqual(summarize("Write", {"content": "x"}), 'Write: {"content":"x"}')

    def test_summary_is_one_line_and_bounded(self) -> None:
        text = summarize("Bash", {"command": "echo " + "很长的参数 " * 100})
        self.assertLessEqual(len(text), 200)
        self.assertTrue(text.endswith("…"))
        self.assertNotIn("\n", summarize("mcp__x__y", {"text": "a\nb"}))


class ClaudeArgsTests(unittest.TestCase):
    def test_permission_args_shape(self) -> None:
        channel = ApprovalChannel("/run/fb/approval.sock", "secret-token")
        args = claude_permission_args(channel)
        self.assertEqual(args[0:2], ["--permission-mode", "default"])
        self.assertEqual(args[2], "--mcp-config")
        self.assertEqual(args[4:], ["--permission-prompt-tool", f"mcp__{APPROVAL_MCP_SERVER}__{APPROVAL_TOOL}"])
        self.assertNotIn("--strict-mcp-config", args)
        servers = json.loads(args[3])["mcpServers"]
        self.assertEqual(list(servers), [APPROVAL_MCP_SERVER])
        server = servers[APPROVAL_MCP_SERVER]
        self.assertEqual(server["type"], "stdio")
        self.assertTrue(os.path.isabs(server["command"]))
        self.assertEqual(server["args"][0], "-c")
        self.assertIn("feishu_bridge.mcp_permission", server["args"][1])
        self.assertEqual(server["env"], {SOCKET_ENV: "/run/fb/approval.sock", TOKEN_ENV: "secret-token"})


class Collector(io.StringIO):
    """Writer that lets tests wait for JSON-RPC messages written by PermissionServer."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: queue.Queue[dict] = queue.Queue()

    def write(self, data: str) -> int:
        for line in data.splitlines():
            if line.strip():
                self.messages.put(json.loads(line))
        return len(data)

    def next(self) -> dict:
        return self.messages.get(timeout=WAIT)


def call(request_id: int, tool_name: str = "Bash", tool_input: dict | None = None, name: str = APPROVAL_TOOL) -> str:
    arguments = {"tool_name": tool_name, "input": tool_input or {"command": "ls"}, "tool_use_id": "toolu_1"}
    return json.dumps(
        {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )


def permission(message: dict) -> dict:
    content = message["result"]["content"]
    assert content[0]["type"] == "text"
    return json.loads(content[0]["text"])


class PermissionServerUnitTests(unittest.TestCase):
    def server(self, environ: dict[str, str]) -> tuple[PermissionServer, Collector]:
        out = Collector()
        return PermissionServer(io.StringIO(), out, environ), out

    def test_missing_configuration_denies(self) -> None:
        server, out = self.server({})
        server.handle_line(call(7))
        message = out.next()
        self.assertEqual(message["id"], 7)
        self.assertEqual(permission(message), {"behavior": "deny", "message": DENIED_NOT_CONFIGURED})

    def test_unreachable_broker_denies(self) -> None:
        server, out = self.server({SOCKET_ENV: "/nonexistent/fb.sock", TOKEN_ENV: "t"})
        server.handle_line(call(1))
        result = permission(out.next())
        self.assertEqual(result["behavior"], "deny")
        self.assertTrue(result["message"].startswith(DENIED_UNREACHABLE))

    def test_malformed_broker_answers_deny(self) -> None:
        for reply in (b"garbage\n", b'{"allow": "yes"}\n', b"[true]\n", b""):
            with tempfile.TemporaryDirectory(prefix="fb-appr-") as tmp:
                path = os.path.join(tmp, "s.sock")
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(path)
                listener.listen(1)

                def answer(listener: socket.socket = listener, reply: bytes = reply) -> None:
                    conn, _ = listener.accept()
                    with conn:
                        conn.recv(65536)
                        conn.sendall(reply)

                threading.Thread(target=answer, daemon=True).start()
                server, out = self.server({SOCKET_ENV: path, TOKEN_ENV: "t"})
                server.handle_line(call(1))
                result = permission(out.next())
                listener.close()
                self.assertEqual(result["behavior"], "deny", reply)
                self.assertIn(result["message"], (DENIED_BAD_ANSWER, DENIED_UNREACHABLE))

    def test_protocol_errors(self) -> None:
        server, out = self.server({})
        server.handle_line("{nope")
        self.assertEqual(out.next()["error"]["code"], -32700)
        server.handle_line('{"jsonrpc":"2.0","id":"x","method":"resources/list"}')
        self.assertEqual(
            out.next(),
            {"jsonrpc": "2.0", "id": "x", "error": {"code": -32601, "message": "Method not found: resources/list"}},
        )
        server.handle_line(call(3, name="other"))
        self.assertEqual(out.next()["error"]["code"], -32602)
        server.handle_line('{"jsonrpc":"2.0","method":"notifications/initialized"}')
        server.handle_line('{"jsonrpc":"2.0","id":4,"result":{}}')
        server.handle_line('{"jsonrpc":"2.0","id":0,"method":"ping"}')
        self.assertEqual(out.next(), {"jsonrpc": "2.0", "id": 0, "result": {}})

    def test_bad_tool_arguments_deny(self) -> None:
        server, out = self.server({SOCKET_ENV: "/nonexistent", TOKEN_ENV: "t"})
        server.handle_line(call(1, tool_name=""))
        self.assertEqual(permission(out.next())["behavior"], "deny")

    def test_initialize_negotiates_protocol_version(self) -> None:
        server, out = self.server({})
        server.handle_line('{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}')
        self.assertEqual(out.next()["result"]["protocolVersion"], "2025-06-18")
        server.handle_line('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2099-01-01"}}')
        result = out.next()["result"]
        self.assertEqual(result["protocolVersion"], "2025-11-25")
        self.assertEqual(result["capabilities"], {"tools": {}})
        self.assertEqual(result["serverInfo"]["name"], APPROVAL_MCP_SERVER)


class PermissionServerEndToEndTests(BrokerTestCase):
    """Runs the server exactly as Claude would, from a workspace that tries to shadow stdlib modules."""

    def setUp(self) -> None:
        super().setUp()
        self.recorder = Recorder()
        self.channel = self.broker.open_channel("topic-1", self.recorder)
        self.workspace = tempfile.TemporaryDirectory(prefix="fb-ws-")
        for module in ("json", "socket", "feishu_bridge"):
            Path(self.workspace.name, f"{module}.py").write_text("raise SystemExit('shadowed module imported')\n")
        args = claude_permission_args(self.channel)
        server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"][APPROVAL_MCP_SERVER]
        self.process = subprocess.Popen(
            [server["command"], *server["args"]],
            cwd=self.workspace.name,
            env={**os.environ, **server["env"]},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def tearDown(self) -> None:
        self.process.stdin.close()
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=WAIT)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdout.close()
        self.process.stderr.close()
        self.workspace.cleanup()
        super().tearDown()

    def _read(self) -> None:
        for line in self.process.stdout:
            self.lines.put(line)

    def send(self, message: dict | str) -> None:
        self.process.stdin.write((message if isinstance(message, str) else json.dumps(message)) + "\n")
        self.process.stdin.flush()

    def receive(self) -> dict:
        try:
            return json.loads(self.lines.get(timeout=WAIT))
        except queue.Empty:
            stderr = self.process.stderr.read() if self.process.poll() is not None else ""
            self.fail(f"no reply from MCP server; stderr: {stderr}")

    def handshake(self) -> None:
        self.send({"jsonrpc": "2.0", "id": "server-discover-1", "method": "server/discover", "params": {}})
        self.assertEqual(self.receive()["error"]["code"], -32601)
        self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        init = self.receive()
        self.assertEqual(init["id"], 0)
        self.assertEqual(init["result"]["protocolVersion"], "2025-11-25")
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = self.receive()["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], [APPROVAL_TOOL])
        self.assertEqual(tools[0]["inputSchema"]["required"], ["tool_name", "input"])

    def test_allow_round_trip(self) -> None:
        self.handshake()
        tool_input = {"command": "echo 你好 > out.txt", "description": "写文件"}
        self.send(call(2, "Bash", tool_input))
        request = self.recorder.next()
        self.assertEqual(request.summary, "Bash: echo 你好 > out.txt")
        self.assertEqual(request.tool_input, tool_input)
        self.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})  # still responsive while blocked
        self.assertEqual(self.receive(), {"jsonrpc": "2.0", "id": 3, "result": {}})
        self.broker.resolve("topic-1", True)
        reply = self.receive()
        self.assertEqual(reply["id"], 2)
        self.assertEqual(permission(reply), {"behavior": "allow", "updatedInput": tool_input})

    def test_deny_round_trip_with_reason(self) -> None:
        self.handshake()
        self.send(call(2, "Bash", {"command": "rm -rf build"}))
        self.recorder.next()
        self.broker.resolve("topic-1", False, "build 里有要保留的东西")
        self.assertEqual(
            permission(self.receive()),
            {"behavior": "deny", "message": f"{DENIED_BY_USER}：build 里有要保留的东西"},
        )

    def test_cancelled_call_withdraws_request_without_reply(self) -> None:
        self.handshake()
        self.send(call(2, "Bash", {"command": "make"}))
        self.recorder.next()
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}})
        self.assertTrue(wait_until(lambda: self.broker.pending("topic-1") is None))
        self.send({"jsonrpc": "2.0", "id": 9, "method": "ping"})
        self.assertEqual(self.receive()["id"], 9)  # no reply for the cancelled id came first

    def test_client_exit_withdraws_request(self) -> None:
        self.handshake()
        self.send(call(2, "Bash", {"command": "make"}))
        self.recorder.next()
        self.process.kill()
        self.process.wait()
        self.assertTrue(wait_until(lambda: self.broker.pending("topic-1") is None))


if __name__ == "__main__":
    unittest.main()
