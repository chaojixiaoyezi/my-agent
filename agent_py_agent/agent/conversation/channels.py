# LLM: 本模块定义通道投递、用户可见投影和本地 transcript 路由常量；调用方不得从正文猜路由或授权。
# 模块用途: 为 Gateway、CLI 和消息出口提供统一通道身份、带宿主归属的附件引用与安全正文投影；字节冻结属于 delivery。

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Protocol

from ..contracts.local_channel import (
    LOCAL_AGENT_USER_ID as LOCAL_AGENT_USER_ID,
)
from ..contracts.local_channel import (
    LOCAL_CHAT_CHANNEL as LOCAL_CHAT_CHANNEL,
)
from ..contracts.local_channel import (
    LOCAL_CHAT_SOURCE as LOCAL_CHAT_SOURCE,
)
from ..contracts.local_channel import (
    supports_transcript_delivery as supports_transcript_delivery,
)
from .user_visible_text import sanitize_user_visible_text

# 内置默认支持"主动外呼"的通道。纯路由 helper 和 FakeDeliveryService 用它保持历史默认；生产
# DeliveryService 以 registry capabilities 为权威，因此新增 IM 通过注册 proactive 能力扩展，不改此常量。
# internal/chat/gateway-cli 没有主动能力，不会外发。
PROACTIVE_PUSH_CHANNELS = frozenset({"feishu"})


# LLM: 本机私有交互通道＝"交付正文就是给这台机器的 owner 自己看的"，文件也都在他自己盘上。
# 这些通道必须保留可用绝对路径：用户要的是能直接粘到终端/Finder 的路径，砍成 basename 等于
# 把模型的正确答案改成看起来错的（2026-09-11 真机：用户连问三次"要 / 开头的绝对路径"，界面
# 始终显示 `src/`，因为出口把 `/Users/.../src/` 变成了最后一段）。外部通道（IM 等）与未知
# 通道继续按 basename 脱敏，避免把宿主目录拓扑发给别人；判定只看通道事实，不看正文。
# 常量用途: 声明保留宿主绝对路径的本机私有通道集合。
LOCAL_PRIVATE_CHANNELS = frozenset(
    {"local", "cli", "terminal", "chat", "tui", "gateway-cli"}
)


# 对外通道把宿主绝对路径收成最后一段后，附在整条消息末尾的统一说明；脱敏规则本身不开例外。
HOST_PATH_REDACTION_NOTE = "（路径只显示最后一段，完整路径请在本机 TUI 查看。）"


# LLM: 展示例外只消费服务端冻结的布尔事实，不改变通道路由或其它净化规则。
# 函数用途: 按通道及请求展示权限投影路径，片段不附说明。
def project_host_paths_for_channel(text: object, channel: object, *, preserve_host_paths: bool = False) -> str:
    return project_host_paths_report(text, channel, preserve_host_paths=preserve_host_paths)[0]


# LLM: 仅本机私有通道或具备全用户能力的非IM、非群查看者保留路径；不检查正文或用户名，不访问认证服务。
# 函数用途: 根据当前查看者的结构化权限决定是否展示宿主完整路径。
def host_paths_visible_to_viewer(channel: object, *, can_access_all_users: bool, chat_type: object = '') -> bool:
    normalized = str(channel or '').strip().lower()
    return (normalized in LOCAL_PRIVATE_CHANNELS
            or (can_access_all_users is True and normalized not in PROACTIVE_PUSH_CHANNELS
                and str(chat_type or '').strip().lower() != 'group'))


# LLM: 与 project_host_paths_for_channel 同一规则，额外返回本次替换了几处宿主绝对路径（结构化事实，不读正文语义）；
#   本机私有通道不替换，计数为 0。
# 函数用途: 投影路径并报告这次是否真的替换过路径。
def project_host_paths_report(text: object, channel: object, *, preserve_host_paths: bool = False) -> tuple[str, int]:
    if preserve_host_paths or str(channel or "").strip().lower() in LOCAL_PRIVATE_CHANNELS:
        return str(text or ""), 0
    return _HOST_ABSOLUTE_PATH_RE.subn(_host_path_basename, str(text or ""))


