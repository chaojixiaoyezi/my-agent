from __future__ import annotations

import socket
import threading

import pytest

from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.concurrency.lifo_work_queue import CancellableWorkQueue


@pytest.mark.parametrize("queue_factory", [None, CancellableWorkQueue])
def test_idle_budget_is_per_pool_and_does_not_reap_running_socket_wait(queue_factory):
    with (
        DurableDaemonThreadPoolExecutor(2, "short-slice", idle_timeout_seconds=0.05) as slices,
        DurableDaemonThreadPoolExecutor(1, "transport", idle_timeout_seconds=60) as transport,
    ):
        if queue_factory is not None:
            slices._work_queue = queue_factory()
        reader, writer = socket.socketpair()
        with reader, writer:
            entered = threading.Event()

            def hold_read():
                entered.set()
                return reader.recv(1)

            waiting = transport.submit(hold_read)
            assert entered.wait(5)
            try:
                first = slices.submit(threading.current_thread).result(5)
                first.join(5)
                assert not first.is_alive()
                assert not waiting.done()
                second = slices.submit(threading.current_thread).result(5)
                assert first is not second
            finally:
                writer.sendall(b"x")
            assert waiting.result(5) == b"x"
            transport_worker = transport.submit(threading.current_thread).result(5)
            second.join(5)
            assert not second.is_alive() and transport_worker.is_alive()


@pytest.mark.parametrize("timeout", [-1, float("inf"), float("nan")])
def test_reject_unusable_idle_budget(timeout):
    with pytest.raises(ValueError, match="idle_timeout_seconds"):
        DurableDaemonThreadPoolExecutor(idle_timeout_seconds=timeout)


def test_zero_idle_budget_does_not_strand_accepted_items():
    with DurableDaemonThreadPoolExecutor(2, idle_timeout_seconds=0) as executor:
        accepted = [executor.submit(int, index) for index in range(100)]
        assert [future.result(5) for future in accepted] == list(range(100))
