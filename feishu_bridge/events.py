"""Event consumption from lark-cli and concurrent dispatch.

`lark-cli event consume` subprocesses run side by side, each restarted with backoff: the message
consumer (`config.event_key`, normally im.message.receive_v1), when the bridge handles card clicks a
`card.action.trigger` consumer, and with `auto_bind` one each for the bot being added to and removed from
a group. lark-cli takes one EventKey per process; all consumers of an app attach
to one local bus daemon that holds the app's single WebSocket connection. Runs must be bounded
(`--timeout`): an unbounded consume exits as soon as its stdin is closed.
"""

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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from feishu_bridge.cards import CARD_EVENT_TYPE, CardAction, CardCallbacks, parse_card_action
from feishu_bridge.config import BridgeConfig

if TYPE_CHECKING:
    from feishu_bridge.bridge import Bridge

LOGGER = logging.getLogger(__name__)

# A consumer that ran at least this long exited normally (e.g. lark-cli --timeout); restart at once.
HEALTHY_RUN_SECONDS = 30.0
MAX_RESTART_DELAY = 60.0
# lark-cli refuses card.action.trigger until the callback is enabled in the developer console. Check again
# this often, so buttons start working without a restart once the owner enables it.
CARD_UNAVAILABLE_RETRY_SECONDS = 600.0
READY_MARKER = "[event] ready"  # lark-cli's stderr line once the consumer is subscribed
BOT_ADDED = "im.chat.member.bot.added_v1"
BOT_REMOVED = "im.chat.member.bot.deleted_v1"
CARD_HINT = "Enable the card.action.trigger callback (long connection) in the Feishu developer console"
GROUP_HINT = (
    f"Subscribe to {BOT_ADDED} and {BOT_REMOVED} (long connection) in the Feishu developer console "
    "and grant im:chat.members:bot_access"
)
CONFIG_EXIT_CODES = frozenset({2, 3})  # validation (e.g. failed_precondition) / auth failure


def restart_delay(run_seconds: float, failures: int, base: float) -> tuple[float, int]:
    """Return (seconds to wait before restarting, updated consecutive quick-failure count)."""
    if run_seconds >= HEALTHY_RUN_SECONDS:
        return 0.0, 0
    failures += 1
    return min(base * 2 ** (failures - 1), MAX_RESTART_DELAY), failures


def read_stderr(stream: Any, label: str = "event consumer", tap: _StderrTap | None = None) -> None:
    for line in iter(stream.readline, ""):
        line = line.rstrip()
        if not line:
            continue
        if tap is None:
            LOGGER.info("%s: %s", label, line)
        else:
            tap.feed(line)


class _StderrTap:
    """Stderr of the card consumer: held back until it is ready, so a refused start logs one line, not a JSON dump.

    Written by the stderr thread; read after the process exited.
    """

    def __init__(self, label: str, on_ready: Callable[[], None]) -> None:
        self.label = label
        self.on_ready = on_ready
        self.ready = False
        self.lines: deque[str] = deque(maxlen=60)

    def feed(self, line: str) -> None:
        if not self.ready and READY_MARKER in line:
            self.ready = True
            self.on_ready()
        if self.ready:
            LOGGER.info("%s: %s", self.label, line)
        else:
            self.lines.append(line)

    def error(self) -> str:
        """`error.message` and `error.hint` of lark-cli's JSON error envelope, else the stderr tail."""
        text = "\n".join(self.lines)
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            try:
                envelope = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                envelope = None
            error = envelope.get("error") if isinstance(envelope, dict) else None
            if isinstance(error, dict):
                parts = [str(error[name]) for name in ("message", "hint") if error.get(name)]
                if parts:
                    return "; ".join(parts)
        return " ".join(text.split())[-500:]


