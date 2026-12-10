# LLM: 本人只读云文档动作只用当前本人 token，可见性由飞书平台按本人权限裁决（D5）；内容只进本次工具结果，不缓存、不落盘。
#   请求数、耗时、正文和摘录都有上界；可选补充（链接/更新时间、所有者姓名、摘录）失败或超预算只记 coverage，不丢命中、不装作完整。
# 模块用途: 实现 feishu_cloud 的 docs_search（可选答案摘录）、document_text、bitable_tables、bitable_search。
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
from urllib.parse import quote, urlencode

from ..adapter.feishu_cloud import FeishuCloudError, FeishuUserReadError, user_read_error
from ..settings.capability_config import FEISHU_USER_OPTIONAL_SCOPES, FEISHU_USER_SCOPES

_LOGGER = logging.getLogger(__name__)


class DocsReadLimits:
    """本人只读动作的上界；放在类命名空间里，调用方和测试共用同一组数值。"""

    SEARCH_COUNT_DEFAULT = 20
    SEARCH_COUNT_MAX = 50
    # 飞书搜索要求 offset + count < 200。
    SEARCH_WINDOW = 200
    SEARCH_KEY_MAX_CHARS = 200
    EXCERPT_HITS_DEFAULT = 3
    EXCERPT_HITS_MAX = 5
    EXCERPTS_PER_HIT = 3
    # 每条摘录关键词左右各取的字符数。
    EXCERPT_RADIUS_CHARS = 80
    EXCERPT_TOTAL_CHARS = 6000
    EXCERPT_TABLES_PER_HIT = 3
    EXCERPT_RECORDS_PER_TABLE = 20
    EXCERPT_RECORD_FIELDS = 12
    EXCERPT_FIELD_CHARS = 200
    SEARCH_FIELDS_MAX = 20
    SEARCH_TERMS_MAX = 3
    NAME_LOOKUPS_MAX = 10
    DOCUMENT_TEXT_DEFAULT_CHARS = 20000
    DOCUMENT_TEXT_MAX_CHARS = 100000
    PAGE_SIZE_DEFAULT = 20
    PAGE_SIZE_MAX = 100
    VALUE_MAX_CHARS = 1000
    RECORDS_RESULT_MAX_CHARS = 60000
    CURSOR_MAX_CHARS = 4096
    CALL_BUDGET_SECONDS = 60.0
    REQUEST_TIMEOUT_SECONDS = 25.0
    MIN_REQUEST_SECONDS = 2.0
    MAX_REQUESTS = 48
    # 超过宿主 4000 字预览的结果会被外置；docs_search 另给不超过此字数的模型视图，命中、链接与摘录一次可见。
    LIVE_VIEW_MAX_CHARS = 10000


_LIMITS = DocsReadLimits
_DOC_TYPES = ('doc', 'sheet', 'slides', 'bitable', 'mindnote', 'file')
# 动作表与 feishu_cloud_authorization.USER_ONLY_ACTIONS 一致（测试核对）；本模块不反向导入授权层，避免进入导入环。
_FIELDS = {
    'docs_search': frozenset({'search_key', 'docs_types', 'count', 'offset', 'with_excerpts', 'excerpt_hits'}),
    'document_text': frozenset({'resource_token', 'resource_type', 'max_chars', 'char_offset'}),
    'bitable_tables': frozenset({'resource_token', 'resource_type', 'page_size', 'page_token'}),
    'bitable_search': frozenset({'resource_token', 'resource_type', 'table_id', 'keyword', 'search_fields',
                                 'view_id', 'page_size', 'page_token'}),
}
# 各接口所需 scope 取自统一的本人能力表（与默认申请清单、授权指引同源）。
_SCOPES = {
    'search': FEISHU_USER_SCOPES['search_own_docs'],
    'docx': FEISHU_USER_SCOPES['read_own_docx_text'],
    'bitable': FEISHU_USER_SCOPES['read_own_bitable'],
    'wiki': FEISHU_USER_SCOPES['resolve_own_wiki_nodes'],
    'meta': FEISHU_USER_OPTIONAL_SCOPES['read_own_docs_metadata'],
    'contact': FEISHU_USER_SCOPES['resolve_user_names'],
}
# 搜索接口不返回链接；没有元数据权限时按类型拼出通用入口，登录后由飞书跳到企业域名。
_URL_PATHS = {'docx': 'docx', 'doc': 'docs', 'sheet': 'sheets', 'bitable': 'base', 'mindnote': 'mindnotes',
              'slides': 'slides', 'file': 'file', 'wiki': 'wiki'}
_PUBLIC_DOC_ORIGIN = 'https://www.feishu.cn'
_ADVANCED_PERMISSION_NOTE = ('多维表格开启高级权限时，若你没有「可管理」权限，飞书可能返回空数据而不报错；'
                             '确认表里有数据却查不到时，请联系表格管理员。')
# 通讯录「无用户权限 / 无部门权限」：目标用户不在本应用的通讯录权限范围内（本人 token 还叠加授权人的组织架构可见范围）。
_CONTACT_RANGE_CODES = frozenset({40004, 41050})


# LLM: 拒绝只说明字段、期望形状和修法，不替用户补值；网络前抛出时没有任何副作用。
# 类用途: 携带参数拒绝的字段名、期望与 next_action。
class CloudParamError(ValueError):
    def __init__(self, field: str, expected: str, next_action: str):
        super().__init__(f'参数 {field} 无效：{expected}')
        self.field = field
        self.expected = expected
        self.next_action = next_action


class _BudgetExhausted(Exception):
    """本次调用的请求数或时间预算已用完；只用于停止可选补充。"""


def _exact_id(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 256
            and all(c.isascii() and (c.isalnum() or c in '_-') for c in value))


def _plain_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit and not any(ord(c) < 32 for c in value)


