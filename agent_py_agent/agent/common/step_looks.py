# LLM: 一步 = runtime_db.recovery_guard.sqlite_wakeup 的一段：一次请求里两次等待（等模型、等工具）之间，车道的一拍，给一个人安排
#   下一步。不在一步里就照旧每次都看。只给"看一眼"的读用：拿着锁读了要改回去的，必须直接读，不能用这里的。
# 模块用途: 让同一步里反复问的同一个小文件只读一次。
"""一步之内，同一样东西只看一次。

记住的是读到的字节或不会变的结论。本线程用公用的写入函数改了哪个文件，立刻忘掉那一个；别的线程、别的进程改的，下一步看见。
"""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable, Hashable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TypeVar

from ..path_access_policy import is_real_path, owner_home_containing
from .nofollow_fs import NoFollowPathError
from .settled_files import (
    kind_now,
    settled_bytes,
    settled_kind,
    settled_names,
    settled_private_bytes,
)

_Answer = TypeVar("_Answer")


class _Step(threading.local):
    looks: dict[Hashable, object] | None = None
    since_ns: int | None = None
    suspended: tuple[dict[Hashable, object], ...] = ()


_STEP = _Step()


@contextmanager
def one_step(enabled: bool = True):
    previous = _STEP.looks, _STEP.since_ns, _STEP.suspended
    if _STEP.looks is not None:
        _STEP.suspended += (_STEP.looks,)
    _STEP.looks, _STEP.since_ns = ({}, time.time_ns()) if enabled else (None, None)
    try:
        yield
    finally:
        try:
            _clear_looks()
        finally:
            _STEP.looks, _STEP.since_ns, _STEP.suspended = previous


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


@contextmanager
def managed_once(acquire):
    """把只读资源的释放也绑到这一步上。步外只借到本次用完为止。"""
    if _STEP.looks is None:
        with acquire() as resource:
            yield resource
        return
    stack = once(managed_once, ExitStack)
    yield once((managed_once, acquire), lambda: stack.enter_context(acquire()))


# 函数用途: 只在一步之内才把挨着要问的几处一次查齐，步子外面的单次查阅照常各查各的。
def in_step() -> bool:
    return _STEP.looks is not None


# 函数用途: 看看当前这一步有没有同一条记录的答案，没查过返回 None。
def known_record(family: Hashable, key: Hashable):
    if _STEP.looks:
        prior = _STEP.looks.get(remember_record, {}).get(family)
        if prior is not None and prior[0] == key:
            return prior[1]
    return None


# 函数用途: 每类只留最近一条，扫很多会话时不把它们都留到步末。
def remember_record(family: Hashable, key: Hashable, answer: object) -> None:
    if _STEP.looks is not None:
        _STEP.looks.setdefault(remember_record, {})[family] = key, answer


# 函数用途: 内层写入也会使外层那一眼失效；换库或关库时一起清掉。
def forget_records(family: Hashable | None = None) -> None:
    for looks in (*_STEP.suspended, _STEP.looks):
        if looks and remember_record in looks:
            if family is None:
                del looks[remember_record]
            else:
                looks[remember_record].pop(family, None)


def file_look(path: str | os.PathLike[str], family: Hashable, look: Callable[[], _Answer]) -> _Answer:
    """同一文件的不同读法分别记忆，写入时由 forget_file 一起失效。"""
    answers = once(("file", os.fspath(path)), dict)
    if family not in answers:
        answers[family] = look()
    return answers[family]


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
    _clear_looks()
    if _STEP.since_ns is not None:
        _STEP.since_ns = time.time_ns()


def after_external_change() -> None:
    """工具或子进程可能换掉任意路径。外层也要失效；正在借用的只读资源仍由原步骤负责释放。"""
    for looks in (*_STEP.suspended, _STEP.looks):
        if looks:
            stack = looks.get(managed_once)
            looks.clear()
            if stack is not None:
                looks[managed_once] = stack


