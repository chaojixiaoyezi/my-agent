"""根已终态时，停止回执仍须等待本树原执行轮的宿主退场。"""

import sqlite3
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from threading import Event, local

import pytest

from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)
from agent_py_agent.agent.common import capacity_profile, subprocess_admission
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.control_operation_service import (
    _stop_convergence_state,
    drain_stop_obligations,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.tests.kept_helpers import kept_exists
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock
from agent_py_agent.tests.test_gateway_unpromoted_stop import _publish
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _obligations,
    _queued,
    _receipt_path,
    _request,
    _stop,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


@pytest.fixture(autouse=True)
def _isolated_cleanup_tracking(monkeypatch):
    # 用例共用固定的测试任务编号，分别构造自己的 Gateway 和清理结果。
    monkeypatch.setattr(stop_convergence, "_CLEANUPS", OrderedDict())


def _bind_root(hot, root="task"):
    hot.agent.conversation_store.tasks.bind({"task_id": root, "thread_id": hot.scope.thread_id, "status": "active"})


def _settle_root(hot):
    hot.agent.conversation_store.tasks.update_status({"task_id": "task", "status": "interrupted"})
    assert hot.repo.settle_agent_run(agent_run_id=hot.record["agent_run_id"],
                                     attempt_id=hot.record["attempt_id"], status="cancelled")["settled"]


@pytest.mark.parametrize(("depth", "end_state", "late_session"), [
    (1, "completed", False), (2, "failed", False), (1, "completed", True),
])
def test_terminal_root_waits_for_exact_descendant_session(hot, depth, end_state, late_session, monkeypatch):
    manager = hot.agent.subagents
    _bind_root(hot)
    parent = "task"
    for level in range(1, depth + 1):
        child = manager.create_run(goal="原工作树", parent_id=parent, root_id="task", depth=level, role="worker")
        parent = child.id
    neighbor = manager.create_run(goal="另一棵树", parent_id="other", root_id="other", depth=1, role="worker")
    neighbor_attempt = manager.lifecycle.prepare_runner_attempt(neighbor.id).runner_active_attempt_id
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    gate = subprocess_admission.SubprocessAdmissionGate(capacity=2)
    monkeypatch.setattr(subprocess_admission, "_runner_gate", gate)
    with capacity_profile.gateway_hosted_scope():
        slot = gate.acquire("original", kind="runner", timeout_seconds=2)
    gate.bind_runner_attempt(slot, child.id, attempt)
    admit, started, release = Event(), Event(), Event()
    if not late_session:
        admit.set()

    def run_child():
        try:
            assert admit.wait(10)
            with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)):
                started.set()
                assert release.wait(20)
                if end_state == "failed":
                    raise InterruptedError("原执行轮退出")
        finally:
            gate.release(slot, exit_confirmed=False)

    def proof():
        return stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)

    with runner_session_lease(RunnerSessionPoolLease(manager, neighbor.id, attempt_id=neighbor_attempt)):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_child)
            try:
                if not late_session:
                    assert started.wait(10)
                manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
                assert manifest["complete"]
                if late_session:
                    assert ["task", child.id, attempt, ""] in manifest["runner_refs"]
                    admit.set()
                    assert started.wait(10)
                manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
                stop_convergence.validate_stop_manifest(manifest)
                assert not hot.agent.prepare_request_subagent_stop("task", reason="conversation_user_stop").unconfirmed
                _settle_root(hot)
                stopped = manager.load(child.id)
                assert stopped.status == "CANCELLED"
                assert stopped.attributes["cancel_subagents"]["stop_receipt"]["runner_session_ids"] == [
                    stopped.attributes["runner_session"]["session_id"],
                ]
                live = proof()
                assert live["pending"] == [{
                    "kind": "runner", "id": child.id, "missing": ["physical_exit", "capacity_released"],
                }]
                assert not live["proofs"]["physical_exit"] and not live["proofs"]["capacity_released"]
                assert _stop_convergence_state(manifest, live) == "stop_convergence_pending"
            finally:
                admit.set()
                release.set()
            if end_state == "failed":
                with pytest.raises(InterruptedError, match="原执行轮退出"):
                    future.result(timeout=10)
            else:
                future.result(timeout=10)
        assert manager.load(child.id).attributes["runner_session"]["status"] == end_state
        assert manager.load(neighbor.id).attributes["runner_session"]["status"] == "running"
        retained = proof()
        assert not retained["proofs"]["physical_exit"] and not retained["proofs"]["capacity_released"]
        with capacity_profile.gateway_hosted_scope():
            other_slot = gate.acquire("neighbor", kind="runner", timeout_seconds=2)
        try:
            gate.bind_runner_attempt(other_slot, neighbor.id, neighbor_attempt)
            gate.confirm_late_exit(slot)
            assert gate.attempt_occupies_slot(neighbor.id, neighbor_attempt)
            assert _stop_convergence_state(manifest, proof()) == "completed"
        finally:
            gate.release(other_slot)

        # 原会话的宿主证明丢失时，另一个已结束会话不能替它签字。
        load = manager.load

        def read_replacement(run_id):
            task = load(run_id)
            if run_id == child.id:
                original = task.attributes["runner_session"]
                task.attributes = {**task.attributes, "runner_session": {**original, **replacement}}
            return task

        with monkeypatch.context() as changed:
            changed.setattr(manager, "load", read_replacement)
            for replacement in ({"session_id": "later-session"}, {"attempt_id": "later-attempt"}, {"ended_at": None}):
                unconfirmed = proof()["proofs"]
                assert not unconfirmed["physical_exit"] and not unconfirmed["capacity_released"]


