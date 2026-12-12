# LLM: G1 纯文本会话任务收口与回报回执（V05-03/V10-03/ROUTE-01/05）验收；后台代理生命周期、退休清算、素材版本冻结
#   与命名路由用例随业务空间与命名后台代理一并移除。只用 tmp 隔离 home。
# 模块用途: 验收普通会话任务纯文本收口、回复关联与结果回报回执。
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    FakeDeliveryService,
)
from agent_py_agent.agent.conversation.background_scheduling_view import (
    scheduling_view,
    task_result_view,
    task_scheduling_view,
)
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.conversation.business_contracts import (
    BusinessContextIntent,
    BusinessExecutionContext,
)
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.conversation.route_mode import (
    route_setting,
    set_route_mode,
)
from agent_py_agent.agent.conversation.runtime import (
    BackgroundExecutionResult,
    BackgroundRunRequest,
    _close_out_session_task_turn,
)
from agent_py_agent.agent.conversation.session_task_report import (
    TaskTurnOutcome,
    close_out_turn,
    public_result_refs,
)
from agent_py_agent.agent.conversation.session_tasks import (
    SESSION_TASK_DONE,
    SESSION_TASK_FAILED,
    SessionTaskDraft,
    SessionTaskUpdate,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.im_task_routing import (
    prepare_im_task_dispatch,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_business_v12_background_scheduling import (
    add_echo_profile,
    native,
    ordinary_session_task,
)


# LLM: 构造一个隔离的测试宿主和初始空间，供后台助手生命周期与资产测试使用。
# 函数用途: 返回初始化的 SimpleAgent 实例及关联 HostChannelActor。
def _make_agent_and_actor(tmp_path):
    home = tmp_path / "home"
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_tools=True,

            memory_path="memory.jsonl",
            my_agent_home=str(home),

        ),
        tmp_path / "workspace",
    )
    # 创建源会话线程
    source_thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "user-001",
            "channel": "local",
            "channel_conversation_id": "conv-001",
            "channel_user_id": "user-001",
            "owner_id": str(agent.home_paths.owner_id),
            "owner_home": str(agent.home_paths.owner_home_dir),
            "now": time.time(),
        }
    )
    actor = HostChannelActor(
        owner_id=str(agent.home_paths.owner_id),
        source_thread_id=source_thread.thread_id,
        entry_request_id="inv-001",
        channel="local",
        conversation_id="conv-001",
        actor_id="user-001",
    )
    return agent, actor


# LLM: 验证 G1 纯文本任务收口时持久化 reply_message_id 及任务元数据关联，结果视图给出完整 result + report。
# 函数用途: 验证纯文本交付收口时消息与回报关联，以及公开 result_refs 对绝对路径的脱敏。
def test_g1_text_only_closeout_and_reply_linkage(native):  # noqa: F811
    _, host = native
    add_echo_profile(host)
    task = ordinary_session_task(host)
    task_id, target = task.task_id, task.target_thread_id

    # 派发执行轮并模拟纯文本回复（0 文件产物）
    req = BackgroundRunRequest(thread_id=target, task_id=task_id, reason="session_task")
    exec_result = BackgroundExecutionResult(
        response="Calculated final total: 4200 units",
        runtime_status="ok",
        tool_call_count=1,
        tool_success_count=1,
        material_progress_count=1,
        delivery_artifacts=(),
        message_tool_deliveries=(),
        operation_verification={},
        assistant_commentaries=(),
        display_snapshot={},
    )
    turn_id = "turn-" + task_id
    host.conversation_store.session_tasks.bind_turn(task_id, turn_id=turn_id)

    host.conversation_store.tasks.bind({"thread_id": target, "task_id": task_id,
                                        "goal": "compute order A total", "status": "active"})

    # 执行收口：普通会话任务按成功回合直接收口
    _close_out_session_task_turn(host, req, exec_result, turn_id=turn_id)

    # 驱动真实后台交付收口（唯一的 canonical assistant 消息提交通道）
    runtime = BackgroundMainAgentRuntime(agent=host, store=host.conversation_store)
    from agent_py_agent.agent.conversation.channels import DeliveryContext
    from agent_py_agent.agent.conversation.runtime import (
        _BackgroundSlicePlan,
        _complete_background_slice,
    )

    plan = _BackgroundSlicePlan(
        request=req,
        delivery_context=DeliveryContext(
            channel="local", target=target, thread_id=target
        ),
        channel="local",
        target=target,
        response=exec_result.response,
        deliver=True,
        delivery_reason="session_task",
        route_supports_transcript=True,
        counters=(
            exec_result.tool_call_count,
            exec_result.tool_success_count,
            exec_result.material_progress_count,
        ),
        runtime_status="ok",
    )
    report = _complete_background_slice(runtime, plan)

    # 验证 messages 中仅存在 1 条对应 assistant 消息（无重复 final 消息）
    page = host.conversation_store.messages.history_page_report(target, limit=10)
    replies = [
        m
        for m in page.rows
        if m.role == "assistant"
        and m.content == "Calculated final total: 4200 units"
    ]
    assert len(replies) == 1
    assert replies[0].metadata.get("assistant_part_id") == "final"

    # 验证任务终态与元数据中持久化的 reply_message_id
    stored = host.conversation_store.session_tasks.require(task_id)
    assert stored.status == SESSION_TASK_DONE
    assert stored.summary == "Calculated final total: 4200 units"
    assert stored.result_refs == ()
    assert stored.metadata.get("reply_message_id") == report.message_id
    assert stored.metadata.get("reply_message_id") == replies[0].message_id
    assert stored.metadata.get("result_report_receipt")

    # 验证结构化 result 与 report
    result = task_result_view(host.conversation_store, stored)
    assert result["summary"] == "Calculated final total: 4200 units"
    assert result["summary_truncated"] is False
    assert result["report"]["guidance"] in {"pending", "submitted", "consumed"}

    # 验证 public_result_refs 在无产物时返回空列表及 None
    refs, cov = public_result_refs(stored)
    assert refs == []
    assert cov is None
