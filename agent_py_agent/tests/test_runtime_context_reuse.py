"""快照每轮读取动态声明，归档复用只覆盖不含用户数据的公共错误目录。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core.runtime import loop_support
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import BaseTool
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_runtime_policy,
)


@pytest.fixture(params=["tui", "feishu"])
def owner(tmp_path, request):
    options = {} if request.param == "tui" else {
        "my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user", "my_agent_owner_id": "test-user",
    }
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo", **options)
    return SimpleAgent(config, tmp_path)


class _DynamicTool(BaseTool):
    runtime_policy = make_test_runtime_policy()

    def __init__(self, description):
        self.description = description
        self.reads = 0

    @property
    def model_spec(self):
        self.reads += 1
        return make_test_model_spec("dynamic_example", description=self.description)


def test_snapshot_reads_one_live_declaration_per_round(owner):
    registry = owner.tools
    tool = _DynamicTool("第一版")
    registry.register(tool)
    tool.reads = 0
    request = loop_support.RuntimeContextRequest("检查目录", None, None, allowed_tools=["dynamic_example"])

    def freeze(run_id):
        return loop_support._frozen_tool_snapshot(owner, replace(request, run_id=run_id))

    first = freeze("first")
    assert first.runtime("dynamic_example").model_spec.description == "第一版"
    assert tool.reads == 1
    tool.description = "第二版"
    second = freeze("second")
    assert tool.reads == 2
    assert second.runtime("dynamic_example").model_spec.description == "第二版"
    assert first.catalog_specs[0].description == "第一版"
    registry.disabled_tool_names.add("dynamic_example")
    assert freeze("disabled").runtime("dynamic_example") is None
    registry.disabled_tool_names.remove("dynamic_example")
    replacement = _DynamicTool("替换实现")
    registry.update_tools({"dynamic_example": replacement})
    assert freeze("replaced").runtime("dynamic_example").handler is replacement
    registry.update_tools({"dynamic_example": None})
    assert freeze("removed").runtime("dynamic_example") is None
