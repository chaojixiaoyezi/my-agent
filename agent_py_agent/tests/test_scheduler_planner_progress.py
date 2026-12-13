"""只跑规划入口，时钟、调度器和提交回执均为进程内替身。"""
from collections import OrderedDict
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.local_storage import owner_read_index as index
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_scheduler_planner_due_index import _fake_notices
from agent_py_agent.tests.test_scheduler_planner_due_index import planner as planner


@pytest.fixture(params=["local/main", "feishu"])
def recipient(planner, request):
    if request.param == "local/main":
        owner = planner.add(0, 120.)
        return NS(key="base", owner=owner, scheduler=planner.sup._base_scheduler)
    planner.add(0, 120.)
    owner = planner.add(5, 120., owner=OwnerIdentity.provider_user("feishu", "ordinary"))
    return NS(key=5, owner=owner, scheduler=planner.sup._owner_schedulers[5])


@pytest.mark.parametrize("workers", [1, 3])
def test_bounded_rounds_under_recurring_deadlines(planner, recipient, workers):
    p = planner
    config = p.sup._base_agent.config
    config.background_owner_workers = workers
    config.background_idle_owner_max_backoff_seconds = 1.
    # 四个空 owner 一秒后又到期；一个始终有活，另一个在第一批到期中途被唤醒。
    for i in range(1, 5):
        p.add(i, 1.)
        p.sup._owner_schedulers[i].ready_thread_ids = lambda **kw: []
    p.add(6, 0.)
    # 先在 t=100 建索引，否则第一拍直接将过期项登记为活动项，根本没有到期波。
    p.sup._sync_planner_membership(p.clock[0])
    if workers > 1:
        # 单次规划完成时恰好用完整片：不能靠延长截止时间换取公平。
        plan = p.sup._plan_owner_threads

        def slow(*args, **kw):
            result = plan(*args, **kw)
            p.clock[0] += loops._THREAD_PLAN_STAGE_BUDGET_SECONDS
            return result

        p.sup._plan_owner_threads = slow
    for tick in range(36):
        if tick == 1:
            p.sup._registry.record(recipient.owner)
        p.clock[0] += 1.
        p.sup._submit_ready_thread_ticks()
        assert len(p.visits) == tick + 1
    assert p.visits[:5] == [6, 1, 2, 3, 4]
    for start in range(1, 25):
        assert set(p.visits[start:start + 12]) == {1, 2, 3, 4, 6, recipient.key}
    assert set(p.submitted) == {6, recipient.key}


@pytest.mark.parametrize("source", ["soft", "cold", "pin", "runtime", "schedule"])
def test_unmatched_hints_do_not_spend_a_free_slot(planner, recipient, source, tmp_path):
    p = planner
    p.sup._submit_ready_thread_ticks()
    cold = OwnerIdentity.local_user("not-resident")
    if source in {"soft", "cold"}:
        p.sup._registry.record(cold, hard=source == "cold")
        p.sup._registry.record(recipient.owner)
    elif source == "pin":
        pool = p.sup._owner_pool = object.__new__(OwnerScopedAgentPool)
        pool._lock, pool._pins, pool._planner_pins, pool._shared_slots = nullcontext(), {}, OrderedDict(), 0
        pool._pin_result_locked(cold, pin=True)
        pool._pin_result_locked(recipient.scheduler.runtime.agent, pin=True)
    elif source == "runtime":
        hints = p.sup._wake_hints = _fake_notices()
        hints._due_work_limit = 8
        for owner in (cold, recipient.owner):
            tag = owner.provider, owner.owner_kind, owner.owner_id
            hints._enqueue_runtime_notice(tag, tmp_path, 1, changed=True)
    else:
        for root in (tmp_path / "cold", recipient.scheduler.store.storage.root):
            index.note_pending_projection_dirty(root, "schedule")
    p.sup._submit_ready_thread_ticks()
    assert p.visits == p.submitted == [recipient.key]
    assert not p.sup._thread_plan_remaining


def test_backlog_resumes_in_slices_and_keeps_the_last_two_matches(planner, recipient):
    p = planner
    second = p.add(2, 120.)
    p.sup._submit_ready_thread_ticks()
    registry = p.sup._registry
    for i in range(150):
        registry.record(OwnerIdentity.local_user(f"cold-{i}"), hard=False)
    registry.record(recipient.owner)
    registry.record(second)
    for _ in range(12):
        before = len(registry._planner_activity)
        p.sup._submit_ready_thread_ticks()
        drained = before - len(registry._planner_activity)
        assert drained <= 1 + loops._OWNER_SYNC_SLICE_COUNT
        if len(p.submitted) == 2:
            break
        assert p.sup._thread_plan_remaining
        assert drained > 0
    assert p.visits == p.submitted == [recipient.key, 2]
    assert not p.sup._thread_plan_remaining


def test_wake_extends_a_short_prior_continuation(planner, recipient):
    p = planner
    p.add(1, 0.)
    p.add(2, 0.)
    p.sup._submit_ready_thread_ticks()
    assert p.sup._thread_plan_remaining == 1
    p.sup._registry.record(recipient.owner)
    for _ in range(2):
        p.sup._submit_ready_thread_ticks()
        assert p.sup._thread_plan_remaining
    p.sup._submit_ready_thread_ticks()
    assert p.visits == p.submitted == [1, 2, 1, recipient.key]
    assert not p.sup._thread_plan_remaining
