"""A Feishu Base (多维表格) mirror of the bridge's topics and runs: one overview across every group.

`feishu-bridge dashboard` creates the Base as the lark-cli user, who owns it, and saves its ids in the config:

- 话题: one row per topic with its status, project, latest request, who asked, agent, last activity, runs, cost, a
  link that opens the topic, and the terminal command that continues its session. Views: a kanban by status and a
  grid grouped by project. 优先级, 备注 and 归档 are the user's own columns; the bridge never writes them.
- 运行记录: one row per finished run (request, outcome, cost, turns, minutes).
- 统计: a dashboard over both.

A running bridge keeps the tables in step (DashboardSync).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from feishu_bridge.config import DashboardTarget
from feishu_bridge.lark import LarkError, Runner, _call
from feishu_bridge.store import Store

LOGGER = logging.getLogger(__name__)

TOPICS_TABLE = "话题"
RUNS_TABLE = "运行记录"
DASHBOARD_NAME = "统计"
STATUS = {"running": "运行中", "done": "已完成", "failed": "失败", "stopped": "已停止"}
IDLE = "空闲"  # no run recorded (topics from before run statistics, or only configured)
OUTCOMES = {"done": "完成", "failed": "失败", "stopped": "已停止"}
DIRECT_PROJECT = "私聊"
TITLE_CHARS = 60
REQUEST_CHARS = 200
BATCH = 200  # records per Base write call (its limit)
LOOKUP_BATCH = 50  # messages per mget
ROW_KEYS = {"topics": "会话", "runs": "编号"}  # the column naming each row's key, to find rows the store lost
LIST_PAGE = 200  # records per +record-list call (its limit with JSON output)
DEBOUNCE_SECONDS = 3.0  # a burst of changes (a run's start, its end) becomes one pass
RESYNC_SECONDS = 600.0  # a pass also runs this often, retrying what failed
PLACEHOLDERS = {
    "file": "📎 文件",
    "image": "🖼 图片",
    "media": "🎬 视频",
    "audio": "🎤 语音",
    "merge_forward": "↪️ 转发的消息",
    "sticker": "表情",
    "interactive": "卡片",
}
THREAD_LINK = "https://applink.feishu.cn/client/thread/open?open_chat_id={chat}&open_thread_id={thread}"
CHAT_LINK = "https://applink.feishu.cn/client/chat/open?openChatId={chat}"

_TIME = {"format": "yyyy-MM-dd HH:mm"}
_COUNT = {"type": "plain", "precision": 0}
_USD = {"type": "plain", "precision": 2}


def _select(name: str, options: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {"name": name, "type": "select", "multiple": False, "options": [{"name": n, "hue": h} for n, h in options]}


TOPIC_FIELDS = (
    {"name": "话题", "type": "text"},
    _select("状态", [("运行中", "Blue"), ("已完成", "Green"), ("失败", "Red"), ("已停止", "Orange"), (IDLE, "Gray")]),
    {"name": "项目", "type": "text"},
    {"name": "最近请求", "type": "text"},
    {"name": "发起人", "type": "user", "multiple": False},
    {"name": "Agent", "type": "text"},
    {"name": "最后活动", "type": "datetime", "style": _TIME},
    {"name": "开始时间", "type": "datetime", "style": _TIME},
    {"name": "运行次数", "type": "number", "style": _COUNT},
    {"name": "花费（美元）", "type": "number", "style": _USD},
    {"name": "打开话题", "type": "text", "style": {"type": "url"}},
    {"name": "本地继续", "type": "text"},
    {"name": "会话", "type": "text"},
    _select("优先级", [("高", "Red"), ("中", "Orange"), ("低", "Gray")]),
    {"name": "备注", "type": "text"},
    {"name": "归档", "type": "checkbox"},
)
RUN_FIELDS = (
    {"name": "请求", "type": "text"},
    {"name": "编号", "type": "text"},  # the run's id in the bridge's database
    {"name": "项目", "type": "text"},
    {"name": "话题", "type": "text"},
    {"name": "发起人", "type": "user", "multiple": False},
    {"name": "Agent", "type": "text"},
    _select("结果", [("完成", "Green"), ("失败", "Red"), ("已停止", "Orange")]),
    {"name": "花费（美元）", "type": "number", "style": _USD},
    {"name": "轮数", "type": "number", "style": _COUNT},
    {"name": "用时（分钟）", "type": "number", "style": {"type": "plain", "precision": 1}},
    {"name": "结束时间", "type": "datetime", "style": _TIME},
    {"name": "日期", "type": "text"},
)
_NOT_ARCHIVED = {"logic": "and", "conditions": [["归档", "==", False]]}
_LATEST_FIRST = {"sort_config": [{"field": "最后活动", "desc": True}]}
TOPIC_VIEWS = (  # (view, settings by lark-cli command)
    ({"name": "看板", "type": "kanban"}, {"group": {"group_config": [{"field": "状态", "desc": False}]}}),
    ({"name": "按项目", "type": "grid"}, {"group": {"group_config": [{"field": "项目", "desc": False}]}}),
)
DASHBOARD_BLOCKS = (  # (name, type, data_config)
    (
        "运行中的话题",
        "statistics",
        {
            "table_name": TOPICS_TABLE,
            "count_all": True,
            "filter": {
                "conjunction": "and",
                "conditions": [{"field_name": "状态", "operator": "is", "value": "运行中"}],
            },
        },
    ),
    (
        "总花费（美元）",
        "statistics",
        {"table_name": RUNS_TABLE, "series": [{"field_name": "花费（美元）", "rollup": "SUM"}]},
    ),
    (
        "每天花费（美元）",
        "column",
        {
            "table_name": RUNS_TABLE,
            "series": [{"field_name": "花费（美元）", "rollup": "SUM"}],
            "group_by": [{"field_name": "日期", "mode": "integrated", "sort": {"type": "group", "order": "asc"}}],
        },
    ),
    (
        "各项目花费（美元）",
        "bar",
        {
            "table_name": RUNS_TABLE,
            "series": [{"field_name": "花费（美元）", "rollup": "SUM"}],
            "group_by": [{"field_name": "项目", "mode": "integrated", "sort": {"type": "value", "order": "desc"}}],
        },
    ),
    (
        "运行结果",
        "pie",
        {"table_name": RUNS_TABLE, "count_all": True, "group_by": [{"field_name": "结果", "mode": "integrated"}]},
    ),
)


class Base:
    """lark-cli calls on one Base as the lark-cli user."""

    def __init__(self, cli: str, base_token: str = "", *, run: Runner = subprocess.run) -> None:
        self.cli = cli
        self.token = base_token
        self.run = run

    def call(self, command: str, *args: str, timeout: float = 60) -> dict[str, Any]:
        base = ["--base-token", self.token] if self.token else []
        return _call(
            self.cli, ["base", command, *base, *args, "--as", "user", "--format", "json"], run=self.run, timeout=timeout
        )

    def call_with_json(self, command: str, table: str, payload: dict[str, Any]) -> dict[str, Any]:
        """A write whose JSON goes in a private temp file: 200 rows can outgrow the 128 KiB one argument may hold."""
        handle, path = tempfile.mkstemp(prefix="feishu-bridge-", suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(_json(payload))
            return self.call(command, "--table-id", table, "--json", f"@{path}")
        finally:
            os.unlink(path)

    def create_records(self, table: str, rows: list[dict[str, Any]]) -> list[str]:
        data = self.call_with_json("+record-batch-create", table, {"create_records": rows})
        ids = data.get("record_id_list")
        if not isinstance(ids, list) or len(ids) != len(rows):
            raise LarkError(f"创建记录的返回里没有 {len(rows)} 个 record_id：{json.dumps(data)[:200]}")
        return [str(value) for value in ids]

    def update_records(self, table: str, rows: dict[str, dict[str, Any]]) -> set[str]:
        """Update rows by record_id; returns the ids the table no longer has (deleted in the Base)."""
        data = self.call_with_json("+record-batch-update", table, {"update_records": rows})
        return {str(value) for value in data.get("record_not_found") or []}

    def record_keys(self, table: str, column: str) -> dict[str, str]:
        """Each row's value in `column` -> its record_id (the first row, when several share a value)."""
        keys: dict[str, str] = {}
        offset = 0
        while True:
            data = self.call(
                "+record-list",
                "--table-id",
                table,
                "--field-id",
                column,
                "--limit",
                str(LIST_PAGE),
                "--offset",
                str(offset),
            )
            values, ids = data.get("data") or [], data.get("record_id_list") or []
            for row, record in zip(values, ids, strict=False):
                value = row[0] if isinstance(row, list) and row else None
                if isinstance(value, str) and value:
                    keys.setdefault(value, str(record))
            if not data.get("has_more") or not ids:
                return keys
            offset += len(ids)


