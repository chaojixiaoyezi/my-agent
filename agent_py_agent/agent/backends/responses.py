# LLM: Responses适配复用HTTP主链；压缩降档只追加在已有input之后，文本新尾项由typed布局定位；不启用远端存储。
# 模块用途: 支持 /responses 的显式采样、文本、工具调用、流式摘要、JSON 输出及用量统计。
from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Mapping
from copy import deepcopy

from ..common.cancellation import raise_if_cancelled
from ..common.fast_dataclass import fast_replace
from ..common.mapping_types import is_mapping
from ..concurrency.interrupt import is_interrupted
from ..conversation.input_media import project_input_media
from ..prompting_parts.cache_layout import prompt_cache_layout
from .base import ModelResponse, ProviderRequestOptions
from .errors import ProviderRequestRejectedError, ProviderResponseError, ProviderTimeoutError
from .http import bounded_output_tokens, request_stream_lines
from .openai_chat import OpenAICompatibleBackend, _OpenAIGenerateRequest
from .reply_diagnostics import provider_completion_facts, responses_call_diagnostic
from .request_budget import RequestBudgetExceeded, RequestTokenBudget, resolve_request_token_budget
from .responses_wire import collect_response, input_items, insert_reasoning_update, response_fields
from .tool_protocol_adapter import tools_for_choice
from .wire_contract import repair_native_messages, validate_responses_input

_FALLBACK_BUDGET_TLS = threading.local()


def _push_fallback_budget_slot(initial: RequestTokenBudget | None) -> list[RequestTokenBudget | None]:
    stack = getattr(_FALLBACK_BUDGET_TLS, "slots", None)
    if stack is None:
        stack = []
        _FALLBACK_BUDGET_TLS.slots = stack
    slot: list[RequestTokenBudget | None] = [initial]
    stack.append(slot)
    return slot


def _record_fallback_budget(budget: RequestTokenBudget | None) -> None:
    stack = getattr(_FALLBACK_BUDGET_TLS, "slots", None)
    if stack:
        stack[-1][0] = budget


def _pop_fallback_budget_slot(slot: list[RequestTokenBudget | None]) -> RequestTokenBudget | None:
    stack = getattr(_FALLBACK_BUDGET_TLS, "slots", None)
    if stack and stack[-1] is slot:
        stack.pop()
    return slot[0]


