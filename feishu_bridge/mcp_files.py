"""Stdio MCP server: a member's (read-only) Claude run works on its topic's attachments with commands.

The run's Edit and Write tools are limited to the attachment directories by Claude's permission rules, which cannot
limit a shell. This server has one tool, run, whose commands go through feishu_bridge.confine: the operating system
keeps them inside the same directories. The bridge configures the directories; the agent cannot change them.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, TextIO

from feishu_bridge import confine
from feishu_bridge.mcp_permission import PermissionServer

DIRS_ENV = "FEISHU_BRIDGE_FILES_DIRS"  # JSON list; the first is the working directory, the last holds HOME and TMPDIR
DEFAULT_TIMEOUT, MAX_TIMEOUT = 120, 600
MAX_OUTPUT = 30_000  # bytes given back to the agent: the beginning and the end
MIN_FREE_BYTES = 5 << 30  # a command that fills the disk below this is stopped
_PR_SET_CHILD_SUBREAPER = 36


def files_server(dirs: tuple[Path, ...]) -> dict[str, Any]:
    """The mcpServers entry that starts this server for `dirs`."""
    from feishu_bridge.runners.base import FILES_MODULE

    package_root = str(Path(__file__).resolve().parent.parent)
    # Same bootstrap as the approval server: never import from the agent's workspace.
    bootstrap = (
        "import sys; sys.path[:] = [p for p in sys.path if p not in ('', '.')]; "
        f"sys.path.insert(0, {package_root!r}); from {FILES_MODULE} import main; main()"
    )
    env = {DIRS_ENV: json.dumps([str(path) for path in dirs], ensure_ascii=False)}
    return {"type": "stdio", "command": sys.executable, "args": ["-c", bootstrap], "env": env}


def _children() -> list[int]:
    found: list[int] = []
    for task in os.listdir("/proc/self/task"):
        try:
            found += map(int, Path(f"/proc/self/task/{task}/children").read_text().split())
        except OSError:  # the thread ended meanwhile
            continue
    return found


def _kill_children(seconds: float = 5.0) -> None:
    """Kill everything a command left running: orphans come to this process, their subreaper (see main())."""
    deadline = time.monotonic() + seconds
    while (children := _children()) and time.monotonic() < deadline:
        for pid in children:
            try:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            except (ProcessLookupError, ChildProcessError):
                continue


class _Output:
    """The first and last MAX_OUTPUT / 2 bytes of a stream."""

    def __init__(self) -> None:
        self.head, self.tail, self.dropped = b"", b"", 0

    def read(self, stream: Any) -> None:
        half = MAX_OUTPUT // 2
        while chunk := stream.read1(65536):
            room = half - len(self.head)
            self.head += chunk[:room]
            tail = self.tail + chunk[max(room, 0) :]
            self.dropped += max(0, len(tail) - half)
            self.tail = tail[-half:]

    def text(self) -> str:
        middle = f"\n…（省略 {self.dropped} 字节）…\n".encode() if self.dropped else b""
        return (self.head + middle + self.tail).decode("utf-8", errors="replace")


class Commands:
    def __init__(self, dirs: list[str]) -> None:
        self.dirs = dirs
        self._lock = threading.Lock()  # one command at a time: _kill_children() would take the others with it

    def run(self, command: str, timeout: float) -> tuple[str, bool]:
        """(output with the exit status, whether it failed)."""
        with self._lock:
            private = os.path.join(self.dirs[-1], ".tmp")
            os.makedirs(private, mode=0o700, exist_ok=True)
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": private, "TMPDIR": private, "LANG": "C.UTF-8"}
            process = subprocess.Popen(
                [sys.executable, "-I", confine.__file__, json.dumps({"write": self.dirs}), "/bin/bash", "-c", command],
                cwd=self.dirs[0],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            output = _Output()
            reader = threading.Thread(target=output.read, args=(process.stdout,), daemon=True)
            reader.start()
            try:
                note = self._wait(process, timeout)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                _kill_children()
                reader.join(5)
                if not reader.is_alive():
                    process.stdout.close()
            code = process.returncode
            status = note or ("" if code == 0 else f"退出码 {code}")
            text = output.text()
            return "\n".join(part for part in (text.rstrip(), f"（{status}）" if status else "") if part), bool(status)

    def _wait(self, process: subprocess.Popen, timeout: float) -> str:
        """Wait for the command; the reason when it has to be stopped."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                process.wait(0.5)
                return ""
            except subprocess.TimeoutExpired:
                pass
            if time.monotonic() >= deadline:
                return f"超过 {timeout:g} 秒，已终止"
            if shutil.disk_usage(self.dirs[0]).free < MIN_FREE_BYTES:
                return "磁盘空间不足，已终止"


class FilesServer(PermissionServer):
    """run over the MCP stdio transport (reuses the approval server's JSON-RPC plumbing)."""

    def __init__(self, reader: TextIO, writer: TextIO, environ: dict[str, str] | None = None) -> None:
        from feishu_bridge.runners.base import FILES_MCP_SERVER, FILES_RUN_TOOL

        environ = dict(os.environ if environ is None else environ)
        super().__init__(reader, writer, environ)
        self.server_name, self.run_tool = FILES_MCP_SERVER, FILES_RUN_TOOL
        self.commands = Commands(json.loads(environ[DIRS_ENV]))

    def tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": self.run_tool,
                "description": (
                    "在本话题的附件目录里执行一条 bash 命令，用来修改、转换、移动、删除或打包附件。"
                    f"工作目录是 {self.commands.dirs[0]}；只能读写 {'、'.join(self.commands.dirs)}，"
                    "能用系统自带的程序（/usr/bin 里的 python3、zip、ffmpeg 等），"
                    "读不到其他文件，不能联网，不能建链接；chmod、chown 和改时间戳不起作用。"
                    "命令结束后，它留下的后台进程会被终止。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout": {
                            "type": "number",
                            "description": f"秒，默认 {DEFAULT_TIMEOUT}，最多 {MAX_TIMEOUT}",
                        },
                    },
                    "required": ["command"],
                },
            }
        ]

    def call_tool(self, request_id: Any, name: str, arguments: dict[str, Any]) -> None:
        command, timeout = arguments.get("command"), arguments.get("timeout", DEFAULT_TIMEOUT)
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            text, is_error = "缺少参数 command", True
        elif isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not timeout > 0:
            text, is_error = "参数 timeout 必须是正数", True
        else:
            try:
                text, is_error = self.commands.run(command, min(timeout, MAX_TIMEOUT))
            except Exception as exc:  # noqa: BLE001 - report, never crash the server
                text, is_error = f"命令没有执行：{exc}", True
        content = [{"type": "text", "text": text or "（没有输出）"}]
        self._result(request_id, {"content": content, "isError": is_error})


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ctypes.CDLL(None).prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)  # for _kill_children()
    try:
        FilesServer(sys.stdin, sys.stdout).serve()
    finally:  # the agent is gone, perhaps in the middle of a command
        _kill_children()


if __name__ == "__main__":
    main()
