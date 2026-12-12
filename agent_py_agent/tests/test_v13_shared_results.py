"""动作的结果可以同形，但任何可变字段都不能跨动作共享。"""

import pytest

from agent_py_agent.agent.gateway_parts.business_api_v13 import v13_validate_result
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.schemas import closed


def _mutable_ids(value):
    if isinstance(value, (dict, list)):
        yield id(value)
        for item in value.values() if isinstance(value, dict) else value:
            yield from _mutable_ids(item)


def _check_results(actions, expected, valid, invalid):
    seen = set()
    for action in actions:
        assert action.result_schema == expected
        ids = set(_mutable_ids(action.result_schema))
        assert not ids.intersection(seen) and not ids.intersection(
            _mutable_ids(action.params_schema)
        )
        seen.update(ids)
        assert v13_validate_result(action.name, valid) == valid
        with pytest.raises(HostAPIError, match="INVALID_SCHEMA"):
            v13_validate_result(action.name, invalid)


def test_scm_results():
    from agent_py_agent.agent.gateway_parts.business_api_v13_gap158_w7 import V13_ACTIONS

    actions = {a.name: a for a in V13_ACTIONS}
    paths = actions["scm.stage"].params_schema["properties"]["paths"]
    expected = closed(
        {
            "succeeded": paths,
            "failed": {
                "type": "array",
                "items": {"$ref": "#/$defs/ScmPathFailure"},
                "maxItems": 200,
            },
            "repo_seq": {"type": "integer", "minimum": 0},
        }
    )
    valid = {"succeeded": ["a"], "failed": [], "repo_seq": 0}
    _check_results(
        [actions[f"scm.{op}"] for op in ("stage", "unstage", "discard")],
        expected,
        valid,
        {**valid, "repo_seq": -1},
    )
