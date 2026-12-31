"""沿既有存储维护通道分片维护任务遥测，不在审计查询中修复投影。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
import weakref
import zlib
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from functools import partial
from itertools import count, islice
from pathlib import Path

from ..common import step_looks
from ..common.agent_time import cold_segment_bucket
from ..common.directory_lock import locked_private_directory
from ..common.nofollow_fs import (
    _openat_file,
    _portable_directory,
    append_text_beneath,
    list_names_beneath,
    open_directory_beneath,
    open_private_lock_beneath,
    open_readonly_file_beneath,
    stat_regular_file_beneath,
    unlink_file_beneath,
    write_chunks_atomic_beneath,
)
from ..common.packed_body import unpack
from ..io.readonly_sqlite import _projection_directory, _regular_identity, _verify_sidefiles
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, sqlite_error_details
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_scope import connect_projection_sqlite, ensure_private_sqlite_birth
from ..local_storage.owner_read_index import (
    _OWNER_INDEX_MAX_DOCUMENT_BYTES,
    _OWNER_INDEX_MAX_ROW_BYTES,
    OwnerReadIndex,
)
from ..memory_store.retention_models import MemoryRetentionPolicy
from ..runtime_db.schema import one_read_snapshot
from ..user_space import kept_files
from ..user_space.directory_paging import directory_page
from ..user_space.kept_file_families import KeptFileFamily, extract_user_owner_root
from ..user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest
from .segment_io import append_chunks, encode_json_frame, segment_name, sha256_hex, sync_directory
from .telemetry_ledger import (
    PARTS,
    TELEMETRY_TOTAL_MAX_BYTES,
    TELEMETRY_VOLUME_MAX_BYTES,
    _append_model_run,
    _encode,
    _frame,
    _lock,
    _matches,
    _number,
    _path,
    _public_task_metadata,
    _snapshot,
    _sum_usage,
    _task_summary_line,
    _tool_call_projection_source_revision,
    _usage,
    _validate_frame,
    add_timeline_round,
    maintain_tool_call_projection_lane,
    validate_task_metadata,
)

_RENAME_BY_DIR_FD = os.rename in os.supports_dir_fd
_UNLINK_BY_DIR_FD = os.unlink in os.supports_dir_fd


def _policy(home, max_bytes=None):
    owner = Path(home.owner_home_dir)
    parts = Path(home.owner_retention_json).relative_to(owner).parts
    try:
        descriptor = open_readonly_file_beneath(owner, parts)
    except FileNotFoundError:
        return MemoryRetentionPolicy(), 0
    try:
        size = os.fstat(descriptor).st_size
        if size > _OWNER_INDEX_MAX_ROW_BYTES:
            raise ValueError('retention policy exceeds row byte budget')
        if max_bytes is not None and size > max_bytes:
            raise ValueError('retention policy exceeds remaining byte budget')
        raw = os.pread(descriptor, size + 1, 0)
        return MemoryRetentionPolicy.from_payload(json.loads(raw)), len(raw)
    finally:
        os.close(descriptor)


def _canonical_terminal(home, row):
    """准确运行身份缺失时保留；绝不以诊断终态代替规范执行证明。"""
    try:
        from ..runtime_db.repository import RuntimeRepository, _preview_task_run_agent_tree
        from ..runtime_db.schema import runtime_db_path

        owner = Path(home.owner_home_dir)
        path = runtime_db_path(owner)
        root = str(row.get('root_run_id') or '')
        if not root:
            return False
        # 普通文件描述符的关闭会释放本进程的 SQLite 锁。只查身份，借用期间由 SQLite 持有库。
        parts = path.relative_to(owner).parts
        identity = stat_regular_file_beneath(owner, parts)
        repo = RuntimeRepository(path, read_only=True, existing_only=True)
        with repo._runtime_read_snapshot() as connection:
            run = connection.execute(
                'SELECT tr.task_run_id, tr.task_id, tr.closed_at, t.owner_id FROM task_runs tr '
                'JOIN tasks t ON t.task_id=tr.task_id WHERE tr.task_run_id='
                '(SELECT task_run_id FROM agent_runs WHERE run_id=? LIMIT 1)', (root,),
            ).fetchone()
            if (run is None or run['task_id'] != row['task_id'] or not run['closed_at']
                    or run['owner_id'] != row.get('owner_id')):
                return False
            if connection.execute('SELECT 1 FROM task_runs WHERE task_id=? AND closed_at=0 LIMIT 1',
                                  (row['task_id'],)).fetchone() is not None:
                return False
            preview = _preview_task_run_agent_tree(connection, run['task_run_id'])
            current = stat_regular_file_beneath(owner, parts)
            return (preview.get('eligible') is True and current.st_nlink == 1
                    and (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino))
    except (ImportError, AttributeError, KeyError, OSError, ValueError, RuntimeError, sqlite3.Error):  # keep: 终态证据不完整时保留原任务和轮次。
        return False


def _advance(request, owner, domain, parts, *, validator=None, remaining_bytes):
    """每次最多解析一条且共享剩余字节/时间，不启动第二套预算或循环。"""
    def operation():
        index = OwnerReadIndex(owner)
        remaining_ms = request.budget.remaining_ms()
        max_ms = 1500 if math.isinf(remaining_ms) else max(1, int(remaining_ms))
        view = index.advance(domain, parts, validator=validator, max_rows=1,
                             max_bytes=remaining_bytes, max_ms=max_ms)
        return view, index._last_advance_work
    return request.run_write(operation)


def _advance_query_index(request, previous):
    """审计查询的索引先接上新明细，和保全时走同一条通道。来源没变就不开库，变了最多用本拍一半。"""
    revision = _tool_call_projection_source_revision(request.home)
    if previous.get('complete') is True and previous.get('revision') == revision:
        return previous, dict(items=0, bytes=0, errors=[])
    whole = request.budget
    receipt = maintain_tool_call_projection_lane(replace(request, cursor=previous, budget=whole.capped(
        items=max(1, (whole.max_items or 128) // 2), size=max(1, (whole.max_bytes or 8388608) // 2),
        ms=min(whole.remaining_ms(), 1500) / 2)))
    return {**receipt['cursor'], 'revision': revision}, receipt


# LLM: 同名投影通道（telemetry_ledger.maintain_tool_call_projection_lane）与本通道共用 task_call_telemetry 游标；
#   可删与不可删在拍间切换时，留下的是对方的续点（live 克隆实测过 'sealed'）。那份续点就是索引的，清理从头扫描（幂等）。
#   以前索引只在清理走到 tools 阶段时接一行，目录项多的账号几天轮不到一次，审计查询越落越远。
def maintain_task_call_telemetry_lane(request: StorageLaneRequest) -> dict:
    """先让审计查询的索引跟上，再退休旧账。两个续点都在原 maintenance.json 的这一份游标里。"""
    whole = request.budget
    if whole.exhausted():
        return dict(cursor=dict(request.cursor), complete=False, items=0, bytes=0, deferred_reason='budget')
    cursor = dict(request.cursor)
    index = cursor.pop('index', {})
    if cursor.get('phase') in {'active', 'sealed'}:
        index, cursor = cursor, {'phase': 'tasks'}
    index, used = _advance_query_index(request, index)
    rest = StorageLaneBudget(None if whole.max_items is None else whole.max_items - used['items'],
                             None if whole.max_bytes is None else whole.max_bytes - used['bytes'], whole.deadline)
    result = _retire_task_calls(replace(request, cursor=cursor, budget=rest))
    result['cursor']['index'] = index
    result['items'] += used['items']
    result['bytes'] += used['bytes']
    if used['errors']:
        result['errors'] = [*used['errors'], *result.get('errors', [])]
    result['complete'] = result['complete'] and index.get('complete') is True
    return result


def _retire_task_calls(request: StorageLaneRequest) -> dict:
    """每个目录项一拍，游标由原 maintenance.json 发布；未知只保护相应任务。"""
    cursor = dict(request.cursor)
    result = dict(cursor=cursor, complete=False, items=0, bytes=0, protected=0, deleted_items=0)
    if request.budget.exhausted():
        result['deferred_reason'] = 'budget'
        return result
    owner = Path(request.home.owner_home_dir)
    if cursor.get('complete'):
        # 调度器已结清上一轮，本次重新入队时才从头评估留存。
        cursor.clear()
    phase = cursor.get('phase', 'packed')
    if phase == 'legacy_pack':
        return _maintain_legacy_task_calls(request, owner, result)
    try:
        policy, cost = _policy(request.home, request.budget.max_bytes)
        result['bytes'] += cost
    except (OSError, ValueError, TypeError):
        result['deferred_reason'] = 'retention_policy_unknown'
        return result
    if not policy.maintenance_enabled:
        result.update(complete=True, deferred_reason='maintenance_disabled')
        return result
    if request.legal_hold or policy.legal_hold:
        _slice_workers.permission(owner.absolute(), 'day', SEGMENT_BYTES, GRACE_SECONDS,
                                  request.now, False, policy.legal_hold_task_ids)
        result.update(complete=True, deferred_reason='legal_hold')
        return result
    if phase == 'packed':
        if 'after_task' not in cursor:
            from .waiting_rounds import take_before_reading

            take_before_reading(owner)  # 每轮维护先把排着的明细收进冷段，说话少的人也不会一直排着
        return _maintain_packed(request, owner, policy, result)
    if phase == 'segments':
        return _retire_segment(request, owner, policy, result)
    if phase not in {'tasks', 'tools'}:
        raise ValueError('invalid task telemetry maintenance phase')
    if 'repair_summaries' not in cursor:
        try:
            descriptor = open_readonly_file_beneath(owner, (*PARTS, 'task_calls_index.jsonl'))
        except FileNotFoundError:
            cursor['repair_summaries'] = True
        else:
            os.close(descriptor)
            cursor['repair_summaries'] = False
    parts = (*PARTS, 'task_calls') if phase == 'tasks' else PARTS
    names, position, done = directory_page(owner, parts, cursor.get('scan', {}), 1)
    result['items'] = position.pop('last_scanned', len(names))
    cursor.update(phase=phase, scan=position)
    if not names:
        if done and phase == 'tasks':
            cursor.update(phase='tools', scan={})
        elif done:
            cursor.update(phase='legacy_pack',scan={})
        return result
    name = names[0]
    if phase == 'tools':
        summary = re.fullmatch(r'task_calls_index\.(\d{19})\.jsonl', name)
        if summary:
            if (policy.audit_days > 0 and not policy.legal_hold_task_ids
                    and int(summary[1]) / 1e9 < request.now - policy.audit_days * 86400):
                def retire_summary():
                    with _lock(owner):
                        remaining = None if request.budget.max_bytes is None else max(0, request.budget.max_bytes - result['bytes'])
                        current_policy, cost = _policy(request.home, remaining)
                        result['bytes'] += cost
                        if not cost or current_policy != policy:
                            return
                        try:
                            unlink_file_beneath(owner, (*PARTS, name))
                        except FileNotFoundError:
                            return
                        result['deleted_items'] += 1
                try:
                    request.run_write(retire_summary)
                except (OSError, ValueError):
                    result['deferred_reason'] = 'summary_retention_unavailable' 
        return result
    if name.endswith('.rounds.jsonl') or re.fullmatch(r'.+\.rounds\.[0-9a-f]{64}\.jsonl', name):
        source, domain, validator = (*parts, name), 'task_rounds', _validate_frame
    elif name.endswith('.json'):
        source, domain, validator = (*parts, name), None, None
    else:
        return result
    descriptor = -1
    try:
        descriptor = open_readonly_file_beneath(owner, source)
        size = os.fstat(descriptor).st_size
        allowance = None if request.budget.max_bytes is None else request.budget.max_bytes - result['bytes']
        if allowance is not None and (allowance <= 0 or domain is None and size > allowance):
            # 保留本项续点，不能因预算不足跳过它。
            cursor['scan'] = dict(request.cursor.get('scan', {}))
            result['deferred_reason'] = 'byte_budget'
            return result
        if domain:
            if not request.budget.exhausted(result['items'], result['bytes']):
                remaining = min(size, allowance if allowance is not None else size)
                view, work = _advance(request, owner, domain, source, validator=validator, remaining_bytes=max(1, remaining))
                result['bytes'] += work['bytes']
                result['items'] += work['items']
                if view['status'] == 'partial':
                    cursor['scan'] = dict(request.cursor.get('scan', {}))
                    result['deferred_reason'] = 'projection_partial'
            return result
        if size > _OWNER_INDEX_MAX_ROW_BYTES:
            result['protected'] += 1
            result['deferred_reason'] = 'task_metadata_size_limit'
            return result
        raw = os.pread(descriptor, size + 1, 0)
        result['bytes'] += len(raw)
        row = json.loads(raw)
        task_id = name[:-5]
        if row.get('task_id') != task_id or row.get('schema') != 'task_call_telemetry.v1':
            raise ValueError('task metadata identity mismatch')
        if cursor.get('repair_summaries'):
            def repair():
                with _lock(owner):
                    remaining = None if request.budget.max_bytes is None else max(0, request.budget.max_bytes - result['bytes'])
                    ceiling = (_OWNER_INDEX_MAX_DOCUMENT_BYTES if remaining is None
                               else min(remaining, _OWNER_INDEX_MAX_DOCUMENT_BYTES))
                    current = read_task_metadata(owner, task_id, max_bytes=ceiling, owner_id=row.get('owner_id', ''))
                    if current is not None:
                        result['bytes'] += len(_encode(current).encode())
                        append_task_summary(owner, current)
            request.run_write(repair)
        # 旧正文与头在冷静期内均保留。由合包回执复核删除，再从规范身份退休已合包的轮次。
        result['protected'] += 1
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        result['protected'] += 1
        result['deferred_reason'] = 'task_telemetry_source_' + type(error).__name__
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return result


def advance_legacy_pack_without_unlink(request, result):
    """复用旧格式封段的持久续点和本拍投影剩余额度。"""
    cursor = result['cursor']
    if cursor.get('legacy_pack_complete') is True:
        if result['complete']:
            cursor.pop('legacy_pack_complete')
        return
    if request.legal_hold:
        return
    budget = request.budget
    if budget.exhausted(result['items'], result['bytes']):
        result['complete'] = False
        return
    owner = Path(request.home.owner_home_dir)
    config = request.config

    def migrate():
        remaining = None if budget.max_bytes is None else budget.max_bytes - result['bytes']
        try:
            current, cost = _policy(request.home, remaining)
        except (OSError, ValueError, TypeError):
            result.setdefault('deferred_reason', 'retention_policy_unknown')
            return None
        result['bytes'] += cost
        if not current.maintenance_enabled or current.legal_hold:
            return None
        entries = 128 if budget.max_items is None else min(128, budget.max_items - result['items'])
        return compact_legacy_task_calls_slice(
            owner,
            max_entries=entries,
            max_ms=0 if budget.exhausted(result['items'], result['bytes']) else int(min(75, budget.remaining_ms())),
            period=config.cold_segment_period,
            max_bytes=config.cold_segment_max_bytes or SEGMENT_BYTES,
            unlink_grace_seconds=config.legacy_segment_unlink_grace_days * 86400,
            now=request.now,
            allow_unlink=False,
            legal_hold_task_ids=current.legal_hold_task_ids,
        )

    packed = request.run_write(migrate)
    if packed is not None:
        result['items'] += packed['scanned']
        complete = packed['complete'] and not (packed['pending'] or packed['errors'])
        if complete:
            cursor['legacy_pack_verified'] = True
        if complete and not result['complete']:
            # 伴生文件变化可能使工具投影尚未走完；让它先在静止的目录中完成分页。
            cursor['legacy_pack_complete'] = True
        result['complete'] &= complete
        result['errors'] = (result['errors'] + [
            {'code': 'TASK_PACK_SOURCE_SKIPPED', **error} for error in packed['errors']
        ])[:16]


def _maintain_legacy_task_calls(request, owner, result):
    """只在当次 owner 写门内推进，物理删除权限不交给后台线程。"""
    config = request.config
    period = getattr(config, 'cold_segment_period', 'day')
    size = getattr(config, 'cold_segment_max_bytes', 0) or SEGMENT_BYTES
    grace_days = getattr(config, 'legacy_segment_unlink_grace_days', GRACE_SECONDS // 86400)
    if type(grace_days) is not int or grace_days < 0:
        result['deferred_reason'] = 'TASK_PACK_INVALID_UNLINK_GRACE_DAYS'
        return result
    grace = grace_days * 86400
    if request.legal_hold:
        _slice_workers.permission(owner.absolute(), period, size, grace, request.now, False, ())
        result.update(complete=True, deferred_reason='legal_hold')
        return result

    def migrate():
        try:
            current, cost = _policy(request.home, request.budget.max_bytes)
        except (OSError, ValueError, TypeError):
            result['deferred_reason'] = 'retention_policy_unknown'
            return None
        result['bytes'] += cost
        if not current.maintenance_enabled or current.legal_hold:
            _slice_workers.permission(owner.absolute(), period, size, grace, request.now, False,
                                      current.legal_hold_task_ids)
            result.update(complete=True, deferred_reason='legal_hold' if current.legal_hold else 'maintenance_disabled')
            return None
        if request.budget.exhausted(size=result['bytes']):
            result['deferred_reason'] = 'budget'
            return None
        _, unlink = _slice_workers.permission(owner.absolute(), period, size, grace, request.now, True,
                                              current.legal_hold_task_ids)
        return _compact_legacy_slice(
            owner,
            max_entries=min(request.budget.max_items or 128, 128),
            max_ms=int(min(75, request.budget.remaining_ms())),
            period=period,
            max_bytes=size,
            unlink_grace_seconds=grace,
            now=request.now,
            unlink=unlink,
        )

    packed = request.run_write(migrate)
    if packed is not None:
        result.update(items=packed['scanned'], deleted_items=packed['unlinked'],
                      protected=packed['retained'] + packed['skipped'])
        if packed['errors']:
            result['errors'] = [
                {'code': 'TASK_PACK_SOURCE_SKIPPED', **error} for error in packed['errors']
            ]
        if packed['complete'] and not (packed['pending'] or packed['errors']):
            result['cursor']['complete'] = True
            result['complete'] = True
    return result


def append_task_summary(owner, row):
    """追加脱敏摘要，先按既有卷上限封存。"""
    blob = _task_summary_line(row)
    rotate_task_summary(owner)
    append_text_beneath(owner, (*PARTS, "task_calls_index.jsonl"), blob)


def rotate_task_summary(owner):
    """只封存当前摘要卷，不读历史；封卷后由原维护通道分片处理。"""
    parts = (*PARTS, 'task_calls_index.jsonl')
    try:
        descriptor = open_readonly_file_beneath(owner, parts)
    except FileNotFoundError:
        return
    try:
        size = os.fstat(descriptor).st_size
    finally:
        os.close(descriptor)
    if size < TELEMETRY_VOLUME_MAX_BYTES:
        return
    import time
    target = f'task_calls_index.{time.time_ns():019d}.jsonl'
    if _RENAME_BY_DIR_FD:
        directory = open_directory_beneath(owner, PARTS)
        try:
            os.rename(parts[-1], target, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            os.close(directory)
    else:
        directory = _portable_directory(owner, PARTS, create=False)
        os.rename(directory / parts[-1], directory / target)


# 偏移索引只发表已经刷盘的帧。原件保留单独的回执，后续新写不能缩短它的冷静期。
SEGMENT_BYTES = 50 * 1024 * 1024
# 未显式传入部署策略的调用沿用七天旧文件回滚冷静期。
GRACE_SECONDS = 7 * 86400
_SEGMENTS = (*PARTS, 'task_calls_segments')
_PACK_INDEX = (*PARTS, 'task_calls.sqlite3')
_ROLLBACK_CATALOG = (*_SEGMENTS, '.rollback-catalog')
_HEAD_PROGRESS = 'task_head_progress:'
_ROLLBACK_PREPARED = 'rollback_unpacked'
_RETIREMENT_HEAD_CHECKPOINT = 'retirement_head_checkpoint'
_PENDING_PUBLICATION = 'native_sparse_round_publication'
_PUBLICATION_PREFIX = b'{"published":'
_UNPUBLISHED_FRAME = _PUBLICATION_PREFIX + b'0,'
_PUBLISHED_FRAME = _PUBLICATION_PREFIX + b'1,'
_RETIRING = 'segment_retirement:'  # 在原 progress 表登记退役意图，旧索引无需重建。
_LEGACY = (*PARTS, 'task_calls')
_BASE = '/'.join(_LEGACY) + '/'
_SEGMENT = re.compile(r'(?:day|week)-\d{4}-\d{2}-\d{2}-\d{16}\.jsonl\Z')
_TASK = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}'
_META = re.compile(rf'({_TASK})\.json\Z')
_ROUNDS = re.compile(rf'({_TASK})\.rounds(?:\.([0-9a-f]{{64}}))?\.jsonl\Z')
_MAX_BODY = TELEMETRY_VOLUME_MAX_BYTES + _OWNER_INDEX_MAX_DOCUMENT_BYTES
_MAX_FRAME = (_MAX_BODY + 2) // 3 * 4 + 2048
_POINTER = 'segment,offset,length,sha256,original_relpath,updated_at,packed_at'
_COLUMNS = '''segment TEXT NOT NULL, offset INTEGER NOT NULL, length INTEGER NOT NULL,
              sha256 TEXT NOT NULL, original_relpath TEXT NOT NULL, updated_at INTEGER NOT NULL,
              packed_at REAL NOT NULL'''
_SCHEMA = f'''
CREATE TABLE segments(name TEXT PRIMARY KEY, bucket TEXT NOT NULL, serial INTEGER NOT NULL UNIQUE,
                      size INTEGER NOT NULL, packed_at REAL NOT NULL, mtime_ns INTEGER NOT NULL,
                      last_offset INTEGER NOT NULL, tail_sha TEXT NOT NULL);
CREATE INDEX segment_bucket ON segments(bucket,serial);
CREATE TABLE task_calls(task_id TEXT PRIMARY KEY, {_COLUMNS}, owner_id TEXT, status TEXT,
                        trigger_kind TEXT, started_at REAL, ended_at REAL, partial INTEGER NOT NULL);
CREATE INDEX partial_tasks ON task_calls(task_id) WHERE partial=1;
CREATE INDEX task_order ON task_calls(started_at,task_id);
CREATE INDEX task_owner ON task_calls(owner_id);
CREATE INDEX task_status ON task_calls(status,started_at,task_id);
CREATE INDEX task_trigger ON task_calls(trigger_kind,started_at,task_id);
CREATE INDEX task_segment ON task_calls(segment,task_id);
CREATE TABLE rounds(task_id TEXT NOT NULL, generation TEXT NOT NULL, pos INTEGER NOT NULL,
                    first_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL, raw_size INTEGER NOT NULL,
                    {_COLUMNS}, PRIMARY KEY(task_id,generation,pos)) WITHOUT ROWID;
CREATE INDEX round_page ON rounds(task_id,generation,last_seq);
CREATE INDEX round_segment ON rounds(segment,task_id);
CREATE TABLE legacy(name TEXT PRIMARY KEY, stamp TEXT NOT NULL, {_COLUMNS});
CREATE INDEX legacy_segment ON legacy(segment);
CREATE TABLE pieces(name TEXT NOT NULL,pos INTEGER NOT NULL,raw_size INTEGER NOT NULL,
                    generation TEXT NOT NULL,first_seq INTEGER NOT NULL,last_seq INTEGER NOT NULL,
                    {_COLUMNS}, PRIMARY KEY(name,pos)) WITHOUT ROWID;
CREATE INDEX piece_segment ON pieces(segment);
CREATE TABLE verified(name TEXT NOT NULL,segment TEXT NOT NULL,stamp TEXT NOT NULL,
                      PRIMARY KEY(name,segment)) WITHOUT ROWID;
CREATE TABLE progress(key TEXT PRIMARY KEY, value TEXT NOT NULL);
PRAGMA user_version=1;
'''


class _PackIndex:
    def __init__(self, connection, version):
        self.connection = connection
        self.version = version

    def execute(self, sql, parameters=()):
        if self.version == 2:
            # 旧版只在写入口核对 user_version。读入口也必须见不到新版定位表。
            sql = re.sub(r'\b(task_calls|rounds)\b', r'\1_v2', sql)
        return self.connection.execute(sql, parameters)

    def set_progress_handler(self, callback, instructions):
        self.connection.set_progress_handler(callback, instructions)

    def fence_sparse_frames(self):
        if self.version == 1:
            self.connection.execute('ALTER TABLE task_calls RENAME TO task_calls_v2')
            self.connection.execute('ALTER TABLE rounds RENAME TO rounds_v2')
            self.connection.execute('PRAGMA user_version=2')
            self.connection.commit()
            self.version = 2
            self.connection.execute('BEGIN IMMEDIATE')


class _SegmentWrite(_PackIndex):
    """同笔元数据和轮次合用一次刷盘；换段时先刷前一段，始终只钉住一个描述符。"""

    def __init__(self, owner, connection, version):
        super().__init__(connection, version)
        self.owner = owner
        self.name = None
        self.fd = None
        self.fresh = False
        self.sparse_publication = False

    def dirty(self, name, fd, fresh):
        if self.name != name:
            self.flush()
            self.fd = os.dup(fd)
            self.name = name
            self.fresh = fresh

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
            self.name = None

    def flush(self):
        if self.fd is None:
            return
        try:
            os.fsync(self.fd)
            if self.fresh:
                for parts in (_SEGMENTS, PARTS):
                    sync_directory(self.owner, parts)
        finally:
            self.close()


def _confirm_sparse_publication(owner, db):
    pending = db.execute('SELECT value FROM progress WHERE key=?', (_PENDING_PUBLICATION,)).fetchone()
    if pending is None:
        return
    record = json.loads(pending[0])
    if not isinstance(record, list) or len(record) not in (3, 4):
        raise ValueError('TASK_PACK_INVALID_PENDING_PUBLICATION')
    name, offset, length = record[:3]
    digest = record[3] if len(record) == 4 else None
    if (
        not isinstance(name, str) or not _SEGMENT.fullmatch(name)
        or type(offset) is not int or offset < 0 or type(length) is not int or not 0 < length <= _MAX_FRAME
        or (len(record) == 4 and (not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)))
    ):
        raise ValueError('TASK_PACK_INVALID_PENDING_PUBLICATION')
    tail = db.execute('SELECT * FROM segments WHERE name=?', (name,)).fetchone()
    if tail is None or offset + length > tail['size'] or not 0 < tail['size'] - tail['last_offset'] <= _MAX_FRAME:
        raise ValueError('TASK_PACK_INVALID_PENDING_PUBLICATION')
    is_tail = offset == tail['last_offset']
    if (is_tail and offset + length != tail['size']) or (not is_tail and offset + length > tail['last_offset']):
        raise ValueError('TASK_PACK_INVALID_PENDING_PUBLICATION')
    directory = open_directory_beneath(owner, _SEGMENTS)
    try:
        fd = _openat_file(directory, name, os.O_RDWR, 0o600)
        try:
            info = os.fstat(fd)
            if info.st_size < tail['size'] or info.st_nlink != 1:
                raise ValueError('TASK_PACK_PENDING_PUBLICATION_SOURCE_CHANGED')
            line = os.pread(fd, length, offset)
            original = _UNPUBLISHED_FRAME + line[len(_UNPUBLISHED_FRAME):]
            original_digest = sha256_hex(original)
            if (
                len(line) != length or not line.startswith((_UNPUBLISHED_FRAME, _PUBLISHED_FRAME))
                or (is_tail and original_digest != tail['tail_sha'])
                or (digest is not None and original_digest != digest)
            ):
                raise ValueError('TASK_PACK_PENDING_PUBLICATION_TAIL_CHANGED')
            envelope, raw = _decode_frame(line)
            if not is_tail:
                last = os.pread(fd, tail['size'] - tail['last_offset'], tail['last_offset'])
                if sha256_hex(last) != tail['tail_sha']:
                    raise ValueError('TASK_PACK_PENDING_PUBLICATION_TAIL_CHANGED')
                if digest is None:
                    # 旧回执不带帧摘要，须由原事务留下的轮次定位证明中间帧。
                    leaf = envelope['original_relpath'][len(_BASE) :]
                    task_id, _ = _name_kind(leaf)
                    generation, _, _ = _round_range(raw, envelope['pos'], leaf)
                    pointer = db.execute(
                        'SELECT segment,offset,length,sha256,updated_at,packed_at,original_relpath FROM rounds '
                        'WHERE task_id=? AND generation=? AND pos=?',
                        (task_id, generation, envelope['pos']),
                    ).fetchone()
                    if pointer is None or tuple(pointer) != (
                        name, offset, length, envelope['sha256'], envelope['updated_at'], envelope['packed_at'],
                        envelope['original_relpath'],
                    ):
                        raise ValueError('TASK_PACK_PENDING_PUBLICATION_TAIL_CHANGED')
            if line.startswith(_UNPUBLISHED_FRAME):
                if os.pwrite(fd, b'1', offset + len(_PUBLICATION_PREFIX)) != 1:
                    raise OSError('TASK_PACK_PUBLICATION_SHORT_WRITE')
                line = _PUBLISHED_FRAME + line[len(_UNPUBLISHED_FRAME):]
            os.fsync(fd)
            after = os.fstat(fd)
            if (after.st_size, after.st_nlink) != (info.st_size, 1):
                raise ValueError('TASK_PACK_PENDING_PUBLICATION_SOURCE_CHANGED')
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    db.execute('UPDATE segments SET mtime_ns=?,tail_sha=? WHERE name=?',
               (after.st_mtime_ns, sha256_hex(line) if is_tail else tail['tail_sha'], name))
    db.execute('DELETE FROM progress WHERE key=?', (_PENDING_PUBLICATION,))


def _check_missing_pack_index(owner):
    try:
        fd = open_directory_beneath(owner, _SEGMENTS)
    except FileNotFoundError:
        return
    try:
        with os.scandir(fd) as entries:
            # 没有索引时，任一目录项都不足以证明不存在已合包记录。
            if next(entries, None) is not None:
                raise ValueError('TASK_PACK_INDEX_MISSING: unpack the self-describing segments')
    finally:
        os.close(fd)


_TELEMETRY_MARKER_FAMILY = KeptFileFamily(
    name='user_task_calls_telemetry',
    scope='user',
    relative_dir=('data', 'telemetry'),
    filename_suffix='task_calls.sqlite3',
)
_RUNTIME_SQL_RE = re.compile(
    r"'(?:''|[^'])*'|\b(segments|task_calls|rounds|legacy|pieces|verified|progress)\b"
)
_TELEMETRY_TABLES = (
    'telemetry_segments',
    'telemetry_task_calls',
    'telemetry_rounds',
    'telemetry_legacy',
    'telemetry_pieces',
    'telemetry_verified',
    'telemetry_progress',
)


def _translate_telemetry_sql(sql: str) -> str:
    return _RUNTIME_SQL_RE.sub(
        lambda m: f'telemetry_{m.group(1)}' if m.group(1) is not None else m.group(0),
        sql,
    )


def _runtime_owner_root(owner: Path) -> Path | None:
    resolved = Path(owner).absolute()
    split = extract_user_owner_root(resolved.parts)
    if split is None or split[1] != ():
        return None
    return split[0]


class _RuntimePackIndex:
    def __init__(self, connection):
        self.connection = connection
        self.deferred_vacuum = None

    def execute(self, sql, parameters=()):
        stripped = sql.strip()
        if stripped.upper().startswith('PRAGMA INCREMENTAL_VACUUM'):
            self.deferred_vacuum = stripped
            cur = self.connection.cursor()
            cur.row_factory = sqlite3.Row
            return cur.execute('SELECT 0 WHERE 0')
        cur = self.connection.cursor()
        cur.row_factory = sqlite3.Row
        return cur.execute(_translate_telemetry_sql(sql), parameters)

    def set_progress_handler(self, callback, instructions):
        self.connection.set_progress_handler(callback, instructions)

    def fence_sparse_frames(self):
        return None


class _RuntimeSegmentWrite(_RuntimePackIndex):
    def __init__(self, owner, connection):
        super().__init__(connection)
        self.owner = owner
        self.name = None
        self.fd = None
        self.fresh = False
        self.sparse_publication = False

    def dirty(self, name, fd, fresh):
        if self.name != name:
            self.flush()
            self.fd = os.dup(fd)
            self.name = name
            self.fresh = fresh

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
            self.name = None

    def flush(self):
        if self.fd is None:
            return
        try:
            os.fsync(self.fd)
            if self.fresh:
                for parts in (_SEGMENTS, PARTS):
                    sync_directory(self.owner, parts)
        finally:
            self.close()


def _remaining_pack_wait_ms(deadline):
    return max(0, int((deadline - time.monotonic()) * 1000))


def _adopt_legacy_pack_index(owner_root, deadline, dst, first, older):
    path = owner_root.joinpath(*_PACK_INDEX)
    if not os.path.lexists(path):
        if path.parent.is_dir():
            _verify_sidefiles(path, transient_unlinked=True)
        if first:
            _check_missing_pack_index(owner_root)
        return
    with _projection_directory(path, read_only=False) as (_parent, verify):
        identity = _regular_identity(path, require_owner=True)
        _verify_sidefiles(path, transient_unlinked=True)
        with older.database(path, timeout=max(0.0, deadline - time.monotonic())) as src:
            verify()
            if _regular_identity(path, require_owner=True) != identity:
                raise ValueError('TASK_PACK_INDEX_REPLACED')
            if src is None:
                _check_missing_pack_index(owner_root)
                return
            version = src.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                _check_missing_pack_index(owner_root)
                if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
                    raise ValueError('TASK_PACK_INDEX_SCHEMA: original preserved=1; unversioned tables')
                return
            if version not in (1, 2):
                raise ValueError('TASK_PACK_INDEX_SCHEMA: unsupported version')
            layouts = (
                ('segments', 'name,bucket,serial,size,packed_at,mtime_ns,last_offset,tail_sha'),
                ('task_calls', f'task_id,{_POINTER},owner_id,status,trigger_kind,started_at,ended_at,partial'),
                ('rounds', f'task_id,generation,pos,first_seq,last_seq,raw_size,{_POINTER}'),
                ('legacy', f'name,stamp,{_POINTER}'),
                ('pieces', f'name,pos,raw_size,generation,first_seq,last_seq,{_POINTER}'),
                ('verified', 'name,segment,stamp'),
                ('progress', 'key,value'),
            )
            for table, fields in layouts:
                source = table + '_v2' if version == 2 and table in ('task_calls', 'rounds') else table
                slots = ','.join('?' for _ in fields.split(','))
                dst_table = f'telemetry_{table}'
                insert = f'INSERT INTO {dst_table} ({fields}) VALUES ({slots}) ON CONFLICT DO NOTHING'
                for row in src.execute(f'SELECT {fields} FROM {source}'):
                    if not dst.execute(insert, row).rowcount:
                        same = dst.execute(f'SELECT 1 FROM {dst_table} WHERE ({fields}) IS ({slots})', row)
                        if same.fetchone() is None:
                            raise ValueError(f'TASK_PACK_LEGACY_ROW_CONFLICT: {table}; original preserved=1')


def _migrate_legacy_pack_index_if_present(
    owner_root: Path, *, timeout: float, deadline: float | None = None, for_write: bool = False,
) -> bool:
    if deadline is None:
        deadline = time.monotonic() + timeout
    name = _TELEMETRY_MARKER_FAMILY.name
    has_store = kept_files.adopt_tables(
        owner_root, name, scope='user', for_write=for_write,
        found=lambda: os.path.lexists(owner_root.joinpath(*_PACK_INDEX)),
        install=partial(_adopt_legacy_pack_index, owner_root, deadline), wait_ms=_remaining_pack_wait_ms(deadline),
    )
    return has_store and (for_write or kept_files.is_name_marked(owner_root, name))


def _has_runtime_telemetry_state(owner_root: Path) -> bool:
    if kept_files.is_family_marked(owner_root, _TELEMETRY_MARKER_FAMILY):
        return True
    db_path = kept_files.db_path_for_root(owner_root, 'user')
    if not os.path.exists(db_path):
        return False
    with kept_files._borrow_read_connection(owner_root, 'user') as conn:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telemetry_segments' LIMIT 1"
        ).fetchone()
        if has_tbl is None:
            return False
        return any(
            conn.execute(f'SELECT 1 FROM {tbl} LIMIT 1').fetchone() is not None
            for tbl in ('telemetry_segments', 'telemetry_task_calls', 'telemetry_legacy', 'telemetry_progress')
        )


def _has_pack_index(owner: Path) -> bool:
    owner_root = _runtime_owner_root(owner)
    if owner_root is not None and _has_runtime_telemetry_state(owner_root):
        return True
    return os.path.lexists(owner.joinpath(*_PACK_INDEX))


def _clear_runtime_telemetry_tables(owner_root: Path) -> None:
    with kept_files.transaction(owner_root, scope='user', durable=True) as conn:
        for tbl in _TELEMETRY_TABLES:
            conn.execute(f'DELETE FROM {tbl}')
        conn.execute('DELETE FROM kept_families WHERE family=?', (_TELEMETRY_MARKER_FAMILY.name,))
        key = kept_files._family_cache_key(owner_root, _TELEMETRY_MARKER_FAMILY)
        kept_files.after_commit(owner_root, partial(kept_files._ENABLED_FAMILIES.discard, key), scope='user')
        kept_files.after_commit(owner_root, partial(kept_files._CHECKED_LEGACY_FAMILIES.discard, key), scope='user')


def export_task_calls_sqlite_for_rollback(
    owner_home: Path,
    *,
    target_root: Path | None = None,
) -> Path | None:
    """将 runtime.db 内的 telemetry_* 主账、开放代水位与待补发表原样导回 1208 的 task_calls.sqlite3。"""
    owner_root = _runtime_owner_root(Path(owner_home))
    if owner_root is None or not _has_runtime_telemetry_state(owner_root):
        return None
    dest_root = owner_root if target_root is None else Path(target_root).absolute()
    in_place = target_root is None or dest_root.resolve(strict=False) == owner_root.resolve(strict=False)
    with kept_files._borrow_read_connection(owner_root, 'user') as src:
        seg_rows = src.execute(
            'SELECT name,bucket,serial,size,packed_at,mtime_ns,last_offset,tail_sha FROM telemetry_segments'
        ).fetchall()
        tc_rows = src.execute(
            'SELECT task_id,segment,offset,length,sha256,original_relpath,updated_at,packed_at,'
            'owner_id,status,trigger_kind,started_at,ended_at,partial FROM telemetry_task_calls'
        ).fetchall()
        rd_rows = src.execute(
            'SELECT task_id,generation,pos,first_seq,last_seq,raw_size,'
            'segment,offset,length,sha256,original_relpath,updated_at,packed_at FROM telemetry_rounds'
        ).fetchall()
        leg_rows = src.execute(
            'SELECT name,stamp,segment,offset,length,sha256,original_relpath,updated_at,packed_at FROM telemetry_legacy'
        ).fetchall()
        pc_rows = src.execute(
            'SELECT name,pos,raw_size,generation,first_seq,last_seq,'
            'segment,offset,length,sha256,original_relpath,updated_at,packed_at FROM telemetry_pieces'
        ).fetchall()
        ver_rows = src.execute('SELECT name,segment,stamp FROM telemetry_verified').fetchall()
        prog_rows = src.execute('SELECT key,value FROM telemetry_progress').fetchall()

    has_any_rows = bool(seg_rows or tc_rows or rd_rows or leg_rows or pc_rows or ver_rows or prog_rows)
    if not has_any_rows and not dest_root.joinpath(*_SEGMENTS).exists():
        if in_place:
            _clear_runtime_telemetry_tables(owner_root)
        return None

    dest_path = dest_root.joinpath(*_PACK_INDEX)
    with _projection_directory(dest_path, read_only=False) as (parent_fd, _verify):
        if os.path.lexists(dest_path):
            unlink_file_beneath(dest_root, _PACK_INDEX)
        ensure_private_sqlite_birth(dest_path, parent_fd=parent_fd)
    with closing(sqlite3.connect(dest_path)) as dst:
        dst.execute('PRAGMA journal_mode=DELETE')
        dst.execute('PRAGMA synchronous=FULL')
        dst.execute('PRAGMA auto_vacuum=INCREMENTAL')
        dst.executescript('BEGIN IMMEDIATE;' + _SCHEMA + 'COMMIT;')
        dst.execute('BEGIN IMMEDIATE')
        dst.execute('ALTER TABLE task_calls RENAME TO task_calls_v2')
        dst.execute('ALTER TABLE rounds RENAME TO rounds_v2')
        dst.execute('PRAGMA user_version=2')
        if seg_rows:
            dst.executemany('INSERT INTO segments VALUES (?,?,?,?,?,?,?,?)', [tuple(r) for r in seg_rows])
        if tc_rows:
            dst.executemany(
                'INSERT INTO task_calls_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                [tuple(r) for r in tc_rows],
            )
        if rd_rows:
            dst.executemany(
                'INSERT INTO rounds_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                [tuple(r) for r in rd_rows],
            )
        if leg_rows:
            dst.executemany('INSERT INTO legacy VALUES (?,?,?,?,?,?,?,?,?)', [tuple(r) for r in leg_rows])
        if pc_rows:
            dst.executemany('INSERT INTO pieces VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', [tuple(r) for r in pc_rows])
        if ver_rows:
            dst.executemany('INSERT INTO verified VALUES (?,?,?)', [tuple(r) for r in ver_rows])
        if prog_rows:
            dst.executemany('INSERT INTO progress VALUES (?,?)', [tuple(r) for r in prog_rows])
        dst.commit()
    if in_place:
        _clear_runtime_telemetry_tables(owner_root)
    return dest_path


@contextmanager
def _runtime_pack_db(owner_root: Path, *, write: bool = False, timeout: float = 1.0):
    legacy_path = owner_root.joinpath(*_PACK_INDEX)
    deadline = time.monotonic() + timeout
    marked = _migrate_legacy_pack_index_if_present(owner_root, timeout=timeout, deadline=deadline, for_write=write)
    if not marked:
        if legacy_path.parent.is_dir():
            _verify_sidefiles(legacy_path, transient_unlinked=True)
        if not write:
            _check_missing_pack_index(owner_root)
            yield None
            return
    if not write:
        if timeout == 0:
            from ..runtime_db.repository import RuntimeRepository

            repo = RuntimeRepository(kept_files.db_path_for_root(owner_root, 'user'), existing_only=True)
            with repo._kept_read_connection() as conn:
                yield _RuntimePackIndex(conn)
            return
        with kept_files._borrow_read_connection(owner_root, 'user') as conn:
            yield _RuntimePackIndex(conn)
        return

    db_path = kept_files.db_path_for_root(owner_root, 'user')
    nested = kept_files.open_transaction(db_path) is not None
    index_holder: list[_RuntimeSegmentWrite] = []
    with kept_files.transaction(
        owner_root, scope='user', durable=False, wait_ms=_remaining_pack_wait_ms(deadline),
    ) as conn, ExitStack() as resources:
        index = resources.enter_context(closing(_RuntimeSegmentWrite(owner_root, conn)))
        index_holder.append(index)
        pending = {
            key
            for (key,) in index.execute(
                'SELECT key FROM progress WHERE key IN (?,?)', (_ROLLBACK_PREPARED, _PENDING_PUBLICATION)
            )
        }
        if _ROLLBACK_PREPARED in pending:
            raise ValueError('TASK_PACK_ROLLBACK_PREPARED: finish the stopped downgrade before writing')
        if _PENDING_PUBLICATION in pending:
            _confirm_sparse_publication(owner_root, index)
            if not nested:
                conn.commit()
                kept_files._begin_write(conn, db_path, _remaining_pack_wait_ms(deadline))
        if nested:
            conn.execute('SAVEPOINT telemetry_pack_write')
            try:
                yield index
                index.flush()
            except BaseException:
                conn.execute('ROLLBACK TO SAVEPOINT telemetry_pack_write')
                conn.execute('RELEASE SAVEPOINT telemetry_pack_write')
                raise
            else:
                conn.execute('RELEASE SAVEPOINT telemetry_pack_write')
        else:
            yield index
            index.flush()
    index = index_holder[0]
    if not nested and index.deferred_vacuum is not None:
        with kept_files._borrow_read_connection(owner_root, 'user', writable_hint=True) as vac_conn:
            if not vac_conn.in_transaction:
                vac_conn.execute(index.deferred_vacuum)
    if not nested and index.sparse_publication:
        try:
            with kept_files.transaction(
                owner_root, scope='user', durable=False, wait_ms=_remaining_pack_wait_ms(deadline),
            ) as pub_conn:
                _confirm_sparse_publication(owner_root, _RuntimePackIndex(pub_conn))
        except (OSError, ValueError, sqlite3.Error) as error:
            raise OSError(
                'TASK_PACK_ROUND_COMMITTED_PUBLICATION_PENDING: '
                '保留当前 SQLite 与段文件，下次写入会先补齐离线发表'
            ) from error


@contextmanager
def _pack_db(owner, *, write=False, timeout=1.0):
    owner_root = _runtime_owner_root(owner)
    if owner_root is not None and (
        kept_files.is_family_marked(owner_root, _TELEMETRY_MARKER_FAMILY)
        or kept_files.is_writable_process()
    ):
        with _runtime_pack_db(owner_root, write=write, timeout=timeout) as index:
            yield index
        return
    path = owner.joinpath(*_PACK_INDEX)
    if not write and not os.path.lexists(path):
        _check_missing_pack_index(owner)
        yield None
        return
    with _projection_directory(path, read_only=not write) as (parent, verify):
        identity = _regular_identity(path, require_owner=True)
        _verify_sidefiles(path, transient_unlinked=True)
        if identity is None:
            if not write:
                _check_missing_pack_index(owner)
                yield None
                return
            # 已有段却缺索引时，不准用空索引冒认旧段的序号。离线展开无需该库。
            if owner.joinpath(*_SEGMENTS).exists() and list_names_beneath(owner, _SEGMENTS, limit=1):
                raise ValueError('TASK_PACK_INDEX_MISSING: preserve segments and unpack before rebuilding')
            ensure_private_sqlite_birth(path, parent_fd=parent)
            identity = _regular_identity(path, require_owner=True)
        with closing(connect_projection_sqlite(path, read_only=not write, timeout=timeout, budgeted=True)) as db:
            db.row_factory = sqlite3.Row
            verify()
            if _regular_identity(path, require_owner=True) != identity:
                raise ValueError('TASK_PACK_INDEX_REPLACED')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if write:
                db.execute(f'PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}')
                db.execute('PRAGMA synchronous=FULL')
                if version == 0:
                    if list_names_beneath(owner, _SEGMENTS, limit=1):
                        raise ValueError('TASK_PACK_INDEX_MISSING: unpack before rebuilding')
                    db.execute('PRAGMA auto_vacuum=INCREMENTAL')
                    db.executescript('BEGIN IMMEDIATE;' + _SCHEMA + 'COMMIT;')
                    version = 1
            if version not in (1, 2):
                raise ValueError('TASK_PACK_INDEX_SCHEMA: unsupported version')
            if write:
                db.execute('BEGIN IMMEDIATE')
            with db, ExitStack() as resources:
                if write:
                    index = resources.enter_context(closing(_SegmentWrite(owner, db, version)))
                    pending = {
                        key for (key,) in db.execute(
                            'SELECT key FROM progress WHERE key IN (?,?)', (_ROLLBACK_PREPARED, _PENDING_PUBLICATION)
                        )
                    }
                    if _ROLLBACK_PREPARED in pending:
                        raise ValueError('TASK_PACK_ROLLBACK_PREPARED: finish the stopped downgrade before writing')
                    if _PENDING_PUBLICATION in pending:
                        index.fence_sparse_frames()
                        _confirm_sparse_publication(owner, index)
                        db.commit()
                        db.execute('BEGIN IMMEDIATE')
                else:
                    index = _PackIndex(db, version)
                yield index
                if write:
                    index.flush()
                verify()
                if _regular_identity(path, require_owner=True) != identity:
                    raise ValueError('TASK_PACK_INDEX_REPLACED')
            if write and index.sparse_publication:
                # 只有 SQLite 水位已提交才原位确认；曾提交但未确认的尾帧由下一写事务补齐。
                try:
                    db.execute('BEGIN IMMEDIATE')
                    with db:
                        _confirm_sparse_publication(owner, index)
                except (OSError, ValueError, sqlite3.Error) as error:
                    raise OSError(
                        'TASK_PACK_ROUND_COMMITTED_PUBLICATION_PENDING: '
                        '保留当前 SQLite 与段文件，下次写入会先补齐离线发表'
                    ) from error


def _name_kind(name):
    match = _META.fullmatch(name)
    if match:
        return match[1], 'meta'
    match = _ROUNDS.fullmatch(name)
    if match:
        return match[1], 'rounds'
    raise ValueError('TASK_PACK_INVALID_ORIGINAL_PATH')


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _frames(raw):
    if not raw or not raw.endswith(b'\n'):
        raise ValueError('TASK_PACK_INCOMPLETE_ROUNDS')
    for line in io.BytesIO(raw):
        if len(line) > _OWNER_INDEX_MAX_ROW_BYTES:
            raise ValueError('TASK_PACK_ROUND_TOO_LARGE')
        frame = json.loads(line)
        _validate_frame(frame)
        yield frame


def _round_range(raw, pos, name):
    generation = None
    first = last = None
    for frame in _frames(raw):
        seq = frame['sequence']
        if generation is None:
            generation = frame['generation']
            if not re.fullmatch('[0-9a-f]{64}', generation) or ((pos == 0) != (seq == 0)):
                raise ValueError('TASK_PACK_INVALID_ROUND_HEADER')
            expected_gen = _ROUNDS.fullmatch(name)[2]
            if expected_gen and expected_gen != generation:
                raise ValueError('TASK_PACK_ROUND_NAME_MISMATCH')
        if frame['generation'] != generation or seq and last is not None and last > 0 and seq != last + 1:
            raise ValueError('TASK_PACK_ROUND_SEQUENCE_CONFLICT')
        if seq == 0 and last is not None:
            raise ValueError('TASK_PACK_DUPLICATE_ROUND_HEADER')
        if seq and first is None:
            first = seq
        last = seq
    return generation, first or 0, last or 0


def _decode_frame(line, expected=None):
    if len(line) > _MAX_FRAME or not line.endswith(b'\n'):
        raise ValueError('TASK_PACK_INCOMPLETE_FRAME')
    value = json.loads(line)
    if not isinstance(value, dict) or value.get('schema') != 'task_call_pack.v1':
        raise ValueError('TASK_PACK_INVALID_FRAME')
    path = value['original_relpath']
    if not isinstance(path, str) or not path.startswith(_BASE):
        raise ValueError('TASK_PACK_INVALID_ORIGINAL_PATH')
    _name_kind(path[len(_BASE) :])
    if (
        type(value['updated_at']) is not int
        or type(value['packed_at']) not in (int, float)
        or not math.isfinite(value['packed_at'])
        or type(value['pos']) is not int
        or value['pos'] < 0
    ):
        raise ValueError('TASK_PACK_INVALID_VERSION')
    if 'published' in value:
        published = value['published']
        if (
            type(published) is not int or published not in (0, 1)
            or not line.startswith(_PUBLISHED_FRAME if published else _UNPUBLISHED_FRAME)
            or not path.endswith('.jsonl') or not value['pos'] or 'source_size' in value
        ):
            raise ValueError('TASK_PACK_INVALID_PUBLICATION')
        base = value['base']
        if (
            not isinstance(base, list) or len(base) != 2 or type(base[0]) is not int
            or base[0] >= value['updated_at'] or not isinstance(base[1], str) or len(base[1]) != 44
        ):
            raise ValueError('TASK_PACK_INVALID_HEAD_ANCHOR')
        digest = base64.b64decode(base[1], validate=True)
        if len(digest) != hashlib.sha256().digest_size:
            raise ValueError('TASK_PACK_INVALID_HEAD_ANCHOR')
        value['base'] = (base[0], digest.hex())
    raw = base64.b64decode(value.pop('raw'), validate=True)
    if 'codec' in value:
        if value['codec'] != 'zlib' or 'published' not in value:
            raise ValueError('TASK_PACK_INVALID_BODY_CODEC')
        decoder = zlib.decompressobj()
        try:
            raw = decoder.decompress(raw, _MAX_BODY + 1)
        except zlib.error as exc:
            raise ValueError('TASK_PACK_INVALID_COMPRESSED_BODY') from exc
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError('TASK_PACK_INVALID_COMPRESSED_BODY')
    if len(raw) > _MAX_BODY or sha256_hex(raw) != value['sha256']:
        raise ValueError('TASK_PACK_DIGEST_MISMATCH')
    if expected is not None and any(
        value[k] != expected[k] for k in ('original_relpath', 'sha256', 'updated_at', 'packed_at')
    ):
        raise ValueError('TASK_PACK_INDEX_FRAME_MISMATCH')
    return value, raw


def _read_pointer(owner, pointer, *, envelope=False):
    name, start, length = (pointer[key] for key in ('segment', 'offset', 'length'))
    if not _SEGMENT.fullmatch(name) or start < 0 or not 0 < length <= _MAX_FRAME:
        raise ValueError('TASK_PACK_INVALID_OFFSET')
    fd = open_readonly_file_beneath(owner, (*_SEGMENTS, name))
    try:
        line = os.pread(fd, length, start)
    finally:
        os.close(fd)
    if len(line) != length:
        raise ValueError('TASK_PACK_SHORT_SEGMENT')
    decoded = _decode_frame(line, pointer)
    return decoded if envelope else decoded[1]


# 函数用途: 开一个新的分片文件并登记，返回名字、写入位置 0 和句柄。
def _new_segment(owner, db, bucket, index_bucket, now):
    os.close(open_directory_beneath(owner, _SEGMENTS, create=True))
    first = db.execute('SELECT coalesce(max(serial),0)+1 FROM segments').fetchone()[0]
    for serial in count(first):
        segment = segment_name(bucket, '.jsonl', token=f'{serial:016d}')
        try:
            fd = open_private_lock_beneath(owner, (*_SEGMENTS, segment), exclusive=True)
        except FileExistsError:  # keep: 上次建好文件还没提交就停了，这个号作废，用下一个
            continue
        break
    db.execute('INSERT INTO segments VALUES (?,?,?,?,?,?,?,?)', (segment, index_bucket, serial, 0, now, 0, 0, ''))
    return segment, 0, fd


def _append_frame(
    owner, db, name, raw, updated, now, period, max_bytes, *, pos=0, source_size=None, anchor=None, head_only=False
):
    if len(raw) > _MAX_BODY:
        raise ValueError('TASK_PACK_RECORD_TOO_LARGE')
    bucket = cold_segment_bucket(period, now)
    # 仅分离索引写入桶。首轮和初始头同段刷盘，沿用原布局；后续头可以独立过期回收。
    index_bucket = bucket + ':heads' if head_only else bucket
    digest = sha256_hex(raw)
    path = _BASE + name
    frame = dict(
        schema='task_call_pack.v1',
        original_relpath=path,
        updated_at=updated,
        packed_at=now,
        sha256=digest,
        pos=pos,
    )
    body = raw
    if anchor is not None:
        # 保留原正文摘要和偏移语义。只给独立追加帧启用可识别的压缩和发表位。
        digest_encoded = base64.b64encode(bytes.fromhex(anchor['sha256'])).decode('ascii')
        frame = {'published': 0, **frame, 'base': [anchor['updated_at'], digest_encoded]}
        compressed = zlib.compress(raw)
        encoded_saving = 4 * ((len(raw) + 2) // 3 - (len(compressed) + 2) // 3)
        if encoded_saving > len(b',"codec":"zlib"'):
            frame['codec'] = 'zlib'
            body = compressed
    trailing = {'source_size': source_size} if source_size is not None else None
    line = encode_json_frame(frame, raw=body, trailing_fields=trailing, allow_nan=False)
    if max_bytes and len(line) > max_bytes:
        raise ValueError('TASK_PACK_FRAME_EXCEEDS_SEGMENT_LIMIT')
    if anchor is not None:
        # 先耐久发表版本栅栏，再写旧版无法解释的帧或稀疏水位。
        db.fence_sparse_frames()
    current = db.execute(
        'SELECT s.*, p.value AS retiring FROM segments s LEFT JOIN progress p ON p.key=?||s.name '
        'WHERE s.bucket=? ORDER BY s.serial DESC LIMIT 1', (_RETIRING, index_bucket)
    ).fetchone()
    fresh = (
        current is None or current['retiring'] is not None or (max_bytes and current['size'] + len(line) > max_bytes)
    )
    if fresh:
        segment, start, fd = _new_segment(owner, db, bucket, index_bucket, now)
    elif db.fd is not None and db.name == current['name']:
        # 同一笔里刚写过这一段（轮次和任务头各一条），接着用手里的句柄，不再逐级打开一遍。
        segment, start, fd = current['name'], current['size'], os.dup(db.fd)
    else:
        segment, start = current['name'], current['size']
        directory = open_directory_beneath(owner, _SEGMENTS, create=True)
        try:
            fd = _openat_file(directory, segment, os.O_RDWR, 0o600)
        finally:
            os.close(directory)
    try:
        info = os.fstat(fd)
        if info.st_size < start:
            raise ValueError('TASK_PACK_SEGMENT_TRUNCATED')
        if not fresh and (info.st_mtime_ns != current['mtime_ns'] or info.st_size != start):
            # 只有已提交的尾帧仍匹配才允许切除中断事务的尾巴。
            tail = os.pread(fd, start - current['last_offset'], current['last_offset'])
            if sha256_hex(tail) != current['tail_sha']:
                raise ValueError('TASK_PACK_COMMITTED_SEGMENT_CHANGED')
        if info.st_size > start:
            os.ftruncate(fd, start)
        append_chunks(fd, start, (line,), short_write_error=OSError('TASK_PACK_SHORT_WRITE'))
        db.dirty(segment, fd, fresh)
        current_info = os.fstat(fd)
    finally:
        os.close(fd)
    line_sha = sha256_hex(line)
    if anchor is not None:
        pending = (segment, start, len(line), line_sha)
        db.execute('INSERT INTO progress VALUES (?,?)', (_PENDING_PUBLICATION, _encode(pending)))
        db.sparse_publication = True
    db.execute(
        'UPDATE segments SET size=?,packed_at=max(packed_at,?),mtime_ns=?,last_offset=?,tail_sha=? WHERE name=?',
        (start + len(line), now, current_info.st_mtime_ns, start, line_sha, segment),
    )

    return (segment, start, len(line), digest, path, updated, now)


def _indexed_head(db, task_id):
    return db.execute(
        'SELECT t.*, p.value AS head_progress FROM task_calls t '
        'LEFT JOIN progress p ON p.key=?||t.task_id WHERE t.task_id=?',
        (_HEAD_PROGRESS, task_id),
    ).fetchone()


def _head_progress(entry):
    if entry is None or not entry['head_progress']:
        return None
    progress = json.loads(entry['head_progress'])
    if progress['base_sha256'] != entry['sha256'] and entry['updated_at'] >= progress['version']:
        # 旧版曾发表一份更新的完整头。正常写入会替换或删除孤儿进度。
        return None
    return progress


def _head_version(entry, progress):
    return progress['version'] if progress is not None else entry['updated_at']


def _project_head(owner, entry, progress):
    raw = _read_pointer(owner, entry)
    if progress is None:
        return raw
    row = json.loads(raw)
    _apply_head_progress(row, entry, progress)
    return _encode(row).encode()


def _apply_head_progress(row, entry, progress):
    if progress['base_sha256'] != entry['sha256']:
        raise ValueError('TASK_PACK_HEAD_PROGRESS_MISMATCH')
    ref = row['_rounds']
    row['_rounds'] = dict(generation=ref['generation'], segments=ref.get('segments', []), **progress['rounds'])
    row['token_usage'] = progress['token_usage']


def _store_sparse_checkpoint(owner, db, entry, progress, row, now, period, max_bytes):
    _apply_head_progress(row, entry, progress)
    validate_task_metadata(row, entry['task_id'])
    _check_legacy_owner(owner, row)
    _store_metadata(owner, db, row, _encode(row).encode(), progress['version'], now, period, max_bytes, prior=entry)


def _checkpoint_sparse_head_before_repack(owner, db, task_id, generation, size, updated, now, period, max_bytes):
    entry = _indexed_head(db, task_id)
    progress = _head_progress(entry)
    if progress is None:
        return
    row = json.loads(_read_pointer(owner, entry))
    base = row['_rounds']
    begin = base['stamp'][2]
    end = min(size, progress['rounds']['stamp'][2])
    if base['generation'] == generation and begin < end and db.execute(
        'SELECT 1 FROM rounds WHERE task_id=? AND generation=? AND pos>=? AND pos<? AND updated_at<=? LIMIT 1',
        (task_id, generation, begin, end, updated),
    ).fetchone():
        # 先在同一事务保存完整头，随正文新定位一起发表。
        _store_sparse_checkpoint(owner, db, entry, progress, row, now, period, max_bytes)


def _store_metadata(owner, db, row, raw, updated, now, period, max_bytes, *, prior=...):
    task_id = row['task_id']
    head_only = (row.get('_rounds') or {}).get('count', 0) > 1
    pointer = _append_frame(owner, db, task_id + '.json', raw, updated, now, period, max_bytes, head_only=head_only)
    _index_metadata(db, row, pointer, prior=prior)
    return pointer


def _index_metadata(db, row, pointer, progress=None, *, prior=...):
    task_id = row['task_id']
    if progress is not None:
        db.execute('INSERT OR REPLACE INTO progress VALUES (?,?)', (_HEAD_PROGRESS + task_id, _encode(progress)))
        db.execute('UPDATE task_calls SET partial=? WHERE task_id=?', (_incomplete_rounds(db, row), task_id))
        return
    # 同一写事务刚查过的头（包括不存在）仍有效；旧段回放没有前像，需要现查。
    if prior is ...:
        prior = _indexed_head(db, task_id)
    if prior is not None and pointer[5] < _head_version(prior, _head_progress(prior)):
        return
    db.execute('DELETE FROM progress WHERE key=?', (_HEAD_PROGRESS + task_id,))
    public = _public_task_metadata(row)
    db.execute(
        f'''INSERT INTO task_calls VALUES (?,{','.join('?' for _ in pointer)},?,?,?,?,?,?)
        ON CONFLICT(task_id) DO UPDATE SET
        (segment,offset,length,sha256,original_relpath,updated_at,packed_at,owner_id,status,trigger_kind,started_at,ended_at,partial)=
        (excluded.segment,excluded.offset,excluded.length,excluded.sha256,excluded.original_relpath,
         excluded.updated_at,excluded.packed_at,excluded.owner_id,excluded.status,excluded.trigger_kind,
         excluded.started_at,excluded.ended_at,excluded.partial) WHERE excluded.updated_at>=task_calls.updated_at''',
        (
            task_id,
            *pointer,
            row.get('owner_id'),
            public.get('status'),
            public.get('trigger_kind'),
            row.get('started_at'),
            row.get('ended_at'),
            _incomplete_rounds(db, row),
        ),
    )


def _incomplete_rounds(db, row):
    ref = row.get('_rounds')
    if not ref:
        return False
    if ref.get('retired'):
        return True
    for part in (*ref.get('segments', ()), ref):
        tail = db.execute(
            'SELECT pos+raw_size FROM rounds WHERE task_id=? AND generation=? ORDER BY pos DESC LIMIT 1',
            (row['task_id'], part['generation']),
        ).fetchone()
        if not tail or tail[0] != part['stamp'][2]:
            return True
    return False


def _refresh_round_coverage(owner, db, task_id):
    entry = _indexed_head(db, task_id)
    if entry:
        row = json.loads(_project_head(owner, entry, _head_progress(entry)))
        db.execute('UPDATE task_calls SET partial=? WHERE task_id=?', (_incomplete_rounds(db, row), task_id))


def _skipped_task(diagnostics, task_id, error):
    diagnostics['skipped_tasks'] += 1
    if len(diagnostics['errors']) < 16:
        diagnostics['errors'].append(
            dict(
                code='TASK_TELEMETRY_RECORD_UNREADABLE',
                task_id=task_id,
                error_type=type(error).__name__,
                effect_outcome='not_started',
                next_action='核实该 task_id 的任务元数据或轮次源；其它任务可继续查询',
            )
        )


def indexed_task_page(owner, owner_id, filters, limit, cursor, groups, diagnostics, *, merge_task):
    """健康的合包 owner 只展开本页；混合旧目录或变动的封段继续逐源给出完整诊断。"""

    legacy_names = list_names_beneath(owner, _LEGACY)
    with _pack_db(owner) as db, ExitStack() as snapshot:
        if db is None:
            return None if groups or legacy_names else ([], 0)
        snapshot.enter_context(one_read_snapshot(db.connection))

        if owner_id and (
            db.execute('SELECT 1 FROM task_calls WHERE owner_id<? LIMIT 1', (owner_id,)).fetchone()
            or db.execute('SELECT 1 FROM task_calls WHERE owner_id>? LIMIT 1', (owner_id,)).fetchone()
        ):
            return None
        for name, size, modified in db.execute('SELECT name,size,mtime_ns FROM segments'):
            if not _SEGMENT.fullmatch(name):
                return None
            try:
                fd = open_readonly_file_beneath(owner, (*_SEGMENTS, name))
            except FileNotFoundError:
                if _retirement_intent(db, name) is not None and not _segment_referenced(db, name):
                    continue
                raise
            try:
                info = os.fstat(fd)
                if (info.st_size, info.st_mtime_ns) != (size, modified):
                    return None
            finally:
                os.close(fd)
        conditions, values = [], []
        for key, value in filters.items():
            if value is None or value == '':
                continue
            if key in ('since', 'until'):
                conditions.append('started_at>=?' if key == 'since' else 'started_at<=?')
                values.append(_number(value))
            elif key in ('status', 'trigger_kind'):
                if isinstance(value, str):
                    conditions.append(key + '=?')
                    values.append(value)
                else:
                    conditions.append('0')
            else:
                raise ValueError('unknown filter')
        extra, had_source, excluded = [], set(), []
        unresolved_partial = 0
        for name in legacy_names:
            if not name.endswith('.json'):
                continue
            key = name[:-5]
            indexed = _indexed_head(db, key)
            try:
                stamp = _source_stamp(owner, name)
                if stamp is None or indexed and stamp[3] <= _head_version(indexed, _head_progress(indexed)):
                    continue
                native = read_task_metadata(owner, key, owner_id=owner_id)
                if not native:
                    continue
                detail = hydrate_packed_task(owner, native)
                unresolved_partial += detail.get('rounds_coverage', {}).get('status', 'complete') != 'complete'
                # 这里只留排序键；目标页确定后才组装工具与完整轮次。
                if _matches(_public_task_metadata(native), filters):
                    extra.append((native['started_at'], key, None, 'legacy'))
                had_source.add(key)
                if indexed:
                    excluded.append(key)
            except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
                if not indexed:
                    _skipped_task(diagnostics, key, exc)
        subset = ''
        if excluded:
            subset = 'task_id NOT IN (SELECT value FROM json_each(?))'
            conditions.append(subset)
            values.append(json.dumps(excluded))
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        query = (
            'SELECT task_calls.*, (SELECT value FROM progress WHERE key=?||task_calls.task_id) AS head_progress '
            'FROM task_calls' + where + ' ORDER BY started_at,task_id LIMIT ? OFFSET ?'
        )
        maximum = (1 << 63) - 1
        keys = iter(groups)
        while batch := tuple(islice(keys, 500)):
            marks = ','.join('?' for key in batch)
            present = {
                r[0] for r in db.execute(f'SELECT task_id FROM task_calls WHERE task_id IN ({marks})', batch)
            }
            for key in batch:
                if key not in present and key not in had_source:
                    row = _public_task_metadata(merge_task(None, groups[key]))
                    if _matches(row, filters):
                        extra.append((row['started_at'], key, None, row))
        # 前 cursor-len(extra) 个已索引任务必然在目标页之前，直接让 SQLite 跳过。
        offset = max(0, cursor - len(extra))
        count = cursor + limit - offset if limit else 0
        candidates = extra
        for pointer in db.execute(query, (_HEAD_PROGRESS, *values, min(maximum, count), min(maximum, offset))):
            candidates.append((pointer['started_at'], pointer['task_id'], pointer, None))
        candidates.sort(key=lambda item: (item[0], item[1]))
        rows = []
        for _, key, pointer, row in candidates[cursor - offset : cursor - offset + limit]:
            if row == 'legacy':
                native = read_task_metadata(owner, key, owner_id=owner_id)
                row = _public_task_metadata(merge_task(hydrate_packed_task(owner, native), groups.get(key, [])))
            elif pointer is not None:
                raw = _project_head(owner, pointer, _head_progress(pointer))
                native = validate_task_metadata(json.loads(raw), key)
                row = _public_task_metadata(merge_task(hydrate_packed_task(owner, native), groups.get(key, [])))
            rows.append(row)
        query = 'SELECT count(*) FROM task_calls WHERE partial=1' + (' AND ' + subset if excluded else '')
        partial = unresolved_partial + db.execute(query, (values[-1],) if excluded else ()).fetchone()[0]
        partial = max(
            partial, sum(row.get('rounds_coverage', {}).get('status', 'complete') != 'complete' for row in rows)
        )

        return rows, partial


def _store_rounds(
    owner, db, task_id, name, raw, pos, updated, now, period, max_bytes, *, source_size=None, anchor=None
):
    generation, first, last = _round_range(raw, pos, name)
    if source_size is not None:
        _checkpoint_sparse_head_before_repack(owner, db, task_id, generation, len(raw), updated, now, period, max_bytes)
    pointer = _append_frame(
        owner, db, name, raw, updated, now, period, max_bytes, pos=pos, source_size=source_size, anchor=anchor
    )
    _index_rounds(db, task_id, generation, pos, first, last, len(raw), pointer)
    return pointer


def _index_rounds(db, task_id, generation, pos, first, last, size, pointer):
    db.execute(
        'DELETE FROM rounds WHERE task_id=? AND generation=? AND pos>? AND pos<? AND updated_at<=?',
        (task_id, generation, pos, pos + size, pointer[5]),
    )
    db.execute(
        '''INSERT INTO rounds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(task_id,generation,pos) DO UPDATE SET
        (first_seq,last_seq,raw_size,segment,offset,length,sha256,original_relpath,updated_at,packed_at)=
        (excluded.first_seq,excluded.last_seq,excluded.raw_size,excluded.segment,excluded.offset,excluded.length,
         excluded.sha256,excluded.original_relpath,excluded.updated_at,excluded.packed_at)
        WHERE excluded.updated_at>=rounds.updated_at''',
        (task_id, generation, pos, first, last, size, *pointer),
    )


def _loose(owner, name, max_bytes, *, for_packing=False):
    try:
        fd = open_readonly_file_beneath(owner, (*_LEGACY, name))
    except FileNotFoundError:
        return None
    try:
        if for_packing:
            _lock_legacy_file(fd, exclusive=False)
        before = _stamp(os.fstat(fd))
        if before[2] > max_bytes:
            raise ValueError('task metadata exceeds document byte budget')
        raw = os.pread(fd, before[2] + 1, 0)
        if _stamp(os.fstat(fd)) != before or len(raw) != before[2]:
            raise OSError('TASK_PACK_SOURCE_CHANGED')
        return raw, before
    finally:
        os.close(fd)


def _source_look(owner, name):
    return 'telemetry source', str(owner), name


# LLM: 散件是旧版写的，新版只收不写；它们的文件夹这一步里看过没有，底下的名字就都没有，一组几十个任务不用各问一遍。
# 函数用途: 旧版留下的一个散件现在的样子；没有这个散件是 None。
def _source_stamp(owner, name):
    if step_looks.entry(Path(owner).joinpath(*_LEGACY)) is None:
        return None
    try:
        fd = open_readonly_file_beneath(owner, (*_LEGACY, name))
    except FileNotFoundError:
        return None
    try:
        return _stamp(os.fstat(fd))
    finally:
        os.close(fd)


class TaskMetadataWaiting(LookupError):
    """本人的轮次已排队，尚没有任务头。"""


def read_task_metadata(owner, task_id, *, max_bytes=_OWNER_INDEX_MAX_DOCUMENT_BYTES, owner_id="",
                       packed_only=False, report_waiting=False):
    _path(task_id)
    owner = Path(owner).absolute()
    name = task_id + '.json'
    error = None
    pointer = progress = None
    try:
        with _pack_db(owner, timeout=0.0 if packed_only else 1.0) as db, ExitStack() as snapshot:
            if db is not None:
                pending = report_waiting and isinstance(db, _RuntimePackIndex)
                if pending:
                    snapshot.enter_context(one_read_snapshot(db.connection))
                entry = _indexed_head(db, task_id)
                progress = _head_progress(entry)
                pointer = entry
                if pending and pointer is None and db.execute("SELECT 1 FROM sqlite_master WHERE name='telemetry_rounds_waiting' AND type='table'").fetchone():
                    if any(not owner_id or json.loads(unpack(body))["options"]["owner_id"] == owner_id
                           for (body,) in db.execute("SELECT body FROM telemetry_rounds_waiting WHERE task_id=?", (task_id,))):
                        error = TaskMetadataWaiting(task_id)
    except (OSError, sqlite3.Error, ValueError) as exc:
        error = exc
    # 冷静期内旧程序可能更新原件，按版本读第一个校验成功的来源。
    try:
        stamp = step_looks.look_again(_source_look(owner, name), lambda: _source_stamp(owner, name))
    except (OSError, ValueError) as exc:
        stamp = None
        error = exc
    packed_first = pointer is not None and (not stamp or _head_version(pointer, progress) >= stamp[3])
    for packed in (packed_first, not packed_first):
        try:
            if packed:
                if pointer is None:
                    continue
                raw = _project_head(owner, pointer, progress)
            else:
                if stamp is None:
                    continue
                source = _loose(owner, name, max_bytes)
                if source is None:
                    continue
                raw = source[0]
            if len(raw) > max_bytes:
                raise ValueError('task metadata exceeds document byte budget')
            row = validate_task_metadata(json.loads(raw), task_id)
            if owner_id and row['owner_id'] != owner_id:
                raise ValueError('owner mismatch')
            return row if packed or not packed_only else None
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            error = exc
    if error is not None:
        raise error
    return None


def _check_segment_options(period, max_bytes):
    if period not in ('day', 'week') or type(max_bytes) is not int or max_bytes < 0:
        raise ValueError('TASK_PACK_OPTIONS: period must be day/week and max_bytes nonnegative')


def _new_version(owner, task_id, entry):
    # 写之前在同一把锁里刚读过这条记录，旧原件那时看过就用那一眼。
    stamp = step_looks.once(_source_look(owner, task_id + '.json'), lambda: _source_stamp(owner, task_id + '.json'))
    legacy_ns = stamp[3] if stamp else 0
    current_ns = _head_version(entry, _head_progress(entry)) if entry is not None else 0
    return max(time.time_ns(), legacy_ns + 1, current_ns + 1)


def _round_name(task_id, generation=None):
    return task_id + ('.rounds.' + generation if generation else '.rounds') + '.jsonl'


def _generation_source(owner, task_id, generation, sealed=False, *, allow_incomplete_tail=False):
    # 冷静期内新写可先封存旧的活动代，原件依然留在原名下。
    for name in [_round_name(task_id, generation), _round_name(task_id)] if sealed else [_round_name(task_id)]:
        source = _loose(owner, name, _MAX_BODY)
        if source is None:
            continue
        raw = source[0]
        if allow_incomplete_tail:
            # 追加端先绑定完整代头，再单独核对已提交前缀及可能中断的最后一行。
            end = raw.find(b'\n', 0, _OWNER_INDEX_MAX_ROW_BYTES)
            if end < 0:
                raise ValueError('TASK_PACK_INCOMPLETE_ROUNDS')
            raw = raw[:end + 1]
        header = next(_frames(raw))
        if allow_incomplete_tail and header['sequence'] != 0:
            raise ValueError('TASK_PACK_INVALID_ROUND_HEADER')
        if header['generation'] == generation:
            return name, source
    raise FileNotFoundError('TASK_PACK_ROUND_GENERATION_MISSING')


@contextmanager
def _round_index(owner, *, timeout=1.0):
    # 索引损坏时冷静期原件仍应支持详情和分页；真正缺正文由读取者报告。
    with ExitStack() as stack:
        try:
            db = stack.enter_context(_pack_db(owner, timeout=timeout))
        except (OSError, ValueError, sqlite3.Error):
            db = None
        yield db


def _read_round_rows(owner, db, row, *, after=0, limit=None, parts=None):
    ref = row['_rounds']
    task_id = row['task_id']
    expected = after + 1
    sources = (*ref.get('segments', ()), ref) if parts is None else parts
    for part in sources:
        end = part.get('end_sequence', ref['count'])
        if end <= after:
            continue
        generation = part['generation']
        tail = (
            db.execute(
                'SELECT pos+raw_size,updated_at FROM rounds WHERE task_id=? AND generation=? ORDER BY pos DESC LIMIT 1',
                (task_id, generation),
            ).fetchone()
            if db is not None
            else None
        )
        packed_size = tail[0] if tail else 0
        loose = None
        if packed_size != part['stamp'][2] or part['stamp'][0]:
            name = _round_name(task_id, generation if part is not ref else None)
            stamp = _source_stamp(owner, name)
            if stamp and (not tail or stamp[3] > tail[1] or packed_size < part['stamp'][2]):
                try:
                    _, source = _generation_source(owner, task_id, generation, part is not ref)
                    _round_range(source[0], 0, name)
                    if len(source[0]) >= part['stamp'][2]:
                        loose = source[0]
                except (OSError, ValueError):
                    if not tail:
                        raise
        if loose is not None:
            blocks = (loose,)
        else:
            if not tail or packed_size < part['stamp'][2]:
                raise ValueError('TASK_PACK_ROUNDS_MISSING')
            chunks = db.execute(
                'SELECT * FROM rounds WHERE task_id=? AND generation=? AND last_seq>? AND pos<? '
                'ORDER BY pos',  # 轮次只往后追加，位置和序号同序；顺主键边读边交，不用再排
                (task_id, generation, after, part['stamp'][2]),
            )
            blocks = (_round_chunk(owner, chunk, task_id, generation, part is not ref) for chunk in chunks)
        for raw in blocks:
            for frame in _frames(raw):
                seq = frame['sequence']
                if not seq or seq <= after:
                    continue
                if loose is None and seq > end:
                    break
                if frame['generation'] != generation or seq != expected:
                    raise ValueError('TASK_PACK_ROUND_SEQUENCE_CONFLICT')
                yield frame['row']
                expected += 1
                if limit is not None and expected - after - 1 >= limit:
                    return
        if expected <= end:
            raise ValueError('TASK_PACK_ROUNDS_MISSING')


def _round_chunk(owner, chunk, task_id, generation, sealed):
    try:
        return _read_pointer(owner, chunk)
    except (ValueError, OSError):
        _, source = _generation_source(owner, task_id, generation, sealed)
        piece = source[0][chunk['pos'] : chunk['pos'] + chunk['raw_size']]
        if sha256_hex(piece) != chunk['sha256']:
            raise ValueError('TASK_PACK_ROUND_FALLBACK_MISMATCH') from None
        return piece


def _legacy_cursor_position(owner, task_id, ref, saved, scope):
    # 老游标用物理字节位置；旧投影内那一行携带原 generation 和逻辑 sequence。
    from ..local_storage.owner_read_index import _OWNER_INDEX_MAX_PAGE_ROWS, _json

    if saved['home'] != scope or saved['task'] != task_id or type(saved['source']) is not int:
        raise ValueError('invalid task round cursor scope')
    sources = [*ref.get('segments', ()), ref]
    source = saved['source']
    if not 0 <= source < len(sources):
        raise ValueError('invalid task round cursor source')
    if not saved['inner']:
        return (sources[source - 1]['end_sequence'] if source else 0), ref['count']
    locator = json.loads(base64.urlsafe_b64decode(saved['inner']))
    idx = OwnerReadIndex(owner)
    generation = sources[source]['generation']
    parts = (*_LEGACY, _round_name(task_id, generation if source < len(sources) - 1 else None))
    allowed_sources = {
        idx._source_id('task_rounds', parts),
        idx._source_id('task_rounds', (*_LEGACY, _round_name(task_id))),
    }
    sid = locator.get('source')
    extra, args = idx._filters('task_rounds', {'since': 1})
    binding = hashlib.sha256(_json([extra, args, False, _OWNER_INDEX_MAX_PAGE_ROWS]).encode()).hexdigest()
    old_scope = hashlib.sha256(_json([str(owner), '']).encode()).hexdigest()
    if (
        locator.get('v') != 1
        or sid not in allowed_sources
        or locator['filter'] != binding
        or locator['scope'] != old_scope
        or type(locator['through']) is not int
        or not isinstance(locator['keys'], list)
        or len(locator['keys']) != 1
        or type(locator['keys'][0]) is not int
    ):
        raise ValueError('invalid task round cursor binding')
    with idx._database(shard=sid) as db:
        record = db.execute(
            'SELECT payload FROM ori_task_rounds WHERE sid=? AND generation=? AND pos=? AND stop<=?',
            (sid, locator['generation'], locator['keys'][0], locator['through']),
        ).fetchone()
        if not record:
            raise ValueError('stale task round cursor')
        frame = json.loads(record[0])
        _validate_frame(frame)
        if frame['generation'] != generation:
            raise ValueError('stale task round cursor generation')
        through = ref['count']
        if source == len(sources) - 1:
            through = db.execute(
                'SELECT sequence FROM ori_task_rounds WHERE sid=? AND generation=? AND stop<=? '
                'ORDER BY pos DESC LIMIT 1',
                (sid, locator['generation'], locator['through']),
            ).fetchone()[0]
        return frame['sequence'], through


def packed_rounds_page(owner, task_id, *, limit=20, cursor='', metadata=None):
    from ..local_storage.owner_read_index import _OWNER_INDEX_MAX_PAGE_ROWS, _Issue

    row = metadata if metadata is not None else read_task_metadata(owner, task_id)
    ref = row.get('_rounds', {}) if row else {}
    if type(limit) is not int or not 0 <= limit <= _OWNER_INDEX_MAX_PAGE_ROWS:
        raise ValueError('invalid task round page limit')
    owner = Path(owner).absolute()
    scope = hashlib.sha256(str(owner).encode()).hexdigest()
    after = 0
    total = ref.get('count', len(row.get('rounds', [])) if row else 0)
    if cursor:
        try:
            if not isinstance(cursor, str) or len(cursor) > 32768:
                raise ValueError()
            saved = json.loads(base64.urlsafe_b64decode(cursor))
            if set(saved) == {'source', 'inner', 'task', 'home'}:
                after, total = _legacy_cursor_position(owner, task_id, ref, saved, scope)
            else:
                if (saved['owner'], saved['task'], saved['generation']) != (scope, task_id, ref.get('generation')):
                    raise ValueError()
                after = saved['after']
                total = saved.get('through', total)
            if (
                type(after) is not int
                or type(total) is not int
                or not 0 <= after <= total <= ref.get('count', len((row or {}).get('rounds', [])))
            ):
                raise ValueError()
        except (TypeError, ValueError, KeyError, OSError, sqlite3.Error, _Issue) as exc:
            raise ValueError('invalid task round cursor') from exc
    page = dict(
        rows=[],
        scanned=0,
        total_count=None if ref else total,
        scan_cursor=None,
        next_cursor=None,
        coverage=dict(status='complete', reason='covered', capacity_limited=bool(ref.get('capacity_limited'))),
    )
    if ref.get('retired'):
        page.update(total_count=None, coverage=dict(status='partial', reason='task_rounds_retired'))
        return page
    limit = min(limit, total - after)
    if limit == 0:
        return page
    try:
        if not ref:
            page['rows'] = (row or {}).get('rounds', [])[after : after + limit]
        else:
            with _round_index(owner) as db:
                page['rows'] = list(_read_round_rows(owner, db, row, after=after, limit=limit))
    except (OSError, ValueError, sqlite3.Error):
        page.update(
            total_count=None, coverage=dict(status='unavailable', reason='rounds_source_missing_or_invalid')
        )
        return page
    page['scanned'] = len(page['rows'])
    end = after + page['scanned']
    if end < total and page['rows']:
        page['next_cursor'] = base64.urlsafe_b64encode(
            json.dumps(
                dict(after=end, owner=scope, task=task_id, generation=ref.get('generation'), through=total)
            ).encode()
        ).decode()
        page['scan_cursor'] = page['next_cursor']
    return page


def _packed_timeline_coverage(owner, db, row, deadline):
    """在概要预算内核验每个已发表的引用仍落在真实段内，不读取正文。"""
    reference = row['_rounds']
    task_id = row['task_id']
    if db is None:
        return 'partial:rounds_source_missing_or_invalid'
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    checked = {}
    try:
        for part in (*reference.get('segments', ()), reference):
            if time.monotonic() >= deadline:
                return 'partial:rounds_read_budget'
            tail = db.execute(
                'SELECT pos+raw_size,last_seq FROM rounds WHERE task_id=? AND generation=? AND pos<? '
                'ORDER BY pos DESC LIMIT 1',
                (task_id, part['generation'], part['stamp'][2]),
            ).fetchone()
            if not tail or tuple(tail) != (part['stamp'][2], part.get('end_sequence', reference['count'])):
                return 'partial:round_watermark'
            pointers = db.execute(
                'SELECT segment,max(offset+length) FROM rounds WHERE task_id=? AND generation=? AND pos<? '
                'GROUP BY segment',
                (task_id, part['generation'], part['stamp'][2]),
            )
            for segment, end in pointers:
                if time.monotonic() >= deadline:
                    return 'partial:rounds_read_budget'
                if segment not in checked:
                    if not _SEGMENT.fullmatch(segment):
                        return 'partial:segment_invalid'
                    published = db.execute('SELECT size,mtime_ns FROM segments WHERE name=?', (segment,)).fetchone()
                    if published is None:
                        return 'partial:segment_invalid'
                    fd = open_readonly_file_beneath(owner, (*_SEGMENTS, segment))
                    try:
                        stamp = os.fstat(fd)
                    finally:
                        os.close(fd)
                    if (stamp.st_size, stamp.st_mtime_ns) != tuple(published):
                        return 'partial:segment_changed'
                    checked[segment] = stamp.st_size
                if checked[segment] < end:
                    return 'partial:segment_changed'
    except FileNotFoundError:
        return 'partial:segment_missing'
    except sqlite3.Error as exc:
        if getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_INTERRUPT:
            return 'partial:rounds_read_budget'
        return 'partial:rounds_source_missing_or_invalid'
    except (OSError, ValueError):
        return 'partial:rounds_source_missing_or_invalid'
    finally:
        db.set_progress_handler(None, 0)
    return 'partial:rounds_capacity_limited' if reference.get('capacity_limited') else ''


def read_packed_round_timeline(owner, task_id, *, owner_id, summary_only, max_bytes, deadline):
    """读取选中的合包水位，详情按代回读并保留真实轮次编号。"""
    owner = Path(owner).absolute()
    row = read_task_metadata(owner, task_id, owner_id=owner_id, packed_only=True)
    if row is None:
        return None
    reference = row.get('_rounds')
    if reference and reference.get('retired'):
        return [], {}, 'partial:rounds_retired'
    timeline, rows, coverage = {}, [], ''
    if not reference:
        for sequence, data in enumerate(row['rounds'], 1):
            if summary_only and time.monotonic() >= deadline:
                return rows, timeline, 'partial:rounds_read_budget'
            if not isinstance(data, dict):
                coverage = 'partial:segment_invalid'
                continue
            add_timeline_round(timeline, data)
            if not summary_only:
                rows.append((sequence, data))
        return rows, timeline, coverage or ('' if timeline else 'missing')
    with _round_index(owner, timeout=0.0 if summary_only else 1.0) as db:
        if summary_only and isinstance(reference.get('timeline'), dict):
            return rows, reference['timeline'], _packed_timeline_coverage(owner, db, row, deadline)
        after, consumed = 0, 0
        for part in (*reference.get('segments', ()), reference):
            consumed += part['stamp'][2]
            if consumed > max_bytes or summary_only and time.monotonic() >= deadline:
                return rows, timeline, 'partial:rounds_read_budget'
            end = part.get('end_sequence', reference['count'])
            if end <= after:
                continue
            try:
                body = _read_round_rows(owner, db, row, after=after, limit=end - after, parts=(part,))
                for sequence, data in enumerate(body, after + 1):
                    if summary_only and time.monotonic() >= deadline:
                        return rows, timeline, 'partial:rounds_read_budget'
                    add_timeline_round(timeline, data)
                    if not summary_only:
                        rows.append((sequence, data))
            except (OSError, ValueError, sqlite3.Error):
                coverage = coverage or 'partial:rounds_source_missing_or_invalid'
            after = end
    if not coverage and reference.get('capacity_limited'):
        coverage = 'partial:rounds_capacity_limited'
    return rows, timeline, coverage or ('' if timeline else 'missing')


def full_task_rounds(owner, row):
    if not row.get('_rounds'):
        return row.get('rounds', [])
    with _round_index(Path(owner).absolute()) as db:
        return list(_read_round_rows(owner, db, row))


def hydrate_packed_task(owner, row):
    reference = row.get('_rounds')
    if not reference:
        return row
    result = dict(row)
    result.pop('_rounds')
    reason = 'covered'
    if reference.get('retired'):
        result['rounds'] = []
        reason = 'task_rounds_retired'
    else:
        try:
            result['rounds'] = full_task_rounds(owner, row)
        except (OSError, ValueError, sqlite3.Error):
            result.update(
                rounds=[], rounds_coverage=dict(status='unavailable', reason='rounds_source_missing_or_invalid')
            )
            return result
        result['token_usage'] = _sum_usage(result['rounds'])
        runs = {run['run_id']: run for run in result['runs'] if run.get('run_id')}
        for data in result['rounds']:
            _append_model_run(result, data, runs_by_id=runs)
        if len(result['rounds']) != reference['count']:
            reason = 'metadata_lag'
    result['rounds_coverage'] = dict(status='complete' if reason == 'covered' else 'partial', reason=reason)
    return result


def _virtual_stamp(size, updated):
    # 物理 inode 只在旧格式展开时绑定。打包后以 generation、连续序号和逐帧摘要证明同一正文。
    return [0, 0, size, updated, updated]


class _RoundCapacityReached(ValueError):
    pass


def _add_round(owner, db, row, data, version, now, period, max_bytes, *, anchor=None):
    task_id = row['task_id']
    ref = row.get('_rounds', {})
    if ref.get('retired'):
        raise ValueError('TASK_PACK_ROUNDS_RETIRED')
    total_bytes = sum(s['stamp'][2] for s in ref.get('segments', ())) + (ref['stamp'][2] if ref else 0)
    if total_bytes >= TELEMETRY_TOTAL_MAX_BYTES:
        raise _RoundCapacityReached('task round capacity_limited; existing evidence retained')
    count = ref.get('count', 0)
    segments = list(ref.get('segments', ()))
    pos = ref['stamp'][2] if ref else 0
    generation = ref.get('generation')
    if ref and ref['stamp'][0]:
        tail = db.execute(
            'SELECT pos+raw_size,last_seq FROM rounds WHERE task_id=? AND generation=? ORDER BY pos DESC LIMIT 1',
            (task_id, generation),
        ).fetchone()
        archived, last_sequence = tail if tail else (0, 0)
        previous_volume = segments[-1]['end_sequence'] if segments else 0
        sequence = last_sequence or previous_volume
        if not previous_volume <= sequence <= count:
            raise ValueError('TASK_PACK_ROUND_WATERMARK_CHANGED')
        native = _source_stamp(owner, _round_name(task_id))
        if archived < pos or native and native[2] > pos:
            name, (original, stamp) = _generation_source(owner, task_id, generation, allow_incomplete_tail=True)
            if stamp[2] < pos or archived > pos:
                raise ValueError('TASK_PACK_LEGACY_ROUND_CHANGED')
            if archived < pos:
                for offset, block in _round_blocks(original[:pos], _chunk_size(max_bytes), archived):
                    block_generation, first, last = _round_range(block, offset, name)
                    if block_generation != generation or (first and first != sequence + 1):
                        raise ValueError('TASK_PACK_ROUND_SEQUENCE_CONFLICT')
                    _store_rounds(owner, db, task_id, name, block, offset, stamp[3], now, period, max_bytes)
                    sequence = last or sequence
            if sequence != count:
                raise ValueError('TASK_PACK_ROUND_WATERMARK_CHANGED')
            if stamp[2] > pos:
                pending = original[pos:]
                if (len(pending) > _OWNER_INDEX_MAX_ROW_BYTES
                        or pending.find(b'\n', 0, len(pending) - 1) >= 0):
                    raise ValueError('TASK_PACK_LEGACY_RECOVERY_EXCEEDS_ONE_ROUND')
                try:
                    recovered = json.loads(pending)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    if pending.endswith(b'\n'):
                        raise
                    # 中断的旧尾巴原样留在原件里；新段从最后确认水位续写。
                else:
                    _validate_frame(recovered)
                    if recovered['generation'] != generation or recovered['sequence'] != count + 1:
                        raise ValueError('TASK_PACK_LEGACY_RECOVERY_CONFLICT')
                    previous = recovered['row']
                    same_id = data.get('round_id') is not None and previous.get('round_id') == data['round_id']
                    if same_id and previous != data:
                        raise ValueError('TASK_PACK_LEGACY_RECOVERY_CONFLICT')
                    ref['stamp'] = _virtual_stamp(pos, version)
                    _add_round(owner, db, row, previous, version, now, period, max_bytes)
                    if not same_id:
                        _add_round(owner, db, row, data, version, now, period, max_bytes)
                    return
        elif archived != pos or sequence != count:
            raise ValueError('TASK_PACK_ROUND_WATERMARK_CHANGED')
    elif ref:
        tail = db.execute(
            'SELECT pos+raw_size,last_seq FROM rounds WHERE task_id=? AND generation=? ORDER BY pos DESC LIMIT 1',
            (task_id, generation),
        ).fetchone()
        if not tail or tuple(tail) != (pos, count):
            raise ValueError('TASK_PACK_ROUND_WATERMARK_CHANGED')

    if not generation or pos >= TELEMETRY_VOLUME_MAX_BYTES:
        if generation:
            segments.append(dict(generation=generation, stamp=ref['stamp'], end_sequence=count))
        pos = 0
        generation = secrets.token_hex(32)
    record = _encode(_frame(generation, count + 1, data)).encode()
    if len(record) > _OWNER_INDEX_MAX_ROW_BYTES:
        raise ValueError('task round exceeds existing index row budget')
    if not pos:
        record = _encode(_frame(generation, 0, None)).encode() + record
    _store_rounds(
        owner, db, task_id, _round_name(task_id), record, pos, version, now, period, max_bytes, anchor=anchor
    )
    _extend_round_head(row, data, generation, count + 1, pos + len(record), version, segments)


def _extend_round_head(row, data, generation, sequence, size, version, segments):
    ref = row.get('_rounds', {})
    row['_rounds'] = dict(
        generation=generation, count=sequence, stamp=_virtual_stamp(size, version), segments=segments
    )
    if 'timeline' in ref or sequence == 1:
        timeline = dict(ref.get('timeline', {}))
        add_timeline_round(timeline, data)
        row['_rounds']['timeline'] = timeline
    usage = _usage(data.get('token_usage', data))
    before = _usage(row.get('token_usage', {}))
    row['token_usage'] = {key: before[key] + usage[key] for key in usage}
    row['root_run_id'] = row.get('root_run_id') or str(data.get('root_run_id') or '')


def _round_blocks(raw, limit, start=0):
    while start < len(raw):
        stop = min(len(raw), start + limit)
        end = raw.rfind(b'\n', start, stop)
        if end < start:
            end = raw.find(b'\n', stop, min(len(raw), start + _OWNER_INDEX_MAX_ROW_BYTES))
        if end < start:
            raise ValueError('TASK_PACK_INCOMPLETE_OR_OVERSIZE_ROUND')
        yield start, raw[start : end + 1]
        start = end + 1


def _replace_rounds(owner, db, row, version, now, period, max_bytes):
    task_id = row['task_id']
    rows = row['rounds']
    name = _round_name(task_id)
    gen = secrets.token_hex(32)
    block = bytearray(_encode(_frame(gen, 0, None)).encode())
    pos = total = 0
    segments = []
    timeline = {}
    limit = _chunk_size(max_bytes)
    for seq, item in enumerate(rows, 1):
        if total + pos + len(block) >= TELEMETRY_TOTAL_MAX_BYTES:
            raise ValueError('task round capacity_limited; existing evidence retained')
        rotate = pos + len(block) >= TELEMETRY_VOLUME_MAX_BYTES
        line = _encode(_frame(gen, seq, item)).encode()
        if len(line) > _OWNER_INDEX_MAX_ROW_BYTES:
            raise ValueError('task round exceeds existing index row budget')
        if block and (rotate or len(block) + len(line) > limit):
            _store_rounds(owner, db, task_id, name, bytes(block), pos, version, now, period, max_bytes)
            pos += len(block)
            block.clear()
        if rotate:
            segments.append(dict(generation=gen, stamp=_virtual_stamp(pos, version), end_sequence=seq - 1))
            total += pos
            pos = 0
            gen = secrets.token_hex(32)
            block.extend(_encode(_frame(gen, 0, None)).encode())
            line = _encode(_frame(gen, seq, item)).encode()
        block.extend(line)
        add_timeline_round(timeline, item)
    _store_rounds(owner, db, task_id, name, bytes(block), pos, version, now, period, max_bytes)
    row['_rounds'] = dict(
        generation=gen,
        count=len(rows),
        stamp=_virtual_stamp(pos + len(block), version),
        segments=segments,
        timeline=timeline,
    )
    row.update(rounds=[], token_usage=_sum_usage(rows))


def _append_head_anchor(owner, row, max_bytes, entry):
    ref = row.get('_rounds')
    if not ref or ref.get('retired') or ref['stamp'][0] or ref['stamp'][2] >= TELEMETRY_VOLUME_MAX_BYTES:
        return None
    if entry is None:
        return None
    progress = _head_progress(entry)
    snapshot = json.loads(_read_pointer(owner, entry))
    # 由既有段容量与轮次行上限导出最大间隔，配置为 0 时仍限制离线待补轮次。
    interval = max(1, (max_bytes or SEGMENT_BYTES) // _OWNER_INDEX_MAX_ROW_BYTES)
    if ref['count'] + 1 - snapshot.get('_rounds', {}).get('count', 0) >= interval:
        return None
    if progress is not None:
        _apply_head_progress(snapshot, entry, progress)
    return entry if snapshot == row else None


def _index_append_head(db, row, entry, version):
    ref = row['_rounds']
    progress = dict(
        base_sha256=entry['sha256'],
        version=version,
        rounds={key: ref[key] for key in ('count', 'stamp', 'timeline') if key in ref},
        token_usage=row['token_usage'],
    )
    # 同一 SQLite 事务登记新轮次与当前水位，段先 fsync 再提交。
    _index_metadata(db, row, None, progress)


# LLM: db 是调用方已经开着的写事务，几个任务共用：段文件只开一次、只刷一次盘；同一任务的几轮连着写，任务头最后只写一份。
#   明细到了容量上限就记下“已满”，后面的不再收，和单独追加时一样。
# 函数用途: 把一个任务的几轮明细按顺序写进冷段。
def append_task_rounds(owner, row, rounds, db, *, period, max_bytes):
    _check_segment_options(period, max_bytes)
    now = time.time()
    entry = _indexed_head(db, row['task_id'])
    version = _new_version(owner, row['task_id'], entry)
    for data in rounds:
        try:
            _add_round(owner, db, row, data, version, now, period, max_bytes)
        except _RoundCapacityReached:  # keep: 已有的证据都保留，任务头写明“已满”
            row['_rounds']['capacity_limited'] = True
            break
    _store_metadata(owner, db, row, _encode(row).encode(), version, now, period, max_bytes, prior=entry)


def save_packed_task(owner, row, *, period, max_bytes, replace_rounds=False, append=None):
    _check_segment_options(period, max_bytes)
    capacity = None
    now = time.time()
    with _pack_db(owner, write=True) as db:
        entry = _indexed_head(db, row['task_id'])
        version = _new_version(owner, row['task_id'], entry)
        rounds = row.get('rounds', [])
        if replace_rounds or rounds:
            db.execute('DELETE FROM rounds WHERE task_id=?', (row['task_id'],))
            _replace_rounds(owner, db, row, version, now, period, max_bytes)
        anchor = None
        if append is not None:
            root_run_id = row.get('root_run_id')
            if not replace_rounds and not rounds and (root_run_id or not append.get('root_run_id')):
                anchor = _append_head_anchor(owner, row, max_bytes, entry)
            try:
                _add_round(owner, db, row, append, version, now, period, max_bytes, anchor=anchor)
            except _RoundCapacityReached as exc:
                if not row.get('_rounds'):
                    raise
                row['_rounds']['capacity_limited'] = True
                capacity = exc
        if anchor is not None and capacity is None:
            _index_append_head(db, row, anchor, version)
        else:
            _store_metadata(owner, db, row, _encode(row).encode(), version, now, period, max_bytes, prior=entry)
    if capacity is not None:
        raise capacity
    return row


def _record_error(result, name, error):
    result['skipped'] += 1
    if len(result['errors']) < 16:
        reason = str(error).partition(':')[0]
        result['errors'].append(
            dict(name=name, reason=reason if re.fullmatch('TASK_PACK_[A-Z_]+', reason) else type(error).__name__)
        )


def _check_legacy_owner(owner, row):
    for base in owner.parents:
        if base.name == 'owners':
            relative = owner.relative_to(base)
            if relative.parts[0] in ('providers', 'local') and row['owner_id'] != relative.as_posix():
                raise ValueError('TASK_PACK_SOURCE_OWNER_MISMATCH')
            return


def _pack_legacy(owner, db, name, now, period, max_bytes):
    task_id, kind = _name_kind(name)
    source = _loose(
        owner, name, _MAX_BODY if kind == 'rounds' else _OWNER_INDEX_MAX_DOCUMENT_BYTES, for_packing=True
    )
    if source is None:
        return 'missing'
    raw, stamp = source
    key = _encode(stamp)
    if kind == 'meta':
        row = validate_task_metadata(json.loads(raw), task_id)
        _check_legacy_owner(owner, row)
        pointer = _store_metadata(owner, db, row, raw, stamp[3], now, period, max_bytes)
    else:
        pointer = _store_rounds(
            owner, db, task_id, name, raw, 0, stamp[3], now, period, max_bytes, source_size=len(raw)
        )
        _refresh_round_coverage(owner, db, task_id)
    _drop_receipt(db, name)
    db.execute('INSERT OR REPLACE INTO legacy VALUES (?,?,?,?,?,?,?,?,?)', (name, key, *pointer))
    return 'packed'


def _lock_legacy_file(fd, *, exclusive):
    try:
        import fcntl
    except ImportError:
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK if exclusive else msvcrt.LK_NBRLCK, 1)
        return
    fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)


def _remove_covered(owner, db, receipt, now, unlink):
    name = receipt['name']
    archived = _read_pointer(owner, receipt)
    try:
        fd = open_readonly_file_beneath(owner, (*_LEGACY, name))
    except FileNotFoundError:
        _drop_receipt(db, name)
        return 'missing'
    try:
        # 原 owner 写锁阻止旧版原子替换，叶锁保护持有该文件的协作读写者。
        _lock_legacy_file(fd, exclusive=True)
        stamp = _stamp(os.fstat(fd))
        if _encode(stamp) != receipt['stamp'] or len(archived) != stamp[2]:
            return 'changed'
        raw = os.pread(fd, stamp[2] + 1, 0)
        if raw != archived or _stamp(os.fstat(fd)) != stamp:
            return 'changed'
        directory = open_directory_beneath(owner, _LEGACY)
        try:
            if _stamp(os.stat(name, dir_fd=directory, follow_symlinks=False)) != stamp:
                return 'changed'
            if not unlink(receipt, now, directory):
                return 'retained'
            os.fsync(directory)
        finally:
            os.close(directory)
        _drop_receipt(db, name)
        return 'unlinked'
    finally:
        os.close(fd)


def _advance_legacy(owner, db, now, grace, period, max_bytes, unlink, remaining, deadline):
    result = _slice_receipt()
    saved = db.execute("SELECT value FROM progress WHERE key='legacy'").fetchone()
    previous = json.loads(saved[0]) if saved else None
    state = deepcopy(previous) if previous is not None else {}
    advance_unlink = state.get('phase') == 'unlink'
    if not advance_unlink:
        if 'file' in state:
            names = [state['file']['name']]
            result['scanned'] = 1
        else:
            # 同页沿用目录句柄和已提交的封段回执。第一个待打包的原件仍独占本笔事务。
            names = []

            def check(fd, name):
                result['scanned'] += 1
                if not (_META.fullmatch(name) or _ROUNDS.fullmatch(name)):
                    return
                prior = db.execute('SELECT stamp FROM legacy WHERE name=?', (name,)).fetchone()
                if prior:
                    try:
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except OSError:
                        # keep: 不能确认的原件由原封段入口区分缺失和读取故障。
                        names.append(name)
                        return
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and prior[0] == _encode(_stamp(info)):
                        result['retained'] += 1
                        return
                names.append(name)

            # 开库耗尽时间时仍办首个已准入项，此后逐项让步。
            def pause():
                return bool(names) or (result['scanned'] and time.monotonic() >= deadline)

            _, scan, done = directory_page(owner, _LEGACY, state.get('scan', {}), remaining,
                                           visit=check, should_yield=pause)
            state = {'scan': scan, 'directory_done': done}
        if names:
            name = names[0]
            db.execute('SAVEPOINT candidate')
            try:
                result[_stage_legacy(owner, db, name, state, now, period, max_bytes)] += 1
            except (ValueError, OSError, KeyError, TypeError, OverflowError) as exc:
                db.execute('ROLLBACK TO candidate')
                state.pop('file', None)
                db.execute(
                    'DELETE FROM pieces WHERE name=? AND NOT EXISTS (SELECT 1 FROM legacy WHERE name=?)',
                    (name, name),
                )
                _record_error(result, name, exc)
            finally:
                db.execute('RELEASE candidate')
        if state.get('directory_done') and 'file' not in state:
            state = {'phase': 'unlink'}
            # 已到目录末尾且本笔未处理新条目时，复用本笔确认到期回执或正常结清；后台线程直接交还，不留空转的一拍。
            advance_unlink = not names and not result['scanned']
    if advance_unlink:
        # 后台线程只封段。删原件必须交还仍在执行的当次调用及其写门。
        if unlink is None:
            result['needs_unlink'] = True
            return result
        receipt = db.execute(
            'SELECT * FROM legacy WHERE name>? AND packed_at<=? ORDER BY name LIMIT 1',
            (state.get('after', ''), now - grace),
        ).fetchone()
        if receipt is None:
            if saved:
                db.execute("DELETE FROM progress WHERE key='legacy'")
            result['complete'] = True
            return result
        result['scanned'] = 1
        name = receipt['name']
        version = [name, receipt['stamp']]
        if state.get('verify_file') != version:
            state.pop('verify_pos', None)
        state['verify_file'] = version
        outcome = None
        try:
            outcome = _purge_legacy(owner, db, receipt, state, now, unlink) if unlink(receipt, now) else 'retained'
            result[outcome] += 1
        except (ValueError, OSError, KeyError, TypeError) as exc:
            _record_error(result, name, exc)
        if outcome != 'partial':
            state.pop('verify_file', None)
            state.pop('verify_pos', None)
            state['after'] = name
    if state != previous:
        db.execute("INSERT OR REPLACE INTO progress VALUES ('legacy',?)", (json.dumps(state),))
    return result


def _merge_slice(result, entry):
    for field in ('scanned', 'packed', 'unlinked', 'retained', 'missing', 'changed', 'partial', 'skipped'):
        result[field] += entry[field]
    result['errors'].extend(entry['errors'][: 16 - len(result['errors'])])
    result['complete'] = entry['complete']


def _slice_options(now, grace, period, max_bytes, max_entries, max_ms):
    _check_segment_options(period, max_bytes)
    if (
        now is not None
        and not math.isfinite(now)
        or not math.isfinite(grace)
        or grace < 0
        or type(max_entries) is not int
        or max_entries < 0
        or type(max_ms) is not int
        or max_ms < 0
    ):
        raise ValueError('TASK_PACK_INVALID_SLICE_BUDGET')


def _compact_legacy_slice(
    owner_home: Path,
    *,
    max_entries=128,
    max_ms=75,
    period='day',
    max_bytes=SEGMENT_BYTES,
    unlink_grace_seconds=GRACE_SECONDS,
    now=None,
    deadline=None,
    unlink=None,
):
    """每笔事务只处理一个原件或字节片段，事务提交后才上报进度。"""
    _slice_options(now, unlink_grace_seconds, period, max_bytes, max_entries, max_ms)
    current = time.time() if now is None else now
    owner = Path(owner_home).absolute()
    if deadline is None:
        deadline = time.monotonic() + max_ms / 1000
    result = _slice_receipt()
    if not max_entries or time.monotonic() >= deadline:
        return result
    if not owner.joinpath(*_LEGACY).is_dir():
        result['complete'] = True
        return result

    def check_deadline():
        if time.monotonic() >= deadline:
            raise TimeoutError('TASK_PACK_SLICE_DEADLINE')

    reserve = min(0.020, max_ms / 4000)
    for _ in range(max_entries):
        try:
            if result['scanned'] and time.monotonic() + reserve >= deadline:
                break
            with locked_private_directory(
                owner, relative_parts=PARTS, lock_name='.telemetry.lock', wait_check=check_deadline
            ):
                with _pack_db(owner, write=True, timeout=max(0, deadline - time.monotonic())) as db:
                    if result['scanned']:
                        check_deadline()
                    entry = _advance_legacy(owner, db, current, unlink_grace_seconds, period, max_bytes, unlink,
                                            max_entries - result['scanned'], deadline)
            if entry.get('needs_unlink'):
                return entry
            _merge_slice(result, entry)
            if unlink is None or result['complete'] or entry['errors'] or result['scanned'] >= max_entries:
                break
        except TimeoutError:
            break
        except (OSError, ValueError, sqlite3.Error) as exc:
            _record_error(result, 'task_calls.sqlite3', exc)
            break
    return result


def _slice_receipt():
    return dict(
        scanned=0,
        packed=0,
        unlinked=0,
        retained=0,
        missing=0,
        changed=0,
        partial=0,
        skipped=0,
        errors=[],
        complete=False,
        pending=False,
    )


# 刷盘与 SQLite 的 COMMIT 不能中断。独立后台入口只交给线程一个已准入的原件，
# 到时返回 pending；下一拍收取已提交回执。管理通道的同步授权回调始终在原线程执行。
class _UnlinkGate:
    def __init__(self):
        self.lock = threading.Lock()
        self.options = None

    def bind(self, options):
        # 每次变化都换代。旧调用即使在选中文件后被挂起，也不能在策略往返后重新取得删除权。
        with self.lock:
            if self.options != options:
                self.options = options
            issued = self.options

        def checked_unlink(receipt, now, directory=None):
            (_, _, grace, allowed, held), _ = issued
            task_id, _ = _name_kind(receipt['name'])
            with self.lock:
                if (
                    self.options is not issued
                    or not allowed
                    or task_id in held
                    or now - receipt['packed_at'] < grace
                ):
                    return False
                if directory is not None:
                    os.unlink(receipt['name'], dir_fd=directory)
                return True

        return checked_unlink


class _SliceWorkers:
    def __init__(self):
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='task-call-pack')
        self.pending = {}
        self.gates = weakref.WeakValueDictionary()

    def permission(self, owner, period, max_bytes, grace, now, allowed, held):
        if type(allowed) is not bool:
            raise ValueError('TASK_PACK_INVALID_UNLINK_POLICY')
        held = frozenset((held,) if isinstance(held, str) else held)
        if any(not isinstance(task_id, str) for task_id in held):
            raise ValueError('TASK_PACK_INVALID_HOLD_TASK_ID')
        options = (period, max_bytes, grace, allowed, held)
        with self.lock:
            gate = self.gates.get(owner)
            if gate is None:
                gate = _UnlinkGate()
                self.gates[owner] = gate
            return options, gate.bind((options, now))

    def acquire(self, owner, options, operation):
        with self.lock:
            if owner in self.pending:
                return self.pending[owner]
            if sum(not f.done() for _, f in self.pending.values()) >= 4:
                return None
            if len(self.pending) >= 128:
                oldest = next(key for key, (_, f) in self.pending.items() if f.done())
                del self.pending[oldest]
            item = options, self.pool.submit(operation)
            self.pending[owner] = item
            return item

    def consume(self, owner, item):
        with self.lock:
            if self.pending.get(owner) is not item:
                return False
            del self.pending[owner]
            return True


_slice_workers = _SliceWorkers()


def _reset_slice_workers():
    global _slice_workers
    _slice_workers = _SliceWorkers()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_slice_workers)


def compact_legacy_task_calls_slice(
    owner_home: Path,
    *,
    max_entries: int = 128,
    max_ms: int = 75,
    period: str = 'day',
    max_bytes: int = 50 * 1024 * 1024,
    unlink_grace_seconds: float = 7 * 86400,
    now: float | None = None,
    allow_unlink: bool = True,
    legal_hold_task_ids: Collection[str] = (),
) -> dict:
    """有界推进普通后台迁移；只报告已耐久提交的计数。pending 表示上拍的单项 I/O 尚在途。"""
    _slice_options(now, unlink_grace_seconds, period, max_bytes, max_entries, max_ms)
    result = _slice_receipt()
    owner = Path(owner_home).absolute()
    options, unlink = _slice_workers.permission(
        owner, period, max_bytes, unlink_grace_seconds, now, allow_unlink, legal_hold_task_ids
    )
    deadline = time.monotonic() + max_ms / 1000
    # 共享磁盘繁忙时，I/O 完成与线程重新获调度可能相隔数十毫秒。
    # 调用线程提早返回，已准入的单项仍使用原始截止时间。
    until = deadline - min(0.050, 0.6 * max_ms / 1000)
    operation = partial(
        _compact_legacy_slice,
        owner,
        max_ms=max_ms,
        period=period,
        max_bytes=max_bytes,
        unlink_grace_seconds=unlink_grace_seconds,
        now=now,
        deadline=deadline,
    )
    while result['scanned'] < max_entries and time.monotonic() < until:
        item = _slice_workers.acquire(owner, options, partial(operation, max_entries=max_entries - result['scanned']))
        if item is None:
            result['pending'] = True
            break
        issued, future = item
        try:
            entry = future.result(timeout=max(0, until - time.monotonic()))
        except TimeoutError:
            result['pending'] = True
            break
        except BaseException:
            _slice_workers.consume(owner, item)
            raise
        if not _slice_workers.consume(owner, item):
            continue
        if issued is not options and entry['scanned']:
            # 上拍已查过的目录项不再消耗本拍的遍历额度，只收取一笔回执。各项结果仍全数上报。
            entry['scanned'] = 1
        if entry.get('needs_unlink'):
            # 删除与原件复核在调用线程内完成，不把旧授权交给线程池或留到返回之后。
            entry = _compact_legacy_slice(
                owner,
                max_entries=max_entries - result['scanned'],
                max_ms=max_ms,
                period=period,
                max_bytes=max_bytes,
                unlink_grace_seconds=unlink_grace_seconds,
                now=now,
                deadline=deadline,
                unlink=unlink,
            )
            _merge_slice(result, entry)
            break
        _merge_slice(result, entry)
        # 后台封段仅在旧目录不存在时直接完成。收取旧拍回执还需确认该目录没有出现。
        result['complete'] = (
            result['complete'] and issued == options and not owner.joinpath(*_LEGACY).is_dir()
        )
        # 坏条目的续点已提交，下一拍从该续点继续，避免本拍带错误清掉末尾续点。
        if result['complete'] or entry['errors'] or not entry['scanned']:
            break
    return result


class _MissingRollbackSegment(ValueError):
    def __init__(self, name):
        super().__init__('TASK_PACK_ROLLBACK_SEGMENT_MISSING')
        self.name = name


def _catalog_segments(owner, db, since, result):
    """离线由段自身重建临时定位表，生产索引缺失时也可展开。"""

    try:
        names = set(list_names_beneath(owner, _SEGMENTS))
    except FileNotFoundError:
        names = set()
    # 只有确认索引不存在的独立封段可以按物理长度扫描。
    if not _has_pack_index(owner):
        bounds = None
    else:
        with _pack_db(owner, timeout=0) as live:
            if live is None:
                raise ValueError('TASK_PACK_INDEX_REPLACED')
            bounds = dict(live.execute('SELECT name,size FROM segments'))
            for name in bounds.keys() - names:
                if (
                    _SEGMENT.fullmatch(name)
                    and _retirement_intent(live, name) is not None
                    and not _segment_referenced(live, name)
                ):
                    del bounds[name]
    if bounds is not None:
        missing = min(bounds.keys() - names, default=None)
        if missing is not None:
            raise _MissingRollbackSegment(missing)
    for name in sorted(bounds if bounds is not None else (n for n in names if _SEGMENT.fullmatch(n))):
        if not _SEGMENT.fullmatch(name):
            raise ValueError('TASK_PACK_INVALID_OFFSET')
        fd = open_readonly_file_beneath(owner, (*_SEGMENTS, name))
        with os.fdopen(fd, 'rb') as stream:
            size = os.fstat(fd).st_size
            end = size if bounds is None else bounds[name]
            if not 0 <= end <= size:
                raise ValueError('TASK_PACK_SEGMENT_TRUNCATED')
            while stream.tell() < end:
                start = stream.tell()
                line = stream.readline(_MAX_FRAME + 1)
                if stream.tell() > end:
                    raise ValueError('TASK_PACK_INCOMPLETE_FRAME')
                if bounds is None and (line.startswith(_UNPUBLISHED_FRAME) or _UNPUBLISHED_FRAME.startswith(line)):
                    # 仅凭物理尾无法分辨未提交与已提交未确认，恢复其余已证实帧并显式保留缺口。
                    _record_error(result, name, ValueError('TASK_PACK_ROLLBACK_PUBLICATION_PENDING'))
                    continue
                frame, raw = _decode_frame(line)
                leaf = frame['original_relpath'][len(_BASE) :]
                task_id, kind = _name_kind(leaf)
                if since is None or frame['packed_at'] >= since:
                    db.execute('INSERT OR IGNORE INTO selected VALUES (?)', (task_id,))
                ptr = (
                    name,
                    start,
                    len(line),
                    frame['sha256'],
                    frame['original_relpath'],
                    frame['updated_at'],
                    frame['packed_at'],
                )
                if kind == 'meta':
                    row = validate_task_metadata(json.loads(raw), task_id)
                    _check_legacy_owner(owner, row)
                    db.execute('INSERT OR REPLACE INTO head_frames VALUES (?,?,?,?,?,?,?,?)', (task_id, *ptr))
                    _index_metadata(db, row, ptr)
                else:
                    gen, first, last = _round_range(raw, frame['pos'], leaf)
                    _index_rounds(db, task_id, gen, frame['pos'], first, last, len(raw), ptr)
                    if frame.get('published') == 1 or (bounds is not None and 'published' in frame):
                        # 正文允许被合包帧覆盖，任务头仍须凭已提交的单轮追加帧重建。
                        if first == last:
                            db.execute(
                                'INSERT INTO head_appends VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) '
                                'ON CONFLICT(task_id,generation,pos,base_updated_at,base_sha256) DO UPDATE SET '
                                '(sequence,segment,offset,length,sha256,original_relpath,updated_at,packed_at)='
                                '(excluded.sequence,excluded.segment,excluded.offset,excluded.length,'
                                'excluded.sha256,excluded.original_relpath,excluded.updated_at,excluded.packed_at) '
                                'WHERE excluded.updated_at>=head_appends.updated_at',
                                (task_id, gen, frame['pos'], *frame['base'], first, *ptr),
                            )
                        db.execute(
                            'INSERT INTO sparse_tail VALUES (?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET '
                            '(updated_at,base_updated_at,base_sha256)='
                            '(excluded.updated_at,excluded.base_updated_at,excluded.base_sha256) '
                            'WHERE excluded.updated_at>sparse_tail.updated_at',
                            (task_id, frame['updated_at'], *frame['base']),
                        )
                    if 'source_size' in frame:
                        size = frame['source_size']
                        if type(size) is not int or not 0 < size <= _MAX_BODY:
                            raise ValueError('TASK_PACK_INVALID_ROUND_SIZE')
                        db.execute(
                            'INSERT INTO originals VALUES (?,?,?,?) ON CONFLICT(task_id,generation) DO UPDATE SET '
                            'size=excluded.size,updated=excluded.updated WHERE excluded.updated>=originals.updated',
                            (task_id, gen, size, frame['updated_at']),
                        )


def _round_image(owner, db, task_id, gen, size):
    pos = 0
    for chunk in db.execute('SELECT * FROM rounds WHERE task_id=? AND generation=? ORDER BY pos', (task_id, gen)):
        if size is not None and pos == size:
            break
        if chunk['pos'] != pos:
            raise ValueError('TASK_PACK_ROLLBACK_GAP')
        raw = _read_pointer(owner, chunk)
        pos += len(raw)
        yield raw


def _install_image(owner, name, chunks, updated, expected_size=None):
    expected = hashlib.sha256()
    size = 0
    for data in chunks():
        size += len(data)
        expected.update(data)
    if expected_size is not None and size != expected_size:
        raise ValueError('TASK_PACK_ROLLBACK_ROUND_WATERMARK')
    parts = (*_LEGACY, name)
    try:
        fd = open_readonly_file_beneath(owner, parts)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if hashlib.file_digest(stream, 'sha256').digest() == expected.digest():
                return 'unchanged'
            if info.st_mtime_ns > updated:
                return 'conflicts'
    write_chunks_atomic_beneath(owner, parts, chunks())
    return 'restored'


def _logical_metadata(row):
    ref = row.get('_rounds')
    if not ref:
        return row

    def unbind(item):
        return {**item, 'stamp': item['stamp'][2]}

    normalized = unbind(ref)
    if 'segments' in ref:
        normalized['segments'] = [unbind(item) for item in ref['segments']]
    return {**row, '_rounds': normalized}


def _bind_stamps(raw, ref):
    """保留旧 JSON 的缩进、键序、转义和编码，只替换物理定位数组中变化的整数。"""
    import codecs

    encoding = json.detect_encoding(raw)
    prefix = b''
    for bom, codec in (
        (codecs.BOM_UTF32_BE, 'utf-32-be'),
        (codecs.BOM_UTF32_LE, 'utf-32-le'),
        (codecs.BOM_UTF16_BE, 'utf-16-be'),
        (codecs.BOM_UTF16_LE, 'utf-16-le'),
        (codecs.BOM_UTF8, 'utf-8'),
    ):
        if raw.startswith(bom):
            prefix, encoding = bom, codec
            break
    source = raw[len(prefix) :].decode(encoding)
    decode = json.JSONDecoder().raw_decode
    whitespace = re.compile(r'\s*')

    def skip(i):
        return whitespace.match(source, i).end()

    def items(start):
        obj = source[start] == '{'
        i = skip(start + 1)
        while source[i] not in '}]':
            key = None
            if obj:
                key, after = decode(source, i)
                i = skip(skip(after) + 1)
            value, end = decode(source, i)
            yield key, value, i, end
            i = skip(end)
            if source[i] != ',':
                break
            i = skip(i + 1)

    def field(start, key):
        return next(pos for name, _, pos, _ in items(start) if name == key)

    root = field(skip(0), '_rounds')
    references = [(root, ref)]
    if ref.get('segments'):
        elements = items(field(root, 'segments'))
        references.extend((element[2], part) for element, part in zip(elements, ref['segments'], strict=True))
    edits = []
    for obj, part in references:
        fields = items(field(obj, 'stamp'))
        edits.extend(
            (start, end, str(new))
            for (_, old, start, end), new in zip(fields, part['stamp'], strict=True)
            if old != new
        )
    # 从原字串取片段，避免按整数次数复制整个大头。
    pieces, previous = [], 0
    for start, end, value in sorted(edits):
        pieces.extend((source[previous:start], value))
        previous = end
    pieces.append(source[previous:])
    return prefix + ''.join(pieces).encode(encoding)


def _replay_head_suffix(owner, db, record, row):
    version = record['updated_at']
    ref = row.get('_rounds')
    if not ref or ref.get('retired') or ref['stamp'][0]:
        return version
    # 只有快照之后、同一虚拟代、从精确字节和序号水位继续追加的单轮次可前推任务头。
    anchor = (record['updated_at'], record['sha256'])
    chunks = db.execute(
        'SELECT * FROM head_appends WHERE task_id=? AND generation=? AND pos>=? '
        'AND base_updated_at=? AND base_sha256=? ORDER BY pos',
        (row['task_id'], ref['generation'], ref['stamp'][2], *anchor),
    )
    for chunk in chunks:
        expected_position = row['_rounds']['stamp'][2]
        expected_sequence = row['_rounds']['count'] + 1
        if (
            chunk['pos'] != expected_position or chunk['updated_at'] <= version
            or chunk['sequence'] != expected_sequence
        ):
            break
        envelope, raw = _read_pointer(owner, chunk, envelope=True)
        if 'published' not in envelope:
            break
        if envelope['base'] != anchor:
            raise ValueError('TASK_PACK_ROLLBACK_HEAD_ANCHOR_MISMATCH')
        frame, = _frames(raw)
        data = frame['row']
        if not row['root_run_id'] and data.get('root_run_id'):
            raise ValueError('TASK_PACK_ROLLBACK_MISSING_HEAD_CHECKPOINT')
        version = chunk['updated_at']
        _extend_round_head(
            row, data, ref['generation'], expected_sequence, expected_position + len(raw), version,
            ref.get('segments', []),
        )
    # 若字节与轮次水位都有证明，但绑定到另一任务头，保留明确的基座冲突回执。
    current = row['_rounds']
    if db.execute(
        'SELECT 1 FROM head_appends WHERE task_id=? AND generation=? AND pos=? AND sequence=? '
        'AND updated_at>? AND (base_updated_at,base_sha256)<>(?,?) LIMIT 1',
        (row['task_id'], ref['generation'], current['stamp'][2], current['count'] + 1, version, *anchor),
    ).fetchone():
        raise ValueError('TASK_PACK_ROLLBACK_HEAD_ANCHOR_MISMATCH')
    return version


def _unpack_task(owner, db, task_id, result):
    record = db.execute('SELECT * FROM task_calls WHERE task_id=?', (task_id,)).fetchone()
    sparse_tail = db.execute(
        'SELECT updated_at,base_updated_at,base_sha256 FROM sparse_tail WHERE task_id=?', (task_id,)
    ).fetchone()
    if sparse_tail is not None and (record is None or sparse_tail['updated_at'] > record['updated_at']):
        # 合包可能保留一份期间同步来的旧散头，但追加帧声明的基座才是当时线上选中的头。
        record = db.execute(
            'SELECT * FROM head_frames WHERE task_id=? AND updated_at=? AND sha256=?',
            (task_id, sparse_tail['base_updated_at'], sparse_tail['base_sha256']),
        ).fetchone()
        if record is None:
            raise ValueError('TASK_PACK_ROLLBACK_HEAD_ANCHOR_MISSING')
    raw = _read_pointer(owner, record) if record else None
    row = json.loads(raw) if raw is not None else {}
    head_updated = _replay_head_suffix(owner, db, record, row) if record is not None else 0
    if sparse_tail is not None and sparse_tail[0] > head_updated:
        raise ValueError('TASK_PACK_ROLLBACK_ROUND_SUFFIX_GAP')
    if record is not None and head_updated > record['updated_at']:
        raw = _encode(row).encode()
    ref = row.get('_rounds', {})
    loose = _loose(owner, task_id + '.json', _OWNER_INDEX_MAX_DOCUMENT_BYTES)
    if loose and raw is not None and loose[0] != raw and loose[1][3] > head_updated:
        try:
            existing = json.loads(loose[0])
            if _logical_metadata(existing) != _logical_metadata(row):
                result['conflicts'] += 1
                return
        except (ValueError, KeyError, TypeError):
            result['conflicts'] += 1
            return
    gens = {entry['generation']: (entry, True) for entry in ref.get('segments', ())}
    if 'generation' in ref:
        gens[ref['generation']] = (ref, False)
    rebound = False
    for group in db.execute(
        '''SELECT generation,max(updated_at) AS updated,original_relpath FROM rounds
                                WHERE task_id=? GROUP BY generation ORDER BY updated''',
        (task_id,),
    ):
        gen, round_updated, original = group
        entry, sealed = gens.get(gen, (None, None))
        if ref.get('retired') or entry is None and record:
            continue  # 已被显式替换的旧代不能覆盖当前活动卷。
        name = _round_name(task_id, gen if sealed else None) if entry is not None else original[len(_BASE) :]
        size = entry['stamp'][2] if entry is not None else None
        if record is None:
            original_size = db.execute(
                'SELECT size FROM originals WHERE task_id=? AND generation=?', (task_id, gen)
            ).fetchone()
            if original_size is None:
                continue
            size = original_size[0]
        state = _install_image(owner, name, partial(_round_image, owner, db, task_id, gen, size), round_updated, size)
        result[state] += 1
        if state == 'conflicts':
            return
        if entry is not None and not ref.get('retired'):
            actual, stamp = _snapshot(owner, task_id, (*_LEGACY, name))
            if actual != gen or stamp[2] != entry['stamp'][2]:
                raise ValueError('TASK_PACK_ROLLBACK_ROUND_WATERMARK')
            rebound |= stamp != entry['stamp']
            entry['stamp'] = stamp
    if raw is None:
        return
    # 迁移中仍在散目录的关联代也要核实，不能发布指向缺失轮次的旧版头。
    if not ref.get('retired'):
        for gen, (entry, sealed) in gens.items():
            actual, stamp = _snapshot(owner, task_id, (*_LEGACY, _round_name(task_id, gen if sealed else None)))
            if actual != gen or stamp[2] != entry['stamp'][2]:
                raise ValueError('TASK_PACK_ROLLBACK_ROUND_WATERMARK')
            rebound |= stamp != entry['stamp']
            entry['stamp'] = stamp
    name = task_id + '.json'
    target = _bind_stamps(raw, ref) if rebound else raw
    # 只改物理绑定的旧头也是同一原件，允许原位校准。其余较新的旧版写入保留。
    if loose is not None and loose[1][3] > head_updated:
        head_updated = loose[1][3]
    state = _install_image(owner, name, lambda: (target,), head_updated)
    result[state] += 1
    result['rebound'] += int(rebound and state == 'restored')


def _unpack_sqlite_error(result, error):
    _record_error(result, 'task_calls_segments', error)
    details = sqlite_error_details(error, include_cleanup=False)
    if 'status' in details:
        retryable, code, reason = error.retryable, error.error_code, error.reason
    else:
        retryable = details['sqlite_primary_code'] in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        code = details['sqlite_errorname'] or 'TASK_PACK_ROLLBACK_SQLITE_ERROR'
        reason = code
    result.update(
        status='retry' if retryable else 'blocked', error_code=code,
        effect_outcome='not_started', deferred_reason=reason,
        next_action=('保持停写，待原 SQLite 连接恢复后重试。' if retryable else
                     '保留段和索引原件，处理原 SQLite 错误后再重试展开。'),
    )
    return result


def unpack_segments_to_legacy(owner_home: Path, *, since_ts: float | None = None) -> dict:
    """停写后按原路径展开。时间筛选任务，关联的早期轮次一并恢复。"""
    if since_ts is not None and not math.isfinite(since_ts):
        raise ValueError('TASK_PACK_INVALID_SINCE')
    return _unpack_segments(Path(owner_home).absolute(), since_ts)


def _unpack_receipt():
    return dict(restored=0, unchanged=0, conflicts=0, skipped=0, rebound=0, errors=[], complete=False)


def _unpack_segments(owner, since_ts=None, *, owner_locked=False):
    result = _unpack_receipt()
    with ExitStack() as resources:
        try:
            # 匿名临时库只占自身连接额度，容量账本中的路径不创建数据库文件。
            db = resources.enter_context(closing(open_budgeted_sqlite(owner.joinpath(*_ROLLBACK_CATALOG), '', timeout=0)))
        except sqlite3.Error as error:
            return _unpack_sqlite_error(result, error)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA auto_vacuum=INCREMENTAL')
        db.execute(f'PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}')
        db.executescript(_SCHEMA)
        db.execute(
            'CREATE TABLE originals(task_id,generation,size,updated,PRIMARY KEY(task_id,generation)) WITHOUT ROWID'
        )
        db.execute('CREATE TABLE selected(task_id TEXT PRIMARY KEY) WITHOUT ROWID')
        db.execute(
            f'CREATE TABLE head_frames(task_id TEXT NOT NULL,{_COLUMNS},'
            'PRIMARY KEY(task_id,updated_at,sha256)) WITHOUT ROWID'
        )
        db.execute(
            'CREATE TABLE head_appends(task_id TEXT NOT NULL,generation TEXT NOT NULL,pos INTEGER NOT NULL,'
            'base_updated_at INTEGER NOT NULL,base_sha256 TEXT NOT NULL,sequence INTEGER NOT NULL,'
            f'{_COLUMNS},PRIMARY KEY(task_id,generation,pos,base_updated_at,base_sha256)) WITHOUT ROWID'
        )
        db.execute(
            'CREATE TABLE sparse_tail(task_id TEXT PRIMARY KEY, updated_at INTEGER NOT NULL,'
            'base_updated_at INTEGER NOT NULL, base_sha256 TEXT NOT NULL) WITHOUT ROWID'
        )
        try:
            _catalog_segments(owner, db, since_ts, result)
        except sqlite3.Error as error:
            return _unpack_sqlite_error(result, error)
        except (OSError, ValueError, KeyError, TypeError) as error:
            name = error.name if isinstance(error, _MissingRollbackSegment) else 'task_calls_segments'
            _record_error(result, name, error)
            return result
        tasks = db.execute('SELECT task_id FROM selected')

        for (task_id,) in tasks:
            try:
                with nullcontext() if owner_locked else _lock(owner):
                    _unpack_task(owner, db, task_id, result)
            except (OSError, ValueError, KeyError, TypeError) as error:
                _record_error(result, task_id, error)
    result['complete'] = not (result['conflicts'] or result['skipped'])
    return result


def _park_rollback_pack(owner, archive, *, has_segments, has_index):
    with ExitStack() as resources:
        source = open_directory_beneath(owner, PARTS, require_dir_fd=True)
        resources.callback(os.close, source)
        target = open_directory_beneath(owner, (*PARTS, archive), create=True, require_dir_fd=True)
        resources.callback(os.close, target)
        os.fsync(source)
        if has_index:
            for suffix in ('-journal', '-wal', '-shm'):
                if os.path.lexists(owner.joinpath(*PARTS, _PACK_INDEX[-1] + suffix)):
                    raise ValueError('TASK_PACK_ROLLBACK_INDEX_SIDECAR: stop all processes using the owner and retry')
        for name, required, is_directory in ((_SEGMENTS[-1], has_segments, True), (_PACK_INDEX[-1], has_index, False)):
            if not required:
                continue
            try:
                info = os.stat(name, dir_fd=source, follow_symlinks=False)
            except FileNotFoundError:
                info = os.stat(name, dir_fd=target, follow_symlinks=False)
                present = False
            else:
                present = True
            valid = stat.S_ISDIR(info.st_mode) if is_directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            if not valid or info.st_uid != os.geteuid():
                raise ValueError('TASK_PACK_ROLLBACK_ARCHIVE_SOURCE_UNSAFE')
            if present:
                try:
                    os.stat(name, dir_fd=target, follow_symlinks=False)
                except FileNotFoundError:
                    os.rename(name, name, src_dir_fd=source, dst_dir_fd=target)
                else:
                    raise ValueError('TASK_PACK_ROLLBACK_ARCHIVE_COLLISION')
            os.fsync(target)
            os.fsync(source)


def downgrade_task_call_pack_for_rollback(owner_home: Path) -> dict:
    """停写后完整展开，再移走冷段和索引，让旧版只读取已重建的散件。"""
    owner = Path(owner_home).absolute()
    path = owner.joinpath(*_PACK_INDEX)
    owner_root = _runtime_owner_root(owner)
    in_runtime_db = owner_root is not None and _has_runtime_telemetry_state(owner_root)
    if not in_runtime_db and not os.path.lexists(path) and not os.path.lexists(owner.joinpath(*_SEGMENTS)):
        return _unpack_segments(owner)
    with _lock(owner):
        in_runtime_db = owner_root is not None and _has_runtime_telemetry_state(owner_root)
        has_disk_index = os.path.lexists(path)
        has_index = in_runtime_db or has_disk_index
        prepared = None
        if has_index:
            try:
                with _pack_db(owner) as index:
                    if index is None:
                        raise ValueError('TASK_PACK_INDEX_REPLACED')
                    prepared = index.execute('SELECT value FROM progress WHERE key=?', (_ROLLBACK_PREPARED,)).fetchone()
            except sqlite3.Error as error:
                return _unpack_sqlite_error(_unpack_receipt(), error)
        if prepared is None:
            result = _unpack_segments(owner, owner_locked=True)
            if not result['complete']:
                return result
            archive = 'task_calls_rollback.' + secrets.token_hex(16)
            has_segments = os.path.lexists(owner.joinpath(*_SEGMENTS))
            if has_index:
                with _pack_db(owner, write=True) as index:
                    # 直到索引最后移走，旧版始终无法取得已展开冷段的定位权。
                    index.fence_sparse_frames()
                    index.execute(
                        'INSERT INTO progress VALUES (?,?)', (_ROLLBACK_PREPARED, _encode([archive, has_segments, result]))
                    )
        else:
            archive, has_segments, result = json.loads(prepared[0])
            if (
                not isinstance(archive, str) or not re.fullmatch(r'task_calls_rollback\.[0-9a-f]{32}', archive)
                or type(has_segments) is not bool or not isinstance(result, dict) or result.get('complete') is not True
            ):
                raise ValueError('TASK_PACK_ROLLBACK_INVALID_PREPARATION')
        if has_segments or has_disk_index:
            _park_rollback_pack(owner, archive, has_segments=has_segments, has_index=has_disk_index)
        if in_runtime_db and owner_root is not None:
            _clear_runtime_telemetry_tables(owner_root)
        if has_segments or has_disk_index:
            return dict(result, archived_pack='/'.join((*PARTS, archive)))
        return dict(result)


def _maintain_packed(request, owner, policy, result):
    """在原留存裁决下结清一项轮次责任，再按段回收没有活动定位的过期字节。"""
    cursor = result['cursor']
    cut = request.now - policy.audit_days * 86400
    with _pack_db(owner) as db:
        entry = (
            None
            if db is None or not policy.audit_days
            else db.execute(
                '''SELECT t.*, p.value AS head_progress FROM task_calls t
            LEFT JOIN progress p ON p.key=?||t.task_id
            WHERE task_id>? AND status IN ('succeeded','failed','cancelled') AND ended_at<?
            ORDER BY task_id LIMIT 1''',
                (_HEAD_PROGRESS, cursor.get('after_task', ''), cut),
            ).fetchone()
        )
    if entry is not None:
        task_id = entry['task_id']
        cursor['after_task'] = task_id
        result['items'] = 1
        try:
            row = json.loads(_project_head(owner, entry, _head_progress(entry)))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            result.update(protected=1, deferred_reason='task_telemetry_source_' + type(exc).__name__)
            return result
        ref = row.get('_rounds')
        retire_rounds = bool(ref and not ref.get('retired'))
        if (
            task_id in policy.legal_hold_task_ids
            or (not retire_rounds and entry['packed_at'] >= cut)
            or not _canonical_terminal(request.home, row)
        ):
            result['protected'] += 1
            return result

        def retire_body():
            from .telemetry_ledger import _encode

            with _lock(owner), _pack_db(owner, write=True) as db:
                current_policy, _ = _policy(request.home)
                current = _indexed_head(db, task_id)
                if (
                    not current
                    or current['sha256'] != entry['sha256']
                    or current['updated_at'] != entry['updated_at']
                    or current['head_progress'] != entry['head_progress']
                    or current_policy != policy
                    or owner.joinpath(*_LEGACY, task_id + '.json').exists()
                    or db.execute(
                        'SELECT 1 FROM legacy WHERE original_relpath=?', (_BASE + _round_name(task_id),)
                    ).fetchone()
                ):
                    return
                if not _canonical_terminal(request.home, row):
                    return
                if retire_rounds:
                    row['_rounds']['retired'] = True
                version = _new_version(owner, task_id, current)
                _store_metadata(
                    owner,
                    db,
                    row,
                    _encode(row).encode(),
                    version,
                    request.now,
                    getattr(request.config, 'cold_segment_period', 'day'),
                    getattr(request.config, 'cold_segment_max_bytes', SEGMENT_BYTES),
                    prior=current,
                )
                if retire_rounds:
                    db.execute('DELETE FROM rounds WHERE task_id=?', (task_id,))
                    result['deleted_items'] += 1

        request.run_write(retire_body)
        return result
    cursor.update(phase='segments', scan={})
    cursor.pop('after_task', None)
    return result


def _retirement_intent(db, name):
    row = db.execute('SELECT value FROM progress WHERE key=?', (_RETIRING + name,)).fetchone()
    if row is None:
        return None
    stamp = json.loads(row[0])
    if stamp is not None and (
        not isinstance(stamp, list) or len(stamp) != 5 or any(type(value) is not int for value in stamp)
    ):
        raise ValueError('TASK_PACK_INVALID_SEGMENT_RETIREMENT')
    return row[0]


def _segment_referenced(db, name):
    return any(
        db.execute(f'SELECT 1 FROM {table} WHERE segment=? LIMIT 1', (name,)).fetchone()
        for table in ('task_calls', 'rounds', 'legacy', 'pieces')
    )


def _unlink_retiring_segment(owner, name, stamp):
    """凭已提交的文件身份删除；重放时也要刷已删除路径所在的目录。"""
    directory = None
    try:
        if _UNLINK_BY_DIR_FD:
            directory = open_directory_beneath(owner, _SEGMENTS)
            path = name
        else:
            path = _portable_directory(owner, _SEGMENTS, create=False) / name
    except FileNotFoundError:
        return True
    try:
        try:
            info = os.stat(path, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or json.dumps(_stamp(info)) != stamp:
                return False
            os.unlink(path, dir_fd=directory)
        if directory is not None:
            os.fsync(directory)
    finally:
        if directory is not None:
            os.close(directory)
    return True


def _checkpoint_heads_before_retirement(owner, db, request):
    saved = db.execute('SELECT value FROM progress WHERE key=?', (_RETIREMENT_HEAD_CHECKPOINT,)).fetchone()
    upper = _HEAD_PROGRESS[:-1] + ';'
    if saved is None:
        latest = db.execute(
            'SELECT key FROM progress WHERE key>? AND key<? ORDER BY key DESC LIMIT 1', (_HEAD_PROGRESS, upper)
        ).fetchone()
        state = (_HEAD_PROGRESS, latest[0]) if latest else None
    else:
        state = json.loads(saved[0])
        if state is None:
            return True
        if (
            not isinstance(state, list) or len(state) != 2
            or not all(isinstance(key, str) for key in state)
            or not _HEAD_PROGRESS <= state[0] <= state[1] < upper
        ):
            raise ValueError('TASK_PACK_INVALID_RETIREMENT_HEAD_CHECKPOINT')

    pending = db.execute(
        'SELECT key FROM progress WHERE key>? AND key<=? ORDER BY key LIMIT 1', state
    ).fetchone() if state is not None else None
    if pending is not None:
        key = pending[0]
        entry = _indexed_head(db, key[len(_HEAD_PROGRESS) :])
        if entry is None:
            raise ValueError('TASK_PACK_RETIREMENT_HEAD_ANCHOR_MISSING')
        progress = _head_progress(entry)
        if progress is not None:
            row = json.loads(_read_pointer(owner, entry))
            _store_sparse_checkpoint(
                owner, db, entry, progress, row, request.now,
                getattr(request.config, 'cold_segment_period', 'day'),
                getattr(request.config, 'cold_segment_max_bytes', SEGMENT_BYTES),
            )
        else:
            db.execute('DELETE FROM progress WHERE key=?', (key,))
        state = (key, state[1])
    else:
        state = None
    # 每拍至多补一个旧头。新重包已先做快照，新增进度无需重启这次补齐。
    db.execute('INSERT OR REPLACE INTO progress VALUES (?,?)', (_RETIREMENT_HEAD_CHECKPOINT, _encode(state)))
    return state is None


def _retire_segment(request, owner, policy, result):
    cursor = result['cursor']
    if not policy.audit_days or policy.legal_hold_task_ids:
        cursor.update(phase='tasks', scan={})
        return result
    after_segment = cursor.get('after_segment', '')
    with _pack_db(owner) as db:
        segment = (
            None
            if db is None
            else db.execute(
                'SELECT * FROM segments WHERE name>? AND packed_at<? ORDER BY name LIMIT 1',
                (after_segment, request.now - policy.audit_days * 86400),
            ).fetchone()
        )
    if segment is None:
        cursor.pop('after_segment', None)
        cursor.update(phase='tasks', scan={})
        return result
    name = segment['name']
    cursor['after_segment'] = name
    result['items'] = 1

    def eligible(db):
        current, _ = _policy(request.home)
        return (
            current == policy
            and db.execute('SELECT * FROM segments WHERE name=?', (name,)).fetchone() == segment
            and not _segment_referenced(db, name)
        )

    def retire():
        if not _SEGMENT.fullmatch(name):
            return
        key = _RETIRING + name
        with _lock(owner):
            with _pack_db(owner, write=True) as db:
                if not eligible(db):
                    return
                if not _checkpoint_heads_before_retirement(owner, db, request):
                    cursor['after_segment'] = after_segment
                    result['deferred_reason'] = 'task_telemetry_retirement_head_checkpoint'
                    return
                stamp = _retirement_intent(db, name)
                if stamp is None:
                    try:
                        stamp = _segment_stamp(owner, name)
                    except FileNotFoundError:
                        stamp = 'null'
                    db.execute('INSERT INTO progress VALUES (?,?)', (key, stamp))
            # 即使随后删完文件而事务回滚，离线展开也能读到已经提交的零引用退役意图。
            with _pack_db(owner, write=True) as db:
                if not eligible(db) or _retirement_intent(db, name) != stamp:
                    return
                if not _unlink_retiring_segment(owner, name, stamp):
                    result.update(protected=1, deferred_reason='task_telemetry_retiring_segment_changed')
                    return
                db.execute('DELETE FROM segments WHERE name=?', (name,))
                db.execute('DELETE FROM progress WHERE key=?', (key,))
                db.execute('PRAGMA incremental_vacuum(8)')
            result['deleted_items'] += 1

    request.run_write(retire)
    return result


# 每片只校验一小段完整 JSONL 行。大的单行仍受领域既有的 1 MiB 上限约束。
_ROUND_COPY_BYTES = 64 * 1024


def _chunk_size(max_bytes):
    return min(_ROUND_COPY_BYTES, max(1, (max_bytes - 512) * 3 // 4)) if max_bytes else _ROUND_COPY_BYTES


def _stage_legacy(owner, db, name, state, now, period, max_bytes):
    task_id, kind = _name_kind(name)
    if kind == 'meta':
        return _pack_legacy(owner, db, name, now, period, max_bytes)
    try:
        fd = open_readonly_file_beneath(owner, (*_LEGACY, name))
    except FileNotFoundError:
        state.pop('file', None)
        return 'missing'
    try:
        _lock_legacy_file(fd, exclusive=False)
        stamp = _stamp(os.fstat(fd))
        chunk_size = _chunk_size(max_bytes)
        if stamp[2] <= chunk_size:
            state.pop('file', None)
            return _pack_legacy(owner, db, name, now, period, max_bytes)
        if stamp[2] > _MAX_BODY:
            raise ValueError('TASK_PACK_LEGACY_VOLUME_TOO_LARGE')
        encoded = _encode(stamp)
        part = state.get('file')
        if part is None or part['stamp'] != encoded:
            prior = db.execute('SELECT stamp FROM legacy WHERE name=?', (name,)).fetchone()
            if prior and prior[0] == encoded:
                state.pop('file', None)
                return 'retained'
            db.execute('DELETE FROM pieces WHERE name=?', (name,))
            db.execute('DELETE FROM verified WHERE name=?', (name,))
            db.execute('DELETE FROM legacy WHERE name=?', (name,))
            part = dict(name=name, pos=0, stamp=encoded)
        pos = part['pos']
        raw = os.pread(fd, chunk_size, pos)
        if b'\n' not in raw:
            raw = os.pread(fd, _OWNER_INDEX_MAX_ROW_BYTES + 1, pos)
            end = raw.find(b'\n')
        else:
            end = raw.rfind(b'\n')
        if end < 0:
            raise ValueError('TASK_PACK_INCOMPLETE_OR_OVERSIZE_ROUND')
        raw = raw[: end + 1]
        gen, first, last = _round_range(raw, pos, name)
        if pos and (part['generation'] != gen or part['last'] and first != part['last'] + 1):
            raise ValueError('TASK_PACK_LEGACY_SEQUENCE_CONFLICT')
        if _stamp(os.fstat(fd)) != stamp:
            raise OSError('TASK_PACK_SOURCE_CHANGED')
        pointer = _append_frame(
            owner, db, name, raw, stamp[3], now, period, max_bytes, pos=pos, source_size=stamp[2]
        )
        db.execute(
            'INSERT INTO pieces VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (name, pos, len(raw), gen, first, last, *pointer),
        )
        part.update(generation=gen, last=last, pos=pos + len(raw))
        if part['pos'] < stamp[2]:
            state['file'] = part
            return 'partial'
        # 同个稳定原件的全部片段一次发表。未完成与损坏的中间片不能取得删除权限。
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            source_digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if _stamp(os.fstat(fd)) != stamp:
            raise OSError('TASK_PACK_SOURCE_CHANGED')
        _checkpoint_sparse_head_before_repack(owner, db, task_id, gen, stamp[2], stamp[3], now, period, max_bytes)
        db.execute(
            'DELETE FROM rounds WHERE task_id=? AND generation=? AND pos<? AND updated_at<=?',
            (task_id, gen, stamp[2], stamp[3]),
        )
        for piece in db.execute('SELECT * FROM pieces WHERE name=? ORDER BY pos', (name,)):
            ptr = tuple(piece[k] for k in _POINTER.split(','))
            _index_rounds(
                db, task_id, gen, piece['pos'], piece['first_seq'], piece['last_seq'], piece['raw_size'], ptr
            )
        db.execute(
            'INSERT OR REPLACE INTO legacy VALUES (?,?,?,?,?,?,?,?,?)',
            (name, encoded, pointer[0], 0, 0, source_digest, pointer[4], stamp[3], now),
        )
        _refresh_round_coverage(owner, db, task_id)
        state.pop('file', None)
        return 'packed'
    finally:
        os.close(fd)


def _segment_stamp(owner, segment):
    fd = open_readonly_file_beneath(owner, (*_SEGMENTS, segment))
    try:
        return json.dumps(_stamp(os.fstat(fd)))
    finally:
        os.close(fd)


def _purge_legacy(owner, db, receipt, state, now, unlink):
    name = receipt['name']
    task_id, _ = _name_kind(name)
    if db.execute("SELECT 1 FROM task_calls WHERE task_id=? AND status='running'", (task_id,)).fetchone():
        return 'retained'
    if receipt['length']:
        return _remove_covered(owner, db, receipt, now, unlink)
    pos = state.get('verify_pos', 0)
    if pos == 0:
        db.execute('DELETE FROM verified WHERE name=?', (name,))
    try:
        fd = open_readonly_file_beneath(owner, (*_LEGACY, name))
    except FileNotFoundError:
        _drop_receipt(db, name)
        return 'missing'
    try:
        _lock_legacy_file(fd, exclusive=True)
        stamp = _stamp(os.fstat(fd))
        if _encode(stamp) != receipt['stamp']:
            return 'changed'
        piece = db.execute('SELECT * FROM pieces WHERE name=? AND pos=?', (name, pos)).fetchone()
        if piece is None:
            raise ValueError('TASK_PACK_MISSING_ROUND_PIECE')
        before = _segment_stamp(owner, piece['segment'])
        raw = _read_pointer(owner, piece)
        if (
            os.pread(fd, piece['raw_size'], pos) != raw
            or _stamp(os.fstat(fd)) != stamp
            or _segment_stamp(owner, piece['segment']) != before
        ):
            raise ValueError('TASK_PACK_ROUND_PIECE_CHANGED')
        saved = db.execute(
            'SELECT stamp FROM verified WHERE name=? AND segment=?', (name, piece['segment'])
        ).fetchone()
        if saved and saved[0] != before:
            return 'changed'
        db.execute('INSERT OR REPLACE INTO verified VALUES (?,?,?)', (name, piece['segment'], before))
        if pos + len(raw) < stamp[2]:
            state['verify_pos'] = pos + len(raw)
            return 'partial'
        if pos + len(raw) != stamp[2]:
            raise ValueError('TASK_PACK_ROUND_LENGTH_CONFLICT')
        for segment, proof in db.execute('SELECT segment,stamp FROM verified WHERE name=?', (name,)):
            if _segment_stamp(owner, segment) != proof:
                return 'changed'
        directory = open_directory_beneath(owner, _LEGACY)
        try:
            if _stamp(os.stat(name, dir_fd=directory, follow_symlinks=False)) != stamp:
                return 'changed'
            if not unlink(receipt, now, directory):
                return 'retained'
            os.fsync(directory)
        finally:
            os.close(directory)
        _drop_receipt(db, name)
        return 'unlinked'
    finally:
        os.close(fd)


def _drop_receipt(db, name):
    for table in ('legacy', 'pieces', 'verified'):
        db.execute(f'DELETE FROM {table} WHERE name=?', (name,))
