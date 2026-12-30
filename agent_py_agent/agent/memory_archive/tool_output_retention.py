# LLM: 仅管理Owner规范根下已结束attempt的到期正文；先刷退休证据再删正文，未知事实一律保留；主索引冷行在休息期
#   由 tool_output_index_segments 分片移入封存段（热行与存活正文的行留在主索引）。
# 模块用途: 分片退休工具输出并为读取端提供可核验的过期状态，不管理任务目录。
from __future__ import annotations

import json
import math
import os
import sqlite3
import stat
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from ..common.bounded_read import read_at_most
from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    ensure_private_dir,
    open_readonly_file_beneath,
)
from ..common.tool_output_paths import tool_output_root
from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_readonly_probe_uri
from .artifact.offset_index import ARTIFACT_OFFSET_APPEND_WITNESS_FILE

# Owner根工具输出正文默认保留天数。
OWNER_TOOL_OUTPUT_RETENTION_DAYS = 30
# 完整扫描后再次扫描的最小间隔秒数。
_TOOL_OUTPUT_PASS_INTERVAL_SECONDS = 3600.0
# 单个工具输出包装文件最多读取的字节数。
_TOOL_OUTPUT_WRAPPER_MAX_BYTES = 1024 * 1024
# 已失去数据文件的锁侧文件清扫间隔秒数。
_TOOL_OUTPUT_LOCK_SWEEP_INTERVAL_SECONDS = 86400.0
# 镜像runtime_db.repository._QUIESCENT_ATTEMPT_STATUSES；unknown不证明执行已结束。
_ENDED_ATTEMPT_STATUSES = frozenset({'done', 'failed', 'cancelled', 'recovered'})
_PARTS = ('blobs', 'tool_outputs')
# 运行事实只认收尾/失败写者落下的终态阶段；started/tool_loop/running及未知值一律保留。
_TERMINAL_FACT_PHASES = frozenset({'final', 'failed', 'cancelled', 'timeout', 'channel_error', 'abandoned', 'interrupted'})


