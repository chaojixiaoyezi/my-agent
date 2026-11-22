"""领取、续租、结算与回收的行为回归，真实 PG 只用座位私有实例。"""

from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import replace

import pytest

from agent_py_agent.agent.ingress_queue import ClaimedMessage, IngressQueue
from agent_py_agent.agent.queue_worker import (
    DeliveryAck,
    DeliveryContext,
    DeliveryDefer,
    LostDeliveryLease,
    QueueWorker,
    StaleReaper,
    WorkerPool,
)
from agent_py_agent.agent.storage_backend import StorageBackend


class FencedHandler:
    def __init__(self, func):
        self.handle_fenced = func

    def __call__(self, payload):
        pytest.fail('显式启用围栏的处理器必须收到领取代次')


def test_late_renewal_never_restores_authority():
    delivery = DeliveryContext(ClaimedMessage(3, 'lane', {}, 'old', 1), time.monotonic() - 0.1)
    assert not delivery._renew(time.monotonic() + 30)
    with pytest.raises(LostDeliveryLease):
        delivery.require_active()


def test_claim_reconciliation_blocks_new_attempt_until_resolved(tmp_path):
    from sqlalchemy import update

    queue = IngressQueue(StorageBackend.for_path(tmp_path / 'claim.db'))
    queue.ensure_schema()
    queue.enqueue('claim-event', 'claim-lane', {'event': 1})
    claim = queue.claim
    claim_tokens = []
    reads = []
    processed = []
    committed = None

    def claim_lost_response(*, lease_seconds, claim_token):
        nonlocal committed
        claim_tokens.append(claim_token)
        current = claim(lease_seconds)
        with queue._backend.begin() as conn:
            conn.execute(update(queue._t).where(queue._t.c.id == current.id).values(claim_token=claim_token))
        committed = replace(current, claim_token=claim_token)
        raise ConnectionError('connection lost after commit')

    def reconcile(claim_token):
        reads.append(claim_token)
        if len(reads) == 1:
            raise ConnectionError('reconciliation disconnected')
        return committed

    queue.claim = claim_lost_response
    queue.reconcile_claim = reconcile
    worker = QueueWorker(queue, processed.append)
    assert worker.run_once()
    assert not worker.ready
    assert worker.run_once()
    assert not worker.ready
    assert claim_tokens == reads and processed == []
    assert worker.run_once()
    assert worker.ready
    assert reads == [claim_tokens[0]] * 2
    assert processed == [{'event': 1}]
    assert queue.stats() == {'completed': 1}


