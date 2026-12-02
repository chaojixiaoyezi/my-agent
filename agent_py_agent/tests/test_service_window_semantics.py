from __future__ import annotations

import time
from types import SimpleNamespace
from types import SimpleNamespace as _StoreDomain

import pytest

# A4 持续型委派语义(底座提升)防回归:盯守(无终态持续任务)派给子代理后,子代理按
# "做完即退"提前 DONE,整任务停摆(真机 u-t1b:只 18 条,wake_queue 有 subagent-finished
# DONE)。三把钉子:①声明端 service_window_seconds 随 attributes 透传;②子代理收口层
# 窗口未走完不因"落一次产物"提前收口;③父代理 wake 载荷带"窗口未走完"结构化事实。
from agent_py_agent.agent.agent_core.orchestration.create_policy import create_task_attributes
from agent_py_agent.agent.conversation.authority import (
    CONVERSATION_REQUEST_ID_ATTR,
)
from agent_py_agent.agent.subagents.models import (
    FailureType,
    TaskStatus,
    VerificationStatus,
)
from agent_py_agent.agent.subagents.runner_completion_wake import (
    RunnerCompletionNotifier,
    _metadata,
    _summary,
)
from agent_py_agent.agent.subagents.runner_result_state import (
    _apply_structured_failure_state,
)
from agent_py_agent.agent.subagents.service_window import service_window_remaining_seconds
from agent_py_agent.tests.support.ci_host_context_fixtures import local_mock_agent


# LLM: 测试装配只传终态通知实际所需的四项能力；缺少的测试端口显式为 None，不添加生产兼容入口。
# 函数用途: 将本文件现有真实 Store／最小替身绑定到通知器，保留原场景断言。
def _completion_notifier(manager):
    store = getattr(manager, "conversation_store", None)
    return RunnerCompletionNotifier(
        tasks=store.tasks if store is not None else None,
        wakes=store.wakes if store is not None else None,
        load_task=getattr(manager, "load", None), save_task=getattr(manager, "save", None),
    )


def _task(*, long_running: bool = True, window: int = 600, created_ago: float = 10.0) -> SimpleNamespace:
    return SimpleNamespace(
        id="run-w1",
        agent_name="watcher",
        attributes={"long_running": long_running, "service_window_seconds": window},
        created_at=time.time() - created_ago,
        output_json="",
        context_packs=[],
    )


def test_service_window_remaining_semantics():
    assert service_window_remaining_seconds(_task()) > 500
    assert service_window_remaining_seconds(_task(long_running=False)) == 0.0
    assert service_window_remaining_seconds(_task(created_ago=700.0)) == 0.0
    assert service_window_remaining_seconds(SimpleNamespace(attributes={}, created_at=0.0)) == 0.0
    # 坏声明不炸、按无窗口处理。
    bad = SimpleNamespace(attributes={"long_running": True, "service_window_seconds": "abc"}, created_at=time.time())
    assert service_window_remaining_seconds(bad) == 0.0


def test_create_attributes_pass_service_window_through():
    attrs = create_task_attributes({"goal": "盯 2 小时", "long_running": True, "service_window_seconds": 7200})
    assert attrs["long_running"] is True
    assert attrs["service_window_seconds"] == 7200
    # 坏值/缺省不进 attributes(零声明零影响)。
    assert "service_window_seconds" not in create_task_attributes({"goal": "x", "service_window_seconds": "abc"})
    assert "service_window_seconds" not in create_task_attributes({"goal": "x"})


def test_explicit_done_cannot_close_open_service_window():
    task = _task()
    task.status = TaskStatus.DONE.value
    task.verification_status = VerificationStatus.VERIFIED.value
    task.failure_type = ""
    task.blockers = []
    task.ended_at = time.time()
    task.capability_requests = []
    parsed = SimpleNamespace(capability_requests=[], status=TaskStatus.DONE.value)

    _apply_structured_failure_state(task, "", parsed)

    assert task.status == TaskStatus.PENDING.value
    assert task.verification_status == VerificationStatus.UNVERIFIED.value
    assert task.failure_type == FailureType.INCOMPLETE_DELIVERABLES.value
    assert task.ended_at == 0.0