# LLM: 只给“整条消息”的出口用（投递服务、请求历史的最终正文、消息工具的投递记录）；摘要片段与逐行进度仍用
#   project_host_paths_for_channel，免得一条消息里出现多次说明。是否附说明只看本次替换计数；已投影过的正文里不再有
#   宿主绝对路径、说明本身也不含路径，所以同一条消息再经一次出口时计数为 0，说明只会出现一次。
# 函数用途: 对外通道脱敏了宿主绝对路径时，在消息末尾统一附一句说明。
def project_message_paths_for_channel(text: object, channel: object, *, preserve_host_paths: bool = False) -> str:
    projected, replaced = project_host_paths_report(text, channel, preserve_host_paths=preserve_host_paths)
    return f"{projected.rstrip()}\n\n{HOST_PATH_REDACTION_NOTE}" if replaced else projected


# 内部交付/运行信号前缀:这些是出口门/调度用的结构化标记,不是给用户看的正文。
# 真实投递服务(delivery.service)据此拦截"以记号开头"的整条回复;
# 用户投影据此压制整条内部运行信号。
INTERNAL_SIGNAL_PREFIXES = ("[RUN_", "[SUBAGENT_")
_HOST_ABSOLUTE_PATH_RE = re.compile(
    r"(?P<path>"
    r"(?<![\w.~+\-/\\])/(?!/)[^/\s'\"`<>()（）\[\]{}，。；;、]+"
    r"(?:/[^/\s'\"`<>()（）\[\]{}，。；;、]+)+"
    r"|(?<![\w/\\])~[\\/][^\s'\"`<>()（）\[\]{}，。；;、]+"
    r"|(?<![\w/\\])[A-Za-z]:[\\/][^\s'\"`<>()（）\[\]{}，。；;、]+"
    r")"
)

# LLM: 只有原宿主group标志选择群运输；逻辑topic保留在actor/source，运输地址只经protocol严格parser投影basechat，不从前缀猜群。
# 函数用途: 为原授权绑定选择实际群或人工收件人，不把内部话题键当供应商receive_id，不发请求。
def binding_delivery_target(channel: str, actor_id: str, conversation_id: str, *, group: bool = False) -> str:
    if channel == 'feishu':
        if group:
            from ..adapter.protocol import parse_feishu_conversation_address

            return parse_feishu_conversation_address(conversation_id)[0]
        return actor_id
    return actor_id or conversation_id


def leads_with_internal_signal(content: str) -> bool:
    return str(content or "").lstrip().startswith(INTERNAL_SIGNAL_PREFIXES)


# LLM: 用户回复投影只负责净化正文并压制内部协议；产物引用由结构化工具记录单独携带。
# 类用途: 保存一条可以发给用户的正文，以及仅供后续机器复用的产物引用。
@dataclass(frozen=True)
class UserReplyProjection:
    content: str
    artifacts: tuple[dict[str, object], ...] = ()
    internal_signal: bool = False
    projection_status: str = "plain_text"

    # LLM: 序列化结果会进入网关响应和会话 metadata，artifacts 仍属本机可信结构化事实。
    # 函数用途: 把投影转成能写入 JSON 的字典。
    def to_dict(self) -> dict[str, object]:
        return {
            "content": self.content,
            "artifacts": [dict(item) for item in self.artifacts],
            "internal_signal": self.internal_signal,
            "projection_status": self.projection_status,
        }


# LLM: 通道附件必须来自当前宿主 owner/registry 校验；owner_root 不能从模型/外部JSON取，载体自身不授予身份或已读内容。
# 类用途: 描述一个准备通过聊天通道发送的已登记文件。
@dataclass(frozen=True)
class ChannelAttachment:
    artifact_id: str
    path: str
    name: str = ""
    kind: str = "file"
    sha256: str = ""
    size_bytes: int = 0
    owner_root: str = ''


# LLM: 所有用户通道在路径投影、裁剪与投递前共用凭据/协议净化；不从正文产生路由或授权。
# 函数用途: 遮蔽回复中的标注凭据并移除内部协议，防止模型复述聊天明文进入群或最终消息。
def project_user_reply(content: str, *, finalized: bool = False) -> UserReplyProjection:
    from ..common.log_redaction import redact_sensitive_output_text

    redaction_events = []
    text = redact_sensitive_output_text(str(content or ""), redacted_marker="[REDACTED]", redact_assignment_labels=True,
                                 redaction_events=redaction_events)
    if not leads_with_internal_signal(text):
        projection = _plain_user_reply_projection(text)
        if finalized and not projection.internal_signal and any(
                event.get('hidden_through') == 'end_of_text' for event in redaction_events):
            # 只有宿主终态入口解释已隐藏的范围；流式暂未闭合时不提前给永久诊断，也不恢复秘密尾文。
            projection = replace(projection, content=projection.content +
                "\n\n（凭据引号未闭合，已隐藏敏感参数至本段末尾。请将命令片段补全后重新输出后续内容。）",
                projection_status="credential_argument_unclosed")
        return projection
    return UserReplyProjection(
        content="",
        internal_signal=True,
        projection_status="internal_status",
    )


