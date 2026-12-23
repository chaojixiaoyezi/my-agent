"""把已经就绪的普通回复交给既有守护池；持久领取和渠道发送仍由原 worker 执行。"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass, field
from functools import partial

from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor

# measured: 12-22 本机替身，每次发送 0.3 秒、20 个会话要在 2 秒内发完；一个会话卡住时还要剩 4 路（每路 5 次）。
_REPLY_WORKERS_COUNT = 5


@dataclass
class _Lane:
    jobs: OrderedDict = field(default_factory=OrderedDict)
    running: bool = False
    head: Future | None = None


class ReplyLanes:
    """一个会话只有队首提交池；其余只是尚未领取的观察结果，不构成第二份持久责任。"""

    def __init__(self, lock, stop, on_error):
        self._lock, self._stop, self._on_error = lock, stop, on_error
        self._pool = None
        self._lanes = {}

    def start_locked(self):
        if self._pool is None:
            self._pool = DurableDaemonThreadPoolExecutor(max_workers=_REPLY_WORKERS_COUNT, thread_name_prefix='reply-send')

    def stop_locked(self) -> list[Future]:
        """正在渠道调用中的工位不能撤回，交给调用方在停机期限内等它们记完账。尚未开工的没有领取，下次启动从规范 pending 重新观察。"""
        sending = [lane.head for lane in self._lanes.values() if lane.running]
        for key, lane in tuple(self._lanes.items()):
            if lane.running:
                current = lane.jobs.popitem(last=False)
                lane.jobs.clear()
                lane.jobs[current[0]] = current[1]
            else:
                del self._lanes[key]
        self._close_if_stopped()
        return sending

    def _close_if_stopped(self):
        if not self._lanes and self._stop.is_set() and self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    @staticmethod
    def _key(record):
        return record.channel, record.conversation_id or record.user_id

    def contains(self, record):
        with self._lock:
            lane = self._lanes.get(self._key(record))
            return lane is not None and record.stable_id in lane.jobs

    def submit(self, record, work):
        with self._lock:
            if self._stop.is_set():
                return 0
            if self._pool is not None:
                key = self._key(record)
                lane = self._lanes.get(key)
                if lane is None:
                    lane = _Lane()
                    lane.jobs[record.stable_id] = record, work
                    self._submit_head(key, lane)
                    self._lanes[key] = lane
                else:
                    lane.jobs.setdefault(record.stable_id, (record, work))
                return 0
        # 单拍驱动（没有启动连续 worker）按原合同返回本拍写好的回执数，领取、发送和结算使用同一份 work。
        return work()

    def _submit_head(self, key, lane):
        record, work = next(iter(lane.jobs.values()))
        lane.head = self._pool.submit(self._execute, key, lane, record, work)
        lane.head.add_done_callback(partial(self._record_error, record))

    def _record_error(self, record, finished):
        if not finished.cancelled() and (error := finished.exception()) is not None:
            self._on_error(record, error)

    def _execute(self, key, lane, record, work):
        with self._lock:
            if self._lanes.get(key) is not lane or self._stop.is_set():
                return
            lane.running = True
        returned = False
        try:
            work()
            returned = True
        finally:
            with self._lock:
                lane.running = False
                del lane.jobs[record.stable_id]
                if lane.jobs and returned and not self._stop.is_set():
                    # 一条完成，再把同会话的下一条排到池尾；不会替一整个会话霸占工位。
                    try:
                        self._submit_head(key, lane)
                    except (OSError, RuntimeError):
                        del self._lanes[key]
                        raise
                else:
                    del self._lanes[key]
                    self._close_if_stopped()
