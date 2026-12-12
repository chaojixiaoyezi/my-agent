"""同一条固定脚本链覆盖普通 TUI 和飞书私聊的抽屉、诊断与旧输出合同。"""
from __future__ import annotations

import base64
import json
import secrets
import shutil
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, quote_plus

import pytest

from agent_py_agent.agent.assets.datasource_store import DatasourceStore
from agent_py_agent.agent.assets.delivery_sanitizer import (
    datasource_secret_values,
    sanitize_bundle_files,
)
from agent_py_agent.agent.assets.descriptor import AccessTarget, AssetDescriptor, DataSourceSpec
from agent_py_agent.agent.assets.script_store import ScriptStore, remove_script_drawer
from agent_py_agent.agent.common.log_redaction import configured_secret_redaction
from agent_py_agent.agent.scheduler.pre_script import observation_from_result, pre_script_block
from agent_py_agent.agent.workflows import datasource_runtime, script_runner
from agent_py_agent.tests.test_monitor_pre_script_e2e import _create_monitor, _round
from agent_py_agent.tests.test_quad_qb_script_prelaunch_recheck import _gate_with_hook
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


@pytest.mark.parametrize("add_outputs", (True, False), ids=("add-outputs", "drop-outputs"))
def test_monitor_uses_output_contract_of_bound_revision(space, monkeypatch, add_outputs):
    owner = Path(space.agent.home_paths.owner_home_dir)
    store = ScriptStore(owner)
    declared = AssetDescriptor(id="counter", kind="script", name="计数",
                               io_contract={"outputs": ["count"], "output_types": {"count": "integer"}})
    flexible = AssetDescriptor(id="counter", kind="script", name="计数", io_contract={"inputs": ["source"]})
    old, new = (flexible, declared) if add_outputs else (declared, flexible)
    store.save_script(old, """print('{"count":1}')""")
    job_id = _create_monitor(space, "counter")
    run = datasource_runtime.run_script_with_datasources

    def publish_then_run(*args, **kwargs):
        # 工具已查过旧版，数据源运行器尚未绑定本次尝试的代码与合同。
        store.save_script(new, 'from pathlib import Path\nPath("ran_new").touch()', expected_revision=1)
        return run(*args, **kwargs)

    monkeypatch.setattr(datasource_runtime, "run_script_with_datasources", publish_then_run)
    done = _round(space, job_id)
    assert (owner / "script_data" / "counter" / "ran_new").is_file()
    repo = space.agent.scheduler_repository
    if add_outputs:
        assert len(done.model) == 1
        observation = repo.get_active_run(done.run_id)["pre_script_observation"]
        assert observation["status"] == "failed" and observation["exit_code"] == 0
        assert observation["error_code"] == "SCRIPT_INVALID_JSON"
        assert "SCRIPT_INVALID_JSON" in done.model[0]["wake_signal"]["metadata"]["scheduler_prompt"]
    else:
        assert done.model == []
        rows, errors = repo.history(job_id=job_id)
        assert not errors
        row = next(item for item in rows if item["run_id"] == done.run_id)
        assert row["status"] == "done" and row["delivery_reason"] == "pre_script_quiet"


