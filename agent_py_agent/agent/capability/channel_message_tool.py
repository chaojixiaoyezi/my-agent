# LLM: 当前 owner 的原生消息发送工具。目标身份只取可信 owner 结构，不接受模型提供任意用户 ID；
#   附件必须命中 owner artifact registry、状态 ready、hash 未漂移且真实路径仍在 owner 根内。
#   真发送统一复用 DeliveryService，成功回执附真实回复来源但不授机器权限；同步归档、后台收口和测试。
# 模块用途: 让已连接飞书的 Agent 能把文字和已有产物直接发回自己的用户，而不是只会在服务器写文件。
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..artifacts.registry import (
    ArtifactRegistration,
    ArtifactRegistryRecord,
    ExistingFileSource,
    register_existing_file,
)
from ..common.credential_artifact_paths import (
    is_blocked_credential_debug_path,
    path_contains_credential_echo,
    relative_artifact_path_parts,
    user_artifact_subpath_parts,
)
from ..common.nofollow_fs import ManagedFileReadLimitExceeded, NoFollowPathError, open_user_binary
from ..contracts.owner_access import is_permission_admin
from ..conversation.channels import (
    URGENT_KINDS,
    UrgentOutcome,
    project_message_paths_for_channel,
    project_user_reply,
    requested_urgent_kinds,
    urgent_outcome_text,
)
from ..conversation.host_actor import requesting_actor
from ..conversation.origin_notice_sync import note_sent_message
from ..delivery import (
    ChannelAttachment,
    ChannelCapabilities,
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
)
from ..delivery.urgent import urgent_identity
from ..tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolModelHints,
    ToolModelSpec,
    ToolOperationReconciliation,
    ToolOperationReconciliationContext,
    ToolRuntimePolicy,
    TrustedParameterBinding,
)

if TYPE_CHECKING:
    from ..core import SimpleAgent

# 发送消息最多允许携带的附件个数，防止单次消息体过大。
_MAX_ATTACHMENT_COUNT = 10
# 单条消息最多携带的证据引用条数，控制工具结果篇幅。
_MAX_EVIDENCE_REF_COUNT = 64


# 两个发消息工具对 urgent 的同一段说明。精简目录会去掉参数说明，所以写进工具描述。
URGENT_PARAMETER_HELP = (
    "app 应用内加急，sms 短信加急，phone 电话加急，可多选。"
    "只在用户明确要求加急、或任务写明要加急时传；短信和电话会真的打扰人，并用掉公司的加急额度。"
)


# 函数用途: 返回 urgent 参数的模型说明，两个发消息工具共用。
def urgent_parameter_schema() -> dict[str, object]:
    return {"type": "array", "items": {"type": "string", "enum": list(URGENT_KINDS)}, "maxItems": len(URGENT_KINDS),
            "description": "可选加急：app 应用内、sms 短信、phone 电话。"}


# 飞书拒绝加急时，需要人去处理的几种原因对应的错误码；其它原因已经写在结果的那句话里。
_URGENT_ERROR_CODES = {
    230024: "URGENT_QUOTA_EXHAUSTED",
    230027: "FEISHU_APP_PERMISSION_REQUIRED",
    99991672: "FEISHU_APP_PERMISSION_REQUIRED",
}


# LLM: 加急结果不改变消息本身的成败；用掉额度、缺权限等原因附上登记过的错误码和下一步，模型照着告诉用户，不重发。
# 函数用途: 把每种加急的结果写进工具结果：给人看的一句话，以及需要用户或管理员做的事。
def urgent_report(kinds: tuple[str, ...], outcomes: tuple[UrgentOutcome, ...]) -> tuple[dict[str, str], list[str]]:
    from ..contracts.error_taxonomy import error_contract

    known = {outcome.kind: outcome for outcome in outcomes}
    # 回执里没有某一种的结果时如实说不知道，不能让人以为打过或没打过。
    rows = [known.get(kind, UrgentOutcome(kind, "unknown")) for kind in kinds]
    codes = dict.fromkeys(_URGENT_ERROR_CODES[row.provider_code] for row in rows if row.provider_code in _URGENT_ERROR_CODES)
    return {row.kind: urgent_outcome_text(row) for row in rows}, [
        f"{error_contract(code).recovery_hint}（{code}）" for code in codes]


# LLM: send_message 是通道无关的模型入口，目标固定为当前 owner；不要新增 feishu_send 等重叠工具。
# 函数用途: 返回发送文字或 owner 已登记附件的工具说明书。
def build_send_message_model_spec() -> ToolModelSpec:
    return ToolModelSpec(
        name="send_message",
        description=(
            "把文字或已经生成的文件原生发送到当前用户连接的聊天通道。"
            "本机管理员可用 notify_channel 发送到自己已绑定的 IM 身份，不需通过另一个会话转述。"
            "用户说‘发我/传给我/作为附件发送’时，在文件生成后调用；不需要用户提供飞书 ID。"
            "attachments 优先使用 Recent Artifact Refs 里的完整 path 或 artifact_id；不要猜测文件位置。"
            "飞书也支持本任务 output/ 下已写完文件的准确路径，例如 output/report.bin。"
            "urgent 给当前用户本人加急（群里只提醒提出请求的人）：" + URGENT_PARAMETER_HELP
        ),
        input_schema={
            "type": "object",
            "properties": {
                "notify_channel": {"type": "string", "description": "可选目标渠道，如 feishu；只允许当前用户或管理员已绑定的身份。"},
                "message": {"type": "string", "description": "随附件发送的简短说明；只发附件时可留空。"},
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": _MAX_ATTACHMENT_COUNT,
                    "description": "已登记产物的完整 path 或 artifact_id；已核当前任务内唯一文件名也可，歧义时须用完整路径。",
                },
                "evidence_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": _MAX_EVIDENCE_REF_COUNT,
                    "description": "正文实际依据的结构化证据引用；不从正文猜测。",
                },
                "urgent": urgent_parameter_schema(),
            },
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="messaging",
            use_cases=(
                "用户要求把刚生成的文件作为附件发回当前会话",
                "用户追问把上一个文件发我时复用 Recent Artifact Refs",
                "需要主动给当前 owner 发送一条短消息",
                "用户要求用应用内、短信或电话加急提醒他本人",
            ),
            avoid_when=(
                "当前轮正常回复文字时直接最终回复，不额外发送",
                "文件尚未生成或登记时先完成产物",
                "不能给其他用户或任意群发送消息；通知别人用 notify_people",
                "用户没有要求加急时不传 urgent",
            ),
            keywords=("发我", "发送", "飞书", "附件", "传给我", "把文件给我", "叫我", "提醒我", "加急", "短信提醒我", "打电话提醒我",
                      "send", "message", "attachment", "urgent"),
            examples=(
                '{"tool":"send_message","message":"文件写好了。","attachments":["<Recent Artifact Refs path>"]}',
                '{"tool":"send_message","attachments":["<已登记产物的完整 path>"]}',
                '{"tool":"send_message","message":"数据库连不上了，请马上看一下。","urgent":["app","phone"]}',
            ),
            default_deferred=True, deferred_summary="通过已连接的消息通道给当前用户发消息（含附件），可加急",
        ),
    )


