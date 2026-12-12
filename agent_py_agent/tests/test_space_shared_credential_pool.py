"""空间共享凭据池（R1–R8）端到端：飞书群、飞书私聊与 local/main 同口径，只替换末端网络与卡/消息运输。"""
from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import uuid
from copy import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.common.json_io import read_json_object_report
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts.private_interaction_service import (
    resolve_private_interaction,
)
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.web_fetch_runtime import RawResponseParts
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.task_credential_groups import new_credential_access_scope
from agent_py_agent.agent.user_space.task_credentials import (
    CredentialCardOptions,
    credential_origin,
    credential_path,
    request_credential_card,
)
from agent_py_agent.tests._credential_test_helpers import _active
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call
from agent_py_agent.tests.golden.replayer import _shell_python

PORTAL = 'https://ops-portal.example.test'
LOG_PORTAL = 'https://203.0.113.10:8443'
LOG_ALIAS = 'ops-log-portal'
PORTAL_ORIGIN = credential_origin(PORTAL)
LOG_ORIGIN = credential_origin(LOG_PORTAL)
MISSING = '本空间无该系统凭据'
SPACES = ('group', 'user', 'main')
_PRIVATE_ACTOR = 'ou_synthetic'
_MEMBERS = ('ou_actor_a', 'ou_actor_b', 'ou_actor_c')


# LLM: 同一宿主根下建立独立 owner，空间隔离由产品 owner 目录解析保证，不靠不同临时根目录掩盖越界。
# 函数用途: 建立一个合成空间（群/私聊/local main）并登记卡、文本与群成员的末端替身。
def _space(tmp_path, kind, *, owner_id='', members=_MEMBERS):
    owner_id = owner_id or {'group': 'oc_space_a', 'user': _PRIVATE_ACTOR, 'main': 'main'}[kind]
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_plugins=False, my_agent_home=str(tmp_path / 'home'),
        my_agent_owner_provider='local' if kind == 'main' else 'feishu', my_agent_owner_kind=kind,
        my_agent_owner_id=owner_id, access_mode='workspace-write'), tmp_path / f'workspace-{kind}-{owner_id}')
    agent.config.feishu_session_lock_enabled = False
    if kind == 'group':
        from agent_py_agent.agent.capability.runtime_config_reload import (
            capability_config_for_agent,
        )

        config = copy(capability_config_for_agent(agent))
        config.im_group_shared_credentials_enabled = True
        agent._capability_config_runtime_snapshot = SimpleNamespace(config=config)
    else:
        bind_admin_channel_identity(agent.home_paths.root, 'feishu', _PRIVATE_ACTOR)
    raw = {'provider': 'feishu', 'chat_id': owner_id, 'app_id': 'app_synthetic', 'tenant_key': 'tenant_synthetic',
           'owner_id': members[0], 'member_ids': list(members), 'members_complete': True, 'bot_is_member': True}
    cards, texts, snapshots = [], [], []

    def send_control_card(target, card, **_kwargs):
        cards.append((target, card))
        return {'message_id': 'om_' + uuid.uuid4().hex, 'chat_id': owner_id if kind == 'group' else 'oc_private_card'}

    def send_message(target, outgoing, **_kwargs):
        texts.append((target, str(getattr(outgoing, 'content', outgoing))))
        return True

    def group_authority_snapshot(chat):
        snapshots.append(chat)
        return dict(raw)

    agent.channel_registry.register_adapter('feishu', SimpleNamespace(
        send_control_card=send_control_card, send_message=send_message, group_authority_snapshot=group_authority_snapshot),
        capabilities=ChannelCapabilities(text=True, control_cards=True, proactive=True))
    space = SimpleNamespace(agent=agent, kind=kind, owner_id=owner_id, cards=cards, texts=texts, snapshots=snapshots,
                            secrets=[])
    _as(space, members[0] if kind == 'group' else _PRIVATE_ACTOR)
    return space


# LLM: 换执行者只经原 TaskLink/claim 入口；私聊与 local/main 只有本人，群内换成指定成员。
# 函数用途: 让下一次工具调用属于指定成员（或给定根任务）的新活动任务。
def _as(space, actor, *, root_id=None):
    _release(space)
    _active(space.agent, actor_id=actor, root_id=root_id)
    space.actor = actor


# LLM: 只按原 claim 接口结束当前活动任务的会话认领，不改调度账。
# 函数用途: 结束当前任务所在会话的认领，便于切换到下一次请求或监控运行。
def _release(space):
    agent = space.agent
    old = getattr(agent, '_current_run_params', None)
    if old and old.task_attributes.get('conversation_thread_id'):
        tid = old.task_attributes['conversation_thread_id']
        claim = agent.conversation_store.claims.load(tid)
        if claim:
            agent.conversation_store.claims.finish({'thread_id': tid, 'claim_id': claim['claim_id'], 'status': 'done'})


