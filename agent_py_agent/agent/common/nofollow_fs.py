# LLM: 默认读写保持原no-follow链；显式snapshot有限废弃安全替换或零链接copyout，绝不接收0link正文，原FD/元数据/目录/清理硬门保持。
# 模块用途: 统一受管FD读写；规范Home可显式rooted创建私有目录/排他种子，零链接观察仅耗原重读预算，默认链与严格附件能力不降级。
"""LLM: 宿主文件读写固定受信根；文本和二进制共用逐段 no-follow 原语，不能用它代替业务权限。

模块用途: 当模型或 shell 能修改工作区目录时，宿主通过受信根逐段拒绝符号链接地读写内部账本，
避免普通 Path.open/mkdir 跟随被替换的父目录越出工作区。
"""

from __future__ import annotations

import ctypes
import errno
import os
import secrets
import stat
import sys
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
from pathlib import Path

try:
    from ..path_access_policy import directory_real_path
except ImportError:  # pragma: no cover - flat layout in my_agent_plugin_api SDK
    from .path_access_policy import directory_real_path

# dir_fd 是解释器构建能力；受管文件热路径只读取启动时的布尔结果。
_DIR_FD_SUPPORTED = all(function in os.supports_dir_fd for function in (os.open, os.stat, os.mkdir, os.rename, os.unlink))
_O_DIRECTORY = int(os.__dict__.get("O_DIRECTORY", 0))
_O_NOFOLLOW = int(os.__dict__.get("O_NOFOLLOW", 0))
_O_NONBLOCK = int(os.__dict__.get("O_NONBLOCK", 0))
_O_CLOEXEC = int(os.__dict__.get("O_CLOEXEC", 0))
_FCHMOD = os.__dict__.get("fchmod")

# measured: 2026-12-23 count.sh base-8b2cd7dc5 BY FILE has ~20 hot dirs per loaded user + 18 gateway dirs; 20 * 5 users + 28 = 128 entries
# 已核对文件夹句柄表上限（单位：目录条目数）；分页流首次扫描仅记路径名、二次访问才入表，满表不淘汰。
_HELD_DIR_MAX_ENTRIES = 128
# measured: 2026-12-23 count.sh home-hang has 859 files across ~220 folders; 2048 string keys bounds cold scan memory under 160 KiB
# 分页流首次扫描见过的目录路径集合上限（单位：路径条目数），仅存字符串不占文件句柄。
_SEEN_STREAM_DIR_MAX_ENTRIES = 2048
_HeldDirEntry = tuple[int, int, int, bytes | None, dict[str, tuple[tuple[int, int], ...]]]
_HELD_DIRS: dict[str, _HeldDirEntry] = {}
_SEEN_STREAM_DIRS: set[str] = set()


def _can_hold_directories() -> bool:
    return bool(_supports_dir_fd() and _O_DIRECTORY and _O_NOFOLLOW)


def _close_evicted_fd(descriptor: int) -> None:
    try:
        os.close(descriptor)
    except OSError as exc:
        if exc.errno != errno.EBADF:
            raise


def _evict_held_directory(key: str, expected: _HeldDirEntry) -> None:
    if _HELD_DIRS.get(key) is expected:
        popped = _HELD_DIRS.pop(key, None)
        if popped is not None:
            if popped is not expected:
                if _HELD_DIRS.get(key) is None and len(_HELD_DIRS) < _HELD_DIR_MAX_ENTRIES:
                    _HELD_DIRS[key] = popped
                else:
                    _close_evicted_fd(popped[0])
            else:
                _close_evicted_fd(popped[0])


def _acquire_held_directory(key: str) -> int | None:
    entry = _HELD_DIRS.get(key)
    if entry is None:
        return None
    held_fd, dev, ino, real_path, _chains = entry
    try:
        observed = os.stat(key, follow_symlinks=False)
    except OSError:
        _evict_held_directory(key, entry)
        return None
    if not stat.S_ISDIR(observed.st_mode) or (observed.st_dev, observed.st_ino) != (dev, ino):
        _evict_held_directory(key, entry)
        return None
    try:
        dup_fd = os.dup(held_fd)
    except OSError as exc:
        if exc.errno == errno.EBADF:
            _evict_held_directory(key, entry)
            return None
        raise
    try:
        opened = os.fstat(dup_fd)
        if (
            stat.S_ISDIR(opened.st_mode)
            and (opened.st_dev, opened.st_ino) == (dev, ino)
            and (real_path is None or directory_real_path(dup_fd) == real_path)
        ):
            return dup_fd
    except BaseException:
        os.close(dup_fd)
        raise
    os.close(dup_fd)
    _evict_held_directory(key, entry)
    return None


def _remember_held_directory(
    key: str,
    descriptor: int,
    opened: os.stat_result | None = None,
    *,
    chain_root: str | None = None,
    chain_identities: tuple[tuple[int, int], ...] | None = None,
) -> None:
    if key == os.path.sep or not _can_hold_directories():
        return
    info = os.fstat(descriptor) if opened is None else opened
    if not stat.S_ISDIR(info.st_mode):
        return
    dev, ino = int(info.st_dev), int(info.st_ino)
    real_path = directory_real_path(descriptor)
    existing = _HELD_DIRS.get(key)
    if existing is not None and existing[1] == dev and existing[2] == ino and existing[3] == real_path:
        if chain_root is not None and chain_identities is not None and len(existing[4]) < 4:
            existing[4][chain_root] = chain_identities
        return
    if existing is None:
        if key not in _SEEN_STREAM_DIRS:
            if len(_SEEN_STREAM_DIRS) < _SEEN_STREAM_DIR_MAX_ENTRIES:
                _SEEN_STREAM_DIRS.add(key)
            return
        if len(_HELD_DIRS) >= _HELD_DIR_MAX_ENTRIES:
            return
    try:
        held_fd = os.dup(descriptor)
    except OSError as exc:
        if exc.errno not in (errno.EMFILE, errno.ENFILE):
            raise
        return
    chains: dict[str, tuple[tuple[int, int], ...]] = {}
    if chain_root is not None and chain_identities is not None:
        chains[chain_root] = chain_identities
    new_entry: _HeldDirEntry = (held_fd, dev, ino, real_path, chains)
    previous = _HELD_DIRS.get(key)
    if previous is None and len(_HELD_DIRS) >= _HELD_DIR_MAX_ENTRIES:
        os.close(held_fd)
        return
    _HELD_DIRS[key] = new_entry
    if previous is not None and previous is not new_entry:
        _close_evicted_fd(previous[0])


def held_directory_identity(directory: str) -> tuple[int, int] | None:
    entry = _HELD_DIRS.get(directory)
    if entry is None:
        return None
    return entry[1], entry[2]


def sync_held_directory(directory: str) -> bool:
    entry = _HELD_DIRS.get(directory)
    if entry is None:
        return False
    held_fd, dev, ino, real_path, _chains = entry
    try:
        info = os.fstat(held_fd)
    except OSError as exc:
        if exc.errno == errno.EBADF:
            _evict_held_directory(directory, entry)
            return False
        raise
    if (
        not stat.S_ISDIR(info.st_mode)
        or (info.st_dev, info.st_ino) != (dev, ino)
        or (real_path is not None and directory_real_path(held_fd) != real_path)
    ):
        _evict_held_directory(directory, entry)
        return False
    os.fsync(held_fd)
    return True


def open_directory_stream_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
    *,
    require_dir_fd: bool = False,
) -> int:
    _validate_relative_parts(relative_parts, allow_empty=True)
    if require_dir_fd and not _can_hold_directories():
        raise NoFollowPathError("strict no-follow opening is unavailable")
    expanded = Path(root).expanduser()
    root_key = os.path.abspath(os.path.normpath(str(expanded)))
    target_key = os.path.join(root_key, *relative_parts) if relative_parts else root_key
    promote = False
    if _can_hold_directories():
        entry = _HELD_DIRS.get(target_key)
        if entry is not None:
            _held_fd, dev, ino, real_path, _chains = entry
            try:
                stream_fd = os.open(target_key, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
            except OSError:
                _evict_held_directory(target_key, entry)
            else:
                try:
                    opened = os.fstat(stream_fd)
                    if (
                        stat.S_ISDIR(opened.st_mode)
                        and (opened.st_dev, opened.st_ino) == (dev, ino)
                        and (real_path is None or directory_real_path(stream_fd) == real_path)
                    ):
                        return stream_fd
                except BaseException:
                    os.close(stream_fd)
                    raise
                os.close(stream_fd)
                _evict_held_directory(target_key, entry)
        if target_key in _SEEN_STREAM_DIRS:
            promote = True
        elif len(_SEEN_STREAM_DIRS) < _SEEN_STREAM_DIR_MAX_ENTRIES:
            _SEEN_STREAM_DIRS.add(target_key)
    return _open_directory_beneath_impl(
        expanded,
        root_key,
        target_key,
        relative_parts,
        create=False,
        mode=0o700,
        require_dir_fd=require_dir_fd,
        observations=None,
        expected_identities=None,
        remember=promote,
        detach_stream=True,
    )


def _detach_directory_stream(descriptor: int) -> int:
    if not _can_hold_directories():
        return descriptor
    try:
        stream_fd = os.open(".", os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    os.close(descriptor)
    return stream_fd


def open_verified_nofollow_directory(directory: str | Path) -> int:
    target = Path(os.path.abspath(directory))
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    if _supports_dir_fd() and o_dir and o_nofollow:
        flags = os.O_RDONLY | o_dir | o_nofollow | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(target, flags)
        except OSError:
            descriptor = -1
        if descriptor >= 0:
            if directory_real_path(descriptor) == os.fsencode(str(target)):
                _remember_held_directory(str(target), descriptor)
                return descriptor
            os.close(descriptor)
    return open_directory_beneath(Path(target.anchor), target.parts[1:], require_dir_fd=True)

_LAST_APPEND_PRE_STAMP: ContextVar[tuple[int, int, int, int, int] | None] = ContextVar(
    "nofollow_last_append_pre_stamp", default=None,
)


# 仅供同一调用上下文读取实际追加FD的写前观察，不授予路径或内容可信性。
def last_append_pre_stamp() -> tuple[int, int, int, int, int] | None:
    return _LAST_APPEND_PRE_STAMP.get()


# LLM: All structural failures use one typed OS error so callers can fail closed without parsing text.
# 类用途: 表示受管相对路径包含符号链接、非目录组件或打开期间发生身份变化。
class NoFollowPathError(OSError):
    # 瞬态标记要求可信的普通文件换代见证，已脱链旧 inode 不参与读取。
    # 函数用途: 构造受管路径异常并携带结构化瞬态替换标记。
    def __init__(self, message: str = "", *, transient_open_race: bool = False) -> None:
        super().__init__(message)
        self.transient_open_race = bool(transient_open_race)
        self.unlinked_during_open = False


# LLM: 仍是 ValueError 且消息不变（既有调用方按类型/原文匹配）；额外携带上限与实际字节数，供调用方报准确原因。
# 类用途: 表示受管文件超过读者给定的读取上限。
class ManagedFileReadLimitExceeded(ValueError):
    def __init__(self, max_bytes: int, observed_bytes: int) -> None:
        super().__init__("managed file exceeds read limit")
        self.max_bytes = int(max_bytes)
        self.observed_bytes = int(observed_bytes)


# LLM: Append is anchored at an already trusted root; relative parts are fixed application data,
# not model input. Parent creation and the final file open both use dir_fd and O_NOFOLLOW.
# 函数用途: 在可变工作区内安全创建父目录并向宿主管理的文本账本追加一段内容。
def append_text_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
    text: str | bytes,
    *,
    directory_mode: int = 0o700,
    file_mode: int = 0o600,
) -> None:
    _validate_relative_parts(relative_parts)
    payload = text.encode("utf-8") if isinstance(text, str) else text
    if not _supports_dir_fd():
        _append_text_portable(root, relative_parts, payload, directory_mode, file_mode)
        return
    parent_fd = open_directory_beneath(
        root,
        relative_parts[:-1],
        create=True,
        mode=directory_mode,
    )
    descriptor = -1
    try:
        descriptor = _openat_file(
            parent_fd,
            relative_parts[-1],
            os.O_WRONLY | os.O_APPEND | os.O_CREAT,
            file_mode,
        )
        pre_info = os.fstat(descriptor)
        _LAST_APPEND_PRE_STAMP.set(
            (int(pre_info.st_dev), int(pre_info.st_ino), int(pre_info.st_size),
             int(pre_info.st_mtime_ns), int(pre_info.st_ctime_ns))
            if pre_info.st_nlink == 1 else None
        )
        _write_durable_append(descriptor, payload)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent_fd)


