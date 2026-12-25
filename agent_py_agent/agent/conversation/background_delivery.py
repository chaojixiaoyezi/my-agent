# LLM: 普通与必要通知先筛原结构化工具回执候选，再共核canonical工具及工作attempt；无候选不触发来源认领，原回复/运输路径仍自行核权，已外发在canonical前冻结，不能扩大owner/actor或重执业务。
# 模块用途: 维护后台回复原投递及冻结重投；多线沿同一sender逐目标记回执，不以部分成功确认整条wake。
from __future__ import annotations

import inspect
import time
import weakref
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

from ..common.credential_artifact_paths import (
    is_blocked_credential_debug_path,
    path_contains_credential_echo,
    relative_artifact_path_parts,
    user_artifact_subpath_parts,
)
from ..scheduler.execution import scheduled_local_delivery
from .background_publication_gate import (
    WITHHELD_TEXT,
    PublicationGate,
    PublicationWrite,
    attached_publication_sink,
    is_withheld_publication,
)
from .background_receipt_contract import public_receipt_delivery_block
from .channels import (
    PROACTIVE_PUSH_CHANNELS,
    ChannelAttachment,
    DeliveryContext,
    DeliveryServiceProtocol,
    ReplyEnvelope,
    project_user_reply,
    supports_transcript_delivery,
)
from .learning_source import (
    LEARNING_SOURCE_KEY,
    background_projection,
    derive_source_projection,
    projection_from_wake_metadata,
)
from .models import BackgroundDeliveryCommit, WakeSignal
from .store import ConversationStore


# LLM: 身份来自宿主冻结请求，正文不得改变 thread/task/wake 或回合编号；接口不依赖调度器实现。
# 类用途: 声明后台回复落账和重投所需的最小请求字段。
class BackgroundDeliveryRequest(Protocol):
    thread_id: str
    task_id: str
    reason: str
    conversation_turn_id: str
    wake_signal: dict[str, Any] | None


# LLM: task_status 在原抑制位置查询最新事实；store 与执行层共用，不创建额外持久队列或状态源。
# 类用途: 显式绑定交付所需的 Agent、会话账、投递服务和只读任务状态能力。
@dataclass(frozen=True)
class BackgroundDeliveryDependencies:
    agent: object
    store: ConversationStore
    channels: DeliveryServiceProtocol
    task_status: Callable[[BackgroundDeliveryRequest], str]


# 路线归属读取部署声明，适配器暂不可用不会撤销已有的外发义务。
_ROUTE_LOCAL = "local"
ROUTE_EXTERNAL = "external"
_ROUTE_UNDECLARED = "undeclared"


# LLM: 冻结里可能记着上次没写进监控账的转告和加急结果。先补这些，再走原路径：原轮可能已按中断结清，原路径会把回复抑制掉，
#   但答应转告的人不能跟着没了。还写不进去就继续欠着，唤醒留到下次重投；已外发的正文不会再发。
# 函数用途: 后台回复落账和重投的唯一入口，返回本次提交的真实结果。
def record_background_response(
    delivery: BackgroundDeliveryDependencies,
    request: BackgroundDeliveryRequest,
    delivery_context: DeliveryContext,
    internal_content: str,
    *,
    public_receipt: dict[str, object] | None = None,
    delivery_artifacts: tuple[dict[str, object], ...] = (),
    operation_verification: dict[str, object] | None = None,
    assistant_commentaries: tuple[str, ...] = (),
    display_snapshot: dict[str, object] | None = None,
    deliver: bool,
    delivery_reason: str,
    route_supports_transcript: bool | None = None,
    frozen_retry: FrozenOwnerDelivery | None = None,
    local_transcript_only: bool = False,
    tool_call_count: int | None = None,
    goal_slice_facts: dict[str, object] | None = None,
) -> BackgroundDeliveryCommit:
    from ..scheduler.notice_reach import pay_frozen_debt

    paid = pay_frozen_debt(delivery.agent, frozen_retry, delivery.channels)
    if frozen_retry is not None and (frozen_retry.local_only or frozen_retry.monitor_owed and frozen_retry.monitor_owed["local"]):
        # 只留档的回复：原轮收口后查不到它的通知方式，重投不能变成对外发送。
        local_transcript_only = True
    commit = _record_background_response(delivery, request, delivery_context, internal_content, dict(
        public_receipt=public_receipt, delivery_artifacts=delivery_artifacts,
        operation_verification=operation_verification, assistant_commentaries=assistant_commentaries,
        display_snapshot=display_snapshot, deliver=deliver, delivery_reason=delivery_reason,
        route_supports_transcript=route_supports_transcript, frozen_retry=frozen_retry,
        local_transcript_only=local_transcript_only, tool_call_count=tool_call_count,
        goal_slice_facts=goal_slice_facts))
    return commit if paid else replace(commit, monitor_owed=True, outbox_frozen=True)


# LLM: canonical 记录与外部投递是两条独立事实：正文归属看路线归属（声明级），外发成功与否只看回执。
# 未送达但有外发义务的正文必须整封冻结在唤醒上重投，不能在无记录的情况下确认唤醒；
# frozen_retry 非空表示这是重投：整封 envelope（正文/附件/过程/metadata）都来自冻结载荷。
# 已外发的冻结回执只补canonical，不受新准入否决而再次外发；未外发事件仍须原generation与开始CAS。
# 函数用途: 委派仅内部留档，普通及多线通知沿原sender和外发门提交；多线失败只重投欠账目标。
def _record_background_response(
    delivery: BackgroundDeliveryDependencies,
    request: BackgroundDeliveryRequest,
    delivery_context: DeliveryContext,
    internal_content: str,
    options: dict[str, object],
) -> BackgroundDeliveryCommit:
    sink = attached_publication_sink(request)
    try:
        # 内部协议仍交给真实 DeliveryService 做主动消息抑制，但普通 transcript/report
        # 只能保存用户投影，否则下一轮 compact 和 owner-local 搜索会被机器协议污染。
        if (internal := _record_delegated_internal_response(
            delivery, request, delivery_context, internal_content, delivery_artifacts=options["delivery_artifacts"],
            assistant_commentaries=options["assistant_commentaries"], display_snapshot=options["display_snapshot"],
            frozen_retry=options["frozen_retry"], operation_verification=options["operation_verification"],
            tool_call_count=options["tool_call_count"],
        )) is not None:
            return internal
        from ..scheduler.alert_delivery import record_alert_delivery

        multi = record_alert_delivery(delivery, request, delivery_context, internal_content,
            record_one=_record_background_owner_response, options=options.copy())
        if multi is not None:
            return multi
        return _record_background_owner_response(delivery, request, delivery_context, internal_content, **options)
    finally:
        if sink is not None:
            sink.abandon_publication()
            # 排空中途失败的条目只在本运行私有队列里；保持挂接让同一请求重试续写，全部应用后才解除。
            if sink.publication_gate.settled:
                object.__delattr__(request, "_background_publication_sink")


@dataclass(frozen=True, slots=True)
class BudgetStopReceipt:
    """预算截止前已经外发的原信封，只能补账，不能再运输。"""
    frozen: FrozenOwnerDelivery


