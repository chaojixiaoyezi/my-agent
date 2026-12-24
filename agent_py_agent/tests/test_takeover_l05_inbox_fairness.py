from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from agent_py_agent.agent.gateway_parts.inbox_fairness import (
    GatewayInboxPolicy,
    GatewayInboxRefused,
    GatewayLaneFairness,
    release_gateway_inbox,
    reserve_gateway_inbox,
)
from agent_py_agent.agent.gateway_parts.io import write_gateway_request
from agent_py_agent.agent.gateway_parts.paths import GatewayPaths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import (
    drop_kept,
    kept_bytes,
    kept_exists,
    kept_paths,
    kept_text,
    put_kept,
)


def _move_kept(src, dst):
    put_kept(dst, kept_bytes(src))
    drop_kept(src)


@pytest.fixture
def legacy_inbox_ledger():
    with kept_files.writable_process_scope(False):
        yield


def _payload(request_id, owner, text="synthetic"):
    return {"id": request_id, "user_id": owner, "goal": text, "status": "pending"}


def test_inbox_wal_uses_normal_synchronous_for_cold_and_warm_connections(tmp_path):
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.gateway_parts.inbox_fairness import _connect, _initialize

    with closing(sqlite3.connect(tmp_path / "initialize.sqlite3")) as conn:
        _initialize(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (1,)

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    with _connect(paths, create=True) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (1,)
    with _connect(paths) as conn:
        assert conn.execute("PRAGMA synchronous").fetchone() == (1,)


def test_terminal_segment_index_writer_enables_fullfsync(tmp_path):
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import _segment_index

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    with _segment_index(paths, write=True) as conn, conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (2,)


def test_configured_policy_does_not_change_the_canonical_path_identity(tmp_path):
    policy = GatewayInboxPolicy(10, 20, 1000, 2500)
    configured = gateway_paths_from_root(tmp_path, inbox_policy=policy)
    default = gateway_paths_from_root(tmp_path)
    assert vars(configured) == vars(default)
    assert configured.inbox_policy is policy


def test_concurrent_owner_and_global_admission_are_both_exact(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(4, 6, 0, 0))
    ensure_gateway_folders(paths)
    barrier = threading.Barrier(8)

    def enqueue(i):
        barrier.wait(5)
        try:
            return write_gateway_request(paths, _payload(f"ask-{i}", "owner-a"))
        except GatewayInboxRefused as failure:
            assert failure.effect_outcome == "not_started" and failure.bound == "owner_count"
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        accepted = [path for path in pool.map(enqueue, range(8)) if path is not None]
    assert len(accepted) == len(kept_paths(paths.inbox, "*.json")) == 4
    for i in range(2):
        write_gateway_request(paths, _payload(f"other-{i}", "owner-b"))
    with pytest.raises(GatewayInboxRefused) as refused:
        write_gateway_request(paths, _payload("third", "owner-c"))
    assert refused.value.bound == "gateway_count" and not kept_exists(paths.inbox / "third.json")

    moved = accepted[0]
    _move_kept(moved, paths.processing / moved.name)
    worker_paths = GatewayPaths(**vars(paths))
    assert worker_paths.inbox_policy is None
    release_gateway_inbox(worker_paths, moved.stem)
    release_gateway_inbox(worker_paths, moved.stem)
    assert kept_exists(write_gateway_request(paths, _payload("third", "owner-c")))


def test_prepublish_failure_refunds_reservation_and_keeps_accepted_replay(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(1, 1, 0, 0))
    ensure_gateway_folders(paths)
    payload = _payload("first", "owner")
    with pytest.raises(OSError), reserve_gateway_inbox(paths, payload, source="request"):
        raise OSError("simulated writer failed before first durable commitment")
    accepted = write_gateway_request(paths, _payload("second", "owner"))
    with pytest.raises(GatewayInboxRefused):
        write_gateway_request(paths, payload)
    assert write_gateway_request(paths, _payload("second", "owner")) == accepted
    assert not kept_exists(paths.inbox / "first.json")


def test_bytes_are_measured_on_real_writer_format_before_commit(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(0, 0, 150, 0))
    ensure_gateway_folders(paths)
    first = _payload("first", "owner", "汉字")
    accepted = write_gateway_request(paths, first)
    with pytest.raises(GatewayInboxRefused) as refused:
        write_gateway_request(paths, _payload("second", "owner", "汉字"))
    assert refused.value.bound == "owner_bytes"
    assert refused.value.occupied == len(kept_bytes(accepted))
    with pytest.raises(GatewayInboxRefused) as oversized:
        write_gateway_request(paths, _payload("huge", "other", "汉" * 100))
    assert not oversized.value.retryable
    assert not kept_exists(paths.inbox / "second.json") and not kept_exists(paths.inbox / "huge.json")


# 12-22：请求记录超过 1 MiB 就写不回去。以前 1 MiB 以上的消息被说成"消息标识冲突"；刚好塞得下的那几 KB 更糟，收下后补写
#   字段时超限，回合永远停在 processing。现在收下之前就按"消息太长"拒绝，并给处理过程留出余量。
@pytest.mark.parametrize("size", [1_044_000, 1_500_000])
def test_a_message_that_could_not_be_written_back_is_refused_as_too_long(tmp_path, size):
    from agent_py_agent.agent.gateway_parts.gateway_state_bounds import (
        GATEWAY_INTAKE_MAX_BYTES,
        GATEWAY_RECORD_MAX_BYTES,
    )
    from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(32, 250, 16 << 20, 64 << 20))
    ensure_gateway_folders(paths)
    with pytest.raises(GatewayInboxRefused) as refused:
        write_gateway_request(paths, _payload("too-long", "owner", "x" * size))
    assert (refused.value.error_code, refused.value.retryable) == ("GATEWAY_INBOX_PAYLOAD_TOO_LARGE", False)
    assert refused.value.limit == GATEWAY_INTAKE_MAX_BYTES and refused.value.requested > size
    assert not kept_paths(paths.inbox, "*.json")

    longest = write_gateway_request(paths, _payload("fits", "owner", "x" * (GATEWAY_INTAKE_MAX_BYTES - 200)))
    room = GATEWAY_RECORD_MAX_BYTES - GATEWAY_INTAKE_MAX_BYTES - 1000
    assert update_json_file_atomic(longest, lambda row: {**row, "lease": "y" * room}, require_existing=True)["lease"]
    assert json.loads(kept_text(longest))["lease"]


