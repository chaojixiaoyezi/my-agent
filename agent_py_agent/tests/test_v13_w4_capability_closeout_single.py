"""在单进程宿主上验证能力请求的关闭、结算及冷启动补交。"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_worker import _finish_claimed_gateway_request
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.services.lifecycle import RecordCapabilityRequestParams


@contextmanager
def claimed_parent(tmp_path):
    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                    gateway_per_user_owner_scoping=False), tmp_path / "workspace")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    request_id = "closeout-request"
    payload = {"id": request_id, "kind": "ask", "goal": "parent turn", "user_id": "local-agent",
               "metadata": {"channel": "chat", "user_id": "local-agent", "client_input_digest": "closeout-digest"}}
    with delivery.gateway_input_transition(paths, request_id):
        receipt, _ = delivery.load_or_prepare_gateway_input_locked(
            paths, request_id=request_id, client_input_digest="closeout-digest", client_message_id="",
            guidance_dedupe_key="", prepared_request=payload)
        delivery.queue_gateway_input_locked(paths, receipt)
    inbox = paths.inbox / f"{request_id}.json"
    claim = claim_request(paths, inbox)
    assert claim is not None
    yield SimpleNamespace(agent=agent, paths=paths, claim=claim)


def _blocked(agent, parent):
    manager = agent.subagents
    task = manager.create_run(goal="exact duty", parent_id=parent, root_id=parent, depth=1, role="worker")
    request = manager.lifecycle.record_capability_request(task.id, RecordCapabilityRequestParams(
        problem="need permission", needed_capability="filesystem", requested_tools=["write_file"]))

    def mark(current):
        current.status = "BLOCKED"
        current.failure_type = "capability_request"
        current.runner_active_attempt_id = ""

    manager.mutate(task.id, mark)
    return task.id, request.id


@pytest.mark.parametrize("status", ["done", "interrupted", "stopped", "cancelled"])
def test_parent_terminal_settles_frozen_child_capability_requests(tmp_path, monkeypatch, status):
    with claimed_parent(tmp_path) as case:
        claim = case.claim
        child, _ = _blocked(case.agent, claim.request_id)
        _finish_claimed_gateway_request(
            case.paths, claim.path, claim.request_id,
            {"id": claim.request_id, "status": status, "ok": status == "done", "response": "original result"},
            conversation_store=case.agent.conversation_store, execution_agent=case.agent,
            expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch)
        terminal = read_json_file(case.paths.terminal / claim.path.name)
        assert terminal["status"] == status and terminal["terminal_response"]["response"] == "original result"
        current = case.agent.subagents.load(child)
        assert current.status == "CANCELLED" and current.capability_requests[0].status == "CLOSED"


def _finish(case, status="done"):
    claim = case.claim
    _finish_claimed_gateway_request(
        case.paths, claim.path, claim.request_id,
        {"id": claim.request_id, "status": status, "ok": status == "done", "response": "original result"},
        conversation_store=case.agent.conversation_store, execution_agent=case.agent,
        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch)


def _fd_count():
    import os

    return len(os.listdir("/dev/fd"))


def _retire_idle_run_index(workspace):
    """关闭本夹具的运行索引代次，仍在借用的连接必须由原调用归还。"""
    from pathlib import Path

    from agent_py_agent.agent.io.sqlite_pool import held_connections_by_db, invalidate
    from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

    database = Path(workspace).absolute() / SubagentRunIndex.filename
    counts = held_connections_by_db().get(str(database), {"in_use": 0, "idle": 0})
    assert counts["in_use"] == 0, (database, counts)
    invalidate(database)
    assert str(database) not in held_connections_by_db(), database
    return counts


def _fd_paths():
    from agent_py_agent.agent.io.sqlite_pool import _fd_path, _open_fds

    return {fd: _fd_path(fd) for fd in _open_fds()}


def _new_fd_paths(before, after):
    return sorted(path for fd, path in after.items() if path and path != before.get(fd))


def _settle_projection_replay(case):
    persistence = getattr(getattr(case.agent, "subagents", None), "persistence", None)
    if persistence is None:
        return
    while True:
        future = getattr(persistence, "_projection_replay", None)
        if future is None:
            return
        future.result(timeout=60)
        if getattr(persistence, "_projection_replay", None) is future:
            return


def _retire_idle_closeout_pools(case):
    _settle_projection_replay(case)
    from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
    from agent_py_agent.agent.io.sqlite_pool import held_connections_by_db
    from agent_py_agent.agent.runtime_db.recovery_guard import retire_idle_runtime_connections
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests.test_v13_w4_capability_request_closeout import (
        _retire_idle_gateway_fixture_path,
    )

    _retire_idle_gateway_fixture_path(GatewayHistoryIndex(case.paths).path)
    _retire_idle_gateway_fixture_path(RecoveryPendingIndex(case.paths.root).path)
    kept_files.close_connections(case.paths.root, scope="gateway")
    guidance = case.agent.conversation_store.guidance.ledger.pending_index().path
    assert held_connections_by_db().get(str(guidance), {}).get("in_use", 0) == 0
    assert retire_idle_runtime_connections(guidance)
    assert str(guidance) not in held_connections_by_db()


@contextmanager
def _release_window_descriptor_balance(case, record_property=None):
    # 初次终态结算会打开历史和插话投影，两端按同一池生命周期测量整进程的 FD。
    _retire_idle_closeout_pools(case)
    before = _fd_count()
    yield
    _retire_idle_closeout_pools(case)
    delta = _fd_count() - before
    if record_property is not None:
        record_property("fd_delta", delta)
    assert delta == 0, ("fd_delta", delta)


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_release_window_descriptor_balance(tmp_path, monkeypatch, status, record_property):
    with claimed_parent(tmp_path) as case:
        child, request_id = _blocked(case.agent, case.claim.request_id)
        with _release_window_descriptor_balance(case, record_property):
            _finish(case, status)
        terminal = read_json_file(case.paths.terminal / case.claim.path.name)
        proof = terminal["capability_closeout"]
        assert proof["acknowledged"] is True and proof["requests"] == {child: [request_id]}


@pytest.mark.parametrize("after_commit", [False, True])
def test_one_child_io_error_reads_canonical_and_retries_in_original_window(tmp_path, monkeypatch, after_commit, record_property):
    import errno

    from agent_py_agent.agent.subagents.services.persistence import service

    with claimed_parent(tmp_path) as case:
        child, request_id = _blocked(case.agent, case.claim.request_id)
        original = service.write_private_json_file_atomic
        calls, injected = [], []

        def write(path, payload):
            assert not (case.paths.terminal / case.claim.path.name).exists()
            frozen = read_json_file(case.claim.path)["capability_closeout"]
            assert frozen["acknowledged"] is False and frozen["requests"] == {child: [request_id]}
            calls.append(str(path))
            if not injected:
                injected.append(True)
                if after_commit:
                    original(path, payload)
                raise OSError(errno.EIO, "transient filesystem write failure")
            return original(path, payload)

        monkeypatch.setattr(service, "write_private_json_file_atomic", write)
        with _release_window_descriptor_balance(case, record_property):
            _finish(case)
        assert len(injected) == 1 and calls
        terminal = read_json_file(case.paths.terminal / case.claim.path.name)
        assert terminal["status"] == "done" and terminal["capability_closeout"]["acknowledged"] is True
        assert case.agent.subagents.load(child).capability_requests[0].status == "CLOSED"


def test_child_snapshot_io_failure_keeps_success_and_unconfirmed_proof(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import agent_activity

    with claimed_parent(tmp_path) as case:
        child, _ = _blocked(case.agent, case.claim.request_id)
        calls = []

        def unavailable(*args, **kwargs):
            calls.append(True)
            raise OSError("child snapshot temporarily unreadable")

        monkeypatch.setattr(agent_activity, "parent_capability_request_snapshot", unavailable)
        with _release_window_descriptor_balance(case):
            _finish(case)
        terminal = read_json_file(case.paths.terminal / case.claim.path.name)
        assert terminal["status"] == "done" and terminal["terminal_response"]["response"] == "original result"
        assert terminal["capability_closeout"]["acknowledged"] is False
        assert terminal["capability_closeout"]["snapshot_pending"] is True and len(calls) == 2
        assert case.agent.subagents.load(child).capability_requests[0].status == "OPEN"


def test_locator_io_failure_retries_even_after_canonical_child_close(tmp_path, monkeypatch):
    from agent_py_agent.agent.subagents.services.persistence import service

    with claimed_parent(tmp_path) as case:
        child, _ = _blocked(case.agent, case.claim.request_id)
        original = service.write_private_json_file_atomic
        locator_writes = []

        def fault(path, payload):
            if payload.get("status_mirror") == "CANCELLED":
                locator_writes.append(str(path))
                if len(locator_writes) == 1:
                    assert case.agent.subagents.load(child).status == "CANCELLED"
                    raise OSError("one locator persistence failure")
            return original(path, payload)

        monkeypatch.setattr(service, "write_private_json_file_atomic", fault)
        with _release_window_descriptor_balance(case):
            _finish(case)
        assert len(locator_writes) > 1
        assert read_json_file(case.paths.terminal / case.claim.path.name)["capability_closeout"]["acknowledged"] is True


# 函数用途: 复现pending快照不能重试，并验证原孩子新增申请也不会被旧收尾误关。
def test_live_pending_snapshot_resumes_only_pre_boundary_requests(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import agent_activity
    from agent_py_agent.agent.gateway_parts.request_worker import _close_claimed_parent_capabilities

    with claimed_parent(tmp_path) as case:
        claim = case.claim
        response = {"id": claim.request_id, "status": "done", "ok": True, "response": "original result"}
        child, original_request = _blocked(case.agent, claim.request_id)

        def close():
            _close_claimed_parent_capabilities(case.paths, claim.path, claim.request_id, response,
                                              case.agent, claim.execution_attempt_id, claim.lease_epoch)

        with monkeypatch.context() as patch:
            def unavailable(*args, **kwargs):
                raise OSError("one snapshot read is unavailable")
            patch.setattr(agent_activity, "parent_capability_request_snapshot", unavailable)
            close()
        pending = read_json_file(claim.path)["capability_closeout"]
        assert pending["snapshot_pending"] is True and pending["acknowledged"] is False
        later = case.agent.subagents.lifecycle.record_capability_request(child, RecordCapabilityRequestParams(
            problem="late independent request", needed_capability="network", requested_tools=["web_fetch"]))
        late_child, late_request = _blocked(case.agent, claim.request_id)
        with _release_window_descriptor_balance(case):
            close()
        proof = read_json_file(claim.path)["capability_closeout"]
        assert proof["acknowledged"] is True and proof["snapshot_pending"] is False
        assert proof["requests"] == {child: [original_request]}
        assert proof["terminal_response"] == response
        requests = {r.id: r.status for r in case.agent.subagents.load(child).capability_requests}
        assert requests == {original_request: "CLOSED", later.id: "OPEN"}
        assert case.agent.subagents.load(late_child).capability_requests[0].id == late_request
        assert case.agent.subagents.load(late_child).capability_requests[0].status == "OPEN"


# 函数用途: 在真实原窗口留下可重复消费的pending快照。
def _pending_closeout(case, monkeypatch):
    from agent_py_agent.agent.conversation import agent_activity
    from agent_py_agent.agent.gateway_parts.request_worker import _close_claimed_parent_capabilities

    response = {"id": case.claim.request_id, "status": "done", "ok": True, "response": "原始结果\n保持字节"}
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise OSError("snapshot temporarily unreadable")
        patch.setattr(agent_activity, "parent_capability_request_snapshot", unavailable)
        _close_claimed_parent_capabilities(case.paths, case.claim.path, case.claim.request_id, response,
            case.agent, case.claim.execution_attempt_id, case.claim.lease_epoch)
    row = read_json_file(case.claim.path)
    assert row["capability_closeout"]["snapshot_pending"] is True
    return row, response


@pytest.mark.parametrize("key,value", [("owner_id", "providers/test/users/other"),
    ("parent_task_id", "other-parent"), ("request_id", "other-request"),
    ("execution_attempt_id", "other-attempt"), ("lease_epoch", 999), ("lease_owner", "other-lease")])
def test_pending_proof_wrong_scope_is_rejected_without_child_writes(tmp_path, monkeypatch, key, value):
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.request_worker import _close_claimed_parent_capabilities
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    with claimed_parent(tmp_path) as case:
        claim = case.claim
        child, _ = _blocked(case.agent, claim.request_id)
        row, response = _pending_closeout(case, monkeypatch)
        original = case.agent.subagents.load(child)
        row["capability_closeout"][key] = value
        write_json_file_atomic(claim.path, row)
        before = _fd_count()
        with pytest.raises(DataCorruptionError):
            _close_claimed_parent_capabilities(case.paths, claim.path, claim.request_id, response,
                case.agent, claim.execution_attempt_id, claim.lease_epoch)
        assert _fd_count() - before == 0
        assert case.agent.subagents.load(child) == original
        assert read_json_file(claim.path) == row


def test_legacy_pending_proof_never_invents_a_selection_boundary(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import agent_activity
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.request_worker import _close_claimed_parent_capabilities

    with claimed_parent(tmp_path) as case:
        claim = case.claim
        child, _ = _blocked(case.agent, claim.request_id)
        row, response = _pending_closeout(case, monkeypatch)
        del row["capability_closeout"]["selection_boundary"]
        write_json_file_atomic(claim.path, row)
        monkeypatch.setattr(agent_activity, "parent_capability_request_boundary",
                            lambda *a, **k: pytest.fail("legacy pending cannot rescan current children"))
        _close_claimed_parent_capabilities(case.paths, claim.path, claim.request_id, response,
            case.agent, claim.execution_attempt_id, claim.lease_epoch)
        assert read_json_file(claim.path) == row
        assert case.agent.subagents.load(child).capability_requests[0].status == "OPEN"


@pytest.mark.parametrize("drift", ["owner_id", "runtime_attempt", "prefix", "revision"])
def test_narrow_writer_checks_original_selection_under_canonical_lock(tmp_path, monkeypatch, drift):
    import copy

    from agent_py_agent.agent.subagents.capability_request_expiry import (
        reduce_capability_request_closeout,
    )
    from agent_py_agent.agent.subagents.services.persistence.service import (
        mutate_existing_subagent_metadata,
    )

    with claimed_parent(tmp_path) as case:
        claim = case.claim
        child, selected = _blocked(case.agent, claim.request_id)
        row, _ = _pending_closeout(case, monkeypatch)
        original = case.agent.subagents.load(child)
        metadata = copy.deepcopy(row["capability_closeout"]["selection_boundary"]["children"][child])
        if drift == "owner_id":
            metadata["owner_id"] = "providers/test/users/other"
        elif drift == "runtime_attempt":
            metadata["runtime_authority"]["attempt_id"] = "other-attempt"
        elif drift == "prefix":
            metadata["request_prefix_sha256"] = "0" * 64
        else:
            metadata["state_revision"] += 1
        with pytest.raises(ValueError, match="selection identity changed"):
            mutate_existing_subagent_metadata(case.agent.subagents.workspace, child,
                lambda task: reduce_capability_request_closeout(task, claim.request_id,
                    "parent_turn_ended", None, (selected,), 1.0), selection=metadata)
        assert case.agent.subagents.load(child) == original


def test_pending_closeout_preserves_unknown_fields_and_revision_on_retry(tmp_path, monkeypatch):
    from pathlib import Path

    from agent_py_agent.agent.gateway_parts.request_worker import _close_claimed_parent_capabilities
    from agent_py_agent.agent.subagents.services import agent_run_state
    from agent_py_agent.agent.subagents.services.persistence.service import (
        write_private_json_file_atomic,
    )

    with claimed_parent(tmp_path) as case:
        claim = case.claim
        child, _ = _blocked(case.agent, claim.request_id)
        task = case.agent.subagents.load(child)
        canonical = Path(task.attributes["canonical_state_ref"])
        raw = read_json_file(canonical)
        raw["future_field"] = {"kept": [1, 2, 3]}
        raw["capability_requests"][0]["future_request_field"] = {"kept": True}
        write_private_json_file_atomic(canonical, raw)
        _row, response = _pending_closeout(case, monkeypatch)
        before = raw["state_revision"]
        _close_claimed_parent_capabilities(case.paths, claim.path, claim.request_id, response,
            case.agent, claim.execution_attempt_id, claim.lease_epoch)
        final = agent_run_state.read_agent_state_payload(case.agent.subagents.workspace / child / "task.json")
        assert final["state_revision"] == before + 1 and final["status"] == "CANCELLED"
        assert final["future_field"] == raw["future_field"]
        assert final["capability_requests"][0]["future_request_field"] == {"kept": True}
        committed = canonical.read_bytes()
        _close_claimed_parent_capabilities(case.paths, claim.path, claim.request_id, response,
            case.agent, claim.execution_attempt_id, claim.lease_epoch)
        assert canonical.read_bytes() == committed


# 函数用途: 在没有硬链接前置的平台限制下，独立观察真实pending提交和进程退出。
def _crash_default_pending(root):
    import os

    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

    agent = SimpleAgent(AgentConfig(my_agent_home=str(root / "home"), model_backend="echo",
                                   gateway_per_user_owner_scoping=False), root / "workspace")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    request_id = "default-process-boundary"
    path = paths.inbox / (request_id + ".json")
    write_json_file_atomic(path, {"id": request_id, "kind": "ask", "goal": "component turn", "user_id": "local-agent"})
    claim = claim_request(paths, path)
    assert claim is not None
    write_json_file_atomic(root / "component-locations.json", {
        "gateway": str(paths.root), "workspace": str(agent.subagents.workspace), "request_id": request_id})
    original = request_worker.write_json_file_atomic

    def crash(path, payload):
        original(path, payload)
        proof = payload.get("capability_closeout", {})
        if path == claim.path and proof.get("snapshot_pending") is True:
            assert proof["requests"] == {} and proof["selection_boundary"] is not None
            os._exit(71)

    request_worker.write_json_file_atomic = crash
    _finish(SimpleNamespace(agent=agent, claim=claim, paths=paths))
    raise AssertionError("first proof checkpoint was not reached")


# 函数用途: 在第二个全新进程验证同一pending转换、普通EIO重试、读回和原终态投影。
def _default_cold_resume(root, inject_io):
    import errno
    import time
    from dataclasses import asdict
    from pathlib import Path

    from agent_py_agent.agent.gateway_parts.io import (
        gateway_turn_transition,
        write_json_file_atomic,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.recovery import (
        _reconcile_capability_closeout,
        _RecoveryContext,
        _validated_capability_closeout,
        recover_gateway_processing_requests_report,
    )
    from agent_py_agent.agent.subagents.services.persistence import service

    def forbidden(*args, **kwargs):
        raise AssertionError("metadata recovery cannot construct a business Agent")

    SimpleAgent.__init__ = forbidden
    locations = read_json_file(root / "component-locations.json")
    paths = gateway_paths_from_root(Path(locations["gateway"]))
    rid = locations["request_id"]
    path = paths.processing / (rid + ".json")
    row = read_json_file(path)
    proof = _validated_capability_closeout(row, owner_id="local/main")
    original = service.write_private_json_file_atomic
    errors = []

    def write(path, payload):
        if (inject_io and not errors and path.name == "canonical_state.json"
                and any(r["status"] == "CLOSED" for r in payload.get("capability_requests", []))):
            errors.append(errno.EIO)
            raise OSError(errno.EIO, "one ordinary canonical I/O error")
        return original(path, payload)

    service.write_private_json_file_atomic = write
    before_paths = _fd_paths()
    before = _fd_count()
    with gateway_turn_transition(paths, rid):
        proof["acknowledged"] = _reconcile_capability_closeout(Path(locations["workspace"]), proof,
            publish=lambda selected: write_json_file_atomic(path, dict(row, capability_closeout=selected)))
        write_json_file_atomic(path, row)
    assert proof["acknowledged"] is True
    context = _RecoveryContext(time.time() + 100, 3, 900, True, None, None)
    report = recover_gateway_processing_requests_report(paths, params=context)
    from agent_py_agent.agent.user_space import kept_files
    terminal_path = paths.terminal / path.name
    terminal_exists = kept_files.exists(terminal_path) if kept_files.active_ref(terminal_path) is not None else terminal_path.is_file()
    assert report.load_errors == [] and terminal_exists, report
    fd_paths = _new_fd_paths(before_paths, _fd_paths())
    pool = _retire_idle_run_index(locations["workspace"])
    from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
    from agent_py_agent.agent.gateway_parts.request_ready_index import _database
    from agent_py_agent.tests.test_v13_w4_capability_request_closeout import (
        _retire_idle_gateway_fixture_path,
    )

    for database in (GatewayHistoryIndex(paths).path, RecoveryPendingIndex(paths.root).path, _database(paths.inbox)):
        _retire_idle_gateway_fixture_path(database)
    delta = _fd_count() - before
    fds = {"fd_delta": delta, "io_errors": errors, "prior_paths": fd_paths, "retired_pool": pool}
    assert delta == 0 and len(errors) == int(inject_io), fds
    write_json_file_atomic(root / "component-recovery.json", {"report": asdict(report), **fds})


@pytest.mark.parametrize("inject_io", [False, True])
def test_real_exit_and_fresh_process_reconstruct_only_original_requests(tmp_path, monkeypatch, inject_io):
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                   gateway_per_user_owner_scoping=False), tmp_path / "workspace")
    rid = "default-process-boundary"
    child, original_request = _blocked(agent, rid)
    other_owner, _ = _blocked(agent, rid)
    agent.subagents.mutate(other_owner, lambda task: setattr(task, "owner", "providers/test/users/other"))
    other_parent, _ = _blocked(agent, "another-parent")
    repo_root = Path(__file__).resolve().parents[2]
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join((str(repo_root), str(repo_root / "agent_py_agent"))))
    prefix = "from pathlib import Path; from agent_py_agent.tests.test_v13_w4_capability_closeout_single import "
    producer = prefix + "_crash_default_pending; import sys; _crash_default_pending(Path(sys.argv[1]))"
    crashed = subprocess.run([sys.executable, "-c", producer, str(tmp_path)], cwd=repo_root, env=environment,
                             capture_output=True, text=True, timeout=45, start_new_session=True)
    assert crashed.returncode == 71, crashed.stdout + crashed.stderr
    paths = gateway_paths(agent)
    original = read_json_file(paths.processing / (rid + ".json"))["capability_closeout"]
    assert original["snapshot_pending"] and original["requests"] == {}
    assert tuple(original["selection_boundary"]["children"]) == (child,)
    late = agent.subagents.lifecycle.record_capability_request(child, RecordCapabilityRequestParams(
        problem="late same child", needed_capability="network", requested_tools=["web_fetch"]))
    later_child, _ = _blocked(agent, rid)
    untouched = {run: agent.subagents.load(run) for run in (other_owner, other_parent, later_child)}
    consumer = prefix + "_default_cold_resume; import sys; _default_cold_resume(Path(sys.argv[1]), sys.argv[2] == '1')"
    resumed = subprocess.run([sys.executable, "-c", consumer, str(tmp_path), str(int(inject_io))],
        cwd=repo_root, env=environment, capture_output=True, text=True, timeout=45, start_new_session=True)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    terminal = read_json_file(paths.terminal / (rid + ".json"))
    assert terminal["status"] == "done" and terminal["capability_closeout"]["acknowledged"] is True
    assert terminal["capability_closeout"]["requests"] == {child: [original_request]}
    def encode(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    assert encode(terminal["terminal_response"]) == encode(original["terminal_response"])
    assert {r.id: r.status for r in agent.subagents.load(child).capability_requests} == {
        original_request: "CLOSED", late.id: "OPEN"}
    assert {run: agent.subagents.load(run) for run in untouched} == untouched
    result = read_json_file(tmp_path / "component-recovery.json")
    assert result["fd_delta"] == 0 and len(result["io_errors"]) == int(inject_io)


def test_pending_proof_boolean_lease_cannot_alias_original_integer_generation(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.request_worker import _close_claimed_parent_capabilities
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    with claimed_parent(tmp_path) as case:
        claim = case.claim
        child, _ = _blocked(case.agent, claim.request_id)
        row, response = _pending_closeout(case, monkeypatch)
        assert type(claim.lease_epoch) is int and claim.lease_epoch == 1
        row["capability_closeout"]["lease_epoch"] = True
        write_json_file_atomic(claim.path, row)
        with pytest.raises(DataCorruptionError):
            _close_claimed_parent_capabilities(case.paths, claim.path, claim.request_id, response,
                case.agent, claim.execution_attempt_id, claim.lease_epoch)
        assert case.agent.subagents.load(child).capability_requests[0].status == "OPEN"


def test_retry_never_replaces_already_durable_original_terminal_response(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.terminal_closeout_intent import read_terminal_closeout
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    with claimed_parent(tmp_path) as case:
        claim = case.claim
        child, _ = _blocked(case.agent, claim.request_id)
        row, _ = _pending_closeout(case, monkeypatch)
        original_bytes = claim.path.read_bytes()
        assert read_terminal_closeout(case.paths, row) is None
        with pytest.raises(DataCorruptionError, match="GATEWAY_TERMINAL_CLOSEOUT_INTENT_CONFLICT") as rejected:
            _finish(case)
        assert rejected.value.error_code == "GATEWAY_TERMINAL_CLOSEOUT_INTENT_CONFLICT"
        assert rejected.value.effect_scope == "terminal_closeout_intent"
        assert rejected.value.effect_outcome == "not_started" and rejected.value.intent_published is False
        assert read_terminal_closeout(case.paths, row) is None
        assert claim.path.read_bytes() == original_bytes
        assert not (case.paths.terminal / claim.path.name).exists()
        assert case.agent.subagents.load(child).capability_requests[0].status == "OPEN"


@pytest.mark.parametrize("inventory", ["empty", "open", "pending"])
def test_terminal_preserves_result_while_creation_guard_is_held(tmp_path, inventory):
    from sqlite3 import SQLITE_BUSY_RECOVERY
    from threading import Event, Thread
    from time import monotonic, sleep

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.recovery import repair_gateway_terminal_projections
    from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
    from agent_py_agent.agent.subagents.services.persistence.run_index import (
        SubagentRunIndexUnavailable,
    )
    from agent_py_agent.agent.subagents.services.persistence.service import (
        _canonical_state_guard_path,
    )

    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                    gateway_per_user_owner_scoping=False), tmp_path / "workspace")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    request_id = "held-creation-guard"
    inbox = paths.inbox / f"{request_id}.json"
    write_json_file_atomic(inbox, {"id": request_id, "kind": "ask", "goal": "parent turn", "user_id": "local-agent"})
    claim = claim_request(paths, inbox)
    assert claim is not None
    assert GatewayTaskBindingWriter(
        claim.path, request_id, execution_attempt_id=claim.execution_attempt_id,
    ).bind_runtime_authority({"invocation_run_id": request_id, "task_id": request_id,
                             "run_id": "test-run", "agent_run_id": "test-agent-run", "attempt_id": "test-attempt"})
    assert agent.subagents is not None
    foreign_child, _ = _blocked(agent, "unrelated-parent")
    index = agent.subagents.persistence.run_index
    if inventory != "empty":
        child, original_request = _blocked(agent, request_id)
    terminal_path = paths.terminal / claim.path.name
    finished = Event()
    errors = []

    def finish():
        try:
            _finish(SimpleNamespace(agent=agent, claim=claim, paths=paths))
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    def assert_pending_child():
        # WAL 恢复时只重试同一只读事务。成功读到不同的库存立即报错。
        deadline = monotonic() + 2
        while True:
            try:
                ids = index.request_ids_with_pending((request_id,), "", None)
            except SubagentRunIndexUnavailable as error:
                if getattr(error.__cause__, "sqlite_errorcode", None) != SQLITE_BUSY_RECOVERY or monotonic() >= deadline:
                    raise
                sleep(0.02)
            else:
                assert ids == ([], [child])
                return

    with ExitStack() as guards:
        guards.enter_context(agent.subagents.creation_guard())
        if inventory == "pending":
            # 模拟真实规范写者尚未提交。在本线程持创建锁时直接只读索引，
            # 避免高层库存入口在同线程点修，提前完成测试要保留的 pending。
            task = agent.subagents.load(child)
            guards.enter_context(locked_json_path(_canonical_state_guard_path(agent.subagents.workspace, task)))
            index.mark_pending(child, task=task)
            assert_pending_child()
        worker = Thread(target=finish, daemon=True)
        worker.start()
        assert finished.wait(5), "parent completion waited for the held creation guard"
        worker.join()
        assert not errors, errors
        terminal = read_json_file(terminal_path)
        assert terminal["status"] == "done"
        assert terminal["terminal_response"]["response"] == "original result"
        assert terminal["execution_attempt_id"] == claim.execution_attempt_id
        assert terminal["lease_epoch"] == claim.lease_epoch
        proof = terminal["capability_closeout"]
        assert proof["acknowledged"] is (inventory == "empty")
        assert proof["snapshot_pending"] is (inventory != "empty")
        if inventory == "pending":
            assert proof["selection_boundary"] is None
            assert_pending_child()
        else:
            assert set(proof["selection_boundary"]["children"]) == ({child} if inventory == "open" else set())

    if inventory == "pending":
        with agent.subagents.creation_guard():
            index.upsert(agent.subagents.load(child))
    later_child, _ = _blocked(agent, request_id)
    repair_gateway_terminal_projections(paths, agent=agent)
    repaired = read_json_file(terminal_path)
    assert repaired["terminal_response"] == terminal["terminal_response"]
    assert repaired["capability_closeout"]["acknowledged"] is (inventory != "pending")
    assert agent.subagents.load(later_child).capability_requests[0].status == "OPEN"
    assert agent.subagents.load(foreign_child).capability_requests[0].status == "OPEN"
    if inventory == "open":
        assert repaired["capability_closeout"]["requests"] == {child: [original_request]}
        assert agent.subagents.load(child).capability_requests[0].status == "CLOSED"
    elif inventory == "pending":
        assert repaired["capability_closeout"] == proof
        assert agent.subagents.load(child).capability_requests[0].status == "OPEN"
