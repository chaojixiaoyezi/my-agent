from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runner.stage_trace import (
    RunnerModelStageTraceRequest,
    trace_runner_model_request_started,
)
from agent_py_agent.agent.backends import BaseBackend, ModelResponse
from agent_py_agent.agent.backends.errors import ProviderTimeoutError, ProviderTransientError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.manager_runner_result_payload import RecordRunnerResultParams
from agent_py_agent.agent.subagents.model_runtime import SubAgentParsedOutput
from agent_py_agent.agent.subagents.services.hierarchy.recovery import HierarchyRecoveryRequest
from agent_py_agent.agent.subagents.services.hierarchy.scheduler import (
    HierarchyChildSpec,
    HierarchyScheduleRequest,
)


def _trace_records(workspace):
    trace_file = workspace / "debug_traces" / "subagent_trace.jsonl"
    return [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]


class _TraceToolBackend(BaseBackend):
    name = "trace_tool_backend"

    def probe_tool_capability(self):
        from agent_py_agent.agent.backends.base import ProviderToolCapability, _utc_now_iso

        return ProviderToolCapability(
            provider=self.name, endpoint="local://trace-tool", model="",
            stream=False, native_supported=True,
            evidence="test_backend_declares_native_tools",
            observed_at=_utc_now_iso(),
        )

    def __init__(self):
        self.calls = 0

    def generate(self, prompt: str, on_chunk=None, **kwargs) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                text="",
                backend=self.name,
                tool_use_blocks=[{
                    "id": "call-trace-list-1",
                    "name": "list_files",
                    "input": {"path": "."},
                }],
            )
        return ModelResponse(
            text=(
                "[SUBAGENT_RESULT]\n"
                "{\n"
                '  "status": "DONE",\n'
                '  "summary": "trace runner finished.",\n'
                '  "used_tools": ["list_files"],\n'
                '  "used_skills": [],\n'
                '  "evidence": [{"kind": "tool", "summary": "listed workspace", "ok": true}],\n'
                '  "capability_requests": [],\n'
                '  "artifacts": [],\n'
                '  "tests": [],\n'
                '  "patches": [],\n'
                '  "lessons": [],\n'
                '  "next_actions": [],\n'
                '  "blocked_reason": "",\n'
                '  "failure_type": ""\n'
                "}\n"
                "[/SUBAGENT_RESULT]"
            ),
            backend=self.name,
        )


class _FailingTraceBackend(BaseBackend):
    def probe_tool_capability(self):
        from agent_py_agent.agent.backends.base import ProviderToolCapability, _utc_now_iso

        return ProviderToolCapability(
            provider=self.name, endpoint=f"local://{self.name}", model="",
            stream=False, native_supported=True,
            evidence="test_backend_declares_native_tools",
            observed_at=_utc_now_iso(),
        )

    name = "failing_trace_backend"

    def generate(self, prompt: str, on_chunk=None, **kwargs) -> ModelResponse:
        raise RuntimeError("trace backend failed")


class _ProviderTimeoutBackend(BaseBackend):
    def probe_tool_capability(self):
        from agent_py_agent.agent.backends.base import ProviderToolCapability, _utc_now_iso

        return ProviderToolCapability(
            provider=self.name, endpoint=f"local://{self.name}", model="",
            stream=False, native_supported=True,
            evidence="test_backend_declares_native_tools",
            observed_at=_utc_now_iso(),
        )

    name = "provider_timeout_backend"

    def generate(self, prompt: str, on_chunk=None, **kwargs) -> ModelResponse:
        raise ProviderTimeoutError("模型接口请求超时: request_timeout=17s")


class _ProviderTransientBackend(BaseBackend):
    def probe_tool_capability(self):
        from agent_py_agent.agent.backends.base import ProviderToolCapability, _utc_now_iso

        return ProviderToolCapability(
            provider=self.name, endpoint=f"local://{self.name}", model="",
            stream=False, native_supported=True,
            evidence="test_backend_declares_native_tools",
            observed_at=_utc_now_iso(),
        )

    name = "provider_transient_backend"

    def generate(self, prompt: str, on_chunk=None, **kwargs) -> ModelResponse:
        raise ProviderTransientError("网络请求失败: 模型接口临时断开")


