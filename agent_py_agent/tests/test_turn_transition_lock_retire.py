"""Synthetic settled-turn bookkeeping. No adapter, model service or live home."""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import time
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_run_closeout import settle_terminal_task_run
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import io, request_worker, terminal_closeout_due
from agent_py_agent.agent.gateway_parts.paths import gateway_paths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.gateway_parts.request_client import (
    GatewayAskExecutionOptions,
    GatewayAskParams,
    _gateway_conversation_payload,
    _gateway_identity_metadata,
    gateway_request_workspace_payload,
)
from agent_py_agent.agent.gateway_parts.request_context import GatewayAskRunContext
from agent_py_agent.agent.gateway_parts.request_execution import _run_gateway_ask
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    resolve_storage_lane,
    validate_lane_receipt,
)
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_json, kept_text, put_kept

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX directory fd and flock lifecycle")

_FIXTURE_READY_SECONDS = 120
_SKIP_REASONS = ("release_pending", "binding_deadline", "proof_missing", "busy")


def _skip_counts():
    counts = terminal_closeout_due.closeout_watermark()["counts"]
    return {reason: counts.get(reason, 0) for reason in _SKIP_REASONS}


def _assert_skip(before, expected):
    after = _skip_counts()
    assert {reason: after[reason] - count for reason, count in before.items()} == {
        reason: int(reason == expected) for reason in _SKIP_REASONS
    }


@pytest.fixture
def settled_retire(monkeypatch):
    """Positive cases test retirement, not mailbox speed; never change the product wait policy."""
    native = request_worker._try_retire_settled_turn_locks

    def after_release(paths, rid, attempt, store, agent, archive, release):
        if release is not None:
            assert release.result(timeout=_FIXTURE_READY_SECONDS).action == "finished"
        # Still read the real SQLite proof, after publication, with a fixture-owned budget.
        with io.gateway_terminal_cleanup_scope(deadline=time.monotonic() + _FIXTURE_READY_SECONDS):
            return native(paths, rid, attempt, store, agent, archive, release)

    monkeypatch.setattr(request_worker, "_try_retire_settled_turn_locks", after_release)


def _agent(root, channel, *, actor_workers=0):
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    owner = {} if channel == "tui" else dict(my_agent_owner_provider="feishu", my_agent_owner_kind="user",
                                             my_agent_owner_id="ou_synthetic")
    config = AgentConfig(model_backend="echo", prompt_files=[], my_agent_home=str(root / "synthetic"),
                         conversation_actor_workers=actor_workers, **owner)
    agent = SimpleAgent(config, workspace)
    agent.backend = get_backend("echo", config)
    return agent


def _prepare(agent, channel, number):
    # The shared gateway owns the queue; the Feishu execution agent owns its own store.
    paths = (gateway_paths(agent) if channel == "tui" else
             gateway_paths_from_root(agent.home_paths.root / "owners/local/main/workspace/runtime/services/gateway"))
    rid = f"sample-{channel}-{number}"
    prompt = f"Sample turn {number}"
    if channel == "feishu":
        conversation = {"channel": "feishu", "channel_conversation_id": "oc_synthetic",
                        "channel_user_id": "ou_synthetic", "canonical_user_id": "ou_synthetic"}
        req = dict(prompt=prompt, save=True, source="http:feishu", conversation=conversation,
                   metadata={"channel": "feishu", "message_id": f"om_{number}"})
    else:
        ask = GatewayAskParams(prompt=prompt, chat_session_id="sample-session", interactive_approvals=True,
                               rich_transcript=True, tui_streaming=True, cli_chat_style=True, sealed_chunk_replay=True)
        conversation = _gateway_conversation_payload(ask)
        meta = _gateway_identity_metadata(ask, conversation)
        meta.update(message_id=rid, user_id=ask.canonical_user_id, host_path_display="basename")
        opts = GatewayAskExecutionOptions(save=True, tool_approval=True, rich_transcript=True, tui_streaming=True,
                                          cli_chat_style=True, sealed_chunk_replay=True)
        root = str(agent.effective_workspace_root)
        req = dict(goal=prompt, source="http:chat", priority="interactive", metadata=meta,
                   user_id=ask.canonical_user_id, conversation=conversation,
                   workspace=gateway_request_workspace_payload(root, [root]), **opts.to_payload())
    req.update(kind="ask", id=rid, status="processing", turn_phase="open", execution_attempt_id=f"attempt-{rid}",
               owner_id=agent.home_paths.owner_id)
    path = paths.processing / f"{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(req), encoding="utf-8")
    ctx = GatewayAskRunContext(agent, req, path, paths.responses / path.name, rid, lambda _chunk: None)
    result = _run_gateway_ask(ctx)
    assert result.backend == "echo" and result.runtime_status == "ok" and result.provider_http_attempt_count == 0
    assert result.archive_events == 2 and not result.conversation_persist_degraded
    current = json.loads(path.read_text())
    return paths, path, current


