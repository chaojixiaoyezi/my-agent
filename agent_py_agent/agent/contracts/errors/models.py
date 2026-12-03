"""错误码登记共用的结构化合同。"""

from dataclasses import dataclass
from enum import Enum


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
