"""在目标版本进程内只替换外部飞书地址和试验时钟，启动原 CLI。"""

import itertools
import json
import mmap
import os
import runpy
import signal
import struct
import sys
import threading
import time
import urllib.request
from pathlib import Path

import agent_py_agent

assert Path(agent_py_agent.__file__).resolve().parent.parent == Path.cwd()
endpoint = sys.argv.pop(1)
with Path(sys.argv.pop(1)).open("rb") as stream:
    offset = mmap.mmap(stream.fileno(), 8, access=mmap.ACCESS_READ)
wall = time.time
wall_ns = time.time_ns


def seconds():
    return struct.unpack_from("d", offset)[0]


def local_only(event, args):
    if event in {"socket.connect", "socket.getaddrinfo"}:
        host = args[0] if event == "socket.getaddrinfo" else args[1]
        if isinstance(host, tuple):
            host = host[0]
        if host and host not in {"127.0.0.1", "localhost", "::1"} and not str(host).startswith("/"):
            raise PermissionError("隔离演练禁止外网")


class LoopbackRequest(urllib.request.Request):
    def _parse(self):
        origin = "https://open.feishu.cn/"
        if self._full_url.startswith(origin):
            self._full_url = endpoint + "/" + self._full_url[len(origin) :]
        super()._parse()


def cut_at(action, directory, position, log):
    # 使用审计事件定位真实 I/O，指令只杀收到该事件的演练进程。
    counter = itertools.count(1)
    first = []
    # dir_fd 下审计事件只带文件名，按放大清单精确定位这批原件。
    manifest = Path(log).with_name("enlarged.json")
    names = json.loads(manifest.read_bytes())[Path(directory).name]

    def observe(event, args):
        if event != action:
            return
        name = args[0]
        if not (isinstance(name, str) and name.rsplit("/", 1)[-1] in names):
            return
        current = next(counter)
        if current == 1:
            first.append(time.monotonic())
        if current == position:
            item = [os.getpid(), event, name, current, threading.current_thread().name, time.monotonic(), first]
            with open(log, "a", encoding="utf-8") as output:
                output.write(json.dumps(item) + "\n")
            os.kill(os.getpid(), signal.SIGKILL)

    sys.addaudithook(observe)


if sys.argv[1] == "--cut":
    cut_at(sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5])
    del sys.argv[1:6]
sys.addaudithook(local_only)
urllib.request.Request = LoopbackRequest
time.time = lambda: wall() + seconds()
time.time_ns = lambda: wall_ns() + int(seconds() * 1e9)
runpy.run_module("agent_py_agent", run_name="__main__", alter_sys=True)
