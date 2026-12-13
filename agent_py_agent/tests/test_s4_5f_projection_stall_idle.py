"""S4-5f：终态投影段对“满页但毫无进展”的空转也要空载退避。

长负载后空载诊断（60 会话 × 30 分钟）：19 条能力收口未确认的终态一直留在恢复投影的待核页里，
终态投影车道每 0.75 秒重投影 16 条、标记照旧不匹配、确认不了；满页让原空载判定永远不成立，
车道占 40% 个核，约占空载 syscall 的六成。每拍还顺带审计 128 条已知行并逐条重读完成标记。

锁定：
- 派发者用库文件身份和终态写代次令牌判断满页是否有进展；
- 连续两拍目录未变、满页、签名相同才空载退避（封顶 30 秒），一个周期内的投影步数与状态规模无关；
- 真有积压（每拍都确认）或签名读不到时节奏不变；空转中出现新登记，下一步立即回到 0.75 秒节奏。
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import LoopErrorBackoff


# LLM: 绕过构造器只为隔离执行池；只保留终态投影段用到的字段，恢复投影库是真实 SQLite。
# 函数用途: 组一个只跑终态投影车道步的真实派发者。
def _dispatcher(root):
    terminal = root / "requests" / "terminal"
    terminal.mkdir(parents=True)
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._future_gate, dispatcher._request_futures = threading.Lock(), {}
    dispatcher._admission_gate = dispatcher._drain_runtime = dispatcher._drain_group = None
    dispatcher.paths = SimpleNamespace(terminal=terminal, root=root)
    dispatcher._terminal_projection_startup = False
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
    dispatcher._projection_backoff = LoopErrorBackoff()
    return dispatcher, terminal


# LLM: 替身每次“重投影”待核页上的前 16 行；acknowledge=True 时像真实积压一样逐拍确认，False 时什么也确认不了。
# 函数用途: 安装终态投影替身并返回调用记录。
def _install_repair(monkeypatch, index, *, acknowledge):
    calls = []

    def repair(paths, **kwargs):
        page = index.page("terminal", limit=16)
        calls.append(len(page))
        if acknowledge:
            for key, version in page:
                index.acknowledge("terminal", key, version, "stamp")
        return len(page), []

    monkeypatch.setattr(gateway_loops, "repair_gateway_terminal_projections", repair)
    return calls


# LLM: 按车道语义累加每步返回的等待秒数（不真睡），数出给定时长内跑了几步。
# 函数用途: 模拟车道在 seconds 秒内执行的终态投影步数。
def _steps_within(dispatcher, seconds):
    elapsed, steps = 0.0, 0
    while elapsed < seconds:
        elapsed += float(dispatcher._projection_lane_step())
        steps += 1
    return steps


# LLM: 19 条永远确认不了的待核行：原实现每 0.75 秒一步（120 秒约 160 步）；空载退避后整段步数有界，与状态规模无关。
#   之后出现新登记，下一步立即回到平常节拍。
# 函数用途: 锁定满页无进展时的空载退避与新登记唤回平常节拍。
def test_full_page_without_progress_backs_off_and_new_registration_restores_cadence(tmp_path, monkeypatch):
    dispatcher, _terminal = _dispatcher(tmp_path)
    index = RecoveryPendingIndex(tmp_path)
    for number in range(19):
        index.begin("terminal", f"gwreq-msg-{number:032x}")
    calls = _install_repair(monkeypatch, index, acknowledge=False)
    steps = _steps_within(dispatcher, 120.0)
    assert steps <= 12, f"满页无进展仍按 0.75 秒空转：{steps} 步"
    assert all(count == 16 for count in calls), "每步仍是同一满页"
    waits = [float(dispatcher._projection_lane_step()) for _ in range(2)]
    assert min(waits) >= 30 * 0.8 - 1e-9, f"空载封顶应接近 30 秒：{waits}"
    index.begin("terminal", "gwreq-msg-" + "f" * 32)
    assert float(dispatcher._projection_lane_step()) == 0.75, "新登记后下一步回到平常节拍"


# LLM: 真积压每拍都确认 16 条，签名每拍都变，节奏必须保持 0.75 秒直到追平。
# 函数用途: 锁定有进展的满页不进入空载退避。
def test_full_page_with_progress_keeps_fast_cadence(tmp_path, monkeypatch):
    dispatcher, _terminal = _dispatcher(tmp_path)
    index = RecoveryPendingIndex(tmp_path)
    for number in range(160):
        index.begin("terminal", f"gwreq-msg-{number:032x}")
    _install_repair(monkeypatch, index, acknowledge=True)
    waits = [float(dispatcher._projection_lane_step()) for _ in range(9)]
    assert waits == [0.75] * 9, waits


# LLM: 恢复投影库读不到（缺库）时证明不了无进展，满页保持原 0.75 秒节奏，不能从“读不到”推断空载。
# 函数用途: 锁定签名不可读时的保守行为。
def test_unreadable_signature_keeps_full_page_cadence(tmp_path, monkeypatch):
    dispatcher, _terminal = _dispatcher(tmp_path)
    monkeypatch.setattr(gateway_loops, "repair_gateway_terminal_projections", lambda paths, **kwargs: (16, []))
    waits = [float(dispatcher._projection_lane_step()) for _ in range(8)]
    assert waits == [0.75] * 8, waits
