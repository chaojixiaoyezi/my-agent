"""空载优化的接管、溢出恢复与分片边界；不启动网关或任何工作进程。"""
from collections import OrderedDict
from itertools import count
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts import request_context as history
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry
from agent_py_agent.tests.test_r5_idle_maintenance import _world
from agent_py_agent.tests.test_s4_5g_idle_floor import (
    DAY,
    _fs_calls,
    _full_pass,
    _receipt,
    _settle_directory,
)


def test_takeover_does_not_defer_an_already_ready_job(monkeypatch):
    key = ("root", "first")
    queue = OrderedDict([(key, (object(), 0, 0.0, ""))])
    monkeypatch.setattr(history, "_HISTORY_REPAIR_QUEUE", queue)
    monkeypatch.setattr(history, "_HISTORY_REPAIR_RUNNING", set())
    monkeypatch.setattr(history, "time", SimpleNamespace(monotonic=count(100).__next__))
    ran = []
    monkeypatch.setattr(history, "_maintain_history_repair", lambda job: ran.append(job[0]))
    assert history.maintain_gateway_history_repairs(limit=1) == 1
    assert ran == [key]


def test_in_place_repair_beyond_receipt_cache_is_found_at_next_audit(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(ops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=ops.time.time))
    paths = gateway_paths_from_root(tmp_path)
    now = DAY * 100
    saved = {}
    for i in range(ops._CONTROL_RECHECK_LIMIT + 5):
        path = _receipt(paths, f"archived-{i}", updated_at=now - DAY * 9)
        saved[path] = path.read_bytes()
        path.write_bytes(b"{")
    _settle_directory(paths)
    _full_pass(paths, now=now)
    proof = ops._CONTROL_RETENTION_PROOFS[paths.root]
    assert len(proof.recheck) == ops._CONTROL_RECHECK_LIMIT
    late = next(path for path in saved if path.name not in proof.recheck)
    late.write_bytes(saved[late])
    _full_pass(paths, now=now)
    assert late.exists()
    clock[0] += ops._CONTROL_FULL_AUDIT_SECONDS
    _full_pass(paths, now=now)
    assert not late.exists()


@pytest.mark.parametrize("size", [133, 1330])
def test_hourly_audit_rotates_unresolved_receipts(tmp_path, monkeypatch, size, capsys):
    clock = [100.0]
    monkeypatch.setattr(ops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=ops.time.time))
    paths = gateway_paths_from_root(tmp_path)
    owners = (OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_synthetic"))
    now = DAY * 100
    saved = {}
    for i in range(size):
        path = _receipt(paths, f"damaged-{i}", updated_at=now - DAY * 9, owner=owners[i % 2])
        saved[path] = path.read_bytes()
        path.write_bytes(b"{")
    _settle_directory(paths)
    hour = ops._CONTROL_FULL_AUDIT_SECONDS
    limit = ops._CONTROL_RECHECK_LIMIT
    # 含第一次建证明，整点之前每 30 秒跑一轮。复核页会改变队列顺序，不能挪动下次审计的起点。
    with _fs_calls() as calls:
        _full_pass(paths, now=now)
        first = tuple(ops._CONTROL_RETENTION_PROOFS[paths.root].recheck)
        for elapsed in range(30, hour, 30):
            clock[0] = 100.0 + elapsed
            _full_pass(paths, now=now + elapsed)
    with capsys.disabled():
        print(f"回执 {size} 条，首小时列目录 {calls['scandir']} 次")
    assert calls["scandir"] == 1
    assert len(first) == limit
    proof = ops._CONTROL_RETENTION_PROOFS[paths.root]
    assert set(first) == set(proof.recheck) and first != tuple(proof.recheck)
    seen = set(first)
    for turn in range(1, (size + limit - 1) // limit):
        clock[0] = 100.0 + turn * hour
        _full_pass(paths, now=now + turn * hour)
        page = ops._CONTROL_RETENTION_PROOFS[paths.root].recheck
        assert len(page) == limit
        assert len(set(page) - seen) == min(size - len(seen), limit)
        seen.update(page)
    assert seen == {path.name for path in saved}
    # 末页内原地修复，不等下一次目录审计就能按原事务退役。
    repaired = next(path for path in saved if path.name in page and path.name not in first)
    repaired.write_bytes(saved[repaired])
    for _ in range(limit // ops._ControlRetentionScan.recheck_page_size):
        _full_pass(paths, now=now + turn * hour)
        if not repaired.exists():
            break
    assert not repaired.exists()
    _settle_directory(paths)
    _full_pass(paths, now=now + turn * hour)
    new = _receipt(paths, "newly-arrived", updated_at=now - DAY * 9, owner=owners[1])
    _full_pass(paths, now=now + turn * hour)
    assert not new.exists()


def test_background_pin_tracks_soft_promotion_and_eviction(tmp_path):
    pool = OwnerScopedAgentPool(SimpleNamespace(), tmp_path, max_agents=4)
    shared = SimpleNamespace()
    pool._builder = lambda *_: shared
    first = OwnerIdentity.provider_user("feishu", "one")
    assert pool.get(first, hard=False) is shared
    with pool.pin_background(shared) as resident:
        assert not resident
    assert pool.get(first) is shared
    assert not pool.evict_soft_agent_id(id(shared))
    with pool.pin_background(shared) as resident:
        assert resident and pool.pinned_count == 1
    key = first.provider, first.owner_kind, first.owner_id
    assert pool.detach_idle(key, shared, pool._last_used[key]) is shared
    with pool.pin_background(shared) as resident:
        assert not resident and pool.pinned_count == 0
    assert not pool.has_hard_agent(shared) and pool.pinned_count == 0


def test_due_retry_index_discards_exact_owner_and_evicts_old_keys():
    retry = BackgroundLaneRetry()
    for i in range(1100):
        retry.failed("first", str(i), RuntimeError("synthetic"), delay=60)
    assert retry.count("first") == 1024
    retry.failed("second", "1099", RuntimeError("synthetic"), delay=60)
    assert retry.count("first") == 1023
    assert retry.cooling("second") == {"1099"}
    retry.discard_owner("first")
    assert retry.count("first") == 0 and retry.count("second") == 1
    retry.succeeded("second", "1099")
    assert not retry._failures and not retry._owner_threads


def test_busy_thread_page_cannot_hide_completed_tail():
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._inflight = OrderedDict()
    supervisor._active_by_owner = {"main": set()}
    checked = []
    for i in range(200):
        supervisor._inflight["main", str(i)] = SimpleNamespace(
            done=lambda i=i: checked.append(i) is None and i >= 120, exception=lambda: None, result=lambda: [])
        supervisor._active_by_owner["main"].add(str(i))
    for _ in range(4):
        checked.clear()
        supervisor._collect_finished_ticks()
        assert len(checked) <= 64
    assert supervisor._active_threads_for_owner("main") == {str(i) for i in range(120)}
    assert len(supervisor._inflight) == 120


def test_deadline_cut_preserves_unvisited_owner_suffix(tmp_path, monkeypatch):
    supervisor, owners, _, _ = _world(tmp_path, 40)
    pool = supervisor._owner_pool
    clock, seen = [100_000_000.0], []
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    peek = pool.peek

    def slow(owner, *, planner):
        assert planner is True
        seen.append(owner)
        clock[0] += 2.0
        return peek(owner, planner=planner)

    monkeypatch.setattr(pool, "peek", slow)
    for _ in range(60):
        supervisor._sync_owner_schedulers()
    assert set(seen) == set(owners)
