"""Settle only definitive, released host sends; never acquire a sending lease or call a provider."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import stat
import time
from pathlib import Path

from ..common.bounded_walk import directory_page
from ..common.nofollow_fs import (
    open_verified_nofollow_directory,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..common.strict_json import decode_strict_json
from ..io.projection_read_error import ProjectionReadUnavailableError
from .feishu_receipt_policy import FEISHU_NATIVE_WINDOW_SECONDS, recipient_rejection

# 目录描述符支持由解释器决定，分页时不再重复查询同一个可变集合。
_OPEN_UNLINK_BY_DIR_FD = os.open in os.supports_dir_fd and os.unlink in os.supports_dir_fd

# 首发原生幂等窗结束后再保留完整一天；每天沿既有维护时钟重新检查存量。
_GRACE_SECONDS = 24 * 60 * 60
# 暂时的本地资源占用不推进到下一次日审；沿现有分钟级维护节拍复查。
_BUSY_RECHECK_SECONDS = 60
# 每个物理域每页最多检查的名字数。
_PAGE_NAME_COUNT = 64
# 每个物理域每页的墙钟预算（秒）。
_PAGE_SECONDS = 0.025
# 页末留给已开始的原子提交和游标发布的秒数。
_COMMIT_RESERVE_SECONDS = 0.004
# 有界单条读取；更大/未知格式的证据始终保留。字节额度包含锁内复核、回执验证和旧件回读。
_RECORD_BYTES = 64 * 1024
_REASON_MESSAGES = {
    'DELIVERY_RECIPIENT_REJECTED': '渠道已明确拒绝该接收人，消息未开始投递；不再发送。',
    'DELIVERY_OUTCOME_UNKNOWN_EXPIRED': '投递结果未知；原供应商去重窗口已结束超过一天，为避免重复投递不再发送。',
}
_MARKER_FIELDS = frozenset(('state', 'owner', 'claim_epoch', 'owner_process', 'message_sequence', 'next_cursor',
    'payload_sha256', 'message_key', 'started_at', 'first_dispatch_at', 'completed_at', 'component_receipts', 'retry_reason'))
_COMPONENT_FIELDS = frozenset(('component_id', 'message_key', 'first_dispatch_at', 'phase', 'effect_outcome',
                              'upload_ref', 'provider_message_id', 'provider_code', 'payload_sha256'))


class _PageBudgetExpired(TimeoutError):
    """这一页的时间用完了，轮到的这一条还没有动过。"""


def _stamp(value):
    return (type(value) is int and value > 0) or (type(value) is float and math.isfinite(value) and value > 0)


def discard_reason(io, record, now):
    """Unknown shapes, mixed externally visible effects and unfinished work are not discard evidence."""
    marker = record.dispatch
    if (record.watch_kind != 'host_delivery' or record.channel not in io.channels or not record.user_id
            or not record.stable_id.removeprefix('host-delivery:') or not record.stable_id.startswith('host-delivery:')
            or record.message_id or record.channel_chat_type in ('group', 'group_chat') or record.claim_owner
            or record.progress_handle or record.progress_cursor or record.operation_id or record.control_kind
            or record.receipt_id or set(record.progress_draft) != {'host_payload_sha256'}
            or set(marker) - _MARKER_FIELDS or marker.get('state') != 'retryable'
            or marker.get('retry_reason') not in ('not_started', 'provider_idempotent')
            or marker.get('message_sequence') != 'final' or marker.get('next_cursor') != 0
            or type(marker.get('claim_epoch')) is not int or marker['claim_epoch'] != record.claim_epoch
            or type(record.delivery_attempts) is not int or record.delivery_attempts < 1
            or not isinstance(marker.get('payload_sha256'), str) or not re.fullmatch('[a-f0-9]{64}', marker['payload_sha256'])
            or marker['payload_sha256'] != record.progress_draft['host_payload_sha256']
            or not _stamp(marker.get('first_dispatch_at')) or not _stamp(now)):
        return None
    first_marker = marker['first_dispatch_at']
    completed = marker.get('completed_at')
    if (not _stamp(record.created_at) or record.created_at > first_marker or first_marker > now
            or (completed is not None and (not _stamp(completed) or not first_marker <= completed <= now))
            or not io.valid_route(record)):
        return None
    items = marker.get('component_receipts')
    if not isinstance(items, (list, tuple)) or not items:
        return None
    ids, keys, stamps, reasons = set(), set(), [], set()
    for item in items:
        if not isinstance(item, dict) or item.keys() != _COMPONENT_FIELDS:
            return None
        component, key, first = (item.get(k) for k in ('component_id', 'message_key', 'first_dispatch_at'))
        if (not isinstance(component, str) or not component.strip() or component in ids or
                not isinstance(key, str) or not key.strip() or key in keys or
                not isinstance(item['payload_sha256'], str) or not re.fullmatch('[a-f0-9]{64}', item['payload_sha256']) or
                not _stamp(first) or first > now or (completed is not None and first > completed) or
                item.get('provider_message_id') not in (None, '')
                or item.get('upload_ref') not in (None, '')):
            return None
        code, fact = item.get('provider_code'), (item.get('phase'), item.get('effect_outcome'))
        if fact == ('recipient_rejected', 'not_started') and recipient_rejection(record.user_id, code):
            reasons.add('DELIVERY_RECIPIENT_REJECTED')
        elif (fact == ('unknown', 'unknown') and code is None and marker['retry_reason'] == 'provider_idempotent'
              and record.next_delivery_at <= now
              and now - first > FEISHU_NATIVE_WINDOW_SECONDS + _GRACE_SECONDS):
            reasons.add('DELIVERY_OUTCOME_UNKNOWN_EXPIRED')
        else:
            return None
        ids.add(component)
        keys.add(key)
        stamps.append(first)
    return reasons.pop() if len(reasons) == 1 and min(stamps) == marker['first_dispatch_at'] else None


def _version(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _read_at(directory, name, meter=None):
    """Return bytes from one ordinary, unchanged file in the already pinned directory."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _RECORD_BYTES:
            return None, None
        raw = os.read(fd, info.st_size)
        if meter is not None:
            meter[0] += len(raw)
        if len(raw) != info.st_size or _version(os.fstat(fd)) != _version(info):
            return None, None
        return raw, _version(info)
    finally:
        os.close(fd)


