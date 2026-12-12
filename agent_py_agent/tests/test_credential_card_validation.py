"""凭据表单错误、卡片类型及原输入重试合同；只用临时owner和合成运输。"""
import http.client
import io
import json
import time
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from agent_py_agent.agent.adapter import private_controls as controls
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation.input_dependencies import (
    arm_input_dependency,
    input_dependency_path,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import task_credentials as tc
from agent_py_agent.tests.test_credential_callback_replay import _card


def post(server, row, body, *, actor=None, credential=True):
    connection = http.client.HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=3)
    headers = {
        "Content-Type": "application/json",
        "X-Channel": "feishu",
        "X-User-Id": actor or row["actor_id"],
    }
    if credential:
        headers["X-Gateway-Token"] = server._local_client_credential
    try:
        connection.request("POST", "/client/private-interaction", json.dumps(body), headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


# LLM: 只复用原签名/任务/输入和回环HTTP，不替换授权或保存函数。
# 函数用途: 在临时目录准备缺目标的原卡，并关闭每次临时监听器。
@contextmanager
def validation_case(tmp_path, monkeypatch, kind='user'):
    # LLM: 只在原卡request入口重发无目标版本，原签名、代次和输入退休继续由产品完成。
    # 函数用途: 给临时HTTP执行链生成同一可改正表单。
    def missing_target_card(root, owner_kind):
        agent, _path, old, _body = _card(root, owner_kind, url='')
        ref, _ = tc.request_credential_card(agent, options=tc.CredentialCardOptions(
            refresh_ref=old['credential_ref'], access_scope='task'), call_id='validation')
        path = tc.credential_path(agent.home_paths.owner_home_dir, ref)
        row = json.loads(path.read_text())
        body = {key: row[key] for key in ('reference', 'message_id', 'chat_id')}
        body.update(decision='submit', fields={'username':'synthetic-user', 'secret':'synthetic-secret',
                                             'target_url':'https://example.invalid/path'})
        if owner_kind == 'group':
            body['submitter'] = {'actor_id':row['actor_id'], 'chat_id':row['chat_id'], 'current_group_member':True}
        return agent, path, row, body

    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home'))
    agent, path, row, body = missing_target_card(tmp_path, kind)
    agent.config.feishu_session_lock_enabled = False
    arm_input_dependency(agent, row['input_id'])
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / 'gateway'),
                              params=GatewayHTTPServerParams(agent=agent))
    try:
        server.start()
        yield agent, path, row, body, server
    finally:
        server.stop()


@pytest.mark.parametrize('fault', ['missing', 'extra', 'empty', 'newline', 'too_long', 'bad_url', 'bad_port'])
def test_invalid_form_is_safe_correctable_and_does_not_consume_original_card(tmp_path, monkeypatch, fault):
    with validation_case(tmp_path, monkeypatch) as (agent, path, row, body, server):
        valid = dict(body['fields'])
        if fault == 'missing':
            del body['fields']['secret']
        elif fault == 'extra':
            body['fields']['unexpected'] = 'synthetic-untrusted'
        else:
            key, value = {'empty':('secret',''), 'newline':('secret','a\nb'),
                          'too_long':('secret','x'*8193), 'bad_url':('target_url','1'),
                          'bad_port':('target_url','https://example.invalid:bad')}[fault]
            body['fields'][key] = value
        before = path.read_bytes()
        status, result = post(server, row, body)
        assert path.read_bytes() == before
        assert json.loads(input_dependency_path(agent, row['input_id']).read_text())['status'] == 'pending'
        assert not agent.conversation_store.wakes.pending()
        # 先证明原卡可改正成功一次，再核错误分类，避免首个红遮住重试事实。
        body['fields'] = valid
        assert post(server, row, body)[1]['ok'] is True
        assert len(agent.conversation_store.wakes.pending()) == 1
        assert post(server, row, body)[1]['ok'] is True
        assert len(agent.conversation_store.wakes.pending()) == 1
        assert 'synthetic-secret' not in path.read_text()
        assert status == 400
        assert result['error_code'] == 'CREDENTIAL_FORM_INVALID'
        assert result['error_stage'] == 'form'
        assert 'synthetic' not in json.dumps(result)


