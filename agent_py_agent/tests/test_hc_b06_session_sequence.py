from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import conversation_actor as actor
from agent_py_agent.agent.session.manager import SessionManager
from agent_py_agent.cli import chat
from agent_py_agent.cli.chat_parts.chat_prompt_queue import pop_all_matching
from agent_py_agent.cli.chat_parts.plain_state import ChatJob


@pytest.mark.parametrize("intervening", ["newer_touch", "delete", "recreate"])
def test_late_touch_cannot_overwrite_or_restore_session(tmp_path, monkeypatch, intervening):
    cfg = SimpleNamespace(session_workspace=tmp_path / "sessions", user_id="local")
    first, second = SessionManager(cfg), SessionManager(cfg)
    original = first.create_session(metadata={"version": "original"})
    key = original.session_id
    entered, release = threading.Event(), threading.Event()
    real_lock = first._session_lock

    @contextmanager
    def pause_before_lock(session_id):
        entered.set()
        assert release.wait(10)
        with real_lock(session_id):
            yield

    monkeypatch.setattr(first, "_session_lock", pause_before_lock)
    with ThreadPoolExecutor(max_workers=1) as executor:
        touch = executor.submit(first.touch_session, key, "old")
        try:
            assert entered.wait(10)
            if intervening == "newer_touch":
                update = second.load_session(key)
                update.metadata["version"] = "new"
                assert second.save_session(update)
                assert second.touch_session(key, "new")
            else:
                assert second.delete_session(key)
                assert not second.save_session(original)
                if intervening == "recreate":
                    new = replace(original, incarnation="", revision=0, metadata={"version": "new generation"})
                    assert second.save_session(new)
        finally:
            release.set()
        assert touch.result(timeout=10) is (intervening == "newer_touch")

    current = second.load_session(key)
    if intervening == "newer_touch":
        assert current.last_active_channel == "new"
        assert current.metadata == {"version": "new"}
        assert current.revision == original.revision + 2
    if intervening == "recreate":
        assert current.incarnation != original.incarnation
        assert current.metadata == {"version": "new generation"}
    assert second.list_page()["items"] == ([current] if current else [])


def test_actor_count_byte_and_cancel_paths_preserve_control_reserve(monkeypatch):
    limits = {"work": ((3, 50_000), (2, 50_000), (1, 50_000)),
              "control": ((2, 3000), (2, 3000), (2, 3000))}
    monkeypatch.setattr(actor, "_MAILBOX_LIMITS", limits)
    scheduler = actor.ActorScheduler(workers=1)
    entered = threading.Event()

    def blocked(_command, _decision, cancelled):
        entered.set()
        assert cancelled.wait(10)

    slow = scheduler.post(actor.Admit("a", "one", "slow"), cancellable_handler=blocked)
    try:
        assert entered.wait(10)
        with pytest.raises(actor.MailboxCapacityError) as conversation:
            scheduler.post(actor.Admit("a", "one", "other"))
        assert conversation.value.scope == "conversation"
        pending = scheduler.post(actor.Admit("a", "two", "second"))
        with pytest.raises(actor.MailboxCapacityError) as owner:
            scheduler.post(actor.Admit("a", "three", "third"))
        assert owner.value.scope == "owner"
        pending_other = scheduler.post(actor.Admit("b", "four", "fourth"))
        with pytest.raises(actor.MailboxCapacityError) as saturated:
            scheduler.post(actor.Admit("c", "five", "fifth"))
        assert saturated.value.scope == "global"
        assert saturated.value.side_effects == "not_started"
        with pytest.raises(actor.MailboxCapacityError):
            scheduler.post(actor.Stop("b", "six", "x" * 10_000))
        control = scheduler.post(actor.Stop("b", "six", "stop-target"))
        assert control.result(timeout=5).action == "run_leftover_cleanup"
        assert not slow.done()
        assert scheduler.sequencer.decide(actor.Admit("c", "finished", "request", "attempt", 2)).action == "admit"
        retired = []
        finished = scheduler.post(actor.TurnFinished("c", "finished", "request", "attempt", 2),
                                  handler=lambda command, decision: retired.append((command.request_id, decision.action)))
        assert finished.result(timeout=5).action == "finished"
        assert retired == [("request", "finished")]
        assert scheduler.sequencer.snapshot("finished")["active"] is None
        assert pending.cancel()
        assert scheduler.request_cancel(slow)
        slow.result(timeout=5)
        pending_other.result(timeout=5)
        assert scheduler.sequencer.snapshot("two")["active"] is None
    finally:
        scheduler.request_cancel(slow)
        scheduler.close(wait=True)
    assert not scheduler._charges
    assert not scheduler._usage