@pytest.fixture
def pg_queues():
    url = os.environ.get('ASTRA_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('需要独立 PostgreSQL 测试实例 ASTRA_TEST_POSTGRES_URL')
    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    schema = f'b15_{uuid.uuid4().hex}'
    admin = StorageBackend(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = make_url(url).update_query_dict({'options': f'-csearch_path={schema}'})
    first = StorageBackend(scoped.render_as_string(hide_password=False))
    second = StorageBackend(scoped.render_as_string(hide_password=False))
    try:
        queue = IngressQueue(first)
        queue.ensure_schema()
        yield queue, IngressQueue(second)
    finally:
        first.engine.dispose()
        second.engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.engine.dispose()


def test_pg_reclaim_fences_old_handler_and_late_ack(pg_queues):
    from sqlalchemy import update

    old_queue, new_queue = pg_queues
    old_queue.enqueue('one-event', 'one-lane', {})
    rejected = threading.Event()
    entered = threading.Event()
    release_old = threading.Event()
    old_delivery = []
    effects = []
    late_ack_attempts = []

    def reject_renewal(*args, **kwargs):
        rejected.set()
        return False

    def old_handler(payload, delivery):
        old_delivery.append(delivery)
        entered.set()
        assert release_old.wait(15)
        with pytest.raises(LostDeliveryLease):
            delivery.require_active()
        return DeliveryAck.CONFIRMED  # 迟到 ACK 不得完成新代。

    def fresh_handler(payload, delivery):
        delivery.require_active()
        assert delivery.claim_epoch != old_delivery[0].claim_epoch
        assert delivery.attempt == old_delivery[0].attempt + 1
        effects.append(delivery.message_id)
        return DeliveryAck.CONFIRMED

    old_queue.heartbeat = reject_renewal
    original_complete = old_queue.complete

    def observe_old_ack(token):
        late_ack_attempts.append(token)
        return original_complete(token)

    old_queue.complete = observe_old_ack
    stale = QueueWorker(old_queue, FencedHandler(old_handler), lease_seconds=12)
    fresh = QueueWorker(new_queue, FencedHandler(fresh_handler), lease_seconds=8)
    worker = threading.Thread(target=stale.run_once, daemon=True)
    worker.start()
    try:
        assert entered.wait(10) and rejected.wait(10)
        while old_delivery[0].is_active():
            time.sleep(0.002)
        assert time.monotonic() < old_delivery[0].safe_until_monotonic
        # 模拟数据库中的旧代租约到期，前面的断言单独验证续租拒绝立即失权。
        with new_queue._backend.begin() as conn:
            conn.execute(update(new_queue._t).where(
                new_queue._t.c.claim_token == old_delivery[0].claim_epoch).values(lease_until=1))
        assert new_queue.recover_stale() == 1
        assert fresh.run_once()
        assert len(effects) == 1
        assert new_queue.stats() == {'completed': 1}
    finally:
        release_old.set()
        worker.join(6)
    assert not worker.is_alive() and stale.in_flight is None
    assert late_ack_attempts == []


@pytest.mark.parametrize('ack, expected', [
    (DeliveryAck.UNKNOWN, 'claimed'),
    (DeliveryAck.CONFIRMED, 'completed'),
    (DeliveryAck.RETRY, 'pending'),
])
def test_pg_ack_contract(pg_queues, ack, expected):
    queue, observer = pg_queues
    queue.enqueue('ack-event', 'ack-lane', {'event': 1})
    calls = []

    def handler(payload, delivery):
        delivery.require_active()
        calls.append(delivery)
        return ack

    worker = QueueWorker(queue, FencedHandler(handler))
    assert worker.run_once()
    assert worker.in_flight is None
    assert observer.stats() == {expected: 1}
    assert len(calls) == 1 and not calls[0].is_active()





def test_pg_terminal_reconcile_releases_same_lane_without_repeating_effect(pg_queues):
    from sqlalchemy import select

    queue, observer = pg_queues
    queue.enqueue('reconcile-event', 'same-lane', {'event': 'reconcile'})
    queue.enqueue('other-event', 'same-lane', {'event': 'next'})
    effects = []

    def handler(payload, delivery):
        delivery.require_active()
        effects.append(payload['event'])
        if payload['event'] == 'reconcile':
            return DeliveryAck.RECONCILE
        return DeliveryAck.CONFIRMED

    worker = QueueWorker(queue, FencedHandler(handler))
    assert worker.run_once()
    assert worker.run_once()
    assert not worker.run_once()
    assert effects == ['reconcile', 'next']
    assert observer.stats() == {'failed': 1, 'completed': 1}
    with observer._backend.connect() as conn:
        parked = conn.execute(select(observer._t).where(
            observer._t.c.dedup_key == 'reconcile-event')).one()
    assert parked.attempts == 1
    assert parked.claim_token is None
    assert parked.last_error == 'DELIVERY_RECONCILIATION_REQUIRED'

@pytest.mark.parametrize('committed', [False, True])
def test_pg_lost_ack_keeps_other_lanes_available(pg_queues, committed):
    queue, observer = pg_queues
    queue.enqueue('effect-event', 'effect-lane', {'event': 'effect'})
    queue.enqueue('other-event', 'other-lane', {'event': 'other'})
    complete = queue.complete
    effects = []
    attempts = []

    def complete_lost_response(token):
        attempts.append(token)
        if len(attempts) == 1:
            if committed:
                assert complete(token)
            raise ConnectionError('confirmation result lost')
        return complete(token)

    def handler(payload, delivery):
        delivery.require_active()
        effects.append(payload['event'])
        return DeliveryAck.CONFIRMED

    queue.complete = complete_lost_response
    worker = QueueWorker(queue, FencedHandler(handler))
    assert worker.run_once() and worker.ready and worker.in_flight is None
    assert worker.run_once()
    assert effects == ['effect', 'other']
    assert len(set(attempts)) == 2
    assert observer.stats() == ({'completed': 2} if committed else {'claimed': 1, 'completed': 1})


def test_pg_claim_commit_lost_response_dispatches_once(pg_queues):
    queue, observer = pg_queues
    if not hasattr(queue, 'reconcile_claim'):
        pytest.skip('需要 B14 稳定领取标识与对账实现')
    queue.enqueue('claim-lost', 'lane', {'event': 1})
    claim = queue.claim
    attempts = []
    received = []

    def lose_claim_response(*, lease_seconds, claim_token):
        attempts.append(claim_token)
        assert claim(lease_seconds, claim_token=claim_token) is not None
        raise ConnectionError('claim commit response lost')

    def handler(payload, delivery):
        delivery.require_active()
        received.append((payload, delivery.claim_epoch))
        return DeliveryAck.CONFIRMED

    queue.claim = lose_claim_response
    queue.reconcile_claim = observer.reconcile_claim
    worker = QueueWorker(queue, FencedHandler(handler))
    assert worker.run_once() and not worker.ready
    assert observer.stats() == {'claimed': 1} and not received
    assert worker.run_once() and worker.ready
    assert len(attempts) == 1 and received == [({'event': 1}, attempts[0])]
    assert observer.stats() == {'completed': 1}

def test_pg_pool_recovers_original_capacity_after_claim_outage(pg_queues):
    queue, observer = pg_queues
    if not hasattr(queue, 'reconcile_claim'):
        pytest.skip('需要 B14 稳定领取标识与对账实现')
    for index in range(3):
        queue.enqueue(f'outage-{index}', f'lane-{index}', {'event': index})
    claim = queue.claim
    read = queue.reconcile_claim
    interrupted = threading.Event()
    available = threading.Event()
    lock = threading.Lock()
    failed = set()
    reconciled = set()
    seen = []

    def claim_during_outage(*, lease_seconds, claim_token):
        if not available.is_set():
            with lock:
                failed.add(claim_token)
                if len(failed) == 3:
                    interrupted.set()
            raise OSError('database unreachable before claim')
        return claim(lease_seconds, claim_token=claim_token)

    def reconcile_after_outage(claim_token):
        if not available.is_set():
            raise OSError('database unreachable during reconciliation')
        result = read(claim_token)
        with lock:
            reconciled.add(claim_token)
        return result

    queue.claim = claim_during_outage
    queue.reconcile_claim = reconcile_after_outage
    pool = WorkerPool(queue, seen.append, workers=3)
    pool.start()
    try:
        assert interrupted.wait(5)
        deadline = time.monotonic() + 5
        while pool.health()['ready_consumers'] != 0:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert pool.health()['live_consumers'] == 3
        available.set()
        deadline = time.monotonic() + 10
        while observer.stats().get('completed', 0) != 3 or pool.health()['ready_consumers'] != 3:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert pool.health()['last_claim_at'] is not None
    finally:
        assert pool.stop().drained
    assert reconciled == failed
    assert sorted(item['event'] for item in seen) == [0, 1, 2]

def test_pg_poison_row_does_not_stop_next_lane(pg_queues):
    queue, observer = pg_queues
    if not hasattr(queue, 'reconcile_claim'):
        pytest.skip('需要 B14 持久领取与坏行隔离实现')
    from sqlalchemy import update

    queue.enqueue('bad-event', 'bad-lane', {})
    queue.enqueue('good-event', 'good-lane', {'ok': True})
    with queue._backend.begin() as conn:
        conn.execute(update(queue._t).where(queue._t.c.dedup_key == 'bad-event').values(payload='{'))
    processed = []
    worker = QueueWorker(queue, processed.append)
    worker.run_once()
    assert worker.run_once()
    assert processed == [{'ok': True}]
    assert observer.stats() == {'failed': 1, 'completed': 1}




def test_pg_capacity_deferral_preserves_delivery_budget_and_due_time(pg_queues):
    queue, observer = pg_queues
    if not hasattr(queue, 'defer_capacity'):
        pytest.skip('需要 B14 持久容量等待实现')
    from sqlalchemy import select, update

    queue.enqueue('capacity-event', 'capacity-lane', {})
    poison_queue = IngressQueue(queue._backend, release_channel='canary')
    poison_queue.enqueue('poison-event', 'poison-lane', {})
    due_ms = int(time.time() * 1000) + 3_600_000
    attempts = []
    epochs = set()
    completed = []

    def handler(payload, delivery):
        delivery.require_active()
        attempts.append(delivery.attempt)
        epochs.add(delivery.claim_epoch)
        if len(attempts) < 8:
            return DeliveryDefer(due_ms, reason_code='tenant_capacity')
        completed.append(delivery.message_id)
        return DeliveryAck.CONFIRMED

    worker = QueueWorker(queue, FencedHandler(handler))
    poison = QueueWorker(poison_queue, FencedHandler(lambda _payload, _delivery: DeliveryAck.RETRY))
    for _ in range(7):
        assert worker.run_once()
        assert not worker.run_once()
        with observer._backend.begin() as conn:
            current = conn.execute(select(observer._t).where(
                observer._t.c.dedup_key == 'capacity-event')).one()
            assert current.status == 'pending' and current.next_visible_at >= due_ms
            assert current.claim_token is None
            assert current.last_error == 'QUEUE_CAPACITY_DEFERRED: tenant_capacity'
            assert current.delivery_attempts == 0
            conn.execute(update(observer._t).where(observer._t.c.id == current.id).values(next_visible_at=0))
    assert worker.run_once() and len(completed) == 1
    assert attempts == list(range(1, 9)) and len(epochs) == 8

    for _ in range(queue._cfg.max_attempts):
        assert poison.run_once()
        with observer._backend.begin() as conn:
            conn.execute(update(observer._t).where(observer._t.c.dedup_key == 'poison-event').values(
                next_visible_at=0))
    assert not poison.run_once()
    with observer._backend.connect() as conn:
        row = conn.execute(select(observer._t.c.status).where(
            observer._t.c.dedup_key == 'poison-event')).one()
    assert row.status == 'failed'

def test_pg_purge_pressure_does_not_touch_claimed_or_fresh_rows(pg_queues):
    queue, observer = pg_queues
    from sqlalchemy import insert

    now_ms = int(time.time() * 1000)
    old = now_ms - 8 * 86_400_000
    rows = []
    for index in range(12_200):
        row = {'dedup_key': f'terminal-{index}', 'lane': f'terminal-{index}', 'status': 'completed',
               'payload': '{}', 'attempts': 1, 'release_channel': 'stable', 'created_at': old,
               'next_visible_at': 0}
        if 'finalized_at' in queue._t.c:
            row['finalized_at'] = old
        rows.append(row)
    with queue._backend.begin() as conn:
        conn.execute(insert(queue._t), rows)
    queue.enqueue('in-flight', 'in-flight', {})
    claimed = observer.claim()
    assert claimed is not None and claimed.lane == 'in-flight'
    queue.enqueue('fresh', 'fresh', {})
    fresh = observer.claim()
    assert fresh is not None and observer.complete(fresh.claim_token)

    reaper = StaleReaper(queue, round_budget=10)
    more = reaper._safe_purge()
    first = observer.stats()
    assert first['claimed'] == 1
    assert 1 <= first['completed'] < len(rows)
    for _ in range(4):
        if not more:
            break
        more = reaper._safe_purge()
    assert observer.stats() == {'claimed': 1, 'completed': 1}
    assert observer.complete(claimed.claim_token)

def test_reaper_rounds_are_bounded_and_errors_observable():
    calls = []

    class Maintenance:
        def oldest_expired_age_ms(self):
            return 90_000

        def oldest_purgeable_age_ms(self, *, retention_ms):
            return 60_000

        def recover_stale(self, *, limit):
            raise OSError('private diagnostic')

        def purge_old(self, *, limit, retention_ms):
            calls.append(limit)
            return limit

    reaper = StaleReaper(Maintenance(), batch_size=10)
    assert not reaper._safe_recover()
    assert reaper.health()['recover_error'] == 'OSError'
    assert reaper._safe_purge()
    assert calls == [30] * 8
    assert reaper.health()['oldest_purgeable_ms'] == 60_000
    reaper.stop()
    assert not reaper._safe_purge()
    assert len(calls) == 8
