# LLM: Q08 回归：驱动真实 SubAgentManager.save 与持久化服务的维护入口（prepare_run_index）；故障注入只替换 owner
#   state.json 的写入（派生投影存储），观察器一律透传原函数。时钟只替换 service 模块看到的 monotonic，不动全局 time。
# 模块用途: 验证可重试的投影存储故障跨过两次维护后仍按有界退避重放，登记只在全部必需投影成功后撤销，永久坏登记
#   仍被隔离且不让后续入口反复列举。
from __future__ import annotations

import errno
import time
from pathlib import Path

from agent_py_agent.agent.subagents.services.persistence import projections
from agent_py_agent.agent.subagents.services.persistence import service as service_module
from agent_py_agent.agent.subagents.services.runtime_closeout import (
    CLOSEOUT_RETRY_BACKOFF_AFTER_ATTEMPTS_COUNT,
    CLOSEOUT_RETRY_BACKOFF_BASE_SECONDS,
)
from agent_py_agent.tests.test_wave_b_p4_projection_publication import (
    _manager,
    _owner_projection,
    _published,
)
from agent_py_agent.tests.test_wave_b_p4_projection_replay_review import _latched, _markers, _settle


# 函数用途: 只供 service 模块使用的可前移单调时钟，其余 time 属性透传真实模块。
class _ShiftedClock:
    def __init__(self):
        self.offset = 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    # 函数用途: 返回真实单调时钟加上测试前移量。
    def monotonic(self):
        return time.monotonic() + self.offset


