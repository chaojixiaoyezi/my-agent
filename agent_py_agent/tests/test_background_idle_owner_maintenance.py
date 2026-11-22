"""真实 Gateway owner 维护链的后台身份闲置退役验收。"""

import json
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import background_team_lifecycle as lifecycle
from agent_py_agent.agent.conversation.background_agent_quota import BackgroundAgentQuota
from agent_py_agent.agent.conversation.background_agents import BackgroundAgentService
from agent_py_agent.agent.conversation.business_contracts import BackgroundAgentIdentity
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.conversation.store_threads import create_thread_atomic
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import run_owner_storage_maintenance_slice
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli.gateway_loops import (
    STARTUP_GRACE_WINDOW_SECONDS,
    _GatewayOwnerMaintenanceController,
)


def _host(home, hours):
    config = SimpleNamespace(background_agent_idle_retire_hours=hours, max_background_agents=20,
                             owner_maintenance_scan_interval_seconds=60)
    root = runtime_paths_for_agent(config, home.owner_home_dir, home)["conversation_workspace"]
    return SimpleNamespace(home_paths=home, config=config, conversation_store=ConversationStore(root))


def _thread(host, thread_id, *, now=100, state="available", owner_bound=True):
    identity = BackgroundAgentIdentity(thread_id, None, None, None, state, "reuse", 1)
    return create_thread_atomic(host.conversation_store.threads, ConversationThread(
        thread_id, "test", owner_id=host.home_paths.owner_id,
        owner_home=str(host.home_paths.owner_home_dir) if owner_bound else "",
        created_at=now, updated_at=now,
        metadata={lifecycle.BACKGROUND_IDENTITY_KEY: identity.to_dict()},
    ))


def _tracked(host, ids):
    quota = BackgroundAgentQuota(BackgroundAgentService(host))
    with quota._connection() as db:
        db.execute("INSERT INTO bootstrap VALUES (?,NULL,1)", (quota.owner_id,))
        db.executemany("INSERT INTO active_refs VALUES (?,?)",
                       ((quota.owner_id, identifier) for identifier in ids))
    return quota


def _tick(host, *, now):
    control = _GatewayOwnerMaintenanceController(SimpleNamespace(agent=host))
    control._startup_started_at = time.monotonic() - STARTUP_GRACE_WINDOW_SECONDS - 1
    control.tick(now=now)


def test_gateway_owner_tick_does_not_open_idle_quota_when_disabled(tmp_path, monkeypatch):
    host = _host(ensure_my_agent_home(tmp_path / "home"), 0)
    identity = _thread(host, "disabled-idle")
    quota = BackgroundAgentQuota(BackgroundAgentService(host))

    def refuse(*args, **kwargs):
        pytest.fail("disabled idle policy must not scan background quota")

    monkeypatch.setattr(BackgroundAgentQuota, "maintenance_active_page", refuse)
    _tick(host, now=200_000)
    assert not quota.path.exists()
    assert lifecycle.background_identity(host.conversation_store.threads.require(identity.thread_id)).identity_state == "available"


@pytest.mark.parametrize("obligation", [None, "task", "scheduler", "owner_unknown"])
def test_gateway_owner_tick_checks_real_obligation_before_freeing_slot(tmp_path, obligation):
    host = _host(ensure_my_agent_home(tmp_path / "home"), 24)
    identity = _thread(host, "old-background", state="suspended", owner_bound=obligation != "owner_unknown")
    quota = _tracked(host, [identity.thread_id])
    if obligation == "task":
        source = host.conversation_store.threads.create(owner_id=host.home_paths.owner_id)
        host.conversation_store.session_tasks.create(SessionTaskDraft(source.thread_id, identity.thread_id, "open work"),
                                                     now=200)
    elif obligation == "scheduler":
        from agent_py_agent.agent.scheduler.repository import (
            SchedulerJobCreateRequest,
            SchedulerRepository,
        )

        home = host.home_paths
        repo = SchedulerRepository(home.owner_scheduler_dir, owner_provider=home.owner_provider,
                                   owner_kind=home.owner_kind, owner_id=home.owner_id)
        job, _ = repo.create_job(SchedulerJobCreateRequest(
            name="periodic obligation", prompt="work", thread_id=identity.thread_id,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 1000, "timezone": "UTC"}, now=200,
        ))
        assert job["status"] == "active"

    _tick(host, now=200_000)

    current = lifecycle.background_identity(host.conversation_store.threads.require(identity.thread_id))
    assert current.identity_state == ("suspended" if obligation else "retired")
    assert quota.snapshot()["used"] == int(obligation is not None)


def test_storage_maintenance_keeps_exact_owner_page_cursor_after_bad_item(tmp_path, monkeypatch):
    base = _host(ensure_my_agent_home(tmp_path / "home"), 24)
    location = ensure_owner_home(base.home_paths.root, OwnerIdentity.provider_user("web", "page-user"))
    foreign = _host(home_paths_with_owner(base.home_paths, location), 24)
    foreign_ids = [f"item-{index:02d}" for index in range(11)]
    _tracked(foreign, foreign_ids)
    _tracked(base, ["local-00"])
    examined = []

    def observe(host, thread_id, *, now):
        examined.append((host.home_paths.owner_id, thread_id))
        if thread_id == foreign_ids[0]:
            raise ValueError("bad item")
        return False

    monkeypatch.setattr(lifecycle, "retire_idle_background_identity", observe, raising=False)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])

    def step(previous):
        return run_owner_storage_maintenance_slice(
            foreign.home_paths, previous, retention, now=200_000, config=base.config, state_locked=True,
        )

    first = step({})
    assert first["background_agent_idle"]["after_thread"] == "item-07"
    assert first["background_agent_idle"]["unavailable"] == 1 and first["continuation_pending"]
    second = step({"storage_maintenance": first})
    assert second["background_agent_idle"]["after_thread"] == ""
    assert not second["background_agent_idle"]["pending"]
    assert examined == [(foreign.home_paths.owner_id, identifier) for identifier in foreign_ids]
