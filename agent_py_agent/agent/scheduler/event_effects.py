# LLM: 副作用准入只在原job事件状态存有界在途lease，引用既有模型call/投递键；原run/history和原外发回执仍是结果权威。
# 模块用途: 让事件退代与真正开始模型、投递在同一原CAS排序，不持原store锁跨慢I/O或复活归档run。
from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
import uuid
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path

from ..common.heartbeat import process_start_time
from ..common.json_io import JsonlObjectsReadReport, read_jsonl_objects_report
from . import watchdog
from .event_sources import event_run_current

MAX_ACTIVE_EVENT_EFFECTS = 64
# 一次投递的加急结果记在它的回执旁边、另起一项：旧版本只按原键取回执，看不到这一项。
_URGENT_SUFFIX = ':urgent'
# 调度事件历史报告缓存最多跟踪的文件路径数。
_HISTORY_REPORT_CACHE_MAX_PATHS = 8
# 调度事件历史报告缓存允许占用的最大总字节数。
_HISTORY_REPORT_CACHE_MAX_BYTES = 16 * 1024 * 1024
_HISTORY_REPORT_CACHE: OrderedDict[str, tuple[tuple[int, ...], str, tuple[dict, ...]]] = OrderedDict()
_HISTORY_REPORT_CACHE_LOCK = threading.Lock()


# LLM: ctime补足原四元指纹的同尺寸恢复mtime改写；stat失败禁止复用，错误仍交原JSONL报告器。
# 函数用途: 取得历史文件的mtime、尺寸、inode、设备和ctime版本。
def _history_file_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size, info.st_ino, info.st_dev, info.st_ctime_ns)


# LLM: 读取历史文件首尾各最多4KiB计算blake2b摘要，覆盖Linux粗糙ctime时钟周期内的同尺寸前后端改写。
# 函数用途: 生成历史文件首尾字节锚点摘要，短读或异常返回None触发全量重读。
def _history_tail_digest(path: Path, size: int) -> str | None:
    try:
        with path.open("rb") as handle:
            if size <= 8192:
                data = handle.read(size)
                return hashlib.blake2b(data, digest_size=16).hexdigest() if len(data) == size else None
            head = handle.read(4096)
            handle.seek(size - 4096)
            tail = handle.read(4096)
    except OSError:
        return None
    return hashlib.blake2b(head + tail, digest_size=16).hexdigest() if len(head) == 4096 and len(tail) == 4096 else None


# LLM: 只缓存无坏行且读前后同版、同尾部摘要的原始历史投影；调用方不得修改records，公开返回必须复制，owner/schema仍逐次校验。
# 函数用途: 为副作用、历史列表和取消查询复用最多8路径/16MiB原始字节的JSONL解析。
def _cached_history_report(path: Path, *, context: str) -> JsonlObjectsReadReport:
    key, stamp = str(path), _history_file_stamp(path)
    tail_digest = _history_tail_digest(path, stamp[1]) if stamp is not None else None
    with _HISTORY_REPORT_CACHE_LOCK:
        cached = _HISTORY_REPORT_CACHE.get(key)
        if stamp is not None and tail_digest is not None and cached is not None and cached[0] == stamp and cached[1] == tail_digest:
            _HISTORY_REPORT_CACHE.move_to_end(key)
            return JsonlObjectsReadReport(list(cached[2]), [])
        _HISTORY_REPORT_CACHE.pop(key, None)
    report = read_jsonl_objects_report(path, context=context)
    after_digest = _history_tail_digest(path, stamp[1]) if stamp is not None else None
    if (stamp is not None and after_digest is not None and after_digest == tail_digest
            and not report.load_errors and stamp[1] <= _HISTORY_REPORT_CACHE_MAX_BYTES
            and _history_file_stamp(path) == stamp):
        with _HISTORY_REPORT_CACHE_LOCK:
            _HISTORY_REPORT_CACHE[key] = (stamp, after_digest, tuple(report.records))
            _HISTORY_REPORT_CACHE.move_to_end(key)
            while (len(_HISTORY_REPORT_CACHE) > _HISTORY_REPORT_CACHE_MAX_PATHS
                   or sum(row[0][1] for row in _HISTORY_REPORT_CACHE.values()) > _HISTORY_REPORT_CACHE_MAX_BYTES):
                _HISTORY_REPORT_CACHE.popitem(last=False)
    return report


