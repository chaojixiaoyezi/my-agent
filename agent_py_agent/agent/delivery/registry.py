from __future__ import annotations

"""LLM: 适配器注册表是 provider 到 adapter 的唯一解析入口；禁止在发送服务里硬编码 channel if/else。

模块用途: 注册IM adapter、真实运输健康、冻结字节能力与原文件上限；未知附件不回落路径重读，健康不新增发送门或状态账。
"""

import logging
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..conversation.channels import URGENT_KINDS, ChannelTargetDecision, DeliveryContext

_LOGGER = logging.getLogger(__name__)
# 通知机器人的出站通道名：另一个对更多人开放的飞书机器人，只发不收，配好凭据才注册。
NOTIFY_CHANNEL = "feishu_notify"
# 只发不收的通道：没有入站连接，不归适配器进程管，也不会成为会话、定时任务或 send_message 的目标。
OUTBOUND_ONLY = "outbound_adapter"
# 通知机器人自己的应用凭据，两项都填才启用；它们不代表接入了 IM。
NOTIFY_CREDENTIAL_FIELDS = ("feishu_notify_app_id", "feishu_notify_app_secret")
AdapterFactory = Callable[[], Any | None]
TargetValidator = Callable[[str, object], ChannelTargetDecision]
RuntimeHealthProvider = Callable[[], Mapping[str, object]]


@dataclass(frozen=True)
class ChannelStopResult:
    status: str
    generation_ref: str = ''
    reason_code: str = ''


@dataclass(frozen=True)
class ComponentReceipt:
    component_id: str
    message_key: str
    first_dispatch_at: float | None = None
    phase: str = 'accepted'
    effect_outcome: str = 'not_started'
    upload_ref: str | None = None
    provider_message_id: str | None = None
    provider_code: int | None = None
    payload_sha256: str = ''

    def __bool__(self) -> bool:
        return self.phase == 'send_confirmed' and self.effect_outcome == 'confirmed'


# LLM: 普通回复、进度和工具续收共用每个组件的首次发送时间；旧记录缺事实不重发。
# 函数用途: 只读核对提供方原生幂等窗口，不使用上传开始或 handler 开始时间替代。
def provider_replay_allowed(provider, receipt: Mapping | ComponentReceipt, *, now: float | None = None) -> bool:
    enabled = getattr(provider, 'provider_idempotent_delivery', getattr(provider, 'provider_idempotency', False))
    if enabled is not True:
        return False
    key = receipt.message_key if isinstance(receipt, ComponentReceipt) else receipt.get('message_key')
    if not isinstance(key, str) or not key.strip():
        return False
    value = receipt.first_dispatch_at if isinstance(receipt, ComponentReceipt) else receipt.get('first_dispatch_at')
    if type(value) not in {int, float}:
        return False
    window = float(getattr(provider, 'provider_idempotency_window_seconds', 0) or 0)
    elapsed = (time.time() if now is None else now) - value
    return elapsed >= 0 and (window <= 0 or elapsed < window)


