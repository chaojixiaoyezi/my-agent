"""RF-W1 能力裁决统一合同钉子测试（T1.1–T1.8）。

20-TUI 实测（2026-11-22）：父级 grant 因申请自身目录越界被拒后，申请仍 OPEN、却照发
"subagent_capability_granted" 通知和唤醒；之后同一子代理的真实授权全部 requests_still_open；
owner 越界与无命中 GAP 路由既不唤醒也不给暂存指引，10/72 子代理永久 BLOCKED。
本文件钉住：通知只来自已提交事实；申请自身目录的结构性拒绝结清为 CLOSED 暂存重定向并唤醒；
显式 write_roots 越界与 MISSING_CAPABILITY 保持 OPEN 不通知；GAP 路由走同一终态合同；
任何重定向/缺口都不改子代理的目录、工具或授权；去重键带申请号摘要，重放幂等、不同裁决不合并。
全部只在 tmp_path 与隔离 MY_AGENT_HOME 内运行，不启动模型、Gateway 或子进程。
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability import CapabilityRouter
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.core import ResolveCapabilityRequestsTool, SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.capability_route_service import (
    capability_resolution_dedupe_key,
    notify_terminal_capability_outcome,
)
from agent_py_agent.agent.subagents.context_bundle_contracts import allowed_write_roots
from agent_py_agent.agent.subagents.services.lifecycle import (
    RecordCapabilityRedirectParams,
    RecordCapabilityRequestParams,
)


# 函数用途: 构造只写 tmp_path 的真实 SimpleAgent。
def _agent(root: Path) -> SimpleAgent:
    root.mkdir(parents=True, exist_ok=True)
    return SimpleAgent(AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"), root)


# 函数用途: 创建一个持有 write_file 的子代理。
def _child(agent: SimpleAgent):
    return agent.subagents.create_run(goal="写交付物", thought="目标目录需要父级裁决", plan=["申请", "写"],
                                      allowed_tools=["write_file"])


# 函数用途: 以申请自身 path_scope 记录一条 filesystem 能力申请。
def _request(agent: SimpleAgent, task, path: Path, *, needed: str = "unlock_output_directory"):
    return agent.subagents.lifecycle.record_capability_request(task.id, RecordCapabilityRequestParams(
        problem="目标目录不可写", needed_capability=needed, capability_type="filesystem", path_scope=[str(path)]))


# 函数用途: 把子代理绑定到一个本地会话线程，使裁决通知可落到父级会话。
def _bind_thread(agent: SimpleAgent, task):
    store = agent.conversation_store
    thread = store.threads.get_or_create({"canonical_user_id": "rf-w1", "channel": "local",
                                          "channel_conversation_id": f"rf-w1-{task.id}", "channel_user_id": "rf-w1"})
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task.id, "status": "active"})
    return thread


# 函数用途: 以 grant 决策执行一次 resolve_capability_requests，返回结果与解析后的 payload。
def _resolve(agent: SimpleAgent, task, **params):
    result = ResolveCapabilityRequestsTool(agent).execute(
        {"run_id": task.id, "decision": "grant", "reason": "父级裁决", **params})
    return result, json.loads(result.output)


# 函数用途: 读取线程内全部能力裁决类 observation。
def _capability_events(agent: SimpleAgent, thread) -> list:
    return [item for item in agent.conversation_store.observations.recent(thread.thread_id, limit=100)
            if str(item.event_type).startswith("subagent_capability_")]


# 函数用途: 读取全部待处理的能力裁决类 wake。
def _capability_wakes(agent: SimpleAgent) -> list:
    return [item for item in agent.conversation_store.wakes.pending(limit=0)
            if str(item.reason).startswith("subagent_capability_")]


# 函数用途: 子代理收件箱里的能力裁决消息。
def _child_guidance(agent: SimpleAgent, task) -> list:
    return [item for item in agent.conversation_store.guidance.pending("agent_run", task.id, limit=50)
            if item.sender == "capability_resolution"]


# 函数用途: 子代理目录/工具/授权的规范快照，供隔离性质逐字节比较。
def _isolation_snapshot(agent: SimpleAgent, run_id: str) -> str:
    task = agent.subagents.load(run_id)
    return json.dumps({
        "projected_write_roots": allowed_write_roots(task),
        "allowed_write_roots": list(task.allowed_write_roots or []),
        "allowed_tools": list(task.allowed_tools),
        "base_allowed_tools": task.base_allowed_tools,
        "allowed_skills": list(task.allowed_skills),
        "capability_grants": [asdict(item) for item in task.capability_grants],
    }, sort_keys=True, ensure_ascii=False, default=str)


def _outside(tmp_path: Path) -> Path:
    return tmp_path / "outside-owner" / "deliverables"


def test_t1_1_request_sourced_structural_refusal_redirects_to_staging_and_wakes(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = _child(agent)
    request = _request(agent, task, _outside(tmp_path))
    thread = _bind_thread(agent, task)

    result, payload = _resolve(agent, task)

    assert result.ok is False and result.error_code == "PATH_OUTSIDE_WORKSPACE" and result.effect_outcome == "failed"
    assert payload["ok"] is False and payload["outcome"] == "redirected"
    assert payload["resolved"] == [] and payload["errors"] == []
    assert [item["request_id"] for item in payload["redirected"]] == [request.id]
    current = agent.subagents.load(task.id)
    closed = next(item for item in current.capability_requests if item.id == request.id)
    staging_location = str(Path(task.task_dir) / "output")
    assert closed.status == "CLOSED"
    assert closed.constraints["resolution_kind"] == "staging_redirect"
    assert closed.constraints["resolution_code"] == "PATH_OUTSIDE_WORKSPACE"
    assert closed.constraints["resolution_staging_location"] == staging_location
    assert closed.constraints["resolution_parent_apply_tool"] == "assets.versions.accept"
    assert current.capability_grants == []
    events = _capability_events(agent, thread)
    assert [item.event_type for item in events] == ["subagent_capability_redirected"]
    assert "assets.versions.accept" in events[0].summary and staging_location in events[0].summary
    assert events[0].metadata["request_ids"] == [request.id]
    wakes = _capability_wakes(agent)
    assert [item.reason for item in wakes] == ["subagent_capability_redirected"]
    assert wakes[0].dedupe_key == capability_resolution_dedupe_key("redirected", task.id, [request.id])
    assert wakes[0].metadata["grant_wake"] is False
    assert payload["continuation"]["status"] == "queued" and current.status == "PENDING"
    guidance = _child_guidance(agent, task)
    assert len(guidance) == 1 and staging_location in guidance[0].message
    assert current.attributes["capability_resolution_wake"]["outcome"] == "redirected"


def test_t1_2_explicit_out_of_bounds_write_roots_stay_open_without_notification(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = _child(agent)
    request = _request(agent, task, Path(task.task_workspace_dir) / "output" / "inside")
    thread = _bind_thread(agent, task)

    result, payload = _resolve(agent, task, write_roots=[str(_outside(tmp_path))])

    assert result.ok is False and result.error_code == "PATH_OUTSIDE_WORKSPACE"
    assert payload["outcome"] == "none" and payload["redirected"] == []
    assert payload["errors"][0]["root_source"] == "explicit"
    current = agent.subagents.load(task.id)
    assert next(item for item in current.capability_requests if item.id == request.id).status == "OPEN"
    assert current.capability_grants == []
    assert _capability_events(agent, thread) == [] and _capability_wakes(agent) == []
    assert "capability_resolution_wake" not in current.attributes
    assert payload["continuation"] == {"status": "not_queued", "run_id": task.id, "reason": "resolution_incomplete"}
    assert _child_guidance(agent, task) == []


def test_t1_3_mixed_batch_grants_committed_id_and_redirects_other_with_one_continuation(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = _child(agent)
    grantable = _request(agent, task, Path(task.task_workspace_dir) / "output" / "grantable")
    structural = _request(agent, task, _outside(tmp_path), needed="write_outside_owner")
    thread = _bind_thread(agent, task)

    result, payload = _resolve(agent, task)

    assert payload["outcome"] == "granted"
    assert [item["request_id"] for item in payload["resolved"]] == [grantable.id]
    assert [item["request_id"] for item in payload["redirected"]] == [structural.id]
    assert result.ok is False and result.error_code == "PATH_OUTSIDE_WORKSPACE"
    current = agent.subagents.load(task.id)
    statuses = {item.id: item.status for item in current.capability_requests}
    assert statuses == {grantable.id: "GRANTED", structural.id: "CLOSED"}
    assert [item.request_id for item in current.capability_grants] == [grantable.id]
    events = _capability_events(agent, thread)
    assert [item.event_type for item in events] == ["subagent_capability_granted"]
    assert events[0].metadata["request_ids"] == [grantable.id]
    wakes = _capability_wakes(agent)
    assert len(wakes) == 1 and wakes[0].dedupe_key == capability_resolution_dedupe_key(
        "granted", task.id, [grantable.id])
    continuation = current.attributes["capability_resolution_continuation"]
    assert payload["continuation"]["status"] == "queued"
    assert continuation["request_ids"] == [grantable.id, structural.id]
    by_request = current.attributes["capability_resolution_continuations_by_request"]
    assert {by_request[grantable.id]["continuation_id"], by_request[structural.id]["continuation_id"]} == {
        continuation["continuation_id"]}
    assert [item.metadata["request_ids"] for item in _child_guidance(agent, task)] == [[structural.id]]


def test_t1_4_missing_capability_refusal_stays_open_without_notification(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = agent.subagents.create_run(goal="调用不存在的工具", thought="父级上限", plan=["申请"],
                                      allowed_tools=["capability_request"])
    request = agent.subagents.lifecycle.record_capability_request(task.id, RecordCapabilityRequestParams(
        problem="需要一个父级没有的工具", needed_capability="zzz_missing_tool", capability_type="tool",
        requested_tools=["zzz_missing_tool_rf_w1"]))
    thread = _bind_thread(agent, task)

    result, payload = _resolve(agent, task)

    assert result.ok is False and result.error_code == "MISSING_CAPABILITY"
    assert payload["outcome"] == "none" and payload["redirected"] == []
    current = agent.subagents.load(task.id)
    assert next(item for item in current.capability_requests if item.id == request.id).status == "OPEN"
    assert _capability_events(agent, thread) == [] and _capability_wakes(agent) == []
    assert _child_guidance(agent, task) == []


def test_t1_5_follow_up_grant_after_redirect_queues_continuation(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = _child(agent)
    structural = _request(agent, task, _outside(tmp_path), needed="write_outside_owner")
    follow_up = _request(agent, task, Path(task.task_workspace_dir) / "output" / "follow-up")
    _bind_thread(agent, task)

    _first, redirected = _resolve(agent, task, request_id=structural.id)
    assert redirected["outcome"] == "redirected"
    # 另一条申请仍 OPEN，按原门如实不排队。
    assert redirected["continuation"]["reason"] == "requests_still_open"

    second, granted = _resolve(agent, task, request_id=follow_up.id)

    assert second.ok is True and granted["outcome"] == "granted"
    assert granted["continuation"]["status"] == "queued"
    assert agent.subagents.load(task.id).status == "PENDING"


def _owner_scope_agent(tmp_path: Path):
    host_root = tmp_path / "host"
    owner_root = host_root / "owners" / "alice"
    owner_root.mkdir(parents=True)
    agent = SimpleAgent(AgentConfig(subagent_workspace="subs"), owner_root)
    agent.subagents.owner_scope_root = str(owner_root)
    return agent, host_root


def _route(agent: SimpleAgent, task):
    router = CapabilityRouter(config=CapabilityConfig(capability_candidate_limit=3), tool_specs=agent.tools.specs())
    return agent.subagents.capability.write_capability_route_report(router, apply=True, run_ids=[task.id])


def test_t1_6_owner_scope_gap_route_resolves_structural_boundary_and_wakes_with_staging(tmp_path):
    agent, host_root = _owner_scope_agent(tmp_path)
    task = agent.subagents.create_run(goal="检查宿主全局配置", thought="请求文件工具", plan=["申请权限"])
    request = agent.subagents.lifecycle.record_capability_request(task.id, RecordCapabilityRequestParams(
        problem="需要读取宿主全局配置", needed_capability="read_file", capability_type="filesystem",
        requested_tools=["read_file"], path_scope=[str(host_root)]))
    thread = _bind_thread(agent, task)
    before = _isolation_snapshot(agent, task.id)

    report = _route(agent, task)

    current = agent.subagents.load(task.id)
    assert report.records[0].status == "GAP"
    assert report.records[0].grant_scope["staging"]["parent_apply_tool"] == "assets.versions.accept"
    assert next(item for item in current.capability_requests if item.id == request.id).status == "GAP"
    gap = current.capability_gaps[0]
    assert gap.status == "CLOSED" and gap.constraints["resolution_kind"] == "structural_boundary"
    assert gap.constraints["route_rejection_code"] == "CAPABILITY_PATH_OUTSIDE_OWNER_SCOPE"
    events = _capability_events(agent, thread)
    assert [item.event_type for item in events] == ["subagent_capability_gap"]
    assert events[0].metadata["staging"]["staging_location"] == str(Path(task.task_dir) / "output")
    wakes = _capability_wakes(agent)
    assert [item.reason for item in wakes] == ["subagent_capability_gap"]
    assert wakes[0].dedupe_key == capability_resolution_dedupe_key("gap", task.id, [request.id])
    guidance = _child_guidance(agent, task)
    assert len(guidance) == 1 and str(Path(task.task_dir) / "output") in guidance[0].message
    assert current.status == "PENDING"
    assert current.attributes["capability_resolution_continuation"]["outcome"] == "gap"
    assert current.attributes["capability_resolution_wake"]["status"] == "raised"
    assert "capability_grant_wake" not in current.attributes
    assert _isolation_snapshot(agent, task.id) == before


def test_t1_6_no_hit_gap_route_wakes_parent_and_child_without_faking_continuation(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = agent.subagents.create_run(goal="未知能力任务", thought="模拟没有匹配能力。", plan=["请求能力"])
    request = agent.subagents.lifecycle.record_capability_request(task.id, RecordCapabilityRequestParams(
        problem="需要 zzz_unmatched_capability_rf_w1 完成一个不存在的能力。",
        needed_capability="zzz_unmatched_capability_rf_w1", capability_type="mcp",
        requested_mcp_tools=["zzz_unmatched_mcp_rf_w1"]))
    thread = _bind_thread(agent, task)
    before = _isolation_snapshot(agent, task.id)
    status_before = agent.subagents.load(task.id).status

    report = _route(agent, task)

    current = agent.subagents.load(task.id)
    assert report.records[0].status == "GAP"
    assert next(item for item in current.capability_requests if item.id == request.id).status == "GAP"
    # 真实能力缺口保持 OPEN（继续升级给能力负责人），但父级与子代理都收到终态通知。
    assert current.capability_gaps[0].status == "OPEN"
    assert [item.event_type for item in _capability_events(agent, thread)] == ["subagent_capability_gap"]
    assert [item.reason for item in _capability_wakes(agent)] == ["subagent_capability_gap"]
    guidance = _child_guidance(agent, task)
    assert len(guidance) == 1 and "zzz_unmatched_capability_rf_w1" in guidance[0].message
    # OPEN 缺口仍挡派发：续跑回执如实不排队，不把子代理改成假 PENDING。
    assert current.status == status_before
    assert "capability_resolution_continuation" not in current.attributes
    assert _isolation_snapshot(agent, task.id) == before


def test_t1_7_redirect_never_changes_child_roots_tools_or_grants(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = _child(agent)
    _request(agent, task, _outside(tmp_path))
    _bind_thread(agent, task)
    before = _isolation_snapshot(agent, task.id)

    _resolve(agent, task)

    assert _isolation_snapshot(agent, task.id) == before


def test_t1_8_replay_is_idempotent_and_distinct_resolutions_never_coalesce(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = _child(agent)
    structural = _request(agent, task, _outside(tmp_path), needed="write_outside_owner")
    _bind_thread(agent, task)
    _first, first = _resolve(agent, task)
    redirect_key = capability_resolution_dedupe_key("redirected", task.id, [structural.id])
    assert first["outcome"] == "redirected"

    # 同参数重放 resolve：申请已结清，幂等 no-op，不发新唤醒、不重复子代理消息。
    again, again_payload = _resolve(agent, task)
    assert again.ok and again_payload["status"] == "no_pending_requests"
    assert [item.dedupe_key for item in _capability_wakes(agent)] == [redirect_key]
    assert len(_child_guidance(agent, task)) == 1

    # 共享终态通知重放：同一组申请号得到同一个 wake 与同一条子代理消息。
    gap_request = _request(agent, task, Path(task.task_workspace_dir) / "output" / "gap", needed="gap_capability")
    agent.subagents.lifecycle.record_capability_redirect(task.id, RecordCapabilityRedirectParams(
        request_id=gap_request.id, resolution_kind="structural_denial", code="PATH_OUTSIDE_WORKSPACE"))
    replay = [notify_terminal_capability_outcome(agent.subagents, agent.subagents.load(task.id), outcome="gap",
                                                 request_ids=[gap_request.id], reason="PATH_OUTSIDE_WORKSPACE",
                                                 needed="gap_capability", store=agent.conversation_store)
              for _ in range(2)]
    gap_key = capability_resolution_dedupe_key("gap", task.id, [gap_request.id])
    assert replay[0]["wake"]["status"] == "raised"
    assert replay[0]["wake"]["wake_signal_id"] == replay[1]["wake"]["wake_signal_id"]
    assert replay[0]["guidance"]["guidance_id"] == replay[1]["guidance"]["guidance_id"]
    assert sorted(item.dedupe_key for item in _capability_wakes(agent)) == sorted([redirect_key, gap_key])
    assert len(_child_guidance(agent, task)) == 2

    # 之后的真实授权用不同去重键，不会被先前的重定向/缺口唤醒吞并。
    follow_up = _request(agent, task, Path(task.task_workspace_dir) / "output" / "follow-up")
    _granted, granted = _resolve(agent, task, request_id=follow_up.id)

    grant_key = capability_resolution_dedupe_key("granted", task.id, [follow_up.id])
    assert granted["outcome"] == "granted" and grant_key not in {redirect_key, gap_key}
    assert sorted(item.dedupe_key for item in _capability_wakes(agent)) == sorted([redirect_key, gap_key, grant_key])


def test_record_capability_redirect_is_idempotent_and_overrides_forged_facts(tmp_path):
    agent = _agent(tmp_path / "ws")
    task = _child(agent)
    request = agent.subagents.lifecycle.record_capability_request(task.id, RecordCapabilityRequestParams(
        problem="伪造结清事实", needed_capability="unlock", capability_type="filesystem",
        path_scope=[str(_outside(tmp_path))],
        constraints={"resolution_kind": "forged", "resolution_code": "FORGED"}))
    params = RecordCapabilityRedirectParams(request_id=request.id, resolution_kind="staging_redirect",
                                            code="PATH_OUTSIDE_WORKSPACE", reason="越界",
                                            staging={"staging_location": "/x/output", "unknown": "drop"})
    lifecycle = agent.subagents.lifecycle

    first = lifecycle.record_capability_redirect(task.id, params)
    second = lifecycle.record_capability_redirect(task.id, params)

    assert first.status == second.status == "CLOSED"
    stored = next(item for item in agent.subagents.load(task.id).capability_requests if item.id == request.id)
    assert stored.constraints["resolution_kind"] == "staging_redirect"
    assert stored.constraints["resolution_code"] == "PATH_OUTSIDE_WORKSPACE"
    assert stored.constraints["resolution_staging_location"] == "/x/output"
    assert "resolution_unknown" not in stored.constraints
    with pytest.raises(ValueError, match="capability_request_already_resolved:CLOSED"):
        lifecycle.record_capability_redirect(task.id, RecordCapabilityRedirectParams(
            request_id=request.id, resolution_kind="structural_denial", code="X"))


def test_new_capability_outcome_reasons_are_registered_for_pre_wake_sweep():
    from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
        sweep_applies_to_reason,
    )

    for outcome in ("granted", "redirected", "denied", "gap"):
        assert sweep_applies_to_reason(f"subagent_capability_{outcome}")


def test_pending_inbox_reports_redirect_with_recorded_evidence():
    from agent_py_agent.agent.agent_core.orchestration.pending_inbox import _decision

    request = SimpleNamespace(id="req-1", constraints={
        "resolution_kind": "staging_redirect", "resolution_code": "PATH_OUTSIDE_WORKSPACE",
        "resolution_staging_location": "/t/output", "resolution_resolved_at": "not-a-number"})
    decision = _decision(SimpleNamespace(capability_grants=[]), request, "CLOSED", None)

    assert decision == {"state": "redirected", "evidence": "capability_request_resolution",
                        "resolution_code": "PATH_OUTSIDE_WORKSPACE", "staging_location": "/t/output",
                        "decided_at": None}
