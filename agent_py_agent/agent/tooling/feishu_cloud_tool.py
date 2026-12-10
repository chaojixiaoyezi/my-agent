# LLM: 云入口属于原 ToolRegistry；准确 owner 许可或实时本人/群证明、网络上界和原操作账共同裁决，不暴露应用秘密或任意 HTTP。
# 模块用途: 让主子代理使用本人或群已共享的飞书资源，宿主定位 wiki、核验权限并返回明确错误。
from __future__ import annotations

import json
from urllib.parse import quote, urlencode

from ..adapter.feishu_cloud import FeishuCloudError, request_cloud_api, user_read_error
from ..capability.runtime_config_reload import (
    capability_config_for_agent,
    deployment_capability_config,
)
from ..settings.capability_config import FEISHU_USER_SCOPES
from ..user_space.feishu_cloud_authorization import (
    CLOUD_OPERATIONS,
    PLATFORM_READ_AUTHORIZATION,
    READ_ACTIONS,
    USER_ONLY_ACTIONS,
    authorize_cloud_resource,
    resolve_cloud_resource,
)
from ..user_space.feishu_cloud_authorization import (
    WRITE_ACTIONS as WRITE_ACTIONS,
)
from ..user_space.feishu_sheet_authorization import authorize_sheet_write
from ..user_space.feishu_sheet_verification import verify_sheet_write
from ..user_space.owner_policy import resolve_effective_owner_policy
from ..user_space.resource_grants import (
    normalized_resource_grant,
    read_resource_grants,
    resource_operation_allowed,
)
from .feishu_cloud_reads import (
    CloudParamError,
    DocsReadLimits,
    docs_search_live_view,
    run_user_read,
    validate_user_read_params,
)
from .models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    TimeoutPolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolModelHints,
    ToolModelSpec,
    ToolParameterCondition,
    ToolRuntimePolicy,
    TrustedParameterBinding,
)

_TYPES = {op.action: op.resource_type for op in CLOUD_OPERATIONS.values()}
# 本人身份读旧动作时平台按这些 scope 裁决；缺权限报错时据此告诉用户/管理员开通哪一项。
_USER_READ_SCOPES = {'sheet_meta': FEISHU_USER_SCOPES['read_own_sheets'], 'sheet_read': FEISHU_USER_SCOPES['read_own_sheets'],
                     'document_read': FEISHU_USER_SCOPES['read_own_docx_text'],
                     'wiki_resolve': FEISHU_USER_SCOPES['resolve_own_wiki_nodes']}


