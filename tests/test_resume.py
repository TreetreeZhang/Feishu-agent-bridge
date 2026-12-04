"""Run journal: continuing agent runs that a restart (graceful or not) interrupted."""

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from feishu_bridge.bridge.prompts import RESUME_PROMPT
from feishu_bridge.bridge.resume import RESUME_EXHAUSTED_NOTICE, RESUME_EXPIRED_NOTICE, RESUME_NOTICE
from feishu_bridge.bridge.runs import INTERRUPTED_WILL_RESUME
from feishu_bridge.config import FolderBinding
from feishu_bridge.events import EventDispatcher
from feishu_bridge.lark import LarkError
from feishu_bridge.runners.base import AgentCancelled, AgentError
from feishu_bridge.store import (
    MAX_RESUMES,
    RESUME_EXHAUSTED,
    RESUME_EXPIRED,
    RESUME_FINISHED,
    RESUME_GONE,
    RESUME_SUPERSEDED,
    RESUME_WINDOW_SECONDS,
    Session,
    Store,
)

try:
    from test_bridge import (
        OWNER_MENTION,
        DispatcherTarget,
        FakeBroker,
        FakeLark,
        FakeRunner,
        make_bridge,
        make_config,
        make_runners,
        message,
        run_in_thread,
    )
except ModuleNotFoundError:  # run as tests.test_resume from the repository root
    from tests.test_bridge import (
        OWNER_MENTION,
        DispatcherTarget,
        FakeBroker,
        FakeLark,
        FakeRunner,
        make_bridge,
        make_config,
        make_runners,
        message,
        run_in_thread,
    )

KEY = "oc_chat:om_root"
RUN = dict(session_key=KEY, chat_id="oc_chat", root_id="om_root", sender_id="ou_user", prompt="修复测试")


class JournalCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "bridge.sqlite3"
        self.store = self.open()

    def open(self) -> Store:
        store = Store(self.path)
        store.db.execute("PRAGMA synchronous = OFF")  # tests only: skip fsync per transaction
        self.addCleanup(store.close)
        return store

    def start(self, run_id: str = "om_root", store: Store | None = None, **overrides) -> None:
        """What the bridge does for a new request: claim the message, save the pending request, journal the run."""
        store = store or self.store
        values = {**RUN, **overrides}
        self.assertTrue(store.claim_message(run_id))
        store.save_pending_request(values["session_key"], values["prompt"], values["sender_id"])
        store.begin_run(run_id, **values)

    def restart(self) -> Store:
        self.store.close()
        self.store = self.open()
        return self.store

    def runs(self) -> list:
        return self.store.unfinished_runs()


class LifecycleTests(JournalCase):
    def test_run_is_journaled_until_it_ends(self) -> None:
        self.start(thread_id="thread-1")
        [run] = self.runs()
        self.assertEqual(
            (run.run_id, run.session_key, run.sender_id, run.prompt, run.thread_id, run.state, run.resumes),
            ("om_root", KEY, "ou_user", "修复测试", "thread-1", "running", 0),
        )
        self.assertEqual(run.started_at, run.updated_at)
        self.store.end_run("om_root")
        self.assertEqual(self.runs(), [])

    def test_session_id_reported_later_is_recorded(self) -> None:
        self.start()
        self.store.set_run_thread("om_root", "thread-9")
        self.assertEqual(self.runs()[0].thread_id, "thread-9")

    def test_heartbeat_dates_the_running_run(self) -> None:
        self.start()
        self.store.db.execute("UPDATE agent_runs SET updated_at = 1")
        self.store.renew_message("om_root")
        self.assertGreater(self.runs()[0].updated_at, time.time() - 60)
        self.store.mark_interrupted("om_root")
        self.store.db.execute("UPDATE agent_runs SET updated_at = 1")
        self.store.renew_message("om_root")  # an interruption keeps its own time
        self.assertEqual(self.runs()[0].updated_at, 1)

    def test_journal_survives_a_restart(self) -> None:
        self.start()
        self.assertTrue(self.store.mark_interrupted("om_root"))
        self.start("om_other", session_key="oc_chat:om_other", root_id="om_other")  # power loss: still running
        runs = self.restart().unfinished_runs()
        self.assertEqual(
            [(run.run_id, run.state) for run in runs], [("om_root", "interrupted"), ("om_other", "running")]
        )

    def test_mark_interrupted_of_unknown_run(self) -> None:
        self.assertFalse(self.store.mark_interrupted("om_missing"))


