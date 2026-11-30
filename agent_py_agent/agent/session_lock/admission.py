"""私聊执行准入只投影原 SessionLockStore；不缓存或另存认证状态。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..settings.config import AgentConfig, _coerce_choice_config
from ..settings.live_switches import refresh_live_switches
from ..settings.user_config_capability import FEISHU_LOGIN_USERNAME_POLICIES
from ..user_space.admin_channel_identity import (
    AdminIdentityStoreError,
    list_admin_channel_identities,
)
from .service import DEFAULT_IDLE_SECONDS, UnlockService
from .store import SessionLockStore


@dataclass(frozen=True)
class SessionAdmission:
    allowed: bool
    reason_code: str = ''
    locked: bool = False
    requires_password_setup: bool = False
    requires_username_setup: bool = False


def username_setup_exempt(root: str | Path | None, user_id: str) -> bool:
    """核验原管理员绑定。绑定记录不可读时把错误交给私聊准入或发卡入口。"""
    return root is not None and any(
        item.channel == "feishu" and item.user_id == user_id
        for item in list_admin_channel_identities(root)
    )


def check_session_admission(
    service, user_id: str, *, is_group: bool = False, enabled: bool = True,
    root: str | Path | None = None, username_policy: str = AgentConfig.feishu_login_username_policy,
) -> SessionAdmission:
    """每次从原密码库核验私聊准入，对缺少账号名的存量用户应用当前策略。"""
    if is_group or not enabled:
        return SessionAdmission(True)
    if service is None or not user_id:
        return SessionAdmission(False, 'FEISHU_SESSION_LOCK_UNAVAILABLE')
    try:
        status = service.status(user_id, is_group=False)
        if status.requires_password_setup:
            return SessionAdmission(
                False, 'FEISHU_SESSION_LOCK_UNAVAILABLE', locked=status.locked, requires_password_setup=True,
            )
        username_policy, _ = _coerce_choice_config(
            "feishu_login_username_policy", username_policy, AgentConfig.feishu_login_username_policy,
            FEISHU_LOGIN_USERNAME_POLICIES,
        )
        check_username = username_policy == "required" or (username_policy == "on_unlock" and status.locked)
        if check_username and not status.login_username and not username_setup_exempt(root, user_id):
            return SessionAdmission(False, 'FEISHU_SESSION_LOGIN_USERNAME_REQUIRED', locked=status.locked,
                                    requires_username_setup=True)
        if status.locked:
            return SessionAdmission(False, 'FEISHU_SESSION_LOCK_UNAVAILABLE', locked=True)
        return SessionAdmission(True)
    except AdminIdentityStoreError:
        return SessionAdmission(False, 'FEISHU_ADMIN_IDENTITY_STORE_UNAVAILABLE')
    except Exception:
        return SessionAdmission(False, 'FEISHU_SESSION_LOCK_UNAVAILABLE')


def admission_from_config(config, user_id: str, *, is_group: bool = False) -> SessionAdmission:
    """规模 worker 读取热更新配置与同一份锁库；只读打开不会迁移或创建数据库。"""
    if is_group:
        return SessionAdmission(True)
    try:
        from ..user_space.home_layout import resolve_my_agent_home
        from ..user_space.home_root import configured_home_root

        refresh_live_switches(config)
        enabled = str(getattr(config, 'feishu_session_lock_enabled', True)).lower() not in {'false', '0', 'off', 'no'}
        if not enabled:
            return SessionAdmission(True)
        root = resolve_my_agent_home(configured_home_root(config))
        service = UnlockService(
            SessionLockStore(root / 'session_lock' / 'private_chat_locks.db', read_only=True),
            idle_limit_seconds=int(getattr(config, 'feishu_personal_idle_lock_seconds',
                                           DEFAULT_IDLE_SECONDS) or DEFAULT_IDLE_SECONDS),
        )
        return check_session_admission(service, user_id, root=root, username_policy=getattr(
            config, 'feishu_login_username_policy', AgentConfig.feishu_login_username_policy,
        ))
    except Exception:
        return SessionAdmission(False, 'FEISHU_SESSION_LOCK_UNAVAILABLE')
