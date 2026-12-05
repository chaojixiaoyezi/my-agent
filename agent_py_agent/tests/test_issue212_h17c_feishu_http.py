"""Issue #212 H17C-02..06：飞书冻结 owner 断言、跨渠道读取、超长附件名、封存索引忙与群聊名册 owner；正文仅为合成数据。"""
from __future__ import annotations

import errno
import http.client
import json
import os
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.adapter.delivery import GatewayReplyQuarantineError, PendingGatewayReply
from agent_py_agent.agent.adapter.feishu_media import safe_media_filename
from agent_py_agent.agent.adapter.manager import (
    ChannelManager,
    GatewayAskSubmission,
    _GatewayReplyPollClient,
    _inbound_media_destination,
    configure_gateway_client,
)
from agent_py_agent.agent.adapter.protocol import IncomingMessage
from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.common.nofollow_fs import write_bytes_atomic_beneath
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import owner_retention as archive
from agent_py_agent.agent.gateway_parts.business_api import native_business_context
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.local_client_token import ensure_local_client_credential
from agent_py_agent.agent.gateway_parts.paths import gateway_paths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_owner_binding import (
    REQUEST_OWNER_KEY,
    bind_request_owner,
)
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_adapter_manager import DummyAdapter
from agent_py_agent.tests.test_gateway_conversation_control import _free_port

pytestmark = pytest.mark.usefixtures("gateway_client_credential")


def _host(tmp_path: Path, **overrides) -> SimpleAgent:
    options = dict(model_backend='echo', my_agent_home=str(tmp_path / 'home'), enable_plugins=False,
                   gateway_per_user_owner_scoping=True, admin_channel_identity_enabled=True)
    options.update(overrides)
    config = AgentConfig(**options)
    agent = SimpleAgent(config, resolve_owner_home(tmp_path / 'home', OwnerIdentity.local_main()).home_dir)
    ensure_local_client_credential(agent.home_paths.root)
    return agent


@contextmanager
def _gateway(host: SimpleAgent):
    paths = gateway_paths(host)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(_free_port(), paths, params=GatewayHTTPServerParams(
        agent=host, auth_middleware=AuthMiddleware(AuthManager(admin_user_id='admin', auth_enabled=True))))
    server.start()
    try:
        yield server, paths
    finally:
        server.stop()


def _channel_manager(host: SimpleAgent, port: int, state_dir: Path) -> tuple[ChannelManager, DummyAdapter]:
    manager = ChannelManager(gateway_port=port, delivery_state_dir=state_dir)
    configure_gateway_client(manager, host)
    adapter = DummyAdapter()
    adapter.adapter_name = 'feishu'
    manager.register_adapter(adapter)
    return manager, adapter


def _feishu_message(user: str, chat: str, kind: str, message_id: str, content: str = '合成问候') -> IncomingMessage:
    return IncomingMessage(channel='feishu', user_id=user, content=content, message_id=message_id,
                           conversation_id=chat, metadata={'feishu_chat_type': kind, 'feishu_chat_id': chat})


def _drain(manager: ChannelManager) -> None:
    worker = manager._delivery_worker
    for record in worker.store.due(time.time()):
        worker._process_record(record, time.time())


def _record(manager: ChannelManager, message_id: str):
    return next(row for row in manager._delivery_worker.store.records() if row.provider_message_id == message_id)


# ---------------------------------------------------------------- H17C-02


def test_h17c02_feishu_ask_carries_frozen_owner_into_gateway_input_receipt(tmp_path):
    host = _host(tmp_path)
    with _gateway(host) as (server, paths):
        manager, _adapter = _channel_manager(host, server.port, tmp_path / 'delivery')
        cases = [('ou_one', 'oc_private', 'p2p', OwnerIdentity.provider_user('feishu', 'ou_one')),
                 ('ou_two', 'oc_team', 'group', OwnerIdentity.provider_group('feishu', 'oc_team'))]
        for user, chat, kind, _expected in cases:
            assert manager.route_message(_feishu_message(user, chat, kind, 'om_' + user))
        _drain(manager)
        for user, _chat, _kind, expected in cases:
            record = _record(manager, 'om_' + user)
            assert record.metadata[REQUEST_OWNER_KEY] == asdict(expected)
            # Gateway 请求体里带着入站登记时冻结的 owner 断言，而不是交给 Gateway 在提交时重新裁决。
            assert record.gateway_payload['metadata'][REQUEST_OWNER_KEY] == asdict(expected)
            row = json.loads((paths.inbox / f"{record.submission['request_id']}.json").read_text())
            assert row[REQUEST_OWNER_KEY] == asdict(expected)
            assert row['metadata'][REQUEST_OWNER_KEY] == asdict(expected)
            assert row['owner_id'] == resolve_owner_home(host.home_paths.root, expected).owner_id


