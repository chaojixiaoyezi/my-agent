from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.tool_approval import (
    ToolApprovalDecision,
    build_tool_approval_request,
)
from agent_py_agent.agent.conversation import agent_control as agent_control_module
from agent_py_agent.agent.conversation.agent_control import (
    AgentControlError,
    enqueue_agent_stop,
    read_agent_view,
    resolve_agent_permission,
    send_agent_guidance,
)
from agent_py_agent.agent.conversation.agent_tool_approval import (
    list_pending_agent_tool_approvals,
    publish_agent_tool_approval,
    wait_for_agent_tool_approval,
)
from agent_py_agent.agent.conversation.background_transcript import (
    BackgroundTranscriptSink,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.http_handlers import (
    _agent_control_context,
    read_gateway_client_notices,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.direct_parent_lifecycle import (
    mark_parent_waiting_for_direct_children,
    parent_wait_blocks_dispatch,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent


def _stop_and_wait(agent, **request):
    # 等待真实清理线程退出后再检查父级投递和重放，避免把接纳当成完成。
    delivery = []
    workers = []
    deliver = agent_control_module._deliver_stopped_agent_to_parent

    def observe(*args, **kwargs):
        result = deliver(*args, **kwargs)
        delivery.append(result)
        return result

    def start_thread(**kwargs):
        worker = threading.Thread(**kwargs)
        workers.append(worker)
        return worker

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent_control_module, "_deliver_stopped_agent_to_parent", observe)
        patch.setattr(agent_control_module, "threading", SimpleNamespace(Thread=start_thread))
        receipt = enqueue_agent_stop(agent, **request)
        assert receipt["ok"] and receipt["status"] == "accepted"
        worker, = workers
        worker.join(timeout=10)
        assert not worker.is_alive()
    result, = delivery
    return result


def _bound_agent_tree(tmp_path):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path / "workspace",
    )
    # 原交互审批测试明确选择 ask；部署默认 auto 不应被当作待审批的前提。
    from agent_py_agent.agent.user_space.approval_mode import execute_approval_mode_operation
    execute_approval_mode_operation(agent.home_paths, "set", "ask")
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "local-agent",
            "channel": "chat",
            "channel_conversation_id": "session-a",
            "channel_user_id": "local-agent",
        }
    )
    root_id = "task-root"
    store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": root_id,
            "goal": "主任务",
            "status": "active",
            "task_path": str(tmp_path / "workspace" / "task-root"),
            "now": time.time(),
        }
    )
    store.tasks.select_workspace_task(
        {
            "thread_id": thread.thread_id,
            "task_id": root_id,
            "now": time.time(),
        }
    )
    child = agent.subagents.create_run(
        goal="完成子任务",
        root_id=root_id,
        parent_id=root_id,
    )
    child = agent.subagents.lifecycle.prepare_runner_attempt(child.id)
    scope = GatewayControlScope("local-agent", "chat", "session-a")
    return agent, scope, child


def _park_child_waiting_for_grandchild(agent, child):
    grandchild = agent.subagents.create_run(
        goal="继续处理分片",
        root_id="task-root",
        parent_id=child.id,
    )
    agent.subagents.add_child(child.id, grandchild.id)
    repo = agent.subagents.runtime_db
    agent_run = repo.agent_run_for_run_id(child.id)
    assert agent_run is not None
    current = repo.current_attempt(str(agent_run["agent_run_id"]))
    assert current is not None
    assert repo.settle_agent_attempt(
        agent_run_id=str(agent_run["agent_run_id"]),
        attempt_id=str(current["attempt_id"]),
    )["settled"] is True
    waiting = agent.subagents.load(child.id)
    waiting.status = "PENDING"
    waiting.runner_active_attempt_id = ""
    agent.subagents.save(waiting)
    assert mark_parent_waiting_for_direct_children(
        agent.subagents,
        child.id,
        [grandchild.id],
    ) == (grandchild.id,)
    return grandchild, agent_run


def test_agent_control_http_context_uses_exact_scoped_owner(tmp_path) -> None:
    base = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            gateway_per_user_owner_scoping=True,
        ),
        tmp_path / "base",
    )

    class Handler:
        _auth_middleware = None

    owner_agent, scope = _agent_control_context(
        Handler(),
        type("Server", (), {"agent": base})(),
        {
            "user_id": "alice",
            "channel": "tui-test",
            "conversation_id": "session-alice",
        },
    )

    assert owner_agent is not base
    assert owner_agent.home_paths.owner_id == "providers/tui-test/users/alice"
    assert scope.user_id == "alice"
    assert scope.channel == "tui-test"
    assert scope.conversation_id == "session-alice"
    assert base.home_paths.owner_id != owner_agent.home_paths.owner_id


def _child_approval_request(run_id: str, request_id: str = "attempt-child"):
    return build_tool_approval_request(
        ToolCall(
            call_id=f"call-{request_id}",
            tool_name="controlled_exec",
            arguments={"apply": True, "command": ["python3", "-V"]},
            source_protocol="native",
            schema_hash="sha256:child-approval",
            run_id=run_id,
            turn_id=request_id,
            attempt_id=request_id,
        ),
        request_id=request_id,
        round_number=1,
        call_index=1,
        description="controlled_exec(python3 -V)",
    )


