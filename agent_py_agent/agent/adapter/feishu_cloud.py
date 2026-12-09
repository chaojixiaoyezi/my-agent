# LLM: 云资源和权限证明共用原 FeishuAdapter 的宿主 token，目标固定官方 API；错误只保留结构化状态，不返回秘密或自动重放未知写入。
# 模块用途: 调用飞书云资源和权限接口，拒绝认证重定向，区分凭据、应用权限、资源权限和限流错误。
from __future__ import annotations

import json
import urllib.error
import urllib.request

from ..common.authenticated_http import open_authenticated_request
from ..common.log_redaction import redact_sensitive_value

API_BASE = 'https://open.feishu.cn/open-apis'
# 飞书云接口单次响应的字节上限，错误体也按同一预算读取。
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


# LLM: code 是宿主稳定错误码；message 只用本地文案，不包含供应商正文或网络异常中的认证数据。
# 类用途: 区分缺凭据、供应商拒绝和未知写入结果。
class FeishuCloudError(RuntimeError):
    # LLM: unknown 仅表示请求可能到达供应商；HTTP/API 数值和固定 reason 不含供应商正文，原操作账不能自动重放写入。
    # 函数用途: 保存可读原因及公开诊断字段，供工具返回明确下一步。
    def __init__(self, code: str, message: str, *, unknown: bool = False,
                 http_status: int = 0, provider_code: int | None = None, reason: str = '', request_stage: str = 'preflight'):
        super().__init__(message)
        self.code = code
        self.unknown = unknown
        self.http_status = http_status
        self.provider_code = provider_code
        self.reason = reason
        self.request_stage = request_stage

    # LLM: 公开字段由本模块产生，绝不复制 URL、响应正文、认证头或异常文本。
    # 函数用途: 返回能用于诊断和恢复判断的最小结构化事实。
    def public_facts(self) -> dict:
        return {'http_status': self.http_status, 'provider_code': self.provider_code,
                'reason': self.reason, 'request_stage': self.request_stage, 'effect_outcome': 'unknown' if self.unknown else 'not_started'}


