"""工作流运行账本。旧 JSON 首次更新时迁入事务快照，运行锁继续负责执行互斥。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import stat
from collections.abc import Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock, local

from ..common.cancellation import raise_if_cancelled
from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    _supports_dir_fd,
    create_private_file_beneath,
    ensure_private_dir,
    open_directory_beneath,
    read_bytes_beneath,
    read_text_beneath,
    write_text_atomic_beneath,
)
from ..concurrency.interrupt import is_interrupted
from ..contracts.effect_settlement import (
    SETTLEMENT_APPLIED,
    SETTLEMENT_NOT_STARTED,
    SETTLEMENT_PARTIAL,
    SETTLEMENT_UNKNOWN,
    classify_effect_settlement,
    operation_status_for_settlement,
)
from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_readonly_probe_uri
from ..plugin_host.errors import HostAPIError
from .models import (
    StepExecutionRecord,
    WorkflowRunRecord,
    payload,
    redact_bearer_values,
    safe_path,
    safe_path_part,
)

_SUCCESSFUL_STEPS = ('succeeded', 'escalated_recovered', 'skipped')
_HELD_LOCKS = local()
_COMPLETION_HANDOFF = ContextVar('workflow_completion_handoff', default=None)


class _CompletionHandoff:
    """每线程最外层真实运行锁拥有一帧；跨线程只交接完成值，不交接持锁资格。"""

    def __init__(self, owner_home, run_id, upstream=None):
        self._guard = Lock()
        self._pending = {}
        self._closed = False
        self.owner_home = owner_home
        self.run_id = run_id
        self.upstream = upstream

    def add(self, owner_home, record, snapshot):
        identity = (str(owner_home), record.workflow_id, record.owner_id)
        with self._guard:
            if self._closed:
                return False
            previous = self._pending.get(identity)
            if previous is None or previous[1].ended_at < record.ended_at:
                self._pending[identity] = (owner_home, record, snapshot)
            return True

    def close(self):
        """关闭和取出完成值必须原子：晚到者由已释放自身锁的线程负责发表。"""
        with self._guard:
            self._closed = True
            pending, self._pending = self._pending, {}
        return tuple(pending.values())

    def finish(self, primary_error):
        pending = self.close()
        errors = []
        # 本帧的真实运行锁已经释放。不得让关闭的上游 ContextVar 再接收完成值。
        token = _COMPLETION_HANDOFF.set(None)
        try:
            for home, record, snapshot in pending:
                if self.upstream is not None and self.upstream.add(home, record, snapshot):
                    continue
                try:
                    _publish_completed_run(home, record, snapshot)
                except Exception as cause:
                    error = (cause if isinstance(cause, WorkflowExecutionError) else
                             WorkflowExecutionError(record, cause, failure_stage='completion_clock'))
                    errors.append(error)
            if not errors:
                return
            failures = [error.receipt.copy() for error in errors]
            if primary_error is not None:
                # 取消、退出、原执行异常的对象/cause/record保持原样；附属失败只作旁证。
                for error in errors:
                    primary_error.add_note('completion_clock: ' + type(error.cause).__name__ + ': ' + str(error))
                if isinstance(primary_error, WorkflowExecutionError):
                    primary_error.receipt.setdefault('completion_clock_failures', []).extend(failures)
                return
            root = next((record for _, record, _ in pending
                         if record.workflow_run_id == self.run_id), None)
            if root is None:
                try:
                    root = WorkflowRunStore(self.owner_home).load_run(self.run_id)
                except (OSError, ValueError, TypeError) as error:
                    # 非业务调用可能只有外层锁而没有运行；不凭空构造它的终态。
                    errors[0].add_note('completion root unavailable: ' + str(error))
            error = (WorkflowExecutionError(root, errors[0].cause, failure_stage='completion_clock')
                     if root is not None else errors[0])
            error.receipt['completion_clock_failures'] = failures
            raise error from errors[0].cause
        finally:
            _COMPLETION_HANDOFF.reset(token)


# LLM: 仅投影同一原运行事实；兼容公共DTO增量字段尚未集成的读者，不建立第二个运行账或状态机。
# 函数用途: 给原记录附上实际阶段、定义引用与已确认成功前缀，返回可序列化回执。
def execution_receipt(record, *, phase=None, effect_outcome=None, definition_ref=None):
    for name, value in (('phase', phase), ('effect_outcome', effect_outcome), ('execution_definition_ref', definition_ref)):
        if value is not None:
            setattr(record, name, value)
    confirmed = []
    for step in record.steps:
        if step.status not in _SUCCESSFUL_STEPS:
            break
        try:
            payload(step)
        except (TypeError, ValueError, OverflowError):
            break
        confirmed.append(step.step_id)
    record.confirmed_step_refs = tuple(confirmed)
    return {name: getattr(record, name, default) for name, default in (
        ('workflow_run_id', ''), ('execution_definition_ref', ''), ('phase', ''),
        ('effect_outcome', ''), ('confirmed_step_refs', ()), ('breakpoint', None))}


# LLM: 旧DTO上的增量属性不由dataclasses.replace携带；只复制同一原运行的回执，不创造执行事实。
# 函数用途: 替换运行字段时保留定义身份与已记录执行阶段，兼容W12正式字段。
def replace_run_record(record, changes):
    updated = replace(record, **changes)
    for name in ('phase', 'effect_outcome', 'execution_definition_ref', 'outstanding_refs'):
        if name not in changes and hasattr(record, name):
            setattr(updated, name, getattr(record, name))
    execution_receipt(updated)
    return updated


# LLM: 原DTO与新增执行字段一起进入原run.json；不从展示文案恢复执行事实。
# 函数用途: 序列化原运行和阶段回执。
def _run_payload(record):
    return {**payload(record), **execution_receipt(record),
            **({'outstanding_refs': payload(record.outstanding_refs)} if hasattr(record, 'outstanding_refs') else {})}


# LLM: 已开始后的失败携同一个record与cause，工具不得根据ValueError/OSError重新猜是否执行。
# 类用途: 将步骤/终态发表失败的原运行回执交给工具和调用方，不触发脚本重跑。
class WorkflowExecutionError(RuntimeError):
    # LLM: 错误包装不得再次依赖坏步骤可序列化；降级回执仍来自原run和已确认前缀。
    # 函数用途: 给异常出口保留完整记录，坏输出时提供可安全传递的最小回执。
    def __init__(self, record, error, *, failure_stage='execution'):
        super().__init__(str(error))
        self.failure_stage = failure_stage
        self.cause = error
        if failure_stage == 'completion_clock':
            # 原终态不因附属计时失败改写；仅回执的阶段表明失败发生在提交之后。
            record = deepcopy(record)
            execution_receipt(record, phase=failure_stage, effect_outcome='unknown')
        self.record = record
        try:
            self.receipt = _run_payload(record)
        except (TypeError, ValueError, OverflowError):
            self.receipt = {'workflow_id': record.workflow_id, 'status': record.status,
                'needs_repair': record.needs_repair, **execution_receipt(record)}
        from ..runtime_errors import compact_error_message

        self.error_code = 'WORKFLOW_EXECUTION_FAILED'
        cause_code = str(getattr(error, 'error_code', '') or '').strip()
        if cause_code and cause_code != self.error_code:
            self.reported_error_code = cause_code
        if failure_stage == 'completion_clock':
            self.error_code = 'WORKFLOW_COMPLETION_CLOCK_FAILED'
            self.receipt.update(error_code=self.error_code, error_type=type(error).__name__,
                error=compact_error_message(error), terminal_committed=(record.status in ('succeeded', 'failed', 'cancelled')
                    and _concurrency_settled(record)),
                next_action='retry_same_key_completion_clock_only')
        else:
            self.receipt.setdefault('error_type', type(error).__name__)
            self.receipt.setdefault('error', compact_error_message(error))
            if cause_code and cause_code != self.error_code:
                self.receipt.setdefault('reported_error_code', cause_code)
            self.receipt.setdefault('next_action', '使用 inspect_run 查看断点详情及外部副作用状态后再按 resume_options 恢复。')


def _explicit_effect_outcome(step):
    """DAG与顺序结算共用的确定结果读口：顶层结果，其次结果与状态一致的工具回执，再次已结清的子工作流回执。"""
    facts = step.escalation_result
    if facts.get('effect_outcome'):
        return facts['effect_outcome']
    receipt = facts.get('tool_receipt')
    if isinstance(receipt, dict):
        # 回执里的not_started可能未经当前尝试核验；只有顶层字段承载已核验的未启动证明。
        if receipt.get('status') == 'succeeded' and receipt.get('effect_outcome') in ('confirmed', 'succeeded'):
            return 'confirmed'
        return 'failed' if receipt.get('status') == receipt.get('effect_outcome') == 'failed' else None
    receipt = facts.get('subworkflow_receipt')
    if (isinstance(receipt, dict) and receipt.get('effect_outcome') != 'unknown'
            and receipt.get('status') in ('succeeded', 'failed', 'skipped', 'cancelled')):
        if receipt.get('effect_outcome') == 'not_started':
            return 'not_started'
        return 'confirmed' if receipt['status'] == 'succeeded' else 'failed'
    return None


def settle_step_effect(step, *, marker, interrupted=False, drain_failed=False):
    """从当前尝试标记及回执裁决；未核实时不能当作未启动。"""
    facts = step.escalation_result
    if drain_failed or marker is None or interrupted and marker:
        explicit = SETTLEMENT_UNKNOWN
    elif marker is False:
        explicit = SETTLEMENT_NOT_STARTED
    else:
        explicit = _explicit_effect_outcome(step)
    success = step.status in ('succeeded', 'escalated_recovered')
    settlement = classify_effect_settlement(marker, explicit, 'succeeded' if success else step.status)
    operation = operation_status_for_settlement(settlement, ok=success and not interrupted and not drain_failed)
    outcome = 'confirmed' if settlement == SETTLEMENT_APPLIED else settlement
    state = 'admitted'
    if settlement == SETTLEMENT_NOT_STARTED:
        state = 'not_started'
    elif settlement in (SETTLEMENT_UNKNOWN, SETTLEMENT_PARTIAL) or operation == 'unknown' and interrupted:
        state = 'unknown'
    facts.update(effect_outcome=outcome, effect_state=state, effect_started=state != 'not_started')


def settle_agent_terminal_effect(step, *, completion=None, cancelled=False):
    """Settle the exact agent obligation after its host port has verified the evidence."""
    facts = step.escalation_result
    if (step.mode != 'agent_task' or facts.get('cleanup_error') or facts.get('outstanding_refs')
            or facts.get('effect_outcome') == 'partial'):
        return False
    if completion is not None:
        status = completion.get('status')
        if (status not in ('completed', 'failed', 'cancelled') or not completion.get('completion_ref')
                or completion.get('outstanding_refs') or completion.get('cleanup_error')
                or completion.get('effect_outcome') in ('unknown', 'partial')):
            return False
        outcome = 'confirmed' if status == 'completed' else 'failed'
    elif cancelled:
        if (not facts.get('task_id') and facts.get('submission_state') == 'not_started'
                and facts.get('reconciliation_state') == 'absent'):
            settle_step_effect(step, marker=False)
            return True
        receipt = facts.get('cancellation_receipt')
        if (not facts.get('task_id') or not isinstance(receipt, dict) or receipt.get('state') != 'completed'
                or receipt.get('outstanding_refs') != [] or receipt.get('cleanup_error')
                or receipt.get('effect_outcome') in ('unknown', 'partial')):
            return False
        outcome = 'failed'
    else:
        return False
    facts['effect_outcome'] = outcome
    settle_step_effect(step, marker=True)
    return True


def _non_agent_step_settled(step, result):
    """判断非 agent_task 步骤在 effect_started=True 后是否已有终态确定证明。"""
    if step.status in ('succeeded', 'escalated_recovered', 'skipped'):
        return True
    if step.status not in ('failed', 'cancelled'):
        return False
    if (result.get('tool_operation_binding') is not None and not isinstance(result.get('tool_receipt'), dict)
            and not isinstance(result.get('subworkflow_receipt'), dict)):
        return False
    return _explicit_effect_outcome(step) in ('confirmed', 'failed', 'succeeded', 'not_started')


_TERMINAL_RUN_STATUSES = ('succeeded', 'failed', 'skipped', 'cancelled')
_TERMINAL_OBLIGATION_STATUSES = (*_TERMINAL_RUN_STATUSES, 'completed', 'done', 'aborted', 'retired', 'settled')


def _is_blocking_workflow_run(record):
    """非终态运行（含 cancelling/starting/paused）及仍有未结清义务的终态运行均阻止工作流回收。"""
    from ..conversation.session_tasks import _open_obligation

    return (_open_obligation({"status": record.status, "effect_outcome": getattr(record, "effect_outcome", ""),
                              "outstanding_refs": getattr(record, "outstanding_refs", ())},
                             terminal=_TERMINAL_OBLIGATION_STATUSES)
            or not _concurrency_settled(record, terminal_statuses=_TERMINAL_OBLIGATION_STATUSES))


def agent_step_settled(step):
    facts = step.escalation_result
    if (facts.get('cleanup_error') or facts.get('outstanding_refs')
            or facts.get('effect_state') in ('reserved', 'unknown')
            or facts.get('effect_outcome') in ('unknown', 'partial')):
        return False
    cancellation = facts.get('cancellation_receipt')
    if cancellation is not None:
        return (isinstance(cancellation, dict) and cancellation.get('state') == 'completed'
                and cancellation.get('outstanding_refs') == [] and not cancellation.get('cleanup_error')
                and cancellation.get('effect_outcome') not in ('unknown', 'partial'))
    return bool(facts.get('completion_ref') or facts.get('submission_state') == 'not_started'
                and facts.get('reconciliation_state') == 'absent')


def _concurrency_settled(record, *, terminal_statuses=_TERMINAL_RUN_STATUSES):
    """终态标签不等于义务消失；只消费原步骤上的完成、取消或未提交证明。"""
    if (record.status in ('queued', 'running', 'waiting_for_agent', 'cancelling')
            or record.effect_outcome == 'partial' or getattr(record, 'outstanding_refs', ())):
        return False
    for step in record.steps:
        result = step.escalation_result
        if (result.get('cleanup_error') or result.get('outstanding_refs')
                or result.get('effect_state') in ('reserved', 'unknown')
                or result.get('effect_outcome') in ('unknown', 'partial')):
            return False
        if step.mode == 'agent_task':
            obligation = (step.status == 'waiting_for_agent' or result.get('task_id')
                or 'session_task_dispatch' in result or result.get('submission_state') == 'unknown'
                or result.get('effect_started') and result.get('submission_state') != 'not_started')
            if obligation and not agent_step_settled(step):
                return False
        elif result.get('effect_started') and record.status != 'cancelled' and not _non_agent_step_settled(step, result):
            return False
    return record.status in terminal_statuses or record.effect_outcome == 'not_started'


def has_open_obligation(record: Mapping[str, object]) -> bool:
    from ..conversation.session_tasks import _open_obligation

    if _open_obligation(record, terminal=_TERMINAL_OBLIGATION_STATUSES):
        return True
    return _is_blocking_workflow_run(_decode_run(record))


# LLM: RuntimeError是新执行锁合同；同时保留旧引擎调用方捕获ValueError的兼容性。
# 类用途: 明确说明同一工作流运行已被其它执行者持有。
class _RunBusy(HostAPIError, RuntimeError):
    def __init__(self, message, *, reentrant=False):
        self.reason_code = 'WORKFLOW_EXECUTION_REENTRANT' if reentrant else 'WORKFLOW_EXECUTION_LOCK_HELD'
        super().__init__('WORKFLOW_RUN_BUSY', 409, 'not_started',
            message=message + '；本次控制未执行，原运行可能仍在产生副作用。先读取原运行快照；需要中断时用原执行会话的/stop或已绑定取消入口，禁止重开同一运行。')
        self.details = {'reason_code': self.reason_code, 'control_started': False,
            'active_execution_may_have_effects': True,
            'recommended_action': 'wait_for_existing_operation',
            'recovery_hint': '读取原运行快照；通过原执行会话的/stop或已绑定取消入口中断，等待终态证明后再决定是否恢复，勿用新幂等键重复执行'}


# LLM: 未启动与已结清各自需要完整状态证据，queued 标签本身不能代表没有委派责任。
# 函数用途: 判定一份持久运行快照是否允许归还未启动的占位。
def _unstarted_or_settled(record):
    return (record.status == 'queued' and record.effect_outcome == 'not_started'
        and all(step.status == 'pending' and not step.escalation_result for step in record.steps)
        or _concurrency_settled(record))


# LLM: 调用方已持run.json锁，正文与中间目录始终从Owner锚点nofollow；先复制脱敏，绝不修改调用方内存。
# 函数用途: 将结构化记录以0600原子写入账本。
def _write_json(root, parts, value):
    raw = json.dumps(redact_bearer_values(payload(value)), ensure_ascii=False, indent=2, allow_nan=False)
    # 只认 data/workflow_runs/<id>/run.json；step_id 为 run 的步骤文件 steps/run.json 不是运行记录。
    run_record = len(parts) == 4 and parts[:2] == ('data', 'workflow_runs') and parts[-1] == 'run.json'
    if run_record and value.get('status') == 'succeeded':
        # 序列化和步骤写入也可能耗时；在真实终态写入口再核同一停止事实。
        raise_if_cancelled()
        if is_interrupted():
            raise InterruptedError('workflow interrupted')
    if run_record:
        from .run_list_index import commit_run
        commit_run(root, value, lambda: write_text_atomic_beneath(root, parts, raw + '\n'))
    else:
        write_text_atomic_beneath(root, parts, raw + '\n')


# LLM: Store仅过滤运行外层扩展，步骤恢复一律委托模型权威合同。
# 函数用途: 恢复强类型运行记录，不重复维护步骤字段和状态枚举。
def _decode_run(data):
    values = {key: value for key, value in data.items() if key in WorkflowRunRecord.__dataclass_fields__}
    record = WorkflowRunRecord.from_dict(values)
    for name in ('phase', 'effect_outcome', 'execution_definition_ref', 'outstanding_refs'):
        if name in data:
            setattr(record, name, data[name])
    execution_receipt(record)
    return record


def _publish_completed_run(owner_home, record, snapshot):
    """附属计时只能在全部运行锁之外发表；嵌套调用按来源仅保留最新完成值。"""
    from ..assets.workflow_store import BUSINESS_WORKFLOW_METADATA
    source = (snapshot or {}).get('descriptor', {})
    if (record.status not in ('succeeded', 'failed', 'cancelled')
            or not _concurrency_settled(record)
            or type(record.ended_at) not in (int, float)
            or not math.isfinite(record.ended_at) or record.ended_at <= 0
            or source.get('scope_layer', 'owner') != 'owner'
            or source.get('source_scope', 'owner') != 'owner'
            or source.get('owner_id') != record.owner_id
            or BUSINESS_WORKFLOW_METADATA not in source.get('metadata', {})):
        return
    # 复制Context可以遮住当前帧，但不能遮住本线程真实持锁事实。
    # 锁内完成值始终交给真实锁栈拥有的帧，ContextVar只承担跨线程归属。
    held = getattr(_HELD_LOCKS, 'paths', set())
    handoff = (getattr(_HELD_LOCKS, 'handoff', None) if held else _COMPLETION_HANDOFF.get())
    if held and handoff is None:
        raise RuntimeError('WORKFLOW_COMPLETION_LOCK_FRAME_MISSING')
    if handoff is not None and handoff.add(owner_home, record, snapshot):
        return
    if held:
        raise RuntimeError('WORKFLOW_COMPLETION_LOCK_FRAME_CLOSED')
    # 复制的上下文可以比原帧活得更久；关闭帧拒收后，本调用在锁外自行发表。
    from ..assets.workflow_store import WorkflowStore
    try:
        WorkflowStore(owner_home)._record_completed_run(record, snapshot)
    except Exception as error:
        raise WorkflowExecutionError(record, error, failure_stage='completion_clock') from error


# LLM: 运行编号先单段验证，正文IO不能依赖safe_path预检；锁与数据分工，根路径只取宿主构造参数。
# 类用途: 管理Owner下的冻结工作流定义和可恢复运行账本。
class WorkflowRunStore:
    has_open_obligation = staticmethod(has_open_obligation)

    # LLM: owner_home 必须是宿主已核验的路径，不由请求中的 owner_id 推导。
    # 函数用途: 绑定工作流运行账本的根位置。
    def __init__(self, owner_home):
        self.owner_home = Path(owner_home).absolute()
        self.root = safe_path(owner_home, 'data', 'workflow_runs')

    # LLM: 每次访问重新检查整条本地账本路径，不跟随根以下的符号链接。
    # 函数用途: 校验运行编号并返回其目录。
    def _folder(self, workflow_run_id):
        return safe_path(self.owner_home, 'data', 'workflow_runs', workflow_run_id)

    # LLM: 目录仅是兼容展示路径，不允许调用方以此绕开本Store的nofollow读写。
    # 函数用途: 返回已验证的运行目录。
    def run_dir(self, workflow_run_id):
        return self._folder(workflow_run_id)

    def _admission_parts(self, workflow_run_id, step):
        run_id = safe_path_part(workflow_run_id)
        step_id = safe_path_part(step.step_id)
        attempt = safe_path_part(step.escalation_result.get('attempt_id'))
        return ('data', 'workflow_runs', run_id, 'attempts', f'{step_id}.{attempt}.admitted')

    def admit_step_effect(self, workflow_run_id, step):
        """Record the reservation admission before publishing the individual attempt."""
        reservation = step.escalation_result.get('effect_reservation_id')
        if reservation is not None:
            try:
                self._write_admission_marker(self._reservation_parts(workflow_run_id, step, reservation))
            except FileExistsError:
                if not self.reservation_effect_marker(workflow_run_id, step):
                    raise
        self._write_admission_marker(self._admission_parts(workflow_run_id, step))

    def _reservation_parts(self, workflow_run_id, step, reservation):
        run_id = safe_path_part(workflow_run_id)
        step_id = safe_path_part(step.step_id)
        reservation = safe_path_part(reservation)
        return ('data', 'workflow_runs', run_id, 'attempts', f'{step_id}.{reservation}.dispatch-admitted')

    def _write_admission_marker(self, parts):
        descriptor = create_private_file_beneath(self.owner_home, parts)
        try:
            if not _supports_dir_fd():
                os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if _supports_dir_fd():
            for parents in (parts[:-1], parts[:-2]):
                parent = open_directory_beneath(self.owner_home, parents, require_dir_fd=True)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)

    def step_effect_marker(self, workflow_run_id, step):
        parts = self._admission_parts(workflow_run_id, step)
        marker = read_bytes_beneath(self.owner_home, parts, max_bytes=0)
        return marker is not None

    def reservation_effect_marker(self, workflow_run_id, step, *, legacy_can_rotate=False):
        reservation = step.escalation_result.get('effect_reservation_id')
        if reservation is not None:
            return read_bytes_beneath(self.owner_home, self._reservation_parts(
                workflow_run_id, step, reservation), max_bytes=0) is not None
        if self.step_effect_marker(workflow_run_id, step):
            return True
        return None if legacy_can_rotate or step.max_attempts > 1 else False

    def _recover_reserved_effects(self, record, definition):
        # 活动运行可能刚发布预约，未见标记不能被读线程当作未执行证明。
        if record.status not in ('paused_for_resume', 'failed', 'cancelled'):
            return record
        recovered = False
        retry_steps = None
        for step in record.steps:
            if step.escalation_result.get('effect_state') != 'reserved':
                continue
            if 'effect_reservation_id' not in step.escalation_result and retry_steps is None:
                retry_steps = {spec['step_id'] for spec in (definition or {}).get('steps', ()) if spec.get('retry_policy')}
            try:
                marker = self.reservation_effect_marker(record.workflow_run_id, step,
                                                        legacy_can_rotate=step.step_id in (retry_steps or ()))
            except (OSError, ValueError):
                marker = None
            settle_step_effect(step, marker=marker, interrupted=True)
            recovered = True
        if recovered:
            if any(step.escalation_result.get('effect_state') == 'unknown' for step in record.steps):
                execution_receipt(record, effect_outcome='unknown')
            elif record.effect_outcome == 'unknown' and not any(
                    step.escalation_result.get('effect_started') or step.escalation_result.get('cleanup_error')
                    for step in record.steps):
                execution_receipt(record, effect_outcome='not_started')
        return record

    # LLM: 已持锁集合限定进程和线程，同线程普通IO可重入；执行准入总是非阻塞并拒绝重入。
    # 函数用途: 让整次执行与每次账本读改写共用同一把跨平台JSON锁，纯观察不调用此门。
    @contextmanager
    def _lock(self, workflow_run_id, *, execution=False, blocking=True):
        folder = self.run_dir(workflow_run_id)
        path = folder / 'run.json'
        key = (os.getpid(), os.path.normcase(str(path)))
        held = getattr(_HELD_LOCKS, 'paths', set())
        if key in held:
            if execution:
                raise _RunBusy('工作流正在执行，不能重复续跑', reentrant=True)
            yield
            return
        ensure_private_dir(folder, canonical_root=self.owner_home)
        # worker拥有自己的真实锁栈；上游只接仍存活时交回的完成值。
        upstream = _COMPLETION_HANDOFF.get()
        handoff = getattr(_HELD_LOCKS, 'handoff', None) if held else None
        token = None
        if not held:
            handoff = _CompletionHandoff(self.owner_home, workflow_run_id, upstream)
            token = _COMPLETION_HANDOFF.set(handoff)
        primary_error = None
        try:
            try:
                with locked_json_path(path, blocking=blocking and not execution):
                    _HELD_LOCKS.paths = held | {key}
                    previous_handoff = getattr(_HELD_LOCKS, 'handoff', None)
                    _HELD_LOCKS.handoff = handoff
                    try:
                        yield
                    finally:
                        _HELD_LOCKS.paths = held
                        _HELD_LOCKS.handoff = previous_handoff
            except BlockingIOError as exc:
                raise _RunBusy('工作流正在执行，运行锁繁忙') from exc
        except BaseException as error:
            primary_error = error
            raise
        finally:
            if token is not None:
                _COMPLETION_HANDOFF.reset(token)
                handoff.finish(primary_error)

    # LLM: name只由固定文件名与安全单段编号组成；缺失记录不能冒充空JSON。
    # 函数用途: 从Owner根读取一个工作流运行账本对象。
    def _read(self, workflow_run_id, name, *, concurrent_publication=False, include_steps=True, legacy_only=False):
        if name == 'run.json' and not legacy_only:
            data = self._read_published(workflow_run_id, include_steps=include_steps)
            if data is not None:
                return data
        return self._read_legacy(workflow_run_id, name, concurrent_publication=concurrent_publication)

    def _read_legacy(self, workflow_run_id, name, *, concurrent_publication=False, max_bytes=None):
        self._folder(workflow_run_id)
        try:
            bounds = {} if max_bytes is None else {'max_bytes': max_bytes}
            raw = read_bytes_beneath(self.owner_home, ('data', 'workflow_runs', workflow_run_id, name),
                                     snapshot_retries=2 if concurrent_publication and _supports_dir_fd() else 0,
                                     **bounds)
        except FileNotFoundError:
            # 缺少整条目录与缺少叶是同一未找到事实；不把宿主内部父目录名暴露成领域错误。
            raise FileNotFoundError('工作流运行记录不存在') from None
        if raw is None:
            raise FileNotFoundError('工作流运行记录不存在')
        return json.loads(raw.decode('utf-8'))

    @staticmethod
    def _publication_parts(run_id):
        return ('data', 'workflow_runs', run_id)

    @contextmanager
    def _publication_reader(self, run_id, *, timeout=1):
        from ..io.sqlite_pool import open_budgeted_sqlite
        db = self._folder(run_id) / 'publication.sqlite3'
        try:
            require_plain_sqlite_files(db, beneath=self.owner_home)
        except FileNotFoundError:
            yield None
            return
        with closing(open_budgeted_sqlite(db, sqlite_readonly_probe_uri(db), uri=True, timeout=timeout)) as conn:
            conn.execute('BEGIN')
            yield conn

    def _published_header(self, conn, run_id, *, include_extras=True, max_bytes=None):
        if conn is None or conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='publication' AND type='table'").fetchone() is None:
            return None
        if max_bytes is None:
            row = conn.execute('SELECT body FROM publication WHERE slot=1').fetchone()
        else:
            row = conn.execute('''
                SELECT CASE WHEN length(CAST(body AS BLOB)) <= ? THEN body END FROM publication WHERE slot=1
            ''', (max_bytes,)).fetchone()
        if row is None:
            return None
        if row[0] is None:
            raise OverflowError('WORKFLOW_RUN_SNAPSHOT_READ_BUDGET')
        data = json.loads(row[0])
        if not isinstance(data, dict) or data.get('workflow_run_id') != run_id:
            raise ValueError('运行身份与目录不匹配')
        if include_extras:
            data.update({key: json.loads(value) for key, value in conn.execute('SELECT name,body FROM publication_extras')})
        return data

    def _read_published(self, run_id, *, include_steps=True, include_extras=True):
        with self._publication_reader(run_id) as conn:
            data = self._published_header(conn, run_id, include_extras=include_extras)
            if data is not None and include_steps:
                data['steps'] = [json.loads(row[0]) for row in conn.execute(
                    'SELECT body FROM published_steps ORDER BY position')]
            return data

    def read_publication_snapshot(self, run_id, *, max_bytes, max_steps):
        """同一事务读取有限的已迁移运行快照；None 表示应读取旧冻结清单。"""
        with self._publication_reader(run_id) as conn:
            data = self._published_header(conn, run_id, include_extras=False, max_bytes=max_bytes)
            if data is None:
                return None
            remaining = max_bytes - len(self._encode_publication(data).encode())
            if remaining < 0:
                raise OverflowError('WORKFLOW_RUN_SNAPSHOT_READ_BUDGET')
            steps = []
            for body, size in conn.execute("""
                SELECT CASE WHEN length(CAST(body AS BLOB)) <= ? THEN body END, length(CAST(body AS BLOB))
                FROM published_steps ORDER BY position LIMIT ?
            """, (remaining, max_steps + 1)):
                remaining -= size
                if remaining < 0 or len(steps) >= max_steps:
                    raise OverflowError('WORKFLOW_RUN_SNAPSHOT_READ_BUDGET')
                steps.append(json.loads(body))
            row = conn.execute("""
                SELECT CASE WHEN length(CAST(body AS BLOB)) <= ? THEN body END
                FROM publication_extras WHERE name='workflow_snapshot'
            """, (remaining,)).fetchone()
            if row:
                if row[0] is None:
                    raise OverflowError('WORKFLOW_RUN_SNAPSHOT_READ_BUDGET')
                data['workflow_snapshot'] = json.loads(row[0])
            data['steps'] = steps
            return data

    @contextmanager
    def _publication_writer(self, run_id):
        from .run_list_index import index_connection

        with index_connection(self.owner_home, 'publication.sqlite3', directory=self._publication_parts(run_id)) as conn:
            if conn.execute('PRAGMA user_version').fetchone()[0] == 0:
                conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
                conn.execute('PRAGMA journal_size_limit=1048576')
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS publication(slot INTEGER PRIMARY KEY CHECK(slot=1), body TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS publication_extras(name TEXT PRIMARY KEY, body TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS published_steps(step_id TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE,
                        status TEXT NOT NULL, body TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS published_steps_status ON published_steps(status, position);
                    PRAGMA user_version=1;
                """)
            conn.execute('PRAGMA cache_spill=OFF')
            conn.execute('BEGIN IMMEDIATE')
            yield conn

    @staticmethod
    def _encode_publication(value):
        return json.dumps(redact_bearer_values(payload(value)), ensure_ascii=False, allow_nan=False,
                          separators=(',', ':'))

    def _put_published_header(self, conn, head):
        for name in ('workflow_snapshot', 'control_operations', 'review_dispatch_cursor'):
            if name in head:
                conn.execute('INSERT INTO publication_extras VALUES (?,?) ON CONFLICT(name) DO UPDATE SET body=excluded.body',
                             (name, self._encode_publication(head.pop(name))))
        conn.execute('INSERT INTO publication VALUES (1,?) ON CONFLICT(slot) DO UPDATE SET body=excluded.body',
                     (self._encode_publication(head),))

    def _put_published_step(self, conn, step, position):
        conn.execute("""INSERT INTO published_steps VALUES (?,?,?,?) ON CONFLICT(step_id)
            DO UPDATE SET position=excluded.position,status=excluded.status,body=excluded.body""",
            (step['step_id'], position, step['status'], self._encode_publication(step)))

    def _replace_published_steps(self, conn, steps):
        conn.execute('DELETE FROM published_steps')
        for position, step in enumerate(steps):
            self._put_published_step(conn, step, position)

    def _commit_run_data(self, run_id, data, *, migrate=False, reconcile=False):
        parts = (*self._publication_parts(run_id), 'run.json')
        from .run_list_index import RunListIndex, WorkflowRunIndexRecoveryPending, commit_run

        if reconcile:
            index = RunListIndex(self.owner_home)
            try:
                index.replay(self, batch_size=8)
            except (WorkflowRunIndexRecoveryPending, OSError, ValueError, sqlite3.Error):
                # 待发表回执留给后续写端；索引恢复不改变本次运行的规范结果。
                pass
            try:
                index.backfill(self, batch_size=8)
            except (OSError, ValueError, sqlite3.Error):
                pass
        if not migrate and self._read_published(run_id, include_steps=False, include_extras=False) is None:
            _write_json(self.owner_home, parts, data)
            return
        if data.get('status') == 'succeeded':
            raise_if_cancelled()
            if is_interrupted():
                raise InterruptedError('workflow interrupted')
        head = {key: value for key, value in data.items() if key not in ('steps', 'confirmed_step_refs')}

        def commit():
            with self._publication_writer(run_id) as conn:
                if 'steps' in data:
                    self._replace_published_steps(conn, data['steps'])
                self._put_published_header(conn, head)
                if data.get('status') == 'succeeded':
                    raise_if_cancelled()
                    if is_interrupted():
                        raise InterruptedError('workflow interrupted')

        commit_run(self.owner_home, data, commit)

    # LLM: 文件名要校验加上.json后的长度，避免先创建残缺运行；所有写都复用本次运行锁。
    # 函数用途: 原子保存一个步骤的脱敏副本。
    def _write_step(self, workflow_run_id, step):
        safe_path(self.root, step.step_id + '.json')
        _write_json(self.owner_home, ('data', 'workflow_runs', workflow_run_id, 'steps', step.step_id + '.json'), step)

    def _validate_asset_for_run(self, record, workflow_snapshot, current, *, asset_guard=None, require_active_asset=False):
        from ..assets.delivery_contracts import AssetDisabledError
        from ..assets.workflow_store import BUSINESS_WORKFLOW_METADATA
        from .business_scope import WorkflowPolicyRefusal, workflow_state

        snap_desc = (workflow_snapshot or {}).get('descriptor', {}) if isinstance(workflow_snapshot, dict) else {}
        snap_meta = snap_desc.get('metadata', {}) if isinstance(snap_desc, dict) else {}
        is_owner_snapshot = (
            isinstance(snap_desc, dict)
            and snap_desc.get('source_scope', 'owner') == 'owner'
            and snap_desc.get('scope_layer', 'owner') == 'owner'
        )
        snap_owner = snap_desc.get('owner_id', '') if isinstance(snap_desc, dict) else ''
        # 跨源/外主已终结快照的存储写回不改本地宿主资产计时，也不能误触发本地同名资产拦截。
        foreign_source_terminal = (
            not require_active_asset
            and asset_guard is None
            and record.status in _TERMINAL_RUN_STATUSES
            and workflow_snapshot is not None
            and (
                not is_owner_snapshot
                or (
                    current is not None
                    and bool(snap_owner)
                    and snap_owner == record.owner_id
                    and bool(current.descriptor.owner_id)
                    and snap_owner != current.descriptor.owner_id
                )
            )
        )
        if foreign_source_terminal:
            return
        if current is None:
            if is_owner_snapshot and (
                require_active_asset
                or (isinstance(snap_meta, dict) and BUSINESS_WORKFLOW_METADATA in snap_meta)
            ):
                raise WorkflowPolicyRefusal('WORKFLOW_NOT_ACTIVE')
        elif is_owner_snapshot or require_active_asset:
            if BUSINESS_WORKFLOW_METADATA in current.descriptor.metadata:
                state = workflow_state(current)
                if state.get('lifecycle', 'active') != 'active':
                    raise WorkflowPolicyRefusal('WORKFLOW_RECYCLED')
                if not current.enabled:
                    raise WorkflowPolicyRefusal('WORKFLOW_NOT_ACTIVE')
                if record.owner_id and current.descriptor.owner_id and current.descriptor.owner_id != record.owner_id:
                    raise PermissionError('WORKFLOW_OWNER_MISMATCH')
                if record.scope_snapshot or record.business_context:
                    scope = state.get('scope') or {}
                    if scope.get('scope_mode') == 'unassigned':
                        raise WorkflowPolicyRefusal('WORKFLOW_UNASSIGNED')
                    if scope.get('scope_mode') == 'spaces':
                        space_id = (record.business_context or {}).get('space_id')
                        if space_id not in scope.get('space_ids', ()):
                            raise WorkflowPolicyRefusal('WORKFLOW_SPACE_MISMATCH')
            elif not current.enabled:
                raise AssetDisabledError('workflow', current.descriptor.id)
        if callable(asset_guard):
            asset_guard(current)

    # LLM: 排他创建防同编号覆盖；先经资产锁校验活跃状态与范围，再持运行锁登记并立即双解锁，绝不持锁进入步骤执行。
    # 函数用途: 新建一个运行及各步初始快照。
    def create_run(self, record, workflow_snapshot=None, *, asset_guard=None, require_active_asset=False):
        payload(record)
        for step in record.steps:
            safe_path(self.root, step.step_id + '.json')
        from ..assets.workflow_store import BUSINESS_WORKFLOW_METADATA, WorkflowStore

        snap_meta = (workflow_snapshot or {}).get('descriptor', {}).get('metadata', {}) if isinstance(workflow_snapshot, dict) else {}
        is_business_run = bool(
            require_active_asset
            or asset_guard is not None
            or record.scope_snapshot
            or record.business_context
            or (isinstance(snap_meta, dict) and BUSINESS_WORKFLOW_METADATA in snap_meta)
        )
        wf_dir = self.owner_home / 'workflows'

        def _commit_initial():
            # register_run_locked 已持有 asset_root_lock；此处必须非阻塞取运行锁，避免与运行中步骤反向抢锁形成死锁。
            with self._lock(record.workflow_run_id, blocking=False):
                raw = read_text_beneath(self.owner_home, ('data', 'workflow_runs', record.workflow_run_id, 'run.json'))
                if raw is not None:
                    raise ValueError('运行编号已存在')
                # DTO 可复制来创建不同运行；新行的 CAS 起点不能继承另一个 ID 的修订。
                record.revision = 0
                return self._save_run_locked(record, workflow_snapshot)

        deferred = None
        if is_business_run or wf_dir.exists() or wf_dir.is_symlink():
            def _guarded_commit(current):
                self._validate_asset_for_run(
                    record, workflow_snapshot, current,
                    asset_guard=asset_guard, require_active_asset=require_active_asset,
                )
                return _commit_initial()

            deferred = WorkflowStore(self.owner_home).register_run_locked(record.workflow_id, _guarded_commit)
        else:
            deferred = _commit_initial()
        if deferred is not None:
            _publish_completed_run(*deferred)

    # LLM: 仅引擎在启动、恢复和结束时调用；定义只在首次传入时替换，不跟随资产后来修改。
    # 函数用途: 保存运行全貌与所有步骤快照。
    def save_run(self, record, workflow_snapshot=None, *, expected_revision=None, resuming=False):
        deferred = self._save_run_locked(
            record, workflow_snapshot, expected_revision=expected_revision, resuming=resuming,
        )
        if deferred is not None:
            _publish_completed_run(*deferred)

    def _save_run_locked(self, record, workflow_snapshot=None, *, expected_revision=None, resuming=False):
        for step in record.steps:
            safe_path(self.root, step.step_id + '.json')
        with self._lock(record.workflow_run_id):
            try:
                data = self._read(record.workflow_run_id, 'run.json', include_steps=False)
            except FileNotFoundError:
                data = {}
            exists = bool(data)
            revision = data.get('revision', 0)
            if (record.revision != revision or expected_revision is not None and expected_revision != revision):
                raise ValueError('WORKFLOW_RUN_REVISION_CONFLICT')
            if (data.get('status') == 'cancelled' and record.status != 'cancelled'
                    or data.get('status') in ('succeeded', 'skipped') and record.status != data['status'] and not resuming
                    or data.get('status') == 'failed' and record.status in ('queued', 'running', 'waiting_for_agent') and not resuming):
                raise ValueError('WORKFLOW_RUN_TERMINAL')
            for name in ('business_context', 'scope_snapshot', 'scope_revision'):
                if exists and data.get(name, {} if name != 'scope_revision' else 0) != getattr(record, name):
                    raise ValueError('WORKFLOW_RUN_BINDING_IMMUTABLE')
            data.update(_run_payload(record))
            data['revision'] = revision + 1
            if workflow_snapshot is not None:
                data['workflow_snapshot'] = payload(workflow_snapshot)
            if not exists:
                for step in record.steps:
                    self._write_step(record.workflow_run_id, step)
            self._commit_run_data(record.workflow_run_id, data, migrate=exists, reconcile=True)
            record.revision = revision + 1
            # 先有原运行的耐久完成证明；返回给最外层在运行锁及资产锁之外发表附属计时。
            if record.status in ('succeeded', 'failed', 'cancelled'):
                return (self.owner_home, deepcopy(record), data.get('workflow_snapshot'))
        return None

    def save_step_result(self, workflow_run_id, step_record, *, resuming=False, known_run=None):
        """在一个事务内推进步骤与运行修订；known_run 可复用同代运行的调用方快照。"""
        with self._lock(workflow_run_id):
            updated = self._publish_step(workflow_run_id, step_record, resuming=resuming)
            if (known_run is not None and known_run.workflow_run_id == workflow_run_id
                    and known_run.revision == updated[0]['revision'] - 1
                    and updated[0]['status'] not in ('paused_for_resume', 'failed', 'cancelled')):
                data, step = updated
                record = _decode_run(data)
                record.steps = tuple(step if old.step_id == step.step_id else old for old in known_run.steps)
                confirmed = []
                for item in record.steps:
                    if item.status not in _SUCCESSFUL_STEPS:
                        break
                    confirmed.append(item.step_id)
                record.confirmed_step_refs = tuple(confirmed)
                return record
            return self.load_run(workflow_run_id)

    def _publish_step(self, run_id, step, *, resuming=False, watermark=None):
        safe_path(self.root, step.step_id + '.json')
        with self._publication_writer(run_id) as conn:
            data = self._published_header(conn, run_id, include_extras=False)
            if data is None:
                data = self._legacy_run_snapshot(run_id)
                initial_steps = data.pop('steps', ())
                self._replace_published_steps(conn, initial_steps)
                data['completed_steps'] = sum(item['status'] in _SUCCESSFUL_STEPS for item in initial_steps)
                data.pop('confirmed_step_refs', None)
            row = conn.execute('SELECT position,body FROM published_steps WHERE step_id=?',
                               (step.step_id,)).fetchone()
            if row is None:
                raise ValueError('运行中不存在该步骤')
            position, before = row[0], json.loads(row[1])
            previous = StepExecutionRecord.from_dict(before)
            if watermark is not None:
                value, publication, attempt_id = watermark
                step = replace(previous, watermark=payload(value))
                if publication is not None:
                    facts = previous.escalation_result
                    old_publication = facts.get('watermark_publication')
                    if (facts.get('attempt_id', '') != attempt_id or not old_publication
                            or old_publication['value'] != value
                            or previous.status not in ('succeeded', 'escalated_recovered')):
                        raise ValueError('WORKFLOW_RUN_REVISION_CONFLICT')
                    if old_publication['state'] == 'published':
                        return data, previous
                    step.escalation_result = {**facts, 'watermark_publication': publication}
            else:
                old_facts, new_facts = previous.escalation_result, step.escalation_result
                if (old_facts.get('watermark_publication', {}).get('state') == 'published'
                        and old_facts.get('attempt_id') == new_facts.get('attempt_id')):
                    step = replace(step, watermark=previous.watermark, escalation_result={
                        **new_facts, 'watermark_publication': old_facts['watermark_publication']})
                if (payload(previous) != payload(step) and (data['status'] == 'cancelled'
                        or data['status'] in ('succeeded', 'failed', 'skipped') and not resuming)):
                    raise ValueError('WORKFLOW_RUN_TERMINAL')
                if (not resuming and new_facts.get('retry', {}).get('consumed_budget', 0)
                        < old_facts.get('retry', {}).get('consumed_budget', 0)):
                    raise ValueError('WORKFLOW_RUN_REVISION_CONFLICT')
                data.update(current_step_id=step.step_id, phase='step_publish')
                if step.escalation_result.get('effect_started') or step.status not in ('pending', 'running'):
                    data['effect_outcome'] = 'unknown'
                else:
                    data.setdefault('effect_outcome', 'not_started')
            data['revision'] = data.get('revision', 0) + 1
            data['completed_steps'] = (data.get('completed_steps', 0)
                                       + (step.status in _SUCCESSFUL_STEPS) - (previous.status in _SUCCESSFUL_STEPS))
            self._put_published_step(conn, payload(step), position)
            self._put_published_header(conn, data)
            return data, step

    def reserve_step_retry(self, workflow_run_id, step, *, expected_attempt_id):
        """原运行锁内比较尝试身份和预算；只有获胜者获得下一次派发权。"""
        facts = step.escalation_result
        retry = facts['retry']
        if (retry['state'] != 'waiting' or facts['attempt_id'] == expected_attempt_id
                or retry['replay_proof'] != 'not_started' or not math.isfinite(retry['next_eligible_at'])):
            raise ValueError('无效的工作流重试预约')
        with self._lock(workflow_run_id):
            current = self.load_run(workflow_run_id)
            previous = next((s for s in current.steps if s.step_id == step.step_id), None)
            if current.status != 'running' or previous is None or previous.status in (
                    'succeeded', 'escalated_recovered', 'skipped', 'waiting_for_agent'):
                return None
            before = previous.escalation_result
            consumed = before.get('retry', {}).get('consumed_budget', 0)
            if ((before.get('attempt_id') or expected_attempt_id) != expected_attempt_id
                    or consumed + 1 != retry['consumed_budget']
                    or retry['consumed_budget'] >= step.max_attempts):
                return None
            return self.save_step_result(workflow_run_id, step)

    def start_step_retry(self, workflow_run_id, step, *, observed_at):
        """Claim the same eligible reservation under the run CAS before dispatch."""
        with self._lock(workflow_run_id):
            current = self.load_run(workflow_run_id)
            previous = next((item for item in current.steps if item.step_id == step.step_id), None)
            if current.status != 'running' or previous is None:
                return None
            before, after = previous.escalation_result, step.escalation_result
            waiting = before.get('retry', {})
            if (previous.status not in ('pending', 'running', 'paused_for_resume') or waiting.get('state') != 'waiting'
                    or step.status != 'running' or step.attempt_count != previous.attempt_count
                    or before.get('attempt_id') != after.get('attempt_id') or waiting.get('replay_proof') != 'not_started'
                    or not math.isfinite(observed_at) or waiting['next_eligible_at'] > observed_at
                    or after.get('retry') != {**waiting, 'state': 'running'}):
                return None
            return self.save_step_result(workflow_run_id, step)

    def begin_control(self, workflow_run_id, *, action, operation_key, expected_revision, intent=None,
                      terminal_agent_reconciliation=False):
        """恢复/取消沿原 run.json 记同键意图，不能用 updated_at 或第二任务账当版本。"""
        if not isinstance(operation_key, str) or not 0 < len(operation_key.encode()) <= 256:
            raise ValueError('IDEMPOTENCY_KEY_REQUIRED')
        fingerprint = hashlib.sha256(json.dumps(intent, sort_keys=True, ensure_ascii=False,
                                                 allow_nan=False).encode()).hexdigest()
        with self._lock(workflow_run_id):
            data = self._read(workflow_run_id, 'run.json')
            operations = data.setdefault('control_operations', {})
            previous = operations.get(operation_key)
            if previous is not None:
                if (previous['action'] != action or previous['expected_revision'] != expected_revision
                        or previous.get('intent') != fingerprint):
                    raise ValueError('IDEMPOTENCY_CONFLICT')
                return previous['state'] == 'completed', (_decode_run(previous['receipt'])
                    if previous.get('receipt') else self.load_run(workflow_run_id))
            if type(expected_revision) is not int or expected_revision != data.get('revision', 0):
                raise ValueError('WORKFLOW_RUN_REVISION_CONFLICT')
            operations[operation_key] = {'action': action, 'intent': fingerprint,
                                        'expected_revision': expected_revision, 'state': 'pending'}
            if terminal_agent_reconciliation:
                operations[operation_key]['terminal_agent_reconciliation'] = True
            data['revision'] = data.get('revision', 0) + 1
            self._commit_run_data(workflow_run_id, data)
            return False, self.load_run(workflow_run_id)

    def complete_control(self, workflow_run_id, operation_key):
        with self._lock(workflow_run_id):
            data = self._read(workflow_run_id, 'run.json')
            operation = data['control_operations'][operation_key]
            if operation['state'] != 'completed':
                operation['state'] = 'completed'
                data['revision'] = data.get('revision', 0) + 1
                receipt = _run_payload(self.load_run(workflow_run_id))
                receipt['revision'] = data['revision']
                operation['receipt'] = receipt
                self._commit_run_data(workflow_run_id, data)
            return _decode_run(operation['receipt']) if operation.get('receipt') else self.load_run(workflow_run_id)

    # LLM: 序号先在原run锁内持久预留再发事件；revision与调用者同步，崩溃只允许序号有缺口而不重复。
    # 函数用途: 为同一运行领取一个耐久单调的进度序号。
    def reserve_progress_seq(self, workflow_run_id):
        with self._lock(workflow_run_id):
            data = self._read_published(workflow_run_id, include_steps=False, include_extras=False)
            if data is None:
                data = self._read_legacy(workflow_run_id, 'run.json')
                data['progress_seq'] = data.get('progress_seq', 0) + 1
                data['revision'] = data.get('revision', 0) + 1
                self._commit_run_data(workflow_run_id, data)
            else:
                with self._publication_writer(workflow_run_id) as conn:
                    data['progress_seq'] = data.get('progress_seq', 0) + 1
                    data['revision'] += 1
                    self._put_published_header(conn, data)
            return data['progress_seq'], data['revision']

    def compare_review_dispatch_cursor(self, run, *, next_cursor):
        """核对原候选所在的运行修订和旧游标，提交终态前缀或本批准入。"""
        run_id = run.workflow_run_id
        expected_cursor = run._review_dispatch_cursor
        with self._lock(run_id, blocking=False):
            with self._publication_reader(run_id) as conn:
                data = self._published_header(conn, run_id, include_extras=False)
                legacy = data is None
                if legacy:
                    data = self._read_legacy(run_id, 'run.json')
                    cursor = data.get('review_dispatch_cursor')
                else:
                    row = conn.execute("SELECT body FROM publication_extras WHERE name='review_dispatch_cursor'").fetchone()
                    cursor = json.loads(row[0]) if row else None
            if (data.get('revision', 0) != run.revision or data.get('owner_id') != run.owner_id
                    or data.get('workflow_run_id') != run_id or data.get('status') != 'failed'
                    or data.get('failed_step_id') != run.failed_step_id or cursor != expected_cursor):
                return False
            if next_cursor != cursor:
                if legacy:
                    self._commit_run_data(run_id, {**data, 'review_dispatch_cursor': next_cursor})
                else:
                    with self._publication_writer(run_id) as conn:
                        conn.execute("INSERT INTO publication_extras VALUES ('review_dispatch_cursor', ?) "
                                     'ON CONFLICT(name) DO UPDATE SET body=excluded.body',
                                     (self._encode_publication(next_cursor),))
            return True

    # LLM: 准入回执附着原run，不更改run CAS或授予执行权；独立叶文件避免与已启动worker的步骤写回竞争。
    # 函数用途: 原run锁内保存一次可供同键重试读取的并发决策。
    def save_admission_receipt(self, workflow_run_id, receipt):
        value = payload(receipt)
        if not isinstance(value, dict) or value.get('status') not in ('queued', 'skipped'):
            raise ValueError('并发准入回执必须是queued或skipped对象')
        with self._lock(workflow_run_id):
            self._read(workflow_run_id, 'run.json')
            _write_json(self.owner_home, ('data', 'workflow_runs', workflow_run_id, 'admission.json'), value)

    # LLM: 仅读原run的说明性回执，缺失不推断准入或重建callback；终态仍只以原run.json为准。
    # 函数用途: 为业务幂等命中恢复原并发回执。
    def load_admission_receipt(self, workflow_run_id):
        with self._lock(workflow_run_id):
            self._read(workflow_run_id, 'run.json')
            try:
                return self._read(workflow_run_id, 'admission.json')
            except FileNotFoundError:
                return None

    def _concurrency_claim(self, lease):
        """精确比对原 run 的占位证明；私有元数据不推进业务 CAS。"""
        data = self._read(lease.record['run_id'], 'run.json')
        proof = data.get('concurrency_claim')
        if (data.get('workflow_run_id') != lease.record['run_id']
                or data.get('workflow_id') != lease.record.get('asset_id') or not isinstance(proof, dict)
                or proof.get('schema') != 'workflow-concurrency-lifecycle.v1'
                or proof.get('record') != lease.record or proof.get('stamp') != list(lease.stamp)):
            raise ValueError('WORKFLOW_CONCURRENCY_CLAIM_MISMATCH')
        return data, proof

    # LLM: 只核原作用域内的完整记录与文件身份；缺失与被新代替换不等于原租约仍持有叶。
    # 函数用途: 验证租约格式，并查询当前叶是否仍属于该准确代次。
    def _claim_leaf_holds(self, lease):
        from ..common.nofollow_fs import open_directory_beneath
        from .concurrency_policy import _claim, _scope
        record = lease.record
        if (not isinstance(record, dict) or record.get('schema') != 'workflow-concurrency-claim.v1'
                or record.get('lifecycle') != 'workflow' or record.get('policy') not in ('skip_if_running', 'queue')
                or type(record.get('nonce')) is not str or len(record['nonce']) != 32
                or any(c not in '0123456789abcdef' for c in record['nonce'])
                or len(lease.stamp) != 2 or any(type(n) is not int or n < 0 for n in lease.stamp)):
            raise ValueError('WORKFLOW_CONCURRENCY_CLAIM_MISMATCH')
        scope = _scope(self.owner_home, 'workflow', record.get('asset_id'), record.get('run_id'))
        try:
            parent = open_directory_beneath(scope.root, scope.parts, require_dir_fd=True)
        except FileNotFoundError:
            return False
        try:
            current = _claim(scope, parent)
            return current is not None and current.stamp == lease.stamp and current.record == record
        finally:
            os.close(parent)

    # LLM: 调用方持非阻塞运行锁及资产 gate；只有彻底缺证明、准确叶、死亡身份与无未结工作可恢复。
    # 函数用途: 为创建后尚未绑定就退出的原代次补写可释放证明，不启动回调。
    def _recover_bootstrap_claim(self, lease):
        data = self._read(lease.record['run_id'], 'run.json')
        if 'concurrency_claim' in data:
            return
        self._release_unbound_claim(data, lease)

    # LLM: 前代必须已由严格 reader 确认 released；只能结清另一准确死亡新代，不覆盖任何旧未决责任。
    # 函数用途: 恢复已完成运行续跑在新代绑定前退出的交接窗口。
    def _recover_released_bootstrap_claim(self, lease):
        data = self._read(lease.record['run_id'], 'run.json')
        previous = data.get('concurrency_claim')
        if not isinstance(previous, dict) or previous.get('phase') != 'released':
            return
        old = self._previous_claim_lease(data, lease)
        if old == lease or self._claim_leaf_holds(old):
            return
        self._release_unbound_claim(data, lease)

    # LLM: 当前run/asset先锚定，再允许严格reader按旧租约取数；外来合法proof不能借另一个run通过。
    # 函数用途: 从当前规范账本取得并核验同一运行的旧租约，不产生任何写入。
    def _previous_claim_lease(self, data, lease):
        from .concurrency_policy import _Lease
        proof = data.get('concurrency_claim')
        record = proof.get('record') if isinstance(proof, dict) else None
        if (data.get('workflow_run_id') != lease.record.get('run_id')
                or data.get('workflow_id') != lease.record.get('asset_id') or not isinstance(record, dict)
                or record.get('run_id') != data['workflow_run_id']
                or record.get('asset_id') != data['workflow_id']):
            raise ValueError('WORKFLOW_CONCURRENCY_CLAIM_MISMATCH')
        try:
            old = _Lease(record, tuple(proof['stamp']))
            self._concurrency_claim(old)
        except (KeyError, TypeError) as exc:
            raise ValueError('WORKFLOW_CONCURRENCY_CLAIM_MISMATCH') from exc
        return old

    # LLM: 两种 bootstrap 分支共用准确叶、身份与双快照义务核验，构造规则与绑定失败清理一致。
    # 函数用途: 为已证未启动或结清的死亡新代持久化待释放证明。
    def _release_unbound_claim(self, data, lease):
        if (data.get('workflow_run_id') != lease.record.get('run_id')
                or data.get('workflow_id') != lease.record.get('asset_id') or not self._claim_leaf_holds(lease)):
            raise ValueError('WORKFLOW_CONCURRENCY_CLAIM_MISMATCH')
        from .concurrency_policy import _identity_live
        if _identity_live(lease.record.get('identity')) is not False:
            return
        # 步骤独立叶与 run.json 任一仍记未结责任，都不能靠另一份前像覆盖来放行。
        if not all(_unstarted_or_settled(record) for record in (
                _decode_run(data), self.load_run(lease.record['run_id']))):
            return
        data['concurrency_claim'] = {'schema': 'workflow-concurrency-lifecycle.v1',
            'record': payload(lease.record), 'stamp': list(lease.stamp), 'phase': 'release_pending'}
        self._commit_run_data(lease.record['run_id'], data)

    # LLM: 新绑定和失败清理都先锚定并严格核验已有证明；released也不能借外来记录跳过核验。
    # 函数用途: 核验同运行前代，在旧叶已消失或换代后以一次重试收敛原 release_pending。
    def _settle_previous_release(self, data, lease):
        if 'concurrency_claim' not in data:
            return data
        old = self._previous_claim_lease(data, lease)
        previous = data.get('concurrency_claim')
        if previous['phase'] != 'release_pending':
            return data
        if self._claim_leaf_holds(old):
            return data
        for attempt in range(2):
            try:
                self._ack_concurrency_release(old)
                break
            except OSError:
                if attempt:
                    raise
        return self._read(old.record['run_id'], 'run.json')

    # LLM: 只在原run锁内绑定同Owner/资产/租约；callback身份来自本机原语，恢复不沿用老进程身份。
    # 函数用途: 将准确占位和当前回调进程写入原运行，不改变业务版本或执行结果。
    def _bind_concurrency_claim(self, lease):
        """在执行前将准确 nonce/文件身份附到原账本，不授予新的执行权限。"""
        run_id = lease.record['run_id']
        with self._lock(run_id):
            data = self._settle_previous_release(self._read(run_id, 'run.json'), lease)
            previous = data.get('concurrency_claim')
            if data.get('workflow_run_id') != run_id or data.get('workflow_id') != lease.record.get('asset_id'):
                raise ValueError('WORKFLOW_CONCURRENCY_CLAIM_MISMATCH')
            if previous and previous.get('phase') != 'released':
                self._concurrency_claim(lease)
                if previous.get('phase') != 'retained':
                    raise ValueError('WORKFLOW_CONCURRENCY_CLAIM_BUSY')
            from .concurrency_policy import _self_identity
            identity = _self_identity()
            if identity is None:
                raise ValueError('WORKFLOW_CONCURRENCY_IDENTITY_UNAVAILABLE')
            data['concurrency_claim'] = {'schema': 'workflow-concurrency-lifecycle.v1',
                'record': payload(lease.record), 'stamp': list(lease.stamp), 'phase': 'executing',
                'callback_identity': identity}
            self._commit_run_data(run_id, data)

    # LLM: 调用栈已证明本次callback未进入；读回已提交绑定，只清同代或已释放前代，未知原责任保持占用。
    # 函数用途: 绑定失败时先持久化准确清理证明，或把原运行未结义务恢复为retained。
    def _abort_concurrency_binding(self, lease):
        run_id = lease.record['run_id']
        with self.execution_lock(run_id):
            data = self._settle_previous_release(self._read(run_id, 'run.json'), lease)
            if data.get('workflow_run_id') != run_id or data.get('workflow_id') != lease.record.get('asset_id'):
                raise ValueError('WORKFLOW_CONCURRENCY_CLAIM_MISMATCH')
            previous = data.get('concurrency_claim')
            if previous and previous.get('phase') != 'released':
                self._concurrency_claim(lease)
            record = self.load_run(run_id)
            unstarted = (record.status == 'queued' and record.effect_outcome == 'not_started'
                and all(step.status == 'pending' and not step.escalation_result for step in record.steps))
            phase = 'release_pending' if unstarted or _concurrency_settled(record) else 'retained'
            if not previous or previous.get('phase') == 'released':
                data['concurrency_claim'] = {'schema': 'workflow-concurrency-lifecycle.v1',
                    'record': payload(lease.record), 'stamp': list(lease.stamp), 'phase': phase}
            else:
                previous['phase'] = phase
            self._commit_run_data(run_id, data)
            return phase

    # LLM: 本次callback确已退出；已发表release_pending/released不倒退，原步骤责任仍是唯一结算依据。
    # 函数用途: 在删除占位之前把退出与义务结算结果保存在原run。
    def _finish_concurrency_claim(self, lease):
        """回调返回后仍核规范步骤义务；未知责任保留，占位删除前先持久化清理证明。"""
        run_id = lease.record['run_id']
        with self._lock(run_id):
            data, proof = self._concurrency_claim(lease)
            if proof['phase'] in ('release_pending', 'released'):
                return proof['phase']
            canonical = self.load_run(run_id)
            unstarted = (lease.record.get('initial_run') is True and canonical.status == 'queued'
                         and all(_unstarted_or_settled(candidate) for candidate in (_decode_run(data), canonical)))
            phase = 'release_pending' if unstarted or _concurrency_settled(canonical) else 'retained'
            if proof['phase'] != phase:
                proof['phase'] = phase
                self._commit_run_data(run_id, data)
            return phase

    # LLM: 准入非阻塞核原run和完整租约；可靠进程退出才恢复，非终态或未知委派责任只保留retained。
    # 函数用途: 查询准确阶段，并按需恢复死亡回调留下的规范清理证明。
    def _concurrency_claim_phase(self, lease, *, recover_exited=False):
        # 准入门不能等待正持运行锁的回调，否则等待者无法交还回调所等的事件。
        with self.execution_lock(lease.record['run_id']):
            if recover_exited:
                self._recover_released_bootstrap_claim(lease)
                self._recover_bootstrap_claim(lease)
            data, proof = self._concurrency_claim(lease)
            if recover_exited and proof['phase'] in ('executing', 'retained'):
                from .concurrency_policy import _identity_live
                identity = proof.get('callback_identity', lease.record.get('identity'))
                if _identity_live(identity) is False:
                    record = self.load_run(lease.record['run_id'])
                    terminal = record.status in ('succeeded', 'failed', 'skipped', 'cancelled') and _concurrency_settled(record)
                    queued_start = lease.record.get('initial_run') is True and record.status == 'queued'
                    unstarted = queued_start and all(_unstarted_or_settled(candidate)
                                                     for candidate in (_decode_run(data), record))
                    phase = 'release_pending' if terminal or unstarted else 'retained'
                    if proof['phase'] != phase:
                        proof['phase'] = phase
                        self._commit_run_data(lease.record['run_id'], data)
            return proof['phase']

    # LLM: 只读原run.json里的准入证明，复用pid+内核出生身份核验；EPERM、异域、缺身份都按未知返回False，绝不判活运行为死。
    # 函数用途: 调用方已持该运行执行锁时，判断其准入证明记录的执行进程是否已确证退出。
    def holder_process_exited(self, workflow_run_id) -> bool:
        from .concurrency_policy import _identity_live

        proof = self._read(workflow_run_id, 'run.json').get('concurrency_claim') or {}
        if proof.get('phase') not in ('executing', 'retained'):
            return False
        return _identity_live(proof.get('callback_identity', (proof.get('record') or {}).get('identity'))) is False

    # LLM: ACK可在替换后报错重放；已确认同代不重复写，不接受其它阶段或不同租约。
    # 函数用途: 幂等确认已不再持叶的准确释放代次。
    def _ack_concurrency_release(self, lease):
        """准确占位已不在当前叶后才确认；未确认的证明继续保存在原 run。"""
        run_id = lease.record['run_id']
        with self._lock(run_id):
            data, proof = self._concurrency_claim(lease)
            if proof['phase'] == 'released':
                return
            if proof['phase'] != 'release_pending':
                raise ValueError('WORKFLOW_CONCURRENCY_RELEASE_UNCONFIRMED')
            proof['phase'] = 'released'
            self._commit_run_data(run_id, data)

    def _concurrency_policy(self, workflow_run_id):
        data = self._read(workflow_run_id, 'run.json', concurrent_publication=True)
        if data['workflow_run_id'] != workflow_run_id:
            raise ValueError('运行身份与目录不匹配')
        return data.get('concurrency_claim', {}).get('record', {}).get('policy', 'allow')

    # LLM: 兼容任务指定的步骤保存名，不新增另一套存储格式或锁。
    # 函数用途: 通过同一原子保存链写入步骤记录。
    def save_step_record(self, workflow_run_id, step_record):
        return self.save_step_result(workflow_run_id, step_record)

    # LLM: 独立步骤快照优先；只读已登记的步骤，不因目录里多出文件执行新步骤。
    # 函数用途: 加载运行并补齐最后一次原子发表的步骤结果。
    def load_run(self, workflow_run_id):
        data = self._read_published(workflow_run_id)
        if data is None:
            data = self._legacy_run_snapshot(workflow_run_id)
            # 迁移过程中旧快照保持完整，可直接线性化于首次检查 SQLite 之前。
        run = self._recover_reserved_effects(_decode_run(data), data.get('workflow_snapshot'))
        run._review_dispatch_cursor = data.get('review_dispatch_cursor')
        return run

    def _legacy_run_snapshot(self, workflow_run_id):
        # 执行锁仍保护唯一执行体；原子发表的只读快照不能排在整段脚本/LLM之后。
        # 保留旧独立步骤恢复优先级；发现run修订交错时有界重读，最终退回完整run行。
        for _attempt in range(3):
            data = self._read(workflow_run_id, 'run.json', concurrent_publication=True, legacy_only=True)
            if data['workflow_run_id'] != workflow_run_id:
                raise ValueError('运行身份与目录不匹配')
            for index, step in enumerate(data.get('steps', ())):
                safe_path(self.root, step['step_id'] + '.json')
                raw = read_bytes_beneath(self.owner_home,
                    ('data', 'workflow_runs', workflow_run_id, 'steps', step['step_id'] + '.json'),
                    snapshot_retries=2 if _supports_dir_fd() else 0)
                if raw is not None:
                    snapshot = json.loads(raw)
                    if snapshot['step_id'] != step['step_id']:
                        raise ValueError('步骤身份与目录不匹配')
                    data['steps'][index] = snapshot
            latest = self._read(workflow_run_id, 'run.json', concurrent_publication=True, legacy_only=True)
            if latest['workflow_run_id'] != workflow_run_id:
                raise ValueError('运行身份与目录不匹配')
            if latest.get('revision', 0) == data.get('revision', 0):
                return data
        return latest

    # LLM: 只加载run.json登记的步骤，不消费额外叶子，不把磁盘文件名当新的执行指令。
    # 函数用途: 按运行定义顺序返回恢复后的步骤记录。
    def load_step_records(self, workflow_run_id):
        return self.load_run(workflow_run_id).steps

    # 写方可能同时发表run.json；在同一可信目录内有限重读正常的原子替换，路径或身份错误仍须暴露。
    # DAG父线程持执行锁等worker，worker核验此定义时不能反向等待父锁；写入/CAS/执行互斥仍走原锁。
    def load_workflow_snapshot(self, workflow_run_id):
        data = self._read(workflow_run_id, 'run.json', concurrent_publication=True, include_steps=False)
        if data['workflow_run_id'] != workflow_run_id:
            raise ValueError('运行身份与目录不匹配')
        snapshot = data['workflow_snapshot']
        if snapshot['descriptor']['id'] != data['workflow_id']:
            raise ValueError('冻结定义身份与运行不匹配')
        return snapshot

    # LLM: 使用共用JSON锁而非直接fcntl；非阻塞失败抛RuntimeError，内部读写复用本线程已经持有的锁。
    # 函数用途: 防止多个执行者重复续跑同一个工作流运行。
    @contextmanager
    def execution_lock(self, workflow_run_id):
        with self._lock(workflow_run_id, execution=True):
            yield

    def list_page(self, *, limit=50, cursor=None):
        """按原规范目录续进，覆盖所有状态和未迁移运行。"""
        from ..user_space.directory_paging import directory_page

        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('limit必须为1到100的严格整数')
        parts = ('data', 'workflow_runs')
        names, position, complete = directory_page(
            self.owner_home, parts, cursor or {}, limit, require_dir_fd=False,
        )
        rows = []
        for name in names:
            candidate = self.root / name
            mode = candidate.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError('工作流运行目录包含链接')
            if not stat.S_ISDIR(mode):
                continue
            data = self._read(name, 'run.json', concurrent_publication=True)
            if data.get('workflow_run_id') != name:
                raise ValueError('运行身份与目录不匹配')
            if data.get('status') in ('paused_for_resume', 'failed', 'cancelled') and any(
                    step.get('escalation_result', {}).get('effect_state') == 'reserved' for step in data.get('steps', ())):
                data = {**data, **_run_payload(self.load_run(name))}
            rows.append(data)
        return {'items': rows, 'next_cursor': None if complete else position, 'coverage': 'complete',
                'read_count': position.get('last_scanned', 0)}

    def status_page(self, workflow_id=None, *, statuses, limit=50, after=None):
        """查询活动运行的一页权威摘要，读取期间不迁移或重放任何索引。"""
        from .run_list_index import RunListIndex, _run_keyset_cursor

        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('limit 必须为 1 到 100 的整数')
        if not statuses or not all(isinstance(item, str) and item for item in statuses):
            raise ValueError('statuses 必须提供至少一个状态')
        after = _run_keyset_cursor(after)
        index = RunListIndex(self.owner_home)
        page = {'runs': [], 'coverage': 'complete', 'truncated': False, 'next_cursor': None,
                'read_count': 0, 'issues': []}
        try:
            candidates, incomplete = index.status_page(workflow_id, tuple(dict.fromkeys(statuses)),
                                                        after=after, limit=limit + 1)
        except (FileNotFoundError, sqlite3.Error) as exc:
            page.update(coverage='partial', issues=[{'code': 'WORKFLOW_RUN_INDEX_UNAVAILABLE',
                                                     'error_type': type(exc).__name__}])
            return page
        if incomplete:
            page.update(coverage='partial', issues=[{'code': 'WORKFLOW_RUN_INDEX_RECOVERY_PENDING'}])
        if len(candidates) > limit:
            last_id, sort_time = candidates[limit - 1]
            page.update(truncated=True, next_cursor=(sort_time, last_id))
        for run_id, sort_time in candidates[:limit]:
            page['read_count'] += 1
            try:
                data = self._status_snapshot(run_id)
            except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
                page['issues'].append({'code': 'WORKFLOW_RUN_SNAPSHOT_UNAVAILABLE', 'error_type': type(exc).__name__})
                page['coverage'] = 'partial'
                continue
            started_at = data.get('started_at') if isinstance(data, dict) else None
            if (type(started_at) not in (int, float) or -started_at != sort_time
                    or data.get('workflow_run_id') != run_id or data.get('status') not in statuses
                    or workflow_id is not None and data.get('workflow_id') != workflow_id):
                page['issues'].append({'code': 'WORKFLOW_RUN_INDEX_GENERATION_CHANGED'})
                page['coverage'] = 'partial'
                continue
            page['runs'].append(data)
        return page

    def _status_snapshot(self, run_id):
        with self._publication_reader(run_id, timeout=0) as conn:
            data = self._published_header(conn, run_id, include_extras=False, max_bytes=256 * 1024)
            if data is not None:
                row = conn.execute('''
                    SELECT step_id, status, json_extract(body,'$.batches_summary') FROM published_steps
                    WHERE position = COALESCE(
                        (SELECT position FROM published_steps WHERE status='running' ORDER BY position LIMIT 1),
                        MIN(
                            COALESCE((SELECT position FROM published_steps WHERE status='pending'
                                      ORDER BY position LIMIT 1), 9223372036854775807),
                            COALESCE((SELECT position FROM published_steps WHERE status='paused_for_resume'
                                      ORDER BY position LIMIT 1), 9223372036854775807)))
                ''').fetchone()
                data['steps'] = [{'step_id': row[0], 'status': row[1],
                                  'batches_summary': json.loads(row[2]) if row[2] else None}] if row else []
                return data
        return self._read_legacy(run_id, 'run.json', concurrent_publication=True, max_bytes=256 * 1024)

    def sample_runs_readonly(self, *, workflow_id, limit, after=None):
        """按工作流时间和运行 ID 读取有界候选页，事实仍由原快照核验。"""
        from .run_list_index import RunListIndex, _run_keyset_cursor

        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('limit必须为1到100的严格整数')
        if not isinstance(workflow_id, str) or not workflow_id or len(workflow_id.encode()) > 128:
            raise ValueError('workflow_id必须为非空有界引用')
        after = _run_keyset_cursor(after)
        index = RunListIndex(self.owner_home)
        if index.path.exists() or index.path.is_symlink() or after is not None:
            return self._sample_index_page(index, workflow_id, limit, after)
        # 旧目录仍可做原有有界只读采样，等待正常发布入口建立索引。
        return self._sample_legacy_prefix(workflow_id, limit)

    def _sample_index_page(self, index, workflow_id, limit, after):
        result = {'runs': [], 'coverage': 'complete', 'truncated': False, 'next_cursor': None,
                  'scan_limit': limit + 1, 'scan_count': 0, 'read_limit': limit,
                  'read_count': 0, 'max_file_bytes': 256 * 1024, 'errors': [],
                  'sampling_mode': 'workflow_time_keyset_run_snapshots', 'latest_guaranteed': False}

        def incomplete(code, error=None):
            result['coverage'] = 'partial'
            result['errors'].append({'code': code, 'error_type': type(error).__name__ if error else ''})

        try:
            candidates, pending = index.health_page(workflow_id, after=after, limit=limit + 1)
        except PermissionError:
            raise
        except (OSError, sqlite3.Error, ValueError) as error:
            incomplete('WORKFLOW_HEALTH_READ_FAILED', error)
            result['coverage'] = 'unknown'
            return result

        result['scan_count'] = len(candidates)
        if pending:
            incomplete('WORKFLOW_RUN_INDEX_RECOVERY_PENDING')
        if after is not None or len(candidates) > limit:
            result['coverage'] = 'partial'
        if len(candidates) > limit:
            last_id, sort_time = candidates[limit - 1]
            result.update(truncated=True, next_cursor=(sort_time, last_id))
        for run_id, sort_time in candidates[:limit]:
            try:
                self._folder(run_id)
                result['read_count'] += 1
                snapshot = self.read_publication_snapshot(run_id, max_bytes=result['max_file_bytes'], max_steps=1000)
                if snapshot is None:
                    raw = read_bytes_beneath(self.owner_home, ('data', 'workflow_runs', run_id, 'run.json'),
                                             max_bytes=result['max_file_bytes'], require_dir_fd=True)
                    if raw is None:
                        incomplete('RUN_SNAPSHOT_MISSING')
                        continue
                    snapshot = json.loads(raw)
                row = _decode_run(snapshot)
                if row.workflow_run_id != run_id or row.workflow_id != workflow_id or -row.started_at != sort_time:
                    incomplete('RUN_IDENTITY_MISMATCH')
                    continue
                result['runs'].append(row)
            except PermissionError:
                raise
            except (OSError, ValueError, TypeError, KeyError, UnicodeError, OverflowError, sqlite3.Error) as error:
                incomplete('RUN_SNAPSHOT_UNREADABLE', error)
        return result

    def _sample_legacy_prefix(self, workflow_id, limit):
        from ..common.nofollow_fs import open_directory_beneath

        result = {'runs': [], 'coverage': 'complete', 'truncated': False,
            'scan_limit': max(16, limit * 4), 'scan_count': 0, 'read_limit': limit,
            'read_count': 0, 'max_file_bytes': 256 * 1024, 'errors': [],
            'sampling_mode': 'directory_prefix_run_snapshots', 'latest_guaranteed': False}

        def incomplete(code, error=None):
            result['coverage'] = 'partial'
            result['errors'].append({'code': code, 'error_type': type(error).__name__ if error else ''})

        try:
            parent = open_directory_beneath(self.owner_home, ('data', 'workflow_runs'), require_dir_fd=True)
        except FileNotFoundError:
            return result
        except PermissionError:
            raise
        except OSError as error:
            incomplete('RUN_DIRECTORY_UNAVAILABLE', error)
            result['coverage'] = 'unknown'
            return result
        try:
            # 不list/scandir全载、不排序、不多读一项来声称全覆盖；触及上界保守partial。
            with os.scandir(parent) as entries:
                while (result['scan_count'] < result['scan_limit']
                        and result['read_count'] < result['read_limit']):
                    try:
                        entry = next(entries)
                    except StopIteration:
                        break
                    result['scan_count'] += 1
                    try:
                        if entry.is_symlink():
                            incomplete('RUN_ENTRY_LINK_REFUSED')
                            continue
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        self._folder(entry.name)
                        result['read_count'] += 1
                        raw = read_bytes_beneath(self.owner_home,
                            ('data', 'workflow_runs', entry.name, 'run.json'),
                            max_bytes=result['max_file_bytes'], require_dir_fd=True)
                        if raw is None:
                            incomplete('RUN_SNAPSHOT_MISSING')
                            continue
                        data = json.loads(raw)
                        if not isinstance(data, dict):
                            raise TypeError('RUN_SNAPSHOT_MUST_BE_OBJECT')
                        record = _decode_run(data)
                        if record.workflow_run_id != entry.name:
                            incomplete('RUN_IDENTITY_MISMATCH')
                            continue
                        if record.workflow_id == workflow_id:
                            result['runs'].append(record)
                    except PermissionError:
                        # 拒绝不是一份成功的空健康；由公开边界如实分类。
                        raise
                    except (OSError, ValueError, TypeError, KeyError, UnicodeError, OverflowError, sqlite3.Error) as error:
                        incomplete('RUN_SNAPSHOT_UNREADABLE', error)
                else:
                    result.update(coverage='partial', truncated=True)
        except PermissionError:
            raise
        except OSError as error:
            incomplete('RUN_DIRECTORY_READ_FAILED', error)
        finally:
            os.close(parent)
        return result

    # LLM: 索引只选候选，run.json验证事实；迁移每次只修一批，余集精确合并但不整批修复。
    # 函数用途: 按工作流、状态和条数查询有界运行页，不打开独立步骤叶。
    def list_runs(self, workflow_id=None, status=None, limit=50):
        if not isinstance(limit, int) or limit < 0:
            raise ValueError('limit 必须为非负整数')
        if limit == 0:
            return []
        from .run_list_index import RunListIndex
        index = RunListIndex(self.owner_home)
        index.replay(self)
        index.backfill(self)
        # 先固定余集，再取索引候选；并发迁移只能产生可去重的交集，不能产生遗漏缝隙。
        legacy = index.legacy_ids()
        records, seen, after = [], set(), None
        while len(records) < limit:
            candidates = index.page(workflow_id, status, after=after, limit=limit + 1)
            if not candidates:
                break
            for name, sort_time in candidates:
                after = (sort_time, name)
                record = _decode_run(self._read(name, 'run.json', concurrent_publication=True))
                if record.workflow_run_id != name:
                    raise ValueError('运行身份与目录不匹配')
                if name not in seen and (workflow_id is None or record.workflow_id == workflow_id) and (
                        status is None or record.status == status):
                    records.append(record)
                    seen.add(name)
                    if len(records) == limit:
                        break
            if len(candidates) < limit + 1:
                break
        # 只有尚未迁移的旧目录需要读余集；每次 backfill 单调缩小它，新运行不进入此队列。
        for name in legacy:
            if name in seen:
                continue
            try:
                record = _decode_run(self._read(name, 'run.json', concurrent_publication=True))
            except FileNotFoundError:
                continue
            if record.workflow_run_id != name:
                raise ValueError('运行身份与目录不匹配')
            if (workflow_id is None or record.workflow_id == workflow_id) and (status is None or record.status == status):
                records.append(record)
        return sorted(records, key=lambda r: (-r.started_at, r.workflow_run_id))[:limit]

    # LLM: 步骤水位以准确原子快照持久化于原运行各步快照；无全表扫描，共用跨平台 run.json 锁。
    # 函数用途: 保存特定步骤的水位信息 (WF-10)，支持增量读取与断点游标。
    def save_step_watermark(self, workflow_run_id, step_id, watermark, *, publication=None, expected_attempt_id=None):
        safe_path(self.root, step_id + '.json')
        if not isinstance(watermark, dict):
            raise TypeError('watermark 必须是字典')
        with self._lock(workflow_run_id):
            candidate = StepExecutionRecord(step_id, '', '', 'pending', 0, 0, 0, False)
            _, step = self._publish_step(workflow_run_id, candidate,
                                        watermark=(watermark, publication, expected_attempt_id))
            return step

    # LLM: 仅通过工作流运行锁快速读取已持久化步骤水位；不进行无界目录扫描，未找到步骤报 ValueError。
    # 函数用途: 加载步骤持久化水位 (WF-10)，缺失返回 None。
    def load_step_watermark(self, workflow_run_id, step_id):
        safe_path(self.root, step_id + '.json')
        with self._lock(workflow_run_id):
            record = self.load_run(workflow_run_id)
            step = next((s for s in record.steps if s.step_id == step_id), None)
            if step is None:
                raise ValueError('运行中不存在该步骤')
            return step.watermark

