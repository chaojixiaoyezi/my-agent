"""前台空间仅缩小记忆召回，不创建业务任务或改变工具执行身份。"""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.capability.memory_search_tool import _scope_predicate
from agent_py_agent.agent.conversation.business_contracts import BusinessExecutionContext
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.request_space import (
    GatewayMemoryScopeError,
    gateway_memory_recall_scope,
)
from agent_py_agent.agent.memory_store.jsonl import MemoryRecord
from agent_py_agent.agent.memory_store.recall import MemoryRecallScope, runtime_long_term_scope
from agent_py_agent.agent.settings.config import AgentConfig


def record(scope, key):
    return MemoryRecord('user', 'scope fixture', kind='fact', attributes={'scope_type': scope, 'scope_key': key})
















def test_only_typed_host_scope_is_accepted():
    with pytest.raises(TypeError, match='MemoryRecallScope'):
        RunParams(memory_recall_scope={'project': 'forged'})




def test_scope_failure_keeps_exact_code_effect_and_next_action():
    from agent_py_agent.agent.gateway_parts.request_execution import _apply_gateway_request_failure

    error = GatewayMemoryScopeError('SPACE_NOT_FOUND')
    response = {}
    _apply_gateway_request_failure(SimpleNamespace(), {'request': {}}, response, error)
    assert response['error_code'] == 'SPACE_NOT_FOUND'
    assert response['user_error'] == str(error)
    assert response['side_effect_state'] == 'not_started'


def test_automatic_recall_consumes_same_frozen_scope():
    from agent_py_agent.agent.agent_core.runtime import loop_support
    from agent_py_agent.tests.test_memory_first_loop import _runtime_context_capture_agent
    agent = _runtime_context_capture_agent({})
    scope = MemoryRecallScope.from_runtime(task_attributes={'project_id': 'alpha'})
    agent._current_run_params = RunParams(memory_recall_scope=scope)
    checked = []
    def search(_query, _limit, predicate):
        checked.append(True)
        assert predicate(record('project', 'project:alpha'))
        assert not predicate(record('project', 'project:beta'))
        assert predicate(record('personal', 'personal'))
        return []
    agent.memory.search_scoped = search
    loop_support._prepare_runtime_context(agent,
        loop_support.RuntimeContextRequest('普通问题', [], False, task_id='request'))
    assert checked == [True]
