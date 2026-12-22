"""可订阅唤醒的停止事件：置位时同步唤醒订阅方，等待方不必周期轮询它。"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

_log = logging.getLogger(__name__)


# LLM: 唤醒回调只应置位别的事件、不得阻塞；回调抛错只记异常类型，不影响置位与其余回调。
# 函数用途: 调用一个唤醒回调并吞掉它的异常。
def _call_wake(wake: Callable[[], None]) -> None:
    try:
        wake()
    except Exception as exc:  # noqa: BLE001 - 唤醒失败不能阻断停止流程。
        _log.warning("停止事件唤醒回调失败 error_type=%s", type(exc).__name__)


# LLM: 只比 threading.Event 多一张唤醒表，语义同 _GatewayHostStop.subscribe_dispatch_stop：订阅与置位在同一把锁下
#   互斥，订阅时已置位就立即回调，否则 set() 的快照一定含它，不丢唤醒；set() 回调后清空订阅（一次性）。
#   clear() 沿用父类；清空后的新订阅照常登记。事件中心的等待据此把停止并入自己的唤醒事件。
# 类用途: 置位时唤醒订阅方的停止事件。
class WakeableEvent(threading.Event):
    # LLM: 只建锁与订阅表，不起线程。
    # 函数用途: 建立未置位的事件与空订阅表。
    def __init__(self, lock=None) -> None:
        super().__init__()
        self._wake_lock = threading.Lock() if lock is None else lock
        self._wakes: dict[object, Callable[[], None]] = {}

    # LLM: 返回的退订函数可重复调用；已置位时立即在锁外回调一次且不登记。
    # 函数用途: 订阅置位唤醒，返回退订函数。
    def subscribe_wake(self, wake: Callable[[], None]) -> Callable[[], None]:
        token = object()
        with self._wake_lock:
            already_set = self.is_set()
            if not already_set:
                self._wakes[token] = wake
        if already_set:
            _call_wake(wake)

        # LLM: 幂等，只摘除本次订阅。
        # 函数用途: 退订本次唤醒。
        def unsubscribe() -> None:
            with self._wake_lock:
                self._wakes.pop(token, None)

        return unsubscribe

    # LLM: 先在锁内置位并取订阅快照、清空订阅，再在锁外逐个回调。
    # 函数用途: 置位并唤醒全部订阅方。
    def set(self) -> None:
        with self._wake_lock:
            super().set()
            wakes = tuple(self._wakes.values())
            self._wakes.clear()
        for wake in wakes:
            _call_wake(wake)
