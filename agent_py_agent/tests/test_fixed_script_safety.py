"""同一条固定脚本链覆盖普通 TUI 和飞书私聊的抽屉、诊断与旧输出合同。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.scheduler.pre_script import observation_from_result, pre_script_block
from agent_py_agent.tests.test_space_shared_credential_pool import (
    PORTAL,
    _no_secret,
    _space,
    _submit,
    _tool,
)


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


def test_real_stderr_tail_reaches_summary_and_monitor(space):
    owner = Path(space.agent.home_paths.owner_home_dir)
    _submit(space, PORTAL, secret="SYNTHETIC_DIAGNOSTIC_VALUE")
    ScriptStore(owner).save_script(
        AssetDescriptor(id="diagnose", kind="script", name="诊断"),
        "import json, os, sys\n"
        "print('begin', 'd' * 20000, file=sys.stderr)\n"
        "with open(os.environ['MY_AGENT_CREDENTIAL_FILE']) as fh:\n"
        "    print('context', json.load(fh)['values']['secret'], file=sys.stderr)\n"
        "print('同步失败，游标无效', file=sys.stderr)\n"
        "sys.exit(23)\n",
    )
    result = _tool(space, "scripts", {"action": "run", "script_id": "diagnose", "credentials": [PORTAL]})
    assert not result.ok and result.error_code == "SCRIPT_EXIT_NONZERO"
    receipt = json.loads(result.output)
    preview = receipt["escalation_context"]["stderr_preview"]
    assert preview.startswith("begin") and len(receipt["stderr_tail"]) <= 4096
    assert receipt["stderr_tail"].endswith("同步失败，游标无效\n")
    assert "context" in receipt["stderr_tail"]
    assert receipt["error_message"] == "脚本执行失败（退出码 23）：同步失败，游标无效"
    observation = observation_from_result(result.ok, {**receipt, "stderr": preview})
    assert observation["status"] == "failed" and observation["stderr_tail"].endswith("同步失败，游标无效\n")
    block = pre_script_block("diagnose", observation)
    assert "同步失败，游标无效" in block
    _no_secret(space, result.output, block)
