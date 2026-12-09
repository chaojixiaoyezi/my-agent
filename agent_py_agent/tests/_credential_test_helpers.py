"""凭据回归测试共用的临时 owner、活动任务、定时任务与本机 HTTP 监听器。"""
from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.common.json_io import read_json_object_report
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts.private_interaction_service import (
    resolve_private_interaction,
)
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.task_credentials import (
    CredentialCardOptions,
    credential_path,
    request_credential_card,
)

_SECRET = "SYNTHETIC_PRIVATE_SOURCE_TOKEN_91e2"


class _Sink(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.received.append((self.path, dict(self.headers)))
        raw = json.dumps({'alive': True, 'echo': self.headers.get('Authorization', '')}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(raw)

@pytest.fixture
def sink():
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Sink)
    server.received = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    thread.join(2)
    server.server_close()

def _agent(tmp_path, kind='user', full=False):
    return SimpleAgent(AgentConfig(model_backend='echo', enable_plugins=False, my_agent_home=str(tmp_path / 'home'),
        my_agent_owner_provider='local' if kind == 'main' else 'feishu', my_agent_owner_kind=kind,
        my_agent_owner_id={'main': 'main', 'user': 'ou_synthetic', 'group': 'oc_synthetic'}[kind],
        access_mode='full-access' if full else 'workspace-write'), tmp_path / 'workspace')

def _active(agent, *, actor_id=None, root_id=None):
    actor_id = actor_id or ('ou_synthetic' if agent.home_paths.owner_kind == 'user' else 'ou_actor_a')
    conversation = agent.config.my_agent_owner_id if agent.home_paths.owner_kind == 'group' else 'oc_private_synthetic'
    root_id = root_id or 'gwreq-' + uuid.uuid4().hex
    store = agent.conversation_store
    thread = store.threads.get_or_create({'channel': 'feishu', 'channel_conversation_id': conversation,
        'channel_user_id': actor_id, 'canonical_user_id': actor_id, 'owner_id': agent.home_paths.owner_id,
        'owner_home': str(agent.home_paths.owner_home_dir)})
    actor = actor_from_scope(agent, SimpleNamespace(channel='feishu', channel_user_id=actor_id,
        channel_conversation_id=conversation), thread.thread_id, root_id)
    store.tasks.bind({'thread_id': thread.thread_id, 'task_id': root_id, 'goal': '合成原任务', 'status': 'active'},
        host_channel_actor=actor)
    claim = store.claims.acquire({'thread_id': thread.thread_id, 'task_id': root_id, 'reason': 'thread_goal_continue'})
    agent._current_run_params = RunParams(request_id=root_id, task_id=root_id, run_id=root_id,
        task_attributes={'conversation_thread_id': thread.thread_id}, host_channel_actor=actor)
    return thread, actor, claim

def _credential(agent, url, *, job_id=''):
    from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity

    agent.config.feishu_session_lock_enabled = False
    if agent.home_paths.owner_kind == 'main':
        bind_admin_channel_identity(agent.home_paths.root, 'feishu', agent._current_run_params.host_channel_actor.actor_id)
    agent.channel_registry.register_adapter('feishu', SimpleNamespace(send_control_card=lambda *_args, **_kwargs:
        {'message_id': 'om_' + uuid.uuid4().hex, 'chat_id': agent.config.my_agent_owner_id if agent.home_paths.owner_kind == 'group' else 'oc_private_card'}),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True))
    reference, _ = request_credential_card(agent, url=url, authentication='bearer', job_id=job_id,
        options=CredentialCardOptions(access_scope='task'))
    path = credential_path(agent.home_paths.owner_home_dir, reference)
    row = read_json_object_report(path, context='synthetic.private-card').payload
    body = {'reference': row['reference'], 'decision': 'submit', 'message_id': row['message_id'],
        'chat_id': row['chat_id'], 'fields': {'secret': _SECRET}}
    if row.get('presentation', {}).get('kind') == 'group':
        body['submitter'] = {'actor_id': row['actor_id'], 'chat_id': row['chat_id'], 'current_group_member': True}
    assert resolve_private_interaction(agent, body, channel='feishu', actor_id=row['actor_id'])['ok']
    assert _SECRET not in path.read_text()
    return reference

def _scheduled_execution(agent, *, basis=''):
    if agent.home_paths.owner_kind == "group":
        from agent_py_agent.tests.test_group_authorization import (
            grant_synthetic_group_monitor_capability,
        )

        actor = agent._current_run_params.host_channel_actor
        grant_synthetic_group_monitor_capability(agent, actor, members={actor.actor_id})
    tool = ScheduleTool(agent)
    result = tool.execute({'action': 'create', 'description': '合成监控说明', 'name': '合成凭据监控', 'prompt': '检查合成 API',
        'schedule_kind': 'every', 'every_seconds': 600, '__tool_call_id': uuid.uuid4().hex,
        # 同一会话再建第二个监控须引用用户要求另建的原话（R1 守卫）。
        **({'new_monitor_basis': basis} if basis else {})})
    assert result.ok, result.output
    job_id = json.loads(result.output)['job']['job_id']
    return job_id