def _plain_user_reply_projection(text: str) -> UserReplyProjection:
    """Remove executed text-tool envelopes before content reaches any IM."""
    if not text:
        return UserReplyProjection(content="")
    sanitization = sanitize_user_visible_text(text)
    if sanitization.removed_protocol:
        # 剥离协议后仍有正文 → 可交付给用户(与 natural_user_reply 的
        # 接受语义一致,否则 M2.7 表达轮回执带 [TOOL_CALL] 块会整条
        # USER_REPLY_UNAVAILABLE,用户收不到任何回复);剥离后为空才是纯内部信号。
        return UserReplyProjection(
            content=sanitization.content,
            internal_signal=not sanitization.content,
            projection_status=(
                "internal_protocol_removed" if sanitization.content else "tool_envelope_removed"
            ),
        )
    return UserReplyProjection(content=sanitization.content)


def redact_host_absolute_paths(text: str) -> str:
    """Remove server topology at external channel boundaries, preserving relative refs."""
    return _HOST_ABSOLUTE_PATH_RE.sub(_host_path_basename, str(text or ""))


def _host_path_basename(match: re.Match[str]) -> str:
    raw = match.group("path").replace("\\", "/").rstrip("/")
    return raw.rsplit("/", 1)[-1] or "文件"


# LLM: 标识遮蔽只消费调用方从可信 request/thread/delivery 结构中传入的精确值；不得扫描正文猜
#   哪一段“看起来像 ID”，也不得把模型文字作为新的遮蔽规则。本机私有通道保留文件路径，
#   路径里包含 owner/request 值不代表路径本身是内部标识；该展示例外不改变任何访问权限。
# 函数用途: 替换正文里的内部编号，但不把给本机用户复制的路径改成“当前空间”等不可用目录。
def redact_structured_identifiers(
    text: str,
    identifiers: Iterable[tuple[object, str]],
    *,
    channel: object = "",
    preserve_host_paths: bool = False,
) -> str:
    projected = str(text or "")
    replacements: dict[str, str] = {}
    for raw_value, public_label in identifiers:
        value = str(raw_value or "").strip()
        # 短词很可能是普通正文（例如用户名、项目名或数字）；内部路由标识均应使用足够长的稳定值。
        if len(value) < 8:
            continue
        replacements.setdefault(value, str(public_label or "当前对象"))
    for value in sorted(replacements, key=len, reverse=True):
        if preserve_host_paths or str(channel or "").strip().lower() in LOCAL_PRIVATE_CHANNELS:
            # 完整路径先匹配并原样保留；相对路径中的精确目录段也不替换。
            pattern = _HOST_ABSOLUTE_PATH_RE.pattern + rf"|(?<![/\\])(?P<identifier>{re.escape(value)})(?![/\\])"
            projected = re.sub(pattern, lambda match: replacements[value]
                               if match.group("identifier") is not None else match.group(0), projected)
        else:
            projected = projected.replace(value, replacements[value])
    return projected


# LLM: DeliveryContext 是主动/回复投递的唯一可信路由，出口遮蔽只能从这里取值，不能从正文反推收件人。
#   完整路径展示只读上下文上宿主冻结的 preserve_host_paths（S12），缺省或非 True 都按 basename 规则处理。
# 函数用途: 去掉正文复述的内部路由编号；本机私有回复和冻结完整路径的回复仍保留含这些编号的可复制文件路径。
def redact_delivery_context_identifiers(text: str, context: DeliveryContext) -> str:
    return redact_structured_identifiers(
        text,
        (
            (context.target, "当前会话"),
            (context.conversation_id, "当前会话"),
            (context.reply_to, "当前消息"),
            (context.progress_handle, "当前进度"),
            (context.request_id, "当前请求"),
            (context.thread_id, "当前会话"),
            (context.task_id, "当前任务"),
        ),
        channel=context.channel,
        preserve_host_paths=getattr(context, "preserve_host_paths", False) is True,
    )