# LLM: 继承公开生成签名；普通和压缩同源组包，trigger必须最后且降档不得抢到历史user之前。
# 类用途: 适配支持 OpenAI Responses 的供应商。
class OpenAIResponsesBackend(OpenAICompatibleBackend):
    name = "openai_responses"
    native_schema_dialect = "responses"
    # 此适配器尚未投影 Responses 工具参数增量，不能继承 Chat 已实现能力的标志。
    supports_tool_input_progress = False

    # LLM: Only Responses consumes pool options; freeze per-backend config without changing Chat/Messages transport behavior.
    # 函数用途: 初始化Responses会话连接池选项。
    def __init__(self, options):
        OpenAICompatibleBackend.__init__(self, options)
        self.responses_ws_idle_ttl_seconds = max(0, int(options.responses_ws_idle_ttl_seconds))
        self.responses_ws_max_idle_connections = max(0, min(256, int(options.responses_ws_max_idle_connections)))
        self._reasoning_update_lock = threading.Lock()
        self._reasoning_update_unsupported = False

    # LLM: Normal Responses HTTP envelopes use this hook; OAuth constructs its own envelope and invokes the same preparation explicitly.
    # 函数用途: 在最终HTTP信封上绑定Responses会话亲和，不改变其它协议请求。
    def _gateway_request(self, call, payload=None, headers=None, *, options=None):
        request = OpenAICompatibleBackend._gateway_request(self, call, payload, headers, options=options)
        return self._prepare_http_responses_request(request)

    # LLM: Options are frozen, but credentials and owner/session always come from this request, not shared backend fields.
    # 函数用途: 统一配置HTTP Responses路由状态的捕获与回放。
    def _prepare_http_responses_request(self, request):
        from .responses_websocket import prepare_http_responses_request

        return prepare_http_responses_request(
            request, provider_id=str(getattr(self, "auth_ref", {}).get("provider_id") or ""),
            idle_ttl_seconds=self.responses_ws_idle_ttl_seconds, max_idle=self.responses_ws_max_idle_connections)

    # LLM: capability 记录使用真实规范接口，不推断模型家族。
    # 函数用途: 返回能力探针使用的接口地址。
    def _tool_endpoint(self) -> str:
        from .provider_headers import endpoint_parts

        return "".join(endpoint_parts(self.api_base, "/responses"))

    # LLM: Responses 只发送显式采样；订阅登录固定使用流式、不发 max_output_tokens，system 移到 instructions。
    #   智能程度按 reasoning_control=effort 写 reasoning.effort（档位按模型声明的 reasoning_levels 对应，见 reasoning_control）。
    #   历史先经 wire_contract.repair_native_messages 修整副本，最终 input 由 validate_responses_input 复核，不合规在本地抛错不发送。
    #   降档位置只读typed布局及compaction_trigger：远端压缩追加于完整历史之后，文字摘要才可放在新volatile指令前。
    #   业务工具请求的完整空输出沿 MODEL_EMPTY_RESPONSE 合同交回有界修复；宿主显式探测用途由探测判证据，不改原生块及失败。
    #   诊断从最终payload和原始响应只取类型、状态、长度；不落正文、不改供应商错误或重试。
    #   cache用量只按服务商上报计数计算；WS复用事实由真实传输产生，HTTP不能自行声明复用。
    # 函数用途: 用工作片冻结的私有配置及 top_p 发送一次请求，转成上层通用模型结果。
    def _responses_payload(self, request):
        messages = project_input_media(repair_native_messages(request.messages), self.input_media_max_bytes)
        payload = {"model": self.model_name, "store": False, "include": ["reasoning.encrypted_content"],
                   "max_output_tokens": bounded_output_tokens(self.max_tokens, request.max_output_tokens,
                       configured_ceiling=self.request_output_ceiling(), token_budget=request.token_budget),
                   "input": input_items(request.prompt, messages, request.system_instruction, self.model_name)}
        if self.temperature_explicit:
            payload["temperature"] = self.temperature
        if self.top_p is not None:
            payload["top_p"] = self.top_p
        tools = tools_for_choice(request.tools, request.tool_choice)
        if tools:
            payload["tools"] = [{"type": "function", "name": tool["name"],
                                 "description": str(tool.get("description") or "").strip() or f"Tool {tool['name']}",
                                 "parameters": tool["input_schema"], "strict": False} for tool in tools]
            choice = request.tool_choice
            from ..tooling.runtime_contracts import ToolChoice
            from .tool_protocol_adapter import openai_tool_choice

            value = openai_tool_choice(choice or ToolChoice.auto())
            payload["tool_choice"] = {"type": "function", "name": value["function"]["name"]} if isinstance(value, dict) else value
        from .model_request_capabilities import validate_thinking_request
        from .reasoning_control import responses_reasoning_field, responses_reasoning_update_item
        validate_thinking_request(self, disabled=request.thinking_disabled,
                                  effort=request.reasoning_effort or request.reasoning_update_effort)
        payload.update(responses_reasoning_field(self.reasoning_control, request.reasoning_effort, self.reasoning_levels,
                                                 disabled=request.thinking_disabled))
        # 压缩降档：请求级 reasoning.effort 不动（前缀不失配），只在 input 末尾追加 configuration_update 项。
        update = (responses_reasoning_update_item(self.reasoning_control, request.reasoning_update_effort,
                                                  payload.get("reasoning"), self.reasoning_levels)
                  if request.reasoning_update_effort and not request.thinking_disabled and self.supports_reasoning_update_items() else None)
        subscription = (getattr(self, "auth_ref", None) or {}).get("mode") == "chatgpt"
        if request.reasoning_update_effort and not request.thinking_disabled and update is None:
            # 确认配置的目标档位可表示；若因能力 memo 变更或声明 off 无法插 tail 项，
            # 保留原线程思考档位不篡改请求级 reasoning，并对齐输出预留与窗口准入。
            target = responses_reasoning_field(self.reasoning_control, request.reasoning_update_effort,
                                              self.reasoning_levels, disabled=False)
            if not target:
                raise ValueError("compact reasoning target is not representable")
            if not self.supports_reasoning_update_items():
                request, _ = self._align_preserved_effort_budget(payload, request, subscription=subscription)
        if update is not None:
            layout = prompt_cache_layout(request.prompt)
            before_suffix = not request.compaction_trigger and bool(layout and layout.volatile_suffix)
            payload["input"] = insert_reasoning_update(payload["input"], update, before_volatile_suffix=before_suffix)
        if request.response_schema is not None:
            payload["text"] = {"format": {"type": "json_schema", "name": "my_agent_output", "strict": True, "schema": request.response_schema}}
        elif request.json_object:
            payload["text"] = {"format": {"type": "json_object"}}
        if subscription:
            for field in ("temperature", "max_output_tokens", "truncation", "user", "metadata", "max_tool_calls",
                          "background", "conversation", "prompt", "prompt_cache_retention", "safety_identifier",
                          "top_logprobs", "moderation", "multi_agent", "previous_response_id"):
                payload.pop(field, None)
            payload["instructions"] = "\n\n".join(item["content"] for item in payload["input"] if item.get("role") == "system")
            payload["input"] = [item for item in payload["input"] if item.get("role") != "system"]
            from ..settings.model_oauth_schema import SIWC_BASE

            if self.api_base == SIWC_BASE:
                # top_p 只在官方 SIWC 路由禁用；兼容地址保留用户显式采样值及重试语义。
                payload.pop("top_p", None)
                # 历史调用身份与工具声明一致；即使本轮不再提供工具，也须保留 namespace。
                for item in payload["input"]:
                    if item.get("type") == "function_call":
                        item["namespace"] = "my_agent"
                if payload.get("tools"):
                    payload["tools"] = [{"type": "namespace", "name": "my_agent",
                                         "description": "my-agent runtime tools", "tools": payload["tools"]}]
                    if isinstance(payload.get("tool_choice"), dict):
                        payload["tool_choice"]["namespace"] = "my_agent"
        validate_responses_input(payload["input"])
        # 服务端压缩：触发项放在 input 最末（压缩链保证此时没有压缩指令这条动态 user 消息），前缀逐字不变。
        if getattr(request, "compaction_trigger", False):
            payload["input"] = [*payload["input"], {"type": "compaction_trigger"}]
        inserted_index = next((i for i, item in enumerate(payload["input"]) if item is update), -1)
        payload.update(_session_cache_key(subscription))
        return payload, request, inserted_index, subscription

    def project_native_request_payload(
        self, prompt, *, tools=None, tool_choice=None, messages=None, request_options=None,
    ):
        # OAuth 的增量 WS 发送还取决于已确认的连接游标；这里只证明普通 HTTP 请求。
        if ((getattr(self, "auth_ref", None) or {}).get("mode") == "chatgpt"
                or type(self).generate is not OpenAICompatibleBackend.generate
                or type(self)._generate is not OpenAIResponsesBackend._generate
                or type(self)._responses_payload is not OpenAIResponsesBackend._responses_payload
                or type(self)._send_responses_request is not OpenAIResponsesBackend._send_responses_request
                or type(self)._send_with_reasoning_update_fallback is not OpenAIResponsesBackend._send_with_reasoning_update_fallback):
            return None
        options = request_options or ProviderRequestOptions()
        payload, _request, _inserted, _subscription = self._responses_payload(_OpenAIGenerateRequest(
            prompt=prompt, tools=tools, tool_choice=tool_choice, messages=messages,
            system_instruction=options.system_instruction, thinking_disabled=options.thinking_disabled,
            reasoning_effort=options.reasoning_effort, reasoning_update_effort=options.reasoning_update_effort,
            compaction_trigger=options.compaction_trigger, max_output_tokens=options.max_output_tokens,
            token_budget=options.token_budget,
        ))
        if self.stream_enabled:
            payload["stream"] = True
        return deepcopy(payload)

    def _generate(self, request) -> ModelResponse:
        payload, request, inserted_index, subscription = self._responses_payload(request)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}",
                   **_subscription_affinity_headers(subscription)}
        slot = _push_fallback_budget_slot(request.token_budget)
        try:
            obj = self._send_with_reasoning_update_fallback(payload, headers, request, inserted_index=inserted_index)
        finally:
            effective_budget = _pop_fallback_budget_slot(slot)
        from .responses_ws_pool import cache_usage

        usage = obj.get("usage") or {}
        obj["usage"] = cache_usage(usage, reused=subscription and usage.get("ws_connection_reused") is True,
                                   incremental=subscription and usage.get("incremental_chain_hit") is True)
        fields = response_fields(obj, self.model_name)
        facts = provider_completion_facts(
            fields["text"], fields["tool_use_blocks"], fields["assistant_content_blocks"],
            usage=fields["usage"], stop_reason=fields["stop_reason"],
            stream_end_frame=getattr(obj, "stream_end_frame", None), incomplete=bool(fields.get("runtime_reason")),
        )
        _reject_empty_response(fields, payload.get("tools") or [], request.is_probe, facts)
        return ModelResponse(
            backend=self.name,
            model_call_diagnostic={**responses_call_diagnostic(obj, payload, request), **facts},
            request_token_budget=effective_budget,
            **fields,
        )

    def _align_preserved_effort_budget(self, wire_body: dict, request, *, subscription: bool) -> tuple[object, RequestTokenBudget | None]:
        """当尾部降档项不可用/被拒绝并保留原思考档位时，同步恢复未降档输出预留并重核窗口准入。"""
        legacy = bounded_output_tokens(
            self.max_tokens,
            None,
            configured_ceiling=self.request_output_ceiling(),
        )
        current_budget = request.token_budget
        current_cap = (
            int(request.max_output_tokens)
            if request.max_output_tokens is not None
            else (int(current_budget.output_tokens) if current_budget is not None else legacy)
        )
        target_output = max(current_cap, legacy)
        updated_budget = current_budget
        if current_budget is not None:
            if target_output != current_budget.output_tokens:
                updated_budget = resolve_request_token_budget(
                    input_tokens=current_budget.input_tokens,
                    context_window_tokens=current_budget.context_window_tokens,
                    output_ceiling=target_output,
                    shared_window=current_budget.shared_window,
                    server_managed_output=current_budget.server_managed_output,
                    require_full_output=True,
                    safety_tokens=current_budget.safety_tokens,
                )
            effective_output = bounded_output_tokens(
                self.max_tokens,
                target_output,
                configured_ceiling=self.request_output_ceiling(),
                token_budget=updated_budget,
            )
        else:
            effective_output = bounded_output_tokens(
                self.max_tokens,
                target_output,
                configured_ceiling=self.request_output_ceiling(),
            )
        if not subscription and ("max_output_tokens" in wire_body or request.max_output_tokens is not None):
            wire_body["max_output_tokens"] = effective_output
        updated_max_output = (
            effective_output
            if request.max_output_tokens is not None or updated_budget is not None
            else None
        )
        aligned_request = fast_replace(
            request,
            reasoning_update_effort="",
            max_output_tokens=updated_max_output,
            token_budget=updated_budget,
        )
        return aligned_request, updated_budget

    # LLM: 只按结构化事实判断：档案显式 on/off 优先；auto 按已核对的模型名前缀 gpt-6（OpenAI 文档：GPT-6 及以后
    #   支持用 configuration_update 项改档位且前缀不变）。不是封闭枚举：新模型可在档案里显式声明 on。
    # 函数用途: 这个模型能不能用 configuration_update 项改思考档位。
    def supports_reasoning_update_items(self) -> bool:
        declared = str(getattr(self, "reasoning_update_items", "auto") or "auto").strip().lower()
        if declared in {"on", "off"}:
            return declared == "on"
        with self._reasoning_update_lock:
            if self._reasoning_update_unsupported:
                return False
        from ..settings.model_oauth_schema import SIWC_BASE

        if (
            str((getattr(self, "auth_ref", None) or {}).get("mode") or "") == "chatgpt"
            and str(self.api_base or "").rstrip("/") == SIWC_BASE.rstrip("/")
        ):
            return False
        return str(self.model_name or "").lower().startswith("gpt-6")

    # LLM: 只重放本次新插入尾项的精确拒绝；同一绝对期限、取消及流关闭由原发送边界保留。
    # 函数用途: auto 至多改用一次请求级目标档位，on 严格失败；memo 锁不跨 I/O。
    def _send_with_reasoning_update_fallback(self, payload, headers, request, *, inserted_index: int):
        if inserted_index < 0 or self.reasoning_update_items != "auto":
            return self._send_responses_request(payload, headers, request)
        deadline = (time.monotonic() + request.total_deadline_seconds
                    if request.total_deadline_seconds is not None else None)
        seen = [False]
        observed = fast_replace(
            request,
            on_chunk=_GenerationObserver(request.on_chunk, seen),
            on_thinking_delta=_GenerationObserver(request.on_thinking_delta, seen),
        )
        try:
            return self._send_responses_request(payload, headers, observed)
        except ProviderRequestRejectedError as first:
            if seen[0] or not _is_reasoning_update_rejection(first, payload=payload, inserted_index=inserted_index):
                raise
            with self._reasoning_update_lock:
                self._reasoning_update_unsupported = True
            raise_if_cancelled()
            if is_interrupted():
                raise InterruptedError("Responses compatibility retry interrupted") from first
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise ProviderTimeoutError("Responses compatibility retry deadline exhausted", stage="wall_clock") from first
            fallback = deepcopy(payload)
            del fallback["input"][inserted_index]
            validate_responses_input(fallback["input"])
            subscription = (getattr(self, "auth_ref", None) or {}).get("mode") == "chatgpt"
            try:
                aligned, updated_budget = self._align_preserved_effort_budget(
                    fallback,
                    observed,
                    subscription=subscription,
                )
            except RequestBudgetExceeded as overflow:
                raise overflow from first
            retried = fast_replace(aligned, total_deadline_seconds=remaining)
            _record_fallback_budget(updated_budget)
            try:
                return self._send_responses_request(fallback, headers, retried)
            except BaseException as second:
                raise second from first

    # LLM: 服务端压缩能力只按结构化事实判断：订阅登录（auth_ref.mode == chatgpt，即官方 Codex 同一后端）已真机核实接受
    #   compaction_trigger 项并返回 compaction 项；API Key 的 Responses 端点未核实，先不声明。改动同步 conversation/compact_remote。
    # 函数用途: 这个后端能不能让服务端替我们压缩历史。
    def supports_remote_compaction(self) -> bool:
        from ..settings.model_oauth_schema import SIWC_BASE

        return str((getattr(self, "auth_ref", None) or {}).get("mode") or "") == "chatgpt" and self.api_base != SIWC_BASE

    # LLM: 压缩项只有同一协议、同一端点的后端能读（真机核实 sol/astra 可互读）；检查点里存这份范围，
    #   compact_summary_view 按它判断兼容，不兼容的后端把该检查点当透明、从归档原文重新压缩。
    # 函数用途: 返回服务端压缩项的适用范围（协议 + 端点），不含凭据。
    def provider_compaction_scope(self) -> dict[str, str]:
        return {"protocol": "openai_responses", "endpoint": str(self.api_base or "")}

    # LLM: 流式与 Chat 后端同一个分派入口 request_stream_lines，按被调方签名传首包预算与绝对期限（cabfix 起
    #   HttpBackend 收 options）；直接写旧关键字会让所有 Responses 流式请求 TypeError（17k Linux 车道实测）。
    #   非流式只在有绝对期限时才带关键字，旧替身的三参 request_json 不受影响。同步 test_responses_backend。
    # 函数用途: 把组装好的 Responses 请求发出去（流式边收边转观察者），返回供应商的完整响应对象。
    def _send_responses_request(self, payload: dict, headers: dict, request) -> dict:
        from ..settings.model_oauth_schema import SIWC_BASE

        if self.stream_enabled or (getattr(self, "auth_ref", {}).get("mode") == "chatgpt" and self.api_base == SIWC_BASE):
            payload["stream"] = True
            lines = request_stream_lines(self.request_stream_iter, (
                "/responses", payload, headers, request.first_event_timeout_seconds, request.total_deadline_seconds,
            ))
            try:
                return collect_response(_observe_generation_lines(lines, request.on_chunk), request.on_chunk, request.on_thinking_delta)
            finally:
                lines.close()
        if request.total_deadline_seconds is None:
            return self.request_json("/responses", payload, headers)
        return self.request_json("/responses", payload, headers, total_deadline_seconds=request.total_deadline_seconds)


