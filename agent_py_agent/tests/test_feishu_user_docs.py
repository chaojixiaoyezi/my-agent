"""本人身份云文档只读：真实 OAuth 密文 → feishu_cloud → 私有 CLI 子进程 → 本地合成飞书接口；零真实租户数据。"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from agent_py_agent.agent.adapter import feishu_cli, feishu_cloud
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts.feishu_oauth_service import oauth_callback_payload
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.capability_config import (
    DEFAULT_FEISHU_OAUTH_SCOPES,
    FEISHU_USER_OPTIONAL_SCOPES,
    FEISHU_USER_SCOPES,
)
from agent_py_agent.agent.tooling import feishu_cloud_reads, feishu_cloud_tool
from agent_py_agent.agent.tooling.feishu_cloud_reads import DocsReadLimits
from agent_py_agent.agent.user_space import feishu_oauth as oauth
from agent_py_agent.agent.user_space.admin_channel_identity import (
    bind_admin_channel_identity,
    remove_admin_channel_identity,
)
from agent_py_agent.agent.user_space.feishu_authorization import authorization_guidance
from agent_py_agent.tests._credential_test_helpers import _active
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call
from agent_py_agent.tests.support.slice_clock import module_clock

APP_SECRET = 'Synthetic-App-Secret-Docs'
ADMIN, USER_A, USER_B = 'ou_admin_synth', 'ou_user_a', 'ou_user_b'
TOKENS = {ADMIN: 'Synthetic-Access-Admin', USER_A: 'Synthetic-Access-A', USER_B: 'Synthetic-Access-B'}
KEYWORD = '星河计划'
OLD_SCOPES = ['offline_access', 'im:chat:read', 'im:chat:readonly', 'im:message:readonly',
              'im:message.p2p_msg:get_as_user', 'im:message.group_msg:get_as_user']
_URL_PATH = {'docx': 'docx', 'doc': 'docs', 'sheet': 'sheets', 'bitable': 'base', 'slides': 'slides'}
META_SCOPE = FEISHU_USER_OPTIONAL_SCOPES['read_own_docs_metadata'][0]
CONSTRUCTED_NOTE = '链接已按类型与编号拼成 https://www.feishu.cn/<类型>/<编号>（登录后跳到企业域名），更新时间留空。'

# 私有 CLI 替身：与随包 CLI 相同的协议——先用本人 token 核对 open_id，再发一次请求；拒绝重复查询键。
_CLI = '''import json,sys,urllib.error,urllib.request
from urllib.parse import parse_qsl,urlsplit
p=json.load(sys.stdin)
base="__BASE__"
keys=[key for key,_ in parse_qsl(urlsplit(p["path"]).query,keep_blank_values=True)]
assert len(keys)==len(set(keys)) and p["path"].startswith("/")
def call(method,path,body=None):
    data=None if body is None else json.dumps(body).encode()
    request=urllib.request.Request(base+path,data=data,method=method,headers={"Authorization":"Bearer "+p["token"],"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(request) as response:
            return response.status,json.load(response)
    except urllib.error.HTTPError as error:
        return error.code,json.loads(error.read() or b"{}")
if p["identity"]=="user":
    _status,identity=call("GET","/authen/v1/user_info")
    if (identity.get("data") or {}).get("open_id")!=p["actor_id"]:
        print(json.dumps({"schema":p["schema"],"http_status":0,"request_sent":False,"error_code":"identity_unverified"}))
        sys.exit(0)
status,response=call(p["method"],p["path"],p["body"])
print(json.dumps({"schema":p["schema"],"http_status":status,"request_sent":True,"response":response}))
'''


def _text(value):
    if isinstance(value, list):
        return ' '.join(_text(item) for item in value)
    if isinstance(value, dict):
        return str(value.get('text') or value.get('name') or '')
    return str(value)


# 合成语料：命中以多维表格和 docx 为主（真实命中是多维表格），所有者多于姓名查询上限。
def _corpus(hits, owners, records=300):
    kinds = ['bitable', 'docx', 'bitable', 'docx', 'sheet', 'bitable', 'doc', 'slides']
    docs, texts, bitables, names = [], {}, {}, {}
    filler = '无关正文段落。' * 1500
    for index in range(hits):
        kind = kinds[index % len(kinds)]
        token = f'{kind}tok{index:03d}'
        owner = f'ou_owner_{index % owners:03d}'
        names[owner] = f'所有者{index % owners}'
        docs.append({'docs_token': token, 'docs_type': kind, 'title': f'{KEYWORD} 事项 {index}', 'owner_id': owner})
        if kind in {'docx', 'doc'}:
            texts[token] = (f'{filler}\n本事项负责人是王五，{KEYWORD}第{index}期预算为 {index} 万元。\n'
                            f'{filler}\n复核：{KEYWORD}由赵六跟进。')
        if kind == 'bitable':
            bitables[token] = [{
                'table_id': f'tbl{index:03d}x{table}', 'name': f'事项表{table}',
                'fields': [{'field_name': '事项', 'type': 1}, {'field_name': '负责人', 'type': 11},
                           {'field_name': '备注', 'type': 1}, {'field_name': '金额', 'type': 2}],
                'records': [{'record_id': f'rec{index:03d}x{table}x{row:04d}', 'fields': {
                    '事项': [{'type': 'text', 'text': f'{KEYWORD} 子项 {row}' if row % 50 == 0 else f'普通事项 {row}'}],
                    '负责人': [{'id': f'ou_person_{row % 7}', 'name': f'负责人{row % 7}'}],
                    '备注': f'备注 {row} ' + '说明' * 400, '金额': row}} for row in range(records)],
            } for table in range(4)]
    return {'docs': docs, 'texts': texts, 'bitables': bitables, 'names': names}


# LLM: 只在本机端口提供官方接口形状；记录每次业务请求的本人身份，错误注入按方法+路径前缀命中。
# 类用途: 合成飞书开放接口（搜索、元数据、通讯录、docx、多维表格、wiki、表格）。
class _Feishu(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _reply(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self):
        server = self.server
        parsed = urlsplit(self.path)
        length = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        bearer = (self.headers.get('Authorization') or '').removeprefix('Bearer ')
        actor = server.tokens.get(bearer)
        if parsed.path == '/authen/v1/user_info':
            return self._reply(200, {'code': 0, 'data': {'open_id': actor}} if actor else {'code': 99991668})
        server.calls.append({'method': self.command, 'path': parsed.path, 'query': parse_qs(parsed.query),
                             'body': body, 'actor': actor})
        for (method, prefix), (status, code) in server.errors.items():
            if self.command == method and parsed.path.startswith(prefix):
                # 供应商正文故意回显 token，证明它不会进入工具结果。
                return self._reply(status, {'code': code, 'msg': 'synthetic ' + bearer})
        if actor is None:
            return self._reply(401, {'code': 99991668})
        data = self._route(parsed.path, parse_qs(parsed.query), body)
        if data is None:
            return self._reply(404, {'code': 1069604})
        self._reply(200, {'code': 0, 'data': data})

    def _route(self, path, query, body):
        corpus = self.server.corpus
        if path == '/suite/docs-api/search/object':
            # 官方 docs_types 的 doc 同时覆盖新旧版文档。
            kinds = set(body.get('docs_types') or ()) | ({'docx'} if 'doc' in (body.get('docs_types') or ()) else set())
            docs = [doc for doc in corpus['docs'] if body['search_key'] in doc['title']
                    and (not kinds or doc['docs_type'] in kinds)]
            page = docs[body['offset']:body['offset'] + body['count']]
            return {'docs_entities': page, 'has_more': body['offset'] + body['count'] < len(docs), 'total': len(docs)}
        if path == '/drive/v1/metas/batch_query':
            assert query == {'user_id_type': ['open_id']} and body['with_url'] is True
            return {'metas': [{'doc_token': row['doc_token'], 'doc_type': row['doc_type'], 'title': '元数据标题',
                               'latest_modify_time': '1765200000',
                               'url': f'https://synthetic.feishu.cn/{_URL_PATH[row["doc_type"]]}/{row["doc_token"]}'}
                              for row in body['request_docs']], 'failed_list': []}
        if path.startswith('/contact/v3/users/'):
            assert query == {'user_id_type': ['open_id']}
            name = corpus['names'].get(unquote(path.rsplit('/', 1)[1]))
            return {'user': {'name': name}} if name else None
        if path.startswith('/docx/v1/documents/') and path.endswith('/raw_content'):
            text = corpus['texts'].get(unquote(path.split('/')[4]))
            return None if text is None else {'content': text}
        if path == '/wiki/v2/spaces/get_node':
            node = self.server.wiki.get(query['token'][0])
            return None if node is None else {'node': {'obj_token': node[0], 'obj_type': node[1], 'node_token': query['token'][0]}}
        if path.startswith('/sheets/v2/spreadsheets/'):
            return {'valueRange': {'range': 'sid!A1:B2', 'values': [['本人可见', 1]]}}
        if not path.startswith('/bitable/v1/apps/'):
            return None
        parts = path.split('/')
        tables = corpus['bitables'].get(unquote(parts[4]))
        if tables is None:
            return None
        start = int(query.get('page_token', ['0'])[0])
        if len(parts) == 6:
            size = int(query['page_size'][0])
            more = start + size < len(tables)
            return {'items': [{'table_id': table['table_id'], 'name': table['name'], 'revision': 3}
                              for table in tables[start:start + size]],
                    'has_more': more, 'page_token': str(start + size) if more else '', 'total': len(tables)}
        table = next((item for item in tables if item['table_id'] == unquote(parts[6])), None)
        if table is None:
            return None
        if parts[7] == 'fields':
            return {'items': table['fields'], 'has_more': False, 'total': len(table['fields'])}
        records = table['records']
        conditions = ((body or {}).get('filter') or {}).get('conditions') or []
        if conditions:
            assert body['filter']['conjunction'] == 'or'
            records = [row for row in records if any(
                condition['operator'] == 'contains' and condition['value'][0] in _text(row['fields'].get(condition['field_name']))
                for condition in conditions)]
        size = int(query['page_size'][0])
        more = start + size < len(records)
        return {'items': records[start:start + size], 'has_more': more,
                'page_token': str(start + size) if more else '', 'total': len(records)}


@pytest.fixture
def feishu(tmp_path, monkeypatch):
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Feishu)
    server.tokens, server.calls, server.errors, server.wiki = {}, [], {}, {}
    server.corpus = _corpus(8, 6)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f'http://127.0.0.1:{server.server_port}'
    binary = tmp_path / 'fake-feishu-cli.py'
    binary.write_text(_CLI.replace('__BASE__', base), encoding='utf-8')
    binary.chmod(0o700)
    monkeypatch.setattr(feishu_cli, 'cli_binary', lambda: binary)
    # 应用身份 HTTP 路径（写入的协作者核验）同样只打本机替身。
    monkeypatch.setattr(feishu_cloud, 'API_BASE', base)
    native = feishu_cli.subprocess.Popen

    def popen(args, *rest, **kwargs):
        return native([sys.executable, str(binary)] if args == [str(binary)] else args, *rest, **kwargs)

    monkeypatch.setattr(feishu_cli.subprocess, 'Popen', popen)
    config = CapabilityConfig(feishu_oauth_redirect_uri='https://callback.example.invalid/feishu/oauth/callback')
    monkeypatch.setattr(oauth, 'deployment_capability_config', lambda home: config)
    # 工具按同一份部署配置判断可选 scope 是否已申请（生产中两处读的是同一个文件）。
    monkeypatch.setattr(feishu_cloud_tool, 'deployment_capability_config', lambda home: config)
    try:
        yield SimpleNamespace(server=server, root=tmp_path, monkeypatch=monkeypatch, config=config)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


def _agent(env, kind, owner_id):
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_plugins=False, my_agent_home=str(env.root / 'home'),
        my_agent_owner_provider='local' if kind == 'main' else 'feishu', my_agent_owner_kind=kind,
        my_agent_owner_id=owner_id, feishu_app_id='synthetic-app', feishu_app_secret=APP_SECRET),
        env.root / f'ws-{kind}-{owner_id}')
    agent.config.feishu_session_lock_enabled = False
    cards = []

    def send(target, card, **kwargs):
        cards.append(card)
        return {'message_id': 'om_' + uuid.uuid4().hex, 'chat_id': 'oc_private_card'}

    agent.channel_registry.register_adapter('feishu', SimpleNamespace(
        app_id='synthetic-app', app_secret=APP_SECRET, send_control_card=send,
        _get_tenant_access_token=lambda: 'Synthetic-Tenant-Token'),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True))
    return agent, cards


def _tui(agent):
    store = agent.conversation_store
    thread = store.threads.get_or_create({'canonical_user_id': 'local-agent', 'channel': 'chat',
        'owner_id': agent.home_paths.owner_id, 'channel_conversation_id': 'session-main', 'channel_user_id': 'local-agent'})
    task_id = 'tui-' + uuid.uuid4().hex[:10]
    store.tasks.bind({'thread_id': thread.thread_id, 'task_id': task_id, 'goal': '查事项负责人', 'status': 'active'})
    store.tasks.select_workspace_task({'thread_id': thread.thread_id, 'task_id': task_id})
    store.claims.acquire({'thread_id': thread.thread_id, 'task_id': task_id, 'reason': 'thread_goal_continue'})
    agent._current_run_params = SimpleNamespace(run_id=task_id, task_id=task_id, task_attributes={},
                                                host_foreground_interactive=True)


def _grant(env, agent, cards, actor, scopes=None):
    oauth.request_oauth(agent)
    state = parse_qs(urlsplit(cards[-1]['elements'][1]['actions'][0]['url']).query)['state'][0]
    payload = oauth_callback_payload(agent, state)
    access = TOKENS[actor]

    def api(method, path, body=None, token=''):
        if path.endswith('/user_info'):
            return {'code': 0, 'data': {'open_id': actor}}
        return {'access_token': access, 'expires_in': 3600, 'refresh_token': 'Refresh-' + access,
                'refresh_token_expires_in': 86400, 'scope': ' '.join(scopes or DEFAULT_FEISHU_OAUTH_SCOPES)}

    env.monkeypatch.setattr(oauth, '_oauth_api', api)
    assert oauth.complete_oauth(agent, payload, state, 'Synthetic-Code-' + actor)['ok']
    env.server.tokens[access] = actor


# 四种可用本人身份：本机管理员（TUI 任务 / 管理员飞书私聊）与两个普通飞书用户。
def _owner(env, case, scopes=None):
    if case in {'main_tui', 'main_p2p'}:
        agent, cards = _agent(env, 'main', 'main')
        bind_admin_channel_identity(agent.home_paths.root, 'feishu', ADMIN)
        _tui(agent)
        _grant(env, agent, cards, ADMIN, scopes)
        if case == 'main_p2p':
            _active(agent, actor_id=ADMIN)
        return agent, ADMIN
    actor = {'user_a': USER_A, 'user_b': USER_B}[case]
    agent, cards = _agent(env, 'user', actor)
    _active(agent, actor_id=actor)
    _grant(env, agent, cards, actor, scopes)
    return agent, actor


def _call(agent, params):
    return execute_registry_test_call(agent.tools, 'feishu_cloud', params, allowed_tools=['feishu_cloud'],
        run_id=str(agent._current_run_params.run_id), call_id=uuid.uuid4().hex, register_with=agent)


def _ok(result):
    assert result.ok, (result.error_code, result.output)
    for secret in (*TOKENS.values(), APP_SECRET, 'Refresh-'):
        assert secret not in result.output
    return json.loads(result.output)


def _failed(result, code):
    assert not result.ok and code in {result.error_code, result.reported_error_code}, (result.error_code, result.output)
    for secret in (*TOKENS.values(), APP_SECRET):
        assert secret not in result.output
    assert result.effect_outcome == 'not_started'
    return json.loads(result.output)


def _business(env):
    return [call for call in env.server.calls if not call['path'].startswith('/authen/')]


def test_user_read_action_table_matches_authorization_contract():
    from agent_py_agent.agent.tooling import feishu_cloud_reads
    from agent_py_agent.agent.user_space.feishu_cloud_authorization import (
        READ_ACTIONS,
        USER_ONLY_ACTIONS,
    )

    assert set(feishu_cloud_reads._FIELDS) == USER_ONLY_ACTIONS and USER_ONLY_ACTIONS <= READ_ACTIONS


# 函数用途: 部署者把可选的文档元数据 scope 加进申请清单（须后台已开通），返回同一清单供授权使用。
def _opt_in_metadata(env):
    scopes = [*DEFAULT_FEISHU_OAUTH_SCOPES, META_SCOPE]
    env.config.feishu_oauth_scopes = list(scopes)
    return scopes


@pytest.mark.parametrize('case', ['main_tui', 'main_p2p', 'user_a', 'user_b'])
def test_docs_search_owner_matrix_reads_with_each_owners_own_token(feishu, case):
    agent, actor = _owner(feishu, case)
    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}))
    assert data['resource_authorization'] == {'source': 'feishu_user_token', 'permission': 'platform_enforced_read'}
    assert len(data['items']) == 8 and data['has_more'] is False and data['next_offset'] is None
    # 默认不申请元数据 scope：不发注定失败的元数据请求，链接按类型拼出，结果仍算完整。
    assert all(item['url'].startswith('https://www.feishu.cn/') and item['url_source'] == 'constructed'
               and item['updated_at'] is None for item in data['items'])
    assert all(item['owner_name'].startswith('所有者') for item in data['items'])
    assert data['coverage'] == {'complete': True, 'reasons': [], 'notes': [CONSTRUCTED_NOTE]}
    assert not [call for call in _business(feishu) if call['path'].startswith('/drive/v1/metas')]
    calls = _business(feishu)
    assert {call['actor'] for call in calls} == {actor}
    # 本人只读不查协作者，也不借应用身份。
    assert not any('/permissions/' in call['path'] for call in calls)
    assert data['request_count'] == len(calls) == 1 + 6


@pytest.mark.parametrize('case', ['main_tui', 'user_a'])
def test_docs_metadata_scope_is_opt_in_and_then_gives_real_links(feishu, case):
    scopes = _opt_in_metadata(feishu)
    agent, actor = _owner(feishu, case, scopes)
    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}))
    assert all(item['url'].startswith('https://synthetic.feishu.cn/') and item['url_source'] == 'metadata'
               for item in data['items'])
    assert all(item['updated_at'] == 1765200000 for item in data['items'])
    assert data['coverage'] == {'complete': True, 'reasons': [], 'notes': []}
    assert data['request_count'] == len(_business(feishu)) == 1 + 1 + 6
    assert {call['actor'] for call in _business(feishu)} == {actor}


def test_group_owner_and_ambiguous_admin_are_rejected_before_any_request(feishu):
    group, _cards = _agent(feishu, 'group', 'oc_group_synth')
    _active(group, actor_id=USER_A)
    details = _failed(_call(group, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}),
                      'FEISHU_USER_AUTH_REQUIRED')
    assert details['reason_code'] == 'GROUP_SESSION_OAUTH_UNSUPPORTED' and 'next_action' in details
    main, _cards = _owner(feishu, 'main_tui')
    feishu.server.calls.clear()
    search = {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}
    # 两个管理员：TUI 任务无法确定本人身份。
    bind_admin_channel_identity(main.home_paths.root, 'feishu', 'ou_second_admin')
    for params in (search, {'action': 'sheet_read', 'identity': 'user', 'resource_token': 'shtsynthetic', 'range': 'sid!A1:B2'}):
        details = _failed(_call(main, params), 'PERSONAL_IDENTITY_UNAVAILABLE')
        assert details['reason_code'] == 'PERSONAL_IDENTITY_UNAVAILABLE' and details['next_action']
    remove_admin_channel_identity(main.home_paths.root, 'feishu', 'ou_second_admin')
    # 管理员私聊来源：绑定被撤销后同样拒绝。
    tui_params = main._current_run_params
    _active(main, actor_id=ADMIN)
    remove_admin_channel_identity(main.home_paths.root, 'feishu', ADMIN)
    _failed(_call(main, search), 'PERSONAL_IDENTITY_UNAVAILABLE')
    # 零个管理员：TUI 任务同样拒绝。
    main._current_run_params = tui_params
    _failed(_call(main, search), 'PERSONAL_IDENTITY_UNAVAILABLE')
    assert feishu.server.calls == []


@pytest.mark.parametrize(('params', 'field'), [
    ({'action': 'docs_search', 'search_key': KEYWORD}, 'identity'),
    ({'action': 'docs_search', 'identity': 'bot', 'search_key': KEYWORD}, 'identity'),
    ({'action': 'document_text', 'identity': 'bot', 'resource_token': 'docxtok001'}, 'identity'),
    ({'action': 'docs_search', 'identity': 'user'}, 'search_key'),
    ({'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'resource_token': 'x'}, 'resource_token'),
    ({'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'count': 51}, 'count'),
    ({'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'offset': 180, 'count': 20}, 'offset'),
    ({'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'docs_types': ['docx']}, 'docs_types'),
    ({'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'excerpt_hits': 2}, 'excerpt_hits'),
    ({'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'with_excerpts': True, 'excerpt_hits': 6}, 'excerpt_hits'),
    ({'action': 'document_text', 'identity': 'user'}, 'resource_token'),
    ({'action': 'document_text', 'identity': 'user', 'resource_token': 'https://x.feishu.cn/docx/a'}, 'resource_token'),
    ({'action': 'document_text', 'identity': 'user', 'resource_token': 'docxtok001', 'resource_type': 'sheet'}, 'resource_type'),
    ({'action': 'bitable_tables', 'identity': 'user', 'resource_token': 'bitabletok000', 'page_size': 101}, 'page_size'),
    ({'action': 'bitable_search', 'identity': 'user', 'resource_token': 'bitabletok000'}, 'table_id'),
    ({'action': 'bitable_search', 'identity': 'user', 'resource_token': 'bitabletok000', 'table_id': 'tbl000x0',
      'search_fields': ['事项']}, 'search_fields'),
    ({'action': 'sheet_read', 'identity': 'user', 'range': 'sid!A1:B2'}, 'resource_token'),
])
def test_new_actions_name_the_rejected_field_before_any_request(feishu, params, field):
    agent, _actor = _owner(feishu, 'user_a')
    feishu.server.calls.clear()
    result = _call(agent, params)
    assert not result.ok and 'TOOL_INVALID_ARGUMENTS' in {result.error_code, result.reported_error_code}
    assert field in result.output and TOKENS[USER_A] not in result.output
    try:
        details = json.loads(result.output)
    except ValueError:
        details = None  # 越过 schema 上下界的值由注册表 schema 校验先拒绝，正文同样点名字段。
    if isinstance(details, dict) and 'field' in details:
        assert details['field'] == field and details['next_action'] and details['expected']
    if field == 'identity':
        assert '该动作只支持 identity="user"（本人授权）' in details['error']
    assert feishu.server.calls == []


def test_document_text_caps_characters_and_records_truncation(feishu):
    agent, _actor = _owner(feishu, 'user_a')
    full = feishu.server.corpus['texts']['docxtok001']
    first = _ok(_call(agent, {'action': 'document_text', 'identity': 'user', 'resource_token': 'docxtok001',
                              'max_chars': 10000}))
    assert first['text'] == full[:10000] and first['truncated'] and first['next_char_offset'] == 10000
    assert first['total_chars'] == len(full) and first['coverage']['complete'] is False
    assert first['coverage']['reasons'][0]['reason'] == 'text_truncated'
    assert first['url'] == 'https://www.feishu.cn/docx/docxtok001'
    rest = _ok(_call(agent, {'action': 'document_text', 'identity': 'user', 'resource_token': 'docxtok001',
                             'char_offset': first['next_char_offset'], 'max_chars': DocsReadLimits.DOCUMENT_TEXT_MAX_CHARS}))
    assert first['text'] + rest['text'] == full and not rest['truncated'] and rest['coverage']['complete']
    feishu.server.wiki['wikinode1'] = ('docxtok003', 'docx')
    feishu.server.wiki['wikinode2'] = ('bitabletok000', 'bitable')
    wiki = _ok(_call(agent, {'action': 'document_text', 'identity': 'user', 'resource_token': 'wikinode1',
                             'resource_type': 'wiki', 'max_chars': 50}))
    assert wiki['resource_id'] == 'docxtok003' and wiki['url'] == 'https://www.feishu.cn/wiki/wikinode1'
    mismatch = _failed(_call(agent, {'action': 'document_text', 'identity': 'user', 'resource_token': 'wikinode2',
                                     'resource_type': 'wiki'}), 'CLOUD_RESOURCE_TYPE_MISMATCH')
    assert 'bitable_search' in mismatch['next_action']


def test_bitable_pages_are_bound_to_owner_and_query(feishu):
    agent_a, _actor = _owner(feishu, 'user_a')
    tables = _ok(_call(agent_a, {'action': 'bitable_tables', 'identity': 'user', 'resource_token': 'bitabletok000',
                                 'page_size': 3}))
    assert [row['table_id'] for row in tables['items']] == ['tbl000x0', 'tbl000x1', 'tbl000x2'] and tables['has_more']
    rest = _ok(_call(agent_a, {'action': 'bitable_tables', 'identity': 'user', 'resource_token': 'bitabletok000',
                               'page_size': 3, 'page_token': tables['next_cursor']}))
    assert [row['table_id'] for row in rest['items']] == ['tbl000x3'] and rest['next_cursor'] is None
    query = {'action': 'bitable_search', 'identity': 'user', 'resource_token': 'bitabletok000', 'table_id': 'tbl000x1',
             'keyword': KEYWORD, 'page_size': 4}
    found = _ok(_call(agent_a, query))
    assert [row['fields']['事项'] for row in found['items']] == [f'{KEYWORD} 子项 {row}' for row in (0, 50, 100, 150)]
    assert found['items'][0]['fields']['负责人'] == '负责人0' and found['next_cursor']
    searches = [call for call in feishu.server.calls if call['path'].endswith('/records/search')]
    assert {condition['field_name'] for condition in searches[-1]['body']['filter']['conditions']} == {'事项', '备注'}
    page_two = _ok(_call(agent_a, {**query, 'page_token': found['next_cursor']}))
    assert [row['fields']['事项'] for row in page_two['items']] == [f'{KEYWORD} 子项 {row}' for row in (200, 250)]
    changed = _failed(_call(agent_a, {**query, 'keyword': '普通', 'page_token': found['next_cursor']}), 'TOOL_INVALID_ARGUMENTS')
    assert changed['field'] == 'page_token'
    agent_b, _actor = _owner(feishu, 'user_b')
    before = len(feishu.server.calls)
    stolen = _failed(_call(agent_b, {**query, 'page_token': found['next_cursor']}), 'TOOL_INVALID_ARGUMENTS')
    assert stolen['field'] == 'page_token' and len(feishu.server.calls) == before


def test_bitable_empty_result_explains_advanced_permission(feishu):
    agent, _actor = _owner(feishu, 'user_a')
    data = _ok(_call(agent, {'action': 'bitable_search', 'identity': 'user', 'resource_token': 'bitabletok000',
                             'table_id': 'tbl000x0', 'keyword': '不存在的关键词'}))
    assert data['items'] == [] and data['next_cursor'] is None
    assert any('高级权限' in note for note in data['coverage']['notes'])


@pytest.mark.parametrize(('route', 'status', 'code', 'expected', 'reason'), [
    (('POST', '/suite/docs-api/search/object'), 400, 99991679, 'FEISHU_USER_SCOPE_REQUIRED', 'user_scope_required'),
    (('POST', '/suite/docs-api/search/object'), 400, 99991672, 'FEISHU_USER_SCOPE_REQUIRED', 'application_scope_required'),
    (('POST', '/suite/docs-api/search/object'), 403, None, 'FEISHU_USER_RESOURCE_FORBIDDEN', 'user_permission_required'),
    (('POST', '/suite/docs-api/search/object'), 429, None, 'FEISHU_CLOUD_RATE_LIMITED', 'rate_limited'),
    (('GET', '/docx/v1/documents/'), 400, 1770033, 'FEISHU_CLOUD_CONTENT_TOO_LARGE', 'content_too_large'),
    (('GET', '/wiki/v2/spaces/get_node'), 400, 131006, 'FEISHU_USER_RESOURCE_FORBIDDEN', 'wiki_permission_denied'),
    (('GET', '/bitable/v1/apps/'), 400, 1254302, 'FEISHU_USER_RESOURCE_FORBIDDEN', 'bitable_role_required'),
    (('POST', '/bitable/v1/apps/'), 400, 1061045, 'FEISHU_CLOUD_RATE_LIMITED', 'rate_limited'),
])
def test_platform_rejections_map_to_clear_codes_with_fixes(feishu, route, status, code, expected, reason):
    agent, _actor = _owner(feishu, 'user_a')
    feishu.server.wiki['wikinode1'] = ('docxtok001', 'docx')
    feishu.server.errors[route] = (status, code)
    params = {
        '/suite/docs-api/search/object': {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD},
        '/docx/v1/documents/': {'action': 'document_text', 'identity': 'user', 'resource_token': 'docxtok001'},
        '/wiki/v2/spaces/get_node': {'action': 'document_text', 'identity': 'user', 'resource_token': 'wikinode1',
                                     'resource_type': 'wiki'},
    }.get(route[1], {'action': 'bitable_search' if route[0] == 'POST' else 'bitable_tables', 'identity': 'user',
                     'resource_token': 'bitabletok000', **({'table_id': 'tbl000x0'} if route[0] == 'POST' else {})})
    details = _failed(_call(agent, params), expected)
    assert details['reason'] == reason and details['next_action'] and details['provider_code'] == code
    if expected == 'FEISHU_USER_SCOPE_REQUIRED':
        assert details['required_scopes'] == list(FEISHU_USER_SCOPES['search_own_docs'])
        assert 'feishu_auth(action="authorize")' in details['next_action']


@pytest.mark.parametrize('code', [230002, 230013, 230027, 231203, 231204])
def test_message_side_provider_codes_are_reported_without_misclassification(feishu, code):
    agent, _actor = _owner(feishu, 'user_a')
    feishu.server.errors[('POST', '/suite/docs-api/search/object')] = (400, code)
    details = _failed(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}),
                      'FEISHU_CLOUD_HTTP_ERROR')
    assert details['provider_code'] == code and details['http_status'] == 400


def test_excerpts_cite_url_location_and_record_context(feishu):
    agent, _actor = _owner(feishu, 'user_a')
    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD,
                             'with_excerpts': True, 'excerpt_hits': 5}))
    head = data['items'][:5]
    assert [item['type'] for item in head] == ['bitable', 'docx', 'bitable', 'docx', 'sheet']
    assert [item['excerpt_status'] for item in head] == ['matched', 'matched', 'matched', 'matched', 'unsupported_type']
    assert all('excerpts' not in item for item in data['items'][5:])
    docx = head[1]['excerpts']
    assert len(docx) == 2 and '负责人是王五' in docx[0]['text'] and docx[0]['url'] == head[1]['url']
    assert docx[0]['location']['kind'] == 'docx_text' and docx[0]['location']['line'] == 2
    assert docx[0]['location']['char_offset'] == feishu.server.corpus['texts']['docxtok001'].index(KEYWORD)
    assert len(docx[0]['text']) <= 2 * DocsReadLimits.EXCERPT_RADIUS_CHARS + len(KEYWORD) + 2
    table = head[0]['excerpts']
    assert len(table) == DocsReadLimits.EXCERPTS_PER_HIT and table[0]['url'] == head[0]['url']
    assert table[0]['location'] == {'kind': 'bitable_record', 'table_id': 'tbl000x0', 'table_name': '事项表0',
                                    'record_id': 'rec000x0x0000', 'field': '事项'}
    assert table[0]['record_fields']['负责人'] == '负责人0'
    reasons = {row['reason'] for row in data['coverage']['reasons']}
    assert {'excerpt_tables_truncated', 'excerpt_unsupported_type'} <= reasons
    assert data['request_count'] <= DocsReadLimits.MAX_REQUESTS


def test_scope_gaps_keep_every_hit_with_url_and_one_note_each(feishu):
    # 部署者申请了可选元数据 scope，但应用/本人实际没有：才记为不完整原因。
    agent, _actor = _owner(feishu, 'user_a', _opt_in_metadata(feishu))
    feishu.server.errors[('POST', '/drive/v1/metas/batch_query')] = (400, 99991679)
    feishu.server.errors[('GET', '/contact/v3/users/')] = (400, 99991679)
    feishu.server.errors[('GET', '/docx/v1/documents/docxtok003')] = (403, None)
    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD,
                             'with_excerpts': True, 'excerpt_hits': 4}))
    assert len(data['items']) == 8 and all(item['owner_name'] == '' and item['updated_at'] is None for item in data['items'])
    assert [item['url'] for item in data['items'][:2]] == ['https://www.feishu.cn/base/bitabletok000',
                                                           'https://www.feishu.cn/docx/docxtok001']
    assert all(item['url_source'] == 'constructed' for item in data['items'])
    reasons = {row['reason']: row for row in data['coverage']['reasons']}
    assert reasons['metadata_scope_missing']['required_scopes'] == [META_SCOPE]
    assert reasons['owner_names_scope_missing']['required_scopes'] == ['contact:contact.base:readonly', 'contact:user.base:readonly']
    assert [row['reason'] for row in data['coverage']['reasons']].count('owner_names_scope_missing') == 1
    failed = reasons['excerpt_read_failed']
    assert failed['resource_id'] == 'docxtok003' and failed['error_code'] == 'FEISHU_USER_RESOURCE_FORBIDDEN'
    assert [item['excerpt_status'] for item in data['items'][:4]] == ['matched', 'matched', 'matched', 'read_failed']
    assert data['coverage']['complete'] is False
    # 姓名查询遇到缺权限即停，不对剩余所有者逐个重复失败。
    assert len([call for call in feishu.server.calls if call['path'].startswith('/contact/')]) == 1


def test_budget_exhaustion_returns_partial_results_with_reasons(feishu, monkeypatch):
    agent, _actor = _owner(feishu, 'user_a', _opt_in_metadata(feishu))
    monkeypatch.setattr(DocsReadLimits, 'MAX_REQUESTS', 4)
    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD,
                             'with_excerpts': True, 'excerpt_hits': 3}))
    assert data['request_count'] == 4 and len(data['items']) == 8
    reasons = {row['reason'] for row in data['coverage']['reasons']}
    assert {'owner_names_budget_exhausted', 'excerpt_budget_exhausted'} <= reasons
    assert all(item['excerpt_status'] == 'skipped_budget' for item in data['items'][:3])
    monkeypatch.setattr(DocsReadLimits, 'MAX_REQUESTS', 48)
    # 主请求到达服务端的那一刻起总预算用尽。不把预算设成 0：那样主请求只剩 2 秒，慢机器上本地服务也可能来不及答。
    feishu.server.calls.clear()
    module_clock(monkeypatch, feishu_cloud_reads,
                 monotonic=lambda: DocsReadLimits.CALL_BUDGET_SECONDS if feishu.server.calls else 0.0)
    timed = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'with_excerpts': True}))
    assert timed['request_count'] == 1 and len(timed['items']) == 8
    assert {'metadata_budget_exhausted', 'excerpt_budget_exhausted'} <= {row['reason'] for row in timed['coverage']['reasons']}


def test_docs_search_paging_window_is_explicit(feishu):
    feishu.server.corpus = _corpus(40, 25)
    agent, _actor = _owner(feishu, 'user_a')
    first = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'count': 15}))
    assert first['has_more'] and first['next_offset'] == 15 and first['total'] == 40
    second = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD,
                               'offset': first['next_offset'], 'count': 15, 'docs_types': ['bitable', 'doc']}))
    assert {item['type'] for item in second['items']} <= {'bitable', 'docx', 'doc'} and len(second['items']) == 15
    assert [call for call in feishu.server.calls if call['path'] == '/suite/docs-api/search/object'][-1]['body'] == {
        'search_key': KEYWORD, 'count': 15, 'offset': 15, 'docs_types': ['bitable', 'doc']}
    feishu.server.corpus = _corpus(240, 25, records=3)
    edge = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'offset': 180, 'count': 19}))
    assert edge['has_more'] and edge['next_offset'] is None
    assert edge['coverage']['reasons'][-1]['reason'] == 'search_window_exhausted'


# LLM: 宿主把超过 4000 字的工具输出外置、只给模型约 1200 字预览；docs_search 的模型视图必须让链接与摘录一次可见。
# 函数用途: 经真实 Gateway 队列、owner 路由、工具发现与执行循环，核对模型实际看到的 docs_search 结果。
def test_model_sees_links_and_excerpts_inline_through_real_gateway_turn(feishu):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.gateway_parts import (
        GatewayAskParams,
        _process_gateway_requests,
        gateway_paths,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
    from agent_py_agent.tests.test_background_main_agent_runtime import _native_probe

    feishu.server.corpus = _corpus(20, 10)
    _owner(feishu, 'user_a')
    base = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(feishu.root / 'home'), prompt_files=[],
        enable_plugins=False, feishu_app_id='synthetic-app', feishu_app_secret=APP_SECRET), feishu.root / 'gateway-host')
    paths = gateway_paths(base)
    _request_id, request_path, response_path = submit_gateway_ask(paths, params=GatewayAskParams(
        prompt=f'{KEYWORD}的负责人是谁？请给出处链接。', save=True, chat_session_id='oc_private_a', channel='feishu',
        channel_user_id=USER_A, canonical_user_id=USER_A, channel_chat_type='p2p', channel_chat_id='oc_private_a'))
    owner = _resolve_request_agent(base, json.loads(request_path.read_text()))
    assert owner is not base and owner.config.my_agent_owner_id == USER_A
    owner.config.feishu_session_lock_enabled = False
    owner.channel_registry.register_adapter('feishu', SimpleNamespace(
        app_id='synthetic-app', app_secret=APP_SECRET, send_control_card=lambda *args, **kwargs: {},
        _get_tenant_access_token=lambda: 'Synthetic-Tenant-Token'),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True))
    seen = {}

    class Backend:
        name = 'docs-live-view-test'
        probe_tool_capability = _native_probe
        calls = 0

        def generate(self, prompt, on_chunk=None, **kwargs):
            Backend.calls += 1
            if Backend.calls == 1:
                return ModelResponse(text='', backend=self.name, tool_use_blocks=[
                    {'id': 'find-cloud', 'name': 'tool_search', 'input': {'query': 'feishu_cloud'}}])
            if Backend.calls == 2:
                return ModelResponse(text='', backend=self.name, tool_use_blocks=[{'id': 'docs-search', 'name': 'feishu_cloud',
                    'input': {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'with_excerpts': True}}])
            seen['messages'] = json.dumps(kwargs.get('messages') or [], ensure_ascii=False, default=str)
            return ModelResponse(text='已找到出处。', backend=self.name)

    owner.backend = Backend()
    assert _process_gateway_requests(base, paths) == 1
    response = json.loads(response_path.read_text())
    assert response['ok'], (response.get('error_code'), response.get('error'))
    observed = json.loads(seen['messages'])
    result_text = next(block['content'] for message in observed for block in message['content']
                       if isinstance(block, dict) and block.get('tool_use_id') == 'docs-search')
    assert 'status=succeeded' in result_text, result_text[:400]
    # 输出已外置（带归档引用），模型视图仍是一行完整 JSON。
    assert '[Archive Ref:' in result_text
    view = json.loads(next(line for line in result_text.splitlines() if line.startswith('{"action":"docs_search"')))
    assert len(view['items']) == 20 and all(item['url'].startswith('https://') for item in view['items'])
    excerpted = [item for item in view['items'] if item.get('excerpts')]
    assert len(excerpted) == DocsReadLimits.EXCERPT_HITS_DEFAULT
    assert all(KEYWORD in excerpt['text'] and excerpt['location']['kind'] in {'docx_text', 'bitable_record'}
               for item in excerpted for excerpt in item['excerpts'])
    assert len(result_text) <= DocsReadLimits.LIVE_VIEW_MAX_CHARS + 1500
    for secret in (*TOKENS.values(), APP_SECRET):
        assert secret not in seen['messages']


@pytest.mark.parametrize('case', ['user_a', 'main_tui'])
def test_scale_10x_search_with_excerpts_stays_bounded(feishu, case):
    # 真实租户文档搜索 4+ 命中；这里 40 命中（10×）、25 位所有者、每个多维表格 4 张表 × 300 行、docx 约 2 万字。
    feishu.server.corpus = _corpus(40, 25)
    agent, actor = _owner(feishu, case)
    started = time.monotonic()
    result = _call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'count': 50,
                           'with_excerpts': True, 'excerpt_hits': DocsReadLimits.EXCERPT_HITS_MAX})
    elapsed = time.monotonic() - started
    data = _ok(result)
    assert len(data['items']) == 40 and all(item['url'] for item in data['items'])
    calls = _business(feishu)
    assert data['request_count'] == len(calls) <= DocsReadLimits.MAX_REQUESTS
    assert len([call for call in calls if call['path'].startswith('/contact/')]) == DocsReadLimits.NAME_LOOKUPS_MAX
    assert {call['actor'] for call in calls} == {actor}
    assert elapsed < DocsReadLimits.CALL_BUDGET_SECONDS + 30
    assert len(result.output) < 120_000
    excerpt_chars = sum(len(excerpt['text']) + sum(map(len, excerpt.get('record_fields', {}).values()))
                        for item in data['items'] for excerpt in item.get('excerpts', []))
    assert 0 < excerpt_chars <= DocsReadLimits.EXCERPT_TOTAL_CHARS
    assert 'owner_names_truncated' in {row['reason'] for row in data['coverage']['reasons']}
    # 模型视图有界：带摘录的命中在前，放不下的只计数并指向归档，不静默丢弃。
    live = result.metadata['handler_details']['tool_output_policy']['live_prompt_output']
    view = json.loads(live)
    assert len(live) <= DocsReadLimits.LIVE_VIEW_MAX_CHARS
    assert len(view['items']) + view.get('omitted_items', 0) == 40
    assert [item['url'] for item in view['items']] == [item['url'] for item in data['items'][:len(view['items'])]]
    assert all(item.get('excerpts') for item in view['items'][:DocsReadLimits.EXCERPT_HITS_MAX]
               if item.get('excerpt_status') == 'matched')
    records = _ok(_call(agent, {'action': 'bitable_search', 'identity': 'user', 'resource_token': 'bitabletok000',
                                'table_id': 'tbl000x0', 'page_size': DocsReadLimits.PAGE_SIZE_MAX}))
    assert len(records['items']) < DocsReadLimits.PAGE_SIZE_MAX and records['next_cursor']
    assert len(json.dumps(records['items'], ensure_ascii=False)) <= DocsReadLimits.RECORDS_RESULT_MAX_CHARS
    assert records['coverage']['reasons'][0]['reason'] == 'records_truncated'
    seen = {row['record_id'] for row in records['items']}
    following = _ok(_call(agent, {'action': 'bitable_search', 'identity': 'user', 'resource_token': 'bitabletok000',
                                  'table_id': 'tbl000x0', 'page_size': DocsReadLimits.PAGE_SIZE_MAX,
                                  'page_token': records['next_cursor']}))
    # 页内续读从下一条记录开始，不跳过也不重复。
    assert following['items'][0]['record_id'] == f'rec000x0x{len(seen):04d}' and not seen & {
        row['record_id'] for row in following['items']}


def test_old_user_reads_are_platform_enforced_and_writes_keep_resource_gate(feishu):
    agent, actor = _owner(feishu, 'user_a')
    data = _ok(_call(agent, {'action': 'sheet_read', 'identity': 'user', 'resource_token': 'shtsynthetic',
                             'range': 'sid!A1:B2'}))
    assert data['resource_authorization'] == {'source': 'feishu_user_token', 'permission': 'platform_enforced_read'}
    assert [call['actor'] for call in _business(feishu)] == [actor]
    feishu.server.errors[('GET', '/sheets/v2/spreadsheets/')] = (403, None)
    denied = _failed(_call(agent, {'action': 'sheet_read', 'identity': 'user', 'resource_token': 'shtsynthetic',
                                   'range': 'sid!A1:B2'}), 'FEISHU_USER_RESOURCE_FORBIDDEN')
    assert denied['next_action']
    feishu.server.calls.clear()
    write = _call(agent, {'action': 'sheet_append', 'identity': 'user', 'resource_token': 'shtsynthetic',
                          'range': 'sid!A1:B2', 'values': [['不应写入', 1]]})
    assert not write.ok
    # 写入仍先查协作者许可；没有许可时不发业务写请求。
    assert any('/permissions/' in call['path'] for call in feishu.server.calls)
    assert not any(call['method'] in {'POST', 'PUT'} and '/values' in call['path'] for call in feishu.server.calls)


def test_ready_authorization_outside_active_task_does_not_ask_to_reauthorize(feishu):
    agent, _actor = _owner(feishu, 'user_a')
    gone = 'gone-' + uuid.uuid4().hex[:12]
    agent._current_run_params = SimpleNamespace(run_id=gone, task_id=gone, task_attributes={})
    details = _failed(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}),
                      'FEISHU_USER_AUTH_REQUIRED')
    assert details['oauth_status'] == 'ready' and '授权有效' in details['error']
    assert '不需要重新授权' in details['next_action'] and feishu.server.calls == []


# LLM: 默认申请清单、授权状态（feishu_auth status）、消息查询与云文档读取的权限事实只有一张本人能力 scope 表；
#   任何一处另写 scope 都会让 /status 说的缺项与真正申请的清单不一致。
# 函数用途: 核对默认清单由表生成，状态与 configuration_changed 按同一清单判断，两类 owner 一致。
@pytest.mark.parametrize('case', ['user_a', 'main_tui', 'main_p2p'])
def test_one_scope_table_drives_default_list_status_and_permission_facts(feishu, case):
    from agent_py_agent.agent.tooling.channel_messages_tool import ChannelMessagesTool

    union = tuple(dict.fromkeys(scope for scopes in FEISHU_USER_SCOPES.values() for scope in scopes))
    assert ('offline_access', *union) == DEFAULT_FEISHU_OAUTH_SCOPES
    assert META_SCOPE not in DEFAULT_FEISHU_OAUTH_SCOPES
    assert feishu.config.feishu_oauth_scopes == list(DEFAULT_FEISHU_OAUTH_SCOPES)
    agent, _actor = _owner(feishu, case)
    guidance = authorization_guidance(agent)
    assert (guidance['oauth_status'], guidance['required_action'], guidance['missing_requested_scopes']) == (
        'ready', 'none', [])
    assert guidance['required_scopes'] == sorted(union)
    assert {name: tuple(guidance['capabilities'][name]['required_scopes']) for name in FEISHU_USER_SCOPES} == FEISHU_USER_SCOPES
    optional = guidance['optional_capabilities']['read_own_docs_metadata']
    assert optional['required_scopes'] == [META_SCOPE] and optional['default_requested'] is False
    facts = json.loads(ChannelMessagesTool(agent).execute({'action': 'status', 'selector': 'user'}).output)
    for section in (facts, facts['chat_discovery'], facts['message_search']):
        assert section['identity'] == 'user' and set(section['required_scopes']) <= set(DEFAULT_FEISHU_OAUTH_SCOPES)
    assert facts['message_search']['name_fallback_scopes'] == list(FEISHU_USER_SCOPES['resolve_user_names'])
    # 部署配置仍钉着旧 6 项：状态按同一张表报出缺的申请项，已保存授权按配置变化处理。
    feishu.config.feishu_oauth_scopes = list(OLD_SCOPES)
    pinned = authorization_guidance(agent)
    assert pinned['missing_requested_scopes'] == sorted(set(union) - set(OLD_SCOPES))
    assert (pinned['oauth_status'], pinned['required_action']) == ('configuration_changed', 'configure_requested_scopes')
    assert feishu.server.calls == []


@pytest.mark.parametrize('case', ['user_a', 'main_tui'])
def test_scope_change_requires_reauthorization_with_clear_next_step(feishu, case):
    feishu.config.feishu_oauth_scopes = list(OLD_SCOPES)
    agent, _actor = _owner(feishu, case, OLD_SCOPES)
    feishu.config.feishu_oauth_scopes = list(DEFAULT_FEISHU_OAUTH_SCOPES)
    assert oauth.oauth_status(agent)['status'] == 'configuration_changed'
    details = _failed(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}),
                      'FEISHU_USER_AUTH_REQUIRED')
    assert details['oauth_status'] == 'configuration_changed'
    assert 'feishu_auth(action="authorize")' in details['next_action']
    guidance = authorization_guidance(agent)
    assert guidance['oauth_status'] == 'configuration_changed' and guidance['required_action'] == 'authorize_current_user'
    assert guidance['missing_requested_scopes'] == []
    for feature, scope in (('search_own_docs', 'search:docs:read'), ('read_own_bitable', 'bitable:app:readonly'),
                           ('read_own_docx_text', 'docx:document:readonly'), ('search_own_messages', 'search:message'),
                           ('resolve_user_names', 'contact:user.base:readonly')):
        assert scope in guidance['capabilities'][feature]['required_scopes']
    assert set(guidance['required_scopes']) <= set(DEFAULT_FEISHU_OAUTH_SCOPES)
    assert feishu.server.calls == []


# 所有者姓名（12-09 现场）：56 命中返回 20、2 位所有者（其一是本人），两次通讯录查询都失败且原因无从得知。
_READS_LOG = 'agent_py_agent.agent.tooling.feishu_cloud_reads'
COLLEAGUES = [f'ou_owner_{index:03d}' for index in range(20)]


# 函数用途: 按所有者轮转生成命中；同事在合成通讯录里有名字，本人没有（本人不应再被查询）。不读摘录，多维表格不带记录。
def _owner_corpus(feishu, owners, total=56):
    corpus = _corpus(total, 1, records=0)
    for index, doc in enumerate(corpus['docs']):
        doc['owner_id'] = owners[index % len(owners)]
    corpus['names'] = {owner: f'同事{index}' for index, owner in enumerate(COLLEAGUES)}
    feishu.server.corpus = corpus


def _owner_warnings(caplog):
    return [record.getMessage() for record in caplog.records if record.name == _READS_LOG]


@pytest.mark.parametrize('case', ['main_tui', 'user_a'])
@pytest.mark.parametrize(('status', 'code'), [(400, 41050), (400, 40004), (400, 41012), (429, 99991400)])
def test_owner_lookup_failures_keep_provider_codes_and_log_once(feishu, caplog, case, status, code):
    # 通讯录范围拒绝（41050/40004）、离职或不存在（41012 代表其余数值码）、限流（429/99991400）：数值码按次数保留。
    agent, _actor = _owner(feishu, case)
    _owner_corpus(feishu, COLLEAGUES[:2])
    feishu.server.errors[('GET', '/contact/v3/users/')] = (status, code)
    caplog.set_level(logging.WARNING, logger=_READS_LOG)
    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}))
    assert len(data['items']) == 20 and data['total'] == 56 and all(item['owner_name'] == '' for item in data['items'])
    reasons = {row['reason']: row for row in data['coverage']['reasons']}
    assert reasons['owner_names_partial']['count'] == 2
    assert reasons['owner_names_partial']['provider_codes'] == {str(code): 2}
    # 每次搜索一条 WARNING，只有数值码与次数：没有所有者编号、姓名或 token。
    warnings = _owner_warnings(caplog)
    assert warnings == [f'docs_search owner names unresolved: failed=2 provider_codes={{"{code}": 2}}']
    assert 'ou_' not in warnings[0] and '同事' not in warnings[0]
    assert not any(secret in warnings[0] for secret in TOKENS.values())


# 函数用途: 取宿主交给模型的 docs_search 视图（与归档的完整结果分开）。
def _live_view(result):
    live = result.metadata['handler_details']['tool_output_policy']['live_prompt_output']
    return live, json.loads(live)


@pytest.mark.parametrize('case', ['main_tui', 'user_a'])
def test_own_docs_resolve_as_self_without_contact_lookup(feishu, case):
    # 现场形状：本人周报与一位同事的文档交替；应用通讯录范围连本人都不含（41050），旧代码两人都查且都失败。
    agent, actor = _owner(feishu, case)
    _owner_corpus(feishu, [actor, COLLEAGUES[0]])
    feishu.server.errors[('GET', '/contact/v3/users/')] = (400, 41050)
    result = _call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD})
    data = _ok(result)
    mine = [item for item in data['items'] if item['owner_id'] == actor]
    theirs = [item for item in data['items'] if item['owner_id'] == COLLEAGUES[0]]
    assert len(mine) == len(theirs) == 10
    assert all(item['owner_is_self'] is True and item['owner_name'] == '' for item in mine)
    assert not any('owner_is_self' in item for item in theirs)
    # 本人不查通讯录：只查同事一人，覆盖说明只计这一位。
    contact = [call['path'] for call in _business(feishu) if call['path'].startswith('/contact/')]
    assert contact == [f'/contact/v3/users/{COLLEAGUES[0]}'] and data['request_count'] == 2
    reasons = {row['reason']: row for row in data['coverage']['reasons']}
    assert reasons['owner_names_partial']['count'] == 1 and reasons['owner_names_partial']['provider_codes'] == {'41050': 1}
    _live, view = _live_view(result)
    assert len(view['items']) == 20
    for item, row in zip(view['items'], data['items'], strict=True):
        if row['owner_id'] == actor:
            assert item['owner_name'] == '本人' and 'owner_id' not in item
        else:
            assert item['owner_id'] == COLLEAGUES[0] and 'owner_name' not in item


# 管理员（TUI / 管理员飞书私聊，owner local/main）拿到开发者后台的决定；普通飞书用户只看到“姓名暂不可见”。
_NO_HOST_STEPS = ('服务器', '命令行', 'CLI', '终端', 'my-agent', '重启')


@pytest.mark.parametrize('case', ['main_tui', 'main_p2p', 'user_a'])
@pytest.mark.parametrize(('status', 'code'), [(400, 41050), (400, 40004), (400, 41012), (429, 99991400)])
def test_contact_range_denial_is_an_admin_decision_and_plain_for_users(feishu, case, status, code):
    agent, _actor = _owner(feishu, case)
    _owner_corpus(feishu, COLLEAGUES[:2])
    feishu.server.errors[('GET', '/contact/v3/users/')] = (status, code)
    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}))
    message = {row['reason']: row for row in data['coverage']['reasons']}['owner_names_partial']['message']
    if case.startswith('main') and code in {40004, 41050}:
        assert message.startswith('2 位所有者姓名暂不可见，已留空。其中 2 位') and f'错误码 {code}' in message
        assert '请管理员决定' in message and '飞书开发者后台' in message and '「通讯录权限范围」' in message
        assert '发布新版本' in message and '不扩大则姓名继续留空' in message
    else:
        # 普通用户或非范围原因（离职/不存在、限流）：不给后台步骤。
        assert message == '2 位所有者姓名暂不可见，已留空。'
    assert not any(word in message for word in _NO_HOST_STEPS)


@pytest.mark.parametrize('case', ['main_tui', 'user_a'])
def test_mixed_owner_failures_count_each_code_and_resolve_self(feishu, caplog, case):
    agent, actor = _owner(feishu, case)
    _owner_corpus(feishu, [actor, *COLLEAGUES[:5]])
    for owner, failure in zip(COLLEAGUES, [(400, 41050), (400, 40004), (400, 41012), (429, 99991400)]):
        feishu.server.errors[('GET', f'/contact/v3/users/{owner}')] = failure
    caplog.set_level(logging.WARNING, logger=_READS_LOG)
    result = _call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'count': 50})
    data = _ok(result)
    contact = [call['path'].rsplit('/', 1)[1] for call in _business(feishu) if call['path'].startswith('/contact/')]
    assert contact == COLLEAGUES[:5]
    partial = {row['reason']: row for row in data['coverage']['reasons']}['owner_names_partial']
    assert partial['count'] == 4 and partial['provider_codes'] == {'41050': 1, '40004': 1, '41012': 1, '99991400': 1}
    assert _owner_warnings(caplog) == ['docs_search owner names unresolved: failed=4 '
                                       'provider_codes={"40004": 1, "41012": 1, "41050": 1, "99991400": 1}']
    if case == 'main_tui':
        assert '其中 2 位' in partial['message'] and '错误码 40004、41050' in partial['message']
    else:
        assert partial['message'] == '4 位所有者姓名暂不可见，已留空。'
    _live, view = _live_view(result)
    shown = {(item.get('owner_name'), item.get('owner_id')) for item in view['items']}
    assert shown == {('本人', None), ('同事4', None), *((None, owner) for owner in COLLEAGUES[:4])}


@pytest.mark.parametrize('case', ['main_tui', 'user_a'])
def test_owner_names_at_10x_live_scale_keep_live_view_bounded(feishu, caplog, case):
    # 10× 现场：560 命中（现场 56）、20 位所有者（现场 2，含本人），单次取飞书上限 50 条；同事交替范围拒绝与限流。
    agent, actor = _owner(feishu, case)
    _owner_corpus(feishu, [actor, *COLLEAGUES[:19]], total=560)
    for index, owner in enumerate(COLLEAGUES[:19]):
        feishu.server.errors[('GET', f'/contact/v3/users/{owner}')] = (400, 41050) if index % 2 == 0 else (429, 99991400)
    caplog.set_level(logging.WARNING, logger=_READS_LOG)
    result = _call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD, 'count': 50})
    data = _ok(result)
    assert len(data['items']) == 50 and data['total'] == 560 and data['next_offset'] == 50
    contact = [call['path'].rsplit('/', 1)[1] for call in _business(feishu) if call['path'].startswith('/contact/')]
    assert contact == COLLEAGUES[:DocsReadLimits.NAME_LOOKUPS_MAX] and data['request_count'] == 1 + len(contact)
    reasons = {row['reason']: row for row in data['coverage']['reasons']}
    assert reasons['owner_names_truncated']['count'] == 19 - DocsReadLimits.NAME_LOOKUPS_MAX
    assert reasons['owner_names_partial']['provider_codes'] == {'41050': 5, '99991400': 5}
    assert len(_owner_warnings(caplog)) == 1
    assert sum(item.get('owner_is_self', False) for item in data['items']) == 3
    # 模型视图：大小有界、形状固定；每条要么有姓名（本人显示「本人」），要么留 owner_id，放不下的只计数。
    live, view = _live_view(result)
    assert len(live) <= DocsReadLimits.LIVE_VIEW_MAX_CHARS
    assert set(view) <= {'action', 'query', 'total', 'has_more', 'next_offset', 'items', 'coverage',
                         'omitted_items', 'omitted_note'}
    assert view['coverage'] == data['coverage'] and len(view['items']) + view.get('omitted_items', 0) == 50
    for item, row in zip(view['items'], data['items']):
        assert set(item) <= {'title', 'type', 'resource_id', 'url', 'owner_name', 'owner_id', 'updated_at'}
        assert ('owner_name' in item) != ('owner_id' in item)
        assert item.get('owner_name') == ('本人' if row['owner_id'] == actor else None)
    assert any(item.get('owner_name') == '本人' for item in view['items'])


@pytest.mark.parametrize('case', ['main_tui', 'user_a'])
def test_owner_scope_missing_is_unchanged_one_note_and_one_request(feishu, caplog, case):
    # 缺通讯录 scope 仍是原来的单条说明并立即停查（守卫：修复前后都应通过）。
    agent, _actor = _owner(feishu, case)
    _owner_corpus(feishu, COLLEAGUES[:2])
    feishu.server.errors[('GET', '/contact/v3/users/')] = (400, 99991679)
    caplog.set_level(logging.WARNING, logger=_READS_LOG)
    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}))
    assert [row['reason'] for row in data['coverage']['reasons']] == ['owner_names_scope_missing']
    assert data['coverage']['reasons'][0]['required_scopes'] == list(FEISHU_USER_SCOPES['resolve_user_names'])
    assert len([call for call in _business(feishu) if call['path'].startswith('/contact/')]) == 1
    assert _owner_warnings(caplog) == []


@pytest.mark.parametrize('case', ['user_a', 'main_p2p'])
def test_disabled_admin_binding_uses_plain_coverage(feishu, case):
    from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_owner_identity
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    agent, actor = _owner(feishu, case)
    bind_admin_channel_identity(agent.home_paths.root, 'feishu', actor)
    agent.config.admin_channel_identity_enabled = False
    base = SimpleNamespace(
        config=AgentConfig(gateway_per_user_owner_scoping=True, admin_channel_identity_enabled=False),
        home_paths=agent.home_paths,
    )
    dm = {'user_id': actor, 'metadata': {'channel': 'feishu', 'channel_chat_type': 'p2p'}}
    assert _resolve_request_owner_identity(base, dm) == OwnerIdentity.provider_user('feishu', actor)
    _owner_corpus(feishu, [COLLEAGUES[0]])
    feishu.server.errors[('GET', '/contact/v3/users/')] = (400, 41050)

    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}))
    partial = next(r for r in data['coverage']['reasons'] if r['reason'] == 'owner_names_partial')
    assert partial['message'] == '1 位所有者姓名暂不可见，已留空。'


def test_disabled_admin_binding_blocks_tui_personal_read(feishu):
    agent, _actor = _owner(feishu, 'main_tui')
    agent.config.admin_channel_identity_enabled = False
    _failed(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}),
            'PERSONAL_IDENTITY_UNAVAILABLE')
    assert feishu.server.calls == []


def test_ordinary_owner_with_stored_admin_binding_uses_plain_coverage(feishu):
    agent, actor = _owner(feishu, 'user_a')
    bind_admin_channel_identity(agent.home_paths.root, 'feishu', actor)
    assert agent.config.admin_channel_identity_enabled is True
    _owner_corpus(feishu, [COLLEAGUES[0]])
    feishu.server.errors[('GET', '/contact/v3/users/')] = (400, 41050)

    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}))
    partial = next(r for r in data['coverage']['reasons'] if r['reason'] == 'owner_names_partial')
    assert partial['message'] == '1 位所有者姓名暂不可见，已留空。'


# 函数用途: 统计且可拦截工具正文阶段（oauth 身份核验之后）对管理员绑定文件的读取。
def _hook_post_oauth_binding_reads(monkeypatch, on_read):
    from agent_py_agent.agent.user_space import admin_channel_identity as bindings

    orig_read = bindings.read_private_config_json
    orig_actor = oauth.oauth_actor
    orig_assert = oauth._assert_actor
    oauth_depth = [0]
    post_auth_reads = [0]

    def wrapped_actor(*args, **kwargs):
        oauth_depth[0] += 1
        try:
            return orig_actor(*args, **kwargs)
        finally:
            oauth_depth[0] -= 1

    def wrapped_assert(*args, **kwargs):
        oauth_depth[0] += 1
        try:
            return orig_assert(*args, **kwargs)
        finally:
            oauth_depth[0] -= 1

    def wrapped_read(*args, **kwargs):
        if oauth_depth[0] == 0:
            post_auth_reads[0] += 1
            return on_read(*args, **kwargs)
        return orig_read(*args, **kwargs)

    monkeypatch.setattr(oauth, 'oauth_actor', wrapped_actor)
    monkeypatch.setattr(oauth, '_assert_actor', wrapped_assert)
    monkeypatch.setattr(bindings, 'read_private_config_json', wrapped_read)
    return post_auth_reads


def test_document_read_survives_corrupt_admin_binding(feishu, monkeypatch):
    from agent_py_agent.agent.user_space import admin_channel_identity as bindings

    agent, _ = _owner(feishu, 'user_a')
    payload = {
        'schema': bindings.ADMIN_CHANNEL_IDENTITIES_SCHEMA,
        'identities': [{'channel': 'feishu', 'user_id': ADMIN, 'bound_at': 10**309}],
    }
    reads = [0]

    def corrupt_read(*_args, **_kwargs):
        reads[0] += 1
        return payload

    monkeypatch.setattr(bindings, 'read_private_config_json', corrupt_read)

    result = _call(agent, {'action': 'document_text', 'identity': 'user', 'resource_token': 'docxtok001'})
    assert result.ok
    assert reads[0] == 0


@pytest.mark.parametrize('case', ['main_tui', 'main_p2p', 'user_a'])
@pytest.mark.parametrize(
    ('params', 'contact_error'),
    [
        ({'action': 'document_text', 'identity': 'user', 'resource_token': 'docxtok001'}, None),
        ({'action': 'bitable_tables', 'identity': 'user', 'resource_token': 'bitabletok000'}, None),
        ({'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}, None),
        ({'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}, (400, 41012)),
    ],
)
def test_non_hint_reads_do_not_read_admin_binding(feishu, monkeypatch, case, params, contact_error):
    from agent_py_agent.agent.user_space import admin_channel_identity as bindings

    agent, _actor = _owner(feishu, case)
    if params['action'] == 'docs_search':
        _owner_corpus(feishu, [COLLEAGUES[0]])
        if contact_error is not None:
            feishu.server.errors[('GET', '/contact/v3/users/')] = contact_error
    payload = {
        'schema': bindings.ADMIN_CHANNEL_IDENTITIES_SCHEMA,
        'identities': [{'channel': 'feishu', 'user_id': ADMIN, 'bound_at': 10**309}],
    }
    post_auth_reads = _hook_post_oauth_binding_reads(monkeypatch, lambda *_a, **_kw: payload)

    data = _ok(_call(agent, params))
    assert data['action'] == params['action']
    assert post_auth_reads[0] == 0


@pytest.mark.parametrize('case', ['main_tui', 'main_p2p'])
@pytest.mark.parametrize('corruption', ['overflow', 'corrupt_json', 'io_error'])
def test_corrupt_admin_binding_during_contact_range_denial_warns_and_falls_back(
    feishu, monkeypatch, caplog, case, corruption,
):
    from agent_py_agent.agent.user_space import admin_channel_identity as bindings
    from agent_py_agent.agent.user_space.admin_password import AdminPasswordError

    agent, _actor = _owner(feishu, case)
    _owner_corpus(feishu, [COLLEAGUES[0]])
    feishu.server.errors[('GET', '/contact/v3/users/')] = (400, 41050)

    def broken_read(*_args, **_kwargs):
        if corruption == 'overflow':
            return {
                'schema': bindings.ADMIN_CHANNEL_IDENTITIES_SCHEMA,
                'identities': [{'channel': 'feishu', 'user_id': ADMIN, 'bound_at': 10**309}],
            }
        if corruption == 'corrupt_json':
            raise AdminPasswordError('corrupt binding json')
        raise OSError('synthetic binding read failure')

    post_auth_reads = _hook_post_oauth_binding_reads(monkeypatch, broken_read)
    caplog.set_level(logging.WARNING, logger=_READS_LOG)

    data = _ok(_call(agent, {'action': 'docs_search', 'identity': 'user', 'search_key': KEYWORD}))
    partial = next(r for r in data['coverage']['reasons'] if r['reason'] == 'owner_names_partial')
    assert partial['message'] == '1 位所有者姓名暂不可见，已留空。'
    assert post_auth_reads[0] == 1
    warnings = _owner_warnings(caplog)
    admin_warnings = [msg for msg in warnings if 'admin binding' in msg]
    assert len(admin_warnings) == 1
    assert 'ou_' not in admin_warnings[0] and ADMIN not in admin_warnings[0]
    assert not any(secret in admin_warnings[0] for secret in TOKENS.values())
