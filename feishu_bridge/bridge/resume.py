"""Continue agent runs that a restart interrupted (redeploy, crash, reboot, power loss).

Every agent run is journaled in the store from start to end. At startup each run a previous process left
unfinished is queued at the head of its topic's queue; it continues once, in the same agent session, under the
sender's current access, when the bridge is back within RESUME_WINDOW_SECONDS and the topic's pending request
is still that run's. Its replies thread under a new ▶️ notice: the interrupted run already used the original
message's idempotency keys, which Feishu honours for an hour.
"""

from __future__ import annotations

import functools
import logging
import time

from feishu_bridge.bridge.core import MESSAGE_STATUS, BridgeCore, Incoming
from feishu_bridge.lark import mention
from feishu_bridge.store import RESUME_EXHAUSTED, RESUME_EXPIRED, RESUME_WINDOW_SECONDS, RunRecord

LOGGER = logging.getLogger(__name__)

RESUME_NOTICE = "▶️ 服务已重启，继续上次被中断的任务…"
RESUME_EXPIRED_NOTICE = (
    f"⏹ 服务停机超过 {RESUME_WINDOW_SECONDS // 3600} 小时，上次被中断的任务不再自动继续。@我 `/retry` 重试"
)
RESUME_EXHAUSTED_NOTICE = "⏹ 服务再次异常重启，上次任务（已自动继续过一次）没有完成。@我 `/retry` 重试"
# Interruptions older than this end without the expiry notice (logged only): nobody waits in that topic now.
EXPIRED_NOTICE_LIMIT_SECONDS = 7 * 86400
# Waits between attempts to post the ▶️ notice; right after boot the network may not be up yet.
NOTICE_RETRY_DELAYS: tuple[float, ...] = (2, 5, 10, 20, 30, 60, 60, 60)


class Resumption(BridgeCore):
    resume_notice_delays: tuple[float, ...] = NOTICE_RETRY_DELAYS

    def resume_interrupted(self) -> int:
        """Queue every run a previous process left unfinished; returns how many.

        Call once at startup, after the dispatcher registered `enqueue_job` and before events flow, so each
        continuation goes first in its topic's queue and later messages wait behind it.
        """
        try:
            runs = self.store.unfinished_runs()
        except Exception:  # noqa: BLE001 - the bridge must start anyway
            LOGGER.exception("could not read the interrupted runs")
            return 0
        for run in runs:
            self.enqueue_job(run.session_key, functools.partial(self._resume, run))
        if runs:
            LOGGER.info("queued %d interrupted run(s) to continue", len(runs))
        return len(runs)

    def _resume(self, run: RunRecord) -> None:
        if self.shutting_down.is_set():
            return  # stays in the journal for the next start
        with self._session_lock(run.session_key):
            record, reason = self.store.claim_resume(run.run_id)
            if record is None or reason:
                self._resume_skipped(record, reason)
                return
            binding = self.binding_for(record.chat_id)
            if binding is None or (binding.allowed_senders and record.sender_id not in binding.allowed_senders):
                LOGGER.info("not continuing %s: the chat is unbound or the sender no longer allowed", record.run_id)
                self.store.end_run(record.run_id)
                return
            notice_id = self._post_resume_notice(record)
            if not notice_id:
                self.store.release_resume(record.run_id)
                return
            LOGGER.info("continuing interrupted run %s in %s", record.run_id, record.session_key)
            incoming = Incoming(
                binding=binding,
                message_id=notice_id,
                chat_id=record.chat_id,
                root_id=record.root_id,
                key=record.session_key,
                sender_id=record.sender_id,
                text=record.prompt,
                owner=record.sender_id in self.config.write_senders,
            )
            working = self._add_reaction(record.run_id, "OnIt")
            try:
                session = self.store.get_session(record.session_key)
                outcome, error = self._run_agent(incoming, session, resume=record)
            except Exception as exc:  # noqa: BLE001 - refused before it ran (readonly, local session busy, ...)
                self.store.end_run(record.run_id)
                self.store.finish_message(record.run_id, "failed", str(exc))
                self._report_failure(incoming, exc)
                self._replace_reaction(record.run_id, working, "No")
                return
            self._replace_reaction(record.run_id, working, "DONE" if outcome == "done" else "No")
            self.store.finish_message(record.run_id, MESSAGE_STATUS[outcome], error)

    def _post_resume_notice(self, record: RunRecord) -> str:
        """Reply ▶️ to the interrupted request; returns its message id, or "" when Feishu stayed unreachable."""
        for attempt, delay in enumerate((*self.resume_notice_delays, None), 1):
            if self.shutting_down.is_set():
                return ""
            try:
                notice_id = self.lark.reply(record.run_id, RESUME_NOTICE, f"resume-{record.run_id}")
            except Exception as exc:  # noqa: BLE001 - retried below
                LOGGER.warning("resume notice for %s failed (attempt %d): %s", record.run_id, attempt, exc)
            else:
                if notice_id:
                    return notice_id
                LOGGER.warning("resume notice for %s returned no message id", record.run_id)
            if delay is None or self.shutting_down.wait(delay):
                break
        LOGGER.warning("not continuing %s now; the next start will try again", record.run_id)
        return ""

    def _resume_skipped(self, record: RunRecord | None, reason: str) -> None:
        """Tell the topic when a run it was promised (or that silently died once more) will not continue."""
        if record is None:
            return
        LOGGER.info("not continuing interrupted run %s: %s", record.run_id, reason)
        if reason == RESUME_EXPIRED and record.state == "interrupted":
            if time.time() - record.updated_at > EXPIRED_NOTICE_LIMIT_SECONDS:
                return
            text = RESUME_EXPIRED_NOTICE
        elif reason == RESUME_EXHAUSTED:
            text = RESUME_EXHAUSTED_NOTICE
        else:
            return  # superseded / finished: the topic moved on; hard-kill expiries: nothing was promised
        pending = self.store.get_pending_request(record.session_key)
        if pending is None or pending.prompt != record.prompt:
            return  # nothing left to /retry
        try:
            self.lark.reply(record.run_id, f"{mention(record.sender_id)} {text}", f"resume-{reason}-{record.run_id}")
        except Exception:  # noqa: BLE001 - best effort
            LOGGER.warning("could not post the %s notice for %s", reason, record.run_id, exc_info=True)
