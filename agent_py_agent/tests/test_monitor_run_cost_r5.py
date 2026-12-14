"""合成双 owner：历史冷恢复不能改变领取权；只省去可重复的读取。"""
import json
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import append_private_jsonl_records_unlocked
from agent_py_agent.agent.io.sqlite_scope import sqlite_owner_lane
from agent_py_agent.agent.scheduler import dispatch, repository
from agent_py_agent.agent.scheduler.repository import (
    SchedulerHistoryIndexPending,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_scheduler_service import _create, _setup


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_cycle")],
                ids=["local", "feishu"])
def lab(request, tmp_path):
    identity = request.param
    home = resolve_owner_home(tmp_path / "home", identity)
    store, thread, _ = _setup(tmp_path / "chat")
    options = dict(owner_provider=identity.provider, owner_kind=identity.owner_kind,
                   owner_id=home.owner_id, due_owner_id=identity.owner_id)
    repo = SchedulerRepository(home.scheduler_dir, quota_enforcer=OwnerQuotaEnforcer(home.home_dir, max_bytes=0),
                               **options)
    job = _create(repo, thread.thread_id, name="巡检")
    service = SchedulerService(repo, conversation_store=store)
    yield SimpleNamespace(repo=repo, service=service, job=job, store=store,
                          other=SchedulerRepository(home.scheduler_dir, **options))
    service.monitor_pool.shutdown()


def _queued(lab):
    wake, = lab.service.enqueue_ready_runs(now=1000)
    signal = lab.store.wakes.pending_one(wake)
    run = lab.repo.get_active_run(signal.root_task_id)
    assert run["status"] == "queued" and run["wake_signal_id"] == wake
    return signal, run


def _receipt(run, when=1001):
    return repository._terminal_run_payload(
        run, SchedulerRunFinish(status="done", response="ok", now=when), now=when,
    )


def _fill(repo, run):
    row = _receipt(run)
    with repo.history_path.open("ab") as target:
        for i in range(384):
            record = dict(row, run_id=f"srun_{i:032x}", response="x" * 3072)
            target.write((json.dumps(record) + "\n").encode())
    assert repo.history_path.stat().st_size > repository._TICK_HISTORY_TAIL_MAX_BYTES


def _backfill(repo):
    for _ in range(32):
        if repo.maintain_history_index()["complete"]:
            return
    pytest.fail("有界回填未推进")


def _observe_reads(monkeypatch, lab):
    calls = []
    original = repository._history_membership_fallback

    def observe(path, ids, **options):
        calls.append((options.get("start", 0), options.get("max_bytes")))
        return original(path, ids, **options)

    def reject(*args, **kwargs):
        pytest.fail("领取路径不应在写锁内推进通用历史索引")

    monkeypatch.setattr(repository, "_history_membership_fallback", observe)
    assert lab.repo._history_read_index is not None
    monkeypatch.setattr(lab.repo._history_read_index, "advance", reject)
    return calls


@pytest.mark.parametrize("completed", [True, False])
def test_restored_history_retries_original_wake_without_early_claim(lab, monkeypatch, completed):
    signal, run = _queued(lab)
    repo = lab.repo
    _fill(repo, run)
    _backfill(repo)
    path = repo.history_path
    replaced = path.with_suffix(".replacement")
    replaced.write_bytes(path.read_bytes())
    if completed:
        with replaced.open("ab") as stream:
            stream.write((json.dumps(_receipt(run)) + "\n").encode())
    replaced.replace(path)
    before = path.read_bytes()
    calls = _observe_reads(monkeypatch, lab)
    result = lab.service.claim_wake(signal, now=1002)
    assert (result.status, result.reason_code) == ("busy", "SCHEDULER_HISTORY_INDEX_PENDING")
    assert not calls and path.read_bytes() == before
    assert repo.get_active_run(run["run_id"]) == run
    assert lab.store.wakes.pending_one(signal.wake_signal_id) is not None
    _backfill(repo)
    result = lab.service.claim_wake(signal, now=1003)
    if completed:
        assert result.claim is None and repo.get_active_run(run["run_id"]) is None
    else:
        assert result.status == "claimed" and result.claim.run["claim_epoch"] == 1
        assert lab.service.claim_wake(signal, now=1004).claim is None
    assert path.read_bytes() == before and not calls


def test_same_size_restore_is_not_an_append(lab):
    _, run = _queued(lab)
    repo = lab.repo
    _fill(repo, run)
    _backfill(repo)
    path = repo.history_path
    size = path.stat().st_size
    # 模拟原地恢复另一份相同长度的合成账本，首尾散列相同，中间一行已完成本轮。
    original = path.read_bytes()
    restored = original.replace(f"srun_{160:032x}".encode(), run["run_id"].encode())
    assert len(restored) == size and restored != original
    path.write_bytes(restored)
    with pytest.raises(SchedulerHistoryIndexPending):
        repo.claim_run(run["run_id"], lease_seconds=30, now=1003)
    assert repo.get_active_run(run["run_id"]) == run
    _backfill(repo)
    assert repo.claim_run(run["run_id"], lease_seconds=30, now=1004) is None
    assert repo.get_active_run(run["run_id"]) is None
    assert path.read_bytes() == restored


