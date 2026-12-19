"""Wave V3 的 PTY 并发边界与来源配置缓存回归。"""

import errno
import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability import agents_source_processes as sources
from agent_py_agent.agent.capability.agents_source_contract import AgentsContractError
from agent_py_agent.agent.path_access_policy import (
    _current_persona_owner_memo,
    _persona_dir_stamp,
    _persona_owner_homes,
)
from agent_py_agent.agent.tooling import pty_sessions as pty
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.managed_user_governance import (
    _default_policy,
    _GovernanceControl,
)


def _session(owner, *, master_fd=-1):
    return pty.PtySession(
        "pty-wave-v3", "fixture", SimpleNamespace(pid=42), master_fd, 1.0, 1.0,
        pty.PtyAccessScope(str(owner), "thread", (), (), ()),
        execution_scope=pty.ProcessExecutionScope(owner_home=str(owner), run_id="wave-v3-run"),
    )


@pytest.mark.parametrize("state,keep_watching", [("active", True), ("retiring", False), ("fd_closing", False)])
def test_shared_read_watch_yields_to_retirement_when_the_read_lock_is_held(monkeypatch, tmp_path,
                                                                          state, keep_watching):
    reader, writer = os.pipe()
    callback = None

    def capture(readers, finish, *, observe):
        nonlocal callback
        callback = (next(iter(readers.values())), finish)

    monkeypatch.setattr(pty, "watch_native_reads", capture)
    session = _session(tmp_path, master_fd=reader)
    try:
        pty._drain_session_io(None, session)
        with session.read_lock:
            if state != "active":
                with session.io_condition:
                    setattr(session, state, True)
            assert callback[0]() is keep_watching
    finally:
        if callback is not None:
            callback[1](None)
        os.close(reader)
        os.close(writer)


def test_terminal_tail_stops_at_the_existing_ring_capacity(monkeypatch, tmp_path):
    session = _session(tmp_path)
    remaining = pty._MAX_BUFFER_BYTES + 8192
    consumed = 0

    def always_readable(fd, size):
        nonlocal consumed, remaining
        assert fd == session.master_fd
        size = min(size, remaining)
        remaining -= size
        consumed += size
        return b"x" * size

    monkeypatch.setattr(pty, "os", SimpleNamespace(read=always_readable))
    with session.read_lock:
        pty._drain_terminal_tail(session)
    assert consumed == session.next_cursor == len(session.output) == pty._MAX_BUFFER_BYTES
    assert remaining == 8192
    assert session.io_users == 0


def _worker_starts(monkeypatch, session_id):
    workers = []
    start = threading.Thread.start

    def track(thread):
        if thread.name.endswith(session_id):
            workers.append(thread)
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", track)
    return workers


@pytest.mark.parametrize("fail_first", [False, True], ids=["unconfirmed", "exception"])
def test_concurrent_stop_calls_share_one_worker_and_a_finished_attempt_can_retry(monkeypatch, tmp_path, fail_first):
    registry = pty.PtySessionRegistry()
    session = _session(tmp_path)
    registry._sessions[session.session_id] = session
    workers = _worker_starts(monkeypatch, session.session_id)
    entered, release = threading.Event(), threading.Event()
    closes = []

    def blocked_close(session_id):
        assert session_id == session.session_id
        closes.append(threading.get_ident())
        entered.set()
        assert release.wait(5)
        if fail_first and len(closes) == 1:
            raise OSError("first close failed")
        return session

    def stop():
        return registry.request_stop(owner_home=tmp_path, run_id="wave-v3-run")

    monkeypatch.setattr(registry, "close", blocked_close)
    assert stop() == (session.session_id,)
    try:
        assert entered.wait(4)
        with ThreadPoolExecutor(max_workers=4) as callers:
            requests = [callers.submit(stop) for _ in range(8)]
            assert all(request.result(4) == (session.session_id,) for request in requests)
        assert len(workers) == 1
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
    assert closes == [workers[0].ident, workers[0].ident]
    # 关闭尚未确认，已结束的尝试不能阻止下一次清退。
    assert stop() == (session.session_id,)
    assert len(workers) == 2
    workers[-1].join(5)
    assert not workers[-1].is_alive()


