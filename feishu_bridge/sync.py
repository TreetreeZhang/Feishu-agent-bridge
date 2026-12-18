"""Local agent session discovery and experimental local-session-to-topic mirroring (Codex, Claude Code).

Never writes session files.

Claude Code transcript facts this module relies on (verified 2026-12 against Claude Code 2.1.333 and the
transcripts under ~/.claude/projects):
- A session is `<claude_projects_dir>/<slug>/<session-id>.jsonl`, slug = the cwd with every character
  outside [A-Za-z0-9] replaced by "-"; slugs longer than 200 characters are cut to 200 plus "-<hash>".
- `claude -p --resume <id>` appends to the same file. Its records carry entrypoint "sdk-cli" (user prompt:
  promptSource/turnOrigin "sdk") and it writes no `turn_duration`; interactive records carry "cli".
- A prompt typed (or queued) by the human is a user record with `origin.kind == "human"`. Injected user
  records (tool results, skills and image notes with isMeta, "[Request interrupted by user…]", compaction
  summaries, slash-command output, task notifications, peer messages) never have that origin. A prompt sent
  while a turn runs is folded into it as an attachment `{"type": "queued_command", "origin": {"kind": "human"}}`.
- Each completed interactive turn ends with `{"type": "system", "subtype": "turn_duration"}`; interrupted or
  failed turns have none. Assistant content blocks are separate records sharing `message.id`.
- `ai-title` / `custom-title` records repeat through the file; `claude agents --json` lists live sessions.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from feishu_bridge.lark import MAX_MESSAGE_CHARS, close_open_fence, escape_markdown, neutralize_mentions, split_text

LOGGER = logging.getLogger(__name__)
MAX_LINE_BYTES = 2 * 1024 * 1024
SYNC_TEXT_LIMIT = 12000
ORIGIN_MARKER = "[feishu-bridge-origin:"
AGENT_LABELS = {"codex": "Codex", "claude": "Claude"}
POLL_RECORDS = {"codex": 128, "claude": 1000}  # records per poll; Claude writes many small records


@dataclass
class TurnState:
    """Codex rollout turn tracking."""

    active: bool = False
    user: str = ""
    turn_id: str = ""
    bridge_origin: bool = False
    agent: str = "codex"

    @property
    def busy(self) -> bool:
        return self.active

    def consume(self, record: dict) -> tuple[str, str] | None:
        if record.get("type") != "event_msg":
            return None
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return None
        kind = payload.get("type")
        if kind == "task_started":
            self.active = True
            self.turn_id = str(payload.get("turn_id") or "")
            self.user = ""
            self.bridge_origin = False
        elif kind == "user_message" and self.active:
            self.user = str(payload.get("message") or "")
            self.bridge_origin = self.user.startswith(ORIGIN_MARKER)
        elif kind == "item_completed" and self.active:
            item = payload.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "UserMessage":
                content = item.get("content") or []
                if isinstance(content, list):
                    self.user = "\n".join(
                        part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)
                    )
                    self.bridge_origin = self.user.startswith(ORIGIN_MARKER)
        elif kind in {"task_complete", "task_aborted"}:
            if self.turn_id and payload.get("turn_id") not in {None, self.turn_id}:
                return None
            result = (self.user, str(payload.get("last_agent_message") or ""))
            was_active = self.active and not self.bridge_origin
            self.active = False
            self.user = ""
            self.turn_id = ""
            self.bridge_origin = False
            if was_active and kind == "task_complete":
                return result
        return None


# ------------------------------------------------------------------ Claude transcript records

# Non-human user records that start a turn of their own when the session is idle.
_FOREIGN_TURN_ORIGINS = frozenset({"task-notification", "peer"})
_INTERRUPTED = "[Request interrupted by user"
_STATE_TEXT_LIMIT = SYNC_TEXT_LIMIT + 100  # longer text is cut when posted anyway


def _is_sdk(record: dict) -> bool:
    """Written by `claude -p` / the Agent SDK (the bridge's own runs), not an interactive session."""
    return str(record.get("entrypoint") or "").startswith("sdk")


def _origin_kind(record: dict) -> str:
    origin = record.get("origin")
    return str(origin.get("kind") or "") if isinstance(origin, dict) else ""


def _message(record: dict) -> dict:
    message = record.get("message")
    return message if isinstance(message, dict) else {}


def _blocks(content: Any) -> list[dict]:
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _has_tool_result(content: Any) -> bool:
    return any(block.get("type") == "tool_result" for block in _blocks(content))


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        block["text"]
        for block in _blocks(content)
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    )


