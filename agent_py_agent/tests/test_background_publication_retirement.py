"""原进度、唤醒与配对发布和后台身份退役共用同一准入事实。"""
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from agent_py_agent.agent.conversation import background_team_lifecycle as lifecycle
from agent_py_agent.agent.conversation import store_wakes
from agent_py_agent.agent.conversation.background_agents import BackgroundAgentService
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.conversation.business_spaces import BusinessSpaceService
from agent_py_agent.tests.test_business_v12_f3_agents import business_host as business_host
from agent_py_agent.tests.test_mega_background_lifecycle_controls import ready_index


@pytest.fixture
def idle_worker(business_host):
    host, actor = business_host
    home = host.home_paths
    host.config.background_agent_idle_retire_hours = 48
    home.owner_scheduler_dir = home.owner_home_dir / "scheduler"
    host.idle_subagent_workspace = home.owner_home_dir / "subagents"
    host.business_spaces_catalog = BusinessSpaceService(home.owner_home_dir, owner_id=home.owner_id, enabled=True)
    service = BackgroundAgentService(host)
    view = service.create({"name": "publication worker", "space_id": None}, actor=actor,
                          idempotency_key="original-create")["agent"]
    ready_index(host.conversation_store)
    return host, actor, service, view

_WRITERS = ("policy", "wake", "keyed_wake", "pair", "keyed_pair")


def _publish(store, thread_id, writer):
    if writer == "policy":
        return store.progress.create({"thread_id": thread_id, "interval_seconds": 600})
    request = {"thread_id": thread_id, "reason": "agent_event", "summary": "续作"}
    if writer.startswith("keyed"):
        request["dedupe_key"] = "background-publication"
    if writer.endswith("pair"):
        return store.wakes.append_observation(
            {"thread_id": thread_id, "event_type": "agent_event", "summary": "观察"}, request,
        )
    return store.wakes.raise_signal(request)


def _assert_empty(store, thread_id):
    assert store.progress.list(enabled_only=True) == []
    assert store.wakes.pending() == []
    assert not store.storage.observation_path(thread_id).exists()


@pytest.mark.parametrize("writer", _WRITERS)
def test_publication_winning_admission_keeps_identity_live(idle_worker, monkeypatch, writer):
    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    admission_written, release = Event(), Event()
    if writer == "policy":
        target, member = store.progress, "_write_policy"
    elif writer.startswith("keyed"):
        target, member = store_wakes, "publish_deduped"
    else:
        target, member = store.wakes, "_publish_unkeyed"
    original = getattr(target, member)

    def pause(*args, **kwargs):
        assert lifecycle.background_identity_admission_held(store, thread_id)
        admission_written.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(target, member, pause)
    now = time.time() + 49 * 3600
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_publish, store, thread_id, writer)
        try:
            assert admission_written.wait(10)
            assert not lifecycle.retire_idle_background_identity(host, thread_id, now=now)
        finally:
            release.set()
        assert pending.result(timeout=10) is not None
    assert not lifecycle.retire_idle_background_identity(host, thread_id, now=now)
    assert lifecycle.background_identity(store.threads.require(thread_id)).identity_state == "available"


@pytest.mark.parametrize("writer", _WRITERS)
def test_publication_rereads_after_idle_retirement_commits(idle_worker, monkeypatch, writer):
    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    idle_cas, saw_prior_snapshot, release = Event(), Event(), Event()
    original_commit = lifecycle._commit_background_identity_state
    original_require = store.threads.require
    target = store.progress if writer == "policy" else store.wakes

    def pause_cas(*args, **kwargs):
        idle_cas.set()
        assert release.wait(10)
        return original_commit(*args, **kwargs)

    stale = original_require(thread_id)

    def require(identifier):
        if not saw_prior_snapshot.is_set():
            saw_prior_snapshot.set()
            return stale
        return original_require(identifier)

    monkeypatch.setattr(lifecycle, "_commit_background_identity_state", pause_cas)
    monkeypatch.setattr(target, "_require_thread", require)
    now = time.time() + 49 * 3600
    with ThreadPoolExecutor(max_workers=2) as pool:
        retirement = pool.submit(lifecycle.retire_idle_background_identity, host, thread_id, now=now)
        try:
            assert idle_cas.wait(10)
            pending = pool.submit(_publish, store, thread_id, writer)
            assert saw_prior_snapshot.wait(10)
        finally:
            release.set()
        assert retirement.result(timeout=10)
        with pytest.raises(BusinessError) as failure:
            pending.result(timeout=10)
    assert failure.value.error_code == "AGENT_NOT_AVAILABLE"
    assert failure.value.effect_outcome == "not_started"
    assert failure.value.details == {"identity_state": "retired"}
    _assert_empty(store, thread_id)


