"""沿原owner维护推进FTS投影升级；正文、重建job及发表仍由LocalStore持有。"""
from __future__ import annotations

import math
import os
import sqlite3
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Protocol

from ..common.host_path_safety import is_real_directory_within
from ..io.sqlite_scope import sqlite_connection_scope
from .candidate_paths import local_store_database_candidate_exists

# 与原owner维护轮询同一节流；不建立线程、队列或另一个重建checkpoint。
FTS_UPGRADE_INTERVAL_SECONDS = 60
# 整轮冷发现都无事可做后的下次冷发现间隔；新需升级的库由热提示即时带回，此轮只作有界兜底。
FTS_UPGRADE_IDLE_DISCOVERY_SECONDS = 6 * 3600
# 一次冷发现机会最多核8项；共同借首片25ms，不扩张热提示或待办份额。
FTS_UPGRADE_DISCOVERY_MAX_PAGES_COUNT = 8
# 单owner一次追赶最多调用的有界片数；仍同时受单owner时间和整拍预算约束。
FTS_UPGRADE_CATCHUP_MAX_STEPS_COUNT = 1024
# 单owner一次追赶的合作式毫秒预算；每片释放连接和业务锁后再续。
FTS_UPGRADE_CATCHUP_MAX_MS = 2000
# 原维护整拍跨owner共享的最大有界片数，防止各owner重复获得整拍额度。
FTS_UPGRADE_TICK_MAX_STEPS_COUNT = 4096


class DirectoryPage(Protocol):
    def __call__(
        self, root: Path, parts: tuple[str, ...], cursor: dict, limit: int, /, *, require_dir_fd: bool,
    ) -> tuple[list[str], dict, bool]: ...


@dataclass
class FtsUpgradeTickBudget:
    deadline: float
    remaining_steps: int
    parent: FtsUpgradeTickBudget | None = None
    pid: int = field(default_factory=os.getpid)
    closed: bool = False
    lock: Lock = field(default_factory=Lock)

    def reserve(self) -> bool:
        if self.pid != os.getpid():
            return False
        with self.lock:
            if (self.closed or self.pid != os.getpid() or self.remaining_steps <= 0
                    or time.monotonic() >= self.deadline):
                return False
            if self.parent is not None and not self.parent.reserve():
                return False
            self.remaining_steps -= 1
            return True

    def exhausted(self) -> bool:
        if self.pid != os.getpid():
            return True
        with self.lock:
            unavailable = (self.closed or self.pid != os.getpid() or self.remaining_steps <= 0
                           or time.monotonic() >= self.deadline)
        return unavailable or (self.parent is not None and self.parent.exhausted())


_TICK_BUDGET = ContextVar('fts_upgrade_tick_budget', default=None)


def current_tick_budget():
    budget = _TICK_BUDGET.get()
    # fork后的新执行域沿自己的原维护入口计预算，不使用父进程锁或计数。
    return budget if budget is None or budget.pid == os.getpid() else None


@contextmanager
def fts_upgrade_tick_scope(*, deadline: float, max_steps: int = FTS_UPGRADE_TICK_MAX_STEPS_COUNT):
    if not math.isfinite(deadline) or type(max_steps) is not int or max_steps <= 0:
        raise ValueError('invalid FTS tick budget')
    parent = current_tick_budget()
    if parent is not None:
        deadline = min(deadline, parent.deadline)
    budget = FtsUpgradeTickBudget(deadline, max_steps, parent)
    token = _TICK_BUDGET.set(budget)
    try:
        yield budget
    finally:
        if budget.pid == os.getpid():
            with budget.lock:
                budget.closed = True
        else:
            budget.closed = True
        _TICK_BUDGET.reset(token)


_FIXED = ('data/local_store.sqlite3', 'data/local_store/local.db', 'local_store/local.db')
_WORKSPACES = ('workspace', 'runtime', 'workspaces')


