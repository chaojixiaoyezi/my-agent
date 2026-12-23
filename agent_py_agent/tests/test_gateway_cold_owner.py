"""领取后冷构造、同代合流与重新租用。"""

import gc
import json
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import core, owner_scoped_pool
from agent_py_agent.agent.gateway_parts import request_worker as worker
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.kept_helpers import kept_json, put_kept


class _Resolved(Exception):
    pass


class _OwnerGeneration:
    pass


@pytest.fixture
def request_owner(tmp_path, monkeypatch):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                         gateway_per_user_owner_scoping=True)
    pool = owner_scoped_pool.OwnerScopedAgentPool(config, tmp_path)
    base = SimpleNamespace(config=config, _owner_pool=pool)
    paths = worker.gateway_paths_from_root(tmp_path / "gateway")
    paths.processing.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(worker, "gateway_conversation_scheduler", lambda *_: None)

    def check_pin(agent, path, payload, attempt):
        if agent is not base:
            assert pool.peek(worker._resolve_request_owner_identity(base, payload)) is agent
            assert pool._pins == {id(agent): 1}
        raise _Resolved(agent)

    monkeypatch.setattr(worker, "_stamp_claim_owner_epoch", check_pin)

    def steps(channel="feishu"):
        path = paths.processing / f"{channel}.json"
        claim = worker.GatewayClaim(path, channel, "attempt", 1, "worker")
        payload = dict(id=channel, status="processing", execution_attempt_id="attempt",
                       lease_epoch=1, lease_owner="worker", metadata={"channel": channel},
                       user_id="local-agent" if channel == "local" else "cold")
        put_kept(path, payload)
        return path, worker._process_claimed_gateway_request_path_steps(base, paths, path, "worker", claim=claim)

    return base, pool, steps


def _resolved(steps):
    with pytest.raises(_Resolved) as result:
        next(steps)
    return result.value.args[0]


@pytest.mark.parametrize("channel", ["feishu", "local"])
def test_claim_does_not_queue_behind_other_owner(request_owner, monkeypatch, channel):
    base, pool, steps = request_owner
    entered, release = Event(), Event()

    def build(config, *args, **kwargs):
        if config.my_agent_owner_id == "other":
            entered.set()
            assert release.wait(10)
        return SimpleNamespace(config=config)

    monkeypatch.setattr(core, "SimpleAgent", build)
    slots = owner_scoped_pool._OWNER_CONSTRUCTION_SLOTS
    with ExitStack() as occupied, ThreadPoolExecutor(2) as executor:
        # 原有构造槽只留最后一个给其他 owner，模拟后台预热占满。
        assert slots.acquire(blocking=False)
        while slots.acquire(blocking=False):
            occupied.callback(slots.release)
        slots.release()
        first = executor.submit(pool.get, OwnerIdentity.provider_user("feishu", "other"))
        try:
            assert entered.wait(10)
            resolved = executor.submit(_resolved, steps(channel)[1]).result(timeout=3)
            assert not first.done()
            assert (resolved is base) == (channel == "local")
            assert not pool._pins
        finally:
            release.set()
        first.result()


@pytest.mark.parametrize("superseded", [False, True])
def test_waiter_parks_then_rechecks_claim_and_pins_current_generation(request_owner, monkeypatch, superseded):
    _, pool, steps = request_owner
    owner = OwnerIdentity.provider_user("feishu", "cold")
    entered, release = Event(), Event()

    def build(*args):
        entered.set()
        assert release.wait(10)
        return _OwnerGeneration()

    pool._builder = build
    with ThreadPoolExecutor(2) as executor:
        creator = executor.submit(pool.get, owner)
        try:
            assert entered.wait(10)
            path, request = steps()
            wait = executor.submit(next, request).result(timeout=3)
            assert not wait.ready() and not pool._pins
            if superseded:
                put_kept(path, dict(kept_json(path), lease_epoch=2))
        finally:
            release.set()
        previous = creator.result()
    del creator
    assert wait.ready()
    current = pool.get(owner, force_reload=True)
    assert previous is not current
    evicted = weakref.ref(previous)
    del previous
    if superseded:
        with pytest.raises(StopIteration) as result:
            next(request)
        assert result.value.value is False
    else:
        check_pin = worker._stamp_claim_owner_epoch

        def check_repin(*args):
            gc.collect()
            assert evicted() is None
            return check_pin(*args)

        monkeypatch.setattr(worker, "_stamp_claim_owner_epoch", check_repin)
        assert _resolved(request) is current
    assert not pool._pins and not pool._building


@pytest.mark.parametrize("local", [False, True], ids=["feishu", "local"])
def test_owner_build_opens_only_the_stores_everybody_uses(tmp_path, local):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"))
    if local:
        agent = core.SimpleAgent(config, tmp_path)
    else:
        pool = owner_scoped_pool.OwnerScopedAgentPool(config, tmp_path)
        agent = pool.get(OwnerIdentity.provider_user("feishu", "cold"))
    paths = agent.runtime_path_resolution.paths
    collaboration = paths["collaboration_workspace"] / ".history-index.sqlite3"
    runs = paths["subagent_workspace"] / ".run-index.sqlite3"
    assert agent.subagents.runtime_db.db_path.is_file()
    assert agent.local_store.db_path.is_file()
    assert agent.subagents.collaboration_store is agent.collaboration_store
    assert agent.collaboration_store.list_cases() == []
    assert agent.subagents.list_runs() == []
    assert not collaboration.exists() and not runs.exists()