def external_result(future):
    """回调在完成线程执行，只有取回结果的线程能清掉自己和暂停中的外层观察。"""
    try:
        return future.result()
    finally:
        after_external_change()


def observed_exit(code: int | None) -> int | None:
    """其他线程可能已经观察过退出，本线程仍须重看。"""
    if code is not None:
        after_external_change()
    return code


def _clear_looks() -> None:
    if _STEP.looks:
        stack = _STEP.looks.pop(managed_once, None)
        _STEP.looks.clear()
        if stack is not None:
            stack.close()


# LLM: 给"变过没有"用的戳：记下的是第一眼，之后才变的，下一步对不上戳就会重新读，不会漏。
# 函数用途: 这一步里一个文件或文件夹自己的元数据，只问系统一次；不在就是 None。
def entry(path: str | os.PathLike[str]) -> os.stat_result | None:
    name = os.fspath(path)

    def look() -> os.stat_result | None:
        try:
            return os.lstat(name)
        except (FileNotFoundError, NotADirectoryError):  # absent: 还没有这个文件或文件夹，“没有”本身就是这一眼的结论
            return None

    return once(("entry", name), look)


# LLM: 有的照旧自己看：内容、权限的变化都在它自己身上，文件夹说不出来。
# 函数用途: 同 entry，问的是多半没有的固定名字：文件夹没变过、上次就没有它，便不用再问。
def entry_if_there(path: str | os.PathLike[str]) -> os.stat_result | None:
    name = os.fspath(path)
    folder, leaf = os.path.split(name)
    if not folder or leaf in ("", ".", ".."):
        return entry(name)
    info = _folder_entry(folder)
    if info is None:
        return None
    if stat.S_ISDIR(info.st_mode) and settled_kind(folder, leaf, (info, time.time_ns() - looked_ago_ns()), _kind_by_entry) is None:
        return None
    return entry(name)


# 函数用途: 同级旧目录共用缺失上级的核对。上级存在时，叶子只由调用方沿完整路径核验一次。
def missing_directory(root: Path, directory: Path) -> bool:
    if _STEP.looks is None or os.name == "nt":
        return False
    parts = directory.relative_to(root).parts
    if len(parts) < 2 or ".." in parts or entry(directory.parent) is not None:
        return False
    for current, info in path_chain(directory.parent, root=root):
        if info is None:
            try:
                os.lstat(current)
            except FileNotFoundError:  # absent: 本次再查仍缺这一层，整个子目录也不存在。
                return True
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
    return False


# 函数用途: 文件夹里的名字；同一步里它自己只看一眼，和上次一样就不再列。没有这个文件夹是空的；多过 limit 个只保证多列出一个。
def names(directory: str | os.PathLike[str], *, limit: int | None = None) -> tuple[str, ...]:
    info = entry_if_there(directory)
    return () if info is None else settled_names(directory, seen=(info, time.time_ns() - looked_ago_ns()), limit=limit)


# LLM: 一句话要问几十个固定的名字有没有，多半一直没有。同一步里它们的文件夹只看一眼，文件夹没变过就都不必再问。
#   本线程在这一步里自己建出来、又没走公用写入函数的名字，用 forget_file 忘掉才看得见。
# 函数用途: 这个名字是什么：stat.S_IFMT 的类型位（不跟链接走），没有是 None。
def kind(path: str | os.PathLike[str]) -> int | None:
    name = os.fspath(path)
    folder, leaf = os.path.split(name)
    if not folder or leaf in ("", ".", ".."):
        return kind_now(name)
    info = _folder_entry(folder)
    if info is None:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return kind_now(name)
    return settled_kind(folder, leaf, (info, time.time_ns() - looked_ago_ns()), _kind_by_entry)


