"""POSIX 管道和终端共用一个有界的就绪观察线程。"""
from __future__ import annotations

import logging
import os
import queue
import selectors
import threading
import time
from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass, field

# 本地管道事件泵允许并行登记的读端数量上限。
_NATIVE_READ_LIMIT = 1024
# 本地管道事件泵轮询进程是否退出的时间间隔。
_NATIVE_EXIT_TICK_SECONDS = 0.05
# 本地管道事件泵每轮最多执行的待处理命令数。
_NATIVE_COMMAND_BATCH = 64
_LOGGER = logging.getLogger(__name__)


@dataclass(eq=False)
class NativeReadWatch:
    """观察器独占注册、注销和清理。回调只做短观察或提交原清退责任。"""

    readers: dict[int, Callable[[], bool]]
    finished: Callable[[Exception | None], None] | None
    observe: Callable[[], bool] | None = None
    pid: int = field(default_factory=os.getpid, init=False)
    done: threading.Event = field(default_factory=threading.Event, init=False)
    cancelled: threading.Event = field(default_factory=threading.Event, init=False)

    _cancel_lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def stop(self):
        if self.pid != os.getpid():
            return
        with self._cancel_lock:
            if self.done.is_set() or self.cancelled.is_set():
                return
            self.cancelled.set()
            _native_reads().cancel(self)


class _NativeReads:
    def __init__(self):
        self._commands = queue.SimpleQueue()
        self._capacity = threading.BoundedSemaphore(_NATIVE_READ_LIMIT)
        self._reader, self._writer = os.pipe()
        try:
            os.set_blocking(self._reader, False)
            os.set_blocking(self._writer, False)
            self._selector = selectors.DefaultSelector()
            self._selector.register(self._reader, selectors.EVENT_READ)
            self._active = set()
            self._observed = set()
            thread = threading.Thread(target=self._run, name="native-process-reads", daemon=True)
            # 自由线程版 Python 默认复制调用 start() 的上下文。
            Context().run(thread.start)
        except BaseException:
            if hasattr(self, "_selector"):
                self._selector.close()
            os.close(self._reader)
            os.close(self._writer)
            raise

    def add(self, watch):
        if not self._capacity.acquire(blocking=False):
            raise RuntimeError("NATIVE_READ_CAPACITY: no watcher registered; close the original process resources")
        self._commands.put((watch, False))
        self.wake()

    def cancel(self, watch):
        self._commands.put((watch, True))
        self.wake()

    def wake(self):
        try:
            os.write(self._writer, b"w")
        except BlockingIOError:
            pass

    def _unregister(self, watch, fd):
        self._selector.unregister(fd)
        del watch.readers[fd]

    def _finish(self, watch, error=None):
        if watch not in self._active:
            return
        self._active.remove(watch)
        for fd in tuple(watch.readers):
            key = self._selector.get_map().get(fd)
            if key is not None and key.data is watch:
                self._unregister(watch, fd)
        self._observed.discard(watch)
        # 就绪批次或调用者可能继续持有 watch。完成后它只保留等待与停止状态。
        watch.readers.clear()
        watch.observe = None
        finished, watch.finished = watch.finished, None
        try:
            if finished is not None:
                finished(error)
        except Exception:
            _LOGGER.exception("NATIVE_READ_FINISH_FAILED")
        finally:
            del finished
            watch.done.set()
            self._capacity.release()

    def _accept(self):
        try:
            while os.read(self._reader, 65536):
                pass
        except BlockingIOError:
            pass
        for _ in range(_NATIVE_COMMAND_BATCH):
            try:
                watch, cancel = self._commands.get_nowait()
            except queue.Empty:
                return
            if cancel:
                self._finish(watch)
                continue
            self._active.add(watch)
            try:
                if watch.cancelled.is_set() or (not watch.readers and watch.observe is None):
                    self._finish(watch)
                    continue
                for fd in watch.readers:
                    self._selector.register(fd, selectors.EVENT_READ, watch)
                if watch.observe is not None:
                    self._observed.add(watch)
            except (OSError, ValueError, KeyError) as exc:
                self._finish(watch, exc)
        self.wake()

    def _read(self, watch, fd):
        if watch.cancelled.is_set() or fd not in watch.readers:
            return
        try:
            if not watch.readers[fd]():
                self._unregister(watch, fd)
                if not watch.readers and watch.observe is None:
                    self._finish(watch)
        except Exception as exc:
            self._finish(watch, exc)

    def _reconcile(self):
        for watch in tuple(self._observed):
            try:
                done = watch.observe()
            except Exception as exc:
                self._finish(watch, exc)
            else:
                if done:
                    self._finish(watch)

    def _run(self):
        next_observation = time.monotonic()
        while True:
            timeout = max(0.0, next_observation - time.monotonic()) if self._observed else None
            for key, _ in self._selector.select(timeout):
                if key.data is None:
                    self._accept()
                elif key.data in self._active:
                    self._read(key.data, key.fd)
            if self._observed and time.monotonic() >= next_observation:
                self._reconcile()
                next_observation = time.monotonic() + _NATIVE_EXIT_TICK_SECONDS


