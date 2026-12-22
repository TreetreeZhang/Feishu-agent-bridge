"""SQLite registry for idempotency, Feishu-topic-to-agent-session mappings and the journal of agent runs."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

# Message statuses that are never processed again when Feishu redelivers the event.
FINAL_STATUSES = ("completed", "stopped")

# A run interrupted by a restart is continued automatically at most this many times,
MAX_RESUMES = 1
# and only when the bridge is back within this many seconds of the interruption.
RESUME_WINDOW_SECONDS = 6 * 3600

# Store.claim_resume reasons for not continuing a run ("" means claimed).
RESUME_GONE = "gone"  # not in the journal (ended, or claimed already)
RESUME_FINISHED = "finished"  # its message completed or failed after all
RESUME_EXPIRED = "expired"  # interrupted longer ago than the window
RESUME_EXHAUSTED = "exhausted"  # already continued MAX_RESUMES times
RESUME_SUPERSEDED = "superseded"  # the topic's pending request is no longer this run's (answered, or a newer one)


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
class WriteRequest:
    """What a member's read-only run asked the owners to allow."""

    sender_id: str
    request: str
    plan: str
    state: str  # "open" | "granted" | "refused"


@dataclass(frozen=True)
class PendingRequest:
    session_key: str
    prompt: str
    sender_id: str


@dataclass(frozen=True)
class GroupJoin:
    """A group the bot was added to (auto_bind): whether it is bound, and the folder it had."""

    chat_id: str
    name: str
    operator_id: str  # who added the bot, or asked for it with an @
    external: bool
    status: str  # pending (owners asked) | ignored | bound | left (the bot was removed)
    cards: tuple[str, ...]  # the owners' 开通/忽略 cards (message ids), updated when it is decided
    folder: str  # the folder it was bound to; kept after it leaves, so binding it again reuses it
    options: dict  # that binding's other folders[] options (allowed_senders, ...), restored with the folder


