"""空载优化的接管、溢出恢复与分片边界；不启动网关或任何工作进程。"""
from collections import OrderedDict
from itertools import count
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts import request_context as history
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry
from agent_py_agent.tests.test_r5_idle_maintenance import _world
from agent_py_agent.tests.test_s4_5g_idle_floor import DAY, _full_pass, _receipt, _settle_directory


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
    clock[0] += 31
    _full_pass(paths, now=now)
    assert not late.exists()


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