def test_legacy_root_receipt_without_frozen_runner_identities_remains_unconfirmed(hot):
    _bind_root(hot)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    manifest.pop("runner_refs", None)
    manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
    _settle_root(hot)
    stop_convergence.validate_stop_manifest(manifest)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert not proof["proofs"]["physical_exit"] and not proof["proofs"]["capacity_released"]
    assert any(row["kind"] == "manifest" for row in proof["pending"])


@pytest.mark.parametrize("legacy", [True, False])
def test_idle_stop_with_no_acted_targets_can_complete(hot, legacy):
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    manifest["acted"] = {kind: [] for kind in stop_convergence.STOP_TARGET_KINDS}
    if legacy:
        manifest.pop("runner_refs", None)
    stop_convergence.validate_stop_manifest(manifest)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert all(proof["proofs"].values()) and not proof["pending"]
    assert _stop_convergence_state(manifest, proof) == "completed"


def test_all_roots_share_one_bounded_canonical_runner_read_budget(hot, monkeypatch):
    monkeypatch.setattr(stop_convergence, "_STOP_MANIFEST_TARGET_LIMIT_RECORDS", 2)
    manager = hot.agent.subagents
    children = {}
    for root, size in (("root-a", 1), ("root-b", 2)):
        _bind_root(hot, root)
        children[root] = {
            manager.create_run(goal=f"子代理 {i}", parent_id=root, root_id=root, depth=1, role="worker").id
            for i in range(size)
        }
    reads = []
    load_rows = manager.list_runs_by_ids_report

    def observed_rows(ids):
        reads.extend(ids)
        return load_rows(ids)

    monkeypatch.setattr(manager, "list_runs_by_ids_report", observed_rows)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] is False
    assert len(reads) <= 2 and set(reads) == children["root-a"]
    manifest["acted"] = {"requests": [], "roots": sorted(children), "turns": [], "processes": []}
    stop_convergence.validate_stop_manifest(manifest)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert not proof["proofs"]["physical_exit"] and not proof["proofs"]["capacity_released"]


@pytest.mark.parametrize("broken_history", [False, True])
def test_prepared_runner_distinguishes_no_session_from_unknown_history(hot, broken_history):
    manager = hot.agent.subagents
    _bind_root(hot)
    child = manager.create_run(goal="等待派工", parent_id="task", root_id="task", depth=1, role="worker")
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] and ["task", child.id, attempt, ""] in manifest["runner_refs"]
    if broken_history:
        def break_history(current):
            current.attributes = {**current.attributes, "runner_session_history": [{"session_id": "incomplete"}]}
        manager.mutate(child.id, break_history)
    manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
    assert not hot.agent.prepare_request_subagent_stop("task", reason="conversation_user_stop").unconfirmed
    _settle_root(hot)
    receipt = manager.load(child.id).attributes["cancel_subagents"]["stop_receipt"]
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    if broken_history:
        assert "runner_session_ids" not in receipt
        assert not proof["proofs"]["physical_exit"] and not proof["proofs"]["capacity_released"]
    else:
        assert receipt["runner_session_ids"] == []
        assert _stop_convergence_state(manifest, proof) == "completed"


def _queued_child(gateway):
    agent, _, _ = gateway
    queued = _queued(gateway, _thread(gateway), "request")
    child = agent.subagents.create_run(goal="等待提交", parent_id="request", root_id="request", depth=1, role="worker")
    return queued, child


