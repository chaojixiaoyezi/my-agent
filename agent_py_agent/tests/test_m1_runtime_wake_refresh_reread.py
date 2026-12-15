"""提交后只读刷新换代：再核同一页，不重放唤醒，也不改变权威扫描。"""
import errno
import logging
import threading
import time

import pytest

from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.owner_wake_discovery import discover_wake_pending_owner_page
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.gateway_loops import _OwnerWakeHints
from agent_py_agent.tests.test_s2w4_due_wakeup import context_for
from agent_py_agent.tests.test_wave_k_wake_notifications import _OWNERS, _sources


def _wait_for_refresh(hints, owner):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        with hints._due_work_lock:
            if owner not in hints._runtime_notices and hints._runtime_notice_inflight is None:
                return
        hints._closed_event.wait(0.005)
    pytest.fail("唤醒通知工位未归还")


@pytest.mark.parametrize("owner", _OWNERS, ids=["tui", "feishu"])
@pytest.mark.parametrize("failures", [1, 2], ids=["reread", "backstop"])
def test_committed_wake_runs_once_after_generation_changes(tmp_path, monkeypatch, caplog, owner, failures):
    root = tmp_path / "home"
    provider, kind, identity = owner
    agent = SimpleAgent(AgentConfig(
        model_backend="echo", enable_tools=False, enable_plugins=False, my_agent_home=str(root),
        my_agent_owner_provider=provider, my_agent_owner_kind=kind, my_agent_owner_id=identity,
    ), tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": identity, "channel": "chat" if provider == "local" else provider,
        "channel_conversation_id": "fixture", "channel_user_id": identity, "owner_id": agent.home_paths.owner_id,
    })
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "sleep-root", "status": "active"})
    repo = agent.subagents.runtime_db
    context, _, _ = context_for(root, owner_maintenance_scan_interval_seconds=60)
    hints = _OwnerWakeHints(context)
    read = RuntimeRepository.runtime_wake_page
    generation = readonly_sqlite._read_wal_generation
    reads, reasons = [], []

    def changed(path):
        if path == repo.db_path and threading.current_thread() is hints._runtime_work_thread and len(reasons) < failures:
            raise BlockingIOError(errno.EAGAIN, "synthetic writer change")
        return generation(path)

    def observe(reader, *, cursor, deadline):
        assert reader.read_only and reader.existing_only
        reads.append((cursor, deadline))
        try:
            return read(reader, cursor=cursor, deadline=deadline)
        except ProjectionReadUnavailableError as exc:
            reasons.append(exc.reason)
            raise

    due = time.time() - 1
    hints.start()
    try:
        with monkeypatch.context() as fault, caplog.at_level(logging.WARNING):
            fault.setattr(readonly_sqlite, "_read_wal_generation", changed)
            fault.setattr(RuntimeRepository, "runtime_wake_page", observe)
            row = repo.upsert_wake(root_task_id="sleep-root", root_thread_id=thread.thread_id, next_due_at=due)
            _wait_for_refresh(hints, owner)
        assert len(reads) == 2 and reads[0] == reads[1]
        assert reasons == ["projection_generation_changed"] * failures
        assert hints._hint_failures == failures - 1
        assert sum("RUNTIME_WAKE_NOTICE_REFRESH_FAILED" in r.getMessage() for r in caplog.records) == failures - 1
        if failures == 1:
            assert hints.events["runtime_wake"].wait(2)
            assert hints.index.row(owner)["next_wake_at"] == due
        else:
            assert not hints.events["runtime_wake"].is_set()
            assert owner not in hints._runtime_armed
        assert repo.read_runtime_wake(row["wake_id"])["status"] == "pending"
        if provider != "local":
            # 冷 owner 靠原磁盘页登记，主身份在 base 车道，不由发现页返回。
            page = discover_wake_pending_owner_page(root / "owners")
            assert owner in [(o.provider, o.owner_kind, o.owner_id) for o in page.hard_owners]
        scheduler = BackgroundMainAgentScheduler({
            "runtime": BackgroundMainAgentRuntime(agent=agent, store=store), "store": store,
        })
        scheduler._consume_due_wake_queue(now=time.time())
        assert repo.read_runtime_wake(row["wake_id"]) is None
        [signal] = store.wakes.pending()
        assert (signal.thread_id, signal.root_task_id, signal.reason) == (thread.thread_id, "sleep-root", "wake_queue_due")
        scheduler._consume_due_wake_queue(now=time.time() + 301)
        assert [s.wake_signal_id for s in store.wakes.pending()] == [signal.wake_signal_id]
    finally:
        hints.close()


