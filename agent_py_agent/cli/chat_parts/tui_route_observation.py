"""在原 TUI 会话投影 Route 设置。"""
from __future__ import annotations

import threading

from .tui_threading import _idle_poll_cap


# LLM: route只读共享设置，刷新频率有界且不创建线程；退出仅停止观察而非后台任务。
# 函数用途: 同步TUI底栏的会话模式，不在每帧渲染时做磁盘I/O。
def start_route_observation(agent: object, navigation: object, stop_event: threading.Event) -> threading.Thread:
    from .control_runtime import chat_route_setting

    # LLM: 通过原通道解析现有绑定，/new后不沿旧canonical thread读取。
    # 函数用途: 每五秒更新一次只读route显示快照。
    def observe():
        delay, last, cap = 5, None, _idle_poll_cap(agent)
        while not stop_event.is_set():
            setting = chat_route_setting(agent, navigation.root_runtime.session_id)
            navigation.update_route_setting(setting)
            # 路由显示连续不变时按2倍退避到空闲上限；一变回5秒。
            delay = max(5, min(cap, delay * 2)) if setting == last else 5
            last = setting
            stop_event.wait(delay)

    thread = threading.Thread(target=observe, name='tui-route-observation', daemon=True)
    thread.start()
    return thread
