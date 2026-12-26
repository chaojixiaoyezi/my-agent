"""每日维护的只读排期依据。不能用于准入、删除、迁移或发表回执。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.cleanup_calendar import DAY_SECONDS
from ..common.nofollow_fs import list_names_beneath, read_bytes_beneath
from ..common.settled_files import settled_answer
from .storage_lanes import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_ENTRIES

_logger = logging.getLogger(__name__)

# measured: 日扫至多连省六次，第七天即使所有代次都相同也全量自愈一次。
_REVIEW_PERIOD_DAYS = 7


# 函数用途: 摘要只比较相等，保留策略和各库都必须来自当前户。
def _digest(values):
    return hashlib.sha256(json.dumps(values, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


# 函数用途: 只查有索引的边界和空表；有未能确定年龄的内容就交回明天的正常维护。
def _runtime(root):
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.schema import one_read_snapshot
    from . import kept_files

    with ExitStack() as reads:
        # 在排期探针里借已有连接。末片仍在 working_on 内，另开普通探针会把冷户写连接停放下来。
        probing, db = kept_files.current_readonly_probe_connection(root)
        if not probing:
            reader = RuntimeRepository(root / 'runtime.db', read_only=True, existing_only=True)
            db = reads.enter_context(reader._runtime_connection())
        if db is None:
            return None
        reads.enter_context(one_read_snapshot(db))
        # 日常唤醒会写 metadata，检查点又会改变主库和 WAL，二者都不是业务代次。
        # 1208 不认识新回执，仍会写任务/执行行和关闭时间。首尾各取一行，不统计历史总数。
        facts = db.execute("""
            SELECT (SELECT closed_at FROM task_runs ORDER BY closed_at LIMIT 1),
                   (SELECT closed_at FROM task_runs ORDER BY closed_at DESC LIMIT 1),
                   EXISTS(SELECT 1 FROM agent_runs WHERE status='created'),
                   EXISTS(SELECT 1 FROM resource_locks),
                   EXISTS(SELECT 1 FROM tool_operations),
                   EXISTS(SELECT 1 FROM runtime_events),
                   EXISTS(SELECT 1 FROM tool_operation_tombstones),
                   EXISTS(SELECT 1 FROM tool_operation_result_blobs),
                   EXISTS(SELECT 1 FROM kept_files),
                   EXISTS(SELECT 1 FROM telemetry_task_calls),
                   EXISTS(SELECT 1 FROM telemetry_segments),
                   EXISTS(SELECT 1 FROM gateway_history_facts),
                   EXISTS(SELECT 1 FROM model_usage_events),
                   EXISTS(SELECT 1 FROM sessiontasklist_entries),
                   EXISTS(SELECT 1 FROM threadlist_entries),
                   EXISTS(SELECT 1 FROM outbox_entries),
                   EXISTS(SELECT 1 FROM ch_delivery_pending)
        """).fetchone()
        oldest = facts[0]
        if any(facts[2:]) or (oldest is not None and not _valid_date(oldest)):
            return None
        tail = []
        for sql in ("SELECT rowid,task_id,updated_at FROM tasks ORDER BY rowid DESC LIMIT 1",
                    "SELECT rowid,agent_run_id,updated_at,status FROM agent_runs ORDER BY rowid DESC LIMIT 1",
                    "SELECT rowid,task_run_id,updated_at,status FROM task_runs ORDER BY rowid DESC LIMIT 1",
                    "SELECT rowid,record_id,created_at FROM llm_call_records ORDER BY rowid DESC LIMIT 1"):
            tail.append(tuple(db.execute(sql).fetchone() or ()))
        # 索引先按户升序、再按时间降序。两个端点同户才可把末项作为整库时间下界。
        newest_call = db.execute("SELECT owner_id,created_at,record_id FROM llm_call_records "
                                 "ORDER BY owner_id,created_at DESC,record_id DESC LIMIT 1").fetchone()
        oldest_call = None
        if newest_call is not None:
            first = db.execute("SELECT owner_id,created_at,record_id FROM llm_call_records "
                               "ORDER BY owner_id DESC,created_at,record_id LIMIT 1").fetchone()
            if newest_call[0] != first[0] or not _valid_date(first[1]):
                return None
            oldest_call = first[1]
            tail.extend((tuple(newest_call), tuple(first)))
        changes = db.execute("SELECT family,enabled,changes,switched_ns FROM kept_families "
                             "ORDER BY family LIMIT ?", (STORAGE_LANE_SLICE_ENTRIES + 1,)).fetchall()
        if len(changes) > STORAGE_LANE_SLICE_ENTRIES:
            return None
        identity = os.lstat(root / 'runtime.db')
        generation = _digest((identity.st_dev, identity.st_ino, tuple(facts[:2]), tail,
                              [tuple(row) for row in changes]))
        return generation, oldest, oldest_call


# 函数用途: 无效的日期撤销排期证明，超长整数也不能影响其它通道。
def _valid_date(value):
    return type(value) in (int, float) and 0 < value < math.inf


# 函数用途: 除本次维护回执自身外，按状态库已提交的逻辑版本认代，关 WAL 不会无故换代。
def _state(root):
    from ..io.readonly_sqlite import readonly_sqlite_connection
    from .core_state import MAINTENANCE

    path = root / 'owner_state.sqlite3'
    try:
        identity = os.lstat(path)
    except FileNotFoundError:  # absent: 尚未迁入的所有者只有原维护文件
        return ()
    with readonly_sqlite_connection(path, stable_wal_snapshot=True, require_private_directory=False) as db:
        row = db.execute("""SELECT epoch,committed_rev - COALESCE(
            (SELECT rev FROM meta WHERE domain=?),0) FROM owner_header WHERE id=1""",
                         (MAINTENANCE.name,)).fetchone()
        if row is None:
            raise ValueError('OWNER_STATE_HEADER_MISSING')
        return identity.st_dev, identity.st_ino, *row


# 函数用途: 只看固定层级、有上限的名字，未知子树的年龄不能由父目录时间代替。
def _contents(root, parts):
    return tuple(list_names_beneath(root, parts, limit=STORAGE_LANE_SLICE_ENTRIES + 1))


# 函数用途: 非按文件年龄清理的目录只承认空来源；带业务记录的通道没有下界时明天照常走。
def _other_lanes(root):
    empty = ('agents', 'artifacts', 'audit', 'capability_requests', 'compact/conversations',
             'conversations', 'data/artifact_backups', 'data/private_interactions', 'data/scheduler',
             'logs', 'runs', 'sessions', 'tasks', 'workspace')
    for name in empty:
        if _contents(root, tuple(name.split('/'))):
            return False
    allowed = {
        'compact': {'conversations'},
        'trash': {'.memory-retention-v2.lock'},
    }
    if any(set(_contents(root, (name,))) - names for name, names in allowed.items()):
        return False
    for name in ('memory/candidates.jsonl', 'memory/ops.jsonl'):
        info = os.lstat(root / name)
        if info.st_size or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
    return True


# 函数用途: 按扫描器同一时间字段读小活动审计文件，老分段和不明记录走下一日原通道。
def _audit(root):
    from ..audit.paths import audit_segment_matches
    from ..memory_store.retention_scan import _timestamp

    path = root / 'audit_log.jsonl'
    names = _contents(root, ())
    if len(names) > STORAGE_LANE_SLICE_ENTRIES or any(
            audit_segment_matches(path, root / name) or name.startswith('runtime.db.corrupt.') for name in names):
        return None
    data = read_bytes_beneath(root, ('audit_log.jsonl',), max_bytes=STORAGE_LANE_SLICE_BYTES)
    if data is None:
        return (), None
    first = None
    for line in data.splitlines():
        row = json.loads(line)
        stamp = _timestamp(row.get('timestamp')) if isinstance(row, dict) else None
        if stamp is None:
            # 原清理器永久保留无可解析时间戳的行。
            continue
        if not math.isfinite(stamp):
            return None
        first = min(first, stamp) if first is not None else stamp
    return hashlib.sha256(data).hexdigest(), first


# 函数用途: 缓存和临时文件以自身修改时刻到龄，包含就地改写；不沿目录或文件链接取证。
def _leaves(root, name):
    names = settled_answer(f'daily leaves\0{root}\0{name}', (root / name,), lambda: _contents(root, (name,)))
    if len(names) > STORAGE_LANE_SLICE_ENTRIES:
        return None
    leaves = []
    for leaf in names:
        info = os.lstat(root / name / leaf)
        signature = cache_stat_signature(info)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not cache_entry_trustworthy(max(signature[3:]))):
            return None
        leaves.append((leaf, signature))
    return _digest(leaves), min((stamp[3] / 1e9 for _, stamp in leaves), default=None)


# 函数用途: 从本轮最后的业务写之后取各库代次和最早到期时刻，不把文件戳当作跨检查点的库版本。
def _sources(root, anchor):
    from ..memory_store.retention_scan import _load_policy
    from .owner_quota import _QUOTA_LEDGER, _read_quota_ledger

    policy, error = settled_answer(f'daily policy\0{root}', (root / 'retention.json',),
                                   lambda: _load_policy(root / 'retention.json'))
    if error is not None or policy.legal_hold or not policy.maintenance_enabled or (
            policy.maintenance_interval_seconds != DAY_SECONDS):
        return None
    identity = os.lstat(root)
    if not stat.S_ISDIR(identity.st_mode):
        return None

    # 函数用途: 配额只记结清的修订号，不在进程里保留对账目录表。
    def revision():
        ledger = _read_quota_ledger(root)
        cursor = ledger.get('reconcile_cursor')
        if (ledger.get('dirty_since') is not None or ledger.get('reservations')
                or not isinstance(cursor, dict) or cursor.get('complete') is not True):
            return None
        return ledger['revision']

    number = settled_answer(f'daily quota\0{root}', (root / _QUOTA_LEDGER,), revision)
    if number is None:
        return None
    # 看目录的那一刻就必须已放稳。没放稳的只用这次列出的事实，不缓存它。
    folders = ('agents', 'artifacts', 'audit', 'capability_requests', 'compact', 'compact/conversations',
               'conversations', 'data/artifact_backups', 'data/private_interactions', 'data/scheduler',
               'logs', 'memory/candidates.jsonl', 'memory/ops.jsonl', 'runs', 'sessions', 'tasks', 'trash', 'workspace')
    if not settled_answer(f'daily roots\0{root}', tuple(root / name for name in folders),
                          lambda: _other_lanes(root)):
        return None
    names = settled_answer(f'daily data\0{root}', (root / 'data',), lambda: _contents(root, ('data',)))
    if set(names) - {
            'maintenance.json', 'maintenance.json.lock', 'retention_scan_cursor.json',
            'retention_scan_cursor.json.lock', 'artifact_backups', 'retired_business',
            'scheduler', 'private_interactions'}:
        return None
    facts = [identity.st_dev, identity.st_ino, number, asdict(policy)]
    # 版本只覆盖业务事实，配额对账本身和维护回执的重新发表不算用户写入。
    for filename in ('runtime.db', 'owner_state.sqlite3'):
        files = (root / filename, root / (filename + '-wal'), root / (filename + '.recovery-intent.json'))
        if filename == 'runtime.db':
            runtime = settled_answer(f'daily runtime\0{root}', files, lambda: _runtime(root))
            if runtime is None:
                return None
        else:
            facts.append(settled_answer(f'daily state\0{root}', files, lambda: _state(root)))
    audit = settled_answer(f'daily audit\0{root}', (root / 'audit_log.jsonl', root),
                           lambda: _audit(root))
    # 取任务保留期作保守下界，物理树退役还要等回收站和另外两个维护周期。
    until = None
    if runtime[2] is not None and policy.audit_days > 0:
        until = runtime[2] + policy.audit_days * DAY_SECONDS
    for source, days in ((runtime[:2], policy.completed_task_days), (audit, policy.security_audit_days),
                         (_leaves(root, 'cache'), policy.cache_days), (_leaves(root, 'tmp'), policy.tmp_days)):
        if source is None:
            return None
        version, earliest = source
        facts.append(version)
        if earliest is not None and days > 0:
            due = earliest + days * DAY_SECONDS
            until = min(until, due) if until is not None else due
    return _digest(facts), until


# 函数用途: 排期证明不可读只撤销省略资格，维护本身仍由原流程处置。
def _generation(root, anchor):
    try:
        return _sources(root, anchor)
    # keep: 只读排期取证失败不能阻断刚成功的维护或把损坏的来源当成空库。
    except (OSError, ValueError, sqlite3.Error, RuntimeError, OverflowError, TypeError) as exc:
        _logger.warning('DAILY_REVIEW_UNAVAILABLE path=%s error=%s，保留原每日排期', root, exc)
        return None


# 函数用途: 回执和配额最后写完后重新观察业务代次；只读时可直接复用这一代文件上的查询。
def confirmed(root, review):
    checked = review.get('checked_at')
    return (_valid_date(checked)
            and _generation(root, checked) == (review.get('generation'), review.get('earliest_at')))


# 函数用途: 仅已结清的每日轮次发表证据，缺一条通道就明确按明天排期。
def record(root: Path, marker: dict):
    marker.pop('daily_review', None)
    if (marker.get('maintenance_partial') is not False or marker.get('status') != 'success'
            or marker.get('apply_outcome') != 'applied' or marker.get('isolated_error_count') != 0
            or marker.get('retention_scan_partial') is not False or marker.get('legal_hold') is not False):
        return
    anchor = marker.get('last_daily_cleanup_at')
    if not _valid_date(anchor):
        return
    proof = _generation(root, anchor)
    generation, until = proof if proof is not None else (None, anchor + DAY_SECONDS)
    marker['daily_review'] = {'epoch': marker['maintenance_epoch'], 'generation': generation,
                              'earliest_at': until, 'checked_at': anchor}


# 函数用途: 只保留本轮已经实际走到的日期，避免正常连省几天被时钟跳跃保护误认为长停机。
def daily_anchor(root: Path, marker: dict, current: float, last: float) -> float:
    review = marker.get('daily_review')
    if (not isinstance(review, dict) or marker.get('maintenance_partial') is not False
            or review.get('epoch') != marker.get('maintenance_epoch') or review.get('checked_at') != last
            or not isinstance(review.get('generation'), str)):
        return last
    until = review.get('earliest_at')
    if 'earliest_at' not in review or (until is not None and not _valid_date(until)) or last > current:
        return last
    # 日期由本次完整轮的绝对时间推得。只在真正核过的一天前进，绝不刷新七天上限。
    dates = settled_answer(f'daily dates\0{root}\0{last}\0{review["generation"]}', (), set)
    previous = max(dates.copy(), default=last)
    if (current < previous + DAY_SECONDS or current > previous + 2 * DAY_SECONDS
            or current >= last + _REVIEW_PERIOD_DAYS * DAY_SECONDS or (until is not None and current >= until)):
        return previous
    if _generation(root, last) != (review['generation'], until):
        return previous
    dates.add(previous + DAY_SECONDS)
    return previous + DAY_SECONDS