def test_subagent_debug_trace_is_off_by_default(tmp_path):
    """默认等级 0 不写调试追踪文件，避免普通使用增加噪音。"""
    manager = SubAgentManager(tmp_path)

    manager.create_run(goal="write proof", thought="observe", plan=["create"])

    assert not (tmp_path / "debug_traces" / "subagent_trace.jsonl").exists()


def test_subagent_debug_trace_records_task_creation_when_enabled(tmp_path):
    """开启等级后，创建子代理会写 refs-only 调试事件到内部 runtime。"""
    manager = SubAgentManager(tmp_path, debug_trace_level=1)

    task = manager.create_run(
        goal="write proof file", thought="observe", plan=["create"], role="worker", depth=2
    )

    records = _trace_records(tmp_path)
    assert len(records) == 1
    assert records[0]["created_at"] > 0
    assert {key: records[0][key] for key in records[0] if key != "created_at"} == {
        "event_type": "task_created",
        "level": 1,
        "run_id": task.id,
        "root_id": task.root_id,
        "parent_id": "",
        "depth": 2,
        "role": "worker",
        "status": "PLANNING",
        "verification_status": "UNVERIFIED",
        "goal_preview": "write proof file",
    }


def test_runner_stage_trace_reports_current_run_load_error(
    bind_test_subagent_run,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """runner 追踪读不到当前 run 时要有 warning，不能静默丢掉心跳线索。"""

    class BrokenSubagents:
        def load(self, run_id: str):
            raise OSError("canonical state unavailable")

    agent = SimpleNamespace(subagents=BrokenSubagents())
    bind_test_subagent_run(agent, 'run-1')
    request = RunnerModelStageTraceRequest(
        agent=agent, params=SimpleNamespace(), tool_rounds=1, prompt="hello"
    )

    with caplog.at_level(logging.WARNING):
        trace_runner_model_request_started(request)

    assert "runner stage trace failed" in caplog.text
    assert "runner_stage_trace.subagents.load" in caplog.text
    assert "canonical state unavailable" in caplog.text


def test_subagent_debug_trace_records_runner_result_when_enabled(tmp_path):
    """开启等级后，runner 结果会写入 refs-only 调试事件，便于真实 E2E 排障。"""
    manager = SubAgentManager(tmp_path, debug_trace_level=2)
    task = manager.create_run(goal="write proof file", thought="observe", plan=["create"])
    proof = Path(task.agent_run_workspace_dir) / "proof.txt"
    proof.parent.mkdir(parents=True, exist_ok=True)
    proof.write_text("ok", encoding="utf-8")

    manager.runner_result.record_runner_result(
        RecordRunnerResultParams(
            run_id=task.id,
            dry_run=False,
            ok=True,
            message="done",
            status="DONE",
            verification_status="VERIFIED",
            backend="echo",
            tool_rounds=1,
            # 机器验收(问题3):DONE 必须带真实可机验且通过的 tests 才能保持
            # VERIFIED——模型自述的 VERIFIED 不再自动成立。
            structured_output=SubAgentParsedOutput(
                found=True,
                ok=True,
                status="DONE",
                summary="done",
                tests=[{"name": "file ok", "validation_method": "file_check", "file_path": "proof.txt"}],
            ),
        )
    )

    records = _trace_records(tmp_path)
    assert [record["event_type"] for record in records] == [
        "task_created",
        "runner_result_recorded",
    ]
    runner_record = records[-1]
    assert runner_record["level"] == 2
    assert runner_record["run_id"] == task.id
    assert runner_record["status"] == "DONE"
    assert runner_record["verification_status"] == "VERIFIED"
    assert runner_record["ok"] is True
    assert runner_record["dry_run"] is False
    assert runner_record["backend"] == "echo"
    assert runner_record["tool_rounds"] == 1
    assert runner_record["runner_result_ref"].endswith("RUNNER_RESULT.md")


def test_subagent_debug_trace_records_hierarchy_schedule_when_enabled(tmp_path):
    """等级 2 记录层级调度结果，方便观察父节点实际创建了哪些下一层。"""
    manager = SubAgentManager(tmp_path, debug_trace_level=2)
    root = manager.create_run(goal="root", thought="split", plan=["plan"])

    result = manager.hierarchy.schedule_child_runs(
        params=HierarchyScheduleRequest(
            parent_run_id=root.id,
            child_specs=[
                HierarchyChildSpec(
                    goal="write proof.txt",
                    agent_name="leaf",
                    role="worker",
                    allowed_tools=["write"],
                )
            ],
            apply=True,
            requested_by="root",
        )
    )

    records = _trace_records(tmp_path)
    schedule_record = records[-1]
    assert schedule_record["event_type"] == "hierarchy_schedule_result"
    assert schedule_record["run_id"] == root.id
    assert schedule_record["dry_run"] is False
    assert schedule_record["blocked"] is False
    assert schedule_record["reason"] == "created"
    assert schedule_record["planned_count"] == 1
    assert schedule_record["created_count"] == 1
    assert schedule_record["created_run_ids"] == result.created_run_ids
    assert schedule_record["requested_by"] == "root"


@pytest.mark.skip(reason="旧 final closeout debug trace 已删除")
def test_subagent_debug_trace_records_final_closeout_decision_and_next_action(tmp_path):
    """等级 2 记录最终收口判断和下一动作，便于排查卡在人审还是测试。"""
    manager = SubAgentManager(tmp_path, debug_trace_level=2)
    task = manager.create_run(goal="acceptance", thought="check", plan=["plan"])

    manager.plan_final_closeout(task.id)
    manager.plan_final_closeout_next_action(task.id)

    records = _trace_records(tmp_path)
    assert [record["event_type"] for record in records] == [
        "task_created",
        "final_closeout_decision",
        "final_closeout_next_action",
    ]
    decision_record = records[-2]
    action_record = records[-1]
    assert decision_record["decision"] == "inspect_only"
    assert decision_record["risk_level"] == "low"
    assert decision_record["requires_human_confirmation"] is False
    assert action_record["action"] == "apply_result"
    assert action_record["mutates_task_state"] is True


def test_subagent_debug_trace_records_due_action_and_recovery_reports_at_level_three(tmp_path):
    """等级 3 记录 due/action/recovery 摘要，便于定位父超时子树恢复卡点。"""
    manager = SubAgentManager(tmp_path, debug_trace_level=3)
    root = manager.create_run(goal="root", thought="split", plan=["dispatch"])
    child_id = manager.hierarchy.schedule_child_runs(
        params=HierarchyScheduleRequest(
            parent_run_id=root.id,
            child_specs=[
                HierarchyChildSpec(goal="child waits", agent_name="child", role="coordinator")
            ],
            apply=True,
        )
    ).created_run_ids[0]
    root_task = manager.load(root.id)
    root_task.status = "TIMEOUT"
    manager.save(root_task)

    manager.board.due_check()
    manager.board.plan_actions()
    manager.hierarchy.build_hierarchy_recovery_packet(
        params=HierarchyRecoveryRequest(root_run_id=root.id, include_healthy=False)
    )

    records = _trace_records(tmp_path)
    by_type = {record["event_type"]: record for record in records}
    assert by_type["due_check_report"]["issue_count"] >= 1
    assert by_type["due_check_report"]["summary"]["parent_timeout_with_unfinished_children"] == 1
    assert by_type["action_plan_report"]["action_count"] >= 1
    assert by_type["action_plan_report"]["summary"]["recover_child_after_parent_timeout"] == 1
    recovery = by_type["hierarchy_recovery_packet"]
    assert recovery["root_run_id"] == root.id
    assert recovery["candidate_count"] >= 2
    assert child_id in recovery["candidate_run_ids"]


def test_subagent_debug_trace_records_dispatch_reports_at_level_three(tmp_path):
    """等级 3 记录 dispatch/watch 摘要，但不复制报告正文。"""
    manager = SubAgentManager(tmp_path, debug_trace_level=3)
    task = manager.create_run(goal="dispatch target", thought="observe", plan=["dispatch"])
    record = manager.dispatch.make_dispatch_record(
        step="runner",
        action="run_subagent",
        run_id=task.id,
        dry_run=True,
        ok=True,
        message="planned",
    )
    manager.dispatch.write_dispatch_report(
        manager.dispatch.build_dispatch_report([record], dry_run=True)
    )
    watch = manager.dispatch.make_dispatch_watch_record(
        cycle=1,
        dry_run=True,
        ok=True,
        message="watch",
        dispatch_record_count=1,
        dispatch_summary={"run_subagent": 1},
    )
    manager.dispatch.write_dispatch_watch_report(
        manager.dispatch.build_dispatch_watch_report([watch], dry_run=True)
    )

    records = _trace_records(tmp_path)
    by_type = {record["event_type"]: record for record in records}
    assert by_type["dispatch_report"]["record_count"] == 1
    assert by_type["dispatch_report"]["summary"]["run_subagent"] == 1
    assert by_type["dispatch_watch_report"]["record_count"] == 1
    assert by_type["dispatch_watch_report"]["summary"]["dispatch_records"] == 1


def test_subagent_debug_trace_records_runner_model_and_tool_stages(tmp_path):
    """等级 3 记录模型请求/响应和工具调用阶段，便于定位长 runner 卡点。"""
    cfg = AgentConfig(
        enable_tools=True,
        model_backend="echo",
        subagent_workspace="subs",
        subagent_debug_trace_level=3,
        max_tool_rounds=3,
    )
    agent = SimpleAgent(cfg, tmp_path)
    agent.backend = _TraceToolBackend()
    task = agent.subagents.create_run(
        goal="observe runner stages",
        thought="需要一次工具调用再收口。",
        plan=["list", "finalize"],
        allowed_tools=["list_files"],
    )

    result = agent.run_subagent(task.id, dry_run=False, probe=False)

    assert result.ok
    records = _trace_records(agent.subagents.workspace)
    event_types = [record["event_type"] for record in records]
    assert event_types.count("runner_model_request_started") == 2
    assert event_types.count("runner_model_response_received") == 2
    assert "runner_tool_call_started" in event_types
    assert "runner_tool_call_finished" in event_types
    tool_started = next(
        record for record in records if record["event_type"] == "runner_tool_call_started"
    )
    tool_finished = next(
        record for record in records if record["event_type"] == "runner_tool_call_finished"
    )
    assert tool_started["tool"] == "list_files"
    assert tool_started["payload_keys"] == ["path"]
    assert "payload" not in tool_started
    assert tool_finished["ok"] is True
    assert tool_finished["output_chars"] > 0


def test_runner_stage_trace_refreshes_active_ancestor_heartbeats(bind_test_subagent_run, tmp_path):
    """孙级 runner 活动时刷新仍在执行的祖先 heartbeat，避免 nested dispatch 误接管活父级。"""
    manager = SubAgentManager(tmp_path / "subs", debug_trace_level=0)
    old = 10.0
    root, parent, child = _running_trace_hierarchy(manager, old)

    _trace_child_tool_started(bind_test_subagent_run, manager, root.id, child.id)

    _assert_ancestor_heartbeats_refreshed(manager, [child.id, parent.id, root.id], old)


def test_runner_stage_trace_allows_main_task_parent_anchor(
    bind_test_subagent_run,
    tmp_path, caplog: pytest.LogCaptureFixture
):
    """一级子代理挂在主任务 id 下时，不把主任务 id 当缺失的子代理父节点刷 warning。"""

    manager = SubAgentManager(tmp_path / "subs", debug_trace_level=0)
    task = manager.create_run(
        goal="child",
        thought="child",
        plan=["child"],
        parent_id="gw-main-run",
        root_id="gw-main-run",
        depth=1,
    )
    task.status = "RUNNING"
    task.runner_active_attempt_id = "attempt-child"
    task.heartbeat_at = 10.0
    manager.save(task)

    with caplog.at_level(logging.WARNING):
        _trace_child_tool_started(bind_test_subagent_run, manager, "gw-main-run", task.id)

    assert "runner_stage_trace.heartbeat.parent_load" not in caplog.text
    assert manager.load(task.id).heartbeat_at > 10.0


def test_runner_stage_trace_persists_bounded_live_activity(bind_test_subagent_run, tmp_path) -> None:
    """离散模型/工具阶段写进 canonical state，且不落 prompt、response 或工具输出正文。"""
    from agent_py_agent.agent.agent_core.runner.stage_trace import (
        RunnerToolStageTraceRequest,
        trace_runner_tool_call_finished,
    )
    from agent_py_agent.agent.tooling.runtime_contracts import ToolResult
    from agent_py_agent.tests._tool_runtime_harness import canonical_history_call

    manager = SubAgentManager(tmp_path / "subs", debug_trace_level=0)
    task = manager.create_run(goal="child", thought="", plan=["work"])
    task.status = "RUNNING"
    task.runner_active_attempt_id = "attempt-child"
    manager.save(task)
    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, task.id)

    trace_runner_model_request_started(
        RunnerModelStageTraceRequest(
            agent=agent,
            params=SimpleNamespace(run_id=task.id),
            tool_rounds=1,
            prompt="secret prompt",
        )
    )
    thinking = manager.load(task.id)
    assert thinking.current_step == "模型响应中"
    assert thinking.current_tool == ""

    call = canonical_history_call("write_file", {"path": "secret-path"}, run_id=task.id)
    trace_runner_tool_call_finished(
        RunnerToolStageTraceRequest(
            agent=agent,
            params=SimpleNamespace(run_id=task.id),
            tool_rounds=1,
            idx=1,
            call=call,
            result=ToolResult(
                call_id=call.call_id,
                tool_name="write_file",
                status="failed",
                error_code="WRITE_FORBIDDEN",
            ),
        )
    )
    failed = manager.load(task.id)
    assert failed.current_step == "工具失败：write_file"
    assert failed.current_tool == "write_file"
    activity = failed.attributes["runtime_activity"]
    assert activity["kind"] == "runner_tool_call_finished"
    assert "secret" not in json.dumps(activity, ensure_ascii=False)
    assert len(failed.attributes["recent_runtime_activity"]) <= 6


