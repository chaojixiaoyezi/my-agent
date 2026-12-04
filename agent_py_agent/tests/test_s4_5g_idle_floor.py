"""S4-5g：无客户端空载时各后台车道每个空闲周期只做 O(1) 文件系统工作，真实变化仍在原时限内被处理。"""
from __future__ import annotations

import collections
import json
import os
import sqlite3
import time
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.io import fcntl
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, discovery_record_scope
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry

DAY = 86400.0
_COUNTED = ("stat", "lstat", "fstat", "open", "scandir", "listdir")


# LLM: 计数替身只包一层真实函数并放进 os.supports_* 集合，dir_fd/no-follow 分支与真实调用完全一致；退出时还原。
# 函数用途: 在作用域内统计 os 层 stat/lstat/fstat/open/scandir/listdir 调用次数。
@contextmanager
def _fs_calls():
    counts = collections.Counter()
    originals = {name: getattr(os, name) for name in _COUNTED}
    added = []
    for name, real in originals.items():
        def stand_in(*args, _real=real, _name=name, **kwargs):
            counts[_name] += 1
            return _real(*args, **kwargs)
        for capability in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
            if real in capability:
                capability.add(stand_in)
                added.append((capability, stand_in))
        setattr(os, name, stand_in)
    try:
        yield counts
    finally:
        for name, real in originals.items():
            setattr(os, name, real)
        for capability, stand_in in added:
            capability.discard(stand_in)


# LLM: 与 test_conveyor_m18 同一构造路径，只改状态与更新时刻；写盘后把目录 mtime 拨回，模拟已静置的回执目录。
# 函数用途: 写一条控制回执并返回其路径。
def _receipt(paths, name, *, state="completed", updated_at, owner=None):
    owner = owner or OwnerIdentity("local", "user", "main")
    scope = GatewayControlScope(owner.owner_id, owner.provider, "chat", {"message_id": name}, resolved_owner=owner)
    operation, digest = ops.gateway_control_operation_identity(scope, "/stop")
    receipt = ops._new_control_operation_receipt(scope, "stop", "/stop", operation, digest)
    receipt = replace(receipt, state=state, updated_at=updated_at,
                      result={"kind": "stop", "ok": True, "message": "done"} if state == "completed" else {})
    path = ops.gateway_control_operation_path(paths, operation)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt.to_dict()), encoding="utf-8")
    return path


# 函数用途: 把回执目录 mtime 拨到 60 秒前，越过整轮证明的「目录过新」窗口。
def _settle_directory(paths):
    directory = paths.root / "control_operations"
    past = time.time() - 60
    os.utime(directory, (past, past))


# 函数用途: 反复跑退役片直到一整轮扫完（budget_exhausted=False），返回最后一片结果。
def _full_pass(paths, *, now, max_entries=64):
    for _ in range(200):
        result = ops.prune_terminal_control_operations(paths, now=now, retention_days=7,
                                                       max_entries=max_entries, max_ms=5000)
        if not result["budget_exhausted"]:
            return result
    raise AssertionError("retention pass did not finish")


# LLM: 大量未到龄终态回执、目录静置：干净整轮之后的空载片只做常数次 stat，不随回执数增长，也不读任何回执。
# 函数用途: 验证控制回执退役空载片为 O(1) 文件系统工作。
@pytest.mark.skipif(fcntl is None, reason="需要原文件事务和目录句柄")
def test_retention_idle_slice_is_constant_fs_work(tmp_path):
    paths = gateway_paths_from_root(tmp_path.resolve())
    now = 100 * DAY
    for index in range(150):
        _receipt(paths, f"young-{index}", updated_at=now - DAY)
    _settle_directory(paths)
    _full_pass(paths, now=now)
    for _ in range(3):
        with _fs_calls() as counts:
            result = ops.prune_terminal_control_operations(paths, now=now + 60, retention_days=7,
                                                           max_entries=64, max_ms=5000)
        assert result == dict(examined=0, removed=0, kept_nonterminal=0, kept_referenced=0, budget_exhausted=False)
        assert sum(counts.values()) <= 2, counts