# 热提示只保留有限owner；淘汰不丢责任，冷目录发现和库内job仍是恢复来源。
_FTS_HINT_OWNER_MAX_COUNT = 64
# 同owner热路径的提示数量上限；不持有Store、连接、正文或授权callback。
_FTS_HINT_STORE_MAX_COUNT = 8
# 拒绝把异常长配置路径变成常驻提示；不影响原Store路径合同。
_FTS_HINT_PATH_MAX_CHARS = 4096
_HOT_HINTS = (os.getpid(), Lock(), OrderedDict())
# 提示冷却（owner → 墙钟时刻，同上限、同一把锁）：无事可做的提示唤醒后，持续写入的owner至多每个常规间隔被提示唤醒一次。
_HINT_COOLDOWN = OrderedDict()
# 提示代次：进程起点、fork与超上限淘汰都换新值。空闲退避记下当时代次，代次变了说明此后可能丢过提示，补一轮冷发现。
#   提示只来自待升级库（未对齐库的写/删、构造时核实未对齐、VACUUM转换），已对齐库的写不提示，故淘汰罕见。
_HINTS_TOKEN = f'{os.getpid()}-{time.time_ns()}'


def _new_hints_token():
    global _HINTS_TOKEN
    _HINTS_TOKEN = f'{os.getpid()}-{time.time_ns()}'


def _hot_hint_state():
    global _HOT_HINTS, _HINT_COOLDOWN
    state = _HOT_HINTS
    if state[0] != os.getpid():
        # fork只继承字符串建议，不借父进程锁或把旧建议当当前活跃来源。
        state = (os.getpid(), Lock(), OrderedDict())
        _HOT_HINTS = state
        _HINT_COOLDOWN = OrderedDict()
        _new_hints_token()
    return state


def note_active_store(db_path):
    """纯进程提示；仅原规范路径，不检查文件、不打开SQLite、不授权维护。"""
    from .maintenance import _FTS_BATCH_LIMITS

    if _FTS_BATCH_LIMITS.get() is not None:
        return
    raw = os.fspath(db_path)
    if not isinstance(raw, str) or len(raw) > _FTS_HINT_PATH_MAX_CHARS:
        return
    # 与维护侧同一规范键（真实路径），不因 /tmp 一类别名错过owner。
    path = Path(os.path.realpath(raw))
    if len(str(path)) > _FTS_HINT_PATH_MAX_CHARS or '\x00' in raw:
        return
    relative = None
    if (len(path.parts) > 6 and path.parts[-6:-3] == _WORKSPACES
            and path.parts[-2:] == ('local_store', 'local.db')):
        home = path.parents[5]
        relative = path.relative_to(home).as_posix()
    else:
        for fixed in _FIXED:
            parts = Path(fixed).parts
            if path.parts[-len(parts):] == parts and len(path.parts) > len(parts):
                relative, home = fixed, path.parents[len(parts) - 1]
                break
    if relative is None:
        return
    _, lock, owners = _hot_hint_state()
    with lock:
        stores = owners.get(str(home))
        if stores is None:
            stores = OrderedDict()
            owners[str(home)] = stores
        stores[relative] = None
        stores.move_to_end(relative)
        owners.move_to_end(str(home))
        while len(stores) > _FTS_HINT_STORE_MAX_COUNT:
            stores.popitem(last=False)
            _new_hints_token()
        while len(owners) > _FTS_HINT_OWNER_MAX_COUNT:
            owners.popitem(last=False)
            _new_hints_token()


def _cooled(key, now) -> bool:
    return 0 <= _HINT_COOLDOWN.get(key, -1.0) - now <= FTS_UPGRADE_INTERVAL_SECONDS


def active_hint_homes(now: float) -> tuple[str, ...]:
    """当前有待升级提示且不在冷却内的owner根（至多64个），供维护拍直接登记，不扫owner。"""
    _, lock, owners = _hot_hint_state()
    with lock:
        return tuple(key for key in owners if not _cooled(key, now))


def _has_active_store(home, now) -> bool:
    _, lock, owners = _hot_hint_state()
    key = os.path.realpath(os.fspath(home))
    with lock:
        return bool(owners.get(key)) and not _cooled(key, now)


def _cool_hints(home, until):
    _, lock, _ = _hot_hint_state()
    key = os.path.realpath(os.fspath(home))
    with lock:
        _HINT_COOLDOWN[key] = until
        _HINT_COOLDOWN.move_to_end(key)
        while len(_HINT_COOLDOWN) > _FTS_HINT_OWNER_MAX_COUNT:
            _HINT_COOLDOWN.popitem(last=False)


def _take_active_store(home, pending):
    _, lock, owners = _hot_hint_state()
    key = os.path.realpath(os.fspath(home))
    with lock:
        stores = owners.get(key)
        if stores is None:
            return None
        taken = None
        while stores and taken is None:
            relative, _ = stores.popitem(last=True)
            if relative not in pending:
                taken = relative
        if not stores:
            owners.pop(key, None)
    return taken


