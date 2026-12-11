# LLM: 正式运行沿原账本；debug默认无外部副作用，显式许可仍禁正式账本/摘要/pin；通知仅走原Owner出口。
# 模块用途: 编排正式执行及安全单节点调试，保留模式别名、审批等待和真实通知投递状态。
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from ..assets import canonical_skill_name
from ..assets.delivery_contracts import AssetDisabledError
from ..assets.descriptor import workflow_output_contract_version
from ..assets.script_store import ScriptStore
from ..assets.skill_adapter import get_owner_skill_descriptor
from ..assets.workflow_store import (
    BUSINESS_WORKFLOW_METADATA,
    WorkflowDefinition,
    WorkflowStore,
    validate_definition_eligibility,
    validate_step_eligibility,
    with_workflow_step_refs,
)
from ..assets.workflow_store import (
    execution_definition_ref as workflow_definition_ref,
)
from ..common.cancellation import ToolCancelled, raise_if_cancelled
from ..common.nofollow_fs import read_text_beneath, write_text_atomic_beneath
from ..concurrency.interrupt import interrupt_shield, is_interrupted
from .analysis_gate import apply_analysis_gate, isolation_params, query_health
from .batching import (
    BatchContinuation,
    BatchDispatch,
    batch_summary,
    check_workflow_deadline,
    current_workflow_deadline,
    dispatch_batches,
    merge_outputs,
    pack_items,
    resolve_items,
    submit_workflow_step,
    validate_foreach,
)
from .concurrency_policy import (
    _reconcile_workflow_claim,
    _self_identity,
    dispatch,
    recover_initial_ticket,
)
from .conditions import ConditionIndeterminate, evaluate_condition, mark_condition_indeterminate
from .datasource_runtime import (
    _preflight_failure,
    bind_script_execution_record,
    bind_script_workspace,
    emit_asset_im_notification,
    run_script_with_datasources,
)
from .datasource_runtime import script_execution_pin as _script_pin
from .models import (
    AnalysisContext,
    StepDebugResult,
    StepExecutionRecord,
    WorkflowRunRecord,
    output_value,
    payload,
    safe_path,
    skill_sequence,
)
from .models import redact_bearer_values as redact_sensitive_value
from .pinned_definitions import PinnedDefinitionError, historical_pin_available, resolve_definition
from .run_artifacts import bind_run_out_target
from .run_store import (
    WorkflowExecutionError,
    WorkflowRunStore,
    execution_receipt,
    replace_run_record,
)
from .script_runner import (
    ScriptRunner,
    _EntrypointMissing,
    _summary_warning_clock,
    load_script,
    parse_script_output,
)
from .step_retry import continuing_retry, pending_retry
from .subworkflow_steps import (
    apply_child_result,
    child_is_settled,
    has_subworkflow_obligation,
    mark_child_missing,
    read_obligated_child,
)

SUCCESS = ('succeeded', 'escalated_recovered', 'skipped')


class QueuedWorkflowDeferred(ValueError):
    """原票尚未启动，可信承办来源或证据暂不可核实。"""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class StepInputReferenceMissing(KeyError):
    """inputs_map 引用的上游输出不存在；仍是 KeyError，只是消息直接说清哪一步、哪个键、上游实际有哪些键。"""

    def __str__(self):
        return str(self.args[0]) if self.args else ''


_ANALYSIS_MODES = ('llm_prompt', 'llm_skill_analysis', 'hybrid')


def _keys_referenced(value, step_id, found):
    if isinstance(value, dict):
        if value.get('step_id') == step_id and isinstance(value.get('key'), str) and value['key']:
            found.append(value['key'])
        for item in value.values():
            _keys_referenced(item, step_id, found)
    elif isinstance(value, list):
        for item in value:
            _keys_referenced(item, step_id, found)


# LLM: 模型步骤的返回键由模型临场决定；这里只按定义算出必须有的键交给分析器转告，不改模型的输出。
# 函数用途: 下游 inputs_map/condition 引用本步骤的键，加上最后一个模型步骤要补的声明输出（前面已产出的除外）。
def analysis_required_output_keys(definition, spec, prior_outputs):
    step_id = spec.get('step_id')
    steps = [step for step in (definition or {}).get('steps') or () if isinstance(step, dict)]
    keys = []
    for other in steps:
        if other.get('step_id') != step_id:
            _keys_referenced(other.get('inputs_map'), step_id, keys)
            _keys_referenced(other.get('condition'), step_id, keys)
    analysis_steps = [step.get('step_id') for step in steps if step.get('mode') in _ANALYSIS_MODES]
    if analysis_steps and analysis_steps[-1] == step_id:
        produced = {key for output in (prior_outputs or {}).values() if isinstance(output, dict) for key in output}
        declared = (((definition or {}).get('descriptor') or {}).get('io_contract') or {}).get('outputs') or ()
        keys.extend(key for key in declared if isinstance(key, str) and key and key not in produced)
    return tuple(dict.fromkeys(keys))[:64]


def _missing_reference(step_id, name, reference, outputs):
    source, key = reference.get('step_id'), reference.get('key')
    if source not in outputs:
        return StepInputReferenceMissing(
            f'步骤 {step_id} 的 inputs_map.{name} 引用的步骤 {source} 还没有输出（没运行、被跳过或 step_id 写错）；'
            f'检查 step_id，并确认它在本步骤之前运行。')
    upstream = outputs[source]
    available = ', '.join(str(item)[:40] for item in list(upstream)[:12]) if isinstance(upstream, dict) and upstream else '（空）'
    return StepInputReferenceMissing(
        f'步骤 {step_id} 的 inputs_map.{name} 引用了步骤 {source} 输出里的 "{str(key)[:60]}"，但它这次只输出了: {available}。'
        f'改法：key 改成其中之一；{source} 是模型步骤时，在它的 description 里写明要返回 "{str(key)[:60]}"。save 后重新 run。')


def _requires_queue_proof(queue):
    return isinstance(queue, dict) and any(field in queue for field in ('host_proof', 'nonce', 'submitter'))


def queued_workflow_binding(record):
    # 初始步骤输入和逐批状态参与签名；规范 CAS 的修订号随准入发表变化。
    binding = payload(record)
    binding.pop('revision')
    return binding


# LLM: 责任按原步骤的结构化派发事实识别，不因failed/paused标签消失，不建立第二账本。
# 函数用途: 判断这一步是否还有必须核实或取消的原任务。
def _agent_task_obligation(step):
    """任务身份/未知提交才是责任事实；failed/paused标签不能消掉已开始的派发。"""
    result = step.escalation_result
    return step.mode == 'agent_task' and (step.status == 'waiting_for_agent' or result.get('task_id')
        or 'session_task_dispatch' in result or result.get('submission_state') == 'unknown'
        or result.get('effect_started') and result.get('submission_state') != 'not_started')


def _agent_effect_needs_repair(step):
    facts = step.escalation_result
    return (step.mode == 'agent_task' and facts.get('task_id') and facts.get('attempt_id')
            and (facts.get('effect_state') in ('unknown', 'reserved') or facts.get('effect_outcome') == 'unknown')
            and (facts.get('completion_ref') or isinstance(facts.get('cancellation_receipt'), dict)))


def _terminal_agent_repair_steps(record):
    if record.status not in ('succeeded', 'failed', 'cancelled'):
        return ()
    return tuple(step for step in record.steps if _agent_effect_needs_repair(step))


def _requires_native_agent_resume(record):
    return record.status == 'waiting_for_agent' or bool(_terminal_agent_repair_steps(record)) or any(
        has_subworkflow_obligation(step)
        or (_agent_task_obligation(step) and not step.escalation_result.get('completion_ref'))
        for step in record.steps)


def _subworkflow_publication_pending(record):
    # 独立步骤先于运行终态发表，重启后仍须完成原运行而非再发子任务。
    return record.status == 'waiting_for_agent' and any(
        step.step_id == record.current_step_id and step.mode == 'subworkflow'
        and step.escalation_result.get('subworkflow_receipt') and step.status in ('succeeded', 'failed')
        for step in record.steps)


# LLM: 只认原run终态发表失败的结构化暂停与canonical步骤证据；run级needs_repair/unknown不单独否决，不授重提或执行许可。
# 函数用途: 判断恢复是否只剩同一原运行的终态记录发表。
def _requires_terminal_publication_resume(record) -> bool:
    breakpoint = record.breakpoint if isinstance(record.breakpoint, dict) else {}
    ids = tuple(step.step_id for step in record.steps)
    return bool(record.status == 'paused_for_resume' and record.phase == 'terminal'
        and breakpoint.get('phase') == record.phase and breakpoint.get('can_resume') is True
        and breakpoint.get('error_code') in ('WORKFLOW_EXECUTION_FAILED', 'WORKFLOW_PAUSED')
        and ids and record.confirmed_step_refs == ids
        and all(step.status in SUCCESS and not step.needs_repair and not step.escalation_result.get('cleanup_error')
                for step in record.steps)
        and not _requires_native_agent_resume(record))


# LLM: 读取同一当前回合令牌和线程停止事实；不自行建控制状态，不改已持久提交的历史成功。
# 函数用途: 在步骤业务输出和运行终态发表前拒绝已接受的停止。
def _check_stop():
    raise_if_cancelled()
    check_workflow_deadline()
    if is_interrupted():
        raise InterruptedError('workflow interrupted')


# LLM: 定义恢复与refs派生只走资产层权威API，路径安全仍由引擎和Store检查。
# 函数用途: 加载并复制规范执行定义。
def _definition(home, value, workspace_root=None):
    if isinstance(value, str):
        safe_path(home, value)
        asset = WorkflowStore(home, workspace_root=workspace_root).get_workflow(value)
        value = asset.to_dict() if asset is not None else json.loads(read_text_beneath(home, ('workflows', value, 'workflow.json')) or '{}')
    value = with_workflow_step_refs(WorkflowDefinition.from_any(payload(value))).to_dict()
    descriptor = value['descriptor']
    safe_path(home, descriptor['id'])
    return value, descriptor


# LLM: 新运行和恢复后失效的后缀都创建新记录，不继承旧后缀输出。
# 函数用途: 依据定义初始化一个待执行步骤。
def _pending(spec):
    return StepExecutionRecord(spec['step_id'], spec.get('name', spec['step_id']), spec['mode'],
                               'pending', 0, 0, 0, False, script_id=spec.get('script_id', ''),
                               description=spec.get('description', ''), next_step_ids=tuple(spec.get('next_step_ids', ())))


# LLM: 新快照只比执行内容身份；旧无ref快照仍严格比较原pin，不把未知旧定义静默升级。
# 函数用途: 在恢复和逐步执行门中区分统计CAS与真实定义漂移。
def _same_pin(first, second):
    if first and second and first.get('execution_definition_ref'):
        return (first.get('script_id'), first['execution_definition_ref'], first.get('source_scope')) == (
            second.get('script_id'), second.get('execution_definition_ref'), second.get('source_scope'))
    return first == second