# LLM: 只检查完整业务工具请求；宿主 is_probe 留给原探测判未证明/不确定，不能按提示/模型/工具名字猜用途。
# 函数用途: 将业务的真正空工具响应标为错误；探测和原生续跑块保持原合同，供应商失败不豁免。
def _reject_empty_response(fields: dict, tools: list, is_probe: bool, facts: dict) -> None:
    if fields.get("runtime_reason") or fields["text"].strip() or fields["tool_use_blocks"]:
        return
    if any(block.get("type") in {"responses_reasoning", "responses_compaction"}
           for block in fields["assistant_content_blocks"]):
        # 保留原生续跑条目，主回合不能把它当成可重复采样的空输出。
        if facts["response_shape"] == "empty_final":
            facts["response_shape"] = "reasoning_only"
        return
    if tools and not is_probe:
        facts["response_shape"] = "empty_final"
        raise ProviderResponseError(
            "Responses 完整响应没有文本或工具调用", error_code="MODEL_EMPTY_RESPONSE", details=facts,
        )


# LLM: 严格读取归一化 HTTP 事实和最终线索引；不看异常文案，也不触碰历史控制项。
# 函数用途: 只有被当前调用插入的 configuration_update 类型被明确拒绝才允许回退。
def _is_reasoning_update_rejection(exc: BaseException, *, payload: dict, inserted_index: int) -> bool:
    if not isinstance(exc, ProviderRequestRejectedError) or type(exc.status_code) is not int or exc.status_code != 400:
        return False
    details = exc.details
    provider = details.get("provider_error") if is_mapping(details) else None
    error = provider.get("error") if is_mapping(provider) else None
    if not is_mapping(error):
        error = provider if is_mapping(provider) else None
    if not is_mapping(error):
        return False
    items = payload.get("input")
    if not (
        isinstance(items, list)
        and type(inserted_index) is int
        and 0 <= inserted_index < len(items)
        and is_mapping(items[inserted_index])
        and items[inserted_index].get("type") == "configuration_update"
    ):
        return False
    code = str(error.get("code") or "").strip()
    param = error.get("param")
    if code in {"invalid_value", "unsupported_value", "unsupported_type"}:
        match = re.fullmatch(r"input(?:\[([0-9]+)\]|\.([0-9]+))\.type", param) if isinstance(param, str) else None
        return bool(match and int(match.group(1) or match.group(2)) == inserted_index)
    if code == "subscription_sharing_unsupported_capability":
        if isinstance(param, str):
            match = re.fullmatch(r"input(?:\[([0-9]+)\]|\.([0-9]+))(?:\.type)?", param)
            if match and int(match.group(1) or match.group(2)) == inserted_index:
                return True
            if "configuration_update" in param.lower():
                return True
        message = error.get("message")
        return isinstance(message, str) and "configuration_update" in message.lower()
    return False