# LLM: 工具实例只负责发送业务；执行前占位、终态保存和重放统一由 Tool Gateway 操作账本负责。
# 类用途: 校验当前用户和产物后，通过飞书等已连接通道发送消息及附件。
class SendMessageTool(BaseTool):
    # LLM: 每个 owner agent 各持有自己的 adapter hub；跨 owner 隔离由 owner registry 和操作账本共同保证。
    #   发送是实际外部动作，且发送前的委派来源核验要读本轮 TaskLink，所以和其它工作工具一样先晋升任务；
    #   否则首个工具就是 send_message 的 IM 回合会因 TaskLink 未建而报结果未知。
    # 函数用途: 创建当前 agent 的原生消息发送工具。
    def __init__(self, agent: SimpleAgent):
        self.agent = agent
        self.model_spec = build_send_message_model_spec()
        self.runtime_policy = ToolRuntimePolicy(
            effect_resolver=EffectResolverPolicy("mutating"),
            promotes_task=True,
            idempotency_policy=IdempotencyPolicy("business"),
            resource_scopes=ResourceScopePolicy(
                mode="declared",
                static_scopes=("current_owner_channel",),
            ),
            input_policy=ToolInputPolicy(
                internal_parameters=("__run_scope", "__tool_call_id", "__artifact_registry_root", "__artifact_task_root", "__artifact_gateway_root"),
                trusted_parameter_bindings=((
                    "evidence_refs",
                    TrustedParameterBinding(
                        source_refs=("run_scope.delivery_evidence_refs",),
                        authority="host_authoritative",
                    ),
                ),),
            ),
        )
        self._delivery: DeliveryService = agent.delivery_service

    # LLM: Model visibility and execution preflight must use the same owner identity and
    # registry capability facts; an unbound local transcript must not advertise proactive send.
    # 函数用途: 在每轮工具快照前判断当前 owner 是否真有可用外部消息目标，避免模型空烧发送调用。
    def availability(self) -> ToolAvailability:
        from .channel_message_target import resolve_message_target

        provider, target, owner_root, target_error = resolve_message_target(self.agent)
        if target_error == 'DELIVERY_TARGET_MISSING':
            from ..contracts.error_taxonomy import error_contract

            return ToolAvailability.unavailable(error_contract(target_error).recovery_hint, error_code=target_error)
        capabilities = self._delivery.registry.capabilities_for(provider)
        if not capabilities.proactive or not target or owner_root is None:
            return ToolAvailability.unavailable(
                "current owner has no proactive channel binding",
                error_code="CHANNEL_ADAPTER_UNAVAILABLE",
            )
        return ToolAvailability.ready()

    # LLM: 同一 owner 请求里的同一外发内容是一个业务动作；call_id 不得进入键，否则超时后换调用 ID 可绕过去重。
    # 函数用途: 用可信 request/run scope、固定 owner 目标和结构化正文/附件引用生成稳定发送键。
    def business_idempotency_key(self, params: dict[str, Any]) -> str:
        scope = params.get("__run_scope") if isinstance(params.get("__run_scope"), dict) else {}
        request_scope = str(
            scope.get("request_id") or scope.get("run_id") or ""
        ).strip()
        provider, target, _owner_root = _owner_delivery_identity(self.agent, str(params.get("notify_channel") or ""))
        if not request_scope or not provider or not target:
            return ""
        attachment_refs = params.get("attachments")
        refs = []
        if isinstance(attachment_refs, list):
            refs = list(
                dict.fromkeys(
                    str(item).strip()
                    for item in attachment_refs
                    if isinstance(item, str) and str(item).strip()
                )
            )
        evidence_refs = _string_refs(params.get("evidence_refs"))
        scope = params.get("__run_scope") if isinstance(params.get("__run_scope"), dict) else {}
        refs, evidence_refs = _canonical_scoped_delivery_refs(
            scope,
            refs,
            evidence_refs,
        )
        msg_text = str(params.get("message") or "").strip()
        for tr in active_credential_redactions(self.agent, scope):
            msg_text = tr.public_text(msg_text)
        payload = {
            "provider": provider,
            "target": target,
            "request_scope": request_scope,
            "message": msg_text,
            "attachments": refs,
            "evidence_refs": evidence_refs,
        }
        payload.update(self._urgent_fields(params))
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return f"send_message:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"

    # LLM: 未知发送只有在当前 provider 明确声明原生幂等且账本保留稳定业务键时才可重放；
    # 其他通道继续 unknown fail-closed，不能因“可能发过”而盲目发送第二次。
    # 函数用途: 把通道注册表的 provider 幂等事实转换为统一操作账本的安全重试结论。
    def reconcile_operation(
        self,
        params: dict[str, Any],
        context: ToolOperationReconciliationContext,
    ) -> ToolOperationReconciliation:
        provider, target, _owner_root = _owner_delivery_identity(self.agent, str(params.get("notify_channel") or ""))
        capabilities = self._delivery.registry.capabilities_for(provider)
        if (
            not provider
            or not target
            or not str(context.idempotency_key or "").strip()
            or not capabilities.provider_idempotency
        ):
            return ToolOperationReconciliation(
                reason="provider_idempotency_unavailable"
            )
        from ..adapter.delivery import GatewayReplyDeliveryStore
        from ..delivery.registry import provider_replay_allowed

        facts = context.prior_result.get('component_receipts')
        if not facts and _owner_root is not None and capabilities.component_receipts:
            store = GatewayReplyDeliveryStore(_owner_root / 'data' / 'channel-delivery')
            stable_id = 'host-delivery:' + context.idempotency_key
            terminal = store.terminal_receipt(stable_id)
            record = next((row for row in store.pending() if row.stable_id == stable_id), None)
            frozen = terminal if terminal is not None else ({'channel': record.channel, 'target': record.user_id,
                **record.dispatch} if record is not None else {})
            if frozen and (frozen.get('channel'), frozen.get('target')) != (provider, target):
                return ToolOperationReconciliation(reason='provider_target_binding_changed')
            facts = frozen.get('component_receipts')
        if capabilities.provider_idempotency_window_seconds > 0 or capabilities.component_receipts:
            if not isinstance(facts, (tuple, list)) or not facts:
                return ToolOperationReconciliation(reason='provider_first_dispatch_unavailable')
            if not all(isinstance(row, dict) and (row.get('phase') == 'send_confirmed' or
                    row.get('first_dispatch_at') is None and row.get('phase') in {'accepted', 'upload_confirmed'} or
                    provider_replay_allowed(capabilities, row)) for row in facts):
                return ToolOperationReconciliation(reason='provider_replay_window_expired_or_unknown')
        return ToolOperationReconciliation(
            outcome="safe_to_retry",
            source_ref=f"channel_capability:{provider}:provider_idempotency.v1",
        )

    # LLM: 外部副作用前核原委派当前runner/attempt及origin禁止抢话，再沿owner target、registry、真实路径/hash；其它真实获准业务目标不扩权。
    # 函数用途: 执行一次发给当前用户的文字/附件发送，并返回不含服务器路径的回执。
    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        message = str(params.get("message") or "").strip()
        attachment_refs = _attachment_refs(params.get("attachments"))
        if isinstance(attachment_refs, ToolHandlerOutcome):
            return attachment_refs
        evidence_refs = _evidence_refs(params.get("evidence_refs"))
        if isinstance(evidence_refs, ToolHandlerOutcome):
            return evidence_refs
        scope = params.get("__run_scope") if isinstance(params.get("__run_scope"), dict) else {}
        attachment_refs, evidence_refs = _canonical_scoped_delivery_refs(
            scope,
            attachment_refs,
            evidence_refs,
        )
        scope_error = _scoped_delivery_evidence_error(scope, evidence_refs)
        if scope_error is not None:
            return scope_error
        if not message and not attachment_refs:
            return _error("message 和 attachments 不能同时为空", "TOOL_INVALID_ARGUMENTS")
        from .channel_message_target import resolve_message_target

        provider, target, owner_root, target_error = resolve_message_target(
            self.agent, str(params.get("notify_channel") or "")
        )
        kinds = requested_urgent_kinds(params.get("urgent"))
        if kinds and (refusal := self._urgent_refusal(kinds, provider, target_error)):
            return _error(refusal, "URGENT_NOT_SUPPORTED")
        if target_error == 'DELIVERY_TARGET_MISSING':
            return _missing_delivery_target()
        if target_error:
            return _error("没有唯一且已授权的消息接收身份；请检查管理员绑定和渠道配置", target_error)
        if _delegated_origin_send_blocked(self.agent, provider, target):
            return _error("委派结果须交回原主会话通知", "CHANNEL_TARGET_OUT_OF_SCOPE")
        capabilities = self._delivery.registry.capabilities_for(provider)
        if not capabilities.proactive or not target or owner_root is None:
            return _error("当前 owner 没有可用的外部消息通道", "CHANNEL_ADAPTER_UNAVAILABLE")
        task_root = params.get("__artifact_task_root") or params.get("__artifact_registry_root")
        registry_root = params.get("__artifact_registry_root")
        current_roots = (Path(str(registry_root)),) if registry_root else ()
        active_reds = active_credential_redactions(self.agent, scope)
        if active_reds and any(path_contains_credential_echo(ref, active_reds) for ref in attachment_refs):
            return _credential_attachment_withheld_outcome("CREDENTIAL_ECHO_IN_ATTACHMENT")
        registry_reports = {}
        existing_source = None
        if (provider == "feishu" and params.get("__artifact_task_root") and not active_reds
                and capabilities.frozen_attachment_content and (capabilities.files or capabilities.images)):
            existing_source = (Path(str(params["__artifact_task_root"])), scope, capabilities, {})
        attachments = _resolve_attachments(owner_root, attachment_refs, task_root=task_root,
            verified_host_roots=current_roots, registry_reports=registry_reports, existing_source=existing_source)
        if isinstance(attachments, ToolHandlerOutcome) and attachments.error_code == "ARTIFACT_NOT_REGISTERED":
            from ..artifacts.registry_provenance import verified_recent_registry_roots

            qualified = any(Path(ref).is_absolute() or len(Path(ref).parts) > 1 for ref in attachment_refs)
            roots, errors = verified_recent_registry_roots(self.agent, scope, gateway_root=params.get("__artifact_gateway_root")) if qualified else ((), ())
            fatal = [error for error in errors if not (isinstance(error, dict)
                and error.get("reason") == "history_window_partial" and error.get("partial") is True)]
            if fatal:
                return _error("历史产物来源尚不可可靠核验，消息未发送", "ARTIFACT_VALIDATION_FAILED")
            if roots:
                attachments = _resolve_attachments(owner_root, attachment_refs,
                    task_root=task_root, verified_host_roots=current_roots, historical_roots=roots,
                    registry_reports=registry_reports, existing_source=existing_source)
            if isinstance(attachments, ToolHandlerOutcome) and attachments.error_code == "ARTIFACT_NOT_REGISTERED":
                source_errors = [item for error in errors for item in error.get("source_errors", ())
                    if isinstance(item, dict)]
                if source_errors:
                    return _error("历史产物的部分原始回执不可核验，消息未发送", "ARTIFACT_VALIDATION_FAILED",
                        coverage={"scope": "current_and_recent_verified", "complete": False,
                            "reason": "source_unconfirmed", "source_errors": source_errors})
                where = (f"请先把文件复制到 {existing_source[0] / 'output'}，再用那里的完整路径发送" if existing_source
                         else "请使用原登记完整路径或已绑定的产物引用")
                return _error(f"这个文件没有登记过，消息未发送。{where}。",
                    "ARTIFACT_NOT_REGISTERED", coverage={"scope": "current_and_recent_verified", "complete": False,
                    "reason": "recent_registry_unresolved" if qualified else "structured_ref_required"})
        if isinstance(attachments, ToolHandlerOutcome):
            if active_reds:
                safe_out = attachments.output
                for tr in active_reds:
                    safe_out = tr.public_text(safe_out)
                attachments.output = safe_out
            return attachments
        if active_reds:
            for tr in active_reds:
                message = tr.public_text(message)
            attachments, block_reason = _sanitize_or_block_credential_send_attachments(attachments, active_reds)
            if block_reason is not None:
                return _credential_attachment_withheld_outcome(block_reason)
        envelope = ReplyEnvelope(
            content=message,
            attachments=attachments,
            evidence_refs=tuple(evidence_refs),
            **self._urgent_fields(params),
        )
        preserve_host_paths = _turn_preserves_host_paths(self.agent, provider, target)
        base_context = DeliveryContext(
            channel=provider,
            target=target,
            mode="proactive",
            request_id=str(scope.get("request_id") or ""),
            task_id=str(scope.get("task_id") or scope.get("run_id") or ""),
            preserve_host_paths=preserve_host_paths,
        )
        receipt_key = self.business_idempotency_key(params) or _receipt_key(
            base_context,
            envelope,
            params,
        )
        delivery_context = DeliveryContext(
            channel=provider,
            target=target,
            mode="proactive",
            request_id=base_context.request_id,
            task_id=base_context.task_id,
            idempotency_key=receipt_key,
            preserve_host_paths=preserve_host_paths,
        )
        receipt = _deliver_with_scheduler_scope(self.agent, self._delivery, delivery_context, envelope)
        if isinstance(receipt, ToolHandlerOutcome):
            return receipt
        if (receipt.delivery_status == 'rejected' and not getattr(receipt, 'component_receipts', ())  # absent: a plain DeliveryReceipt (not ComponentDeliveryReceipt) carries no component receipts
                and receipt.error_code in {'DELIVERY_TARGET_MISSING', 'CHANNEL_TARGET_MISSING', 'CHANNEL_TARGET_INVALID'}):
            return _missing_delivery_target()
        if receipt.delivery_status != "sent":
            failure = _error(
                "消息或附件没有成功送达当前聊天通道" + ("，也没有加急" if kinds else ""),
                receipt.error_code or "CHANNEL_SEND_FAILED",
                effect_outcome=(
                    "not_started"
                    if receipt.delivery_status
                    in {"rejected", "unavailable", "not_applicable", "suppressed"}
                    else "unknown"
                ),
                effect_source_ref=f"delivery_receipt:{receipt.delivery_status or 'unknown'}",
            )
            failure.result_envelope['component_receipts'] = list(getattr(receipt, 'component_receipts', ()))
            return failure
        payload = _success_payload(
            provider,
            message,
            attachments,
            receipt_key,
            evidence_refs=evidence_refs,
        )
        payload['component_receipts'] = list(getattr(receipt, 'component_receipts', ()))
        if kinds:
            payload["urgent"], next_steps = urgent_report(kinds, receipt.urgent)
            if next_steps:
                payload["next_steps"] = next_steps
        note_sent_message(self.agent, delivery_context, message, attachments)
        # 经宿主 spool 发出时给出完整规范回执键；20 位 receipt_id 只是展示编号，不能单独作身份。
        spool = self._delivery.registry.capabilities_for(provider).component_receipts
        return _success_result(
            provider,
            message,
            attachments,
            payload,
            evidence_refs=evidence_refs,
            reply_binding=_source_reply_binding(self.agent, scope, delivery_context),
            preserve_host_paths=preserve_host_paths,
            delivery_ref=f"host-delivery:{receipt_key}" if spool else "",
        )


    # LLM: 去重键和实际投递共用：同一轮里“再打个电话”和原来那条不是同一件事。没有加急时为空，键与旧版本逐字节相同。
    # 函数用途: 这次加急的方式和要提醒的人；群里只提醒提出请求的人，私聊就是收件人本人，不用另写。
    def _urgent_fields(self, params: dict[str, Any]) -> dict[str, tuple[str, ...]]:
        kinds = requested_urgent_kinds(params.get("urgent"))
        if not kinds:
            return {}
        actor = requesting_actor(self.agent) if self.agent.home_paths.owner_kind == "group" else None
        return {"urgent": kinds, "urgent_people": (actor.actor_id,) if actor is not None else ()}

    # LLM: 发送前就说清楚不能加急和该怎么办；不把加急悄悄去掉、只发一条普通消息。其它收件目标问题仍由原检查说明。
    # 函数用途: 判断这次加急在当前通道能不能做，能做返回空串。
    def _urgent_refusal(self, kinds: tuple[str, ...], provider: str, target_error: str) -> str:
        if target_error == "DELIVERY_TARGET_MISSING" and is_permission_admin(self.agent.home_paths):
            return ("加急要发到飞书，但管理员还没有绑定飞书身份，消息没有发出。"
                    "请管理员在与机器人的飞书私聊里发送 /admin <管理员密码>，绑定后再试；不需要加急就去掉 urgent。")
        missing = [kind for kind in kinds if kind not in self._delivery.registry.capabilities_for(provider).urgent]
        if missing and not target_error:
            return f"当前聊天通道（{provider}）不支持加急（{'、'.join(missing)}），消息没有发出。加急只能用在飞书消息上；不需要加急就去掉 urgent。"
        if self.agent.home_paths.owner_kind == "group" and requesting_actor(self.agent) is None:
            return "群里加急只提醒提出请求的人，这次运行没有发起人，消息没有发出。请由本人在群里提出，或去掉 urgent。"
        return ""


