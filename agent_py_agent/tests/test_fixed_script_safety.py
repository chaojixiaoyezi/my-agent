"""同一条固定脚本链覆盖普通 TUI 和飞书私聊的抽屉、诊断与旧输出合同。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.tests.test_space_shared_credential_pool import _space, _tool


@pytest.fixture(params=("main", "user"), ids=("local-main", "feishu-user"))
def space(tmp_path, request):
    return _space(tmp_path, request.param)


def test_declared_outputs_checked_for_unversioned_stdout(space):
    owner = Path(space.agent.home_paths.owner_home_dir)
    descriptor = AssetDescriptor.from_dict({
        "id": "count_rows", "kind": "script", "name": "行数",
        "io_contract": {"outputs": ["count"], "output_types": {"count": "integer"}},
    })
    ScriptStore(owner).save_script(descriptor, "import json, sys\nsys.stdout.write(json.load(sys.stdin)['text'])")
    observed = []
    for text in ('{}', '{"count":true}', '', '{"count":5}'):
        result = _tool(space, "scripts", {"action": "run", "script_id": "count_rows", "inputs": {"text": text}})
        receipt = json.loads(result.output)
        assert receipt["started"] is True and receipt["exit_code"] == 0
        observed.append((result.ok, receipt["error_code"]))
        if text and not result.ok:
            assert "count" in receipt["error_message"]
    assert observed == [
        (False, "SCRIPT_MISSING_OUTPUT_KEYS"), (False, "SCRIPT_OUTPUT_TYPE_MISMATCH"),
        (False, "SCRIPT_INVALID_JSON"), (True, ""),
    ]
