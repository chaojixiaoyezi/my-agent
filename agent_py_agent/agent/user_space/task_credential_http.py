# LLM: 所有秘密只在宿主内存和原加密凭据记录中；send 必须是 web_fetch 原网络门，登录/刷新不允许任意脚本、目标或环境变量。
# 模块用途: 用任务引用执行同源认证及有限会话刷新，保留原HTTP/网络错误供安全回报，不自动重发卡或重做写请求。
from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

from ..capability.runtime_config_reload import capability_config_for_agent
from ..common.json_io import read_json_object_report
from ..conversation.lifecycle_wake_event import protected_resource_check
from ..conversation.tool_approval_scope import (
    ToolApprovalScopeUnavailable,
    tool_approval_scope,
    tool_approval_scope_is_current,
)
from ..tooling.host_output_redaction import credential_echo_variants, turn_credential_redaction
from ..tooling.models import ToolHandlerOutcome
from ..tooling.web_fetch_runtime import RawResponseParts
from . import task_credentials
from .task_credential_cookies import LoginCookieError, LoginCookies, header_values
from .task_credential_forms import assert_credential_record_signature
from .task_credential_schema import credential_ready_expired
from .task_credential_storage import CredentialInputError, read_credential_row
from .task_credential_verification import credential_http_status, credential_response_outcome
from .task_credentials import (
    _cipher,
    _credential_for_use,
    _credential_headers_from_values,
    _credential_mutation,
    _map_credential_use_error,
    _save_credential_row,
    credential_origin,
    credential_path,
    current_credential_actor_scope,
)

# 仅在单次同步 web_fetch 认证执行栈内向调用层回传已就绪秘密，便于异常中断或返回前即时净化。
_active_http_secret_sink: ContextVar[Callable[[Iterable[str]], None] | None] = ContextVar(
    'active_http_secret_sink',
    default=None,
)


@contextmanager
def bind_http_credential_secret_sink(sink: Callable[[Iterable[str]], None] | None):
    """在单次 HTTP 工具调用内绑定实时秘密接收回调，退出时立即复位。"""
    token = _active_http_secret_sink.set(sink)
    try:
        yield
    finally:
        _active_http_secret_sink.reset(token)


class _SingleCallGroupAuthorityAgent:
    """仅在单次发包前 C1 同步授权期内复用同群同次成员快照，不改宿主对象、不跨网络请求缓存。"""

    def __init__(self, agent: object) -> None:
        object.__setattr__(self, '_agent', agent)
        object.__setattr__(self, '_snapshots', {})

    def __getattr__(self, name: str):
        base = object.__getattribute__(self, '_agent')
        if name != 'delivery_service':
            return getattr(base, name)
        delivery = getattr(base, 'delivery_service', None)
        registry = getattr(delivery, 'registry', None)
        if delivery is None or registry is None:
            return delivery
        snapshots = object.__getattribute__(self, '_snapshots')

        def adapter_for(provider: str):
            adapter = registry.adapter_for(provider)
            fn = getattr(adapter, 'group_authority_snapshot', None)
            if not callable(fn):
                return adapter

            def cached_snapshot(chat_id: str):
                key = (provider, chat_id)
                if key not in snapshots:
                    snapshots[key] = dict(fn(chat_id))
                return dict(snapshots[key])

            return SimpleNamespace(
                group_authority_snapshot=cached_snapshot,
                send_control_card=getattr(adapter, 'send_control_card', None),
            )

        return SimpleNamespace(registry=SimpleNamespace(adapter_for=adapter_for))

    def __setattr__(self, name: str, value: object) -> None:
        setattr(object.__getattribute__(self, '_agent'), name, value)


@contextmanager
def _single_group_snapshot_agent(agent: object):
    if getattr(getattr(agent, 'home_paths', None), 'owner_kind', '') == 'group':
        yield _SingleCallGroupAuthorityAgent(agent)
        return
    yield agent


