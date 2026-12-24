"""Gateway 等待代次与探针车道的确定性交错回归。"""

import json
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency.work_item_pool import ParkedFutureGroup
from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations

_WAIT = 8


def _claim(root, name):
    from agent_py_agent.agent.gateway_parts.io import (
        gateway_turn_transition,
        write_json_file_atomic,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders

    paths = gateway_paths_from_root(root / "gateway")
    ensure_gateway_folders(paths)
    path = paths.processing / f"{name}.json"
    with gateway_turn_transition(paths, name):
        write_json_file_atomic(path, {
            "id": name, "status": "processing", "execution_attempt_id": "attempt",
            "lease_epoch": 1, "lease_owner": "worker",
        })
    return GatewayClaim(path, name, "attempt", 1, "worker")


class _HeldStart:
    """测试可控的模型启动片，保留真实调度器及物理完成通知。"""

    deadline = None
    model_call_id = "held-call"

    def __init__(self, entered, release):
        self.entered, self.release = entered, release
        self.worker = Future()
        self.started = False
        self.start_threads = []

    def start(self):
        self.start_threads.append(current_thread().name)
        self.entered.set()
        assert self.release.wait(_WAIT)
        self.started = True

    def notify_when_ready(self, wake):
        self.worker.add_done_callback(lambda _: wake())

    def try_result(self):
        return SimpleNamespace(guard_outcome=None) if self.worker.done() else None

    def exited(self):
        return self.worker.done()


def test_blocked_physical_start_uses_dedicated_probe_and_leaves_other_owner_runnable(tmp_path):
    entered, release = Event(), Event()
    first = _HeldStart(entered, release)
    second = _HeldStart(Event(), Event())
    second.release.set()
    third = _HeldStart(Event(), Event())
    third.release.set()

    def steps(parked):
        return (yield parked)

    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="actual-body") as body,
          ThreadPoolExecutor(max_workers=2, thread_name_prefix="actual-ready") as ready):
        scheduler = GatewayRequestContinuations(body, max_running=1, ready_executor=ready, max_ready_running=2)
        claim = _claim(tmp_path, "first")
        result = scheduler.submit(claim, lambda: steps(first), owner_key="A")
        try:
            assert entered.wait(_WAIT)
            duplicate = scheduler.submit(claim, lambda: steps(third), owner_key="A")
            assert duplicate is result
            same_owner = scheduler.submit(_claim(tmp_path, "third"), lambda: steps(third), owner_key="A")
            independent = scheduler.submit(_claim(tmp_path, "second"), lambda: steps(second), owner_key="B")
            assert second.entered.wait(_WAIT)
            assert not third.entered.is_set()
            second.worker.set_result(None)
            assert independent.result(_WAIT).guard_outcome is None
            assert body.submit(lambda: 42).result(_WAIT) == 42
            assert not result.done()
        finally:
            release.set()
            for parked in (first, second, third):
                if not parked.worker.done():
                    parked.worker.set_result(None)
        assert result.result(_WAIT).guard_outcome is None
        assert same_owner.result(_WAIT).guard_outcome is None
        assert scheduler.drain().result(_WAIT) is None
    assert len(first.start_threads) == len(second.start_threads) == len(third.start_threads) == 1
    assert all(parked.start_threads[0].startswith("actual-ready") for parked in (first, second, third))


