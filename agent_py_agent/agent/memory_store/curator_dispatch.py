"""核对策展来源和已消费游标，不取得执行权或迁移数据。"""
from __future__ import annotations

import hashlib
import json
import stat
from datetime import date, datetime, timedelta, timezone

from ..common import step_looks
from ..common.cache_freshness import cache_stat_signature
from ..common.json_io import read_json_object_report
from ..common.nofollow_fs import read_tail_snapshot_beneath
from ..common.settled_files import settled_answer
from ..runtime_db.schema import runtime_db_path
from ..user_space import kept_files
from ..user_space.owner_policy import effective_memory_enabled
from .curator_due import (
    compact_thread_stamp,
    daily_finalize_date,
    localized_now,
    next_local_boundary,
    parse_time,
)
from .curator_models import MemoryCuratorState
from .daily_index import daily_index_settled


# 函数用途: 旧版仍可在已入库的目录旁发布文件，两个来源都要核对。
def _disk_stamp(path):
    info = step_looks.entry(path)
    return cache_stat_signature(info) if info is not None else ()


def _stamp(path):
    tok = kept_files.change_token(path)
    if tok is not None:
        return ("kept", int(tok))
    return _disk_stamp(path)


def _stores(home):
    yield home / "conversations"
    yield home / "data/conversations"
    # 只读一小页工作区，超出预算视为证据不足，不把目录前缀签成完整的空闲证明。
    directory = home / "workspace/runtime/workspaces"
    names = step_looks.names(directory, limit=16)
    if len(names) > 16:
        raise OSError("curator workspace revision budget")
    for name in names:
        if step_looks.kind(directory / name) == stat.S_IFDIR:
            yield directory / name / "conversations"


# 函数用途: 原始审计按日原位追加，目录时间只能证明名字没变，不能证明行没变。
def audit_shards(home):
    from .curator_audit_cursor import _AUDIT_CURSOR_PREFIX_MAX_COUNT

    root = home / "audit"
    names = step_looks.names(root, limit=_AUDIT_CURSOR_PREFIX_MAX_COUNT)
    if len(names) > _AUDIT_CURSOR_PREFIX_MAX_COUNT:
        raise OSError("curator audit revision budget")
    return tuple(root / name for name in names if name.endswith(".jsonl"))


# 函数用途: 用候选仓库自己的规范根排除终态归档页和清理队列，旧 JSONL 仍按原件判变。
def _candidate_facts(path, stamp):
    from .candidate_ledger import CandidateRows, read_manifest
    from .candidates import CandidateStoreCorruptError, _terminal_digest, _TerminalIndex

    try:
        header = read_manifest(path)
        if header is None:
            return stamp, False
        if not header["count"]:
            return (), True
        rows = CandidateRows(path, header)
        revision = header["count"], _terminal_digest(rows.index, rows.root)
        terminal = _TerminalIndex.load(rows)
        settled = (terminal is not None and terminal.start == terminal.stop
                   and terminal.hot is None and terminal.damaged is None)
        return revision, settled
    except (CandidateStoreCorruptError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"候选清单不可读 {path}") from error


# 函数用途: 不变的候选清单不重开不可变节点。清单原子替换后重新核对。
def candidate_facts(path):
    stamp = _disk_stamp(path)
    if not stamp or not stamp[2]:
        return (), True
    return settled_answer(f"curator.candidates:{path}", (path,), lambda: _candidate_facts(path, stamp))


# 函数用途: 只看有实际内容的来源，压缩唤醒与待补反馈用原库的键查，不看库和 WAL 时间。
def runtime_work(connection):
    from .promotion import has_pending_memory_feedback_reviews

    if connection is None:
        return 0, False
    wake = connection.execute("SELECT value FROM metadata WHERE key='curator.compact.wake'").fetchone()
    return int(wake[0]) if wake else 0, has_pending_memory_feedback_reviews(connection)


# 函数用途: 派发查证只借一次只读连接，不启用未搬的文件类，不建库。
def dispatch_stamp(home, state, catalog):
    """消息追加同时原子发布线程活动；只看目录代次，不按历史消息文件数扫描。"""
    with kept_files.readonly_probe_scope(home) as connection:
        roots = tuple(_stores(home))
        stores = tuple((str(root), _stamp(root / "messages"), _stamp(root / "threads")) for root in roots)
        if state is None:
            # 发现新工作还要区分旧写者、审计、候选和正式记忆。维护标记、派生库不参与。
            identity = (
                _disk_stamp(home / "memory/curator/state.json"),
                tuple(_disk_stamp(root / "threads") for root in roots),
                tuple((path.name, _disk_stamp(path)) for path in audit_shards(home)),
                candidate_facts(home / "memory/candidates.jsonl")[0],
                _disk_stamp(home / "memory/long_term/memory.jsonl.manifest.json"),
                _disk_stamp(home / "memory/long_term/memory.jsonl"),
                tuple(_disk_stamp(home / name) for name in (
                    "memory/daily", "memory/lessons", "memory/curator/transactions", "USER.md",
                    "data/skill_learning/requests", "data/skill_learning/requests_overflow",
                )),
                runtime_work(connection()),
            )
        else:
            # 拒绝或失败的回执沿用原身份，升级不能清除供应商退避。
            identity = (tuple(state.pending_reasons), sorted(state.pending_reason_generations.items()),
                        state.pending_requested_at, state.compact_wake_generation, state.last_run_at)
    fields = identity, stores, _stamp(home / "memory_policy.json"), catalog
    return hashlib.blake2b(repr(fields).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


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
    revision, compacted = candidate_facts(memory / "candidates.jsonl")
    if (not compacted or (revision and config.auto_promotion_policy != "manual_only"
                          and not ("retry" in cursor and cursor.get("scan_active") is False))
            or step_looks.names(memory / "curator/transactions", limit=1)
            or step_looks.names(memory / "lessons", limit=1)):
        return False
    for file in ("long_term/memory.jsonl", "long_term/memory.jsonl.manifest.json"):
        info = step_looks.entry(memory / file)
        if info is not None and info.st_size:
            return False
    roots = tuple(_stores(home))
    # 日记只剩检索投影要维护，整轮核对过又没人动过就不再为它建代理。
    stores = [root.parent / "local_store/local.db" for root in roots]
    return (not _profile_pending(home, config) and _runtime_quiet(home, state, roots)
            and daily_index_settled(memory / "daily", stores) and _consumed(home, state, config, roots))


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
