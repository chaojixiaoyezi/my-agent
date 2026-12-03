"""当前执行身份与宿主服务的窄类型接口。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..conversation.store import ConversationStore
    from ..settings.config import AgentConfig
    from ..subagents.manager import SubAgentManager
    from ..user_space.home_layout import MyAgentHomePaths


class OwnerHomePort(Protocol):
    @property
    def home_paths(self) -> MyAgentHomePaths: ...


class SettingsPort(Protocol):
    @property
    def config(self) -> AgentConfig: ...


class ConversationStorePort(Protocol):
    @property
    def conversation_store(self) -> ConversationStore: ...


class SubagentRegistryPort(Protocol):
    @property
    def subagents(self) -> SubAgentManager: ...
