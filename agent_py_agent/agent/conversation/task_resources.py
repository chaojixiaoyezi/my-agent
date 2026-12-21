# LLM: 调用方在原 task/creation 锁内关闭执行权并固定整树资源；清理只消费 batch，本模块不取 Goal/Gateway 锁。
# 模块用途: 为 Gateway 和本地控制提供共用的任务资源停止接线，不把访问范围当执行归属或扫描整个会话。
from __future__ import annotations

import sqlite3
import time
from collections.abc import Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass
from functools import partial
from itertools import islice
from pathlib import Path

from ..common.json_io import locked_json_path
from ..io.sqlite_pool import open_budgeted_sqlite
from ..runtime_db.repository import RuntimeRepository
from ..runtime_db.run_cancellation import (
    RuntimeCancellationConflict,
    RuntimeCancellationTarget,
    cancel_runtime_run,
)
from ..scheduler.watchdog import (
    EVIDENCE_DB_WAIT_SECONDS,
    EVIDENCE_LIMIT_COUNT,
    HARD_CAP_SECONDS,
    STALL_WINDOW_SECONDS,
)
from ..subagents.cancellation import (
    FrozenSubagentStops,
    cleanup_subagent_stops,
    deferrable_stop_error,
    recorded_host_state,
    round_child_liveness,
)
from ..tooling import process_resource_stop as process_resources
from ..tooling.process_resource_stop import FrozenProcessStop
from ..tooling.process_scope import ProcessExecutionScope


# LLM: 主和子资源来自同一控制事务；不携带重扫回调，失败与已提交清单必须一起交接。
# 类用途: 将原任务整棵树的资源固定下来，供 Gateway 或本地后台清理使用。
@dataclass(frozen=True)
class FrozenTaskResources:
    main: FrozenProcessStop | None
    children: FrozenSubagentStops

    # LLM: 只报告冻结阶段是否完整，不能替代进程退出核对。
    # 函数用途: 让控制应答保留主资源或孩子准备失败。
    @property
    def unconfirmed(self) -> bool:
        return self.children.unconfirmed or bool(self.main and (
            self.main.background_freeze_error or self.main.pty_request_error
        ))

    # LLM: 去掉孩子里可重试的待重做步骤后同一份清单即已确认时为真；孩子永久失败、主或孩子的资源冻结错误（以及
    #   unconfirmed 今后新增的任何原因）都让它为假。只说明准备阶段，重做是否成功仍由清理结果与退出证明决定。
    # 函数用途: 区分"未确认只因待锁外重做"与永久的准备失败。
    @property
    def only_deferred(self) -> bool:
        children = self.children
        return bool(children.deferred) and not FrozenTaskResources(
            self.main, FrozenSubagentStops(children.stops, children.failed)).unconfirmed


# 主资源由任务锁保护。调用方也可在释放任务锁前先冻结主清单，仍持创建锁时再固定原子树。
def freeze_task_resources(
    agent: object, scope: ProcessExecutionScope | None, request_id: str, *, related_request_ids: tuple[str, ...] = (),
    process_session_ids: frozenset[str] | None = None,
    frozen_main: FrozenProcessStop | None = None,
) -> FrozenTaskResources:
    frozen_at = time.time()
    if scope is not None:
        process_selection = {} if process_session_ids is None else {"session_ids": process_session_ids}
        frozen_main = process_resources.freeze_process_stop(scope, **process_selection)
    try:
        children = agent.prepare_request_subagent_stop(
            request_id, reason="conversation_user_stop", related_request_ids=related_request_ids,
        )
    except Exception as exc:
        from ..runtime_errors import runtime_error_report

        report = {"cancellation_attempted": True, **runtime_error_report(exc, context="task_stop.children")}
        # S1：选择本身遇到可重试准入拒绝时什么也没停；重做选择只纳入首次冻结前已创建的 run。
        children = (FrozenSubagentStops(deferred=(report,), redo=partial(
            agent.prepare_request_subagent_stop, request_id, reason="conversation_user_stop",
            related_request_ids=related_request_ids, created_before=frozen_at,
        )) if deferrable_stop_error(exc) else FrozenSubagentStops(failed=(report,)))
    return FrozenTaskResources(frozen_main, children)


# LLM: 所有锁外执行，只处理给定清单；一项清理异常不抑制其它成员，不查询 agent 或当前树。
#   redo_window_seconds 只由锁外异步清理线程传入，用于重做子代理准备中可重试的步骤；同步调用方保持 0。
# 函数用途: 清理固定的主后台和子代理资源，保留各路已确认与未知结果。
def cleanup_task_resources(batch: FrozenTaskResources, *, redo_window_seconds: float = 0.0) -> dict[str, object]:
    import logging

    main = {"status": "not_selected"}
    try:
        if batch.main is not None:
            main = process_resources.cleanup_process_stop(batch.main)
    except Exception as exc:
        main = {"status": "unknown", "error_type": type(exc).__name__}
        logging.getLogger(__name__).exception("主任务资源清理未确认")
    return {"main": main, "children": cleanup_subagent_stops(batch.children, redo_window_seconds=redo_window_seconds)}