def test_claim_tail_honours_latest_receipt_and_json_escapes(lab, monkeypatch):
    _, run = _queued(lab)
    repo = lab.repo
    _fill(repo, run)
    _backfill(repo)
    start = repo.history_path.stat().st_size
    early, late = _receipt(run), _receipt(run, 1003)
    with repo.history_path.open("ab") as target:
        for record in (early, late):
            data = json.dumps(record).replace(run["run_id"], "\\u0073" + run["run_id"][1:])
            target.write((data + "\n").encode())
    calls = _observe_reads(monkeypatch, lab)
    assert repo.claim_run(run["run_id"], lease_seconds=30, now=1004) is None
    assert repo.get_active_run(run["run_id"]) is None
    assert repo.get_job(lab.job["job_id"])["last_run_at"] == 1003
    assert calls == [(start, repository._TICK_HISTORY_TAIL_MAX_BYTES)]


def test_history_changed_after_prefix_does_not_grant_a_claim(lab, monkeypatch):
    _, run = _queued(lab)
    repo = lab.repo
    _fill(repo, run)
    _backfill(repo)
    append_private_jsonl_records_unlocked(repo.history_path, [dict(_receipt(run), run_id="srun_other")])
    locate = repo._history_index.prefix_terminals

    def raced(*args, **options):
        result = locate(*args, **options)
        append_private_jsonl_records_unlocked(repo.history_path, [_receipt(run)])
        return result

    monkeypatch.setattr(repo._history_index, "prefix_terminals", raced)
    with pytest.raises(SchedulerHistoryIndexPending):
        repo.claim_run(run["run_id"], lease_seconds=30, now=1002)
    assert repo.get_active_run(run["run_id"]) == run


def test_history_connection_reuse_does_not_reuse_snapshot(lab, monkeypatch):
    _, run = _queued(lab)
    original = lab.repo._history_index
    item = _receipt(run)
    key = run["run_id"]
    original.append([dict(item, run_id="srun_previous")])
    _backfill(lab.repo)
    opens = []
    connect = original._connect

    def count(**options):
        if options.get("read_only"):
            opens.append(1)
        return connect(**options)

    monkeypatch.setattr(original, "_connect", count)
    with sqlite_owner_lane(lab.repo.root):
        assert original.membership([key]) == (frozenset(), True)
        lab.other._history_index.append([item])
        assert original.membership([key]) == (frozenset({key}), True)
        assert original.locate_terminals([key], lambda _: True, parser=lab.repo._parse_run)[key]["status"] == "done"
    assert original.membership([key]) == (frozenset({key}), True)
    assert len(opens) == 2


def test_only_live_lease_needs_renewal_lookup(lab, monkeypatch):
    _, run = _queued(lab)
    repo, key = lab.repo, run["run_id"]
    lookups = []
    apply = repo._claim_clock.apply_renewals

    def observe(store):
        lookups.append(len(store["runs"]))
        return apply(store)

    monkeypatch.setattr(repo._claim_clock, "apply_renewals", observe)
    assert repo.get_active_run(key) == run
    assert repo.get_active_run("srun_missing") is None
    assert not lookups
    claim = repo.claim_run(key, lease_seconds=30, now=1001)
    assert lab.other.heartbeat_run(key, claim["claim_id"], lease_seconds=90, now=1002)
    lookups.clear()
    assert repo.get_active_run(key)["claim_expires_at"] == 1092
    assert lookups == [1]


def test_idle_generation_proof_needs_no_second_read_and_reopens_on_change(lab, monkeypatch):
    monkeypatch.setattr(repository, "cache_entry_trustworthy", lambda _: True)
    monkeypatch.setattr(dispatch.cache_freshness, "cache_entry_trustworthy", lambda _: True)
    checked = []
    lab.service.round_supervision = SimpleNamespace(future=None, tick=lambda now, page: checked.append(now))
    reads = []
    original = lab.repo._tick_store_source

    def observe(**options):
        reads.append(1)
        return original(**options)

    def tick(now):
        ready = []
        lab.service._tick_progress.run(lab.service, now=now, deadline=time.monotonic() + 10, limit=16,
                                       notify=None, ready_wake_ids=ready)
        return ready

    monkeypatch.setattr(lab.repo, "_tick_store_source", observe)
    assert tick(940) == []
    assert reads == [1]
    assert tick(950) == []
    assert reads == [1] and checked == [940, 950]
    lab.other.reserve_manual_run(lab.job["job_id"], now=955)
    assert len(tick(961)) == 1 and len(reads) > 1
