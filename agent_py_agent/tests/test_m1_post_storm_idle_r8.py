"""取消第一次查无执行者后让出席位，不缩短二次核验间距。"""
import json
import time
import weakref
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.gateway_parts import owner_retention as retire
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.scheduler import active_run_closeout as arc
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.support.slice_clock import product_clock  # noqa: F401
from agent_py_agent.tests.test_m1_post_storm_idle_r5 import _identity, _seed
from agent_py_agent.tests.test_m1_post_storm_idle_r7 import _release, _world
from agent_py_agent.tests.test_scheduler_service import _create

# 每拍的一秒和退场核验的片限都按逻辑钟计；慢机器上一片没做完不是这里要问的。
pytestmark = pytest.mark.usefixtures("product_clock")


def _slice(agent, now):
    service = agent.scheduler_service
    for _ in range(64):
        service.prepare_tick_slice(now=now, deadline=time.monotonic() + 1, limit=16, direct_history=True)
        future = service.round_supervision.future
        if future is not None:
            future.result()
        elif not service.tick_slice_pending():
            return
    pytest.fail('scheduler did not finish a complete slice')


def _waiting(tmp_path, monkeypatch, *, keep_runner=False):
    real = wake.owner_retirement_readiness
    s = _world(tmp_path, monkeypatch)
    monkeypatch.setattr(wake, 'owner_retirement_readiness', real)
    monkeypatch.setattr(arc, '_waiting_pause_observed', lambda _: False)
    owner = _identity(1)
    assert _seed(s._registry, (owner,)) == 1
    s._registry.scheduler_changes(8)
    agent = s._warm_owner(s._owner_pool, owner, False)
    s._owner_schedulers[id(agent)] = gateway_loops._build_background_scheduler(agent, None)
    thread = agent.conversation_store.threads.get_or_create({
        'channel': 'feishu', 'channel_conversation_id': 'test', 'canonical_user_id': owner.owner_id,
        'channel_user_id': owner.owner_id, 'owner_id': agent.home_paths.owner_id,
    })
    repo = agent.scheduler_repository
    job = _create(repo, thread.thread_id, name='deleted')
    run, = repo.reserve_due_runs(now=1000)
    key = run['run_id']
    claim = repo.claim_run(key, lease_seconds=30, now=1001)
    repo.mark_run_running(key, claim['claim_id'], now=1002)
    repo.park_run_waiting(key, claim['claim_id'], now=1003)
    repo.delete_job(job['job_id'], expected_version=None, now=1010)
    # claim_run 会写入本测试进程的 PID；冷样本是已无执行者的等待轮。
    # 只在新造的本地测试账本写入冷种子。保留原 PID 的反例必须拒绝让位。
    if not keep_runner:
        with repo._mutation_scope() as (store, admission):
            waiting = store['runs'][key]
            assert waiting['status'] == 'waiting' and waiting['runner_pid']
            store['runs'][key] = {**waiting, 'runner_pid': 0, 'runner_start_time': None}
            repo._write_store_unlocked(store, admission)
    _slice(agent, 9000)
    assert repo.get_active_run(key)['status'] == 'waiting'
    assert arc._absent_since.get(key) == 9000
    if not keep_runner:
        progress = agent.scheduler_service._tick_progress
        assert not progress.settle_retries
        hint = progress.deleted_recheck
        assert hint is not None
        assert hint.current()
        assert progress.cancel_retries[key].unavailable
        assert progress.cold_recheck() is hint
        assert repo._claim_store_generation() == hint.generation
        home = agent.home_paths.owner_home_dir
        ledger = json.loads(repo.store_path.read_bytes())
        assert wake._rechecking_one_cancellation(home, ledger, hint)
    return s, owner, agent, key


def test_owner_with_runner_cannot_yield(tmp_path, monkeypatch):
    s, _, _, _ = _waiting(tmp_path, monkeypatch, keep_runner=True)
    assert not _release(s)


