"""派生记录的结构化终态、通知与关联身份判据。"""

from __future__ import annotations

import math
from typing import Any

_DERIVED_TERMINAL_STATUSES = frozenset({
    "done", "completed", "succeeded", "failed", "cancelled", "abandoned", "timeout",
    "timed_out", "channel_error", "stopped", "dead_lettered", "ok", "error", "taken_over",
})


# LLM: 只认结构化终态与通知事实；未知/缺状态不推断结束，BLOCKED明确不在终态集合。
# 函数用途: 判断派生快照已结束且没有待收口、待通知工作。
def derived_record_terminal(metadata: dict[str, Any], *, source_type: str | None = None) -> bool:
    status = metadata.get("status")
    if not isinstance(status, str):
        return False
    # Gateway 前台回合可在后台工作仍登记时封存；原关联和通知判据继续保护活跃工作。
    closed_gateway_turn = (source_type == "gateway_request" and status == "work_pending"
                           and metadata.get("turn_phase") == "closed")
    return ((closed_gateway_turn or status.strip().casefold() in _DERIVED_TERMINAL_STATUSES)
            and not derived_notification_pending(metadata))


# LLM: 顶层及声明的有界结构化容器共用同一收口语义；未知通知状态保留，不从正文推断。
# 函数用途: 保住待收口、唤醒和未送达的完成通知。
def derived_notification_pending(metadata):
    return any(_derived_scope_pending(scope) for scope in derived_metadata_scopes(metadata))


# LLM: 只枚举七个声明容器；attributes/metadata内再读一层同名容器，不递归任意JSON或复制正文。
# 函数用途: 共用收口、通知、唤醒及结构化身份的有界读取点。
def derived_metadata_scopes(metadata):
    keys = ("attributes", "conversation_runtime", "closeout", "notification", "wake", "metadata", "scope")
    yield metadata
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, dict):
            yield value
            if key in {"attributes", "metadata"}:
                yield from (nested for name in keys if isinstance(nested := value.get(name), dict))


# LLM: 别名复用原保守语义，三个收口字典含空对象均算欠账；空状态忽略，坏类型和未知非空状态保留。
# 函数用途: 判断一层结构化元数据是否仍有通知或收口欠账。
def _derived_scope_pending(metadata):
    if any(isinstance(metadata.get(key), dict) for key in ("runtime_closeout_pending", "pending_closeout", "closeout_pending")):
        return True
    flags = ("runtime_closeout_pending", "pending_closeout", "closeout_pending", "completion_notice_pending",
             "notification_pending", "notify_pending", "wake_pending", "completion_delivery_pending", "pending_completion_notification")
    if any(metadata.get(key) for key in flags):
        return True
    for key in ("closeout_status", "notification_status", "completion_notification_status", "completion_delivery_status"):
        if key in metadata and (not isinstance(metadata[key], str) or (metadata[key] and metadata[key] not in
                                {"sent", "delivered", "consumed", "done", "completed", "acknowledged", "closed", "settled"})):
            return True
    return metadata.get("completion_notified") is False or metadata.get("parent_notified") is False


# LLM: 0是旧结构的缺省时间而非1970年终态；bool、非有限数和坏时间不能赋予清理资格。
# 函数用途: 读取可信的正数Unix时间。
def derived_timestamp(value):
    try:
        number = float(value) if not isinstance(value, bool) else 0.0
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


# LLM: 创建时间不是终态证明；只取完成/更新字段最新者，缺可信时间才用mtime，坏时间保守保留。
# 函数用途: 判断可信终态是否已离开重建保留窗，不改变归档本身。
def derived_terminal_expired(metadata, cutoff, fallback_timestamp=None, *, source_type: str | None = None):
    if not derived_record_terminal(metadata, source_type=source_type):
        return False
    latest = derived_terminal_timestamp(metadata, fallback_timestamp)
    return latest is not None and latest < cutoff


def derived_terminal_timestamp(metadata, fallback_timestamp=None):
    """The same trusted close clock for expiry and scheduling; neither supplies terminal state."""
    values = [metadata.get(key) for key in ("completed_at", "finished_at", "ended_at", "terminated_at", "settled_at",
                                          "closed_at", "updated_at", "recorded_at", "timestamp")]
    if any(isinstance(value, bool) or (value not in (None, 0, "") and derived_timestamp(value) is None) for value in values):
        return None
    stamps = [stamp for value in values if (stamp := derived_timestamp(value)) is not None]
    return max(stamps) if stamps else derived_timestamp(fallback_timestamp)


# LLM: 根/父运行及root_task_id/parent_task_id共用有界容器读取点；同根活跃项保护旧兄弟，不增加删除权。
# 函数用途: 从各层结构化元数据提取运行/任务/请求关联键。
def derived_run_keys(metadata: dict[str, Any] | None, *, source_id: str = "") -> set[str]:
    keys = ("source_id", "run_id", "task_id", "request_id", "root_id", "parent_id",
            "root_run_id", "parent_run_id", "root_task_id", "parent_task_id")
    values = [source_id, *(scope.get(key) for scope in derived_metadata_scopes(metadata or {}) for key in keys)]
    return {value.strip() for value in values if isinstance(value, str) and value.strip()}