def test_h17c02_owner_change_after_ingress_is_refused_not_rerouted_or_wedged(tmp_path):
    host = _host(tmp_path)
    with _gateway(host) as (server, paths):
        manager, adapter = _channel_manager(host, server.port, tmp_path / 'delivery')
        assert manager.route_message(_feishu_message('ou_one', 'oc_private', 'p2p', 'om_frozen'))
        assert _record(manager, 'om_frozen').metadata[REQUEST_OWNER_KEY] == asdict(
            OwnerIdentity.provider_user('feishu', 'ou_one'))
        # 登记后、提交前该私聊绑定为管理员：Gateway 当前裁决变成 local/main。
        bind_admin_channel_identity(host.home_paths.root, 'feishu', 'ou_one')
        _drain(manager)
        record = _record(manager, 'om_frozen')
        assert record.state == 'completed'
        assert record.submission['kind'] == 'input_error'
        assert record.submission['error_code'] == 'GATEWAY_REQUEST_OWNER_CHANGED'
        # 没有任何请求以另一 owner 进入队列，也没有留下可执行的输入回执。
        assert list(paths.inbox.glob('*.json')) == []
        assert adapter._send_calls and '账号归属已变化' in adapter._send_calls[-1][1].content


def test_h17c02_media_destination_follows_frozen_owner_and_refreeze_ignores_stale_assertion(tmp_path):
    host = _host(tmp_path)
    manager, _adapter = _channel_manager(host, 0, tmp_path / 'delivery')
    msg = _feishu_message('ou_one', 'oc_private', 'p2p', 'om_media')
    frozen = manager._gateway_ingress_owner(msg)
    personal = OwnerIdentity.provider_user('feishu', 'ou_one')
    assert frozen[REQUEST_OWNER_KEY] == asdict(personal)
    msg.metadata.update(frozen)
    bind_admin_channel_identity(host.home_paths.root, 'feishu', 'ou_one')
    destination = _inbound_media_destination(host, msg)
    personal_home = resolve_owner_home(host.home_paths.root, personal).home_dir
    assert destination.is_relative_to(personal_home)
    # 待认证复核仍只认当前认证裁决，旧断言不能短路它。
    assert manager._gateway_ingress_owner(msg)[REQUEST_OWNER_KEY] == asdict(OwnerIdentity.local_main())


# ---------------------------------------------------------------- H17C-03


def _http_get(port: int, path: str, root: Path, *, user: str, channel: str) -> tuple[int, dict]:
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        connection.request('GET', path, headers={'X-User-Id': user, 'X-Channel': channel,
                                                 **GatewayClientCredentials(root).headers()})
        response = connection.getresponse()
        return response.status, json.loads(response.read() or b'{}')
    finally:
        connection.close()