# LLM: 证明成立后新增一条回执（原子写口同目录换名，目录戳必变），下一片立即恢复整轮扫描并看到新条目。
# 函数用途: 验证新回执在下一片内被处理，不被证明挡住。
@pytest.mark.skipif(fcntl is None, reason="需要原文件事务和目录句柄")
def test_retention_new_receipt_is_examined_on_next_slice(tmp_path):
    paths = gateway_paths_from_root(tmp_path.resolve())
    now = 100 * DAY
    for index in range(20):
        _receipt(paths, f"young-{index}", updated_at=now - DAY)
    _settle_directory(paths)
    _full_pass(paths, now=now)
    fresh = _receipt(paths, "late-old", updated_at=now - 30 * DAY)
    result = _full_pass(paths, now=now)
    assert result["examined"] == 21 and result["removed"] == 1
    assert not fresh.exists()


# LLM: 证明里记的是整轮最早的未到龄终态时刻；时间越过它加保留期后下一片必须重扫并退役，不被证明拖到目录变化。
# 函数用途: 验证最早保留期限一到，空载跳过即失效并按时退役。
@pytest.mark.skipif(fcntl is None, reason="需要原文件事务和目录句柄")
def test_retention_due_deadline_ends_the_skip(tmp_path):
    paths = gateway_paths_from_root(tmp_path.resolve())
    now = 100 * DAY
    oldest = _receipt(paths, "oldest", updated_at=now - 6 * DAY)
    keep = _receipt(paths, "newer", updated_at=now - DAY)
    _settle_directory(paths)
    _full_pass(paths, now=now)
    still = ops.prune_terminal_control_operations(paths, now=now + DAY - 60, retention_days=7, max_ms=5000)
    assert still["examined"] == 0 and oldest.exists()
    due = _full_pass(paths, now=now + DAY + 60)
    assert due["removed"] == 1 and not oldest.exists() and keep.exists()


@pytest.mark.skipif(fcntl is None, reason="需要原文件事务和目录句柄")
@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_alice")])
def test_inert_nonterminal_receipt_keeps_proof_until_atomic_state_change(tmp_path, owner):
    paths = gateway_paths_from_root(tmp_path.resolve())
    now = 100 * DAY
    pending = _receipt(paths, "pending", state="prepared", updated_at=now - 30 * DAY, owner=owner)
    for index in range(150):
        _receipt(paths, f"young-{index}", updated_at=now - DAY, owner=owner)
    _settle_directory(paths)
    _full_pass(paths, now=now)

    for _ in range(3):
        with _fs_calls() as counts:
            result = ops.prune_terminal_control_operations(paths, now=now + 60, retention_days=7,
                                                           max_entries=64, max_ms=5000)
        assert result["examined"] == 0 and pending.exists()
        assert sum(counts.values()) <= 2, counts

    receipt = ops.GatewayControlOperationReceipt.from_dict(json.loads(pending.read_text(encoding="utf-8")))
    completed = replace(receipt, state="completed", updated_at=now - 8 * DAY,
                        result={"kind": "stop", "ok": True, "message": "done"})
    ops._write_control_receipt(paths, receipt.operation_id, completed)

    result = _full_pass(paths, now=now, max_entries=200)
    assert result["examined"] == 151 and result["removed"] == 1
    assert not pending.exists()


# LLM: 目录刚被改过（仍在过新窗口内）时整轮扫完也不发证明，避免粗粒度时间戳同格新增被漏看。
# 函数用途: 验证过新的目录戳不产生跳过。
@pytest.mark.skipif(fcntl is None, reason="需要原文件事务和目录句柄")
def test_retention_recent_directory_stamp_is_not_trusted(tmp_path):
    paths = gateway_paths_from_root(tmp_path.resolve())
    now = 100 * DAY
    for index in range(4):
        _receipt(paths, f"young-{index}", updated_at=now - DAY)
    _full_pass(paths, now=now)
    assert _full_pass(paths, now=now)["examined"] == 4


