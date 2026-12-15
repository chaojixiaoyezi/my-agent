from __future__ import annotations

# 模块用途: 风暴收尾后 owner 退场时，只关闭该 owner 权威 runtime.db 在跨线程停放栈里的连接；
#   Feishu owner、local/main 与受管实例走同一退场工位，其它 owner 的停放连接不受影响。
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention as retire
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.tests.test_m1_post_storm_quiet_r3 import _finish
from agent_py_agent.tests.test_t4_r1_parking_review import (  # noqa: F401 - _drain_parked 是自动夹具
    _drain_parked,
    _parked,
    _seed,
    _use,
)


def _runtime_agent(home):
    paths = SimpleNamespace(owner_home_dir=home)
    manager = SimpleNamespace(home_paths=paths, runtime_db=SimpleNamespace(db_path=runtime_db_path(home)))
    return SimpleNamespace(home_paths=paths, subagents=manager)


def _parked_home(home):
    home.mkdir(parents=True)
    path = runtime_db_path(home)
    _seed(path)
    assert _use(path) == 0 and len(_parked(path)) == 1
    return path


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic", "local/managed"])
def test_retired_owner_closes_only_its_parked_runtime_db(tmp_path, owner):
    path = _parked_home(tmp_path / owner)
    other = _parked_home(tmp_path / "other")
    _finish(_runtime_agent(tmp_path / owner), time.monotonic(), managed=owner == "local/managed")
    assert _parked(path) == [] and len(_parked(other)) == 1
    # 下次需要时按原路径重开并重新停放。
    assert _use(path) == 0 and len(_parked(path)) == 1


@pytest.mark.parametrize("reason", ["manager", "path", "relative"])
def test_foreign_or_unbound_runtime_db_is_not_retired(tmp_path, reason):
    home = tmp_path / "owner"
    path = _parked_home(home)
    agent = _runtime_agent(home)
    if reason == "manager":
        agent.subagents.home_paths = SimpleNamespace(owner_home_dir=home)
    elif reason == "path":
        agent.subagents.runtime_db.db_path = home / "data" / "runtime.db"
    else:
        agent.home_paths.owner_home_dir = agent.subagents.home_paths.owner_home_dir = home.relative_to(tmp_path)
    _finish(agent, time.monotonic())
    assert len(_parked(path)) == 1


def test_runtime_db_retirement_failure_never_skips_close(monkeypatch):
    calls = []

    def failure(*args):
        calls.append(args)
        raise RuntimeError("synthetic runtime retirement unavailable")

    monkeypatch.setattr(retire, "_retire_detached_owner_runtime_db", failure)
    _finish(object(), 0)
    assert len(calls) == 1