def _finish(agent, paths, path, row):
    response = {"id": row["id"], "ok": True, "status": "done", "response": "synthetic reply"}
    request_worker._finish_claimed_gateway_request(
        paths, path, row["id"], response, conversation_store=agent.conversation_store,
        execution_agent=agent, expected_execution_attempt_id=row["execution_attempt_id"],
        expected_lease_epoch=row.get("lease_epoch", 0),
    )
    assert json.loads(kept_text(paths.terminal / path.name))["terminal_response"]["response"] == "synthetic reply"
    assert json.loads(kept_text(paths.responses / path.name))["response"] == "synthetic reply"


def _locks(store, rid, task):
    digest = hashlib.sha256(rid.encode()).hexdigest()
    return (store.storage.guidance_turn_index_dir / f".{digest}.transition.lock",
            store.storage.tasks_dir / f".{task}.transition.lock")


def _disk_locks(store, rid, task):
    turn_lock, task_lock = _locks(store, rid, task)
    digest = hashlib.sha256(rid.encode()).hexdigest()
    probe = store.storage.guidance_turn_index_dir / digest / "__turn_transition.json"
    return (task_lock,) if kept_files.active_ref(probe) is not None else (turn_lock, task_lock)


def _files(root):
    return {p.relative_to(root) for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("channel", ["tui", "feishu"])
@pytest.mark.usefixtures("settled_retire")
def test_two_continuing_turns_remove_exactly_their_two_locks(tmp_path, monkeypatch, channel):
    agent = _agent(tmp_path, channel)
    root = agent.home_paths.root
    expected_owner = "local/main" if channel == "tui" else "providers/feishu/users/ou_synthetic"
    assert agent.home_paths.owner_id == expected_owner
    _finish(agent, *_prepare(agent, channel, 0))  # establish the conversation
    release = request_worker._release_claimed_gateway_actor
    project = request_worker._publish_claimed_terminal_projections
    before = {}
    published = {}

    def capture_release(*args, **kwargs):
        ticket = release(*args, **kwargs)
        assert kwargs["terminal"] is True
        before[args[2]["id"]] = _files(root)
        return ticket

    def capture_projection(paths, request_id, response, *, settlement_pending=None):
        result = project(paths, request_id, response, settlement_pending=settlement_pending)
        published[request_id] = _files(root)
        return result

    monkeypatch.setattr(request_worker, "_release_claimed_gateway_actor", capture_release)
    monkeypatch.setattr(request_worker, "_publish_claimed_terminal_projections", capture_projection)
    threads = set()
    for number in (1, 2):
        paths, path, row = _prepare(agent, channel, number)
        rid = row["id"]
        task = row["runtime_authority"]["task_id"]
        locks = _disk_locks(agent.conversation_store, rid, task)
        threads.add(row["conversation_claim"]["thread_id"])
        counts_before = _skip_counts()
        _finish(agent, paths, path, row)
        _assert_skip(counts_before, None)
        wanted = {p.relative_to(root) for p in locks}
        assert wanted <= before[rid]
        final = _files(root)
        assert published[rid] - final == wanted
        assert final - published[rid] == set()
        assert not any(p.exists() for p in locks)
    assert len(threads) == 1


@pytest.mark.parametrize("condition", ["backed", "multilink", "symlink", "busy", "open_task", "replay",
                                       "cancel", "stop_fence", "input_reference", "task_link", "settlement",
                                       "unconfirmed_actor", "failed_actor", "unknown_binding", "read_error"])
def test_unproved_or_in_use_is_left_for_l24(tmp_path, monkeypatch, condition):
    agent = _agent(tmp_path, "tui")
    paths, path, row = _prepare(agent, "tui", 1)
    task = row["runtime_authority"]["task_id"]
    turn_lock, lock = _locks(agent.conversation_store, row["id"], task)
    release = request_worker._release_claimed_gateway_actor
    extra = tmp_path / "synthetic-extra"
    waits = []
    pending = condition in {"open_task", "replay", "cancel", "stop_fence", "input_reference", "task_link",
                            "settlement", "unconfirmed_actor", "failed_actor",
                            "unknown_binding", "read_error"}
    if condition in {"replay", "cancel", "stop_fence", "unknown_binding"}:
        if condition == "unknown_binding":
            del row["runtime_authority"]
        elif condition == "stop_fence":
            row["tool_stop_fence"] = "synthetic-operation"
        else:
            row["replay_pending" if condition == "replay" else "cancel_requested"] = True
        io.write_json_file_atomic(path, row)
    if condition == "open_task":
        # A real unclosed TaskRun, not a guess from gateway status.
        open_run = agent.subagents.runtime_db.create_task_run(task_id=task)
        assert open_run["closed_at"] == 0

    def alter(*args, **kwargs):
        ticket = release(*args, **kwargs)
        if condition == "backed":
            lock.with_suffix("").write_text("owned data")
        elif condition == "multilink":
            os.link(lock, extra)
        elif condition == "symlink":
            extra.write_text("owned target")
            lock.unlink()
            lock.symlink_to(extra)
        elif condition == "input_reference":
            digest = hashlib.sha256(row["id"].encode()).hexdigest()
            refs = paths.root / "input_receipts/by_turn" / digest
            refs.mkdir(parents=True, exist_ok=True)
            (refs / "retained.json").write_text("{}")
        elif condition == "task_link":
            agent.conversation_store.tasks.bind({"thread_id": row["conversation_claim"]["thread_id"],
                                               "task_id": task, "status": "active"})
        elif condition == "unconfirmed_actor":
            return SimpleNamespace(done=lambda: False, result=lambda: waits.append("waited"))
        elif condition == "failed_actor":
            # A completed actor ticket may already carry a non-Exception callback failure.
            finished = Future()
            finished.set_exception(BaseException("synthetic stored failure"))
            return finished
        elif condition == "read_error":
            native = io._cleanup_orphan_lock_at
            def unavailable(fd, name, **options):
                if name in (turn_lock.name, lock.name):
                    raise OSError("unavailable")
                return native(fd, name, **options)
            monkeypatch.setattr(io, "_cleanup_orphan_lock_at", unavailable)
        return ticket

    monkeypatch.setattr(request_worker, "_release_claimed_gateway_actor", alter)
    if condition == "settlement":
        project = request_worker._publish_claimed_terminal_projections

        def mark_settlement(p, rid, resp, *, settlement_pending=None):
            result = project(p, rid, resp, settlement_pending=settlement_pending)
            marker = paths.root / "projection_state" / "terminal_complete" / path.name
            put_kept(marker, {**kept_json(marker), "settlement_pending": True})
            return result

        monkeypatch.setattr(request_worker, "_publish_claimed_terminal_projections", mark_settlement)
    before = _skip_counts()
    if condition == "busy":
        with _peer(_hold_task, agent.conversation_store.storage.root, task) as pipe:
            assert _recv(pipe) == "held"
            _finish(agent, paths, path, row)
            assert lock.exists()
            pipe.send("release")
        _assert_skip(before, "busy")
        old = time.time() - 90000
        os.utime(lock, (old, old))
        dirs = agent.conversation_store.storage.lock_sidecar_dirs()
        report = agent.conversation_store.gc_stale_ledger_records(
            now=time.time(), cursor={"phase": "locks", "lock_index": dirs.index(lock.parent)}, max_items=128,
        )
        assert report["cleaned_orphan_locks"] >= 1
        assert not lock.exists()
    else:
        _finish(agent, paths, path, row)
        assert lock.exists() and not waits
        _assert_skip(before, "release_pending" if condition == "unconfirmed_actor" else "proof_missing")
        if pending and turn_lock in _disk_locks(agent.conversation_store, row["id"], task):
            assert turn_lock.exists()
        if condition == "symlink":
            assert lock.is_symlink() and extra.read_text() == "owned target"


@pytest.mark.parametrize("clear", [True, False])
@pytest.mark.usefixtures("settled_retire")
def test_retained_attempt_only_retires_after_original_intent_clears(tmp_path, monkeypatch, clear):
    agent = _agent(tmp_path, "tui")
    paths, path, row = _prepare(agent, "tui", 1)
    row.update(lease_epoch=1, lease_owner="synthetic-worker")
    io.write_json_file_atomic(path, row)
    locks = _disk_locks(agent.conversation_store, row["id"], row["runtime_authority"]["task_id"])
    visited = []
    native = request_worker.terminal_closeout_intent.clear_committed_terminal_closeout

    def check(scope, request, intent):
        assert all(lock.exists() for lock in locks)
        has_intent = (
            request_worker.terminal_closeout_intent._read_kept_intent(
                scope, request["id"], request["execution_attempt_id"]
            ) is not None
            if kept_files.is_enabled(scope.root, scope="gateway")
            else intent.is_file()
        )
        visited.append(has_intent)
        return clear and native(scope, request, intent)

    monkeypatch.setattr(request_worker.terminal_closeout_intent, "clear_committed_terminal_closeout", check)
    _finish(agent, paths, path, row)
    # The canonical archive and the outer intent owner may both check the same idempotent clear.
    assert visited and visited[0] and (clear or all(visited))
    assert all(lock.exists() is not clear for lock in locks)


@pytest.mark.usefixtures("settled_retire")
def test_actual_actor_is_finished_before_retirement(tmp_path):
    from agent_py_agent.agent.conversation.conversation_actor import Admit

    agent = _agent(tmp_path, "tui", actor_workers=1)
    paths, path, row = _prepare(agent, "tui", 0)
    scheduler = request_worker.gateway_conversation_scheduler(paths, agent)
    key = request_worker.request_conversation_key(row) or row["id"]
    try:
        admit = Admit(request_worker.request_user_key(row), key, row["id"], row["execution_attempt_id"])
        assert scheduler.post(admit).result(timeout=_FIXTURE_READY_SECONDS).action == "admit"
        _finish(agent, paths, path, row)
        assert scheduler.sequencer.snapshot(key)["active"] is None
        assert not any(p.exists() for p in _locks(agent.conversation_store, row["id"], row["runtime_authority"]["task_id"]))
    finally:
        scheduler.close(wait=True)


def test_uncommitted_archive_does_not_release_or_retire(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.queue_service import (
        GatewayArchiveDisposition,
        GatewayArchiveResult,
    )

    agent = _agent(tmp_path, "tui")
    paths, path, row = _prepare(agent, "tui", 0)
    store = agent.conversation_store
    with store.guidance.ledger.turn_guard(row["id"]):
        pass
    locks = _disk_locks(store, row["id"], row["runtime_authority"]["task_id"])
    monkeypatch.setattr(request_worker, "archive_request",
                        lambda *_a, **_kw: GatewayArchiveResult(GatewayArchiveDisposition.RETRYABLE_IO))
    monkeypatch.setattr(request_worker, "_release_claimed_gateway_actor",
                        lambda *_a, **_kw: pytest.fail("no actor release before commit"))
    request_worker._finish_claimed_gateway_request(
        paths, path, row["id"], {"id": row["id"], "ok": True, "status": "done"},
        conversation_store=store, execution_agent=agent,
    )
    assert path.exists() and all(p.exists() for p in locks)


@pytest.mark.usefixtures("settled_retire")
def test_distinct_task_binding_not_request_name(tmp_path):
    agent = _agent(tmp_path, "tui")
    store, repo, paths = agent.conversation_store, agent.subagents.runtime_db, gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    rid, task, run, attempt = "transport-separate", "separate-task", "separate-run", "transport-attempt"
    path = paths.processing / f"{rid}.json"
    req = dict(id=rid, kind="ask", status="processing", turn_phase="open", execution_attempt_id=attempt,
               owner_id=agent.home_paths.owner_id, prompt="synthetic", save=True)
    io.write_json_file_atomic(path, req)
    record = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=task,
                                      run_id=run, role="main")
    writer = GatewayTaskBindingWriter(path, rid, execution_attempt_id=attempt)
    assert writer.bind_runtime_authority(dict(invocation_run_id=rid, task_id=task, run_id=run,
                                              agent_run_id=record["agent_run_id"], attempt_id=record["attempt_id"]))
    repo.settle_agent_run(agent_run_id=record["agent_run_id"], attempt_id=record["attempt_id"], status="done")
    settle_terminal_task_run(repo, store, run_id=run, task_id=task)
    assert repo.get_task_run(record["task_run_id"])["closed_at"] > 0
    repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id="other-open",
                             run_id="other-open-run", role="main")
    with store.tasks.transition_guard(rid):
        pass  # an unrelated lock with the request spelling
    guidance, bound = _locks(store, rid, task)
    decoy = _locks(store, rid, rid)[1]
    assert decoy.exists() and bound.exists()
    counts_before = _skip_counts()
    _finish(agent, paths, path, json.loads(path.read_text()))
    assert decoy.exists() and not guidance.exists() and not bound.exists()
    _assert_skip(counts_before, None)


