# LLM: 原PTY退出身份与清退合同不变；Darwin结构长度/偏移明确为字节、SZOMB为平台状态码，改动需核原生命周期测试。
# 模块用途: 保留真实PTY组长的内核退出身份供原注册表清退，不用根退出推断整树死亡。
"""保留PTY组长的内核退出身份，直到原注册表完成树快照和清退。"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
import time
from functools import lru_cache

from ..common.step_looks import observed_exit
from .process_registry import (
    ProcessTerminationReceipt,
    _verify_birth_token_for_signal,
    capture_process_birth_token,
)


# LLM: 只包装本次Popen，未清退前poll/wait只观察WNOWAIT；不能把用户读状态变成回收PID或树退出证明。
# 类用途: 自然退出时暂不回收组长，保留它的PID/出生身份供原进程树清理器核对。
class PtyOwnedProcess:
    # LLM: raw必须尚未poll/wait；包装器不另开进程、不改变沙箱、命令、工作目录或终端描述符。
    # 函数用途: 冻结真实进程句柄与出生身份。
    def __init__(self, raw: subprocess.Popen) -> None:
        self.raw = raw
        self.pid = raw.pid
        self.birth_token = capture_process_birth_token(raw.pid)
        self._lock = threading.RLock()
        self._observed_code = None
        self.termination: ProcessTerminationReceipt | None = None
        self.retirement_processes: dict[int, str] = {}
        self.retirement_complete = True
        self._identity_failure: str | None = None
        self._exit_observation_unavailable = False

    def poll(self):
        return observed_exit(self._poll())

    def _poll(self):
        if not self._lock.acquire(blocking=False):
            # 清退正在占锁时只读既有状态，不让输入的期限被后台清理延长。
            return self.raw.returncode if self.raw.returncode is not None else self._observed_code
        try:
            if self.raw.returncode is not None:
                return self.raw.returncode
            if self._observed_code is not None:
                return self._observed_code
            if self._identity_failure is not None:
                return None
            return self._observe_exit_code()
        finally:
            self._lock.release()

    def _observe_exit_code(self):
        try:
            code = self._read_exit_code()
        except (OSError, AttributeError):
            # Popen.poll() 可能回收刚退出的组长，使下次无法用原身份清理进程树。
            self._exit_observation_unavailable = True
            return self.raw.returncode
        self._exit_observation_unavailable = False
        if code is not None:
            self._observed_code = code
        return self._observed_code

    def _read_exit_code(self):
        if not hasattr(os, "waitid") and sys.platform == "darwin":
            status = darwin_zombie_wait_status(self.pid)
            return os.waitstatus_to_exitcode(status) if status is not None else None
        try:
            event = os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            # waitid 的 ECHILD 表明原组长已不可等待；没有内核退出码时保持未知。
            self._identity_failure = "already_reaped"
            raise
        if event is None:
            return None
        if event.si_pid != self.pid:
            raise OSError("PTY_WAITID_PID_MISMATCH")
        if event.si_code == os.CLD_EXITED:
            return event.si_status
        if event.si_code in {os.CLD_KILLED, os.CLD_DUMPED}:
            return -event.si_status
        return None

    def _termination_blocker(self) -> str | None:
        if self._identity_failure is not None:
            return self._identity_failure
        if self.raw.returncode is not None:
            return "already_reaped"
        if self._exit_observation_unavailable or not self.birth_token:
            return "identity_unavailable"
        return None

    # LLM: 兼容原Popen单根kill入口；持锁核验仍属本次未回收子进程，不回收PID、不伪造树清退回执。
    # 函数用途: 仅结束本次仍在运行的组长，后代仍必须由retire负责。
    def kill(self):
        import signal

        with self._lock:
            if self.poll() is not None:
                return
            if self._termination_blocker() is not None:
                raise ProcessLookupError("PTY process identity unavailable")
            same_process = _verify_birth_token_for_signal(self.pid, self.birth_token)
            if same_process is False:
                self._identity_failure = "identity_changed"
            if same_process is not True:
                raise ProcessLookupError("PTY process identity unavailable")
            os.kill(self.pid, signal.SIGKILL)

    # LLM: 与Popen.wait相同的退出码/TimeoutExpired合同，但原PID回收必须留给清退步骤；等待不持状态锁。
    # 函数用途: 有界等父进程自然退出，不提前丢掉后代核验所需的组长身份。
    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while (code := self.poll()) is None:
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.raw.args, timeout)
            time.sleep(.01)
        return code

    # LLM: 原责任字典跨次传给唯一终止器；发信号前和补采时即保存后代，异常不丢责任，确认后才回收原Popen。
    # 函数用途: 重试必须结清此前观察的脱组后代，不能以本次小快照取代旧欠账。
    def retire(self, terminate):
        with self._lock:
            if self.termination is not None and (
                self.termination.confirmed or self.termination.method == "identity_changed"
            ):
                return self.termination
            code = self.poll()
            blocker = self._termination_blocker()
            if blocker is not None:
                return ProcessTerminationReceipt(blocker, False, code, 0, (self.pid,))
            self.termination = terminate(self.pid, self, expected_birth_token=self.birth_token)
            if self.termination.method == "identity_changed":
                self._identity_failure = "identity_changed"
            if self.termination.confirmed:
                self.raw.wait(timeout=2)
            return self.termination


# 常量用途: 当前Darwin kinfo_proc的原ABI长度（字节），实际读取长度不符必须拒绝。
_DARWIN_KINFO_PROC_SIZE_BYTES = 648
# 常量用途: Darwin原p_stat在kinfo_proc中的字节偏移；与下方实际结构/PID自检共用。
_DARWIN_P_STAT_OFFSET_BYTES = 36
# 常量用途: Darwin原p_pid在kinfo_proc中的字节偏移，用来核实返回的确切PID。
_DARWIN_P_PID_OFFSET_BYTES = 40
# 常量用途: Darwin原p_xstat等待状态在kinfo_proc中的字节偏移，不是秒或容量。
_DARWIN_P_XSTAT_OFFSET_BYTES = 280
# 常量用途: Darwin SZOMB原平台进程状态码，不是可调数字；仅实际僵尸态允许读等待状态。
_DARWIN_ZOMBIE_STATE_CODE = 5


# LLM: 只读sysctl原kinfo_proc；长度/偏移均为原ABI字节、SZOMB为平台状态码，实际长度与p_pid自检不过报错，数值/观察语义不变。
#   返回 None 表示仍在运行；返回 int 是僵尸的原始 wait 状态；进程已被回收或读失败抛 OSError。
# 函数用途: 给 macOS 提供与 waitid(WNOWAIT) 等价的“已退出但未回收”观察，供 PTY 组长身份保留使用。
def darwin_zombie_wait_status(pid: int) -> int | None:
    raw = _darwin_kinfo_proc(pid)
    if len(raw) != _DARWIN_KINFO_PROC_SIZE_BYTES or struct.unpack_from("i", raw, _DARWIN_P_PID_OFFSET_BYTES)[0] != pid:
        raise OSError("DARWIN_KINFO_PROC_UNVERIFIED")
    if raw[_DARWIN_P_STAT_OFFSET_BYTES] != _DARWIN_ZOMBIE_STATE_CODE:
        return None
    return struct.unpack_from("H", raw, _DARWIN_P_XSTAT_OFFSET_BYTES)[0]


# LLM: 两次 sysctl（先取长度再取内容）；任何失败都抛 OSError，长度为 0 表示该 PID 已不存在。
# 函数用途: 读取单个进程的内核 kinfo_proc 原始字节，不起子进程、不改变进程状态。
def _darwin_kinfo_proc(pid: int) -> bytes:
    import ctypes

    libc = _darwin_libc()
    mib = (ctypes.c_int * 4)(1, 14, 1, int(pid))  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 4, None, ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno(), "sysctl kern.proc.pid size failed")
    buffer = ctypes.create_string_buffer(max(size.value, 1))
    if libc.sysctl(mib, 4, buffer, ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno(), "sysctl kern.proc.pid failed")
    return buffer.raw[:size.value]


@lru_cache(maxsize=1)
def _darwin_libc():
    import ctypes

    return ctypes.CDLL(None, use_errno=True)