def test_runner_stream_and_retry_activity_are_content_free(bind_test_subagent_run, tmp_path) -> None:
    from agent_py_agent.agent.agent_core.runner.stage_trace import (
        RunnerModelStreamActivityTraceRequest,
        RunnerProviderRetryTraceRequest,
        trace_runner_model_stream_active,
        trace_runner_provider_retry_scheduled,
    )

    manager = SubAgentManager(tmp_path / "subs", debug_trace_level=0)
    task = manager.create_run(goal="child", thought="", plan=["work"])
    task.status = "RUNNING"
    task.runner_active_attempt_id = "attempt-child"
    manager.save(task)
    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, task.id)
    params = SimpleNamespace(run_id=task.id)

    trace_runner_model_stream_active(
        RunnerModelStreamActivityTraceRequest(
            agent=agent,
            params=params,
            tool_rounds=7,
            stream_kind="thinking",
            observed_chars=321,
        )
    )
    streaming = manager.load(task.id)
    assert streaming.current_step == "模型持续思考中"
    assert streaming.attributes["runtime_activity"]["observed_chars"] == 321

    trace_runner_provider_retry_scheduled(
        RunnerProviderRetryTraceRequest(
            agent=agent,
            params=params,
            tool_rounds=7,
            attempt=2,
            total=5,
            delay_seconds=25,
            error_type="ProviderTransientError",
        )
    )
    retrying = manager.load(task.id)
    assert retrying.current_step == "模型连接重试 2/5，等待 25 秒"
    public = json.dumps(retrying.attributes["runtime_activity"], ensure_ascii=False)
    assert "secret" not in public
    assert "ProviderTransientError" in public