def test_each_lane_rotates_only_after_a_real_admission():
    state = GatewayLaneFairness()
    rows = {"a": ["a1", "a2", "a3"], "b": ["b1", "b2"], "c": ["c1"]}
    assert list(state.ordered("foreground", rows)) == ["a1", "b1", "c1", "a2", "b2", "a3"]

    # a1 阻塞时不扣工位，b1 领取成功后只有前台车道移动。
    state.served("foreground", "b")
    rows = {"a": ["a1", "a2"], "b": ["b2"], "c": ["c1"]}
    assert list(state.ordered("foreground", rows)) == ["a1", "c1", "b2", "a2"]
    assert list(state.ordered("recovery", rows)) == ["a1", "b2", "c1", "a2"]
    assert list(state.ordered("foreground", {})) == []
    assert "foreground" not in state._lanes


def test_real_http_ask_saturation_is_unstarted_and_receipt_replay_works(tmp_path):
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(1, 0, 0, 0))
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=None, bind_host="127.0.0.1"))
    server.start()
    port = server.server.server_address[1]

    def offer(message_id, owner):
        body = {"goal": "synthetic contract", "user_id": owner,
                "metadata": {"message_id": message_id, "delivery_intent": "queue"}}
        return urlopen(Request(f"http://127.0.0.1:{port}/ask",
                               data=json.dumps(body).encode(), headers={
                                   "Content-Type": "application/json",
                                   "X-Gateway-Token": server._local_client_credential,
                               }),
                       timeout=6)

    try:
        with offer("original", "user-one") as response:
            assert response.status == 202
            first = json.load(response)["request_id"]
        before = set(kept_paths(paths.root / "input_receipts", "*.json"))
        with pytest.raises(HTTPError) as denied:
            offer("new", "user-one")
        with denied.value as response:
            body = json.load(response)
            assert response.code == 503 and response.headers["Retry-After"] == "2"
            assert body["error_code"] == "GATEWAY_INBOX_SATURATED" and body["effect_outcome"] == "not_started"
        assert before == set(kept_paths(paths.root / "input_receipts", "*.json"))

        with offer("original", "user-one") as response:
            assert response.status == 202 and json.load(response)["request_id"] == first
        # 本地授权 token 始终是同一宿主 owner，正文 user_id 不能逃避子配额。
        with pytest.raises(HTTPError) as spoofed:
            offer("other-owner", "user-two")
        with spoofed.value as response:
            assert response.code == 503 and json.load(response)["bound"] == "owner_count"

        original = paths.inbox / f"{first}.json"
        drop_kept(original)
        release_gateway_inbox(GatewayPaths(**vars(paths)), first)
        with offer("original", "user-one") as response:
            assert response.status == 202 and json.load(response)["request_id"] == first
        assert kept_exists(original)
        with pytest.raises(HTTPError) as still_full:
            offer("new", "user-one")
        with still_full.value as response:
            assert response.code == 503 and json.load(response)["occupied"] == 1

        _move_kept(original, paths.processing / original.name)
        release_gateway_inbox(GatewayPaths(**vars(paths)), first)
        with offer("new", "user-one") as response:
            assert response.status == 202
    finally:
        server.stop()


