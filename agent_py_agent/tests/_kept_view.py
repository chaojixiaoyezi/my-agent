"""老测试把一个人的记录当文件看；这些记录现在是数据库里的行。

`install()` 之后，写在 tests 目录里的代码照旧按路径读写：这一类已经进库、而且调用来自测试代码时，落到那一行；
产品代码、标准库内部、第三方库的调用一律是真实文件系统，所以产品里还有哪处直接翻文件，照样会红。
还没进库的类写的是真文件，由产品第一次打开时照升级的办法接收。
新写的测试（test_fc_*）知道自己在看什么，不经过这里；别的模块可以写 KEPT_VIEW = False 退出。
"""
from __future__ import annotations

import builtins
import io
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import (
    FAMILIES,
    KeptFileRef,
    resolve_kept_dir_ref,
    resolve_kept_path,
)

_TESTS = str(Path(__file__).resolve().parent) + os.sep
_REAL: dict[tuple[Any, str], Callable[..., Any]] = {}
_WRAPPED: dict[tuple[Any, str], Callable[..., Any]] = {}
_UNREADABLE = (OSError, sqlite3.Error, RuntimeError, ValueError)


@contextmanager
def _read_scope(ref: KeptFileRef | None) -> Iterator[None]:
    if ref is not None and ref.family.scope == "user":
        with kept_files.readonly_probe_scope(ref.root, scope="user", readonly_shm=True):
            yield
        return
    yield


def _from_test(owner: Any, name: str) -> bool:
    # A test that put its own function in the place of ours passes the call on: then its caller counts.
    frame = sys._getframe(2)
    if vars(owner).get(name) is not _WRAPPED[owner, name] and frame.f_back is not None:
        frame = frame.f_back
    file = frame.f_code.co_filename
    return (file.startswith(_TESTS) and file != __file__ and not file[len(_TESTS):].startswith("test_fc_")
            and frame.f_globals.get("KEPT_VIEW", True) is True)


def _ref(path: Any) -> KeptFileRef | None:
    """登记项；这一类还没进库、或者库读不出来，返回 None，照旧用真文件。"""
    if not isinstance(path, (str, os.PathLike)):
        return None
    full = Path(os.path.abspath(os.fspath(path)))
    ref = resolve_kept_path(full)
    if ref is None:
        return None
    try:
        with _read_scope(ref):
            return ref if kept_files.is_family_marked(ref.root, ref.family) else None
    except _UNREADABLE:
        return None


def _has_row(path: Any) -> bool:
    ref = _ref(path)
    if ref is None:
        return False
    with _read_scope(ref):
        return kept_files.exists(_full(path))


def _read_row_bytes(path: Path) -> bytes:
    with _read_scope(resolve_kept_path(path)):
        return kept_files.read(path)


def _full(path: Any) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _record_folder(path: Any) -> Path | None:
    """记录原来所在的目录：产品不再建它，老测试还会往里放别的东西、看它的时间、列它。"""
    if not isinstance(path, (str, os.PathLike)):
        return None
    full = _full(path)
    return full if resolve_kept_dir_ref(full) is not None else None


def _with_folder(path: Any, call: Callable[[], Any]) -> Any:
    """目录不在就先建好再来一次：只管登记过的目录，以及直接放在它里面的东西。"""
    try:
        return call()
    except FileNotFoundError:
        folder = _record_folder(path) or _record_folder(os.path.dirname(_full(path)))
        if folder is None or folder.is_dir():
            raise
        folder.mkdir(parents=True)
        return call()


def _roots(directory: Path, *, below: bool) -> Iterator[tuple[Path, str]]:
    names = {"runtime.db": "user", "gateway_state.sqlite3": "gateway"}
    for folder in (directory, *directory.parents):
        for name, scope in names.items():
            if (folder / name).is_file():
                yield folder, scope
    if below:
        for folder, _, files in os.walk(directory):
            if Path(folder) != directory:
                yield from ((Path(folder), names[name]) for name in files if name in names)


def _rows_below(directory: Path, *, below: bool) -> list[Path]:
    """这个目录下面所有已经进库的记录的路径。"""
    from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection

    found = []
    for root, scope in _roots(directory, below=below):
        try:
            db_path = kept_files.db_path_for_root(root, scope)
            db_key = str(db_path)
            if db_key in kept_files._LOCAL.conns:
                cm = kept_files._borrow_read_connection(root, scope, writable_hint=False)
            elif scope == "gateway" and kept_files._IDLE_POOLS.get(db_key):
                cm = kept_files._borrow_gateway_connection(db_path, initialize=False)
            else:
                cm = readonly_sqlite_connection(db_path, stable_wal_snapshot=True, readonly_shm=True)
            with cm as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='kept_files'").fetchone() is None:
                    continue
                rows = conn.execute("SELECT family, key FROM kept_files").fetchall()
        except _UNREADABLE:
            continue
        for family, key in rows:
            if family in FAMILIES:
                path = root.joinpath(*FAMILIES[family].materialize_relative_path(key))
                if path.is_relative_to(directory):
                    found.append(path)
    return sorted(set(found))


