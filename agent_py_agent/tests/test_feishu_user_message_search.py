"""本人身份消息搜索、发送者名字与 D3：真实 OAuth 密文 → 工具 → 私有 CLI 进程 → 本机假飞书。

假飞书按真实租户 5 倍规模生成（每人 80 个单聊 + 25 个群，每会话 220 条消息，常用词约 3360 条命中），
owner 矩阵覆盖 local/main（TUI 任务、管理员飞书私聊）、飞书普通用户 A/B、群 owner 和管理员绑定异常。
"""
from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_py_agent.agent.adapter import feishu_cli, feishu_user_history
from agent_py_agent.agent.adapter.feishu_user_history import SearchLimits
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.common.json_io import read_json_object_report, write_json_file_atomic
from agent_py_agent.agent.contracts.errors import ERROR_CONTRACTS
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts.feishu_oauth_service import oauth_callback_payload
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.channel_messages_tool import ChannelMessagesTool
from agent_py_agent.agent.user_space import feishu_oauth as oauth
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.tests._credential_test_helpers import _active

# 真实租户：16 个单聊 + 5 个群，单会话 200+ 条，常用词每页 20+ 条命中且有更多页。这里取 5 倍。
SCALE = 5
P2P_CHATS = 16 * SCALE
GROUP_CHATS = 5 * SCALE
MESSAGES_PER_CHAT = 220
GROUP_SIZES = (12, 60, 150, 260, 520)
BASE_SECONDS = 1_765_000_000
COMMON = '周报'
RARE = '预算审批'
SCOPES = ['offline_access', 'im:chat:read', 'im:chat:readonly', 'im:message:readonly',
          'im:message.p2p_msg:get_as_user', 'im:message.group_msg:get_as_user', 'search:message',
          'im:chat.members:read', 'contact:contact.base:readonly', 'contact:user.base:readonly']
ACTORS = {'tui_main': 'ou_admin', 'p2p_main': 'ou_admin', 'user_a': 'ou_user_a', 'user_b': 'ou_user_b'}
TAGS = {'ou_admin': 'adm', 'ou_user_a': 'ua', 'ou_user_b': 'ub'}
BOT_TOKEN = 'Synthetic-Bot-Token'