# 函数用途: 文件夹那一眼；上一级这一步里已经看过、它底下没有这个文件夹，就不用再看。
def _folder_entry(folder: str) -> os.stat_result | None:
    above, leaf = os.path.split(folder)
    looks = _STEP.looks
    if looks is None or ("entry", folder) in looks or ("entry", above) not in looks:
        return entry(folder)
    info = looks[("entry", above)]
    if info is None or (stat.S_ISDIR(info.st_mode)
                        and settled_kind(above, leaf, (info, time.time_ns() - looked_ago_ns()), _kind_by_entry) is None):
        # 上级代次已证明缺失，后续只读定位无需再尝试打开这个目录。
        looks[("entry", folder)] = None
        return None
    return entry(folder)


def _kind_by_entry(name: str) -> int | None:
    info = entry(name)
    return None if info is None else stat.S_IFMT(info.st_mode)


# LLM: 只记“没有”：一条记录可能在几个地方，都找过了才算没有，同一步里不再全找一遍。找得到的每次都现读，别人刚改的状态看得见。
#   新记录总是先出现在 path，所以记住的“没有”每次用之前先看一眼 path：另一个线程刚把它写出来，拿着旧的“没有”往下走，会把
#   好好的一句话判成失败。自己写了它、或者拿到它的锁要改，用 forget_file(path) 忘掉。
# 函数用途: 读一条常常不存在的记录；missing 判断这次的回答是不是“没有”。
def unless_missing(path: str | os.PathLike[str], read: Callable[[], _Answer], missing: Callable[[_Answer], bool]) -> _Answer:
    key = "missing", os.fspath(path)
    if _STEP.looks and key in _STEP.looks and os.path.lexists(path):
        forget_file(path)
    answer = once(key, read)
    if not missing(answer):
        forget(key)
    return answer


# LLM: 看过“没有”不算数，要再看一次：这一步里刚写出来的文件马上就要读得到。
# 函数用途: 同一步里只看一次、没变过就不打开的小文件；不在时照常抛 FileNotFoundError，不记下来。
def file_bytes(path: str | os.PathLike[str], read: Callable[[str], bytes]) -> bytes:
    name = os.fspath(path)
    return once(name, lambda: settled_bytes(name, read, seen=_file_entry(name)))


# 函数用途: 这一步里这个文件的元数据和不晚于看它的时刻；还没有时现在再看，仍然没有就抛 FileNotFoundError。
def _file_entry(name: str) -> tuple[os.stat_result, int]:
    looked_at = time.time_ns() if _STEP.since_ns is None else _STEP.since_ns
    info = _STEP.looks.get(("entry", name)) if _STEP.looks else None
    return info or look_again(("entry", name), lambda: os.lstat(name)), looked_at


# 函数用途: root 底下自己的一个小文件，同一步里只看一次、没变过就不打开；没有是 None（不记下来），路上有链接照常拒绝。
def private_file(root: str | os.PathLike[str], parts: tuple[str, ...], *, max_bytes: int | None = None) -> bytes | None:
    name = os.path.join(root, *parts)
    looks = _STEP.looks
    if looks is not None and ("private", name) in looks:
        return looks[("private", name)]
    try:
        content = settled_private_bytes(root, parts, max_bytes=max_bytes, seen=_file_entry(name))
    except FileNotFoundError:  # absent: 还没有这个文件，读的人按“没有”处理
        return None
    if looks is not None and content is not None:
        looks[("private", name)] = content
    return content


# LLM: 所在的文件夹可能也是这次才建的：原来没有的、没看过的那几级一起忘掉，到原来就有的那一级为止，再上面的没有变。
# 函数用途: 本线程刚改了这个文件，这一步里再读要读新的；它自己和所在文件夹的元数据也跟着变了。
def forget_file(path: str | os.PathLike[str]) -> None:
    name = os.fspath(path)
    for looks in (*_STEP.suspended, _STEP.looks):
        if not looks:
            continue
        looks.pop(name, None)
        looks.pop(step_is_real, None)
        for look in ("private", "entry", "missing", "file"):
            looks.pop((look, name), None)
        current = name
        while (folder := os.path.dirname(current)) != current:
            if looks.pop(("entry", folder), None) is not None:
                break
            current = folder


