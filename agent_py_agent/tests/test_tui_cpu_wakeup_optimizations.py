# LLM: 使用真实渲染入口与有界替身验证缓存和等待合同，不把组件计数外推为整机CPU收益。
# 模块用途: 锁住降低空转唤醒时必须保留的显示、截止时间与通知语义。
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.tooling import mcp_transport
from agent_py_agent.cli.chat_parts import gateway_client, tui_threading, tui_view
from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext
from agent_py_agent.cli.chat_parts.tui_events import TuiEventSequencer
from agent_py_agent.cli.chat_parts.tui_view_model import TuiStateStore


# LLM: 真实store发布历史用户块和活动思考，不直接修改reducer或伪造渲染结果。
# 函数用途: 建立可反复触发动画失效的正文控件。
def _view():
    store = TuiStateStore()
    seq = TuiEventSequencer("cpu-regression", clock=lambda: 1.0)
    for index in range(40):
        store.publish(seq.emit("user_message", "completed", f"user-{index}", {"text": "中文👩‍💻 history " * 20}))
    store.publish(seq.emit("thinking_started", "started", "thinking"))
    provider = tui_view.TuiFrameProvider(store, lambda width: TuiRenderContext(width=width))
    return store, seq, provider, tui_view.TuiTranscriptControl(provider)


# LLM: 强制frame失效模拟动画时钟，监控真实摘要及索引入口；宽度改变必须重新排版。
# 函数用途: 历史未变时不再扫描索引或分割用户长正文。
def test_spinner_reuses_user_index_and_summaries(monkeypatch):
    _store, _seq, provider, _control = _view()
    summary = Mock(wraps=tui_view._single_line_user_summary)
    index = Mock(wraps=tui_view._user_turn_line_index)
    monkeypatch.setattr(tui_view, "_single_line_user_summary", summary)
    monkeypatch.setattr(tui_view, "_user_turn_line_index", index)
    first = provider.user_turn_lines(80)
    for _ in range(5):
        provider.invalidate()
        assert provider.user_turn_lines(80) is first
    assert summary.call_count == 40
    assert index.call_count == 1
    provider.user_turn_lines(40)
    assert summary.call_count == 80


# LLM: 从post-mutation状态重复调用真实create_content，H与H-1、选择与显式锚点必须各自失效。
# 函数用途: 粘性顶栏准备正文后同尺寸第二次布局不重复补行或统计消息。
def test_content_memo_skips_repeated_preparation(monkeypatch):
    _store, _seq, _provider, control = _view()
    pad = Mock(wraps=tui_view._pad_transcript_lines)
    visible = Mock(wraps=control._visible_message_block_ids)
    monkeypatch.setattr(tui_view, "_pad_transcript_lines", pad)
    monkeypatch.setattr(control, "_visible_message_block_ids", visible)
    first = control.create_content(80, 10)
    assert control.create_content(80, 10) is first
    assert pad.call_count == visible.call_count == 1
    shorter = control.create_content(80, 9)
    assert shorter is not first
    assert control.create_content(80, 9) is shorter
    control.select_all()
    selected = control.create_content(80, 9)
    assert selected is not shorter
    control.clear_selection()
    assert control.create_content(80, 9) is not selected
    control.restore_reading_anchor(None)
    assert control.create_content(80, 9) is not shorter


# LLM: 单调假时钟只推进显式sleep，不借墙钟抖动掩盖超时越界。
# 类用途: 捕获等待步长与实际累计观察时间。
class _Clock:
    # LLM: 每例独立保存时间，不影响真实服务或全局系统时钟。
    # 函数用途: 初始化可核对的等待轨迹。
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    # LLM: 只推进调用者要求的时长；负值直接失败以暴露边界错误。
    # 函数用途: 替代轮询sleep并记录步长。
    def sleep(self, delay):
        assert delay > 0
        self.sleeps.append(delay)
        self.now += delay


# LLM: 只替换C返回事实和管道线程状态，不启动进程，真实等待函数负责期限与轮询。
# 函数用途: 准备已经开始通信的空管道进程替身。
# LLM: writer未完成时检查真实MCP超时分类；完成事件必须按剩余3ms而非固定10ms等待。
# 函数用途: 防止发送等待超过极短deadline。
def test_mcp_short_deadline_wait_is_clamped(monkeypatch):
    clock = _Clock()
    writer = mcp_transport.MCPFrameWriter.__new__(mcp_transport.MCPFrameWriter)
    writer.error = None
    writer.complete = SimpleNamespace(wait=lambda timeout: clock.sleep(timeout) or False)
    monkeypatch.setattr(mcp_transport.time, "monotonic", lambda: clock.now)
    with pytest.raises(mcp_transport.MCPError) as caught:
        writer.wait(.003, __import__("threading").Event(), allow_cancelled=True)
    assert caught.value.code == "MCP_TIMEOUT"
    assert clock.sleeps == [.003]