def test_refund_busy_recovers_only_the_positively_aborted_reservation(tmp_path, monkeypatch, legacy_inbox_ledger):
    from agent_py_agent.agent.gateway_parts import inbox_fairness

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(1, 1, 0, 0))
    ensure_gateway_folders(paths)

    def lock_busy(*args):
        raise BlockingIOError("synthetic transient ledger lock")

    with monkeypatch.context() as patch:
        patch.setattr(inbox_fairness, "_remove", lock_busy)
        with pytest.raises(RuntimeError, match="no durable offer"):
            with reserve_gateway_inbox(paths, _payload("cancelled", "owner"), source="request"):
                raise RuntimeError("no durable offer")
    with inbox_fairness._connect(paths) as conn:
        ticket, = conn.execute(
            "SELECT ticket FROM inbox_reservations WHERE request_id='cancelled'"
        ).fetchone()
        conn.execute("UPDATE inbox_reservations SET probe_at=0 WHERE request_id='cancelled'")
    assert write_gateway_request(paths, _payload("accepted", "owner")).exists()
    assert ticket not in inbox_fairness._ABORTED_TICKETS


def test_late_refund_cannot_remove_a_replayed_reservation(tmp_path, legacy_inbox_ledger):
    from agent_py_agent.agent.gateway_parts import inbox_fairness

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(1, 1, 0, 0))
    ensure_gateway_folders(paths)
    same = _payload("same", "owner")

    with reserve_gateway_inbox(paths, same, source="request"):
        with inbox_fairness._connect(paths) as conn:
            stale, = conn.execute("SELECT ticket FROM inbox_reservations WHERE request_id='same'").fetchone()
        assert write_gateway_request(paths, same).exists()
        inbox_fairness._remove(paths, "same", stale)

    with pytest.raises(GatewayInboxRefused) as refused:
        write_gateway_request(paths, _payload("different", "owner"))
    assert refused.value.bound == "owner_count"