# LLM: 原owner信封提交保留冻结回执、代次、渠道与canonical的完整顺序；仅由上层排除未外发委派内部结果。
# 函数用途: 执行单路线通知或补账；观察器在运输回执后canonical前保存准确状态，本地写失败也可冻结整封。
def _record_background_owner_response(
    delivery: BackgroundDeliveryDependencies,
    request: BackgroundDeliveryRequest,
    delivery_context: DeliveryContext,
    internal_content: str,
    *,
    public_receipt: dict[str, object] | None = None,
    delivery_artifacts: tuple[dict[str, object], ...] = (),
    operation_verification: dict[str, object] | None = None,
    assistant_commentaries: tuple[str, ...] = (),
    display_snapshot: dict[str, object] | None = None,
    deliver: bool,
    delivery_reason: str,
    route_supports_transcript: bool | None = None,
    frozen_retry: FrozenOwnerDelivery | BudgetStopReceipt | None = None,
    local_transcript_only: bool = False,
    delivery_observer: Callable | None = None,
    delivery_target_key: str = "",
    delivery_event_key: str = "",
    tool_call_count: int | None = None,
    goal_slice_facts: dict[str, object] | None = None,
) -> BackgroundDeliveryCommit:
    budget_receipt = None
    if isinstance(frozen_retry, BudgetStopReceipt):
        budget_receipt = frozen_retry.frozen
        frozen_retry = budget_receipt
    local_transcript_only = local_transcript_only or scheduled_local_delivery(delivery.agent, request)
    (
        internal_content,
        public_receipt,
        delivery_artifacts,
        assistant_commentaries,
        display_snapshot,
        cred_verified,
        cred_diagnostics,
    ) = _prepare_credential_safe_background_inputs(
        delivery,
        request,
        internal_content,
        public_receipt=public_receipt,
        delivery_artifacts=delivery_artifacts,
        assistant_commentaries=assistant_commentaries,
        display_snapshot=display_snapshot,
        frozen_retry=frozen_retry,
        operation_verification=operation_verification,
        tool_call_count=tool_call_count,
    )
    gate = _delivery_publication_gate(request, cred_diagnostics)
    withheld = gate.decision == "withheld"
    if withheld:
        operation_verification = None
    if block := public_receipt_delivery_block(delivery.agent, request, public_receipt, internal_content,
                                              has_attachments=bool(_channel_attachments(delivery_artifacts)), frozen_retry=frozen_retry):
        return _uncommitted_delivery("", block)
    projection = project_user_reply(internal_content, finalized=True)
    if not (budget_receipt and budget_receipt.external_sent) and _background_reply_suppressed(
        delivery,
        request,
        delivery_reason=delivery_reason,
        deliver=deliver,
        projection_content=projection.content,
        has_attachments=bool(_channel_attachments(delivery_artifacts)),
        local_transcript_only=local_transcript_only,
    ):
        return _uncommitted_delivery(projection.content if deliver else "", "suppressed")
    # 信封只携带用户投影，避免投递层把内部控制正文当作普通回复。
    attachments = _channel_attachments(delivery_artifacts, owner_root=str(getattr(getattr(delivery.agent, 'home_paths', None), 'owner_home_dir', '') or ''))
    evidence_refs = () if withheld else _background_evidence_refs_for(delivery, request, frozen_retry)
    # 重投路径由 redeliver_cached_wake 把冻结载荷的 delivery_artifacts 当作 delivery_artifacts
    # 传进来，因此附件与过程回复必须继续从参数推导；重投只额外接管 metadata 与"是否已外发"。
    envelope = ReplyEnvelope(
        content=projection.content,
        attachments=attachments,
        evidence_refs=evidence_refs,
    )
    message_metadata = _background_owner_message_metadata(
        request,
        delivery_reason=delivery_reason,
        projection_status=projection.projection_status,
        delivery_artifacts=delivery_artifacts,
        evidence_refs=evidence_refs,
        operation_verification=operation_verification,
        frozen_retry=None if withheld else frozen_retry,
        public_receipt=public_receipt,
    )
    if frozen_retry is None:
        from .guidance_reply_obligations import pending

        message_metadata["user_reply_input_ids"] = list(pending(
            delivery.store.storage, request.thread_id, request.task_id))
    if display_snapshot is not None and frozen_retry is None:
        message_metadata["goal_continuation_allowed"] = display_snapshot.get("goal_continuation_allowed") is True
    if delivery_target_key:
        message_metadata["scheduler_delivery_target_key"] = delivery_target_key
    if delivery_event_key:
        message_metadata["scheduler_delivery_event_key"] = delivery_event_key
    if cred_diagnostics:
        message_metadata.update(cred_diagnostics)
    if withheld:
        message_metadata["publication_decision"] = "withheld"
    if cred_verified:
        message_metadata["credential_redaction_verified"] = True
    route = _local_only_route(_background_delivery_route(
        delivery.channels,
        delivery_context,
        route_supports_transcript=route_supports_transcript,
    ), local_transcript_only)
    origin_valid = _validated_background_origin(delivery.agent, request, delivery_context, frozen_retry)
    from ..scheduler.notice_reach import (
        finish_result_notice,
        monitor_debt,
        queue_people,
        result_ring_fields,
        result_run,
    )

    scheduled = result_run(delivery, request, message_metadata)
    people, owed = [item.name for item in attachments], None
    if scheduled is not None:
        # 转告先落账再发主通知：之后任何一处中断，都不会漏掉名单里的人；多个目标和重投只排一次。
        queued = queue_people(delivery.agent, scheduled, projection.content, attachments=people)
        envelope = replace(envelope, **result_ring_fields(delivery.agent, scheduled, delivery_context, local=local_transcript_only))
    freeze = _OwnerDeliveryFreeze(request=request, content=projection.content,
        delivery_artifacts=delivery_artifacts, assistant_commentaries=assistant_commentaries,
        evidence_refs=evidence_refs, message_metadata=message_metadata, delivery_status='',
        target=delivery_context.target, ownership=route.ownership,
        canonical_record=bool(route.canonical_record and origin_valid),
        persisted=False, credential_redaction_verified=cred_verified, local_only=local_transcript_only,
        goal_slice_facts=frozen_retry.goal_slice_facts if frozen_retry is not None else goal_slice_facts)
    persist_frozen = partial(_freeze_pending_owner_delivery, delivery.store)
    if frozen_retry is None and delivery_observer is None:
        # 先存答复再外发或留档：途中进程没了或外发账本正忙，下一次领取按同一正文和同一投递键补完，这一轮不用重做。
        # 任务这时可能已经结束，没有存下的答复会被当作过期唤醒丢掉（子任务汇总）。
        gate.write("frozen_retry", PublicationWrite(freeze, persist_frozen, withheld))
    receipt, delivery_status = _background_delivery_for_origin(
        delivery, delivery_context, envelope,
        origin_valid=origin_valid,
        external_options=_ExternalDeliveryOptions(frozen_retry=frozen_retry, local_transcript_only=local_transcript_only, request=request),
        message_metadata=message_metadata,
    )
    if scheduled is not None:
        # 在冻结之前记：这里中断后会用同一投递键重入，投递层交还同一份加急结果，不会再打一次。
        facts, recorded = finish_result_notice(delivery.agent, scheduled, delivery_context, receipt, channels=delivery.channels,
            only_route=not (local_transcript_only or delivery_target_key),
            known=frozen_retry.monitor_owed["rings"] if frozen_retry is not None and frozen_retry.monitor_owed else [])
        if not (queued and recorded):
            # 监控账这时写不进去：主通知照发，欠的事随回复冻结在唤醒上，由原有的冻结重投补写。
            owed = monitor_debt(scheduled, people, facts, local=local_transcript_only)
    from ..scheduler.watchdog import RUN_BUDGET_CODE

    if getattr(receipt, 'error_code', '') == RUN_BUDGET_CODE:
        return _uncommitted_delivery(projection.content, 'suppressed')
    # 投递服务执行最终脱敏，历史保存其回执正文；缺少正文的既有替身保留已净化投影。
    committed_content = str(getattr(receipt, "content", projection.content) or "")
    if delivery_status == "sent":
        from .origin_notice_sync import outbound_message_ids

        # 提供方编号必须在 canonical 或索引写入前随整封冻结，补账不能重发。
        message_metadata["channel_message_ids"] = list(outbound_message_ids(
            receipt, frozen_metadata=frozen_retry.message_metadata if frozen_retry is not None else None))
        message_metadata["receipt_id"] = str(getattr(receipt, "receipt_id", "") or "")
    freeze = replace(freeze, content=committed_content, delivery_status=delivery_status,
        # absent: 本地留档和发送前就被拒绝的回执没有编号。
        receipt_id=str(getattr(receipt, 'receipt_id', '') or ''),
        canonical_record=freeze.canonical_record or delivery_status == 'sent', monitor_owed=owed)
    if delivery_observer is not None:
        gate.write("frozen_retry", PublicationWrite(freeze, delivery_observer, withheld))
    if (delivery_status == 'sent' or freeze.canonical_record or owed) and delivery_observer is None:
        # 本地 origin 同样欠 canonical；在 commentary/final 的任何可能失败写入前冻结整封。
        gate.write("frozen_retry", PublicationWrite(freeze, persist_frozen, withheld))
    commit = gate.publish("final", PublicationWrite(None, lambda _: _commit_background_response(
        delivery,
        request,
        delivery_context,
        receipt=receipt,
        delivery_status=delivery_status,
        committed_content=committed_content,
        canonical_record=route.canonical_record and origin_valid,
        transcript_route=route.transcript_route,
        evidence_refs=evidence_refs,
        message_metadata=message_metadata,
        assistant_commentaries=assistant_commentaries,
        display_snapshot=display_snapshot,
    ), withheld))
    # 多线 observer 接管该目标的冻结写入，单路线仍在 canonical 回执后结算。
    frozen_now = delivery_observer is None and gate.publish("frozen_retry", PublicationWrite(
        replace(freeze, persisted=commit.persisted), persist_frozen, withheld,
    ))
    if background_owner_delivery_committed(request, target=delivery_context.target,
            ownership=route.ownership, canonical_record=route.canonical_record, commit=commit):
        from .guidance_reply_obligations import settle

        settle(delivery.store.storage, request.thread_id, request.task_id,
               message_metadata.get("user_reply_input_ids", ()))
    if owed and (frozen_now or delivery_observer is not None):
        # 多线目标的欠账由 record_alert_delivery 留着这个目标不结，单路线已经冻结；冻结不了就只能照原样结案。
        commit = replace(commit, monitor_owed=True)
    return replace(commit, outbox_frozen=frozen_now) if frozen_now else commit


# LLM: 仅固定委派内部留档，canonical scheduler与已external_sent重投返回原路径；不发送、换owner或冒充主sender，不创建第二队列。
# 函数用途: 保存执行线程自己的模型结果；终态回报与主会话通知由原SessionTask/guidance/wake负责。
def _record_delegated_internal_response(delivery, request, context, content, *,
        delivery_artifacts, assistant_commentaries, display_snapshot, frozen_retry,
        operation_verification=None, tool_call_count=None):
    if frozen_retry is not None and frozen_retry.external_sent:
        return None
    from .im_delegation_delivery import delegated_delivery_task

    delegated = delegated_delivery_task(delivery.agent, request.thread_id, task_id=request.task_id)
    if delegated is None:
        return None
    (
        content,
        _unused_receipt,
        delivery_artifacts,
        assistant_commentaries,
        display_snapshot,
        _cred_verified,
        cred_diagnostics,
    ) = _prepare_credential_safe_background_inputs(
        delivery,
        request,
        content,
        public_receipt=None,
        delivery_artifacts=delivery_artifacts,
        assistant_commentaries=assistant_commentaries,
        display_snapshot=display_snapshot,
        frozen_retry=frozen_retry,
        operation_verification=operation_verification,
        tool_call_count=tool_call_count,
    )
    internal_context = replace(context, channel="internal", target="", thread_id=request.thread_id)
    gate = _delivery_publication_gate(request, cred_diagnostics)
    return gate.publish("final", PublicationWrite(None, lambda _: _commit_background_response(delivery, request, internal_context,
        receipt=SimpleNamespace(content=content), delivery_status="local_only",
        committed_content=project_user_reply(content).content,
        canonical_record=True, transcript_route=True, evidence_refs=(),
        message_metadata={"session_task_id": delegated.task_id, "delivery_reason": "delegated_internal_result",
                          "delivery_artifacts": list(delivery_artifacts),
                          "credential_redaction_verified": _cred_verified, **cred_diagnostics},
        assistant_commentaries=assistant_commentaries, display_snapshot=display_snapshot),
        gate.decision == "withheld"))


# LLM: 已external_sent冻结事实只授权canonical收尾，未外发信封仍核当前代次且实际运输另走begin CAS；普通任务仅只读。
# 函数用途: 区分已发生外发的原回执收口与尚待发送的来源预检，不产生副作用或新重投身份。
def _validated_background_origin(agent, request, context, frozen_retry):
    from ..scheduler.execution import validate_delivery_origin

    if frozen_retry is not None and frozen_retry.external_sent:
        return validate_delivery_origin(agent, request, context, admitted_completion=True)
    return validate_delivery_origin(agent, request, context)


# LLM: 重投载荷必须是整封 owner envelope 的不可变快照：正文、附件（delivery_artifacts）、
# 过程回复、审计引用、canonical metadata、以及"外发是否已经成功"这一事实。
# 只存正文会让重投丢附件/丢过程/重复外发；只存状态会让重投无从重建消息。
# 类用途: 承载一条已冻结的 owner 交付载荷（v1/v2 载荷统一投影）。
@dataclass(frozen=True)
class FrozenOwnerDelivery:
    content: str
    delivery_artifacts: tuple[dict[str, object], ...] = ()
    assistant_commentaries: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    message_metadata: dict[str, object] = field(default_factory=dict)
    external_sent: bool = False
    receipt_id: str = ""
    ownership: str = ""
    credential_redaction_verified: bool = True
    # Goal 续跑片的宿主计数与结束原因（私有冻结数据，不进 canonical metadata）；旧载荷没有时为 None。
    goal_slice_facts: dict[str, object] | None = None
    # 回复发出时没写进监控账的转告和加急结果（私有冻结数据）；没有欠账时为 None。
    monitor_owed: dict[str, object] | None = None
    # 不通知人、只留档的回复。
    local_only: bool = False


# LLM: 冻结判定所需的全部事实；target 必须用已解析的投递目标，不能回读 request.route_target。
# 类用途: 承载“这条答复是否要整封冻结在唤醒上”的结构化输入。
@dataclass(frozen=True)
class _OwnerDeliveryFreeze:
    request: BackgroundDeliveryRequest
    content: str
    delivery_artifacts: tuple[dict[str, object], ...]
    assistant_commentaries: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    message_metadata: dict[str, object]
    delivery_status: str
    target: str
    ownership: str
    canonical_record: bool
    persisted: bool
    receipt_id: str = ""
    credential_redaction_verified: bool = True
    goal_slice_facts: dict[str, object] | None = None
    monitor_owed: dict[str, object] | None = None
    local_only: bool = False


# LLM: 外发义务未完成、应有 canonical 记录未提交，或容量报告要求保留时，冻结完整载荷。
# 纯附件也需保留；suppressed 和空载荷不冻结。store 写入结果才证明重投载荷已落盘。
# 函数用途: 从原request取得唯一wake编号并冻结未完成交付的整封载荷，返回实际保存结果。
def _freeze_pending_owner_delivery(
    store: ConversationStore,
    freeze: _OwnerDeliveryFreeze,
) -> bool:
    wake = freeze.request.wake_signal if isinstance(freeze.request.wake_signal, dict) else {}
    wake_signal_id = str(wake.get("wake_signal_id") or "").strip()
    if not wake_signal_id:
        return False
    if not (str(freeze.content or "").strip() or freeze.delivery_artifacts):
        return False
    status = str(freeze.delivery_status or "").strip().lower()
    if status == "suppressed" or status == "local_only" and not freeze.monitor_owed:
        return False
    obligation = _background_delivery_obligation(
        target=freeze.target,
        ownership=freeze.ownership,
    )
    external_pending = bool(obligation and status != "sent")
    canonical_pending = bool(freeze.canonical_record and not freeze.persisted)
    if not (
        external_pending
        or canonical_pending
        or freeze.monitor_owed
    ):
        return False
    # 冻结成功与否必须来自 store 的真实写入结果：唤醒不存在/已不是 pending 时
    # 载荷不会落盘，此时不能对外声称"已冻结、可重投"。
    cached = store.wakes.cache_delivery(
        wake_signal_id,
        {
            "schema_version": "wake-owner-delivery.v2",
            "reason": freeze.request.reason,
            "task_id": freeze.request.task_id,
            "content": freeze.content,
            "delivery_artifacts": [dict(item) for item in freeze.delivery_artifacts],
            "assistant_commentaries": list(freeze.assistant_commentaries),
            "evidence_refs": list(freeze.evidence_refs),
            "message_metadata": dict(freeze.message_metadata),
            "external_sent": bool(status == "sent"),
            "canonical_pending": canonical_pending,
            "receipt_id": freeze.receipt_id,
            "ownership": freeze.ownership,
            "last_delivery_status": status,
            "credential_redaction_verified": bool(freeze.credential_redaction_verified),
            "created_at": time.time(),
            **({"goal_slice_facts": dict(freeze.goal_slice_facts)} if freeze.goal_slice_facts is not None else {}),
            **({"monitor_owed": freeze.monitor_owed} if freeze.monitor_owed else {}),
            **({"local_only": True} if freeze.local_only else {}),
        },
    )
    return cached is not None


