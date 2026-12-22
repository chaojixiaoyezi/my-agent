# LLM: 宿主副作用入口只消费原task/子代理root事实；普通任务不写scheduler，不从模型参数或文本推断定时身份。
# 模块用途: 在原模型与后台投递调用边界复用事件副作用lease，不改变原执行器和回执权威。
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass

from . import watchdog


# LLM: 只有开始CAS明确未获准才抛此类型；运输已开始后的中断不能冒充not_started。
#   是业务拒绝而非用户停止：不继承 InterruptedError，执行轮按 FAILED 收口并释放名额，不能记成取消或进入瞬断重试。
# 类用途: 让模型和工具出口保留同一结构化拒绝码。
class SchedulerEffectRejected(RuntimeError):
    # LLM: code只能由宿主选择，不含平台响应、任务正文或凭据。
    # 函数用途: 保存准确未开始错误码，不改变原运行或回执。
    def __init__(self, code):
        self.error_code = code
        super().__init__(code)


# LLM: 与 conversation/task_promotion._terminal_successor_task_id 的派生语法逐字对应：{原根}-continue-{8位hex}，
#   可选 -visit-{n}（n 从 2 起）。原根限不含连字符的 srun_ 身份；其它后缀、多层派生一律不认，原样交给原查询拒绝。
_DERIVED_SCHEDULED_ROOT = re.compile(r'(srun_[0-9A-Za-z_]+)-continue-[0-9a-f]{8}(?:-visit-(?:[2-9]|[1-9][0-9]+))?')


# LLM: 只做身份字符串还原，不读 scheduler；非派生身份与非 srun_ 身份原样返回。
# 函数用途: 把定时续接派生出的任务身份还原成原定时运行根。
def _canonical_scheduled_root(value):
    match = _DERIVED_SCHEDULED_ROOT.fullmatch(value)
    return match.group(1) if match else value


@dataclass(frozen=True)
class _CreationRuns:
    repository: object
    generation: str | None
    runs: dict[str, dict | None]


_creation_runs: ContextVar[_CreationRuns | None] = ContextVar("scheduled_child_creation_runs", default=None)


@contextmanager
def prepare_scheduled_children(agent, root_ids):
    """在取创建锁之前读本批涉及的定时根。等待只包读取，绝不重放创建。"""
    roots = dict.fromkeys(_canonical_scheduled_root(root) for root in root_ids if root.startswith('srun_'))
    if not roots:
        yield
        return
    from ..conversation.input_resource_retry import read_after_contention
    from .repository import SchedulerStoreBusyError

    repository = agent.scheduler_repository

    def read():
        generation = repository._claim_store_generation()
        runs = {root: repository.get_active_run(root, include_clock=False) for root in roots}
        return _CreationRuns(repository, generation, runs)

    # 这里只读不可变快照。领取投影等其它操作有自己的忙子类和接续点。
    snapshot = read_after_contention(read, SchedulerStoreBusyError, lambda exc: type(exc) is SchedulerStoreBusyError)
    with _creation_runs.set(snapshot):
        yield


def scheduled_child_deadline(repository, root_id):
    # 只从已核实的任务根读取冻结时刻；模型参数和可改写的会话属性都不是权限来源。
    if not root_id.startswith('srun_'):
        return None
    root = _canonical_scheduled_root(root_id)
    snapshot = _creation_runs.get()
    # 每个孩子在原发布点核对同一账本代次。批内取消或换代必须重新取权威，不能沿用首个孩子的许可。
    if (snapshot is not None and snapshot.repository is repository and root in snapshot.runs
            and snapshot.generation is not None and not repository._foreign_asset_batch_visible()
            and repository._claim_store_generation() == snapshot.generation):
        run = snapshot.runs[root]
    else:
        run = repository.get_active_run(root, include_clock=False)
    if run is None or run.get('cancel_requested_at'):
        from ..runtime_db.operations import RuntimeConflictError

        raise RuntimeConflictError('定时轮次已关闭，不能再创建子代理')
    return run.get('run_deadline_at')


# LLM: 子代理根只取原SubAgentTask.root_id，当前runner上下文不允许以模型自报参数冒充其它run。
#   父边走到主会话的任务就是尽头：它不是子代理，没有子代理记录，这时是普通前台任务；链上其它记录缺失仍拒绝。
#   定时续接派生的身份先还原成原根再查，直接 task_id 与子代理 root_id 两条路径同一规则。
# 函数用途: 找到当前任务所属的原scheduler根，普通前台任务快速返回空。
def _scheduled_root(agent, task_id):
    value = _canonical_scheduled_root(str(task_id or ''))
    from ..runtime_context import current_subagent_run_id

    child = current_subagent_run_id(agent)
    if not child:
        return value if value.startswith('srun_') else ''
    seen, root = set(), ''
    while child and child not in seen:
        if child.startswith('srun_'):
            return _canonical_scheduled_root(child)
        seen.add(child)
        try:
            task = agent.subagents.load(child)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
            if child == root and isinstance(exc, FileNotFoundError):
                break
            raise SchedulerEffectRejected('SCHEDULER_EFFECT_SOURCE_UNAVAILABLE') from exc
        if task is None:
            raise SchedulerEffectRejected('SCHEDULER_EFFECT_SOURCE_UNAVAILABLE')
        root = str(getattr(task, 'root_id', '') or '')
        child = root if root.startswith('srun_') else str(getattr(task, 'parent_id', '') or '')
    if value.startswith('srun_'):
        raise SchedulerEffectRejected('SCHEDULER_EFFECT_SOURCE_UNAVAILABLE')
    return ''