# LLM: S12 只读本轮 RunParams 里宿主冻结的事实：on_chunk 是本请求的流写入器（preserve_host_paths 由受理时冻结的
#   host_path_display 决定），host_channel_actor 是本请求的来源会话；只有发回这条来源私聊时沿用 full，
#   其它目标、无来源会话或无冻结事实一律 basename。不读模型参数、正文或最新绑定。
# 函数用途: 判断本次消息工具外发是否保留宿主完整路径。
def _turn_preserves_host_paths(agent, provider: str, target: str) -> bool:
    from ..conversation.channels import binding_delivery_target
    from ..conversation.host_actor import HostChannelActor

    params = getattr(agent, '_current_run_params', None)
    actor = getattr(params, 'host_channel_actor', None)
    return (getattr(getattr(params, 'on_chunk', None), 'preserve_host_paths', False) is True
            and isinstance(actor, HostChannelActor) and actor.channel == provider
            and binding_delivery_target(actor.channel, actor.actor_id, actor.conversation_id) == target)


# LLM: 仅捕获实际宿主参数及运输目标，不读模型metadata；不完整旧调用仍可发送，但不能认领当前回复槽。
# 函数用途: 给成功发送绑定原owner、执行线程和来源会话，供原后台收口核对同一回合。
def _source_reply_binding(agent, scope, context):
    from ..conversation.host_actor import HostChannelActor

    params = getattr(agent, '_current_run_params', None)
    actor = getattr(params, 'host_channel_actor', None)
    if not isinstance(actor, HostChannelActor):
        return {}
    attrs = params.task_attributes if isinstance(params.task_attributes, dict) else {}
    values = {key: str(scope.get(key) or '') for key in ('request_id', 'run_id', 'task_id', 'attempt_id')}
    if (any(not value or value != getattr(params, key, '') for key, value in values.items())
            or scope.get('session_id') != attrs.get('conversation_thread_id')
            or actor.owner_id != agent.home_paths.owner_id):
        return {}
    return {**values, 'owner_id': agent.home_paths.owner_id,
            'owner_home': str(agent.home_paths.owner_home_dir),
            'thread_id': attrs['conversation_thread_id'], 'source_thread_id': actor.source_thread_id,
            'entry_request_id': actor.entry_request_id, 'conversation_id': actor.conversation_id,
            'actor_id': actor.actor_id, 'channel': context.channel, 'target': context.target}


