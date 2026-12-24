"""单进程回环 Gateway 的会话身份、只读存储与分页。"""
import hashlib
import http.client
import json
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.native_history import canonical_native_messages_envelope
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import client_service
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent


# LLM: 此载体仅保存测试实际构造的原对象；不作宿主或权限替身，测试不得给它补Agent接口。
# 类用途: 在临时HTTP测试里传递真实 Gateway 和预先写好的会话。
@dataclass
class HistoryCase:
    server: GatewayHTTPServer
    config: AgentConfig
    stores: dict
    threads: dict
    home: Path


# LLM: 快照只读测试根的名称、原字节和mtime，不读用户home；能发现读入口补目录、索引或重写账本。
# 函数用途: 为无副作用断言记录本次临时owner树。
def snapshot(root):
    return {str(p.relative_to(root)): (p.is_dir(), None if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest(),
                                     p.stat().st_mtime_ns)
            for p in root.rglob('*')}


# LLM: 会话由原Store写者在启动监听前准备，媒体只用canonical native IR，不读取图片或调用供应商。
# 函数用途: 为每个owner/actor生成可分页的真实用户、过程和final记录。
def seed(config, base_home, owner, actor, conversation):
    scoped = home_paths_with_owner(base_home, resolve_owner_home(base_home.root, owner))
    selected = config if owner == OwnerIdentity.local_main() else replace(config, conversation_workspace='')
    root = resolve_runtime_paths_for_agent(selected, scoped.owner_home_dir, scoped).paths['conversation_workspace']
    store = ConversationStore(root)
    thread = store.threads.get_or_create({'canonical_user_id': actor, 'channel': 'local',
        'channel_conversation_id': conversation, 'channel_user_id': actor})
    for turn in range(8):
        request_id = f'{actor}-turn-{turn}'
        store.messages.append({'thread_id': thread.thread_id, 'role': 'user', 'content': f'{actor}问题{turn}',
                               'metadata': {'gateway_request_id': request_id}})
        store.messages.append({'thread_id': thread.thread_id, 'role': 'assistant', 'content': '过程说明',
                               'metadata': {'gateway_request_id': request_id, 'assistant_part_id': 'commentary:1'}})
        native = canonical_native_messages_envelope([
            {'role': 'user', 'content': [{'type': 'text', 'text': f'{actor}问题{turn}'},
                {'type': 'image', 'source': {'type': 'local_file', 'path': str(base_home.root/'fixture.png'),
                  'name': 'fixture.png', 'mime_type': 'image/png', 'sha256': 'a'*64}}]},
            {'role': 'assistant', 'content': [{'type': 'text', 'text': f'{actor}回答{turn}'}]},
        ])
        store.messages.append({'thread_id': thread.thread_id, 'role': 'assistant', 'content': f'{actor}回答{turn}',
            'metadata': {'gateway_request_id': request_id, 'assistant_part_id': 'final',
                         'canonical_native_messages': native}})
    return store, thread


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = (tmp_path/'home').resolve()
    monkeypatch.setenv('MY_AGENT_HOME', str(root))
    assert root != (Path.home()/'.my-agent').resolve()
    config = AgentConfig(my_agent_home=str(root), gateway_per_user_owner_scoping=True,
                         conversation_workspace=str(tmp_path/'main-conversations'),
                         enable_plugins=False, enable_subagents=False, model_backend='echo')
    base = home_paths(root)
    stores, threads = {}, {}
    for actor in ('alice', 'bob'):
        stores[actor], threads[actor] = seed(config, base, OwnerIdentity.provider_user('local', actor), actor, 'shared-name')
        stores['group-'+actor], threads['group-'+actor] = seed(config, base, OwnerIdentity.provider_group('local', 'group-1'), actor, 'group-1')
    stores['main'], threads['main'] = seed(config, base, OwnerIdentity.local_main(), 'local-agent', 'main-session')
    agent = SimpleAgent(config, tmp_path / 'workspace')
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    try:
        server.start()
        kept_files.close_connections()
        yield HistoryCase(server, config, stores, threads, root)
    finally:
        server.stop()