_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)


def _prompt_text(text: str) -> str:
    """A typed slash command is stored as <command-message>/<command-name>/<command-args> tags."""
    name = _COMMAND_NAME.search(text)
    if name and text.lstrip().startswith(("<command-message>", "<command-name>")):
        args = _COMMAND_ARGS.search(text)
        return f"{name.group(1).strip()} {args.group(1).strip() if args else ''}".strip()
    return text.strip()


def _is_human_prompt(record: dict) -> bool:
    if record.get("type") != "user" or _is_sdk(record) or record.get("isMeta") or record.get("isSidechain"):
        return False
    if record.get("isCompactSummary") or _origin_kind(record) != "human":
        return False
    content = _message(record).get("content")
    return not _has_tool_result(content) and bool(_content_text(content).strip())


def _cap(text: str) -> str:
    return text[:_STATE_TEXT_LIMIT]


@dataclass
class ClaudeTurnState:
    """Claude Code transcript turn tracking: a human prompt opens a turn, `turn_duration` completes it.

    `interrupted` marks an open turn after "[Request interrupted by user]": usually it is over, but the marker
    also follows a queued prompt that interrupted the previous turn, so later assistant output clears it.
    """

    active: bool = False
    user: str = ""
    reply: str = ""
    reply_id: str = ""
    bridge_origin: bool = False
    interrupted: bool = False
    agent: str = "claude"

    @property
    def busy(self) -> bool:
        return self.active and not self.interrupted

    def _reset(self) -> None:
        self.active = False
        self.user = ""
        self.reply = ""
        self.reply_id = ""
        self.bridge_origin = False
        self.interrupted = False

    def consume(self, record: dict) -> tuple[str, str] | None:
        if record.get("isSidechain"):
            return None
        kind = record.get("type")
        if kind == "user":
            self._user(record)
        elif kind == "attachment":
            self._attachment(record)
        elif kind == "assistant":
            self._assistant(record)
        elif kind == "system" and record.get("subtype") == "turn_duration" and self.active:
            result = (self.user, self.reply)
            emit = not self.bridge_origin and any(result)
            self._reset()
            return result if emit else None
        return None

    def _user(self, record: dict) -> None:
        content = _message(record).get("content")
        if record.get("isMeta") or _has_tool_result(content):
            return
        text = _content_text(content)
        if _is_sdk(record):
            # A `claude -p` turn (the bridge's own run): never mirrored, and it ends any open local turn.
            if text.strip():
                self._reset()
            return
        if _is_human_prompt(record):
            # A new prompt before turn_duration means the open turn was interrupted or failed: drop it.
            self._reset()
            self.active = True
            self.user = _cap(_prompt_text(text))
            self.bridge_origin = text.startswith(ORIGIN_MARKER)
        elif _origin_kind(record) in _FOREIGN_TURN_ORIGINS:
            self._reset()
        elif self.active and text.startswith(_INTERRUPTED):
            self.interrupted = True

    def _attachment(self, record: dict) -> None:
        attachment = record.get("attachment")
        if not self.active or _is_sdk(record) or not isinstance(attachment, dict):
            return
        if attachment.get("type") != "queued_command" or attachment.get("commandMode", "prompt") != "prompt":
            return
        origin = attachment.get("origin")
        if not isinstance(origin, dict) or origin.get("kind") != "human":
            return
        text = _prompt_text(_content_text(attachment.get("prompt")))
        if text:
            self.user = _cap(f"{self.user}\n\n{text}" if self.user else text)

    def _assistant(self, record: dict) -> None:
        if not self.active or _is_sdk(record):
            return
        self.interrupted = False
        message = _message(record)
        text = "\n\n".join(
            block["text"].strip()
            for block in _blocks(message.get("content"))
            if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip()
        )
        if not text:
            return
        message_id = str(message.get("id") or record.get("uuid") or "")
        if message_id and message_id == self.reply_id:
            self.reply = _cap(f"{self.reply}\n\n{text}")
        else:
            self.reply = _cap(text)
            self.reply_id = message_id


