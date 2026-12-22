# LLM: 通知机器人是另一个飞书应用，收件人只用 union_id；发送、凭据遮蔽、调度登记和加急都走 send_message 同一条宿主投递。
#   有人找不到时一条都不发；发送中某个人失败不影响其他人。每个人有自己的投递键，重复调用不会重发，也不会再次加急。
# 模块用途: 让 agent 用通知机器人给当前用户以外的人发文字通知，可以加急。
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from ..adapter.feishu_people import (
    PERSON_NOT_FOUND,
    Person,
    PersonProblem,
    notify_refusal,
    resolve_people,
)
from ..adapter.feishu_render import MAX_MESSAGE_CHARS
from ..common.cancellation import cancellation_requested
from ..contracts.error_taxonomy import error_contract
from ..conversation.channels import (
    DeliveryContext,
    DeliveryReceipt,
    ReplyEnvelope,
    requested_urgent_kinds,
    urgent_reason_text,
)
from ..conversation.host_actor import requesting_actor
from ..delivery.registry import NOTIFY_CHANNEL
from ..tooling.models import (
    ApprovalPolicy,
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
)
from .channel_message_tool import (
    URGENT_PARAMETER_HELP,
    active_credential_redactions,
    deliver_in_scheduler_scope,
    urgent_parameter_schema,
    urgent_report,
)

if TYPE_CHECKING:
    from ..core import SimpleAgent

TOOL_NAME = "notify_people"