class _Reject(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


@dataclass
class _Chat:
    chat_id: str
    ordinal: int
    mode: str
    name: str
    members: list
    bot: str = ''
    rare: bool = False


# 类用途: 按需生成的假飞书租户；消息行由 (会话, 序号) 算出，不在内存里铺满十万条记录。
@dataclass
class _World:
    tokens: dict = field(default_factory=dict)
    chats: dict = field(default_factory=dict)
    directory: dict = field(default_factory=dict)
    requests: list = field(default_factory=list)
    faults: list = field(default_factory=list)
    deleted: set = field(default_factory=set)
    hit_cache: dict = field(default_factory=dict)
    honor_filters: bool = True
    omit_p2p_mode: bool = False
    contact_error: int = 0
    latency: float = 0.0
    after_request: object = None
    identity_checks: int = 0
    spawns: int = 0

    def add_actor(self, actor):
        tag = TAGS[actor]
        if any(chat_id.startswith(f'oc_{tag}_') for chat_id in self.chats):
            return
        ordinal = 0
        for index in range(P2P_CHATS):
            bot = f'cli_{tag}_bot{index:03d}' if index % 4 == 3 else ''
            partner = [] if bot else [(f'ou_{tag}_p{index:03d}', f'联系人{index:03d}')]
            members = [(actor, '本人')] + partner
            if index % 2:
                members.reverse()
            chat = _Chat(f'oc_{tag}_p{index:03d}', ordinal, 'p2p', '', members, bot=bot, rare=index in (1, 3))
            self.chats[chat.chat_id] = chat
            ordinal += 1
        for index in range(GROUP_CHATS):
            size = GROUP_SIZES[index % len(GROUP_SIZES)]
            members = [(f'ou_{tag}_g{index:02d}_{i:03d}', f'同事{index:02d}-{i:03d}') for i in range(size - 1)]
            members.append((actor, '本人'))
            chat = _Chat(f'oc_{tag}_g{index:02d}', ordinal, 'topic' if index % 6 == 5 else 'group',
                         f'项目群{index:02d}', members, bot=f'cli_{tag}_helper', rare=index == 2)
            self.chats[chat.chat_id] = chat
            ordinal += 1
        for chat in list(self.chats.values()):
            self.directory.update(dict(chat.members))

    def fail(self, method, path, *, status=400, code=0, times=-1):
        self.faults.append({'method': method, 'path': path, 'status': status, 'code': code, 'times': times})

    def business(self, *prefixes):
        return [row for row in self.requests if not prefixes or row.path.startswith(prefixes)]

    # 函数用途: 计算一条消息的发送者、时间与正文；常用词每 7 条一条，罕见词每人 3 条（真人单聊、群、机器人单聊）。
    def sender(self, chat, number):
        if chat.mode == 'p2p':
            if number % 2 == 0:
                return {'id': next(member for member, name in chat.members if name == '本人'), 'id_type': 'open_id', 'sender_type': 'user'}
            if chat.bot:
                return {'id': chat.bot, 'id_type': 'app_id', 'sender_type': 'app'}
            return {'id': next(member for member, name in chat.members if name != '本人'), 'id_type': 'open_id', 'sender_type': 'user'}
        if number % 10 == 9:
            return {'id': chat.bot, 'id_type': 'app_id', 'sender_type': 'app'}
        return {'id': chat.members[(number * 37 + chat.ordinal) % len(chat.members)][0], 'id_type': 'open_id', 'sender_type': 'user'}

    def text(self, chat, number):
        if number % 7 == 0:
            filler = '会议纪要' * 625 if chat.ordinal % 3 == 0 else ''
            return f'{COMMON}第{number}期：请同步本周进度。{filler}'
        if number == 13 and chat.rare:
            return f'{RARE}：第{number}条，金额待定'
        return f'日常沟通{number}'

    @staticmethod
    def created(chat, number):
        return (BASE_SECONDS + number * 600 + chat.ordinal) * 1000

    @staticmethod
    def message_id(chat, number):
        return f'om_{chat.chat_id[3:]}_{number:03d}'

    def row(self, chat, number):
        message_id = self.message_id(chat, number)
        return {'message_id': message_id, 'chat_id': chat.chat_id, 'msg_type': 'text',
                'create_time': str(self.created(chat, number)), 'update_time': str(self.created(chat, number)),
                'deleted': message_id in self.deleted, 'updated': False, 'parent_id': '', 'thread_id': '',
                'sender': {**self.sender(chat, number), 'tenant_key': 'synthetic-tenant'},
                'body': {'content': json.dumps({'text': self.text(chat, number)}, ensure_ascii=False)}}

    def member(self, actor, chat_id):
        chat = self.chats.get(chat_id)
        if chat is None:
            raise _Reject(400, 232001)
        return chat, any(member == actor for member, _name in chat.members)

    def hits(self, actor, query):
        key = (actor, query)
        if key not in self.hit_cache:
            tag = TAGS[actor]
            found = [(chat, number) for chat in self.chats.values() if chat.chat_id.startswith(f'oc_{tag}_')
                     for number in range(MESSAGES_PER_CHAT) if query in self.text(chat, number)]
            self.hit_cache[key] = sorted(found, key=lambda hit: -self.created(*hit))
        return self.hit_cache[key]

    def matches(self, chat, number, body):
        sender = self.sender(chat, number)
        seconds = self.created(chat, number) // 1000
        return ((not body.get('chat_ids') or chat.chat_id in body['chat_ids'])
                and (body.get('chat_type') is None or (chat.mode == 'p2p') == (body['chat_type'] == 'p2p_chat'))
                and (body.get('from_type') is None or (sender['sender_type'] == 'app') == (body['from_type'] == 'bot'))
                and int(body.get('start_time', '0')) <= seconds and (body.get('end_time') is None or seconds < int(body['end_time'])))

    def respond(self, method, path, query, body, token):
        actor = self.tokens.get(token)
        if path == '/authen/v1/user_info':
            self.identity_checks += 1
            return (200, {'code': 0, 'data': {'open_id': actor}}) if actor else (401, {'code': 99991663, 'msg': 'token invalid'})
        record = SimpleNamespace(method=method, path=path, query=query, body=body, actor=actor, token=token)
        self.requests.append(record)
        if self.after_request is not None:
            self.after_request(record)
        if self.latency:
            time.sleep(self.latency)
        for fault in self.faults:
            if fault['times'] and fault['method'] == method and path.startswith(fault['path']):
                fault['times'] -= 1
                return fault['status'], {'code': fault['code'], 'msg': 'synthetic rejection', 'data': {}}
        if actor is None:
            return 401, {'code': 99991663, 'msg': 'token invalid'}
        try:
            return 200, {'code': 0, 'msg': 'success', 'data': self.route(method, path, query, body, actor)}
        except _Reject as error:
            return error.status, {'code': error.code, 'msg': 'synthetic rejection', 'data': {}}

    def route(self, method, path, query, body, actor):
        parts = path.strip('/').split('/')
        if method == 'POST' and path == '/search/v2/message':
            return self.search(actor, query, body)
        if method == 'GET' and path == '/im/v1/messages':
            return self.history(actor, query)
        if method == 'GET' and path.startswith('/im/v1/messages/') and len(parts) == 4:
            return self.message(actor, parts[3])
        if method == 'GET' and path == '/im/v1/chats':
            return self.chat_list(actor, query)
        if method == 'GET' and path.startswith('/im/v1/chats/') and len(parts) == 4:
            chat, member = self.member(actor, parts[3])
            if not member:
                return {'name': chat.name, 'avatar': '', 'user_count': str(len(chat.members))}
            return {'chat_mode': chat.mode, 'name': chat.name, 'chat_type': 'private', 'external': False}
        if method == 'GET' and path.startswith('/im/v1/chats/') and parts[4:] == ['members', 'is_in_chat']:
            return {'is_in_chat': self.member(actor, parts[3])[1]}
        if method == 'GET' and path.startswith('/im/v1/chats/') and parts[4:] == ['members']:
            return self.members(actor, parts[3], query)
        if method == 'GET' and path.startswith('/contact/v3/users/') and len(parts) == 4:
            if self.contact_error:
                raise _Reject(400, self.contact_error)
            if parts[3] not in self.directory:
                raise _Reject(400, 41050)
            return {'user': {'open_id': parts[3], 'name': self.directory[parts[3]]}}
        raise _Reject(404, 0)

    # 官方文档：query 必填；chat_type 取 group_chat/p2p_chat；from_type 取 bot/user；时间为秒级时间戳字符串；不合法报 1278001。
    def search(self, actor, query, body):
        allowed = {'query', 'from_ids', 'chat_ids', 'message_type', 'at_chatter_ids', 'from_type', 'chat_type',
                   'start_time', 'end_time'}
        if (not isinstance(body, dict) or set(body) - allowed or type(body.get('query')) is not str
                or body.get('chat_type', 'p2p_chat') not in {'p2p_chat', 'group_chat'}
                or body.get('from_type', 'bot') not in {'bot', 'user'} or not isinstance(body.get('chat_ids', []), list)
                or any(type(body.get(name, '0')) is not str or not body.get(name, '0').isdigit()
                       for name in ('start_time', 'end_time'))
                or not 1 <= int(query.get('page_size', '20')) <= 100):
            raise _Reject(400, 1278001)
        found = self.hits(actor, body['query'])
        if self.honor_filters:
            found = [hit for hit in found if self.matches(*hit, body)]
        size, offset = int(query.get('page_size', '20')), int(query.get('page_token', 'pt-0')[3:])
        page = found[offset:offset + size]
        data = {'items': [self.message_id(*hit) for hit in page], 'has_more': offset + size < len(found)}
        if data['has_more']:
            data['page_token'] = f'pt-{offset + size}'
        return data

    def message(self, actor, message_id):
        chat_part, _, number = message_id[3:].rpartition('_')
        chat, member = self.member(actor, 'oc_' + chat_part)
        if not member:
            raise _Reject(400, 230002)
        return {'items': [self.row(chat, int(number))]}

    def history(self, actor, query):
        chat, member = self.member(actor, query['container_id'])
        if not member:
            raise _Reject(400, 230002)
        start, end = int(query['start_time']) * 1000, int(query['end_time']) * 1000
        numbers = [number for number in range(MESSAGES_PER_CHAT) if start <= self.created(chat, number) < end]
        size, offset = int(query['page_size']), int(query.get('page_token', 'hp-0')[3:])
        data = {'items': [self.row(chat, number) for number in numbers[offset:offset + size]],
                'has_more': offset + size < len(numbers)}
        data['page_token'] = f'hp-{offset + size}' if data['has_more'] else ''
        return data

    def chat_list(self, actor, query):
        tag, types = TAGS[actor], set(query.get('types', 'group').split(','))
        rows = [chat for chat in self.chats.values() if chat.chat_id.startswith(f'oc_{tag}_')
                and ('p2p' if chat.mode == 'p2p' else 'group') in types]
        size, offset = int(query['page_size']), int(query.get('page_token', 'cp-0')[3:])
        items = []
        for chat in rows[offset:offset + size]:
            item = {'chat_id': chat.chat_id, 'name': chat.name, 'description': '', 'chat_mode': chat.mode}
            if chat.mode == 'p2p':
                partner = next((member for member, name in chat.members if name != '本人'), '')
                item.update({'p2p_target_id': partner or chat.bot, 'p2p_target_type': 'user' if partner else 'bot'})
                if self.omit_p2p_mode:
                    del item['chat_mode']
            items.append(item)
        data = {'items': items, 'has_more': offset + size < len(rows)}
        data['page_token'] = f'cp-{offset + size}' if data['has_more'] else ''
        return data

    def members(self, actor, chat_id, query):
        chat, member = self.member(actor, chat_id)
        if not member:
            raise _Reject(400, 232011)
        size, offset = min(int(query.get('page_size', '20')), 100), int(query.get('page_token', 'mp-0')[3:])
        data = {'items': [{'member_id_type': 'open_id', 'member_id': member_id, 'name': name, 'tenant_key': 'synthetic-tenant'}
                          for member_id, name in chat.members[offset:offset + size]],
                'has_more': offset + size < len(chat.members), 'member_total': len(chat.members)}
        if data['has_more']:
            data['page_token'] = f'mp-{offset + size}'
        return data


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._serve('GET')

    def do_POST(self):
        self._serve('POST')

    def _serve(self, method):
        parsed = urlsplit(self.path)
        query = {key: values[-1] for key, values in parse_qs(parsed.query, keep_blank_values=True).items()}
        length = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        token = (self.headers.get('Authorization') or '').removeprefix('Bearer ')
        status, payload = self.server.world.respond(method, parsed.path, query, body, token)
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


# 私有 CLI 宿主的替身：先用 token 核对本人 open_id，再按原方法、路径和正文发业务请求。
_CLI = '''import http.client,json,sys
p=json.load(sys.stdin)
def call(method,path,body=None):
 connection=http.client.HTTPConnection('127.0.0.1',%d,timeout=30)
 data=None if body is None else json.dumps(body).encode()
 connection.request(method,path,body=data,headers={'Authorization':'Bearer '+p['token'],'Content-Type':'application/json'})
 response=connection.getresponse()
 return response.status,json.loads(response.read() or b'{}')
status,identity=call('GET','/authen/v1/user_info')
if p['identity']!='user' or status!=200 or identity['data']['open_id']!=p['actor_id']:
 print(json.dumps({'schema':p['schema'],'http_status':0,'request_sent':False,'error_code':'identity_unverified'}))
else:
 status,response=call(p['method'],p['path'],p['body'])
 print(json.dumps({'schema':p['schema'],'http_status':status,'request_sent':True,'response':response}))
'''


@pytest.fixture
def feishu(tmp_path, monkeypatch):
    world = _World()
    world.config = CapabilityConfig(feishu_oauth_redirect_uri='https://callback.example.invalid/feishu/oauth/callback',
                                    feishu_oauth_scopes=list(SCOPES))
    for module in (oauth, feishu_user_history):
        monkeypatch.setattr(module, 'deployment_capability_config', lambda home: world.config)
    monkeypatch.setattr(feishu_user_history, 'capability_config_for_agent', lambda agent: world.config)
    from agent_py_agent.agent.adapter import feishu_provider_facts

    def bot_credential(agent):
        raise AssertionError('本人身份读取不得使用机器人凭据')
    monkeypatch.setattr(feishu_provider_facts, '_provider', bot_credential)
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    server.world = world
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    binary = tmp_path / 'private-cli.py'
    binary.write_text(_CLI % server.server_port, encoding='utf-8')
    binary.chmod(0o700)
    monkeypatch.setattr(feishu_cli, 'cli_binary', lambda: binary)
    native = feishu_cli.subprocess.Popen

    def popen(args, *pos, **kwargs):
        if args == [str(binary)]:
            world.spawns += 1
            args = [sys.executable, '-I', str(binary)]
        return native(args, *pos, **kwargs)
    monkeypatch.setattr(feishu_cli.subprocess, 'Popen', popen)
    world.tmp_path, world.monkeypatch = tmp_path, monkeypatch
    try:
        yield world
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


# 函数用途: 走原 request_oauth → 签名回调 → complete_oauth，把本人 token 加密存进该 owner 自己的 home。
def _authorize(world, agent, cards, actor):
    access = f'Synthetic-Access-{actor}-{uuid.uuid4().hex[:8]}'
    oauth.request_oauth(agent)
    state = parse_qs(urlsplit(cards[-1]['elements'][1]['actions'][0]['url']).query)['state'][0]
    payload = oauth_callback_payload(agent, state)

    def api(method, path, body=None, token=''):
        if path.endswith('/user_info'):
            return {'code': 0, 'data': {'open_id': actor}}
        return {'code': 0, 'access_token': access, 'expires_in': 3600, 'refresh_token': 'Synthetic-Refresh-' + actor,
                'refresh_token_expires_in': 86400, 'scope': ' '.join(SCOPES)}
    world.monkeypatch.setattr(oauth, '_oauth_api', api)
    assert oauth.complete_oauth(agent, payload, state, 'Synthetic-Code')['ok']
    world.tokens[access] = actor
    return access


# 函数用途: 建一个真实 owner：local/main（TUI 任务或管理员飞书私聊）、飞书普通用户或群；需要时完成本人授权。
def _owner(world, kind, *, admins=('ou_admin',), authorize=True):
    tmp_path = world.tmp_path
    if kind == 'group':
        identity = {'my_agent_owner_provider': 'feishu', 'my_agent_owner_kind': 'group', 'my_agent_owner_id': 'oc_group_owner'}
    elif kind in {'user_a', 'user_b'}:
        identity = {'my_agent_owner_provider': 'feishu', 'my_agent_owner_kind': 'user', 'my_agent_owner_id': ACTORS[kind]}
    else:
        identity = {'my_agent_owner_provider': 'local', 'my_agent_owner_kind': 'main', 'my_agent_owner_id': 'main'}
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_plugins=False, my_agent_home=str(tmp_path / 'home'),
                                    **identity), tmp_path / f'workspace-{kind}')
    agent.config.feishu_app_id = 'synthetic-app'
    agent.config.feishu_app_secret = 'Synthetic-App-Secret'
    agent.config.feishu_session_lock_enabled = False
    cards = []

    def send(target, card, **kwargs):
        cards.append(card)
        return {'message_id': 'om_card_' + uuid.uuid4().hex, 'chat_id': 'oc_private_card'}
    agent.channel_registry.register_adapter('feishu', SimpleNamespace(send_control_card=send),
                                            capabilities=ChannelCapabilities(control_cards=True, proactive=True))
    actor = ACTORS.get(kind, '')
    if kind == 'tui_main':
        for admin in admins:
            bind_admin_channel_identity(agent.home_paths.root, 'feishu', admin)
        store = agent.conversation_store
        thread = store.threads.get_or_create({'canonical_user_id': 'local-agent', 'channel': 'chat',
            'owner_id': agent.home_paths.owner_id, 'channel_conversation_id': 'session-main', 'channel_user_id': 'local-agent'})
        task_id = 'root-search-' + uuid.uuid4().hex[:8]
        store.tasks.bind({'thread_id': thread.thread_id, 'task_id': task_id, 'goal': '按事项找人', 'status': 'active'})
        store.tasks.select_workspace_task({'thread_id': thread.thread_id, 'task_id': task_id})
        store.claims.acquire({'thread_id': thread.thread_id, 'task_id': task_id, 'reason': 'thread_goal_continue'})
        agent._current_run_params = SimpleNamespace(run_id=task_id, task_id=task_id, task_attributes={})
    elif kind == 'p2p_main':
        for admin in admins:
            bind_admin_channel_identity(agent.home_paths.root, 'feishu', admin)
        _active(agent, actor_id=actor)
    else:
        _active(agent, actor_id=actor or None)
    owner = SimpleNamespace(kind=kind, agent=agent, actor=actor, cards=cards, tool=ChannelMessagesTool(agent), token='')
    if authorize and kind != 'group':
        world.add_actor(actor)
        owner.token = _authorize(world, agent, cards, actor)
    return owner