# LLM: 不接受无时区或非ISO值作为到期事实；纯计算，不读文件。
# 函数用途: 解析明确时区的持久时间。
def _instant(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp requires timezone')
    return parsed.astimezone(timezone.utc)


# LLM: 分片键仅来自原索引的创建时间，坏时间不能扩大读取范围。
# 函数用途: 计算UTC日期退休账本的安全相对路径。
def retired_shard_parts(created_at: str) -> tuple[str, ...] | None:
    try:
        return ('retired', _instant(created_at).date().isoformat() + '.jsonl')
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


# LLM: 只在原包装目录的日期分片里按完整basename和SHA匹配；失效证据只影响错误语义，不授读取权。
# 函数用途: 判断缺失正文是否有对应的退休记录。
def retired_tool_output(root: Path, path: Path, record: Mapping) -> bool:
    shard = retired_shard_parts(str(record.get('created_at') or ''))
    if shard is None:
        return False
    try:
        rel = path.parent.relative_to(root).parts
        descriptor = open_readonly_file_beneath(root, (*rel, *shard))
        with os.fdopen(descriptor, 'rb') as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if (isinstance(row, dict) and row.get('name') == path.name
                        and row.get('sha256') == str(record.get('sha256') or '')):
                    return True
    except (OSError, ValueError):
        pass
    return False


# LLM: 只选现存真实DB，所有父级及WAL/SHM拒绝链接；只读连接不初始化schema，未知或失败不能变成终态。
# 函数用途: 批量读取候选attempt的权威状态和结束时间。
def _attempt_states(owner_home: Path, attempt_ids: set[str]) -> dict[str, tuple[str, float]] | None:
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..runtime_db.schema import runtime_db_path

    try:
        db = None
        for candidate in dict.fromkeys((runtime_db_path(owner_home), owner_home / 'data' / 'runtime.db')):
            try:
                require_plain_sqlite_files(candidate, beneath=owner_home)
            except FileNotFoundError:
                continue
            db = candidate
            break
        if db is None:
            return {}
        wal, shm = Path(str(db) + '-wal'), Path(str(db) + '-shm')
        if wal.is_symlink() or shm.is_symlink() or (wal.exists() and not shm.is_file()):
            raise ValueError('unsafe runtime sidecar')
        uri = sqlite_readonly_probe_uri(db)
        result = {}
        with closing(open_budgeted_sqlite(db, uri, uri=True, timeout=0.05)) as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            ids = sorted(attempt_ids)
            for offset in range(0, len(ids), 500):
                chunk = ids[offset:offset + 500]
                query = 'SELECT attempt_id, status, ended_at FROM agent_attempts WHERE attempt_id IN ('
                rows = conn.execute(query + ','.join('?' for _ in chunk) + ')', chunk)
                for identity, status, ended in rows:
                    ended = float(ended or 0)
                    if not math.isfinite(ended):
                        raise ValueError('invalid attempt end time')
                    result[str(identity)] = (str(status), ended)
        return result
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        return None


# LLM: 错误只公开Owner相对路径，限量且不含异常正文或输出载荷。
# 函数用途: 为回执追加一条有界错误。
def _error(errors, code, path=''):
    if len(errors) < 16:
        errors.append({'code': code, **({'path': path} if path else {})})


# LLM: 所有keep理由按次计数，未知状态不冒充已删。
# 函数用途: 累加一个跳过原因。
def _skip(skipped, reason):
    skipped[reason] = skipped.get(reason, 0) + 1


# LLM: 只在nofollow FD上读有限字节；stat用于身份和跳过，不能单独授删除权。
# 函数用途: 返回包装的有限JSON、原始字节量与FD身份。
def _wrapper(home, name, *, cutoff=None, max_bytes=None):
    descriptor = open_readonly_file_beneath(home, (*_PARTS, name))
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None, info, 0
        if cutoff is not None and info.st_mtime > cutoff:
            return None, info, 0
        if info.st_size > _TOOL_OUTPUT_WRAPPER_MAX_BYTES or (max_bytes is not None and info.st_size > max_bytes):
            return None, info, 0
        raw = read_at_most(handle, _TOOL_OUTPUT_WRAPPER_MAX_BYTES + 1)
    if len(raw) > _TOOL_OUTPUT_WRAPPER_MAX_BYTES:
        return None, info, len(raw)
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        value = None
    return value, info, len(raw)


# LLM: 包装格式仅限真实writer的两种布局；未知类型和时间均保留。
# 函数用途: 核对工具输出包装的必要身份和固定blob叶名。
def _valid_wrapper(value, name):
    if (not isinstance(value, dict) or value.get('kind') != 'tool_output'
            or not all(isinstance(value.get(key), str) for key in ('sha256', 'attempt_id', 'run_id', 'created_at'))
            or not value['sha256'] or retired_shard_parts(value['created_at']) is None):
        return False
    if value.get('artifact_format') == 'blob_v1':
        return value.get('content_blob') == name[:-5] + '.blob' and 'content' not in value
    return value.get('artifact_format') is None and isinstance(value.get('content'), str)


# LLM: 调用方持包装原锁；对同inode仍重读业务身份，原子替换或多链接不能越过扫描事实。
# 函数用途: 核对候选仍为本次扫描的同一份包装。
def _same_wrapper(home, candidate):
    value, info, _ = _wrapper(home, candidate['name'])
    if (not _valid_wrapper(value, candidate['name']) or info.st_nlink != 1
            or (info.st_dev, info.st_ino, info.st_size) != candidate['identity']):
        return False
    return all(value[key] == candidate['value'][key] for key in ('sha256', 'created_at', 'attempt_id', 'run_id'))


# LLM: 不嵌套artifact/shard锁；证据必须先刷盘；min_items只保证已核引用的首项跨过时间门。
# 函数用途: 分验证、写账、删除三阶段退休一批同Owner候选。
def _retire_batch(home, eligible, *, now, days, budget, min_items: int = 0):
    from ..common.nofollow_fs import append_text_beneath

    result = {'decided': set(), 'deleted_items': 0, 'freed_bytes': 0, 'skipped': {}, 'errors': []}
    verified = defaultdict(list)
    directory = tool_output_root(home)
    for index, candidate in enumerate(eligible):
        if index >= min_items and budget.remaining_ms() <= 0:
            break
        name = candidate['name']
        try:
            with locked_json_path(directory / name, blocking=False):
                if not _same_wrapper(home, candidate):
                    _skip(result['skipped'], 'identity_changed')
                    result['decided'].add(name)
                    continue
            verified[retired_shard_parts(candidate['value']['created_at'])].append(candidate)
        except BlockingIOError:
            _skip(result['skipped'], 'lock_busy')
        except FileNotFoundError:
            result['decided'].add(name)
        except (OSError, ValueError):
            _error(result['errors'], 'artifact_verify_failed', '/'.join((*_PARTS, name)))
    recorded = []
    for index, (shard, candidates) in enumerate(verified.items()):
        if index >= min_items and budget.remaining_ms() <= 0:
            break
        try:
            ensure_private_dir(directory / 'retired', canonical_root=home)
            shard_path = directory.joinpath(*shard)
            with locked_json_path(shard_path, blocking=False):
                text = ''.join(json.dumps({'version': 1, 'name': item['name'],
                    **{key: item['value'][key] for key in ('sha256', 'attempt_id', 'run_id', 'created_at')},
                    'retired_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
                    'reason': 'ended_attempt_ttl', 'days': days}, ensure_ascii=False) + '\n' for item in candidates)
                append_text_beneath(home, (*_PARTS, *shard), text)
            recorded.extend(candidates)
        except BlockingIOError:
            result['skipped']['lock_busy'] = result['skipped'].get('lock_busy', 0) + len(candidates)
        except (OSError, ValueError):
            _error(result['errors'], 'retired_shard_unwritable', '/'.join((*_PARTS, *shard)))
    for index, candidate in enumerate(recorded):
        if index >= min_items and budget.remaining_ms() <= 0:
            break
        name = candidate['name']
        try:
            with locked_json_path(directory / name, blocking=False):
                if not _same_wrapper(home, candidate):
                    _skip(result['skipped'], 'identity_changed')
                    result['decided'].add(name)
                    continue
                blob = candidate['value'].get('content_blob')
                if blob:
                    try:
                        descriptor = open_readonly_file_beneath(home, (*_PARTS, blob))
                    except FileNotFoundError:
                        descriptor = None
                    if descriptor is not None:
                        try:
                            info = os.fstat(descriptor)
                            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                                raise ValueError('unsafe blob')
                        finally:
                            os.close(descriptor)
                        _unlink_retired_file(home, (*_PARTS, blob), (info.st_dev, info.st_ino, info.st_size), result)
                _unlink_retired_file(home, (*_PARTS, name), candidate['identity'], result, wrapper_name=name)
        except BlockingIOError:
            _skip(result['skipped'], 'lock_busy')
        except FileNotFoundError:
            result['decided'].add(name)
        except (OSError, ValueError):
            _error(result['errors'], 'artifact_unlink_failed', '/'.join((*_PARTS, name)))
    return result


# LLM: 原领域锁内固定父目录FD，unlink成功即记物理释放；后续目录fsync失败只增加错误，不抹去删除事实。
# 函数用途: 删除同一单链接普通叶并准确计量，绝不按可变父路径重开删除目标。
def _unlink_retired_file(home, parts, identity, result, *, wrapper_name=None):
    from ..common.nofollow_fs import open_directory_beneath

    parent = open_directory_beneath(home, parts[:-1], require_dir_fd=True)
    try:
        try:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (info.st_dev, info.st_ino, info.st_size) != identity):
            raise ValueError('retired leaf identity changed')
        os.unlink(parts[-1], dir_fd=parent)
        result['freed_bytes'] += info.st_size
        if wrapper_name is not None:
            result['deleted_items'] += 1
            result['decided'].add(wrapper_name)
        os.fsync(parent)
    finally:
        os.close(parent)