class ComponentDeliveryState:
    """原 delivery/operation 记录的一次内存工作视图；每次变更先经宿主 sink 落原账。"""

    def __init__(self, receipts=(), *, persist=None, require_current=None, reply_policy: str = ''):
        self.receipts = {item.component_id: item for item in (
            value if isinstance(value, ComponentReceipt) else ComponentReceipt(**value) for value in receipts)}
        self.persist = persist
        self.require_current = require_current
        self.reply_policy = reply_policy

    def snapshot(self) -> tuple[dict, ...]:
        return tuple(asdict(item) for item in self.receipts.values())

    def save(self, receipt: ComponentReceipt) -> ComponentReceipt:
        updated = {**self.receipts, receipt.component_id: receipt}
        if self.persist is not None:
            self.persist(tuple(asdict(item) for item in updated.values()))
        self.receipts = updated
        return receipt

    def ensure(self, component_id: str, message_key: str, payload_sha256: str) -> ComponentReceipt:
        current = self.receipts.get(component_id)
        if current is not None:
            if current.message_key != message_key or current.payload_sha256 != payload_sha256:
                raise ValueError('CHANNEL_SEND_FAILED')
            return current
        return self.save(ComponentReceipt(component_id, message_key, payload_sha256=payload_sha256))

    def before_send(self, receipt: ComponentReceipt, provider) -> ComponentReceipt | None:
        if receipt:
            return None
        if receipt.first_dispatch_at is not None or receipt.phase == 'unknown':
            if not provider_replay_allowed(provider, receipt):
                self.save(replace(receipt, phase='unknown', effect_outcome='unknown'))
                return None
        return self.save(replace(receipt, first_dispatch_at=(
            time.time() if receipt.first_dispatch_at is None else receipt.first_dispatch_at),
            phase='unknown', effect_outcome='unknown'))

    def finish(self, receipt: ComponentReceipt, result: dict) -> ComponentReceipt:
        code = result.get('code') if type(result.get('code')) is int else None
        data = result.get('data') if isinstance(result.get('data'), dict) else {}
        return self.save(replace(receipt,
            phase='send_confirmed' if code == 0 else 'retryable_failed' if code is not None else 'unknown',
            effect_outcome='confirmed' if code == 0 else 'not_started' if code is not None else 'unknown',
            provider_message_id=str(data.get('message_id') or '') or None, provider_code=code))


_COMPONENT_DELIVERY: ContextVar[ComponentDeliveryState | None] = ContextVar('channel_component_delivery', default=None)


def current_component_delivery() -> ComponentDeliveryState | None:
    return _COMPONENT_DELIVERY.get()


@contextmanager
def component_delivery_scope(state: ComponentDeliveryState):
    token = _COMPONENT_DELIVERY.set(state)
    try:
        yield state
    finally:
        _COMPONENT_DELIVERY.reset(token)


# LLM: 能力来自 adapter 注册事实，不让模型根据自然语言或方法名猜通道是否支持主动推送和附件。
# 类用途: 描述一个通道 adapter 可由统一投递服务调用的原生能力。
@dataclass(frozen=True)
class ChannelCapabilities:
    text: bool = True
    reply: bool = True
    proactive: bool = False
    files: bool = False
    images: bool = False
    # LLM: 该标志只表示 provider 会按同一投递键折叠重复请求，不能从 adapter 名称或模型正文推断。
    # 字段用途: 允许统一副作用账本在未知终态后安全重放同一逻辑消息。
    provider_idempotency: bool = False
    # 显式原生能力；进度创建返回 message_id，后续编辑该条，不从方法名猜支持。
    edit_progress: bool = False
    control_cards: bool = False
    frozen_attachment_content: bool = False
    max_file_bytes: int = 0
    max_image_bytes: int = 0
    provider_idempotency_window_seconds: float = field(default=0.0, kw_only=True)
    component_receipts: bool = field(default=False, kw_only=True)
    reply_policy: bool = field(default=False, kw_only=True)
    # 本通道能做的加急方式（channels.URGENT_KINDS 的子集）；空表示不支持加急。
    urgent: tuple[str, ...] = field(default=(), kw_only=True)


# LLM: health 是 adapter 生命周期/探针写入的结构化事实；configured、binding 不能隐式升级它。
# 类用途: 保存一个通道最近一次健康判断及其时间和稳定错误码。
@dataclass(frozen=True)
class ChannelHealth:
    state: str = "not_probed"
    checked_at: str = ""
    error_code: str = ""


