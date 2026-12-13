"""原生daemon的诊断日志轮转；不在打印热路径加锁或扫描。

每个写进程定时检查活动路径，在永久flock侧锁内封卷、重开FD 1/2并退休旧卷。
单卷可超出阈值一个检查间隔内的实际写入量；封卷至少保留两个间隔供其它写者重开。
Windows不安装线程。这里不处理正式审计、用户资产或其它日志名。
"""
from __future__ import annotations

import logging
import os
import re
import stat
import sys
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..common.keyed_heap import KeyedHeap

# 原生 daemon 日志单卷封口前的最大字节数。
DAEMON_LOG_VOLUME_MAX_BYTES = 16 * 1024 * 1024
# 每个服务日志根允许保留的总字节数。
DAEMON_LOG_TOTAL_MAX_BYTES = 256 * 1024 * 1024
# 已封口 daemon 日志卷的最长保留天数。
DAEMON_LOG_RETENTION_DAYS = 30
# daemon 检查日志卷长度与换代的间隔秒数。
DAEMON_LOG_CHECK_INTERVAL_SECONDS = 30.0

_LOGGER = logging.getLogger(__name__)
_INSTALL_PID = os.getpid()
_INSTALL_LOCK = threading.Lock()
_INSTALL_THREAD: threading.Thread | None = None
_INSTALL_STOP: threading.Event | None = None
_STDIO_LOCK = threading.RLock()


# LLM: 仅实际stdout与指定日志同inode才安装；fork后重建本进程守卫，终端/管道不重定向；无导入期I/O。
# 函数用途: 为真实daemon安装一个定期轮转线程，重复调用不叠加线程。
def install_daemon_log_rotation(log_path: str | None) -> bool:
    global _INSTALL_PID, _INSTALL_LOCK, _INSTALL_THREAD, _INSTALL_STOP, _STDIO_LOCK
    if os.name == 'nt' or not log_path:
        return False
    try:
        if _identity(os.fstat(1)) != _identity(os.stat(log_path)):
            return False
    except OSError:
        return False
    pid = os.getpid()
    if pid != _INSTALL_PID:
        # fork只留下调用者线程，不能沿用父进程可能被其它线程持有的安装锁。
        _INSTALL_PID, _INSTALL_LOCK, _INSTALL_THREAD, _INSTALL_STOP = pid, threading.Lock(), None, None
        _STDIO_LOCK = threading.RLock()
    with _INSTALL_LOCK:
        if _INSTALL_THREAD is not None and _INSTALL_THREAD.is_alive():
            return True
        _INSTALL_STOP = threading.Event()
        thread = threading.Thread(target=_rotation_loop, args=(Path(log_path), _INSTALL_STOP),
                                  name='daemon-log-rotation', daemon=True)
        thread.start()
        _INSTALL_THREAD = thread
    return True


# LLM: 诊断设施失败不终止业务；每小时至多一条告警，原异常不被宣称已成功处理。
# 函数用途: 在后台周期性尝试轮转与重开，不给每次stdout写入增加工作。
def _rotation_loop(log_path, stop=None):
    next_warning = 0.0
    while stop is None or not stop.is_set():
        delay = DAEMON_LOG_CHECK_INTERVAL_SECONDS
        try:
            report = rotate_log_volumes_once(log_path, now=time.time(), stop_event=stop)
            if report["total_bytes"] is None:
                delay = min(1.0, DAEMON_LOG_CHECK_INTERVAL_SECONDS)
        except Exception:
            if time.monotonic() >= next_warning:
                next_warning = time.monotonic() + 3600
                _LOGGER.warning('daemon日志轮转失败，保留原日志并等待下一拍', exc_info=True)
        if stop is not None:
            stop.wait(delay)
        else:
            time.sleep(delay)


# LLM: 仅比较内核文件身份，不从路径字符串或长度推测重开是否完成。
# 函数用途: 提取文件的设备及inode二元组。
def _identity(info):
    return info.st_dev, info.st_ino


# LLM: 任一流落后或FD已无效均需恢复；尤其不能把第一次dup2成功后的部分提交误认作两条流都已重开。
# 函数用途: 核对本进程stdout和stderr是否都指向当前活动日志。
def _stdio_matches(info):
    try:
        return all(_identity(os.fstat(descriptor)) == _identity(info) for descriptor in (1, 2))
    except OSError:
        return False


