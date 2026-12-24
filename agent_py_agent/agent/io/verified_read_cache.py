# LLM: 只缓存“已经过完整只读核验”的投影读结果，不缓存连接、FD、锁或权限结论。命中前用 O(1) 次系统调用证明：
#   投影所在叶目录仍是同一对象、仍在同一真实位置（无新链接插入父链），库及全部侧车、代次锁、恢复意图的身份与版本
#   都与核验那次读完全一致，且这些文件的时间戳已离开 cache_freshness 的 2 秒粗粒度窗口；任何一项不同、不可观测
#   或超过复用上限，都回到调用方原完整读口（原链式核验、侧车核验、代次门照常执行）。
# 模块用途: 给轮询类只读投影（Gateway notices 的子代理树索引等）提供跨请求的已核读结果复用，以及路径解析结果复用。
from __future__ import annotations

import os
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable
from contextlib import nullcontext
from pathlib import Path

from ..common import step_looks
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.nofollow_fs import directory_real_path as _directory_real_path
from ..path_access_policy import is_real_path

_STAT_BY_DIR_FD = os.stat in os.supports_dir_fd

# 已核读结果缓存的条目上限（进程内 LRU，所有 owner 共用这一份额度）
VERIFIED_READ_CACHE_ENTRIES_COUNT = 512
# 已核读结果不重做完整链式核验时最多复用的秒数（祖先目录权限漂移最迟在这个间隔内被原核验发现）
VERIFIED_READ_REUSE_MAX_SECONDS = 60.0
# 路径解析结果缓存的条目上限（进程内 LRU）
RESOLVED_DIRECTORY_CACHE_ENTRIES_COUNT = 256

# 侧车只核身份与类型（-shm 会被读者经 mmap 改写、代次锁只承载 flock，时间戳不代表数据代次）。
_IDENTITY_ONLY_SUFFIXES = frozenset({"-shm", ".generation.lock"})
# 主库、WAL、回滚日志与恢复意图都按完整版本比对；顺序固定，成为戳的一部分。
_STAMP_SUFFIXES = ("", "-wal", "-journal", ".recovery-intent.json", "-shm", ".generation.lock")

_LOCK = threading.Lock()
_ENTRIES: OrderedDict[tuple, tuple] = OrderedDict()
_RESOLVED: OrderedDict[str, tuple[Path, tuple[int, int], bytes]] = OrderedDict()


# LLM: 版本只取 lstat 事实；时间戳按 cache_freshness 的“够老才可信”判定另行检查。仅身份侧车不带 size/时间。
# 函数用途: 把一个叶文件的 no-follow 观测压成不可变签名（不存在为 None）。
def _leaf_signature(info: os.stat_result | None, suffix: str) -> tuple | None:
    if info is None:
        return None
    head = (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode), info.st_nlink, info.st_uid,
            info.st_dev, info.st_ino)
    if suffix in _IDENTITY_ONLY_SUFFIXES:
        return head
    # 写前日志不看变更时间：以 root 运行时谁打开看一眼都会动它，提交另有大小和修改时间作证。
    return head + (info.st_size, info.st_mtime_ns, 0 if suffix == "-wal" else info.st_ctime_ns)


