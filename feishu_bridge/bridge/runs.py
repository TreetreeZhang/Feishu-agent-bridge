"""Agent runs: a topic message through its agent, with a live status message, one retry, /status and /stop."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import replace

from feishu_bridge.bridge.core import BridgeCore, Incoming, RunningTask
from feishu_bridge.bridge.prompts import build_prompt
from feishu_bridge.commands import is_retry_text
from feishu_bridge.config import AgentProfile
from feishu_bridge.lark import ProgressReply, escape_markdown, mention
from feishu_bridge.runners.base import (
    AgentCancelled,
    AgentResult,
    AgentRunner,
    RunHooks,
    RunRequest,
    TransientAgentError,
)
from feishu_bridge.store import Session

LOGGER = logging.getLogger(__name__)

RETRY_HINT = "\n\n@我 `/retry` 重试"
DELIVERY_FAILED = "结果已生成，但发送到飞书失败：{error}。@我 `/retry` 重新执行"
LOCAL_BUSY = "本地会话正在执行，请等待完成后 `/retry`；避免两端同时续聊"


class AgentRuns(BridgeCore):
    def _run_agent(self, incoming: Incoming, session: Session | None) -> tuple[str, str]:
        key = incoming.key
        profile = self.profile_for(session)
        agent = self._agent_for(session, profile)
        runner = self.runner_for(agent)
        access = self.access_for(incoming, agent)
        if self._readonly_unavailable(access, agent):
            raise PermissionError(
                f"沙箱已关闭，{agent} 无法保证只读运行。"
                "请让 owner 发起，或由 owner `/use claude` 切换到 Claude（支持只读）。"
            )
        if is_retry_text(incoming.text):
            pending = self.store.get_pending_request(key)
            if pending is None:
                raise ValueError("当前话题没有可重试的原始请求")
            if pending.sender_id != incoming.sender_id:
                raise PermissionError("只有原请求发送者可以重试；其他用户请重新发送请求")
            request_text = pending.prompt
        else:
            request_text = incoming.text
            self.store.save_pending_request(key, request_text, incoming.sender_id)
        model_override = session.model_override if session is not None else ""
        model = model_override or profile.model
        known_thread = [session.thread_id if session is not None else ""]

        link = self.store.get_sync_link(key)
        syncing = bool(link and link["enabled"])
        if syncing and self.mirror.local_busy(link, self.claude_agents):
            raise RuntimeError(LOCAL_BUSY)

        def save(thread_id: str) -> None:
            self.store.save_session(
                replace(self._new_session(incoming, thread_id, profile, model_override), agent=agent)
            )

        def on_session(thread_id: str) -> None:
            if thread_id and thread_id != known_thread[0]:
                known_thread[0] = thread_id
                save(thread_id)

        def body(task: RunningTask) -> AgentResult:
            channel = self._open_approvals(incoming, task) if access == "ask" else None
            hooks = self._hooks(task, on_session)

            def make_request() -> RunRequest:
                thread_id = known_thread[0]
                return RunRequest(
                    folder=incoming.binding.path,
                    prompt=build_prompt(
                        incoming.binding,
                        request_text,
                        is_new=not thread_id,
                        access=access,
                        origin=incoming.message_id if syncing else "",
                    ),
                    thread_id=thread_id,
                    access=access,
                    model=model,
                    model_provider=profile.model_provider,
                    approval=channel,
                    cancel=task.cancel,
                )

            try:
                result = self._run_with_retry(runner, make_request, hooks, task)
            finally:
                if channel is not None and self.approvals is not None:
                    self.approvals.close_channel(channel)
                if syncing:
                    # Bridge-originated turns already have a progress/final reply in this topic.
                    # Advance the watcher past them to prevent echoing them back.
                    self.mirror.skip_to_end(key)
            save(result.thread_id or known_thread[0])
            return result

        return self._run_with_progress(
            incoming,
            self._title(profile, model),
            body,
            retry_hint=True,
            on_delivered=lambda: self.store.clear_pending_request(key),
        )

    def _run_with_retry(
        self,
        runner: AgentRunner,
        make_request: Callable[[], RunRequest],
        hooks: RunHooks,
        task: RunningTask,
    ) -> AgentResult:
        """Run once; after a TransientAgentError wait (cancel-aware) and retry once, resuming if possible."""
        progress, cancel = task.progress, task.cancel
        retried = False
        while True:
            try:
                return runner.run(make_request(), hooks)
            except TransientAgentError as exc:
                if retried or cancel.is_set():
                    raise
                retried = True
                delay = self.retry_delay_seconds
                LOGGER.warning("transient agent failure, retrying in %ss: %s", delay, exc)
                progress.status(f"模型繁忙或连接中断，{delay:g} 秒后自动重试…")
                if cancel.wait(delay):
                    raise AgentCancelled("已停止") from exc
                progress.status("")

    def _run_with_progress(
        self,
        incoming: Incoming,
        title: str,
        body: Callable[[RunningTask], AgentResult],
        *,
        retry_hint: bool,
        on_delivered: Callable[[], None] | None = None,
    ) -> tuple[str, str]:
        """Run `body` with a live status message, registered for /status and /stop; returns (outcome, error).

        `on_delivered` runs once the answer reached Feishu (e.g. to drop the pending /retry request).
        """
        cancel = threading.Event()
        progress = self.progress_factory(
            self.lark, incoming.message_id, self.config.stream_update_interval_seconds, title=title
        )
        task = RunningTask(incoming.key, incoming.message_id, incoming.sender_id, title, cancel, progress)
        with self.running_lock:
            self.running[incoming.key] = task
        if self.shutting_down.is_set():
            cancel.set()
        notify = mention(incoming.sender_id)
        try:
            try:
                result = body(task)
            except Exception as exc:  # noqa: BLE001 - every failure is reported in the topic
                hint = retry_hint and self.store.get_pending_request(incoming.key) is not None
                if cancel.is_set() or isinstance(exc, AgentCancelled):
                    LOGGER.info("task %s stopped: %s", incoming.message_id, exc)
                    reason = "服务重启，任务已中止。" if self.shutting_down.is_set() else "已停止。"
                    self._finish_quietly(progress, reason + (RETRY_HINT if hint else ""), "stopped", notify)
                    return "stopped", str(exc) or "stopped"
                LOGGER.warning("task %s failed: %s", incoming.message_id, exc, exc_info=True)
                text = f"处理失败：{escape_markdown(str(exc))}" + (RETRY_HINT if hint else "")
                self._finish_quietly(progress, text, "failed", notify)
                return "failed", str(exc)
            try:
                progress.finish(result.text, outcome="done", summary=self._summary(result), mention=notify)
            except Exception as exc:  # noqa: BLE001 - keep the answer recoverable and /retry possible
                LOGGER.warning(
                    "answer for %s could not be delivered (%s); full text follows:\n%s",
                    incoming.message_id,
                    exc,
                    result.text,
                )
                try:
                    text = DELIVERY_FAILED.format(error=escape_markdown(str(exc)))
                    self.lark.reply(
                        incoming.message_id, f"{notify} {text}".strip(), f"undelivered-{incoming.message_id}"
                    )
                except Exception:  # noqa: BLE001 - Feishu is failing; the journal has the answer
                    LOGGER.warning("delivery-failure notice for %s failed too", incoming.message_id, exc_info=True)
                return "failed", f"answer not delivered: {exc}"
            if on_delivered is not None:
                on_delivered()
            return "done", ""
        finally:
            with self.running_lock:
                if self.running.get(incoming.key) is task:
                    del self.running[incoming.key]

    @staticmethod
    def _finish_quietly(progress: ProgressReply, text: str, outcome: str, notify: str) -> None:
        """Finish a failed/stopped run; a delivery error must not hide the original outcome."""
        try:
            progress.finish(text, outcome=outcome, mention=notify)
        except Exception:  # noqa: BLE001
            LOGGER.warning("could not deliver the %s notice", outcome, exc_info=True)

    def _hooks(
        self, task: RunningTask, on_session: Callable[[str], None] | None = None, *, text: bool = True
    ) -> RunHooks:
        """Run hooks that feed the status message and the task's own progress tracking."""

        def on_step(label: str) -> None:
            label = " ".join(label.split())
            if label:
                task.step_count += 1
                task.last_step = label[:160]
            if task.approval_shown:
                self._sync_approval_status(task)
            task.progress.step(label)

        def on_text(value: str) -> None:
            if task.approval_shown:
                self._sync_approval_status(task)
            task.progress.text(value)

        return RunHooks(on_text=on_text if text else None, on_step=on_step, on_session=on_session)

    def cancel_all(self) -> None:
        """Stop every running task (service shutdown)."""
        self.shutting_down.set()
        with self.running_lock:
            tasks = list(self.running.values())
        for task in tasks:
            task.cancel.set()

    @staticmethod
    def _title(profile: AgentProfile, model: str) -> str:
        return profile.name if not model or model == profile.name else f"{profile.name} · {model}"

    @staticmethod
    def _summary(result: AgentResult) -> str:
        parts = []
        if result.cost_usd is not None:
            parts.append(f"${result.cost_usd:.2f}" if result.cost_usd >= 0.01 else f"${result.cost_usd:.3f}")
        if result.turns:
            parts.append(f"{result.turns} 轮")
        return " · ".join(parts)