# LLM: 全程走产品发卡/签名/提交/加密入口；access_scope 由空间自动决定，秘密只进卡回调字段。
# 函数用途: 以指定成员身份为目标系统提交一张安全凭据卡，返回 opaque 引用。
def _submit(space, url, *, secret, alias='', actor=None):
    if actor is not None and actor != space.actor:
        _as(space, actor)
    agent = space.agent
    reference, _scope = request_credential_card(agent, url=url, authentication='bearer',
                                                options=CredentialCardOptions(alias=alias))
    path = credential_path(agent.home_paths.owner_home_dir, reference)
    row = read_json_object_report(path, context='synthetic.space-pool').payload
    body = {key: row[key] for key in ('reference', 'message_id', 'chat_id')}
    body.update(decision='submit', fields={'secret': secret})
    if space.kind == 'group':
        body['submitter'] = {'actor_id': space.actor, 'chat_id': space.owner_id, 'current_group_member': True}
    assert resolve_private_interaction(agent, body, channel='feishu', actor_id=space.actor)['ok']
    space.secrets.append(secret)
    assert secret not in path.read_text()
    return reference


# LLM: 读取宿主记录只用于断言状态；不解密。
# 函数用途: 读一条凭据原记录。
def _row(space, reference):
    return read_json_object_report(credential_path(space.agent.home_paths.owner_home_dir, reference),
                                   context='synthetic.space-pool').payload


# LLM: 统一走注册表 ToolCall 入口与运行期写边界（含宿主凭据使用面），与生产工具链一致。
# 函数用途: 以当前活动任务身份执行一次正式工具调用。
def _tool(space, name, arguments):
    agent = space.agent
    current = agent._current_run_params
    return execute_registry_test_call(agent.tools, name, arguments, run_id=str(current.run_id),
        call_id='call-' + uuid.uuid4().hex[:12], write_boundary=write_boundary_with_runtime_ledger(agent, current),
        register_with=agent)


# LLM: 只替换末端网络：按 Authorization 头回放合成服务端（令牌→状态码；未知令牌一律401，
#   匿名请求按 accepted[''] 缺省200），记录实际注入头供断言。
# 函数用途: 安装一个合成目标服务，返回已收请求列表与可变的“令牌→状态码”表。
def _network(monkeypatch):
    seen, accepted = [], {}

    def fetch(request, **_kwargs):
        seen.append(request)
        token = str(request.headers.get('Authorization') or '')
        status = accepted.get(token, 401) if token else accepted.get('', 200)
        if status == 'unreachable':
            return ToolHandlerOutcome('web_fetch', False, '合成目标不可达', error_code='NETWORK_REQUEST_FAILED')
        if status != 200:
            return ToolHandlerOutcome('web_fetch', False, f'HTTP {status}', error_code='HTTP_ERROR',
                                      result_envelope={'http_status': status})
        return RawResponseParts(200, {'Content-Type': 'text/plain'}, b'portal ok', request.url)

    monkeypatch.setattr('agent_py_agent.agent.tooling.web_fetch_tools.fetch_raw_response', fetch)
    return seen, accepted


def _bearer(secret):
    return 'Bearer ' + secret


# LLM: 统一零明文断言：任何输出/回执/账本/通知/日志文本都不得出现已提交秘密。
# 函数用途: 断言给定对象的 JSON/文本投影不含本空间任何秘密。
def _no_secret(space, *values):
    for value in values:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        for secret in space.secrets:
            assert secret not in text


def _fetch(space, url):
    return _tool(space, 'web_fetch', {'url': url})


def _selection(result):
    return result.metadata['handler_details']['credential_selection']


def _secret(kind, label):
    return f'Synthetic-{kind}-{label}-' + uuid.uuid4().hex[:8]


# LLM: 合成监控脚本只输出秘密摘要与描述符中的 opaque 引用，验证注入内容而不回显秘密。
# 函数用途: 在工作区写入一个读取 MY_AGENT_CREDENTIAL_FILE 的监控脚本，返回调用命令。
def _probe_command(space):
    workspace = Path(space.agent.tools.workspace_root)
    workspace.mkdir(parents=True, exist_ok=True)
    probe = workspace / 'check_portal.py'
    probe.write_text(
        'import hashlib, json, os, sys\n'
        'path = sys.argv[1]\n'
        'with open(path, encoding="utf-8") as fh:\n'
        '    loaded = json.load(fh)\n'
        'secret = loaded.get("values", {}).get("secret", "")\n'
        'print(json.dumps({"digest": hashlib.sha256(secret.encode()).hexdigest(), '
        '"ref": loaded.get("credential_ref"), "origin": loaded.get("origin")}))\n', encoding='utf-8')
    return f'{shlex.quote(_shell_python())} {shlex.quote(str(probe))} "$MY_AGENT_CREDENTIAL_FILE"'


def _report(result):
    text = result.output
    start = text.index('{"digest"')
    return json.loads(text[start:text.index('}', start) + 1])


def _digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


# ---------------------------------------------------------------- R1: scope parity


@pytest.mark.parametrize('kind', SPACES)
def test_new_cards_default_to_the_space_pool_scope_with_alias(tmp_path, kind):
    space = _space(tmp_path, kind)
    from agent_py_agent.agent.conversation.tool_approval_scope import tool_approval_scope

    scope = tool_approval_scope(space.agent, space.agent._current_run_params.run_id)
    expected = 'group' if kind == 'group' else 'owner'
    assert new_credential_access_scope(space.agent, scope, url=PORTAL) == expected
    portal = _submit(space, PORTAL + '/login', secret=_secret(kind, 'portal'))
    logs = _submit(space, LOG_PORTAL + '/api/v1/logs', secret=_secret(kind, 'logs'), alias=LOG_ALIAS)
    assert _row(space, portal)['access_scope'] == expected
    assert _row(space, portal)['origin'] == PORTAL_ORIGIN
    row = _row(space, logs)
    assert (row['access_scope'], row['origin'], row['alias']) == (expected, LOG_ORIGIN, LOG_ALIAS)
    assert row['status'] == 'ready' and row['verification_status'] == 'unverified'