def test_cold_concurrent_reservation_waits_out_single_safe_sqlite_birth(tmp_path, monkeypatch, legacy_inbox_ledger):
    import os

    from agent_py_agent.agent.common import nofollow_fs
    from agent_py_agent.agent.gateway_parts import inbox_fairness, recovery_pending_index

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(2, 2, 0, 0))
    ensure_gateway_folders(paths)
    born, second_at_gate, let_publish = threading.Event(), threading.Event(), threading.Event()
    path = inbox_fairness._ledger(paths)
    original_publish = nofollow_fs.publish_exclusive
    original_gate = recovery_pending_index.private_projection_connection

    def hold_published_name(source, target, **options):
        original_publish(source, target, **options)
        if os.path.basename(target) == path.name:
            born.set()
            assert let_publish.wait(2)

    def observe_gate(target, **options):
        if target == path and born.is_set():
            second_at_gate.set()
        return original_gate(target, **options)

    monkeypatch.setattr(nofollow_fs, "publish_exclusive", hold_published_name)
    monkeypatch.setattr(recovery_pending_index, "private_projection_connection", observe_gate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(write_gateway_request, paths, _payload("first", "owner"))
        try:
            assert born.wait(2)
            assert path.lstat().st_nlink == 1
            second = pool.submit(write_gateway_request, paths, _payload("second", "owner"))
            assert second_at_gate.wait(2)
        finally:
            let_publish.set()
        assert first.result(4).exists() and second.result(4).exists()
    assert path.lstat().st_nlink == 1


def test_accepted_requeue_counts_as_stock_without_being_rejected(tmp_path):
    from agent_py_agent.agent.gateway_parts.inbox_fairness import track_gateway_inbox_requeue
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(1, 6, 0, 0))
    ensure_gateway_folders(paths)
    accepted = write_gateway_request(paths, _payload("fresh", "owner"))
    prior = _payload("previously-accepted", "owner")
    requeued = paths.inbox / "previously-accepted.json"
    write_json_file_atomic(requeued, prior)
    assert track_gateway_inbox_requeue(GatewayPaths(**vars(paths)), prior)
    assert track_gateway_inbox_requeue(paths, prior)
    with pytest.raises(GatewayInboxRefused) as congested:
        write_gateway_request(paths, _payload("should-wait", "owner"))
    assert congested.value.bound == "owner_count" and congested.value.occupied == 2
    for pending in (accepted, requeued):
        _move_kept(pending, paths.processing / pending.name)
        release_gateway_inbox(paths, pending.stem)
    assert kept_exists(write_gateway_request(paths, _payload("should-wait", "owner")))


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_requeue_retickets_and_reprices_existing_reservation(tmp_path, channel, legacy_inbox_ledger):
    from agent_py_agent.agent.gateway_parts import inbox_fairness
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
    from agent_py_agent.agent.gateway_parts.request_ready_index import move_pending_request

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(0, 0, 2048, 2048))
    ensure_gateway_folders(paths)
    payload = _payload("requeued", "local/main", "原" * 128)
    if channel == "feishu":
        payload.update(
            user_id="ou_inbox",
            conversation={"channel": "feishu", "channel_conversation_id": "oc_inbox"},
            **{REQUEST_OWNER_KEY: {"provider": "feishu", "owner_kind": "user", "owner_id": "ou_inbox"}},
        )
    pending = write_gateway_request(paths, payload)
    processing = paths.processing / pending.name
    other = write_gateway_request(paths, _payload("other-stock", "other"))
    other_size = other.stat().st_size
    owner = json.dumps(
        ("local", "main", "main") if channel == "local" else ("feishu", "user", "ou_inbox"),
        separators=(",", ":"),
    )
    ticket = _expire_inbox_ticket(paths, payload["id"])
    old_size = pending.stat().st_size
    for goal in ("增" * 1024, "减" * 64, "同" * 64):
        # 领取后原归还暂未成功，保留旧票据并从生产回队入口重发已更新的请求。
        pending.replace(processing)
        payload["goal"] = goal
        write_json_file_atomic(processing, payload)
        move_pending_request(processing, pending, payload, inbox_paths=paths)
        size = pending.stat().st_size
        with inbox_fairness._connect(paths) as conn:
            new_ticket, stored_size, stored_owner, source, probe_at = conn.execute(
                "SELECT ticket, size, owner, source, probe_at FROM inbox_reservations WHERE request_id=?",
                (payload["id"],),
            ).fetchone()
            assert (stored_size, stored_owner, source) == (size, owner, "request")
            assert new_ticket != ticket and probe_at > 0
            conn.execute("DELETE FROM inbox_reservations WHERE request_id=? AND ticket=?", (payload["id"], ticket))
            for scope, expected in ((owner, (1, size)), ("", (2, size + other_size))):
                assert conn.execute("SELECT units, bytes FROM inbox_usage WHERE scope=?", (scope,)).fetchone() == expected
        ticket = new_ticket
        if goal.startswith("增"):
            assert size > 2048 > old_size
            for candidate, bound, occupied in (
                ({**payload, "id": "same-owner", "goal": "new"}, "owner_bytes", size),
                (_payload("other-owner", "another"), "gateway_bytes", size + other_size),
            ):
                with pytest.raises(GatewayInboxRefused) as congested:
                    write_gateway_request(paths, candidate)
                assert (congested.value.bound, congested.value.occupied) == (bound, occupied)
        elif goal.startswith("减"):
            assert size < old_size
        else:
            assert size == old_size
        old_size = size

    pending.replace(processing)
    release_gateway_inbox(paths, payload["id"])
    with inbox_fairness._connect(paths) as conn:
        assert conn.execute("SELECT units, bytes FROM inbox_usage WHERE scope=''", ()).fetchone() == (1, other_size)
        assert conn.execute("SELECT 1 FROM inbox_usage WHERE scope=?", (owner,)).fetchone() is None