# LLM: 使用原server刚准备的临时G1凭据，保真实重复HTTP头；不mock middleware或正文中的身份字段。
# 函数用途: 发送一条原HTTP请求，返回完整安全JSON，额外头可用于歧义负例。
def post(case, body=None, *, actor='alice', path='/client/history', credential=True, headers=(), timeout=3):
    connection = http.client.HTTPConnection('127.0.0.1', case.server.server.server_address[1], timeout=timeout)
    raw = json.dumps(body if body is not None else {'conversation_id': 'shared-name', 'limit': 2}).encode()
    try:
        connection.putrequest('POST', path)
        connection.putheader('Content-Type', 'application/json')
        connection.putheader('Content-Length', str(len(raw)))
        if credential:
            connection.putheader('X-Gateway-Token', case.server._local_client_credential)
        connection.putheader('X-User-Id', actor)
        connection.putheader('X-Channel', 'local')
        for name, value in headers:
            connection.putheader(name, value)
        connection.endheaders(raw)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def test_cold_owner_history_observes_only_original_records(case, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("历史读取期间创建了新业务 Agent")

    monkeypatch.setattr(SimpleAgent, "__init__", forbidden)
    before = snapshot(case.home)
    status, result = post(case)
    assert status == 200 and result['ok'] is True, result
    assert result['thread_id'] == case.threads['alice'].thread_id
    assert [turn['assistant_message'] for turn in result['turns']] == ['alice回答6', 'alice回答7']
    assert all('bob' not in str(event) for event in result['display_events'])
    assert any('fixture.png' in str(event) for event in result['display_events'])
    assert snapshot(case.home) == before


@pytest.mark.parametrize('actor', ['alice', 'bob', 'local-agent'])
def test_direct_history_store_matches_gateway_http(case, actor):
    key, conversation = ('main', 'main-session') if actor == 'local-agent' else (actor, 'shared-name')
    expected = client_service.read_gateway_client_history_from_store(
        case.stores[key], scope=GatewayControlScope(actor, 'local', conversation), max_turns=2
    ).to_dict()
    before = snapshot(case.home)
    status, result = post(case, {'conversation_id': conversation, 'limit': 2}, actor=actor)
    assert status == 200 and result == json.loads(json.dumps(expected))
    assert any('fixture.png' in str(event) for event in result['display_events'])
    assert snapshot(case.home) == before


def test_group_history_keeps_exact_authenticated_actor_and_original_media(case):
    for actor in ('alice', 'bob'):
        body = {'conversation_id': 'group-1', 'user_id': 'other', 'channel': 'chat',
                'metadata': {'user_id': 'other', 'channel': 'chat', 'channel_chat_type': 'group', 'channel_chat_id': 'group-1'}}
        scope = GatewayControlScope(actor, 'local', 'group-1', metadata=body['metadata'])
        expected = client_service.read_gateway_client_history_from_store(
            case.stores['group-'+actor], scope=scope, max_turns=2).to_dict()
        before = snapshot(case.home)
        status, result = post(case, {**body, 'limit': 2}, actor=actor)
        assert status == 200 and result == json.loads(json.dumps(expected))
        assert any('fixture.png' in str(event) for event in result['display_events'])
        assert snapshot(case.home) == before
        assert result['thread_id'] == case.threads['group-'+actor].thread_id
        assert all(turn['user_message'].startswith(actor) for turn in result['turns'])


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'cursor_bool', 'cursor_negative', 'cursor_string'])
def test_original_credential_identity_and_cursor_rejections_precede_store(case, monkeypatch, fault):
    def forbidden(*_args, **_kwargs):
        raise AssertionError('拒绝的请求不得打开历史Store')
    monkeypatch.setattr(ConversationStore, '__init__', forbidden)
    body = {'conversation_id': 'shared-name'}
    if fault.startswith('cursor_'):
        body['before_message_cursor'] = {'cursor_bool': True, 'cursor_negative': -1, 'cursor_string': '1'}[fault]
    before = snapshot(case.home)
    status, result = post(case, body, credential=fault != 'missing',
                          headers=(('X-User-Id', 'bob'),) if fault == 'duplicate' else ())
    assert status == (403 if fault in {'missing', 'duplicate'} else 400), result
    assert snapshot(case.home) == before


@pytest.mark.parametrize('fault', ['missing_owner', 'missing_thread', 'corrupt_binding', 'corrupt_thread', 'corrupt_messages', 'bad_offset'])
def test_missing_is_empty_and_unreadable_history_remains_explicit_error(case, fault):
    actor, body = 'alice', {'conversation_id': 'shared-name'}
    store, thread = case.stores['alice'], case.threads['alice']
    if fault == 'missing_owner':
        actor = 'never-seen'
    elif fault == 'missing_thread':
        body['conversation_id'] = 'never-seen'
    elif fault == 'corrupt_binding':
        from agent_py_agent.tests.kept_helpers import put_kept

        put_kept(store.storage.bindings_path, 'broken')
        kept_files.close_connections()
    elif fault == 'corrupt_thread':
        from agent_py_agent.tests.kept_helpers import put_kept

        put_kept(store.storage.thread_path(thread.thread_id), 'broken')
        kept_files.close_connections()
    elif fault == 'corrupt_messages':
        with store.storage.message_path(thread.thread_id).open('ab') as handle:
            handle.write(b'broken\n')
    else:
        body['before_message_cursor'] = 1
    before = snapshot(case.home)
    status, result = post(case, body, actor=actor)
    assert status == 200
    if fault in {'missing_owner', 'missing_thread'}:
        assert result['ok'] and not result['thread_id'] and not result['load_errors']
    else:
        assert result['ok'] is False and len(result['load_errors']) == 1
        assert not result['turns'] and not result['display_events']
    assert snapshot(case.home) == before


