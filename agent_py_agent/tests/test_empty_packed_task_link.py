"""散件只剩零字节时，已结算的任务仍以同户同路径的打包原件为准。"""
import time

import pytest

from agent_py_agent.agent.conversation.task_promotion import _reserve_successor_creation
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_fr_monitor_task_record_pack import (
    CHANNELS,
    GRACE,
    _activate,
    _home,
    _maintain,
    _run,
)


@pytest.mark.parametrize("channel", CHANNELS)
def test_empty_record_keeps_settled_identity(tmp_path, channel):
    env = _home(tmp_path, channel, "workspace")
    _activate(env)
    key = _run(env, 1)
    tasks = env.store.tasks
    path = env.store.storage.task_path(key)
    settled = tasks.load(key)
    _maintain(env, time.time() + GRACE + 60)
    assert not path.exists() and tasks.load(key) == settled
    request = {"task_id": key, "thread_id": env.thread, "status": "active", "goal": "迟到的登记"}
    path.write_bytes(b"")
    assert tasks.load(key) == settled
    assert tasks.list_report(env.thread) == ([settled], [])
    assert path.stat().st_size == 0
    assert _reserve_successor_creation(env.store, request, selection=None) == (settled, False)
    path.write_bytes(b"")
    assert tasks.bind(request) == settled
    assert key not in env.store.threads.require(env.thread).active_task_ids
    path.write_bytes(b"")
    assert tasks.update_goal({"task_id": key, "goal": "补记"}).status == settled.status
    path.write_bytes(b"{")
    with pytest.raises(DataCorruptionError):
        tasks.bind(request)
    assert path.read_bytes() == b"{"
