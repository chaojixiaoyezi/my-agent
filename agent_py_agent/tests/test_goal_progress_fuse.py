from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.goal_progress_fuse import (
    FUSE_METADATA_KEY,
    NO_PROGRESS_REASON_CODE,
    WAKE_SNAPSHOT_KEY,
    _no_progress_notice,
    goal_progress_snapshot,
    next_idle_slice_count,
    reset_goal_progress_fuse,
    slice_has_progress,
    slice_progress_evidence,
)
from agent_py_agent.agent.conversation.host_notices import queue_host_notice
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig


# LLM: 用精确的临时 thread/Goal/task 构造真实持久状态，不接触真实会话或 owner 数据。
# 函数用途: 为无进展熔断合同测试创建隔离的 ConversationStore。
def _goal_store(tmp_path):
    agent = SimpleAgent(AgentConfig(memory_path="memory.jsonl"), tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {"canonical_user_id": "test-user", "channel": "internal", "channel_conversation_id": "fuse"}
    )
    goal = store.goals.create({"thread_id": thread.thread_id, "objective": "推进工作"})
    store.tasks.bind(
        {"thread_id": thread.thread_id, "task_id": goal.task_id, "goal": goal.objective, "status": "active"}
    )
    return store, thread, goal


@pytest.mark.parametrize(("unlimited", "status_changes", "idle_counts"), [
    (False, False, [0, 1, 2, 3]),
    (True, False, [0, 0, 0, 0, 0, 0]),
    (False, True, [0, 1, 0, 1, 2, 3]),
])
def test_archived_process_status_keeps_persisted_goal_fuse_progress_stable(
    tmp_path, monkeypatch, unlimited, status_changes, idle_counts,
):
    from agent_py_agent.agent.action_protocol import RunScope
    from agent_py_agent.agent.agent_core.tool_call_archive_record import (
        archive_tool_call_record,
        archive_tool_output_projection,
    )
    from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallRecordParams
    from agent_py_agent.agent.conversation.background_execution import (
        collect_background_execution_result,
    )
    from agent_py_agent.agent.conversation.runtime import _frozen_goal_slice_report_fields
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.tooling.executor import ToolExecutor, ToolExecutorRequest
    from agent_py_agent.agent.tooling.process_registry import BackgroundProcess, process_registry
    from agent_py_agent.agent.tooling.process_sessions import ProcessSessionTool
    from agent_py_agent.tests._tool_runtime_harness import (
        canonical_test_call,
        runtime_snapshot_for_tools,
    )

    store, thread, goal = _goal_store(tmp_path)
    tool = ProcessSessionTool(owner_scope_root=tmp_path, workspace_root=tmp_path)
    snapshot = runtime_snapshot_for_tools({"process_session": tool})
    config = AgentConfig()
    idle_limit = 0 if unlimited else config.goal_continuation_idle_limit
    agent = SimpleNamespace(root=tmp_path, config=config, tools=SimpleNamespace(runtime_snapshot=lambda: snapshot))
    log = tmp_path / "process.log"
    log.write_text("log line\n" * 1000, encoding="utf-8")
    process = BackgroundProcess("bg-goal", "fixture command", 0, 0, output_file=str(log))
    sample = process.to_summary(include_output=True)
    monkeypatch.setattr(process_registry, "status", lambda session_id, scope, root: dict(sample))
    args = {"action": "status", "session_id": process.session_id}
    signal = SimpleNamespace(metadata={WAKE_SNAPSHOT_KEY: goal_progress_snapshot(goal, "active")})
    samples = []
    for tick in range(6):
        sample["uptime_seconds"] = tick
        if status_changes and tick == 2:
            sample.update(status="exited", exit_code=0)
        call = canonical_test_call(snapshot, "process_session", args, call_id=f"call-{tick}", attempt_id=f"attempt-{tick}")
        scope = RunScope(request_id=f"request-{tick}", attempt_id=call.attempt_id, run_id=call.run_id,
                         owner_id="test-owner", session_id=thread.thread_id, root_task_id=goal.task_id,
                         task_id=goal.task_id)
        params = SimpleNamespace(run_id=call.run_id, request_id=scope.request_id, task_id=goal.task_id,
                                 task_attributes={}, tool_runtime_snapshot=snapshot, run_scope=scope)
        execution = ToolExecutor().execute(ToolExecutorRequest(
            call, snapshot, tmp_path, owner_scope_root=str(tmp_path), operation_store_required=False,
            trusted_run_context={"run_scope": scope.to_dict()},
            output_archiver=lambda call, outcome: archive_tool_output_projection(agent, params, call, outcome),
        ))
        result = execution.result
        assert result.ok and result.handler_executed, result.output
        assert result.output_trust == "external_data"
        row = archive_tool_call_record(agent, ToolCallRecordParams(params, 1, 0, execution.call, result))
        assert row["output_externalized"] and Path(row["output_path"]).is_file()
        collected = collect_background_execution_result(agent, SimpleNamespace(archive_tool_calls=[row]), {},
                                                        observe_goal_tools=True)
        # 冻结报告经过序列化，并用新 Store 读取上一片的实际落盘状态。
        frozen = json.loads(json.dumps({
            "tool_call_count": collected.tool_call_count, "tool_success_count": collected.tool_success_count,
            "material_progress_count": collected.material_progress_count, "goal_tool_progress": collected.goal_tool_progress,
        }))
        report = SimpleNamespace(**_frozen_goal_slice_report_fields(frozen))
        store = ConversationStore(store.storage.root)
        current = store.goals.load(thread.thread_id, goal_id=goal.goal_id)
        evidence = slice_progress_evidence(signal, report, current, "active")
        updated, tripped = store.goals.record_continuation_fuse({
            "thread_id": thread.thread_id, "goal_id": goal.goal_id, "task_id": goal.task_id,
            "wake_signal_id": f"process-wake-{tick}", "idle_limit": idle_limit,
            "progressed": evidence["progressed"],
            "disposition": {"action": "continue", "basis": "test", "goal_revision": current.revision,
                            "progress_evidence": evidence},
        })
        progress = result.metadata["handler_details"]["progress_observation"]
        archived_progress = row.get("tool_result_envelope", {}).get("progress_observation")
        samples.append((progress, archived_progress, row["output_hash"], evidence["basis"],
                        updated.metadata[FUSE_METADATA_KEY]["idle_slices"]))
        if tripped:
            break

    assert [item[4] for item in samples] == idle_counts
    assert [index for index, item in enumerate(samples) if item[3] == "novel_read"] == ([0, 2] if status_changes else [0])
    assert all(item[3] in {"novel_read", "idle"} for item in samples)
    assert len({item[2] for item in samples}) == len(samples)
    assert all(progress == archived for progress, archived, *_ in samples)
    assert len({item[0]["sha256"] for item in samples}) == 1 + status_changes
    assert samples[-1][0]["pending"] is not status_changes
    assert updated.status == ("active" if unlimited else "paused")
    assert updated.metadata[FUSE_METADATA_KEY]["reason_code"] == ("" if unlimited else NO_PROGRESS_REASON_CODE)