def _stat_result(path: Path) -> os.stat_result:
    with _read_scope(resolve_kept_path(path)):
        info = kept_files.stat_file(path)
    ns = info.st_mtime_ns
    second = ns / 1_000_000_000
    return os.stat_result(
        (info.st_mode, info.st_ino, 0, 1, os.geteuid(), os.getegid(), info.st_size, ns // 1_000_000_000,
         ns // 1_000_000_000, ns // 1_000_000_000),
        {"st_atime": second, "st_mtime": second, "st_ctime": second,
         "st_atime_ns": ns, "st_mtime_ns": ns, "st_ctime_ns": ns, "st_blksize": 4096, "st_blocks": -(-info.st_size // 512)},
    )


class _RowWriter(io.BytesIO):
    """打开一条记录来写：关闭时整条写回。"""

    def __init__(self, path: Path, body: bytes, position: int):
        super().__init__(body)
        self._path = path
        self.seek(position)

    def close(self) -> None:
        if not self.closed:
            kept_files.write(self._path, self.getvalue())
        super().close()


def _open_row(path: Path, mode: str, encoding, errors, newline):
    binary = "b" in mode
    kind = mode.replace("b", "").replace("t", "") or "r"
    if kind == "x" and kept_files.exists(path):
        raise FileExistsError(path)
    if kind == "r":
        raw: Any = io.BytesIO(_read_row_bytes(path))
    else:
        body = kept_files.read(path) if kind in {"a", "a+", "r+"} and kept_files.exists(path) else b""
        raw = _RowWriter(path, body, len(body) if kind.startswith("a") else 0)
    if binary:
        return raw
    return io.TextIOWrapper(raw, encoding=encoding or "utf-8", errors=errors, newline=newline, write_through=True)


def _wrap(owner: Any, name: str, make: Callable[[Callable[..., Any]], Callable[..., Any]]) -> None:
    real = getattr(owner, name)
    for_test = make(real)

    def view(*args, **kwargs):
        if _from_test(owner, name):
            return for_test(*args, **kwargs)
        return real(*args, **kwargs)

    view.__dict__.update(vars(real) if hasattr(real, "__dict__") else {})
    view.__name__, view.__doc__, view.__wrapped__ = name, getattr(real, "__doc__", None), real
    _REAL[owner, name], _WRAPPED[owner, name] = real, view
    setattr(owner, name, view)
    if owner is os:
        for supported in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks, os.supports_effective_ids):
            if real in supported:
                supported.add(view)


def _write(path: Any, data: bytes) -> bool:
    if _ref(path) is not None:
        kept_files.write(_full(path), data)
        return True
    if resolve_kept_path(_full(path)) is not None:
        # The product no longer creates these folders; the record of an old version lies in one.
        _full(path).parent.mkdir(parents=True, exist_ok=True)
    return False


def _reader(real):
    def read(path, *args, **kwargs):
        if _has_row(path):
            data = _read_row_bytes(_full(path))
            if real.__name__ == "read_bytes":
                return data
            encoding = kwargs.get("encoding", args[0] if args else None) or "utf-8"
            errors = kwargs.get("errors", args[1] if len(args) > 1 else None) or "strict"
            return io.TextIOWrapper(io.BytesIO(data), encoding=encoding, errors=errors).read()
        return real(path, *args, **kwargs)
    return read


def _writer(real):
    def write(path, data, encoding=None, errors=None, newline=None):
        if real.__name__ == "write_bytes":
            return len(data) if _write(path, bytes(data)) else _with_folder(path, lambda: real(path, data))
        if _write(path, data.encode(encoding or "utf-8", errors or "strict")):
            return len(data)
        return _with_folder(path, lambda: real(path, data, encoding=encoding, errors=errors, newline=newline))
    return write


def _present(real):
    def present(path, *args, **kwargs):
        return _has_row(path) or real(path, *args, **kwargs)
    return present


def _is_dir(real):
    def is_dir(path, *args, **kwargs):
        return real(path, *args, **kwargs) or bool(_rows_below(_full(path), below=False))
    return is_dir


def _stat(real):
    def stat(path, *args, **kwargs):
        if kwargs.get("dir_fd") is None and _has_row(path):
            return _stat_result(_full(path))
        if kwargs.get("dir_fd") is None and _record_folder(path) is not None:
            return _with_folder(path, lambda: real(path, *args, **kwargs))
        return real(path, *args, **kwargs)
    return stat


def _unlink(real):
    def unlink(path, *args, **kwargs):
        if kwargs.get("dir_fd") is None and _has_row(path):
            kept_files.remove(_full(path))
            return None
        return real(path, *args, **kwargs)
    return unlink


def _move(real):
    def move(source, target, *args, **kwargs):
        if not (_has_row(source) or _ref(target) is not None and os.path.lexists(source)):
            return real(source, target, *args, **kwargs)
        data = kept_files.read(_full(source)) if _has_row(source) else _REAL[Path, "read_bytes"](Path(source))
        if not _write(target, data):
            _REAL[Path, "write_bytes"](Path(target), data)
        if _has_row(source):
            kept_files.remove(_full(source))
        else:
            _REAL[os, "unlink"](source)
        return Path(target) if isinstance(source, Path) else None
    return move


def _touch(real):
    def touch(path, *args, **kwargs):
        if _ref(path) is None:
            return _with_folder(path, lambda: real(path, *args, **kwargs))
        full = _full(path)
        kept_files.write(full, kept_files.read(full) if kept_files.exists(full) else b"", mtime_ns=time.time_ns())
        return None
    return touch


def _utime(real):
    def utime(path, times=None, *, ns=None, **kwargs):
        if kwargs.get("dir_fd") is None and _has_row(path):
            when = ns[1] if ns is not None else int(times[1] * 1_000_000_000) if times is not None else time.time_ns()
            full = _full(path)
            kept_files.write(full, kept_files.read(full), mtime_ns=when)
            return None
        return real(path, ns=ns, **kwargs) if ns is not None else real(path, times, **kwargs)
    return utime


def _open(real):
    def opened(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)):
            reading = mode.replace("b", "").replace("t", "") in {"r", ""}
            if _has_row(path) or not reading and _ref(path) is not None:
                return _open_row(_full(path), mode, encoding, errors, newline)
            if not reading:
                return _with_folder(path, lambda: real(path, mode, buffering, encoding, errors, newline, *args, **kwargs))
        return real(path, mode, buffering, encoding, errors, newline, *args, **kwargs)
    return opened


def _names(real):
    """目录里的名字：真文件加上已经进库的记录（记录在更下一层时给出那一层目录）。"""
    def listing(directory=".", *args, **kwargs):
        if not isinstance(directory, (str, os.PathLike)):
            return real(directory, *args, **kwargs)
        full = _full(directory)
        kept = {path.relative_to(full).parts[0] for path in _rows_below(full, below=False)}
        try:
            found = list(real(directory, *args, **kwargs))
        except FileNotFoundError:
            if not kept and _record_folder(directory) is None:
                raise
            found = []
        if real.__name__ == "listdir":
            return [*found, *sorted(kept - set(found))]
        here = Path(directory)
        return iter([*found, *(here / name for name in sorted(kept - {item.name for item in found}))])
    return listing


def _glob(real):
    recursive = real.__name__ == "rglob"

    def glob(directory, pattern, *args, **kwargs):
        found = list(real(directory, pattern, *args, **kwargs))
        full, text = _full(directory), os.fspath(pattern)
        wanted = f"**/{text}" if recursive else text
        seen = {_full(item) for item in found}
        for path in _rows_below(full, below=recursive or "**" in text or "/" in text or "*" in text):
            relative = path.relative_to(full)
            # A folder that only holds records matches too.
            for part in (relative, *list(relative.parents)[:-1]):
                item = full / part
                if item not in seen and Path(part).full_match(wanted):
                    seen.add(item)
                    found.append(Path(directory) / part)
        return iter(found)
    return glob


def _copy(real):
    def copy(source, target, *args, **kwargs):
        into = Path(target) / Path(source).name if os.path.isdir(target) else target
        if not (_has_row(source) or _ref(into) is not None):
            return real(source, target, *args, **kwargs)
        data = kept_files.read(_full(source)) if _has_row(source) else _REAL[Path, "read_bytes"](Path(source))
        if not _write(into, data):
            _REAL[Path, "write_bytes"](Path(into), data)
        return into
    return copy


def _rmtree(real):
    def rmtree(directory, *args, **kwargs):
        rows = _rows_below(_full(directory), below=False)
        for path in rows:
            kept_files.remove(path)
        if not rows or os.path.lexists(directory):
            real(directory, *args, **kwargs)
    return rmtree


def install() -> None:
    if _WRAPPED:
        return
    for name, make in (
        ("read_text", _reader), ("read_bytes", _reader), ("write_text", _writer), ("write_bytes", _writer),
        ("exists", _present), ("is_file", _present), ("is_dir", _is_dir), ("stat", _stat), ("lstat", _stat),
        ("unlink", _unlink), ("rename", _move), ("replace", _move), ("touch", _touch), ("open", _open),
        ("iterdir", _names), ("glob", _glob), ("rglob", _glob),
    ):
        _wrap(Path, name, make)
    for name, make in (("stat", _stat), ("lstat", _stat), ("unlink", _unlink), ("remove", _unlink), ("rename", _move),
                       ("replace", _move), ("utime", _utime), ("listdir", _names)):
        _wrap(os, name, make)
    for name in ("exists", "isfile"):
        _wrap(os.path, name, _present)
    _wrap(builtins, "open", _open)
    for name in ("copy", "copy2", "copyfile"):
        _wrap(shutil, name, _copy)
    _wrap(shutil, "rmtree", _rmtree)
