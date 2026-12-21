"""跨拍保留目录流，每次只消费一个条目；资格与权限仍由调用方核验。"""
import base64
import ctypes
import errno
import json
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path


class DirectoryCursor:
    """只保存目录身份与迭代器，目录消失、换代、穷尽或读取异常时关闭。"""

    def __init__(self):
        self.entries = self.identity = None

    def close(self):
        entries, self.entries = self.entries, None
        self.identity = None
        if entries is not None:
            entries.close()

    def next_entry(self, directory):
        try:
            info = directory.stat()
            identity = info.st_dev, info.st_ino
            if identity != self.identity:
                self.close()
                self.entries = os.scandir(directory)
                self.identity = identity
            return next(self.entries)
        except (FileNotFoundError, NotADirectoryError, StopIteration):
            self.close()
            return None
        except BaseException:
            self.close()
            raise

    __del__ = close


def native_directory_cursor_supported():
    return sys.platform.startswith("linux") or sys.platform == "darwin"


def directory_generation(directory: Path) -> tuple[int, int, int, int] | None:
    """目录名清单的指纹来自 nofollow 文件系统身份和目录项修改时间。"""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise NotADirectoryError(errno.ENOTDIR, "directory inventory requires an ordinary directory", str(directory))
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


# LLM: cookie保存内核块位置与至多32KiB未解码尾部；每页最多读取一个块、解码128项并关闭FD。
#   尾部也随cookie落盘，目录插入锁侧车时不按旧字节位置重读已经变化的块，重启不丢进度。
#   只支持已明确实现dirent ABI的Darwin/Linux，未知平台保守报错，绝不悄悄全量枚举或跳过N个前缀。
# 函数用途: 按原生目录位置领取固定数量真实目录项，返回下一内核位置和EOF。
def directory_page(directory: Path, cookie: str = "", *, limit: int = 128) -> tuple[tuple[str, ...], str, bool]:
    page = directory_entry_page(directory, cookie, limit=limit)
    return tuple(name for name, _, _ in page.entries), page.cookie(), page.done


@dataclass(frozen=True)
class _NativeDirectoryPage:
    entries: tuple[tuple[str, int, int], ...]
    block: bytes
    position: int
    tail_offset: int
    done: bool

    def cookie(self, consumed: int | None = None) -> str:
        # Stop before the first unprocessed dirent, retaining the old wire cursor.
        offset = self.tail_offset if consumed is None or consumed == len(self.entries) else self.entries[consumed][2]
        return json.dumps({"offset": self.position, "tail": base64.b64encode(self.block[offset:]).decode("ascii")},
                          separators=(",", ":"))


def open_native_directory(directory: Path) -> int:
    """Use the original platform and no-follow requirements for both enumerators."""
    if not native_directory_cursor_supported():
        raise OSError(errno.ENOTSUP, "bounded directory discovery requires a supported native cursor")
    return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def directory_entry_page(directory: Path, cookie: str = "", *, limit: int = 128) -> _NativeDirectoryPage:
    """Return the same native offsets plus d_ino, without another file lookup."""
    limit = min(128, max(1, int(limit)))
    descriptor = open_native_directory(directory)
    try:
        state = json.loads(cookie) if cookie else {}
        position = int(state.get("offset", 0))
        data = base64.b64decode(state.get("tail", ""), validate=True)
        if len(data) > 32768:
            raise ValueError("native directory continuation exceeds bounded block")
        count = len(data)
        if not data:
            os.lseek(descriptor, position, os.SEEK_SET)
            library = ctypes.CDLL(None, use_errno=True)
            buffer = ctypes.create_string_buffer(32768)
            if sys.platform == "darwin":
                read_dir = library.__getdirentries64
                read_dir.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int64)]
                read_dir.restype = ctypes.c_ssize_t
                base = ctypes.c_int64()
                count = read_dir(descriptor, buffer, len(buffer), ctypes.byref(base))
            else:
                read_dir = library.getdents64
                read_dir.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
                read_dir.restype = ctypes.c_ssize_t
                count = read_dir(descriptor, buffer, len(buffer))
            if count < 0:
                raise OSError(ctypes.get_errno(), "cannot read bounded directory cursor", str(directory))
            position = os.lseek(descriptor, 0, os.SEEK_CUR)
            data = buffer.raw[:count]
        entries = []
        consumed = 0
        offset = 0
        while offset < len(data) and consumed < limit:
            length = int.from_bytes(data[offset + 16:offset + 18], sys.byteorder)
            name_offset = 21 if sys.platform == "darwin" else 19
            if length < 24 or offset + length > len(data):
                raise ValueError("invalid native directory entry length")
            name = os.fsdecode(data[offset + name_offset:offset + length].split(b"\0", 1)[0])
            if name not in {".", ".."}:
                entries.append((name, int.from_bytes(data[offset:offset + 8], sys.byteorder), offset))
            offset += length
            consumed += 1
        return _NativeDirectoryPage(tuple(entries), data, position, offset, count == 0)
    finally:
        os.close(descriptor)
