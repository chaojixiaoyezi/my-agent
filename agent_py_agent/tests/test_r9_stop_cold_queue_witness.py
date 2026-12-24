"""停止只以首次捕获的队列身份为目标，旧索引的启动缺口单独核实。"""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import (
    control_service,
    input_delivery_service,
    io,
    request_active_index,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts.control_operation_service import (
    _STOP_RESPONSE_MARGIN_SECONDS,
    drain_stop_obligations,
)
from agent_py_agent.agent.gateway_parts.io import GatewayJsonReadReport, read_json_file
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    ProjectionReadUnavailableError,
    private_projection_connection,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture
def cold_queue(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        ensure_gateway_folders(paths)

        def ask(conversation, label):
            status, body = _post(server, agent, "/ask", {
                "conversation_id": conversation, "prompt": "原请求测试", "metadata": {"message_id": label},
            }, conversation=conversation)
            assert status == 202, body
            return body["request_id"]

        original = ask("c-1", "original")
        database = request_active_index._database(paths.inbox)
        # 真数据库保留，在本用例重设唯一的进程内启动游标。后台启动被暂停，测试随后运行原维护。
        monkeypatch.setitem(request_active_index._PASSES, str(database), request_active_index._Pass())
        monkeypatch.setattr(request_active_index, "wake_active_index_after_failure", lambda _inbox: None)
        scope = control_service.GatewayControlScope("u-1", "feishu", "c-1", resolved_owner=OwnerIdentity.local_main())
        yield paths, database, scope, original, ask


def test_cold_inventory_keeps_original_and_waits_for_reconciliation(cold_queue, monkeypatch):
    paths, _, scope, original, ask = cold_queue
    old_stamps = control_service._stop_spool_stamps
    siblings = []

    def stamp_and_publish(folders):
        stamp = old_stamps(folders)
        if not siblings:
            siblings.append(ask("another-session", "peer"))
        return stamp

    monkeypatch.setattr(control_service, "_stop_spool_stamps", stamp_and_publish)
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert [item.payload["id"] for item in records] == [original]
    assert complete and witness["cold"] is True
    assert set(witness["names"]) == {f"{original}.json", f"{siblings[0]}.json"}

    shards = control_service._stop_queue_shards(scope)
    status = request_active_index.read_active_shards(paths.inbox, shards, limit=64)
    assert status.gap == "STATUS_ACTIVE_INDEX_REBUILDING" and not status.names
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is None
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is True


def test_equal_cold_frontier_is_not_proof_and_a_new_generation_cannot_promote(cold_queue):
    paths, database, scope, original, _ = cold_queue
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert [item.payload["id"] for item in records] == [original] and complete
    assert request_active_index.read_active_frontiers(paths.inbox, control_service._stop_queue_shards(scope)) == (
        witness["generation"], tuple(witness["frontiers"]),
    )
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is None
    with private_projection_connection(database) as db:
        db.execute("UPDATE active_coverage SET generation='another-generation' WHERE id=1")
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is False


@pytest.mark.parametrize("damage", ["missing", "unreadable", "duplicate"])
def test_ambiguous_indexed_original_cannot_be_hidden_by_later_inventory(cold_queue, damage):
    paths, _, scope, original, _ = cold_queue
    pending = paths.inbox / f"{original}.json"
    if damage == "missing":
        pending.unlink()
    elif damage == "unreadable":
        pending.write_text("{truncated", encoding="utf-8")
    else:
        (paths.processing / pending.name).write_bytes(pending.read_bytes())
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert not records and not complete and witness is None


def test_new_same_scope_candidate_is_not_selected_or_used_as_evidence(cold_queue, monkeypatch):
    paths, _, scope, original, ask = cold_queue
    old_stamps = control_service._stop_spool_stamps
    late = []

    def stamp_and_publish(folders):
        stamp = old_stamps(folders)
        if not late:
            late.append(ask("c-1", "later-same-session"))
        return stamp

    monkeypatch.setattr(control_service, "_stop_spool_stamps", stamp_and_publish)
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert [item.payload["id"] for item in records] == [original]
    assert not complete and witness is None
    assert (paths.inbox / f"{late[0]}.json").is_file()


def test_reconciliation_cannot_certify_an_unseen_same_scope_candidate(cold_queue):
    paths, _, scope, original, ask = cold_queue
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64)
    assert [item.payload["id"] for item in records] == [original] and complete
    late = ask("c-1", "later-same-session")
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is False
    assert witness["names"] == [f"{original}.json"] and (paths.inbox / f"{late}.json").is_file()


def test_first_stop_retries_typed_index_pressure_until_the_first_readable_snapshot(cold_queue, monkeypatch):
    paths, _, scope, original, _ = cold_queue
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    calls = []
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
    deadline = time.monotonic() + stop_convergence.STOP_FIRST_CONVERGENCE_WAIT_SECONDS

    @contextmanager
    def transient_connection(path, **options):
        calls.append(options["deadline"])
        if len(calls) == 1:
            raise ProjectionReadUnavailableError("control FD quota", reason="control_fd_capacity", retryable=True)
        if len(calls) == 2:
            raise busy
        with private_projection_connection(path, **options) as db:
            yield db

    monkeypatch.setattr(request_active_index, "private_projection_connection", transient_connection)

    def no_spool(*args, **kwargs):
        pytest.fail("停止仍有等待预算时不应退回全目录枚举")

    monkeypatch.setattr(control_service, "_stop_spool_inventory", no_spool)
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64, deadline=deadline)
    assert [item.payload["id"] for item in records] == [original]
    assert complete and witness is None
    assert calls[:3] == [None, deadline, deadline]

    calls.clear()
    status = request_active_index.read_active_shards(paths.inbox, control_service._stop_queue_shards(scope), limit=64)
    assert status.gap == "STATUS_ACTIVE_INDEX_UNREADABLE" and len(calls) == 2
    assert calls[0] is None and calls[1] < deadline