def test_h17c03_result_receipt_and_progress_reads_require_same_channel(tmp_path):
    host = _host(tmp_path)
    root = host.home_paths.root
    with _gateway(host) as (server, paths):
        data = json.dumps({'goal': '合成问候', 'conversation_id': 'oc_private',
                           'metadata': {'message_id': 'om_cross', 'channel_chat_type': 'p2p',
                                        'channel_chat_id': 'oc_private'}}).encode()
        request = urllib.request.Request(f'http://127.0.0.1:{server.port}/ask', data=data, headers={
            'Content-Type': 'application/json', 'X-Channel': 'feishu', 'X-User-Id': 'ou_same',
            **GatewayClientCredentials(root).headers()})
        with urllib.request.urlopen(request, timeout=10) as response:
            request_id = json.loads(response.read())['request_id']
        assert json.loads((paths.inbox / f'{request_id}.json').read_text())['metadata']['channel'] == 'feishu'
        for path, allowed in ((f'/input-status/{request_id}', 200), (f'/result/{request_id}', 202),
                              (f'/progress/{request_id}', 200)):
            assert _http_get(server.port, path, root, user='ou_same', channel='feishu')[0] == allowed, path
            # 同名 user_id 来自另一渠道：必须拒绝，不能跨渠道读取回执、结果或进度。
            assert _http_get(server.port, path, root, user='ou_same', channel='wecom')[0] == 403, path
            assert _http_get(server.port, path, root, user='ou_other', channel='feishu')[0] == 403, path

        # 不带通道字段的旧记录仍按原 user_id 判定，保持兼容。
        (paths.inbox / 'legacy-1.json').write_text(json.dumps({'id': 'legacy-1', 'user_id': 'ou_same', 'prompt': 'x'}))
        assert _http_get(server.port, '/result/legacy-1', root, user='ou_same', channel='wecom')[0] == 202
        assert _http_get(server.port, '/result/legacy-1', root, user='ou_other', channel='wecom')[0] == 403


# ---------------------------------------------------------------- H17C-04


def _long_chinese_name() -> str:
    return '季度经营分析报告𠀀' * 40 + '.xlsx'


def test_h17c04_multibyte_attachment_name_is_bounded_by_utf8_bytes_and_saved(tmp_path):
    message_id = 'om_' + 'a' * 32
    name = safe_media_filename(message_id, {'file_name': '3-' + _long_chinese_name()}, 'fk', '.bin')
    assert len(name.encode('utf-8')) <= 180
    assert name.startswith(message_id + '-3-') and name.endswith('.xlsx')
    name.encode('utf-8').decode('utf-8')
    # 原子写的临时名在叶名上再加约 38 字节，仍须低于 255 字节单段上限。
    write_bytes_atomic_beneath(tmp_path, (name,), b'payload')
    assert (tmp_path / name).read_bytes() == b'payload'
    assert safe_media_filename('om_1', {'file_name': 'report.pdf'}, 'fk', '.bin') == 'om_1-report.pdf'
    assert safe_media_filename('om_1', {}, 'imgkey', '.png') == 'om_1-imgkey.png'
    key_name = safe_media_filename('om_1', {}, '键' * 48, '.png')
    assert len(key_name.encode('utf-8')) <= 180 and key_name.endswith('.png')


def test_h17c04_real_feishu_download_saves_long_multibyte_attachment(tmp_path):
    destination = tmp_path / 'input_media'
    destination.mkdir()
    media = {'file_key': 'file_v3_key', 'file_name': _long_chinese_name()}
    with patch.object(feishu, '_fetch_feishu_resource', return_value=b'xlsx-bytes'):
        name = feishu._fetch_media_to_dir('om_' + 'b' * 32, media, destination, 'tenant-token')
    # APFS 按字符计上限，ext4/xfs 按 255 字节计；按字节限长才能在两类部署上都落盘。
    assert name and name.endswith('.xlsx') and len(name.encode('utf-8')) <= 180
    assert (destination / name).read_bytes() == b'xlsx-bytes'


def _open_descriptor_count() -> int:
    return len(os.listdir('/dev/fd'))


def test_h17c04_enametoolong_atomic_write_closes_parent_descriptor(tmp_path):
    # 叶名本身合法（230 字节），但 ".{leaf}.tmp-{32hex}" 超过 255 字节：打开临时文件与清理都会报 ENAMETOOLONG。
    leaf = 'x' * 230
    write_bytes_atomic_beneath(tmp_path, ('warm', 'ok.bin'), b'warm')
    before = _open_descriptor_count()
    for _ in range(32):
        with pytest.raises(OSError) as error:
            write_bytes_atomic_beneath(tmp_path, ('warm', leaf), b'payload')
        assert error.value.errno == errno.ENAMETOOLONG
    assert _open_descriptor_count() - before <= 2
    assert sorted(path.name for path in (tmp_path / 'warm').iterdir()) == ['ok.bin']