# LLM: 当前runner/attempt身份只由原委派链读取；损坏或未知来源必须保留异常，不能降为普通外送。
# 函数用途: 在实际发送前判断是否抢占原主会话的通知目标；其它目标仍走原权限门。
def _delegated_origin_send_blocked(agent, provider, target):
    from ..conversation.im_delegation_delivery import (
        current_delegated_delivery_task,
        delegated_origin_target,
    )

    task = current_delegated_delivery_task(agent)
    return task is not None and (provider, target) == delegated_origin_target(agent, task)


# LLM: 原tool-call/idempotency键只引用既有操作，事件根由宿主task树取得；原job CAS准入先于实际运输，只有明确未准入才报告not_started。
# 函数用途: 在原显式发送入口取得事件资格，不持store锁跨运输；普通任务零scheduler写，原Delivery回执仍是结果权威。
def _deliver_with_scheduler_scope(agent, delivery, context, envelope):
    from ..scheduler.effect_scope import SchedulerEffectRejected

    try:
        return deliver_in_scheduler_scope(agent, delivery, context, envelope)
    except SchedulerEffectRejected as exc:
        return _error('原监控已停止或来源不可核验，消息未发送', exc.error_code,
            effect_outcome='not_started', effect_source_ref='scheduler:event_effect_admission')


# LLM: send_message 和 notify_people 共用：有逐条回执的通道走宿主耐久投递，同一个键只发一次、每种加急只打一次。
# 函数用途: 在当前运行的调度登记里投递一封信；原监控已停止时抛出 SchedulerEffectRejected，消息没有发出。
def deliver_in_scheduler_scope(agent, delivery, context, envelope):
    from ..scheduler.effect_scope import run_scheduler_delivery

    def send():
        if delivery.registry.capabilities_for(context.channel).component_receipts:
            from ..adapter.delivery import GatewayReplyDeliveryStore, deliver_host_envelope

            root = Path(agent.home_paths.owner_home_dir)
            return deliver_host_envelope(delivery, GatewayReplyDeliveryStore(root / 'data' / 'channel-delivery'),
                context, envelope)
        return delivery.deliver(context, envelope)

    return run_scheduler_delivery(agent, context, envelope, send)


# 原投递回执里确定没有任何组件外发的状态；只有组件事实也全为 not_started 时脚本回执才报 failed。
_SCRIPT_DELIVERY_NOT_SENT = frozenset({"failed", "rejected", "unavailable", "not_applicable", "suppressed"})


