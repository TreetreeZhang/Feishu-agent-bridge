"""feishu-bridge: Feishu topic groups drive coding agents (Claude Code, Codex, Cursor) on this machine."""

from __future__ import annotations

import argparse
import dataclasses
import fcntl
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from feishu_bridge import __version__, confine, lark, sandbox, setup
from feishu_bridge.config import (
    DEFAULT_CONFIG_PATH,
    SUPPORTED_AGENTS,
    BridgeConfig,
    load_config,
    read_raw_config,
    unknown_keys,
)

LOGGER = logging.getLogger(__name__)
CONFIG_ERRORS = (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError)
AGENT_LABELS = {"claude": "Claude Code", "codex": "Codex", "cursor": "Cursor Agent"}


class CliError(RuntimeError):
    """A failure with an actionable, user-facing message."""


def lark_missing_message(cli: str) -> str:
    return (
        f'找不到 lark-cli（{cli}）。在配置里写绝对路径，例如 "lark_cli": "/path/to/lark-cli"；'
        "或在能找到它的终端里运行 feishu-bridge install-service，把当前 PATH 写进后台服务。"
    )


@dataclass
class Env:
    """Everything the commands touch outside the process; tests replace the fields."""

    which: Callable[..., str | None] = shutil.which  # which(cmd, path=None)
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run
    detect_bot: Callable[[str], str] = lark.detect_bot_open_id
    detect_user: Callable[[str], str] = lark.detect_user_open_id
    create_chat: Callable[[str, str, str], str] = lark.create_topic_chat
    chat_info: Callable[[str, str], dict] = lark.chat_info
    sandbox_probe: Callable[[], bool] = field(default=lambda: sandbox.bwrap_loopback_works())
    home: Path = field(default_factory=Path.home)
    path_env: str = field(default_factory=lambda: os.environ.get("PATH", ""))
    out: Callable[[str], None] = print


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="feishu-bridge", description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help=f"配置文件（默认 {DEFAULT_CONFIG_PATH}）")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("run", help="接收飞书消息并交给本机的 coding agent")
    subparsers.add_parser("check", aliases=["doctor"], help="逐项检查配置、lark-cli、agent 和后台服务")
    subparsers.add_parser("init-db", help="只创建 SQLite 数据库")
    add = subparsers.add_parser("add", help="把一个目录绑定到飞书话题群（默认自动建群）")
    add.add_argument("path", help="项目目录")
    add.add_argument("--chat-id", default="", help="绑定已有的群（oc_ 开头），不再新建")
    add.add_argument("--name", default="", help="新群的名字（默认“Agent · 目录名”）")
    dashboard = subparsers.add_parser("dashboard", help="在飞书多维表格里汇总所有话题和运行，bridge 运行时自动更新")
    dashboard.add_argument("--name", default="Agent 看板", help="新多维表格的名字（默认“Agent 看板”）")
    dashboard.add_argument("--new", action="store_true", help="已有看板时另建一个，替换配置里的")
    service = subparsers.add_parser("install-service", help="安装并启动 systemd 用户服务")
    service.add_argument("--no-start", action="store_true", help="只写服务文件，不启动")
    service.add_argument("--dry-run", action="store_true", help="只打印服务文件，不写入")
    return parser


def _load(path: str | Path, env: Env) -> BridgeConfig:
    """load_config with errors turned into CliError."""
    if not Path(path).expanduser().is_file():
        raise CliError(f"配置文件不存在：{path} → 先运行 feishu-bridge add <项目目录>")
    try:
        return load_config(path, which=env.which, sandbox_probe=env.sandbox_probe)
    except CONFIG_ERRORS as exc:
        raise CliError(f"配置有误（{path}）：{exc}") from None


# ---------------------------------------------------------------- run


def finalize_config(config: BridgeConfig, env: Env) -> BridgeConfig:
    """Fill what the config may omit: bot_open_id (required) and owners (optional)."""
    updates: dict[str, Any] = {}
    if not config.bot_open_id:
        try:
            updates["bot_open_id"] = env.detect_bot(config.lark_cli)
        except lark.LarkError as exc:
            raise CliError(f"{exc}\n检查 lark-cli 的机器人身份：lark-cli auth status") from None
        LOGGER.info("机器人 open_id：%s（自动检测）", updates["bot_open_id"])
    if not config.write_senders:
        try:
            owner = env.detect_user(config.lark_cli)
        except lark.LarkError as exc:
            LOGGER.warning("没有主人：所有人只读（%s；可在配置里写 owners）", exc)
        else:
            updates["write_senders"] = frozenset({owner})
            LOGGER.info("主人：%s（lark-cli 登录用户，自动检测）", owner)
    return dataclasses.replace(config, **updates) if updates else config


