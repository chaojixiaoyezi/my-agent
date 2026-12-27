"""刚写完终态的空闲判断。每例都检查下一拍是否实际进入原调度阶段。"""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db.recovery_guard import request_runtime_db_recovery
from agent_py_agent.agent.scheduler import repository
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickProgress
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.tests.test_m1_post_storm_quiet import BOTH, _owner
from agent_py_agent.tests.test_scheduler_pickup_lag import _background_scheduler
from agent_py_agent.tests.test_scheduler_round_cost import _history_case
from agent_py_agent.tests.test_scheduler_service import _create


def _tick(service, now):
    return service.prepare_tick_slice(now=now, deadline=time.monotonic() + 1, limit=16, direct_history=True)


def _running(repo, service, job):
    run = repo.reserve_manual_run(job["job_id"], now=940)
    key = run["run_id"]
    claim = repo.claim_run(key, now=run["dispatch_after"], lease_seconds=120)
    rid = claim["claim_id"]
    repo.mark_run_running(key, rid, now=951)
    for _ in range(64):
        assert not _tick(service, 952)
        future = service.round_supervision.future
        if future is not None:
            future.result(timeout=10)
        elif not service.tick_slice_pending() and repo._history_maintenance_complete:
            break
    else:
        pytest.fail("未完成首拍核验")
    assert not service.tick_slice_idle(now=952)
    return key, rid


def _must_tick(monkeypatch, service, now):
    calls = []
    original = SchedulerTickProgress.run

    def observed(self, *args, **kwargs):
        calls.append(kwargs["now"])
        return original(self, *args, **kwargs)

    assert not service.tick_slice_idle(now=now)
    with monkeypatch.context() as patch:
        patch.setattr(SchedulerTickProgress, "run", observed)
        ready = _tick(service, now)
    assert calls == [now]
    return ready


def _assert_dispatch(repo, service, ready, job, now):
    for _ in range(64):
        future = service.round_supervision.future
        if future is not None:
            future.result(timeout=10)
        if ready and not service.tick_slice_pending():
            break
        ready.extend(_tick(service, now))
    assert len(ready) == 1
    run, = json.loads(repo.store_path.read_bytes())["runs"].values()
    assert (run["job_id"], run["scheduled_for"], run["status"]) == (job["job_id"], 1000, "queued")
    assert not repo.reserve_due_runs(now=now)


_WRITER = """
import json, os, sys
from pathlib import Path
from agent_py_agent.agent.scheduler.repository import SchedulerRepository, SchedulerRunFinish
from agent_py_agent.tests.test_scheduler_service import _create

root, owner, op, job, run = json.loads(sys.argv[1])
other = SchedulerRepository(Path(root), owner_provider=owner["provider"], owner_kind=owner["kind"], owner_id=owner["id"])
key = job["job_id"]
if op == "add":
    changed = _create(other, job["thread_id"], name="新建")
elif op == "resume":
    changed = other.resume_job(key, expected_version=other.get_job(key)["version"], now=954)
elif op == "update":
    changed = other.update_job(key, patch={"name": "复检"}, expected_version=other.get_job(key)["version"], now=954)
elif op == "inplace":
    path = other.store_path
    stat = path.stat()
    raw = path.read_bytes()
    updated = raw.replace('"巡检"'.encode(), '"复检"'.encode(), 1)
    assert updated != raw and len(updated) == len(raw)
    with path.open("r+b") as stream:
        stream.write(updated)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    changed = json.loads(updated)["jobs"][key]
elif op == "exit":
    other.finish_run(*run, SchedulerRunFinish(status="done", now=953))
    os._exit(0)
else:
    raise ValueError(op)
print(json.dumps([changed["job_id"], changed["status"], changed["name"]]))
"""


def _write_in_process(repo, job, op, run=None):
    data = json.dumps([str(repo.root), repo.owner, op, job, run])
    return subprocess.run([sys.executable, "-c", _WRITER, data], cwd=Path(__file__).resolve().parents[2],
                          stdout=subprocess.PIPE, timeout=60, check=True).stdout


