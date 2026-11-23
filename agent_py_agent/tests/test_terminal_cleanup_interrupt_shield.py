"""S1-3：终态收尾的独立取消域。

域内四个中断观察点一致（is_interrupted、回调、唤醒、取消令牌），真实中断位不被改写、退出后原样可见；
屏蔽只认进入它的线程。停止先于发布到达时，已留存的终答照常在 2 s 期限内结清，不再延期给恢复节拍。
"""
from __future__ import annotations

import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
    cancellation_requested,
    raise_if_cancelled,
)
from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.concurrency.interrupt import (
    InterruptHandle,
    continuation_interrupt_scope,
    interrupt_by_name,
    interrupt_shield,
    is_interrupted,
    register_interrupt_callback,
    register_interrupt_wakeup,
    register_interruptible,
    set_interrupt,
)
from agent_py_agent.agent.conversation.control_commands import conversation_request_interrupt_name
from agent_py_agent.agent.gateway_parts import (
    GatewayAskParams,
    gateway_paths,
    request_worker,
    submit_gateway_ask,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_worker import _finish_claimed_gateway_request
from agent_py_agent.agent.gateway_parts.terminal_closeout_intent import read_terminal_closeout
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_pool import check_read_cancelled
from agent_py_agent.tests.test_local_store_gateway_recovery import (
    _ensure_gateway_dirs,
    _make_recovery_agent,
)


def _in_thread(body):
    """在一个新线程里跑 body，把断言失败带回调用线程。"""
    outcome = {}

    def run():
        try:
            outcome["value"] = body()
        except BaseException as error:  # noqa: BLE001 测试把线程内失败原样带回。
            outcome["error"] = error

    thread = threading.Thread(target=run, name="s13-shield")
    thread.start()
    thread.join(30)
    assert not thread.is_alive()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def test_shield_hides_a_real_interrupt_nests_and_restores_it_on_exit():
    def body():
        with register_interruptible("s13-shield-unit"):
            assert interrupt_by_name("s13-shield-unit")
            assert is_interrupted()
            with interrupt_shield():
                assert not is_interrupted()
                with interrupt_shield():
                    assert not is_interrupted()
                assert not is_interrupted()
            # 屏蔽不改写真实中断位：退出后原样可见。
            assert is_interrupted()
            assert interrupt._INTERRUPT_SHIELD.get() is None
            set_interrupt(False)

    _in_thread(body)


def test_shield_registers_no_callback_or_wakeup_and_a_later_stop_reaches_none():
    def body():
        calls, wake = [], threading.Event()
        set_interrupt(True)
        try:
            with interrupt_shield():
                with register_interrupt_callback(lambda: calls.append("early")), register_interrupt_wakeup(wake):
                    set_interrupt(True)
                    assert calls == [] and not wake.is_set()
                assert threading.get_ident() not in interrupt._interrupt_callbacks
                assert threading.get_ident() not in interrupt._thread_wakeups
            # 域外的新登记立刻看到真实中断。
            with register_interrupt_callback(lambda: calls.append("outside")), register_interrupt_wakeup(wake):
                assert calls == ["outside"] and wake.is_set()
        finally:
            set_interrupt(False)

    _in_thread(body)


def test_shield_detaches_the_continuation_handle_and_the_cancellation_token():
    handle, token = InterruptHandle(), CancellationToken()
    handle.cancel()
    token.cancel("business stop")
    with continuation_interrupt_scope(handle), bind_cancellation_token(token):
        assert is_interrupted() and cancellation_requested()
        with interrupt_shield():
            assert not is_interrupted() and not cancellation_requested()
            raise_if_cancelled()
            check_read_cancelled()
            # 域内 copy_context 出去的 worker 也看不到业务取消。
            context = contextvars.copy_context()
            assert _in_thread(lambda: context.run(lambda: (is_interrupted(), cancellation_requested()))) == (
                False, False)
        assert is_interrupted() and cancellation_requested()
        with pytest.raises(ToolCancelled):
            check_read_cancelled()


def test_shield_covers_only_the_thread_that_entered_it():
    worker_ready, release, seen = threading.Event(), threading.Event(), []

    def worker():
        with register_interruptible("s13-shield-other"):
            worker_ready.set()
            assert release.wait(10)
            seen.append(is_interrupted())

    with interrupt_shield():
        # 3.14t 的新线程默认继承创建者上下文；这里显式复制上下文模拟继承，屏蔽仍不能跟进去。
        context = contextvars.copy_context()
        thread = threading.Thread(target=context.run, args=(worker,), name="s13-shield-other")
        thread.start()
        assert worker_ready.wait(10)
        assert interrupt_by_name("s13-shield-other")
        release.set()
        thread.join(10)
    assert seen == [True]


def test_explicit_handle_wakeup_still_fires_inside_the_shield():
    handle, wake = InterruptHandle(), threading.Event()
    with interrupt_shield(), register_interrupt_wakeup(wake, handle=handle):
        handle.cancel()
        assert wake.is_set()


@pytest.fixture
def observed_commit(monkeypatch):
    """在终态提交前放一个现场同款的中断观察点。

    现场 40 条延期都是收尾里可取消的只读 SQLite 预约（sqlite_pool.check_read_cancelled）抛出的 InterruptedError；
    这里在归档入口先调用同一个观察点，再交给原归档。
    """
    real = request_worker.archive_request
    observed = []

    def archive(*args, **kwargs):
        sqlite_pool.check_read_cancelled()
        observed.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(request_worker, "archive_request", archive)
    return observed


def _claimed(tmp_path, count=1):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    claims = []
    for index in range(count):
        _request_id, inbox, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt=f"s13-{index}", save=False))
        claim = claim_request(paths, inbox)
        assert claim is not None
        claims.append(claim)
    return agent, paths, claims