@pytest.mark.parametrize("disposition", ["drain", "cancel"])
def test_retiring_closeout_can_publish_inside_original_admission(idle_worker, disposition):
    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    with lifecycle.background_identity_transition(store, thread_id):
        latest = store.threads.require(thread_id)
        identity = replace(lifecycle.background_identity(latest), identity_state="retiring")
        store.threads.update_atomic(thread_id, lambda current: replace(
            current, metadata={**current.metadata, "background_agent": identity.to_dict(),
                               "background_retirement": {"disposition": disposition}},
        ))
        linked, signal = _publish(store, thread_id, "keyed_pair")
        assert linked.wake_signal_id == signal.wake_signal_id
        assert _publish(store, thread_id, "keyed_pair")[1].wake_signal_id == signal.wake_signal_id
    assert store.wakes.pending_one(signal.wake_signal_id) == signal


def test_task_locked_publisher_does_not_wait_for_admission(idle_worker):
    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    inner_done = Event()

    def from_task_lock():
        with store.tasks.transition_guard("continuation"):
            try:
                with pytest.raises(BlockingIOError):
                    _publish(store, thread_id, "wake")
            finally:
                inner_done.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with lifecycle.background_identity_transition(store, thread_id):
            future = pool.submit(from_task_lock)
            assert inner_done.wait(10)
        future.result(timeout=10)
    _assert_empty(store, thread_id)
    assert _publish(store, thread_id, "wake").status == "pending"


def test_ordinary_publications_never_take_background_admission(idle_worker, monkeypatch):
    host, _, _, _ = idle_worker
    store = host.conversation_store
    thread_id = store.threads.create(canonical_user_id="ordinary").thread_id

    def invalid(*args, **kwargs):
        pytest.fail("普通线程不应读取或等待后台准入")

    monkeypatch.setattr(lifecycle, "background_identity_transition", invalid)
    policy = _publish(store, thread_id, "policy")
    linked, signal = _publish(store, thread_id, "keyed_pair")
    assert policy.enabled and store.progress.load(policy.policy_id) == policy
    assert linked.wake_signal_id == signal.wake_signal_id
    assert _publish(store, thread_id, "wake").status == "pending"


@pytest.mark.parametrize("blocking", [True, False])
def test_original_background_message_wake_reenters_admission(idle_worker, blocking):
    from agent_py_agent.agent.conversation.session_messaging import queue_owned_background_message

    host, actor, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    if not blocking:
        with lifecycle.background_identity_transition(store, thread_id):
            signal = store.wakes.raise_signal({"thread_id": thread_id}, blocking=False)
            assert signal.status == "pending"
        return
    result = queue_owned_background_message(host, actor=actor, target=store.threads.require(thread_id),
        text="原授权消息", operation_key="original-message", input_kind="guidance")
    assert result is not None
    assert [item.reason for item in store.wakes.pending()] == ["session_message"]