def test_no_seat_wait_between_positive_proofs(tmp_path, monkeypatch):
    s, owner, agent, key = _waiting(tmp_path, monkeypatch)
    registry = s._registry
    reg_key = wake._identity_cursor(owner)
    ref = weakref.ref(agent)
    del agent
    assert _release(s)
    assert ref() is None and not registry.contains(owner)
    assert registry.has_members() and not registry.record_settlement(owner)
    assert not registry.scheduler_changes(8)[2]
    due = registry._settlement_rechecks.get(reg_key)
    assert due > time.monotonic()
    registry._settlement_rechecks.put(reg_key, 0)
    assert registry.scheduler_changes(8)[2] == {reg_key: owner}
    assert not registry.scheduler_changes(8)[2]
    new = s._warm_owner(s._owner_pool, owner, False)
    service = new.scheduler_service
    before = 9000 + arc._STALE_CHECK_INTERVAL_SECONDS - 1
    assert not service.reconcile_waiting_run(key, now=before)
    assert service.repository.get_active_run(key)['status'] == 'waiting'
    _slice(new, before + 1)
    assert service.repository.get_active_run(key) is None
    assert not service.repository.pending_cancellation_runs()
    assert len(service.repository.history()[0]) == 1


def test_transition_to_archive_does_not_wait_for_active_cancel_backoff(tmp_path, monkeypatch):
    _, _, agent, key = _waiting(tmp_path, monkeypatch)
    service = agent.scheduler_service
    retry = service._tick_progress.cancel_retries[key]
    assert retry.attempts == 1 and retry.attempted_at + retry.delay > time.monotonic()
    due = 9000 + arc._STALE_CHECK_INTERVAL_SECONDS
    archived = service.reconcile_waiting_run(key, now=due, include_clock=False)
    assert archived and archived['error_code'] == 'SCHEDULED_DELETED_JOB_TASK_ABSENT'
    _slice(agent, due)
    assert service.repository.get_active_run(key) is None
    assert not service.repository.pending_cancellation_runs()
    assert key not in service._tick_progress.cancel_retries


@pytest.mark.parametrize('change', ('record', 'expose', 'cancel_retry', 'other_work'))
def test_changed_or_shared_owner_cannot_yield(tmp_path, monkeypatch, change):
    s, owner, agent, _ = _waiting(tmp_path, monkeypatch)
    m = s._owner_retire_maintenance
    if change == 'other_work':
        job = next(iter(agent.scheduler_repository.pending_cancellation_runs()))
        _create(agent.scheduler_repository, job['thread_id'], name='next')
        assert not _release(s)
        return
    observations = retire._scan_owner_retirement(s, m, 60, time.monotonic())
    ready, _, _ = retire._verify_owner_retirement(observations, m.kept_until)
    assert len(ready) == 1
    if change == 'record':
        assert s._registry.record(owner)
    elif change == 'expose':
        assert s._owner_pool.peek(owner) is agent
    else:
        agent.scheduler_service._tick_progress.cancel_retries.clear()
    detached = {}
    retire._detach_owner_retirement(s, ready, detached)
    assert not detached and s._registry.contains(owner) and s._owner_pool.hard_count


def test_real_wake_overtakes_timer_and_queued_owner():
    registry = ActiveOwnerRegistry(max_owners=8)
    registry._settlement_limit = 1
    first, next_owner = _identity(1), _identity(2)
    key = wake._identity_cursor(first)
    assert _seed(registry, (first, next_owner)) == 1
    registry.scheduler_changes(8)
    previous = SimpleNamespace()
    assert registry.discard_idle(key, time.monotonic(), closing=previous,
                                 detach=lambda: True, recheck_at=time.monotonic() + 60)
    assert not registry.scheduler_changes(8)[2]
    registry.finish_settlement_close(previous)
    assert list(registry.scheduler_changes(8)[2].values()) == [next_owner]
    assert not registry.record_settlement(first)
    assert registry.record(first)
    activated = set()
    assert registry.scheduler_changes(8, activated=activated)[2] == {key: first}
    assert activated == {key} and not registry.settlement_only(key)
    assert key not in registry._settlement_rechecks
    assert registry.record_settlement(first) and not registry.settlement_only(key)