@contextmanager
def _hold_pending_write(manager, child, monkeypatch):
    """在规范写者持锁时截停提交，后台索引自修复也不能提前抹掉 pending。"""
    pending, release = Event(), Event()
    index = manager.persistence.run_index
    mark, published = index.mark_pending, index.has_published_projection
    writer = local()

    def hold_commit(run_id, **kwargs):
        mark(run_id, **kwargs)
        if run_id == child.id and not pending.is_set():
            pending.set()
            assert release.wait(10)

    # 函数用途: 投影已发表且未变的进度写不再登记 run-index pending；仅本写者按投影尚未发表走真实 mark_pending，其余写者照产品规则。
    def unpublished_for_held_writer(projection):
        return not getattr(writer, "held", False) and published(projection)

    # 函数用途: 在截停线程内提交原进度写。
    def held_write():
        writer.held = True
        return manager.mutate(child.id, lambda item: item.attributes.update(progress="working"))

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(index, "mark_pending", hold_commit)
        patch.setattr(index, "has_published_projection", unpublished_for_held_writer)
        write = pool.submit(held_write)
        def finish():
            release.set()
            write.result(5)
        try:
            assert pending.wait(5)
            yield finish
        finally:
            finish()


def _track_inventory_reads(agent, monkeypatch):
    reads = []
    original = agent.subagent_runs_for_request
    def track(root, *, limit=None):
        if limit is not None:
            reads.append(root)
        return original(root, limit=limit)
    monkeypatch.setattr(agent, "subagent_runs_for_request", track)
    return reads


def test_stop_lane_freezes_exited_session_after_pending_canonical_commit(gateway, monkeypatch):
    agent, paths, _ = gateway
    queued, child = _queued_child(gateway)
    manager = agent.subagents
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
        with _hold_pending_write(manager, child, monkeypatch):
            code, body = _stop(gateway, "stop-while-committing")
            assert code == 202 and body["control_state"] == "stop_convergence_pending", body
            op = body["operation_id"]
            path = _receipt_path(gateway, op)
            initial = read_json_file(path)["stop_manifest"]
            assert initial["pending_runner_freeze"] and initial["complete"]
            assert initial["acted"]["requests"] == ["request"] and not kept_exists(queued)
            before = path.read_bytes()
            code, status = _request(gateway, "GET", f"/control-status/{op}")
            assert code == 200 and status["control_state"] == "stop_convergence_pending"
            assert path.read_bytes() == before and _obligations(gateway) == [op]
    assert manager.load(child.id).attributes["runner_session"]["status"] == "completed"
    later = manager.create_run(goal="受理后的后继轮次", parent_id="request", root_id="request", depth=1, role="worker")
    late_attempt = manager.lifecycle.prepare_runner_attempt(later.id).runner_active_attempt_id
    inventory_reads = _track_inventory_reads(agent, monkeypatch)
    with runner_session_lease(RunnerSessionPoolLease(manager, later.id, attempt_id=late_attempt)):
        drain_stop_obligations(agent, paths)
    sealed = read_json_file(path)["stop_manifest"]
    assert inventory_reads == ["request"] and all(ref[1] != later.id for ref in sealed["runner_refs"])
    assert ["request", child.id, attempt, session["session_id"]] in sealed["runner_refs"]
    assert not sealed.get("pending_runner_freeze") and sealed["complete"]
    code, status = _request(gateway, "GET", f"/control-status/{op}")
    assert code == 200 and status["control_state"] == "completed" and not _obligations(gateway)


