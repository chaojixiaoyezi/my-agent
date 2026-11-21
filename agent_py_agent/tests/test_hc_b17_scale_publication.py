from __future__ import annotations

import hashlib
import os
import sys
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent import owner_object_store as snapshots
from agent_py_agent.agent.scale_delivery_outbox import ScaleReplyOutbox, reply_key


def test_restore_keeps_previous_generation_after_partial_staging(tmp_path, monkeypatch):
    if sys.platform not in {"darwin", "linux"}:
        pytest.skip("宿主缺目录换代原语")
    from agent_py_agent.tests.test_owner_object_store import _Objects, _store

    client = _Objects()
    store = _store(client)
    owner = tmp_path / "owner"
    owner.mkdir()
    (owner / "old").write_bytes(b"original")
    content = b"next generation"
    digest = hashlib.sha256(content).hexdigest()
    client.values["owners", "current"] = content
    rows = [snapshots.OwnerFile(name, "current", digest, len(content), 0o600)
            for name in ("first", "nested/second")]
    monkeypatch.setattr(store, "_read_manifest", lambda *_: rows)
    original_publish = snapshots.SnapshotParent.publish

    def fault(parent, name, source, row):
        assert sorted(p.name for p in owner.iterdir()) == ["old"]
        if name == "second":
            raise OSError("injected staging failure")
        return original_publish(parent, name, source, row)

    monkeypatch.setattr(snapshots.SnapshotParent, "publish", fault)
    with pytest.raises(OSError, match="injected staging failure"):
        store.restore("tenant", "user", "u", owner)
    assert (owner / "old").read_bytes() == b"original"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["owner"]
    monkeypatch.setattr(snapshots.SnapshotParent, "publish", original_publish)
    assert store.restore("tenant", "user", "u", owner) == 2
    assert (owner / "first").read_bytes() == (owner / "nested/second").read_bytes() == content
    assert not (owner / "old").exists()


def test_retired_snapshot_cleanup_resumes_with_per_tick_budget(tmp_path):
    if sys.platform not in {"darwin", "linux"}:
        pytest.skip("宿主缺目录换代原语")
    from agent_py_agent.tests.test_owner_object_store import _Objects, _store

    owner = tmp_path / "owner"
    owner.mkdir()
    for index in range(6):
        (owner / str(index)).write_bytes(b"previous")
    retirement = tmp_path / "retired"
    store = _store(_Objects())
    store._read_manifest = lambda *_: []
    store.restore("tenant", "user", "u", owner, _retirement_root=retirement)
    [retired] = retirement.iterdir()
    assert not list(owner.iterdir())
    assert len(list(retired.iterdir())) == 6
    snapshots._sweep_retired_generations(retirement, max_entries=2, max_seconds=2)
    assert len(list(retired.iterdir())) == 4
    for _ in range(3):
        snapshots._sweep_retired_generations(retirement, max_entries=2, max_seconds=2)
    assert not list(retirement.iterdir())


def test_retirement_makes_progress_after_deadline_inside_subtree(tmp_path, monkeypatch):
    root = tmp_path / "retired"
    leaf = root / ".snapshot-old" / "domain" / "nested" / "file"
    leaf.parent.mkdir(parents=True)
    leaf.write_text("retired")
    from itertools import count

    ticks = count()
    monkeypatch.setattr(snapshots, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    for remaining in (3, 2, 1, 0):
        snapshots._sweep_retired_generations(root)
        assert len(list(root.rglob("*"))) == remaining


@pytest.fixture
def pg_backend():
    url = os.environ.get("ASTRA_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("需要显式私有 PostgreSQL 测试地址")
    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    from agent_py_agent.agent.storage_backend import StorageBackend

    database = f"b17_{uuid4().hex}"
    admin = StorageBackend(url)
    try:
        with admin.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f"CREATE DATABASE {database}"))
        scoped = make_url(url).set(database=database)
        backend = StorageBackend(scoped.render_as_string(hide_password=False), pool_size=1, max_overflow=0)
        backend.engine.pool._timeout = 1
        try:
            yield backend
        finally:
            backend.dispose()
            with admin.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.execute(text(f"DROP DATABASE {database}"))
    finally:
        admin.dispose()


