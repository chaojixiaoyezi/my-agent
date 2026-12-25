"""派发时“这把锁最多等 10 毫秒”的期限，只管派发那一小段。

一轮对话会带着派发时的上下文走，又可能正好在同一条线程上执行；期限要是跟着一起走，它早就过了，
对话里随便哪次等锁都会立刻判“等不到”，整句话就失败了（2026-12-24 五十人压测：373 句里有 1 句）。
"""
from __future__ import annotations

import contextvars
import threading
import time

import pytest

from agent_py_agent.agent.gateway_parts import io, queue_service
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_continuation import _RequestContinuation
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def paths(tmp_path):
    gateway = gateway_paths_from_root(tmp_path / "gateway")
    queue_service.ensure_gateway_folders(gateway)
    kept_files.enable_gateway_on_startup(gateway.root)
    return gateway


def _claimed(paths, name):
    """像派发那样认领一条请求，并在期限之内把它交给要执行它的那一轮。"""
    request = io.write_gateway_request(paths, {"id": name, "user_id": "someone", "prompt": "你好", "status": "pending", "created_at": 1.0})
    with io.gateway_request_deadline_scope(0.01):
        claim = queue_service.claim_request(paths, request)
        assert claim is not None
        return claim, _RequestContinuation(claim, None, "someone")


class _SomebodyElse:
    """另一条线程（心跳、状态查询、停止）正拿着同一条请求记录的锁，过一会儿才写完。"""

    def __init__(self, path, seconds):
        self._path, self._seconds, self._holding = path, seconds, threading.Event()
        self._thread = threading.Thread(target=io.update_json_file_atomic, args=(path, self._slowly))

    def _slowly(self, row):
        self._holding.set()
        time.sleep(self._seconds)
        return {**row, "heartbeat": 1}

    def __enter__(self):
        self._thread.start()
        assert self._holding.wait(5)
        return self

    def __exit__(self, *_):
        self._thread.join(10)


def test_a_turn_on_the_dispatching_thread_waits_for_a_busy_record(paths):
    claim, turn = _claimed(paths, "request-a")
    with _SomebodyElse(claim.path, 0.3):
        saved = turn.context.run(io.update_json_file_atomic, claim.path, lambda row: {**row, "note": "写上了"}, require_existing=True)
    assert (saved["note"], saved["heartbeat"]) == ("写上了", 1)


def test_the_deadline_is_gone_once_its_scope_ended(paths):
    for options in ({}, {"cleanup": True}, {"http": True}):
        with io.gateway_request_deadline_scope(5, **options):
            carried = contextvars.copy_context()
            assert carried.run(io.gateway_request_remaining_seconds) > 0  # 还在这一段里，同一条线程照样受它管
        assert carried.run(io.gateway_request_remaining_seconds) is None
        assert carried.run(io.gateway_cleanup_deadline) is None
        assert carried.run(io.gateway_request_effect_started) is False


def test_what_follows_a_saved_claim_is_not_cut_short(paths):
    """认领已经写进库，这条请求就归本进程了；后面的收尾等锁不能再按 10 毫秒算，否则它停在“处理中”没人接。"""
    request = io.write_gateway_request(paths, {"id": "request-b", "user_id": "someone", "prompt": "你好", "status": "pending", "created_at": 1.0})
    with io.gateway_request_deadline_scope(0.01):
        claim = queue_service.claim_request(paths, request)
        assert claim is not None
        with _SomebodyElse(claim.path, 0.3):
            saved = io.update_json_file_atomic(claim.path, lambda row: {**row, "note": "放回待办"}, require_existing=True)
    assert (saved["note"], saved["heartbeat"]) == ("放回待办", 1)