@pytest.mark.parametrize("damage", [
    "missing_identity", "numeric_session", "numeric_attempt", "reversed_interval", "reversed_on_retry",
])
def test_corrupt_canonical_runner_is_not_retryable(gateway, monkeypatch, damage):
    agent, paths, _ = gateway
    _, child = _queued_child(gateway)
    bad = {"run_id": child.id, "session_id": "session", "attempt_id": "attempt",
           "status": "completed", "started_at": 1000.0, "ended_at": 2000.0}
    if damage == "missing_identity":
        bad.pop("run_id")
    elif damage == "numeric_session":
        bad["session_id"] = 42
    elif damage == "numeric_attempt":
        bad["attempt_id"] = 42
    else:
        bad["ended_at"] = 999.0
    agent.subagents.mutate(child.id, lambda item: item.attributes.update(runner_session_history=[bad]))
    hold = _hold_pending_write(agent.subagents, child, monkeypatch) if damage == "reversed_on_retry" else nullcontext()
    # 此用例只注入规范记录损坏。保持正常 WAL 读事务到复核完成，冷开恢复另有真实 BUSY 对照。
    with closing(sqlite3.connect(agent.subagents.persistence.run_index.path)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT 1 FROM runs WHERE run_id=?", (child.id,)).fetchone()
        with hold:
            code, status = _stop(gateway, "stop-corrupt")
        op = status["operation_id"]
        path = _receipt_path(gateway, op)
        frozen = read_json_file(path)["stop_manifest"]
        assert code in (200, 202)
        if damage == "reversed_on_retry":
            assert frozen["complete"] and frozen["pending_runner_freeze"]
        drain_stop_obligations(agent, paths)
    sealed = read_json_file(path)["stop_manifest"]
    assert not sealed["complete"] and not sealed.get("pending_runner_freeze")
    with pytest.MonkeyPatch.context() as expired:
        expired.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
        code, status = _request(gateway, "GET", f"/control-status/{op}")
    assert code == 200 and status["control_state"] == "physical_exit_unconfirmed"
    assert not status["details"]["convergence"]["proofs"]["physical_exit"]


@pytest.mark.parametrize("runner_first", [False, True], ids=["database_first", "runner_first"])
def test_pending_database_and_runner_freeze_remain_independent(hot, monkeypatch, runner_first):
    assert _publish(hot)
    manager = hot.agent.subagents
    child = manager.create_run(goal="未决写入", parent_id="message", root_id="message", depth=1, role="worker")
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 0)
    prepared = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepare_fence=True)
    # 这个交错只测规范记录的提交次序，保留已开库的 WAL reader，将冷读锁竞争独立验证。
    with closing(sqlite3.connect(manager.persistence.run_index.path)) as anchor, _hold_pending_write(manager, child, monkeypatch) as finish:
        anchor.execute("SELECT run_id FROM runs LIMIT 1").fetchone()
        with closing(sqlite3.connect(hot.repo.db_path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            pending = stop_convergence.publish_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepared, "both")
            assert pending["pending_database_fence"] and pending["pending_runner_freeze"]
            stop_convergence.validate_stop_manifest(pending)
            if runner_first:
                finish()
                pending = stop_convergence.refresh_stop_runner_freeze(hot.agent, hot.control_scope, pending)
                assert not pending.get("pending_runner_freeze") and pending["pending_database_fence"]
                assert not pending["complete"] and pending["frozen_at"] == 0
        sealed = stop_convergence.publish_stop_manifest(hot.agent, hot.paths, hot.control_scope, pending, "both")
        assert "pending_database_fence" not in sealed and sealed["frozen_at"] > 0
        if not runner_first:
            assert sealed["pending_runner_freeze"] and sealed["complete"]
            finish()
            sealed = stop_convergence.refresh_stop_runner_freeze(hot.agent, hot.control_scope, sealed)
        if sealed.get("pending_runner_freeze"):
            # 前一步仍报告可重试时，模拟原停止车道的下一次离散推进。
            assert sealed["complete"] and "fence_errors" not in sealed
            sealed = stop_convergence.refresh_stop_runner_freeze(hot.agent, hot.control_scope, sealed)
    assert "pending_runner_freeze" not in sealed and sealed["complete"]
    stop_convergence.validate_stop_manifest(sealed)


@pytest.mark.parametrize("with_database", [False, True], ids=["runner_only", "runner_and_database"])
def test_expired_stop_never_rereads_runner_inventory(gateway, monkeypatch, with_database, product_clock):
    from agent_py_agent.agent.gateway_parts import control_operation_service
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter

    agent, paths, _ = gateway
    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0)
    queued, child = _queued_child(gateway)
    repo = agent.subagents.runtime_db
    with _hold_pending_write(agent.subagents, child, monkeypatch) as finish, monkeypatch.context() as first_post:
        if with_database:
            from agent_py_agent.agent.gateway_parts.request_ready_index import (
                _move_claimed_pending_request,
            )

            processing = paths.processing / queued.name
            assert _move_claimed_pending_request(queued, processing)
            write_json_file_atomic(processing, {**read_json_file(processing), "status": "processing",
                                                "turn_phase": "open", "execution_attempt_id": "transport"})
            run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id="task",
                                           run_id="main", thread_id=_thread(gateway).thread_id, role="main")
            assert GatewayTaskBindingWriter(processing, "request", execution_attempt_id="transport").bind_runtime_authority({
                "invocation_run_id": "request", "task_id": "task", "run_id": "main",
                "agent_run_id": run["agent_run_id"], "attempt_id": run["attempt_id"],
            })
            publish = repo.publish_thread_stop
            def contended(*args, **kwargs):
                with closing(sqlite3.connect(repo.db_path)) as competing_writer:
                    competing_writer.execute("BEGIN IMMEDIATE")
                    product_clock.local.now = kwargs["deadline"]
                    try:
                        return publish(*args, **kwargs)
                    finally:
                        del product_clock.local.now
            first_post.setattr(repo, "publish_thread_stop", contended)
        record = control_operation_service._stop_receipt_write
        def on_receipt(paths, receipt):
            record(paths, receipt)
            if receipt.state == "executing" and (receipt.stop_manifest or {}).get("pending_runner_freeze"):
                finish()
        first_post.setattr(control_operation_service, "_stop_receipt_write", on_receipt)
        code, status = _stop(gateway, "stop-near-deadline")
    op = status["operation_id"]
    path = _receipt_path(gateway, op)
    manifest = read_json_file(path)["stop_manifest"]
    assert code == 202 and manifest["pending_runner_freeze"]
    assert bool(manifest.get("pending_database_fence")) is with_database

    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0)
    reads = _track_inventory_reads(agent, monkeypatch)
    before = path.read_bytes()
    code, status = _request(gateway, "GET", f"/control-status/{op}")
    assert code == 200 and status["control_state"] == "physical_exit_unconfirmed"
    assert path.read_bytes() == before and _obligations(gateway) == [op]
    if with_database:
        monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 0)
        monkeypatch.setattr(stop_convergence, "_STOP_CHECK_BASE_SECONDS", 0)
        with closing(sqlite3.connect(repo.db_path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            drain_stop_obligations(agent, paths)
        stalled = read_json_file(path)
        assert stalled["state"] == "physical_exit_unconfirmed" and _obligations(gateway) == [op]
        assert any(p["id"] == "database_fence" for p in stalled["result"]["details"]["convergence"]["pending"])
    drain_stop_obligations(agent, paths)
    saved = read_json_file(path)
    assert not reads and not _obligations(gateway) and saved["state"] == "physical_exit_unconfirmed"
    if with_database:
        assert not saved["stop_manifest"].get("pending_database_fence")
        assert all(p["id"] != "database_fence" for p in saved["result"]["details"]["convergence"]["pending"])
        with closing(sqlite3.connect(repo.db_path)) as conn:
            row = conn.execute("SELECT stop_id FROM thread_stop_fences WHERE attempt_id=?", (run["attempt_id"],)).fetchone()
        assert row == (op,)


@pytest.mark.parametrize("busy", [True, False], ids=["sqlite_busy", "sqlite_notadb"])
def test_index_read_uses_native_sqlite_error_to_choose_retry(gateway, tmp_path, monkeypatch, busy):
    agent, paths, _ = gateway
    _queued(gateway, _thread(gateway), "request")
    agent.subagents.create_run(goal="已有索引的其它任务", parent_id="other", root_id="other", depth=1, role="worker")
    probe_path = tmp_path / "index-read.db"
    if not busy:
        probe_path.write_bytes(b"not a SQLite database" * 12)
    errors = []
    @contextmanager
    def faulting_reader():
        with closing(sqlite3.connect(probe_path, timeout=0)) as reader:
            try:
                yield reader
            except sqlite3.Error as exc:
                errors.append(exc.sqlite_errorcode)
                raise

    with closing(sqlite3.connect(probe_path)) as blocker, monkeypatch.context() as fault:
        if busy:
            blocker.execute("CREATE TABLE seeded (n INTEGER)")
            blocker.execute("BEGIN EXCLUSIVE")
        fault.setattr(agent.subagents.persistence.run_index._reader, "_connect_existing", faulting_reader)
        code, body = _stop(gateway, "stop-index-read")
    assert code in (200, 202) and errors and set(errors) == {sqlite3.SQLITE_BUSY if busy else sqlite3.SQLITE_NOTADB}
    op = body["operation_id"]
    frozen = read_json_file(_receipt_path(gateway, op))["stop_manifest"]
    assert bool(frozen.get("pending_runner_freeze")) is busy and frozen["complete"] is busy
    if not busy:
        monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0)
    drain_stop_obligations(agent, paths)
    code, status = _request(gateway, "GET", f"/control-status/{op}")
    assert code == 200 and status["control_state"] == ("completed" if busy else "physical_exit_unconfirmed")
