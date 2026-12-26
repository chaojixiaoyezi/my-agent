"""一个人的投影此刻读不准，只影响他自己：同批其他空闲的人照常退役。"""
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


# 函数用途: 造一个有正式运行库的空闲用户。
def _candidate(home, owner):
    RuntimeRepository(home / "runtime.db", instance_id="synthetic")
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=home))
    return owner_retention._OwnerIdleObservation(None, owner, owner, agent, agent, 0, 1, False)


# 函数用途: 读不准的人排在第几位都不能让别人陪着留在内存里，恢复后他自己也能退役。
@pytest.mark.parametrize("place", [0, 1, 2])
def test_one_unread_person_does_not_keep_the_others(tmp_path, monkeypatch, caplog, place):
    names = ["甲", "乙", "丙"]
    people = [_candidate(tmp_path / "owners/providers/feishu/users" / name, ("feishu", "user", name)) for name in names]
    broken = people[place].agent.home_paths.owner_home_dir
    readiness = owner_wake_discovery.owner_retirement_readiness

    def read(home, **options):
        if home == broken:
            raise ProjectionReadUnavailableError("读不准", reason="projection_incomplete", operation="read")
        return readiness(home, **options)

    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", read)
    kept = OrderedDict()
    released, _, _ = owner_retention._verify_owner_retirement(list(people), kept)

    assert released == [item for index, item in enumerate(people) if index != place]
    assert not kept
    assert "reason=projection_incomplete" in caplog.text

    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", readiness)
    assert owner_retention._verify_owner_retirement([people[place]], kept)[0] == [people[place]]