class DeliveryReplyPolicy(str, Enum):
    """空值沿旧行为；reference 保留引用回复，thread 仅在提供方边界映射话题开关。"""

    INHERIT = ""
    REFERENCE = "reference"
    THREAD = "thread"


# LLM: 投递上下文只由入站适配器、owner 配置或会话绑定构造；模型输出不得覆盖 channel/target/reply_to。
# 类用途: 保存一次回复要送往哪里的可信路由，以及回复原消息所需的通道上下文。
@dataclass(frozen=True)
class DeliveryContext:
    channel: str
    target: str
    mode: str = "proactive"
    conversation_id: str = ""
    reply_to: str = ""
    progress_handle: str = ""
    request_id: str = ""
    thread_id: str = ""
    task_id: str = ""
    # 外部 provider 原生去重只接收程序生成的稳定键；ReplyEnvelope/模型参数不能覆盖。
    idempotency_key: str = ""
    # 空策略沿旧引用回复；只有 provider 边界将 thread 策略映射成 reply_in_thread。
    reply_policy: str = field(default="", kw_only=True)
    provider_thread_id: str = field(default="", kw_only=True)
    root_id: str = field(default="", kw_only=True)
    parent_id: str = field(default="", kw_only=True)
    target_turn_id: str = field(default="", kw_only=True)
    # 只由宿主按本次外发所属请求/投递的冻结 host_path_display=full 设置（S12 管理员私聊）；缺省按通道收敛为 basename，
    # 凭据遮蔽不受影响。模型参数和正文不能设置它。
    preserve_host_paths: bool = field(default=False, kw_only=True)
    # 仅由能持久保存拒收事实并在绑定变化后恢复的宿主启用，普通发送仍按原键续收。
    hold_recipient_rejection: bool = field(default=False, kw_only=True)


# 加急方式：应用内、短信、电话。元组顺序就是调用顺序，由轻到重。
URGENT_KINDS = ("app", "sms", "phone")


# LLM: 去重键和进度卡片在参数校验之前就要用，写错类型的先当作没有，随后由校验拒绝，不会真的发出去。
# 函数用途: 从工具参数里取出要的加急方式，去重并按固定顺序排好；没有加急时为空。
def requested_urgent_kinds(value: object) -> tuple[str, ...]:
    return tuple(kind for kind in URGENT_KINDS if kind in value) if isinstance(value, list) else ()


# 提供方拒绝加急时给用户看的原因；没列出的码只报数字，不猜原因。
_URGENT_REASONS = {
    230001: "收件人无效",
    230002: "机器人不在这个群里",
    230006: "飞书应用没有开启机器人能力",
    230012: "只能加急机器人自己发的消息",
    230013: "对方不在机器人的可用范围内，或已离职",
    230023: "对方未读的加急消息已超过 200 条",
    230024: "公司的加急额度用完了",
    230027: "飞书应用没有开通这种加急的权限，或这是外部群",
    230052: "飞书不允许加急这条消息",
    230098: "这条消息被折叠了，不能加急",
    230110: "消息已被删除",
    232009: "群已解散",
    99991400: "飞书限流，这次没有打出去，可以稍后再加急",
    99991672: "飞书应用没有开通这种加急的权限",
}


# 函数用途: 把提供方的加急拒绝码写成一句人话。
def urgent_reason_text(code: int | None) -> str:
    return _URGENT_REASONS.get(code) or (f"飞书返回错误码 {code}" if code is not None else "飞书没有答复")


# LLM: 加急没有提供方幂等键，同一条消息每种方式最多调用一次；unknown 表示已调用但没有答复，永不重复。
# 类用途: 记录一条已发消息的一种加急方式的结果，不影响消息本身是否送达。
@dataclass(frozen=True)
class UrgentOutcome:
    kind: str
    status: str  # confirmed / rejected / unknown / unsupported / not_sent
    provider_code: int | None = None
    reason: str = ""
    invalid_people: tuple[str, ...] = ()


# 加急方式给人看的叫法和动词；工具结果、任务记录和说明书用同一套词。
_URGENT_WORDS = {"app": ("应用内加急", "发"), "sms": ("短信加急", "发"), "phone": ("电话加急", "打")}


# 函数用途: 列出加急方式的叫法，例如“短信加急、电话加急”。
def urgent_names(kinds) -> str:
    return "、".join(_URGENT_WORDS[kind][0] for kind in kinds)