def _pending(io, raw, name, now):
    if raw is None:
        return None
    payload = decode_strict_json(raw)
    if (not isinstance(payload, dict) or payload.get('schema_version') != io.schema_version
            or set(payload) - io.pending_fields or payload.get('watch_kind') != 'host_delivery'
            or payload.get('claim_owner') != '' or payload.get('claim_expires_at') != 0
            or type(payload.get('claim_epoch')) is not int or type(payload.get('delivery_attempts')) is not int
            or not _stamp(payload.get('created_at')) or not _stamp(payload.get('next_delivery_at'))):
        return None
    row = io.pending_record(payload)
    if any(payload.get(key) != getattr(row, key) for key in ('user_id', 'request_id', 'channel', 'channel_chat_type')):
        return None
    reason = discard_reason(io, row, now)
    return (row, reason) if reason and name == io.record_key(row.stable_id) + '.json' else None


def _receipt(io, row, reason, now):
    return {**io.terminal_record(row, 'discarded', reason), 'sent_at': now,
            'reason_message': _REASON_MESSAGES[reason], 'first_dispatch_at': row.dispatch['first_dispatch_at'],
            'delivery_attempts': row.delivery_attempts, 'next_delivery_at': row.next_delivery_at}


def _matching_receipt(root, name, receipt, meter):
    raw = read_bytes_beneath(root, ('sent', name), max_bytes=_RECORD_BYTES, require_dir_fd=True)
    if raw is None:
        return 'absent'
    if meter is not None:
        meter[0] += len(raw)
    existing = decode_strict_json(raw)
    if isinstance(existing, dict) and _stamp(existing.get('sent_at')):
        if existing == {**receipt, 'sent_at': existing['sent_at']}:
            return 'same'
    return 'different'


