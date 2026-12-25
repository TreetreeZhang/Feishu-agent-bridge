"""Agent runs: a topic message through its agent, with a live status message, one retry, /status and /stop."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from feishu_bridge.attachments import QuotedMessage, quote_prompt
from feishu_bridge.bridge.core import BridgeCore, Incoming, RunningTask
from feishu_bridge.bridge.prompts import RESUME_PROMPT, build_prompt
from feishu_bridge.bridge.write_requests import ASK_PROMPT, ASKED, split_write_request
from feishu_bridge.cards import action_value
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
from feishu_bridge.store import RunRecord, Session

LOGGER = logging.getLogger(__name__)

RETRY_HINT = "\n\n@我 `/retry` 重试"
INTERRUPTED_WILL_RESUME = "服务重启，任务已中断，恢复后会自动继续。"
DELIVERY_FAILED = "结果已生成，但发送到飞书失败：{error}。@我 `/retry` 重新执行"
LOCAL_BUSY = "本地会话正在执行，请等待完成后 `/retry`；避免两端同时续聊"
REQUEST_SUMMARY_CHARS = 80  # of the request, kept with a run's cost for /cost


@dataclass(frozen=True)
class RunInfo:
    """What a run is counted under in /cost."""

    profile: str
    agent: str
    model: str  # "" for the agent's default model
    request: str  # what was asked (shortened when stored)


class AgentRuns(BridgeCore):
    def _run_agent(
        self, incoming: Incoming, session: Session | None, resume: RunRecord | None = None
    ) -> tuple[str, str]:
        """Run the topic's agent on the message (or the /retry request), journaled so a restart can continue it.

        `resume`: continue that interrupted run instead; its journal entry and the pending request stay the
        original's, so /retry still replays the original request.
        """
        key = incoming.key
        profile = self.profile_for(session, incoming.binding)
        agent = self._agent_for(session, profile)
        runner = self.runner_for(agent)
        access = self.access_for(incoming, agent)
        if self._readonly_unavailable(access, agent):
            raise PermissionError(
                f"沙箱已关闭，{agent} 无法保证只读运行。"
                "请让 owner 发起，或由 owner `/use claude` 切换到 Claude（支持只读）。"
            )
        run_id = incoming.message_id
        if resume is not None:
            run_id, original = resume.run_id, resume.prompt
            request_text = RESUME_PROMPT.format(prompt=original)
        elif is_retry_text(incoming.text):
            pending = self.store.get_pending_request(key)
            if pending is None:
                raise ValueError("当前话题没有可重试的原始请求")
            if pending.sender_id != incoming.sender_id:
                raise PermissionError("只有原请求发送者可以重试；其他用户请重新发送请求")
            request_text = original = pending.prompt
        else:
            request_text = original = incoming.text
            quoted = self._quoted_message(incoming, session)
            # The saved request names the downloaded files and carries the quoted text, so /retry and a resume
            # keep them (files for 7 days).
            if incoming.attachments or (quoted is not None and quoted.attachments):
                request_text = self.attachments.receive(
                    key,
                    incoming.message_id,
                    incoming.text,
                    incoming.attachments,
                    quoted_id=quoted.message_id if quoted is not None else "",
                    quoted=quoted.attachments if quoted is not None else (),
                )
            if quoted is not None:
                quote = quote_prompt(quoted, requester=incoming.sender_id, offset=len(incoming.attachments))
                request_text = f"{request_text}\n\n{quote}".strip()
            original = request_text
            self.store.save_pending_request(key, request_text, incoming.sender_id)
        model_override = session.model_override if session is not None else ""
        model = model_override or profile.model
        known_thread = [session.thread_id if session is not None else ""]

        link = self.store.get_sync_link(key)
        syncing = bool(link and link["enabled"])
        if syncing and self.mirror.local_busy(link, self.claude_agents):
            raise RuntimeError(LOCAL_BUSY)
        self.store.begin_run(
            run_id,
            session_key=key,
            chat_id=incoming.chat_id,
            root_id=incoming.root_id,
            sender_id=incoming.sender_id,
            prompt=original,
            thread_id=known_thread[0],
        )

        def save(thread_id: str) -> None:
            self.store.save_session(
                replace(self._new_session(incoming, thread_id, profile, model_override), agent=agent)
            )

        def on_session(thread_id: str) -> None:
            if thread_id and thread_id != known_thread[0]:
                known_thread[0] = thread_id
                save(thread_id)
                self.store.set_run_thread(run_id, thread_id)

        docs = self._doc_access(incoming, agent, access)
        # The names an agent treats as instructions or settings are kept out of a directory members can change.
        self.attachments.neutralize(key)
        edits = self._may_edit_attachments(incoming, agent, access)
        asks = self._may_ask_owner(incoming, access)
        plan = ""  # what the answer asks an owner to allow

        def body(task: RunningTask) -> AgentResult:
            # Document tools use the broker for an owner's approval of edits to an owner's document.
            wants_channel = access == "ask" or (docs is not None and self.approvals is not None)
            channel = self._open_approvals(incoming, task) if wants_channel else None
            hooks = self._hooks(task, on_session)
            if asks and (show := hooks.on_text) is not None:
                hooks = replace(hooks, on_text=lambda value: show(split_write_request(value)[0]))
            # Runs that may write or edit attachments get an outbox whose files are sent to the topic after the answer.
            outbox = self.attachments.open_outbox(run_id) if access != "readonly" or edits else None
            extra_dirs = self.attachments.run_dirs(key, outbox)  # this topic's attachments + the outbox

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
                        outbox=outbox,
                        docs=docs is not None,
                        edit_dir=self.attachments.topic_dir(key) if edits else None,
                        edit_commands=self.confined_commands,
                        ask=ASK_PROMPT if asks else "",
                    ),
                    thread_id=thread_id,
                    access=access,
                    model=model,
                    model_provider=profile.model_provider,
                    approval=channel,
                    cancel=task.cancel,
                    extra_dirs=extra_dirs,
                    docs=docs,
                    edit_dirs=extra_dirs if edits else (),
                    edit_commands=self.confined_commands,
                )

            try:
                result = self._run_with_retry(runner, make_request, hooks, task)
            finally:
                if channel is not None and self.approvals is not None:
                    self.approvals.close_channel(channel)
                    self._expire_approval_cards(task)
                if syncing:
                    # Bridge-originated turns already have a progress/final reply in this topic.
                    # Advance the watcher past them to prevent echoing them back.
                    self.mirror.skip_to_end(key)
            known_thread[0] = result.thread_id or known_thread[0]
            save(known_thread[0])
            if asks:
                nonlocal plan
                answer, plan = split_write_request(result.text)
                if plan or answer:
                    result = replace(result, text=answer or ASKED)
            return result

        interrupted = False

        def on_interrupted() -> bool:
            nonlocal interrupted
            interrupted = True
            return self.store.mark_interrupted(run_id)

        def on_delivered() -> None:
            self.store.clear_pending_request(key)
            if access != "readonly" or edits:
                self._send_outbox(incoming.message_id, run_id)
            if plan:
                self._post_write_request(incoming, run_id, original, plan)

        try:
            return self._run_with_progress(
                incoming,
                self._title(profile, model),
                body,
                info=RunInfo(profile.name, agent, model, original),
                retry_hint=True,
                on_delivered=on_delivered,
                on_interrupted=on_interrupted,
                resume=lambda: self._resume_command(agent, incoming.binding.path, known_thread[0]),
            )
        finally:
            if not interrupted:  # answered, failed or /stop: a restart must not run it again
                self.store.end_run(run_id)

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
                return self._priced(runner.name, runner.run(make_request(), hooks))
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

    def _priced(self, agent: str, result: AgentResult) -> AgentResult:
        """The result with this run's cost, from the session total the agent reports (Claude keeps adding to it)."""
        total = result.session_cost_usd
        if total is None or not result.thread_id:
            return result
        try:
            before = self.store.swap_session_cost(agent, result.thread_id, total)
        except Exception:  # noqa: BLE001 - statistics must never break a run
            LOGGER.warning("could not price the run of %s session %s", agent, result.thread_id, exc_info=True)
            return result
        # A smaller total than remembered cannot continue that session: count it whole.
        return replace(result, cost_usd=total - before if before is not None and before <= total else total)

    def _quoted_message(self, incoming: Incoming, session: Session | None) -> QuotedMessage | None:
        """The message this one quotes: its text, and its files unless this topic already received them.

        None when it quotes nothing. Every plain follow-up in a thread replies to the thread's root, which a
        conversation in progress has already seen, so that is not looked up again.
        """
        quoted_id = incoming.reply_to
        if not quoted_id or quoted_id == incoming.message_id:
            return None
        if session is not None and incoming.reply_to_root:
            return None
        quoted = self.attachments.quoted_message(incoming.chat_id, quoted_id)
        if quoted.attachments and self.attachments.has_received(incoming.key, quoted_id):
            return replace(quoted, attachments=(), text=re.sub(r"\[附件\d+\]", "[之前已收到的附件]", quoted.text))
        return quoted

    def _run_with_progress(
        self,
        incoming: Incoming,
        title: str,
        body: Callable[[RunningTask], AgentResult],
        *,
        info: RunInfo | None = None,
        **options,
    ) -> tuple[str, str]:
        """_report_run, then the run's outcome, cost and turns are recorded for /cost (when `info` names it)."""
        started = time.time()
        results: list[AgentResult] = []

        def counted(task: RunningTask) -> AgentResult:
            self._dashboard_changed()  # registered as running by now
            result = body(task)
            results.append(result)
            return result

        outcome = "failed"
        try:
            outcome, error = self._report_run(incoming, title, counted, **options)
            return outcome, error
        finally:
            if info is not None:
                self._record_run(incoming, info, started, outcome, results[-1] if results else None)
            if outcome in ("done", "failed"):  # a stop was seen by whoever stopped it; a restart continues the run
                self._flag_answered(incoming)
            self._dashboard_changed()

    def _flag_answered(self, incoming: Incoming) -> None:
        if self.flags is None:
            return
        try:
            self.flags.answered(
                incoming.key,
                incoming.chat_id,
                incoming.root_id,
                incoming.message_id,
                incoming.sender_id,
                incoming.binding.direct,
            )
        except Exception:  # noqa: BLE001 - flags are best effort
            LOGGER.warning("could not flag %s", incoming.key, exc_info=True)

    def _record_run(
        self, incoming: Incoming, info: RunInfo, started: float, outcome: str, result: AgentResult | None
    ) -> None:
        request = " ".join(info.request.split())
        if len(request) > REQUEST_SUMMARY_CHARS:
            request = request[: REQUEST_SUMMARY_CHARS - 1] + "…"
        try:
            self.store.record_run(
                {
                    "message_id": incoming.message_id,
                    "session_key": incoming.key,
                    "folder_path": str(incoming.binding.path),
                    "direct": int(incoming.binding.direct),
                    "sender_id": incoming.sender_id,
                    "profile": info.profile,
                    "agent": info.agent,
                    "model": info.model,
                    "request": request,
                    "outcome": outcome,
                    "cost_usd": result.cost_usd if result is not None else None,
                    "session_cost_usd": result.session_cost_usd if result is not None else None,
                    "turns": result.turns if result is not None else None,
                    "started_at": started,
                    "ended_at": time.time(),
                }
            )
        except Exception:  # noqa: BLE001 - statistics must never break a run
            LOGGER.warning("could not record the cost of %s", incoming.message_id, exc_info=True)

    def _report_run(
        self,
        incoming: Incoming,
        title: str,
        body: Callable[[RunningTask], AgentResult],
        *,
        retry_hint: bool,
        on_delivered: Callable[[], None] | None = None,
        on_interrupted: Callable[[], bool] | None = None,
        resume: Callable[[], str] | None = None,
    ) -> tuple[str, str]:
        """Run `body` with a live status message, registered for /status and /stop; returns (outcome, error).

        `on_delivered` runs once the answer reached Feishu (e.g. to drop the pending /retry request).
        `on_interrupted` runs when a service shutdown (not /stop) ended the run; True means a restart will
        continue it, and the notice says so instead of offering /retry.
        `resume` gives the terminal command that continues the session ("" before it has one), shown below
        the result; not when a restart is about to continue the run itself.
        """
        cancel = threading.Event()
        # While button clicks reach the bridge, the status message is a card with ⏹ (and is never edit-capped).
        buttons = self._buttons_on()
        stop = {"stop_action": action_value("stop", incoming.root_id, incoming.message_id)} if buttons else {}
        progress = self.progress_factory(
            self.lark, incoming.message_id, self.config.stream_update_interval_seconds, title=title, **stop
        )
        task = RunningTask(incoming.key, incoming.message_id, incoming.sender_id, title, cancel, progress)
        with self.running_lock:
            self.running[incoming.key] = task
        if self.shutting_down.is_set():
            cancel.set()
        notify = "" if incoming.bot else mention(incoming.sender_id)  # an @ invites the bot to answer back

        def local_command() -> str:
            try:
                return resume() if resume is not None else ""
            except Exception:  # noqa: BLE001 - an optional line under the result
                LOGGER.warning("no resume command for %s", incoming.message_id, exc_info=True)
                return ""

        try:
            try:
                result = body(task)
            except Exception as exc:  # noqa: BLE001 - every failure is reported in the topic
                retry = retry_hint and self.store.get_pending_request(incoming.key) is not None
                # With buttons the notice is a card with 🔁 重试 instead of the typed hint.
                retry_action = action_value("retry", incoming.root_id) if retry and buttons else None
                hint = RETRY_HINT if retry and retry_action is None else ""
                # systemd stops the agent together with the bridge, so a shutdown can also surface as a failure.
                shutdown = self.shutting_down.is_set() and not task.user_stopped
                if cancel.is_set() or isinstance(exc, AgentCancelled) or shutdown:
                    LOGGER.info("task %s stopped: %s", incoming.message_id, exc)
                    if not shutdown:
                        reason = "已停止。" + hint
                    elif on_interrupted is not None and on_interrupted():
                        reason = INTERRUPTED_WILL_RESUME
                    else:
                        reason = "服务重启，任务已中止。" + hint
                    will_resume = reason == INTERRUPTED_WILL_RESUME
                    offer = None if will_resume else retry_action
                    # The requester stopped it and is watching: no notification; the status card becomes the result.
                    quiet = task.user_stopped and task.stopped_by == task.sender_id
                    command = "" if will_resume else local_command()
                    self._finish_quietly(progress, reason, "stopped", "" if quiet else notify, offer, command)
                    return "stopped", str(exc) or "stopped"
                LOGGER.warning("task %s failed: %s", incoming.message_id, exc, exc_info=True)
                text = f"处理失败：{escape_markdown(str(exc))}" + hint
                self._finish_quietly(progress, text, "failed", notify, retry_action, local_command())
                return "failed", str(exc)
            try:
                progress.finish(
                    result.text,
                    outcome="done",
                    summary=self._summary(result),
                    mention=notify,
                    resume=local_command(),
                )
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
    def _finish_quietly(
        progress: ProgressReply,
        text: str,
        outcome: str,
        notify: str,
        retry_action: dict | None = None,
        resume: str = "",
    ) -> None:
        """Finish a failed/stopped run; a delivery error must not hide the original outcome."""
        try:  # with retry_action the notice becomes a card with 🔁 重试
            progress.finish(text, outcome=outcome, mention=notify, retry_action=retry_action, resume=resume)
        except Exception:  # noqa: BLE001
            LOGGER.warning("could not deliver the %s notice", outcome, exc_info=True)

    def _send_outbox(self, reply_to: str, run_id: str) -> None:
        """After the answer: send the files the agent left in the run's outbox; one notice for any left out."""
        try:
            notice = self.attachments.deliver(run_id, reply_to)
            if notice:
                self.lark.reply(reply_to, notice, f"outbox-{run_id}")
        except Exception:  # noqa: BLE001 - the answer is already delivered
            LOGGER.warning("sending the outbox of %s failed", run_id, exc_info=True)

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