@pytest.mark.parametrize("network_enabled", (True, False), ids=("default", "no-network"))
def test_real_stderr_tail_reaches_summary_and_monitor(space, network_enabled):
    owner = Path(space.agent.home_paths.owner_home_dir)
    _submit(space, PORTAL, secret="SYNTHETIC_DIAGNOSTIC_VALUE")
    targets = () if network_enabled else (AccessTarget("local", "file", "workspace"),)
    ScriptStore(owner).save_script(
        AssetDescriptor(id="diagnose", kind="script", name="诊断", access_targets=targets),
        "import json, os, sys\n"
        "print('begin', 'd' * 20000, file=sys.stderr)\n"
        "with open(os.environ['MY_AGENT_CREDENTIAL_FILE']) as fh:\n"
        "    print('context', json.load(fh)['values']['secret'], file=sys.stderr)\n"
        "print('同步失败，游标无效', file=sys.stderr)\n"
        "sys.exit(23)\n",
    )
    result = _tool(space, "scripts", {"action": "run", "script_id": "diagnose", "credentials": [PORTAL]})
    assert not result.ok
    public = json.loads(result.output)
    if network_enabled:
        assert result.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN" and not result.retryable
        assert result.reported_error_code == public["reported_error_code"] == "SCRIPT_EXIT_NONZERO"
        assert result.metadata["reported_error_code"] == result.reported_error_code
        receipt = result.metadata["handler_details"]
        assert result.effect_outcome == receipt["effect_outcome"] == "unknown"
        assert receipt["escalation_context"]["effect_basis"] == "undetermined"
    else:
        assert result.error_code == "SCRIPT_EXIT_NONZERO"
        receipt = public
        assert result.effect_outcome == receipt["effect_outcome"] == "failed"
        assert receipt["escalation_context"]["effect_basis"] == "sandbox_no_network"
    assert receipt["error_code"] == "SCRIPT_EXIT_NONZERO"
    assert receipt["started"] is True and receipt["exit_code"] == 23 and receipt["cleanup_failed"] is False
    preview = receipt["escalation_context"]["stderr_preview"]
    assert preview.startswith("begin") and len(receipt["stderr_tail"]) <= 4096
    assert receipt["stderr_tail"].endswith("同步失败，游标无效\n")
    assert "context" in receipt["stderr_tail"]
    assert receipt["error_message"] == "脚本执行失败（退出码 23）：同步失败，游标无效"
    observation = observation_from_result(result.ok, {**receipt, "stderr": preview})
    assert observation["status"] == "failed" and observation["stderr_tail"].endswith("同步失败，游标无效\n")
    block = pre_script_block("diagnose", observation)
    assert "同步失败，游标无效" in block
    _no_secret(space, result.output, receipt, observation, block)


def test_stderr_cut_keeps_head_and_tail_without_credential_suffix(space):
    owner = Path(space.agent.home_paths.owner_home_dir)
    secret = secrets.token_hex(16)
    _submit(space, PORTAL, secret=secret)
    # 单次写入让旧版从 EOF 回读时恰好落在凭据中间。
    ScriptStore(owner).save_script(
        AssetDescriptor(id="burst_err", kind="script", name="超限诊断", metadata={"effects": "read_only"}),
        "import json, os\n"
        "with open(os.environ['MY_AGENT_CREDENTIAL_FILE']) as fh:\n"
        "    value = json.load(fh)['values']['secret'].encode()\n"
        "end = b'\\nfinal diagnostic\\n'\n"
        f"pad = {script_runner.MAX_OUTPUT_BYTES} - 16 - len(end) - 1\n"
        "lines = (b'd' * 4095 + b'\\n') * (pad // 4096) + b'd' * (pad % 4096)\n"
        "os.write(2, b'first diagnostic\\n' + value + b'\\n' + lines + end)\n",
    )
    result = _tool(space, "scripts", {"action": "run", "script_id": "burst_err", "credentials": [PORTAL]})
    assert not result.ok and result.error_code == "SCRIPT_OUTPUT_LIMIT"
    receipt = json.loads(result.output)
    preview = receipt["escalation_context"]["stderr_preview"]
    checks = {
        "head": preview.startswith("first diagnostic\n"),
        "tail": receipt["stderr_tail"].endswith("final diagnostic\n"),
        "suffix_in_preview": secret[16:] in preview,
        "suffix_in_output": secret[16:] in result.output,
    }
    assert checks == {"head": True, "tail": True, "suffix_in_preview": False, "suffix_in_output": False}