def _write_durable_append(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write while appending managed file")
        view = view[written:]
    os.fsync(descriptor)


# LLM: 文本复用同一二进制 no-follow 链；缺失返回 None，路径违规与 UTF-8 损坏显式失败，不缓存未验证内容。
# 函数用途: 从受信根安全读取一个宿主管理的 UTF-8 文本文件。
def read_text_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
) -> str | None:
    content = read_bytes_beneath(root, relative_parts)
    return content.decode("utf-8") if content is not None else None


# LLM: 严格只读打开复用原逐段目录和普通单链接文件校验；调用方拥有返回 fd，权限仍由原业务合同检查。
# 函数用途: 安全打开需要 seek/fstat/分页读取的普通文件，平台能力不足不降级跟随路径。
def open_readonly_file_beneath(
    root: str | Path, relative_parts: tuple[str, ...], *,
    directory_observations: list[tuple[int, int]] | None = None,
) -> int:
    _validate_relative_parts(relative_parts)
    collected: list[tuple[int, int]] = []
    options = {} if directory_observations is None else {"observations": collected}
    parent_fd = open_directory_beneath(root, relative_parts[:-1], require_dir_fd=True, **options)
    try:
        descriptor = _openat_file(parent_fd, relative_parts[-1], os.O_RDONLY, 0o600)
        try:
            if directory_observations is not None:
                directory_observations.extend(collected)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor
    finally:
        os.close(parent_fd)


# LLM: 关闭任一同 inode 描述符会释放本进程对该文件的全部 POSIX 记录锁，SQLite 主库和 -shm 的身份只能这样核对。
#   父目录逐段严格打开、叶子不跟随链接且须为普通单链接文件，与 open_readonly_file_beneath 打开前的条件相同。
# 函数用途: 返回受管普通文件的元数据，不打开这个文件。
def stat_regular_file_beneath(root: str | Path, relative_parts: tuple[str, ...]) -> os.stat_result:
    _validate_relative_parts(relative_parts)
    parent_fd = open_directory_beneath(root, relative_parts[:-1], require_dir_fd=True)
    try:
        return stat_regular_leaf(parent_fd, relative_parts[-1])
    finally:
        os.close(parent_fd)


# 函数用途: 同 stat_regular_file_beneath，用于调用方已经持有并核过的父目录。
def stat_regular_leaf(parent_fd: int, name: str) -> os.stat_result:
    observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    _require_regular_leaf(parent_fd, name, observed)
    return observed


# LLM: 默认0保持原读链；显式snapshot仅strict原parent FD有限重读安全regular替换，硬路径错误不重读，预算仍限制每次实际读取。
# 函数用途: 有界读取宿主管理的普通二进制文件，不跟随链接，也不创建目录。
def read_bytes_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
    *,
    max_bytes: int | None = None,
    require_dir_fd: bool = False,
    snapshot_retries: int = 0,
) -> bytes | None:
    _validate_relative_parts(relative_parts)
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError("managed read limit must be a nonnegative integer")
    if type(snapshot_retries) is not int or not 0 <= snapshot_retries <= 2:
        raise ValueError("managed snapshot retries must be an integer from zero to two")
    if snapshot_retries:
        return _read_snapshot_beneath(root, relative_parts, max_bytes, snapshot_retries)
    if not _supports_dir_fd():
        if require_dir_fd:
            raise NoFollowPathError("strict no-follow reading is unavailable")
        return _read_bytes_portable(root, relative_parts, max_bytes)
    try:
        parent_fd = open_directory_beneath(root, relative_parts[:-1], require_dir_fd=require_dir_fd)
    except FileNotFoundError:
        return None
    descriptor = -1
    try:
        try:
            descriptor = _openat_file(parent_fd, relative_parts[-1], os.O_RDONLY, 0o600)
        except FileNotFoundError:
            return None
        return _read_descriptor(descriptor, max_bytes)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent_fd)


# LLM: 仅显式snapshot实测A/B安全叶替换可生成；循环按真实类型判断，不能解析文案或吞硬路径/权限错误。
# 类用途: 标记本次原目录链内可有限重读的叶身份变化，不授内容权限或写者认证。
class _SnapshotLeafChanged(NoFollowPathError):
    # LLM: reason只取本模块A/B固定分支，cleanup_failed只限制后续重读，不持久化或变成新状态账。
    # 函数用途: 保存本次叶变化及清理是否仍可靠，避免清理失败后继续读。
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason
        self.cleanup_failed = False


# LLM: 只清本次暂存FD且逐个尝试一次；显式本链primary原对象优先，不从调用方外层异常猜，清理失败不得重读/成功。
# 函数用途: 归还snapshot的目录/叶FD，不让次生关闭错误覆盖真实首因。
def _close_snapshot_fds(descriptors, primary=None):
    first = None
    for descriptor in reversed(descriptors):
        try:
            os.close(descriptor)
        except OSError as error:
            if isinstance(primary, _SnapshotLeafChanged):
                primary.cleanup_failed = True
            if first is None:
                first = error
    if primary is None and first is not None:
        raise first


# LLM: 逐prefix复用原strict目录入口；只初次最终parent FD用于叶读，其它FD只是身份观察且立即归还。
#   S4-4/V2-W7：整条链只从根走一次，下一级相对本次刚打开的上一级FD打开（O(深度)），不再每个prefix各从根重走。
# 函数用途: 捕获本次原root和完整父链身份，初始root缺失可空，已经建立绑定后缺失硬拒。
def _snapshot_parent(root, parts):
    return _walk_snapshot_chain(root, parts, None)


# LLM: 验证FD不成为新锚：每次都从原root路径重新起步、逐级相对本次遍历的上一级FD打开并立即比对初始身份；
#   根/中间/parent任何缺失、链接或更换立即硬拒，异常类型与文案同旧逐prefix实现（S4-4，O(深度)）。
# 函数用途: 在尝试前、候选后及返回前核完整原目录链，不能只核旧parent FD仍可用。
def _verify_snapshot_parents(root, parts, bindings):
    descriptor, _identities = _walk_snapshot_chain(root, parts, bindings)
    _close_snapshot_fds([descriptor])


# LLM: 入口门同 open_directory_beneath(require_dir_fd=True)：能力检查、根 lstat/no-follow open/fstat、每级 fstatat 拒链接与
#   非目录后 no-follow open 再比对。每级身份取 opener 打开后那次 fstat 记下的 (dev, ino)（OPT-O2：同一个仍持有的 FD，
#   不再对它重复 fstat）。任何异常只归还本次唯一持有的FD且不覆盖首因。
#   expected 给定时逐级打开后立即比对，第一处失配抛 NoFollowPathError；只有 expected 为空的初次捕获在根缺失时返回 (None, ())。
# 函数用途: 一次遍历 root 到叶的父目录，返回最终父目录FD与逐级 (dev, ino) 身份。
def _walk_snapshot_chain(root, parts, expected):
    if not _supports_dir_fd() or not getattr(os, "O_NOFOLLOW", 0) or not getattr(os, "O_DIRECTORY", 0):
        raise NoFollowPathError("strict no-follow opening is unavailable")
    observed = []
    try:
        descriptor = _open_verified_root(Path(root).expanduser(), observations=observed)
    except FileNotFoundError:
        if expected is None:
            return None, ()
        raise
    identities = []
    try:
        for depth in range(len(parts) if expected is None else len(expected)):
            if depth:
                child = _openat_directory(descriptor, parts[depth - 1], observations=observed)
                parent, descriptor = descriptor, child
                os.close(parent)
            identity = observed[depth]
            if expected is not None and identity != expected[depth]:
                raise NoFollowPathError("managed snapshot directory changed")
            identities.append(identity)
    except BaseException as error:
        _close_snapshot_fds([descriptor], error)
        raise
    return descriptor, tuple(identities)


