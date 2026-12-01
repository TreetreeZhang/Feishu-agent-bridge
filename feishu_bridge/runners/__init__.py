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


def build_runners(config: BridgeConfig) -> dict[str, AgentRunner]:
    timeouts = {"idle_timeout_seconds": config.idle_timeout_seconds}
    sandbox = {"disable_sandbox": config.disable_agent_sandbox}
    return {
        "claude": SubprocessClaude(config.claude_cli, config.agent_timeout_seconds, **timeouts),
        "codex": SubprocessCodex(
            config.codex_cli, config.agent_timeout_seconds, config.codex_args, **timeouts, **sandbox
        ),
        "cursor": SubprocessCursor(config.cursor_cli, config.agent_timeout_seconds, **timeouts, **sandbox),
    }
