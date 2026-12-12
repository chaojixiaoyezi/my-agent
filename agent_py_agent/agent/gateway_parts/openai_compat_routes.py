"""OpenAI 兼容协议的薄运输层；身份和执行仍沿原 Gateway owner/租约。"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import uuid
from contextlib import ExitStack
from contextvars import Context
from dataclasses import replace

from ..backends.base import ProviderRequestOptions
from ..backends.provider_headers import _SESSION
from ..conversation.auxiliary_model_call import (
    AuxiliaryModelCallRequest,
    generate_auxiliary_model_response,
)
from ..plugin_host.errors import HostAPIError
from ..plugin_host.schemas import closed, integer, text, validate_object
from ..runtime_errors import runtime_error_report
from ..settings.model_profiles import (
    ModelProfileError,
    execute_model_profile_operation,
    selected_model_config,
)
from ..settings.model_scope import (
    ModelScopeDependencies,
    model_dependencies_scope,
    prepare_model_dependencies,
)

# 模型网关连通性探测允许的最大输出 token 数。
LLM_GATEWAY_TEST_MAX_OUTPUT_TOKENS = 16
# 兼容接口单次请求允许携带的消息条数上限。
OPENAI_COMPAT_MAX_MESSAGES = 512
# 兼容接口单个流式分块包含的字符数上限。
OPENAI_COMPAT_STREAM_CHUNK_CHARS = 2048


_CHAT_MESSAGE = closed(
        {
            "role": {"type": "string", "enum": ["system", "user", "assistant", "tool"]},
            "content": {
                "oneOf": [
                    {"type": "string", "maxLength": 1048576},
                    {
                        "type": "array",
                        "maxItems": 64,
                        "items": closed({
                            "type": {"type": "string", "enum": ["text"]},
                            "text": {"type": "string", "maxLength": 1048576},
                        }),
                    },
                ]
            },
        },
        {"name": text(64)},
    )

CHAT_PARAMS = closed(
    {
        "model": text(128, minimum=1),
        "messages": {"type": "array", "items": {"$ref": "#/$defs/ChatMessage"}, "maxItems": 512},
    },
    {
        "temperature": {"type": "number", "minimum": 0.0, "maximum": 2.0},
        "top_p": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "max_tokens": integer(1048576, minimum=1),
        "stop": {"type": "array", "items": text(256), "maxItems": 4},
        "thread_affinity": text(128),
        "user": text(128),
    },
)
CHAT_PARAMS["$defs"] = {"ChatMessage": _CHAT_MESSAGE}


def affinity_key(owner_id, value):
    """客户端会话值只生成 owner 范围哈希，不授予会话或其他 owner 的访问权。"""
    if not isinstance(value, str) or len(value) > 128 or any(ord(c) < 32 for c in value):
        raise HostAPIError('INVALID_SCHEMA', 400)
    return hashlib.sha256((owner_id + ':' + value).encode()).hexdigest() if value else ''


def validate_request(body):
    """在任何模型调用前校验闭合 DTO；流式运输选项不进入业务参数。"""
    if not isinstance(body, dict):
        raise HostAPIError('INVALID_SCHEMA', 400)
    clean = dict(body)
    stream = clean.pop('stream', False)
    n = clean.pop('n', 1)
    if type(stream) is not bool or type(n) is not int or n != 1 or 'tools' in clean or 'functions' in clean:
        raise HostAPIError('INVALID_SCHEMA', 400)
    clean = validate_object(clean, CHAT_PARAMS)
    if not clean['messages'] or len(clean['messages']) > OPENAI_COMPAT_MAX_MESSAGES:
        raise HostAPIError('INVALID_SCHEMA', 400)
    return clean, stream


def resolve_profile(agent, requested=None):
    """仅从本人 /model 的可用聊天档案解析编号或唯一名称，不接受目录外供应商模型名。"""
    try:
        listing = execute_model_profile_operation(agent, 'list', {})
        requested = requested or listing.get('selected')
        rows = [row for row in listing.get('profiles', []) if row.get('available', False)]
        exact = [row for row in rows if row['id'] == requested]
        matches = exact or [row for row in rows if requested in (row.get('model_name'), row.get('display_name'))]
        if len(matches) != 1:
            raise HostAPIError('RESOURCE_NOT_FOUND', 404)
        profile_id = matches[0]['id']
        return profile_id, selected_model_config(agent, profile_id=profile_id)
    except ModelProfileError:
        raise HostAPIError('RESOURCE_NOT_FOUND', 404) from None


class _CallBackend:
    """请求局部适配器只覆盖亲和头和输出上限，不改共享 backend 或其他会话绑定。"""
    def __init__(self, backend, affinity, output_cap):
        if not affinity and getattr(backend, 'session_header', ''):
            from copy import copy

            # 空会话必须连动态头名称一起关闭；只改本次副本，保留共享后端原配置和严格校验。
            backend = copy(backend)
            backend.session_header = ''
        self.backend, self.affinity, self.output_cap = backend, affinity, output_cap

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def generate(self, prompt, *, messages=None, on_chunk=None, request_options=None):
        from ..conversation.auxiliary_model_call import _accepts_keyword

        # 本接口只接受普通消息生成的三个请求级选项，不扩张为任意后端参数入口。
        kwargs = {'messages': messages} if messages is not None else {}
        options = request_options or ProviderRequestOptions()
        if self.output_cap is not None:
            options = replace(options, max_output_tokens=self.output_cap)
        if _accepts_keyword(self.backend.generate, 'request_options'):
            kwargs['request_options'] = options
        if on_chunk is not None and _accepts_keyword(self.backend.generate, 'on_chunk'):
            kwargs['on_chunk'] = on_chunk
        # auxiliary 的通用 scope 会生成临时会话；在真实发送边界恢复本接口明确的有/无亲和语义。
        token = _SESSION.set(self.affinity)
        try:
            return self.backend.generate(prompt, **kwargs)
        finally:
            _SESSION.reset(token)


def execute(owner, body, headers=None, *, request_id='', admission_key='', quota_config=None):
    """在全新 Context 中使用准确 owner 的原账本；所有退出路径释放原 Gateway 准入槽。"""
    from .request_worker import AdmissionLimits, admission

    clean, _stream = validate_request(body)
    request_id = request_id or uuid.uuid4().hex
    headers = headers or {}
    value = headers.get('X-Session-Id', clean.get('thread_affinity', ''))
    affinity = affinity_key(owner.home_paths.owner_id, value)
    limits = AdmissionLimits.from_config(quota_config or owner.config)
    key = admission_key or owner.home_paths.owner_id
    reason = admission.try_acquire_report(key, limits.user_inflight, limits.global_inflight,
        owner_limit=limits.owner_inflight)
    if reason:
        raise HostAPIError('RATE_LIMITED', 429)
    try:
        return Context().run(_generate, owner, clean, affinity, request_id)
    finally:
        admission.release(key)


def _generate(agent, body, affinity, request_id):
    """冻结档案及本次采样参数，复用原辅助调用记账；不创建/选择/改写聊天线程。"""
    profile_id, config = resolve_profile(agent, body['model'])
    overrides = {name: body[name] for name in ('temperature', 'top_p') if name in body}
    cap = body.get('max_tokens')
    if cap is not None:
        configured = getattr(config, 'max_tokens', 0)
        cap = min(cap, configured) if configured and configured > 0 else cap
        overrides['max_tokens'] = cap
    if overrides:
        config = replace(config, **overrides)
    dependencies = prepare_model_dependencies(agent, config)
    if dependencies is None:
        # 轻量宿主可通过调用局部视图使用同一 ledger；不向原对象热写 config/backend。
        from copy import copy
        local = copy(agent)
        local.config = config
        local.backend = _CallBackend(agent.backend, affinity, cap)
        return _invoke(local, body, profile_id, request_id)
    values = dict(dependencies.values)
    values['backend'] = _CallBackend(values['backend'], affinity, cap)
    bound = ModelScopeDependencies(agent, tuple(values.items()), dependencies.selection)
    with model_dependencies_scope(agent, bound):
        return _invoke(agent, body, profile_id, request_id)


def _invoke(agent, body, profile_id, request_id):
    from ..contracts.provider_usage import (
        input_token_usage,
        output_token_usage,
        reported_cache_read_token_usage,
    )

    response = generate_auxiliary_model_response(AuxiliaryModelCallRequest(
        agent=agent, prompt='', messages=body['messages'], request_id=request_id, purpose='openai_compat'))
    text = str(getattr(response, 'text', '') or '')
    for stop in body.get('stop', []):
        position = text.find(stop)
        if position >= 0:
            text = text[:position]
    prompt_tokens = max(0, int(input_token_usage(response) or 0))
    output_tokens = max(0, int(output_token_usage(response) or 0))
    cached = max(0, int(reported_cache_read_token_usage(response) or 0))
    finish = ('length' if getattr(response, 'truncated', False)
              or getattr(response, 'stop_reason', '') in {'max_tokens', 'length'} else 'stop')
    return {'id': 'chatcmpl-' + request_id, 'object': 'chat.completion', 'created': int(time.time()),
        'model': body['model'], 'model_profile_id': profile_id,
        'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': text}, 'finish_reason': finish}],
        'usage': {'prompt_tokens': prompt_tokens, 'completion_tokens': output_tokens,
                  'total_tokens': prompt_tokens + output_tokens, 'cached_tokens': cached}}


def test_gateway(owner, params=None, *, headers=None, request_id='', admission_key='', quota_config=None):
    """HTTP 和业务动作共用的微小连接测试；正文只随响应返回，不写消息或诊断 metadata。"""
    params = params or {}
    profile_id, config = resolve_profile(owner, params.get('model_profile_id'))
    started = time.monotonic()
    result = execute(owner, {'model': profile_id, 'messages': [{'role': 'user', 'content': 'Reply OK.'}],
        'max_tokens': LLM_GATEWAY_TEST_MAX_OUTPUT_TOKENS}, headers,
        request_id=request_id, admission_key=admission_key, quota_config=quota_config)
    return {'ok': True, 'model': config.model_name, 'model_profile_id': profile_id,
        'latency_ms': max(0, int((time.monotonic() - started) * 1000)),
        'output_preview': result['choices'][0]['message']['content'][:500]}


def stream_frames(result):
    """辅助调用无增量文本回调，因此只对完成结果做有界分块，运输层必须标明 buffered。"""
    import json

    base = {key: result[key] for key in ('id', 'created', 'model')}
    base['object'] = 'chat.completion.chunk'
    choice = result['choices'][0]
    deltas = [{'role': 'assistant'}]
    text = choice['message']['content']
    deltas.extend({'content': text[i:i + OPENAI_COMPAT_STREAM_CHUNK_CHARS]}
        for i in range(0, len(text), OPENAI_COMPAT_STREAM_CHUNK_CHARS))
    for delta in deltas:
        yield ('data: ' + json.dumps({**base, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
            ensure_ascii=False) + '\n\n').encode()
    yield ('data: ' + json.dumps({**base, 'choices': [{'index': 0, 'delta': {},
        'finish_reason': choice['finish_reason']}]}, ensure_ascii=False) + '\n\n').encode()
    yield b'data: [DONE]\n\n'


def send_error(handler, status, code, details=None):
    """只返回固定结构码，绝不把后端异常文本、请求正文或凭据写回；details仅放宿主选定的标量。"""
    category = {400: 'invalid_request_error', 401: 'authentication_error', 403: 'permission_error',
        404: 'not_found_error', 429: 'rate_limit_error'}.get(status, 'api_error')
    if status == 413:
        category = 'invalid_request_error'
    error = {'message': code, 'type': category, 'code': code, 'param': None}
    if details:
        error['details'] = details
    handler._send_json(status, {'error': error})


# LLM: 与后台循环同一行前缀与报告结构，进入/status噪声统计；打印失败不得影响已决定的错误响应。
# 函数用途: 把兼容入口的未预期异常写成宿主stderr结构化诊断。
def _report_unexpected_error(exc):
    try:
        report = runtime_error_report(exc, context='gateway.openai_compat')
        report['worker_id'] = 'http'
        print('[gateway-loop-error] ' + json.dumps(report, ensure_ascii=False, sort_keys=True), file=sys.stderr)
    except Exception:
        pass


def reject_untrusted(handler, middleware):
    from ..auth.middleware import _handler_peer_ip

    peer = _handler_peer_ip(handler)
    if middleware.check_trusted(handler.headers, peer):
        return False
    code = middleware.edge_identity_error(handler.headers)
    send_error(handler, 403 if code else 401, code or 'CAPABILITY_DENIED')
    return True


def _lease_owner(server, owner, stack):
    from .managed_owner_runtime import managed_local_user_id, managed_owner_pool_for_agent
    from .request_worker import _resolve_request_agent_for_owner

    base = getattr(server, 'agent', None)
    if base is None:
        raise HostAPIError('HOST_NOT_READY', 503)
    try:
        if managed_local_user_id(base.home_paths.root, owner) is not None:
            return stack.enter_context(managed_owner_pool_for_agent(base).acquire_pinned(owner))
        return _resolve_request_agent_for_owner(base, owner, stack)
    except RuntimeError:
        raise HostAPIError('HOST_NOT_READY', 503) from None


class _SourceDenial:
    def __init__(self, handler, denial):
        self._handler = handler
        self._denial = denial

    def __getattr__(self, name):
        return getattr(self._handler, name)

    def _send_json(self, status, body):
        self._denial.update(status=status, body=body)


def _require_compat_transport(handler):
    from ..auth.middleware import require_trusted_source
    headers = getattr(handler, 'headers', None)
    if headers is None:
        raise HostAPIError('CAPABILITY_DENIED', 403)
    denial = {}

    if require_trusted_source(_SourceDenial(handler, denial)):
        body = denial.get('body', {})
        code = body.get('error_code', 'CAPABILITY_DENIED') if isinstance(body, dict) else 'CAPABILITY_DENIED'
        if not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', code):
            code = 'CAPABILITY_DENIED'
        error = HostAPIError(code, denial.get('status', 403))
        error.details = {
            'reason': 'compat_transport_authentication_rejected',
            'next_action': '当前客户端凭据或边缘身份已无效；在原宿主重新连接以刷新凭据，核对登录身份后重新发起。不要修改 owner_id 或借其它客户端绕过。',
            'retry_same_request': False}
        raise error


def _check_source(handler):
    from urllib.parse import urlsplit

    _require_compat_transport(handler)
    headers = handler.headers
    origin = headers.get('Origin')
    if origin is not None:
        parsed = urlsplit(origin)
        if parsed.scheme not in {'http', 'https'} or parsed.netloc != headers.get('Host'):
            raise HostAPIError('CAPABILITY_DENIED', 403)
    return True


def _read_json(handler):
    from ..plugin_host.schemas import REQUEST_MAX_BYTES, strict_json
    headers = getattr(handler, 'headers', None)
    if headers is None:
        raise HostAPIError('INVALID_SCHEMA')
    lengths = headers.get_all('Content-Length', [])
    if (len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,10}', lengths[0])
            or headers.get('Transfer-Encoding') is not None
            or headers.get('Content-Encoding') is not None
            or headers.get_content_type() != 'application/json'):
        raise HostAPIError('INVALID_SCHEMA')
    length = int(lengths[0])
    if length > REQUEST_MAX_BYTES:
        raise HostAPIError('PAYLOAD_TOO_LARGE', 413)
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise HostAPIError('INVALID_SCHEMA')
    return strict_json(raw)


def _handle(handler, server, *, testing=False):
    from ..plugin_host.schemas import closed, text, validate_object
    from .control_service import resolve_gateway_scope_owner
    from .http_handlers import _gateway_control_scope, _request_channel

    try:
        if server is None or getattr(server, 'agent', None) is None:
            raise HostAPIError('HOST_NOT_READY', 503)
        if not _check_source(handler):
            return
        if not getattr(server.agent.config, 'openai_compat_gateway_enabled', False):
            send_error(handler, 404, 'RESOURCE_NOT_FOUND')
            return
        body = _read_json(handler)
        if testing:
            body = validate_object(body, closed({}, {"model_profile_id": text(128)}))
        else:
            validate_request(body)
        # 模型 body 的 user 只是兼容标签，不进入身份、owner 或会话解析。
        user, channel = _request_channel(handler)
        scope = _gateway_control_scope(handler, {}, user_id=user, channel=channel)
        owner = resolve_gateway_scope_owner(server.agent, scope)
        with ExitStack() as stack:
            agent = _lease_owner(server, owner, stack)
            if not getattr(agent.config, 'openai_compat_gateway_enabled', False):
                send_error(handler, 404, 'RESOURCE_NOT_FOUND')
                return
            kwargs = {'admission_key': user, 'quota_config': server.agent.config}
            if testing:
                result = test_gateway(agent, body, **kwargs)
            else:
                result = execute(agent, body, handler.headers, **kwargs)
        if not testing and body.get('stream', False):
            _send_stream(handler, result)
        else:
            handler._send_json(200, result)
    except HostAPIError as error:
        send_error(handler, error.status, error.code)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return
    except Exception as exc:
        _report_unexpected_error(exc)
        send_error(handler, 500, 'HOST_NOT_READY', details={'exception_type': type(exc).__name__})


def _send_stream(handler, result):
    from .http_service import _is_client_disconnect_error

    handler.close_connection = True
    try:
        handler.send_response(200)
        handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        handler.send_header('X-My-Agent-Stream-Mode', 'buffered')
        handler.send_header('Cache-Control', 'no-cache')
        handler.send_header('Connection', 'close')
        handler.end_headers()
        for frame in stream_frames(result):
            handler.wfile.write(frame)
            handler.wfile.flush()
    except OSError as error:
        if not _is_client_disconnect_error(error):
            raise


def handle_openai_chat_completions(handler, server):
    _handle(handler, server)


def handle_llm_gateway_test(handler, server):
    _handle(handler, server, testing=True)