def test_pending_cleanup_proof_reuses_worker_without_losing_ack(monkeypatch, tmp_path):
    registry = pty.PtySessionRegistry()
    session = _session(tmp_path)
    workers = _worker_starts(monkeypatch, session.session_id)
    entered, release = threading.Event(), threading.Event()
    delivered = []

    def acknowledge(snapshot):
        delivered.append(snapshot)
        entered.set()
        return release.wait(5)

    late = []

    def acknowledge_late(snapshot):
        late.append(snapshot)
        return True

    proof = pty._PtyCleanupProof(session.session_id, session.execution_scope, not_started=True,
                                 consumers=[acknowledge])
    registry._cleanup_proofs[session.session_id] = proof
    pty._start_cleanup_proof_checkpoint(registry, session.session_id)
    try:
        assert entered.wait(4)
        with registry._lock:
            proof.consumers.append(acknowledge_late)
        for _ in range(8):
            pty._start_cleanup_proof_checkpoint(registry, session.session_id)
        assert len(workers) == 1
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
    assert len(delivered) == 1 and delivered[0]["outcome"] == "not_started"
    assert late == delivered
    assert session.session_id not in registry._cleanup_proofs


def test_failed_stop_worker_launch_releases_its_reservation(monkeypatch, tmp_path):
    registry = pty.PtySessionRegistry()
    session = _session(tmp_path)
    registry._sessions[session.session_id] = session
    start = threading.Thread.start
    workers = []
    failed_once = False

    def fail_once(thread):
        nonlocal failed_once
        if thread.name.endswith(session.session_id):
            if not failed_once:
                failed_once = True
                raise RuntimeError("test start failed")
            workers.append(thread)
        return start(thread)

    def close(session_id):
        assert session_id == session.session_id
        return session

    monkeypatch.setattr(threading.Thread, "start", fail_once)
    monkeypatch.setattr(registry, "close", close)
    with pytest.raises(RuntimeError, match="test start failed"):
        registry.request_stop(owner_home=tmp_path, run_id="wave-v3-run")
    assert registry.request_stop(owner_home=tmp_path, run_id="wave-v3-run") == (session.session_id,)
    assert len(workers) == 1
    workers[0].join(5)
    assert not workers[0].is_alive()


def test_stop_after_unconfirmed_close_retries_in_original_worker(monkeypatch, tmp_path):
    registry = pty.PtySessionRegistry()
    session = _session(tmp_path)
    registry._sessions[session.session_id] = session
    workers = _worker_starts(monkeypatch, session.session_id)
    checking_proof, release = threading.Event(), threading.Event()
    closes = []

    def close(session_id):
        assert session_id == session.session_id
        closes.append(threading.get_ident())
        return session

    def checkpoint(current, session_ids):
        assert current is registry and session_ids == (session.session_id,)
        if len(closes) == 1:
            checking_proof.set()
            assert release.wait(5)
        return {}

    monkeypatch.setattr(registry, "close", close)
    monkeypatch.setattr(pty, "_checkpoint_cleanup_proofs", checkpoint)
    assert registry.request_stop(owner_home=tmp_path, run_id="wave-v3-run") == (session.session_id,)
    try:
        assert checking_proof.wait(4)
        assert registry.request_stop(owner_home=tmp_path, run_id="wave-v3-run") == (session.session_id,)
        assert len(workers) == 1
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
    assert closes == [workers[0].ident, workers[0].ident]


def _source_config(home, revision=1):
    content = b"# temporary source\n"
    default = home / "AGENTS.md"
    default.parent.mkdir(parents=True, exist_ok=True)
    default.write_bytes(content)
    path = home / "persona/agents_source.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = home.relative_to(next(parent for parent in home.parents if parent.name == "owners"))
    path.write_text(json.dumps({
        "schema_version": 1, "owner": owner.as_posix(), "kind": "owner_default",
        "value": str(default), "revision": revision, "updated_by": owner.as_posix(),
        "updated_at": 1000.0, "identity": hashlib.sha256(content).hexdigest(),
    }), encoding="utf-8")
    return path


