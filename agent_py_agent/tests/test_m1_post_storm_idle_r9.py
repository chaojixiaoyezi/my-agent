"""写回只提前原复核，不提前结案；只受理仍在池中的那一代。"""
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.gateway_parts import owner_retention as retire
from agent_py_agent.agent.scheduler import active_run_closeout as arc
from agent_py_agent.tests.test_m1_post_storm_idle_r8 import _slice, _waiting


def _collect(s, agent, monkeypatch, *, wake_ids=()):
    calls = []
    state = s._owner_retire_maintenance
    s._next_owner_retire_at = float('inf')
    s._base_agent = SimpleNamespace(config=SimpleNamespace(owner_agent_idle_seconds=60))
    s._registry.scheduler_changes(8)
    scheduler = s._owner_schedulers[id(agent)]
    monkeypatch.setattr(retire, '_scan_owner_retirement', lambda *_: pytest.fail('regular rotation'))
    finished = Future()
    finished.set_result((scheduler, wake_ids, False))
    s._finish_scheduler_lane(id(agent), finished)

    def submit(operation, rows, kept):
        assert operation is retire._verify_owner_retirement and kept is state.kept_until
        calls.extend(rows)
        return SimpleNamespace(done=lambda: False)

    state.executor = SimpleNamespace(submit=submit)
    return calls


def _tick(s):
    retire.tick_owner_retirement(s, slow_seconds=120)


@pytest.mark.parametrize('stage', ('first', 'receipt'))
def test_closeout_does_not_wait_for_periodic_rotation(tmp_path, monkeypatch, stage):
    s, owner, agent, run = _waiting(tmp_path, monkeypatch)
    repo = agent.scheduler_repository
    if stage == 'receipt':
        _slice(agent, 9000 + arc._STALE_CHECK_INTERVAL_SECONDS)
        assert repo.get_active_run(run) is None and not repo.pending_cancellation_runs()
        assert [row['run_id'] for row in repo.history()[0]] == [run]
    calls = _collect(s, agent, monkeypatch)
    _tick(s)
    _tick(s)
    assert len(calls) == 1
    row, = calls
    assert row.settling and row.agent is agent and row.owner == wake._identity_cursor(owner)
    assert bool(row.recheck) == (stage == 'first')
    assert s._next_owner_retire_at == float('inf')
    # 同一提示不能导致忙轮询，也不能在退役车道完成前交还工位。
    state = s._owner_retire_maintenance
    state.future = None
    state.deferred.clear()
    again = _collect(s, agent, monkeypatch)
    _tick(s)
    assert not again and s._registry.contains(owner)


@pytest.mark.parametrize('change', ('inbound', 'borrowed', 'busy', 'wake', 'replaced'))
def test_queued_hint_is_not_authority(tmp_path, monkeypatch, change):
    s, owner, agent, run = _waiting(tmp_path, monkeypatch)
    pool = s._owner_pool
    calls = _collect(s, agent, monkeypatch, wake_ids=('wake',) if change == 'wake' else ())
    if change == 'inbound':
        assert s._registry.record(owner)
    elif change == 'borrowed':
        assert pool.peek(owner) is agent
    elif change == 'busy':
        s._retire_lane_counts = {id(agent): 1}
    elif change == 'replaced':
        key = wake._identity_cursor(owner)
        assert pool.evict_idle(key, agent, pool._last_used[key])
        replacement = s._warm_owner(pool, owner, False)
        assert replacement is not agent
    else:
        assert id(agent) in s._urgent_schedulers
    _tick(s)
    assert not calls
    assert s._registry.contains(owner)
    assert agent.scheduler_repository.get_active_run(run)['status'] == 'waiting'


def test_activity_after_fast_probe_still_wins_detach(tmp_path, monkeypatch):
    s, owner, agent, _ = _waiting(tmp_path, monkeypatch)
    calls = _collect(s, agent, monkeypatch)
    _tick(s)
    assert calls
    ready, _, _ = retire._verify_owner_retirement(calls, s._owner_retire_maintenance.kept_until)
    assert len(ready) == 1
    assert s._registry.record(owner)
    detached = {}
    retire._detach_owner_retirement(s, ready, detached)
    assert not detached and s._owner_pool.peek(owner) is agent


@pytest.mark.parametrize('uncertain', (wake.OwnerRetirementState.PRESENT, wake.OwnerRetirementState.UNKNOWN))
def test_only_cold_tail_unknown_gets_one_fresh_slice(tmp_path, monkeypatch, uncertain):
    states = iter((wake.OwnerRetirementState.SETTLED, uncertain, uncertain))
    monkeypatch.setattr(wake, 'owner_retirement_readiness', lambda *a, **kw: next(states))

    def observation(i):
        agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path / str(i)))
        return retire._OwnerIdleObservation(None, (i,), (i,), agent, agent, 0, time.monotonic(), False, True)

    first, second = observation(1), observation(2)
    rows = [first, second]
    ready, _, _ = retire._verify_owner_retirement(rows, {})
    assert ready == [first]
    if uncertain is wake.OwnerRetirementState.UNKNOWN:
        assert rows == [second]
        assert not retire._verify_owner_retirement(rows, {})[0]
    assert not rows