def test_cancelled_stable_id_can_reprepare_with_different_serialized_bytes(tmp_path, monkeypatch, legacy_inbox_ledger):
    from agent_py_agent.agent.gateway_parts import inbox_fairness

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(1, 1, 0, 0))
    ensure_gateway_folders(paths)

    def lock_busy(*args):
        raise BlockingIOError("synthetic resource busy during refund")

    with monkeypatch.context() as patch:
        patch.setattr(inbox_fairness, "_remove", lock_busy)
        with pytest.raises(RuntimeError, match="receipt not published"):
            with reserve_gateway_inbox(paths, _payload("stable", "owner", "old"), source="receipt"):
                raise RuntimeError("receipt not published")
    fresh = _payload("stable", "owner", "new payload with a different size")
    with reserve_gateway_inbox(paths, fresh, source="receipt"):
        scope = paths.root / "input_receipts" / "stable.json"
        put_kept(scope, b"present")
    with inbox_fairness._connect(paths) as conn:
        state = conn.execute("SELECT units, bytes FROM inbox_usage WHERE scope=''").fetchone()
    assert state == (1, inbox_fairness._request_bytes(fresh))
    with pytest.raises(GatewayInboxRefused):
        write_gateway_request(paths, _payload("another", "owner"))


def test_precommit_refund_still_runs_after_the_outer_http_budget_expires(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts import io

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(1, 1, 0, 0))
    ensure_gateway_folders(paths)
    with monkeypatch.context() as patch:
        with pytest.raises(RuntimeError, match="deadline during first write"):
            with reserve_gateway_inbox(paths, _payload("expired", "owner"), source="request"):
                patch.setattr(io, "_armed_request_deadline", lambda: SimpleNamespace(deadline=0.0))
                raise RuntimeError("deadline during first write")
    assert kept_exists(write_gateway_request(paths, _payload("replacement", "owner")))


def test_postclaim_return_still_runs_after_the_outer_http_budget_expires(tmp_path):
    from agent_py_agent.agent.gateway_parts.io import gateway_request_deadline_scope

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(1, 1, 0, 0))
    ensure_gateway_folders(paths)
    accepted = write_gateway_request(paths, _payload("claimed", "owner"))
    _move_kept(accepted, paths.processing / accepted.name)

    with gateway_request_deadline_scope(0, http=True):
        release_gateway_inbox(paths, accepted.stem)

    assert kept_exists(write_gateway_request(paths, _payload("replacement", "owner")))