def next_upgrade_at(home: Path, previous: dict, now: float) -> float | None:
    """只做固定数量路径事实检查，不打开数据库或枚举workspace。"""
    if not any(local_store_database_candidate_exists(home, home / name) for name in _FIXED):
        if not is_real_directory_within(home, home.joinpath(*_WORKSPACES)):
            return None
    saved = previous.get('local_store_fts_upgrade', {})
    if not isinstance(saved, dict):
        raise ValueError('invalid FTS maintenance state')
    due = saved.get('next_at', 0)
    if type(due) not in (int, float) or not math.isfinite(due) or due < 0:
        raise ValueError('invalid FTS maintenance deadline')
    due = max(float(due), 0.0)
    if due <= now + FTS_UPGRADE_INTERVAL_SECONDS:
        return due
    # 只提前空闲冷发现退避，原60秒节流照旧：墙钟回拨后远超退避上限的期限、退避后提示代次已换（进程重启、fork、
    #   超上限淘汰，可能丢过提示）、或本进程刚打开/写入的待升级库，都补一轮；提示仍只在原维护片内取用。
    _hot_hint_state()
    cursor = saved.get('cursor', {})
    if (due > now + FTS_UPGRADE_IDLE_DISCOVERY_SECONDS + FTS_UPGRADE_INTERVAL_SECONDS
            or not isinstance(cursor, dict) or cursor.get('hints_token') != _HINTS_TOKEN
            or _has_active_store(home, now)):
        return now
    return due


def _candidate(home, cursor, *, directory_page: DirectoryPage, selected_only=False,
               inspect_candidate=local_store_database_candidate_exists):
    """最多核三个固定库和一个目录项；游标仅负责发现，job仍在原库内。"""
    cursor.pop('_discovery_complete', None)
    selected = cursor.pop('selected', None)
    if selected is not None:
        if not isinstance(selected, str):
            raise ValueError('invalid FTS maintenance selection')
        parts = Path(selected).parts
        if selected not in _FIXED and not (
                len(parts) == 6 and parts[:3] == _WORKSPACES
                and parts[4:] == ('local_store', 'local.db') and parts[3] not in ('', '.', '..')
                and not any(char in parts[3] for char in ('/', '\\', '\x00'))):
            raise ValueError('invalid FTS maintenance selection')
        path = home / selected
        if inspect_candidate(home, path):
            return path
        cursor.pop('selected', None)
    if selected_only:
        return None
    position = cursor.get('fixed', 0)
    if type(position) is not int or not 0 <= position <= len(_FIXED):
        raise ValueError('invalid FTS maintenance position')
    for index in range(position, len(_FIXED)):
        cursor['fixed'] = index + 1
        path = home / _FIXED[index]
        if inspect_candidate(home, path):
            cursor['selected'] = _FIXED[index]
            return path
    names, state, complete = directory_page(home, _WORKSPACES, cursor.get('directory', {}), 1,
                                             require_dir_fd=False)
    cursor['directory'] = state
    if complete:
        cursor.pop('directory', None)
        cursor['fixed'] = 0
        cursor['_discovery_complete'] = True
    for name in names:
        path = home.joinpath(*_WORKSPACES, name, 'local_store', 'local.db')
        if inspect_candidate(home, path):
            cursor['selected'] = path.relative_to(home).as_posix()
            return path
    return None


def next_owner_local_store_database(home: Path, cursor: dict, *, directory_page: DirectoryPage,
                                    inspect_candidate=local_store_database_candidate_exists) -> tuple[Path | None, bool]:
    """给其他维护车道复用原有目录页和规范库候选，游标各自携带。"""
    cursor.pop('selected', None)
    path = _candidate(home, cursor, directory_page=directory_page, inspect_candidate=inspect_candidate)
    return path, bool(cursor.get('_discovery_complete'))


# 这些结果表示本片没有需要升级或退役的库；预算到期的候选已留在pending，由pending阻止退避。
_FTS_NOTHING_FOUND_STATUSES = frozenset({'discovery', 'current', 'unavailable', 'budget_exhausted'})