@pytest.fixture(params=['tui_main', 'p2p_main', 'user_a'])
def personal(request, feishu):
    """同一用例分别以 local/main（TUI 任务、管理员飞书私聊）和飞书普通用户身份跑。"""
    return _owner(feishu, request.param)


def _search(owner, **params):
    return owner.tool.execute({'action': 'search', 'selector': 'user', **params})


def _ok(result):
    assert result.ok, (result.error_code, result.output[:2000])
    return json.loads(result.output)


def _failed(result, code):
    assert not result.ok and result.error_code == code, (result.error_code, result.output[:2000])
    data = json.loads(result.output)
    assert data['error_code'] == code and data['message'] and data['next_action']
    return data


def _tag(owner):
    return TAGS[owner.actor]


def test_search_hits_are_answer_ready_with_sender_chat_time_and_link(feishu, personal):
    data = _ok(_search(personal, query=RARE))
    tag = _tag(personal)
    assert data['schema_version'] == 'channel_message_search.v1' and data['coverage']['status'] == 'complete'
    by_chat = {item['chat']['chat_id']: item for item in data['items']}
    assert set(by_chat) == {f'oc_{tag}_p001', f'oc_{tag}_g02', f'oc_{tag}_p003'}
    person, group, bot = by_chat[f'oc_{tag}_p001'], by_chat[f'oc_{tag}_g02'], by_chat[f'oc_{tag}_p003']
    assert person['text'] == f'{RARE}：第13条，金额待定' and person['sender']['name'] == '联系人001'
    assert person['chat'] == {'chat_id': f'oc_{tag}_p001', 'chat_type': 'p2p', 'chat_name': '联系人001',
                              'link': f'https://applink.feishu.cn/client/chat/open?openChatId=oc_{tag}_p001',
                              'partner': {'id': f'ou_{tag}_p001', 'name': '联系人001'}}
    assert group['chat']['chat_type'] == 'group' and group['chat']['chat_name'] == '项目群02'
    assert group['sender'] == {'id': f'ou_{tag}_g02_113', 'id_type': 'open_id', 'sender_type': 'user', 'name': '同事02-113'}
    assert bot['sender'] == {'id': f'cli_{tag}_bot003', 'id_type': 'app_id', 'sender_type': 'app', 'name': ''}
    for item in data['items']:
        chat = feishu.chats[item['chat']['chat_id']]
        assert item['create_time'] == (BASE_SECONDS + 13 * 600 + chat.ordinal) * 1000
        assert item['create_time_local'].startswith('2025-12-0')
    assert data['coverage']['sender_names']['status'] == 'complete'
    assert data['coverage']['chat_info'] == {'status': 'complete', 'unresolved_count': 0, 'reasons': []}
    searches = feishu.business('/search/v2/message')
    assert len(searches) == 1 and searches[0].body == {'query': RARE}
    assert searches[0].query == {'page_size': '20', 'user_id_type': 'open_id'}
    assert {row.actor for row in feishu.requests} == {personal.actor}
    assert all(row.token == personal.token for row in feishu.requests)
    assert personal.token not in json.dumps(data, ensure_ascii=False)


