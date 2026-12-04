"""共享进程输出观察器的上下文隔离和完成态引用释放。"""
import gc
import os
import subprocess
import sys
import textwrap
import weakref
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io import process_pipe_pump
from agent_py_agent.agent.tooling.process_output_capture import (
    DEFAULT_CAPTURE_BYTES,
    ProcessOutputCapture,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 就绪观察器")


def test_native_pipe_worker_starts_without_the_first_model_context():
    # 新进程保证首次启动经过待测调用，即使同一 pytest 会话已用过观察器。
    script = textwrap.dedent("""
        import contextvars
        import os
        import threading
        import weakref

        from agent_py_agent.agent.io.process_pipe_pump import watch_native_reads

        class ModelContext:
            pass

        def start_watch():
            model = ModelContext()
            ref = weakref.ref(model)
            token = marker.set(model)
            try:
                watch = watch_native_reads({reader: read_ready}, lambda error: None)
            finally:
                marker.reset(token)
            return watch, ref

        def read_ready():
            os.read(reader, 1)
            observed.append(marker.get() is None)
            called.set()
            return True

        marker = contextvars.ContextVar("model_context", default=None)
        called = threading.Event()
        observed = []
        reader, writer = os.pipe()
        try:
            watch, ref = start_watch()
            try:
                os.write(writer, b"x")
                assert called.wait(5)
                assert observed == [True]
                assert ref() is None
                assert not watch.done.is_set()
            finally:
                watch.stop()
                assert watch.done.wait(5)
        finally:
            os.close(reader)
            os.close(writer)
    """)
    subprocess.run(
        [sys.executable, "-X", "thread_inherit_context=1", "-c", script],
        check=True,
        capture_output=True,
        timeout=15,
    )


def test_dual_eof_releases_capture_with_watch_still_held():
    limit = DEFAULT_CAPTURE_BYTES
    script = (
        "import sys; limit = int(sys.argv[1]); "
        "sys.stdout.buffer.write(b'A' * (limit + 1)); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'B' * limit)"
    )
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        with subprocess.Popen(
            [sys.executable, "-c", script, str(limit)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            capture = ProcessOutputCapture(process)
            capture_ref = weakref.ref(capture)
            pump_ref = weakref.ref(capture._pump)
            watch = capture._pump.watch
            assert capture.finish(10)
            assert process.wait(timeout=5) == 0
            stdout, stderr, facts = capture.result()
            assert stdout == "A" * limit
            assert stderr == "B" * limit
            assert facts["streams_eof"] == {"stdout": True, "stderr": True}
            assert facts["bytes_retained"] == {"stdout": limit, "stderr": limit}
            assert facts["bytes_discarded"] == {"stdout": 1, "stderr": 0}
            assert facts["truncated"] and not facts["complete"]
            del capture
            assert watch.done.is_set()
            assert capture_ref() is None
            assert pump_ref() is None
    finally:
        if gc_was_enabled:
            gc.enable()


def test_cancel_releases_capture_without_marking_eof():
    with ExitStack() as resources:
        stdout_reader, stdout_writer = os.pipe()
        stderr_reader, stderr_writer = os.pipe()
        resources.callback(os.close, stdout_writer)
        resources.callback(os.close, stderr_writer)
        stdout = resources.enter_context(os.fdopen(stdout_reader, "rb"))
        stderr = resources.enter_context(os.fdopen(stderr_reader, "rb"))
        capture = ProcessOutputCapture(SimpleNamespace(stdout=stdout, stderr=stderr))
        pump = capture._pump
        watch = pump.watch
        capture_ref = weakref.ref(capture)
        pump_ref = weakref.ref(pump)
        capture.stop()
        capture.stop()
        assert watch.done.wait(5)
        assert not capture.finish(0)
        assert capture.done()
        assert capture.result()[2]["streams_eof"] == {"stdout": False, "stderr": False}
        assert pump.descriptors == {}
        del capture, pump
        assert capture_ref() is None
        assert pump_ref() is None


def test_watch_start_failure_still_detaches_and_closes_owned_descriptors(monkeypatch):
    descriptors = []

    def fail_registration(readers, finish):
        descriptors.extend(readers)
        raise RuntimeError("registration refused")

    monkeypatch.setattr(process_pipe_pump, "watch_native_reads", fail_registration)
    with ExitStack() as resources:
        reader, writer = os.pipe()
        resources.callback(os.close, writer)
        stdout = resources.enter_context(os.fdopen(reader, "rb"))
        with pytest.raises(RuntimeError, match="registration refused") as raised:
            ProcessOutputCapture(SimpleNamespace(stdout=stdout, stderr=None))
        assert stdout.closed
        assert len(descriptors) == 1
        with pytest.raises(OSError):
            os.fstat(descriptors[0])
        start_frame = next(frame for frame in raised.traceback if frame.name == "start")
        pump = start_frame.locals["self"]
        assert pump.capture is None
        assert pump.descriptors == {}