def test_runner_stream_projection_is_throttled_per_model_phase(bind_test_subagent_run, tmp_path, monkeypatch) -> None:
    from agent_py_agent.agent.agent_core import tool_model_generation
    from agent_py_agent.agent.agent_core.tool_model_generation import (
        ModelGenerateParams,
        _publish_runner_model_stream_activity,
    )

    manager = SubAgentManager(tmp_path / "subs", debug_trace_level=0)
    task = manager.create_run(goal="child", thought="", plan=["work"])
    task.status = "RUNNING"
    task.runner_active_attempt_id = "attempt-child"
    manager.save(task)
    agent = SimpleNamespace(
        subagents=manager,
        root=tmp_path,
    )
    bind_test_subagent_run(agent, task.id)
    params = SimpleNamespace(
        run_id=task.id,
        live_archive_state={"_current_model_turn_id": "turn-1"},
    )
    request = ModelGenerateParams(agent=agent, params=params, prompt="", tool_rounds=3)
    observed_times = iter((100.0, 101.0, 116.0))
    monkeypatch.setattr(tool_model_generation, "time", SimpleNamespace(monotonic=lambda: next(observed_times)))

    _publish_runner_model_stream_activity(request, "first-secret", stream_kind="output")
    first = manager.load(task.id)
    first_recent = list(first.attributes["recent_runtime_activity"])
    _publish_runner_model_stream_activity(request, "second-secret", stream_kind="output")
    second = manager.load(task.id)
    assert second.attributes["recent_runtime_activity"] == first_recent

    _publish_runner_model_stream_activity(request, "third-secret", stream_kind="output")
    third = manager.load(task.id)
    assert len(third.attributes["recent_runtime_activity"]) == len(first_recent) + 1
    assert third.attributes["runtime_activity"]["observed_chars"] == 37
    assert "secret" not in json.dumps(third.attributes["runtime_activity"])