STATE_TYPES: dict[str, type] = {"codex": TurnState, "claude": ClaudeTurnState}


def load_state(agent: str, raw: str) -> TurnState | ClaudeTurnState:
    """Restore a sync_links state; rows from before the agent tag are Codex."""
    data = json.loads(raw or "{}")
    if not isinstance(data, dict) or agent not in STATE_TYPES or data.get("agent", "codex") != agent:
        raise ValueError("同步状态与会话类型不符；请 `/sync off` 后重新 `/sync on`")
    cls = STATE_TYPES[agent]
    names = {item.name for item in fields(cls)}
    return cls(**{key: value for key, value in data.items() if key in names})


# ------------------------------------------------------------------ JSONL reading


def read_record(stream: Any, *, skip_oversize: bool = False) -> tuple[int, dict] | None:
    """Only commit complete bounded JSON lines, leaving partial writes for the next poll.

    An oversize line raises, or with `skip_oversize` is consumed and returned as an empty record once its
    newline has been written.
    """
    start = stream.tell()
    line = stream.readline(MAX_LINE_BYTES + 1)
    if not line:
        return None
    if len(line) > MAX_LINE_BYTES:
        if not skip_oversize:
            raise ValueError("rollout line exceeds sync size limit")
        while not line.endswith(b"\n"):
            line = stream.readline(MAX_LINE_BYTES + 1)
            if not line:
                stream.seek(start)
                return None
        LOGGER.warning("skipped a transcript line over %d bytes", MAX_LINE_BYTES)
        return stream.tell(), {}
    if not line.endswith(b"\n"):
        stream.seek(start)
        return None
    try:
        record = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        record = {}
    return stream.tell(), record if isinstance(record, dict) else {}


def _skip_partial_line(stream: Any) -> bool:
    """Move past the rest of the current line; False when it has no newline yet."""
    while True:
        chunk = stream.readline(MAX_LINE_BYTES)
        if not chunk:
            return False
        if chunk.endswith(b"\n"):
            return True


def canonical_uuid(value: str) -> str:
    try:
        canonical = str(uuid.UUID(value))
    except ValueError:
        canonical = ""
    if canonical != value:
        raise ValueError("会话 ID 必须是标准 UUID（小写、带连字符）")
    return value


# ------------------------------------------------------------------ Claude session discovery

CLAUDE_SCAN_LINES = 2000
SLUG_LIMIT = 200
ENDS_BYTES = 256 * 1024  # head/tail read for /sessions
SNAPSHOT_TAIL_BYTES = 8 * 1024 * 1024  # tail scanned for the open turn when linking a session
HISTORY_TURNS = 10  # completed local turns /follow posts before mirroring new ones
HISTORY_TAIL_BYTES = 32 * 1024 * 1024  # tail /follow scans for them
TITLE_CHARS = 40


def claude_session_files(root: Path, session_id: str) -> list[Path]:
    """Transcripts named <session_id>.jsonl under any Claude project directory."""
    canonical_uuid(session_id)
    root = root.expanduser().resolve()
    if not root.is_dir():
        return []
    return sorted(path for path in root.glob(f"*/{session_id}.jsonl") if path.resolve().is_relative_to(root))