# LLM: lease只围住原调用生命周期而不持store锁；拒绝必须发生在backend/transport调用之前，finally不覆盖原异常。
# 函数用途: 为准确事件根取得开始资格，调用结束后同nonce释放；普通定时任务保持零写。
@contextmanager
def scheduler_effect_scope(agent, task_id, operation_key, *, kind, allow_terminal=False, replay_key=None):
    root = _scheduled_root(agent, task_id)
    repository = getattr(agent, 'scheduler_repository', None)
    if not root:
        yield
        return
    if repository is None:
        raise SchedulerEffectRejected('SCHEDULER_EFFECT_SOURCE_UNAVAILABLE')
    try:
        candidate = repository.effect_run(root)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
        raise SchedulerEffectRejected('SCHEDULER_EFFECT_SOURCE_UNAVAILABLE') from exc
    if candidate is None:
        raise SchedulerEffectRejected('SCHEDULER_EFFECT_SOURCE_UNAVAILABLE')
    if kind in ('model', 'delivery') and watchdog.budget_blocks_effect(candidate, time.time(), kind=kind):
        raise SchedulerEffectRejected(watchdog.RUN_BUDGET_CODE)
    if candidate.get('event_source') is None and replay_key is None:
        yield
        return
    try:
        if replay_key is not None and candidate.get('claim_id'):
            lease = repository.begin_event_effect(
                candidate, replay_key, kind=kind, allow_terminal=allow_terminal, capture_receipt=True,
            )
        else:
            lease = repository.begin_event_effect(candidate, operation_key, kind=kind, allow_terminal=allow_terminal)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
        if getattr(exc, 'error_code', '') == watchdog.RUN_BUDGET_CODE:
            raise SchedulerEffectRejected(watchdog.RUN_BUDGET_CODE) from exc
        raise SchedulerEffectRejected('SCHEDULER_EVENT_EFFECT_RETIRED') from exc
    try:
        yield lease if replay_key is not None else None
    finally:
        try:
            if replay_key is not None and lease is not None:
                repository.finish_event_effect(lease, receipt=lease.get('receipt'),
                                               reexecutable=lease.get('reexecutable'))
            else:
                repository.finish_event_effect(lease)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError):
            logging.getLogger(__name__).warning('scheduler_event_effect_cleanup_pending')


def run_scheduler_delivery(agent, context, envelope, send, *, allow_terminal=False, request_key=None):
    """同一定时运行链按冻结投递键复用已发回执。"""
    from ..conversation.channels import ComponentDeliveryReceipt, DeliveryReceipt
    from ..delivery.service import ComponentDeliveryReceipt as HostDeliveryReceipt
    from ..delivery.urgent import stored_outcome, urgent_identity

    # 网关请求和 wake ID 会换代。操作键仍绑定实际收件方、回复范围和附件字节。
    actor_task = "" if str(context.task_id or "").startswith("srun_") else context.task_id
    payload = (actor_task, context.channel, context.target, context.mode, context.conversation_id, context.reply_to,
               context.reply_policy, context.provider_thread_id, context.root_id, context.parent_id,
               envelope.content, envelope.format,
               [(item.name, item.sha256 or item.artifact_id) for item in envelope.attachments], envelope.evidence_refs,
               *([urgent_identity(envelope)] if envelope.urgent else ()))
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    key = f"delivery-payload:{digest}"
    if request_key is not None:
        request_digest = hashlib.sha256(json.dumps([actor_task, request_key]).encode()).hexdigest()
        key = f"script-delivery:{request_digest}"
    with scheduler_effect_scope(agent, context.task_id, context.idempotency_key, kind='delivery',
                                allow_terminal=allow_terminal, replay_key=key) as lease:
        if lease is not None and 'replayed_receipt' in lease:
            fields = dict(lease['replayed_receipt'])
            if fields.pop('payload_digest', None) != digest:
                raise SchedulerEffectRejected('SCRIPT_DELIVERY_REQUEST_INVALID')
            receipt_type = HostDeliveryReceipt if fields.pop('host_delivery', False) else DeliveryReceipt
            components = fields.get('component_receipts', ())
            fields['component_receipts'] = (tuple(components) if receipt_type is HostDeliveryReceipt
                                           else tuple(ComponentDeliveryReceipt(**row) for row in components))
            for name in ('attachment_ids', 'evidence_refs'):
                fields[name] = tuple(fields.get(name, ()))
            return receipt_type(content=envelope.content,
                                urgent=tuple(stored_outcome(row) for row in lease['replayed_urgent']), **fields)
        receipt = send()
        if lease is not None:
            if isinstance(receipt, DeliveryReceipt) and receipt.delivery_status == 'sent':
                lease['receipt'] = asdict(receipt)
                lease['receipt'].pop('content')
                # 旧版本按字段名重建回执，多一个字段就会在重放时报错；加急结果另记一项，旧版本读不到也不受影响。
                lease['urgent'] = lease['receipt'].pop('urgent')
                lease['receipt']['payload_digest'] = digest
                if isinstance(receipt, HostDeliveryReceipt):
                    lease['receipt']['host_delivery'] = True
            else:
                lease['reexecutable'] = getattr(receipt, 'effect_outcome', '') == 'not_started'
        return receipt
