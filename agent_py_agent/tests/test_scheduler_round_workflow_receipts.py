"""用轮次原有的审批、流式事件与工作流回执识别合法等待。"""
import json
import time

import pytest

from agent_py_agent.agent.conversation.task_resources import decision
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _round


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('status', ['paused_for_resume', 'waiting_for_agent'])
@pytest.mark.parametrize('source', ['round', 'invocation', 'inspection', 'unrelated'])
def test_tool_started_workflow_wait_is_bound_to_its_round(tmp_path, owner, status, source):
    from agent_py_agent.agent.local_storage.tool_operations import (
        ToolOperationClaimRequest,
        ToolOperationCompletionRequest,
        new_tool_operation_holder,
    )
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
    agent, _, _, run = _round(tmp_path, owner)
    from uuid import uuid4

    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
    from agent_py_agent.agent.tooling.tool_operation_coordinator import _result_payload
    key = 'wf_' + uuid4().hex
    folder = WorkflowRunStore(agent.home_paths.owner_home_dir).run_dir(key)
    folder.mkdir(parents=True)
    (folder / 'run.json').write_text(json.dumps({'workflow_run_id': key, 'status': status}))
    owner_id = agent.home_paths.owner_id
    op_run = run['run_id']
    if source == 'invocation':
        runtime = agent.subagents.runtime_db
        if runtime.get_task(op_run) is None:
            runtime.create_task(owner_id=owner_id, task_id=op_run, thread_id=run['thread_id'])
        tree = runtime.create_task_run(task_id=op_run)
        op_run = runtime.create_agent_run(task_run_id=tree['task_run_id'], role='main',
                                          run_id='invocation-' + uuid4().hex)['run_id']
        assert op_run != run['run_id']
    elif source == 'unrelated':
        op_run = 'other-round'
    action = 'inspect_run' if source == 'inspection' else 'run'
    record = agent.local_store.claim_tool_operation(ToolOperationClaimRequest(owner_id=owner_id, run_id=op_run,
        task_id=run['run_id'], operation_id='wf-start', tool='workflows', args_hash='synthetic',
        idempotency_key='workflow-once', idempotency_scope='operation', idempotency_namespace='wd-review',
        holder=new_tool_operation_holder(), lease_expires_at=time.time()+60)).record
    agent.local_store.finish_tool_operation(ToolOperationCompletionRequest(owner_id=owner_id, run_id=op_run,
        operation_id=record.operation_id, holder_id=record.holder_id, generation=record.generation, status='succeeded',
        result=_result_payload(ToolHandlerOutcome(tool='workflows', ok=True, output='',
            result_envelope={'workflow_run_id': key, 'status': status}), redacted_input={'action': action})))
    facts = agent.scheduler_service.round_supervision.observe(run)
    assert facts.wait == (source in ('round', 'invocation'))
    if facts.wait:
        assert decision(run, facts, run['watchdog']['check_at'] + 301) == 'waiting'
