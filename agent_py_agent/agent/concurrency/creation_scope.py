"""创建事务的线程内登记与最外层退出回调，供事务提交者和派生投影共用。"""
from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CreationExit:
    pid: int
    callbacks: list[Callable[[BaseException | None], None]] = field(default_factory=list)
    witnesses: dict[Path, Callable[[BaseException | None], None]] = field(default_factory=dict)


class _HeldGuards(threading.local):
    exit_scope: CreationExit | None = None

    def __init__(self):
        self.paths: set[tuple[int, str]] = set()
        self.dirty: set[tuple[int, str]] = set()
        self.roots: dict[tuple[int, str], str] = {}


held_guards = _HeldGuards()


def holds_any_creation_guard() -> bool:
    pid = os.getpid()
    return any(owner == pid for owner, _ in held_guards.paths)


def defer_until_creation_guards_exit(callback: Callable[[BaseException | None], None]) -> bool:
    scope = held_guards.exit_scope
    if scope is None or scope.pid != os.getpid() or not holds_any_creation_guard():
        return False
    scope.callbacks.append(callback)
    return True