# LLM: schema 与 API 计划共用准确动作；数据只作为供应商载荷，不能成为 owner、凭据、URL 或授权配置。
# 函数用途: 构造模型可见的准确资源接口，不开放配置或请求头参数。
def _model_spec() -> ToolModelSpec:
    limits = DocsReadLimits
    return ToolModelSpec(name='feishu_cloud', description=(
        '使用宿主凭据读写本人或当前群已共享的飞书云资源，或管理员准确授权的资源。'
        'sheet_meta 查询电子表格的所有工作表标签页（返回 sheet_id、title、行列数，未知 sheet_id 时先调此动作，勿盲猜 Sheet1）；'
        'sheet_read 读范围，sheet_append 追加行，sheet_update 更新范围（多行数据请合并为一次二维 values 批量写入，勿逐行调工具）；'
        'sheet_add 新增子表（title必填，index可选，省略按飞书默认插入第0位），sheet_rename 按准确sheet_id重命名子表；'
        '创建和重命名由宿主直接调用，无需脚本或app_secret。未知写入不能直接重复新建。'
        'document_read 分页读文档块，document_append 写入文档块；wiki_resolve 返回对象 resource_id/resource_type。'
        '分页结果 next_cursor 对应下一次 page_token。'
        '用 resource_token 传准确编号；知识库链接的节点编号可设 resource_type=wiki，由宿主定位并核验实际对象权限，无需重复人工授权。'
        '当前群必须是文档协作者，群成员个人权限不等于群共享。凭据由宿主托管，勿索取 app_secret。'
        '表格更新会核验与正规 A1 范围相交的保护；追加的目的行由飞书决定，存在保护时须本人拥有所有保护范围编辑权。'
        '群不能借个人保护范围编辑权；未知保护信息会拒绝代写。'
        '表格写入回执区分已接受与读回 verified/mismatch/unverifiable/disabled；未核验不代表未写入，不能直接重复追加。'
        '本人只读（identity=user）：读取不另做协作者核验，由飞书按本人权限裁决（含群、部门、知识空间与链接分享）；写入仍走原资源核验。'
        'docs_search、document_text、bitable_tables、bitable_search 只支持 identity="user"：'
        f'docs_search 按 search_key 搜本人能看到的云文档（含与我共享），返回标题、类型、resource_id、url、所有者及姓名、更新时间，count≤{limits.SEARCH_COUNT_MAX} 且 offset+count<{limits.SEARCH_WINDOW}；'
        f'with_excerpts=true 时为前 excerpt_hits 个命中（≤{limits.EXCERPT_HITS_MAX}）读正文并返回关键词附近的原句摘录（docx 带字符位置，多维表格带数据表/记录/字段及同记录其它字段），可直接引用“在文档《标题》(url) 中写道……”；'
        'document_text 读 docx 纯文本（max_chars/char_offset 分段）；bitable_tables 列多维表格的数据表；bitable_search 按 keyword 在文本字段里查记录（开启高级权限的表可能返回空）。'
        '结果的 coverage 说明缺失、截断与原因，不完整时不要当作全部结果。'),
        input_schema={'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': list(_TYPES), 'description': '云资源操作动作：表格用 sheet_meta/sheet_read/sheet_append/sheet_update/sheet_add/sheet_rename，文档用 document_read/document_append，知识库节点解析用 wiki_resolve；本人只读用 docs_search/document_text/bitable_tables/bitable_search。'},
            'resource_token': {'type': 'string', 'description': '飞书云文档、电子表格、多维表格或知识库节点的准确编号（token），不传完整网页 URL；docs_search 不需要，可用其结果 items[].resource_id。'},
            'identity': {'type': 'string', 'enum': ['bot', 'user'], 'description': '默认bot使用应用身份；user须当前私人用户已通过feishu_auth本人授权。群资源使用bot。docs_search/document_text/bitable_tables/bitable_search 必须传 user。'},
            'resource_type': {'type': 'string', 'description': '可选：wiki 表示传入知识库节点编号；否则与动作对应的 sheet/docx/bitable 一致。'},
            'title': {'type': 'string', 'minLength': 1, 'maxLength': 100, 'description': 'sheet_add/sheet_rename必填，子表标题，最长100字符，不含 / \\ ? * [ ] :。'},
            'sheet_id': {'type': 'string', 'minLength': 1, 'maxLength': 256, 'description': 'sheet_rename必填的准确子表编号；未知时先sheet_meta，不使用子表名称冒充编号。'},
            'index': {'type': 'integer', 'minimum': 0, 'description': 'sheet_add可选，从0开始的插入位置；省略按飞书默认第0位。'},
            'range': {'type': 'string', 'description': 'sheet_read/sheet_append/sheet_update 必填，格式为 sheet_id!A1:C10（未知 sheet_id 时先调 sheet_meta）。'},
            'values': {'type': 'array', 'items': {'type': 'array', 'items': {}}, 'description': '追加或更新的二维单元格数据（支持多行一次性批量提交）。'},
            'block_id': {'type': 'string', 'description': '文档块父编号，缺省为文档根。'},
            'children': {'type': 'array', 'items': {'type': 'object'}, 'description': 'document_append 必填，飞书文档块对象。'},
            'page_token': {'type': 'string', 'description': 'document_read/bitable_tables/bitable_search 的分页游标：原样传上次结果的 next_cursor，首页省略。'},
            'search_key': {'type': 'string', 'minLength': 1, 'maxLength': limits.SEARCH_KEY_MAX_CHARS, 'description': 'docs_search 必填，搜索关键词（事项名称等）。'},
            'docs_types': {'type': 'array', 'items': {'type': 'string', 'enum': ['doc', 'sheet', 'slides', 'bitable', 'mindnote', 'file']}, 'description': 'docs_search 可选，只搜这些类型；doc 同时覆盖新旧版文档，省略则搜全部类型。'},
            'count': {'type': 'integer', 'minimum': 1, 'maximum': limits.SEARCH_COUNT_MAX, 'description': f'docs_search 可选，每页条数，省略时 {limits.SEARCH_COUNT_DEFAULT}；offset+count 须小于 {limits.SEARCH_WINDOW}。'},
            'offset': {'type': 'integer', 'minimum': 0, 'description': 'docs_search 可选，起始位置，省略时 0；翻页传上次结果的 next_offset。'},
            'with_excerpts': {'type': 'boolean', 'description': 'docs_search 可选，默认 false；true 时为前几个命中读取正文并返回关键词附近的原句摘录（带链接与位置），耗时更长。'},
            'excerpt_hits': {'type': 'integer', 'minimum': 1, 'maximum': limits.EXCERPT_HITS_MAX, 'description': f'docs_search 可选，仅在 with_excerpts=true 时可用：为前几个命中取摘录，省略时 {limits.EXCERPT_HITS_DEFAULT}。'},
            'max_chars': {'type': 'integer', 'minimum': 1, 'maximum': limits.DOCUMENT_TEXT_MAX_CHARS, 'description': f'document_text 可选，本次最多返回的字符数，省略时 {limits.DOCUMENT_TEXT_DEFAULT_CHARS}；超出部分按 next_char_offset 继续读。'},
            'char_offset': {'type': 'integer', 'minimum': 0, 'description': 'document_text 可选，从正文第几个字符开始，省略时 0。'},
            'table_id': {'type': 'string', 'description': 'bitable_search 必填，数据表编号（先用 bitable_tables 取 items[].table_id）。'},
            'keyword': {'type': 'string', 'minLength': 1, 'maxLength': limits.SEARCH_KEY_MAX_CHARS, 'description': 'bitable_search 可选，在文本字段里包含此词的记录；省略则按页浏览全部记录。'},
            'search_fields': {'type': 'array', 'items': {'type': 'string'}, 'description': 'bitable_search 可选（需配合 keyword），只在这些字段名里查找；省略时在全部文本字段里查找。'},
            'view_id': {'type': 'string', 'description': 'bitable_search 可选，只查该视图内的记录。'},
            'page_size': {'type': 'integer', 'minimum': 1, 'maximum': limits.PAGE_SIZE_MAX, 'description': f'bitable_tables/bitable_search 可选，每页条数，省略时 {limits.PAGE_SIZE_DEFAULT}。'},
        }, 'required': ['action'], 'additionalProperties': False},
        hints=ToolModelHints(category='network',
            use_cases=(
                '查询或批量读写本人已授权、当前群已共享或管理员授权的飞书电子表格与云文档',
                '先用 wiki_resolve 解析知识库节点编号，或先用 sheet_meta 查询准确 sheet_id 再读写表格范围',
                '用本人身份按关键词搜索能看到的云文档（含与我共享），需要时带原句摘录直接回答“谁负责/写了什么”',
            ),
            avoid_when=(
                '查询飞书应用权限清单或发起本人 OAuth 登录时用 feishu_auth',
                '读取飞书群聊或私聊消息历史时用 channel_messages；对外发送消息用 send_message',
            ),
            keywords=('飞书', '云文档', '表格', 'wiki', '多维表格', '搜索文档'),
            examples=(
                '{"action":"sheet_meta","resource_token":"shtcn_example_token"}',
                '{"action":"sheet_read","resource_token":"shtcn_example_token","range":"SheetId1!A1:D20"}',
                '{"action":"document_read","resource_token":"doxcn_example_token"}',
                '{"action":"docs_search","identity":"user","search_key":"年度预算","with_excerpts":true,"excerpt_hits":3}',
                '{"action":"bitable_search","identity":"user","resource_token":"bascn_example_token","table_id":"tbl_example","keyword":"负责人"}',
            ),
            default_deferred=True, deferred_summary='使用宿主凭据读写本人或当前群已共享的飞书表格和云文档，或用本人身份搜索和读取云文档'))