def _bounded_int(params: dict, field: str, low: int, high: int, default: int, rule: str, fix: str) -> int:
    value = params.get(field, default)
    if type(value) is not int or not low <= value <= high:
        raise CloudParamError(field, rule, fix)
    return value


# LLM: 纯参数核验，不联网；未声明参数逐个点名拒绝，避免模型以为被忽略的参数生效了。
# 函数用途: 校验本人只读动作的身份、必填编号、分页与摘录参数。
def validate_user_read_params(params: dict) -> None:
    action = params['action']
    if params.get('identity') != 'user':
        raise CloudParamError('identity', '该动作只支持 identity="user"（本人授权）',
            f'改为 {{"action":"{action}","identity":"user",...}}；本人尚未授权时先调用 feishu_auth(action="authorize")。')
    allowed = _FIELDS[action] | {'action', 'identity'}
    extra = sorted(key for key in params if key not in allowed and not key.startswith('__'))
    if extra:
        raise CloudParamError(extra[0], f'{action} 不接受该参数；可用参数为 {sorted(_FIELDS[action])}',
                              f'删除 {extra} 后重试。')
    if action == 'docs_search':
        _validate_docs_search(params)
        return
    _validate_resource(params, 'docx' if action == 'document_text' else 'bitable')
    if action == 'document_text':
        _bounded_int(params, 'max_chars', 1, _LIMITS.DOCUMENT_TEXT_MAX_CHARS, _LIMITS.DOCUMENT_TEXT_DEFAULT_CHARS,
                     f'可选，1 至 {_LIMITS.DOCUMENT_TEXT_MAX_CHARS} 的整数（省略时 {_LIMITS.DOCUMENT_TEXT_DEFAULT_CHARS}）',
                     '改成范围内的整数；更长的正文按返回的 next_char_offset 分段读取。')
        _bounded_int(params, 'char_offset', 0, 10 ** 9, 0, '可选，非负整数（省略时 0）',
                     '从 0 开始读；继续读取时传上次结果的 next_char_offset。')
        return
    _bounded_int(params, 'page_size', 1, _LIMITS.PAGE_SIZE_MAX, _LIMITS.PAGE_SIZE_DEFAULT,
                 f'可选，1 至 {_LIMITS.PAGE_SIZE_MAX} 的整数（省略时 {_LIMITS.PAGE_SIZE_DEFAULT}）', '改成范围内的整数。')
    if 'page_token' in params and not (isinstance(params['page_token'], str) and 0 < len(params['page_token']) <= _LIMITS.CURSOR_MAX_CHARS):
        raise CloudParamError('page_token', '可选，上次结果返回的 next_cursor 原样字符串',
                              '原样传上次的 next_cursor，或省略 page_token 从第一页开始。')
    if action == 'bitable_tables':
        return
    if not _exact_id(params.get('table_id')):
        raise CloudParamError('table_id', '必填，数据表的准确编号（tbl 开头，只含字母、数字、_、-）',
                              '先调用 bitable_tables 取得 items[].table_id，再传入 table_id。')
    if 'keyword' in params and not _plain_text(params['keyword'], _LIMITS.SEARCH_KEY_MAX_CHARS):
        raise CloudParamError('keyword', f'可选，1 至 {_LIMITS.SEARCH_KEY_MAX_CHARS} 个字符的关键词（不含换行等控制字符）',
                              '填入要在记录文本字段里查找的词，或省略 keyword 浏览全部记录。')
    if 'search_fields' in params:
        fields = params['search_fields']
        if 'keyword' not in params:
            raise CloudParamError('search_fields', '仅在提供 keyword 时可用', '补上 keyword，或删去 search_fields。')
        if (not isinstance(fields, list) or not fields or len(fields) > _LIMITS.SEARCH_FIELDS_MAX
                or len(set(fields)) != len(fields) or not all(_plain_text(name, 100) for name in fields)):
            raise CloudParamError('search_fields', f'可选，1 至 {_LIMITS.SEARCH_FIELDS_MAX} 个不重复的字段名称（文本字段）',
                                  '填写数据表里的准确字段名，或省略 search_fields 让宿主在全部文本字段里查找。')
    if 'view_id' in params and not _exact_id(params['view_id']):
        raise CloudParamError('view_id', '可选，视图的准确编号（vew 开头）', '删去 view_id，或填写准确的视图编号。')


def _validate_docs_search(params: dict) -> None:
    if not _plain_text(params.get('search_key'), _LIMITS.SEARCH_KEY_MAX_CHARS):
        raise CloudParamError('search_key', f'必填，1 至 {_LIMITS.SEARCH_KEY_MAX_CHARS} 个字符的搜索关键词（不含换行等控制字符）',
                              '填入要查找的事项名称或关键词，例如 {"action":"docs_search","identity":"user","search_key":"年度预算"}。')
    if 'docs_types' in params:
        kinds = params['docs_types']
        if (not isinstance(kinds, list) or not kinds or len(set(map(str, kinds))) != len(kinds)
                or any(kind not in _DOC_TYPES for kind in kinds)):
            raise CloudParamError('docs_types', f'可选，非空且不重复的类型数组，取值 {list(_DOC_TYPES)}（doc 同时覆盖新旧版文档）',
                                  '删去不支持的类型，或省略 docs_types 搜索全部类型。')
    count = _bounded_int(params, 'count', 1, _LIMITS.SEARCH_COUNT_MAX, _LIMITS.SEARCH_COUNT_DEFAULT,
                         f'可选，1 至 {_LIMITS.SEARCH_COUNT_MAX} 的整数（省略时 {_LIMITS.SEARCH_COUNT_DEFAULT}）', '改成范围内的整数。')
    offset = _bounded_int(params, 'offset', 0, _LIMITS.SEARCH_WINDOW, 0, '可选，非负整数（省略时 0）',
                          '从 0 开始；翻页时传上次结果的 next_offset。')
    if offset + count >= _LIMITS.SEARCH_WINDOW:
        raise CloudParamError('offset', f'offset + count 必须小于 {_LIMITS.SEARCH_WINDOW}（飞书搜索窗口上限），当前为 {offset + count}',
                              '减小 offset 或 count；更靠后的结果请换更具体的关键词或用 docs_types 缩小范围。')
    if 'with_excerpts' in params and type(params['with_excerpts']) is not bool:
        raise CloudParamError('with_excerpts', '可选布尔值 true/false（省略时 false）',
                              '需要正文中的原句证据时传 true，否则省略。')
    if 'excerpt_hits' in params:
        if params.get('with_excerpts') is not True:
            raise CloudParamError('excerpt_hits', '仅在 with_excerpts=true 时可用', '同时设置 "with_excerpts": true，或删去 excerpt_hits。')
        _bounded_int(params, 'excerpt_hits', 1, _LIMITS.EXCERPT_HITS_MAX, _LIMITS.EXCERPT_HITS_DEFAULT,
                     f'可选，1 至 {_LIMITS.EXCERPT_HITS_MAX} 的整数（省略时 {_LIMITS.EXCERPT_HITS_DEFAULT}）', '改成范围内的整数。')


