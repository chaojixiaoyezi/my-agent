"""只读捕获经选定的数据。SQLite 从不打开源文件。"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

DB_SUFFIXES = ("", "-wal", "-journal")
PROTECTED_FAMILIES = {"compact", "memory", "memory_archive", "memory.md"}
MAX_TREE_ENTRIES = 499_999


class ScanBudgetExceeded(ValueError):
    pass


class ScanBudget:
    def __init__(self, limit: int):
        self.remaining = limit

    def visit(self):
        if self.remaining <= 0:
            raise ScanBudgetExceeded("FIXTURE_SCAN_BUDGET_EXCEEDED：已达文件系统条目限额，请使用更窄的已封存范围")
        self.remaining -= 1


def bounded_names(directory: int | Path, budget: ScanBudget):
    with os.scandir(directory) as entries:
        for entry in entries:
            budget.visit()
            yield entry.name
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def open_dir(path: Path):
    # 从根逐级打开，不让源目录更名或链接替换改变解析边界。
    fd = os.open("/", DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def absolute_path(path: Path) -> Path:
    path = Path(os.path.abspath(path.expanduser()))
    if sys.platform == "darwin" and path.parts[1:2] in {("tmp",), ("var",)}:
        return Path("/private", *path.parts[1:])
    return path


def regular_stamp(fd: int, leaf: str):
    try:
        info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"拒绝可变数据库或历史文件的非普通单链接路径 {leaf}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _clone_function():
    if sys.platform != "darwin":
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    clone = libc.fclonefileat
    clone.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    clone.restype = ctypes.c_int
    return clone


_CLONE = _clone_function()
_FALLBACK = {errno.ENOTSUP, errno.EXDEV, errno.ENOSYS, errno.EINVAL}


def clone_regular(source_fd: int, leaf: str, target: Path, *, portable: bool) -> str:
    before = regular_stamp(source_fd, leaf)
    if before is None:
        raise FileNotFoundError(leaf)
    fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_fd)
    try:
        info = os.fstat(fd)
        opened = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or opened != before:
            raise ValueError(f"捕获时源文件身份改变 {leaf}")
        target.parent.mkdir(parents=True, exist_ok=True)
        method = "apfs_cow"
        clone_error = errno.ENOTSUP
        if _CLONE is not None:
            with open_dir(target.parent) as destination:
                if _CLONE(fd, destination, os.fsencode(target.name), 3) == 0:
                    clone_error = 0
                else:
                    clone_error = ctypes.get_errno()
        if clone_error:
            if clone_error not in _FALLBACK or not portable:
                raise OSError(clone_error, "复制失败，跨设备或无 APFS 时显式传 --allow-portable-copy", target)
            method = "portable_copy"
            with os.fdopen(os.dup(fd), "rb") as input_file, target.open("xb") as output_file:
                shutil.copyfileobj(input_file, output_file, 1024 * 1024)
        if regular_stamp(source_fd, leaf) != before:
            target.unlink()
            raise ValueError(f"捕获过程中源文件发生变化 {leaf}，请重新捕获")
        target.chmod(0o600)
        return method
    finally:
        os.close(fd)


def clone_database(source: Path, target: Path, *, portable: bool) -> str:
    with open_dir(source.parent) as fd:
        for _ in range(8):
            before = {suffix: regular_stamp(fd, source.name + suffix) for suffix in DB_SUFFIXES}
            if before[""] is None:
                raise FileNotFoundError(source)
            try:
                methods = {
                    clone_regular(fd, source.name + suffix, target.with_name(target.name + suffix), portable=portable)
                    for suffix, stamp in before.items()
                    if stamp is not None
                }
                after = {suffix: regular_stamp(fd, source.name + suffix) for suffix in DB_SUFFIXES}
                if after == before:
                    return "portable_copy" if "portable_copy" in methods else "apfs_cow"
            except (FileNotFoundError, ValueError):
                pass
            for suffix in DB_SUFFIXES:
                target.with_name(target.name + suffix).unlink(missing_ok=True)
    raise ValueError(f"无法取得稳定的 DB/WAL/rollback-journal 文件组 {source.name}，使用已冻结的隔离快照")


_BLOCKED = re.compile(
    r"(^\.|credentials?|secrets?|id_rsa|id_ed25519|(?:api|private)[_-]key|(^|_)tokens?(?:\.|$)|\.(?:pem|p12|key|lock|wlock)$|"
    r"\.sqlite3(?:-wal|-shm|-journal)?$|\.db(?:-wal|-shm|-journal)?$)",
    re.IGNORECASE,
)
_SKIP_DIRS = {"node_modules", "__pycache__", "wake_queue", "background_claims", "by_turn", "state"}
_SCHEDULER_ROOT = {"archive", "history.jsonl", "store.json", "store.preimage.json"}


def eligible_tree_name(name: str, family: str, *, preserve_state: bool, at_family_root: bool) -> bool:
    if family in PROTECTED_FAMILIES:
        return True
    if family == "files" and at_family_root:
        from agent_py_agent.agent.common.sharded_dir_routing import ROUTING_MANIFEST_NAME

        if name == ROUTING_MANIFEST_NAME:
            return True
    skipped_dirs = _SKIP_DIRS - ({"wake_queue", "background_claims", "by_turn", "state"} if preserve_state else set())
    if family in {"tasks", "runs"}:
        skipped_dirs = skipped_dirs - {"state"}
    if _BLOCKED.search(name) or name in skipped_dirs:
        return False
    if not preserve_state and family == "events-daily" and name.endswith((".manifest.json", ".quarantine.json")):
        return False
    return not at_family_root or family != "scheduler" or name in _SCHEDULER_ROOT


def clone_tree(
    source: Path, target: Path, family: str, *, portable: bool, preserve_state=False,
    budget: ScanBudget | None = None, at_family_root=True,
):
    methods: dict[str, int] = {}
    budget = budget if budget is not None else ScanBudget(MAX_TREE_ENTRIES)
    protected = family in PROTECTED_FAMILIES
    def walk(source_fd: int, destination: Path, root: bool):
        if protected:
            destination.mkdir(parents=True, exist_ok=True)
        for name in bounded_names(source_fd, budget):
            if not eligible_tree_name(name, family, preserve_state=preserve_state, at_family_root=root):
                continue
            try:
                info = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise ValueError(f"目录捕获期间文件消失，重新捕获 {family}") from None
            if stat.S_ISDIR(info.st_mode):
                next_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=source_fd)
                try:
                    walk(next_fd, destination / name, False)
                finally:
                    os.close(next_fd)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                mode = clone_regular(source_fd, name, destination / name, portable=portable)
                methods[mode] = methods.get(mode, 0) + 1
            else:
                methods["excluded_links_or_special"] = methods.get("excluded_links_or_special", 0) + 1

    target.mkdir(parents=True, exist_ok=True)
    with open_dir(source) as fd:
        walk(fd, target, at_family_root)
    return methods


def path_generation(path: Path):
    with open_dir(path.parent) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise ValueError("SEALED_SOURCE_PATH_INVALID：只接受普通单链接文件和目录")
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def sync_directory(path: Path):
    with open_dir(path) as fd:
        os.fsync(fd)


@contextmanager
def open_capture_state(path: Path):
    path.mkdir(mode=0o700, exist_ok=True)
    with open_dir(path) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("SEALED_CAPTURE_STATE_UNSAFE：恢复目录必须是当前用户的私有实目录")
        lease = os.open("lease", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            lease_info = os.fstat(lease)
            if not stat.S_ISREG(lease_info.st_mode) or lease_info.st_nlink != 1 or lease_info.st_uid != os.getuid():
                raise ValueError("SEALED_CAPTURE_LEASE_UNSAFE：恢复锁必须是当前用户的普通单链接文件")
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(lease)


def publish_json(path: Path, record: dict):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        private = Path(handle.name)
        try:
            json.dump(record, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(private, path)
            sync_directory(path.parent)
        finally:
            private.unlink(missing_ok=True)
