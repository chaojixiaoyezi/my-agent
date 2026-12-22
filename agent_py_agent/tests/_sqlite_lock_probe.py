"""从另一个进程问内核：谁还拿着一个 SQLite 库的共享锁。本进程自己查不到自己的记录锁。"""
from __future__ import annotations

import json
import subprocess
import sys

# 主库的共享锁区段与 -shm 的 DMS 字节：任何一条活连接都一直占着它们。
_PROBE = r'''
import fcntl, json, os, struct, sys
if sys.platform == "darwin":
    layout = struct.Struct("@qqihh")
    ask = lambda start, length: layout.pack(start, length, 0, fcntl.F_WRLCK, os.SEEK_SET)
    answer = lambda reply: (reply[3], reply[2])
else:
    layout = struct.Struct("@hhqqi4x")
    ask = lambda start, length: layout.pack(fcntl.F_WRLCK, os.SEEK_SET, start, length, 0)
    answer = lambda reply: (reply[0], reply[4])
holders = {}
for name, suffix, start, length in (("main", "", 0x40000002, 510), ("shm", "-shm", 128, 1)):
    try:
        descriptor = os.open(sys.argv[1] + suffix, os.O_RDONLY)
    except FileNotFoundError:
        holders[name] = None
        continue
    kind, pid = answer(layout.unpack(fcntl.fcntl(descriptor, fcntl.F_GETLK, ask(start, length))))
    holders[name] = None if kind == fcntl.F_UNLCK else pid
    os.close(descriptor)
print(json.dumps(holders))
'''


def sqlite_lock_holders(database) -> dict[str, int | None]:
    """返回 {"main": 持锁进程号, "shm": 持锁进程号}，没有人持锁为 None。"""
    done = subprocess.run([sys.executable, "-I", "-c", _PROBE, str(database)],
                          check=True, capture_output=True, text=True, timeout=60)
    return json.loads(done.stdout)