# LLM: 参数校验无网络；动作类型和写标记来自统一操作表，准确编号和条件必填阻止默认误写。
# 函数用途: 在审批与操作 claim 前检查本次云调用的形状。
def _validate_params(params: dict) -> None:
    action = params.get('action')
    if params.get('identity', 'bot') not in {'bot', 'user'}:
        raise ValueError('identity 无效。')
    if action not in _TYPES:
        raise ValueError('action 无效。')
    if action in USER_ONLY_ACTIONS:
        validate_user_read_params(params)
        return
    if not isinstance(params.get('resource_token'), str) or not params['resource_token']:
        raise CloudParamError('resource_token', f'{action} 必填，飞书对象的准确编号（只含字母、数字、_、-），不要传完整网页 URL',
                              '从文档链接最后一段取编号；知识库页面用节点编号并加 resource_type="wiki"。')
    resource_type = params.get('resource_type', _TYPES[action])
    if resource_type not in {_TYPES[action], 'wiki'} or (action == 'wiki_resolve' and resource_type != 'wiki'):
        raise ValueError('resource_type 与动作不一致。')
    normalized_resource_grant({'provider': 'feishu', 'resource_type': resource_type,
        'resource_token': params.get('resource_token'), 'operations': [action]})
    if action in {'sheet_read', 'sheet_append', 'sheet_update'} and (
            not isinstance(params.get('range'), str) or not params['range'].strip() or len(params['range']) > 512):
        raise ValueError('表格读写动作需要准确 range（若未知 sheet_id 请先调用 action="sheet_meta"）。')
    if action in {'sheet_add', 'sheet_rename'}:
        title = params.get('title')
        if not isinstance(title, str) or not title.strip() or len(title) > 100 or any(c in title for c in '/\\?*[]:'):
            raise ValueError('子表标题需为1至100字符且不含飞书禁止字符。')
        if action == 'sheet_add' and 'index' in params and (type(params['index']) is not int or params['index'] < 0):
            raise ValueError('子表index需为非负整数。')
        if action == 'sheet_rename':
            normalized_resource_grant({'provider': 'feishu', 'resource_type': 'sheet',
                'resource_token': params.get('sheet_id'), 'operations': [action]})
    if action in {'sheet_append', 'sheet_update'}:
        rows = params.get('values')
        if not isinstance(rows, list) or not rows or len(rows) > 5000 or any(not isinstance(row, list) or not row or len(row) > 100 for row in rows):
            raise ValueError('values 需为非空二维数组，单次最多 5000 行、100 列。')
    if action == 'document_append' and (not isinstance(params.get('children'), list) or not params['children']
            or len(params['children']) > 50 or any(not isinstance(x, dict) for x in params['children'])):
        raise ValueError('children 需为非空文档块数组，单次最多 50 块。')
    if len(json.dumps(params, ensure_ascii=False, allow_nan=False).encode()) > 2 * 1024 * 1024:
        raise ValueError('本次请求过大，请分批处理。')


