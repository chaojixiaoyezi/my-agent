"""本地脚本的失败回执与工作流重试分别验证。只有已证明未启动的瞬态失败可以重试。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine
from agent_py_agent.agent.workflows.models import ScriptExecutionResult

# 只声明本地文件目标：脚本按非网络运行（未声明目标的脚本沿原规则默认开网络）。
_LOCAL = [{"target_id": "local", "type": "file", "endpoint": "workspace"}]


def _flaky(marker_dir):
    marker = marker_dir / "attempt-marker"
    return (f"import json, pathlib, sys\nmarker = pathlib.Path({str(marker)!r})\nseen = marker.exists()\n"
            "marker.write_text('1')\nif not seen:\n    sys.exit(9)\nprint(json.dumps({'value': 1}))\n")


def _engine(home, marker_dir):
    engine = WorkflowEngine(home)
    engine.runner = ScriptRunner(home, extra_write_roots=(marker_dir,))
    return engine


def _script(home, code, script_id="collect", **options):
    folder = home / "scripts" / script_id
    folder.mkdir(parents=True, exist_ok=True)
    metadata = {"id": script_id, "kind": "script", "name": "fixture", "owner_id": "alice", "data_sources": [],
                "access_targets": _LOCAL, "io_contract": {"outputs": ["value"]}, "entrypoint": "main.py",
                "interpreter": "python3", "timeout_seconds": 5, **options}
    (folder / "script.json").write_text(json.dumps(metadata))
    (folder / "main.py").write_text(code)


def _workflow(**step_options):
    step = {"step_id": "collect", "name": "collect", "mode": "deterministic_script", "script_id": "collect",
            "retry_policy": {"max_attempts": 2, "retryable_codes": ["SCRIPT_EXIT_NONZERO"]}, **step_options}
    return {"descriptor": {"id": "flaky", "kind": "workflow", "name": "flaky", "owner_id": "alice"}, "steps": [step]}


@pytest.mark.parametrize(("code", "options", "expected"), [
    ("import sys; sys.exit(1)", {}, "failed"),
    ("import sys; sys.exit(1)", {"access_targets": []}, "unknown"),
    # 网络被沙箱实际拒绝且无数据源时，超时被杀也不可能有外部效果：确定失败（effect_basis=sandbox_no_network）。
    ("import time; time.sleep(5)", {"timeout_seconds": 0.2}, "failed"),
    ('print(\'{"value": 1}\')', {}, "confirmed"),
])
def test_runner_outcome_for_observed_exits(tmp_path, code, options, expected):
    _script(tmp_path, code, **options)
    result = ScriptRunner(tmp_path).run_script("collect", {})
    assert result.effect_outcome == expected


def test_inert_sources_do_not_change_local_outcome(tmp_path):
    _script(tmp_path, "import sys; sys.exit(1)",
            data_sources=[{"source_id": "apps", "system": "logs", "query_scope": {"active_appnames": ["A"]}}])
    assert ScriptRunner(tmp_path).run_script("collect", {}).effect_outcome == "failed"


def test_missing_entrypoint_is_not_started(tmp_path):
    _script(tmp_path, "print(1)")
    (tmp_path / "scripts" / "collect" / "main.py").unlink()
    assert ScriptRunner(tmp_path).run_script("collect", {}).effect_outcome == "not_started"


def test_declared_retry_does_not_replay_an_executed_local_failure(tmp_path):
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    _script(tmp_path, _flaky(marker_dir))
    run = _engine(tmp_path, marker_dir).run_workflow(_workflow(on_error="fail"))
    step = run.steps[0]
    assert run.status == step.status == "failed"
    assert step.attempt_count == 1 and step.max_attempts == 2
    assert step.error_code == "SCRIPT_EXIT_NONZERO"
    assert step.escalation_result["effect_outcome"] == "failed"
    assert step.escalation_result["retry_suppressed_reason"] == "UNCERTAIN_EFFECT_REPLAY_FORBIDDEN"
    assert not step.escalation_result.get("retry_history")
    assert (marker_dir / "attempt-marker").read_text() == "1"


def test_network_on_failure_still_refuses_replay(tmp_path):
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    _script(tmp_path, _flaky(marker_dir), access_targets=[])
    run = _engine(tmp_path, marker_dir).run_workflow(_workflow(on_error="fail"))
    step = run.steps[0]
    assert step.attempt_count == 1 and step.status == "failed"
    assert step.escalation_result["retry_suppressed_reason"] == "UNCERTAIN_EFFECT_REPLAY_FORBIDDEN"


def test_exhausted_retries_still_escalate(tmp_path, monkeypatch):
    _script(tmp_path, "import sys; sys.exit(3)")
    calls = []

    def timed_out_before_launch(self, script_id, inputs, **options):
        calls.append(script_id)
        return ScriptExecutionResult(script_id, False, None, 0, 0, 0, {}, "", "",
                                     error_code="TOOL_TIMEOUT", effect_outcome="not_started")

    monkeypatch.setattr(ScriptRunner, "run_script", timed_out_before_launch)
    run = WorkflowEngine(tmp_path).run_workflow(_workflow(
        retry_policy={"max_attempts": 2, "retryable_codes": ["TOOL_TIMEOUT"]}))
    step = run.steps[0]
    assert calls == ["collect", "collect"]
    assert step.attempt_count == 2 and step.status == "paused_for_resume"
    assert step.escalation_result["effect_outcome"] == "not_started"
    assert [entry["error_code"] for entry in step.escalation_result["retry_history"]] == ["TOOL_TIMEOUT"]
