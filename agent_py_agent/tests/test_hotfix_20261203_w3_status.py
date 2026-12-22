"""真实 Gateway /status 往返覆盖轻量 owner 快照。"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import conversation_status_view
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import live_switches
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.settings.model_scope import (
    ModelScopeDependencies,
    model_dependencies_scope,
)
from agent_py_agent.tests.test_conveyor_m21_turn_stop import _post, _queued, _thread
from agent_py_agent.tests.test_conveyor_m21_turn_stop import gateway as gateway
from agent_py_agent.tests.test_conveyor_m23_client_stop import _control, _real_client
from agent_py_agent.tests.test_model_profiles import add


@pytest.mark.parametrize("running", [False, True])
def test_status_complete_read_view_roundtrip_without_agent_construction(gateway, monkeypatch, running):
    agent, paths, server = gateway
    thread = _thread(gateway)
    store = agent.conversation_store
    profile_id, _ = add(agent, model_name="status-fixture-model")
    execute_model_profile_operation(agent, "select", {"profile_id": profile_id}, thread_id=thread.thread_id)
    store.goals.create({"thread_id": thread.thread_id, "name": "状态验收目标", "objective": "核对状态投影"})
    job, _ = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name="状态验收监控", prompt="核对计划", thread_id=thread.thread_id,
        schedule={"kind": "every", "every_seconds": 600, "timezone": "UTC", "anchor_at": 1000},
        creator={"local": True}, now=1000,
    ))
    agent.scheduler_repository.reserve_manual_run(job["job_id"], now=1001)
    target = _thread(gateway, conversation="im-status-child")
    store.session_tasks.create(SessionTaskDraft(thread.thread_id, target.thread_id, "合成后台分派"))
    if running:
        request_id = "gwreq-msg-299e46f558e5b2f5055c1f147c4bddd1"
        path = _queued(gateway, thread, request_id)
        assert claim_request(paths, path)
        for status in ("RUNNING", "DONE", "FAILED"):
            run = agent.subagents.create_run(
                goal="核对阶段", root_id=request_id, parent_id=request_id,
                attributes={"conversation_thread_id": thread.thread_id, "conversation_request_id": request_id},
            )
            agent.subagents.lifecycle.prepare_runner_attempt(run.id)
            if status != "RUNNING":
                agent.subagents.lifecycle.set_status(run.id, status)
    constructions = []

    def forbid_agent_init(*args, **kwargs):
        constructions.append(True)
        raise AssertionError("只读状态构造了执行 Agent")

    monkeypatch.setattr(SimpleAgent, "__init__", forbid_agent_init)
    client = _real_client(gateway)
    previous_model = ModelScopeDependencies(agent, (("config", replace(agent.config, model_name="status-live-model")),))
    active_model = model_dependencies_scope(agent, previous_model, thread_id=thread.thread_id, active=True)
    with active_model if running else nullcontext():
        result = _control(client, "/status")
    assert result.ok and result.status is not None, result
    status = result.status
    assert not constructions
    assert "部分详情尚未核验。" not in result.message
    assert status.model_name == ("status-live-model" if running else "status-fixture-model")
    assert status.im_task_status["queued"] == 1
    assert status.monitors["total"] == 1 and status.monitors["queued_rules"] == 1
    assert {work.name for work in status.durable_work} == {"状态验收目标"}
    expected = (3, 1, 1, 1) if running else (0, 0, 0, 0)
    assert (status.subagent_total, status.subagent_running, status.subagent_done, status.subagent_failed) == expected
    for text in ("监控：1 个", f"模型：{status.model_name}", "独立后台任务：排队 1", "状态验收目标"):
        assert text in result.message
    assert server.conversation_status_read_view.refresh_interval_seconds == 2.0


def test_status_represents_broken_storage_without_fabricating_counts(gateway):
    agent, _, _ = gateway
    thread = _thread(gateway)
    store_path = Path(agent.scheduler_repository.store_path)
    store_path.write_text("broken monitor data")
    agent.conversation_store.storage.goal_path(thread.thread_id).write_text("broken goal data")
    result = _control(_real_client(gateway), "/status")
    assert result.ok and result.status is not None
    assert result.status.monitors["unavailable"] is True
    assert result.status.durable_work is None
    assert result.status.subagent_total == 0
    assert "部分详情尚未核验。" in result.message


@pytest.mark.parametrize("after_write", [False, True], ids=["cold", "after-write"])
def test_feishu_private_status_defers_with_the_live_wait_budget(gateway, tmp_path, monkeypatch, after_write):
    agent, _, server = gateway
    config_path = tmp_path / "status.yaml"
    config_path.write_text("model_backend: echo\n", encoding="utf-8")
    config_clock = 0.0
    monkeypatch.setattr(live_switches, "_monotonic", lambda: config_clock)
    agent.config.config_path = str(config_path)
    live_switches.register_live_config(agent.config)

    build_snapshot = conversation_status_view.build_gateway_status_snapshot
    defer_http_response = server.server.defer_http_response

    def check_wait_budget(conversation_id, expected_seconds, *, configured_seconds=None):
        nonlocal config_clock
        body = {"conversation_id": conversation_id, "metadata": {"channel_chat_type": "p2p"}}
        if after_write:
            code, accepted = _post(gateway, "/ask", {
                **body, "goal": "状态等待回归", "metadata": {**body["metadata"], "message_id": conversation_id},
            })
            assert code == 202 and accepted["request_id"], accepted

        if configured_seconds is not None:
            config_path.write_text(
                f"model_backend: echo\ngateway_conversation_status_wait_seconds: {configured_seconds}\n",
                encoding="utf-8",
            )
            config_clock += live_switches.LIVE_CONFIG_MAX_STALENESS_SECONDS

        release_build = Event()
        observed = []

        def wait_for_deferral(*args, **kwargs):
            release_build.wait()
            return build_snapshot(*args, **kwargs)

        def record_deferral(handler, payload, *, watch, seconds, **kwargs):
            observed.append((handler.headers["X-Channel"], payload["metadata"]["channel_chat_type"],
                             watch.required, seconds))
            try:
                # 要核对的是交出来的等待预算；真等的时间给足，机器慢时快照晚建好一两秒不该变成“还没准备好”。
                return defer_http_response(handler, payload, watch=watch, seconds=100, **kwargs)
            finally:
                release_build.set()

        with monkeypatch.context() as patch:
            patch.setattr(conversation_status_view, "build_gateway_status_snapshot", wait_for_deferral)
            patch.setattr(server.server, "defer_http_response", record_deferral)
            try:
                code, status = _post(gateway, "/control", {**body, "command": "/status"})
            finally:
                release_build.set()

        assert code == 200 and status["ok"], status
        [(channel, chat_type, required, seconds)] = observed
        assert (channel, chat_type) == ("feishu", "p2p")
        assert required > 0 if after_write else required == 0
        assert status["read_view"]["applied_seq"] >= required
        assert seconds == expected_seconds

    check_wait_budget("default-status-wait", 2.0)
    check_wait_budget("updated-status-wait", 1.25, configured_seconds=1.25)
    check_wait_budget("legacy-status-wait", 2.5, configured_seconds=10.0)