# LLM: 只替换模型无关的规划业务（同 test_gateway_owner_idle_backoff），用真实目录、真实登记表和可控单调时钟。
# 函数用途: 准备带共享登记表的后台规划者及计数用的规划调用表。
def _supervisor(tmp_path, monkeypatch, *, cap=10.0):
    clock, calls = [100.0], []
    monkeypatch.setattr(loops.time, "monotonic", lambda: clock[0])
    root = tmp_path / "conversations"
    store = SimpleNamespace(root=root)
    for attr, name in (("wake_queue_dir", "wake_queue"), ("policies_dir", "progress_policies"),
                       ("tasks_dir", "tasks"), ("observations_dir", "observations")):
        path = root / name
        path.mkdir(parents=True)
        setattr(store, attr, path)
    db = tmp_path / "runtime.db"
    db.write_bytes(b"initial")
    agent = SimpleNamespace(
        config=SimpleNamespace(background_owner_workers=4, background_threads_per_owner=4,
                               background_idle_owner_max_backoff_seconds=cap),
        home_paths=SimpleNamespace(owner_home_dir=tmp_path),
        subagents=SimpleNamespace(runtime_db=SimpleNamespace(db_path=db)),
    )
    scheduler = SimpleNamespace(store=store, runtime=SimpleNamespace(agent=agent), ready=())
    scheduler.prepare_tick = lambda **kwargs: calls.append(clock[0])
    scheduler.ready_thread_ids = lambda **kwargs: scheduler.ready
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent, supervisor._base_scheduler = agent, scheduler
    supervisor._owner_schedulers, supervisor._inflight = {}, {}
    supervisor._lane_retry, supervisor._registry = BackgroundLaneRetry(), ActiveOwnerRegistry()
    supervisor._owner_pool = None
    supervisor._submit_thread_candidates = lambda rows, **kwargs: None
    return supervisor, clock, calls


# LLM: 空载两分钟内 Gateway 自己的发现每 5 秒补登记一次同一 owner：规划次数必须收敛到封顶节拍（约 1/10 s），
#   不能被补登记反复清零退避（基线约每 5 秒 3 次规划）。
# 函数用途: 验证后台发现补登记不重置 owner 规划退避，空闲规划落在封顶节拍。
def test_discovery_rerecords_let_idle_owner_settle_at_the_cap(tmp_path, monkeypatch):
    supervisor, clock, calls = _supervisor(tmp_path, monkeypatch)
    owner = OwnerIdentity.local_main()
    supervisor._registry.record(owner)
    start = clock[0]
    while clock[0] < start + 120:
        if int((clock[0] - start) * 10) % 50 == 0:
            with discovery_record_scope():
                supervisor._registry.record(owner, hard=True)
        supervisor._submit_ready_thread_ticks()
        clock[0] = round(clock[0] + 0.1, 1)
    assert len(calls) <= 18, len(calls)


# LLM: 真实入站登记（作用域外的 record）仍立即清零退避：下一拍就规划，时限不变。
# 函数用途: 验证新活动在下一拍内恢复规划。
def test_real_inbound_record_still_resets_on_next_tick(tmp_path, monkeypatch):
    supervisor, clock, calls = _supervisor(tmp_path, monkeypatch)
    owner = OwnerIdentity.local_main()
    for _ in range(6):
        supervisor._submit_ready_thread_ticks()
        clock[0] += 10.0
    supervisor._submit_ready_thread_ticks()
    before = len(calls)
    clock[0] += 0.5
    with discovery_record_scope():
        supervisor._registry.record(owner)
    supervisor._submit_ready_thread_ticks()
    assert len(calls) == before
    supervisor._registry.record(owner)
    supervisor._submit_ready_thread_ticks()
    assert len(calls) == before + 1