def test_local_main_without_url_keeps_task_scope(tmp_path):
    space = _space(tmp_path, 'main')
    from agent_py_agent.agent.conversation.tool_approval_scope import tool_approval_scope

    scope = tool_approval_scope(space.agent, space.agent._current_run_params.run_id)
    assert new_credential_access_scope(space.agent, scope, url='') == 'task'
    assert new_credential_access_scope(space.agent, scope, url=PORTAL) == 'owner'


def test_alias_is_signed_and_tampering_drops_the_row_from_the_pool(tmp_path):
    from agent_py_agent.agent.user_space.task_credential_groups import select_space_credential
    from agent_py_agent.tests.test_group_shared_credentials import _change

    space = _space(tmp_path, 'user')
    ref = _submit(space, LOG_PORTAL, secret=_secret('user', 'logs'), alias=LOG_ALIAS)
    assert select_space_credential(space.agent, LOG_ALIAS).credential_ref == ref
    _change(space, ref, alias='other-portal')
    assert select_space_credential(space.agent, 'other-portal').status == 'missing'
    assert select_space_credential(space.agent, LOG_ALIAS).status == 'missing'


# ---------------------------------------------------------------- scenarios 1-5


@pytest.mark.parametrize('kind', SPACES)
def test_web_fetch_auto_resolves_pool_credential_without_lookup_code(tmp_path, monkeypatch, kind):
    space = _space(tmp_path, kind)
    seen, accepted = _network(monkeypatch)
    secret = _secret(kind, 'portal-a')
    ref = _submit(space, PORTAL, secret=secret)
    accepted[_bearer(secret)] = 200
    result = _fetch(space, PORTAL + '/api/health')
    assert result.ok, result.output
    assert seen[-1].headers['Authorization'] == _bearer(secret)
    selection = _selection(result)
    assert selection['auto_resolved'] is True and selection['effective_credential_ref'] == ref
    assert selection['selection_reason'] == 'most_recently_submitted' and selection['origin'] == PORTAL_ORIGIN
    row = _row(space, ref)
    assert row['verification_status'] == 'verified' and isinstance(row['verified_at'], float)
    # 已验证后再次成功按 R4 选择理由切到 most_recently_verified，且不重复写回。
    again = _fetch(space, PORTAL + '/api/health')
    assert _selection(again)['selection_reason'] == 'most_recently_verified'
    assert _row(space, ref)['verified_at'] == row['verified_at']
    _no_secret(space, result.output, result.metadata, again.output, again.metadata)


@pytest.mark.parametrize('kind', SPACES)
def test_public_url_without_pool_credential_stays_anonymous(tmp_path, monkeypatch, kind):
    space = _space(tmp_path, kind)
    seen, _accepted = _network(monkeypatch)
    _submit(space, PORTAL, secret=_secret(kind, 'portal'))
    result = _fetch(space, 'https://public.example.test/status')
    assert result.ok, result.output
    assert 'Authorization' not in seen[-1].headers
    assert 'credential_selection' not in result.metadata['handler_details']


@pytest.mark.parametrize('kind', SPACES)
@pytest.mark.parametrize('status', [401, 403])
def test_unauthenticated_401_403_without_pool_credential_names_missing_space_credential(tmp_path, monkeypatch, kind,
                                                                                        status):
    space = _space(tmp_path, kind)
    seen, accepted = _network(monkeypatch)
    accepted[''] = status
    result = _fetch(space, PORTAL + '/api/health')
    assert not result.ok and len(seen) == 1 and 'Authorization' not in seen[0].headers
    assert result.error_code == 'CREDENTIAL_INPUT_UNAVAILABLE'
    assert MISSING in result.output and 'request_credentials(operation="request"' in result.output
    details = result.metadata['handler_details']
    diagnostic = details['credential_space']
    assert diagnostic['reason'] == 'missing' and diagnostic['http_status'] == status
    assert diagnostic['unauthenticated_request_sent'] is True and diagnostic['credential_attached'] is False
    assert PORTAL_ORIGIN in diagnostic['card_guidance']