def test_independent_nonblocking_wake_uses_same_admission_file(idle_worker):
    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    writer = """
import sys
from agent_py_agent.agent.conversation.store import ConversationStore
store = ConversationStore(sys.argv[1], initialize=False)
print("ready", flush=True)
assert input() == "publish"
try:
    store.wakes.raise_signal({"thread_id": sys.argv[2]}, blocking=False)
except BlockingIOError:
    print("admission busy")
else:
    raise SystemExit("wake published while another process holds admission")
"""
    with subprocess.Popen(
        [sys.executable, "-B", "-c", writer, str(store.storage.root), thread_id],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as child, ThreadPoolExecutor(max_workers=1) as reader:
        try:
            ready = reader.submit(child.stdout.readline)
            assert ready.result(timeout=120).strip() == "ready"
            with lifecycle.background_identity_transition(store, thread_id):
                stdout, stderr = child.communicate("publish\n", timeout=15)
            assert child.returncode == 0, stderr
            assert stdout.strip() == "admission busy"
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    _assert_empty(store, thread_id)


def _native_bind(host, thread_id, monkeypatch, *, interval=0):
    from argparse import Namespace

    from agent_py_agent.cli import background_main_agent

    monkeypatch.setattr(background_main_agent, "make_agent", lambda _args: host)
    args = Namespace(thread_id=thread_id, task_id="native-bind", goal="原任务",
                     progress_interval_seconds=interval, now=None, route_channel="internal",
                     route_target="", json=True)
    return lambda: background_main_agent.cmd_background_main_agent_bind_task(args)


@pytest.mark.parametrize("interval", [0, 60])
def test_native_bind_rejects_retired_without_orphan_link(idle_worker, monkeypatch, interval):
    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    bind = _native_bind(host, thread_id, monkeypatch, interval=interval)
    assert lifecycle.retire_idle_background_identity(host, thread_id, now=time.time() + 49 * 3600)
    before = store.storage.thread_path(thread_id).read_bytes()

    with pytest.raises(BusinessError) as failure:
        bind()

    assert (failure.value.error_code, failure.value.effect_outcome) == ("AGENT_NOT_AVAILABLE", "not_started")
    assert store.tasks.load("native-bind") is None
    assert not store.storage.task_path("native-bind").exists()
    assert store.storage.thread_path(thread_id).read_bytes() == before
    _assert_empty(store, thread_id)


def test_native_bind_in_flight_keeps_background_identity_live(idle_worker, monkeypatch):
    from agent_py_agent.agent.conversation import store_tasks

    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    bind = _native_bind(host, thread_id, monkeypatch)
    admitted, release = Event(), Event()
    original = store_tasks._merged_task_link

    def pause(*args, **kwargs):
        assert lifecycle.background_identity_admission_held(store, thread_id)
        admitted.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(store_tasks, "_merged_task_link", pause)
    now = time.time() + 49 * 3600
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(bind)
        try:
            assert admitted.wait(10)
            assert not lifecycle.retire_idle_background_identity(host, thread_id, now=now)
        finally:
            release.set()
        assert pending.result(timeout=10) == 0

    assert store.tasks.load("native-bind").status == "active"
    assert "native-bind" in store.threads.require(thread_id).active_task_ids
    assert not lifecycle.retire_idle_background_identity(host, thread_id, now=now)


def test_native_bind_with_stale_snapshot_cannot_write_after_idle_commit(idle_worker, monkeypatch):
    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    bind = _native_bind(host, thread_id, monkeypatch)
    at_cas, saw_stale, release = Event(), Event(), Event()
    original_commit = lifecycle._commit_background_identity_state
    original_require = store.threads.require
    stale = original_require(thread_id)

    def pause(*args, **kwargs):
        at_cas.set()
        assert release.wait(10)
        return original_commit(*args, **kwargs)

    def require(identifier):
        if not saw_stale.is_set():
            saw_stale.set()
            return stale
        return original_require(identifier)

    monkeypatch.setattr(lifecycle, "_commit_background_identity_state", pause)
    monkeypatch.setattr(store.tasks, "_require_thread", require)
    now = time.time() + 49 * 3600
    with ThreadPoolExecutor(max_workers=2) as pool:
        retirement = pool.submit(lifecycle.retire_idle_background_identity, host, thread_id, now=now)
        try:
            assert at_cas.wait(10)
            pending = pool.submit(bind)
            assert saw_stale.wait(10)
        finally:
            release.set()
        assert retirement.result(timeout=10)
        with pytest.raises(BusinessError, match="AGENT_NOT_AVAILABLE") as failure:
            pending.result(timeout=10)

    assert failure.value.effect_outcome == "not_started"
    assert store.tasks.load("native-bind") is None
    assert "native-bind" not in original_require(thread_id).active_task_ids


def test_already_terminal_native_bind_replay_is_read_only_after_retirement(idle_worker, monkeypatch):
    host, _, _, view = idle_worker
    store = host.conversation_store
    thread_id = view["agent_id"]
    store.tasks.bind({"thread_id": thread_id, "task_id": "native-bind", "goal": "原任务", "status": "done"})
    assert lifecycle.retire_idle_background_identity(host, thread_id, now=time.time() + 49 * 3600)
    task_path, thread_path = store.storage.task_path("native-bind"), store.storage.thread_path(thread_id)
    before = (task_path.read_bytes(), thread_path.read_bytes())

    assert _native_bind(host, thread_id, monkeypatch)() == 0

    assert (task_path.read_bytes(), thread_path.read_bytes()) == before
    assert store.tasks.load("native-bind").status == "done"