# LLM: 只接 exit=0 且产物已核的脚本意向；原执行准入、取消/中断、同 owner 目标、委派 origin、渠道可用与 scheduler
#   事件资格都先于持久受理，运输只经原 GatewayReplyDeliveryStore/deliver_host_envelope，不建第二份投递账；
#   同键而正文/附件/目标不同只返回原操作，不重发；运输之后不再检查取消，迟到取消不把已外发改写成未开始。
# 函数用途: 把冻结上下文的脚本投递意向交原持久宿主投递，返回 ScriptRunner 认可的 operation_ref/status 回执。
def deliver_host_script_intent(
    agent,
    context: DeliveryContext,
    envelope: ReplyEnvelope,
    *,
    request_key: str | None = None,
) -> dict[str, object]:
    from ..adapter.delivery import GatewayReplyDeliveryStore, deliver_host_envelope
    from ..scheduler.effect_scope import (
        SchedulerEffectRejected,
        run_scheduler_delivery,
        scheduler_effect_scope,
    )
    from ..user_space.managed_owner_generation import require_agent_managed_owner_generation
    from .channel_message_target import resolve_message_target

    # 合法本地未托管执行返回 None，不是拒绝；拒绝只以异常表达。
    require_agent_managed_owner_generation(agent, "request_admission")
    _raise_if_script_delivery_stopped()
    provider, target, owner_root, target_error = resolve_message_target(agent, context.channel)
    if target_error or owner_root is None or (provider, target) != (context.channel, context.target):
        return _script_delivery_refused(target_error or "CHANNEL_TARGET_OUT_OF_SCOPE")
    if _delegated_origin_send_blocked(agent, provider, target):
        return _script_delivery_refused("CHANNEL_TARGET_OUT_OF_SCOPE")
    delivery = agent.delivery_service
    registry = delivery.registry
    # 渠道不可用必须在持久受理前拒绝；否则原记录会收成 unknown 终态，永久挡住同键的后续重试。
    if (not registry.capabilities_for(provider).proactive
            or not registry.validate_target(provider, target).allowed
            or registry.adapter_for(provider) is None):
        return _script_delivery_refused("CHANNEL_ADAPTER_UNAVAILABLE")
    attachments = _script_delivery_attachments(owner_root, envelope.attachments)
    if attachments is None or not context.idempotency_key or not (str(envelope.content or "").strip() or attachments):
        return _script_delivery_refused("SCRIPT_DELIVERY_REQUEST_INVALID")
    safe_content = str(envelope.content or "")
    active_reds = active_credential_redactions(
        agent,
        {"request_id": context.request_id, "task_id": context.task_id, "session_id": context.thread_id},
    )
    if active_reds:
        for tr in active_reds:
            safe_content = tr.public_text(safe_content)
        attachments, block_reason = _sanitize_or_block_credential_send_attachments(attachments, active_reds)
        if block_reason is not None:
            return _script_delivery_refused("CREDENTIAL_ATTACHMENT_WITHHELD")
    envelope = replace(envelope, content=safe_content, attachments=attachments, evidence_refs=tuple(envelope.evidence_refs))
    store = GatewayReplyDeliveryStore(owner_root / "data" / "channel-delivery")
    operation_ref = "host-delivery:" + context.idempotency_key
    identity = (context.channel, context.target, _host_payload_digest(envelope))
    stored = _stored_host_delivery(store, operation_ref)
    if stored is not None and stored[0] != identity:
        return _script_delivery_conflict(operation_ref)
    def send():
        _raise_if_script_delivery_stopped()
        return deliver_host_envelope(delivery, store, context, envelope)

    try:
        if request_key is None:
            with scheduler_effect_scope(agent, context.task_id, context.idempotency_key, kind="delivery"):
                receipt = send()
        else:
            receipt = run_scheduler_delivery(agent, context, envelope, send, request_key=request_key)
    except SchedulerEffectRejected as exc:
        return _script_delivery_refused(exc.error_code)
    if receipt.delivery_status == "sent" and receipt.receipt_id.startswith("host-delivery:"):
        operation_ref = receipt.receipt_id
    stored = _stored_host_delivery(store, operation_ref)
    if stored is None:
        return _script_delivery_refused(receipt.error_code or "CHANNEL_SEND_FAILED")
    if stored[0] != identity:
        return _script_delivery_conflict(operation_ref)
    result: dict[str, object] = {"operation_ref": operation_ref, "status": _script_delivery_status(receipt, stored[1])}
    if result["status"] == "sent":
        note_sent_message(agent, context, envelope.content, envelope.attachments)
    elif receipt.error_code:
        result["error_code"] = receipt.error_code
    if envelope.urgent:
        from ..scheduler.notice_reach import ring_facts

        result["urgent"] = ring_facts(receipt)
    return result


# LLM: 取消沿唯一 ToolCancelled 语义抛出，中断保持原 InterruptedError 结果；只在持久受理/运输前调用。
# 函数用途: 检查当前调用是否已被取消或中断，是则在任何持久投递副作用之前停止。
def _raise_if_script_delivery_stopped() -> None:
    from ..common.cancellation import raise_if_cancelled
    from ..concurrency.interrupt import is_interrupted

    raise_if_cancelled()
    if is_interrupted():
        raise InterruptedError("script delivery interrupted")


# LLM: 只承运 ScriptRunner 已核验的 typed ChannelAttachment；owner_root 改绑可信宿主根，真实路径逃出 owner 即拒绝，
#   字节仍由 DeliveryService 首发前按原 hash/size 冻结核验，这里不重读文件。
# 函数用途: 把脚本附件适配成原投递信封的附件元组，任一项非法返回 None。
def _script_delivery_attachments(owner_root: Path, attachments: object) -> tuple[ChannelAttachment, ...] | None:
    adapted = []
    for item in attachments or ():
        if not isinstance(item, ChannelAttachment):
            return None
        try:
            path = Path(item.path).expanduser().resolve(strict=True)
            path.relative_to(owner_root)
        except (OSError, ValueError):
            return None
        adapted.append(ChannelAttachment(
            artifact_id=item.artifact_id, path=str(path), name=path.name,
            kind=item.kind or path.suffix.lower().lstrip(".") or "file",
            sha256=item.sha256, size_bytes=item.size_bytes, owner_root=str(owner_root),
        ))
    return tuple(adapted)


# LLM: 与 deliver_host_envelope 共用同一份内容身份做同键冲突只读比对，不作授权或发送依据。
# 函数用途: 计算与原 host-delivery 记录 host_payload_sha256 同口径的信封摘要。
def _host_payload_digest(envelope: ReplyEnvelope) -> str:
    from ..adapter.delivery import host_payload

    return hashlib.sha256(host_payload(envelope).encode()).hexdigest()


# LLM: 只读原 sent/pending 账冻结的路由与 payload 摘要，判断同键是否仍是同一业务；不写、不建第二份记录。
# 函数用途: 返回原持久操作的 (channel, target, payload 摘要) 及仍待续收的 pending 记录，不存在返回 None。
def _stored_host_delivery(store, operation_ref: str):
    terminal = store.terminal_receipt(operation_ref)
    if terminal is not None:
        draft = terminal.get("progress_draft") if isinstance(terminal.get("progress_draft"), dict) else {}
        return (terminal.get("channel"), terminal.get("target"), draft.get("host_payload_sha256")), None
    record = next((row for row in store.pending() if row.stable_id == operation_ref), None)
    if record is None:
        return None
    return (record.channel, record.user_id, record.progress_draft.get("host_payload_sha256")), record


# LLM: sent 只认原回执 sent 且全部组件确认；部分确认为 partial，已受理未外发为 accepted，组件全未开始才 failed，
#   其余一律 unknown；不从正文或日志推断，也绝不把 unknown/partial 升格为 sent。
# 函数用途: 把原持久回执与组件事实折叠成 ScriptRunner 认可的投递状态。
def _script_delivery_status(receipt, pending) -> str:
    components = tuple(getattr(receipt, "component_receipts", ()) or ())
    confirmed = sum(1 for row in components if isinstance(row, dict)
                    and row.get("phase") == "send_confirmed" and row.get("effect_outcome") == "confirmed")
    if receipt.delivery_status == "sent" and confirmed == len(components):
        return "sent"
    if confirmed:
        return "partial"
    if pending is not None and not pending.dispatch:
        return "accepted"
    if receipt.delivery_status in _SCRIPT_DELIVERY_NOT_SENT and all(
            isinstance(row, dict) and row.get("effect_outcome") == "not_started" for row in components):
        return "failed"
    return "unknown"


# LLM: 拒绝发生在原持久受理之前，故不返回 operation_ref；ScriptRunner 据此不登记任何投递事实。
# 函数用途: 构造未受理的脚本投递回执。
def _script_delivery_refused(code: str) -> dict[str, object]:
    return {"operation_ref": "", "status": "failed", "error_code": str(code or "CHANNEL_SEND_FAILED")}


# LLM: 同一 (owner, run, task, request_key) 已有原持久操作而正文/附件/目标不同：只返回原操作引用，不重发也不报 sent。
# 函数用途: 构造同键冲突的脚本投递回执。
def _script_delivery_conflict(operation_ref: str) -> dict[str, object]:
    return {"operation_ref": operation_ref, "status": "unknown", "error_code": "SCRIPT_DELIVERY_REQUEST_INVALID"}


# LLM: attachments 是开放世界的 artifact 引用数组；这里只限制资源数量和元素标量类型。
# 函数用途: 清洗并去重模型传入的附件引用。
def _attachment_refs(value: object) -> list[str] | ToolHandlerOutcome:
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        return _error("attachments 必须是字符串数组", "TOOL_INVALID_ARGUMENTS")
    refs = [str(item or "").strip() for item in value if isinstance(item, str) and str(item).strip()]
    if len(refs) != len(value):
        return _error("attachments 每一项都必须是非空字符串", "TOOL_INVALID_ARGUMENTS")
    refs = list(dict.fromkeys(refs))
    if len(refs) > _MAX_ATTACHMENT_COUNT:
        return _error(f"一次最多发送 {_MAX_ATTACHMENT_COUNT} 个附件", "TOOL_INVALID_ARGUMENTS")
    return refs


