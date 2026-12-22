"""Profile resolution and access policy: which profile, agent and access level a topic message gets."""

from __future__ import annotations

from feishu_bridge.bridge.core import BridgeCore, Incoming
from feishu_bridge.config import ALL_MEMBERS, AgentProfile, FolderBinding
from feishu_bridge.lark import code_span, escape_markdown
from feishu_bridge.runners.base import DocAccess
from feishu_bridge.runners.claude import can_limit_edits
from feishu_bridge.store import Session


class Profiles(BridgeCore):
    def all_profiles(self) -> list[AgentProfile]:
        """Configured profiles plus a built-in profile per available agent that the config does not name."""
        profiles = list(self.config.profiles)
        names = {profile.name for profile in profiles}
        profiles.extend(AgentProfile(agent, agent) for agent in self.runners if agent not in names)
        return profiles

    def find_profile(self, name: str) -> AgentProfile:
        for profile in self.all_profiles():
            if profile.name == name:
                return profile
        known = "、".join(escape_markdown(profile.name) for profile in self.all_profiles())
        raise ValueError(f"未知 profile：{escape_markdown(name)}；可用：{known}")

    def _builtin_profile(self, agent: str) -> AgentProfile:
        try:
            return self.find_profile(agent)
        except ValueError:
            return AgentProfile(agent, agent)

    def profile_for(self, session: Session | None, binding: FolderBinding | None = None) -> AgentProfile:
        """The session's profile, else the chat's (`binding.profile`), else the default profile.

        Unknown names (removed from config) degrade to the agent's built-in.
        """
        if session is not None:
            name = session.profile
        else:
            name = (binding.profile if binding is not None else "") or self.config.default_profile
        try:
            return self.find_profile(name)
        except ValueError:
            agent = session.agent if session is not None and session.agent else "codex"
            return self._builtin_profile(agent)

    @staticmethod
    def _agent_for(session: Session | None, profile: AgentProfile) -> str:
        # A started session belongs to the agent that created it, even if the profile changed since.
        if session is not None and session.thread_id and session.agent:
            return session.agent
        return profile.agent

    def _bind_profile(self, agent: str) -> AgentProfile:
        default = self.profile_for(None)
        return default if default.agent == agent else self._builtin_profile(agent)

    def describe_profiles(self, session: Session | None, binding: FolderBinding | None = None) -> str:
        current = self.profile_for(session, binding).name
        items = []
        for profile in self.all_profiles():
            details = [profile.agent]
            if profile.model:
                details.append(profile.model)
            if profile.model_provider:
                details.append(f"provider {profile.model_provider}")
            marker = "（当前）" if profile.name == current else ""
            items.append(f"- {escape_markdown(profile.name)}：{escape_markdown(' · '.join(details))}{marker}")
        blocks = ["可用 profile（`/use <名称>` 切换）：", "\n".join(items)]
        if session is not None and session.model_override:
            blocks.append(f"当前模型覆盖：{code_span(session.model_override)}（`/model default` 还原）")
        return "\n\n".join(blocks)

    def _approvals_on(self, binding: FolderBinding) -> bool:
        return self.config.approvals if binding.approvals is None else binding.approvals

    @staticmethod
    def _may_write(incoming: Incoming) -> bool:
        """Owners anywhere; a folder's `writers` only in that folder's chat."""
        writers = incoming.binding.writers
        return incoming.owner or ALL_MEMBERS in writers or incoming.sender_id in writers

    def _approvals_unavailable(self, incoming: Incoming, agent: str) -> bool:
        """Approvals are required for this writer's Claude run but the broker did not start."""
        return (
            self._may_write(incoming)
            and agent == "claude"
            and self._approvals_on(incoming.binding)
            and self.approvals is None
        )

    def access_for(self, incoming: Incoming, agent: str) -> str:
        if not self._may_write(incoming):
            return "readonly"
        if agent == "claude" and self._approvals_on(incoming.binding):
            # Fail closed: without a broker nobody could approve, so never fall back to unattended write.
            return "ask" if self.approvals is not None else "readonly"
        return "write"

    def _doc_access(self, incoming: Incoming, agent: str, access: str) -> DocAccess | None:
        """Feishu document tools for a non-owner's read-only Claude run in a `member_docs` folder."""
        if incoming.owner or access != "readonly" or agent != "claude" or not incoming.binding.member_docs:
            return None
        return DocAccess(
            requester=incoming.sender_id,
            owners=tuple(sorted(self.config.write_senders)),
            lark_cli=self.config.lark_cli,
        )

    def _may_edit_attachments(self, incoming: Incoming, agent: str, access: str) -> bool:
        """A member's read-only Claude run may change the topic's attachments (the bridge's copies), nothing else."""
        return (
            access == "readonly"
            and agent == "claude"
            and not self._may_write(incoming)  # read-only because approvals are down: stays read-only
            and self.attachments.topic_dir(incoming.key).is_dir()
            and can_limit_edits(self.attachments.topic_dir(incoming.key))
        )

    def _readonly_unavailable(self, access: str, agent: str) -> bool:
        # Claude enforces readonly with tool restrictions; Codex/Cursor need the OS sandbox.
        return access == "readonly" and agent != "claude" and self.config.disable_agent_sandbox

    def _handoff_access(self, agent: str) -> str:
        return "readonly" if agent == "claude" or not self.config.disable_agent_sandbox else "write"
