"""子代理创建、容量预留与 Gateway 收口之间的真实文件锁序。"""
from __future__ import annotations

import ast
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.concurrency.lock_order import LockLevel
from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.subagents import coordination
from agent_py_agent.tests.test_subagent_coordination import _finish, _start


@contextmanager
def _held_elsewhere(guard):
    acquired, release = threading.Event(), threading.Event()

    def hold():
        with guard:
            acquired.set()
            assert release.wait(5)

    job = _start(hold)
    try:
        assert acquired.wait(2)
        yield release
    finally:
        release.set()
        _finish(job)


@pytest.mark.parametrize("root", ["", "active-root"])
def test_creation_guard_takes_nonblocking_or_waits_as_requested(tmp_path, root):
    def guard(**options):
        if root:
            return coordination.subagent_root_creation_guard(tmp_path, root, **options)
        return coordination.subagent_creation_guard(tmp_path, **options)

    with _held_elsewhere(guard()):
        started = time.monotonic()
        with pytest.raises(coordination.SubagentCreationGuardBusy), guard(blocking=False):
            pytest.fail("争用的创建锁不能进入临界区")
        assert time.monotonic() - started < 0.5

    with _held_elsewhere(guard()) as release:
        timer = threading.Timer(0.3, release.set)
        timer.start()
        try:
            started = time.monotonic()
            with guard():
                assert time.monotonic() - started >= 0.2
        finally:
            timer.join(2)
            assert not timer.is_alive()


def test_reentrant_guard_does_not_trylock_again(tmp_path, monkeypatch):
    original = coordination.locked_json_path
    calls = []

    def record(path, **kwargs):
        calls.append(kwargs)
        return original(path, **kwargs)

    monkeypatch.setattr(coordination, "locked_json_path", record)
    with coordination.subagent_creation_guard(tmp_path):
        with coordination.subagent_creation_guard(tmp_path, blocking=False):
            pass
    assert calls == [{"category": LockLevel.CG}]


def test_creation_guard_does_not_reclassify_body_blocking_io_error(tmp_path):
    error = BlockingIOError("业务体失败不是 CG 竞争")
    with pytest.raises(BlockingIOError) as caught:
        with coordination.subagent_creation_guard(tmp_path, blocking=False):
            raise error
    assert caught.value is error


def test_abba_pair_completes(tmp_path):
    from agent_py_agent.agent.subagents.services.persistence.owner_capacity import (
        OwnerCapacityUnavailable,
        _owner_transaction,
    )

    owner = tmp_path / "owner"
    owner.mkdir()
    workspace = tmp_path / "work"
    has_owner, has_root, first_refused = threading.Event(), threading.Event(), threading.Event()

    def owner_first():
        with _owner_transaction(owner):
            has_owner.set()
            assert has_root.wait(2)
            with coordination.subagent_root_creation_guard(workspace, "r"):
                assert first_refused.is_set()
        return "owner-complete"

    def root_first():
        with coordination.subagent_root_creation_guard(workspace, "r"):
            has_root.set()
            assert has_owner.wait(2)
            with pytest.raises(OwnerCapacityUnavailable), _owner_transaction(owner):
                pytest.fail("持有根创建锁时不可反向等待已占用的 owner 预留锁")
            first_refused.set()
        with _owner_transaction(owner):
            return "root-complete"

    a = _start(owner_first)
    b = _start(root_first)
    assert _finish(a) == "owner-complete"
    assert _finish(b) == "root-complete"


def test_retry_creation_guard_busy_has_bounded_backoff_and_reraises(monkeypatch):
    from agent_py_agent.agent.subagents.coordination import SubagentCreationGuardBusy

    clock, delays = [0.0], []
    error = SubagentCreationGuardBusy("busy")

    def sleep(delay):
        assert 0 < delay <= 1.0
        delays.append(delay)
        clock[0] += delay

    def busy():
        raise error

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(SubagentCreationGuardBusy) as caught:
        request_worker._retry_on_creation_guard_busy(busy)
    assert caught.value is error
    assert delays[:6] == [0.05, 0.1, 0.2, 0.4, 0.8, 1.0]
    assert clock[0] == pytest.approx(30.0)


