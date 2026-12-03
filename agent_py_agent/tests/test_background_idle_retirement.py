"""后台身份通过真实线程、准入和 SQLite 配额路径正式退休。"""
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from agent_py_agent.agent.conversation.background_agent_quota import BackgroundAgentQuota
from agent_py_agent.agent.conversation.background_agents import BackgroundAgentService
from agent_py_agent.agent.conversation.background_idle_evidence import idle_activity_evidence
from agent_py_agent.agent.conversation.background_team_lifecycle import (
    background_identity,
    background_identity_transition,
    retire_idle_background_identity,
)
from agent_py_agent.agent.conversation.business_access import BusinessActor, BusinessError
from agent_py_agent.agent.conversation.business_spaces import BusinessSpaceService
from agent_py_agent.agent.conversation.session_messaging import queue_owned_background_message
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.tests.test_business_v12_f3_agents import business_host as business_host
from agent_py_agent.tests.test_mega_background_lifecycle_controls import (
    ready_index,
    terminal_history,
)

HOUR = 3600


@pytest.fixture
def idle_worker(business_host):
    host, actor = business_host
    host.config.background_agent_idle_retire_hours = 48
    host.config.max_background_agents = 1
    host.config.max_background_agents_per_user = 1
    host.home_paths.owner_scheduler_dir = host.home_paths.owner_home_dir / "scheduler"
    host.idle_subagent_workspace = host.home_paths.owner_home_dir / "subagents"
    host.business_spaces_catalog = BusinessSpaceService(
        host.home_paths.owner_home_dir, owner_id=host.home_paths.owner_id, enabled=True,
    )
    catalog = host.business_spaces_catalog
    catalog_actor = BusinessActor(actor.owner_id, actor.source_thread_id, catalog, lambda *_: True)
    space = catalog.create({"name": "真实测试空间"}, actor=catalog_actor, idempotency_key="space")
    service = BackgroundAgentService(host)
    request = {"name": "worker", "space_id": space["space_id"]}
    view = service.create(request, actor=actor, idempotency_key="create")["agent"]
    ready_index(host.conversation_store)
    return host, actor, service, view


def quota_refs(service):
    quota = BackgroundAgentQuota(service)
    with closing(sqlite3.connect(f"{quota.path.as_uri()}?mode=ro", uri=True)) as connection:
        return connection.execute("SELECT thread_id FROM active_refs WHERE owner_id=?",
                                  (quota.owner_id,)).fetchall()


@pytest.mark.parametrize("suspended", [False, True])
def test_idle_retirement_is_formal_idempotent_and_frees_quota(idle_worker, suspended):
    host, actor, service, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]
    store.messages.append({"thread_id": identifier, "role": "assistant", "content": "保留历史"})
    transcript = store.storage.message_path(identifier)
    contents = transcript.read_bytes()
    if suspended:
        service.transition(identifier, "suspend", actor=actor, expected_revision=view["revision"],
                           idempotency_key="suspend")
    before = background_identity(store.threads.require(identifier))
    now = time.time() + 49 * HOUR
    with pytest.raises(BusinessError, match="BACKGROUND_AGENT_LIMIT_REACHED"):
        service.create({"name": "next", "space_id": None}, actor=actor, idempotency_key="next")
    host.config.background_agent_idle_retire_hours = 0
    assert not retire_idle_background_identity(host, identifier, now=now)
    host.config.background_agent_idle_retire_hours = 48
    assert not retire_idle_background_identity(host, identifier, now=now - 2 * HOUR)
    assert quota_refs(service) == [(identifier,)]
    assert retire_idle_background_identity(host, identifier, now=now)
    assert quota_refs(service) == []
    after = store.threads.require(identifier)
    assert background_identity(after).identity_state == "retired"
    assert background_identity(after).identity_revision == before.identity_revision + 1
    assert after.metadata["background_retirement"]["disposition"] == "drain"
    assert not retire_idle_background_identity(host, identifier, now=now + HOUR)
    assert store.threads.require(identifier) == after
    assert transcript.read_bytes() == contents
    assert service.create({"name": "next", "space_id": None}, actor=actor, idempotency_key="next")["agent"]["agent_id"] != identifier


