"""从操作系统读取进程实例身份和终止状态，供工具、工作流与后台宿主核验。"""
import ctypes
import errno
import sys
import time
from functools import lru_cache
from pathlib import Path


# LLM: Linux 为 stat 第22字段 ticks，macOS 为 proc_bsdinfo 的秒:微秒；任何取值失败保持 None。
# 函数用途: 读取 PID 的内核出生标识。
def process_birth(pid: int):
    if type(pid) is not int or pid <= 0:
        return None
    if sys.platform == "darwin":
        return _darwin_birth(pid)
    if sys.platform == "linux":
        try:
            return linux_stat_birth(Path(f"/proc/{pid}/stat").read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            return None
    return None


# LLM: comm 允许空格和右括号，故从最后一个右括号后计数；读不到完整第22字段就未知。
# 函数用途: 解析 Linux stat 的出生 ticks。
def linux_stat_birth(content: str):
    try:
        birth = int(content.rsplit(")", 1)[1].split()[19])
        return birth if birth >= 0 else None
    except (IndexError, ValueError, TypeError):
        return None


# LLM: Darwin libproc.h 的 proc_bsdinfo 固定136字节布局，出生 timeval 位于120/128；不枚举进程。
# 类用途: 接收内核的进程出生时间，不读取用户命令、环境或凭据。
class _ProcBSDInfo(ctypes.Structure):
    _fields_ = [("prefix", ctypes.c_uint32 * 12), ("comm", ctypes.c_char * 16),
                ("name", ctypes.c_char * 32), ("scope", ctypes.c_uint32 * 6),
                ("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)]


@lru_cache(maxsize=1)
def _darwin_proc_pidinfo():
    # 只缓存完成ABI装配的函数，不缓存PID/出生值；失败不入缓存，后继仍可重试加载。
    # 冷并发可各自构造完整绑定后竞争发表；不跨内核调用持锁，fork继承的绑定也无进程身份。
    query = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
    query.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    query.restype = ctypes.c_int
    return query


# LLM: PROC_PIDTBSDINFO=3 只读调用必须完整返回结构，失败或零出生值为未知；不启动辅助进程。
# 函数用途: 用原生 proc_pidinfo 读取 macOS 精确出生身份。
def _darwin_birth(pid: int):
    try:
        query = _darwin_proc_pidinfo()
        info = _ProcBSDInfo()
        size = ctypes.sizeof(info)
        if query(pid, 3, 0, ctypes.byref(info), size) != size or info.start_sec == 0:
            return None
        return f"{info.start_sec}:{info.start_usec:06d}"
    except (OSError, AttributeError, OverflowError):
        return None


def store_birth(birth):
    if birth is None:
        return ''
    if sys.platform == 'darwin':
        return 'host:' + time.strftime('%a %b %e %H:%M:%S %Y', time.localtime(int(birth.split(':', 1)[0])))
    if sys.platform == 'linux':
        return 'proc:' + str(birth)
    return ''


def linux_process_exited(pid: int) -> bool:
    """只认同一 PID 的内核退出证据；进程表不可读不等于进程消失。"""
    if type(pid) is not int or pid <= 0 or not sys.platform.startswith("linux"):
        return False
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as handle:
            record = handle.read()
    except (OSError, ValueError):
        return False

    return linux_stat_exited(pid, record)


def linux_stat_exited(pid: int, record: str) -> bool:
    """核实一份已读的 Linux stat，不跨两次观察拼接身份和状态。"""
    # comm 可含右括号；线程组长单独退出也会显示 Z，必须再核对第 20 列的线程数。
    comm, _, tail = record.rpartition(")")
    if not comm.startswith(f"{pid} (") or not tail.startswith((" Z ", " X ")):
        return False
    fields = tail[1:].removesuffix("\n").split(" ")  # 第 3 列 state 的下标为 0
    return (
        len(fields) >= 18
        and fields[17] in ("0", "1")
        and tail.isascii()
        and fields[1].isdecimal()
        and all(field.removeprefix("-").isdecimal() for field in fields[2:])
    )


def kernel_terminated(pid):
    if sys.platform == 'darwin':
        info, error = _darwin_info(pid)
        return error == errno.ESRCH or info is not None and info.prefix[1] == 5
    if sys.platform == 'linux':
        try:
            return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] in {'Z', 'X'}
        except FileNotFoundError:
            return True
        except (OSError, IndexError):
            return False
    return False


def _darwin_info(pid):
    try:
        query = _darwin_proc_pidinfo()
        info = _ProcBSDInfo()
        ctypes.set_errno(0)
        size = query(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
        return (info, 0) if size == ctypes.sizeof(info) else (None, ctypes.get_errno() or errno.EIO)
    except (OSError, AttributeError, OverflowError):
        return None, errno.EIO


def _darwin_members(kind, identifier):
    try:
        query = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True).proc_listpids
        query.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        query.restype = ctypes.c_int
        buffer = (ctypes.c_int * 8192)()
        ctypes.set_errno(0)
        size = query(kind, identifier, buffer, ctypes.sizeof(buffer))
        if size < 0 or ctypes.get_errno() or size >= ctypes.sizeof(buffer) or size % ctypes.sizeof(ctypes.c_int):
            return [], False
        return [p for p in buffer[:size // ctypes.sizeof(ctypes.c_int)] if p > 0], True
    except (OSError, AttributeError, OverflowError):
        return [], False
