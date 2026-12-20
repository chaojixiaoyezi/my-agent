"""同 owner 调度拍只共享候选发现，提交、续租和外部义务仍按各自权威复核。"""
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerStoreBusyError,
    scheduler_tick_deadline,
)
from agent_py_agent.agent.scheduler.service import SchedulerService


@pytest.fixture(params=["local", "feishu"])
def case(tmp_path, request):
    local = request.param == "local"
    who = "local/main" if local else "providers/feishu/users/ou_tick"
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "channel": request.param, "channel_conversation_id": "chat", "channel_user_id": who,
        "canonical_user_id": who, "now": 900,
    })
    options = dict(owner_provider=request.param, owner_kind="main" if local else "user", owner_id=who)
    repo = SchedulerRepository(tmp_path / "data" / "scheduler", **options)
    service = SchedulerService(repo, conversation_store=store, cancellation_handler=lambda run: None)
    # 和 Gateway 一样保留监督、历史、通知阶段，不能依赖整个 owner 空闲的旧捷径。
    service.round_supervision = SimpleNamespace(future=None, tick=lambda now, page: None)

    def create(repository, name, due):
        return repository.create_job(SchedulerJobCreateRequest(
            name=name, prompt="合成任务", thread_id=thread.thread_id, source_request_id=name, now=900,
            schedule={"kind": "every", "every_seconds": 600, "anchor_at": due, "timezone": "UTC"},
        ))[0]

    job = create(repo, "first", 1000)
    notifications = []

    def tick(now):
        ready = []
        service._tick_progress.run(
            service, now=now, deadline=time.monotonic() + 20, limit=16, ready_wake_ids=ready,
            notify=lambda: notifications.append(now),
        )
        return ready

    yield SimpleNamespace(repo=repo, other=SchedulerRepository(repo.root, **options), job=job, service=service,
                          tick=tick, create=create, notifications=notifications)
    service.monitor_pool.shutdown()


def _count(monkeypatch, repo, name):
    calls = []
    original = getattr(repo, name)

    def counted(*args, **kwargs):
        calls.append(name)
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, name, counted)
    return calls


def test_clean_phases_share_discovery_and_resume_at_due(case, monkeypatch):
    reads = _count(monkeypatch, case.repo, "_tick_store_source")
    generations = _count(monkeypatch, case.repo, "_claim_store_generation")
    assert case.tick(930) == []
    assert len(reads) == 1
    assert len(generations) <= 2
    calls = [_count(monkeypatch, case.repo, method) for method in (
        "waiting_run_id_page", "pending_cancellation_run_page", "recover_interrupted_executions",
        "reserve_due_runs", "reserve_event_runs", "dispatchable_run_page",
    )]
    assert case.tick(940) == []
    assert not any(calls)
    wake, = case.tick(1000)
    assert wake and case.notifications == [930, 940, 1000]
    run, = case.repo.queued_runs(now=1001)
    assert run["wake_signal_id"] == wake and run["job_id"] == case.job["job_id"]


def test_external_write_reopens_clean_phases_and_preserves_other_jobs(case):
    assert not case.tick(930)
    inserted = case.create(case.other, "inserted", 945)
    wake, = case.tick(946)
    run, = case.repo.queued_runs(now=946)
    assert run["job_id"] == inserted["job_id"] and run["wake_signal_id"] == wake
    assert case.repo.get_job(case.job["job_id"])["next_run_at"] == 1000
    assert case.tick(947) == [wake]  # 同一待领唤醒仍需返回给原消费者。
    assert case.repo.queued_runs(now=947) == [run]


def test_known_queued_work_honours_dispatch_timer_without_repreparing(case, monkeypatch):
    queued = case.repo.reserve_manual_run(case.job["job_id"], now=940)
    assert queued["dispatch_after"] > 940
    assert not case.tick(940)
    calls = _count(monkeypatch, case.repo, "dispatchable_run_page")
    assert not case.tick(940)
    assert not calls
    wake, = case.tick(queued["dispatch_after"])
    assert wake and case.repo.get_active_run(queued["run_id"])["wake_signal_id"] == wake


def test_old_source_still_fails_write_cas(case):
    with scheduler_tick_deadline(time.monotonic() + 20):
        old = case.repo._tick_store_source()
        inserted = case.create(case.other, "second", 950)
        with pytest.raises(SchedulerStoreBusyError, match="换代"):
            with case.repo._mutation_scope(source=old):
                pytest.fail("old generation admitted")
    assert case.repo.get_job(inserted["job_id"])["name"] == "second"