class StepFile:
    """同一步里只看一次的小文件，没变过就不打开，可以直接交给 json_io.read_json_object_report。文件不存在时照常抛出，不记下来。"""

    __slots__ = ("_read", "path")

    def __init__(self, path: str | os.PathLike[str], read: Callable[[str], bytes]) -> None:
        self.path, self._read = os.fspath(path), read

    def read_bytes(self) -> bytes:
        return file_bytes(self.path, self._read)

    def __str__(self) -> str:
        return self.path


def path_chain(target: Path, *, fresh: bool = False, root: Path | None = None) -> Iterator[tuple[Path, os.stat_result | None]]:
    """从根到首个缺失或非目录项，逐级交出名字和不跟链接的身份、类型。提交前逐级现查。"""
    levels = target.parents if root is None else target.parents[:len(target.relative_to(root).parts)]
    for level in (*reversed(levels), target):
        info = os.lstat(level) if fresh else entry(level)
        yield level, info
        if info is None or not stat.S_ISDIR(info.st_mode):
            return


def require_owner_directory(directory: Path) -> Path | None:
    """部署根可以经链接到达。只在个人目录内拒绝换链，即使链接仍指向原件。"""
    target = directory.absolute()
    for index, part in enumerate(target.parts):
        if part.casefold() == "owners" and (home := owner_home_containing(target, Path(*target.parts[:index]))):
            break
    else:
        return None
    if is_real_path(target):
        return home
    try:
        for level, info in path_chain(target, root=home, fresh=True):
            if stat.S_ISLNK(info.st_mode):
                raise NoFollowPathError(f"目录经过符号链接，未读取文件，请恢复原目录 {level}")
    except FileNotFoundError:  # absent: 确认到首个缺失位置即可，文件是否存在仍由读口判定。
        return home
    return home


def step_is_real(target: Path, *, strict: bool = False, directory: bool = False) -> bool:
    """只供步内只读定位。链接、非规范拼写或无法核实的路径交回系统解析。"""
    if target.anchor != "/" or ".." in target.parts:
        return False
    root = None
    # 不打开类型未知的末级，避免触及同进程已连的数据库。先证明父目录，再只查末级。
    looks = _STEP.looks
    if not looks or ("entry", "/") not in looks:
        positions = once(step_is_real, set)
        level = target
        while (level, strict) not in positions and (level, True) not in positions:
            if level.name and ((not directory and level == target) or (looks and ("entry", str(level)) in looks)):
                root, level = level, level.parent
                continue
            if is_real_path(level, strict=strict):
                # 已核实的目录也证明了上级的拼写。非严格解析不能用来证明目录存在。
                if looks is not None:
                    positions.update((path, strict) for path in (level, *level.parents))
                break
            if looks is None:
                return False
            root = Path("/")
            break
        if root is None:
            return True
    try:
        for level, info in path_chain(target, root=root):
            if info is None:
                return not strict
            if not stat.S_ISDIR(info.st_mode):
                return level == target and not stat.S_ISLNK(info.st_mode)
    except OSError:  # absent: 无法证明原路径已规范，完整解析负责给出准确原因。
        return False
    return True


def step_real_path(path: str | os.PathLike[str], *, strict: bool = False) -> Path:
    target = Path(path)
    return target if step_is_real(target, strict=strict) else target.resolve(strict=strict)


def workspace_roots(primary: Path, roots: list[str | Path] | None) -> list[Path]:
    """先按声明拼写合并，再按真实路径去重，主目录始终排第一。"""
    names = dict.fromkeys(os.fspath(path) for path in (primary, *(roots or ())))
    return list(dict.fromkeys(step_real_path(name) for name in names))


def directory_without_links(target: Path) -> bool:
    # absent: 只有内核能一次校验目录全链时，才跳过调用方的目录检查。
    return hasattr(os, "O_NOFOLLOW_ANY") and is_real_path(target, strict=True)


def step_real_directory(path: str | os.PathLike[str]) -> Path:
    target = Path(path)
    return target if step_is_real(target, directory=True) else target.resolve(strict=False)