# LLM: 解密前在原owner/origin选择实际凭据并只查一次成员；401写实际引用/代次，选择事实无秘密，GET/HEAD至多原会话刷新。
# 函数用途: 执行当前允许的认证请求，群按本人优先选账号，保存真实失败及净化值，写请求不重放。
def credential_authenticated_request(agent, reference, request, *, send, credential_use=None, expected_material=None):
    capability = capability_config_for_agent(agent)
    if capability is None or not capability.im_task_credentials_enabled:
        raise ValueError('私人凭据认证未启用')
    current = getattr(agent, '_current_run_params', None)
    if current is None:
        raise CredentialInputError(
            'CREDENTIAL_NOT_AUTHORIZED',
            '当前调用缺少活动任务上下文，未使用凭据。',
            stage='execution_scope',
            effect_outcome='not_started',
        )
    try:
        scope = tool_approval_scope(agent, str(current.run_id or current.task_id))
    except ToolApprovalScopeUnavailable:
        raise CredentialInputError(
            'CREDENTIAL_TASK_NOT_ACTIVE',
            '当前任务执行范围不可用，未使用凭据。',
            stage='execution_scope',
            effect_outcome='not_started',
        ) from None
    if not scope.active or not tool_approval_scope_is_current(agent, scope):
        raise CredentialInputError(
            'CREDENTIAL_NOT_AUTHORIZED',
            '原任务执行已失效',
            stage='execution_scope',
            effect_outcome='not_started',
        )
    with _single_group_snapshot_agent(agent) as auth_agent:
        home_paths = getattr(auth_agent, 'home_paths', None)
        if home_paths is None:
            raise CredentialInputError(
                'CREDENTIAL_NOT_AUTHORIZED',
                '当前执行缺少受管用户目录上下文，未使用凭据。',
                stage='execution_scope',
                effect_outcome='not_started',
            )
        try:
            requested_path = credential_path(home_paths.owner_home_dir, reference)
        except ValueError:
            raise CredentialInputError(
                'TOOL_INVALID_ARGUMENTS',
                'credential_ref 格式无效，请传入宿主返回的 cred_<32位十六进制> 引用。',
                stage='preflight',
                effect_outcome='not_started',
                diagnostic={'field': 'credential_ref'},
            ) from None
        try:
            credential_origin(request.url)
        except ValueError:
            raise CredentialInputError(
                'TOOL_INVALID_ARGUMENTS',
                '目标 URL 格式无效，无法核验凭据同源范围。',
                stage='preflight',
                effect_outcome='not_started',
                diagnostic={'field': 'target_url'},
            ) from None
        current_credential_actor_scope(auth_agent)
        initial_row = read_credential_row(requested_path, stage='credential_use')
        if not initial_row:
            raise CredentialInputError(
                'CREDENTIAL_INPUT_UNAVAILABLE',
                '未找到对应的凭据记录；请用 request_credentials 查询可用引用，勿在聊天发送密码。',
                stage='credential_use',
                effect_outcome='not_started',
            )
        try:
            assert_credential_record_signature(auth_agent, initial_row)
            row = _credential_for_use(auth_agent, reference, scope, request.url)
            assert_credential_record_signature(auth_agent, row)
        except ValueError as exc:
            raise _map_credential_use_error(exc) from None
        path = credential_path(home_paths.owner_home_dir, row['credential_ref'])
        selection = _selection_facts(reference, row['credential_ref'], row.get('access_scope', 'task'), row)
        if row['authentication'] == 'collected':
            return _with_credential_selection(_collected_preflight_outcome(reference, row), selection), ()
        expected_generation = int(row.get('generation', 1))
        if callable(credential_use) and bool(getattr(credential_use, '_armed', True)):
            with credential_use(
                reference,
                consumer='http',
                target_url=request.url,
                expected_generation=expected_generation,
            ) as material:
                if expected_material is not None and (
                    material.credential_ref != expected_material.credential_ref
                    or material.generation != expected_material.generation
                    or material.origin != expected_material.origin
                ):
                    raise CredentialInputError("CREDENTIAL_BINDING_INVALID", "本轮卡片已更换，请重新绑定后再运行。",
                                               stage="credential_use", effect_outcome="not_started")
                values = dict(material.values)
                effective_ref = str(material.credential_ref)
                effective_scope = str(material.access_scope)
                generation = material.generation
        else:
            with task_credentials.authorized_credential_material(
                auth_agent,
                reference,
                consumer='http',
                target_url=request.url,
                expected_generation=expected_generation,
            ) as material:
                values = dict(material.values)
                effective_ref = str(material.credential_ref)
                effective_scope = str(material.access_scope)
                generation = material.generation
        if effective_ref != row['credential_ref']:
            path = credential_path(home_paths.owner_home_dir, effective_ref)
            row = read_credential_row(path, stage='credential_use')
            selection = _selection_facts(reference, effective_ref, effective_scope, row)

    turn_red = turn_credential_redaction(agent)
    cipher = _cipher(agent.home_paths.owner_home_dir, existing_only=True)
    outbound_count = 0

    def guarded_send(outbound_request):
        nonlocal outbound_count
        outbound_count += 1
        try:
            return send(outbound_request)
        except CredentialInputError:
            raise
        except Exception as exc:
            _scrub_exception_secrets(exc, secrets)
            if isinstance(exc, OSError):
                from .task_credential_verification import record_credential_usage

                # DNS/连接/超时只记“不可达”，绝不当作密码错误或改写凭据状态。
                record_credential_usage(agent, credential_ref=row.get('credential_ref'), origin=row.get('origin'),
                                        outcome='unreachable', consumer='web_fetch')
            raise

    secrets = list(values.values())
    try:
        config = row.get('auth_config', {})
        if row['authentication'] in {'basic', 'bearer', 'header'}:
            headers, secret_values = _credential_headers_from_values(row, values)
            secrets.extend(secret_values)
            secrets.extend(headers.values())
            auth_req = _authenticated(request, headers, row['origin'])
            _register_pre_send_secrets(turn_red, secrets, credential_use=credential_use)
            result = guarded_send(auth_req)
        elif row['authentication'] == 'signature':
            headers = _signed_headers(config, values, request)
            secrets.extend(headers.values())
            auth_req = _authenticated(request, headers, row['origin'])
            _register_pre_send_secrets(turn_red, secrets, credential_use=credential_use)
            result = guarded_send(auth_req)
        elif row['authentication'] == 'login':
            def register(issued):
                secrets.extend(issued)
                return _register_post_send_secrets(turn_red, issued, credential_use=credential_use)

            for attempt in range(2):
                jar = LoginCookies(config)
                session = _login_headers(agent, path, row, values, request, guarded_send, cipher,
                                         jar=jar, register=register, refresh=bool(attempt), scope=scope,
                                         turn_red=turn_red, credential_use=credential_use, tracked=secrets,
                                         outbound_count_fn=lambda: outbound_count)
                if isinstance(session, ToolHandlerOutcome):
                    return _with_credential_selection(session, selection), tuple(dict.fromkeys(secrets))
                headers = session
                auth_req = _authenticated(request, headers, row['origin'])
                result = _session_send(auth_req, guarded_send, jar, register, business=True)
                # 仅 GET/HEAD 可在明确 401 后刷新一次，写请求始终只发送一次。
                if not attempt and request.method in {'GET', 'HEAD'} and _unauthorized(result):
                    continue
                if config['cookies'] and jar.changed and not _unauthorized(result):
                    updated = dict(headers)
                    jar.apply(updated, request.url, business=True)
                    _save_session(agent, path, row, cipher, jar, updated, rotating=True)
                break
        else:
            raise ValueError('宿主认证方式无效')
        secret_tuple = tuple(dict.fromkeys(secrets))
        result = credential_response_outcome(agent, path, row, result)
        if isinstance(result, RawResponseParts):
            proof = protected_resource_check(current, credential_ref=effective_ref, generation=generation,
                method=request.method, http_status=result.status) if headers else None
            if proof is None or not _confirmed_protected_read(request, result, row):
                proof = None
            if isinstance(result, ProtectedReadResponse):
                # Keep private observation URLs inside the transport/credential boundary.
                result = RawResponseParts(result.status, result.headers, result.body, result.url,
                                          result.credential_selection, protected_resource_check=proof)
            elif result.protected_resource_check is not None:
                result = replace(result, protected_resource_check=proof)
        return _with_credential_selection(result, selection), secret_tuple
    except LoginCookieError as exc:
        raise CredentialInputError('CREDENTIAL_INPUT_UNAVAILABLE', str(exc),
                                   stage='execution', effect_outcome='failed') from None
    finally:
        values.clear()