def _sweep_owner_ledgers(home, now):
    # Use the registered owner-maintenance lane with its normal root discovery and page receipts.
    lane = resolve_storage_lane("conversation_ledgers")
    request = StorageLaneRequest("conversation_ledgers", home, now, {}, StorageLaneBudget(128, 8 << 20, None),
                                 False, False, None, None)
    for _ in range(256):
        receipt = validate_lane_receipt(lane(request))
        if receipt["complete"]:
            return
        request = replace(request, cursor=receipt["cursor"])
    pytest.fail("owner ledger lane did not finish its bounded pass")


@pytest.mark.parametrize("reason", ["release_pending", "binding_deadline"])
def test_deferred_retire_preserves_reply_until_owner_l24(tmp_path, monkeypatch, reason):
    from agent_py_agent.agent.conversation.conversation_actor import Admit, Steer

    agent = _agent(tmp_path, "tui", actor_workers=1)
    paths, path, row = _prepare(agent, "tui", 3)
    scheduler = request_worker.gateway_conversation_scheduler(paths, agent)
    owner, key = request_worker.request_user_key(row), request_worker.request_conversation_key(row) or row["id"]
    identity = owner, key, row["id"], row["execution_attempt_id"]
    locks = _disk_locks(agent.conversation_store, row["id"], row["runtime_authority"]["task_id"])
    release_seen, binding_seen, held_drains = [], [], []
    native_retire = request_worker._try_retire_settled_turn_locks
    native_proof = RuntimeRepository.closed_gateway_task_binding

    def spy_retire(paths, rid, attempt, store, agent, archive, release):
        release_seen.append((release, release.done()))
        with monkeypatch.context() as clock:
            if reason == "binding_deadline":
                # Only the canonical binding read sees an expired resource deadline.
                clock.setattr(io, "gateway_cleanup_deadline", lambda: 0.0)
            return native_retire(paths, rid, attempt, store, agent, archive, release)

    def spy_proof(repo, **options):
        try:
            result = native_proof(repo, **options)
        except ProjectionReadUnavailableError as error:
            binding_seen.append((options["deadline"], error.reason))
            raise
        binding_seen.append((options["deadline"], result))
        return result

    monkeypatch.setattr(request_worker, "_try_retire_settled_turn_locks", spy_retire)
    monkeypatch.setattr(RuntimeRepository, "closed_gateway_task_binding", spy_proof)
    try:
        assert scheduler.sequencer.decide(Admit(*identity)).action == "admit"
        if reason == "release_pending":
            # Queue a genuine control ahead of TurnFinished. Hold only the fixture executor's
            # first drain; the real scheduler creates and later resolves the original Future.
            with monkeypatch.context() as pause:
                pause.setattr(scheduler._executor, "submit", lambda fn, *args: held_drains.append((fn, args)))
                steer = scheduler.post(Steer(*identity))
                assert len(held_drains) == 1 and not steer.done()
        before = _skip_counts()
        _finish(agent, paths, path, row)
        assert len(release_seen) == 1 and release_seen[0][1] is (reason == "binding_deadline")
        assert binding_seen == ([] if reason == "release_pending" else [(0.0, "projection_read_deadline")])
        assert all(p.is_file() for p in locks)
    finally:
        for drain, args in held_drains:
            drain(*args)
        scheduler.close(wait=True)
    assert release_seen[0][0].result(timeout=0).action == "finished"
    assert scheduler.sequencer.snapshot(key)["active"] is None
    published = (paths.terminal / path.name, paths.responses / path.name)
    before_sweep = tuple(kept_bytes(p) for p in published)
    stamp = int(time.time()) - 24 * 3600
    for lock in locks:
        os.utime(lock, (stamp, stamp))
    _sweep_owner_ledgers(agent.home_paths, stamp + 24 * 3600 - 1)
    assert all(p.is_file() for p in locks)
    _sweep_owner_ledgers(agent.home_paths, stamp + 24 * 3600)
    assert not any(p.exists() for p in locks)
    assert tuple(kept_bytes(p) for p in published) == before_sweep
    _assert_skip(before, reason)