# LLM: 该快照是能力自述与 doctor 的统一只读投影，不含凭据或真实收件人 ID。
# 类用途: 描述一个已注册通道的安装、配置、健康、当前绑定和原生投递能力。
@dataclass(frozen=True)
class ChannelRuntimeSnapshot:
    name: str
    support: str
    installed: bool
    configured: bool | None
    health: ChannelHealth
    current_bound: bool
    binding_target_kind: str
    binding_error_code: str
    capabilities: ChannelCapabilities
    state: str
    ready: bool

    # LLM: 序列化必须保留四层事实并只展开不可变能力值，禁止输出 target 或 secret。
    # 函数用途: 生成可安全提供给模型和状态接口的字典。
    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "support": self.support,
            "installed": self.installed,
            "configured": self.configured,
            "health": asdict(self.health),
            "service_health": asdict(self.health),
            "binding_scope": "current_delivery_context" if self.current_bound else "none",
            "ready_scope": "current_delivery_context",
            "current_bound": self.current_bound,
            "binding_target_kind": self.binding_target_kind,
            "binding_error_code": self.binding_error_code,
            "capabilities": asdict(self.capabilities),
            "state": self.state,
            "ready": self.ready,
            "setup": "" if self.support == OUTBOUND_ONLY else f"my-agent adapter start --channel {self.name}",
        }


