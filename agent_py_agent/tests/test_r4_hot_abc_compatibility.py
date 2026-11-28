"""真实工具投影和消息适配器保留原有自定义容器合同。"""

from collections import UserDict, UserList
from collections.abc import Mapping, Sequence
from types import MappingProxyType

import pytest

from agent_py_agent.agent.agent_core.tool_loop.round_execution import (
    _task_progress_projection_from_mapping,
)
from agent_py_agent.agent.backends import message_adapter
from agent_py_agent.agent.common import mapping_types
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_history_call,
    canonical_history_result,
)


class VirtualMapping:
    def __init__(self, values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


class VirtualSequence:
    def __init__(self, values):
        self.values = values

    def __len__(self):
        return len(self.values)

    def __getitem__(self, index):
        return self.values[index]


Mapping.register(VirtualMapping)
Sequence.register(VirtualSequence)


@pytest.mark.parametrize("shape", [dict, UserDict, VirtualMapping, MappingProxyType])
def test_tool_progress_mapping_keeps_original_nested_projection(shape):
    original = shape({"state": "pending"})
    projected = _task_progress_projection_from_mapping({"task_progress_projection": original})
    assert projected is original
    if isinstance(original, (dict, UserDict)):
        projected["state"] = "applied"
        assert original["state"] == "applied"


@pytest.mark.parametrize("shape", [list, tuple, UserList, VirtualSequence])
def test_message_adapter_keeps_tool_result_batches(shape):
    call = canonical_history_call("read_file", {"path": "README.md"}, call_id="fixture-call")
    result = canonical_history_result(call, "fixture output")
    adapter = message_adapter.AnthropicMessageAdapter()
    expected = adapter.to_provider_messages([[result]])
    block = expected[0]["content"][0]
    assert block["type"] == "tool_result" and block["tool_use_id"] == "fixture-call"
    assert block["content"].splitlines()[-1] == "fixture output"
    assert adapter.to_provider_messages([shape([result])]) == expected


def test_builtin_hot_inputs_bypass_abc(monkeypatch):
    class ForbiddenMeta(type):
        def __instancecheck__(cls, instance):
            raise AssertionError("shared ABC checked for a concrete container")

    class Forbidden(metaclass=ForbiddenMeta):
        pass

    monkeypatch.setattr(mapping_types, "Mapping", Forbidden)
    monkeypatch.setattr(message_adapter, "Sequence", Forbidden)
    projection = {"state": "pending"}
    assert _task_progress_projection_from_mapping({"task_progress_projection": projection}) is projection
    assert mapping_types.is_mapping(MappingProxyType(projection))
    call = canonical_history_call("read_file", {"path": "README.md"}, call_id="fixture-call")
    result = canonical_history_result(call, "fixture output")
    assert message_adapter._as_tool_results([result]) == [result]
    assert message_adapter._as_tool_results((result,)) == [result]