def _claude_cwds(path: Path) -> set[str]:
    cwds: set[str] = set()
    with path.open("r", encoding="utf-8", errors="replace") as stream:
        for index, line in enumerate(stream):
            if index >= CLAUDE_SCAN_LINES:
                break
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("cwd"), str) and record["cwd"]:
                cwds.add(record["cwd"])
    return cwds


def find_claude_session(root: Path, session_id: str, folder: Path) -> Path:
    """Locate a local Claude Code session whose records ran in `folder` (required for --resume to find it)."""
    matches = claude_session_files(root, session_id)
    if not matches:
        raise ValueError(f"本机没有找到 Claude 会话 {session_id}")
    target = folder.resolve()
    for path in matches:
        if any(Path(cwd).resolve() == target for cwd in _claude_cwds(path)):
            return path
    raise ValueError("该 Claude 会话的工作目录与本群绑定目录不一致")


def claude_project_dirs(root: Path, folder: Path) -> list[Path]:
    """Claude Code's project directories for `folder` (long slugs end in a hash suffix)."""
    root = root.expanduser().resolve()
    if not root.is_dir():
        return []
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(folder))
    candidates = [root / slug]
    if len(slug) > SLUG_LIMIT:
        candidates.extend(path for path in sorted(root.glob(f"{slug[:SLUG_LIMIT]}-*")) if path not in candidates)
    return [path for path in candidates if path.is_dir() and path.resolve().is_relative_to(root)]


def _records(data: bytes, *, partial_start: bool) -> list[dict]:
    """JSON records in a byte window; lines cut by the window edges are dropped."""
    lines = data.split(b"\n")
    lines = lines[1:] if partial_start else lines
    lines = lines[:-1]  # unterminated (or empty) last piece
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


@dataclass
class TranscriptSummary:
    cwds: set[str] = field(default_factory=set)
    interactive: bool = False
    title: str = ""


