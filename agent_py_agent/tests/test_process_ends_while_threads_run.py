"""服务结束时后台线程还在跑：进程必须带着自己的退出码结束，不能被当成崩溃，也不能永远留着不走。"""
from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

# 用真正的入口运行一条命令，只替换命令本身。
_ENTRY = """
import atexit, runpy, sys, threading, time
import agent_py_agent.cli.parser as parser

def command(argv=None):
    print("started", flush=True)
    atexit.register(print, "exit step")
    {body}
    print("command finished")
    return 7

parser.main = command
sys.argv = ["agent_py_agent", "status"]
runpy.run_module("agent_py_agent", run_name="__main__")
"""

# 后台线程不停地往 stderr 写大段日志：冻结它的那一刻，它几乎必然停在写入里并占着流的锁。
_LOGGING = """
    def write(out):
        while True:
            out.write("x" * 200_000 + "\\n")
    threading.Thread(target=write, args=(sys.stderr,), daemon=True).start()
    time.sleep(0.5)
"""

# 后台线程占着一把锁，模块里的对象在回收时要取同一把锁：拆模块时没有人再放锁。
_LOCKED = """
    lock = threading.Lock()
    class Kept:
        def __del__(self):
            with lock:
                pass
    threading.Thread(target=lambda: lock.acquire() and time.sleep(3600), daemon=True).start()
    time.sleep(0.2)
    parser.kept = Kept()
"""


# 读得慢，管道总是满的。
def _read_slowly(stream) -> None:
    while stream.read(16384):
        time.sleep(0.002)


@pytest.mark.parametrize("body", [_LOGGING, _LOCKED, ""], ids=["thread is logging", "thread holds a lock", "no other thread"])
def test_a_command_ends_with_its_own_code_after_all_exit_steps(body):
    child = subprocess.Popen([sys.executable, "-X", "gil=0", "-c", _ENTRY.format(body=body.strip())], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    reader = threading.Thread(target=_read_slowly, args=(child.stderr,), daemon=True)
    reader.start()
    try:
        assert child.wait(20) == 7
        assert child.stdout.read().split(b"\n") == [b"started", b"command finished", b"exit step", b""]
    finally:
        child.kill()
        child.wait()
        reader.join()
        child.stdout.close()
        child.stderr.close()