# LLM: pin读取保留原错误对象供领域复核，最终只投影结构化有界错误。
# 函数用途: 将pin来源失败转为通道回执错误。
def _pin_error_rows(source, errors):
    for error in source:
        _error(errors, str(getattr(error, 'code', None) or getattr(error, 'error_code', None) or 'pins_unreadable'))


def _sweep_locks(request, cursor, budget, receipt, *, other_items):
    """以已验证的单叶退休器复核每个扫描到的孤儿锁。"""
    from ..common.nofollow_fs import open_directory_beneath
    from ..gateway_parts.io import _cleanup_orphan_lock_at
    from ..user_space.storage_lanes import lane_directory_entry

    def exhausted():
        return budget.exhausted(receipt["items"] + other_items, receipt["bytes"])

    if cursor.get("locks_due_at", 0) > request.now or exhausted():
        return
    owner = Path(request.home.owner_home_dir)
    position = cursor.get("locks_scan", {})
    cursor.pop("locks_after", None)
    try:
        descriptor = open_directory_beneath(owner, _PARTS, require_dir_fd=True)
    except FileNotFoundError:
        cursor.pop("locks_scan", None)
        return
    try:
        initial = os.fstat(descriptor)
        while not exhausted():
            name, resume, visited, complete = lane_directory_entry(owner, _PARTS, position)
            if resume and resume["directory_identity"] != [initial.st_dev, initial.st_ino]:
                raise OSError("tool output lock directory identity changed")
            if complete:
                cursor.pop("locks_scan", None)
                cursor["locks_due_at"] = request.now + _TOOL_OUTPUT_LOCK_SWEEP_INTERVAL_SECONDS
                break
            receipt["items"] += visited
            if name is not None and name.endswith(".json.lock"):
                try:
                    info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                            and info.st_mtime <= request.now - _TOOL_OUTPUT_LOCK_SWEEP_INTERVAL_SECONDS):
                        try:
                            os.stat(name[:-5], dir_fd=descriptor, follow_symlinks=False)
                        except FileNotFoundError:
                            request.run_write(lambda: _cleanup_orphan_lock_at(
                                descriptor, name, current=request.now,
                            ))
                except FileNotFoundError:
                    pass
            position = resume
            cursor["locks_scan"] = position
    finally:
        os.close(descriptor)


