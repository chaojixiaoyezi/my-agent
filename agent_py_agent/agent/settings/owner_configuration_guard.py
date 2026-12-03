"""设置事务使用的宿主写入授权端口。"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from typing import Protocol

from ..contracts.owner_access import GroupAuthorizationError


class OwnerConfigurationGuard(Protocol):
    def __call__(
        self, agent: object, *, thread_id: str = "", blocking: bool = True,
    ) -> AbstractContextManager[None]: ...


class GroupConfigurationGuardUnavailable(GroupAuthorizationError):
    """宿主未提供写入所需的群授权，拒绝进入配置事务。"""

    effect_outcome = "not_started"

    def __init__(self) -> None:
        super().__init__("GROUP_AUTHORIZATION_UNAVAILABLE")
        self.args = ("缺少群设置写入授权入口，未写入配置。请从原群会话重新打开设置。",)


def owner_configuration_guard(
    agent: object, guard: OwnerConfigurationGuard | None, *, thread_id: str = "", blocking: bool = True,
) -> AbstractContextManager[None]:
    """持有宿主授权直至本次写入结束。未装配端口的群设置调用失败关闭。"""
    if guard is not None:
        return guard(agent, thread_id=thread_id, blocking=blocking)
    if getattr(agent.home_paths, "owner_kind", "") == "group":
        raise GroupConfigurationGuardUnavailable()
    return nullcontext()