class EventDispatcher:
    """Run different topic sessions concurrently while preserving per-topic FIFO order.

    Control commands (/stop, /status, /ok, ...) bypass the topic queues on a small separate executor,
    so they work while every task worker is busy. Card clicks (CardAction) take the same routes: 允许/拒绝/⏹
    run at once, 重试 waits in its topic's queue like a message because it runs an agent.
    """

    def __init__(self, bridge: Bridge, max_workers: int, max_pending: int = 256, control_workers: int = 4) -> None:
        self.bridge = bridge
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="bridge-task")
        self.control = ThreadPoolExecutor(max_workers=control_workers, thread_name_prefix="bridge-control")
        self.lock = threading.RLock()
        self.pending: dict[str, deque[dict[str, Any] | CardAction]] = {}
        self.active: set[str] = set()  # keys with a drain loop scheduled or running
        self.running: set[str] = set()  # keys whose event is inside bridge.handle_event right now
        self.closed = False
        self.capacity = threading.BoundedSemaphore(max_pending)
        bridge.queue_depth = self.queue_depth
        bridge.enqueue_job = self.submit_job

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
        ahead = self._enqueue(self.routing_key(event), event)
        if ahead:
            self._spawn(self.bridge.notify_queued, event, ahead)

    def submit_card_action(self, event: dict[str, Any]) -> None:
        """Dispatch one card.action.trigger event to `bridge.handle_card_action(CardAction)`."""
        handler = getattr(self.bridge, "handle_card_action", None)
        if handler is None:
            return
        try:
            action = parse_card_action(event)
        except Exception:  # noqa: BLE001 - a malformed event must not stop the consumer loop
            LOGGER.exception("failed to parse card action")
            return
        if action is None:
            LOGGER.info("ignored card event %s: not a bridge button", event.get("event_id") or "?")
            return
        if action.queued:
            notify = getattr(self.bridge, "notify_click_queued", None)
            if self._enqueue(action.key, action) and notify is not None:
                self._spawn(notify, action)
        else:
            self._spawn(handler, action)

    def submit_group_event(self, kind: str, event: dict[str, Any]) -> None:
        """The bot was added to or removed from a group: `bridge.handle_group_event(kind, event)`, off the queues."""
        handler = getattr(self.bridge, "handle_group_event", None)
        if handler is not None:
            self._spawn(handler, kind, event)

    def submit_job(self, key: str, job: Callable[[], None]) -> None:
        """Queue internal work (continuing an interrupted run) in a topic's FIFO, like a message of that topic.

        Only the bridge calls this; event payloads are JSON and can never be callables.
        """
        self._enqueue(key, job)

    def _enqueue(self, key: str, item: dict[str, Any] | CardAction) -> int:
        """Append to the topic's FIFO, blocking while max_pending items wait; return how many are ahead of it."""
        while not self.capacity.acquire(timeout=0.2):
            if self.closed:
                return 0
        with self.lock:
            if self.closed:
                self.capacity.release()
                return 0
            queue_for_key = self.pending.setdefault(key, deque())
            ahead = len(queue_for_key) + (1 if key in self.running else 0)
            queue_for_key.append(item)
            if key not in self.active:
                self.active.add(key)
                self.executor.submit(self._drain, key)
        return ahead

    def _drain(self, key: str) -> None:
        while True:
            with self.lock:
                self.running.discard(key)
                queue_for_key = self.pending.get(key)
                if self.closed or not queue_for_key:
                    self.pending.pop(key, None)
                    self.active.discard(key)
                    return
                item = queue_for_key.popleft()
                self.capacity.release()
                self.running.add(key)
            try:
                if isinstance(item, CardAction):
                    self.bridge.handle_card_action(item)
                elif callable(item):  # submit_job
                    item()
                else:
                    self.bridge.handle_event(item)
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


def _pump_events(
    process: subprocess.Popen,
    submit: Callable[[dict[str, Any]], None],
    stop: threading.Event,
    size: int,
    label: str = "event consumer",
    tap: _StderrTap | None = None,
) -> int:
    """Feed one consumer process's NDJSON stdout to `submit` until it exits or stop is set."""
    assert process.stdout is not None
    assert process.stderr is not None
    stderr_thread = threading.Thread(target=read_stderr, args=(process.stderr, label, tap), daemon=True)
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
            submit(event)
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


@dataclass
class _Consumer:
    """One `lark-cli event consume <key>` kept running by _run_consumer()."""

    label: str
    command: list[str]
    submit: Callable[[dict[str, Any]], None]
    report_missing: bool = True  # log a missing lark-cli at ERROR (only one consumer needs to)
    # Consumers the app may not be set up for (card clicks, group membership): whether they run. A refused
    # start turns `feature` off, logs `hint` and retries slowly instead of restarting in a loop.
    callbacks: CardCallbacks | None = None
    process: subprocess.Popen | None = None
    feature: str = "card buttons are off"
    hint: str = CARD_HINT