def _interrupted_response(request_id):
    return {"id": request_id, "ok": False, "status": "interrupted", "error_code": "INTERRUPTED",
            "response": "已停止"}


def _finish_after_stop(paths, claim):
    """在原请求的停止名下立旗后再发布，等同于 /stop 先于终态发布到达。"""
    name = conversation_request_interrupt_name(claim.request_id)
    with register_interruptible(name):
        assert interrupt_by_name(name) and is_interrupted()
        try:
            _finish_claimed_gateway_request(
                paths, claim.path, claim.request_id, _interrupted_response(claim.request_id),
                expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
            )
            # 收尾域退出后，真实停止仍对本线程可见。
            return is_interrupted()
        finally:
            set_interrupt(False)


def _deferral_reports(capsys):
    return capsys.readouterr().err.count("defer_gateway_terminal_closeout")


def test_stop_before_publish_still_settles_the_retained_terminal(tmp_path, capsys, observed_commit):
    _agent, paths, (claim,) = _claimed(tmp_path)
    request = read_json_file(claim.path)
    assert _in_thread(lambda: _finish_after_stop(paths, claim)) is True
    assert len(observed_commit) == 1
    canonical = read_json_file(paths.terminal / claim.path.name)
    assert canonical["terminal_response"]["status"] == "interrupted"
    assert canonical["terminal_response"]["error_code"] == "INTERRUPTED"
    assert (canonical["id"], canonical["execution_attempt_id"]) == (claim.request_id, claim.execution_attempt_id)
    assert not claim.path.exists()
    assert read_terminal_closeout(paths, request) is None
    assert _deferral_reports(capsys) == 0
    assert not list((paths.root / "terminal_closeout_due").glob("*.json"))


def test_fifteen_concurrent_stops_settle_without_a_deferral(tmp_path, capsys, observed_commit):
    _agent, paths, claims = _claimed(tmp_path, 15)
    with ThreadPoolExecutor(max_workers=15, thread_name_prefix="s13-stop") as pool:
        results = list(pool.map(lambda claim: _finish_after_stop(paths, claim), claims))
    assert results == [True] * 15 and len(observed_commit) == 15
    assert _deferral_reports(capsys) == 0
    assert not list(paths.processing.glob("*.json"))
    assert all((paths.terminal / claim.path.name).is_file() for claim in claims)
    assert not list((paths.root / "terminal_closeout_due").glob("*.json"))