def test_filters_map_to_provider_fields_and_are_rechecked_client_side(feishu, personal):
    tag = _tag(personal)
    chats = [f'oc_{tag}_g02', f'oc_{tag}_p001', f'oc_{tag}_p003']
    for honor in (True, False):
        feishu.honor_filters = honor
        feishu.requests.clear()
        data = _ok(_search(personal, query=RARE, chat_type='p2p', sender_type='user', chat_ids=chats,
                           start_time=str(BASE_SECONDS), end_time=BASE_SECONDS + 86400))
        body = feishu.business('/search/v2/message')[0].body
        assert body == {'query': RARE, 'chat_type': 'p2p_chat', 'from_type': 'user', 'chat_ids': sorted(chats),
                        'start_time': str(BASE_SECONDS), 'end_time': str(BASE_SECONDS + 86400)}
        assert [item['chat']['chat_id'] for item in data['items']] == [f'oc_{tag}_p001'], honor
        assert data['filters'] == {'chat_type': 'p2p', 'chat_ids': sorted(chats), 'sender_type': 'user',
                                   'start_time': BASE_SECONDS, 'end_time': BASE_SECONDS + 86400}
        assert data['coverage']['provider_filters'] == ['chat_ids', 'chat_type', 'end_time', 'from_type', 'start_time']
        # 平台没按条件过滤时，本地按读回的正文和会话信息复核：机器人消息与群消息都被剔除并计数。
        assert data['coverage']['filtered_out'] == ({} if honor else {'sender_type': 1, 'chat_type': 1})
        assert data['hits_examined'] == (1 if honor else 3)


def test_bot_senders_excluded_with_sender_type_user(feishu, personal):
    tag = _tag(personal)
    for honor in (True, False):
        feishu.honor_filters = honor
        data = _ok(_search(personal, query=RARE, sender_type='user'))
        assert sorted(item['chat']['chat_id'] for item in data['items']) == [f'oc_{tag}_g02', f'oc_{tag}_p001']
        assert all(item['sender']['sender_type'] == 'user' and item['sender']['name'] for item in data['items'])
        assert data['coverage']['filtered_out'] == ({} if honor else {'sender_type': 1})