class ClaimTests(JournalCase):
    def test_graceful_interruption_is_claimed_once(self) -> None:
        self.start()
        self.assertTrue(self.store.mark_interrupted("om_root"))
        self.store.finish_message("om_root", "stopped", "服务正在关闭")
        record, reason = self.restart().claim_resume("om_root")
        self.assertEqual(reason, "")
        self.assertEqual(
            (record.state, record.resumes, record.prompt, record.sender_id), ("resuming", 1, "修复测试", "ou_user")
        )
        self.assertEqual((self.runs()[0].state, self.runs()[0].resumes), ("resuming", 1))
        self.assertEqual(self.store.message_status("om_root"), "stopped")
        # A crash right after the claim, or a second job for the same run, never continues it again.
        record, reason = self.restart().claim_resume("om_root")
        self.assertEqual((record.run_id, reason), ("om_root", RESUME_EXHAUSTED))
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.store.claim_resume("om_root"), (None, RESUME_GONE))

    def test_hard_kill_is_claimed_and_the_message_cannot_run_again(self) -> None:
        self.start()
        self.assertEqual(self.store.message_status("om_root"), "processing")
        store = self.restart()
        _, reason = store.claim_resume("om_root")
        self.assertEqual(reason, "")
        self.assertEqual(store.message_status("om_root"), "stopped")
        self.store.db.execute("UPDATE messages SET updated_at = 0")  # even with the lease long expired
        self.assertFalse(store.claim_message("om_root"))

    def test_continuation_rebegins_the_original_run(self) -> None:
        self.start(thread_id="thread-1")
        started = self.runs()[0].started_at
        self.store.mark_interrupted("om_root")
        self.restart().claim_resume("om_root")
        self.store.begin_run("om_root", **{**RUN, "prompt": "ignored"})
        [run] = self.runs()
        self.assertEqual(
            (run.state, run.resumes, run.prompt, run.thread_id, run.started_at),
            ("running", MAX_RESUMES, "修复测试", "thread-1", started),
        )
        # Interrupted again during the continuation: dropped, the topic is told to /retry.
        self.assertFalse(self.store.mark_interrupted("om_root"))
        self.assertEqual(self.runs(), [])

    def test_hard_kill_during_continuation_is_not_continued_again(self) -> None:
        self.start()
        self.store.mark_interrupted("om_root")
        self.restart().claim_resume("om_root")
        self.store.begin_run("om_root", **RUN)
        record, reason = self.restart().claim_resume("om_root")
        self.assertEqual((record.state, reason), ("running", RESUME_EXHAUSTED))
        self.assertEqual(self.runs(), [])

    def test_window_counts_from_the_interruption(self) -> None:
        self.start()
        self.store.mark_interrupted("om_root")
        interrupted = self.runs()[0].updated_at
        _, reason = self.store.claim_resume("om_root", now=interrupted + RESUME_WINDOW_SECONDS - 1)
        self.assertEqual(reason, "")

    def test_too_old_interruption_expires(self) -> None:
        self.start()
        self.store.mark_interrupted("om_root")
        interrupted = self.runs()[0].updated_at
        record, reason = self.store.claim_resume("om_root", now=interrupted + RESUME_WINDOW_SECONDS + 1)
        self.assertEqual((record.state, reason), ("interrupted", RESUME_EXPIRED))
        self.assertEqual(self.runs(), [])

    def test_hard_kill_window_counts_from_the_last_heartbeat(self) -> None:
        self.start()
        self.store.db.execute("UPDATE agent_runs SET updated_at = ?", (time.time() - RESUME_WINDOW_SECONDS - 60,))
        record, reason = self.store.claim_resume("om_root", max_age=RESUME_WINDOW_SECONDS)
        self.assertEqual((record.state, reason), ("running", RESUME_EXPIRED))
        self.assertEqual(self.store.message_status("om_root"), "stopped")

    def test_finished_message_is_not_continued(self) -> None:
        for status in ("completed", "failed"):
            with self.subTest(status=status):
                run_id = f"om_{status}"
                self.start(run_id)
                self.store.finish_message(run_id, status)
                _, reason = self.store.claim_resume(run_id)
                self.assertEqual(reason, RESUME_FINISHED)
                self.assertEqual(self.store.message_status(run_id), status)

    def test_answered_or_newer_request_supersedes(self) -> None:
        cases = {
            "answered": lambda store: store.clear_pending_request(KEY),
            "newer request": lambda store: store.save_pending_request(KEY, "别的请求", "ou_user"),
            "other sender": lambda store: store.save_pending_request(KEY, "修复测试", "ou_other"),
            "same text again later": lambda store: store.db.execute(
                "UPDATE pending_requests SET saved_at = saved_at + 5"
            ),
        }
        for number, (name, change) in enumerate(cases.items()):
            with self.subTest(name):
                run_id = f"om_{number}"
                self.start(run_id)
                self.store.mark_interrupted(run_id)
                change(self.store)
                _, reason = self.store.claim_resume(run_id)
                self.assertEqual(reason, RESUME_SUPERSEDED)
                self.assertEqual(self.runs(), [])

    def test_retry_run_replays_the_older_pending_request(self) -> None:
        self.start("om_root")
        self.store.end_run("om_root")  # it failed; the pending request stays for /retry
        self.assertTrue(self.store.claim_message("om_retry"))
        pending = self.store.get_pending_request(KEY)
        self.store.begin_run("om_retry", **{**RUN, "prompt": pending.prompt})
        self.store.mark_interrupted("om_retry")
        _, reason = self.restart().claim_resume("om_retry")
        self.assertEqual(reason, "")

    def test_release_lets_a_later_restart_continue(self) -> None:
        self.start()
        self.store.mark_interrupted("om_root")
        self.restart().claim_resume("om_root")
        self.store.release_resume("om_root")
        self.assertEqual((self.runs()[0].state, self.runs()[0].resumes), ("interrupted", 0))
        _, reason = self.restart().claim_resume("om_root")
        self.assertEqual(reason, "")
        self.store.begin_run("om_root", **RUN)
        self.store.release_resume("om_root")  # only an unstarted claim is released
        self.assertEqual((self.runs()[0].state, self.runs()[0].resumes), ("running", 1))