# LLM: 调用方先经 cached_owner_delivery 校验身份和版本；这里只投影已验证载荷，不自行推断外发成功。
# 函数用途: 把 v1 正文或 v2 完整信封转换成重投时使用的冻结对象。
def frozen_owner_delivery(payload: dict[str, object]) -> FrozenOwnerDelivery:
    artifacts = payload.get("delivery_artifacts")
    commentaries = payload.get("assistant_commentaries")
    refs = payload.get("evidence_refs")
    metadata = payload.get("message_metadata")
    meta_dict = dict(metadata) if isinstance(metadata, dict) else {}
    verified = payload.get("credential_redaction_verified") is True or meta_dict.get("credential_redaction_verified") is True
    goal_slice_facts = payload.get("goal_slice_facts")
    return FrozenOwnerDelivery(
        content=str(payload.get("content") or ""),
        delivery_artifacts=tuple(
            dict(item) for item in artifacts if isinstance(item, dict)
        )
        if isinstance(artifacts, list)
        else (),
        assistant_commentaries=tuple(
            str(item) for item in commentaries if str(item or "").strip()
        )
        if isinstance(commentaries, list)
        else (),
        evidence_refs=tuple(str(item) for item in refs if isinstance(item, str) and item.strip())
        if isinstance(refs, list)
        else (),
        message_metadata=meta_dict,
        external_sent=payload.get("external_sent") is True,
        receipt_id=str(payload.get("receipt_id") or ""),
        ownership=str(payload.get("ownership") or ""),
        credential_redaction_verified=verified,
        goal_slice_facts=dict(goal_slice_facts) if isinstance(goal_slice_facts, dict) else None,
        monitor_owed=payload.get("monitor_owed"),
        local_only=payload.get("local_only") is True,
    )


# LLM: canonical 行 metadata 只能在这里构造：重投时 frozen metadata 是权威，
# 只补齐本次重投的时间无关字段，避免重投把原始 task/refs/过程信息覆盖成重投时的值。
# 函数用途: 组装后台公开消息 metadata，与本片原生历史关联；重投保留原编号，不重复写入模型事实。
def _background_owner_message_metadata(
    request: BackgroundDeliveryRequest,
    *,
    delivery_reason: str,
    projection_status: str,
    delivery_artifacts: tuple[dict[str, object], ...],
    evidence_refs: tuple[str, ...],
    operation_verification: dict[str, object] | None,
    frozen_retry: FrozenOwnerDelivery | None,
    public_receipt: dict[str, object] | None = None,
) -> dict[str, object]:
    if frozen_retry is not None and frozen_retry.message_metadata:
        restored = {
            **frozen_retry.message_metadata,
            "background_delivery_retry_reason": delivery_reason,
        }
        restored.setdefault(LEARNING_SOURCE_KEY, background_projection())
        return restored
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    wake_metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    source = projection_from_wake_metadata(wake_metadata)
    if source is None:
        source = derive_source_projection(wake_metadata)
    if source is None:
        source = background_projection()
    from .background_context import background_task_scope_id

    metadata: dict[str, object] = {
        "conversation_request_id": request.conversation_turn_id,
        "reason": request.reason,
        "task_id": background_task_scope_id(request),
        "delivery_artifacts": [dict(item) for item in delivery_artifacts],
        "projection_status": projection_status,
        "background_delivery_reason": delivery_reason,
        "evidence_refs": list(evidence_refs),
        LEARNING_SOURCE_KEY: source,
    }
    workflow_run_id = wake_metadata.get("workflow_run_id")
    if isinstance(workflow_run_id, str) and workflow_run_id:
        metadata["workflow_run_id"] = workflow_run_id
    if operation_verification is not None:
        metadata["operation_verification"] = operation_verification
    if public_receipt is not None:
        metadata["public_receipt"] = dict(public_receipt)
    return metadata


# LLM: 本次外部投递的“既有事实”打包：重投载荷与空片本地转录标记互不排斥，
#   合并后 _background_external_delivery 参数回到 4 个以内，调用点也不容易漏传。
# 类用途: 承载原请求及冻结/本地投递事实，使新通知在运输前复核准确原任务，不从正文重建身份。
@dataclass(frozen=True)
class _ExternalDeliveryOptions:
    frozen_retry: FrozenOwnerDelivery | None = None
    local_transcript_only: bool = False
    request: BackgroundDeliveryRequest | None = None


# LLM: 原来源校验失败不能发网络请求，也不能把失败记为sent；成功只委托原投递出口，metadata记录同一事实。
# 函数用途: 将来源失效和原实际投递分成明确接缝，保留既有本地、冻结重投及外发顺序。
def _background_delivery_for_origin(
    delivery: BackgroundDeliveryDependencies, context: DeliveryContext, envelope: ReplyEnvelope, *,
    origin_valid: bool, external_options: _ExternalDeliveryOptions, message_metadata: dict[str, object],
) -> tuple[object, str]:
    if origin_valid:
        return _background_external_delivery(delivery, context, envelope, external_options)
    message_metadata["delivery_error_code"] = "SCHEDULER_ORIGIN_BINDING_CHANGED"
    return SimpleNamespace(content=envelope.content), "failed"


# LLM: 外部发送只有这一个出口：重投时若冻结载荷已证明外发成功，就绝不能再次外发
# （只补本地 canonical），否则会对真实用户重复发消息。事件实际运输先经原job CAS准入，普通任务零scheduler写。
# 函数用途: 沿原运输执行已准入投递，认证提醒最后复核当前代次；已外发仅补记录，不持锁跨运输。
def _background_external_delivery(
    delivery: BackgroundDeliveryDependencies,
    delivery_context: DeliveryContext,
    envelope: ReplyEnvelope,
    external_options: _ExternalDeliveryOptions,
) -> tuple[object, str]:
    frozen_retry = external_options.frozen_retry
    if frozen_retry is not None and frozen_retry.external_sent:
        return (
            SimpleNamespace(
                delivery_status="sent",
                channel=delivery_context.channel,
                target=delivery_context.target,
                content=envelope.content,
                evidence_refs=envelope.evidence_refs,
                receipt_id=frozen_retry.receipt_id,
                replayed=True,
            ),
            "sent",
        )
    if external_options.local_transcript_only:
        # 空片正文不主动推给用户，只作为本地转录保存；delivery_status 用 local_only
        # 表示"这条不欠外发"，唤醒确认与冻结判定都按本地转录处理。
        return (
            SimpleNamespace(
                delivery_status="local_only",
                channel=delivery_context.channel,
                target=delivery_context.target,
                content=envelope.content,
                evidence_refs=envelope.evidence_refs,
                receipt_id="",
            ),
            "local_only",
        )
    from .required_user_action import notice_is_current, required_notice
    request = external_options.request
    if request is not None and required_notice(delivery.agent, request) is not None and not notice_is_current(delivery.agent, request):
        return SimpleNamespace(content=''), 'suppressed'
    from ..scheduler.effect_scope import SchedulerEffectRejected, run_scheduler_delivery

    try:
        receipt = run_scheduler_delivery(
            delivery.agent, delivery_context, envelope,
            lambda: delivery.channels.deliver(delivery_context, envelope),
            allow_terminal=frozen_retry is not None,
        )
    except SchedulerEffectRejected as exc:
        return SimpleNamespace(content=envelope.content, error_code=exc.error_code), 'failed'
    return receipt, str(getattr(receipt, "delivery_status", "") or "sent")


# LLM: 投递前的三道抑制判定必须同源：未授权投递、任务已终态、没有可交付正文。它们都表示
# “这片回复不面向 owner”，因此不外发也不保存公开正文；原生执行历史独立保留，goal 终态交付是例外。
# 函数用途: 判断这片后台回复是否在调用投递服务之前就应被抑制。
def _background_reply_suppressed(
    delivery: BackgroundDeliveryDependencies,
    request: BackgroundDeliveryRequest,
    *,
    delivery_reason: str,
    deliver: bool,
    projection_content: str,
    has_attachments: bool,
    local_transcript_only: bool = False,
) -> bool:
    if not deliver and not local_transcript_only:
        return True
    terminal_status = delivery.task_status(request)
    from ..scheduler.execution import scheduled_target_failure
    scheduler_failure = terminal_status == 'abandoned' and scheduled_target_failure(delivery.agent, request) is not None
    goal_terminal_delivery = delivery_reason in {
        "thread_goal_blocked",
        "thread_goal_budget_limited",
        "thread_goal_usage_limited",
    }
    if (
        terminal_status in {"abandoned", "cancelled", "interrupted", "superseded"}
        and not goal_terminal_delivery and not scheduler_failure
    ):
        return True
    return not str(projection_content or "").strip() and not has_attachments


# LLM: canonical final保存正文、过程和冻结计时；仅typed completed生成成功计时，重放/repair不重启钟。
# 外发结果只作为 metadata 事实，不参与“要不要给 owner 留下这条回复”的判定。
# 函数用途: 幂等保存后台回复及长度限制原因，并返回结构化落账结果。
def _commit_background_response(
    delivery: BackgroundDeliveryDependencies,
    request: BackgroundDeliveryRequest,
    delivery_context: DeliveryContext,
    *,
    receipt: object,
    delivery_status: str,
    committed_content: str,
    canonical_record: bool,
    transcript_route: bool,
    evidence_refs: tuple[str, ...],
    message_metadata: dict[str, object],
    assistant_commentaries: tuple[str, ...] = (),
    display_snapshot: dict[str, object] | None = None,
    outbox_frozen: bool = False,
) -> BackgroundDeliveryCommit:
    status = str(delivery_status or "").strip().lower()
    has_body = bool(str(committed_content or "").strip()) or bool(
        message_metadata.get("delivery_artifacts")
    )
    if status == "suppressed" or (status != "sent" and (not canonical_record or not has_body)):
        # 内部协议被抑制；无可交付正文或无本地归属时只保留冻结重投事实。
        commit_kind = "suppressed" if status == "suppressed" else "outbox_pending" if outbox_frozen else "none"
        return BackgroundDeliveryCommit(
            content=committed_content,
            delivery_status=status,
            persisted=False,
            commit_kind=commit_kind,
            transcript_route=transcript_route,
            outbox_frozen=outbox_frozen,
        )
    if display_snapshot:
        message_metadata = {
            **message_metadata,
            "background_transcript_request_id": display_snapshot.get("request_id", ""),
        }
    from ..turn_end import normalize_turn_end_reason

    end_reason = normalize_turn_end_reason((display_snapshot or {}).get("turn_end_reason"))
    if display_snapshot:
        from .background_history import completed_display_snapshot

        display_snapshot = completed_display_snapshot(display_snapshot, end_reason)
    delivery_key = background_delivery_idempotency_key(request)
    transcript_key = f"owner_delivery:{delivery_key}" if delivery_key else ""
    _append_owner_commentaries(
        delivery.store,
        delivery_context,
        message_metadata=message_metadata,
        transcript_key=transcript_key,
        assistant_commentaries=assistant_commentaries,
    )
    channel_ids = message_metadata.get("channel_message_ids", []) if status == "sent" else []
    message_request = {
        "thread_id": delivery_context.thread_id,
        "role": "assistant",
        "content": committed_content,
        "channel": delivery_context.channel,
        "channel_message_id": channel_ids[0] if channel_ids else "",
        "metadata": {
            **message_metadata, "assistant_part_id": "final",
            **({"background_display_turn": display_snapshot} if display_snapshot else {}),
            **({"turn_end_reason": end_reason} if end_reason else {}),
        },
    }
    if transcript_key:
        message_entry = delivery.store.messages.append_once(message_request, dedupe_key=transcript_key)
    else:
        message_entry = delivery.store.messages.append(message_request)
    if status == "sent":
        from .origin_notice_sync import commit_outbound_notice

        commit_outbound_notice(delivery.agent, delivery.store, request, delivery_context, message_entry)
    return BackgroundDeliveryCommit(
        content=committed_content,
        delivery_status=status,
        persisted=True,
        message_id=str(getattr(message_entry, "message_id", "") or ""),
        commit_kind="external_delivery" if status == "sent" else "canonical_record",
        transcript_route=transcript_route,
        outbox_frozen=outbox_frozen,
    )


