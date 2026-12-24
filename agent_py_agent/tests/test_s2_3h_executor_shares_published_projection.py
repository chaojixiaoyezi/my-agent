"""S2-3h：会话发现跨片未完时，执行端直接用规划端已发布的引用投影，不另建第二份。

S2 60 天门留下的 home（每 owner 约 3,000 个线程）在新进程里续跑（相当于网关重启）时，依赖引用视图的删除停住：
- 规划端投影发布后进入会话发现。发现按窗口跨片推进，发现未完时投影留在规划表里，不交给执行端。
- 发现出的动作当片就交给执行器。执行器在执行表里找不到投影，就从头另建一份全量投影，每次调用推进一片。
- 另建期间动作一律 not_started，待办计划又挡住下一窗发现；执行端的构建进度不进维护进度摘要，owner 被判停滞后
  每 300 秒才续一次。约 3,000 个来源的全量构建要两百多片，按 300 秒一片约需 20 小时。

锁定：
- 规划端投影一发布（发现阶段起）就登记给执行端；发现照常在同一投影上续进。
- 整轮会话发现期间只构建一份投影；发现未完时，已发现的过期会话照常回收。
- 同一投影登记在两张表时，一端摘下只摘引用，另一端仍登记着就不关闭；表里若仍出现已关闭的投影，
  规划端与执行端都丢掉它重建，不崩溃也不永久卡住。
- 删除安全不变：执行端仍在每个执行调用里先完整核验再删；被引用的会话不回收。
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


def _owner(root, *, threads, entries):
    home = ensure_my_agent_home(root / "home")
    service = MemoryRetentionService(home_paths=home, candidates=CandidateService(home.owner_memory_candidates_jsonl))
    service.config = SimpleNamespace(retention_scan_slice_entries=entries, retention_scan_slice_bytes=8 * 1024 * 1024,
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


# 过期会话按名字穿插在年轻线程之间（t030x 排在 t030 与 t031 之间），发现要走到后面的窗口才遇到它们。
def _interleaved_expired(home, *, every, count):
    return [_thread(home, f"t{index * every:03d}x", days=400) for index in range(1, count + 1)]


def _count_projections(monkeypatch):
    original, built = scan._PinProjection.__init__, []

    def init(projection, context):
        original(projection, context)
        built.append(projection)

    monkeypatch.setattr(scan._PinProjection, "__init__", init)
    return built


def _discovery_pending(report):
    return any(isinstance(key, str) and key.startswith("conversation:") for key in report.scan_cursor)


# 逐拍 apply，记下每拍：发现是否仍未完、本拍回收的会话数、累计构建的投影数。
def _run(service, expired, built, *, ticks):
    rows = []
    for _ in range(ticks):
        report = service.apply(now=NOW)
        trashed = sum(action.category == "conversation" and action.status == "trashed" for action in report.actions)
        rows.append((_discovery_pending(report), trashed, len(built)))
        if not any(path.exists() for path in expired):
            return rows
    pytest.fail(f"expired conversations were not all trashed: {rows}")


# (h1) 发现跨多片：整轮只构建一份投影，发现未完时已发现的过期会话就被回收。
#   entries=200 时规划片在一个发现窗（128 条）之外仍有余量：执行端完成复核时若在规划上下文上续发现，
#   就会把下一窗推进到未返回的计划之外，那一窗的过期会话要等下一轮投影。
@pytest.mark.parametrize("entries", [32, 200])
def test_executor_reuses_the_published_projection_while_discovery_is_pending(tmp_path, monkeypatch, entries):
    home, service = _owner(tmp_path, threads=300, entries=entries)
    expired = _interleaved_expired(home, every=30, count=9)
    built = _count_projections(monkeypatch)
    rows = _run(service, expired, built, ticks=200)
    assert built and len(built) == 1, rows
    assert any(pending and trashed for pending, trashed, _ in rows), rows


# (h2) 防御：登记着的共享投影已被关闭（某条退休路径漏摘）时，规划端与执行端都丢掉它重建，不永久卡住。
def test_executor_rebuilds_after_the_shared_projection_was_closed(tmp_path, monkeypatch):
    home, service = _owner(tmp_path, threads=60, entries=32)
    expired = _interleaved_expired(home, every=20, count=2)
    owner = Path(home.owner_home_dir)
    for _ in range(200):
        service.apply(now=NOW)
        with scan._PIN_BUILDS_LOCK:
            shared = scan._CURRENT_PIN_BUILDS.get(owner)
        if shared is not None:
            break
    else:
        pytest.fail("the published projection never reached the executor")
    shared.close()
    scan.current_retention_pins(home, (), [], now=NOW)
    with scan._PIN_BUILDS_LOCK:
        assert scan._CURRENT_PIN_BUILDS.get(owner) is not shared
    for _ in range(200):
        service.apply(now=NOW)
        if not any(path.exists() for path in expired):
            break
    assert not any(path.exists() for path in expired)


# (h3) 守护：共享投影不放宽引用保护，被别的线程引用的过期会话不回收，未被引用的照常回收。
def test_referenced_expired_conversation_is_kept_with_the_shared_projection(tmp_path, monkeypatch):
    home, service = _owner(tmp_path, threads=120, entries=32)
    kept = _thread(home, "t045x", days=400)
    _thread(home, "t046", refs=["t045x"])
    trashed = _thread(home, "t090x", days=400)
    for _ in range(200):
        service.apply(now=NOW)
        if not trashed.exists():
            break
    assert not trashed.exists() and kept.exists()


# (h4) 执行端因根不同摘下共享投影时只摘执行表的引用：规划表仍登记着的同一投影不被关闭，发现照常续完。
def test_executor_mismatch_keeps_the_planning_copy_of_the_shared_projection_open(tmp_path, monkeypatch):
    home, service = _owner(tmp_path, threads=120, entries=32)
    expired = _interleaved_expired(home, every=30, count=3)
    owner = Path(home.owner_home_dir)
    for _ in range(200):
        service.apply(now=NOW)
        with scan._PIN_BUILDS_LOCK:
            shared = scan._CURRENT_PIN_BUILDS.get(owner)
            planning = scan._PIN_BUILDS.get(owner)
        if shared is not None and shared is planning:
            break
    else:
        pytest.fail("the published projection was never shared while discovery was pending")
    elsewhere = tmp_path / "elsewhere" / "conversations"
    (elsewhere / "threads").mkdir(parents=True)
    scan.current_retention_pins(home, (elsewhere,), [], now=NOW)
    with scan._PIN_BUILDS_LOCK:
        assert scan._PIN_BUILDS.get(owner) is shared and scan._CURRENT_PIN_BUILDS.get(owner) is not shared
    assert not shared.closed
    _run(service, expired, [], ticks=200)
