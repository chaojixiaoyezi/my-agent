# LLM: 此队列只把设置交给原 durable enqueue，不直接发送请求、不产生第二份落账；IO 失败保留原 ID。
# 模块用途: 让按键线程避开控制 outbox 的磁盘锁，使用一个有界持久化线程。
from __future__ import annotations

import threading
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from queue import Full
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tui_control_delivery import TuiControlOperationEntry


@dataclass(frozen=True)
class ControlPersistenceFailure:
    entry: TuiControlOperationEntry
    error_code: str
    effect_outcome: str

    def describe(self) -> str:
        status = "未保存" if self.effect_outcome == "not_started" else "保存结果未确认"
        return f"控制命令{status}（{self.error_code}，消息号 {self.entry.message_id}）"


# LLM: 连续失败暂停并保留首项；只由用户 F8 恢复预算，不因新命令偷偷重试旧输入。
# 类用途: 顺序持久化模型和档位命令，忙时不谎报服务器已保存。
class SettingEnqueuer:
    # LLM: 构造不读磁盘，不接触原 outbox 锁；保存回调由原对账器提供。
    # 函数用途: 初始化有界队列、独立线程锁和待重试身份。
    def __init__(self, reconciler):
        self.owner = reconciler
        self.queue = deque()
        self.condition = threading.Condition()
        self.worker = None
        self.pending = None
        self.closed = False
        self.aborted = False
        self.paused = False
        self.saving = False
        self.failure: ControlPersistenceFailure | None = None
        self.unsaved: list[ControlPersistenceFailure] = []
        self.results = SettingResults()

    # LLM: 接纳不等待磁盘，队列满显式报错；同一 worker 保证提交顺序，不为每次点击新建线程。
    # 函数用途: 接受一个尚未持久化的设置并唤醒后台保存。
    def submit(self, entry, callback=None):
        with self.condition:
            if self._closing():
                raise RuntimeError("控制命令保存已停止接收")
            if len(self.queue) >= 32:
                raise Full
            self.queue.append((entry, callback))
            if self.worker is None or not self.worker.is_alive():
                try:
                    self.worker = threading.Thread(target=self._run, name="tui-setting-persist", daemon=True)
                    self.worker.start()
                except Exception:
                    self.queue.pop()
                    raise
            self.condition.notify_all()

    # LLM: 只能由显式恢复动作重置自动尝试预算；不换输入身份，不由新命令偷偷重试旧操作。
    # 函数用途: 恢复已暂停的原输入落盘。
    def retry_pending(self):
        with self.condition:
            if self._closing() or not self.paused:
                return False
            self.paused = False
            self.condition.notify_all()
            return True

    @property
    def pending_count(self) -> int:
        with self.condition:
            return len(self.queue) + (self.pending is not None)

    def close_and_drain(self, *, timeout: float = 5.0) -> tuple[ControlPersistenceFailure, ...]:
        with self.condition:
            self.closed = True
            self.condition.notify_all()
            worker = self.worker
            # 慢但正常的队列可以继续刷盘；只在连续没有任何一项结算时终止等待。
            remaining = self.pending_count
            while remaining and self.condition.wait_for(lambda: self.pending_count < remaining, timeout):
                remaining = self.pending_count
            if remaining:
                # 卡住的本地文件锁或 fsync 可能仍在返回途中，不能给在途命令判定未写盘。
                self.aborted = True
                if self.pending is not None:
                    entry, _ = self.pending
                    unknown = self.saving or (self.failure and self.failure.effect_outcome == "unknown")
                    self.unsaved.append(ControlPersistenceFailure(
                        entry, "TUI_CONTROL_SAVE_TIMEOUT", "unknown" if unknown else "not_started",
                    ))
                self.unsaved.extend(ControlPersistenceFailure(entry, "TUI_CONTROL_SAVE_TIMEOUT", "not_started")
                                    for entry, _ in self.queue)
                self.pending = None
                self.queue.clear()
                self.condition.notify_all()
            unsaved = tuple(self.unsaved)
        if worker is not None and not self.aborted:
            worker.join()
        return unsaved

    def _closing(self) -> bool:
        return self.closed or self.owner.stop_event.is_set()

    # 持久化线程有独立的退出生命周期；Gateway 对账早退也不会丢掉已接纳的控制。
    def _run(self):
        failures = 0
        while True:
            with self.condition:
                if self.aborted:
                    return
                if self.pending is None:
                    if self.queue:
                        self.pending = self.queue.popleft()
                    elif self._closing():
                        return
                    else:
                        self.condition.wait(0.1)
                        continue
                entry, callback = self.pending
                self.saving = True
            failure = None
            try:
                self.owner.enqueue(entry, on_persisted_before_dispatch=callback)
            except Exception as error:
                failures += 1
                self.owner.on_error(error)
                with self.condition:
                    if self.aborted:
                        return
                    self.saving = False
                    outcome = getattr(error, "effect_outcome", "not_started")
                    if self.failure and self.failure.effect_outcome == "unknown":
                        outcome = "unknown"
                    failure = self.failure = ControlPersistenceFailure(
                        entry, getattr(error, "error_code", type(error).__name__), outcome,
                    )
                    if failures < 3:
                        self.condition.wait_for(self._closing, min(self.owner.maximum_delay, failures * self.owner.initial_delay))
                        continue
                    pause = self.paused = not self._closing()
                if pause:
                    self.owner.on_error(SettingPersistencePaused(f"{failure.describe()}。Esc 返回聊天后按 F8 重试原消息。"))
                    with self.condition:
                        while self.paused and not self._closing():
                            self.condition.wait(0.1)
                        self.paused = False
                        failures = 0
                        continue
            with self.condition:
                if self.aborted:
                    return
                if failure is not None:
                    self.unsaved.append(failure)
                self.saving = False
                self.pending = None
                self.failure = None
                failures = 0
                self.condition.notify_all()


# LLM: 该异常只表示有限落盘尝试耗尽，不代表 Gateway 执行失败或消息已被丢弃。
# 类用途: 向界面提供可见且可恢复的持久化暂停状态。
class SettingPersistencePaused(RuntimeError):
    pass


# LLM: 内存 Future 仅观察原 outbox 终态，不是第二本收据；锁不保护 IO，后台结果用 asyncio.wrap_future 接回 UI。
# 类用途: 让菜单等待同一设置投递通道，而不是另发一次写请求。
class SettingResults:
    # LLM: 只创建显示观察表，真实提交仍由 reconciler 处理。
    # 函数用途: 初始化短锁和未完成观察者。
    def __init__(self):
        self.lock = threading.Lock()
        self.waiters = {}

    # LLM: 一项只允许一个观察 Future；身份由原 Entry.message_id 提供。
    # 函数用途: 登记菜单对原操作的观察。
    def watch(self, message_id):
        with self.lock:
            return self.waiters.setdefault(message_id, Future())

    # LLM: 仅在入队明确失败时撤去观察者；未知持久结果不能调用这里丢掉原身份。
    # 函数用途: 清理从未被队列接纳的菜单观察 Future。
    def abandon(self, message_id):
        with self.lock:
            self.waiters.pop(message_id, None)

    # LLM: 原终态才结算；完成数据直接来自同一 ConversationControlResult，不解析文案。
    # 函数用途: 将原收据交给等待菜单并移除本地观察者。
    def complete(self, entry, result):
        with self.lock:
            future = self.waiters.pop(entry.message_id, None)
        if future is not None and not future.done():
            future.set_result({**(result.details or {}), "ok": result.ok, "message": result.message,
                               "control_state": result.control_state})