# LLM: 注册表支持真实adapter与懒工厂；解析含失败均缓存，显式运输健康实时读取且不得被生命周期升级。
# 类用途: 维护通道构建、能力和健康的唯一投影，避免缺凭据反复构建或连接失败被误报在线。
class ChannelAdapterRegistry:
    # LLM: 每个运行边界持有自己的 registry，adapter 和凭据状态不得跨 owner 隐式共享。
    # 函数用途: 创建空的线程安全通道注册表。
    def __init__(self, runtime_health_provider: RuntimeHealthProvider | None = None, *, delivery_state_root: Path | None = None) -> None:
        self.delivery_state_root = delivery_state_root
        self._factories: dict[str, AdapterFactory] = {}
        self._resolved: dict[str, Any | None] = {}
        self._capabilities: dict[str, ChannelCapabilities] = {}
        self._target_validators: dict[str, TargetValidator] = {}
        self._configured: dict[str, bool | None] = {}
        self._support: dict[str, str] = {}
        self._health: dict[str, ChannelHealth] = {}
        self._runtime_health_provider = runtime_health_provider
        self._lock = threading.RLock()

    # LLM: 已启动入站 adapter 注册后可直接复用作出站；同名注册以最新实例和能力为权威。
    # 函数用途: 注册一个现成 adapter 实例。
    def register_adapter(
        self,
        channel: str,
        adapter: Any,
        *,
        capabilities: ChannelCapabilities | None = None,
        target_validator: TargetValidator | None = None,
        configured: bool | None = True,
        support: str = "runtime_adapter",
    ) -> None:
        key = _channel_key(channel)
        inferred = capabilities or _infer_capabilities(adapter)
        with self._lock:
            self._factories.pop(key, None)
            self._resolved[key] = adapter
            self._capabilities[key] = inferred
            self._target_validators[key] = target_validator or _builtin_target_validator(key)
            self._configured[key] = configured
            self._support[key] = str(support or "runtime_adapter")
            self._health.setdefault(key, ChannelHealth(state="registered"))

    # LLM: 工厂只负责构造一个 provider adapter，provider 私有凭据和依赖不得进入 DeliveryService。
    # 函数用途: 注册一个按第一次发送时才执行的 adapter 工厂。
    def register_factory(
        self,
        channel: str,
        factory: AdapterFactory,
        *,
        capabilities: ChannelCapabilities,
        target_validator: TargetValidator | None = None,
        configured: bool | None = None,
        support: str = "builtin_adapter",
    ) -> None:
        key = _channel_key(channel)
        with self._lock:
            self._factories[key] = factory
            self._resolved.pop(key, None)
            self._capabilities[key] = capabilities
            self._target_validators[key] = target_validator or _builtin_target_validator(key)
            self._configured[key] = configured
            self._support[key] = str(support or "builtin_adapter")
            self._health[key] = ChannelHealth()

    # LLM: adapter 解析只走注册事实，未知 channel 返回 None，不回落默认 provider；构造异常仅记类型，不回显认证。
    # 函数用途: 取得已注册 adapter，并在需要时至多调用一次懒工厂。
    def adapter_for(self, channel: str) -> Any | None:
        key = _channel_key(channel)
        with self._lock:
            if key in self._resolved:
                return self._resolved[key]
            factory = self._factories.get(key)
            if factory is None:
                return None
            try:
                adapter = factory()
            except Exception as exc:
                _LOGGER.error(
                    "channel adapter factory failed channel=%s error_type=%s",
                    key,
                    type(exc).__name__,
                )
                adapter = None
            self._resolved[key] = adapter
            return adapter

    # LLM: 未注册通道没有任何隐含能力，调用方必须据此 fail-closed 或返回不可用。
    # 函数用途: 返回通道的已声明能力。
    def capabilities_for(self, channel: str) -> ChannelCapabilities:
        with self._lock:
            return self._capabilities.get(
                _channel_key(channel), ChannelCapabilities(text=False, reply=False)
            )

    # LLM: "声明过这个通道"与"此刻能不能发"必须分开：adapter 掉线、凭据缺失、工厂构造失败只影响后者。
    # 后台路由的外发义务归属只能读这个声明事实，否则一次暂时不可用就会把义务抹掉、吞掉通知。
    # 函数用途: 判断当前部署是否声明过该通道（注册过 adapter 实例或懒工厂）。
    def declares_channel(self, channel: str) -> bool:
        with self._lock:
            return _channel_key(channel) in self._capabilities

    # LLM: 生命周期调用方只能写当前协议 health state；正文异常不得参与健康状态推断。
    # 函数用途: 记录 adapter 已启动、停止或失败的结构化健康事实。
    def mark_health(
        self,
        channel: str,
        state: str,
        *,
        checked_at: str = "",
        error_code: str = "",
    ) -> None:
        key = _channel_key(channel)
        if not key:
            return
        with self._lock:
            if key not in self._capabilities:
                return
            self._health[key] = ChannelHealth(
                state=str(state or "not_probed"),
                checked_at=str(checked_at or ""),
                error_code=str(error_code or ""),
            )

    # LLM: snapshot 是 installed/configured/health/current-bound 的唯一合并点；读取失败保留 not_probed。
    # 函数用途: 返回不含目标 ID 和凭据的通道运行快照，供能力清单与诊断使用。
    def runtime_snapshot(
        self,
        binding: DeliveryContext | None = None,
    ) -> tuple[ChannelRuntimeSnapshot, ...]:
        external_health = self._external_health()
        with self._lock:
            snapshots = [
                self._snapshot_for(key, binding, external_health)
                for key in sorted(self._capabilities)
            ]
        return tuple(snapshots)

    # LLM: 单通道投影只消费 registry 内结构化字段和可信 DeliveryContext，不读取用户正文。
    # 函数用途: 组装一个通道的完整运行快照。
    def _snapshot_for(
        self,
        key: str,
        binding: DeliveryContext | None,
        external_health: Mapping[str, ChannelHealth],
    ) -> ChannelRuntimeSnapshot:
        # 适配器进程只报入站连接；只发不收的通道跟它没有关系，不能因为它没启动就显示成不可用。
        external = None if self._support.get(key) == OUTBOUND_ONLY else external_health.get(key) or external_health.get("*")
        health = external or self._local_health(key)
        configured = self._configured.get(key)
        current_bound, target_kind, binding_error = self._binding_state(key, binding)
        ready = configured is True and health.state == "healthy" and current_bound
        return ChannelRuntimeSnapshot(
            name=key,
            support=self._support.get(key, "runtime_adapter"),
            installed=True,
            configured=configured,
            health=health,
            current_bound=current_bound,
            binding_target_kind=target_kind,
            binding_error_code=binding_error,
            capabilities=self._capabilities[key],
            state=_channel_availability_state(configured, health.state, current_bound, ready),
            ready=ready,
        )

    # LLM: 未启动成功先保留原显式启动失败；其余消费runtime_health且异常不得回落running，不改变REST投递门。
    # 函数用途: 实时读取运输健康，防止线程存活误报在线或未运行投影覆盖准确启动失败。
    def _local_health(self, key: str) -> ChannelHealth:
        health = self._health.get(key, ChannelHealth())
        adapter = self._resolved.get(key)
        if self._support.get(key) == OUTBOUND_ONLY and adapter is not None:
            return outbound_health(adapter.credential_facts())
        if self._support.get(key) != "runtime_adapter":
            return health
        running = getattr(adapter, "running", None)
        if running is False and health.state == "unhealthy" and health.error_code == "CHANNEL_ADAPTER_START_FAILED":
            return health
        provider = getattr(adapter, "runtime_health", None)
        if callable(provider):
            return _adapter_runtime_health(provider)
        if running is True:
            return ChannelHealth(state="healthy", checked_at=health.checked_at)
        if running is False and health.state == "healthy":
            return ChannelHealth(
                state="unhealthy",
                checked_at=health.checked_at,
                error_code="CHANNEL_ADAPTER_NOT_RUNNING",
            )
        return health

    # LLM: current-bound 只认可信 context 与 provider validator；模型不能传任意目标获得绑定状态。
    # 函数用途: 校验本轮是否真正绑定到该通道，并只返回目标类型和错误码。
    def _binding_state(
        self,
        key: str,
        binding: DeliveryContext | None,
    ) -> tuple[bool, str, str]:
        if binding is None or _channel_key(binding.channel) != key:
            return False, "", ""
        validator = self._target_validators.get(key) or _builtin_target_validator(key)
        decision = validator(key, binding.target)
        return decision.allowed, decision.target_kind, decision.error_code

    # LLM: 外部 provider 只提供健康覆盖；异常必须 fail-soft 为 registry 自身 not_probed，不得伪造 healthy。
    # 函数用途: 安全读取 adapter 进程发布的跨进程健康快照。
    def _external_health(self) -> Mapping[str, ChannelHealth]:
        if self._runtime_health_provider is None:
            return {}
        try:
            raw = self._runtime_health_provider()
        except Exception:
            return {}
        if not isinstance(raw, Mapping):
            return {}
        result: dict[str, ChannelHealth] = {}
        for channel, value in raw.items():
            key = _channel_key(channel)
            if not key:
                continue
            if isinstance(value, ChannelHealth):
                result[key] = value
            elif isinstance(value, Mapping):
                result[key] = ChannelHealth(
                    state=str(value.get("state") or "not_probed"),
                    checked_at=str(value.get("checked_at") or ""),
                    error_code=str(value.get("error_code") or ""),
                )
        return result

    # LLM: target 类型校验属于 provider 注册合同；发送服务只调用本方法，不维护平台分支。
    # 函数用途: 按通道已注册 validator 校验可信路由地址。
    def validate_target(self, channel: str, target: object) -> ChannelTargetDecision:
        key = _channel_key(channel)
        with self._lock:
            validator = self._target_validators.get(key) or _builtin_target_validator(key)
        return validator(key, target)