# LLM: 仅在current为regular0且原类型门已通过时调用；保原A/B身份拒绝、已观察元数据和准确原FD脱链证明，只抛原typed废弃，不能授权任何bytes。
# 函数用途: 将stat copyout时已脱链的整轮样本丢弃；复采原FD，不接受旁名仍附着、多版本或原位变化，fstat异常交原清理链。
def _discard_zero_link_snapshot(before, opened, current, descriptor):
    if opened.st_nlink == 0 and not _same_identity(before, opened):
        raise NoFollowPathError("managed snapshot detached identity is unknown")
    if not _same_identity(before, opened) and not _same_identity(opened, current):
        raise NoFollowPathError("managed snapshot leaf changed again")
    fields = ("st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
    if _same_identity(before, opened):
        stable_fields = fields if opened.st_nlink == 1 else fields[:-1]
        if any(getattr(before, field) != getattr(opened, field) for field in stable_fields):
            raise NoFollowPathError("managed snapshot same-inode content changed")
    if _same_identity(opened, current):
        if any(getattr(opened, field) != getattr(current, field) for field in fields[:-1]):
            raise NoFollowPathError("managed snapshot same-inode content changed")
    fresh = os.fstat(descriptor)
    if (not stat.S_ISREG(fresh.st_mode) or fresh.st_nlink != 0 or not _same_identity(opened, fresh)
            or any(getattr(opened, field) != getattr(fresh, field) for field in fields[:-1])):
        raise NoFollowPathError("managed snapshot current leaf differs")
    raise _SnapshotLeafChanged("regular_leaf_detached")


# LLM: current1保原A/B语义；current0仅经原危险门及准确原FD核验废弃整轮，附着阶段四字段漂移仍硬拒；同步snapshot回归。
# 函数用途: 核同一parent内before/FD/current，有限丢弃已脱链观察，不把零链接正文、原位改动或旁名旧FD当安全版本。
def _snapshot_leaf_identity(parent_fd, name, before, opened, descriptor):
    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if (not stat.S_ISREG(current.st_mode) or current.st_nlink not in (0, 1)
            or not stat.S_ISREG(opened.st_mode) or opened.st_nlink not in (0, 1)):
        raise NoFollowPathError("managed snapshot leaf is not regular single-link")
    if current.st_nlink == 0:
        _discard_zero_link_snapshot(before, opened, current, descriptor)
    if opened.st_nlink == 0:
        if _same_identity(before, opened) and not _same_identity(before, current):
            raise _SnapshotLeafChanged("regular_leaf_detached")
        raise NoFollowPathError("managed snapshot detached identity is unknown")
    if not _same_identity(before, opened):
        if _same_identity(opened, current):
            raise _SnapshotLeafChanged("regular_leaf_replaced")
        raise NoFollowPathError("managed snapshot leaf changed again")
    fields = ("st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
    if any(getattr(before, field) != getattr(opened, field) for field in fields):
        raise NoFollowPathError("managed snapshot same-inode content changed")
    if not _same_identity(opened, current):
        fresh = os.fstat(descriptor)
        if (stat.S_ISREG(fresh.st_mode) and fresh.st_nlink == 0 and _same_identity(opened, fresh)
                and all(getattr(opened, field) == getattr(fresh, field) for field in fields[:-1])):
            raise _SnapshotLeafChanged("regular_leaf_detached")
        raise NoFollowPathError("managed snapshot current leaf differs")
    if any(getattr(opened, field) != getattr(current, field) for field in fields):
        raise NoFollowPathError("managed snapshot same-inode content changed")


# LLM: 初始regular0在open前丢弃，读前后0link均不授bytes；同一原FD有界读/复采及清理保持，初次缺叶可None，重读后missing硬拒。
# 函数用途: 尝试取得完整单链接版本；零链接copyout只耗既有预算，未打开时不读正文，已打开的所有出口归还原叶FD。
def _read_snapshot_leaf(parent_fd, name, max_bytes, allow_missing, *, observation=None, read_content=True, tail=False):
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise
    if not stat.S_ISREG(before.st_mode) or before.st_nlink not in (0, 1):
        raise NoFollowPathError("managed snapshot leaf is not regular single-link")
    if before.st_nlink == 0:
        raise _SnapshotLeafChanged("regular_leaf_detached")
    if not read_content:
        # 只要身份时不打开文件：它可能是本进程连着的 SQLite 库，关闭描述符会放掉库上的全部记录锁。
        observation.append((before, before.st_ctime_ns))
        return b""
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(name, flags, 0o600, dir_fd=parent_fd)
    try:
        _snapshot_leaf_identity(parent_fd, name, before, os.fstat(descriptor), descriptor)
        generation_before = file_descriptor_change_ns(descriptor, os.fstat(descriptor)) if observation is not None else None
        content = _read_tail_descriptor(descriptor, max_bytes) if tail else _read_descriptor(descriptor, max_bytes)
        observed = os.fstat(descriptor)
        _snapshot_leaf_identity(parent_fd, name, before, observed, descriptor)
        if observation is not None:
            generation_after = file_descriptor_change_ns(descriptor, observed)
            if generation_before != generation_after:
                raise NoFollowPathError("managed snapshot file generation changed")
            observation.append((observed, generation_after))
    except BaseException as error:
        _close_snapshot_fds([descriptor], error)
        raise
    _close_snapshot_fds([descriptor])
    return content


# LLM: opt-in强制原strict能力且总尝试<=3；只捕原typed的A/B或零链接废弃，硬错/清理优先，原parent FD与父链不刷新，无sleep/portable或重捕授权。
# 函数用途: 有限重读原子替换窗口，同时保原目录链、预算、None语义及首异常，失败仍交上层保守拒绝。
def _read_snapshot_beneath(root, parts, max_bytes, retries):
    parent_fd, bindings = _snapshot_parent(root, parts)
    if parent_fd is None:
        return None
    try:
        for attempt in range(retries + 1):
            try:
                content = _read_snapshot_leaf(parent_fd, parts[-1], max_bytes, attempt == 0)
            except _SnapshotLeafChanged as error:
                if error.cleanup_failed:
                    raise
                _verify_snapshot_parents(root, parts, bindings)
                if attempt == retries:
                    raise
                continue
            _verify_snapshot_parents(root, parts, bindings)
            break
    except BaseException as error:
        _close_snapshot_fds([parent_fd], error)
        raise
    _close_snapshot_fds([parent_fd])
    return content


@dataclass(frozen=True)
class BinaryFileSnapshot:
    """正文和首末核验通过的同一FD身份；父链身份不来自调用方的路径猜测。"""
    content: bytes
    stat: os.stat_result
    parents: tuple
    changed_ns: int | None


def read_bytes_snapshot_beneath(root, relative_parts, *, max_bytes, require_dir_fd=False):
    """保留原字节口，额外为显式来源续点返回同一读取FD身份；没有重试或写入。"""
    return _binary_file_snapshot(root, relative_parts, max_bytes, require_dir_fd, True)


def read_tail_snapshot_beneath(root, relative_parts, *, max_bytes, require_dir_fd=False):
    """同一原生身份快照只读固定尾窗；严格模式仍要求dir_fd，绝不读取完整历史。"""
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("managed tail limit must be a nonnegative integer")
    return _binary_file_snapshot(root, relative_parts, max_bytes, require_dir_fd, True, tail=True)


def inspect_file_snapshot_beneath(root, relative_parts, *, require_dir_fd=False):
    """核普通文件和父链的身份，不读正文，也不打开这个文件；只有 Windows 的变更时间仍取自句柄。"""
    return _binary_file_snapshot(root, relative_parts, None, require_dir_fd, False)


def _binary_file_snapshot(root, parts, max_bytes, require_dir_fd, read_content, *, tail=False):
    _validate_relative_parts(parts)
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError("managed read limit must be a nonnegative integer")
    if not _supports_dir_fd():
        if require_dir_fd:
            raise NoFollowPathError("strict no-follow reading is unavailable")
        return _portable_binary_snapshot(root, parts, max_bytes, read_content, tail=tail)
    parent_fd, bindings = _snapshot_parent(root, parts)
    if parent_fd is None:
        return None
    observed = []
    try:
        content = _read_snapshot_leaf(parent_fd, parts[-1], max_bytes, True,
                                      observation=observed, read_content=read_content, tail=tail)
        _verify_snapshot_parents(root, parts, bindings)
    except BaseException as error:
        _close_snapshot_fds([parent_fd], error)
        raise
    _close_snapshot_fds([parent_fd])
    return BinaryFileSnapshot(content, observed[0][0], tuple(bindings), observed[0][1]) if observed else None


def _portable_snapshot_parents(root, parts):
    return tuple((info.st_dev, info.st_ino) for info in
                 (_portable_directory(root, parts[:length], create=False).lstat() for length in range(len(parts))))


def _snapshot_stat_fields_match(left, right, *, cross_windows=False):
    fields = ("st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns")
    if not cross_windows:
        fields += ("st_ctime_ns",)
    if any(getattr(left, field) != getattr(right, field) for field in fields):
        return False
    # Windows 3.12 的路径ctime是创建时间，FD ctime却可能是ChangeTime；创建身份另比同名字段。
    return not cross_windows or not all(hasattr(value, "st_birthtime_ns") for value in (left, right)) or (
        left.st_birthtime_ns == right.st_birthtime_ns)


def _portable_snapshot_identity(target, before, opened, before_changed, opened_changed):
    current, current_changed = file_identity_snapshot(target)
    if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
            or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
            or not _snapshot_stat_fields_match(before, opened)
            or not _snapshot_stat_fields_match(current, opened)
            or before_changed is None or before_changed != opened_changed
            or current_changed != opened_changed):
        raise NoFollowPathError("managed snapshot source changed")


def file_identity_snapshot(path):
    """只读叶身份，不授父链权限；Windows以真实句柄元数据避免混比路径与FD的ctime语义。"""
    if os.name != "nt":
        info = Path(path).lstat()
        return info, info.st_ctime_ns
    return _windows_file_identity_snapshot(Path(path))


def _windows_file_identity_snapshot(target):
    before = target.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise NoFollowPathError("managed snapshot leaf is not regular single-link")
    descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        opened = os.fstat(descriptor)
        changed_before = file_descriptor_change_ns(descriptor, opened)
        observed = os.fstat(descriptor)
        changed_after = file_descriptor_change_ns(descriptor, observed)
        current = target.lstat()
        if (not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1
                or not _snapshot_stat_fields_match(before, current)
                or not _snapshot_stat_fields_match(before, opened, cross_windows=True)
                or not _snapshot_stat_fields_match(current, observed, cross_windows=True)
                or not _snapshot_stat_fields_match(opened, observed)
                or changed_before is None or changed_before != changed_after):
            raise NoFollowPathError("managed snapshot source changed")
    except BaseException as error:
        _close_snapshot_fds([descriptor], error)
        raise
    _close_snapshot_fds([descriptor])
    return observed, changed_after


class _WindowsChangeQueryBasicInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_int64) for name in
                ("creation", "access", "write", "change")] + [("attributes", wintypes.DWORD)]