@pytest.fixture
def owner_sources(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "root"
    main = root / "owners/local/main"
    feishu = root / "owners/providers/feishu/users/ou_wave_v3"
    (root / "owners/local/users").mkdir(parents=True)
    (root / "owners/providers/feishu/groups").mkdir(parents=True)
    for home in (main, feishu):
        _source_config(home)
    current_configuration = sources._current_configuration
    reads = []

    def observe(home, root):
        reads.append(home)
        return current_configuration(home, root)

    def uncached():
        stamp = tuple(_persona_dir_stamp(path) for path in _current_persona_owner_memo(root).containers)
        entries = tuple((str(home), current_configuration(home, root)) for home in _persona_owner_homes(root))
        return sources.FullAccessSourceConfigurations(stamp, entries)

    monkeypatch.setattr(sources, "_current_configuration", observe)
    return root, main, feishu, reads, uncached


@pytest.mark.parametrize("change", ["mtime", "size", "directory", "add-owner", "revision", "delete", "stat-error"])
def test_full_access_shares_validated_read_and_recovers_on_dependency_changes(owner_sources, monkeypatch, change):
    root, main, feishu, reads, uncached = owner_sources
    full = sources.process_source_configurations(main, full_access=True)
    assert full == uncached() and len(reads) == 2
    reads.clear()
    assert sources.process_source_configurations_current(full, owner_home=main, full_access=True)
    assert sources.process_source_configurations(main, full_access=True) == full
    assert reads == []

    config = feishu / "persona/agents_source.json"
    if change == "mtime":
        before = config.stat()
        os.utime(config, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    elif change == "size":
        config.write_bytes(config.read_bytes() + b" ")
    elif change == "directory":
        directory = feishu.parent
        before = directory.stat()
        os.utime(directory, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    elif change == "add-owner":
        _source_config(feishu.with_name("ou_added"))
    elif change == "revision":
        _source_config(feishu, revision=2)
    elif change == "delete":
        config.unlink()
    else:
        stat_original = os.stat

        def rejected_stat(path, *, dir_fd=None, follow_symlinks=True):
            if path == config and not follow_symlinks:
                raise PermissionError(errno.EACCES, "stat denied by test")
            return stat_original(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(os, "stat", rejected_stat)

    assert sources.process_source_configurations(main, full_access=True) == uncached()
    assert set(reads) == set(_persona_owner_homes(root))
    if change in {"revision", "delete", "add-owner"}:
        assert not sources.process_source_configurations_current(full, owner_home=main, full_access=True)


def test_feishu_scoped_read_and_revision_still_bypass_full_access_cache(owner_sources):
    _, main, feishu, reads, uncached = owner_sources
    full = sources.process_source_configurations(main, full_access=True)
    reads.clear()
    scoped = sources.process_source_configurations(feishu)
    assert reads == [feishu]
    assert scoped == tuple(item for item in full if item[0] == str(feishu))
    _source_config(feishu, revision=2)
    assert not sources.process_source_configurations_current(scoped, owner_home=feishu)
    assert reads == [feishu, feishu]
    assert sources.process_source_configurations(main, full_access=True) == uncached()


def test_full_access_rejects_a_replaced_config_parent_even_when_leaf_inode_is_unchanged(owner_sources):
    _, main, feishu, reads, _ = owner_sources
    previous = sources.process_source_configurations(main, full_access=True)
    original = feishu / "persona"
    moved = original.rename(feishu / "saved-persona")
    original.symlink_to(moved, target_is_directory=True)
    reads.clear()
    assert not sources.process_source_configurations_current(previous, owner_home=main, full_access=True)
    assert feishu in reads
    with pytest.raises(AgentsContractError, match="AGENTS_SOURCE_UNSAFE_PATH"):
        sources.process_source_configurations(main, full_access=True)


def test_full_access_rechecks_the_managed_owner_governance_authority(owner_sources):
    root, main, _, reads, uncached = owner_sources
    LocalUserLifecycle(LocalUserStore(root)).create("alice", idempotency_key="wave-v3-user-001")
    alice = root / "owners/local/alice"
    _source_config(alice, revision=4)
    governance = _GovernanceControl(root, "alice")
    policy = dict(_default_policy("local/alice"), revision=1)
    governance.write(("governance_policy.json",), policy)
    full = sources.process_source_configurations(main, full_access=True)
    assert full == uncached() and dict(full)[str(alice)][-1] == 4
    reads.clear()
    assert sources.process_source_configurations_current(full, owner_home=main, full_access=True)
    assert reads == []

    governance.write(("governance_policy.json",), dict(policy, revision=2, persona_mode="admin_locked"))
    assert not sources.process_source_configurations_current(full, owner_home=main, full_access=True)
    current = sources.process_source_configurations(main, full_access=True)
    assert alice in reads and current == uncached()
    assert dict(current)[str(alice)][-1] == 0


@pytest.mark.parametrize("relative", ["providers/feishu/users/owners", "providers/owners/groups/synthetic"])
def test_implicit_owner_change_still_retires_full_access_in_its_own_root(tmp_path, relative):
    root = tmp_path.resolve() / "store"
    main = root / "owners/local/main"
    peer = root / "owners" / relative
    main.mkdir(parents=True)
    peer.mkdir(parents=True)
    full = sources.process_source_configurations(main, full_access=True)
    proposed = (*sources._current_configuration(peer, root)[:-1], 1)
    assert str(peer) not in dict(full)
    assert sources.process_source_change_affects(full, str(peer), proposed, bound_scope=(main, True))
    other = root.parent / "another/owners/local/main"
    assert not sources.process_source_change_affects(full, str(peer), proposed, bound_scope=(other, True))