def test_owner_can_view_steer_stop_and_reopen_terminal_child(tmp_path) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    grandchild = agent.subagents.create_run(
        goal="完成孙任务",
        root_id="task-root",
        parent_id=child.id,
    )
    grandchild = agent.subagents.lifecycle.prepare_runner_attempt(grandchild.id)

    view = read_agent_view(agent, scope=scope, run_id=child.id)
    assert view["ok"] is True
    assert view["agent"]["run_id"] == child.id
    assert view["terminal"] is False

    accepted = send_agent_guidance(
        agent,
        scope=scope,
        run_id=child.id,
        message="请先运行完整测试",
        message_id="agent-steer-1",
    )
    replay = send_agent_guidance(
        agent,
        scope=scope,
        run_id=child.id,
        message="请先运行完整测试",
        message_id="agent-steer-1",
    )
    assert accepted["delivery"] == "queued"
    assert accepted["status"] == "pending"
    assert accepted["operation_id"] == "agent-steer-1"
    assert accepted["expected_turn_id"]
    assert accepted["guidance_id"] == replay["guidance_id"]
    assert replay["delivery"] == "queued"
    assert replay["status"] == "pending"
    entries = agent.conversation_store.guidance.recent("agent_run", child.id)
    assert len(entries) == 1
    entry = entries[0]
    expected_turn_id = str(entry.metadata["expected_turn_id"])
    assert expected_turn_id.startswith("attempt-")
    assert entry.metadata["record_in_transcript"] is True
    assert entry.metadata["thread_id"] == child.agent_thread_id
    assert entry.metadata["agent_run_id"] == child.id
    assert agent.conversation_store.guidance.claim_for_turn(
        entry,
        expected_turn_id=expected_turn_id,
        attempt_id=expected_turn_id,
    ) is True
    assert agent.conversation_store.guidance.submissions.mark_submitted(
        expected_turn_id,
        [entry],
        attempt_id=expected_turn_id,
    ) == (entry.guidance_id,)
    assert agent.conversation_store.guidance.acknowledgements.consume_submitted(
        expected_turn_id,
        [entry],
    ) == (entry.guidance_id,)
    child_messages = agent.conversation_store.messages.recent(
        child.agent_thread_id,
        limit=10,
    )
    assert child_messages[-1].role == "user"
    assert child_messages[-1].content == "请先运行完整测试"
    assert child_messages[-1].metadata["agent_run_id"] == child.id

    root_thread = agent.conversation_store.tasks.thread_for("task-root")
    assert root_thread is not None
    agent.conversation_store.tasks.bind(
        {
            "thread_id": root_thread.thread_id,
            "task_id": child.id,
            "goal": child.goal,
            "status": "active",
            "now": time.time(),
        }
    )

    delivery = _stop_and_wait(
        agent,
        scope=scope,
        run_id=child.id,
        operation_id="agent-stop-1",
    )
    assert agent.subagents.load(grandchild.id).status == "CANCELLED"
    child_authority = agent.subagents.runtime_db.agent_run_for_run_id(child.id)
    grandchild_authority = agent.subagents.runtime_db.agent_run_for_run_id(
        grandchild.id
    )
    assert child_authority is not None
    assert grandchild_authority is not None
    assert child_authority["status"] == "cancelled"
    assert grandchild_authority["status"] == "cancelled"
    assert delivery["status"] == "delivered"
    signals = agent.conversation_store.wakes.pending(limit=0)
    assert len(signals) == 1
    assert signals[0].reason == "subagent_runner_finished"
    assert signals[0].source_agent_id == child.id
    assert signals[0].metadata["status"] == "CANCELLED"
    terminal_view = read_agent_view(agent, scope=scope, run_id=child.id)
    assert terminal_view["terminal"] is True
    replayed_stop = enqueue_agent_stop(
        agent,
        scope=scope,
        run_id=child.id,
        operation_id="agent-stop-1",
    )
    assert replayed_stop["status"] == "confirmed"
    assert replayed_stop["replayed"] is True
    delivered_replay = send_agent_guidance(
        agent,
        scope=scope,
        run_id=child.id,
        message="请先运行完整测试",
        message_id="agent-steer-1",
    )
    assert delivered_replay["status"] == "consumed"
    assert delivered_replay["replayed"] is True
    with pytest.raises(AgentControlError) as exc_info:
        send_agent_guidance(
            agent,
            scope=scope,
            run_id=child.id,
            message="继续",
            message_id="agent-steer-2",
        )
    assert exc_info.value.status == 409
    assert exc_info.value.error_code == "AGENT_ALREADY_TERMINAL"


def test_owner_stop_grandchild_immediately_resumes_waiting_direct_parent(
    tmp_path,
    monkeypatch,
) -> None:
    agent, scope, parent = _bound_agent_tree(tmp_path)
    grandchild, _agent_run = _park_child_waiting_for_grandchild(agent, parent)
    started: list[str] = []

    def record_start(_agent, run_id: str):
        started.append(run_id)
        return {"status": "started", "run_ids": [run_id]}

    monkeypatch.setattr(
        "agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep.auto_start_orphan_run",
        record_start,
    )

    delivery = _stop_and_wait(
        agent,
        scope=scope,
        run_id=grandchild.id,
        operation_id="agent-stop-grandchild-1",
    )

    assert agent.subagents.load(grandchild.id).status == "CANCELLED"
    assert parent_wait_blocks_dispatch(agent.subagents.load(parent.id)) is False
    assert started == [parent.id]
    assert delivery["status"] == "delivered"
    assert delivery["parent_run_id"] == parent.id
    assert delivery["resume_requested"] is True
    assert agent.conversation_store.wakes.pending(limit=0) == []


def test_owner_stop_grandchild_resumes_parent_while_sibling_keeps_running(
    tmp_path,
    monkeypatch,
) -> None:
    """用户停止一个孙代理时，协调代理不能等其余兄弟全结束才醒。"""
    agent, scope, parent = _bound_agent_tree(tmp_path)
    grandchild, _agent_run = _park_child_waiting_for_grandchild(agent, parent)
    sibling = agent.subagents.create_run(
        goal="继续处理另一个分片",
        root_id="task-root",
        parent_id=parent.id,
    )
    sibling = agent.subagents.lifecycle.prepare_runner_attempt(sibling.id)
    agent.subagents.add_child(parent.id, sibling.id)
    assert mark_parent_waiting_for_direct_children(
        agent.subagents,
        parent.id,
        [grandchild.id, sibling.id],
    ) == (grandchild.id, sibling.id)
    started: list[str] = []

    def record_start(_agent, run_id: str):
        started.append(run_id)
        return {"status": "started", "run_ids": [run_id]}

    monkeypatch.setattr(
        "agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep.auto_start_orphan_run",
        record_start,
    )

    delivery = _stop_and_wait(
        agent,
        scope=scope,
        run_id=grandchild.id,
        operation_id="agent-stop-grandchild-with-sibling",
    )

    assert agent.subagents.load(grandchild.id).status == "CANCELLED"
    assert agent.subagents.load(sibling.id).status == "RUNNING"
    assert parent_wait_blocks_dispatch(agent.subagents.load(parent.id)) is False
    assert started == [parent.id]
    assert delivery["reason"] == "child_attention_required"
    assert delivery["resume_requested"] is True