def test_group_member_b_uses_member_a_credential_despite_own_older_rejected_one(tmp_path, monkeypatch):
    space = _space(tmp_path, 'group')
    seen, accepted = _network(monkeypatch)
    old_b = _submit(space, PORTAL, secret=_secret('group', 'portal-b-old'), actor='ou_actor_b')
    accepted[_bearer(space.secrets[-1])] = 401
    rejected = _fetch(space, PORTAL + '/api/health')
    assert not rejected.ok and '凭据被拒(401)' in rejected.output
    assert _row(space, old_b)['verification_status'] == 'rejected'
    secret_a = _secret('group', 'portal-a')
    ref_a = _submit(space, PORTAL, secret=secret_a, actor='ou_actor_a')
    accepted[_bearer(secret_a)] = 200
    _as(space, 'ou_actor_b')
    result = _fetch(space, PORTAL + '/api/health')
    assert result.ok, result.output
    assert seen[-1].headers['Authorization'] == _bearer(secret_a)
    assert _selection(result)['effective_credential_ref'] == ref_a
    # 显式传入自己被拒的旧引用也只会被空间池择取当前可用凭据替换，而不是用被拒账号重试。
    explicit = _tool(space, 'web_fetch', {'url': PORTAL + '/api/health', 'credential_ref': old_b})
    assert explicit.ok and _selection(explicit)['effective_credential_ref'] == ref_a
    _no_secret(space, result.output, result.metadata, explicit.output, explicit.metadata)


@pytest.mark.parametrize('kind', SPACES)
def test_other_space_never_sees_pool_credentials(tmp_path, monkeypatch, kind):
    space_a = _space(tmp_path, kind)
    other_owner = {'group': 'oc_space_b', 'user': 'ou_other_user', 'main': ''}[kind]
    if kind == 'main':
        space_b = _space(tmp_path, 'user', owner_id='ou_other_user')
    else:
        space_b = _space(tmp_path, kind, owner_id=other_owner,
                         members=('ou_actor_b', 'ou_actor_d') if kind == 'group' else _MEMBERS)
    if kind == 'group':
        _as(space_b, 'ou_actor_b')
    seen, accepted = _network(monkeypatch)
    accepted[''] = 401
    secret = _secret(kind, 'portal-a')
    _submit(space_a, PORTAL, secret=secret)
    _submit(space_a, LOG_PORTAL, secret=_secret(kind, 'logs-a'), alias=LOG_ALIAS)
    accepted[_bearer(secret)] = 200
    result = _fetch(space_b, PORTAL + '/api/health')
    assert not result.ok and MISSING in result.output
    assert all('Authorization' not in request.headers for request in seen)
    shell = _tool(space_b, 'run_command', {'command': _probe_command(space_b), 'credential_target': LOG_ALIAS})
    assert not shell.ok and MISSING in shell.output
    assert shell.effect_outcome == 'not_started'
    _no_secret(space_a, result.output, result.metadata, shell.output, shell.metadata)


@pytest.mark.parametrize('kind', SPACES)
def test_run_command_and_scheduled_job_resolve_alias_on_every_run_and_follow_rotation(tmp_path, monkeypatch, kind):
    space = _space(tmp_path, kind)
    seen, accepted = _network(monkeypatch)
    first = _secret(kind, 'logs-1')
    ref1 = _submit(space, LOG_PORTAL, secret=first, alias=LOG_ALIAS)
    portal1 = _secret(kind, 'portal-1')
    portal_ref1 = _submit(space, PORTAL, secret=portal1)
    accepted[_bearer(portal1)] = 200
    assert _fetch(space, PORTAL + '/api/health').ok
    assert _row(space, portal_ref1)['verification_status'] == 'verified'
    command = _probe_command(space)
    explicit = _tool(space, 'run_command', {'command': command, 'credential_target': LOG_ALIAS})
    assert explicit.ok, explicit.output
    assert _report(explicit) == {'digest': _digest(first), 'ref': ref1, 'origin': LOG_ORIGIN}
    resolution = explicit.metadata['handler_details']['credential_resolution']
    assert resolution['credential_ref'] == ref1 and resolution['alias'] == LOG_ALIAS
    assert resolution['auto_resolved'] is False
    # 监控任务只声明 credential_targets，命令本身不含任何查找/引用代码。
    job_id = _create_job(space, [LOG_ALIAS])
    run = _scheduled_run(space, job_id)
    scheduled = _tool(space, 'run_command', {'command': command})
    assert scheduled.ok, scheduled.output
    assert _report(scheduled)['ref'] == ref1
    assert scheduled.metadata['handler_details']['credential_resolution']['auto_resolved'] is True
    _finish_run(space, run)
    # 轮换：同一成员提交新卡（即使旧卡已验证），监控与普通任务下次运行自动用新凭据，无需改任务、无需重启。
    _as(space, space.actor)
    second = _secret(kind, 'logs-2')
    ref2 = _submit(space, LOG_PORTAL, secret=second, alias=LOG_ALIAS)
    portal2 = _secret(kind, 'portal-2')
    portal_ref2 = _submit(space, PORTAL, secret=portal2)
    accepted[_bearer(portal2)] = 200
    fetched = _fetch(space, PORTAL + '/api/health')
    assert fetched.ok and seen[-1].headers['Authorization'] == _bearer(portal2)
    assert _selection(fetched)['effective_credential_ref'] == portal_ref2
    next_run = _scheduled_run(space, job_id)
    rerun = _tool(space, 'run_command', {'command': command})
    assert rerun.ok and _report(rerun) == {'digest': _digest(second), 'ref': ref2, 'origin': LOG_ORIGIN}
    _finish_run(space, next_run)
    ledger = _ledger(space)
    entries = {item['credential_ref']: item for item in ledger['credentials']}
    assert entries[ref1]['replaced_by'] == ref2 and entries[ref1]['effective_status'] == 'revoked'
    assert entries[portal_ref1]['replaced_by'] == portal_ref2
    assert {item['task_id'] for item in entries[ref1]['recent_consumers']} >= {run.run_id}
    assert any(item['job_id'] == job_id for item in entries[ref2]['recent_consumers'])
    assert ledger['job_targets'][job_id] == [LOG_ALIAS]
    _no_secret(space, explicit.output, scheduled.output, rerun.output, fetched.output, ledger,
               explicit.metadata, scheduled.metadata, rerun.metadata)