def _save_datasource_script(space, script_id, secret, code):
    owner = Path(space.agent.home_paths.owner_home_dir)
    DatasourceStore(owner).save_datasource(
        {"datasource_id": "metrics", "kind": "sqlite", "title": "指标", "database_path": ":memory:"},
        secret_payload={"password": secret},
    )
    source = DataSourceSpec(source_id="metrics", system="sqlite", query_scope={"access": "read"})
    ScriptStore(owner).save_script(
        AssetDescriptor(id=script_id, kind="script", name="诊断", data_sources=(source,),
                        metadata={"effects": "read_only"}),
        "import base64, json, os\n"
        "from urllib.parse import quote, quote_plus\n"
        "with open(os.environ['MY_AGENT_DATASOURCE_RUNTIME_MANIFEST']) as fh:\n"
        "    value = json.load(fh)['bindings']['metrics']['secret']['password']\n"
        + code,
    )


def test_datasource_echoes_in_tool_windows(space):
    secret = secrets.token_hex(12) + ' /+"中\\' + secrets.token_hex(8)
    encoded = base64.b64encode(secret.encode()).decode()
    forms = {
        "base64": encoded, "url": quote(secret, safe=""), "form": quote_plus(secret, safe=""),
        "ascii_json": json.dumps(secret)[1:-1], "utf8_json": json.dumps(secret, ensure_ascii=False)[1:-1],
    }
    _save_datasource_script(space, "echo_windows", secret, f"""
encoded = base64.b64encode(value.encode()).decode()
line = '|'.join((encoded, quote(value, safe=''), quote_plus(value, safe=''),
                 json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]))
print('out', line)
head = ('begin ' + line + '\\n').ljust({script_runner.PREVIEW_CHARS} - len(encoded)//2, '.') + encoded
padding = ('d' * 4095 + '\\n') * ({script_runner.MAX_OUTPUT_BYTES} // 4096 + 1)
os.write(2, (head + '\\n' + padding + 'final ' + line + '\\n').encode())
""")
    result = _tool(space, "scripts", {"action": "run", "script_id": "echo_windows"})
    receipt = json.loads(result.output)
    assert not result.ok and result.error_code == "SCRIPT_OUTPUT_LIMIT" and receipt["started"]
    preview = receipt["escalation_context"]["stderr_preview"]
    tail = receipt["stderr_tail"]
    windows = {"preview": preview, "tail": tail, "stdout": receipt["stdout"], "tool": result.output}
    leaks = {where: {name: value in text or json.dumps(value, ensure_ascii=False)[1:-1] in text
                     for name, value in forms.items()} for where, text in windows.items()}
    assert leaks == {where: dict.fromkeys(forms, False) for where in windows}
    masked = "|".join(["<redacted>"] * len(forms))
    intact = (preview.startswith("begin " + masked + "\n") and tail.endswith("final " + masked + "\n")
              and receipt["stdout"].strip() == "out " + masked)
    assert intact
    split_leak = encoded[:len(encoded)//2] in preview or encoded[:len(encoded)//2] in result.output
    assert not split_leak


def test_datasource_only_drawer_quarantine(space):
    secret = secrets.token_hex(20)
    _save_datasource_script(space, "cache_state", secret, """
from pathlib import Path
Path('cache').write_bytes(base64.b64encode(value.encode()))
Path('cursor').write_text('safe')
print('withdrawn')
""")
    result = _tool(space, "scripts", {"action": "run", "script_id": "cache_state"})
    receipt = json.loads(result.output)
    drawer = Path(space.agent.home_paths.owner_home_dir) / "script_data" / "cache_state"
    assert receipt["started"] and receipt["exit_code"] == 0
    assert not result.ok and receipt["error_code"] == "SCRIPT_DRAWER_CREDENTIAL_QUARANTINED"
    assert not (drawer / "cache").exists() and (drawer / "cursor").read_text() == "safe"
    withdrawn = "withdrawn" not in result.output
    assert withdrawn


def test_encoded_datasource_in_spec_and_export(tmp_path):
    secret = secrets.token_hex(16)
    encoded = base64.b64encode(secret.encode()).decode()
    summary = DatasourceStore(tmp_path).save_datasource(
        {"datasource_id": "metrics", "kind": "sqlite", "title": "指标", "database_path": ":memory:",
         "options": {encoded: [encoded]}}, secret_payload={"password": secret},
    )
    exported = sanitize_bundle_files({"note.txt": encoded.encode()}, owner_home=tmp_path,
                                     extra_secrets=datasource_secret_values(tmp_path),
                                     allow_secret_placeholder_replace=True)
    checks = {"spec": summary["options"] == {"<redacted>": ["<redacted>"]},
              "export": encoded.encode() not in exported["note.txt"]}
    assert checks == {"spec": True, "export": True}


def test_stdout_cut_hides_encoded_datasource_prefix(space):
    owner = Path(space.agent.home_paths.owner_home_dir)
    secret = secrets.token_hex(8) + "中" * 12
    _save_datasource_script(
        space, "burst_out", secret,
        f"pad = {script_runner.MAX_OUTPUT_BYTES} - 16\n"
        "os.write(1, b'begin\\n'.ljust(pad, b'.') + quote(value, safe='').encode())\n",
    )
    result = script_runner.ScriptRunner(owner).run_script("burst_out")
    assert result.error_code == "SCRIPT_OUTPUT_LIMIT"
    assert result.full_stdout.startswith("begin\n")
    leaked = secret[:16] in result.full_stdout or secret[:16] in result.escalation_context["stdout_tail"]
    assert not leaked


def test_sdk_probe_redacts_before_stderr_cut(monkeypatch):
    secret = secrets.token_hex(16)
    probe = SimpleNamespace(returncode=1, stdout=b"", stderr=secret.encode() + b"." * (512 - 16))
    monkeypatch.setattr(script_runner.sys, "platform", "darwin")
    monkeypatch.setattr(script_runner.subprocess, "run", lambda *args, **kwargs: probe)
    with configured_secret_redaction((secret,)), pytest.raises(script_runner.SandboxUnavailableError) as exc:
        script_runner._sdk_native_read_files("/synthetic/failing-python")
    leaked = secret[16:] in str(exc.value)
    assert not leaked


def test_drawer_removal_stays_with_checked_parent(tmp_path, space, monkeypatch):
    owner = Path(space.agent.home_paths.owner_home_dir)
    base = owner / "script_data"
    saved = owner / "original"
    external = tmp_path / "separate"
    for parent in (base, external):
        nested = parent / "cursor" / "nested"
        nested.mkdir(parents=True)
        (nested / "state").write_text("keep", encoding="utf-8")
    (base / "cursor" / "link").symlink_to(external, target_is_directory=True)
    remove_tree = shutil.rmtree

    @wraps(remove_tree)
    def swap_parent(path, *args, **kwargs):
        if Path(path).name == "cursor":
            base.rename(saved)
            base.symlink_to(external, target_is_directory=True)
        return remove_tree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", swap_parent)
    assert remove_script_drawer(owner, "cursor")
    assert base.is_symlink()
    assert (external / "cursor" / "nested" / "state").is_file()
    assert not (saved / "cursor").exists()


def test_replaced_drawer_refused_after_admission(space, monkeypatch):
    owner = Path(space.agent.home_paths.owner_home_dir)
    drawer = owner / "script_data" / "cursor"
    ScriptStore(owner).save_script(AssetDescriptor(id="cursor", kind="script", name="游标"), "print('ran')")

    def replace_drawer():
        drawer.rename(drawer.with_name("original"))
        drawer.mkdir()

    gate = _gate_with_hook(monkeypatch, replace_drawer)
    result = _tool(space, "scripts", {"action": "run", "script_id": "cursor"})
    receipt = json.loads(result.output)
    assert drawer.with_name("original").is_dir() and gate.snapshot()["active"] == 0
    assert not result.ok and receipt["error_code"] == "SCRIPT_DRAWER_CHANGED"
    assert receipt["started"] is False and receipt["exit_code"] is None
    assert receipt["effect_outcome"] == "not_started" and receipt["stdout"] == ""
    assert "数据目录" in receipt["error_message"] and "未启动" in receipt["error_message"]
    assert "退出码" not in receipt["error_message"]
