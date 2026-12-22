"""同一请求真实领取、续片、关门与接班；网络由脚本模型替代，外部操作只计数。"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.agent_core import _tool_loop_service as loop
from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry
from agent_py_agent.agent.backends import ProviderTransientError
from agent_py_agent.agent.concurrency.interrupt import is_interrupted, wait_interruptibly
from agent_py_agent.agent.conversation import compact, store_claims
from agent_py_agent.agent.gateway_parts import (
    daemon_metadata,
    queue_service,
    read_json_file,
    recover_gateway_processing_requests,
    recovery,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_runtime_policy,
    runtime_snapshot_for_model_specs,
)
from agent_py_agent.tests.test_decisive_gateway_stop_restart import (
    _ask,
    _owner_agent,
    _Wire,
    http,
)
from agent_py_agent.tests.test_w3_bulkhead_effect_and_im_deferral import _seed_runtime_attempt

_UNCERTAIN = {"side_effect", "model_proposes_tool", "stop_during_check"}


def _recover(paths, successor):
    return recover_gateway_processing_requests(
        paths, startup=True, max_attempts=2, timeout_seconds=900, agent=successor, planned_restart=True)


def _drive(agent, paths, claim, turns):
    result = turns.submit(claim, lambda: request_worker._process_claimed_gateway_request_path_steps(
        agent, paths, claim.path, "restart-fixture", claim=claim), owner_key="fixture")
    try:
        assert result.result(timeout=60) is True
    finally:
        turns.drain(cancel_active=True).result(timeout=60)


def _lose_receipt(request, claim, effects, stop):
    # 真实操作账已过 handler start 围栏；唯一模拟副作用是向本测试自己的列表追加一项。
    authority = read_json_file(claim.path)["runtime_authority"]
    repo = request.agent.subagents.runtime_db
    row = repo.create_tool_operation(agent_run_id=authority["agent_run_id"], attempt_id=authority["attempt_id"],
                                     operation_type="fixture_delivery")
    repo.mark_operation_executing(row["operation_id"])
    effects.append(row["operation_id"])
    stop()
    wait_interruptibly(0)


def _interrupt_phase(monkeypatch, phase, claim, turns, effects, observed):
    original_generate = loop.generate_model_response_steps

    def stop():
        observed.append(phase)
        if phase == "user":
            update_json_file_atomic(claim.path, lambda row: queue_service.mark_request_stopping_payload(
                row, user_id="fixture", now=time.time()))
        elif phase == "fence":
            update_json_file_atomic(claim.path, lambda row: dict(row, tool_stop_fence="stop-fixture"))
        turns.drain(cancel_active=True)

    def outage():
        raise ProviderTransientError("synthetic unavailable")

    def waiting(_delay):
        stop()
        wait_interruptibly(0)

    if phase == "in_read":
        def fixture_list(_tool, params):
            assert params.get("path") == "."
            effects.append("fixture_read")
            stop()
            return ToolHandlerOutcome("list_files", True, "合成只读目录")

        monkeypatch.setattr(ListFilesTool, "execute", fixture_list)

    def before_model(request):
        if phase in {"between_rounds", "in_read"} and request.tool_rounds == 0:
            return (yield from original_generate(request))
        if phase == "provider_retry":
            retry.run_with_provider_transient_auto_resume(outage)
        elif phase == "compact":
            def check():
                stop()
                return is_interrupted()

            compact._select_compact_partition(SimpleNamespace(agent=request.agent, interrupt_check=check),
                                              [((), ()), ((), ())], ())
        elif phase in _UNCERTAIN:
            _lose_receipt(request, claim, effects, stop)
        else:
            stop()
            wait_interruptibly(0)
        raise AssertionError("预期在本次调用或工具检查点中断")

    monkeypatch.setattr(loop, "generate_model_response_steps", before_model)
    monkeypatch.setattr(retry, "wait_interruptibly", waiting)
    monkeypatch.setattr(retry, "provider_transient_retry_delays", lambda _policy=None: (0.1,))


@pytest.mark.parametrize("phase,owner", [
    ("provider_retry", "tui"), ("compact", "feishu"), ("between_rounds", "tui"),
    ("side_effect", "tui"), ("side_effect", "feishu"), ("user", "tui"), ("fence", "feishu"),
    ("in_read", "feishu"), ("late_user", "tui"), ("model_proposes_tool", "feishu"), ("stop_during_check", "tui"),
])
def test_shutdown_receipt_and_same_turn_resume(tmp_path, monkeypatch, caplog, phase, owner):
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    rid, pending, _ = _ask(paths, agent, owner, "接着核对测试记录")
    claim = claim_request(paths, pending)
    assert claim is not None
    name = claim.path.name
    effects, observed = [], []
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=4) as pool:
        turns = GatewayRequestContinuations(pool)
        patch.setattr(http, "post_json", _Wire("tool" if phase in {"between_rounds", "in_read"} else None))
        _interrupt_phase(patch, phase, claim, turns, effects, observed)
        _drive(agent, paths, claim, turns)
    assert observed == [phase]
    if phase == "in_read":
        assert effects == ["fixture_read"]
    assert "GATEWAY_REQUEST_UNKNOWN_ERROR" not in caplog.text
    monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    successor = _owner_agent(tmp_path, owner)
    if phase == "late_user":
        assert read_json_file(claim.path)["interruption_reason"] == "gateway_shutdown"
        update_json_file_atomic(claim.path, lambda row: queue_service.mark_request_stopping_payload(
            row, user_id="fixture", now=time.time()))
    if phase in ("user", "fence", "late_user"):
        assert _recover(paths, successor)["requeued"] == 0
        terminal = read_json_file(paths.terminal / name)["terminal_response"]
        assert terminal["status"] == "interrupted" and terminal["interruption_reason"] == "request_cancelled"
        assert not pending.exists()
        return
    before = read_json_file(claim.path)
    assert before["interruption_reason"] == "gateway_shutdown"
    assert before["status"] == "processing" and not (paths.terminal / name).exists()
    assert _recover(paths, successor)["requeued"] == 1
    assert _recover(paths, successor)["requeued"] == 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        acquired = [item for item in pool.map(lambda _: claim_request(paths, pending), range(2)) if item]
    [replacement] = acquired
    assert replacement.request_id == rid and replacement.lease_epoch == 2
    assert claim_request(paths, pending) is None
    # 第一次接班刚领取，又重启一次；旧绑定、工具账和线程必须原样交接。
    if phase == "side_effect":
        assert _recover(paths, successor)["requeued"] == 1
        replacement = claim_request(paths, pending)
        assert replacement and replacement.lease_epoch == 3
    if phase == "stop_during_check":
        # 已接手但只做说明的无工具模型也会遇到第二次关门；本次迟到的模型答复不能取得执行权。
        with ThreadPoolExecutor(max_workers=4) as pool:
            turns = GatewayRequestContinuations(pool)
            pause = _Wire(None)

            def interrupted_check(request):
                reply = pause(request)
                if pause.main_calls:
                    assert not request.payload.get("tools")
                    turns.drain(cancel_active=True)
                return reply

            monkeypatch.setattr(http, "post_json", interrupted_check)
            _drive(successor, paths, replacement, turns)
        assert pause.main_calls == 1
        assert read_json_file(replacement.path)["runtime_authority"] == before["runtime_authority"]
        assert _recover(paths, successor)["requeued"] == 1
        replacement = claim_request(paths, pending)
        assert replacement and replacement.lease_epoch == 3
        # 这一代只拿到运输，还没接管车道就离开。前两代的独立证据仍须保留。
        assert _recover(paths, successor)["requeued"] == 1
        replacement = claim_request(paths, pending)
        assert replacement and replacement.lease_epoch == 4
        marker = read_json_file(replacement.path)["active_turn_recovery"]
        assert marker["runtime_predecessor"]["lease_epoch"] == 1
        assert marker["lane_predecessor"]["lease_epoch"] == 2
        assert marker["dead_lease_epoch"] == 3
    wire = _Wire("tool" if phase == "model_proposes_tool" else None)
    bodies = []

    def answer(request):
        assert not wire.main_calls, "已经收到核对答复，不得又发起一次模型或工具循环"
        reply = wire(request)
        if wire.main_calls:
            bodies.append(request.payload)
        return reply

    monkeypatch.setattr(http, "post_json", answer)
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(successor, paths, replacement, GatewayRequestContinuations(pool))
    record = read_json_file(paths.terminal / name)
    terminal = record["terminal_response"]
    assert wire.main_calls == 1 and terminal["ok"], terminal.get("error_code")
    if phase != "model_proposes_tool":
        assert "RESUMED" in terminal["response"]
    else:
        assert "没有重复操作" in terminal["response"]
    assert "重启" in terminal["channel_delivery"]["host_notices"][0]["text"]
    assert record["conversation_claim"]["thread_id"] == before["conversation_claim"]["thread_id"]
    assert record["id"] == rid and record.get("owner_id") == before.get("owner_id")
    assert request_worker._resolve_request_owner_identity(successor, record) == (
        request_worker._resolve_request_owner_identity(agent, before))
    if phase in _UNCERTAIN:
        assert len(effects) == 1
        repo = recovery._model_wait_runtime_repo(before, successor)
        with repo._runtime_connection() as conn:
            started = conn.execute(
                "SELECT operation_id FROM tool_operations WHERE agent_run_id=? AND handler_started_at>0",
                (before["runtime_authority"]["agent_run_id"],),
            ).fetchall()
        assert [item[0] for item in started] == effects
        assert not bodies[-1].get("tools")
        assert "结果未知" in json.dumps(bodies[-1], ensure_ascii=False)
        assert "结果未知" in terminal["response"]
        assert terminal["side_effect_state"] == "unknown"
        assert record["runtime_authority"] == before["runtime_authority"]
    assert _recover(paths, successor)["requeued"] == 0
    assert not pending.exists() and not claim.path.exists()
    assert "GATEWAY_REQUEST_UNKNOWN_ERROR" not in caplog.text


@pytest.mark.parametrize("owner", ("tui", "feishu"))
def test_a_turn_waiting_for_its_restart_is_not_taken_for_cancelled(tmp_path, monkeypatch, owner):
    """12-22 实测：普通重启后，已经写过文件的问题回来的是“已暂停处理”。它排队等续跑的几秒里，后台清点把任务收成了取消。"""
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    services = agent.home_paths.root / "owners/local/main/workspace/runtime/services"
    services.mkdir(parents=True, exist_ok=True)
    (services / "gateway").symlink_to(paths.root)  # 夹具另配了网关目录；正式安装就在这里
    rid, pending, _ = _ask(paths, agent, owner, "把这一行存成文件")
    claim = claim_request(paths, pending)
    wire = _Wire("tool")

    def write_one_file(request):
        reply = wire(request)
        for call in reply["choices"][0]["message"].get("tool_calls", ()):
            if call["function"]["name"] == "list_files":
                call["function"] = {"name": "write_file", "arguments": json.dumps({"path": "note.txt", "content": "一行"})}
        return reply

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=4) as pool:
        turns = GatewayRequestContinuations(pool)
        patch.setattr(http, "post_json", write_one_file)
        _interrupt_phase(patch, "between_rounds", claim, turns, [], [])
        _drive(agent, paths, claim, turns)
    monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    successor = _owner_agent(tmp_path, owner)
    assert _recover(paths, successor)["requeued"] == 1
    link, = tmp_path.rglob(f"conversations/tasks/{rid}.json")

    def look_through_unfinished_tasks():
        scan = owner_wake_discovery.unfinished_task_ids_slice(link.parents[6], entry_limit=100_000, time_budget=60)
        assert (scan.complete, scan.task_ids) == (True, ())
        return json.loads(link.read_text(encoding="utf-8"))["status"]

    assert look_through_unfinished_tasks() == "active"
    replacement = claim_request(paths, pending)
    assert look_through_unfinished_tasks() == "active"
    monkeypatch.setattr(http, "post_json", _Wire(None))
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(successor, paths, replacement, GatewayRequestContinuations(pool))
    terminal = read_json_file(paths.terminal / f"{rid}.json")["terminal_response"]
    assert terminal["ok"] and "RESUMED" in terminal["response"], terminal.get("error_code")
    assert look_through_unfinished_tasks() == "completed"


def test_saved_effect_label_cannot_replace_a_pure_read_contract(tmp_path):
    # 只有合成历史行。即使行中记录 resolved_effect=read_only 也必须以宿主的明确静态声明为准。
    repo, _ = _seed_runtime_attempt(tmp_path / "facts.db", "fixture", ops=[("read_file", "SUCCEEDED")])
    model = make_test_model_spec("read_file", input_schema={
        "type": "object", "properties": {"mode": {"type": "string"}}, "additionalProperties": False,
    })
    plain = make_test_runtime_policy()

    def accepts(policy):
        snapshot = runtime_snapshot_for_model_specs((model,), policies={"read_file": policy})
        agent = SimpleNamespace(runtime_db=repo, tools=SimpleNamespace(runtime_snapshot=lambda: snapshot))
        return recovery._model_wait_has_no_mutating_operations("fixture", {}, SimpleNamespace(agent=agent))

    assert accepts(plain)
    conditional = replace(plain.effect_resolver, by_parameter_combinations=(((("mode", "update"),), "mutating"),))
    for policy in (
        make_test_runtime_policy("mutating"), replace(plain, mutates_workspace=True),
        replace(plain, allow_delegated_read_only=False), replace(plain, effect_resolver=conditional),
        make_test_runtime_policy(effect_by_parameter=(("mode", (("update", "mutating"),)),)),
    ):
        assert not accepts(policy)