def create_dashboard(
    cli: str, name: str, *, run: Runner = subprocess.run, out: Callable[[str], None] = print
) -> DashboardTarget:
    """Create the Base with its tables, views and dashboard, as the lark-cli user; returns where it is.

    Views and dashboard blocks that fail are reported through `out` and skipped: the tables are what the bridge needs.
    """
    base = Base(cli, run=run)
    data = base.call(
        "+base-create",
        "--name",
        name,
        "--time-zone",
        local_timezone(),
        "--table-name",
        TOPICS_TABLE,
        "--fields",
        _json(list(TOPIC_FIELDS)),
    )
    info, table = data.get("base") or {}, data.get("table") or {}
    base.token = str(info.get("base_token") or "")
    topics = str(table.get("id") or "")
    if not base.token or not topics:
        raise LarkError(f"创建多维表格的返回里没有 base_token 或表 id：{json.dumps(data)[:300]}")
    runs = base.call("+table-create", "--name", RUNS_TABLE, "--fields", _json(list(RUN_FIELDS)))
    runs_table = str((runs.get("table") or {}).get("id") or "")
    if not runs_table:
        raise LarkError(f"创建{RUNS_TABLE}表的返回里没有表 id：{json.dumps(runs)[:300]}")
    target = DashboardTarget(base.token, topics, runs_table, str(info.get("url") or ""))

    def optional(what: str, *args: str) -> dict[str, Any]:
        try:
            return base.call(*args)
        except LarkError as exc:
            out(f"⚠ {what}没有建好（可在多维表格里手动补上）：{exc}")
            return {}

    default_view = next((str(view.get("id")) for view in table.get("views") or [] if view.get("id")), "")
    views = [(default_view, {})] if default_view else []
    for view, settings in TOPIC_VIEWS:
        made = optional(f"视图“{view['name']}”", "+view-create", "--table-id", topics, "--json", _json(view))
        view_id = next((str(item.get("id")) for item in made.get("views") or [] if item.get("id")), "")
        if view_id:
            views.append((view_id, settings))
    for view_id, settings in views:  # every topic view: newest first, archived topics hidden
        for command, value in (("group", settings.get("group")), ("sort", _LATEST_FIRST), ("filter", _NOT_ARCHIVED)):
            if value is not None:
                optional(
                    "视图设置",
                    f"+view-set-{command}",
                    "--table-id",
                    topics,
                    "--view-id",
                    view_id,
                    "--json",
                    _json(value),
                )
    run_views = optional(f"{RUNS_TABLE}视图", "+view-list", "--table-id", runs_table).get("views") or []
    for view in run_views[:1]:
        optional(
            "视图设置",
            "+view-set-sort",
            "--table-id",
            runs_table,
            "--view-id",
            str(view.get("id")),
            "--json",
            _json({"sort_config": [{"field": "结束时间", "desc": True}]}),
        )
    made = optional("仪表盘", "+dashboard-create", "--name", DASHBOARD_NAME)
    dashboard = str((made.get("dashboard") or {}).get("dashboard_id") or "")
    if dashboard:
        for block, kind, config in DASHBOARD_BLOCKS:
            optional(
                f"图表“{block}”",
                "+dashboard-block-create",
                "--dashboard-id",
                dashboard,
                "--name",
                block,
                "--type",
                kind,
                "--data-config",
                _json(config),
            )
        optional("仪表盘布局", "+dashboard-arrange", "--dashboard-id", dashboard)
    return target