_native_lock = threading.Lock()
_native_instance = None


def _reset_native_reads_after_fork():
    global _native_instance, _native_lock
    previous = _native_instance
    _native_instance = None
    _native_lock = threading.Lock()
    if previous is not None:
        # selector 线程只存在于父进程。子进程释放继承的唤醒句柄。
        for close in (previous._selector.close,
                      lambda: os.close(previous._reader), lambda: os.close(previous._writer)):
            try:
                close()
            except OSError:
                pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_native_reads_after_fork)


def _native_reads():
    global _native_instance
    with _native_lock:
        if _native_instance is None:
            _native_instance = _NativeReads()
        return _native_instance


def watch_native_reads(readers, finished, *, observe=None):
    watch = NativeReadWatch(dict(readers), finished, observe)
    _native_reads().add(watch)
    return watch


class ProcessPipePump:
    """把两条管道的读权一次移交给共享观察器，仍由 capture 保存逐流事实。"""

    def __init__(self, capture, streams: dict):
        self.capture = capture
        self.streams = dict(streams)
        self.descriptors = {}
        self.watch = None

    def start(self):
        readers = {}
        try:
            for name, stream in self.streams.items():
                if stream is None:
                    self.capture.record_eof(name)
                    continue
                try:
                    fd = os.dup(stream.fileno())
                    self.descriptors[name] = fd
                    os.set_blocking(fd, False)
                    readers[fd] = lambda name=name, fd=fd: self._read(name, fd)
                except (OSError, ValueError) as exc:
                    self.capture.record_error(name, exc)
                finally:
                    try:
                        stream.close()
                    except (OSError, ValueError) as exc:
                        self.capture.record_error(name, exc)
            # 外层回收可以关闭原 Popen 流。共享轮询只使用本线程拥有的副本。
            self.watch = watch_native_reads(readers, self._finish)
        except BaseException:
            self._finish(None)
            raise

    def close(self):
        if self.watch is not None:
            self.watch.stop()

    def wait(self, timeout):
        if self.watch is not None:
            self.watch.done.wait(timeout)

    def _read(self, name, fd):
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return True
        except OSError as exc:
            self.capture.record_error(name, exc)
            return False
        if data:
            self.capture.record_data(name, data)
            return True
        self.capture.record_eof(name)
        return False

    def _finish(self, error):
        capture, self.capture = self.capture, None
        if capture is None:
            return
        for name in self.streams:
            try:
                if error is not None:
                    capture.record_error(name, error)
                fd = self.descriptors.pop(name, None)
                if fd is not None:
                    os.close(fd)
            except OSError as exc:
                capture.record_error(name, exc)
            finally:
                capture.record_ended(name)