def test_explicit_done_is_accepted_after_service_window_elapsed():
    task = _task(created_ago=700.0)
    task.status = TaskStatus.DONE.value
    task.verification_status = VerificationStatus.VERIFIED.value
    task.failure_type = ""
    task.blockers = []
    task.ended_at = time.time()
    task.capability_requests = []
    parsed = SimpleNamespace(capability_requests=[], status=TaskStatus.DONE.value)

    _apply_structured_failure_state(task, "", parsed)

    assert task.status == TaskStatus.DONE.value
    assert task.verification_status == VerificationStatus.VERIFIED.value
    assert task.failure_type == ""


def test_create_tool_passes_service_window_into_created_run(monkeypatch, tmp_path):
    # 工具层端到端:create_subagents 声明的窗口经 create_policy 落进 create_run 的
    # attributes(mock manager 捕获真实调用参数,验证声明→任务落盘链)。
    from pathlib import Path
    from unittest.mock import MagicMock

    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    # 建子代理会按 agent.home_paths.owner_home_dir 写任务进度；MagicMock 当路径用时是相对路径
    # "MagicMock/..."，不切目录就会写进仓库根目录（导出目录里没有 .gitignore，架构守卫会报 MagicMock 产物）。
    monkeypatch.chdir(tmp_path)
    mock_agent = local_mock_agent()
    mock_agent.config.enable_subagents = True
    mock_agent.config.max_subagents = 10
    mock_agent.subagents.workspace_root = Path("/tmp/project")
    mock_agent.subagents.workspace_roots = [Path("/tmp/project")]
    mock_agent.subagents.workspace = Path("/tmp/project/.my-agent/subagents")
    created = MagicMock()
    created.id = "run_w"
    created.goal = "盯 2 小时"
    created.status = "PLANNING"
    created.verification_status = "UNVERIFIED"
    created.task_dir = "/tmp/run_w"
    mock_agent.subagents.create_run.return_value = created
    tool = CreateSubagentsTool(mock_agent)
    # create_subagents 只收 items（7101c9fa2）：派工字段放进各自 item，defer_start 仍是整批启动控制。
    result = tool.execute(
        {"items": [{"goal": "盯 2 小时", "long_running": True, "service_window_seconds": 7200}], "defer_start": True}
    )
    assert result.ok, result.output
    params = mock_agent.subagents.create_run.call_args.kwargs.get("params")
    if params is None:
        params = mock_agent.subagents.create_run.call_args.args[0]
    assert params.attributes.get("long_running") is True
    assert params.attributes.get("service_window_seconds") == 7200


def test_wake_payload_carries_window_incomplete_fact():
    task = _task()
    result = SimpleNamespace(status="DONE", verification_status="UNVERIFIED", result_json="", run_id="run-w1")
    meta = _metadata(task, result, {})
    assert meta["service_window_incomplete"] is True
    assert meta["service_window_remaining_seconds"] > 0
    assert "service window" in _summary(task, result, "DONE")
    assert "dispatch_subagents" not in _summary(task, result, "DONE")
    assert "create_subagents" not in _summary(task, result, "DONE")
    # 窗口走完的正常完成:载荷不带该事实,概要不吓唬人。
    done = _task(created_ago=700.0)
    meta_done = _metadata(done, result, {})
    assert "service_window_incomplete" not in meta_done
    assert "service window" not in _summary(done, result, "DONE")


def test_pending_ordinary_agent_does_not_publish_continuation_wake():
    class _Store:
        def __init__(self, *args, **kwargs):
            self.tasks = _StoreDomain(thread_for=self._fake_thread_for_task)
            self.wakes = object()

        def _fake_thread_for_task(self, _task_id):
            raise AssertionError("ordinary PENDING task must not publish a wake")

    task = _task()
    task.status = "PENDING"
    result = SimpleNamespace(
        status="PENDING",
        verification_status="UNVERIFIED",
        result_json="",
        run_id=task.id,
        dry_run=False,
    )

    assert _completion_notifier(SimpleNamespace(conversation_store=_Store())).notify_result(task, result, {}) == "skipped"