# LLM: 本次请求独占观察状态；原回调及 complete 方法原样代理，不把状态放到共享 backend。
# 类用途: 标记已见生成 delta，阻止部分输出后兼容重放。
class _GenerationObserver:
    # LLM: 状态由本次逻辑调用独占，回调仅借用原展示观察者，不写共享后端。
    # 函数用途: 绑定原回调和是否已经生成的标记。
    def __init__(self, callback, seen):
        self.callback, self.seen = callback, seen

    # LLM: 原观察者仍接收原delta；生成事实单调置位，不能因显示回调缺席而允许重放。
    # 函数用途: 标记已经开始生成，再转发同一增量。
    def __call__(self, delta):
        if delta:
            self.seen[0] = True
        if callable(self.callback):
            self.callback(delta)

    # LLM: 仅代理原complete等观察能力，不创建新的生成或提交入口。
    # 函数用途: 保留原回调对象的附加方法。
    def __getattr__(self, name):
        if name == "complete":
            return self.callback.complete
        return getattr(self.callback, name)


# LLM: 只读已解析运输行的事件类型；工具参数 delta 也禁止重放，解析错误仍交原收集器裁决。
# 函数用途: 即使没有可见正文回调，也识别本次流已经开始生成。
def _observe_generation_lines(lines, observer):
    for line in lines:
        if isinstance(observer, _GenerationObserver):
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                event = None
            if isinstance(event, dict) and str(event.get("type") or "").endswith(".delta"):
                observer.seen[0] = True
        yield line