def test_claim_clock_renewal_without_store_change_is_observed(case):
    wake, = case.tick(1000)
    pending = case.service.conversation_store.wakes.pending_one(wake)
    claim = case.service.claim_wake(pending, now=1001, lease_seconds=30).claim
    case.repo.mark_run_running(claim.run_id, claim.claim_id, now=1002)
    assert not case.tick(1003)
    before = case.repo._claim_store_generation()
    assert case.other.heartbeat_run(claim.run_id, claim.claim_id, lease_seconds=90, now=1020)
    assert before == case.repo._claim_store_generation()
    assert not case.tick(1032)
    assert case.repo.get_active_run(claim.run_id)["claim_expires_at"] == 1110
    assert not case.repo.history_path.exists()


def test_supervision_witness_skips_only_stable_empty_discovery(case, monkeypatch):
    from agent_py_agent.agent.scheduler import dispatch, repository

    monkeypatch.setattr(repository, "cache_entry_trustworthy", lambda ns: True)
    monkeypatch.setattr(dispatch.cache_freshness, "cache_entry_trustworthy", lambda ns: True)

    def observe(now, page):
        page.store_witness = (case.repo, case.repo._claim_store_generation())

    case.service.round_supervision.tick = observe
    assert not case.tick(925)
    reads = _count(monkeypatch, case.repo, "_tick_store_source")
    assert not case.tick(930)
    assert not reads
    assert case.notifications == [925, 930]
    case.create(case.other, "dirty", 945)
    assert len(case.tick(946)) == 1
    assert reads


def test_concurrent_generation_during_decode_rejects_stale_publication(case, monkeypatch):
    # 创建任务的仓库已经装有提交快照。独立读者才会在本次读取中真正解码。
    reader = case.other
    load = reader._load_store_from_bytes_unlocked

    def concurrent_change(data):
        decoded = load(data)
        case.create(case.repo, "concurrent", 950)
        return decoded

    with monkeypatch.context() as patch:
        patch.setattr(reader, "_load_store_from_bytes_unlocked", concurrent_change)
        with pytest.raises(SchedulerStoreBusyError, match="换代"):
            reader._tick_store_source()
    assert reader._bounded_store_source is None
    assert len(case.tick(951)) == 1


def test_pending_continuation_not_consumed_by_empty_phase_index(case, monkeypatch):
    from agent_py_agent.agent.scheduler.dispatch import _OrderedKeySweep

    assert not case.tick(930)
    progress = case.service._tick_progress
    progress.after["event"] = _OrderedKeySweep(scan_complete=True)
    calls = _count(monkeypatch, case.repo, "reserve_event_runs")
    assert not case.tick(935)
    assert len(calls) == 1
    assert progress.after["event"] is None and not progress.pending()


def test_due_turn_observes_cancellation_published_during_waiting(case, monkeypatch):
    # 活跃运行刚完成等待检查，另一仓库才发布取消。不能等下拍才把取消交给原处理器。
    job = case.create(case.repo, "active", 2000)
    queued = case.repo.reserve_manual_run(job["job_id"], now=940)
    key = queued["run_id"]
    claim = case.repo.claim_run(key, now=queued["dispatch_after"], lease_seconds=600)
    case.repo.mark_run_running(key, claim["claim_id"], now=950)
    waiting = case.repo.waiting_run_id_page
    reserve = case.repo.reserve_due_runs
    events = []

    def cancel_after_waiting(page, **kwargs):
        yield from waiting(page, **kwargs)
        latest = case.other.get_job(job["job_id"])
        case.other.cancel_job_runs(job["job_id"], expected_version=latest["version"])
        events.append("requested")

    def reserve_due(**kwargs):
        events.append("reserve")
        return reserve(**kwargs)

    case.service.cancellation_handler = lambda run: events.append(run["run_id"])
    monkeypatch.setattr(case.repo, "waiting_run_id_page", cancel_after_waiting)
    monkeypatch.setattr(case.repo, "reserve_due_runs", reserve_due)
    case.tick(1000)
    assert events == ["requested", key, "reserve"]
    assert case.repo.get_active_run(key)["cancel_requested_at"]