@pytest.mark.parametrize(("reason", "retryable", "budget"), [
    ("projection_generation_changed", False, 0.5),
    ("projection_generation_changed", True, 0.0),
    ("sqlite_read_busy", True, 0.5),
    ("projection_read_deadline", True, 0.5),
    ("projection_file_missing", False, 0.5),
])
def test_other_errors_or_no_budget_do_not_retry(tmp_path, monkeypatch, reason, retryable, budget):
    context, repos = _sources(tmp_path)
    hints = _OwnerWakeHints(context)
    error = ProjectionReadUnavailableError("synthetic", reason=reason, retryable=retryable)
    reads = []

    def failed(reader, *, cursor, deadline):
        reads.append(cursor)
        raise error

    monkeypatch.setattr(RuntimeRepository, "runtime_wake_page", failed)
    try:
        repos[_OWNERS[0]].upsert_wake(root_task_id="root", next_due_at=time.time())
        owner, notice = hints._runtime_notices.popitem()
        hints._runtime_notice_inflight = owner, notice.revision
        with pytest.raises(ProjectionReadUnavailableError) as caught:
            hints._refresh_runtime(owner, notice, True, budget)
        assert caught.value is error
        assert reads == [None] and not hints._runtime_armed
    finally:
        hints.close()


@pytest.mark.parametrize("transition", ["replace", "forget", "close"])
def test_superseded_refresh_never_rereads_or_publishes(tmp_path, monkeypatch, transition):
    context, repos = _sources(tmp_path)
    hints = _OwnerWakeHints(context)
    owner = _OWNERS[1]
    writer = repos[owner]
    calls = []
    due = time.time() + 600

    def invalidate(reader, *, cursor, deadline):
        calls.append(cursor)
        if transition == "replace":
            writer.upsert_wake(root_task_id="root", next_due_at=due + 30)
        elif transition == "forget":
            hints.forget_owner(owner)
        else:
            hints._closed_event.set()
        raise ProjectionReadUnavailableError("synthetic", reason="projection_generation_changed", retryable=True)

    monkeypatch.setattr(RuntimeRepository, "runtime_wake_page", invalidate)
    try:
        writer.upsert_wake(root_task_id="root", next_due_at=due)
        _, notice = hints._runtime_notices.popitem()
        hints._runtime_notice_inflight = owner, notice.revision
        hints._refresh_runtime(owner, notice, True, 0.5)
        assert calls == [None]
        assert hints.index.row(owner) is None and not hints._runtime_armed
        if transition == "replace":
            assert hints._runtime_notices[owner].revision > notice.revision
    finally:
        hints.close()


def test_reread_uses_the_original_cursor_and_budget(tmp_path, monkeypatch):
    context, repos = _sources(tmp_path)
    owner = _OWNERS[0]
    writer = repos[owner]
    due = time.time() + 600
    with writer.transaction() as db:
        db.executemany(
            "INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,retry_after,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)", [(f"id-{i}", f"root-{i}", due - 1, due + 1, due, due) for i in range(256)],
        )
    hints = _OwnerWakeHints(context)
    read = RuntimeRepository.runtime_wake_page
    calls = []

    def change_on_second_page(reader, *, cursor, deadline):
        calls.append((cursor, deadline))
        if len(calls) == 2:
            raise ProjectionReadUnavailableError("synthetic", reason="projection_generation_changed", retryable=True)
        return read(reader, cursor=cursor, deadline=deadline)

    monkeypatch.setattr(RuntimeRepository, "runtime_wake_page", change_on_second_page)
    try:
        writer.upsert_wake(root_task_id="ready", next_due_at=due)
        _, notice = hints._runtime_notices.popitem()
        hints._runtime_notice_inflight = owner, notice.revision
        continuation = hints._refresh_runtime(owner, notice, True, 0.5)
        assert continuation.cursor is not None
        assert hints._refresh_runtime(owner, continuation, True, 0.5) is None
        assert len(calls) == 3 and calls[1] == calls[2] and calls[1][0] is continuation.cursor
        assert hints._runtime_armed[owner] == due
    finally:
        hints.close()
