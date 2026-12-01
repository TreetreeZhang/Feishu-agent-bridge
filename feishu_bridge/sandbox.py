"""Detect whether bubblewrap can start a network namespace on this host."""

from __future__ import annotations

import subprocess


def bwrap_loopback_works() -> bool:
    """Return True when bwrap can configure loopback (Codex/Cursor sandbox prerequisite).

    Hosts that forbid unprivileged user namespaces (e.g. Ubuntu's AppArmor restriction) fail with
    "loopback: Failed RTM_NEWADDR"; on those the bridge runs agents unsandboxed and refuses
    read-only Codex/Cursor requests.
    """
    try:
        result = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-net", "true"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0
