"""真实持久化事实不把未知记录、晚写或无租约快照当作空闲。"""
import time
from dataclasses import replace
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import append_private_jsonl_records_unlocked
from agent_py_agent.agent.conversation.background_idle_evidence import idle_activity_evidence
from agent_py_agent.agent.conversation.background_team_lifecycle import (
    BACKGROUND_IDENTITY_KEY,
    background_identity_transition,
)
from agent_py_agent.agent.conversation.business_contracts import BackgroundAgentIdentity
from agent_py_agent.agent.conversation.models import ConversationThread, MessageLogEntry
from agent_py_agent.agent.conversation.run_claim import detached_task_claim_scope_id
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft, SessionTaskUpdate
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex


@pytest.fixture
def world(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    home = SimpleNamespace(owner_id="local/alice", owner_kind="member", owner_provider="local",
                           owner_home_dir=tmp_path, owner_scheduler_dir=tmp_path / "scheduler")
    host = SimpleNamespace(conversation_store=store, home_paths=home,
                           idle_subagent_workspace=tmp_path / "subagents")
    identity = BackgroundAgentIdentity("bg", "origin", None, None, "available", "reuse", 1)
    thread = ConversationThread("bg", "alice", owner_id=home.owner_id, owner_home=str(tmp_path),
                                created_at=100, updated_at=200,
                                metadata={BACKGROUND_IDENTITY_KEY: identity.to_dict()})
    store.threads.write(thread)
    return host, thread


def refresh_task_fixture(tasks, thread):
    for _ in range(5):
        tasks.refresh_list_index(budget=RetentionScanBudget(128, 8 * 1024 * 1024, time.monotonic() + 2))
        page = tasks.list_page(target_thread_id=thread.thread_id, limit=1, projection_only=True)
        if page["coverage"] == "complete" and not page["load_errors"]:
            return
    pytest.fail(f"fixture failed to publish current task projection: {page['coverage']}")


def evidence(world):
    host, thread = world
    return idle_activity_evidence(host, thread, now=1000, idle_seconds=100)


def test_empty_current_sources_prove_idle(world):
    observed = evidence(world)
    assert observed.eligible, observed.reason
    assert evidence(world) == observed


@pytest.mark.parametrize("updated", [0, float("nan"), 99, 950, 1200])
def test_invalid_old_and_recent_thread_clocks_are_not_idle(world, updated):
    host, thread = world
    assert not evidence((host, replace(thread, updated_at=updated))).eligible


def test_owner_mismatch_cannot_use_another_ledger(world):
    host, thread = world
    assert not evidence((host, replace(thread, owner_id="local/bob"))).eligible


@pytest.mark.parametrize("status", ["queued", "accepted", "done"])
def test_session_task_current_or_recent_terminal_is_not_idle(world, status):
    host, thread = world
    tasks = host.conversation_store.session_tasks
    task = tasks.create(SessionTaskDraft("origin", thread.thread_id, "work", dedupe_key="task-key"), now=200)
    if status in {"accepted", "done"}:
        tasks.advance(task.task_id, SessionTaskUpdate("accepted"), now=300)
    if status == "done":
        tasks.advance(task.task_id, SessionTaskUpdate("done"), now=950)
    refresh_task_fixture(tasks, thread)
    observed = evidence(world)
    assert observed.reason == ("idle_session_task_recent" if status == "done" else "idle_session_task_outstanding")


def test_old_terminal_tasks_do_not_block_idle(world):
    host, thread = world
    tasks = host.conversation_store.session_tasks
    task = tasks.create(SessionTaskDraft("origin", thread.thread_id, "work", dedupe_key="task-key"), now=200)
    tasks.advance(task.task_id, SessionTaskUpdate("accepted"), now=300)
    tasks.advance(task.task_id, SessionTaskUpdate("done"), now=400)
    refresh_task_fixture(tasks, thread)
    observed = evidence(world)
    assert observed.eligible, observed.reason


def test_recent_committed_assistant_message_without_thread_stamp_is_activity(world):
    host, thread = world
    store = host.conversation_store
    entry = MessageLogEntry("msg_1", thread.thread_id, "assistant", "已处理", created_at=960)
    path = store.storage.message_path(thread.thread_id)
    append_private_jsonl_records_unlocked(path, [entry.to_dict()], sort_keys=True)
    assert store.threads.require(thread.thread_id).updated_at == thread.updated_at
    observed = evidence(world)
    assert observed.reason == "idle_message_recent"


def test_nonterminal_detached_claim_remains_obligation_after_ttl(world):
    host, thread = world
    claims = host.conversation_store.claims
    scope = detached_task_claim_scope_id(thread.thread_id, "task-old")
    claim = claims.acquire({"thread_id": thread.thread_id, "task_id": "task-old",
                            "claim_scope_id": scope, "now": 200, "lease_seconds": 1})
    assert claim is not None
    assert evidence(world).reason == "idle_claim_foreground_active"


def test_claim_publication_rereads_retirement_under_same_admission_lock(world):
    host, thread = world
    store = host.conversation_store
    assert store.claims.acquire({"thread_id": thread.thread_id, "now": 200}) is not None
    # 独立夹具线程重新用空快照，交错强制发生在已有身份读取之后和准入前。
    other = replace(thread, thread_id="racing-bg", metadata={
        BACKGROUND_IDENTITY_KEY: {**thread.metadata[BACKGROUND_IDENTITY_KEY], "agent_id": "racing-bg"}})
    store.threads.write(other)
    reached, complete = Event(), Event()
    require = store.claims._require_thread
    results = []

    def before_claim(thread_id):
        snapshot = require(thread_id)
        reached.set()
        return snapshot

    def claim():
        try:
            results.append(store.claims.acquire({"thread_id": other.thread_id, "now": 200}))
        finally:
            complete.set()

    store.claims._require_thread = before_claim
    child = Thread(target=claim)
    with background_identity_transition(store, other.thread_id):
        child.start()
        assert reached.wait(5)
        assert not complete.is_set()
        store.threads.update_atomic(other.thread_id, lambda current: replace(current, metadata={
            BACKGROUND_IDENTITY_KEY: {**current.metadata[BACKGROUND_IDENTITY_KEY], "identity_state": "retired",
                                      "identity_revision": 2}}))
    child.join(5)
    assert not child.is_alive()
    assert results == [None]
    assert store.claims.load(other.thread_id) == {}


def test_timer_targets_exact_cold_owner_and_thread(world):
    host, thread = world
    home = host.home_paths
    repo = SchedulerRepository(home.owner_scheduler_dir, owner_id=home.owner_id,
                               owner_kind=home.owner_kind, owner_provider=home.owner_provider)
    repo.create_job(SchedulerJobCreateRequest(
        name="other", prompt="start", thread_id="other",
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000}, now=200,
    ))
    assert evidence(world).eligible
    repo.create_job(SchedulerJobCreateRequest(
        name="matching", prompt="start", thread_id=thread.thread_id,
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000}, now=200,
    ))
    assert evidence(world).reason == "idle_scheduler_job_outstanding"