# 函数用途: 返回一个会卡住直到测试放行的清理替身，以及它的进入/放行/结束事件和观察记录，供停止用例按顺序断言。
def _blocked_cleanup(agent):
    entered, release, finished = (threading.Event() for _ in range(3))
    seen: dict[str, list[str]] = {"calls": [], "status": []}

    def slow_cancel(batch, root_id):
        seen["calls"].append(root_id)
        seen["status"].append(agent.subagents.load(root_id).status)
        assert {item.report["run_id"] for item in batch.stops} == {root_id}
        entered.set()
        try:
            release.wait(timeout=10.0)
        finally:
            finished.set()
        return {"run_id": root_id, "status": "CANCELLED"}

    return slow_cancel, SimpleNamespace(entered=entered, release=release, finished=finished, seen=seen)


def test_interactive_stop_freezes_before_ack_and_does_not_wait_for_cleanup(
    tmp_path, monkeypatch
) -> None:
    """接纳回执不等待清理：清理被测试扣住（release 未放行）时回执已经返回，且状态在回执前就冻结为 CANCELLED。

    不用墙钟（"回执耗时 < 0.5 秒"在满载下会因准备阶段落盘变慢而误报）；Event 的等待上限只是防挂起的安全网，
    判定全部来自结构化事实：finished 未置位、release 未放行、状态已冻结、清理线程看到的状态、去重回执。
    """
    agent, scope, child = _bound_agent_tree(tmp_path)
    slow_cancel, cleanup = _blocked_cleanup(agent)
    monkeypatch.setattr(
        "agent_py_agent.agent.conversation.agent_control.cleanup_subagent_tree",
        slow_cancel,
    )

    accepted = enqueue_agent_stop(
        agent,
        scope=scope,
        run_id=child.id,
        operation_id="agent-stop-fast-1",
    )
    # 回执时清理仍被扣住：若接纳等待了清理，这里 finished 已置位（清理只能在 release 超时后结束）。
    assert accepted["status"] == "accepted"
    assert not cleanup.release.is_set() and not cleanup.finished.is_set()
    assert agent.subagents.load(child.id).status == "CANCELLED"
    assert cleanup.entered.wait(timeout=10.0)
    assert cleanup.seen["status"] == ["CANCELLED"]

    duplicate = enqueue_agent_stop(
        agent,
        scope=scope,
        run_id=child.id,
        operation_id="agent-stop-fast-2",
    )
    assert duplicate["status"] == "accepted"
    assert duplicate["already_active"] is True
    assert cleanup.seen["calls"] == [child.id] and not cleanup.finished.is_set()
    cleanup.release.set()
    assert cleanup.finished.wait(timeout=10.0)


def test_interactive_stop_eventually_wakes_root_parent(tmp_path) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    root_thread = agent.conversation_store.tasks.thread_for("task-root")
    assert root_thread is not None
    agent.conversation_store.tasks.bind(
        {
            "thread_id": root_thread.thread_id,
            "task_id": child.id,
            "goal": child.goal,
            "status": "active",
            "now": time.time(),
        }
    )

    accepted = enqueue_agent_stop(
        agent,
        scope=scope,
        run_id=child.id,
        operation_id="agent-stop-root-wake",
    )

    deadline = time.monotonic() + 2.0
    signals = []
    while time.monotonic() < deadline:
        signals = agent.conversation_store.wakes.pending(limit=0)
        if agent.subagents.load(child.id).status == "CANCELLED" and signals:
            break
        time.sleep(0.01)

    assert accepted["status"] == "accepted"
    assert agent.subagents.load(child.id).status == "CANCELLED"
    assert len(signals) == 1
    assert signals[0].source_agent_id == child.id
    assert signals[0].metadata["status"] == "CANCELLED"


def test_interactive_stop_reconciles_grandchild_created_inside_inflight_guard(
    tmp_path,
) -> None:
    """独立创建和控制线程交错；停止须覆盖创建事务已经落盘的孙代理。"""
    agent, scope, child = _bound_agent_tree(tmp_path)
    creating, finish_creation, controlling = (threading.Event() for _ in range(3))
    created, results, errors = [], [], []

    def create():
        try:
            with agent.subagents.creation_guard():
                creating.set()
                assert finish_creation.wait(3)
                task = agent.subagents.create_run(
                    goal="模拟在途派工落盘的孙任务", root_id="task-root", parent_id=child.id,
                )
                created.append(agent.subagents.lifecycle.prepare_runner_attempt(task.id))
        except BaseException as exc:
            errors.append(exc)

    def stop():
        controlling.set()
        try:
            results.append(enqueue_agent_stop(
                agent, scope=scope, run_id=child.id, operation_id="agent-stop-late-grandchild",
            ))
        except BaseException as exc:
            errors.append(exc)

    creator = threading.Thread(target=create, daemon=True)
    controller = threading.Thread(target=stop, daemon=True)
    creator.start()
    try:
        assert creating.wait(2)
        controller.start()
        assert controlling.wait(2)
    finally:
        finish_creation.set()
        creator.join(5)
        if controller.ident is not None:
            controller.join(5)
    assert not creator.is_alive() and not controller.is_alive()
    assert not errors
    late_grandchild = created[0]

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if (
            agent.subagents.load(child.id).status == "CANCELLED"
            and agent.subagents.load(late_grandchild.id).status == "CANCELLED"
        ):
            break
        time.sleep(0.01)

    assert results[0]["status"] == "accepted"
    assert agent.subagents.load(child.id).status == "CANCELLED"
    assert agent.subagents.load(late_grandchild.id).status == "CANCELLED"


def test_agent_guidance_rejects_nonterminal_task_without_active_attempt(tmp_path) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    repo = agent.subagents.runtime_db
    agent_run = repo.agent_run_for_run_id(child.id)
    assert agent_run is not None
    attempt = repo.current_attempt(str(agent_run["agent_run_id"]))
    assert attempt is not None
    settled = repo.settle_agent_attempt(
        agent_run_id=str(agent_run["agent_run_id"]),
        attempt_id=str(attempt["attempt_id"]),
    )
    assert settled["settled"] is True

    with pytest.raises(AgentControlError) as exc_info:
        send_agent_guidance(
            agent,
            scope=scope,
            run_id=child.id,
            message="继续检查",
            message_id="agent-steer-no-turn",
        )

    assert exc_info.value.error_code == "AGENT_NOT_RUNNING"
    assert agent.conversation_store.guidance.recent("agent_run", child.id) == []


