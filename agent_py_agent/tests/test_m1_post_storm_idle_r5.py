"""Cold cancellation admission, foreground handoff and owner-local SQLite retirement."""
import inspect
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.gateway_parts import owner_retention as retirement
from agent_py_agent.agent.gateway_parts.request_worker import _record_active_owner
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.owner_scoped_pool import (
    ActiveOwnerRegistry,
    OwnerScopedAgentPool,
    discovery_record_scope,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as capacity
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_m1_sqlite_churn_session_list_publish import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)
from agent_py_agent.tests.test_scheduler_service import _create


def _identity(i):
    return OwnerIdentity.provider_user("feishu", f"ou_synthetic_{i}")


def _seed(registry, owners):
    page = SimpleNamespace(hard_owners=owners, settling_owners=owners, soft_owners=())
    with discovery_record_scope():
        return wake.record_discovery_page(registry, page)


def _delete(pool, owner):
    agent = pool.get(owner)
    thread = agent.conversation_store.threads.get_or_create({
        "channel": "feishu", "channel_conversation_id": "test", "canonical_user_id": owner.owner_id,
        "channel_user_id": owner.owner_id, "owner_id": agent.home_paths.owner_id,
    })
    repo = agent.scheduler_repository
    job = _create(repo, thread.thread_id, name="test")
    run, = repo.reserve_due_runs(now=1000)
    current = repo.get_job(job["job_id"])
    deleted = repo.delete_job(job["job_id"], expected_version=current["version"], now=1001)
    assert deleted["cancel_pending_run_ids"] == [run["run_id"]]


def _settle(agent):
    service = agent.scheduler_service
    for _ in range(64):
        service.prepare_tick_slice(now=1010, deadline=time.monotonic() + 1, limit=16, direct_history=True)
        future = service.round_supervision.future
        if future is not None:
            future.result(timeout=10)
        elif not service.tick_slice_pending():
            break
    assert not agent.scheduler_repository.pending_cancellation_runs()
    assert not wake._has_due_scheduler_fact(agent.home_paths.owner_home_dir)


def test_scoped_cold_owners_advance_at_retire_pace(tmp_path):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False)
    owners = [_identity(i) for i in range(5)]
    source = OwnerScopedAgentPool(config, tmp_path, max_agents=1)
    for owner in owners:
        _delete(source, owner)
    cold = OwnerScopedAgentPool(config, tmp_path, max_agents=8)
    registry = ActiveOwnerRegistry(max_owners=8)
    registry._settlement_limit = 2
    page = wake.discover_wake_pending_owner_page(tmp_path / "home" / "owners", limit=8)
    assert set(page.hard_owners) == set(owners)
    with discovery_record_scope():
        assert wake.record_discovery_page(registry, page) == 2
    settled = []
    for _ in range(3):
        _, _, checks = registry.scheduler_changes(8)
        assert 0 < len(checks) <= 2
        agents = {key: cold.get(owner, hard=True, touch=False) for key, owner in checks.items()}
        assert cold.hard_count == len(agents)
        for key, agent in agents.items():
            _settle(agent)
            settled.append(checks[key])
            used = cold._last_used[key]
            assert registry.discard_idle(key, time.monotonic(), detach=lambda: cold.evict_idle(key, agent, used))
    assert settled == list(page.hard_owners)
    assert not registry.has_members() and cold.hard_count == 0


def test_waiting_user_bypasses_settlement_queue_and_stale_pages():
    registry = ActiveOwnerRegistry(max_owners=8)
    registry._settlement_limit = 1
    first, waiting, last = [_identity(i) for i in range(3)]
    assert _seed(registry, (first, waiting, last)) == 1
    assert not registry.contains(waiting)
    _record_active_owner(SimpleNamespace(_active_owner_registry=registry), waiting)
    assert registry.contains(waiting)
    _seed(registry, (first, waiting, last))
    active = set()
    _, _, checks = registry.scheduler_changes(8, activated=active)
    assert {checks[key] for key in active} == {waiting}
    assert set(checks.values()) == {first, waiting}
    assert not registry.contains(last)
    assert registry.discard_idle(wake._identity_cursor(first), time.monotonic())
    assert list(registry.scheduler_changes(8)[2].values()) == [last]


def test_real_wake_does_not_need_a_vacant_settlement_slot():
    registry = ActiveOwnerRegistry(max_owners=8)
    registry._settlement_limit = 1
    first, waiting = [_identity(i) for i in range(2)]
    assert _seed(registry, (first, waiting)) == 1
    with discovery_record_scope():
        assert wake.record_discovery_page(registry, wake.OwnerWakeDiscoveryPage(
            (waiting,), None, 1, hard_owners=(waiting,))) == 1
    assert registry.contains(waiting)


