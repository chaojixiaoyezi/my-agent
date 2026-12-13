"""空载增量证据：无提示轮转、到期资格及启动投影；仅用合成目录。"""
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.io import verified_read_cache
from agent_py_agent.agent.owner_scoped_pool import discovery_record_scope
from agent_py_agent.agent.scheduler import SchedulerDueIndex
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests import test_r5_idle_scaling_gate as gate
from agent_py_agent.tests.test_r5_idle_owner_sync import _user
from agent_py_agent.tests.test_r5_idle_owner_sync import case as case


def _residents(case, tmp_path, monkeypatch):
    sup, pool, _ = case
    owners = [_user(i) for i in range(40)]
    clock = [100.0]
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 500.0))
    sup._wake_event = None
    sup._base_scheduler.scheduler_service.repository = SimpleNamespace(store_path=tmp_path / "base")
    with discovery_record_scope():
        for i, owner in enumerate(owners):
            pool.get(owner).scheduler_repository = SimpleNamespace(store_path=tmp_path / f"row-{i}")
            sup._registry.record(owner)
    for _ in range(3):
        sup.tick()
    seen = []
    plan = sup._plan_owner_threads

    def trace(key, *args, **kwargs):
        seen.append(key)
        return plan(key, *args, **kwargs)

    monkeypatch.setattr(sup, "_plan_owner_threads", trace)
    return sup, pool, owners, clock, seen


def test_proven_idle_without_hints_has_bounded_fair_disk_probes(case, tmp_path, monkeypatch):
    sup, _, _, _, seen = _residents(case, tmp_path, monkeypatch)
    expected = list(sup._scheduler_order)
    # 在同一退避窗口逐拍推进，不以到期强制唤醒代替对游标覆盖的验证。
    for _ in range(len(expected)):
        before = len(seen)
        sup.tick()
        assert 0 < len(seen) - before <= 2
        assert not sup._thread_plan_remaining
    # 统一就绪索引按探测先后轮转（不以成员表次序为游标）；一整圈内每个身份恰好复查一次。
    assert sorted(map(str, seen[:len(expected)])) == sorted(map(str, expected))


@pytest.mark.parametrize("mode", ["due", "hint", "pin", "activity", "disk"])
def test_idle_proof_does_not_shrink_ordinary_work(case, tmp_path, monkeypatch, mode):
    sup, pool, owners, clock, seen = _residents(case, tmp_path, monkeypatch)
    last = pool.peek(owners[-1])
    if mode == "due":
        clock[0] += 1
    elif mode == "hint":
        sup._wake_event = SimpleNamespace(is_set=lambda: True)
    elif mode == "activity":
        sup._registry.record(owners[-1])
    elif mode == "disk":
        (tmp_path / "base").write_text("{}")
        # 先让尚未轮到的磁盘变更追上游标；选中它的那一拍就须恢复原预算。
        for _ in range(len(sup._scheduler_order)):
            if "base" in list(sup._planner_ready.probes)[:2]:
                break
            sup.tick()
            assert "base" not in seen and 0 < len(seen) <= 2
            seen.clear()
    if mode == "pin":
        with pool.pin(last):
            sup.tick()
    else:
        sup.tick()
    if mode in ("due", "hint"):
        assert len(seen) == len(sup._scheduler_order) and id(last) in seen
    elif mode == "disk":
        assert "base" in seen and sup._owner_next_check_at["base"] == 0.0
    else:
        # 统一就绪索引只唤醒有变化的 owner，不为单个活动重扫整圈；变化者在下一拍即被规划。
        assert id(last) in seen


@pytest.mark.parametrize("owner", [
    {"provider": "local", "kind": "main", "id": "main"},
    {"provider": "feishu", "kind": "user", "id": "synthetic"},
])
def test_verified_future_frontier_yields_to_new_publication_and_lease(tmp_path, owner, monkeypatch):
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    other = SchedulerDueIndex(index.path)
    index.publish_due(owner, 500, now=10)
    # 单独推进戳可信窗口，产品读取、旁路写入和租约均为真实合成 SQLite。
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: 10**10))
    opens = []
    connect = index._connect

    def counted():
        opens.append(1)
        return connect()

    monkeypatch.setattr(index, "_connect", counted)
    assert index.claim_due_owners(now=50, conservative_legacy=True) == []
    opens.clear()
    assert index.claim_due_owners(now=51, conservative_legacy=True) == []
    if verified_read_cache.projection_file_stamp(index.path) is not None:
        assert not opens
    other.publish_due(owner, 60, now=52)
    assert [row.owner_id for row in index.claim_due_owners(now=60, conservative_legacy=True)] == [owner["id"]]
    assert not index.claim_due_owners(now=89, conservative_legacy=True)
    assert len(index.claim_due_owners(now=90, conservative_legacy=True)) == 1


def test_frontier_never_blocks_unmigrated_early_wake_or_more_recent_wal(tmp_path, monkeypatch):
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: 10**10))
    assert not index.claim_due_owners(now=10, conservative_legacy=True)
    with closing(index._connect()) as writer:
        writer.execute("INSERT INTO scheduler_due_owners(provider, owner_kind, owner_id, next_due_at, updated_at) "
                       "VALUES ('feishu', 'user', 'older', 130, 1)")
        assert not index.claim_due_owners(now=99, conservative_legacy=True)
        rows = index.claim_due_owners(now=100, conservative_legacy=True)
        assert [row.owner_id for row in rows] == ["older"]
        assert not index.claim_due_owners(now=100, conservative_legacy=True)


@pytest.mark.parametrize("progress", ["new", "repeat", "failed"])
def test_projection_setup_requires_real_progress_and_final_proof(progress):
    class Projection:
        steps = 0
        path = "synthetic"
        _terminal_projection_startup = True

        def _projection_lane_step(self):
            self.steps += 1
            self._terminal_projection_startup = self.steps < 200
            key = "same" if progress == "repeat" else str(self.steps)
            self.acknowledge("terminal", key, 1, "")

        def acknowledge(self, kind, request_id, version, stamp):
            return progress != "failed"

        def settled(self, kind, directory):
            return kind == "terminal" and directory == "synthetic" and self.steps >= 201

    state = Projection()
    original = Projection.acknowledge
    if progress == "new":
        gate._settle_terminal_projections(state, state, "synthetic", 200)
        assert state.steps == 201
    else:
        with pytest.raises(pytest.fail.Exception, match="终态投影未追平"):
            gate._settle_terminal_projections(state, state, "synthetic", 200)
        assert state.steps == (97 if progress == "repeat" else 96)
    assert Projection.acknowledge is original
