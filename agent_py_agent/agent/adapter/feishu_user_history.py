"""本人OAuth可见会话、历史与消息搜索；只复用原密文授权/刷新及受控CLI，不借租户身份。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from ..settings.capability_config import FEISHU_USER_SCOPES
from .feishu_message_history import (
    ChannelMessageHistoryError,
    HistoryLimits,
    _decode_cursor,
    _encode_cursor,
    _identifier,
    _list_chat_messages,
    _message,
    capability_config_for_agent,
    deployment_capability_config,
    invalid_argument,
    resolve_effective_owner_policy,
    unix_seconds,
    validate_history_query,
)


# LLM: 搜索和补名字的上界集中为类属性；每页命中数固定，续读游标才能准确跳过同页已处理的命中。
# 类用途: 限制一次搜索的页数、命中读取、补充请求和时间预算，保证在工具 35 秒超时前返回。
class SearchLimits:
    # 真机验证过的每页命中数；不随 limit 变化，并写进游标绑定。
    PAGE_SIZE = 20
    MAX_PAGES = 2
    DEFAULT_RESULTS = 20
    # 两页命中的上限；每条命中都要单独读一次正文（真机每次约 0.3–0.6 秒）。
    MAX_RESULTS = 40
    MAX_QUERY_CHARS = 256
    MAX_CHAT_IDS = 32
    BUDGET_SECONDS = 25.0
    # 读命中时给会话信息和名字补充留出的时间。
    ENRICH_RESERVE_SECONDS = 8.0
    # 每页命中最多来自 20 个会话；实际补到几个由剩余时间决定。
    MAX_ENRICH_CHATS = 20
    MEMBER_PAGE_SIZE = 100
    MAX_MEMBER_PAGES = 2
    MAX_CONTACT_LOOKUPS = 10
    # list 结果补名字的独立预算，不占历史读取的 8 秒。
    NAME_BUDGET_SECONDS = 5.0


class UserHistoryIdentity:
    """每页重取同一owner/actor的原授权；token仅在本次调用栈，不进入结果或cursor。"""

    # 飞书文档整数码到宿主码；只看整数码和 HTTP 状态，不解析供应商正文。
    PROVIDER_ERRORS = {
        230002: 'FEISHU_BOT_GROUP_MEMBERSHIP_REQUIRED', 230013: 'FEISHU_TARGET_OUT_OF_APP_RANGE',
        230027: 'FEISHU_PROVIDER_SCOPE_REQUIRED', 231203: 'FEISHU_CHAT_TYPE_UNSUPPORTED',
        231204: 'FEISHU_APP_USER_IDENTITY_UNSUPPORTED', 232011: 'FEISHU_USER_NOT_IN_CHAT',
        99991672: 'FEISHU_PROVIDER_SCOPE_REQUIRED', 99991679: 'FEISHU_PROVIDER_SCOPE_REQUIRED',
    }
    CLOUD_ERRORS = {
        'FEISHU_USER_AUTH_REQUIRED': 'FEISHU_USER_AUTH_REQUIRED', 'FEISHU_CLOUD_AUTH_INVALID': 'FEISHU_USER_AUTH_REQUIRED',
        'FEISHU_CREDENTIAL_UNAVAILABLE': 'FEISHU_USER_AUTH_REQUIRED', 'FEISHU_CLI_UNAVAILABLE': 'FEISHU_CLI_UNAVAILABLE',
        'FEISHU_CLOUD_SCOPE_REQUIRED': 'FEISHU_PROVIDER_SCOPE_REQUIRED',
        'FEISHU_CLOUD_RESOURCE_FORBIDDEN': 'CHANNEL_MESSAGES_PERMISSION_DENIED',
        'FEISHU_CLOUD_RATE_LIMITED': 'CHANNEL_MESSAGES_RATE_LIMITED',
    }

    def __init__(self, agent):
        self.agent = agent
        self.identity = None
        self.binding = None

    def check(self):
        from ..conversation.host_actor import HostActorError
        from ..conversation.tool_approval_scope import tool_approval_scope
        from ..user_space.feishu_oauth import (
            FeishuOAuthError,
            _assert_network,
            oauth_actor,
            user_access_token,
        )
        from .feishu_cli import UserCloudIdentity

        home = self.agent.home_paths
        # 群 owner 没有本人身份：在读配置、取 token 和任何 HTTP 之前拒绝。
        if getattr(home, 'owner_kind', '') == 'group':
            raise ChannelMessageHistoryError('CHANNEL_MESSAGES_SCOPE_UNVERIFIED')
        if (getattr(capability_config_for_agent(self.agent), 'feishu_chat_history_enabled', False) is not True
                or deployment_capability_config(home).feishu_chat_history_enabled is not True):
            raise ChannelMessageHistoryError('CHANNEL_MESSAGES_DISABLED')
        if not resolve_effective_owner_policy(home).network_enabled:
            raise ChannelMessageHistoryError('NETWORK_DISABLED')
        if not deployment_capability_config(home).feishu_cli_backend_enabled:
            raise ChannelMessageHistoryError('FEISHU_CLI_BACKEND_DISABLED')
        try:
            _assert_network(self.agent)
        except (OSError, ValueError, TypeError):
            raise ChannelMessageHistoryError('NETWORK_DISABLED') from None
        try:
            token = user_access_token(self.agent)
            current = self.agent._current_run_params
            scope = tool_approval_scope(self.agent, str(current.run_id or current.task_id))
            actor = oauth_actor(self.agent, scope)
            self.identity = UserCloudIdentity(self.agent.config.feishu_app_id, self.agent.config.feishu_app_secret, token, actor)
            binding = ('user', home.owner_id, self.identity.app_id, actor)
            if self.binding is not None and binding != self.binding:
                raise ChannelMessageHistoryError('FEISHU_USER_AUTH_REQUIRED')
            self.binding = binding
            return binding
        except HostActorError as error:
            # local/main 未绑定或绑定了多个飞书管理员时，无法确定本人身份。
            raise ChannelMessageHistoryError('PERSONAL_IDENTITY_UNAVAILABLE', {'identity_reason': error.error_code}) from None
        except FeishuOAuthError as error:
            if error.reason_code in {'PERSONAL_IDENTITY_UNAVAILABLE', 'NETWORK_DISABLED'}:
                raise ChannelMessageHistoryError(error.reason_code) from None
            raise ChannelMessageHistoryError('FEISHU_USER_AUTH_REQUIRED') from None
        except (OSError, ValueError, TypeError, AttributeError):
            raise ChannelMessageHistoryError('FEISHU_USER_AUTH_REQUIRED') from None

    def read(self, path, remaining, *, method='GET', body=None):
        from .feishu_cli import request_cli_cloud_api
        from .feishu_cloud import FeishuCloudError
        try:
            data = request_cli_cloud_api(self.identity, method, path, body, user_token=self.identity.token,
                                         read_only=True, timeout=min(remaining, 25))
        except FeishuCloudError as error:
            raise self.provider_error(error) from None
        # 原CLI公开投影将非秘密page_token改名，内部reader恢复同一供应商续点，不当作授权。
        if 'next_cursor' in data:
            data = {**data, 'page_token': data['next_cursor']}
        return data

    @classmethod
    def provider_error(cls, error):
        facts = {name: value for name, value in (('provider_code', error.provider_code), ('http_status', error.http_status))
                 if type(value) is int and value}
        code = cls.PROVIDER_ERRORS.get(error.provider_code) or cls.CLOUD_ERRORS.get(error.code, 'FEISHU_PROVIDER_UNAVAILABLE')
        return ChannelMessageHistoryError(code, facts)


# LLM: 名字只在本次调用的内存里，不落盘、不跨调用；成员表优先，本人通讯录兜底；失败只写覆盖说明，不影响消息结果。
# 类用途: 把发送者 open_id 解析成名字，供 list/search 共用；read 为本人身份的只读请求函数。
class UserNameResolver:
    CONTACT_SCOPES = FEISHU_USER_SCOPES['resolve_user_names']

    def __init__(self, read, *, deadline):
        self._read = read
        self._deadline = deadline
        self.names = {}
        self.members = {}
        self.reasons = []
        self.notes = []
        self._contact_calls = 0
        self._contact_blocked = False

    def _remaining(self):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self.reasons.append('name_budget')
        return remaining

    # 函数用途: 分页读会话成员（不含机器人），直到 wanted 都有名字、没有下一页或到页数上限。
    def load_chat(self, chat_id, wanted, *, need_members=False):
        members = self.members.setdefault(chat_id, [])
        token, tokens = '', {''}
        for page in range(SearchLimits.MAX_MEMBER_PAGES):
            if not set(wanted) - set(self.names) and (members or not need_members):
                return
            remaining = self._remaining()
            if remaining <= 0:
                return
            query = {'member_id_type': 'open_id', 'page_size': SearchLimits.MEMBER_PAGE_SIZE}
            if token:
                query['page_token'] = token
            try:
                data = self._read('/im/v1/chats/' + quote(chat_id, safe='') + '/members?' + urlencode(query), remaining)
            except ChannelMessageHistoryError:
                self.reasons.append('chat_members_failed')
                return
            rows, more, token = data.get('items'), data.get('has_more'), data.get('page_token', '')
            # 官方文档：同时入群的成员会一次返回，单页条数可以超过 page_size，不按页大小判坏页。
            if (not isinstance(rows, list) or type(more) is not bool or type(token) is not str
                    or more and (not token or token in tokens)):
                self.reasons.append('chat_members_invalid')
                return
            for row in rows:
                if (isinstance(row, dict) and _identifier(row.get('member_id'))
                        and row.get('member_id_type', 'open_id') == 'open_id'):
                    members.append(row['member_id'])
                    if type(row.get('name')) is str and row['name']:
                        self.names.setdefault(row['member_id'], row['name'][:HistoryLimits.MAX_TEXT_CHARS])
            if not more:
                return
            tokens.add(token)
        if set(wanted) - set(self.names):
            self.reasons.append('chat_members_page_limit')

    # 函数用途: 对成员表里没有的人逐个查本人通讯录；缺用户身份通讯录权限时只记一次说明并停止。
    def lookup_contacts(self, ids):
        for open_id in [value for value in dict.fromkeys(ids) if value not in self.names]:
            if self._contact_blocked:
                return
            if self._contact_calls >= SearchLimits.MAX_CONTACT_LOOKUPS:
                self.reasons.append('contact_lookup_limit')
                return
            remaining = self._remaining()
            if remaining <= 0:
                return
            self._contact_calls += 1
            try:
                data = self._read('/contact/v3/users/' + quote(open_id, safe='') + '?user_id_type=open_id', remaining)
            except ChannelMessageHistoryError as error:
                if error.details.get('provider_code') in {99991672, 99991679}:
                    self._contact_blocked = True
                    self.notes.append('通讯录兜底查名字缺少用户身份权限 ' + ' 或 '.join(self.CONTACT_SCOPES)
                                      + '：需管理员在飞书开发者后台为应用开通（用户身份）并发布版本，然后每个人重新授权 feishu_auth(action="authorize")。')
                else:
                    self.reasons.append('contact_lookup_failed')
                continue
            user = data.get('user')
            name = user.get('name') if isinstance(user, dict) else None
            if type(name) is str and name:
                self.names[open_id] = name[:HistoryLimits.MAX_TEXT_CHARS]
            else:
                self.reasons.append('contact_name_missing')

    def coverage(self, ids):
        unresolved = [value for value in dict.fromkeys(ids) if value not in self.names]
        return {'status': 'partial' if unresolved else 'complete', 'unresolved_count': len(unresolved),
                'reasons': list(dict.fromkeys(self.reasons)) if unresolved else [], 'notes': list(dict.fromkeys(self.notes))}


# 函数用途: 只把有 open_id 的真人发送者交给名字解析；机器人(app_id)和匿名发送者不查名字。
def _user_sender_id(sender_type, id_type, sender_id):
    return sender_id if sender_type == 'user' and id_type == 'open_id' and _identifier(sender_id) else ''


def list_user_messages(
    agent,
    chat_id,
    *,
    start_time=None,
    end_time=None,
    sender_ids=(),
    cursor='',
    limit=50,
):
    if not _identifier(chat_id):
        raise invalid_argument('chat_id', 'list_chats 返回的精确 chat_id 字符串')
    start, end, senders, cursor, limit = validate_history_query(
        start_time=start_time,
        end_time=end_time,
        sender_ids=sender_ids,
        cursor=cursor,
        limit=limit,
    )
    identity = UserHistoryIdentity(agent)
    deadline = time.monotonic() + HistoryLimits.BUDGET_SECONDS
    mode = None

    def check():
        nonlocal mode

        authority = identity.check()
        def remaining():
            amount = deadline - time.monotonic()
            if amount <= 0:
                raise ChannelMessageHistoryError('FEISHU_PROVIDER_UNAVAILABLE')
            return amount
        path = '/im/v1/chats/' + quote(chat_id, safe='')
        chat = identity.read(path + '?user_id_type=open_id', remaining())
        current_mode = chat.get('chat_mode')
        # 飞书文档：不在会话里的调用者只拿到群名、头像、人数和状态，不含 chat_mode。
        if current_mode is None or current_mode == '':
            raise ChannelMessageHistoryError('FEISHU_USER_NOT_IN_CHAT')
        if current_mode not in {'p2p', 'group', 'topic'} or mode is not None and mode != current_mode:
            raise ChannelMessageHistoryError('FEISHU_PROVIDER_RESPONSE_INVALID')
        mode = current_mode
        if mode != 'p2p':
            own = identity.read(path + '/members/is_in_chat', remaining())
            if own.get('is_in_chat') is not True:
                raise ChannelMessageHistoryError('FEISHU_USER_NOT_IN_CHAT')
        # 本人身份读群不预查本应用机器人是否在群：真机验证本人token可读无机器人群和外部群，由飞书按本人权限判定。
        if identity.check() != authority:
            raise ChannelMessageHistoryError('FEISHU_USER_AUTH_REQUIRED')
        return (*authority, mode)

    authority = check()
    result = _list_chat_messages(chat_id, start=start, end=end, senders=senders, cursor=cursor, limit=limit,
        authority=authority, check_authority=check, read_page=identity.read, deadline=deadline)
    names = UserNameResolver(identity.read, deadline=time.monotonic() + SearchLimits.NAME_BUDGET_SECONDS)
    wanted = [value for item in result['items']
              if (value := _user_sender_id(item['sender_type'], item['sender_id_type'], item['sender_id']))]
    if wanted:
        names.load_chat(chat_id, wanted)
        names.lookup_contacts(wanted)
    for item in result['items']:
        item['sender_name'] = names.names.get(_user_sender_id(item['sender_type'], item['sender_id_type'], item['sender_id']), '')
    result['coverage']['sender_names'] = names.coverage(wanted)
    # 补名字后再核一次本人授权；撤销或换配置时丢弃已缓冲结果。
    if identity.check() != authority[:4]:
        raise ChannelMessageHistoryError('FEISHU_USER_AUTH_REQUIRED')
    return result


def validate_user_chat_query(*, cursor='', limit=50, chat_types=('p2p', 'group')):
    if type(limit) is not int or not 1 <= limit <= HistoryLimits.MAX_MESSAGES:
        raise invalid_argument('limit', f'1 至 {HistoryLimits.MAX_MESSAGES} 的整数')
    if type(cursor) is not str or len(cursor) > HistoryLimits.MAX_CURSOR_CHARS:
        raise invalid_argument('cursor', '同一查询上次返回的 next_cursor 原样字符串')
    if (not isinstance(chat_types, (list, tuple)) or not chat_types
            or any(type(value) is not str or value not in {'p2p', 'group'} for value in chat_types)):
        raise invalid_argument('chat_types', '由 "p2p"、"group" 组成的非空数组')
    return sorted(set(chat_types))


def list_user_chats(agent, *, cursor='', limit=50, chat_types=('p2p', 'group')):
    types = validate_user_chat_query(cursor=cursor, limit=limit, chat_types=chat_types)
    identity = UserHistoryIdentity(agent)
    authority = identity.check()
    binding = {'selector': 'user', 'action': 'list_chats', 'authority': list(authority), 'chat_types': types}
    token = _decode_cursor(cursor, binding)
    result, seen, tokens, reasons = [], set(), {token}, []
    deadline = time.monotonic() + HistoryLimits.BUDGET_SECONDS
    more, fetched, pages = True, 0, 0
    for _ in range(HistoryLimits.MAX_PAGES):
        if identity.check() != authority:
            raise ChannelMessageHistoryError('CHANNEL_MESSAGES_SCOPE_UNVERIFIED')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            reasons.append('time_budget')
            break
        size = min(HistoryLimits.PAGE_SIZE, limit - len(result))
        if not size:
            reasons.append('result_limit')
            break
        query = {'types': ','.join(types), 'user_id_type': 'open_id', 'page_size': size}
        if token:
            query['page_token'] = token
        data = identity.read('/im/v1/chats?' + urlencode(query), remaining)
        rows, more, following = data.get('items'), data.get('has_more'), data.get('page_token', '')
        if (not isinstance(rows, list) or len(rows) > size or type(more) is not bool
                or type(following) is not str or len(following) > HistoryLimits.MAX_PROVIDER_CURSOR_CHARS
                or more and (not following or following in tokens)):
            raise ChannelMessageHistoryError('FEISHU_PROVIDER_RESPONSE_INVALID')
        pages += 1
        fetched += len(rows)
        for row in rows:
            if not isinstance(row, dict) or not _identifier(row.get('chat_id')):
                raise ChannelMessageHistoryError('FEISHU_PROVIDER_RESPONSE_INVALID')
            item = {'chat_id': row['chat_id']}
            for field in ('name', 'description', 'chat_mode', 'p2p_target_id', 'p2p_target_type'):
                value = row.get(field, '')
                if type(value) is not str:
                    raise ChannelMessageHistoryError('FEISHU_PROVIDER_RESPONSE_INVALID')
                item[field] = value[:HistoryLimits.MAX_TEXT_CHARS]
                if len(value) > HistoryLimits.MAX_TEXT_CHARS:
                    reasons.append('text_truncated')
            # 单聊列举依赖 types=p2p（仅本人身份）；平台若忽略该参数，行里没有 chat_mode，无法区分单聊与群。
            if 'p2p' in types and not item['chat_mode']:
                reasons.append('p2p_listing_unverified')
            if item['chat_id'] not in seen:
                result.append(item)
                seen.add(item['chat_id'])
        token = following if more else ''
        if not more:
            break
        tokens.add(token)
    else:
        reasons.append('page_budget')
    if identity.check() != authority:
        raise ChannelMessageHistoryError('CHANNEL_MESSAGES_SCOPE_UNVERIFIED')
    return {'schema_version': 'channel_chat_page.v1', 'selector': 'user', 'items': result,
        'next_cursor': _encode_cursor(binding, token) if more else '', 'has_more': more,
        'pages_read': pages, 'fetched_count': fetched,
        'coverage': {'scope': 'provider_visible_user_chats', 'status': 'partial' if more or reasons else 'complete',
                     'chat_types': types, 'reasons': list(dict.fromkeys(reasons))}}


# LLM: 只校验形状，不联网、不补默认关键词；时间统一为 Unix 秒，与 list 同一合同。
# 函数用途: 规整搜索参数，返回进入游标绑定的条件、游标和条数。
def validate_user_search(*, query=None, chat_type=None, chat_ids=(), sender_type=None, start_time=None,
                         end_time=None, cursor='', limit=SearchLimits.DEFAULT_RESULTS):
    if (type(query) is not str or not query.strip() or len(query) > SearchLimits.MAX_QUERY_CHARS
            or any(ord(character) < 32 for character in query)):
        raise invalid_argument('query', f'必填：非空搜索关键词字符串，不含换行等控制字符，最多 {SearchLimits.MAX_QUERY_CHARS} 字')
    if chat_type is not None and chat_type not in {'p2p', 'group'}:
        raise invalid_argument('chat_type', '"p2p"（只搜单聊）或 "group"（只搜群聊）；不传表示都搜')
    if (not isinstance(chat_ids, (list, tuple)) or len(chat_ids) > SearchLimits.MAX_CHAT_IDS
            or any(not _identifier(value) for value in chat_ids)):
        raise invalid_argument('chat_ids', f'最多 {SearchLimits.MAX_CHAT_IDS} 个 list_chats 返回的精确 chat_id 字符串组成的数组')
    if sender_type is not None and sender_type not in {'user', 'bot'}:
        raise invalid_argument('sender_type', '"user"（只要真人发的）或 "bot"（只要机器人发的）；不传表示都要')
    start = None if start_time is None else unix_seconds('start_time', start_time)
    end = None if end_time is None else unix_seconds('end_time', end_time)
    if start is not None and end is not None and start >= end:
        raise invalid_argument('end_time', '大于 start_time 的 Unix 秒整数')
    if type(limit) is not int or not 1 <= limit <= SearchLimits.MAX_RESULTS:
        raise invalid_argument('limit', f'1 至 {SearchLimits.MAX_RESULTS} 的整数（不传为 {SearchLimits.DEFAULT_RESULTS}）')
    if type(cursor) is not str or len(cursor) > HistoryLimits.MAX_CURSOR_CHARS:
        raise invalid_argument('cursor', '同一查询上次返回的 next_cursor 原样字符串')
    terms = {'query': query, 'chat_type': chat_type, 'chat_ids': sorted(set(chat_ids)), 'sender_type': sender_type,
             'start_time': start, 'end_time': end}
    return terms, cursor, limit


# LLM: 续读位置是“供应商页码 + 该页已处理命中数”；页大小固定并进入绑定，跳过数才指向同一批命中。
# 函数用途: 解出续读位置；格式不符按 cursor 参数错误拒绝。
def _search_position(token):
    if not token:
        return '', 0
    try:
        skip, page_token = json.loads(token)
        if type(skip) is not int or not 0 <= skip < SearchLimits.PAGE_SIZE or type(page_token) is not str:
            raise ValueError('invalid search position')
        return page_token, skip
    except (ValueError, TypeError, RecursionError):
        raise invalid_argument('cursor', '同一查询上次返回的 next_cursor 原样字符串') from None


# 官方 AppLink“打开聊天页面”协议，单聊和群聊都用 openChatId（oc_ 开头）；不自造消息级链接。
def _chat_link(chat_id):
    return 'https://applink.feishu.cn/client/chat/open?openChatId=' + quote(chat_id, safe='') if chat_id.startswith('oc_') else ''


# 函数用途: 把毫秒时间转成宿主本地时区的 ISO-8601 文本，超出范围时留空。
def _local_time(milliseconds):
    try:
        return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).astimezone().isoformat(timespec='seconds')
    except (OverflowError, ValueError, OSError):
        return ''


# 命中读取失败分两类：授权或应用级失败对所有命中都一样，整体失败不发布；其余只记录该条并继续。
def _fatal_hit_error(error):
    if error.error_code in {'FEISHU_USER_AUTH_REQUIRED', 'FEISHU_APP_USER_IDENTITY_UNSUPPORTED', 'FEISHU_CLI_UNAVAILABLE',
                            'NETWORK_DISABLED', 'PERSONAL_IDENTITY_UNAVAILABLE'}:
        return True
    return error.error_code == 'FEISHU_PROVIDER_SCOPE_REQUIRED' and error.details.get('provider_code') != 230027


# 函数用途: 读一条命中正文并按 _message 规整（每条 2000 字上限）；返回 (条目, 截断, 原因, 是否已撤回)。
def _read_hit(identity, message_id, terms, deadline):
    data = identity.read('/im/v1/messages/' + quote(message_id, safe=''), deadline - time.monotonic())
    rows = data.get('items')
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or rows[0].get('message_id') != message_id or not _identifier(rows[0].get('chat_id'))):
        raise ChannelMessageHistoryError('FEISHU_PROVIDER_RESPONSE_INVALID')
    row = rows[0]
    start = 0 if terms['start_time'] is None else terms['start_time']
    end = 253402300800 if terms['end_time'] is None else terms['end_time']
    item, truncated, reason = _message(row, row['chat_id'], start, end, ())
    if item is None:
        return None, False, reason, row.get('deleted') is True
    entry = {'message_id': item['message_id'], 'create_time': item['create_time'],
             'create_time_local': _local_time(item['create_time']), 'msg_type': item['msg_type'], 'text': item['text'],
             'parent_id': item['parent_id'], 'thread_id': item['thread_id'],
             'sender': {'id': item['sender_id'], 'id_type': item['sender_id_type'], 'sender_type': item['sender_type'], 'name': ''},
             'chat': {'chat_id': row['chat_id'], 'chat_type': '', 'chat_name': '', 'link': _chat_link(row['chat_id'])}}
    return entry, truncated, reason, False


# 函数用途: 取一页搜索命中（只有消息 ID）；坏页整体拒绝，不当作空结果。
def _search_page(identity, body, page_token, deadline):
    query = {'page_size': SearchLimits.PAGE_SIZE, 'user_id_type': 'open_id'}
    if page_token:
        query['page_token'] = page_token
    data = identity.read('/search/v2/message?' + urlencode(query), deadline - time.monotonic(), method='POST', body=body)
    ids, more, following = data.get('items', []), data.get('has_more'), data.get('page_token', '')
    # 官方文档：has_more 为 false 时不返回 page_token；没有命中也没有续页的空页按“没有更多”处理。
    if ids == [] and more is None and following == '':
        more = False
    if (not isinstance(ids, list) or len(ids) > SearchLimits.PAGE_SIZE or any(not _identifier(value) for value in ids)
            or type(more) is not bool or type(following) is not str
            or len(following) > HistoryLimits.MAX_PROVIDER_CURSOR_CHARS - 32 or more and (not following or following == page_token)):
        raise ChannelMessageHistoryError('FEISHU_PROVIDER_RESPONSE_INVALID')
    return ids, more, following


# LLM: 读命中阶段必须给会话信息和名字留出时间；读不完的命中由续读游标接着读，不丢也不重复。
# 函数用途: 依次取搜索页并逐条读命中，返回读到的条目和停止原因及续读位置。
def _scan_hits(identity, authority, body, terms, limit, deadline, position):
    page_token, skip = position
    state = {'items': [], 'failed': [], 'filtered': {}, 'reasons': [], 'pages': 0, 'examined': 0, 'stop': ''}
    seen = set()
    sender_kind = {'user': 'user', 'bot': 'app'}.get(terms['sender_type'])
    for page_number in range(SearchLimits.MAX_PAGES):
        if deadline - time.monotonic() <= SearchLimits.ENRICH_RESERVE_SECONDS:
            state['stop'] = 'time_budget'
            break
        if page_number and identity.check() != authority:
            raise ChannelMessageHistoryError('FEISHU_USER_AUTH_REQUIRED')
        try:
            ids, more, following = _search_page(identity, body, page_token, deadline)
        except ChannelMessageHistoryError as error:
            # 第一页失败没有可发布内容；后续页的非授权失败保留已读命中，游标从失败页重试。
            if page_number == 0 or _fatal_hit_error(error):
                raise
            state['stop'] = 'rate_limited' if error.error_code == 'CHANNEL_MESSAGES_RATE_LIMITED' else 'search_page_failed'
            break
        state['pages'] += 1
        index = skip
        while index < len(ids):
            if len(state['items']) >= limit:
                state['stop'] = 'result_limit'
            elif deadline - time.monotonic() <= SearchLimits.ENRICH_RESERVE_SECONDS:
                state['stop'] = 'time_budget'
            if state['stop']:
                break
            message_id = ids[index]
            if message_id in seen:
                state['filtered']['duplicate'] = state['filtered'].get('duplicate', 0) + 1
                index += 1
                continue
            try:
                entry, truncated, reason, deleted = _read_hit(identity, message_id, terms, deadline)
            except ChannelMessageHistoryError as error:
                if _fatal_hit_error(error):
                    raise
                if error.error_code == 'CHANNEL_MESSAGES_RATE_LIMITED':
                    state['stop'] = 'rate_limited'
                    break
                state['failed'].append({'message_id': message_id, 'error_code': error.error_code, **error.details})
                seen.add(message_id)
                state['examined'] += 1
                index += 1
                continue
            seen.add(message_id)
            state['examined'] += 1
            index += 1
            if reason == 'invalid_message':
                state['failed'].append({'message_id': message_id, 'error_code': 'FEISHU_PROVIDER_RESPONSE_INVALID'})
                continue
            dropped = ('deleted' if deleted else 'time_window') if entry is None else (
                'chat_ids' if terms['chat_ids'] and entry['chat']['chat_id'] not in terms['chat_ids'] else
                'sender_type' if sender_kind and entry['sender']['sender_type'] != sender_kind else '')
            if dropped:
                state['filtered'][dropped] = state['filtered'].get(dropped, 0) + 1
                continue
            state['reasons'].extend(value for value in (reason, 'text_truncated' if truncated else '') if value)
            state['items'].append(entry)
        if state['stop']:
            return state, (page_token, index)
        if not more:
            return state, None
        page_token, skip = following, 0
        if len(state['items']) >= limit:
            state['stop'] = 'result_limit'
            return state, (page_token, skip)
    else:
        state['stop'] = 'page_budget'
    return state, (page_token, skip)


# LLM: 会话信息与名字只做有界补充，失败只进覆盖说明；按请求的会话类型复核命中，无法核实的标出来不静默删除。
#   按命中顺序逐个会话先读会话信息再读成员，时间用完时前面的会话是完整的，后面的如实标为未补全。
# 函数用途: 给命中补会话类型、名称、单聊对方和发送者名字。
def _enrich_hits(identity, items, terms, actor, deadline):
    order = list(dict.fromkeys(entry['chat']['chat_id'] for entry in items))
    wanted_modes = {'p2p': {'p2p'}, 'group': {'group', 'topic'}}.get(terms['chat_type'])
    senders = {}
    for entry in items:
        sender = entry['sender']
        open_id = _user_sender_id(sender['sender_type'], sender['id_type'], sender['id'])
        if open_id:
            senders.setdefault(entry['chat']['chat_id'], []).append(open_id)
    chats, info_reasons = {}, []
    names = UserNameResolver(identity.read, deadline=deadline)
    if len(order) > SearchLimits.MAX_ENRICH_CHATS:
        info_reasons.append('chat_enrich_limit')
    for chat_id in order[:SearchLimits.MAX_ENRICH_CHATS]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            info_reasons.append('chat_info_budget')
            break
        try:
            info = identity.read('/im/v1/chats/' + quote(chat_id, safe='') + '?user_id_type=open_id', remaining)
            mode, name = info.get('chat_mode'), info.get('name')
            chats[chat_id] = {'chat_type': mode if mode in {'p2p', 'group', 'topic'} else '',
                              'chat_name': name[:HistoryLimits.MAX_TEXT_CHARS] if type(name) is str else ''}
        except ChannelMessageHistoryError:
            info_reasons.append('chat_info_failed')
        mode = chats.get(chat_id, {}).get('chat_type', '')
        if wanted_modes and mode and mode not in wanted_modes:
            continue
        if senders.get(chat_id) or mode == 'p2p':
            names.load_chat(chat_id, senders.get(chat_id, ()), need_members=mode == 'p2p')
    kept, filtered = [], 0
    for entry in items:
        mode = chats.get(entry['chat']['chat_id'], {}).get('chat_type', '')
        if wanted_modes and mode and mode not in wanted_modes:
            filtered += 1
            continue
        if wanted_modes and not mode:
            info_reasons.append('chat_type_unverified')
        kept.append(entry)
    wanted_ids = [value for entry in kept
                  if (value := _user_sender_id(entry['sender']['sender_type'], entry['sender']['id_type'], entry['sender']['id']))]
    names.lookup_contacts(wanted_ids)
    for entry in kept:
        sender, chat = entry['sender'], entry['chat']
        sender['name'] = names.names.get(_user_sender_id(sender['sender_type'], sender['id_type'], sender['id']), '')
        info = chats.get(chat['chat_id'], {})
        chat['chat_type'], chat['chat_name'] = info.get('chat_type', ''), info.get('chat_name', '')
        if chat['chat_type'] == 'p2p':
            partner = next((value for value in names.members.get(chat['chat_id'], ()) if value != actor), '')
            chat['partner'] = {'id': partner, 'name': names.names.get(partner, '')}
            chat['chat_name'] = chat['chat_name'] or chat['partner']['name']
    unresolved = sum(1 for chat_id in dict.fromkeys(entry['chat']['chat_id'] for entry in kept)
                     if not chats.get(chat_id, {}).get('chat_type'))
    chat_coverage = {'status': 'partial' if unresolved else 'complete', 'unresolved_count': unresolved,
                     'reasons': list(dict.fromkeys(info_reasons))}
    return kept, filtered, chat_coverage, names.coverage(wanted_ids)


# LLM: 只用本人 token 调官方搜索，再逐条读命中；不写本地库或游标水位，内容只进本次结果。
#   读命中、补充信息都在同一时间预算内；单条失败进 coverage，授权类失败整体失败不发布已读内容。
# 函数用途: 按关键词搜索本人可见的单聊和群消息，返回谁在哪个会话什么时候说了什么及会话链接。
def search_user_messages(agent, query=None, *, chat_type=None, chat_ids=(), sender_type=None,
                         start_time=None, end_time=None, cursor='', limit=SearchLimits.DEFAULT_RESULTS):
    terms, cursor, limit = validate_user_search(query=query, chat_type=chat_type, chat_ids=chat_ids,
        sender_type=sender_type, start_time=start_time, end_time=end_time, cursor=cursor, limit=limit)
    identity = UserHistoryIdentity(agent)
    authority = identity.check()
    binding = {'selector': 'user', 'action': 'search', 'authority': list(authority), 'terms': terms,
               'page_size': SearchLimits.PAGE_SIZE}
    position = _search_position(_decode_cursor(cursor, binding))
    deadline = time.monotonic() + SearchLimits.BUDGET_SECONDS
    body = {'query': terms['query']}
    if terms['chat_type']:
        body['chat_type'] = {'p2p': 'p2p_chat', 'group': 'group_chat'}[terms['chat_type']]
    if terms['chat_ids']:
        body['chat_ids'] = terms['chat_ids']
    if terms['sender_type']:
        body['from_type'] = terms['sender_type']
    if terms['start_time'] is not None:
        body['start_time'] = str(terms['start_time'])
    if terms['end_time'] is not None:
        body['end_time'] = str(terms['end_time'])
    try:
        state, resume = _scan_hits(identity, authority, body, terms, limit, deadline, position)
    except ChannelMessageHistoryError as error:
        # 官方文档 1278001：搜索参数不合法；平台不说明是哪个字段，只给期望形状，不猜字段。
        if error.details.get('provider_code') == 1278001:
            raise ChannelMessageHistoryError('TOOL_INVALID_ARGUMENTS', {**error.details, 'expected': (
                'query 为非空关键词；chat_ids 为 list_chats 返回的 chat_id；start_time 小于 end_time（Unix 秒）')}) from None
        raise
    items, chat_filtered, chat_coverage, name_coverage = _enrich_hits(identity, state['items'], terms, authority[3], deadline)
    if chat_filtered:
        state['filtered']['chat_type'] = chat_filtered
    if identity.check() != authority:
        raise ChannelMessageHistoryError('FEISHU_USER_AUTH_REQUIRED')
    reasons = ([state['stop']] if state['stop'] else []) + (['hit_read_failed'] if state['failed'] else []) + state['reasons']
    if 'chat_type_unverified' in chat_coverage['reasons']:
        reasons.append('chat_type_unverified')
    reasons = list(dict.fromkeys(reasons))
    next_cursor = ''
    if resume is not None:
        position_token = json.dumps([resume[1], resume[0]], separators=(',', ':'))
        next_cursor = _encode_cursor(binding, position_token)
    return {'schema_version': 'channel_message_search.v1', 'selector': 'user', 'query': terms['query'],
            'filters': {key: value for key, value in terms.items() if key != 'query' and value not in (None, [])},
            'items': items, 'next_cursor': next_cursor, 'has_more': resume is not None,
            'search_pages_read': state['pages'], 'hits_examined': state['examined'], 'matched_count': len(items),
            'coverage': {'scope': 'provider_search_visible_messages',
                         'status': 'partial' if reasons or resume is not None else 'complete', 'reasons': reasons,
                         'failed_hits': state['failed'], 'filtered_out': state['filtered'],
                         'provider_filters': sorted(set(body) - {'query'}),
                         'body_complete': not any(value in reasons for value in ('text_truncated', 'unsupported_body', 'invalid_body', 'body_budget')),
                         'chat_info': chat_coverage, 'sender_names': name_coverage}}
