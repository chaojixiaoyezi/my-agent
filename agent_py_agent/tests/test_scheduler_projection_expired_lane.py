"""过期的查询不打开库，同拍已有答案也不能把原始读错变成成功。"""

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.common.json_io import LocalIOBudgetExpired
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex, SchedulerDueIndexError
from agent_py_agent.cli import gateway_lane_retry


@pytest.mark.parametrize("shape", ("old_call", "cold", "cached"))
def test_expired_projection_keeps_read_cause_before_owner_lookup(tmp_path, monkeypatch, shape):
    index = object.__new__(SchedulerDueIndex)  # 当前场景始终在打开前失败，不初始化数据库。
    index.path = tmp_path / "unopened.sqlite3"
    owner = {"provider": "local", "kind": "main", "id": "main"}
    if shape == "old_call":
        owner = {"provider": "local", "owner_kind": "main", "owner_id": "main"}
    with step_looks.one_step():
        if shape == "cached":
            key = index.path, ("local", "main", "main")
            step_looks.remember_record(SchedulerDueIndex.owner_due_projection, key, ((1000., 990.),))
        with pytest.raises(SchedulerDueIndexError) as caught:
            index.owner_due_projection(owner, deadline=0.)

    cause = caught.value.__cause__
    assert isinstance(cause, ProjectionReadUnavailableError)
    assert (cause.reason, cause.operation, cause.effect_outcome) == ("projection_read_deadline", "open", "not_started")
    assert isinstance(cause.__cause__, LocalIOBudgetExpired)
    assert list(tmp_path.iterdir()) == []
    monkeypatch.setattr(gateway_lane_retry, "time", SimpleNamespace(monotonic=lambda: 0.))
    lanes = gateway_lane_retry.BackgroundLaneRetry()
    lanes.failed("owner", "held", caught.value, delay=30.)
    state = lanes.snapshot("owner")
    assert list(state) == ["held"] and 0.5 <= state["held"].deadline <= 0.625