@pytest.mark.parametrize('case', ('cold', 'timeout', 'inbound'))
def test_worker_build_rechecks_cold_membership_before_publication(tmp_path, monkeypatch, case):
    from agent_py_agent.tests.test_m1_post_storm_idle_r5 import _identity, _seed
    from agent_py_agent.tests.test_m1_post_storm_idle_r7 import _release, _world

    s = _world(tmp_path, monkeypatch)
    owner = _identity(1)
    assert _seed(s._registry, (owner,)) == 1
    s._registry.scheduler_changes(8)
    lock = s._registry._lock

    class ContendedOnce:
        def acquire(self, blocking=True, *, timeout=None):
            if not blocking:
                return False
            assert timeout is not None and 0 < timeout <= 0.001
            return case != 'timeout' and lock.acquire(blocking=False)

        def release(self):
            lock.release()

    if case == 'inbound':
        assert s._registry.record(owner)
    with monkeypatch.context() as patch:
        patch.setattr(s._registry, '_lock', ContendedOnce())
        assert not s._registry.settlement_only(wake._identity_cursor(owner))
        agent = s._warm_owner(s._owner_pool, owner, False)
    if case != 'cold':
        assert wake._identity_cursor(owner) not in s._owner_pool._private_settlements
        assert s._owner_pool.peek(owner) is agent and vars(agent)
        return
    assert wake._identity_cursor(owner) in s._owner_pool._private_settlements
    assert _release(s)
    assert not vars(agent)


def _retry_case(tmp_path, monkeypatch, outcome='budget'):
    from agent_py_agent.agent.scheduler import dispatch, repository

    s, owner, agent, key = _waiting(tmp_path, monkeypatch)
    s._channels = None
    s._owner_schedulers[id(agent)] = s._new_owner_scheduler(agent)
    service = agent.scheduler_service
    repo = service.repository
    progress = service._tick_progress
    calls = []
    write = repo.finish_waiting_run
    current = 9000 + arc._STALE_CHECK_INTERVAL_SECONDS
    error = repository.SchedulerHistoryIndexPending if outcome == 'history' else repository.SchedulerTickBudgetExhausted

    def finish(*a, **kw):
        calls.append((kw['expected_waiting']['run_id'], kw['expected_deleted_job']['status']))
        if len(calls) == 1 or outcome == 'twice':
            if outcome == 'history':
                raise error()
            raise error('test', error_code='SCHEDULER_TICK_BUDGET_EXHAUSTED',
                        details={'effect_outcome': 'unknown' if outcome == 'unknown' else 'not_started'})
        return write(*a, **kw)

    def step(now):
        with repository.scheduler_tick_deadline(time.monotonic() + 60):
            page = SimpleNamespace(deadline=time.monotonic() + 60)
            with monkeypatch.context() as patch:
                patch.setattr(repo, 'waiting_run_id_page', lambda *a, **kw: (key,))
                return dispatch._reconcile_waiting_page(service, page, retries=progress.settle_retries, now=now)

    monkeypatch.setattr(repo, 'finish_waiting_run', finish)
    assert not step(current - 1) and not calls
    if outcome == 'unknown':
        assert not step(current)
        assert progress.settle_retries and not getattr(progress, 'deleted_write_retry', None)
    else:
        with pytest.raises(error):
            step(current)
        assert not progress.settle_retries and progress.deleted_write_retry is not None
    assert calls == [(key, 'deleted')]
    assert repo.get_active_run(key)['status'] == 'waiting'
    assert not repo.history()[0]
    return s, owner, agent, key, calls, lambda: step(current + 1)


@pytest.mark.parametrize('outcome', ('budget', 'history'))
def test_typed_before_write_retry_probes_again_instead_of_waiting_a_third_minute(tmp_path, monkeypatch, outcome):
    s, owner, agent, key, calls, retry = _retry_case(tmp_path, monkeypatch, outcome)
    repo = agent.scheduler_repository
    checked = []
    original = arc._follow_up

    def follow(*a, **kw):
        checked.append(kw['now'])
        return original(*a, **kw)

    monkeypatch.setattr(arc, '_follow_up', follow)
    assert retry() == [key]
    assert len(calls) == 2 and len(checked) == 1
    assert arc._stale_checked_at[key] == 9000 + arc._STALE_CHECK_INTERVAL_SECONDS
    assert s._registry.contains(owner)
    _slice(agent, checked[0])
    assert repo.get_active_run(key) is None and not repo.pending_cancellation_runs()
    assert [row['run_id'] for row in repo.history()[0]] == [key]


@pytest.mark.parametrize('change', ('generation', 'inbound', 'wake', 'shared', 'lost', 'lease', 'unreadable',
                                    'follow', 'twice', 'unknown'))
def test_write_retry_is_consumed_and_never_overrules_changed_facts(tmp_path, monkeypatch, change):
    outcome = change if change in ('twice', 'unknown') else 'budget'
    s, owner, agent, key, calls, retry = _retry_case(tmp_path, monkeypatch, outcome)
    repo = agent.scheduler_repository
    if change == 'generation':
        with repo._mutation_scope() as (store, admission):
            repo._write_store_unlocked(store, admission)
    elif change == 'inbound':
        assert s._registry.record(owner)
    elif change == 'wake':
        s._owner_schedulers[id(agent)]._note_gateway_scheduler_wake_ids(('wake',))
    elif change == 'shared':
        assert s._owner_pool.peek(owner) is agent
    elif change == 'lost':
        arc._absent_since.pop(key)
    elif change == 'lease':
        monkeypatch.setattr(arc, '_task_execution_claim_live_or_unknown', lambda *a, **kw: True)
    elif change == 'follow':
        monkeypatch.setattr(arc, '_follow_up', lambda *a, **kw: None)
    elif change == 'unreadable':
        def unreadable(*a, **kw):
            raise OSError('task')
        monkeypatch.setattr(agent.conversation_store.tasks, 'load', unreadable)
    assert not retry()
    progress = agent.scheduler_service._tick_progress
    assert not getattr(progress, 'deleted_write_retry', None)
    if change == 'twice':
        assert key in progress.settle_retries and len(calls) == 2
    else:
        assert len(calls) == 1
    assert repo.get_active_run(key)['status'] == 'waiting'
    assert not repo.history()[0]
