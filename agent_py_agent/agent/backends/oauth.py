# LLM: OAuth 是已有三种后端的认证层，不另建模型/工具循环；每次请求核对 owner 私有引用并刷新令牌。
# 模块用途: 将登录账号接入原 HTTP、流式、取消、物理排队及用量链路，订阅接口的显式差异保持局部。
from __future__ import annotations

from .anthropic import AnthropicCompatibleBackend
from .base import BackendOptions
from .gateway_helpers import GatewayRequest
from .gateway_request_limits import remaining_deadline_seconds
from .http import (
    StreamCall,
    StreamCallOptions,
    request_retry_after_max_seconds,
    request_retry_backoff_seconds,
    request_retry_jitter_ratio,
    stream_call_deadline,
    stream_call_parts,
    stream_call_timeout,
)
from .openai_chat import OpenAICompatibleBackend
from .provider_headers import endpoint_parts, request_headers
from .responses import OpenAIResponsesBackend
from .retry_diagnostics import backend_profile


# LLM: 每个实例持有无秘密的冻结引用；令牌不会缓存在工作片中，也不能修改共享 Agent 配置。
# 类用途: 为已有协议附加 owner 私有 OAuth 认证，沿原信封透传冻结的物理并发限制。
class _OAuthMixin:
    # LLM: 引用由模型配置解析器生成，必须完整；仅 Messages 有版本参数，工厂须显式传入，不接收未知配置。
    # 函数用途: 初始化冻结认证引用并复用原协议构造，不读取账号或发起认证请求。
    def __init__(
        self,
        options: BackendOptions,
        *,
        auth_ref: dict,
        anthropic_version: str | None = None,
    ) -> None:
        self.auth_ref = dict(auth_ref)
        if not all(self.auth_ref.get(field) for field in ("path", "provider_id", "generation", "binding", "mode")):
            raise ValueError("OAuth 运行引用不完整，请重新选择已登录的模型。")
        protocol_options = {} if anthropic_version is None else {"anthropic_version": anthropic_version}
        # 后续协议基类随子类变化，构造必须继续沿 MRO 调用。
        super().__init__(options, **protocol_options)
        if self.auth_ref["mode"] == "chatgpt":
            self.stream_enabled = True
            self.stream_timeout_is_idle = True

    # LLM: 兼容原后端生成/探针的凭据检查；仅在真实调用访问，菜单读取不会触发刷新。
    # 函数用途: 获取当前有效访问令牌，不将其写入模型输入或日志。
    @property
    def api_key(self):
        from ..settings.model_oauth import request_credentials
        from .request_scope import provider_request_deadline

        deadline = provider_request_deadline()
        remaining_deadline_seconds(deadline)
        key, _headers = request_credentials(self.auth_ref, self.api_base)
        remaining_deadline_seconds(deadline)
        return key

    # LLM: 原后端初始化会赋 api_key；OAuth 不保存该占位值，唯一秘密源仍是 owner provider。
    # 函数用途: 保持原构造协议但拒绝混入 API Key。
    @api_key.setter
    def api_key(self, value):
        if value:
            raise ValueError("OAuth 登录不能与 API Key 混用。")

    # LLM: 签名必须与 HttpBackend._gateway_request 一致（StreamCall 或 path/payload/headers，加 options），
    #   基类 request_json/request_stream/request_stream_iter 都按新形态调进来；首包预算、绝对期限和后台预算
    #   （provider_request_timeout）都沿用基类口径——fix3ar 实测原先用裸 request_timeout，后台预算在订阅账号上不生效。
    #   每次物理请求使用同一份刷新结果，认证头覆盖生成期旧值；禁止重定向投递 token。同步 test_model_oauth_transport。
    #   非订阅Responses只在刷新后绑定HTTP亲和观察者；Chat/Messages仍返回原信封。
    # 函数用途: 用原传输信封携带账号与物理并发限制，不增加自动重试或新后台线程。
    def _gateway_request(self, call, payload=None, headers=None, *, options=None):
        from ..settings.model_oauth import request_credentials

        path, payload, headers = stream_call_parts(call, payload, headers)
        options = options or StreamCallOptions()
        deadline = stream_call_deadline(options)
        remaining_deadline_seconds(deadline)
        key, account_headers = request_credentials(self.auth_ref, self.api_base)
        clean = {name: value for name, value in headers.items() if name.lower() not in {"authorization", "x-api-key", "chatgpt-account-id"}}
        clean.update(Authorization="Bearer " + key, **account_headers)
        base, suffix = endpoint_parts(self.api_base, path)
        request = GatewayRequest(api_base=base, path=suffix, api_key=key, payload=payload,
            headers=request_headers(clean, self.custom_headers, self.session_header),
            timeout=stream_call_timeout(self.request_timeout, deadline),
            connect_timeout=self.connect_timeout, first_event_timeout=options.first_event_timeout_seconds,
            deadline=deadline, allow_redirects=False,
            retry_backoff_seconds=request_retry_backoff_seconds(self),
            retry_after_max_seconds=request_retry_after_max_seconds(self),
            retry_jitter_ratio=request_retry_jitter_ratio(self),
            provider_max_concurrent_requests=self.provider_max_concurrent_requests,
            backoff_profile=self.provider_backoff_profile(), retry_profile=backend_profile(self))
        if isinstance(self, OpenAIResponsesBackend) and self.auth_ref["mode"] != "chatgpt":
            return self._prepare_http_responses_request(request)
        return request

    # LLM: OAuth 用户必须显式填写容量，不能以 metadata 探针向另一条 API 路径附送订阅凭据。
    # 函数用途: 保持容量来自用户配置；目录发现仍是独立显式菜单动作。
    def provider_context_window_tokens(self):
        return 0


