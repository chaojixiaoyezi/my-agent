"""宿主关门后，整理任务在事务边界停下，原待办仍可续办。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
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
        proceed.wait()
        return commit(*args, **kwargs)

    def run():
        with control.observe_curator(owner, service.state_store):
            return service.run(reason="session_close", scheduled=True)

    monkeypatch.setattr(service, "_commit_batch", at_commit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        control.bind(SimpleNamespace(_curator_inflight={owner: future}))
        try:
            ready.wait()
            before = service.state_store.load()
            assert before.active_lease and not future.cancel()
            assert control.pause_for_restart(deadline=monotonic()) == [
                {"reason": "background_curator_future_unsettled", "ref": owner}]
            proceed.set()
            assert future.result().status == "not_due"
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
    from agent_py_agent.tests.test_curator_thread_model_routing import (
        _EchoBackend,
        _routing,
        _service,
        _two_threads,
    )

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
    from agent_py_agent.agent.backends.bounded_call import bounded_call_drain_snapshot
    from agent_py_agent.agent.conversation.background_shutdown import model_shutdown_blockers
    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity

    service, backend, *_ = _daily_case(tmp_path / owner, 1)
    service.request("session_close")
    ready, release = Event(), Event()
    control = BackgroundShutdown()
    generate = backend.generate_structured

    def slow(*args, **kwargs):
        ready.set()
        release.wait()  # 模型调用一直挂着，由用例放行：机器再慢也不会在核对证明时自己先结束
        return generate(*args, **kwargs)

    def run():
        with control.observe_curator(owner, service.state_store):
            return service.run(reason="session_close")

    monkeypatch.setattr(backend, "generate_structured", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        control.bind(SimpleNamespace(_curator_inflight={owner: future}))
        try:
            ready.wait()
            # 模型已经在跑，发起它的线程可能还没记下“启动完成”；没记下之前产品按不可续处理，等它记完再停。
            while any(call.starting for call in bounded_call_drain_snapshot()):
                sleep(0.01)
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
        assert future.result().status == "not_due"
        assert state == service.state_store.restart_lease_snapshot()


@pytest.mark.parametrize("changed", [False, True])
def test_successor_rechecks_timed_out_inventory_before_retiring_locks(tmp_path, monkeypatch, changed):
    import json
    from functools import partial

    from agent_py_agent.agent.gateway_parts import io
    from agent_py_agent.agent.gateway_parts import standalone_stop_writer as writer
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.agent.gateway_parts.standalone_runtime_inventory import StopInventoryBlocked
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.test_gateway_standalone_migration import stopped_home
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _turn_lock

    case = stopped_home(tmp_path, monkeypatch)
    cleanup = {**json.loads(case.old_raw)["standalone_stop"]["cleanup"], "surviving_background_sessions": 0}

    def expired(home):
        raise StopInventoryBlocked("stop_inventory_deadline", "重新盘点", "canonical_sources")

    with standalone_lifecycle_guard(case.paths.root) as held, monkeypatch.context() as patch:
        patch.setattr(writer, "prepare_standalone_read_facilities", expired)
        state = writer.record_standalone_stop(case.context, held, cleanup)
    fact = state["standalone_stop"]
    assert fact["sources"] is None and fact["blockers"][0]["reason"] == "stop_inventory_deadline"
    _, identity = _old_birth(True)
    state.update(pid=identity["pid"], process_identity=identity)
    fact.update(process_identity=identity)
    io.write_json_file_atomic(case.paths.state, state)
    entered, resume = Event(), Event()
    inventory = writer.standalone_inventory
    workers = []

    def inventory_pass(*args, **kwargs):
        from threading import current_thread

        result = inventory(*args, **kwargs)
        if not workers:
            workers.append(current_thread())
            entered.set()
            resume.wait()
        elif changed:
            result["diagnostics"]["changed"] = True
        return result

    monkeypatch.setattr(writer, "standalone_inventory", inventory_pass)
    with standalone_lifecycle_guard(case.paths.root) as held, io.gateway_lock_retirement_scope(
        case.paths, held, recheck_inventory=partial(writer.recheck_stop_inventory, case.paths, case.config),
    ) as drained:
        try:
            entered.wait()
            assert not drained
            assert not io.gateway_lock_writers_drained(case.paths)
            with io.gateway_turn_transition(case.paths, "pending"):
                assert _turn_lock(case.paths, "pending").is_file()
        finally:
            resume.set()
        workers[0].join()
        assert io.gateway_lock_writers_drained(case.paths) is not changed
        kept_files.enable_gateway_on_startup(case.paths.root)  # 网关启动时整批切换；上面留下的是切换前的旧锁文件
        with io.gateway_turn_transition(case.paths, "pending"):
            io.write_json_file_atomic(case.paths.terminal / "pending.json", {
                "id": "pending", "schema_version": "gateway_terminal_request.v1",
                "status": "done", "turn_phase": "closed",
            })
            assert io.retire_gateway_turn_transition(case.paths, "pending") is not changed
        assert _turn_lock(case.paths, "pending").exists() is changed
    assert not io.gateway_lock_writers_drained(case.paths)


@pytest.mark.parametrize("stage", ["validation", "digest"])
def test_stop_budget_checked_inside_long_inventory_pass(monkeypatch, stage):
    from agent_py_agent.agent.gateway_parts import standalone_runtime_inventory as inventory

    expired = False

    def deadline():
        if expired:
            raise inventory.StopInventoryBlocked("stop_inventory_deadline", "接班后重新核对")
        return monotonic() + 1

    class Rows(list):
        def __iter__(self):
            nonlocal expired
            for index in range(4096):
                if index == 1:
                    expired = True
                assert index < 2048, "盘点到期后仍在读取后续记录"
                yield {"task_id": str(index), "owner_id": "local/main"}

    sample = {"tasks": [{"task_id": str(i), "owner_id": "普通用户"} for i in range(4096)]}
    original_digest = inventory.responsibility_digest(sample)
    monkeypatch.setattr(inventory, "check_inventory_deadline", deadline)
    if stage == "digest":
        assert inventory.responsibility_digest(sample) == original_digest
    with pytest.raises(inventory.StopInventoryBlocked, match="stop_inventory_deadline"):
        rows = dict.fromkeys(inventory._COLUMNS, ())
        rows["tasks"] = Rows([None] * 4096)
        if stage == "validation":
            inventory._validate_runtime_rows(rows, "local/main")
        else:
            inventory.responsibility_digest(rows)