def _job(text):
    return ChatJob(user=text, show_prompt=False, inject=[], prompt_files=[], request_id=text[:4])


def test_chat_queue_counts_bytes_and_never_advertises_rejected_work():
    jobs = chat._ChatJobQueue(maxsize=2, max_bytes=3600)
    display = []
    first = _job("a" * 1100)
    jobs.put_with_receipt(first, lambda: display.append("first"))
    with pytest.raises(chat.ChatQueueFull) as error:
        jobs.put_with_receipt(_job("b" * 1100), lambda: display.append("rejected"))
    assert error.value.side_effects == "not_started"
    assert display == ["first"]
    assert jobs.unfinished_tasks == 1
    assert pop_all_matching(jobs, lambda item: item is first) == (first,)

    for text in ("b", "c"):
        jobs.put_nowait(_job(text))
    with pytest.raises(chat.ChatQueueFull):
        jobs.put_nowait(_job("d"))
    with pytest.raises(chat.ChatQueueFull, match="缩短"):
        jobs.put_nowait(_job("超" * 5000))
    assert [jobs.get_nowait().user for _ in range(2)] == ["b", "c"]
    jobs.task_done()
    jobs.task_done()
    assert jobs.unfinished_tasks == 0


def test_tui_full_jobs_preserves_draft_and_stop_dispatch(monkeypatch):
    from prompt_toolkit.widgets import TextArea

    from agent_py_agent.cli.chat_parts import tui_keybindings as keybindings
    from agent_py_agent.cli.chat_parts.tui_interaction import TuiInteractionState
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    jobs = chat._ChatJobQueue(maxsize=1)
    jobs.put_nowait(_job("existing"))
    runtime = TuiRuntime("queue-budget")
    input_area = TextArea(multiline=True)
    input_area.text = "保留这行草稿"
    params = SimpleNamespace(
        media_importing=False, input_area=input_area, tui_runtime=runtime,
        interaction_state=TuiInteractionState(), jobs=jobs,
        state_lock=threading.Lock(), is_running_ref=[False], pending_jobs_ref_for_enqueue=[1],
        use_gateway=False, args=SimpleNamespace(), runtime_inject=[], prompt_files=[],
        exit_armed_at_ref=[0.0], eof_armed_at_ref=[0.0], escape_armed_at_ref=[0.0], escape_armed_text_ref=[""],
    )
    event = SimpleNamespace(app=SimpleNamespace(invalidate=lambda: None))
    controls = []
    monkeypatch.setattr(keybindings, "_tui_submit_active_turn_input", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(keybindings, "_dispatch_tui_slash_input", lambda *_args: False)

    def submit_control(_params, text):
        if text == "/stop":
            controls.append(text)
            return True
        return False

    monkeypatch.setattr(keybindings, "_tui_submit_control_operation", submit_control)
    keybindings._submit_input_area(event, params)
    assert input_area.text == "保留这行草稿"
    assert params.pending_jobs_ref_for_enqueue == [1]
    assert jobs.qsize() == 1
    input_area.text = "/stop"
    keybindings._submit_input_area(event, params)
    assert controls == ["/stop"] and jobs.qsize() == 1


def test_execution_target_roundtrips_typed_runtime_authority(tmp_path):
    from agent_py_agent.agent.gateway_parts.execution_target import (
        GatewayExecutionTarget,
        execution_target_matches,
    )
    from agent_py_agent.agent.path_access_policy import DelegableScope
    from agent_py_agent.agent.tooling.registry_workspace import freeze_workspace_ref

    workspace = freeze_workspace_ref(tmp_path)
    assert workspace is not None
    scope = DelegableScope(
        "local/main", "task", "run", (workspace.root,), "version",
        (workspace.root_identity,), owner_root=workspace.root, declared_roots=(workspace.root,),
    )
    legacy = GatewayExecutionTarget("thread", "request", "request", "claim", "attempt", {"run_id": "run"})
    assert GatewayExecutionTarget.from_dict(legacy.to_dict()) == legacy
    assert GatewayExecutionTarget.from_dict(replace(legacy, runtime_authority={}).to_dict()) is not None
    delivery = {
        "space_id": "space", "asset_id": "asset", "version_ref": "version", "child_run_id": "child",
        "staging_ref": str(tmp_path / "staged"), "destination": str(tmp_path / "delivered"), "sha256": "a" * 64,
    }
    target = replace(legacy, runtime_authority={
        **legacy.runtime_authority,
        "workspace_ref": workspace.to_record(),
        "delegable_scope": scope.to_record(),
        "staged_deliverables": [delivery],
    })
    wire = json.loads(json.dumps(target.to_dict()))
    parsed = GatewayExecutionTarget.from_dict(wire)
    assert parsed is not None and execution_target_matches(parsed, target)
    for field, altered in (("execution_attempt_id", "new-attempt"), ("claim_id", "new-claim"),
                           ("thread_id", "other-thread")):
        assert not execution_target_matches(parsed, replace(target, **{field: altered}))
    wire["runtime_authority"]["delegable_scope"]["owner_id"] = "other-owner"
    assert execution_target_matches(parsed, target)
    changed_scope = GatewayExecutionTarget.from_dict(wire)
    assert changed_scope is not None and not execution_target_matches(changed_scope, target)
    for field, malformed in (
        ("delegable_scope", {"approved_roots": ["relative"]}),
        ("workspace_ref", {**workspace.to_record(), "root_identity": [True, 42]}),
        ("staged_deliverables", [{**delivery, "version_ref": 42}]),
        ("new_field", {"unexpected": "record"}),
    ):
        raw = target.to_dict()
        raw["runtime_authority"][field] = malformed
        assert GatewayExecutionTarget.from_dict(raw) is None


def test_isolated_gateway_stream_steer_stop_new_next(tmp_path, monkeypatch):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.backends.base import EchoBackend
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_command
    from agent_py_agent.agent.gateway_parts.execution_target import read_gateway_execution_target
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
    from agent_py_agent.agent.gateway_parts.request_worker import (
        _process_gateway_requests,
        gateway_conversation_scheduler,
        request_conversation_key,
    )
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )
    from agent_py_agent.cli.chat_parts.control_runtime import (
        ChatControlExecution,
        ChatControlState,
        execute_chat_control,
    )
    from agent_py_agent.cli.chat_parts.gateway_client import ChatRequestContent, submit_chat_request
    from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware
    from agent_py_agent.tests.test_steer_delivery_recovery import _free_port, _gateway_agent

    agent, paths = _gateway_agent(tmp_path)
    agent.config = replace(
        agent.config, conversation_actor_workers=1,
        background_claim_ttl_seconds=600, gateway_processing_timeout_seconds=600,
    )
    port = _free_port()
    client = GatewayChatClientAgent(SimpleNamespace(), replace(agent.config, gateway_port=port), tmp_path / "ws",
                                   [tmp_path / "ws"], SimpleNamespace())
    session = "sess-b06-sequence"
    entered, release = threading.Event(), threading.Event()
    calls = []

    def generate(_backend, _prompt, on_chunk=None, **_kwargs):
        calls.append(True)
        if len(calls) == 1:
            if on_chunk is not None:
                on_chunk("正在运行")
            entered.set()
            assert release.wait(75)
        return ModelResponse(text="本轮完成", backend="echo")

    monkeypatch.setattr(EchoBackend, "generate", generate)
    server = GatewayHTTPServer(port, paths, params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=_build_gateway_auth_middleware(agent.config)))
    server.start()
    scheduler = gateway_conversation_scheduler(paths, agent)

    def submit(text):
        return submit_chat_request(paths, ChatRequestContent(
            text, [], [], True, False, False, chat_session_id=session, tui_streaming=True,
        ), client)

    def control(raw, request_id="", *, execution=None, message_id=""):
        command = parse_conversation_command(raw)
        return execute_chat_control(ChatControlExecution(
            client, True, ChatControlState(
                bool(request_id), 0, "", 0, session, request_id, expected_execution=execution,
            ), tui_streaming=True,
        ), command, message_id=message_id)

    try:
        first_id, _chunks, first_response = submit("启动本轮")
        with ThreadPoolExecutor(max_workers=1) as worker:
            running = worker.submit(_process_gateway_requests, agent, paths)
            try:
                assert entered.wait(120)
                record = json.loads((paths.processing / f"{first_id}.json").read_text())
                conversation = request_conversation_key(record)
                binding = scheduler.sequencer.snapshot(conversation)["active"]
                assert binding[:2] == (first_id, record["execution_attempt_id"])
                thread_id = record["conversation_claim"]["thread_id"]
                claim = agent.conversation_store.claims.load(thread_id)
                execution = read_gateway_execution_target(paths, agent.conversation_store, thread_id)
                assert execution is not None, {"claim": claim, "request_status": record.get("status")}
                assert execution.turn_id == first_id and execution.execution_attempt_id == binding[1]
                pending = client.request_active_turn_input(
                    session, message="补充说明", message_id="b06-active-input", expected_turn_id=first_id,
                    expected_execution=execution.to_dict(),
                )
                assert pending.delivery in {ActiveTurnInputDelivery.ACCEPTED, ActiveTurnInputDelivery.UNKNOWN}, pending
                receipt = read_gateway_input_receipt(paths, pending.request_id)
                assert receipt.target_turn_id == first_id and receipt.state in {"active_pending", "consumed"}
                steer = control("/btw 查对当前任务", first_id, execution=execution.to_dict(), message_id="b06-steer")
                assert steer.ok, steer
                assert steer.request_id == first_id and steer.guidance_dedupe_key, steer
                stopped = control("/stop", first_id, execution=execution.to_dict(), message_id="b06-stop")
                assert stopped.ok, stopped
            finally:
                release.set()
            assert running.result(timeout=75) == 1
        assert not (paths.processing / f"{first_id}.json").exists()
        assert read_gateway_execution_target(paths, agent.conversation_store, thread_id) is None
        assert agent.conversation_store.claims.load(thread_id).get("status") != "running"
        first = json.loads(first_response.read_text())
        assert first["status"] == "interrupted" and first["error_code"] == "INTERRUPTED", first
        marker = scheduler.post(actor.TurnFinished("local-agent", conversation, "marker"))
        marker.result(timeout=5)
        assert scheduler.sequencer.snapshot(conversation)["active"] is None
        reset = control("/new")
        assert reset.ok and reset.details["view_reset"], reset
        assert reset.details["predecessor_thread_id"] != reset.details["thread_id"]
        next_id, _next_chunks, next_response = submit("开始下一轮")
        assert next_id != first_id
        assert _process_gateway_requests(agent, paths) >= 1
        next_result = json.loads(next_response.read_text())
        assert next_result["ok"] is True
        current, error = agent.conversation_store.threads.resolve_report(
            channel="chat", channel_conversation_id=session, channel_user_id="local-agent",
        )
        assert error is None and current.thread_id == reset.details["thread_id"]
        assert len(calls) >= 2
    finally:
        release.set()
        server.stop()
        if scheduler is not None:
            scheduler.close(wait=True)