def test_per_hit_failure_keeps_other_hits_and_reports_partial(feishu, personal):
    tag = _tag(personal)
    failing = f'om_{tag}_g02_013'
    for code, status, expected in ((230002, 400, 'FEISHU_BOT_GROUP_MEMBERSHIP_REQUIRED'),
                                   (230013, 400, 'FEISHU_TARGET_OUT_OF_APP_RANGE'),
                                   (230027, 400, 'FEISHU_PROVIDER_SCOPE_REQUIRED'),
                                   (231203, 400, 'FEISHU_CHAT_TYPE_UNSUPPORTED'),
                                   (0, 403, 'CHANNEL_MESSAGES_PERMISSION_DENIED')):
        feishu.faults.clear()
        feishu.fail('GET', f'/im/v1/messages/{failing}', status=status, code=code)
        data = _ok(_search(personal, query=RARE))
        assert sorted(item['message_id'] for item in data['items']) == [f'om_{tag}_p001_013', f'om_{tag}_p003_013'], code
        assert data['coverage']['status'] == 'partial' and 'hit_read_failed' in data['coverage']['reasons']
        failed = data['coverage']['failed_hits']
        assert len(failed) == 1 and failed[0]['message_id'] == failing and failed[0]['error_code'] == expected, failed
        assert failed[0].get('provider_code', 0) == code and failed[0]['http_status'] == status
        assert data['hits_examined'] == 3 and not data['has_more']


def test_identity_or_scope_failure_on_a_hit_fails_whole_search(feishu, personal):
    tag = _tag(personal)
    for code, expected in ((231204, 'FEISHU_APP_USER_IDENTITY_UNSUPPORTED'), (99991679, 'FEISHU_PROVIDER_SCOPE_REQUIRED'),
                           (99991672, 'FEISHU_PROVIDER_SCOPE_REQUIRED')):
        feishu.faults.clear()
        feishu.fail('GET', f'/im/v1/messages/om_{tag}_p001_013', code=code)
        data = _failed(_search(personal, query=RARE), expected)
        # 先读到的群命中不发布：整体失败的回执里没有任何消息正文。
        assert RARE not in json.dumps(data, ensure_ascii=False)
        assert data['error_details']['provider_code'] == code
        if expected == 'FEISHU_PROVIDER_SCOPE_REQUIRED':
            assert 'search:message' in data['permission_guidance']['required_scopes']


def test_search_page_rejections_replay_to_specific_codes(feishu, personal):
    for code, status, expected in ((99991679, 400, 'FEISHU_PROVIDER_SCOPE_REQUIRED'),
                                   (99991672, 400, 'FEISHU_PROVIDER_SCOPE_REQUIRED'),
                                   (0, 403, 'CHANNEL_MESSAGES_PERMISSION_DENIED'),
                                   (99991400, 429, 'CHANNEL_MESSAGES_RATE_LIMITED'),
                                   (231204, 400, 'FEISHU_APP_USER_IDENTITY_UNSUPPORTED'),
                                   (1278001, 400, 'TOOL_INVALID_ARGUMENTS')):
        feishu.faults.clear()
        feishu.requests.clear()
        feishu.fail('POST', '/search/v2/message', status=status, code=code)
        data = _failed(_search(personal, query=RARE), expected)
        assert len(feishu.requests) == 1 and data['error_details']['http_status'] == status, code
        if expected == 'FEISHU_PROVIDER_SCOPE_REQUIRED':
            assert data['permission_guidance']['required_scopes'][0] == 'search:message'
            assert 'im:chat.members:read' in data['permission_guidance']['required_scopes']
        if expected == 'TOOL_INVALID_ARGUMENTS':
            # 平台只说参数不合法、不说字段：回执写明请求已发出、平台码和期望形状，不猜字段。
            assert 'invalid_field' not in data['error_details'] and 'query' in data['error_details']['expected']
            assert '1278001' in data['message'] and '期望' in data['message']


def test_rate_limit_mid_hits_returns_partial_and_resumes_without_duplicates(feishu, personal):
    chat_ids = [f'oc_{_tag(personal)}_g05']
    first = _ok(_search(personal, query=COMMON, chat_ids=chat_ids))
    order = [item['message_id'] for item in first['items']]
    assert len(order) == 20 and first['has_more']
    feishu.fail('GET', f'/im/v1/messages/{order[5]}', status=429, code=99991400, times=1)
    partial = _ok(_search(personal, query=COMMON, chat_ids=chat_ids))
    assert [item['message_id'] for item in partial['items']] == order[:5]
    assert partial['coverage']['reasons'][0] == 'rate_limited' and partial['has_more'] and partial['next_cursor']
    resumed = _ok(_search(personal, query=COMMON, chat_ids=chat_ids, cursor=partial['next_cursor']))
    ids = [item['message_id'] for item in resumed['items']]
    assert ids[:15] == order[5:] and not set(ids) & set(order[:5]) and len(ids) == 20


def test_cursor_pages_forward_and_stays_bound_to_owner_query_and_user(feishu):
    owner_a, owner_b = _owner(feishu, 'user_a'), _owner(feishu, 'user_b')
    chat_ids = ['oc_ua_g05']
    first = _ok(_search(owner_a, query=COMMON, chat_ids=chat_ids))
    assert first['matched_count'] == 20 and first['has_more'] and first['search_pages_read'] == 1
    second = _ok(_search(owner_a, query=COMMON, chat_ids=chat_ids, cursor=first['next_cursor']))
    assert not {item['message_id'] for item in first['items']} & {item['message_id'] for item in second['items']}
    assert feishu.business('/search/v2/message')[-1].query['page_token'] == 'pt-20'
    before = len(feishu.requests)
    for owner, params in ((owner_b, {'chat_ids': chat_ids}), (owner_a, {'chat_ids': ['oc_ua_g04']}),
                          (owner_a, {'chat_ids': chat_ids, 'sender_type': 'user'})):
        rejected = _failed(_search(owner, query=COMMON, cursor=first['next_cursor'], **params), 'TOOL_INVALID_ARGUMENTS')
        assert rejected['error_details']['invalid_field'] == 'cursor'
    assert len(feishu.requests) == before
    own = _ok(_search(owner_b, query=COMMON, chat_ids=['oc_ub_g05']))
    assert own['matched_count'] == 20 and all(item['chat']['chat_id'] == 'oc_ub_g05' for item in own['items'])
    assert {row.actor for row in feishu.requests[before:]} == {'ou_user_b'}