def test_username_is_text_secret_is_password_and_card_never_prefills():
    row = {'fields':[{'name':'username','label':'账号'}, {'name':'secret','label':'密码'}],
           'authentication':'collected', 'origin':'', 'reference':'synthetic', 'job_id':''}
    inputs = [item for item in tc.credential_card(row)['elements'][1]['elements'] if item['tag']=='input']
    assert len({item['name'] for item in inputs}) == len(inputs)
    assert all('default_value' not in item for item in inputs)
    by_name = {item['name']: item for item in inputs}
    assert by_name['secret']['input_type'] == 'password'
    assert by_name['username'].get('input_type', 'text') == 'text'


def test_custom_fields_do_not_collide_with_form_or_submit_names():
    row = {'fields':[{'name':name, 'label':'自定义'} for name in ('secret','credentials','submit')],
           'authentication':'signature', 'origin':'', 'reference':'synthetic', 'job_id':''}
    form = tc.credential_card(row)['elements'][1]
    names = [form['name'], *[item['name'] for item in form['elements']]]
    assert len(set(names)) == len(names)


@pytest.mark.parametrize('fault', ['actor', 'reference', 'message', 'group_member', 'generation', 'owner', 'expiry'])
def test_original_authority_rejection_precedes_form_parser(tmp_path, monkeypatch, fault):
    from agent_py_agent.agent.user_space import task_credential_forms

    with validation_case(tmp_path, monkeypatch, kind='group' if fault=='group_member' else 'user') as (
        agent, path, row, body, server
    ):
        def forbidden(*_args):
            pytest.fail('原身份未过不能读取表单')
        monkeypatch.setattr(task_credential_forms, 'credential_submission_values', forbidden)
        before = path.read_bytes()
        kwargs = {}
        if fault == 'actor':
            kwargs['actor'] = 'ou_other'
        elif fault == 'reference':
            body['reference'] += 'invalid'
        elif fault == 'message':
            body['message_id'] = 'wrong'
        elif fault == 'group_member':
            body['submitter']['current_group_member'] = False
        else:
            import base64
            import time

            from agent_py_agent.agent.user_space.interaction_refs import sign_interaction_reference

            encoded = body['reference'].split('.')[1]
            payload = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
            if fault == 'generation':
                payload['generation'] += 1
            elif fault == 'owner':
                payload['owner'] = {**payload['owner'], 'owner_id':'ou_other'}
            else:
                payload['expires_at'] = time.time() - 1
            body['reference'] = sign_interaction_reference(agent.home_paths.owner_home_dir, payload)
        assert post(server, row, body, **kwargs)[0] == 403
        assert path.read_bytes() == before
        assert not agent.conversation_store.wakes.pending()