def _validate_resource(params: dict, expected: str) -> None:
    if not _exact_id(params.get('resource_token')):
        raise CloudParamError('resource_token', '必填，飞书对象的准确编号（只含字母、数字、_、-，最长 256），不要传完整网页 URL',
                              '用 docs_search 结果里的 items[].resource_id，或取文档链接最后一段编号；知识库页面用节点编号并加 resource_type="wiki"。')
    if params.get('resource_type', expected) not in {expected, 'wiki'}:
        raise CloudParamError('resource_type', f'可选，取值 "{expected}"，或传入知识库节点编号时用 "wiki"',
                              f'省略 resource_type，或改为 "{expected}"/"wiki"。')


# LLM: 预算只约束可选补充；首个主请求总能发出。每次调用都走同一本人身份请求函数并按本人只读口径重分类错误。
# 类用途: 记录本次调用的请求数与截止时间，统一发出只读请求。
class _ReadSession:
    def __init__(self, adapter, request, requested_scopes=frozenset(), admin=False):
        self.adapter = adapter
        self.request = request
        # 本人授权申请过的 scope（等于部署配置，授权记录已核对一致）；没申请的可选 scope 不发注定失败的请求。
        self.requested_scopes = frozenset(requested_scopes)
        # 调用人是否为有效管理员：允许传惰性判断函数，仅在确实需要通讯录范围提示时才读取绑定。
        self._admin = admin
        self.deadline = time.monotonic() + _LIMITS.CALL_BUDGET_SECONDS
        self.requests = 0

    def is_admin(self) -> bool:
        if callable(self._admin):
            try:
                self._admin = bool(self._admin())
            except Exception as exc:  # noqa: BLE001 可选管理员提示的绑定读取绝不能中断云文档只读。
                _LOGGER.warning(
                    'docs_search admin binding check failed; falling back to plain coverage: exception_type=%s',
                    type(exc).__name__,
                )
                self._admin = False
        return bool(self._admin)

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def call(self, method: str, path: str, body: dict | None = None, *, scopes: tuple[str, ...]) -> dict:
        if self.requests and (self.requests >= _LIMITS.MAX_REQUESTS or self.remaining() < _LIMITS.MIN_REQUEST_SECONDS):
            raise _BudgetExhausted()
        self.requests += 1
        timeout = max(_LIMITS.MIN_REQUEST_SECONDS, min(_LIMITS.REQUEST_TIMEOUT_SECONDS, self.remaining()))
        try:
            return self.request(self.adapter, method, path, body, read_only=True, timeout=timeout)
        except FeishuCloudError as exc:
            raise user_read_error(exc, scopes=scopes) from None


# 类用途: 汇总本次结果的不完整原因（complete=false）与提示说明。
class _Coverage:
    def __init__(self):
        self.reasons: list[dict] = []
        self.notes: list[str] = []

    def reason(self, code: str, message: str, facts: dict | None = None) -> None:
        self.reasons.append({'reason': code, 'message': message, **(facts or {})})

    def public(self) -> dict:
        return {'complete': not self.reasons, 'reasons': self.reasons, 'notes': self.notes}


def _shape_error(what: str) -> FeishuCloudError:
    return FeishuCloudError('FEISHU_CLOUD_RESPONSE_INVALID', f'飞书{what}返回了无法识别的结果，未继续处理。',
                            reason='user_read_shape_invalid', request_stage='response')


def _items(data: dict, what: str, key: str = 'items') -> list[dict]:
    rows = data.get(key)
    if rows is None:
        return []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise _shape_error(what)
    return rows


def _constructed_url(kind: str, token: str) -> str:
    path = _URL_PATHS.get(kind)
    return f'{_PUBLIC_DOC_ORIGIN}/{path}/{token}' if path else ''


def _failure_text(exc: FeishuCloudError) -> dict:
    facts = {'error_code': exc.code, 'error': str(exc)}
    if getattr(exc, 'next_action', ''):
        facts['next_action'] = exc.next_action
    return facts