@pytest.mark.parametrize("claim_change", ["none", "cancel", "replace"])
@pytest.mark.parametrize("probe_busy", [True, False])
def test_settled_tool_resumes_without_probe_and_rechecks_claim(tmp_path, monkeypatch, claim_change, probe_busy):
    from contextvars import copy_context

    from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input
    from agent_py_agent.agent.concurrency.interrupt import is_interrupted
    from agent_py_agent.agent.gateway_parts import request_continuation

    held = _HeldStart(Event(), Event())
    claim = _claim(tmp_path, "tool")
    release_tool, subscribed, initial_probe = Event(), Event(), Event()
    reads = []
    read = request_continuation.read_json_snapshot

    def read_claim(path, **kwargs):
        result = read(path, **kwargs)
        if path == claim.path:
            reads.append(current_thread().name)
            if current_thread().name.startswith("probe"):
                initial_probe.set()
        return result

    monkeypatch.setattr(request_continuation, "read_json_snapshot", read_claim)

    def subscribe(current_claim, parked, wake):
        if current_claim is claim:
            subscribed.set()

    def model_steps():
        yield held

    from agent_py_agent.tests.kept_helpers import kept_bytes, put_kept

    def read_file():
        assert release_tool.wait(_WAIT)
        return kept_bytes(claim.path)

    def tool_steps():
        future = tool_wait_input.submit_wait_item(SimpleNamespace(run=read_file, captured_context=copy_context()))
        request = SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace(tool_wait_input_reply_enabled=False)),
                                  params=SimpleNamespace())
        [result] = yield from tool_wait_input.await_tool_futures_steps(request, [future])
        return result, is_interrupted()

    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="exec") as body,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="probe") as ready):
        scheduler = GatewayRequestContinuations(body, max_running=1, ready_executor=ready, subscribe_parked=subscribe)
        model = scheduler.submit(_claim(tmp_path, "model"), model_steps, owner_key="A") if probe_busy else None
        try:
            if probe_busy:
                assert held.entered.wait(_WAIT)
            tool = scheduler.submit(claim, tool_steps, owner_key="B")
            assert subscribed.wait(_WAIT)
            if not probe_busy:
                assert initial_probe.wait(_WAIT)
            contents = json.loads(kept_bytes(claim.path))
            if claim_change == "cancel":
                contents["cancel_requested"] = True
            elif claim_change == "replace":
                contents["lease_epoch"] += 1
            put_kept(claim.path, json.dumps(contents))
            release_tool.set()
            result, interrupted = tool.result(timeout=_WAIT / 2)
            assert json.loads(result) == contents
            assert interrupted is (claim_change != "none")
            assert [name.split("_")[0] for name in reads] == (["exec"] if probe_busy else ["probe", "exec"])
            assert model is None or not model.done()
        finally:
            release_tool.set()
            held.release.set()
            held.worker.set_result(None)
            scheduler.drain(cancel_active=False).result(_WAIT)


def test_obsolete_callback_cannot_requeue_current_park_generation(tmp_path, monkeypatch):
    claim = _claim(tmp_path, "recycled")
    parked_first = Future()
    parked_second = Future()
    first_group = ParkedFutureGroup((parked_first,))
    second_group = ParkedFutureGroup((parked_second,))
    wakes = []
    cleaned = []
    subscribed_twice = Event()
    second_probe_seen = Event()
    probe_count = 0

    def subscribe(_claim, group, wake):
        wakes.append(wake)
        if group is second_group:
            subscribed_twice.set()
        return lambda: cleaned.append(group)

    def steps():
        yield first_group
        yield second_group
        return "completed"

    original = second_group.ready

    def observed_ready():
        nonlocal probe_count
        probe_count += 1
        second_probe_seen.set()
        return original()

    monkeypatch.setattr(second_group, "ready", observed_ready)
    with ThreadPoolExecutor(max_workers=1) as body, ThreadPoolExecutor(max_workers=1) as ready:
        scheduler = GatewayRequestContinuations(body, max_running=1, ready_executor=ready,
                                               subscribe_parked=subscribe)
        result = scheduler.submit(claim, steps, owner_key="A")
        try:
            parked_first.set_result(None)
            assert subscribed_twice.wait(_WAIT) and second_probe_seen.wait(_WAIT)
            for _ in range(10):
                wakes[0]()
            # 已完成的旧 park 通知在新代次中既不改队列，也不进入探针。
            with scheduler._gate:
                assert not scheduler._ready
                assert probe_count == 1
            assert not result.done()
        finally:
            parked_second.set_result(None)
        assert result.result(_WAIT) == "completed"
        assert scheduler.drain().result(_WAIT) is None
    assert cleaned == [first_group, second_group]


