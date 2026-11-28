from __future__ import annotations

import threading
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path

import pytest

from agent_py_agent.agent import assets
from agent_py_agent.agent.assets import workspace_assets
from agent_py_agent.agent.scheduler import due_index, repository
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
    SchedulerStateError,
)


def _repository(root):
    return SchedulerRepository(
        root / "data" / "scheduler", owner_provider="local", owner_kind="user",
        owner_id="local/alice", due_index=due_index.SchedulerDueIndex(root / "due.sqlite3"),
    )


def _job(repo, name="periodic"):
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name=name, prompt="合成检查", thread_id="thread_a",
        schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 0},
    ))
    return job


def _claim(repo, job, now, duration):
    reserved = repo.reserve_manual_run(job["job_id"], now=now - 3)
    run = repo.claim_run(reserved["run_id"], lease_seconds=duration, now=now)
    assert run is not None
    return run


def _renew(repo, run, *, now, lease_seconds):
    return repo.heartbeat_run(run["run_id"], run["claim_id"], lease_seconds=lease_seconds, now=now)


def test_incremental_minimum_and_legacy_claim_identity(tmp_path):
    repo = _repository(tmp_path)
    now = 1_700_000_000.0
    first = _claim(repo, _job(repo, "first"), now, 10)
    second = _claim(repo, _job(repo, "second"), now, 20)
    assert repo.due_index.next_due_at(repo.due_owner) == now + 10

    repo._claim_clock.path.unlink()  # 兼容升级前仅有 store.json 的 owner。
    assert _renew(repo, first, now=now + 1, lease_seconds=30)
    assert repo.due_index.next_due_at(repo.due_owner) == now + 20
    fresh = _repository(tmp_path)
    assert fresh._store_snapshot(readonly=True)["runs"][first["run_id"]]["claim_expires_at"] == now + 31

    assert _renew(repo, second, now=now + 2, lease_seconds=35)
    assert repo.due_index.next_due_at(repo.due_owner) == now + 31
    effective = fresh._store_snapshot()["runs"][second["run_id"]]
    assert effective["claim_expires_at"] == now + 37
    assert effective["updated_at"] == now + 2

    assert repo.release_run_claim(first["run_id"], first["claim_id"], now=now + 3)
    replacement = repo.claim_run(first["run_id"], lease_seconds=40, now=now + 4)
    assert replacement["claim_epoch"] > first["claim_epoch"]
    assert not _renew(repo, first, now=now + 5, lease_seconds=300)
    assert not repo.release_run_claim(first["run_id"], first["claim_id"], now=now + 5)
    repo.finish_run(second["run_id"], second["claim_id"], SchedulerRunFinish(status="done", now=now + 6))
    assert not _renew(repo, second, now=now + 7, lease_seconds=300)
    assert fresh._store_snapshot(readonly=True)["runs"][replacement["run_id"]]["claim_expires_at"] == now + 44
    assert repo.due_index.next_due_at(repo.due_owner) == now + 44


@pytest.mark.parametrize("definitions,history_bytes", [(1, 0), (64, 32_000), (1024, 1_000_000)])
def test_warm_renewal_writes_only_clock_pages(tmp_path, monkeypatch, definitions, history_bytes):
    repo = _repository(tmp_path)
    job = _job(repo)
    now = 1_700_000_000.0
    run = _claim(repo, job, now, 30)
    with repo._mutation_scope() as (store, admission):
        for i in range(1, definitions):
            identifier = f"job_extra_{i}"
            store["jobs"][identifier] = {**deepcopy(job), "job_id": identifier, "prompt": "x" * 512}
        repo._write_store_unlocked(store, admission)
    if history_bytes:
        repo.history_path.write_bytes(b" " * history_bytes)
    store_before = repo.store_path.read_bytes(), repo.store_path.stat().st_mtime_ns
    history_before = repo.history_path.read_bytes() if repo.history_path.exists() else None
    observed = []
    real_renew = repo._claim_clock.renew

    def measure(conn, *args):
        before = conn.total_changes
        changed = real_renew(conn, *args)
        journal = Path(str(repo._claim_clock.path) + "-journal")
        observed.append((conn.total_changes - before, journal.stat().st_size if journal.exists() else 0))
        return changed

    def unexpected(*args, **kwargs):
        raise AssertionError("热续租读取或重写了定义/历史")

    monkeypatch.setattr(repo._claim_clock, "renew", measure)
    monkeypatch.setattr(repository, "_read_store_bytes", unexpected)
    monkeypatch.setattr(repository, "write_json_file_atomic_unlocked", unexpected)
    monkeypatch.setattr(repo, "_new_history_rows_unlocked", unexpected)
    monkeypatch.setattr(due_index, "_due_components", unexpected)

    assert _renew(repo, run, now=now + 1, lease_seconds=60)
    assert _renew(repo, run, now=now + 1, lease_seconds=60)
    assert observed[0][0] == 1 and 0 < observed[0][1] <= 32_768
    assert observed[1] == (0, 0)
    assert store_before == (repo.store_path.read_bytes(), repo.store_path.stat().st_mtime_ns)
    assert history_before == (repo.history_path.read_bytes() if repo.history_path.exists() else None)
    with closing(repo._claim_clock.connect()) as conn:
        plan = conn.execute("EXPLAIN QUERY PLAN SELECT MIN(expires_at) FROM claim_clock").fetchall()
    assert any("claim_clock_due" in row[-1] for row in plan)
    print(f"L30 definitions={definitions} history_bytes={history_bytes} sqlite_rows_and_journal_bytes={observed}")