def test_retired_private_callbacks_cannot_keep_the_owner(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_m1_post_storm_idle_r7 import _load

    s = _world(tmp_path, monkeypatch)
    _, agent = _load(s, cancel=True)
    ref = weakref.ref(agent)
    stale = s._owner_schedulers[id(agent)]
    service = stale.scheduler_service
    supervision = service.round_supervision
    del agent
    assert _release(s)
    assert ref() is None
    assert stale.runtime.agent is None and supervision.agent is None
    assert stale._supply_backoff._agent is None and stale._supply_backoff._destination is None
    assert not any((service.cancel_settlement_handler, service.cancellation_handler, service.task_run_closeout,
                    service.read_bytes_provider, service.follow_up, service.skill_snapshot_provider,
                    service.own_thread_provider))


@pytest.mark.parametrize('mode', ('disabled', 'ordinary_pin', 'uncertain', 'failed_close'))
def test_scoped_maintenance_has_no_external_borrow_unless_it_did_work(tmp_path, monkeypatch, mode):
    from agent_py_agent.agent.gateway_parts import compact_operations as compact
    from agent_py_agent.tests.test_m1_post_storm_idle_r7 import _load

    s = _world(tmp_path, monkeypatch)
    owner, agent = _load(s, cancel=True)
    pool = s._owner_pool
    key = wake._identity_cursor(owner)
    agent.config.memory_compact_idle_seconds = 0
    base = SimpleNamespace(_owner_pool=pool)
    calls = []
    real = compact.maybe_auto_compact_idle_session

    def check(current, store, row, *, now):
        assert current is agent and pool._pins[id(agent)] and pool._maintenance_readers
        assert not _release(s)
        calls.append(True)
        if mode == 'uncertain':
            raise RuntimeError('unknown')
        if mode == 'ordinary_pin':
            with pool.pin(current, touch=False):
                assert not _release(s)
        return real(current, store, row, now=now)

    monkeypatch.setattr(compact, 'maybe_auto_compact_idle_session', check)
    cursor = {}
    try:
        report = compact.idle_compact_maintenance_tick(base, cursor=cursor, now=0.)
    finally:
        for scan in cursor.get('directories', {}).values():
            scan.close()
    assert calls and not report['compacted']
    assert report['failed'] == int(mode == 'uncertain')
    assert (key in pool._private_settlements) == (mode in ('disabled', 'failed_close'))
    if mode == 'failed_close':
        monkeypatch.setattr(agent.tools, 'close_mcp_clients', lambda: None)
    assert _release(s)
    if mode == 'disabled':
        assert not vars(agent)
    else:
        assert agent.tools.specs() and agent.scheduler_service.cancellation_handler
        assert agent.scheduler_service.round_supervision.agent is agent


@pytest.mark.parametrize('change', ('same_archive', 'unrelated_terminal', 'active_again', 'held'))
def test_only_new_deleted_archive_can_skip_active_backoff(change):
    from collections import OrderedDict

    from agent_py_agent.agent.scheduler import dispatch

    row = {'run_id': 'synthetic', 'cancel_requested_at': 2., 'status': 'cancelled',
           'error_code': 'SCHEDULED_DELETED_JOB_TASK_ABSENT'}
    if change == 'unrelated_terminal':
        row['error_code'] = 'OTHER'
    if change == 'active_again':
        row['status'] = 'waiting'
    retry = dispatch._CancelRetry(2., time.monotonic(), 2, 120., held=change == 'held',
                                  archived=change == 'same_archive', unavailable=change != 'same_archive')
    retries = OrderedDict(synthetic=retry)
    repo = SimpleNamespace(pending_cancellation_run_page=lambda _: (row,))
    service = SimpleNamespace(repository=repo, cancel_retry_config_provider=None,
                              cancellation_handler=lambda _: pytest.fail('premature retry'))
    dispatch._retry_cancellations(service, page=SimpleNamespace(after=None, expired=lambda: False), retries=retries)
    assert retries['synthetic'] is retry
