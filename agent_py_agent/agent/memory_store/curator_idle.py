"""用原来的消费游标核对末行。拿不全证据时让策展服务照常判断。"""
from __future__ import annotations

import json
import stat
from datetime import datetime, timedelta, timezone

from ..common import step_looks
from ..common.json_io import read_json_object_report
from ..common.nofollow_fs import read_tail_snapshot_beneath
from ..user_space import kept_files
from ..user_space.owner_policy import effective_memory_enabled
from .curator_dispatch import _stores, audit_shards, candidate_revision, runtime_work
from .curator_due import (
    compact_thread_stamp,
    daily_finalize_date,
    localized_now,
    next_local_boundary,
    parse_time,
)
from .curator_models import MemoryCuratorState


# 函数用途: 只承认证据完整的末行。过长、截断、损坏和找不到原游标都交原采集器处理。
def _at_end(home, path, key, cursor, limit):
    snapshot = read_tail_snapshot_beneath(home, path.relative_to(home).parts, max_bytes=limit)
    if snapshot is None or snapshot.stat.st_nlink != 1:
        return False
    if not snapshot.stat.st_size:
        return not cursor
    data = snapshot.content
    if not cursor or not data.endswith(b"\n"):
        return False
    prefix, separator, line = data[:-1].rpartition(b"\n")
    if not separator and snapshot.stat.st_size > len(data):
        return False
    row = json.loads(line)
    return (isinstance(row, dict) and row.get(key) == cursor
            and (key != "message_id" or row.get("thread_id") == path.stem))


# 函数用途: 与采集器同序核对最后一个审计分片和各线程，目录超出原批次不签空闲。
def _consumed(home, state, config, roots):
    paths = audit_shards(home)
    if paths:
        if not _at_end(home, max(paths), "event_id", state.last_processed_audit_event_id, config.max_input_chars):
            return False
    elif state.last_processed_audit_event_id:
        return False
    remaining = config.batch_message_limit
    for root in roots:
        folder = root / "messages"
        names = step_looks.names(folder, limit=remaining)
        remaining -= len(names)
        if remaining < 0:
            return False
        for name in names:
            if name.endswith(".jsonl"):
                path = folder / name
                cursor = state.per_thread_cursors.get(path.stem)
                if not _at_end(home, path, "message_id", cursor, config.max_input_chars):
                    return False
    return True


# 函数用途: 坏策略不视为已开启，关闭的用户不写日终进度。
def policy_enabled(home):
    policy = read_json_object_report(home / "memory_policy.json", context="gateway.curator.precheck")
    return not policy.load_error and effective_memory_enabled(policy.payload)


# 函数用途: 任何恢复、晋升、反馈或投影维护没有确认完成时不走空日终。
def _quiet_sources(home, state, config):
    cursor = state.candidate_scan_cursor
    if (state.active_lease or state.pending_local_dates or state.pending_reasons
            or state.last_failure_code or state.dispatch_retry or parse_time(state.last_success_at) is None
            or any(cursor.get(key) for key in ("retry", "scan_active", "active", "pending", "partial"))):
        return False
    memory = home / "memory"
    if (step_looks.names(memory / "curator/transactions", limit=1)
            or step_looks.names(memory / "lessons", limit=1)
            or step_looks.names(memory / "daily", limit=1)
            or candidate_revision(memory / "candidates.jsonl")):
        return False
    for file in ("long_term/memory.jsonl", "long_term/memory.jsonl.manifest.json"):
        info = step_looks.entry(memory / file)
        if info is not None and info.st_size:
            return False
    roots = tuple(_stores(home))
    with kept_files.readonly_probe_scope(home) as connection:
        wake, feedback = runtime_work(connection())
        if feedback or wake > state.compact_wake_generation:
            return False
        if step_looks.entry(home / "compact/archive") is not None:
            stamp = int(state.compact_scan_stamp or 0)
            if any(int(compact_thread_stamp(root / "threads") or 0) > stamp for root in roots):
                return False
    return _consumed(home, state, config, roots)


# 函数用途: 只为可核对的成功状态出具空日终依据，绝不把到时、没有租约或没有请求当作已消费。
def idle_window(home, config, timezone_name, now):
    path = home / "memory/curator/state.json"
    info = step_looks.entry(path)
    if (not config.enabled or info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or step_looks.entry(path.with_name("state.corrupt")) is not None or not policy_enabled(home)):
        return None
    report = read_json_object_report(path, context="gateway.curator.idle")
    if report.load_error or not report.payload:
        return None
    state = MemoryCuratorState.from_dict(report.payload)
    if not _quiet_sources(home, state, config):
        return None
    current = localized_now(datetime.fromtimestamp(now, timezone.utc), timezone_name)
    hour = config.daily_finalize_hour
    date = daily_finalize_date(state, current, hour, window_seconds=config.interval_seconds)
    if date:
        # 所有日期共享同一组已到末尾的来源，且没有未完成的本地日期。
        date = (current.date() - timedelta(days=int(current.hour < hour))).isoformat()
    return state, date, next_local_boundary(current, timezone_name, hour)