def test_small_pg_pool_serves_another_owner_while_first_still_executes(pg_backend, tmp_path):
    from agent_py_agent.agent import runtime_schema
    from agent_py_agent.tests.test_owner_object_store import _Objects

    with pg_backend.begin() as conn:
        runtime_schema._create_owner_file_manifest(conn)
        runtime_schema._create_owner_snapshot_head(conn)
    store = snapshots.OwnerSnapshotStore(pg_backend, _Objects(), snapshots.OwnerObjectConfig("owners"))
    execution_entered, release = Event(), Event()
    tenant = f"b17-{uuid4().hex}"

    def run(owner, pause=False):
        warm = tmp_path / owner
        with store.checkout_delta(tenant, "user", owner, warm / "home" / "owner",
                                  warm_dir=warm, lease_ttl_seconds=3, hold_advisory_lock=True):
            if pause:
                execution_entered.set()
                assert release.wait(8)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(run, "one", True)
        try:
            assert execution_entered.wait(6)
            assert executor.submit(run, "two").result(timeout=5) is None
        finally:
            release.set()
        assert first.result(timeout=6) is None


@pytest.mark.parametrize("conflict", [False, True])
def test_same_owner_conversation_delta_merge_and_shared_conflict(pg_backend, tmp_path, conflict):
    from sqlalchemy import text

    from agent_py_agent.agent import runtime_schema
    from agent_py_agent.agent.scale_downstream import ScaleAgentPool, ScaleMessage
    from agent_py_agent.tests.test_owner_object_store import _Objects

    with pg_backend.begin() as conn:
        role = conn.execute(text("SELECT current_user")).scalar_one()
        runtime_schema._create_owner_file_manifest(conn)
        runtime_schema._create_owner_snapshot_head(conn)
        runtime_schema._create_owner_manifest_generation(conn, role)
    store = snapshots.OwnerSnapshotStore(pg_backend, _Objects(), snapshots.OwnerObjectConfig("owners"))
    pool = object.__new__(ScaleAgentPool)
    pool._workspaces = tmp_path
    entered, release = Event(), Event()
    tenant = f"b17-{uuid4().hex}"
    message_a = ScaleMessage(tenant, "user", "same-owner", "hello", "m-a", "conversation-a")
    message_b = ScaleMessage(tenant, "user", "same-owner", "hello", "m-b", "conversation-b")
    published = []

    def turn(message, key, pause):
        warm = pool._warm_dir(pool._warm_key(message, isolated=True))
        home = warm / "home" / "owner"
        with store.checkout_delta(
            message.tenant, message.owner_kind, message.owner_id, home, warm_dir=warm,
            lease_ttl_seconds=3, hold_advisory_lock=True, isolated_execution=True,
            publish=lambda conn: published.append(message.message_id),
        ):
            (home / key).write_text(message.message_id)
            if pause:
                entered.set()
                assert release.wait(10)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(turn, message_a, "shared" if conflict else "first", True)
        try:
            assert entered.wait(8)
            assert executor.submit(turn, message_b, "shared", False).result(timeout=8) is None
        finally:
            release.set()
        if conflict:
            with pytest.raises(snapshots.OwnerSnapshotConflict, match="OWNER_DELTA_PATH_CONFLICT"):
                first.result(timeout=8)
        else:
            assert first.result(timeout=8) is None

    rows = store._read_manifest(tenant, "user", "same-owner")
    actual = {row.relative_path: row.content_sha256 for row in rows}
    expected = {"shared": hashlib.sha256(b"m-b").hexdigest()}
    if not conflict:
        expected["first"] = hashlib.sha256(b"m-a").hexdigest()
    assert actual == expected
    assert published == (["m-b"] if conflict else ["m-b", "m-a"])