def approvals_wanted(config: BridgeConfig) -> bool:
    """Some folder uses approvals, or lets members edit documents (an owner's document needs an owner's /ok)."""
    return any(
        binding.member_docs or (config.approvals if binding.approvals is None else binding.approvals)
        for binding in config.bindings
    )


def approval_socket_path(config: BridgeConfig) -> Path:
    """Next to the database and named after it, so instances with different databases never share a socket."""
    return config.db_path.with_name(config.db_path.stem + ".approval.sock")


def approval_timeout(config: BridgeConfig) -> float:
    """How long a request waits for /ok; shorter than the idle timeout so a waiting run is never idle-killed."""
    idle = config.idle_timeout_seconds
    return 600 if idle is None else min(600, max(60, idle - 30))


def approval_socket_problem(path: Path) -> str:
    """Why the broker could not bind `path` ("" when it can)."""
    size = len(os.fsencode(str(path)))
    if size > 107:
        return f"套接字路径过长（{size} 字节，上限 107）：{path}"
    if path.is_symlink() or path.exists():
        if not stat.S_ISSOCK(os.lstat(path).st_mode):
            return f"路径已存在且不是套接字：{path}"
    return ""


def start_approvals(config: BridgeConfig) -> Any:
    """Start the approval broker when some folder uses approvals.

    On failure the broker is None and the bridge runs owners' Claude tasks read-only (fails closed).
    """
    if not approvals_wanted(config):
        return None
    try:
        from feishu_bridge.approval import ApprovalBroker

        broker = ApprovalBroker(approval_socket_path(config), timeout_seconds=approval_timeout(config))
        broker.start()
    except Exception as exc:  # noqa: BLE001 - the bridge must still start
        LOGGER.warning("审批服务不可用，主人的 Claude 任务将以只读运行：%s", exc)
        return None
    LOGGER.info("审批已开启")
    return broker


def project_creator(config: BridgeConfig, config_path: Path, env: Env) -> Callable[[Path, str, str], str]:
    """`/new` in Feishu: create a topic group inviting `owner`, then record the folder in the config file."""

    def create(folder: Path, name: str, owner: str) -> str:
        try:
            chat_id = env.create_chat(config.lark_cli, name, owner)
        except lark.LarkError as exc:
            raise RuntimeError(f"建群失败：{exc}") from None
        try:
            setup.append_folder(config_path, folder, chat_id, home=env.home)
        except (OSError, ValueError, setup.SetupError) as exc:
            raise RuntimeError(
                f"群已建好（{chat_id}），但写配置失败：{exc}；"
                f"可在终端执行 feishu-bridge add {folder} --chat-id {chat_id} 补上"
            ) from None
        return chat_id

    return create