def test_saved_original_card_never_parses_new_fields_or_repeats_wake(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import task_credential_forms

    with validation_case(tmp_path, monkeypatch) as (agent, path, row, body, server):
        assert post(server, row, body)[1]['ok'] is True
        before = path.read_bytes()
        def forbidden(*_args):
            pytest.fail('已处理卡不能再次读取表单')
        monkeypatch.setattr(task_credential_forms, 'credential_submission_values', forbidden)
        body['fields'] = {'secret':'synthetic-must-ignore'}
        assert post(server, row, body)[1]['ok'] is True
        assert path.read_bytes() == before
        assert len(agent.conversation_store.wakes.pending()) == 1
        body['decision'] = 'cancel'
        assert post(server, row, body)[1]['error_code'] == 'IM_INTERACTION_ALREADY_HANDLED'
        assert path.read_bytes() == before


def test_adapter_preserves_fixed_form_error_and_keeps_original_card(tmp_path, monkeypatch):
    import io
    from types import SimpleNamespace
    from urllib.error import HTTPError

    from agent_py_agent.agent.adapter import private_controls

    adapter = SimpleNamespace(my_agent_home=str(tmp_path), _gateway_port=1,
                              _gateway_auth_token='synthetic-host-token')
    # LLM: 只替代末端认证HTTP传输，响应故意带恶意任意文本；产品只能投影固定码、阶段和文案。
    # 函数用途: 模拟新表单400，确保字段和服务器任意message不会进入toast。
    def invalid_response(*_args, **_kwargs):
        raw = json.dumps({'ok':False, 'error_code':'CREDENTIAL_FORM_INVALID', 'error_stage':'form',
                          'error_field':'target_url', 'message':'synthetic-untrusted-secret'}).encode()
        raise HTTPError('http://127.0.0.1/', 400, 'synthetic', {}, io.BytesIO(raw))
    monkeypatch.setattr(private_controls, 'open_authenticated_request', invalid_response)
    result = private_controls.tool_approval_card_action(adapter, {
        'value':{'kind':'my_agent_task_credential', 'reference':'synthetic', 'decision':'submit'},
        'operator_open_id':'ou_synthetic', 'message_id':'om_synthetic', 'chat_id':'oc_synthetic',
        'form_value':{'secret':'synthetic-input-secret'},
    })
    assert 'card' not in result
    assert 'synthetic' not in json.dumps(result)
    assert 'CREDENTIAL_FORM_INVALID/form' in result['toast']['content']
    assert '原卡' in result['toast']['content']


def test_adapter_original_http_round_trip_preserves_editable_form_then_saves_once(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.adapter import private_controls

    with validation_case(tmp_path, monkeypatch) as (agent, path, row, body, server):
        adapter = SimpleNamespace(my_agent_home=str(agent.home_paths.root),
            _gateway_port=server.server.server_address[1], _gateway_auth_token=server._local_client_credential)
        norm = {'value':{'kind':'my_agent_task_credential', 'reference':row['reference'], 'decision':'submit'},
                'operator_open_id':row['actor_id'], 'message_id':row['message_id'], 'chat_id':row['chat_id'],
                'form_value':{**body['fields'], 'target_url':'1'}}
        before = path.read_bytes()
        invalid = private_controls.tool_approval_card_action(adapter, norm)
        assert 'CREDENTIAL_FORM_INVALID/form' in invalid['toast']['content']
        assert 'card' not in invalid and path.read_bytes() == before
        assert not agent.conversation_store.wakes.pending()
        norm['form_value'] = body['fields']
        ready = private_controls.tool_approval_card_action(adapter, norm)
        assert ready['toast']['type'] == 'success' and 'card' in ready
        assert 'synthetic-secret' not in json.dumps(ready)
        assert len(agent.conversation_store.wakes.pending()) == 1


def test_form_error_only_wraps_new_target_and_has_fixed_safe_metadata():
    from agent_py_agent.agent.user_space.task_credential_forms import (
        CredentialFormValidationError,
        credential_submission_values,
    )
    row = {'fields':[{'name':'secret'}], 'origin':''}
    with pytest.raises(CredentialFormValidationError) as captured:
        credential_submission_values(row, {'secret':'synthetic', 'target_url':'1'}, tc.credential_origin)
    assert captured.value.field == 'target_url'
    assert captured.value.code == 'CREDENTIAL_FORM_INVALID'
    assert captured.value.__suppress_context__ is True
    assert 'synthetic' not in str(captured.value)
    row['origin'] = '1'
    with pytest.raises(ValueError) as existing:
        credential_submission_values(row, {'secret':'synthetic'}, tc.credential_origin)
    assert type(existing.value) is ValueError


@pytest.mark.parametrize('code', [[], {}, None, 7, 'CREDENTIAL_FORM_INVALID'])
@pytest.mark.parametrize('message', [[], {}, None])
def test_http_error_body_type_does_not_escape_fixed_projection(tmp_path, monkeypatch, code, message):
    adapter = SimpleNamespace(my_agent_home=str(tmp_path), _gateway_port=1,
                              _gateway_auth_token='synthetic-host-token')
    def response(*_args, **_kwargs):
        raw = json.dumps({'error_code':code, 'message':message}).encode()
        raise HTTPError('http://127.0.0.1/', 400, 'synthetic', {}, io.BytesIO(raw))
    monkeypatch.setattr(controls, 'open_authenticated_request', response)
    result = controls._submit_control_request(adapter, 'ou_synthetic', {'decision':'submit'})
    expected = ('CREDENTIAL_FORM_INVALID', 'form') if code == 'CREDENTIAL_FORM_INVALID' else ('IM_CONTROL_TRANSPORT_UNAVAILABLE', 'http')
    assert result == {'ok':False, 'error_code':expected[0], 'error_stage':expected[1]}


def test_existing_only_runtime_missing_does_not_create_or_initialize(tmp_path, monkeypatch):
    import sqlite3

    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import RuntimeSchemaMixin

    monkeypatch.setattr(
        RuntimeSchemaMixin,
        "_init_runtime_schema",
        lambda _self: pytest.fail("existing-only不能初始化"),
    )
    path = tmp_path / "missing" / "runtime.db"
    repo = RuntimeRepository(path, existing_only=True)
    with pytest.raises(sqlite3.OperationalError):
        repo.upsert_wake(root_task_id="original", next_due_at=1)
    assert not path.parent.exists()

def test_session_lock_read_only_is_original_status_without_schema_or_write(tmp_path, monkeypatch):
    import sqlite3

    from agent_py_agent.agent.session_lock.service import UnlockService
    from agent_py_agent.agent.session_lock.store import SessionLockStore

    path = tmp_path / "locks" / "lock.db"
    original = SessionLockStore(path)
    UnlockService(original).set_password("actor", "Synthetic-Private-Password-123")
    monkeypatch.setattr(SessionLockStore, "_init", lambda _self: pytest.fail("只读不能迁移"))
    readonly = SessionLockStore(path, read_only=True)
    assert UnlockService(readonly).status("actor").locked is False
    with pytest.raises(sqlite3.OperationalError):
        readonly.record_activity("another")
    missing = SessionLockStore(tmp_path / "missing" / "none.db", read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        missing.has_password("actor")
    assert not (tmp_path / "missing").exists()


def test_existing_only_does_not_inherit_normal_cached_sql_budget(tmp_path):
    import sqlite3

    from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    path = tmp_path / "owner" / "runtime.db"
    normal = RuntimeRepository(path)
    existing = RuntimeRepository(path, existing_only=True)
    with sqlite_connection_scope(True):
        with normal._runtime_connection() as connection:
            assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        with existing._runtime_connection() as connection:
            assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 0
        with normal._runtime_connection() as connection:
            assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        writer = sqlite3.connect(path, timeout=0)
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        try:
            with pytest.raises(sqlite3.OperationalError):
                existing.upsert_wake(root_task_id="same-original", next_due_at=1)
            assert time.monotonic() - started < 1
        finally:
            writer.rollback()
            writer.close()

@pytest.mark.parametrize("held", ["signal", "paired_observation"])
def test_nonblocking_paired_install_preserves_prepared_and_replays_original_pair(tmp_path, held):
    from agent_py_agent.agent.conversation import store_wake_publication as publication
    from agent_py_agent.agent.conversation.store_observations import observation_from_request
    from agent_py_agent.agent.conversation.store_wakes import _wake_signal
    from agent_py_agent.tests.test_wake_publication_recovery import _fixture, _signal_ids

    store, observation_request, request = _fixture(tmp_path)
    observation, current = observation_from_request(request["thread_id"], observation_request)
    signal = _wake_signal(request["thread_id"], current, {**request, "observation": observation})
    anchor = (
        store.storage.wake_signal_path(signal)
        if held == "signal"
        else store.storage.observation_path(signal.thread_id)
    )
    with locked_json_path(anchor):
        with pytest.raises(BlockingIOError):
            publication.publish_deduped(
                store.storage, signal, observation=observation, retain_handled=True, blocking=False
            )
    receipt_path = store.storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key)
    frozen = json.loads(receipt_path.read_text())
    assert frozen["phase"] == "prepared"
    installed_ids = _signal_ids(store)
    original, recovered = publication.publish_deduped(
        store.storage, signal, observation=observation, retain_handled=True, blocking=False
    )
    assert original.observation_id == observation.observation_id
    assert recovered.wake_signal_id == signal.wake_signal_id
    assert original.summary == observation.summary
    assert _signal_ids(store) == {signal.wake_signal_id} and installed_ids <= _signal_ids(store)
    assert len(store.observations.recent(signal.thread_id, limit=0)) == 1
    assert (
        publication.publication_receipt(store.storage, signal.thread_id, signal.dedupe_key)
        == "pending"
    )
