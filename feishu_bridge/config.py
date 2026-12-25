"""Configuration loading and validation.

A complete config can be as small as ``{"folders": [{"path": "~/repo", "chat_id": "oc_xxx"}]}``;
everything else has a default, is detected at startup (bot/owner open_ids, installed agents,
sandbox support) or is a legacy key that keeps working.
"""

from __future__ import annotations

import json
import math
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from feishu_bridge import sandbox

SUPPORTED_AGENTS = ("claude", "codex", "cursor")
# BridgeConfig attribute holding each agent's executable; also the detection order for default_profile.
AGENT_CLI_FIELDS = {"claude": "claude_cli", "codex": "codex_cli", "cursor": "cursor_cli"}
DEFAULT_CONFIG_PATH = "~/.config/feishu-codex-bridge/config.json"
DEFAULT_DB_PATH = "~/.local/state/feishu-codex-bridge/bridge.sqlite3"

KNOWN_KEYS = frozenset(
    {
        "folders",
        "owners",
        "write_senders",
        "bot_open_id",
        "default_profile",
        "agent_profiles",
        "api_profiles",
        "approvals",
        "flag_topics",
        "dashboard",
        "lark_cli",
        "claude_cli",
        "codex_cli",
        "cursor_cli",
        "identity",
        "event_key",
        "event_timeout",
        "restart_delay_seconds",
        "agent_timeout_seconds",
        "codex_timeout_seconds",
        "idle_timeout_seconds",
        "agent_memory_max",
        "stream_update_interval_seconds",
        "max_concurrent_tasks",
        "max_pending_events",
        "disable_agent_sandbox",
        "db_path",
        "defaults",
        "codex_sessions_dir",
        "claude_projects_dir",
        "sync_poll_seconds",
        "direct_messages",
        "auto_bind",
    }
)
FOLDER_KEYS = frozenset(
    {"path", "chat_id", "allowed_senders", "approvals", "member_docs", "profile", "writers", "bots"}
)
# In folders[].writers: every member the chat admits may write. In folders[].bots: every bot in the chat.
ALL_MEMBERS = "*"
DIRECT_KEYS = frozenset({"path"})
DASHBOARD_KEYS = frozenset({"base_token", "topics_table", "runs_table", "url"})
AUTO_BIND_KEYS = frozenset({"root", "folder"})
DEFAULT_AUTO_BIND_ROOT = "~/bridge-workspaces"


@dataclass(frozen=True)
class FolderBinding:
    path: Path
    chat_id: str
    allowed_senders: frozenset[str]
    approvals: bool | None = None  # None: use BridgeConfig.approvals
    direct: bool = False  # an owner's private chat with the bot, in the direct_messages folder (not in folders[])
    # Non-owners' (read-only) Claude runs also get Feishu document tools: read, and edit their own documents.
    member_docs: bool = False
    # Non-owners whose runs in this chat may write, like an owner's; owner-only commands stay owner-only.
    # ALL_MEMBERS ("*") makes every admitted sender a writer.
    writers: frozenset[str] = frozenset()
    profile: str = ""  # profile of this chat's new topics; empty: BridgeConfig.default_profile
    # Other bots (open_ids, or ALL_MEMBERS) whose messages that @-mention this bot are answered like a member's.
    bots: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AgentProfile:
    """A named combination of coding agent and model."""

    name: str
    agent: str = "codex"
    model: str = ""
    model_provider: str = ""


BUILTIN_PROFILES = tuple(AgentProfile(agent, agent) for agent in SUPPORTED_AGENTS)


@dataclass(frozen=True)
class DashboardTarget:
    """The Feishu Base the bridge mirrors its topics and runs into (written by `feishu-bridge dashboard`)."""

    base_token: str
    topics_table: str
    runs_table: str
    url: str = ""


