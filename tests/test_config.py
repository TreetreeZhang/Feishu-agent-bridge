"""Configuration parsing and validation."""

import json
import tempfile
import unittest
from pathlib import Path

from feishu_bridge.config import DashboardTarget, detect_default_agent, load_config, unknown_keys


def no_cli(_name):
    return None


class ConfigCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.path = self.folder / "config.json"

    def load(self, raw: dict, *, which=no_cli, sandbox_ok: bool = True, **kwargs):
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        return load_config(self.path, which=which, sandbox_probe=lambda: sandbox_ok, **kwargs)

    def minimal(self, **changes) -> dict:
        return {"folders": [{"path": str(self.folder), "chat_id": "oc_chat"}], **changes}


class MinimalConfigTests(ConfigCase):
    def test_folders_alone_is_a_complete_config(self) -> None:
        config = self.load(self.minimal())
        self.assertEqual(len(config.bindings), 1)
        self.assertEqual(config.bindings[0].path, self.folder.resolve())
        self.assertEqual(config.bindings[0].allowed_senders, frozenset())
        self.assertIsNone(config.bindings[0].approvals)
        self.assertEqual(config.bot_open_id, "")
        self.assertEqual(config.write_senders, frozenset())
        self.assertEqual([p.name for p in config.profiles], ["claude", "codex", "cursor"])
        self.assertEqual([p.agent for p in config.profiles], ["claude", "codex", "cursor"])
        self.assertEqual(config.default_profile, "claude")
        self.assertIsNone(config.agent_timeout_seconds)
        self.assertEqual(config.idle_timeout_seconds, 3600)
        self.assertFalse(config.approvals)
        self.assertEqual(config.claude_cli, "claude")
        self.assertEqual(config.lark_cli, "lark-cli")
        self.assertEqual(config.identity, "bot")
        self.assertFalse(config.disable_agent_sandbox)
        self.assertEqual(config.db_path, Path("~/.local/state/feishu-codex-bridge/bridge.sqlite3").expanduser())
        self.assertEqual(config.claude_projects_dir, Path("~/.claude/projects").expanduser())

    def test_default_profile_is_first_installed_agent(self) -> None:
        installed = {"codex", "cursor-agent"}
        config = self.load(self.minimal(), which=lambda name: f"/bin/{name}" if name in installed else None)
        self.assertEqual(config.default_profile, "codex")
        installed = {"cursor-agent"}
        self.assertEqual(
            self.load(self.minimal(), which=lambda n: n if n in installed else None).default_profile, "cursor"
        )
        self.assertEqual(self.load(self.minimal(), which=no_cli).default_profile, "claude")

    def test_default_detection_uses_configured_cli_names(self) -> None:
        seen = []

        def which(name):
            seen.append(name)
            return name if name == "/opt/claude" else None

        config = self.load(self.minimal(claude_cli="/opt/claude", codex_cli="my-codex"), which=which)
        self.assertEqual(config.default_profile, "claude")
        self.assertEqual(seen, ["/opt/claude"])
        self.assertEqual(
            detect_default_agent({"claude": "a", "codex": "b", "cursor": "c"}, lambda n: n == "c"), "cursor"
        )

    def test_explicit_default_profile_wins_over_detection(self) -> None:
        config = self.load(self.minimal(default_profile="cursor"), which=lambda name: name)
        self.assertEqual(config.default_profile, "cursor")

    def test_folder_options(self) -> None:
        config = self.load(
            {
                "approvals": True,
                "folders": [
                    {"path": str(self.folder), "chat_id": "oc_a", "allowed_senders": ["ou_x"], "approvals": False},
                ],
            }
        )
        self.assertTrue(config.approvals)
        self.assertFalse(config.bindings[0].approvals)
        self.assertEqual(config.bindings[0].allowed_senders, frozenset({"ou_x"}))

    def test_member_docs_per_folder(self) -> None:
        config = self.load({"folders": [{"path": str(self.folder), "chat_id": "oc_a", "member_docs": True}]})
        self.assertTrue(config.bindings[0].member_docs)
        self.assertFalse(self.load(self.minimal()).bindings[0].member_docs)
        with self.assertRaises(ValueError):
            self.load({"folders": [{"path": str(self.folder), "chat_id": "oc_a", "member_docs": "yes"}]})

    def test_folder_profile(self) -> None:
        folder = {"path": str(self.folder), "chat_id": "oc_a", "profile": "astra"}
        config = self.load({"agent_profiles": {"astra": {"agent": "codex", "model": "m"}}, "folders": [folder]})
        self.assertEqual(config.bindings[0].profile, "astra")
        self.assertEqual(self.load({"folders": [{**folder, "profile": "claude"}]}).bindings[0].profile, "claude")
        self.assertEqual(self.load(self.minimal()).bindings[0].profile, "")
        with self.assertRaisesRegex(ValueError, "profile 未定义"):
            self.load({"folders": [folder]})
        with self.assertRaises(ValueError):
            self.load({"folders": [{**folder, "profile": 1}]})

    def test_all_members_writers_admit_nobody_new(self) -> None:
        folders = [{"path": str(self.folder), "chat_id": "oc_a", "writers": ["*"]}]
        self.assertEqual(self.load({"folders": folders}).bindings[0].allowed_senders, frozenset())
        folders[0]["allowed_senders"] = ["ou_x"]
        self.assertEqual(self.load({"folders": folders}).bindings[0].allowed_senders, frozenset({"ou_x"}))

    def test_folder_writers_are_admitted(self) -> None:
        other = self.folder / "other"
        other.mkdir()
        config = self.load(
            {
                "folders": [
                    {"path": str(self.folder), "chat_id": "oc_a", "allowed_senders": ["ou_x"], "writers": ["ou_w"]},
                    {"path": str(other), "chat_id": "oc_b", "writers": ["ou_w"]},
                ],
            }
        )
        restricted, open_chat = config.bindings
        self.assertEqual(restricted.writers, frozenset({"ou_w"}))
        self.assertEqual(restricted.allowed_senders, frozenset({"ou_x", "ou_w"}))  # a writer must get in
        self.assertEqual(open_chat.allowed_senders, frozenset())  # an open chat stays open
        self.assertEqual(unknown_keys(json.loads(self.path.read_text())), [])
        with self.assertRaisesRegex(ValueError, "writers"):
            self.load({"folders": [{"path": str(self.folder), "chat_id": "oc_a", "writers": "ou_w"}]})

    def test_folder_bots(self) -> None:
        folders = [{"path": str(self.folder), "chat_id": "oc_a", "bots": ["*", "ou_b"]}]
        config = self.load({"folders": folders})
        self.assertEqual(config.bindings[0].bots, frozenset({"*", "ou_b"}))
        self.assertEqual(unknown_keys(json.loads(self.path.read_text())), [])
        with self.assertRaisesRegex(ValueError, "bots"):
            self.load({"folders": [{"path": str(self.folder), "chat_id": "oc_a", "bots": "*"}]})