@pytest.mark.parametrize("ingress", ["message", "task"])
def test_new_obligation_winning_admission_prevents_retirement(idle_worker, monkeypatch, ingress):
    from agent_py_agent.agent.conversation import background_agents, session_messaging

    host, actor, service, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]
    admitted, release, retirement_started = Event(), Event(), Event()

    if ingress == "message":
        original = session_messaging._queue_owned_background_message_locked

        def held(*args, **kwargs):
            admitted.set()
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(session_messaging, "_queue_owned_background_message_locked", held)

        def enqueue():
            return queue_owned_background_message(host, actor=actor, target=store.threads.require(identifier),
                text="待处理的新消息", operation_key="message", input_kind="guidance")
    else:
        original = background_agents.BackgroundAgentService._dispatch_locked

        def held(*args, **kwargs):
            admitted.set()
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(background_agents.BackgroundAgentService, "_dispatch_locked", held)

        def enqueue():
            return service.assign({"agent_id": identifier, "space_id": view["space_id"], "instruction": "待处理的新任务"},
                                  actor=actor, idempotency_key="task")

    def retire():
        retirement_started.set()
        return retire_idle_background_identity(host, identifier, now=time.time() + 49 * HOUR)

    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(enqueue)
        try:
            assert admitted.wait(10)
            maintenance = pool.submit(retire)
            assert retirement_started.wait(10)
        finally:
            release.set()
        assert writer.result(timeout=10)
        assert maintenance.result(timeout=10) is False
    assert background_identity(store.threads.require(identifier)).identity_state == "available"
    assert store.guidance.pending("thread", identifier, limit=1)
    assert not retire_idle_background_identity(host, identifier, now=time.time() + 49 * HOUR)


def test_in_flight_independent_transcript_append_prevents_retirement(idle_worker, monkeypatch):
    host, _, _, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]
    now = time.time() + 49 * HOUR
    original = store.messages._append_unlocked
    append_locked, release = Event(), Event()

    def held(request, *, manifest):
        append_locked.set()
        assert release.wait(10)
        return original(request, manifest=manifest)

    monkeypatch.setattr(store.messages, "_append_unlocked", held)
    with ThreadPoolExecutor(1) as pool:
        writer = pool.submit(store.messages.append, {
            "thread_id": identifier, "role": "assistant", "content": "外来通知刚到", "now": now,
        })
        try:
            assert append_locked.wait(10)
            assert not retire_idle_background_identity(host, identifier, now=now)
        finally:
            release.set()
        assert writer.result(timeout=10).created_at == now
    assert not retire_idle_background_identity(host, identifier, now=now)
    assert background_identity(store.threads.require(identifier)).identity_state == "available"


@pytest.mark.parametrize("ingress", ["message", "task"])
def test_stale_native_target_cannot_enqueue_after_retirement(idle_worker, ingress):
    from agent_py_agent.agent.agent_core.orchestration.tools.send_session_message import (
        _queue_and_wake,
        _SendInput,
    )
    from agent_py_agent.agent.capability.config import CapabilityConfig
    from agent_py_agent.agent.conversation.session_task_dispatch import (
        SessionTaskDispatchPlan,
        dispatch_session_task,
    )

    host, actor, _, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]
    stale = store.threads.require(identifier)
    assert retire_idle_background_identity(host, identifier, now=time.time() + 49 * HOUR)

    if ingress == "message":
        result = _queue_and_wake(host, _SendInput(identifier, "迟到的消息", "native-message"),
                                 sender_thread_id=actor.source_thread_id, target_thread=stale)
    else:
        plan = SessionTaskDispatchPlan(actor.source_thread_id, identifier, "迟到的任务")
        result = dispatch_session_task(host, plan, stale, CapabilityConfig())
    assert not result.ok
    assert result.error_code == "AGENT_NOT_AVAILABLE"
    assert result.effect_outcome == "not_started"
    assert store.guidance.pending("thread", identifier, limit=1) == []
    assert store.session_tasks.list_report(limit=1) == ([], [])
    assert store.wakes.pending(limit=1) == []


def test_native_message_to_suspended_background_retains_original_wake(idle_worker):
    from agent_py_agent.agent.agent_core.orchestration.tools.send_session_message import (
        _queue_and_wake,
        _SendInput,
    )

    host, actor, service, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]
    stale = store.threads.require(identifier)
    service.transition(identifier, "suspend", actor=actor, expected_revision=view["revision"],
                       idempotency_key="suspend")
    reply = _queue_and_wake(host, _SendInput(identifier, "暂停期间的新消息", "suspended-message"),
                            sender_thread_id=actor.source_thread_id, target_thread=stale)
    assert reply.ok
    assert len(store.guidance.pending("thread", identifier, limit=1)) == 1
    assert [wake.thread_id for wake in store.wakes.pending(limit=1)] == [identifier]
    assert not retire_idle_background_identity(host, identifier, now=time.time() + 49 * HOUR)