# 函数用途: 让 owner state.json 写入在开关打开时报 EIO（模拟投影存储故障），并统计命中次数。
def _owner_state_fault(tmp_path, monkeypatch, run_id):
    state_path = tmp_path / "owner" / "agents" / run_id / "state.json"
    original = projections.write_private_json_file_atomic
    fault = {"on": True, "hits": 0}

    # 函数用途: 故障开启时 owner state.json 写入报 EIO，其余透传。
    def failing_write(path, *args, **kwargs):
        if fault["on"] and Path(path) == state_path:
            fault["hits"] += 1
            raise OSError(errno.EIO, "owner state write failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(projections, "write_private_json_file_atomic", failing_write)
    return fault


# 函数用途: 透传重放并记录每个作业的报告。
def _count_jobs(monkeypatch):
    jobs = []
    original_replay = service_module.replay_pending_projections

    # 函数用途: 记录作业报告后透传。
    def counting_replay(mgr, **kwargs):
        report = original_replay(mgr, **kwargs)
        jobs.append(report)
        return report

    monkeypatch.setattr(service_module, "replay_pending_projections", counting_replay)
    return jobs


# 函数用途: 运行一次维护入口并等待它安排的重放作业链结束。
def _maintenance_cycle(persistence):
    persistence.prepare_run_index()
    return _settle(persistence)


# LLM: Q08 主场景：终态提交的 owner 投影写入故障持续两个维护周期（提交内联发表 + 第一次重放失败，第二个维护周期的
#   重放仍失败），随后存储恢复、工作区不再有新提交。基线在第二次失败集合重复时把纪元闩住，之后的维护入口不再重放；
#   修复后可重试的存储失败不闩住，按有界退避的下一次到期维护入口重放一次即收敛，登记在成功前一直保留。
# 函数用途: 验证跨两个维护周期的投影存储故障恢复后在有界调度内重放。
def test_storage_fault_over_two_maintenance_cycles_replays_after_recovery(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    task = manager.create_run(goal="storage outage", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    _settle(persistence)
    before = _published(manager, task.id)
    fault = _owner_state_fault(tmp_path, monkeypatch, task.id)
    jobs = _count_jobs(monkeypatch)

    task.status = "COMPLETED"
    manager.save(task)
    _settle(persistence)
    committed = manager.load(task.id)
    marker = f"{task.id}.{committed.state_revision}"
    _maintenance_cycle(persistence)
    assert [job["errors"] for job in jobs] == [1, 1]
    assert fault["hits"] == 3
    assert _markers(manager) == [marker]
    assert _published(manager, task.id) == before
    assert not _latched(persistence)

    fault["on"] = False
    assert _maintenance_cycle(persistence) == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _published(manager, task.id) == committed.state_revision
    assert _owner_projection(tmp_path, task.id)["status"] == "COMPLETED"
    assert _markers(manager) == []
    assert _latched(persistence)
    for _ in range(3):
        _maintenance_cycle(persistence)
    assert len(jobs) == 3


# LLM: 故障持续超过不退避的次数后，下一次到期时间按既有暂时写入故障退避（基数 × 连续失败次数，有上限）推迟：到期前的
#   维护入口不列举、不起作业（不形成重试风暴），到期后的第一个维护入口重放并收敛。
# 函数用途: 验证可重试失败的重放按有界退避到期重试，到期前不重复起作业。
def test_persistent_storage_fault_backs_off_and_replays_when_due(tmp_path, monkeypatch):
    clock = _ShiftedClock()
    monkeypatch.setattr(service_module, "time", clock)
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    task = manager.create_run(goal="long outage", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    _settle(persistence)
    fault = _owner_state_fault(tmp_path, monkeypatch, task.id)
    jobs = _count_jobs(monkeypatch)

    task.status = "BLOCKED"
    manager.save(task)
    _settle(persistence)
    committed = manager.load(task.id)
    attempts = CLOSEOUT_RETRY_BACKOFF_AFTER_ATTEMPTS_COUNT + 1
    for _ in range(attempts - 1):
        _maintenance_cycle(persistence)
    assert len(jobs) == attempts and all(job["errors"] == 1 for job in jobs)
    assert not _latched(persistence)

    fault["on"] = False
    for _ in range(3):
        _maintenance_cycle(persistence)
    assert len(jobs) == attempts
    assert _markers(manager) == [f"{task.id}.{committed.state_revision}"]

    clock.offset += CLOSEOUT_RETRY_BACKOFF_BASE_SECONDS * attempts + 1
    assert _maintenance_cycle(persistence) == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert len(jobs) == attempts + 1
    assert _published(manager, task.id) == committed.state_revision
    assert _owner_projection(tmp_path, task.id)["status"] == "BLOCKED"
    assert _markers(manager) == []


# LLM: 永久坏登记（canonical 无法解析）与可重试存储故障同时存在：可重试的一方恢复后照常重放收敛；坏登记只再试一次
#   就被隔离（闩住），之后的维护入口不再列举或起整轮重放。
# 函数用途: 验证永久坏登记仍被隔离，不拖住可重试登记的重放。
def test_permanent_bad_record_stays_isolated_while_retryable_marker_converges(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    good = manager.create_run(goal="good", thought="t", plan=["a"])
    good.status = "RUNNING"
    manager.save(good)
    bad = manager.create_run(goal="bad", thought="t", plan=["a"])
    bad.status = "RUNNING"
    manager.save(bad)
    _settle(persistence)
    Path(bad.agent_run_workspace_dir, "canonical_state.json").write_text("{not json", encoding="utf-8")
    stuck = f"{bad.id}.{bad.state_revision + 1}"
    (manager.workspace / projections.PROJECTION_PENDING_DIR_NAME / stuck).touch()
    fault = _owner_state_fault(tmp_path, monkeypatch, good.id)
    jobs = _count_jobs(monkeypatch)

    good.status = "COMPLETED"
    manager.save(good)
    _settle(persistence)
    _maintenance_cycle(persistence)
    assert [job["errors"] for job in jobs] == [2, 2]
    assert not _latched(persistence)

    fault["on"] = False
    report = _maintenance_cycle(persistence)
    assert report == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 1}
    committed = manager.load(good.id)
    assert _published(manager, good.id) == committed.state_revision
    assert _markers(manager) == [stuck]
    assert _latched(persistence)
    for _ in range(3):
        _maintenance_cycle(persistence)
    assert len(jobs) == 3
    assert _markers(manager) == [stuck]
