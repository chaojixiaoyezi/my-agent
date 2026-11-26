# LLM: S7-2 子进程生命周期监督原语（纯标准库，无外部依赖，不导入 gateway_parts/tooling/subagents/cli）。
#   只基于可验证的出生身份（PID + 出生令牌 + 可选 spawn_nonce）做交接核验与 Linux pidfd 发信号：
#   严格遵循 pidfd_open -> 核验出生令牌 -> pidfd_send_signal -> close 顺序；身份不匹配或不可核验时绝不发信号。
#   绝不默认启用 PR_SET_PDEATHSIG，绝不按 PPID=1 或进程名批量杀进程。
# 模块用途: 提供可复用的子进程出生身份、单调生命周期状态机、交接核验与 Linux pidfd 校验发信号原语。
from __future__ import annotations

import errno
import os
import signal
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass

LIFECYCLE_STATES = (
    "spawn_intent",
    "birth_handshake",
    "running",
    "exit_receipt",
    "spawn_failed",
    "exit_unconfirmed",
)
TERMINAL_LIFECYCLE_STATES = frozenset({"exit_receipt", "spawn_failed"})
VALID_LIFECYCLE_TRANSITIONS: dict[str, frozenset[str]] = {
    "spawn_intent": frozenset({"birth_handshake", "spawn_failed"}),
    "birth_handshake": frozenset({"running", "exit_receipt", "exit_unconfirmed", "spawn_failed"}),
    "running": frozenset({"exit_receipt", "exit_unconfirmed"}),
    "exit_unconfirmed": frozenset({"exit_receipt"}),
    "exit_receipt": frozenset(),
    "spawn_failed": frozenset(),
}

# pidfd_signal_verified 的结构化结果码，方便调用方区分“已发信号 / 已退出 / 拒绝发信号 / 平台不支持”。
PIDFD_SIGNAL_OUTCOMES = frozenset(
    {
        "signalled",
        "already_exited",
        "identity_mismatch",
        "identity_unavailable",
        "permission_denied",
        "unsupported",
    }
)


# LLM: 仅承载已冻结的进程实例出生三元组，不持有 Popen 或操作系统句柄；spawn_nonce 可选以兼容历史记录。
# 类用途: 表示一次子进程派生对应的不可变出生身份证明。
@dataclass(frozen=True)
class SubprocessBirthIdentity:
    pid: int
    birth_token: str
    spawn_nonce: str = ""


# LLM: 只表达退出观测与回收证明事实，不从管道 EOF 或模型文本推断退出码。
# 类用途: 表示子进程退出或回收后的不可变终态回执。
@dataclass(frozen=True)
class SubprocessExitReceipt:
    confirmed: bool
    return_code: int | None
    reason: str
    finished_at: float | None = None


# 函数用途: 生成单次派生唯一的随机交接随机数（32 位十六进制），用于防同 PID 错绑。
def new_spawn_nonce() -> str:
    return uuid.uuid4().hex


# 函数用途: 判断子进程生命周期状态从 current 迁移到 target 是否符合单调状态机约束。
def can_transition_lifecycle(current: str, target: str) -> bool:
    allowed = VALID_LIFECYCLE_TRANSITIONS.get(current)
    return allowed is not None and target in allowed


# 函数用途: 校验并返回合法的下一生命周期状态；非法或回退迁移立即抛 ValueError。
def transition_subprocess_lifecycle(current: str, target: str) -> str:
    if not can_transition_lifecycle(current, target):
        raise ValueError(f"invalid subprocess lifecycle transition: {current!r} -> {target!r}")
    return target