# ---- 失败/结果未确认运行的收口：后续轮次需要同一工作流时关闭"因出错而暂停"的旧运行，以及用户/agent 的显式裁决。
#   只改原运行记录上的结构化事实；关闭与裁决都不重放原步骤，重做一律另起新运行。
SETTLE_DECISIONS = ('confirm_done', 'confirm_not_done', 'redo')
# 关闭/裁决后写成 base 版本也认作已结清的效果值；真实的"未确认"保留在 effect_settlement.original_effect_outcome。
_SETTLED_EFFECT = {'confirm_done': 'confirmed', 'confirm_not_done': 'failed', 'redo': 'failed',
                   'closed_unknown': 'failed'}


def _unsettled_effect(facts) -> bool:
    # 已启动却没有效果结论（如执行器异常）同样是未确认：原准入一直占着，后续轮次不能被它卡住。
    return (facts.get('effect_outcome') == 'unknown' or facts.get('effect_state') in ('unknown', 'reserved')
            or bool(facts.get('effect_started')) and facts.get('effect_outcome') not in ('confirmed', 'failed', 'not_started'))


def _awaiting_decision(facts) -> bool:
    settlement = facts.get('effect_settlement')
    return _unsettled_effect(facts) or (isinstance(settlement, dict) and settlement.get('decision') == 'closed_unknown')