def _running_trace_hierarchy(manager: SubAgentManager, old: float):
    root = manager.create_run(goal="root", thought="root", plan=["root"], role="coordinator")
    parent = manager.create_run(
        goal="parent",
        thought="parent",
        plan=["parent"],
        role="coordinator",
        parent_id=root.id,
        root_id=root.id,
        depth=1,
    )
    child = manager.create_run(
        goal="child",
        thought="child",
        plan=["child"],
        role="worker",
        parent_id=parent.id,
        root_id=root.id,
        depth=2,
    )
    for task in [root, parent, child]:
        task.status = "RUNNING"
        task.runner_active_attempt_id = f"attempt-{task.id}"
        task.heartbeat_at = old
        task.updated_at = old
        manager.save(task)
    return root, parent, child


def _trace_child_tool_started(bind_test_subagent_run, manager: SubAgentManager, root_id: str, child_id: str) -> None:
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runner.stage_trace import (
        RunnerToolStageTraceRequest,
        trace_runner_tool_call_started,
    )
    from agent_py_agent.tests._tool_runtime_harness import canonical_history_call

    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, child_id)
    trace_runner_tool_call_started(
        RunnerToolStageTraceRequest(
            agent=agent,
            params=SimpleNamespace(source="test", request_id="", run_id=child_id, task_id=root_id),
            tool_rounds=1,
            idx=1,
            call=canonical_history_call("write_file", {"path": "x"}, run_id=child_id),
        )
    )


