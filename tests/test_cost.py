"""Run statistics (`run_stats`) and the owner's /cost report."""

import tempfile
import time
import unittest
from pathlib import Path

try:
    from test_bridge import FakeRunner, make_bridge, make_config, make_runners, message
except ModuleNotFoundError:  # run as tests.test_cost from the repository root
    from tests.test_bridge import FakeRunner, make_bridge, make_config, make_runners, message

from feishu_bridge.config import AgentProfile, FolderBinding
from feishu_bridge.runners.base import AgentError


def stat(folder: Path, **values) -> dict:
    """One run_stats row, ended a minute ago unless `ended_at` says otherwise."""
    ended = values.pop("ended_at", time.time() - 60)
    row = {
        "message_id": "om_x",
        "session_key": "oc_chat:om_x",
        "folder_path": str(folder),
        "direct": 0,
        "sender_id": "ou_user",
        "profile": "claude",
        "agent": "claude",
        "model": "",
        "request": "做点事",
        "outcome": "done",
        "cost_usd": 1.0,
        "turns": 3,
        "started_at": ended - 30,
        "ended_at": ended,
    }
    row.update(values)
    return row


class RunStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_each_run_is_recorded_with_cost_turns_and_outcome(self) -> None:
        runners = make_runners(codex=FakeRunner("codex", [None, AgentError("boom")]))
        bridge, _, _ = make_bridge(make_config(self.folder), runners)
        bridge.handle_event(message("om_1", "  修一下\n测试  "))
        with self.assertLogs("feishu_bridge", "WARNING"):
            bridge.handle_event(message("om_2", "x" * 200))
        first, second = bridge.store.runs_since(0)
        self.assertEqual(
            (first["message_id"], first["session_key"], first["folder_path"], first["direct"]),
            ("om_1", "oc_chat:om_1", str(self.folder), 0),
        )
        self.assertEqual((first["profile"], first["agent"], first["outcome"]), ("codex", "codex", "done"))
        self.assertEqual((first["cost_usd"], first["turns"], first["request"]), (0.42, 12, "修一下 测试"))
        self.assertLessEqual(first["started_at"], first["ended_at"])
        self.assertEqual((second["outcome"], second["cost_usd"], second["turns"]), ("failed", None, None))
        self.assertEqual(len(second["request"]), 80)
        self.assertTrue(second["request"].endswith("…"))

    def test_a_handoff_counts_the_summary_and_the_new_session(self) -> None:
        config = make_config(
            self.folder,
            profiles=(AgentProfile("old", agent="codex"), AgentProfile("new", agent="cursor", model="m")),
            default_profile="old",
        )
        bridge, _, _ = make_bridge(config)
        bridge.handle_event(message("om_root", "开始"))
        bridge.handle_event(message("om_use", "/use new", root_id="om_root"))
        handoff = bridge.store.runs_since(0)[-1]
        self.assertEqual((handoff["profile"], handoff["agent"], handoff["model"]), ("new", "cursor", "m"))
        self.assertEqual((handoff["cost_usd"], handoff["turns"]), (0.84, 24))
        self.assertEqual(handoff["request"], "/use new（交接）")

    def test_a_broken_store_does_not_break_the_run(self) -> None:
        bridge, _, lark = make_bridge(make_config(self.folder))

        def broken(stats):
            raise OSError("disk full")

        bridge.store.record_run = broken
        with self.assertLogs("feishu_bridge", "WARNING"):
            bridge.handle_event(message("om_1", "你好"))
        self.assertTrue(any("started" in text for _, text, _ in lark.replies))


class CostCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        # Fixed names: the report escapes Markdown, so a random temporary name with "_" would read differently.
        self.project, self.other = self.folder / "webapp", self.folder / "robot_lab"
        self.project.mkdir()
        self.other.mkdir()
        bindings = (
            FolderBinding(self.project, "oc_chat", frozenset()),
            FolderBinding(self.other, "oc_robot", frozenset()),
        )
        self.bridge, _, self.lark = make_bridge(make_config(self.folder, bindings=bindings))

    def cost(self, text: str = "/cost", sender: str = "ou_user") -> str:
        self.bridge.handle_event(message(f"om_{len(self.lark.replies)}", text, sender_id=sender))
        return self.lark.replies[-1][1]

    def test_report_totals_by_project_and_model_and_names_the_dearest_runs(self) -> None:
        store = self.bridge.store
        store.record_run(stat(self.project, cost_usd=1.5, request="小改动"))
        codex = {"agent": "codex", "profile": "codex", "model": "gpt-x"}
        store.record_run(stat(self.other, cost_usd=4.25, request="大重构", **codex))
        store.record_run(stat(self.other, direct=1, cost_usd=0.004, request="查日程"))
        store.record_run(stat(self.project, cost_usd=None, outcome="failed", request="失败了"))
        store.record_run(stat(self.project, cost_usd=9.0, ended_at=time.time() - 8 * 86400, request="上周的"))
        report = self.cost()
        self.assertIn("最近 7 天", report)
        self.assertIn("合计 **$5.75**，运行 4 次（1 次没有花费数据", report)
        projects = report.split("**按项目**")[1].split("**按模型**")[0]
        self.assertLess(projects.index("robot\\_lab：$4.25 · 1 次"), projects.index("webapp：$1.50 · 2 次"))
        self.assertIn("私聊：$0.004 · 1 次", projects)
        self.assertIn("codex · gpt-x：$4.25 · 1 次", report)
        self.assertIn("claude · 默认模型：$1.50 · 3 次", report)
        dearest = report.split("**最贵的 3 次**")[1]
        self.assertLess(dearest.index("大重构"), dearest.index("小改动"))
        self.assertLess(dearest.index("小改动"), dearest.index("查日程"))
        self.assertNotIn("上周的", report)
        self.assertIn("上周的", self.cost("/cost 30"))

    def test_owners_only_and_days_are_checked(self) -> None:
        self.assertIn("没有运行记录", self.cost("/花费"))
        self.assertIn("只有主人可以查看花费", self.cost(sender="ou_guest"))
        for argument in ("0", "366", "abc"):
            self.assertIn("用法：`/cost [天数]`", self.cost(f"/cost {argument}"))


if __name__ == "__main__":
    unittest.main()
