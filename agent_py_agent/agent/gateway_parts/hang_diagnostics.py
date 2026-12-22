# LLM: install后独占进程级诊断。这里不能再用 faulthandler.dump_traceback_later：它的 C 线程边跑边读别的线程正在用的帧，
#   无 GIL 时会读坏内存、自己转圈不结束，撤销它的线程又带着线程状态等它，下一次 GC 停不下来，整个网关永远卡死
#   （2026-12-22 小程序复现：30 个忙线程，25 秒内必现）。派发卡住由心跳线程的 capture_gateway_hang_facts 记录。
# 模块用途: 向Gateway专用私有追加日志写GC暂停、线程栈及监护快照，不读消息正文、不改变业务状态或重启进程。
from __future__ import annotations

import faulthandler
import gc
import json
import os
import signal
import stat
import sys
import threading
import time
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import TextIO

GATEWAY_HANG_DUMP_FILENAME = "gateway_hang_dump.log"
# 专用栈转储文件的大小上限：超过即先截断再写，诊断不能写满磁盘，也不再借 gateway.log 触发轮转。
GATEWAY_HANG_DUMP_MAX_BYTES = 32 * 1024 * 1024
# Python 全线程栈分块写出时每块的线程数；每块单独 flush，进程中途死掉也保住已写部分。
GATEWAY_HANG_DUMP_CHUNK_THREAD_COUNT = 50
# 触发网关 GC 停顿诊断日志的耗时阈值。
GC_PAUSE_LOG_SECONDS = 1.0
_PROC_ROOT = Path("/proc")
_STATUS_FIELDS = frozenset({"State", "VmRSS", "RssAnon", "RssFile", "VmSwap", "Threads", "SigCgt"})
_handle: TextIO | None = None
_installed_root: Path | None = None
_gc_started: float | None = None
_registered_signal: int | None = None
_lifecycle_lock = threading.RLock()


