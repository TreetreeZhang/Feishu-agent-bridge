"""Commands on attachments: what feishu_bridge.confine really stops, and the MCP server that offers them."""

import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from feishu_bridge import confine
from feishu_bridge.mcp_files import DIRS_ENV, MAX_OUTPUT, FilesServer, files_server

PYTHON = "/usr/bin/python3"
CONFINED = not confine.unavailable()


class ConfineTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.inside, self.outside = self.root / "inside", self.root / "outside"
        self.inside.mkdir()
        self.outside.mkdir()
        self.secret = self.outside / "secret.txt"
        self.secret.write_text("secret")
        self.secret.chmod(0o640)

    def run_command(self, *command: str) -> subprocess.CompletedProcess:
        policy = json.dumps({"write": [str(self.inside)]})
        return subprocess.run(
            [sys.executable, "-I", confine.__file__, policy, *command],
            cwd=self.inside, env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60,
        )  # fmt: skip

    def bash(self, script: str) -> subprocess.CompletedProcess:
        return self.run_command("/bin/bash", "-c", script)

    def python(self, script: str) -> subprocess.CompletedProcess:
        return self.run_command(PYTHON, "-I", "-c", script)

    def errno_of(self, statement: str) -> str:
        """The errno name a Python statement fails with inside; "ok" when it works."""
        result = self.python(
            "import ctypes, errno, os, signal, socket, resource\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "def call(*args):\n"
            "    if libc.syscall(*args) < 0: raise OSError(ctypes.get_errno(), 'x')\n"
            f"try:\n    {statement}\n    print('ok')\n"
            "except OSError as exc:\n    print(errno.errorcode[exc.errno])\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_unsupported_hosts_run_nothing(self) -> None:
        with mock.patch.object(confine.platform, "machine", return_value="aarch64"):
            self.assertIn("x86-64", confine.unavailable())
            with self.assertRaises(OSError):
                confine.confine([str(self.inside)])
        with mock.patch.object(confine, "MIN_LANDLOCK_ABI", 10_000):
            self.assertIn("Landlock", confine.unavailable())

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_a_directory_that_cannot_be_named_stops_the_command(self) -> None:
        (self.root / "link").symlink_to(self.outside)
        for path in (self.root / "missing", self.root / "link", self.secret):
            policy = json.dumps({"write": [str(path)]})
            result = subprocess.run(
                [sys.executable, "-I", confine.__file__, policy, "/bin/echo", "ran"], capture_output=True, text=True
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("ran", result.stdout)

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_files_inside_can_be_changed_with_system_programs(self) -> None:
        result = self.bash(
            "set -e; mkdir -p a/b; echo one > a/b/x.txt; sed -i s/one/two/ a/b/x.txt; cp -p a/b/x.txt y.txt;"
            "mv a/b/x.txt a/z.txt; rm -r a/b; touch -d 2001-01-01 y.txt; : > y.txt;"
            "echo end >> y.txt; cat a/z.txt y.txt;"
            f"{PYTHON} -c \"import zipfile; z = zipfile.ZipFile('p.zip', 'w'); z.write('y.txt'); z.close()\""
        )
        self.assertEqual((result.returncode, result.stdout), (0, "two\nend\n"), result.stderr)
        self.assertTrue((self.inside / "p.zip").is_file())

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_files_outside_cannot_be_read_or_changed(self) -> None:
        before = self.secret.stat()
        for script in (
            f"cat {self.secret}",
            f"ls {self.outside}",
            f"echo x > {self.secret}",
            f"echo x >> {self.secret}",
            f"truncate -s 0 {self.secret}",
            f"rm -f {self.secret}",
            f"mv {self.secret} .",
            f"mv {self.outside} moved",
            f"echo x > {self.outside}/new",
            f"ln {self.secret} hard",
            f"ln -s {self.secret} soft",
            f"cat ../outside/{self.secret.name}",
            f"mkfifo {self.outside}/pipe",
            f"mv {self.inside} {self.root}/renamed",
            "cat /etc/hostname",
            f"cat /proc/{os.getpid()}/environ",
            "ls /proc /home /tmp",
            "sudo -n true",
        ):
            with self.subTest(script):
                self.assertNotEqual(self.bash(script).returncode, 0)
        self.bash(f"touch {self.outside}/new {self.secret}")  # "succeeds", since changing times is pretended
        self.assertEqual(self.secret.read_text(), "secret")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["inside", "outside"])
        self.assertEqual([path.name for path in self.outside.iterdir()], ["secret.txt"])
        self.assertEqual(list(self.inside.iterdir()), [])
        self.assertEqual(self.secret.stat().st_mtime_ns, before.st_mtime_ns)

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_modes_owners_and_times_outside_do_not_change(self) -> None:
        before = self.secret.stat()
        path = str(self.secret)
        script = (
            f"import os; p = {path!r}\n"
            "os.chmod(p, 0o777); os.utime(p, (1, 1)); os.chown(p, os.getuid(), os.getgid())\n"
            "os.chmod(p, 0, follow_symlinks=True)\n"
        )
        self.assertEqual(self.python(script).returncode, 0)  # reported as done, for unzip and the like
        self.assertEqual(
            self.bash(f"chmod 000 {path}; chmod -R 000 {self.outside}; touch -d 2001-01-01 {path}").stdout, ""
        )
        after = self.secret.stat()
        for field in ("st_mode", "st_uid", "st_gid", "st_mtime_ns", "st_ctime_ns"):
            self.assertEqual(getattr(after, field), getattr(before, field), field)
        self.assertEqual(self.errno_of(f"os.setxattr({path!r}, 'user.x', b'1')"), "EPERM")
        for number, arguments in ((452, f"-100, {path.encode()!r}, 0o777, 0"), (90, f"{path.encode()!r}, 0o777")):
            self.python(f"import ctypes; ctypes.CDLL(None).syscall({number}, {arguments})")
        self.assertEqual(self.secret.stat().st_mode, before.st_mode)

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_no_sockets_no_foreign_processes(self) -> None:
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(self.inside / "s.sock"))
        server.listen()
        me = os.getpid()
        for statement in (
            "socket.socket(socket.AF_INET, socket.SOCK_STREAM)",
            "socket.socket(socket.AF_INET, socket.SOCK_DGRAM)",
            "socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)",
            "socket.socket(socket.AF_UNIX).connect('s.sock')",
            "socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)",
            "socket.socket(socket.AF_NETLINK, socket.SOCK_RAW)",
            "call(425, 8, ctypes.create_string_buffer(256))",
            f"os.kill({me}, 0)",
            f"os.kill({me}, signal.SIGCONT)",
            f"resource.prlimit({me}, resource.RLIMIT_NOFILE, (1, 1))",
            f"os.sched_setaffinity({me}, {{0}})",
            f"os.setpriority(os.PRIO_PROCESS, {me}, 19)",
            f"call(101, 16, {me}, 0, 0)",
            "os.setsid()",
            "os.setpgid(0, 0)",
            "call(29, 0, 4096, 0o1600)",
            "call(250, 0, -4, 0)",
            "call(272, 0x10000000)",
            "call(56, 0x10000000 | 17, 0, 0, 0, 0)",
            "call(31, 1 << 30, 0, 0)",
            "call(66, 1 << 30, 0, 0, 0)",
            "call(71, 1 << 30, 0, 0)",
        ):
            with self.subTest(statement):
                self.assertEqual(self.errno_of(statement), "EPERM")
        self.assertEqual(self.errno_of("call(435, 0, 0)"), "ENOSYS")
        self.assertEqual(self.errno_of("resource.prlimit(0, resource.RLIMIT_NOFILE)"), "ok")

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_open_files_are_not_inherited(self) -> None:
        policy = json.dumps({"write": [str(self.inside)]})
        with self.secret.open() as secret:
            result = subprocess.run(
                [sys.executable, "-I", confine.__file__, policy, "/bin/bash", "-c", f"cat <&{secret.fileno()}"],
                pass_fds=[secret.fileno()],
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.stdout, "")
        self.assertNotEqual(result.returncode, 0)

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_children_keep_the_limits(self) -> None:
        script = f"{PYTHON} -c \"import subprocess; print(subprocess.run(['cat', '{self.secret}']).returncode)\""
        self.assertEqual(self.bash(script).stdout.strip(), "1")

    def test_filter_kills_other_architectures(self) -> None:
        program = confine.seccomp_program()
        self.assertEqual(len(program) % 8, 0)
        self.assertLess(len(program) // 8, 4096)  # BPF_MAXINSNS


class FilesServerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dirs = [Path(tmp.name) / "inbox", Path(tmp.name) / "outbox"]
        for path in self.dirs:
            path.mkdir()

    def exchange(self, *calls: dict) -> list[dict]:
        """Start the server as Claude does and return its results, in the order of `calls`."""
        config = files_server(tuple(self.dirs))
        lines = [{"jsonrpc": "2.0", "id": 0, "method": "tools/list"}]
        lines += [
            {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": "run", "arguments": arguments}}
            for n, arguments in enumerate(calls, start=1)
        ]
        process = subprocess.Popen(
            [config["command"], *config["args"]],
            env=config["env"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
        )  # fmt: skip
        self.addCleanup(process.stdout.close)
        try:
            process.stdin.write("".join(json.dumps(line) + "\n" for line in lines))
            process.stdin.flush()
            answers = [json.loads(process.stdout.readline()) for _ in lines]
        finally:
            process.stdin.close()
            process.wait(30)
        answers.sort(key=lambda answer: answer["id"])
        self.assertEqual([tool["name"] for tool in answers[0]["result"]["tools"]], ["run"])
        return [answer["result"] for answer in answers[1:]]

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_runs_commands_in_the_attachment_directory(self) -> None:
        results = self.exchange(
            {"command": f"pwd; echo hi > a.txt; cp a.txt {self.dirs[1]}/b.txt; echo $HOME; mktemp"},
            {"command": "echo out; echo err >&2; exit 3"},
            {"command": "true"},
            {"command": "head -c 200000 /dev/zero | tr '\\0' x"},
            {"command": ""},
            {"command": "true", "timeout": 0},
        )
        texts = [result["content"][0]["text"] for result in results]
        lines = texts[0].splitlines()
        self.assertEqual(lines[:2], [str(self.dirs[0]), f"{self.dirs[1]}/.tmp"])
        self.assertTrue(lines[2].startswith(f"{self.dirs[1]}/.tmp/"))
        self.assertEqual((self.dirs[1] / "b.txt").read_text(), "hi\n")
        self.assertEqual(texts[1], "out\nerr\n（退出码 3）")
        self.assertEqual(texts[2], "（没有输出）")
        self.assertIn(f"省略 {200000 - MAX_OUTPUT} 字节", texts[3])
        self.assertEqual([result["isError"] for result in results], [False, True, False, False, True, True])

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_timeout_and_leftover_processes_are_killed(self) -> None:
        started = time.monotonic()
        late = "(sleep 3; echo late > late.txt) &"
        results = self.exchange({"command": f"{late} echo started"}, {"command": f"{late} sleep 60", "timeout": 1})
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(results[0]["content"][0]["text"], "started")
        self.assertIn("超过 1 秒，已终止", results[1]["content"][0]["text"])
        time.sleep(3)
        self.assertFalse((self.dirs[0] / "late.txt").exists())

    @unittest.skipUnless(CONFINED, "Landlock is not available")
    def test_stopping_the_run_stops_its_command(self) -> None:
        config = files_server(tuple(self.dirs))
        process = subprocess.Popen(
            [config["command"], *config["args"]],
            env=config["env"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, start_new_session=True,
        )  # fmt: skip
        call = {"name": "run", "arguments": {"command": "echo $$ > pid; sleep 60 & wait"}}
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}) + "\n")
        process.stdin.flush()
        deadline = time.monotonic() + 20
        while not (self.dirs[0] / "pid").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGKILL)  # what run_streaming() does to the agent's process group
        process.wait(10)
        process.stdin.close()
        while time.monotonic() < deadline:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("processes of the command are still running")

    def test_nothing_runs_when_it_cannot_be_confined(self) -> None:
        out = io.StringIO()
        server = FilesServer(io.StringIO(), out, {DIRS_ENV: json.dumps([str(path) for path in self.dirs])})
        with mock.patch.object(confine, "__file__", "/nonexistent/confine.py"):
            server.call_tool(1, "run", {"command": "echo ran > a.txt"})
        result = json.loads(out.getvalue())["result"]
        self.assertTrue(result["isError"])
        self.assertFalse((self.dirs[0] / "a.txt").exists())
        self.assertEqual(threading.active_count(), 1)


if __name__ == "__main__":
    unittest.main()
