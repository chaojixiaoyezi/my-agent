# LLM: 正式运行沿原账本；debug默认无外部副作用，显式许可仍禁正式账本/摘要/pin；通知仅走原Owner出口。
# 模块用途: 编排正式执行及安全单节点调试，保留模式别名、审批等待和真实通知投递状态。
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Literal

from ..assets.delivery_contracts import AssetDisabledError
from ..assets.workflow_store import (
    BUSINESS_WORKFLOW_METADATA,
    WorkflowDefinition,
    WorkflowStore,
    validate_definition_eligibility,
    with_workflow_step_refs,
)
from ..assets.workflow_store import (
    execution_definition_ref as workflow_definition_ref,
)
from ..common.cancellation import raise_if_cancelled
from ..common.nofollow_fs import read_text_beneath
from ..concurrency.interrupt import is_interrupted
from .batching import (
    batch_summary,
    check_workflow_deadline,
)
from .concurrency_policy import (
    _reconcile_workflow_claim,
    _self_identity,
    dispatch,
    recover_initial_ticket,
)
from .models import (
    StepExecutionRecord,
    WorkflowRunRecord,
    payload,
    safe_path,
)
from .models import redact_bearer_values as redact_sensitive_value
from .pinned_definitions import PinnedDefinitionError, resolve_definition
from .run_store import (
    WorkflowExecutionError,
    WorkflowRunStore,
    execution_receipt,
    replace_run_record,
)
from .script_runner import (
    ScriptRunner,
)
from .step_retry import continuing_retry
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