# LLM: 授权主体只取宿主已核验的本人身份；游标只回放给同一 owner/应用/本人/查询，换人或换查询即拒绝。
# 函数用途: 生成与校验绑定的分页游标（飞书分页 token 加页内偏移）。
def _binding(authority: tuple, query: dict) -> str:
    raw = json.dumps({'authority': list(authority), 'query': query}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _encode_cursor(binding: str, page_token: str, skip: int) -> str:
    raw = json.dumps({'v': 1, 'b': binding, 't': page_token, 's': skip}, separators=(',', ':'))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip('=')


def _decode_cursor(cursor: str, binding: str) -> tuple[str, int]:
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
        if (isinstance(raw, dict) and raw.get('v') == 1 and raw.get('b') == binding
                and isinstance(raw.get('t'), str) and type(raw.get('s')) is int and raw['s'] >= 0):
            return raw['t'], raw['s']
    except (ValueError, TypeError):
        pass
    raise CloudParamError('page_token', '分页游标不属于当前用户的这次查询（或已损坏）',
                          '去掉 page_token 从第一页重新查询，或原样使用同一用户、同一查询上次返回的 next_cursor。')


# LLM: 知识库节点经同一本人请求解析，实际类型必须与动作一致；不把节点元数据当权限。
# 函数用途: 把 wiki 节点编号换成实际 docx/bitable 编号，非 wiki 直接返回原编号。
def _resolve(session: _ReadSession, params: dict, expected: str) -> str:
    token = params['resource_token']
    if params.get('resource_type', expected) != 'wiki':
        return token
    data = session.call('GET', '/wiki/v2/spaces/get_node?' + urlencode({'token': token}), scopes=_SCOPES['wiki'])
    node = data.get('node')
    kind = node.get('resource_type') if isinstance(node, dict) else None
    canonical = node.get('resource_id') if isinstance(node, dict) else None
    if not isinstance(kind, str) or not _exact_id(canonical):
        raise FeishuCloudError('CLOUD_RESOURCE_MAPPING_INVALID', '知识库节点未返回可验证的资源映射。',
                               reason='wiki_mapping_invalid', request_stage='response')
    if kind != expected:
        raise FeishuUserReadError('CLOUD_RESOURCE_TYPE_MISMATCH', f'这个知识库节点实际是 {kind}，不是 {expected}。',
            next_action='docx 用 document_text，bitable 用 bitable_tables/bitable_search，sheet 用 sheet_meta/sheet_read。',
            reason='wiki_type_mismatch')
    return canonical


# LLM: 入口只接已通过 validate_user_read_params 的参数和宿主构造的本人身份请求函数；结果只含本次调用的数据。
# 函数用途: 执行一个本人只读动作，返回可直接序列化的结果（含 coverage 与 request_count）。
def run_user_read(adapter, request, params: dict, *, owner_id: str, requested_scopes=frozenset(), admin=False) -> dict:
    if params['action'] not in _FIELDS:
        raise ValueError('不是本人只读动作。')
    validate_user_read_params(params)
    session = _ReadSession(adapter, request, requested_scopes, admin)
    coverage = _Coverage()
    authority = ('user', owner_id, str(getattr(adapter, 'app_id', '') or ''), str(getattr(adapter, 'actor_id', '') or ''))
    try:
        if params['action'] == 'docs_search':
            result = _docs_search(session, params, coverage)
        elif params['action'] == 'document_text':
            result = _document_text(session, params, coverage)
        elif params['action'] == 'bitable_tables':
            result = _bitable_tables(session, params, coverage, authority)
        else:
            result = _bitable_search(session, params, coverage, authority)
    except _BudgetExhausted:
        # 必需的后续请求（如知识库定位之后的正文读取）来不及发出，整次失败而不是返回半截结果。
        raise FeishuUserReadError('FEISHU_CLOUD_SERVICE_UNAVAILABLE', '飞书响应过慢，本次调用的时间预算已用完。',
                                  next_action='这是只读请求，可稍后用同样参数重试。', reason='call_budget_exhausted') from None
    return {'action': params['action'], **result, 'coverage': coverage.public(), 'request_count': session.requests}


# LLM: 模型视图是完整结果的有序子集：命中按原顺序（带摘录的前 N 篇在前），每条保留 url、resource_id 供引用与续读；
#   放不下的命中只计数并说明在完整结果里，不静默丢弃；完整 JSON 仍由宿主归档。
# 函数用途: 为 docs_search 结果生成有界的紧凑 JSON 模型视图。
def docs_search_live_view(result: dict) -> str:
    def dump(value: object) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))

    head = {key: result[key] for key in ('action', 'query', 'total', 'has_more', 'next_offset') if key in result}
    coverage = result.get('coverage') or {}
    items, omitted = [], 0
    used = len(dump({**head, 'items': [], 'coverage': coverage, 'omitted_items': 0, 'omitted_note': '-' * 40}))
    for row in result.get('items') or []:
        view = {key: row[key] for key in ('title', 'type', 'resource_id', 'url', 'owner_name', 'updated_at',
                                          'excerpt_status') if row.get(key) not in (None, '')}
        if row.get('owner_is_self') and not view.get('owner_name'):
            view['owner_name'] = '本人'
        if not view.get('owner_name') and row.get('owner_id'):
            view['owner_id'] = row['owner_id']
        if row.get('excerpts'):
            view['excerpts'] = [{key: excerpt[key] for key in ('text', 'location', 'record_fields') if key in excerpt}
                                for excerpt in row['excerpts']]
        size = len(dump(view)) + 1
        if omitted or used + size > _LIMITS.LIVE_VIEW_MAX_CHARS:
            omitted += 1
            continue
        items.append(view)
        used += size
    view = {**head, 'items': items, 'coverage': coverage}
    if omitted:
        view.update(omitted_items=omitted, omitted_note=f'另有 {omitted} 个命中未在此显示，完整结果（同一次调用）已归档，可按归档引用读取。')
    return dump(view)