# LLM: 每拍续租但第四拍才有字节；终态第五拍出现，最后仍排空一次同一游标的chunk。
# 函数用途: 租约不重置字节退避、新字节立刻恢复0.1秒，保留终态尾读。
def test_heartbeat_does_not_count_as_chunk_activity(monkeypatch):
    clock = _Clock()
    offsets = iter([0, 0, 0, 10, 10, 20, 20])
    terminal = Mock(side_effect=[{}, {}, {}, {}, {"ok": True}])
    monkeypatch.setattr(gateway_client.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(gateway_client.time, "time", lambda: 0.0)
    monkeypatch.setattr(gateway_client.time, "sleep", clock.sleep)
    monkeypatch.setattr(gateway_client, "_extend_active_request_deadline", lambda *args, deadline: deadline + 1)
    monkeypatch.setattr(gateway_client, "_poll_chunk_file", lambda request: (0, 0, next(offsets)))
    monkeypatch.setattr(gateway_client, "read_gateway_terminal_response_file_when_ready", terminal)
    offset_ref = [0]
    request = gateway_client.GatewayChunkPollRequest(Path("chunks"), Path("terminal"), 10.0, lambda text: None, [0], chunk_offset_ref=offset_ref)
    assert gateway_client.poll_gateway_chunks(request) == {"ok": True}
    assert clock.sleeps == pytest.approx([.15, .225, .25, .1])
    assert offset_ref == [20]


# LLM: 直接运行刷新循环，实际store事件和runtime身份在假时钟等待间切换；不靠常量源码断言。
# 函数用途: 安静期逐级退避，事件和换页恢复快拍，小于250ms的测试覆盖值仍有效。
@pytest.mark.parametrize("base", [.25, .01])
def test_refresh_quiet_backoff_and_event_reset(monkeypatch, base):
    clock = _Clock()
    store = TuiStateStore()
    runtime = SimpleNamespace(store=store, needs_periodic_refresh=lambda: True)
    seq = TuiEventSequencer("refresh-cpu", clock=lambda: clock.now)
    switched = SimpleNamespace(store=TuiStateStore(), needs_periodic_refresh=lambda: True)
    active, waits, reset_delays = [runtime], [], []
    app = SimpleNamespace(invalidate=lambda: None)
    # LLM: 等待中触发一次真实事件并切换runtime，检查下一拍而不是仅检查总次数。
    # 函数用途: 驱动安静、收到事件和切换页面三个阶段。
    def wait(delay):
        waits.append(delay)
        clock.sleep(delay)
        if len(waits) == 1:
            clock.now = 11.0
        elif len(waits) == 3:
            store.publish(seq.emit("user_message", "completed", "new-user", {"text": "new"}))
        elif len(waits) == 4:
            reset_delays.append(delay)
            active[0] = switched
        elif len(waits) == 5:
            reset_delays.append(delay)
        return len(waits) == 6
    monkeypatch.setattr(tui_threading.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(tui_threading, "TUI_REFRESH_INTERVAL_SECONDS", base)
    tui_threading._refresh_loop(SimpleNamespace(wait=wait), [app], runtime, SimpleNamespace(active_runtime=lambda: active[0]))
    assert waits[0] == base
    assert waits[2] == (1.0 if base == .25 else base)
    assert reset_delays == [base, base]


# LLM: 使用真实store订阅入口触发用户提交/停止/reset，动画及通知自身发表不得形成网络轮询风暴。
# 函数用途: 确认交互会唤醒通知等待，前台流式字节不冒充交互。
def test_notice_wake_on_submit_stop_reset_and_navigation():
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    runtime = TuiRuntime("notice-wake")
    old_callback = Mock()
    navigation = SimpleNamespace(_lock=__import__("threading").RLock(), _view_change=old_callback)
    wake = tui_threading._NoticeRefreshWake(runtime, navigation)
    seq = TuiEventSequencer("notice-wake", clock=lambda: 1.0)
    runtime.store.publish(seq.emit("user_message", "completed", "new", {"text": "submit"}))
    assert wake.event.is_set()
    wake.event.clear()
    runtime.store.publish(seq.emit("thinking_started", "started", "think"))
    assert not wake.event.is_set()
    runtime.store.publish(seq.emit("turn_interrupt_requested", "started", "interrupt"))
    assert wake.event.is_set()
    wake.event.clear()
    runtime.publish_conversation_reset("fresh-thread")
    assert wake.event.is_set()
    wake.event.clear()
    child = TuiRuntime("child-wake")
    navigation._view_change(child)
    old_callback.assert_called_once_with(child)
    assert wake.event.is_set()
    wake.close()
    assert navigation._view_change is old_callback


# LLM: 运行真实Event等待，stop与业务唤醒彼此独立；短join只检查线程是否立即响应，不测CPU百分比。
# 函数用途: 回归通知退出及慢刷新中途收到事件，不允许等满五秒或一秒。
@pytest.mark.parametrize("stop_only", [False, True])
def test_long_wait_interruptible_by_stop_or_event(stop_only):
    stop = threading.Event()
    waiter = tui_threading._WakeableStop(stop)
    entered, finished = threading.Event(), threading.Event()
    # LLM: 单一测试线程只执行一次长等待，不读业务状态。
    # 函数用途: 让主测试线程在等待开始后制造精确唤醒。
    def run():
        entered.set()
        waiter.wait(5.0)
        finished.set()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert entered.wait(1)
    (stop if stop_only else waiter.event).set()
    try:
        assert finished.wait(.3)
    finally:
        stop.set()
        thread.join(1)


def test_idle_worker_parks_until_queue_shutdown():
    import queue

    from agent_py_agent.cli.chat_parts import tui_worker
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    jobs = SimpleNamespace(get=Mock(side_effect=queue.ShutDown))
    cfg = SimpleNamespace(tui_runtime=TuiRuntime("idle"), jobs=jobs, stop_event=SimpleNamespace(is_set=lambda: False))
    tui_worker._tui_worker_body(cfg)
    jobs.get.assert_called_once_with()


def test_idle_setting_saver_waits_for_submit_or_close(monkeypatch):
    from agent_py_agent.cli.chat_parts.tui_setting_enqueue import SettingEnqueuer

    saver = SettingEnqueuer(SimpleNamespace(stop_event=SimpleNamespace(is_set=lambda: False)))
    waits = []

    def wait(timeout=None):
        waits.append(timeout)
        saver.closed = True

    monkeypatch.setattr(saver.condition, "wait", wait)
    saver._run()
    assert waits == [None]


def test_static_frame_parks_until_store_invalidates_then_keeps_terminal_frame(monkeypatch):
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    runtime = TuiRuntime("idle")
    waits, frames = [], []
    app = SimpleNamespace(invalidate=lambda: frames.append(len(waits)))

    def wait(signals, delay):
        waits.append(delay)
        if len(waits) == 2:
            runtime.publish_background_response("done", thread_id="t", message_id="m")
            assert signals.event.is_set()
            signals.event.clear()
            signals.was_woken = True
        else:
            signals.was_woken = False
        return len(waits) >= 5

    monkeypatch.setattr(tui_threading._WakeableStop, "wait", wait)
    tui_threading._refresh_loop(None, [app], runtime)
    # 终帧后再按原节奏检查一次，无后续动画就重新停钟。
    assert waits == [.25, None, .25, .25, None]
    assert frames == [3]
    assert not runtime.needs_periodic_refresh()


def test_approval_checks_navigation_reset_and_exit_within_one_second(monkeypatch):
    from agent_py_agent.cli.chat_parts import tui_background_approvals as observation
    from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    root = TuiRuntime("approval")
    navigation = TuiAgentNavigationState(root)
    rows = [dict(kind="background_main", navigation_id=name, agent_id=name, thread_id="t-" + name)
            for name in ("a", "b")]
    navigation.business_agents = SimpleNamespace(
        navigation_rows=lambda _space: rows, load_root=lambda: None, lines=lambda *_a, **_k: [],
        count=2, running_count=0, read_denied=False,
    )
    monkeypatch.setattr(navigation, "_load_business_conversation", lambda *_: None)
    calls, delays = [], []
    now = 0.0

    def post(_agent, _path, body):
        calls.append((now, body["operation"], body["view"]["agent_id"], body["view"]["view_id"]))
        return 200, {"ok": True, "root_task_id": "", "agent_permission_requests": [], "coverage": "complete"}

    def wait(delay):
        nonlocal now
        assert delay == 1.0
        now += delay
        delays.append(delay)
        if now == 2:
            assert navigation.move_selection(1) and navigation.enter_selected()
            assert navigation.move_selection(1) and navigation.enter_selected()
        elif now == 3:
            assert navigation.back() and navigation.move_selection(1) and navigation.enter_selected()
        elif now == 4:
            root.publish_conversation_reset("reset")
        elif now == 5:
            assert navigation.back() and navigation.enter_selected()
        elif now == 6:
            # 同一秒内离开又重入同名页也必须换兴趣，旧按钮不能复用。
            assert navigation.back() and navigation.enter_selected()
        elif now == 7:
            root.publish_conversation_reset("reset-again")
            assert navigation.back() and navigation.enter_selected()

    stop = SimpleNamespace(is_set=lambda: len(delays) >= 13, wait=wait)
    monkeypatch.setattr(observation, "threading", SimpleNamespace(
        Thread=lambda *, target, **_kwargs: SimpleNamespace(start=target)))
    monkeypatch.setattr(observation, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(observation, "_post_approval", post)
    observation.start_background_approval_observation(object(), navigation, stop)
    assert [item[:3] for item in calls] == [
        (2, "observe", "a"), (3, "close", "a"), (3, "observe", "b"), (4, "close", "b"),
        (5, "observe", "b"), (6, "close", "b"), (6, "observe", "b"), (7, "close", "b"),
        (7, "observe", "b"), (12, "observe", "b"), (13, "close", "b"),
    ]
    assert len({item[3] for item in calls}) == 5
    assert calls[-1][3] == calls[-2][3] == calls[-3][3]
