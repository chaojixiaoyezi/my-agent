"""验证前台治理授权和两个运维入口的实时计数。"""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.action_policy import ActionPolicyRequest, _approval_decision
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.approval_mode import (
    execute_approval_mode_operation,
    permission_config,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli import home_runtime_commands
from agent_py_agent.tests._tool_runtime_harness import canonical_test_call
from agent_py_agent.tests.test_runtime_db_recover_stale import _seed_run


@pytest.fixture
def agent(tmp_path):
    home = tmp_path / 'home'
    scoped = home_paths_with_owner(home_paths(home), resolve_owner_home(home, OwnerIdentity.local_main()))
    execute_approval_mode_operation(scoped, 'set', 'full-access')
    config = permission_config(AgentConfig(model_backend='echo', my_agent_home=str(home)), scoped)
    return SimpleAgent(config, tmp_path / 'project')


@pytest.mark.parametrize('entry,admits', [
    ('tui', True), ('feishu', True), ('unbound', False), ('group', False),
    ('subagent', False), ('ordinary', False), ('auto', False), ('missing_host_grant', False),
    ('missing_intent', False), ('investigation', False),
])
def test_governance_approval_is_bound_to_exact_host_grant(agent, entry, admits):
    owner = agent.home_paths.owner_id
    actor = None
    if entry in {'feishu', 'unbound', 'group'}:
        thread = agent.conversation_store.threads.get_or_create({
            'owner_id': owner, 'owner_home': str(agent.home_paths.owner_home_dir), 'canonical_user_id': owner,
            'channel': 'feishu', 'channel_user_id': 'administrator', 'channel_conversation_id': 'private-chat',
        })
        if entry != 'unbound':
            assert bind_admin_channel_identity(agent.home_paths.root, 'feishu', 'administrator')
        actor = HostChannelActor(owner, thread.thread_id, 'entry-request', 'feishu', 'private-chat', 'administrator')
    foreground = entry not in {'group', 'ordinary'}
    agent._current_run_params = RunParams(host_foreground_interactive=foreground, host_channel_actor=actor)
    snapshot = agent.tools.runtime_snapshot(run_id='run')
    if entry == 'subagent':
        snapshot = replace(snapshot, owner_type='subagent', snapshot_hash='')
    runtime = next(item for item in snapshot.runtimes if item.model_spec.name == 'runtime_governance')
    call = ToolCall('call', 'runtime_governance',
        {'action': 'set_maintenance_lock', 'admin_authorized': entry != 'missing_intent'},
        'native', runtime.model_spec.schema_hash, 'run', 'turn', 'attempt')
    request = ActionPolicyRequest(call, snapshot, agent.root, approval_mode='auto', admin_full_access=entry != 'auto',
                                  write_boundary={'foreground_admin_full_access': entry != 'missing_host_grant'})
    decision, applied = _approval_decision(request, runtime, 'dangerous', investigation=entry == 'investigation')
    assert not applied
    if admits:
        assert decision is None
        registered = agent.subagents.runtime_db.record_run_creation(
            owner_id=owner, goal='运行治理回归', conversation_task_id='task',
            thread_id='thread', run_id=snapshot.run_id, role='assistant',
        )
        actual = agent.tools.execute_tool(
            canonical_test_call(snapshot, 'runtime_governance', call.arguments, attempt_id=registered['attempt_id']),
            write_boundary={'host_foreground_interactive': True},
            runtime_snapshot=snapshot,
        )
        assert actual.result.ok, (actual.result.error_code, actual.result.metadata)
    else:
        assert decision.status == 'ask'
        assert not (runtime.handler.workspace / 'maintenance_lock.json').exists()


@pytest.mark.parametrize('entry', ['tool', 'cli'])
def test_tool_and_cli_settle_then_refresh_existing_gateway_state(agent, entry, monkeypatch, capsys):
    repo = agent.subagents.runtime_db
    run = _seed_run(repo, status='unknown', metadata={}, attempt_status='unknown')
    with repo.transaction() as conn:
        conn.execute('UPDATE agent_attempts SET started_at=1 WHERE agent_run_id=?', (run,))
    state = gateway_paths(agent).state
    write_json_file_atomic(state, {'pid': 101, 'unidentified_stale_attempts': 1, 'phase': 'ready'})
    if entry == 'tool':
        agent._current_run_params = RunParams(host_foreground_interactive=True)
        handler = agent.tools.tools['runtime_governance']
        outcome = handler.execute({'action': 'reconcile_apply', 'admin_authorized': True})
        assert outcome.ok, outcome.output
        result = json.loads(outcome.output)
    else:
        monkeypatch.setattr(home_runtime_commands, 'make_agent', lambda _: agent)
        assert home_runtime_commands.cmd_runtime_stale_attempts(SimpleNamespace(settle=True, json=True)) == 0
        result = json.loads(capsys.readouterr().out)
    assert result['settled_agent_run_ids'] == [run]
    assert result['remaining_unidentified_stale_attempts'] == 0
    assert result['gateway_state_refresh'] == {'status': 'refreshed'}
    assert json.loads(state.read_text()) == {'pid': 101, 'unidentified_stale_attempts': 0, 'phase': 'ready'}


@pytest.mark.parametrize('filters', [{'run_ids': ['exact-run']}, {'limit': 1}, {'cursor': ''}, {'run_ids': []}])
def test_filtered_apply_does_not_settle_unrelated_attempt(agent, filters):
    repo = agent.subagents.runtime_db
    run = _seed_run(repo, status='unknown', metadata={}, attempt_status='unknown')
    with repo.transaction() as conn:
        conn.execute('UPDATE agent_attempts SET started_at=1 WHERE agent_run_id=?', (run,))
    agent._current_run_params = RunParams(host_foreground_interactive=True)
    handler = agent.tools.tools['runtime_governance']
    state = gateway_paths(agent).state
    snapshot = {'pid': 101, 'unidentified_stale_attempts': 1}
    write_json_file_atomic(state, snapshot)
    arguments = {'action': 'reconcile_apply', 'admin_authorized': True, **filters}
    assert str(handler.workspace) not in handler.effective_write_roots(arguments, None, agent.root)
    outcome = handler.execute(arguments)
    assert outcome.ok, outcome.output
    assert 'settled_agent_run_ids' not in json.loads(outcome.output)
    assert repo.current_attempt(run)['status'] == 'unknown'
    assert json.loads(state.read_text()) == snapshot