def _commit_one(io, root, directory, name, raw, version, row, reason, now, deadline, meter):
    """Lock order is unchanged: pending file, then projection. A durable intent precedes all file effects."""
    path = root / 'pending' / name
    if not os.path.samestat(os.fstat(directory), path.parent.lstat()):
        return False
    # No records or locks are born for a speculative directory entry. Lost races cannot leave an orphan sidecar.
    lock = os.stat(name + '.lock', dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(lock.st_mode) or lock.st_nlink != 1:
        return False
    with io.terminal_path(path, blocking=False) as cleanup:
        cleanup()  # terminal_json_path only unlinks the held sidecar when the pending name is absent.
        try:
            fresh, check = _read_at(directory, name, meter)
        except FileNotFoundError:  # absent: another settler removed this pending record after the lock; nothing is left to settle
            return False
        if fresh != raw or check != version or not os.path.samestat(os.fstat(directory), path.parent.lstat()):
            return False
        receipt = _receipt(io, row, reason, now)
        state = _matching_receipt(root, name, receipt, meter)
        if state == 'different':
            return False
        data = json.dumps(receipt, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        if len(data) > _RECORD_BYTES:
            return False
        if time.monotonic() >= deadline:
            raise TimeoutError('host delivery settlement page budget expired')
        index = root / 'pending.sqlite3'
        if not stat.S_ISREG(index.lstat().st_mode):
            return False
        with io.projection(index, blocking=False, existing_parent=True, deadline=deadline) as db:
            entry = db.execute('SELECT stable_id,watch_kind FROM pending WHERE key=?',(path.stem,)).fetchone()
            if entry is not None and tuple(entry) != (row.stable_id, row.watch_kind):
                return False
            unresolved = db.execute('SELECT 1 FROM intents WHERE key=?', (path.stem,)).fetchone()
            if state == 'absent' and (entry is None or unresolved):
                return False  # Only a byte-matching durable receipt identifies our own resumable transaction.
            db.execute('INSERT OR IGNORE INTO intents VALUES (?)', (path.stem,))
            db.commit()
            if state == 'absent':
                write_bytes_atomic_beneath(root, ('sent', name), data)
                if meter is not None:
                    meter[0] += len(data)
            if (_matching_receipt(root, name, receipt, meter) != 'same'
                    or not os.path.samestat(os.fstat(directory), path.parent.lstat())
                    or _version(os.stat(name, dir_fd=directory, follow_symlinks=False)) != version):
                return False
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
            db.execute('DELETE FROM pending WHERE key=?', (path.stem,))
            db.execute('DELETE FROM intents WHERE key=?', (path.stem,))
        return True


def _settle_one(io, root, directory, name, now, deadline, expected=None, meter=None):
    raw, version = _read_at(directory, name, meter)
    decision = _pending(io, raw, name, now)
    if decision is None or (expected is not None and decision[0] != expected):
        return False
    row, reason = decision
    return _commit_one(io, root, directory, name, raw, version, row, reason, now, deadline, meter)


def _bounded_kept_record(path, limit, meter):
    from ..user_space import kept_files

    ref = kept_files.resolve_kept_path(path)
    assert ref is not None
    with kept_files.read_connection(ref.root, scope=ref.family.scope) as db:
        row = db.execute(
            'SELECT length(body), mtime_ns, revision, CASE WHEN length(body)<=? THEN body END '
            'FROM kept_files WHERE family=? AND key=?', (limit, ref.family.name, ref.key)
        ).fetchone()
    if row is None:
        kept_files._note_observed_revision(path, 0)
        return None
    size, mtime, revision, raw = row
    kept_files._note_observed_revision(path, revision)
    if raw is not None and meter is not None:
        meter[0] += len(raw)
    return raw, kept_files.KeptStat(st_size=size, st_mtime_ns=mtime, revision=revision)


def _matching_kept_receipt(sent_path, receipt, meter):
    snap = _bounded_kept_record(sent_path, _RECORD_BYTES, meter)
    if snap is None:
        return 'absent'
    raw, _info = snap
    if raw is None:
        raise ValueError('terminal receipt exceeds settlement read budget')
    existing = decode_strict_json(raw)
    if isinstance(existing, dict) and _stamp(existing.get('sent_at')):
        if existing == {**receipt, 'sent_at': existing['sent_at']}:
            return 'same'
    return 'different'


def _settle_one_kept(io, root, kept_target, name, now, deadline, expected=None, meter=None):
    from ..user_space import kept_files

    db_root, scope, pending_fam, _sent_fam, active = kept_target
    if not active:
        return False
    pending_path = root / 'pending' / name
    sent_path = root / 'sent' / name
    snap = _bounded_kept_record(pending_path, _RECORD_BYTES, meter)
    if snap is None:
        return False
    raw, info = snap
    if raw is None:
        raise ValueError('pending record exceeds settlement read budget')
    decision = _pending(io, raw, name, now)
    if decision is None or (expected is not None and decision[0] != expected):
        return False
    row, reason = decision
    with io.terminal_path(pending_path, blocking=False):
        fresh_snap = _bounded_kept_record(pending_path, _RECORD_BYTES, meter)
        if fresh_snap is None:
            return False
        fresh_raw, fresh_info = fresh_snap
        if fresh_raw is None:
            raise ValueError('pending record exceeds settlement read budget')
        if fresh_raw != raw or fresh_info.revision != info.revision:
            return False
        receipt = _receipt(io, row, reason, now)
        state = _matching_kept_receipt(sent_path, receipt, meter)
        if state == 'different':
            return False
        data = json.dumps(receipt, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        if len(data) > _RECORD_BYTES:
            return False
        if time.monotonic() >= deadline:
            raise _PageBudgetExpired('host delivery settlement page budget expired')
        with kept_files.transaction(db_root, scope=scope, durable=True, wait_ms=0) as conn:
            entry = conn.execute(
                'SELECT stable_id, watch_kind FROM ch_delivery_pending WHERE key = ?',
                (pending_path.stem,),
            ).fetchone()
            if entry is not None and tuple(entry) != (row.stable_id, row.watch_kind):
                return False
            if state == 'absent' and entry is None:
                return False
            if state == 'absent':
                kept_files.write(sent_path, data, durable=True)
                if meter is not None:
                    meter[0] += len(data)
            kept_files.remove(pending_path, missing_ok=False, durable=True)
            io.settle_kept_pending_in_tx(conn, pending_fam.name, pending_path.stem, None)
        return True


def _reclaim_or_count_kept(io, root, name, now, counters, meter):
    snap = _bounded_kept_record(root / 'sent' / name, _RECORD_BYTES, meter)
    if snap is None:
        return False
    raw, _info = snap
    if raw is None:
        raise ValueError('terminal receipt exceeds settlement read budget')
    payload = decode_strict_json(raw)
    if not isinstance(payload, dict):
        raise ValueError('unverified terminal receipt; count is partial')
    if payload.get('disposition') != 'discarded':
        return False
    reason = payload.get('reason')
    if not isinstance(reason, str) or reason not in _REASON_MESSAGES:
        return False
    if (not isinstance(payload.get('request_id'), str) or not payload['request_id'].startswith('host-delivery:')
            or io.record_key(payload['request_id']) + '.json' != name):
        return False
    deleted = False
    if _stamp(payload.get('sent_at')) and payload['sent_at'] <= now - io.retention_seconds:
        outcome, _, _ = io.reclaim(
            root, _RECORD_BYTES, name, now - io.retention_seconds, only_host_reasons=_REASON_MESSAGES, meter=meter
        )
        if outcome == 'lock_busy':
            raise BlockingIOError('discarded receipt busy')
        deleted = outcome.startswith('deleted')
    if not deleted:
        counters[reason] += 1
    return deleted


def _advance_kept_page(io, root, kept_target, cursor, now, *, items, size, deadline):
    from ..user_space import kept_files

    if cursor.get('scan') and 'after_key' not in cursor['scan']:
        # 旧目录坐标和本轮小计是同一份进度；跨介质重算，两者都不能沿用。
        cursor = {k: cursor[k] for k in ('as_of', 'by_reason', 'count_complete') if k in cursor}
        cursor['phase'] = 'pending'
    due = cursor.get('next_audit_at')
    if _stamp(due) and due - _GRACE_SECONDS <= now < due:
        return _result(cursor, True)
    deadline = min(time.monotonic() + _PAGE_SECONDS, deadline if deadline is not None else math.inf)
    count = min(_PAGE_NAME_COUNT, items, size // (4 * _RECORD_BYTES))
    if not count or time.monotonic() >= deadline - _COMMIT_RESERVE_SECONDS:
        return _result(cursor, False)
    db_root, scope, pending_fam, sent_fam, active = kept_target
    if not active:
        return _result(
            {'next_audit_at': now + _GRACE_SECONDS, 'by_reason': _counts(), 'as_of': now, 'count_complete': True},
            True,
        )
    phase = 'sent' if cursor.get('phase') == 'sent' else 'pending'
    fam_name = sent_fam.name if phase == 'sent' else pending_fam.name
    state = dict(cursor.get('scan') or {})
    after_key = state.get('after_key') if isinstance(state.get('after_key'), str) else ''
    expected_changes = state.get('changes') if type(state.get('changes')) is int else None
    counts = _counts(cursor.get('observed'))
    unreadable = bool(cursor.get('unreadable'))
    retry_soon = cursor.get('retry_soon') is True
    with kept_files._borrow_read_connection(db_root, scope) as conn:
        fam_row = conn.execute('SELECT changes FROM kept_families WHERE family = ?', (fam_name,)).fetchone()
        start_changes = int(fam_row[0]) if fam_row is not None else 0
        if expected_changes is not None and start_changes != expected_changes:
            after_key = ''
            counts = _counts()
            if phase == 'pending':
                unreadable = False
        rows = conn.execute(
            'SELECT key FROM kept_files WHERE family = ? AND key > ? ORDER BY key LIMIT ?',
            (fam_name, after_key, count),
        ).fetchall()
    visited, removed, meter = [], 0, [0]
    for (raw_key,) in rows:
        if time.monotonic() >= deadline - _COMMIT_RESERVE_SECONDS:
            break
        name = str(raw_key)
        visited.append(name)
        if not re.fullmatch(r'[a-f0-9]{64}\.json', name):
            continue
        try:
            # 每页的头一条一定办完，再慢也往前走；后面的到点就停，下一页从它开始。
            changed = (
                _settle_one_kept(io, root, kept_target, name, now, deadline if len(visited) > 1 else math.inf, meter=meter)
                if phase == 'pending'
                else _reclaim_or_count_kept(io, root, name, now, counts, meter)
            )
        except InterruptedError:
            raise
        except _PageBudgetExpired:  # absent: 这一条还没动过，下一页接着从它开始
            visited.pop()
            break
        except FileNotFoundError:  # absent: kept row disappeared between key listing and visit
            changed = False
        except (OSError, sqlite3.Error) as exc:  # keep: an unverified row stays put; busy keeps the minute recheck, both phases report partial
            code = exc.sqlite_errorcode if isinstance(exc, sqlite3.Error) and 'sqlite_errorcode' in exc.__dict__ else 0
            busy = isinstance(exc, (BlockingIOError, TimeoutError)) or (code & 255) in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            )
            retry_soon |= busy
            unreadable = True
            changed = False
        except (ValueError, TypeError, OverflowError, RecursionError):  # keep: malformed payload stays in DB and marks count partial
            unreadable = True
            changed = False
        removed += int(changed)
    with kept_files._borrow_read_connection(db_root, scope) as conn:
        end_row = conn.execute('SELECT changes FROM kept_families WHERE family = ?', (fam_name,)).fetchone()
        end_changes = int(end_row[0]) if end_row is not None else 0
    census = {k: cursor[k] for k in ('as_of', 'by_reason', 'count_complete') if k in cursor}
    if end_changes != start_changes + removed:
        counts = _counts()
        position = {'after_key': '', 'changes': end_changes}
        complete = False
    else:
        complete = len(visited) == len(rows) and len(rows) < count
        position = {'after_key': visited[-1] if visited else after_key, 'changes': end_changes}
    if complete and phase == 'sent':
        updated = {
            'next_audit_at': now + (_BUSY_RECHECK_SECONDS if retry_soon else _GRACE_SECONDS),
            'by_reason': counts,
            'as_of': now,
            'count_complete': not unreadable,
        }
    elif complete:
        updated = {**census, 'phase': 'sent', **({'unreadable': True} if unreadable else {})}
    else:
        updated = {
            **census,
            'phase': phase,
            'scan': position,
            **({'unreadable': True} if phase == 'pending' and unreadable else {}),
        }
        if phase == 'sent':
            updated.update(observed=counts, unreadable=unreadable)
    if retry_soon and 'next_audit_at' not in updated:
        updated['retry_soon'] = True
    return _result(updated, complete and phase == 'sent', len(visited), meter[0], removed)


def settle_before_explicit_retry(io, store, expected, now):
    """Never deliver while rechecking this observation, even if the local commit loses its race."""
    reason = discard_reason(io, expected, now)
    if not reason:
        return False
    if store.root is None:
        with store._lock:
            if (not store.was_sent(expected.stable_id) and store._volatile_pending.get(expected.stable_id) == expected):
                store._volatile_receipts[expected.stable_id] = _receipt(io, expected, reason, now)
                store._volatile_sent.add(expected.stable_id)
                store._volatile_pending.pop(expected.stable_id)
    else:
        try:
            kept_target = io.resolve_kept_target(store.root, create=False)
        except ProjectionReadUnavailableError:
            return 'settle_unverified'
        if kept_target is not None:
            try:
                _settle_one_kept(
                    io,
                    store.root,
                    kept_target,
                    io.record_key(expected.stable_id) + '.json',
                    now,
                    time.monotonic() + _PAGE_SECONDS,
                    expected,
                )
            except InterruptedError:
                raise
            except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
                return 'settle_unverified'
            return True
        try:
            fd = open_verified_nofollow_directory(store.root / 'pending')
            try:
                _settle_one(io, store.root, fd, io.record_key(expected.stable_id) + '.json', now,
                            time.monotonic() + _PAGE_SECONDS, expected)
            finally:
                os.close(fd)
        except InterruptedError:
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            # Uncertain delivery is still no permission to send: the row stays, and the answer says why.
            return 'settle_unverified'
    return True


def _reclaim_or_count(io, root, directory, name, now, counters, meter):
    raw, _ = _read_at(directory, name, meter)
    payload = decode_strict_json(raw) if raw is not None else None
    if not isinstance(payload, dict):
        raise ValueError('unverified terminal receipt; count is partial')
    if payload.get('disposition') != 'discarded':
        return False
    reason = payload.get('reason')
    if not isinstance(reason, str) or reason not in _REASON_MESSAGES:
        return False
    if (not isinstance(payload.get('request_id'), str) or not payload['request_id'].startswith('host-delivery:')
            or io.record_key(payload['request_id']) + '.json' != name):
        return False
    deleted = False
    if _stamp(payload.get('sent_at')) and payload['sent_at'] <= now - io.retention_seconds:
        # Reuse the existing TTL, lock/identity checks and cleanup. Never generalize owner cleanup to ordinary sent.
        outcome, _, _ = io.reclaim(root, _RECORD_BYTES, name, now - io.retention_seconds,
                                    only_host_reasons=_REASON_MESSAGES)
        meter[0] += len(raw)  # existing reclaim independently revalidates its snapshot
        if outcome == 'lock_busy':
            raise BlockingIOError('discarded receipt busy')
        deleted = outcome.startswith('deleted')
    if not deleted:
        counters[reason] += 1
    return deleted


def _counts(value=None):
    return {key: (value[key] if isinstance(value, dict) and type(value.get(key)) is int and value[key] > 0 else 0)
            for key in _REASON_MESSAGES}


def _result(cursor, complete, items=0, size=0, removed=0):
    return dict(cursor=cursor, complete=complete, items=items, bytes=size, deleted_items=removed)


def _verified_directory_available():
    return hasattr(os, 'O_NOFOLLOW') and _OPEN_UNLINK_BY_DIR_FD  # absent: hosts without O_NOFOLLOW (Windows) have no verified directory opens


def advance_page(io, root, cursor, now, *, items=_PAGE_NAME_COUNT, size=8 * 1024 * 1024, deadline=None):
    """One physical domain, one phase/page. Native cursor rechecks a mutated directory before declaring it complete."""
    try:
        kept_target = io.resolve_kept_target(Path(root), create=False)
    except ProjectionReadUnavailableError as exc:
        return {**_result(cursor, False), 'deferred_reason': exc.reason}
    if kept_target is not None:
        return _advance_kept_page(
            io, Path(root), kept_target, cursor, now, items=items, size=size, deadline=deadline
        )
    if not _verified_directory_available():
        return {**_result(cursor, True), 'deferred_reason': 'host_delivery_verified_directory_unavailable'}
    due = cursor.get('next_audit_at')
    if _stamp(due) and due - _GRACE_SECONDS <= now < due:
        return _result(cursor, True)
    deadline = min(time.monotonic() + _PAGE_SECONDS, deadline if deadline is not None else math.inf)
    count = min(_PAGE_NAME_COUNT, items, size // (4 * _RECORD_BYTES))
    if not count or time.monotonic() >= deadline - _COMMIT_RESERVE_SECONDS:
        return _result(cursor, False)
    phase = 'sent' if cursor.get('phase') == 'sent' else 'pending'
    state = dict(cursor.get('scan') or {})
    counts = _counts(cursor.get('observed'))
    unreadable = bool(cursor.get('unreadable'))
    retry_soon = cursor.get('retry_soon') is True
    removed, meter = 0, [0]

    def visit(fd, name):
        nonlocal removed, unreadable, retry_soon
        if not re.fullmatch(r'[a-f0-9]{64}\.json', name):
            return False
        try:
            changed = (_settle_one(io, root, fd, name, now, deadline, meter=meter) if phase == 'pending'
                       else _reclaim_or_count(io, root, fd, name, now, counts, meter))
        except InterruptedError:
            raise
        except FileNotFoundError:  # absent: the record (or the lock removed with it) left between listing and settling; nothing to settle or count
            return False
        except (OSError, sqlite3.Error) as exc:  # keep: the record stays for the next page; busy/locked sets retry_soon, any other failure (and every failure in the sent phase) counts as unreadable, so the sweep never certifies a complete count
            busy = (isinstance(exc, (BlockingIOError, TimeoutError)) or
                    (getattr(exc, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))  # absent: sqlite3 errors the module raises itself (closed connection, misuse) carry no SQLite code
            retry_soon |= busy
            unreadable |= phase == 'sent' or not busy
            return False
        except (ValueError, TypeError, OverflowError, RecursionError):  # keep: a record that does not decode stays on disk and marks the sweep unreadable (count_complete False)
            unreadable = True
            return False
        removed += int(changed)
        return changed

    names, position, complete = directory_page(root, (phase,), state, count, visit=visit,
                                                deadline=deadline - _COMMIT_RESERVE_SECONDS)
    census = {k: cursor[k] for k in ('as_of', 'by_reason', 'count_complete') if k in cursor}
    if complete and phase == 'sent':
        updated = {'next_audit_at': now + (_BUSY_RECHECK_SECONDS if retry_soon else _GRACE_SECONDS), 'by_reason': counts,
                   'as_of': now, 'count_complete': not unreadable}
    elif complete:
        # A pending record that could not be settled stays on disk; the sent phase starts already incomplete.
        updated = {**census, 'phase': 'sent', **({'unreadable': True} if unreadable else {})}
    else:
        updated = {**census, 'phase': phase, 'scan': position, **({'unreadable': True} if phase == 'pending' and unreadable else {})}
        if phase == 'sent' and 'directory_identity' in position:
            # On a changed end the walker returns a fresh cursor; restart the tally as well, never double-count.
            updated.update(observed=counts, unreadable=unreadable)
    if retry_soon and 'next_audit_at' not in updated:
        updated['retry_soon'] = True
    return _result(updated, complete and phase == 'sent', len(names), meter[0], removed)


def advance_owner(io, request):
    owner = Path(request.home.owner_home_dir)
    if request.legal_hold or Path(request.home.owner_data_dir) != owner / 'data':
        return _result(request.cursor, True)
    root = owner / 'data' / 'channel-delivery'
    try:
        # 升级上来的人可能再也不发主动消息，没有别处会替他接管旧记录、建索引：先办好这件，下面才有得翻。
        kept_target = io.prepare_kept_target(root)
    except ProjectionReadUnavailableError as exc:
        return {**_result(request.cursor, False), 'deferred_reason': exc.reason}
    if kept_target is not None:
        if not kept_target[4]:
            return _result(request.cursor, True)
        return advance_page(
            io,
            root,
            request.cursor,
            request.now,
            items=request.budget.max_items or 0,
            size=request.budget.max_bytes or 0,
            deadline=request.budget.deadline,
        )
    if not root.is_dir():
        return _result(request.cursor, True)
    return advance_page(io, root, request.cursor, request.now, items=request.budget.max_items or 0,
                        size=request.budget.max_bytes or 0, deadline=request.budget.deadline)


def _decode_kept_shared_cursor(raw_cookie):
    if not isinstance(raw_cookie, str):
        return None, {}
    if not raw_cookie:
        return '', {}
    payload = decode_strict_json(raw_cookie)
    if (isinstance(payload, dict) and set(payload) == {'offset', 'tail'}
            and type(payload['offset']) is int and payload['offset'] >= 0 and payload['tail'] == ''):
        return raw_cookie, {}
    if not isinstance(payload, dict) or set(payload) != {'host_settle_v1'} or not isinstance(payload['host_settle_v1'], dict):
        return None, {}
    return raw_cookie, payload['host_settle_v1']


def _publish_kept_shared_cursor(db_root, scope, previous, cursor, deadline):
    from ..user_space import kept_files

    encoded = json.dumps({'host_settle_v1': cursor}, separators=(',', ':'))
    if time.monotonic() >= deadline:
        raise TimeoutError('host delivery checkpoint page budget expired')
    with kept_files.transaction(db_root, scope=scope, durable=False, wait_ms=0) as conn:
        if previous == '':
            cur = conn.execute("SELECT value FROM ch_delivery_meta WHERE key = 'host_settle_cursor'").fetchone()
            if cur is None:
                conn.execute(
                    "INSERT INTO ch_delivery_meta(key, value) VALUES ('host_settle_cursor', ?)",
                    (encoded,),
                )
                won = 1
            elif cur[0] == '':
                won = conn.execute(
                    "UPDATE ch_delivery_meta SET value = ? WHERE key = 'host_settle_cursor' AND value = ''",
                    (encoded,),
                ).rowcount
            else:
                won = 0
        else:
            won = conn.execute(
                "UPDATE ch_delivery_meta SET value = ? WHERE key = 'host_settle_cursor' AND value = ?",
                (encoded, previous),
            ).rowcount
    return encoded if won == 1 else None


def _shared_cursor(db):
    rows = db.execute('SELECT legacy,cookie FROM migration LIMIT 2').fetchall()
    if len(rows) != 1:
        return None, {}
    row = rows[0]
    if type(row[0]) is not int or row[0] != 0 or not isinstance(row[1], str):
        return None, {}
    return _decode_kept_shared_cursor(row[1])


def _publish_shared_cursor(io, path, previous, cursor, deadline):
    encoded = json.dumps({'host_settle_v1': cursor}, separators=(',', ':'))
    with io.projection(path, blocking=False, existing_parent=True, deadline=deadline) as db:
        won = db.execute('UPDATE migration SET cookie=? WHERE legacy=0 AND cookie=?', (encoded, previous)).rowcount
    return encoded if won == 1 else None


def advance_shared(io, store, now):
    """The adapter owns this store. Only use the already-completed legacy migration's idle cookie, via CAS."""
    if store.root is None:
        return
    try:
        kept_target = io.resolve_kept_target(store.root, create=False)
    except ProjectionReadUnavailableError as exc:
        return {**_result({}, False), 'deferred_reason': exc.reason}
    if kept_target is not None:
        from ..user_space import kept_files

        db_root, scope, _p_fam, _s_fam, active = kept_target
        if not active:
            return
        due = store.__dict__.get('_host_settle_due', 0)
        if _stamp(due) and due - _GRACE_SECONDS <= now < due:
            return
        deadline = time.monotonic() + _PAGE_SECONDS
        with kept_files._borrow_read_connection(db_root, scope) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ch_delivery_meta' LIMIT 1"
            ).fetchone() is None:
                return
            row = conn.execute("SELECT value FROM ch_delivery_meta WHERE key = 'host_settle_cursor'").fetchone()
            raw_cookie = str(row[0]) if row is not None else ''
            old, cursor = _decode_kept_shared_cursor(raw_cookie)
            tick_seen = store.__dict__.get('_pending_storage_tick_seen', True)
            if old is not None and not cursor and not tick_seen and not conn.execute(
                "SELECT 1 FROM ch_delivery_pending WHERE request_id GLOB 'host-delivery:*' LIMIT 1"
            ).fetchone():
                return
        if old is None:
            return
        try:
            if not cursor:
                cursor = {'phase': 'pending'}
                old = _publish_kept_shared_cursor(db_root, scope, old, cursor, deadline)
                if old is None:
                    return
            new = advance_page(io, store.root, cursor, now, deadline=deadline)['cursor']
            if new != cursor and _publish_kept_shared_cursor(db_root, scope, old, new, deadline) is None:
                return
        except BlockingIOError:
            return {**_result(cursor, False), 'deferred_reason': 'checkpoint_busy'}
        except TimeoutError:
            return {**_result(cursor, False), 'deferred_reason': 'page_budget_expired'}
        store._host_settle_due = new.get('next_audit_at', 0)
        return
    if not _verified_directory_available():
        return
    due = getattr(store, '_host_settle_due', 0)  # absent: no settle pass has run on this store yet (or it keeps no clock), so it is due now
    if _stamp(due) and due - _GRACE_SECONDS <= now < due:
        return
    path = store.root / 'pending.sqlite3'
    if not path.is_file():
        return
    deadline = time.monotonic() + _PAGE_SECONDS
    with io.projection(path, read_only=True, blocking=False, deadline=deadline) as db:
        old, cursor = _shared_cursor(db)
        # 普通回复不为尚未开始的宿主盘点写游标。有宿主索引线索立即开始；只有历史回执也由原维护拍兜底。
        # 固定前缀命中现有 pending_request 索引；线索只唤醒原扫描，不作结算、发送或权限证据。
        if old is not None and not cursor and not getattr(store, '_pending_storage_tick_seen', True) and not db.execute(  # absent: a store without a private maintenance clock counts as ticked (test_store_without_private_maintenance_clock_can_complete_census)
            "SELECT 1 FROM pending WHERE request_id GLOB 'host-delivery:*' LIMIT 1"
        ).fetchone():
            return
    if old is None:  # A live migration or an unrecognized cursor has priority forever.
        return
    if not cursor:
        # 先记下已经开盘，再处理可能是最后一条的宿主项；页尾因抢占未发布也能从原 cookie 续查。
        cursor = {'phase': 'pending'}
        old = _publish_shared_cursor(io, path, old, cursor, deadline)
        if old is None:
            return
    new = advance_page(io, store.root, cursor, now, deadline=deadline)['cursor']
    if new != cursor and _publish_shared_cursor(io, path, old, new, deadline) is None:
        return
    store._host_settle_due = new.get('next_audit_at', 0)


def _summary(cursor):
    if not isinstance(cursor, dict) or not _stamp(cursor.get('as_of')):
        return {'state': 'not_measured'}
    return {'state': 'last_complete_sweep' if cursor.get('count_complete') is True else 'partial',
            'as_of': cursor['as_of'], 'by_reason': _counts(cursor.get('by_reason'))}