def test_idle_partial_proof_reports_progress_after_releasing_admission(idle_worker):
    host, actor, _, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]
    terminal_history(store, actor.source_thread_id, identifier, 17)
    store.session_tasks.refresh_list_index(budget=RetentionScanBudget.default())
    now = time.time() + 49 * HOUR
    reports = []

    def record(report):
        with background_identity_transition(store, identifier, blocking=False):
            reports.append(report)

    assert not retire_idle_background_identity(host, identifier, now=now, report=record)
    assert reports == [{"scan_pending": True, "reason": "idle_session_task_scan_pending"}], (
        idle_activity_evidence(host, store.threads.require(identifier), now=now, idle_seconds=48 * HOUR)
    )
    assert retire_idle_background_identity(host, identifier, now=now, report=record)
    assert len(reports) == 1


def test_quota_projection_busy_does_not_undo_committed_idle_retirement(idle_worker, caplog):
    host, actor, service, view = idle_worker
    store = host.conversation_store
    quota = BackgroundAgentQuota(service)
    identifier = view["agent_id"]
    now = time.time() + 49 * HOUR
    with closing(sqlite3.connect(quota.path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        assert retire_idle_background_identity(host, identifier, now=now)
        assert background_identity(store.threads.require(identifier)).identity_state == "retired"
        assert quota_refs(service) == [(identifier,)]
        connection.rollback()
    assert "BACKGROUND_IDLE_QUOTA_CLEANUP_PENDING canonical_retired=true type=OperationalError" in caplog.text
    assert not retire_idle_background_identity(host, identifier, now=now)
    assert quota_refs(service) == []
    created = service.create({"name": "next", "space_id": None}, actor=actor, idempotency_key="reuse-quota")
    assert quota_refs(service) == [(created["agent"]["agent_id"],)]


def test_coordinator_commit_callback_absent_on_recent_and_refuses_durable_write(idle_worker):
    host, _, service, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]
    calls = []

    def deny(operation):
        calls.append(operation)
        raise RuntimeError("COORDINATOR_LEASE_REVOKED")

    assert not retire_idle_background_identity(host, identifier, now=time.time(), commit_transition=deny)
    assert calls == []
    with pytest.raises(RuntimeError, match="COORDINATOR_LEASE_REVOKED"):
        retire_idle_background_identity(host, identifier, now=time.time() + 49 * HOUR, commit_transition=deny)
    assert len(calls) == 1
    assert background_identity(store.threads.require(identifier)).identity_state == "available"
    assert quota_refs(service) == [(identifier,)]


def test_manual_retirement_between_proof_and_cas_is_not_an_idle_commit(idle_worker):
    host, actor, service, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]

    def manual_wins(operation):
        result = service.transition(identifier, "retire", actor=actor, expected_revision=view["revision"],
                                    idempotency_key="manual-retirement")
        assert result["agent"]["identity_state"] == "retired"
        return operation()

    now = time.time() + 49 * HOUR
    assert not retire_idle_background_identity(host, identifier, now=now, commit_transition=manual_wins)
    retired = store.threads.require(identifier)
    assert retired.metadata["background_retirement"].get("reason") != "idle"
    assert quota_refs(service) == [(identifier,)]
    assert not retire_idle_background_identity(host, identifier, now=now)
    assert store.threads.require(identifier) == retired
    assert quota_refs(service) == []


def test_unknown_live_idle_configuration_leaves_identity_and_quota_alone(idle_worker):
    from agent_py_agent.agent.settings import AgentConfig

    host, _, service, view = idle_worker
    store = host.conversation_store
    identifier = view["agent_id"]
    host.config = AgentConfig(config_path=str(host.home_paths.owner_home_dir / "absent.yaml"),
                              background_agent_idle_retire_hours=48)
    assert not retire_idle_background_identity(host, identifier, now=time.time() + 49 * HOUR)
    assert background_identity(store.threads.require(identifier)).identity_state == "available"
    assert quota_refs(service) == [(identifier,)]