def _assert_ancestor_heartbeats_refreshed(
    manager: SubAgentManager, run_ids: list[str], old: float
) -> None:
    for run_id in run_ids:
        assert manager.load(run_id).heartbeat_at > old


def test_subagent_debug_trace_level_four_records_stage_previews(tmp_path):
    """等级 4 写 prompt/response/tool 的短预览，方便实时 tail 定位模型传参。"""
    cfg = AgentConfig(
        enable_tools=True,
        model_backend="echo",
        subagent_workspace="subs",
        subagent_debug_trace_level=4,
        max_tool_rounds=3,
    )
    agent = SimpleAgent(cfg, tmp_path)
    agent.backend = _TraceToolBackend()
    task = agent.subagents.create_run(
        goal="observe detailed runner previews",
        thought="需要看短预览。",
        plan=["list", "finalize"],
        allowed_tools=["list_files"],
    )

    result = agent.run_subagent(task.id, dry_run=False, probe=False)

    assert result.ok
    records = _trace_records(agent.subagents.workspace)
    model_started = next(
        record for record in records if record["event_type"] == "runner_model_request_started"
    )
    model_received = next(
        record for record in records if record["event_type"] == "runner_model_response_received"
    )
    tool_started = next(
        record for record in records if record["event_type"] == "runner_tool_call_started"
    )
    tool_finished = next(
        record for record in records if record["event_type"] == "runner_tool_call_finished"
    )
    assert "observe detailed runner previews" in model_started["task_goal_preview"]
    assert model_started["prompt_preview"]
    # EXEC-31b: native 下响应 preview 里是结构化工具块名, 不再有 [TOOL_CALL] 文本。
    assert "list_files" in model_received["response_preview"]
    assert "list_files" in tool_started["tool_payload_preview"]
    assert tool_finished["tool_output_preview"]
    assert "prompt_detail_ref" not in model_started


