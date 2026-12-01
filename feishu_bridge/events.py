"""Event consumption from lark-cli and concurrent dispatch."""

from __future__ import annotations

import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from feishu_bridge.bridge import Bridge
from feishu_bridge.config import BridgeConfig

LOGGER = logging.getLogger(__name__)

# A consumer that ran at least this long exited normally (e.g. lark-cli --timeout); restart at once.
HEALTHY_RUN_SECONDS = 30.0
MAX_RESTART_DELAY = 60.0


def restart_delay(run_seconds: float, failures: int, base: float) -> tuple[float, int]:
    """Return (seconds to wait before restarting, updated consecutive quick-failure count)."""
    if run_seconds >= HEALTHY_RUN_SECONDS:
        return 0.0, 0
    failures += 1
    return min(base * 2 ** (failures - 1), MAX_RESTART_DELAY), failures


def read_stderr(stream: Any) -> None:
    for line in iter(stream.readline, ""):
        if line:
            LOGGER.info("event consumer: %s", line.rstrip())


class EventDispatcher:
    """Run different topic sessions concurrently while preserving per-topic FIFO order.

    Control commands (/stop, /status, /ok, ...) bypass the topic queues on a small separate executor,
    so they work while every task worker is busy.
    """

    def __init__(self, bridge: Bridge, max_workers: int, max_pending: int = 256, control_workers: int = 4) -> None:
        self.bridge = bridge
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="bridge-task")
        self.control = ThreadPoolExecutor(max_workers=control_workers, thread_name_prefix="bridge-control")
        self.lock = threading.RLock()
        self.pending: dict[str, deque[dict[str, Any]]] = {}
        self.active: set[str] = set()  # keys with a drain loop scheduled or running
        self.running: set[str] = set()  # keys whose event is inside bridge.handle_event right now
        self.closed = False
        self.capacity = threading.BoundedSemaphore(max_pending)
        bridge.queue_depth = self.queue_depth

    @staticmethod
    def routing_key(event: dict[str, Any]) -> str:
        chat_id = str(event.get("chat_id") or "")
        root_id = str(
            event.get("root_id")
            or event.get("thread_id")
            or event.get("message_id")
            or event.get("id")
            or event.get("event_id")
            or id(event)
        )
        return f"{chat_id}:{root_id}" if chat_id else f"unrouted:{root_id}"

    def queue_depth(self, key: str) -> int:
        with self.lock:
            return len(self.pending.get(key, ()))

    def _spawn(self, function: Callable[..., None], *args: Any) -> None:
        def call() -> None:
            try:
                function(*args)
            except Exception:  # noqa: BLE001 - one bad event must not kill the control worker
                LOGGER.exception("unhandled control event failure")

        with self.lock:
            if self.closed:
                return
            try:
                self.control.submit(call)
            except RuntimeError:  # executor already shut down
                LOGGER.debug("dropping control work after shutdown")

    def submit(self, event: dict[str, Any]) -> None:
        try:
            accepted = self.bridge.accepts(event)
            control = accepted and self.bridge.is_control(event)
        except Exception:  # noqa: BLE001 - a malformed event must not stop the consumer loop
            LOGGER.exception("failed to classify event")
            return
        if not accepted:
            return
        if control:
            self._spawn(self.bridge.handle_control, event)
            return
        while not self.capacity.acquire(timeout=0.2):
            if self.closed:
                return
        key = self.routing_key(event)
        with self.lock:
            if self.closed:
                self.capacity.release()
                return
            queue_for_key = self.pending.setdefault(key, deque())
            ahead = len(queue_for_key) + (1 if key in self.running else 0)
            queue_for_key.append(event)
            if key not in self.active:
                self.active.add(key)
                self.executor.submit(self._drain, key)
        if ahead:
            self._spawn(self.bridge.notify_queued, event, ahead)

    def _drain(self, key: str) -> None:
        while True:
            with self.lock:
                self.running.discard(key)
                queue_for_key = self.pending.get(key)
                if self.closed or not queue_for_key:
                    self.pending.pop(key, None)
                    self.active.discard(key)
                    return
                event = queue_for_key.popleft()
                self.capacity.release()
                self.running.add(key)
            try:
                self.bridge.handle_event(event)
            except Exception:  # noqa: BLE001 - one bad event must not kill the dispatcher worker
                LOGGER.exception("unhandled bridge event failure")

    def request_stop(self) -> None:
        with self.lock:
            self.closed = True
            for events in self.pending.values():
                for _ in events:
                    self.capacity.release()
            self.pending.clear()

    def shutdown(self) -> None:
        self.request_stop()
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.control.shutdown(wait=True, cancel_futures=True)