# LLM: API 目标由动作和准确对象编号生成，quote 会编码范围和块编号；不从模型 URL 拼宿主凭据请求。
# 函数用途: 将合法调用转换成固定官方 API 路径与 JSON 载荷。
def _request_plan(params: dict) -> tuple[str, str, dict | None]:
    action, token = params['action'], quote(params['resource_token'], safe='')
    if action == 'sheet_meta':
        return 'GET', '/sheets/v2/spreadsheets/' + token + '/metainfo', None
    if action in {'sheet_add', 'sheet_rename'}:
        properties = {'title': params['title']}
        if action == 'sheet_add' and 'index' in params:
            properties['index'] = params['index']
        if action == 'sheet_rename':
            properties['sheetId'] = params['sheet_id']
        operation = 'addSheet' if action == 'sheet_add' else 'updateSheet'
        return 'POST', '/sheets/v2/spreadsheets/' + token + '/sheets_batch_update', {
            'requests': [{operation: {'properties': properties}}]}
    if action.startswith('sheet_'):
        path = '/sheets/v2/spreadsheets/' + token + '/values'
        if action == 'sheet_read':
            return 'GET', path + '/' + quote(params['range'], safe=''), None
        body = {'valueRange': {'range': params['range'], 'values': params['values']}}
        return ('POST', path + '_append', body) if action == 'sheet_append' else ('PUT', path, body)
    parent = quote(params.get('block_id') or params['resource_token'], safe='')
    path = f'/docx/v1/documents/{token}/blocks/{parent}/children'
    if action == 'document_append':
        return 'POST', path, {'children': params['children'], 'index': -1}
    return 'GET', path + '?' + urlencode({'page_size': 50, 'page_token': params.get('page_token', '')}), None


