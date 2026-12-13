# LLM: 本模块只运输同一Gateway提交片的原claim/worker引用；中断不取消TaskLink或资源，核收只读原账，未知保持阻塞。
# 模块用途: 把后台执行片的准确停止句柄交回宿主收尾，避免只等调度循环就声称排空。
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass

from ..common.heartbeat import process_start_time, start_time_relation
from ..common.owner_write_errors import BackgroundCommitRefused
from ..concurrency.interrupt import WorkObservation, _ThreadExitObservation, interrupt_by_name
from ..concurrency.work_item_pool import WorkItemHandle, WorkItemObservation
from ..gateway_parts.io import GatewayLockDeadlineExpired, gateway_terminal_cleanup_scope
from ..runtime_db.operations import (
    AGENT_RUN_TERMINAL_STATUSES,
    ATTEMPT_STATUS_UNKNOWN,
    RUN_STATUS_LEGACY_CREATED,
    attempt_status_is_terminal,
)
from ..runtime_db.repository import RuntimeRepository
from ..runtime_errors import DataCorruptionError
from .models import WakeSignal
from .run_claim import conversation_claim_interrupt_name

_CURRENT: ContextVar[BackgroundSlice | None] = ContextVar('background_shutdown_slice', default=None)
_COMMIT_CONTROL: ContextVar[BackgroundShutdown | None] = ContextVar('background_commit_control', default=None)
_SLICE_COMMIT = ContextVar('background_slice_commit', default=None)
_CURATOR_SLICE = ContextVar('background_curator_slice', default=None)
# 停止原已提交后台片的有界等待秒数；超时保留未确认责任，不取消长期任务或宣称排空。
SHUTDOWN_WAIT_SECONDS = 2.0
# 交接批准后仅再等已中断片退出；留出最终复核和标记发表的时间。
_RESTART_SLICE_EXIT_WAIT_SECONDS = 0.25
# 新提交只公平复核少量旧片；最终 shutdown 仍核全体原责任。
_FINISHED_RECHECK_LIMIT = 8


class BackgroundAdmissionClosed(InterruptedError):
    """排空期间原后台片不再取得下一份执行租约。"""


@contextmanager
def background_slice_commit_scope():
    """首次准入后，原片的交付与唤醒确认共用同一次提交责任。"""
    item = _CURRENT.get()
    if item is None or _active_slice_commit(item) is not None:
        yield
        return
    with ExitStack() as stack:
        scope = _SliceCommit(item, threading.get_ident(), stack)
        token = _SLICE_COMMIT.set(scope)
        try:
            yield
        finally:
            _SLICE_COMMIT.reset(token)


class _SliceCommit:
    def __init__(self, item, thread_id, stack):
        self.item = item
        self.thread_id = thread_id
        self.stack = stack
        self.admitted = False


def _active_slice_commit(item):
    scope = _SLICE_COMMIT.get()
    return scope if scope and scope.item is item and scope.thread_id == threading.get_ident() else None


def commit_background_slice(operation, *, owner, watermark=None, settle=True, allow_stopping=False):
    """只有同代已观察的后台片接入本地提交门。"""
    if _CURRENT.get() is None:
        return operation()
    return commit_transition_gate(operation, owner=owner, watermark=watermark, settle=settle,
                                  background_closeout=True, allow_stopping=allow_stopping)


@contextmanager
def _register_commit(control, item, operation, *, owner, watermark, curator_closeout, background_closeout,
                     allow_stopping):
    from ..gateway_parts.restart_service import restart_phase

    token = object()
    with control.lock:
        if curator_closeout and (curator := _CURATOR_SLICE.get()) is not None:
            # 结算与交接证明共用原登记门。可逆暂停仍要收回原租约，否则排空与整理线程会互等。
            refused = control.stopping or control._restart_handoff_approved
            if not control.stopping and control._restart_handoff_approved:
                store = curator[1]
                control._deferred_curator_closeouts[store.path] = (store, watermark, operation)
        elif item is not None and background_closeout:
            # 已领取的原片可在可逆排空期正常收口。批准交接与提交登记互斥。
            # 普通停止仍可结算中断，已停放片的执行权由接班进程核收。
            refused = (control._restart_handoff_approved or item.restart_parked or item.finished
                       or (not allow_stopping and (control.stopping or item.draining)))
        else:
            phase = restart_phase()["phase"]
            refused = (control.stopping or control.restart_paused or control._restart_handoff_approved
                       or phase in {"tool_drain", "exiting"}
                       or (item is not None and (item.draining or item.finished))
                       or (phase == "turn_wait" and item is None and _CURATOR_SLICE.get() is None))
        if refused:
            raise BackgroundCommitRefused(owner, watermark)
        control._committing[token] = owner
        if item is not None:
            item.commit_depth += 1
        control._commit_revision += 1
    try:
        yield
    finally:
        with control.lock:
            del control._committing[token]
            if item is not None:
                item.commit_depth -= 1


def commit_transition_gate(operation: Callable[[], object], *, owner: str, watermark: object = None,
                           settle: bool = True, background_closeout: bool = False,
                           allow_stopping: bool = False, curator_closeout: bool = False) -> object:
    """在原控制器登记同步提交责任，门关闭时在正文执行前拒绝。"""
    from ..gateway_parts.restart_service import restart_draining

    item = _CURRENT.get()
    control = item.owner if item is not None else _COMMIT_CONTROL.get()
    if control is None:
        # 独立调用无本地后台片。多进程调用仍由外层原 Root 或请求提交门核准。
        if restart_draining():
            raise BackgroundCommitRefused(owner, watermark)
        return operation()
    scope = _active_slice_commit(item) if item is not None and settle and background_closeout else None
    if scope is not None and scope.admitted:
        return operation()

    registration = _register_commit(
        control, item, operation, owner=owner, watermark=watermark, curator_closeout=curator_closeout,
        background_closeout=background_closeout, allow_stopping=allow_stopping,
    )
    if scope is not None:
        scope.stack.enter_context(registration)
        scope.admitted = True
        return operation()
    with registration:
        return operation()


