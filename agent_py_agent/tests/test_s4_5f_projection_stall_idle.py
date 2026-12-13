"""S4-5f：终态投影段对“满页但毫无进展”的空转也要空载退避。

长负载后空载诊断（60 会话 × 30 分钟）：19 条能力收口未确认的终态一直留在恢复投影的待核页里，
终态投影车道每 0.75 秒重投影 16 条、标记照旧不匹配、确认不了；满页让原空载判定永远不成立，
车道占 40% 个核，约占空载 syscall 的六成。每拍还顺带审计 128 条已知行并逐条重读完成标记。

锁定：
- 进展签名（T5A-05 起为本类进展计数加库文件身份）只随写前登记、确认、唤醒、隔离变化，审计轮转不算进展；
- 连续两拍目录未变、满页、签名相同才空载退避（封顶 30 秒），一个周期内的投影步数与状态规模无关；
- 真有积压（每拍都确认）或签名读不到时节奏不变；空转中出现新登记，下一步立即回到 0.75 秒节奏。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import recovery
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


# LLM: 签名只认持久进展：登记、确认、唤醒、隔离都要改变签名；重复读与无变化的审计轮转不改变。
# 函数用途: 锁定进展签名的变化口径。
def test_progress_signature_changes_only_with_durable_progress(tmp_path):
    index = RecoveryPendingIndex(tmp_path)
    terminal = tmp_path / "requests" / "terminal"
    terminal.mkdir(parents=True)
    for number in range(3):
        name = f"gwreq-msg-{number:032x}"
        (terminal / f"{name}.json").write_text("{}", encoding="utf-8")
        index.begin("terminal", name)
    first = index.progress_signature("terminal")
    assert index.progress_signature("terminal") == first, "重复读不改变签名"
    page = index.page("terminal", limit=16)
    key, version = page[0]
    assert index.acknowledge("terminal", key, version, "s1")
    acknowledged = index.progress_signature("terminal")
    assert acknowledged != first, "确认让行离开待核"
    index.wake("terminal", key, version)
    woken = index.progress_signature("terminal")
    assert woken != acknowledged, "唤醒让行回到待核"
    other, other_version = page[1]
    assert index.quarantine("terminal", other, other_version, "s2")
    quarantined = index.progress_signature("terminal")
    assert quarantined != woken, "隔离改变 pending 值"
    index.begin("terminal", page[2][0])
    assert index.progress_signature("terminal") != quarantined, "写前登记是新版本"


# LLM: 文件未变时审计轮转只推进审计位置，不改序号、版本与 pending，签名不变。
# 函数用途: 锁定审计轮转不算进展。
def test_audit_rotation_alone_is_not_progress(tmp_path):
    index = RecoveryPendingIndex(tmp_path)
    terminal = tmp_path / "requests" / "terminal"
    terminal.mkdir(parents=True)
    for number in range(5):
        name = f"gwreq-msg-{number:032x}"
        (terminal / f"{name}.json").write_text("{}", encoding="utf-8")
        index.begin("terminal", name)
    index.refresh("terminal", terminal)
    settled = index.progress_signature("terminal")
    for _ in range(3):
        index.refresh("terminal", terminal)
    assert index.progress_signature("terminal") == settled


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


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/fixture"])
def test_rotating_pending_full_page_without_progress_backs_off(tmp_path, monkeypatch, owner):
    root = tmp_path / "owners" / owner / "workspace/runtime/services/gateway"
    dispatcher, terminal = _dispatcher(root)
    index = RecoveryPendingIndex(root)
    for number in range(19):
        (terminal / f"pending-{number:02d}.json").write_text("{}", encoding="utf-8")
    for _ in range(2):
        index.refresh("terminal", terminal)
    before = index.progress_signature("terminal")
    assert len(index.page("terminal")) == 19
    # 只按拍推进时钟，不把宿主调度耗时混进游标落盘的独立时限；另测片内耗尽和争用。
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    # 模拟每键仍未到重试时间，领取、轮转、审计、游标落盘及 scan_pending 均走真实路径。
    monkeypatch.setattr(recovery, "_terminal_retry_due", lambda *_: False)
    pages = []

    def repair(*args, **kwargs):
        result = recovery.repair_gateway_terminal_projections(*args, **kwargs)
        pages.append(kwargs["page_report"])
        return result

    monkeypatch.setattr(gateway_loops, "repair_gateway_terminal_projections", repair)
    waits = []
    for _ in range(12):
        waits.append(dispatcher._projection_lane_step())
        clock[0] += waits[-1]
    assert len(pages) == len(waits)
    assert all(page["selected"] == 16 and page["scan_pending"] for page in pages)
    assert not any(page.get("budget_exhausted") or page["cursor_contended"] or page["discovery_pending"]
                   for page in pages), pages
    assert not any(page["discovery_advanced"] for page in pages[-9:]), pages
    assert index.progress_signature("terminal") == before
    assert min(waits[-2:]) >= 24, waits
    for key, _ in index.page("terminal", limit=3):
        index.begin("terminal", key)  # 同名再登记不会改变目录戳。
        assert dispatcher._projection_lane_step() == 0.75
    assert all(page["selected"] == 16 for page in pages[-3:])


def test_completed_full_page_returning_at_deadline_still_checks_progress(tmp_path, monkeypatch):
    dispatcher, _ = _dispatcher(tmp_path)
    index = RecoveryPendingIndex(tmp_path)
    for number in range(19):
        index.begin("terminal", f"pending-{number:02d}")
    clock = [1000.0]
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    report = {}

    def repair(*args, page_report, deadline, **kwargs):
        page_report.update(report)
        clock[0] = deadline  # 完整一页已经返回；外层复查时才越过时限。
        return 16, []

    monkeypatch.setattr(gateway_loops, "repair_gateway_terminal_projections", repair)
    assert _steps_within(dispatcher, 120.0) <= 12
    index.begin("terminal", "new")
    assert dispatcher._projection_lane_step() == 0.75
    for flag in ("discovery_advanced", "cursor_contended", "discovery_pending", "budget_exhausted"):
        report.clear()
        report.update(selected=16, scan_pending=True)
        assert max(dispatcher._projection_lane_step() for _ in range(5)) > 0.75
        report[flag] = True
        assert [dispatcher._projection_lane_step() for _ in range(4)] == [0.75] * 4