# LLM: 过程回复与 final 共享同一批 metadata 和同一份投递幂等键；重投时必须逐条去重，
# 不能因为重放而把 commentary 追加第二遍。
# 函数用途: 按 typed part 顺序幂等追加一片后台工作的过程回复。
def _append_owner_commentaries(
    store: ConversationStore,
    delivery_context: DeliveryContext,
    *,
    message_metadata: dict[str, object],
    transcript_key: str,
    assistant_commentaries: tuple[str, ...],
) -> None:
    for index, commentary in enumerate(assistant_commentaries, start=1):
        text = str(commentary or "").strip()
        if not text:
            continue
        commentary_request = {
            "thread_id": delivery_context.thread_id,
            "role": "assistant",
            "content": text,
            "channel": delivery_context.channel,
            "metadata": {
                **message_metadata,
                "assistant_part_id": f"commentary:{index}",
                "process": True,
            },
        }
        if transcript_key:
            store.messages.append_once(
                commentary_request,
                dedupe_key=f"{transcript_key}:commentary:{index}",
            )
        else:
            store.messages.append(commentary_request)


# LLM: 这里只保留宿主唤醒给出的结构化引用，不从模型正文、路径或 URL 猜交付权威；调用方区分普通证据与审计交付引用。
# 函数用途: 按原顺序去重后台请求的解释性证据引用，不写任何账本。
def background_evidence_refs(
    request: BackgroundDeliveryRequest,
) -> tuple[str, ...]:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    refs = wake.get("evidence_refs")
    if not isinstance(refs, list):
        return ()
    return tuple(
        dict.fromkeys(
            str(item).strip() for item in refs if isinstance(item, str) and str(item).strip()
        )
    )


# LLM: 重投沿持久 wake 或 scheduler run 身份去重，不能使用本次新建的会话回合编号；缺身份时不编造键。
# 函数用途: 为原投递和后续重投生成同一幂等键，供渠道及 canonical 消息共用。
def background_delivery_idempotency_key(request: BackgroundDeliveryRequest) -> str:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    wake_signal_id = str(wake.get("wake_signal_id") or "").strip()
    if wake_signal_id:
        return f"background-wake:{wake_signal_id}"
    metadata = wake.get("metadata") if isinstance(wake.get("metadata"), dict) else {}
    scheduler_run_id = str(metadata.get("scheduler_run_id") or "").strip()
    if scheduler_run_id:
        return f"scheduler-run:{scheduler_run_id}"
    return ""


# LLM: normal与required只对结构化回执候选复读原操作/信封/owner/目标及工作attempt；无候选不读取actor或调度来源，不免除后续正常投递的核权；通知轮不能替代工作身份，正文不作匹配。
# 函数用途: 筛选真实回到本次来源会话的工具回复；先排除没有工具回复的收口，假字典和其它目标仍不能阻止宿主通知。
def committed_source_replies(agent, request, context, deliveries, *, execution_identity=None):
    from ..local_storage.tool_operations import ToolOperationStateError
    from ..runtime_db.managed_operation_store import ManagedOperationStore
    from ..scheduler.execution import validate_delivery_origin
    from .host_actor import background_host_actor
    from .runtime import _scheduler_run_id, _session_message_run_id, _session_task_run_id

    identity = execution_identity or {}
    if not identity or not all(identity.get(key) for key in ('request_id', 'run_id', 'task_id', 'attempt_id')):
        return ()
    candidates = tuple(item for item in deliveries if isinstance(item, dict)
        and isinstance(item.get('reply_binding'), dict) and item['reply_binding'].get('operation_id')
        and item.get('schema_version') == 'message_tool_delivery.v1' and item.get('delivery_status') == 'sent'
        and item.get('source_owner_delivery') is True and item.get('channel') == context.channel
        and item.get('receipt_id') and (str(item.get('content') or '').strip() or item.get('attachments')))
    if not candidates:
        return ()
    actor = background_host_actor(agent, request.thread_id, request.task_id)
    if actor is None or not validate_delivery_origin(agent, request, context):
        return ()
    expected = {'owner_id': agent.home_paths.owner_id, 'owner_home': str(agent.home_paths.owner_home_dir),
        'request_id': _scheduler_run_id(request) or _session_task_run_id(request) or _session_message_run_id(request) or request.task_id,
        'run_id': identity['run_id'], 'attempt_id': identity['attempt_id'],
        'task_id': request.task_id, 'thread_id': request.thread_id,
        'source_thread_id': context.thread_id, 'entry_request_id': actor.entry_request_id,
        'conversation_id': actor.conversation_id, 'actor_id': actor.actor_id,
        'channel': context.channel, 'target': context.target}
    if identity['request_id'] != expected['request_id'] or identity['task_id'] != expected['task_id']:
        return ()
    verified = []
    for item in candidates:
        binding = item['reply_binding']
        if any(binding.get(key) != value for key, value in expected.items()):
            continue
        evidence = {**item, 'reply_binding': {key: value for key, value in binding.items() if key != 'operation_id'}}
        try:
            operation = ManagedOperationStore(agent.subagents.runtime_db).get_tool_operation(
                owner_id=expected['owner_id'], run_id=expected['run_id'], task_id=expected['task_id'],
                attempt_id=expected['attempt_id'], operation_id=binding['operation_id'], tool_name='send_message')
        except ToolOperationStateError:
            continue
        if (operation is None or operation.status != 'succeeded' or operation.unknown_reason
                or operation.result.get('ok') is not True or operation.result.get('handler_executed') is not True
                or operation.result.get('result_envelope', {}).get('delivery_evidence') != evidence):
            continue
        verified.append(item)
    return tuple(verified)


# LLM: 冻结载荷的读取必须 fail-closed：只接受本协议 schema、reason/task_id 与唤醒完全一致、
# 且"有正文或有附件"的载荷（纯附件回复同样合法）。v1 只有正文，v2 才有整封 envelope。
# 函数用途: 读取一条唤醒上已冻结的 owner 交付载荷，不匹配返回 None。
def cached_owner_delivery(signal: WakeSignal | dict[str, object]) -> dict[str, object] | None:
    if isinstance(signal, dict):
        raw_metadata, reason, task_id = signal.get("metadata"), signal.get("reason"), signal.get("root_task_id")
    else:
        raw_metadata, reason, task_id = getattr(signal, "metadata", None), signal.reason, signal.root_task_id
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    delivery = metadata.get("owner_delivery")
    if not isinstance(delivery, dict):
        return None
    if (
        str(delivery.get("schema_version") or "")
        not in {"wake-owner-delivery.v1", "wake-owner-delivery.v2"}
        or str(delivery.get("reason") or "") != str(reason or "")
        or str(delivery.get("task_id") or "") != str(task_id or "")
    ):
        return None
    has_body = bool(str(delivery.get("content") or "").strip())
    artifacts = delivery.get("delivery_artifacts")
    has_attachments = bool(
        [item for item in artifacts if isinstance(item, dict)] if isinstance(artifacts, list) else []
    )
    if not has_body and not has_attachments:
        return None
    return dict(delivery)


def has_recoverable_owner_delivery(signal: WakeSignal | None) -> bool:
    """给原 wake 异常/claim 收口消费的事实；不只依赖 external_sent，不从正文猜成功。"""
    cached = cached_owner_delivery(signal) if signal is not None else None
    return cached is not None and (cached.get('external_sent') is True or cached.get('canonical_pending') is True)


# LLM: 成功回执、来源交付标志和回执编号缺一不可，不按正文相似度去重。
# 函数用途: 核验一条工具投递事实是否满足当前后台请求。
def _delivery_satisfies_request(delivery: dict[str, object]) -> bool:
    return (
        str(delivery.get("delivery_status") or "").strip().lower() == "sent"
        and delivery.get("source_owner_delivery") is True
        and bool(str(delivery.get("receipt_id") or "").strip())
    )


# LLM: 原因标签只由结构化请求类型生成，供落账和展示使用，不在此修改生命周期。
# 函数用途: 标注已由消息工具完成的交付来源，方便追溯重复发送问题。
def message_tool_delivery_reason(request: BackgroundDeliveryRequest) -> str:
    if str(request.reason or "").strip().lower() == "scheduled_job_due":
        return "scheduled_message_tool_delivery"
    return "message_tool_delivery"


# LLM: 调用方只传共核后且满足原reason/refs的回执；沿原external_sent冻结出口补canonical，失败重入不再次外发。
# 函数用途: 把同槽工具正文、附件和原证据引用整封保存到原来源会话，返回实际提交事实并保留原回执metadata。
def mirror_message_tool_deliveries(delivery, request, context, deliveries, *, delivery_reason):
    from .origin_notice_sync import outbound_message_ids

    content = "\n\n".join(str(item.get('content') or '') for item in deliveries)
    artifacts = tuple(dict(ref) for item in deliveries for ref in item.get('attachments', ()) if isinstance(ref, dict))
    first = deliveries[0]
    refs = tuple(dict.fromkeys(str(ref) for item in deliveries for ref in item.get('evidence_refs', ()) if str(ref).strip()))
    metadata = _background_owner_message_metadata(request, delivery_reason=delivery_reason,
        projection_status='public', delivery_artifacts=artifacts,
        evidence_refs=refs, operation_verification=None, frozen_retry=None)
    metadata['message_tool_delivery'] = {'receipt_id': first['receipt_id'], 'delivery_status': 'sent',
        'deduplicated': first.get('deduplicated') is True}
    # 共核过的工具回复带上完整 spool 回执键与原路线绑定，供凭据证据链按确切键复核，不靠展示编号或正文。
    spool_refs = list(dict.fromkeys(str(item['delivery_ref']) for item in deliveries
                                    if isinstance(item.get('delivery_ref'), str) and item['delivery_ref']))
    if spool_refs:
        binding = first.get('reply_binding') if isinstance(first.get('reply_binding'), dict) else {}
        metadata['message_tool_delivery'].update(delivery_refs=spool_refs, reply_binding={
            key: str(binding.get(key) or '') for key in (
                'request_id', 'run_id', 'task_id', 'attempt_id', 'thread_id', 'source_thread_id',
                'conversation_id', 'actor_id', 'channel', 'target')})
    metadata['channel_message_ids'] = list(dict.fromkeys(identity for item in deliveries
        for identity in outbound_message_ids(SimpleNamespace(**item))))
    metadata['receipt_id'] = first['receipt_id']
    return record_background_response(delivery, request, context, content,
        delivery_artifacts=artifacts, deliver=True, delivery_reason=delivery_reason,
        frozen_retry=FrozenOwnerDelivery(content=content, external_sent=True,
            receipt_id=first['receipt_id'], message_metadata=metadata, evidence_refs=refs))