@pytest.mark.parametrize("retryable", [True, False], ids=["expired", "unverified"])
def test_unavailable_first_capture_keeps_unstable_original_scope_unverified(cold_queue, monkeypatch, retryable):
    paths, _, scope, original, ask = cold_queue
    deadlines, siblings = [], []
    old_stamps = control_service._stop_spool_stamps

    @contextmanager
    def denied_connection(path, **options):
        deadlines.append(options["deadline"])
        raise ProjectionReadUnavailableError("projection read unverified", retryable=retryable)
        yield

    def stamp_and_publish(folders):
        stamp = old_stamps(folders)
        if not siblings:
            siblings.append(ask("another-session", "peer"))
        return stamp

    monkeypatch.setattr(request_active_index, "private_projection_connection", denied_connection)
    monkeypatch.setattr(control_service, "_stop_spool_stamps", stamp_and_publish)
    wait = 0 if retryable else stop_convergence.STOP_FIRST_CONVERGENCE_WAIT_SECONDS
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64, deadline=time.monotonic() + wait)
    assert [item.payload["id"] for item in records] == [original]
    assert not complete and witness is None and deadlines == [None]
    assert (paths.inbox / f"{siblings[0]}.json").is_file()


@pytest.mark.parametrize("outcome", ["same-generation", "persistent", "replaced"])
def test_stop_waits_for_native_frontier_overflow_without_using_incomplete_names(cold_queue, monkeypatch, outcome):
    paths, database, scope, original, ask = cold_queue
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    original_path = paths.inbox / f"{original}.json"
    payload = read_json_file(original_path)
    limit = 4
    with private_projection_connection(database) as db:
        intents = [request_active_index.register_active_intent(db, original_path, payload) for _ in range(limit + 1)]
    shards = control_service._stop_queue_shards(scope)
    ordinary = request_active_index.read_active_shards(paths.inbox, shards, limit=limit)
    assert ordinary.gap == "STATUS_ACTIVE_INDEX_FRONTIER_GAP" and not ordinary.names
    native = request_active_index._read_active_shards
    observations, added = [], []
    stamps = control_service._stop_spool_stamps

    def resolve_intents():
        with private_projection_connection(database) as db:
            for intent in intents:
                request_active_index.resolve_active_intent(db, original_path, intent, payload)
            if outcome == "replaced":
                db.execute("UPDATE active_coverage SET generation='replacement' WHERE id=1")

    def concurrent_peer(folders):
        before = stamps(folders)
        if not added:
            added.append(ask("other-session", "queued-during-fallback"))
        return before

    with ThreadPoolExecutor(1) as writer:
        def inspect_snapshot(*args, **kwargs):
            view = native(*args, **kwargs)
            if kwargs["include_cold"]:
                observations.append(view)
                if len(observations) == 1 and outcome != "persistent":
                    writer.submit(resolve_intents).result(timeout=5)
            return view

        monkeypatch.setattr(request_active_index, "_read_active_shards", inspect_snapshot)
        monkeypatch.setattr(control_service, "_stop_spool_stamps", concurrent_peer)
        deadline = time.monotonic() + stop_convergence.STOP_FIRST_CONVERGENCE_WAIT_SECONDS
        records, complete, pending = control_service._stop_queue_report(paths, scope, limit, deadline=deadline)

    first, last = observations[0], observations[-1]
    assert first.gap == "STATUS_ACTIVE_INDEX_FRONTIER_GAP" and not first.names and first.generation == intents[0][2]
    assert len(observations) > 1 and [record.payload["id"] for record in records] == [original]
    assert pending is None and complete is (outcome == "same-generation")
    if complete:
        assert last.generation == first.generation and not last.gap and not added
    else:
        assert added and (paths.inbox / f"{added[0]}.json").is_file()
        if outcome == "persistent":
            assert last.gap == first.gap and not last.names
        else:
            assert last.generation != first.generation


