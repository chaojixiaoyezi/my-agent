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
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli.gateway_loops import (
    STARTUP_GRACE_WINDOW_SECONDS,
    _GatewayOwnerMaintenanceController,
)


def _host(home, hours):
    if not home.owner_id:
        home = home_paths_with_owner(home, resolve_owner_home(home.root))
    config = SimpleNamespace(background_agent_idle_retire_hours=hours, max_background_agents=20,
                             owner_maintenance_scan_interval_seconds=60)
    root = runtime_paths_for_agent(config, home.owner_home_dir, home)["conversation_workspace"]
    return SimpleNamespace(home_paths=home, config=config, conversation_store=ConversationStore(root))


def _thread(host, thread_id, *, now=100, state="available", owner_home=None):
    identity = BackgroundAgentIdentity(thread_id, None, None, None, state, "reuse", 1)
    return create_thread_atomic(host.conversation_store.threads, ConversationThread(
        thread_id, "test", owner_id=host.home_paths.owner_id,
        owner_home=str(host.home_paths.owner_home_dir) if owner_home is None else owner_home,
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


@pytest.mark.parametrize("condition", ["idle", "task", "scheduler", "legacy_owner_home", "foreign_owner_home"])
def test_gateway_owner_tick_checks_real_obligation_before_freeing_slot(tmp_path, condition):
    host = _host(ensure_my_agent_home(tmp_path / "home"), 24)
    owner_home = None
    if condition == "legacy_owner_home":
        owner_home = ""
    elif condition == "foreign_owner_home":
        foreign = ensure_owner_home(host.home_paths.root, OwnerIdentity.local_user("other-owner"))
        owner_home = str(foreign.home_dir)
    identity = _thread(host, "old-background", state="suspended", owner_home=owner_home)
    quota = _tracked(host, [identity.thread_id])
    if condition == "task":
        source = host.conversation_store.threads.create(owner_id=host.home_paths.owner_id)
        host.conversation_store.session_tasks.create(SessionTaskDraft(source.thread_id, identity.thread_id, "open work"),
                                                     now=200)
    elif condition == "scheduler":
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

    state_path = host.home_paths.owner_data_dir / "maintenance.json"
    for tick in range(8):
        _tick(host, now=200_000 + tick)
        idle = json.loads(state_path.read_text())["storage_maintenance"].get("background_agent_idle", {})
        if idle.get("examined") == 1:
            break
    assert idle["examined"] == 1

    current = lifecycle.background_identity(host.conversation_store.threads.require(identity.thread_id))
    blocked = condition in {"task", "scheduler", "foreign_owner_home"}
    assert current.identity_state == ("suspended" if blocked else "retired")
    assert quota.snapshot()["used"] == int(blocked)


def test_storage_maintenance_keeps_exact_owner_page_cursor_after_bad_item(tmp_path, monkeypatch):
    base = _host(ensure_my_agent_home(tmp_path / "home"), 24)
    location = ensure_owner_home(base.home_paths.root, OwnerIdentity.provider_user("web", "page-user"))
    foreign = _host(home_paths_with_owner(base.home_paths, location), 24)
    foreign_ids = [f"item-{index:02d}" for index in range(11)]
    _tracked(foreign, foreign_ids)
    _tracked(base, ["local-00"])
    examined = []

    def observe(host, thread_id, *, now, report=None, commit_transition=None):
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
    for _ in range(7):
        if first["background_agent_idle"].get("after_thread"):
            break
        first = step({"storage_maintenance": first})
    assert first["background_agent_idle"]["after_thread"] == "item-07"
    assert first["background_agent_idle"]["unavailable"] == 1 and first["continuation_pending"]
    second = step({"storage_maintenance": first})
    assert second["background_agent_idle"]["after_thread"] == ""
    assert not second["background_agent_idle"]["pending"]
    assert examined == [(foreign.home_paths.owner_id, identifier) for identifier in foreign_ids]


def test_owner_pending_target_is_revisited_without_holding_the_page_cursor(tmp_path, monkeypatch):
    host = _host(ensure_my_agent_home(tmp_path / "home"), 24)
    ids = [f"item-{index:02d}" for index in range(11)]
    _tracked(host, ids)
    examined = []

    def observe(_host, thread_id, *, now, report, commit_transition=None):
        examined.append(thread_id)
        if thread_id == ids[0] and examined.count(thread_id) < 3:
            report({"scan_pending": True, "reason": "idle_session_task_scan_pending"})
        return False

    monkeypatch.setattr(lifecycle, "retire_idle_background_identity", observe, raising=False)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])

    def step(previous):
        return run_owner_storage_maintenance_slice(
            host.home_paths, {"storage_maintenance": previous}, retention, now=200_000,
            config=host.config, state_locked=True,
        )

    first = step({})
    for _ in range(7):
        if first["background_agent_idle"].get("pending_thread"):
            break
        first = step(first)
    assert first["background_agent_idle"]["pending_thread"] == ids[0]
    assert first["background_agent_idle"]["after_thread"] == ids[7]
    second = step(first)
    assert second["background_agent_idle"]["candidate_page_done"] is True
    assert second["background_agent_idle"]["pending_thread"] == ids[0]
    third = step(second)
    assert third["background_agent_idle"]["pending"] is False
    assert examined == [*ids[:8], ids[0], *ids[8:], ids[0]]
    fourth = step(third)
    assert fourth["background_agent_idle"]["after_thread"] == ids[7]