@lru_cache(maxsize=1)
def _windows_change_query():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    query.restype = wintypes.BOOL
    return query, _WindowsChangeQueryBasicInfo


def file_descriptor_change_ns(descriptor, info):
    """Windows的st_ctime可能仍是创建时间，实际变更代次只取同一FD的FILE_BASIC_INFO。"""
    if os.name != "nt":
        return info.st_ctime_ns
    import msvcrt

    try:
        query, basic_info = _windows_change_query()
        value = basic_info()
        success = query(msvcrt.get_osfhandle(descriptor), 0, ctypes.byref(value), ctypes.sizeof(value))
    except OSError:
        return None
    # Win32 FILETIME为1601起100ns；无法读取不是可缓存的旧内容证明。
    return (value.change - 116444736000000000) * 100 if success and value.change > 0 else None


def _portable_binary_snapshot(root, parts, max_bytes, read_content, *, tail=False):
    try:
        parents = _portable_snapshot_parents(root, parts)
        target = _portable_path(root, parts, create=False)
        before, before_changed = file_identity_snapshot(target)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise NoFollowPathError("managed snapshot leaf is not regular single-link")
    descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(descriptor)
        changed_before = file_descriptor_change_ns(descriptor, opened)
        _portable_snapshot_identity(target, before, opened, before_changed, changed_before)
        content = b""
        if read_content:
            content = _read_tail_descriptor(descriptor, max_bytes) if tail else _read_descriptor(descriptor, max_bytes)
        observed = os.fstat(descriptor)
        changed_after = file_descriptor_change_ns(descriptor, observed)
        _portable_snapshot_identity(target, before, observed, before_changed, changed_after)
        if changed_before != changed_after:
            raise NoFollowPathError("managed snapshot file generation changed")
        if parents != _portable_snapshot_parents(root, parts):
            raise NoFollowPathError("managed snapshot parent changed")
    except BaseException as error:
        _close_snapshot_fds([descriptor], error)
        raise
    _close_snapshot_fds([descriptor])
    return BinaryFileSnapshot(content, observed, parents, changed_after)


# LLM: Validation probes may ask only whether a bounded regular file exists. Symlinks, hardlinks,
# directories, traversal and unreadable components all return False without exposing host details.
# 函数用途: 安全判断受信根内一条相对路径是否是单链接普通文件。
def regular_file_exists_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
) -> bool:
    try:
        _validate_relative_parts(relative_parts)
        if not _supports_dir_fd():
            target = _portable_path(root, relative_parts, create=False)
            if target.is_symlink() or not target.is_file():
                return False
            return int(target.stat().st_nlink) == 1
        if _can_hold_directories():
            root_key = os.path.abspath(os.path.normpath(str(Path(root).expanduser())))
            parent_key = os.path.join(root_key, *relative_parts[:-1]) if len(relative_parts) > 1 else root_key
            if parent_key in _HELD_DIRS:
                leaf_info = os.stat(os.path.join(parent_key, relative_parts[-1]), follow_symlinks=False)
                if not stat.S_ISREG(leaf_info.st_mode) or int(leaf_info.st_nlink) != 1:
                    return False
        parent_fd = open_directory_beneath(root, relative_parts[:-1])
        try:
            stat_regular_leaf(parent_fd, relative_parts[-1])
            return True
        finally:
            os.close(parent_fd)
    except (FileNotFoundError, NoFollowPathError, OSError, ValueError):  # absent: missing, non-regular, or invalid path means no regular file exists
        return False


# LLM: 文本状态文件与二进制共用同目录原子替换；替换后异常不证明未提交，调用方须按自己的提交标识读回。
#   durable 默认 True（文件与父目录都刷盘）；False 只给非权威投影，原 no-follow 链与原子替换不变。
# 函数用途: 在受信根内原子写入一个 UTF-8 状态文件，默认把文件和父目录都刷盘。
def write_text_atomic_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
    text: str,
    *,
    directory_mode: int = 0o700,
    file_mode: int = 0o600,
    durable: bool = True,
) -> None:
    write_bytes_atomic_beneath(
        root,
        relative_parts,
        text.encode("utf-8"),
        directory_mode=directory_mode,
        file_mode=file_mode,
        durable=durable,
    )


# LLM: 候选文件先以私有权限完整写入并刷盘，再同目录替换；本函数不拥有领域锁或跨文件事务。
#   durable=False 只省去文件与父目录 fsync：读者仍只见旧或新完整内容，断电后可能回旧版或不可解析，调用方须当缺失处理。
# 函数用途: 安全原子保存宿主二进制文件；POSIX 默认刷父目录，portable 分支不承诺相同的目录耐久性。
def write_bytes_atomic_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
    payload: bytes,
    *,
    directory_mode: int = 0o700,
    file_mode: int = 0o600,
    durable: bool = True,
) -> None:
    write_chunks_atomic_beneath(
        root, relative_parts, (payload,), directory_mode=directory_mode, file_mode=file_mode, durable=durable,
    )