# 函数用途: 把一种加急方式的结果写成一句中文，工具结果和任务运行记录共用；不含收件人编号。
def urgent_outcome_text(outcome: UrgentOutcome) -> str:
    name, verb = _URGENT_WORDS[outcome.kind]
    if outcome.status == "confirmed":
        missed = f"，其中 {len(outcome.invalid_people)} 人没提醒到" if outcome.invalid_people else ""
        return f"{name}已{verb}出{missed}"
    if outcome.status == "unknown":
        return f"{name}没有得到答复，可能已经提醒过对方，不会再重复"
    if outcome.status == "not_sent":
        reason = "消息没有送达"
    elif outcome.status == "unsupported":
        reason = "这个通道不支持"
    else:
        reason = outcome.reason or urgent_reason_text(outcome.provider_code)
    return f"{name}没{verb}出去：{reason}"


# LLM: 回复信封只描述用户可见正文与已校验附件，不携带收件人；路由权威必须留在 DeliveryContext。
# 类用途: 用一个通道无关的结构承载普通最终回复、主动消息和附件。
@dataclass(frozen=True)
class ReplyEnvelope:
    content: str = ""
    attachments: tuple[ChannelAttachment, ...] = ()
    format: str = "markdown"
    # 由工具结果、观察事件或任务账本提供的逻辑引用；DeliveryService 只搬运，不从正文提取。
    evidence_refs: tuple[str, ...] = ()
    # 消息送达后再加急的方式（URGENT_KINDS 的子集）；只由工具参数或任务设置给出，不从正文推断。
    urgent: tuple[str, ...] = ()
    # 群消息里要加急的人（提供方用户编号）；私聊留空，就是收件人本人。
    urgent_people: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComponentDeliveryReceipt:
    """一个稳定消息组件的提供方事实；上传成功不代表消息已送达。"""

    component_id: str
    message_key: str
    first_dispatch_at: float | None = None
    phase: str = ""
    effect_outcome: str = "unknown"
    upload_ref: str | None = None
    provider_message_id: str | None = None
    provider_code: str | int | None = None
    payload_sha256: str = ""


# LLM: 投递回执同时记录正文与结构化附件 ID，不能把附件路径拼回 content。
# 类用途: 描述一次通道投递的可审计结果。
@dataclass(frozen=True)
class DeliveryReceipt:
    channel: str
    target: str
    content: str
    thread_id: str = ""
    task_id: str = ""
    delivery_status: str = "recorded"
    error_code: str = ""
    attachment_ids: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    receipt_id: str = ""
    component_receipts: tuple[ComponentDeliveryReceipt, ...] = field(default=(), kw_only=True)
    phase: str = field(default="", kw_only=True)
    effect_outcome: str = field(default="", kw_only=True)
    provider_code: str | int | None = field(default=None, kw_only=True)
    urgent: tuple[UrgentOutcome, ...] = field(default=(), kw_only=True)


# LLM: 后台会话运行时只依赖这一最小投递协议，不能反向依赖网关或某个 provider 实现。
# 类用途: 约束真实与 fake 投递服务都提供相同的 typed deliver 方法。
class DeliveryServiceProtocol(Protocol):
    # LLM: 实现必须把 context 当可信路由、envelope 当无目标内容，不能从正文反推收件人。
    # 函数用途: 投递一份回复信封并返回结构化回执。
    def deliver(self, context: DeliveryContext, envelope: ReplyEnvelope) -> DeliveryReceipt: ...

    # LLM: 后台路由只读取 registry 的结构化 proactive 能力，不从通道名或模型文字猜测。
    # 函数用途: 判断某通道是否允许主动外呼。
    def supports_proactive(self, channel: str) -> bool: ...

    # LLM: transcript 能力和 provider 主动外呼是两种不同的结构化交付方式。
    # 函数用途: 判断某通道是否以权威会话追加作为用户可见交付提交。
    def supports_transcript(self, channel: str) -> bool: ...


# LLM: target validator 只能返回结构化判断；provider HTTP 错误或自然语言说明不能替代此前置事实。
# 类用途: 描述一个通道目标是否符合其声明的地址类型。
@dataclass(frozen=True)
class ChannelTargetDecision:
    allowed: bool
    channel: str
    target_kind: str
    error_code: str = ""