@pytest.mark.parametrize("case", ["replay", "expired", "lease_lost"])
def test_pg_reply_ack_loss_replays_only_unconfirmed_fragment(pg_backend, monkeypatch, case):
    from sqlalchemy import text

    from agent_py_agent.agent import runtime_schema
    from agent_py_agent.agent.adapter import feishu
    from agent_py_agent.agent.adapter.feishu_render import MAX_MESSAGE_CHARS
    if not hasattr(feishu, "feishu_reply_fragment_uuid") or not hasattr(runtime_schema, "_expand_queue_fences"):
        pytest.skip("集成分支提供 B09 与 B14 合同")
    from agent_py_agent.agent.queue_worker import DeliveryAck, LostDeliveryLease

    queue = _migrated_queue(pg_backend)
    outbox = ScaleReplyOutbox(pg_backend)
    nonce = uuid4().hex
    assert queue.enqueue(nonce, nonce, {"case": nonce})
    item = queue.claim(lease_seconds=60)
    assert item is not None and item.payload["case"] == nonce
    old = SimpleNamespace(message_id=item.id, claim_epoch=item.claim_token)
    message = SimpleNamespace(tenant="t", conversation_id="c", message_id=nonce)
    key = reply_key(message, outbox.event_key(old))
    response = "A" * MAX_MESSAGE_CHARS + "\nlast"

    def publish(conn):
        outbox.assert_claim(conn, old)
        outbox.stage(conn, old, key, response, 9)

    with pg_backend.begin() as conn:
        runtime_schema._create_owner_file_manifest(conn)
        runtime_schema._create_owner_snapshot_head(conn)
    head = snapshots._OwnerSnapshotHead(pg_backend)
    tenant = f"b17-{nonce}"
    version = head.acquire(tenant, "user", nonce, holder="test", incarnation="live", ttl_seconds=30)
    with pytest.raises(snapshots.OwnerSnapshotLeaseLost):
        head.commit(tenant, "user", nonce, incarnation="stale", changed=[], removed=[],
                    expected_version=version, publish=publish)
    assert outbox.load(old) == []

    def interrupted(conn):
        publish(conn)
        raise RuntimeError("injected publication failure")

    with pytest.raises(RuntimeError, match="injected publication failure"):
        head.commit(tenant, "user", nonce, incarnation="live", changed=[], removed=[],
                    expected_version=version, publish=interrupted)
    assert outbox.load(old) == []
    head.commit(tenant, "user", nonce, incarnation="live", changed=[], removed=[],
                expected_version=version, publish=publish)
    rows = outbox.load(old)
    assert len(rows) == 2
    adapter = feishu.FeishuAdapter({})
    monkeypatch.setattr(adapter, "_get_tenant_access_token", lambda: "controlled")
    attempts, effects = [], {}
    active = True

    def require_active():
        if not active:
            raise LostDeliveryLease("injected loss after provider acceptance")

    def send(method, path, body, token, **kwargs):
        nonlocal active
        identity = body["uuid"]
        attempts.append(identity)
        is_new = identity not in effects
        result = effects.setdefault(identity, f"remote-{len(effects)}")
        if case == "lease_lost":
            if len(attempts) == 1:
                active = False
        elif identity == rows[1]["idempotency_key"] and is_new:
            return {}
        return {"code": 0, "data": {"message_id": result}}

    monkeypatch.setattr(feishu, "_feishu_msg_api", send)
    monkeypatch.setattr(feishu, "_feishu_msg_api_with_retry", send)
    if case == "lease_lost":
        with pytest.raises(LostDeliveryLease, match="injected loss"):
            outbox.send(old, adapter, message, key, rows, require_active)
        assert [r["status"] for r in outbox.load(old)] == ["unknown", "pending"]
    else:
        assert outbox.send(old, adapter, message, key, rows, require_active) is DeliveryAck.UNKNOWN
        assert [r["status"] for r in outbox.load(old)] == ["confirmed", "unknown"]
    new = SimpleNamespace(message_id=item.id, claim_epoch="next-claim")
    with pg_backend.begin() as conn:
        conn.execute(text("UPDATE ingress_messages SET claim_token=:token WHERE id=:id"),
                     {"token": new.claim_epoch, "id": item.id})
    with pytest.raises(LostDeliveryLease):
        outbox.send(old, adapter, message, key, outbox.load(old), lambda: None)
    expected_attempts = [rows[0]["idempotency_key"]]
    if case != "lease_lost":
        expected_attempts.append(rows[1]["idempotency_key"])
    assert attempts == expected_attempts
    if case == "expired":
        with pg_backend.begin() as conn:
            conn.execute(text("UPDATE ingress_reply_outbox SET first_attempt_at=1, reconcile_until=1 "
                              "WHERE message_id=:id AND fragment_index=1"), {"id": item.id})
        assert outbox.send(new, adapter, message, key, outbox.load(new), lambda: None) is DeliveryAck.RECONCILE
        assert [row["status"] for row in outbox.load(new)] == ["confirmed", "reconcile"]
        assert attempts == expected_attempts
        with pg_backend.connect() as conn:
            diagnostic = conn.execute(text("SELECT last_error FROM ingress_reply_outbox "
                                           "WHERE message_id=:id AND fragment_index=1"),
                                      {"id": item.id}).scalar_one()
        assert diagnostic == "REPLY_PROVIDER_WINDOW_EXPIRED"
        return
    from agent_py_agent.agent import scale_downstream

    pool = object.__new__(scale_downstream.ScaleAgentPool)
    pool._outbox = outbox
    monkeypatch.setattr(scale_downstream, "_adapter", lambda: adapter)

    def unexpected_reexecution():
        pytest.fail("已持久化回复的重领不应重新运行模型")

    assert pool.run_fenced(message, None, new, require_active=lambda: None,
                           start_provider=unexpected_reexecution) == (DeliveryAck.CONFIRMED, None)
    retried = 0 if case == "lease_lost" else 1
    expected_attempts.append(rows[retried]["idempotency_key"])
    if case == "lease_lost":
        expected_attempts.append(rows[1]["idempotency_key"])
    assert attempts == expected_attempts
    assert len(effects) == 2