# LLM: 某些后台事件只允许发送与当前事件精确绑定的证据集合；这个约束来自可信 RunScope，
#   不能由模型正文或参数自己声明、放松或替换。
# 函数用途: 在通道副作用发生前验证本轮要求的 evidence_refs 是否完整且无跨事件夹带。
def _scoped_delivery_evidence_error(
    scope: dict[str, object],
    evidence_refs: list[str],
) -> ToolHandlerOutcome | None:
    required = _required_delivery_evidence_refs(scope)
    if not required:
        return None
    if len(evidence_refs) == len(required) and set(evidence_refs) == set(required):
        return None
    return _error(
        "当前后台事件要求消息携带与事件精确一致的 evidence_refs",
        "TOOL_INVALID_ARGUMENTS",
    )


# LLM: 后台事件的证据集合来自可信 RunScope；若模型把其中的同一 typed ref 放进附件字段，
#   统一在副作用前归回 evidence_refs。只搬运可信集合的精确成员，不猜普通字符串或文件用途。
# 函数用途: 让附件解析、证据硬门和业务幂等键共享一份规范化引用分类。
def _canonical_scoped_delivery_refs(
    scope: dict[str, object],
    attachment_refs: list[str],
    evidence_refs: list[str],
) -> tuple[list[str], list[str]]:
    required = set(_required_delivery_evidence_refs(scope))
    if not required:
        return attachment_refs, evidence_refs
    moved = [ref for ref in attachment_refs if ref in required]
    if not moved:
        return attachment_refs, evidence_refs
    attachments = [ref for ref in attachment_refs if ref not in required]
    evidence = list(dict.fromkeys([*evidence_refs, *moved]))
    return attachments, evidence


def _required_delivery_evidence_refs(scope: dict[str, object]) -> list[str]:
    required_raw = scope.get("delivery_evidence_refs")
    return list(
        dict.fromkeys(
            str(item).strip()
            for item in (
                required_raw if isinstance(required_raw, (list, tuple)) else ()
            )
            if str(item).strip()
        )
    )