def _docs_search(session: _ReadSession, params: dict, coverage: _Coverage) -> dict:
    count = params.get('count', _LIMITS.SEARCH_COUNT_DEFAULT)
    offset = params.get('offset', 0)
    body = {'search_key': params['search_key'].strip(), 'count': count, 'offset': offset}
    if 'docs_types' in params:
        body['docs_types'] = list(params['docs_types'])
    data = session.call('POST', '/suite/docs-api/search/object', body, scopes=_SCOPES['search'])
    items, skipped = [], 0
    for row in _items(data, '文档搜索', 'docs_entities'):
        token, kind, owner = row.get('resource_id'), row.get('docs_type'), row.get('owner_id')
        if not _exact_id(token) or not isinstance(kind, str) or not kind:
            skipped += 1
            continue
        items.append({'title': str(row.get('title') or ''), 'type': kind, 'resource_id': token,
                      'url': _constructed_url(kind, token), 'url_source': 'constructed',
                      'owner_id': owner if _exact_id(owner) else '', 'owner_name': '', 'updated_at': None})
    if skipped:
        coverage.reason('search_entity_invalid', f'{skipped} 个命中缺少编号或类型，已略过。', {'count': skipped})
    _attach_metadata(session, items, coverage)
    _attach_owner_names(session, items, coverage)
    if params.get('with_excerpts'):
        _attach_excerpts(session, items[:params.get('excerpt_hits', _LIMITS.EXCERPT_HITS_DEFAULT)],
                         params['search_key'].strip(), coverage)
    has_more = data.get('has_more') is True
    next_offset = offset + count if has_more and offset + count < _LIMITS.SEARCH_WINDOW - 1 else None
    if has_more and next_offset is None:
        coverage.reason('search_window_exhausted', f'飞书文档搜索最多返回前 {_LIMITS.SEARCH_WINDOW} 条，后面的命中无法翻到；请换更具体的关键词或用 docs_types 缩小范围。')
    total = data.get('total')
    return {'query': {key: body[key] for key in body} | ({'with_excerpts': True} if params.get('with_excerpts') else {}),
            'items': items, 'has_more': has_more, 'total': total if type(total) is int else None, 'next_offset': next_offset}


# LLM: 元数据接口需要可选的 drive:drive.metadata:readonly，默认不申请：没申请就不发请求，拼出的通用链接照常可用，
#   只记说明、不算结果不完整；部署者申请了却被拒才记不完整原因。补充失败不丢命中。
# 函数用途: 一次批量补齐真实链接、更新时间和缺失标题。
def _attach_metadata(session: _ReadSession, items: list[dict], coverage: _Coverage) -> None:
    if not items:
        return
    fallback = '链接已按类型与编号拼成 https://www.feishu.cn/<类型>/<编号>（登录后跳到企业域名），更新时间留空。'
    if not set(_SCOPES['meta']) <= session.requested_scopes:
        coverage.notes.append(fallback)
        return
    body = {'request_docs': [{'doc_token': row['resource_id'], 'doc_type': row['type']} for row in items], 'with_url': True}
    try:
        data = session.call('POST', '/drive/v1/metas/batch_query?user_id_type=open_id', body, scopes=_SCOPES['meta'])
        metas = _items(data, '文档元数据', 'metas')
    except _BudgetExhausted:
        coverage.reason('metadata_budget_exhausted', '时间或请求预算已用完，未取真实链接与更新时间；' + fallback)
        return
    except FeishuCloudError as exc:
        if exc.code == 'FEISHU_USER_SCOPE_REQUIRED':
            coverage.reason('metadata_scope_missing', '读取真实链接与更新时间需要 drive:drive.metadata:readonly；' + fallback,
                            {'required_scopes': list(_SCOPES['meta'])})
        else:
            coverage.reason('metadata_unavailable', '文档元数据暂时读不到；' + fallback, _failure_text(exc))
        return
    by_token = {meta['resource_id']: meta for meta in metas if _exact_id(meta.get('resource_id'))}
    missing = 0
    for row in items:
        meta = by_token.get(row['resource_id'])
        if meta is None:
            missing += 1
            continue
        url = meta.get('url')
        if isinstance(url, str) and url.startswith('https://') and len(url) <= 2048:
            row['url'], row['url_source'] = url, 'metadata'
        modified = meta.get('latest_modify_time')
        if isinstance(modified, str) and modified.isascii() and modified.isdigit():
            modified = int(modified)
        row['updated_at'] = modified if type(modified) is int and modified > 0 else None
        if not row['title'] and isinstance(meta.get('title'), str):
            row['title'] = meta['title']
    if missing:
        coverage.reason('metadata_partial', f'{missing} 个命中没有取到元数据（无权限或类型不符）；' + fallback, {'count': missing})