# LLM: 精简目录只留工具描述，所以收件人的写法、一条都不发的规则和加急的限制都写在描述里。
# 函数用途: 返回通知别人的工具说明书。
def build_notify_people_model_spec() -> ToolModelSpec:
    return ToolModelSpec(
        name=TOOL_NAME,
        description=(
            "用通知机器人给当前用户以外的人发一条文字通知；只在用户要求、或任务写明要通知别人时用，发给当前用户自己用 send_message。"
            "people 每项写一个人：姓名、手机号、邮箱，或当前聊天里的人（消息里的 @_user_2，或 channel_messages 返回的 sender_id），最多 50 人。"
            "对方看到的发件人是通知机器人，收件人互相看不到，所以 message 里要写清是谁让通知的、什么事。"
            "有人找不到或有同名时一条都不发，按结果请用户选部门（写成“张三（研发部）”）或给手机号、邮箱，再整批重发。"
            "urgent 给收件人加急：" + URGENT_PARAMETER_HELP
        ),
        input_schema={
            "type": "object",
            "properties": {
                "people": {
                    "type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1, "maxItems": 50,
                    "description": "收件人，每项一个：姓名、手机号、邮箱、@_user_2 或 sender_id。",
                },
                "message": {
                    "type": "string", "minLength": 1, "maxLength": MAX_MESSAGE_CHARS,
                    "description": "通知正文，写清是谁让通知的、什么事。",
                },
                "urgent": urgent_parameter_schema(),
            },
            "required": ["people", "message"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="messaging",
            use_cases=(
                "用户要求通知别人，例如“出问题就通知大叶子和 13812345678”",
                "用户要求给别人发加急、短信提醒或打电话提醒",
            ),
            avoid_when=(
                "发给当前用户自己时用 send_message",
                "用户没有要求通知别人时不要主动通知",
                "用户没有要求加急时不传 urgent",
            ),
            keywords=("通知别人", "通知他", "告诉他", "通知机器人", "转告", "加急", "短信", "打电话", "电话提醒",
                      "notify", "alert", "urgent", "call"),
            examples=(
                '{"tool":"notify_people","people":["大叶子","13800000000"],"message":"王敏让我通知：数据库连不上了，请看一下。"}',
                '{"tool":"notify_people","people":["@_user_2"],"message":"王敏让我通知：线上告警，请马上处理。","urgent":["phone"]}',
            ),
            default_deferred=True, deferred_summary="用通知机器人给别人（姓名、手机号、邮箱或群里 @ 的人）发通知，可加急",
        ),
    )


# LLM: 每个人的发送各自落盘（内容、收件人、每种加急），工具层只负责找人、挡住不该发的，再逐个汇报；不自己重试、不限速等待。
# 类用途: 实现通知别人的执行、可用性和去重。
class NotifyPeopleTool(BaseTool):
    def __init__(self, agent: SimpleAgent):
        self.agent = agent
        self.model_spec = build_notify_people_model_spec()
        self.runtime_policy = ToolRuntimePolicy(
            effect_resolver=EffectResolverPolicy("mutating"),
            # 会打扰别人：确认模式下先问当前用户，自主模式直接执行。
            approval_policy=ApprovalPolicy("mutating"),
            promotes_task=True,
            idempotency_policy=IdempotencyPolicy("business"),
            resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=(NOTIFY_CHANNEL,)),
            input_policy=ToolInputPolicy(internal_parameters=("__run_scope",), personal_parameters=("people",)),
        )

    # LLM: 没配置或当前用户不能用时不给模型看这个工具；群里每一轮按提出请求的人判断。
    # 函数用途: 说明这一轮能不能用通知机器人，不能用时给出管理员看得懂的原因。
    def availability(self) -> ToolAvailability:
        code, reason = notify_refusal(self.agent)
        return ToolAvailability.unavailable(reason, error_code=code) if code else ToolAvailability.ready()

    # LLM: 参数此时还没有校验，按原样编码。它只标明这是同一件事；真正保证不重发、不再响的是每个人自己的投递记录。
    # 函数用途: 生成整次调用的去重键：同一次请求里同样的人、正文和加急。
    def business_idempotency_key(self, params: dict[str, Any]) -> str:
        scope = _request_scope(params)
        return _key(scope, {name: params.get(name) for name in ("people", "message", "urgent")}) if scope else ""

    # LLM: 每个人的消息和每种加急都有自己落盘的记录，重新执行只会补上还没做的部分，不会重发，也不会再打一次电话。
    # 函数用途: 结果不明的调用可以放心再执行一次。
    def reconcile_operation(self, params: dict[str, Any],
                            context: ToolOperationReconciliationContext) -> ToolOperationReconciliation:
        capabilities = self.agent.delivery_service.registry.capabilities_for(NOTIFY_CHANNEL)
        if not (context.idempotency_key and capabilities.provider_idempotency and capabilities.component_receipts):
            return ToolOperationReconciliation(reason="provider_idempotency_unavailable")
        return ToolOperationReconciliation(outcome="safe_to_retry", source_ref=f"channel_delivery:{NOTIFY_CHANNEL}:one_record_per_person")

    # LLM: 能在发送前发现的问题都在第一条消息之前返回：没配置、没权限、有人找不到、委派工作绕过主会话。
    # 函数用途: 找齐收件人后逐个发送，返回每个人的结果。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        code, reason = notify_refusal(self.agent)
        if code:
            return _refused(code, reason)
        message = params["message"].strip()
        if not message:
            return _refused("TOOL_INVALID_ARGUMENTS", "message 不能为空，什么都没有发。")
        found = resolve_people(self.agent, tuple(params["people"]))
        if found.problems:
            return _nobody_told(found.problems)
        if reason := self._answers_the_asker(found.people):
            return _refused("CHANNEL_TARGET_OUT_OF_SCOPE", reason)
        for redaction in active_credential_redactions(self.agent, params["__run_scope"]):
            message = redaction.public_text(message)
        kinds = requested_urgent_kinds(params.get("urgent"))
        return _report([self._tell(person, params, message, kinds) for person in found.people], kinds)

    # LLM: 与 send_message 同一条规则：委派出来的工作把结果交回主会话，由主会话告诉提出请求的人；查不出是不是本人时不发。其他人可以通知。
    # 函数用途: 委派任务的收件人里有提出请求的人时返回拒绝原因，没有时返回空串。
    def _answers_the_asker(self, people: tuple[Person, ...]) -> str:
        from ..conversation.im_delegation_delivery import current_delegated_delivery_task

        actor = requesting_actor(self.agent)
        if current_delegated_delivery_task(self.agent) is None or actor is None or actor.channel != "feishu":
            return ""
        asker = resolve_people(self.agent, (actor.actor_id,))
        if asker.problems:
            return f"这是委派出来的任务，没法确认收件人里有没有提出请求的人，什么都没有发：{asker.problems[0].reason}"
        if asker.people[0].union_id in {person.union_id for person in people}:
            return "收件人里有提出请求的人。委派结果须交回原主会话通知，什么都没有发；去掉这个人后可以通知其他人。"
        return ""

    # LLM: 收件人各有一条宿主投递记录，键里有人、正文、加急和本次请求，与名单里还有谁无关；换名单重来时已经通知过的人不会再收到。
    # 函数用途: 给一个人发送通知并加急，返回他的那一行结果。
    def _tell(self, person: Person, params: dict[str, Any], message: str, kinds: tuple[str, ...]) -> tuple[Person, DeliveryReceipt | str]:
        from ..scheduler.effect_scope import SchedulerEffectRejected

        if cancellation_requested():
            return person, "用户停止了这次操作，没有发给他"
        scope = params["__run_scope"]
        context = DeliveryContext(
            channel=NOTIFY_CHANNEL, target=person.union_id,
            request_id=str(scope.get("request_id") or ""), task_id=str(scope.get("task_id") or scope.get("run_id") or ""),
            idempotency_key=_key(_request_scope(params), [NOTIFY_CHANNEL, person.union_id, message, *kinds]))
        try:
            return person, deliver_in_scheduler_scope(
                self.agent, self.agent.delivery_service, context, ReplyEnvelope(content=message, urgent=kinds))
        except SchedulerEffectRejected:
            return person, "原监控已停止或来源不可核验，没有发给他"