# LLM: 一次打开叶目录（末级 no-follow），F_GETPATH 证明它仍在核验时的真实位置——父链任何一级被换成链接或改名，
#   真实路径必然不同；目录身份/权限随 fstat 进入戳。库与侧车相对这个已打开目录做 no-follow fstatat，不再按路径重走。
#   共约 10 次系统调用，与路径深度、子代理数量无关。任何错误、平台不支持、主库缺失或不是单链接普通文件都返回 None。
# 函数用途: 生成一个 SQLite 投影文件族的 O(1) 观测戳，供已核读结果的复用判定。
def projection_file_stamp(db_path: Path | str) -> tuple | None:
    if os.name == "nt" or not _STAT_BY_DIR_FD:
        return None
    path = Path(db_path)
    if not path.is_absolute() or not path.name:
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path.parent, flags)
    except OSError:
        return None
    try:
        parent = os.fstat(descriptor)
        real = _directory_real_path(descriptor)
        if real is None or not stat.S_ISDIR(parent.st_mode):
            return None
        leaves = []
        for suffix in _STAMP_SUFFIXES:
            try:
                info = os.stat(path.name + suffix, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            # 主库不能生成戳时，侧车的观测结果不会被使用；调用方仍走原读口。
            if not suffix and (info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                return None
            leaves.append(_leaf_signature(info, suffix))
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return ((parent.st_dev, parent.st_ino, stat.S_IFMT(parent.st_mode), stat.S_IMODE(parent.st_mode),
             parent.st_uid), real, tuple(leaves))


# LLM: 带完整版本的叶文件（主库/WAL/日志/意图）mtime 与 ctime 都须离开 2 秒窗口；同一时间片里的写入可能不改戳，
#   窗口内的观测既不用于命中也不写入缓存（与 subagents persistence 等现有文件指纹缓存同一判定）。
# 函数用途: 判断一个观测戳是否足够老、可以作为已核读结果的复用依据。
def _stamp_trustworthy(stamp: tuple) -> bool:
    for signature in stamp[2]:
        if signature is None or len(signature) < 9:
            continue
        if not cache_entry_trustworthy(max(signature[7], signature[8])):
            return False
    return True


# LLM: 键 = (库绝对路径, 调用方作用域, 查询键)；作用域由调用方传入其存储根等 owner 身份，戳里另含叶目录身份与真实
#   位置，两个 owner 的库即使路径字符串相同（重建/搬迁）也因目录或库身份不同而不命中。值必须不可变（tuple 等），
#   命中直接返回同一对象。所有字典读写都在同一把锁内完成，3.14t 无 GIL 下也没有未加锁的复合更新。
#   未命中的键按调用方给定顺序逐个调用原完整读口（异常原样上抛，不写缓存）；只有读前观测戳在读开始时已离开可信窗口、
#   且读后观测戳与它完全相同（仍可信）时才写入：读前戳还在窗口内时，读期间同一时间片里的写入可能不改戳，读后才变
#   “老”也不能证明读到的是这个戳的内容。读期间任何提交、换库、侧车变化或恢复意图出现都使本次结果只返回不缓存。
# 函数用途: 对同一投影库的一组查询键返回 {键: 结果}，可证明未变时复用已核读结果，否则走原完整读口。
def read_verified_projection_keys(
    db_path: Path | str,
    keys: Iterable[Hashable],
    read_one: Callable[[Hashable], object],
    *,
    scope: Hashable = (),
) -> dict:
    ordered = list(dict.fromkeys(keys))
    if not ordered:
        return {}
    path_key = str(db_path)
    before = projection_file_stamp(db_path)
    trusted = before is not None and _stamp_trustworthy(before)
    results: dict = {}
    misses: list = []
    if trusted:
        now = time.monotonic()
        with _LOCK:
            for key in ordered:
                entry = _ENTRIES.get((path_key, scope, key))
                if (entry is not None and entry[0] == before
                        and 0.0 <= now - entry[2] < VERIFIED_READ_REUSE_MAX_SECONDS):
                    _ENTRIES.move_to_end((path_key, scope, key))
                    results[key] = entry[1]
                else:
                    misses.append(key)
    else:
        misses = ordered
    if not misses:
        return results
    started = time.monotonic()
    if len(misses) > 1 and os.name == "posix":
        from .sqlite_scope import sqlite_connection_reuse

        # 同批逐键走原读口；Windows 保持原寿命，不让额外持有的句柄拖延替换文件。
        batch = sqlite_connection_reuse()
    else:
        batch = nullcontext()
    with batch:
        fresh = [(key, read_one(key)) for key in misses]
    results.update(fresh)
    if not trusted:
        return results
    after = projection_file_stamp(db_path)
    if after != before or not _stamp_trustworthy(after):
        return results
    with _LOCK:
        for key, value in fresh:
            _ENTRIES[(path_key, scope, key)] = (before, value, started)
            _ENTRIES.move_to_end((path_key, scope, key))
        while len(_ENTRIES) > VERIFIED_READ_CACHE_ENTRIES_COUNT:
            _ENTRIES.popitem(last=False)
    return results


# LLM: 末级不跟随地打开目录，fstat 取身份，再向内核要它此刻的真实路径；不是目录、打不开或平台没有真实路径接口都
#   返回 None（调用方据此不复用）。
# 函数用途: 观测一个目录路径此刻所指目录的 ((dev, ino), 真实路径)。
def _directory_location(path: Path) -> tuple[tuple[int, int], bytes] | None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        real = _directory_real_path(descriptor)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if real is None or not stat.S_ISDIR(info.st_mode):
        return None
    return (info.st_dev, info.st_ino), real


# LLM: 与 Path.expanduser().resolve(strict=False) 同一结果；命中只做 O(1) 观测：输入路径此刻（跟随链接）解析到的目录、
#   缓存的规范路径此刻（末级不跟随）打开的目录都是记录时的同一 (dev, ino)，且内核给出的该目录真实路径与记录时相同
#   （父链任何一级被换成链接、改名或搬走都会改变真实路径）；任一不同、不是目录、不可观测或平台没有真实路径接口都
#   重新解析。不存在的路径不缓存。键是展开后的输入字符串，值不可变；字典读写都在锁内。
#   同一步里再问同一个路径，用这一步已有的回答（与 step_looks.step_real_path 是同一件事、同一个名字）。
# 函数用途: 以 O(1) 观测复用目录路径的规范解析结果，避免每次逐级 lstat。
def resolve_directory_cached(path: Path | str) -> Path:
    raw = Path(path).expanduser()
    return step_looks.once(("real", os.fspath(raw), False), lambda: _resolve_directory(raw))


def _resolve_directory(raw: Path) -> Path:
    if is_real_path(raw):
        return raw
    key = str(raw)
    with _LOCK:
        entry = _RESOLVED.get(key)
    if entry is not None:
        resolved, identity, real = entry
        try:
            target = os.stat(raw)
        except OSError:
            target = None
        if (target is not None and (target.st_dev, target.st_ino) == identity
                and _directory_location(resolved) == (identity, real)):
            with _LOCK:
                if key in _RESOLVED:
                    _RESOLVED.move_to_end(key)
            return resolved
    resolved = raw.resolve(strict=False)
    location = _directory_location(resolved)
    if location is not None:
        with _LOCK:
            _RESOLVED[key] = (resolved, *location)
            _RESOLVED.move_to_end(key)
            while len(_RESOLVED) > RESOLVED_DIRECTORY_CACHE_ENTRIES_COUNT:
                _RESOLVED.popitem(last=False)
    return resolved


def registry_directory_key(root: Path) -> Path:
    """只生成进程内登记键；不缓存路径权限，文件读写仍由各自的原入口核验。"""
    # 相对路径保留 resolve 原语义（尤其不要把字面量 ~ 展开成用户目录）。
    if not root.is_absolute() or os.name == "nt":
        return root.resolve()
    return resolve_directory_cached(root)


# LLM: 只给测试与运维清空进程内两份缓存；不触碰文件系统。
# 函数用途: 清空已核读结果与路径解析缓存。
def clear_verified_read_cache() -> None:
    with _LOCK:
        _ENTRIES.clear()
        _RESOLVED.clear()


__all__ = [
    "RESOLVED_DIRECTORY_CACHE_ENTRIES_COUNT",
    "VERIFIED_READ_CACHE_ENTRIES_COUNT",
    "VERIFIED_READ_REUSE_MAX_SECONDS",
    "clear_verified_read_cache",
    "projection_file_stamp",
    "read_verified_projection_keys",
    "registry_directory_key",
    "resolve_directory_cached",
]