# LLM: 先持目录外的家族锁，再取单事实锁；删除后者时家族锁仍排斥全部事实写者。
# 函数用途: 在调用方写门内退休一个过期终态事实，返回实际释放字节。
def _retire_fact_dir(parent, name, cutoff, task_path: Path, pin_snapshot, pin_errors):
    from .runtime_fact_source import _runtime_fact_fence_path

    try:
        with (locked_json_path(_runtime_fact_fence_path(task_path.parent.parent), blocking=False),
              locked_json_path(task_path, blocking=False)):
            descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                try:
                    info = os.stat('task.json', dir_fd=descriptor, follow_symlinks=False)
                except FileNotFoundError:
                    # 结算后已打包进本户月段：按打包件的原 mtime 与终态同样到期退目录，段内副本不再导回。
                    payload = _packed_fact_payload(task_path, cutoff)
                    if payload is None:
                        return None
                else:
                    if (not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff
                            or info.st_size > _TOOL_OUTPUT_WRAPPER_MAX_BYTES):
                        return None
                    task_fd = os.open('task.json', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=descriptor)
                    with os.fdopen(task_fd, 'rb') as handle:
                        opened = os.fstat(handle.fileno())
                        if (not stat.S_ISREG(opened.st_mode)
                                or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
                                != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)):
                            return None
                        payload = json.loads(read_at_most(handle, _TOOL_OUTPUT_WRAPPER_MAX_BYTES))
                progress = payload.get('runtime_progress') if isinstance(payload, dict) else None
                phase = progress.get('phase') if isinstance(progress, dict) else None
                if (not isinstance(payload, dict) or payload.get('source') != 'runtime_fact_source'
                        or not isinstance(phase, str) or phase not in _TERMINAL_FACT_PHASES):
                    return None
                pins, _ = pin_snapshot.current(pin_errors, target=task_path)
                if (pins.protects(task_path.parent, pin_errors)
                        or pins.protects(task_path, pin_errors)):
                    return None
                files = []
                with os.scandir(descriptor) as entries:
                    for entry in entries:
                        if len(files) >= 8 or not entry.is_file(follow_symlinks=False):
                            return None
                        files.append((entry.name, entry.stat(follow_symlinks=False).st_size))
                for leaf, _ in files:
                    os.unlink(leaf, dir_fd=descriptor)
            finally:
                os.close(descriptor)
            os.rmdir(name, dir_fd=parent)
            return sum(size for _, size in files)
    except BlockingIOError:
        return None


# 函数用途: 读已打包事实的原字节；未打包、太新或过大返回 None（不退目录）；读不了或坏件上抛，
#   由逐事实循环记 runtime_fact_unreadable（忙仍由 _retire_fact_dir 留到下一片）。
def _packed_fact_payload(task_path: Path, cutoff: float):
    from ..user_space import read_packed_turn_file

    packed = read_packed_turn_file(task_path)
    if (packed is None or packed.mtime_ns > cutoff * 1_000_000_000
            or len(packed.data) > _TOOL_OUTPUT_WRAPPER_MAX_BYTES):
        return None
    return json.loads(packed.data)


def _retire_kept_fact_row(task_path: Path, cutoff_ns: int, pin_snapshot, pin_errors) -> int | None:
    from ..user_space import kept_files

    try:
        with locked_json_path(task_path, blocking=False):
            hit = kept_files.read_with_stat(task_path)
            if hit is None:
                return None
            raw, kstat = hit
            if kstat.st_mtime_ns > cutoff_ns or kstat.st_size > _TOOL_OUTPUT_WRAPPER_MAX_BYTES:
                return None
            payload = json.loads(raw)
            progress = payload.get('runtime_progress') if isinstance(payload, dict) else None
            phase = progress.get('phase') if isinstance(progress, dict) else None
            if (
                not isinstance(payload, dict)
                or payload.get('source') != 'runtime_fact_source'
                or not isinstance(phase, str)
                or phase not in _TERMINAL_FACT_PHASES
            ):
                return None
            pins, _ = pin_snapshot.current(pin_errors, target=task_path)
            if pins.protects(task_path.parent, pin_errors) or pins.protects(task_path, pin_errors):
                return None
            if not kept_files.remove(task_path, missing_ok=True):
                return None
            try:
                task_path.parent.rmdir()
            except OSError:  # absent: virtual fact directory does not exist on disk or still holds other files
                pass
            return kstat.st_size
    except BlockingIOError:  # keep: busy concurrent writer defers retirement to next maintenance slice
        return None