@dataclass(frozen=True)
class AutoBind:
    """Groups the bot is added to bind themselves (`"auto_bind"`): a new folder under `root` each.

    `folder` holds the other folders[] options their entries get, e.g. (("member_docs", True),).
    """

    root: Path
    folder: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class BridgeConfig:
    lark_cli: str
    codex_cli: str
    cursor_cli: str
    identity: str
    event_key: str
    event_timeout: str
    restart_delay_seconds: float
    agent_timeout_seconds: int | None
    codex_args: tuple[str, ...]
    db_path: Path
    bindings: tuple[FolderBinding, ...]
    bot_open_id: str = ""
    write_senders: frozenset[str] = frozenset()  # owners (JSON key "owners", legacy "write_senders")
    stream_update_interval_seconds: float = 0.8
    max_concurrent_tasks: int = 4
    profiles: tuple[AgentProfile, ...] = ()
    default_profile: str = ""
    disable_agent_sandbox: bool = False
    max_pending_events: int = 256
    codex_sessions_dir: Path = Path("~/.codex/sessions")
    sync_poll_seconds: float = 2.0
    claude_cli: str = "claude"
    idle_timeout_seconds: int | None = 3600  # kill a run after this long without agent output
    approvals: bool = False  # owners' Claude runs ask before permission-requiring actions
    claude_projects_dir: Path = Path("~/.claude/projects")
    # Owners' private chats with the bot run in this folder (JSON "direct_messages": {"path": ...}); None: off.
    direct_path: Path | None = None
    # Memory limit of each agent run, as systemd MemoryMax ("36G", "60%"); None: no limit of its own.
    agent_memory_max: str | None = None
    # Flag a topic in the lark-cli user's Feishu 标记 list when a run they started ends; their next message clears it.
    flag_topics: bool = False
    dashboard: DashboardTarget | None = None  # None: no Base mirror
    # Bind groups the bot is added to (by an owner, or another member once an owner agrees); None: off.
    auto_bind: AutoBind | None = None

    def profile(self, name: str) -> AgentProfile:
        for profile in self.profiles:
            if profile.name == name:
                return profile
        known = ", ".join(profile.name for profile in self.profiles) or "（未配置）"
        raise ValueError(f"未知 profile：{name}；可用 profile：{known}")

    def agent_cli(self, agent: str) -> str:
        return str(getattr(self, AGENT_CLI_FIELDS[agent]))


def _expand_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


def _string(raw: dict, key: str, default: str) -> str:
    value = raw.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ValueError(f"{key} 必须是字符串")
    return str(value).strip() or default


def _number(
    raw: dict,
    keys: tuple[str, ...],
    default: float | None,
    *,
    integer: bool = False,
    low: float | None = None,
    high: float | None = None,
    positive: bool = False,
    nullable: bool = False,
) -> Any:
    """Read the first present key of `keys` (aliases) as a bounded number."""
    key = next((name for name in keys if name in raw), keys[0])
    value = raw.get(key, default)
    if value is None:
        if nullable:
            return None
        raise ValueError(f"{key} 不能为 null")
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{key} 必须是数字")
    if not math.isfinite(value):
        raise ValueError(f"{key} 必须是有限数字")
    if integer:
        if value != int(value):
            raise ValueError(f"{key} 必须是整数")
        value = int(value)
    else:
        value = float(value)
    if positive and value <= 0:
        raise ValueError(f"{key} 必须大于 0" + ("，或为 null" if nullable else ""))
    too_low = low is not None and value < low
    too_high = high is not None and value > high
    if too_low or too_high:
        if high is None:
            raise ValueError(f"{key} 必须 ≥ {low}" + ("，或为 null" if nullable else ""))
        raise ValueError(f"{key} 必须在 {low} 到 {high} 之间")
    return value


def _optional_bool(value: Any, name: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise ValueError(f"{name} 必须是 true 或 false")


def _id_list(value: Any, name: str) -> frozenset[str]:
    if value is None:
        return frozenset()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} 必须是 open_id 字符串列表")
    return frozenset(item.strip() for item in value if item.strip())


def _parse_bindings(raw: dict) -> tuple[FolderBinding, ...]:
    folders = raw.get("folders")
    if not isinstance(folders, list) or not folders:
        raise ValueError('配置至少需要一个文件夹：{"folders": [{"path": "~/repo", "chat_id": "oc_xxx"}]}')
    profile_names = {profile.name for profile in _parse_profiles(raw)}
    bindings: list[FolderBinding] = []
    for index, item in enumerate(folders):
        where = f"folders[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where} 必须是对象，包含 path 和 chat_id")
        if not isinstance(item.get("path"), str) or not item["path"].strip():
            raise ValueError(f"{where} 缺少 path")
        folder_path = _expand_path(item["path"].strip())
        if not folder_path.is_dir():
            raise ValueError(f"{where} 目录不存在：{folder_path}")
        chat_id = str(item.get("chat_id") or "").strip()
        if not chat_id:
            raise ValueError(f"{where} 缺少 chat_id（{folder_path}）；可用 feishu-bridge add 自动建群")
        allowed = _id_list(item.get("allowed_senders"), f"{where}.allowed_senders")
        writers = _id_list(item.get("writers"), f"{where}.writers")
        profile = item.get("profile")
        if profile is not None and not isinstance(profile, str):
            raise ValueError(f"{where}.profile 必须是 profile 名称")
        profile = (profile or "").strip()
        if profile and profile not in profile_names:
            raise ValueError(f"{where}.profile 未定义：{profile}")
        bindings.append(
            FolderBinding(
                path=folder_path,
                chat_id=chat_id,
                # Writers are always admitted; ALL_MEMBERS admits nobody new, it only lets the admitted write.
                allowed_senders=allowed | (writers - {ALL_MEMBERS}) if allowed else allowed,
                approvals=_optional_bool(item.get("approvals"), f"{where}.approvals"),
                member_docs=bool(_optional_bool(item.get("member_docs"), f"{where}.member_docs")),
                writers=writers,
                profile=profile,
                bots=_id_list(item.get("bots"), f"{where}.bots"),
            )
        )
    seen: set[str] = set()
    for binding in bindings:
        if binding.chat_id in seen:
            raise ValueError(f"chat_id 重复：{binding.chat_id}")
        seen.add(binding.chat_id)
    return tuple(bindings)