def test_group_owner_rejected_before_any_http_or_cli(feishu):
    group = _owner(feishu, 'group')
    for params in ({'action': 'search', 'query': RARE}, {'action': 'list_chats'},
                   {'action': 'list', 'chat_id': 'oc_any', 'start_time': 100, 'end_time': 200}):
        _failed(group.tool.execute({'selector': 'user', **params}), 'CHANNEL_MESSAGES_SCOPE_UNVERIFIED')
    assert feishu.requests == [] and feishu.identity_checks == 0 and feishu.spawns == 0


@pytest.mark.parametrize('admins', [(), ('ou_admin', 'ou_admin_two')])
def test_local_main_without_exactly_one_admin_has_no_personal_identity(feishu, admins):
    owner = _owner(feishu, 'tui_main', admins=admins, authorize=False)
    data = _failed(_search(owner, query=RARE), 'PERSONAL_IDENTITY_UNAVAILABLE')
    assert data['error_details']['identity_reason'] == 'CHANNEL_ACTOR_IDENTITY_REQUIRED'
    assert '恰好绑定一个飞书管理员' in data['next_action']
    assert feishu.requests == [] and feishu.spawns == 0


def test_revoked_admin_binding_on_p2p_main_fails_closed(feishu):
    from agent_py_agent.agent.user_space.admin_channel_identity import remove_admin_channel_identity
    owner = _owner(feishu, 'p2p_main')
    remove_admin_channel_identity(owner.agent.home_paths.root, 'feishu', 'ou_admin')
    _failed(_search(owner, query=RARE), 'PERSONAL_IDENTITY_UNAVAILABLE')
    assert feishu.requests == [] and feishu.spawns == 0


def test_revocation_during_search_discards_buffered_hits(feishu, personal):
    def revoke(record):
        if record.path.startswith('/im/v1/messages/') and len(feishu.business('/im/v1/messages/')) == 2:
            path = oauth.oauth_path(personal.agent, personal.actor)
            row = read_json_object_report(path, context='test.oauth').payload
            write_json_file_atomic(path, {**row, 'status': 'revoked'})
    feishu.after_request = revoke
    data = _failed(_search(personal, query=RARE), 'FEISHU_USER_AUTH_REQUIRED')
    assert RARE not in json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize('kind,contact_error', [('user_a', 99991679), ('tui_main', 99991672), ('p2p_main', 99991679)])
def test_name_fallback_chain_members_then_contacts_then_single_scope_note(feishu, kind, contact_error):
    """名字链：成员表（最多两页 200 人）→ 本人通讯录（最多 10 次）→ 缺权限时只留一条说明。"""
    owner = _owner(feishu, kind)
    big = f'oc_{_tag(owner)}_g04'
    assert len(feishu.chats[big].members) == 520
    data = _ok(_search(owner, query=COMMON, chat_ids=[big], sender_type='user', limit=40))
    assert data['matched_count'] == 29 and not data['has_more']
    names = data['coverage']['sender_names']
    # 29 个发言人里 13 个在成员表第 200 位之后：通讯录补上 10 个，剩 3 个如实标未解析。
    assert names == {'status': 'partial', 'unresolved_count': 3,
                     'reasons': ['chat_members_page_limit', 'contact_lookup_limit'], 'notes': []}
    assert len([item for item in data['items'] if item['sender']['name']]) == 26
    assert len(feishu.business('/contact/v3/users/')) == SearchLimits.MAX_CONTACT_LOOKUPS
    assert len(feishu.business(f'/im/v1/chats/{big}/members')) == SearchLimits.MAX_MEMBER_PAGES
    feishu.requests.clear()
    feishu.contact_error = contact_error
    blocked = _ok(_search(owner, query=COMMON, chat_ids=[big], sender_type='user', limit=40))
    names = blocked['coverage']['sender_names']
    assert names['status'] == 'partial' and names['unresolved_count'] == 13
    assert names['reasons'] == ['chat_members_page_limit'] and len(names['notes']) == 1
    assert 'contact:contact.base:readonly' in names['notes'][0] and 'contact:user.base:readonly' in names['notes'][0]
    assert '管理员' in names['notes'][0] and '重新授权' in names['notes'][0]
    assert len(feishu.business('/contact/v3/users/')) == 1
    # 名字缺失不影响消息本身：同样的命中、同样的正文。
    assert [item['message_id'] for item in blocked['items']] == [item['message_id'] for item in data['items']]
    assert [item['text'] for item in blocked['items']] == [item['text'] for item in data['items']]


def test_member_list_failure_falls_back_to_contacts(feishu, personal):
    tag = _tag(personal)
    feishu.fail('GET', f'/im/v1/chats/oc_{tag}_g02/members', status=403)
    data = _ok(_search(personal, query=RARE))
    group = next(item for item in data['items'] if item['chat']['chat_id'] == f'oc_{tag}_g02')
    assert group['sender']['name'] == '同事02-113'
    assert [row.path for row in feishu.business('/contact/v3/users/')] == [f'/contact/v3/users/ou_{tag}_g02_113']


def test_deleted_and_malformed_hits_are_counted_not_silently_dropped(feishu, personal):
    tag = _tag(personal)
    feishu.deleted.add(f'om_{tag}_p001_013')
    original = feishu.row

    def row(chat, number):
        value = original(chat, number)
        if chat.chat_id == f'oc_{tag}_p003' and number == 13:
            value['create_time'] = 'not-a-time'
        return value
    feishu.row = row
    data = _ok(_search(personal, query=RARE))
    assert [item['chat']['chat_id'] for item in data['items']] == [f'oc_{tag}_g02']
    assert data['coverage']['filtered_out'] == {'deleted': 1}
    assert data['coverage']['failed_hits'] == [{'message_id': f'om_{tag}_p003_013', 'error_code': 'FEISHU_PROVIDER_RESPONSE_INVALID'}]
    assert data['coverage']['status'] == 'partial'


_SEARCH_ARGUMENT_ERRORS = (
    ({}, 'query'), ({'query': ''}, 'query'), ({'query': '  '}, 'query'), ({'query': '周报\n'}, 'query'),
    ({'query': 'x' * 257}, 'query'), ({'query': RARE, 'chat_type': 'private'}, 'chat_type'),
    ({'query': RARE, 'sender_type': 'robot'}, 'sender_type'), ({'query': RARE, 'start_time': '2026-01-01'}, 'start_time'),
    ({'query': RARE, 'start_time': 200, 'end_time': 100}, 'end_time'), ({'query': RARE, 'limit': 41}, 'limit'),
    ({'query': RARE, 'limit': True}, 'limit'), ({'query': RARE, 'chat_ids': 'oc_one'}, 'chat_ids'),
    ({'query': RARE, 'chat_ids': ['oc_x'] * 33}, 'chat_ids'), ({'query': RARE, 'chat_id': 'oc_one'}, 'chat_id'),
    ({'query': RARE, 'cursor': 'not-a-cursor'}, 'cursor'),
)
_OTHER_ARGUMENT_ERRORS = (
    ({'action': 'search', 'query': RARE}, 'selector'), ({'action': 'list_chats'}, 'selector'),
    ({'action': 'send'}, 'action'), ({'action': 'list', 'selector': 'user', 'start_time': 100, 'end_time': 200}, 'chat_id'),
    ({'action': 'list', 'selector': 'user', 'chat_id': 'oc_one', 'end_time': 200}, 'start_time'),
    ({'action': 'list', 'selector': 'user', 'chat_id': 'oc_one', 'start_time': 100, 'end_time': 100 + 8 * 86400}, 'end_time'),
    ({'action': 'list_chats', 'selector': 'user', 'chat_types': ['private']}, 'chat_types'),
)