def test_subagent_debug_trace_level_five_writes_detail_refs(tmp_path):
    """等级 5 把完整 prompt/response/tool payload/output 写到内部 detail 文件。"""
    cfg = AgentConfig(
        enable_tools=True,
        model_backend="echo",
        subagent_workspace="subs",
        subagent_debug_trace_level=5,
        max_tool_rounds=3,
    )
    agent = SimpleAgent(cfg, tmp_path)
    agent.backend = _TraceToolBackend()
    task = agent.subagents.create_run(
        goal="observe full detail refs",
        thought="需要完整调试文件。",
        plan=["list", "finalize"],
        allowed_tools=["list_files"],
    )

    result = agent.run_subagent(task.id, dry_run=False, probe=False)

    assert result.ok
    records = _trace_records(agent.subagents.workspace)
    model_started = next(
        record for record in records if record["event_type"] == "runner_model_request_started"
    )
    model_received = next(
        record for record in records if record["event_type"] == "runner_model_response_received"
    )
    tool_started = next(
        record for record in records if record["event_type"] == "runner_tool_call_started"
    )
    tool_finished = next(
        record for record in records if record["event_type"] == "runner_tool_call_finished"
    )
    assert "observe full detail refs" in _read_debug_detail(model_started["prompt_detail_ref"])
    assert _read_debug_detail(model_received["response_detail_ref"])
    response_details = [
        _read_debug_detail(record["response_detail_ref"])
        for record in records
        if record["event_type"] == "runner_model_response_received"
    ]
    assert any("SUBAGENT_RESULT" in detail for detail in response_details)
    assert "list_files" in _read_debug_detail(tool_started["tool_payload_detail_ref"])
    assert _read_debug_detail(tool_finished["tool_output_detail_ref"])


def test_subagent_debug_trace_records_runner_model_request_failure(tmp_path):
    """等级 3 记录模型请求异常，避免 trace 只停在 request_started。"""
    cfg = AgentConfig(
        enable_tools=True,
        model_backend="echo",
        subagent_workspace="subs",
        subagent_debug_trace_level=3,
    )
    agent = SimpleAgent(cfg, tmp_path)
    agent.backend = _FailingTraceBackend()
    task = agent.subagents.create_run(
        goal="observe failed model request",
        thought="模型请求会失败。",
        plan=["call model"],
        allowed_tools=[],
    )

    result = agent.run_subagent(task.id, dry_run=False, probe=False)

    assert not result.ok
    records = _trace_records(agent.subagents.workspace)
    event_types = [record["event_type"] for record in records]
    assert "runner_model_request_started" in event_types
    assert "runner_model_request_failed" in event_types
    failed = next(
        record for record in records if record["event_type"] == "runner_model_request_failed"
    )
    assert failed["error_type"] == "RuntimeError"
    assert "trace backend failed" in failed["error_preview"]


def test_subagent_run_failure_classifies_provider_timeout(tmp_path):
    cfg = AgentConfig(
        enable_tools=True,
        model_backend="echo",
        subagent_workspace="subs",
        subagent_debug_trace_level=3,
    )
    agent = SimpleAgent(cfg, tmp_path)
    agent.backend = _ProviderTimeoutBackend()
    task = agent.subagents.create_run(
        goal="observe provider timeout",
        thought="模型接口会超时。",
        plan=["call model"],
        allowed_tools=[],
    )

    result = agent.run_subagent(task.id, dry_run=False, probe=False)
    recorded = agent.subagents.load(task.id)

    assert not result.ok
    assert recorded.failure_type == "provider_timeout"
    assert "模型接口请求超时" in result.message
    assert result.message.startswith("PROVIDER_TIMEOUT：模型接口请求超时")
    assert "request_timeout=17s" not in result.message
    failed = next(
        record
        for record in _trace_records(agent.subagents.workspace)
        if record["event_type"] == "runner_model_request_failed"
    )
    assert failed["error_type"] == "ProviderTimeoutError"