def test_authenticated_memory_search_reads_only_current_owner(case):
    from agent_py_agent.agent.memory_store.jsonl import MemoryRecord

    paths = {}
    roots = {}
    for actor in ("alice", "bob"):
        scoped = home_paths_with_owner(home_paths(case.home), resolve_owner_home(
            case.home, OwnerIdentity.provider_user("local", actor)
        ))
        roots[actor] = scoped.owner_home_dir
        paths[actor] = resolve_runtime_paths_for_agent(
            replace(case.config, conversation_workspace=""), scoped.owner_home_dir, scoped
        ).paths["memory_path"]
        paths[actor].parent.mkdir(parents=True, exist_ok=True)
        paths[actor].write_text(MemoryRecord(
            "user", f"sharedfact owner {actor}", entry_id=f"{actor}-only"
        ).to_json() + "\n", encoding="utf-8")
    foreign_before = snapshot(roots["bob"])
    for actor in ("alice", "bob"):
        status, result = post(case, {"conversation_id": "shared-name", "operation": "search",
            "query": "sharedfact", "user_id": "forged-foreign", "limit": 5},
            actor=actor, path="/client/memory", timeout=30)
        assert status == 200 and result["ok"] is True and result["error_code"] == "", result
        assert [record["entry_id"] for record in result["records"]] == [f"{actor}-only"]
        assert [record["content"] for record in result["records"]] == [f"sharedfact owner {actor}"]
        if actor == "alice":
            assert snapshot(roots["bob"]) == foreign_before


def test_missing_conversation_keeps_original_default_empty_page(case):
    before = snapshot(case.home)
    status, result = post(case, {})
    assert status == 200 and result['ok'] and not result['thread_id']
    assert snapshot(case.home) == before


def test_history_keeps_read_oserror_explicit_and_does_not_echo_path(case, monkeypatch):
    from agent_py_agent.agent.conversation.store_threads import ThreadStore

    def unreadable(*_args, **_kwargs):
        raise PermissionError('/synthetic/private/unreadable')
    monkeypatch.setattr(ThreadStore, 'resolve_report', unreadable)
    before = snapshot(case.home)
    status, result = post(case)
    assert status == 200 and result['ok'] is False
    assert result['load_errors'] == [{'error_code': 'CLIENT_HISTORY_LOAD_FAILED', 'error_type': 'PermissionError'}]
    assert 'synthetic' not in json.dumps(result) and snapshot(case.home) == before


def test_backward_pages_keep_exact_original_cursors_and_all_display_groups(case):
    before, found = None, []
    baseline = snapshot(case.home)
    while True:
        body = {'conversation_id': 'shared-name', 'limit': 2}
        if before is not None:
            body['before_message_cursor'] = before
        status, result = post(case, body)
        assert status == 200 and result['ok']
        assert result['message_cursor'] == (before if before is not None else case.stores['alice'].storage.message_path(case.threads['alice'].thread_id).stat().st_size)
        found[:0] = [event['payload']['text'] for event in result['display_events'] if event['kind'] == 'user_message']
        if not result['has_older']:
            break
        assert result['before_message_cursor'] > 0
        assert before is None or result['before_message_cursor'] < before
        before = result['before_message_cursor']
    complete = client_service.read_gateway_client_history_from_store(
        case.stores['alice'], scope=GatewayControlScope('alice', 'local', 'shared-name'), max_turns=200).to_dict()
    assert found == [event['payload']['text'] for event in complete['display_events'] if event['kind'] == 'user_message']
    assert len(found) == len(set(found)) == 8
    assert all(f'alice问题{turn}' in found[turn] for turn in range(8))
    status, result = post(case, {'conversation_id': 'shared-name', 'before_message_cursor': 0})
    assert status == 200 and result['ok'] and result['message_cursor'] == result['before_message_cursor'] == 0
    assert not result['display_events'] and snapshot(case.home) == baseline


def test_original_owner_wrapper_reuses_loaded_store_foreign_path_and_model_default(case):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.owner_conversation_store import owner_conversation_store

    base_home = home_paths(case.home)
    base = SimpleNamespace(config=case.config, home_paths=base_home, conversation_store=case.stores['main'],
        runtime_path_resolution=resolve_runtime_paths_for_agent(case.config, base_home.owner_home_dir, base_home))
    assert owner_conversation_store(base, base_home, initialize=False) is case.stores['main']
    foreign = home_paths_with_owner(base_home, resolve_owner_home(case.home, OwnerIdentity.provider_user('local', 'alice')))
    before = snapshot(case.home)
    selected = owner_conversation_store(base, foreign, initialize=False)
    assert selected.storage.root == case.stores['alice'].storage.root
    assert callable(selected.threads.model_default)
    assert selected.threads.model_default() == 'default'
    assert snapshot(case.home) == before