def test_argument_errors_name_field_and_expected_shape_without_http(feishu, personal):
    for params, field in _SEARCH_ARGUMENT_ERRORS:
        data = _failed(_search(personal, **params), 'TOOL_INVALID_ARGUMENTS')
        assert data['error_details']['invalid_field'] == field and data['error_details']['expected'], params
        assert field in data['message'] and '未发起请求' in data['message']
        gate = personal.tool.validate_invocation({'action': 'search', 'selector': 'user', **params}, SimpleNamespace())
        if field != 'cursor':
            assert gate is not None and gate.result_envelope['error_details']['invalid_field'] == field
    for params, field in _OTHER_ARGUMENT_ERRORS:
        result = personal.tool.execute(params)
        assert not result.ok and result.error_code == 'TOOL_INVALID_ARGUMENTS', params
        assert result.result_envelope['error_details']['invalid_field'] == field and result.next_action
    assert feishu.requests == [] and feishu.spawns == 0


def test_list_error_replays_map_to_specific_codes_with_fix(feishu, personal):
    chat_id = f'oc_{_tag(personal)}_g02'
    for code, status, expected in ((230002, 400, 'FEISHU_BOT_GROUP_MEMBERSHIP_REQUIRED'),
                                   (230013, 400, 'FEISHU_TARGET_OUT_OF_APP_RANGE'),
                                   (230027, 400, 'FEISHU_PROVIDER_SCOPE_REQUIRED'),
                                   (231203, 400, 'FEISHU_CHAT_TYPE_UNSUPPORTED'),
                                   (231204, 400, 'FEISHU_APP_USER_IDENTITY_UNSUPPORTED'),
                                   (99991679, 400, 'FEISHU_PROVIDER_SCOPE_REQUIRED'),
                                   (99991672, 400, 'FEISHU_PROVIDER_SCOPE_REQUIRED'),
                                   (0, 403, 'CHANNEL_MESSAGES_PERMISSION_DENIED'),
                                   (99991400, 429, 'CHANNEL_MESSAGES_RATE_LIMITED')):
        feishu.faults.clear()
        feishu.fail('GET', '/im/v1/messages', status=status, code=code)
        result = personal.tool.execute({'action': 'list', 'selector': 'user', 'chat_id': chat_id,
                                        'start_time': BASE_SECONDS, 'end_time': BASE_SECONDS + 86400})
        data = _failed(result, expected)
        assert data['error_details']['http_status'] == status and data['error_details'].get('provider_code', 0) == code
        assert ERROR_CONTRACTS[expected].recovery_hint and '日常沟通' not in result.output


def test_d3_user_reads_groups_without_our_bot(feishu, personal):
    """D3：本人身份读群不检查本应用机器人，也不碰机器人凭据（夹具里机器人凭据一被读取就失败）。"""
    tag = _tag(personal)
    for chat_id, complete in ((f'oc_{tag}_g02', True), (f'oc_{tag}_g05', True), (f'oc_{tag}_g04', False)):
        result = personal.tool.execute({'action': 'list', 'selector': 'user', 'chat_id': chat_id,
                                        'start_time': BASE_SECONDS, 'end_time': BASE_SECONDS + 86400, 'limit': 200})
        data = _ok(result)
        assert data['matched_count'] == 144 and data['has_more'] is False
        names = data['coverage']['sender_names']
        users = [item for item in data['items'] if item['sender_type'] == 'user']
        if complete:
            assert names['status'] == 'complete' and all(item['sender_name'] for item in users)
        else:
            # 520 人的群：成员表两页之外的人由通讯录补 10 个，其余如实标未解析。
            assert names['status'] == 'partial' and 'contact_lookup_limit' in names['reasons']
            assert all(item['sender_name'] for item in users[:20])
    assert all(row.token == personal.token for row in feishu.requests)
    assert not [row for row in feishu.requests if row.token == BOT_TOKEN]


def test_user_not_in_chat_is_reported_with_list_chats_fix(feishu, personal):
    other = 'ou_user_b' if personal.actor != 'ou_user_b' else 'ou_user_a'
    feishu.add_actor(other)
    data = _failed(personal.tool.execute({'action': 'list', 'selector': 'user', 'chat_id': f'oc_{TAGS[other]}_g02',
                                          'start_time': BASE_SECONDS, 'end_time': BASE_SECONDS + 86400}),
                   'FEISHU_USER_NOT_IN_CHAT')
    assert 'list_chats' in data['next_action']
    assert not feishu.business('/im/v1/messages')


def test_list_chats_requires_chat_mode_for_p2p_rows(feishu, personal):
    for omit in (False, True):
        feishu.omit_p2p_mode = omit
        data = _ok(personal.tool.execute({'action': 'list_chats', 'selector': 'user', 'limit': 200}))
        assert len(data['items']) == P2P_CHATS + GROUP_CHATS and data['pages_read'] == 3
        if omit:
            assert data['coverage']['status'] == 'partial' and data['coverage']['reasons'] == ['p2p_listing_unverified']
        else:
            assert data['coverage']['status'] == 'complete' and all(item['chat_mode'] for item in data['items'])


def test_cli_backend_disabled_is_named_and_sends_nothing(feishu, personal):
    feishu.config.feishu_cli_backend_enabled = False
    for params in ({'action': 'search', 'query': RARE}, {'action': 'list_chats'},
                   {'action': 'list', 'chat_id': 'oc_any', 'start_time': 100, 'end_time': 200}):
        data = _failed(personal.tool.execute({'selector': 'user', **params}), 'FEISHU_CLI_BACKEND_DISABLED')
        assert 'feishu_cli_backend_enabled' in data['message'] and 'feishu_cli_backend_enabled' in data['next_action']
    assert feishu.requests == [] and feishu.spawns == 0