# LLM: 测试 adapter 只记录统一投递回执，不模拟 provider 私有协议。
# 类用途: 为 conversation 运行时测试保存某个通道收到的投递。
@dataclass
class FakeDeliveryAdapter:
    channel: str
    sent_messages: list[DeliveryReceipt] = field(default_factory=list)

    # LLM: fake 只接受拆分后的可信上下文和回复信封，保持与真实 DeliveryService 的边界一致。
    # 函数用途: 记录一条测试投递并返回成功回执。
    def deliver(self, context: DeliveryContext, envelope: ReplyEnvelope) -> DeliveryReceipt:
        message = DeliveryReceipt(
            channel=context.channel,
            target=context.target,
            content=envelope.content,
            thread_id=context.thread_id,
            task_id=context.task_id,
            delivery_status="sent",
            attachment_ids=tuple(item.artifact_id for item in envelope.attachments),
            evidence_refs=tuple(envelope.evidence_refs),
            receipt_id=(
                str(context.idempotency_key or context.request_id or "").strip()
                or f"fake-receipt-{len(self.sent_messages) + 1}"
            ),
        )
        self.sent_messages.append(message)
        return message


# LLM: conversation 测试替身必须实现真实服务同名的 deliver(context, envelope)，避免测试维护旧出口。
# 类用途: 按通道保存 fake adapter，并为后台运行时提供无外部副作用的统一投递服务。
class FakeDeliveryService:
    # LLM: 每个 fake 服务独立保存记录，测试之间不能共享可变发送状态。
    # 函数用途: 创建空的测试投递服务。
    def __init__(self) -> None:
        self._adapters: dict[str, FakeDeliveryAdapter] = {}

    # LLM: fake adapter 以规范化通道名为键，空通道统一记作 internal。
    # 函数用途: 取得或创建某个测试通道的记录器。
    def adapter(self, channel: str) -> FakeDeliveryAdapter:
        key = str(channel or "internal")
        adapter = self._adapters.get(key)
        if adapter is None:
            adapter = FakeDeliveryAdapter(key)
            self._adapters[key] = adapter
        return adapter

    # LLM: fake 与真实服务必须共享同一个 typed 方法，不能重新引入混合路由和正文的 request。
    # 函数用途: 把测试回复交给对应 fake adapter 记录。
    def deliver(self, context: DeliveryContext, envelope: ReplyEnvelope) -> DeliveryReceipt:
        return self.adapter(context.channel).deliver(context, envelope)

    # LLM: fake 的主动通道名单与内置生产默认保持一致，测试可验证路由但不会真的外发。
    # 函数用途: 判断测试通道是否支持主动投递。
    def supports_proactive(self, channel: str) -> bool:
        return str(channel or "").strip().lower() in PROACTIVE_PUSH_CHANNELS

    # LLM: fake 与生产服务共用同一本地 transcript 能力声明，防止测试只覆盖
    # 伪造成功的 provider 回执而遗漏 CLI 真实路径。
    # 函数用途: 返回测试通道是否由权威会话库直接交付。
    def supports_transcript(self, channel: str) -> bool:
        return supports_transcript_delivery(channel)


__all__ = [
    "INTERNAL_SIGNAL_PREFIXES",
    "PROACTIVE_PUSH_CHANNELS",
    "ChannelAttachment",
    "ComponentDeliveryReceipt",
    "ChannelTargetDecision",
    "DeliveryContext",
    "DeliveryReplyPolicy",
    "DeliveryReceipt",
    "DeliveryServiceProtocol",
    "FakeDeliveryAdapter",
    "FakeDeliveryService",
    "ReplyEnvelope",
    "URGENT_KINDS",
    "UrgentOutcome",
    "urgent_names",
    "urgent_outcome_text",
    "urgent_reason_text",
    "LOCAL_PRIVATE_CHANNELS",
    "UserReplyProjection",
    "leads_with_internal_signal",
    "supports_transcript_delivery",
    "project_user_reply",
    "project_host_paths_for_channel",
    "thread_channel",
    "redact_host_absolute_paths",
    "HOST_PATH_REDACTION_NOTE",
    "project_host_paths_report",
    "project_message_paths_for_channel",
    "requested_urgent_kinds",
]


# LLM: 通道身份是会话库里的结构化事实；缺失或读失败一律返回空串，由调用方按外部通道 fail-closed。
# 函数用途: 从会话库读取某条线程登记的通道，供出口决定宿主路径展示策略。
def thread_channel(store: object, thread_id: object) -> str:
    tid = str(thread_id or "").strip()
    if store is None or not tid:
        return ""
    try:
        thread = store.tasks.thread_for(tid)
    except Exception:
        return ""
    return str(getattr(thread, "channel", "") or "").strip().lower()
