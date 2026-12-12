"""保留旧轮次的分段寻址、帧读取合同和元数据缺失判定。"""
from __future__ import annotations

from .telemetry_ledger import (
    _frame as _frame,
)
from .telemetry_ledger import (
    _round_parts as _parts,
)
from .telemetry_ledger import (
    _snapshot,
)
from .telemetry_ledger import (
    _sum_usage as _sum_usage,
)
from .telemetry_ledger import (
    _validate_frame as _validate_frame,
)
from .telemetry_ledger import (
    _validate_round as _validate_round,
)
from .telemetry_ledger import (
    add_timeline_round as add_timeline_round,
)


def _segment_parts(task_id, generation):
    if not isinstance(generation, str) or len(generation) != 64 or any(c not in '0123456789abcdef' for c in generation):
        raise ValueError('invalid task round segment generation')
    parts = _parts(task_id)
    return (*parts[:-1], parts[-1][:-6] + '.' + generation + '.jsonl')


def missing_task_metadata(home, task_id, owner_id):
    """首次 JSON 提交失败也不能把已存在的轮次源报成没有任务，不推测缺失的生命周期。"""
    from .task_call_inspector import TaskCallRecord

    try:
        _snapshot(home, task_id)
    except FileNotFoundError:
        return None
    row = TaskCallRecord(task_id, owner_id=owner_id).to_dict()
    row.update(status=None, rounds_coverage=dict(status="unavailable", reason="task_metadata_missing"))
    return row
