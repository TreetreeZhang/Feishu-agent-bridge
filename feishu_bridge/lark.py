"""Feishu messaging via lark-cli, identity detection, and the live progress message.

Facts this module relies on (verified 2026-11 against lark-cli 1.0.92 and the Feishu docs):
- `im +messages-reply/+messages-edit --markdown` wrap the text in a post `md` element
  (`{"zh_cn":{"content":[[{"tag":"md","text":...}]]}}`); editing post -> post is supported.
- An @mention inside `md` is `<at user_id="ou_xxx"></at>` (open.feishu.cn, 发送消息内容 / md 标签).
- A message can be edited at most 20 times (error 230072); messages past the tenant's edit
  window cannot be edited (230075); post bodies are limited to 30 KB; replies to one chat share
  5 QPS across bots (open.feishu.cn, 编辑消息 / 回复消息).
- `reply --idempotency-key` maps to the API `uuid` (max 50 chars, deduplicated for 1 hour).
- Interactive cards (see cards.py) are sent with `+messages-reply --msg-type interactive --content <JSON>`
  and updated with `im messages patch` (PATCH); card updates have no documented edit-count cap, only
  14 days, 5 updates/s per message and 30 KB (open.feishu.cn, 更新应用发送的消息卡片).
- A failed call exits non-zero and prints `{"ok": false, "error": {"type": ..., ...}}` to stderr; `type` is
  "network" when Feishu could not be reached (DNS, TLS handshake timeout, EOF; also for the token request) and
  "api" with a `code` when Feishu answered with an error (lark-cli 1.0.92, checked 2026-12).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

LOGGER = logging.getLogger(__name__)
MAX_MESSAGE_CHARS = 6000
MAX_EDITS_PER_MESSAGE = 20
EDIT_REFUSED_CODES = frozenset({230072, 230075})  # edit cap reached / edit window expired
CARD_REFUSED_CODES = frozenset({230011, 230031, 230110})  # recalled / older than 14 days / deleted
RATE_LIMIT_CODES = frozenset({230020, 99991400})
MAX_IDEMPOTENCY_KEY = 50
NETWORK_RETRY_DELAYS = (2.0, 5.0, 15.0)  # pauses before each retry of a call that could not reach Feishu

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class LarkMessenger(Protocol):
    def reply(self, message_id: str, text: str, idempotency_key: str) -> str: ...

    def edit(self, message_id: str, text: str) -> None: ...

    def add_reaction(self, message_id: str, emoji_type: str) -> str: ...

    def remove_reaction(self, message_id: str, reaction_id: str) -> None: ...


class CardMessenger(Protocol):
    """Optional messenger methods for interactive cards; callers check with hasattr()."""

    def reply_card(self, message_id: str, card: dict[str, Any], idempotency_key: str) -> str: ...

    def update_card(self, message_id: str, card: dict[str, Any]) -> None: ...


class LarkError(RuntimeError):
    """A lark-cli call failed; `code` is the Feishu error code when one was reported.

    `kind` is lark-cli's error type ("network", "api", "validation", ...), "" when it gave none.
    """

    def __init__(self, message: str, code: int | None = None, kind: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.kind = kind


def json_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False)


def mention(open_id: str) -> str:
    """Markdown that renders as an @mention (and notifies) inside a reply."""
    open_id = re.sub(r"[^A-Za-z0-9_-]", "", open_id or "")
    return f'<at user_id="{open_id}"></at>' if open_id else ""


_AT_TAG = re.compile(r"<(/?at\b)", re.IGNORECASE)


def neutralize_mentions(text: str) -> str:
    """Break `<at ...>` tags in untrusted text (agent output, synced sessions) so they cannot @ anyone.

    A zero-width space after `<` keeps the text readable; apply before adding the bridge's own mention().
    """
    return _AT_TAG.sub("<\u200b\\1", text)


_MD_SPECIAL = re.compile(r"([\\`*_~\[\]<>|#])")


def escape_markdown(text: str) -> str:
    """Escape characters that would turn plain text into Markdown/HTML markup."""
    return _MD_SPECIAL.sub(r"\\\1", " ".join(text.split()))


def code_span(text: str) -> str:
    """Inline code that survives backticks inside `text`."""
    text = " ".join(text.split())
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


# ---------------------------------------------------------------- lark-cli plumbing


def _error_code(text: str) -> int | None:
    match = re.search(r"\b(2300\d\d|9999\d{4})\b", text)
    return int(match.group(1)) if match else None


def _decode(stdout: str) -> Any:
    """Parse lark-cli JSON output (a JSON document, or ndjson whose first line is the body)."""
    stdout = stdout.strip()
    for candidate in (stdout, stdout.splitlines()[0] if stdout else ""):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    return None


def _error_kind(envelope: Any) -> str:
    """The `error.type` of a lark-cli JSON envelope ("network", "api", ...), or "" when it has none."""
    error = envelope.get("error") if isinstance(envelope, dict) else None
    kind = error.get("type") if isinstance(error, dict) else None
    return kind if isinstance(kind, str) else ""


def _call(cli: str, args: Sequence[str], *, run: Runner = subprocess.run, timeout: float = 30) -> dict[str, Any]:
    """Run lark-cli and return the decoded output (the `data` member when present)."""
    command = [cli, *args]
    LOGGER.debug("running Lark command: %s", command[:4] + ["..."])
    try:
        result = run(command, text=True, capture_output=True, check=False, timeout=timeout)
    except FileNotFoundError:
        raise LarkError(f"找不到 lark-cli：{cli}") from None
    except subprocess.TimeoutExpired:
        raise LarkError(f"lark-cli 超时（{timeout:.0f}s）：{' '.join(command[1:3])}") from None
    envelope = _decode(result.stdout)
    if isinstance(envelope, dict) and (envelope.get("ok") is False or result.returncode != 0):
        error = envelope.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            raise LarkError(
                f"{error.get('message') or json_text(error)}" + (f"（{code}）" if code else ""),
                int(code) if isinstance(code, int) else None,
                _error_kind(envelope),
            )
        message = json_text(error or envelope.get("msg") or envelope)
        raise LarkError(message, _error_code(message), _error_kind(envelope))
    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "lark-cli failed"
        raise LarkError(message, _error_code(message), _error_kind(_decode(result.stderr)))
    if envelope is None:
        if result.stdout.strip():
            raise LarkError("lark-cli returned invalid JSON")
        return {}
    if not isinstance(envelope, dict):
        return {"value": envelope}
    data = envelope.get("data", envelope)
    return data if isinstance(data, dict) else {"value": data}


def _short_key(key: str) -> str:
    if len(key) <= MAX_IDEMPOTENCY_KEY:
        return key
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return f"{key[: MAX_IDEMPOTENCY_KEY - 17]}-{digest}"


_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((?!img_)([^)\s]*)\)")


def prepare_markdown(text: str) -> str:
    """Turn image syntax into links so lark-cli never downloads URLs found in agent output."""
    if "![" not in text:
        return text
    lines = text.split("\n")
    states = _fence_states(lines)
    return "\n".join(
        line if states[index] is not None or _FENCE_RE.match(line) else _IMAGE_RE.sub(r"[\1](\2)", line)
        for index, line in enumerate(lines)
    )


class SubprocessLark:
    def __init__(
        self,
        cli: str,
        identity: str,
        *,
        run: Runner = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        network_retry_delays: Sequence[float] = NETWORK_RETRY_DELAYS,
    ) -> None:
        self.cli = cli
        self.identity = identity
        self.run = run
        self.sleep = sleep
        self.network_retry_delays = tuple(network_retry_delays)

    def _run(self, args: list[str]) -> dict[str, Any]:
        """Run one lark-cli call; one that could not reach Feishu is retried after each of `network_retry_delays`.

        Every attempt sends the same arguments, so a reply that did go through keeps its idempotency key and is
        not duplicated. Other errors are raised at once.
        """
        command = [*args, "--as", self.identity, "--format", "json"]
        attempts = len(self.network_retry_delays) + 1
        for attempt, delay in enumerate(self.network_retry_delays, start=1):
            try:
                return _call(self.cli, command, run=self.run)
            except LarkError as exc:
                if exc.kind != "network":
                    raise
                LOGGER.warning(
                    "lark-cli %s could not reach Feishu (attempt %d/%d); retrying in %gs: %s",
                    " ".join(args[:2]),
                    attempt,
                    attempts,
                    delay,
                    " ".join(str(exc).split())[:400],
                )
            self.sleep(delay)
        return _call(self.cli, command, run=self.run)

    def reply(self, message_id: str, text: str, idempotency_key: str) -> str:
        key = _short_key(idempotency_key)
        base = ["im", "+messages-reply", "--message-id", message_id, "--reply-in-thread", "--idempotency-key", key]
        markdown = [*base, f"--markdown={prepare_markdown(text)}"]
        # Retries reuse the idempotency key, so a request that did go through is never duplicated.
        try:
            data = self._run(markdown)
        except LarkError as exc:
            if str(exc).startswith("找不到 lark-cli"):
                raise
            if exc.code in RATE_LIMIT_CODES:  # 5 QPS per chat, shared by all bots
                LOGGER.warning("reply rate-limited; retrying once")
                self.sleep(1.5)
                data = self._run(markdown)
            else:
                LOGGER.warning("markdown reply failed (%s); retrying as plain text", exc)
                data = self._run([*base, f"--text={text}"])
        if not data.get("message_id"):
            raise LarkError("Lark reply did not include a message_id")
        return str(data["message_id"])

    def edit(self, message_id: str, text: str) -> None:
        self._run(["im", "+messages-edit", "--message-id", message_id, f"--markdown={prepare_markdown(text)}"])

    def send(self, chat_id: str, text: str, idempotency_key: str) -> str:
        """Post a new Markdown message to a chat, or privately to a user (an ou_ id); returns its message_id."""
        data = self._run(
            [
                "im",
                "+messages-send",
                *_receiver(chat_id),
                "--idempotency-key",
                _short_key(idempotency_key),
                f"--markdown={prepare_markdown(text)}",
            ]
        )
        return str(data.get("message_id") or "")

    def send_card(self, chat_id: str, card: dict[str, Any], idempotency_key: str) -> str:
        """Post an interactive card as a new message to a chat, or privately to a user (an ou_ id)."""
        args = [
            "im",
            "+messages-send",
            *_receiver(chat_id),
            "--idempotency-key",
            _short_key(idempotency_key),
            "--msg-type",
            "interactive",
            f"--content={_card_json(card)}",
        ]
        data = self._run(args)
        if not data.get("message_id"):
            raise LarkError("Lark card message did not include a message_id")
        return str(data["message_id"])

    def reply_card(self, message_id: str, card: dict[str, Any], idempotency_key: str) -> str:
        """Reply in thread with an interactive card (Card JSON 2.0); returns the card's message_id."""
        args = [
            "im",
            "+messages-reply",
            "--message-id",
            message_id,
            "--reply-in-thread",
            "--idempotency-key",
            _short_key(idempotency_key),
            "--msg-type",
            "interactive",
            f"--content={_card_json(card)}",
        ]
        try:
            data = self._run(args)
        except LarkError as exc:
            if exc.code not in RATE_LIMIT_CODES:
                raise
            LOGGER.warning("card reply rate-limited; retrying once")
            self.sleep(1.5)
            data = self._run(args)
        if not data.get("message_id"):
            raise LarkError("Lark card reply did not include a message_id")
        return str(data["message_id"])

    def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        """Replace a card the bot sent (PATCH); the card must keep `config.update_multi: true`."""
        data = json.dumps({"content": _card_json(card)}, ensure_ascii=False)
        self._run(["im", "messages", "patch", "--message-id", message_id, f"--data={data}"])

    def add_reaction(self, message_id: str, emoji_type: str) -> str:
        data = self._run(
            [
                "im",
                "reactions",
                "create",
                "--params",
                json.dumps({"message_id": message_id}),
                "--data",
                json.dumps({"reaction_type": {"emoji_type": emoji_type}}),
            ]
        )
        if not data.get("reaction_id"):
            raise LarkError("Lark reaction did not include a reaction_id")
        return str(data["reaction_id"])

    def remove_reaction(self, message_id: str, reaction_id: str) -> None:
        self._run(
            [
                "im",
                "reactions",
                "delete",
                "--params",
                json.dumps({"message_id": message_id, "reaction_id": reaction_id}),
            ]
        )


