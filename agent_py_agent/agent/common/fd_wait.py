from __future__ import annotations

# LLM: select() 依赖 FD_SETSIZE=1024 的位图，FD 编号 ≥1024 时直接抛 ValueError；Gateway 的 FD 编号会随连接、
#   SQLite 与目录句柄一起越过这条线。这里统一改用 poll()（没有编号上限）；没有 poll 的平台（Windows）退回 selectors。
#   就绪语义与 select 对齐：可读/可写、对端挂断、错误都算就绪，EOF 仍由调用方的 read/recv(MSG_PEEK) 判定；
#   FD 已失效（POLLNVAL）抛 OSError(EBADF)，沿用调用方原有的错误路径。
# 模块用途: 无编号上限的 FD 就绪等待（S0-2），替换进程内全部 select.select。
import errno
import math
import os
import select
import selectors

_READ_READY = getattr(select, "POLLIN", 0) | getattr(select, "POLLHUP", 0) | getattr(select, "POLLERR", 0)
_WRITE_READY = getattr(select, "POLLOUT", 0) | getattr(select, "POLLHUP", 0) | getattr(select, "POLLERR", 0)


def _fileno(obj) -> int:
    return obj if isinstance(obj, int) else obj.fileno()


# LLM: 与 select.select(readers, writers, [], timeout) 同形：返回原对象，顺序与传入一致；timeout=None 表示一直等。
# 函数用途: 等待一组 FD（整数或带 fileno() 的对象）可读或可写，返回就绪的读者与写者列表。
def wait_ready(readers=(), writers=(), timeout: float | None = None) -> tuple[list, list]:
    readers = [(obj, _fileno(obj)) for obj in readers]
    writers = [(obj, _fileno(obj)) for obj in writers]
    if not hasattr(select, "poll"):
        return _wait_with_selector(readers, writers, timeout)
    masks: dict[int, int] = {}
    for _, fd in readers:
        masks[fd] = masks.get(fd, 0) | select.POLLIN
    for _, fd in writers:
        masks[fd] = masks.get(fd, 0) | select.POLLOUT
    poller = select.poll()
    for fd, mask in masks.items():
        poller.register(fd, mask)
    events = dict(poller.poll(None if timeout is None else max(0, math.ceil(timeout * 1000))))
    if any(revents & select.POLLNVAL for revents in events.values()):
        raise OSError(errno.EBADF, os.strerror(errno.EBADF))
    return ([obj for obj, fd in readers if events.get(fd, 0) & _READ_READY],
            [obj for obj, fd in writers if events.get(fd, 0) & _WRITE_READY])


def _wait_with_selector(readers, writers, timeout):
    masks: dict[int, int] = {}
    for _, fd in readers:
        masks[fd] = masks.get(fd, 0) | selectors.EVENT_READ
    for _, fd in writers:
        masks[fd] = masks.get(fd, 0) | selectors.EVENT_WRITE
    with selectors.DefaultSelector() as selector:
        for fd, mask in masks.items():
            selector.register(fd, mask)
        events = {key.fd: mask for key, mask in selector.select(None if timeout is None else max(0.0, timeout))}
    return ([obj for obj, fd in readers if events.get(fd, 0) & selectors.EVENT_READ],
            [obj for obj, fd in writers if events.get(fd, 0) & selectors.EVENT_WRITE])


# 函数用途: 单个 FD 的就绪等待；write=True 时等可写，否则等可读（含对端挂断与错误）。
def fd_ready(obj, *, write: bool = False, timeout: float | None = None) -> bool:
    readable, writable = wait_ready((), (obj,), timeout) if write else wait_ready((obj,), (), timeout)
    return bool(writable or readable)
