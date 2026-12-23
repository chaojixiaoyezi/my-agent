"""停机的最后一道期限：等线程、等锁回不来时，进程到点也要结束，新的才接得了班。"""
from __future__ import annotations

import subprocess
import sys
import time

HANGS = """
import sys, threading, time
from agent_py_agent.__main__ import _end_process
from agent_py_agent.agent.common.process_end import allow_forced_end, end_process_by
{allow}
end_process_by(time.monotonic() + 0.3, 2)
threading.Thread(target=time.sleep, args=({seconds},)).start()
_end_process(0)
"""


def _run(**parts):
    flags = [] if sys._is_gil_enabled() else ["-X", "gil=0"]
    began = time.monotonic()
    ended = subprocess.run([sys.executable, *flags, "-c", HANGS.format(**parts)], capture_output=True, text=True, timeout=50)
    return ended.returncode, ended.stderr, time.monotonic() - began


def test_a_thread_that_never_comes_back_does_not_keep_the_process():
    code, said, took = _run(allow="allow_forced_end()", seconds=45)
    assert code == 2 and "PROCESS_END_FORCED" in said and took < 30


def test_a_full_pipe_that_nobody_reads_does_not_keep_the_process_either():
    fill = "import os; os.set_blocking(2, False)\ntry:\n    while True: os.write(2, b'x' * 65536)\nexcept BlockingIOError: os.set_blocking(2, True)\n"
    flags = [] if sys._is_gil_enabled() else ["-X", "gil=0"]
    child = subprocess.Popen([sys.executable, *flags, "-c", fill + HANGS.format(allow="allow_forced_end()", seconds=45)],
                             stderr=subprocess.PIPE)
    try:
        assert child.wait(40) == 2
    finally:
        child.kill()
        child.stderr.close()


def test_only_the_entry_of_the_process_may_end_it():
    code, said, _took = _run(allow="", seconds=1)
    assert code == 0 and "PROCESS_END_FORCED" not in said