def _receiver(chat_id: str) -> list[str]:
    """+messages-send target: a user's open_id (a private message from the bot) or a chat."""
    return ["--user-id", chat_id] if chat_id.startswith("ou_") else ["--chat-id", chat_id]


def _card_json(card: dict[str, Any]) -> str:
    return json.dumps(card, ensure_ascii=False, separators=(",", ":"))


def reply_card_or_text(
    lark: LarkMessenger, message_id: str, card: dict[str, Any] | None, text: str, idempotency_key: str
) -> tuple[str, bool]:
    """Reply with `card`, or with the Markdown `text` when there is no card, no card support or it fails.

    Returns (message_id, sent_as_card). Both attempts share the idempotency key, so a card that did go
    through despite an error is not duplicated.
    """
    reply_card = getattr(lark, "reply_card", None)
    if card is not None and callable(reply_card):
        try:
            return reply_card(message_id, card, idempotency_key), True
        except Exception as exc:  # noqa: BLE001 - the Markdown text carries the same information
            if str(exc).startswith("找不到 lark-cli"):
                raise
            LOGGER.warning("card reply failed (%s); sending Markdown instead", exc)
    return lark.reply(message_id, text, idempotency_key), False


# ---------------------------------------------------------------- detection (read-only) and setup


def _find_open_id(value: Any, parent_keys: tuple[str, ...]) -> str:
    """Depth-first search for an ou_ open_id stored under one of `parent_keys`."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in parent_keys and isinstance(item, dict):
                for id_key in ("open_id", "openId", "user_open_id", "userOpenId"):
                    candidate = item.get(id_key)
                    if isinstance(candidate, str) and candidate.startswith("ou_"):
                        return candidate
            found = _find_open_id(item, parent_keys)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_open_id(item, parent_keys)
            if found:
                return found
    return ""


def detect_bot_open_id(cli: str, *, run: Runner = subprocess.run) -> str:
    """The app bot's open_id via `GET /open-apis/bot/v3/info` (read-only)."""
    base = [cli, "api", "GET", "/open-apis/bot/v3/info", "--as", "bot", "--format"]
    # `--format json` keeps only `data`, which this endpoint does not use; ndjson prints the raw body.
    for output in ("ndjson", "json"):
        try:
            data = _call(base[0], [*base[1:], output], run=run)
        except LarkError as exc:
            last_error = exc
            continue
        open_id = _find_open_id({"root": data}, ("bot", "root"))
        if open_id:
            return open_id
        last_error = LarkError("bot/v3/info 没有返回 open_id")
    raise LarkError(f"无法检测机器人 open_id：{last_error}；可在配置中写 bot_open_id")