def test_coordinator_gate_refusal_after_idle_proof_preserves_identity_and_slot(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import background_idle_evidence
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundCommitRefused
    from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget

    host = _host(ensure_my_agent_home(tmp_path / "home"), 24)
    identity = _thread(host, "old-coordinated")
    quota = _tracked(host, [identity.thread_id])
    active = False
    prepared = False
    seen = []
    actual = background_idle_evidence.idle_activity_evidence

    def observe(*args, **kwargs):
        nonlocal prepared
        evidence = actual(*args, **kwargs)
        seen.append(active)
        prepared = evidence.eligible
        return evidence

    def commit(operation):
        nonlocal active
        if prepared:
            raise BackgroundCommitRefused(host.home_paths.owner_id, "authority_rotated")
        active = True
        try:
            return operation()
        finally:
            active = False

    monkeypatch.setattr(background_idle_evidence, "idle_activity_evidence", observe)
    for _ in range(8):
        publication = host.conversation_store.session_tasks.refresh_list_index(
            budget=RetentionScanBudget.default(host.config),
        )
        if publication["coverage"] == "complete":
            break
    assert publication["coverage"] == "complete"
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    with pytest.raises(BackgroundCommitRefused) as refused:
        run_owner_storage_maintenance_slice(host.home_paths, {}, retention, now=200_000,
                                            coordinator=True, commit_transition=commit, config=host.config)
    assert refused.value.watermark == "authority_rotated"
    assert seen == [False]
    assert lifecycle.background_identity(host.conversation_store.threads.require(identity.thread_id)).identity_state == "available"
    assert quota.snapshot()["used"] == 1


def test_gateway_tick_reads_live_idle_disable_before_opening_quota(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.background_idle_maintenance import _idle_config_hours
    from agent_py_agent.agent.settings.config import load_config

    host = _host(ensure_my_agent_home(tmp_path / "home"), 24)
    _thread(host, "live-disabled")
    path = tmp_path / "agent.yaml"
    path.write_text("background_agent_idle_retire_hours: 24\n", encoding="utf-8")
    host.config = load_config(path)
    assert _idle_config_hours(host.config) == 24
    path.write_text("background_agent_idle_retire_hours: 0\n", encoding="utf-8")

    def refuse(*args, **kwargs):
        pytest.fail("an updated zero policy must bypass background discovery")

    monkeypatch.setattr(BackgroundAgentQuota, "maintenance_active_page", refuse)
    _tick(host, now=200_000)
    assert not BackgroundAgentQuota(BackgroundAgentService(host)).path.exists()


def test_owner_policy_scan_cache_is_retained_but_does_not_evict_other_scope(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import background_idle_maintenance as idle

    first = _host(ensure_my_agent_home(tmp_path / "first"), 24)
    second = _host(ensure_my_agent_home(tmp_path / "second"), 24)
    _tracked(first, ["first"])
    _tracked(second, ["second"])
    attempted = []
    monkeypatch.setattr(idle, "_IDLE_POLICY_CACHE_MAX_OWNER_COUNT", 1)
    monkeypatch.setattr(idle, "_POLICY_CACHES", {})

    def observe(host, thread_id, *, now, report, commit_transition=None):
        attempted.append((thread_id, host.idle_policy_evidence_cache))
        if len(attempted) == 1:
            report({"scan_pending": True, "reason": "idle_policy_scan_pending"})
        return False

    monkeypatch.setattr(lifecycle, "retire_idle_background_identity", observe, raising=False)

    def step(host, prior):
        for _ in range(8):
            result = idle.maintain_background_idle_page(host.home_paths, host.config, prior, now=200_000)
            if "task_projection" not in result or "unavailable_reason" in result:
                return result
            prior = result
        pytest.fail("task projection did not complete")

    pending = step(first, {})
    assert pending["pending_thread"] == "first"
    busy = step(second, {})
    assert busy["pending"] and busy["unavailable_reason"] == "BACKGROUND_AGENT_IDLE_POLICY_SCAN_CAPACITY"
    assert [thread for thread, _ in attempted] == ["first"]
    assert not step(first, pending)["pending"]
    assert not step(second, busy)["pending"]
    assert [thread for thread, _ in attempted] == ["first", "first", "second"]
    assert attempted[0][1] is attempted[1][1]
    assert attempted[0][1] is not attempted[2][1]