MEMORY_MAX_PATTERN = re.compile(r"(\d+(?:\.\d+)?)([KMGT]?|%)")
MEMORY_MAX_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}
MEMORY_MAX_MINIMUM = 256 << 20  # less than any agent CLI needs to start


def _parse_memory_max(raw: dict) -> str | None:
    """`agent_memory_max`: a size like "36G" or a share of RAM like "60%"; null or absent: off."""
    value = raw.get("agent_memory_max")
    if value is None:
        return None
    match = MEMORY_MAX_PATTERN.fullmatch(value.strip().upper()) if isinstance(value, str) else None
    if match is not None:
        number, unit = float(match[1]), match[2]
        if (1 <= number <= 100) if unit == "%" else number * MEMORY_MAX_UNITS[unit] >= MEMORY_MAX_MINIMUM:
            return match[0]
    raise ValueError('agent_memory_max 必须是 "36G" 这样的大小（至少 256M）或 "60%" 这样的内存占比（1%–100%）')


def _parse_direct(raw: dict) -> Path | None:
    """The folder of owners' private chats with the bot, from `"direct_messages": {"path": ...}`; None when off."""
    value = raw.get("direct_messages")
    if value is None or value is False:
        return None
    if not isinstance(value, dict):
        raise ValueError('direct_messages 必须是对象，例如 {"path": "~/feishu-scratch"}')
    path = str(value.get("path") or "").strip()
    if not path:
        raise ValueError("direct_messages.path 不能为空：私聊任务在这个目录里运行")
    folder = _expand_path(path)
    if not folder.is_dir():
        raise ValueError(f"direct_messages 目录不存在：{folder}")
    return folder


def _parse_auto_bind(raw: dict) -> AutoBind | None:
    """`"auto_bind": {"root": "~/bridge-workspaces", "folder": {...}}` (or true for the defaults); None when off."""
    value = raw.get("auto_bind")
    if value is None or value is False:
        return None
    if value is True:
        value = {}
    if not isinstance(value, dict):
        raise ValueError('auto_bind 必须是对象，例如 {"root": "~/bridge-workspaces"}')
    root = value.get("root", DEFAULT_AUTO_BIND_ROOT)
    if not isinstance(root, str) or not root.strip():
        raise ValueError("auto_bind.root 必须是目录路径：新群的工作目录建在它下面")
    root_path = _expand_path(root.strip())
    if root_path.exists() and not root_path.is_dir():
        raise ValueError(f"auto_bind.root 不是目录：{root_path}")
    folder = {} if value.get("folder") is None else value["folder"]
    if not isinstance(folder, dict):
        raise ValueError('auto_bind.folder 必须是对象：新群 folders[] 条目的其他字段，例如 {"member_docs": true}')
    if {"path", "chat_id"} & folder.keys():
        raise ValueError("auto_bind.folder 不能写 path 或 chat_id：它们由新群决定")
    # The same checks as a folders[] entry (id lists, profile names, ...), on a stand-in entry.
    try:
        _parse_bindings({**raw, "folders": [{**folder, "path": "/", "chat_id": "oc_auto_bind"}]})
    except ValueError as exc:
        raise ValueError(str(exc).replace("folders[0]", "auto_bind.folder")) from None
    return AutoBind(root_path, tuple(folder.items()))