def _pump_events(process: subprocess.Popen, dispatcher: EventDispatcher, stop: threading.Event, size: int) -> int:
    """Feed one consumer process's NDJSON stdout to the dispatcher until it exits or stop is set."""
    assert process.stdout is not None
    assert process.stderr is not None
    stderr_thread = threading.Thread(target=read_stderr, args=(process.stderr,), daemon=True)
    stderr_thread.start()
    output: queue.Queue[str | None] = queue.Queue(maxsize=size)
    reader_stop = threading.Event()

    def read_events(stream: Any) -> None:
        def put(item: str | None) -> None:
            while not reader_stop.is_set():
                try:
                    output.put(item, timeout=0.2)
                    return
                except queue.Full:
                    continue

        try:
            for event_line in stream:
                put(event_line)
        finally:
            put(None)

    reader = threading.Thread(target=read_events, args=(process.stdout,), daemon=True)
    reader.start()
    try:
        while not stop.is_set():
            try:
                line = output.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                LOGGER.warning("ignored non-JSON event output")
                continue
            if not isinstance(event, dict):
                LOGGER.warning("ignored non-object event")
                continue
            dispatcher.submit(event)
    finally:
        reader_stop.set()
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        # A CLI child can inherit the pipes after its parent exits.
        if reader.is_alive() or stderr_thread.is_alive():
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        reader.join(timeout=0.5)
        stderr_thread.join(timeout=0.5)
        if reader.is_alive() or stderr_thread.is_alive():
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            reader.join(timeout=1)
            stderr_thread.join(timeout=1)
        if not reader.is_alive():
            process.stdout.close()
        if not stderr_thread.is_alive():
            process.stderr.close()
    return process.wait()


def consume_events(config: BridgeConfig, bridge: Bridge, stop: threading.Event | None = None) -> None:
    """Run `lark-cli event consume` forever, restarting it when it exits, until SIGTERM/SIGINT or `stop`."""
    stop = stop or threading.Event()
    dispatcher = EventDispatcher(bridge, config.max_concurrent_tasks, config.max_pending_events)
    current: list[subprocess.Popen] = []

    def request_stop(_signum: int = 0, _frame: Any = None) -> None:
        stop.set()
        dispatcher.request_stop()
        bridge.cancel_all()
        for runner in bridge.runners.values():
            runner.cancel_event.set()
        if current and current[0].poll() is None:
            current[0].terminate()

    install_signals = threading.current_thread() is threading.main_thread()
    if install_signals:
        previous_term = signal.signal(signal.SIGTERM, request_stop)
        previous_int = signal.signal(signal.SIGINT, request_stop)
    failures = 0
    missing_reported = False
    command = [
        config.lark_cli,
        "event",
        "consume",
        config.event_key,
        "--as",
        config.identity,
        "--timeout",
        config.event_timeout,
    ]
    try:
        while not stop.is_set():
            started = time.monotonic()
            code: int | None = None
            try:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except FileNotFoundError:
                if not missing_reported:
                    LOGGER.error(
                        'cannot start the event consumer: %r not found. Set "lark_cli" in the config to the '
                        "absolute path of lark-cli (see `command -v lark-cli`), or run `feishu-bridge "
                        "install-service`, which records it for the service. Retrying with backoff.",
                        config.lark_cli,
                    )
                    missing_reported = True
            except OSError as exc:
                LOGGER.error("cannot start the event consumer %r: %s; retrying with backoff", config.lark_cli, exc)
            else:
                LOGGER.info("started event consumer: %s", " ".join(command))
                missing_reported = False
                current[:] = [process]
                code = _pump_events(process, dispatcher, stop, config.max_pending_events)
            if stop.is_set():
                break
            run_seconds = time.monotonic() - started
            delay, failures = restart_delay(run_seconds, failures, config.restart_delay_seconds)
            if delay:
                # A missing binary was reported once above; do not repeat it on every retry.
                log = LOGGER.debug if missing_reported else LOGGER.warning
                log("event consumer exited with code %s after %.1fs; restarting in %.1fs", code, run_seconds, delay)
                stop.wait(delay)
            else:
                LOGGER.info("event consumer exited with code %s after %.0fs; restarting", code, run_seconds)
    finally:
        request_stop()
        if current and current[0].poll() is None:
            try:
                current[0].wait(timeout=5)
            except subprocess.TimeoutExpired:
                current[0].kill()
                current[0].wait()
        dispatcher.shutdown()
        if install_signals:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