# LLM: 生命周期持有冻结定义、版本和断点合同，步骤调度由子类_drive提供，不建立另一执行器。
# 类用途: 管理工作流创建、恢复与运行级合同，供公开引擎复用。
class _WorkflowRunLifecycle:
    _check_stop = staticmethod(_check_stop)

    # LLM: 构造不执行资产；外部debug执行器/分析器及Wave2扩展钩子只由可信宿主注入或模块延迟解析。
    # 函数用途: 绑定Owner存储、分析及可选通用扩展节点执行端口与生命周期钩子。
    def __init__(self, owner_home, *, escalation_handler=None, analysis_handler=None, skill_resolver=None,
                 skill_details_resolver=None, workspace_root=None, debug_node_handler=None,
                 agent_steps=None, run_authorizer=None, step_observer: Callable[[dict], None] | None = None,
                 step_executors: dict[str, Callable] | None = None,
                 tool_step_executor=None,
                 notification_step_executor=None,
                 subworkflow_step_executor=None,
                 step_retry_runner=None,
                 watermark_committer=None,
                 dag_scheduler=None,
                 unattended_failure_notifier=None, execution_scope=None, owner_id=''):
        self.owner_home = Path(owner_home).absolute()
        # 身份只由构造宿主绑定；匿名通用执行器保持匿名，不从定义正文认证Owner。
        self.owner_id = owner_id
        self.workspace_root = workspace_root
        self.store, self.runner = WorkflowRunStore(owner_home), ScriptRunner(owner_home, workspace_root=workspace_root)
        self.escalation_handler, self.analysis_handler = escalation_handler, analysis_handler
        self.skill_resolver = skill_resolver
        self.skill_details_resolver = skill_details_resolver
        self.debug_node_handler = debug_node_handler
        self.agent_steps, self.run_authorizer = agent_steps, run_authorizer
        self.step_observer = step_observer
        self.step_executors = dict(step_executors or {})
        self.tool_step_executor = tool_step_executor
        self.notification_step_executor = notification_step_executor
        self.subworkflow_step_executor = subworkflow_step_executor
        self.step_retry_runner = step_retry_runner
        self.watermark_committer = watermark_committer
        self.dag_scheduler = dag_scheduler
        self.unattended_failure_notifier = unattended_failure_notifier
        self.execution_scope = execution_scope

    # LLM: 首次执行冻结定义及依赖；准入前后重读原run，queued只读复核不再争执行权；取消终态不伪报准入，owner_id不授权。
    # 函数用途: 新建运行账本并顺序执行步骤。
    def run_workflow(self, workflow, inputs=None, trigger_kind='manual', owner_id='', *,
                     business_context=None, scope_snapshot=None, workflow_run_id=None, operation_intent=None,
                     concurrency_policy='allow', queue_limit=8, definition_version: int | None = None,
                     business_context_origin=None, queue_authority=None, queue_attestor=None):
        if concurrency_policy == 'allow':
            concurrency_policy = getattr(self, 'default_concurrency_policy', 'allow')
        if concurrency_policy not in ('allow', 'skip_if_running', 'queue'):
            return {'status': 'skipped', 'error_code': 'INVALID_CONCURRENCY_POLICY'}
        version_pins = None
        if definition_version is None:
            definition, descriptor = _definition(self.owner_home, workflow, self.workspace_root)
            # 只整理新建运行的快照。续跑继续读取原快照中的子流程选择。
            for spec in definition['steps']:
                if spec['mode'] == 'subworkflow':
                    for key in ('definition_version', 'pinned_definition_ref', 'pinned_revision'):
                        spec.get('config', {}).pop(key, None)
        else:
            workflow_id = workflow if isinstance(workflow, str) else WorkflowDefinition.from_any(workflow).descriptor.id
            try:
                definition, version_pins = resolve_definition(self.owner_home, workflow_id, definition_version)
            except PinnedDefinitionError as exc:
                return {'status': 'failed', 'error_code': exc.error_code, 'effect_outcome': 'not_started'}
            descriptor = definition['descriptor']
        self._require_workflow_enabled(definition)
        validate_definition_eligibility(definition)
        if self.owner_id and owner_id and owner_id != self.owner_id:
            raise PermissionError('WORKFLOW_OWNER_MISMATCH')
        owner_id = self.owner_id or owner_id
        if owner_id and descriptor.get('owner_id') and owner_id != descriptor['owner_id']:
            raise PermissionError('WORKFLOW_OWNER_MISMATCH')
        from ..conversation.business_contracts import BusinessExecutionContext, WorkflowScope
        if business_context is not None and not isinstance(business_context, BusinessExecutionContext):
            raise TypeError('business_context必须由可信宿主提供DTO')
        if business_context is not None and owner_id and business_context.owner_id != owner_id:
            raise PermissionError('WORKFLOW_OWNER_MISMATCH')
        frozen_scope = scope_snapshot if scope_snapshot is not None else descriptor.get('metadata', {}).get(
            BUSINESS_WORKFLOW_METADATA, {}).get('scope', {})
        if frozen_scope:
            frozen_scope = WorkflowScope.from_dict(frozen_scope).to_dict()
        record = WorkflowRunRecord(workflow_run_id or uuid.uuid4().hex, descriptor['id'], owner_id or descriptor.get('owner_id', ''),
                                   trigger_kind, 'running', time.time(), 0, 0,
                                   steps=tuple(_pending(spec) for spec in definition['steps']),
                                   inputs=payload({} if inputs is None else inputs),
                                   business_context=business_context.to_dict() if business_context else {},
                                   scope_snapshot=payload(frozen_scope), scope_revision=frozen_scope.get('scope_revision', 0))
        if operation_intent is not None:
            definition['_operation_intent'] = operation_intent
        if business_context_origin is not None:
            # 来源与上下文同次冻结进运行快照：运行级上下文的逻辑task_id就是本运行ID，不是SessionTask。
            if (business_context_origin != 'workflow_run'
                    or record.business_context.get('task_id') != record.workflow_run_id):
                raise ValueError('WORKFLOW_CONTEXT_ORIGIN_INVALID')
            definition['_business_context_origin'] = business_context_origin
        record.definition_version = definition_version
        if trigger_kind == 'subworkflow':
            from .subworkflow_steps import _ACTIVE_SUBWORKFLOW_DEPTH, _ACTIVE_SUBWORKFLOW_RUN_CHAIN
            run_chain = _ACTIVE_SUBWORKFLOW_RUN_CHAIN.get()
            if run_chain and not record.parent_workflow_run_id:
                record.parent_workflow_run_id = run_chain[-1]
            ctx_depth = _ACTIVE_SUBWORKFLOW_DEPTH.get()
            if ctx_depth > 0:
                record.subworkflow_depth = ctx_depth
        definition['_frozen_scripts'] = self._script_pins(definition['steps']) if version_pins is None else version_pins
        record = replace_run_record(record, dict(workflow_name=descriptor['name'], total_steps=len(definition['steps'])))
        execution_receipt(record, phase='preflight', effect_outcome='not_started',
                          definition_ref=workflow_definition_ref(definition, kind='workflow'))
        self._authorize_run(record, 'preflight', definition=definition)
        if concurrency_policy != 'allow':
            record.status = 'queued'
        require_active_asset = (
            descriptor.get('scope_layer', 'owner') == 'owner'
            and descriptor.get('source_scope', 'owner') == 'owner'
            and (isinstance(workflow, str) or trigger_kind == 'subworkflow'
                 or BUSINESS_WORKFLOW_METADATA in descriptor.get('metadata', {}))
        )
        initial_nonce = None
        if concurrency_policy == 'queue':
            queue = {
                'policy': 'queue', 'authority': list(queue_authority) if queue_authority else None,
                'owner_local': self._can_restore_local_initial_run(record),
            }
            if callable(queue_attestor):
                initial_nonce = uuid.uuid4().hex
                queue['nonce'] = initial_nonce
                queue['submitter'] = _self_identity()
                queue['host_proof'] = queue_attestor(record, definition, queue)
            definition['_initial_queue'] = queue
        self.store.create_run(record, definition, require_active_asset=require_active_asset)
        expected_binding = None
        if initial_nonce is not None:
            expected_binding = redact_sensitive_value(queued_workflow_binding(record))
            definition = redact_sensitive_value(definition)

        def execute_frozen():
            return self._with_bound_claim_retry(record.workflow_run_id, concurrency_policy,
                lambda: self._execute_frozen_start(record.workflow_run_id, definition, revalidate=concurrency_policy == 'queue',
                                                   expected_binding=expected_binding))

        if concurrency_policy != 'allow':
            with self.store.execution_lock(record.workflow_run_id):
                current = self.store.load_run(record.workflow_run_id)
                if current.status in ('cancelled', 'cancelling', 'failed', 'succeeded', 'skipped'):
                    return current
        result = dispatch(self.owner_home, 'workflow', descriptor['id'], record.workflow_run_id,
                          concurrency_policy, execute_frozen, queue_limit=queue_limit, _lifecycle=self.store,
                          initial_run=True, initial_nonce=initial_nonce)
        if self._close_failed_holder_for_next_run(result, record.workflow_run_id):
            # 旧运行因出错暂停或留有未确认效果：本次是新的一轮，不是重做；关闭旧运行后只重试一次准入。
            result = dispatch(self.owner_home, 'workflow', descriptor['id'], record.workflow_run_id,
                              concurrency_policy, execute_frozen, queue_limit=queue_limit, _lifecycle=self.store,
                              initial_run=True, initial_nonce=initial_nonce)
        if isinstance(result, dict):
            result = {**result, 'workflow_run_id': record.workflow_run_id}
            # queued回执不修改运行；load_run沿原普通IO锁等待worker，而非竞争非阻塞执行锁。
            receipt_lock = self.store.execution_lock(record.workflow_run_id) if result.get('status') == 'skipped' else nullcontext()
            with receipt_lock:
                current = self.store.load_run(record.workflow_run_id)
                if current.status in ('cancelled', 'cancelling', 'failed', 'succeeded', 'skipped'):
                    return current
                if result.get('status') == 'skipped':
                    current.status, current.ended_at = 'skipped', time.time()
                    self.store.save_run(current)
                    record = current
            try:
                self.store.save_admission_receipt(record.workflow_run_id, result)
            except Exception as exc:
                # 入队已发生，回执IO失败不等于执行失败，更不能提示调用方盲目重跑。
                execution_receipt(record, effect_outcome='unknown' if result['status'] == 'queued' else 'not_started')
                raise WorkflowExecutionError(record, exc) from exc
            return self._policy_receipt(result, record)
        return result

    # 只在准入回执说明持有者已退出执行（retained）时尝试；持有者仍在执行、有意暂停或不可关闭时保持原跳过。
    #   关闭在持有者自己的运行锁内完成（不持准入锁、不新增锁），随后核对原准入证明释放名额。
    # 函数用途: 下一次运行需要同一工作流时，关闭因出错暂停或留有未确认效果的旧运行；关闭成功返回 True。
    def _close_failed_holder_for_next_run(self, result, superseding_run_id):
        from .run_store import _RunBusy, close_for_next_occurrence

        if not (isinstance(result, dict) and result.get('status') == 'skipped'
                and result.get('error_code') == 'WORKFLOW_RUN_SKIPPED_ALREADY_RUNNING'
                and result.get('holder_phase') == 'retained' and result.get('running_run_id')):
            return False
        holder_id = str(result['running_run_id'])
        try:
            with self.store.execution_lock(holder_id):
                holder = self.store.load_run(holder_id)
                if self.owner_id and holder.owner_id != self.owner_id:
                    return False
                holder = self._interrupt_orphaned_run(holder)
                closed = close_for_next_occurrence(holder, superseding_run_id, now=time.time())
                if closed is None:
                    return False
                self.store.save_run(closed)
        except (_RunBusy, FileNotFoundError):
            return False
        logging.getLogger(__name__).info('WORKFLOW_RUN_CLOSED_BY_NEWER_RUN closed=%s superseding=%s', holder_id, superseding_run_id)
        _reconcile_workflow_claim(self.owner_home, holder.workflow_id, holder_id)
        return True

    # LLM: 调用方已持原运行执行锁（活执行体总持有它）；再核准入证明里的执行进程 pid+出生身份确证已退出才改写，活进程或身份未知保持原样。
    #   改写成与 _pause_failed_run(interrupted=True) 同形的被打断暂停后重新读取，预约中的效果按"被打断"裁决（不推断成功或未发生）。
    # 函数用途: 把执行进程已退出（网关崩溃、kill -9、断电）而永远停在 running 的孤儿运行收口为被打断的暂停，返回最新记录。
    def _interrupt_orphaned_run(self, record):
        from .run_store import interrupted_orphan_record

        if record.status != 'running' or not self.store.holder_process_exited(record.workflow_run_id):
            return record
        self.store.save_run(interrupted_orphan_record(record, now=time.time()))
        logging.getLogger(__name__).warning('WORKFLOW_RUN_ORPHAN_INTERRUPTED run=%s', record.workflow_run_id)
        return self.store.load_run(record.workflow_run_id)

    # 裁决在原运行锁内按修订号 CAS 写入；仍在执行的运行拒绝。redo 只关闭原运行并返回待重做信息，新运行由调用方按原输入另起。
    # 函数用途: 对结果未确认/因出错暂停的运行记录一次显式裁决并释放其准入证明，返回裁决回执。
    def settle_workflow_run(self, workflow_run_id, decision, *, expected_revision=None, actor=None, reason='', redo_decision=None):
        from .run_store import (
            SETTLE_DECISIONS,
            WorkflowRedoDecision,
            _RunBusy,
            prior_settlement,
            settle_run_record,
        )

        if decision not in SETTLE_DECISIONS:
            raise ValueError('WORKFLOW_SETTLE_DECISION_INVALID')
        actor = dict(actor or {})
        if decision == 'redo' and (actor.get('foreground_user') is not True
                or not isinstance(redo_decision, WorkflowRedoDecision) or redo_decision.workflow_run_id != workflow_run_id):
            raise PermissionError('WORKFLOW_SETTLE_DECISION_NOT_PERMITTED')
        try:
            with self.store.execution_lock(workflow_run_id):
                record = self.store.load_run(workflow_run_id)
                if self.owner_id and record.owner_id != self.owner_id:
                    raise PermissionError('WORKFLOW_OWNER_MISMATCH')
                if decision == 'redo' and record.owner_id != redo_decision.owner_id:
                    raise PermissionError('WORKFLOW_SETTLE_DECISION_NOT_PERMITTED')
                record = self._interrupt_orphaned_run(record)
                if record.status in ('queued', 'running', 'waiting_for_agent', 'cancelling'):
                    raise RuntimeError('WORKFLOW_SETTLE_RUN_EXECUTING')
                if decision == 'redo':
                    bound = WorkflowRedoDecision.for_record(record)
                    prior = prior_settlement(record)
                    if (not bound.step_ids and prior and prior.get('decision') == 'redo'
                            and prior.get('decision_revision') == redo_decision.revision
                            and prior.get('decision_step_ids') == list(redo_decision.step_ids)):
                        return {'workflow_run_id': workflow_run_id, 'workflow_id': record.workflow_id, 'replayed': True,
                                'decision': decision, 'settlement': prior, 'inputs': record.inputs}
                    if not bound.step_ids and prior and redo_decision == bound:
                        raise ValueError('WORKFLOW_RUN_NOT_UNSETTLED')
                    if not bound.step_ids or bound != redo_decision:
                        raise PermissionError('WORKFLOW_SETTLE_DECISION_NOT_PERMITTED')
                    actor.update(decision_revision=bound.revision, decision_step_ids=list(bound.step_ids))
                if expected_revision is not None and expected_revision != record.revision:
                    raise ValueError('WORKFLOW_RUN_REVISION_CONFLICT')
                settled, step_ids = settle_run_record(record, decision, actor=actor, now=time.time(), reason=reason)
                if settled is None:
                    prior = prior_settlement(record)
                    if prior is not None and prior.get('decision') == decision:
                        return {'workflow_run_id': workflow_run_id, 'workflow_id': record.workflow_id, 'replayed': True,
                                'decision': decision, 'settlement': prior, 'inputs': record.inputs}
                    raise ValueError('WORKFLOW_RUN_NOT_UNSETTLED')
                self.store.save_run(settled)
        except _RunBusy:
            raise RuntimeError('WORKFLOW_SETTLE_RUN_EXECUTING') from None
        _reconcile_workflow_claim(self.owner_home, settled.workflow_id, workflow_run_id)
        return {'workflow_run_id': workflow_run_id, 'workflow_id': settled.workflow_id, 'replayed': False,
                'decision': decision, 'settled_step_ids': step_ids, 'status': settled.status, 'inputs': settled.inputs}

    # 函数用途: 把 redo 新运行编号回填到原运行的裁决记录，供重复 redo 回放而不再起新运行。
    def record_redo_run(self, workflow_run_id, redo_run_id):
        with self.store.execution_lock(workflow_run_id):
            record = self.store.load_run(workflow_run_id)
            steps = tuple(replace(step, escalation_result={**step.escalation_result, 'effect_settlement': {
                **step.escalation_result['effect_settlement'], 'redo_run_id': redo_run_id}})
                if (step.escalation_result.get('effect_settlement') or {}).get('decision') == 'redo' else step
                for step in record.steps)
            self.store.save_run(replace_run_record(record, dict(steps=steps)))

    def _can_restore_local_initial_run(self, record):
        from ..user_space.managed_owner_generation import current_managed_owner_generation

        # 只允许与原独立引擎及其默认执行器等价的环境接手。宿主作用域不得用冷维护补签。
        return (type(self) is WorkflowEngine and current_managed_owner_generation() is None
            and not record.scope_snapshot and not record.business_context and type(self.runner) is ScriptRunner
            and vars(self.runner) == vars(ScriptRunner(self.owner_home)) and not any((
            self.workspace_root, self.run_authorizer, self.escalation_handler, self.analysis_handler,
            self.skill_resolver, self.skill_details_resolver, self.debug_node_handler, self.agent_steps,
            self.step_observer, self.step_executors, self.tool_step_executor, self.notification_step_executor,
            self.subworkflow_step_executor, self.step_retry_runner, self.watermark_committer, self.dag_scheduler,
            self.unattended_failure_notifier, self.execution_scope,
        )))

    def _with_bound_claim_retry(self, run_id, policy, callback):
        """持准确资产 claim 的回调只等待同门短探针；同线程重入或换代立即拒绝。"""
        from .run_store import _RunBusy

        for attempt in range(40):
            try:
                return callback()
            except _RunBusy as exc:
                if policy == 'allow' or exc.reason_code == 'WORKFLOW_EXECUTION_REENTRANT' or attempt == 39:
                    raise
                proof = self.store._read(run_id, 'run.json').get('concurrency_claim') or {}
                if proof.get('phase') != 'executing' or proof.get('callback_identity') != _self_identity():
                    raise
                time.sleep(0.005)

    def _skip_queued_start(self, current, error):
        code = getattr(error, 'error_code', None)
        if code is None:
            code = getattr(error, 'code', 'BUSINESS_WORKFLOW_ACCESS_DENIED')
        current.status, current.ended_at = 'skipped', time.time()
        current.breakpoint = {'error_code': code, 'failure_stage': 'queued_start_preflight',
                              'effect_outcome': 'not_started', 'can_resume': False}
        self.store.save_run(current)
        return current

    def _execute_frozen_start(self, run_id, definition, *, revalidate, expected_binding=None):
        from ..conversation.business_access import BusinessError
        from .run_store import _unstarted_or_settled

        with self.store.execution_lock(run_id):
            current = self.store.load_run(run_id)
            if current.status in ('cancelled', 'cancelling', 'failed', 'succeeded', 'skipped'):
                return current
            if revalidate and current.status != 'queued':
                return current
            if current.status == 'queued':
                if not _unstarted_or_settled(current):
                    raise ValueError('WORKFLOW_QUEUE_START_EFFECT_UNCONFIRMED')
                if expected_binding is not None and (queued_workflow_binding(current) != expected_binding
                        or self.store.load_workflow_snapshot(run_id) != definition):
                    raise QueuedWorkflowDeferred('original_run_binding_changed')
                if revalidate:
                    try:
                        self._require_workflow_enabled(definition)
                        self._authorize_run(current, 'preflight', definition=definition)
                    except (AssetDisabledError, BusinessError, PermissionError, KeyError) as exc:
                        if expected_binding is not None and getattr(exc, 'error_code', None) in {'HOST_NOT_READY', 'STORE_UNAVAILABLE'}:
                            raise QueuedWorkflowDeferred('current_workflow_authorization_unavailable') from None
                        return self._skip_queued_start(current, exc)
                current = replace_run_record(current, dict(status='running'))
                self.store.save_run(current)
            return self._drive(current, definition, 0)

    def recover_queued_workflow(self, run_id, *, queue_authority=None, queue_attestor=None,
                                owner_maintenance=False, cold_recovery=None):
        """复用原票队首；queued 只表明可核验，不提供提交者权限或重跑证明。"""
        from .run_store import _decode_run, _unstarted_or_settled

        frozen = self.store._read(run_id, 'run.json')
        record = _decode_run(frozen)
        definition = frozen['workflow_snapshot']
        queue = definition.get('_initial_queue')
        if (not isinstance(queue, dict) or queue.get('policy') != 'queue'
                or record.workflow_run_id != run_id or record.status != 'queued'
                or not _unstarted_or_settled(record)):
            return None
        local = (queue.get('owner_local') is True and queue.get('authority') is None
                 and self._can_restore_local_initial_run(record))
        if owner_maintenance:
            if not local:
                if cold_recovery is None:
                    return None
                return self._recover_native_queue(record, definition, queue, cold_recovery)
        elif not local and (not queue_authority or queue.get('authority') != list(queue_authority)):
            # 旧票或来自另一个执行来源的活调用只读原回执，缺失权限不能被 None 对比放行。
            return None
        proof = queue.get('host_proof')
        expected_binding = None
        if _requires_queue_proof(queue):
            if not callable(queue_attestor) or not isinstance(proof, dict) or type(proof.get('seal')) is not str:
                return None
            try:
                current_proof = queue_attestor(record, definition, queue, create=False)
            except (OSError, ValueError):
                return None
            if (current_proof['source'] != proof.get('source')
                    or not hmac.compare_digest(current_proof['seal'].encode(), proof['seal'].encode())):
                return None
            expected_binding = queued_workflow_binding(record)
        validate_definition_eligibility(definition)
        # 宿主主动认领先核原权限；Worker 领取位置后再核一次最新状态。
        self._authorize_run(record, 'preflight', definition=definition)
        return recover_initial_ticket(self.owner_home, record.workflow_id, run_id,
            lambda: self._with_bound_claim_retry(run_id, 'queue',
                lambda: self._execute_frozen_start(run_id, definition, revalidate=True, expected_binding=expected_binding)),
            nonce=queue.get('nonce'), submitter=queue.get('submitter'))

    def _recover_native_queue(self, record, definition, queue, cold_recovery):
        from ..conversation.business_access import BusinessError
        from ..plugin_host.errors import HostAPIError
        from .run_store import _unstarted_or_settled

        run_id = record.workflow_run_id
        nonce = queue.get('nonce')
        submitter = queue.get('submitter')
        if not queue.get('host_proof') or not nonce or not isinstance(submitter, dict) or not submitter:
            raise QueuedWorkflowDeferred('original_host_proof_missing')
        probe = recover_initial_ticket(self.owner_home, record.workflow_id, run_id, None,
                                       nonce=nonce, submitter=submitter, monitor_submitter=True)
        if probe is None:
            raise QueuedWorkflowDeferred('original_ticket_or_submitter_exit_unconfirmed')
        validate_definition_eligibility(definition)
        expected_binding = queued_workflow_binding(record)

        def settle_refusal(error):
            if probe['submitter_live']:
                raise QueuedWorkflowDeferred('current_workflow_policy_refused_while_submitter_is_live')
            with self.store.execution_lock(run_id):
                current = self.store.load_run(run_id)
                if current.status == 'queued' and _unstarted_or_settled(current):
                    if (queued_workflow_binding(current) != expected_binding
                            or self.store.load_workflow_snapshot(run_id) != definition):
                        raise QueuedWorkflowDeferred('original_run_binding_changed')
                    return self._skip_queued_start(current, error)
                return current

        try:
            with cold_recovery(record, definition) as engine:
                engine._require_workflow_enabled(definition)
                engine._authorize_run(record, 'preflight', definition=definition)
        except HostAPIError as error:
            if error.status not in (403, 404, 409):
                raise QueuedWorkflowDeferred('current_host_authorization_unavailable') from None
            return settle_refusal(error)
        except (AssetDisabledError, BusinessError, PermissionError, KeyError) as error:
            if getattr(error, 'error_code', None) in {'HOST_NOT_READY', 'STORE_UNAVAILABLE'}:
                raise QueuedWorkflowDeferred('current_workflow_authorization_unavailable') from None
            return settle_refusal(error)
        def execute():
            try:
                # Lease lives only for the claimed callback, never inside an owner/asset maintenance gate.
                with cold_recovery(record, definition) as engine:
                    return engine._with_bound_claim_retry(run_id, 'queue', lambda: engine._execute_frozen_start(
                        run_id, definition, revalidate=True, expected_binding=expected_binding))
            except QueuedWorkflowDeferred:
                return None

        return recover_initial_ticket(self.owner_home, record.workflow_id, run_id, execute,
                                      nonce=nonce, submitter=submitter, monitor_submitter=True)

    # LLM: 业务适配端只接本次宿主注入的观察器；原业务服务继续消费DTO，结构化准入回执由原工具返回。
    # 函数用途: 保留run/resume业务边界的既有强类型返回合同。
    def _policy_receipt(self, result, record):
        observer = getattr(self, 'concurrency_admission_observer', None)
        if isinstance(result, dict) and callable(observer):
            observer(result)
            return record
        return result

    # LLM: 参数/补丁先完成无副作用验证，非阻塞读取原运行快照校验定义、授权与控制幂等；同键已完成回放走begin_control零写校验，
    #   在途控制指纹交dispatch复用原准入或拒绝并存异键控制，绝不在进入dispatch前争抢正在执行的运行锁。
    # 函数用途: 在独占锁或并发策略门内校验修复请求、去重同键控制并续跑工作流，保留成功前缀。
    def resume_workflow_run(self, workflow_run_id, from_step_id=None, *, patched_step_output=None, updated_data_sources=None,
                            resolution_origin: Literal['user', 'agent', 'system'] | None = None, allow_script_drift: bool = False,
                            expected_revision=None, operation_key='', control_intent=None,
                            concurrency_policy='allow', queue_limit=8, queue_authority=None, queue_attestor=None):
        if concurrency_policy == 'allow':
            concurrency_policy = getattr(self, 'default_concurrency_policy', 'allow')
        if concurrency_policy not in ('allow', 'skip_if_running', 'queue'):
            return {'status': 'skipped', 'error_code': 'INVALID_CONCURRENCY_POLICY'}
        options = dict(patched_step_output=payload(patched_step_output), updated_data_sources=payload(updated_data_sources),
                       resolution_origin=resolution_origin, allow_script_drift=allow_script_drift,
                       expected_revision=expected_revision, operation_key=operation_key, control_intent=payload(control_intent))
        frozen = self.store._read(workflow_run_id, 'run.json')
        if frozen.get('workflow_run_id') != workflow_run_id:
            raise ValueError('运行身份与目录不匹配')
        definition = frozen['workflow_snapshot']
        # 旧冻结定义也必须先拒绝；不能先申请claim或排队，再把异步批次当原生单任务恢复。
        validate_definition_eligibility(definition)
        if frozen.get('status') == 'queued':
            # 初始队列的恢复不消费补丁和新控制键，且不能退到 allow。
            if (from_step_id is not None or patched_step_output is not None or updated_data_sources is not None
                    or allow_script_drift or resolution_origin is not None
                    or expected_revision is not None and expected_revision != frozen.get('revision', 0)):
                raise ValueError('WORKFLOW_QUEUED_INITIAL_START_CANNOT_BE_REPLACED')
            result = self.recover_queued_workflow(workflow_run_id, queue_authority=queue_authority,
                                                  queue_attestor=queue_attestor)
            if result is None:
                sealed = _requires_queue_proof(definition.get('_initial_queue'))
                return {'status': 'skipped', 'workflow_run_id': workflow_run_id,
                        'error_code': 'BUSINESS_ACCESS_DENIED' if sealed else 'WORKFLOW_QUEUE_TICKET_UNCONFIRMED',
                        'effect_outcome': 'not_started',
                        'reason_code': 'inspect_original_queue_and_run_before_retry'}
            from .run_store import _decode_run
            return self._policy_receipt(result, _decode_run(frozen))
        # LLM: 参数只捕获本次原运行的显式恢复意图；已持并发claim的worker避让同门等待者的瞬时探针锁，同线程重入仍立即拒绝。
        # 函数用途: 将冻结的恢复请求交给取得claim的原执行器。
        def callback():
            return self._with_bound_claim_retry(workflow_run_id, concurrency_policy,
                lambda: self._resume_workflow_run(workflow_run_id, from_step_id, **options))
        original_policy = ((frozen.get('concurrency_claim') or {}).get('record') or {}).get('policy', 'allow')
        if original_policy != 'allow':
            concurrency_policy = original_policy
        from .run_store import _decode_run
        decoded = _decode_run(frozen)
        previous_operation = (frozen.get('control_operations') or {}).get(operation_key, {})
        proof_only = bool(_terminal_agent_repair_steps(decoded)
                          or previous_operation.get('terminal_agent_reconciliation') is True)
        if proof_only:
            options['terminal_agent_reconciliation'] = True
            if options['expected_revision'] is None and concurrency_policy != 'allow':
                options['expected_revision'] = decoded.revision
            try:
                return callback()
            finally:
                if original_policy != 'allow':
                    _reconcile_workflow_claim(self.owner_home, decoded.workflow_id, workflow_run_id)
        if concurrency_policy == 'allow':
            return callback()
        if options['expected_revision'] is None:
            options['expected_revision'] = frozen.get('revision', 0)
        self._require_workflow_enabled(definition)
        # G5a-R3：非allow策略的dispatch会先绑定claim改写run.json或写排队票据；先对同一快照做只读当前业务预检
        #   （与回调内preflight同门，不论有无operation_key），拒绝时原运行与claim/队列证据不变；回调内与每次副作用前仍复核。
        self._authorize_run(decoded, 'preflight')
        fingerprint = None
        intent = None
        if operation_key:
            intent = self._resume_control_intent(options['control_intent'], from_step_id, options['patched_step_output'],
                options['updated_data_sources'], resolution_origin, allow_script_drift)
            intent_digest = hashlib.sha256(json.dumps(intent, sort_keys=True, ensure_ascii=False,
                                                      allow_nan=False).encode()).hexdigest()
            previous_op = (frozen.get('control_operations') or {}).get(operation_key)
            if isinstance(previous_op, dict):
                if previous_op.get('state') == 'completed':
                    # FLAG-8：原账本已完成的同键控制在任何claim/排队前经begin_control回放（核动作/修订/意图，零写入），不再入队。
                    return self.store.begin_control(workflow_run_id, action='resume', operation_key=operation_key,
                                                    expected_revision=options['expected_revision'], intent=intent)[1]
                if (previous_op.get('action') != 'resume'
                        or previous_op.get('expected_revision') != options['expected_revision']
                        or previous_op.get('intent') != intent_digest):
                    raise ValueError('IDEMPOTENCY_CONFLICT')
            fingerprint = hashlib.sha256(json.dumps({'action': 'resume', 'intent': intent_digest,
                'expected_revision': options['expected_revision']}, sort_keys=True, ensure_ascii=False,
                allow_nan=False).encode()).hexdigest()
        if frozen.get('status') in ('cancelled', 'cancelling'):
            raise ValueError('WORKFLOW_CANCELLED')
        result = dispatch(self.owner_home, 'workflow', frozen['workflow_id'], workflow_run_id,
                          concurrency_policy, callback, queue_limit=queue_limit, _lifecycle=self.store,
                          operation_key=operation_key or None, operation_fingerprint=fingerprint)
        if isinstance(result, dict) and result.get('status') == 'completed_replay':
            return self.store.begin_control(workflow_run_id, action='resume', operation_key=operation_key,
                                            expected_revision=options['expected_revision'], intent=intent)[1]
        if isinstance(result, dict):
            return self._policy_receipt({**result, 'workflow_run_id': workflow_run_id}, decoded)
        return result

    # LLM: 恢复意图是原控制账指纹的唯一形状；准入前回放、排队票据指纹与原执行器共用，避免两处漂移。
    # 函数用途: 由显式恢复选项构造begin_control使用的意图。
    @staticmethod
    def _resume_control_intent(control_intent, from_step_id, patched_step_output, updated_data_sources,
                               resolution_origin, allow_script_drift):
        return control_intent if control_intent is not None else {
            'from_step_id': from_step_id, 'patched_step_output': patched_step_output,
            'updated_data_sources': updated_data_sources, 'resolution_origin': resolution_origin,
            'allow_script_drift': allow_script_drift}

    # LLM: 公共准入后只消费原run冻结定义、CAS和控制操作账，不从可编辑资产重建运行。
    # 函数用途: 在原运行排他锁内验证和执行一次显式恢复。
    def _resume_workflow_run(self, workflow_run_id, from_step_id=None, *, patched_step_output=None, updated_data_sources=None,
                            resolution_origin: Literal['user', 'agent', 'system'] | None = None, allow_script_drift: bool = False,
                            expected_revision=None, operation_key='', control_intent=None,
                            terminal_agent_reconciliation=False):
        if type(allow_script_drift) is not bool:
            raise ValueError('allow_script_drift必须为布尔值')
        if resolution_origin is not None and resolution_origin not in ('user', 'agent', 'system'):
            raise ValueError('resolution_origin必须为user、agent或system')
        with self.store.execution_lock(workflow_run_id):
            record = self.store.load_run(workflow_run_id)
            definition = self.store.load_workflow_snapshot(workflow_run_id)
            if not operation_key and expected_revision is not None and expected_revision != record.revision:
                raise ValueError('WORKFLOW_RUN_REVISION_CONFLICT')
            from .run_store import closed_by_newer_run, steps_awaiting_decision
            if closed_by_newer_run(record):
                from ..assets.asset_dependents import AssetActionError
                from ..contracts.errors.workflow import closed_workflow_run_hint

                pending = [step.step_id for step in steps_awaiting_decision(record)]
                raise AssetActionError('WORKFLOW_RUN_CLOSED_BY_NEWER_RUN', {
                    'workflow_run_id': workflow_run_id, 'awaiting_step_ids': pending,
                    'effect_outcome': 'not_started', 'next_action': closed_workflow_run_hint(bool(pending)),
                })
            self._require_workflow_enabled(definition)
            if operation_key:
                self._authorize_run(record, 'preflight')
            # 必须先于begin_control的耐久写入，以及原生任务恢复/副作用准入；拒绝不改原证据。
            validate_definition_eligibility(definition)
            proof_steps = _terminal_agent_repair_steps(record)
            proof_only = terminal_agent_reconciliation or bool(proof_steps)
            cleanup, cleanup_admission = (), None
            if not proof_only and record.status not in ('cancelled', 'cancelling'):
                cleanup, cleanup_admission = self._observe_resume_cleanup(record)
            if proof_only and any(option is not None for option in (
                    from_step_id, patched_step_output, updated_data_sources)):
                raise ValueError('WORKFLOW_AGENT_COMPLETION_HOST_ONLY')
            if operation_key:
                intent = self._resume_control_intent(control_intent, from_step_id, patched_step_output,
                                                     updated_data_sources, resolution_origin, allow_script_drift)
                replay, record = self.store.begin_control(workflow_run_id, action='resume', operation_key=operation_key,
                                                          expected_revision=expected_revision, intent=intent,
                                                          **({'terminal_agent_reconciliation': True} if proof_only else {}))
                if replay:
                    return record
            proof_steps = _terminal_agent_repair_steps(record)
            if proof_only:
                if record.status not in ('succeeded', 'failed', 'cancelled'):
                    raise ValueError('WORKFLOW_AGENT_COMPLETION_UNRESOLVED')
                if proof_steps and self._authorize_run(record, 'resume') is not None:
                    raise ValueError('WORKFLOW_AGENT_COMPLETION_HOST_ONLY')
                if proof_steps:
                    record = self._repair_terminal_agent_effects(record, proof_steps)
                else:
                    self._authorize_run(record, 'preflight')
                return self.store.complete_control(workflow_run_id, operation_key) if operation_key else record
            if record.status in ('cancelled', 'cancelling'):
                raise ValueError('WORKFLOW_CANCELLED')
            if cleanup and (cleanup_admission is None or cleanup_admission.reconciled_output is None):
                # 未启动证明可单独提交。已提交效果必须和原修复步骤一并落盘，
                # 避免写到一半丢失会阻止重派的 cleanup_pending。
                self._authorize_run(record, 'preflight')
                self._publish_unstarted_cleanup(record, cleanup)
            admission = cleanup_admission if cleanup_admission is not None else self._authorize_run(record, 'resume')
            from .step_watermarks import repair_pending_watermarks

            record = repair_pending_watermarks(self, record)
            if _requires_terminal_publication_resume(record):
                # 不消费对账裁决或修复选项，冻结定义须与原步骤集一致；只沿原结算/发表链补发终态，不执行后缀。
                if admission is not None or any(option is not None for option in (
                        from_step_id, patched_step_output, updated_data_sources)):
                    raise ValueError('WORKFLOW_TERMINAL_PUBLICATION_ONLY')
                if [(step.step_id, step.mode) for step in record.steps] != [
                        (spec['step_id'], spec['mode']) for spec in definition['steps']]:
                    raise ValueError('WORKFLOW_TERMINAL_PUBLICATION_MISMATCH')
                result = self._drive(record, definition, len(record.steps))
                return self.store.complete_control(workflow_run_id, operation_key) if operation_key else result
            from .release_gate import WorkflowEffectAdmission
            if isinstance(admission, WorkflowEffectAdmission):
                if admission.reconciled_output is not None:
                    if patched_step_output is not None or from_step_id not in (None, admission.reconciled_step_id):
                        raise PermissionError('WORKFLOW_RECONCILIATION_CONFLICT')
                    from_step_id, patched_step_output = admission.reconciled_step_id, admission.reconciled_output
                    resolution_origin = 'system'
                if admission.effect_not_started or admission.reconciled_output is not None:
                    record.effect_outcome = 'not_started' if admission.effect_not_started else 'confirmed'
            if patched_step_output is not None and any(
                    isinstance(step.escalation_result.get('pending_review'), dict)
                    and step.escalation_result['pending_review'].get('schema') == 'workflow.pending-review.v1'
                    and not step.escalation_result.get('effect_started') for step in record.steps):
                from .business_scope import WorkflowPolicyRefusal
                raise WorkflowPolicyRefusal('WORKFLOW_REVIEW_PATCH_FORBIDDEN', details={
                    'recommended_action': 'request_approval',
                    'recovery_hint': '原待审步骤尚未执行，不能用修复输出替代审核；请完成原候选的独立审核后恢复。'})
            if _requires_native_agent_resume(record):
                if from_step_id is not None or patched_step_output is not None or updated_data_sources is not None:
                    raise ValueError('WORKFLOW_AGENT_COMPLETION_HOST_ONLY')
                if any(has_subworkflow_obligation(step) for step in record.steps) or _subworkflow_publication_pending(record):
                    result = self._resume_subworkflows(record, definition)
                else:
                    result = self._resume_agent(record, definition)
                return self.store.complete_control(workflow_run_id, operation_key) if operation_key else result
            ids = [s.step_id for s in record.steps]
            if from_step_id is not None and from_step_id not in ids:
                raise ValueError('恢复步骤不存在')
            dag_sched = self._get_dag_scheduler()
            is_dag = (
                dag_sched is not None
                and (
                    any(bool(s.get('depends_on')) for s in definition.get('steps', ()))
                    or getattr(dag_sched, 'should_schedule_dag', lambda d: False)(definition)
                )
                and hasattr(dag_sched, 'build_dag')
            )
            deps = {}
            reverse_deps = {}
            incomplete_ids = {step.step_id for step in record.steps if step.status not in SUCCESS}
            reset_ids = None
            if is_dag:
                deps, reverse_deps, _ = dag_sched.build_dag(definition['steps'])
                step_by_id = {step.step_id: step for step in record.steps}
                if from_step_id is not None:
                    start = ids.index(from_step_id)
                    ancestors = self._dag_step_closure(deps.get(from_step_id, ()), deps)
                    if any(step_by_id[anc].status not in SUCCESS for anc in ancestors if anc in step_by_id):
                        raise ValueError('不能跳过未成功的前序步骤')
                    reset_ids = self._dag_step_closure({from_step_id}, reverse_deps)
                else:
                    start = next((i for i, step in enumerate(record.steps) if step.status not in SUCCESS), len(ids))
                    reset_ids = self._dag_step_closure(incomplete_ids, reverse_deps) if incomplete_ids else set()
            else:
                start = ids.index(from_step_id) if from_step_id is not None else next(
                    (i for i, step in enumerate(record.steps) if step.status not in SUCCESS), len(ids))
                if any(step.status not in SUCCESS for step in record.steps[:start]):
                    raise ValueError('不能跳过未成功的前序步骤')
            repaired = None
            if patched_step_output is not None:
                if start == len(ids):
                    raise ValueError('没有可注入修复输出的目标步骤')
                repaired = self._patched_step(record.steps[start], definition['steps'][start], patched_step_output, resolution_origin)
            if updated_data_sources is not None and not isinstance(updated_data_sources, (dict, list)):
                raise ValueError('updated_data_sources必须为dict或list')
            blocked = self._resume_script_gate(
                record,
                definition,
                start,
                allow_script_drift,
                step_ids_override=reset_ids,
            )
            if blocked is not None:
                return blocked
            if updated_data_sources is not None:
                definition.setdefault('descriptor', {})['data_sources'] = payload(updated_data_sources)
                definition['_override_data_sources'] = True
                self._save_definition(record, definition)
            if start == len(ids) and record.status == 'succeeded':
                return self.store.complete_control(workflow_run_id, operation_key) if operation_key else record
            if is_dag:
                rebuilt = []
                for idx, spec in enumerate(definition['steps']):
                    sid = spec['step_id']
                    if repaired is not None and idx == start:
                        rebuilt.append(repaired)
                    elif sid in reset_ids:
                        can_preserve_partial = (
                            not repaired
                            and (
                                idx == start
                                or (sid in incomplete_ids and not (deps.get(sid, set()) & reset_ids))
                            )
                            and (spec.get('foreach') is not None or self._is_pending_native_review(record.steps[idx])
                                 or continuing_retry(record.steps[idx]))
                        )
                        if can_preserve_partial:
                            rebuilt.append(replace(record.steps[idx], status='pending', needs_repair=False, error_code='', error_message=''))
                        else:
                            rebuilt.append(_pending(spec))
                    else:
                        rebuilt.append(record.steps[idx])
                steps = tuple(rebuilt)
                drive_start = max(start + bool(repaired), 1 if any(s.status in SUCCESS for s in steps) else 0)
            else:
                suffix = [_pending(spec) for spec in definition['steps'][start + bool(repaired):]]
                pending_native_review = (not repaired and start < len(ids)
                    and self._is_pending_native_review(record.steps[start]))
                if not repaired and start < len(ids) and (definition['steps'][start].get('foreach') is not None
                        or pending_native_review or continuing_retry(record.steps[start])):
                    suffix[0] = replace(record.steps[start], status='pending', needs_repair=False, error_code='', error_message='')
                steps = record.steps[:start] + ((repaired,) if repaired else ()) + tuple(suffix)
                drive_start = start + bool(repaired)
            record = replace_run_record(record, dict(steps=steps, status='running', ended_at=0, failed_step_id='',
                             needs_repair=False, current_step_id='', final_output={}, resumed_from_step_id=ids[start] if start < len(ids) else ''))
            record = replace_run_record(record, dict(breakpoint=None))
            if repaired:
                published = self.store.save_step_result(workflow_run_id, repaired, resuming=True)
                record.revision = published.revision
            self.store.save_run(record, resuming=True)
            if repaired:
                self._step_progress(record, repaired, {'seq': record.progress_seq})
            result = self._drive(record, definition, drive_start)
            return self.store.complete_control(workflow_run_id, operation_key) if operation_key else result

    resume_workflow = resume_workflow_run

    def reconcile_pending_cleanup(self, workflow_run_id, observations):
        """Owner 维护只附原操作身份证据或证明未启动，不执行原步骤。"""
        from .orphan_maintenance import read_effect_cleanup_receipt

        with self.store.execution_lock(workflow_run_id):
            record = self.store.load_run(workflow_run_id)
            if record.owner_id != self.owner_id:
                return 0, ()
            steps = self._observe_unstarted_cleanup(record)
            if steps:
                self._publish_unstarted_cleanup(record, steps)
                return len(steps), ()
            consumed = []
            for step in record.steps:
                facts = step.escalation_result
                obligation = facts.get('cleanup_pending')
                if not isinstance(obligation, dict):
                    continue
                evidence = read_effect_cleanup_receipt(observations, obligation)
                if evidence is None:
                    continue
                binding, receipt = evidence
                if (binding.get('owner_id') != record.owner_id
                        or binding.get('execution_definition_ref') != record.execution_definition_ref):
                    continue
                facts.update(tool_operation_binding=binding, tool_receipt=receipt)
                obligation['exit_proof'] = 'verified_operation_receipt'
                consumed.append(obligation['effect_reservation_id'])
            if consumed:
                self.store.save_run(record)
            return len(consumed), tuple(consumed)

    def _observe_unstarted_cleanup(self, record):
        from .dag_scheduler import cleanup_proves_not_started

        pending = tuple(step for step in record.steps if step.escalation_result.get('cleanup_pending'))
        if any(not cleanup_proves_not_started(self, record.workflow_run_id, step) for step in pending):
            return None
        return pending

    def _observe_resume_cleanup(self, record):
        from .dag_scheduler import cleanup_worker_exited
        from .release_gate import WorkflowEffectAdmission

        cleanup = self._observe_unstarted_cleanup(record)
        if cleanup is not None:
            return cleanup, None
        pending = tuple(step for step in record.steps if step.escalation_result.get('cleanup_pending'))
        if len(pending) == 1:
            step = pending[0]
            proof = step.escalation_result['cleanup_pending']
            if (step.step_id == record.current_step_id
                    and cleanup_worker_exited(self, record.workflow_run_id, step)
                    and not proof['batch_attempt_ids']):
                # 使用原治理端口的原attempt效果证明，不能把调用方传入的修复输出当成证据。
                admission = self._authorize_run(record, 'resume')
                if isinstance(admission, WorkflowEffectAdmission) and (
                        admission.effect_not_started or admission.reconciled_output is not None
                        and admission.reconciled_step_id == step.step_id):
                    return pending, admission
        raise ValueError('WORKFLOW_EFFECT_CLEANUP_PENDING: 原尝试效果未结算，请核对原运行及步骤回执')

    def _publish_unstarted_cleanup(self, record, steps):
        from .run_store import settle_step_effect

        step_ids = {step.step_id for step in steps}
        for step in record.steps:
            if step.step_id not in step_ids:
                continue
            facts = step.escalation_result
            proof = facts.pop('cleanup_pending')
            settle_step_effect(step, marker=False, interrupted=True)
            for row in step.batches:
                if row.get('attempt_id') in proof['batch_attempt_ids']:
                    row.update(status='pending', started_at=0, finished_at=0, error_code='')
                    row.pop('attempt_id')
            step.batches_summary = batch_summary(step.batches) if step.batches else {}
        if not any(item.escalation_result.get('effect_started') for item in record.steps):
            execution_receipt(record, effect_outcome='not_started')
        self.store.save_run(record)

    def _authorize_run(self, record, phase, *, definition=None):
        """冻结选择不等于执行许可；新业务入口每次副作用都消费当前宿主授权。"""
        # 恢复只核原持久身份，空Owner的旧run也不能由当前宿主补签。
        if self.owner_id and record.owner_id != self.owner_id:
            raise PermissionError('WORKFLOW_OWNER_MISMATCH')
        if phase != 'cancel':
            required = getattr(record, '_declared_review_required', None)
            if required is None:
                frozen = definition if definition is not None else self.store.load_workflow_snapshot(record.workflow_run_id)
                from .native_governance import validated_workflow_review_policy
                policy = validated_workflow_review_policy(frozen.get('descriptor', {}).get('metadata', {}))
                required = bool(policy and policy['steps'])
                # 单个不可变运行的临时缓存，不创建第二个持久策略源或逐步骤重复读大快照。
                record._declared_review_required = required
            if required and not callable(self.run_authorizer):
                from .business_scope import WorkflowPolicyRefusal
                raise WorkflowPolicyRefusal('WORKFLOW_REVIEW_SERVICE_UNAVAILABLE', details={
                    'workflow_run_id': record.workflow_run_id, 'effect_outcome': 'not_started',
                    'reason': 'declared_review_policy_without_host_governance',
                    'recommended_action': 'change_strategy',
                    'recovery_hint': '未执行；请在原Owner和任务中装配原审核服务后继续，不要删除策略、另建空间或重做副作用。'})
        if record.scope_snapshot or record.business_context:
            if not callable(self.run_authorizer):
                raise PermissionError('WORKFLOW_BUSINESS_AUTHORIZATION_UNAVAILABLE')
            scope = record.scope_snapshot
            context = record.business_context
            if context and context.get('owner_id') != record.owner_id:
                raise PermissionError('WORKFLOW_OWNER_MISMATCH')
            if scope.get('scope_mode') == 'unassigned':
                raise PermissionError('WORKFLOW_UNASSIGNED')
            if scope.get('scope_mode') == 'spaces' and context.get('space_id') not in scope['space_ids']:
                raise PermissionError('WORKFLOW_SPACE_MISMATCH')
        if callable(self.run_authorizer):
            return self.run_authorizer(record, phase)
        return None

    def _resume_subworkflows(self, record, definition):
        """在原运行锁下对账已派发的子流程，等它们结清后才恢复后缀。"""
        workflow_run_id = record.workflow_run_id
        for step, spec in zip(record.steps, definition['steps'], strict=True):
            if not has_subworkflow_obligation(step):
                continue
            before = payload(step)
            child_id, child = read_obligated_child(self, record, step, spec)
            if child is None:
                mark_child_missing(step, child_id)
            else:
                self._authorize_run(child, 'preflight')
                if child_is_settled(child) or child.status in ('failed', 'skipped', 'cancelled'):
                    apply_child_result(step, child, spec)
                    if before != payload(step):
                        step.ended_at = time.time()
                else:
                    step.status, step.needs_repair = 'waiting_for_agent', False
                    step.error_code = step.error_message = ''
                    step.escalation_result['subworkflow_receipt']['status'] = child.status
            if before != payload(step):
                record = self.store.save_step_result(workflow_run_id, step, resuming=True)
                self._step_progress(record, step, {'seq': record.progress_seq})

        failed = next((step for step in record.steps if step.status == 'failed'), None)
        if failed is not None:
            outcome = 'unknown' if any(has_subworkflow_obligation(step) for step in record.steps) else 'failed'
            if (record.status == 'failed' and record.current_step_id == failed.step_id
                    and record.phase == 'terminal' and record.effect_outcome == outcome):
                return record
            record = replace_run_record(record, dict(status='failed', current_step_id=failed.step_id,
                failed_step_id=failed.step_id, needs_repair=True, ended_at=time.time()))
            record = self._finalize_record(record, definition)
            execution_receipt(record, phase='terminal', effect_outcome=outcome)
            self.store.save_run(record, resuming=True)
            return record
        waiting = next((step for step in record.steps if step.status == 'waiting_for_agent'
                        or (_agent_task_obligation(step) and not step.escalation_result.get('completion_ref'))), None)
        if waiting is not None:
            if (record.status != 'waiting_for_agent' or record.current_step_id != waiting.step_id
                    or record.phase != 'waiting_for_agent'):
                record = replace_run_record(record, dict(status='waiting_for_agent', current_step_id=waiting.step_id,
                    needs_repair=False, failed_step_id='', ended_at=0, breakpoint=None))
                execution_receipt(record, phase='waiting_for_agent', effect_outcome='running')
                self.store.save_run(record, resuming=True)
            return record

        start = next((i for i, step in enumerate(record.steps) if step.status not in SUCCESS), len(record.steps))
        blocked = self._resume_script_gate(record, definition, start, False)
        if blocked is not None:
            return blocked
        record = replace_run_record(record, dict(status='running', needs_repair=False, failed_step_id='',
            ended_at=0, breakpoint=None))
        self.store.save_run(record, resuming=True)
        return self._drive(record, definition, start)

    # LLM: 仅显式恢复在原执行锁和授权门后发表；每次写入都携带恢复意图，普通晚到写仍受终态守卫拒绝。
    # 函数用途: 找回原任务或继续已证明未开始的原提交，不重放成功前缀或在恢复这一拍执行后缀。
    def _verify_agent_terminal_effect(self, record, step):
        from .run_store import settle_agent_terminal_effect

        if self.agent_steps is None:
            raise ValueError('WORKFLOW_AGENT_EXECUTOR_UNAVAILABLE')
        reference = step.escalation_result.get('completion_ref')
        completion = self.agent_steps.completion(record, step)
        if completion is not None:
            if reference:
                if (completion.get('completion_ref') == reference and step.status in ('succeeded', 'failed')
                        and (step.status == 'succeeded') == (completion.get('status') == 'completed')
                        and settle_agent_terminal_effect(step, completion=completion)):
                    return
            elif (record.status == 'cancelled' and not completion.get('outstanding_refs')
                    and not completion.get('cleanup_error') and completion.get('effect_outcome') not in ('unknown', 'partial')
                    and settle_agent_terminal_effect(step, cancelled=True)):
                return
        raise ValueError('WORKFLOW_AGENT_COMPLETION_UNRESOLVED')

    def _repair_terminal_agent_effects(self, record, steps):
        from .run_store import _concurrency_settled

        for step in steps:
            self._verify_agent_terminal_effect(record, step)
        if record.effect_outcome in ('', 'running', 'unknown') and _concurrency_settled(record):
            execution_receipt(record, effect_outcome='confirmed' if record.status == 'succeeded' else 'failed')
        self.store.save_run(record)
        return record

    def _resume_agent(self, record, definition):
        """继续核对原步骤，不因暂停/失败重新分配attempt或执行成功前缀。"""
        validate_definition_eligibility(definition)
        if self.agent_steps is None:
            raise ValueError('WORKFLOW_AGENT_EXECUTOR_UNAVAILABLE')
        index = next((i for i, step in enumerate(record.steps)
            if _agent_task_obligation(step) and not step.escalation_result.get('completion_ref')), None)
        if index is None:
            completed = next((step for step in reversed(record.steps) if _agent_task_obligation(step)
                and step.escalation_result.get('completion_ref') and step.status in ('succeeded', 'failed')), None)
            if completed is None:
                raise ValueError('WORKFLOW_AGENT_COMPLETION_UNRESOLVED')
            # A recovered step leaf can precede the run update. Repair its
            # effect evidence and leave suffix dispatch to a later resume.
            if _agent_effect_needs_repair(completed):
                self._verify_agent_terminal_effect(record, completed)
            record = replace_run_record(record, dict(status='running' if completed.status == 'succeeded' else 'failed',
                needs_repair=completed.needs_repair, failed_step_id=completed.step_id if completed.needs_repair else '',
                current_step_id=completed.step_id, breakpoint=None))
            self.store.save_run(record, resuming=True)
            self._step_progress(record, completed, {'seq': record.progress_seq})
            return record
        step = record.steps[index]
        previous = payload(step.escalation_result)
        result = step.escalation_result
        # 只消费本次恢复前已经落盘的证据；本次刚证明absence不能立即启动工作。
        retry_absent = (result.get('submission_state') == 'not_started'
            and result.get('reconciliation_state') == 'absent' and not result.get('task_id'))
        has_store = getattr(getattr(self.agent_steps, 'background_service', None), 'store', None) is not None
        recovery = ('session_task_dispatch' in result and (
            result.get('submission_state') == 'unknown' or not result.get('task_id'))
            or has_store and result.get('submission_state') == 'unknown')
        if recovery:
            checked = self.agent_steps.reconcile(record, step)
            if (retry_absent and checked and not result.get('task_id')
                    and result.get('submission_state') == 'not_started' and result.get('reconciliation_state') == 'absent'):
                self._admit_effect(record, step)
                self.agent_steps.submit(record, definition['steps'][index], step)
        elif not step.escalation_result.get('task_id'):
            self._admit_effect(record, step)
            self.agent_steps.submit(record, definition['steps'][index], step)
        # 对账这一拍只恢复原引用；不能顺带运行模型、脚本或工作流后缀。
        completion = None if recovery else self.agent_steps.completion(record, step)
        if completion is None:
            changed = step.status != 'waiting_for_agent' or record.status != 'waiting_for_agent'
            step.status = 'waiting_for_agent'
            if changed or previous != step.escalation_result:
                # 已经过同一原运行的恢复授权和 CAS；不能把合法对账误判成外部晚到写入。
                record = self.store.save_step_result(record.workflow_run_id, step, resuming=True)
            if changed:
                record.status = 'waiting_for_agent'
                self.store.save_run(record, resuming=True)
            return record
        from .run_store import _concurrency_settled, settle_agent_terminal_effect

        if not settle_agent_terminal_effect(step, completion=completion):
            raise ValueError('WORKFLOW_AGENT_COMPLETION_UNRESOLVED')
        step.status = 'succeeded' if completion['status'] == 'completed' else 'failed'
        step.llm_involved = True
        step.output_snapshot = redact_sensitive_value(payload(completion.get('output', {})))
        step.escalation_result.update({name: completion.get(name) for name in ('completion_ref', 'result_ref', 'run_id')})
        step.error_code = '' if step.status == 'succeeded' else completion.get('error_code', 'WORKFLOW_AGENT_FAILED')
        step.needs_repair, step.ended_at = step.status == 'failed', time.time()
        pending = next((item for item in record.steps if _agent_task_obligation(item)
                        and not item.escalation_result.get('completion_ref')), None)
        failed = next((item for item in record.steps if item.status == 'failed' and item.needs_repair), None)
        status = 'failed' if failed else 'running'
        if pending and not failed:
            status = 'failed' if record.status == 'failed' else 'waiting_for_agent'
        record = replace_run_record(record, dict(status=status, needs_repair=bool(failed),
            failed_step_id=failed.step_id if failed else '', current_step_id=(failed or pending or step).step_id,
            breakpoint=None))
        if status == 'failed' and _concurrency_settled(record):
            execution_receipt(record, phase='terminal', effect_outcome='failed')
        self.store.save_run(record, resuming=True)
        self._step_progress(record, step, {'seq': record.progress_seq})
        if status != 'running':
            return record
        return self._drive(record, definition, index + 1)

    # LLM: 持原execution_lock先完整验身份并保存恢复ID，全部原责任确认前不得完成原control；retained占位避让队列探针瞬时锁。
    # 函数用途: 持续核实和取消同一批任务，未知或未停净时保持取消中。
    def cancel_workflow_run(self, workflow_run_id, *, expected_revision, operation_key):
        """取消不排在自身保留占位后；运行锁退出之后才按原证明结算占位。"""
        from .run_store import _RunBusy
        restricted = self.store._concurrency_policy(workflow_run_id) != 'allow'
        workflow_id = self.store._read(workflow_run_id, 'run.json')['workflow_id'] if restricted else None
        try:
            for attempt in range(40):
                try:
                    return self._cancel_workflow_run(workflow_run_id, expected_revision=expected_revision,
                                                     operation_key=operation_key)
                except _RunBusy as exc:
                    if not restricted or exc.reason_code == 'WORKFLOW_EXECUTION_REENTRANT' or attempt == 39:
                        raise
                    proof = (self.store._read(workflow_run_id, 'run.json').get('concurrency_claim') or {})
                    if proof.get('phase') != 'retained':
                        raise
                    time.sleep(0.005)
        finally:
            if restricted:
                _reconcile_workflow_claim(self.owner_home, workflow_id, workflow_run_id)

    # LLM: 原执行锁和CAS内核实全部原责任；已结清终态仅完成控制回执，未知责任继续清理而不伪造完成。
    # 函数用途: 取消原运行或确认它已经结束，不改写已结清的历史结果。
    def _cancel_workflow_run(self, workflow_run_id, *, expected_revision, operation_key):
        """原执行锁内逐条清理结构化派发责任；只有全部确认才完成原控制回执。"""
        from .run_store import (
            _concurrency_settled,
            agent_step_settled,
            settle_agent_terminal_effect,
        )

        with self.store.execution_lock(workflow_run_id):
            record = self.store.load_run(workflow_run_id)
            self._authorize_run(record, 'cancel')
            replay, record = self.store.begin_control(workflow_run_id, action='cancel', operation_key=operation_key,
                                                      expected_revision=expected_revision)
            if replay:
                return []
            if proof_steps := _terminal_agent_repair_steps(record):
                record = self._repair_terminal_agent_effects(record, proof_steps)
            if (record.status in ('succeeded', 'failed', 'skipped', 'cancelled') and _concurrency_settled(record)
                    and not any(has_subworkflow_obligation(step) for step in record.steps)):
                # 已结清终态只确认本次控制，不经过 cancelling，也不覆盖原成功或失败。
                self.store.complete_control(workflow_run_id, operation_key)
                return []
            record.status = 'cancelling'
            self.store.save_run(record)
            cleanup = self._observe_unstarted_cleanup(record)
            if cleanup:
                self._publish_unstarted_cleanup(record, cleanup)
            outstanding = [
                step.escalation_result['cleanup_pending'].get('attempt_id') or step.step_id
                for step in record.steps if step.escalation_result.get('cleanup_pending')
            ]
            obligations = []
            for step in record.steps:
                if _agent_task_obligation(step) and not agent_step_settled(step):
                    previous = payload(step.escalation_result)
                    reconcile = getattr(self.agent_steps, 'reconcile', None)
                    checked = reconcile(record, step) if callable(reconcile) else self.agent_steps is not None
                    if previous != step.escalation_result:
                        record = self.store.save_step_result(workflow_run_id, step)
                    obligations.append((step, checked))
            # 所有身份先核验；恢复的canonical ID已在同一原run/step落盘，之后才能取消。
            for step, checked in obligations:
                previous = payload(step.escalation_result)
                if (not checked or not self.agent_steps.cancel(record, step)
                        or not settle_agent_terminal_effect(step, cancelled=True)):
                    outstanding.append(step.escalation_result.get('task_id') or step.escalation_result.get('attempt_id') or step.step_id)
                if previous != step.escalation_result:
                    record = self.store.save_step_result(workflow_run_id, step)
            if any(has_subworkflow_obligation(step) for step in record.steps):
                specs = self.store.load_workflow_snapshot(workflow_run_id)['steps']
                for step, spec in zip(record.steps, specs, strict=True):
                    if not has_subworkflow_obligation(step):
                        continue
                    previous = payload(step)
                    unresolved = self._cancel_subworkflow(record, step, spec)
                    if unresolved:
                        outstanding.append(unresolved)
                    if previous != payload(step):
                        record = self.store.save_step_result(workflow_run_id, step)
            record.status = 'cancelling' if outstanding else 'cancelled'
            if _concurrency_settled(record):
                outcome = 'failed' if any(s.escalation_result.get('effect_started') for s in record.steps) else 'not_started'
                execution_receipt(record, phase='terminal', effect_outcome=outcome)
            self.store.save_run(record)
            if not outstanding:
                self.store.complete_control(workflow_run_id, operation_key)
            return outstanding

    def _cancel_subworkflow(self, record, step, spec):
        """沿子运行原控制账反复核对，直到原子运行终态可见。"""
        from .run_store import _RunBusy

        child_id, child = read_obligated_child(self, record, step, spec)
        if child is None:
            mark_child_missing(step, child_id)
            return child_id or step.step_id
        if child_is_settled(child):
            self._authorize_run(child, 'cancel')
        else:
            key = f'subworkflow-cancel:{child_id}'
            try:
                data = self.store._read(child_id, 'run.json', concurrent_publication=True)
                previous = data.get('control_operations', {}).get(key)
                revision = previous['expected_revision'] if previous else data['revision']
                if self.cancel_workflow_run(child_id, expected_revision=revision, operation_key=key):
                    return child_id
            except FileNotFoundError:
                _, child = read_obligated_child(self, record, step, spec)
                if child is not None:
                    raise
                mark_child_missing(step, child_id)
                return child_id
            except _RunBusy:
                return child_id
            except ValueError as error:
                if str(error) == 'WORKFLOW_RUN_REVISION_CONFLICT':
                    return child_id
                raise
            _, child = read_obligated_child(self, record, step, spec)
            if child is None:
                mark_child_missing(step, child_id)
                return child_id
            if not child_is_settled(child):
                return child_id
        apply_child_result(step, child, spec)
        step.ended_at = time.time()
        return ''

    # LLM: 项目覆盖走原只读Store，旧meta只在正式Store缺失时读；正文摘要不授执行权。
    # 函数用途: 统一读取引擎当前作用域的脚本代码与元数据。
    def _script_metadata(self, script_id):
        return (ScriptStore(self.owner_home, workspace_root=self.workspace_root).get_script(script_id)
                or load_script(self.owner_home, script_id)[1])

    # LLM: 不可用依赖保留缺失pin，由实际步骤生成断点；代码摘要和资产版本不由输出正文推导。
    # 函数用途: 冻结指定步骤脚本的revision、hash及来源。
    def _script_pins(self, steps):
        pins = {}
        for spec in steps:
            if not spec.get('script_id'):
                continue
            try:
                row = self._script_metadata(spec['script_id'])
                pins[spec['step_id']] = _script_pin(spec['script_id'], row)
            except (OSError, ValueError, KeyError):
                pins[spec['step_id']] = {'script_id': spec['script_id'], 'revision': None, 'code_sha256': '', 'source_scope': 'missing'}
        return pins

    # LLM: 非漂移故障可修复当前依赖及后缀中完全相同原pin的同版本复用；其它后续/确认断点仍核原pin，前缀不变。
    # 函数用途: 接纳当前故障资产修复，拦截其它后续漂移，仅在核验通过后发表新pin。
    def _dag_step_closure(self, seed_ids, adjacency):
        seen = set(seed_ids)
        stack = list(seen)
        while stack:
            curr = stack.pop()
            for nxt in adjacency.get(curr, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    @staticmethod
    def _is_pending_native_review(step):
        return (
            step.error_code in {'WORKFLOW_REVIEW_REQUIRED', 'WORKFLOW_REVIEW_STALE', 'WORKFLOW_REVIEW_CHANGES_REQUESTED',
                'WORKFLOW_REPLAN_READY', 'WORKFLOW_REPLAN_FAILED', 'WORKFLOW_REWORK_LIMIT_REACHED', 'WORKFLOW_REWORK_NO_PROGRESS'}
            and isinstance(step.escalation_result.get('pending_review'), dict)
            and step.escalation_result['pending_review'].get('schema') == 'workflow.pending-review.v1'
            and not step.escalation_result.get('effect_started')
        )

    def _resume_script_gate(self, record, definition, start, allow, *, step_ids_override=None):
        steps_scope = (
            [spec for spec in definition['steps'] if spec['step_id'] in step_ids_override]
            if step_ids_override is not None
            else definition['steps'][start:]
        )
        current = self._script_pins(steps_scope)
        frozen = definition.get('_frozen_scripts', {})
        historical = {key for key, value in current.items() if not _same_pin(frozen.get(key), value)
                      and historical_pin_available(self.owner_home, frozen.get(key))}
        target = record.steps[start] if start < len(record.steps) else None
        repaired = set()
        if target and target.needs_repair and target.error_code != 'SCRIPT_REVISION_DRIFT' and target.step_id in current:
            previous, replacement = frozen.get(target.step_id), current[target.step_id]
            repaired = {key for key, value in current.items() if key not in historical and (key == target.step_id
                        or previous and _same_pin(frozen.get(key), previous) and _same_pin(value, replacement))}
        changed = next((key for key, value in current.items() if key not in repaired and key not in historical
                        and not _same_pin(frozen.get(key), value)), None)
        if changed is None or allow:
            approved = {key: value for key, value in current.items() if (allow or key in repaired) and not _same_pin(frozen.get(key), value)}
            if approved:
                definition['_frozen_scripts'] = {**frozen, **approved}
                self._save_definition(record, definition)
            return None
        index = next(i for i, step in enumerate(record.steps) if step.step_id == changed)
        step = replace(record.steps[index], error_code='SCRIPT_REVISION_DRIFT',
                       error_message='依赖脚本版本已变化，需显式allow_script_drift确认', ended_at=time.time(),
                       status='paused_for_resume', needs_repair=True)
        steps = record.steps[:index] + (step,) + record.steps[index + 1:]
        blocked = replace_run_record(record, dict(steps=steps, status='paused_for_resume', needs_repair=True, current_step_id=changed,
                          failed_step_id=changed, ended_at=time.time(), breakpoint=self._breakpoint(step, index)))
        self.store.save_run(blocked)
        self._notify_breakpoint(blocked)
        return blocked

    # LLM: 一基位置对应冻结定义，错误消息统一脱敏；主动暂停也有明确恢复选项，不推断执行身份。
    # 函数用途: 构造公开断点对象。
    def _breakpoint(self, step, index):
        return redact_sensitive_value({'step_index': index + 1, 'step_id': step.step_id, 'step_name': step.name,
            'status': 'failed' if step.needs_repair or step.error_code else step.status,
            'error_code': step.error_code or 'WORKFLOW_PAUSED', 'error_message': step.error_message,
            'failed_at': datetime.fromtimestamp(step.ended_at or time.time(), timezone.utc).isoformat(),
            'can_resume': True, 'resume_options': ['rerun_from_step', 'updated_data_sources', 'patched_step_output']})

    # LLM: 通知失败不覆盖已保存运行事实；只经当前Owner通知出口，不自行解析通道或发送认证。
    # 函数用途: 把具体断点交给IM账本及可用outbox。
    def _notify_breakpoint(self, record):
        emit_asset_im_notification(self.owner_home, event_type='workflow_breakpoint', title=record.workflow_name,
            message=f'{record.workflow_name}: {record.current_step_id}',
            payload={'workflow_run_id': record.workflow_run_id, 'workflow_id': record.workflow_id,
                     'total_steps': record.total_steps, 'completed_steps': record.completed_steps, 'breakpoint': record.breakpoint})

    # LLM: 正式登记v2的必填输出与类型合同沿原parser验证；旧v1兼容但留结构化警告，不升级冻结定义。
    # 函数用途: 更新进度、构造断点并核工作流合同，保留末步真实final_output。
    def _finalize_record(self, record, definition):
        record = replace_run_record(record, dict(workflow_name=definition['descriptor']['name'], total_steps=len(record.steps),
                         completed_steps=sum(step.status in SUCCESS for step in record.steps)))
        error = ''
        if record.status == 'succeeded':
            merged_outputs = {}
            for step in record.steps:
                if step.status in ('succeeded', 'escalated_recovered') and isinstance(step.output_snapshot, dict):
                    merged_outputs.update(step.output_snapshot)
            if isinstance(record.final_output, dict):
                merged_outputs.update(record.final_output)
            contract = definition['descriptor'].get('io_contract', {})
            version = workflow_output_contract_version(definition['descriptor'].get('metadata', {}))
            if isinstance(record.final_output, list) and not contract.get('outputs') and not contract.get('output_types'):
                pass
            elif contract.get('output_types') or not merged_outputs or version == 2 and contract.get('outputs'):
                _, error = parse_script_output(json.dumps(merged_outputs), contract)
            elif contract.get('outputs'):
                _, legacy_error = parse_script_output(json.dumps(merged_outputs), contract)
                if legacy_error and record.steps:
                    last = record.steps[-1]
                    warning = {'code': 'WORKFLOW_LEGACY_OUTPUT_CONTRACT_UNVERIFIED',
                        'contract_version': 1, 'validation_error': legacy_error,
                        'missing_keys': [key for key in contract['outputs'] if key not in merged_outputs][:100],
                        'null_keys': [key for key in contract['outputs']
                            if key in merged_outputs and merged_outputs[key] is None
                            and key not in contract.get('nullable_outputs', ())][:100],
                        'executed_step_count': len(record.steps),
                        'next_action': '旧冻结合同保留兼容；如需强制必填校验，请正式重新登记或修订工作流后开启新运行，勿盲目重试旧运行'}
                    details = {**last.escalation_result, 'output_contract_warning': warning}
                    record = replace_run_record(record, dict(steps=(*record.steps[:-1],
                        replace(last, escalation_result=details))))
        if error:
            record = replace_run_record(record, dict(status='failed', needs_repair=True,
                current_step_id=record.steps[-1].step_id if record.steps else '',
                failed_step_id=record.steps[-1].step_id if record.steps else ''))
        partial = next((step for step in record.steps if record.status == 'succeeded'
                        and step.status in ('succeeded', 'escalated_recovered')
                        and isinstance(step.escalation_result.get('partial_failure'), dict)), None)
        if partial is not None:
            # foreach 按 continue 跑完全部批和后续步骤，但有失败项：该步骤收口为失败、运行不能报成功（监控据此按失败通知）；
            #   resume 从它续跑时逐批账本只重跑失败批。
            steps = tuple(replace(step, status='failed', needs_repair=True) if step is partial else step for step in record.steps)
            record = replace_run_record(record, dict(status='failed', needs_repair=True, steps=steps,
                completed_steps=sum(step.status in SUCCESS for step in steps),
                current_step_id=partial.step_id, failed_step_id=partial.step_id))
        if record.status not in ('failed', 'paused_for_resume'):
            return replace_run_record(record, dict(breakpoint=None))
        index = next((i for i, step in enumerate(record.steps) if step.step_id == record.current_step_id), max(len(record.steps) - 1, 0))
        step = record.steps[index] if record.steps else StepExecutionRecord('', '工作流输出', '', 'failed', 0, record.ended_at, 0, False)
        if error:
            from .script_runner import output_contract_error_message
            step = replace(step, needs_repair=True, error_code='WORKFLOW_OUTPUT_CONTRACT_VIOLATION',
                           error_message=output_contract_error_message(
                               error, merged_outputs, contract, subject='工作流输出（各步骤输出合并后）') or error)
        breakpoint = self._breakpoint(step, index)
        if partial is not None:
            breakpoint['partial_failure'] = payload(partial.escalation_result['partial_failure'])
        if error:
            breakpoint['output_contract_validation'] = {
                'contract_version': version, 'validation_error': error,
                'missing_keys': [key for key in contract.get('outputs', ()) if key not in merged_outputs][:100],
                'null_keys': [key for key in contract.get('outputs', ())
                    if key in merged_outputs and merged_outputs[key] is None
                    and key not in contract.get('nullable_outputs', ())][:100],
                'executed_step_count': len(record.steps),
                'next_action': '步骤已执行；请补齐声明的必填输出并沿原断点修复，不要把工作流当作成功或盲目重跑有副作用步骤',
            }
        return replace_run_record(record, dict(breakpoint=breakpoint))

# LLM: 复用原执行链；debug显式副作用许可与内存标志由调用方传入，不能从config/mock授予权限。
# 类用途: 执行正式工作流，或默认只预览一个节点而不改变正式运行、资产修订及外部业务。
class WorkflowEngine(_WorkflowRunLifecycle):
    # LLM: 默认False在映射/条件后阻止业务副作用；显式True不写RunStore/摘要/pin或升级，返回原mode与新旧DTO键。
    # 函数用途: 只调试目标节点，报告渲染输入、分支、预览和未持久化正式运行；脚本仍走原沙箱。
    def debug_step(self, workflow_id: str, step_id: str, *, mock_inputs: dict | None = None,
                   context_overrides: dict | None = None, timeout_seconds: float = 30.0,
                   allow_side_effects: bool = False):
        if type(allow_side_effects) is not bool:
            raise ValueError('allow_side_effects必须为布尔值')
        if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
                or not 0 < timeout_seconds <= 3600):
            raise ValueError('调试超时必须为(0,3600]秒')
        if any(value is not None and not isinstance(value, dict) for value in (mock_inputs, context_overrides)):
            raise ValueError('调试输入和上下文必须是对象')
        definition, descriptor = _definition(self.owner_home, workflow_id, self.workspace_root)
        self._require_workflow_enabled(definition)
        selected = next((spec for spec in definition['steps'] if spec['step_id'] == step_id), None)
        if selected is None:
            raise ValueError('调试步骤不存在')
        spec = payload(selected)
        inputs, outputs = payload(mock_inputs or {}), payload(context_overrides or {})
        spec['inputs_map'] = {key: value for key, value in spec.get('inputs_map', {}).items() if key not in inputs}
        spec['timeout_seconds'] = min(float(spec.get('timeout_seconds') or timeout_seconds), timeout_seconds)
        # 失败调试不能通过escalation回调间接持久化修复；debug保留原失败，不触发兜底。
        spec['on_error'] = 'fail'
        run = WorkflowRunRecord(f'debug-{uuid.uuid4().hex[:12]}', descriptor['id'],
            descriptor.get('owner_id', ''), 'debug', 'running', time.time(), 0, 0,
            inputs=inputs, ephemeral_debug=True)
        from .native_governance import validated_workflow_review_policy
        policy = validated_workflow_review_policy(definition.get('descriptor', {}).get('metadata', {}))
        run._declared_review_required = bool(policy and policy['steps'])
        record = replace(_pending(spec), status='running', input_snapshot=payload(inputs), started_at=time.time())
        timer = time.monotonic()
        try:
            self._perform(record, spec, outputs, definition, run, record_summary=False,
                          allow_side_effects=allow_side_effects)
        except Exception as exc:
            from ..runtime_errors import compact_error_message

            record.status, record.error_code = 'failed', getattr(exc, 'error_code', 'STEP_EXECUTION_ERROR')
            record.error_message = f'调试步骤执行失败（{type(exc).__name__}）: {compact_error_message(exc)}'
        status = ('skipped' if record.status == 'skipped' else 'succeeded'
                  if record.status in ('succeeded', 'escalated_recovered', 'paused_for_resume') else 'failed')
        error_detail = None
        if status == 'failed':
            error_detail = {'code': record.error_code, 'message': record.error_message}
            if record.escalation_result.get('condition_outcome') == 'unknown':
                error_detail.update(condition_outcome='unknown', effect_state=record.escalation_result['effect_state'])
        return StepDebugResult(workflow_id=descriptor['id'], step_id=step_id, step_type=record.mode, status=status,
            duration_ms=(time.monotonic() - timer) * 1000, output_data=record.output_snapshot,
            rendered_input=record.input_snapshot, condition_branch=record.escalation_result.get('condition_branch'),
            logs=record.escalation_result.get('debug_logs', []),
            dry_run=record.escalation_result.get('dry_run', False),
            side_effects_blocked=record.escalation_result.get('side_effects_blocked', False),
            error_detail=error_detail).to_dict()

    # LLM: 补丁仅替代输出；脚本合同来自当前授权作用域，故障默认agent/确认默认user，清理门保持。
    # 函数用途: 校验恢复输出并合成来源明确且输入不变的步骤。
    def _patched_step(self, target, spec, patched, resolution_origin: Literal['user', 'agent', 'system'] | None = None):
        origin = resolution_origin if resolution_origin is not None else ('agent' if target.needs_repair else 'user')
        if origin not in ('user', 'agent', 'system'):
            raise ValueError('resolution_origin必须为user、agent或system')
        if target.escalation_result.get('cleanup_error'):
            raise ValueError('进程组清理未验证，不能用输出补丁恢复')
        if not isinstance(patched, dict):
            raise ValueError('patched_step_output必须为dict')
        output = payload(patched)
        if spec.get('script_id'):
            contract = target.escalation_result.get('io_contract')
            if not contract:
                contract = self._script_metadata(spec['script_id']).get('io_contract', {})
            output, error = parse_script_output(json.dumps(output, allow_nan=False), contract)
            if error:
                raise ValueError(f'修复输出不符合脚本契约: {error}')
        return replace(target, status='escalated_recovered', output_snapshot=redact_sensitive_value(output), needs_repair=False,
                       llm_involved=bool(target.llm_involved or origin == 'agent'), error_code='', error_message='', ended_at=time.time(),
                       escalation_result=redact_sensitive_value({**payload(target.escalation_result),
                           'recovered': True, 'repaired_via': 'patched_step_output', 'resolution_origin': origin}))

    # LLM: 调用方持运行执行锁；独立快照与Store实际读取的内嵌定义保持同源，拒绝跟随链接。
    # 函数用途: 原子保存更新后的冻结数据源，供本轮及重启后续跑复用。
    def _save_definition(self, record, definition):
        safe = redact_sensitive_value(payload(definition))
        write_text_atomic_beneath(self.owner_home, ('data', 'workflow_runs', record.workflow_run_id, 'workflow_snapshot.json'),
                                  json.dumps(safe, ensure_ascii=False, allow_nan=False) + '\n')
        self.store.save_run(record, definition)

    # LLM: 项目/全局命中不写同名Owner摘要；原Store协议和失败隔离保持，不扩大只读资产写权限。
    # 函数用途: 尽力回写最近状态、耗时及错误。
    def _record_summary(self, record):
        try:
            summary = WorkflowStore(self.owner_home, workspace_root=self.workspace_root).record_run_summary
            breakpoint = record.breakpoint or {}
            error = ': '.join(str(breakpoint[key]) for key in ('error_code', 'error_message') if breakpoint.get(key))
            if not error:
                error = next((f'{s.error_code}: {s.error_message}' for s in record.steps if s.step_id == record.failed_step_id), '')
            summary(record.workflow_id, record.status, record.duration_ms,
                    datetime.fromtimestamp(record.ended_at, timezone.utc).isoformat(), last_error=error,
                    blocking=False, run_id=hashlib.sha256(json.dumps(
                        [record.workflow_run_id, record.ended_at]).encode('utf-8')).hexdigest())
        except Exception as exc:
            error_type = type(exc).__name__
            clock = _summary_warning_clock('workflow:' + error_type)
            now = time.monotonic()
            if now - clock[0] >= 60:
                clock[0] = now
                error = str(redact_sensitive_value(str(exc)))[:512]
                logging.getLogger(__name__).warning('workflow summary write failed error_type=%s error=%s',
                    error_type, error, extra={'error_type': error_type, 'error': error})

    # LLM: 获取DAG调度器；支持构造注入与外部模块延迟加载 (WF-08)。
    # 函数用途: 解析可选的 DAG 调度器实例或模块。
    def _get_dag_scheduler(self):
        if self.dag_scheduler is not None:
            return self.dag_scheduler
        try:
            from . import dag_scheduler
            return dag_scheduler
        except ImportError:
            return None

    # LLM: 失败保存若确认原run已经终结则返回耐久记录；支持DAG并行波次调度委托与顺序执行回退。
    # 函数用途: 调度后缀步骤，更新当前进度并结算整次运行。
    def _drive(self, record, definition, start):
        # 宿主scope可能发表真实attempt；资格拒绝必须先于进入scope，不能只靠scope内的校验。
        validate_definition_eligibility(definition)
        # scope只包真正取得原run执行锁后的执行，不包准入/排队；回放终态不创建宿主attempt。
        if self.execution_scope is not None:
            with self.execution_scope(self, record) as engine:
                return engine._drive_in_scope(record, definition, start)
        return self._drive_in_scope(record, definition, start)

    def _drive_in_scope(self, record, definition, start):
        # 内部/已排队调用也不得先发表新attempt；资格错误不转换为失败批次或可恢复执行。
        validate_definition_eligibility(definition)
        state = {'record': record, 'phase': 'preflight', 'started': bool(start), 'committed': False}
        has_depends_on = any(bool(s.get('depends_on')) for s in definition.get('steps', ()))
        dag_sched = self._get_dag_scheduler()
        should_dag = has_depends_on or (dag_sched is not None and getattr(dag_sched, 'should_schedule_dag', lambda d: False)(definition))
        use_dag = should_dag and dag_sched is not None and hasattr(dag_sched, 'execute_workflow_dag')
        try:
            if use_dag:
                return dag_sched.execute_workflow_dag(
                    engine=self, record=record, definition=definition, start=start, execution_state=state,
                )
            return self._drive_steps(record, definition, start, execution_state=state)
        except (KeyboardInterrupt, SystemExit, ToolCancelled, InterruptedError) as exc:
            current = self._committed_record(state)
            if current is None:
                current = self._pause_failed_run(state, definition, exc, interrupted=True)
            exc.record = current
            exc.receipt = WorkflowExecutionError(current, exc).receipt
            raise
        except Exception as exc:
            committed = self._committed_record(state)
            if committed is not None:
                return committed
            current = self._pause_failed_run(state, definition, exc)
            if state.get('terminal_record_observed'):
                return current
            raise WorkflowExecutionError(current, exc) from exc

    # LLM: 原原子写可能已提交但ACK失败；只以同一RunStore完整回读确认，观察失败不能用暂停覆盖可能已提交的终态。
    # 函数用途: 核实原终态提交事实，区别真正未提交和提交结果未知。
    def _committed_record(self, state):
        if state['committed']:
            return state['record']
        if state['phase'] != 'terminal':
            return None
        try:
            persisted = self.store.load_run(state['record'].workflow_run_id)
            if payload(persisted) == payload(state['record']) and execution_receipt(persisted) == execution_receipt(state['record']):
                return persisted
        except Exception:
            state['commit_observation_unknown'] = True
        return None

    # LLM: 只修复原run发表；终态/CAS拒绝时回读一次，已终结则不发布未保存暂停的通知和摘要。
    # 函数用途: 统一收口执行异常和取消，保留成功前缀并尽力保存可恢复暂停。
    def _pause_failed_run(self, state, definition, error, *, interrupted=False):
        from ..runtime_errors import compact_error_message

        current = state['record']
        steps = tuple(replace(step, status='paused_for_resume', needs_repair=True, ended_at=time.time())
                      if step.status == 'running' else step for step in current.steps)
        cause_code = str(getattr(error, 'error_code', '') or '').strip()
        breakpoint = {'error_code': 'WORKFLOW_PAUSED' if interrupted else 'WORKFLOW_EXECUTION_FAILED',
                      'error_message': compact_error_message(error), 'error_type': type(error).__name__,
                      'phase': state['phase'],
                      'can_resume': not any(step.escalation_result.get('cleanup_pending') for step in steps)}
        if cause_code and cause_code != breakpoint['error_code']:
            breakpoint['reported_error_code'] = cause_code
        current = replace_run_record(current, dict(steps=steps, status='paused_for_resume', needs_repair=True,
            ended_at=time.time(), completed_steps=sum(step.status in SUCCESS for step in steps), breakpoint=breakpoint))
        execution_receipt(current, phase=state['phase'],
            effect_outcome='unknown' if state['started'] else 'not_started',
            definition_ref=workflow_definition_ref(definition, kind='workflow'))
        if state.get('commit_observation_unknown'):
            current.breakpoint['can_resume'] = False
        else:
            try:
                self.store.save_run(current)
            except Exception as save_error:
                if str(save_error) in ('WORKFLOW_RUN_TERMINAL', 'WORKFLOW_RUN_REVISION_CONFLICT'):
                    try:
                        persisted = self.store.load_run(current.workflow_run_id)
                    except Exception:
                        persisted = None
                    if persisted is not None and persisted.status in ('cancelled', 'succeeded', 'failed', 'skipped'):
                        state['terminal_record_observed'] = True
                        return persisted
                current.breakpoint['can_resume'] = False
        for hook in (self._notify_breakpoint, self._record_summary):
            try:
                hook(current)
            except Exception:
                # 附属通知和统计不得遮蔽原取消或执行异常。
                pass
        return current

    # LLM: execution_state只属于本次调用栈，发表异常沿原run保存成功前缀，不在engine实例上放跨运行可变状态。
    # 函数用途: 执行原顺序步骤并在每个IO边界更新当前事实。
    def _run_sequential_retry(self, step, spec, outputs, definition, record, state):
        """Keep the synchronous run coordinator across reservations and dispatch only eligible attempts."""
        from .batching import (
            drain_workflow_futures,
            wait_for_workflow_work,
            workflow_drain_deadline,
        )
        from .dag_scheduler import _submit_step_worker, retain_unresolved_step, settle_batch_work
        from .step_retry import RetryWake, start_retry, wait_for_retry

        def persist_batch(batch_step):
            nonlocal record
            record = self.store.save_step_result(record.workflow_run_id, batch_step)
            state['record'] = record

        while True:
            waiting = pending_retry(step)
            step.escalation_result.setdefault('effect_state', 'reserved')
            step.escalation_result['effect_reservation_id'] = uuid.uuid4().hex
            if waiting:
                state.update(record=record, phase='retry_backoff', started=any(
                    item.escalation_result.get('effect_started') for item in record.steps
                ))
                sleeper = getattr(self, 'retry_sleep', None)
                if sleeper is None:
                    observed_at = wait_for_retry(self, waiting['next_eligible_at'])
                else:
                    observed_at = wait_for_retry(self, waiting['next_eligible_at'], sleeper=sleeper)
                _check_stop()
                step.started_at = observed_at
                start_retry(step, reserve_effect=True)
                current = self.store.start_step_retry(record.workflow_run_id, step, observed_at=observed_at)
                if current is None:
                    raise ValueError('WORKFLOW_RUN_REVISION_CONFLICT')
                record = current
            else:
                record = self.store.save_step_result(record.workflow_run_id, step)
            state.update(record=record, phase='started', started=True)
            future = _submit_step_worker(self, step, spec, outputs, definition, record)
            try:
                wait_for_workflow_work((future,))
                step, result = future.result()
            except (KeyboardInterrupt, SystemExit, ToolCancelled, InterruptedError) as interruption:
                from .run_store import settle_step_effect

                drain_workflow_futures((future,), deadline=workflow_drain_deadline(), cancel_queued=True)
                if future.cancelled():
                    settle_step_effect(step, marker=False, interrupted=True)
                elif future.done() and future.exception() is None:
                    step, result = future.result()
                    if isinstance(result, BatchContinuation):
                        step, _ = result.settle_step(interruption)
                else:
                    retain_unresolved_step(self, record.workflow_run_id, step, future)
                state['started'] = bool(step.escalation_result.get('effect_started') or any(
                    item.step_id != step.step_id and item.escalation_result.get('effect_started')
                    for item in record.steps
                ))
                return record, step, interruption
            if not isinstance(result, RetryWake):
                if isinstance(result, BatchContinuation):
                    result.bind_persistence(persist_batch)
                    step, result = settle_batch_work(result)
                return record, step, result
            current = self.store.reserve_step_retry(
                record.workflow_run_id, result.step, expected_attempt_id=result.expected_attempt_id,
            )
            if current is None:
                raise ValueError('WORKFLOW_RUN_REVISION_CONFLICT')
            record, step = current, result.step

    def _drive_steps(self, record, definition, start, *, execution_state=None):
        state = execution_state
        progress = {'seq': record.progress_seq}
        for pending in record.steps[start:]:
            self._step_progress(record, pending, progress)
        timer = time.monotonic()
        outputs = {s.step_id: payload(s.output_snapshot) for s in record.steps[:start] if s.status in SUCCESS and s.status != 'skipped'}
        previous_steps = {step.step_id: step for step in record.steps}
        for spec in definition['steps'][start:]:
            previous = previous_steps.get(spec['step_id'])
            retry = previous is not None and pending_retry(previous)
            pending_review = (previous is not None
                and isinstance(previous.escalation_result.get('pending_review'), dict)
                and previous.escalation_result['pending_review'].get('schema') == 'workflow.pending-review.v1'
                and not previous.escalation_result.get('effect_started'))
            template = (StepExecutionRecord.from_dict(previous.to_dict())
                        if previous is not None and (spec.get('foreach') is not None
                            or pending_review or continuing_retry(previous))
                        else _pending(spec))
            step = replace(template, status='running', started_at=time.time(), input_snapshot=payload(record.inputs),
                           error_code='', error_message='', needs_repair=False)
            # 所有真实步骤先落准确 attempt；审核及异步完成都绑定此身份。
            if spec.get('retry_policy'):
                policy = spec['retry_policy']
                if isinstance(policy, dict):
                    step.max_attempts = int(policy.get('max_attempts', 1))
            if not pending_review and not retry:
                step.escalation_result['attempt_id'] = uuid.uuid4().hex
                if continuing_retry(step):
                    step.escalation_result.pop('effect_state', None)
                    step.escalation_result.pop('effect_outcome', None)
                    step.escalation_result['effect_started'] = False
            state.update(record=record, phase='step_publish')
            if not retry:
                record = self.store.save_step_result(record.workflow_run_id, step)
            clock = time.monotonic()
            self._step_progress(record, step, progress)
            state.update(record=record)
            try:
                _check_stop()
                condition = spec.get('condition')
                try:
                    matched = not condition or evaluate_condition(condition, outputs, record.inputs)
                except ConditionIndeterminate as error:
                    mark_condition_indeterminate(step, error)
                else:
                    if matched:
                        if (spec.get('retry_policy') or spec.get('foreach') is not None
                                or current_workflow_deadline() is not None
                                or record.parent_workflow_run_id and step.mode != 'subworkflow'):
                            record, step, interrupted = self._run_sequential_retry(
                                step, spec, outputs, definition, record, state,
                            )
                            if interrupted is not None:
                                raise interrupted
                        else:
                            state.update(record=record, phase='started', started=True)
                            self._execute_step_with_retry_and_watermarks(step, spec, outputs, definition, record)
                    else:
                        step.status = 'skipped'
                        step.escalation_result['skip_reason'] = 'condition_false'
                _check_stop()
            except (KeyboardInterrupt, SystemExit, ToolCancelled, InterruptedError):
                if state['phase'] == 'retry_backoff':
                    raise
                step.ended_at, step.duration_ms = time.time(), (time.monotonic() - clock) * 1000
                state['record'] = replace_run_record(record, dict(steps=tuple(step if item.step_id == step.step_id else item for item in record.steps)))
                raise
            except Exception as exc:
                step.status, step.error_code, step.error_message = 'failed', step.error_code or getattr(exc, 'error_code', 'STEP_EXECUTION_ERROR'), str(exc)
                step.needs_repair = True
            step.ended_at, step.duration_ms = time.time(), (time.monotonic() - clock) * 1000
            record = replace_run_record(record, dict(steps=tuple(step if item.step_id == step.step_id else item for item in record.steps)))
            state.update(record=record, phase='step_publish')
            if step.status in ('succeeded', 'escalated_recovered'):
                self._publish_step_watermark(step, spec, outputs, record)
            record = self.store.save_step_result(record.workflow_run_id, step)
            if step.status == 'waiting_for_agent':
                self._step_progress(record, step, progress)
                return self._publish_waiting_run(record, step)
            self._step_progress(record, step, progress)
            if step.status in ('failed', 'paused_for_resume'):
                if not step.needs_repair and step.output_snapshot:
                    outputs[step.step_id] = payload(step.output_snapshot)
                record = replace_run_record(record, dict(status=step.status, needs_repair=step.needs_repair,
                                 current_step_id=step.step_id, failed_step_id=step.step_id if step.needs_repair else ''))
                break
            if step.status != 'skipped':
                outputs[step.step_id] = payload(step.output_snapshot)
        else:
            record = replace_run_record(record, dict(status='succeeded', needs_repair=False, current_step_id='', failed_step_id=''))
        return self._publish_finished_run(record, definition, state, timer, next(reversed(outputs.values()), {}))

    def _publish_waiting_run(self, record, step):
        record = replace_run_record(record, dict(status='waiting_for_agent', needs_repair=False,
            current_step_id=step.step_id, ended_at=0, breakpoint=None))
        execution_receipt(record, phase='waiting_for_agent', effect_outcome=(
            'unknown' if step.escalation_result.get('submission_state') == 'unknown' else 'running'))
        self.store.save_run(record)
        return record

    def _publish_finished_run(self, record, definition, state, timer, final_output, *, report_unknown_effects=False):
        record = replace_run_record(record, dict(ended_at=time.time(),
            duration_ms=record.duration_ms + (time.monotonic() - timer) * 1000, final_output=final_output))
        state.update(record=record, phase='finalize')
        record = self._finalize_record(record, definition)
        if record.status == 'failed':
            self._notify_unattended_run_failure(record)
        outcome = 'confirmed' if record.status == 'succeeded' else 'failed'
        # DAG 收尾时，未能确认结束的并行步骤仍使运行副作用结果未知。
        if report_unknown_effects and any(step.escalation_result.get('effect_state') == 'unknown' for step in record.steps):
            outcome = 'unknown'
        all_steps_succeeded = (
            bool(record.steps)
            and record.status == 'succeeded'
            and outcome == 'confirmed'
            and all(step.status in SUCCESS for step in record.steps)
        )
        if not all_steps_succeeded:
            _check_stop()
        execution_receipt(record, phase='finalize' if record.breakpoint else 'terminal', effect_outcome=outcome,
            definition_ref=workflow_definition_ref(definition, kind='workflow'))
        state.update(record=record, phase='terminal')
        with interrupt_shield() if all_steps_succeeded else nullcontext():
            self.store.save_run(record)
        state.update(record=record, committed=True)
        if record.breakpoint:
            self._notify_breakpoint(record)
        self._record_summary(record)
        return record

    # LLM: 只投影已发表步骤；序号属于本次执行栈，观察器失败不能改业务或回落文本通道。
    # 函数用途: 向可选XC-1类型端口发送一次节点状态变化。
    def _step_progress(self, run, step, progress):
        if not callable(self.step_observer) or step.status not in ('pending', 'running', 'succeeded', 'failed', 'skipped', 'escalated_recovered', 'paused_for_resume'):
            return
        try:
            run.progress_seq, run.revision = self.store.reserve_progress_seq(run.workflow_run_id)
            progress['seq'] = run.progress_seq
            event = {'workflow_run_id': run.workflow_run_id, 'workflow_id': run.workflow_id,
                     'step_id': step.step_id, 'name': step.name,
                     'status': 'succeeded' if step.status == 'escalated_recovered' else step.status,
                     'duration_ms': max(0, int(step.duration_ms)) if step.status not in ('pending', 'running') else 0,
                     'description': step.description, 'next_step_ids': list(step.next_step_ids), 'seq': progress['seq']}
            self.step_observer(event)
        except Exception:
            # best-effort: 进度只是展示投影，不覆盖业务执行事实。
            pass

    # LLM: 检查是否具备正式单步执行器；支持构造注入、注册表及外部模块延迟加载。
    # 函数用途: 判断指定 step mode 是否已由插件化执行器支持，避免 formal 执行被误判为 UNAVAILABLE。
    def _has_formal_step_executor(self, mode: str, spec: dict | None = None) -> bool:
        if mode in self.step_executors:
            return True
        if mode == 'tool_call':
            if callable(self.tool_step_executor):
                return True
            try:
                from . import tool_steps
                if not hasattr(tool_steps, 'execute_tool_step'):
                    return False
            except ImportError:
                return False
            if spec is not None:
                has_spec = 'tool_spec' in spec or (
                    isinstance(spec.get('config'), dict) and any(
                        k in spec['config'] for k in ('tool_name', 'arguments', 'arguments_map')
                    )
                )
                if not has_spec:
                    return False
            return True
        if mode == 'notification':
            if callable(self.notification_step_executor):
                return True
            try:
                from . import notification_steps
                if not hasattr(notification_steps, 'execute_notification_step'):
                    return False
            except ImportError:
                return False
            if spec is not None:
                has_spec = 'notification_spec' in spec or (
                    isinstance(spec.get('config'), dict) and any(
                        k in spec['config'] for k in ('channel', 'template', 'message')
                    )
                )
                if not has_spec:
                    return False
            return True
        if mode == 'subworkflow':
            if callable(self.subworkflow_step_executor):
                return True
            try:
                from . import subworkflow_steps
                return hasattr(subworkflow_steps, 'execute_subworkflow_step')
            except ImportError:
                return False
        return False

    # LLM: 分派正式扩展节点执行；优先使用属性注入与专用模块，不破坏旧单步调试能力。
    # 函数用途: 执行正式 tool_call, notification, subworkflow 或注册的扩展步骤。
    def _dispatch_formal_step(self, record, spec, outputs, definition, run, context):
        mode = record.mode
        if mode in self.step_executors:
            executor = self.step_executors[mode]
            return executor(engine=self, run=run, workflow=definition, step=record, spec=spec, context=context, outputs=outputs)
        if mode == 'tool_call':
            executor = self.tool_step_executor
            if executor is None:
                from . import tool_steps
                executor = tool_steps.execute_tool_step
            return executor(engine=self, run=run, workflow=definition, step=record, spec=spec, context=context, outputs=outputs)
        if mode == 'notification':
            executor = self.notification_step_executor
            if executor is None:
                from . import notification_steps
                executor = notification_steps.execute_notification_step
            return executor(engine=self, run=run, workflow=definition, step=record, spec=spec, context=context, outputs=outputs)
        if mode == 'subworkflow':
            executor = self.subworkflow_step_executor
            if executor is None:
                from . import subworkflow_steps
                executor = subworkflow_steps.execute_subworkflow_step
            return executor(engine=self, run=run, workflow=definition, step=record, spec=spec, context=context, outputs=outputs)
        raise ValueError(f"No formal executor configured for mode: {mode}")

    # LLM: 包装单步执行；支持 step_retry 重试策略与 step_watermarks 水位持久化 (WF-03 + WF-10)。
    # 函数用途: 结合重试策略执行单步，并在步骤成功后提交已验证水位。
    def _execute_step_with_retry_and_watermarks(self, step, spec, outputs, definition, record):
        retry_runner = self.step_retry_runner
        if retry_runner is None:
            try:
                from . import step_retry
                retry_runner = getattr(step_retry, 'run_step_with_retry', None)
            except ImportError:
                retry_runner = None
        if callable(retry_runner):
            retry_runner(engine=self, step=step, spec=spec, outputs=outputs, definition=definition, run=record,
                         execute_fn=lambda: self._perform(step, spec, outputs, definition, record))
        else:
            self._perform(step, spec, outputs, definition, record)

    def _publish_step_watermark(self, step, spec, outputs, record):
        from .step_watermarks import commit_verified_watermark

        committer = self.watermark_committer or commit_verified_watermark
        committer(engine=self, run=record, step=step, spec=spec, outputs=outputs)

    # LLM: 正式运行终态失败时触发无人值守通知；记录回执于 run.failure_notification，不掩盖失败事实。
    # 函数用途: 当正式运行失败时调用通知扩展，防无限递归 (WF-05)。
    def _notify_unattended_run_failure(self, record):
        if record.ephemeral_debug or record.status != 'failed':
            return
        if getattr(record, 'failure_notification', None) is not None:
            return
        notifier = self.unattended_failure_notifier
        if notifier is None:
            try:
                from . import notification_steps
                notifier = getattr(notification_steps, 'notify_unattended_run_failure', None)
            except ImportError:
                notifier = None
        if callable(notifier):
            try:
                result = notifier(engine=self, run=record)
                if isinstance(result, dict):
                    record.failure_notification = payload(result)
            except Exception as exc:
                record.failure_notification = {'error': str(exc), 'status': 'failed'}

    # LLM: 正式链仍只原三模式；条件别名纯求值，脚本别名及审批/通知都先过debug副作用门，内置mock例外不变。
    # 函数用途: 复用旧脚本执行链并安全分派单节点，不能从mode别名/config或分析器属性取得新权限。
    def _perform(self, record, spec, outputs, definition, run, *, record_summary=True, allow_side_effects=True):
        from .debug_nodes import analysis_preview
        if getattr(run, '_declared_review_required', None) is None:
            from .native_governance import validated_workflow_review_policy
            policy = validated_workflow_review_policy(definition.get('descriptor', {}).get('metadata', {}))
            run._declared_review_required = bool(policy and policy['steps'])
        validate_step_eligibility(spec)
        self._require_step_enabled(spec)
        if spec.get('foreach') is not None and not run.ephemeral_debug:
            self._foreach_step(record, spec, outputs, definition, run)
            return
        if not run.ephemeral_debug and record.mode not in ('deterministic_script', 'llm_skill_analysis', 'llm_prompt', 'hybrid', 'agent_task'):
            if not self._has_formal_step_executor(record.mode, spec):
                record.status, record.error_code = 'failed', 'NODE_EXECUTOR_UNAVAILABLE'
                record.error_message = (
                    f'步骤 {record.step_id!r} 的 mode={record.mode!r} 未安装正式执行器；'
                    '本步骤 not_started，未执行处理器。保存成功只证明定义可保存/调试，不证明可正式运行。'
                    '请将结构化 condition 放到已有正式执行器的步骤上（例如 tool_call），'
                    '或用 debug_step 且 allow_side_effects=false 单步零副作用演练；'
                    '不要仅更换工作流ID后原样 run。示例见 escalation_result.execution_support。')
                record.escalation_result['execution_support'] = {
                    'step_id': record.step_id, 'mode': record.mode, 'formal_executor_available': False,
                    'effect_outcome': 'not_started', 'recommended_action': 'repair_tool_arguments',
                    'formal_step_example': {'step_id': 'check', 'name': '条件成立后读取当前代理状态',
                        'mode': 'tool_call', 'condition': {'op': 'gt',
                            'ref': {'step_id': '$inputs', 'key': 'n'}, 'value': 3},
                        'tool_spec': {'tool_name': 'list_agents', 'arguments': {}}},
                    'debug_example': {'action': 'debug_step', 'workflow_id': run.workflow_id,
                        'step_id': record.step_id, 'mock_inputs': dict(run.inputs), 'allow_side_effects': False},
                    'permission_note': '示例仍须通过当前工具发现、Owner权限和原正式执行授权；不授予额外能力。'}
                record.needs_repair = True
                return
        for key, reference in spec.get('inputs_map', {}).items():
            if (record.mode in ('llm_skill_analysis', 'llm_prompt', 'hybrid') and isinstance(reference, dict)
                    and reference.get('step_id') == '$inputs' and 'key' in reference
                    and reference['key'] not in run.inputs and 'fallback' not in reference):
                raise KeyError(f"分析输入缺失: {reference['key']}")
            try:
                record.input_snapshot[key] = output_value(reference, outputs, run.inputs) if isinstance(reference, dict) and 'step_id' in reference else payload(reference)
            except KeyError as error:
                if not isinstance(reference, dict) or reference.get('step_id') == '$inputs':
                    raise
                raise _missing_reference(record.step_id, key, reference, outputs) from error
        if run.ephemeral_debug and spec.get('condition'):
            condition = spec['condition']
            if not isinstance(condition, dict) or ('equals' not in condition and 'op' not in condition):
                raise ValueError('条件必须是结构化比较')
            try:
                matched = evaluate_condition(condition, outputs, run.inputs)
            except ConditionIndeterminate as error:
                mark_condition_indeterminate(record, error)
                return
            record.escalation_result['condition_branch'] = matched
            if not matched:
                record.status = 'skipped'
                return
        pure = record.mode in ('condition', 'condition_branch') or record.mode == 'script_transform' and not spec.get('script_id')
        local_analysis = (record.mode in ('llm_skill_analysis', 'llm_prompt')
                          and self.analysis_handler is analysis_preview)
        if run.ephemeral_debug and not allow_side_effects and not pure:
            record.escalation_result.update(dry_run=True, side_effects_blocked=True)
            if not local_analysis:
                record.status = 'succeeded'
                record.escalation_result['debug_logs'] = ['仅预览：未执行脚本、外部分析器、网络、工具或子工作流']
                return
        if record.mode == 'agent_task' and (run.ephemeral_debug or self.agent_steps is None):
            if (
                getattr(record, '_worker_effect_admitted', None) is False
                or 'effect_started' not in record.escalation_result
            ):
                record.escalation_result['effect_started'] = False
            raise ValueError('WORKFLOW_AGENT_EXECUTOR_UNAVAILABLE')
        # 纯分析在解析技能和宿主 preflight 之后、真实调用之前准入；缺回调不产生未知效果。
        # hybrid 的脚本仍必须先准入，不能把前段脚本产生的义务误记为未执行。
        analysis_only = record.mode in ('llm_skill_analysis', 'llm_prompt')
        if not analysis_only and self._admit_effect(run, record, outputs=outputs) is False:
            return
        if record.mode == 'agent_task':
            record.status = 'waiting_for_agent'
            self.agent_steps.submit(run, spec, record)
            return
        if record.mode in ('condition', 'condition_branch', 'script_transform', 'http_request', 'tool_call',
                           'subworkflow', 'approval_wait', 'notification'):
            if not run.ephemeral_debug and self._has_formal_step_executor(record.mode, spec):
                context = AnalysisContext(outputs, run.inputs, record.input_snapshot, data_sources=self._sources(definition))
                self._dispatch_formal_step(record, spec, outputs, definition, run, context)
                return
            self._generic_debug_step(record, spec, outputs, definition, run)
            return
        if record.mode in ('deterministic_script', 'script', 'hybrid'):
            self._script_step(record, spec, run, definition, record_summary=record_summary)
            if record.status not in ('succeeded', 'escalated_recovered') or record.mode in ('deterministic_script', 'script'):
                return
            outputs = {**outputs, record.step_id: payload(record.output_snapshot)}
        context = AnalysisContext(outputs, run.inputs, record.input_snapshot, data_sources=self._sources(definition),
                                  required_output_keys=analysis_required_output_keys(definition, spec, outputs))
        if apply_analysis_gate(record, spec, run.steps):
            return
        self._analysis_step(record, spec, context, run=run)

    # LLM: 批执行体不能竞争原run写锁；步骤副作用以WorkflowEffectPhase显式标记与控制阶段严格区分（FLAG-5），原账本由协调线程发表。
    # 函数用途: 记录真实步骤副作用准入，不允许worker独自覆盖父步骤或运行快照。
    def _admit_effect(self, run, record, *, outputs=None):
        from .governance import WorkflowEffectPhase
        from .native_governance import WorkflowReviewPending
        from .release_gate import WorkflowEffectAdmission
        try:
            phase = WorkflowEffectPhase(record.step_id)
            prepare = getattr(getattr(self, 'tool_dispatcher', None), 'workflow_review_precondition', None)
            if callable(prepare):
                phase.review_precondition_reader = lambda snapshot, step: prepare(
                    run=run, step=record, definition=snapshot, engine=self, outputs=outputs or {})
            admission = self._authorize_run(run, phase)
            if worker_admission := getattr(self, '_worker_effect_admission', None):
                worker_admission(run, record)
        except WorkflowReviewPending as error:
            record.escalation_result['pending_review'] = error.binding
            record.escalation_result['reviewers_needed'] = error.reviewers_needed
            if (getattr(record, '_worker_effect_admitted', None) is False
                    or 'effect_started' not in record.escalation_result):
                # DAG协调线程只证明派发；首个宿主审核拒绝证明业务尚未开始。
                # 后续准入拒绝可能已发生真实效果，绝不能清掉其未知义务。
                record.escalation_result['effect_started'] = False
            if error.error_code == 'WORKFLOW_REVIEW_CHANGES_REQUESTED':
                from .rework import perform_replan
                if perform_replan(self, run, record, error.binding):
                    return False
            raise
        if isinstance(admission, WorkflowEffectAdmission):
            record.escalation_result['review_refs'] = list(admission.review_refs)
        if hasattr(record, '_worker_effect_admitted'):
            record._worker_effect_admitted = True
        if not run.ephemeral_debug and not getattr(run, '_batch_worker', False):
            # 真正启动前先记未知义务；崩溃后不能把“还没发表输出”解释成未执行。
            record.escalation_result['effect_started'] = True
            published = self.store.save_step_result(run.workflow_run_id, record)
            run.revision, run.effect_outcome = published.revision, 'unknown'

    # LLM: 只在原执行锁内协调批；恢复沿原步骤保留成功批，worker不保存run或父步骤。
    # 函数用途: 在一个运行中切批、逐批发表并按序聚合输出。
    def _foreach_step(self, record, spec, outputs, definition, run):
        validate_step_eligibility(spec)
        config = validate_foreach(spec['foreach'])
        items = resolve_items(config['from'], run.inputs, outputs)
        plan = pack_items(items, batch_size=config['batch_size'], max_batch_tokens=config['max_batch_tokens'])
        if not record.batches:
            record.batches = [{'index': index, 'status': 'pending', 'item_count': len(batch['items']),
                'input_range': [batch['start'], batch['end']], 'oversize': batch['oversize'],
                'started_at': 0, 'finished_at': 0, 'error_code': '', 'analysis_blocked': False}
                for index, batch in enumerate(plan)]
        if len(record.batches) != len(plan) or any(row['input_range'] != [batch['start'], batch['end']]
                for row, batch in zip(record.batches, plan, strict=True)):
            from .batching import ForeachInvalid
            raise ForeachInvalid('恢复批计划与冻结输入不一致')
        record.escalation_result['effect_started'] = True

        # LLM: 所有写只发生在协调线程，原Store返回的最新revision随即同步。
        # 函数用途: 发表当前逐批账本及进度摘要。
        coordinator_persist = None

        def bind_persistence(callback):
            nonlocal coordinator_persist
            coordinator_persist = callback

        def persist():
            record.batches_summary = batch_summary(record.batches)
            # 重算而非粘住旧阻断：恢复修好失败批后，旧健康也必须随账本更新。
            healths = [health for row in record.batches if (health := query_health(row.get('query_health'))) is not None]
            blocked = [health for health in healths if health['analysis_blocked'] is True]
            if healths:
                record.escalation_result['query_health'] = payload((blocked or healths)[0])
            else:
                record.escalation_result.pop('query_health', None)
            if coordinator_persist is not None:
                coordinator_persist(record)
            elif not run.ephemeral_debug and not getattr(run, '_batch_worker', False):
                published = self.store.save_step_result(run.workflow_run_id, record)
                run.revision, run.effect_outcome = published.revision, 'unknown'

        # LLM: started证明先于派发写入；失败时不得把未分派批计作成功。
        # 函数用途: 为即将启动的批准备独立attempt及账本。
        def prepare(index):
            _check_stop()
            row = record.batches[index]
            row.update(status='running', started_at=time.time(), finished_at=0, error_code='', analysis_blocked=False,
                       attempt_id=uuid.uuid4().hex, output_dir='', output_artifacts=[])
            persist()

        # LLM: 只浅复制引用路径，避免每批复制完整候选列表；分析上下文随后复制本批投影。
        # 函数用途: 将foreach源路径替换为当前分片。
        def batch_view(value, parts, batch):
            if not parts:
                return batch
            copied = dict(value)
            copied[parts[0]] = batch_view(value[parts[0]], parts[1:], batch)
            return copied

        # LLM: 每worker有独立DTO和contextvars；不修改共享engine、定义或父run。
        # 函数用途: 沿原执行链执行一个批，返回真实步骤结果。
        def execute(index):
            batch = plan[index]['items']
            child_spec = payload(spec)
            child_spec.pop('foreach')
            child_spec['_batch_index'] = index
            child_spec['inputs_map'] = {key: value for key, value in child_spec.get('inputs_map', {}).items() if key != config['as']}
            parts = config['from'].split('.')
            inputs = batch_view(run.inputs, parts[1:], batch) if parts[0] == 'inputs' else dict(run.inputs)
            child_outputs = batch_view(outputs, parts, batch) if parts[0] != 'inputs' else dict(outputs)
            inputs = {**inputs, config['as']: batch}
            child_run = replace(run, inputs=inputs)
            child_run._batch_worker = True
            child = replace(_pending(spec), status='running', started_at=record.batches[index]['started_at'], input_snapshot=payload(inputs))
            child.escalation_result['attempt_id'] = record.batches[index]['attempt_id']
            try:
                _check_stop()
                self._perform(child, child_spec, child_outputs, definition, child_run)
                _check_stop()
            except (KeyboardInterrupt, SystemExit, ToolCancelled, InterruptedError):
                raise
            except Exception as exc:
                child.status, child.needs_repair = 'failed', True
                child.error_code, child.error_message = getattr(exc, 'error_code', 'STEP_EXECUTION_ERROR'), str(exc)
            child.ended_at = time.time()
            return child

        # LLM: 结果按index放回原槽，完成乱序不会改变聚合顺序；错误批绝不使用confirmed。
        # 函数用途: 发表单批结果并告诉调度器是否停止新增派发。
        def publish(index, child):
            blocked = child.error_code == 'ANALYSIS_BLOCKED_NO_DATA'
            status = 'blocked' if blocked else 'succeeded' if child.status in ('succeeded', 'escalated_recovered') else 'skipped' if child.status == 'skipped' else 'failed'
            record.batches[index].update(status=status, finished_at=child.ended_at, error_code=child.error_code,
                analysis_blocked=blocked, output=payload(child.output_snapshot),
                query_health=payload(child.escalation_result.get('query_health')), error_message=child.error_message,
                output_dir=child.output_dir, output_artifacts=payload(child.output_artifacts))
            record.llm_involved = record.llm_involved or child.llm_involved
            if child.escalation_result.get('analysis_isolation_replaced') is True:
                record.escalation_result['analysis_isolation_replaced'] = True
            persist()
            return status in ('failed', 'blocked')

        def release_unstarted(index):
            row = record.batches[index]
            row.update(status='pending', started_at=0)
            row.pop('attempt_id', None)
            persist()

        def retain_unresolved(index, future):
            from .dag_scheduler import retain_unresolved_step

            row = record.batches[index]
            row.update(status='failed', error_code='WORKFLOW_EFFECT_CLEANUP_PENDING', finished_at=time.time())
            retain_unresolved_step(self, run.workflow_run_id, record, future, batch_attempt_id=row['attempt_id'])
            persist()

        persist()
        indices = [row['index'] for row in record.batches if row['status'] != 'succeeded']
        dispatcher = BatchDispatch(
            indices, execute, publish, prepare=prepare, max_parallel=config['max_parallel'],
            fail_fast=config['on_batch_error'] == 'fail_fast', release_unstarted=release_unstarted,
            retain_unresolved=retain_unresolved,
            submit=lambda fn, index: submit_workflow_step(
                self, run, partial(fn, index), coordinator=record.mode == 'subworkflow',
            ),
        )

        def finish():
            values = [row['output'] for row in record.batches if row['status'] == 'succeeded']
            record.output_snapshot = merge_outputs(values) if config['mode'] == 'aggregate' else values
            failed = record.batches_summary['failed'] + record.batches_summary['blocked']
            record.needs_repair = bool(failed and config['on_batch_error'] == 'fail_fast')
            record.status = 'failed' if record.needs_repair else 'succeeded'
            record.error_code = 'WORKFLOW_BATCH_FAILED' if record.needs_repair else ''
            record.error_message = '批处理未完成，见逐批账本' if record.needs_repair else ''
            from .batching import batch_partial_failure
            partial = batch_partial_failure(record.batches, plan) if failed else None
            if partial is None:
                record.escalation_result.pop('partial_failure', None)
            elif record.needs_repair:
                record.error_message = '批处理未完成：' + partial['summary']
            else:
                # continue/collect_errors 只让其余批和后续步骤继续；失败项必须明确报告，运行收尾时不算成功。
                record.error_code, record.error_message = 'WORKFLOW_BATCH_PARTIAL_FAILURE', partial['summary']
                record.escalation_result['partial_failure'] = partial

        if getattr(run, '_defer_foreach', False):
            raise BatchContinuation(dispatcher, finish, bind_persistence)
        dispatch_batches(dispatcher)
        finish()

    # LLM: 仅debug通过副作用门后进入；审批不自批，通知只走原Owner通知账/outbox并保留真实状态，不写正式run。
    # 函数用途: 计算条件/转换、审批等待或显式通知；其它外部节点仍需可信执行器，脚本源合同不变。
    def _generic_debug_step(self, record, spec, outputs, definition, run):
        from .debug_nodes import approval_wait_result, evaluate_expression
        config = spec.get('config', {})
        if record.mode in ('condition', 'condition_branch'):
            if 'expression' in config:
                matched = bool(evaluate_expression(config['expression'], record.input_snapshot))
            else:
                matched = record.escalation_result.get('condition_branch')
                if matched is None:
                    raise ValueError('条件节点缺少表达式或结构化比较')
            record.escalation_result['condition_branch'] = matched
            record.output_snapshot = {'matched': matched}
        elif record.mode == 'script_transform' and not spec.get('script_id'):
            if 'expression' in config:
                output = evaluate_expression(config['expression'], record.input_snapshot)
            else:
                output = {key: output_value(value, outputs, record.input_snapshot)
                          if isinstance(value, dict) and 'step_id' in value else payload(value)
                          for key, value in config.get('mapping', record.input_snapshot).items()}
            if not isinstance(output, dict):
                raise ValueError('转换输出必须是JSON对象')
            record.output_snapshot = output
        elif record.mode == 'script_transform':
            self._script_step(record, spec, run, definition, record_summary=False)
            return
        elif record.mode == 'approval_wait':
            record.output_snapshot = approval_wait_result(record.input_snapshot)
        elif record.mode == 'notification':
            title, message = config.get('title', record.name), config.get('message', record.input_snapshot.get('message', ''))
            if not isinstance(title, str) or not isinstance(message, str):
                raise ValueError('通知title/message必须是字符串')
            notice = redact_sensitive_value({'title': title, 'message': message, 'payload': record.input_snapshot})
            dispatched = emit_asset_im_notification(self.owner_home, event_type='workflow_debug_notification', **notice)
            record.output_snapshot = {'dispatch_result': dispatched}
        elif not run.ephemeral_debug or not callable(self.debug_node_handler):
            record.status, record.error_code = 'failed', 'NODE_EXECUTOR_UNAVAILABLE'
            record.error_message = '未配置可信单节点执行器'
            return
        else:
            context = AnalysisContext(outputs, run.inputs, record.input_snapshot)
            output = payload(self.debug_node_handler(payload(spec), context, timeout_seconds=spec['timeout_seconds']))
            if not isinstance(output, dict):
                raise ValueError('节点执行器必须返回JSON对象')
            record.output_snapshot = output
        record.status = 'succeeded'

    # LLM: 当前授权workspace/Owner定义决定开关，临时内联仍受同ID禁用约束，不改冻结步骤。
    # 函数用途: 在新建、恢复前拒绝已关闭工作流。
    def _require_workflow_enabled(self, definition):
        descriptor = definition['descriptor']
        current = WorkflowStore(self.owner_home, workspace_root=self.workspace_root).get_workflow(descriptor['id'])
        business = current.descriptor.metadata.get('business_workflow', {}) if current is not None else {}
        if business.get('lifecycle', 'active') != 'active':
            from .business_scope import WorkflowPolicyRefusal

            raise WorkflowPolicyRefusal('WORKFLOW_RECYCLED')
        if (definition.get('enabled', True) is False or descriptor.get('enabled', True) is False
                or current is not None and not current.enabled):
            raise AssetDisabledError('workflow', descriptor['id'])

    # LLM: 同workspace/Owner只读核验，明确False硬拒绝；确切入口缺失交后续版本门归类，其它坏元数据不吞。
    # 函数用途: 在运行任一步前核对脚本和显式技能是否停用。
    def _require_step_enabled(self, spec):
        if spec.get('script_id'):
            with bind_script_workspace(self.owner_home, self.workspace_root):
                try:
                    script = load_script(self.owner_home, spec['script_id'])[1]
                except _EntrypointMissing:
                    script = None
            if script is not None and script.get('enabled', True) is False:
                raise AssetDisabledError('script', spec['script_id'], scope_layer=script.get('scope_layer', 'owner'))
        self._require_skills_enabled(spec.get('skill_ids', ()))

    # LLM: 精确来源缺失交原宿主resolver处理，已发现Owner技能的关闭不能被外部分析回调绕过。
    # 函数用途: 核对声明或动态解析出来的Skill运行闸。
    def _require_skills_enabled(self, references):
        for reference in references:
            try:
                descriptor = get_owner_skill_descriptor(self.owner_home, reference)
            except FileNotFoundError:
                continue
            if descriptor.get('enabled', True) is False:
                raise AssetDisabledError('skill', reference)

    # LLM: 源/漂移门不变；冻结pin保留历史版本与策略来源，当前快照只作权限上限/一致性绑定；debug不写正式账。
    # 函数用途: 沿原脚本链执行并保留成功/失败日志及调试合同，内存调试不写资产或运行账。
    def _script_step(self, record, spec, run, definition, *, record_summary=True):
        sources = definition.get('descriptor', definition).get('data_sources')
        options = {'override_data_sources': payload(sources)} if sources or definition.get('_override_data_sources') else {}
        if not record_summary:
            options['options'] = {'record_summary': False}
        frozen = definition.get('_frozen_scripts', {}).get(spec['step_id'])
        try:
            metadata = self._script_metadata(record.script_id)
        except (ValueError, FileNotFoundError, _EntrypointMissing):
            if frozen is None:
                raise
            metadata = None
        current = _script_pin(record.script_id, metadata) if metadata is not None else None
        drift = frozen is not None and (current is None or not _same_pin(frozen, current))
        if drift and not historical_pin_available(self.owner_home, frozen):
            result = _preflight_failure(record.script_id, metadata or {}, 'SCRIPT_REVISION_DRIFT', {})
        else:
            # 执行内容相同也不能用当前CAS替换历史来源；编号/旧无编号pin均交原resolver裁决。
            with bind_run_out_target(self.owner_home, run.workflow_run_id, record.step_id,
                    record.escalation_result.get('attempt_id', ''), enabled=not run.ephemeral_debug), \
                    bind_script_execution_record(self.owner_home, record.script_id, self.workspace_root, metadata):
                result = run_script_with_datasources(self.owner_home, record.script_id, record.input_snapshot,
                    runner=self.runner, workspace_root=self.workspace_root, timeout_seconds=spec.get('timeout_seconds'),
                    expected_script_pin=frozen if frozen is not None else current, **options)
        # 只消费runner的启动事实；退出码/超时仅说明进程终止，不能证明外部写入没有发生。
        outcome = getattr(result, 'effect_outcome', '')
        phase = getattr(result, 'phase', '')
        if outcome == 'not_started':
            record.escalation_result.update(effect_started=False, effect_outcome='not_started')
        elif result.ok:
            record.escalation_result.update(effect_started=True, effect_outcome='confirmed')
        elif outcome == 'failed':
            record.escalation_result.update(effect_started=True, effect_outcome='failed')
        else:
            record.escalation_result['effect_outcome'] = 'unknown'
        failure_context = result.escalation_context if isinstance(result.escalation_context, dict) else {}
        effect_basis = str(failure_context.get('effect_basis') or '') if not result.ok else ''
        declared = str(failure_context.get('script_effects') or '')
        if record.escalation_result['effect_outcome'] == 'unknown' and declared in ('read_only', 'idempotent'):
            # 声明可重复的脚本只会因进程组清理未核实而 unknown；按声明自动结清，原事实留在 effect_settlement。
            record.escalation_result.update(effect_started=True, effect_outcome='failed', effect_settlement={
                'decision': 'auto_settled', 'by': 'system', 'basis': f'declared_{declared}', 'at': time.time(),
                'original_effect_outcome': 'unknown', 'effect_basis': effect_basis})
        record.escalation_result['script_execution'] = {
            'phase': phase, 'runner_effect_outcome': outcome, 'exit_code': result.exit_code,
            'business_effect_outcome': record.escalation_result['effect_outcome'],
            **({'effect_basis': effect_basis, 'script_effects': declared} if effect_basis else {})}
        if observation := getattr(result, 'process_cleanup_observation', None):
            record.escalation_result['script_execution']['process_cleanup_observation'] = payload(observation)
        if not record_summary:
            record.escalation_result['debug_logs'] = [text for text in
                (result.stdout_preview, result.stderr_preview) if text]
        record.output_snapshot, record.error_code = payload(result.output_data), result.error_code
        record.output_dir = getattr(result, 'output_dir', '')
        record.output_artifacts = tuple(payload(getattr(result, 'output_artifacts', ())))
        # 合同类错误（如缺输出键）没有 stderr；用 runner 给出的"缺什么、有什么、怎么改"，不留空。
        record.error_message = (result.escalation_context.get('error_message') or result.stderr_preview) if not result.ok else ''
        record.status = 'succeeded' if result.ok else 'failed'
        record.needs_repair = not result.ok
        if isinstance(result.source_check, dict) and isinstance(result.source_check.get('query_health'), dict):
            record.escalation_result['query_health'] = payload(result.source_check['query_health'])
        if result.error_code.startswith('SCRIPT_RUN_OUT_'):
            # 文件归档损失不能被skip或模型修复输出伪装成成功。
            diagnostic = result.escalation_context.get('execution_error')
            if diagnostic:
                record.escalation_result['execution_error'] = redact_sensitive_value(payload(diagnostic))
            return
        if result.ok:
            if isinstance(record.output_snapshot, dict) and record.output_snapshot.get('_pause_for_resume') is True:
                record.status, record.needs_repair = 'paused_for_resume', False
            return
        policy = spec.get('on_error', 'escalate_to_agent')
        debug_logs = record.escalation_result.get('debug_logs', [])
        debug_metadata = {key: record.escalation_result[key] for key in
                          ('condition_branch', 'dry_run', 'side_effects_blocked') if key in record.escalation_result}
        identity = {key: value for key, value in record.escalation_result.items()
                    if key in ('attempt_id', 'review_refs', 'effect_started', 'effect_state', 'effect_outcome',
                               'script_execution', 'retry', 'retry_history', 'query_health', 'effect_settlement')}
        record.escalation_result = {**redact_sensitive_value(payload(result.escalation_context or {})), **identity}
        if not record_summary:
            record.escalation_result.update(debug_logs=debug_logs, **debug_metadata)
        cleanup = result.escalation_context.get('cleanup_error')
        record.escalation_result['repair_guide'] = redact_sensitive_value({
            'failed_step_id': record.step_id, 'script_id': record.script_id, 'error_code': result.error_code,
            'io_contract': payload(result.escalation_context.get('io_contract', {})),
            'resume_options': ['patched_step_output', 'updated_data_sources', 'rerun_from_step']})
        hard_stop = result.error_code in {'SCRIPT_REVISION_DRIFT', 'DATASOURCE_MISSING', 'DATASOURCE_EMPTY'}
        if hard_stop:
            record.status = 'paused_for_resume' if policy == 'escalate_to_agent' else 'failed'
            return
        if policy == 'skip' and not cleanup:
            record.status, record.needs_repair = 'skipped', False
            return
        if policy != 'escalate_to_agent':
            return
        from .step_retry import retry_will_replay

        if retry_will_replay(spec, record):
            # D-11：确定失败且声明的重试策略还会重放时先交重试循环，耗尽后再按 on_error 升级。
            return
        record.status = 'paused_for_resume'
        if self.escalation_handler is None:
            return
        record.llm_involved = True
        self._admit_effect(run, record)
        recovered = payload(self._escalate(spec, result, run))
        if not isinstance(recovered, dict):
            raise ValueError('兜底回调必须返回 JSON 对象')
        record.escalation_result.update({key: value for key, value in redact_sensitive_value(recovered).items()
                                         if key not in ('repair_guide', 'cleanup_error')})
        if cleanup:
            return
        if recovered.get('recovered') is True:
            patched = recovered.get('patched_output', recovered.get('output_data'))
            output, error = parse_script_output(json.dumps(patched), result.escalation_context.get('io_contract', {}))
            if error:
                record.error_code = error
                return
            record.status, record.output_snapshot, record.needs_repair = 'succeeded', output, False

    # LLM: 升级只走三参协议，内部TypeError不能触发换签名重试。
    # 函数用途: 向兜底传入独立步骤、脚本结果和运行快照。
    def _escalate(self, spec, result, run):
        return self.escalation_handler(SimpleNamespace(**payload(spec)), replace(result, **payload(result)),
                                       WorkflowRunRecord.from_dict(run.to_dict())) or {}

    # LLM: 动态解析和宿主详情中的禁用同样硬拒绝，保留原机器码；缺技能/分析器仍不走脚本兜底。
    # 函数用途: 核对引用并读取正文，用完整上下文调用真实分析器。
    def _analysis_step(self, record, spec, context, *, run=None):
        try:
            resolved = self._resolve_skills(spec, context)
            self._require_skills_enabled(resolved)
            record.resolved_skill_ids = resolved
            details = [] if self.skill_details_resolver is None else self.skill_details_resolver(list(resolved))
            if not isinstance(details, list) or not all(isinstance(item, dict) for item in details):
                raise ValueError('技能正文读取器必须返回对象列表')
            for item in details:
                if item.get('enabled', True) is False:
                    raise AssetDisabledError('skill', str(item.get('id', '')))
            context = AnalysisContext(context.prior_outputs, context.run_inputs, context.step_inputs, details, context.data_sources,
                                      run_params=isolation_params(spec, record),
                                      required_output_keys=getattr(context, 'required_output_keys', ()))
        except (LookupError, FileNotFoundError, ValueError) as exc:
            record.status, record.needs_repair = 'failed', True
            record.error_code, record.error_message = getattr(exc, 'error_code', 'SKILL_NOT_FOUND'), str(exc)
            return
        if self.analysis_handler is None:
            record.status, record.needs_repair = 'failed', True
            record.error_code, record.error_message = 'ANALYZER_UNAVAILABLE', '未提供真实技能分析回调'
            return
        preflight = getattr(self.analysis_handler, 'preflight', None)
        if callable(preflight):
            from .analysis_isolation import WorkflowIsolationUnavailable
            try:
                preflight(payload(spec))  # 能力拒绝发生在模型调用和效果准入之前。
            except WorkflowIsolationUnavailable as error:
                record.status, record.needs_repair = 'failed', True
                record.error_code, record.error_message = error.error_code, str(error)
                record.escalation_result['analysis_isolation'] = dict(error.details)
                return
        record.llm_involved = record.llm_involved or getattr(self.analysis_handler, 'llm_involved', True) is not False
        if run is not None and self._admit_effect(run, record, outputs=context.prior_outputs) is False:
            return
        _check_stop()
        try:
            output = self.analysis_handler(payload(spec), context, resolved)
        finally:
            attempts = getattr(context, 'analysis_attempts', None)
            if isinstance(attempts, list):
                record.escalation_result['analysis_attempts'] = redact_sensitive_value(payload(attempts))
        _check_stop()
        output = payload(output)
        if not isinstance(output, dict):
            raise ValueError('分析回调必须返回 JSON 对象')
        record.output_snapshot = output
        # 已返回且通过结构校验的分析结果有完成证明，主动暂停不会制造未知效果。
        record.escalation_result['effect_outcome'] = 'confirmed'
        record.status = 'paused_for_resume' if output.get('_pause_for_resume') is True else 'succeeded'
        record.needs_repair = False

    # LLM: 注入解析器是宿主权威；无解析器只认真实Owner技能，准确来源不能被替换。
    # 函数用途: 按固定step/context协议解析引用，拒绝遗漏必需Skill。
    def _resolve_skills(self, spec, context):
        requested = skill_sequence(spec.get('skill_ids', ()))
        skill_sequence(spec.get('skill_tags', ()))
        if self.skill_resolver is None:
            for skill_id in requested:
                get_owner_skill_descriptor(self.owner_home, skill_id)
            resolved = requested
        else:
            isolated = AnalysisContext(context.prior_outputs, context.run_inputs, context.step_inputs,
                                       context.skill_details, context.data_sources)
            resolved = skill_sequence(self.skill_resolver(SimpleNamespace(**payload(spec)), isolated))
        missing = [item for item in requested if not any(item == actual or ':' not in item
                   and canonical_skill_name(actual) == item for actual in resolved)]
        if missing:
            raise FileNotFoundError('缺少必需Skill: ' + ', '.join(missing))
        return tuple(dict.fromkeys(resolved))

    # LLM: 数据源来自冻结工作流显式配置或其脚本当前权威配置；禁止将不同形状悄悄覆盖。
    # 函数用途: 给动态技能匹配提供完整的已配置数据源。
    def _sources(self, definition):
        descriptor = definition.get('descriptor', definition)
        if descriptor.get('data_sources') or definition.get('_override_data_sources'):
            return payload(descriptor['data_sources'])
        merged = None
        for script_id in dict.fromkeys(s.get('script_id') for s in definition['steps'] if s.get('script_id')):
            metadata = self._script_metadata(script_id)
            sources = metadata.get('data_sources', {})
            if merged is None:
                merged = payload(sources)
            elif isinstance(merged, dict) and isinstance(sources, dict):
                merged.update(payload(sources))
            elif isinstance(merged, list) and isinstance(sources, list):
                merged.extend(payload(sources))
            else:
                raise ValueError('数据源配置形状不一致')
        return merged if merged is not None else {}
