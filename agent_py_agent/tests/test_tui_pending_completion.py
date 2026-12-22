"""用真实输入管在候选尚未抵达时按历史键。"""
from __future__ import annotations

import asyncio
from threading import Event, get_ident

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.application.current import set_app
from prompt_toolkit.completion import Completion
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_ui_setup import make_tui_app
from agent_py_agent.tests.test_tui_prompt_toolkit_pipe import _app_params


async def _press(app, pipe_input, data: bytes) -> None:
    processed = asyncio.Event()

    def mark(_processor):
        processed.set()

    app.key_processor.after_key_press += mark
    try:
        pipe_input.send_bytes(data)
        await processed.wait()
    finally:
        app.key_processor.after_key_press -= mark


@pytest.mark.parametrize(
    ("key", "backward"),
    [(b"\x1b[A", True), (b"\x10", True), (b"\x1b[B", False), (b"\x0e", False)],
    ids=["up", "ctrl-p", "down", "ctrl-n"],
)
def test_history_keys_do_not_wait_for_or_apply_late_completion(tmp_path, monkeypatch, key, backward):
    async def scenario() -> None:
        history_text = "刚提交的合成历史"
        loop = asyncio.get_running_loop()
        ui_thread = get_ident()
        entered, release = asyncio.Event(), Event()
        workers = []
        runtime = TuiRuntime("pending-completion-history")
        runtime.publish_session(version="test", model="fixture", workspace=str(tmp_path))

        def delayed_candidates(_document, _event):
            workers.append(get_ident())
            loop.call_soon_threadsafe(entered.set)
            release.wait()
            return [Completion("迟来的候选")]

        with create_pipe_input() as pipe_input, create_app_session(input=pipe_input, output=DummyOutput()):
            params = _app_params(tmp_path, runtime)
            app = make_tui_app(params)
            buffer = app.current_buffer
            ready = asyncio.Event()
            run_task = asyncio.create_task(app.run_async(pre_run=ready.set))
            await ready.wait()
            try:
                with set_app(app):
                    buffer.document = Document(history_text, cursor_position=len(history_text))
                await _press(app, pipe_input, b"\r")
                assert params.jobs.get_nowait().user == history_text
                assert buffer.text == ""
                with set_app(app):
                    buffer.load_history_if_not_yet_loaded()
                await buffer._load_history_task
                if not backward:
                    buffer.history_backward()
                    assert buffer.text == history_text
                expected = history_text if backward else ""
                completer = buffer.completer.get_completer()
                monkeypatch.setattr(completer, "get_completions", delayed_candidates)
                completion_task = app.create_background_task(buffer._async_completer(select_first=True))
                try:
                    await entered.wait()
                    assert workers[0] != ui_thread
                    pending = buffer.complete_state
                    assert pending is not None and pending.completions == []
                    await _press(app, pipe_input, key)
                    text_at_key = buffer.text
                finally:
                    release.set()
                    await completion_task

                assert (text_at_key, buffer.text, buffer.complete_state) == (expected, expected, None)
            finally:
                app.exit(result=0)
                assert await run_task == 0

    asyncio.run(scenario())
