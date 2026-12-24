"""S2-3i：规划端被待办计划挡住、只剩执行端在复核共享投影时，复核的推进也算维护进度。

S2 60 天组末态 home 的新进程回放里，owner 的维护标记长期是 maintenance_partial_stalled=true：
- 发现出的动作交给执行端后，规划端每片只续办这份待办，返回的扫描游标是规划时存下的那份，原样不变。
- 执行端每次调用都在推进共享投影的复核（约 3,000 个来源时 stat 扫超过 25 ms 片预算，3–4 次调用才复核完一个动作），
  但这份推进不在游标里。
- 维护进度摘要连续两轮相同即判停滞，owner 改为每 300 秒续一次，每 owner 每小时只回收几条过期会话。

用例里时钟冻结、只按条目切片：先用宽切片建完并发布共享投影，再把每片收窄到 1 个条目，执行端复核一个动作就要
跨多次调用，与生产上按时间片跨调用的形态相同。

锁定：
- 执行端只复核、不删除的相邻两次调用之间，共享投影推进了，返回的扫描游标就随之变化，维护进度摘要不同，不判停滞。
- 投影没有推进时游标不变，停滞判定照旧生效。
- 被引用的过期会话照旧保留（删除安全不因游标变化放宽）。
"""
from __future__ import annotations

import time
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


@pytest.fixture(autouse=True)
def _entry_budget_and_clean_registries(monkeypatch):
    # 只按条目预算切片，不让机器速度决定切片边界；用例结束关闭本进程的全部投影与待办。
    monkeypatch.setattr(budgets, "time", SimpleNamespace(monotonic=lambda: 0.0))
    with kept_files.writable_process_scope(False):
        yield
    with scan._PIN_BUILDS_LOCK:
        builds = [*scan._PIN_BUILDS.values(), *scan._CURRENT_PIN_BUILDS.values(), *scan._PARKED_PIN_BUILDS.values()]
        for registry in (scan._PIN_BUILDS, scan._CURRENT_PIN_BUILDS, scan._EXECUTION_PLANS, scan._PARKED_PIN_BUILDS):
            registry.clear()
    for build in {id(build): build for build in builds}.values():
        build.close()


@pytest.fixture(autouse=True)
def _settled_clock(monkeypatch):
    # 引用时钟比墙钟快60秒：来源一写完即已沉降，结果只由代次与预算决定。
    monkeypatch.setattr(scan.reference_pins, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + 60_000_000_000))


def _owner(root, *, threads):
    home = ensure_my_agent_home(root / "home")
    service = MemoryRetentionService(home_paths=home, candidates=CandidateService(home.owner_memory_candidates_jsonl))
    service.config = SimpleNamespace(retention_scan_slice_entries=64, retention_scan_slice_bytes=8 * 1024 * 1024,
                                     retention_scan_slice_ms=10_000)
    for index in range(threads):
        _thread(home, f"t{index:03d}")
    (Path(home.owner_trash_dir) / "retention" / "conversation").mkdir(parents=True, exist_ok=True)
    return home, service


def _thread(home, thread_id, *, days=0, refs=()):
    path = Path(home.owner_home_dir) / "conversations" / "threads" / f"{thread_id}.json"
    thread = ConversationThread(thread_id=thread_id, canonical_user_id="probe",
                                updated_at=(NOW - timedelta(days=days)).timestamp(), metadata={"source_refs": list(refs)})
    write_private_json_file_atomic(path, thread.to_dict())
    return path


def _shared_steps(home):
    with scan._PIN_BUILDS_LOCK:
        shared = scan._CURRENT_PIN_BUILDS.get(Path(home.owner_home_dir))
    return None if shared is None else (shared.token, shared.progress_steps)


def _publish_then_narrow(home, service):
    # 宽切片建完并发布共享投影后，每片收窄到 1 个条目：执行端复核一个动作要跨多次调用。
    for _ in range(200):
        service.apply(now=NOW)
        if _shared_steps(home) is not None:
            service.config.retention_scan_slice_entries = 1
            return
    pytest.fail("the shared projection was never published")


def _verifying_only(report):
    # 本次调用只有执行端在复核：待办仍在、没有任何动作被处理（全部 not_started）。
    return (scan._EXECUTION_CURSOR_KEY in report.scan_cursor and bool(report.actions)
            and all(action.status == "not_started" for action in report.actions))


# 逐次 apply，记下每次：是否只有执行端在复核、共享投影的推进位置、维护进度摘要。
def _run(home, service, expired, *, ticks):
    rows = []
    for _ in range(ticks):
        report = service.apply(now=NOW)
        rows.append((_verifying_only(report), _shared_steps(home), maintenance._partial_progress_token(report, {})))
        if not any(path.exists() for path in expired):
            break
    return rows


# (i1) 执行端只复核的相邻两次调用，共享投影推进了，维护进度摘要就不同。
def test_executor_verification_progress_changes_the_progress_token(tmp_path):
    home, service = _owner(tmp_path, threads=120)
    expired = [_thread(home, f"t{index * 24:03d}x", days=400) for index in range(1, 5)]
    _publish_then_narrow(home, service)
    rows = _run(home, service, expired, ticks=400)
    assert not any(path.exists() for path in expired), rows[-5:]
    advanced = [(before, after) for before, after in zip(rows, rows[1:])
                if before[0] and after[0] and before[1] is not None and after[1] is not None
                and before[1][0] == after[1][0] and after[1][1] > before[1][1]]
    # 场景确实出现了"只有执行端在复核且共享投影推进"的相邻两次调用。
    assert len(advanced) >= 3, rows[:40]
    assert all(before[2] != after[2] for before, after in advanced), advanced[:5]


# (i2) 共享投影没有推进时（同一投影、同一推进位置），只复核的相邻两次调用摘要相同，停滞判定照旧生效。
def test_unchanged_projection_progress_keeps_the_same_token(tmp_path):
    home, service = _owner(tmp_path, threads=120)
    expired = [_thread(home, f"t{index * 24:03d}x", days=400) for index in range(1, 5)]
    _publish_then_narrow(home, service)
    for _ in range(200):
        if _verifying_only(service.apply(now=NOW)):
            break
        if not any(path.exists() for path in expired):
            pytest.fail("every expired conversation went before the executor waited on verification")
    else:
        pytest.fail("the executor never waited on verification")
    # 冻结共享投影：执行端借用失败（锁被占），本次调用不推进任何复核。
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


# (i3) 守护：被别的线程引用的过期会话不因游标变化被回收，未被引用的照常回收。
def test_referenced_expired_conversation_is_kept(tmp_path):
    home, service = _owner(tmp_path, threads=120)
    kept = _thread(home, "t045x", days=400)
    _thread(home, "t046", refs=["t045x"])
    trashed = [_thread(home, f"t{index:03d}x", days=400) for index in (30, 90)]
    _publish_then_narrow(home, service)
    _run(home, service, trashed, ticks=400)
    assert not any(path.exists() for path in trashed) and kept.exists()