def test_status_lists_search_and_member_scopes(feishu, personal):
    data = _ok(personal.tool.execute({'action': 'status', 'selector': 'user'}))
    search = data['message_search']
    assert search['required_scopes'][0] == 'search:message' and 'im:chat.members:read' in search['required_scopes']
    assert 'im:chat.members:read' in data['required_scopes']
    assert search['name_fallback_scopes'] == ['contact:contact.base:readonly', 'contact:user.base:readonly']
    assert feishu.requests == []


def test_new_error_codes_are_registered_contracts():
    for code in ('FEISHU_USER_NOT_IN_CHAT', 'FEISHU_CLI_BACKEND_DISABLED', 'FEISHU_TARGET_OUT_OF_APP_RANGE',
                 'FEISHU_APP_USER_IDENTITY_UNSUPPORTED', 'FEISHU_CHAT_TYPE_UNSUPPORTED',
                 'CHANNEL_MESSAGES_PERMISSION_DENIED', 'CHANNEL_MESSAGES_RATE_LIMITED'):
        assert ERROR_CONTRACTS[code].recovery_hint and ERROR_CONTRACTS[code].category
    assert ERROR_CONTRACTS['CHANNEL_MESSAGES_RATE_LIMITED'].retryable


def test_time_budget_stops_hit_reads_and_returns_resume_cursor(feishu, personal, monkeypatch):
    monkeypatch.setattr(SearchLimits, 'BUDGET_SECONDS', 4.0)
    monkeypatch.setattr(SearchLimits, 'ENRICH_RESERVE_SECONDS', 1.5)
    feishu.latency = 0.1
    started = time.monotonic()
    data = _ok(_search(personal, query=COMMON, chat_ids=[f'oc_{_tag(personal)}_g05'], limit=40))
    elapsed = time.monotonic() - started
    assert data['coverage']['reasons'][0] == 'time_budget' and data['has_more'] and data['next_cursor']
    assert 0 < data['matched_count'] < 40
    assert elapsed < SearchLimits.BUDGET_SECONDS + 3
    feishu.latency = 0.0
    resumed = _ok(_search(personal, query=COMMON, chat_ids=[f'oc_{_tag(personal)}_g05'], limit=40,
                          cursor=data['next_cursor']))
    assert not {item['message_id'] for item in data['items']} & {item['message_id'] for item in resumed['items']}


@pytest.mark.parametrize('kind,calls', [('user_a', 3), ('tui_main', 3), ('p2p_main', 1)])
def test_scale_common_keyword_search_stays_bounded(feishu, kind, calls):
    """5 倍真实规模：常用词约 3360 条命中、170 页；每次调用请求数、耗时和结果大小都有上界，续读不重复。"""
    owner = _owner(feishu, kind)
    assert len(feishu.hits(owner.actor, COMMON)) == (P2P_CHATS + GROUP_CHATS) * 32
    seen, cursor = set(), ''
    for _ in range(calls):
        feishu.requests.clear()
        started = time.monotonic()
        result = _search(owner, query=COMMON, limit=SearchLimits.MAX_RESULTS, cursor=cursor)
        elapsed = time.monotonic() - started
        data = _ok(result)
        assert data['matched_count'] == SearchLimits.MAX_RESULTS and data['search_pages_read'] == SearchLimits.MAX_PAGES
        assert data['has_more'] and data['next_cursor'] and 'text_truncated' in data['coverage']['reasons']
        assert 'chat_enrich_limit' in data['coverage']['chat_info']['reasons']
        ids = [item['message_id'] for item in data['items']]
        assert len(set(ids)) == len(ids) and not seen & set(ids)
        seen.update(ids)
        assert len(feishu.business('/search/v2/message')) == SearchLimits.MAX_PAGES
        assert len(feishu.business('/im/v1/messages/')) == SearchLimits.MAX_RESULTS
        chats = feishu.business('/im/v1/chats/')
        assert len([row for row in chats if not row.path.endswith('/members')]) <= SearchLimits.MAX_ENRICH_CHATS
        assert len(feishu.business('/contact/v3/users/')) <= SearchLimits.MAX_CONTACT_LOOKUPS
        assert len(feishu.requests) <= (SearchLimits.MAX_PAGES + SearchLimits.MAX_RESULTS + SearchLimits.MAX_CONTACT_LOOKUPS
                                        + SearchLimits.MAX_ENRICH_CHATS * (1 + SearchLimits.MAX_MEMBER_PAGES))
        assert elapsed < SearchLimits.BUDGET_SECONDS
        assert len(result.output.encode()) < SearchLimits.MAX_RESULTS * 8 * 1024
        assert max(len(item['text']) for item in data['items']) == 2000
        # 补信息的是命中顺序里的前 MAX_ENRICH_CHATS 个会话；其中与机器人的单聊没有群名、也没有真人对方，无名可补。
        enriched = list(dict.fromkeys(item['chat']['chat_id'] for item in data['items']))[:SearchLimits.MAX_ENRICH_CHATS]
        nameable = {chat_id for chat_id in enriched if feishu.chats[chat_id].name or not feishu.chats[chat_id].bot}
        assert len(enriched) == SearchLimits.MAX_ENRICH_CHATS and nameable
        assert {item['chat']['chat_id'] for item in data['items'] if item['chat']['chat_name']} >= nameable
        cursor = data['next_cursor']
    assert len(seen) == calls * SearchLimits.MAX_RESULTS


@pytest.mark.parametrize('kind', ['user_a', 'tui_main'])
def test_scale_large_group_history_names_stay_bounded(feishu, kind):
    owner = _owner(feishu, kind)
    chat_id = f'oc_{_tag(owner)}_g04'
    started = time.monotonic()
    data = _ok(owner.tool.execute({'action': 'list', 'selector': 'user', 'chat_id': chat_id,
                                   'start_time': BASE_SECONDS, 'end_time': BASE_SECONDS + 7 * 86400, 'limit': 200}))
    elapsed = time.monotonic() - started
    assert data['matched_count'] == 200 and data['pages_read'] == 4 and data['has_more']
    names = data['coverage']['sender_names']
    assert names['status'] == 'partial' and names['unresolved_count'] > 0
    assert names['reasons'] == ['chat_members_page_limit', 'contact_lookup_limit']
    # 每页历史前都会复核本人仍在群（members/is_in_chat），那不是成员分页，只数成员列表页。
    member_pages = [row for row in feishu.business(f'/im/v1/chats/{chat_id}/members') if row.path.endswith('/members')]
    assert len(member_pages) == SearchLimits.MAX_MEMBER_PAGES
    assert len(feishu.business('/contact/v3/users/')) == SearchLimits.MAX_CONTACT_LOOKUPS
    assert len(feishu.business('/im/v1/messages')) == 4
    assert elapsed < 8.0 + SearchLimits.NAME_BUDGET_SECONDS + 5
