"""脚本试跑必须由宿主隔离。正式启动后的未知效果和同参拦截仍是两种回执。"""
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core._tool_loop_service import _mark_unknown_outcome_halt
from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.assets.descriptor import AssetDescriptor, DataSourceSpec
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.tests import test_space_shared_credential_pool as pool
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call


def _managed_run(space, args):
    agent = space.agent
    current = agent._current_run_params
    run_id = str(current.run_id)
    task_id = str(current.task_id or run_id)
    return execute_registry_test_call(
        agent.tools, "scripts", args, call_id="call-" + uuid.uuid4().hex, run_id=run_id,
        write_boundary={**write_boundary_with_runtime_ledger(agent, current), "task_id": task_id},
        trusted_run_context={"run_scope": {"run_id": run_id, "task_id": task_id}}, register_with=agent,
    )


def _halt(space, args, result):
    params = SimpleNamespace(repeated_failure_halt=None, unknown_outcome_halt=None, tool_context=[],
                             tool_runtime_snapshot=space.agent.tools.runtime_snapshot(
                                 run_id=space.agent._current_run_params.run_id))
    call = SimpleNamespace(tool_name="scripts", arguments=args)
    _mark_unknown_outcome_halt(space.agent, SimpleNamespace(params=params, call=call, result=result))
    return params.unknown_outcome_halt


@pytest.mark.parametrize("kind", ["main", "user"], ids=["local-main", "feishu-user"])
def test_script_failure_and_repeat(tmp_path, kind):
    space = pool._space(tmp_path, kind)
    pool._submit(space, pool.PORTAL, secret=pool._secret(kind, "test"))
    save = {"action": "save", "script_id": "sync_rows", "description": "记录同步进度。",
            "code": """from pathlib import Path
import sys
with Path('progress').open('a') as stream:
    stream.write('x')
sys.exit('invalid rows')
"""}
    assert _managed_run(space, save).ok
    args = {"action": "run", "script_id": "sync_rows", "credentials": [pool.PORTAL], "inputs": {"rows": "bad"}}
    result = _managed_run(space, args)
    details = result.metadata["handler_details"]
    assert details["started"] and details["exit_code"] == 1 and not details["cleanup_failed"]
    assert details["error_code"] == "SCRIPT_EXIT_NONZERO"
    assert details["escalation_context"]["effect_basis"] == "undetermined"
    assert details["escalation_context"]["script_effects"] == "undeclared"
    assert result.handler_executed and not result.retryable
    assert (result.error_code, result.effect_outcome) == ("TOOL_OPERATION_OUTCOME_UNKNOWN", "unknown")
    assert _halt(space, args, result) == ("scripts", "SCRIPT_EXIT_NONZERO", "unknown", True)

    # 改过定义也不能重新派发同一个尚未确认的外部操作。
    assert _managed_run(space, {**save, "code": "print('changed')\n"}).ok
    for _ in range(2):
        repeat = _managed_run(space, args)
        assert repeat.error_code == result.error_code and repeat.reported_error_code == "SCRIPT_EXIT_NONZERO", repeat.output
        assert not repeat.handler_executed and not repeat.retryable and repeat.effect_outcome == "not_started"
        assert repeat.operation.operation_id == result.operation.operation_id
        assert _halt(space, args, repeat) is None
        assert repeat.metadata["next_action"] == result.metadata["next_action"]
    drawer = Path(space.agent.home_paths.owner_home_dir) / "script_data" / "sync_rows"
    assert (drawer / "progress").read_text() == "x"
    for receipt in (result, repeat):
        prompt = receipt.render_for_prompt()
        pool._no_secret(space, prompt, receipt.metadata)
        assert "invalid rows" in prompt and "退出码 1" in prompt
        assert "script_data/sync_rows" in prompt and "写入" in prompt and "投递" in prompt and "勿重跑" in prompt


