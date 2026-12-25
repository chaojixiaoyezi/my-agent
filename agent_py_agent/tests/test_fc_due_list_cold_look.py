"""到期清单是全体用户共用的一个库：没有别的连接开着它时只能看快照，看的当口有人提交，快照就作废，这时要立刻换平常的连接再看一遍。"""
import contextlib
import sqlite3

import pytest

from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

OWNER = ("feishu", "user", "ou_labsynthetic0001")


def _due(index, at):
    index.publish_due({"provider": OWNER[0], "kind": OWNER[1], "id": OWNER[2]}, at, now=at)


def _tear_every_look(monkeypatch, index, after_look):
    """每一次只读的看都在看完之前被别人的提交打断，和 50 个人同时建监控时一样。"""
    real, torn = index._read_connection, []

    @contextlib.contextmanager
    def torn_look(*, deadline=None):
        with real(deadline=deadline) as conn:
            yield conn
        torn.append(1)
        after_look()
        raise ProjectionReadUnavailableError("snapshot changed", reason="projection_generation_changed", retryable=True)

    monkeypatch.setattr(index, "_read_connection", torn_look)
    return torn


def test_a_torn_look_is_repeated_over_an_ordinary_connection(tmp_path, monkeypatch):
    index = SchedulerDueIndex(tmp_path / "scheduler_due.sqlite3")
    _due(index, 100.0)
    torn = _tear_every_look(monkeypatch, index, lambda: _due(index, 200.0))
    assert index.next_due_at(OWNER) == 200.0  # 答案来自打断它的那次提交之后
    assert torn == [1]


def test_a_damaged_list_is_still_reported(tmp_path, monkeypatch):
    index = SchedulerDueIndex(tmp_path / "scheduler_due.sqlite3")
    _due(index, 100.0)

    @contextlib.contextmanager
    def refused(*, deadline=None):
        raise ProjectionReadUnavailableError("unverified", reason="unverified_read", retryable=False)
        yield

    monkeypatch.setattr(index, "_read_connection", refused)
    with pytest.raises(ProjectionReadUnavailableError):
        index.next_due_at(OWNER)


def test_the_second_look_does_not_hold_up_a_writer(tmp_path, monkeypatch):
    index = SchedulerDueIndex(tmp_path / "scheduler_due.sqlite3")
    _due(index, 100.0)
    _tear_every_look(monkeypatch, index, lambda: None)
    writer = sqlite3.connect(tmp_path / "scheduler_due.sqlite3", isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        assert index.next_due_at(OWNER) == 100.0  # 有人正拿着写锁，照样看得到上一次提交的结果
        writer.execute("ROLLBACK")
    finally:
        writer.close()