@BOTH
@pytest.mark.parametrize("op", ("add", "resume", "update", "inplace"))
def test_external_writer_after_close(tmp_path, kind, op, monkeypatch):
    _, repo, service, job = _history_case(tmp_path, kind, 3000)
    target = job
    if op == "resume":
        target = _create(repo, job["thread_id"], name="暂停")
        repo.pause_job(target["job_id"], expected_version=target["version"], now=930)
    run = _running(repo, service, job)
    repo.finish_run(*run, SchedulerRunFinish(status="done", now=953))
    assert service.tick_slice_idle(now=953)
    before = repo._fast_store_stat_signature()
    key, status, name = json.loads(_write_in_process(repo, target, op))
    assert status == "active" and name == {"add": "新建", "resume": "暂停"}.get(op, "复检")
    if op == "inplace":
        # 原地写已保留 inode、长度与 mtime。只模拟文件系统在这一刻度内给出相同的 ctime。
        signature = repository.cache_stat_signature
        assert repo._fast_store_stat_signature()[:4] == before[:4]

        def coarse(stat):
            value = signature(stat)
            return before if value[:4] == before[:4] else value

        monkeypatch.setattr(repository, "cache_stat_signature", coarse)
        assert repo._claim_store_generation() == repo._last_tick_idle_summary.generation
    _must_tick(monkeypatch, service, 955)
    changed = repo.get_job(key)
    assert (changed["status"], changed["name"]) == (status, name)


@BOTH
@pytest.mark.parametrize("action", ("delivery", "frozen", "cancel", "supply", "history", "clock"))
def test_outstanding_work_after_close(tmp_path, kind, action, monkeypatch):
    agent, repo, service, job = _history_case(tmp_path, kind, 3000)
    scheduler = _background_scheduler(agent)
    run = _running(repo, service, job)
    if action in ("cancel", "frozen"):
        second = _create(repo, job["thread_id"], name="另一项")
        key = second["job_id"]
        pending = repo.reserve_manual_run(key, now=952)
        if action == "cancel":
            repo.delete_job(key, expected_version=repo.get_job(key)["version"], now=952)
        else:
            rid = pending["run_id"]
            claim = repo.claim_run(rid, now=pending["dispatch_after"], lease_seconds=120)
            repo.mark_run_running(rid, claim["claim_id"], now=952)
            wakes = service.conversation_store.wakes
            signal = wakes.raise_signal({"thread_id": second["thread_id"], "reason": "scheduled_job_due",
                                         "root_task_id": rid, "urgency": "normal", "now": 952})
            wakes.cache_delivery(signal.wake_signal_id, {
                "schema_version": "wake-owner-delivery.v2", "task_id": rid, "reason": "scheduled_job_due",
                "content": "待投递", "external_sent": False, "receipt_id": "", "ownership": "external",
            })
            repo.finish_run(rid, claim["claim_id"], SchedulerRunFinish(status="done", now=953, delivery_status="pending"))
    delivery = "pending" if action == "delivery" else ""
    repo.finish_run(*run, SchedulerRunFinish(status="done", now=953, delivery_status=delivery))
    if action == "delivery":
        assert repo.pending_delivery_terminal(run[0])
    elif action == "frozen":
        assert repo.pending_delivery_terminal(rid)
        assert wakes.pending_one(signal.wake_signal_id).metadata["owner_delivery"]["task_id"] == rid
    elif action == "cancel":
        assert repo.get_job(key, include_deleted=True)["cancel_pending_run_ids"] == [pending["run_id"]]
    else:
        assert service.tick_slice_idle(now=953)
        if action == "supply":
            scheduler._supply_backoff.record_failure(job["thread_id"], 954)
            assert service.round_supervision.provider_ready_at(job["thread_id"]) > 954
        else:
            component = repo._claim_clock if action == "clock" else repo._history_index
            request_runtime_db_recovery(component.path)
            assert service._tick_progress._has_pending_recovery_intent(repo)
    _must_tick(monkeypatch, service, 954)


@BOTH
@pytest.mark.parametrize("action", ("advance", "second", "restart"))
def test_due_after_close(tmp_path, kind, action, monkeypatch):
    _, repo, service, job = _history_case(tmp_path, kind, 3000)
    due = job
    if action == "second":
        job = repo.update_job(job["job_id"], patch={"schedule": dict(job["schedule"], anchor_at=1100)},
                              expected_version=job["version"], now=910)
        due = _create(repo, job["thread_id"], name="到期")
    run = _running(repo, service, job)
    if action == "restart":
        _write_in_process(repo, job, "exit", run)
        _, repo, service, _ = _owner(tmp_path, kind)
        assert not service.tick_slice_idle(now=954)
        assert sum(json.loads(row)["run_id"] == run[0] for row in repo.history_path.read_bytes().splitlines()) == 1
    else:
        repo.finish_run(*run, SchedulerRunFinish(status="done", now=1001 if action == "second" else 953))
        assert repo._last_tick_idle_summary.min_due == 1000
        if action == "advance":
            assert service.tick_slice_idle(now=999)
        else:
            assert repo.get_job(job["job_id"])["next_run_at"] > 1002
    ready = _must_tick(monkeypatch, service, 1002)
    _assert_dispatch(repo, service, ready, due, 1002)