# LLM: 姓名只按本人 token 现查、只存在于本次结果；缺通讯录权限时整批留空并给一条说明，不改用机器人身份绕过。
#   本人 open_id 是宿主核验过的授权身份（授权时已与 /authen/v1/user_info 比对）：本人的文档不查通讯录（应用的通讯录
#   权限范围可能连本人都不含），只标 owner_is_self，模型视图显示「本人」；授权记录不存姓名，不为此新增存储。
# 函数用途: 为命中所有者补姓名，查询人数有上限。
def _attach_owner_names(session: _ReadSession, items: list[dict], coverage: _Coverage) -> None:
    self_id = str(getattr(session.adapter, 'actor_id', '') or '')
    owners = list(dict.fromkeys(row['owner_id'] for row in items
                                if row['owner_id'].startswith('ou_') and row['owner_id'] != self_id))
    other_ids = sum(1 for row in items if row['owner_id'] and not row['owner_id'].startswith('ou_'))
    if other_ids:
        coverage.reason('owner_id_not_open_id', f'{other_ids} 个命中的所有者编号不是 open_id，无法查姓名，已留空。', {'count': other_ids})
    names, failed, codes = {}, 0, {}
    for index, owner in enumerate(owners):
        if index >= _LIMITS.NAME_LOOKUPS_MAX:
            rest = len(owners) - index
            coverage.reason('owner_names_truncated', f'本次只查询前 {_LIMITS.NAME_LOOKUPS_MAX} 位所有者的姓名，其余 {rest} 位留空。', {'count': rest})
            break
        try:
            data = session.call('GET', '/contact/v3/users/' + quote(owner, safe='') + '?user_id_type=open_id',
                                scopes=_SCOPES['contact'])
        except _BudgetExhausted:
            rest = len(owners) - index
            coverage.reason('owner_names_budget_exhausted', f'时间或请求预算已用完，其余 {rest} 位所有者姓名留空。', {'count': rest})
            break
        except FeishuCloudError as exc:
            if exc.code == 'FEISHU_USER_SCOPE_REQUIRED':
                coverage.reason('owner_names_scope_missing',
                    '所有者姓名需要通讯录权限 contact:contact.base:readonly、contact:user.base:readonly；'
                    '管理员在开发者后台开通并发布后，用户重新授权（feishu_auth action=authorize）即可显示，本次姓名留空。',
                    {'required_scopes': list(_SCOPES['contact'])})
                break
            failed += 1
            # 只留飞书数值错误码及次数（不含编号、姓名、正文）：范围拒绝、离职、限流靠它区分；无码的失败只计入 count。
            if type(exc.provider_code) is int:
                codes[str(exc.provider_code)] = codes.get(str(exc.provider_code), 0) + 1
            continue
        user = data.get('user')
        name = user.get('name') if isinstance(user, dict) else None
        if isinstance(name, str) and name.strip():
            names[owner] = name.strip()[:100]
        else:
            failed += 1
    for row in items:
        row['owner_name'] = names.get(row['owner_id'], '')
        if self_id and row['owner_id'] == self_id:
            row['owner_is_self'] = True
    if failed:
        message = f'{failed} 位所有者姓名暂不可见，已留空。'
        ranged = sorted(code for code in codes if int(code) in _CONTACT_RANGE_CODES)
        if ranged and session.is_admin():
            message += (f'其中 {sum(codes[code] for code in ranged)} 位被飞书以不在本应用通讯录权限范围内拒绝（错误码 {"、".join(ranged)}）。'
                        '请管理员决定：是否在飞书开发者后台 → 本应用 →「权限管理」→「数据权限」→「通讯录权限范围」加入这些人所在的部门'
                        '（或选择全部成员），再创建并发布新版本；生效后重新搜索即可显示姓名。不扩大则姓名继续留空，命中、链接与更新时间不受影响。'
                        '若范围已包含他们仍被拒，则是管理后台的组织架构可见范围对授权人隐藏了这些人，同样由管理员决定是否放开。')
        coverage.reason('owner_names_partial', message, {'count': failed, 'provider_codes': codes})
        _LOGGER.warning('docs_search owner names unresolved: failed=%d provider_codes=%s',
                        failed, json.dumps(codes, sort_keys=True))


def _search_terms(key: str) -> list[str]:
    parts = [part for part in key.split() if len(part) >= 2 and part != key]
    return list(dict.fromkeys([key, *parts]))[:_LIMITS.SEARCH_TERMS_MAX + 1]


# 类用途: 全次调用共用的摘录字符预算。
class _ExcerptBudget:
    def __init__(self):
        self.left = _LIMITS.EXCERPT_TOTAL_CHARS

    def take(self, text: str) -> str | None:
        if self.left <= 0:
            return None
        piece = text[:self.left]
        self.left -= len(piece)
        return piece


def _windows(text: str, term: str) -> list[tuple[int, int, int]]:
    spans = []
    for match in re.finditer(re.escape(term), text, re.IGNORECASE):
        start = max(0, match.start() - _LIMITS.EXCERPT_RADIUS_CHARS)
        end = min(len(text), match.end() + _LIMITS.EXCERPT_RADIUS_CHARS)
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], end, spans[-1][2])
        else:
            spans.append((start, end, match.start()))
        if len(spans) > _LIMITS.EXCERPTS_PER_HIT:
            break
    return spans[:_LIMITS.EXCERPTS_PER_HIT]


def _snippet(text: str, start: int, end: int) -> str:
    body = ' '.join(text[start:end].split())
    return ('…' if start > 0 else '') + body + ('…' if end < len(text) else '')


# LLM: 摘录只取命中词附近的短窗口，逐条带文档链接与位置；每个命中的读取失败单独记原因，不影响其它命中。
# 函数用途: 为前 N 个命中读取正文（docx 纯文本、多维表格按关键词查记录），生成可引用的原句证据。
def _attach_excerpts(session: _ReadSession, items: list[dict], key: str, coverage: _Coverage) -> None:
    budget = _ExcerptBudget()
    terms = _search_terms(key)
    for index, row in enumerate(items):
        row['excerpts'] = []
        if budget.left <= 0:
            row['excerpt_status'] = 'skipped_budget'
            continue
        try:
            if row['type'] in {'docx', 'doc'}:
                found = _docx_excerpts(session, row, terms, budget)
            elif row['type'] == 'bitable':
                found = _bitable_excerpts(session, row, terms, budget, coverage)
            else:
                row['excerpt_status'] = 'unsupported_type'
                coverage.reason('excerpt_unsupported_type', f'「{row["title"] or row["resource_id"]}」是 {row["type"]}，'
                                '暂不取摘录；表格可用 sheet_meta + sheet_read 读取。', {'resource_id': row['resource_id']})
                continue
        except _BudgetExhausted:
            for rest in items[index:]:
                rest.setdefault('excerpts', [])
                rest['excerpt_status'] = 'skipped_budget'
            coverage.reason('excerpt_budget_exhausted', f'时间或请求预算已用完，还有 {len(items) - index} 个命中没有读取摘录。',
                            {'count': len(items) - index})
            return
        except FeishuCloudError as exc:
            row['excerpt_status'] = 'read_failed'
            coverage.reason('excerpt_read_failed', f'「{row["title"] or row["resource_id"]}」正文读取失败：{exc}',
                            {'resource_id': row['resource_id'], **_failure_text(exc)})
            continue
        row['excerpt_status'] = 'matched' if found else 'no_match'
        if not found:
            coverage.notes.append(f'「{row["title"] or row["resource_id"]}」正文里没有原样出现关键词，命中可能来自标题或飞书分词。')
    if budget.left <= 0:
        coverage.reason('excerpt_chars_exhausted', f'摘录总字数已达上限 {_LIMITS.EXCERPT_TOTAL_CHARS}，后续命中未取摘录。')


