"""The Base mirror of topics and runs (feishu_bridge.dashboard) against a fake lark-cli."""

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from feishu_bridge.config import DashboardTarget
from feishu_bridge.dashboard import RUNS_TABLE, TOPICS_TABLE, DashboardSync, Running, create_dashboard
from feishu_bridge.lark import LarkError
from feishu_bridge.store import Session, Store

TARGET = DashboardTarget("base_token", "tbl_topics", "tbl_runs", "https://example.feishu.cn/base/base_token")


def flag(command: list[str], name: str) -> str:
    return command[command.index(name) + 1]


def payload(command: list[str]) -> dict:
    """The --json of a write; large ones come as @<file> (read while the call runs: it is deleted after)."""
    value = flag(command, "--json")
    return json.loads(Path(value[1:]).read_text() if value.startswith("@") else value)


class Refused(Exception):
    pass


class FakeLarkCli:
    """Answers the lark-cli calls the dashboard makes; keeps each Base table's records."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.tables: dict[str, dict[str, dict]] = {"tbl_topics": {}, "tbl_runs": {}}
        self.messages: dict[str, dict] = {}
        self.failing: set[str] = set()  # subcommands that fail
        self.lost_replies = 0  # this many record creates succeed but answer with an error (a lost reply)
        self.refused = "ou_refused"  # a person the Base does not accept
        self.made = 0

    def __call__(self, command, **_kwargs) -> subprocess.CompletedProcess:
        command = list(command)
        self.calls.append(command)
        name = command[2] if command[1] in {"base", "im"} else " ".join(command[2:4])
        if name in self.failing:
            return self.answer({"ok": False, "error": {"type": "api", "message": f"{name} broke"}}, 1)
        try:
            return self.answer({"ok": True, "data": self.handle(name, command)})
        except Refused:
            return self.answer({"ok": False, "error": {"type": "api", "message": "refused"}}, 1)

    @staticmethod
    def answer(body: dict, code: int = 0) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], code, json.dumps(body, ensure_ascii=False), "")

    def new_id(self, prefix: str) -> str:
        self.made += 1
        return f"{prefix}{self.made}"

    def handle(self, name: str, command: list[str]) -> dict:
        if name == "+base-create":
            return {
                "base": {"base_token": "base_new", "url": "https://example.feishu.cn/base/base_new"},
                "table": {"id": "tbl_topics", "views": [{"id": "vew_default", "name": "表格"}]},
            }
        if name == "+table-create":
            return {"table": {"id": "tbl_runs"}}
        if name == "+view-create":
            return {"views": [{"id": self.new_id("vew_"), "name": payload(command)["name"]}]}
        if name == "+view-list":
            return {"views": [{"id": "vew_runs"}]}
        if name == "+dashboard-create":
            return {"dashboard": {"dashboard_id": "blk_dash"}}
        if name == "+record-batch-create":
            table = self.tables[flag(command, "--table-id")]
            rows = payload(command)["create_records"]
            if any(row.get("发起人") == [{"id": self.refused}] for row in rows):
                raise Refused()
            ids = []
            for fields in rows:
                ids.append(self.new_id("rec"))
                table[ids[-1]] = fields
            if self.lost_replies:
                self.lost_replies -= 1
                raise Refused()
            return {"record_id_list": ids}
        if name == "+record-list":
            table = list(self.tables[flag(command, "--table-id")].items())
            column, offset, limit = flag(command, "--field-id"), int(flag(command, "--offset")), 2
            page = table[offset : offset + limit]  # small pages, so paging is exercised
            return {
                "data": [[fields.get(column)] for _, fields in page],
                "record_id_list": [record for record, _ in page],
                "has_more": offset + limit < len(table),
            }
        if name == "+record-batch-update":
            table = self.tables[flag(command, "--table-id")]
            updates = payload(command)["update_records"]
            missing = [record for record in updates if record not in table]
            for record, fields in updates.items():
                if record in table:
                    table[record].update(fields)
            return {"record_id_list": [r for r in updates if r in table], "record_not_found": missing}
        if name == "+messages-mget":
            ids = flag(command, "--message-ids").split(",")
            return {"messages": [self.messages[i] for i in ids if i in self.messages]}
        if name == "GET /open-apis/bot/v3/info":
            return {"app_name": "Feishu CLI", "open_id": "ou_bot"}  # lark-cli unwraps the API's "bot"
        return {}

    def named(self, name: str) -> list[list[str]]:
        return [call for call in self.calls if name in call]

    def rows(self, table: str, key_field: str) -> dict[str, dict]:
        return {fields[key_field]: fields for fields in self.tables[table].values()}


class DashboardSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "webapp"
        self.folder.mkdir()
        self.store = Store(Path(temp.name) / "bridge.sqlite3")
        self.addCleanup(self.store.close)
        self.lark = FakeLarkCli()
        self.running: dict[str, Running] = {}
        self.sync = DashboardSync(
            TARGET,
            "lark-cli",
            self.store,
            running=lambda: dict(self.running),
            resume_command=lambda agent, folder, thread: f"cd {folder.name} && {agent} --resume {thread}",
            run=self.lark,
        )

    def topic(self, root: str, thread: str = "", chat: str = "oc_chat", **values) -> str:
        key = f"{chat}:{root}"
        self.store.save_session(Session(key, str(self.folder), chat, root, thread, **values))
        return key

    def run_ended(self, key: str, request: str, outcome: str = "done", cost: float | None = 0.5, **values) -> None:
        now = time.time()
        row = {
            "message_id": "om_req",
            "session_key": key,
            "folder_path": str(self.folder),
            "direct": 0,
            "sender_id": "ou_user",
            "profile": "claude",
            "agent": "claude",
            "model": "",
            "request": request,
            "outcome": outcome,
            "cost_usd": cost,
            "session_cost_usd": cost,
            "turns": 4,
            "started_at": now - 90,
            "ended_at": now,
        }
        row.update(values)
        self.store.record_run(row)

    def test_first_pass_writes_every_topic_and_run_with_titles_and_links(self) -> None:
        link = "https://applink.feishu.cn/client/thread/open?open_chat_id=oc_chat&open_thread_id=omt_1"
        self.lark.messages["om_root"] = {
            "message_id": "om_root",
            "msg_type": "text",
            "content": "@Feishu CLI 帮我看看  测试为什么挂了",
            "message_app_link": link,
        }
        self.lark.messages["om_file"] = {"message_id": "om_file", "msg_type": "file", "content": "<file key=x>"}
        asked = self.topic("om_root", "thread-1", agent="claude", profile="claude", model_override="opus")
        self.topic("om_file")
        self.topic("omt_77", chat="oc_other")
        self.run_ended(asked, "帮我看看测试为什么挂了", cost=0.25)
        self.run_ended(asked, "再跑一遍", outcome="failed", cost=None)

        self.assertEqual(self.sync.sync(), (3, 2))
        topics = self.lark.rows("tbl_topics", "会话")
        row = topics[asked]
        self.assertEqual(row["话题"], "帮我看看 测试为什么挂了")
        self.assertEqual(row["状态"], ["失败"])
        self.assertEqual((row["项目"], row["最近请求"], row["Agent"]), ("webapp", "再跑一遍", "claude · opus"))
        self.assertEqual(row["发起人"], [{"id": "ou_user"}])
        self.assertEqual((row["运行次数"], row["花费（美元）"]), (2, 0.25))
        self.assertEqual(row["打开话题"], f"[进入话题]({link})")
        self.assertEqual(row["本地继续"], "cd webapp && claude --resume thread-1")
        for user_column in ("优先级", "备注", "归档"):
            self.assertNotIn(user_column, row)
        self.assertEqual(topics["oc_chat:om_file"]["话题"], "📎 文件")
        self.assertEqual((topics["oc_chat:om_file"]["状态"], topics["oc_chat:om_file"]["本地继续"]), (["空闲"], None))
        self.assertEqual(
            topics["oc_other:omt_77"]["打开话题"],
            "[进入话题](https://applink.feishu.cn/client/thread/open?open_chat_id=oc_other&open_thread_id=omt_77)",
        )
        runs = self.lark.rows("tbl_runs", "请求")
        self.assertEqual(runs["帮我看看测试为什么挂了"]["结果"], ["完成"])
        self.assertEqual(runs["帮我看看测试为什么挂了"]["话题"], "帮我看看 测试为什么挂了")
        self.assertEqual((runs["再跑一遍"]["结果"], runs["再跑一遍"]["花费（美元）"]), (["失败"], None))
        self.assertEqual(runs["再跑一遍"]["用时（分钟）"], 1.5)
        self.assertEqual(len(self.lark.named("+messages-mget")), 1)

    def test_titles_drop_markdown_and_prefer_words_to_a_file_placeholder(self) -> None:
        self.lark.messages["om_news"] = {"message_id": "om_news", "msg_type": "post", "content": "📰 **日报** ~~旧~~"}
        self.lark.messages["om_file"] = {"message_id": "om_file", "msg_type": "file", "content": "<file key=x>"}
        self.topic("om_news")
        key = self.topic("om_file")
        self.run_ended(key, "[附件1] 分析这个日志")
        self.sync.sync()
        topics = self.lark.rows("tbl_topics", "会话")
        self.assertEqual(topics["oc_chat:om_news"]["话题"], "📰 日报 旧")
        self.assertEqual(topics[key]["话题"], "[附件1] 分析这个日志")

    def test_a_later_pass_writes_only_what_changed(self) -> None:
        key = self.topic("om_root", "thread-1")
        self.run_ended(key, "第一次")
        self.sync.sync()
        calls = len(self.lark.calls)
        self.assertEqual(self.sync.sync(), (0, 0))
        self.assertEqual(len(self.lark.calls), calls)  # no Base or title calls at all

        self.running[key] = Running("ou_other", "第二次请求", time.time())
        self.assertEqual(self.sync.sync(), (1, 0))
        row = self.lark.rows("tbl_topics", "会话")[key]
        self.assertEqual(
            (row["状态"], row["最近请求"], row["发起人"]), (["运行中"], "第二次请求", [{"id": "ou_other"}])
        )
        self.assertEqual(row["运行次数"], 2)

        del self.running[key]
        self.run_ended(key, "第二次请求", outcome="stopped")
        self.assertEqual(self.sync.sync(), (1, 1))
        self.assertEqual(self.lark.rows("tbl_topics", "会话")[key]["状态"], ["已停止"])
        self.assertEqual(len(self.lark.tables["tbl_topics"]), 1)  # updated in place

    def test_a_row_deleted_in_the_base_comes_back_at_its_next_change(self) -> None:
        key = self.topic("om_root", "thread-1")
        self.sync.sync()
        self.lark.tables["tbl_topics"].clear()
        self.run_ended(key, "又来了")
        self.sync.sync()
        self.assertEqual(self.lark.rows("tbl_topics", "会话")[key]["最近请求"], "又来了")

    def test_a_failed_title_lookup_is_retried_and_a_missing_root_is_not(self) -> None:
        self.topic("om_gone")
        self.lark.failing.add("+messages-mget")
        with self.assertLogs("feishu_bridge.dashboard", "WARNING"):
            self.sync.sync()
        self.lark.failing.clear()
        self.sync.sync()  # looked up again; Feishu no longer has it: the chat link stands in
        self.sync.sync()
        self.assertEqual(len(self.lark.named("+messages-mget")), 2)
        row = self.lark.rows("tbl_topics", "会话")["oc_chat:om_gone"]
        self.assertEqual(row["打开话题"], "[进入话题](https://applink.feishu.cn/client/chat/open?openChatId=oc_chat)")
        self.assertEqual(row["话题"], "话题 om_gone")  # no title and no request: named after its root

    def test_a_failed_write_is_retried_by_the_next_pass(self) -> None:
        self.topic("om_root")
        self.lark.failing.add("+record-batch-create")
        with self.assertRaises(LarkError):
            self.sync.sync()
        self.lark.failing.clear()
        self.assertEqual(self.sync.sync(), (1, 0))

    def test_a_create_whose_reply_was_lost_makes_no_duplicates(self) -> None:
        key = self.topic("om_root")
        self.run_ended(key, "第一次")
        self.lark.lost_replies = 1  # the topic row is made, but the reply says it failed
        with self.assertRaises(LarkError):
            self.sync.sync()
        self.sync.sync()
        self.assertEqual(len(self.lark.tables["tbl_topics"]), 1)
        self.assertEqual(len(self.lark.tables["tbl_runs"]), 1)
        self.assertEqual(self.lark.rows("tbl_topics", "会话")[key]["运行次数"], 1)

    def test_rows_already_in_the_base_are_taken_over_after_the_store_lost_them(self) -> None:
        keys = [self.topic(f"om_{index}") for index in range(5)]
        self.run_ended(keys[0], "第一次")
        self.sync.sync()
        self.store.db.execute("DELETE FROM dashboard_rows")  # e.g. the database was restored from a backup
        fresh = DashboardSync(TARGET, "lark-cli", self.store, run=self.lark)
        self.lark.calls.clear()
        fresh.sync()
        self.assertEqual(len(self.lark.tables["tbl_topics"]), 5)
        self.assertEqual(len(self.lark.tables["tbl_runs"]), 1)
        self.assertEqual(len(self.lark.named("+record-list")), 3 + 1)  # 5 topics in pages of 2, then 1 run

    def test_a_row_the_base_refuses_does_not_hold_up_the_others(self) -> None:
        good = self.topic("om_good")
        bad = self.topic("om_bad")
        self.run_ended(good, "好的")
        self.run_ended(bad, "坏的", sender_id="ou_refused")
        with self.assertLogs("feishu_bridge.dashboard", "WARNING") as logs:
            self.sync.sync()
        self.assertIn("refused row oc_chat:om_bad", "\n".join(logs.output))
        self.assertEqual(set(self.lark.rows("tbl_topics", "会话")), {good})
        self.assertEqual(set(self.lark.rows("tbl_runs", "请求")), {"好的"})  # the refused run is skipped too

    def test_a_topic_known_only_from_its_runs_gets_a_row(self) -> None:
        self.run_ended("oc_chat:om_failed", "第一次就失败了", outcome="failed", cost=None)  # no session was saved
        self.sync.sync()
        row = self.lark.rows("tbl_topics", "会话")["oc_chat:om_failed"]
        self.assertEqual((row["状态"], row["项目"], row["话题"]), (["失败"], "webapp", "第一次就失败了"))

    def test_private_chat_topics_count_under_one_project(self) -> None:
        self.store.remember_direct_chat("oc_p2p", "ou_user")
        key = self.topic("om_dm", chat="oc_p2p")
        self.run_ended(key, "查日程", direct=1)
        self.sync.sync()
        self.assertEqual(self.lark.rows("tbl_topics", "会话")[key]["项目"], "私聊")
        self.assertEqual(self.lark.rows("tbl_runs", "请求")["查日程"]["项目"], "私聊")


class CreateDashboardTests(unittest.TestCase):
    def test_creates_both_tables_views_and_dashboard(self) -> None:
        lark = FakeLarkCli()
        target = create_dashboard("lark-cli", "Agent 看板", run=lark, out=lambda _text: None)
        self.assertEqual(
            target,
            DashboardTarget("base_new", "tbl_topics", "tbl_runs", "https://example.feishu.cn/base/base_new"),
        )
        create = lark.named("+base-create")[0]
        self.assertEqual((flag(create, "--name"), flag(create, "--table-name")), ("Agent 看板", TOPICS_TABLE))
        self.assertIn("归档", [field["name"] for field in json.loads(flag(create, "--fields"))])
        self.assertEqual(flag(lark.named("+table-create")[0], "--name"), RUNS_TABLE)
        self.assertEqual(
            [json.loads(flag(c, "--json"))["type"] for c in lark.named("+view-create")], ["kanban", "grid"]
        )
        filtered = {flag(c, "--view-id") for c in lark.named("+view-set-filter")}
        self.assertEqual(len(filtered), 3)  # the default view, the kanban and the project view hide archived topics
        self.assertEqual(len(lark.named("+dashboard-block-create")), 5)
        for call in lark.calls:
            self.assertEqual(call[call.index("--as") + 1], "user")

    def test_a_view_or_chart_that_fails_is_reported_not_fatal(self) -> None:
        lark = FakeLarkCli()
        lark.failing.update({"+view-create", "+dashboard-create"})
        notes: list[str] = []
        target = create_dashboard("lark-cli", "看板", run=lark, out=notes.append)
        self.assertEqual(target.topics_table, "tbl_topics")
        self.assertTrue(any("视图“看板”" in note for note in notes))
        self.assertTrue(any("仪表盘" in note for note in notes))
        self.assertEqual(lark.named("+dashboard-block-create"), [])