# LLM: 严格拒绝 bool/float/非正整数 PID 与空出生令牌；birth_token 默认要求精确去空白相等，也可由调用方传入
#   同实例匹配器（如 process_registry._birth_token_matches）。require_nonce=False 时遵循“双方都有才比对”的旧记录兼容规则。
# 函数用途: 核对观测记录中的 PID、出生令牌与可选 spawn_nonce 是否与预期出生身份完全一致。
def verify_birth_handshake(
    expected: SubprocessBirthIdentity,
    observed: Mapping[str, object],
    *,
    birth_token_matcher: Callable[[int, str, str], bool] | None = None,
    require_nonce: bool = True,
) -> bool:
    if type(expected.pid) is not int or expected.pid <= 0:
        return False
    if not isinstance(expected.birth_token, str) or not expected.birth_token.strip():
        return False
    if not isinstance(observed, Mapping):
        return False

    raw_pid = observed.get("pid")
    if isinstance(raw_pid, (bool, float)) or raw_pid is None:
        return False
    try:
        observed_pid = int(raw_pid)
    except (TypeError, ValueError):
        return False
    if observed_pid <= 0 or observed_pid != expected.pid:
        return False

    raw_birth = observed.get("pid_birth_token") if "pid_birth_token" in observed else observed.get("birth_token")
    if not isinstance(raw_birth, str) or not raw_birth.strip():
        return False
    if birth_token_matcher is not None:
        try:
            matched = bool(birth_token_matcher(expected.pid, expected.birth_token, raw_birth))
        except Exception:
            return False
        if not matched:
            return False
    elif expected.birth_token.strip() != raw_birth.strip():
        return False

    expected_nonce = expected.spawn_nonce.strip() if isinstance(expected.spawn_nonce, str) else ""
    raw_nonce = observed.get("spawn_nonce")
    if raw_nonce is not None and not isinstance(raw_nonce, str):
        return False
    observed_nonce = (raw_nonce or "").strip()
    if expected_nonce:
        if observed_nonce:
            return observed_nonce == expected_nonce
        if require_nonce:
            return False
    return True


# 函数用途: 动态检测当前运行平台与解释器是否支持 Linux pidfd 句柄发信号原语。
def pidfd_supported() -> bool:
    return (
        sys.platform.startswith("linux")
        and callable(getattr(os, "pidfd_open", None))
        and callable(getattr(signal, "pidfd_send_signal", None))
    )


# LLM: 固定顺序：先 pidfd_open 钉住内核进程实例，再执行 birth_token_verifier 核验原出生令牌，
#   确认匹配后才调 pidfd_send_signal，最后在 finally 关闭 pidfd。任何不匹配或核验不可用均绝不发信号，
#   彻底关闭检查后 PID 复用窗口；非 Linux 或内核不支持 pidfd 时返回 "unsupported" 由调用方回退已核验 POSIX 发信号。
# 函数用途: 在 Linux 上通过 pidfd 先钉住并核验出生身份，再安全发送信号。
def pidfd_signal_verified(
    pid: int,
    sig: int,
    *,
    expected_birth_token: str,
    birth_token_verifier: Callable[[int, str], bool | None],
) -> str:
    if not sys.platform.startswith("linux"):
        return "unsupported"
    pidfd_open = getattr(os, "pidfd_open", None)
    pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
    if not callable(pidfd_open) or not callable(pidfd_send_signal):
        return "unsupported"
    if type(pid) is not int or pid <= 1 or pid == os.getpid():
        return "identity_unavailable"
    if not isinstance(expected_birth_token, str) or not expected_birth_token.strip():
        return "identity_unavailable"
    if not callable(birth_token_verifier):
        return "identity_unavailable"

    unsupported_errnos = (
        errno.ENOSYS,
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
    )

    try:
        pidfd = pidfd_open(pid, 0)
    except ProcessLookupError:
        return "already_exited"
    except PermissionError:
        return "permission_denied"
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return "already_exited"
        if exc.errno in (errno.EPERM, errno.EACCES):
            return "permission_denied"
        if exc.errno in (*unsupported_errnos, errno.EMFILE, errno.ENFILE, errno.EINVAL):
            return "unsupported"
        return "unsupported"

    try:
        try:
            verified = birth_token_verifier(pid, expected_birth_token)
        except ProcessLookupError:
            return "already_exited"
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return "already_exited"
            return "identity_unavailable"
        except Exception:
            return "identity_unavailable"

        if verified is False:
            return "identity_mismatch"
        if verified is not True:
            return "identity_unavailable"

        try:
            pidfd_send_signal(pidfd, sig)
        except ProcessLookupError:
            return "already_exited"
        except PermissionError:
            return "permission_denied"
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return "already_exited"
            if exc.errno in (errno.EPERM, errno.EACCES):
                return "permission_denied"
            if exc.errno in unsupported_errnos:
                return "unsupported"
            return "unsupported"
        return "signalled"
    finally:
        try:
            os.close(pidfd)
        except OSError:
            pass


__all__ = [
    "LIFECYCLE_STATES",
    "PIDFD_SIGNAL_OUTCOMES",
    "SubprocessBirthIdentity",
    "SubprocessExitReceipt",
    "TERMINAL_LIFECYCLE_STATES",
    "VALID_LIFECYCLE_TRANSITIONS",
    "can_transition_lifecycle",
    "new_spawn_nonce",
    "pidfd_signal_verified",
    "pidfd_supported",
    "transition_subprocess_lifecycle",
    "verify_birth_handshake",
]