def _capacity_agent(home):
    paths = SimpleNamespace(owner_home_dir=home, owner_workspace_dir=home / "workspace")
    manager = SimpleNamespace(home_paths=paths)
    directory = capacity.owner_capacity_dir(manager)
    manager.persistence = SimpleNamespace(run_index=SimpleNamespace(capacity_directory=directory))
    directory.mkdir(parents=True)
    index = capacity._capacity_index(directory)
    with index.connect() as db:
        assert db.execute("SELECT 1").fetchone()[0] == 1
    return SimpleNamespace(home_paths=paths, subagents=manager), index


def _idle(index):
    return sqlite_pool.sqlite_health_snapshot()["by_db"].get(str(index.path), {}).get("idle", 0)


def _finish(agent, managed=False):
    class Pool:
        def close_idle(self, entries):
            assert entries

    pool = Pool()
    supervisor = SimpleNamespace(_managed_owner_pool=pool if managed else None)
    item = SimpleNamespace(agent=agent) if managed else agent
    finish = retirement._finish_owner_retirement
    kwargs = {"observed_at": time.monotonic()} if "observed_at" in inspect.signature(finish).parameters else {}
    finish(supervisor, SimpleNamespace(wait=lambda: None), {pool: [item]}, [0, 0], None, 0, 60, 120, **kwargs)


@pytest.mark.usefixtures("isolated_sqlite_cache")
@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic", "local/managed"])
def test_retire_capacity_is_owner_local_and_reopens(tmp_path, owner):
    agent, own = _capacity_agent(tmp_path / owner)
    _, other = _capacity_agent(tmp_path / "other")
    try:
        assert _idle(own) == _idle(other) == 1
        _finish(agent, managed=owner == "local/managed")
        assert not _idle(own) and _idle(other) == 1
        with own.connect() as db:
            assert db.execute("SELECT 1").fetchone()[0] == 1
        assert _idle(own) == 1
    finally:
        sqlite_pool.invalidate(own.path)
        sqlite_pool.invalidate(other.path)


@pytest.mark.usefixtures("isolated_sqlite_cache")
def test_active_lease_survives_until_return_and_foreign_workspace_is_skipped(tmp_path):
    agent, own = _capacity_agent(tmp_path / "owner")
    other, foreign = _capacity_agent(tmp_path / "other")
    try:
        workspace = agent.home_paths.owner_workspace_dir
        agent.home_paths.owner_workspace_dir = other.home_paths.owner_workspace_dir
        _finish(agent)
        assert _idle(own) == _idle(foreign) == 1
        agent.home_paths.owner_workspace_dir = workspace
        with own.connect() as db:
            _finish(agent)
            assert db.execute("SELECT 1").fetchone()[0] == 1
        assert not _idle(own) and _idle(foreign) == 1
    finally:
        sqlite_pool.invalidate(own.path)
        sqlite_pool.invalidate(foreign.path)


def test_waiting_cancel_is_paced_only_until_a_real_message_arrives(tmp_path):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False)
    pool = OwnerScopedAgentPool(config, tmp_path)
    owner = _identity(7)
    agent = pool.get(owner)
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "channel": "feishu", "channel_conversation_id": "test", "canonical_user_id": owner.owner_id,
        "channel_user_id": owner.owner_id, "owner_id": agent.home_paths.owner_id,
    })
    repo = agent.scheduler_repository
    job = _create(repo, thread.thread_id, name="waiting")
    run, = repo.reserve_due_runs(now=1000)
    rid = run["run_id"]
    claim = repo.claim_run(rid, lease_seconds=30, now=1001)
    repo.mark_run_running(rid, claim["claim_id"], now=1002)
    repo.park_run_waiting(rid, claim["claim_id"], now=1003)
    repo.delete_job(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"], now=1004)
    home = agent.home_paths.owner_home_dir
    assert wake._owner_fact_kind(home) == "settling"
    store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "foreground", "reason": "session_message",
                              "urgency": "normal", "dedupe_key": "new-input", "metadata": {}})
    assert wake._owner_fact_kind(home) == "hard"


def test_rejected_detach_holds_seat_and_inbound_ends_early_retirement():
    registry = ActiveOwnerRegistry(max_owners=8)
    registry._settlement_limit = 1
    owner, waiting = _identity(1), _identity(2)
    key = wake._identity_cursor(owner)
    _seed(registry, (owner, waiting))
    assert registry.settlement_only(key)
    assert not registry.discard_idle(key, time.monotonic(), detach=lambda: False)
    registry.scheduler_changes(8)
    assert not registry.contains(waiting)
    _record_active_owner(SimpleNamespace(_active_owner_registry=registry), owner)
    assert not registry.settlement_only(key)
    registry.scheduler_changes(8)
    assert registry.contains(owner) and registry.contains(waiting)
