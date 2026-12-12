"""真双连接核对队列代次、配额、毒丸、时钟和清理。"""
from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

pytest.importorskip("sqlalchemy")
from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from agent_py_agent.agent.ingress_queue import (  # noqa: E402
    IngressQueue,
    QueueBackpressure,
    QueueClaimContended,
    QueueConfig,
)
from agent_py_agent.agent.runtime_schema import runtime_migrations  # noqa: E402
from agent_py_agent.agent.storage_backend import StorageBackend  # noqa: E402


@pytest.fixture
def pg_url():
    configured = os.environ.get("ASTRA_TEST_POSTGRES_URL")
    if not configured:
        pytest.skip("需要专用回归 PostgreSQL URL")
    schema = "b14_test_" + uuid.uuid4().hex
    engine = create_engine(configured)
    try:
        with engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
        yield make_url(configured).update_query_dict({
            "options": f"-csearch_path={schema} -cstatement_timeout=12000",
        }).render_as_string(hide_password=False)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        engine.dispose()


@pytest.fixture
def queues(pg_url):
    first, second = StorageBackend(pg_url), StorageBackend(pg_url)
    config = QueueConfig(global_cap=3, lane_cap=2, max_attempts=3)
    q1, q2 = IngressQueue(first, config), IngressQueue(second, config)
    try:
        q1.ensure_schema()
        yield q1, q2
    finally:
        first.dispose()
        second.dispose()


def _interleave_once(queue, matches, action):
    def after_execute(conn, cursor, statement, parameters, context, executemany):
        nonlocal fired
        if not fired and matches(statement):
            fired = True
            action()

    fired = False
    event.listen(queue._backend.engine, "after_cursor_execute", after_execute)
    return after_execute


def test_old_fail_cannot_erase_new_claim_on_two_connections(queues):
    first, second = queues
    first.enqueue("event", "lane", {})
    old = first.claim(lease_seconds=1, now_ms=1000)
    later = []

    def replace_claim():
        assert second.recover_stale(now_ms=3000) == 1
        later.append(second.claim(now_ms=3000))

    listener = _interleave_once(first, lambda sql: sql.startswith(
        "SELECT ingress_messages.id, ingress_messages.attempts, ingress_messages.version"
    ), replace_claim)
    try:
        assert first.fail(old.claim_token, now_ms=1500) is False
    finally:
        event.remove(first._backend.engine, "after_cursor_execute", listener)
    assert later[0].attempts == 2
    assert second.reconcile_claim(later[0].claim_token, now_ms=3000) == later[0]