def test_close_claimed_parent_capabilities_retries_on_busy(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.io import read_json_file
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents import manager as manager_module
    from agent_py_agent.agent.subagents.services.lifecycle import RecordCapabilityRequestParams

    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo"), tmp_path / "workspace")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    parent, request_path, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="parent turn", save=False))
    claim = claim_request(paths, request_path)
    assert claim is not None
    child_task = agent.subagents.create_run(goal="exact duty", parent_id=parent, root_id=parent, depth=1, role="worker")
    child = child_task.id
    request_id = agent.subagents.lifecycle.record_capability_request(child, RecordCapabilityRequestParams(
        problem="need permission", needed_capability="filesystem", requested_tools=["write_file"])).id

    def block(current):
        current.status, current.failure_type, current.runner_active_attempt_id = "BLOCKED", "capability_request", ""

    agent.subagents.mutate(child, block)
    original_guard = manager_module.subagent_creation_guard
    original_write = request_worker.write_json_file_atomic
    attempts, first_proofs = [], []

    @contextmanager
    def busy_twice(workspace, *, blocking=True):
        attempts.append(True)
        if len(attempts) <= 2:
            assert "capability_closeout" not in read_json_file(claim.path)
            raise coordination.SubagentCreationGuardBusy(str(workspace))
        with original_guard(workspace, blocking=blocking):
            yield

    def write(path, payload):
        if path == claim.path and "capability_closeout" not in read_json_file(path):
            first_proofs.append(payload["capability_closeout"]["terminal_response"].copy())
        return original_write(path, payload)

    monkeypatch.setattr(manager_module, "subagent_creation_guard", busy_twice)
    monkeypatch.setattr(request_worker, "write_json_file_atomic", write)
    response = {"id": claim.request_id, "status": "done", "ok": True, "response": "原终答"}
    request_worker._close_claimed_parent_capabilities(paths, claim.path, claim.request_id,
        response, agent, claim.execution_attempt_id, claim.lease_epoch)
    request_worker._close_claimed_parent_capabilities(paths, claim.path, claim.request_id,
        response, agent, claim.execution_attempt_id, claim.lease_epoch)
    proof = read_json_file(claim.path)["capability_closeout"]
    assert first_proofs == [response]
    assert len(attempts) >= 4
    assert proof["acknowledged"] is True and proof["requests"] == {child: [request_id]}
    current = agent.subagents.load(child)
    assert current.status == "CANCELLED" and current.capability_requests[0].status == "CLOSED"


def _assert_creation_guard_first(relative_path, function_name, protected):
    source = (Path(__file__).resolve().parents[1] / "agent" / relative_path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    matches = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
               and node.name == function_name]
    assert len(matches) == 1
    function = matches[0]
    # session_task_stop 保留原可选 guard()/nullcontext()；解析真实别名，不靠函数名白名单豁免。
    aliases = {target.id for node in ast.walk(function) if isinstance(node, ast.Assign)
               and isinstance(node.value, ast.Call) and ast.unparse(node.value.func) == "getattr"
               and len(node.value.args) > 1 and isinstance(node.value.args[1], ast.Constant)
               and node.value.args[1].value == "creation_guard"
               for target in node.targets if isinstance(target, ast.Name)}

    def creation(expression):
        return any(isinstance(node, ast.Call) and ("creation_guard" in ast.unparse(node.func)
                   or isinstance(node.func, ast.Name) and node.func.id in aliases)
                   for node in ast.walk(expression))

    positions = []
    for node in sorted((node for node in ast.walk(function) if isinstance(node, ast.With)),
                       key=lambda node: node.lineno):
        for index, item in enumerate(node.items):
            text = ast.unparse(item.context_expr)
            if creation(item.context_expr):
                positions.append((node.lineno, index, "creation"))
            elif any(name in text for name in protected):
                positions.append((node.lineno, index, "protected"))
    assert positions and positions[0][2] == "creation", (function_name, positions)
    assert any(row[2] == "protected" for row in positions)

    # 不仅检查文本先后：每个受保护的 with 都必须实际处于外层 CG 的作用域。
    def check_scope(node, depth):
        if isinstance(node, ast.With):
            for item in node.items:
                if creation(item.context_expr):
                    depth += 1
                elif any(name in ast.unparse(item.context_expr) for name in protected):
                    assert depth, (function_name, node.lineno, ast.unparse(item.context_expr))
        for child in ast.iter_child_nodes(node):
            check_scope(child, depth)

    check_scope(function, 0)


@pytest.mark.parametrize("relative_path,function_name", [
    ("gateway_parts/control_service.py", "_stop_unpromoted_main"),
    ("gateway_parts/control_service.py", "_prepare_main_task_stop"),
    ("gateway_parts/session_task_stop.py", "stop_business_session_task"),
    ("scheduler/control.py", "cancel_scheduled_task"),
])
def test_stop_paths_take_creation_guard_first(relative_path, function_name):
    _assert_creation_guard_first(relative_path, function_name,
        ("transition_guard", "background_stop_guard", "locked_file_transition"))


@pytest.mark.parametrize("guard_available", [False, True])
def test_business_stop_optional_creation_guard_precedes_task_guard(monkeypatch, guard_available):
    from agent_py_agent.agent.gateway_parts import session_task_stop

    events = []
    stop = ValueError("已进入原 task guard，结束探针")

    @contextmanager
    def task_guard(_task_id):
        events.append("task")
        raise stop
        yield

    @contextmanager
    def creation_guard():
        events.append("creation")
        yield

    task = SimpleNamespace(target_thread_id="thread")
    subagents = SimpleNamespace()
    if guard_available:
        subagents.creation_guard = creation_guard
    agent = SimpleNamespace(subagents=subagents,
        conversation_store=SimpleNamespace(tasks=SimpleNamespace(transition_guard=task_guard)))
    monkeypatch.setattr(session_task_stop, "_business_stop_target",
        lambda *_args: (None, task, None, "root", None, None, False))
    with pytest.raises(ValueError) as caught:
        session_task_stop.stop_business_session_task(agent, task)
    assert caught.value is stop
    assert events == (["creation", "task"] if guard_available else ["task"])


def test_f1_stop_reads_binding_before_entering_goal_guard(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import control_service
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    repo = RuntimeRepository(tmp_path / "runtime.db")
    original = repo.record_run_creation(
        owner_id="owner", conversation_task_id="task", run_id="main", thread_id="thread", role="main",
    )

    held, events = [], []
    stop = ValueError("已进入原 GG，结束锁序探针")
    linked, scope = object(), SimpleNamespace(metadata={})

    @contextmanager
    def creation_guard():
        held.append("CG")
        events.append("CG")
        try:
            yield
        finally:
            held.pop()

    def fresh_binding(record, selected_scope):
        assert record is linked and selected_scope is scope
        assert held == ["CG"]
        events.append("binding")
        return {
            "task_id": "task", "run_id": "main",
            "agent_run_id": original["agent_run_id"], "attempt_id": original["attempt_id"],
        }

    fresh = Mock(side_effect=fresh_binding)

    @contextmanager
    def goal_guard(thread_id):
        assert thread_id == "thread"
        fresh.assert_called_once_with(linked, scope)
        events.append("GG")
        raise stop
        yield

    agent = SimpleNamespace(
        subagents=SimpleNamespace(creation_guard=creation_guard, runtime_db=repo),
        conversation_store=SimpleNamespace(goals=SimpleNamespace(transition_guard=goal_guard)),
    )
    active = SimpleNamespace(payload={"conversation_thread_id": "thread"}, linked_request=linked)
    monkeypatch.setattr(control_service, "_fresh_stop_runtime_binding", fresh)
    with pytest.raises(ValueError) as caught:
        control_service._prepare_main_task_stop(agent, active, "task", scope)
    assert caught.value is stop
    assert events == ["CG", "binding", "GG"] and held == []
