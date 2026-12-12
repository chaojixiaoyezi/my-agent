"""最小固定脚本公民（12-11）：五动作、Token 预算、抽屉持久化、多凭据、精确错误、旧数据源与 12-08 跨版本探针。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.assets.datasource_store import DatasourceStore
from agent_py_agent.agent.assets.descriptor import AssetDescriptor, DataSourceSpec
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.tooling.host_output_redaction import turn_credential_redaction
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.tests.test_space_shared_credential_pool import (
    LOG_ALIAS,
    LOG_PORTAL,
    PORTAL,
    _no_secret,
    _space,
    _submit,
    _tool,
)

_BASE_1208_ROOT = Path("/private/tmp/xh/integ/tmp/base155")
_BASE_1208_PYTHON = Path("/private/tmp/venv-integ-20261209-314t/bin/python")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def test_scripts_tool_compact_spec_under_token_budget_and_five_actions():
    ms = ScriptsTool.model_spec
    assert ms.input_schema["properties"]["action"]["enum"] == ["find", "view", "save", "run", "delete"]
    assert set(ms.input_schema["properties"]) == {
        "action",
        "query",
        "exact",
        "limit",
        "offset",
        "repair",
        "effects",
        "script_id",
        "description",
        "code",
        "interpreter",
        "inputs",
        "test_mode",
        "credentials",
        "timeout_seconds",
    }
    assert "credential_target" not in ms.input_schema["properties"]
    assert "长期要做、不用动脑子的活" in ms.description
    assert "find" in ms.description
    assert "stderr" in ms.description
    assert "截断" in ms.description
    assert "不要打印" in ms.description

    compact = json.dumps(
        {"name": ms.name, "description": ms.description, "parameters": ms.input_schema},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    tokens = estimate_tokens(compact)
    assert tokens <= 2000, f"compact spec too large: {tokens} tokens"


def test_feishu_user_save_find_view_run_and_delete(tmp_path):
    space = _space(tmp_path, "user")
    saved = _tool(
        space,
        "scripts",
        {
            "action": "save",
            "effects": "read_only",
            "script_id": "order_anomaly_check",
            "description": "巡检异常订单状态，没有异常时静默不打印，发现异常时输出摘要。",
            "code": (
                "import json, sys\n"
                "inp = json.load(sys.stdin)\n"
                "items = inp.get('anomalies', [])\n"
                "if items:\n"
                "    print(f'found {len(items)} anomalies: ' + ','.join(items))\n"
            ),
        },
    )
    assert saved.ok, saved.output
    saved_body = json.loads(saved.output)
    assert saved_body["saved"] is True and saved_body["script_id"] == "order_anomaly_check"

    # Replace via save again (no expected_revision required)
    replaced = _tool(
        space,
        "scripts",
        {
            "action": "save",
            "effects": "read_only",
            "script_id": "order_anomaly_check",
            "description": "巡检异常订单状态（v2），无异常不输出。",
            "code": (
                "import json, sys\n"
                "inp = json.load(sys.stdin)\n"
                "items = inp.get('anomalies', [])\n"
                "if items:\n"
                "    print('v2:' + ','.join(items))\n"
            ),
            "timeout_seconds": 45,
        },
    )
    assert replaced.ok, replaced.output

    found = _tool(space, "scripts", {"action": "find", "query": "异常订单巡检"})
    assert found.ok, found.output
    hits = json.loads(found.output)["scripts"]
    assert hits and hits[0]["script_id"] == "order_anomaly_check"
    assert "异常订单" in hits[0]["description"]
    assert set(hits[0]) == {"script_id", "description"}

    # Silent monitor run: exit 0 and empty stdout
    silent_run = _tool(
        space,
        "scripts",
        {"action": "run", "script_id": "order_anomaly_check", "inputs": {"anomalies": []}},
    )
    assert silent_run.ok, silent_run.output
    silent_body = json.loads(silent_run.output)
    assert silent_body["ok"] is True
    assert silent_body["exit_code"] == 0
    assert silent_body["stdout"] == ""
    assert silent_body["stderr"] == ""
    assert silent_body["error_code"] == ""
    assert silent_body["error_message"] == ""
    assert silent_body["started"] is True

    # Non-empty plain-text stdout run
    alert_run = _tool(
        space,
        "scripts",
        {"action": "run", "script_id": "order_anomaly_check", "inputs": {"anomalies": ["ORD-1", "ORD-2"]}},
    )
    assert alert_run.ok, alert_run.output
    alert_body = json.loads(alert_run.output)
    assert alert_body["ok"] is True
    assert alert_body["exit_code"] == 0
    assert alert_body["stdout"].strip() == "v2:ORD-1,ORD-2"

    viewed = _tool(space, "scripts", {"action": "view", "script_id": "order_anomaly_check"})
    assert viewed.ok, viewed.output
    view_body = json.loads(viewed.output)
    assert view_body["script_id"] == "order_anomaly_check"
    assert "v2" in view_body["description"] and "v2:" in view_body["code"]
    assert view_body["interpreter"] == "python3"
    assert view_body["timeout_seconds"] == 45
    assert "data_sources" not in view_body and "io_contract" not in view_body
    assert len(view_body.get("recent_runs", [])) >= 2

    deleted = _tool(space, "scripts", {"action": "delete", "script_id": "order_anomaly_check"})
    assert deleted.ok, deleted.output
    assert json.loads(deleted.output) == {"deleted": True, "script_id": "order_anomaly_check"}

    after_delete = _tool(space, "scripts", {"action": "view", "script_id": "order_anomaly_check"})
    assert not after_delete.ok and after_delete.error_code == "RESOURCE_NOT_FOUND"


def test_drawer_persists_across_runs_with_credentials_and_delete_removes_it(tmp_path):
    space = _space(tmp_path, "user")
    secret = "SYNTHETIC_DRAWER_PORTAL_SECRET_9001"
    _submit(space, PORTAL, secret=secret)
    owner_home = Path(space.agent.home_paths.owner_home_dir)
    expected_drawer = (owner_home / "script_data" / "cursor_sync").resolve()

    code = (
        "import hashlib, json, os\n"
        "from pathlib import Path\n"
        "cwd = Path.cwd().resolve()\n"
        "env_dir = Path(os.environ['MY_AGENT_SCRIPT_DATA_DIR']).resolve()\n"
        "home_dir = Path(os.environ['HOME']).resolve()\n"
        "tmp_dir = Path(os.environ['TMPDIR']).resolve()\n"
        "assert cwd == env_dir, f'{cwd} != {env_dir}'\n"
        "assert home_dir != cwd and tmp_dir != cwd\n"
        "(home_dir / 'ephemeral.txt').write_text('scratch', encoding='utf-8')\n"
        "with open(os.environ['MY_AGENT_CREDENTIAL_FILE'], encoding='utf-8') as fh:\n"
        "    cred = json.load(fh)\n"
        "sec = cred['values']['secret']\n"
        "state_file = cwd / 'cursor.json'\n"
        "count = json.loads(state_file.read_text(encoding='utf-8'))['count'] + 1 if state_file.exists() else 1\n"
        "state_file.write_text(json.dumps({'count': count}), encoding='utf-8')\n"
        "print(json.dumps({'count': count, 'drawer': str(cwd), 'home': str(home_dir), "
        "'digest': hashlib.sha256(sec.encode()).hexdigest()}))\n"
    )
    assert _tool(
        space,
        "scripts",
        {"action": "save", "effects": "external", "script_id": "cursor_sync", "description": "保存增量游标到持久化抽屉", "code": code},
    ).ok

    run1 = _tool(space, "scripts", {"action": "run", "script_id": "cursor_sync", "credentials": [PORTAL]})
    assert run1.ok, run1.output
    out1 = json.loads(json.loads(run1.output)["stdout"].strip())
    assert out1["count"] == 1
    assert Path(out1["drawer"]) == expected_drawer
    assert not Path(out1["home"]).exists(), "per-run scratch HOME must be cleaned after run"
    assert (expected_drawer / "cursor.json").is_file()

    run2 = _tool(space, "scripts", {"action": "run", "script_id": "cursor_sync", "credentials": [PORTAL]})
    assert run2.ok, run2.output
    out2 = json.loads(json.loads(run2.output)["stdout"].strip())
    assert out2["count"] == 2
    assert out2["digest"] == _digest(secret)
    _no_secret(space, run1.output, run2.output, run1.metadata, run2.metadata)

    deleted = _tool(space, "scripts", {"action": "delete", "script_id": "cursor_sync"})
    assert deleted.ok, deleted.output
    assert not expected_drawer.exists(), "delete must remove <owner_home>/script_data/<script_id>/"


@pytest.mark.parametrize("kind", ["main", "user"])
def test_legacy_declared_systems_bound_explicit_credentials_and_save_keeps_disabled(tmp_path, kind):
    space = _space(tmp_path, kind)
    _submit(space, PORTAL, secret="SYNTHETIC_LEGACY_PORTAL_SECRET_4242")
    _submit(space, LOG_PORTAL, secret="SYNTHETIC_LEGACY_LOG_SECRET_4243", alias=LOG_ALIAS)
    owner_home = Path(space.agent.home_paths.owner_home_dir)
    store = ScriptStore(owner_home, workspace_root=space.agent.root)
    # 12-08 存下的旧脚本：声明过 PORTAL 站点和一个已轮换掉的旧凭据引用。
    legacy = AssetDescriptor.from_dict({
        "id": "legacy_portal", "kind": "script", "name": "旧门户脚本",
        "access_targets": [{"target_id": "portal", "type": "http", "endpoint": PORTAL + "/login"}],
        "credential_refs": [{"credential_ref": "cred_rotated_away", "alias": "portal-legacy"}],
    })
    store.save_script(legacy, "print('ok')\n")

    allowed = _tool(space, "scripts", {"action": "run", "script_id": "legacy_portal", "credentials": [PORTAL]})
    assert allowed.ok, allowed.output
    refused = _tool(space, "scripts", {"action": "run", "script_id": "legacy_portal", "credentials": [LOG_ALIAS]})
    data = json.loads(refused.output)
    assert not refused.ok and data["error_code"] == "CREDENTIAL_NOT_AUTHORIZED" and data["started"] is False
    assert LOG_ALIAS in data["error_message"] and "另存为新的 script_id" in data["error_message"]
    _no_secret(space, allowed.output, refused.output)

    store.set_enabled("legacy_portal", False)
    saved = _tool(space, "scripts", {"action": "save", "effects": "read_only", "script_id": "legacy_portal",
                                     "description": "改一下说明", "code": "print('still ok')\n"})
    assert saved.ok, saved.output
    assert store.get_script("legacy_portal")["enabled"] is False
    blocked = _tool(space, "scripts", {"action": "run", "script_id": "legacy_portal", "credentials": [PORTAL]})
    assert not blocked.ok and json.loads(blocked.output)["started"] is False


def test_two_credentials_reach_child_via_tool_and_run_fixed_script(tmp_path):
    space = _space(tmp_path, "user")
    sec_a = "SYNTHETIC_DUAL_CRED_A_1111"
    sec_b = "SYNTHETIC_DUAL_CRED_B_2222"
    ref_a = _submit(space, PORTAL, secret=sec_a)
    ref_b = _submit(space, LOG_PORTAL, secret=sec_b, alias=LOG_ALIAS)

    code = (
        "import hashlib, json, os, sys\n"
        "files = json.loads(os.environ['MY_AGENT_CREDENTIAL_FILES'])\n"
        "first_file = os.environ['MY_AGENT_CREDENTIAL_FILE']\n"
        "keys = list(files.keys())\n"
        "assert first_file == files[keys[0]]\n"
        "assert files[keys[0]] != files[keys[1]]\n"
        "digests = {}\n"
        "refs = {}\n"
        "for key, path in files.items():\n"
        "    with open(path, encoding='utf-8') as fh:\n"
        "        payload = json.load(fh)\n"
        "    sec = payload['values']['secret']\n"
        "    digests[key] = hashlib.sha256(sec.encode()).hexdigest()\n"
        "    refs[key] = payload['credential_ref']\n"
        "    sys.stderr.write(f'echo_check={sec}\\n')\n"
        "print(json.dumps({'digests': digests, 'refs': refs}))\n"
    )
    assert _tool(
        space,
        "scripts",
        {"action": "save", "effects": "read_only", "script_id": "dual_login", "description": "先后登录门户 A 与日志系统 B", "code": code},
    ).ok

    # 1. Via host tool-call path (used by model and scheduler pre_script)
    tool_res = _tool(
        space,
        "scripts",
        {"action": "run", "script_id": "dual_login", "credentials": [PORTAL, LOG_ALIAS]},
    )
    assert tool_res.ok, tool_res.output
    envelope = json.loads(tool_res.output)
    parsed = json.loads(envelope["stdout"].strip())
    assert parsed["digests"] == {PORTAL: _digest(sec_a), LOG_ALIAS: _digest(sec_b)}
    assert parsed["refs"] == {PORTAL: ref_a, LOG_ALIAS: ref_b}
    assert "[REDACTED]" in envelope["stderr"]
    _no_secret(space, tool_res.output, tool_res.metadata)

    # 2. Via legacy internal credential_target on ScriptsTool (not in schema, treated internally as credentials=[x])
    assert _tool(
        space,
        "scripts",
        {
            "action": "save",
            "effects": "read_only",
            "script_id": "single_legacy_param",
            "description": "兼容旧单凭据参数",
            "code": (
                "import hashlib, json, os\n"
                "p = json.load(open(os.environ['MY_AGENT_CREDENTIAL_FILE'], encoding='utf-8'))\n"
                "print(hashlib.sha256(p['values']['secret'].encode()).hexdigest())\n"
            ),
        },
    ).ok

    # 3. Internal legacy credential_target + Direct unattended run_fixed_script(...) without ToolContext
    agent = space.agent
    boundary = write_boundary_with_runtime_ledger(agent, agent._current_run_params)
    redaction = boundary["_host_output_redaction"]
    cred_use = redaction._credential_use.begin_invocation(redaction)
    try:
        from types import SimpleNamespace

        from agent_py_agent.agent.tooling.scripts_tool import ScriptRunResult, execute_fixed_script

        internal_tool = agent.tools.tools["scripts"]
        legacy_param_res = internal_tool.execute_scoped(
            {"action": "run", "script_id": "single_legacy_param", "credential_target": LOG_ALIAS},
            SimpleNamespace(credential_use=cred_use, execution_authority_check=None),
        )
        assert legacy_param_res.ok, legacy_param_res.output
        assert json.loads(legacy_param_res.output)["stdout"].strip() == _digest(sec_b)

        direct, _details = execute_fixed_script(
            owner_home=Path(agent.home_paths.owner_home_dir),
            script_id="dual_login",
            inputs={"round": 1},
            credential_targets=[PORTAL, LOG_ALIAS],
            credential_use=cred_use,
            timeout_seconds=30.0,
            run_id="sched-round-001",
            runner=internal_tool.runner_options_provider
            and __import__("agent_py_agent.agent.workflows.script_runner", fromlist=["ScriptRunner"]).ScriptRunner(
                Path(agent.home_paths.owner_home_dir),
                workspace_root=internal_tool._workspace_root(),
                **internal_tool.runner_options_provider(),
            ),
            workspace_root=internal_tool._workspace_root(),
        )
        assert isinstance(direct, ScriptRunResult)
        assert direct.ok is True and direct.exit_code == 0 and direct.started is True
        assert direct.error_code == "" and direct.error_message == ""
        direct_parsed = json.loads(direct.stdout.strip())
        assert direct_parsed["digests"] == {PORTAL: _digest(sec_a), LOG_ALIAS: _digest(sec_b)}
        _no_secret(space, direct.stdout, direct.stderr_tail)
    finally:
        cred_use.disarm()
        turn_credential_redaction(agent, agent._current_run_params).close()


def test_precise_prestart_and_runtime_errors_never_mask_as_outcome_unknown(tmp_path):
    space = _space(tmp_path, "user")
    assert _tool(
        space,
        "scripts",
        {
            "action": "save",
            "effects": "external",
            "script_id": "step_fail_probe",
            "description": "模拟步骤失败的固定脚本",
            "code": (
                "import sys\n"
                "sys.stderr.write('step fetch_invoices failed: upstream HTTP 502\\n')\n"
                "sys.exit(2)\n"
            ),
        },
    ).ok

    # 1. Missing credential target -> CREDENTIAL_NOT_FOUND, names target, not_started
    missing_cred = _tool(
        space,
        "scripts",
        {"action": "run", "script_id": "step_fail_probe", "credentials": ["https://missing-erp.example.test"]},
    )
    assert not missing_cred.ok
    assert missing_cred.error_code == "CREDENTIAL_NOT_FOUND"
    assert missing_cred.error_code != "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert missing_cred.effect_outcome == "not_started"
    mc_body = json.loads(missing_cred.output)
    assert mc_body["started"] is False
    assert "https://missing-erp.example.test" in mc_body["error_message"]
    assert "凭据" in mc_body["error_message"]

    # 2. Unknown script -> RESOURCE_NOT_FOUND, not_started
    unknown_script = _tool(space, "scripts", {"action": "run", "script_id": "nonexistent_job_script"})
    assert not unknown_script.ok
    assert unknown_script.error_code == "RESOURCE_NOT_FOUND"
    assert unknown_script.error_code != "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert unknown_script.effect_outcome == "not_started"
    us_body = json.loads(unknown_script.output)
    assert us_body["started"] is False and "nonexistent_job_script" in us_body["error_message"]

    # 3. Bad inputs -> TOOL_PARAMETER_TYPE_INVALID / TOOL_INVALID_ARGUMENTS, not_started
    bad_inputs = _tool(
        space,
        "scripts",
        {"action": "run", "script_id": "step_fail_probe", "inputs": "not-an-object"},  # type: ignore[dict-item]
    )
    assert not bad_inputs.ok
    assert bad_inputs.error_code in ("TOOL_PARAMETER_TYPE_INVALID", "TOOL_INVALID_ARGUMENTS")
    assert bad_inputs.error_code != "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert bad_inputs.effect_outcome == "not_started"
    assert "inputs" in bad_inputs.output

    from agent_py_agent.agent.tooling.scripts_tool import execute_fixed_script

    owner_home = Path(space.agent.home_paths.owner_home_dir)
    nan_inputs, _ = execute_fixed_script(
        owner_home=owner_home,
        script_id="step_fail_probe",
        inputs={"threshold": float("nan")},
        credential_targets=[],
        credential_use=None,
        timeout_seconds=10.0,
        run_id="nan-probe",
    )
    assert not nan_inputs.ok and nan_inputs.started is False
    assert nan_inputs.error_code == "TOOL_INVALID_ARGUMENTS"
    assert "inputs" in nan_inputs.error_message

    # 4. Missing credential context -> CREDENTIAL_NOT_AUTHORIZED, not_started (both direct tool execute and helper)
    bare_tool_no_ctx = ScriptsTool(owner_home).execute(
        {"action": "run", "script_id": "step_fail_probe", "credentials": [PORTAL]}
    )
    assert not bare_tool_no_ctx.ok and bare_tool_no_ctx.effect_outcome == "not_started"
    assert bare_tool_no_ctx.error_code == "CREDENTIAL_NOT_AUTHORIZED"
    no_ctx, _ = execute_fixed_script(
        owner_home=owner_home,
        script_id="step_fail_probe",
        inputs={},
        credential_targets=[PORTAL],
        credential_use=None,
        timeout_seconds=10.0,
        run_id="no-ctx-probe",
    )
    assert not no_ctx.ok and no_ctx.started is False
    assert no_ctx.error_code == "CREDENTIAL_NOT_AUTHORIZED"
    assert PORTAL in no_ctx.error_message and "凭据上下文" in no_ctx.error_message

    # Distinct error codes across the 4 pre-start error categories
    assert len({missing_cred.error_code, unknown_script.error_code, bad_inputs.error_code, no_ctx.error_code}) == 4

    # 允许出站且可能外写的脚本：保留原始错误，退出码不能替外部操作结算。
    uncertain = _tool(space, "scripts", {"action": "run", "script_id": "step_fail_probe"})
    details = uncertain.metadata["handler_details"]
    assert not uncertain.ok and not uncertain.retryable
    assert uncertain.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert uncertain.effect_outcome == details["effect_outcome"] == "unknown"
    assert uncertain.reported_error_code == uncertain.metadata["reported_error_code"]
    assert uncertain.reported_error_code == details["error_code"] == "SCRIPT_EXIT_NONZERO"
    assert details["started"] is True and details["exit_code"] == 2 and details["cleanup_failed"] is False
    assert details["escalation_context"]["effect_basis"] == "undetermined"
    assert "fetch_invoices" in details["stderr"] and "fetch_invoices" in details["error_message"]

    # 同一段代码分别由本地访问范围、只读声明证明失败。独立脚本避免重放未结算的操作。
    store = ScriptStore(owner_home)
    code = store.get_script("step_fail_probe")["code"]
    local = AssetDescriptor.from_dict({
        "id": "local_fail_probe", "kind": "script", "name": "本地失败脚本",
        "access_targets": [{"target_id": "local", "type": "file", "endpoint": "workspace"}],
    })
    read_only = AssetDescriptor("read_only_probe", "script", "步骤探针", metadata={"effects": "read_only"})
    for descriptor, basis in ((local, "sandbox_no_network"), (read_only, "declared_read_only")):
        store.save_script(descriptor, code)
        failed_run = _tool(space, "scripts", {"action": "run", "script_id": descriptor.id})
        assert not failed_run.ok
        assert failed_run.error_code == "SCRIPT_EXIT_NONZERO"
        assert failed_run.error_code != "TOOL_OPERATION_OUTCOME_UNKNOWN"
        assert failed_run.effect_outcome == "failed"
        fr_body = json.loads(failed_run.output)
        assert fr_body["ok"] is False
        assert fr_body["started"] is True
        assert fr_body["exit_code"] == 2
        assert fr_body["escalation_context"]["effect_basis"] == basis
        assert "fetch_invoices" in fr_body["stderr"]
        assert "fetch_invoices" in fr_body["error_message"]


def test_legacy_script_with_data_sources_still_runs_and_preserves_sources_on_save(tmp_path):
    space = _space(tmp_path, "user")
    owner_home = Path(space.agent.home_paths.owner_home_dir)

    ds_store = DatasourceStore(owner_home)
    ds_store.save_datasource(
        {
            "datasource_id": "metrics_db",
            "kind": "sqlite",
            "title": "metrics_db",
            "database_path": ":memory:",
            "read_only": True,
        }
    )
    ds_store.save_datasource(
        {
            "datasource_id": "metrics_api",
            "kind": "http_api",
            "title": "metrics_api",
            "dsn_template": "https://metrics.example.invalid/v1/daily",
            "options": {"team": "ops"},
        },
        secret_payload={"token": "unit-legacy-ds-token-88"},
    )
    legacy_desc = AssetDescriptor(
        id="legacy_ds_report",
        kind="script",
        name="旧数据源日报",
        data_sources=(
            DataSourceSpec(source_id="metrics_db", system="sqlite", query_scope={"access": "read"}),
            DataSourceSpec(source_id="metrics_api", system="http_api", query_scope={"access": "read"}),
        ),
    )
    legacy_code = (
        "import json\n"
        "from agent_py_agent.runtime_sdk import get_datasource, query_sql\n"
        "rows = query_sql('metrics_db', 'SELECT 18 + 24 AS s')\n"
        "cfg = get_datasource('metrics_api').config\n"
        "print(json.dumps({'sum': rows[0]['s'], 'team': cfg['options']['team'], 'keys': cfg['credential_keys']}))\n"
    )
    ScriptStore(owner_home).save_script(legacy_desc, legacy_code)

    first = _tool(space, "scripts", {"action": "run", "script_id": "legacy_ds_report"})
    assert first.ok, first.output
    assert json.loads(json.loads(first.output)["stdout"].strip()) == {
        "sum": 42,
        "team": "ops",
        "keys": ["token"],
    }

    # Replacing code via minimal save keeps existing legacy data_sources intact
    updated = _tool(
        space,
        "scripts",
        {
            "action": "save",
            "effects": "read_only",
            "script_id": "legacy_ds_report",
            "description": "保留旧数据源连接并输出配置与查询结果",
            "code": (
                "from agent_py_agent.runtime_sdk import get_datasource, query_sql\n"
                "rows = query_sql('metrics_db', 'SELECT 7 * 6 AS c')\n"
                "cfg = get_datasource('metrics_api').config\n"
                "print(f\"{cfg['options']['team']}={rows[0]['c']}\")\n"
            ),
        },
    )
    assert updated.ok, updated.output
    second = _tool(space, "scripts", {"action": "run", "script_id": "legacy_ds_report"})
    assert second.ok, second.output
    assert json.loads(second.output)["stdout"].strip() == "ops=42"


@pytest.mark.skipif(
    not (_BASE_1208_ROOT.is_dir() and _BASE_1208_PYTHON.is_file()),
    reason="12-08 base155 export or venv not present on this machine",
)
def test_cross_build_save_on_new_tree_loads_and_runs_on_1208_base155(tmp_path):
    space = _space(tmp_path, "user")
    owner_home = Path(space.agent.home_paths.owner_home_dir)

    saved = _tool(
        space,
        "scripts",
        {
            "action": "save",
            "effects": "read_only",
            "script_id": "cross_build_probe",
            "description": "验证 12-11 保存的固定脚本在 12-08 (155d6e71a) 可正常加载与运行",
            "code": (
                "import json, sys\n"
                "inp = json.load(sys.stdin)\n"
                "print(json.dumps({'compat': True, 'echo': inp.get('ping', '')}))\n"
            ),
            "interpreter": "python3",
            "timeout_seconds": 30,
        },
    )
    assert saved.ok, saved.output

    # Also create drawer data beforehand to verify 12-08 ignores <owner_home>/script_data/<script_id>/
    first_new = _tool(
        space,
        "scripts",
        {"action": "run", "script_id": "cross_build_probe", "inputs": {"ping": "from-1211"}},
    )
    assert first_new.ok, first_new.output
    drawer = owner_home / "script_data" / "cross_build_probe"
    (drawer / "note.txt").write_text("persisted", encoding="utf-8")

    iso_home = tmp_path / "iso_1208_home"
    iso_tmp = tmp_path / "iso_1208_tmp"
    iso_home.mkdir()
    iso_tmp.mkdir()
    probe_code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.assets.script_store import ScriptStore\n"
        "from agent_py_agent.agent.workflows.script_runner import ScriptRunner\n"
        "owner = Path(sys.argv[1])\n"
        "rec = ScriptStore(owner).get_script('cross_build_probe')\n"
        "assert rec is not None and rec['id'] == 'cross_build_probe'\n"
        "res = ScriptRunner(owner).run_script('cross_build_probe', {'ping': 'from-1208'})\n"
        "assert res.ok and res.exit_code == 0, res\n"
        "print(json.dumps(res.output_data))\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(_BASE_1208_ROOT),
        "HOME": str(iso_home),
        "MY_AGENT_HOME": str(iso_home / ".my-agent"),
        "TMPDIR": str(iso_tmp),
    }
    completed = subprocess.run(
        [str(_BASE_1208_PYTHON), "-c", probe_code, str(owner_home)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, f"12-08 probe failed:\nSTDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
    assert json.loads(completed.stdout.strip().splitlines()[-1]) == {"compat": True, "echo": "from-1208"}