# LLM: 新唤醒写进 wake_queue/normal 子目录（父目录 mtime 不变），不经任何登记表活动：下一拍就必须规划，
#   不能等退避（发现补登记不再算活动后，这条立即路径靠签名里的子目录 stat）。
# 函数用途: 验证子目录里的新唤醒文件在下一拍内清零退避并规划。
def test_new_wake_file_in_queue_subdirectory_resets_on_next_tick(tmp_path, monkeypatch):
    supervisor, clock, calls = _supervisor(tmp_path, monkeypatch)
    lane = tmp_path / "conversations" / "wake_queue" / "normal"
    lane.mkdir()
    for _ in range(6):
        supervisor._submit_ready_thread_ticks()
        clock[0] += 10.0
    supervisor._submit_ready_thread_ticks()
    before = len(calls)
    clock[0] += 0.5
    (lane / "wake-new.json").write_text("{}", encoding="utf-8")
    supervisor._submit_ready_thread_ticks()
    assert len(calls) == before + 1


# LLM: 作用域只影响活动时刻；登记时刻照常刷新，所以并发的空闲退休检查仍被发现补登记挡住。
# 函数用途: 验证发现补登记仍保护 owner 不被旧空闲检查退休。
def test_discovery_record_still_protects_against_idle_discard():
    registry = ActiveOwnerRegistry()
    owner = OwnerIdentity.provider_user("feishu", "u1")
    key = (owner.provider, owner.owner_kind, owner.owner_id)
    registry.record(owner)
    touched = registry._recorded_at[key]
    activity = registry._activity_at[key]
    time.sleep(0.002)
    with discovery_record_scope():
        registry.record(owner)
    assert registry._activity_at[key] == activity
    assert registry.discard_idle(key, touched) is False
    assert registry.discard_idle(key, registry._recorded_at[key]) is True
    assert key not in registry._activity_at


# LLM: 两条 Gateway 发现入口（后台主循环发现页、孤儿收敛播种）都在作用域内补登记：登记时刻前进，活动时刻不动。
# 函数用途: 验证 gateway_loops 的两条发现入口不推进 owner 活动时刻。
def test_gateway_discovery_entries_record_without_activity(monkeypatch):
    owner = OwnerIdentity.provider_user("feishu", "u2")
    key = (owner.provider, owner.owner_kind, owner.owner_id)
    registry = ActiveOwnerRegistry()
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._registry = registry
    future = Future()
    future.set_result(SimpleNamespace(hard_owners=[owner], soft_owners=[], next_cursor=None))
    supervisor._apply_owner_discovery(future, None, 60.0)
    assert key in registry._recorded_at and key not in registry._activity_at

    reconciler = object.__new__(loops._GatewayOrphanReconciler)
    reconciler._registry = registry
    reconciler._base_agent = SimpleNamespace(home_paths=SimpleNamespace(owners_dir="/nonexistent"),
                                             config=SimpleNamespace(owner_agent_pool_max_agents=8))
    reconciler._discovery_cursor = None

    def seed(target, owners_dir, *, limit, after_cursor):
        target.record(owner, hard=True)
        return SimpleNamespace(next_cursor=None, seeded=1, scanned=1)

    monkeypatch.setattr(loops, "seed_registry_page_from_disk", seed)
    before = registry._recorded_at[key]
    time.sleep(0.002)
    reconciler._seed_owner_registry()
    assert registry._recorded_at[key] > before and key not in registry._activity_at


# LLM: 空载发现每次都调这个游标读口：游标值不变时不能开写事务（否则 runtime.db WAL 前进，规划器误判有写入）。
# 函数用途: 验证任务运行收口游标不变时不写 runtime.db。
def test_unchanged_task_run_cursor_does_not_write_runtime_db(tmp_path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "home" / "runtime.db")
    repo.next_open_task_runs_reconcile_page()
    opened, original = [], repo.transaction

    def counted(*args, **kwargs):
        opened.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, "transaction", counted)
    with closing(sqlite3.connect(repo.db_path)) as probe:
        before = probe.execute("PRAGMA data_version").fetchone()[0]
        for _ in range(3):
            assert list(repo.next_open_task_runs_reconcile_page()) == []
        after = probe.execute("PRAGMA data_version").fetchone()[0]
    assert opened == [] and before == after