# LLM: 只消费适配器显式健康协议，不复制错误正文或凭据；失败保持不可用，调用不产生网络或持久状态。
# 函数用途: 校验当前健康快照，隔离适配器查询异常并禁止凭线程存活伪造连接成功。
def _adapter_runtime_health(provider: Callable[[], object]) -> ChannelHealth:
    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        result = provider()
        if isinstance(result, Mapping) and result.get("state") in {
                "not_probed", "registered", "starting", "healthy", "unhealthy", "stopped"}:
            error = result.get("error_code", "")
            if isinstance(error, str) and len(error) <= 128 and all(
                    char in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for char in error):
                return ChannelHealth(state=result["state"], checked_at=checked_at, error_code=error)
    except Exception:
        pass
    return ChannelHealth(state="unhealthy", checked_at=checked_at, error_code="CHANNEL_HEALTH_PROTOCOL_INVALID")


# LLM: 只发不收的通道没有连接可查，健康就是凭证最近一次用起来怎么样；连不上和凭证被拒是两回事，前者会自己恢复。
# 函数用途: 把应用凭证的使用结果换成通道健康。
def outbound_health(facts: Mapping[str, object]) -> ChannelHealth:
    state, error_code = {
        "accepted": ("healthy", ""),
        "refused": ("unhealthy", "CHANNEL_CREDENTIALS_REJECTED"),
        "unreachable": ("unhealthy", "CHANNEL_ADAPTER_UNAVAILABLE"),
        "not_used": ("not_probed", ""),
    }[facts["state"]]
    return ChannelHealth(state=state, checked_at=datetime.now(timezone.utc).isoformat(), error_code=error_code)


