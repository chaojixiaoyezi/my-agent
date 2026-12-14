"""冷 owner 的调度预约、历史原件核对和预热，不调用模型、外部服务或真实用户目录。"""
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common.json_io import append_private_jsonl_records_unlocked
from agent_py_agent.agent.common.keyed_heap import KeyedHeap
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, OwnerScopedAgentPool
from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler import repository as ledger
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, SchedulerTickProgress
from agent_py_agent.agent.scheduler.repository import (
    SchedulerHistoryIndexPending,
    SchedulerRepository,
    SchedulerRunFinish,
    scheduler_tick_deadline,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_scheduler_service import _create, _setup

MAIN = OwnerIdentity.local_main()
USER = OwnerIdentity.provider_user("feishu", "ou_warmlane")
BOTH = pytest.mark.parametrize("owner", (MAIN, USER), ids=("main", "feishu"))


def _open(root, owner):
    home = resolve_owner_home(root, owner)
    return SchedulerRepository(home.scheduler_dir, owner_provider=owner.provider, owner_kind=owner.owner_kind,
                               owner_id=home.owner_id, due_owner_id=owner.owner_id)


def _fixture(root, owner):
    store, thread, _ = _setup(root / "conversation-fixture")
    repo = _open(root, owner)
    job = _create(repo, thread.thread_id, name="温度检查")
    old = ledger._reserved_run(job, trigger="due", scheduled_for=400, dispatch_after=400, now=400)
    receipt = _receipt(old, now=406)
    append_private_jsonl_records_unlocked(repo.history_path, [receipt])
    assert not repo._history_index.checkpoint().complete
    return repo, store, job, receipt


def _receipt(run, now=1002):
    return ledger._terminal_run_payload(run, SchedulerRunFinish(
        status="done", response="ok", delivery_status="sent", now=now), now=now)


def _reserve(repo):
    deadline = time.monotonic() + 30
    with scheduler_tick_deadline(deadline):
        run, = repo.reserve_due_runs(now=1000, page=SchedulerTickPage(deadline, 16))
    return run


@BOTH
def test_unindexed_receipts_allow_new_slot_after_reopen_but_not_second_claim(tmp_path, owner):
    repo, _, _, _ = _fixture(tmp_path, owner)
    queued = _reserve(repo)
    repo = _open(tmp_path, owner)
    rid = queued["run_id"]
    with scheduler_tick_deadline(time.monotonic() + 30):
        admitted = repo.admit_run_dispatch(rid, now=1001, expected_queued=queued)
        assert admitted.run["dispatch_reserved"]
        assert repo.admit_run_dispatch(rid, now=1001, expected_queued=queued) is None
        assert repo.claim_run(rid, lease_seconds=60, now=1001, expected_queued=queued) is None
        claim = repo.claim_run(rid, lease_seconds=60, now=1001, expected_queued=admitted.run)
        assert claim["claim_epoch"] == 1
    restarted = _open(tmp_path, owner)
    with scheduler_tick_deadline(time.monotonic() + 30):
        assert restarted.claim_run(rid, lease_seconds=60, now=1002, expected_queued=admitted.run) is None
    assert not restarted._history_index.checkpoint().complete
    assert restarted._advance_history_index_slice(deadline=time.monotonic() + 30)["complete"]


@BOTH
def test_queued_crash_copy_cannot_override_unindexed_terminal(tmp_path, owner):
    repo, _, _, _ = _fixture(tmp_path, owner)
    queued = _reserve(repo)
    rid = queued["run_id"]
    append_private_jsonl_records_unlocked(repo.history_path, [_receipt(queued)])
    repo = _open(tmp_path, owner)
    with scheduler_tick_deadline(time.monotonic() + 30):
        assert repo.admit_run_dispatch(rid, now=1003, expected_queued=queued) is None
        assert repo.get_active_run(rid) is None
        assert repo.claim_run(rid, lease_seconds=30, now=1004, expected_queued=queued) is None
    assert repo.history_path.read_bytes().count(rid.encode()) >= 1
    assert len(repo.history_path.read_bytes().splitlines()) == 2


@BOTH
def test_early_misfire_reservation_checks_canonical_history_without_projection(tmp_path, owner):
    repo, _, job, _ = _fixture(tmp_path, owner)
    deadline = time.monotonic() + 30
    with scheduler_tick_deadline(deadline):
        repo.reserve_due_runs(now=1200, page=SchedulerTickPage(deadline, 16))
    assert repo.get_job(job["job_id"])["next_run_at"] == 1600
    assert json.loads(repo.history_path.read_bytes().splitlines()[-1])["status"] == "skipped"


@BOTH
@pytest.mark.parametrize("case", ["too_large", "wrong_owner", "wrong_job", "bad_row", "changed_source", "expired"])
def test_unprovable_receipt_keeps_original_run(tmp_path, owner, case):
    repo, _, _, old = _fixture(tmp_path, owner)
    queued = _reserve(repo)
    original = repo.store_path.read_bytes()
    if case == "too_large":
        append_private_jsonl_records_unlocked(repo.history_path, [
            {**old, "response": "x" * (ledger._TICK_HISTORY_TAIL_MAX_BYTES + 1)}])
    elif case == "bad_row":
        with repo.history_path.open("ab") as sink:
            sink.write(b'{"unfinished":\n')
    elif case == "wrong_owner":
        append_private_jsonl_records_unlocked(repo.history_path, [
            {**_receipt(queued), "owner": {**repo.owner, "id": "different-owner"}}])
    elif case == "wrong_job":
        append_private_jsonl_records_unlocked(repo.history_path, [{**_receipt(queued), "job_id": "job_other"}])
    elif case == "changed_source":
        assert repo._advance_history_index_slice(deadline=time.monotonic() + 30)["complete"]
        replaced = repo.root / "replacement.jsonl"
        replaced.write_bytes(repo.history_path.read_bytes())
        replaced.replace(repo.history_path)
    deadline = time.monotonic() + (-1 if case == "expired" else 30)
    with scheduler_tick_deadline(deadline), pytest.raises(SchedulerHistoryIndexPending):
        repo.admit_run_dispatch(queued["run_id"], now=1003, expected_queued=queued)
    assert repo.store_path.read_bytes() == original


@BOTH
def test_dispatch_precedes_repair_and_repair_keeps_making_progress(tmp_path, owner, monkeypatch):
    repo, store, job, _ = _fixture(tmp_path, owner)
    service = SchedulerService(repo, conversation_store=store)
    observed = []

    def advance(*, deadline):
        observed.append((len(store.wakes.pending()), deadline))
        return {"complete": False}

    monkeypatch.setattr(repo, "_advance_history_index_slice", advance)
    progress = SchedulerTickProgress()
    for n in range(3):
        ready = []
        progress.run(service, now=1001+n, deadline=time.monotonic() + 30, limit=8, notify=None,
                     ready_wake_ids=ready, direct_history=True)
        assert progress.phase == 0 and progress.history_pending
    assert [count for count, _ in observed] == [1, 1, 1]
    assert [w.metadata["scheduler_job_id"] for w in store.wakes.pending()] == [job["job_id"]]


@BOTH
def test_idle_retention_only_for_an_actual_near_round(tmp_path, owner):
    repo = _open(tmp_path, owner)
    home = resolve_owner_home(tmp_path, owner).home_dir

    def retained(now):
        read = discovery._RetirementRead(time.monotonic() + 30, home=home)
        return discovery._retirement_scheduler_present(home, read, now)

    assert not retained(999)
    job = _create(repo, "thread-warm", name="每日检查")
    assert not retained(939)
    assert retained(980)
    assert retained(1000)
    repo.pause_job(job["job_id"], expected_version=None, now=981)
    assert not retained(982)


def _hints(limit=8):
    hints = object.__new__(loops._OwnerWakeHints)
    hints._due_work_lock = nullcontext()
    hints._due_work_limit = limit
    hints._warm_due = KeyedHeap()
    hints._warm_latest = KeyedHeap()
    hints._warm_at = None
    hints._armed = {}
    hints._closed = False
    hints._closed_event = NS(is_set=lambda: False)
    hints.scheduled = {}
    hints.timer = NS(schedule=lambda key, due: hints.scheduled.update({key: due}))
    hints.index = NS(note_deadline=lambda *a, **kw: None)
    return hints


def _identity(owner):
    return owner.provider, owner.owner_kind, owner.owner_id


@BOTH
def test_due_change_warm_hint_does_not_advance_the_real_deadline(monkeypatch, owner):
    hints = _hints()
    monkeypatch.setattr(loops.time, "time", lambda: 900)
    key = _identity(owner)
    hints._publish(key, "scheduler_due", 1000)
    assert hints.scheduled[key, "scheduler_due"] == 1000
    assert hints.take_scheduler_warmups(now=939, limit=2) == []
    assert hints.take_scheduler_warmups(now=990, limit=2) == [(key, 1000)]
    assert hints.take_scheduler_warmups(now=990, limit=2) == []
    hints._publish(key, "scheduler_due", 1010)
    hints._publish(key, "scheduler_due", None)
    assert not hints.take_scheduler_warmups(now=1009, limit=2)
    hints._publish(key, "scheduler_due", 1011)
    assert not hints.take_scheduler_warmups(now=1011, limit=2)


def test_preheat_is_bounded_and_does_not_publish_or_build_main_twice(tmp_path, monkeypatch):
    hints = _hints(limit=4)
    monkeypatch.setattr(loops.time, "time", lambda: 980)
    for owner in (MAIN, USER):
        _create(_open(tmp_path, owner), "thread-warm", name="温度")
        hints._publish(_identity(owner), "scheduler_due", 1000)
    built = []
    pool = NS(peek=lambda owner: None, warm_if_room=built.append)
    sup = object.__new__(loops._BackgroundMainSupervisor)
    sup._registry = ActiveOwnerRegistry(max_owners=8)
    sup._base_agent = NS(config=NS(), home_paths=NS(root=tmp_path))
    sup._owner_pool, sup._owner_schedulers, sup._inflight = pool, {}, {}
    sup._ensure_managed_owner_pool = lambda: None
    sup._shutdown_control = NS(observe=lambda *_: nullcontext())
    sup._wake_hints = hints
    sup._settle_owner_warmups = lambda _pending: None
    submitted = []
    sup._get_owner_warmup_executor = lambda: NS(submit=lambda fn, *a: submitted.append((fn, a)))
    sup._sync_owner_schedulers()
    assert len(submitted) == 1 and not built
    for fn, args in submitted:
        fn(*args)
    assert built == [USER] and not sup._registry.has_members() and not sup._owner_schedulers
    assert not sup._registry.take_main_activity()
    hints._publish(_identity(USER), "scheduler_due", 1001)
    sup._sync_owner_schedulers()
    assert len(submitted) == 1
    for n in range(16):
        hints._publish(("feishu", "user", f"ou_capacity_{n}"), "scheduler_due", 1000+n)
    assert len(hints._warm_due) <= hints._due_work_limit
    assert len(hints.take_scheduler_warmups(now=990, limit=2)) == 2


@BOTH
def test_canonical_change_between_cold_proof_and_admission(tmp_path, owner, monkeypatch):
    repo, _, _, _ = _fixture(tmp_path, owner)
    queued = _reserve(repo)
    rid = queued["run_id"]
    proof = repo._dispatch_history_proof

    def complete_while_waiting(*args):
        checked = proof(*args)
        append_private_jsonl_records_unlocked(repo.history_path, [_receipt(queued)])
        return checked

    monkeypatch.setattr(repo, "_dispatch_history_proof", complete_while_waiting)
    with scheduler_tick_deadline(time.monotonic() + 30), pytest.raises(SchedulerHistoryIndexPending):
        repo.admit_run_dispatch(rid, now=1004, expected_queued=queued)
    assert repo.get_active_run(rid) == queued
    reopened = _open(tmp_path, owner)
    with scheduler_tick_deadline(time.monotonic() + 30):
        assert reopened.admit_run_dispatch(rid, now=1004, expected_queued=queued) is None
    assert reopened.get_active_run(rid) is None


@BOTH
def test_uninterrupted_due_pages_still_yield_history_a_slice(tmp_path, owner, monkeypatch):
    repo, store, _, _ = _fixture(tmp_path, owner)
    service = SchedulerService(repo, conversation_store=store)
    order = []

    def busy(_service, *, now, page, limit):
        order.append("dispatch")
        page.yield_after = True
        return []

    def catchup(*, deadline):
        order.append("repair")
        return {"complete": False}

    monkeypatch.setattr(dispatch, "_dispatch_queued_runs", busy)
    monkeypatch.setattr(repo, "_advance_history_index_slice", catchup)
    progress = SchedulerTickProgress()
    for step in range(8):
        progress.run(service, now=1001 + step, deadline=time.monotonic() + 30, limit=1, notify=None,
                     ready_wake_ids=[], direct_history=True)
    assert order == ["dispatch", "repair"] * 4


def test_bounded_heap_prefers_nearest_without_changing_authoritative_deadlines(monkeypatch):
    hints = _hints(limit=2)
    monkeypatch.setattr(loops.time, "time", lambda: 980)
    keys = [("feishu", "user", f"ou_capacity_{n}") for n in range(4)]
    deadlines = (1045, 1040, 1020, 1010)
    for key, due in zip(keys, deadlines, strict=True):
        hints._publish(key, "scheduler_due", due)
    assert len(hints._warm_due) == len(hints._warm_latest) == 2
    assert hints.take_scheduler_warmups(now=980, limit=1) == [(keys[3], 1010)]
    assert hints.take_scheduler_warmups(now=981, limit=1) == [(keys[2], 1020)]
    assert not hints._warm_due and not hints._warm_latest and hints._warm_at is None
    assert tuple(hints.scheduled[key, "scheduler_due"] for key in keys) == deadlines


@BOTH
def test_warmup_uses_only_idle_capacity_and_yields_first(tmp_path, owner):
    occupied = OwnerIdentity.provider_user("feishu", "ou_busy")
    urgent = OwnerIdentity.provider_user("feishu", "ou_urgent")
    pool = OwnerScopedAgentPool(NS(), tmp_path, max_agents=2)
    seen = []

    def build(config, root, user, workspace_roots):
        seen.append(user)
        if user == owner:  # 已经预留构建位置，模拟第二个预约和同一预约的并发提交。
            assert pool.gauges()["building_count"] == 1
            assert pool.warm_if_room(urgent) is None
            assert pool.warm_if_room(owner) is None
        return NS(owner=user)

    pool._builder = build
    live = pool.get(occupied)
    warmed = pool.warm_if_room(owner)
    assert warmed is pool.peek(owner) and pool.idle_scan_count() == 2
    used = pool._last_used.copy()
    assert pool.warm_if_room(occupied) is None
    assert pool.warm_if_room(urgent) is None
    assert used == pool._last_used
    assert pool.get(urgent) is pool.peek(urgent)
    assert seen == [occupied, owner, urgent]
    assert pool.peek(occupied) is live and pool.peek(owner) is None


@BOTH
def test_queued_hint_does_not_materialize_removed_or_retimed_work(tmp_path, owner):
    repo = _open(tmp_path, owner)
    job = _create(repo, "thread-future", name="预约")
    assert discovery.scheduler_warm_candidate(tmp_path, owner, now=980, due=1000)
    assert not discovery.scheduler_warm_candidate(tmp_path, owner, now=980, due=1005)
    repo.pause_job(job["job_id"], expected_version=None, now=981)
    assert not discovery.scheduler_warm_candidate(tmp_path, owner, now=982, due=1000)


@BOTH
@pytest.mark.parametrize("change", ("revoked", "shrink"))
def test_spare_publication_loses_reservation_without_evicting_anyone(tmp_path, owner, change):
    occupied = OwnerIdentity.provider_user("feishu", "ou_busy")
    pool = OwnerScopedAgentPool(NS(), tmp_path, max_agents=2)
    live, candidate = NS(), NS()
    retired = []
    pool._close_retired_agents = retired.extend

    def build(config, root, user, workspace_roots):
        if user == occupied:
            return live
        with pool._lock:
            if change == "revoked":
                pool._building.pop(_identity(user))
            else:
                pool._max_agents = 1
        return candidate

    pool._builder = build
    assert pool.get(occupied) is live
    assert pool.warm_if_room(owner) is None
    assert pool.peek(occupied) is live and pool.peek(owner) is None
    assert len(retired) == 1 and retired[0] is candidate
    assert pool.gauges()["total_live_instances"] == 1


@BOTH
@pytest.mark.parametrize("start_direct", [False, True])
def test_planner_lane_handoff_preserves_dispatch_cursor_and_one_history_turn(tmp_path, owner, monkeypatch, start_direct):
    repo, store, _, _ = _fixture(tmp_path, owner)
    service = SchedulerService(repo, conversation_store=store)
    progress = SchedulerTickProgress()
    order, marker = [], object()

    def dispatch_page(_service, *, now, page, limit):
        if page.after is None:
            order.append("pause")
            page.after = marker
            page.resume_phase = True
        else:
            assert page.after is marker
            order.append("resumed")
            page.after = None
        return []

    def planner(*, deadline):
        order.append("planner")
        return {"complete": False}

    def direct(*, deadline):
        order.append("direct")
        return {"complete": True}

    monkeypatch.setattr(dispatch, "_dispatch_queued_runs", dispatch_page)
    monkeypatch.setattr(repo, "_advance_history_index_slice", direct)
    service._gateway_history_repair = planner

    def advance(on_lane):
        progress.run(service, now=1001, deadline=time.monotonic() + 30, limit=8, notify=None,
                     ready_wake_ids=[], direct_history=on_lane)

    advance(start_direct)
    assert progress.after["dispatch"] is marker
    advance(not start_direct)
    assert order == (["pause", "resumed", "planner"] if start_direct else ["planner", "pause", "resumed"])
    assert progress.phase == 0 and progress.history_pending and not progress._phase_waits
    advance(True)
    advance(True)
    assert order[-3:] == ["pause", "resumed", "direct"]
    assert progress.phase == 0 and not progress.history_pending and not progress._phase_waits


@BOTH
def test_publication_crossing_slice_deadline_resumes_attach_without_touching_renewal(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

    store, thread, _ = _setup(tmp_path / "conversation-fixture")
    repo = _open(tmp_path, owner)
    due = repo.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    service = SchedulerService(repo, conversation_store=store)
    _create(repo, thread.thread_id, name="已续租的执行")
    active, = repo.reserve_due_runs(now=1000)
    claim = repo.claim_run(active["run_id"], lease_seconds=30, now=1001)
    _create(repo, thread.thread_id, name="发布后让出本片")
    queued, = repo.reserve_due_runs(now=1002)
    assert repo.heartbeat_run(active["run_id"], claim["claim_id"], lease_seconds=90, now=1003)
    projection = due.owner_due_projection(repo.due_owner, deadline=time.monotonic() + 1)
    clock = [time.monotonic()]
    published = []
    original_publish, original_dispatch = store.wakes.raise_signal, dispatch._dispatch_queued_runs

    def publish_then_expire(*args, **kwargs):
        signal = original_publish(*args, **kwargs)
        published.append(signal.wake_signal_id)
        clock[0] += 1
        return signal

    def unexpected(*args, **kwargs):
        pytest.fail("queued dispatch consulted the claim clock")

    def guarded_dispatch(*args, **kwargs):
        with monkeypatch.context() as guard:
            guard.setattr(repo._claim_clock, "apply_renewals", unexpected)
            guard.setattr(repo._claim_clock, "write_scope", unexpected)
            return original_dispatch(*args, **kwargs)

    def step(direct):
        return service.prepare_tick_slice(now=1004, deadline=clock[0] + 1, limit=16, direct_history=direct)

    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: clock[0])
        patch.setattr(store.wakes, "raise_signal", publish_then_expire)
        patch.setattr(dispatch, "_dispatch_queued_runs", guarded_dispatch)
        assert step(True) == []
        signal, = store.wakes.pending()
        assert signal.root_task_id == queued["run_id"]
        retained = service._tick_progress.after["dispatch"]
        assert retained.phase == "attach" and retained.wake_id == signal.wake_signal_id
        reserved = repo.get_active_run(queued["run_id"])
        assert reserved["dispatch_reserved"] and not reserved["wake_signal_id"]
        assert not service._tick_progress._phase_waits
        assert step(False) == [signal.wake_signal_id]

    assert published == [signal.wake_signal_id]
    assert [w.wake_signal_id for w in store.wakes.pending()] == published
    attached = repo.get_active_run(queued["run_id"])
    assert attached["wake_signal_id"] == signal.wake_signal_id and attached["claim_epoch"] == 0
    assert attached["dispatch_admitted"] and not attached.get("dispatch_reserved")
    assert due.owner_due_projection(repo.due_owner, deadline=time.monotonic() + 1) == projection
    assert repo.get_active_run(active["run_id"])["claim_expires_at"] == 1093
    assert repo.heartbeat_run(active["run_id"], claim["claim_id"], lease_seconds=90, now=1005)
    assert repo.get_active_run(active["run_id"])["claim_expires_at"] == 1095
