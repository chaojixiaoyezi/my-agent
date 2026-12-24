# LLM: 一步 = runtime_db.recovery_guard.sqlite_wakeup 的一段：一次请求里两次等待（等模型、等工具）之间，车道的一拍，给一个人安排
#   下一步。不在一步里就照旧每次都看。只给"看一眼"的读用：拿着锁读了要改回去的，必须直接读，不能用这里的。
# 模块用途: 让同一步里反复问的同一个小文件只读一次。
"""一步之内，同一样东西只看一次。

记住的是读到的字节或不会变的结论。本线程用公用的写入函数改了哪个文件，立刻忘掉那一个；别的线程、别的进程改的，下一步看见。
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Hashable
from contextlib import contextmanager
from pathlib import Path
from typing import TypeVar

from ..path_access_policy import real_path
from .settled_files import settled_bytes

_Answer = TypeVar("_Answer")


class _Step(threading.local):
    looks: dict[Hashable, object] | None = None
    since_ns: int | None = None


_STEP = _Step()


@contextmanager
def one_step(enabled: bool = True):
    previous = _STEP.looks, _STEP.since_ns
    _STEP.looks, _STEP.since_ns = ({}, time.time_ns()) if enabled else (None, None)
    try:
        yield
    finally:
        _STEP.looks, _STEP.since_ns = previous


# LLM: 拿某一眼的戳判断“看的时候是不是已经放稳”（见 cache_freshness）要把这段时间算进去：步子再长，刚写完就看到的戳
#   也不会被当成放稳的。
# 函数用途: 这一步里最早的那一眼离现在多久；不在一步里都是现看现用，是 0。
def looked_ago_ns() -> int:
    return 0 if _STEP.since_ns is None else time.time_ns() - _STEP.since_ns


def once(key: Hashable, look: Callable[[], _Answer]) -> _Answer:
    looks = _STEP.looks
    if looks is None:
        return look()
    if key not in looks:
        looks[key] = look()
    return looks[key]


# 函数用途: 现在重新看一眼，这一步里后面再问就用这一眼。
def look_again(key: Hashable, look: Callable[[], _Answer]) -> _Answer:
    answer = look()
    if _STEP.looks is not None:
        _STEP.looks[key] = answer
    return answer


# 函数用途: 忘掉这一步里看过的某一样；自己刚改了它，或者正要在锁里改它。
def forget(key: Hashable) -> None:
    if _STEP.looks:
        _STEP.looks.pop(key, None)


# 函数用途: “这个库变过没有”那一眼的名字；提交这个库的地方用它忘掉。
def database_key(path: str | os.PathLike[str]) -> Hashable:
    return "database", os.fspath(path)


# 函数用途: 忘掉这一步里看过的全部；等模型、等工具之前调用，等回来重新看。
def forget_all() -> None:
    if _STEP.looks:
        _STEP.looks.clear()
    if _STEP.since_ns is not None:
        _STEP.since_ns = time.time_ns()


# LLM: 给"变过没有"用的戳：记下的是第一眼，之后才变的，下一步对不上戳就会重新读，不会漏。
# 函数用途: 这一步里一个文件或文件夹自己的元数据，只问系统一次；不在就是 None。
def entry(path: str | os.PathLike[str]) -> os.stat_result | None:
    name = os.fspath(path)

    def look() -> os.stat_result | None:
        try:
            return os.lstat(name)
        except FileNotFoundError:  # absent: 还没有这个文件或文件夹，“没有”本身就是这一眼的结论
            return None

    return once(("entry", name), look)


# 函数用途: 本线程刚改了这个文件，这一步里再读要读新的；它自己和所在文件夹的元数据也跟着变了。
def forget_file(path: str | os.PathLike[str]) -> None:
    name = os.fspath(path)
    forget(name)
    forget(("entry", name))
    forget(("entry", os.path.dirname(name)))


class StepFile:
    """同一步里只看一次的小文件，没变过就不打开，可以直接交给 json_io.read_json_object_report。文件不存在时照常抛出，不记下来。"""

    __slots__ = ("_read", "path")

    def __init__(self, path: str | os.PathLike[str], read: Callable[[str], bytes]) -> None:
        self.path, self._read = os.fspath(path), read

    def read_bytes(self) -> bytes:
        return once(self.path, lambda: settled_bytes(self.path, self._read))

    def __str__(self) -> str:
        return self.path


# LLM: 给"这个文件夹的规范位置是哪里"用：一句话里同一个人的主文件夹要问几十次。只用来拼路径、认身份；马上要按路径打开、改、
#   删东西的地方，照旧自己带着防链接的打开方式，不能拿这里的回答当证明。
# 函数用途: 同一步里反复问一个路径的规范位置，只问系统一次；结果和报错都与 Path.resolve 相同。
def step_real_path(path: str | os.PathLike[str], *, strict: bool = False) -> Path:
    target = Path(path)
    return once(("real", os.fspath(target), strict), lambda: real_path(target, strict=strict))