def test_consumed_guidance_http_replay_does_not_queue_another_attempt(tmp_path) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    accepted = send_agent_guidance(
        agent,
        scope=scope,
        run_id=child.id,
        message="确认收到后继续等待。",
        message_id="agent-steer-consumed-replay",
    )
    entry = agent.conversation_store.guidance.recent("agent_run", child.id)[0]
    turn_id = str(entry.metadata["expected_turn_id"])
    assert agent.conversation_store.guidance.claim_for_turn(
        entry,
        expected_turn_id=turn_id,
        attempt_id=turn_id,
    ) is True
    assert agent.conversation_store.guidance.submissions.mark_submitted(
        turn_id,
        [entry],
        attempt_id=turn_id,
    ) == (entry.guidance_id,)
    assert agent.conversation_store.guidance.acknowledgements.consume_submitted(
        turn_id,
        [entry],
    ) == (entry.guidance_id,)
    repo = agent.subagents.runtime_db
    agent_run = repo.agent_run_for_run_id(child.id)
    assert agent_run is not None
    assert repo.settle_agent_attempt(
        agent_run_id=str(agent_run["agent_run_id"]),
        attempt_id=turn_id,
    )["settled"] is True
    idle = agent.subagents.load(child.id)
    idle.status = "PENDING"
    idle.runner_active_attempt_id = ""
    agent.subagents.save(idle)

    replay = send_agent_guidance(
        agent,
        scope=scope,
        run_id=child.id,
        message="确认收到后继续等待。",
        message_id="agent-steer-consumed-replay",
    )

    assert replay["ok"] is True
    assert replay["replayed"] is True
    assert replay["status"] == "consumed"
    assert replay["guidance_id"] == accepted["guidance_id"]
    assert replay["expected_turn_id"] == turn_id
    assert replay["resume"]["status"] == "replay_consumed"
    assert len(repo.attempts_for_run(str(agent_run["agent_run_id"]))) == 1


@pytest.mark.parametrize("status", ["reserved", "submitted", "consumed", "rejected", "submitted_batch", "consumed_batch"])
def test_guidance_replay_refreshes_receipt_before_reserving_successor(tmp_path, monkeypatch, status):
    """旧 pending 快照与独立消费者交错，重放不能为已接纳消息多预留一轮；投影失败时整笔回滚，重放后只送一次。"""
    import hashlib

    from agent_py_agent.agent.conversation import agent_control
    from agent_py_agent.tests.kept_helpers import kept_paths

    agent, scope, child = _bound_agent_tree(tmp_path)
    args = dict(scope=scope, run_id=child.id, message="确认收到后继续等待。", message_id="racing-replay")
    accepted = send_agent_guidance(agent, **args)
    guidance = agent.conversation_store.guidance
    key = "user-agent-guidance:racing-replay"
    entry = guidance.receipt(key).entry
    turn_id = entry.metadata["expected_turn_id"]
    turn_digest = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
    sub_dir = guidance.storage.guidance_submission_batches_dir / turn_digest
    ack_dir = guidance.storage.guidance_ack_batches_dir / turn_digest
    repo = agent.subagents.runtime_db
    agent_run_id = repo.agent_run_for_run_id(child.id)["agent_run_id"]
    assert repo.settle_agent_attempt(agent_run_id=agent_run_id, attempt_id=turn_id)["settled"]
    idle = agent.subagents.load(child.id)
    idle.status, idle.runner_active_attempt_id = "PENDING", ""
    agent.subagents.save(idle)
    prior_read, changed = threading.Event(), threading.Event()
    errors, starts = [], []
    outcome = status.removesuffix("_batch")
    expected_status = {
        "submitted_batch": "reserved",
        "consumed_batch": "submitted",
    }.get(status, outcome)

    def consume():
        try:
            assert prior_read.wait(3)
            if outcome == "rejected":
                guidance.mark_status(key, "rejected")
            else:
                assert guidance.claim_for_turn(entry, expected_turn_id=turn_id, attempt_id=turn_id)
                if status == "submitted_batch":
                    with monkeypatch.context() as patch:
                        patch.setattr(guidance.submissions, "apply_locked", fail_projection)
                        with pytest.raises(OSError, match="projection fault"):
                            guidance.submissions.mark_submitted(turn_id, [entry], attempt_id=turn_id)
                elif outcome in {"submitted", "consumed"}:
                    guidance.submissions.mark_submitted(turn_id, [entry], attempt_id=turn_id)
                if status == "consumed_batch":
                    with monkeypatch.context() as patch:
                        patch.setattr(guidance.acknowledgements, "_apply_locked", fail_projection)
                        with pytest.raises(OSError, match="projection fault"):
                            guidance.acknowledgements.consume_submitted(turn_id, [entry])
                elif outcome == "consumed":
                    guidance.acknowledgements.consume_submitted(turn_id, [entry])
        except BaseException as exc:
            errors.append(exc)
        finally:
            changed.set()

    def fail_projection(*args, **kwargs):
        raise OSError("projection fault")

    read = agent_control._read_guidance_receipt

    def pause_after_read(submission):
        prior = read(submission)
        assert prior.status == "pending"
        prior_read.set()
        assert changed.wait(3)
        return prior

    monkeypatch.setattr(agent_control, "_read_guidance_receipt", pause_after_read)
    monkeypatch.setattr(agent_control, "_resume_agent_for_guidance", lambda *a, **kw: starts.append(kw))
    consumer = threading.Thread(target=consume, daemon=True)
    consumer.start()
    try:
        if outcome == "rejected":
            with pytest.raises(AgentControlError) as exc_info:
                send_agent_guidance(agent, **args)
            assert exc_info.value.error_code == "AGENT_GUIDANCE_REJECTED"
        else:
            replay = send_agent_guidance(agent, **args)
            assert replay["status"] == expected_status
            assert replay["guidance_id"] == accepted["guidance_id"]
            assert replay["expected_turn_id"] == turn_id
    finally:
        consumer.join(3)
    assert not consumer.is_alive() and not errors
    assert not starts
    assert len(repo.attempts_for_run(agent_run_id)) == 1
    assert guidance.receipt(key).status == expected_status
    assert guidance.receipt(key).entry.metadata["expected_turn_id"] == turn_id
    if status == "submitted_batch":
        # 投影失败时整笔都没提交（无残留提交批次），恢复后只送达消费一次。
        assert kept_paths(sub_dir, "*.json") == []
        assert kept_paths(ack_dir, "*.json") == []
        monkeypatch.setattr(agent_control, "_read_guidance_receipt", read)
        assert guidance.submissions.mark_submitted(turn_id, [entry], attempt_id=turn_id) == (entry.guidance_id,)
        assert guidance.acknowledgements.consume_submitted(turn_id, [entry]) == (entry.guidance_id,)
        assert len(kept_paths(sub_dir, "*.json")) == 1
        assert len(kept_paths(ack_dir, "*.json")) == 1
        after = send_agent_guidance(agent, **args)
        assert after["status"] == "consumed" and not starts
        assert len(repo.attempts_for_run(agent_run_id)) == 1
    elif status == "consumed_batch":
        # 投影失败时整笔确认都没提交（无确认批次、未标 delivered），恢复后只消费一次。
        assert len(kept_paths(sub_dir, "*.json")) == 1
        assert kept_paths(ack_dir, "*.json") == []
        assert guidance.ledger.delivered_at(entry.guidance_id) == 0.0
        monkeypatch.setattr(agent_control, "_read_guidance_receipt", read)
        assert guidance.acknowledgements.consume_submitted(turn_id, [entry]) == (entry.guidance_id,)
        assert len(kept_paths(sub_dir, "*.json")) == 1
        assert len(kept_paths(ack_dir, "*.json")) == 1
        after = send_agent_guidance(agent, **args)
        assert after["status"] == "consumed" and not starts
        assert len(repo.attempts_for_run(agent_run_id)) == 1