@dataclass(frozen=True)
class RunRecord:
    """An agent run in the run journal: written when the run starts, deleted when it ends.

    A row that outlives its process is an interrupted run. `interrupted`: the shutdown path recorded it and told
    the topic it would continue. `running` / `resuming`: the process died without a shutdown (power loss, SIGKILL,
    OOM), so nothing was said in the topic.
    """

    run_id: str  # the Feishu message that started the run; its continuation keeps the id
    session_key: str
    chat_id: str
    root_id: str
    sender_id: str
    prompt: str  # the user's request as received (for /retry: the replayed request), not the agent prompt
    thread_id: str  # agent session id, "" until a new session reports one
    state: str  # running | interrupted | resuming
    started_at: float
    updated_at: float  # last heartbeat (renew_message), the interruption, or the resume claim
    resumes: int  # automatic continuations so far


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
                CREATE TABLE IF NOT EXISTS write_requests (
                    run_id TEXT PRIMARY KEY,
                    session_key TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    request TEXT NOT NULL,
                    plan TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_runs (
                    run_id TEXT PRIMARY KEY,
                    session_key TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    root_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    resumes INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS run_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    folder_path TEXT NOT NULL,
                    direct INTEGER NOT NULL DEFAULT 0,
                    sender_id TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    model TEXT NOT NULL,
                    request TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    cost_usd REAL,
                    turns INTEGER,
                    started_at REAL NOT NULL,
                    ended_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS run_stats_ended ON run_stats(ended_at);
                CREATE TABLE IF NOT EXISTS session_costs (
                    agent TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    total_usd REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (agent, thread_id)
                );
                CREATE TABLE IF NOT EXISTS topic_flags (
                    session_key TEXT PRIMARY KEY,
                    message_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    direct INTEGER NOT NULL DEFAULT 0,
                    flagged_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS topic_titles (
                    session_key TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    link TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS dashboard_rows (
                    table_id TEXT NOT NULL,
                    row_key TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    digest TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (table_id, row_key)
                );
                CREATE TABLE IF NOT EXISTS direct_chats (
                    chat_id TEXT PRIMARY KEY,
                    sender_id TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_aliases (
                    alias_key TEXT PRIMARY KEY,
                    session_key TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS group_joins (
                    chat_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    operator_id TEXT NOT NULL DEFAULT '',
                    external INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    cards TEXT NOT NULL DEFAULT '[]',
                    folder TEXT NOT NULL DEFAULT '',
                    options TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL
                );
                """
            )
            self._add_missing_columns("sessions", ("profile", "agent", "model_override"))
            self._add_missing_columns("session_history", ("profile", "agent"))
            if "session_cost_usd" not in self._columns("run_stats"):
                self.db.execute("ALTER TABLE run_stats ADD COLUMN session_cost_usd REAL")
            self._convert_session_totals()

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def _columns(self, table: str) -> set[str]:
        return {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}

    def _add_missing_columns(self, table: str, names: tuple[str, ...]) -> None:
        columns = self._columns(table)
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
        """Extend the processing lease; also the heartbeat that dates a run the process dies in."""
        now = time.time()
        with self.lock, self.db:
            self.db.execute(
                "UPDATE messages SET updated_at = ? WHERE message_id = ? AND status = 'processing'",
                (now, message_id),
            )
            self.db.execute(
                "UPDATE agent_runs SET updated_at = ? WHERE run_id = ? AND state = 'running'", (now, message_id)
            )

    def finish_message(self, message_id: str, status: str, error: str = "") -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE messages SET status = ?, updated_at = ?, error = ? WHERE message_id = ?",
                (status, time.time(), error[:2000], message_id),
            )

    def record_run(self, stats: dict) -> None:
        """One finished agent run for /cost: who, where, which agent and model, outcome, cost and turns."""
        columns = (
            "message_id session_key folder_path direct sender_id profile agent model request outcome "
            "cost_usd session_cost_usd turns started_at ended_at"
        ).split()
        with self.lock, self.db:
            self.db.execute(
                f"INSERT INTO run_stats({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                tuple(stats.get(name) for name in columns),
            )

    def swap_session_cost(self, agent: str, thread_id: str, total: float) -> float | None:
        """Remember what an agent session has cost in total; returns the total remembered before, if any."""
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT total_usd FROM session_costs WHERE agent = ? AND thread_id = ?", (agent, thread_id)
            ).fetchone()
            self.db.execute(
                """
                INSERT INTO session_costs(agent, thread_id, total_usd, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(agent, thread_id) DO UPDATE SET total_usd=excluded.total_usd, updated_at=excluded.updated_at
                """,
                (agent, thread_id, total, time.time()),
            )
        return row["total_usd"] if row is not None else None

    def _convert_session_totals(self) -> None:
        """Turn session totals recorded as a run's cost (rows without session_cost_usd) into the run's own cost.

        Claude's total_cost_usd keeps counting across resumes, so those rows hold the session's running total.
        Such a row is the first of its topic's runs with that agent, or the difference to the one before. A first
        row whose session already existed when the run started also counts earlier, unrecorded runs; its cost
        becomes unknown (NULL). The totals also seed session_costs, so the next run is priced against them.
        """
        old = self.db.execute(
            "SELECT 1 FROM run_stats WHERE cost_usd IS NOT NULL AND session_cost_usd IS NULL LIMIT 1"
        ).fetchone()
        if old is None:
            return
        created = dict(self.db.execute("SELECT session_key, created_at FROM sessions").fetchall())
        rows = self.db.execute(
            """
            SELECT id, session_key, agent, cost_usd, session_cost_usd, started_at, ended_at FROM run_stats
            WHERE cost_usd IS NOT NULL OR session_cost_usd IS NOT NULL ORDER BY started_at, id
            """
        ).fetchall()
        latest: dict[tuple[str, str], tuple[float, float]] = {}  # (topic, agent) -> (total, when)
        for row in rows:
            group = (row["session_key"], row["agent"])
            if row["session_cost_usd"] is not None:  # recorded by this version: already a run's own cost
                latest[group] = (row["session_cost_usd"], row["ended_at"])
                continue
            total = row["cost_usd"]
            before = latest.get(group)
            if before is not None and before[0] <= total:
                cost = total - before[0]
            elif before is None and created.get(row["session_key"], row["started_at"]) < row["started_at"]:
                cost = None
            else:  # a new session (a smaller total than the previous one means the topic started another)
                cost = total
            latest[group] = (total, row["ended_at"])
            self.db.execute(
                "UPDATE run_stats SET cost_usd = ?, session_cost_usd = ? WHERE id = ?", (cost, total, row["id"])
            )
        sessions = "SELECT session_key, agent, codex_thread_id FROM sessions WHERE codex_thread_id != ''"
        for session in self.db.execute(sessions).fetchall():
            seen = latest.get((session["session_key"], session["agent"]))
            if seen is None:
                continue
            self.db.execute(
                """
                INSERT INTO session_costs(agent, thread_id, total_usd, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(agent, thread_id) DO UPDATE SET total_usd=excluded.total_usd, updated_at=excluded.updated_at
                WHERE excluded.updated_at > session_costs.updated_at
                """,
                (session["agent"], session["codex_thread_id"], *seen),
            )

    def runs_since(self, since: float) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM run_stats WHERE ended_at >= ? ORDER BY ended_at", (since,))
            return [dict(row) for row in rows]

    # ------------------------------------------------------------ 标记 (flag_topics)

    def flag_topic(self, key: str, message_id: str, chat_id: str, direct: bool) -> float:
        """The topic is flagged in the lark-cli user's 标记 list, on `message_id` (in a private chat when `direct`).

        Returns when, which identifies this flag for drop_topic_flag.
        """
        now = time.time()
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO topic_flags(session_key, message_id, chat_id, direct, flagged_at) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET message_id=excluded.message_id, chat_id=excluded.chat_id,
                    direct=excluded.direct, flagged_at=excluded.flagged_at
                """,
                (key, message_id, chat_id, int(direct), now),
            )
        return now

    def drop_topic_flag(self, key: str, flagged_at: float) -> None:
        """Forget the topic's flag if it is still the one flagged at `flagged_at` (not a newer one)."""
        with self.lock, self.db:
            self.db.execute("DELETE FROM topic_flags WHERE session_key = ? AND flagged_at = ?", (key, flagged_at))

    def take_topic_flag(self, key: str) -> tuple[str, str, bool] | None:
        """Forget the topic's flag; returns its (message_id, chat_id, direct), or None when it has none."""
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT message_id, chat_id, direct FROM topic_flags WHERE session_key = ?", (key,)
            ).fetchone()
            if row is not None:
                self.db.execute("DELETE FROM topic_flags WHERE session_key = ?", (key,))
        return (row["message_id"], row["chat_id"], bool(row["direct"])) if row is not None else None

    # ------------------------------------------------------------ dashboard (a Base mirror of topics and runs)

    def list_sessions(self) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.db.execute("SELECT * FROM sessions ORDER BY created_at")]

    def topic_titles(self) -> dict[str, tuple[str, str]]:
        """Topic key -> (title, link): the root message's text and app link, looked up once."""
        with self.lock:
            rows = self.db.execute("SELECT session_key, title, link FROM topic_titles").fetchall()
        return {row["session_key"]: (row["title"], row["link"]) for row in rows}

    def save_topic_titles(self, titles: dict[str, tuple[str, str]]) -> None:
        with self.lock, self.db:
            self.db.executemany(
                """
                INSERT INTO topic_titles(session_key, title, link) VALUES (?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET title=excluded.title, link=excluded.link
                """,
                [(key, title, link) for key, (title, link) in titles.items()],
            )

    def dashboard_rows(self, table_id: str) -> dict[str, tuple[str, str]]:
        """Row key -> (record_id, digest of the fields last written) for one Base table."""
        with self.lock:
            rows = self.db.execute(
                "SELECT row_key, record_id, digest FROM dashboard_rows WHERE table_id = ?", (table_id,)
            ).fetchall()
        return {row["row_key"]: (row["record_id"], row["digest"]) for row in rows}

    def save_dashboard_rows(self, table_id: str, rows: list[tuple[str, str, str]]) -> None:
        """Remember (row key, record_id, digest) for rows just written to the table."""
        with self.lock, self.db:
            self.db.executemany(
                """
                INSERT INTO dashboard_rows(table_id, row_key, record_id, digest) VALUES (?, ?, ?, ?)
                ON CONFLICT(table_id, row_key) DO UPDATE SET record_id=excluded.record_id, digest=excluded.digest
                """,
                [(table_id, *row) for row in rows],
            )

    def drop_dashboard_row(self, table_id: str, row_key: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM dashboard_rows WHERE table_id = ? AND row_key = ?", (table_id, row_key))

    def alias_session(self, alias_key: str, session_key: str) -> None:
        """Messages keyed `alias_key` (a thread opened under a reply) belong to the conversation `session_key`."""
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO session_aliases(alias_key, session_key, created_at) VALUES (?, ?, ?)",
                (alias_key, session_key, time.time()),
            )

    def session_alias(self, alias_key: str) -> str | None:
        with self.lock:
            query = "SELECT session_key FROM session_aliases WHERE alias_key = ?"
            row = self.db.execute(query, (alias_key,)).fetchone()
        return str(row[0]) if row is not None else None

    def group_join(self, chat_id: str) -> GroupJoin | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM group_joins WHERE chat_id = ?", (chat_id,)).fetchone()
        if row is None:
            return None
        return GroupJoin(
            chat_id=row["chat_id"],
            name=row["name"],
            operator_id=row["operator_id"],
            external=bool(row["external"]),
            status=row["status"],
            cards=tuple(json.loads(row["cards"] or "[]")),
            folder=row["folder"],
            options=json.loads(row["options"] or "{}"),
        )

    def ask_join(self, chat_id: str, name: str, operator_id: str, external: bool, *, again: bool) -> bool:
        """Note that owners are asked to bind `chat_id`; False when they need not be (asked already, or settled).

        An @ in the group (`again` false) asks only for a group never asked about or that the bot had left;
        the bot being added again (`again` true) asks unless a question is still open.
        """
        with self.lock, self.db:
            row = self.db.execute("SELECT status FROM group_joins WHERE chat_id = ?", (chat_id,)).fetchone()
            if row is not None and (row["status"] == "pending" or (not again and row["status"] != "left")):
                return False
            self.db.execute(
                """
                INSERT INTO group_joins(chat_id, name, operator_id, external, status, cards, updated_at)
                VALUES (?, ?, ?, ?, 'pending', '[]', ?)
                ON CONFLICT(chat_id) DO UPDATE SET name=excluded.name, operator_id=excluded.operator_id,
                    external=excluded.external, status='pending', cards='[]', updated_at=excluded.updated_at
                """,
                (chat_id, name, operator_id, int(external), time.time()),
            )
        return True

    def set_join_cards(self, chat_id: str, cards: list[str]) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE group_joins SET cards = ? WHERE chat_id = ?", (json.dumps(cards), chat_id))

    def settle_join(
        self, chat_id: str, status: str, *, folder: str = "", options: dict | None = None, name: str = ""
    ) -> None:
        """Record a group's state (bound, ignored, left); `folder` (with its `options`) and `name` replace the
        remembered ones when given."""
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO group_joins(chat_id, name, status, folder, options, updated_at) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at,
                    folder=CASE WHEN excluded.folder != '' THEN excluded.folder ELSE group_joins.folder END,
                    options=CASE WHEN excluded.folder != '' THEN excluded.options ELSE group_joins.options END,
                    name=CASE WHEN excluded.name != '' THEN excluded.name ELSE group_joins.name END
                """,
                (chat_id, name, status, folder, json.dumps(options or {}, ensure_ascii=False), time.time()),
            )

    def remember_direct_chat(self, chat_id: str, sender_id: str) -> None:
        """An owner's private chat with the bot, so clicks, resumes and syncs there (no chat type) find it."""
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO direct_chats(chat_id, sender_id, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET sender_id=excluded.sender_id, updated_at=excluded.updated_at
                """,
                (chat_id, sender_id, time.time()),
            )

    def is_direct_chat(self, chat_id: str) -> bool:
        with self.lock:
            row = self.db.execute("SELECT 1 FROM direct_chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row is not None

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

    # ------------------------------------------------------------ members' requests for a writable run

    def add_write_request(self, run_id: str, session_key: str, sender_id: str, request: str, plan: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO write_requests VALUES (?, ?, ?, ?, ?, 'open', ?)",
                (run_id, session_key, sender_id, request, plan, time.time()),
            )

    def settle_write_request(self, run_id: str, session_key: str, state: str, max_age_seconds: float) -> bool:
        """Answer an open request of this topic; False when it was answered before or is too old."""
        with self.lock, self.db:
            changed = self.db.execute(
                "UPDATE write_requests SET state = ? "
                "WHERE run_id = ? AND session_key = ? AND state = 'open' AND created_at >= ?",
                (state, run_id, session_key, time.time() - max_age_seconds),
            ).rowcount
        return changed > 0

    def get_write_request(self, run_id: str) -> WriteRequest | None:
        with self.lock:
            row = self.db.execute(
                "SELECT sender_id, request, plan, state FROM write_requests WHERE run_id = ?", (run_id,)
            ).fetchone()
        return WriteRequest(**row) if row else None

    def reopen_write_request(self, run_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE write_requests SET state = 'open' WHERE run_id = ?", (run_id,))

    # ------------------------------------------------------------ run journal

    def begin_run(
        self,
        run_id: str,
        *,
        session_key: str,
        chat_id: str,
        root_id: str,
        sender_id: str,
        prompt: str,
        thread_id: str = "",
    ) -> None:
        """Journal an agent run as it starts. A continuation re-begins its original run: the request, start time
        and resume count are kept."""
        now = time.time()
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO agent_runs(
                    run_id, session_key, chat_id, root_id, sender_id, prompt, thread_id,
                    state, started_at, updated_at, resumes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, 0)
                ON CONFLICT(run_id) DO UPDATE SET
                    state='running',
                    thread_id=COALESCE(NULLIF(excluded.thread_id, ''), agent_runs.thread_id),
                    updated_at=excluded.updated_at
                """,
                (run_id, session_key, chat_id, root_id, sender_id, prompt, thread_id, now, now),
            )

    def set_run_thread(self, run_id: str, thread_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE agent_runs SET thread_id = ? WHERE run_id = ?", (thread_id, run_id))

    def end_run(self, run_id: str) -> None:
        """The run ended (answered, failed, or stopped by a user): a restart must not continue it."""
        with self.lock, self.db:
            self.db.execute("DELETE FROM agent_runs WHERE run_id = ?", (run_id,))

    def mark_interrupted(self, run_id: str) -> bool:
        """The shutdown path stopped this run. True: a restart continues it (within RESUME_WINDOW_SECONDS);
        False: it was continued before (or is not journaled) and is dropped, so tell the topic to /retry."""
        with self.lock, self.db:
            row = self.db.execute("SELECT resumes FROM agent_runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return False
            if row["resumes"] >= MAX_RESUMES:
                self.db.execute("DELETE FROM agent_runs WHERE run_id = ?", (run_id,))
                return False
            self.db.execute(
                "UPDATE agent_runs SET state = 'interrupted', updated_at = ? WHERE run_id = ?", (time.time(), run_id)
            )
            return True

    def unfinished_runs(self) -> list[RunRecord]:
        """Every journaled run, oldest first. At startup (the instance lock is held) these are all runs of a
        previous process that did not end."""
        with self.lock:
            rows = self.db.execute("SELECT * FROM agent_runs ORDER BY started_at, run_id").fetchall()
        return [self._run_record(row) for row in rows]

    def claim_resume(
        self, run_id: str, *, max_age: float = RESUME_WINDOW_SECONDS, now: float | None = None
    ) -> tuple[RunRecord | None, str]:
        """Atomically decide whether an unfinished run of a previous process is continued now.

        Returns (record, reason). Reason "" means claimed: the record comes back with state `resuming` and the
        resume counted, so neither a crash nor another restart can continue it twice. Any other reason (RESUME_*)
        deletes the run from the journal. Either way its message becomes final if it was still `processing`
        (the process died), so a redelivered event cannot start the request again.
        """
        now = time.time() if now is None else now
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM agent_runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None, RESUME_GONE
            record = self._run_record(row)
            reason = self._resume_blocker(record, now, max_age)
            self.db.execute(
                "UPDATE messages SET status = 'stopped', updated_at = ?, error = ? "
                "WHERE message_id = ? AND status = 'processing'",
                (now, "interrupted: the bridge restarted", run_id),
            )
            if reason:
                self.db.execute("DELETE FROM agent_runs WHERE run_id = ?", (run_id,))
                return record, reason
            self.db.execute(
                "UPDATE agent_runs SET state = 'resuming', resumes = resumes + 1, updated_at = ? WHERE run_id = ?",
                (now, run_id),
            )
            return replace(record, state="resuming", resumes=record.resumes + 1, updated_at=now), ""

    def release_resume(self, run_id: str) -> None:
        """Undo a claim that never started the run (e.g. Feishu unreachable right after boot): the next
        restart may continue it."""
        with self.lock, self.db:
            self.db.execute(
                "UPDATE agent_runs SET state = 'interrupted', resumes = MAX(resumes - 1, 0) "
                "WHERE run_id = ? AND state = 'resuming'",
                (run_id,),
            )

    def _resume_blocker(self, record: RunRecord, now: float, max_age: float) -> str:
        status = self.db.execute("SELECT status FROM messages WHERE message_id = ?", (record.run_id,)).fetchone()
        if status is not None and status["status"] in ("completed", "failed"):
            return RESUME_FINISHED
        if now - record.updated_at > max_age:
            return RESUME_EXPIRED
        if record.resumes >= MAX_RESUMES:
            return RESUME_EXHAUSTED
        pending = self.db.execute(
            "SELECT prompt, sender_id, saved_at FROM pending_requests WHERE session_key = ?", (record.session_key,)
        ).fetchone()
        # The run saved (or replayed) the topic's pending request before it began; anything else means the
        # answer was delivered (cleared) or a newer request replaced it.
        if (
            pending is None
            or pending["prompt"] != record.prompt
            or pending["sender_id"] != record.sender_id
            or pending["saved_at"] > record.started_at
        ):
            return RESUME_SUPERSEDED
        return ""

    @staticmethod
    def _run_record(row: sqlite3.Row) -> RunRecord:
        return RunRecord(
            run_id=row["run_id"],
            session_key=row["session_key"],
            chat_id=row["chat_id"],
            root_id=row["root_id"],
            sender_id=row["sender_id"],
            prompt=row["prompt"],
            thread_id=row["thread_id"],
            state=row["state"],
            started_at=row["started_at"],
            updated_at=row["updated_at"],
            resumes=row["resumes"],
        )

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