@pytest.mark.parametrize("source", ["host", "unknown_handler", "invalid_digest", "bad_pending", "cached", "mutation"])
def test_tool_archive_projects_only_bounded_host_progress(tmp_path, source):
    from agent_py_agent.agent.action_protocol import RunScope
    from agent_py_agent.agent.agent_core.tool_call_archive_record import archive_tool_call_record
    from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallRecordParams
    from agent_py_agent.agent.tooling.process_sessions import ProcessSessionTool
    from agent_py_agent.agent.tooling.runtime_contracts import ToolResult, ToolSuccessFacts
    from agent_py_agent.tests._tool_runtime_harness import (
        canonical_test_call,
        runtime_snapshot_for_model_specs,
        runtime_snapshot_for_tools,
    )

    tool = ProcessSessionTool(owner_scope_root=tmp_path, workspace_root=tmp_path)
    snapshot = (runtime_snapshot_for_model_specs((tool.model_spec,), policies={"process_session": tool.runtime_policy})
                if source == "unknown_handler" else runtime_snapshot_for_tools({"process_session": tool}))
    call = canonical_test_call(snapshot, "process_session", {
        "action": "stop" if source == "mutation" else "status", "session_id": "bg-goal",
    })
    observation = {"sha256": "a" * 64, "pending": True, "raw": "must not be archived as progress"}
    if source == "invalid_digest":
        observation["sha256"] = "a" * 65
    if source == "bad_pending":
        observation["pending"] = 1
    metadata = {"handler_details": {"progress_observation": observation,
                                    "output": {"progress_observation": observation}}}
    if source == "cached":
        metadata = {"archive_output_record": {"tool_result_envelope": {"progress_observation": observation}}}
    result = ToolResult.succeeded(call, "status", facts=ToolSuccessFacts(handler_executed=True, metadata=metadata))
    params = SimpleNamespace(request_id="request", task_id="task", run_scope=RunScope(run_id=call.run_id),
                             task_attributes={}, tool_runtime_snapshot=snapshot)
    row = archive_tool_call_record(SimpleNamespace(root=tmp_path, config=AgentConfig()),
                                  ToolCallRecordParams(params, 1, 0, call, result))
    envelope = row.get("tool_result_envelope", {})
    assert envelope.get("progress_observation") == ({"sha256": "a" * 64, "pending": True} if source == "host" else None)
    assert "progress_observation" not in envelope.get("output", {})


