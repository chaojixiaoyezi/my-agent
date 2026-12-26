"""RF-W3 后台 tick 预算钉子测试（T3.1–T3.4 与 R28）。

20-TUI 实测（2026-11-22）：Gateway 规划拍里 prepare_tick 的低频唤醒对账同步跑 unfinished_task_ids 全量扫目录，
单拍占满 owner 窗口；慢日志只给出段名，看不出是哪个准备步骤或哪一阶段；历史修复段的 SQLITE_BUSY 只打出异常类型。
本文件钉住：发现段只在独立执行器上跑、每个间隔一次；应用段按 retention_scan_slice_entries/ms 分片推进、
结果与单次完整对账的参考结果逐项一致；中途异常与运行时重建都不丢不重；慢准备步骤按名字打日志；车道慢日志带阶段计时；
历史修复段错误行带脱敏的存储类、阶段与尝试次数。全部用内存假仓库与 tmp_path，不启动 Gateway 或模型。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.conversation import input_dependencies, process_events
from agent_py_agent.agent.conversation import runtime as conversation_runtime
from agent_py_agent.agent.conversation.models import THREAD_TASK_LINK_ACTIVE_STATUS
from agent_py_agent.agent.conversation.runtime import (
    _BackgroundSchedulerThreadLaneMixin,
    _BackgroundSchedulerTickMixin,
)
from agent_py_agent.agent.gateway_parts import loop_health as loop_health_module
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import repair_gateway_terminal_projections
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.owner_wake_discovery import _unfinished_task_scan_steps
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.support.slice_clock import slice_clock

_TASKS = 5000
_NOW = 1000.0


class _TickFake(_BackgroundSchedulerThreadLaneMixin, _BackgroundSchedulerTickMixin):
    """组合两个 mixin：prepare_tick 在 ThreadLane 侧，对账方法在 Tick 侧。"""


# 类用途: 内存 wake_queue 字条仓库：记录每次写入，语义与真实仓库一致（同任务同 kind 覆盖，cancel 清该任务全部字条）。
class _Repo:
    def __init__(self, rows=()) -> None:
        self.rows: dict[tuple[str, str], dict] = {}
        self.calls: list[tuple] = []
        self.page_threads: list[str] = []
        for row in rows:
            self._put(row)

    # 函数用途: 每张待核字条有单独的身份，同一任务的期限和目标不能相互覆盖。
    def _put(self, row):
        key = row["root_task_id"], row["kind"]
        self.rows[key] = dict(row, status="pending", wake_id=":".join(key), created_at=_NOW)

    # 函数用途: 按到期时刻和同刻的插入顺序续页，每轮首读都包含上轮已写入的字条。
    def pending_wakes_reconcile_page(self, after, limit):
        self.page_threads.append(threading.current_thread().name)
        if after is None:
            self._pending = sorted(self.rows.values(), key=lambda row: row["next_due_at"])
            start = 0
        else:
            due, start = after
            assert self._pending[start - 1]["next_due_at"] == due
        page = [dict(row) for row in self._pending[start:start + limit]]
        return page, (page[-1]["next_due_at"], start + limit) if len(page) == limit else None

    def wakes_need_attention(self, *, now):
        return False

    def list_pending_wakes(self, limit=1000):
        return [dict(row) for row in list(self.rows.values())[:limit]]

    def upsert_wake(self, *, root_task_id, next_due_at, kind="goal_tick", **_extra):
        self.calls.append(("upsert", root_task_id, kind, next_due_at))
        self._put({"root_task_id": root_task_id, "kind": kind, "next_due_at": next_due_at})

    def retire_wakes(self, wakes):
        removed = False
        for row in wakes:
            key = (row["root_task_id"], row["kind"])
            if self.rows.get(key) == row:
                self.calls.append(("cancel", row["root_task_id"]))
                del self.rows[key]
                removed = True
        return removed

    def _wake_changed(self):
        pass


# 函数用途: 合成任务关联读口：按编号给出关联、文件不存在或不可读三种结果。
class _Links:
    def transition_guard(self, task_id, *, blocking):
        return nullcontext()

    def load_report(self, task_id):
        if task_id.startswith("gone-"):
            return SimpleNamespace(status="completed", thread_id="thread"), None
        number = _number(task_id)
        if number % 19 == 0 or task_id.startswith("locked-"):
            return None, {"error_type": "PermissionError", "message": "denied"}
        refs = ("input-ref",) if number % 17 == 0 else ()
        return SimpleNamespace(status=THREAD_TASK_LINK_ACTIVE_STATUS, input_dependency_refs=refs), None


def _number(task_id: str) -> int:
    digits = "".join(char for char in task_id if char.isdigit())
    return int(digits) if digits else 1


def _unfinished(count: int = _TASKS) -> list[str]:
    return [f"task-{index:05d}" for index in range(1, count + 1)]


# 函数用途: 合成初始字条：部分未完成任务已有 goal_tick，另有已终结任务的旧字条与输入期限字条。
def _seed_rows() -> list[dict]:
    rows = [{"root_task_id": f"task-{index:05d}", "kind": "goal_tick", "next_due_at": 5.0}
            for index in range(23, _TASKS + 1, 23)]
    rows += [{"root_task_id": f"gone-{index:03d}", "kind": "goal_tick", "next_due_at": 5.0} for index in range(200)]
    rows += [{"root_task_id": f"locked-{index:03d}", "kind": "task_input_deadline", "next_due_at": 5.0}
             for index in range(40)]
    rows += [{"root_task_id": f"gone-{index:03d}", "kind": "task_input_deadline", "next_due_at": 5.0}
             for index in range(150, 220)]
    return rows


def _agent(tmp_path: Path, repo: _Repo, *, entries: int = 128, ms: int = 25) -> SimpleNamespace:
    repo.db_path = runtime_db_path(tmp_path / "owner")
    (tmp_path / "links").mkdir(parents=True)
    return SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=str(tmp_path / "owner")),
        subagents=SimpleNamespace(runtime_db=repo),
        conversation_store=SimpleNamespace(tasks=_Links(), storage=SimpleNamespace(tasks_dir=tmp_path / "links")),
        config=SimpleNamespace(retention_scan_slice_entries=entries, retention_scan_slice_ms=ms),
    )


# 函数用途: 组一个只跑唤醒对账的规划对象；其它准备步骤是空操作，目标/工作类型按编号确定。
def _tick(agent: SimpleNamespace, *, failing: dict | None = None) -> _TickFake:
    tick = _TickFake()
    tick.runtime = SimpleNamespace(agent=agent)
    tick._process_collaboration_cases = lambda **_kw: None
    tick._enqueue_scheduler_runs = lambda **_kw: None
    tick._reclaim_orphaned_attempts = lambda **_kw: None
    tick._repair_completed_task_learning_wakes = lambda **_kw: None

    def has_goal(task_id: str) -> bool:
        if failing is not None and failing.get(task_id, 0) > 0:
            failing[task_id] -= 1
            raise OSError("controlled goal probe failure")
        return _number(task_id) % 7 == 0

    tick._task_has_active_goal = has_goal
    tick._task_work_kind = lambda task_id: "audit" if _number(task_id) % 11 == 0 else "task"
    return tick


# 函数用途: 安装发现与输入依赖替身，返回记录表（发现调用的线程、补期限、依赖对账）。
def _install(monkeypatch, *, gate: threading.Event | None = None, task_count: int = _TASKS) -> dict:
    seen = {"discovery_threads": [], "deadline": [], "dependencies": []}

    # 函数用途: 让实际发现游标读完每页字条，只在末页提供合成的未完成任务。
    def discover(cursor, queue):
        seen["discovery_threads"].append(threading.current_thread().name)
        if gate is not None:
            assert gate.wait(10.0)
        receipt = yield from _unfinished_task_scan_steps(cursor, queue)
        return replace(receipt, task_ids=tuple(_unfinished(task_count)))

    monkeypatch.setattr(owner_wake_discovery, "_unfinished_task_scan_steps", discover)
    monkeypatch.setattr(conversation_runtime, "_retire_reconciled_wakes",
                        lambda repo, wakes, thread_id: repo.retire_wakes(wakes))
    monkeypatch.setattr(conversation_runtime, "_insert_missing_goal_wake",
                        lambda repo, task_id, next_due_at: repo.upsert_wake(
                            root_task_id=task_id, next_due_at=next_due_at,
                        ))
    monkeypatch.setattr(input_dependencies, "task_has_waiting_input",
                        lambda agent, task_id: _number(task_id) % 13 == 0)
    monkeypatch.setattr(input_dependencies, "_schedule_input_deadline",
                        lambda agent, task_id: seen["deadline"].append(task_id))
    monkeypatch.setattr(input_dependencies, "reconcile_input_dependencies",
                        lambda agent, *, task_id, now, schedule: seen["dependencies"].append((task_id, schedule)))
    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda agent, **_kw: None)
    return seen


# 单次完整发现的参考算法。终态按具体字条版本回收。
def _reference_reconcile(tick: _TickFake, agent, *, now: float) -> None:
    from agent_py_agent.agent.conversation.input_dependencies import (
        _schedule_input_deadline,
        reconcile_input_dependencies,
        task_has_waiting_input,
    )

    repo = agent.subagents.runtime_db
    unfinished = set(_unfinished())
    pending = repo.list_pending_wakes(limit=1000)
    pending_tasks = {str(row.get("root_task_id") or "") for row in pending}
    deadline_tasks = {str(row.get("root_task_id") or "") for row in pending
                      if row.get("kind") == "task_input_deadline" and row.get("root_task_id")}
    tasks_store = agent.conversation_store.tasks
    active_input_tasks: set[str] = set()
    unreadable_tasks: set[str] = set()
    for candidate_id in unfinished | deadline_tasks:
        link, link_error = tasks_store.load_report(candidate_id)
        if link_error:
            unreadable_tasks.add(candidate_id)
            continue
        if link is not None and getattr(link, "input_dependency_refs", ()):
            reconcile_input_dependencies(agent, task_id=candidate_id, now=now, schedule=True)
        if link is not None and link.status == THREAD_TASK_LINK_ACTIVE_STATUS and task_has_waiting_input(
                agent, candidate_id):
            active_input_tasks.add(candidate_id)
    for task_id in unfinished:
        if task_id in unreadable_tasks:
            continue
        if task_id in active_input_tasks:
            _schedule_input_deadline(agent, task_id)
            continue
        if task_id in pending_tasks:
            continue
        if not tick._task_has_active_goal(task_id):
            continue
        if tick._task_work_kind(task_id) == "audit":
            continue
        repo.upsert_wake(root_task_id=task_id, next_due_at=now + conversation_runtime._TASK_RESUME_COOLDOWN_SECONDS,
                         kind="goal_tick")
    for row in pending:
        tid = str(row.get("root_task_id") or "")
        if tid and tid not in unfinished and tid not in active_input_tasks:
            link, error = tasks_store.load_report(tid)
            if not error and link is not None and link.status == "completed":
                repo.retire_wakes([row])


def _effects(repo: _Repo, seen: dict) -> dict:
    return {
        "upserts": sorted(call for call in repo.calls if call[0] == "upsert"),
        "cancelled": sorted(call[1] for call in repo.calls if call[0] == "cancel"),
        "rows": sorted(repo.rows),
        "deadline": sorted(seen["deadline"]),
        "dependencies": sorted(seen["dependencies"]),
    }


# 函数用途: 以规划拍方式（带 deadline）驱动作业直到本轮对账完成，返回每拍耗时与处理候选数。
def _drive(tick: _TickFake, *, now: float = _NOW, budget: float = 0.5, limit_seconds: float = 60.0,
           stop_after: int | None = None) -> list[tuple[float, float, int]]:
    calls: list[tuple[float, float, int]] = []
    counted = {"n": 0}
    original = tick._reconcile_wake_candidate

    def counting(*args, **kwargs):
        counted["n"] += 1
        return original(*args, **kwargs)

    tick._reconcile_wake_candidate = counting
    started_job = False
    give_up = time.monotonic() + limit_seconds
    while time.monotonic() < give_up:
        counted["n"] = 0
        deadline = time.monotonic() + budget
        tick.prepare_tick(now=now, include_orphan_supervision=False, deadline=deadline)
        calls.append((deadline, time.monotonic(), counted["n"]))
        job = tick.__dict__.get("_wake_reconcile_job")
        started_job = started_job or job is not None
        if counted["n"]:
            if stop_after is not None and sum(item[2] for item in calls) >= stop_after:
                return calls
        if started_job and job is None:
            return calls
        if job is not None and job.snapshot is None:
            time.sleep(0.002)
    raise AssertionError("唤醒对账作业没有在时限内完成")


def test_t3_1_sliced_reconcile_matches_reference_reconcile_within_tick_budget(tmp_path, monkeypatch):
    oracle_repo = _Repo(_seed_rows())
    oracle_agent = _agent(tmp_path / "oracle", oracle_repo)
    oracle_seen = _install(monkeypatch)
    _reference_reconcile(_tick(oracle_agent), oracle_agent, now=_NOW)
    expected = _effects(oracle_repo, oracle_seen)

    repo = _Repo(_seed_rows())
    agent = _agent(tmp_path / "sliced", repo)
    seen = _install(monkeypatch)
    calls = _drive(_tick(agent))

    assert _effects(repo, seen) == expected
    assert expected["upserts"] and expected["cancelled"] and expected["deadline"] and expected["dependencies"]
    assert seen["discovery_threads"] and all(name != threading.current_thread().name
                                              for name in seen["discovery_threads"])
    assert len(repo.page_threads) > 1 and set(repo.page_threads) == set(seen["discovery_threads"])
    worked = [count for _deadline, _ended, count in calls if count]
    assert max(worked) <= 128 and len(worked) >= (_TASKS // 128)
    # 每拍至多越过 deadline 一个候选的工作量；替身候选是微秒级，留足调度抖动余量。
    assert all(ended <= deadline + 0.25 for deadline, ended, _count in calls)


def test_t3_1_time_budget_stops_between_candidates_but_always_completes_one(tmp_path, monkeypatch):
    repo = _Repo()
    agent = _agent(tmp_path, repo, entries=1000, ms=25)
    _install(monkeypatch, task_count=40)
    tick = _tick(agent)
    original = tick._reconcile_wake_candidate

    def slow_candidate(*args, **kwargs):
        time.sleep(0.01)
        return original(*args, **kwargs)

    tick._reconcile_wake_candidate = slow_candidate
    calls = _drive(tick, budget=0.5)
    worked = [count for _deadline, _ended, count in calls if count]
    assert sum(worked) == 40
    # 25 ms 片预算、每候选≈10 ms：一片最多跑到预算后再完成一个候选。
    assert len(worked) >= 8 and max(worked) <= 4
    # 对账步进入时 deadline 已过（前面的热层消费用光了预算）仍推进一个候选，避免作业饿死。
    tick2 = _tick(_agent(tmp_path / "late", _Repo()))
    counted: list[int] = []
    original_candidate = tick2._reconcile_wake_candidate

    def counting(*args, **kwargs):
        counted[-1] += 1
        return original_candidate(*args, **kwargs)

    tick2._reconcile_wake_candidate = counting
    give_up = time.monotonic() + 30.0
    while time.monotonic() < give_up:
        counted.append(0)
        tick2._enqueue_unfinished_task_resume_wakes(now=_NOW, deadline=time.monotonic() - 1.0)
        job = tick2.__dict__.get("_wake_reconcile_job")
        if job is None and sum(counted):
            break
        if job is not None and job.snapshot is None:
            time.sleep(0.002)
    assert [count for count in counted if count] == [1] * 40


def test_t3_2_mid_slice_failure_and_runtime_restart_neither_lose_nor_duplicate(tmp_path, monkeypatch):
    oracle_repo = _Repo(_seed_rows())
    oracle_agent = _agent(tmp_path / "oracle", oracle_repo)
    _install(monkeypatch)
    _reference_reconcile(_tick(oracle_agent), oracle_agent, now=_NOW)
    expected_rows = sorted(oracle_repo.rows)

    # 中途异常：该候选本轮跳过并记日志，同片其它候选照常；下个间隔补齐，且不重复写。
    repo = _Repo(_seed_rows())
    agent = _agent(tmp_path / "failing", repo)
    _install(monkeypatch)
    failing = {"task-00042": 1}
    tick = _tick(agent, failing=failing)
    _drive(tick)
    missing = ("task-00042", "goal_tick")
    assert failing["task-00042"] == 0 and missing in expected_rows
    assert sorted(repo.rows) == [key for key in expected_rows if key != missing]
    _drive(tick, now=_NOW + conversation_runtime._WAKE_RECONCILE_INTERVAL_SECONDS)
    assert sorted(repo.rows) == expected_rows
    upserted = [call[1] for call in repo.calls if call[0] == "upsert"]
    assert len(upserted) == len(set(upserted))

    # 运行时重建：游标丢失，新运行时从头再来；已写字条进入新快照，不会重复补写。
    repo = _Repo(_seed_rows())
    agent = _agent(tmp_path / "restart", repo, entries=64)
    _install(monkeypatch)
    first = _tick(agent)
    _drive(first, stop_after=1500)
    assert first.__dict__.get("_wake_reconcile_job") is not None
    restarted = _tick(agent)
    _drive(restarted)
    assert sorted(repo.rows) == expected_rows
    upserted = [call[1] for call in repo.calls if call[0] == "upsert"]
    assert len(upserted) == len(set(upserted))


def test_t3_3_discovery_never_runs_on_tick_thread_and_once_per_interval(tmp_path, monkeypatch):
    repo = _Repo(_seed_rows())
    agent = _agent(tmp_path, repo)
    gate = threading.Event()
    seen = _install(monkeypatch, gate=gate)
    tick = _tick(agent)

    # 发现段挂起期间，规划拍只轮询 done()，不阻塞也不重复提交。
    tick.prepare_tick(now=_NOW, include_orphan_supervision=False, deadline=time.monotonic() + 0.5)
    give_up = time.monotonic() + 10.0
    while not seen["discovery_threads"] and time.monotonic() < give_up:
        time.sleep(0.005)
    for _ in range(20):
        started = time.monotonic()
        tick.prepare_tick(now=_NOW, include_orphan_supervision=False, deadline=time.monotonic() + 0.5)
        # 发现段被 gate 无限挂起：若规划拍等它就永远不返回；上限只防机器繁忙时的调度抖动误报。
        assert time.monotonic() - started < 2.0
    assert len(seen["discovery_threads"]) == 1 and repo.calls == []
    gate.set()
    _drive(tick)
    for offset in (10.0, 120.0, 299.0):
        tick.prepare_tick(now=_NOW + offset, include_orphan_supervision=False, deadline=time.monotonic() + 0.5)
    assert len(seen["discovery_threads"]) == 1
    _drive(tick, now=_NOW + conversation_runtime._WAKE_RECONCILE_INTERVAL_SECONDS)
    assert len(seen["discovery_threads"]) == 2
    tick_thread = threading.current_thread().name
    assert all(name != tick_thread and name.startswith("wake-reconcile-discovery")
               for name in seen["discovery_threads"])


@pytest.mark.parametrize("entries", [128, _TASKS])
def test_t3_3_direct_scheduler_without_deadline_keeps_single_pass(tmp_path, monkeypatch, entries):
    slice_clock(monkeypatch, owner_wake_discovery)
    repo = _Repo(_seed_rows())
    agent = _agent(tmp_path, repo, entries=entries)
    seen = _install(monkeypatch)
    tick = _tick(agent)
    tick.prepare_tick(now=_NOW, include_orphan_supervision=False)
    assert seen["discovery_threads"] == [threading.current_thread().name]
    assert repo.page_threads == seen["discovery_threads"]
    if entries == 128:
        # 小片只续同一轮，冻结全部字条前不能应用半份名单。
        assert not repo.calls and tick._wake_reconcile_scan
        for _ in range(len(_seed_rows())):
            tick.prepare_tick(now=_NOW, include_orphan_supervision=False)
            if "_wake_reconcile_scan" not in tick.__dict__:
                break
        assert len(repo.page_threads) > 1 and set(repo.page_threads) == {threading.current_thread().name}
    assert "_wake_reconcile_scan" not in tick.__dict__
    assert seen["discovery_threads"] == [threading.current_thread().name]
    assert "_wake_reconcile_job" not in tick.__dict__ and repo.calls


def test_t3_4_slow_prepare_operation_is_named(tmp_path, monkeypatch, caplog):
    repo = _Repo()
    agent = _agent(tmp_path, repo)
    _install(monkeypatch)
    tick = _tick(agent)
    tick._enqueue_scheduler_runs = lambda **_kw: time.sleep(0.03)
    monkeypatch.setattr(gateway_loops, "_DISPATCH_SEGMENT_SLOW_LOG_SECONDS", 0.02)

    tick.prepare_tick(now=_NOW, include_orphan_supervision=False)
    names = [name for name, _ms in tick._last_prepare_timings]
    assert names == ["process_completions", "collaboration_cases", "scheduler_runs", "orphaned_attempts",
                     "task_resume_wakes", "learning_wakes"]
    assert dict(tick._last_prepare_timings)["scheduler_runs"] >= 30.0
    with caplog.at_level(logging.WARNING, logger=gateway_loops.__name__):
        gateway_loops._log_slow_prepare_operations(tick)
    slow = [record.getMessage() for record in caplog.records if "GATEWAY_PREPARE_OPERATION_SLOW" in record.getMessage()]
    # 机器繁忙时其它步骤也可能越过 20ms 阈值：日志须逐个点名实际越过阈值的步骤（按执行顺序），scheduler_runs 必在其中。
    over = [name for name, elapsed_ms in tick._last_prepare_timings if elapsed_ms >= 20.0]
    assert [line.split()[1] for line in slow] == [f"op={name}" for name in over] and "scheduler_runs" in over
    assert all(line.startswith("GATEWAY_PREPARE_OPERATION_SLOW op=") and " elapsed_ms=" in line for line in slow)


def _segment_dispatcher():
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    return dispatcher


def test_t3_4_lane_slow_line_carries_stage_timings(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(gateway_loops, "_DISPATCH_SEGMENT_SLOW_LOG_SECONDS", 0.01)
    dispatcher = _segment_dispatcher()
    monkeypatch.setattr(gateway_loops.gc_pause_meter, "pause_ms_between", lambda started, ended: 10.25)

    def operation():
        with loop_health_module.segment_stage("read"):
            time.sleep(0.02)
        with loop_health_module.segment_stage("cursor"):
            pass

    with caplog.at_level(logging.WARNING, logger=gateway_loops.__name__):
        dispatcher._run_segment(gateway_loops._PROJECTION_SITE, gateway_loops.LoopErrorBackoff(), operation, lane=True)
    slow = [record.getMessage() for record in caplog.records if "GATEWAY_DISPATCH_SEGMENT_SLOW" in record.getMessage()]
    assert len(slow) == 1 and " stages=read:" in slow[0] and ",cursor:" in slow[0]
    assert " gc_overlap_ms=10.250" in slow[0]

    # 真实终态投影步在收集作用域内登记 candidates 与 cursor 阶段；作用域外调用不记录。
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    paths.terminal.mkdir(parents=True, exist_ok=True)
    with loop_health_module.collect_segment_stages() as stages:
        assert repair_gateway_terminal_projections(paths, agent=None) == (0, [])
    assert {"candidates", "cursor"} <= set(stages)
    with loop_health_module.segment_stage("read"):
        pass


def test_r28_history_repair_error_line_names_store_phase_and_attempt(tmp_path, monkeypatch, capsys):
    # 真实 agent 层存储类的方法里抛 SQLITE_BUSY；车道自身的派发者帧不能被当成存储类。
    def busy(self):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(RecoveryPendingIndex, "terminal_work_state", busy)
    store = RecoveryPendingIndex(tmp_path / "gateway")
    monkeypatch.setattr(gateway_loops, "_maintain_gateway_history_repairs", store.terminal_work_state)
    dispatcher = _segment_dispatcher()
    dispatcher.paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    dispatcher.bootstrap_agent = None

    dispatcher._history_repair_lane_step()
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("[gateway-loop-error] ")]
    report = json.loads(lines[-1].removeprefix("[gateway-loop-error] "))
    assert report["store_class"] == "RecoveryPendingIndex"
    assert report["phase"] == "history_repairs" and report["attempt"] == 1
    assert report["context"] == "gateway_history_repairs.tick" and report["worker_id"] == "history-repair"
    assert "database is locked" not in json.dumps({k: report[k] for k in ("store_class", "phase", "attempt")})

    dispatcher._history_wait = SimpleNamespace(step=lambda paths, agent: store.terminal_work_state())
    monkeypatch.setattr(gateway_loops, "_maintain_gateway_history_repairs", lambda: None)
    for _ in range(9):
        dispatcher._history_repair_lane_step()
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("[gateway-loop-error] ")]
    report = json.loads(lines[-1].removeprefix("[gateway-loop-error] "))
    assert report["phase"] == "history_wait_step" and report["attempt"] == 10


@pytest.mark.parametrize("value, expected", [(0, 128), (True, 128), ("x", 128), (7, 7)])
def test_slice_setting_falls_back_to_default_for_invalid_values(value, expected):
    config = SimpleNamespace(retention_scan_slice_entries=value)
    assert conversation_runtime._wake_reconcile_slice_setting(config, "retention_scan_slice_entries") == expected