def command_run(args: argparse.Namespace, env: Env) -> int:
    config = _load(args.config, env)
    for key in unknown_keys(read_raw_config(args.config)):
        LOGGER.warning("配置中有未知字段（已忽略）：%s", key)
    if not env.which(config.lark_cli):
        raise CliError(lark_missing_message(config.lark_cli))
    config = finalize_config(config, env)
    from feishu_bridge.bridge import Bridge
    from feishu_bridge.dashboard import DashboardSync
    from feishu_bridge.events import consume_events
    from feishu_bridge.runners import build_runners
    from feishu_bridge.runners.scope import memory_scope
    from feishu_bridge.store import Store

    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(config.db_path)
    try:
        with open(str(config.db_path) + ".lock", "a") as instance_lock:
            try:
                fcntl.flock(instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CliError("另一个 bridge 实例正在使用这个数据库") from None
            # Under the lock: it also stops the agent scopes an earlier instance of this service left behind.
            scope, scope_note = memory_scope(config.agent_memory_max)
            (LOGGER.warning if config.agent_memory_max and scope is None else LOGGER.info)(scope_note)
            broker = start_approvals(config)
            try:
                messenger = lark.SubprocessLark(config.lark_cli, config.identity)
                bridge = Bridge(config, store, build_runners(config, scope), messenger, approvals=broker)
                config_path = Path(args.config).expanduser().resolve()
                bridge.project_creator = project_creator(config, config_path, env)
                bridge.watch_config(config_path)  # groups added by `feishu-bridge add` work without a restart
                bridge.flags = topic_flags(config, store, env)
                if config.dashboard is not None:
                    bridge.dashboard = DashboardSync(
                        config.dashboard,
                        config.lark_cli,
                        store,
                        running=bridge.dashboard_running,
                        resume_command=bridge._resume_command,
                    )
                LOGGER.info(
                    "bridge 启动：%d 个文件夹，默认 profile %s，主人 %d 人，沙箱%s，私聊%s，标记%s，看板%s",
                    len(config.bindings),
                    config.default_profile,
                    len(config.write_senders),
                    "关闭" if config.disable_agent_sandbox else "开启",
                    f"开启（{config.direct_path}）" if config.direct_path else "关闭",
                    "开启" if bridge.flags is not None else "关闭",
                    f"开启（{config.dashboard.url or config.dashboard.base_token}）" if config.dashboard else "关闭",
                )
                workers = [worker for worker in (bridge.mirror, bridge.flags, bridge.dashboard) if worker is not None]
                for worker in workers:
                    worker.start()
                try:
                    consume_events(config, bridge)
                finally:
                    for worker in reversed(workers):
                        worker.stop()
            finally:
                if broker is not None:
                    try:
                        broker.stop()
                    except Exception:  # noqa: BLE001
                        LOGGER.warning("审批服务停止失败", exc_info=True)
    finally:
        store.close()
    return 0


def topic_flags(config: BridgeConfig, store: Any, env: Env) -> Any:
    """The 标记 worker for the lark-cli user when `flag_topics` is on; None when off or the user is unknown."""
    if not config.flag_topics:
        return None
    from feishu_bridge.flags import TopicFlags

    try:
        user = env.detect_user(config.lark_cli)
    except lark.LarkError as exc:
        LOGGER.warning("标记：查不到 lark-cli 登录用户，不打标记（%s）", exc)
        return None
    return TopicFlags(config.lark_cli, user, store, run=env.run)


def flag_scope_problem(env: Env, cli: str) -> str:
    """Why the lark-cli user cannot flag topics ("" when they can): a dry run reports a missing scope."""
    args = ["im", "+flag-create", "--message-id", "om_probe", "--flag-type", "feed", "--item-type", "thread"]
    try:
        lark._call(cli, [*args, "--as", "user", "--dry-run", "--format", "json"], run=env.run)
    except lark.LarkError as exc:
        return str(exc)
    return ""


def command_init_db(args: argparse.Namespace, env: Env) -> int:
    from feishu_bridge.store import Store

    config = _load(args.config, env)
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    Store(config.db_path).close()
    env.out(f"已初始化 {config.db_path}")
    return 0


# ---------------------------------------------------------------- check / doctor


class Checklist:
    def __init__(self, out: Callable[[str], None]) -> None:
        self.out = out
        self.failures = 0
        self.warnings = 0

    def ok(self, text: str) -> None:
        self.out(f"✓ {text}")

    def fail(self, text: str) -> None:
        self.failures += 1
        self.out(f"✗ {text}")

    def warn(self, text: str) -> None:
        self.warnings += 1
        self.out(f"! {text}")

    def info(self, text: str) -> None:
        self.out(f"· {text}")


def _version(env: Env, binary: str) -> tuple[bool, str]:
    """(runs, first line of `binary --version`)."""
    try:
        result = env.run([binary, "--version"], text=True, capture_output=True, check=False, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"无法运行：{exc}"
    output = (result.stdout.strip() or result.stderr.strip()).splitlines()
    if result.returncode != 0:
        return False, f"--version 失败（退出码 {result.returncode}）"
    return True, output[0][:80] if output else "（无版本输出）"


def _short(open_id: str) -> str:
    return open_id[:10] + "…" if len(open_id) > 12 else open_id


def _interpreter(path: str) -> str:
    """`X` for scripts starting with `#!/usr/bin/env X` (e.g. node), else ""."""
    try:
        with open(path, "rb") as handle:
            first = handle.readline(200).decode("utf-8", "replace").strip()
    except OSError:
        return ""
    match = re.match(r"#!\s*/usr/bin/env\s+(?:-S\s+)?([\w.+-]+)", first)
    return match.group(1) if match else ""


def _service_state(env: Env) -> str:
    try:
        result = env.run(
            ["systemctl", "--user", "is-active", setup.UNIT_NAME],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip()


def _check_service(checks: Checklist, env: Env, config_path: Path, clis: list[str]) -> None:
    unit = setup.unit_file(env.home)
    if not unit.is_file():
        checks.info("后台服务未安装：feishu-bridge install-service")
        return
    text = unit.read_text(encoding="utf-8", errors="replace")
    unit_config = setup.unit_config_path(text, env.home)
    if unit_config and unit_config.resolve() != config_path:
        checks.warn(f"后台服务用的是另一个配置文件：{unit_config}")
    unit_path = setup.unit_environment(text).get("PATH")
    service_path = unit_path or setup.SYSTEMD_DEFAULT_PATH
    missing: list[str] = []
    for cli in clis:
        found = env.which(cli)
        if not found:
            continue
        if not os.path.isabs(cli) and not env.which(cli, path=service_path):
            missing.append(f"{cli}（{display_path(Path(found).parent, env.home)}）")
            continue
        interpreter = _interpreter(found)
        if interpreter and not env.which(interpreter, path=service_path):
            missing.append(f"{cli} 依赖的 {interpreter}")
    state = _service_state(env)
    status = f"后台服务：{'运行中' if state == 'active' else state or '状态未知'}（{unit}）"
    if missing:
        where = "服务文件里的 PATH" if unit_path else "服务文件没有设置 PATH，开机自启时只有系统默认 PATH"
        checks.info(status)
        checks.warn(
            f"后台服务可能找不到：{'、'.join(missing)}（{where}）→ 运行 feishu-bridge install-service 重新生成，"
            "会写入当前 PATH"
        )
    elif state == "active":
        checks.ok(status)
    else:
        checks.info(status)


def command_check(args: argparse.Namespace, env: Env) -> int:
    checks = Checklist(env.out)
    config_path = Path(args.config).expanduser().resolve()
    if not config_path.is_file():
        checks.fail(f"配置文件不存在：{config_path} → feishu-bridge add <项目目录>")
        return 1
    try:
        raw = read_raw_config(config_path)
        config = load_config(config_path, which=env.which, sandbox_probe=env.sandbox_probe)
    except CONFIG_ERRORS as exc:
        checks.fail(f"配置有误：{exc}")
        return 1
    checks.ok(f"配置：{config_path}")
    for key in unknown_keys(raw):
        checks.warn(f"未知字段（已忽略）：{key}")

    lark_path = env.which(config.lark_cli)
    if lark_path:
        runs, version = _version(env, config.lark_cli)
        (checks.ok if runs else checks.fail)(f"lark-cli：{version}（{lark_path}）")
    else:
        checks.fail(lark_missing_message(config.lark_cli))

    if lark_path:
        try:
            bot = env.detect_bot(config.lark_cli)
        except lark.LarkError as exc:
            (checks.warn if config.bot_open_id else checks.fail)(f"无法检测机器人身份：{exc}")
        else:
            if not config.bot_open_id:
                checks.ok(f"机器人：{_short(bot)}（自动检测）")
            elif bot == config.bot_open_id:
                checks.ok(f"机器人：{_short(bot)}（与配置一致）")
            else:
                configured = _short(config.bot_open_id)
                checks.fail(f"配置的 bot_open_id {configured} 与 lark-cli 的机器人 {_short(bot)} 不一致")

    owner = ""  # the lark-cli user, who becomes the owner at startup when none is configured
    if config.write_senders:
        checks.ok(f"主人：{len(config.write_senders)} 人（{', '.join(sorted(map(_short, config.write_senders)))}）")
    else:
        if lark_path:
            try:
                owner = env.detect_user(config.lark_cli)
            except lark.LarkError:
                owner = ""
        if owner:
            checks.ok(f"主人：{_short(owner)}（lark-cli 登录用户，启动时自动设置）")
        else:
            checks.warn("没有主人：所有人只读（在配置里写 owners，或 lark-cli auth login）")

    default = config.profile(config.default_profile)
    declared = raw.get("agent_profiles", raw.get("api_profiles")) or {}
    required = {default.agent} | {config.profile(str(name).strip()).agent for name in declared}
    agent_paths: list[str] = []
    for agent in SUPPORTED_AGENTS:
        cli = config.agent_cli(agent)
        found = env.which(cli)
        label = f"{AGENT_LABELS[agent]}（{cli}）"
        tag = "，默认" if agent == default.agent else ""
        if found:
            agent_paths.append(cli)
            runs, version = _version(env, cli)
            report = checks.ok if runs else checks.fail if agent in required else checks.warn
            report(f"{label}：{version}{tag}")
        elif agent in required:
            checks.fail(f"{label}：未找到{tag}，配置的 profile 需要它")
        else:
            checks.info(f"{label}：未安装（可选）")
    model = f"，模型 {default.model}" if default.model else ""
    checks.info(f"默认 profile：{default.name}（{default.agent}{model}）；话题里 /use 切换")
    if config.direct_path is None:
        checks.info('私聊：关闭（配置 "direct_messages": {"path": "<目录>"} 后，主人可以直接私聊机器人派任务）')
    elif config.write_senders or owner:
        checks.ok(f"私聊：开启，主人私聊机器人的任务在 {config.direct_path} 运行，其他人的私聊不处理")
    else:
        checks.warn(f"私聊：已配置 {config.direct_path}，但没有主人，所以没人能用")
    if config.auto_bind is None:
        checks.info('自动接入群：关闭（配置 "auto_bind": {} 后，机器人被拉进群就自动绑定一个新目录）')
    elif config.write_senders or owner:
        checks.ok(
            f"自动接入群：开启，主人拉机器人进群即绑定 {config.auto_bind.root} 下的新目录；"
            "其他人拉的先私聊主人确认；机器人被移出群时解除绑定（目录保留）"
        )
    else:
        checks.warn("自动接入群：已开启，但没有主人，所以没人能确认新群")
    if config.agent_memory_max is None:
        checks.info('每次运行内存上限：未设置（配置 "agent_memory_max": "60%" 后，超出上限只影响那一次运行）')
    elif env.which("systemd-run"):
        checks.ok(f"每次运行内存上限：{config.agent_memory_max}（以 systemd 用户服务运行时生效）")
    else:
        checks.warn(f"每次运行内存上限：已配置 {config.agent_memory_max}，但找不到 systemd-run，不会生效")

    def lookup(chat_id: str) -> dict | lark.LarkError:
        try:
            return env.chat_info(config.lark_cli, chat_id)
        except lark.LarkError as exc:
            return exc

    chats: list[dict | lark.LarkError] = []
    if lark_path:
        with ThreadPoolExecutor(max_workers=8) as pool:  # one network round trip per group
            chats = list(pool.map(lookup, [binding.chat_id for binding in config.bindings]))
    for index, binding in enumerate(config.bindings):
        if not lark_path:
            checks.info(f"{binding.path} → {binding.chat_id}")
            continue
        info = chats[index]
        if isinstance(info, lark.LarkError):
            checks.fail(f"{binding.path} → {binding.chat_id}：机器人看不到这个群（{info}）")
            continue
        name = info.get("name") or binding.chat_id
        if info.get("chat_mode") not in (None, "", "topic"):
            checks.warn(f"{binding.path} → 群「{name}」不是话题群；建议用话题群，每个话题一个会话")
        else:
            checks.ok(f"{binding.path} → 群「{name}」")

    setting = raw.get("disable_agent_sandbox", "auto")
    works = env.sandbox_probe()
    readonly_note = "非主人只能用 Claude（工具级只读），他们对 Codex/Cursor 的请求会被拒绝"
    if not config.disable_agent_sandbox and works:
        auto = "（自动检测）" if setting in (None, "auto") else ""
        checks.ok(f"沙箱：可用{auto}。非主人的 Codex/Cursor 任务在只读沙箱里运行")
    elif not config.disable_agent_sandbox:
        checks.fail(
            "沙箱：配置要求开启，但 bwrap 无法在本机创建网络命名空间，Codex/Cursor 只读任务会失败 → "
            '把 disable_agent_sandbox 改为 "auto" 或删除该项'
        )
    elif setting in (None, "auto"):
        checks.info(f"沙箱：本机 bwrap 不可用，已自动关闭。{readonly_note}")
    else:
        hint = '本机 bwrap 可用，可改为 "auto"' if works else "本机 bwrap 也不可用"
        checks.info(f"沙箱：已在配置中关闭（{hint}）。{readonly_note}")
    reason = confine.unavailable()
    if reason:
        checks.info(f"附件：非主人的 Claude 任务只能用编辑工具改本话题的附件，不能在里面跑命令（{reason}）")
    else:
        checks.ok("附件：非主人的 Claude 任务可以改本话题的附件，命令由 Landlock 限制在附件目录内")
    if approvals_wanted(config):
        problem = approval_socket_problem(approval_socket_path(config))
        if problem:
            checks.fail(f"审批服务无法启动，主人的 Claude 任务将以只读运行：{problem}")
        else:
            wait = lark.format_duration(approval_timeout(config))
            owner_runs = any(
                config.approvals if binding.approvals is None else binding.approvals for binding in config.bindings
            )
            who = "主人的 Claude 任务遇到需要权限的操作" if owner_runs else "成员修改主人的飞书文档"
            checks.info(f"审批：开启。{who}会先在话题里请求 /ok（最多等 {wait}）")
        docs = [str(binding.path) for binding in config.bindings if binding.member_docs]
        if docs:
            checks.info(f"成员文档：{', '.join(docs)} 的其他成员可读飞书文档、改自己的文档（以机器人身份）")
    if config.agent_timeout_seconds:
        checks.info(f"任务时限：{config.agent_timeout_seconds}s")
    if not config.flag_topics:
        checks.info('标记：关闭（配置 "flag_topics": true 后，你发起的任务结束时，话题进入飞书的「标记」列表）')
    elif lark_path and (problem := flag_scope_problem(env, config.lark_cli)):
        checks.fail(f'标记：lark-cli 用户不能打标记（{problem}）→ lark-cli auth login --scope "im:feed.flag:write"')
    else:
        checks.ok("标记：开启。你发起的任务结束时，话题进入飞书的「标记」列表；你在话题里再发消息就移出")
    if config.dashboard is None:
        checks.info("看板：未建（feishu-bridge dashboard 在飞书多维表格里汇总所有话题和运行）")
    elif lark_path:
        target = config.dashboard
        try:
            probe = ["base", "+base-get", "--base-token", target.base_token, "--as", "user", "--format", "json"]
            lark._call(config.lark_cli, probe, run=env.run)
        except lark.LarkError as exc:
            checks.fail(f"看板：lark-cli 用户打不开配置的多维表格（{exc}）→ feishu-bridge dashboard --new")
        else:
            checks.ok(f"看板：{target.url or target.base_token}（bridge 运行时自动更新）")

    _check_service(checks, env, config_path, [config.lark_cli, *agent_paths])
    checks.info(f"数据库：{config.db_path}")
    if checks.failures:
        env.out(f"\n{checks.failures} 项需要处理。")
        return 1
    env.out(f"\n可以运行了（{checks.warnings} 条提醒）。" if checks.warnings else "\n一切就绪。")
    return 0


# ---------------------------------------------------------------- dashboard


def command_dashboard(args: argparse.Namespace, env: Env) -> int:
    from feishu_bridge.dashboard import DashboardSync, create_dashboard
    from feishu_bridge.runners import build_runners
    from feishu_bridge.store import Store

    config = _load(args.config, env)
    if not env.which(config.lark_cli):
        raise CliError(lark_missing_message(config.lark_cli))
    config_path = Path(args.config).expanduser().resolve()
    target, created = config.dashboard, False
    if target is None or args.new:
        try:
            target = create_dashboard(config.lark_cli, args.name, run=env.run, out=env.out)
        except lark.LarkError as exc:
            raise CliError(f"创建多维表格失败：{exc}\n检查 lark-cli 的用户身份：lark-cli auth status") from None
        raw = read_raw_config(config_path)
        raw["dashboard"] = {
            "base_token": target.base_token,
            "topics_table": target.topics_table,
            "runs_table": target.runs_table,
            "url": target.url,
        }
        write_config(config_path, raw)
        created = True
        env.out(f"已创建看板：{target.url or target.base_token}（已写入配置）")
    else:
        env.out(f"已有看板：{target.url or target.base_token}（--new 另建一个）")
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(config.db_path)
    try:
        with open(str(config.db_path) + ".lock", "a") as instance_lock:
            try:
                fcntl.flock(instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:  # the running bridge owns the rows; two writers would duplicate them
                if created:
                    env.out(f"bridge 正在运行：重启服务后开始同步（systemctl --user restart {setup.UNIT_NAME}）")
                else:
                    env.out("bridge 正在运行，看板由它自动更新")
                return 0
            runners = build_runners(config)

            def resume(agent: str, folder: Path, thread_id: str) -> str:
                runner = runners.get(agent)
                return runner.resume_command(folder, thread_id) if runner is not None else ""

            try:
                topics, runs = DashboardSync(target, config.lark_cli, store, resume_command=resume, run=env.run).sync()
            except lark.LarkError as exc:
                raise CliError(f"写入多维表格失败：{exc}") from None
            env.out(f"已写入 {topics} 个话题、{runs} 次运行；之后 bridge 运行时自动更新")
    finally:
        store.close()
    return 0


# ---------------------------------------------------------------- add


display_path = setup.display_path
write_config = setup.write_config


def command_add(args: argparse.Namespace, env: Env) -> int:
    folder = Path(args.path).expanduser().resolve()
    if not folder.is_dir():
        raise CliError(f"目录不存在：{folder}")
    config_path = Path(args.config).expanduser().resolve()
    raw: dict[str, Any] = {}
    if config_path.exists():
        try:
            raw = read_raw_config(config_path)
            load_config(config_path, which=lambda *_args, **_kwargs: None, sandbox_probe=lambda: True)
        except CONFIG_ERRORS as exc:
            raise CliError(f"现有配置有误，先修好再添加：{exc}") from None
    folders = raw.get("folders") or []
    chat_id = args.chat_id.strip()
    if chat_id and not chat_id.startswith("oc_"):
        raise CliError("--chat-id 应该是 oc_ 开头的群 ID")
    problem = setup.duplicate_folder(folders, folder, chat_id)
    if problem:
        raise CliError(problem)

    lark_cli = str(raw.get("lark_cli") or "lark-cli")
    owners = [str(value) for value in (raw.get("owners") or raw.get("write_senders") or [])]
    owner = owners[0] if owners else ""
    if not chat_id:
        if not env.which(lark_cli):
            raise CliError(lark_missing_message(lark_cli))
        if not owner:
            try:
                owner = env.detect_user(lark_cli)
            except lark.LarkError as exc:
                raise CliError(f"需要知道把谁拉进新群：{exc}；或用 --chat-id 绑定已有的群") from None
        name = args.name.strip() or f"Agent · {folder.name}"
        try:
            chat_id = env.create_chat(lark_cli, name, owner)
        except lark.LarkError as exc:
            raise CliError(f"建群失败：{exc}") from None
        env.out(f"✓ 已创建话题群「{name}」：{chat_id}")
    elif not owner and not config_path.exists() and env.which(lark_cli):
        try:
            owner = env.detect_user(lark_cli)
        except lark.LarkError:
            owner = ""

    entry = {"path": display_path(folder, env.home), "chat_id": chat_id}
    if config_path.exists():
        raw["folders"] = [*folders, entry]
    else:
        raw = {"owners": [owner], "folders": [entry]} if owner else {"folders": [entry]}
    try:
        write_config(config_path, raw)
    except OSError as exc:
        raise CliError(f"写配置失败（群已建好，可用 --chat-id {chat_id} 重试）：{exc}") from None
    env.out(f"✓ 已写入 {config_path}：{entry['path']} → {chat_id}")
    env.out("下一步：在群里 @机器人 发消息即可。")
    env.out("需要后台运行：feishu-bridge install-service（服务已在运行时几秒内自动加载新群，不用重启）")
    return 0


# ---------------------------------------------------------------- install-service


def command_install_service(args: argparse.Namespace, env: Env) -> int:
    config_path = Path(args.config).expanduser().resolve()
    config = _load(config_path, env)
    if not env.which(config.lark_cli):
        env.out(f"! 当前 PATH 里也找不到 lark-cli（{config.lark_cli}）；服务会启动失败。")
    try:
        setup.install_service(
            config_path,
            start=not args.no_start,
            dry_run=args.dry_run,
            home=env.home,
            path_env=env.path_env,
            run=env.run,
            out=env.out,
        )
    except setup.SetupError as exc:
        raise CliError(str(exc)) from None
    return 0


COMMANDS: dict[str, Callable[[argparse.Namespace, Env], int]] = {
    "run": command_run,
    "check": command_check,
    "doctor": command_check,
    "init-db": command_init_db,
    "add": command_add,
    "dashboard": command_dashboard,
    "install-service": command_install_service,
}


def run_cli(argv: list[str] | None = None, env: Env | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    env = env or Env()
    try:
        return COMMANDS[args.command](args, env)
    except CliError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> None:
    code = run_cli(argv)
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