# LLM: None 表示已选持久任务无热请求，允许读唯一 main 行；空 binding 表示热请求尚未发布，不回退猜旧身份。
# 返回时 DB 事务已经释放；调用方仍须写任务停止状态并冻结资源，主链关闭不代表整树已停止。
# 函数用途: 确认主代理原执行轮不能再启动工具，交回同一执行归属供控制入口冻结资源。
def close_main_task_authority(
    repository: object,
    *,
    owner_home: object,
    task_id: str,
    thread_id: str,
    binding: dict | None = None,
) -> ProcessExecutionScope | None:
    if repository is None:
        return None
    row = (
        repository.get_agent_run(str(binding.get("agent_run_id") or ""))
        if binding else repository.main_agent_run_for_task(task_id)
    )
    if row is None and not binding:
        return None
    target = RuntimeCancellationTarget(
        task_id,
        str(binding["run_id"] if binding else row["run_id"]),
        str(binding["agent_run_id"] if binding else row["agent_run_id"]),
        str(binding["attempt_id"] if binding else row["current_attempt_id"]),
    )
    if (binding == {} or row is None or row["role"] != "main"
            or row["parent_agent_run_id"] or binding and binding.get("task_id") != task_id):
        raise RuntimeCancellationConflict(target, "main_binding_conflict")
    cancel_runtime_run(repository, target, reason="conversation_user_stop", source="conversation_control")
    return ProcessExecutionScope(
        owner_home=str(Path(str(owner_home)).expanduser().resolve(strict=False)) if owner_home else "",
        thread_id=thread_id, root_task_id=task_id, run_id=target.run_id,
    )


class PartialEvidence(ValueError):
    """截断、来源换代或无法核验时只推迟复核。"""


@dataclass(frozen=True)
class RoundEvidence:
    cursor: tuple
    claim_id: str
    last_at: float
    wait: bool
    live: bool
    effects: bool
    visited: int
    wait_until: float = 0.
    legacy_live: bool = False
    stream: tuple = ()


def _bounded(rows):
    rows = list(islice(rows, EVIDENCE_LIMIT_COUNT + 1))
    if len(rows) > EVIDENCE_LIMIT_COUNT:
        raise PartialEvidence('round_evidence_page_incomplete')
    return rows