def _docx_excerpts(session: _ReadSession, row: dict, terms: list[str], budget: _ExcerptBudget) -> bool:
    data = session.call('GET', '/docx/v1/documents/' + quote(row['resource_id'], safe='') + '/raw_content', scopes=_SCOPES['docx'])
    text = data.get('content')
    if not isinstance(text, str):
        raise _shape_error('文档正文')
    for term in terms:
        spans = _windows(text, term)
        for start, end, position in spans:
            snippet = budget.take(_snippet(text, start, end))
            if snippet is None:
                break
            row['excerpts'].append({'text': snippet, 'matched_term': term, 'url': row['url'], 'location': {
                'kind': 'docx_text', 'char_offset': position, 'line': text.count('\n', 0, position) + 1}})
        if spans:
            return True
    return False


def _value_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool) or value is None:
        return '' if value is None else str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return '、'.join(text for text in (_value_text(item) for item in value[:50]) if text)
    if isinstance(value, dict):
        for key in ('text', 'name', 'full_address', 'link'):
            if isinstance(value.get(key), str):
                return value[key]
        return _value_text(value.get('value')) if 'value' in value else ''
    return ''


def _bitable_excerpts(session: _ReadSession, row: dict, terms: list[str], budget: _ExcerptBudget, coverage: _Coverage) -> bool:
    app = quote(row['resource_id'], safe='')
    tables = [table for table in _items(session.call('GET', f'/bitable/v1/apps/{app}/tables?page_size=20',
                                                     scopes=_SCOPES['bitable']), '数据表列表')
              if _exact_id(table.get('table_id'))]
    if len(tables) > _LIMITS.EXCERPT_TABLES_PER_HIT:
        coverage.reason('excerpt_tables_truncated', f'「{row["title"] or row["resource_id"]}」有 {len(tables)} 张数据表，'
                        f'只在前 {_LIMITS.EXCERPT_TABLES_PER_HIT} 张里找摘录；其余可用 bitable_search 逐表查询。',
                        {'resource_id': row['resource_id']})
    found = False
    for table in tables[:_LIMITS.EXCERPT_TABLES_PER_HIT]:
        table_id = table['table_id']
        fields = _text_fields(session, app, table_id)
        conditions = [{'field_name': name, 'operator': 'contains', 'value': [term]}
                      for term in terms for name in fields][:_LIMITS.SEARCH_FIELDS_MAX]
        if not conditions:
            continue
        data = session.call('POST', f'/bitable/v1/apps/{app}/tables/{quote(table_id, safe="")}/records/search?'
                            + urlencode({'page_size': _LIMITS.EXCERPT_RECORDS_PER_TABLE, 'user_id_type': 'open_id'}),
                            {'filter': {'conjunction': 'or', 'conditions': conditions}, 'automatic_fields': False},
                            scopes=_SCOPES['bitable'])
        for record in _items(data, '记录搜索'):
            if len(row['excerpts']) >= _LIMITS.EXCERPTS_PER_HIT or budget.left <= 0:
                return True
            excerpt = _record_excerpt(record, terms, row, table, budget)
            if excerpt is not None:
                row['excerpts'].append(excerpt)
                found = True
    return found


def _text_fields(session: _ReadSession, app: str, table_id: str) -> list[str]:
    data = session.call('GET', f'/bitable/v1/apps/{app}/tables/{quote(table_id, safe="")}/fields?page_size=100',
                        scopes=_SCOPES['bitable'])
    # 飞书字段类型 1 是文本，contains 过滤在文本字段上有明确语义。
    return [field['field_name'] for field in _items(data, '字段列表')
            if field.get('type') == 1 and _plain_text(field.get('field_name'), 100)][:_LIMITS.SEARCH_FIELDS_MAX]


def _record_excerpt(record: dict, terms: list[str], row: dict, table: dict, budget: _ExcerptBudget) -> dict | None:
    fields = record.get('fields')
    if not isinstance(fields, dict) or not _exact_id(record.get('record_id')):
        return None
    for term in terms:
        for name, value in fields.items():
            text = _value_text(value)
            spans = _windows(text, term)
            if not spans:
                continue
            start, end, _position = spans[0]
            snippet = budget.take(_snippet(text, start, end))
            if snippet is None:
                return None
            # 同一条记录的其它字段（如负责人、状态）通常就是答案，按字段截短后一并给出。
            context = {}
            for other, item in list(fields.items())[:_LIMITS.EXCERPT_RECORD_FIELDS]:
                shown = budget.take(_value_text(item)[:_LIMITS.EXCERPT_FIELD_CHARS])
                if shown is None:
                    break
                context[str(other)] = shown
            return {'text': snippet, 'matched_term': term, 'url': row['url'], 'record_fields': context, 'location': {
                'kind': 'bitable_record', 'table_id': table['table_id'], 'table_name': str(table.get('name') or ''),
                'record_id': record['record_id'], 'field': str(name)}}
    return None


def _document_text(session: _ReadSession, params: dict, coverage: _Coverage) -> dict:
    token = _resolve(session, params, 'docx')
    data = session.call('GET', '/docx/v1/documents/' + quote(token, safe='') + '/raw_content', scopes=_SCOPES['docx'])
    text = data.get('content')
    if not isinstance(text, str):
        raise _shape_error('文档正文')
    offset = params.get('char_offset', 0)
    limit = params.get('max_chars', _LIMITS.DOCUMENT_TEXT_DEFAULT_CHARS)
    if offset > len(text):
        raise CloudParamError('char_offset', f'超过正文总长度 {len(text)}', f'传 0 至 {len(text)} 之间的值。')
    chunk = text[offset:offset + limit]
    end = offset + len(chunk)
    if end < len(text):
        coverage.reason('text_truncated', f'正文共 {len(text)} 字符，本次返回第 {offset}–{end} 字符；继续读取请传 char_offset={end}。',
                        {'next_char_offset': end})
    return {'resource_id': token, 'url': _constructed_url('wiki' if params.get('resource_type') == 'wiki' else 'docx',
                                                          params['resource_token']),
            'url_source': 'constructed', 'text': chunk, 'char_offset': offset, 'returned_chars': len(chunk),
            'total_chars': len(text), 'truncated': end < len(text), 'next_char_offset': end if end < len(text) else None}