def test_postclaim_return_commits_when_ledger_budget_expires_during_delete(tmp_path, monkeypatch, legacy_inbox_ledger):
    from types import SimpleNamespace

    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.gateway_parts import inbox_fairness
    from agent_py_agent.agent.io import sqlite_pool

    configured_wait = 0.5
    policy = GatewayInboxPolicy.from_config(SimpleNamespace(
        gateway_inbox_owner_pending_limit=1,
        gateway_inbox_global_pending_limit=1,
        gateway_inbox_ledger_return_wait_seconds=configured_wait,
    ))
    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=policy)
    ensure_gateway_folders(paths)
    accepted = write_gateway_request(paths, _payload("claimed", "owner"))
    accepted.replace(paths.processing / accepted.name)

    now = 100.0
    open_sqlite = sqlite_pool.open_budgeted_sqlite
    connection_timeouts = []

    def observe_sql(statement):
        nonlocal now
        if statement.startswith("DELETE FROM inbox_reservations"):
            now += 1.0

    def observe_open(*args, **kwargs):
        connection_timeouts.append(kwargs["timeout"])
        conn = open_sqlite(*args, **kwargs)
        conn.set_trace_callback(observe_sql)
        return conn

    with monkeypatch.context() as patch:
        clock = SimpleNamespace(monotonic=lambda: now)
        patch.setattr(inbox_fairness, "time", clock)
        patch.setattr(json_io, "time", clock)
        patch.setattr(sqlite_pool, "open_budgeted_sqlite", observe_open)
        release_gateway_inbox(paths, accepted.stem)

    assert connection_timeouts == [configured_wait]
    assert now > 100.0 + configured_wait
    assert write_gateway_request(paths, _payload("replacement", "owner")).exists()


@pytest.fixture
def configured_ledger(tmp_path, monkeypatch, legacy_inbox_ledger):
    from agent_py_agent.agent.gateway_parts import inbox_fairness
    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.agent.settings.config import load_config

    configuration = tmp_path / "agent.yaml"
    configuration.write_text(
        "gateway_inbox_owner_pending_limit: 1\n"
        "gateway_inbox_global_pending_limit: 1\n"
        "gateway_inbox_ledger_return_wait_seconds: 0.5\n",
        encoding="utf-8",
    )
    policy = GatewayInboxPolicy.from_config(load_config(configuration))
    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=policy)
    ensure_gateway_folders(paths)
    open_sqlite = sqlite_pool.open_budgeted_sqlite
    timeouts = []

    def observe_open(path, *args, **kwargs):
        if path == inbox_fairness._ledger(paths):
            timeouts.append(kwargs["timeout"])
        return open_sqlite(path, *args, **kwargs)

    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", observe_open)
    return paths, timeouts


@pytest.mark.parametrize("settlement", ["active", "hot", "cold"])
def test_input_receipt_returns_stock_with_the_loaded_budget(configured_ledger, settlement):
    from dataclasses import replace
    from time import time

    from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
        write_consumed_gateway_input_locked,
    )

    paths, timeouts = configured_ledger
    payload = dict(_payload("input", "owner"), kind="ask", metadata={"client_input_digest": "input-digest"})
    receipt_path = delivery.gateway_input_receipt_path(paths, payload["id"])
    with delivery.gateway_input_transition(paths, payload["id"]):
        receipt, created = delivery.load_or_prepare_gateway_input_locked(
            paths, request_id=payload["id"], client_input_digest=delivery._prepared_request_digest(payload),
            client_message_id=payload["id"], guidance_dedupe_key=payload["id"], prepared_request=payload,
        )
        assert created and receipt.state == "pending"
        timeouts.clear()
        if settlement == "active":
            updated = delivery.bind_gateway_input_active_locked(
                paths, receipt, target_turn_id="active-turn", guidance_dedupe_key=payload["id"],
            )
        else:
            updated = replace(receipt, state="consumed", updated_at=time())
            if settlement == "cold":
                assert write_consumed_gateway_input_locked(paths, updated, period="day", max_bytes=1024 * 1024)
                assert not kept_exists(receipt_path)
            else:
                delivery._commit_consumed_input_locked(paths, updated)
                assert kept_exists(receipt_path)

    assert timeouts == pytest.approx([0.5], abs=0.05)
    assert delivery.read_gateway_input_receipt(paths, payload["id"]) == updated
    assert write_gateway_request(paths, _payload("replacement", "owner")).exists()