# LLM: 原产物只提供引用/hash/size；owner_root 由当前已验证宿主另行提供，不能从序列化JSON重建权限或内容。
# 函数用途: 投影已完成产物及当前宿主归属，冷重投仍须统一服务安全重读同版本字节，不读写文件。
def _channel_attachments(
    artifacts: tuple[dict[str, object], ...],
    *, owner_root: str = '',
) -> tuple[ChannelAttachment, ...]:
    attachments: list[ChannelAttachment] = []
    for item in artifacts:
        path = str(item.get("path") or "").strip()
        if not path or item.get("ok") is not True:
            continue
        try:
            size_bytes = max(0, int(item.get("size_bytes") or 0))
        except (TypeError, ValueError):
            size_bytes = 0
        attachments.append(
            ChannelAttachment(
                artifact_id=str(item.get("artifact_id") or ""),
                path=path,
                name=str(item.get("name") or Path(path).name),
                kind=str(item.get("kind") or "file"),
                sha256=str(item.get("sha256") or ""),
                size_bytes=size_bytes,
                owner_root=owner_root,
            )
        )
    return tuple(attachments)


# LLM: 声明与可用分离是本模块的硬边界：能力探测（supports_proactive）会被 adapter 生命周期影响，
# 归属判定必须读声明（declares_channel + declared_proactive）。改这里要同步检查
# delivery/registry.py::declares_channel 与 delivery/service.py 的同名投影。
# 函数用途: 判断一条后台路线的归属类别（本地/外部/未声明）。
def background_route_ownership(channels: object, channel: str) -> str:
    key = str(channel or "").strip().lower()
    if not key or channel_supports_transcript(channels, key):
        return _ROUTE_LOCAL
    if not _channel_declares_transport(channels, key):
        return _ROUTE_UNDECLARED
    return ROUTE_EXTERNAL if _channel_declares_proactive(channels, key) else _ROUTE_UNDECLARED


# LLM: 一条路线只有在"归属外部 + 有真实目标"时才欠用户一次外发。未声明通道、
# 无 target 的本地路线都不在此列，也不得被当成 IM 通道打开。
# 函数用途: 判断当前后台路线是否必须真正外发才算完成。
def _background_delivery_obligation(*, target: str, ownership: str) -> bool:
    return bool(str(target or "").strip() and ownership == ROUTE_EXTERNAL)


# LLM: 一条答复的落账归属：transcript 路线或未声明通道由 canonical 承担交付，
# 只有"声明外发 + 有目标"的路线才把 canonical 让给外发（靠冻结重投防丢失）。
# 类用途: 承载一次后台投递的路线事实。
@dataclass(frozen=True)
class _OwnerDeliveryRoute:
    transcript_route: bool
    ownership: str
    obligation: bool
    canonical_record: bool


# 重投沿用冻结载荷里的原证据引用。
# 函数用途: 解析一条后台投递应携带的证据引用。
def _background_evidence_refs_for(
    delivery: BackgroundDeliveryDependencies,
    request: BackgroundDeliveryRequest,
    frozen_retry: FrozenOwnerDelivery | None,
) -> tuple[str, ...]:
    if frozen_retry is not None and frozen_retry.evidence_refs:
        return frozen_retry.evidence_refs
    return background_evidence_refs(request)


# LLM: 空转片（Goal 无进展）的正文只进权威会话转录：不欠外部投递、不参与冻结重投、
#   也不能让它被当成普通外部回复。用结构化的路线改写表达这一事实，调用点不各自推算。
# 函数用途: 把一次后台投递的路线改写为“纯转录投影”或原样返回。
def _local_only_route(
    route: _OwnerDeliveryRoute,
    local_transcript_only: bool,
) -> _OwnerDeliveryRoute:
    if not local_transcript_only:
        return route
    return replace(
        route,
        transcript_route=True,
        canonical_record=True,
        obligation=False,
    )


# LLM: 路线事实只能由"投递边界声明 + 可信 context"推出；禁止在调用点各自推算，
# 否则 canonical 归属、冻结触发和唤醒确认会各算一套。
# 函数用途: 解析一次后台投递的路线事实。
def _background_delivery_route(
    channels: object,
    delivery_context: DeliveryContext,
    *,
    route_supports_transcript: bool | None = None,
) -> _OwnerDeliveryRoute:
    transcript_route = bool(
        supports_transcript_delivery(delivery_context.channel)
        if route_supports_transcript is None
        else route_supports_transcript
    )
    ownership = background_route_ownership(channels, delivery_context.channel)
    obligation = _background_delivery_obligation(
        target=delivery_context.target,
        ownership=ownership,
    )
    return _OwnerDeliveryRoute(
        transcript_route=transcript_route,
        ownership=ownership,
        obligation=obligation,
        canonical_record=bool(transcript_route or not obligation),
    )


# LLM: 没有可落账正文时的统一结果：正文只是给上层的投影，persisted 必须为 False。
# 函数用途: 构造一条未提交的投递结果（内部抑制/空正文/终态任务）。
def _uncommitted_delivery(content: str, delivery_status: str) -> BackgroundDeliveryCommit:
    return BackgroundDeliveryCommit(
        content=str(content or ""),
        delivery_status=delivery_status,
        persisted=False,
        commit_kind=delivery_status if delivery_status == "suppressed" else "none",
    )


# LLM: 唤醒确认是结构化事实判断，不再按事件类型默认放行：只有“外发成功”或“答复已经
# 落到自己的权威记录且这条路线本来就不欠外发”才算处理完成。既没送达也没记账的唤醒必须
# 留在队列里，由冻结重投路径补发正文，绝不重新调用模型。
# 函数用途: 判断一条后台唤醒是否已经真正完成了对 owner 的交付。
def background_owner_delivery_committed(
    request: BackgroundDeliveryRequest,
    *,
    target: str,
    ownership: str,
    commit: BackgroundDeliveryCommit,
    canonical_record: bool = False,
) -> bool:
    """Acknowledge owner-facing wakes only after their real delivery commit."""

    if commit.monitor_owed:
        return False
    status = str(commit.delivery_status or "").strip().lower()
    if status == "sent":
        # 外发成功但这条路线本来要靠 canonical 承担交付时，本地落账失败同样不能确认：
        # 否则"用户读过的那份记录"永远缺一条，而且没人会再补。
        return bool(commit.persisted) or not canonical_record
    if status == "local_only":
        # 空转片正文只做本地转录，不欠外部投递；转录落账成功即完成，失败留待重试。
        return bool(commit.persisted) or not canonical_record
    if status == "suppressed":
        # 投递层显式判定这是内部协议内容：交付义务归零，重投只会得到同样结论。
        return True
    if _background_delivery_obligation(target=target, ownership=ownership):
        # 欠 owner 一次真实外发：canonical 记录只是安全网，不能替代送达。
        # 这里必须能"欠着不确认"，即使 adapter 当前不可用。
        return False
    if commit.persisted:
        return True
    # 既没有外发义务，也没有留下任何权威记录：唤醒不能确认，否则答复会静默消失。
    return False


# LLM: 生产与测试投递服务应显式声明 transcript 能力；旧测试替身没有该
# 方法时只回退到同一份内置路由声明，绝不从模型正文或 adapter 失败推断。
# 函数用途: 读取当前投递边界对本地权威会话交付的结构化能力。
def channel_supports_transcript(channels: object, channel: str) -> bool:
    probe = getattr(channels, "supports_transcript", None)
    if callable(probe):
        return bool(probe(channel))
    return supports_transcript_delivery(channel)


# LLM: 归属用的"部署声明"探测：优先问投递服务的 declares_channel；测试替身没有该方法时
# 回退到内置的 proactive 推送通道声明表，仍然只读声明、不探测 adapter 是否在线。
# 函数用途: 判断投递边界是否声明过该外发通道。
def _channel_declares_transport(channels: object, channel: str) -> bool:
    probe = getattr(channels, "declares_channel", None)
    if callable(probe):
        return bool(probe(channel))
    return str(channel or "").strip().lower() in PROACTIVE_PUSH_CHANNELS


# LLM: 声明能力与可用性分离：declared_proactive 读注册表里的能力声明，adapter 当前是否
# 构建成功、健康与否都不改变它。
# 函数用途: 判断该通道被声明为支持 proactive 外发。
def _channel_declares_proactive(channels: object, channel: str) -> bool:
    probe = getattr(channels, "declared_proactive", None)
    if callable(probe):
        return bool(probe(channel))
    return str(channel or "").strip().lower() in PROACTIVE_PUSH_CHANNELS


def has_publication_provenance(request: object, *, frozen_retry: FrozenOwnerDelivery | None = None) -> bool:
    """执行接收器和最终投递共用凭据来源判据，冻结来源沿既有唤醒信封校验。"""
    wake = getattr(request, "wake_signal", None)
    metadata = wake.get("metadata") if isinstance(wake, dict) else getattr(wake, "metadata", None)
    if isinstance(metadata, dict) and (
        str(metadata.get("input_provider") or "").strip().lower() == "credential"
        or isinstance(metadata.get("credential_result"), dict)
        or bool(metadata.get("credential_ref"))
    ):
        return True

    cached = cached_owner_delivery(wake) if wake is not None else None
    cached_metadata = cached.get("message_metadata") if cached is not None else None
    retry_metadata = frozen_retry.message_metadata if frozen_retry is not None else None
    return any(
        isinstance(meta, dict) and (meta.get("credential_delivery_scoped") is True or is_withheld_publication(meta))
        for meta in (cached_metadata, retry_metadata)
    )


def _filter_background_credential_artifacts(
    artifacts: tuple[dict[str, object], ...],
    active_redactions: tuple[Any, ...],
    *,
    owner_root: str = "",
) -> tuple[tuple[dict[str, object], ...], list[dict[str, str]]]:
    safe_items: list[dict[str, object]] = []
    withheld: list[dict[str, str]] = []
    max_verify_bytes = 8 * 1024 * 1024
    for raw_item in artifacts:
        if not isinstance(raw_item, dict):
            continue
        raw_path = str(raw_item.get("path") or "")
        raw_rel = str(raw_item.get("relative_path") or "")
        name = str(raw_item.get("name") or (Path(raw_path).name if raw_path else "") or "")
        safe_art_id = str(raw_item.get("artifact_id") or "")
        for tr in active_redactions:
            safe_art_id = tr.public_text(safe_art_id)
        rel_parts = relative_artifact_path_parts(raw_path, base_root=owner_root) if raw_path else ()
        sub_parts = (
            user_artifact_subpath_parts(rel_parts)
            if (raw_path and owner_root)
            else ((Path(raw_path).name,) if raw_path else ())
        )
        if (
            is_blocked_credential_debug_path(name)
            or (raw_rel and is_blocked_credential_debug_path(raw_rel))
            or (sub_parts and is_blocked_credential_debug_path(sub_parts))
        ):
            withheld.append({"artifact_id": safe_art_id, "reason": "CREDENTIAL_DEBUG_OR_BINARY_ATTACHMENT_BLOCKED"})
            continue
        if (
            path_contains_credential_echo(name, active_redactions)
            or (raw_rel and path_contains_credential_echo(raw_rel, active_redactions))
            or (rel_parts and path_contains_credential_echo(rel_parts, active_redactions))
        ):
            withheld.append({"artifact_id": safe_art_id, "reason": "CREDENTIAL_ECHO_IN_ATTACHMENT"})
            continue
        echo_hit = False
        if raw_path:
            try:
                p = Path(raw_path)
                if p.is_file():
                    size = p.stat().st_size
                    if size > max_verify_bytes:
                        withheld.append({"artifact_id": safe_art_id, "reason": "CREDENTIAL_ATTACHMENT_SIZE_UNVERIFIABLE"})
                        continue
                    with p.open("rb") as fh:
                        data = fh.read(max_verify_bytes + 1)
                    if len(data) > max_verify_bytes:
                        withheld.append({"artifact_id": safe_art_id, "reason": "CREDENTIAL_ATTACHMENT_SIZE_UNVERIFIABLE"})
                        continue
                    if b"\x00" in data:
                        withheld.append({"artifact_id": safe_art_id, "reason": "CREDENTIAL_BINARY_ATTACHMENT_BLOCKED"})
                        continue
                    text = data.decode("utf-8", errors="strict")
                    if any(tr.contains_credential_echo(text) for tr in active_redactions):
                        echo_hit = True
            except (OSError, UnicodeDecodeError):
                withheld.append({"artifact_id": safe_art_id, "reason": "CREDENTIAL_ATTACHMENT_UNVERIFIABLE"})
                continue
        if echo_hit:
            withheld.append({"artifact_id": safe_art_id, "reason": "CREDENTIAL_ECHO_IN_ATTACHMENT"})
            continue
        cleaned: Any = dict(raw_item)
        for tr in active_redactions:
            cleaned["name"] = tr.public_text(str(cleaned.get("name") or name))
        safe_items.append(cleaned)
    return tuple(safe_items), withheld