# 执行进程已确证退出（网关崩溃、kill -9、断电）而停在 running 的运行按"被打断"记录时用的打断类型（不是异常类名）。
ORPHANED_RUN_ERROR_TYPE = 'HolderProcessExited'
ORPHANED_RUN_MESSAGE = '执行这次运行的网关进程已退出（崩溃、被强制结束或断电），运行被打断，结果未确认；系统不会自动重做。'
# 引擎 _pause_failed_run(interrupted=True) 记录的打断类型：停止/取消/进程退出，不是主动等人工输入的暂停。
_INTERRUPTED_PAUSE_TYPES = frozenset({'InterruptedError', 'ToolCancelled', 'KeyboardInterrupt', 'SystemExit',
                                      ORPHANED_RUN_ERROR_TYPE})


# LLM: 与 engine._pause_failed_run(interrupted=True) 同形：running 步骤转暂停待修复，断点记 WORKFLOW_PAUSED 与打断类型；
#   预约中的效果不在这里推断，留给 load_run 按"被打断"裁决（已有准入标记即未确认），所以调用方保存后须重新读取。
# 函数用途: 把执行进程已确证退出而停在 running 的孤儿运行改写成被打断的暂停；不是 running 时返回 None。
def interrupted_orphan_record(record, *, now: float):
    if record.status != 'running':
        return None
    steps = tuple(replace(step, status='paused_for_resume', needs_repair=True, ended_at=now,
                          error_message=step.error_message or ORPHANED_RUN_MESSAGE)
                  if step.status == 'running' else step for step in record.steps)
    started = any(step.status == 'running' or step.escalation_result.get('effect_started')
                  or step.escalation_result.get('effect_state') in ('reserved', 'unknown') for step in record.steps)
    breakpoint = {'error_code': 'WORKFLOW_PAUSED', 'error_message': ORPHANED_RUN_MESSAGE,
                  'error_type': ORPHANED_RUN_ERROR_TYPE, 'phase': record.phase,
                  'can_resume': not any(step.escalation_result.get('cleanup_pending') for step in steps)}
    current = replace_run_record(record, dict(steps=steps, status='paused_for_resume', needs_repair=True, ended_at=now,
                                              completed_steps=sum(step.status in _SUCCESSFUL_STEPS for step in steps),
                                              breakpoint=breakpoint))
    execution_receipt(current, effect_outcome='unknown' if started else 'not_started')
    return current


