"""只按启动位置归属版本。内核缓冲区用完即擦除，不构造参数列表或环境副本。"""

from __future__ import annotations

import ctypes
import os
import re
import stat
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_RUNTIME = re.compile(rb"runtime-[A-Za-z0-9][A-Za-z0-9_.+-]*")
_RELEASE = re.compile(rb"[A-Za-z0-9][A-Za-z0-9_.+-]*")
_PYTHON = re.compile(r"python(?:[0-9]+(?:\.[0-9]+)*[td]?)?")


@dataclass(frozen=True)
class Evidence:
    kind: str = "unattributed"
    folder: Path | None = None
    reason: str = ""

    def combine(self, other: Evidence) -> Evidence:
        # 旧路径优先。同一身份有多条线索时，保留先核到的原因。
        if self.kind == "old_runtime" or other.kind == "unattributed":
            return self
        if other.kind == "old_runtime" or self.kind == "unattributed":
            return other
        return other if self.kind == "foreign_python" else self


@dataclass(frozen=True)
class RuntimeLayout:
    target: Path
    local_root: Path
    releases: Path | None = None
    # 共享解释器可由安装器明确钉住。旧目录清单仅用于脱敏展示，漏列仍按旧版处理。
    shared_python: Path | None = None
    known: tuple[Path, ...] = ()

    @property
    def bases(self):
        yield self.local_root, _RUNTIME
        if self.releases is not None:
            yield self.releases, _RELEASE

    def prefix(self, path: Path) -> Path | None:
        """按完整目录段匹配，不在扫描时解析 current 或 venv 链接。"""
        if path.anchor != "/" or ".." in path.parts:
            raise ValueError("inventory_gap")
        parts = path.parts
        for base, pattern in self.bases:
            root = base.parts
            if len(parts) <= len(root) or parts[:len(root)] != root:
                continue
            folder = parts[len(root)]
            if base == self.local_root and not folder.startswith("runtime-"):
                continue
            if not pattern.fullmatch(os.fsencode(folder)):
                raise ValueError("inventory_gap")
            return base / folder
        return None

    def stamp(self):
        if (not self.local_root.is_absolute() or self.releases is not None and not self.releases.is_absolute()
                or self.prefix(self.target) != self.target or self.target.resolve(strict=True) != self.target
                or any(self.prefix(p) != p for p in self.known)):
            raise ValueError("inventory_gap")
        info = (self.target / "my-agent-release.json").lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns <= 0:
            raise ValueError("inventory_gap")
        return info.st_dev, info.st_ino, info.st_mtime_ns

    def _managed(self, executable: Path, prefix: Path | None) -> bool:
        if not _PYTHON.fullmatch(executable.name):
            return False
        if prefix is not None:
            return executable.parent == prefix / "bin"
        if self.shared_python is not None:
            return executable == self.shared_python
        pbs = self.local_root / "python"
        if not executable.is_relative_to(pbs):
            return False
        parts = executable.relative_to(pbs).parts
        return len(parts) == 4 and parts[0].startswith("cpython-") and parts[1:3] == ("python", "bin")

    def evidence(self, path: Path, reason: str) -> Evidence:
        prefix = self.prefix(path)
        if reason == "exec_path" and not self._managed(path, prefix):
            return Evidence("unrelated")
        if prefix == self.target or path.is_relative_to(self.local_root / "current"):
            return Evidence("target", Path(self.target.name), reason)
        if prefix is not None:
            return Evidence("old_runtime", Path(prefix.name) if prefix in self.known else None, reason)
        return Evidence()

    def argument(self, data: bytearray | bytes, start: int, end: int, position: int) -> Evidence:
        """仅比较字节范围，不解码 argv；只有写得绕的路径复制这一段来归一。-1 是内核记录的启动路径。"""
        if not data.startswith(b"/", start, end):
            return Evidence()
        if (data.find(b"/../", start, end) >= 0 or data.endswith(b"/..", start, end)
                or data.find(b"//", start, end) >= 0 or data.find(b"/./", start, end) >= 0):
            data = b"/" + os.path.normpath(bytes(data[start:end])).lstrip(b"/")
            start, end = 0, len(data)
        reason = "exec_path" if position < 0 else "argv_path"
        for base, pattern in self.bases:
            root = os.fsencode(base) + b"/"
            if not data.startswith(root, start, end):
                continue
            offset = start + len(root)
            if base == self.local_root:
                if data.startswith(b"current/", offset, end):
                    return Evidence("target", Path(self.target.name), reason)
                if not data.startswith(b"runtime-", offset, end):
                    continue
            separator = data.find(0x2F, offset, end)
            if separator < 0 or not pattern.fullmatch(data, offset, separator):
                raise ValueError("inventory_gap")
            if data.startswith(os.fsencode(self.target) + b"/", start, end):
                return Evidence("target", Path(self.target.name), reason)
            # 防止任意参数伪装成版本号进入结果：只回显调用方预先给定的目录名。
            folder = next((Path(p.name) for p in self.known
                           if data.startswith(os.fsencode(p) + b"/", start, end)), None)
            return Evidence("old_runtime", folder, reason)
        if (position == 0 and not data.startswith(os.fsencode(self.local_root) + b"/", start, end)
                and not (self.shared_python and memoryview(data)[start:end] == os.fsencode(self.shared_python))):
            return Evidence("foreign_python")
        return Evidence()


def _end(data: bytearray, start: int, size: int) -> int:
    end = data.find(0, start, size)
    if end < 0:
        raise ValueError("inventory_gap")
    return end


def consume_arguments(
    layout: RuntimeLayout, data: bytearray, fill: Callable[[bytearray], int], *, darwin: bool,
) -> Evidence:
    """只允许传入本次扫描独占的有界缓冲；填充失败或解析中断也清空整块，而非只清有效区。"""
    try:
        try:
            size = fill(data)
        except OSError:
            # 不传出携带文件名或内核返回文本的异常（也不保留隐式异常链）。
            size = None
        except (ValueError, OverflowError):
            size = 0
        if size is None:
            raise OSError("visibility_unknown")
        if type(size) is not int or not 0 < size <= len(data):
            raise ValueError("inventory_gap")
        pos = 0
        exe = Evidence()
        if darwin:
            # KERN_PROCARGS2: int argc, exec path, NUL padding, argv, 环境。绝不按整块 split。
            if size < 5:
                raise ValueError("inventory_gap")
            count, = struct.unpack_from("=i", data)
            end = _end(data, 4, size)
            if count < 0 or end == 4 or count > size - end - 1:
                raise ValueError("inventory_gap")
            exe = layout.argument(data, 4, end, -1)
            pos = end + 1
            if count:
                while pos < size and not data[pos]:
                    pos += 1
        else:
            # Linux cmdline 不含 argc。读取器在前两个位置完整或 EOF 时停止。
            count = 2
        match = Evidence()
        for index in range(count):
            if not darwin and pos == size:
                break
            end = _end(data, pos, size)
            if index == 0 and end == pos:
                raise ValueError("inventory_gap")
            if index < 2:
                match = match.combine(layout.argument(data, pos, end, index))
            pos = end + 1
        return match.combine(exe)
    finally:
        if data:
            ctypes.memset(ctypes.addressof(ctypes.c_char.from_buffer(data)), 0, len(data))
