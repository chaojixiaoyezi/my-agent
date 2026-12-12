"""宿主关门后，整理任务在事务边界停下，原待办仍可续办。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.conversation.control_commands import (
    ConversationTaskStatus,
    render_conversation_task_status,
)
from agent_py_agent.agent.gateway_parts import restart_service
from agent_py_agent.cli import gateway_restart_handover
from agent_py_agent.tests.test_clfix_curator_daily_finalize_progress import _daily_case


@pytest.mark.parametrize("owner", ["local/main", "feishu/user/ou-drain"])
def test_paused_curator_releases_lease_without_waiting_for_its_own_future(tmp_path, monkeypatch, owner):
    service, _, _, thread, messages = _daily_case(tmp_path / owner, 1)
    service.request("session_close")
    control = BackgroundShutdown()
    ready, proceed = Event(), Event()
    commit = service._commit_batch

    def at_commit(*args, **kwargs):
        ready.set()
        assert proceed.wait(5)
        return commit(*args, **kwargs)

    def run():
        with control.observe_curator(owner, service.state_store):
            return service.run(reason="session_close", scheduled=True)

    monkeypatch.setattr(service, "_commit_batch", at_commit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        control.bind(SimpleNamespace(_curator_inflight={owner: future}))
        try:
            assert ready.wait(5)
            before = service.state_store.load()
            assert before.active_lease and not future.cancel()
            assert control.pause_for_restart(deadline=monotonic()) == [
                {"reason": "background_curator_future_unsettled", "ref": owner}]
            proceed.set()
            assert future.result(timeout=1).status == "not_due"
            assert control.blockers() == []
        finally:
            proceed.set()
            control.resume_after_restart_cancel()
    after = service.state_store.load()
    assert not after.active_lease and after.pending_reason_generations == before.pending_reason_generations
    assert after.per_thread_cursors == before.per_thread_cursors
    assert service.run(reason="session_close", scheduled=True).status == "succeeded"
    assert service.state_store.load().per_thread_cursors == {thread.thread_id: messages[-1].message_id}
    assert len(service.run_log.list()) == 1


def test_drain_notice_is_transient_and_does_not_disclose_owner(capsys):
    status = ConversationTaskStatus(active_mcp_subprocess_count=0)
    original = render_conversation_task_status(status)
    try:
        restart_service.run_restart_drain({"request_id": "drain"}, active_turns=lambda: 0,
                                          turn_wait_seconds=0, drain_timeout_seconds=1)
        message = render_conversation_task_status(status)
        gateway_restart_handover._report_background_handoff({
            "request_id": "drain", "background_resume_refs": [{"curator": True, "resume": True}],
            "unresolved_operation_refs": [{"reason": "background_curator_future_unsettled", "ref": "private-owner"}],
        })
        for text in (message, capsys.readouterr().err):
            assert "记忆整理" in text and "续" in text and "private-owner" not in text
    finally:
        restart_service.reset_restart_drain_state()
    assert render_conversation_task_status(status) == original


@pytest.mark.parametrize("stop", ["signal", "restart"])
def test_drain_during_archive_plan_discards_only_unpublished_work(tmp_path, monkeypatch, stop):
    from agent_py_agent.agent.memory_store.candidate_ledger import CandidateRows
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor
    from agent_py_agent.tests.test_memory_candidates import terminal_case

    service, backend, *_ = _daily_case(tmp_path, 0)
    candidates, aged, _ = terminal_case(tmp_path)
    original = candidates.path.read_bytes()
    control = BackgroundShutdown()
    supervisor = object.__new__(_BackgroundMainSupervisor)
    supervisor._shutdown_control = control
    agent = SimpleNamespace(memory_curator=service)
    service.request("session_close")
    monkeypatch.setattr(supervisor, "_curator_has_pending_reason", lambda _: True)
    read = CandidateRows.__getitem__
    positions = []

    def drain_after_read(rows, position):
        result = read(rows, position)
        positions.append(position)
        if len(positions) > 1:
            # 回归时让错误进入结算的旧实现也能退出，保留额外读取证据。
            control.stop()
        else:
            if stop == "signal":
                control.stop()
            else:
                restart_service.run_restart_drain({"request_id": "pause"}, active_turns=lambda: 0,
                                                  turn_wait_seconds=0, drain_timeout_seconds=1)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(CandidateRows, "__getitem__", drain_after_read)
        try:
            supervisor._safe_run_curator(agent, "feishu/user/ou-drain")
        finally:
            restart_service.reset_restart_drain_state()
    assert positions == [0]
    assert candidates.path.read_bytes() == original and not (candidates.path.parent / "candidates_archive").exists()
    assert not backend.seen and "session_close" in service.state_store.load().pending_reasons
    assert getattr(service, "_terminal_compaction_at", None) is None
    assert candidates.compact_terminal_candidates() == 1
    assert candidates.get(aged.candidate_id).status_history == aged.status_history
    assert candidates.compact_terminal_candidates() == 0


def test_unconfirmed_background_write_is_not_reported_as_resumable(capsys):
    import os

    gateway_restart_handover._report_unsuccessful_drain({
        "phase": "cancelled", "service_cleanup_started": False, "reason": "background_unsettled",
        "unresolved_operation_refs": [{"reason": "background_operation_unsettled", "count": 1}],
    }, os.getpid())
    text = capsys.readouterr().err
    assert "写入结果" in text and "不会自动重做" in text and "未更新" in text
    assert "my-agent gateway" not in text


def test_drain_while_reading_legacy_candidates_is_not_corruption(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.memory_store import candidates
    from agent_py_agent.tests.test_memory_candidates import candidate

    service = candidates.CandidateService(tmp_path / "candidates.jsonl")
    original = candidates._serialize_candidates([candidate(0), candidate(1)]).encode()
    service.path.write_bytes(original)
    control = BackgroundShutdown()
    parse = candidates._parse_candidate_line
    seen = []

    def stop_after_line(raw, line_no):
        row = parse(raw, line_no)
        seen.append(line_no)
        control.stop()
        return row

    with monkeypatch.context() as patch:
        patch.setattr(candidates, "_parse_candidate_line", stop_after_line)
        with control.observe(None), pytest.raises(BackgroundAdmissionClosed):
            service.compact_terminal_candidates()
    assert seen == [1] and service.path.read_bytes() == original
    assert service.compact_terminal_candidates() == 0
    assert len(service.list()) == 2


def test_drain_during_skill_source_check_keeps_proposal_and_cursor(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability import skill_proposals
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.agent.memory_store import candidates
    from agent_py_agent.tests.test_memory_candidates import candidate
    from agent_py_agent.tests.test_skill_proposals import _proposal_ctx, _proposal_path

    ctx = _proposal_ctx(tmp_path)
    service = ctx.service
    source = candidates.CandidateService(service.candidates_path).get(ctx.proposal.source.candidate_id)
    service.candidates_path.write_text(candidates._serialize_candidates([source, candidate(1)]))
    cursor = service.directory.with_name(skill_proposals._PRUNE_CURSOR_NAME)
    proposal = _proposal_path(ctx).read_bytes()
    control = BackgroundShutdown()
    parse = candidates._parse_candidate_line
    seen = []

    def stop_after_line(raw, line_no):
        row = parse(raw, line_no)
        seen.append(line_no)
        control.stop()
        return row

    with monkeypatch.context() as patch:
        patch.setattr(candidates, "_parse_candidate_line", stop_after_line)
        with control.observe(None), pytest.raises(BackgroundAdmissionClosed):
            service.prune_orphaned(batch_count=32)
    assert seen == [1] and not cursor.exists()
    assert _proposal_path(ctx).read_bytes() == proposal
    assert service.prune_orphaned(batch_count=32) == 0
    assert cursor.exists() and _proposal_path(ctx).read_bytes() == proposal


def test_stop_inventory_yields_without_authorizing_a_partial_digest(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.io import gateway_terminal_cleanup_scope
    from agent_py_agent.agent.gateway_parts.standalone_stop_writer import _stop_sources
    from agent_py_agent.tests.test_gateway_standalone_migration import stopped_home

    case = stopped_home(tmp_path, monkeypatch)
    before = case.input.read_bytes()
    with gateway_terminal_cleanup_scope(deadline=monotonic()):
        sources, blockers = _stop_sources(case.context, case.home)
    assert not sources and blockers == [{"reason": "stop_inventory_deadline", "ref": "canonical_sources"}]
    assert case.input.read_bytes() == before
    sources, blockers = _stop_sources(case.context, case.home)
    assert not blockers and sources["digest"]


@pytest.mark.parametrize("owner", ["local/main", "feishu/user/ou-drain"])
@pytest.mark.parametrize("outcome", ["release", "failure", "replaced"])
def test_approved_cancel_replays_only_original_closeout(tmp_path, monkeypatch, owner, outcome):
    from concurrent.futures import Future

    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
    from agent_py_agent.agent.memory_store.curator_lease import release_curator_lease

    service, *_ = _daily_case(tmp_path / owner, 1)
    service.request("session_close")
    store = service.state_store
    control = BackgroundShutdown()
    future = Future()
    assert future.set_running_or_notify_cancel()
    control.bind(SimpleNamespace(_curator_inflight={owner: future}))

    def approve(context, **kwargs):
        blockers = control.pause_for_restart(deadline=monotonic())
        proof, = control.prepare_restart_resume(blockers, process_identity=build_process_identity())
        assert proof["curator_lease_id"] == context.lease_id
        if outcome == "failure":
            raise ValueError("provider response")
        return service._result(status="not_due", reason=context.reason)

    with monkeypatch.context() as patch, control.observe_curator(owner, store):
        patch.setattr(service, "_execute", approve)
        result = service.run(reason="session_close", scheduled=True)
        assert result.status == "not_due"
    future.set_result(result)
    before = store.load()
    assert before.active_lease["phase"] == "executing" and not service.run_log.list()
    if outcome == "replaced":
        release_curator_lease(store, before.active_lease["lease_id"])
        store.acquire(reason="interval", config_revision="replacement", lease_seconds=60)
        replacement = store.load()
    control.resume_after_restart_cancel()
    with control.observe_curator(owner, store):
        after = store.load()
        if outcome == "replaced":
            assert after == replacement and not service.run_log.list()
            return
        assert not after.active_lease and after.pending_reason_generations == before.pending_reason_generations
        assert after.consecutive_failures == int(outcome == "failure")
        assert len(service.run_log.list()) == int(outcome == "failure")
        assert service.run(reason="session_close", scheduled=True).status == "succeeded"


@pytest.mark.parametrize("owner", ["local/main", "feishu/user/ou-drain"])
def test_pause_before_next_model_group_keeps_first_commit(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
    from agent_py_agent.tests.test_curator_thread_model_routing import _EchoBackend, _routing, _service, _two_threads

    root = tmp_path / owner
    store, first, second, messages = _two_threads(root)
    default, model = _EchoBackend("default", messages), _EchoBackend("first", messages)
    service = _service(root, store, _routing(default, model, first))
    control = BackgroundShutdown()
    commit = service._commit_batch

    def pause_after_commit(*args, **kwargs):
        result = commit(*args, **kwargs)
        control.pause_for_restart(deadline=monotonic())
        return result

    with monkeypatch.context() as patch, control.observe_curator(owner, service.state_store):
        patch.setattr(service, "_commit_batch", pause_after_commit)
        with pytest.raises(BackgroundAdmissionClosed):
            service.run(reason="admin")
    assert not default.threads_seen() and model.threads_seen() == [{first}]
    assert not service.state_store.load().active_lease
    control.resume_after_restart_cancel()
    assert service.run(reason="admin").status == "succeeded"
    assert default.threads_seen() == [{second}] and model.threads_seen() == [{first}]


def test_reversible_drain_explains_continuation_in_place(capsys):
    import os

    from agent_py_agent.agent.gateway_parts.status_rendering import render_drain_progress

    gateway_restart_handover._report_unsuccessful_drain({
        "phase": "cancelled", "service_cleanup_started": False, "reason": "background_unsettled",
        "unresolved_operation_refs": [{"reason": "background_curator_future_unsettled", "ref": "private-owner"}],
    }, os.getpid())
    for text in (capsys.readouterr().err, render_drain_progress("turn_wait"), render_drain_progress("tool_drain")):
        assert "原进程" in text and "继续" in text and "记忆整理" in text
        assert "下次启动" not in text and "private-owner" not in text


@pytest.mark.parametrize("owner", ["local/main", "feishu/user/ou-drain"])
def test_natural_stop_requires_matching_extraction_and_no_other_work(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.conversation.background_shutdown import model_shutdown_blockers
    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity

    service, backend, *_ = _daily_case(tmp_path / owner, 1)
    service.request("session_close")
    ready, release = Event(), Event()
    control = BackgroundShutdown()
    generate = backend.generate_structured

    def slow(*args, **kwargs):
        ready.set()
        assert release.wait(5)
        return generate(*args, **kwargs)

    def run():
        with control.observe_curator(owner, service.state_store):
            return service.run(reason="session_close")

    monkeypatch.setattr(backend, "generate_structured", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        control.bind(SimpleNamespace(_curator_inflight={owner: future}))
        try:
            assert ready.wait(5)
            control.stop()
            state = service.state_store.restart_lease_snapshot()
            blockers = control.blockers() + model_shutdown_blockers()
            assert {row["reason"] for row in blockers} == {
                "background_curator_future_unsettled", "bounded_call_retained"}
            identity = build_process_identity()
            assert not control.natural_stop_resume_refs(blockers, {**identity, "pid": -1})
            for extra in ({"reason": "bounded_call_retained", "ref": "unrelated", "purpose": "model"},
                          {"reason": "background_commit_in_flight"}, {"reason": "model_call_retained"}):
                assert not control.natural_stop_resume_refs([*blockers, extra], identity)
            proof, = control.natural_stop_resume_refs(blockers, identity)
            assert proof["curator_lease_id"] == state.active_lease["lease_id"]
            assert proof["pending_generation"] == state.pending_reason_generations["session_close"]
        finally:
            release.set()
        assert future.result(3).status == "not_due"
        assert state == service.state_store.restart_lease_snapshot()