def test_goal_tool_progress_ignores_injected_and_unclassified_observations():
    from agent_py_agent.agent.conversation.background_execution import (
        collect_background_execution_result,
    )
    from agent_py_agent.agent.tooling.process_sessions import ProcessSessionTool
    from agent_py_agent.tests._tool_runtime_harness import runtime_snapshot_for_tools

    snapshot = runtime_snapshot_for_tools({"process_session": ProcessSessionTool()})
    agent = SimpleNamespace(tools=SimpleNamespace(runtime_snapshot=lambda: snapshot))
    progress = {"progress_observation": {"sha256": "b" * 64, "pending": True}}
    base = {"tool": "process_session", "ok": True, "handler_executed": True, "output_hash": "a" * 64,
            "parameters": {"action": "status", "session_id": "bg-goal"}}
    bad_shape = {"progress_observation": {"sha256": "b" * 64, "pending": "true"}}

    def observations(row):
        report = collect_background_execution_result(agent, SimpleNamespace(archive_tool_calls=[row]), {},
                                                     observe_goal_tools=True)
        return report.goal_tool_progress["read_observations"]

    assert observations({**base, "result_envelope": progress}) == observations(base)
    assert observations({**base, "tool_result_envelope": bad_shape}) == observations(base)
    unknown = {**base, "tool": "unknown"}
    assert observations({**unknown, "tool_result_envelope": progress}) == observations(unknown)
    assert observations({**base, "tool_result_envelope": progress}) != observations(base)


def test_archived_write_counts_goal_progress_once_even_if_operation_is_replayed(tmp_path):
    from agent_py_agent.agent.action_protocol import RunScope
    from agent_py_agent.agent.agent_core.tool_call_archive_record import archive_tool_call_record
    from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallRecordParams
    from agent_py_agent.agent.conversation.background_execution import (
        collect_background_execution_result,
    )
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool
    from agent_py_agent.agent.tooling.executor import ToolExecutor, ToolExecutorRequest
    from agent_py_agent.tests._tool_runtime_harness import (
        canonical_test_call,
        runtime_snapshot_for_tools,
    )

    snapshot = runtime_snapshot_for_tools({"write_file": WriteFileTool(tmp_path)})
    agent = SimpleNamespace(root=tmp_path, config=AgentConfig(), tools=SimpleNamespace(runtime_snapshot=lambda: snapshot))
    path = tmp_path / "goal.txt"
    call = canonical_test_call(snapshot, "write_file", {"path": str(path), "mode": "append", "content": "once\n"})
    params = SimpleNamespace(request_id="request", task_id="task", run_scope=RunScope(run_id=call.run_id),
                             task_attributes={}, tool_runtime_snapshot=snapshot)
    store = LocalStore(tmp_path / "tool-operations.db", enable_fts=False)
    request = ToolExecutorRequest(call, snapshot, tmp_path, operation_store=store)
    executor = ToolExecutor()
    for replayed in (False, True):
        execution = executor.execute(request)
        result = execution.result
        assert result.ok and result.operation is not None, result.output
        assert result.handler_executed is not replayed and result.operation.replayed is replayed
        row = archive_tool_call_record(agent, ToolCallRecordParams(params, 1, 0, execution.call, result))
        report = collect_background_execution_result(agent, SimpleNamespace(archive_tool_calls=[row]), {},
                                                     observe_goal_tools=True)
        assert report.goal_tool_progress["executed_mutation"] is not replayed
    assert path.read_text(encoding="utf-8") == "once\n"


# LLM: 阈值按实际连续空片数比较，达到上限时只停止本 Goal 自动续跑。
# 函数用途: 验证连续三个无工具且无结构变化的片在第 3 片触发熔断。
def test_empty_slices_trip_at_configured_limit():
    count = 0
    decisions = []
    for _ in range(3):
        count, tripped = next_idle_slice_count(count, progressed=False, limit=3)
        decisions.append(tripped)
    assert decisions == [False, False, True]
    assert count == 3