def write_chunks_atomic_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
    chunks: Iterable[bytes],
    *,
    directory_mode: int = 0o700,
    file_mode: int = 0o600,
    durable: bool = True,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """同目录流式生成私有文件，落盘后、替换前可复核调用方的原数据代次。"""
    _validate_relative_parts(relative_parts)
    if not _supports_dir_fd():
        _write_chunks_portable(root, relative_parts, chunks, file_mode, durable, before_replace)
        return
    parent_fd = open_directory_beneath(
        root,
        relative_parts[:-1],
        create=True,
        mode=directory_mode,
    )
    temporary_name = f".{relative_parts[-1]}.tmp-{secrets.token_hex(16)}"
    descriptor = -1
    try:
        descriptor = _openat_file(
            parent_fd,
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            file_mode,
        )
        for chunk in chunks:
            view = memoryview(chunk)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("short write while replacing managed file")
                view = view[written:]
        if durable:
            os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        _reject_unsafe_existing_leaf(parent_fd, relative_parts[-1])
        if before_replace is not None:
            before_replace()
        os.rename(
            temporary_name,
            relative_parts[-1],
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )
        if durable:
            os.fsync(parent_fd)
    finally:
        # 清理本身也会失败（如超长临时名再报 ENAMETOOLONG）；父目录描述符必须无条件关闭。
        try:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(temporary_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        finally:
            os.close(parent_fd)


# LLM: 私有写/私有锁共用的锚点规则（pdp 2026-10-04，3a 裁定）：最近的已存在祖先本身是符号链接时
#   （用户工作区/项目目录常指到外置盘），允许跟随一次到它的真实目录，再从那里往下新建缺失段——
#   它已存在，权限照旧一位不动；新建段仍逐段 no-follow（段内再出现符号链接一律拒绝）。
#   目标不是目录（断链、指向文件）时保持 fail-closed，不让私有写落到不可预期的位置。
# 函数用途: 把“最近已存在的符号链接锚点”解析成真实目录；非链接原样返回，目标不可用抛 NoFollowPathError。
def resolve_existing_symlink_anchor(anchor: str | Path) -> Path:
    anchor_path = Path(anchor)
    if not anchor_path.is_symlink():
        return anchor_path
    resolved = Path(os.path.realpath(anchor_path))
    if not resolved.is_dir():
        raise NoFollowPathError("managed symlink anchor target is not a directory")
    return resolved


# LLM: 私有写/私有锁共用的“最近已存在祖先”拆分（pbfix 2026-10-04：原来 6 处各抄一遍同样的循环）：
#   从路径向上找到第一个存在（或为符号链接）的段，返回它和其余缺失段；调用方决定新建还是拒绝。
# 函数用途: 把路径拆成“已存在的最近祖先 + 其余缺失段（相对该祖先，按路径顺序）”。
def split_existing_anchor(path: str | Path) -> tuple[Path, tuple[str, ...]]:
    anchor = Path(path)
    parts: tuple[str, ...] = ()
    while True:
        try:
            os.lstat(anchor)
            break
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            parent = anchor.parent
            if parent == anchor:
                break
            parts = (anchor.name, *parts)
            anchor = parent
    return anchor, parts


# LLM: 私有写与私有锁统一的“确保目录存在”（原 json_io._ensure_private_dir 公开版，pbfix）：缺失段经
#   no-follow 原语逐段按 0700 新建——中间各级同样是 0700（mkdir(parents=True, mode=0o700) 只保证最后一级）；
#   已存在的目录一律不动；最近已存在祖先是有效符号链接时跟随一次，断链/指向文件保持拒绝。Python 不支持 dir_fd 的平台
#   （Windows：os.open 打不开目录）与本模块其它原语一样走 _portable_directory（逐级 lstat，拒绝链接与非目录），不再
#   打开目录描述符（CI 修复，2026-10-07：Windows 上子代理建任务目录全部 PermissionError）。
# LLM: canonical_root仅由规范Home初始化显式传入；此分支从原根逐段no-follow，不接受内部链接；默认锚点规则不变。
# 函数用途: 缺失目录按0700逐级新建，既有权限不动；显式规范根时拒绝受管子目录链接。
def ensure_private_dir(directory: str | Path, *, canonical_root: str | Path | None = None) -> None:
    if canonical_root is not None:
        root = Path(os.path.abspath(canonical_root))
        parts = Path(os.path.abspath(directory)).relative_to(root).parts
        if not _supports_dir_fd():
            _portable_directory(root, parts, create=True)
        else:
            os.close(open_directory_beneath(root, parts, create=True))
        return
    anchor, parts = split_existing_anchor(Path(os.path.abspath(directory)))
    if not parts:
        return
    root = resolve_existing_symlink_anchor(anchor)
    if not _supports_dir_fd():
        _portable_directory(root, parts, create=True)
        return
    os.close(open_directory_beneath(root, parts, create=True))


# LLM: ensure_private_dir 按约定不改已存在目录；存量目录若按旧 umask 建成 0755，只读投影门（要求 0700）会永久拒读。
#   本函数只供写端显式调用：叶目录逐段 no-follow 打开（父锚点是有效符号链接时与 ensure_private_dir 一样跟随一次），
#   只对属于本人的普通目录 fchmod 收紧、绝不放松；属主不符抛 PermissionError 交调用方决定降级。
#   Windows 的 POSIX 组/其他位不表达 ACL，与 open_private_lock_beneath_tightened 一样直接跳过。
# 函数用途: 把已存在的私有目录收紧到 0700，返回收紧前的权限位；已私有或平台不适用时返回 None。
def tighten_private_dir(directory: str | Path, *, canonical_root: str | Path | None = None) -> int | None:
    if os.name == "nt" or not hasattr(os, "fchmod"):
        return None
    target = Path(os.path.abspath(directory))
    supports_dir_fd = _supports_dir_fd()
    if canonical_root is not None:
        root = Path(os.path.abspath(canonical_root))
        try:
            parts = target.relative_to(root).parts
        except ValueError as exc:
            raise NoFollowPathError("managed directory escapes canonical root") from exc
        if supports_dir_fd:
            descriptor = open_directory_beneath(root, parts)
        else:
            checked = _portable_directory(root, parts, create=False)
            descriptor = _open_portable_directory_leaf(checked)
    elif supports_dir_fd:
        descriptor = open_directory_beneath(resolve_existing_symlink_anchor(target.parent), (target.name,))
    else:
        descriptor = _open_portable_directory_leaf(target)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.geteuid():
            raise PermissionError("private directory belongs to another identity")
        mode = stat.S_IMODE(metadata.st_mode)
        if not mode & 0o077:
            return None
        os.fchmod(descriptor, 0o700)
        return mode
    finally:
        os.close(descriptor)


# LLM: 缺 dir_fd 的 POSIX 平台仍拒绝链接叶，并用 lstat/fstat 身份核对打开窗口；父链竞态强度与其它 portable 分支相同。
# 函数用途: 以 no-follow 方式打开一个已存在的普通目录并返回描述符。
def _open_portable_directory_leaf(target: Path) -> int:
    before = target.lstat()
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise NoFollowPathError("managed directory is a link or not a directory")
    descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not _same_identity(before, os.fstat(descriptor)):
            raise NoFollowPathError("managed directory changed during open")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


# LLM: 只供宿主规范种子创建；沿已开parent FD排他新建0600普通单链接叶，已有普通文件不打开不覆盖，危险叶拒绝。
#   portable沿原目录校验但不承诺POSIX父链竞态强度；FileExistsError绝不回退打开已有文件，不取得锁或写锁账。
# 函数用途: 返回一个刚创建的私有文件描述符，由调用方写内容并关闭；并发创建者已成功则原样抛已存在。
def create_private_file_beneath(root: str | Path, relative_parts: tuple[str, ...]) -> int:
    _validate_relative_parts(relative_parts)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if not _supports_dir_fd():
        target = _portable_path(root, relative_parts, create=True)
        try:
            metadata = target.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise NoFollowPathError("managed seed is not a regular single-link file")
        return os.open(target, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    parent_fd = open_directory_beneath(root, relative_parts[:-1], create=True)
    try:
        return _openat_file(parent_fd, relative_parts[-1], flags, 0o600)
    finally:
        os.close(parent_fd)


# LLM: 永久锁仅允许单链接普通文件；先排他创建，已存在再打开，避免并发非排他创建的歧义；调用方关闭 fd。
#   锁只动自己新建的东西：缺失目录经 no-follow 原语按 0700 建（mkdir 的 mode 不受 umask 放宽），锁文件 0600；
#   已存在的目录——不管是宿主其它模块建的还是 owner 维护的符号链接布局——一律不改权限。同机他用户抢锁要先能
#   打开 0600 的锁文件，目录权限不是防线；收紧已存在目录会破坏上下文快照“链接所在级和下级目录不动”的口径。
#   锚点本身是符号链接时允许跟随一次（见 resolve_existing_symlink_anchor，与私有写同一规则）。
#   exclusive=True 时走"先到先得"语义：已存在就抛 FileExistsError（不打开、不改权限），给把锁文件当互斥体的
#   调用方（gateway scoped lock）；默认 False 保持原 flock 语义（已存在则打开复用同一 inode）。
# 函数用途: 安全创建私有锁目录并打开不截断的锁文件，避免目录预检后再次按路径跟随链接。
def open_private_lock_beneath(root: str | Path, relative_parts: tuple[str, ...], *, exclusive: bool = False) -> int:
    _validate_relative_parts(relative_parts)
    root = resolve_existing_symlink_anchor(root)
    if not _supports_dir_fd():
        return _open_private_lock_portable(root, relative_parts, exclusive=exclusive)
    parent_fd = open_directory_beneath(root, relative_parts[:-1], create=True)
    try:
        return _open_lock_leaf(parent_fd, relative_parts[-1], exclusive=exclusive)
    finally:
        os.close(parent_fd)


# 非排他锁叶子在打开窗口内被维护脱链或被并发写者换代时的有界重开次数；数据文件不走这条重试。
_LOCK_LEAF_RACE_RETRY_COUNT = 5


# LLM: 排他模式排他创建永远是第一步（原子先到先得），不触碰已存在的文件（不打开、不改权限），把"已存在"如实抛给
#   调用方当互斥信号。非排他模式锁多为复用：先按同一 no-follow/单链接/前后身份校验打开已存在的锁，仅 ENOENT 时排他
#   创建，创建撞上并发新建（EEXIST）再打开一次复用同一 inode；不再为每次复用先失败一次排他创建。
# LLM: 空锁旁件可被维护在写者持锁前脱链（借锁核戳后 unlink）。非排他打开撞上"锁叶子已消失/已被新锁换代"时
#   按同一流程有界重开；符号链接、硬链接、非普通文件等篡改证据仍原样拒绝。取得的描述符照旧由调用方加锁后核身份。
# 函数用途: 在父目录 fd 下创建（或按模式打开）私有锁叶子，返回描述符。
def _open_lock_leaf(parent_fd: int, name: str, *, exclusive: bool) -> int:
    if exclusive:
        return _openat_file(parent_fd, name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    attempts = 0
    while True:
        attempts += 1
        try:
            return _open_or_create_lock_leaf(parent_fd, name)
        except (NoFollowPathError, FileNotFoundError) as error:
            # 只有 *.lock 旁件重试；借同一原语私有创建/打开的数据文件（SQLite 库、账本）保持原拒绝。
            if (not name.endswith(".lock") or attempts >= _LOCK_LEAF_RACE_RETRY_COUNT
                    or not _lock_leaf_vanished(error, parent_fd, name)):
                raise


# 函数用途: 复用已存在的锁叶子，缺失时排他创建，撞上并发新建再打开同一 inode。
def _open_or_create_lock_leaf(parent_fd: int, name: str) -> int:
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:  # absent: no lock leaf yet, so it is created exclusively below
        before = None
    if before is not None:
        return _openat_file(parent_fd, name, os.O_RDWR, 0o600, observed=before)
    try:
        return _openat_file(parent_fd, name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, missing_verified=True)
    except FileExistsError:
        return _openat_file(parent_fd, name, os.O_RDWR, 0o600)


# LLM: 只认良性竞态：_openat_file 给出的换代/打开期脱链标记；或失败后锁名当前不存在，或当前已是另一写者新建的
#   单链接普通锁（刚建或刚开的锁被脱链/换代）。当前仍是链接、非普通文件或多链接，按篡改证据原样拒绝。
# 函数用途: 判断锁叶子打开失败是否只是锁在打开窗口内被脱链或换代。
def _lock_leaf_vanished(error: OSError, parent_fd: int, name: str) -> bool:
    if isinstance(error, NoFollowPathError) and (error.transient_open_race or error.unlinked_during_open):
        return True
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:  # absent: the lock name is gone, so the leaf vanished in the open window
        return True
    except OSError:
        raise error from None  # 当前锁名核不了：原拒绝照旧上抛（与改前同一异常），不当作“未换代”的答案
    return stat.S_ISREG(current.st_mode) and int(current.st_nlink) == 1


# LLM: 存量锁可能是在本修复之前按 umask 建的 0644；打开分支不重建 inode，故必须显式收紧，
#   否则那批世界可读的锁会一直留着。fchmod 只要求属主、不要求持锁，对正被别人 flock 的锁也安全。
#   只收紧不放松（已比 0600 更严就不动），chmod 失败只放弃收紧，不让拿锁失败。只动锁文件本身；
#   目录权限由 open_private_lock_beneath 负责（新建 0700、已存在的目录一律不动）。
# 函数用途: 打开一把私有锁并把已存在锁文件的权限收紧到仅本人可读写，返回可 flock 的描述符。
def open_private_lock_beneath_tightened(root: str | Path, relative_parts: tuple[str, ...]) -> int:
    descriptor = open_private_lock_beneath(root, relative_parts)
    try:
        # Windows 3.13+虽有fchmod，但不清除POSIX组/其他用户位；该平台不按这些位收紧。
        # POSIX有fchmod时仍把存量0644锁收紧到0600，缺能力时跳过自愈。
        if os.name != "nt" and hasattr(os, "fchmod") and stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o077:
            os.fchmod(descriptor, 0o600)
    except OSError:
        pass
    return descriptor


def _tighten_lock_descriptor(descriptor: int) -> None:
    try:
        if os.name != "nt" and _FCHMOD is not None and stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o077:
            _FCHMOD(descriptor, 0o600)
    except OSError:  # keep: lock acquisition stays valid if tightening existing mode is denied
        pass


def open_verified_lock_leaf_tightened(lock_path: str | Path) -> tuple[int, bytes | None]:
    if _can_hold_directories():
        target_str = os.path.abspath(os.fspath(lock_path))
        parent_str, leaf_name = os.path.split(target_str)
        entry = _HELD_DIRS.get(parent_str)
        if entry is not None and entry[3] is not None:
            held_fd, dev, ino, real_path, _chains = entry
            dup_fd = -1
            try:
                dup_fd = os.dup(held_fd)
            except OSError as exc:
                if exc.errno == errno.EBADF:
                    _evict_held_directory(parent_str, entry)
                else:
                    raise
            if dup_fd >= 0:
                try:
                    opened = os.fstat(dup_fd)
                    if (
                        stat.S_ISDIR(opened.st_mode)
                        and opened.st_nlink > 0
                        and (opened.st_dev, opened.st_ino) == (dev, ino)
                        and directory_real_path(dup_fd) == real_path
                    ):
                        descriptor = _open_lock_leaf(dup_fd, leaf_name, exclusive=False)
                        _tighten_lock_descriptor(descriptor)
                        return descriptor, directory_real_path(descriptor)
                except FileNotFoundError:  # absent: parent vanished; evict and fall through to full open
                    pass
                finally:
                    os.close(dup_fd)
                _evict_held_directory(parent_str, entry)
        elif parent_str and parent_str != os.path.sep:
            dir_flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
            try:
                parent_fd = os.open(parent_str, dir_flags)
            except OSError:  # absent: missing parent or symlink anchor falls back to standard lock opener
                parent_fd = -1
            if parent_fd >= 0:
                try:
                    if directory_real_path(parent_fd) == os.fsencode(parent_str):
                        _remember_held_directory(parent_str, parent_fd)
                    descriptor = _open_lock_leaf(parent_fd, leaf_name, exclusive=False)
                    _tighten_lock_descriptor(descriptor)
                    return descriptor, directory_real_path(descriptor)
                finally:
                    os.close(parent_fd)
    descriptor = open_private_lock_at_path_tightened(lock_path)
    return descriptor, directory_real_path(descriptor)


def open_private_lock_at_path_tightened(lock_path: str | Path) -> int:
    target = Path(os.path.abspath(lock_path))
    parent = target.parent
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    if _supports_dir_fd() and o_dir and o_nofollow:
        dir_flags = os.O_RDONLY | o_dir | o_nofollow | getattr(os, "O_CLOEXEC", 0)
        try:
            parent_fd = os.open(parent, dir_flags)
        except OSError:
            parent_fd = -1
        if parent_fd >= 0:
            try:
                parent_str = str(parent)
                if directory_real_path(parent_fd) == os.fsencode(parent_str):
                    _remember_held_directory(parent_str, parent_fd)
                descriptor = _open_lock_leaf(parent_fd, target.name, exclusive=False)
                try:
                    if os.name != "nt" and hasattr(os, "fchmod") and stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o077:
                        os.fchmod(descriptor, 0o600)
                except OSError:
                    pass
                return descriptor
            finally:
                os.close(parent_fd)
    anchor, missing = split_existing_anchor(parent)
    return open_private_lock_beneath_tightened(anchor, (*missing, target.name))


# LLM: 缺少 dir_fd 时仍检查父链、锁叶子与打开后身份；无法承诺 POSIX 的目录替换竞态强度。
#   exclusive=True 时不落进"已存在就打开"分支：把 FileExistsError 原样抛给调用方当互斥信号。
# 函数用途: 在 portable 平台打开永久锁，拒绝已有链接或特殊文件，不截断原锁。
def _open_private_lock_portable(root: str | Path, parts: tuple[str, ...], *, exclusive: bool = False) -> int:
    target = _portable_path(root, parts, create=True)
    try:
        before = target.lstat()
    except FileNotFoundError:
        before = None
    if before is not None and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1):
        raise NoFollowPathError("managed lock is not a regular file")
    if exclusive and before is not None:
        raise FileExistsError(str(target))
    # Windows 的 os.open 默认文本模式；压缩账本封尾经此描述符按字节偏移读写，必须二进制打开。
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(target, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        descriptor = os.open(target, flags, 0o600)
    try:
        after = os.fstat(descriptor)
        if (
            not stat.S_ISREG(after.st_mode)
            or after.st_nlink != 1
            or (before is not None and not _same_identity(before, after))
        ):
            raise NoFollowPathError("managed lock changed during open")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


# LLM: Managed cleanup unlinks regular leaves only and never follows an attacker-controlled link.
# 函数用途: 从受信根安全删除一个普通状态文件；文件不存在时视为已经清理。
def unlink_file_beneath(root: str | Path, relative_parts: tuple[str, ...]) -> None:
    _validate_relative_parts(relative_parts)
    if not _supports_dir_fd():
        target = _portable_path(root, relative_parts, create=False)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise NoFollowPathError("managed file is not regular")
        target.unlink(missing_ok=True)
        return
    try:
        parent_fd = open_directory_beneath(root, relative_parts[:-1])
    except FileNotFoundError:
        return
    try:
        try:
            metadata = os.stat(
                relative_parts[-1],
                dir_fd=parent_fd,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            return
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise NoFollowPathError("managed file is not regular")
        os.unlink(relative_parts[-1], dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


# LLM: Recovery discovers operation directories through an already verified directory descriptor;
# returned names are data only and every later read validates them again as one path component.
# 函数用途: 安全列出直接子项。limit 只取遍历时遇到的前几项并在样本内排序，目录缺失返回空列表。
def list_names_beneath(root: str | Path, relative_parts: tuple[str, ...], *, limit: int | None = None) -> list[str]:
    _validate_relative_parts(relative_parts, allow_empty=True)
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError("managed directory entry limit must be a nonnegative integer")

    def names(directory):
        with os.scandir(directory) as entries:
            return sorted(entry.name for entry in islice(entries, limit))

    if not _supports_dir_fd():
        try:
            base = _portable_directory(root, relative_parts, create=False)
        except FileNotFoundError:
            return []
        return names(base)
    try:
        descriptor = open_directory_stream_beneath(root, relative_parts)
    except FileNotFoundError:  # absent: missing managed directory yields no child entries
        return []
    try:
        return names(descriptor)
    finally:
        os.close(descriptor)


# LLM: 每段相对前一 fd 打开，调用方关闭最终 fd；严格读取模式要求实际 no-follow/dirfd 能力，不能用 portable 分支替代。
# 函数用途: 从受信根逐层打开内部目录，可选安全创建固定目录段，或要求严格只读打开能力。
def open_directory_beneath(
    root: str | Path,
    relative_parts: tuple[str, ...],
    *,
    create: bool = False,
    mode: int = 0o700,
    require_dir_fd: bool = False,
    observations: list[tuple[int, int]] | None = None,
    expected_identities: tuple[tuple[int, int], ...] | None = None,
) -> int:
    _validate_relative_parts(relative_parts, allow_empty=True)
    verify_identities = observations is not None or expected_identities is not None
    if expected_identities is not None and create:
        raise ValueError("managed directory verification cannot create directories")
    if expected_identities is not None and len(expected_identities) != len(relative_parts) + 1:
        raise ValueError("managed directory identity count does not match path")
    if (require_dir_fd or verify_identities) and not _can_hold_directories():
        raise NoFollowPathError("strict no-follow opening is unavailable")
    expanded = Path(root).expanduser()
    root_key = os.path.abspath(os.path.normpath(str(expanded)))
    target_key = os.path.join(root_key, *relative_parts) if relative_parts else root_key
    return _open_directory_beneath_impl(
        expanded,
        root_key,
        target_key,
        relative_parts,
        create=create,
        mode=mode,
        require_dir_fd=require_dir_fd,
        observations=observations,
        expected_identities=expected_identities,
        remember=True,
        detach_stream=False,
    )


def _open_directory_beneath_impl(
    expanded: Path,
    root_key: str,
    target_key: str,
    relative_parts: tuple[str, ...],
    *,
    create: bool,
    mode: int,
    require_dir_fd: bool,
    observations: list[tuple[int, int]] | None,
    expected_identities: tuple[tuple[int, int], ...] | None,
    remember: bool,
    detach_stream: bool,
) -> int:
    verify_identities = observations is not None or expected_identities is not None
    can_hold = _can_hold_directories()
    if can_hold:
        entry = _HELD_DIRS.get(target_key)
        if entry is not None:
            if not verify_identities:
                cached = _acquire_held_directory(target_key)
                if cached is not None:
                    return _detach_directory_stream(cached) if detach_stream else cached
            elif entry[3] is not None:
                recorded_chain = entry[4].get(root_key)
                if recorded_chain is not None and len(recorded_chain) == len(relative_parts) + 1:
                    if expected_identities is None or recorded_chain == expected_identities:
                        cached = _acquire_held_directory(target_key)
                        if cached is not None:
                            if observations is not None:
                                observations.extend(recorded_chain)
                            return _detach_directory_stream(cached) if detach_stream else cached
    use_prefix = not verify_identities and can_hold
    checked: list[tuple[int, int]] = []
    need_chain = verify_identities or (remember and can_hold)
    options = {"observations": checked} if need_chain else {}
    start_depth = 0
    descriptor = -1
    if use_prefix and relative_parts:
        for depth in range(len(relative_parts) - 1, 0, -1):
            prefix_key = os.path.join(root_key, *relative_parts[:depth])
            if prefix_key in _HELD_DIRS:
                prefix_fd = _acquire_held_directory(prefix_key)
                if prefix_fd is not None:
                    descriptor = prefix_fd
                    start_depth = depth
                    need_chain = False
                    options = {}
                    break
    if descriptor < 0:
        if expected_identities is None:
            if verify_identities:
                descriptor = _open_verified_root(expanded, observations=checked)
            else:
                descriptor = _open_verified_root(expanded, remember=remember)
                if need_chain:
                    root_info = os.fstat(descriptor)
                    checked.append((root_info.st_dev, root_info.st_ino))
        else:
            descriptor = _reopen_observed_directory(Path(root_key), expected_identities[0], checked)
    try:
        for depth in range(start_depth + 1, len(relative_parts) + 1):
            part = relative_parts[depth - 1]
            if create:
                try:
                    os.mkdir(part, mode=mode, dir_fd=descriptor)
                except FileExistsError:  # absent: directory segment already exists under verified parent
                    pass
            if expected_identities is None:
                step_target = os.path.join(root_key, *relative_parts[:depth]) if use_prefix else None
                child = _openat_directory(descriptor, part, target_path=step_target, **options)
            else:
                child = _reopen_observed_directory(part, expected_identities[depth], checked, parent_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        if observations is not None:
            observations.extend(checked)
        if remember and can_hold:
            chain_tuple = tuple(checked) if len(checked) == len(relative_parts) + 1 else None
            _remember_held_directory(
                target_key,
                descriptor,
                chain_root=root_key if chain_tuple is not None else None,
                chain_identities=chain_tuple,
            )
        return _detach_directory_stream(descriptor) if detach_stream else descriptor
    except BaseException:
        os.close(descriptor)
        raise


# LLM: Exact relative components are code-owned protocol values. Reject separators and traversal
# before they reach any dir_fd syscall.
# 函数用途: 校验受管相对路径只由普通单层目录名组成。
def _validate_relative_parts(parts: tuple[str, ...], *, allow_empty: bool = False) -> None:
    if not parts and not allow_empty:
        raise ValueError("managed relative path is empty")
    if any(not part or part in {".", ".."} or Path(part).name != part for part in parts):
        raise ValueError("managed relative path contains an invalid component")


# LLM: Root identity is checked across lstat/open so replacing the trusted root during entry
# cannot redirect the descriptor.
#   OPT-O2：带 observations 的调用（快照链遍历等）出错时按 _close_snapshot_fds 归还 FD，次生 close 错误不盖过首因；
#   不带 observations 的普通调用保持原清理行为。
# 函数用途: 安全打开受信根目录并验证打开前后仍是同一目录。
def _open_verified_root(
    root: Path,
    *,
    observations: list[tuple[int, int]] | None = None,
    remember: bool = True,
) -> int:
    root_str = os.path.abspath(os.path.normpath(str(root.expanduser())))
    if observations is None and _can_hold_directories():
        cached = _acquire_held_directory(root_str)
        if cached is not None:
            return cached
    root = Path(root_str)
    before = root.lstat()
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise NoFollowPathError("managed root is not a regular directory")
    flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        opened = os.fstat(descriptor)
        if not _same_identity(before, opened):
            raise NoFollowPathError("managed root changed during open")
        if observations is not None:
            observations.append((opened.st_dev, opened.st_ino))
        elif remember and _can_hold_directories():
            _remember_held_directory(
                root_str,
                descriptor,
                opened,
                chain_root=root_str,
                chain_identities=((opened.st_dev, opened.st_ino),),
            )
    except BaseException as error:
        if observations is None:
            os.close(descriptor)
        else:
            _close_snapshot_fds([descriptor], error)
        raise
    return descriptor


def _reopen_observed_directory(
    path: str | Path, expected: tuple[int, int], observations: list[tuple[int, int]], *, parent_fd: int | None = None,
) -> int:
    """严格打开并核对先前已验证的目录身份。"""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent_fd)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISDIR(opened.st_mode) or (opened.st_dev, opened.st_ino) != expected:
            raise NoFollowPathError("managed directory identity changed")
        observations.append(expected)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


# LLM: Intermediate directories can never be symlinks, even if their target would remain under root.
#   OPT-O2：出错清理同 _open_verified_root——带 observations 时次生 close 错误不盖过首因，普通调用不变。
# 函数用途: 在已验证父目录中打开一个普通子目录。
def _openat_directory(
    parent_fd: int,
    name: str,
    *,
    observations: list[tuple[int, int]] | None = None,
    target_path: str | None = None,
) -> int:
    if observations is None and target_path is not None and _can_hold_directories():
        cached = _acquire_held_directory(target_path)
        if cached is not None:
            return cached
    before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise NoFollowPathError("managed path contains a non-directory or symlink component")
    flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
    descriptor = os.open(name, flags, dir_fd=parent_fd)
    try:
        opened = os.fstat(descriptor)
        if not _same_identity(before, opened):
            raise NoFollowPathError("managed directory changed during open")
        if observations is not None:
            observations.append((opened.st_dev, opened.st_ino))
    except BaseException as error:
        if observations is None:
            os.close(descriptor)
        else:
            _close_snapshot_fds([descriptor], error)
        raise
    return descriptor


# LLM: 仅在 open 到 fstat 之间旧普通文件被同目录普通文件原子替换（旧 fd st_nlink==0 且名称现在仍是普通文件）时返回真。
# 函数用途: 区分 open/fstat 窗口的合法原子替换与被直接删除或硬链篡改。
def _is_transient_unlinked_open_race(
    parent_fd: int,
    name: str,
    before: os.stat_result | None,
    after: os.stat_result,
) -> bool:
    if (
        before is None
        or not stat.S_ISREG(after.st_mode)
        or int(after.st_nlink) != 0
    ):
        return False
    return _leaf_replaced(parent_fd, name)


# LLM: 调用方已看到这个名称的旧文件链接数为 0。连续替换时 Linux 会马上把刚释放的 inode 编号给新文件，当前这一份也可能正被
#   再换掉（链接数又是 0）：编号相同不代表还是旧文件，所以不比编号。名称不在了是真删除；链接、非普通文件、多链接仍按篡改处理。
# 函数用途: 判断名称现在是否仍指向一个普通文件，即旧文件是被替换而不是被删除。
def _leaf_replaced(parent_fd: int, name: str) -> bool:
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(current.st_mode) and current.st_nlink <= 1


# 函数用途: 拒绝链接、特殊文件和多链接叶子，并标出查找与取元数据之间的原子替换。
def _require_regular_leaf(parent_fd: int, name: str, before: os.stat_result) -> None:
    if stat.S_ISREG(before.st_mode) and int(before.st_nlink) == 1:
        return
    # Linux 可能在路径查找后、复制 stat 元数据前完成原子替换。
    transient = stat.S_ISREG(before.st_mode) and before.st_nlink == 0 and _leaf_replaced(parent_fd, name)
    error = NoFollowPathError("managed file is not a regular file", transient_open_race=transient)
    error.unlinked_during_open = stat.S_ISREG(before.st_mode) and before.st_nlink == 0 and not transient
    raise error


# LLM: 只接受单链接普通文件；no-follow 与 inode 比较阻止替换，非阻塞打开避免预检后换成 FIFO 使线程卡住。
#   打开与 fstat 之间若被同目录 os.replace 原子替换，原普通文件 inode 的 st_nlink 会降为 0，标记 transient_open_race=True。
# 函数用途: 在已验证父目录中打开并复核最终文件，调用方负责关闭描述符。
_SQLITE_SIDEFILE_SUFFIXES = (".sqlite3", ".db", "-wal", "-shm", "-journal")
_SYMLINK_OPEN_ERRNOS = frozenset(
    code for code in (errno.__dict__.get("ELOOP"), errno.__dict__.get("EMLINK"), errno.__dict__.get("EISDIR"))
    if isinstance(code, int)
)


def _openat_file(
    parent_fd: int,
    name: str,
    flags: int,
    mode: int,
    *,
    observed: os.stat_result | None = None,
    missing_verified: bool = False,
) -> int:
    # 非数据库普通只读打开由 O_NOFOLLOW | O_NONBLOCK + fstat 单步校验，省去打开前额外 fstatat；
    # O_RDWR 锁文件及任何可能关联 SQLite 的后缀保持打开前 fstatat，绝不误触 FIFO 或关闭正持锁的库。
    direct_readonly = (
        flags == os.O_RDONLY
        and observed is None
        and not missing_verified
        and bool(_O_NOFOLLOW)
        and not name.endswith(_SQLITE_SIDEFILE_SUFFIXES)
    )
    before = observed
    if before is None and not missing_verified and not direct_readonly:
        try:
            before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            if not (flags & os.O_CREAT):
                raise
    if before is not None:
        _require_regular_leaf(parent_fd, name, before)
    try:
        descriptor = os.open(
            name,
            flags | _O_NOFOLLOW | _O_NONBLOCK,
            mode,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        if direct_readonly and exc.errno in _SYMLINK_OPEN_ERRNOS:
            raise NoFollowPathError("managed file is not a regular file") from exc
        raise
    after = os.fstat(descriptor)
    if not stat.S_ISREG(after.st_mode) or int(after.st_nlink) != 1:
        os.close(descriptor)
        if direct_readonly and stat.S_ISREG(after.st_mode) and int(after.st_nlink) == 0:
            transient = _leaf_replaced(parent_fd, name)
            error = NoFollowPathError("managed file changed during open", transient_open_race=transient)
            error.unlinked_during_open = not transient
            raise error
        transient = _is_transient_unlinked_open_race(parent_fd, name, before, after)
        error = NoFollowPathError("managed file changed during open", transient_open_race=transient)
        error.unlinked_during_open = (not transient and before is not None and stat.S_ISREG(after.st_mode)
                                      and after.st_nlink == 0 and _same_identity(before, after))
        raise error
    if before is not None and not _same_identity(before, after):
        os.close(descriptor)
        raise NoFollowPathError("managed file changed during open", transient_open_race=True)
    return descriptor


# LLM: Atomic replacement may overwrite only an absent or regular destination leaf. Symlinks are
# rejected as tamper evidence even though POSIX rename itself would not follow them.
# 函数用途: 原子替换前确认目标名称不是链接或目录。
def _reject_unsafe_existing_leaf(parent_fd: int, name: str) -> None:
    try:
        metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise NoFollowPathError("managed destination is not a regular file")


# LLM: The fallback is used only where Python lacks dir_fd. It rejects every existing parent link,
# verifies final containment, and keeps the same regular-file requirement.
# 函数用途: 在不支持 dir_fd 的平台上保守地解析受管文件路径。
def _portable_path(root: str | Path, parts: tuple[str, ...], *, create: bool) -> Path:
    base = Path(os.path.abspath(os.path.normpath(str(Path(root).expanduser()))))
    _verify_portable_root(base)
    current = _portable_directory(base, parts[:-1], create=create)
    target = current / parts[-1]
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise NoFollowPathError("managed path escapes root") from exc
    return target


# LLM: 只容忍并发创建的 FileExistsError，随后重新 lstat；不 resolve 链接，也不承诺 POSIX 描述符的竞态强度。
# 函数用途: 在缺少 dir_fd 的平台逐层检查或创建普通目录，正常创建竞争不误报失败。
def _portable_directory(
    root: str | Path,
    parts: tuple[str, ...],
    *,
    create: bool,
) -> Path:
    base = Path(os.path.abspath(os.path.normpath(str(Path(root).expanduser()))))
    _verify_portable_root(base)
    current = base
    for part in parts:
        current = current / part
        if create:
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                pass
        metadata = current.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise NoFollowPathError("managed path contains an unsafe parent")
    return current


# LLM: The portable root check intentionally uses lstat on the lexical path rather than resolve.
# 函数用途: 确认受信根本身仍是普通目录而不是替换后的链接。
def _verify_portable_root(base: Path) -> None:
    metadata = base.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise NoFollowPathError("managed root is not a regular directory")


# LLM: Portable append mirrors descriptor semantics as closely as the platform permits.
# 函数用途: 在缺少 dir_fd 的平台安全追加 UTF-8 文本。
def _append_text_portable(
    root: str | Path,
    parts: tuple[str, ...],
    payload: bytes,
    directory_mode: int,
    file_mode: int,
) -> None:
    _ = directory_mode
    target = _portable_path(root, parts, create=True)
    if target.is_symlink() or (
        target.exists() and (not target.is_file() or int(target.stat().st_nlink) != 1)
    ):
        raise NoFollowPathError("managed file is not regular")
    descriptor = os.open(
        target,
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        file_mode,
    )
    try:
        pre_info = os.fstat(descriptor)
        _LAST_APPEND_PRE_STAMP.set(
            (int(pre_info.st_dev), int(pre_info.st_ino), int(pre_info.st_size),
             int(pre_info.st_mtime_ns), int(pre_info.st_ctime_ns))
            if pre_info.st_nlink == 1 else None
        )
        if not stat.S_ISREG(pre_info.st_mode) or pre_info.st_nlink != 1:
            raise NoFollowPathError("managed file is not regular")
        _write_durable_append(descriptor, payload)
    finally:
        os.close(descriptor)


# LLM: Portable 读取保留缺失语义和实际字节预算，不把链接当作合法宿主文件。
# 函数用途: 在缺少 dir_fd 的平台读取有界二进制内容。
def _read_bytes_portable(
    root: str | Path, parts: tuple[str, ...], max_bytes: int | None
) -> bytes | None:
    try:
        target = _portable_path(root, parts, create=False)
    except FileNotFoundError:
        return None
    try:
        metadata = target.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(metadata.st_mode) or int(metadata.st_nlink) != 1:
        raise NoFollowPathError("managed file is not regular")
    descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        return _read_descriptor(descriptor, max_bytes)
    finally:
        os.close(descriptor)


def _read_tail_descriptor(descriptor, max_bytes):
    # 不为尾窗计量读全文件；实际字节最多max_bytes，变更由原首末FD/父链核验拒绝。
    size = os.fstat(descriptor).st_size
    os.lseek(descriptor, max(0, size - max_bytes), os.SEEK_SET)
    chunks, remaining, expected = [], max_bytes, min(size, max_bytes)
    while remaining:
        chunk = os.read(descriptor, min(1024 * 1024, remaining, max(expected, 4095) + 1))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
        expected -= len(chunk)
    return b"".join(chunks)


# LLM: 以剩余预算加一字节检测超限，不能因为文件大小在打开后改变而无界分配。
# 函数用途: 读取已验证的描述符，供 POSIX/portable 和文本/二进制共用。
def _read_descriptor(descriptor: int, max_bytes: int | None) -> bytes:
    chunks = []
    count = 0
    # os.read 先按请求大小开缓冲：按文件现有大小要，读小文件不再为正文和末尾各占一次 1 MB 地址（见 bounded_read）。
    expected = os.lseek(descriptor, 0, os.SEEK_END)
    os.lseek(descriptor, 0, os.SEEK_SET)
    while True:
        size = min(1024 * 1024, max(expected - count, 4095) + 1)
        if max_bytes is not None:
            size = min(size, max_bytes - count + 1)
        chunk = os.read(descriptor, size)
        if not chunk:
            return b"".join(chunks)
        count += len(chunk)
        if max_bytes is not None and count > max_bytes:
            try:
                observed = max(count, int(os.fstat(descriptor).st_size))
            except OSError:
                observed = count
            raise ManagedFileReadLimitExceeded(max_bytes, observed)
        chunks.append(chunk)


# LLM: 临时文件创建即为指定私有权限；原子替换前拒绝链接，异常可能发生在替换后，不能推断未提交。
# 函数用途: 在没有 dir_fd 的平台保存完整二进制内容并清理暂存文件。
def _write_chunks_portable(
    root: str | Path, parts: tuple[str, ...], chunks: Iterable[bytes], file_mode: int,
    durable: bool, before_replace: Callable[[], None] | None,
) -> None:
    target = _portable_path(root, parts, create=True)
    temporary = target.with_name(f".{target.name}.tmp-{secrets.token_hex(16)}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, file_mode)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            for chunk in chunks:
                stream.write(chunk)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise NoFollowPathError("managed destination is not a regular file")
        if before_replace is not None:
            before_replace()
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


# 各平台"目标已存在即失败"的改名调用：函数名、标志位、代表当前目录的描述符。其它平台没有这个调用。
_EXCLUSIVE_RENAMES = {"darwin": ("renameatx_np", 4, -2), "linux": ("renameat2", 1, -100)}
# 文件系统（如部分网络盘）不支持这个标志时的错误号。
_EXCLUSIVE_RENAME_UNSUPPORTED = frozenset({errno.EINVAL, errno.ENOSYS, errno.ENOTSUP})


# LLM: 只加载一次本机函数；没有时返回 None，由 publish_exclusive 改用硬链接。
# 函数用途: 取得本机的无覆盖改名函数、标志位和代表当前目录的描述符。
@lru_cache(maxsize=1)
def _exclusive_rename():
    if sys.platform not in _EXCLUSIVE_RENAMES:
        return None
    name, flag, here = _EXCLUSIVE_RENAMES[sys.platform]
    call = getattr(ctypes.CDLL(None, use_errno=True), name, None)  # absent: 旧 libc 没有这个函数，改用硬链接发表
    if call is None:
        return None
    call.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    call.restype = ctypes.c_int
    return call, flag, here


# LLM: 正式名字从出现起就是完整文件，且只有一个链接：并发的打开者都按单链接核对，硬链接发表到删掉临时名之间的双链接
#   会被它们当成不可信文件拒绝。只有平台或文件系统没有无覆盖改名时才退回硬链接。目标已存在抛 FileExistsError，绝不覆盖。
#   成功后临时名已经不在；失败时临时名原样留着，由调用方删除。
# 函数用途: 把同目录里写好的临时文件以正式名字发表；directory 是两个名字所在目录的描述符，为空时按路径。
def publish_exclusive(source: str | Path, target: str | Path, *, directory: int | None = None) -> None:
    rename = _exclusive_rename()
    if rename is not None:
        call, flag, here = rename
        parent = here if directory is None else directory
        if call(parent, os.fsencode(source), parent, os.fsencode(target), flag) == 0:
            return
        code = ctypes.get_errno()
        if code not in _EXCLUSIVE_RENAME_UNSUPPORTED:
            raise OSError(code, os.strerror(code), os.fspath(target))
    parents = {} if directory is None else {"src_dir_fd": directory, "dst_dir_fd": directory}
    os.link(source, target, follow_symlinks=False, **parents)
    os.unlink(source, dir_fd=directory)


def _supports_dir_fd() -> bool:
    """返回当前解释器支持安全逐段目录调用的能力。"""
    return _DIR_FD_SUPPORTED


# LLM: Device and inode form the stable local identity for lstat/fstat comparisons.
# 函数用途: 比较两个 stat 结果是否指向同一文件系统对象。
def _same_identity(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


__all__ = [
    "ManagedFileReadLimitExceeded",
    "NoFollowPathError",
    "append_text_beneath",
    "last_append_pre_stamp",
    "ensure_private_dir",
    "held_directory_identity",
    "sync_held_directory",
    "tighten_private_dir",
    "create_private_file_beneath",
    "directory_real_path",
    "resolve_existing_symlink_anchor",
    "split_existing_anchor",
    "open_private_lock_at_path_tightened",
    "open_private_lock_beneath",
    "open_verified_lock_leaf_tightened",
    "open_verified_nofollow_directory",
    "list_names_beneath",
    "open_directory_beneath",
    "open_directory_stream_beneath",
    "open_readonly_file_beneath",
    "publish_exclusive",
    "stat_regular_file_beneath",
    "stat_regular_leaf",
    "read_text_beneath",
    "read_bytes_beneath",
    "read_tail_snapshot_beneath",
    "regular_file_exists_beneath",
    "unlink_file_beneath",
    "write_text_atomic_beneath",
    "write_bytes_atomic_beneath",
    "write_chunks_atomic_beneath",
]