def detect_user_open_id(cli: str, *, run: Runner = subprocess.run) -> str:
    """open_id of the user logged in to lark-cli (`lark-cli auth status`, local and read-only)."""
    data = _call(cli, ["auth", "status"], run=run, timeout=15)
    identities = data.get("identities") if isinstance(data.get("identities"), dict) else {}
    open_id = _find_open_id({"user": identities.get("user") or {}}, ("user",)) or _find_open_id(data, ("user",))
    if not open_id:
        raise LarkError("lark-cli 没有登录用户身份（运行 lark-cli auth login）")
    return open_id


def create_topic_chat(cli: str, name: str, owner_open_id: str, *, run: Runner = subprocess.run) -> str:
    """Create a private topic group as the bot (bot = manager, owner invited as group owner); return chat_id."""
    args = [
        "im",
        "+chat-create",
        "--name",
        name[:60],
        "--chat-mode",
        "topic",
        "--type",
        "private",
        "--set-bot-manager",
        "--as",
        "bot",
        "--format",
        "json",
    ]
    if owner_open_id:
        args += ["--users", owner_open_id, "--owner", owner_open_id]
    data = _call(cli, args, run=run)
    chat_id = data.get("chat_id")
    if not isinstance(chat_id, str) or not chat_id.startswith("oc_"):
        raise LarkError("建群成功但没有返回 chat_id")
    return chat_id


