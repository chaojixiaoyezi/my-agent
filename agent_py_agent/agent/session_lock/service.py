# LLM: 私聊密码状态只有原 SessionLockStore 一个事实源；首设与闲置状态独立，接口不返回密码，发送告警不更新用户活跃。
# 模块用途: 提供密码设置、闲置状态与解锁验证，供通道入站门决定是否继续处理消息。
"""个人私聊闲置锁 + 密码解锁服务(

个人私聊闲置超过阈值(默认 3h)后锁定,需密码解锁;群聊不锁。首次没密码时引导设置。
暴破防护：飞书和 Web 共用原 SQLite 中的单调时钟退避窗口。
解锁失败/成功都发事件(经 events 回调),但绝不携带密码内容。
"""

from __future__ import annotations

import math
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from uuid import UUID

from ..settings.config import AgentConfig
from .passwords import PasswordPolicyError, hash_password, verify_password
from .store import CredentialSnapshot, CredentialUpdateError, SessionLockStore

# 会话闲置 3 小时自动锁定：不影响活跃使用，又避免离开后会话长期暴露。
DEFAULT_IDLE_SECONDS = AgentConfig.feishu_personal_idle_lock_seconds
# 解锁口令暴破节流:前几次失败不锁(容忍手误),超阈值后每次失败指数退避(封顶),
# 把在线暴破从"只受 scrypt 单次成本约束"压到每窗口 ~1 次;成功即清零。
# 连续失败超过 5 次进入退避（个数）：手误通常不会连续 5 次，超过就该怀疑是暴破。
UNLOCK_MAX_FAILURES_COUNT = 5
# 解锁失败退避起点 30 秒：第一次退避足够打断快速重试。
UNLOCK_LOCKOUT_BASE_SECONDS = 30.0
# 解锁失败退避上限 15 分钟：防长时间锁死，同时保证暴破窗口成本足够高。
UNLOCK_LOCKOUT_CAP_SECONDS = 900.0


@cache
def _host_boot_id() -> str:
    """取得进程间一致的启动代次，用于核对 SQLite 里的单调时钟读数。"""
    try:
        if sys.platform.startswith("linux"):
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
            return "linux:" + str(UUID(boot_id))
        if sys.platform == "darwin":
            import ctypes

            sysctl = ctypes.CDLL(None).sysctlbyname
            sysctl.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                               ctypes.c_void_p, ctypes.c_size_t]
            sysctl.restype = ctypes.c_int
            value = ctypes.create_string_buffer(64)
            size = ctypes.c_size_t(len(value))
            if sysctl(b"kern.bootsessionuuid", value, ctypes.byref(size), None, 0) == 0:
                return "darwin:" + str(UUID(value.value.decode("ascii")))
        if sys.platform == "win32":
            import winreg

            path = r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                boot_id, value_type = winreg.QueryValueEx(key, "BootId")
            if value_type == winreg.REG_DWORD:
                return f"win32:{boot_id}"
    except (AttributeError, OSError, ValueError):
        pass
    # 系统未暴露启动代次时，SQLite 仍使用跨进程共享的有界单调退避。
    return f"fallback:{sys.platform}"


def _next_unlock_deadline(now: float, failures: int) -> float:
    if failures < UNLOCK_MAX_FAILURES_COUNT:
        return 0.0
    # 在计算指数前收紧上界，极端失败次数也不会导致浮点溢出。
    upper_exponent = math.ceil(math.log2(UNLOCK_LOCKOUT_CAP_SECONDS / UNLOCK_LOCKOUT_BASE_SECONDS))
    exponent = min(failures - UNLOCK_MAX_FAILURES_COUNT, upper_exponent)
    return now + min(UNLOCK_LOCKOUT_CAP_SECONDS, UNLOCK_LOCKOUT_BASE_SECONDS * (2 ** exponent))


@dataclass(frozen=True)
class UnlockStatus:
    locked: bool
    idle_seconds: float
    requires_password_setup: bool
    login_username: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "locked": self.locked,
            "idle_seconds": round(self.idle_seconds, 1),
            "requires_password_setup": self.requires_password_setup,
        }