# LLM: 所有方法都复用原SchedulerRepository锁与quota；在途lease只有准入/释放，不复制模型或投递结果。
# 类用途: 提供事件运行副作用的线性化开始与结束。
class SchedulerEventEffectOperations:
    # LLM: 活动run仍优先；终态只按准确id查投影，缺失/未覆盖不全扫，owner/schema沿原解析器校验。
    # 函数用途: 为副作用边界有界读取准确run，不复制或解析全部历史。
    def effect_run(self, run_id, *, require_readable=False):
        run = self.get_active_run(run_id)
        if run is not None:
            return run
        options = {"classify_read_failure": True} if require_readable else {}
        rows, errors = self._history_index.read(run_id=run_id, **options)
        if not rows:
            if require_readable and errors:
                from .repository import (
                    SchedulerHistoryIndexPending,
                    SchedulerHistoryIndexUnreadable,
                )

                try:
                    info = self.history_path.lstat()
                except FileNotFoundError:
                    # 没有历史源时不需要索引即可证明没有归档运行。
                    return None
                except OSError as exc:
                    raise SchedulerHistoryIndexPending() from exc
                if ({"SCHEDULER_HISTORY_INDEX_INCOMPLETE", "SCHEDULER_HISTORY_INDEX_PENDING"}.intersection(errors)
                        and "NoFollowPathError" not in errors):
                    if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 0
                            and self._history_index.never_indexed()):
                        return None
                    raise SchedulerHistoryIndexPending()
                raise SchedulerHistoryIndexUnreadable(errors)
            return None
        terminal, error = self._parse_run(deepcopy(rows[0]), terminal=True)
        if require_readable and error:
            from .repository import SchedulerHistoryIndexUnreadable

            raise SchedulerHistoryIndexUnreadable([error])
        return terminal

    # LLM: begin成功是副作用已经准入的线性化点；控制先提交则拒绝，begin先提交则原取消只报告在途待清理。
    # 函数用途: 原子登记一个有限在途操作，释放原锁后才调用原模型或运输；归档运行仅允许既有冻结交付重投。
    def begin_event_effect(self, candidate, operation_key, *, kind, allow_terminal=False, capture_receipt=False):
        from .repository import SchedulerConflictError, _claim_matches, _runner_liveness

        is_event = candidate.get('event_source') is not None
        if not is_event and not capture_receipt:
            return None
        if kind not in {'model', 'delivery'} or not isinstance(operation_key, str) or not operation_key or len(operation_key) > 1024:
            raise SchedulerConflictError('事件副作用身份无效')
        archived = self.effect_run(candidate['run_id']) if allow_terminal and kind == 'delivery' else None
        with self._mutation_scope() as (store, admission):
            active, _error = self._parse_run(store['runs'].get(candidate['run_id']))
            run = active if active is not None else archived
            # 候选快照与开始 CAS 之间可能刚好截止或被主动撤权。
            if run and watchdog.budget_blocks_effect(run, time.time(), kind=kind):
                raise SchedulerConflictError('本轮执行时限已到，未开始新的调用。请核对本轮记录。',
                                             error_code=watchdog.RUN_BUDGET_CODE)
            if (active is None and (not allow_terminal or kind != 'delivery')
                    or run is None or active is None and run.get('status') not in {'done', 'failed', 'unknown', 'skipped', 'cancelled'}
                    or run.get('owner') != self.owner or run.get('event_source') != candidate.get('event_source')
                    or active is not None and not _claim_matches(run, str(candidate.get('claim_id') or ''))):
                raise SchedulerConflictError('事件副作用运行已过期')
            job = self._require_job(store, run['job_id'])
            if is_event and not event_run_current(job, run):
                raise SchedulerConflictError('事件来源已退休')
            key = str(run.get('rule_id') or '')
            rule = next((item for item in job.get('rules') or () if item.get('id') == key), job)
            retry_policy = (rule.get('policy') or {}).get('on_failure') or {}
            track = capture_receipt and active is not None and (
                retry_policy.get('retry_once') or run.get('trigger') == 'failure_retry')
            identity = kind + ':' + operation_key
            receipts = run.get('effect_receipts') or {}
            if capture_receipt and identity in receipts:
                return {'replayed_receipt': deepcopy(receipts[identity]),
                        'replayed_urgent': deepcopy(receipts.get(identity + _URGENT_SUFFIX, []))}
            if not is_event and not track:
                return None
            effect_id = uuid.uuid4().hex
            pending = dict(run.get('pending_effects') or {})
            keys = list(run.get('idempotency_keys') or ())
            if track and identity in pending:
                raise SchedulerConflictError('定时操作已准入且结果未确认，请先核对原回执')
            if track and identity not in keys and len(keys) >= MAX_ACTIVE_EVENT_EFFECTS:
                # 原执行仍可继续，证据不完整的执行不能承诺安全重试。
                active['reexecutable'] = False
                track = False
            if track:
                if identity not in keys:
                    keys.append(identity)
                pending[identity] = effect_id
                active.update(pending_effects=pending, idempotency_keys=keys, effect_receipts=receipts)
                active.setdefault('reexecutable', True)
            lease_identity = identity
            if capture_receipt:
                suffix = hashlib.sha256(f"{run['run_id']}:{operation_key}".encode()).hexdigest()
                lease_identity = f"{kind}:{suffix}"
            if is_event:
                state = job['event_source_state'][key]
                effects = {name: row for name, row in (state.get('active_effects') or {}).items()
                    if _runner_liveness(row) != 'dead'}
                if lease_identity in effects or len(effects) >= MAX_ACTIVE_EVENT_EFFECTS:
                    raise SchedulerConflictError('事件副作用仍在途或达到容量')
                effects[lease_identity] = {'lease_id': effect_id, 'run_id': run['run_id'], 'kind': kind,
                    'generation': run['event_source']['generation'], 'claim_epoch': int(run.get('claim_epoch') or 0),
                    'runner_pid': os.getpid(), 'runner_start_time': process_start_time(os.getpid()), 'started_at': time.time()}
                state['active_effects'] = effects
            if active is not None:
                store['runs'][run['run_id']] = active
            self._write_store_unlocked(store, admission)
        return {'job_id': run['job_id'], 'rule_id': key, 'operation_key': lease_identity, 'lease_id': effect_id,
                **({'run_id': run['run_id'], 'receipt_key': identity} if track else {}),
                **({'non_event': True} if not is_event else {})}

    # LLM: 只释放同一nonce，不要求旧generation仍生效，不能让老finally删除替代调用；不改run/history终态。
    # 函数用途: 在原副作用返回或异常后清理其在途lease，供取消待清理事实对账。
    def finish_event_effect(self, lease, *, receipt=None, reexecutable=None):
        if lease is None or 'replayed_receipt' in lease:
            return
        with self._mutation_scope() as (store, admission):
            if not lease.get('non_event'):
                job = self._require_job(store, lease['job_id'])
                state = (job.get('event_source_state') or {}).get(lease['rule_id'])
                effects = dict(state.get('active_effects') or {}) if state is not None else {}
                current = effects.get(lease['operation_key'])
                if current is None or current.get('lease_id') != lease['lease_id']:
                    return
                effects.pop(lease['operation_key'])
                state['active_effects'] = effects
            saved = self._settle_effect_receipt(store, lease, receipt, reexecutable)
            if lease.get('non_event') and not saved:
                return
            self._write_store_unlocked(store, admission)

    def _settle_effect_receipt(self, store, lease, receipt, reexecutable):
        from .repository import _STORE_PROJECTION_MAX_BYTES_COUNT

        run, _error = self._parse_run(store['runs'].get(lease.get('run_id')))
        if run is None:
            return False
        identity = lease.get('receipt_key')
        pending = dict(run.get('pending_effects') or {})
        if pending.get(identity) != lease['lease_id']:
            return False
        pending.pop(identity)
        receipts = dict(run.get('effect_receipts') or {})
        if isinstance(receipt, dict):
            prospective = {**receipts, identity: receipt,
                           **({identity + _URGENT_SUFFIX: lease['urgent']} if lease.get('urgent') else {})}
            try:
                encoded = json.dumps(prospective, ensure_ascii=False, allow_nan=False)
                if len(encoded.encode('utf-8')) <= _STORE_PROJECTION_MAX_BYTES_COUNT:
                    receipts = json.loads(encoded)
                else:
                    reexecutable = False
            except (TypeError, ValueError, UnicodeError):
                reexecutable = False
        elif reexecutable is not True:
            reexecutable = False
        run.update(effect_receipts=receipts, pending_effects=pending,
                   reexecutable=run.get('reexecutable') is not False and reexecutable is not False)
        store['runs'][run['run_id']] = run
        return True
