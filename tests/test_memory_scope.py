"""`agent_memory_max`: each agent run in its own memory-limited systemd scope."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from feishu_bridge.config import load_config, unknown_keys
from feishu_bridge.runners import build_runners
from feishu_bridge.runners.base import AgentError, run_streaming
from feishu_bridge.runners.scope import MemoryScope, memory_scope, own_service

SERVICE_CGROUP = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/feishu-codex-bridge.service\n"


class FakeRun:
    """subprocess.run stand-in: records argv and answers with `returncode`/`stderr`."""

    def __init__(self, returncode: int = 0, stderr: str = "") -> None:
        self.calls: list[list[str]] = []
        self.returncode, self.stderr = returncode, stderr

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)


class ConfigTests(unittest.TestCase):
    def load(self, **changes):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            raw = {"folders": [{"path": temp, "chat_id": "oc_chat"}], **changes}
            path.write_text(json.dumps(raw), encoding="utf-8")
            return load_config(path, which=lambda name: None, sandbox_probe=lambda: True)

    def test_sizes_and_shares_of_memory(self) -> None:
        self.assertIsNone(self.load().agent_memory_max)
        self.assertIsNone(self.load(agent_memory_max=None).agent_memory_max)
        for value, stored in (("60%", "60%"), (" 36g ", "36G"), ("1.5T", "1.5T"), ("512M", "512M"), ("100%", "100%")):
            with self.subTest(value=value):
                self.assertEqual(self.load(agent_memory_max=value).agent_memory_max, stored)
        self.assertEqual(unknown_keys({"agent_memory_max": "60%"}), [])

    def test_unusable_limits_are_refused(self) -> None:
        for value in ("0%", "101%", "100M", "268435455", "60 %", "lots", "", 36, True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "agent_memory_max"):
                self.load(agent_memory_max=value)


class ScopeTests(unittest.TestCase):
    def test_own_service_is_found_only_under_the_user_manager(self) -> None:
        self.assertEqual(own_service("1:name=systemd:/x\n" + SERVICE_CGROUP), "feishu-codex-bridge.service")
        for cgroup in (
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/vte-spawn-1.scope\n",  # a terminal
            "0::/user.slice/user-1000.slice/session-3.scope\n",  # an ssh login
            "0::/system.slice/feishu.service\n",  # a system service: no user scopes
            "0::/user.slice/user-1000.slice/user@1000.service\n",
            "",
        ):
            with self.subTest(cgroup=cgroup):
                self.assertIsNone(own_service(cgroup))

    def test_wrap_names_limits_and_binds_each_run(self) -> None:
        scope = MemoryScope("60%", "feishu-codex-bridge.service")
        first, second = scope.wrap(["claude", "-p", "hi"]), scope.wrap(["claude"])
        self.assertEqual(first[:5], ["systemd-run", "--user", "--scope", "--quiet", "--collect"])
        self.assertEqual(first[-4:], ["--", "claude", "-p", "hi"])
        options = first[: first.index("--")]
        properties = [options[index + 1] for index, arg in enumerate(options) if arg == "-p"]
        self.assertEqual(
            properties,
            ["MemoryMax=60%", "MemorySwapMax=0", "OOMPolicy=continue", "BindsTo=feishu-codex-bridge.service"],
        )
        units = [next(arg for arg in argv if arg.startswith("--unit=")) for argv in (first, second)]
        self.assertTrue(all(unit.startswith("--unit=feishu-codex-bridge-agent-") for unit in units))
        self.assertTrue(all(unit.endswith(".scope") for unit in units))
        self.assertNotEqual(units[0], units[1])

    def test_memory_scope_probes_then_stops_leftovers(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cgroup = Path(temp) / "cgroup"
            cgroup.write_text(SERVICE_CGROUP)
            run = FakeRun()
            scope, note = memory_scope("60%", cgroup_file=cgroup, run=run)
            self.assertEqual((scope.limit, scope.service), ("60%", "feishu-codex-bridge.service"))
            self.assertIn("60%", note)
            probe, stop = run.calls
            self.assertEqual(probe[-2:], ["--", "true"])
            self.assertEqual(stop, ["systemctl", "--user", "stop", "feishu-codex-bridge-agent-*.scope"])

            failing = FakeRun(1, "Failed to connect to bus")
            scope, note = memory_scope("60%", cgroup_file=cgroup, run=failing)
            self.assertIsNone(scope)
            self.assertIn("Failed to connect to bus", note)
            self.assertEqual(len(failing.calls), 1)  # nothing is stopped when scopes cannot be made

            cgroup.write_text("0::/user.slice/user-1000.slice/session-3.scope\n")
            run = FakeRun()
            scope, note = memory_scope("60%", cgroup_file=cgroup, run=run)
            self.assertIsNone(scope)
            self.assertIn("systemd 用户服务", note)
            self.assertEqual(run.calls, [])
        self.assertEqual(memory_scope(None, run=run), (None, "每次运行内存上限：未设置"))

    def test_build_runners_hands_the_scope_to_every_runner(self) -> None:
        config = SimpleNamespace(
            claude_cli="claude",
            codex_cli="codex",
            cursor_cli="cursor-agent",
            agent_timeout_seconds=None,
            idle_timeout_seconds=3600,
            disable_agent_sandbox=False,
            codex_args=(),
        )
        scope = MemoryScope("60%", "feishu-codex-bridge.service")
        self.assertTrue(all(runner.scope is scope for runner in build_runners(config, scope).values()))
        self.assertTrue(all(runner.scope is None for runner in build_runners(config).values()))


class PassThroughScope(MemoryScope):
    """Records what would be wrapped and runs it unwrapped."""

    def __init__(self) -> None:
        super().__init__("8G", "test.service")
        self.wrapped: list[list[str]] = []

    def wrap(self, command):
        self.wrapped.append(list(command))
        return list(command)


class RunStreamingTests(unittest.TestCase):
    def test_the_command_runs_in_the_scope(self) -> None:
        scope, lines = PassThroughScope(), []
        command = [sys.executable, "-c", "print('{}')"]
        with tempfile.TemporaryDirectory() as temp:
            run_streaming(command, Path(temp), 10, lines.append, "agent", scope=scope)
        self.assertEqual(scope.wrapped, [command])
        self.assertEqual(lines, ["{}\n"])

    def test_a_killed_run_mentions_the_memory_limit(self) -> None:
        command = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(AgentError, "被信号 9 终止（每次运行的内存上限是 8G"):
                run_streaming(command, Path(temp), 10, lambda line: None, "agent", scope=PassThroughScope())
            with self.assertRaises(AgentError) as unscoped:
                run_streaming(command, Path(temp), 10, lambda line: None, "agent")
        self.assertNotIn("内存上限", str(unscoped.exception))


if __name__ == "__main__":
    unittest.main()
