"""foreach 配置被拒时说清哪个字段、收到的值和正确写法。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.workflows import batching
from agent_py_agent.agent.workflows.batching import ForeachInvalid


@pytest.mark.parametrize(("config", "fragment"), [
    ({"from": "inputs.rows", "on_batch_error": "skip"}, "on_batch_error 只能是 fail_fast、continue、collect_errors"),
    ({"from": "inputs.rows", "on_item_error": "ignore"}, "on_item_error 只能是"),
    ({"from": "inputs.rows", "mode": "reduce"}, "mode 只能是 map、aggregate"),
    ({"from": "inputs.rows", "retry": 1}, "foreach 不支持字段 retry"),
    ("inputs.rows", "foreach 必须是 JSON 对象"),
])
def test_foreach_rejections_name_field_value_and_example(config, fragment):
    with pytest.raises(ForeachInvalid) as failure:
        batching.validate_foreach(config)
    assert fragment in str(failure.value) and '"from": "inputs.hosts"' in str(failure.value)