@pytest.mark.parametrize("seed", ["native", "uuid-only", "legacy-removed"])
def test_partial_old_generation_requires_original_members_and_stable_spool(cold_queue, monkeypatch, seed):
    paths, database, scope, original, ask = cold_queue
    with private_projection_connection(database) as db:
        db.execute("UPDATE active_coverage SET complete=0")
        if seed == "uuid-only":
            db.execute("DELETE FROM active_members")
            db.execute("DELETE FROM active_intents")
    legacy = paths.inbox / "unregistered-legacy.json"
    if seed == "legacy-removed":
        legacy.write_bytes((paths.inbox / f"{original}.json").read_bytes())
    old_stamps = control_service._stop_spool_stamps
    stamps, peers = [], []

    def change_inside_original_scan(folders):
        if not stamps and seed != "legacy-removed":
            stamp = old_stamps(folders)
            stamps.append(stamp)
            peers.append(ask("other-session", "peer-during-inventory"))
            return stamp
        if len(stamps) == 1 and seed == "legacy-removed":
            legacy.unlink()
        stamps.append(old_stamps(folders))
        return stamps[-1]

    monkeypatch.setattr(control_service, "_stop_spool_stamps", change_inside_original_scan)
    deadline = time.monotonic() + 10
    records, complete, pending = control_service._stop_queue_report(paths, scope, 64, deadline=deadline)
    assert [record.payload["id"] for record in records] == [original]
    if seed != "native":
        assert not complete and pending is None
        return
    assert complete and pending["cold"] is True and len(stamps) == 3
    assert stamps[0] != stamps[1] == stamps[2]
    assert set(pending["names"]) == {f"{original}.json", f"{peers[0]}.json"}
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, pending, 64) is None
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, pending, 64) is True


@pytest.mark.parametrize("motion", ["native-peer", "stamp-only", "unregistered-extra", "unexplained-frontier",
                                    "same-scope", "replaced-generation"])
def test_partial_old_generation_accounts_for_named_changes_in_both_scans(cold_queue, monkeypatch, motion):
    paths, database, scope, original, ask = cold_queue
    with private_projection_connection(database) as db:
        db.execute("UPDATE active_coverage SET complete=0")
    old_stamps = control_service._stop_spool_stamps
    stamps, peers, claims = [], [], []
    original_path = paths.inbox / f"{original}.json"
    legacy = paths.inbox / "unregistered-legacy.json"
    if motion == "unregistered-extra":
        legacy.write_bytes(original_path.read_bytes())

    def publish_and_move(folders):
        stamp = old_stamps(folders)
        stamps.append(stamp)
        if motion == "stamp-only" and len(stamps) <= len(folders):
            (folders[len(stamps) - 1] / ".directory-stamp-only").touch()
        elif len(stamps) == 1:
            peers.append(ask("c-1" if motion == "same-scope" else "other-session", "peer-arrival"))
        elif len(stamps) == 2:
            claims.append(claim_request(paths, paths.inbox / f"{peers[0]}.json"))
            assert claims[0] is not None
            if motion == "unregistered-extra":
                legacy.unlink()
            elif motion == "unexplained-frontier":
                payload = read_json_file(original_path)
                with private_projection_connection(database) as db:
                    intent = request_active_index.register_active_intent(db, original_path, payload)
                    request_active_index.resolve_active_intent(db, original_path, intent, payload)
            elif motion == "replaced-generation":
                with private_projection_connection(database) as db:
                    db.execute("UPDATE active_coverage SET generation='replacement'")
        return stamp

    monkeypatch.setattr(control_service, "_stop_spool_stamps", publish_and_move)
    deadline = time.monotonic() + 10
    records, complete, witness = control_service._stop_queue_report(paths, scope, 64, deadline=deadline)
    assert len(stamps) == 3 and stamps[0] != stamps[1] and stamps[1] != stamps[2]
    assert [record.payload["id"] for record in records] == [original]
    if claims:
        assert claims[0].path.is_file() and not read_json_file(claims[0].path).get("cancel_requested")
    if motion != "native-peer":
        assert not complete and witness is None
        return
    assert complete and witness["cold"] and witness["source_peers"] == [f"{peers[0]}.json"]
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is None
    while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
        pass
    assert control_service.verify_frozen_stop_queue_coverage(paths, scope, witness, 64) is True