def _unverified_credential_delivery_withheld() -> tuple[
    str,
    dict[str, object] | None,
    tuple[dict[str, object], ...],
    tuple[str, ...],
    dict[str, object] | None,
    bool,
    dict[str, object],
]:
    return (
        WITHHELD_TEXT,
        None,
        (),
        (),
        None,
        True,
        {
            "credential_delivery_withheld": {
                "reason_code": "UNVERIFIED_CREDENTIAL_FROZEN_DELIVERY",
                "action": "withheld",
            }
        },
    )


def _zero_tool_turn_exempt(
    tool_call_count: int | None,
    operation_verification: dict[str, object] | None,
    display_snapshot: dict[str, object] | None,
    delivery_artifacts: tuple[dict[str, object], ...],
) -> bool:
    # 空的回合脱敏对象不证明零工具：只认本片权威归档计数为 0，且无附件、零副作用、完整显示无工具事件。
    if type(tool_call_count) is not int or tool_call_count != 0 or delivery_artifacts:
        return False
    if not isinstance(operation_verification, dict) or operation_verification.get("schema") != "operation_verification.public.v1":
        return False
    try:
        op_count = int(operation_verification.get("operation_count") or 0)
    except (TypeError, ValueError):
        return False
    if op_count != 0 or not isinstance(display_snapshot, dict) or display_snapshot.get("complete") is not True:
        return False
    events = display_snapshot.get("events")
    if not isinstance(events, list):
        return False
    return not any(isinstance(ev, dict) and "tool" in str(ev.get("kind") or "") for ev in events)


def _delivery_publication_gate(request: BackgroundDeliveryRequest, diagnostics: dict) -> PublicationGate:
    sink = attached_publication_sink(request)
    run_id = str(request.conversation_turn_id or "")
    # 冷重投没有执行接收器，只使用本次核对过的冻结投递事实。
    gate = sink.publication_gate if sink is not None else PublicationGate(run_id)
    gate.resolve("withheld" if "credential_delivery_withheld" in diagnostics else "verified")
    return gate


def _prepare_credential_safe_background_inputs(
    delivery: BackgroundDeliveryDependencies,
    request: BackgroundDeliveryRequest,
    internal_content: str,
    *,
    public_receipt: dict[str, object] | None,
    delivery_artifacts: tuple[dict[str, object], ...],
    assistant_commentaries: tuple[str, ...],
    display_snapshot: dict[str, object] | None,
    frozen_retry: FrozenOwnerDelivery | None,
    operation_verification: dict[str, object] | None = None,
    tool_call_count: int | None = None,
) -> tuple[
    str,
    dict[str, object] | None,
    tuple[dict[str, object], ...],
    tuple[str, ...],
    dict[str, object] | None,
    bool,
    dict[str, object],
]:
    from ..tooling.host_output_redaction import (
        TurnCredentialRedaction,
        active_turn_redactions_for_scope,
    )

    home = getattr(delivery.agent, "home_paths", None)
    owner_dir = str(getattr(home, "owner_home_dir", "") or "")
    conv_root = getattr(getattr(delivery.store, "storage", None), "root", None)
    has_cred_provenance = has_publication_provenance(request, frozen_retry=frozen_retry)
    scope: dict[str, Any] = {"owner_key": owner_dir, "conversation_root": conv_root,
                             "thread_id": str(request.thread_id or "")}
    if has_cred_provenance:
        # 凭据来源只认本次执行的精确回合：有回合号时不用多回合共用的 task_id，也不借同线程其他回合的绑定。
        wanted_turn = str(request.conversation_turn_id or "").strip() or str(request.task_id or "").strip()
        if "exact_only" in inspect.signature(active_turn_redactions_for_scope).parameters:
            scope["exact_only"] = True
        found = [item for item in active_turn_redactions_for_scope(turn_keys=(wanted_turn,), **scope)
                 if item.turn_key == wanted_turn]
    else:
        found = list(active_turn_redactions_for_scope(
            turn_keys=(str(request.conversation_turn_id or ""), str(request.task_id or "")), **scope))
    bound_tr = getattr(request, "_turn_credential_redaction", None)
    if isinstance(bound_tr, TurnCredentialRedaction) and bound_tr.active and bound_tr not in found:
        found.append(bound_tr)
    active = tuple(found)

    sink = attached_publication_sink(request)
    frozen_verified = frozen_retry is not None and frozen_retry.credential_redaction_verified
    frozen_withheld = frozen_retry is not None and is_withheld_publication(
        frozen_retry.message_metadata, verified=frozen_verified,
    )
    zero_tool = frozen_retry is None and not (sink is not None and sink.saw_tool_display) and _zero_tool_turn_exempt(
        tool_call_count, operation_verification, display_snapshot, delivery_artifacts,
    )
    withheld = (
        frozen_withheld
        or ((sink is not None or not frozen_verified) and any(tr.withheld for tr in active))
        or (has_cred_provenance and (sink is not None or not frozen_verified) and not active and not zero_tool)
    )
    if sink is not None:
        # 缓冲的正文必须先经过本次决策选中的脱敏映射，再进入第一个可见端口。
        projections = () if withheld else tuple(tr.redaction for tr in active)
        withheld = withheld or any(not tr.active or tr.withheld for tr in active)
        sink.resolve_publication("withheld" if withheld else "verified", redactions=projections if not withheld else ())
        withheld = sink.publication_gate.decision == "withheld"
        # 执行收尾交接的只有结构化终态，发布后的快照从原 sink 重新读取。
        ended = (display_snapshot or {}).get("turn_end_reason")
        continuation = (display_snapshot or {}).get("goal_continuation_allowed")
        display_snapshot = sink.display_history_snapshot()
        if ended is not None:
            display_snapshot["turn_end_reason"] = ended
        if continuation is not None:
            display_snapshot["goal_continuation_allowed"] = continuation
        if not withheld and not assistant_commentaries and frozen_retry is None:
            assistant_commentaries = sink.assistant_commentary_messages()
    if withheld:
        content, receipt, artifacts, commentaries, _, verified, diagnostics = _unverified_credential_delivery_withheld()
        return content, receipt, artifacts, commentaries, display_snapshot if sink is not None else None, verified, diagnostics
    if frozen_verified or not active:
        return internal_content, public_receipt, delivery_artifacts, assistant_commentaries, display_snapshot, True, {}

    safe_content = str(internal_content or "")
    safe_commentaries = tuple(str(c or "") for c in assistant_commentaries)
    safe_receipt: Any = dict(public_receipt) if isinstance(public_receipt, dict) else public_receipt
    safe_snapshot: Any = dict(display_snapshot) if isinstance(display_snapshot, dict) else display_snapshot
    for tr in active:
        safe_content = tr.public_text(safe_content)
        safe_commentaries = tuple(tr.public_text(c) for c in safe_commentaries)
        if safe_receipt is not None:
            safe_receipt = tr.redact_value(safe_receipt)
        if safe_snapshot is not None:
            safe_snapshot = tr.redact_value(safe_snapshot)

    safe_artifacts, withheld = _filter_background_credential_artifacts(
        delivery_artifacts, active, owner_root=owner_dir
    )
    diagnostics: dict[str, object] = {"credential_delivery_scoped": True}
    if withheld:
        diagnostics["withheld_credential_attachments"] = withheld
    return (
        safe_content,
        safe_receipt if isinstance(safe_receipt, dict) else None,
        safe_artifacts,
        safe_commentaries,
        safe_snapshot if isinstance(safe_snapshot, dict) else None,
        True,
        diagnostics,
    )


def _bound_agent_ref(agent: object) -> Callable[[], object | None]:
    try:
        return weakref.ref(agent)
    except TypeError:
        return lambda _agent=agent: _agent


# 监控需处理提醒（scheduler/monitor_attention 记账）走原投递服务主动发往来源路由，delivery.mode=local|none 也发。
_ACTIVE_DELIVERY_CHANNELS: ContextVar[tuple[Callable[[], object | None], object] | None] = ContextVar(
    "background_active_delivery_channels",
    default=None,
)


@contextmanager
def bound_delivery_channels(agent: object | None, channels: object | None = None):
    binding = None if agent is None or channels is None else (_bound_agent_ref(agent), channels)
    token = _ACTIVE_DELIVERY_CHANNELS.set(binding)
    try:
        yield
    finally:
        _ACTIVE_DELIVERY_CHANNELS.reset(token)


def resolve_delivery_channels(agent: object, channels: object | None = None) -> object | None:
    if channels is not None:
        return channels
    bound = _ACTIVE_DELIVERY_CHANNELS.get()
    if bound is not None and agent is not None:
        agent_ref, bound_channels = bound
        if agent_ref() is agent and bound_channels is not None:
            return bound_channels
    return getattr(agent, "delivery_service", None)


# 函数用途: 在原投递服务上发送待发提醒（事务外，不持锁）；返回 {notice_id: 投递状态}。
def attention_route(agent, job, *, decision):
    from ..runtime_errors import DataCorruptionError

    try:
        return _attention_route(agent, job, decision)
    except (DataCorruptionError, KeyError, ValueError):
        return None


def _attention_route(agent, job, decision):
    import json

    from ..scheduler.thread_fallback import attention_delivery_thread, load_attention_thread
    from .background_routing import BackgroundRouteDependencies, resolve_background_route
    from .execution_threads import EXECUTION_ORIGIN_KEY, execution_origin_thread

    load_source = partial(load_attention_thread, agent.conversation_store)
    home = getattr(agent, 'home_paths', None)
    thread = attention_delivery_thread(agent.scheduler_repository, agent.conversation_store, job, prefer_notification=decision)
    if thread is None:
        return None
    if ((thread.owner_id and thread.owner_id != home.owner_id)
            or (thread.owner_home and thread.owner_home != str(home.owner_home_dir))):
        return None
    # 已验证的兜底快照只含授权绑定，重载同一线程会把竞争绑定重新带进路由。
    channel, target = resolve_background_route(BackgroundRouteDependencies(
        load_thread=lambda key: thread if key == thread.thread_id else load_source(key),
        owner_paths=lambda: [str(getattr(home, key, '') or '') for key in ('owner_home', 'owner_home_dir', 'root')],
        owner_identity=lambda: (str(getattr(home, 'owner_provider', '') or '').strip(),
                                str(getattr(home, 'owner_id', '') or '').strip())), thread.thread_id)
    explicit_route = bool(job.get('notification_binding')) or thread.thread_id != job['thread_id']
    if not explicit_route and getattr(home, 'owner_kind', '') == 'user' and (
            decision or channel in PROACTIVE_PUSH_CHANNELS):
        # 个人空间的会话可能还有其他成员，提醒只给本人。
        from ..user_space.owner_resolver import owner_identity_from_owner_id
        owner = owner_identity_from_owner_id(home.owner_id)
        if owner.provider != 'local':
            channel, target = owner.provider, owner.owner_id
    if channel in PROACTIVE_PUSH_CHANNELS and target:
        if getattr(home, 'owner_kind', '') == 'main' and thread.owner_id:
            from ..user_space.admin_channel_identity import find_admin_channel_identity
            if find_admin_channel_identity(home.root, channel, target) is None:
                return None
        destination = ('channel', channel, target)
        if decision and (explicit_route or getattr(home, 'owner_kind', '') == 'main'):
            origin = (thread.metadata.get(EXECUTION_ORIGIN_KEY) or {}).get('binding')
            binding = next((r for r in reversed(thread.channel_bindings) if r.channel == channel), None)
            if origin:
                destination = ('binding', channel, origin['actor_id'], origin['conversation_id'])
            elif binding:
                destination = ('binding', channel, binding.channel_user_id, binding.channel_conversation_id)
            else:
                destination = ('thread', thread.thread_id)
    else:
        destination = ('thread', execution_origin_thread(load_source, thread).thread_id)
    return thread, channel, target, json.dumps(destination, ensure_ascii=True)