# LLM: 保持原 Chat 工具、用量与原生回放合同，仅改变认证来源。
# 类用途: 使用通用 OAuth Bearer 登录的 Chat 接口。
class OAuthChatBackend(_OAuthMixin, OpenAICompatibleBackend):
    pass


# LLM: 保持原 Messages 工具与取消合同；通用服务商需支持 Bearer，不自动转为其他认证协议。
# 类用途: 使用通用 OAuth Bearer 登录的 Messages 接口。
class OAuthMessagesBackend(_OAuthMixin, AnthropicCompatibleBackend):
    pass


# LLM: ChatGPT 订阅使用 Responses 原循环；协议差异通过显式 mode，不按模型名猜测。
# 类用途: 使用账号登录的 Responses 接口，支持主代理、子代理及 Compact。
class OAuthResponsesBackend(_OAuthMixin, OpenAIResponsesBackend):
    # LLM: 订阅登录（auth mode=chatgpt）的流式请求改走 Responses WebSocket：服务商模型目录对这些模型声明 prefer_websockets，
    #   官方命令行默认也用它；普通 SSE 长输出会在服务端中途卡住（09-30 实测）。请求信封（地址、认证头、请求体）仍由
    #   _gateway_request 统一生成，事件文本交原 collect_response；其它登录模式保持 SSE。同步 test_responses_websocket。
    #   会话池使用宿主身份及实际刷新凭据生成隔离键；TTL/容量只传给Responses，不改变其它登录协议。
    # 函数用途: 按登录模式选择流式传输：订阅账号走隔离会话WebSocket，其余走原SSE。
    def request_stream_iter(self, path, payload, headers, *, options=None):
        from ..settings.model_oauth_schema import SIWC_BASE

        if self.auth_ref["mode"] != "chatgpt" or self.api_base == SIWC_BASE:
            # OAuth mixin 位于 Responses 基类之前，由 MRO 决定流式方法。
            return super().request_stream_iter(path, payload, headers, options=options)
        from .responses_websocket import iter_responses_websocket

        request = self._with_post_ttft_limit(
            self._gateway_request(StreamCall(path=path, payload=payload, headers=headers), options=options),
        )
        source = iter_responses_websocket(
            request,
            provider_id=str(self.auth_ref["provider_id"]),
            idle_ttl_seconds=self.responses_ws_idle_ttl_seconds,
            max_idle=self.responses_ws_max_idle_connections,
        )
        return self._iter_post_ttft_guarded_stream(source, path=path)
