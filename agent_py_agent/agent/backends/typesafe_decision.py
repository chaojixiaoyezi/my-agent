# LLM: 原生 decide 独立于生成后端，只经原 HTTP 发送一次；调用者负责准入、完整等待期限、原账本与应用权。
# 模块用途: 为正常增强和显式测试共用原决策配置映射与标准库传输，不安装 harness/SDK、不生成聊天或执行工具。
from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..common.fast_dataclass import fast_frozen
from .base import BackendOptions
from .decision_protocol import (
    MAX_DECISION_RESPONSE_BYTES,
    DecisionInputError,
    DecisionRequest,
    DecisionResponse,
)
from .gateway_helpers import GatewayRequest, gateway_request_body, post_json
from .gateway_request_limits import remaining_deadline_seconds
from .provider_headers import (
    endpoint_parts,
    request_headers,
    validate_headers,
    validate_session_header,
)
from .typesafe_decision_wire import (
    parse_typesafe_response,
    typesafe_payload,
    validate_typesafe_request_window,
)


# LLM: body 由唯一 wire 编码器从同一份载荷生成，便于本地检查实际请求字节。
# 类用途: 保存一次已校验、尚未联网的 Jev 请求：原请求、线上载荷与字节、端点、模型和绝对期限。
@fast_frozen
@dataclass(frozen=True, slots=True)
class PreparedDecisionCall:
    request: DecisionRequest
    payload: dict = field(repr=False, compare=False)
    body: bytes = field(repr=False)
    endpoint: str
    model: str
    deadline: float


# LLM: 连接复用 BackendOptions，决策不实现 generate；角色解析须由原 model_profiles 在构造前完成。
# 类用途: 保存一份决策连接快照，提供一次结构化判断；创建实例不访问网络。
class TypesafeDecisionBackend:
    name = "typesafe_decision"

    # LLM: 自定义头复制并校验，引用原连接配置不建凭据存储；此类不会替代普通生成后端。
    #   connection_pool 非空时每次发送复用其中的长连接（见 keepalive_transport），None 时每次新建连接（原行为）。
    # 函数用途: 冻结已经过 owner 用途验证的连接参数，不测试模型或启用接入点。
    def __init__(self, options: BackendOptions, *, connection_pool: object | None = None) -> None:
        self.api_base, self._path = endpoint_parts(options.api_base, "/v1/systemone")
        self._api_key = options.api_key
        self.model_name = options.model_name
        self.context_window_tokens = options.context_window_tokens
        self._custom_headers = validate_headers(options.custom_headers)
        self._session_header = validate_session_header(options.session_header)
        self._connection_pool = connection_pool

    # LLM: deadline 为宿主准备前建立的绝对 monotonic 期限，不得在重试/解码时重置；迟到响应没有采用权。
    # 函数用途: 校验题目后发一次无重试、无重定向的请求，返回逐题结果；超时和取消交给可选调用边界分类。
    def decide(self, request: DecisionRequest, *, deadline: float) -> DecisionResponse:
        return self._post(self.prepare(request, deadline=deadline))

    # LLM: 纯本地校验与编码，不构造请求头、不读会话、不联网；窗口门仍是原保守筛选，不是供应商 tokenizer。
    # 函数用途: 校验实际载荷与模型输入窗口，并冻结请求字节、目标和期限。
    def prepare(self, request: DecisionRequest, *, deadline: float) -> PreparedDecisionCall:
        try:
            valid = type(deadline) in (int, float) and math.isfinite(deadline)
        except OverflowError:
            valid = False
        if not valid:
            raise DecisionInputError("决策期限须为有限时间。")
        remaining_deadline_seconds(deadline)
        payload = typesafe_payload(request, self.model_name)
        validate_typesafe_request_window(payload, self.context_window_tokens)
        return PreparedDecisionCall(request, payload, gateway_request_body(payload), self.api_base + self._path,
                                    self.model_name, float(deadline))

    # LLM: 请求头在发送线程内构造，沿原会话头作用域。
    # 函数用途: 执行一次原严格 JSON 请求并解析逐题结果，发送前后都复核同一绝对期限。
    def _post(self, prepared: PreparedDecisionCall) -> DecisionResponse:
        headers = request_headers({"Authorization": "Bearer " + self._api_key, "Content-Type": "application/json"},
                                  self._custom_headers, self._session_header)
        remaining = remaining_deadline_seconds(prepared.deadline)
        raw = post_json(GatewayRequest(api_base=self.api_base, api_key=self._api_key, path=self._path,
            payload=prepared.payload, headers=headers, timeout=remaining, connect_timeout=remaining,
            allow_redirects=False, deadline=prepared.deadline, max_retries=0, max_response_bytes=MAX_DECISION_RESPONSE_BYTES,
            connection_pool=self._connection_pool))
        remaining_deadline_seconds(prepared.deadline)
        result = parse_typesafe_response(prepared.request, self.model_name, raw)
        remaining_deadline_seconds(prepared.deadline)
        return result


# LLM: 接入服务和显式探测共用同一配置映射；profile必须已由原owner目录解析，不在此验证权限或读取配置。
#   connection_pool 由决策服务按配置开关给出；显式探测不传（每次新建连接，测到的是完整链路）。
# 函数用途: 从已授权的原决策配置创建无网络后端，避免连接头和窗口字段在两个入口分叉。
def decision_backend_from_profile(config: dict, *, connection_pool: object | None = None) -> TypesafeDecisionBackend:
    return TypesafeDecisionBackend(BackendOptions(api_base=config["api_base"], api_key=config["api_key"],
        model_name=config["model_name"], context_window_tokens=config["model_context_window_tokens"],
        custom_headers=config["model_custom_headers"], session_header=config["model_session_header"]),
        connection_pool=connection_pool)