def _primary_attention_route(agent, job):
    from ..runtime_errors import DataCorruptionError

    try:
        return _verified_primary_route(agent, job)
    except (DataCorruptionError, KeyError, ValueError):
        return None


def _verified_primary_route(agent, job):
    if (job.get('owner') or {}).get('id') == agent.home_paths.owner_id:
        return _verified_owner_primary_route(agent)
    return None


def _verified_owner_primary_route(agent):
    """只认本机默认对话或可核实的本人私聊。群没有个人兜底，不能按最近活跃的人选收件人。"""
    import json

    from ..scheduler.delivery_policy import available_delivery_targets, verified_target_thread
    from ..user_space.owner_resolver import owner_identity_from_owner_id

    home = agent.home_paths
    owner = owner_identity_from_owner_id(home.owner_id)
    if owner.provider == 'local' and owner.owner_kind == 'main':
        thread = _local_primary_thread(agent)
        if thread is not None:
            return thread, 'internal', thread.thread_id, json.dumps(('thread', thread.thread_id))
    if owner.owner_kind == 'user' and owner.provider in PROACTIVE_PUSH_CHANNELS:
        rows = [row for row in available_delivery_targets(agent)
                if row['channel'] == owner.provider and row['account_id'] == owner.owner_id]
        if len(rows) == 1:
            thread = verified_target_thread(agent, rows[0], rows[0]['thread_id'])
            return thread, owner.provider, owner.owner_id, json.dumps(('channel', owner.provider, owner.owner_id))
    return None


def _local_primary_thread(agent):
    from ..scheduler.delivery_policy import verified_target_thread
    from .channels import LOCAL_AGENT_USER_ID, LOCAL_CHAT_CHANNEL

    thread, error = agent.conversation_store.threads.resolve_report(channel=LOCAL_CHAT_CHANNEL,
        channel_user_id=LOCAL_AGENT_USER_ID, channel_conversation_id='default')
    if error or thread is None:
        return None
    row = {'channel': LOCAL_CHAT_CHANNEL, 'account_id': LOCAL_AGENT_USER_ID, 'chat_id': 'default'}
    return verified_target_thread(agent, row, thread.thread_id)


def deliver_pickup_pressure(agent, key):
    """网关级提醒只进本机管理员已核实的默认会话，不接收任何监控数据、通知目标或外部地址。"""
    from .channels import LOCAL_PRIVATE_CHANNELS

    home = agent.home_paths
    if (home.owner_provider, home.owner_kind, home.owner_id) != ('local', 'main', 'local/main'):
        return False
    thread = _local_primary_thread(agent)
    if thread is None or not all(row.channel in LOCAL_PRIVATE_CHANNELS for row in thread.channel_bindings):
        return False
    context = DeliveryContext(channel='internal', target=thread.thread_id, thread_id=thread.thread_id,
                              mode='proactive', idempotency_key=key)
    text = '多位用户的监控在同一时段出现调度延迟。系统会继续调度，不会逐轮补跑。无需逐个修改监控。'
    metadata = {'background_delivery_reason': 'gateway_pickup_delay'}
    return deliver_thread_attention(agent.conversation_store, agent.delivery_service, thread, context, text,
                                    metadata, exact_local=True) == 'sent'


def deliver_owner_wake_unverified(agent, source):
    # 不走任何监控订阅或接管地址。同一原件沿已有会话/通道回执使用同一个投递键。
    route = _verified_owner_primary_route(agent)
    if route is None:
        return 'no_owner_route'
    thread, channel, target, _ = route
    key = 'scheduler-owner-wake:' + _route_digest((agent.home_paths.owner_id, str(source)))
    context = DeliveryContext(channel=channel, target=target, thread_id=thread.thread_id,
                              mode='proactive', idempotency_key=key, hold_recipient_rejection=True)
    text = '本空间有一条唤醒记录未核实，暂不能确定属于哪一轮。系统不会据此暂停或重跑任何一轮，会继续核对。'
    return deliver_thread_attention(agent.conversation_store, resolve_delivery_channels(agent), thread, context, text,
                                    {'background_delivery_reason': 'scheduler_owner_wake_unverified'}, exact_local=True)


def _delivery_failure_routes(agent, job):
    """绑定失效原因只给本人。没有默认会话时仍可使用本人原来的本机会话。"""
    route = _primary_attention_route(agent, job)
    if route is None and agent.home_paths.owner_provider in PROACTIVE_PUSH_CHANNELS:
        from ..scheduler.origin_recovery import creator_notice_route

        return {'owner': creator_notice_route(agent, job)}
    if route is None and agent.home_paths.owner_kind == 'main':
        from ..scheduler.thread_fallback import load_attention_thread
        source = load_attention_thread(agent.conversation_store, job.get('source_thread_id') or job['thread_id'])
        if (source and source.owner_id == agent.home_paths.owner_id
                and source.owner_home == str(agent.home_paths.owner_home_dir)):
            for binding in source.channel_bindings:
                if not supports_transcript_delivery(binding.channel):
                    continue
                current, error = agent.conversation_store.threads.resolve_report(channel=binding.channel,
                    channel_user_id=binding.channel_user_id, channel_conversation_id=binding.channel_conversation_id)
                if not error and current and current.thread_id == source.thread_id:
                    return {'owner': (source, 'internal', source.thread_id)}
    return {'owner': route[:3] if route else None}


def attention_routes(agent, job, *, decision):
    """按实际收件人去重。仅提醒可回到本人的主会话，业务结果不走此入口。"""
    import json

    from ..runtime_errors import DataCorruptionError
    from ..scheduler.delivery_policy import (
        ScheduleDeliveryTargetUnauthorized,
        available_delivery_targets,
        normalize_delivery,
        verified_notice_target,
        verified_target_thread,
    )
    from ..scheduler.repository import _thaw_store_payload
    from ..scheduler.thread_fallback import load_attention_thread
    from .channels import binding_delivery_target

    delivery = job.get('delivery') or {}
    if not delivery.get('targets'):
        route = attention_route(agent, job, decision=decision) or _primary_attention_route(agent, job)
        return {route[3]: route[:3]} if route else {'missing:' + job['job_id']: None}

    policy = normalize_delivery(_thaw_store_payload(delivery))
    specs = list(policy['targets'])
    if policy.get('include_origin'):
        specs.append({'target_kind': 'origin'})
    # 来源暂时不可读须沿原重试路径延期；确认来源缺失仍可向其他已认证目标投递。
    original = attention_route(agent, {**job, 'delivery': {}, 'notification_binding': None}, decision=False)
    available = {}
    if any(spec['target_kind'] == 'channel_binding' for spec in specs):
        try:
            available = {row['binding_id']: row for row in available_delivery_targets(agent)}
        except ScheduleDeliveryTargetUnauthorized:
            # 认证目录不可用时，各显式绑定各自记欠账；独立的来源会话仍可投递。
            pass
    routes = {}
    for spec in specs:
        kind = spec['target_kind']
        try:
            if kind == 'origin':
                if original is None:
                    raise KeyError('监控来源会话不可用')
                thread, channel, target, key = original
            else:
                if kind == 'local':
                    thread = load_attention_thread(agent.conversation_store, job['thread_id'])
                    if (thread is None or thread.owner_id != agent.home_paths.owner_id
                            or thread.owner_home != str(agent.home_paths.owner_home_dir)):
                        raise KeyError('本地会话归属已变化')
                    channel, target = 'internal', thread.thread_id
                else:
                    row = verified_notice_target(available, spec)
                    thread = verified_target_thread(agent, row, row['thread_id'])
                    channel = 'internal' if row['local'] else row['channel']
                    target = thread.thread_id if row['local'] else binding_delivery_target(
                        channel, row['account_id'], row['chat_id'], group=agent.home_paths.owner_kind == 'group')
                destination = ('thread', thread.thread_id) if channel == 'internal' else ('channel', channel, target)
                key = json.dumps(destination, ensure_ascii=True)
            routes.setdefault(key, (thread, channel, target))
        except (DataCorruptionError, KeyError, ValueError):
            routes['missing:' + job['job_id'] + ':' + spec.get('binding_id', kind)] = None
    if any(dest is None for dest in routes.values()):
        primary = _primary_attention_route(agent, job)
        if primary:
            routes = {key: dest for key, dest in routes.items() if dest}
            routes.setdefault(primary[3], primary[:3])
    return routes


def _route_digest(value):
    import hashlib
    import json

    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _binding_probe(agent, job):
    """便宜的变更提示，不作路由证明。未改绑定的定期扫描不解析会话或遍历目录。"""
    from ..scheduler.repository import _thaw_store_payload
    from .store_index import _file_fingerprint

    storage = agent.conversation_store.storage
    admin = None
    if agent.home_paths.owner_kind == 'main':
        from ..user_space.admin_channel_identity import admin_channel_identities_path
        admin = _file_fingerprint(admin_channel_identities_path(agent.home_paths.root))
    return _route_digest((_file_fingerprint(storage.bindings_path), admin,
                          _thaw_store_payload(job.get('notification_binding')),
                          _thaw_store_payload(job.get('delivery'))))


def _destination_stamp(agent, job, destination, *, event):
    """只接受同一 owner 下已按该类通知的既有规则重新核过的有效绑定。"""
    from ..scheduler.monitor_attention import STALL_DECISIONS

    thread, channel, target = destination
    home = agent.home_paths
    if (thread.owner_id != home.owner_id or thread.owner_home != str(home.owner_home_dir)
            or (job.get('owner') or {}).get('id') != home.owner_id):
        return ''
    notification = (job.get('notification_binding') or {}) if event in STALL_DECISIONS else {}
    matching = next(((row.channel_user_id, row.channel_conversation_id)
                     for row in reversed(thread.channel_bindings) if row.channel == channel
                     and target in (row.channel_user_id, row.channel_conversation_id)), None)
    bound_at = None
    if home.owner_kind == 'main' and channel in PROACTIVE_PUSH_CHANNELS:
        from ..user_space.admin_channel_identity import find_admin_channel_identity
        identity = find_admin_channel_identity(home.root, channel, target)
        if identity is None:
            return ''
        bound_at = identity.bound_at
    return _route_digest((thread.thread_id, channel, target, matching, bound_at, notification.get('version')))


def _rejection(agent, job, destination, event, rejected_ns):
    from ..scheduler.monitor_attention import RecipientRejection

    return RecipientRejection(_destination_stamp(agent, job, destination, event=event),
                              _binding_probe(agent, job), rejected_ns)


def _current_notice_routes(agent, job, event):
    from ..scheduler.monitor_attention import STALL_DECISIONS
    from ..scheduler.thread_fallback import creator_pause_route

    if event == 'creator_pause':
        return {'creator': creator_pause_route(agent.scheduler_repository, agent.conversation_store, job)}
    if event == 'delivery_failed':
        return _delivery_failure_routes(agent, job)
    return attention_routes(agent, job, decision=event in STALL_DECISIONS)


