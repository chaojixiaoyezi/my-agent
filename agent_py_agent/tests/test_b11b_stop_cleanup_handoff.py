"""确定性交错验证停止请求的接单和冻结资源的锁外清理。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, current_thread

from agent_py_agent.agent.subagents import cancellation
from agent_py_agent.agent.subagents.services.persistence import projections, service
from agent_py_agent.agent.subagents.task_control import control_task, task_control_record
from agent_py_agent.agent.tooling import process_resource_stop
from agent_py_agent.tests.test_gateway_unpromoted_stop import _publish, _stop
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot
from agent_py_agent.tests.test_task_resource_stop import _write


def test_gateway_starts_frozen_child_cleanup_before_slow_publisher_returns(hot, monkeypatch):
    manager = hot.agent.subagents
    assert _publish(hot)
    child = manager.create_run(
        goal="停止时仍有后台资源", parent_id="task", root_id="task", depth=1, role="worker",
    )
    child_scope = replace(hot.scope, run_id=child.id)
    _write(hot.store, child_scope, "bg-child")
    entered, release, publisher_returned, child_cleanup_started = (Event() for _ in range(4))
    replay_saw_busy, replay_may_finish, terminal_published = (Event() for _ in range(3))
    original_sync = projections.sync_derived_projections
    original_replay = service.replay_pending_projections
    original_watermark = projections._record_published_revision
    original_cleanup = process_resource_stop.cleanup_process_stop

    def stall_publisher(manager, task, *args):
        if task.id == child.id and current_thread().name.startswith("old-publisher"):
            entered.set()
            assert release.wait(15)
        return original_sync(manager, task, *args)

    def observe_cleanup(batch):
        if any(row["session_id"] == "bg-child" for row in batch.receipt.records):
            assert not publisher_returned.is_set()
            child_cleanup_started.set()
        return original_cleanup(batch)

    def pause_replay_after_busy_result(manager, **kwargs):
        report = original_replay(manager, **kwargs)
        busy = kwargs.get("lock_busy") or ()
        if any(key == child.id and revision > child.state_revision + 1 for key, revision in busy):
            replay_saw_busy.set()
            assert replay_may_finish.wait(15)
        return report

    def observe_watermark(workspace, key, revision):
        original_watermark(workspace, key, revision)
        if key == child.id and revision > child.state_revision + 1:
            terminal_published.set()

    def publish_old_state():
        try:
            return manager.mutate(child.id, lambda task: setattr(task, "current_step", "原工作"))
        finally:
            publisher_returned.set()

    monkeypatch.setattr(projections, "sync_derived_projections", stall_publisher)
    monkeypatch.setattr(service, "replay_pending_projections", pause_replay_after_busy_result)
    monkeypatch.setattr(projections, "_record_published_revision", observe_watermark)
    monkeypatch.setattr(process_resource_stop, "cleanup_process_stop", observe_cleanup)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="old-publisher") as publisher,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="gateway-stop") as stopper,
    ):
        published = publisher.submit(publish_old_state)
        try:
            assert entered.wait(5)
            stopped = stopper.submit(_stop, hot)
            assert child_cleanup_started.wait(5)
            result = stopped.result(timeout=5)
            assert result.ok and result.delivery_status == "accepted"
            assert not publisher_returned.is_set()
            current = manager.load(child.id)
            assert current.status == "CANCELLED"
            assert current.attributes["cancel_subagents"]["stop_receipt"]["run_id"] == child.id
            assert hot.store.load("bg-child").record["stop_requested"]
            assert replay_saw_busy.wait(5)
            release.set()
            assert published.result(timeout=5).id == child.id
            replay_may_finish.set()
            assert terminal_published.wait(5)
        finally:
            release.set()
            replay_may_finish.set()


def test_pause_receipt_and_freeze_reach_cleanup_while_publisher_is_busy(hot, monkeypatch):
    manager = hot.agent.subagents
    child = manager.create_run(goal="暂停原执行轮", parent_id="task", root_id="task", depth=1, role="worker")
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    entered, release, cleanup_started = Event(), Event(), Event()
    original_sync = projections.sync_derived_projections
    original_cleanup = cancellation.cleanup_subagent_tree

    def stall_publisher(manager, task, *args):
        if task.id == child.id and current_thread().name.startswith("old-publisher"):
            entered.set()
            assert release.wait(15)
        return original_sync(manager, task, *args)

    def observe_cleanup(batch, run_id):
        if run_id == child.id:
            cleanup_started.set()
        return original_cleanup(batch, run_id)

    monkeypatch.setattr(projections, "sync_derived_projections", stall_publisher)
    monkeypatch.setattr(cancellation, "cleanup_subagent_tree", observe_cleanup)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="old-publisher") as publisher,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="pause") as controller,
    ):
        old_publish = publisher.submit(manager.mutate, child.id, lambda task: setattr(task, "current_step", "原执行"))
        try:
            assert entered.wait(5)
            paused = controller.submit(control_task, hot.agent, child.id, action="pause")
            assert cleanup_started.wait(5)
            receipt = paused.result(timeout=5)
            assert receipt["ok"] and receipt["outcome"] == "applied"
            assert receipt["control_generation"] == 1
            assert not old_publish.done()
            current = manager.load(child.id)
            assert current.status == "PAUSED"
            assert task_control_record(current)["state"] == "applied"
            assert manager.runtime_db.get_attempt(attempt)["status"] == "cancelled"
        finally:
            release.set()
        assert old_publish.result(timeout=5).id == child.id