# 函数用途: 给监控提醒用的本轮工作流运行事实（运行编号、失败步骤、脚本及其副作用声明、是否 foreach 部分失败），取自运行账本。
def round_attention_facts(record) -> dict:
    step = next((item for item in record.steps if record.failed_step_id and item.step_id == record.failed_step_id), None)
    if step is None:
        step = next((item for item in record.steps if item.status in ('failed', 'paused_for_resume')
                     or _unsettled_effect(item.escalation_result)), None)
    facts = {'workflow_run_id': record.workflow_run_id, 'workflow_id': record.workflow_id, 'status': record.status}
    if step is not None:
        declared = (step.escalation_result.get('script_execution') or {}).get('script_effects')
        # 失败步骤自己的说明（压成一行、有界）：提醒里的简短原因用它，不用运行级的长诊断串。
        #   脚本步骤的说明是 stderr 的 Python 回溯时取最后的异常行（回溯开头只是启动器的调用栈）。
        message = str(step.error_message or '')
        if 'Traceback (most recent call last):' in message:
            message = next((line for line in reversed(message.splitlines()) if line.strip()), '')
        facts.update(failed_step_id=step.step_id, step_error_code=step.error_code, script_id=step.script_id,
                     step_error_message=' '.join(message.split())[:300],
                     partial_failure=bool(record.status == 'failed' and step.error_code == 'WORKFLOW_BATCH_PARTIAL_FAILURE'
                                          and isinstance(step.escalation_result.get('partial_failure'), dict)),
                     **({'script_effects': str(declared)} if declared else {}))
    return facts


