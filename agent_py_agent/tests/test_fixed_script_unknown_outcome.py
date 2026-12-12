"""脚本试跑必须由宿主隔离。正式启动后的未知效果和同参拦截仍是两种回执。"""
import json
import uuid
from dataclasses import replace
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
    save = {"action": "save", "effects": "external", "script_id": "sync_rows", "description": "记录同步进度。",
            "code": """from dataclasses import replace
from pathlib import Path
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
    assert details["escalation_context"]["script_effects"] == "external"
    assert result.handler_executed and not result.retryable
    assert (result.error_code, result.effect_outcome) == ("TOOL_OPERATION_OUTCOME_UNKNOWN", "unknown")
    assert _halt(space, args, result) is None
    for retry in (args, {**args, "timeout_seconds": 42}):
        repeat = _managed_run(space, retry)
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
        assert "只读" in prompt and "人工" not in receipt.output
        assert "invalid rows" in prompt and "退出码 1" in prompt
        assert "script_data/sync_rows" in prompt and "写入" in prompt and "投递" in prompt and "勿重跑" in prompt

    changed = _managed_run(space, {**args, "inputs": {"rows": "different"}})
    assert changed.handler_executed and changed.effect_outcome == "unknown"
    assert (drawer / "progress").read_text() == "xx"
    assert _managed_run(space, {**save, "code": "print('changed')\n"}).ok
    new = _managed_run(space, args)
    assert new.ok and new.handler_executed and "changed" in new.output
    assert (drawer / "progress").read_text() == "xx"


@pytest.mark.parametrize("kind", ["main", "user"], ids=["local-main", "feishu-user"])
def test_live_read_failure_repair_and_create_monitor(tmp_path, kind):
    from agent_py_agent.tests.test_monitor_pre_script_e2e import _create_monitor
    from agent_py_agent.tests.test_monitor_script_repair import _foreground

    space = pool._space(tmp_path, kind)
    _foreground(space)
    save = {"action": "save", "script_id": "probe", "description": "检查上游数据。",
            "effects": "read_only", "code": "import sys\nsys.stderr.write('fetch failed')\nsys.exit(3)\n"}
    saved = _managed_run(space, save)
    assert saved.ok, saved.output
    assert "直接" in json.loads(saved.output)["test_hint"]
    args = {"action": "run", "script_id": "probe"}
    failed = _managed_run(space, args)
    assert (failed.error_code, failed.effect_outcome) == ("SCRIPT_EXIT_NONZERO", "failed")
    body = json.loads(failed.output)
    assert body["exit_code"] == 3 and body["stderr"] == "fetch failed"
    assert body["escalation_context"]["effect_basis"] == "declared_read_only"
    assert _halt(space, args, failed) is None
    assert _managed_run(space, {**save, "code": "print('ready')\n"}).ok
    fixed = _managed_run(space, args)
    assert fixed.ok and json.loads(fixed.output)["stdout"].strip() == "ready"
    job_id = _create_monitor(space, "probe")
    assert space.agent.scheduler_repository.get_job(job_id)["pre_script"] == "probe"


def test_legacy_run_and_explicit_save(tmp_path):
    space = pool._space(tmp_path, "user")
    store = ScriptStore(space.agent.home_paths.owner_home_dir)
    store.save_script(AssetDescriptor("legacy", "script", "旧脚本"), "print('old')\n")
    assert _managed_run(space, {"action": "run", "script_id": "legacy"}).ok
    for key in ("legacy", "new"):
        save = {"action": "save", "script_id": key, "description": "读取数据", "code": "print('new')\n"}
        refused = _managed_run(space, save)
        assert not refused.ok and refused.effect_outcome == "not_started" and not refused.handler_executed
        assert refused.error_code == "SCRIPT_EFFECTS_REQUIRED"
        assert refused.metadata["next_action"] == '未保存，缺少 effects。只读传 effects="read_only"，写入或发送传 effects="external"。'
    assert store.get_script("new") is None and "old" in store.get_script("legacy")["code"]


def test_legacy_unknown_foreground_and_unattended(tmp_path):
    space = pool._space(tmp_path, "user")
    store = ScriptStore(space.agent.home_paths.owner_home_dir)
    store.save_script(AssetDescriptor("legacy", "script", "旧脚本"), "raise SystemExit(2)\n")
    args = {"action": "run", "script_id": "legacy"}
    result = _managed_run(space, args)
    assert result.metadata["handler_details"]["escalation_context"]["script_effects"] == "undeclared"
    assert result.effect_outcome == "unknown" and _halt(space, args, result) is None
    space.agent._current_run_params = replace(space.agent._current_run_params, source="background_main_agent")
    unattended = _managed_run(space, {**args, "inputs": {"round": 2}})
    assert _halt(space, args, unattended) == ("scripts", "SCRIPT_EXIT_NONZERO", "unknown", True)


def test_read_only_delivery_refused_before_admission(tmp_path):
    space = pool._space(tmp_path, "user")
    sent = []
    space.agent.script_delivery_handler = lambda **request: sent.append(request)
    envelope = {"protocol_version": "script-output.v1", "result": {},
                "delivery_intents": [{"request_key": "note", "message": "处理完成"}]}
    ScriptStore(space.agent.home_paths.owner_home_dir).save_script(
        AssetDescriptor("notify", "script", "通知", metadata={"effects": "read_only"}),
        f"print({json.dumps(envelope)!r})\n")
    failed = _managed_run(space, {"action": "run", "script_id": "notify"})
    assert not sent
    assert failed.error_code == "SCRIPT_DELIVERY_REQUEST_INVALID" and failed.effect_outcome == "failed"
    assert "read_only" in failed.output and "external" in failed.output


@pytest.mark.parametrize("kind", ["main", "user"], ids=["local-main", "feishu-user"])
def test_offline_trial_isolated_and_repairable(tmp_path, kind):
    space = pool._space(tmp_path, kind)
    home = Path(space.agent.home_paths.owner_home_dir)
    sent = []
    space.agent.script_delivery_handler = lambda **request: sent.append(request)
    outside = Path(space.agent.tools.workspace_root) / "no-trial-writes"
    save = {"action": "save", "effects": "external", "script_id": "collect_rows", "description": "处理输入并通知。",
            "code": f"""import os, sys
from dataclasses import replace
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


def test_repeat_guard_uses_executed_definition_and_normalized_inputs(tmp_path, monkeypatch):
    from agent_py_agent.agent.workflows import datasource_runtime

    space = pool._space(tmp_path, "user")
    store = ScriptStore(space.agent.home_paths.owner_home_dir)
    descriptor = AssetDescriptor("sync", "script", "同步", metadata={"effects": "external"})
    store.save_script(descriptor, "raise SystemExit(2)\n")
    args = {"action": "run", "script_id": "sync"}
    first = _managed_run(space, args)
    assert first.effect_outcome == "unknown"
    repeated = _managed_run(space, {**args, "inputs": {}, "credentials": []})
    assert not repeated.handler_executed and repeated.operation.operation_id == first.operation.operation_id
    store.save_script(descriptor, "print('second')\n")
    run = datasource_runtime.run_script_with_datasources

    def save_between_claim_and_launch(*pos, **kwargs):
        store.save_script(descriptor, "print('third')\n")
        return run(*pos, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(datasource_runtime, "run_script_with_datasources", save_between_claim_and_launch)
        second = _managed_run(space, args)
    assert second.ok and json.loads(second.output)["stdout"].strip() == "second"
    third = _managed_run(space, args)
    assert third.ok and json.loads(third.output)["stdout"].strip() == "third"
    assert second.operation.args_hash != third.operation.args_hash


def test_unknown_receipt_links_original_call_to_bound_operation(tmp_path):
    from agent_py_agent.agent.agent_core._tool_loop_service import (
        _inspect_unknown_original_operation,
    )
    from agent_py_agent.agent.tooling.runtime_contracts import tool_arguments_hash

    space = pool._space(tmp_path, "user")
    agent = space.agent
    args = {"action": "run", "script_id": "publish"}
    save = {"action": "save", "script_id": "publish", "description": "发布进度", "code": "raise SystemExit(4)\n"}
    missing = _managed_run(space, save)
    assert missing.error_code == "SCRIPT_EFFECTS_REQUIRED"
    assert missing.metadata["next_action"] == missing.recovery_hint and "idempotent" not in missing.render_for_prompt()
    assert _managed_run(space, {**save, "effects": "external"}).ok
    failed = _managed_run(space, args)
    assert failed.effect_outcome == "unknown" and _halt(space, args, failed) is None
    operation = failed.metadata["handler_details"]["tool_operation"]
    scope = SimpleNamespace(owner_id=agent.home_paths.owner_id, run_id=operation["run_id"],
                            task_id=operation["task_id"], attempt_id=operation["attempt_id"])
    params = SimpleNamespace(run_scope=scope, tool_runtime_snapshot=agent.tools.runtime_snapshot(run_id=scope.run_id))
    call = SimpleNamespace(tool_name="scripts", arguments=args, operation_id=failed.operation.operation_id,
                           args_hash=tool_arguments_hash(args), run_id=scope.run_id, attempt_id=scope.attempt_id)
    assert call.args_hash != failed.operation.args_hash
    record = SimpleNamespace(params=params, call=call, result=failed)
    inspection = _inspect_unknown_original_operation(agent, record)
    assert inspection["canonical_status"] == "unknown" and inspection["replay_permitted"] is False
    call.args_hash = tool_arguments_hash({**args, "inputs": {"different": True}})
    assert _inspect_unknown_original_operation(agent, record)["reason"] == "original_operation_scope_mismatch"
    # 只读查询可以继续，但不能把查看代码或改说明当成原操作已结算。
    viewed = _managed_run(space, {"action": "view", "script_id": "publish"})
    assert viewed.ok and json.loads(viewed.output)["effects"] == "external"
    assert _managed_run(space, {**save, "effects": "external", "description": "更新发布说明"}).ok
    repeat = _managed_run(space, args)
    assert not repeat.handler_executed and repeat.operation.operation_id == failed.operation.operation_id


def test_native_turn_after_unconfirmed_write_and_live_read_failure(tmp_path):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.tests.test_background_main_agent_runtime import _native_probe

    space = pool._space(tmp_path, "user")
    agent = space.agent
    home = Path(agent.home_paths.owner_home_dir)
    ScriptStore(home).save_script(AssetDescriptor("send", "script", "发送", metadata={"effects": "external"}),
                                 "with open('sent', 'a') as f: f.write('x')\nraise SystemExit(4)\n")
    write = {"action": "run", "script_id": "send"}
    save = {"action": "save", "script_id": "check", "description": "读取巡检结果", "effects": "read_only"}
    read = {"action": "run", "script_id": "check"}
    steps = iter([
        ("tool_search", {"query": "scripts"}),
        ("scripts", write),
        ("scripts", write),
        ("scripts", {**save, "code": "raise SystemExit('fetch failed')\n"}),
        ("scripts", read),
        ("scripts", {**save, "code": "print('probe-ready')\n"}),
        ("scripts", read),
        ("tool_search", {"query": "schedule"}),
        ("schedule", {"action": "create", "name": "只读巡检", "description": "每十分钟检查结果",
                      "schedule_kind": "every", "every_seconds": 600, "prompt": "按输出汇报异常。",
                      "pre_script": "check"}),
    ])

    class Backend:
        name = "script-recovery"
        probe_tool_capability = _native_probe
        observed = ""

        def generate(self, prompt, **kwargs):
            self.observed = json.dumps(kwargs.get("messages") or [], ensure_ascii=False)
            step = next(steps, None)
            if step is None:
                return ModelResponse(text="已完成巡检设置，发送结果仍未确认。", backend=self.name)
            name, params = step
            return ModelResponse(text="", backend=self.name, tool_use_blocks=[
                {"id": uuid.uuid4().hex, "name": name, "input": params}])

    backend = agent.backend = Backend()
    agent.run("发一次进度，检查数据并设置十分钟一次的只读巡检。", params=replace(
        agent._current_run_params, save=False, allowed_tools=["tool_search", "scripts", "schedule"]))
    jobs, errors = agent.scheduler_repository.list_jobs()
    assert not errors and [job["pre_script"] for job in jobs] == ["check"]
    assert (home / "script_data" / "send" / "sent").read_text() == "x"
    assert all(text in backend.observed for text in (
        "TOOL_OPERATION_OUTCOME_UNKNOWN", "本次未执行", "SCRIPT_EXIT_NONZERO", "fetch failed", "probe-ready"))
