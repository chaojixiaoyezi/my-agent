"""在原会话设置事务的首次写入前记录控制回执，不影响非网关调用。"""
from __future__ import annotations

import threading
from contextlib import contextmanager

# 同步设置事务只在原调用线程生效，后台探测与默认值迁移不能代签本次写入。
_SETTING_WRITE = threading.local()


@contextmanager
def setting_write_scope(before_write, busy_errors):
    previous = getattr(_SETTING_WRITE, "scope", None)
    _SETTING_WRITE.scope = (before_write, busy_errors)
    try:
        yield
    finally:
        _SETTING_WRITE.scope = previous


def setting_updater(update):
    """线程锁和设置 CAS 都通过后才标记执行。非网关调用沿用原更新器。"""
    scope = getattr(_SETTING_WRITE, "scope", None)
    if scope is None:
        return update
    begin, _ = scope

    def apply(current):
        changed = update(current)
        begin(current.thread_id)
        return changed

    return apply


def raise_if_setting_busy(error):
    from ..gateway_parts.io import _transient_read_failure

    scope = getattr(_SETTING_WRITE, "scope", None)
    if scope is not None and (isinstance(error, scope[1]) or _transient_read_failure(error)):
        raise error