# LLM: 仅非阻塞打开指定root内固定日志；追加0600且拒绝叶子符号链接/硬链接和非常规文件，失败不触碰进程。
# 函数用途: 返回UTF-8私有追加句柄，避免线程栈暴露或覆写别的文件。
def _open_dump(gateway_root: Path) -> TextIO:
    gateway_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    descriptor = os.open(gateway_root / GATEWAY_HANG_DUMP_FILENAME, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("diagnostic log must be a private regular file")
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        return os.fdopen(descriptor, "a", encoding="utf-8")
    except BaseException:
        os.close(descriptor)
        raise


# LLM: 默认重装先撤旧信号注册；无信号的同根生产安装幂等；不改变原信号注册语义。
# 函数用途: 安装持久诊断，允许不抢占原SIGUSR1注册，重复安装不泄漏资源。
def install(gateway_root: Path, *, register_signal: bool = True) -> bool:
    global _handle, _registered_signal, _installed_root
    with _lifecycle_lock:
        root = Path(gateway_root)
        if (not register_signal and _handle is not None and not _handle.closed
                and _installed_root == root and _registered_signal is None):
            return True
        close()
        if _handle is not None:
            return False  # 旧信号注册尚未成功撤销，不能换fd。
        try:
            _handle = _open_dump(root)
            _installed_root = root
        except (OSError, ValueError):
            return False
        gc.callbacks.append(_gc_probe)
        if not register_signal:
            return True
        signum = getattr(signal, "SIGUSR1", None) if os.name == "posix" else None
        if signum is None:
            return False
        try:
            faulthandler.register(signum, file=_handle, all_threads=True, chain=False)
        except (OSError, RuntimeError, ValueError):
            return False
        _registered_signal = int(signum)
        return True


# LLM: 仅序列化调用方的结构化白名单事实，flush先于发信号；混合日志里的栈由faulthandler自行追加。
# 函数用途: 追加一条可即时读取的JSON记录。
def _write_record(handle: TextIO, record: dict[str, object]) -> None:
    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    handle.flush()


# LLM: 只截断本模块专用转储文件（nofollow、非阻塞打开、单链接普通文件）；FIFO 等特殊文件无读者时非阻塞打开即失败，
#   诊断入口不会卡住。faulthandler 注册的句柄是 O_APPEND，截断后继续写在新末尾。
# 函数用途: 转储文件超过上限时截断，并留一行截断标记。
def _enforce_dump_cap(gateway_root: Path) -> None:
    path = Path(gateway_root) / GATEWAY_HANG_DUMP_FILENAME
    try:
        descriptor = os.open(path, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
                             | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return
    try:
        info = os.fstat(descriptor)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > GATEWAY_HANG_DUMP_MAX_BYTES:
            os.ftruncate(descriptor, 0)
            os.write(descriptor, f"--- truncated at {time.time():.3f}: previous dumps exceeded "
                                 f"{GATEWAY_HANG_DUMP_MAX_BYTES} bytes ---\n".encode())
    finally:
        os.close(descriptor)


# LLM: 60-TUI 实测 faulthandler 全线程转储封顶 100 个线程，恰好漏掉卡住的派发线程。这里改用 sys._current_frames()：
#   先写指定的卡住线程，再按块写其余全部线程，不设线程数上限；帧引用用完即清，不钉住业务局部变量。
#   线程头与帧顺序沿用 faulthandler 口径（最近调用在前），已有按该口径解析转储的工具不受影响。
# 函数用途: 把 Python 全线程栈（卡住线程优先）写进已打开的转储句柄，返回写出的线程数。
def _write_thread_dump(handle: TextIO, title: str, stalled_ident: int | None) -> int:
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    frames = sys._current_frames()
    try:
        stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
        # 头行沿原格式（调用方给完整标题）；线程数单独一行，不改既有按头行解析的工具。
        handle.write(f"--- {stamp} {title} ---\nthreads={len(frames)}\n")
        if stalled_ident is not None and stalled_ident in frames:
            handle.write("[stalled-thread-first] " + _thread_header(names, stalled_ident))
            handle.write("".join(_recent_first(frames[stalled_ident])))
        elif stalled_ident is not None:
            handle.write(f"[stalled-thread-first] ident={stalled_ident} not found among live threads\n")
        others = [ident for ident in frames if ident != stalled_ident]
        for start in range(0, len(others), GATEWAY_HANG_DUMP_CHUNK_THREAD_COUNT):
            parts = []
            for ident in others[start:start + GATEWAY_HANG_DUMP_CHUNK_THREAD_COUNT]:
                parts.append(_thread_header(names, ident))
                parts.extend(_recent_first(frames[ident]))
            handle.write("".join(parts))
            handle.flush()
        return len(frames)
    finally:
        frames.clear()


# 函数用途: 生成 faulthandler 口径的线程头。
def _thread_header(names: dict, ident: int) -> str:
    return f"Thread {names.get(ident, 'unknown')} (ident=0x{ident:x}) (most recent call first):\n"


# 函数用途: 按最近调用在前格式化一个线程的栈帧。
def _recent_first(frame) -> list[str]:
    return traceback.format_list(list(reversed(traceback.extract_stack(frame))))


def write_exec_stall_record(gateway_root: Path, record: dict) -> None:
    """只保存各工作线程自行公布的锁等待，自动诊断不遍历其他线程的 Python 帧。"""
    _enforce_dump_cap(gateway_root)
    with _open_dump(gateway_root) as handle:
        _write_record(handle, record)


# LLM: 供 SIGUSR1 导出线程使用同一专用文件；先执行大小上限，再追加本次转储。
# 函数用途: 把本进程 Python 全线程栈（可指定卡住线程优先）写进专用转储文件，返回线程数。
def write_python_thread_dump(gateway_root: Path, *, title: str, stalled_ident: int | None = None) -> int:
    root = Path(gateway_root)
    _enforce_dump_cap(root)
    with _open_dump(root) as handle:
        return _write_thread_dump(handle, title, stalled_ident)


# LLM: GC回调不等生命周期锁，避免stop-the-world期间等待其他线程；关闭交错只丢本条诊断，不向GC抛异常。
# 函数用途: 仅记录有配对start且达到阈值的gen2暂停，0时刻也是有效起点。
def _gc_probe(phase: str, info: dict) -> None:
    global _gc_started
    if info.get("generation") != 2:
        return
    if phase == "start":
        _gc_started = time.monotonic()
        return
    if phase != "stop" or _gc_started is None:
        return
    elapsed, _gc_started = time.monotonic() - _gc_started, None
    handle = _handle
    if elapsed >= GC_PAUSE_LOG_SECONDS and handle is not None:
        try:
            _write_record(handle, {"event": "gc_gen2_pause", "at": time.time(),
                "seconds": round(elapsed, 3), "collected": info.get("collected", 0)})
        except (OSError, ValueError):
            pass


# LLM: 同锁移GC回调，再撤信号；撤信号失败保留fd。
# 函数用途: 幂等释放诊断资源；不改其他信号或业务状态。
def close() -> None:
    global _handle, _gc_started, _registered_signal, _installed_root
    with _lifecycle_lock:
        while _gc_probe in gc.callbacks:
            gc.callbacks.remove(_gc_probe)
        _gc_started = None
        if _handle is None:
            return
        if _registered_signal is not None:
            try:
                faulthandler.unregister(_registered_signal)
            except (OSError, RuntimeError, ValueError):
                return
            _registered_signal = None
        handle, _handle = _handle, None
        _installed_root = None
        try:
            handle.close()
        except (OSError, ValueError):
            pass


# LLM: 只读内核公开诊断文件；退出、权限或解码异常返回空值，不探测其他路径或读取cmdline/environ。
# 函数用途: 尽力读取状态/等待点文本，pressure只取首行。
def _proc_text(path: Path, *, first_line: bool = False) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            return handle.readline().strip() if first_line else handle.read().strip()
    except OSError:
        return ""


# LLM: 状态只允许七个结构化字段，原文本和Name等额外信息不进入日志。
# 函数用途: 从指定PID的status提取内存、状态、线程数和捕获信号位。
def _proc_status(pid: int) -> dict[str, str]:
    fields = {}
    for line in _proc_text(_PROC_ROOT / str(pid) / "status").splitlines():
        key, separator, value = line.partition(":")
        if separator and key in _STATUS_FIELDS:
            fields[key] = value.strip()
    return fields


# LLM: 线程可在遍历期间退出；只读数字tid的wchan并汇总前10项，不保留线程正文和完整清单。
# 函数用途: 输出有界的高频内核等待点。
def _wchan_top(pid: int) -> list[dict[str, object]]:
    try:
        tasks = tuple((_PROC_ROOT / str(pid) / "task").iterdir())
    except OSError:
        return []
    counts = Counter(value for task in tasks if task.name.isdecimal()
                     if (value := _proc_text(task / "wchan")))
    return [{"wchan": name, "count": count} for name, count in counts.most_common(10)]


# LLM: 只读取固定memory/io首行；缺失和权限不足不构成主机压力为零的证明。
# 函数用途: 取得可用的内存与IO压力观测。
def _pressure_facts() -> dict[str, str]:
    return {kind: value for kind in ("memory", "io")
            if (value := _proc_text(_PROC_ROOT / "pressure" / kind, first_line=True))}


# LLM: 只有可解析的非负内核SigCgt位可许可SIGUSR1；平台名、PID存活和本模块曾安装都不能代替内核证据。
# 函数用途: 拒绝向未捕获该信号的旧进程发送默认会终止它的SIGUSR1。
def _caught_sigusr1(status: dict[str, str]) -> int | None:
    signum = getattr(signal, "SIGUSR1", None) if os.name == "posix" else None
    try:
        mask = int(status.get("SigCgt", ""), 16)
    except (ValueError, TypeError):
        return None
    return int(signum) if signum is not None and mask >= 0 and (mask >> (int(signum) - 1)) & 1 else None


# LLM: 只为正整数PID读/proc；先flush再请求栈。显式禁信号的自身采集直接同步dump到本次私有fd，不借内核位猜自身handler。
# 无 GIL 的自动采集只保存观察线程自身的栈和目标线程身份，人工采集沿用原全线程输出。
def capture_gateway_hang_facts(paths_or_root: object, pid: int, *, stage: str = "before_term", send_sigusr1: bool = True,
                               stalled_thread_ident: int | None = None, automatic: bool = False) -> dict[str, object]:
    if type(pid) is not int or pid <= 0:
        raise ValueError("hang capture requires a positive integer PID")
    root = Path(paths_or_root if isinstance(paths_or_root, (str, os.PathLike)) else getattr(paths_or_root, "root", paths_or_root))
    status = _proc_status(pid)
    facts: dict[str, object] = {"event": "supervisor_hang_capture", "stage": stage, "pid": pid,
        "at": time.time(), "status": status, "wchan_top": _wchan_top(pid) if status else [],
        "pressure": _pressure_facts() if status else {}}
    try:
        _enforce_dump_cap(root)
        with _open_dump(root) as handle:
            local_dump = pid == os.getpid() and not send_sigusr1
            if local_dump and automatic and not getattr(sys, "_is_gil_enabled", lambda: True)():
                # 无 GIL 时，观察线程只读自己的调用链。目标线程身份和内核事实仍留证，两者不混为同一条栈。
                facts.update(thread_dump_scope="observer_thread", dumped_threads=1,
                             observer_thread_ident=threading.get_ident(), stalled_thread_ident=stalled_thread_ident)
                stack = []
                for frame, line in traceback.walk_stack(sys._getframe()):
                    module = frame.f_globals.get("__name__", "")
                    if not module.startswith("agent_py_agent."):
                        break
                    stack.append((module, frame.f_code.co_name, line))
                _write_record(handle, {**facts, "observer_stack": stack})
            else:
                _write_record(handle, facts)
                if local_dump:
                    facts["dumped_threads"] = _write_thread_dump(handle, f"thread dump pid={pid} stage={stage}",
                                                                 stalled_thread_ident)
    except (OSError, ValueError) as error:
        return {**facts, "sigusr1_sent": False, "write_error": type(error).__name__}
    facts["sigusr1_sent"] = False
    signum = _caught_sigusr1(status) if send_sigusr1 else None
    if signum is not None:
        try:
            os.kill(pid, signum)
        except OSError as error:
            facts["sigusr1_error"] = type(error).__name__
        else:
            facts["sigusr1_sent"] = True
    return facts
