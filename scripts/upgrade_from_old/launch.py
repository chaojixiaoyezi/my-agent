"""在目标版本进程内只替换外部飞书地址和试验时钟，启动原 CLI。"""

import mmap
import runpy
import struct
import sys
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


sys.addaudithook(local_only)
urllib.request.Request = LoopbackRequest
time.time = lambda: wall() + seconds()
time.time_ns = lambda: wall_ns() + int(seconds() * 1e9)
runpy.run_module("agent_py_agent", run_name="__main__", alter_sys=True)