def test_current_child_index_keeps_thread_busy_without_live_manager(world):
    host, thread = world
    host.idle_subagent_workspace.mkdir()
    index = SubagentRunIndex(host.idle_subagent_workspace)
    task = SubAgentTask(id="sub-active", goal="work", thought="", plan=[], status="RUNNING",
                        attributes={"conversation_thread_id": thread.thread_id})
    index.upsert(task)
    assert evidence(world).reason == "idle_child_obligation_or_unknown"


def test_unreadable_cold_task_and_scheduler_do_not_prove_absence(world):
    host, _ = world
    store = host.conversation_store
    (store.storage.session_tasks_dir / "bad.json").write_text("{")
    assert evidence(world).reason == "idle_session_task_coverage_unknown"
    (store.storage.session_tasks_dir / "bad.json").unlink()
    host.home_paths.owner_scheduler_dir.mkdir()
    (host.home_paths.owner_scheduler_dir / "store.json").write_text("{")
    assert not evidence(world).eligible


def test_legacy_owner_home_uses_canonical_scoped_store(world):
    host, thread = world
    old = replace(thread, owner_home="")
    assert evidence((host, old)).eligible
    assert not evidence((host, replace(old, owner_home=str(host.home_paths.owner_home_dir / "foreign")))).eligible


def test_torn_message_tail_does_not_prove_idle(world):
    host, thread = world
    path = host.conversation_store.storage.message_path(thread.thread_id)
    path.write_bytes(b'{"thread_id":')
    assert evidence(world).reason == "idle_message_coverage_unknown"


def test_cold_unindexed_legacy_empty_and_terminal_child_directories(world):
    import json
    from dataclasses import asdict

    host, thread = world
    workspace = host.idle_subagent_workspace
    (workspace / "old-empty").mkdir(parents=True)
    task_directory = workspace / "old-done"
    task_directory.mkdir()
    task = SubAgentTask(id=task_directory.name, goal="old", thought="", plan=[], status="TAKEN_OVER",
                        attributes={"conversation_thread_id": thread.thread_id})
    (task_directory / "task.json").write_text(json.dumps(asdict(task), default=lambda item: item.value))
    for _ in range(5):
        observed = evidence(world)
        if observed.reason != "idle_child_inventory_scan_pending":
            break
    assert observed.eligible, observed.reason


def test_old_unrelated_policy_history_advances_across_bounded_pages(world):
    host, thread = world
    store = host.conversation_store
    other = replace(thread, thread_id="other", metadata={})
    store.threads.write(other)
    for _ in range(20):
        policy = store.progress.create({"thread_id": other.thread_id, "interval_seconds": 60})
        store.progress.disable(policy.policy_id)
    assert evidence(world).reason == "idle_current_obligation_scan_pending"
    for _ in range(15):
        observed = evidence(world)
        if observed.eligible:
            break
    assert observed.eligible, observed.reason


def test_runtime_current_child_scope_retained_across_pages(world):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    host, thread = world
    runtime = RuntimeRepository(runtime_db_path(host.home_paths.owner_home_dir))
    for index in range(20):
        task = runtime.create_task(owner_id=thread.owner_id, thread_id="other")
        run = runtime.create_task_run(task_id=task["task_id"])
        runtime.create_agent_run(task_run_id=run["task_run_id"], run_id=f"other-{index:03d}")
    for _ in range(5):
        observed = evidence(world)
        if observed.eligible:
            break
    assert observed.eligible, observed.reason
    task = runtime.create_task(owner_id=thread.owner_id, thread_id=thread.thread_id)
    run = runtime.create_task_run(task_id=task["task_id"])
    parent = runtime.create_agent_run(task_run_id=run["task_run_id"], run_id="with-child")
    runtime.create_agent_run(task_run_id=run["task_run_id"], run_id="with-child-pending",
                             parent_agent_run_id=parent["agent_run_id"])
    for _ in range(5):
        observed = evidence(world)
        assert not observed.eligible
        if observed.reason == "idle_runtime_child_obligation_or_unknown":
            break
    assert observed.reason == "idle_runtime_child_obligation_or_unknown"