# 只关"出错后升级而暂停"或"终态仍留未确认效果"的运行；有意暂停（_pause_for_resume 等人工输入、待审）、
#   进程组未回收、仍有外部义务或部分完成的运行不关。
# 函数用途: 判断旧运行能否被下一次运行关闭。
def closable_for_next_occurrence(record) -> bool:
    if record.status not in ('paused_for_resume', 'failed') or record.effect_outcome == 'partial':
        return False
    if getattr(record, 'outstanding_refs', ()):
        return False
    paused = [step for step in record.steps if step.status == 'paused_for_resume']
    if record.status == 'paused_for_resume':
        # 执行异常收口的暂停（breakpoint WORKFLOW_EXECUTION_FAILED）步骤上没有错误码，也算出错暂停；被停止、取消或
        #   网关退出打断的暂停（WORKFLOW_PAUSED 且带打断类型）同样不是有意等人，留着会让此后每轮都被跳过。
        breakpoint = record.breakpoint or {}
        crashed = (breakpoint.get('error_code') == 'WORKFLOW_EXECUTION_FAILED'
                   or breakpoint.get('error_code') == 'WORKFLOW_PAUSED'
                   and breakpoint.get('error_type') in _INTERRUPTED_PAUSE_TYPES)
        if not paused or any((not step.error_code and not crashed)
                             or isinstance(step.escalation_result.get('pending_review'), dict) for step in paused):
            return False
    elif not any(_unsettled_effect(step.escalation_result) for step in record.steps):
        return False
    for step in record.steps:
        facts = step.escalation_result
        if facts.get('cleanup_error') or facts.get('outstanding_refs'):
            return False
        if step.mode == 'agent_task' and (facts.get('task_id') or 'session_task_dispatch' in facts) \
                and not agent_step_settled(step):
            return False
    return True