def _recv(pipe, *, timeout=25):
    assert pipe.poll(timeout), f"owned fixture peer timed out after {timeout}s"
    return pipe.recv()


@contextmanager
def _peer(target, *args):
    ctx = multiprocessing.get_context("spawn")
    theirs, ours = ctx.Pipe()
    proc = ctx.Process(target=target, args=(*args, theirs))
    proc.start()
    theirs.close()
    try:
        assert _recv(ours, timeout=_FIXTURE_READY_SECONDS) == "ready"
        yield ours
    finally:
        ours.close()
        proc.join(timeout=15)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=10)
    assert proc.exitcode == 0


def _hold_task(root, task, pipe):
    store = ConversationStore(root, initialize=False)
    pipe.send("ready")
    with store.tasks.transition_guard(task):
        pipe.send("held")
        assert pipe.recv() == "release"


def _increment(counter):
    counter.write_text(str(int(counter.read_text()) + 1))


def _waiter(root, task, counter, variant, pipe):
    import fcntl

    store = ConversationStore(root, initialize=False)
    data = store.storage.tasks_dir / f".{task}.transition"
    lock = data.with_suffix(".transition.lock")
    old = []
    seen = []

    def observe(fd):
        inode = os.fstat(fd).st_ino
        seen.append(inode)
        if not old:
            old.append(inode)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pipe.send(("blocked", inode))
            else:
                raise AssertionError("waiter must really encounter the cleaner's flock")

    if variant == "common":
        native = json_io._flock_descriptor
        def flock(fd, *, blocking=True):
            observe(fd)
            native(fd, blocking=blocking)
        json_io._flock_descriptor = flock
        def guard():
            return json_io.locked_json_path(data)
    else:
        native = io._flock_exclusive
        def flock(handle):
            observe(handle.fileno())
            native(handle)
        io._flock_exclusive = flock
        def guard():
            return store.tasks.transition_guard(task)

    pipe.send("ready")
    if pipe.recv() == "exit":
        return
    with guard():
        assert seen[:2] == [old[0], lock.stat().st_ino] and seen[0] != seen[1]
        pipe.send(("fresh", seen[:2]))
        assert pipe.recv() == "count"
        _increment(counter)
    for _ in range(199):
        with guard():
            _increment(counter)
    pipe.send("done")