def _sheet_structure_receipt(params: dict, result: dict) -> dict:
    """只投影本次唯一官方回执；缺失/冲突不能伪造sheet_id或允许重做写入。"""
    operation = 'addSheet' if params['action'] == 'sheet_add' else 'updateSheet'
    replies = result.get('replies') if isinstance(result, dict) else None
    row = replies[0].get(operation) if isinstance(replies, list) and len(replies) == 1 and isinstance(replies[0], dict) else None
    properties = row.get('properties') if isinstance(row, dict) else None
    if isinstance(properties, dict):
        sheet_id = properties.get('sheetId')
        try:
            normalized_resource_grant({'provider': 'feishu', 'resource_type': 'sheet',
                'resource_token': sheet_id, 'operations': [params['action']]})
            if properties.get('title') != params['title'] or (params['action'] == 'sheet_rename' and sheet_id != params['sheet_id']):
                raise ValueError('本次子表回执不一致')
            return {'sheet_id': sheet_id, 'title': properties['title'],
                    **({'index': properties['index']} if type(properties.get('index')) is int and properties['index'] >= 0 else {})}
        except (TypeError, ValueError):
            pass
    raise FeishuCloudError('FEISHU_CLOUD_RESPONSE_INVALID', '飞书已接受请求但未返回可核验的唯一子表回执；请先核对原操作，不要重复新建。',
        unknown=True, reason='sheet_structure_receipt_unverifiable', request_stage='response')