# LLM: 复用原有界locator保护近期事实；按名字锚点facts_after续扫（跳过段只比名字不计时），每片检查数与时间守
#   通道预算；获准片查找锚点后至少检查首个候选，避免前缀成本吃尽时间造成零进度，查找前缀仍非O(1)。
#   删除逐项进写门；一轮未走完回执未完成，走完按工具正文同周期休息到facts_due_at，锚点消失则下片从头。
# 函数用途: 分片回收Owner根下过期且未受保护的终态运行事实（数据库保管行与遗留目录）。
def _retire_runtime_facts(request, days, cursor=None):
    from ..common.nofollow_fs import _supports_dir_fd, open_directory_beneath
    from ..memory_store.reference_pins import ReferencePinScanPending, ReferencePinSnapshot
    from ..memory_store.retention_scan import current_retention_pins
    from ..run_intent import _MAX_FACT_FILES
    from ..run_intent_index import read_locator
    from ..user_space import kept_files
    from ..user_space.kept_file_families import FAMILIES
    from ..user_space.storage_lanes import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
        owner_conversation_roots,
    )

    cursor = cursor or {}
    report = {'items': 0, 'deleted': 0, 'freed_bytes': 0, 'errors': [], 'complete': True,
              'cursor': {key: cursor[key] for key in ('facts_after', 'facts_due_at') if key in cursor}}
    parts = ('memory_archive', 'runtime_facts')
    owner_home = Path(request.home.owner_home_dir)
    facts_dir = owner_home.joinpath(*parts)
    after = str(cursor.get('facts_after') or '')
    if cursor.get('facts_due_at', 0) > request.now or not _supports_dir_fd():
        return report
    try:
        kept_marked = kept_files.is_family_marked(owner_home, FAMILIES['user_runtime_fact_task'])
        has_kept_rows = False
        if kept_marked:
            with kept_files._borrow_read_connection(owner_home, 'user', writable_hint=False) as conn:
                has_kept_rows = (
                    conn.execute("SELECT 1 FROM kept_files WHERE family='user_runtime_fact_task' LIMIT 1").fetchone()
                    is not None
                )
    except (OSError, sqlite3.Error, ValueError):
        _error(report['errors'], 'runtime_db_unreadable')
        return report
    has_disk_dir = facts_dir.is_dir()
    if not has_kept_rows and not has_disk_dir:
        if after:
            report['cursor'] = {'facts_after': '', 'facts_due_at': request.now + _TOOL_OUTPUT_PASS_INTERVAL_SECONDS}
        return report
    kept_root = owner_home if has_kept_rows else None
    rows, locator_errors = read_locator(facts_dir, limit=_MAX_FACT_FILES)
    if any(error.get('error_code') == 'RUN_INTENT_LOCATOR_INVALID' for error in locator_errors):
        _error(report['errors'], 'runtime_facts_locator_invalid')
        return report
    protected = {row['directory'] for row in rows}
    cutoff = request.now - days * 86400
    cutoff_ns = int(cutoff * 1_000_000_000)
    if request.budget.remaining_ms() <= 0:
        report['complete'] = False
        return report
    budget = request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES,
                                   ms=STORAGE_LANE_SLICE_MS / 2)
    if budget.remaining_ms() <= 0:
        report.update(complete=False, cursor={'facts_after': after})
        return report
    pin_snapshot, pin_errors = None, []
    examined, removed, finished = [], set(), True

    if kept_root is not None and not after.startswith('disk:'):
        after_key = f'{after}/task.json' if after else ''
        if after_key:
            with kept_files._borrow_read_connection(kept_root, 'user', writable_hint=False) as conn:
                anchor_present = conn.execute(
                    "SELECT 1 FROM kept_files WHERE family='user_runtime_fact_task' AND key=? LIMIT 1",
                    (after_key,),
                ).fetchone()
            if anchor_present is None:
                report.update(complete=False, cursor={'facts_after': ''})
                return report
        scan_after_key = after_key
        while finished:
            page_limit = max(1, int(budget.max_items) - report['items'] + len(protected) + 1)
            with kept_files._borrow_read_connection(kept_root, 'user', writable_hint=False) as conn:
                db_rows = conn.execute(
                    f"SELECT key, mtime_ns, {FAMILIES['user_runtime_fact_task'].size_sql()} FROM kept_files "
                    "WHERE family='user_runtime_fact_task' AND key > ? ORDER BY key LIMIT ?",
                    (scan_after_key, page_limit),
                ).fetchall()
            if not db_rows:
                break
            for raw_key, mtime_ns, body_len in db_rows:
                scan_after_key = str(raw_key)
                dir_name = scan_after_key.partition('/')[0]
                if dir_name in protected or dir_name.startswith('.'):
                    continue
                if ((report['items'] > 0 and budget.remaining_ms() <= 0)
                        or report['items'] >= budget.max_items):
                    finished = False
                    break
                try:
                    report['items'] += 1
                    examined.append(dir_name)
                    if int(mtime_ns) > cutoff_ns or int(body_len) > _TOOL_OUTPUT_WRAPPER_MAX_BYTES:
                        continue
                    if pin_snapshot is None:
                        pin_snapshot = ReferencePinSnapshot(
                            request.home,
                            owner_conversation_roots(request.home),
                            datetime.fromtimestamp(request.now, timezone.utc),
                            current_retention_pins,
                        )
                    freed = request.run_write(
                        lambda name=dir_name: _retire_kept_fact_row(
                            facts_dir / name / 'task.json', cutoff_ns, pin_snapshot, pin_errors
                        )
                    )
                    if freed is not None:
                        removed.add(dir_name)
                        report['deleted'] += 1
                        report['freed_bytes'] += freed
                except ReferencePinScanPending:
                    examined.pop()
                    finished = False
                    report['deferred_reason'] = ReferencePinScanPending.code
                    break
                except (OSError, sqlite3.Error, ValueError):
                    _error(report['errors'], 'runtime_fact_unreadable', '/'.join((*parts, dir_name)))
            if len(db_rows) < page_limit:
                break
        if not finished:
            _pin_error_rows(pin_errors, report['errors'])
            anchor = next((name for name in reversed(examined) if name not in removed), after)
            report.update(complete=False, cursor={'facts_after': anchor})
            return report
        if not has_disk_dir:
            _pin_error_rows(pin_errors, report['errors'])
            report['cursor'] = {'facts_after': '', 'facts_due_at': request.now + _TOOL_OUTPUT_PASS_INTERVAL_SECONDS}
            return report
        disk_after = ''
    else:
        disk_after = after[5:] if after.startswith('disk:') else after

    if not has_disk_dir:
        report['cursor'] = {'facts_after': '', 'facts_due_at': request.now + _TOOL_OUTPUT_PASS_INTERVAL_SECONDS}
        return report

    report['cursor'] = {'facts_after': f'disk:{disk_after}'}
    disk_examined, disk_removed, seeking = [], set(), bool(disk_after)
    try:
        parent = open_directory_beneath(request.home.owner_home_dir, parts, require_dir_fd=True)
    except (OSError, ValueError):
        _error(report['errors'], 'runtime_facts_unreadable')
        report['complete'] = False
        return report
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if seeking:
                    seeking = entry.name != disk_after
                    continue
                if ((report['items'] > 0 and budget.remaining_ms() <= 0)
                        or report['items'] >= budget.max_items):
                    finished = False
                    break
                try:
                    if entry.name in protected or entry.name.startswith('.') or not entry.is_dir(follow_symlinks=False):
                        continue
                    report['items'] += 1
                    disk_examined.append(entry.name)
                    try:
                        info = os.stat(f'{entry.name}/task.json', dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:  # absent: the fact is already packed; the retire step judges it by the packed copy's mtime
                        info = None  # 已打包的事实由退休步骤按打包件的原 mtime 判定。
                    if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff):
                        continue
                    if info is None and _packed_fact_payload(facts_dir / entry.name / 'task.json', cutoff) is None:
                        continue
                    if pin_snapshot is None:
                        pin_snapshot = ReferencePinSnapshot(request.home, owner_conversation_roots(request.home),
                            datetime.fromtimestamp(request.now, timezone.utc), current_retention_pins)
                    freed = request.run_write(lambda name=entry.name: _retire_fact_dir(
                        parent, name, cutoff, facts_dir / name / 'task.json', pin_snapshot, pin_errors))
                    if freed is not None:
                        disk_removed.add(entry.name)
                        report['deleted'] += 1
                        report['freed_bytes'] += freed
                except ReferencePinScanPending:
                    # 本候选尚未获得引用证明，不能越过名称锚点或登记一小时休息；下一片沿原证明续扫。
                    disk_examined.pop()
                    finished = False
                    report['deferred_reason'] = ReferencePinScanPending.code
                    break
                except FileNotFoundError:  # absent: candidate fact vanished concurrently during directory scan
                    continue
                except (OSError, ValueError):
                    _error(report['errors'], 'runtime_fact_unreadable', '/'.join((*parts, entry.name)))
    finally:
        os.close(parent)
    _pin_error_rows(pin_errors, report['errors'])
    if seeking or not finished:
        raw_anchor = '' if seeking else next((name for name in reversed(disk_examined) if name not in disk_removed), disk_after)
        report.update(complete=False, cursor={'facts_after': f'disk:{raw_anchor}'})
    else:
        report['cursor'] = {'facts_after': '', 'facts_due_at': request.now + _TOOL_OUTPUT_PASS_INTERVAL_SECONDS}
    return report


