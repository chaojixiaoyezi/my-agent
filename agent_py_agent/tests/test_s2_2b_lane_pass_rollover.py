"""S2-2b：一条始终完成不了的存储通道不能让其余通道（尤其本库自证删除通道）永远排不上。

续片只恢复本轮还没完成的通道；S2 门的长跑模拟里，线程索引重建在持续写入下每小时从头扫、永远完不成，
这一轮就永不结束，runtime_history 与 local_events 从第 21 天起再没跑过，runtime.db 与 local.db 线性增长。

锁定：
- 本轮未超过最长时长时，续片照旧只跑仍待续的通道。
- 本轮开始满 _STORAGE_LANE_PASS_MAX_SECONDS 时开新一轮：全部通道重新排入（本库自证通道仍以删除入口运行），
  完成不了的通道从原游标继续，开始时刻重新锚定。全局闸门放行与否两条路径都成立。
- 旧状态缺开始时刻、开始时刻在当前之后（时钟回拨）或不是数字时不打断本轮，从当前时刻重新计时，满一个周期再开新一轮。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

_NOW = 2_000_000_000.0
_MAX = maintenance._STORAGE_LANE_PASS_MAX_SECONDS
_STUCK = "thread_index"
_OWN = storage_lanes.LANE_BINDINGS.keys() - maintenance._PIN_READING_LANES - {_STUCK}
_GATES = pytest.mark.parametrize("scan_partial", [True, False], ids=["global_gate_refused", "global_gate_safe"])


class _Lanes:
    """真实调度器与回执校验；只把领域入口换成记录器。线程索引每片前进一步但永远不完成，其余通道一片完成。"""

    def __init__(self, monkeypatch):
        self.calls = []
        monkeypatch.setattr(storage_lanes, "resolve_storage_lane", self.resolve)

    def resolve(self, kind, *, projection_only=False):
        def lane(request):
            self.calls[-1][kind] = (projection_only, dict(request.cursor))
            if kind == _STUCK:
                return {"cursor": {"n": int(request.cursor.get("n", 0)) + 1}, "complete": False, "items": 1,
                        "bytes": 0}
            return {"cursor": {}, "complete": True, "items": 0, "bytes": 0}
        return lane

    def slice(self, home, state, now, *, scan_partial):
        self.calls.append({})
        retention = SimpleNamespace(applied=True, legal_hold=False, scan_partial=scan_partial, load_errors=[])
        result = maintenance.run_owner_storage_maintenance_slice(
            home, {"storage_maintenance": state} if state is not None else {}, retention,
            now=now, state_locked=True, quota_max_entries=1, quota_max_ms=5000, include_global_indexes=True)
        return result, self.calls[-1]


@_GATES
def test_a_never_completing_lane_starves_the_others_for_at_most_one_cycle(tmp_path, monkeypatch, scan_partial):
    home = ensure_my_agent_home(tmp_path / "home")
    lanes = _Lanes(monkeypatch)
    state, ran = lanes.slice(home, None, _NOW, scan_partial=scan_partial)
    assert set(ran) >= _OWN and _STUCK in ran
    assert state["pass_started_at"] == _NOW
    assert state["continuation_pending"] is True and _STUCK in state["pending_kinds"]

    # 本轮未满最长时长：续片只跑仍待续的通道，已完成的本库自证通道不再排入。
    for now in (_NOW + 60, _NOW + 3600, _NOW + _MAX - 1):
        state, ran = lanes.slice(home, state, now, scan_partial=scan_partial)
        assert not (_OWN & set(ran)), now
        assert _STUCK in ran and state["pass_started_at"] == _NOW
    stuck_cursor = state["cursors"][_STUCK]
    assert stuck_cursor["n"] >= 4

    # 满一个周期：开新一轮，本库自证通道以删除入口重新运行；完成不了的通道从原游标继续，不从头来。
    rollover = _NOW + _MAX
    seen, stuck_resumed_from = {}, None
    for offset in range(5):
        state, ran = lanes.slice(home, state, rollover + offset, scan_partial=scan_partial)
        assert state["pass_started_at"] == rollover
        for kind in _OWN & set(ran):
            seen.setdefault(kind, ran[kind][0])
        if stuck_resumed_from is None and _STUCK in ran:
            stuck_resumed_from = ran[_STUCK][1]
        if set(seen) == _OWN and stuck_resumed_from is not None:
            break
    assert seen == dict.fromkeys(_OWN, False)
    assert stuck_resumed_from == stuck_cursor
    assert state["continuation_pending"] is True and _STUCK in state["pending_kinds"]

    # 新一轮里同样只续待续通道，直到下一个周期。
    state, ran = lanes.slice(home, state, rollover + 3600, scan_partial=scan_partial)
    assert not (_OWN & set(ran)) and state["pass_started_at"] == rollover


@_GATES
@pytest.mark.parametrize("anchor", ["missing", "future", "not_a_number"])
def test_an_unusable_pass_anchor_restarts_the_clock_without_interrupting_the_pass(tmp_path, monkeypatch,
                                                                                   scan_partial, anchor):
    home = ensure_my_agent_home(tmp_path / "home")
    lanes = _Lanes(monkeypatch)
    state, _ran = lanes.slice(home, None, _NOW, scan_partial=scan_partial)
    if anchor == "missing":
        state.pop("pass_started_at")
    else:
        state["pass_started_at"] = _NOW + 7200 if anchor == "future" else "soon"
    anchored = _NOW + 120
    state, ran = lanes.slice(home, state, anchored, scan_partial=scan_partial)
    assert not (_OWN & set(ran)) and _STUCK in ran
    assert state["pass_started_at"] == anchored
    state, ran = lanes.slice(home, state, anchored + _MAX - 1, scan_partial=scan_partial)
    assert not (_OWN & set(ran)) and state["pass_started_at"] == anchored
    state, ran = lanes.slice(home, state, anchored + _MAX, scan_partial=scan_partial)
    assert set(ran) >= _OWN and state["pass_started_at"] == anchored + _MAX