def _retain_pending_store(cursor, relative):
    # 热提示/发现游标已经交出这个候选；预算到期也须把原责任交给同一个有界续点。
    pending = cursor['pending']
    if relative not in pending and len(pending) < 8:
        pending.append(relative)


@sqlite_connection_scope(enabled=False)
def _advance_upgrade_slice(
    home, previous, now, *, directory_page: DirectoryPage, deadline=None, resume_only=False, cold_only=False,
):
    """一拍一个原job；独立短连接不借用或改动业务缓存连接的等待策略。"""
    from ..contracts.storage_lane_budget import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
    )
    from . import LocalStore
    from .maintenance import (
        _FTS_BATCH_LIMITS,
        _FTS_SYNC_SINGLE_MAX_BYTES,
        _fts_job,
        _FtsByteBudget,
        _FtsRebuildDeferred,
        _local_events_alignment_needed,
    )

    deadline = min(time.monotonic() + STORAGE_LANE_SLICE_MS / 1000,
                   deadline if deadline is not None else float("inf"))
    if cold_only and time.monotonic() >= deadline:
        return None
    due = next_upgrade_at(home, previous, now)
    if due is None or (not resume_only and not cold_only and now < due):
        return None
    saved = previous.get('local_store_fts_upgrade', {})
    cursor = deepcopy(saved.get('cursor', {}))
    if not isinstance(cursor, dict):
        raise ValueError('invalid FTS maintenance cursor')
    pending = cursor.get('pending', [])
    if (not isinstance(pending, list) or len(pending) > 8
            or any(not isinstance(path, str) for path in pending)
            or len(set(pending)) != len(pending)):
        raise ValueError('invalid FTS maintenance pending cursor')
    pending = list(pending)
    discover = cursor.get('discover_next', True)
    if type(discover) is not bool:
        raise ValueError('invalid FTS maintenance discovery turn')
    hot_next = cursor.get('hot_next', True)
    if type(hot_next) is not bool:
        raise ValueError('invalid FTS hot discovery turn')
    cursor.pop('selected', None)
    if resume_only and not pending:
        return None
    before_discovery = (cursor.get('fixed', 0), cursor.get('directory', {}))
    selection = 'pending'
    if pending and (resume_only or not discover):
        path = _candidate(home, {'selected': pending.pop(0)}, directory_page=directory_page)
        cursor['discover_next'] = True
    else:
        try:
            hinted = _take_active_store(home, pending) if not cold_only and hot_next and len(pending) < 8 else None
        except Exception:  # noqa: BLE001 可丢提示失败只回到原冷发现，不吞扫描或原提交异常。
            hinted = None
        if hinted is not None:
            selection = 'hot'
            path = _candidate(home, {'selected': hinted}, directory_page=directory_page, selected_only=True)
            cursor['hot_next'] = False
        else:
            selection = 'cold'
            path = _candidate(home, cursor, directory_page=directory_page)
            cursor['hot_next'] = True
        cursor['discover_next'] = False
    cursor['pending'] = pending
    discovery_complete = cursor.pop('_discovery_complete', False)
    discovery_advanced = before_discovery != (cursor.get('fixed', 0), cursor.get('directory', {}))
    report = {'cursor': cursor, 'selection': selection,
              'discovery_complete': discovery_complete, 'discovery_advanced': discovery_advanced,
              'next_at': now + FTS_UPGRADE_INTERVAL_SECONDS,
              'scope': 'selected_store' if path is not None else 'discovery_page',
              'status': 'discovery', 'complete': False, 'progressed': False}
    if path is None:
        return report
    relative = path.relative_to(home).as_posix()
    report['store'] = relative
    pending[:] = [entry for entry in pending if entry != relative]
    if selection == 'cold' and time.monotonic() >= deadline:
        # 目录/路径单次I/O可以超时，但已到期后不能再开SQLite；续点只保候选，不推断job事实。
        _retain_pending_store(cursor, relative)
        return {**report, 'status': 'budget_exhausted'}
    try:
        # 只读预检不构造Store、不做schema迁移；已对齐且没有退休责任的库直接移向下一项。
        from ..io.sqlite_scope import connect_projection_sqlite, scoped_connection
        from .schema import _LOCAL_CONNECTION_TIMEOUT, _retire_local_connection

        def read_connection():
            conn = connect_projection_sqlite(path, read_only=True, timeout=0)
            try:
                conn.row_factory = sqlite3.Row
                return conn
            except BaseException as exc:
                _retire_local_connection(conn, exc)
                raise
        with scoped_connection(path, True, read_connection, admission_wait_seconds=0.0) as conn:
            needed = _local_events_alignment_needed(conn)
            job = _fts_job(conn)
            retired = conn.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_fts_retired'").fetchone() is not None
            if job is not None and job['phase'] == 'complete':
                # 旧FTS表已DROP仍可能有manifest/delta/map；只查责任存在性，不能误签整代清完。
                retired = retired or any(conn.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() is not None
                    for table in ('maintenance_fts_docs', 'maintenance_fts_delta', 'maintenance_fts_retired_map'))
        if not needed and not retired:
            cursor.pop('selected', None)
            return {**report, 'status': 'current', 'complete': True}
        if time.monotonic() >= deadline:
            _retain_pending_store(cursor, relative)
            return {**report, 'status': 'budget_exhausted'}
        timeout_token = _LOCAL_CONNECTION_TIMEOUT.set(0.0)
        try:
            # 即使schema恢复pending，构造也不能偷偷同步完成重建。
            token = _FTS_BATCH_LIMITS.set((STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_BYTES, deadline))
            try:
                store = LocalStore(path)
            finally:
                _FTS_BATCH_LIMITS.reset(token)
            if not store.fts_available:
                cursor.pop('selected', None)
                return {**report, 'status': 'unavailable'}
            try:
                remaining_ms = max(0, (deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    _retain_pending_store(cursor, relative)
                    return {**report, 'status': 'budget_exhausted'}
                if needed:
                    result = store.rebuild_fts_step(max_rows=STORAGE_LANE_SLICE_ENTRIES,
                        max_bytes=STORAGE_LANE_SLICE_BYTES, max_ms=remaining_ms,
                        start_new=job is None or job['phase'] == 'complete')
                    report.update(status=result['status'], copied=result['copied'], progressed=result['progressed'])
                else:
                    result = store.cleanup_fts_retired_step(max_rows=STORAGE_LANE_SLICE_ENTRIES,
                        max_bytes=STORAGE_LANE_SLICE_BYTES, max_ms=remaining_ms)
                    report.update(status='retiring' if result['pending'] else 'current', complete=not result['pending'],
                                  progressed=bool(result['removed']) or not result['pending'])
                    if report['complete']:
                        cursor.pop('selected', None)
            except _FtsByteBudget as exc:
                remaining_ms = max(0, (deadline - time.monotonic()) * 1000)
                if exc.required_bytes <= _FTS_SYNC_SINGLE_MAX_BYTES and remaining_ms > 0:
                    # 复用同步驱动原单文档准入，但不重置整拍deadline、不循环整库。
                    if needed:
                        result = store.rebuild_fts_step(max_rows=1, max_bytes=exc.required_bytes,
                            max_ms=remaining_ms, start_new=False)
                        report.update(status=result['status'], copied=result['copied'], progressed=result['progressed'],
                                      single_document_bytes=exc.required_bytes)
                    else:
                        result = store.cleanup_fts_retired_step(max_rows=1, max_bytes=exc.required_bytes,
                            max_ms=remaining_ms)
                        report.update(status='retiring' if result['pending'] else 'current',
                                      complete=not result['pending'], progressed=bool(result['removed']) or not result['pending'],
                                      single_document_bytes=exc.required_bytes)
                elif exc.required_bytes <= _FTS_SYNC_SINGLE_MAX_BYTES:
                    report.update(status='budget_exhausted', required_bytes=exc.required_bytes)
                else:
                    report.update(status='unsupported_document', required_bytes=exc.required_bytes,
                                  limit_bytes=_FTS_SYNC_SINGLE_MAX_BYTES)
            except _FtsRebuildDeferred as exc:
                report.update(status='deferred', reason=str(exc))
            if report['status'] in {'partial', 'complete', 'retiring', 'budget_exhausted'}:
                _retain_pending_store(cursor, relative)
            cursor.pop('selected', None)
            return report
        finally:
            _LOCAL_CONNECTION_TIMEOUT.reset(timeout_token)
    except (sqlite3.Error, OSError) as exc:
        cursor.pop('selected', None)
        return {**report, 'status': 'unknown', 'error_type': type(exc).__name__}


@sqlite_connection_scope(enabled=False)
def advance_upgrade(home, previous, now, *, directory_page: DirectoryPage):
    """原调度一拍内有限追赶；只续已核owner路径，每个SQLite/业务锁在单片末释放。"""
    due = next_upgrade_at(home, previous, now)
    if due is None or now < due:
        return None
    budget = current_tick_budget()
    deadline = min(time.monotonic() + FTS_UPGRADE_CATCHUP_MAX_MS / 1000,
                   budget.deadline if budget is not None else float('inf'))
    from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_MS

    discovery_deadline = min(deadline, time.monotonic() + STORAGE_LANE_SLICE_MS / 1000)
    cold_followup, cold_pages = False, 0
    working, report, attempts, progressed, single_bytes = previous, None, 0, False, 0
    found, cycle_complete = False, False
    for step in range(FTS_UPGRADE_CATCHUP_MAX_STEPS_COUNT):
        if time.monotonic() >= deadline or (budget is not None and not budget.reserve()):
            break
        attempts += 1
        result = _advance_upgrade_slice(home, working, now, directory_page=directory_page,
                                        deadline=discovery_deadline if step == 0 or cold_followup else deadline,
                                        resume_only=step > 0 and not cold_followup, cold_only=cold_followup)
        if result is None:
            break
        report = result
        found = found or result['status'] not in _FTS_NOTHING_FOUND_STATUSES
        cycle_complete = cycle_complete or bool(result.get('discovery_complete'))
        progressed = progressed or result['progressed']
        single_bytes = max(single_bytes, result.get('single_document_bytes', 0))
        working = {**previous, 'local_store_fts_upgrade': result}
        pending = result['cursor'].get('pending', [])
        cold_pages += int(result.get('selection') == 'cold')
        if not pending:
            if (result.get('selection') == 'cold' and result['status'] in {'current', 'discovery'}
                    and result.get('discovery_advanced') and not result.get('discovery_complete')
                    and cold_pages < FTS_UPGRADE_DISCOVERY_MAX_PAGES_COUNT
                    and time.monotonic() < discovery_deadline):
                cold_followup = True
                continue
            break
        cold_followup = False
        if result['progressed'] or (result['status'] == 'current' and result['complete']):
            continue
        # 初次有界发现没选中库时，仍给既有pending一次机会；之后零进展立即让出。
        if step == 0 and result['status'] == 'discovery':
            continue
        break
    if report is None:
        # 不刷新未获资源owner的到期时刻：保留原优先续作顺序，hint由controller统一节流。
        return None
    cursor = report['cursor']
    cursor['discover_next'] = True
    saved = previous.get('local_store_fts_upgrade', {})
    # 整轮冷发现（可跨多拍）都没有可做的库时，下次冷发现退避；有事的一轮后照原间隔再核一轮。
    cycle_found = cursor.pop('cycle_found', None)
    if cycle_found is None:
        # 旧版续点不记本轮结果：轮中途接手时保守视作本轮已有事，再核一整轮。
        start = saved.get('cursor', {})
        cycle_found = isinstance(start, dict) and bool(start.get('fixed') or start.get('directory'))
    if type(cycle_found) is not bool:
        raise ValueError('invalid FTS discovery cycle state')
    found = found or cycle_found
    idle = not found and not cursor.get('pending')
    if cycle_complete:
        if idle:
            report['next_at'] = now + FTS_UPGRADE_IDLE_DISCOVERY_SECONDS
            cursor['hints_token'] = _HINTS_TOKEN
    else:
        cursor['cycle_found'] = found
    # 入口next_upgrade_at已校验原到期时刻；这里取未被提前的原值。
    saved_due = saved.get('next_at', 0)
    if idle and not cycle_complete and not cold_pages and saved_due > now + FTS_UPGRADE_INTERVAL_SECONDS:
        # 热提示提前唤醒却无事可做：续点与退避原样保留，状态不变即不重写，也不把空闲owner拉回每分钟一轮；
        #   提示冷却一个常规间隔，持续写入时也守原60秒节流。
        report['cursor'] = deepcopy(saved.get('cursor', {}))
        report['next_at'] = saved_due
        _cool_hints(home, now + FTS_UPGRADE_INTERVAL_SECONDS)
    report['catchup'] = {'steps': attempts, 'progressed': progressed,
                         'single_document_max_bytes': single_bytes, 'cold_pages': cold_pages}
    return report