# LLM: 工具实例固定 owner，子代理继承原工具与网络上界；CLI/HTTP后端均在同一资源权限门之后。
# 类用途: 核验准确资源许可或实时飞书权限，再通过已配置宿主后端执行云操作。
class FeishuCloudTool(BaseTool):
    model_spec = _model_spec()
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy('mutating', by_parameter=(('action', tuple((x, 'read_only') for x in sorted(READ_ACTIONS))),)),
        idempotency_policy=IdempotencyPolicy('operation'), timeout_policy=TimeoutPolicy(seconds=90),
        input_policy=ToolInputPolicy(internal_parameters=('__network_access_mode',), trusted_parameter_bindings=(
            ('__network_access_mode', TrustedParameterBinding(source_refs=('write_boundary.network_access_mode',), authority='host_authoritative')),)),
        # 本人 token 只发给有准确任务与执行权的回合；普通会话回合在本人身份调用前先绑定任务（同 feishu_auth authorize）。
        promotes_task_when=(ToolParameterCondition('identity', 'equals', 'user'),),
    )

    # LLM: 注册不解析密钥、不发 HTTP、不创建用户资源授权。
    # 函数用途: 保存当前真实用户的宿主 Agent。
    def __init__(self, agent):
        self.agent = agent

    # LLM: 云能力沿owner配置，CLI边界只读共享部署源；坏配置失败关闭，资源授权仍逐调用校验。
    # 函数用途: 关闭功能时隐藏执行能力，不因管理员模式绕过。
    def availability(self):
        config = capability_config_for_agent(self.agent)
        if config is None or not config.feishu_cloud_tools_enabled:
            return ToolAvailability.unavailable('飞书云资源工具未启用。')
        try:
            deployment = deployment_capability_config(self.agent.home_paths)
        except (OSError, ValueError, TypeError):
            return ToolAvailability.unavailable('飞书后端部署配置无法验证。')
        if deployment.feishu_cli_backend_enabled:
            from ..adapter.feishu_cli import cli_binary
            try:
                cli_binary()
            except FileNotFoundError:
                return ToolAvailability.unavailable('随包飞书 CLI 后端未安装，请更新完整安装包。')
        return ToolAvailability.ready()

    # LLM: 与直接 handler 调用共用纯参数校验；不能在审批前请求云数据。
    # 函数用途: 让缺 range/values/children 的调用先报参数错误。
    def validate_invocation(self, params, context):
        try:
            _validate_params(params)
        except CloudParamError as exc:
            return _param_failure(exc)
        except (ValueError, TypeError):
            return ToolHandlerOutcome('feishu_cloud', False, '云资源参数不完整或无效；请核对编号、range 和对应数据。', error_code='TOOL_INVALID_ARGUMENTS')
        return None

    # LLM: 原协调器持有UNKNOWN核对claim；本入口只读原目标，不写表、不重做分析或换operation编号。
    # 函数用途: 让准确更新在目标状态可证明时沿原操作结算，追加位置未知时继续安全受阻。
    def reconcile_operation(self, params, context):
        from .feishu_cloud_recovery import reconcile_cloud_operation
        return reconcile_cloud_operation(self, params, context)

    # LLM: 先核查网络和原策略，再现查准确资源/表格保护权限；写后同身份读回独立报告核验状态，读失败不撤销已接受写入或重放。
    # 函数用途: 让用户按飞书已有分享权限使用云资源，核验保护范围后代写，返回本次许可来源及可读错误。
    def execute(self, params):
        try:
            _validate_params(params)
            if not self.availability().available:
                return _failure('TOOL_UNAVAILABLE', '飞书云资源工具未启用。')
            if params.get('__network_access_mode') == 'disabled' or not resolve_effective_owner_policy(self.agent.home_paths).network_enabled:
                return _failure('NETWORK_DISABLED', '当前用户或父代理未开放工具网络权限。')
            deployment = deployment_capability_config(self.agent.home_paths)
            user_token = ''
            requested_scopes = frozenset()
            cloud_request = request_cloud_api
            if deployment.feishu_cli_backend_enabled:
                from ..adapter.feishu_cli import request_cli_cloud_api
                cloud_request = request_cli_cloud_api
            if params.get('identity') == 'user':
                if not deployment.feishu_cli_backend_enabled:
                    return _failure('FEISHU_USER_AUTH_REQUIRED', '本人身份需要已配置的受控CLI后端。')
                from functools import partial

                from ..user_space.feishu_oauth import user_access_token
                try:
                    user_token = user_access_token(self.agent)
                    # 已保存授权的申请清单与部署配置一致（否则上一步报 configuration_changed），按配置判断可选 scope。
                    requested_scopes = frozenset(deployment.feishu_oauth_scopes)
                    cloud_request = partial(cloud_request, user_token=user_token)
                except (OSError, ValueError, TypeError) as exc:
                    return _user_token_failure(self.agent, exc)
            read_resource_grants(self.agent.home_paths)
            config = capability_config_for_agent(self.agent)
            collaborator_enabled = bool(getattr(config, 'feishu_cloud_collaborator_authorization_enabled', False))
            resource_type = params.get('resource_type', _TYPES[params['action']])
            # D5：本人身份只读由飞书平台按本人权限裁决，不需要协作者证明或管理员许可。
            platform_read = bool(user_token) and params['action'] in READ_ACTIONS
            if resource_type == 'wiki' and not platform_read and not collaborator_enabled and not resource_operation_allowed(
                    self.agent.home_paths, 'feishu', 'wiki', params['resource_token'], 'wiki_resolve'):
                return _failure('CLOUD_RESOURCE_NOT_AUTHORIZED', '自助资源权限未启用，知识库定位需要准确的管理员许可。')
            adapter = self.agent.channel_registry.adapter_for('feishu')
            if adapter is None:
                return _failure('FEISHU_CREDENTIAL_UNAVAILABLE', '宿主未配置飞书应用凭据，请管理员配置；无需向助手发送 app_secret。')
            if user_token:
                from ..adapter.feishu_cli import UserCloudIdentity
                from ..conversation.tool_approval_scope import tool_approval_scope
                from ..user_space.feishu_oauth import oauth_actor
                current = getattr(self.agent, '_current_run_params', None)
                scope = tool_approval_scope(self.agent, str(current.run_id or current.task_id)) if current is not None else None
                actor = oauth_actor(self.agent, scope)
                adapter = UserCloudIdentity(adapter.app_id, adapter.app_secret, user_token, actor)
            if params['action'] in USER_ONLY_ACTIONS:
                from ..user_space.admin_channel_identity import find_active_admin_channel_identity

                # 本人只读必为 identity=user（adapter 是已核验的本人身份）；惰性按 Gateway 规则核对管理员，
                # 仅在 docs_search 命中通讯录范围拒绝时才读绑定，任何读取异常在读取层降级并记录告警。
                def _is_contact_range_admin() -> bool:
                    return find_active_admin_channel_identity(
                        self.agent.config, self.agent.home_paths.root, 'feishu', adapter.actor_id,
                        raise_on_error=True,
                    ) is not None

                payload = run_user_read(adapter, cloud_request, params, owner_id=str(self.agent.home_paths.owner_id),
                                        requested_scopes=requested_scopes, admin=_is_contact_range_admin)
                payload['resource_authorization'] = dict(PLATFORM_READ_AUTHORIZATION)
                envelope = ({'tool_output_policy': {'live_prompt_output': docs_search_live_view(payload)}}
                            if params['action'] == 'docs_search' else {})
                return ToolHandlerOutcome('feishu_cloud', True, json.dumps(payload, ensure_ascii=False),
                                          result_envelope=envelope)
            resource = resolve_cloud_resource(adapter, resource_type, params['resource_token'], params['action'])
            if params['action'] != 'wiki_resolve' and resource.resource_type != _TYPES[params['action']]:
                return _failure('CLOUD_RESOURCE_TYPE_MISMATCH', '知识库实际对象与所选操作类型不一致，请选择相应云资源动作。')
            authorization = authorize_cloud_resource(self.agent, adapter, resource, params['action'],
                                                     collaborator_enabled=collaborator_enabled,
                                                     identity='user' if user_token else 'bot')
            authorize_sheet_write(adapter, resource, params, authorization)
            result = resource.wiki_data if params['action'] == 'wiki_resolve' else cloud_request(
                adapter, *_request_plan({**params, 'resource_token': resource.resource_token}))
            if params['action'] == 'sheet_meta' and isinstance(result, dict) and isinstance(result.get('sheets'), list):
                result = {**result, 'sheets_summary': [
                    {'sheet_id': row.get('sheetId'), 'title': row.get('title', ''), 'index': row.get('index'),
                     'row_count': row.get('rowCount'), 'column_count': row.get('columnCount'), 'hidden': row.get('hidden', False)}
                    for row in result['sheets'] if isinstance(row, dict) and 'blockInfo' not in row and row.get('sheetId')
                ]}
            public_authorization = {key: value for key, value in authorization.items() if key != 'principal_id'}
            payload = {'action': params['action'], 'data': result, 'resource_authorization': public_authorization}
            if params['action'] in {'sheet_add', 'sheet_rename'}:
                payload['sheet'] = _sheet_structure_receipt(params, result)
            if params['action'] in {'sheet_append', 'sheet_update'}:
                payload['write_verification'] = verify_sheet_write(adapter, cloud_request,
                    {**params, 'resource_token': resource.resource_token}, result,
                    enabled=bool(getattr(config, 'feishu_cloud_verify_sheet_writes_enabled', True)))
            return ToolHandlerOutcome('feishu_cloud', True, json.dumps(payload, ensure_ascii=False))
        except CloudParamError as exc:
            return _param_failure(exc)
        except FeishuCloudError as exc:
            if params.get('identity') == 'user' and params.get('action') in READ_ACTIONS - USER_ONLY_ACTIONS:
                scopes = _USER_READ_SCOPES.get(params['action'], ())
                if params.get('resource_type') == 'wiki' and params['action'] != 'wiki_resolve':
                    scopes += _USER_READ_SCOPES['wiki_resolve']
                exc = user_read_error(exc, scopes=scopes)
            return _failure(exc.code, str(exc), unknown=exc.unknown, facts=exc.public_facts(),
                            next_action=getattr(exc, 'next_action', ''))
        except (ValueError, TypeError, OSError):
            return _failure('CLOUD_RESOURCE_POLICY_INVALID', '云资源参数或用户授权策略不可验证，未继续调用；请管理员核查。')