# LLM: 参考官方 Codex：同一会话的请求带稳定缓存键（宿主绑定的 owner+thread 摘要，不含凭据），让服务商把同一会话
#   路由到同一份提示缓存；只在绑定宿主会话时写入，绝不生成随机键。订阅登录用与 session-id 头相同的 UUID 形态
#   （官方根代理两者相同），其它服务商保持原摘要。改动须同步 test_responses_cache_key。
# 函数用途: 返回要并进 Responses 请求体的缓存键字段；没有绑定会话时返回空字典。
def _session_cache_key(subscription: bool = False) -> dict:
    from .provider_headers import chatgpt_session_uuid, current_provider_affinity

    session = chatgpt_session_uuid() if subscription else current_provider_affinity()
    return {"prompt_cache_key": session} if session else {}


# LLM: 只给订阅登录加：ChatGPT 后端按 session-id 头决定缓存亲和（官方 Codex 每个请求都带），值与 prompt_cache_key 相同；
#   未绑定会话或非订阅登录返回空字典，不改其它服务商的请求头。WebSocket 握手沿用同一份请求头。
# 函数用途: 返回订阅接口的缓存亲和请求头。
def _subscription_affinity_headers(subscription: bool) -> dict:
    from .provider_headers import CHATGPT_SESSION_HEADER_PROTOCOL, chatgpt_session_uuid

    session = chatgpt_session_uuid() if subscription else ""
    return {CHATGPT_SESSION_HEADER_PROTOCOL: session} if session else {}