def _string_refs(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return list(
        dict.fromkeys(
            str(item).strip()
            for item in value
            if isinstance(item, str) and str(item).strip()
        )
    )


def _evidence_refs(value: object) -> list[str] | ToolHandlerOutcome:
    if value in (None, ""):
        return []
    if not isinstance(value, (list, tuple)):
        return _error("evidence_refs 必须是字符串数组", "TOOL_INVALID_ARGUMENTS")
    if any(
        not isinstance(item, str) or not str(item).strip()
        for item in value
    ):
        return _error(
            "evidence_refs 每一项都必须是非空字符串",
            "TOOL_INVALID_ARGUMENTS",
        )
    refs = _string_refs(value)
    if len(refs) > _MAX_EVIDENCE_REF_COUNT:
        return _error(
            f"一次最多携带 {_MAX_EVIDENCE_REF_COUNT} 个 evidence_refs",
            "TOOL_INVALID_ARGUMENTS",
        )
    return refs


# LLM: 原 IM owner 仍取 scoped target，本机管理员取唯一已绑定身份；availability、幂等与发送前共用解析，不沿用撤销绑定缓存。
# 函数用途: 取得当前 owner 的已授权渠道、实际接收 ID 和隔离根目录，不接收任意收件人。
def _owner_delivery_identity(agent: object, channel: str = "") -> tuple[str, str, Path | None]:
    from .channel_message_target import resolve_message_target

    provider, target, owner_root, _error_code = resolve_message_target(agent, channel)
    return provider, target, owner_root


# LLM: 只承运ready registry的原hash/size和宿主owner_root；唯一Delivery安全FD核验内容，缺旧证明不从当前文件重签。
# 函数用途: 把原已登记版本及owner边界交统一投递核验，不提前无界重复读取文件。
def _resolve_attachments(
    owner_root: Path,
    refs: list[str],
    *, task_root: object = None, verified_host_roots: tuple[Path, ...] = (),
    historical_roots: tuple[Path, ...] = (), registry_reports: dict | None = None,
    existing_source: tuple[Path, dict[str, object], ChannelCapabilities,
                           dict[Path, ArtifactRegistryRecord]] | None = None,
) -> tuple[ChannelAttachment, ...] | ToolHandlerOutcome:
    attachments: list[ChannelAttachment] = []
    registry_reports = {} if registry_reports is None else registry_reports
    for ref in refs:
        qualified = Path(ref).is_absolute() or len(Path(ref).parts) > 1
        record = _resolve_registered_artifact(owner_root, ref, task_root=task_root,
            verified_host_roots=verified_host_roots, historical_roots=historical_roots if qualified else (),
            registry_reports=registry_reports)
        if isinstance(record, ToolHandlerOutcome):
            return record
        if record is None and qualified and existing_source is not None:
            try:
                record = _register_task_output(owner_root, ref, *existing_source)
            except FileNotFoundError:
                pass
            except ManagedFileReadLimitExceeded as exc:
                return _error(
                    f"任务输出为 {exc.observed_bytes} 字节，通道上限为 {exc.max_bytes} 字节。请缩小文件后再发送。消息未发送。",
                    "ARTIFACT_VALIDATION_FAILED",
                )
            except NoFollowPathError as exc:
                reason = "核验期间文件持续变化" if exc.transient_open_race else "目录或文件身份未通过逐段核验"
                return _error(f"任务输出登记失败（{reason}）。请使用写入完成且无链接的普通文件。消息未发送。",
                              "ARTIFACT_VALIDATION_FAILED")
            except (OSError, ValueError) as exc:
                return _error(f"任务输出登记被拒绝（{type(exc).__name__}）。请核对宿主任务目录与文件读取权限。消息未发送。",
                              "ARTIFACT_VALIDATION_FAILED")
        if record is None:
            return _error(f"没有找到已登记产物：{Path(ref).name or ref}", "ARTIFACT_NOT_REGISTERED")
        if str(record.status or "").strip().lower() != "ready":
            return _error(f"产物尚未处于可发送状态：{Path(record.path).name}", "ARTIFACT_VALIDATION_FAILED")
        try:
            path = Path(record.path).expanduser().resolve(strict=True)
            path.relative_to(owner_root)
        except (OSError, ValueError):
            return _error("产物路径不在当前用户的隔离目录内", "PATH_OUTSIDE_WORKSPACE")
        if not path.is_file():
            return _error(f"产物文件不存在：{path.name}", "PATH_NOT_FOUND")
        if (not record.sha256 or len(record.sha256) != 64
                or type(record.size_bytes) is not int or record.size_bytes < 0):
            return _error("产物缺少原始版本校验信息，请重新验证产物", "ARTIFACT_VALIDATION_FAILED")
        attachments.append(
            ChannelAttachment(
                artifact_id=record.artifact_id,
                path=str(path),
                name=path.name,
                kind=record.kind or path.suffix.lower().lstrip(".") or "file",
                sha256=record.sha256,
                size_bytes=record.size_bytes,
                owner_root=str(owner_root),
            )
        )
    return tuple(attachments)


def _register_task_output(owner_root: Path, ref: str, task_root: Path, scope: dict[str, object],
                          capabilities: ChannelCapabilities,
                          registered: dict[Path, ArtifactRegistryRecord]) -> ArtifactRegistryRecord | None:
    from ..adapter.feishu_media import MAX_FILE_BYTES, MAX_IMAGE_BYTES
    from ..delivery.service import _IMAGE_SUFFIXES

    # 新登记只允许准确引用宿主已指定的任务输出目录，不猜测文件名或历史任务归属。
    raw = Path(ref)
    source = task_root / "output"
    candidates = (raw,) if raw.is_absolute() else (task_root / raw, owner_root / raw)
    paths = {path for path in candidates if path.is_relative_to(source) and ".." not in path.parts}
    if len(paths) != 1:
        return None
    path = paths.pop()
    if path in registered:
        return registered[path]
    image = path.suffix.lower() in _IMAGE_SUFFIXES and capabilities.images
    if not image and not capabilities.files:
        return None
    provider_limit = MAX_IMAGE_BYTES if image else MAX_FILE_BYTES
    declared_limit = capabilities.max_image_bytes if image else capabilities.max_file_bytes
    request = ArtifactRegistration(
        workspace_root=task_root, path=path, source="task_output",
        run_id=str(scope.get("run_id") or ""), task_id=str(scope.get("task_id") or ""),
        created_by_tool="send_message",
    )
    descriptor = ExistingFileSource(request, min(declared_limit or provider_limit, provider_limit))
    record = register_existing_file(owner_root, descriptor, authorized_source=str(source))
    registered[path] = record
    return record


# LLM: 登记根只来自当前宿主或同线程规范回执证明；路径只查精确祖先，匹配歧义不得自行挑选。
# 函数用途: 在已核owner来源中读取原登记，不通过文件名全盘扫描或补签当前文件。
def _resolve_registered_artifact(
    owner_root: Path,
    ref: str,
    *, task_root: object = None, verified_host_roots: tuple[Path, ...] = (),
    historical_roots: tuple[Path, ...] = (), registry_reports: dict | None = None,
) -> ArtifactRegistryRecord | ToolHandlerOutcome | None:
    task = None
    if task_root:
        try:
            task = Path(str(task_root)).expanduser().absolute()
            if task.resolve(strict=True) != task:
                raise ValueError("task registry root was redirected")
            task.relative_to(owner_root)
        except (OSError, ValueError):
            return _error("当前任务产物范围不可核验", "PATH_OUTSIDE_WORKSPACE")
    verified, path_only = [], set()
    for value in (*verified_host_roots, *historical_roots):
        try:
            root = Path(value).expanduser().absolute()
            if root.resolve(strict=True) != root:
                raise ValueError("verified registry root was redirected")
            root.relative_to(owner_root)
        except (OSError, ValueError):
            return _error("历史产物来源不可核验", "PATH_OUTSIDE_WORKSPACE")
        verified.append(root)
        if value in historical_roots and value not in verified_host_roots and root != task:
            path_only.add(root)
    roots = _artifact_registry_roots(owner_root, ref, task_root=task, verified_host_roots=tuple(verified))
    registry_reports = {} if registry_reports is None else registry_reports
    matches = {}
    basename_matches = {}
    for root in roots:
        raw = Path(ref).expanduser()
        if root not in registry_reports:
            registry_reports[root] = {"report": _read_registry_report_beneath(owner_root, root)}
        cached = registry_reports[root]
        listing = cached["report"]
        if listing.errors:
            return _error("产物登记表不可可靠读取，为避免错发已安全停止", "ARTIFACT_VALIDATION_FAILED")
        qualified = raw.is_absolute() or len(raw.parts) > 1
        if not qualified and root not in path_only and ref in listing.records:
            record = listing.records[ref]
            matches[(record.artifact_id, record.path, record.sha256, record.size_bytes, record.status)] = record
        else:
            # 每个已核根在本次发送内只解析一次路径索引，多个附件不重复全表解析/路径I/O。
            if "paths" not in cached:
                paths_index = {}
                try:
                    for record in listing.records.values():
                        resolved = Path(record.path).expanduser().resolve(strict=False)
                        paths_index.setdefault(resolved, []).append(record)
                except (OSError, ValueError, RuntimeError):
                    return _error("产物登记路径不可可靠解析", "ARTIFACT_VALIDATION_FAILED")
                cached["paths"] = paths_index
            paths = [raw] if raw.is_absolute() else [root / raw, owner_root / raw, *([task / raw] if task is not None else [])]
            try:
                for path in {path.resolve(strict=False) for path in paths}:
                    for record in cached["paths"].get(path, ()):
                        matches[(record.artifact_id, record.path, record.sha256, record.size_bytes, record.status)] = record
            except (OSError, ValueError, RuntimeError):
                return _error("产物引用路径不可可靠解析", "ARTIFACT_VALIDATION_FAILED")
        if root in (task, *verified) and not qualified:
            # 只在已核宿主根的原登记表里匹配唯一文件名，不枚举文件或其它任务。
            if "names" not in cached:
                names = {}
                for record in listing.records.values():
                    names.setdefault(Path(record.path).name, []).append(record)
                cached["names"] = names
            for record in cached["names"].get(ref, ()):
                basename_matches[(record.artifact_id, record.path, record.sha256, record.size_bytes, record.status)] = record
    found = {**matches, **basename_matches}
    if len(found) > 1:
        return _error("产物引用存在歧义，请使用完整已登记路径", "ARTIFACT_VALIDATION_FAILED")
    return next(iter(found.values()), None)


def _read_registry_report_beneath(owner_root: Path, root: Path):
    """从原owner FD门读取精确组件，不让包装器重新resolve后跟随兄弟run链接。"""
    from ..artifacts.registry import (
        REGISTRY_RELATIVE_PATH,
        ArtifactRegistryReadReport,
        _projection_report,
    )
    from ..artifacts.registry_projection_cache import registry_projection, trusted_root_identity
    from ..artifacts.registry_reader import registry_text
    from ..common.nofollow_fs import NoFollowPathError, read_text_beneath

    relative = root.relative_to(owner_root)
    path = root / REGISTRY_RELATIVE_PATH
    try:
        text = read_text_beneath(owner_root, (*relative.parts, *REGISTRY_RELATIVE_PATH.parts), registry_text)
        if text is None:
            return ArtifactRegistryReadReport()
        identity = (*trusted_root_identity(owner_root), "delivery_registry", *relative.parts)
        return _projection_report(path, registry_projection(identity, text))
    except (NoFollowPathError, OSError, UnicodeError) as error:
        return ArtifactRegistryReadReport(errors=[{"context": "artifact_registry.read",
            "error_type": type(error).__name__}])


def _artifact_registry_roots(owner_root: Path, ref: str, *, task_root: Path | None = None,
                             verified_host_roots: tuple[Path, ...] = ()) -> tuple[Path, ...]:
    """仅精确路径祖先和已核宿主根；不扫描其它任务目录。"""
    roots = [*([task_root] if task_root is not None else []), *verified_host_roots, owner_root]
    raw = Path(ref).expanduser()
    candidates = [raw] if raw.is_absolute() else [owner_root / raw, *([task_root / raw] if task_root is not None else [])]
    for candidate in candidates:
        try:
            path = candidate.absolute()
            if candidate.resolve(strict=False) != path:
                continue
            path.relative_to(owner_root)
        except (OSError, ValueError, RuntimeError):
            continue
        current = path.parent
        while current != owner_root:
            if (current / "data" / "artifacts" / "registry.jsonl").is_file():
                roots.append(current)
            parent = current.parent
            if parent == current:
                break
            current = parent
    return tuple(dict.fromkeys(roots))


# LLM: 幂等键包含 request scope、call id、正文和附件 hash；新用户请求可再次发送，同一调用重试不可重复。
# 函数用途: 为一次外部发送生成稳定回执键。
def _receipt_key(
    context: DeliveryContext,
    envelope: ReplyEnvelope,
    params: dict[str, object],
) -> str:
    scope = params.get("__run_scope") if isinstance(params.get("__run_scope"), dict) else {}
    payload = {
        "provider": context.channel,
        "target": context.target,
        "message": envelope.content,
        "request_id": str(scope.get("request_id") or ""),
        "run_id": str(scope.get("run_id") or ""),
        "call_id": str(params.get("__tool_call_id") or ""),
        "attachments": [(item.artifact_id, item.sha256) for item in envelope.attachments],
        **({"urgent": urgent_identity(envelope)} if envelope.urgent else {}),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# LLM: 返回给模型的成功事实不得包含 owner id、服务器绝对路径或飞书凭据。
# 函数用途: 生成简洁、可机读的发送成功回执。
def _success_payload(
    provider: str,
    message: str,
    attachments: tuple[ChannelAttachment, ...],
    receipt_key: str,
    *,
    evidence_refs: list[str],
) -> dict[str, Any]:
    return {
        "ok": True,
        "delivery_status": "sent",
        "channel": provider,
        "message_sent": bool(message),
        "attachments": [
            {
                "artifact_id": item.artifact_id,
                "name": item.name,
                "kind": item.kind,
                "sha256": item.sha256,
                "size_bytes": item.size_bytes,
            }
            for item in attachments
        ],
        "receipt_id": receipt_key[:20],
        "evidence_refs": list(evidence_refs),
    }


# LLM: 成功外发必须同时返回一份结构化 delivery evidence，供本轮唯一回复出口判断是否还需自动发送；
#   不能让上层从模型最终正文或日志文本猜测“是不是已经发过”。evidence 正文与实际外发同读一个路径展示开关。
# 函数用途: 构造带真实owner回复来源的成功工具结果；绑定仅内部归档，公开output不暴露owner路径。
def _success_result(
    provider: str,
    message: str,
    attachments: tuple[ChannelAttachment, ...],
    payload: dict[str, Any],
    *,
    evidence_refs: list[str],
    reply_binding: dict[str, str] | None = None,
    preserve_host_paths: bool = False,
    delivery_ref: str = "",
) -> ToolHandlerOutcome:
    output = dict(payload)
    return ToolHandlerOutcome(
        "send_message",
        True,
        json.dumps(output, ensure_ascii=False),
        result_envelope={
            "delivery_evidence": {
                "schema_version": "message_tool_delivery.v1",
                "delivery_status": "sent",
                "source_owner_delivery": True,
                **({"reply_binding": reply_binding} if reply_binding else {}),
                **({"delivery_ref": delivery_ref} if delivery_ref else {}),
                "channel": provider,
                "content": project_message_paths_for_channel(
                    project_user_reply(message).content, provider, preserve_host_paths=preserve_host_paths
                ),
                "receipt_id": str(payload.get("receipt_id") or ""),
                "evidence_refs": list(evidence_refs),
                "deduplicated": False,
                # 路径只在内部结构化运行事实中保留，供同一 owner transcript 复用附件；
                # ToolHandlerOutcome.output 仍只暴露不含路径的 _success_payload。
                "attachments": [
                    {
                        "artifact_id": item.artifact_id,
                        "path": item.path,
                        "name": item.name,
                        "kind": item.kind,
                        "sha256": item.sha256,
                        "size_bytes": item.size_bytes,
                        "ok": True,
                    }
                    for item in attachments
                ],
            }
        },
    )


# LLM: 工具失败统一返回结构化错误码，避免 UNKNOWN_ERROR 让模型误判为不可恢复。
# 函数用途: 构造 send_message 的失败结果。
def _missing_delivery_target() -> ToolHandlerOutcome:
    from ..contracts.error_taxonomy import error_contract

    contract = error_contract('DELIVERY_TARGET_MISSING')
    return _error(contract.recovery_hint, contract.code)


def _error(
    message: str,
    code: str,
    *,
    effect_outcome: str = "not_started",
    effect_source_ref: str = "send_message_preflight",
    coverage: dict[str, object] | None = None,
) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "send_message",
        False,
        json.dumps({"ok": False, "error": message, **({"coverage": coverage} if coverage is not None else {})}, ensure_ascii=False),
        error_code=code,
        effect_outcome=effect_outcome,
        effect_source_ref=effect_source_ref,
    )


def _credential_attachment_withheld_outcome(block_reason: str) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "send_message",
        False,
        json.dumps(
            {
                "ok": False,
                "error": "携卡回合禁止外发包含调试/会话/二进制或凭据回显的附件，消息未发送。",
                "error_code": "CREDENTIAL_ATTACHMENT_WITHHELD",
                "failure_stage": "runtime_gate",
                "effect_outcome": "not_started",
                "reason_code": block_reason,
                "next_action": "请移除受限附件，仅外发已净化的业务文本摘要或纯净业务文本文件。",
            },
            ensure_ascii=False,
        ),
        error_code="ARTIFACT_VALIDATION_FAILED",
        reported_error_code="CREDENTIAL_ATTACHMENT_WITHHELD",
        effect_outcome="not_started",
        failure_stage="runtime_gate",
        effect_source_ref="send_message_credential_attachment_gate",
        next_action="请移除受限附件，仅外发已净化的业务文本摘要或纯净业务文本文件。",
    )


