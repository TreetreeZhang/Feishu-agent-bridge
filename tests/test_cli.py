"""feishu-bridge commands with every external effect faked (no lark-cli, systemctl or real HOME)."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from feishu_bridge import cli, setup
from feishu_bridge.config import load_config
from feishu_bridge.lark import LarkError
from feishu_bridge.store import Session, Store

try:
    from test_dashboard import FakeLarkCli
except ModuleNotFoundError:  # run as tests.test_cli from the repository root
    from tests.test_dashboard import FakeLarkCli


def completed(stdout="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


class FakeSystem:
    """Fake which/run/lark detection; records what the command did."""

    def __init__(self, home: Path):
        self.home = home
        self.bin = home / "bin"
        self.nvm = home / ".nvm" / "bin"
        self.bin.mkdir(parents=True)
        self.nvm.mkdir(parents=True)
        self.installed = {"lark-cli": self.nvm, "claude": self.bin, "codex": self.bin, "node": self.nvm}
        self.commands = []
        self.created = []
        self.output = []
        self.bot = "ou_bot"
        self.user = "ou_owner"
        self.active = False
        self.chats = {}
        self.lark = None  # answers other lark-cli calls when set (a FakeLarkCli)

    def which(self, name, path=None):
        if os.path.isabs(name):
            return name if Path(name).exists() else None
        directory = self.installed.get(name)
        if directory is None:
            return None
        if path is not None and str(directory) not in path.split(os.pathsep):
            return None
        target = directory / name
        if not target.exists():
            target.write_text("#!/usr/bin/env node\n" if name == "lark-cli" else "binary")
        return str(target)

    def run(self, command, **kwargs):
        self.commands.append(command)
        if command[-1] == "--version":
            return completed(f"{Path(command[0]).name} 1.2.3\n")
        if self.lark is not None and Path(command[0]).name == "lark-cli":
            return self.lark(command, **kwargs)
        if command[:2] == ["systemctl", "--user"]:
            if command[2] == "is-active":
                return completed("active\n" if self.active else "inactive\n", 0 if self.active else 3)
            return completed()
        raise AssertionError(f"unexpected command {command}")

    def detect_bot(self, _cli):
        if isinstance(self.bot, Exception):
            raise self.bot
        return self.bot

    def detect_user(self, _cli):
        if isinstance(self.user, Exception):
            raise self.user
        return self.user

    def create_chat(self, _cli, name, owner):
        self.created.append((name, owner))
        return f"oc_new{len(self.created)}"

    def chat_info(self, _cli, chat_id):
        if chat_id not in self.chats:
            raise LarkError("not in chat", 232011)
        return self.chats[chat_id]

    def env(self, sandbox_ok=True):
        return cli.Env(
            which=self.which,
            run=self.run,
            detect_bot=self.detect_bot,
            detect_user=self.detect_user,
            create_chat=self.create_chat,
            chat_info=self.chat_info,
            sandbox_probe=lambda: sandbox_ok,
            home=self.home,
            path_env=f"{self.bin}:{self.nvm}:relative:/usr/bin:{self.bin}",
            out=self.output.append,
        )


class CliCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"
        self.home.mkdir()
        home_env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        home_env.start()
        self.addCleanup(home_env.stop)
        self.repo = self.home / "projects" / "repo"
        self.repo.mkdir(parents=True)
        self.config = self.home / ".config" / "feishu-codex-bridge" / "config.json"
        self.fake = FakeSystem(self.home)
        self.stderr = io.StringIO()

    def cli(self, *argv, sandbox_ok=True):
        with contextlib.redirect_stderr(self.stderr):
            return cli.run_cli(["--log-level", "ERROR", "--config", str(self.config), *argv], self.fake.env(sandbox_ok))

    def write_config(self, raw):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps(raw))

    def read_config(self):
        return json.loads(self.config.read_text())

    @property
    def printed(self):
        return "\n".join(self.fake.output)


class AddTests(CliCase):
    def test_add_creates_group_and_minimal_config(self):
        self.assertEqual(self.cli("add", str(self.repo)), 0)
        self.assertEqual(self.fake.created, [("Agent · repo", "ou_owner")])
        self.assertEqual(
            self.read_config(), {"owners": ["ou_owner"], "folders": [{"path": "~/projects/repo", "chat_id": "oc_new1"}]}
        )
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertIn("在群里 @机器人 发消息即可", self.printed)
        self.assertIn("feishu-bridge install-service", self.printed)
        config = load_config(self.config, which=lambda _n: None, sandbox_probe=lambda: True)
        self.assertEqual(config.bindings[0].chat_id, "oc_new1")

    def test_add_appends_and_refuses_duplicates(self):
        other = self.home / "other"
        other.mkdir()
        self.write_config(
            {"bot_open_id": "ou_bot", "owners": ["ou_boss"], "folders": [{"path": str(other), "chat_id": "oc_a"}]}
        )
        self.assertEqual(self.cli("add", str(self.repo), "--name", "My Repo"), 0)
        self.assertEqual(self.fake.created, [("My Repo", "ou_boss")])
        raw = self.read_config()
        self.assertEqual(raw["bot_open_id"], "ou_bot")
        self.assertEqual([f["chat_id"] for f in raw["folders"]], ["oc_a", "oc_new1"])
        before = self.config.read_text()
        self.assertEqual(self.cli("add", str(self.repo)), 1)
        self.assertIn("已经绑定", self.stderr.getvalue())
        third = self.home / "third"
        third.mkdir()
        self.assertEqual(self.cli("add", str(third), "--chat-id", "oc_a"), 1)
        self.assertEqual(self.config.read_text(), before)
        self.assertEqual(len(self.fake.created), 1)

    def test_project_creator_creates_group_and_appends_config(self):
        other = self.home / "other"
        other.mkdir()
        self.write_config({"owners": ["ou_boss"], "folders": [{"path": str(other), "chat_id": "oc_a"}]})
        config = load_config(self.config, which=lambda *_a, **_k: None, sandbox_probe=lambda: True)
        create = cli.project_creator(config, self.config, self.fake.env())
        self.assertEqual(create(self.repo, "Agent · repo", "ou_boss"), "oc_new1")
        self.assertEqual(self.fake.created, [("Agent · repo", "ou_boss")])
        self.assertEqual(self.read_config()["folders"][-1], {"path": "~/projects/repo", "chat_id": "oc_new1"})
        with self.assertRaisesRegex(RuntimeError, "群已建好（oc_new2）.*feishu-bridge add"):
            create(self.repo, "again", "ou_boss")

    def test_add_with_chat_id_does_not_create_group(self):
        self.assertEqual(self.cli("add", str(self.repo), "--chat-id", "oc_given"), 0)
        self.assertEqual(self.fake.created, [])
        self.assertEqual(self.read_config()["folders"], [{"path": "~/projects/repo", "chat_id": "oc_given"}])
        self.assertEqual(self.read_config()["owners"], ["ou_owner"])
        self.assertEqual(self.cli("add", str(self.home), "--chat-id", "bad"), 1)

    def test_add_without_owner_or_lark_cli_fails_cleanly(self):
        self.fake.user = LarkError("lark-cli 没有登录用户身份（运行 lark-cli auth login）")
        self.assertEqual(self.cli("add", str(self.repo)), 1)
        self.assertIn("auth login", self.stderr.getvalue())
        self.assertFalse(self.config.exists())
        del self.fake.installed["lark-cli"]
        self.assertEqual(self.cli("add", str(self.repo)), 1)
        self.assertIn("找不到 lark-cli", self.stderr.getvalue())

    def test_add_rejects_missing_folder_and_broken_config(self):
        self.assertEqual(self.cli("add", str(self.home / "nope")), 1)
        self.write_config({"folders": "oops"})
        self.assertEqual(self.cli("add", str(self.repo)), 1)
        self.assertIn("现有配置有误", self.stderr.getvalue())
        self.assertEqual(self.fake.created, [])


class InstallServiceTests(CliCase):
    def setUp(self):
        super().setUp()
        self.write_config({"folders": [{"path": str(self.repo), "chat_id": "oc_a"}]})
        self.unit = self.home / ".config" / "systemd" / "user" / "feishu-codex-bridge.service"

    def test_dry_run_prints_unit_and_writes_nothing(self):
        self.assertEqual(self.cli("install-service", "--dry-run"), 0)
        self.assertFalse(self.unit.exists())
        text = self.printed
        self.assertIn(f"ExecStart={sys.executable} -m feishu_bridge --config {self.config} run", text)
        self.assertIn(f"Environment=PATH={self.fake.bin}:{self.fake.nvm}:/usr/bin\n", text)
        for line in (
            "Environment=PYTHONUNBUFFERED=1",
            "Restart=always",
            "RestartSec=5",
            "TimeoutStopSec=45",
            "KillMode=control-group",
            "UMask=0077",
            "WantedBy=default.target",
        ):
            self.assertIn(line, text)
        root = setup.source_root()
        self.assertIn(f"WorkingDirectory={root or self.home}", text)
        self.assertEqual([c for c in self.fake.commands if c[0] == "systemctl"], [])

    def test_install_writes_unit_and_starts(self):
        self.assertEqual(self.cli("install-service"), 0)
        self.assertTrue(self.unit.is_file())
        systemctl = [c[2:] for c in self.fake.commands if c[0] == "systemctl"]
        self.assertEqual(
            systemctl,
            [["daemon-reload"], ["is-active", "--quiet", setup.UNIT_NAME], ["enable", "--now", setup.UNIT_NAME]],
        )

    def test_reinstall_backs_up_and_restarts_active_service(self):
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text("[Service]\nExecStart=/usr/bin/env python3 -m feishu_bridge run\n")
        self.fake.active = True
        self.assertEqual(self.cli("install-service"), 0)
        self.assertIn("ExecStart=/usr/bin/env python3", self.unit.with_name(self.unit.name + ".bak").read_text())
        systemctl = [c[2:] for c in self.fake.commands if c[0] == "systemctl"]
        self.assertEqual(systemctl[-2:], [["enable", setup.UNIT_NAME], ["restart", setup.UNIT_NAME]])
        self.assertIn("服务已重启", self.printed)

    def test_no_start_only_writes(self):
        self.assertEqual(self.cli("install-service", "--no-start"), 0)
        self.assertTrue(self.unit.is_file())
        self.assertEqual([c for c in self.fake.commands if c[0] == "systemctl"], [])

    def test_missing_config(self):
        self.config.unlink()
        self.assertEqual(self.cli("install-service", "--dry-run"), 1)
        self.assertIn("feishu-bridge add", self.stderr.getvalue())


class UnitRenderingTests(unittest.TestCase):
    def test_escaping_and_parsing_round_trip(self):
        text = setup.render_unit(
            python="/opt/py 3/bin/python",
            config_path=Path("/home/u/my config/c%1.json"),
            working_dir=Path("/home/u"),
            path_env="/a b:/usr/bin:/usr/bin:rel",
        )
        self.assertIn(
            'ExecStart="/opt/py 3/bin/python" -m feishu_bridge --config "/home/u/my config/c%%1.json" run', text
        )
        self.assertIn('Environment="PATH=/a b:/usr/bin"', text)
        self.assertEqual(setup.unit_environment(text)["PATH"], "/a b:/usr/bin")
        self.assertEqual(setup.unit_config_path(text, Path("/home/u")), Path("/home/u/my config/c%1.json"))

    def test_parses_legacy_unit(self):
        legacy = (
            "[Service]\nExecStart=/usr/bin/env python3 -m feishu_bridge --config %h/.config/x/config.json run\n"
            "Environment=PYTHONUNBUFFERED=1\n"
        )
        self.assertNotIn("PATH", setup.unit_environment(legacy))
        self.assertEqual(setup.unit_config_path(legacy, Path("/home/u")), Path("/home/u/.config/x/config.json"))

    def test_template_matches_generated_unit_settings(self):
        template = (Path(__file__).resolve().parent.parent / "systemd" / setup.UNIT_NAME).read_text()
        generated = setup.render_unit(python="/p", config_path=Path("/c"), working_dir=Path("/w"), path_env="/usr/bin")

        def settings(text):
            keep = ("Restart", "RestartSec", "TimeoutStopSec", "KillMode", "UMask", "Type", "WantedBy", "After")
            return {line for line in text.splitlines() if line.split("=", 1)[0] in keep}

        self.assertEqual(settings(template), settings(generated))


class DashboardCommandTests(CliCase):
    def setUp(self):
        super().setUp()
        self.write_config({"bot_open_id": "ou_bot", "folders": [{"path": str(self.repo), "chat_id": "oc_a"}]})
        self.fake.lark = FakeLarkCli()
        self.db = self.home / ".local" / "state" / "feishu-codex-bridge" / "bridge.sqlite3"
        store = Store(self.db)
        store.save_session(Session("oc_a:om_root", str(self.repo), "oc_a", "om_root", "thread-1", agent="claude"))
        store.close()

    def test_creates_the_base_saves_it_in_the_config_and_fills_it(self):
        self.assertEqual(self.cli("dashboard", "--name", "我的看板"), 0)
        self.assertEqual(
            self.read_config()["dashboard"],
            {
                "base_token": "base_new",
                "topics_table": "tbl_topics",
                "runs_table": "tbl_runs",
                "url": "https://example.feishu.cn/base/base_new",
            },
        )
        self.assertIn("已创建看板：https://example.feishu.cn/base/base_new", self.printed)
        self.assertIn("已写入 1 个话题、0 次运行", self.printed)
        row = self.fake.lark.rows("tbl_topics", "会话")["oc_a:om_root"]
        self.assertEqual(row["本地继续"], f"cd {self.repo} && claude --resume thread-1")

        self.fake.output.clear()
        self.assertEqual(self.cli("dashboard"), 0)  # again: the same Base, nothing new to write
        self.assertIn("已有看板", self.printed)
        self.assertIn("已写入 0 个话题、0 次运行", self.printed)
        self.assertEqual(len(self.fake.lark.named("+base-create")), 1)

    def test_a_running_bridge_is_left_to_sync(self):
        import fcntl

        with open(str(self.db) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.cli("dashboard"), 0)
        self.assertIn("重启服务后开始同步", self.printed)
        self.assertEqual(self.fake.lark.named("+record-batch-create"), [])

    def test_a_failed_create_leaves_the_config_alone(self):
        self.fake.lark.failing.add("+base-create")
        self.assertEqual(self.cli("dashboard"), 1)
        self.assertIn("创建多维表格失败", self.stderr.getvalue())
        self.assertNotIn("dashboard", self.read_config())


class CheckTests(CliCase):
    def setUp(self):
        super().setUp()
        self.write_config({"bot_open_id": "ou_bot", "folders": [{"path": str(self.repo), "chat_id": "oc_a"}]})
        self.fake.chats["oc_a"] = {"name": "Repo", "chat_mode": "topic"}

    def test_all_good(self):
        self.assertEqual(self.cli("check"), 0)
        text = self.printed
        self.assertIn("✓ lark-cli：lark-cli 1.2.3", text)
        self.assertIn("✓ 机器人：ou_bot（与配置一致）", text)
        self.assertIn("✓ 主人：ou_owner（lark-cli 登录用户，启动时自动设置）", text)
        self.assertIn("✓ Claude Code（claude）：claude 1.2.3，默认", text)
        self.assertIn("· Cursor Agent（cursor-agent）：未安装（可选）", text)
        self.assertIn(f"✓ {self.repo} → 群「Repo」", text)
        self.assertIn("✓ 沙箱：可用（自动检测）", text)
        self.assertIn("· 后台服务未安装", text)
        self.assertIn("一切就绪", text)
        self.assertNotIn("✗", text)

    def test_flags_and_dashboard(self):
        self.assertEqual(self.cli("check"), 0)
        self.assertIn("· 标记：关闭", self.printed)
        self.assertIn("· 看板：未建（feishu-bridge dashboard", self.printed)
        raw = self.read_config()
        raw.update(flag_topics=True, dashboard={"base_token": "b", "topics_table": "t", "runs_table": "r", "url": "U"})
        self.write_config(raw)
        self.fake.lark = FakeLarkCli()
        self.fake.output.clear()
        self.assertEqual(self.cli("check"), 0)
        self.assertIn("✓ 标记：开启", self.printed)
        self.assertIn("✓ 看板：U（bridge 运行时自动更新）", self.printed)
        probe = self.fake.lark.named("+flag-create")[0]
        self.assertIn("--dry-run", probe)
        self.fake.lark.failing.update({"+flag-create", "+base-get"})
        self.fake.output.clear()
        self.assertEqual(self.cli("check"), 1)
        self.assertIn(
            '✗ 标记：lark-cli 用户不能打标记（+flag-create broke）→ lark-cli auth login --scope "im:feed.flag:write"',
            self.printed,
        )
        self.assertIn("✗ 看板：lark-cli 用户打不开配置的多维表格", self.printed)

    def test_doctor_alias_and_failures(self):
        del self.fake.installed["lark-cli"]
        self.assertEqual(self.cli("doctor"), 1)
        self.assertIn("✗ 找不到 lark-cli（lark-cli）", self.printed)

    def test_bot_mismatch_and_missing_chat(self):
        self.fake.bot = "ou_other"
        self.fake.chats.clear()
        self.assertEqual(self.cli("check"), 1)
        self.assertIn("与 lark-cli 的机器人", self.printed)
        self.assertIn("机器人看不到这个群", self.printed)

    def test_no_owner_warns_readonly(self):
        self.fake.user = LarkError("not logged in")
        self.assertEqual(self.cli("check"), 0)
        self.assertIn("! 没有主人：所有人只读", self.printed)

    def test_required_agent_missing_and_sandbox_off(self):
        self.write_config(
            {
                "default_profile": "cursor",
                "disable_agent_sandbox": True,
                "folders": [{"path": str(self.repo), "chat_id": "oc_a"}],
            }
        )
        self.assertEqual(self.cli("check", sandbox_ok=False), 1)
        self.assertIn("✗ Cursor Agent（cursor-agent）：未找到，默认", self.printed)
        self.assertIn("沙箱：已在配置中关闭（本机 bwrap 也不可用）", self.printed)

    def test_approvals_with_unusable_socket_fails(self):
        db = Path(self.temp.name) / "state" / "bridge.sqlite3"
        db.parent.mkdir()
        db.with_name("bridge.approval.sock").write_text("not a socket")
        raw = {"approvals": True, "db_path": str(db), "folders": [{"path": str(self.repo), "chat_id": "oc_a"}]}
        self.write_config(raw)
        self.assertEqual(self.cli("check"), 1)
        self.assertIn("✗ 审批服务无法启动，主人的 Claude 任务将以只读运行：路径已存在且不是套接字", self.printed)
        db.with_name("bridge.approval.sock").unlink()
        self.fake.output.clear()
        self.assertEqual(self.cli("check"), 0)
        self.assertIn("· 审批：开启", self.printed)
        self.assertIn("最多等 10m00s", self.printed)

    def test_sandbox_forced_on_but_broken_fails(self):
        self.write_config({"disable_agent_sandbox": False, "folders": [{"path": str(self.repo), "chat_id": "oc_a"}]})
        self.assertEqual(self.cli("check", sandbox_ok=False), 1)
        self.assertIn("✗ 沙箱：配置要求开启", self.printed)

    def test_warns_when_service_path_lacks_cli_dirs(self):
        unit = setup.unit_file(self.home)
        unit.parent.mkdir(parents=True)
        unit.write_text(f"[Service]\nExecStart=/usr/bin/env python3 -m feishu_bridge --config {self.config} run\n")
        self.assertEqual(self.cli("check"), 0)
        self.assertIn("! 后台服务可能找不到：lark-cli（~/.nvm/bin）、claude（~/bin）、codex（~/bin）", self.printed)
        self.assertIn("可以运行了（1 条提醒）", self.printed)

    def test_installed_service_with_path_is_ok(self):
        unit = setup.unit_file(self.home)
        unit.parent.mkdir(parents=True)
        unit.write_text(
            setup.render_unit(
                python="/p", config_path=self.config, working_dir=self.home, path_env=f"{self.fake.bin}:/usr/bin"
            )
        )
        self.fake.active = True
        self.cli("check")
        # lark-cli lives in ~/.nvm/bin, which this unit's PATH lacks; node too.
        self.assertIn("lark-cli（~/.nvm/bin）", self.printed)
        self.assertNotIn("claude（~/bin）", self.printed)

    def test_broken_config(self):
        self.write_config({"folders": []})
        self.assertEqual(self.cli("check"), 1)
        self.assertIn("✗ 配置有误", self.printed)
        self.config.unlink()
        self.assertEqual(self.cli("check"), 1)
        self.assertIn("配置文件不存在", self.printed)


class RunTests(CliCase):
    def setUp(self):
        super().setUp()
        self.write_config({"folders": [{"path": str(self.repo), "chat_id": "oc_a"}]})

    def load(self):
        return load_config(self.config, which=lambda _n: None, sandbox_probe=lambda: True)

    def test_finalize_fills_bot_and_owner(self):
        config = cli.finalize_config(self.load(), self.fake.env())
        self.assertEqual(config.bot_open_id, "ou_bot")
        self.assertEqual(config.write_senders, frozenset({"ou_owner"}))

    def test_finalize_keeps_configured_values(self):
        self.write_config(
            {"bot_open_id": "ou_cfg", "owners": ["ou_me"], "folders": [{"path": str(self.repo), "chat_id": "oc_a"}]}
        )
        self.fake.bot = self.fake.user = AssertionError("must not detect")
        config = cli.finalize_config(self.load(), self.fake.env())
        self.assertEqual((config.bot_open_id, config.write_senders), ("ou_cfg", frozenset({"ou_me"})))

    def test_finalize_errors(self):
        self.fake.bot = LarkError("no bot")
        with self.assertRaisesRegex(cli.CliError, "lark-cli auth status"):
            cli.finalize_config(self.load(), self.fake.env())
        self.fake.bot = "ou_bot"
        self.fake.user = LarkError("not logged in")
        with self.assertLogs("feishu_bridge.cli", "WARNING") as logs:
            config = cli.finalize_config(self.load(), self.fake.env())
        self.assertEqual(config.write_senders, frozenset())
        self.assertIn("所有人只读", logs.output[0])

    def test_run_without_lark_cli_explains_fix(self):
        del self.fake.installed["lark-cli"]
        self.assertEqual(self.cli("run"), 1)
        self.assertIn("feishu-bridge install-service", self.stderr.getvalue())
        self.assertIn('"lark_cli"', self.stderr.getvalue())

    def test_approval_broker_only_when_enabled_and_failure_is_soft(self):
        config = self.load()
        self.assertIsNone(cli.start_approvals(config))
        self.write_config({"approvals": True, "folders": [{"path": str(self.repo), "chat_id": "oc_a"}]})
        config = self.load()

        class Broken:
            def __init__(self, *_args, **_kwargs):
                raise OSError("socket in use")

        with (
            mock.patch("feishu_bridge.approval.ApprovalBroker", Broken),
            self.assertLogs("feishu_bridge.cli", "WARNING"),
        ):
            self.assertIsNone(cli.start_approvals(config))

        started = []

        class Broker:
            def __init__(self, socket_path, timeout_seconds=600):
                self.socket_path = socket_path
                self.timeout_seconds = timeout_seconds

            def start(self):
                started.append((self.socket_path, self.timeout_seconds))

        with mock.patch("feishu_bridge.approval.ApprovalBroker", Broker):
            broker = cli.start_approvals(config)
        self.assertEqual(started, [(config.db_path.with_name(config.db_path.stem + ".approval.sock"), 600)])
        self.assertIsInstance(broker, Broker)

    def test_broker_failure_message_says_readonly(self):
        self.write_config({"approvals": True, "folders": [{"path": str(self.repo), "chat_id": "oc_a"}]})

        class Broken:
            def __init__(self, *_args, **_kwargs):
                raise OSError("boom")

        with mock.patch("feishu_bridge.approval.ApprovalBroker", Broken), self.assertLogs("feishu_bridge.cli") as logs:
            cli.start_approvals(self.load())
        self.assertIn("审批服务不可用，主人的 Claude 任务将以只读运行：boom", logs.output[0])

    def test_approval_socket_and_timeout_derivation(self):
        base = self.load()
        for name, db in (("a", "/x/one.sqlite3"), ("b", "/x/two.sqlite3")):
            with self.subTest(name=name):
                config = replace(base, db_path=Path(db))
                self.assertEqual(cli.approval_socket_path(config), Path(db).with_suffix(".approval.sock"))
        for idle, expected in ((None, 600), (3600, 600), (300, 270), (60, 60), (10, 60)):
            with self.subTest(idle=idle):
                self.assertEqual(cli.approval_timeout(replace(base, idle_timeout_seconds=idle)), expected)

    def test_approval_socket_problems(self):
        folder = Path(self.temp.name)
        self.assertEqual(cli.approval_socket_problem(folder / "ok.sock"), "")
        self.assertIn("过长", cli.approval_socket_problem(folder / ("x" * 120 + ".sock")))
        regular = folder / "file.sock"
        regular.write_text("")
        self.assertIn("不是套接字", cli.approval_socket_problem(regular))

    def test_parser_commands(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["doctor"]).command, "doctor")
        args = parser.parse_args(["add", "~/x", "--chat-id", "oc_1", "--name", "N"])
        self.assertEqual((args.path, args.chat_id, args.name), ("~/x", "oc_1", "N"))
        args = parser.parse_args(["install-service", "--no-start", "--dry-run"])
        self.assertTrue(args.no_start and args.dry_run)
        self.assertEqual(parser.parse_args(["run"]).config, "~/.config/feishu-codex-bridge/config.json")


if __name__ == "__main__":
    unittest.main()


class ApprovalsWantedTests(unittest.TestCase):
    def test_member_docs_start_the_approval_broker(self) -> None:
        from types import SimpleNamespace

        from feishu_bridge.cli import approvals_wanted
        from feishu_bridge.config import FolderBinding

        folder = Path("/repo")
        plain = FolderBinding(folder, "oc_a", frozenset())
        self.assertFalse(approvals_wanted(SimpleNamespace(approvals=False, bindings=(plain,))))
        docs = FolderBinding(folder, "oc_b", frozenset(), member_docs=True)
        self.assertTrue(approvals_wanted(SimpleNamespace(approvals=False, bindings=(plain, docs))))
        self.assertTrue(approvals_wanted(SimpleNamespace(approvals=True, bindings=(plain,))))