def test_h17c04_enametoolong_attachment_does_not_wedge_lane_head(tmp_path):
    host = _host(tmp_path)
    manager, adapter = _channel_manager(host, 0, tmp_path / 'delivery')

    def fetch_with_unbounded_name(_message_id, _media, destination):
        # 模拟未按字节限长的旧命名：超过 255 字节（ext4/xfs）与 255 字符（APFS）单段上限，真实触发 ENAMETOOLONG。
        name = '报' * 260 + '.pdf'
        write_bytes_atomic_beneath(destination, (name,), b'pdf-bytes')
        return name

    adapter.fetch_media_to = fetch_with_unbounded_name
    first = _feishu_message('ou_one', 'oc_lane', 'p2p', 'om_long', content='[文件]')
    first.metadata['media'] = {'file_key': 'fk', 'file_name': '报' * 260 + '.pdf'}
    second = _feishu_message('ou_one', 'oc_lane', 'p2p', 'om_next', content='第二条')
    with patch.object(manager, '_submit_gateway_payload', return_value=GatewayAskSubmission('req-next')) as submit:
        assert manager.route_message(first) and manager.route_message(second)
        store = manager._delivery_worker.store
        heads = store.due_lane_heads(time.time(), urgent=False, limit=8)
        assert [row.provider_message_id for row in heads] == ['om_long']
        manager._delivery_worker._process_record(heads[0], time.time())
        record = _record(manager, 'om_long')
        assert record.state == 'completed'
        assert record.submission['kind'] == 'input_error' and record.submission['error_code'] == 'INPUT_MEDIA_INVALID'
        assert '文件名过长' in adapter._send_calls[-1][1].content
        submit.assert_not_called()

        heads = store.due_lane_heads(time.time(), urgent=False, limit=8)
        assert [row.provider_message_id for row in heads] == ['om_next']
        manager._delivery_worker._process_record(heads[0], time.time())
        assert _record(manager, 'om_next').state == 'completed'
        submit.assert_called_once()


# ---------------------------------------------------------------- H17C-05


@pytest.fixture
def sealed_without_index(tmp_path):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    from agent_py_agent.tests.test_gateway_receipt_archive import _settled
    from agent_py_agent.tests.test_res_followup_receipts_locator_rebuild import _damage

    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    _settled(paths)
    assert archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)['sealed_requests'] == 1
    for path in paths.terminal.iterdir():
        path.unlink()
    paths.terminal.rmdir()
    _damage(paths.root / 'archive' / 'receipts-index.sqlite3', 'missing')
    return home, paths


def test_h17c05_busy_archive_index_is_retryable_503_for_ordinary_owner_then_real_acl(sealed_without_index):
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.agent.user_space.storage_lanes import LANE_BINDINGS
    from agent_py_agent.tests.test_takeover_p1_sealed_progress import (
        TOKEN,
        _get_json,
        _running_http,
    )

    home, paths = sealed_without_index
    with _running_http(paths) as port:
        for user in ('alice', 'bob'):
            status, body = _get_json(port, '/result/request-a', user=user)
            assert status == 503, body
            assert body['error_code'] == 'GATEWAY_ARCHIVE_INDEX_PENDING' and body['effect_outcome'] == 'not_started'
            assert 'result_load_error' not in body
        status, body = _get_json(port, '/progress/request-a', user='alice')
        assert status == 503 and body['effect_outcome'] == 'not_started', body

        # 飞书回送轮询沿真实 HTTP：503 只等待，不能被归为 auth 隔离。
        client = _GatewayReplyPollClient(port)
        client.credentials = type('Credentials', (), {'headers': staticmethod(lambda: {'X-Gateway-Token': TOKEN})})()
        pending = PendingGatewayReply('request-a', 'web', 'alice', 'om_a')
        assert client.poll_response(pending, 0.0) is None
        assert client.poll_progress(pending) == ([], 0)

        for tick in range(len(LANE_BINDINGS)):
            run_owner_retention_if_due(home, now=2_000_000 + tick, include_global_indexes=False,
                                       quota_max_ms=1000, quota_max_entries=4096)
            try:
                if archive.lookup_sealed_receipt(paths, 'requests/terminal/request-a.json') is not None:
                    break
            except archive.GatewayArchiveCoveragePending:
                continue
        else:
            pytest.fail('维护未恢复已提交的终态回执定位')
        assert _get_json(port, '/result/request-a', user='alice')[0] == 200
        assert _get_json(port, '/result/request-a', user='bob')[0] == 403
        assert _get_json(port, '/progress/request-a', user='bob')[0] == 403
        with pytest.raises(GatewayReplyQuarantineError) as denied:
            client.poll_response(PendingGatewayReply('request-a', 'web', 'bob', 'om_b'), 0.0)
        assert denied.value.category == 'auth'