@dataclass(frozen=True)
class Running:
    """A run in progress, as the dashboard shows it."""

    sender_id: str
    request: str
    started_at: float


class DashboardSync:
    """Keeps the Base in step with the store.

    Every pass rebuilds each topic's row and each finished run's row from the store, then writes only rows that are
    new or changed since they were last written (a digest per row). Passes run on a worker thread shortly after a
    change and every RESYNC_SECONDS, so a failed write is retried by a later pass. A row deleted in the Base comes
    back at its next change; 归档 hides a topic instead.
    """

    def __init__(
        self,
        target: DashboardTarget,
        cli: str,
        store: Store,
        *,
        running: Callable[[], dict[str, Running]] = dict,
        resume_command: Callable[[str, Path, str], str] = lambda _agent, _folder, _thread: "",
        run: Runner = subprocess.run,
    ) -> None:
        self.target = target
        self.cli = cli
        self.store = store
        self.running = running
        self.resume_command = resume_command
        self.run = run
        self.base = Base(cli, target.base_token, run=run)
        self.bot_name: str | None = None
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.thread: threading.Thread | None = None
        self.failing = False
        # Tables whose rows the store may not know: every table at first (the database may be older than the Base),
        # and a table after a create that failed (Feishu may have made the rows without the reply arriving).
        self.unsure = {target.topics_table, target.runs_table}
        self.rejected: set[tuple[str, str]] = set()  # (table, row key) whose write the Base refused, logged once

    def start(self) -> None:
        self.wake.set()  # a first pass right away: what changed while the bridge was down
        self.thread = threading.Thread(target=self._work, name="dashboard", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join(5)  # a pass cut short is redone at the next start

    def changed(self) -> None:
        """Something the dashboard shows changed (a run started or ended): sync soon."""
        self.wake.set()

    def _work(self) -> None:
        while not self.stopping.is_set():
            self.wake.wait(RESYNC_SECONDS)
            if self.stopping.wait(DEBOUNCE_SECONDS):
                return
            self.wake.clear()
            try:
                self.sync()
            except Exception as exc:  # noqa: BLE001 - the dashboard must never affect runs
                (LOGGER.debug if self.failing else LOGGER.warning)("dashboard sync failed: %s", exc, exc_info=True)
                self.failing = True
            else:
                if self.failing:
                    LOGGER.info("dashboard sync works again")
                self.failing = False

    def sync(self) -> tuple[int, int]:
        """One pass; returns how many (topic, run) rows it wrote."""
        sessions = self.store.list_sessions()
        runs = self.store.runs_since(0)
        running = self.running()
        by_topic: dict[str, list[dict]] = {}
        for item in runs:
            by_topic.setdefault(item["session_key"], []).append(item)
        known = {session["session_key"] for session in sessions}
        # A first run that failed before its agent named a session leaves no session, only the run.
        sessions += [_session_of(items) for key, items in by_topic.items() if key not in known]
        titles = self._titles(sessions, runs)
        topic_rows = {
            session["session_key"]: self._topic_row(
                session,
                by_topic.get(session["session_key"], []),
                running.get(session["session_key"]),
                titles.get(session["session_key"], ("", "")),
            )
            for session in sessions
        }
        run_rows = {str(item["id"]): self._run_row(item, titles.get(item["session_key"], ("", ""))[0]) for item in runs}
        return self._write(self.target.topics_table, topic_rows), self._write(self.target.runs_table, run_rows)

    # ------------------------------------------------------------ rows

    def _topic_row(
        self, session: dict, runs: list[dict], running: Running | None, title_link: tuple[str, str]
    ) -> dict[str, Any]:
        title, link = title_link
        last = runs[-1] if runs else None
        if running is not None:
            status, sender, request = STATUS["running"], running.sender_id, running.request
        elif last is not None:
            status, sender, request = STATUS.get(last["outcome"], IDLE), last["sender_id"], last["request"]
        else:
            status, sender, request = IDLE, "", ""
        activity = max([session["updated_at"], *(item["ended_at"] for item in runs)])
        if running is not None:
            activity = max(activity, running.started_at)
        costs = [item["cost_usd"] for item in runs if item["cost_usd"] is not None]
        agent = session["agent"] or session["profile"]
        label = session["profile"] or agent or "（默认）"
        if session["model_override"]:
            label += f" · {session['model_override']}"
        folder = Path(session["folder_path"])
        resume = self.resume_command(agent, folder, session["codex_thread_id"]) if session["codex_thread_id"] else ""
        if (not title or title in PLACEHOLDERS.values()) and runs:  # a topic started with a file: its words say more
            title = _shorten(runs[0]["request"], TITLE_CHARS) or title
        return {
            "话题": title or _shorten(request, TITLE_CHARS) or f"话题 {session['root_id'][-8:]}",
            "状态": [status],
            "项目": self._project(session, runs),
            "最近请求": _shorten(request, REQUEST_CHARS) or None,
            "发起人": [{"id": sender}] if sender.startswith("ou_") else [],
            "Agent": label,
            "最后活动": _ms(activity),
            "开始时间": _ms(session["created_at"]),
            "运行次数": len(runs) + (running is not None),
            "花费（美元）": round(sum(costs), 2) if costs else None,
            "打开话题": f"[进入话题]({link})" if link else None,
            "本地继续": resume or None,
            "会话": session["session_key"],
        }

    def _run_row(self, item: dict, title: str) -> dict[str, Any]:
        project = DIRECT_PROJECT if item["direct"] else Path(item["folder_path"]).name
        label = item["profile"] + (f" · {item['model']}" if item["model"] and item["model"] != item["profile"] else "")
        return {
            "请求": item["request"] or "（无文字）",
            "编号": str(item["id"]),
            "项目": project,
            "话题": title or None,
            "发起人": [{"id": item["sender_id"]}] if str(item["sender_id"]).startswith("ou_") else [],
            "Agent": label,
            "结果": [OUTCOMES.get(item["outcome"], item["outcome"])],
            "花费（美元）": round(item["cost_usd"], 4) if item["cost_usd"] is not None else None,
            "轮数": item["turns"],
            "用时（分钟）": round((item["ended_at"] - item["started_at"]) / 60, 1),
            "结束时间": _ms(item["ended_at"]),
            "日期": time.strftime("%Y-%m-%d", time.localtime(item["ended_at"])),
        }

    def _project(self, session: dict, runs: list[dict]) -> str:
        direct = any(item["direct"] for item in runs) or self.store.is_direct_chat(session["chat_id"])
        return DIRECT_PROJECT if direct else Path(session["folder_path"]).name

    # ------------------------------------------------------------ titles and links

    def _titles(self, sessions: list[dict], runs: list[dict]) -> dict[str, tuple[str, str]]:
        """Each topic's title and link: its root message's text and app link, looked up once and remembered."""
        known = self.store.topic_titles()
        missing = [session for session in sessions if session["session_key"] not in known]
        if not missing:
            return known
        first_request = {}
        for item in runs:
            first_request.setdefault(item["session_key"], item["request"])
        found: dict[str, tuple[str, str]] = {}
        unread: set[str] = set()  # roots whose lookup failed: tried again next pass
        by_message = {s["root_id"]: s for s in missing if s["root_id"].startswith("om_")}
        for chunk in _chunks(list(by_message), LOOKUP_BATCH):
            messages = self._messages(chunk)
            if messages is None:
                unread.update(chunk)
                continue
            for message in messages:
                session = by_message.get(str(message.get("message_id") or ""))
                if session is not None:
                    title = _message_title(message, self._bot_name())
                    found[session["session_key"]] = (title, str(message.get("message_app_link") or ""))
        for session in missing:  # topics known by their thread id, and roots Feishu no longer returns
            key, root, chat = session["session_key"], session["root_id"], session["chat_id"]
            if key in found or root in unread:
                continue
            if root.startswith("omt_"):
                found[key] = (
                    _shorten(first_request.get(key, ""), TITLE_CHARS),
                    THREAD_LINK.format(chat=chat, thread=root),
                )
            else:
                found[key] = ("", CHAT_LINK.format(chat=chat))
        self.store.save_topic_titles(found)
        return {**known, **found}

    def _messages(self, message_ids: list[str]) -> list[dict] | None:
        """The messages Feishu still has of `message_ids` (as the bot); None when the lookup failed."""
        args = ["im", "+messages-mget", "--message-ids", ",".join(message_ids), "--as", "bot", "--format", "json"]
        try:
            data = _call(self.cli, args, run=self.run, timeout=60)
        except LarkError as exc:
            LOGGER.warning("dashboard: could not look up %d topic messages: %s", len(message_ids), exc)
            return None
        messages = data.get("messages")
        return [item for item in messages if isinstance(item, dict)] if isinstance(messages, list) else []

    def _bot_name(self) -> str:
        if self.bot_name is None:
            try:
                info = _call(
                    self.cli, ["api", "GET", "/open-apis/bot/v3/info", "--as", "bot", "--format", "json"], run=self.run
                )
                bot = info.get("bot") if isinstance(info.get("bot"), dict) else info  # lark-cli unwraps "bot"
                self.bot_name = str(bot.get("app_name") or "")
            except LarkError:
                self.bot_name = ""
        return self.bot_name

    # ------------------------------------------------------------ writing

    def _write(self, table: str, rows: dict[str, dict[str, Any]]) -> int:
        """Create the rows the table lacks and update the ones whose fields changed; returns how many were written."""
        if table in self.unsure:
            self._adopt(table, rows)
        written = self.store.dashboard_rows(table)
        digests = {key: _digest(fields) for key, fields in rows.items()}
        new = [key for key in rows if key not in written]
        changed = [key for key in rows if key in written and written[key][1] != digests[key]]
        done = 0

        def update(chunk: list[str]) -> None:
            nonlocal done
            gone = self.base.update_records(table, {written[key][0]: rows[key] for key in chunk})
            kept = [(key, written[key][0], digests[key]) for key in chunk if written[key][0] not in gone]
            self.store.save_dashboard_rows(table, kept)
            new.extend(key for key in chunk if written[key][0] in gone)  # deleted in the Base: create it again
            done += len(kept)

        def create(chunk: list[str]) -> None:
            nonlocal done
            try:
                ids = self.base.create_records(table, [rows[key] for key in chunk])
            except LarkError:
                self.unsure.add(table)
                raise
            self.store.save_dashboard_rows(
                table, [(key, rid, digests[key]) for key, rid in zip(chunk, ids, strict=True)]
            )
            done += len(chunk)

        for chunk in _chunks(changed, BATCH):
            self._each(table, chunk, update)
        for chunk in _chunks(new, BATCH):
            self._each(table, chunk, create)
        return done

    def _adopt(self, table: str, rows: dict[str, dict[str, Any]]) -> None:
        """Take over rows the table has but the store does not know (by their key column), so none is made twice."""
        column = ROW_KEYS["topics" if table == self.target.topics_table else "runs"]
        written = self.store.dashboard_rows(table)
        found = self.base.record_keys(table, column)
        # An empty digest: the row is rewritten with what the store says now.
        self.store.save_dashboard_rows(
            table, [(key, found[key], "") for key in rows if key in found and key not in written]
        )
        self.unsure.discard(table)

    def _each(self, table: str, chunk: list[str], write: Callable[[list[str]], None]) -> None:
        """Write a batch; when the Base refuses it, write its rows one by one and skip the ones it refuses.

        One bad row (say a person the Base does not accept) must not keep every other row from updating. A failure to
        reach Feishu is raised as is: the next pass retries the whole batch.
        """
        try:
            write(chunk)
            return
        except LarkError as exc:
            if exc.kind == "network" or len(chunk) == 1:
                raise
        for key in chunk:
            try:
                write([key])
            except LarkError as exc:
                if exc.kind == "network":
                    raise
                if (table, key) not in self.rejected:
                    self.rejected.add((table, key))
                    LOGGER.warning("dashboard: the Base refused row %s of %s: %s", key, table, exc)


def _session_of(runs: list[dict]) -> dict[str, Any]:
    """A topic known only from its runs, shaped like a sessions row."""
    first, last = runs[0], runs[-1]
    chat_id, _, root_id = str(first["session_key"]).partition(":")
    return {
        "session_key": first["session_key"],
        "folder_path": first["folder_path"],
        "chat_id": chat_id,
        "root_id": root_id,
        "codex_thread_id": "",
        "profile": last["profile"],
        "agent": last["agent"],
        "model_override": "",
        "created_at": first["started_at"],
        "updated_at": last["ended_at"],
    }


def local_timezone() -> str:
    """This machine's IANA time zone (the Base's, so its dates match the bridge's), or Asia/Shanghai when unknown."""
    zone = os.environ.get("TZ", "").lstrip(":")
    if "/" not in zone:
        try:
            zone = os.path.realpath("/etc/localtime").partition("/zoneinfo/")[2]
        except OSError:
            zone = ""
    return zone if re.fullmatch(r"[A-Za-z_]+(/[A-Za-z0-9_+-]+)+", zone) else "Asia/Shanghai"


def _message_title(message: dict, bot_name: str) -> str:
    """A topic title from its root message: the text without @bot, tags and images; a placeholder for files."""
    kind = str(message.get("msg_type") or "")
    if kind in PLACEHOLDERS:
        return PLACEHOLDERS[kind]
    text = str(message.get("content") or "")
    if bot_name:
        text = text.replace(f"@{bot_name}", " ")
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)  # images in rich text
    text = re.sub(r"<[^>]+>", " ", text)  # <p>, <at ...> and the like
    text = re.sub(r"\*\*|__|~~", "", text)  # Markdown emphasis
    return _shorten(text, TITLE_CHARS)


def _shorten(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _ms(seconds: float) -> int:
    return int(seconds * 1000)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _digest(fields: dict[str, Any]) -> str:
    return hashlib.sha1(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _chunks(items: Sequence[str], size: int) -> Iterable[list[str]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])