def _short(text: str, limit: int = TITLE_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def summarize_transcript(path: Path) -> TranscriptSummary:
    """cwd, interactive use and a title from the first and last ENDS_BYTES of a transcript (never all of it)."""
    with path.open("rb") as stream:
        head = stream.read(ENDS_BYTES)
        size = stream.seek(0, 2)
        tail = b""
        if size > len(head):
            stream.seek(max(len(head), size - ENDS_BYTES))
            tail = stream.read(ENDS_BYTES)
    head_records = _records(head, partial_start=False)
    tail_records = _records(tail, partial_start=True) if tail else []
    summary = TranscriptSummary()
    first_prompt = ""
    titles: dict[str, str] = {}
    for record in head_records + tail_records:
        if isinstance(record.get("cwd"), str) and record["cwd"]:
            summary.cwds.add(record["cwd"])
        if record.get("entrypoint") and not _is_sdk(record):
            summary.interactive = True
        if record.get("type") == "custom-title" and isinstance(record.get("customTitle"), str):
            titles["custom"] = record["customTitle"]
        elif record.get("type") == "ai-title" and isinstance(record.get("aiTitle"), str):
            titles["ai"] = record["aiTitle"]
        elif not first_prompt and _is_human_prompt(record):
            first_prompt = _prompt_text(_content_text(_message(record).get("content")))
    summary.title = _short(titles.get("custom") or titles.get("ai") or first_prompt)
    return summary


@dataclass(frozen=True)
class LocalSession:
    session_id: str
    path: Path
    title: str
    mtime: float


def list_claude_sessions(root: Path, folder: Path, limit: int = 10, max_files: int = 100) -> list[LocalSession]:
    """Recent interactive Claude Code sessions that ran in `folder`, newest first.

    Sessions with only `claude -p` records (the bridge's own runs) are skipped.
    """
    files: list[tuple[float, Path]] = []
    for directory in claude_project_dirs(root, folder):
        for path in directory.glob("*.jsonl"):
            try:
                canonical_uuid(path.stem)
                files.append((path.stat().st_mtime, path))
            except (ValueError, OSError):
                continue
    files.sort(reverse=True)
    target = folder.resolve()
    found: list[LocalSession] = []
    for mtime, path in files[:max_files]:
        try:
            summary = summarize_transcript(path)
        except OSError:
            continue
        if summary.interactive and any(Path(cwd).resolve() == target for cwd in summary.cwds):
            found.append(LocalSession(path.stem, path, summary.title, mtime))
            if len(found) >= limit:
                break
    return found


IDLE_STATES = frozenset({"idle", "done", "completed", "finished", "stopped", "failed", "error", "cancelled", "exited"})


def claude_live_sessions(cli: str, timeout: float = 10) -> dict[str, dict] | None:
    """Live Claude Code sessions by session id from `claude agents --json`; None when unknown."""
    try:
        completed = subprocess.run(
            [cli, "agents", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        data = json.loads(completed.stdout) if completed.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        LOGGER.debug("claude agents --json failed", exc_info=True)
        return None
    if not isinstance(data, list):
        return None
    return {str(item["sessionId"]): item for item in data if isinstance(item, dict) and item.get("sessionId")}


def live_busy(entry: dict) -> bool:
    """A live session is mid-turn: interactive status "busy", or a background state that is not finished."""
    if entry.get("kind") == "interactive":
        return str(entry.get("status") or "").lower() == "busy"
    return str(entry.get("state") or entry.get("status") or "").lower() not in IDLE_STATES


class ClaudeTranscripts:
    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()

    def find(self, session_id: str, folder: Path) -> Path:
        return find_claude_session(self.root, session_id, folder)

    def validate(self, path: Path, session_id: str) -> Path:
        """Cheap per-poll check; the cwd was verified when the link was created."""
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root) or resolved.name != f"{session_id}.jsonl":
            raise ValueError("会话文件不在 `claude_projects_dir` 目录内")
        return resolved

    @staticmethod
    def advance(path: Path, offset: int, state: ClaudeTurnState) -> tuple[int, ClaudeTurnState]:
        """Consume complete records after `offset` without mirroring them."""
        with path.open("rb") as stream:
            stream.seek(offset)
            while (entry := read_record(stream, skip_oversize=True)) is not None:
                offset = entry[0]
                state.consume(entry[1])
        return offset, state

    @staticmethod
    def snapshot(path: Path) -> tuple[int, ClaudeTurnState]:
        """EOF offset and the open/closed turn state from a scan of the file's tail (history is skipped)."""
        state = ClaudeTurnState()
        with path.open("rb") as stream:
            start = max(0, stream.seek(0, 2) - SNAPSHOT_TAIL_BYTES)
            stream.seek(start)
            if start and not _skip_partial_line(stream):
                return start, state  # the window holds one unfinished line; it is read once complete
            offset = stream.tell()
            while (entry := read_record(stream, skip_oversize=True)) is not None:
                offset = entry[0]
                state.consume(entry[1])
        return offset, state

    @staticmethod
    def recent(path: Path, turns: int = HISTORY_TURNS) -> tuple[int, ClaudeTurnState, int, bool]:
        """Where mirroring starts so the last `turns` completed local turns are posted first.

        Returns (offset, state, count, more): `count` turns follow from `offset`, `more` says earlier ones were left
        out. Only the file's tail is scanned; with no completed turn there this is the snapshot (EOF, open turn).
        """
        ends: list[int] = []  # offsets right after each completed local turn
        state = ClaudeTurnState()
        with path.open("rb") as stream:
            start = max(0, stream.seek(0, 2) - HISTORY_TAIL_BYTES)
            stream.seek(start)
            if start and not _skip_partial_line(stream):
                return start, state, 0, False
            first = offset = stream.tell()
            while (entry := read_record(stream, skip_oversize=True)) is not None:
                offset = entry[0]
                if state.consume(entry[1]):
                    ends.append(offset)
        if not ends:
            return offset, state, 0, False
        # A completed turn resets the state, so a fresh one matches it at every turn boundary.
        if len(ends) > turns:
            return ends[-turns - 1], ClaudeTurnState(), turns, True
        return first, ClaudeTurnState(), len(ends), first > 0


class CodexRollouts:
    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()

    def validate(self, path: Path, thread_id: str, folder: Path) -> Path:
        path = path.resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("会话文件不在 `codex_sessions_dir` 目录内")
        with path.open("rb") as stream:
            first = read_record(stream)
        record = first[1] if first else {}
        meta = record.get("payload") or {}
        if record.get("type") != "session_meta" or not isinstance(meta, dict):
            raise ValueError("Codex 会话元数据无效")
        if str(meta.get("id") or meta.get("session_id")) != thread_id:
            raise ValueError("会话 ID 与 Codex 会话文件不符")
        if Path(str(meta.get("cwd") or "")).resolve() != folder.resolve():
            raise ValueError("该 Codex 会话的工作目录与本群绑定目录不一致")
        return path

    def find(self, thread_id: str, folder: Path) -> Path:
        canonical_uuid(thread_id)
        matches = list(self.root.rglob(f"*{thread_id}.jsonl"))
        if len(matches) != 1:
            raise ValueError(f"本机没有找到唯一的 Codex 会话 {thread_id}")
        return self.validate(matches[0], thread_id, folder)

    def snapshot(self, path: Path) -> tuple[int, TurnState]:
        state = TurnState()
        with path.open("rb") as stream:
            while (entry := read_record(stream)) is not None:
                state.consume(entry[1])
            return stream.tell(), state


# ------------------------------------------------------------------ mirroring


SYNC_GIVE_UP_AFTER = 3  # failures in a row of a link that cannot heal by itself before it is switched off
SYNC_MAX_BACKOFF_SECONDS = 300.0
SYNC_OFF_NOTICE = "⚠️ {reason}，已关闭本地→话题同步。{hint}"


class SessionMirror:
    """Mirrors local sessions into their topics, polling every `sync_poll_seconds`.

    A failing link backs off (up to SYNC_MAX_BACKOFF_SECONDS) and is logged now and then, not on every poll.
    A failure that cannot heal by itself (the session file is gone and not found elsewhere, or no longer passes
    validation) switches the link off after SYNC_GIVE_UP_AFTER tries, with one notice in the topic.
    """

    def __init__(self, bridge: Any) -> None:
        self.bridge = bridge
        self.rollouts = CodexRollouts(bridge.config.codex_sessions_dir)
        self.transcripts = ClaudeTranscripts(bridge.config.claude_projects_dir)
        self.stop_event = threading.Event()
        self.worker = threading.Thread(target=self._work, name="session-mirror", daemon=True)
        self.clock: Callable[[], float] = time.monotonic
        self.failures: dict[str, int] = {}  # session key -> failures in a row
        self.retry_at: dict[str, float] = {}  # session key -> clock() before which the link is not polled

    def start(self) -> None:
        self.worker.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.worker.join()

    def _work(self) -> None:
        while not self.stop_event.wait(self.bridge.config.sync_poll_seconds):
            self.poll_all()

    def poll_all(self) -> None:
        """One pass over the enabled links, each under its topic lock (skipped while the topic is busy)."""
        for link in self.bridge.store.list_sync_links():
            if self.stop_event.is_set():
                return
            key = link["session_key"]
            if self.clock() < self.retry_at.get(key, 0.0):
                continue
            try:
                with self.bridge._session_lock(key, blocking=False) as acquired:
                    if not acquired:
                        continue
                    # A queued /sync off or rebind may have changed the link.
                    current = self.bridge.store.get_sync_link(key)
                    if not current or not current["enabled"]:
                        continue
                    try:
                        self.poll(current)
                    except Exception as exc:  # noqa: BLE001 - one link must not stop the others
                        self._failed(key, exc)
                    else:
                        self.failures.pop(key, None)
                        self.retry_at.pop(key, None)
            except Exception:  # noqa: BLE001 - the lock or the store itself
                LOGGER.exception("session sync failed for topic %s", key)

    def _failed(self, key: str, exc: Exception) -> None:
        """Back off; switch the link off once a lasting failure (missing file, invalid link) repeats."""
        count = self.failures.get(key, 0) + 1
        self.failures[key] = count
        lasting = isinstance(exc, (FileNotFoundError, ValueError))
        if lasting and count >= SYNC_GIVE_UP_AFTER:
            self.failures.pop(key, None)
            self.retry_at.pop(key, None)
            if not (isinstance(exc, FileNotFoundError) and self._relocate(key)):
                self._switch_off(key, exc)
            return
        delay = min(self.bridge.config.sync_poll_seconds * 2**count, SYNC_MAX_BACKOFF_SECONDS)
        self.retry_at[key] = self.clock() + delay
        if count == 1:
            LOGGER.warning("session sync failed for topic %s; retrying in %.0fs", key, delay, exc_info=True)
        elif count & (count - 1) == 0:  # 2, 4, 8, ... times: a line now and then while it keeps failing
            LOGGER.warning("session sync for topic %s still failing (%d times): %s", key, count, exc)

    def _relocate(self, key: str) -> bool:
        """The session file is missing: follow it if the session is found elsewhere (from its end, no replay)."""
        session = self.bridge.store.get_session(key)
        binding = self.bridge.binding_for(session.chat_id) if session else None
        link = self.bridge.store.get_sync_link(key)
        if session is None or binding is None or link is None:
            return False
        try:
            path = self.find(session, binding.path)
            if path == Path(link["rollout_path"]).resolve():
                return True  # it is back
            offset, state = self.link_target(session, path)
        except (OSError, ValueError):
            return False
        self.bridge.store.save_sync_link(key, path, offset, state)
        LOGGER.info("session sync for topic %s now follows %s", key, path)
        return True

    def _switch_off(self, key: str, exc: Exception) -> None:
        self.bridge.store.disable_sync(key)
        LOGGER.warning("session sync for topic %s switched off: %s", key, exc)
        if isinstance(exc, FileNotFoundError):
            reason = "本地会话文件找不到了（可能被删除或移走）"
            hint = "如果会话已被删除，这个话题也无法再接着聊，请新开话题；文件恢复后可 @我 `/sync on`。"
        else:
            reason = f"本地会话同步出错：{escape_markdown(str(exc))}"
            hint = "处理好后可 @我 `/sync on` 重新开启。"
        root_id = key.split(":", 1)[1] if ":" in key else ""
        digest = hashlib.sha256(f"{key}:{exc}".encode()).hexdigest()[:24]
        try:
            self.bridge.lark.reply(root_id, SYNC_OFF_NOTICE.format(reason=reason, hint=hint), f"sync-off-{digest}")
        except Exception:  # noqa: BLE001 - the link is off either way
            LOGGER.warning("could not tell topic %s that its sync is off", key, exc_info=True)

    # ------------------------------------------------------------- link plumbing

    def link_target(self, session: Any, path: Path) -> tuple[int, TurnState | ClaudeTurnState]:
        """Start-of-link offset and state: EOF, so history is never imported."""
        if session.agent == "codex":
            return self.rollouts.snapshot(path)
        return self.transcripts.snapshot(path)

    def find(self, session: Any, folder: Path) -> Path:
        if session.agent == "codex":
            return self.rollouts.find(session.thread_id, folder)
        if session.agent == "claude":
            return self.transcripts.find(session.thread_id, folder)
        raise ValueError("同步仅支持 Claude 和 Codex 会话")

    def _validated(self, link: dict) -> tuple[Any, Path]:
        session = self.bridge.store.get_session(link["session_key"])
        binding = self.bridge.binding_for(session.chat_id) if session else None
        if not session or not binding or session.agent not in STATE_TYPES:
            raise ValueError("同步目标已不是绑定的 Claude 或 Codex 会话")
        if session.agent == "codex":
            path = self.rollouts.validate(Path(link["rollout_path"]), session.thread_id, binding.path)
        else:
            path = self.transcripts.validate(Path(link["rollout_path"]), session.thread_id)
        return session, path

    def poll(self, link: dict) -> bool:
        """Mirror newly completed local turns; True once the cursor reached the end of the file."""
        session, path = self._validated(link)
        offset = link["offset"]
        if path.stat().st_size < offset:
            name = "Codex" if session.agent == "codex" else "Claude"
            raise ValueError(f"{name} 会话文件被截断；请 `/sync off` 后重新 `/sync on`")
        state = load_state(session.agent, link["state"])
        checkpoint = offset
        caught_up = False
        with path.open("rb") as stream:
            stream.seek(offset)
            for _ in range(POLL_RECORDS[session.agent]):
                if self.stop_event.is_set():
                    break
                entry = read_record(stream, skip_oversize=session.agent == "claude")
                if entry is None:
                    caught_up = True
                    break
                offset, record = entry
                completed = state.consume(record)
                if completed:
                    self._post(session, completed, offset)
                    # Checkpoint only after all replies succeed. Retry uses the same idempotency keys.
                    self.bridge.store.checkpoint_sync(session.key, offset, state)
                    checkpoint = offset
        if offset != checkpoint:
            self.bridge.store.checkpoint_sync(session.key, offset, state)
        return caught_up

    def _post(self, session: Any, completed: tuple[str, str], offset: int) -> None:
        user, assistant = completed
        label = AGENT_LABELS.get(session.agent, session.agent)
        parts = (("本地用户", user.strip()), (label, assistant.strip()))
        text = neutralize_mentions("\n\n".join(f"**{name}**\n\n{value}" for name, value in parts if value))
        if not text:
            return
        if len(text) > SYNC_TEXT_LIMIT:
            text = close_open_fence(text[:SYNC_TEXT_LIMIT]) + "\n\n…（同步内容已截断）"
        digest = hashlib.sha256(f"{session.key}:{session.thread_id}:{offset}".encode()).hexdigest()[:32]
        for index, chunk in enumerate(split_text(text, MAX_MESSAGE_CHARS)):
            self.bridge.lark.reply(session.root_id, chunk, f"sync-{digest}-{index}")

    # ------------------------------------------------------- topic -> local session

    def local_busy(self, link: dict, live: Callable[[], dict[str, dict] | None]) -> bool:
        """Mirror pending local turns, then report whether the local session is mid-turn."""
        session, path = self._validated(link)
        if session.agent == "codex":
            self.poll(link)
            _, codex_state = self.rollouts.snapshot(path)
            return codex_state.busy
        for _ in range(64):  # catch up first, so a bridge run never skips unmirrored local turns
            link = self.bridge.store.get_sync_link(session.key) or link
            if self.poll(link):
                break
        sessions = live()
        if sessions is not None:
            entry = sessions.get(session.thread_id)
            return entry is not None and live_busy(entry)
        link = self.bridge.store.get_sync_link(session.key) or link
        _, state = self.transcripts.advance(path, link["offset"], load_state("claude", link["state"]))
        return state.busy

    def skip_to_end(self, key: str) -> None:
        """Move the cursor past turns the bridge itself ran; they already have replies in the topic."""
        link = self.bridge.store.get_sync_link(key)
        if not link:
            return
        # The path was validated before the run; the session row may already name a new thread here.
        path = Path(link["rollout_path"])
        agent = json.loads(link["state"] or "{}").get("agent", "codex")
        if agent == "claude":
            offset, state = self.transcripts.advance(path, link["offset"], load_state("claude", link["state"]))
        else:
            offset, state = self.rollouts.snapshot(path)
        self.bridge.store.checkpoint_sync(key, offset, state)