def chat_info(cli: str, chat_id: str, *, run: Runner = subprocess.run) -> dict[str, Any]:
    """Group info as seen by the bot (name, chat_mode, ...); fails when the bot is not in the group."""
    return _call(cli, ["im", "chats", "get", "--params", json.dumps({"chat_id": chat_id}), "--as", "bot"], run=run)


# ---------------------------------------------------------------- live progress message

OUTCOMES = {"done": "✅ 完成", "failed": "❌ 失败", "stopped": "⏹ 已停止"}
EMPTY_ANSWER = "（代理没有返回文本结果）"
PAUSED_NOTE = "> 实时进度到此暂停（飞书每条消息最多编辑 20 次）。完成后会另发消息通知；/status 查看最新进度。"


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


_BLOCK_START = re.compile(r"^ {0,3}(#{1,6}\s|```|~~~|[-*+]\s|>|\||\d+[.)]\s)")


def _with_mention(mark: str, chunk: str) -> str:
    # A heading/list/fence must start its own line, so the mention gets its own paragraph.
    return f"{mark}\n\n{chunk}" if _BLOCK_START.match(chunk) else f"{mark} {chunk}"


def _cards():
    """feishu_bridge.cards, imported late because it builds on this module's Markdown helpers."""
    from feishu_bridge import cards

    return cards


_MENTION_ID = re.compile(r'<at user_id="([A-Za-z0-9_-]+)"></at>')


def _same_text(narration: str, answer: str) -> bool:
    """Whether the last narration is (part of) the final answer, so the process need not repeat it."""
    text = neutralize_mentions(narration.strip())
    return bool(text and answer) and text in answer


PATH_STEP_KINDS = frozenset({"读取", "修改", "写入", "检查诊断"})  # step kinds whose detail is a list of files
STEP_CHARS = 160


def group_steps(steps: Sequence[str]) -> list[str]:
    """Consecutive steps of one kind ("kind: detail") as one line, so a burst of reads takes one row.

    Files are listed ("读取 ×5: a.py, b.py, c.py 等 4 个"); other kinds show their latest detail
    ("命令 ×3: pytest -q").
    """
    groups: list[tuple[str, list[str]]] = []
    for label in steps:
        kind, separator, detail = label.partition(": ")
        if not separator:
            kind, detail = label, ""
        if groups and groups[-1][0] == kind:
            groups[-1][1].append(detail)
        else:
            groups.append((kind, [detail]))
    lines = []
    for kind, details in groups:
        if len(details) == 1:
            line = f"{kind}: {details[0]}" if details[0] else kind
        else:
            if kind in PATH_STEP_KINDS:
                files = list(dict.fromkeys(detail for detail in details if detail))
                detail = ", ".join(files[:3]) + (f" 等 {len(files)} 个" if len(files) > 3 else "")
            else:
                detail = next((item for item in reversed(details) if item), "")
            line = f"{kind} ×{len(details)}: {detail}" if detail else f"{kind} ×{len(details)}"
        lines.append(line[:STEP_CHARS])
    return lines