# LLM: 数值错误事实来自宿主异常，不含正文或秘密；unknown 保留供应商不确定性，不按展示文字重试。
# 函数用途: 返回可读错误与结构化原因，交给原操作账保存真实副作用状态。
def _failure(code: str, message: str, *, unknown: bool = False, facts: dict | None = None, next_action: str = ''):
    details = dict(facts or {})
    if next_action:
        details['next_action'] = next_action
    output = json.dumps({'error': message, **details}, ensure_ascii=False) if details else message
    return ToolHandlerOutcome('feishu_cloud', False, output, error_code=code,
                              effect_outcome='unknown' if unknown else 'not_started', result_envelope={'cloud_error': details} if details else {},
                              next_action=next_action)


# LLM: 参数拒绝发生在任何网络之前；输出点名字段、期望形状与修法，不替用户补值。
# 函数用途: 把 CloudParamError 转成结构化 TOOL_INVALID_ARGUMENTS。
def _param_failure(exc: CloudParamError):
    details = {'field': exc.field, 'expected': exc.expected}
    output = json.dumps({'error': str(exc), **details, 'next_action': exc.next_action, 'effect_outcome': 'not_started'},
                        ensure_ascii=False)
    return ToolHandlerOutcome('feishu_cloud', False, output, error_code='TOOL_INVALID_ARGUMENTS', effect_outcome='not_started',
                              result_envelope={'invalid_argument': details}, next_action=exc.next_action)


