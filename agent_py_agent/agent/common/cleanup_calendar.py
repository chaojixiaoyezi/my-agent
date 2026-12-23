"""按上次清理的墙钟处理真实停机、误设日期和日期回正；不影响非清理业务。"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .nofollow_fs import ManagedFileReadLimitExceeded, read_bytes_beneath, write_text_atomic_beneath
from .strict_json import load_strict_json

# measured: 2026-12-23 UTC，841 本机合成回执和派工日志前跳 400 天时首片各多删 1 份；次日复查按 86,400 秒换算。
DAY_SECONDS = 86_400


def cleanup_date(last, held_at, current):
    """返回本次日期的预约及原因；同一长停机的保全期从首次看见它算，不随续片滑动。"""
    if last > current:
        return current, 'clock_rollback'
    # 上次已经保全过，一周内又轮到就照常清：用户多、隔几天才轮到一次时，不会一直只记时、永远不清。
    # 隔得更久仍可能是日期又被设错，再保全一次。
    if last and held_at == last and current <= last + 7 * DAY_SECONDS:
        return max(current, last + DAY_SECONDS), 'clock_resume'
    # 现场误设 +400 天已触发过期清理；超过两天只记时，次日再正常清是约定的业务规则。
    if 0 < last < current - 2 * DAY_SECONDS:
        return current, 'clock_gap_preserved'
    return current, 'ordinary'


class CleanupClockRecordError(ValueError):
    """不是本程序发表的有效时钟记录；不覆盖原文件，也不据此删除。"""


@dataclass(frozen=True)
class CleanupPreserved:
    reason: str
    resumes_at: float | None


def preserved_cleanup(root, parts, current, *, max_bytes) -> CleanupPreserved | None:
    try:
        return _note_independent_cleanup(root, parts, current, max_bytes=max_bytes)
    except CleanupClockRecordError as exc:
        return CleanupPreserved(str(exc), None)
    except ManagedFileReadLimitExceeded:
        return CleanupPreserved('CLEANUP_CLOCK_RECORD_TOO_LARGE', None)
    except OSError as exc:
        cause = type(exc).__name__
        if exc.errno is not None:
            cause = f'{cause}_{exc.errno}'
        return CleanupPreserved('CLEANUP_CLOCK_IO_' + cause, None)


def _note_independent_cleanup(root, parts, current, *, max_bytes):
    """在该清理写者原有的写域里发表日期；回执恢复等业务不取这项授权。"""
    raw = read_bytes_beneath(root, parts, max_bytes=max_bytes)
    last, held_at, count = 0.0, None, 0
    record = {}
    if raw is not None:
        try:
            record = load_strict_json(raw)
        except (ValueError, RecursionError) as exc:
            raise CleanupClockRecordError('CLEANUP_CLOCK_UNREADABLE_' + type(exc).__name__) from exc
        if not isinstance(record, dict) or record.get('schema') != 'retention_calendar.v1':
            raise CleanupClockRecordError('CLEANUP_CLOCK_SCHEMA_MISMATCH')
        last, held_at, count = record.get('last_at'), record.get('held_at'), record.get('preserved_gaps')
        if ('held_at' not in record or type(last) not in (int, float) or type(count) is not int or count < 0
                or (held_at is not None and (type(held_at) not in (int, float) or held_at != last))):
            raise CleanupClockRecordError('CLEANUP_CLOCK_STATE_INVALID')
    due, reason = cleanup_date(last, held_at, current)
    if due > current:
        return CleanupPreserved('clock_gap_preserved', due)
    if raw is None or current != last:
        payload = {**record, 'schema': 'retention_calendar.v1', 'last_at': current,
                   'held_at': current if reason == 'clock_gap_preserved' else None,
                   'preserved_gaps': count + int(reason == 'clock_gap_preserved')}
        # 初次、跳日和回正必须耐久；同一正常周期的原子更新时间丢失只会多留一次，不提前删除。
        write_text_atomic_beneath(root, parts, json.dumps(payload), durable=raw is None or reason != 'ordinary')
    if reason == 'clock_gap_preserved':
        return CleanupPreserved(reason, current + DAY_SECONDS)
    return None