# LLM: 只保原宿主已提交job中的确切claim和出生前worker观察，不能从task/latest投影生成中断对象。
# 类用途: 保存一个后台片的停止事实和原执行引用，不成为任务状态或恢复许可。
class BackgroundSlice:
    # LLM: repo由原scheduler实际agent取得；None只表示本片尚未发布RuntimeDB身份，不建立替代库。
    # 函数用途: 建立一次提交片的进程内观察，尚未领取claim时也记住早到停止。
    def __init__(self, owner, repo, lane=None):
        self.owner = owner
        self.repo = repo
        self.lane = lane
        self.claims = []
        self.restart_wake = {}
        self.restart_scheduler_claim = {}
        self.workers: list[WorkObservation] = []
        self.exited_worker_count = 0
        self.finished = False
        self.draining = False
        self.restart_parked = False
        self.commit_depth = 0

    # LLM: 调用点必须已登记同claim的interruptible；关闭门后即时中断并拒新片，不触碰后继claim。
    # 函数用途: 保存原领取句柄，让宿主停止只命中这一片。
    def bind_claim(self, claim, *, pending_wakes=(), scheduler_claim=None):
        with self.owner.lock:
            self.claims.append(claim)
            if pending_wakes:
                self.restart_wake[claim.claim_id] = pending_wakes
            if scheduler_claim is not None:
                self.restart_scheduler_claim[claim.claim_id] = scheduler_claim
            self.owner._commit_revision += 1
            stopping = self.owner.stopping or self.draining or self.owner._restart_handoff_approved
        if stopping:
            interrupt_by_name(conversation_claim_interrupt_name(claim.claim_id))
            raise InterruptedError('Gateway正在停止本次后台执行片')

    # LLM: 仅在原claim finally之后逐账核收；先前已结片可退出观察，后继领取同路径不抹掉未结责任。
    # 函数用途: 在文件被下一片合法复用之前收回已确认结束的原claim引用。
    def release_claim(self, claim):
        try:
            settled = not self._claim_blocker(claim)
        except Exception:
            settled = False
        if settled:
            with self.owner.lock:
                self.claims = [item for item in self.claims if item is not claim]
                self.restart_wake.pop(claim.claim_id, None)
                self.restart_scheduler_claim.pop(claim.claim_id, None)
                self.owner._commit_revision += 1

    # LLM: 无锁跨中断回调；仅冻结原claim列表，迟到bind会自己消费同一个停止事实。
    # 函数用途: 中断本片已经登记的准确claim，不发任务级取消。
    def interrupt(self):
        with self.owner.lock:
            self.draining = True
            claims = tuple(self.claims)
        for claim in claims:
            interrupt_by_name(conversation_claim_interrupt_name(claim.claim_id))

    # LLM: 只读原repo零等待连接和原claim，不按TTL、自然文案或Future结果猜执行终态。
    # 函数用途: 返回本片仍未结清的客观原因，读失败和身份变化也保留责任。
    def blockers(self):
        if not self.finished:
            return [{'reason': 'background_slice_running', 'ref': self.lane or 'submitted_slice'}]
        with self.owner.lock:
            claims, workers = tuple(self.claims), tuple(self.workers)
            parked = self.restart_parked
        exited = {worker for worker in workers if worker.exited()}
        if exited:
            # 只在退出或未启动证明后释放原观察引用；UNKNOWN claim 留在原片。
            with self.owner.lock:
                retained = [worker for worker in self.workers if worker not in exited]
                self.exited_worker_count += len(self.workers) - len(retained)
                self.workers = retained
        out = [{'reason': 'background_model_worker_unsettled', 'ref': self.lane or 'original_worker'}
               for worker in workers if worker not in exited]
        for claim in claims:
            if parked:
                # 已停放的原领取由最终交接核验检查当前身份和未决操作。
                out.append({"reason": "background_slice_running", "ref": self.lane})
                continue
            try:
                reason = self._claim_blocker(claim)
            except Exception:
                reason = 'background_claim_unreadable'
            if reason:
                out.append({"reason": reason, "ref": claim.claim_id})
        return out

    def checkpoint_candidates(self, runner_start):
        """Called under the existing commit gate. Copy identifiers only; no owner I/O."""
        for claim in self.claims:
            scheduler = self.restart_scheduler_claim.get(claim.claim_id)
            scheduler_ref = None
            if scheduler is not None:
                scheduled, _reader = scheduler
                scheduler_ref = {"run_id": scheduled.run_id, "claim_id": scheduled.claim_id,
                                 "job_id": scheduled.run.get("job_id"),
                                 "claim_epoch": scheduled.run.get("claim_epoch")}
            for wake_id, _reader in self.restart_wake.get(claim.claim_id, ()):
                storage = claim.claims.storage
                yield {
                    "thread_id": claim.thread_id, "claim_id": claim.claim_id,
                    "claim_scope_id": claim.claim_scope_id or claim.thread_id,
                    "owner_home": str(storage.resolve_compact_root().parent),
                    "conversation_root": str(storage.root), "runner_start_time": runner_start,
                    "pending_wake": wake_id, "scheduler_claim": scheduler_ref,
                    "commit_unsettled": bool(self.commit_depth),
                }

    def restart_resume_refs(self, *, deadline, runner_start, blockers):
        """核同一领取、当前执行账和未消费唤醒；复制已有恢复引用，不补写来源。"""
        from ..scheduler.repository import SchedulerStateError

        with self.owner.lock:
            claims = tuple(self.claims)
            wakes = self.restart_wake.copy()
            scheduler_claims = self.restart_scheduler_claim.copy()
            finished = self.finished
        if finished or not claims or self.lane is None:
            return []
        refs = []
        for claim in claims:
            readers = wakes.get(claim.claim_id)
            if not readers:
                return []
            identity = {
                "lane": self.lane, "claim_id": claim.claim_id, "thread_id": claim.thread_id,
                "claim_scope_id": claim.claim_scope_id or claim.thread_id,
                "runner_start_time": runner_start, "resume": True,
            }
            scope = nullcontext() if deadline is None else gateway_terminal_cleanup_scope(deadline=deadline)
            try:
                with scope:
                    row = claim.claims.load(claim.thread_id, claim_scope_id=claim.claim_scope_id)
                if (row.get("load_error") or row.get("schema_version") != "background_run_claim.v1"
                        or row.get("claim_id") != claim.claim_id or row.get("thread_id") != claim.thread_id
                        or row.get("status") != "running" or row.get("cancel_requested")):
                    return []
                runner = row.get("owner_process")
                if not isinstance(runner, dict) or runner.get("pid") != os.getpid():
                    return []
                binding = row.get("runtime_authority")
                task_id = str(row.get("task_id") or "")
                generation = self._restart_attempt_generation(claim, binding, task_id, runner_start)
                if binding is not None and generation is None:
                    return []
                storage = claim.claims.storage
                identity.update(
                    task_id=task_id, claim_owner_process=runner,
                    owner_home=str(storage.resolve_compact_root().parent.resolve()),
                    conversation_root=str(storage.root.resolve()),
                    runtime_authority=binding, attempt_generation=generation,
                )
            except (OSError, DataCorruptionError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                blockers.append(_unverified_wake({**identity, "pending_wake": readers[0][0]}, exc))
                return []

            scheduler_claim = scheduler_claims.get(claim.claim_id)
            for wake_id, reader in readers:
                ref = {**identity, "pending_wake": wake_id, "scheduler_claim": None}
                try:
                    wake = _restart_pending_wake(ref, reader, deadline)
                    if wake is None:
                        blockers.append(_unverified_wake(ref))
                        return []
                    ref["wake_task_id"] = str(wake.root_task_id or "")
                    ref["reason"] = wake.reason
                    if wake.reason == "scheduled_job_due":
                        scheduler_proof = _restart_scheduler_proof(
                            scheduler_claim, wake, runner_start, binding, deadline,
                        )
                        if scheduler_proof is None:
                            blockers.append(_unverified_wake(ref, reason="background_restart_scheduler_unverified"))
                            return []
                        ref["scheduler_claim"] = scheduler_proof
                except SchedulerStateError as exc:
                    blockers.append(_unverified_wake(ref, exc, reason="background_restart_scheduler_unverified",
                                                     error_code=exc.error_code))
                    return []
                except (OSError, DataCorruptionError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                    blockers.append(_unverified_wake(ref, exc))
                    return []
                refs.append(_RestartWakeProof(ref, reader, claim, self, scheduler_claim))
        return refs

    def _restart_attempt_generation(self, claim, binding, task_id, runner_start):
        if (not isinstance(self.repo, RuntimeRepository) or not isinstance(binding, dict)
                or binding.get("schema_version") != "conversation_claim_execution.v1"
                or binding.get("claim_id") != claim.claim_id or not binding.get("attempt_id")
                or not binding.get("agent_run_id") or not runner_start):
            return None
        repo = RuntimeRepository(self.repo.db_path, read_only=True, existing_only=True)
        attempt = repo.get_attempt(binding["attempt_id"])
        run = repo.get_agent_run(binding["agent_run_id"])
        task_run = repo.get_task_run(run["task_run_id"]) if run is not None else None
        if (attempt is None or run is None or task_run is None
                or attempt["agent_run_id"] != binding["agent_run_id"]
                or run["run_id"] != binding.get("run_id") or run["parent_agent_run_id"] or run["role"] != "main"
                or task_run["task_id"] != binding.get("task_id")
                or (task_id and task_id != binding.get("task_id"))
                or run["current_attempt_id"] != binding["attempt_id"]
                or run["current_attempt_generation"] != attempt["attempt_generation"]
                or run["status"] not in RUN_STATUS_LEGACY_CREATED | {"cancelled"}
                or attempt["status"] not in {"running", "created", "cancelled"}):
            return None
        owner = json.loads(attempt["metadata_json"])
        if (not isinstance(owner, dict) or owner.get("runner_pid") != os.getpid()
                or start_time_relation(owner.get("runner_start_time"), runner_start) != "same"
                or repo.unsettled_attempt_operations(binding["attempt_id"])
                or repo.attempt_has_uncertain_operation_effects(binding["attempt_id"])):
            return None
        return int(attempt["attempt_generation"]) or None

    # LLM: 原claim必须仍是同一领取号且已由原finally结束；已发布authority才按准确attempt核原终态/操作/锁。
    # 函数用途: 核对原片的持久收尾，不创建attempt、不清理任何锁或来源。
    def _claim_blocker(self, claim):
        row = claim.claims.load(claim.thread_id, claim_scope_id=claim.claim_scope_id)
        if (row.get('load_error') or row.get('schema_version') != 'background_run_claim.v1'
                or row.get('claim_id') != claim.claim_id or row.get('thread_id') != claim.thread_id):
            return 'background_claim_identity_unconfirmed'
        if row.get('status') not in {'finished','failed','cancelled'}:
            return 'background_claim_unsettled'
        binding = row.get('runtime_authority')
        if binding is None:
            return ''
        if (not isinstance(binding, dict) or binding.get('claim_id') != claim.claim_id
                or binding.get('schema_version') != 'conversation_claim_execution.v1'
                or not binding.get('attempt_id') or not binding.get('agent_run_id')
                or not isinstance(self.repo, RuntimeRepository)):
            return 'background_attempt_identity_unconfirmed'
        repo = RuntimeRepository(self.repo.db_path, read_only=True, existing_only=True)
        attempt = repo.get_attempt(binding['attempt_id'])
        run = repo.get_agent_run(binding['agent_run_id'])
        task_run = repo.get_task_run(run['task_run_id']) if run is not None else None
        if (attempt is None or run is None or task_run is None
                or task_run['task_id'] != binding.get('task_id')
                or attempt['agent_run_id'] != binding['agent_run_id']
                or run['current_attempt_id'] != binding['attempt_id']
                or run['run_id'] != binding.get('run_id')):
            return 'background_attempt_identity_unconfirmed'
        if (not attempt_status_is_terminal(attempt['status']) or attempt['status'] == ATTEMPT_STATUS_UNKNOWN
                or not attempt['ended_at']
                or run['status'] not in RUN_STATUS_LEGACY_CREATED | AGENT_RUN_TERMINAL_STATUSES
                or task_run['status'] not in RUN_STATUS_LEGACY_CREATED | AGENT_RUN_TERMINAL_STATUSES):
            return 'background_attempt_unsettled'
        if (repo.unsettled_attempt_operations(binding['attempt_id'])
                or repo.attempt_has_uncertain_operation_effects(binding['attempt_id'])):
            return 'background_operation_unsettled'
        if repo.get_agent_run_exec_lock(binding['agent_run_id']) is not None:
            return 'background_execution_lock_present'
        return ''


# LLM: 一个context只持同一原supervisor引用和在途观察，默认构造无I/O；不可据此授执行、清UNKNOWN或取消业务。
# 类用途: 在调度线程和宿主cleanup之间传递早停事实与有界退出结果。
@dataclass(frozen=True)
class _RestartWakeProof:
    ref: dict
    reader: Callable
    claim: object
    item: BackgroundSlice
    scheduler_claim: tuple[object, Callable] | None


def _restart_pending_wake(ref, reader, deadline):
    wake_id = ref["pending_wake"]
    wake = reader(wake_id) if deadline is None else reader(wake_id, deadline=deadline)
    if (not isinstance(wake, WakeSignal) or wake.wake_signal_id != wake_id
            or wake.thread_id != ref["thread_id"]
            or ("wake_task_id" in ref and str(wake.root_task_id or "") != ref["wake_task_id"])
            or ("reason" in ref and wake.reason != ref["reason"])
            or wake.status != "pending" or wake.handled_at):
        return None
    return wake


def _restart_scheduler_proof(scheduler_claim, wake, runner_start, binding, deadline):
    if scheduler_claim is None or not runner_start:
        return None
    claim, reader = scheduler_claim
    if (claim.run_id != wake.root_task_id or claim.run_id != wake.metadata.get("scheduler_run_id")
            or claim.run.get("job_id") != wake.metadata.get("scheduler_job_id")):
        return None
    row = reader(claim.run_id, deadline=deadline)
    if (row is None or row.get("status") not in {"claimed", "running"}
            or (row["status"] == "running" and (
                binding is None or row.get("execution_target") is not None or not row.get("use_llm", True)))
            or row.get("claim_id") != claim.claim_id or row.get("claim_epoch") != claim.run.get("claim_epoch")
            or row.get("job_id") != claim.run.get("job_id") or row.get("thread_id") != wake.thread_id
            or row.get("wake_signal_id") != wake.wake_signal_id or row.get("runner_pid") != os.getpid()
            or start_time_relation(row.get("runner_start_time"), runner_start) != "same"):
        return None
    return {"run_id": claim.run_id, "claim_id": claim.claim_id,
            "claim_epoch": row["claim_epoch"], "job_id": row["job_id"]}


def _wake_proof_key(ref):
    return ref["lane"], ref["claim_id"], ref["pending_wake"]


def _unverified_wake(ref, exc=None, *, reason="background_restart_wake_unverified", error_code=None):
    return {"reason": "background_restart_wake_deadline" if isinstance(exc, GatewayLockDeadlineExpired) else reason,
            "ref": ref.get("lane"), "claim_id": ref.get("claim_id"), "pending_wake": ref.get("pending_wake"),
            **({"error_type": type(exc).__name__} if exc is not None else {}),
            **({"error_code": error_code} if error_code is not None else {})}


def _lane_ref(lane):
    if isinstance(lane, tuple) and len(lane) == 2:
        # JSON 编码避免 owner 或 thread 中的分隔符产生身份冲突。
        return json.dumps([str(part) for part in lane], ensure_ascii=False, separators=(",", ":"))
    return None


def check_maintenance_admission():
    """在可丢弃的规划边界让出执行权。已开始的事务不在这里中断。"""
    item = _CURRENT.get()
    control = item.owner if item is not None else _COMMIT_CONTROL.get()
    if control is None:
        return
    from ..gateway_parts.restart_service import restart_draining

    if not control.admit_maintenance_stage() or restart_draining():
        raise BackgroundAdmissionClosed("网关正在排空，未提交的维护将在下次扫描时继续。")


def _queued_future(future):
    from concurrent.futures import Future

    # Future 尚未启动，且本代 pause 已封住观察入口。原扫描从未消费这些候选的持久来源。
    return isinstance(future, Future) and not future.running() and not future.done()


def _curator_restart_lease(store, process_identity):
    from ..memory_store.curator_state import MemoryCuratorStateStore

    if not isinstance(store, MemoryCuratorStateStore) or not process_identity:
        return None
    # 只读取原原子快照与隔离标记。不可为了观察等待正在提交的 JSON 锁或改变租约。
    state = store.restart_lease_snapshot()
    lease = state.active_lease
    reason = lease.get("reason")
    generation = lease.get("reason_generation")
    if (lease.get("process_identity") != process_identity or lease.get("phase") != "executing"
            or lease.get("purpose") not in (None, "extract") or not lease.get("lease_id") or not lease.get("run_id")
            or not isinstance(generation, int) or generation <= 0 or reason not in state.pending_reasons
            or state.pending_reason_generations.get(reason, 0) < generation):
        return None
    return {'curator_lease_id': lease["lease_id"], 'curator_run_id': lease["run_id"], 'pending_generation': generation}


class BackgroundShutdown:
    # LLM: 不启动线程/计时器；deadline只在原停止入口第一次采样，重复shutdown不能增加预算。
    # 函数用途: 建立一个Gateway代次的进程内停止交接。
    def __init__(self):
        self.lock = threading.RLock()
        self.stopping = False
        self.restart_paused = False
        self.deadline = 0.0
        self._host_deadline: float | None = None
        self.supervisor = None
        self.slices = set()
        self._finished_rechecks = OrderedDict()
        self._committing: dict[object, str] = {}
        self._commit_revision = 0
        self._curator_stores: dict[str, object] = {}
        self._deferred_curator_closeouts = {}
        self._restart_handoff_lanes = set()
        self._restart_wake_proofs = {}
        self._restart_handoff_approved = False
        self._restart_deadline: float | None = None
        self._update_checkpoint = False
        self._update_commit_refs: list[tuple[BackgroundSlice, list[dict]]] = []

    @contextmanager
    def commit_scope(self):
        """绑定同一 Gateway 代次，方便非执行片的维护提交使用同一准入。"""
        token = _COMMIT_CONTROL.set(self)
        try:
            yield
        finally:
            _COMMIT_CONTROL.reset(token)

    # LLM: 只读进程内活跃后台执行片计数；不访问数据库或磁盘，供安全重启turn_wait统计在途后台回合。
    # 函数用途: 返回当前正在执行、尚未结束的后台会话/定时任务执行片数量。
    def active_slice_count(self) -> int:
        with self.lock:
            return len(self._curator_stores) + sum(1 for item in self.slices if not item.finished)

    # LLM: 原后台loop只能绑定其自己创建的同一supervisor，不能换成另一个对象抹掉责任。
    # 函数用途: 保存已存在的调度器引用，供cleanup读取其原future集合。
    def bind(self, supervisor):
        with self.lock:
            if self.supervisor is not None and self.supervisor is not supervisor:
                raise RuntimeError('后台停止控制不能更换调度器')
            self.supervisor = supervisor

    # LLM: 先关闭新片准入再在锁外通知准确claim，未绑定claim的job之后仍看到stopping。
    # 函数用途: 开始有界后台收尾，保留所有持久业务来源。
    def stop(self):
        with self.lock:
            if self.stopping and self._update_checkpoint:
                return
            if not self.stopping:
                self.stopping = True
                wait = _RESTART_SLICE_EXIT_WAIT_SECONDS if self._restart_handoff_approved else SHUTDOWN_WAIT_SECONDS
                self.deadline = time.monotonic() + wait
                if self._restart_deadline is not None:
                    self.deadline = min(self.deadline, self._restart_deadline)
            slices = tuple(self.slices)
            for item in slices:
                if item.lane in self._restart_handoff_lanes:
                    item.restart_parked = True
        for item in slices:
            item.interrupt()

    def checkpoint_for_update(self, *, deadline):
        """Freeze the same admission gate, not a second durable work queue.

        A slice already in its commit section keeps responsibility for settling it;
        its candidate is never permission to repeat an effect. The successor must
        still verify every owner, original wake, claim, attempt and scheduler epoch.
        """
        runner_start = process_start_time(os.getpid())
        with self.lock:
            if self.stopping:
                raise RuntimeError("background shutdown already started")
            self.restart_paused = self._update_checkpoint = True
            self._restart_deadline = deadline
            refs = []
            for item in self.slices:
                if item.finished:
                    continue
                candidates = list(item.checkpoint_candidates(runner_start))
                if not candidates:
                    # 调度器可能刚领取但还没绑定会话。没有交接引用时原片必须自行归还领取。
                    continue
                refs.extend(candidates)
                if item.commit_depth:
                    self._update_commit_refs.append((item, candidates))
                else:
                    item.restart_parked = True
            self._restart_handoff_approved = True
            return refs

    def finalize_update_commits(self):
        """只复核冻结时正在提交的原片；不重采已释放或迟到的领取，不再等待。"""
        with self.lock:
            for item, candidates in self._update_commit_refs:
                if not item.commit_depth:
                    for ref in candidates:
                        ref["commit_unsettled"] = False
            self._update_commit_refs.clear()

    def pause_for_restart(self, *, deadline=None, cleanup_deadline=None, stop_requested=lambda: False):
        """关闭新片准入，给原工作自然收尾时间；可逆阶段不发送中断。"""
        with self.lock:
            if self.stopping:
                return [{'reason': 'background_shutdown_started', 'ref': 'original_owner'}]
            self.restart_paused = True
            self._restart_deadline = cleanup_deadline if cleanup_deadline is not None else deadline
        local_deadline = deadline if deadline is not None else time.monotonic() + SHUTDOWN_WAIT_SECONDS
        while True:
            with gateway_terminal_cleanup_scope(deadline=local_deadline):
                blockers = self.blockers()
            if not blockers:
                return []
            remaining = local_deadline - time.monotonic()
            if remaining <= 0 or stop_requested():
                if deadline is None:
                    self.resume_after_restart_cancel()
                return blockers
            time.sleep(min(.01, remaining))

    def admit_maintenance_stage(self):
        """关闭后仅允许进入前持有的原阶段收尾。"""
        with self.lock:
            return not (self.stopping or self.restart_paused)

    @contextmanager
    def observe_curator(self, key, state_store):
        """登记确切的记忆事务阶段；以后才准备的 Skill 或反馈阶段不继承此证明。"""
        ref = str(key)
        with self.lock:
            if self.stopping or self.restart_paused:
                raise InterruptedError("Gateway 已停止接纳记忆整理阶段")
            self._curator_stores[ref] = state_store
        token = _CURATOR_SLICE.set((ref, state_store))
        try:
            with self.commit_scope():
                self._replay_curator_closeout(getattr(state_store, "path", None))
                yield
        finally:
            _CURATOR_SLICE.reset(token)
            with self.lock:
                self._curator_stores.pop(ref, None)

    @property
    def update_deadline(self) -> float | None:
        """仅显式更新停机限制原本独立的各维护线程等待。"""
        with self.lock:
            return self._restart_deadline if self._update_checkpoint else None

    def restart_cleanup_wait(self, maximum):
        """收尾仍消费原绝对期限；普通停止沿原局部预算。"""
        with self.lock:
            deadline = self._restart_deadline
        return maximum if deadline is None else min(maximum, max(0.0, deadline - time.monotonic()))

    def natural_stop_resume_refs(self, blockers, process_identity):
        """普通停止只能留下本代可重取的提取租约，以及明确属于这些租约的模型调用。"""
        from ..backends.bounded_call import bounded_call_drain_snapshot

        lanes, calls = set(), set()
        for row in blockers:
            if row["reason"] == "background_curator_future_unsettled":
                lanes.add(row["ref"])
            elif row["reason"] == "bounded_call_retained" and row.get("purpose") == "model":
                calls.add(row["ref"])
            else:
                return []
        with self.lock:
            if not lanes or not self.stopping or self._committing or self._restart_handoff_approved:
                return []
            revision = self._commit_revision
            stores = {lane: self._curator_stores.get(lane) for lane in lanes}
        proofs = []
        for lane, store in stores.items():
            proof = _curator_restart_lease(store, process_identity)
            if not proof:
                return []
            proofs.append({"lane": lane, "curator": True, "resume": True, **proof})
        leases = {proof["curator_lease_id"] for proof in proofs}
        for call in bounded_call_drain_snapshot():
            if call.resumable_model_lease() not in leases:
                return []
            calls.discard(call.call_id)
        with self.lock:
            if (calls or self._committing or self._commit_revision != revision
                    or any(self._curator_stores.get(key) is not store for key, store in stores.items())):
                return []
        return proofs

    def prepare_restart_resume(self, blockers, *, process_identity=None, deadline=None):
        """逐项核可续原片、已登记的记忆事务与尚未开始的原队列。"""
        reasons = {"background_slice_running", "background_future_unsettled", "background_curator_future_unsettled"}
        if not blockers or any(row['reason'] not in reasons for row in blockers):
            return []
        lanes = {row['ref'] for row in blockers if row['reason'] != 'background_curator_future_unsettled'}
        curators = {row['ref'] for row in blockers if row['reason'] == 'background_curator_future_unsettled'}
        with self.lock:
            slices = tuple(item for item in self.slices if item.lane in lanes)
            stores = self._curator_stores.copy()
            supervisor = self.supervisor
            revision = self._commit_revision
            deadline = self._restart_deadline if deadline is None else deadline
            if self._committing or self.stopping:
                return []
        runner_start = process_start_time(os.getpid()) if slices else None
        wake_proofs = [proof for item in slices for proof in item.restart_resume_refs(
            deadline=deadline, runner_start=runner_start, blockers=blockers,
        )]
        proofs = [proof.ref for proof in wake_proofs]
        active_lanes = {item.lane for item in slices}
        queued_lanes = lanes - active_lanes
        for key, future in getattr(supervisor, '_inflight', {}).copy().items():
            lane = _lane_ref(key)
            if lane in queued_lanes and _queued_future(future):
                proofs.append({'lane': lane, 'resume': True, 'reselect_lane': True})
        if {ref['lane'] for ref in proofs} != lanes:
            return []
        curator_futures = {str(key): future for key, future in getattr(supervisor, '_curator_inflight', {}).copy().items()}
        for ref in curators:
            proof = _curator_restart_lease(stores.get(ref), process_identity)
            if proof is None and _queued_future(curator_futures.get(ref)):
                proof = {'reselect_lane': True}
            if proof is None:
                return []
            proofs.append({'lane': ref, 'resume': True, 'curator': True, **proof})
        with self.lock:
            if self.stopping or self._committing or self._commit_revision != revision:
                return []
            self._restart_handoff_lanes = active_lanes
            self._restart_wake_proofs = {_wake_proof_key(proof.ref): proof for proof in wake_proofs}
            self._restart_handoff_approved = True
        return proofs

    def verify_restart_resume(self, refs, *, deadline=None):
        """关闭提交门后，用原 reader 复核原 wake 和已发表的执行身份。"""
        from ..scheduler.repository import SchedulerStateError

        with self.lock:
            proofs = self._restart_wake_proofs.copy()
            deadline = self._restart_deadline if deadline is None else deadline
        blockers = []
        for ref in refs:
            if not ref.get("pending_wake"):
                continue
            proof = proofs.get((ref.get("lane"), ref.get("claim_id"), ref["pending_wake"]))
            if proof is None or proof.ref != ref:
                blockers.append(_unverified_wake(ref))
                continue
            try:
                self._verify_restart_wake(proof, deadline, blockers)
            except SchedulerStateError as exc:
                blockers.append(_unverified_wake(ref, exc, reason="background_restart_scheduler_unverified",
                                                 error_code=exc.error_code))
            except (OSError, DataCorruptionError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                blockers.append(_unverified_wake(ref, exc))
        return blockers

    def _verify_restart_wake(self, proof, deadline, blockers):
        ref = proof.ref
        wake = _restart_pending_wake(ref, proof.reader, deadline)
        if wake is None:
            blockers.append(_unverified_wake(ref))
            return
        scope = nullcontext() if deadline is None else gateway_terminal_cleanup_scope(deadline=deadline)
        with scope:
            row = proof.claim.claims.load(ref["thread_id"], claim_scope_id=ref["claim_scope_id"])
        binding = row.get("runtime_authority")
        if (row.get("load_error") or row.get("schema_version") != "background_run_claim.v1"
                or row.get("claim_id") != ref["claim_id"] or row.get("thread_id") != ref["thread_id"]
                or row.get("owner_process") != ref["claim_owner_process"] or row.get("cancel_requested")
                or row.get("status") not in {"running", "cancelled"} or binding != ref["runtime_authority"]
                or (binding is not None and proof.item._restart_attempt_generation(
                    proof.claim, binding, ref["task_id"], ref["runner_start_time"],
                ) != ref["attempt_generation"])):
            blockers.append(_unverified_wake(ref, reason="background_restart_claim_unverified"))
            return
        if ref["scheduler_claim"] is not None and _restart_scheduler_proof(
            proof.scheduler_claim, wake, ref["runner_start_time"], binding, deadline,
        ) != ref["scheduler_claim"]:
            blockers.append(_unverified_wake(ref, reason="background_restart_scheduler_unverified"))

    def resume_after_restart_cancel(self):
        """复原新片准入，保留原业务执行和持久来源。"""
        with self.lock:
            self.restart_paused = False
            self._restart_handoff_lanes.clear()
            self._restart_wake_proofs.clear()
            self._restart_handoff_approved = False
            self._restart_deadline = None
            pending = tuple(self._deferred_curator_closeouts)
        for path in pending:
            self._replay_curator_closeout(path)

    def _replay_curator_closeout(self, path):
        # 取消与下一拍可能同时到达。只取走一次，且在放锁前登记，避免第二次交接跨过结算。
        with self.lock:
            if self.stopping or self.restart_paused or self._restart_handoff_approved:
                return
            pending = self._deferred_curator_closeouts.pop(path, None)
            if pending is None:
                return
            token = object()
            self._committing[token] = "memory_curator"
            self._commit_revision += 1
        store, lease_id, operation = pending
        try:
            if store.restart_lease_snapshot().active_lease.get("lease_id") == lease_id:
                operation()
        except Exception as exc:
            with self.lock:
                self._deferred_curator_closeouts.setdefault(path, pending)
            logging.getLogger(__name__).warning(
                "CURATOR_CLOSEOUT_DEFERRED error_type=%s effect_outcome=unknown next_action=retry_same_lease",
                type(exc).__name__,
            )
        finally:
            with self.lock:
                del self._committing[token]

    # LLM: ContextVar只跟随原job与其copy_context；finally不改执行账，只移除已核清观察，未知继续保留。
    # 函数用途: 在原后台工作函数外包住本片控制，阻止停止后的新claim开始。
    @contextmanager
    def observe(self, repo, *, lane=None):
        with self.lock:
            previous = [self._finished_rechecks.popitem(last=False)[0]
                        for _ in range(min(_FINISHED_RECHECK_LIMIT, len(self._finished_rechecks)))]
        try:
            for prior in previous:
                self._recheck_finished(prior)
        finally:
            # 某片读取抛错也不能让本批尚未核验的责任脱离后继公平复核。
            with self.lock:
                for prior in previous:
                    if prior in self.slices and prior not in self._finished_rechecks:
                        self._finished_rechecks[prior] = None
        item = BackgroundSlice(self, repo, lane=_lane_ref(lane))
        with self.lock:
            if self.stopping or self.restart_paused:
                raise InterruptedError('Gateway已停止接纳后台执行片')
            self.slices.add(item)
        token = _CURRENT.set(item)
        try:
            yield
        finally:
            _CURRENT.reset(token)
            with self.lock:
                item.finished = True
                self._commit_revision += 1
            self._recheck_finished(item)

    def _recheck_finished(self, item):
        """锁外核原证据；失败/UNKNOWN 放回队尾，不建立第二份执行权威。"""
        settled = False
        try:
            settled = not item.blockers()
        finally:
            with self.lock:
                if settled:
                    self.slices.discard(item)
                    self._finished_rechecks.pop(item, None)
                elif item in self.slices:
                    self._finished_rechecks[item] = None

    # LLM: future只是原提交责任之一；原claim/attempt和模型worker也必须核收。轮询不启动新执行或重试业务。
    # 函数用途: 在第一次停止的绝对期限内等待原工作返回，超时保留准确阻塞。
    def wait(self, *, deadline: float | None = None):
        with self.lock:
            # 调度循环的局部等待结束后，宿主还可用本次普通停机的剩余预算核收原片。
            # 只接受首次绝对期限，重复清理不能续期，也不能放宽计划交接的上限。
            cutoff = self.deadline
            if deadline is not None:
                if self.stopping and self._restart_deadline is None and not self._restart_handoff_approved:
                    if self._host_deadline is None:
                        self._host_deadline = deadline
                    cutoff = self._host_deadline
                if self._update_checkpoint:
                    cutoff = self._restart_deadline
                cutoff = min(cutoff, deadline)
            scoped = deadline is not None or self._restart_deadline is not None
        scope = gateway_terminal_cleanup_scope(deadline=cutoff) if scoped else nullcontext()
        with scope:
            # Parked work already has a durable source. Only a commit that had
            # entered before the freeze may need the remaining host budget.
            if self._update_checkpoint:
                while True:
                    with self.lock:
                        committing = bool(self._committing)
                    remaining = cutoff - time.monotonic()
                    if not committing or remaining <= 0:
                        return self.blockers()
                    time.sleep(min(.01, remaining))
            while blockers := self.blockers():
                remaining = cutoff - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(.01, remaining))
            return blockers

    # LLM: 仅消费原supervisor的future和本片原观察；不把未开始future取消当运行中job物理退出证明。
    # 函数用途: 为cleanup生成无正文的后台未结清清单。
    def blockers(self):
        with self.lock:
            supervisor, slices = self.supervisor, tuple(self.slices)
            commits = tuple(self._committing.values())
        futures = getattr(supervisor, '_inflight', {}).copy()
        curators = getattr(supervisor, '_curator_inflight', {}).copy()
        out = [{'reason': 'background_future_unsettled', 'ref': _lane_ref(lane) or 'original_future'}
               for lane, future in futures.items() if not future.done()]
        out.extend({'reason': 'background_curator_future_unsettled', 'ref': str(key)}
                   for key, future in curators.items() if not future.done())
        out.extend({'reason': 'background_commit_in_flight', 'ref': owner,
                    **({"side_effect_state": "unknown"} if self._update_checkpoint else {})} for owner in commits)
        for item in slices:
            if self._update_checkpoint:
                # Per-claim reads, including potentially busy RuntimeDBs, belong to
                # successor verification. Never pay one lock timeout per owner here.
                if not item.finished or item.claims or item.workers:
                    out.append({"reason": "background_checkpoint_pending", "ref": item.lane or "submitted_slice"})
            else:
                out.extend(item.blockers())
        return out


# LLM: 只在真实 claim 已登记中断名后通知宿主观察者。
# 函数用途: 把当前领取的原句柄交给这一片已存在的宿主停止观察。
def observe_background_claim(claim, *, pending_wakes=(), scheduler_claim=None):
    item = _CURRENT.get()
    if item is not None:
        item.bind_claim(claim, pending_wakes=pending_wakes, scheduler_claim=scheduler_claim)


# LLM: 有/无后台片均沿同一原观察启动；准备失败或原生非启动证明才调用一次准确释放回调，未知启动保留且原异常重抛。
# 函数用途: 记录真实模型 worker 责任，只释放已经证明不存在的 worker 保留权。
def start_background_model_worker(worker, *, on_proven_not_started=None):
    observation = None
    prepared = False
    try:
        item = _CURRENT.get()
        observation = _ThreadExitObservation(worker)
        if item is not None:
            with item.owner.lock:
                item.workers.append(observation)
        prepared = True
        observation.start()
    except BaseException:
        if on_proven_not_started is not None and (not prepared or observation.proven_not_started()):
            try:
                on_proven_not_started()
            except BaseException:
                # 释放失败仍须保留原始启动异常；未释放的原 token 继续构成阻塞。
                pass
        raise


class _RegisteredModelWorkObservation(WorkItemObservation):
    __slots__ = ()

    def exited(self) -> bool:
        # 登记之后、进入 start 之前，预备项也已经是本片的关停责任。
        if not self.attempted:
            return self.proven_not_started()
        return super().exited()


def start_background_model_work_item(
    handle: WorkItemHandle,
    *,
    on_proven_not_started: Callable[[], None] | None = None,
) -> None:
    """预备项先登记关停责任，再交给可执行它的线程。"""
    observation = None
    try:
        item = _CURRENT.get()
        observation = _RegisteredModelWorkObservation(handle)
        if item is not None:
            with item.owner.lock:
                item.workers.append(observation)
        observation.start()
    except BaseException:
        if observation is None or not observation.attempted:
            handle.cancel_if_not_started()
        if on_proven_not_started is not None and handle.proven_not_started():
            try:
                on_proven_not_started()
            except BaseException:
                # 保留原始启动异常，未能释放的保留权仍由关停流程核收。
                pass
        raise


# LLM: 必须在原_finish_slice之后；失败/未结不移除原观察，不根据任务正文或TTL补终态。
# 函数用途: 通知当前宿主片核收刚完成finally的原claim。
def finish_background_claim(claim):
    item = _CURRENT.get()
    if item is not None:
        item.release_claim(claim)


# LLM: 全进程原模型/有界调用registry只读快照保物理retention；不能以逻辑failed清空worker责任。
# 函数用途: 汇总尚未退出的本进程模型或取消清理，不读取独立采集进程或发停止信号。
def model_shutdown_blockers():
    from ..backends.bounded_call import bounded_call_drain_snapshot
    from ..contracts.model_call_ledger import model_call_drain_snapshot

    rows = [{'reason':'model_call_retained', 'ref':record.call_id}
            for _ledger, record, _retained in model_call_drain_snapshot()]
    rows.extend({'reason':'bounded_call_retained', 'ref':call.call_id, 'purpose':call.purpose}
                for call in bounded_call_drain_snapshot())
    return rows


# LLM: 原job每次重新领取前都消费同一早停事实；不能先写一个新claim再把它取消冒充零接纳。
# 函数用途: 在停止后阻止同tick继续领取后继业务片，未观察调用保持原行为。
def check_background_admission():
    item = _CURRENT.get()
    if item is not None and (item.owner.stopping or item.owner.restart_paused or item.draining):
        raise BackgroundAdmissionClosed('Gateway已停止接纳新的后台claim')


def current_slice_stopping() -> bool:
    item = _CURRENT.get()
    if item is None:
        return False
    with item.owner.lock:
        return item.owner.stopping or item.draining


def current_slice_restart_parked() -> bool:
    """只读取原宿主片的park事实，不解析模型回执或中断文案。"""
    item = _CURRENT.get()
    if item is None:
        return False
    with item.owner.lock:
        return item.restart_parked or item.lane in item.owner._restart_handoff_lanes
