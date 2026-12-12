"""记忆召回范围只接受宿主类型化范围，自动召回沿同一冻结范围过滤。"""
import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.memory_store.jsonl import MemoryRecord
from agent_py_agent.agent.memory_store.recall import MemoryRecallScope


def record(scope, key):
    return MemoryRecord('user', 'scope fixture', kind='fact', attributes={'scope_type': scope, 'scope_key': key})


def test_only_typed_host_scope_is_accepted():
    with pytest.raises(TypeError, match='MemoryRecallScope'):
        RunParams(memory_recall_scope={'project': 'forged'})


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