def _parse_dashboard(raw: dict) -> DashboardTarget | None:
    """`"dashboard": {"base_token", "topics_table", "runs_table"}`, as `feishu-bridge dashboard` writes it."""
    value = raw.get("dashboard")
    if value is None or value is False:
        return None
    if not isinstance(value, dict):
        raise ValueError("dashboard 必须是对象：运行 feishu-bridge dashboard 自动生成")
    fields = {key: str(value.get(key) or "").strip() for key in ("base_token", "topics_table", "runs_table", "url")}
    missing = [key for key in ("base_token", "topics_table", "runs_table") if not fields[key]]
    if missing:
        raise ValueError(f"dashboard 缺少 {', '.join(missing)}：运行 feishu-bridge dashboard 重新生成")
    return DashboardTarget(**fields)


def _parse_profiles(raw: dict) -> tuple[AgentProfile, ...]:
    """Built-in claude/codex/cursor profiles, overridden or extended by the user's profiles."""
    # api_profiles is the pre-0.2 name; agent_profiles wins when both are present.
    raw_profiles = raw.get("agent_profiles", raw.get("api_profiles"))
    if raw_profiles is None:
        raw_profiles = {}
    if not isinstance(raw_profiles, dict):
        raise ValueError("agent_profiles 必须是对象")
    user: dict[str, AgentProfile] = {}
    for name, value in raw_profiles.items():
        profile_name = str(name).strip()
        if not profile_name:
            raise ValueError("profile 名称不能为空")
        if not isinstance(value, dict):
            raise ValueError(f"profile {profile_name} 必须是对象")
        # A profile named after an agent defaults to that agent; other profiles default to codex (pre-0.3).
        fallback_agent = profile_name if profile_name in SUPPORTED_AGENTS else "codex"
        agent = str(value.get("agent") or fallback_agent).strip() or fallback_agent
        if agent not in SUPPORTED_AGENTS:
            supported = ", ".join(SUPPORTED_AGENTS)
            raise ValueError(f"profile {profile_name}：不支持的 agent {agent!r}；可选：{supported}")
        model = str(value.get("model") or "").strip()
        model_provider = str(value.get("model_provider") or "").strip()
        if model_provider and agent != "codex":
            raise ValueError(f"profile {profile_name}：model_provider 只适用于 codex")
        user[profile_name] = AgentProfile(profile_name, agent, model, model_provider)
    builtins = [user.pop(profile.name, profile) for profile in BUILTIN_PROFILES]
    return (*builtins, *user.values())


def detect_default_agent(clis: dict[str, str], which: Callable[[str], str | None] = shutil.which) -> str:
    """First agent (claude, codex, cursor) whose CLI is installed; claude when none is."""
    for agent in SUPPORTED_AGENTS:
        if which(clis[agent]):
            return agent
    return SUPPORTED_AGENTS[0]


def _parse_sandbox(raw: dict, probe: Callable[[], bool] | None) -> bool:
    value = raw.get("disable_agent_sandbox", "auto")
    if value is None or value == "auto":
        works = (probe or sandbox.bwrap_loopback_works)()
        return not works
    if not isinstance(value, bool):
        raise ValueError('disable_agent_sandbox 必须是 true、false 或 "auto"')
    return value


def unknown_keys(raw: dict) -> list[str]:
    """Top-level and folder keys this version does not know (likely typos)."""
    unknown = [key for key in raw if key not in KNOWN_KEYS and not str(key).startswith(("_", "$"))]
    for index, item in enumerate(raw.get("folders") or []):
        if isinstance(item, dict):
            unknown.extend(f"folders[{index}].{key}" for key in item if key not in FOLDER_KEYS)
    direct = raw.get("direct_messages")
    if isinstance(direct, dict):
        unknown.extend(f"direct_messages.{key}" for key in direct if key not in DIRECT_KEYS)
    dashboard = raw.get("dashboard")
    if isinstance(dashboard, dict):
        unknown.extend(f"dashboard.{key}" for key in dashboard if key not in DASHBOARD_KEYS)
    auto_bind = raw.get("auto_bind")
    if isinstance(auto_bind, dict):
        unknown.extend(f"auto_bind.{key}" for key in auto_bind if key not in AUTO_BIND_KEYS)
        folder = auto_bind.get("folder")
        if isinstance(folder, dict):
            unknown.extend(f"auto_bind.folder.{key}" for key in folder if key not in FOLDER_KEYS)
    return unknown


def load_bindings(path: str | Path) -> tuple[FolderBinding, ...]:
    """Only the folders[] of the config file (what a running bridge re-reads when the file changes)."""
    return _parse_bindings(read_raw_config(path))


