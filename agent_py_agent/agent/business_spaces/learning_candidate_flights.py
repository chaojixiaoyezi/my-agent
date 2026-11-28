"""同一原生候选查询只在物理读取期间共享经校验的展示页。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from threading import Event, Lock

from ..common.cache_capacity import global_inflight
from ..common.cancellation import ToolCancelled, raise_if_cancelled
from ..gateway_parts.http_lanes import PARKED_SELECT_RETRY_SECONDS
from ..memory_store.candidate_page_index import (
    CandidateIndexUnavailableError,
    candidate_projection_stamp,
)


@dataclass
class _Flight:
    finished: Event = field(default_factory=Event)
    result: object = None
    error_code: str | None = None
    reader_cancelled: bool = False


class CandidatePageReadFailure(RuntimeError):
    """同代同查询的已知只读拒绝，只投影错误码，不持有原异常。"""

    def __init__(self, error_code: str):
        self.error_code = error_code
        super().__init__(error_code)


class _Flights:
    def __init__(self):
        self.lock = Lock()
        self.active = {}


_flights = _Flights()


def _after_fork():
    global _flights
    # 子进程没有父进程的读者，也不能等待 fork 前持有的互斥锁。
    _flights = _Flights()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_after_fork)


def read_candidate_cards(path, query, load):
    """共享不可变卡片。每个调用独立核验来源和取消，失败不留回执或异常。"""
    state = _flights
    while True:
        raise_if_cancelled()
        stamp = candidate_projection_stamp(path)
        key = (path, stamp, query)
        with state.lock:
            flight = state.active.get(key)
            leader = flight is None
            if leader and len(state.active) < global_inflight(1):
                flight = state.active[key] = _Flight()
        if leader:
            result = None
            error_code = None
            reader_cancelled = False
            try:
                loaded = load()
                if candidate_projection_stamp(path) != stamp:
                    raise CandidateIndexUnavailableError.changed()
                result = loaded
            except ToolCancelled:
                reader_cancelled = True
                raise
            except (OSError, ValueError, RuntimeError) as error:
                code = getattr(error, 'error_code', None)
                error_code = code if type(code) is str else type(error).__name__
                raise
            finally:
                if flight is not None:
                    with state.lock:
                        flight.result = result
                        flight.error_code = error_code
                        flight.reader_cancelled = reader_cancelled
                        del state.active[key]
                    flight.finished.set()
            raise_if_cancelled()
            return result

        while not flight.finished.wait(PARKED_SELECT_RETRY_SECONDS):
            raise_if_cancelled()
        raise_if_cancelled()
        if candidate_projection_stamp(path) != stamp:
            raise CandidateIndexUnavailableError.changed()
        raise_if_cancelled()
        if flight.result is not None:
            return flight.result
        if not flight.reader_cancelled:
            raise CandidatePageReadFailure(flight.error_code or 'CANDIDATE_PAGE_READER_INTERRUPTED')
        # 仅发起者自己的取消可移交给仍有效的参与者。
