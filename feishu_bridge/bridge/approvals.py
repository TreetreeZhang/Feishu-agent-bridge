"""Approval relay: post an agent's approval request to the topic and show the pending one on the status line."""

from __future__ import annotations

import logging
import secrets
from typing import TYPE_CHECKING

from feishu_bridge.bridge.core import BridgeCore, Incoming, RunningTask
from feishu_bridge.lark import code_span, mention
from feishu_bridge.runners.base import ApprovalChannel

if TYPE_CHECKING:
    from feishu_bridge.approval import ApprovalRequest

LOGGER = logging.getLogger(__name__)


class ApprovalRelay(BridgeCore):
    def _open_approvals(self, incoming: Incoming, task: RunningTask) -> ApprovalChannel:
        assert self.approvals is not None
        nonce = secrets.token_hex(4)  # request ids restart at a1 with the broker; keep keys unique per run

        def on_request(request: ApprovalRequest) -> None:  # runs on a broker thread
            label = code_span(request.summary or request.tool_name)
            if incoming.owner:
                who = mention(incoming.sender_id)
            else:  # a member's run asking to edit an owner's document: only owners can answer
                owners = " ".join(mention(owner) for owner in sorted(self.config.write_senders))
                who = f"{owners} {mention(incoming.sender_id)} 的任务"
            text = f"{who} 🔐 需要批准：{label}\n\n@我 `/ok` 允许，`/no` 拒绝"
            key = f"approval-{incoming.message_id}-{nonce}-{request.id}"
            try:  # a card with 允许/拒绝 while button clicks can reach the bridge (buttons.py)
                self._post_approval(incoming, task, request, text, key)
            except Exception:  # noqa: BLE001 - the status line still shows the request
                LOGGER.warning("failed to post approval request for %s", incoming.message_id, exc_info=True)
            self._sync_approval_status(task)

        return self.approvals.open_channel(incoming.key, on_request)

    def _sync_approval_status(self, task: RunningTask) -> None:
        """Show the oldest pending approval on the status line, or clear one that is no longer pending.

        Requests can also end without /ok or /no (timeout, agent hang-up) and the broker has no callback
        for that, so the hooks re-check while an approval is shown.
        """
        pending = self.approvals.pending(task.key) if self.approvals is not None else None
        if pending is not None:
            task.approval_shown = True
            task.progress.status(f"等待批准：{pending.summary or pending.tool_name}")
        elif task.approval_shown:
            task.approval_shown = False
            task.progress.status("")