# 函数用途: 取得宿主给出的本次请求编号，同一次请求里的重复调用才算重复。
def _request_scope(params: dict[str, Any]) -> str:
    scope = params["__run_scope"]
    return str(scope.get("request_id") or scope.get("run_id") or "")


def _key(request_scope: str, content: object) -> str:
    encoded = json.dumps([request_scope, content], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{TOOL_NAME}:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


# 函数用途: 报告什么都没有发以及原因；有人找不到时，problems 里逐个写明是谁、为什么。
def _refused(code: str, reason: str, problems: tuple[PersonProblem, ...] = ()) -> ToolHandlerOutcome:
    people = {"problems": [{"person": problem.label, "reason": problem.reason} for problem in problems]} if problems else {}
    return ToolHandlerOutcome(TOOL_NAME, False, json.dumps({"ok": False, "error": reason, **people}, ensure_ascii=False),
                              error_code=code, effect_outcome="not_started", effect_source_ref="notify_people_preflight")


# LLM: 宁可让用户先补一个号码，也不发半份通知；每个问题都列出来，一次补齐。
# 函数用途: 报告哪些人找不到、为什么、该给什么，这时一条都没有发。
def _nobody_told(problems: tuple[PersonProblem, ...]) -> ToolHandlerOutcome:
    codes = {problem.reason_code for problem in problems}
    code = PERSON_NOT_FOUND if PERSON_NOT_FOUND in codes else problems[0].reason_code
    return _refused(code, f"有 {len(problems)} 人没能找到，所以一条都没有发", problems)


# LLM: 只要发给了一个人就算成功，没发到的人逐个写原因；一个都没发到时，确定没发出去和没有答复分开，后者不能当成没发。
# 函数用途: 把每个人的回执汇总成一张表。
def _report(results: list[tuple[Person, DeliveryReceipt | str]], kinds: tuple[str, ...]) -> ToolHandlerOutcome:
    rows, steps, codes = [], {}, []
    for person, receipt in results:
        if isinstance(receipt, str):
            rows.append({"person": person.label, "status": "not_sent", "reason": receipt})
            codes.append("CHANNEL_SEND_FAILED")
            continue
        status, reason = _message_result(receipt)
        row = {"person": person.label, "status": status, **({"reason": reason} if reason else {})}
        if status != "sent":
            codes.append(receipt.error_code or "CHANNEL_SEND_FAILED")
        if kinds:
            row["urgent"], next_steps = urgent_report(kinds, receipt.urgent)
            steps.update(dict.fromkeys(next_steps))
        rows.append(row)
    statuses = [row["status"] for row in rows]
    counts = [(statuses.count(name), text) for name, text in _STATUS_TEXT]
    payload = {"ok": "sent" in statuses, "summary": f"共 {len(rows)} 人：" + "，".join(f"{count} 人{text}" for count, text in counts if count),
               "people": rows, **({"next_steps": list(steps)} if steps else {})}
    output = json.dumps(payload, ensure_ascii=False)
    if payload["ok"]:
        return ToolHandlerOutcome(TOOL_NAME, True, output)
    return ToolHandlerOutcome(TOOL_NAME, False, output, error_code=codes[0],
                              effect_outcome="unknown" if "unknown" in statuses else "not_started",
                              effect_source_ref="notify_people_delivery")


# 飞书答复成功只说明它收下了这条消息，不知道对方看没看，所以说“已发出”。
_STATUS_TEXT = (("sent", "已发出"), ("not_sent", "没有发出去"), ("unknown", "没有得到飞书的答复"))


# LLM: 确定没发出去只看宿主给出的 not_started 或发送前拒绝；其余失败都可能已经送到，不说成失败，也不自动再发。
# 函数用途: 判断一个人的消息是发出去了、没发出去还是没有答复，后两种附上原因。
def _message_result(receipt: DeliveryReceipt) -> tuple[str, str]:
    if receipt.delivery_status == "sent":
        return "sent", ""
    if receipt.effect_outcome == "not_started" or receipt.delivery_status in ("rejected", "unavailable", "suppressed"):
        return "not_sent", (urgent_reason_text(receipt.provider_code) if receipt.error_code == "CHANNEL_RECIPIENT_REJECTED"
                            else error_contract(receipt.error_code).recovery_hint)
    return "unknown", "可能已经收到，不会自动重发"


__all__ = ["NotifyPeopleTool", "build_notify_people_model_spec"]
