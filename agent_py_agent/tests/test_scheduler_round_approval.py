"""用轮次原有的审批、流式事件与工作流回执识别合法等待。"""
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.task_resources import decision
from agent_py_agent.tests.test_scheduler_stall_watchdog import OWNERS, _round


@pytest.mark.parametrize('owner', OWNERS)
def test_pending_interactive_approval_is_waiting_before_tool_start(tmp_path, owner):
    from agent_py_agent.agent.contracts.tool_approval import build_tool_approval_request
    from agent_py_agent.agent.conversation.agent_tool_approval import publish_agent_tool_approval
    from agent_py_agent.agent.conversation.tool_approval_scope import _main_claim_scope_id
    from agent_py_agent.agent.tooling.runtime_contracts import ToolCall

    agent, _, _, run = _round(tmp_path, owner)
    store = agent.conversation_store
    thread, task = run['thread_id'], run['run_id']
    scope = _main_claim_scope_id(store.tasks.load(task), store.threads.load(thread))
    claim = store.claims.acquire({'thread_id': thread, 'claim_scope_id': scope or thread, 'task_id': task,
                                  'reason': 'scheduler_triggered', 'lease_seconds': 1800})
    assert claim
    agent._current_run_params = None
    agent.delivery_service.deliver_control_card = lambda *args, **kwargs: SimpleNamespace(
        ok=True, message_id='card', chat_id='synthetic-chat', error_code='')
    request = build_tool_approval_request(ToolCall(call_id='approval-call', tool_name='controlled_exec',
        arguments={}, source_protocol='native', schema_hash='sha256:approval', run_id=task, turn_id='turn',
        attempt_id='approval-attempt'), request_id='approval-message', round_number=1, call_index=1, description='等待本轮确认')
    handle = publish_agent_tool_approval(agent, run_id=task, thread_id=thread, request_value=request)
    assert handle.path.is_file()
    facts = agent.scheduler_service.round_supervision.observe(run)
    assert facts.wait and decision(run, facts, time.time() + 300) == 'waiting'