def _stamp(path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return (0, 0, 0)
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def round_runtime_facts(agent, run, children):
    owner = agent.subagents.runtime_db
    runtime = RuntimeRepository(owner.db_path, read_only=True, existing_only=True)
    cursor, last, effects, visited = [], 0., False, 0
    seen = set()
    approval_pending = False
    target = run.get('target_start') or {}
    readonly_op = target.get('operation') if (target.get('phase') == 'started' and
        target.get('epoch') == run.get('claim_epoch') and target.get('effects') == 'read_only') else None
    deadline = time.monotonic() + EVIDENCE_DB_WAIT_SECONDS
    with runtime._runtime_connection(deadline=deadline) as conn:
        conn.execute('BEGIN')
        trees = _bounded(conn.execute('SELECT task_run_id FROM task_runs WHERE task_id=?', (run['run_id'],)))
        for (tree,) in trees:
            event = conn.execute('SELECT seq,created_at FROM runtime_events WHERE task_run_id=? '
                                 'ORDER BY seq DESC LIMIT 1', (tree,)).fetchone()
            if event:
                cursor.append(event[0])
                last = max(last, event[1])
            agents = _bounded(conn.execute('SELECT agent_run_id,run_id,status FROM agent_runs WHERE task_run_id=?',
                                           (tree,)))
            visited += len(agents) + 1 + int(event is not None)
            if visited > EVIDENCE_LIMIT_COUNT:
                raise PartialEvidence('runtime_tree_page_incomplete')
            for key, business_id, status in agents:
                seen.add(business_id)
                # 只读 handler 不进操作账；EXECUTING 前原事务已持久记录 handler_started_at。
                operations = _bounded(conn.execute('''SELECT operation_type,handler_started_at,status,updated_at
                    FROM tool_operations WHERE agent_run_id=? LIMIT ?''',
                    (key, EVIDENCE_LIMIT_COUNT + 1)))
                visited += len(operations)
                for op, started, state, updated in operations:
                    effects |= (bool(started) or state == 'UNKNOWN') and (not readonly_op or op != readonly_op)
                    cursor.extend((op, state, updated))
                # 存量 tombstone 或回收的操作不能被空查询抹掉。高水位由原 attempt 保存。
                attempts = _bounded(conn.execute('SELECT a.status,g.high_water FROM agent_attempts a LEFT JOIN '
                    'attempt_tool_generations g USING(attempt_id) WHERE a.agent_run_id=? LIMIT ?',
                    (key, EVIDENCE_LIMIT_COUNT + 1)))
                visited += len(attempts)
                if visited > EVIDENCE_LIMIT_COUNT:
                    raise PartialEvidence('runtime_operations_page_incomplete')
                effects |= (status == 'unknown' or any(a == 'unknown' for a, _ in attempts)
                            or sum(v or 0 for _, v in attempts) > len(operations))
        unknown = any(child.id not in seen for child in children)
    effects |= unknown and run.get('effect_policy') != 'read_only'
    local = agent.local_store
    with closing(open_budgeted_sqlite(local.db_path, local.db_path.as_uri() + '?mode=ro', uri=True,
                                      timeout=max(0., deadline - time.monotonic()))) as conn:
        conn.execute('BEGIN')
        business_runs = dict.fromkeys((run['run_id'], *(child.id for child in children), *sorted(i for i in seen if i)))
        for key in _bounded(business_runs):
            ops = _bounded(conn.execute('''SELECT tool,status,updated_at
                FROM tool_operations WHERE owner_id=? AND run_id=? LIMIT ?''',
                (agent.home_paths.owner_id, key, EVIDENCE_LIMIT_COUNT + 1)))
            visited += len(ops)
            if visited > EVIDENCE_LIMIT_COUNT:
                raise PartialEvidence('tool_operations_page_incomplete')
            for op, state, updated in ops:
                effects |= not readonly_op or key != run['run_id'] or op != readonly_op
                cursor.extend((op, state, updated))
        gate = conn.execute('SELECT created_at,updated_at,status FROM runtime_gate_ledger WHERE task_id=? '
                            'ORDER BY created_at DESC LIMIT 1', (run['run_id'],)).fetchone()
        if gate:
            visited += 1
            last = max(last, gate[0], gate[1])
            cursor.extend(gate)
            approval_pending = gate[2] == 'approval_required'
    effects |= bool(run.get('active_effects') or run.get('effect_receipts'))
    return cursor, last, effects, visited, approval_pending


def _wakes(agent, run, children):
    from ..runtime_errors import DataCorruptionError
    from ..user_space.home_indexes import is_sqlite_busy
    from .store_wake_publication import WakeIndexRepairRequired, root_wake_pending
    roots = (run['run_id'], *(child.id for child in children))
    try:
        return root_wake_pending(agent.conversation_store.storage, roots, run.get('wake_signal_id') or '',
                                 EVIDENCE_LIMIT_COUNT, scoped=True)
    except WakeIndexRepairRequired:
        raise
    except sqlite3.DatabaseError as exc:
        if is_sqlite_busy(exc):
            raise
        raise WakeIndexRepairRequired('round wake index unreadable') from exc
    except (DataCorruptionError, OSError) as exc:
        raise WakeIndexRepairRequired('round wake evidence unavailable') from exc


def round_process_facts(agent, run, children):
    from ..tooling.process_session_store import ProcessSessionStore
    from .process_events import _agent_process_root

    root = _agent_process_root(agent)
    if root is None:
        raise PartialEvidence('process_root_unavailable')
    try:
        root.stat()
    except FileNotFoundError:
        return False, False, []
    store = ProcessSessionStore(root)
    records = []
    for key in (run['run_id'], *(child.id for child in children)):
        result = store.completion_evidence(key, EVIDENCE_LIMIT_COUNT)
        if result.load_errors or len(records) + len(result.records) > EVIDENCE_LIMIT_COUNT:
            raise PartialEvidence('process_store_incomplete')
        records.extend(result.records)
    live, cursor = False, []
    for record in records:
        if (record.get('completion_target') or {}).get('store_root') != str(agent.conversation_store.storage.root):
            raise PartialEvidence('process_target_changed')
        hosts = [(record[key], record.get(token) or '') for key, token in (
            ('pid', 'pid_birth_token'), ('launcher_pid', 'launcher_birth_token'), ('child_pid', 'child_pid_birth_token'))
                 if record.get(key)]
        states = [recorded_host_state(pid, birth) for pid, birth in hosts]
        if 'unknown' in states:
            raise PartialEvidence('process_identity_unknown')
        live |= 'alive' in states
        cursor.extend((record['session_id'], record.get('updated_at')))
        if record.get('output_file'):
            cursor.extend(_stamp(Path(record['output_file'])))
    return live, bool(records), cursor


def target_effects_possible(run):
    if not run.get('execution_target'):
        return False
    target = run.get('target_start') or {}
    return target.get('phase') != 'not_started' and not (
        target.get('effects') == 'read_only' and target.get('epoch') == run.get('claim_epoch'))


def round_claim_identity(agent, run, scope):
    # 原任务、车道和领取身份同证；硬期限不依赖进度、心跳、审批等待或供应商恢复。
    store = agent.conversation_store
    task, error = store.tasks.load_report(run['run_id'])
    if error or task is None or task.thread_id != run['thread_id'] or task.task_id != run['run_id']:
        raise PartialEvidence('task_identity_unreadable')
    if scope is None:
        raise PartialEvidence('claim_scope_unknown')
    claim, error = store.claims.load_report(run['thread_id'], claim_scope_id=scope)
    if error or not isinstance(claim, dict):
        raise PartialEvidence('claim_unreadable')
    claim_id = ''
    if claim and claim.get('task_id') == run['run_id'] and claim.get('status') == 'running':
        if not claim.get('claim_id') or claim.get('claim_scope_id') != (scope or run['thread_id']):
            raise PartialEvidence('claim_identity_unknown')
        claim_id = claim['claim_id']
    return task, claim_id


def observe_round(agent, run, scope):
    from .agent_tool_approval import list_pending_agent_tool_approvals_report

    task, claim_id = round_claim_identity(agent, run, scope)
    store = agent.conversation_store
    children = _bounded(agent.subagent_runs_for_request(run['run_id'], limit=EVIDENCE_LIMIT_COUNT + 1))
    cursor, last, effects, visited, approval_pending = round_runtime_facts(agent, run, children)
    approvals, complete = list_pending_agent_tool_approvals_report(agent, root_task_id=run['run_id'],
        deadline=time.monotonic() + EVIDENCE_DB_WAIT_SECONDS, scan_limit=EVIDENCE_LIMIT_COUNT)
    if not approvals and not complete:
        raise PartialEvidence('interactive_approval_scan_incomplete')
    approval_pending |= bool(approvals)
    wake_id = run.get('wake_signal_id')
    wait_until = 0.
    if wake_id:
        state, error = store.wakes.attempts.state_report(wake_id)
        if error:
            raise PartialEvidence('wake_retry_state_unreadable')
        approval_pending |= bool(state.environment_pause_reason)
        wait_until = state.next_attempt_at
    pool = agent.scheduler_service.monitor_pool
    if pool is not None:
        approval_pending |= pool.waiting_for_capacity(agent.home_paths.owner_home_dir, run['job_id'], run['run_id'])
    wait = approval_pending or task.status != 'active' or bool(task.input_dependency_refs)
    child_wait, live, legacy_live, child_last, child_cursor = round_child_liveness(children, time.time() - STALL_WINDOW_SECONDS)
    wait |= child_wait
    last = max(last, child_last)
    cursor.extend(child_cursor)
    wait |= _wakes(agent, run, children)
    process_live, process_effect, growth = round_process_facts(agent, run, children)
    effects |= process_effect
    cursor.extend(growth)
    live |= process_live
    effects |= target_effects_possible(run) or run.get('delivery_status') in ('sent', 'pending')
    from .background_transcript import peek_background_transcript_stamp
    stream = peek_background_transcript_stamp(agent, run['thread_id'], task_id=run['run_id'])
    if stream is None:
        raise PartialEvidence('transcript_busy')
    if run.get('origin_thread_id') != run['thread_id']:
        message = _stamp(store.storage.message_path(run['thread_id']))
        cursor.extend(message)
        last = max(last, message[2] / 1e9)
    return RoundEvidence(tuple(cursor), claim_id, last, wait, live, effects, visited + len(children), wait_until, legacy_live, stream)


def decision(run, facts, now):
    watch = run.get('watchdog') or {}
    since = run.get('started_at') or run.get('waiting_since')
    hard = now - since >= HARD_CAP_SECONDS
    if facts.wait or facts.wait_until > now:
        return 'waiting'
    if facts.legacy_live:
        return 'progressing'
    if facts.claim_id and facts.claim_id != watch.get('claim_id'):
        return 'progressing'
    streamed = bool(facts.stream and facts.stream[1] > 0 and list(facts.stream) != list(watch.get('stream') or ()))
    if not hard and (facts.live or 'cursor' not in watch or streamed or facts.last_at > now - STALL_WINDOW_SECONDS or
                     ('cursor' in watch and list(facts.cursor) != list(watch['cursor']))):
        return 'progressing'
    return 'stalled'


def round_claim_guard(agent, run, scope):
    if scope is None:
        raise PartialEvidence('claim_lane_changed')
    return locked_json_path(agent.conversation_store.storage.background_claim_path(scope or run['thread_id']),
                            blocking=False)


# 定时执行领取的终结边：只消费原调度、TaskLink 和会话车道证据，不能按 task_run.created 猜尚未执行。
WAKE_MISSING_CODE = "SCHEDULER_WAKE_MISSING"


def dispatch_wake(storage, run, key):
    """已发布收据与原运行精确匹配、但规范信封确实丢失；读失败和身份冲突仍上抛。"""
    from ..runtime_errors import DataCorruptionError
    from .store_wake_publication import published_signal

    try:
        # 排队中的轮次从不打包（打包只取已离开调度库的轮次），派发热路径只读原件，不开 owner_state。
        return published_signal(storage, run["thread_id"], key, packed=False), False
    except DataCorruptionError as exc:
        if (exc.record_family != "conversation.wakes" or exc.invariant != "published_wake_missing"
                or not exc.record_key or exc.record_key != run.get("wake_signal_id")
                or run.get("status") != "queued" or not _no_execution(run)):
            raise
        return None, True


# 函数用途: 原拍只筛候选；写前还要复核续租时钟、会话车道、任务与整行版本。
def dispatch_due(row, now):
    if not isinstance(row, Mapping) or not row.get("claim_id") or not row.get("wake_signal_id"):
        return False
    expiry = row.get("claim_expires_at")
    if type(expiry) not in (int, float) or not 0 < expiry <= now:
        return False
    if row.get("cancel_requested_at"):
        return row.get("status") in {"claimed", "running"} and row.get("cancel_initiated_by") != "system"
    return _unstarted(row) or (row.get("status") == "claimed" and bool(row.get("started_at")))


def _unstarted(row):
    # 首次开工必须先做 mark_run_running。续跑和冻结投递也能再次处于 claimed，不能按新工作处置。
    return row.get("status") == "claimed" and _no_execution(row)


def _no_execution(row):
    return not row.get("cancel_requested_at") and _before_dispatch_start(row)


def _before_dispatch_start(row):
    # 停止意图不代表已开工。它只允许结清已退役的首次派发，不能使已取消工作重新进入队列。
    return (not row.get("started_at") and row.get("reexecutable") is not False
            and row.get("structured_result") is None
            and not any(row.get(key) for key in ("target_start", "target_outcome", "pending_effects",
                                                 "effect_receipts", "delivery_status", "transcript_delivered",
                                                 "watchdog", "pre_script_observation", "model_call_count")))


def reconcile_direct_dispatches(service, *, now, limit):
    """无切片的旧入口；只对已过期的领取做有界复核，正常拍复用原 waiting 页。"""
    from ..scheduler.dispatch import _AttentionWake

    rows = service.repository._store_snapshot(readonly=True)["runs"]
    candidates = (key for key, row in rows.items() if dispatch_due(row, now))
    for key in islice(candidates, max(0, limit)):
        terminal = reconcile_dispatch(service, key, now=now, periodic=True)
        if terminal is not None:
            _AttentionWake(terminal["job_id"]).publish(service, now=now)


def heartbeat_start_failed(service, claim, *, now):
    """只在首次心跳启动失败时交还原信封；让行不是心跳失败，续跑不改业务结果。"""
    from ..scheduler.dispatch import _AttentionWake

    if not _unstarted(claim.run):
        service.release(claim, now=now)
    elif not claim.run.get("heartbeat_start_failures"):
        service.repository.release_run_claim(claim.run_id, claim.claim_id, now=now, heartbeat_failed=True)
    else:
        terminal = reconcile_dispatch(service, claim.run_id, now=now, holder=claim, heartbeat_failed=True)
        if terminal is not None:
            service.conversation_store.wakes.mark_handled(claim.run["wake_signal_id"], now=now)
            _AttentionWake(terminal["job_id"]).publish(service, now=now)


def retire_dispatch(service, claim, *, now):
    """已退役的信封不会再回调。无终态凭据时交给原等待队列，不把失去来源的续跑退回 queued。"""
    from ..scheduler.dispatch import _AttentionWake

    terminal = reconcile_dispatch(service, claim.run_id, now=now, holder=claim)
    if terminal is not None:
        _AttentionWake(terminal["job_id"]).publish(service, now=now)
        return True
    service.repository.release_run_claim(claim.run_id, claim.claim_id, now=now, expected_claim=claim.run, retired=True)
    return False


def _expired_lane_exited(store, run, scope, now):
    """沿 ClaimStore 原接管判据确认过期车道已退出。未知宿主、钉住的前台和新任务均不推断。"""
    from .store_claims import _safe_process_identity_is_live, running_claim_expiry

    thread = run["thread_id"]
    claim, error = store.claims.load_report(thread, claim_scope_id=scope)
    if (error is not None or not claim or claim.get("status") != "running"
            or claim.get("thread_id") != thread or claim.get("task_id") != run["run_id"]
            or claim.get("claim_scope_id") != (scope or thread) or not claim.get("claim_id")
            or claim.get("recover_same_task_only") or claim.get("gateway_execution_identity")
            or not 0 < running_claim_expiry(claim) <= now):
        return False
    live = _safe_process_identity_is_live(claim.get("owner_process"))
    return live is True and not store.claims._expired_running_claim_holder_live(claim, live)


def _probe_exit(service, run, link, *, now, periodic):
    """同代自动复核只记节流时间，不缓存退出结论。缺证据允许下一拍再试一次。"""
    if not periodic:
        return dispatch_execution_exited(service, run)
    from ..scheduler.active_run_closeout import (
        _STALE_CHECK_INTERVAL_SECONDS,
        _THROTTLE_TRACK_LIMIT_COUNT,
    )

    checks = service._dispatch_checks
    key = run["run_id"]
    stamp = (run["status"], run["claim_id"], run.get("claim_epoch"), run.get("claim_expires_at"),
             run.get("waiting_since"), run.get("cancel_requested_at"), run.get("cancel_cleanup_confirmed"),
             run.get("delivery_status"), bool(run.get("pending_effects")), run.get("updated_at"),
             link.status if link else None)
    last = checks.get(key)
    recent = last and last[0] == stamp and 0 <= now - last[1] < _STALE_CHECK_INTERVAL_SECONDS
    if recent and not last[2]:
        return None
    exited = dispatch_execution_exited(service, run)
    # 退出后仍可能有投递待确认或写前版本冲突；下一拍也不能重扫同一份证据。
    checks[key] = (stamp, now, exited is None and not recent)
    if len(checks) > _THROTTLE_TRACK_LIMIT_COUNT:
        checks.popitem(last=False)
    return exited


def waiting_execution_exited(service, run, link=None, *, now=None, periodic=False):
    """只在同一等待行出现确切的存活反证时重开原取消重试；无证据不改旧确认。"""
    if not run.get("cancel_requested_at"):
        return _probe_exit(service, run, link, now=now, periodic=periodic) is True
    repo = service.repository
    try:
        generation = repo._claim_store_generation()
        if not generation:
            return False
        exited = _probe_exit(service, run, link, now=now, periodic=periodic)
        if exited is False and run.get("cancel_cleanup_confirmed") is True:
            # 确认可能在下一拍前经历 true→false→true；旧的同值节流戳不能遮住新确认。
            if periodic:
                service._dispatch_checks.pop(run["run_id"], None)
            repo.record_cancel_cleanup(run["run_id"], confirmed=False, expected_waiting=(run, generation))
        return exited is True
    except OSError:
        return False


def dispatch_execution_exited(service, run) -> bool | None:
    """True 证实整树退出；False 证实仍有执行；None 证据不足。后两者均不可释放车道。"""
    import logging

    from ..subagents.cancellation import admin_stop_settlement_facts

    agent = getattr(getattr(service, "round_supervision", None), "agent", None)
    if agent is None:
        return None
    try:
        children = _bounded(agent.subagent_runs_for_request(run["run_id"], limit=EVIDENCE_LIMIT_COUNT + 1))
        children_exited = True
        for child in children:
            facts = admin_stop_settlement_facts(agent.subagents, child)
            if facts.get("alive_pids") or facts.get("reason_code") in {
                "CHILD_NOT_TERMINAL", "CHILD_ATTEMPT_ACTIVE", "CHILD_RUNNER_HEARTBEAT_FRESH",
                "CHILD_AUTHORITY_ACTIVE", "CHILD_RUNNER_STILL_ALIVE",
            }:
                return False
            # 缺证据只阻止结案，不能遮掉其它执行体的存活反证。
            if facts.get("eligible") is not True or facts.get("runner_exit") not in {"exited", "not_started"}:
                children_exited = False
        process_live = round_process_facts(agent, run, children)[0]
        if process_live is True:
            return False
        runtime = RuntimeRepository(agent.subagents.runtime_db.db_path, read_only=True, existing_only=True)
        exited = _attempts_exited(runtime, run["run_id"])
        if exited is True and (not children_exited or process_live is not False):
            return None
        return exited
    except (AttributeError, KeyError, TypeError, OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        logging.getLogger(__name__).debug(
            "SCHEDULER_EXIT_EVIDENCE_DEFERRED error_type=%s reason=%s next_action=retry_reconciliation",
            type(exc).__name__, getattr(exc, "reason", "incomplete"),
        )
        return None


def _attempts_exited(runtime, task_id):
    """不能只读 current_attempt_id：同一任务历史树内可能仍有未退出的旧代或子代。"""
    from ..io.readonly_sqlite import ProjectionReadUnavailableError
    from ..runtime_db.operations import (
        AGENT_RUN_TERMINAL_STATUSES,
        ATTEMPT_STATUS_UNKNOWN,
        attempt_status_is_terminal,
    )

    deadline = time.monotonic() + EVIDENCE_DB_WAIT_SECONDS
    for retry in (False, True):
        opened = False
        try:
            with runtime._runtime_connection(deadline=deadline) as conn:
                opened = True
                rows = _bounded(conn.execute(
                    "SELECT g.agent_run_id, g.status, a.status, g.current_attempt_id, a.attempt_id FROM task_runs t "
                    "JOIN agent_runs g USING(task_run_id) LEFT JOIN agent_attempts a USING(agent_run_id) "
                    "WHERE t.task_id=? LIMIT ?", (task_id, EVIDENCE_LIMIT_COUNT + 1)))
            break
        except ProjectionReadUnavailableError as exc:
            # 只在尚未取到连接且原预算有余量时再开一次。只跑一次查询，不跨快照拼接行。
            if (opened or retry or time.monotonic() >= deadline
                    or exc.reason not in {"projection_read_deadline", "projection_generation_changed"}):
                raise
    current = set()
    observed = set()
    incomplete = False
    for agent_id, agent_status, status, head, attempt in rows:
        if attempt and status == "running":
            return False
        if (not head or not attempt or agent_status not in AGENT_RUN_TERMINAL_STATUSES
                or status == ATTEMPT_STATUS_UNKNOWN or not attempt_status_is_terminal(status)):
            incomplete = True
            continue
        current.add((agent_id, head))
        observed.add((agent_id, attempt))
    return True if not incomplete and current <= observed else None


def dispatch_lane_exited(service, run, *, now, task_missing=False):
    from ..scheduler.active_run_closeout import (
        _task_claim_scope,
        _task_execution_claim_live_or_unknown,
    )

    if not _task_execution_claim_live_or_unknown(service, run, task_missing=task_missing):
        return True
    # 未开工领取也可能只留下宿主存活的旧后台租约。仍须按 ClaimStore 确认原车道已经退出。
    if task_missing or not (run.get("cancel_requested_at") or _unstarted(run) and dispatch_due(run, now)):
        return False
    scope = _task_claim_scope(service, run["thread_id"], run["run_id"])
    return scope is not None and _expired_lane_exited(service.conversation_store, run, scope, now)


def _finish_for_link(run, link, *, now, heartbeat_failed, retired):
    from ..scheduler.monitor_attention import CANCEL_UNCONFIRMED_CODE
    from ..scheduler.repository import SchedulerRunFinish
    from ..scheduler.service import scheduler_terminal_status_for_task

    status = scheduler_terminal_status_for_task(link.status) if link else None
    if run.get("cancel_requested_at"):
        before_start = retired and _before_dispatch_start(run) and (link is None or link.status == "active")
        if (status is None and not before_start) or run.get("delivery_status") == "pending":
            return None
        if run.get("cancel_cleanup_confirmed") is not True or run.get("pending_effects"):
            return SchedulerRunFinish(
                status="unknown", error_code=CANCEL_UNCONFIRMED_CODE,
                error_message="已停止本轮，但操作结果或资源退出仍未确认，不会自动重做。",
                reexecutable=False, now=now,
            )
        if before_start:
            return SchedulerRunFinish(status="cancelled", error_code="SCHEDULED_TASK_CANCELLED",
                                      reexecutable=False, now=now)
    elif run.get("pending_effects") or run.get("delivery_status") == "pending":
        return None
    if status is not None:
        if run.get("execution_target") and not run.get("delivery_status") and not run.get("cancel_requested_at"):
            from ..scheduler.execution import target_outcome_for_run

            # 有原信封时在入口优先续投。信封已退役时只保存实际结果，绝不把 completed 当作投递成功。
            saved = target_outcome_for_run(run)
            if saved is not None:
                return SchedulerRunFinish(
                    status="unknown", response=saved["response"], delivery_status="unknown",
                    delivery_reason="result_wake_retired", error_code="SCHEDULER_WAKE_RETIRED",
                    error_message="已保留本轮结果，原唤醒已结束，无法确认投递，不会自动重做。",
                    reexecutable=False, now=now,
                )
        return SchedulerRunFinish(status=status, now=now, reexecutable=False,
                                  response=str(run.get("response") or ""),
                                  delivery_status=str(run.get("delivery_status") or ""),
                                  delivery_reason=str(run.get("delivery_reason") or ""),
                                  transcript_delivered=run.get("transcript_delivered") is True,
                                  error_code="" if status == "done" else f"SCHEDULED_TASK_{link.status.upper()}")
    if run.get("started_at") or link is not None and link.status != "active":
        return None
    if retired:
        return SchedulerRunFinish(status="failed", failure_stage="dispatch", error_code="SCHEDULER_WAKE_RETIRED",
                                  error_message="唤醒已结束，但本轮未开工。", reexecutable=False, now=now)
    if heartbeat_failed:
        return SchedulerRunFinish(status="failed", now=now, reexecutable=False, failure_stage="dispatch",
                                  error_code="SCHEDULER_HEARTBEAT_START_FAILED",
                                  error_message="重试后仍无法启动执行服务，本轮未开工。")
    return start_timeout_finish(now)


# 函数用途: 领取后始终没开工的一轮如实结清（派发对账与看门狗共用）：不可重做，提醒只展示这句说明。
def start_timeout_finish(now):
    from ..scheduler.repository import SchedulerRunFinish

    return SchedulerRunFinish(status="failed", now=now, reexecutable=False, failure_stage="dispatch",
                              error_code="SCHEDULER_START_TIMEOUT",
                              error_message="任务已被领取，但到期仍未开工，本轮已结束。")


# LLM: 到期不是死亡证明。续跑只归还未进入本轮执行的领取，绝不接管 running。
#   原调度写锁内核整行（含心跳、开工和 epoch），与 mark_run_running 互斥；不改执行树与清理凭据。
# 函数用途: 收回进程仍在、领取者已失联的孤立运行；同步失败/退役分支只处理调用者自己的领取。
def reconcile_dispatch(service, run_id, *, now, holder=None, heartbeat_failed=False, periodic=False):
    from ..scheduler.repository import _runner_liveness
    from ..scheduler.service import pending_dispatch_delivery, scheduler_terminal_status_for_task

    repo, store = service.repository, service.conversation_store
    run = repo.get_active_run(run_id)
    if run is None or run["run_id"] != run_id:
        return None
    if holder is None:
        if not dispatch_due(run, now) or _runner_liveness(run) != "alive":
            return None
    elif (run.get("status") != "claimed" or run["claim_id"] != holder.claim_id
          or run["wake_signal_id"] != holder.run["wake_signal_id"]
          or run.get("cancel_initiated_by") == "system"
          or heartbeat_failed and not _unstarted(run)):
        return None
    resumed = (holder is None and run["status"] == "claimed" and run.get("started_at")
               and not run.get("cancel_requested_at"))
    wake = service.pending_run_wake(run)
    delivery = wake is not None and pending_dispatch_delivery(run, wake)
    if wake is None:
        if store.wakes.pending_one(run["wake_signal_id"]) is not None:
            return None  # 错绑不是丢失。
    elif ((delivery and not resumed) or (not delivery and wake.metadata.get("required_user_action"))
          or (holder is not None and not heartbeat_failed)):
        if heartbeat_failed:
            service.release(holder, now=now)
        return None
    thread = run["thread_id"]
    link, error = store.tasks.load_report(run_id)
    if error is not None or (link is not None and (link.thread_id != thread or link.task_id != run_id)):
        return None
    if delivery:
        # 完成的是任务，不是投递。只允许原信封续领，不能拿它作已送达的证明。
        if (link is None or run.get("pending_effects")
                or link.status != "active" and not scheduler_terminal_status_for_task(link.status)):
            return None
        return _commit_dispatch(service, run, link, None, wake, now=now, periodic=periodic, delivery_only=True)
    result = _finish_for_link(run, link, now=now, heartbeat_failed=heartbeat_failed,
                              retired=holder is not None and not heartbeat_failed)
    if result is None and not (resumed and link is not None and link.status == "active"
                               and not run.get("pending_effects") and run.get("delivery_status") != "pending"):
        return None
    return _commit_dispatch(service, run, link, result, wake, now=now, periodic=periodic)


def reconcile_retired_dispatch(service, run, link, *, now, periodic):
    """原退役回调可能因车道忙而先转 waiting，不能新建任务或猜测投递成功。"""
    if service.conversation_store.wakes.pending_one(run["wake_signal_id"]) is not None:
        return None
    result = _finish_for_link(run, link, now=now, heartbeat_failed=False, retired=True)
    if result is None or result.status == "done":
        return None
    return _commit_dispatch(service, run, link, result, None, now=now, periodic=periodic)


def _commit_dispatch(service, run, link, result, wake, *, now, periodic, delivery_only=False):
    from ..scheduler.active_run_closeout import _task_claim_scope
    from ..scheduler.execution import close_unstarted_task
    from ..scheduler.repository import SchedulerConflictError, SchedulerNotFoundError
    from .run_claim import detached_task_claim_scope_id

    repo, store = service.repository, service.conversation_store
    thread, run_id = run["thread_id"], run["run_id"]
    waiting = run["status"] == "waiting"
    scopes = ("", detached_task_claim_scope_id(thread, run_id)) if link is None else (
        _task_claim_scope(service, thread, run_id),
    )
    if None in scopes or not dispatch_lane_exited(service, run, now=now, task_missing=link is None):
        return None
    # 在原门外取有界证据。已确定只能交回等待队列时不查执行树，也不释放作业车道。
    park = ((result is None and wake is None)
            or (result is not None and result.status == "done" and run.get("postcheck"))
            or (not waiting and run.get("cancel_requested_at") and not run.get("cancel_cleanup_confirmed")
                and service.cancellation_handler is not None))
    if waiting:
        if not waiting_execution_exited(service, run, link, now=now, periodic=periodic):
            return None
    elif not park and (run.get("started_at") or run.get("cancel_requested_at")
                       or result is not None and result.error_code == "SCHEDULER_WAKE_RETIRED"):
        if _probe_exit(service, run, link, now=now, periodic=periodic) is not True:
            if result is None:
                return None
            park = True
    try:
        with ExitStack() as guards:
            for scope in scopes:
                guards.enter_context(round_claim_guard(service, run, scope))
            guards.enter_context(store.tasks.transition_guard(run_id, blocking=False))
            if store.tasks.load_report(run_id) != (link, None):
                return None
            if not dispatch_lane_exited(service, run, now=now, task_missing=link is None):
                return None
            if store.wakes.pending_one(run["wake_signal_id"]) != wake:
                return None
            if park or result is None:
                # 原模型可复用已确认回执。无可重投结果的工具或不可重做工作不能再执行。
                if result is None and not delivery_only and (run.get("reexecutable") is False
                        or not run.get("use_llm", True) or run.get("execution_target")
                        or run.get("target_start") or run.get("target_outcome")
                        or run.get("structured_result") is not None or run.get("delivery_status")):
                    park = True
                repo.release_run_claim(run_id, run["claim_id"], now=now, expected_claim=run,
                                       retired=bool(park), delivery_only=delivery_only)
                return None
            if (result.error_code == "SCHEDULER_START_TIMEOUT" and wake is not None
                    and not run.get("start_redispatched_at")):
                # 证明未开工（续租到期、车道已退、无开工与副作用、原行原 epoch）：立即沿原信封交回重派一次，不等看门狗。
                # 返回交回后的排队行，本人恢复与对账页把它计为已收口；结清仍只在重派后再次到期时发生。
                return repo.release_unstarted_claim(run, now=now, exact=True)
            if waiting:
                terminal = repo.finish_waiting_run(run_id, result, expected_waiting=run)
            else:
                terminal = repo.finish_run(run_id, run["claim_id"], result, expected_claim=run)
    except (BlockingIOError, SchedulerConflictError, SchedulerNotFoundError):
        return None
    if not run.get("started_at") and link is not None and link.status == "active":
        close_unstarted_task(service, run, now=now)
    if service.task_run_closeout is not None:
        service.task_run_closeout(run_id)
    return terminal