# LLM: 本人身份不可用的原因只取宿主结构化事实（OAuth 原因码、身份解析异常、本地授权状态），不联网、不泄露 token。
# 函数用途: 区分群会话、没有唯一本人身份、网络关闭、授权范围已更新/过期/未完成，给出准确修法。
def _user_token_failure(agent, exc: Exception):
    from ..conversation.host_actor import HostActorError
    from ..user_space.feishu_oauth import FeishuOAuthError, oauth_status

    reason = exc.reason_code if isinstance(exc, FeishuOAuthError) else ''
    if reason == 'GROUP_SESSION_OAUTH_UNSUPPORTED':
        return _failure('FEISHU_USER_AUTH_REQUIRED', '群会话不能使用本人身份（identity="user"）。', facts={'reason_code': reason},
                        next_action='本人云文档请在与助手的私聊里查询；群资源用 identity="bot"，并确保文档已共享给本群。')
    if reason == 'PERSONAL_IDENTITY_UNAVAILABLE' or isinstance(exc, HostActorError):
        return _failure('PERSONAL_IDENTITY_UNAVAILABLE', '当前会话没有唯一可核验的本人飞书身份（本机管理员需恰好绑定一个飞书账号）。',
                        facts={'reason_code': 'PERSONAL_IDENTITY_UNAVAILABLE'},
                        next_action='在本人飞书私聊助手会话里调用，或由管理员恢复唯一的飞书通道绑定后再授权。')
    if reason == 'NETWORK_DISABLED':
        return _failure('NETWORK_DISABLED', '当前用户或父代理未开放工具网络权限。')
    try:
        status = oauth_status(agent)['status']
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        status = ''
    reauthorize = '请用户调用 feishu_auth(action="authorize") 并点击新的授权卡，完成后重试。'
    message, next_action = {
        'configuration_changed': ('本人飞书授权的申请范围或应用配置已更新（如新增消息搜索、云文档、通讯录权限），旧授权不能继续使用。', reauthorize),
        'expired': ('本人飞书授权已过期。', reauthorize),
        'pending': ('本人飞书授权卡尚未完成。', '请用户点击已私发的授权卡完成授权；可用 feishu_auth(action="status") 查看状态。'),
    }.get(status, ('本人飞书授权不可用；请在私人助手会话通过feishu_auth授权。', reauthorize))
    # 授权记录有效时失败来自刷新或执行范围，重新授权未必有用，按实际原因给下一步。
    if status == 'ready' and isinstance(exc, FeishuOAuthError) and exc.phase == 'refresh':
        message, next_action = ('本人飞书授权刷新失败（可能已在飞书里取消授权，或网络暂时异常）。',
                                '可稍后重试；仍失败请调用 feishu_auth(action="authorize") 重新授权。')
    elif status == 'ready':
        message, next_action = ('本人飞书授权有效，但当前执行不在可使用本人身份的活动任务回合内，本次未调用飞书。',
                                '不需要重新授权：请在本人会话的当前回合中重试；若持续出现，用 feishu_auth(action="status") 核对状态。')
    return _failure('FEISHU_USER_AUTH_REQUIRED', message, facts={'oauth_status': status} if status else None,
                    next_action=next_action)
