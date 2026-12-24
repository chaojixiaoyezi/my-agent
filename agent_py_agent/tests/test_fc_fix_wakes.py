"""普通用户的后台完成、定位页和唤醒通知回归。"""
from __future__ import annotations

from agent_py_agent.agent.conversation.process_events import owner_has_pending_process_completions
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore, process_session_store_root
from agent_py_agent.tests.test_process_session_store import _running


def test_owner_sees_completion_created_after_an_empty_read(tmp_path):
    owner = tmp_path / "owner"
    owner.mkdir()
    root = process_session_store_root(owner, owner)
    assert not owner_has_pending_process_completions(owner)
    staging = tmp_path / "ordinary-writer"
    target = {"store_root": str(owner), "thread_id": "thread-a", "task_id": "task-a", "run_id": "run-a"}
    ProcessSessionStore(staging).write(_running("bg-complete", status="exited", finished_at=100000.0,
                                               exit_code=0, completion_target=target))
    root.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(root)  # 模拟另一写者提交；不经过读者这边的进程内状态。
    assert owner_has_pending_process_completions(owner)