# LLM: 使用真实临时 DB/邮箱建立已结束原轮中的 pending 消息，不预留后继；后续故障只注入正式写入边界。
# 函数用途: 为消息重放测试提供一个确实需要恢复的空闲代理及其原始回执。
def _idle_guidance_replay_state(tmp_path):
    agent, scope, child = _bound_agent_tree(tmp_path)
    args = dict(agent=agent, scope=scope, run_id=child.id, message="继续检查剩余工作。", message_id="idle-replay")
    send_agent_guidance(**args)
    guidance, repo = agent.conversation_store.guidance, agent.subagents.runtime_db
    key = "user-agent-guidance:idle-replay"
    entry = guidance.receipt(key).entry
    agent_run_id = repo.agent_run_for_run_id(child.id)["agent_run_id"]
    assert repo.settle_agent_attempt(agent_run_id=agent_run_id, attempt_id=entry.metadata["expected_turn_id"])["settled"]
    current = agent.subagents.load(child.id)
    current.status, current.runner_active_attempt_id = "PENDING", ""
    agent.subagents.save(current)
    return SimpleNamespace(agent=agent, child=child, args=args, guidance=guidance, repo=repo,
                           key=key, entry=entry, agent_run_id=agent_run_id)


@pytest.mark.parametrize("fault", ["receipt", "index"])
def test_guidance_replay_reuses_committed_successor_after_write_failure(tmp_path, monkeypatch, fault):
    from agent_py_agent.agent.conversation import agent_control

    state = _idle_guidance_replay_state(tmp_path)
    starts = []
    monkeypatch.setattr(agent_control, "_resume_agent_for_guidance", lambda *a, **kw: starts.append(kw) or {"status": "started"})
    target = state.guidance.recovery._rebinding if fault == "receipt" else state.guidance.ledger
    method = "write_rebound_locked" if fault == "receipt" else "ensure_turn_index"
    original = getattr(target, method)

    def fail_new_binding(receipt, **kwargs):
        if fault == "receipt" or receipt.entry.metadata["expected_turn_id"] != state.entry.metadata["expected_turn_id"]:
            raise OSError("rebind write fault")
        return original(receipt, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(target, method, fail_new_binding)
        with pytest.raises(AgentControlError, match="处理轮暂未启动"):
            send_agent_guidance(**state.args)
    assert not starts
    pending = state.repo.current_attempt(state.agent_run_id)
    assert pending["status"] == "pending"
    assert len(state.repo.attempts_for_run(state.agent_run_id)) == 2
    replay = send_agent_guidance(**state.args)
    assert replay["status"] == "pending"
    assert replay["guidance_id"] == state.entry.guidance_id
    assert replay["expected_turn_id"] == pending["attempt_id"]
    assert len(state.repo.attempts_for_run(state.agent_run_id)) == 2
    assert starts == [{"expected_attempt_id": pending["attempt_id"]}]


@pytest.mark.parametrize("candidate", ["a-new-turn", "z-new-turn"])
def test_guidance_replay_locks_both_turns_in_order_and_rebinds_only_one_message(tmp_path, monkeypatch, candidate):
    from agent_py_agent.agent.conversation import agent_control

    state = _idle_guidance_replay_state(tmp_path)
    original = state.guidance.ledger.turn_guard
    locks = []
    request = {**state.entry.to_dict(), "message": "另一条独立消息"}
    other = state.guidance.append_once(request, dedupe_key="other-guidance")

    @contextmanager
    def observe(turn_id):
        locks.append(turn_id)
        with original(turn_id):
            yield

    monkeypatch.setattr(state.guidance.ledger, "turn_guard", observe)
    monkeypatch.setattr(agent_control, "new_id", lambda kind: candidate)
    monkeypatch.setattr(agent_control, "_resume_agent_for_guidance", lambda *a, **kw: {"status": "started"})
    replay = send_agent_guidance(**state.args)
    old = state.entry.metadata["expected_turn_id"]
    assert locks == sorted([old, candidate])
    assert replay["expected_turn_id"] == candidate
    assert state.guidance.receipt("other-guidance").entry.metadata["expected_turn_id"] == old
    assert state.guidance.receipt("other-guidance").entry.guidance_id == other.guidance_id
    assert state.repo.current_attempt(state.agent_run_id)["attempt_id"] == candidate


def test_consumer_cannot_claim_old_message_during_successor_reservation(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import agent_control

    state = _idle_guidance_replay_state(tmp_path)
    reserving, attempted, release = (threading.Event() for _ in range(3))
    errors, claimed, replies, lock_states = [], [], [], []
    queue = state.repo.queue_pending_attempt
    guard = state.guidance.ledger.receipt_guard

    def slow_reserve(*args, **kwargs):
        reserving.set()
        assert release.wait(4)
        return queue(*args, **kwargs)

    @contextmanager
    def observed_guard(path, *, blocking=True):
        if threading.current_thread().name == "late-guidance-consumer":
            try:
                with guard(path, blocking=False):
                    lock_states.append(False)
            except BlockingIOError:
                lock_states.append(True)
            attempted.set()
        with guard(path, blocking=blocking):
            yield

    def replay():
        try:
            replies.append(send_agent_guidance(**state.args))
        except BaseException as exc:
            errors.append(exc)

    def consume():
        try:
            old = state.entry.metadata["expected_turn_id"]
            claimed.append(state.guidance.claim_for_turn(state.entry, expected_turn_id=old, attempt_id=old))
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(state.agent.subagents.runtime_db, "queue_pending_attempt", slow_reserve)
    monkeypatch.setattr(state.guidance.ledger, "receipt_guard", observed_guard)
    monkeypatch.setattr(agent_control, "_resume_agent_for_guidance", lambda *a, **kw: {"status": "started"})
    controller = threading.Thread(target=replay, daemon=True)
    consumer = threading.Thread(target=consume, daemon=True, name="late-guidance-consumer")
    controller.start()
    try:
        assert reserving.wait(3)
        consumer.start()
        assert attempted.wait(3)
        assert lock_states == [True]
    finally:
        release.set()
        controller.join(4)
        if consumer.ident is not None:
            consumer.join(4)
    assert not errors and not controller.is_alive() and not consumer.is_alive()
    assert claimed == [False]
    assert replies[0]["expected_turn_id"] != state.entry.metadata["expected_turn_id"]
    assert len(state.repo.attempts_for_run(state.agent_run_id)) == 2


def test_agent_guidance_wakes_waiting_parent_on_same_run_once(
    tmp_path,
    monkeypatch,
) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    grandchild, agent_run = _park_child_waiting_for_grandchild(agent, child)
    repo = agent.subagents.runtime_db
    starts: list[str] = []

    def fake_auto_start(_agent, tasks, _request_params, *, expected_attempt_ids):
        target = tasks[0]
        assert expected_attempt_ids[target.id]
        starts.append(target.id)
        refreshed = agent.subagents.load(target.id)
        attrs = dict(refreshed.attributes or {})
        attrs["background_start"] = {
            "launch_id": "launch-user-guidance",
            "status": "launching",
            "updated_at": time.time(),
        }
        refreshed.attributes = attrs
        agent.subagents.save(refreshed)
        return {
            "status": "started",
            "run_ids": [target.id],
            "launch_id": "launch-user-guidance",
        }

    monkeypatch.setattr(
        "agent_py_agent.agent.agent_core.orchestration.background.dispatch.auto_start_tasks",
        fake_auto_start,
    )

    accepted = send_agent_guidance(
        agent,
        scope=scope,
        run_id=child.id,
        message="先回复我这条插话，再继续等待孩子。",
        message_id="agent-steer-waiting-parent",
    )
    replay = send_agent_guidance(
        agent,
        scope=scope,
        run_id=child.id,
        message="先回复我这条插话，再继续等待孩子。",
        message_id="agent-steer-waiting-parent",
    )

    successor = repo.current_attempt(str(agent_run["agent_run_id"]))
    assert successor is not None
    assert successor["attempt_generation"] == 2
    assert successor["status"] == "pending"
    assert accepted["expected_turn_id"] == successor["attempt_id"]
    assert accepted["guidance_id"] == replay["guidance_id"]
    assert accepted["resume"]["status"] == "started"
    assert replay["resume"]["status"] == "already_starting"
    assert starts == [child.id]
    assert parent_wait_blocks_dispatch(agent.subagents.load(child.id)) is False
    assert agent.subagents.load(grandchild.id).status == "PLANNING"
    entries = agent.conversation_store.guidance.recent("agent_run", child.id)
    assert len(entries) == 1
    assert entries[0].metadata["expected_turn_id"] == successor["attempt_id"]


def test_guidance_launch_does_not_hold_child_creation_guard(tmp_path, monkeypatch):
    agent, scope, child = _bound_agent_tree(tmp_path)
    _park_child_waiting_for_grandchild(agent, child)

    def fake_auto_start(_agent, tasks, _params, *, expected_attempt_ids):
        entered = threading.Event()

        def another_child_transaction():
            with agent.subagents.creation_guard():
                entered.set()

        thread = threading.Thread(target=another_child_transaction, daemon=True)
        thread.start()
        thread.join(2)
        assert entered.is_set(), "宿主启动不得占用子代理树协调锁"
        return {"status": "started", "run_ids": [tasks[0].id]}

    monkeypatch.setattr(
        "agent_py_agent.agent.agent_core.orchestration.background.dispatch.auto_start_tasks",
        fake_auto_start,
    )
    result = send_agent_guidance(
        agent, scope=scope, run_id=child.id, message="继续当前任务", message_id="launch-outside-guard",
    )
    assert result["resume"]["status"] == "started"


def test_guidance_waits_for_control_then_rejects_terminal_without_reservation(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import agent_control

    agent, scope, child = _bound_agent_tree(tmp_path)
    _grandchild, agent_run = _park_child_waiting_for_grandchild(agent, child)
    repo = agent.subagents.runtime_db
    before = len(repo.attempts_for_run(str(agent_run["agent_run_id"])))
    errors = []
    acquiring, reloading, finished = (threading.Event() for _ in range(3))
    original_guard = agent.subagents.creation_guard
    original_reload = agent_control._reload_guidance_task

    @contextmanager
    def observed_guard():
        if threading.current_thread().name == "waiting-guidance":
            acquiring.set()
        with original_guard():
            yield

    def observed_reload(*args):
        reloading.set()
        return original_reload(*args)

    monkeypatch.setattr(agent.subagents, "creation_guard", observed_guard)
    monkeypatch.setattr(agent_control, "_reload_guidance_task", observed_reload)

    def send():
        try:
            send_agent_guidance(
                agent, scope=scope, run_id=child.id, message="继续当前任务", message_id="stale-guidance",
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    with agent.subagents.creation_guard():
        thread = threading.Thread(target=send, daemon=True, name="waiting-guidance")
        thread.start()
        assert acquiring.wait(2)
        assert not reloading.is_set()
        assert not finished.is_set()
        current = agent.subagents.load(child.id)
        current.status = "CANCELLED"
        agent.subagents.save(current)
    thread.join(5)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], AgentControlError)
    assert errors[0].error_code == "AGENT_ALREADY_TERMINAL"
    assert len(repo.attempts_for_run(str(agent_run["agent_run_id"]))) == before
    assert agent.conversation_store.guidance.recent("agent_run", child.id) == []


# LLM: 断言本意不变——两条补充消息同时打到一个等待中的父代理，只能启动一个 runner。原来用 Barrier + sleep(0.05) 制造重叠，
#   并用 2 秒 join 收尾，满载下 send_agent_guidance 本身就要 1 秒以上，join 超时后响应数就少了。现在改成两阶段编排：
#   第一条消息的 auto_start 被 Event 卡住，等第二条消息确实发出后再放行，重叠不再依赖时间；等待都给足余量，只用来防挂死。
# 函数用途: 验证并发补充消息只启动一个 runner，两条消息都得到回执。
def test_concurrent_waiting_parent_guidance_starts_one_runner(
    tmp_path,
    monkeypatch,
) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    _park_child_waiting_for_grandchild(agent, child)
    starts: list[str] = []
    first_start_entered = threading.Event()
    release_first_start = threading.Event()

    def fake_auto_start(_agent, tasks, _request_params, *, expected_attempt_ids):
        target = tasks[0]
        assert expected_attempt_ids[target.id]
        starts.append(target.id)
        if len(starts) == 1:
            # 卡住第一次启动，直到第二条消息已经发出：两条消息一定在同一次启动窗口里相遇。
            first_start_entered.set()
            release_first_start.wait(timeout=30.0)
        refreshed = agent.subagents.load(target.id)
        attrs = dict(refreshed.attributes or {})
        attrs["background_start"] = {
            "launch_id": "launch-concurrent-guidance",
            "status": "launching",
            "updated_at": time.time(),
        }
        refreshed.attributes = attrs
        agent.subagents.save(refreshed)
        return {
            "status": "started",
            "run_ids": [target.id],
            "launch_id": "launch-concurrent-guidance",
        }

    monkeypatch.setattr(
        "agent_py_agent.agent.agent_core.orchestration.background.dispatch.auto_start_tasks",
        fake_auto_start,
    )
    responses: list[dict[str, object]] = []
    failures: list[BaseException] = []

    def send(index: int) -> None:
        try:
            responses.append(
                send_agent_guidance(
                    agent,
                    scope=scope,
                    run_id=child.id,
                    message=f"并发补充 {index}",
                    message_id=f"agent-steer-concurrent-{index}",
                )
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    # 观察同一 run 的准入门：第二条消息一到门口就发信号，测试据此确认两条消息在同一次启动窗口里相遇，再放行第一次启动。
    original_admission = agent_control_module._agent_guidance_admission
    admissions: list[str] = []
    second_arrived = threading.Event()

    @contextmanager
    def observed_admission(owner_id: str, task_id: str):
        admissions.append(task_id)
        if len(admissions) == 2:
            second_arrived.set()
        with original_admission(owner_id, task_id):
            yield

    monkeypatch.setattr(agent_control_module, "_agent_guidance_admission", observed_admission)

    workers = [threading.Thread(target=send, args=(index,)) for index in range(2)]
    try:
        workers[0].start()
        assert first_start_entered.wait(timeout=30.0), "第一条补充消息没有走到启动 runner"
        # 第一次启动还卡在窗口里时发出第二条：它必须排在同一 run 的准入之后，不能再起第二个 runner。
        workers[1].start()
        assert second_arrived.wait(timeout=30.0), "第二条补充消息没有到达准入门"
    finally:
        release_first_start.set()
    for worker in workers:
        worker.join(timeout=60.0)
    assert not any(worker.is_alive() for worker in workers), "并发补充消息在 60 秒内没有收尾"

    assert failures == []
    assert len(responses) == 2
    assert starts == [child.id]
    assert len(agent.conversation_store.guidance.recent("agent_run", child.id)) == 2


def test_waiting_parent_guidance_retries_launch_without_duplicate_message(
    tmp_path,
    monkeypatch,
) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    _park_child_waiting_for_grandchild(agent, child)
    starts = 0

    def flaky_auto_start(_agent, tasks, _request_params, *, expected_attempt_ids):
        nonlocal starts
        starts += 1
        if starts == 1:
            return {"status": "failed", "run_ids": [tasks[0].id]}
        return {
            "status": "started",
            "run_ids": [tasks[0].id],
            "launch_id": "launch-retried-guidance",
        }

    monkeypatch.setattr(
        "agent_py_agent.agent.agent_core.orchestration.background.dispatch.auto_start_tasks",
        flaky_auto_start,
    )
    with pytest.raises(AgentControlError) as first_error:
        send_agent_guidance(
            agent,
            scope=scope,
            run_id=child.id,
            message="这条消息必须保留并重试启动。",
            message_id="agent-steer-retry-launch",
        )
    assert first_error.value.error_code == "AGENT_RESUME_UNAVAILABLE"
    assert len(agent.conversation_store.guidance.recent("agent_run", child.id)) == 1

    accepted = send_agent_guidance(
        agent,
        scope=scope,
        run_id=child.id,
        message="这条消息必须保留并重试启动。",
        message_id="agent-steer-retry-launch",
    )

    assert accepted["resume"]["status"] == "started"
    assert starts == 2
    assert len(agent.conversation_store.guidance.recent("agent_run", child.id)) == 1


def test_agent_guidance_rejects_runtime_attempt_before_task_projection_commits(tmp_path) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    projected = agent.subagents.load(child.id)
    projected.runner_active_attempt_id = ""
    agent.subagents.save(projected)

    with pytest.raises(AgentControlError) as exc_info:
        send_agent_guidance(
            agent,
            scope=scope,
            run_id=child.id,
            message="恢复临界区不要误绑",
            message_id="agent-steer-transition",
        )

    assert exc_info.value.error_code == "AGENT_NOT_RUNNING"
    assert agent.conversation_store.guidance.recent("agent_run", child.id) == []


def test_agent_control_rejects_run_outside_conversation_root(tmp_path) -> None:
    agent, scope, _child = _bound_agent_tree(tmp_path)
    outside = agent.subagents.create_run(
        goal="其它任务",
        root_id="task-other",
        parent_id="task-other",
    )

    with pytest.raises(AgentControlError) as exc_info:
        read_agent_view(agent, scope=scope, run_id=outside.id)
    assert exc_info.value.status == 403
    assert exc_info.value.error_code == "AGENT_OUTSIDE_CONVERSATION"


def test_thin_client_agent_requests_keep_local_conversation_identity() -> None:
    client = object.__new__(GatewayChatClientAgent)
    calls: list[tuple[str, dict[str, object], float]] = []

    def post(path: str, payload: dict[str, object], *, timeout: float):
        calls.append((path, payload, timeout))
        return 200, {"ok": True}

    client.post_gateway_json = post
    client.request_background_notices("session-a", after=0.0)
    client.request_agent_view("session-a", run_id="child-a")
    client.request_agent_guidance(
        "session-a",
        run_id="child-a",
        message="继续",
        message_id="agent-steer-1",
    )
    request = _child_approval_request("child-a")
    client.request_agent_permission(
        "session-a",
        run_id="child-a",
        request=request.to_dict(),
        decision=ToolApprovalDecision(
            request.permission_id,
            "approved",
        ).to_dict(),
    )
    client.request_agent_stop(
        "session-a",
        run_id="child-a",
        operation_id="agent-stop-1",
    )

    assert [path for path, _payload, _timeout in calls] == [
        "/client/notices",
        "/client/agent-view",
        "/client/agent-guidance",
        "/client/agent-permission",
        "/client/agent-stop",
    ]
    assert all(payload["user_id"] == "local-agent" for _path, payload, _ in calls)
    assert all(payload["channel"] == "chat" for _path, payload, _ in calls)
    assert all(payload["conversation_id"] == "session-a" for _path, payload, _ in calls)
    assert calls[0][1]["client_capabilities"] == {"tool_approval": True, "foreground_messages": True, "foreground_transcript": True, "display_checkpoints": True}
    assert calls[-1][2] == 10.0


@pytest.mark.parametrize("parent_projection", [False, True])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("decision_kind", ["approved", "denied"])
def test_owner_tui_decision_resumes_exact_child_approval(tmp_path, parent_projection, nested, decision_kind) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    parent_thread_id = agent.conversation_store.tasks.load(child.root_id).thread_id
    if nested:
        parent_thread_id = child.agent_thread_id
        child = agent.subagents.create_run(goal="完成下一层子任务", root_id=child.root_id, parent_id=child.id)
        child = agent.subagents.lifecycle.prepare_runner_attempt(child.id)
    if parent_projection:
        from agent_py_agent.agent.agent_core.orchestration.lifecycle import (
            _bind_tasks_to_conversation,
        )

        child.attributes["conversation_thread_id"] = parent_thread_id
        agent.subagents.save(child)
        assert _bind_tasks_to_conversation(agent, [child]) == []
    request = _child_approval_request(child.id)
    initial = read_gateway_client_notices(
        agent,
        scope=scope,
        after=0.0,
        interactive_approvals=True,
    )
    assert initial["agent_permission_requests"] == []
    sink = BackgroundTranscriptSink(
        agent,
        thread_id=child.agent_thread_id,
        task_id=child.id,
        request_id="child-approval-transcript",
        event_writer=lambda *_args, **_kwargs: None,
    )
    sink.approval_interactive = True
    result: dict[str, object] = {}

    def wait() -> None:
        result.update(sink.request_permission(request.to_dict()))

    thread = threading.Thread(target=wait)
    thread.start()
    pending: list[dict[str, object]] = []
    deadline = time.monotonic() + 1.0
    while not pending and time.monotonic() < deadline:
        pending = list_pending_agent_tool_approvals(
            agent,
            root_task_id=child.root_id,
        )
        if not pending:
            time.sleep(0.01)
    assert [row["run_id"] for row in pending] == [child.id]
    noninteractive = read_gateway_client_notices(
        agent,
        scope=scope,
        after=0.0,
    )
    assert noninteractive["agent_permission_requests"] == []
    projected = read_gateway_client_notices(
        agent,
        scope=scope,
        after=0.0,
        interactive_approvals=True,
    )
    assert projected["agent_permission_requests"][0]["request"] == request.to_dict()
    decision = ToolApprovalDecision(
        request.permission_id,
        decision_kind,
        "只执行这一次",
    )
    written = resolve_agent_permission(
        agent,
        scope=scope,
        run_id=child.id,
        request=request.to_dict(),
        decision=decision.to_dict(),
    )
    thread.join(timeout=1.0)

    assert not thread.is_alive()
    assert written["ok"] is True
    assert result["decision"] == decision_kind
    assert result["feedback"] == "只执行这一次"
    assert list_pending_agent_tool_approvals(
        agent,
        root_task_id=child.root_id,
    ) == []


def test_child_approval_without_interactive_consumer_fails_closed(tmp_path) -> None:
    from agent_py_agent.agent.contracts.tool_approval import ToolApprovalWaitOptions

    agent, _scope, child = _bound_agent_tree(tmp_path)
    request = _child_approval_request(child.id, "attempt-no-consumer")
    handle = publish_agent_tool_approval(
        agent,
        run_id=child.id,
        thread_id=child.agent_thread_id,
        request_value=request,
    )

    decision = wait_for_agent_tool_approval(
        handle,
        options=ToolApprovalWaitOptions(poll_seconds=0.01, discovery_seconds=0.01, consumer_lease_seconds=0.01),
    )

    assert decision.decision == "unavailable"
    assert list_pending_agent_tool_approvals(
        agent,
        root_task_id=child.root_id,
    ) == []


def test_child_session_approval_reuses_same_sink_and_args(tmp_path) -> None:
    agent, scope, child = _bound_agent_tree(tmp_path)
    read_gateway_client_notices(
        agent,
        scope=scope,
        after=0.0,
        interactive_approvals=True,
    )
    sink = BackgroundTranscriptSink(
        agent,
        thread_id=child.agent_thread_id,
        task_id=child.id,
        request_id="child-session-approval",
        event_writer=lambda *_args, **_kwargs: None,
    )
    sink.approval_interactive = True
    first = _child_approval_request(child.id, "attempt-session-first")
    first_result: dict[str, object] = {}
    thread = threading.Thread(
        target=lambda: first_result.update(sink.request_permission(first.to_dict()))
    )
    thread.start()
    pending: list[dict[str, object]] = []
    deadline = time.monotonic() + 1.0
    while not pending and time.monotonic() < deadline:
        pending = list_pending_agent_tool_approvals(
            agent,
            root_task_id=child.root_id,
        )
        if not pending:
            time.sleep(0.01)
    assert pending

    resolve_agent_permission(
        agent,
        scope=scope,
        run_id=child.id,
        request=first.to_dict(),
        decision=ToolApprovalDecision(
            first.permission_id,
            "approved_session",
        ).to_dict(),
    )
    thread.join(timeout=1.0)
    second = _child_approval_request(child.id, "attempt-session-second")
    second_result = sink.request_permission(second.to_dict())

    assert not thread.is_alive()
    assert first_result["decision"] == "approved_session"
    assert second_result["decision"] == "approved"
    assert list_pending_agent_tool_approvals(
        agent,
        root_task_id=child.root_id,
    ) == []
