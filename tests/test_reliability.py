"""Regression tests for authorization and real subprocess lifecycle boundaries."""

import logging
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from test_bridge import BASE_EVENT, make_bridge, make_config
except ModuleNotFoundError:  # run as tests.test_reliability from the repository root
    from tests.test_bridge import BASE_EVENT, make_bridge, make_config

from feishu_bridge.commands import extract_command, is_retry_command
from feishu_bridge.config import FolderBinding
from feishu_bridge.events import MAX_RESTART_DELAY, EventDispatcher, consume_events, restart_delay
from feishu_bridge.store import Store


class AuthorizationTests(unittest.TestCase):
    def test_blocked_sender_has_no_side_effects(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            config = make_config(folder, bindings=(FolderBinding(folder, "oc_chat", frozenset({"ou_owner"})),))
            bridge, runners, lark = make_bridge(config)
            for content in ("/profiles", "/status", "/stop", "do work"):
                bridge.handle_event({**BASE_EVENT, "message_id": f"blocked-{content}", "content": content})
            self.assertFalse(bridge.accepts({**BASE_EVENT, "message_id": "blocked", "content": "/status"}))
            self.assertFalse(lark.replies)
            self.assertFalse(runners["codex"].requests)
            self.assertEqual(bridge.store.db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

    def test_bypass_rejects_untrusted_agent_tasks_but_allows_profile_list(self):
        with tempfile.TemporaryDirectory() as temp:
            bridge, runners, lark = make_bridge(make_config(Path(temp), disable_agent_sandbox=True))
            bridge.handle_event({**BASE_EVENT, "sender_id": "ou_other", "message_id": "read", "content": "read"})
            self.assertFalse(runners["codex"].requests)
            self.assertIn("沙箱已关闭", lark.replies[-1][1])
            bridge.handle_event({**BASE_EVENT, "sender_id": "ou_other", "message_id": "list", "content": "/profiles"})
            self.assertIn("可用 profile", lark.replies[-1][1])

    def test_another_sender_cannot_elevate_pending_request(self):
        with tempfile.TemporaryDirectory() as temp:
            bridge, runners, lark = make_bridge(make_config(Path(temp)))
            bridge.store.save_pending_request("oc_chat:topic", "delete files", "ou_other")
            bridge.handle_event({**BASE_EVENT, "message_id": "retry", "root_id": "topic", "content": "/retry"})
            self.assertFalse(runners["codex"].requests)
            self.assertIn("原请求发送者", lark.replies[-1][1])
            self.assertIsNotNone(bridge.store.get_pending_request("oc_chat:topic"))

    def test_command_in_prose_is_not_executed(self):
        self.assertIsNone(extract_command("请解释 /model test"))
        self.assertFalse(is_retry_command("不要 重试"))
        self.assertEqual(extract_command("@_user_1 /model test"), ("/model", "test"))

    def test_locks_are_reclaimed(self):
        with tempfile.TemporaryDirectory() as temp:
            bridge, _, _ = make_bridge(make_config(Path(temp)))
            bridge.handle_event({**BASE_EVENT, "message_id": "list", "content": "/profiles"})
            bridge.handle_event({**BASE_EVENT, "message_id": "work", "content": "do work"})
            self.assertFalse(bridge.locks)
            self.assertFalse(bridge.lock_users)
            self.assertFalse(bridge.running)


class RestartDelayTests(unittest.TestCase):
    def test_long_lived_run_restarts_immediately_and_resets_backoff(self):
        self.assertEqual(restart_delay(1200, 0, 3), (0.0, 0))
        self.assertEqual(restart_delay(1200, 5, 3), (0.0, 0))

    def test_quick_failures_back_off_exponentially_up_to_the_cap(self):
        failures, delays = 0, []
        for _ in range(7):
            delay, failures = restart_delay(0.5, failures, 3)
            delays.append(delay)
        self.assertEqual(delays, [3, 6, 12, 24, 48, MAX_RESTART_DELAY, MAX_RESTART_DELAY])
        delay, failures = restart_delay(1200, failures, 3)
        self.assertEqual((delay, failures), (0.0, 0))
        self.assertEqual(restart_delay(0.5, failures, 3), (3, 1))


class LifecycleTests(unittest.TestCase):
    def test_lease_renewal_prevents_reclaim(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "state.sqlite3")
            with patch("feishu_bridge.store.time.time", return_value=1000):
                self.assertTrue(store.claim_message("one"))
            with patch("feishu_bridge.store.time.time", return_value=1800):
                store.renew_message("one")
            with patch("feishu_bridge.store.time.time", return_value=2000):
                self.assertFalse(store.claim_message("one"))
            with patch("feishu_bridge.store.time.time", return_value=2801):
                self.assertTrue(store.claim_message("one"))
            store.db.close()

    def test_queue_backpressure_unblocks_on_shutdown(self):
        class Target:
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()

            def accepts(self, event):
                return True

            def is_control(self, event):
                return False

            def notify_queued(self, event, ahead):
                pass

            def handle_event(self, event):
                self.entered.set()
                self.release.wait(3)

        target = Target()
        dispatcher = EventDispatcher(target, 1, max_pending=1)
        event = {"chat_id": "chat", "root_id": "topic", "message_id": "one"}
        dispatcher.submit(event)
        self.assertTrue(target.entered.wait(2))
        dispatcher.submit(event)
        submitter = threading.Thread(target=dispatcher.submit, args=(event,))
        submitter.start()
        submitter.join(0.1)
        self.assertTrue(submitter.is_alive())
        dispatcher.request_stop()
        submitter.join(2)
        target.release.set()
        dispatcher.shutdown()
        self.assertFalse(submitter.is_alive())

    def test_missing_lark_cli_is_reported_once_and_retried(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            config = make_config(folder, lark_cli=str(folder / "missing-lark-cli"), restart_delay_seconds=0.01)
            bridge, _, _ = make_bridge(config)
            stop = threading.Event()
            attempts = []
            real_popen = subprocess.Popen

            def popen(*args, **kwargs):
                attempts.append(args[0][0])
                if len(attempts) >= 4:
                    stop.set()
                return real_popen(*args, **kwargs)

            with (
                patch("feishu_bridge.events.subprocess.Popen", side_effect=popen),
                self.assertLogs("feishu_bridge.events", logging.DEBUG) as logs,
            ):
                worker = threading.Thread(target=consume_events, args=(config, bridge, stop))
                worker.start()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertGreaterEqual(len(attempts), 4)
            errors = [record.getMessage() for record in logs.records if record.levelno >= logging.ERROR]
            self.assertEqual(len(errors), 1)
            self.assertIn("lark_cli", errors[0])
            self.assertIn("install-service", errors[0])

    def test_consumer_restarts_after_exit_and_dispatches_events(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            fake_cli = folder / "lark"
            fake_cli.write_text(
                f"#!{sys.executable}\nimport json\n"
                'print(json.dumps({"type": "im.message.receive_v1", "chat_id": "oc_chat", "message_id": "m1",'
                ' "sender_id": "ou_user", "mentions": [{"id": "ou_bot"}], "content": "/help"}), flush=True)\n'
            )
            fake_cli.chmod(0o755)
            config = make_config(folder, lark_cli=str(fake_cli), restart_delay_seconds=0.01)
            bridge, _, lark = make_bridge(config)
            stop = threading.Event()
            starts = []
            real_popen = subprocess.Popen

            def popen(*args, **kwargs):
                starts.append(time.monotonic())
                if len(starts) >= 3:
                    stop.set()
                return real_popen(*args, **kwargs)

            with patch("feishu_bridge.events.subprocess.Popen", side_effect=popen):
                worker = threading.Thread(target=consume_events, args=(config, bridge, stop))
                worker.start()
                worker.join(10)
            self.assertFalse(worker.is_alive())
            self.assertGreaterEqual(len(starts), 3)
            # Each run redelivers m1; it is answered once.
            self.assertEqual(len(lark.replies), 1)
            self.assertIn("/status", lark.replies[0][1])

    def test_idle_event_consumer_stops_on_sigterm(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            fake_cli = folder / "lark"
            fake_cli.write_text(
                f"#!{sys.executable}\nimport signal,time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                'print("ready",flush=True)\ntime.sleep(30)\n'
            )
            fake_cli.chmod(0o755)
            script = """
import sys
from pathlib import Path
from feishu_bridge.config import BridgeConfig, FolderBinding
from feishu_bridge.bridge import Bridge
from feishu_bridge.store import Store
from feishu_bridge.runners import build_runners
from feishu_bridge.events import consume_events
folder=Path(sys.argv[1])
config=BridgeConfig(lark_cli=str(folder/'lark'), codex_cli='codex', cursor_cli='cursor', identity='bot',
                    event_key='event', event_timeout='20m', restart_delay_seconds=1, agent_timeout_seconds=10,
                    codex_args=(), db_path=folder/'db', bindings=(FolderBinding(folder,'chat',frozenset()),),
                    bot_open_id='ou_bot')
consume_events(config,Bridge(config,Store(config.db_path),build_runners(config),None))
"""
            child = subprocess.Popen([sys.executable, "-c", script, temp])
            try:
                time.sleep(0.5)
                child.send_signal(signal.SIGTERM)
                self.assertEqual(child.wait(timeout=9), 0)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
