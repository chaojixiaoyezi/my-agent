"""M-3: POSIX main thread disables size polling and relies on SIGWINCH; Windows/non-main keep polling."""
from __future__ import annotations

import asyncio
import os
import signal
import struct
import threading
from unittest.mock import Mock

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.application.application import attach_winch_signal_handler
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output

from agent_py_agent.cli.chat_parts import rendering
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_ui_setup import make_tui_app
from agent_py_agent.tests.test_tui_prompt_toolkit_pipe import _app_params


def _build_app(tmp_path):
    previous_sink = rendering._TUI_OUTPUT_SINK
    runtime = TuiRuntime("m3-test")
    runtime.publish_session(version="test", model="synthetic-model", workspace=str(tmp_path))
    params = _app_params(tmp_path, runtime)
    try:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app = make_tui_app(params)
    finally:
        rendering.set_tui_output_sink(previous_sink)
    return app


def _set_pty_winsize(fd: int, rows: int, cols: int) -> None:
    import fcntl
    import termios

    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


@pytest.mark.skipif(getattr(signal, "SIGWINCH", None) is None, reason="POSIX SIGWINCH required")
def test_posix_main_thread_sigwinch_triggers_redraw_with_new_pty_size(tmp_path):
    # 仅此用例需要 POSIX 终端模块；Windows 仍需收集并验证轮询回退。
    import fcntl
    import pty
    import termios

    master_fd, slave_fd = pty.openpty()
    try:
        _set_pty_winsize(slave_fd, 24, 80)
        slave_file = os.fdopen(slave_fd, "w", encoding="utf-8")
        try:
            def _get_pty_size() -> Size:
                packed = fcntl.ioctl(slave_file.fileno(), termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
                rows, cols, _, _ = struct.unpack("HHHH", packed)
                return Size(rows=rows, columns=cols)

            vt_output = Vt100_Output(slave_file, _get_pty_size)
            previous_sink = rendering._TUI_OUTPUT_SINK
            runtime = TuiRuntime("m3-sigwinch")
            runtime.publish_session(version="test", model="synthetic-model", workspace=str(tmp_path))
            params = _app_params(tmp_path, runtime)
            try:
                with create_pipe_input() as pipe, create_app_session(input=pipe, output=vt_output):
                    app = make_tui_app(params)
            finally:
                rendering.set_tui_output_sink(previous_sink)

            assert app.output.get_size() == Size(rows=24, columns=80)

            observed_sizes: list[Size] = []
            redraw_called = threading.Event()
            orig_on_resize = app._on_resize

            def spy_on_resize() -> None:
                observed_sizes.append(app.output.get_size())
                app.invalidate()
                orig_on_resize()
                redraw_called.set()

            app._on_resize = spy_on_resize
            # Stub low-level CPR/redraw side effects so no full terminal loop is required.
            redraw_spy = Mock()
            erase_spy = Mock()
            app._redraw = redraw_spy
            app._request_absolute_cursor_position = Mock()
            app.renderer.erase = erase_spy

            async def _exercise_sigwinch() -> None:
                with attach_winch_signal_handler(app._on_resize):
                    _set_pty_winsize(slave_file.fileno(), 40, 120)
                    os.kill(os.getpid(), signal.SIGWINCH)
                    deadline = asyncio.get_running_loop().time() + 1.0
                    while not redraw_called.is_set() and asyncio.get_running_loop().time() < deadline:
                        await asyncio.sleep(0.01)

            asyncio.run(_exercise_sigwinch())

            assert redraw_called.is_set(), "SIGWINCH handler did not run"
            assert observed_sizes == [Size(rows=40, columns=120)]
            assert app.output.get_size() == Size(rows=40, columns=120)
            assert erase_spy.call_count == 1
            assert redraw_spy.call_count == 1
        finally:
            slave_file.close()
    finally:
        os.close(master_fd)


def test_windows_without_sigwinch_keeps_polling_enabled(tmp_path, monkeypatch):
    monkeypatch.delattr(signal, "SIGWINCH", raising=False)
    app = _build_app(tmp_path)
    assert app.terminal_size_polling_interval == 0.5


def test_non_main_thread_keeps_polling_enabled(tmp_path):
    holder: dict[str, object] = {}

    def _worker() -> None:
        holder["app"] = _build_app(tmp_path)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(5.0)
    assert not thread.is_alive()
    app = holder["app"]
    assert app.terminal_size_polling_interval == 0.5


@pytest.mark.skipif(getattr(signal, "SIGWINCH", None) is None, reason="POSIX SIGWINCH required")
def test_regression_posix_main_thread_disables_size_polling(tmp_path):
    app = _build_app(tmp_path)
    # On 298dce7be, terminal_size_polling_interval defaults to 0.5 and _poll_output_size loops.
    # With M-3, it is None and _poll_output_size returns immediately with 0 get_size() calls.
    assert app.terminal_size_polling_interval is None, (
        f"expected polling disabled (None) on POSIX main thread, got {app.terminal_size_polling_interval!r}"
    )

    size_calls = 0
    orig_get_size = app.output.get_size

    def spy_get_size():
        nonlocal size_calls
        size_calls += 1
        return orig_get_size()

    app.output.get_size = spy_get_size

    async def _run_poll() -> None:
        await asyncio.wait_for(app._poll_output_size(), timeout=0.2)

    asyncio.run(_run_poll())
    assert size_calls == 0
