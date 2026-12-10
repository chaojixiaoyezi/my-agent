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


@pytest.mark.parametrize('owner', OWNERS)
def test_business_run_retry_after_recorded_tool_call_never_reexecutes(tmp_path, owner, monkeypatch):
    import hashlib

    from agent_py_agent.agent.agent_core import _tool_loop_service, tool_only_execution
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.tooling.workflows_tool import _PINNED_WORKFLOW_RUN_ID
    from agent_py_agent.tests.test_scheduler_script_tool_monitor import (
        _assert_single_unknown_notice,
    )

    case = _case(tmp_path, owner)
    agent = case.agent
    repo = agent.scheduler_repository
    job = repo.get_job(case.job_id)
    args = _arguments('workflows.run')
    rule = {'id': 'probe', 'name': '核对', 'use_llm': False, 'tool': {'name': 'workflows', 'arguments': args},
            'schedule': {'kind': 'every', 'every_seconds': 60, 'anchor_at': 1000, 'timezone': 'UTC'}}
    repo.update_job(case.job_id, patch={'rules': [rule]}, expected_version=job['version'], now=900)
    calls, receipts = [], []
    execute = tool_only_execution.execute_tool_work
    record = _tool_loop_service._record_tool_call

    def counted(host, params, *, tool_name, arguments, read_only=False):
        calls.append(_PINNED_WORKFLOW_RUN_ID.get())
        return execute(host, params, tool_name=tool_name, arguments=arguments, read_only=read_only)

    def interrupted(host, entry):
        record(host, entry)
        if not receipts and entry.call.tool_name == 'workflows':
            assert entry.result.ok, entry.result
            receipts.append(json.loads(entry.result.output)['workflow_run_id'])
            raise BackgroundAdmissionClosed('合成：工具回执已提交，调度回执尚未写入')

    monkeypatch.setattr(tool_only_execution, 'execute_tool_work', counted)
    monkeypatch.setattr(_tool_loop_service, '_record_tool_call', interrupted)
    try:
        agent.scheduler_service.enqueue_ready_runs(now=1000)
        (queued,) = repo.queued_runs(now=1000)
        run_id = queued['run_id']
        case.scheduler.tick(now=1001)
        assert receipts and not repo.get_active_run(run_id).get('structured_result')
        case.scheduler.tick(now=1040)
        assert len(calls) == 1
        assert calls == [round_workflow_run_id(run_id, 1)]
        expected = hashlib.sha256((agent.home_paths.owner_id + '\0workflows.run\0' + args['idempotency_key']).encode()).hexdigest()
        assert receipts == [expected] and WorkflowRunStore(agent.home_paths.owner_home_dir).load_run(expected).status == 'paused_for_resume'
        archived, = repo.history(job_id=case.job_id)[0]
        assert archived['run_id'] == run_id and archived['status'] == 'unknown'
        assert archived['error_code'] == 'SCHEDULER_RUN_OUTCOME_UNKNOWN' and not archived.get('reexecutable')
        assert repo.get_active_run(run_id) is None
        item, = repo.get_job(case.job_id)['attention']['uncertain']
        assert item['scheduler_run_id'] == run_id and not item['workflow_run_id'] and item['decision'] is None
        _assert_single_unknown_notice(case, 'local' if owner == 'tui-local-main' else 'feishu', run_id)
        agent.scheduler_service.enqueue_ready_runs(now=1120)
        later, = repo.queued_runs(now=1120)
        assert later['run_id'] != run_id and not later.get('makeup_for')
    finally:
        agent.scheduler_service.monitor_pool.shutdown()


@pytest.mark.parametrize('owner', OWNERS)
def test_business_retry_projects_existing_earlier_scheduler_pin(tmp_path, owner):
    from agent_py_agent.agent.scheduler.tool_work import _lookup_prior_workflow_attempt
    from agent_py_agent.agent.tooling.workflows_tool import pinned_workflow_run_id

    case = _case(tmp_path, owner)
    try:
        claim = SimpleNamespace(run_id='srun_prior_pin')
        pin = round_workflow_run_id(claim.run_id, 1)
        with pinned_workflow_run_id(pin):
            result = case.agent.tools.tools['workflows'].execute(_arguments('run'))
        assert result.ok and json.loads(result.output)['workflow_run_id'] == pin
        alias = {'name': 'workflows', 'arguments': {**_arguments('workflows.run'), 'workflow_ref': 'wf_pause'}}
        state, key, projected = _lookup_prior_workflow_attempt(case.agent, claim, alias, active_run={'claim_epoch': 2})
        assert key == pin and projected is not None
        record, outcome = projected
        assert record.status == 'paused_for_resume' and outcome.result_envelope['workflow_run_id'] == pin
        assert state == ('resumable_pause' if record.needs_repair else 'settled')
    finally:
        case.agent.scheduler_service.monitor_pool.shutdown()