def _migrated_queue(pg_backend):
    from agent_py_agent.agent.ingress_queue import IngressQueue
    from agent_py_agent.agent.storage_backend import StorageBackend

    # 生产 migration 是独立先行角色，运行池只有一条连接也必须能投递。
    migrator = StorageBackend(pg_backend.url, pool_size=2, max_overflow=0)
    try:
        IngressQueue(migrator).ensure_schema()
    finally:
        migrator.dispose()
    return IngressQueue(pg_backend)


def test_same_owner_conflict_persists_reconcile_and_never_reexecutes(pg_backend, tmp_path, monkeypatch):
    from sqlalchemy import text

    from agent_py_agent.agent import runtime_schema, scale_downstream
    from agent_py_agent.agent.adapter import feishu
    from agent_py_agent.tests.test_owner_object_store import _Objects

    if not hasattr(feishu, "feishu_reply_fragment_uuid") or not hasattr(runtime_schema, "_expand_queue_fences"):
        pytest.skip("集成分支提供 B09 与 B14 合同")
    from agent_py_agent.agent.queue_worker import DeliveryAck

    queue = _migrated_queue(pg_backend)
    with pg_backend.begin() as conn:
        role = conn.execute(text("SELECT current_user")).scalar_one()
        runtime_schema._create_owner_file_manifest(conn)
        runtime_schema._create_owner_snapshot_head(conn)
        runtime_schema._create_owner_manifest_generation(conn, role)

    pool = object.__new__(scale_downstream.ScaleAgentPool)
    pool._workspaces = tmp_path
    pool._lock, pool._slots, pool._limit = Lock(), OrderedDict(), 2
    pool._store = snapshots.OwnerSnapshotStore(pg_backend, _Objects(), snapshots.OwnerObjectConfig("owners"))
    pool._outbox = ScaleReplyOutbox(pg_backend)
    pool._lease_ttl_seconds = 3
    entered, release = Event(), Event()
    effects, replies, reconciled = [], [], []
    messages = {}
    deliveries = {}
    for key in ("a", "b"):
        messages[key] = scale_downstream.ScaleMessage(
            "tenant", "user", "same-owner", "prompt", key, f"conversation-{key}",
        )
        assert queue.enqueue(key, key, {"key": key})
        row = queue.claim(lease_seconds=60)
        assert row.payload["key"] == key
        deliveries[key] = SimpleNamespace(message_id=row.id, claim_epoch=row.claim_token, attempt=row.attempts)

    def execute(message, trace, paths, **kwargs):
        key = message.message_id
        effects.append(key)
        (paths.owner_home / "shared").write_text(key)
        if key == "a":
            entered.set()
            assert release.wait(10)
        return f"result-{key}", 9

    pool._execute = execute
    adapter = feishu.FeishuAdapter({})
    monkeypatch.setattr(adapter, "_get_tenant_access_token", lambda: "controlled")

    def send(method, path, body, token, **kwargs):
        replies.append(path)
        return {"code": 0, "data": {"message_id": "known-remote"}}

    monkeypatch.setattr(feishu, "_feishu_msg_api", send)
    monkeypatch.setattr(feishu, "_feishu_msg_api_with_retry", send)
    monkeypatch.setattr(scale_downstream, "_adapter", lambda: adapter)

    def run(key):
        delivery = deliveries[key]

        def prepare(usage):
            return {
                "schema": "scale_provider_usage.v1", "claim_epoch": delivery.claim_epoch,
                "attempt": delivery.attempt, "actual_tokens": usage, "actual_usd": 0.003,
                "models": ["controlled"], "provider_usage": None,
            }

        return pool.run_fenced(
            messages[key], SimpleNamespace(trace_id=key), delivery,
            require_active=lambda: None, start_provider=lambda **kwargs: None,
            prepare_provider_receipt=prepare, reconcile_provider=reconciled.append,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(run, "a")
        try:
            assert entered.wait(8)
            assert executor.submit(run, "b").result(timeout=8) == (DeliveryAck.CONFIRMED, 9)
        finally:
            release.set()
        assert first.result(timeout=8) == (DeliveryAck.RECONCILE, 9)
    row_a = deliveries["a"]
    original_epoch = row_a.claim_epoch
    with pg_backend.begin() as conn:
        diagnosis = conn.execute(text(
            "SELECT status,last_error,first_attempt_at FROM ingress_reply_outbox WHERE message_id=:id"
        ), {"id": row_a.message_id}).one()
        assert tuple(diagnosis) == ("reconcile", "OWNER_DELTA_PATH_CONFLICT", None)
        conn.execute(text("UPDATE ingress_messages SET claim_token=:token WHERE id=:id"),
                     {"token": "other-claim", "id": row_a.message_id})
    row_a.claim_epoch = "other-claim"
    assert run("a") == (DeliveryAck.RECONCILE, None)
    assert effects == ["a", "b"]
    assert len(replies) == 1 and replies[0].endswith("/b/reply")
    assert [item["claim_epoch"] for item in reconciled] == [
        deliveries["b"].claim_epoch, original_epoch, original_epoch,
    ]
    assert reconciled[1] == reconciled[2] == {
        "schema": "scale_provider_usage.v1", "claim_epoch": original_epoch,
        "attempt": row_a.attempt, "actual_tokens": 9, "actual_usd": 0.003,
        "models": ["controlled"], "provider_usage": None,
    }


@pytest.mark.parametrize("native_symbol", [False, True])
def test_portable_checkout_publication_recovery_and_reader_pin(pg_backend, tmp_path, monkeypatch, native_symbol):
    import json
    from contextlib import contextmanager

    from sqlalchemy import text

    from agent_py_agent.agent import runtime_schema
    from agent_py_agent.agent.scale_downstream import ScaleAgentPool, _ExecutionPaths
    from agent_py_agent.tests.test_owner_object_store import _Objects

    monkeypatch.setattr(snapshots, "_native_exchange_supported", lambda: native_symbol)

    def unsupported(*_):
        raise snapshots._AtomicExchangeUnavailable("filesystem refused native exchange")

    monkeypatch.setattr(snapshots, "_exchange_snapshot_dirs", unsupported)
    with pg_backend.begin() as conn:
        role = conn.execute(text("SELECT current_user")).scalar_one()
        runtime_schema._create_owner_file_manifest(conn)
        runtime_schema._create_owner_snapshot_head(conn)
        runtime_schema._create_owner_manifest_generation(conn, role)
    store = snapshots.OwnerSnapshotStore(pg_backend, _Objects(), snapshots.OwnerObjectConfig("owners"))
    warm = tmp_path / "warm"
    canonical = warm / "home" / "owner"
    state_path = warm / "state.json"

    def checkout():
        return store.checkout_delta("tenant", "user", "u", canonical, warm_dir=warm,
                                    lease_ttl_seconds=3, hold_advisory_lock=True,
                                    isolated_execution=True)

    def current():
        return json.loads(state_path.read_text())

    with checkout() as first:
        assert first != canonical
        assert ScaleAgentPool._selected_execution_paths(
            _ExecutionPaths(warm / "home", tmp_path / "workspace", canonical), first,
        ).home_root == first.parent
        (first / "proof").write_text("complete")
    assert current()["generation"] == first.parent.name
    assert (first / "proof").read_text() == "complete"

    snapshots.write_private_json_file_atomic_unlocked(
        state_path, {"state": "DIRTY", "generation": first.parent.name},
    )
    materialize = store._materialize_rows

    def interrupted(rows, target, **kwargs):
        target.mkdir(parents=True)
        (target / "partial").write_text("unpublished")
        raise OSError("interrupted generation")

    monkeypatch.setattr(store, "_materialize_rows", interrupted)
    with pytest.raises(OSError, match="interrupted generation"), checkout():
        pytest.fail("partial generation was selected")
    interrupted_root = warm / current()["building"]
    assert current()["generation"] == first.parent.name
    assert (first / "proof").read_text() == "complete"
    assert interrupted_root.is_dir()

    monkeypatch.setattr(store, "_materialize_rows", materialize)
    with checkout() as second:
        assert second != first
        assert (second / "proof").read_text() == "complete"
        assert not (second / "partial").exists()
    assert not interrupted_root.exists()

    entered, release, attempting, selected = Event(), Event(), Event(), Event()

    def reader():
        with checkout() as pinned:
            assert pinned == second
            entered.set()
            assert release.wait(5)
            assert (pinned / "proof").read_text() == "complete"
            raise RuntimeError("reader aborted")

    def replace_after_reader():
        with checkout() as following:
            selected.set()
            assert following != second
            assert (following / "proof").read_text() == "complete"
            return following

    with ThreadPoolExecutor(max_workers=2) as executor:
        before = executor.submit(reader)
        try:
            assert entered.wait(5)
            acquire = snapshots.locked_private_directory

            @contextmanager
            def observe_acquire(*args, **kwargs):
                attempting.set()
                with acquire(*args, **kwargs):
                    yield

            monkeypatch.setattr(snapshots, "locked_private_directory", observe_acquire)
            after = executor.submit(replace_after_reader)
            assert attempting.wait(5)
            assert not selected.wait(0.1)
            assert current()["generation"] == second.parent.name
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="reader aborted"):
            before.result(timeout=6)
        third = after.result(timeout=6)
    assert current()["generation"] == third.parent.name
    with checkout() as reused:
        assert reused == third
    assert not second.parent.exists()
    retirement = warm / "retired-generations"
    remaining = len(list(retirement.rglob("*")))
    for expected in range(remaining - 1, -1, -1):
        snapshots._sweep_retired_generations(retirement, max_entries=1)
        assert len(list(retirement.rglob("*"))) == expected
    assert current()["generation"] == third.parent.name

    missing = tmp_path / "direct-missing"
    assert store.restore("tenant", "user", "u", missing) == 1
    assert (missing / "proof").read_text() == "complete"
    with pytest.raises(snapshots._AtomicExchangeUnavailable):
        store.restore("tenant", "user", "u", missing)
    assert (missing / "proof").read_text() == "complete"
    if os.name == "posix":
        empty = tmp_path / "direct-empty"
        empty.mkdir()
        assert store.restore("tenant", "user", "u", empty) == 1
        assert (empty / "proof").read_text() == "complete"