# ---------------------------------------------------------------- H17C-06


def _business_post(port: int, token: str, headers: dict[str, str]) -> tuple[int, dict]:
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        body = {'action': 'background_agents.list', 'request_id': 'h17c06-roster', 'params': {'limit': 10}}
        connection.request('POST', '/client/business', json.dumps(body), {
            'X-Gateway-Token': token, 'Content-Type': 'application/json', **headers})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _bind_thread(host: SimpleAgent, user: str, chat: str, kind: str) -> str:
    bound = bind_request_owner(host, {'user_id': user, 'metadata': {
        'channel': 'feishu', 'user_id': user, 'channel_chat_type': kind, 'channel_chat_id': chat}})
    agent = _resolve_request_agent(host, bound)
    agent.conversation_store.threads.get_or_create({
        'canonical_user_id': user, 'channel': 'feishu', 'channel_conversation_id': chat, 'channel_user_id': user,
        'owner_id': agent.home_paths.owner_id, 'owner_home': str(agent.home_paths.owner_home_dir)})
    return agent.home_paths.owner_id


def test_h17c06_native_business_roster_resolves_feishu_group_owner(tmp_path):
    host = _host(tmp_path, enable_tools=False, business_spaces_enabled=True, memory_path='memory.jsonl')
    group_owner = _bind_thread(host, 'ou_member', 'oc_team', 'group')
    personal_owner = _bind_thread(host, 'ou_member', 'oc_private', 'p2p')
    assert group_owner == 'providers/feishu/groups/oc_team'
    assert personal_owner == 'providers/feishu/users/ou_member'
    server = GatewayHTTPServer(0, gateway_paths_from_root(host.home_paths.root / 'gateway'),
                               params=GatewayHTTPServerParams(agent=host))
    server.start()
    try:
        port, token = server.server.server_address[1], server._local_client_credential
        member = {'X-User-Id': 'ou_member', 'X-Channel': 'feishu'}
        status, body = _business_post(port, token, {**member, 'X-Conversation-Id': 'oc_team',
                                                    'X-Channel-Chat-Type': 'group', 'X-Channel-Chat-Id': 'oc_team'})
        assert status == 200 and body['error'] is None and body['data']['items'] == [], body
        # 私聊保持原个人 owner；群聊身份不能被私聊或缺省头借用。
        status, body = _business_post(port, token, {**member, 'X-Conversation-Id': 'oc_private',
                                                    'X-Channel-Chat-Type': 'p2p', 'X-Channel-Chat-Id': 'oc_private'})
        assert status == 200 and body['error'] is None, body
        status, body = _business_post(port, token, {**member, 'X-Conversation-Id': 'oc_team'})
        assert status == 403 and body['error']['code'] == 'ACTOR_REQUIRED', body

        auth = AuthMiddleware(AuthManager())
        auth.set_local_client_credential('h17c06-credential')
        for chat_headers, expected in (
            ({'X-Channel-Chat-Type': 'group', 'X-Channel-Chat-Id': 'oc_team'}, group_owner),
            ({'X-Channel-Chat-Type': 'p2p', 'X-Channel-Chat-Id': 'oc_private'}, personal_owner),
            ({}, personal_owner),
        ):
            handler = type('Handler', (), {})()
            handler._auth_middleware, handler.client_address = auth, ('127.0.0.1', 0)
            handler.headers = {'X-Gateway-Token': 'h17c06-credential', **member, **chat_headers}
            context, _services = native_business_context(handler, server)
            assert context.owner_id == expected
        # 本机管理员（无身份头）保持基础 owner。
        local = type('Handler', (), {})()
        local.headers = {}
        assert native_business_context(local, server)[0].owner_id == host.home_paths.owner_id
    finally:
        server.stop()
