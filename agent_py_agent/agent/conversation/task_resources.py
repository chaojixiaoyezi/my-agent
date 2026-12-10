# LLM: 调用方在原 task/creation 锁内关闭执行权并固定整树资源；清理只消费 batch，本模块不取 Goal/Gateway 锁。
# 模块用途: 为 Gateway 和本地控制提供共用的任务资源停止接线，不把访问范围当执行归属或扫描整个会话。
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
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
from ..scheduler.monitor_attention import round_workflow_run_id
from ..scheduler.watchdog import (
    EVIDENCE_DB_WAIT_SECONDS,
    EVIDENCE_LIMIT_COUNT,
    HARD_CAP_SECONDS,
    LEGACY_HEADER_MAX_BYTES,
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


# LLM: 调用方持原 task/creation 锁且已关闭主权限；主清单提交后，孩子失败不得丢掉已冻结主清单。
# 函数用途: 同步固定主资源和原子树，清理阶段不能把恢复后新增的资源算进来。
def freeze_task_resources(
    agent: object, scope: ProcessExecutionScope | None, request_id: str, *, related_request_ids: tuple[str, ...] = (),
    process_session_ids: frozenset[str] | None = None,
) -> FrozenTaskResources:
    frozen_at = time.time()
    main = None
    if scope is not None:
        process_selection = {} if process_session_ids is None else {"session_ids": process_session_ids}
        main = process_resources.freeze_process_stop(scope, **process_selection)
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
    return FrozenTaskResources(main, children)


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


class WorkflowPinScanPending(PartialEvidence):
    def __init__(self, cursor):
        super().__init__('workflow_pin_scan_pending')
        self.cursor = cursor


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


def _record_workflow_id(workflow_ids, value):
    from ..workflows.models import safe_path_part

    if value is not None:
        try:
            workflow_ids.add(safe_path_part(value))
        except ValueError as exc:
            raise PartialEvidence('workflow_receipt_incomplete') from exc


def round_runtime_facts(agent, run, children):
    owner = agent.subagents.runtime_db
    runtime = RuntimeRepository(owner.db_path, read_only=True, existing_only=True)
    cursor, last, effects, visited = [], 0., False, 0
    seen = set()
    workflow_ids = set()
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
                operations = _bounded(conn.execute('''SELECT operation_type,handler_started_at,status,updated_at,
                    CASE WHEN operation_type='workflows' THEN CASE
                        WHEN length(CAST(outcome_json AS BLOB)) > ? THEN -1
                        WHEN NOT json_valid(outcome_json) THEN -1
                        WHEN json_extract(outcome_json,'$.result.redacted_input.action') IN ('run','workflows.run')
                         AND json_extract(outcome_json,'$.result.result_envelope.workflow_run_id') IS NOT NULL
                        THEN json_extract(outcome_json,'$.result.result_envelope.workflow_run_id')
                        WHEN json_type(outcome_json,'$.result.externalized') IS NOT NULL THEN -1 END END
                    FROM tool_operations WHERE agent_run_id=? LIMIT ?''',
                    (LEGACY_HEADER_MAX_BYTES, key, EVIDENCE_LIMIT_COUNT + 1)))
                visited += len(operations)
                for op, started, state, updated, workflow_id in operations:
                    _record_workflow_id(workflow_ids, workflow_id)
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
            ops = _bounded(conn.execute('''SELECT tool,status,updated_at,
                CASE WHEN tool='workflows' THEN CASE
                    WHEN length(CAST(result_json AS BLOB)) > ? THEN -1
                    WHEN json_extract(result_json,'$.redacted_input.action') IN ('run','workflows.run')
                    THEN json_extract(result_json,'$.result_envelope.workflow_run_id') END END
                FROM tool_operations WHERE owner_id=? AND run_id=? LIMIT ?''',
                (LEGACY_HEADER_MAX_BYTES, agent.home_paths.owner_id, key, EVIDENCE_LIMIT_COUNT + 1)))
            visited += len(ops)
            if visited > EVIDENCE_LIMIT_COUNT:
                raise PartialEvidence('tool_operations_page_incomplete')
            for op, state, updated, workflow_id in ops:
                _record_workflow_id(workflow_ids, workflow_id)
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
    return cursor, last, effects, visited, approval_pending, workflow_ids


def _wakes(agent, run, children):
    from ..runtime_errors import DataCorruptionError
    from ..user_space.home_indexes import is_sqlite_busy
    from .store_wake_publication import WakeIndexRepairRequired, root_wake_pending
    roots = (run['run_id'], *(child.id for child in children))
    try:
        return root_wake_pending(agent.conversation_store.storage, roots, run.get('wake_signal_id') or '', EVIDENCE_LIMIT_COUNT)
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


def round_workflow_head(agent, run, workflow_ids=()):
    from ..workflows.run_store import WorkflowRunStore

    workflows = WorkflowRunStore(agent.home_paths.owner_home_dir)

    def read(key):
        try:
            with workflows._publication_reader(key, timeout=EVIDENCE_DB_WAIT_SECONDS) as conn:
                head = workflows._published_header(conn, key, include_extras=False, max_bytes=LEGACY_HEADER_MAX_BYTES)
            if head is None:
                head = workflows._read_legacy(key, 'run.json', max_bytes=LEGACY_HEADER_MAX_BYTES)
        except FileNotFoundError:
            return None
        if head is not None and head.get('workflow_run_id') != key:
            raise PartialEvidence('workflow_identity_changed')
        return head

    # 重领沿同一调度身份从新到旧找已有 pin。独立的工具回执仍分别核对，不复活旧 pin。
    epoch = max(1, int(run.get('claim_epoch') or 1))
    action = run.get('tool') or {}
    expected_workflow = (action.get('arguments') or {}).get('workflow_id') if action.get('name') == 'workflows' else None
    independent = set(workflow_ids)
    before, newest = epoch, ''
    heads = {}
    if epoch > EVIDENCE_LIMIT_COUNT:
        current = round_workflow_run_id(run['run_id'], epoch)
        stamp = list(_stamp(workflows.run_dir(current).parent))
        identity = [epoch, sorted(workflow_ids), stamp]
        saved = (run.get('watchdog') or {}).get('workflow_pin_scan') or {}
        if saved.get('identity') == identity:
            before, newest = saved['before'], saved['newest']
            independent = set(saved['independent'])
            # 领取代次的目录可能早于运行头创建，目录内发布不会更新父目录时间。
            head = read(current)
            if head is not None and (not expected_workflow or head.get('workflow_id') == expected_workflow):
                newest = current
                heads[current] = head
    low = max(0, before - EVIDENCE_LIMIT_COUNT)
    for candidate in range(before, low, -1):
        key = round_workflow_run_id(run['run_id'], candidate)
        if not newest:
            head = read(key)
            if head is not None and (not expected_workflow or head.get('workflow_id') == expected_workflow):
                newest = key
                heads[key] = head
            elif head is None and key in independent:
                raise PartialEvidence('workflow_head_missing')
        independent.discard(key)
        if newest and not independent:
            break
    else:
        if low:
            raise WorkflowPinScanPending({'identity': identity, 'before': low, 'newest': newest,
                                         'independent': sorted(independent)})
    if newest:
        independent.add(newest)
    elif action.get('name') == 'workflows' and isinstance(recorded := run.get('structured_result'), dict):
        hint = recorded.get('workflow_run_id')
        if isinstance(hint, str) and hint:
            try:
                workflows.run_dir(hint)
            except ValueError:
                pass
            else:
                head = read(hint)
                if head is not None and (not expected_workflow or head.get('workflow_id') == expected_workflow):
                    independent.add(hint)
                    heads[hint] = head
    waiting, cursor = False, []
    for key in sorted(independent):
        head = heads.get(key) or read(key)
        if head is None:
            raise PartialEvidence('workflow_head_missing')
        waiting |= head['status'] in ('waiting_for_agent', 'paused_for_resume', 'paused', 'waiting_for_input')
        cursor.extend((key, head['status'], head.get('updated_at')))
    return waiting, cursor


def observe_round(agent, run, scope):
    from .agent_tool_approval import list_pending_agent_tool_approvals_report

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
    children = _bounded(agent.subagent_runs_for_request(run['run_id'], limit=EVIDENCE_LIMIT_COUNT + 1))
    cursor, last, effects, visited, approval_pending, workflow_ids = round_runtime_facts(agent, run, children)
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
    workflow_wait, workflow_cursor = round_workflow_head(agent, run, workflow_ids)
    wait |= workflow_wait
    cursor.extend(workflow_cursor)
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
