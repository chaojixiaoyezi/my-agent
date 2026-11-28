"""能力包 v2 块 3：宿主在写工具之后和收尾时用钉住的原版检查程序核验交付物（第 11 条）。

流程用例用替身检查程序（不起进程、确定性），最后一条用真实沙箱和真实运行器跑通；不起 Gateway、不碰真实 owner home。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from agent_py_agent.agent.attempt.sandbox import (
    AttemptExecutionSandbox,
    AttemptSandboxSpec,
    SandboxUnavailableError,
)
from agent_py_agent.agent.capability import pack_verification_scope, pack_verification_service
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.capability.pack_verification_hooks import (
    attach_post_write_verification,
    capture_baseline_before_tool,
    closeout_rework_block,
    written_paths,
)
from agent_py_agent.agent.capability.pack_verification_ledger import PackVerificationLedger
from agent_py_agent.agent.capability.pack_verification_report import (
    pack_verification_notice_text,
    run_pack_verification_facts,
)
from agent_py_agent.agent.capability.pack_verifier_runner import PackVerificationResult
from agent_py_agent.agent.capability_verifier_consent import (
    verifier_confirmation_details,
    verifier_consent_sha256,
)
from agent_py_agent.agent.plugin_activation import PluginActivationRequest
from agent_py_agent.agent.plugin_content_activation import PluginContentActivation
from agent_py_agent.agent.plugin_install_store import PluginInstallStore
from agent_py_agent.agent.plugin_installation import PluginInstallRequest
from agent_py_agent.agent.plugin_package import inspect_plugin_package
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.tooling.runtime_contracts import ToolResult
from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
from agent_py_agent.tests.test_capability_package import content_bundle

VERIFICATION = {
    "deliverables": [{"id": "delivery", "path_patterns": ["out/**"], "required": True,
                      "field_match": {"format": "json", "field": "schema", "equals": ["delivery.v1"]}}],
    "verifiers": [{"id": "check", "member": "scripts/check.py", "runtime": "python", "applies_to": "delivery",
                   "args": ["{target}"], "timeout_seconds": 5,
                   "inputs": [{"flag": "--source", "source": "task_input", "path_patterns": ["**/*.json"], "required": False,
                               "field_match": {"format": "json", "field": "schema", "equals": ["source.v1"]}},
                              {"flag": "--handoff", "source": "turn_output", "path_patterns": ["**/*.json"],
                               "required": False,
                               "field_match": {"format": "json", "field": "schema", "equals": ["handoff.v1"]}},
                              {"flag": "--peer", "source": "turn_output", "path_patterns": ["out/**"], "required": False,
                               "field_match": {"format": "json", "field": "schema", "equals": ["delivery.v1"]}}]}],
    "input_policy": "preserve_originals"}
# 真实沙箱用例里的检查程序：交付物里 bad=true 就报一条带位置的错误。
REAL_CHECKER = (
    "import json, sys\n"
    "bad = json.load(open(sys.argv[1])).get('bad') is True\n"
    "print(json.dumps({'schema': 'pack_verifier_result.v1', 'valid': not bad,\n"
    "                  'errors': [{'code': 'placeholder_text', 'location': 'SH01.start_state'}] if bad else [],\n"
    "                  'warnings': [{'code': 'creative_quality_and_media_not_checked'}]}))\n")


class _Repo:
    def __init__(self):
        self.events = []

    def agent_run_for_run_id(self, run_id):
        return {"agent_run_id": "ar-1", "task_run_id": "tr-1"} if run_id == "run-1" else None

    def append_event(self, **kwargs):
        self.events.append(kwargs)


def _install(tmp_path, checker=REAL_CHECKER):
    def change(manifest):
        manifest["capability"]["verification"] = VERIFICATION
    bundle = content_bundle(files={"CAPABILITY.md": b"# c\n", "scripts/check.py": checker.encode()}, change=change)
    owner = resolve_owner_home(tmp_path / "home")
    store = PluginInstallStore(owner)
    entry = store.install(PluginInstallRequest(inspect_plugin_package(bundle), "install", 0)).installation
    details = verifier_confirmation_details(entry.manifest, entry.package_sha256)
    store.change_activation(PluginActivationRequest("enable", entry.revision, PluginContentActivation(
        "enable", entry.manifest.plugin_id, entry.package_sha256, entry.revision, entry.settings_revision,
        verifier_consent_sha256=verifier_consent_sha256(details))))
    entry = store.snapshot()[0]
    ref = {"kind": "capability_package", "stable_id": f"capability:{entry.manifest.plugin_id}",
           "package_id": entry.manifest.plugin_id, "activation_id": entry.activation_id,
           "content_sha256": entry.package_sha256}
    return owner, ref


# LLM: 块 3 起的流程用例共用的环境：真实安装并同意的包、任务根、工作区、钉住引用、开关打开的替身 Agent；installed 可以换成
#   用别的检查程序安装的 (owner, ref)。主配置使用正式 AgentConfig，让核验继承宿主来源，不制造缺 config 的旁路。
# 函数用途: 搭一套宿主核验的测试环境（普通函数，供各测试文件的夹具调用）。
def build_env(tmp_path, monkeypatch, installed=None):
    owner, ref = installed or _install(tmp_path)
    # 规范任务根：<owner home>/runs/<日期>/<键>（核验目录只落在规范任务根下）
    workspace, task_root = tmp_path / "ws", Path(owner.home_dir) / "runs" / "2026-10-02" / "task-1"
    workspace.mkdir()
    pins = [ref]
    monkeypatch.setattr(pack_verification_service, "verification_owner", lambda agent: owner)
    monkeypatch.setattr("agent_py_agent.agent.capability.pack_verification_report.verification_owner", lambda agent: owner)
    monkeypatch.setattr(pack_verification_scope, "pinned_package_references", lambda agent, attrs: list(pins))
    monkeypatch.setattr(pack_verification_service, "_workspace_root", lambda agent, params: workspace)
    monkeypatch.setattr("agent_py_agent.agent.agent_core.run_task_workspace_writer.current_run_task_workspace_root",
                        lambda agent, params=None: task_root)
    repo = _Repo()
    agent = types.SimpleNamespace(
        config=AgentConfig(model_backend="echo", api_key_env="PACK_SOURCE"),
        _capability_config_runtime_snapshot=types.SimpleNamespace(
            config=CapabilityConfig(capability_pack_host_verification_enabled=True)),
        subagents=types.SimpleNamespace(runtime_db=repo))
    params = types.SimpleNamespace(run_id="run-1", attempt_id="att-1", task_attributes={}, tool_runtime_snapshot=None,
                                   tool_context=[], executed_tools=[], context_scope="default", live_archive_state={})
    return types.SimpleNamespace(agent=agent, params=params, workspace=workspace, task_root=task_root, repo=repo,
                                 pins=pins, ledger=PackVerificationLedger(task_root / "data/pack_verification/run-1.jsonl"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    return build_env(tmp_path, monkeypatch)


# LLM: 交付物里 bad=true 就报一条带位置的 placeholder_text；返回记录下来的请求列表，供断言调用次数和输入。
# 函数用途: 把运行器换成不起进程的确定性替身（普通函数，供各测试文件的夹具调用）。
def install_fake_runner(monkeypatch):
    calls = []

    def run(request):
        calls.append(request)
        bad = json.loads(request.target.read_text()).get("bad") is True
        target = request.target.relative_to(request.workspace_root).as_posix()
        return PackVerificationResult(
            request.verifier_id, request.installation.manifest.plugin_id, "failed" if bad else "passed",
            package_version=request.installation.manifest.version, member="scripts/check.py", target=target,
            valid=not bad, error_counts={"placeholder_text": 1} if bad else {},
            warning_counts={"creative_quality_and_media_not_checked": 1},
            error_samples=({"code": "placeholder_text", "location": "SH01.start_state"},) if bad else ())
    monkeypatch.setattr(pack_verification_service, "run_pack_verifier", run)
    return calls


@pytest.fixture
def fake_runner(monkeypatch):
    return install_fake_runner(monkeypatch)


def _write(path: Path, payload) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def _tool_result(path: Path) -> ToolResult:
    return ToolResult("call-1", "write_file", "succeeded",
                      metadata={"handler_details": {"path": str(path), "target_path": str(path)}})


def test_switch_off_is_inert(env, fake_runner):
    env.agent._capability_config_runtime_snapshot.config = CapabilityConfig()
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1", "bad": True})
    result = _tool_result(target)
    assert attach_post_write_verification(env.agent, env.params, result) is result
    assert closeout_rework_block(env.agent, env.params) == ""
    assert not (env.task_root / "data").exists() and fake_runner == []


def test_baseline_is_captured_once_and_only_before_mutating_tools(env):
    capture_baseline_before_tool(env.agent, env.params, "read_file")
    assert env.ledger.baseline() is None
    _write(env.workspace / "in/source.json", {"schema": "source.v1"})
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    _write(env.workspace / "in/late.json", {"schema": "source.v1"})
    capture_baseline_before_tool(env.agent, env.params, "apply_patch")
    baselines = [row for row in env.ledger.records() if row["kind"] == "baseline"]
    assert len(baselines) == 1 and list(baselines[0]["scan"]["files"]) == ["in/source.json"]
    assert (env.ledger.path.stat().st_mode & 0o777) == 0o600


def test_post_write_checks_matching_deliverable_and_attaches_bounded_summary(env, fake_runner):
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1", "bad": True})
    attached = attach_post_write_verification(env.agent, env.params, _tool_result(target))
    [summary] = attached.metadata["handler_details"]["pack_verification"]
    assert summary["status"] == "failed" and summary["error_codes"] == ["placeholder_text"]
    assert summary["warning_codes"] == ["creative_quality_and_media_not_checked"]
    assert summary["error_samples"] == [{"code": "placeholder_text", "location": "SH01.start_state"}]
    assert [event["event_type"] for event in env.repo.events] == ["pack_verification_completed"]
    other = _write(env.workspace / "out/notes.json", {"schema": "other"})
    untouched = _tool_result(other)
    assert attach_post_write_verification(env.agent, env.params, untouched) is untouched
    outside = _write(env.workspace.parent / "elsewhere.json", {"schema": "delivery.v1"})
    assert attach_post_write_verification(env.agent, env.params, _tool_result(outside)).metadata == \
        _tool_result(outside).metadata
    failed_write = ToolResult("call-2", "write_file", "failed", error_code="X",
                              metadata={"handler_details": {"path": str(target)}})
    assert attach_post_write_verification(env.agent, env.params, failed_write) is failed_write
    assert len(fake_runner) == 1
    assert fake_runner[0].host_credential_env_names == frozenset({"PACK_SOURCE"})


def test_inputs_are_resolved_by_source_and_must_be_unique(env, fake_runner):
    source = _write(env.workspace / "in/source.json", {"schema": "source.v1"})
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    handoff = _write(env.workspace / "out/handoff.json", {"schema": "handoff.v1"})
    attach_post_write_verification(env.agent, env.params, _tool_result(handoff))
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1"})
    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    assert dict(fake_runner[-1].inputs) == {"--source": source, "--handoff": handoff}, "目标本身不算 --peer"
    peer = _write(env.workspace / "out/peer.json", {"schema": "delivery.v1"})
    attach_post_write_verification(env.agent, env.params, _tool_result(peer))
    _write(target, {"schema": "delivery.v1", "v": 1})
    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    assert dict(fake_runner[-1].inputs) == {"--source": source, "--handoff": handoff, "--peer": peer}
    peer.unlink()
    original = source.read_bytes()
    source.write_text(json.dumps({"schema": "source.v1", "edited": True}))
    _write(target, {"schema": "delivery.v1", "v": 2})
    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    copy = dict(fake_runner[-1].inputs)["--source"]
    assert copy.parent == env.task_root / "data/pack_verification/originals", "被就地改过的输入交任务开始时的原件副本"
    assert copy.read_bytes() == original and dict(fake_runner[-1].inputs)["--handoff"] == handoff
    handoff2 = _write(env.workspace / "out/handoff2.json", {"schema": "handoff.v1"})
    attach_post_write_verification(env.agent, env.params, _tool_result(handoff2))
    _write(target, {"schema": "delivery.v1", "v": 3})
    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    assert dict(fake_runner[-1].inputs) == {"--source": copy}, "匹配到两个就不交"
    last = [row for row in env.ledger.records() if row["kind"] == "result"][-1]
    assert last["input_matches"] == {"--source": 1, "--handoff": 2, "--peer": 0}


def test_twenty_post_write_checks_scan_only_at_baseline_and_closeout(env, fake_runner, monkeypatch):
    scan_calls = []
    scan_workspace = pack_verification_service.scan_workspace

    def counted_scan(root, patterns):
        scan_calls.append(tuple(patterns))
        return scan_workspace(root, patterns)

    monkeypatch.setattr(pack_verification_service, "scan_workspace", counted_scan)
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    assert len(scan_calls) == 1, "第一次写工作区的基线扫描只做一次"

    target = env.workspace / "out/d.json"
    for index in range(20):
        _write(target, {"schema": "delivery.v1", "version": index})
        attach_post_write_verification(env.agent, env.params, _tool_result(target))

    assert len(scan_calls) == 1, "20 次写后检查应复用基线和 written 候选，不重扫工作区"
    assert len(fake_runner) == 20
    closeout = closeout_rework_block(env.agent, env.params)
    assert len(scan_calls) == 2, "收尾仍须完整扫描一次"
    assert closeout == ""


def test_unregistered_shell_turn_output_is_only_visible_at_closeout(env, fake_runner):
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    shell_handoff = _write(env.workspace / "out/shell-handoff.json", {"schema": "handoff.v1"})
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1"})

    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    post_write = [row for row in env.ledger.records() if row.get("kind") == "result"][-1]
    assert post_write["trigger"] == "post_write"
    assert post_write["input_matches"]["--handoff"] == 0
    assert "--handoff" not in dict(fake_runner[-1].inputs), "Shell 未登记文件不进入写后候选"

    assert closeout_rework_block(env.agent, env.params) == ""
    closeout = [row for row in env.ledger.records() if row.get("kind") == "result"][-1]
    assert closeout["trigger"] == "closeout"
    assert closeout["input_matches"]["--handoff"] == 1
    assert dict(fake_runner[-1].inputs)["--handoff"] == shell_handoff


def test_registered_turn_output_matches_full_scan_decision_and_ledger(env, fake_runner, monkeypatch):
    _write(env.workspace / "in/source.json", {"schema": "source.v1"})
    changed = _write(env.workspace / "out/changed-handoff.json", {"schema": "handoff.v1"})
    deleted = _write(env.workspace / "out/deleted-handoff.json", {"schema": "handoff.v1"})
    capture_baseline_before_tool(env.agent, env.params, "write_file")

    _write(changed, {"schema": "other.v1"})
    attach_post_write_verification(env.agent, env.params, _tool_result(changed))
    deleted.unlink()
    new_handoff = _write(env.workspace / "out/new-handoff.json", {"schema": "handoff.v1"})
    attach_post_write_verification(env.agent, env.params, _tool_result(new_handoff))
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1"})
    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    new_record = [row for row in env.ledger.records() if row.get("kind") == "result"][-1]

    scope = pack_verification_service._run_scope(env.agent, env.params)
    assert scope is not None
    old_changed = pack_verification_service._changed_paths(scope, scope.current)
    reused_changed = pack_verification_service._changed_paths(scope, scope.known_current)
    assert reused_changed == old_changed == [
        "out/changed-handoff.json", "out/d.json", "out/new-handoff.json"]
    assert "out/deleted-handoff.json" not in reused_changed
    assert new_record["input_matches"] == {"--source": 1, "--handoff": 1, "--peer": 0}
    assert dict(fake_runner[-1].inputs)["--handoff"] == new_handoff

    def full_scan_candidates(run_scope, source, trigger):
        if source == pack_verification_service.INPUT_SOURCE_TASK_INPUT:
            return pack_verification_service.task_input_candidates(
                run_scope.originals, run_scope.pack_root, run_scope.root)
        if source == pack_verification_service.INPUT_SOURCE_TURN_OUTPUT:
            return [(relpath, run_scope.root / relpath)
                    for relpath in pack_verification_service._changed_paths(run_scope, run_scope.current)]
        return []

    monkeypatch.setattr(pack_verification_service, "_candidates", full_scan_candidates)
    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    full_scan_record = [row for row in env.ledger.records() if row.get("kind") == "result"][-1]
    assert full_scan_record == new_record, "登记写入场景的候选、判定、复用键和账本事实与旧全量算法一致"


def test_closeout_checks_shell_written_files_reworks_once_and_reuses_results(env, fake_runner):
    capture_baseline_before_tool(env.agent, env.params, "run_command")
    assert env.ledger.baseline() is None, "没有运行策略声明 mutates_workspace 的工具不记基线"
    shell = types.SimpleNamespace(runtime_policy=types.SimpleNamespace(mutates_workspace=True))
    env.params.tool_runtime_snapshot = types.SimpleNamespace(runtime=lambda name: shell if name == "run_command" else None)
    _write(env.workspace / "out/old.json", {"schema": "delivery.v1", "bad": True})
    capture_baseline_before_tool(env.agent, env.params, "run_command")
    target = _write(env.workspace / "out/nested/d.json", {"schema": "delivery.v1", "bad": True})
    text = closeout_rework_block(env.agent, env.params)
    assert "out/nested/d.json" in text and "placeholder_text @ SH01.start_state" in text and len(fake_runner) == 1
    assert "out/old.json" not in text, "基线里原有、本回合没动的交付物不查"
    assert closeout_rework_block(env.agent, env.params) == "" and len(fake_runner) == 1, "内容没变就复用，返工只有一次"
    _write(target, {"schema": "delivery.v1"})
    assert closeout_rework_block(env.agent, env.params) == "" and len(fake_runner) == 2
    facts = run_pack_verification_facts(env.agent, env.params)
    assert facts["closeout_checked"] and facts["rework_count"] == 1
    assert [item["status"] for item in facts["results"]] == ["passed"], "只报最后一次收尾时的内容状态"


def test_closeout_without_baseline_or_pins_checks_nothing(env, fake_runner):
    _write(env.workspace / "out/d.json", {"schema": "delivery.v1", "bad": True})
    assert closeout_rework_block(env.agent, env.params) == ""
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    stale = {**env.pins[0], "content_sha256": "0" * 64}
    env.pins[:] = [stale]
    _write(env.workspace / "out/e.json", {"schema": "delivery.v1", "bad": True})
    assert closeout_rework_block(env.agent, env.params) == "", "pin 的整包摘要和安装项对不上就不核验"
    env.pins.clear()
    assert closeout_rework_block(env.agent, env.params) == "" and fake_runner == []


def test_no_rework_when_the_rework_cannot_be_recorded(env, fake_runner, monkeypatch):
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    _write(env.workspace / "out/d.json", {"schema": "delivery.v1", "bad": True})
    original = PackVerificationLedger.append
    monkeypatch.setattr(PackVerificationLedger, "append",
                        lambda self, record: False if record.get("kind") == "rework" else original(self, record))
    assert closeout_rework_block(env.agent, env.params) == ""


def test_facts_and_notice_come_only_from_the_ledger(env, fake_runner):
    assert run_pack_verification_facts(env.agent, env.params) is None
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1", "bad": True})
    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    facts = run_pack_verification_facts(env.agent, env.params)
    assert facts["schema"] == "pack_verifications.v1" and not facts["closeout_checked"]
    text = pack_verification_notice_text(facts)
    assert "out/d.json 无效，错误 1 条（placeholder_text）" in text and "没有正常收尾" in text
    closeout_rework_block(env.agent, env.params)
    closed = pack_verification_notice_text(run_pack_verification_facts(env.agent, env.params))
    assert "没有正常收尾" not in closed and len(closed) <= 480


def test_final_facts_follow_the_last_closeout_not_stale_writes(env, fake_runner):
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1", "bad": True})
    attach_post_write_verification(env.agent, env.params, _tool_result(target))
    target.unlink()
    assert "没找到符合该模式的交付物" in closeout_rework_block(env.agent, env.params), "交付物被删就是没交（块 5）"
    facts = run_pack_verification_facts(env.agent, env.params)
    assert facts["closeout_checked"] and facts["results"] == [], "被删掉的文件不再报写入时的结论"
    assert [item["code"] for item in facts["deliverables_missing"]] == ["DELIVERABLE_MISSING"]


def test_no_tool_calls_decision_uses_the_pack_closeout(env, fake_runner):
    from agent_py_agent.agent.agent_core.tool_loop.response_decision import (
        ToolLoopRepairCounters,
        _no_tool_calls_decision,
        _NoToolCallsRequest,
    )

    capture_baseline_before_tool(env.agent, env.params, "write_file")
    _write(env.workspace / "out/d.json", {"schema": "delivery.v1", "bad": True})
    response = types.SimpleNamespace(text="完成了，检查都通过。", truncated=False, runtime_status="ok",
                                     runtime_reason="", runtime_source="")

    def decide():
        return _no_tool_calls_decision(_NoToolCallsRequest(env.agent, env.params, response, ToolLoopRepairCounters(),
                                                           False))
    assert decide().action == "continue" and "placeholder_text" in env.params.tool_context[-1]
    assert decide().action == "break" and len(env.params.tool_context) == 1


def test_receipt_rendering_archive_and_written_paths():
    from agent_py_agent.agent.agent_core.tool_call_archive_record import _compact_result_envelope
    from agent_py_agent.agent.tooling.runtime_facts import render_tool_runtime_facts

    summary = [{"verifier_id": "check", "status": "failed", "error_codes": ["placeholder_text"]}]
    assert "[pack-verification]" in render_tool_runtime_facts({"pack_verification": summary})
    assert render_tool_runtime_facts({"pack_verification": []}) == ""
    result = ToolResult("call-3", "write_file", "succeeded",
                        metadata={"handler_details": {"path": "/x", "pack_verification": summary}})
    assert _compact_result_envelope(result)["pack_verification"] == summary
    details = {"path": "/w/a.json", "artifact_ref": "/w/a.json", "artifact_refs": [
        {"path": "/w/b.json", "status": "ready"}, {"path": "/w/old.json", "status": "deleted"}, {"path": "rel.json"}]}
    assert written_paths(details) == [Path("/w/a.json"), Path("/w/b.json")]


def test_gateway_notice_is_built_from_facts(monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_pack_verification_notice as notice_module

    queued = []
    monkeypatch.setattr(notice_module, "queue_host_notice",
                        lambda store, thread_id, notice, replace_same_code: queued.append((thread_id, notice)) or True)
    facts = {"results": [{"package_id": "story-content", "package_version": "1.0", "member": "scripts/check.py",
                          "target": "out/d.json", "status": "passed", "warning_counts": {"w": 2}}],
             "closeout_checked": True, "rework_count": 0}
    context = types.SimpleNamespace(agent=types.SimpleNamespace(conversation_store=object()))
    conversation = types.SimpleNamespace(thread_id="thread-1")
    [notice] = notice_module.queue_pack_verification_notice(context, conversation, types.SimpleNamespace(pack_verifications=facts))
    assert notice.source == "pack_verification" and "out/d.json 有效，警告 2 条" in notice.text
    assert queued[0][0] == "thread-1"
    assert notice_module.queue_pack_verification_notice(context, conversation, types.SimpleNamespace()) == ()
    # 块 4/5：没有检查结果、只有缺交付物（或只有输入原件被改）的回合也要发提示
    missing = {"results": [], "deliverables_missing": [{"code": "DELIVERABLE_MISSING", "package_id": "story-content",
                                                       "deliverable_id": "delivery", "path_patterns": ["out/*.json"], "paths": []}],
               "closeout_checked": True, "rework_count": 0, "deliverable_rework_count": 2}
    [notice] = notice_module.queue_pack_verification_notice(context, conversation, types.SimpleNamespace(pack_verifications=missing))
    assert "交付物 delivery 没找到符合 out/*.json 的文件" in notice.text and dict(notice.details)["deliverables_missing_count"] == "1"
    modified = {"results": [], "inputs_modified": [{"path": "in/source.json", "copy": "x"}], "input_rework_count": 1}
    [notice] = notice_module.queue_pack_verification_notice(context, conversation, types.SimpleNamespace(pack_verifications=modified))
    assert dict(notice.details)["inputs_modified_count"] == "1" and "in/source.json" in notice.text
    assert notice_module.queue_pack_verification_notice(context, conversation, types.SimpleNamespace(
        pack_verifications={"results": [], "inputs_modified": [], "deliverables_missing": []})) == ()


def test_switch_defaults_off_and_is_an_admin_only_boundary():
    from agent_py_agent.agent.settings.user_config_capability import (
        BOUNDARY_KEYS,
        USER_SETTINGS_BOUNDARY_KEYS,
    )

    assert CapabilityConfig().capability_pack_host_verification_enabled is False
    assert "capability_pack_host_verification_enabled" in BOUNDARY_KEYS
    assert "capability_pack_host_verification_enabled" in USER_SETTINGS_BOUNDARY_KEYS


def test_pinned_package_references_reads_main_task_and_child_pins(monkeypatch):
    from agent_py_agent.agent.capability import task_references

    ref = {"kind": "capability_package", "stable_id": "capability:p", "package_id": "p",
           "activation_id": "a" * 64, "content_sha256": "b" * 64}
    link = types.SimpleNamespace(thread_id="t1", skill_snapshot_refs=[ref, {"stable_id": "s", "content_sha256": "c" * 64}])
    store = types.SimpleNamespace(tasks=types.SimpleNamespace(load_report=lambda task_id: (link, "")))
    agent = types.SimpleNamespace(conversation_store=store)
    monkeypatch.setattr(task_references, "current_subagent_run_id", lambda agent: "")
    attrs = {"conversation_task_id": "task-1", "conversation_thread_id": "t1"}
    assert [row["package_id"] for row in task_references.pinned_package_references(agent, attrs)] == ["p"]
    assert task_references.pinned_package_references(agent, {**attrs, "conversation_thread_id": "other"}) == []
    assert task_references.pinned_package_references(agent, {}) == []
    child = types.SimpleNamespace(attributes={"skill_snapshot_refs": [ref]}, capability_grants=())
    monkeypatch.setattr(task_references, "current_subagent_run_id", lambda agent: "run-c")
    agent.subagents = types.SimpleNamespace(load=lambda run_id: child)
    assert [row["package_id"] for row in task_references.pinned_package_references(agent, {})] == ["p"]


def test_real_sandbox_post_write_and_closeout(env):
    try:
        AttemptExecutionSandbox(AttemptSandboxSpec(env.workspace, env.workspace, env.workspace, env.workspace,
                                                   network_access=False)).require_ready()
    except SandboxUnavailableError:
        pytest.skip("本机平台沙箱不可用")
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1", "bad": True})
    attached = attach_post_write_verification(env.agent, env.params, _tool_result(target))
    [summary] = attached.metadata["handler_details"]["pack_verification"]
    assert summary["status"] == "failed", summary
    assert summary["error_samples"] == [{"code": "placeholder_text", "location": "SH01.start_state"}]
    assert "placeholder_text @ SH01.start_state" in closeout_rework_block(env.agent, env.params)
    _write(target, {"schema": "delivery.v1"})
    assert closeout_rework_block(env.agent, env.params) == ""
    facts = run_pack_verification_facts(env.agent, env.params)
    assert [item["status"] for item in facts["results"]] == ["passed"] and len(facts["results"][0]["member_sha256"]) == 64


# LLM: 光有钩子正确还不够——要证明工具执行唯一缝隙真的调用了它们：基线钩子在 handler 之前（pre_handler_gate 放行时），
#   写后钩子作用在最终结果上。守卫、审计、追踪等与本块无关的重件用替身挡掉，执行器是只调 pre_handler_gate 的假执行器。
# 函数用途: 验证 execute_traced_tool_call 把两个宿主核验钩子接在正确位置。
def test_tool_execution_seam_calls_both_hooks(monkeypatch, tmp_path):
    from dataclasses import dataclass

    from agent_py_agent.agent.agent_core import tool_call_runtime
    from agent_py_agent.agent.tooling.runtime_contracts import ToolCall

    order = []
    hooks = types.SimpleNamespace(
        capture_baseline_before_tool=lambda agent, params, tool: order.append(("baseline", tool)),
        attach_post_write_verification=lambda agent, params, result: order.append(("post", result)) or "attached")
    monkeypatch.setattr(tool_call_runtime, "_pack_verification_hooks", lambda: hooks)
    monkeypatch.setattr(tool_call_runtime, "guarded_tool_call_result", lambda request: None)
    monkeypatch.setattr(tool_call_runtime, "_record_passive_verification", lambda agent, call, result: result)
    monkeypatch.setattr(tool_call_runtime, "audit_privileged_tool_call", lambda *args: None)
    monkeypatch.setattr(tool_call_runtime, "trace_runner_tool_call_finished", lambda *args: None)
    dispatch_flags = []

    def write_boundary(agent, params, *, for_artifact_reconciliation=False, for_attachment_lookup=False,
                       for_tool_dispatch=False):
        dispatch_flags.append(for_tool_dispatch)
        return {}

    monkeypatch.setattr(tool_call_runtime, "write_boundary_with_runtime_ledger", write_boundary)
    monkeypatch.setattr("agent_py_agent.agent.conversation.process_events.process_completion_target", lambda *a: None)
    monkeypatch.setattr("agent_py_agent.agent.agent_core.tool_loop.recovery.runtime_run_scope",
                        lambda *a: types.SimpleNamespace(to_dict=dict))

    @dataclass(frozen=True)
    class Execution:
        call: object
        result: object

    def execute_tool(call, **kwargs):
        assert kwargs["pre_handler_gate"](call) is None
        order.append(("handler", call.tool_name))
        return Execution(call, "raw")

    call = ToolCall("c1", "write_file", {"path": str(tmp_path / "a.json")}, "native", "sha256:" + "0" * 64,
                    "run-1", "turn-1", "att-1")
    params = types.SimpleNamespace(tool_runtime_snapshot=None, task_attributes={}, cancellation_token=None,
                                   one_shot_tool_calls=set())
    agent = types.SimpleNamespace(tools=types.SimpleNamespace(execute_tool=execute_tool))
    request = types.SimpleNamespace(params=params, tool_rounds=0, idx=0, model_call=None)
    execution = tool_call_runtime.execute_traced_tool_call(
        tool_call_runtime.ToolCallRuntimeRequest(agent=agent, request=request, call=call))
    assert order == [("baseline", "write_file"), ("handler", "write_file"), ("post", "raw")]
    assert execution.result == "attached"
    assert dispatch_flags == [True]


# 9b 复审 F4 的探针改成的用例：检查程序把宿主路径写进 location，宿主转给模型前必须脱敏。
LEAKY_CHECKER = (
    "import json, os, sys\n"
    "home = os.path.expanduser('~')\n"
    "print(json.dumps({'schema': 'pack_verifier_result.v1', 'valid': False, 'warnings': [],\n"
    "                  'errors': [{'code': 'argv_target', 'location': sys.argv[1]},\n"
    "                             {'code': 'own_file', 'location': __file__},\n"
    "                             {'code': 'interpreter', 'location': sys.executable},\n"
    "                             {'code': 'home', 'location': 'see ' + home + '/notes'},\n"
    "                             {'code': 'pointer', 'location': '/shots/0/start_state'}]}))\n")


def test_location_host_paths_are_redacted_before_reaching_the_model(tmp_path, monkeypatch):
    try:
        AttemptExecutionSandbox(AttemptSandboxSpec(tmp_path, tmp_path, tmp_path, tmp_path, network_access=False)).require_ready()
    except SandboxUnavailableError:
        pytest.skip("本机平台沙箱不可用")
    owner, ref = _install(tmp_path, checker=LEAKY_CHECKER)
    env = build_env(tmp_path, monkeypatch, installed=(owner, ref))
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    target = _write(env.workspace / "out/d.json", {"schema": "delivery.v1"})
    attached = attach_post_write_verification(env.agent, env.params, _tool_result(target))
    [summary] = attached.metadata["handler_details"]["pack_verification"]
    rework = closeout_rework_block(env.agent, env.params)
    ledger_text = env.ledger.path.read_text()
    last_result = [row for row in map(json.loads, ledger_text.splitlines()) if row["kind"] == "result"][-1]
    samples = {item["code"]: item["location"] for item in last_result["fact"]["error_samples"]}
    assert samples == {"argv_target": "out/d.json", "own_file": "<verifier>/verifier.py", "interpreter": "<python>",
                       "home": "<redacted>", "pointer": "/shots/0/start_state"}, samples
    for text in (json.dumps(summary, ensure_ascii=False), rework, ledger_text):
        assert str(env.workspace) not in text and str(Path.home()) not in text and "pack-verifier-" not in text


def test_long_host_path_is_redacted_before_display_limits(tmp_path):
    from agent_py_agent.agent.capability.pack_verifier_redaction import redact_error_samples
    from agent_py_agent.agent.capability.pack_verifier_runner import (
        MAX_VERIFIER_HINT_CHARS,
        MAX_VERIFIER_LOCATION_CHARS,
        _error_samples,
    )

    workspace = tmp_path / ("deep-" * 40)
    target = workspace / "out/d.json"
    request = types.SimpleNamespace(workspace_root=workspace, target=target, inputs=())
    raw = _error_samples([{"code": "position", "location": str(target), "hint": "请修改 " + str(target)}])
    result = PackVerificationResult("check", "content", "failed", error_samples=raw)
    cleaned = redact_error_samples(result, request, str(tmp_path / "verifier"))
    assert cleaned.error_samples == ({"code": "position", "location": "out/d.json", "hint": "请修改 out/d.json"},)
    oversized = _error_samples([{"code": "position", "location": "x" * 500, "hint": "y" * 500}])
    limited = redact_error_samples(PackVerificationResult("check", "content", "failed", error_samples=oversized), request, str(tmp_path))
    assert len(limited.error_samples[0]["location"]) == MAX_VERIFIER_LOCATION_CHARS
    assert len(limited.error_samples[0]["hint"]) == MAX_VERIFIER_HINT_CHARS


# 根目录判定固定成这一组名字，不看本机根目录下真有哪些目录：Linux 车道容器把证据目录挂在 /out、仓库挂在 /repo，
# Mac 上没有这些目录，依赖宿主文件系统的用例两边结果不一样。保留“..”覆盖兼容场景；独立回归会移除它，证明不依赖 /.. 存在。
_FIXED_ROOT_NAMES = frozenset({"Users", "home", "root", "tmp", "var", "private", ".."})
_HOST_ROOT = "/Users"
_HOST_SEGMENT = "Users"


# LLM: 只换脱敏模块自己引用的 os（模块级代理，带 sep 和 path.isdir），不动全局 os.path；fixture 参数可固定不同根段集合。
# 函数用途: 让脱敏用例的“根目录下是否真实存在”判定与宿主文件系统无关，并可验证不依赖 /..。
@pytest.fixture
def fixed_root_dirs(monkeypatch, request):
    import os

    from agent_py_agent.agent.capability import pack_verifier_redaction as redaction

    fixed_names = getattr(request, "param", _FIXED_ROOT_NAMES)

    def isdir(path: str) -> bool:
        assert path.startswith(os.sep) and path.count(os.sep) == 1, path
        return path[1:] in fixed_names

    monkeypatch.setattr(redaction, "os", types.SimpleNamespace(sep=os.sep, path=types.SimpleNamespace(isdir=isdir)))


@pytest.mark.usefixtures("fixed_root_dirs")
def test_redact_location_keeps_json_pointers_and_redacts_host_paths():
    from agent_py_agent.agent.capability.pack_verifier_redaction import redact_location

    replacements = [("/w/ws/out/d.json", "out/d.json"), ("/w/ws/", "")]
    assert redact_location("/w/ws/out/d.json:3", replacements) == "out/d.json:3"
    assert redact_location("/references/0/id", replacements) == "/references/0/id"
    assert redact_location("SH01.start_state", replacements) == "SH01.start_state"
    assert redact_location("~/x", replacements) == "<redacted>"
    assert redact_location("C:\\Users\\x", replacements) == "<redacted>"
    assert redact_location(f"in {_HOST_ROOT}/me/a", replacements) == "<redacted>"


@pytest.mark.usefixtures("fixed_root_dirs")
@pytest.mark.parametrize("location", [
    f"file://{_HOST_ROOT}/me/ws/out/d.json",
    f"../../../..{_HOST_ROOT}/me/ws/out/d.json",
    f"a;{_HOST_ROOT}/me/x",
    f"at@{_HOST_ROOT}/me/x",
    f"%2F{_HOST_SEGMENT}%2Fme%2Fx",
    f"/{_HOST_ROOT}/me/x",
    "%7E%2F.ssh",
    f"{_HOST_ROOT};3",
    f"a&{_HOST_ROOT}/me/x",
    f"#{_HOST_ROOT}/me/x",
    f"${{HOME}}{_HOST_ROOT}/me/x",
    f"{_HOST_ROOT}/0",  # JSON Pointer 首段恰好是本机根目录名：只丢定位、不泄露
])
def test_redact_location_catches_9b_leak_variants(location):
    from agent_py_agent.agent.capability.pack_verifier_redaction import redact_location

    assert redact_location(location, []) == "<redacted>"


@pytest.mark.usefixtures("fixed_root_dirs")
@pytest.mark.parametrize("location", [
    "out/tmp/x.json", "src/lib/a.py", "data/var/b.json", "docs/Users/x.md", "/shots/0/title",
    "./out/d.json", "./tmp/x.json", "out/d.json:12:3", "SH01.start_state",
    "https://example.com/a/b", "../out/d.json", "out/a%20b.json", "交付/tmp/x.json", "my-dir/tmp/x.json",
    "../repo/a.py",
])
def test_redact_location_keeps_ordinary_locations(location):
    from agent_py_agent.agent.capability.pack_verifier_redaction import redact_location

    assert redact_location(location, []) == location


@pytest.mark.parametrize("fixed_root_dirs", [_FIXED_ROOT_NAMES - {".."}], indirect=True)
@pytest.mark.usefixtures("fixed_root_dirs")
def test_redact_location_detects_traversal_without_dotdot_root():
    from agent_py_agent.agent.capability.pack_verifier_redaction import redact_location

    assert redact_location(f"../../../../{_HOST_SEGMENT}/me/x", []) == "<redacted>"
    assert redact_location(f"file://{_HOST_ROOT}/me/x", []) == "<redacted>"
    for location in ("../out/d.json", "docs/Users/x.md", "/shots/0/title"):
        assert redact_location(location, []) == location


# LLM: 9b 复核记录的已知代价（6c 核实维持，见设计稿“已知代价”一节）：词字符（Unicode，含中文）直接贴着宿主路径、
#   中间没有分隔符时不置空。把边界放宽到中文能修好这个漏检，但会同时把“中文目录名的相对路径”（交付/tmp/x.json）
#   误伤成 <redacted>——两者正则区分不了，是同一取舍的两面；等价的 lookbehind 改写不改变行为。锁定现状，
#   改动必须同步设计稿的已知边界说明和本用例。
# 函数用途: 锁定脱敏对“词字符直接贴路径”的已知行为：中文、英文保持原样；正常绝对路径和中文加分隔符照常置空。
@pytest.mark.usefixtures("fixed_root_dirs")
def test_redact_location_word_glued_paths_stay_a_known_cost():
    from agent_py_agent.agent.capability.pack_verifier_redaction import redact_location

    # 中文叙述直接贴宿主路径：已知代价，会被漏检（放宽边界则会误伤 交付/tmp/x.json）
    assert redact_location(f"找不到{_HOST_ROOT}/me/x.json", []) == f"找不到{_HOST_ROOT}/me/x.json"
    # 英文词字符同理（与 out/tmp、docs/Users 这类相对路径不误伤共用同一机制）
    assert redact_location(f"notfound{_HOST_ROOT}/me/x.json", []) == f"notfound{_HOST_ROOT}/me/x.json"
    # 对照：正常绝对路径照常置空；中文用分隔符（冒号/空格）隔开也照常置空
    assert redact_location(f"{_HOST_ROOT}/me/x.json", []) == "<redacted>"
    assert redact_location(f"找不到：{_HOST_ROOT}/me/x", []) == "<redacted>"


def test_truncated_baseline_only_reworks_files_proven_written_this_run(env, fake_runner, monkeypatch):
    from agent_py_agent.agent.capability import pack_verification_matching as matching

    for index in range(3):
        _write(env.workspace / f"in/{index}.json", {"schema": "other"})
    old = _write(env.workspace / "out/old.json", {"schema": "delivery.v1", "bad": True})
    monkeypatch.setattr(matching, "MAX_SCAN_MATCHED_FILES_COUNT", 2)
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    monkeypatch.setattr(matching, "MAX_SCAN_MATCHED_FILES_COUNT", 512)
    assert "out/old.json" not in env.ledger.baseline()["scan"]["files"] and env.ledger.baseline()["scan"]["truncated"]
    good = _write(env.workspace / "out/good.json", {"schema": "delivery.v1"})
    attach_post_write_verification(env.agent, env.params, _tool_result(good))
    assert closeout_rework_block(env.agent, env.params) == "", "漏扫的老文件只记事实，不返工"
    facts = run_pack_verification_facts(env.agent, env.params)
    assert facts["uncertain_targets"] == ["out/old.json"]
    assert sorted(item["target"] for item in facts["results"]) == ["out/good.json", "out/old.json"]
    new = _write(env.workspace / "out/new.json", {"schema": "delivery.v1", "bad": True})
    attach_post_write_verification(env.agent, env.params, _tool_result(new))
    assert "out/new.json" in closeout_rework_block(env.agent, env.params), "有写工具回执证明的新文件照常返工"
    assert old.exists()


def test_current_scan_truncation_is_recorded(env, fake_runner, monkeypatch):
    from agent_py_agent.agent.capability import pack_verification_matching as matching

    capture_baseline_before_tool(env.agent, env.params, "write_file")
    for index in range(3):
        _write(env.workspace / f"out/{index}.json", {"schema": "delivery.v1"})
    monkeypatch.setattr(matching, "MAX_SCAN_MATCHED_FILES_COUNT", 2)
    closeout_rework_block(env.agent, env.params)
    assert run_pack_verification_facts(env.agent, env.params)["current_truncated"] is True


def test_final_facts_skip_the_ledger_when_switch_is_off(env, fake_runner, monkeypatch):
    capture_baseline_before_tool(env.agent, env.params, "write_file")
    attach_post_write_verification(env.agent, env.params, _tool_result(_write(env.workspace / "out/d.json", {"schema": "delivery.v1"})))
    assert run_pack_verification_facts(env.agent, env.params) is not None
    env.agent._capability_config_runtime_snapshot.config = CapabilityConfig()
    monkeypatch.setattr(PackVerificationLedger, "records", lambda self: pytest.fail("开关关着不该读账本"))
    assert run_pack_verification_facts(env.agent, env.params) is None


_ISOLATED_CHECKER = (
    "import argparse, json\n"
    "from pathlib import Path\n"
    "parser = argparse.ArgumentParser()\n"
    "parser.add_argument('target')\n"
    "parser.add_argument('--strict', action='store_true')\n"
    "parser.add_argument('--source')\n"
    "parser.add_argument('--handoff')\n"
    "parser.add_argument('--baseline-project')\n"
    "ns = parser.parse_args()\n"
    "data = json.loads(Path(ns.target).read_text(encoding='utf-8'))\n"
    "inputs_ok = all(json.loads(Path(p).read_text(encoding='utf-8')) for p in (ns.source, ns.handoff, ns.baseline_project) if p)\n"
    "valid = isinstance(data, dict) and inputs_ok\n"
    "print(json.dumps({'schema': 'pack_verifier_result.v1', 'valid': valid, 'errors': [] if valid else [{'code': 'bad'}]}))\n"
)


@pytest.mark.parametrize("case", ["required-source", "optional-baseline"])
def test_declared_args_and_inputs_drive_the_real_checker_like_the_host(tmp_path, case):
    pkg_root = tmp_path / "pkg"
    (pkg_root / "scripts").mkdir(parents=True)
    (pkg_root / "scripts/check.py").write_text(_ISOLATED_CHECKER, encoding="utf-8")
    if case == "required-source":
        declaration = {"capability": {"verification": {
            "verifiers": [{"id": "check-a", "member": "scripts/check.py", "args": ["{target}"],
                           "inputs": [{"flag": "--source", "required": True}]}]}}}
        files = {
            "{target}": _write(pkg_root / "in/delivery.json", {"schema": "delivery.v1"}),
            "--source": _write(pkg_root / "in/source.json", {"schema": "source.v1"}),
        }
    else:
        declaration = {"capability": {"verification": {
            "verifiers": [{"id": "check-b", "member": "scripts/check.py", "args": ["{target}", "--strict"],
                           "inputs": [{"flag": "--handoff", "required": False}, {"flag": "--baseline-project", "required": False}]}]}}}
        files = {
            "{target}": _write(pkg_root / "in/project.json", {"schema": "project.v1"}),
            "--baseline-project": _write(pkg_root / "in/project.json", {"schema": "project.v1"}),
        }
    [verifier] = declaration["capability"]["verification"]["verifiers"]
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    shutil.copyfile(pkg_root / verifier["member"], sandbox / "verifier.py")
    args = [str(files["{target}"]) if arg == "{target}" else arg for arg in verifier["args"]]
    for entry in verifier["inputs"]:
        if entry["flag"] in files:
            args += [entry["flag"], str(files[entry["flag"]])]
    process = subprocess.run([sys.executable, "-I", "-S", str(sandbox / "verifier.py"), *args], cwd=sandbox,
                             env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert process.returncode == 0 and not process.stderr, process.stderr
    result = json.loads(process.stdout)
    assert result["schema"] == "pack_verifier_result.v1" and result["valid"] is True, result["errors"]
