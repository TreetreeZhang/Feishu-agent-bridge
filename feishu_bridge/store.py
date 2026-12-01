"""SQLite registry for idempotency and Feishu-topic-to-agent-session mappings."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

# Message statuses that are never processed again when Feishu redelivers the event.
FINAL_STATUSES = ("completed", "stopped")


@dataclass(frozen=True)
class Session:
    """Topic-to-agent mapping. An empty thread_id means configured (/model, /use) but not started yet."""

    key: str
    folder_path: str
    chat_id: str
    root_id: str
    thread_id: str
    profile: str = ""
    agent: str = ""
    model_override: str = ""


@dataclass(frozen=True)
class PendingRequest:
    session_key: str
    prompt: str
    sender_id: str


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.db:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    received_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    session_key TEXT PRIMARY KEY,
                    folder_path TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    root_id TEXT NOT NULL,
                    codex_thread_id TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT '',
                    agent TEXT NOT NULL DEFAULT '',
                    model_override TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_key TEXT NOT NULL,
                    folder_path TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    root_id TEXT NOT NULL,
                    codex_thread_id TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT '',
                    agent TEXT NOT NULL DEFAULT '',
                    handoff_summary TEXT NOT NULL DEFAULT '',
                    migrated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sync_links (
                    session_key TEXT PRIMARY KEY,
                    rollout_path TEXT NOT NULL,
                    offset INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE UNIQUE INDEX IF NOT EXISTS sync_active_path
                    ON sync_links(rollout_path) WHERE enabled = 1;
                CREATE TABLE IF NOT EXISTS pending_requests (
                    session_key TEXT PRIMARY KEY,
                    prompt TEXT NOT NULL,
                    sender_id TEXT NOT NULL DEFAULT '',
                    saved_at REAL NOT NULL
                );
                """
            )
            self._add_missing_columns("sessions", ("profile", "agent", "model_override"))
            self._add_missing_columns("session_history", ("profile", "agent"))

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def _add_missing_columns(self, table: str, names: tuple[str, ...]) -> None:
        columns = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
        for name in names:
            if name not in columns:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")

    def claim_message(self, message_id: str, lease_seconds: int = 900) -> bool:
        now = time.time()
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT status, updated_at FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row and row["status"] in FINAL_STATUSES:
                return False
            if row and row["status"] == "processing" and now - row["updated_at"] < lease_seconds:
                return False
            self.db.execute(
                """
                INSERT INTO messages(message_id, status, received_at, updated_at)
                VALUES (?, 'processing', ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET status='processing', updated_at=?, error=''
                """,
                (message_id, now, now, now),
            )
            return True

    def renew_message(self, message_id: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE messages SET updated_at = ? WHERE message_id = ? AND status = 'processing'",
                (time.time(), message_id),
            )

    def finish_message(self, message_id: str, status: str, error: str = "") -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE messages SET status = ?, updated_at = ?, error = ? WHERE message_id = ?",
                (status, time.time(), error[:2000], message_id),
            )

    def message_status(self, message_id: str) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT status FROM messages WHERE message_id = ?", (message_id,)).fetchone()
        return row["status"] if row else None

    def get_session(self, key: str) -> Session | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM sessions WHERE session_key = ?", (key,)).fetchone()
        if row is None:
            return None
        return Session(
            key=row["session_key"],
            folder_path=row["folder_path"],
            chat_id=row["chat_id"],
            root_id=row["root_id"],
            thread_id=row["codex_thread_id"],
            profile=row["profile"],
            agent=row["agent"],
            model_override=row["model_override"],
        )

    def save_session(self, session: Session) -> None:
        with self.lock, self.db:
            self._upsert_session(session)

    def _upsert_session(self, session: Session) -> None:
        now = time.time()
        self.db.execute(
            """
            INSERT INTO sessions(
                session_key, folder_path, chat_id, root_id, codex_thread_id,
                profile, agent, model_override, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_key) DO UPDATE SET
                codex_thread_id=excluded.codex_thread_id,
                profile=excluded.profile,
                agent=excluded.agent,
                model_override=excluded.model_override,
                updated_at=excluded.updated_at
            """,
            (
                session.key,
                session.folder_path,
                session.chat_id,
                session.root_id,
                session.thread_id,
                session.profile,
                session.agent,
                session.model_override,
                now,
                now,
            ),
        )

    def save_pending_request(self, session_key: str, prompt: str, sender_id: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO pending_requests(session_key, prompt, sender_id, saved_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    prompt=excluded.prompt, sender_id=excluded.sender_id, saved_at=excluded.saved_at
                """,
                (session_key, prompt, sender_id, time.time()),
            )

    def get_pending_request(self, session_key: str) -> PendingRequest | None:
        with self.lock:
            row = self.db.execute(
                "SELECT session_key, prompt, sender_id FROM pending_requests WHERE session_key = ?",
                (session_key,),
            ).fetchone()
        if row is None:
            return None
        return PendingRequest(row["session_key"], row["prompt"], row["sender_id"])

    def clear_pending_request(self, session_key: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM pending_requests WHERE session_key = ?", (session_key,))

    def record_migration(self, session: Session, handoff_summary: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO session_history(
                    session_key, folder_path, chat_id, root_id, codex_thread_id,
                    profile, agent, handoff_summary, migrated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.key,
                    session.folder_path,
                    session.chat_id,
                    session.root_id,
                    session.thread_id,
                    session.profile,
                    session.agent,
                    handoff_summary[:12000],
                    time.time(),
                ),
            )

    def get_sync_link(self, key: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM sync_links WHERE session_key = ?", (key,)).fetchone()
            return dict(row) if row else None

    def list_sync_links(self) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.db.execute("SELECT * FROM sync_links WHERE enabled = 1")]

    def save_sync_link(self, key: str, path: Path, offset: int, state: object) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO sync_links VALUES (?, ?, ?, ?, 1) ON CONFLICT(session_key) DO UPDATE SET "
                "rollout_path=excluded.rollout_path, offset=excluded.offset, state=excluded.state, enabled=1",
                (key, str(path), offset, json.dumps(asdict(state))),
            )

    def checkpoint_sync(self, key: str, offset: int, state: object) -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE sync_links SET offset = ?, state = ? WHERE session_key = ?",
                (offset, json.dumps(asdict(state)), key),
            )

    def disable_sync(self, key: str) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE sync_links SET enabled = 0 WHERE session_key = ?", (key,))

    def session_owner(self, thread_id: str, agent: str, exclude_key: str) -> str | None:
        if not thread_id:
            return None
        with self.lock:
            row = self.db.execute(
                "SELECT session_key FROM sessions WHERE codex_thread_id = ? "
                "AND (agent = ? OR (agent = '' AND ? = 'codex')) AND session_key != ?",
                (thread_id, agent, agent, exclude_key),
            ).fetchone()
            return row[0] if row else None

    def _check_bindable(self, session: Session) -> None:
        row = self.db.execute("SELECT codex_thread_id FROM sessions WHERE session_key = ?", (session.key,)).fetchone()
        if row and row[0]:
            raise ValueError("当前话题已有会话，请新建话题绑定")
        if self.session_owner(session.thread_id, session.agent, session.key):
            raise ValueError("该会话已绑定其他话题")

    def bind_session(self, session: Session) -> None:
        """Map a topic to an existing local agent session; only a new or not-yet-started topic qualifies."""
        with self.lock, self.db:
            self._check_bindable(session)
            self._upsert_session(session)

    def bind_sync_session(self, session: Session, path: Path, offset: int, state: object) -> None:
        """Create a mapping and watcher checkpoint together, without replacing started topics."""
        with self.lock, self.db:
            self._check_bindable(session)
            self.db.execute(
                "INSERT INTO sync_links VALUES (?, ?, ?, ?, 1) ON CONFLICT(session_key) DO UPDATE SET "
                "rollout_path=excluded.rollout_path, offset=excluded.offset, state=excluded.state, enabled=1",
                (session.key, str(path), offset, json.dumps(asdict(state))),
            )
            self._upsert_session(session)