def held_notice_releases(agent, job, notices, activity):
    """按通知和地址解冻。旧请求、重连、无关的绑定目录写入都不是送达条件改变的证明。"""
    from ..scheduler.monitor_attention import OwnerActivity

    releases = {}
    probe = None
    routes = {}
    for item in notices:
        rows = item.get('route_receipts') or {'': item}
        for key, row in rows.items():
            failure = row.get('rejection')
            if row.get('status') != 'held' or not failure:
                continue
            if (isinstance(activity, OwnerActivity) and activity.owner_id == job['owner']['id']
                    and activity.occurred_ns > failure['rejected_ns']):
                releases.setdefault(item['notice_id'], set()).add(key)
                continue
            probe = probe or _binding_probe(agent, job)
            if probe == failure['binding_probe']:
                continue
            event = item['event']
            if event not in routes:
                try:
                    routes[event] = _current_notice_routes(agent, job, event)
                except (OSError, KeyError, ValueError):
                    # 目录暂时失读不等于绑定变了，其他提醒继续处理。
                    routes[event] = {}
            current = routes[event]
            if not current or not all(current.values()):
                continue
            effective = {r: _destination_stamp(agent, job, dest, event=event) for r, dest in current.items()}
            if not all(effective.values()) or not failure['destination']:
                continue
            changed = (effective.get(key) != failure['destination'] if key
                       else set(effective.values()) != {failure['destination']})
            if changed:
                releases.setdefault(item['notice_id'], set()).add(key)
            elif key and any(r not in rows for r in current):
                # 新增独立目标只唤醒整条提醒，不触碰仍被拒绝的旧地址。
                releases.setdefault(item['notice_id'], set()).update(set(current) - set(rows))
    return releases


# rings 收集要加急的失败提醒各自的结果 {run_id: 事实}，由调用方在记完提醒结果之后写回那一轮。
def send_attention_notices(agent, job, *, now=None, selection=None, expected_route=None, expected_thread_id='', channels=None,
                           rings=None):
    import hashlib

    from ..scheduler.monitor_attention import (
        notice_display_text,
        pending_attention_notices,
        route_notice_pending,
        route_notice_retry_at,
    )

    if job.get('status') == 'deleted':
        return {}
    clock = time.time() if now is None else now
    pending = pending_attention_notices(job, now=clock) if selection is None else [
        item for item in selection if item.get('status') != 'held']
    service = resolve_delivery_channels(agent, channels)
    if not pending or service is None:
        return {}
    rings = {} if rings is None else rings
    results = {}
    creator_notices = [item for item in pending if item.get('event') == 'creator_pause']
    if creator_notices:
        from ..scheduler.thread_fallback import creator_pause_route
        destination = creator_pause_route(agent.scheduler_repository, agent.conversation_store, job)
        for item in creator_notices:
            if expected_thread_id and destination and destination[0].thread_id != expected_thread_id:
                continue
            key = item['notice_id']
            routed = {**item, 'dispatch_key': f"monitor-attention:{job['job_id']}:{key}"}
            results[key] = (_deliver_attention(agent, service, job, routed, destination, decision=True, exact_local=True)
                            if destination else 'no_route')
        pending = [item for item in pending if item.get('event') != 'creator_pause']
        if not pending:
            return results
    ordinary = (attention_routes(agent, job, decision=selection is not None)
                if any(n['event'] != 'delivery_failed' for n in pending) else {})
    failures = (_delivery_failure_routes(agent, job) if any(n['event'] == 'delivery_failed' for n in pending) else {})
    if expected_route is not None:
        ordinary = {expected_route: ordinary.get(expected_route)}
    destinations = [dest for dest in (*ordinary.values(), *failures.values()) if dest]
    if expected_thread_id and destinations and not any(dest[0].thread_id == expected_thread_id for dest in destinations):
        return results
    for item in pending:
        owner_only = item['event'] == 'delivery_failed'
        explicit = not owner_only and bool((job.get('delivery') or {}).get('targets'))
        routes = failures if owner_only else ordinary
        text = notice_display_text(item)
        base_key = item.get('dispatch_key') or f"monitor-attention:{job['job_id']}:{item['notice_id']}"
        statuses = {}
        for key, dest in routes.items():
            if not route_notice_pending(item, key) or (
                    explicit and expected_route is None and route_notice_retry_at(item, key) > clock):
                statuses[key] = None
                continue
            if dest is None:
                statuses[key] = 'no_route'
                continue
            dispatch_key = base_key
            if explicit:
                dispatch_key += ':' + hashlib.sha256(key.encode()).hexdigest()
            row = (item.get('route_receipts') or {}).get(key, item)
            routed = {**item, 'text': text, 'dispatch_key': dispatch_key, 'delivery_epoch': row.get('delivery_epoch')}
            statuses[key] = _deliver_attention(agent, service, job, routed, dest,
                decision=expected_route is not None, exact_local=explicit and dest[1] == 'internal', rings=rings)
        if explicit and expected_route is None and routes and all(
                (item.get('route_receipts', {}).get(k) or {}).get('status') == 'sent' for k in routes):
            # 消失的地址回落到了本次已成功的目的地，直接核销旧欠账。
            results[item['notice_id']] = 'sent'
        elif any(status is not None for status in statuses.values()):
            results[item['notice_id']] = statuses if explicit and expected_route is None else next(iter(statuses.values()))
    return results


def _deliver_attention(agent, service, job, item, destination, *, decision, exact_local, rings=None):
    from ..scheduler.notice_reach import failure_ring_fields

    thread, channel, target = destination
    dispatch_key = item['dispatch_key']
    if item.get('delivery_epoch'):
        dispatch_key += ':' + item['delivery_epoch']
    context = DeliveryContext(channel=channel, target=target, thread_id=thread.thread_id, task_id=str(job['job_id']),
                              mode='proactive', idempotency_key=dispatch_key, hold_recipient_rejection=True)
    metadata = {'background_delivery_reason': 'monitor_attention',
                'monitor_attention_notice': {'job_id': str(job['job_id']), 'notice_id': item['notice_id'],
                                             'event': str(item.get('event') or '')}}
    ring = failure_ring_fields(agent, job, item, context)
    facts = []
    status = deliver_thread_attention(agent.conversation_store, service, thread, context, item['text'], metadata,
                                      decision=decision, exact_local=exact_local, ring=ring, facts=facts)
    if facts:
        rings.setdefault(item['run_id'], []).extend(facts)
    if status == 'recipient_rejected':
        return _rejection(agent, job, destination, item['event'], time.time_ns())
    return status


def deliver_thread_attention(store, service, thread, context, text, metadata, *, decision=True, exact_local=False,
                             ring=None, facts=None):
    """监控和宿主提醒共用：主动通道认发送回执，本地通道只认原会话幂等写入。ring 是信封要带的加急，结果放进 facts。"""
    channel = context.channel
    try:
        receipt = service.deliver(context, ReplyEnvelope(content=text, **(ring or {})))
        if ring:
            from ..scheduler.notice_reach import ring_facts

            facts.extend(ring_facts(receipt))
        status = str(getattr(receipt, 'delivery_status', '') or 'failed')
    except (OSError, RuntimeError, ValueError) as exc:
        return f'failed:{type(exc).__name__}'
    if (status == 'failed' and channel in PROACTIVE_PUSH_CHANNELS
            and getattr(receipt, 'error_code', '') == 'CHANNEL_RECIPIENT_REJECTED'
            and getattr(receipt, 'effect_outcome', '') == 'not_started'):
        return 'recipient_rejected'
    if status == 'not_applicable' and decision and channel in PROACTIVE_PUSH_CHANNELS:
        return 'no_route'
    if supports_transcript_delivery(channel) and (
            status == 'not_applicable' or status == 'sent' and not _channel_declares_proactive(service, channel)):
        return _append_attention_to_transcript(store, thread, context, text, metadata, exact_local=exact_local)
    return status


# 只写来源会话（执行线程按来源引用回到原会话）；重试共用外发幂等键。
def _append_attention_to_transcript(store, thread, context, text, metadata, *, exact_local=False) -> str:
    from ..runtime_errors import DataCorruptionError
    from ..scheduler.thread_fallback import load_attention_thread
    from .execution_threads import execution_origin_thread

    try:
        origin = thread if exact_local else execution_origin_thread(partial(load_attention_thread, store), thread)
    except DataCorruptionError:
        return 'no_route'
    # 带后台投递原因，开着的 TUI 才会经通知页实时显示（与其他后台终稿同口径）。
    request = {'thread_id': origin.thread_id, 'role': 'assistant', 'content': text, 'channel': context.channel or 'internal',
               'channel_message_id': '', 'metadata': {'assistant_part_id': 'final', **metadata}}
    try:
        store.messages.append_once(request, dedupe_key=context.idempotency_key)
    except (OSError, RuntimeError, ValueError) as exc:
        return f'failed:{type(exc).__name__}'
    return 'sent'


# 函数用途: 事务外发送某监控的待发提醒并写回结果；任何失败只记日志，提醒仍留在 attention 供 /status 展示与下次重试。
def flush_attention(agent, job_id: str, *, now=None, escalation=None, expected_thread_id='', channels=None) -> bool:
    import logging

    from ..scheduler.monitor_attention import RecipientRejection, record_notice_results
    from ..scheduler.repository import SchedulerNotFoundError

    repository = getattr(agent, 'scheduler_repository', None)
    if repository is None or not job_id:
        return True
    try:
        job = repository.get_job(job_id, include_deleted=True)
        if job.get('status') == 'deleted':
            return True
        clock = time.time() if now is None else now
        options = {} if now is None else {'now': now}
        if escalation is not None:
            frozen = escalation
            selected, members, route = frozen['notice'], frozen['members'], frozen['route']
            # 发送前重新核对整组来源。绑定被接管或线程被删除时，不能拿旧组的正文投到新路由。
            snapshot = repository._store_snapshot(readonly=True, include_clock=False)
            versions = {key: (snapshot['jobs'].get(key) or {}).get('version') for key in members}
            member_routes, destinations = {}, {}
            status = 'deferred'
            try:
                for key in members:
                    member = snapshot['jobs'].get(key) or {}
                    resolved = attention_routes(agent, member, decision=True) if member and member.get('status') != 'deleted' else {}
                    if (member.get('delivery') or {}).get('targets'):
                        member_routes[key] = tuple(resolved)
                    if not resolved.get(route):
                        status = 'no_route'
                    else:
                        destinations[key] = resolved[route]
                if status != 'no_route':
                    results = send_attention_notices(agent, job, selection=[selected], expected_route=route, channels=channels)
                    status = results.get(selected['notice_id'], 'deferred')
            except OSError:
                status = 'deferred'
            if isinstance(status, RecipientRejection):
                # 同一收件人的多个监控可来自不同会话，变更判断必须使用各自的原绑定。
                status = {key: _rejection(agent, snapshot['jobs'][key], dest, selected['event'], status.rejected_ns)
                          for key, dest in destinations.items()}
            repository.record_owner_notice_results(frozen, status, clock, expected_versions=versions, member_routes=member_routes)
            return True
        rings = {}
        results = send_attention_notices(agent, job, expected_thread_id=expected_thread_id, channels=channels, rings=rings, **options)
        if results:
            if ((job.get('delivery') or {}).get('targets') or all(status == 'no_route' for status in results.values())
                    or any(isinstance(status, RecipientRejection) for status in results.values())):
                options['expected_version'] = job['version']
            repository.update_job_attention(job_id, lambda current: record_notice_results(current, results, now=clock), **options)
        for run_id, facts in rings.items():
            from ..scheduler.notice_reach import record_rings

            record_rings(agent, run_id, job_id, 'failure', facts, now=clock)
    except SchedulerNotFoundError:
        return True
    except Exception as exc:  # noqa: BLE001 - 提醒是附加能力，失败不能影响原轮次收口
        logging.getLogger(__name__).warning('MONITOR_ATTENTION_NOTICE_DEFERRED job=%s error_type=%s', job_id, type(exc).__name__)
        return False
    return True
