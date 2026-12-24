# LLM: 一步 = runtime_db.recovery_guard.sqlite_wakeup 的一段：一次请求里两次等待（等模型、等工具）之间，车道的一拍，给一个人安排
#   下一步。不在一步里就照旧每次都看。只给"看一眼"的读用：拿着锁读了要改回去的，必须直接读，不能用这里的。
# 模块用途: 让同一步里反复问的同一个小文件只读一次。
"""一步之内，同一样东西只看一次。

记住的是读到的字节或不会变的结论。本线程用公用的写入函数改了哪个文件，立刻忘掉那一个；别的线程、别的进程改的，下一步看见。
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Hashable
from contextlib import contextmanager
from typing import TypeVar

_Answer = TypeVar("_Answer")


class _Step(threading.local):
    looks: dict[Hashable, object] | None = None


_STEP = _Step()


@contextmanager
def one_step(enabled: bool = True):
    previous = _STEP.looks
    _STEP.looks = {} if enabled else None
    try:
        yield
    finally:
        _STEP.looks = previous


def once(key: Hashable, look: Callable[[], _Answer]) -> _Answer:
    looks = _STEP.looks
    if looks is None:
        return look()
    if key not in looks:
        looks[key] = look()
    return looks[key]


# 函数用途: 忘掉这一步里看过的全部；等模型、等工具之前调用，等回来重新看。
def forget_all() -> None:
    if _STEP.looks:
        _STEP.looks.clear()


# 函数用途: 本线程刚改了这个文件，这一步里再读要读新的。
def forget_file(path: str | os.PathLike[str]) -> None:
    if _STEP.looks:
        _STEP.looks.pop(os.fspath(path), None)


class StepFile:
    """同一步里只读一次的小文件，可以直接交给 json_io.read_json_object_report。文件不存在时照常抛出，不记下来。"""

    __slots__ = ("_read", "path")

    def __init__(self, path: str | os.PathLike[str], read: Callable[[str], bytes]) -> None:
        self.path, self._read = os.fspath(path), read

    def read_bytes(self) -> bytes:
        return once(self.path, lambda: self._read(self.path))

    def __str__(self) -> str:
        return self.path