def test_explicit_target_missing_fails_fast_with_card_guidance(tmp_path):
    space = _space(tmp_path, 'main')
    result = _tool(space, 'run_command', {'command': 'echo should-not-run', 'credential_target': LOG_ALIAS})
    assert not result.ok and result.effect_outcome == 'not_started'
    assert MISSING in result.output and 'should-not-run' not in result.output
    diagnostic = result.metadata['handler_details']['credential_space']
    assert diagnostic['reason'] == 'missing' and diagnostic['alias'] == LOG_ALIAS
    assert 'request_credentials(operation="request"' in diagnostic['card_guidance']


def test_unrelated_commands_never_receive_pool_credentials(tmp_path):
    space = _space(tmp_path, 'user')
    _submit(space, PORTAL, secret=_secret('user', 'portal'))
    result = _tool(space, 'run_command', {'command': f'echo {PORTAL} "${{MY_AGENT_CREDENTIAL_FILE:-absent}}"'})
    # 命令提到 env 名且URL命中池 → 视为声明消费；没提到 env 名的命令永不注入。
    plain = _tool(space, 'run_command', {'command': f'echo {PORTAL} done'})
    assert plain.ok and 'credential_resolution' not in plain.metadata['handler_details']
    assert result.ok and result.metadata['handler_details']['credential_resolution']['origin'] == PORTAL_ORIGIN
    _no_secret(space, result.output, plain.output)


# ---------------------------------------------------------------- helpers for jobs / ledger


def _create_job(space, targets):
    agent = space.agent
    if space.kind == 'group':
        from agent_py_agent.tests.test_group_authorization import (
            grant_synthetic_group_monitor_capability,
        )

        actor = agent._current_run_params.host_channel_actor
        grant_synthetic_group_monitor_capability(agent, actor, members=set(_MEMBERS))
    result = ScheduleTool(agent).execute({'action': 'create', 'description': '合成监控说明', 'name': '合成日志监控', 'prompt': '检查日志系统',
        'schedule_kind': 'every', 'every_seconds': 600, 'credential_targets': targets,
        '__tool_call_id': uuid.uuid4().hex})
    assert result.ok, result.output
    payload = json.loads(result.output)
    report = payload['credential_targets']
    assert [item['target'] for item in report] == targets
    return payload['job']['job_id']


# LLM: 走生产调度链：预约→入队唤醒→claim_wake 建原 TaskLink→后台 HostActor 身份运行，与真实计划执行同一 task_id/身份。
# 函数用途: 开始一次监控运行，返回运行句柄。
def _scheduled_run(space, job_id):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.conversation.host_actor import background_host_actor
    from agent_py_agent.agent.scheduler.service import SchedulerService

    agent = space.agent
    _release(space)
    run = agent.scheduler_repository.reserve_manual_run(job_id)
    service = SchedulerService(agent.scheduler_repository, conversation_store=agent.conversation_store)
    at = run['dispatch_after'] + 1
    service.enqueue_ready_runs(now=at)
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run['run_id'])
    claimed = service.claim_wake(signal, now=at + 1)
    assert claimed.status == 'claimed'
    agent.conversation_store.claims.acquire({'thread_id': signal.thread_id, 'task_id': run['run_id'],
                                             'reason': 'scheduled_job_due'})
    agent._current_run_params = RunParams(run_id=run['run_id'], task_id=run['run_id'],
        task_attributes={'conversation_thread_id': signal.thread_id},
        host_channel_actor=background_host_actor(agent, signal.thread_id, run['run_id']))
    return SimpleNamespace(service=service, claim=claimed.claim, run_id=str(run['run_id']), at=at)


# LLM: 按原服务 finish 结束本次运行，使同一监控下一次可再预约；不绕过调度账。
# 函数用途: 以 done 结束一次监控运行。
def _finish_run(space, run):
    assert run.service.finish(run.claim, status='done', now=run.at + 2) is not None


def _ledger(space):
    from dataclasses import asdict

    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_config
    from agent_py_agent.agent.user_space.task_credential_groups import (
        space_ledger,
        space_pool_scope,
    )

    agent = space.agent
    return space_ledger(agent.home_paths.owner_home_dir, asdict(owner_identity_from_config(agent.config)),
                        space_pool_scope(agent))


# ---------------------------------------------------------------- scripts run


_SCRIPT = (
    'import hashlib, json, os\n'
    'with open(os.environ["MY_AGENT_CREDENTIAL_FILE"], encoding="utf-8") as fh:\n'
    '    loaded = json.load(fh)\n'
    'secret = loaded.get("values", {}).get("secret", "")\n'
    'print(json.dumps({"digest": hashlib.sha256(secret.encode()).hexdigest(), "ref": loaded.get("credential_ref")}))\n'
)