def read_raw_config(path: str | Path) -> dict:
    config_path = _expand_path(str(path))
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("配置文件必须是 JSON 对象")
    return raw


def load_config(
    path: str | Path,
    *,
    which: Callable[[str], str | None] = shutil.which,
    sandbox_probe: Callable[[], bool] | None = None,
) -> BridgeConfig:
    """Load and validate the config.

    `which` locates agent CLIs when default_profile is not set; `sandbox_probe` decides
    disable_agent_sandbox="auto" (default: sandbox.bwrap_loopback_works). Both are injectable for tests.
    bot_open_id and owners may stay empty here; `feishu-bridge run` fills them by detection.
    """
    raw = read_raw_config(path)
    defaults = raw.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ValueError("defaults 必须是对象")
    bindings = _parse_bindings(raw)
    identity = _string(raw, "identity", "bot")
    if identity != "bot":
        raise ValueError("identity 必须是 bot（编辑消息需要机器人身份）")
    bot_open_id = _string(raw, "bot_open_id", "")
    if bot_open_id and not bot_open_id.startswith("ou_"):
        raise ValueError("bot_open_id 必须是机器人的 open_id（ou_ 开头）；删掉该项即可自动检测")
    owners = _id_list(raw.get("owners"), "owners") | _id_list(raw.get("write_senders"), "write_senders")
    interval = _number(raw, ("stream_update_interval_seconds",), 0.8, low=0.5, high=60)
    max_concurrent_tasks = _number(raw, ("max_concurrent_tasks",), 4, integer=True, low=1, high=32)
    agent_timeout = _number(
        raw, ("agent_timeout_seconds", "codex_timeout_seconds"), None, integer=True, positive=True, nullable=True
    )
    idle_timeout = _number(raw, ("idle_timeout_seconds",), 3600, integer=True, positive=True, nullable=True)
    restart_delay = _number(raw, ("restart_delay_seconds",), 3, positive=True)
    max_pending = _number(raw, ("max_pending_events",), 256, integer=True, low=1, high=10000)
    sync_poll = _number(raw, ("sync_poll_seconds",), 2, low=0.5, high=60)
    approvals = _optional_bool(raw.get("approvals"), "approvals") or False
    clis = {
        "claude": _string(raw, "claude_cli", "claude"),
        "codex": _string(raw, "codex_cli", "codex"),
        "cursor": _string(raw, "cursor_cli", "cursor-agent"),
    }
    profiles = _parse_profiles(raw)
    default_profile = _string(raw, "default_profile", "")
    if default_profile and default_profile not in {profile.name for profile in profiles}:
        raise ValueError(f"default_profile 未定义：{default_profile}")
    if not default_profile:
        default_profile = detect_default_agent(clis, which)
    codex_args = defaults.get("codex_args") or []
    if not isinstance(codex_args, list):
        raise ValueError("defaults.codex_args 必须是列表")
    return BridgeConfig(
        lark_cli=_string(raw, "lark_cli", "lark-cli"),
        codex_cli=clis["codex"],
        cursor_cli=clis["cursor"],
        identity=identity,
        event_key=_string(raw, "event_key", "im.message.receive_v1"),
        event_timeout=_string(raw, "event_timeout", "20m"),
        restart_delay_seconds=restart_delay,
        agent_timeout_seconds=agent_timeout,
        codex_args=tuple(str(value) for value in codex_args),
        db_path=_expand_path(_string(raw, "db_path", DEFAULT_DB_PATH)),
        bindings=bindings,
        bot_open_id=bot_open_id,
        write_senders=owners,
        stream_update_interval_seconds=interval,
        max_concurrent_tasks=max_concurrent_tasks,
        profiles=profiles,
        default_profile=default_profile,
        disable_agent_sandbox=_parse_sandbox(raw, sandbox_probe),
        max_pending_events=max_pending,
        codex_sessions_dir=_expand_path(_string(raw, "codex_sessions_dir", "~/.codex/sessions")),
        sync_poll_seconds=sync_poll,
        claude_cli=clis["claude"],
        idle_timeout_seconds=idle_timeout,
        approvals=approvals,
        claude_projects_dir=_expand_path(_string(raw, "claude_projects_dir", "~/.claude/projects")),
        direct_path=_parse_direct(raw),
        agent_memory_max=_parse_memory_max(raw),
        flag_topics=_optional_bool(raw.get("flag_topics"), "flag_topics") or False,
        dashboard=_parse_dashboard(raw),
        auto_bind=_parse_auto_bind(raw),
    )