# 函数用途: 运行是否已被后续运行关闭（关闭后的运行不能再续跑）。
def closed_by_newer_run(record) -> bool:
    return any(isinstance(step.escalation_result.get('closure'), dict) for step in record.steps)


# 函数用途: 运行上仍等用户裁决的步骤（未确认，或被后续运行关闭时仍未确认）。
def steps_awaiting_decision(record) -> list:
    return [step for step in record.steps if _awaiting_decision(step.escalation_result)]


@dataclass(frozen=True)
class WorkflowRedoDecision:
    owner_id: str
    workflow_run_id: str
    revision: int
    step_ids: tuple[str, ...]

    @classmethod
    def for_record(cls, record):
        return cls(record.owner_id, record.workflow_run_id, record.revision,
                   tuple(sorted(step.step_id for step in steps_awaiting_decision(record))))


# 函数用途: 把可关闭的旧运行改成终态 failed，未确认步骤写清"未确认、未重做"；返回新记录，不可关闭时返回 None。
def close_for_next_occurrence(record, superseding_run_id: str, *, now: float):
    if not closable_for_next_occurrence(record):
        return None
    steps = []
    run_unknown = getattr(record, 'effect_outcome', '') == 'unknown'
    for step in record.steps:
        facts = dict(step.escalation_result)
        # 运行级回执为未确认（执行异常时）而步骤上没有效果事实：把当时暂停的步骤记为待裁决。
        unknown = _unsettled_effect(facts) or (run_unknown and step.status == 'paused_for_resume')
        if step.status == 'paused_for_resume' or unknown:
            facts['closure'] = {'reason': 'superseded_by_next_occurrence', 'superseding_run_id': superseding_run_id,
                                'at': now, 'by': 'system',
                                'outcome': 'unknown_not_redone' if unknown else 'failed_not_resumed'}
            if unknown:
                facts['effect_settlement'] = {
                    'decision': 'closed_unknown', 'by': 'system', 'at': now,
                    'reason': 'superseded_by_next_occurrence', 'superseding_run_id': superseding_run_id,
                    'original_effect_outcome': facts.get('effect_outcome') or 'unknown',
                    'original_effect_state': facts.get('effect_state') or ''}
                facts.update(effect_outcome=_SETTLED_EFFECT['closed_unknown'], effect_state='admitted', effect_started=True)
            step = replace(step, status='failed' if step.status == 'paused_for_resume' else step.status,
                           needs_repair=False, ended_at=step.ended_at or now, escalation_result=facts)
        steps.append(step)
    return replace_run_record(record, dict(steps=tuple(steps), status='failed', needs_repair=False,
                                           breakpoint=None, ended_at=record.ended_at or now))