# LLM: 只维护密码库、用户消息活跃和解锁失败节流；状态查询只读，不授予任务、模型或插件权限。
# 类用途: 核对个人会话是否需要首设或解锁，成功后记录该用户活跃并清除失败计数。
class UnlockService:
    def __init__(
        self,
        store: SessionLockStore,
        *,
        idle_limit_seconds: int = DEFAULT_IDLE_SECONDS,
        events: Callable[[str, dict], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self._idle_limit_seconds = max(60, int(idle_limit_seconds or DEFAULT_IDLE_SECONDS))
        self._events = events
        self._monotonic = monotonic
        self._boot_id = _host_boot_id() if monotonic is time.monotonic else "injected:monotonic"

    def _emit(self, kind: str, payload: dict) -> None:
        if self._events is None:
            return
        try:
            self._events(kind, payload)
        except Exception:
            pass  # 事件外呼失败绝不影响锁逻辑

    # -- 活跃 / 状态 ------------------------------------------------------------

    def record_activity(self, user_id: str, *, is_group: bool = False) -> None:
        """记录私聊活跃(群聊永不触碰锁状态)。"""
        if is_group or not user_id:
            return
        self.store.record_activity(user_id)

    # LLM: 是否需要首设只读取原密码库，与活跃计时独立；查询不创建活跃记录，不将无密码视为已认证。
    # 函数用途: 返回个人会话的闲置锁和首设要求，群聊不受个人密码门影响。
    def status(self, user_id: str, *, is_group: bool = False) -> UnlockStatus:
        """群聊永不闲置锁;个人私聊闲置超阈值后锁定。"""
        if is_group or not user_id:
            return UnlockStatus(locked=False, idle_seconds=0.0, requires_password_setup=False)
        has_password, last, login_username = self.store.admission_snapshot(user_id)
        idle = time.time() - last if last is not None else 0.0
        return UnlockStatus(
            locked=idle > self._idle_limit_seconds,
            idle_seconds=idle,
            requires_password_setup=not has_password,
            login_username=login_username,
        )

    # -- 暴破防护 --------------------------------------------------------------

    def lockout_remaining(self, user_id: str, *, now: float | None = None) -> float:
        """当前暴破锁定窗内的剩余秒数(>0 表示此刻应拒绝尝试)。now 为 monotonic 时刻。"""
        current = now if now is not None else self._monotonic()
        _, deadline = self.store.unlock_failure_state(user_id, boot_id=self._boot_id, now=current)
        return max(0.0, deadline - current)

    # -- 密码 set / change / unlock --------------------------------------------

    def set_password(
        self, user_id: str, password: str, *, login_username: str | None = None,
    ) -> tuple[bool, str]:
        """首次设置密码，可同时绑定账号名。两项通过校验后与活跃时间一起提交。"""
        current = self.store.credential_snapshot(user_id)
        if current.password_hash:
            return False, "你已设过解锁密码，改密码请使用「更改密码」并输入旧密码。"
        try:
            updated = self.store.write_credentials(
                user_id, expected=current, password_hash=hash_password(password),
                login_username=login_username, record_activity=True,
            )
        except PasswordPolicyError:
            return False, "密码不符合要求，请输入至少 8 位且包含大小写字母和数字的密码。"
        except CredentialUpdateError as exc:
            return False, str(exc)
        self._emit("session_lock.password.set", {"user_id": user_id})
        return True, self._username_confirmation("✅ 解锁密码已设置。", updated, login_username)

    def change_password(
        self, user_id: str, old_password: str, new_password: str, *, login_username: str | None = None,
    ) -> tuple[bool, str]:
        """核验当前密码，原子更新新密码、可选账号名及活跃时间。"""
        current = self.store.credential_snapshot(user_id)
        if not current.password_hash:
            return False, "你还没设过解锁密码，请先设置。"
        if not self._verify_current_password(user_id, old_password, current):
            return False, "当前密码验证未通过。请检查密码，或等待临时锁定结束后重试。"
        try:
            updated = self.store.write_credentials(
                user_id, expected=current, password_hash=hash_password(new_password),
                login_username=login_username, record_activity=True,
            )
        except PasswordPolicyError:
            return False, "新密码不符合要求，请输入至少 8 位且包含大小写字母和数字的密码。"
        except CredentialUpdateError as exc:
            return False, str(exc)
        self._emit("session_lock.unlock.succeeded", {"user_id": user_id})
        self._emit("session_lock.password.changed", {"user_id": user_id})
        return True, self._username_confirmation("✅ 密码已修改。", updated, login_username)

    def set_login_username(
        self, user_id: str, login_username: str, *, expected_username_revision: int | None = None,
    ) -> tuple[bool, str]:
        """已解锁用户只可补设账号名。事务内复核快照和闲置时间。"""
        current = self.store.credential_snapshot(user_id)
        if expected_username_revision is not None and current.username_revision != expected_username_revision:
            return False, "账号名状态已更新，请通过「/account set」重新打开账号设置卡。"
        if current.login_username:
            return False, "账号名已绑定，请使用「/account set」打开改名卡并验证当前密码。"
        try:
            updated = self.store.write_credentials(
                user_id, expected=current, login_username=login_username, require_existing=True,
                idle_limit_seconds=self._idle_limit_seconds, record_activity=True,
            )
        except CredentialUpdateError as exc:
            return False, str(exc)
        return True, self._username_confirmation("✅ 设置成功。", updated, login_username)

    def change_login_username(self, user_id: str, password: str, login_username: str) -> tuple[bool, str]:
        """已有账号名时沿同一密码锁定窗验证后更名。"""
        current = self.store.credential_snapshot(user_id)
        if not current.login_username:
            return False, "账号名已清空，请使用「/account set」重新打开账号设置卡。"
        if not self._verify_current_password(user_id, password, current):
            return False, "当前密码验证未通过。请检查密码，或等待临时锁定结束后重试。"
        try:
            updated = self.store.write_credentials(
                user_id, expected=current, login_username=login_username, record_activity=True,
            )
        except CredentialUpdateError as exc:
            return False, str(exc)
        self._emit("session_lock.unlock.succeeded", {"user_id": user_id})
        return True, self._username_confirmation("✅ 修改成功。", updated, login_username)

    def unlock_with_login_username(
        self, user_id: str, password: str, login_username: str | None, *, expected: CredentialSnapshot | None = None,
    ) -> tuple[bool, str]:
        """解锁合卡只补设首次账号名。格式或冲突失败时保留原闲置状态。"""
        current = expected if expected is not None else self.store.credential_snapshot(user_id)
        if login_username is not None and current.login_username:
            return False, "账号名已绑定，请重新打开解锁卡。修改账号名请使用「/account set」。"
        return self._unlock_credentials(user_id, password, current, login_username=login_username)

    def unlock(self, user_id: str, password: str, *, expected: CredentialSnapshot | None = None) -> bool:
        """共享的密码验证。Web 可传入解析后的凭据快照，以事务复核身份。"""
        current = self.store.credential_snapshot(user_id)
        if expected is not None and expected != current:
            return False
        ok, _ = self._unlock_credentials(user_id, password, current)
        return ok

    def verify_only(self, user_id: str, password: str, *, expected: CredentialSnapshot) -> bool:
        """沿同一密码锁定窗核验，无权访问的账号不刷新私聊活跃时间。"""
        return self._verify_current_password(user_id, password, expected)

    def _unlock_credentials(
        self, user_id: str, password: str, current: CredentialSnapshot, *, login_username: str | None = None,
    ) -> tuple[bool, str]:
        if not self._verify_current_password(user_id, password, current):
            return False, "解锁密码验证未通过。请检查密码，或等待临时锁定结束后重试。"
        try:
            updated = self.store.write_credentials(
                user_id, expected=current, login_username=login_username, record_activity=True,
            )
        except CredentialUpdateError as exc:
            return False, str(exc)
        self._emit("session_lock.unlock.succeeded", {"user_id": user_id})
        return True, self._username_confirmation("✅ 已解锁，会话恢复。", updated, login_username)

    def _verify_current_password(self, user_id: str, password: str, current: CredentialSnapshot) -> bool:
        now = self._monotonic()
        remaining = self.lockout_remaining(user_id, now=now)
        if remaining > 0:
            self._emit("session_lock.unlock.throttled", {"user_id": user_id, "retry_after": round(remaining, 1)})
            return False
        ok = bool(current.password_hash) and verify_password(password, current.password_hash)
        accepted = self.store.update_unlock_failure(
            user_id, boot_id=self._boot_id, now=self._monotonic, expected=current, failed=not ok,
            next_deadline=lambda failures: _next_unlock_deadline(self._monotonic(), failures),
        )
        if not accepted:
            remaining = self.lockout_remaining(user_id)
            if remaining > 0:
                self._emit("session_lock.unlock.throttled", {"user_id": user_id, "retry_after": round(remaining, 1)})
            return False
        if not ok:
            self._emit("session_lock.unlock.failed", {"user_id": user_id})
        return ok

    @staticmethod
    def _username_confirmation(message: str, updated: CredentialSnapshot, submitted: str | None) -> str:
        if submitted is None:
            return message
        return f"{message} 已绑定登录账号名：`{updated.login_username}`（可用于登录外部 Web 平台）。"


__all__ = ["UnlockService", "UnlockStatus", "DEFAULT_IDLE_SECONDS"]