@pytest.mark.parametrize("scope_case", ["other", "same", "late-same", "missing-receipt"])
def test_warm_peer_busy_defers_exclusion_without_borrowing_new_targets(tmp_path, monkeypatch, scope_case):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        ensure_gateway_folders(paths)

        def ask(target, label):
            code, body = _post(server, agent, "/ask", {
                "conversation_id": target, "prompt": label, "metadata": {"message_id": label},
            }, conversation=target)
            assert code == 202
            return paths.inbox / f"{body['request_id']}.json"

        original = ask("c-1", "original")
        peer = ask("c-1" if scope_case == "same" else "c-2", "peer")
        while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
            pass
        native_snapshot = control_service.read_json_snapshot
        native_receipt = input_delivery_service._read_input_receipt_report
        claimed, refused = [], []
        with ThreadPoolExecutor(1) as workers:
            def move_before_read(path, **options):
                if path == peer and not claimed:
                    claimed.append(workers.submit(claim_request, paths, peer).result(timeout=5))
                    assert claimed[0] is not None and not peer.exists()
                return native_snapshot(path, **options)

            def busy_once(paths_, path, **options):
                if path.stem == peer.stem and options.get("snapshot_only") and claimed and not refused:
                    refused.append(path.stem)
                    return GatewayJsonReadReport({}, {"error_type": "BlockingIOError"}, lock_busy=True)
                return native_receipt(paths_, path, **options)

            monkeypatch.setattr(control_service, "read_json_snapshot", move_before_read)
            monkeypatch.setattr(input_delivery_service, "_read_input_receipt_report", busy_once)
            code, initial = _post(server, agent, "/client/turn-stop", {
                "conversation_id": "c-1", "message_id": "stop-peer-busy", "scope": "thread",
            })

        assert code == 202 and initial["delivery_status"] == "unknown" and refused == [peer.stem]
        operation = initial["operation_id"]
        receipt_path = paths.root / "control_operations" / f"{operation}.json"
        manifest = read_json_file(receipt_path)["stop_manifest"]
        assert manifest["pending_queue_coverage"]["unverified_names"] == [peer.name]
        assert manifest["candidates"]["requests"] == [original.stem]
        assert not initial["details"]["convergence"]["manifest_complete"]
        peer_bytes = claimed[0].path.read_bytes()
        later = ask("c-1", "late-same-scope") if scope_case == "late-same" else None
        if scope_case == "missing-receipt":
            input_delivery_service.gateway_input_receipt_path(paths, peer.stem).unlink()
        drain_stop_obligations(agent, paths)
        code, settled = _post(server, agent, f"/control-status/{operation}", None, method="GET")
        assert code == 200 and settled["operation_id"] == operation
        assert (settled["control_state"] == "completed") == (scope_case == "other")
        assert (settled["delivery_status"] == "accepted") == (scope_case == "other")
        assert read_json_file(receipt_path)["stop_manifest"]["candidates"]["requests"] == [original.stem]
        assert (paths.terminal / original.name).is_file() and claimed[0].path.read_bytes() == peer_bytes
        if later is not None:
            assert later.is_file() and not read_json_file(later).get("cancel_requested")