def _run_consumer(consumer: _Consumer, config: BridgeConfig, stop: threading.Event) -> None:
    """Run the consumer until `stop`, restarting it when it exits (quick failures back off)."""
    failures = 0
    missing_reported = False
    refusal_reported = ""
    while not stop.is_set():
        started = time.monotonic()
        code: int | None = None
        tap = _StderrTap(consumer.label, consumer.callbacks.mark_ready) if consumer.callbacks is not None else None
        try:
            process = subprocess.Popen(
                consumer.command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except FileNotFoundError:
            if consumer.report_missing and not missing_reported:
                LOGGER.error(
                    'cannot start the event consumer: %r not found. Set "lark_cli" in the config to the '
                    "absolute path of lark-cli (see `command -v lark-cli`), or run `feishu-bridge "
                    "install-service`, which records it for the service. Retrying with backoff.",
                    config.lark_cli,
                )
            missing_reported = True
        except OSError as exc:
            LOGGER.error("cannot start the %s %r: %s; retrying with backoff", consumer.label, config.lark_cli, exc)
        else:
            LOGGER.info("started %s: %s", consumer.label, " ".join(consumer.command))
            missing_reported = False
            consumer.process = process
            code = _pump_events(process, consumer.submit, stop, config.max_pending_events, consumer.label, tap)
        if stop.is_set():
            break
        run_seconds = time.monotonic() - started
        if consumer.callbacks is not None and tap is not None and not tap.ready and code in CONFIG_EXIT_CODES:
            # Not a crash: the app is not set up for card callbacks (yet). Text commands keep working.
            detail = tap.error() or f"exit code {code}"
            consumer.callbacks.mark_unavailable(detail)
            log = LOGGER.debug if detail == refusal_reported else LOGGER.warning
            log(
                "%s: lark-cli refused %s (%s). %s; checking again in %.0fs",
                consumer.feature,
                consumer.command[3],
                detail,
                consumer.hint,
                CARD_UNAVAILABLE_RETRY_SECONDS,
            )
            refusal_reported = detail
            failures = 0
            stop.wait(CARD_UNAVAILABLE_RETRY_SECONDS)
            continue
        delay, failures = restart_delay(run_seconds, failures, config.restart_delay_seconds)
        if delay:
            # A missing binary was reported once above; do not repeat it on every retry.
            log = LOGGER.debug if missing_reported else LOGGER.warning
            log("%s exited with code %s after %.1fs; restarting in %.1fs", consumer.label, code, run_seconds, delay)
            stop.wait(delay)
        else:
            LOGGER.info("%s exited with code %s after %.0fs; restarting", consumer.label, code, run_seconds)


def consume_events(config: BridgeConfig, bridge: Bridge, stop: threading.Event | None = None) -> None:
    """Run the lark-cli consumers forever, restarting them when they exit, until SIGTERM/SIGINT or `stop`.

    The card consumer runs only when the bridge has `handle_card_action`; its state is published as
    `bridge.card_callbacks` (a CardCallbacks, reused when the bridge already has one).
    """
    stop = stop or threading.Event()
    dispatcher = EventDispatcher(bridge, config.max_concurrent_tasks, config.max_pending_events)
    consume = [config.lark_cli, "event", "consume"]
    consumers = [
        _Consumer(
            "event consumer",
            [*consume, config.event_key, "--as", config.identity, "--timeout", config.event_timeout],
            dispatcher.submit,
        )
    ]
    if callable(getattr(bridge, "handle_card_action", None)) and config.event_key != CARD_EVENT_TYPE:
        callbacks = getattr(bridge, "card_callbacks", None)
        if not isinstance(callbacks, CardCallbacks):
            callbacks = CardCallbacks()
            bridge.card_callbacks = callbacks  # type: ignore[attr-defined]
        consumers.append(
            _Consumer(
                "card consumer",
                [*consume, CARD_EVENT_TYPE, "--as", "bot", "--timeout", config.event_timeout],
                dispatcher.submit_card_action,
                report_missing=False,
                callbacks=callbacks,
            )
        )
    if callable(getattr(bridge, "handle_group_event", None)) and config.auto_bind is not None:
        for key, what in ((BOT_ADDED, "added"), (BOT_REMOVED, "removed")):
            consumers.append(
                _Consumer(
                    f"group consumer (bot {what})",
                    [*consume, key, "--as", "bot", "--timeout", config.event_timeout],
                    lambda event, kind=key: dispatcher.submit_group_event(kind, event),
                    report_missing=False,
                    callbacks=CardCallbacks(),
                    feature="binding groups the bot is added to is off",
                    hint=GROUP_HINT,
                )
            )

    def request_stop(_signum: int = 0, _frame: Any = None) -> None:
        stop.set()
        dispatcher.request_stop()
        bridge.cancel_all()
        for runner in bridge.runners.values():
            runner.cancel_event.set()
        for consumer in consumers:
            process = consumer.process
            if process is not None and process.poll() is None:
                process.terminate()

    install_signals = threading.current_thread() is threading.main_thread()
    if install_signals:
        previous_term = signal.signal(signal.SIGTERM, request_stop)
        previous_int = signal.signal(signal.SIGINT, request_stop)
    resume = getattr(bridge, "resume_interrupted", None)
    if callable(resume):
        resume()  # continuations go first in their topics' queues, before any event arrives
    side = [
        threading.Thread(target=_run_consumer, args=(consumer, config, stop), name=consumer.label, daemon=True)
        for consumer in consumers[1:]
    ]
    try:
        for thread in side:
            thread.start()
        _run_consumer(consumers[0], config, stop)
    finally:
        request_stop()
        for thread in side:
            if thread.is_alive():
                thread.join(timeout=15)
        for consumer in consumers:
            process = consumer.process
            if process is not None and process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        dispatcher.shutdown()
        if install_signals:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
