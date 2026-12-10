# LLM: 原工具注册表中的只读当前群入口；群号来自 owner，网络上界来自宿主绑定，模型不提供凭据或 HTTP 参数。
# 模块用途: 默认关闭并按需发现的飞书群历史工具，只执行 scope A 的有界 list。
from __future__ import annotations

import json

from ..adapter.feishu_message_history import (
    ChannelMessageHistoryError,
    HistoryLimits,
    current_history_chat,
    invalid_argument,
    list_group_messages,
    validate_history_query,
)
from ..adapter.feishu_user_history import SearchLimits
from ..settings.capability_config import FEISHU_USER_SCOPES
from .models import (
    BaseTool,
    EffectResolverPolicy,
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


# LLM: Schema 不暴露凭据、URL 或写动作；参数与直接执行共用纯校验。
# 函数用途: 声明当前群有界历史、本人会话与消息搜索及覆盖事实，保留默认折叠提示。
def _model_spec():
    return ToolModelSpec(name="channel_messages", description=(
        "只读飞书平台可见历史：默认current_group保留当前群范围；个人助手可显式selector=user用本人OAuth。"
        "先action=status查所需权限/本人授权入口，action=list_chats分页列本人p2p和群，再list指定chat_id。"
        "按事项找人用action=search（仅selector=user）：query必填，可选chat_type、chat_ids、"
        "sender_type=user排除机器人消息、start_time/end_time；每条命中带正文、发送者名字、会话名称和类型、时间及会话链接。"
        "缺授权调用feishu_auth authorize，首次本人同意后宿主自动续期；不借其他用户或群的私人token。"
        "sender_ids按准确ID匹配，不用昵称或角色猜测。"
        f"消息 create_time 返回毫秒；list最多七天、五页、200条，search每次最多{SearchLimits.MAX_RESULTS}条，正文每条最多2000字。"
        "coverage/has_more/next_cursor 明确部分结果与续读；不包含完整话题回复，不创建事件订阅或水位。"
        "current_group要求机器人在群；本人身份读取不要求机器人在群，仍受应用可用范围和用户权限限制；不向用户索取秘密。"),
        input_schema={"type": "object", "additionalProperties": False,
            "required": ["action"], "properties": {
                "action": {"type": "string", "enum": ["list", "list_chats", "search", "status"],
                    "description": "历史消息只读动作：status 查看当前身份所需飞书权限与授权入口，list_chats（仅 selector=user）分页列出本人可见会话，"
                                   "list 读取当前群或指定 chat_id 消息，search（仅 selector=user）按关键词搜索本人可见的单聊和群消息。"},
                "selector": {"type": "string", "enum": ["current_group", "user"],
                    "description": "默认current_group保持当前群范围；user仅本人私人助手OAuth身份。"},
                "chat_id": {"type": "string", "description": "仅user list使用本人可见会话的精确chat_id，先list_chats发现。"},
                "chat_types": {"type": "array", "items": {"type": "string", "enum": ["p2p", "group"]},
                    "description": "仅user list_chats，默认包含p2p和group，不以机器人身份枚举私人会话。"},
                "query": {"type": "string", "minLength": 1, "maxLength": SearchLimits.MAX_QUERY_CHARS,
                          "description": "仅 user search 必填：搜索关键词，原样交给飞书消息搜索。"},
                "chat_type": {"type": "string", "enum": ["p2p", "group"],
                              "description": "仅 user search：p2p 只搜单聊，group 只搜群聊；不传两者都搜。"},
                "chat_ids": {"type": "array", "maxItems": SearchLimits.MAX_CHAT_IDS,
                             "items": {"type": "string", "minLength": 1, "maxLength": 256},
                             "description": "仅 user search：只在这些 list_chats 返回的精确 chat_id 里搜。"},
                "sender_type": {"type": "string", "enum": ["user", "bot"],
                                "description": "仅 user search：user 只要真人发的（排除机器人消息），bot 只要机器人发的；不传都要。"},
                "start_time": {"type": "integer", "minimum": 0, "description": "窗口起点，Unix秒；list 必填，search 可选。"},
                "end_time": {"type": "integer", "minimum": 1, "description": "窗口终点，Unix秒；list 必填且跨度最多七天，search 可选。"},
                "sender_ids": {"type": "array", "maxItems": HistoryLimits.MAX_SENDER_IDS,
                               "items": {"type": "string", "minLength": 1, "maxLength": 256},
                               "description": "可选发送者精确 ID 过滤列表（按平台用户/open_id 精确匹配，不接受昵称猜测）。"},
                "cursor": {"type": "string", "maxLength": HistoryLimits.MAX_CURSOR_CHARS,
                           "description": "原样使用同一 action、同一查询条件上次返回的 next_cursor。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": HistoryLimits.MAX_MESSAGES,
                          "description": f"单次返回的最大消息或会话条数：list/list_chats 为 1 至 {HistoryLimits.MAX_MESSAGES}，"
                                         f"search 为 1 至 {SearchLimits.MAX_RESULTS}（默认 {SearchLimits.DEFAULT_RESULTS}）。"}}},
        hints=ToolModelHints(
            category="capability",
            use_cases=(
                "在飞书群会话中按时间窗口只读读取当前群消息历史（selector=current_group）",
                "在私人助手会话中以本人 OAuth 身份分页列出可见私聊/群会话（list_chats）并读取指定 chat_id 消息",
                "按事项关键词以本人身份搜索单聊和群消息，找出谁在什么时候、哪个会话说了什么（search）",
                "读取前通过 action=status 核查当前身份所需飞书权限范围与授权入口",
            ),
            avoid_when=(
                "向当前群或飞书会话主动发送出站消息时用 send_message（本工具仅只读拉取历史）",
                "检索 Agent 本地已保存的会话归档与对话上下文时用 session_search（本工具查飞书平台侧历史）",
                "发起本人飞书 OAuth 登录授权卡或撤销已存本人授权时用 feishu_auth",
            ),
            examples=(
                '{"action":"status"}',
                '{"action":"list","start_time":1700000000,"end_time":1700086400,"limit":50}',
                '{"action":"list_chats","selector":"user","limit":20}',
                '{"action":"search","selector":"user","query":"负责人","sender_type":"user","limit":20}',
            ),
            default_deferred=True,
            deferred_summary="读取当前群或本人OAuth可见的私聊/群历史，按关键词搜消息找人，列会话和查询授权要求",
            keywords=("飞书", "群聊", "单聊", "历史", "消息", "搜索"),
        ))


_SEARCH_FIELDS = ('query', 'chat_type', 'chat_ids', 'sender_type', 'start_time', 'end_time', 'cursor', 'limit')


# LLM: 无网络/状态副作用；即使绕过注册表直接 execute，也拒绝注入群号、URL 或认证参数。
# 函数用途: 校验动作与公开查询形状，返回供原 adapter 使用的参数；错误指出字段和期望形状。
def _query(params):
    if not isinstance(params, dict):
        raise invalid_argument('params', 'JSON 对象，至少含 action')
    action, selector = params.get('action'), params.get('selector', 'current_group')
    if action not in {'list', 'list_chats', 'search', 'status'}:
        raise invalid_argument('action', '"status"、"list_chats"、"list" 或 "search" 之一')
    if selector not in {'current_group', 'user'}:
        raise invalid_argument('selector', '"current_group"（当前群，机器人身份）或 "user"（本人身份）')
    allowed = {'action', 'selector', '__network_access_mode'}
    if action == 'list':
        allowed |= {'start_time', 'end_time', 'sender_ids', 'cursor', 'limit'}
        if selector == 'user':
            allowed.add('chat_id')
            if not isinstance(params.get('chat_id'), str) or not params['chat_id']:
                raise invalid_argument('chat_id', 'selector="user" 时必填：list_chats 返回的精确 chat_id 字符串')
        query = {key: params[key] for key in ('start_time', 'end_time', 'sender_ids', 'cursor', 'limit') if key in params}
        for field in ('start_time', 'end_time'):
            if field not in query:
                raise invalid_argument(field, 'list 必填：Unix 秒整数，start_time 小于 end_time 且跨度不超过 7 天')
        validate_history_query(**query)
    elif action == 'list_chats':
        if selector != 'user':
            raise invalid_argument('selector', 'list_chats 只支持 "user"（本人身份列出自己的单聊和群）')
        allowed |= {'cursor', 'limit', 'chat_types'}
        query = {key: params[key] for key in ('cursor', 'limit', 'chat_types') if key in params}
        from ..adapter.feishu_user_history import validate_user_chat_query
        validate_user_chat_query(**query)
    elif action == 'search':
        if selector != 'user':
            raise invalid_argument('selector', 'search 只支持 "user"（本人身份搜索自己可见的单聊和群消息）')
        allowed |= set(_SEARCH_FIELDS)
        query = {key: params[key] for key in _SEARCH_FIELDS if key in params}
        from ..adapter.feishu_user_history import validate_user_search
        validate_user_search(**query)
    else:
        query = {}
    extra = sorted(set(params) - allowed)
    if action == 'list' and selector != 'user' and 'chat_id' in extra:
        # list 本身接受 chat_id，只是要求本人身份；说"不接受"会让模型误以为只能读当前群。
        raise invalid_argument('chat_id', 'list 只在 selector="user"（私人助手会话，本人身份）时接受 chat_id：'
                               '{"action":"list","selector":"user","chat_id":"<list_chats 返回的精确 chat_id>",'
                               '"start_time":<Unix秒>,"end_time":<Unix秒>}；不传 selector 或传 "current_group" 时只读当前群，不接受 chat_id')
    if extra:
        raise invalid_argument(extra[0], f'{action} 不接受该参数；可用参数：'
                               + '、'.join(sorted(allowed - {'__network_access_mode'})))
    return action, selector, query


# 本人身份读取的官方文档；搜索命中名字来自成员表，通讯录只做兜底。
_MESSAGE_LIST_DOC = 'https://open.feishu.cn/document/server-docs/im-v1/message/list'
_CHAT_LIST_DOC = 'https://github.com/larksuite/cli/blob/v1.0.98/skills/lark-im/references/lark-im-chat-list.md'
_MESSAGE_SEARCH_DOC = 'https://open.feishu.cn/document/server-docs/search-v2/suite-search/create'
_CHAT_MEMBERS_DOC = 'https://open.feishu.cn/document/server-docs/group/chat-member/get'
# 本人身份所需 scope 只从统一的本人能力表取（与默认申请清单、授权指引同源）。
def _user_scopes(features: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(scope for name in features for scope in FEISHU_USER_SCOPES[name]))


_READ_AS_USER = ('read_own_private_history', 'read_own_group_history')


def _permission_facts(agent, selector, action):
    from ..user_space.feishu_authorization import permission_requirements
    docs = (_MESSAGE_LIST_DOC, _CHAT_LIST_DOC)
    if selector != 'user':
        scopes = ('im:message:readonly', 'im:message.group_msg')
    elif action == 'list_chats':
        scopes = _user_scopes(('list_own_chats',))
    elif action == 'search':
        scopes = _user_scopes(('search_own_messages', *_READ_AS_USER, 'verify_own_group_membership', 'list_own_chat_members'))
        docs = (_MESSAGE_SEARCH_DOC, _MESSAGE_LIST_DOC, _CHAT_MEMBERS_DOC)
    else:
        scopes = _user_scopes(('verify_own_group_membership', *_READ_AS_USER, 'list_own_chat_members'))
    facts = permission_requirements(agent, required_scopes=scopes, identity='user' if selector == 'user' else 'bot',
        official_api_docs=docs)
    if selector == 'user' and action in {'list', 'search'}:
        # 名字优先取会话成员表；成员表查不到的人才用本人通讯录兜底，缺这两个权限只会少名字。
        facts['name_fallback_scopes'] = list(FEISHU_USER_SCOPES['resolve_user_names'])
    return facts


_FAILURE_SPECS = {
    "TOOL_INVALID_ARGUMENTS": (
        "飞书历史查询参数不合法（未发起请求）：action/selector 组合、起止时间戳（不超过7天）或 user 模式必填 chat_id 不符合要求。",
        "invalid_query_parameters",
        '按 Schema 修正参数后再调用；当前群传 {"action":"list","start_time":...,"end_time":...}，个人模式先调用 {"action":"list_chats","selector":"user"} 获取精确 chat_id。',
    ),
    "NETWORK_DISABLED": (
        "当前执行上下文已禁用网络访问（__network_access_mode=disabled），未发起飞书历史请求。",
        "network_access_disabled",
        '当前无网运行边界不能拉取飞书消息；仅可调用本地只读 {"action":"status"}，或在允许网络的会话中查询。',
    ),
    "CHANNEL_MESSAGES_DISABLED": (
        "飞书消息历史读取能力（feishu_chat_history_enabled）当前处于关闭状态，未发起请求。",
        "feature_flag_disabled",
        "需先由管理员或当前 owner 开启 feishu_chat_history_enabled 配置开关，切勿原样重试。",
    ),
    "CHANNEL_MESSAGES_GROUP_REQUIRED": (
        "当前会话未绑定有效飞书群上下文，无法使用 selector=current_group 读取群历史。",
        "current_group_context_missing",
        '私人助手会话请显式传 selector="user"（先 list_chats 发现 chat_id），或切回已授权飞书群会话后使用 current_group。',
    ),
    "CHANNEL_MESSAGES_SCOPE_UNVERIFIED": (
        "当前会话身份与所选历史范围不匹配（群会话不能使用 selector=user，私人会话不能假借未绑定当前群）。",
        "identity_scope_mismatch",
        '群会话请使用默认 selector="current_group"；私人助手会话请使用 selector="user" 并先调用 {"action":"status","selector":"user"} 核验身份。',
    ),
    "CHANNEL_MESSAGES_CHAT_UNVERIFIED": (
        "无法核验当前会话对应的飞书群 chat_id，未读取群消息历史。",
        "current_group_chat_unverified",
        '确认当前对话发生在已接入飞书群内，或在私人助手会话改用 selector="user" 配合 list_chats。',
    ),
    "FEISHU_USER_AUTH_REQUIRED": (
        "当前用户本人飞书 OAuth 授权缺失、已撤销或配置发生变更，未读取本人可见会话历史。",
        "feishu_user_oauth_required",
        '请先调用 feishu_auth(action="authorize") 完成本人飞书登录授权，或用 channel_messages(action="status", selector="user") 查看所需权限。',
    ),
    "FEISHU_PROVIDER_SCOPE_REQUIRED": (
        "飞书应用缺少本次历史查询所需的平台权限范围（scope），请求被飞书平台拒绝。",
        "feishu_provider_scope_missing",
        '请查看返回 permission_guidance.required_scopes 或调用 feishu_auth(action="permissions") 获取开发者后台权限开通链接，开通后再查询。',
    ),
    "CHANNEL_MESSAGES_PERMISSION_DENIED": (
        "飞书平台拒绝当前机器人或本人身份访问目标会话消息（不在会话内或应用可用范围受限）。",
        "feishu_chat_access_denied",
        '先调用 channel_messages(action="status") 核对应用权限并确认机器人/本人仍在目标会话中，不要盲目重复请求。',
    ),
    "CHANNEL_MESSAGES_RATE_LIMITED": (
        "飞书平台历史消息接口触发频控限制，本次只读拉取未完成。",
        "feishu_rate_limited",
        "缩小时间窗口或降低 limit 后稍候再试，禁止连续高频重放同一查询。",
    ),
    "FEISHU_USER_NOT_IN_CHAT": (
        "你不在这个会话里，未读取消息。",
        "user_not_in_chat",
        '请换一个 channel_messages(action="list_chats", selector="user") 返回的 chat_id；已退群的会话需重新入群后才能读取。',
    ),
    "FEISHU_CLI_BACKEND_DISABLED": (
        "本人身份读取需要部署者打开 feishu_cli_backend_enabled（当前关闭），未发起请求。",
        "cli_backend_disabled",
        "请部署者在部署层 capability_config.yaml 设置 feishu_cli_backend_enabled: true 后重试；不要改用机器人身份或他人授权绕过。",
    ),
    "FEISHU_CLI_UNAVAILABLE": (
        "随包飞书 CLI 后端未安装，本人身份读取无法执行，未发起请求。",
        "cli_not_installed",
        "请部署者更新完整安装包（含随包 feishu-cli-host）后重试。",
    ),
    "FEISHU_BOT_GROUP_MEMBERSHIP_REQUIRED": (
        "该群没有本应用机器人，飞书拒绝读取。",
        "bot_not_in_group",
        '请把本应用机器人拉进群，或换一个群；在私人助手会话也可改用 selector="user" 以本人身份读取。',
    ),
    "FEISHU_TARGET_OUT_OF_APP_RANGE": (
        "会话对方不在本应用的可用范围内（或已离职），飞书拒绝读取。",
        "target_out_of_app_range",
        "请管理员在飞书开发者后台「应用发布 > 版本管理与发布」把对方加入可用范围并发布新版本；离职人员的会话无法读取。",
    ),
    "FEISHU_APP_USER_IDENTITY_UNSUPPORTED": (
        "本应用开启了对外共享或关联组织，飞书不支持以本人身份读取消息。",
        "app_user_identity_unsupported",
        '请管理员在飞书开发者后台关闭本应用的对外共享或关联组织并发布新版本；在此之前只能在群里用 selector="current_group" 读当前群。',
    ),
    "FEISHU_CHAT_TYPE_UNSUPPORTED": (
        "这个会话的类型不支持读取消息（例如群开启了保密模式、禁止复制）。",
        "chat_type_unsupported",
        "请换一个会话，或请群主关闭保密限制后再读；不要重复请求同一会话。",
    ),
    "PERSONAL_IDENTITY_UNAVAILABLE": (
        "当前会话没有可用的本人飞书身份，未发起请求。",
        "personal_identity_unavailable",
        "本机 local/main 需要恰好绑定一个飞书管理员：由管理员在自己的飞书私聊里完成管理员绑定，绑定多个时先解除多余的；"
        "普通飞书用户请在本人与机器人的私聊里使用。",
    ),
}


def _diagnose_unavailable_cause(agent, selector: str, exc_type: str) -> tuple[str, str, str]:
    if agent is not None:
        home = getattr(agent, "home_paths", None)
        owner_kind = getattr(home, "owner_kind", "")
        owner_provider = getattr(home, "owner_provider", "")
        if selector == "user" and owner_kind == "group":
            return _FAILURE_SPECS["CHANNEL_MESSAGES_SCOPE_UNVERIFIED"]
        if selector == "current_group" and owner_kind and owner_kind != "group":
            return (
                "当前会话属于个人助手而非飞书群上下文，无法使用默认 selector=current_group 读取当前群。",
                "private_session_missing_current_group",
                '在私人助手会话中请显式指定 selector="user"（先 list_chats 获取 chat_id），或切回目标飞书群会话。',
            )
        if owner_kind != "group" and owner_provider and owner_provider not in {"feishu", "local"}:
            return (
                f"当前会话渠道（{owner_provider}）不支持飞书平台历史读取接口。",
                "unsupported_owner_provider",
                "仅飞书群或绑定飞书身份的助手会话可调用 channel_messages；若需检索本地对话记录请改用 session_search。",
            )
        try:
            from ..adapter.feishu_message_history import (
                capability_config_for_agent,
                deployment_capability_config,
            )

            if home is not None and (
                not capability_config_for_agent(agent).feishu_chat_history_enabled
                or not deployment_capability_config(home).feishu_chat_history_enabled
            ):
                return _FAILURE_SPECS["CHANNEL_MESSAGES_DISABLED"]
        except (ChannelMessageHistoryError, OSError, AttributeError, TypeError, ValueError):
            pass
    suffix = f"（{exc_type}）" if exc_type else ""
    return (
        f"飞书历史读取前置状态或底层通道暂不可用{suffix}，未返回消息记录。",
        "channel_messages_service_unavailable",
        '请先调用 channel_messages(action="status") 检查当前身份的权限配置与可用 selector，确认就绪后再查询。',
    )


# LLM: 输出仅单一定位原因和净化机器码，绝不拼接供应商自由异常、请求 URL 或认证材料。
#   details 只含本地生成的字段名、期望形状和供应商整数码。
# 函数用途: 构造按结构化错误码与就绪状态精确定位的无副作用安全失败回执。
def _failure(code, *, agent=None, params=None, exc_type="", details=None):
    selector = params.get("selector", "current_group") if isinstance(params, dict) else "current_group"
    action = params.get("action", "") if isinstance(params, dict) else ""
    details = dict(details or {})
    if code == "TOOL_INVALID_ARGUMENTS" and details.get("expected"):
        field = details.get("invalid_field", "")
        if details.get("provider_code"):
            # 平台按参数拒绝（请求已发出但未返回消息），平台不说明是哪个字段。
            message = f"飞书拒绝了这组查询参数（平台错误码 {details['provider_code']}，未返回消息），期望：{details['expected']}。"
        elif field:
            message = f"参数 {field} 不合法（未发起请求），期望：{details['expected']}。"
        else:
            message = f"参数不合法（未发起请求），期望：{details['expected']}。"
        cause = "invalid_query_parameters"
        advice = f'按期望形状修正{" " + field if field else "参数"}后再调用；不知道 chat_id 时先调用 {{"action":"list_chats","selector":"user"}}。'
    elif code in _FAILURE_SPECS:
        message, cause, advice = _FAILURE_SPECS[code]
    elif code == "CHANNEL_MESSAGES_UNAVAILABLE":
        message, cause, advice = _diagnose_unavailable_cause(agent, str(selector), exc_type)
    else:
        message = f"飞书历史查询未通过前置或平台校验（错误码 {code}）。"
        cause = code.lower()
        advice = '请先调用 channel_messages(action="status") 核查该错误码对应的权限或范围要求，切勿原样盲目重试。'
    details = {
        **details,
        "cause": cause,
        "error_code": code,
        "selector": str(selector),
        **({"action": str(action)} if action else {}),
        **({"exception_type": exc_type} if exc_type else {}),
    }
    return ToolHandlerOutcome(
        "channel_messages",
        False,
        message,
        error_code=code,
        effect_outcome="not_started",
        result_envelope={"error_details": details},
        next_action=advice,
    )


# LLM: 每次实际执行重新检查开关和实时群证明，不能因注册时开启就永久保留访问权。
# 类用途: 将宿主当前群绑定到冻结的有界消息 reader。
class ChannelMessagesTool(BaseTool):
    model_spec = _model_spec()
    runtime_policy = ToolRuntimePolicy(effect_resolver=EffectResolverPolicy("read_only"),
        timeout_policy=TimeoutPolicy(seconds=35),
        promotes_task_when=(ToolParameterCondition('selector', 'equals', 'user'),),
        input_policy=ToolInputPolicy(internal_parameters=("__network_access_mode",), trusted_parameter_bindings=(
            ("__network_access_mode", TrustedParameterBinding(source_refs=("write_boundary.network_access_mode",),
                                                              authority="host_authoritative")),)))

    # LLM: 注册不读凭据、不初始化连接、不触发网络或文件写入。
    # 函数用途: 保存原宿主 Agent。
    def __init__(self, agent):
        self.agent = agent

    # LLM: 仅本地开关、owner 和网络上界检查；实际证明留到执行，目录检查不能读取群消息。
    # 函数用途: 对关闭、私人 owner 或网络关闭显示不可用。
    def availability(self):
        try:
            home = self.agent.home_paths
            if getattr(home, 'owner_kind', '') == 'group':
                current_history_chat(self.agent)
            else:
                from ..adapter.feishu_message_history import (
                    capability_config_for_agent,
                    deployment_capability_config,
                )
                if (getattr(home, 'owner_provider', '') not in {'feishu', 'local'}
                        or not capability_config_for_agent(self.agent).feishu_chat_history_enabled
                        or not deployment_capability_config(home).feishu_chat_history_enabled):
                    raise ChannelMessageHistoryError('CHANNEL_MESSAGES_DISABLED')
        except (ChannelMessageHistoryError, OSError, AttributeError, TypeError, ValueError):
            return ToolAvailability.unavailable("当前owner的飞书历史入口未启用、供应商不支持或身份范围不可核验。")
        return ToolAvailability.ready()

    # LLM: 调用前只做纯参数校验，不能提前读群证明或消息。
    # 函数用途: 在 handler 之前拒绝非法或越界形状。
    def validate_invocation(self, params, context):
        try:
            _query(params)
        except ChannelMessageHistoryError as exc:
            return _failure("TOOL_INVALID_ARGUMENTS", agent=self.agent, params=params, details=exc.details)
        return None

    # LLM: 宿主继承的 disabled 先于任何授权 HTTP；直接调用同样严格检查形状，授权失败丢弃结果。
    # 函数用途: 读取当前群窗口或本人会话/搜索结果，返回正文及真实部分覆盖事实。
    def execute(self, params):
        try:
            action, selector, query = _query(params)
            if action == 'status':
                facts = _permission_facts(self.agent, selector, 'list')
                facts['supported_selectors'] = ['current_group'] if getattr(self.agent.home_paths, 'owner_kind', '') == 'group' else ['user']
                facts['user_identity_context'] = 'private_owner_only'
                if selector == 'user':
                    facts['chat_discovery'] = _permission_facts(self.agent, selector, 'list_chats')
                    facts['message_search'] = _permission_facts(self.agent, selector, 'search')
                return ToolHandlerOutcome('channel_messages', True, json.dumps(facts, ensure_ascii=False),
                    result_envelope={'permission_guidance': facts})
            if params.get("__network_access_mode") == "disabled":
                return _failure("NETWORK_DISABLED", agent=self.agent, params=params)
            if selector == 'user':
                from ..adapter.feishu_user_history import (
                    list_user_chats,
                    list_user_messages,
                    search_user_messages,
                )
                if action == 'list_chats':
                    result = list_user_chats(self.agent, **query)
                elif action == 'search':
                    result = search_user_messages(self.agent, **query)
                else:
                    result = list_user_messages(self.agent, params['chat_id'], **query)
            else:
                chat_id = current_history_chat(self.agent)
                result = list_group_messages(self.agent, chat_id, **query)
            return ToolHandlerOutcome("channel_messages", True, json.dumps(result, ensure_ascii=False, allow_nan=False),
                                      result_envelope={"channel_messages": result})
        except ChannelMessageHistoryError as exc:
            result = _failure(exc.error_code, agent=self.agent, params=params, details=exc.details)
            if isinstance(params, dict) and params.get('selector') == 'user':
                facts = _permission_facts(self.agent, 'user', params.get('action', 'list'))
                envelope = dict(result.result_envelope or {})
                envelope['permission_guidance'] = facts
                result.result_envelope = envelope
                result.output = json.dumps(
                    {
                        'error_code': exc.error_code,
                        'message': result.output,
                        'next_action': result.next_action,
                        'permission_guidance': facts,
                        'error_details': envelope.get('error_details', {}),
                    },
                    ensure_ascii=False,
                )
            return result
        except (OSError, AttributeError, TypeError, ValueError) as exc:
            return _failure("CHANNEL_MESSAGES_UNAVAILABLE", agent=self.agent, params=params, exc_type=type(exc).__name__)
