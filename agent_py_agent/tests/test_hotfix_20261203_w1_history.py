"""独立维护车道追赶调度历史与首条准入的行为回归。"""

import json
import logging
import time

import pytest

from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, _dispatch_queued_runs
from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex
from agent_py_agent.agent.scheduler.repository import (
    SchedulerHistoryIndexPending,
    SchedulerRepository,
    SchedulerRunFinish,
    scheduler_tick_deadline,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_maintenance import advance_scheduler_history_slice
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES
from agent_py_agent.tests.test_scheduler_service import _create, _setup


def test_owner_lane_replays_ten_thousand_rows_and_unblocks_first_dispatch(tmp_path, caplog):
    store, thread, _ = _setup(tmp_path)
    home = home_paths(tmp_path / "home")
    home = home_paths_with_owner(home, resolve_owner_home(home.root, OwnerIdentity("feishu", "user", "user-1")))
    repo = SchedulerRepository(
        home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind, owner_id=home.owner_id,
    )
    service = SchedulerService(repo, conversation_store=store)
    old_job = _create(repo, thread.thread_id, name="old run")
    old_run = repo.reserve_manual_run(old_job["job_id"], now=900)
    claim = repo.claim_run(old_run["run_id"], lease_seconds=30, now=905)
    repo.finish_run(old_run["run_id"], claim["claim_id"], SchedulerRunFinish(
        status="done", response="x" * 128, now=906,
    ))
    repo.delete_job(old_job["job_id"], expected_version=None, now=920)
    due = _create(repo, thread.thread_id, name="first due run")
    # 另一仓库模拟重启读回，没有本仓库新预约时持有的历史边界。
    reader = SchedulerRepository(
        home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind, owner_id=home.owner_id,
    )
    cold_service = SchedulerService(reader, conversation_store=store)
    repo._history_index.path.unlink()
    terminal = json.loads(repo.history_path.read_bytes())
    with repo.history_path.open("wb") as stream:
        for sequence in range(10_000):
            record = {**terminal, "run_id": f"srun_{sequence:032x}"}
            stream.write((json.dumps(record, sort_keys=True) + "\n").encode())
    size = repo.history_path.stat().st_size
    assert size > 10_000_000
    assert not repo._history_index.path.exists()

    def dispatch(current=service):
        deadline = time.monotonic() + 2
        page = SchedulerTickPage(deadline, limit=8)
        with scheduler_tick_deadline(deadline):
            return _dispatch_queued_runs(current, now=1000, limit=8, page=page)

    deadline = time.monotonic() + 2
    with scheduler_tick_deadline(deadline):
        [queued] = repo.reserve_due_runs(now=1000, limit=8, page=SchedulerTickPage(deadline, limit=8))
    assert queued["job_id"] == due["job_id"]
    with pytest.raises(SchedulerHistoryIndexPending):
        dispatch(cold_service)
    assert not store.wakes.pending()

    # 同一条预约在原仓库无需等一万行回填。追平后仍只可重用这份唤醒。
    [before_rebuild] = dispatch()
    assert repo.get_active_run(queued["run_id"])["wake_signal_id"] == before_rebuild

    assert repo._history_index.checkpoint().status == {"complete": False, "cursor": 0, "size": size, "generation": 0}
    assert not repo._history_index.path.exists(), "只读状态不能创建 v2 索引"
    # 期间不跑调度相位。只调用 owner 维护车道，每片重新取得持久续点。
    previous, cursor = None, 0
    with caplog.at_level(logging.INFO):
        for slice_number in range(128):
            receipt = advance_scheduler_history_slice(home, previous=previous, log_interval_seconds=60.0, now=10.0)
            assert 0 <= receipt.status["cursor"] - cursor <= STORAGE_LANE_SLICE_BYTES
            cursor = receipt.status["cursor"]
            previous = receipt
            if slice_number == 0:
                assert receipt.history_pending and receipt.progressed
            if not receipt.history_pending:
                break
        else:
            pytest.fail(f"owner lane did not finish after 128 slices: {previous}")

    assert receipt.status == repo._history_index.checkpoint().status
    assert receipt.status["complete"] and receipt.status["cursor"] == size
    rows, errors = repo.history(limit=1)
    assert rows and not errors
    for status in ("PENDING", "COMPLETE"):
        assert sum(f"SCHEDULER_HISTORY_INDEX_{status}" in r.message for r in caplog.records) == 1
    assert len(dispatch()) == 1
    assert dispatch(cold_service) == [before_rebuild]
    [signal] = store.wakes.pending()
    assert signal.wake_signal_id == before_rebuild
    assert signal.metadata["scheduler_run_id"] == queued["run_id"]


def test_small_append_is_left_to_scheduler_slice_and_logs_pending_on_cadence(tmp_path, caplog, monkeypatch):
    home = home_paths(tmp_path)
    repo = SchedulerRepository(home.owner_scheduler_dir, owner_provider=home.owner_provider,
                               owner_kind=home.owner_kind, owner_id=home.owner_id)
    source = repo.history_path
    source.write_bytes(b'{"run_id":"srun_old"}\n')
    initial = advance_scheduler_history_slice(home, log_interval_seconds=60.0, now=0.0)
    assert initial.status["complete"]

    maintain = SchedulerHistoryIndex.maintain

    def forbid_rebuild(*_args, **_kwargs):
        pytest.fail("小追加欠账应留给调度器自己的增量回填")

    with source.open("ab") as stream:
        stream.write(b'{"run_id":"srun_new"}\n')
    with caplog.at_level(logging.INFO), monkeypatch.context() as patch:
        patch.setattr(SchedulerHistoryIndex, "maintain", forbid_rebuild)
        result = initial
        for now in (1.0, 30.0, 60.0, 61.0):
            result = advance_scheduler_history_slice(home, previous=result, log_interval_seconds=60.0, now=now)
            assert result.history_pending and not result.progressed
    assert sum("SCHEDULER_HISTORY_INDEX_PENDING" in r.message for r in caplog.records) == 2

    assert maintain(repo._history_index, max_bytes=0, deadline=0)["complete"]
    result = advance_scheduler_history_slice(home, previous=result, log_interval_seconds=60.0, now=62.0)
    assert result.status["complete"]
