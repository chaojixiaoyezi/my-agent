"""工作流运行账本。旧 JSON 首次更新时迁入事务快照，运行锁继续负责执行互斥。"""
from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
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
