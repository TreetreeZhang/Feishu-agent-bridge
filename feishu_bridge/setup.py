"""Set-up helpers: register project folders in the config, install the systemd user unit."""

from __future__ import annotations

import getpass
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

UNIT_NAME = "feishu-codex-bridge.service"  # kept from 0.1/0.2 so existing installs are upgraded in place
# PATH a systemd user service gets when the unit does not set one (systemd's built-in default).
SYSTEMD_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class SetupError(RuntimeError):
    pass


def display_path(path: Path, home: Path) -> str:
    try:
        return "~/" + str(path.relative_to(home)) if path != home else "~"
    except ValueError:
        return str(path)


def write_config(path: Path, raw: dict) -> None:
    """Atomically write the config JSON (0600; parent directory 0700 when created)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(temp, mode)
    os.replace(temp, path)


def duplicate_folder(folders: list, folder: Path, chat_id: str) -> str:
    """Why `folder`/`chat_id` cannot be added to the raw `folders` list, or "" when it can."""
    for item in folders:
        if Path(str(item.get("path", ""))).expanduser().resolve() == folder:
            return f"{folder} 已经绑定到 {item.get('chat_id')}"
        if chat_id and item.get("chat_id") == chat_id:
            return f"群 {chat_id} 已经绑定到 {item.get('path')}"
    return ""


def append_folder(
    config_path: Path, folder: Path, chat_id: str, *, home: Path | None = None, options: dict | None = None
) -> dict:
    """Append {"path", "chat_id", **options} to an existing config file; returns the entry written."""
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    folders = raw.get("folders") or []
    problem = duplicate_folder(folders, folder, chat_id)
    if problem:
        raise SetupError(problem)
    entry = {"path": display_path(folder, home or Path.home()), "chat_id": chat_id, **(options or {})}
    raw["folders"] = [*folders, entry]
    write_config(config_path, raw)
    return entry


def remove_folder(config_path: Path, chat_id: str) -> dict | None:
    """Drop the folders[] entry of `chat_id` from the config file; returns it, or None when there was none.

    The folder itself stays on disk. The last entry cannot go: a config needs at least one folder.
    """
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    folders = raw.get("folders") or []
    kept = [item for item in folders if not (isinstance(item, dict) and item.get("chat_id") == chat_id)]
    if len(kept) == len(folders):
        return None
    if not kept:
        raise SetupError("这是配置里唯一的文件夹，不能移除（配置至少需要一个文件夹）")
    raw["folders"] = kept
    write_config(config_path, raw)
    return next(item for item in folders if isinstance(item, dict) and item.get("chat_id") == chat_id)


def update_folder(config_path: Path, chat_id: str, changes: dict) -> dict:
    """Set keys of the folders[] entry of `chat_id` in the config file (a None value removes the key)."""
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    for item in raw.get("folders") or []:
        if isinstance(item, dict) and item.get("chat_id") == chat_id:
            for key, value in changes.items():
                if value is None:
                    item.pop(key, None)
                else:
                    item[key] = value
            write_config(config_path, raw)
            return item
    raise SetupError(f"配置里没有群 {chat_id}")


def source_root() -> Path | None:
    """The checkout this package runs from, so `python -m feishu_bridge` imports this code; None if installed."""
    root = Path(__file__).resolve().parent.parent
    if (root / "pyproject.toml").is_file() and (root / "feishu_bridge" / "__init__.py").is_file():
        return root
    return None


def unit_file(home: Path) -> Path:
    return home / ".config" / "systemd" / "user" / UNIT_NAME


def clean_path(path_env: str) -> str:
    """Absolute, de-duplicated PATH entries in their original order."""
    seen: list[str] = []
    for entry in path_env.split(os.pathsep):
        if entry.startswith("/") and entry not in seen:
            seen.append(entry)
    return os.pathsep.join(seen)


def _specifiers(value: str) -> str:
    return value.replace("%", "%%")


def _exec_arg(value: str) -> str:
    value = _specifiers(value).replace("$", "$$")
    if re.search(r"[\s\"'\\;]", value):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


def _environment(name: str, value: str) -> str:
    assignment = _specifiers(f"{name}={value}")
    if re.search(r"[\s\"'\\]", assignment):
        assignment = '"' + assignment.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"Environment={assignment}"


def render_unit(*, python: str, config_path: Path, working_dir: Path, path_env: str) -> str:
    exec_start = " ".join(_exec_arg(part) for part in (python, "-m", "feishu_bridge", "--config", str(config_path)))
    return "\n".join(
        [
            "# Generated by `feishu-bridge install-service`; re-run it after moving Python, lark-cli or agent CLIs.",
            "[Unit]",
            "Description=Feishu agent bridge (Claude Code / Codex / Cursor)",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"WorkingDirectory={_exec_arg(str(working_dir))}",
            f"ExecStart={exec_start} run",
            _environment("PATH", clean_path(path_env)),
            _environment("PYTHONUNBUFFERED", "1"),
            "Restart=always",
            "RestartSec=5",
            "TimeoutStopSec=45",
            "KillMode=control-group",
            "UMask=0077",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value.replace("%%", "%")


def unit_environment(unit_text: str) -> dict[str, str]:
    """Environment= assignments of a unit (simple forms: VAR=x and "VAR=x y")."""
    env: dict[str, str] = {}
    for line in unit_text.splitlines():
        line = line.strip()
        if not line.startswith("Environment="):
            continue
        for match in re.finditer(r'"((?:[^"\\]|\\.)*)"|(\S+)', line[len("Environment=") :]):
            assignment = _unquote(f'"{match.group(1)}"') if match.group(1) is not None else _unquote(match.group(2))
            name, sep, value = assignment.partition("=")
            if sep:
                env[name] = value
    return env


def unit_config_path(unit_text: str, home: Path) -> Path | None:
    """The --config path in ExecStart (with %h expanded), if present."""
    for line in unit_text.splitlines():
        line = line.strip()
        if line.startswith("ExecStart="):
            match = re.search(r'--config\s+("(?:[^"\\]|\\.)*"|\S+)', line)
            if match:
                return Path(_unquote(match.group(1)).replace("%h", str(home))).expanduser()
    return None


def linger_enabled(user: str, linger_dir: Path = Path("/var/lib/systemd/linger")) -> bool:
    return (linger_dir / user).exists()


def _systemctl(run: Runner, *args: str) -> subprocess.CompletedProcess[str]:
    return run(["systemctl", "--user", *args], text=True, capture_output=True, check=False, timeout=60)


def _checked_systemctl(run: Runner, *args: str) -> None:
    result = _systemctl(run, *args)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise SetupError(f"systemctl --user {' '.join(args)} 失败：{detail}")


def install_service(
    config_path: Path,
    *,
    start: bool = True,
    dry_run: bool = False,
    home: Path | None = None,
    python: str | None = None,
    path_env: str | None = None,
    working_dir: Path | None = None,
    run: Runner = subprocess.run,
    out: Callable[[str], None] = print,
    user: str | None = None,
    linger_dir: Path = Path("/var/lib/systemd/linger"),
) -> Path:
    """Write the user unit and (unless start=False) reload systemd and (re)start the service."""
    home = home or Path.home()
    config_path = config_path.expanduser().resolve()
    target = unit_file(home)
    text = render_unit(
        python=python or sys.executable,
        config_path=config_path,
        working_dir=working_dir or source_root() or home,
        path_env=path_env if path_env is not None else os.environ.get("PATH", ""),
    )
    if dry_run:
        out(f"# 将写入 {target}")
        out(text.rstrip("\n"))
        if start:
            out("# 然后执行：systemctl --user daemon-reload && systemctl --user enable --now（已运行则 restart）")
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        previous = target.read_text(encoding="utf-8")
        if previous != text:
            backup = target.with_name(target.name + ".bak")
            backup.write_text(previous, encoding="utf-8")
            out(f"✓ 旧的服务文件已备份到 {backup}")
    target.write_text(text, encoding="utf-8")
    out(f"✓ 已写入 {target}")
    if not start:
        out("未启动；需要时运行：systemctl --user daemon-reload && systemctl --user enable --now " + UNIT_NAME)
        return target
    _checked_systemctl(run, "daemon-reload")
    active = _systemctl(run, "is-active", "--quiet", UNIT_NAME).returncode == 0
    steps = [("enable", UNIT_NAME), ("restart", UNIT_NAME)] if active else [("enable", "--now", UNIT_NAME)]
    for step in steps:
        _checked_systemctl(run, *step)
    out(f"✓ 服务已{'重启' if steps[-1][0] == 'restart' else '启动'}：journalctl --user -u {UNIT_NAME} -f 查看日志")
    if not linger_enabled(user or getpass.getuser(), linger_dir):
        out("提示：注销后服务会停止；要一直运行：sudo loginctl enable-linger $USER")
    return target
