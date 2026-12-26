"""合成 owner 上的物理调用边界：无网络，SQLite 只读探针不占准入槽。"""
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as main
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.concurrency.retry import bind_retry_remaining
from agent_py_agent.agent.conversation import auxiliary_model_call as aux
from agent_py_agent.agent.io.sqlite_scope import current_connection_scope, sqlite_connection_scope
from agent_py_agent.agent.llm_scale import hot_path
from agent_py_agent.agent.runtime_db.operations import _model_attempt_name, model_transport_scope
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    retire_idle_runtime_connections,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import RuntimeWriteFence


@pytest.fixture
def turn(tmp_path, monkeypatch, request):
    owner = getattr(request, "param", "local/main")
    repo = RuntimeRepository(tmp_path / "runtime.db")
    task = repo.create_task(owner_id=owner, thread_id="thread")
    run = repo.create_task_run(task_id=task["task_id"])
    root = repo.create_agent_run(task_run_id=run["task_run_id"])["agent_run_id"]
    attempt = repo.create_attempt(root)["attempt_id"]
    agent = SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo), backend=SimpleNamespace(name="echo"))
    monkeypatch.setenv("LLM_MAX_INFLIGHT", "1")
    monkeypatch.setattr(hot_path, "_RESOLVED", False)
    monkeypatch.setattr(hot_path, "_LIMITER", None)
    try:
        yield SimpleNamespace(repo=repo, root=("thread", root, attempt), attempt=attempt, agent=agent,
                              name=_model_attempt_name(repo, attempt), limiter=hot_path._limiter())
    finally:
        retire_idle_runtime_connections(repo.db_path)


def _count_connect(monkeypatch):
    original = sqlite3.connect
    connections = []

    def connect(*args, **kwargs):
        connections.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return connections


def _physical_call(turn, monkeypatch, auxiliary, callback):
    # 只替换发送/记账末端；调用前的作用域、数据库和实际并发闸均走生产路径。
    if auxiliary:
        request = aux.AuxiliaryModelCallRequest(turn.agent, "probe", attempt_id=turn.attempt)
        call = aux._AuxiliaryCallRef(None, "probe", aux.AuxiliaryTimeoutPlan())
        monkeypatch.setattr(aux, "_call_backend", lambda *_a, **_kw: callback())
        return lambda: aux._invoke_auxiliary_generate(request, None, call)
    state = SimpleNamespace(agent=turn.agent, params=SimpleNamespace(attempt_id=turn.attempt),
                            liveness=main._CallLiveness(), ledger=None, call_id="probe")
    monkeypatch.setattr(main, "_register_call_before_send", lambda *_: None)
    monkeypatch.setattr(main, "_do_backend_generate", lambda *_: callback())
    return lambda: main._invoke_backend_generate(turn.agent.backend, "probe", state)


@pytest.mark.parametrize("turn", ["local/main", "feishu/probe"], indirect=True)
def test_committed_stop_precedes_registration(turn, monkeypatch):
    assert turn.repo.publish_thread_stop([turn.root], "receipt")
    opens = _count_connect(monkeypatch)
    handle = interrupt.InterruptHandle()
    try:
        for continuation in (None, handle):
            with interrupt.continuation_interrupt_scope(continuation), pytest.raises(InterruptedError):
                with model_transport_scope(turn.agent, turn.attempt):
                    pytest.fail("stopped attempt admitted")
            assert not interrupt.is_interruptible_registered(turn.name)
    finally:
        interrupt.close_continuation_interrupt(handle)
    assert not opens


def test_persisted_stop_remembered_after_first_read(turn, monkeypatch):
    with turn.repo._runtime_connection() as conn:
        conn.execute("INSERT INTO thread_stop_fences VALUES (?, ?, ?)", (turn.attempt, "thread", "receipt"))
        conn.commit()
    opens = _count_connect(monkeypatch)
    for _ in range(2):
        with pytest.raises(InterruptedError), model_transport_scope(turn.agent, turn.attempt):
            pytest.fail("persisted stop not respected")
        assert not interrupt.is_interruptible_registered(turn.name)
    assert len(opens) == 1


@pytest.mark.parametrize("auxiliary", [False, True])
def test_fence_short_borrow_precedes_slot(turn, monkeypatch, auxiliary):
    observed = []
    execute = RuntimeWriteFence.execute

    def watch(conn, sql, *args, **kwargs):
        if "FROM thread_stop_fences" in sql:
            observed.append((turn.limiter.in_flight(), execute(conn, "PRAGMA busy_timeout").fetchone()[0]))
        return execute(conn, sql, *args, **kwargs)

    def callback():
        assert turn.limiter.in_flight() == 1 and not outer.entries
        return ModelResponse(backend="echo", text="ok")

    call = _physical_call(turn, monkeypatch, auxiliary, callback)
    monkeypatch.setattr(RuntimeWriteFence, "execute", watch)
    opens = _count_connect(monkeypatch)
    with sqlite_connection_scope(enabled=True):
        outer = current_connection_scope()
        for _ in range(5):
            assert call().text == "ok"
    assert observed == [(0, 250)] * 5
    assert len(opens) == 1 and turn.limiter.in_flight() == 0