@pytest.mark.parametrize("kind", ["main", "user"], ids=["local-main", "feishu-user"])
def test_offline_trial_isolated_and_repairable(tmp_path, kind):
    space = pool._space(tmp_path, kind)
    home = Path(space.agent.home_paths.owner_home_dir)
    sent = []
    space.agent.script_delivery_handler = lambda **request: sent.append(request)
    outside = Path(space.agent.tools.workspace_root) / "no-trial-writes"
    save = {"action": "save", "script_id": "collect_rows", "description": "处理输入并通知。",
            "code": f"""import os, sys
from pathlib import Path
assert Path.cwd() == Path(os.environ['MY_AGENT_SCRIPT_DATA_DIR'])
Path('progress').write_text('trial')
try:
    Path({str(outside)!r}).write_text('bad')
except PermissionError:
    pass
else:
    sys.exit('unexpected persistent write')
sys.exit('invalid rows')
"""}
    saved = _managed_run(space, save)
    assert saved.ok
    args = {"action": "run", "script_id": "collect_rows", "inputs": {"rows": "bad"}, "test_mode": "offline"}
    failed = _managed_run(space, args)
    assert (failed.error_code, failed.effect_outcome) == ("SCRIPT_EXIT_NONZERO", "failed")
    assert "test_mode" in saved.output and "offline" in saved.output
    body = json.loads(failed.output)
    assert body["started"] and body["test_mode"] == "offline" and "invalid rows" in body["stderr_tail"]
    assert body["escalation_context"]["effect_basis"] == "sandbox_no_network"
    assert _halt(space, args, failed) is None and "离线" in failed.metadata["next_action"]

    envelope = {"protocol_version": "script-output.v1", "result": {},
                "delivery_intents": [{"request_key": "note", "message": "处理完成"}]}
    fixed = f"print({json.dumps(envelope)!r})\n"
    assert _managed_run(space, {**save, "code": fixed}).ok
    repaired = _managed_run(space, args)
    assert repaired.ok and json.loads(repaired.output)["test_mode"] == "offline"
    assert "未投递" in repaired.output and not sent
    assert not outside.exists()
    assert not (home / "script_data" / "collect_rows").exists()
    assert not ScriptStore(home).recent_runs("collect_rows", limit=1)

    for invalid in ({**args, "credentials": [pool.PORTAL]}, {**args, "test_mode": "other"},
                    {**save, "test_mode": "offline"}):
        refused = pool._tool(space, "scripts", invalid)
        assert not refused.ok and refused.effect_outcome == "not_started"

    legacy = AssetDescriptor("legacy", "script", "旧数据源", data_sources=(
        DataSourceSpec(source_id="archive", system="sqlite", query_scope={"access": "read"}),))
    ScriptStore(home).save_script(legacy, "print('unexpected')\n")
    refused = pool._tool(space, "scripts", {**args, "script_id": "legacy"})
    assert not refused.ok and refused.effect_outcome == "not_started" and "数据源" in refused.output


def test_offline_trial_requires_system_sandbox_and_rejects_bound_source(tmp_path):
    from agent_py_agent.agent.assets.datasource_store import DatasourceStore
    from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
    from agent_py_agent.agent.workflows.script_runner import ScriptRunner

    store = ScriptStore(tmp_path)
    store.save_script(AssetDescriptor("measure", "script", "计算"), "print('unexpected')\n")
    args = {"action": "run", "test_mode": "offline", "script_id": "measure"}
    unsafe = ScriptsTool(tmp_path, runner=ScriptRunner(tmp_path, use_sandbox=False))
    denied = unsafe.execute(args)
    assert denied.error_code == "SANDBOX_UNAVAILABLE" and denied.effect_outcome == "not_started"
    assert json.loads(denied.output)["started"] is False

    DatasourceStore(tmp_path).save_datasource(
        {"datasource_id": "archive", "kind": "sqlite", "title": "历史数据", "database_path": ":memory:"})
    store.save_script(AssetDescriptor("measure", "script", "计算", data_sources=(
        DataSourceSpec(source_id="archive", system="sqlite", query_scope={"access": "read"}),)), "print('unexpected')\n")
    rejected = ScriptsTool(tmp_path).execute(args)
    assert rejected.error_code == "SCRIPT_CONFIGURATION_ERROR" and rejected.effect_outcome == "not_started"
    assert "数据源" in rejected.next_action and "inputs" in rejected.next_action
    assert "退出码" not in rejected.next_action
    assert not (tmp_path / "script_data" / "measure").exists()
