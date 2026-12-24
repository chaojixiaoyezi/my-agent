"""第 4 批三方盲审 R3（T4-04）：执行端复核共享投影的推进写进独立的进度键。

S2-3i 只在规划游标里的投影键还在、且 token 与共享投影相同时，才把执行端的推进（阶段、步数）写回该键。两种情况下
写回落空，复核明明在推进，维护进度摘要却连续相同，owner 被判停滞、每 300 秒才续一次：
- 单片/末片发现完成后，_finish_pin_cycle 已弹出投影键；
- 执行端换了投影（重建或保留旧的复核中投影），token 不同。

锁定：
- 执行端的推进写进独立键 execution:pin_progress（只有阶段与步数）：上面两种情况下复核推进时摘要都会变；
- 原投影键 token 相同时照旧跟随（S2-3i 不变）；
- 投影锁被占（不排队等）、投影已关闭时，保留上次写下的值：本次拿不到推进证据，摘要不变；
- 没有待办时删掉该键；执行端反复重建、每次停在同一处时摘要不变，停滞门照旧降频；
- 端到端：被引用检查挡住、只剩末片发现动作在复核的相邻两次调用，推进了摘要就不同；锁被占时两次摘要相同。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store import retention_scan_budget as budgets
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
PROGRESS = "execution:pin_progress"


@pytest.fixture(autouse=True)
def _clean_registries():
    with kept_files.writable_process_scope(False):
        yield
    with scan._PIN_BUILDS_LOCK:
        builds = [*scan._PIN_BUILDS.values(), *scan._CURRENT_PIN_BUILDS.values(), *scan._PARKED_PIN_BUILDS.values()]
        for registry in (scan._PIN_BUILDS, scan._CURRENT_PIN_BUILDS, scan._EXECUTION_PLANS, scan._PARKED_PIN_BUILDS):
            registry.clear()
    for build in {id(build): build for build in builds}.values():
        if isinstance(build, scan._PinProjection):
            build.close()


@dataclass(frozen=True)
class _Plan:
    actions: tuple
    scan_cursor: dict


def _home(tmp_path):
    return SimpleNamespace(owner_home_dir=str(tmp_path / "owner"))


def _projection(home, token="tok-a", phase="verify", steps=5):
    shared = SimpleNamespace(token=token, phase=phase, progress_steps=steps, closed=False, lock=threading.Lock())
    with scan._PIN_BUILDS_LOCK:
        scan._CURRENT_PIN_BUILDS[Path(home.owner_home_dir)] = shared
    return shared


# 函数用途: 以规划游标 cursor 交回一份两动作计划，handled 里的动作算已处理，返回 (新游标, 是否仍有待办)。
def _retain(home, cursor, handled=()):
    actions = (SimpleNamespace(action_id="a1"), SimpleNamespace(action_id="a2"))
    results = [SimpleNamespace(action_id=action.action_id, status="trashed" if action.action_id in handled
                               else "not_started") for action in actions]
    return scan.retain_execution_actions(home, _Plan(actions, cursor), results)


def _token(cursor):
    return maintenance._partial_progress_token(SimpleNamespace(scan_cursor=cursor, actions=()), {})


# 末片发现完成后规划游标里已没有投影键：执行端的推进仍写进独立键，推进一步摘要就变。
def test_progress_is_recorded_after_the_final_discovery_slice(tmp_path):
    home = _home(tmp_path)
    shared = _projection(home)
    first, pending = _retain(home, {})
    assert pending and scan._PIN_CURSOR_KEY not in first
    assert first[PROGRESS] == {"phase": "verify", "steps": 5}
    shared.progress_steps = 6
    second, _ = _retain(home, first)
    assert second[PROGRESS] == {"phase": "verify", "steps": 6}
    assert _token(first) != _token(second), "复核推进了：维护进度摘要随之变化"
    third, _ = _retain(home, second)
    assert _token(third) == _token(second), "没推进：摘要不变，停滞判定照旧"


# 执行端换了投影（token 与规划游标的投影键不同）：投影键原样不动，推进写进独立键。
def test_progress_of_a_replaced_projection_is_recorded_separately(tmp_path):
    home = _home(tmp_path)
    _projection(home, token="tok-new", steps=40)
    planning = {"token": "tok-old", "phase": "discovery", "steps": 7}
    cursor, _ = _retain(home, {scan._PIN_CURSOR_KEY: dict(planning)})
    assert cursor[scan._PIN_CURSOR_KEY] == planning
    assert cursor[PROGRESS] == {"phase": "verify", "steps": 40}


# token 相同时投影键照旧跟随共享投影（S2-3i 原行为）。
def test_a_matching_planning_key_still_follows_the_projection(tmp_path):
    home = _home(tmp_path)
    _projection(home, token="tok-a", steps=9)
    cursor, _ = _retain(home, {scan._PIN_CURSOR_KEY: {"token": "tok-a", "phase": "discovery", "steps": 3, "units": 2}})
    assert cursor[scan._PIN_CURSOR_KEY] == {"token": "tok-a", "phase": "verify", "steps": 9, "units": 2}
    assert cursor[PROGRESS] == {"phase": "verify", "steps": 9}


# 投影锁被别的切片占着时不排队等，两处都保留上次写下的值；投影已关闭同样。
def test_a_busy_or_closed_projection_keeps_the_last_recorded_progress(tmp_path):
    home = _home(tmp_path)
    shared = _projection(home, steps=5)
    first, _ = _retain(home, {scan._PIN_CURSOR_KEY: {"token": "tok-a", "phase": "verify", "steps": 5}})
    shared.progress_steps = 8
    assert shared.lock.acquire(blocking=False)
    try:
        started = time.monotonic()
        busy, pending = _retain(home, first)
        assert time.monotonic() - started < 1.0, "试锁，不排队等别的切片"
    finally:
        shared.lock.release()
    assert pending and busy[PROGRESS] == first[PROGRESS] and busy[scan._PIN_CURSOR_KEY] == first[scan._PIN_CURSOR_KEY]
    shared.closed = True
    closed, _ = _retain(home, first)
    assert closed[PROGRESS] == first[PROGRESS] and _token(closed) == _token(first)


# 没有待办了：删掉进度键（与待办令牌一起）；没有共享投影时不凭空写。
def test_no_pending_actions_drop_the_progress_key(tmp_path):
    home = _home(tmp_path)
    _projection(home)
    cursor, _ = _retain(home, {})
    assert PROGRESS in cursor and scan._EXECUTION_CURSOR_KEY in cursor
    done, pending = _retain(home, cursor, handled=("a1", "a2"))
    assert not pending and PROGRESS not in done and scan._EXECUTION_CURSOR_KEY not in done
    with scan._PIN_BUILDS_LOCK:
        scan._CURRENT_PIN_BUILDS.clear()
    alone, pending = _retain(home, {})
    assert pending and PROGRESS not in alone


# 执行端反复重建、每次停在同一处（阶段、步数相同，只有 token 不同）：摘要不变，停滞门照旧降频。
def test_rebuilds_that_stop_at_the_same_place_keep_the_same_token(tmp_path):
    home = _home(tmp_path)
    _projection(home, token="tok-1", phase="build", steps=3)
    first, _ = _retain(home, {})
    _projection(home, token="tok-2", phase="build", steps=3)
    second, _ = _retain(home, first)
    assert _token(first) == _token(second)


@pytest.fixture
def entry_slices(monkeypatch):
    # 只按条目预算切片，不让机器速度决定切片边界；引用时钟快 60 秒，来源一写完即已沉降。
    monkeypatch.setattr(budgets, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(scan.reference_pins, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + 60_000_000_000))


def _thread(home, thread_id, *, days=0):
    path = Path(home.owner_home_dir) / "conversations" / "threads" / f"{thread_id}.json"
    thread = ConversationThread(thread_id=thread_id, canonical_user_id="probe",
                                updated_at=(NOW - timedelta(days=days)).timestamp(), metadata={"source_refs": []})
    write_private_json_file_atomic(path, thread.to_dict())
    return path


def _shared_steps(home):
    with scan._PIN_BUILDS_LOCK:
        shared = scan._CURRENT_PIN_BUILDS.get(Path(home.owner_home_dir))
    return None if shared is None else (shared.token, shared.progress_steps)


def _verifying_only(report):
    return (scan._EXECUTION_CURSOR_KEY in report.scan_cursor and bool(report.actions)
            and all(action.status == "not_started" for action in report.actions))


# 函数用途: 建 120 个会话的 owner，过期会话名字排在最后（末片发现才找到）；宽切片建完并发布共享投影后每片收窄到
#   1 个条目，执行端复核一个动作要跨多次调用。
def _final_slice_owner(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    service = MemoryRetentionService(home_paths=home, candidates=CandidateService(home.owner_memory_candidates_jsonl))
    service.config = SimpleNamespace(retention_scan_slice_entries=64, retention_scan_slice_bytes=8 * 1024 * 1024,
                                     retention_scan_slice_ms=10_000)
    for index in range(120):
        _thread(home, f"t{index:03d}")
    (Path(home.owner_trash_dir) / "retention" / "conversation").mkdir(parents=True, exist_ok=True)
    expired = [_thread(home, f"z{index:03d}x", days=400) for index in range(1, 5)]
    for _ in range(200):
        service.apply(now=NOW)
        if _shared_steps(home) is not None:
            service.config.retention_scan_slice_entries = 1
            return home, service, expired
    pytest.fail("the shared projection was never published")


# 端到端：末片发现出的动作在复核时，规划游标已没有投影键；相邻两次只复核的调用，共享投影推进了摘要就不同（基线上
#   这几次摘要完全相同，被判停滞）。复核完、删掉过期会话后进度键随待办一起删除。
def test_final_slice_verification_progress_changes_the_progress_token(tmp_path, entry_slices):
    home, service, expired = _final_slice_owner(tmp_path)
    rows = []
    for _ in range(400):
        report = service.apply(now=NOW)
        rows.append((_verifying_only(report) and scan._PIN_CURSOR_KEY not in report.scan_cursor, _shared_steps(home),
                     maintenance._partial_progress_token(report, {})))
        if not any(path.exists() for path in expired):
            break
    assert not any(path.exists() for path in expired), rows[-5:]
    advanced = [(before, after) for before, after in zip(rows, rows[1:])
                if before[0] and after[0] and before[1] is not None and after[1] is not None
                and before[1][0] == after[1][0] and after[1][1] > before[1][1]]
    assert len(advanced) >= 3, "场景确实出现了“末片发现后只剩执行端在复核且推进”的相邻两次调用"
    assert all(before[2] != after[2] for before, after in advanced), advanced[:3]
    assert PROGRESS not in report.scan_cursor, "没有待办了，进度键随之删除"


# 端到端：同一末片状态下冻结共享投影（锁被占，执行端借用失败、不推进），两次调用摘要相同，停滞判定照旧生效。
def test_final_slice_without_progress_keeps_the_same_token(tmp_path, entry_slices):
    home, service, expired = _final_slice_owner(tmp_path)
    for _ in range(400):
        report = service.apply(now=NOW)
        if _verifying_only(report) and scan._PIN_CURSOR_KEY not in report.scan_cursor:
            break
        if not any(path.exists() for path in expired):
            pytest.fail("every expired conversation went before the final-slice verification")
    else:
        pytest.fail("the executor never verified a final-slice action")
    with scan._PIN_BUILDS_LOCK:
        shared = scan._CURRENT_PIN_BUILDS[Path(home.owner_home_dir)]
    assert shared.lock.acquire(blocking=False)
    try:
        before = _shared_steps(home)
        first = service.apply(now=NOW)
        second = service.apply(now=NOW)
        assert _shared_steps(home) == before
    finally:
        shared.lock.release()
    assert _verifying_only(first) and _verifying_only(second)
    assert maintenance._partial_progress_token(first, {}) == maintenance._partial_progress_token(second, {})
