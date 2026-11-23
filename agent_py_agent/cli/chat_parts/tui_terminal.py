# LLM: 本模块只把 typed TUI snapshot 投影为终端 tab title；它不读取 secret、环境提示词或格式化 transcript 文案。
# 模块用途: 设置 终端交互 风格的静态/运行中动画终端标题，并在退出时恢复终端标题。

from __future__ import annotations

import re
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tui_view_model import TuiViewSnapshot

TERMINAL_RESET = (
    "\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l"
    "\x1b[?2004l\x1b[?25h\x1b[?1049l"
)


class TuiExitSignal:
    """首个信号锁存到 UI 线程。终端复原由原 finally 负责。"""

    def __init__(self) -> None:
        self.signum = 0
        self._schedule = None

    def notify(self, signum: int, _frame: object) -> None:
        if self.signum:
            return
        self.signum = signum
        if self._schedule is not None:
            self._schedule()

    def attach(self, app: object) -> None:
        def exit_app() -> None:
            if app.is_running and app.future is not None and not app.future.done():
                app.exit(result=128 + self.signum)

        def schedule() -> None:
            # asyncio 的自唤醒入口可从可重入的信号处理器调用。
            if not loop.is_closed():
                loop.call_soon_threadsafe(exit_app)

        loop = app.loop
        self._schedule = schedule
        if self.signum:
            schedule()

    def detach(self) -> None:
        self._schedule = None


@contextmanager
def capture_tui_exit_signals() -> Iterator[TuiExitSignal]:
    notification = TuiExitSignal()
    previous = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
                if sig is not None:
                    previous[sig] = signal.signal(sig, notification.notify)
        yield notification
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


TITLE_ANIMATION_FRAMES = ("⠂", "⠐")
TITLE_STATIC_PREFIX = "✳"
# 终端标题动画每帧间隔 0.96 秒，避免标题闪烁过快
TITLE_ANIMATION_INTERVAL_SECONDS = 0.96
# 终端标题最多 80 字符，超出截断
TITLE_MAX_CHARS = 80
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


# LLM: TuiTerminalTitleController 缓存最后写入值，避免每帧重复 OSC；title 来源只允许公开 user block/agent name 与 typed running 状态。
# 类用途: 根据当前会话内容更新终端标签标题。
class TuiTerminalTitleController:
    # LLM: clock 可注入以固定动画测试；agent_name 只作为无用户消息时的公开回退标题。
    # 函数用途: 创建终端标题控制器。
    def __init__(
        self,
        agent_name: str,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.agent_name = _sanitize_title(agent_name) or "my-agent"
        self._clock = clock
        self._last_title = ""
        self._lock = threading.Lock()

    # LLM: update 只调用 output 的公开 set_title；相同标题不重复发送，运行动画由 monotonic frame 决定。
    # 函数用途: 将当前 typed snapshot 写入终端标题并返回实际标题。
    def update(self, output: object, snapshot: TuiViewSnapshot) -> str:
        title = self._title_for_snapshot(snapshot)
        with self._lock:
            if title == self._last_title:
                return title
            self._last_title = title
        setter = getattr(output, "set_title", None)
        if callable(setter):
            setter(title)
        return title

    # LLM: clear 使用 output 公共 clear_title 并清本地缓存；退出后下次 app 不能误认为旧 title 仍已设置。
    # 函数用途: 在 TUI 退出时恢复终端标题。
    def clear(self, output: object) -> None:
        with self._lock:
            self._last_title = ""
        clearer = getattr(output, "clear_title", None)
        if callable(clearer):
            clearer()

    # LLM: 标题正文取首条真实 user block 的首行；动画判断只看 status.phase 和 permission overlay。
    # 函数用途: 计算当前终端标题字符串。
    def _title_for_snapshot(self, snapshot: TuiViewSnapshot) -> str:
        body = self.agent_name
        for block in snapshot.stable_blocks:
            if block.role != "user" or not block.text.strip():
                continue
            body = _sanitize_title(block.text.splitlines()[0]) or self.agent_name
            break
        body = body[: max(1, TITLE_MAX_CHARS - 2)].rstrip()
        running = snapshot.status.phase in {"running", "interrupting"}
        if running and snapshot.permission is None:
            frame = int(self._clock() / TITLE_ANIMATION_INTERVAL_SECONDS) % len(
                TITLE_ANIMATION_FRAMES
            )
            prefix = TITLE_ANIMATION_FRAMES[frame]
        else:
            prefix = TITLE_STATIC_PREFIX
        return f"{prefix} {body}"[:TITLE_MAX_CHARS]


# LLM: title 清理移除 OSC 可注入控制字符并折叠空白；用户正文只能作为纯单行终端标签。
# 函数用途: 规范终端标题的公开文本。
def _sanitize_title(value: object) -> str:
    cleaned = _CONTROL_CHARACTERS.sub(" ", str(value or ""))
    return " ".join(cleaned.split())


__all__ = [
    "TITLE_ANIMATION_FRAMES",
    "TITLE_ANIMATION_INTERVAL_SECONDS",
    "TITLE_STATIC_PREFIX",
    "TuiTerminalTitleController",
]


def capture_terminal_mode(app: object) -> tuple[int, list] | None:
    try:
        import os
        import termios
    except ImportError:
        return None
    try:
        fd = app.input.fileno()
        return (fd, termios.tcgetattr(fd)) if os.isatty(fd) else None
    except (OSError, termios.error, ValueError, AttributeError, NotImplementedError):
        return None


def restore_terminal_mode(saved: tuple[int, list] | None) -> None:
    if saved is None:
        return
    import termios

    fd, attributes = saved
    try:
        # Darwin 在 TCSANOW 恢复 canonical 模式时留下 PENDIN。最后一次复原同时冲洗在途输入。
        termios.tcsetattr(fd, termios.TCSAFLUSH, attributes)
    except (OSError, termios.error, ValueError):
        pass


# LLM: 退出清理只对当前 TTY 生效，先关闭所有鼠标跟踪再丢弃退出前及在途输入；不消费管道、不读取/记录内容。
# 函数用途: 防止残留鼠标转义序列进入 shell 被当作命令；POSIX 最多等待 250ms，非 POSIX 只恢复输出模式。
def release_tui_mouse_input(app: object) -> None:
    output = getattr(app, "output", None)
    if output is None:
        return
    try:
        output.write_raw(TERMINAL_RESET)
        output.flush()
    except (OSError, ValueError, AttributeError):
        pass
    try:
        import os

        input_stream = getattr(app, "input", None)
        fd = input_stream.fileno()
        if not os.isatty(fd):
            return
        _drain_exit_input(input_stream, fd)
    except (ImportError, OSError, ValueError, AttributeError, NotImplementedError):
        pass


# LLM: 当前 POSIX TTY 已确认，清理只持续固定 250ms；异常由退出入口处理，原 raw_mode 上下文恢复设置。
# 函数用途: 在终端鼠标关闭的网络往返期间丢弃在途输入，避免尾部残片落进 shell；不存储输入字节。
def _drain_exit_input(input_stream: object, fd: int) -> None:
    import os
    import termios

    from ...agent.common.fd_wait import fd_ready

    try:
        with input_stream.raw_mode():
            termios.tcflush(fd, termios.TCIFLUSH)
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                ready = fd_ready(fd, timeout=min(0.05, max(0.0, deadline - time.monotonic())))
                if ready and not os.read(fd, 4096):
                    break
            termios.tcflush(fd, termios.TCIFLUSH)
    except termios.error:
        # 终端真实挂断时已经没有可冲洗的输入队列。
        pass