@pytest.mark.parametrize("variant", ["gateway", "common"])
@pytest.mark.usefixtures("settled_retire")
def test_old_fd_waiter_reopens_fresh_inode_and_excludes_other_writer(tmp_path, monkeypatch, variant):
    agent = _agent(tmp_path, "tui")
    paths, path, row = _prepare(agent, "tui", 2)
    store = agent.conversation_store
    task = row["runtime_authority"]["task_id"]
    _, lock = _locks(store, row["id"], task)
    old = lock.stat().st_ino
    counter = tmp_path / "counter.txt"
    counter.write_text("0")
    native = io._try_flock_exclusive
    observations = []
    with lock.open("rb"), _peer(_waiter, store.storage.root, task, counter, variant) as pipe:
        def during_cleanup(handle):
            acquired = native(handle)
            if acquired and os.fstat(handle.fileno()).st_ino == old and not observations:
                observations.append("started")
                pipe.send("start")
                observations.append(_recv(pipe))
            return acquired

        monkeypatch.setattr(io, "_try_flock_exclusive", during_cleanup)
        _finish(agent, paths, path, row)
        if not observations:
            pipe.send("exit")
        assert observations == ["started", ("blocked", old)]
        phase, inodes = _recv(pipe)
        assert phase == "fresh" and inodes == [old, lock.stat().st_ino]
        with pytest.raises(BlockingIOError), store.tasks.transition_guard(task, blocking=False):
            pass
        pipe.send("count")
        for _ in range(200):
            with store.tasks.transition_guard(task):
                _increment(counter)
        assert _recv(pipe) == "done"
    assert counter.read_text() == "400"