class ProgressReply:
    """One live status message per agent run; the final answer goes out as a new reply.

    Contract used by the bridge:
      text(t)   latest assistant text (replaces the previous one); update() is an alias
      step(s)   append one tool step, e.g. "Bash: pytest -q"
      status(s) transient status line, e.g. "等待批准：Bash rm -rf build" ("" clears it)
      mark_stopping()
                a stop was requested: the status line says so and the ⏹ button disappears
      finish(text, outcome="done"|"failed"|"stopped", summary="", mention="", retry_action=None)
                deliver the result; `mention` (markup from mention()) notifies the user and
                `retry_action` (a cards.action_value) adds a 重试 button to a failed/stopped
                result. Card mode leaves one card per run: the result with the run's whole
                process (narration and steps, in order) folded in. With a mention it is a new
                reply (Feishu only notifies for new messages) and the status card is recalled,
                or collapsed when recalling fails; without one (the requester pressed ⏹) the
                status card turns into it. Text mode, an answer too long for a card, or a
                failed card: the status message collapses to one line plus recent steps and
                `text` goes out as new Markdown reply(ies), `mention` before the first chunk
                (a failed/stopped result with `retry_action` as a card if the messenger can).

    Text mode (default): Feishu allows 20 edits per message, so edits are spread out: the gap before
    the n-th edit grows along EDIT_GAPS (about an hour of live updates in total), an edit that would
    only refresh the elapsed time waits at least ELAPSED_REFRESH_SECONDS, the last live edit says that
    live updates are paused, and one edit stays reserved for the final collapse.

    Card mode (`stop_action` given and the messenger has reply_card/update_card): the status message is
    an interactive card with a ⏹ 停止 button. Card updates are not capped, so the gap stops growing at
    the end of CARD_EDIT_GAPS and updates never pause. If the card cannot be sent, text mode is used.

    Rendering runs in a worker thread, so slow edits never block agent output.
    """

    MAX_STEPS = 8  # rows of (grouped) steps on the status message
    RECENT_STEPS = 100  # raw steps kept for those rows
    MAX_TIMELINE = 400  # process entries kept for the result card; older ones are counted, not kept
    PROCESS_TEXT_CHARS = 1500  # per narration entry in the folded process
    CARD_MAX_BYTES = 28_000  # Feishu rejects cards over 30 KB; the process is trimmed from the start
    LIVE_TEXT_CHARS = 1500
    ELAPSED_REFRESH_SECONDS = 15
    EDIT_GAPS = (1, 2, 3, 5, 8, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300, 600, 900, 1200)
    CARD_EDIT_GAPS = (1, 2, 3, 5, 8, 10, 15)
    LIVE_EDITS = MAX_EDITS_PER_MESSAGE - 1
    STOPPING_LABEL = "正在停止…"

    def __init__(
        self,
        lark: LarkMessenger,
        source_id: str,
        interval: float,
        *,
        title: str = "",
        clock: Callable[[], float] = time.monotonic,
        stop_action: dict[str, Any] | None = None,
    ) -> None:
        self.lark = lark
        self.source_id = source_id
        self.interval = interval
        self.title = title
        self.clock = clock
        self.stop_action = stop_action
        self.started = clock()
        self.latest = ""
        self.state_line = ""
        self.steps: list[str] = []  # the most recent raw steps
        self.step_count = 0
        self.timeline: list[tuple[str, str]] = []  # ("text" | "step", value) in order: the run's process
        self.timeline_dropped = 0
        self.stopping = False
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.edits = 0  # successful live edits
        self.live = True  # live edits still allowed
        self.editable = True  # False once Feishu refused edits for good
        self.card = False  # the status message is an interactive card
        self.backoff = 1.0
        self.finished = False
        self.collapsed = False  # the status message got its final form
        signature, self.sent = self._snapshot()
        self.sent_signature = signature
        self.last_edit = self.started
        self.message_id = self._send_status()
        self.worker = threading.Thread(target=self._work, daemon=True)
        self.worker.start()

    def _send_status(self) -> str:
        key = f"progress-{self.source_id}"
        reply_card = getattr(self.lark, "reply_card", None)
        if self.stop_action is not None and callable(reply_card) and callable(getattr(self.lark, "update_card", None)):
            try:
                message_id = reply_card(self.source_id, self._card_snapshot()[1], key)
            except Exception as exc:  # noqa: BLE001 - a text status message works without buttons
                if str(exc).startswith("找不到 lark-cli"):
                    raise
                LOGGER.warning("status card failed for %s (%s); using a text status message", self.source_id, exc)
            else:
                self.card = True
                return message_id
        return self.lark.reply(self.source_id, self.sent, key)

    # -- producer side (agent thread): only touch state under the lock

    def text(self, text: str) -> None:
        with self.lock:
            self.latest = text or ""
            value = self.latest.strip()
            if not value:
                return
            last = self.timeline[-1] if self.timeline else None
            if last is not None and last[0] == "text" and value.startswith(last[1]):
                self.timeline[-1] = ("text", value)  # the same message, streamed further
            else:
                self._record(("text", value))

    update = text

    def step(self, label: str) -> None:
        label = " ".join(label.split())[:STEP_CHARS]
        if not label:
            return
        with self.lock:
            self.step_count += 1
            self.steps = [*self.steps, label][-self.RECENT_STEPS :]
            self._record(("step", label))

    def _record(self, entry: tuple[str, str]) -> None:
        """Append to the process; caller holds the lock."""
        self.timeline.append(entry)
        if len(self.timeline) > self.MAX_TIMELINE:
            del self.timeline[0]
            self.timeline_dropped += 1

    def status(self, label: str) -> None:
        with self.lock:
            self.state_line = " ".join((label or "").split())

    def mark_stopping(self, label: str = STOPPING_LABEL) -> None:
        with self.lock:
            self.stopping = True
            self.state_line = " ".join(label.split())

    # -- rendering (callers hold self.lock where noted)

    def _signature(self) -> tuple:
        """Content without the clock; caller holds the lock."""
        return (self.state_line, self.step_count, self.latest, self.stopping)

    def _header(self, outcome: str = "", summary: str = "") -> str:
        state = OUTCOMES[outcome] if outcome else "⏳ 运行中"
        parts = [f"**{state}**", format_duration(self.clock() - self.started)]
        if self.step_count:
            parts.append(f"{self.step_count} 步")
        if self.title:
            parts.append(escape_markdown(self.title))
        if summary:
            parts.append(escape_markdown(summary))
        return " · ".join(parts)

    def _steps_block(self) -> str:
        """The latest rows of grouped steps; the header carries the total, the result card all of them."""
        rows = group_steps(self.steps)[-self.MAX_STEPS :]
        return "\n".join(f"- {code_span(neutralize_mentions(row))}" for row in rows)  # labels quote agent input

    def _subtitle(self, summary: str = "") -> str:
        parts = [format_duration(self.clock() - self.started)]
        if self.step_count:
            parts.append(f"{self.step_count} 步")
        if self.title:
            parts.append(self.title)
        if summary:
            parts.append(summary)
        return " · ".join(parts)

    def _live_text(self) -> str:
        return tail_markdown(neutralize_mentions(self.latest.strip()), self.LIVE_TEXT_CHARS)

    def _snapshot(self, paused: bool = False) -> tuple[tuple, str]:
        """(content signature without the clock, rendered Markdown) taken atomically."""
        with self.lock:
            signature = self._signature()
            blocks = [self._header()]
            if paused:
                blocks.append(PAUSED_NOTE)
            if self.state_line:
                blocks.append(f"> {escape_markdown(self.state_line)}")
            if self.steps:
                blocks.append(self._steps_block())
            if self.latest.strip():
                blocks.append(self._live_text())
        return signature, "\n\n".join(blocks)

    def _status_card(self) -> dict[str, Any]:
        """The live status card; caller holds the lock."""
        cards = _cards()
        blocks = []
        if self.state_line:
            blocks.append(f"> {cards.escape_card_text(self.state_line)}")
        if self.steps:
            blocks.append(self._steps_block())
        if self.latest.strip():
            blocks.append(cards.card_markdown(self._live_text()))
        stop_value = None if self.stopping else self.stop_action
        return cards.status_card("⏳ 运行中", self._subtitle(), "\n\n".join(blocks), stop_value=stop_value)

    def _final_status_card(self, outcome: str, summary: str, answer: str) -> dict[str, Any]:
        """The status card of a finished run: outcome, totals and the whole process folded; caller holds the lock."""
        cards = _cards()
        return self._fit_process(
            answer,
            lambda process, title: cards.status_card(
                OUTCOMES[outcome], self._subtitle(summary), "", outcome=outcome, process=process, process_title=title
            ),
        )

    def _answer_card(
        self,
        body: str,
        outcome: str,
        summary: str,
        mention_id: str,
        retry_action: dict[str, Any] | None,
        resume: str = "",
    ) -> dict[str, Any]:
        """The status card turned into the result, with the folded process; caller holds the lock."""
        cards = _cards()
        return self._fit_process(
            body,
            lambda process, title: cards.answer_card(
                outcome,
                body,
                subtitle=self._subtitle(summary),
                mention_id=mention_id,
                process=process,
                process_title=title,
                retry_value=retry_action,
                empty=EMPTY_ANSWER if outcome == "done" else "",
                resume=resume,
            ),
        )

    def _fit_process(self, answer: str, build: Callable[[str, str], dict[str, Any]]) -> dict[str, Any]:
        """build(process Markdown, panel title), dropping the oldest entries until the card fits.

        The last narration is left out when it is the answer itself (shown on its own).
        """
        cards = _cards()
        entries = list(self.timeline)
        if entries and entries[-1][0] == "text" and _same_text(entries[-1][1], answer):
            entries.pop()
        dropped = self.timeline_dropped
        title = f"完整过程 · {self.step_count} 步" if self.step_count else "完整过程"
        while True:
            card = build(self._process_markdown(entries, dropped), title)
            if not entries or len(cards.card_json(card).encode("utf-8")) <= self.CARD_MAX_BYTES:
                return card
            cut = max(1, len(entries) // 4)
            entries, dropped = entries[cut:], dropped + cut

    def _process_markdown(self, entries: Sequence[tuple[str, str]], dropped: int) -> str:
        """Card Markdown of the process: narration paragraphs, each burst of steps as a list."""
        cards = _cards()
        blocks = [f"…（更早的 {dropped} 条未保留）"] if dropped and entries else []
        steps: list[str] = []
        for kind, value in entries:
            if kind == "step":
                steps.append(f"- {code_span(neutralize_mentions(value))}")
                continue
            if steps:
                blocks.append("\n".join(steps))
                steps = []
            text = value if len(value) <= self.PROCESS_TEXT_CHARS else value[: self.PROCESS_TEXT_CHARS].rstrip() + "…"
            blocks.append(cards.card_markdown(close_open_fence(text)))
        if steps:
            blocks.append("\n".join(steps))
        return "\n\n".join(blocks)

    def _card_snapshot(self) -> tuple[tuple, dict[str, Any]]:
        with self.lock:
            return self._signature(), self._status_card()

    def _render(self) -> str:
        return self._snapshot()[1]

    # -- worker

    def _gap(self) -> float:
        # The worker also polls only every `interval` seconds, which bounds the edit rate from below.
        gaps = self.CARD_EDIT_GAPS if self.card else self.EDIT_GAPS
        return gaps[min(self.edits, len(gaps) - 1)] * self.backoff

    def _tick(self) -> bool:
        """Edit the status message if an edit is due; return True when one was sent."""
        if not self.live:
            return False
        since = self.clock() - self.last_edit
        with self.lock:
            changed = self._signature() != self.sent_signature
        gap = self._gap()
        if since < (gap if changed else max(self.ELAPSED_REFRESH_SECONDS, 2 * gap)):
            return False
        last = not self.card and self.edits + 1 >= self.LIVE_EDITS
        content: str | dict[str, Any]
        if self.card:
            signature, content = self._card_snapshot()
        else:
            signature, content = self._snapshot(paused=last)
        self.last_edit = self.clock()
        try:
            self._apply(content)
        except Exception as exc:
            code = getattr(exc, "code", None) or _error_code(str(exc))
            if code in (CARD_REFUSED_CODES if self.card else EDIT_REFUSED_CODES):
                self.live = self.editable = False
            else:  # rate limit or transient failure: back off; a failed edit does not use the budget
                self.backoff = min(self.backoff * 2, 16.0)
            LOGGER.warning("progress edit failed for %s: %s", self.source_id, exc)
            return False
        self.edits += 1
        self.backoff = max(1.0, self.backoff / 2)
        self.sent, self.sent_signature = content, signature
        if last:
            self.live = False
        return True

    def _apply(self, content: str | dict[str, Any]) -> None:
        if isinstance(content, dict):
            self.lark.update_card(self.message_id, content)  # type: ignore[attr-defined]
        else:
            self.lark.edit(self.message_id, content)

    def _work(self) -> None:
        while not self.stop.wait(self.interval):
            try:
                self._tick()
            except Exception:
                LOGGER.exception("progress worker error for %s", self.source_id)
            if not self.live:
                return

    def finish(
        self,
        text: str,
        *,
        outcome: str = "done",
        summary: str = "",
        mention: str = "",
        retry_action: dict[str, Any] | None = None,
        resume: str = "",
    ) -> None:
        """Deliver the result; `resume` is the terminal command that continues the session, shown below it."""
        if self.finished:
            return
        self.finished = True
        self.stop.set()
        self.worker.join()
        body = neutralize_mentions((text or "").strip())
        offer = retry_action if outcome in {"failed", "stopped"} else None
        if self.card and self._finish_card(body, outcome, summary, mention, offer, resume):
            return
        self._collapse_status(outcome, summary, body)
        if offer is not None:
            if self._send_result_card(body, outcome, mention, offer, resume):
                return
        if resume:
            body = f"{close_open_fence(body or EMPTY_ANSWER)}\n\n本地继续：{code_span(resume)}"
        chunks = split_text(body, MAX_MESSAGE_CHARS - 200) or [EMPTY_ANSWER]
        if mention:
            chunks[0] = _with_mention(mention, chunks[0])
        failures: list[tuple[int, Exception]] = []
        for index, chunk in enumerate(chunks):  # send every chunk even if one fails
            try:
                self.lark.reply(self.source_id, chunk, f"final-{self.source_id}-{index}")
            except Exception as exc:
                LOGGER.warning("final reply %d/%d failed for %s: %s", index + 1, len(chunks), self.source_id, exc)
                failures.append((index, exc))
        if failures:
            first = failures[0][1]
            raise LarkError(
                f"最终回复有 {len(failures)}/{len(chunks)} 段发送失败：{first}",
                getattr(first, "code", None),
            )

    def _finish_card(
        self,
        body: str,
        outcome: str,
        summary: str,
        mention: str,
        retry_action: dict[str, Any] | None,
        resume: str = "",
    ) -> bool:
        """Card mode: the status card keeps the process, the result follows as a new card; False for Markdown.

        Only a new message notifies the requester, so the result is never just an edit of the status card,
        except when nobody needs notifying (the requester pressed ⏹): then the status card becomes the result.
        """
        if len(body) > MAX_MESSAGE_CHARS - 200:
            return False  # long answers stay splittable Markdown below the finished status card
        match = _MENTION_ID.search(mention or "")
        mention_id = match.group(1) if match else ""
        if not mention and self.editable:
            with self.lock:
                card = self._answer_card(body, outcome, summary, mention_id, retry_action, resume)
            try:
                self._apply(card)
            except Exception as exc:  # noqa: BLE001 - a new card below carries the same content
                LOGGER.warning("final card update failed for %s: %s", self.source_id, exc)
            else:
                self.sent = card
                return True
        if self.editable:
            self._collapse_status(outcome, summary, body)
            card = _cards().answer_card(
                outcome,
                body,
                mention_id=mention_id,
                retry_value=retry_action,
                empty=EMPTY_ANSWER if outcome == "done" else "",
                resume=resume,
                header=False,  # the status card right above shows the outcome and totals
            )
        else:  # Feishu refuses edits to the status card: the result card carries outcome and process itself
            with self.lock:
                card = self._answer_card(body, outcome, summary, mention_id, retry_action, resume)
        try:
            self.lark.reply_card(self.source_id, card, f"final-{self.source_id}-0")  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - the Markdown path carries the same text
            LOGGER.warning("answer card failed for %s (%s); sending Markdown instead", self.source_id, exc)
            return False
        return True

    def _collapse_status(self, outcome: str, summary: str, answer: str = "") -> None:
        """Finish the status message: a card keeps the whole process folded, text the latest steps.

        Runs once; `answer` is left out of the process (it follows as its own reply).
        """
        if not self.editable or self.collapsed:
            return
        self.collapsed = True
        final_status: str | dict[str, Any]
        with self.lock:
            if self.card:
                final_status = self._final_status_card(outcome, summary, answer)
            else:
                blocks = [self._header(outcome, summary)]
                if self.steps:
                    blocks.append(self._steps_block())
                final_status = "\n\n".join(blocks)
        try:
            self._apply(final_status)
            self.sent = final_status
        except Exception as exc:
            LOGGER.warning("final status edit failed for %s: %s", self.source_id, exc)

    def _send_result_card(
        self, text: str, outcome: str, mention: str, retry_action: dict[str, Any], resume: str = ""
    ) -> bool:
        """Send a failed/stopped result as one card with a 重试 button; False when Markdown must be used."""
        reply_card = getattr(self.lark, "reply_card", None)
        if not callable(reply_card) or len(text) > MAX_MESSAGE_CHARS - 200:
            return False
        match = _MENTION_ID.search(mention or "")
        card = _cards().result_card(
            outcome,
            text or EMPTY_ANSWER,
            mention_id=match.group(1) if match else "",
            retry_value=retry_action,
            resume=resume,
        )
        try:
            reply_card(self.source_id, card, f"final-{self.source_id}-0")
        except Exception as exc:  # noqa: BLE001 - the Markdown reply below carries the same text
            LOGGER.warning("result card failed for %s (%s); sending Markdown instead", self.source_id, exc)
            return False
        return True


# ---------------------------------------------------------------- Markdown-aware splitting

_FENCE_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class _Fence:
    opener: str  # the opening line, reused to reopen the block in the next chunk
    marker: str  # e.g. "```" or "~~~~"
    indent: str

    @property
    def closer(self) -> str:
        return self.indent + self.marker


def _fence_after(line: str, fence: _Fence | None) -> _Fence | None:
    match = _FENCE_RE.match(line)
    if fence is None:
        if match and not (match.group(2)[0] == "`" and "`" in match.group(3)):
            return _Fence(line.rstrip(), match.group(2), match.group(1))
        return None
    if (
        match
        and match.group(2)[0] == fence.marker[0]
        and len(match.group(2)) >= len(fence.marker)
        and not match.group(3).strip()
    ):
        return None
    return fence


def _fence_states(lines: Sequence[str]) -> list[_Fence | None]:
    """Fence open *before* each line."""
    states: list[_Fence | None] = []
    fence: _Fence | None = None
    for line in lines:
        states.append(fence)
        fence = _fence_after(line, fence)
    return states


def close_open_fence(text: str) -> str:
    """Append a closing fence when `text` ends inside a code block (e.g. streamed partial output)."""
    fence: _Fence | None = None
    for line in text.split("\n"):
        fence = _fence_after(line, fence)
    return f"{text}\n{fence.closer}" if fence else text


def tail_markdown(text: str, limit: int) -> str:
    """The last ~`limit` characters of `text`, cut at a line start, with code fences kept balanced."""
    if len(text) > limit:
        cut = len(text) - limit
        newline = text.find("\n", cut)
        if 0 <= newline < cut + 200 and newline + 1 < len(text):
            cut = newline + 1
        before, tail = text[:cut], text[cut:]
        fence: _Fence | None = None
        for line in before.split("\n")[:-1] if before.endswith("\n") else before.split("\n"):
            fence = _fence_after(line, fence)
        text = "…\n\n" + (fence.opener + "\n" if fence else "") + tail
    return close_open_fence(text)


def _explode(line: str, limit: int, in_code: bool) -> list[str]:
    """Split one over-long line, preferring spaces (outside code)."""
    pieces = []
    while len(line) > limit:
        cut = limit
        if not in_code:
            space = line.rfind(" ", 0, limit)
            if space > limit // 2:
                cut = space
        piece, line = line[:cut], line[cut:]
        if not in_code:
            piece, line = piece.rstrip(), line.lstrip()
        pieces.append(piece)
    pieces.append(line)
    return pieces


def split_text(value: str, max_chars: int) -> list[str]:
    """Split Markdown into chunks of at most `max_chars`, preferring paragraph then line boundaries.

    A chunk that ends inside a fenced code block gets a closing fence, and the next chunk
    reopens it with the same info string, so every chunk renders on its own.
    """
    if not value:
        return []
    if len(value) <= max_chars:
        return [value]
    lines = value.split("\n")
    states = _fence_states(lines)
    after = [*states[1:], _fence_after(lines[-1], states[-1])]
    overhead = max((len(state.opener) + len(state.closer) + 2 for state in states if state), default=0)
    if max_chars - overhead < max(20, max_chars // 2):
        states = after = [None] * len(lines)  # fences too long for this budget: split as plain text
        overhead = 0
    limit = max(1, max_chars - overhead)
    items: list[tuple[str, _Fence | None, _Fence | None]] = []
    for line, before, end in zip(lines, states, after, strict=True):
        pieces = _explode(line, limit, before is not None)
        for index, piece in enumerate(pieces):
            items.append((piece, before, end if index == len(pieces) - 1 else before))

    chunks: list[str] = []
    start = 0
    while start < len(items):
        while start < len(items) and not items[start][0].strip() and items[start][1] is None:
            start += 1  # paragraph gaps at a chunk start
        if start >= len(items):
            break
        opener = items[start][1].opener if items[start][1] else ""
        size = len(opener)
        end = start
        para: tuple[int, int] | None = None  # (end, size) of the last blank-line cut outside code
        line_cut: tuple[int, int] | None = None  # (end, size) of the last line cut outside code
        while end < len(items):
            text, _, state_after = items[end]
            added = len(text) + (1 if end > start or opener else 0)
            closer = len(state_after.closer) + 1 if state_after else 0
            if end > start and size + added + closer > max_chars:
                break
            size += added
            end += 1
            if state_after is None:
                line_cut = (end, size)
                next_blank = end < len(items) and not items[end][0].strip()
                if next_blank or not text.strip():
                    para = (end, size)
        if end < len(items):
            for candidate in (para, line_cut):
                if candidate and candidate[1] >= max_chars // 2:
                    end = candidate[0]
                    break
        body = [text for text, _, _ in items[start:end]]
        closing = items[end - 1][2]
        if closing is None:
            while body and not body[-1].strip():
                body.pop()
        chunk = "\n".join(([opener] if opener else []) + body + ([closing.closer] if closing else []))
        if chunk.strip():
            chunks.append(chunk)
        start = end
    return chunks