def test_reconciliation_waits_for_the_original_pg_commit(queues):
    first, second = queues
    first.enqueue("event", "lane", {})
    written, allow_commit, reconciling = Event(), Event(), Event()

    def pause_before_commit():
        written.set()
        assert allow_commit.wait(10)

    def observe_lock(conn, cursor, statement, parameters, context, executemany):
        if "pg_advisory_xact_lock" in statement:
            reconciling.set()

    pause = _interleave_once(first, lambda sql: sql.startswith("UPDATE ingress_messages"), pause_before_commit)
    event.listen(second._backend.engine, "before_cursor_execute", observe_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            original = pool.submit(first.claim, claim_token="commit-response-lost")
            try:
                assert written.wait(5)
                reader = pool.submit(second.reconcile_claim, "commit-response-lost")
                assert reconciling.wait(5)
                assert not reader.done()
            finally:
                allow_commit.set()
            assert original.result(timeout=10) == reader.result(timeout=10)
    finally:
        event.remove(first._backend.engine, "after_cursor_execute", pause)
        event.remove(second._backend.engine, "before_cursor_execute", observe_lock)
    assert second.claim(claim_token="commit-response-lost").attempts == 1


def test_old_cleanup_cannot_delete_replayed_live_claim_on_two_connections(queues):
    first, second = queues
    first.enqueue("event", "lane", {}, now_ms=1000)
    old = first.claim(now_ms=1000)
    assert first.fail(old.claim_token, retryable=False, now_ms=1500)
    live = []

    def replay():
        # 模拟另一连接在清理选取后提交新代次，仍以真实领取和对账验证清理围栏。
        with second._backend.begin() as conn:
            assert conn.execute(text(
                "UPDATE ingress_messages SET status='pending', attempts=0, delivery_attempts=0, "
                "finalized_at=NULL, version=version+1 WHERE id=:id AND status='failed'"
            ), {"id": old.id}).rowcount == 1
        live.append(second.claim(now_ms=3500))

    listener = _interleave_once(first, lambda sql: sql.startswith(
        "SELECT ingress_messages.id, ingress_messages.version"
    ), replay)
    try:
        assert first.purge_old(retention_ms=100, now_ms=4000) == 0
    finally:
        event.remove(first._backend.engine, "after_cursor_execute", listener)
    assert second.reconcile_claim(live[0].claim_token, now_ms=4000) == live[0]
    assert not first.enqueue("event", "new-lane", {"duplicate": True})


def test_terminal_retention_uses_finalized_clock_and_outbox(queues):
    first, second = queues
    first.enqueue("event", "lane", {}, now_ms=1000)
    msg = first.claim(now_ms=7000)
    assert first.complete(msg.claim_token, now_ms=7500)
    assert second.purge_old(retention_ms=1000, now_ms=8000) == 0
    with first._backend.begin() as conn:
        conn.execute(text(
            "INSERT INTO ingress_reply_outbox "
            "(message_id, fragment_index, payload, idempotency_key, status) VALUES "
            "(:id, 0, 'text', 'key', 'unknown')"
        ), {"id": msg.id})
    assert second.purge_old(retention_ms=1000, now_ms=10000) == 0
    with first._backend.begin() as conn:
        conn.execute(text("UPDATE ingress_reply_outbox SET status='confirmed', finalized_at=9900"))
    assert second.purge_old(retention_ms=1000, now_ms=10000) == 0
    assert second.purge_old(retention_ms=1000, now_ms=11000) == 1
    assert first._backend.scalar("SELECT count(*) FROM ingress_reply_outbox") == 0


def test_global_and_lane_caps_and_duplicate_ack_are_atomic(queues):
    first, second = queues

    def race(key1, key2, lane1, lane2):
        gate = Barrier(2)

        def insert(queue, key, lane):
            gate.wait(5)
            try:
                return queue.enqueue(key, lane, {})
            except QueueBackpressure:
                return "full"

        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(insert, first, key1, lane1)
            right = pool.submit(insert, second, key2, lane2)
            return {left.result(timeout=15), right.result(timeout=15)}

    assert race("same", "same", "hot", "hot") == {True, False}
    assert race("lane-1", "lane-2", "hot", "hot") == {True, "full"}
    assert race("global-1", "global-2", "warm", "cold") == {True, "full"}
    assert first.stats() == {"pending": 3}
    active = second.claim()
    assert second.complete(active.claim_token)
    assert not first.enqueue("same", "hot", {})
    assert first.enqueue("new", "hot", {})
    assert second.stats() == {"pending": 3, "completed": 1}


def test_locked_hot_lane_does_not_hide_cold_lane(queues):
    first, second = queues
    first.enqueue("hot-first", "hot", {}, now_ms=100)
    first.enqueue("hot-second", "hot", {}, now_ms=200)
    first.enqueue("cold-first", "cold", {}, now_ms=300)
    with first._backend.begin() as conn:
        assert first._lock_lane(conn, "hot")
        cold = second.claim(claim_token="cold-token")
        assert cold and cold.lane == "cold"
        with pytest.raises(QueueClaimContended, match="QUEUE_CLAIM_CONTENDED"):
            second.claim(claim_token="another-token")
    assert second.claim(claim_token="another-token").lane == "hot"


def test_locked_head_row_preserves_lane_fifo(queues):
    first, second = queues
    first.enqueue("hot-first", "hot", {}, now_ms=100)
    first.enqueue("hot-second", "hot", {}, now_ms=200)
    first.enqueue("cold-first", "cold", {}, now_ms=300)
    with first._backend.begin() as conn:
        conn.execute(text("SELECT id FROM ingress_messages WHERE dedup_key='hot-first' FOR UPDATE"))
        cold = second.claim()
        assert cold.lane == "cold"
    hot = second.claim()
    assert hot.lane == "hot"
    assert first._backend.scalar("SELECT dedup_key FROM ingress_messages WHERE id=:id", {"id": hot.id}) == "hot-first"


def test_poison_attempt_commits_before_decode_and_does_not_block_other_lane(queues, monkeypatch):
    first, second = queues
    first.enqueue("poison", "hot", {}, now_ms=100)
    first.enqueue("healthy", "cold", {"valid": True}, now_ms=200)
    with first._backend.begin() as conn:
        conn.execute(text("UPDATE ingress_messages SET payload='{' WHERE dedup_key='poison'"))
    original = first._decode_claim
    observed = []

    def decode(row, token, *, now_ms):
        fact = second._backend.scalar("SELECT attempts FROM ingress_messages WHERE claim_token=:token", {"token": token})
        observed.append(fact)
        return original(row, token, now_ms=now_ms)

    monkeypatch.setattr(first, "_decode_claim", decode)
    message = first.claim()
    assert message.payload == {"valid": True}
    assert observed == [1, 1]
    assert first.stats() == {"claimed": 1, "failed": 1}


def test_db_clock_bounded_recovery_and_token_plan(queues, monkeypatch):
    first, second = queues
    monkeypatch.setattr("agent_py_agent.agent.ingress_queue._now_ms", lambda: 1)
    for i in range(3):
        first.enqueue(str(i), str(i), {})
        assert first.claim(lease_seconds=-1)
    assert second.oldest_expired_age_ms() >= 1000
    assert second.recover_stale(limit=2) == 2
    assert second.recover_stale(limit=2) == 1
    assert second.recover_stale(limit=2) == 0
    assert second.stats() == {"pending": 3}
    message = first.claim()
    probe = second.probe()
    assert probe["last_claim_at_ms"] > 1
    assert probe["pending"] == 2 and probe["claimed"] == 1
    assert probe["oldest_visible_at_ms"] > 1
    with first._backend.connect() as conn:
        conn.execute(text("ALTER TABLE ingress_messages DISABLE TRIGGER ingress_queue_count_change"))
        conn.execute(text(
            "INSERT INTO ingress_messages (dedup_key, lane, payload, status, attempts, created_at, claim_token) "
            "SELECT 'history-' || i, 'lane-' || i, '{}', "
            "CASE WHEN i % 10 = 0 THEN 'claimed' ELSE 'completed' END, 1, 1, "
            "CASE WHEN i % 10 = 0 THEN 'token-' || i ELSE NULL END FROM generate_series(1, 10000) AS i"
        ))
        conn.execute(text("ANALYZE ingress_messages"))
        plan = conn.execute(text(
            "EXPLAIN SELECT id FROM ingress_messages WHERE claim_token=:token AND status='claimed'"
        ), {"token": message.claim_token}).scalars().all()
    assert any("ux_ingress_claim_token" in item for item in plan), plan


def test_unknown_delivery_survives_attempt_cap_until_reconcile_deadline(queues):
    first, second = queues
    first.enqueue("event", "lane", {}, now_ms=1000)
    assert first.claim(lease_seconds=1, now_ms=1000)
    assert second.recover_stale(now_ms=2500) == 1
    assert first.claim(lease_seconds=1, now_ms=2500)
    assert second.recover_stale(now_ms=4000) == 1
    third = first.claim(lease_seconds=1, now_ms=4000)
    with first._backend.begin() as conn:
        conn.execute(text(
            "INSERT INTO ingress_reply_outbox "
            "(message_id, fragment_index, payload, idempotency_key, status, reconcile_until) VALUES "
            "(:id, 0, 'text', 'key', 'unknown', 15000)"
        ), {"id": third.id})
    assert second.recover_stale(now_ms=6000) == 1
    fourth = first.claim(lease_seconds=1, now_ms=6000)
    assert fourth.attempts == 4
    assert first.fail(fourth.claim_token, now_ms=6500)
    fifth = first.claim(lease_seconds=1, now_ms=15000)
    assert fifth.attempts == 5
    assert second.recover_stale(now_ms=17000) == 1
    assert first.stats() == {"failed": 1}
    assert first.has_receipt("event")
    assert second.purge_old(retention_ms=1000, now_ms=18001) == 0


def test_capacity_deferrals_preserve_claim_epoch_and_failure_budget(queues):
    first, second = queues
    first.enqueue("deferred", "lane", {}, now_ms=1000)
    for i in range(6):
        now = 1000 + 1000 * i
        delivery = first.claim(now_ms=now)
        assert delivery.attempts == i + 1
        assert second.defer_capacity(
            delivery.claim_token, not_before_ms=now + 1000, reason_code="owner_busy", now_ms=now,
        )
        assert not first.defer_capacity(delivery.claim_token, not_before_ms=now + 1000, now_ms=now)
        assert second.claim(now_ms=now + 999) is None
    assert first._backend.scalar("SELECT last_error FROM ingress_messages") == "QUEUE_CAPACITY_DEFERRED: owner_busy"
    delivered = second.claim(now_ms=7000)
    assert delivered.attempts == 7
    assert second.complete(delivered.claim_token, now_ms=7100)
    assert first.claim(now_ms=10000) is None
    assert first.stats() == {"completed": 1}

    assert first.enqueue("provider-fails", "lane", {}, now_ms=10000)
    for attempt, now in enumerate((10000, 11000, 13000), start=1):
        failure = second.claim(now_ms=now)
        assert failure.attempts == attempt
        assert first.fail(failure.claim_token, retryable=True, error="provider rejected", now_ms=now)
    assert first.stats() == {"completed": 1, "failed": 1}


def test_schema_upgrade_retains_legacy_tombstones(pg_url):
    backend = StorageBackend(pg_url)
    try:
        with backend.begin() as conn:
            conn.execute(text("""
                CREATE TABLE ingress_messages (
                    id BIGSERIAL PRIMARY KEY, dedup_key VARCHAR(200) UNIQUE, lane VARCHAR(200),
                    payload TEXT, status VARCHAR(20), attempts INTEGER, claim_token VARCHAR(64),
                    lease_until BIGINT, created_at BIGINT
                )
            """))
            conn.execute(text(
                "INSERT INTO ingress_messages (dedup_key, lane, payload, status, attempts, created_at) "
                "VALUES ('legacy','hot','{}','completed',1,1)"
            ))
        assert 14 in [migration.version for migration in runtime_migrations(backend)]
        queue = IngressQueue(backend)
        queue.ensure_schema()
        assert queue.stats() == {"completed": 1}
        assert backend.scalar("SELECT delivery_attempts FROM ingress_messages WHERE dedup_key='legacy'") == 1
        assert queue.purge_old(retention_ms=60_000) == 0
        assert queue.oldest_purgeable_age_ms(retention_ms=60_000) == 0
        assert not queue.enqueue("legacy", "hot", {})
    finally:
        backend.dispose()