@pytest.mark.parametrize("peer_session", ["c-2", "c-1"])
def test_late_queue_member_busy_preserves_original_stop_witness(tmp_path, monkeypatch, peer_session):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        ensure_gateway_folders(paths)

        def ask(session, label):
            code, result = _post(server, agent, "/ask", {
                "conversation_id": session, "prompt": label, "metadata": {"message_id": label},
            }, conversation=session)
            assert code == 202
            return paths.inbox / f"{result['request_id']}.json"

        original = ask("c-1", "before-freeze")
        while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
            pass
        native_frontiers = request_active_index.read_active_frontiers
        native_snapshot = control_service.read_json_snapshot
        native_receipt = input_delivery_service._read_input_receipt_report
        peer = claimed = None
        busy = True
        refused = []

        with ThreadPoolExecutor(1) as worker:
            def enqueue_after_capture(inbox, shards):
                nonlocal peer
                if peer is None:
                    peer = worker.submit(ask, peer_session, "after-freeze").result(timeout=5)
                return native_frontiers(inbox, shards)

            def move_after_probe(path, **options):
                nonlocal claimed
                if path == peer and claimed is None:
                    claimed = worker.submit(claim_request, paths, peer).result(timeout=5)
                    assert claimed is not None and not peer.exists()
                return native_snapshot(path, **options)

            def hold_peer_receipt(paths_, path, **options):
                if busy and claimed is not None and path.stem == peer.stem and options.get("snapshot_only"):
                    refused.append(path.stem)
                    return GatewayJsonReadReport({}, {"error_type": "BlockingIOError"}, lock_busy=True)
                return native_receipt(paths_, path, **options)

            monkeypatch.setattr(request_active_index, "read_active_frontiers", enqueue_after_capture)
            monkeypatch.setattr(control_service, "read_json_snapshot", move_after_probe)
            monkeypatch.setattr(input_delivery_service, "_read_input_receipt_report", hold_peer_receipt)
            code, initial = _post(server, agent, "/client/turn-stop", {
                "conversation_id": "c-1", "message_id": "stop-late-peer-busy", "scope": "thread",
            })

        assert refused and code == 202 and initial["delivery_status"] == "unknown"
        operation = initial["operation_id"]
        receipt_path = paths.root / "control_operations" / f"{operation}.json"
        manifest = read_json_file(receipt_path)["stop_manifest"]
        assert manifest["pending_queue_coverage"]["names"] == [original.name]
        assert manifest["candidates"]["requests"] == [original.stem]
        outside = claimed.path.read_bytes()
        busy = False
        drain_stop_obligations(agent, paths)
        code, settled = _post(server, agent, f"/control-status/{operation}", None, method="GET")
        assert code == 200 and settled["operation_id"] == operation
        assert (settled["control_state"] == "completed") == (peer_session == "c-2")
        assert (settled["delivery_status"] == "accepted") == (peer_session == "c-2")
        assert claimed.path.read_bytes() == outside
        assert (paths.terminal / original.name).is_file()


def test_first_stop_retries_native_inventory_inside_remaining_http_time(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        ensure_gateway_folders(paths)
        code, queued = _post(server, agent, "/ask", {
            "conversation_id": "c-1", "prompt": "原请求", "metadata": {"message_id": "queue-before-pressure"},
        })
        assert code == 202
        original = queued["request_id"]
        while request_active_index.reconcile_active_slice(paths.inbox, wait=True):
            pass
        reads = []

        @contextmanager
        def native_after_pressure(path, **options):
            if path == request_active_index._database(paths.inbox) and options.get("read_only"):
                reads.append(options["deadline"])
                if len(reads) == 1:
                    raise ProjectionReadUnavailableError(
                        "control FD quota", reason="control_fd_capacity", retryable=True,
                    )
            with private_projection_connection(path, **options) as db:
                yield db

        remaining = _STOP_RESPONSE_MARGIN_SECONDS / 2
        monkeypatch.setattr(io, "gateway_request_remaining_seconds", lambda: remaining)
        monkeypatch.setattr(request_active_index, "private_projection_connection", native_after_pressure)
        code, initial = _post(server, agent, "/client/turn-stop", {
            "conversation_id": "c-1", "message_id": "last-http-window", "scope": "thread",
        })

        assert code in (200, 202)
        assert len(reads) >= 2 and reads[0] is None and reads[1] is not None
        operation = initial["operation_id"]
        receipt_path = paths.root / "control_operations" / f"{operation}.json"
        assert read_json_file(receipt_path)["stop_manifest"]["candidates"]["requests"] == [original]
        drain_stop_obligations(agent, paths)
        code, settled = _post(server, agent, f"/control-status/{operation}", None, method="GET")
        assert code == 200 and settled["control_state"] == "completed"
        proofs = settled["details"]["convergence"]["proofs"]
        assert all(proofs[key] is True for key in ("cancel_delivered", "physical_exit",
                                                   "terminal_committed", "capacity_released"))