@pytest.mark.parametrize("routing", ["configured", "coalesced", "unconfigured", "other_root"])
def test_requeue_accounting_respects_the_canonical_ledger_budget(configured_ledger, routing):
    from contextlib import nullcontext

    from agent_py_agent.agent.gateway_parts.request_ready_index import (
        coalesce_ready_notifications,
        move_pending_request,
    )
    from agent_py_agent.agent.settings.defaults import (
        DEFAULT_GATEWAY_INBOX_LEDGER_RETURN_WAIT_SECONDS,
    )

    paths, timeouts = configured_ledger
    payload = _payload("requeued", "owner")
    pending = write_gateway_request(paths, payload)
    processing = paths.processing / pending.name
    pending.replace(processing)
    release_gateway_inbox(paths, pending.stem)
    timeouts.clear()
    supplied_paths = paths
    if routing == "unconfigured":
        supplied_paths = None
    elif routing == "other_root":
        supplied_paths = gateway_paths_from_root(paths.root.with_name("other"), inbox_policy=paths.inbox_policy)
    coalesced = routing == "coalesced"
    scope = coalesce_ready_notifications(paths.inbox) if coalesced else nullcontext()
    with scope:
        move_pending_request(processing, pending, payload, coalesce=coalesced, inbox_paths=supplied_paths)

    expected_timeout = 0.5 if routing in {"configured", "coalesced"} else DEFAULT_GATEWAY_INBOX_LEDGER_RETURN_WAIT_SECONDS
    assert timeouts == pytest.approx([expected_timeout], abs=0.05)
    assert pending.exists() and not processing.exists()
    with pytest.raises(GatewayInboxRefused) as congested:
        write_gateway_request(paths, _payload("new", "owner"))
    assert congested.value.occupied == 1


def _expire_inbox_ticket(paths, request_id):
    from agent_py_agent.agent.gateway_parts import inbox_fairness

    with inbox_fairness._connect(paths) as conn:
        conn.execute("UPDATE inbox_reservations SET probe_at=0 WHERE request_id=?", (request_id,))
        row = conn.execute("SELECT ticket FROM inbox_reservations WHERE request_id=?", (request_id,)).fetchone()
    return row[0]


@pytest.mark.parametrize("settlement", ["bound-active", "hot", "cold"])
def test_expired_feishu_binding_refunds_bound_or_consumed_input(configured_ledger, monkeypatch, settlement):
    from dataclasses import replace

    from agent_py_agent.agent.gateway_parts import inbox_fairness
    from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
    from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
        write_consumed_gateway_input_locked,
    )

    paths, _ = configured_ledger
    request_id = "feishu-input"
    owner = {"provider": "feishu", "owner_kind": "user", "owner_id": "ou_inbox"}
    payload = dict(
        _payload(request_id, owner["owner_id"]),
        kind="ask",
        conversation={"channel": "feishu", "channel_conversation_id": "oc_inbox"},
        metadata={"client_input_digest": "feishu-digest", "channel": "feishu", REQUEST_OWNER_KEY: owner},
        **{REQUEST_OWNER_KEY: owner},
    )

    def lock_busy(*args):
        raise BlockingIOError("ledger write busy during consumed receipt refund")

    with delivery.gateway_input_transition(paths, request_id):
        receipt, created = delivery.load_or_prepare_gateway_input_locked(
            paths, request_id=request_id, client_input_digest=delivery._prepared_request_digest(payload),
            client_message_id="feishu-message", guidance_dedupe_key="feishu-guidance", prepared_request=payload,
        )
        assert created
        with monkeypatch.context() as patch:
            patch.setattr(inbox_fairness, "_remove", lock_busy)
            bound = delivery.bind_gateway_input_active_locked(
                paths, receipt, target_turn_id="active-turn", guidance_dedupe_key="feishu-guidance",
            )
            assert bound.state == "active_pending" and bound.target_turn_id == "active-turn"
            consumed = replace(bound, state="consumed", updated_at=1)
            if settlement == "cold":
                assert write_consumed_gateway_input_locked(paths, consumed, period="day", max_bytes=1024 * 1024)
            elif settlement == "hot":
                delivery._commit_consumed_input_locked(paths, consumed)
    assert kept_exists(delivery.gateway_input_receipt_path(paths, request_id)) == (settlement != "cold")
    _expire_inbox_ticket(paths, request_id)
    replacement = {**payload, "id": "replacement"}
    assert write_gateway_request(paths, replacement).exists()