# LLM: 成功工具调用和 Goal/任务快照差异都是结构化进展；不读取 response 或消息 content。
# 函数用途: 验证实际进展清零，并能识别无工具调用时的 Goal revision 变化。
def test_tool_or_goal_revision_progress_resets_idle_counter():
    goal = SimpleNamespace(goal_id="goal-1", revision=2, status="active", task_id="task-1")
    signal = SimpleNamespace(
        metadata={WAKE_SNAPSHOT_KEY: {**goal_progress_snapshot(goal, "active"), "goal_revision": 1}}
    )
    empty_report = SimpleNamespace(tool_call_count=0, tool_success_count=0, material_progress_count=0)
    assert slice_has_progress(signal, empty_report, goal, "active") is True
    assert next_idle_slice_count(2, progressed=True, limit=3) == (0, False)

    tool_report = SimpleNamespace(tool_call_count=1, tool_success_count=1, material_progress_count=0)
    signal.metadata[WAKE_SNAPSHOT_KEY] = goal_progress_snapshot(goal, "active")
    assert slice_has_progress(signal, tool_report, goal, "active") is True
    assert slice_has_progress(signal, empty_report, goal, "completed") is True
    # G6（2026-11-18）：调用全部失败的片不是进展，否则同一失败能无限续跑且永不熔断。
    failed_report = SimpleNamespace(tool_call_count=3, tool_success_count=0, material_progress_count=0)
    assert slice_has_progress(signal, failed_report, goal, "active") is False


# LLM: 0 是明确不限，不积攒隐藏次数，之后切回有限值也不会继承陈旧空片数。
# 函数用途: 验证配置关闭熔断时不会达到任何暂停阈值。
def test_zero_limit_is_unlimited():
    count = 0
    for _ in range(20):
        count, tripped = next_idle_slice_count(count, progressed=False, limit=0)
        assert not tripped
    assert count == 0


# LLM: 用户输入可清空计数但不擅自恢复暂停状态；explicit resume 才清原因码。
# 函数用途: 验证已有 GoalStore 能持久重置 fuse 并保留其它目标状态。
def test_reset_clears_fuse_count_and_reason(tmp_path):
    store, thread, goal = _goal_store(tmp_path)
    for index in range(2):
        store.goals.record_continuation_fuse(
            {
                "thread_id": thread.thread_id,
                "goal_id": goal.goal_id,
                "task_id": goal.task_id,
                "wake_signal_id": f"wake-{index}",
                "progressed": False,
                "idle_limit": 3,
            }
        )
    current = store.goals.load(thread.thread_id, goal_id=goal.goal_id)
    assert current.metadata[FUSE_METADATA_KEY]["idle_slices"] == 2

    assert reset_goal_progress_fuse(store, thread.thread_id, clear_reason=True)

    current = store.goals.load(thread.thread_id, goal_id=goal.goal_id)
    assert current.status == "active"
    assert current.metadata[FUSE_METADATA_KEY]["idle_slices"] == 0
    assert current.metadata[FUSE_METADATA_KEY]["reason_code"] == ""


# LLM: 用 GoalStore 每次独立原子记账，验证进展后下一片重新从 1 起算，而非只测纯计数器。
# 函数用途: 覆盖连续空片中夹入结构化进展时持久计数归零。
def test_structured_progress_resets_persisted_idle_streak(tmp_path):
    store, thread, goal = _goal_store(tmp_path)
    for index, progressed, expected in (
        (0, False, 1),
        (1, True, 0),
        (2, False, 1),
    ):
        store.goals.record_continuation_fuse(
            {
                "thread_id": thread.thread_id,
                "goal_id": goal.goal_id,
                "task_id": goal.task_id,
                "wake_signal_id": f"progress-wake-{index}",
                "progressed": progressed,
                "idle_limit": 3,
            }
        )
        current = store.goals.load(thread.thread_id, goal_id=goal.goal_id)
        assert current.metadata[FUSE_METADATA_KEY]["idle_slices"] == expected


