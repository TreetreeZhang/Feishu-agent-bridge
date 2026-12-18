"""Coding-agent runners."""

from __future__ import annotations

from feishu_bridge.config import BridgeConfig
from feishu_bridge.runners.base import (
    ACCESS_LEVELS,
    AgentCancelled,
    AgentError,
    AgentResult,
    AgentRunner,
    AgentTimeout,
    ApprovalChannel,
    ProgressCallback,
    RunHooks,
    RunRequest,
    TransientAgentError,
)
from feishu_bridge.runners.claude import SubprocessClaude
from feishu_bridge.runners.codex import SubprocessCodex
from feishu_bridge.runners.cursor import SubprocessCursor
from feishu_bridge.runners.scope import MemoryScope

__all__ = [
    "ACCESS_LEVELS",
    "AgentCancelled",
    "AgentError",
    "AgentResult",
    "AgentRunner",
    "AgentTimeout",
    "ApprovalChannel",
    "ProgressCallback",
    "RunHooks",
    "RunRequest",
    "SubprocessClaude",
    "SubprocessCodex",
    "SubprocessCursor",
    "TransientAgentError",
    "build_runners",
]


def build_runners(config: BridgeConfig, scope: MemoryScope | None = None) -> dict[str, AgentRunner]:
    """The agent runners; with `scope` every run gets its own memory-limited systemd scope."""
    common = {"idle_timeout_seconds": config.idle_timeout_seconds, "scope": scope}
    sandbox = {"disable_sandbox": config.disable_agent_sandbox}
    return {
        "claude": SubprocessClaude(config.claude_cli, config.agent_timeout_seconds, **common),
        "codex": SubprocessCodex(
            config.codex_cli, config.agent_timeout_seconds, config.codex_args, **common, **sandbox
        ),
        "cursor": SubprocessCursor(config.cursor_cli, config.agent_timeout_seconds, **common, **sandbox),
    }