def _script_output(result):
    details = result.metadata['handler_details']
    data = details.get('output_data') or json.loads(details['stdout'].strip().splitlines()[-1])
    return data, details


# 群会话运行快照不含 scripts 工具（原产品规则）；群内同等能力由 run_command/监控覆盖。
@pytest.mark.parametrize('kind', ('user', 'main'))
def test_registered_script_resolves_alias_every_run_and_follows_rotation(tmp_path, kind):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor, CredentialBindingRef
    from agent_py_agent.agent.assets.script_store import ScriptStore

    space = _space(tmp_path, kind)
    first = _secret(kind, 'script-1')
    ref1 = _submit(space, LOG_PORTAL, secret=first, alias=LOG_ALIAS)
    ScriptStore(Path(space.agent.home_paths.owner_home_dir)).save_script(
        AssetDescriptor(
            id='log_check',
            kind='script',
            name='日志巡检',
            credential_refs=(CredentialBindingRef(credential_ref=ref1, alias=LOG_ALIAS),),
        ),
        _SCRIPT,
    )
    implicit = _tool(space, 'scripts', {'action': 'run', 'script_id': 'log_check'})
    assert implicit.ok, implicit.output
    data, details = _script_output(implicit)
    assert data == {'digest': _digest(first), 'ref': ref1}
    assert details['credential_resolution']['auto_resolved'] is True
    explicit = _tool(space, 'scripts', {'action': 'run', 'script_id': 'log_check', 'credentials': [LOG_PORTAL]})
    assert explicit.ok and _script_output(explicit)[0]['ref'] == ref1
    second = _secret(kind, 'script-2')
    ref2 = _submit(space, LOG_PORTAL, secret=second, alias=LOG_ALIAS)
    rotated = _tool(space, 'scripts', {'action': 'run', 'script_id': 'log_check'})
    assert rotated.ok, rotated.output
    assert _script_output(rotated)[0] == {'digest': _digest(second), 'ref': ref2}
    missing = _tool(space, 'scripts', {'action': 'run', 'script_id': 'log_check', 'credentials': ['unknown-portal']})
    assert not missing.ok and MISSING in missing.output and missing.effect_outcome == 'not_started'
    _no_secret(space, implicit.output, explicit.output, rotated.output, missing.output,
               implicit.metadata, rotated.metadata)


# ---------------------------------------------------------------- scenario 6: ledger + CLI