def _page_query(params: dict, authority: tuple, query: dict) -> tuple[str, str, int]:
    binding = _binding(authority, query)
    if 'page_token' not in params:
        return binding, '', 0
    token, skip = _decode_cursor(params['page_token'], binding)
    return binding, token, skip


def _bitable_tables(session: _ReadSession, params: dict, coverage: _Coverage, authority: tuple) -> dict:
    page_size = params.get('page_size', _LIMITS.PAGE_SIZE_DEFAULT)
    binding, page_token, _skip = _page_query(params, authority, {
        'action': 'bitable_tables', 'resource_token': params['resource_token'],
        'resource_type': params.get('resource_type', 'bitable'), 'page_size': page_size})
    app = _resolve(session, params, 'bitable')
    query = {'page_size': page_size, **({'page_token': page_token} if page_token else {})}
    data = session.call('GET', f'/bitable/v1/apps/{quote(app, safe="")}/tables?' + urlencode(query), scopes=_SCOPES['bitable'])
    items = [{'table_id': row['table_id'], 'name': str(row.get('name') or ''),
              **({'revision': row['revision']} if type(row.get('revision')) is int else {})}
             for row in _items(data, '数据表列表') if _exact_id(row.get('table_id'))]
    next_token = data.get('next_cursor') if data.get('has_more') is True else ''
    if not items and not next_token:
        coverage.notes.append(_ADVANCED_PERMISSION_NOTE)
    return {'resource_id': app, 'url': _constructed_url('wiki' if params.get('resource_type') == 'wiki' else 'bitable',
                                                        params['resource_token']),
            'url_source': 'constructed', 'items': items, 'has_more': bool(next_token),
            'total': data.get('total') if type(data.get('total')) is int else None,
            'next_cursor': _encode_cursor(binding, next_token, 0) if isinstance(next_token, str) and next_token else None}


def _bitable_search(session: _ReadSession, params: dict, coverage: _Coverage, authority: tuple) -> dict:
    page_size = params.get('page_size', _LIMITS.PAGE_SIZE_DEFAULT)
    keyword = params.get('keyword')
    binding, page_token, skip = _page_query(params, authority, {
        'action': 'bitable_search', 'resource_token': params['resource_token'],
        'resource_type': params.get('resource_type', 'bitable'), 'table_id': params['table_id'],
        'keyword': keyword, 'search_fields': params.get('search_fields'), 'view_id': params.get('view_id'),
        'page_size': page_size})
    app = _resolve(session, params, 'bitable')
    quoted_app, quoted_table = quote(app, safe=''), quote(params['table_id'], safe='')
    body: dict = {'automatic_fields': False}
    if params.get('view_id'):
        body['view_id'] = params['view_id']
    if keyword:
        fields = params.get('search_fields') or _text_fields(session, quoted_app, params['table_id'])
        if not fields:
            coverage.reason('no_searchable_fields', '这张数据表没有可按关键词查找的文本字段；请用 search_fields 指定字段，或去掉 keyword 浏览记录。')
            return {'resource_id': app, 'table_id': params['table_id'], 'items': [], 'has_more': False,
                    'total': None, 'next_cursor': None}
        body['filter'] = {'conjunction': 'or', 'conditions': [
            {'field_name': name, 'operator': 'contains', 'value': [keyword]} for name in fields]}
    query = {'page_size': page_size, 'user_id_type': 'open_id', **({'page_token': page_token} if page_token else {})}
    data = session.call('POST', f'/bitable/v1/apps/{quoted_app}/tables/{quoted_table}/records/search?' + urlencode(query),
                        body, scopes=_SCOPES['bitable'])
    records = _items(data, '记录搜索')
    items, size, consumed = [], 0, skip
    for record in records[skip:]:
        projected = _project_record(record)
        if projected is None:
            consumed += 1
            continue
        cost = len(json.dumps(projected, ensure_ascii=False))
        if items and size + cost > _LIMITS.RECORDS_RESULT_MAX_CHARS:
            break
        items.append(projected)
        size += cost
        consumed += 1
    next_token = data.get('next_cursor') if data.get('has_more') is True and isinstance(data.get('next_cursor'), str) else ''
    if consumed < len(records):
        # 本页没放完：下一次从同一飞书页的剩余记录继续，不跳过任何记录。
        next_cursor = _encode_cursor(binding, page_token, consumed)
        coverage.reason('records_truncated', f'本页记录较大，只返回其中 {len(items)} 条；用 next_cursor 继续读取余下记录。')
    else:
        next_cursor = _encode_cursor(binding, next_token, 0) if next_token else None
    if not items and next_cursor is None:
        coverage.notes.append(_ADVANCED_PERMISSION_NOTE)
    return {'resource_id': app, 'table_id': params['table_id'],
            'url': _constructed_url('wiki' if params.get('resource_type') == 'wiki' else 'bitable', params['resource_token']),
            'url_source': 'constructed', 'items': items, 'has_more': next_cursor is not None,
            'total': data.get('total') if type(data.get('total')) is int else None, 'next_cursor': next_cursor}


def _project_record(record: dict) -> dict | None:
    fields = record.get('fields')
    if not _exact_id(record.get('record_id')) or not isinstance(fields, dict):
        return None
    projected = {}
    for name, value in fields.items():
        text = _value_text(value)
        projected[str(name)[:100]] = text[:_LIMITS.VALUE_MAX_CHARS] + ('…' if len(text) > _LIMITS.VALUE_MAX_CHARS else '')
    return {'record_id': record['record_id'], 'fields': projected}