# LLM: 无事实变更和错误时保持原四键回执；只合并真实删除计量和有界错误。
# 函数用途: 将事实退休结果附加到原工具输出通道回执。
def _with_runtime_facts(receipt, facts):
    receipt['items'] += facts['items']
    if facts['deleted']:
        receipt['deleted_items'] = receipt.get('deleted_items', 0) + facts['deleted']
        receipt['freed_bytes'] = receipt.get('freed_bytes', 0) + facts['freed_bytes']
    if facts['errors']:
        receipt['errors'] = [*receipt.get('errors', []), *facts['errors']][:16]
    if facts.get('deferred_reason'):
        receipt.setdefault('deferred_reason', facts['deferred_reason'])
    return receipt


# LLM: owner 策略里 audit_days 显式为 0（或负数）表示关闭该类别，封存段一律不退休；共享 override 只接受 1..上限，
#   因此先在本模块读原值区分“关闭”和“未配置/非法”（后者沿用 override 的默认回退），不改共享注册表。
# 函数用途: 返回封存段保留天数，0 表示不退休。
def _segment_audit_days(home, override, default):
    from ..common.json_io import read_json_object_report

    report = read_json_object_report(Path(home.owner_retention_json), context='tool_outputs.audit_days')
    value = report.payload.get('audit_days') if report.load_error is None else None
    if type(value) is int and value <= 0:
        return 0
    return override(home, 'audit_days', default)


# LLM: 正文一轮扫描完成后的休息期才推进主索引压缩/封存段退休，独占本片预算；压缩进行中回执未完成，调度器继续给片。
#   冷行判定与正文退休同一 tool_output_days 截止点；封存段按 owner retention 的 audit_days 退休。
# 函数用途: 推进 owner 主工具索引的有界压缩，并把计量与错误合并进通道回执。
def _with_index_segments(request, receipt, days):
    from ..memory_store.retention_models import MemoryRetentionPolicy
    from ..user_space.storage_lanes import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
        owner_retention_override,
    )
    from .tool_output_index_segments import maintain_tool_output_index

    audit_days = _segment_audit_days(request.home, owner_retention_override, MemoryRetentionPolicy.audit_days)
    budget = request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS)
    report = maintain_tool_output_index(request, days=days, audit_days=audit_days, budget=budget)
    receipt['items'] += report['items']
    receipt['bytes'] += report['bytes']
    if report['deleted_items']:
        receipt['deleted_items'] = receipt.get('deleted_items', 0) + report['deleted_items']
        receipt['freed_bytes'] = receipt.get('freed_bytes', 0) + report['freed_bytes']
    if report['errors']:
        receipt['errors'] = [*receipt.get('errors', []), *report['errors']][:16]
    if report.get('deferred_reason'):
        receipt.setdefault('deferred_reason', report['deferred_reason'])
    if report['pending']:
        receipt['complete'] = False
        receipt.setdefault('deferred_reason', 'tool_output_index_compaction')