@pytest.mark.parametrize('kind', SPACES)
def test_admin_ledger_list_and_cli_show_safe_metadata_and_consumers(tmp_path, monkeypatch, capsys, kind):
    from agent_py_agent.cli import credential_commands

    space = _space(tmp_path, kind)
    _seen, accepted = _network(monkeypatch)
    submitter = space.actor
    secret = _secret(kind, 'portal')
    ref = _submit(space, PORTAL, secret=secret)
    logs = _submit(space, LOG_PORTAL, secret=_secret(kind, 'logs'), alias=LOG_ALIAS)
    accepted[_bearer(secret)] = 200
    task_id = str(space.agent._current_run_params.task_id)
    assert _fetch(space, PORTAL + '/api/health').ok
    if kind == 'group':
        _as(space, 'ou_actor_c')
    listed = _tool(space, 'request_credentials', {'operation': 'list'})
    assert listed.ok, listed.output
    ledger = listed.metadata['handler_details']['credential_discovery']['ledger']
    entries = {entry['credential_ref']: entry for entry in ledger['credentials']}
    entry = entries[ref]
    assert (entry['origin'], entry['submitter'], entry['verification_status'], entry['effective_status']) == (
        PORTAL_ORIGIN, submitter, 'verified', 'valid')
    assert isinstance(entry['last_verified_at'], float) and isinstance(entry['submitted_at'], float)
    assert any(item['task_id'] == task_id and item['outcome'] == 'verified' and item['consumer'] == 'web_fetch'
               for item in entry['recent_consumers'])
    assert (entries[logs]['alias'], entries[logs]['effective_status']) == (LOG_ALIAS, 'unverified')
    assert [item['kind'] for item in ledger['notifications']].count('submitted') == 2
    assert ledger['pool_scope'] == ('group' if kind == 'group' else 'owner')
    monkeypatch.setenv('MY_AGENT_HOME', str(space.agent.home_paths.root))
    owner = str(space.agent.home_paths.owner_id)
    assert credential_commands.cmd_credentials(argparse.Namespace(credentials_action='list', owner=owner, json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    cli = {row['credential_ref']: row for row in payload['credentials']}
    assert (cli[ref]['submitter'], cli[ref]['effective_status'], cli[ref]['alias']) == (submitter, 'valid', '')
    assert cli[ref]['last_verified_at'] == entry['last_verified_at'] and cli[logs]['alias'] == LOG_ALIAS
    assert {item['credential_ref'] for item in payload['ledger']['credentials']} == {ref, logs}
    assert credential_commands.cmd_credentials(argparse.Namespace(credentials_action='list', owner=owner, json=False)) == 0
    text = capsys.readouterr().out
    for needle in (ref, f'alias={LOG_ALIAS}', f'submitter={submitter}', 'effective_status=valid',
                   'verification_status=verified', f'consumers=task:{task_id}@web_fetch/verified'):
        assert needle in text
    _no_secret(space, listed.output, listed.metadata, payload, text)
    for path in Path(space.agent.home_paths.owner_home_dir, 'data', 'private_interactions', '.credential-ledger').iterdir():
        _no_secret(space, path.read_text())


# ---------------------------------------------------------------- scenario 7: 401 / 403 / unreachable


@pytest.mark.parametrize('kind', SPACES)
def test_401_marks_rejected_and_notifies_once_while_403_and_unreachable_do_not(tmp_path, monkeypatch, caplog, kind):
    space = _space(tmp_path, kind)
    _seen, accepted = _network(monkeypatch)
    accepted[''] = 401
    secret = _secret(kind, 'portal')
    ref = _submit(space, PORTAL, secret=secret)
    for status, outcome in ((403, 'forbidden'), ('unreachable', 'unreachable')):
        accepted[_bearer(secret)] = status
        result = _fetch(space, PORTAL + '/api/health')
        assert not result.ok
        auth = result.metadata['handler_details']['credential_authentication']
        assert auth['outcome'] == outcome and auth['password_rejected'] is False and auth['record_updated'] is False
        assert _row(space, ref)['verification_status'] == 'unverified'
        assert '凭据被拒' not in result.output
    notices_before = len(space.texts)
    accepted[_bearer(secret)] = 401
    rejected = _fetch(space, PORTAL + '/api/health')
    assert not rejected.ok and '凭据被拒(401)：' in rejected.output
    auth = rejected.metadata['handler_details']['credential_authentication']
    assert (auth['outcome'], auth['credential_ref'], auth['user_action_required']) == ('rejected', ref, True)
    assert _row(space, ref)['verification_status'] == 'rejected'
    assert '凭据被拒(401)' in caplog.text
    rejected_texts = [text for _target, text in space.texts[notices_before:] if '被拒' in text]
    assert len(rejected_texts) == 1 and ref in rejected_texts[0]
    # 之后的任务：池里没有可用凭据 → 匿名请求被 401 → 结构化“均不可用”诊断，不再重复通知。
    again = _fetch(space, PORTAL + '/api/health')
    assert not again.ok and '本空间该系统凭据均不可用' in again.output
    assert again.metadata['handler_details']['credential_space']['reason'] == 'unusable'
    explicit = _tool(space, 'web_fetch', {'url': PORTAL + '/api/health', 'credential_ref': ref})
    assert not explicit.ok
    from agent_py_agent.agent.user_space.task_credential_verification import (
        notify_credential_event,
        read_credential_notifications,
    )

    assert notify_credential_event(space.agent, 'rejected', _row(space, ref)) is False
    notices = [item for item in read_credential_notifications(space.agent.home_paths.owner_home_dir)
               if item['kind'] == 'rejected']
    assert len(notices) == 1 and notices[0]['delivery'] == 'delivered'
    assert len([text for _target, text in space.texts if '被拒' in text]) == 1
    _no_secret(space, rejected.output, again.output, explicit.output, rejected.metadata, space.texts, caplog.text)


@pytest.mark.parametrize('kind', SPACES)
def test_space_notifications_cover_submit_replace_revoke_expiry_and_are_deduplicated(tmp_path, kind):
    from agent_py_agent.agent.user_space.task_credential_groups import select_space_credential
    from agent_py_agent.agent.user_space.task_credential_verification import (
        read_credential_notifications,
    )

    space = _space(tmp_path, kind)
    ref1 = _submit(space, LOG_PORTAL, secret=_secret(kind, 'logs-1'), alias=LOG_ALIAS)
    ref2 = _submit(space, LOG_PORTAL, secret=_secret(kind, 'logs-2'), alias=LOG_ALIAS)
    revoked = _tool(space, 'request_credentials', {'operation': 'revoke', 'credential_ref': ref2})
    assert revoked.ok, revoked.output
    agent = space.agent
    reference, _scope = request_credential_card(agent, url=PORTAL, authentication='bearer',
                                                options=CredentialCardOptions(ttl_seconds=3600, expiry_warning_seconds=7200))
    row = _row(space, reference)
    body = {key: row[key] for key in ('reference', 'message_id', 'chat_id')}
    body.update(decision='submit', fields={'secret': _secret(kind, 'short')})
    space.secrets.append(body['fields']['secret'])
    if kind == 'group':
        body['submitter'] = {'actor_id': space.actor, 'chat_id': space.owner_id, 'current_group_member': True}
    assert resolve_private_interaction(agent, body, channel='feishu', actor_id=space.actor)['ok']
    for _ in range(3):
        assert select_space_credential(agent, PORTAL).credential_ref == reference
    notices = read_credential_notifications(agent.home_paths.owner_home_dir)
    summary = sorted((item['kind'], item['credential_ref']) for item in notices)
    assert summary == sorted([('submitted', ref1), ('submitted', ref2), ('replaced', ref1), ('revoked', ref2),
                              ('submitted', reference), ('expiring', reference)])
    assert all(item['delivery'] == 'delivered' for item in notices), [(i['kind'], i['delivery']) for i in notices]
    assert len(space.texts) == len(notices)
    assert {target for target, _text in space.texts} == {space.owner_id if kind == 'group' else _PRIVATE_ACTOR}
    _no_secret(space, notices, space.texts)


# ---------------------------------------------------------------- scenario 8: scale + bounds


@pytest.mark.parametrize('kind', SPACES)
def test_scale_fifty_systems_multi_account_selection_and_bounded_ledger(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.user_space import task_credential_verification as ledger_mod
    from agent_py_agent.agent.user_space.task_credential_groups import select_space_credential

    space = _space(tmp_path, kind)
    seen, accepted = _network(monkeypatch)
    systems, accounts = 50, 3
    refs: dict[int, list[str]] = {}
    secrets: dict[str, str] = {}
    for index in range(systems):
        url = f'https://sys{index:02d}.example.test/api'
        for account in range(accounts):
            secret = _secret(kind, f'sys{index}-acct{account}')
            if kind == 'group':
                ref = _submit(space, url, secret=secret, actor=_MEMBERS[account])
            else:
                # 单人空间的同系统多账号用不同别名区分；同人同别名的新卡视为轮换。
                ref = _submit(space, url, secret=secret, alias=f'sys{index:02d}-acct{account}')
            refs.setdefault(index, []).append(ref)
            secrets[ref] = secret
    _as(space, _MEMBERS[1] if kind == 'group' else space.actor)
    for index in range(systems):
        origin = credential_origin(f'https://sys{index:02d}.example.test/api')
        selected = select_space_credential(space.agent, ('origin', origin))
        assert selected.credential_ref == refs[index][-1] and selected.reason == 'most_recently_submitted'
        assert selected.known_count == accounts and selected.usable_count == accounts
    # R4：最近验证成功优先于最近提交；显式有效引用优先于两者。
    for index in range(0, systems, 10):
        verified = refs[index][0]
        accepted[_bearer(secrets[verified])] = 200
        result = _tool(space, 'web_fetch', {'url': f'https://sys{index:02d}.example.test/api', 'credential_ref': verified})
        assert result.ok, result.output
        origin = credential_origin(f'https://sys{index:02d}.example.test/api')
        assert select_space_credential(space.agent, ('origin', origin)).credential_ref == verified
        assert select_space_credential(space.agent, ('origin', origin), explicit_ref=refs[index][1]).reason == 'explicit'
        auto = _fetch(space, f'https://sys{index:02d}.example.test/health')
        assert auto.ok and seen[-1].headers['Authorization'] == _bearer(secrets[verified])
    ledger = _ledger(space)
    assert len(ledger['credentials']) == systems * accounts
    assert len(json.dumps(ledger, ensure_ascii=False)) < systems * accounts * 2048
    _no_secret(space, ledger)
    # 使用轨迹有界：同一凭据被 5×上限个不同任务使用，只保留最近上限条；合并窗口内重复不写盘。
    cap = ledger_mod.SPACE_CREDENTIAL_USAGE_TRAIL_ENTRIES
    target = refs[0][0]
    for run in range(cap * 5):
        assert ledger_mod.record_credential_usage(space.agent, credential_ref=target, origin='https://sys00.example.test:443',
            outcome='succeeded', consumer='run_command', task_id=f'task-{run}', job_id='')
    usage_file = ledger_mod.usage_path(space.agent.home_paths.owner_home_dir, target)
    before = usage_file.stat().st_mtime_ns
    for _ in range(50):
        ledger_mod.record_credential_usage(space.agent, credential_ref=target, origin='https://sys00.example.test:443',
            outcome='succeeded', consumer='run_command', task_id=f'task-{cap * 5 - 1}', job_id='')
    assert usage_file.stat().st_mtime_ns == before
    trail = ledger_mod.read_credential_usage(space.agent.home_paths.owner_home_dir, target)
    assert len(trail) == cap and trail[-1]['task_id'] == f'task-{cap * 5 - 1}'
    assert usage_file.stat().st_size < cap * 512
    # 通知外发箱与监控目标绑定同样有界。
    quota = ledger_mod._quota_of(space.agent)
    row = _row(space, target)
    for extra in range(ledger_mod.SPACE_CREDENTIAL_NOTIFICATION_ENTRIES + 64):
        ledger_mod.record_credential_notification(space.agent.home_paths.owner_home_dir, quota, kind='expiring', row=row,
                                                  extra=str(extra))
    assert len(ledger_mod.read_credential_notifications(space.agent.home_paths.owner_home_dir)) == \
        ledger_mod.SPACE_CREDENTIAL_NOTIFICATION_ENTRIES
    home = space.agent.home_paths.owner_home_dir
    for job in range(ledger_mod.SPACE_CREDENTIAL_JOB_BINDING_COUNT + 40):
        with quota.admission() as admission:
            ledger_mod.bind_job_credential_targets(home, f'job-{job}', [f'sys{job % systems:02d}-acct0'], admission=admission)
    jobs = ledger_mod.all_job_credential_targets(space.agent.home_paths.owner_home_dir)
    assert len(jobs) == ledger_mod.SPACE_CREDENTIAL_JOB_BINDING_COUNT
    with quota.admission() as admission, pytest.raises(ValueError):
        ledger_mod.bind_job_credential_targets(home, '../escape', ['x'], admission=admission)