# 裁决只改等用户决定的步骤；仍暂停的运行一并关闭（不就地续跑），redo 的新运行由调用方另起并回填 redo_run_id。
# 函数用途: 记录一次显式裁决，返回 (新记录, 被裁决步骤 ID 列表)；没有可裁决步骤时返回 (None, [])。
def settle_run_record(record, decision: str, *, actor: dict, now: float, reason: str = ''):
    if decision not in SETTLE_DECISIONS:
        raise ValueError('WORKFLOW_SETTLE_DECISION_INVALID')
    targets = {step.step_id for step in steps_awaiting_decision(record)}
    if not targets:
        return None, []
    steps = []
    for step in record.steps:
        if step.step_id in targets:
            facts = dict(step.escalation_result)
            previous = facts.get('effect_settlement') if isinstance(facts.get('effect_settlement'), dict) else {}
            facts['effect_settlement'] = {
                'decision': decision, 'at': now, 'reason': reason[:500], **actor,
                'original_effect_outcome': previous.get('original_effect_outcome') or facts.get('effect_outcome') or 'unknown',
                'effect_basis': (facts.get('script_execution') or {}).get('effect_basis', ''),
                **({'closed_at': previous.get('at')} if previous.get('decision') == 'closed_unknown' else {})}
            facts.update(effect_outcome=_SETTLED_EFFECT[decision], effect_state='admitted', effect_started=True)
            facts.setdefault('closure', {'reason': 'settled_by_decision', 'at': now, 'by': actor.get('actor_kind', ''),
                                         'outcome': decision})
            step = replace(step, status='failed' if step.status == 'paused_for_resume' else step.status,
                           needs_repair=False, ended_at=step.ended_at or now, escalation_result=facts)
        elif step.status == 'paused_for_resume':
            step = replace(step, status='failed', needs_repair=False, ended_at=step.ended_at or now)
        steps.append(step)
    status = record.status if record.status in ('failed', 'succeeded', 'cancelled') else 'failed'
    return replace_run_record(record, dict(steps=tuple(steps), status=status, needs_repair=False, breakpoint=None,
                                           ended_at=record.ended_at or now)), sorted(targets)


# 函数用途: 给出已裁决步骤上的原裁决（用于同一运行重复裁决时回放）。
def prior_settlement(record) -> dict | None:
    for step in record.steps:
        settlement = step.escalation_result.get('effect_settlement')
        if isinstance(settlement, dict) and settlement.get('decision') in SETTLE_DECISIONS:
            return {'step_id': step.step_id, **settlement}
    return None