@dataclass(frozen=True)
class ProtectedReadResponse(RawResponseParts):
    """Host transport result carrying an independently observed anonymous denial."""

    denial_request_url: str = field(kw_only=True, repr=False)
    denial_method: str = field(kw_only=True)
    denial: RawResponseParts = field(kw_only=True, repr=False)


def _confirmed_protected_read(request, result, row):
    if not isinstance(result, ProtectedReadResponse) or not isinstance(result.denial, RawResponseParts):
        return False
    target = _resource_identity(row.get('target_url'))
    return (target is not None and result.denial_method == request.method
            and credential_http_status(result.denial) in (401, 403)
            and all(_resource_identity(url) == target for url in (
                request.url, result.url, result.denial_request_url, result.denial.url,
            )))


def _resource_identity(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        return credential_origin(url), parts.path or '/', parts.query
    except ValueError:
        return None


def _notify_http_secret_sinks(
    secrets: Iterable[str],
    *,
    credential_use: object | None,
    turn_red: object | None,
) -> None:
    clean = tuple(dict.fromkeys(v for v in secrets if isinstance(v, str) and v and v.strip()))
    if not clean:
        return
    sink = _active_http_secret_sink.get()
    if callable(sink):
        sink(clean)
    if credential_use is None:
        return
    use_turn = getattr(credential_use, 'turn_redaction', None)
    with_vals = getattr(getattr(credential_use, 'redaction', None), 'with_credential_values', None)
    if use_turn is turn_red and callable(with_vals) and hasattr(credential_use, '_redaction'):
        credential_use._redaction = with_vals(clean)
        return
    register_values = getattr(credential_use, 'register_values', None)
    if callable(register_values):
        register_values(clean)


def _register_pre_send_secrets(
    turn_red: object,
    secrets: Iterable[str],
    *,
    credential_use: object | None = None,
) -> None:
    """在首个认证 HTTP 请求发出前完成回合脱敏登记；若额度已满则零发包拒绝。"""
    clean = tuple(dict.fromkeys(v for v in secrets if isinstance(v, str) and v and v.strip()))
    if getattr(turn_red, 'withheld', False):
        raise CredentialInputError(
            'CREDENTIAL_INPUT_UNAVAILABLE',
            '当前回合凭据脱敏额度（256 项 / 512 KiB）已满，本次未发送任何认证 HTTP 请求；请开启新回合后继续。',
            stage='runtime_gate',
            effect_outcome='not_started',
        )
    if clean:
        try_reg = getattr(turn_red, 'try_register_values', None)
        try:
            if callable(try_reg):
                accepted = try_reg(clean) is not None
            else:
                turn_red.register_values(clean)
                accepted = not bool(getattr(turn_red, 'withheld', False))
        except ValueError:
            accepted = False
        if not accepted:
            raise CredentialInputError(
                'CREDENTIAL_INPUT_UNAVAILABLE',
                '当前回合凭据脱敏额度（256 项 / 512 KiB）已满，本次未发送任何认证 HTTP 请求；请开启新回合后继续。',
                stage='runtime_gate',
                effect_outcome='not_started',
            )
    _notify_http_secret_sinks(clean, credential_use=credential_use, turn_red=turn_red)


def _register_post_send_secrets(
    turn_red: object,
    secrets: Iterable[str],
    *,
    credential_use: object | None = None,
) -> bool:
    """在登录响应签发新会话凭据后、后续业务请求发出前立即登记；超额返回 False 供调用方扣留输出。"""
    clean = tuple(dict.fromkeys(v for v in secrets if isinstance(v, str) and v and v.strip()))
    _notify_http_secret_sinks(clean, credential_use=credential_use, turn_red=turn_red)
    if not clean:
        return not bool(getattr(turn_red, 'withheld', False))
    try:
        turn_red.register_values(clean)
    except ValueError:
        return False
    return not bool(getattr(turn_red, 'withheld', False))


def _scrub_exception_secrets(exc: BaseException, secrets: Iterable[str]) -> None:
    variants = credential_echo_variants(tuple(v for v in secrets if isinstance(v, str) and v))
    if not variants or not getattr(exc, 'args', None):
        return
    changed = False
    cleaned_args = []
    for item in exc.args:
        if isinstance(item, str):
            updated = item
            for secret in variants:
                if secret in updated:
                    updated = updated.replace(secret, '[private]')
                    changed = True
            cleaned_args.append(updated)
        else:
            cleaned_args.append(item)
    if not changed:
        return
    try:
        if isinstance(exc, OSError) and isinstance(getattr(exc, 'strerror', None), str):
            text = exc.strerror
            for secret in variants:
                text = text.replace(secret, '[private]')
            exc.strerror = text
        exc.args = tuple(cleaned_args)
    except Exception:  # noqa: BLE001
        pass


def _collected_preflight_outcome(requested_ref: str, row: dict) -> ToolHandlerOutcome:
    """未配置 collected 卡在 HTTP 预检零发包、零解密返回有效引用与明确消费路径，不按字段名猜测注入协议。"""
    effective_ref = str(row['credential_ref'])
    field_names = [
        str(item['name'])
        for item in (row.get('fields') or ())
        if isinstance(item, dict) and isinstance(item.get('name'), str)
    ]
    name_set = set(field_names)
    if name_set == {'secret'}:
        configure_call = (
            f'request_credentials(operation="configure", credential_ref="{effective_ref}", authentication="bearer")'
        )
    elif name_set == {'username', 'secret'}:
        configure_call = (
            f'request_credentials(operation="configure", credential_ref="{effective_ref}", authentication="basic")'
            f'（或 authentication="login" 并显式给出同源登录 url、body_fields 与 body_encoding="json"|"form"）'
        )
    else:
        configure_call = (
            f'request_credentials(operation="configure", credential_ref="{effective_ref}", authentication="login", '
            'auth_config={"url": "<同源登录URL>", "body_fields": {...}, "body_encoding": "json"})'
        )
    sample_field = 'secret' if 'secret' in name_set else (field_names[-1] if field_names else 'secret')
    browser_call = f'fill(selector="<控件选择器>", credential_ref="{effective_ref}", field="{sample_field}")'
    script_call = f'run_command(command="<同步查询命令>", credential_ref="{effective_ref}")'
    message = (
        f'凭据 {effective_ref} 已安全保存（authentication=collected），尚未绑定 HTTP 认证方案；'
        f'本次未解密且未发送任何 HTTP 请求（outbound_requests=0）。禁止重新发卡，请复用同一引用选择合适入口：'
        f'1) 明确 HTTP 认证先调用 {configure_call}，再调用 web_fetch；'
        f'2) 网页表单或页面 JS 加密登录改用受控浏览器 browser-lite {browser_call}；'
        f'3) 客户端自定义变换改用同步脚本 {script_call}（从 MY_AGENT_CREDENTIAL_FILE 读取原字段）。'
    )
    return ToolHandlerOutcome(
        'web_fetch',
        False,
        message,
        error_code='CREDENTIAL_BINDING_INVALID',
        effect_outcome='not_started',
        result_envelope={
            'credential_ref': effective_ref,
            'requested_credential_ref': requested_ref,
            'origin': row.get('origin', ''),
            'authentication': 'collected',
            'authentication_configured': False,
            'fields': field_names,
            'outbound_requests': 0,
            'available_consumers': ['configure_http', 'browser_fill', 'run_command'],
            'credential_error': {
                'stage': 'http_preflight',
                'error_code': 'CREDENTIAL_BINDING_INVALID',
                'reason': 'authentication_not_configured',
                'side_effect_state': 'not_started',
            },
        },
        next_action=(
            f'本次 HTTP 零发包（effect_outcome=not_started）。请直接复用 {effective_ref}：'
            f'标准 API 先 {configure_call}；网页登录用 browser-lite {browser_call}；'
            f'自定义变换用 {script_call}。不要重复发送凭据卡。'
        ),
    )


# LLM: 选择事实只含opaque引用、范围、origin/别名与选择原因，绝不含账号、密文或认证头。
# 函数用途: 构造工具/任务日志中的凭据选择事实（R4：显式引用或空间池替代）。
def _selection_facts(requested, effective, access_scope, row):
    import logging

    facts = {
        'schema': 'credential-selection.v1',
        'requested_credential_ref': requested,
        'effective_credential_ref': effective,
        'access_scope': access_scope,
        'selection_reason': 'explicit' if requested == effective else 'space_pool',
        'origin': str(row.get('origin') or ''),
        'alias': str(row.get('alias') or ''),
    }
    logging.getLogger(__name__).info('credential_selection requested_ref=%s effective_ref=%s access_scope=%s reason=%s',
                                     requested, effective, access_scope, facts['selection_reason'])
    return facts


# LLM: 只有宿主认证入口可构造本事实；引用均已原路径校验，绝不复制账号、密文或认证头，不能据展示裁决权限。
# 函数用途: 让工具审计准确记录请求引用与实际使用的凭据（群与owner空间同样记录），便于确认使用了哪个账号。
def _with_credential_selection(response, selection):
    if selection['access_scope'] not in ('group', 'owner'):
        return response
    if isinstance(response, ToolHandlerOutcome):
        return replace(response, result_envelope={**response.result_envelope, 'credential_selection': selection})
    return replace(response, credential_selection=selection) if isinstance(response, RawResponseParts) else response


# LLM: 同名认证头冲突在发送前拒绝；authorization_origin 由原 fetch 逐跳核验，防止跨源 307 携带登录正文。
# 函数用途: 合并宿主认证头并设置本次不可跨源的传输边界。
def _authenticated(request, headers, origin):
    if {key.lower() for key in request.headers} & {key.lower() for key in headers}:
        raise ValueError('不能同时指定同名认证头和凭据引用')
    return replace(request, headers={**request.headers, **headers}, authorization_origin=origin)


# LLM: 签名只组合固定 schema 字段与准确请求事实，不接受表达式或模型提供明文；输出是本次请求秘密的一部分。
# 函数用途: 生成 SHA256 或 HMAC-SHA256 的声明式请求签名头。
def _signed_headers(config, values, request):
    facts = {'method': request.method, 'path': urlsplit(request.url).path or '/',
             'body_sha256': hashlib.sha256(request.data or b'').hexdigest(), 'timestamp': str(int(time.time()))}
    parts = [values[value] if kind == 'field' else facts[value] if kind == 'request' else value
             for part in config['parts'] for kind, value in part.items()]
    payload = ''.join(parts).encode()
    signature = (hmac.digest(values[config['secret_field']].encode(), payload, 'sha256').hex()
                 if config['algorithm'] == 'hmac-sha256' else hashlib.sha256(payload).hexdigest())
    return {config['header']: signature}


def _session_send(request, send, jar, register, *, business=False, login=False):
    def receive(url, headers, follow):
        issued = jar.receive(url, headers)
        if issued and not register(issued):
            raise CredentialInputError('CREDENTIAL_INPUT_UNAVAILABLE',
                '已收到源站 Cookie，但回合脱敏额度已满，已扣留输出。请核对远端结果后在新回合继续。',
                stage='execution', effect_outcome='failed')
        if follow is not None:
            updated = dict(follow.headers)
            jar.apply(updated, follow.url, business=business)
            return updated

    response = send(replace(request, on_intermediate_response=receive))
    if isinstance(response, RawResponseParts):
        if credential_origin(response.url) != request.authorization_origin:
            raise CredentialInputError('CREDENTIAL_BINDING_INVALID',
                '认证响应已离开原卡同源地址，未继续发送。请核对登录页、跳转地址的协议、主机和端口。',
                stage='execution', effect_outcome='failed')
        if not login and header_values(response.headers, 'Set-Cookie'):
            receive(response.url, response.headers, None)
            response = replace(response, headers={k: v for k, v in response.headers.items() if k.lower() != 'set-cookie'})
    return response


def _login_current(row, latest):
    return (latest.get('status') == 'ready' and latest.get('generation') == row['generation']
            and latest.get('ciphertext') == row['ciphertext'] and latest.get('verification_status') != 'rejected'
            and not credential_ready_expired(latest, now=time.time()))


def _save_session(agent, path, row, cipher, jar, headers, *, rotating=False):
    config = row['auth_config']
    valid = not config['cookies'] or ('Cookie' in headers and
                                     (not config['csrf_cookie'] or config['csrf_header'] in headers))
    encoded = jar.dump(headers) if config['cookies'] else headers
    ciphertext = cipher.encrypt(json.dumps(encoded).encode()).decode() if valid else None
    with _credential_mutation(agent, path) as admission:
        latest = read_json_object_report(path, context='credentials.session').payload
        now = time.time()
        if not _login_current(row, latest):
            if rotating:
                return
            raise ValueError('登录期间原凭据已失效')
        # 同代并发响应也不能把较新的登录或轮换覆盖回旧快照。
        if latest.get('session_ciphertext') != row.get('session_ciphertext'):
            return
        if valid:
            deadline = latest['ready_expires_at']
            expiry = latest['session_expires_at'] if rotating else now + config['session_seconds']
            latest.update(session_ciphertext=ciphertext,
                          session_expires_at=min(expiry, deadline) if deadline > 0 else expiry)
            row.update(session_ciphertext=ciphertext, session_expires_at=latest['session_expires_at'])
        else:
            latest.pop('session_ciphertext', None)
            latest.pop('session_expires_at', None)
        _save_credential_row(admission, path, latest)
    jar.changed = False


class _HiddenInput(HTMLParser):
    def __init__(self, name):
        super().__init__()
        self.name = name
        self.value = None

    def handle_starttag(self, tag, attrs):
        if tag == 'input' and self.value is None:
            fields = dict(attrs)
            if (fields.get('type') or '').lower() == 'hidden' and fields.get('name') == self.name:
                self.value = fields.get('value')


def _preflight_value(step, page):
    if 'header' in step:
        values = header_values(page.headers, step['header'])
        token = values[0] if len(values) == 1 else None
    elif 'json_path' in step:
        token = json.loads(page.body)
        for key in step['json_path']:
            token = token[key]
    else:
        parser = _HiddenInput(step['hidden_input'])
        parser.feed(page.body.decode('utf-8', errors='replace'))
        parser.close()
        token = parser.value
    if not isinstance(token, str) or not token.strip() or '\r' in token or '\n' in token:
        raise ValueError('登录页令牌缺失')
    return token


def _browser_hint(row):
    return f'如需网页 JS 或人工验证，请用 browser-lite fill(credential_ref="{row["credential_ref"]}", field=...) 并请用户完成验证。'


def _preflight(row, request, send, jar, register):
    step = row['auth_config']['preflight']
    page = _session_send(replace(request, url=step['url'], method='GET', data=None, headers={},
                                 authorization_origin=row['origin']), send, jar, register)
    status = credential_http_status(page)
    if not isinstance(page, RawResponseParts) or status is None or not 200 <= status < 300:
        code = getattr(page, 'error_code', '') or 'CREDENTIAL_INPUT_UNAVAILABLE'
        reason = f'HTTP {status}' if status else code
        hint = '请核对 preflight.url 及跳转地址，确保与原卡同源且可访问。' + _browser_hint(row)
        return ToolHandlerOutcome('web_fetch', False, f'登录页 GET 未成功（{reason}），未提交账号密码。' + hint,
            error_code=code, effect_outcome='failed', next_action=hint,
            result_envelope={'http_status': status, 'login_request_sent': False})
    try:
        token = _preflight_value(step, page)
    except (ValueError, TypeError, KeyError, RecursionError):
        source = next(k for k in ('hidden_input', 'header', 'json_path') if k in step)
        hint = f'请核对登录页和 preflight.{source}，如需修改配置请用 update。' + _browser_hint(row)
        return ToolHandlerOutcome('web_fetch', False, '登录页未找到声明的非空令牌，未提交账号密码。' + hint,
            error_code='CREDENTIAL_INPUT_UNAVAILABLE', effect_outcome='failed', next_action=hint,
            result_envelope={'http_status': status, 'login_request_sent': False, 'token_source': source})
    if not register([token]):
        return ToolHandlerOutcome('web_fetch', False, '已读取登录页，回合脱敏额度已满，未提交账号密码。请在新回合继续。',
            error_code='CREDENTIAL_INPUT_UNAVAILABLE', effect_outcome='failed',
            result_envelope={'http_status': status, 'login_request_sent': False})
    return token


def _recheck_after_preflight(agent, scope, row, url):
    # GET 可能跨过取消、换卡或成员变更。只复核原引用，不能拿旧明文跟随池里的新卡。
    try:
        latest = _credential_for_use(agent, row['credential_ref'], scope, url)
        assert_credential_record_signature(agent, latest)
    except ValueError:
        latest = {}
    if (latest.get('credential_ref') != row['credential_ref'] or not _login_current(row, latest)
            or latest.get('auth_config') != row['auth_config'] or not tool_approval_scope_is_current(agent, scope)):
        raise CredentialInputError('CREDENTIAL_INPUT_UNAVAILABLE',
            '读取登录页后原任务或凭据授权已失效，未提交账号密码。请在当前会话用 status 核对原引用。',
            stage='credential_recheck', effect_outcome='failed')


def _login_headers(agent, path, row, values, request, send, cipher, *, jar, register, refresh, scope,
                   turn_red, credential_use, tracked, outbound_count_fn):
    config = row['auth_config']
    if credential_origin(config['url']) != row['origin']:
        raise ValueError('登录地址必须同源')
    if 'preflight' in config and credential_origin(config['preflight']['url']) != row['origin']:
        raise CredentialInputError('CREDENTIAL_BINDING_INVALID',
            'preflight.url 与原卡不同源，未发送请求。请核对协议、主机和端口。')
    if not refresh and row.get('session_ciphertext') and time.time() < float(row.get('session_expires_at', 0)):
        headers = json.loads(cipher.decrypt(row['session_ciphertext'].encode()))
        if config['cookies']:
            tracked.extend(jar.restore(headers, request.url))
        if not config['cookies'] or ('Cookie' in headers and
                                      (not config['csrf_cookie'] or config['csrf_header'] in headers)):
            _authenticated(request, headers, row['origin'])
            tracked.extend(_extract_session_secrets(config, headers))
            _register_pre_send_secrets(turn_red, tracked, credential_use=credential_use)
            return headers
        jar.entries.clear()

    if not refresh:
        _register_pre_send_secrets(turn_red, tracked, credential_use=credential_use)
    token = None
    if 'preflight' in config:
        token = _preflight(row, request, send, jar, register)
        if isinstance(token, ToolHandlerOutcome):
            return token
        _recheck_after_preflight(agent, scope, row, request.url)
    body, content_type, encoding = _encode_login_body(config, values, token)
    login = replace(request, url=config['url'], method='POST', data=body,
                    headers={'Content-Type': content_type, **jar.headers(config['url'])},
                    authorization_origin=row['origin'])
    jar.issued = False
    raw_response = _session_send(login, send, jar, register, login=True)
    # 最终登录响应的 Cookie 与 Token 一次登记，额度不足时保留真实提交阶段。
    issued = jar.receive(raw_response.url, raw_response.headers) if isinstance(raw_response, RawResponseParts) else []
    if credential_http_status(raw_response) == 415:
        return _login_415_outcome(row, raw_response, encoding=encoding, content_type=content_type)
    challenge = _login_verification_challenge(row, raw_response)
    if challenge is not None:
        return challenge
    response = credential_response_outcome(agent, path, row, raw_response, login_response=True)
    if isinstance(response, ToolHandlerOutcome):
        if credential_http_status(response) == 401:
            return response
        hint = '请核对登录地址、请求字段和访问权限。' + _browser_hint(row)
        return replace(response, output=response.output + hint, next_action=hint)
    try:
        headers = _session_headers(config, response, jar, request.url)
    except (ValueError, KeyError, TypeError, RecursionError):
        hint = '请核对登录响应中的 token_path、Cookie 和 csrf_cookie。' + _browser_hint(row)
        return ToolHandlerOutcome('web_fetch', False, '登录响应缺少声明的有效会话信息，未判定凭据错误。' + hint,
            error_code='CREDENTIAL_INPUT_UNAVAILABLE', effect_outcome='failed', next_action=hint,
            result_envelope={'http_status': response.status})
    _save_session(agent, path, row, cipher, jar, headers)
    if not register([*issued, *_extract_session_secrets(config, headers)]):
        return _post_login_withheld_outcome(row, response.status, outbound_requests=outbound_count_fn(),
                                            business_request_sent=refresh)
    return headers


def _extract_session_secrets(config, headers):
    secrets = list(headers.values())
    if config['token_path']:
        secrets.append(headers[config['token_header']][len(config['token_prefix']):])
    return secrets


def _post_login_withheld_outcome(
    row: dict,
    http_status: int,
    *,
    outbound_requests: int,
    business_request_sent: bool,
) -> ToolHandlerOutcome:
    """登录请求已发出但新发会话材料超出当前回合脱敏预算时，停止后续业务请求并扣留不可验证输出，保留真实网络副作用事实。"""
    effective_ref = str(row['credential_ref'])
    message = (
        f'登录请求已发送（HTTP {http_status}，outbound_requests={outbound_requests}），'
        '但当前回合凭据脱敏额度（256 项 / 512 KiB）已满，无法对新签发会话凭据提供完整回合脱敏保障；'
        '已扣留后续输出且未继续发送下一条业务请求。请开启新回合后复用同一凭据引用继续。'
    )
    return ToolHandlerOutcome(
        'web_fetch',
        False,
        message,
        error_code='CREDENTIAL_INPUT_UNAVAILABLE',
        failure_stage='execution',
        effect_outcome='failed',
        result_envelope={
            'credential_ref': effective_ref,
            'http_status': http_status,
            'outbound_requests': outbound_requests,
            'credential_error': {
                'stage': 'execution',
                'error_code': 'CREDENTIAL_INPUT_UNAVAILABLE',
                'reason': 'turn_redaction_budget_exhausted',
                'side_effect_state': 'failed',
                'login_request_sent': True,
                'business_request_sent': business_request_sent,
                'output_withheld': True,
            },
        },
        next_action=(
            f'本次已发出 {outbound_requests} 次认证相关 HTTP 请求（effect_outcome=failed，'
            f'business_request_sent={str(business_request_sent).lower()}）；禁止在当前回合原样重试或重发凭据卡，'
            f'请开启新回合复用 {effective_ref}。'
        ),
    )


def _encode_login_body(config: dict, values: dict, token=None) -> tuple[bytes, str, str]:
    """按声明的 body_encoding（缺省 json，可选 form）序列化同源登录字段，不猜字段或客户端加密。"""
    encoding = config.get('body_encoding', 'json')
    if encoding not in {'json', 'form'}:
        raise ValueError('登录请求体编码方式无效')
    payload = {key: values[field] for key, field in config['body_fields'].items()}
    if token is not None:
        payload[config['preflight']['body_field']] = token
    if encoding == 'form':
        return urlencode(payload).encode('utf-8'), 'application/x-www-form-urlencoded', 'form'
    return json.dumps(payload).encode('utf-8'), 'application/json', 'json'


def _login_415_outcome(row: dict, response, *, encoding: str, content_type: str) -> ToolHandlerOutcome:
    """HTTP 415 保留登录请求已发与实际状态码，指引复用同一凭据引用改走浏览器或同步脚本，不判定密码错误也不重发卡。"""
    effective_ref = str(row['credential_ref'])
    error_code = (
        response.error_code
        if isinstance(response, ToolHandlerOutcome) and response.error_code
        else 'TOOL_INVALID_ARGUMENTS'
    )
    message = (
        f'登录请求已发送（POST Content-Type={content_type}，body_encoding={encoding}），'
        f'目标服务返回 HTTP 415（不支持该媒体类型，或要求网页前端加密/特定表单提交）；未判定凭据错误，禁止重发凭据卡或原样重放登录。'
        f'请复用同一凭据引用 {effective_ref} 改走受控浏览器 browser-lite fill(credential_ref="{effective_ref}", field=...) '
        f'或同步前台脚本 run_command(credential_ref="{effective_ref}") 完成登录后再读取受保护资源。'
    )
    return ToolHandlerOutcome(
        'web_fetch',
        False,
        message,
        error_code=error_code,
        effect_outcome='failed',
        result_envelope={
            'http_status': 415,
            'credential_ref': effective_ref,
            'login_attempt': {
                'sent': True,
                'http_status': 415,
                'body_encoding': encoding,
                'content_type': content_type,
                'side_effect_state': 'login_request_sent',
            },
            'fallback_consumers': ['browser_fill', 'run_command'],
        },
        next_action=(
            f'登录请求已发送且返回 HTTP 415（effect_outcome=failed）；禁止重复发卡或原样重试。'
            f'请改用同一凭据 {effective_ref} 调 browser-lite fill(credential_ref="{effective_ref}", field=...) '
            f'或同步 run_command(credential_ref="{effective_ref}")。'
        ),
    )


def _login_verification_challenge(row: dict, response) -> ToolHandlerOutcome | None:
    """识别结构化人工 MFA/CAPTCHA 验证响应，明确报告已到达阶段并阻止重复发送密码卡。"""
    status = credential_http_status(response)
    kind = ''
    if isinstance(response, RawResponseParts) and response.body:
        try:
            parsed = json.loads(response.body)
        except (ValueError, UnicodeError, TypeError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get('captcha_required') is True or parsed.get('challenge_type') == 'captcha':
                kind = 'captcha'
            elif parsed.get('mfa_required') is True or parsed.get('challenge_type') in ('mfa', 'otp', 'totp'):
                kind = 'mfa'
            elif parsed.get('verification_required') is True:
                kind = 'human_verification'
    if not kind and status == 428:
        kind = 'mfa'
    if not kind:
        return None
    effective_ref = str(row['credential_ref'])
    envelope = {
        'credential_ref': effective_ref,
        'verification_challenge': {
            'required': True,
            'kind': kind,
            'stage': 'login_submitted',
            'login_request_sent': True,
        },
    }
    if status is not None:
        envelope['http_status'] = status
    return ToolHandlerOutcome(
        'web_fetch',
        False,
        (
            f'登录请求已提交，源站要求人工验证（{kind}）；原凭据 {effective_ref} 仍保留且未被判定错误，'
            '请向用户说明当前已到达人工验证阶段并请用户完成对应验证，禁止重新发送密码卡。' + _browser_hint(row)
        ),
        error_code='CREDENTIAL_INPUT_UNAVAILABLE',
        effect_outcome='failed',
        result_envelope=envelope,
        next_action=f'登录已提交但源站要求人工验证（{kind}）；请提示用户完成验证，禁止对 {effective_ref} 重新发密码卡。',
    )


# LLM: Header/token/cookie 只从结构化响应解析，禁止换行/framing；不将响应正文或登录结果返回模型。
# 函数用途: 从同源登录响应生成 Cookie、CSRF 与 Token 请求头。
def _session_headers(config, response, jar, url):
    if not isinstance(response, RawResponseParts) or not 200 <= response.status < 300:
        raise ValueError('登录没有成功')
    headers = {}
    if config['token_path']:
        token = json.loads(response.body)
        for key in config['token_path']:
            token = token[key]
        if not isinstance(token, str) or not token or '\r' in token or '\n' in token:
            raise ValueError('登录令牌无效')
        headers[config['token_header']] = config['token_prefix'] + token
    if config['cookies']:
        headers.update(jar.headers(url, business=True))
        if 'Cookie' not in headers or (not jar.issued and not config['token_path']):
            raise ValueError('登录没有返回 Cookie')
        if config['csrf_cookie'] and config['csrf_header'] not in headers:
            raise ValueError('登录没有返回 CSRF Cookie')
    if any('\r' in value or '\n' in value for value in headers.values()):
        raise ValueError('登录认证头无效')
    return headers


# LLM: 复用验证模块的同一typed状态投影；只有明确401允许安全读取请求刷新，不解析正文或从网络异常推断失效。
# 函数用途: 判断原宿主响应是否明确401，拒绝浮点或模型字典冒充HTTP状态。
def _unauthorized(response):
    return credential_http_status(response) == 401