def test_subagent_run_failure_classifies_provider_transient(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core import provider_transient_auto_resume

    monkeypatch.setattr(
        provider_transient_auto_resume, "provider_transient_retry_delays", lambda _policy=None: ()
    )
    cfg = AgentConfig(
        enable_tools=True,
        model_backend="echo",
        subagent_workspace="subs",
        subagent_debug_trace_level=3,
    )
    agent = SimpleAgent(cfg, tmp_path)
    agent.backend = _ProviderTransientBackend()
    task = agent.subagents.create_run(
        goal="observe provider transient failure",
        thought="模型接口会临时断连。",
        plan=["call model"],
        allowed_tools=[],
    )

    result = agent.run_subagent(task.id, dry_run=False, probe=False)
    recorded = agent.subagents.load(task.id)

    assert not result.ok
    assert recorded.failure_type == "transient_error"
    # 三要素主文案：结构化码 + 中文原因、副作用状态、下一步；不夹带供应商原始正文。
    assert result.message.startswith("TRANSIENT_ERROR：模型接口临时故障；本次模型调用未执行任何工具")
    assert "网络请求失败" not in result.message
    assert recorded.error_code == result.error_code == "TRANSIENT_ERROR"
    assert recorded.error_details["cause"]["error_type"] == "ProviderTransientError"
    assert recorded.error_details["effect_outcome"] == "not_started"
    assert recorded.failure_handoff.recommended_next_action == recorded.error_details["next_action"]
    failed = next(
        record
        for record in _trace_records(agent.subagents.workspace)
        if record["event_type"] == "runner_model_request_failed"
    )
    assert failed["error_type"] == "ProviderTransientError"
    activity = next(item for item in recorded.attributes["recent_runtime_activity"]
                    if item["kind"] == "runner_model_request_failed")
    assert activity["summary"] == "模型请求失败：模型接口临时故障"
    assert activity["error_type"] == "ProviderTransientError"


def _read_debug_detail(path_text: str) -> str:
    from pathlib import Path

    return Path(path_text).read_text(encoding="utf-8")


def test_actual_host_paths_stay_complete_while_ordinary_fake_refs_stay_bounded(tmp_path):
    from agent_py_agent.agent.common.json_io import write_private_text_file_atomic
    from agent_py_agent.agent.subagents.debug_trace import (
        SubAgentDebugDetailRequest,
        SubAgentDebugTraceRequest,
        SubAgentRunnerTraceRequest,
        trace_runner_result,
        write_subagent_debug_detail,
        write_subagent_debug_trace,
    )

    root = tmp_path / ("long  path-" + "a" * 100) / ("b" * 100)
    manager = SimpleNamespace(workspace=root, debug_trace_level=5)
    result_path = root / "output" / "RUNNER_RESULT.md"
    write_private_text_file_atomic(result_path, "actual host result")
    task = SimpleNamespace(id="actual-host-run", runner_result_file=str(result_path))
    detail = write_subagent_debug_detail(SubAgentDebugDetailRequest(
        manager, task, "actual-stage", "content", "actual private detail"
    ))
    assert len(str(result_path)) > 240 and len(detail) > 240
    trace_runner_result(SubAgentRunnerTraceRequest(
        manager, task, SimpleNamespace(ok=True), SimpleNamespace(dry_run=False)
    ))
    fake_ref = "ordinary-untrusted-ref-" + "x" * 400
    write_subagent_debug_trace(SubAgentDebugTraceRequest(manager, 5, "fixed-ref-encoding", task,
        {"actual_path": Path(detail), "fake_detail_ref": fake_ref,
         "items": list(range(40)), "fields": {str(i): i for i in range(40)}}))
    runner, encoded = _trace_records(root)
    assert runner["runner_result_ref"] == str(result_path)
    assert Path(runner["runner_result_ref"]).read_text() == "actual host result"
    assert encoded["actual_path"] == detail
    assert Path(encoded["actual_path"]).read_text() == "actual private detail"
    assert result_path.stat().st_mode & 0o777 == 0o600
    assert Path(detail).stat().st_mode & 0o777 == 0o600
    assert len(encoded["fake_detail_ref"]) == 240 and encoded["fake_detail_ref"].endswith("...")
    assert len(encoded["items"]) == len(encoded["fields"]) == 32


@pytest.mark.parametrize("empty", [None, ""])
def test_empty_host_runner_ref_keeps_original_empty_json_string(tmp_path, empty):
    from agent_py_agent.agent.subagents.debug_trace import (
        SubAgentRunnerTraceRequest,
        trace_runner_result,
    )

    manager = SimpleNamespace(workspace=tmp_path, debug_trace_level=2)
    task = SimpleNamespace(id="empty-host-ref", runner_result_file=empty)
    trace_runner_result(SubAgentRunnerTraceRequest(
        manager, task, SimpleNamespace(ok=True), SimpleNamespace(dry_run=False)
    ))
    assert _trace_records(tmp_path)[0]["runner_result_ref"] == ""