@pytest.mark.parametrize("requeue_race", [False, True], ids=["refund", "same-id-requeue"])
def test_expired_tui_stock_requires_sealed_terminal_and_current_ticket(configured_ledger, monkeypatch, requeue_race):
    from agent_py_agent.agent.gateway_parts import inbox_fairness, owner_retention, recovery
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

    paths, _ = configured_ledger
    request_id = "tui-ask"
    payload = dict(_payload(request_id, "local/main"), kind="ask", prompt="ordinary TUI turn")
    pending = write_gateway_request(paths, payload)
    processing = paths.processing / pending.name
    pending.replace(processing)
    response = {"id": request_id, "ok": True, "status": "done", "ended_at": 1, "response": "已完成"}
    canonical = recovery._terminal_gateway_request_payload(
        request_id, dict(payload, execution_attempt_id="attempt-a", lease_epoch=1), response,
    )
    for folder, body in ((paths.terminal, canonical), (paths.done, canonical), (paths.responses, response)):
        write_json_file_atomic(folder / pending.name, body)
    processing.unlink()
    recovery.mark_gateway_terminal_projection_complete(paths, request_id, response)
    resume_after = ""
    for _ in range(5):
        result = owner_retention.seal_gateway_receipts_slice(paths, before=100, max_ms=1000, resume_after=resume_after)
        assert not result["errors"], result
        if result["sealed_requests"]:
            break
        resume_after = result["resume_after"]
    assert result["sealed_requests"] == 1 and not (paths.terminal / pending.name).exists()
    old_ticket = _expire_inbox_ticket(paths, request_id)

    if requeue_race:
        baseline_connect = inbox_fairness._connect
        calls = 0

        def requeue_before_cas(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                write_json_file_atomic(pending, payload)
                assert inbox_fairness.track_gateway_inbox_requeue(paths, payload)
            return baseline_connect(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(inbox_fairness, "_connect", requeue_before_cas)
            with pytest.raises(GatewayInboxRefused) as blocked:
                write_gateway_request(paths, _payload("replacement", "local/main"))
        assert blocked.value.error_code == "GATEWAY_INBOX_SATURATED"
        assert pending.exists() and _expire_inbox_ticket(paths, request_id) != old_ticket
    else:
        assert write_gateway_request(paths, _payload("replacement", "local/main")).exists()


def test_expired_inbox_page_preserves_early_proofs_when_a_later_read_exhausts_budget(tmp_path, monkeypatch, legacy_inbox_ledger):
    import time
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts import inbox_fairness

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(3, 3, 0, 0))
    ensure_gateway_folders(paths)
    requests = ("early", "slow", "later")
    for request_id in requests:
        accepted = write_gateway_request(paths, _payload(request_id, "local/main"))
        accepted.replace(paths.processing / accepted.name)
    with inbox_fairness._connect(paths) as conn:
        conn.executemany("UPDATE inbox_reservations SET probe_at=? WHERE request_id=?", enumerate(requests))

    now = time.monotonic()
    wall = time.time()
    real_probe = inbox_fairness._reservation_left_inbox
    visited = []

    def probe(*args):
        nonlocal now
        request_id = args[1]
        visited.append(request_id)
        result = real_probe(*args)
        if request_id == "slow":
            assert result
            now = args[-1] + 1
        return result

    monkeypatch.setattr(inbox_fairness, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: wall))
    monkeypatch.setattr(inbox_fairness, "_reservation_left_inbox", probe)

    assert inbox_fairness._reap(paths)
    assert visited == ["early", "slow"]
    with inbox_fairness._connect(paths) as conn:
        assert conn.execute(
            "SELECT request_id, probe_at FROM inbox_reservations ORDER BY probe_at",
        ).fetchall() == [("later", 2), ("slow", wall + inbox_fairness._RECOVERY_RECHECK_DELAY)]

    assert inbox_fairness._reap(paths)
    assert visited == ["early", "slow", "later"]
    with inbox_fairness._connect(paths) as conn:
        assert conn.execute("SELECT request_id FROM inbox_reservations").fetchall() == [("slow",)]
