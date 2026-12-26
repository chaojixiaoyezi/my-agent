"""用原来的消费游标核对末行。拿不全证据时让策展服务照常判断。"""
from __future__ import annotations

import json
import stat
from datetime import date, datetime, timedelta, timezone

from ..common import step_looks
from ..common.json_io import read_json_object_report
from ..common.nofollow_fs import read_tail_snapshot_beneath
from ..common.settled_files import settled_answer
from ..runtime_db.schema import runtime_db_path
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
def _read_end(home, path, key, cursor, limit):
    snapshot = read_tail_snapshot_beneath(home, path.relative_to(home).parts, max_bytes=limit)
    if snapshot is None or snapshot.stat.st_nlink != 1:
        return False
    if not snapshot.stat.st_size:
        return not cursor
    data = snapshot.content
    if not cursor or not data.endswith(b"\n"):
        return False
    _, separator, line = data[:-1].rpartition(b"\n")
    if not separator and snapshot.stat.st_size > len(data):
        return False
    row = json.loads(line)
    if not isinstance(row, dict) or row.get(key) != cursor:
        return False
    return key != "message_id" or row.get("thread_id") == path.stem


# 函数用途: 复查常驻用户时仍看文件本身，稳定且游标没变的分片不再打开。
def _at_end(home, path, key, cursor, limit):
    return settled_answer(f"curator.eof:{path}:{key}:{cursor}:{limit}", (path,),
                          lambda: _read_end(home, path, key, cursor, limit))


# 函数用途: 与采集器同序核对最后一个审计分片和各线程，目录超出原批次不签空闲。
def _consumed(home, state, config, roots):
    from .curator_inputs import _threads_dir_stamp, checked_thread_revision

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
        if len(names) > remaining and state.checked_threads:
            # 只允许原分页扫描确实走完且全程无输入的这个根复用结果，其他根仍须单独核对。
            with kept_files.readonly_probe_scope(home):
                current = _threads_dir_stamp(root / "threads")
                if checked_thread_revision(root, current) == state.checked_threads:
                    continue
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


# 函数用途: 只按原规则排除未达整理门槛的用户档案，达到任一门槛仍由原服务检查冷却和使用状态。
def _profile_pending(home, config):
    from .user_profile_dream import decision_input_tokens, parse_user_profile_entries

    path = home / "USER.md"
    info = step_looks.entry(path)
    if info is None:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > config.max_input_chars:
        return True
    content = step_looks.private_file(home, ("USER.md",), max_bytes=config.max_input_chars)
    if content is None:
        return True
    text = content.decode("utf-8")
    entries, tokens = config.user_profile_dream_entry_threshold, config.user_profile_dream_token_threshold
    return (entries > 0 and len(parse_user_profile_entries(text)) > entries
            or tokens > 0 and decision_input_tokens(text) > tokens)


# 函数用途: 库和日志的签名只决定是否重读。判定工作仍按压缩代次和反馈键，关 WAL 不产生工作。
def _runtime_quiet(home, state, roots):
    db = runtime_db_path(home)

    # 函数用途: 探针不建库，查清两种独立于消息的唤醒。
    def work():
        with kept_files.readonly_probe_scope(home) as connection:
            return runtime_work(connection())

    if step_looks.entry(home / "compact/archive") is None:
        wake, feedback = settled_answer(f"curator.work:{home}", (db, str(db) + "-wal"), work)
    else:
        with kept_files.readonly_probe_scope(home) as connection:
            wake, feedback = runtime_work(connection())
            stamp = int(state.compact_scan_stamp or 0)
            if any(int(compact_thread_stamp(root / "threads") or 0) > stamp for root in roots):
                return False
    return not feedback and wake <= state.compact_wake_generation


# 函数用途: 任何恢复、晋升、反馈或投影维护没有确认完成时不走空日终。
def _quiet_sources(home, state, config):
    cursor = state.candidate_scan_cursor
    if (state.active_lease or state.pending_local_dates or state.pending_reasons
            or state.last_failure_code or state.dispatch_retry or parse_time(state.last_success_at) is None
            or any("next_id" in item for item in state.compact_consumption_cursors.values())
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
    return (not _profile_pending(home, config) and _runtime_quiet(home, state, roots)
            and _consumed(home, state, config, roots))


# 函数用途: 只为可核对的成功状态出具空日终依据，绝不把到时、没有租约或没有请求当作已消费。
def idle_window(home, config, timezone_name, now):
    path = home / "memory/curator/state.json"
    info = step_looks.entry(path)
    if (not config.enabled or info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or step_looks.entry(path.with_name("state.corrupt")) is not None
            or step_looks.step_real_path(path, strict=True) != path
            or (step_looks.entry(home / "memory_policy.json") is not None and not policy_enabled(home))):
        return None
    source = step_looks.StepFile(path, lambda name: path.read_bytes())
    report = read_json_object_report(source, context="gateway.curator.idle")
    if report.load_error or not report.payload:
        return None
    state = MemoryCuratorState.from_dict(report.payload)
    if state.last_daily_finalize_date:
        date.fromisoformat(state.last_daily_finalize_date)
    if not _quiet_sources(home, state, config):
        return None
    current = localized_now(datetime.fromtimestamp(now, timezone.utc), timezone_name)
    hour = config.daily_finalize_hour
    through = daily_finalize_date(state, current, hour, window_seconds=config.interval_seconds)
    if through:
        # 所有日期共享同一组已到末尾的来源，且没有未完成的本地日期。
        through = (current.date() - timedelta(days=int(current.hour < hour))).isoformat()
    return state, through, next_local_boundary(current, timezone_name, hour)
