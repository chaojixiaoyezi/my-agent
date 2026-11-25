"""S4-5h：分页规划路径上，日程覆盖完整、待处理唤醒都不可运行时保持封顶指数退避；覆盖未知或有冷却车道时仍按快节拍重试。"""
from __future__ import annotations

from types import SimpleNamespace

from agent_py_agent.cli import gateway_loops as loops

# 本拍规划的墙钟时刻（秒），只作到期比较的基准。
PLANNED_AT_SECONDS = 1_000_000.0
# 调用方算好的指数退避量（秒）。
RAMP_DELAY_SECONDS = 8.0


# LLM: 只给出 _owner_plan_idle_delay 读取的协议字段（store.storage.root、runtime.agent.home_paths），日程结果由替身给定。
# 函数用途: 构造规划监督器与最小调度器替身，并把 owner_wake_schedule 换成记录调用的固定结果。
def _planner(tmp_path, monkeypatch, schedule):
    calls = []

    def fake_schedule(owner_home, owner_id, store_root):
        calls.append((owner_home, owner_id, store_root))
        return schedule

    monkeypatch.setattr(loops, "owner_wake_schedule", fake_schedule)
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    home = SimpleNamespace(owner_home_dir=tmp_path / "home", owner_id="owner-a")
    scheduler = SimpleNamespace(
        store=SimpleNamespace(storage=SimpleNamespace(root=tmp_path / "home" / "store")),
        runtime=SimpleNamespace(agent=SimpleNamespace(home_paths=home)),
    )
    return supervisor, scheduler, calls


# 函数用途: 以分页口径、固定规划时刻与退避量调用空闲延迟计算。
def _paged_delay(supervisor, scheduler, cooling=frozenset()):
    return supervisor._owner_plan_idle_delay(scheduler, RAMP_DELAY_SECONDS, PLANNED_AT_SECONDS, cooling, paged=True)


# LLM: 日程完整且有待处理唤醒（调用方已确认就绪分页扫完且无可运行线程）时，分页路径返回原退避量而不是 0。
# 函数用途: 验证延后中的唤醒不再让分页规划每拍重来。
def test_paged_complete_schedule_with_signals_keeps_the_ramp(tmp_path, monkeypatch):
    supervisor, scheduler, calls = _planner(tmp_path, monkeypatch, (True, True, None))
    assert _paged_delay(supervisor, scheduler) == RAMP_DELAY_SECONDS
    assert len(calls) == 1


# LLM: 进度策略的最早到期时刻仍截短退避，与无待处理唤醒时的口径一致。
# 函数用途: 验证有唤醒时退避同样不越过最早到期的进度策略。
def test_paged_complete_schedule_with_signals_is_bounded_by_policy_due(tmp_path, monkeypatch):
    supervisor, scheduler, _calls = _planner(tmp_path, monkeypatch, (True, True, PLANNED_AT_SECONDS + 3.0))
    assert _paged_delay(supervisor, scheduler) == 3.0
    supervisor, scheduler, _calls = _planner(tmp_path, monkeypatch, (True, True, PLANNED_AT_SECONDS - 5.0))
    assert _paged_delay(supervisor, scheduler) == 0.0


# LLM: 日程覆盖未知（修复未完成、读失败）时不知道有没有可运行唤醒，分页路径保持原快节拍。
# 函数用途: 验证覆盖未知时仍立即重试。
def test_paged_unknown_schedule_retries_fast(tmp_path, monkeypatch):
    for schedule in ((False, False, None), (False, True, None), (False, True, PLANNED_AT_SECONDS + 60.0)):
        supervisor, scheduler, _calls = _planner(tmp_path, monkeypatch, schedule)
        assert _paged_delay(supervisor, scheduler) == 0.0


# LLM: 有冷却车道时不查日程（原合同），分页路径保持原快节拍。
# 函数用途: 验证冷却车道时不读日程且立即重试。
def test_paged_cooling_lane_retries_fast_without_reading_schedule(tmp_path, monkeypatch):
    supervisor, scheduler, calls = _planner(tmp_path, monkeypatch, (True, True, None))
    assert _paged_delay(supervisor, scheduler, frozenset({"thread-cooling"})) == 0.0
    assert calls == []