@pytest.mark.parametrize("trigger", ["due", "manual", "event"])
def test_reserve_completes_while_other_thread_holds_asset_root(tmp_path, trigger):
    if trigger == "event":
        from agent_py_agent.tests.test_scheduler_event_sources import create, event

        repo = SchedulerRepository(
            tmp_path / "data" / "scheduler", owner_provider="feishu", owner_kind="group",
            owner_id="feishu/groups/group-1",
        )
        job = create(repo)
        assert repo.accept_source_event(event(), now=1000)["status"] == "accepted"
    else:
        repo = _repository(tmp_path)
        job = _job(repo)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    result = []

    def hold_root():
        with assets.asset_root_lock(tmp_path):
            entered.set()
            release.wait(10)

    def reserve():
        try:
            if trigger == "due":
                result.extend(repo.reserve_due_runs(now=float(job["next_run_at"])))
            elif trigger == "event":
                result.extend(repo.reserve_event_runs(now=1000))
            else:
                result.append(repo.reserve_manual_run(job["job_id"]))
        finally:
            finished.set()

    writer = threading.Thread(target=hold_root)
    reader = threading.Thread(target=reserve)
    writer.start()
    try:
        assert entered.wait(5)
        reader.start()
        assert finished.wait(4), "预约不应等待资产根锁"
        assert [run["job_id"] for run in result] == [job["job_id"]]
    finally:
        release.set()
        writer.join(5)
        if reader.ident is not None:
            reader.join(5)


def test_read_missing_busy_pending_distinct_and_resume(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    assert repo.list_jobs() == ([], [])
    assert not repo.store_path.exists()
    assert not repo._claim_clock.path.exists()

    @contextmanager
    def busy(*args):
        raise assets.AssetLockBusy("asset root busy")
        yield

    with monkeypatch.context() as patch:
        patch.setattr(workspace_assets, "_read_lock", busy)
        with pytest.raises(SchedulerStateError) as error:
            repo.list_jobs()
        assert error.value.error_code == "SCHEDULER_STORE_BUSY"
        assert error.value.details["effect_outcome"] == "not_started"

    job = _job(repo)
    paused = repo.pause_job(job["job_id"], expected_version=job["version"])
    restarted = _repository(tmp_path)
    resumed = restarted.resume_job(job["job_id"], expected_version=paused["version"])
    assert resumed["status"] == "active"
    assert restarted.due_index.next_due_at(repo.due_owner) == resumed["next_run_at"]


def test_first_renewal_rolls_back_clock_bootstrap_when_quota_denies(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space.owner_quota import (
        OwnerQuotaAdmission,
        OwnerQuotaUnavailable,
    )

    repo = _repository(tmp_path)
    now = 1_700_000_000.0
    run = _claim(repo, _job(repo), now, 30)
    repo._claim_clock.path.unlink()
    prior = repo.store_path.read_bytes()
    due = repo.due_index.next_due_at(repo.due_owner)

    attempts = []

    def deny_clock(_self, changes, **kwargs):
        change, = changes
        assert change.path == repo._claim_clock.path
        attempts.append(change.final_size)
        if len(attempts) > 1:
            raise OwnerQuotaUnavailable("synthetic clock quota unavailable")

    monkeypatch.setattr(OwnerQuotaAdmission, "check", deny_clock)
    with pytest.raises(OwnerQuotaUnavailable):
        _renew(repo, run, now=now + 1, lease_seconds=60)
    assert attempts[0] == repo._claim_clock.BOOTSTRAP_BYTES < attempts[1]
    assert repo._claim_clock.path.stat().st_size == attempts[0]
    with closing(repo._claim_clock.connect()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    assert repo.store_path.read_bytes() == prior
    assert repo.due_index.next_due_at(repo.due_owner) == due
    assert repo.get_active_run(run["run_id"])["claim_expires_at"] == now + 30


def test_manual_reservation_verifies_targets_again_at_commit(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    job = _job(repo)
    admit = repo._target_admission

    @contextmanager
    def retarget(candidate):
        with admit(candidate):
            with repo._mutation_scope() as (store, admission):
                store["jobs"][job["job_id"]]["thread_id"] = "replacement-thread"
                repo._write_store_unlocked(store, admission)
            yield

    monkeypatch.setattr(repo, "_target_admission", retarget)
    with pytest.raises(repository.SchedulerConflictError) as caught:
        repo.reserve_manual_run(job["job_id"])
    assert caught.value.error_code == "SCHEDULER_BACKGROUND_TARGET_UNVERIFIED"
    assert caught.value.details["effect_outcome"] == "not_started"
    assert repo._store_snapshot()["runs"] == {}