# LLM: 默认注册表只登记官方实现的 Feishu adapter；新增 IM 通过新工厂注册，不修改投递主流程。
#   通知机器人两项凭据都配好才登记；它是另一个飞书应用，只发文字和加急，不收消息。
# 函数用途: 根据当前配置创建内置通道的懒加载注册表。
def build_default_channel_registry(
    config: Any,
    *,
    runtime_health_provider: RuntimeHealthProvider | None = None,
) -> ChannelAdapterRegistry:
    from ..adapter.feishu_media import MAX_FILE_BYTES, MAX_IMAGE_BYTES
    from ..adapter.feishu_receipt_policy import FEISHU_NATIVE_WINDOW_SECONDS
    from ..user_space.home_layout import resolve_my_agent_home
    from ..user_space.home_root import configured_home_root
    from ..user_space.owner_resolver import owner_identity_from_config, resolve_owner_home

    owner = resolve_owner_home(resolve_my_agent_home(configured_home_root(config)), owner_identity_from_config(config))
    registry = ChannelAdapterRegistry(runtime_health_provider,
        delivery_state_root=owner.home_dir / 'data' / 'channel-delivery')
    registry.register_factory(
        "feishu",
        lambda: _build_feishu_adapter(config),
        capabilities=ChannelCapabilities(
            text=True,
            reply=True,
            proactive=True,
            files=True,
            images=True,
            provider_idempotency=True,
            edit_progress=True,
            control_cards=True,
            frozen_attachment_content=True,
            max_file_bytes=MAX_FILE_BYTES,
            max_image_bytes=MAX_IMAGE_BYTES,
            provider_idempotency_window_seconds=FEISHU_NATIVE_WINDOW_SECONDS,
            component_receipts=True,
            reply_policy=True,
            urgent=URGENT_KINDS,
        ),
        configured=_configured_secret_fields(config, ("feishu_app_id", "feishu_app_secret")),
    )
    if _configured_secret_fields(config, NOTIFY_CREDENTIAL_FIELDS):
        registry.register_factory(
            NOTIFY_CHANNEL,
            lambda: _build_feishu_adapter(config, NOTIFY_CREDENTIAL_FIELDS, sends_to_union_ids=True),
            capabilities=ChannelCapabilities(
                text=True,
                reply=False,
                proactive=True,
                provider_idempotency=True,
                provider_idempotency_window_seconds=FEISHU_NATIVE_WINDOW_SECONDS,
                component_receipts=True,
                urgent=URGENT_KINDS,
            ),
            configured=True,
            support=OUTBOUND_ONLY,
        )
    return registry


# LLM: 飞书凭据仅在第一次真实出站时解析；这里只构造 REST adapter，不启动入站长连接。
#   访问凭证按 App ID 缓存，agent 机器人和通知机器人各用各的。
# 函数用途: 从配置安全构建一个可出站的 FeishuAdapter，缺凭据返回 None。
def _build_feishu_adapter(config: Any, fields: tuple[str, str] = ("feishu_app_id", "feishu_app_secret"),
                          *, sends_to_union_ids: bool = False) -> Any | None:
    from ..adapter.feishu import FeishuAdapter
    from ..settings.secret_ref import resolve_secret_ref

    app_id, app_secret = (resolve_secret_ref(str(getattr(config, field) or "")) for field in fields)
    if not app_id or not app_secret:
        return None
    return FeishuAdapter({'feishu_app_id': app_id, 'feishu_app_secret': app_secret,
        'config_generation': getattr(config, 'config_revision', ''), 'sends_to_union_ids': sends_to_union_ids})


