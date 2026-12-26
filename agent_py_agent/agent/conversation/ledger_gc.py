"""沿原锁处理一片旧账；持久续点由owner维护lane保存，本模块不保存第二份状态。"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
import time
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

from ..common.nofollow_fs import _supports_dir_fd, open_directory_beneath
from ..gateway_parts.io import (
    _ORPHAN_LOCK_MIN_AGE_SECONDS,
    _cleanup_orphan_lock_at,
    _lock_data_exists_at,
    cleanup_orphan_lock_files,
    locked_file_transition,
    try_existing_file_transition_at,
)
from ..local_storage.cold_segment_engine import file_stamp, unlink_verified_leaf
from ..user_space import kept_files
from ..user_space.directory_paging import directory_page
from . import task_history
from .message_scan import locked_transcript_path
from .run_claim import detached_task_claim_scope_id
from .store_claims import _FINISH_STATUSES, _read_claim_report, _stale_finished_claim, float_value
from .store_io import safe_file_stem
from .store_progress import _read_progress_policy_report
from .store_threads import ThreadStore, _binding_key
from .store_wake_quarantine_archive import (
    WAKE_QUARANTINE_ARCHIVE_AFTER_SECONDS,
    _archive_loose,
    _archive_record,
)
from .transcript_position_index import (
    dedupe_uses_runtime_db,
    quiesce_transcript_derived,
    transcript_derived_paths,
)

_LINK_COUNTERS = ('quarantined_task_links', 'pruned_task_ids', 'rebuilt_task_links',
                  'retired_active_task_ids', 'unresolved_task_links')
COUNTERS = ('archived_policies', 'archived_claims', 'archived_wake_quarantine',
            'cleaned_orphan_locks', 'settled_thread_files', *_LINK_COUNTERS)
_PHASES = ('policies', 'claims', 'quarantine', 'unreadable', 'loose_ledger', 'locks', 'threads')
# 对话结束（claim 终态）且线程静止后再等这么久才退役活动件：盖过 bot 会话 30 分钟前台窗口与普通续聊间隔。
THREAD_SETTLE_GRACE_SECONDS = 3600


class _LockWindow:
    def __init__(self, path, *, invalid_pattern="invalid_gc_lock_window"):
        self.path = path
        self.invalid_pattern = invalid_pattern

    def is_dir(self):
        return self.path.parent.is_dir()

    def glob(self, pattern):
        if pattern != '*.lock':
            raise ValueError(self.invalid_pattern)
        return (self.path,)


def _regular(path):
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _move_policy(store, path, current, retention, write):
    policy, error = _read_progress_policy_report(path)
    if error is not None:
        raise ValueError('gc_policy_unreadable')
    if policy is None or policy.enabled or current - max(policy.last_report_at, policy.next_due_at) <= retention:
        return 0
    def apply():
        with locked_file_transition(path, blocking=False):
            policy, error = _read_progress_policy_report(path)
            if error is not None:
                raise ValueError('gc_policy_unreadable')
            if policy is None or policy.enabled or current - max(policy.last_report_at, policy.next_due_at) <= retention:
                return 0
            target = store.storage.root / '.ledger_archive' / 'policies'
            target.mkdir(parents=True, exist_ok=True)
            path.rename(target / path.name)
        return 1
    return write(apply)


# 已结算对话的活动件退役：结束的 claim、只在写入时才用的锁和可重建的转录派生库；线程、消息、用量和
# 人格快照正文原位保留。只借用现存的同名锁（从不为缺失的名字建锁），全部借到后才按持锁时的身份逐个
# 核对脱链；claim 最后、在原 claim 锁内复核后删除，任一步忙或变化都保留 claim 供下一片重来。
# 旧版本（1208）读到的缺失 claim、缺失锁与缺失派生库，正是它们自己归档/建锁/重建后的状态。
class _Busy(Exception):
    """有人持锁或文件在核对后变化；保留 claim，下一片重来。"""


def _stamp_at(directory, name):
    try:
        return file_stamp(os.stat(name, dir_fd=directory, follow_symlinks=False))
    # absent: 名字在列目录之后已被删掉：没有文件戳可比
    except FileNotFoundError:
        return None


def _quiet(store, thread, current):
    """线程自身、观察、引导和唤醒都没有待处理工作。读错一律当作未结算。"""
    if (thread.updated_at > current - THREAD_SETTLE_GRACE_SECONDS or thread.active_task_ids
            or thread.pending_host_notices):
        return False
    thread_id = thread.thread_id
    try:
        events, errors = store.observations.unhandled_requiring_main_report(thread_id, limit=1)
        if events or errors:
            return False
        pending, errors = store.guidance.pending_report("thread", thread_id, limit=1)
        if pending or errors:
            return False
        wakes, errors = store.wakes.pending_report(limit=1, thread_id=thread_id)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):  # keep: query failure treats thread as having pending work and skips retirement
        return False
    return not wakes and not errors


def settled_claim(store, path, current):
    """返回可结算的 (claim, thread)；不是本线程主 claim、未终态、宽限内或仍有工作时返回 None。"""
    claim, error = _read_claim_report(path)
    thread_id = claim.get("thread_id") if error is None else None
    if (not isinstance(thread_id, str) or not thread_id or claim.get("status") not in _FINISH_STATUSES
            or claim.get("claim_scope_id", thread_id) != thread_id
            or store.storage.background_claim_path(thread_id) != path
            or not 0 < float_value(claim.get("finished_at")) <= current - THREAD_SETTLE_GRACE_SECONDS):
        return None
    # A finished scheduled claim is not proof that its run has settled: task/request guidance
    # and prepared Gateway stops are not covered by this thread's quiet check. Preserve the
    # existing normal claim-retention path; do not authorize early unlink from partial evidence.
    if claim.get("reason") == "scheduled_job_due":
        return None
    loader = (
        store.threads.load_report_uncached
        if isinstance(store.threads, ThreadStore)
        else store.threads.load_report
    )
    try:
        thread, error = loader(thread_id)
    except (OSError, ValueError):
        return None
    if error is not None or thread is None or not _quiet(store, thread, current):
        return None
    return claim, thread


class _Retire:
    def __init__(self, owner_root):
        self.owner = Path(owner_root)
        self.stack = ExitStack()
        self.removed = 0
        self.held = {}
        self.doomed = []

    def directory(self, path):
        fd = open_directory_beneath(self.owner, path.relative_to(self.owner).parts, require_dir_fd=True)
        self.stack.callback(os.close, fd)
        return fd

    def hold(self, directory, data):
        """借用 data 现存的锁并持有到本步结束，返回持有中的锁身份；锁不存在返回 None，忙抛 _Busy。"""
        if data in self.held:
            return self.held[data]
        name = data.name + ".lock"
        stamp = _stamp_at(directory, name)
        if stamp is not None:
            # 借用成功即证明该名字仍指向持有的 inode；身份在持锁后取，脱链时再核一次。
            if not self.stack.enter_context(try_existing_file_transition_at(directory, data)):
                raise _Busy(name)
            stamp = _stamp_at(directory, name)
            if stamp is None:
                raise _Busy(name)
        self.held[data] = stamp
        return stamp

    def lock(self, directory, data):
        """登记一把持有中的现存锁待脱链；等在旧 inode 上的写者取锁后核对身份不符，按原协议重开新锁。"""
        stamp = self.hold(directory, data)
        if stamp is not None:
            self.doomed.append((directory, data.name + ".lock", stamp))

    def derived(self, directory, hot):
        """转录派生去重库/位置索引可由规范转录重建；持消息锁并确认无托管连接后才登记脱链。"""
        names = [member.name for member in transcript_derived_paths(hot)]
        if all(_stamp_at(directory, name) is None for name in names):
            return
        if dedupe_uses_runtime_db(hot):
            try:
                self.stack.enter_context(locked_transcript_path(hot, blocking=False))
            except BlockingIOError as exc:
                raise _Busy(hot.name) from exc
            self.hold(directory, hot)
        elif self.hold(directory, hot) is None:
            raise _Busy(hot.name)
        try:
            self.stack.enter_context(quiesce_transcript_derived(hot))
        except (BlockingIOError, ValueError) as exc:
            raise _Busy(hot.name) from exc
        members = [(name, _stamp_at(directory, name)) for name in names]
        self.doomed.extend((directory, name, stamp) for name, stamp in members if stamp is not None)

    def unlink_all(self):
        # 全部借锁成功后才动第一件；每件按登记时的身份核对，变化即停在原处。
        for directory, name, stamp in self.doomed:
            unlink_verified_leaf(directory, name, stamp, changed=_Busy(name))
            self.removed += 1


def retire_settled_thread(store, path, found, *, current, owner_root):
    """按 settled_claim 的结论退役一个已结束对话的活动件；返回脱链件数。"""
    claim, thread = found
    storage, thread_id = store.storage, thread.thread_id
    work = _Retire(owner_root)
    if (ref := kept_files.active_ref(path)) is not None:
        try:
            with locked_file_transition(path, blocking=False), work.stack:
                again, error = _read_claim_report(path)
                if error is not None or again != claim:
                    return 0
                hot = storage.message_path(thread_id)
                plans = []
                if hot.parent.is_dir():
                    messages = work.directory(hot.parent)
                    work.derived(messages, hot)
                    plans.extend(((messages, hot), (messages, hot.with_name(f".{hot.name}.append-once"))))
                usage = store.model_usage._path(thread_id)
                if usage.parent.is_dir():
                    usage_dir = work.directory(usage.parent)
                    plans.extend(((usage_dir, usage), (usage_dir, usage.with_name(f".{usage.name}.append-once"))))
                if kept_files.active_dir(storage.threads_dir) is None and storage.threads_dir.is_dir():
                    threads = work.directory(storage.threads_dir)
                    plans.append((threads, storage.thread_path(thread_id)))
                    for binding in thread.channel_bindings:
                        key = _binding_key(binding.channel, binding.channel_conversation_id, binding.channel_user_id)
                        plans.append((threads, storage.threads_dir / f".channel-{hashlib.sha256(key.encode()).hexdigest()}"))
                persona = Path(owner_root) / "persona" / "thread_prefix" / f"{thread_id}.json"
                if persona.parent.is_dir():
                    plans.append((work.directory(persona.parent), persona))
                for directory, data in plans:
                    work.lock(directory, data)
                if store.claims._retained_for_cancellation(
                        path, current=current, retention_seconds=THREAD_SETTLE_GRACE_SECONDS):
                    return 0
                # 先确认原租约仍在，派生件清理完才提交删除。
                with kept_files.transaction(ref.root, scope="user", wait_ms=0):
                    if not kept_files.remove(path, missing_ok=True):
                        return 0
                    work.unlink_all()
                work.removed += 1
        except (_Busy, BlockingIOError, FileNotFoundError):  # keep: busy or concurrently retired claim stays for next pass
            pass
        return work.removed

    try:
        with work.stack:
            claims = work.directory(storage.background_claims_dir)
            # claim 锁最先借、最后放：领取者在本步内等候，随后按原协议在新锁上重读到空位。
            claim_lock = work.hold(claims, path)
            again, error = _read_claim_report(path)
            if claim_lock is None or error is not None or again != claim:
                return 0
            hot = storage.message_path(thread_id)
            messages = work.directory(hot.parent)
            work.derived(messages, hot)
            usage = store.model_usage._path(thread_id)
            usage_dir = work.directory(usage.parent)
            threads = work.directory(storage.threads_dir)
            plans = [(threads, storage.thread_path(thread_id)), (messages, hot), (usage_dir, usage),
                     (messages, hot.with_name(f".{hot.name}.append-once")),
                     (usage_dir, usage.with_name(f".{usage.name}.append-once"))]
            for binding in thread.channel_bindings:
                key = _binding_key(binding.channel, binding.channel_conversation_id, binding.channel_user_id)
                plans.append((threads, storage.threads_dir / f".channel-{hashlib.sha256(key.encode()).hexdigest()}"))
            persona = Path(owner_root) / "persona" / "thread_prefix" / f"{thread_id}.json"
            if persona.parent.is_dir():
                plans.append((work.directory(persona.parent), persona))
            for directory, data in plans:
                work.lock(directory, data)
            stamp = _stamp_at(claims, path.name)
            if stamp is None or store.claims._retained_for_cancellation(
                    path, current=current, retention_seconds=THREAD_SETTLE_GRACE_SECONDS):
                return 0
            # claim 正文在其锁之前：中断只会留下无正文的 claim 锁，由原 L24 孤儿锁清扫收走。
            work.doomed += [(claims, path.name, stamp), (claims, path.name + ".lock", claim_lock)]
            work.unlink_all()
    except (_Busy, BlockingIOError, FileNotFoundError):
        pass
    return work.removed


def _settle_or_move_claim(store, path, current, retention, write, owner_root, result):
    # 已结束且静止满宽限的本线程主claim连同该线程的活动锁/派生库一次退役；未退役任何一件时沿原七天归档。
    found = settled_claim(store, path, current) if owner_root is not None else None
    settled = 0 if found is None else int(write(lambda: retire_settled_thread(
        store, path, found, current=current, owner_root=owner_root)) or 0)
    result['settled_thread_files'] += settled
    if not settled:
        result['archived_claims'] += _move_claim(store, path, current, retention, write)


def _move_claim(store, path, current, retention, write):
    claim, error = _read_claim_report(path)
    if error is not None:
        raise ValueError('gc_claim_unreadable')
    if not _stale_finished_claim(claim, current, retention):
        return 0
    # 复用唯一claim迁移写者；非阻塞失败由本片记unknown，取消证明及稳定锁合同不变。
    return int(write(lambda: store.claims._archive_released_claim(
        path, store.storage.root / '.ledger_archive' / 'claims', current=current,
        retention_seconds=retention, blocking=False)))


def _source_bytes(path, *, maximum=8 * 1024 * 1024):
    if kept_files.active_ref(path) is not None:
        try:
            size = kept_files.stat(path).st_size
        except FileNotFoundError:  # absent: kept record absent counts as 0 bytes
            return 0
        if size > maximum:
            raise ValueError('gc_source_outside_read_budget')
        return size
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
        raise ValueError('gc_source_outside_read_budget')
    return info.st_size


def _heal_read_budget(store, thread, cursor, limit, available=None):
    """按精确本片来源大小保守预扣重读上界；不解析超预算正文，也不计作物理释放。"""
    active = cursor.get('active', 0)
    history = cursor.get('history', 0)
    if any(type(value) is not int or value < 0 for value in (active, history)):
        raise ValueError('invalid_task_link_heal_cursor')
    cost = sum(4 * _source_bytes(store.storage.task_path(identifier))
               for identifier in thread.active_task_ids[active:active + limit])
    path = store.storage.thread_path(thread.thread_id)
    root = task_history.history_root(path)
    cost += _source_bytes(root / 'index.json', maximum=4096) * (6 * limit + 2)
    if available is not None and cost > available:
        return cost
    manifest = task_history._read(root, ('index.json',))
    if manifest is None:
        identifiers = thread.task_ids[history:history + limit]
        # 首次旧库存发表后会读取新页/头；这是一次性迁移的读预算，后继使用真实文件大小。
        if thread.task_ids and thread.task_history_version == 0:
            cost += 2 * 65536 + (6 * limit + 2) * 4096
    else:
        identifiers = []
        stop = min(manifest['count'], history + limit)
        for number in range(history // 128, (stop - 1) // 128 + 1) if stop > history else ():
            parts = ('pages', f'{number}.json')
            cost += 2 * _source_bytes(root.joinpath(*parts), maximum=65536)
            if available is not None and cost > available:
                return cost
            rows = task_history._read(root, parts)
            if not isinstance(rows, list):
                raise ValueError('gc_task_history_page_unavailable')
            begin, end = max(history, number * 128), min(stop, (number + 1) * 128)
            identifiers.extend(rows[begin - number * 128:end - number * 128])
    for identifier in identifiers:
        cost += 6 * _source_bytes(root.joinpath(*task_history._member_parts(identifier)), maximum=65536)
        scope = detached_task_claim_scope_id(thread.thread_id, identifier)
        cost += 2 * _source_bytes(store.storage.background_claim_path(scope))
    return cost


# LLM: 任务收尾锁沿原writer的文件名归一；guidance使用原64位小写SHA-256。其他逻辑锁不是转场或JSON伴生。
# 函数用途: 选择此两种目录可以由原孤儿检测器处理的格式，未登记名称保持原位。
def _turn_sidecar(name, guidance):
    if not name.startswith('.') and name.endswith('.json.lock') and len(name) > len('.json.lock'):
        return True
    if not name.startswith('.') or not name.endswith('.transition.lock'):
        return False
    stem = name[1:-len('.transition.lock')]
    if guidance:
        return len(stem) == 64 and all(ch in '0123456789abcdef' for ch in stem)
    return bool(stem) and stem not in {'.', '..'} and safe_file_stem(stem) == stem


# LLM: 扫描和提交共享从owner逐段打开的父FD；只给合格候选进写门，真正的试锁/年龄/inode/同名数据复核仍由原函数执行。
# 函数用途: 在原条目和时间额度中批扫一个任务或引导目录，返回最后实际处理项的原生续点。
def _turn_lock_page(directory, root, scan, limit, deadline, *, current, guidance, write, result, should_yield=None):
    committing = False

    def visit(fd, name):
        nonlocal committing
        if not _turn_sidecar(name, guidance):
            return
        # 有独立写门时，仍只给合格候选进门，门内从头复核；门不存在时，原回收器
        # 自己的锁前、锁内两次检查已足够，不在同一调用栈先把相同名字再 stat 一遍。
        if write is not None:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or current - info.st_mtime < _ORPHAN_LOCK_MIN_AGE_SECONDS or _lock_data_exists_at(fd, name)):
                    return
            except OSError:
                return
        committing = True
        removed = (_cleanup_orphan_lock_at(fd, name, current=current) if write is None
                   else write(lambda: _cleanup_orphan_lock_at(fd, name, current=current)))
        committing = False
        result['cleaned_orphan_locks'] += bool(removed)
        return bool(removed)

    try:
        parts = directory.relative_to(root).parts
        if not _supports_dir_fd():
            # 无严格dirfd只发现、不清理；空目录仍可正常收口，不签待核候选为已删除。
            names, position, complete = directory_page(root, parts, scan, 1, require_dir_fd=False)
            if any(_turn_sidecar(name, guidance) for name in names):
                result['cursor']['unknown_seen'] = True
                if not any(error['code'] == 'LEDGER_LOCK_DESCRIPTOR_UNAVAILABLE' for error in result['errors']):
                    result['errors'].append({'code': 'LEDGER_LOCK_DESCRIPTOR_UNAVAILABLE', 'phase': 'locks'})
            return names, position, complete
        options = {'should_yield': should_yield} if should_yield is not None else {}
        return directory_page(root, parts, scan, limit,
                              require_dir_fd=True, visit=visit, deadline=deadline, **options)
    except (OSError, ValueError) as error:
        if committing:
            raise  # 写门拒绝不能作为枚举结束签掉本页。
        result['cursor']['unknown_seen'] = True
        result['errors'].append({'code': 'LEDGER_GC_UNAVAILABLE', 'phase': 'locks',
                                 'error_type': type(error).__name__})
        return [], {}, True


def ledger_gc_page(store, *, current, retention_seconds, cursor=None, max_items=128, deadline=None, run_write=None,
                   max_bytes=None, owner_root=None, should_yield=None):
    """最多128个物理候选；完整性与续点随回执返回，不把坏账当空。"""
    if type(max_items) is not int or not 0 < max_items <= 128:
        raise ValueError('invalid_ledger_gc_budget')
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError('invalid_ledger_gc_byte_budget')
    state = deepcopy(cursor or {})
    phase = state.get('phase', 'policies')
    if phase not in _PHASES:
        raise ValueError('invalid_ledger_gc_phase')
    state['phase'] = phase
    selected_thread = state.get('thread', '')
    if (not isinstance(selected_thread, str) or selected_thread in {'.', '..'}
            or any(value in selected_thread for value in ('/', '\\', '\x00'))):
        raise ValueError('invalid_ledger_gc_thread_cursor')
    result = {**dict.fromkeys(COUNTERS, 0), 'cursor': state, 'items': 0,
              'complete': False, 'errors': [], 'bytes': 0}
    if max_bytes == 0:
        result['deferred_reason'] = 'budget'
        return result
    write = run_write or (lambda operation: operation())
    storage = store.storage
    directories = {'policies': storage.policies_dir, 'claims': storage.background_claims_dir,
                   'quarantine': storage.wake_quarantine_dir,
                   'unreadable': storage.wake_quarantine_unreadable_dir,
                   'loose_ledger': storage.wake_quarantine_ledger_dir,
                   'threads': storage.threads_dir}
    locks = storage.lock_sidecar_dirs()  # 一片之内不会变；放在循环里，每看一项都要把每个目录归哪一类重算一遍
    while (result['items'] < max_items and (deadline is None or time.monotonic() < deadline)
           and (should_yield is None or not should_yield())):
        phase = state['phase']
        lock_index = state.get('lock_index', 0)
        if type(lock_index) is not int or not 0 <= lock_index <= len(locks):
            raise ValueError('invalid_ledger_gc_lock_cursor')
        if phase == 'locks' and lock_index >= len(locks):
            state.update(phase='threads', scan={})
            continue
        directory = locks[lock_index] if phase == 'locks' else directories[phase]
        names, position, complete = [], state.get('scan', {}), False
        turn_directory = phase == 'locks' and directory in (storage.tasks_dir, storage.guidance_turn_index_dir)
        if should_yield is not None and not turn_directory:
            # 加长的一片只给确认有老锁的目录；其他阶段仍按下一拍的普通预算运行。
            state.pop('turn_stock', None)
            break
        if turn_directory:
            removed_before = result['cleaned_orphan_locks']
            state.pop('turn_stock', None)
            # 没有可固定的目录时宁可保留；不以路径删除回退，也不让一处不支持阻塞其余阶段。
            names, position, complete = _turn_lock_page(
                directory, storage.root if owner_root is None else owner_root, position,
                max_items - result['items'], deadline, current=current,
                guidance=directory == storage.guidance_turn_index_dir, write=run_write, result=result,
                should_yield=should_yield)
            result['items'] += max(1, position.pop('last_scanned', len(names)))
            state['scan'] = position
            if complete:
                state.update(scan={}, lock_index=lock_index + 1)
                if should_yield is not None:
                    break
            elif result['cleaned_orphan_locks'] > removed_before:
                # 只作下一拍的预算提示，不是目录覆盖/文件可删的证明。
                state['turn_stock'] = True
            continue
        try:
            kept_dir_mode = phase in ('claims', 'threads') and kept_files.active_dir(directory) is not None
            if phase == 'threads' and state.get('thread'):
                names, position, complete = [state['thread']], state.get('scan', {}), state.get('directory_complete', False)
            elif kept_dir_mode:
                after = str(state.get('scan', {}).get('kept_after') or '')
                names, next_after, complete = kept_files.listing_page(directory, '*.json', after=after, limit=1)
                position = {} if complete else {'kept_after': next_after}
                result['items'] += 1
            else:
                names, position, complete = directory_page(storage.root, directory.relative_to(storage.root).parts,
                                                           state.get('scan', {}), 1, require_dir_fd=False)
                result['items'] += max(1, position.pop('last_scanned', len(names)))
            if names:
                name = names[0]
                path = directory / name
                if not name.endswith('.lock' if phase == 'locks' else '.json'):
                    state['scan'] = position
                    continue
                source_cost = 3 * _source_bytes(path) if phase != 'locks' else 0
                if max_bytes is not None and source_cost > max_bytes:
                    raise ValueError('gc_item_exceeds_slice_byte_budget')
                if max_bytes is not None and result['bytes'] + source_cost > max_bytes:
                    result['deferred_reason'] = 'budget'
                    return result
                result['bytes'] += source_cost
                is_regular_item = True if kept_dir_mode else _regular(path)
                if phase == 'threads' and name.endswith('.json') and is_regular_item:
                    state.update(thread=name, scan=position, directory_complete=complete)
                    loader = (
                        store.threads.load_report_uncached
                        if isinstance(store.threads, ThreadStore)
                        else store.threads.load_report
                    )
                    thread, error = loader(path.stem)
                    if error is not None or thread is None:
                        raise ValueError('gc_thread_unreadable')
                    remaining = max_items - result['items']
                    if remaining <= 0:
                        break
                    read_budget = _heal_read_budget(store, thread, state.get('task', {}), min(16, remaining),
                        None if max_bytes is None else max_bytes - result['bytes'])
                    if max_bytes is not None and source_cost + read_budget > max_bytes:
                        raise ValueError('gc_item_exceeds_slice_byte_budget')
                    if max_bytes is not None and result['bytes'] + read_budget > max_bytes:
                        result['deferred_reason'] = 'budget'
                        return result
                    result['bytes'] += read_budget
                    page = store.tasks.heal_broken_links(
                        thread, cursor=state.get('task', {}), limit=min(16, remaining), run_write=write,
                        partial_slice=result['bytes'] > source_cost + read_budget,
                        max_bytes=None if max_bytes is None else max_bytes - result['bytes'])
                    result['items'] += page['items']
                    result['bytes'] += page['bytes']
                    for key in _LINK_COUNTERS:
                        result[key] += page[key]
                    if result['unresolved_task_links']:
                        result['skipped'] = {'TASK_LINK_RUN_UNPROVEN': result['unresolved_task_links']}
                    state['task'] = page['cursor']
                    if not page['complete']:
                        continue
                    for key in ('thread', 'task', 'directory_complete'):
                        state.pop(key, None)
                elif phase == 'locks':
                    if (name.endswith('.lock') and is_regular_item
                            and current - path.stat().st_mtime >= 86400
                            and not (kept_files.exists(path.with_name(name[:-5]))
                                     if kept_files.active_ref(path.with_name(name[:-5])) is not None
                                     else path.with_name(name[:-5]).exists())):
                        result['cleaned_orphan_locks'] += cleanup_orphan_lock_files(_LockWindow(path), now=current, commit_transition=write)
                elif name.endswith('.json') and is_regular_item:
                    if phase == 'policies':
                        result['archived_policies'] += _move_policy(store, path, current, retention_seconds, write)
                    elif phase == 'claims':
                        _settle_or_move_claim(store, path, current, retention_seconds, write, owner_root, result)
                    elif phase == 'quarantine':
                        result['archived_wake_quarantine'] += write(lambda: _archive_record(storage, path, current,
                            WAKE_QUARANTINE_ARCHIVE_AFTER_SECONDS, blocking=False))
                    elif phase == 'unreadable':
                        result['archived_wake_quarantine'] += write(lambda: _archive_loose(path,
                            storage.wake_quarantine_archive_dir / 'unreadable' / name, current,
                            WAKE_QUARANTINE_ARCHIVE_AFTER_SECONDS))
                    elif phase == 'loose_ledger' and not (storage.wake_quarantine_dir / name).exists():
                        result['archived_wake_quarantine'] += write(lambda: _archive_loose(path,
                            storage.wake_quarantine_archive_dir / 'ledger' / name, current,
                            WAKE_QUARANTINE_ARCHIVE_AFTER_SECONDS))
            state['scan'] = position
        except FileNotFoundError:
            # 并发删除是缺失事实；仍推进已枚举的物理位置，后继整轮会重核目录身份。
            state['scan'] = locals().get('position', state.get('scan', {}))
        except (OSError, ValueError, RuntimeError) as error:
            result['errors'].append({'code': 'LEDGER_GC_UNAVAILABLE', 'phase': phase,
                                     'error_type': type(error).__name__})
            logging.getLogger('agent.conversation.store').warning(
                'TASK_LINK_HEAL_FAILED thread=%s error_type=%s', state.get('thread', ''), type(error).__name__)
            state['unknown_seen'] = True
            state['scan'] = locals().get('position', state.get('scan', {}))
            for key in ('thread', 'task', 'directory_complete'):
                state.pop(key, None)
            if not names:
                result['deferred_reason'] = 'directory_unknown'
                result['scan_complete'] = True
                return result
            # 单条坏账不饿死其他线程；整轮未知只报告扫描结束，不签完整。
        if complete:
            state['scan'] = {}
            if phase == 'locks':
                state['lock_index'] = lock_index + 1
                continue
            index = _PHASES.index(phase) + 1
            if index == len(_PHASES):
                result['complete'] = not state.get('unknown_seen', False)
                result['scan_complete'] = True
                result['cursor'] = {}
                return result
            state['phase'] = _PHASES[index]
    result['deferred_reason'] = 'budget'
    return result
