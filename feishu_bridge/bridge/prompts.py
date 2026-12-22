"""Prompt text the bridge sends to agents."""

from __future__ import annotations

from pathlib import Path

from feishu_bridge.attachments import outbox_prompt
from feishu_bridge.config import FolderBinding

HANDOFF_PROMPT = (
    "请为当前工作生成一份交接摘要，供另一个 agent/session 继续使用。"
    "不要修改文件、创建文件或运行命令。只输出必要的事实：用户目标、已完成工作、"
    "关键决定、当前状态、未完成事项、相关文件和下一步建议。"
)

# The request text of a run continued after a restart; build_prompt adds the usual preamble.
RESUME_PROMPT = (
    "（上一轮执行被服务重启打断，可能已完成一部分。请先检查当前状态，不要重复已完成的步骤，"
    "然后继续完成这条请求。）\n\n{prompt}"
)


def build_prompt(
    binding: FolderBinding,
    text: str,
    *,
    is_new: bool,
    access: str,
    origin: str = "",
    outbox: Path | None = None,
    docs: bool = False,
    edit_dir: Path | None = None,
    edit_commands: bool = False,
    ask: str = "",
) -> str:
    """The prompt for one topic message: working-directory and permission preamble, then the user's text.

    `outbox` (runs that may write) is where the agent leaves files to send back to the topic. `edit_dir` is the
    attachment directory a read-only run may change, `edit_commands` whether it can run commands there; `ask` tells
    it how to have an owner allow more.
    """
    if access == "readonly" and edit_dir is not None:
        how = "Edit、Write 或 feishu_files 的 run 工具（在里面执行命令）" if edit_commands else "Edit、Write"
        permission = (
            f"你能读取工作目录并回答。本话题的附件目录 {edit_dir} 里的文件，你可以按请求修改、新建"
            f"{'、移动、删除、打包' if edit_commands else ''}（用 {how}）；"
            "除此之外的本地文件一律不能修改、创建、删除或移动。"
        )
    elif access == "readonly":
        permission = "你只能读取工作目录并回答，禁止修改、创建、删除或移动任何本地文件。"
    elif access == "ask":
        permission = "你可以按请求修改工作目录并运行验证；需要权限的操作会先请飞书话题里的 owner 批准。"
    else:
        permission = "你可以按请求修改工作目录并运行验证。"
    if docs:
        permission += (
            "你可以用 feishu_docs 工具读取飞书文档（read_doc），并修改请求人自己是所有者的文档（update_doc）；"
            "主人的文档要主人在话题里批准后才能改，其他人的文档不能改。不要尝试用其他方式修改文档。"
        )
    permission += ask
    if outbox is not None:
        permission += outbox_prompt(outbox)
    # A private chat runs in a scratch folder rather than a project, so say so.
    if binding.direct:
        source = "飞书私聊"
        where = (
            f"你正在处理工作目录 {binding.path}（主人私聊用的临时目录，任务需要时也可以用其他位置）。"
            "这是一个由主人和机器人的飞书私聊驱动的 agent session。"
        )
    else:
        source = "飞书话题"
        where = f"你正在处理工作目录 {binding.path}。这是一个由飞书话题驱动的编码代理 session。"
    if is_new:
        prefix = (
            f"{where}{permission}直接完成用户请求，必要时检查仓库和运行验证；"
            "回复应简洁说明完成情况（飞书支持 Markdown）。\n\n"
        )
    else:
        prefix = f"继续当前 session。{permission}处理下面来自{source}的新消息：\n\n"
    marker = f"[feishu-bridge-origin:{origin}]\n" if origin else ""
    return marker + prefix + text.strip()


def takeover_prompt(previous_profile: str, summary: str) -> str:
    """First prompt of the new session when /use migrates a topic to another profile."""
    return (
        f"你正在接管来自 profile {previous_profile} 的编码代理工作。"
        "以下是旧 session 生成的交接摘要。请以它为上下文继续当前话题，"
        "直接处理用户后续请求；不要重复介绍迁移过程。\n\n"
        f"--- 交接摘要开始 ---\n{summary}\n--- 交接摘要结束 ---"
    )
