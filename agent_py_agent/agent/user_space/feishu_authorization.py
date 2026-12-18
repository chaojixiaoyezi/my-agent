"""只读投影部署应用的授权入口；申请入口不是已获权限的证明。"""
from __future__ import annotations

import logging
import os
import re
from types import SimpleNamespace
from urllib.parse import urlencode

MESSAGE_HISTORY_DOC = 'https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list'
CHAT_LIST_DOC = 'https://open.feishu.cn/document/server-docs/group/chat/list'
MESSAGE_SEARCH_DOC = 'https://open.feishu.cn/document/server-docs/search-v2/suite-search/create'
CHAT_MEMBERS_DOC = 'https://open.feishu.cn/document/server-docs/group/chat-member/get'
DOCS_SEARCH_DOC = 'https://open.feishu.cn/document/server-docs/docs/drive-v1/search/document-search'
DOCX_RAW_CONTENT_DOC = 'https://open.feishu.cn/document/server-docs/docs/docs/docx-v1/document/raw_content'
SHEETS_READ_DOC = 'https://open.feishu.cn/document/server-docs/docs/sheets-v3/data-operation/reading-a-single-range'
BITABLE_SEARCH_DOC = 'https://open.feishu.cn/document/docs/bitable-v1/app-table-record/search'
WIKI_NODE_DOC = 'https://open.feishu.cn/document/server-docs/docs/wiki-v2/space-node/get_node'
CONTACT_USER_DOC = 'https://open.feishu.cn/document/server-docs/contact-v3/user/get'
_LOGGER = logging.getLogger(__name__)
# 本人能力的官方文档；所需 scope 只从 FEISHU_USER_SCOPES 取，这里不另写。
_USER_FEATURE_DOCS = {
    'list_own_chats': (CHAT_LIST_DOC,), 'verify_own_group_membership': (
        'https://open.feishu.cn/document/server-docs/group/chat/get',),
    'read_own_private_history': (MESSAGE_HISTORY_DOC,), 'read_own_group_history': (MESSAGE_HISTORY_DOC,),
    'search_own_messages': (MESSAGE_SEARCH_DOC,), 'list_own_chat_members': (CHAT_MEMBERS_DOC,),
    'search_own_docs': (DOCS_SEARCH_DOC,), 'resolve_own_wiki_nodes': (WIKI_NODE_DOC,),
    'read_own_docx_text': (DOCX_RAW_CONTENT_DOC,), 'read_own_sheets': (SHEETS_READ_DOC,),
    'read_own_bitable': (BITABLE_SEARCH_DOC,), 'resolve_user_names': (CONTACT_USER_DOC,),
}

