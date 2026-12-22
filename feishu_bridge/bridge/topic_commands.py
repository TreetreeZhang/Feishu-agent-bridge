"""Queued topic commands, run in order under the topic lock: /use /model /profiles /bind /sync, profile migration."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from feishu_bridge.bridge.core import BridgeCore, Incoming, RunningTask
from feishu_bridge.bridge.prompts import HANDOFF_PROMPT, takeover_prompt
from feishu_bridge.bridge.runs import RunInfo
from feishu_bridge.config import AgentProfile
from feishu_bridge.lark import code_span, escape_markdown
from feishu_bridge.runners.base import AgentResult, RunRequest
from feishu_bridge.store import Session
from feishu_bridge.sync import canonical_uuid, claude_session_files, find_claude_session

USE_COMMANDS = {"/use", "/migrate", "/agent", "/api", "/switch-api"}
MODEL_COMMANDS = {"/model"}
PROFILE_LIST_COMMANDS = {"/profiles", "/models", "/agents"}
DEFAULT_MODEL_WORDS = {"default", "默认"}


class TopicCommands(BridgeCore):
    def _use(self, incoming: Incoming, session: Session | None, argument: str) -> str:
        """/use on a topic that has not started an agent session yet (started ones migrate)."""
        if not argument:
            return self.describe_profiles(session, incoming.binding)
        if not incoming.owner:
            raise PermissionError("只有 owner 可以切换 profile")
        target = self.find_profile(argument)
        self.runner_for(target.agent)
        self.store.save_session(self._new_session(incoming, "", target))
        title = escape_markdown(self._title(target, target.model))
        return f"已切换到 {title}。下一条消息将用它开始新 session。"

    def _model(self, incoming: Incoming, session: Session | None, argument: str) -> str:
        profile = self.profile_for(session, incoming.binding)
        current = (session.model_override if session is not None else "") or profile.model or "默认模型"
        if not argument:
            return (
                f"当前模型：{escape_markdown(current)}（profile {escape_markdown(profile.name)}）\n\n"
                "`/model <名称>` 切换，`/model default` 还原"
            )
        if not incoming.owner:
            raise PermissionError("只有 owner 可以切换模型")
        override = "" if argument.lower() in DEFAULT_MODEL_WORDS else argument
        if session is None:
            updated = self._new_session(incoming, "", profile, override)
        else:
            updated = replace(session, model_override=override)
        self.store.save_session(updated)
        effective = escape_markdown(override or profile.model or "默认模型")
        if updated.thread_id:
            return f"已切换模型：{effective}。后续消息将使用该模型继续当前 session。"
        return f"已切换模型：{effective}。下一条消息将用它开始新 session。"

    def _migrate(self, incoming: Incoming, session: Session, target_name: str) -> tuple[str, str]:
        """Hand a started session over to another profile through a summary from the old session."""
        if not incoming.owner:
            raise PermissionError("只有 owner 可以切换 profile")
        target = self.find_profile(target_name)
        current = self.profile_for(session, incoming.binding)
        if target.name == current.name:
            raise ValueError(f"当前话题已经使用 profile：{escape_markdown(target.name)}")
        link = self.store.get_sync_link(incoming.key)
        if link and link["enabled"]:
            raise ValueError("请先 `/sync off` 再迁移 profile")
        old_agent = self._agent_for(session, current)
        old_runner = self.runner_for(old_agent)
        target_runner = self.runner_for(target.agent)
        folder = incoming.binding.path

        def body(task: RunningTask) -> AgentResult:
            progress, cancel = task.progress, task.cancel
            progress.status(f"正在从 {current.name} 生成交接摘要…")
            handoff = old_runner.run(
                RunRequest(
                    folder=folder,
                    prompt=HANDOFF_PROMPT,
                    thread_id=session.thread_id,
                    access=self._handoff_access(old_agent),
                    model=session.model_override or current.model,
                    model_provider=current.model_provider,
                    cancel=cancel,
                ),
                self._hooks(task, text=False),
            )
            summary = handoff.text.strip()
            if not summary:
                raise RuntimeError("旧 session 没有生成有效的交接摘要")
            progress.status(f"正在用 {target.name} 创建新 session…")
            result = target_runner.run(
                RunRequest(
                    folder=folder,
                    prompt=takeover_prompt(current.name, summary),
                    access=self._handoff_access(target.agent),
                    model=target.model,
                    model_provider=target.model_provider,
                    cancel=cancel,
                ),
                self._hooks(task),
            )
            progress.status("")
            self.store.record_migration(session, summary)
            self.store.save_session(self._new_session(incoming, result.thread_id, target))
            # The handover costs both runs; the result card and /cost show the sum.
            handoff, result = self._priced(old_agent, handoff), self._priced(target.agent, result)
            costs = [item.cost_usd for item in (handoff, result) if item.cost_usd is not None]
            turns = [item.turns for item in (handoff, result) if item.turns is not None]
            return replace(result, cost_usd=sum(costs) if costs else None, turns=sum(turns) if turns else None)

        info = RunInfo(target.name, target.agent, target.model, f"/use {target.name}（交接）")
        title = self._title(target, target.model)
        return self._run_with_progress(incoming, title, body, info=info, retry_hint=False)

    def _sync_command(self, incoming: Incoming, session: Session | None, argument: str) -> str:
        if not incoming.owner:
            raise PermissionError("只有 owner 可以管理会话同步")
        if session is None or not session.thread_id:
            raise ValueError("请先用 `/bind <session-id>` 绑定本地会话，或在话题外 `/follow`")
        mode = argument.strip() or "status"
        link = self.store.get_sync_link(session.key)
        if mode == "status":
            enabled = bool(link and link["enabled"])
            state = "已开启" if enabled else "已关闭"
            return f"同步：{state}；agent {escape_markdown(session.agent)}；session {code_span(session.thread_id)}"
        if mode == "off":
            self.store.disable_sync(session.key)
            return "已关闭本地→话题同步。话题仍绑定该会话，@我 可继续；不再监听本地活动。"
        if mode != "on":
            raise ValueError("用法：`/sync on|off|status`")
        if session.agent not in {"codex", "claude"}:
            raise ValueError("同步仅支持 Claude 和 Codex 会话")
        if link and link["enabled"]:
            return "同步已经开启"
        path = self.mirror.find(session, Path(session.folder_path))
        offset, state = self.mirror.link_target(session, path)
        if session.agent == "codex" and state.active:
            raise RuntimeError("本地会话正在执行，请等待完成后再开启同步")
        self.store.save_sync_link(session.key, path, offset, state)
        return "已开启双向同步：只同步今后的完整对话；两端请轮流操作，避免并发续聊。"

    def _bind(self, incoming: Incoming, session: Session | None, argument: str) -> str:
        if not incoming.owner:
            raise PermissionError("只有 owner 可以绑定本地会话")
        parts = argument.split()
        if len(parts) not in {1, 2}:
            raise ValueError("用法：`/bind [profile] <session-id>`；请在新话题执行")
        if session is not None and session.thread_id:
            raise ValueError("当前话题已有会话，请新建话题绑定，避免覆盖上下文")
        thread_id = canonical_uuid(parts[-1])
        if len(parts) == 2:
            profile = self.find_profile(parts[0])
        elif claude_session_files(self.config.claude_projects_dir, thread_id):
            profile = self._bind_profile("claude")
        else:
            profile = self._bind_profile("codex")
        if profile.agent == "claude":
            return self._bind_claude(incoming, profile, thread_id)
        if profile.agent == "codex":
            return self._bind_codex(incoming, profile, thread_id)
        raise ValueError("绑定仅支持 Claude 和 Codex 会话")

    def _bind_claude(self, incoming: Incoming, profile: AgentProfile, thread_id: str) -> str:
        self.runner_for("claude")
        path = find_claude_session(self.config.claude_projects_dir, thread_id, incoming.binding.path)
        # An open local turn is kept in the state and mirrored once it completes.
        offset, state = self.mirror.transcripts.snapshot(path)
        self.store.bind_sync_session(self._new_session(incoming, thread_id, profile), path, offset, state)
        return (
            f"已绑定 Claude 会话 {code_span(thread_id)}，双向同步已开启。"
            "不导入历史；本地每轮完成后同步到本话题，@我 可续聊。"
            "两端请轮流操作；`/sync off` 可暂停本地消息同步。"
        )

    def _bind_codex(self, incoming: Incoming, profile: AgentProfile, thread_id: str) -> str:
        path = self.mirror.rollouts.find(thread_id, incoming.binding.path)
        offset, state = self.mirror.rollouts.snapshot(path)
        if state.active:
            raise RuntimeError("本地会话正在执行，请等待完成后再绑定")
        self.store.bind_sync_session(self._new_session(incoming, thread_id, profile), path, offset, state)
        return (
            f"已绑定 Codex 会话 {thread_id}，双向同步已开启。"
            "不导入历史；本地完成的对话会同步到本话题，@我 可续聊。"
            "两端请轮流操作；`/sync off` 可暂停本地消息同步。"
        )