# LLM: 只在永久日志锁内调用；两条流先flush，再替换进程FD；不修改Python流对象或其它FD。
# 函数用途: 把本进程stdout/stderr接到当前追加卷，崩溃后路径缺失时新建。
def _reopen_stdio(log_path, *, stop_event=None):
    with _STDIO_LOCK:
        if stop_event is not None and stop_event.is_set():
            return False
        _replace_stdio(log_path)
        return True


def _replace_stdio(log_path):
    sys.stdout.flush()
    sys.stderr.flush()
    descriptor = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        os.dup2(descriptor, 1)
        os.dup2(descriptor, 2)
    finally:
        if descriptor not in (1, 2):
            os.close(descriptor)


class _SealedFIFO:
    """A daemon owns one log. Reads and updates run under the original file lock."""

    def __init__(self, log_path):
        self.log_path = log_path
        self.pid = os.getpid()
        self.pattern = re.compile(re.escape(log_path.name) + r'\.(\d{19})$')
        self.queue = KeyedHeap()
        self.newest = KeyedHeap()
        self.recent = OrderedDict()
        self.sizes = {}
        self.total = 0
        self.overflow = False
        self.cursor = None
        self.stamp = None
        self.audit_at = 0.0

    def directory_stamp(self):
        info = self.log_path.parent.stat()
        return (_identity(info), info.st_mtime_ns, info.st_ctime_ns)

    def add(self, path, stamp, info, now):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path in self.sizes:
            return
        self.total += info.st_size
        # Keep the earliest live prefix even if an old release left an oversized archive.
        if len(self.queue) >= 4096:
            self.overflow = True
            negative, newest = self.newest.first()
            if stamp >= -negative:
                return
            self.forget(newest)
        self.queue.put(path, stamp)
        self.newest.put(path, -stamp)
        self.sizes[path] = (_identity(info), info.st_size)
        if now - stamp / 1e9 < 2 * DAEMON_LOG_CHECK_INTERVAL_SECONDS:
            self.recent[path] = None

    def forget(self, path):
        self.queue.discard(path)
        self.newest.discard(path)
        self.recent.pop(path, None)
        self.sizes.pop(path)

    def census(self, now):
        if self.cursor is None:
            self.cursor = os.scandir(self.log_path.parent)
        try:
            for _ in range(128):
                item = next(self.cursor)
                match = self.pattern.fullmatch(item.name)
                if match:
                    try:
                        self.add(Path(item.path), int(match[1]), item.stat(follow_symlinks=False), now)
                    except FileNotFoundError:
                        pass
        except StopIteration:
            self.cursor.close()
            self.cursor = None
            self.audit_at = now + 3600
            if self.stamp == self.directory_stamp():
                return True
            self.stamp = None
        except BaseException:
            self.cursor.close()
            self.cursor = self.stamp = None
            raise
        return False

    def refresh(self, path):
        identity, previous = self.sizes[path]
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if (info is None or _identity(info) != identity or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1):
            self.stamp = None
            return False
        self.total += info.st_size - previous
        self.sizes[path] = identity, info.st_size
        return True

    def prune(self, now, active_bytes):
        # Writers still attached to a newly sealed inode can add bytes within the grace window.
        grace = 2 * DAEMON_LOG_CHECK_INTERVAL_SECONDS
        for _ in range(min(8, len(self.recent))):
            path, _ = self.recent.popitem(last=False)
            if not self.refresh(path):
                return 0, 0, None
            if now - self.queue.get(path) / 1e9 < grace:
                self.recent[path] = None
        deleted = freed = 0
        while self.queue and deleted < 128:
            stamp, path = self.queue.first()
            age = now - stamp / 1e9
            if age < grace:
                break
            expired = age > DAEMON_LOG_RETENTION_DAYS * 86400
            if not expired and active_bytes + self.total <= DAEMON_LOG_TOTAL_MAX_BYTES:
                break
            if not self.refresh(path):
                return deleted, freed, None
            if not expired and active_bytes + self.total <= DAEMON_LOG_TOTAL_MAX_BYTES:
                break
            size = self.sizes[path][1]
            path.unlink()
            self.forget(path)
            deleted += 1
            freed += size
            self.total -= size
        if deleted:
            self.stamp = self.directory_stamp()
        if self.overflow and not self.queue:
            self.stamp = None
        return deleted, freed, active_bytes + self.total