# LLM: configured 只表示 secret ref 可解析且非空；网络健康必须由独立 runtime health 提供。
# 函数用途: 判断内置 adapter 的必需凭据是否齐全。
def _configured_secret_fields(config: Any, fields: tuple[str, ...]) -> bool:
    from ..settings.secret_ref import resolve_secret_ref

    return all(
        bool(resolve_secret_ref(str(getattr(config, field, "") or "")).strip())
        for field in fields
    )


_NOTIFY_BOT_MESSAGES = {
    "not_configured": "没有配置通知机器人（可选）。配好后 agent 才能给自己可用范围以外的人发通知和加急。",
    "incomplete": "通知机器人没有启用：{missing} 没有填，或者 env:/file: 引用读不到。两项都填好后重启 Gateway。",
    "not_used": "通知机器人已经配好，这次启动以来还没有用过。",
    "accepted": "通知机器人可以用。",
    "refused": "飞书不认通知机器人的 App ID 或 App Secret（错误码 {provider_code}）。请核对 feishu_notify_app_id 和 "
               "feishu_notify_app_secret，改好后重启 Gateway。",
    "unreachable": "连不上飞书，暂时不知道通知机器人能不能用；下次使用时会重新连接。",
}


# LLM: 只读配置和已有的访问凭证事实，不发请求，也不输出任何凭据；需要当场核实的命令先让 adapter 取一次凭证再调用。
# 函数用途: 说明通知机器人配好没有、能不能用，状态页、适配器状态和体检共用同一句话。
def notify_bot_facts(config: Any, adapter: Any | None) -> dict[str, object]:
    missing: list[str] = []
    if adapter is not None:
        facts = adapter.credential_facts()
    else:
        filled = any(getattr(config, field).strip() for field in NOTIFY_CREDENTIAL_FIELDS)
        missing = [field for field in NOTIFY_CREDENTIAL_FIELDS if not _configured_secret_fields(config, (field,))]
        facts = {"state": "incomplete" if filled else "not_configured", "provider_code": None}
    return {**facts, "message": _NOTIFY_BOT_MESSAGES[facts["state"]].format(
        missing="、".join(missing), provider_code=facts["provider_code"])}


# LLM: 附件bytes能力必须显式声明且接口真实存在，不能从旧send_file推定安全；主动发送仍需注册方声明。
# 函数用途: 为运行中的入站 adapter 推导不会越权的默认能力。
def _infer_capabilities(adapter: Any) -> ChannelCapabilities:
    return ChannelCapabilities(
        text=callable(getattr(adapter, "send_message", None)),
        reply=callable(getattr(adapter, "finalize_response", None)),
        proactive=False,
        edit_progress=getattr(adapter, "supports_edit_progress", False) is True,
        control_cards=getattr(adapter, "supports_control_cards", False) is True,
        files=callable(getattr(adapter, "send_file", None)),
        images=callable(getattr(adapter, "send_image", None)),
        frozen_attachment_content=getattr(adapter, 'supports_frozen_attachment_content', False) is True
            and callable(getattr(adapter, 'send_attachment_content', None)),
        max_file_bytes=int(getattr(adapter, 'max_file_bytes', 0) or 0),
        max_image_bytes=int(getattr(adapter, 'max_image_bytes', 0) or 0),
        provider_idempotency=bool(
            getattr(adapter, "provider_idempotent_delivery", False)
        ),
        provider_idempotency_window_seconds=float(getattr(adapter, 'provider_idempotency_window_seconds', 0) or 0),
        component_receipts=getattr(adapter, 'supports_component_receipts', False) is True,
        reply_policy=getattr(adapter, 'supports_reply_policy', False) is True,
    )