@pytest.mark.parametrize("auxiliary", [False, True])
def test_fence_refusal_never_enters_slot(turn, monkeypatch, auxiliary):
    rejected = RuntimeDatabaseDeferred("connection_generation_conflict")
    probes = []

    def refuse(**_kwargs):
        probes.append(turn.limiter.in_flight())
        raise rejected

    monkeypatch.setattr(turn.repo, "_kept_read_connection", refuse)
    call = _physical_call(turn, monkeypatch, auxiliary, lambda: pytest.fail("unverified attempt admitted"))
    with pytest.raises(RuntimeDatabaseDeferred) as exc:
        call()
    assert exc.value is rejected and probes == [0]
    assert not interrupt.is_interruptible_registered(turn.name) and turn.limiter.in_flight() == 0


@pytest.mark.parametrize("auxiliary", [False, True])
@pytest.mark.parametrize("decision", ["stop", "refresh"])
def test_registered_during_slot_wait(turn, monkeypatch, auxiliary, decision):
    original_wait = turn.limiter._condition.wait
    registered, outcome = [], []
    reads = []
    borrow = turn.repo._kept_read_connection

    def observe(**kwargs):
        reads.append(turn.limiter.in_flight())
        return borrow(**kwargs)

    def complete():
        assert decision == "refresh"
        return ModelResponse(backend="echo", text="ok")

    def wait(*args, **kwargs):
        registered.append(interrupt.is_interruptible_registered(turn.name))
        return original_wait(*args, **kwargs)

    def invoke():
        try:
            outcome.append(call())
        except BaseException as error:
            outcome.append(error)

    monkeypatch.setattr(turn.limiter._condition, "wait", wait)
    monkeypatch.setattr(turn.repo, "_kept_read_connection", observe)
    call = _physical_call(turn, monkeypatch, auxiliary, complete)
    worker = threading.Thread(target=invoke)
    try:
        with hot_path.global_llm_admission_slot():
            worker.start()
            deadline = time.monotonic() + 5
            while not registered and not outcome and time.monotonic() < deadline:
                time.sleep(0.005)
            assert registered, outcome
            if decision == "stop":
                assert turn.repo.publish_thread_stop([turn.root], "receipt")
    finally:
        worker.join(5)
    assert not worker.is_alive() and len(outcome) == 1, outcome
    if decision == "stop":
        assert isinstance(outcome[0], InterruptedError), outcome
    else:
        assert outcome[0].text == "ok" and reads == [1, 0]
    assert all(registered) and turn.limiter.in_flight() == 0
    assert not interrupt.is_interruptible_registered(turn.name)


def test_retry_only_after_returning_connection(turn, monkeypatch):
    borrow = turn.repo._kept_read_connection
    checks = []

    def probe(**kwargs):
        checks.append(turn.limiter.in_flight())
        if len(checks) == 1:
            raise RuntimeDatabaseDeferred("connection_capacity", effect_outcome="not_started")
        return borrow(**kwargs)

    monkeypatch.setattr(turn.repo, "_kept_read_connection", probe)
    with model_transport_scope(turn.agent, turn.attempt):
        assert checks == [0, 0]


def test_positive_fifo_keeps_earliest_position_on_duplicate(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(interrupt, "_stopped_names", OrderedDict())
    monkeypatch.setattr(interrupt, "_MAX_STOPPED_NAME_ENTRIES", 2)
    for name in ("a", "b", "a", "c"):
        interrupt.remember_stopped_name(name)
    assert tuple(interrupt._stopped_names) == ("b", "c")


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED])
def test_unavailable_point_query_does_not_admit(turn, monkeypatch, code):
    execute = RuntimeWriteFence.execute
    failures = []

    def unavailable(conn, sql, *args, **kwargs):
        if "FROM thread_stop_fences" in sql:
            error = sqlite3.OperationalError("synthetic unavailable query")
            error.sqlite_errorcode = code
            failures.append(error)
            raise error
        return execute(conn, sql, *args, **kwargs)

    monkeypatch.setattr(RuntimeWriteFence, "execute", unavailable)
    call = _physical_call(turn, monkeypatch, False, lambda: pytest.fail("unverified attempt admitted"))
    with bind_retry_remaining(lambda: 0.01), pytest.raises(sqlite3.OperationalError) as exc:
        call()
    assert len(failures) in (1, 2) and exc.value is failures[-1]
    assert not interrupt.is_interruptible_registered(turn.name) and turn.limiter.in_flight() == 0
