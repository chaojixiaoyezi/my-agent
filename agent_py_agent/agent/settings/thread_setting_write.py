"""在原会话设置事务的首次写入前记录控制回执，不影响非网关调用。"""
from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager
from typing import NamedTuple


class _SettingWriteScope(NamedTuple):
    begin: Callable[[str], None]
    busy_errors: tuple[type[BaseException], ...]
    transient_read: Callable[[BaseException], bool] | None

    def raise_if_busy(self, error):
        if isinstance(error, self.busy_errors) or (self.transient_read is not None and self.transient_read(error)):
            raise error


class _SettingWriteState(threading.local):
    scope = None


# 同步设置事务只在原调用线程生效，后台探测与默认值迁移不能代签本次写入。
_SETTING_WRITE = _SettingWriteState()


@contextmanager
def setting_write_scope(before_write, busy_errors, *, transient_read: Callable[[BaseException], bool] | None = None):
    previous = _SETTING_WRITE.scope
    _SETTING_WRITE.scope = _SettingWriteScope(before_write, busy_errors, transient_read)
    try:
        yield
    finally:
        _SETTING_WRITE.scope = previous


def setting_updater(update):
    """线程锁和设置 CAS 都通过后才标记执行。非网关调用沿用原更新器。"""
    scope = _SETTING_WRITE.scope
    if scope is None:
        return update

    def apply(current):
        changed = update(current)
        scope.begin(current.thread_id)
        return changed

    return apply


def raise_if_setting_busy(error):
    scope = _SETTING_WRITE.scope
    if scope is not None:
        scope.raise_if_busy(error)


def raise_if_transient_setting_read(error):
    scope = _SETTING_WRITE.scope
    if scope is not None and scope.transient_read is not None:
        scope.raise_if_busy(error)
