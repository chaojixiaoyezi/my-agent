"""共享位置索引与调度历史在旧记录多十倍时的文件调用数。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.scheduler import repository
from agent_py_agent.agent.user_space import home_index_rebuild
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)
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
        # 只数读了多少，不测限时：慢机器上一拍被切成两半，后半拍要重读一次账本。
        assert not service.prepare_tick_slice(now=1010, deadline=time.monotonic() + 60, limit=16, direct_history=True)
        future = service.round_supervision.future
        if future is not None:
            future.result(timeout=60)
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
            done, absent = repo._history_maintenance_complete, repo._recovery_history_absent
            # 历史还是空文件时就留过一份证明，要等到补齐以后重新核过的那一份。
            if done and (not running or absent and absent[0][2] == done):
                break
        else:
            pytest.fail("历史补齐后没有重新核对")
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


# 函数用途: 始终用共享目录内的规范户根，两个用户故意使用相同的任务和运行编号。
def _home(path, kind):
    owner = "local/main" if kind == "main" else "providers/feishu/users/ou_history"
    base = home_paths(path)
    return replace(base, owner_id=owner, owner_home_dir=base.root / "owners" / owner)


# 函数用途: 生成与工作区发布器相同的两种位置引用。
def _references(home, key, day, status):
    root = home.owner_home_dir / "runs" / day / key
    task = dict(owner_id=home.owner_id, task_id=key, task_path=str(root), status=status)
    run = dict(owner_id=home.owner_id, task_id=key, run_id="run-" + key, run_path=str(root / "work"), status=status)
    return root / "work" / "state.json", [(json.dumps(row) + "\n").encode() for row in (task, run)]


# 函数用途: 状态原件可以独立变动，不靠新写者通知。
def _state(path, status):
    key = path.parents[1].name
    path.write_text(json.dumps(dict(task_id=key, primary_run_id="run-" + key, status=status)))


# 函数用途: 成批写入两份共享文件，最后留一件仍在运行的任务。
def _seed(home, old):
    home.global_index_dir.mkdir(parents=True, exist_ok=True)
    with home.global_index_active_tasks_jsonl.open("ab") as tasks, home.global_index_active_runs_jsonl.open("ab") as runs:
        for n in range(old + 1):
            status = "active" if n == old else "done"
            path, pair = _references(home, f"t{n}", "2026-10-03" if n else "2026-10-02", status)
            path.parent.mkdir(parents=True)
            _state(path, status)
            tasks.write(pair[0])
            runs.write(pair[1])
    return path


# 函数用途: 用原维护合同推进，重建请求对象，只传回已提交的游标。
def _page(home, cursor, *, limit=128):
    request = StorageLaneRequest("global_indexes", home, time.time(), cursor, StorageLaneBudget(limit, 8388608, None),
                                 False, True, None, None)
    return validate_lane_receipt(home_index_rebuild.maintain_home_indexes_lane(request))


# 函数用途: 截止到本轮走完，单片不得越过预算或因坏行反复停在原地。
def _round(home, cursor=None):
    cursor = cursor or {}
    reports = []
    for _ in range(512):
        receipt = _page(home, cursor)
        reports.append(receipt)
        assert receipt["items"] <= 128 and receipt["bytes"] <= 8388608
        if receipt["complete"]:
            assert not receipt["cursor"]
            return reports
        assert receipt["cursor"] != cursor
        cursor = receipt["cursor"]
    pytest.fail("日维护没有走完")


# 函数用途: 只取本户同一主键的最后一行。
def _status(home, key, phase):
    path = (home.global_index_active_tasks_jsonl, home.global_index_active_runs_jsonl)[phase]
    with path.open("rb") as stream:
        rows = (json.loads(raw) for raw in stream if raw.startswith(b"{"))
        return [row["status"] for row in rows if row["owner_id"] == home.owner_id and row["task_id"] == key][-1]


# 函数用途: 已核终态跨日和重启不重开，未完项、变化的日期和旧写者的新行照常修正。
@BOTH
def test_daily_checks_do_not_grow_with_settled_workspaces(tmp_path, kind, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    costs = []
    for old in (300, 3000):
        base = tmp_path / str(old)
        home = _home(base, kind)
        active = _seed(home, old)
        first = _page(home, {}, limit=13)
        assert not first["complete"]
        reports = _round(_home(base, kind), first["cursor"])
        assert not any(r["errors"] for r in reports)
        _state(active, "done")
        with _calls(base) as calls:
            reports = _round(_home(base, kind))
        costs.append((sum(calls.values()), calls["open"], sum(r["bytes"] for r in reports)))
        assert [_status(home, f"t{old}", phase) for phase in (0, 1)] == ["done", "done"]
        first_path, _ = _references(home, "t0", "2026-10-02", "done")
        _state(first_path, "failed")
        (first_path.parents[2] / "change").mkdir()
        new, rows = _references(home, "new", "2026-10-04", "active")
        new.parent.mkdir(parents=True)
        _state(new, "done")
        damaged = b"broken " + json.dumps(home.owner_id).encode() + b"\n"
        subprocess.run([sys.executable, "-I", "-c", "import sys\n"
                        "with open(sys.argv[1], 'ab') as stream: stream.write(sys.stdin.buffer.read())",
                        home.global_index_active_tasks_jsonl], input=damaged + rows[0], check=True)
        reports = _round(home)
        assert any(r["errors"] for r in reports)
        for phase in (0, 1):
            assert _status(home, "t0", phase) == "failed"
            assert _status(home, "new", phase) == "done"
    print(kind, "daily", costs)
    assert costs[1][0] <= costs[0][0] + 12
    assert costs[1][1] <= costs[0][1] + 4
    assert costs[1][2] <= costs[0][2] + 4096


# 函数用途: 共享文件整轮只解析一次，另一个用户不能重复消费首户的行或沿用其完成标记。
def test_two_people_share_one_read_and_reject_old_offsets(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    costs, shared = [], []
    for old in (300, 3000):
        base = tmp_path / str(old)
        main, user = _home(base, "main"), _home(base, "user")
        _seed(main, old)
        active = _seed(user, old)
        _round(main)
        # 第一户已读到末尾。第二户可查自己的原件，无须再从两个文件取行。
        reads = []
        original = Path.open

        # 函数用途: 在真实文件上记录单行和分块读取，避免把跳过目录核对误认为共享了读取。
        def observed(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
            stream = original(path, mode, buffering, encoding, errors, newline)
            if mode == "rb" and path in (user.global_index_active_tasks_jsonl, user.global_index_active_runs_jsonl):
                read, readline = stream.read, stream.readline

                # 函数用途: 计入按块跳过其它用户时读入的字节。
                def block(size=-1):
                    raw = read(size)
                    reads.append(len(raw))
                    return raw

                # 函数用途: 只计有内容的物理行。
                def counted(size=-1):
                    raw = readline(size)
                    if raw:
                        reads.append(len(raw))
                    return raw

                stream.readline = counted
                stream.read = block
            return stream

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", observed)
            _round(user)
        shared.append(sum(reads))
        _state(active, "done")
        with _calls(base) as calls:
            _round(user)
        costs.append(sum(calls.values()))
        assert _status(user, f"t{old}", 1) == "done"
        assert _status(main, f"t{old}", 1) == "active"
        # 两个源同时换代，任务表用原子替换，运行表在原 inode 截断。
        for phase, path in enumerate((user.global_index_active_tasks_jsonl, user.global_index_active_runs_jsonl)):
            target, pair = _references(user, f"t{phase}", "2026-10-02" if not phase else "2026-10-03", "active")
            assert target.exists()
            if phase:
                path.write_bytes(pair[phase])
            else:
                draft = path.with_suffix(".new")
                draft.write_bytes(pair[phase])
                draft.replace(path)
        _round(user)
        assert _status(user, "t0", 0) == "done"
        assert _status(user, "t1", 1) == "done"
        foreign, _ = _references(user, "t0", "2026-10-02", "done")
        alias = main.owner_home_dir / "runs" / "2026-10-02" / "alias"
        alias.symlink_to(foreign.parents[1], target_is_directory=True)
        for root in (foreign.parents[1], alias):
            with main.global_index_active_tasks_jsonl.open("a") as stream:
                ref = dict(owner_id=main.owner_id, task_id="t0", task_path=str(root), status="active")
                stream.write(json.dumps(ref) + "\n")
            assert any(r["errors"] for r in _round(main))
            assert _status(main, "t0", 0) == "active"
    print("shared", costs, "second reader bytes", shared)
    assert costs[1] <= costs[0] + 12
    assert shared == [0, 0]