# One process-local slot, keyed by daemon path + PID. No static list of past log directories.
_SEALED = None


def _sealed_fifo(log_path, now):
    global _SEALED
    fifo = _SEALED
    if fifo is None or fifo.pid != os.getpid() or fifo.log_path != log_path:
        fifo = _SealedFIFO(log_path)
    stamp = fifo.directory_stamp()
    if fifo.stamp != stamp or (fifo.cursor is None and now >= fifo.audit_at):
        if fifo.cursor is not None:
            fifo.cursor.close()
        fifo = _SealedFIFO(log_path)
        fifo.stamp = stamp
    _SEALED = fifo
    return fifo


# LLM: .rotate.lock永不删除，非阻塞flock后重核锁inode；各写者比较自身FD并重开，不只rename假装完成。
# 函数用途: 执行一拍daemon封卷、重开与退休，返回真实删除字节；锁忙零副作用留待下一拍。
def rotate_log_volumes_once(log_path: Path, *, now: float, stop_event=None) -> dict:
    report = {'rotated': False, 'reopened': False, 'deleted': 0, 'freed_bytes': 0, 'total_bytes': 0}
    if os.name == 'nt':
        return report
    import fcntl

    log_path = Path(log_path)
    lock_path = Path(str(log_path) + '.rotate.lock')
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return report
        acquired = True
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or _identity(info) != _identity(lock_path.lstat())):
            raise OSError('daemon rotation lock identity changed')
        os.fchmod(descriptor, 0o600)
        fifo = _sealed_fifo(log_path, now)
        seal = None
        try:
            active = log_path.stat()
        except FileNotFoundError:
            active = None
        if active is not None and active.st_size >= DAEMON_LOG_VOLUME_MAX_BYTES:
            sys.stdout.flush()
            sys.stderr.flush()
            stamp = time.time_ns()
            while Path(f'{log_path}.{stamp:019d}').exists():
                stamp += 1
            seal = Path(f'{log_path}.{stamp:019d}')
            os.rename(log_path, seal)
            report['rotated'] = True
            active = None
        if active is None or not _stdio_matches(active):
            # 已封卷必须补建活动卷；停止只能拒绝尚未开始的重开，不能留下半个rename事务。
            report['reopened'] = _reopen_stdio(log_path, stop_event=None if report['rotated'] else stop_event)
        if active is None or report['reopened']:
            active = log_path.stat()
        if seal is not None:
            fifo.add(seal, stamp, seal.lstat(), now)
        if seal is not None or report['reopened']:
            fifo.stamp = fifo.directory_stamp()
        if not fifo.audit_at and not fifo.census(now):
            # No fabricated byte count or retirement from a partial directory.
            report['total_bytes'] = None
            return report
        report['deleted'], report['freed_bytes'], report['total_bytes'] = fifo.prune(now, active.st_size)
        return report
    finally:
        try:
            if acquired:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


@contextmanager
def supervisor_log_sink(log_path: Path):
    """直接服务与 daemon 使用同一实际 FD；退出时还原调用者的流。"""
    global _INSTALL_THREAD, _INSTALL_STOP
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    saved = []
    created_thread = None
    prior_thread = _INSTALL_THREAD
    try:
        for fd in (1, 2):
            saved.append(os.dup(fd))
    except BaseException:
        for original in saved:
            os.close(original)
        raise
    try:
        _reopen_stdio(log_path)
        install_daemon_log_rotation(str(log_path))
        created_thread = _INSTALL_THREAD if _INSTALL_THREAD is not prior_thread else None
        yield
    finally:
        if created_thread is not None:
            _INSTALL_STOP.set()
            created_thread.join(timeout=1.0)
            _INSTALL_THREAD, _INSTALL_STOP = None, None
        with _STDIO_LOCK, ExitStack() as cleanup:
            for original in saved:
                cleanup.callback(os.close, original)
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            finally:
                for fd, original in zip((1, 2), saved):
                    os.dup2(original, fd)
