"""能力配置读取和重载共用的快照类型。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .capability_config import CapabilityConfig


@dataclass(frozen=True)
class CapabilityConfigSnapshot:
    path: Path
    config: CapabilityConfig
    version: str
    mtime_ns: int
    size: int


@dataclass(frozen=True)
class CapabilityConfigReloadResult:
    snapshot: CapabilityConfigSnapshot
    changed: bool
    message: str = ""