# LLM: 内置 provider 的地址合同集中在注册层；第三方 IM 用 register_* 的 target_validator 扩展。
# 函数用途: 返回内置通道 validator，未知通道使用不含空白的 opaque ID 合同。
def _builtin_target_validator(channel: str) -> TargetValidator:
    return {"feishu": _validate_feishu_target, NOTIFY_CHANNEL: _validate_notify_target}.get(channel, _validate_opaque_target)


# LLM: 通知机器人是另一个应用，agent 机器人的 open_id 对它无效；只收 union_id，也不往群里发。
# 函数用途: 校验通知机器人的收件人编号。
def _validate_notify_target(channel: str, target: object) -> ChannelTargetDecision:
    base = _validate_opaque_target(channel, target)
    if not base.allowed:
        return base
    value = str(target).strip()
    allowed = value.startswith('on_') and len(value) > 3
    return ChannelTargetDecision(allowed, channel, 'union_id' if allowed else 'unknown',
                                 "" if allowed else "CHANNEL_TARGET_INVALID")


# LLM: 此处只核供应商receive_id，不剥内部topic或授予跨群权限；原owner/origin先投影basechat，适配器同源严格复核。
# 函数用途: 接受实际用户或群地址，拒绝把内部话题键直接送平台，不执行运输或改绑定。
def _validate_feishu_target(channel: str, target: object) -> ChannelTargetDecision:
    base = _validate_opaque_target(channel, target)
    if not base.allowed:
        return base
    value = str(target or "").strip()
    target_type = 'open_id' if value.startswith('ou_') else 'chat_id' if value.startswith('oc_') else 'unknown'
    allowed = target_type != 'unknown' and len(value) > 3
    if target_type == 'chat_id':
        from ..adapter.protocol import parse_feishu_conversation_address

        try:
            _chat, topic = parse_feishu_conversation_address(value)
            allowed = not topic
        except ValueError:
            allowed = False
    return ChannelTargetDecision(
        allowed,
        channel,
        target_type,
        "" if allowed else "CHANNEL_TARGET_INVALID",
    )


# LLM: 未声明专用格式的平台仍要拒绝空值和空白字符，不能把任意正文片段当目标地址。
# 函数用途: 校验开放世界 adapter 的 opaque 用户 ID。
def _validate_opaque_target(channel: str, target: object) -> ChannelTargetDecision:
    value = str(target or "").strip()
    if not value:
        return ChannelTargetDecision(False, channel, "unknown", "CHANNEL_TARGET_MISSING")
    if any(char.isspace() for char in value):
        return ChannelTargetDecision(False, channel, "unknown", "CHANNEL_TARGET_INVALID")
    return ChannelTargetDecision(True, channel, "opaque")


# LLM: 通道名统一小写且不能为空；空值保留为空以便调用方明确判不可用。
# 函数用途: 规范化 registry 的 channel 键。
def _channel_key(channel: object) -> str:
    return str(channel or "").strip().lower()


# LLM: 展示 state 只合并当前协议字段，不从错误正文或通道名猜测可用性。
# 函数用途: 把四层事实折叠成一条简洁但不夸大的可用状态。
def _channel_availability_state(
    configured: bool | None,
    health_state: str,
    current_bound: bool,
    ready: bool,
) -> str:
    if configured is None:
        return "configuration_unknown"
    if configured is False:
        return "setup_required"
    if ready:
        return "ready"
    if health_state == "healthy":
        return "healthy_not_bound" if not current_bound else "healthy"
    if health_state in {"unhealthy", "stopped"}:
        return "unavailable"
    if health_state == "starting":
        return "starting"
    return "configured_not_health_checked"


__all__ = [
    "NOTIFY_CHANNEL",
    "NOTIFY_CREDENTIAL_FIELDS",
    "OUTBOUND_ONLY",
    "ChannelAdapterRegistry",
    "ChannelCapabilities",
    "ChannelHealth",
    "ChannelRuntimeSnapshot",
    "RuntimeHealthProvider",
    "TargetValidator",
    "build_default_channel_registry",
    "notify_bot_facts",
    "outbound_health",
]