class SchemaTests(unittest.TestCase):
    def test_existing_database_gains_the_journal_and_keeps_its_data(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bridge.sqlite3"
            db = sqlite3.connect(path)
            db.executescript(
                """
                CREATE TABLE messages (
                    message_id TEXT PRIMARY KEY, status TEXT NOT NULL, received_at REAL NOT NULL,
                    updated_at REAL NOT NULL, error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE pending_requests (
                    session_key TEXT PRIMARY KEY, prompt TEXT NOT NULL, sender_id TEXT NOT NULL DEFAULT '',
                    saved_at REAL NOT NULL
                );
                INSERT INTO messages VALUES ('om_old', 'completed', 1, 1, '');
                INSERT INTO pending_requests VALUES ('oc_chat:om_old', 'old request', 'ou_user', 1);
                """
            )
            db.commit()
            db.close()
            for _ in range(2):  # opening again is a no-op
                store = Store(path)
                self.assertEqual(store.message_status("om_old"), "completed")
                self.assertEqual(store.get_pending_request("oc_chat:om_old").prompt, "old request")
                self.assertEqual(store.unfinished_runs(), [])
                store.close()


class FlakyLark(FakeLark):
    """Feishu unreachable for the first `failures` replies (e.g. right after boot)."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures

    def reply(self, message_id: str, text: str, idempotency_key: str) -> str:
        if self.failures:
            self.failures -= 1
            raise LarkError("network is unreachable")
        return super().reply(message_id, text, idempotency_key)


class RestartTests(unittest.TestCase):
    """A bridge is shut down (or dies) mid-run; a new bridge on the same database continues the run."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.config = make_config(self.folder)

    def interrupt(self, config=None, agent: str = "codex", approvals=None):
        """Start a request, let it report its agent session, then shut the bridge down mid-run."""
        started = threading.Event()

        def block(request, hooks):
            hooks.on_session("thread-1")
            started.set()
            if request.cancel.wait(3):
                raise AgentCancelled("服务正在关闭，任务已中止")

        runners = make_runners(**{agent: FakeRunner(agent, [block])})
        bridge, _, lark = make_bridge(config or self.config, runners, approvals)
        worker = run_in_thread(bridge.handle_event, message("om_root", "修复测试"))
        self.assertTrue(started.wait(3))
        bridge.cancel_all()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        return bridge, lark

    def restart(self, config=None, approvals=None, **runners):
        bridge, made, lark = make_bridge(config or self.config, make_runners(**runners), approvals)
        bridge.resume_notice_delays = ()
        return bridge, made, lark

    def kill_mid_run(self) -> Store:
        """What a process killed without a shutdown (power loss, SIGKILL) leaves behind."""
        bridge, _, _ = make_bridge(self.config)
        store = bridge.store
        self.assertTrue(store.claim_message("om_root"))
        store.save_pending_request(KEY, "修复测试", "ou_user")
        store.save_session(Session(KEY, str(self.folder), "oc_chat", "om_root", "thread-1", "codex", "codex"))
        store.begin_run("om_root", **RUN, thread_id="thread-1")
        return store

    @staticmethod
    def age(store: Store, seconds: float) -> None:
        with store.db:
            store.db.execute("UPDATE agent_runs SET updated_at = ?", (time.time() - seconds,))

    def test_shutdown_promises_to_continue_and_the_restart_does(self) -> None:
        first, lark = self.interrupt()
        self.assertIn(INTERRUPTED_WILL_RESUME, lark.replies[-1][1])
        self.assertNotIn("/retry", lark.replies[-1][1])
        self.assertNotIn("本地继续", lark.replies[-1][1])  # the restart continues it; no local copy
        self.assertEqual(first.store.message_status("om_root"), "stopped")
        [run] = first.store.unfinished_runs()
        self.assertEqual((run.state, run.thread_id, run.prompt), ("interrupted", "thread-1", "修复测试"))

        bridge, runners, lark = self.restart()
        self.assertEqual(bridge.resume_interrupted(), 1)
        self.assertEqual(lark.replies[0], ("om_root", RESUME_NOTICE, "resume-om_root"))
        [request] = runners["codex"].requests
        self.assertEqual((request.thread_id, request.access), ("thread-1", "write"))
        self.assertTrue(request.prompt.startswith("继续当前 session"))
        self.assertIn(RESUME_PROMPT.format(prompt="修复测试"), request.prompt)
        # Everything of the continuation threads under the ▶️ notice (reply-1), not the original message.
        self.assertEqual({target for target, _, _ in lark.replies[1:]}, {"reply-1"})
        resume = f"本地继续：`cd {self.folder} && codex --resume thread-1`"
        self.assertIn(("reply-1", f"{OWNER_MENTION} resumed\n\n{resume}", "final-reply-1-0"), lark.replies)
        self.assertEqual(
            [(target, emoji) for target, emoji, _ in lark.reactions], [("om_root", "OnIt"), ("om_root", "DONE")]
        )
        self.assertEqual(bridge.store.message_status("om_root"), "completed")
        self.assertEqual(bridge.store.unfinished_runs(), [])
        self.assertIsNone(bridge.store.get_pending_request(KEY))
        bridge.handle_event(message("om_root", "修复测试"))  # a late redelivery of the original
        self.assertEqual(len(runners["codex"].requests), 1)

    def test_continuation_is_queued_in_its_topic(self) -> None:
        self.interrupt()
        bridge, runners, _ = self.restart()
        queued = []
        bridge.enqueue_job = lambda key, job: queued.append(key)
        self.assertEqual(bridge.resume_interrupted(), 1)
        self.assertEqual(queued, [KEY])
        self.assertEqual(runners["codex"].requests, [])

    def test_interrupted_again_offers_retry_and_never_runs_a_third_time(self) -> None:
        self.interrupt()
        started = threading.Event()

        def block(request, hooks):
            started.set()
            if request.cancel.wait(3):
                raise AgentCancelled("服务正在关闭，任务已中止")

        bridge, _, lark = self.restart(codex=FakeRunner("codex", [block]))
        worker = run_in_thread(bridge.resume_interrupted)
        self.assertTrue(started.wait(3))
        bridge.cancel_all()
        worker.join(3)
        self.assertIn("服务重启，任务已中止。", lark.replies[-1][1])
        self.assertIn("/retry", lark.replies[-1][1])
        self.assertEqual(bridge.store.unfinished_runs(), [])

        bridge, runners, lark = self.restart()
        self.assertEqual(bridge.resume_interrupted(), 0)
        bridge.handle_event(message("om_retry", "/retry", root_id="om_root"))
        [request] = runners["codex"].requests  # /retry replays the original request, not the continuation
        self.assertIn("修复测试", request.prompt)
        self.assertNotIn("服务重启打断", request.prompt)

    def test_failed_continuation_keeps_retry_of_the_original(self) -> None:
        self.interrupt()
        bridge, runners, lark = self.restart(codex=FakeRunner("codex", [AgentError("boom")]))
        bridge.resume_interrupted()
        self.assertIn("处理失败：boom", lark.replies[-1][1])
        self.assertIn("/retry", lark.replies[-1][1])
        self.assertEqual(bridge.store.message_status("om_root"), "failed")
        self.assertEqual(bridge.store.unfinished_runs(), [])
        self.assertEqual(bridge.store.get_pending_request(KEY).prompt, "修复测试")

    def test_hard_kill_is_continued_too(self) -> None:
        self.kill_mid_run()
        bridge, runners, lark = self.restart()
        bridge.resume_interrupted()
        self.assertEqual(lark.replies[0], ("om_root", RESUME_NOTICE, "resume-om_root"))
        self.assertEqual(runners["codex"].requests[0].thread_id, "thread-1")
        self.assertEqual(bridge.store.message_status("om_root"), "completed")

    def test_stop_then_shutdown_is_not_continued(self) -> None:
        started, gate = threading.Event(), threading.Event()

        def block(request, hooks):
            started.set()
            request.cancel.wait(3)
            gate.wait(3)
            raise AgentCancelled("任务已被 /stop 中止")

        bridge, _, lark = make_bridge(self.config, make_runners(codex=FakeRunner("codex", [block])))
        worker = run_in_thread(bridge.handle_event, message("om_root", "修复测试"))
        self.assertTrue(started.wait(3))
        bridge.handle_event(message("om_stop", "/stop", root_id="om_root"))
        bridge.cancel_all()
        gate.set()
        worker.join(3)
        self.assertIn("已停止。", lark.replies[-1][1])
        self.assertEqual(bridge.store.unfinished_runs(), [])

    def test_agent_killed_with_the_service_counts_as_interrupted(self) -> None:
        # systemd SIGTERMs the agent together with the bridge: its exit can arrive as a failure.
        started, gate = threading.Event(), threading.Event()

        def dies(request, hooks):
            started.set()
            gate.wait(3)
            raise AgentError("codex 被信号 15 终止")

        bridge, _, lark = make_bridge(self.config, make_runners(codex=FakeRunner("codex", [dies])))
        worker = run_in_thread(bridge.handle_event, message("om_root", "修复测试"))
        self.assertTrue(started.wait(3))
        bridge.shutting_down.set()  # the signal handler ran, the run's cancel is not set yet
        gate.set()
        worker.join(3)
        self.assertIn(INTERRUPTED_WILL_RESUME, lark.replies[-1][1])
        self.assertEqual(bridge.store.unfinished_runs()[0].state, "interrupted")

    def test_expired_interruption_tells_the_topic_unless_ancient(self) -> None:
        first, _ = self.interrupt()
        self.age(first.store, RESUME_WINDOW_SECONDS + 60)
        bridge, runners, lark = self.restart()
        bridge.resume_interrupted()
        self.assertEqual(
            lark.replies, [("om_root", f"{OWNER_MENTION} {RESUME_EXPIRED_NOTICE}", "resume-expired-om_root")]
        )
        self.assertEqual(runners["codex"].requests, [])
        self.assertEqual(bridge.store.unfinished_runs(), [])

        first.store.begin_run("om_root", **RUN)
        first.store.mark_interrupted("om_root")
        self.age(first.store, 8 * 86400)
        bridge, _, lark = self.restart()
        bridge.resume_interrupted()
        self.assertEqual(lark.replies, [])

    def test_expired_hard_kill_is_dropped_silently(self) -> None:
        store = self.kill_mid_run()
        self.age(store, RESUME_WINDOW_SECONDS + 60)
        bridge, runners, lark = self.restart()
        bridge.resume_interrupted()
        self.assertEqual((lark.replies, runners["codex"].requests), ([], []))
        self.assertEqual(bridge.store.message_status("om_root"), "stopped")

    def test_hard_kill_during_continuation_offers_retry(self) -> None:
        store = self.kill_mid_run()
        store.claim_resume("om_root")
        store.begin_run("om_root", **RUN)  # the continuation was running when the power went
        bridge, runners, lark = self.restart()
        bridge.resume_interrupted()
        self.assertEqual(
            lark.replies, [("om_root", f"{OWNER_MENTION} {RESUME_EXHAUSTED_NOTICE}", "resume-exhausted-om_root")]
        )
        self.assertEqual(runners["codex"].requests, [])

    def test_answered_request_is_not_continued(self) -> None:
        first, _ = self.interrupt()
        first.store.clear_pending_request(KEY)
        bridge, runners, lark = self.restart()
        bridge.resume_interrupted()
        self.assertEqual((lark.replies, runners["codex"].requests), ([], []))

    def test_continuation_uses_the_senders_current_access(self) -> None:
        self.interrupt()
        bridge, runners, _ = self.restart(make_config(self.folder, write_senders=frozenset()))
        bridge.resume_interrupted()
        self.assertEqual(runners["codex"].requests[0].access, "readonly")

    def test_sender_no_longer_allowed_is_not_continued(self) -> None:
        self.interrupt()
        binding = FolderBinding(self.folder, "oc_chat", frozenset({"ou_other"}))
        bridge, runners, lark = self.restart(make_config(self.folder, bindings=(binding,)))
        bridge.resume_interrupted()
        self.assertEqual((lark.replies, runners["codex"].requests), ([], []))
        self.assertEqual(bridge.store.unfinished_runs(), [])

    def test_approval_requests_thread_under_the_notice(self) -> None:
        config = make_config(self.folder, default_profile="claude", approvals=True)
        self.interrupt(config, agent="claude", approvals=FakeBroker())
        broker = FakeBroker()

        def needs_approval(request, hooks):
            self.assertEqual(request.access, "ask")
            broker.ask(request.approval, "Bash: rm -rf build", timeout=0.05)

        bridge, _, lark = self.restart(config, broker, claude=FakeRunner("claude", [needs_approval]))
        bridge.resume_interrupted()
        [ask] = [(target, key) for target, text, key in lark.replies if "需要批准" in text]
        self.assertEqual(ask[0], "reply-1")
        self.assertTrue(ask[1].startswith("approval-reply-1-"))

    def test_notice_is_retried_while_feishu_is_unreachable(self) -> None:
        self.interrupt()
        bridge, runners, _ = self.restart()
        bridge.lark = FlakyLark(failures=2)
        bridge.resume_notice_delays = (0, 0)
        bridge.resume_interrupted()
        self.assertEqual(len(runners["codex"].requests), 1)

    def test_unreachable_feishu_releases_the_claim_for_the_next_start(self) -> None:
        self.interrupt()
        bridge, runners, _ = self.restart()
        bridge.lark = FlakyLark(failures=1)
        bridge.resume_interrupted()  # no retries left
        self.assertEqual(runners["codex"].requests, [])
        [run] = bridge.store.unfinished_runs()
        self.assertEqual((run.state, run.resumes), ("interrupted", 0))
        bridge, runners, _ = self.restart()  # the next start tries again
        bridge.resume_interrupted()
        self.assertEqual(len(runners["codex"].requests), 1)

    def test_shutdown_before_the_continuation_starts_keeps_it(self) -> None:
        self.interrupt()
        bridge, runners, lark = self.restart()
        bridge.shutting_down.set()
        bridge.resume_interrupted()
        self.assertEqual((lark.replies, runners["codex"].requests), ([], []))
        self.assertEqual(bridge.store.unfinished_runs()[0].resumes, 0)


class DispatcherJobTests(unittest.TestCase):
    def test_job_runs_before_later_messages_of_its_topic(self) -> None:
        target = DispatcherTarget()
        dispatcher = EventDispatcher(target, max_workers=1)
        self.addCleanup(dispatcher.shutdown)
        gate = threading.Event()

        def job() -> None:
            gate.wait(3)
            target.events.append("job")

        target.enqueue_job(KEY, job)  # registered by the dispatcher
        dispatcher.submit(message("om_next", "下一条", root_id="om_root"))
        gate.set()
        deadline = time.monotonic() + 3
        while len(target.events) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(target.events, ["job", "om_next"])

    def test_stop_with_jobs_waiting_keeps_capacity_consistent(self) -> None:
        target = DispatcherTarget()
        dispatcher = EventDispatcher(target, max_workers=1, max_pending=2)
        started, gate, ran = threading.Event(), threading.Event(), []

        def first() -> None:
            started.set()
            gate.wait(3)
            ran.append("first")

        dispatcher.submit_job(KEY, first)
        self.assertTrue(started.wait(3))
        dispatcher.submit_job(KEY, lambda: ran.append("second"))
        dispatcher.submit_job(KEY, lambda: ran.append("third"))
        dispatcher.request_stop()  # releases one slot per waiting job; over-releasing would raise
        gate.set()
        dispatcher.shutdown()
        self.assertEqual(ran, ["first"])


if __name__ == "__main__":
    unittest.main()
