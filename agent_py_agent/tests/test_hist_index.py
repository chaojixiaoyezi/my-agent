"""共享位置索引与调度历史在旧记录多十倍时的文件调用数。"""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.scheduler import repository
from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls
from agent_py_agent.tests.test_m1_post_storm_quiet import BOTH, _owner
from agent_py_agent.tests.test_scheduler_service import _create


# 函数用途: 同时统计审计事件和没有审计事件的路径、句柄查询。
@contextmanager
def _calls(root):
    counts = Counter()

    stat, lstat, fstat = os.stat, os.lstat, os.fstat

    # 函数用途: 同时覆盖目录描述符下的相对查询。
    def stat_path(path, *, dir_fd=None, follow_symlinks=True):
        counts["stat"] += 1
        return stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    # 函数用途: 单列不跟随链接的查询。
    def lstat_path(path, *, dir_fd=None):
        counts["lstat"] += 1
        return lstat(path, dir_fd=dir_fd)

    # 函数用途: 记录对已打开文件的身份复核。
    def fstat_fd(fd):
        counts["fstat"] += 1
        return fstat(fd)

    with pytest.MonkeyPatch.context() as patch, _count_owner_fs_calls(root) as events:
        patch.setattr(os, "stat", stat_path)
        patch.setattr(os, "lstat", lstat_path)
        patch.setattr(os, "fstat", fstat_fd)
        yield counts
    counts.update(event.partition(":")[0] for event in events)


# 函数用途: 在真实调度账本中留下退避任务、可选的在跑租约和成批墓碑。
def _book(root, kind, old, running):
    _, repo, service, thread = _owner(root, kind)
    gone = _create(repo, thread, name="gone")
    repo.delete_job(gone["job_id"], expected_version=gone["version"], now=901)
    live = _create(repo, thread, name="backoff")
    claim = None
    if running:
        job = _create(repo, thread, name="running")
        run = repo.reserve_manual_run(job["job_id"], now=940)
        claim = repo.claim_run(run["run_id"], now=run["dispatch_after"], lease_seconds=120)
        repo.mark_run_running(run["run_id"], claim["claim_id"], now=990)
    data = json.loads(repo.store_path.read_bytes())
    row = data["jobs"].pop(gone["job_id"])
    assert row["status"] == "deleted"
    for number in range(old):
        key = f"{gone['job_id'][:-4]}{number:04d}"
        data["jobs"][key] = {**row, "job_id": key, "prompt": "旧巡检的说明" * 60}
    data["jobs"][live["job_id"]]["backoff_until"] = 1050.0
    if running:
        data["jobs"][job["job_id"]]["next_run_at"] = 5000.0
    draft = repo.store_path.with_suffix(".draft")
    draft.write_text(json.dumps(data, ensure_ascii=False))
    draft.replace(repo.store_path)
    return repo, service, live, claim


# 函数用途: 旧写者只追加原件，索引保留上一次的进度。
def _append_history(repo, job, old):
    run = repository._reserved_run(job, trigger="due", scheduled_for=400, dispatch_after=400, now=400)
    receipt = repository._terminal_run_payload(run, repository.SchedulerRunFinish(status="done", now=406), now=406)
    with repo.history_path.open("ab") as stream:
        for number in range(old):
            receipt["run_id"] = f"srun_{number:032x}"
            stream.write((json.dumps(receipt) + "\n").encode())
    assert not repo._history_index.checkpoint().complete


# 函数用途: 依次执行原车道预算内的工作，等监督页交回后再推进。
def _settle(service):
    for _ in range(160):
        assert not service.prepare_tick_slice(now=1010, deadline=time.monotonic() + 1, limit=16, direct_history=True)
        future = service.round_supervision.future
        if future is not None:
            future.result(timeout=10)
        elif not service.tick_slice_pending():
            return
    pytest.fail("调度续片未结束")


# 函数用途: 一次规划先查空闲，未空闲才送完整调度拍，记录存储调用与原账解析。
def _visits(root, service, visits):
    repo = service.repository
    full, reads = 0, []
    original = repo._load_store_from_bytes_unlocked
    with pytest.MonkeyPatch.context() as patch, _calls(root) as calls:
        patch.setattr(repo, "_load_store_from_bytes_unlocked", lambda raw: reads.append(len(raw)) or original(raw))
        for _ in range(visits):
            if not service.tick_slice_idle(now=1011):
                full += 1
                _settle(service)
    return full, sum(calls.values()), sum(reads)


# 函数用途: 提醒扫描先结束，历史后来才补齐。活租约仍每拍查，已扫完的墓碑无需再解码。
@BOTH
@pytest.mark.parametrize("running", (False, True), ids=("backoff", "running"))
def test_schedule_after_history_catches_up(tmp_path, kind, running, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    monkeypatch.setattr(repository, "cache_entry_trustworthy", lambda ns: True)
    costs, periodic = [], []
    for old in (300, 3000):
        root = tmp_path / str(old)
        repo, service, job, claim = _book(root, kind, old, running)
        _settle(service)
        assert service.tick_slice_idle(now=1010) is not running
        _append_history(repo, job, old)
        assert not service.tick_slice_idle(now=1010)
        _settle(service)
        assert repo._history_index.checkpoint().complete
        # 完成字节回填之后还要退役旧索引，下一次恢复页才有齐全的终态检查依据。
        for _ in range(8):
            _settle(service)
            if repo._history_maintenance_complete and (not running or repo._recovery_history_absent):
                break
        assert repo._history_maintenance_complete and (not running or repo._recovery_history_absent)
        costs.append(_visits(root, service, 4))
        service._tick_progress._attention_scan_after = 0
        periodic.append(_visits(root, service, 1))
        if running:
            other = repository.SchedulerRepository(
                repo.root, owner_provider=repo.owner["provider"], owner_kind=repo.owner["kind"], owner_id=repo.owner["id"],
            )
            assert other.heartbeat_run(claim["run_id"], claim["claim_id"], lease_seconds=180, now=1012)
            renewed = []
            lookup = repo._claim_clock.apply_selected_renewals

            # 函数用途: 现查旧进程单独写入的租约，不能靠后续查询碰巧读到。
            def check_clock(rows, ids, *, deadline):
                current = lookup(rows, ids, deadline=deadline)
                renewed.append(current[claim["run_id"]]["claim_expires_at"])
                return current

            with monkeypatch.context() as patch:
                patch.setattr(repo._claim_clock, "apply_selected_renewals", check_clock)
                _settle(service)
            assert renewed == [1192]
            stopped = []
            service.cancellation_handler = lambda row: stopped.append(row["run_id"])
            current = other.get_job(claim["job_id"])
            other.cancel_job_runs(claim["job_id"], expected_version=current["version"])
            _settle(service)
            assert stopped == [claim["run_id"]]
        else:
            assert service.tick_slice_idle(now=1049)
        assert not service.tick_slice_idle(now=1050)
    print(kind, running, costs, "periodic", periodic)
    assert [full for full, _, _ in costs] == ([4, 4] if running else [0, 0])
    assert costs[1][1] <= costs[0][1] + 8
    assert not any(size for _, _, size in costs)
    assert periodic[1][1] <= periodic[0][1] + 8
    assert not any(size for _, _, size in periodic)