# LLM: 用户消息只通过真实 ChannelMessageRuntime ingress 重置计数；测试不启后台模型，也不读取消息正文。
# 函数用途: 验证新用户消息到达后，当前 active Goal 从新的空片计数周期开始。
def test_channel_user_message_resets_goal_idle_count(tmp_path):
    from agent_py_agent.agent.conversation.runtime import (
        ChannelMessageRuntime,
        _agent_owner_home,
        _agent_owner_id,
    )

    agent = SimpleAgent(AgentConfig(memory_path="memory.jsonl"), tmp_path)
    store = agent.conversation_store
    channel_values = {
        "canonical_user_id": "test-user",
        "channel": "internal",
        "channel_conversation_id": "channel-reset",
        "channel_user_id": "test-user",
        "owner_id": _agent_owner_id(agent),
        "owner_home": _agent_owner_home(agent),
    }
    thread = store.threads.get_or_create(channel_values)
    goal = store.goals.create({"thread_id": thread.thread_id, "objective": "新消息后重计"})
    store.tasks.bind(
        {"thread_id": thread.thread_id, "task_id": goal.task_id, "goal": goal.objective, "status": "active"}
    )
    for index in range(2):
        store.goals.record_continuation_fuse(
            {
                "thread_id": thread.thread_id,
                "goal_id": goal.goal_id,
                "task_id": goal.task_id,
                "wake_signal_id": f"prior-idle-{index}",
                "progressed": False,
                "idle_limit": 3,
            }
        )

    receive = ChannelMessageRuntime(
        runtime=SimpleNamespace(agent=agent, run_once=lambda _request: None), store=store
    )
    receive.receive({**channel_values, "content": "新的用户输入", "run_background": False})

    current = store.goals.load(thread.thread_id, goal_id=goal.goal_id)
    assert current.status == "active"
    assert current.metadata[FUSE_METADATA_KEY]["idle_slices"] == 0


# LLM: 宿主提示复用 source+code 去重；多次收到同一熔断结果仍只保留一条待送达通知。
# 函数用途: 验证 notice 幂等和固定 reason code 可供 TUI/IM 展示。
def test_no_progress_notice_is_deduplicated_by_existing_host_notice_queue(tmp_path):
    store, thread, goal = _goal_store(tmp_path)
    paused_goal, tripped = store.goals.record_continuation_fuse(
        {
            "thread_id": thread.thread_id,
            "goal_id": goal.goal_id,
            "task_id": goal.task_id,
            "wake_signal_id": "idle-wake-notice",
            "progressed": False,
            "idle_limit": 1,
        }
    )
    assert tripped and paused_goal.metadata[FUSE_METADATA_KEY]["reason_code"] == NO_PROGRESS_REASON_CODE

    assert queue_host_notice(store, paused_goal.thread_id, _no_progress_notice(paused_goal), replace_same_code=True)
    assert queue_host_notice(store, paused_goal.thread_id, _no_progress_notice(paused_goal), replace_same_code=True)

    current_thread = store.threads.load(thread.thread_id)
    assert len(current_thread.pending_host_notices) == 1
    assert current_thread.pending_host_notices[0]["code"] == NO_PROGRESS_REASON_CODE
    assert current_thread.pending_host_notices[0]["details"]["reason_code"] == NO_PROGRESS_REASON_CODE


# 1 号审查建议：子代理还在跑时，父级这一片不续跑，也不能计成空片（否则父级等子代理期间会被误暂停）。
def test_slices_while_subagents_are_active_neither_count_nor_continue() -> None:
    from dataclasses import replace

    from agent_py_agent.agent.conversation.background_goal import (
        GoalContinuationDependencies,
        continue_goal_after_report,
    )
    from agent_py_agent.agent.conversation.models import BackgroundMainAgentReport, WakeSignal

    goal = SimpleNamespace(goal_id="goal-1", task_id="task-1", thread_id="thread-1", status="active")
    recorded, raised = [], []
    dependencies = GoalContinuationDependencies(
        goals=SimpleNamespace(load=lambda _thread, goal_id="": goal,
                              record_continuation_fuse=lambda request: recorded.append(request) or (goal, False)),
        tasks=SimpleNamespace(update_status=lambda _request: None),
        goal_clock=SimpleNamespace(),
        task_status=lambda _thread, _task: "active",
        subagent_phase=lambda _task: ("subagents_active", ""),
        raise_wake=lambda *args, **kwargs: raised.append(args),
        task_registry=lambda: None,
    )
    signal = WakeSignal(wake_signal_id="wake-1", thread_id="thread-1", root_task_id="task-1",
                        metadata={"goal_id": "goal-1"})
    report = BackgroundMainAgentReport(thread_id="thread-1", task_id="task-1", reason="thread_goal_continue",
                                       response="", route_channel="", route_target="", created_at=1.0,
                                       goal_continuation_allowed=True)
    continue_goal_after_report(dependencies, signal, report=report, now=2.0)
    assert [request["count_progress"] for request in recorded] == [False] and raised == []
    assert recorded[0]["disposition"]["basis"] == "subagents_active"
    # 子代理结束后，新唤醒执行的空片照常计数并续跑。
    idle = replace(dependencies, subagent_phase=lambda _task: ("idle", ""))
    continue_goal_after_report(idle, replace(signal, wake_signal_id="wake-2"), report=report, now=3.0)
    assert [request["count_progress"] for request in recorded] == [False, True] and len(raised) == 1