# LLM: 主索引压缩进行中（即将换名）时不为旧主索引建页；其余休息片按通道预算预建偏移页，没建完就让通道继续调度。
#   建页未完成时把持久进度（叶名、源身份、覆盖水位）写进回执游标的 offset_pages：只在某个单元真的发布了覆盖时改变，
#   空转片不变（调度据此区分真实进展），全部完成即删除；新进程据它续扫。
# 函数用途: 推进工具索引偏移页预建，并把计量、错误与持久进度合并进通道回执。
def _with_offset_pages(request, receipt):
    from ..user_space.storage_lanes import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
    )
    from .artifact.offset_pages import maintain_tool_output_offset_pages

    if receipt.get('deferred_reason') in {
        'tool_output_index_compaction',
        'MEMORY_RETENTION_PIN_SCAN_PENDING',
        'segment_retirement_pending',
    }:
        return
    budget = request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS)
    if budget.remaining_ms() <= 0:
        return
    report = maintain_tool_output_offset_pages(request, budget)
    receipt['items'] += report['items']
    receipt['bytes'] += report['bytes']
    if report['errors']:
        receipt['errors'] = [*receipt.get('errors', []), *report['errors']][:16]
    if report['pending']:
        receipt['complete'] = False
        receipt.setdefault('deferred_reason', 'tool_output_offset_pages')
        if report['progress'] is not None:
            receipt['cursor']['offset_pages'] = report['progress']
    else:
        receipt['cursor'].pop('offset_pages', None)