def test_ready_pages_cover_overlapping_owner_heads_and_queue_without_skipping(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.gateway_parts.request_ready_index import (
        pending_ready_change,
        select_ready_requests,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    names = set()
    for i in range(320):
        # 最老 150 条同 owner。旧实现先拿 128 个 owner 首项，再跳过整页队列。
        user = "first" if i < 150 else f"user-{i}"
        payload = {"id": f"r-{i:03d}", "user_id": user, "channel": "chat", "created_at": i + 1}
        path = paths.inbox / f"{payload['id']}.json"
        names.add(path.name)
        from agent_py_agent.tests.kept_helpers import put_kept

        with pending_ready_change(path, payload):
            put_kept(path, json.dumps(payload))

    seen = set()
    cursor = None
    for _ in range(8):
        selected = select_ready_requests(paths.inbox, after=cursor)
        assert len(selected.candidates) <= 128
        seen.update(path.name for path, _ in selected.candidates)
        cursor = selected.cursor
        if cursor is None:
            break
    assert cursor is None
    assert seen == names


@pytest.fixture
def _legacy_ready_index():
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        yield


def test_history_wait_persists_outside_ready_lanes_until_stop_or_rearm(tmp_path, _legacy_ready_index):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.gateway_parts.request_ready_index import (
        pending_ready_change,
        reconcile_ready_slice,
        select_ready_requests,
        waiting_history_page,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    payload = {
        "id": "held",
        "history_preparation_episode": {
            "schema_version": "gateway_history_preparation_episode.v1",
            "request_id": "held", "thread_id": "thread", "episode_id": "episode",
            "wait_generation": 1, "status": "waiting",
        },
    }
    path = paths.inbox / "held.json"
    projection = paths.root / "request-ready.sqlite3"
    assert waiting_history_page(paths.inbox) == ((), "")
    assert not projection.exists()

    def publish(revision):
        with pending_ready_change(path, revision):
            path.write_text(json.dumps(revision))

    # 旧文件仍由原写侧对账发现，等待观察不创库。
    path.write_text(json.dumps(payload))
    assert waiting_history_page(paths.inbox) == ((), "")
    assert not projection.exists()
    reconcile_ready_slice(paths.inbox)
    assert projection.is_file()
    # 即使原重试时间或审计窗口已过，也只出现在独立的等待页。
    assert not select_ready_requests(paths.inbox, now=10**12).candidates
    assert waiting_history_page(paths.inbox, limit=1) == (((path, payload),), "")

    publish(dict(payload, cancel_requested=True))
    assert select_ready_requests(paths.inbox).candidates[0][0] == path
    assert not waiting_history_page(paths.inbox)[0]
    active = dict(payload["history_preparation_episode"], status="active")
    publish(dict(payload, history_preparation_episode=active))
    assert select_ready_requests(paths.inbox).candidates == ((path, dict(payload, history_preparation_episode=active)),)


def _claim_fixture(tmp_path, request_id="first", user_id="owner"):
    from agent_py_agent.agent.gateway_parts.io import write_gateway_request
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    path = write_gateway_request(paths, {"id": request_id, "user_id": user_id, "channel": "chat"})
    return paths, path


def _claim_row(db_path, sql, name):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(sql, (name,)).fetchone()


def test_claim_uses_one_ready_writer_and_returns_admission_quota(tmp_path, monkeypatch, _legacy_ready_index):
    from contextlib import contextmanager

    from agent_py_agent.agent.gateway_parts import queue_service
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready

    paths, path = _claim_fixture(tmp_path)
    _, same_owner = _claim_fixture(tmp_path, "same-owner")
    _, other_owner = _claim_fixture(tmp_path, "other-owner", "sparse-owner")
    legacy = paths.inbox / "legacy.json"
    legacy.write_text(json.dumps({"id": "legacy", "user_id": "legacy", "channel": "chat"}))
    ledger = paths.inbox.parent / "inbox-admission.sqlite3"
    reserved = "SELECT request_id FROM inbox_reservations WHERE request_id=?"
    assert _claim_row(ledger, reserved, path.stem) == (path.stem,)

    original = ready.private_projection_connection
    writes = []

    @contextmanager
    def counted(db_path, **kwargs):
        with original(db_path, **kwargs) as db:
            if not kwargs.get("read_only"):
                writes.append(db_path)
            yield db

    monkeypatch.setattr(ready, "private_projection_connection", counted)
    claim = queue_service.claim_request(paths, path)
    assert claim is not None and claim.path == paths.processing / path.name
    assert claim.path.is_file() and not path.exists()
    assert writes == [ready._database(paths.inbox)]
    assert _claim_row(ledger, reserved, path.stem) is None
    assert _claim_row(ledger, reserved, same_owner.stem) == (same_owner.stem,)
    index = ready._database(paths.inbox)
    row = "SELECT dirty FROM requests WHERE name=?"
    assert _claim_row(index, row, path.name) is None
    assert {item for item, _ in ready.select_ready_requests(paths.inbox).candidates} == {same_owner, other_owner}
    ready.reconcile_ready_slice(paths.inbox, stale_names=(path.name, legacy.name))
    assert _claim_row(index, row, path.name) is None
    assert {item for item, _ in ready.select_ready_requests(paths.inbox).candidates} == {
        same_owner, other_owner, legacy,
    }


def test_claim_remains_reconcilable_on_either_side_of_rename(tmp_path, monkeypatch, _legacy_ready_index):
    import pytest

    from agent_py_agent.agent.gateway_parts import queue_service
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready

    for moved in (False, True):
        paths, path = _claim_fixture(tmp_path / str(moved))
        target = paths.processing / path.name
        replace = type(path).replace

        def crash(source, destination):
            if (source, destination) != (path, target):
                return replace(source, destination)
            if moved:
                replace(source, destination)
            raise SystemExit("simulated process exit at canonical rename")

        with monkeypatch.context() as patch:
            patch.setattr(type(path), "replace", crash)
            with pytest.raises(SystemExit, match="simulated process exit"):
                queue_service.claim_request(paths, path)

        index = ready._database(paths.inbox)
        row = "SELECT dirty FROM requests WHERE name=?"
        assert _claim_row(index, row, path.name) == (1,)
        assert target.exists() is moved
        assert path.exists() is not moved
        ledger = paths.inbox.parent / "inbox-admission.sqlite3"
        assert _claim_row(ledger, "SELECT request_id FROM inbox_reservations WHERE request_id=?",
                          path.stem) == (path.stem,)
        ready.reconcile_ready_slice(paths.inbox, stale_names=(path.name,))
        assert _claim_row(index, row, path.name) == (None if moved else (0,))
        assert bool(ready.select_ready_requests(paths.inbox).candidates) is not moved
        assert target.exists() is moved


def test_claim_observation_before_rename_and_same_name_requeue(tmp_path, monkeypatch, _legacy_ready_index):
    import time

    from agent_py_agent.agent.gateway_parts import queue_service
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready
    from agent_py_agent.agent.gateway_parts.recovery import requeue_current_processing_request
    from agent_py_agent.agent.gateway_parts.request_binding import GatewayActiveTurnTransition

    paths, path = _claim_fixture(tmp_path)
    target = paths.processing / path.name
    replace = type(path).replace
    index = ready._database(paths.inbox)
    row = "SELECT revision, dirty FROM requests WHERE name=?"

    claim_revisions = []

    def check_before_rename(source, destination):
        if (source, destination) == (path, target):
            revision, dirty = _claim_row(index, row, path.name)
            assert dirty == 1
            claim_revisions.append(revision)
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(type(path), "replace", check_before_rename)
        claim = queue_service.claim_request(paths, path)
    assert claim is not None
    [old_revision] = claim_revisions
    assert _claim_row(index, row, path.name) is None
    assert not ready.select_ready_requests(paths.inbox).candidates

    observed, resume = Event(), Event()
    observe = ready._observe

    def pause_missing(inbox, candidate, stamp):
        result = observe(inbox, candidate, stamp)
        if candidate == path and stamp == "missing":
            observed.set()
            assert resume.wait(5)
        return result

    monkeypatch.setattr(ready, "_observe", pause_missing)
    due = time.time() + 60
    transition = GatewayActiveTurnTransition(claim.path, claim.request_id, claim.execution_attempt_id)
    with ThreadPoolExecutor(1) as pool:
        repair = pool.submit(ready.reconcile_ready_slice, paths.inbox, stale_names=(path.name,))
        try:
            assert observed.wait(5)
            assert requeue_current_processing_request(paths, claim, transition, not_before_at=due,
                                                      preserve_priority=True)
            new_revision, dirty = _claim_row(index, row, path.name)
            assert dirty == 0 and new_revision != old_revision
        finally:
            resume.set()
        repair.result()
    assert _claim_row(index, row, path.name) == (new_revision, 0)
    assert not ready.select_ready_requests(paths.inbox).candidates
    assert [item for item, _ in ready.select_ready_requests(paths.inbox, now=due + 1).candidates] == [path]


def test_failed_claim_rolls_back_after_concurrent_admission_metadata_update(tmp_path, monkeypatch, _legacy_ready_index):
    import time

    from agent_py_agent.agent.gateway_parts import queue_service, request_worker
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready
    from agent_py_agent.agent.gateway_parts.io import try_gateway_turn_transition

    paths, path = _claim_fixture(tmp_path)
    target = paths.processing / path.name
    original = json.loads(path.read_text())
    write = queue_service.write_json_file_atomic
    move = queue_service.move_pending_request
    update = request_worker.update_json_file_atomic
    index = ready._database(paths.inbox)
    row = "SELECT revision, dirty FROM requests WHERE name=?"
    before_projection, writer_blocked, resume = Event(), Event(), Event()
    revisions = [_claim_row(index, row, path.name)[0]]
    writer_reads = []

    def pause_before_projection(source, destination, *args, **kwargs):
        if (source, destination) == (path, target):
            before_projection.set()
            assert resume.wait(5)
        result = move(source, destination, *args, **kwargs)
        if (source, destination) == (target, path):
            revision, dirty = _claim_row(index, row, path.name)
            assert dirty == 0 and json.loads(path.read_text()) == original
            revisions.append(revision)
        return result

    rename = type(path).replace

    def record_claim_invalidation(source, destination):
        if (source, destination) == (path, target):
            revision, dirty = _claim_row(index, row, path.name)
            assert dirty == 1
            revisions.append(revision)
        return rename(source, destination)

    def fail_claim_write(destination, *args, **kwargs):
        if destination == target:
            assert _claim_row(index, row, path.name) is None
            assert not path.exists() and target.is_file()
            raise OSError("injected failure writing the original processing lease")
        return write(destination, *args, **kwargs)

    def record_update_read(destination, updater, **kwargs):
        def observe(current):
            writer_reads.append(current)
            return updater(current)
        return update(destination, observe, **kwargs)

    def publish_metadata():
        with try_gateway_turn_transition(paths, path.stem, create=False) as acquired:
            assert not acquired
        writer_blocked.set()
        return request_worker._write_admission_wait_field(
            path, {"admission_wait_at": time.time(), "admission_wait_reason": "queued"},
            expected_payload=original,
        )

    monkeypatch.setattr(type(path), "replace", record_claim_invalidation)
    monkeypatch.setattr(queue_service, "move_pending_request", pause_before_projection)
    monkeypatch.setattr(queue_service, "write_json_file_atomic", fail_claim_write)
    monkeypatch.setattr(request_worker, "update_json_file_atomic", record_update_read)
    with ThreadPoolExecutor(2) as pool:
        claim = pool.submit(queue_service.claim_request, paths, path)
        try:
            assert before_projection.wait(5)
            metadata = pool.submit(publish_metadata)
            assert writer_blocked.wait(5)
            assert not metadata.done() and not writer_reads
        finally:
            resume.set()
        assert claim.result(timeout=5) is None
        assert metadata.result(timeout=5)

    assert path.is_file() and not target.exists()
    assert writer_reads == [original]
    updated_revision, dirty = _claim_row(index, row, path.name)
    assert dirty == 0 and len({*revisions, updated_revision}) == 4
    page = ready.select_ready_requests(paths.inbox)
    assert [item for item, _ in page.candidates] == [path]
    final = page.candidates[0][1]
    assert {key: final[key] for key in original} == original
    assert final["admission_wait_reason"] == "queued"
    assert final["admission_wait_count"] == 1
    assert "execution_attempt_id" not in final


def test_ready_repair_cannot_restore_old_pin_between_commit_and_rename(tmp_path, monkeypatch, _legacy_ready_index):
    import time
    from types import SimpleNamespace

    import pytest

    from agent_py_agent.agent.gateway_parts import queue_service
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready
    from agent_py_agent.agent.gateway_parts.io import write_gateway_request

    paths, sparse = _claim_fixture(tmp_path, "unrelated", "sparse")
    due = time.time() + 600
    conversation = {"canonical_user_id": "u", "channel": "local", "channel_conversation_id": "shared"}
    first, second, eligible = [
        write_gateway_request(paths, {
            "id": request_id, "kind": "ask", "status": "pending", "user_id": "u",
            "conversation": conversation, "created_at": order,
            **({"not_before_at": due, "lease_epoch": 1, "pending_admission_attempt": {
                "request_id": request_id, "execution_attempt_id": f"attempt-{request_id}", "lease_epoch": 1,
            }} if order < 3 else {}),
        })
        for order, request_id in enumerate(("first-pin", "second-pin", "ready"), 1)
    ]
    before = ready.select_ready_requests(paths.inbox, include_pins=True)
    assert [pin.request_id for pin in before.pins] == [first.stem]
    replace = type(first).replace
    row = "SELECT dirty FROM requests WHERE name=?"
    index = ready._database(paths.inbox)
    in_rename, release = Event(), Event()
    rename_ns = []

    def hold_before_rename(source, destination):
        if (source, destination) != (first, paths.processing / first.name):
            return replace(source, destination)
        in_rename.set()
        assert release.wait(5)
        then = time.perf_counter_ns()
        moved = replace(source, destination)
        rename_ns.append(time.perf_counter_ns() - then)
        return moved

    monkeypatch.setattr(type(first), "replace", hold_before_rename)
    monkeypatch.setattr(
        queue_service, "time", SimpleNamespace(time=lambda: due + 1.0, monotonic=time.monotonic),
    )
    with ThreadPoolExecutor(1) as pool:
        claiming = pool.submit(queue_service.claim_request, paths, first)
        try:
            assert in_rename.wait(5)
            # 另一个真实连接已经看见 FULL commit，但维护写门仍被 rename 持有。
            assert _claim_row(index, row, first.name) == (1,)
            with pytest.raises(BlockingIOError):
                ready.reconcile_ready_slice(paths.inbox, stale_names=(first.name,))
            during = ready.select_ready_requests(paths.inbox, include_pins=True)
            assert eligible.name in during.blocked_names
            assert [pin.request_id for pin in during.pins] == [second.stem]
        finally:
            release.set()
        assert claiming.result() is not None

    assert _claim_row(index, row, first.name) is None
    ready.reconcile_ready_slice(paths.inbox, stale_names=(first.name,))
    assert _claim_row(index, row, first.name) is None
    after = ready.select_ready_requests(paths.inbox, include_pins=True)
    assert {path for path, _ in after.candidates} == {sparse, eligible}
    assert eligible.name in after.blocked_names
    assert [pin.request_id for pin in after.pins] == [second.stem]
    assert len(rename_ns) == 1
    print(f"claim_ready_lock_native_rename_ms={rename_ns[0] / 1e6:.3f}")


def test_claim_still_renames_once_when_ready_writer_is_busy_or_rename_fails(tmp_path, monkeypatch, _legacy_ready_index):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.gateway_parts import queue_service
    from agent_py_agent.agent.gateway_parts import request_ready_index as ready

    paths, path = _claim_fixture(tmp_path)
    target = paths.processing / path.name
    spare_paths, spare = _claim_fixture(tmp_path / "failed")
    spare_target = spare_paths.processing / spare.name
    replace = type(path).replace
    moves = []

    def observe(source, destination):
        if (source, destination) in {(path, target), (spare, spare_target)}:
            moves.append(source)
        if (source, destination) == (spare, spare_target):
            raise OSError("injected failure before canonical rename")
        return replace(source, destination)

    monkeypatch.setattr(type(path), "replace", observe)
    with ThreadPoolExecutor(1) as pool:
        with ready.private_projection_connection(ready._database(paths.inbox)):
            assert pool.submit(queue_service.claim_request, paths, path).result(timeout=5) is not None
    assert moves == [path] and target.is_file() and not path.exists()
    assert queue_service.claim_request(spare_paths, spare) is None
    assert moves == [path, spare] and spare.is_file() and not spare_target.exists()
    row = "SELECT dirty FROM requests WHERE name=?"
    index = ready._database(spare_paths.inbox)
    assert _claim_row(index, row, spare.name) == (1,)
    ready.reconcile_ready_slice(spare_paths.inbox, stale_names=(spare.name,))
    assert _claim_row(index, row, spare.name) == (0,)


def _observe_one_wait(monkeypatch, scheduler, transition):
    """用原观察者在第一次等待处交错推进，固定同步回调与工位释放的次序。"""
    class Observed(Exception):
        pass

    wakes = []
    monkeypatch.setattr(scheduler._gate, "notify", lambda: wakes.append(True))

    def wait(delay):
        transition(wakes)
        raise Observed

    monkeypatch.setattr(scheduler._gate, "wait", wait)
    try:
        with pytest.raises(Observed):
            scheduler._observe()
    finally:
        scheduler._publish_executor.shutdown(wait=False)


def _test_slice(scheduler, name, lane):
    from agent_py_agent.agent.gateway_parts.request_continuation import _RequestContinuation

    claim = SimpleNamespace(request_id=name, execution_attempt_id="test", lease_epoch=1)
    item = _RequestContinuation(claim, None, name)
    item.parked = SimpleNamespace(started=True, worker=SimpleNamespace(done=lambda: False), deadline=None)
    item.probe = lambda: False
    scheduler._active[item.key] = item
    scheduler._reserve(item, lane)
    return item


@pytest.mark.parametrize("saturated", [False, True])
def test_registration_coalesces_signals_and_respects_probe_capacity(monkeypatch, saturated):
    scheduler = GatewayRequestContinuations(None)
    busy = _test_slice(scheduler, "busy", "probe") if saturated else None
    item = _test_slice(scheduler, "parked", "body")
    item.advance = lambda: setattr(item, "park_generation", 2)
    item.parked.notify_when_ready = lambda wake: (wake(), wake())

    def transition(wakes):
        scheduler._advance(item, "body")
        scheduler._signal(item, 1)
        scheduler._signal(item, 2)
        assert item.enqueued == "probe"
        if saturated:
            assert not wakes
            scheduler._advance(busy, "probe")
        assert len(wakes) == 1
        assert scheduler._pick() == (item, "probe")

    _observe_one_wait(monkeypatch, scheduler, transition)


def test_only_a_shorter_continuation_timer_interrupts_a_wait(monkeypatch):
    import time

    scheduler = GatewayRequestContinuations(None, max_ready_running=3)
    original = _test_slice(scheduler, "original", "probe")
    scheduler._release(original)
    now = time.monotonic()
    scheduler._arm_timer(original, now + 60)
    later = _test_slice(scheduler, "later", "probe")
    earlier = _test_slice(scheduler, "earlier", "probe")
    later.parked.deadline = now + 120
    earlier.parked.deadline = now + 30

    def transition(wakes):
        scheduler._advance(later, "probe")
        assert not wakes
        scheduler._advance(earlier, "probe")
        assert len(wakes) == 1
        assert scheduler._deadlines[0][0] == earlier.parked.deadline

    _observe_one_wait(monkeypatch, scheduler, transition)
