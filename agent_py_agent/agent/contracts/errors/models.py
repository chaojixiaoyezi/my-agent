"""错误码登记共用的结构化合同。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum

from ..recovery_actions import RecoveryAction


class RecoveryBlockReason(str, Enum):
    """只读恢复投影的结构化拒绝码，不授予重放、领取或清理权。"""

    UNKNOWN = 'RECOVERY_UNKNOWN'
    AUTHORITY_UNREADABLE = 'RECOVERY_AUTHORITY_UNREADABLE'
    RUN_UNKNOWN = 'RECOVERY_RUN_UNKNOWN'
    ATTEMPT_UNKNOWN = 'RECOVERY_ATTEMPT_UNKNOWN'
    HANDOFF_PENDING = 'RECOVERY_HANDOFF_PENDING'
    SOURCE_REVISION_CONFLICT = 'RECOVERY_SOURCE_REVISION_CONFLICT'


@dataclass(frozen=True)
class ErrorContract:
    code: str
    category: str
    retryable: bool
    recommended_action: str
    recovery_hint: str
    retryable_before_start: bool = False
    read_retry_action: RecoveryAction | None = None

    def for_effect_outcome(self, outcome: str, *, read_only: bool = False) -> ErrorContract:
        if read_only and self.read_retry_action is not None and outcome != "unknown":
            return replace(self, retryable=True, recommended_action=self.read_retry_action.value)
        if outcome == "not_started" and self.retryable_before_start:
            return replace(self, retryable=True, recommended_action=RecoveryAction.RETRY.value)
        return self


def error_entry(
    code: str,
    category: str,
    action: RecoveryAction,
    hint: str,
    *,
    retryable: bool = False,
    retryable_before_start: bool = False,
    read_retry_action: RecoveryAction | None = None,
) -> ErrorContract:
    """用规范恢复动作登记错误，自动重试由条目明确声明。"""
    return ErrorContract(
        code=code,
        category=category,
        retryable=retryable,
        recommended_action=action.value,
        recovery_hint=hint,
        retryable_before_start=retryable_before_start,
        read_retry_action=read_retry_action,
    )


def error_entries_with_hint(
    codes: tuple[str, ...],
    category: str,
    action: RecoveryAction,
    hint: str,
    *,
    retryable: bool = False,
) -> tuple[ErrorContract, ...]:
    """按原顺序登记使用同一恢复指引的错误码。"""
    return tuple(
        error_entry(code, category, action, hint, retryable=retryable)
        for code in codes
    )
