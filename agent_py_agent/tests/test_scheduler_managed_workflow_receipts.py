"""以真实宿主工具调用检验托管操作回执和业务工作流重领。"""
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
from agent_py_agent.tests.test_scheduler_script_tool_monitor import _paused_workflow_monitor
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS


def _case(tmp_path, owner):
    from agent_py_agent.agent.workflows.reference_sources import WorkflowManagementService

    provider, user = ('local', 'main') if owner == 'tui-local-main' else ('feishu', 'ou_monitor_fixture')
    case = _paused_workflow_monitor(tmp_path/'ws', tmp_path/'home', provider, user)
    case.scripts.save_script(case.script, 'print(\'{"_pause_for_resume": true}\')', expected_revision=1)
    tool = case.agent.tools.tools['workflows']
    home = case.agent.home_paths
    actor = SimpleNamespace(owner_id=home.owner_id)
    service = WorkflowManagementService(home.owner_home_dir, owner_id=home.owner_id,
                                       authorize=lambda principal, action, ref: principal is actor)
    tool.business_binding_provider = lambda: (service, actor)
    create = tool.execute({'action': 'workflows.create', 'idempotency_key': 'create-wait',
        'definition': {'descriptor': {'id': 'business_wait', 'name': '等候用户', 'kind': 'workflow',
            'access_targets': [], 'data_sources': [], 'credential_refs': [], 'io_contract': {}},
            'steps': [{'step_id': 'step', 'name': '核对', 'mode': 'deterministic_script', 'script_id': case.script.id}]},
        'scope': {'scope_mode': 'owner_global', 'space_ids': []}})
    assert create.ok, create.output
    return case


def _arguments(action):
    if action == 'workflows.run':
        return {'action': action, 'workflow_ref': 'business_wait', 'idempotency_key': 'managed-workflow-once'}
    return {'action': action, 'workflow_id': 'wf_pause'}


def _run_unpinned(case, action):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.agent_core.tool_only_execution import execute_tool_work
    from agent_py_agent.agent.runtime_db.execution_mode import ExecutionMode
    from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import _waiting_due_round

    agent = case.agent
    repo = agent.scheduler_repository
    run = _waiting_due_round(agent, repo, repo.get_job(case.job_id))
    params = RunParams(request_id=run['run_id'], run_id=run['run_id'], task_id=run['run_id'],
                       root_user_prompt='核对', source='scheduler_tool',
                       task_attributes={'conversation_thread_id': run['thread_id']})
    execution, output = execute_tool_work(agent, params, tool_name='workflows', arguments=_arguments(action))
    assert execution.result.ok, output
    key = json.loads(output)['workflow_run_id']
    assert key != round_workflow_run_id(run['run_id'], run['claim_epoch'])
    assert WorkflowRunStore(agent.home_paths.owner_home_dir).load_run(key).status == 'paused_for_resume'
    assert agent.subagents.execution_mode is ExecutionMode.MANAGED
    with closing(sqlite3.connect(agent.local_store.db_path)) as local:
        assert not local.execute("SELECT 1 FROM tool_operations WHERE tool='workflows'").fetchone()
    return run, key


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('action', ['run', 'workflows.run'])
def test_real_managed_workflow_receipt_preserves_unpinned_wait(tmp_path, owner, action):
    case = _case(tmp_path, owner)
    try:
        run, key = _run_unpinned(case, action)
        facts = case.agent.scheduler_service.round_supervision.observe(run)
        assert facts.wait and key in facts.cursor
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize('owner', OWNERS)
def test_incomplete_managed_workflow_receipt_defers_observation(tmp_path, owner):
    from agent_py_agent.agent.conversation.task_resources import PartialEvidence
    from agent_py_agent.agent.scheduler.watchdog import LEGACY_HEADER_MAX_BYTES

    case = _case(tmp_path, owner)
    try:
        run, key = _run_unpinned(case, 'run')
        with closing(sqlite3.connect(case.agent.subagents.runtime_db.db_path)) as conn:
            operation_id, raw = conn.execute(
                "SELECT operation_id,outcome_json FROM tool_operations WHERE operation_type='workflows'").fetchone()
            payload = json.loads(raw)
            assert payload['result']['externalized']['ref']
            # 旧版外置回执只有 blob 引用，超限回执即使内含有效编号也不能解析正文。
            legacy = {**payload, 'result': {**payload['result'], 'redacted_input': {}, 'result_envelope': {}}}
            oversized = {**payload, 'padding': 'x' * LEGACY_HEADER_MAX_BYTES}
            assert key in json.dumps(oversized)
            for incomplete in (legacy, oversized):
                conn.execute('UPDATE tool_operations SET outcome_json=? WHERE operation_id=?',
                             (json.dumps(incomplete), operation_id))
                conn.commit()
                with pytest.raises(PartialEvidence, match='^workflow_receipt_incomplete$'):
                    case.agent.scheduler_service.round_supervision.observe(run)
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()




