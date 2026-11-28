"""W4: another scope's in-flight canonical commit no longer blocks capacity, selection or recovery reads."""
from __future__ import annotations

from functools import partial

import pytest

from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndex,
    SubagentRunIndexUnavailable,
)


def _task(run_id: str, root: str, status: str = "RUNNING") -> SubAgentTask:
    return SubAgentTask(id=run_id, goal="work", thought="", plan=[], status=status, root_id=root, parent_id=root)


@pytest.fixture
def index(tmp_path):
    index = SubagentRunIndex(tmp_path)
    index.upsert(_task("run-a1", "root-a"))
    index.upsert(_task("run-b1", "root-b"))
    return index


def test_other_scope_pending_update_does_not_block_capacity_or_selection(index):
    task = _task("run-b1", "root-b")
    task.task_workspace_dir = str(index.workspace)
    task.agent_run_workspace_dir = str(index.workspace / "agents" / task.id)
    index.mark_pending(task.id, task=task)
    assert index.active_counts(("root-a",), "", None) == (2, 1)
    assert index.request_ids(("root-a",), "", None) == ["run-a1"]
    with pytest.raises(SubagentRunIndexUnavailable, match="pending canonical"):
        index.request_ids(("root-b",), "", None)


def test_brand_new_pending_run_is_counted_conservatively_and_blocks_selection(index):
    index.mark_pending("run-new")
    assert index.active_counts(("root-a",), "", None) == (3, 2)
    assert index.active_counts() == (3, 0)
    with pytest.raises(SubagentRunIndexUnavailable, match="pending canonical"):
        index.request_ids(("root-a",), "", None)
    index.upsert(_task("run-new", "root-b"))
    assert index.active_counts(("root-a",), "", None) == (3, 1)
    assert index.request_ids(("root-a",), "", None) == ["run-a1"]


def test_recovery_pages_skip_pending_rows_until_their_commit_lands(index):
    index.mark_pending("run-b1")
    assert index.recovery_ids(limit=10) == (["run-a1"], "")
    index.upsert(_task("run-b1", "root-b"))
    assert index.recovery_ids(limit=10) == (["run-a1", "run-b1"], "")


def test_partial_coverage_still_refuses_every_read(index):
    with index.connect() as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
    for call in (lambda: index.active_counts(("root-a",), "", None),
                 lambda: index.request_ids(("root-a",), "", None),
                 lambda: index.recovery_ids(limit=10)):
        with pytest.raises(SubagentRunIndexUnavailable, match="coverage is partial"):
            call()


def test_request_reads_published_child_after_pending_snapshot(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.subagents.manager import SubAgentManager, request_scope_runs

    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    child = manager.create_run(goal="确定性发布")
    index = manager.persistence.run_index
    index.mark_pending(child.id, task=child)
    monkeypatch.setattr(manager.persistence, "_start_run_index_maintenance", lambda **kw: None)
    observed = Event()
    check = index._require_scope_complete

    def observe(db, scopes, key):
        try:
            return check(db, scopes, key)
        except SubagentRunIndexUnavailable:
            observed.set()
            raise

    def publish():
        assert observed.wait(5)
        index.upsert(child)

    monkeypatch.setattr(index, "_require_scope_complete", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(publish)
        assert [run.id for run in request_scope_runs(manager, (child.id,), "", None)] == [child.id]
        writer.result(timeout=5)


@pytest.mark.parametrize("scope", ["transaction", "creation_guard", "expired", "cancelled", "partial"])
def test_strict_pending_read_respects_lock_deadline_and_cancel(index, monkeypatch, scope):
    from contextlib import ExitStack

    from agent_py_agent.agent.common.cancellation import (
        CancellationToken,
        ToolCancelled,
        bind_cancellation_token,
    )
    from agent_py_agent.agent.concurrency import interrupt
    from agent_py_agent.agent.gateway_parts.io import gateway_request_deadline_scope
    from agent_py_agent.agent.subagents.coordination import subagent_creation_guard
    from agent_py_agent.agent.subagents.manager import read_after_pending_commit

    index.mark_pending("run-a1")
    monkeypatch.setattr(interrupt, "wait_interruptibly", lambda _: pytest.fail("禁止在此边界等待"))
    expected = SubagentRunIndexUnavailable
    with ExitStack() as resources:
        if scope == "transaction":
            resources.enter_context(index.connect(write=True))
        elif scope == "creation_guard":
            resources.enter_context(subagent_creation_guard(index.workspace))
        elif scope == "expired":
            resources.enter_context(gateway_request_deadline_scope(0, http=True))
        elif scope == "cancelled":
            token = CancellationToken()
            token.cancel()
            resources.enter_context(bind_cancellation_token(token))
            expected = ToolCancelled
        else:
            with index.connect(write=True) as db:
                db.execute("UPDATE meta SET value=0 WHERE key='complete'")
        with pytest.raises(expected) as error:
            read_after_pending_commit(partial(index.request_ids, ("root-a",), "", None))
    if expected is SubagentRunIndexUnavailable:
        assert error.value.pending_canonical_commit == (scope != "partial")


def test_retry_uses_original_http_deadline_only_on_owner_thread():
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    from agent_py_agent.agent.concurrency.retry import retry_remaining_seconds
    from agent_py_agent.agent.gateway_parts.io import gateway_request_deadline_scope

    assert retry_remaining_seconds() is None
    with gateway_request_deadline_scope(0, http=True):
        with gateway_request_deadline_scope(10, http=True):
            assert retry_remaining_seconds() == 0
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(copy_context().run, retry_remaining_seconds).result(timeout=5) is None
    assert retry_remaining_seconds() is None