# LLM: 响应净化先于工具结果和归档；精确秘密的 JSON/URL 编码也移除，字典键不能成为泄露旁路。
# 函数用途: 保留云文档数据结构，删除本次宿主认证回显。
def _clean_response(value, secrets):
    from urllib.parse import quote
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                for variant in (secret, json.dumps(secret, ensure_ascii=True)[1:-1], quote(secret, safe='')):
                    value = value.replace(variant, '[private]')
        return value
    if isinstance(value, dict):
        return {_clean_response(key, secrets): _clean_response(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean_response(item, secrets) for item in value]
    return value


# LLM: 飞书对象编号和分页游标不是认证凭据；投影到公开 ID 字段后仍走通用脱敏及精确宿主秘密清理，不放宽日志规则。
# 函数用途: 避免非秘密的资源编号和游标被误删，保持 wiki 定位、所有者核验及分页可用。
def _public_identifiers(value):
    names = {'obj_token': 'resource_id', 'doc_token': 'resource_id', 'obj_type': 'resource_type',
             'page_token': 'next_cursor', 'spreadsheet_token': 'resource_id', 'docs_token': 'resource_id'}
    if isinstance(value, dict):
        projected = {}
        for key, item in value.items():
            public_key = names.get(key, key)
            if public_key in projected:
                raise ValueError('云资源响应字段冲突')
            projected[public_key] = _public_identifiers(item)
        return projected
    if isinstance(value, list):
        return [_public_identifiers(item) for item in value]
    return value


# LLM: 只接宿主官方路径；HTTP/CLI共用明确拒绝裁决，保留真实状态和阶段；未知写入不重试，read_only仅用于元数据POST。
# 函数用途: 发一次有界云请求，净化成功数据并为失败保留 HTTP/API 原因事实。
def request_cloud_api(adapter, method: str, path: str, body: dict | None = None, *, read_only: bool = False) -> dict:
    if not path.startswith('/') or path.startswith('//') or '..' in path.split('?')[0].split('/'):
        raise ValueError('云接口路径无效')
    token = adapter._get_tenant_access_token()
    if not token:
        raise FeishuCloudError('FEISHU_CREDENTIAL_UNAVAILABLE', '宿主飞书应用凭据不可用，请管理员检查应用配置。')
    data = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
    request = urllib.request.Request(API_BASE + path, data=data, method=method,
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json; charset=utf-8'})
    mutating = method != 'GET' and not read_only
    try:
        with open_authenticated_request(request, timeout=20) as response:
            status = getattr(response, 'status', 0)
            http_status = status if type(status) is int else 0
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError('response too large')
        result = json.loads(raw)
        if not isinstance(result, dict) or type(result.get('code')) is not int:
            raise ValueError('invalid response')
    except urllib.error.HTTPError as exc:
        # 429/5xx 不能据此推断写操作未发生，保留 unknown，不复制供应商正文。
        provider_code = _http_error_code(exc)
        raise _classified_error(exc.code, provider_code, unknown=mutating and (exc.code >= 500 or exc.code == 429) and not _provider_rejection_known(provider_code, path)) from None
    except (OSError, ValueError, TypeError, RecursionError):
        raise FeishuCloudError('FEISHU_CLOUD_RESPONSE_UNKNOWN', '飞书云接口未返回可验证结果；写操作请先读回核对，不能直接重复追加。', unknown=mutating,
                               reason='response_unknown', request_stage='response') from None
    if result['code'] != 0:
        raise _classified_error(http_status, result['code'], unknown=mutating and not _provider_rejection_known(result['code'], path))
    secrets = (token, str(getattr(adapter, 'app_secret', '') or ''))
    try:
        payload = result.get('data')
        if payload is not None and not isinstance(payload, dict):
            raise ValueError('invalid response data')
        return _clean_response(redact_sensitive_value(_public_identifiers(payload or {})), secrets)
    except (ValueError, TypeError, RecursionError):
        raise FeishuCloudError('FEISHU_CLOUD_RESPONSE_UNKNOWN', '云接口响应无法投影；写操作请先读回核对，不能直接重复追加。', unknown=mutating,
                               reason='response_projection_unknown', http_status=http_status, request_stage='response_projection') from None


# LLM: HTTP 错误体只能贡献数值 code；读量有界，其余字段包括 msg、headers 和正文不进入公开错误。
# 函数用途: 在供应商返回 HTTP 错误时保留可分类的 API 错误编号。
def _http_error_code(error: urllib.error.HTTPError) -> int | None:
    try:
        raw = error.read(_MAX_RESPONSE_BYTES + 1)
        payload = json.loads(raw) if len(raw) <= _MAX_RESPONSE_BYTES else None
        value = payload.get('code') if isinstance(payload, dict) else None
        return value if type(value) is int and value != 0 else None
    except (OSError, ValueError, TypeError):
        return None


# LLM: 分类只依官方固定数值或 HTTP 状态，不解析供应商自然语言；429/5xx 未知写入事实由调用方原样传入。
# 函数用途: 区分可修复的凭据、应用 scope、资源协作者、额度和供应商故障。
def _classified_error(http_status: int, provider_code: int | None, *, unknown: bool = False) -> FeishuCloudError:
    details = _provider_error_details(provider_code) or _http_error_details(http_status)
    code, reason, message = details
    return FeishuCloudError(code, message, unknown=unknown, http_status=http_status,
                           provider_code=provider_code, reason=reason, request_stage='provider_response')


# LLM: 官方code优先于HTTP包装，范围/工作表与权限分别报告；副作用是否明确由原动作路径另行裁决，不解析msg。
# 函数用途: 将飞书明确返回的应用和资源错误转换为稳定的宿主诊断。
def _provider_error_details(provider_code: int | None) -> tuple[str, str, str] | None:
    if provider_code == 90202:
        return ('FEISHU_CLOUD_RANGE_INVALID', 'sheet_range_invalid', '飞书表格范围或单元格数据校验失败，请核对准确工作表范围和 values 形状。')
    if provider_code == 90215:
        return ('FEISHU_CLOUD_SHEET_NOT_FOUND', 'sheet_not_found', '飞书找不到指定工作表，请核对 sheet_id 与表格中的实际工作表编号。')
    if provider_code == 90213:
        return ('FEISHU_CLOUD_RESOURCE_FORBIDDEN', 'resource_permission_required', '飞书拒绝表格访问，请检查准确资源和保护范围的编辑权限。')
    if provider_code in {99991672, 99991679}:
        return ('FEISHU_CLOUD_SCOPE_REQUIRED', 'application_scope_required',
            '飞书应用缺少接口权限或用户授权 scope；请管理员在开放平台启用对应权限并发布。')
    if provider_code in {20004, 20006, 99991663, 99991668, 99991677}:
        return ('FEISHU_CLOUD_AUTH_INVALID', 'credential_invalid',
            '飞书认证凭据无效或已过期，请检查宿主应用认证；无需向助手发送密钥。')
    if provider_code in {91403, 91002, 91004}:
        return ('FEISHU_CLOUD_RESOURCE_FORBIDDEN', 'resource_permission_required',
            '飞书拒绝资源访问；请检查应用协作者及本人或当前群的文档权限。')
    if provider_code in {1069604, 91005, 90304, 90305}:
        return ('FEISHU_CLOUD_RESOURCE_NOT_FOUND', 'resource_not_found',
            '飞书资源不存在或已删除，请核对文档编号或知识库链接。')
    if provider_code == 99991403:
        return ('FEISHU_CLOUD_QUOTA_EXCEEDED', 'quota_exceeded',
            '飞书应用本月 API 额度已用完，请管理员检查开放平台额度。')
    return None


# LLM: 缺供应商编号时仅使用 HTTP 标准语义；unknown 由请求副作用和状态共同决定，不暗示已成功或可重放。
# 函数用途: 为认证、授权、限流、故障和拒绝重定向提供明确错误。
def _http_error_details(http_status: int) -> tuple[str, str, str]:
    values = {
        401: ('FEISHU_CLOUD_AUTH_INVALID', 'credential_invalid', '飞书认证凭据无效或已过期，请检查宿主应用认证；无需向助手发送密钥。'),
        403: ('FEISHU_CLOUD_RESOURCE_FORBIDDEN', 'resource_permission_required', '飞书拒绝资源访问；请检查应用协作者及本人或当前群的文档权限。'),
        404: ('FEISHU_CLOUD_RESOURCE_NOT_FOUND', 'resource_not_found', '飞书资源不存在或已删除，请核对文档编号或知识库链接。'),
        429: ('FEISHU_CLOUD_RATE_LIMITED', 'rate_limited', '飞书接口触发频率限制；写入结果可能未知，请先读回核对，勿重复追加。'),
    }
    if http_status in values:
        return values[http_status]
    if http_status >= 500:
        return ('FEISHU_CLOUD_SERVICE_UNAVAILABLE', 'provider_unavailable',
            '飞书服务暂不可用；写入结果可能未知，请先读回核对。')
    if 300 <= http_status < 400:
        return ('FEISHU_CLOUD_REDIRECT_REFUSED', 'redirect_refused',
            '飞书云接口返回重定向，宿主未转发认证信息，请核对官方接口。')
    return ('FEISHU_CLOUD_HTTP_ERROR' if http_status else 'FEISHU_CLOUD_API_DENIED',
            'provider_rejected', '飞书云接口拒绝请求，请按结构化 HTTP 状态和 API 错误编号核查。')


# LLM: 表格参数拒绝只有在原values动作合同内证明未写入；陌生路径不能因同码就获得重放许可。
# 函数用途: 区分明确的供应商拒绝与真正未知写入，HTTP和CLI共用同一事实裁决。
def _provider_rejection_known(provider_code: int | None, path: str) -> bool:
    if _provider_error_details(provider_code) is None:
        return False
    if provider_code not in {90202, 90215}:
        return True
    route = path.split('?', 1)[0]
    return route.startswith('/sheets/v2/spreadsheets/') and (route.endswith('/values') or route.endswith('/values_append') or '/values/' in route)


# LLM: 仅供本人身份只读动作（D5 平台裁决）使用；按官方数值码和 HTTP 状态给出可执行修法，不解析供应商 msg，
#   写入路径和应用身份路径继续用上面的共享分类，不改变它们的错误码或未知写入判断。
# 类用途: 携带本人只读失败的修法与所需 scope，供工具返回 next_action，不含 token、URL 或供应商正文。
class FeishuUserReadError(FeishuCloudError):
    def __init__(self, code: str, message: str, *, next_action: str, http_status: int = 0,
                 provider_code: int | None = None, reason: str = '', required_scopes: tuple[str, ...] = ()):
        super().__init__(code, message, http_status=http_status, provider_code=provider_code,
                         reason=reason, request_stage='provider_response')
        self.next_action = next_action
        self.required_scopes = tuple(required_scopes)

    def public_facts(self) -> dict:
        facts = super().public_facts()
        if self.required_scopes:
            facts['required_scopes'] = list(self.required_scopes)
        return facts


# LLM: 只按数值码/HTTP 状态重分类本人只读失败；读请求没有副作用，限流与未知结果都可直接稍后重试，不提示读回核对。
# 函数用途: 把 403/131006/1254302/1770033/1061045/99991679/99991672 等平台拒绝映射成明确错误码与修法；未覆盖的原样返回。
def user_read_error(error: FeishuCloudError, *, scopes: tuple[str, ...]) -> FeishuCloudError:
    code, status = error.provider_code, error.http_status
    shown = '、'.join(scopes)
    reauthorize = '调用 feishu_auth(action="authorize") 并点击新的授权卡'
    facts = {'http_status': status, 'provider_code': code}
    if code == 99991679:
        return FeishuUserReadError('FEISHU_USER_SCOPE_REQUIRED', f'你的本人授权里没有该接口所需的权限（{shown}）。',
            next_action=f'请用户{reauthorize}；若重新授权后仍报此错，请管理员在飞书开发者后台为应用开通 {shown} 并发布版本。',
            reason='user_scope_required', required_scopes=scopes, **facts)
    if code == 99991672:
        return FeishuUserReadError('FEISHU_USER_SCOPE_REQUIRED', f'飞书应用未开通该接口所需的权限（{shown}）。',
            next_action=f'请管理员在飞书开发者后台「权限管理」开通 {shown} 并发布应用版本，随后用户{reauthorize}。',
            reason='application_scope_required', required_scopes=scopes, **facts)
    if code == 131006:
        return FeishuUserReadError('FEISHU_USER_RESOURCE_FORBIDDEN', '你没有这个知识库节点的阅读权限（131006）。',
            next_action='请知识空间管理员或文档作者为你开通阅读权限后重试；不要改用机器人身份绕过。',
            reason='wiki_permission_denied', **facts)
    if code == 1254302:
        return FeishuUserReadError('FEISHU_USER_RESOURCE_FORBIDDEN', '这个多维表格开启了高级权限，你的角色无权访问这些数据（1254302）。',
            next_action='请多维表格管理员在「高级权限」里把你加入有阅读权限的角色后重试。',
            reason='bitable_role_required', **facts)
    if code == 1770033:
        return FeishuUserReadError('FEISHU_CLOUD_CONTENT_TOO_LARGE', '文档内容超出飞书纯文本接口上限（1770033），无法一次读取。',
            next_action='改用 feishu_cloud(action="document_read", identity="user") 按 page_token 分页读取文档块。',
            reason='content_too_large', **facts)
    if code == 1061045 or status == 429 or error.code == 'FEISHU_CLOUD_RATE_LIMITED':
        return FeishuUserReadError('FEISHU_CLOUD_RATE_LIMITED', '飞书接口繁忙或触发频率限制。',
            next_action='这是只读请求，没有写入副作用；稍等几秒后用同样参数重试即可。',
            reason='rate_limited', **facts)
    if error.code == 'FEISHU_CLOUD_AUTH_INVALID':
        return FeishuUserReadError('FEISHU_USER_AUTH_REQUIRED', '本人飞书授权已失效或过期。',
            next_action=f'请用户{reauthorize}，完成后重试原请求。', reason='user_token_invalid', **facts)
    if status == 403 or error.code in {'FEISHU_CLOUD_RESOURCE_FORBIDDEN', 'FEISHU_CLOUD_API_DENIED'}:
        return FeishuUserReadError('FEISHU_USER_RESOURCE_FORBIDDEN', '飞书拒绝以你的身份读取这份资源：你本人在飞书里没有查看权限。',
            next_action='请资源所有者把文档分享给你，或把你加入能访问它的群/知识空间后重试；不要改用机器人身份绕过。',
            reason='user_permission_required', **facts)
    if error.code == 'FEISHU_CLOUD_RESOURCE_NOT_FOUND':
        return FeishuUserReadError('FEISHU_CLOUD_RESOURCE_NOT_FOUND', '飞书资源不存在、已删除，或编号与动作类型不符。',
            next_action='核对 resource_token（可用 docs_search 结果里的 items[].resource_id）；知识库页面的节点编号请加 resource_type="wiki"。',
            reason='resource_not_found', **facts)
    if error.code == 'FEISHU_CLOUD_RESPONSE_UNKNOWN':
        return FeishuUserReadError('FEISHU_CLOUD_RESPONSE_UNKNOWN', '飞书未返回可验证结果（可能网络中断或响应过大）。',
            next_action='这是只读请求，可稍后重试；若反复出现，请缩小范围（更小的 page_size 或 max_chars）。',
            reason=error.reason or 'response_unknown', **facts)
    return error
