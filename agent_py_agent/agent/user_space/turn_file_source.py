"""散件优先的纯读口：只有原件确实不在时才调用传入的历史读者。"""
from __future__ import annotations

from pathlib import Path


class LooseFirstTurnFile:
    """原件在就按原读者同一 read_bytes 读原件；原件缺失才读打包件，都没有仍抛 FileNotFoundError。"""

    __slots__ = ("path", "_packed")

    def __init__(self, path: str | Path, packed):
        self.path = Path(path)
        self._packed = packed

    def read_bytes(self) -> bytes:
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            found = self._packed(self.path)
            if found is None:
                raise
            return found.data

    def exists(self) -> bool:
        if self.path.exists():
            return True
        try:
            return self._packed(self.path) is not None
        except OSError:
            # 打包件在但读不了：交给读取方报告结构化错误，不当成缺失。
            return True

    def __str__(self) -> str:
        return str(self.path)

    def mtime_ns(self) -> int:
        """原件取 stat；原件缺失取打包件记录的原 mtime_ns；都没有抛 FileNotFoundError。"""
        try:
            return self.path.stat().st_mtime_ns
        except FileNotFoundError:
            found = self._packed(self.path)
            if found is None:
                raise
            return found.mtime_ns