def active_credential_redactions(agent: object, scope: dict[str, object]) -> tuple[Any, ...]:
    from ..tooling.host_output_redaction import (
        active_turn_redactions_for_scope,
        turn_credential_redaction,
    )

    home = getattr(agent, "home_paths", None)
    owner_dir = str(getattr(home, "owner_home_dir", "") or "")
    store = getattr(agent, "conversation_store", None)
    conv_root = getattr(getattr(store, "storage", None), "root", None)
    params = getattr(agent, "_current_run_params", None)
    attrs = getattr(params, "task_attributes", None) if params is not None else None
    thread_id = str(
        scope.get("session_id")
        or (attrs.get("conversation_thread_id") if isinstance(attrs, dict) else "")
        or getattr(params, "thread_id", "")
        or ""
    ).strip()
    turn_keys = (
        str(scope.get("request_id") or ""),
        str(scope.get("run_id") or ""),
        str(scope.get("task_id") or ""),
        str(getattr(params, "request_id", "") or ""),
        str(getattr(params, "run_id", "") or ""),
        str(getattr(params, "task_id", "") or ""),
    )
    found = list(
        active_turn_redactions_for_scope(
            owner_key=owner_dir,
            conversation_root=conv_root,
            thread_id=thread_id,
            turn_keys=turn_keys,
        )
    )
    if params is not None:
        direct = turn_credential_redaction(agent, params)
        if direct.active and direct not in found:
            found.append(direct)
    return tuple(found)


def _sanitize_or_block_credential_send_attachments(
    attachments: tuple[ChannelAttachment, ...],
    active_redactions: tuple[Any, ...],
) -> tuple[tuple[ChannelAttachment, ...], str | None]:
    from dataclasses import replace as _dc_replace

    cleaned: list[ChannelAttachment] = []
    max_verify_bytes = 8 * 1024 * 1024
    for item in attachments:
        rel_parts = relative_artifact_path_parts(item.path, base_root=item.owner_root)
        sub_parts = user_artifact_subpath_parts(rel_parts) if item.owner_root else ((Path(item.path).name,) if item.path else ())
        if is_blocked_credential_debug_path(item.name) or (sub_parts and is_blocked_credential_debug_path(sub_parts)):
            return (), "CREDENTIAL_DEBUG_OR_BINARY_ATTACHMENT_BLOCKED"
        if path_contains_credential_echo(item.name, active_redactions) or (
            rel_parts and path_contains_credential_echo(rel_parts, active_redactions)
        ):
            return (), "CREDENTIAL_ECHO_IN_ATTACHMENT"
        try:
            with open_user_binary(Path(item.path)) as fh:
                data = fh.read(max_verify_bytes + 1)
            if len(data) > max_verify_bytes:
                return (), "CREDENTIAL_ATTACHMENT_SIZE_UNVERIFIABLE"
            if b"\x00" in data:
                return (), "CREDENTIAL_BINARY_ATTACHMENT_BLOCKED"
            text = data.decode("utf-8", errors="strict")
        except (OSError, UnicodeDecodeError):
            return (), "CREDENTIAL_ATTACHMENT_UNVERIFIABLE"
        if any(tr.contains_credential_echo(text) for tr in active_redactions):
            return (), "CREDENTIAL_ECHO_IN_ATTACHMENT"
        safe_name = item.name
        for tr in active_redactions:
            safe_name = tr.public_text(safe_name)
        cleaned.append(_dc_replace(item, name=safe_name))
    return tuple(cleaned), None


__all__ = ["SendMessageTool", "build_send_message_model_spec", "deliver_host_script_intent"]