# LLM: 调度器拥有游标和写门；pin每片只取一次，耗时后仍推进首项，未决名称不越过连续前缀。
# 函数用途: 在Owner规范根有界退休终态attempt的到期工具正文。
def maintain_owner_tool_outputs_lane(request) -> dict:
    from ..memory_store.reference_pins import ReferencePinScanPending
    from ..memory_store.retention_scan import current_retention_pins
    from ..user_space.storage_lanes import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
        lane_cycle_generation,
        lane_directory_entry,
        owner_conversation_roots,
        owner_retention_override,
        validate_lane_receipt,
    )

    cursor = dict(request.cursor)
    receipt = {'cursor': cursor, 'complete': True, 'items': 0, 'bytes': 0}
    if request.legal_hold:
        receipt['deferred_reason'] = 'legal_hold'
        return receipt
    days = owner_retention_override(request.home, 'tool_output_days', OWNER_TOOL_OUTPUT_RETENTION_DAYS)
    facts = _retire_runtime_facts(request, days, cursor)
    cursor.update(facts['cursor'])
    home = Path(request.home.owner_home_dir)
    budget = request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS)
    if 'cycle_generation' in cursor:
        receipt['cycle_generation'] = lane_cycle_generation(cursor)
    if "locks_scan" in cursor:
        try:
            _sweep_locks(request, cursor, budget, receipt, other_items=facts['items'])
        except (OSError, ValueError):
            receipt['errors'] = [{'code': 'orphan_locks_unreadable'}]
    if cursor.get('next_pass_at', 0) > request.now:
        receipt['complete'] = facts['complete']
        _with_index_segments(request, receipt, days)
        _with_offset_pages(request, receipt)
        return validate_lane_receipt(_with_runtime_facts(receipt, facts))
    errors, skipped, decided, due = receipt.pop('errors', []), {}, set(), []
    receipt.update(errors=errors, skipped=skipped, protected=0, deleted_items=0, freed_bytes=0, backlog=0)
    cutoff = request.now - days * 86400
    position = cursor.get("directory", {})
    cursor.pop("after", None)
    checkpoints = {}
    complete = False
    while not budget.exhausted(receipt["items"] + facts["items"], receipt["bytes"]):
        if due and (cursor.get("retry_name") or budget.remaining_ms() <= STORAGE_LANE_SLICE_MS / 2):
            break
        try:
            name, resume, visited, complete = lane_directory_entry(home, _PARTS, position)
        except (OSError, ValueError):
            _error(errors, 'tool_outputs_unreadable')
            receipt['complete'] = False
            cursor['directory'] = position
            break
        if complete:
            break
        receipt['items'] += visited
        previous, position = position, resume
        if name is None or name == ARTIFACT_OFFSET_APPEND_WITNESS_FILE or not name.endswith('.json'):
            continue
        checkpoints[name] = previous
        try:
            value, info, size = _wrapper(home, name, cutoff=cutoff, max_bytes=budget.max_bytes - receipt['bytes'])
            receipt['bytes'] += size
            reason = None
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                reason = 'not_regular'
            elif info.st_mtime > cutoff:
                reason = 'young'
            elif not _valid_wrapper(value, name):
                reason = 'unknown_schema'
            elif _instant(value['created_at']).timestamp() > cutoff:
                reason = 'not_due'
            if reason:
                _skip(skipped, reason)
                decided.add(name)
                continue
            due.append({'name': name, 'value': value, 'identity': (info.st_dev, info.st_ino, info.st_size)})
        except FileNotFoundError:
            decided.add(name)
            _skip(skipped, 'missing')
        except (OSError, ValueError):
            decided.add(name)
            _error(errors, 'tool_output_unreadable', '/'.join((*_PARTS, name)))
    eligible, pin_errors = [], []
    if due:
        states = _attempt_states(home, {item['value']['attempt_id'] for item in due if item['value']['attempt_id']})
        if states is None:
            _error(errors, 'runtime_db_unreadable')
        candidates = []
        for item in due:
            state = states.get(item['value']['attempt_id']) if states is not None else None
            reason = None
            if state is None:
                reason = 'run_state_unknown'
            elif state[0] == 'unknown':
                reason = 'attempt_unknown'
            elif state[0] not in _ENDED_ATTEMPT_STATUSES:
                reason = 'attempt_active'
            elif state[1] <= 0:
                reason = 'run_state_unknown'
            elif state[1] > cutoff:
                reason = 'not_due'
            if reason:
                _skip(skipped, reason)
                receipt['protected'] += 1
                decided.add(item['name'])
            else:
                candidates.append(item)
        if candidates:
            pins, pins_complete = current_retention_pins(request.home, owner_conversation_roots(request.home), pin_errors,
                                             now=datetime.fromtimestamp(request.now, timezone.utc))
            for item in candidates:
                path = tool_output_root(home) / item['name']
                blob = item['value'].get('content_blob')
                paths = (path, path.with_name(blob)) if blob else (path,)
                reason = None
                if not all(pins.complete_for(target, pin_errors) for target in paths):
                    reason = 'pin_scan_pending' if not pins_complete and not pin_errors else 'pins_incomplete'
                elif any(pins.protects(target, pin_errors) for target in paths):
                    reason = 'pinned'
                if reason:
                    _skip(skipped, reason)
                    receipt['protected'] += 1
                    if reason == 'pin_scan_pending':
                        receipt['deferred_reason'] = ReferencePinScanPending.code
                    else:
                        decided.add(item['name'])
                else:
                    eligible.append(item)
    _pin_error_rows(pin_errors, errors)
    if eligible:
        result = request.run_write(lambda: (
            _retire_batch(home, eligible, now=request.now, days=days, budget=budget, min_items=1)
            if pins.still_current() else
            {'decided': set(), 'deleted_items': 0, 'freed_bytes': 0, 'skipped': {'pin_scan_pending': len(eligible)}, 'errors': []}
        ))
        if 'pin_scan_pending' in result['skipped']:
            receipt['deferred_reason'] = ReferencePinScanPending.code
        decided.update(result['decided'])
        for key in ('deleted_items', 'freed_bytes'):
            receipt[key] = result[key]
        for reason, count in result['skipped'].items():
            skipped[reason] = skipped.get(reason, 0) + count
        errors.extend(result['errors'][:max(0, 16 - len(errors))])
    unresolved = next((checkpoint for name, checkpoint in checkpoints.items() if name not in decided), None)
    receipt['backlog'] = sum(item['name'] not in decided for item in due)
    cursor.pop('retry_name', None)
    pending = [item['name'] for item in due if item['name'] not in decided]
    if pending and budget.remaining_ms() <= 0:
        cursor['retry_name'] = min(pending)
        receipt.setdefault('deferred_reason', 'budget_exhausted')
    if due:
        receipt['oldest_due_age_seconds'] = max(0, request.now - min(_instant(item['value']['created_at']).timestamp() for item in due))
    complete = complete and unresolved is None
    if complete:
        generation = lane_cycle_generation(cursor, wrapped=True)
        cursor.pop('directory', None)
        cursor.update(cycle_generation=generation, next_pass_at=request.now + _TOOL_OUTPUT_PASS_INTERVAL_SECONDS)
        receipt['cycle_generation'] = generation
        if cursor.get('locks_due_at', 0) <= request.now:
            cursor.setdefault('locks_scan', {})
        try:
            _sweep_locks(request, cursor, budget, receipt, other_items=facts['items'])
        except (OSError, ValueError):
            _error(errors, 'orphan_locks_unreadable')
    else:
        cursor['directory'] = position if unresolved is None else unresolved
    cursor.update(facts['cursor'])
    receipt['items'] += facts['items']
    receipt['deleted_items'] += facts['deleted']
    receipt['freed_bytes'] += facts['freed_bytes']
    errors.extend(facts['errors'][:max(0, 16 - len(errors))])
    if facts.get('deferred_reason'):
        receipt.setdefault('deferred_reason', facts['deferred_reason'])
    receipt.update(cursor=cursor, complete=complete and facts['complete'])
    return validate_lane_receipt(receipt)