class ProfileTests(ConfigCase):
    def test_load_config_parses_agent_profiles(self) -> None:
        config = self.load(
            self.minimal(
                bot_open_id="ou_bot",
                agent_profiles={"default": {}, "cursor-fast": {"agent": "cursor", "model": "composer-2.5"}},
                default_profile="cursor-fast",
            )
        )
        self.assertEqual(config.profile("cursor-fast").agent, "cursor")
        self.assertEqual(config.profile("default").agent, "codex")  # pre-0.3 default agent
        self.assertEqual(config.default_profile, "cursor-fast")
        self.assertEqual([p.name for p in config.profiles], ["claude", "codex", "cursor", "default", "cursor-fast"])

    def test_user_profile_overrides_builtin_of_same_name(self) -> None:
        config = self.load(self.minimal(agent_profiles={"claude": {"model": "opus"}, "codex": {"model": "gpt-x"}}))
        self.assertEqual(config.profile("claude").agent, "claude")
        self.assertEqual(config.profile("claude").model, "opus")
        self.assertEqual(config.profile("codex").model, "gpt-x")
        self.assertEqual([p.name for p in config.profiles], ["claude", "codex", "cursor"])

    def test_legacy_api_profiles_and_agent_profiles_precedence(self) -> None:
        legacy = self.load(self.minimal(api_profiles={"old": {"agent": "codex", "model": "m"}}))
        self.assertEqual(legacy.profile("old").model, "m")
        both = self.load(self.minimal(api_profiles={"old": {}}, agent_profiles={"new": {}}))
        self.assertEqual({p.name for p in both.profiles}, {"claude", "codex", "cursor", "new"})

    def test_claude_profile_and_model_provider_rules(self) -> None:
        config = self.load(self.minimal(agent_profiles={"fast": {"agent": "claude", "model": "haiku"}}))
        self.assertEqual(config.profile("fast").agent, "claude")
        for bad in ({"agent": "cursor", "model_provider": "x"}, {"agent": "claude", "model_provider": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.load(self.minimal(agent_profiles={"bad": bad}))
        with self.assertRaises(ValueError):
            self.load(self.minimal(agent_profiles={"bad": {"agent": "gemini"}}))

    def test_users_real_config_shape_keeps_default_profile(self) -> None:
        real = {
            "lark_cli": "lark-cli",
            "codex_cli": "codex",
            "cursor_cli": "cursor-agent",
            "identity": "bot",
            "bot_open_id": "ou_bot",
            "event_key": "im.message.receive_v1",
            "event_timeout": "20m",
            "restart_delay_seconds": 3,
            "agent_timeout_seconds": None,
            "stream_update_interval_seconds": 0.8,
            "max_concurrent_tasks": 4,
            "disable_agent_sandbox": True,
            "default_profile": "default",
            "agent_profiles": {
                "default": {"agent": "codex"},
                "custom": {"agent": "codex", "model_provider": "custom", "model": "gpt-x"},
                "cursor": {"agent": "cursor"},
            },
            "write_senders": ["ou_owner"],
            "db_path": "~/.local/state/feishu-codex-bridge/bridge.sqlite3",
            "defaults": {"codex_args": ["--skip-git-repo-check"]},
            "folders": [{"path": str(self.folder), "chat_id": "oc_chat"}],
        }
        config = self.load(real, which=lambda name: name, sandbox_ok=False)
        self.assertEqual(config.default_profile, "default")
        self.assertEqual(config.profile("default").agent, "codex")
        self.assertEqual(config.profile("custom").model_provider, "custom")
        self.assertEqual(config.write_senders, frozenset({"ou_owner"}))
        self.assertTrue(config.disable_agent_sandbox)
        self.assertIsNone(config.agent_timeout_seconds)
        self.assertEqual(config.codex_args, ("--skip-git-repo-check",))
        self.assertEqual(config.bot_open_id, "ou_bot")
        self.assertIn("claude", {p.name for p in config.profiles})


class LegacyAndOwnerTests(ConfigCase):
    def test_direct_messages(self) -> None:
        self.assertIsNone(self.load(self.minimal()).direct_path)
        self.assertIsNone(self.load(self.minimal(direct_messages=None)).direct_path)
        scratch = self.folder / "scratch"
        scratch.mkdir()
        config = self.load(self.minimal(direct_messages={"path": str(scratch)}))
        self.assertEqual(config.direct_path, scratch.resolve())
        self.assertEqual(len(config.bindings), 1)  # not a folder binding
        for value, message in (
            ("~/scratch", "必须是对象"),
            ({}, "不能为空"),
            ({"path": str(self.folder / "missing")}, "目录不存在"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                self.load(self.minimal(direct_messages=value))
        raw = self.minimal(direct_messages={"path": str(scratch), "profle": "quick"})
        self.assertEqual(unknown_keys(raw), ["direct_messages.profle"])

    def test_flag_topics_and_dashboard(self) -> None:
        config = self.load(self.minimal())
        self.assertEqual((config.flag_topics, config.dashboard), (False, None))
        dashboard = {"base_token": "bas", "topics_table": "tbl1", "runs_table": "tbl2", "url": "https://x"}
        config = self.load(self.minimal(flag_topics=True, dashboard=dashboard))
        self.assertTrue(config.flag_topics)
        self.assertEqual(config.dashboard, DashboardTarget("bas", "tbl1", "tbl2", "https://x"))
        for value, message in (("bas", "必须是对象"), ({"base_token": "bas"}, "缺少 topics_table, runs_table")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                self.load(self.minimal(dashboard=value))
        with self.assertRaisesRegex(ValueError, "flag_topics"):
            self.load(self.minimal(flag_topics="yes"))
        self.assertEqual(unknown_keys(self.minimal(dashboard={**dashboard, "tabel": "x"})), ["dashboard.tabel"])

    def test_owners_and_legacy_write_senders(self) -> None:
        self.assertEqual(self.load(self.minimal(owners=["ou_a"])).write_senders, frozenset({"ou_a"}))
        self.assertEqual(self.load(self.minimal(write_senders=["ou_b"])).write_senders, frozenset({"ou_b"}))
        both = self.load(self.minimal(owners=["ou_a"], write_senders=["ou_b"]))
        self.assertEqual(both.write_senders, frozenset({"ou_a", "ou_b"}))

    def test_legacy_timeout_key(self) -> None:
        self.assertEqual(self.load(self.minimal(codex_timeout_seconds=600)).agent_timeout_seconds, 600)
        config = self.load(self.minimal(agent_timeout_seconds=1200, codex_timeout_seconds=600))
        self.assertEqual(config.agent_timeout_seconds, 1200)
        self.assertIsNone(self.load(self.minimal(idle_timeout_seconds=None)).idle_timeout_seconds)

    def test_unknown_keys_are_reported_not_fatal(self) -> None:
        raw = self.minimal(folder=[], _comment="x")
        raw["folders"][0]["chatid"] = "oops"
        self.load(raw)  # loads fine; the CLI reports the keys
        self.assertEqual(unknown_keys(raw), ["folder", "folders[0].chatid"])


class SandboxTests(ConfigCase):
    def test_auto_follows_probe(self) -> None:
        self.assertFalse(self.load(self.minimal(), sandbox_ok=True).disable_agent_sandbox)
        self.assertTrue(self.load(self.minimal(), sandbox_ok=False).disable_agent_sandbox)
        self.assertTrue(self.load(self.minimal(disable_agent_sandbox="auto"), sandbox_ok=False).disable_agent_sandbox)
        self.assertTrue(self.load(self.minimal(disable_agent_sandbox=None), sandbox_ok=False).disable_agent_sandbox)

    def test_explicit_value_skips_probe(self) -> None:
        def probe():
            raise AssertionError("probe must not run")

        for value in (True, False):
            self.path.write_text(json.dumps(self.minimal(disable_agent_sandbox=value)))
            config = load_config(self.path, which=no_cli, sandbox_probe=probe)
            self.assertIs(config.disable_agent_sandbox, value)


class ValidationTests(ConfigCase):
    def test_invalid_config_types_and_duplicates_rejected(self) -> None:
        base = {"bot_open_id": "ou_bot", "folders": [{"path": self.temp.name, "chat_id": "oc_chat"}]}
        for changes in (
            {"disable_agent_sandbox": "false"},
            {"agent_timeout_seconds": 0},
            {"idle_timeout_seconds": 0},
            {"restart_delay_seconds": -1},
            {"max_pending_events": 0},
            {"max_concurrent_tasks": 0},
            {"stream_update_interval_seconds": 0.1},
            {"sync_poll_seconds": 100},
            {"agent_timeout_seconds": "900"},
            {"folders": base["folders"] * 2},
            {"folders": []},
            {"folders": [{"chat_id": "oc_x"}]},
            {"folders": [{"path": self.temp.name, "chat_id": ""}]},
            {"folders": [{"path": str(Path(self.temp.name) / "missing"), "chat_id": "oc_x"}]},
            {"folders": [{"path": self.temp.name, "chat_id": "oc_x", "approvals": "yes"}]},
            {"folders": [{"path": self.temp.name, "chat_id": "oc_x", "allowed_senders": "ou_a"}]},
            {"folders": ["~/repo"]},
            {"bot_open_id": "cli_app"},
            {"identity": "user"},
            {"approvals": "yes"},
            {"owners": "ou_a"},
            {"default_profile": "missing"},
            {"agent_profiles": []},
            {"agent_profiles": {"x": "codex"}},
            {"defaults": {"codex_args": "--x"}},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.load({**base, **changes})

    def test_missing_folders_key(self) -> None:
        with self.assertRaises(ValueError):
            self.load({})

    def test_non_object_config(self) -> None:
        self.path.write_text("[]")
        with self.assertRaises(ValueError):
            load_config(self.path, which=no_cli, sandbox_probe=lambda: True)


if __name__ == "__main__":
    unittest.main()
