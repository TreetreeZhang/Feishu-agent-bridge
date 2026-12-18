"""Each agent run in its own systemd scope with a memory limit (`agent_memory_max`).

A run that eats all memory (a test suite, a big build) then hits its own limit: the kernel kills the hungriest
process inside that run, usually a tool the agent started, which the agent sees fail and can report. Without it,
every run shares the bridge service's cgroup, so the machine swaps to a halt or the OOM killer (or systemd-oomd)
takes the whole bridge with all other runs.

Only for a bridge running as a systemd user service (`feishu-bridge install-service`). The scopes are named after
that service and bound to it, so stopping the service stops them. A restart does not reach a bound scope, and a
crashed bridge cannot kill its runs, so the leftovers of an earlier instance are stopped when the bridge starts,
before it resumes interrupted runs.
"""

from __future__ import annotations

import logging
import secrets
import subprocess
from collections.abc import Callable
from pathlib import Path

LOGGER = logging.getLogger(__name__)
PROBE_TIMEOUT_SECONDS = 30


class MemoryScope:
    """Wraps agent commands in `systemd-run --user --scope` with MemoryMax=`limit`, bound to `service`."""

    def __init__(self, limit: str, service: str, *, systemd_run: str = "systemd-run", systemctl: str = "systemctl"):
        self.limit = limit
        self.service = service
        self.unit_prefix = service.removesuffix(".service") + "-agent-"
        self.systemd_run = systemd_run
        self.systemctl = systemctl

    def wrap(self, command: list[str]) -> list[str]:
        # systemd-run --scope execs the command in place: same pid, process group, cwd, environment and pipes.
        return [
            self.systemd_run,
            "--user",
            "--scope",
            "--quiet",
            "--collect",
            f"--unit={self.unit_prefix}{secrets.token_hex(6)}.scope",
            "--description=Feishu bridge agent run",
            "-p",
            f"MemoryMax={self.limit}",
            "-p",
            "MemorySwapMax=0",  # hit the limit instead of slowly swapping
            "-p",
            "OOMPolicy=continue",  # only the killed process ends; the agent sees its tool fail and carries on
            "-p",
            f"BindsTo={self.service}",
            "--",
            *command,
        ]

    def stop_leftovers(self, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
        """Stop the agent scopes of an earlier instance of this service (they outlive a restart or crash)."""
        pattern = f"{self.unit_prefix}*.scope"
        try:
            result = run(
                [self.systemctl, "--user", "stop", pattern],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT_SECONDS * 4,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.warning("could not stop leftover agent scopes %s: %s", pattern, exc)
            return
        if result.returncode:
            LOGGER.warning("could not stop leftover agent scopes %s: %s", pattern, result.stderr.strip())


def own_service(cgroup: str) -> str | None:
    """The systemd user service this process runs in, from /proc/self/cgroup (cgroup v2); None outside one."""
    for line in cgroup.splitlines():
        if not line.startswith("0::"):
            continue
        parts = line[3:].strip().split("/")
        under_user_manager = any(part.startswith("user@") and part.endswith(".service") for part in parts[:-1])
        if under_user_manager and parts[-1].endswith(".service") and not parts[-1].startswith("user@"):
            return parts[-1]
    return None


def memory_scope(
    limit: str | None,
    *,
    cgroup_file: Path = Path("/proc/self/cgroup"),
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[MemoryScope | None, str]:
    """(scope, note for the startup log); the scope is None when the limit is off or cannot be applied.

    When it can, the scopes an earlier instance left behind are stopped first.
    """
    if not limit:
        return None, "每次运行内存上限：未设置"
    try:
        service = own_service(cgroup_file.read_text())
    except OSError:
        service = None
    if service is None:
        return None, f"每次运行内存上限 {limit} 未生效：只在以 systemd 用户服务运行时可用"
    scope = MemoryScope(limit, service)
    try:
        probe = run(scope.wrap(["true"]), capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
        failure = (probe.stderr.strip() or f"退出码 {probe.returncode}") if probe.returncode else ""
    except (OSError, subprocess.SubprocessError) as exc:
        failure = str(exc)
    if failure:
        return None, f"每次运行内存上限 {limit} 未生效：systemd-run 失败（{failure}）"
    scope.stop_leftovers(run)
    return scope, f"每次运行内存上限：{limit}（systemd scope，绑定 {service}）"