def permission_requirements(agent, *, required_scopes=(), identity='user',
                            required_events=(), official_api_docs=()):
    """从宿主 App ID 生成官方申请入口，不读取密钥、令牌或发起授权。"""
    if identity not in {'user', 'bot'}:
        raise ValueError('飞书授权身份无效。')
    scopes, events, docs = (list(dict.fromkeys(values)) for values in
                            (required_scopes, required_events, official_api_docs))
    if any(not isinstance(value, str) or not value or len(value) > 512
           or any(char.isspace() for char in value) for value in scopes + events + docs):
        raise ValueError('飞书授权需求无效。')
    app_id = getattr(agent.config, 'feishu_app_id', '')
    app_id = app_id if isinstance(app_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', app_id) else ''
    base = f'https://open.feishu.cn/app/{app_id}' if app_id else ''
    query = urlencode({'q': ','.join(scopes), 'op_from': 'openapi'}) if scopes else ''
    result = {
        'app_id': app_id, 'permission_status': 'not_verified', 'identity': identity,
        'required_scopes': scopes, 'required_events': events,
        'permission_settings_url': base + '/auth' + ('?' + query if query else '') if base else '',
        'event_settings_url': base + '/event' if base else '',
        'official_api_docs': docs, 'user_authorization_required': identity == 'user',
        'application_setup_required': not bool(app_id),
        'application_permission_steps': ['打开权限管理申请所列权限', '按租户要求审核并发布应用版本'],
    }
    if identity == 'user':
        result['oauth_action'] = {'tool': 'feishu_auth', 'arguments': {'action': 'authorize'}}
    return result


# 授权状态与下一步放在最前：申请清单变长后工具输出会被外置，预览里仍要先看到它们（含部署缺项与步骤）。
_STATUS_FIRST = ('oauth_status', 'configuration_status', 'required_action', 'status_error', 'missing_requested_scopes',
                 'application_setup_required', 'missing_configuration', 'deployment_config_path', 'admin_binding',
                 'setup_instructions')
# 粘贴回调地址的唯一入口：地址带一次性授权码，只有飞书私聊会被截下兑换；TUI 不拦截（会进对话与模型），群聊只拦不兑换。
_PASTE_BACK_STEP = ('完成后调用 feishu_auth(action="authorize")，登录卡发到与机器人的飞书私聊；浏览器打不开回调页时，'
                    '只能把地址栏里完整的回调地址粘贴到与机器人的飞书私聊（地址带一次性授权码，切勿粘贴到 TUI 或群聊）')
_ADMIN_BINDING_STEPS = {
    'missing': '本机 local/main 还没有绑定飞书管理员：管理员在与机器人的飞书私聊里发送 /admin <管理员密码>，'
               '恰好绑定一个飞书账号（TUI 与授权卡都按这个账号认本人）',
    'multiple': '本机 local/main 绑定了多个飞书管理员：在多余账号与机器人的飞书私聊里发送 /admin logout，只保留一个',
    'disabled': '本机管理员飞书通道未启用：需 admin_channel_identity_enabled 为 true 且 admin_message_channels 含 feishu，'
                '然后在与机器人的飞书私聊里发送 /admin <管理员密码>，恰好绑定一个飞书账号',
    'unreadable': '管理员绑定记录已损坏或无法读取：请管理员在与机器人的飞书私聊里重新发送 /admin <管理员密码> 登录，'
                  '验证通过后系统会将损坏记录移存保留并替换为新的绑定记录',
    'invalid_recipient': '本机绑定的管理员飞书身份不是有效的用户 open_id（须以 ou_ 开头）：'
                         '请管理员在与机器人的飞书私聊里重新发送 /admin <管理员密码> 登录，系统会将损坏记录移存保留并替换为本人飞书账号',
}


def is_foreground_admin(agent) -> bool:
    """仅本机前台或当前已核验绑定管理员私聊的主代理可查看宿主部署与管理员绑定指引。"""
    from ..contracts.owner_access import is_complete_local_admin_owner, is_permission_admin
    from ..runtime_context import current_subagent_run_id
    from ..tooling.delegated_scope import is_delegated_read_only
    from .owner_access import is_foreground_admin_interactive

    home = getattr(agent, 'home_paths', None)
    if not is_permission_admin(home):
        return False
    if getattr(agent, '_current_run_params', None) is None:
        return (is_complete_local_admin_owner(home)
                and not current_subagent_run_id(agent)
                and not is_delegated_read_only())
    try:
        return is_foreground_admin_interactive(agent)
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        return False


def _status_first(result):
    return {**{key: result[key] for key in _STATUS_FIRST if key in result}, **result}


# status 的决策视图：先给状态、下一步与“已配置但未授予”的 scope（重新授权会新增的），再给错误、配置、绑定与 scope 数量；
# 完整清单、各能力明细与后台链接只由 action="permissions" 给出，状态结果保持紧凑、不被外置成切片。
_STATUS_SUMMARY = ('oauth_status', 'required_action', 'configured_scopes_not_granted', 'status_error',
                   'configuration_status', 'missing_requested_scopes', 'granted_scopes_not_configured',
                   'granted_scope_count', 'configured_scope_count', 'permission_status', 'application_setup_required',
                   'missing_configuration', 'deployment_config_path', 'admin_binding', 'setup_instructions')


# 函数用途: 从完整授权指引投影出紧凑的状态结果，并注明完整明细的入口。
def status_summary(guidance):
    summary = {key: guidance[key] for key in _STATUS_SUMMARY if key in guidance}
    summary['full_details'] = 'feishu_auth(action="permissions")'
    return summary


# 只有认不出本人才报 current_personal_identity_required；执行范围、存储、配额或记录损坏另报 status_unavailable。
_IDENTITY_REASONS = ('PERSONAL_IDENTITY_UNAVAILABLE', 'GROUP_SESSION_OAUTH_UNSUPPORTED')


# LLM: 核对失败不等于没有本人身份或授权；模型侧只给原因码、异常类型与用户可做的决定（重试查询或重新授权），
#   不让用户去改服务器文件或跑命令；宿主侧排查线索只写日志。记录读不出时授权已不可用，由用户决定是否重新授权。
# 函数用途: 生成 status_unavailable 指引，并在 Gateway 日志留一条带宿主排查线索的告警。
def _status_unavailable(result, features, exc):
    kind = getattr(exc, 'original_error_type', '') or type(exc).__name__
    code = getattr(exc, 'reason_code', '') or 'OAUTH_STATUS_UNAVAILABLE'
    _LOGGER.warning('feishu oauth status unavailable: reason_code=%s exception_type=%s; host checks: owner '
                    'data/private_interactions/oauth_*.json record, owner disk quota, conversation task record', code, kind)
    result['oauth_status'] = 'status_unavailable'
    result['status_error'] = {'reason_code': code, 'exception_type': kind}
    unreadable = code == 'OAUTH_RECORD_UNREADABLE'
    if result['required_action'] == 'authorize_current_user':
        result['required_action'] = 'reauthorize_current_user' if unreadable else 'retry_status'
    result['setup_instructions'] = (
        '已存的本人授权记录无法读取，这份授权已不能使用，系统不会猜测或沿用它：请由用户决定是否重新授权，'
        '调用 feishu_auth(action="authorize") 发送新的登录卡，完成后新授权替换这条记录。' if unreadable else
        f'本人授权状态暂时无法核对（{code}），这不是缺少本人身份，已存授权未改动：稍后重试 feishu_auth(action="status")，'
        '不要因此重新授权。')
    result['capabilities'] = features
    return _status_first(result)


# LLM: 只对本机 local/main 有意义：TUI 与授权卡都按唯一绑定的飞书管理员认本人；沿用原解析入口，不另读绑定文件。
# 函数用途: 返回 bound/missing/multiple/disabled/unreadable；非本机主 owner 返回空串。
def _admin_binding(agent):
    home = getattr(agent, 'home_paths', None)
    if getattr(home, 'owner_kind', '') != 'main' or getattr(home, 'owner_provider', '') != 'local':
        return ''
    from ..capability.channel_message_target import resolve_message_target
    from .feishu_oauth import is_feishu_user_open_id
    try:
        host = SimpleNamespace(home_paths=home, config=getattr(agent, 'config', None))
        _channel, target, _owner_root, error = resolve_message_target(host, 'feishu')
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        _LOGGER.warning('feishu admin binding unreadable: owner=%s error_type=%s',
                        getattr(home, 'owner_id', ''), type(exc).__name__)
        return 'unreadable'
    if not error and not is_feishu_user_open_id(target):
        _LOGGER.warning('feishu admin binding recipient invalid: owner=%s', getattr(home, 'owner_id', ''))
        return 'invalid_recipient'
    state = {'': 'bound', 'CHANNEL_ADAPTER_UNAVAILABLE': 'missing', 'DELIVERY_TARGET_MISSING': 'missing',
             'CHANNEL_TARGET_AMBIGUOUS': 'multiple', 'CHANNEL_TARGET_OUT_OF_SCOPE': 'disabled'}.get(error, 'unreadable')
    if state == 'unreadable':
        _LOGGER.warning('feishu admin binding unreadable: owner=%s error_code=%s',
                        getattr(home, 'owner_id', ''), error)
    return state


# LLM: 仅对已核验前台管理员展示缺项、部署文件位置与启用决策（不输出密钥值或宿主 shell 命令）；
#   普通用户与非前台会话只收用户侧联系/通知提示，不暴露宿主路径或配置键。
# 函数用途: 给出管理员决策与部署要求，或面向普通用户的简短提示。
def _oauth_setup(agent, binding):
    from ..settings.capability_config import default_capability_config_path
    from . import feishu_oauth

    path = default_capability_config_path(agent.home_paths.root)
    try:
        config = feishu_oauth.deployment_capability_config(agent.home_paths)
    except (OSError, ValueError, TypeError, AttributeError):
        config = None
    missing = []
    if config is not None and config.feishu_user_oauth_enabled is not True:
        missing.append('feishu_user_oauth_enabled')
    if config is None or feishu_oauth.redirect_uri_problem(config.feishu_oauth_redirect_uri):
        missing += ['feishu_oauth_redirect_uri', 'feishu_oauth_callback_listen']
    else:
        try:
            feishu_oauth.oauth_callback_listener(config)
        except feishu_oauth.FeishuOAuthError:
            missing.append('feishu_oauth_callback_listen')
    scopes = getattr(config, 'feishu_oauth_scopes', None)
    if config is not None and (not isinstance(scopes, list) or not all(
            isinstance(value, str) and value and not any(char.isspace() for char in value) for value in scopes)):
        missing.append('feishu_oauth_scopes')
    credentials = [key for key in ('feishu_app_id', 'feishu_app_secret')
                   if not isinstance(getattr(agent.config, key, None), str) or not getattr(agent.config, key)]
    values = {
        'feishu_user_oauth_enabled': 'feishu_user_oauth_enabled: true',
        'feishu_oauth_redirect_uri': 'feishu_oauth_redirect_uri: "http://<回环或内网IP>:<端口>/feishu/oauth/callback"'
                                     '（域名须用 https://<域名>/feishu/oauth/callback）',
        'feishu_oauth_callback_listen': 'feishu_oauth_callback_listen: "<监听IP>:<同一端口>"（如 127.0.0.1:18990，'
                                        '独立回调端口，须与回调地址端口一致）',
        'feishu_oauth_scopes': 'feishu_oauth_scopes 须为不含空白的 scope 列表（删掉该行即沿用默认申请清单）',
    }
    steps = [
        '请管理员决定是否启用飞书用户授权：启用后系统可向用户与机器人的飞书私聊发送本人登录卡，'
        '在授权范围内读取本人可见的飞书消息与云文档（不经过聊天收发应用密钥或个人令牌）',
    ]
    if config is None:
        steps.append(f'由部署者先恢复部署能力配置文件 {path}（当前无法读取或解析）')
    if missing:
        absent = '' if os.path.lexists(path) else '（当前不存在，运行时用随包默认；新建该文件只写这些键，其余沿用默认）'
        steps.append(f'由部署者在部署能力配置文件 {path}{absent} 中登记：' + '；'.join(values[key] for key in missing)
                     + '（部署级配置，不在对话中直接改写）')
    if 'feishu_oauth_redirect_uri' in missing:
        steps.append('由部署者在飞书开发者后台「安全设置 > 重定向 URL」登记与 feishu_oauth_redirect_uri 逐字相同的地址')
    if credentials:
        steps.append('由部署者在宿主启动配置中提供应用凭据 ' + '、'.join(credentials) + '（应用密钥不经聊天传输）')
    if config is None or missing or credentials:
        steps.append('配置就绪后由管理员确认安全重启 Gateway（发送 /restart 或由助手调用 restart_gateway 工具），'
                     '系统将打开独立回调监听并加载配置')
    if binding in _ADMIN_BINDING_STEPS:
        steps.append(_ADMIN_BINDING_STEPS[binding])
    steps.append(_PASTE_BACK_STEP)
    return {'missing_configuration': missing + credentials, 'deployment_config_path': str(path),
            'setup_instructions': '；'.join(f'{number}) {step}' for number, step in enumerate(steps, 1)) + '。'}


_PLAIN_SWITCH_LABELS = (
    ('feishu_chat_history_enabled', '飞书消息历史读取'),
    ('feishu_user_subscriptions_enabled', '用户消息订阅触发'),
    ('feishu_bot_subscriptions_enabled', '其他机器人消息订阅触发'),
    ('feishu_cloud_tools_enabled', '飞书云文档与多维表格读取'),
)


def _plain_capability_availability(feature_switches: dict[str, dict[str, bool | None]]) -> dict[str, str]:
    deployment = feature_switches.get('deployment') or {}
    owner = feature_switches.get('owner') or {}
    summary: dict[str, str] = {}
    for key, label in _PLAIN_SWITCH_LABELS:
        dep_val = deployment.get(key)
        own_val = owner.get(key)
        if dep_val is False:
            summary[label] = '未开启（管理员已关闭）'
        elif own_val is False:
            summary[label] = '未开启（当前会话空间已关闭）'
        elif dep_val is True and own_val is True:
            summary[label] = '已开启'
        else:
            summary[label] = '状态待确认'
    return summary


def authorization_guidance(agent):
    """让 Agent 在尚未配置 OAuth 时仍能说明申请路径和准确阻塞项。"""
    from ..capability.runtime_config_reload import (
        capability_config_for_agent,
        deployment_capability_config,
    )
    from ..settings.capability_config import FEISHU_USER_OPTIONAL_SCOPES, FEISHU_USER_SCOPES
    from . import feishu_oauth

    features = {name: permission_requirements(agent, required_scopes=scopes,
                                               official_api_docs=_USER_FEATURE_DOCS.get(name, ()))
                for name, scopes in FEISHU_USER_SCOPES.items()}
    features.update({
        'receive_group_messages': permission_requirements(agent, identity='bot',
            required_scopes=['im:message:readonly', 'im:message.group_msg',
                             'im:chat:readonly'],
            required_events=['im.message.receive_v1'],
            official_api_docs=['https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/events/receive']),
        'receive_other_bot_messages': permission_requirements(agent, identity='bot',
            required_scopes=['im:message:readonly', 'im:message.group_msg.include_bot:read',
                             'im:chat:readonly'],
            required_events=['im.message.receive_v1']),
        'edit_spreadsheet': permission_requirements(agent, identity='bot',
            required_scopes=['sheets:spreadsheet'],
            official_api_docs=['https://open.feishu.cn/document/server-docs/docs/sheets-v3/overview']),
    })
    required = sorted({scope for feature in features.values() if feature['identity'] == 'user'
                       for scope in feature['required_scopes']})
    result = permission_requirements(agent, required_scopes=required)
    # 可选 scope 不计入 required/missing，只列出用途与开通前提。
    result['optional_capabilities'] = {name: {**permission_requirements(
        agent, required_scopes=scopes, official_api_docs=_USER_FEATURE_DOCS.get(name, ())), 'default_requested': False}
        for name, scopes in FEISHU_USER_OPTIONAL_SCOPES.items()}
    result['oauth_status'] = 'not_configured'
    result['configuration_status'] = 'not_configured'
    result['missing_requested_scopes'] = []
    # 帮助不能把“提供了接口”说成开关已开启；保留用户覆盖与配置损坏的未知状态。普通用户只看平实能力状态，不暴露宿主配置键名。
    switches = tuple(key for key, _label in _PLAIN_SWITCH_LABELS)
    raw_switches = {}
    for label, read in (('deployment', deployment_capability_config), ('owner', capability_config_for_agent)):
        try:
            config = read(agent.home_paths if label == 'deployment' else agent)
        except (OSError, ValueError, TypeError, AttributeError):
            config = None
        raw_switches[label] = {key: value if type(value := getattr(config, key, None)) is bool else None
                               for key in switches}
    admin_view = is_foreground_admin(agent)
    if admin_view:
        result['feature_switches'] = raw_switches
    else:
        result['capability_availability'] = _plain_capability_availability(raw_switches)
    binding = _admin_binding(agent)
    if binding and admin_view:
        result['admin_binding'] = binding
    optional_meta_note = (
        '可选的 drive:drive.metadata:readonly 默认不申请（管理员未开通会让一键授权失败）；部署者在后台开通并加入'
        ' feishu_oauth_scopes 后，云文档搜索结果才带真实链接与更新时间，否则链接按类型拼出。'
        if admin_view
        else '可选的云文档元数据权限（drive:drive.metadata:readonly）默认不申请；管理员在应用后台开通并启用该可选权限后，'
             '云文档搜索结果才带真实链接与更新时间，否则链接按文档类型生成。'
    )
    result['notes'] = [
        '后台权限审核发布与用户本人 OAuth 是两步，申请链接不代表已经开通。',
        '只能读取当前已授权本人可见的数据；群历史仍受飞书机器人在群和历史可见性限制。',
        '首次本人授权需要用户点击登录卡；完成后沿宿主原授权自动刷新。',
        '申请清单变化后已保存授权显示 configuration_changed，用户须重新点授权卡；新增的消息/云文档/通讯录能力在重新授权前不可用。',
        '云文档读取只返回本人在飞书里本来就能看到的内容；高级权限的多维表格可能返回空数据。',
        optional_meta_note,
    ]
    try:
        _uri, scopes = feishu_oauth.oauth_configuration(agent)
        feishu_oauth._application_credentials(agent)
    except (OSError, ValueError, TypeError):
        result['required_action'] = 'configure_application_oauth'
        # 与 required_action 同口径：部署侧应用凭据或 OAuth 回调未配好时，应用设置就是“仍需完成”，不能只看 App ID。
        result['application_setup_required'] = True
        if admin_view:
            result.update(_oauth_setup(agent, binding))
        else:
            result['setup_instructions'] = (
                '飞书授权暂不可用，已通知管理员。' if binding == 'unreadable'
                else '飞书授权尚未开通，请联系管理员。'
            )
        result['capabilities'] = features
        return _status_first(result)
    result['configuration_status'] = 'configured'
    result['configured_scope_count'] = len(scopes)
    result['missing_requested_scopes'] = sorted(set(required) - set(scopes))
    if result['missing_requested_scopes']:
        result['required_action'] = 'configure_requested_scopes'
    else:
        result['required_action'] = 'authorize_current_user'
    try:
        status = feishu_oauth.oauth_status(agent)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        if not (isinstance(exc, feishu_oauth.FeishuOAuthError) and exc.reason_code in _IDENTITY_REASONS):
            return _status_unavailable(result, features, exc)
        result['oauth_status'] = 'current_personal_identity_required'
        result['status_error'] = {'reason_code': exc.reason_code}
        if result['required_action'] == 'authorize_current_user' and binding in _ADMIN_BINDING_STEPS:
            # 认不出本人且本机 local/main 没有唯一飞书管理员（TUI 与登录卡都靠它）：先绑定，不能直接让模型 authorize。
            result['required_action'] = 'bind_admin_identity'
            result['setup_instructions'] = (
                f'1) {_ADMIN_BINDING_STEPS[binding]}；2) {_PASTE_BACK_STEP}。' if admin_view
                else '飞书授权暂不可用，已通知管理员。'
            )
        result['capabilities'] = features
        return _status_first(result)
    result['oauth_status'] = status['status']
    result['granted_scopes'] = status['granted_scopes'].split()
    result['granted_scope_count'] = len(result['granted_scopes'])
    if result['granted_scopes']:
        # 已存授权相对当前申请清单的差：重新授权会新增哪些、哪些已不在清单里（configuration_changed 时据此决策）。
        result['configured_scopes_not_granted'] = sorted(set(scopes) - set(result['granted_scopes']))
        result['granted_scopes_not_configured'] = sorted(set(result['granted_scopes']) - set(scopes))
    if status['status'] == 'ready' and not result['missing_requested_scopes']:
        result['required_action'] = ('none' if set(required).issubset(result['granted_scopes'])
                                     else 'reauthorize_current_user')
    result['capabilities'] = features
    return _status_first(result)
