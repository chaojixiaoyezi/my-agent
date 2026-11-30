"""Owner 容量回收仅在原规范守卫下发表终态，缩短本地 SQLite 写事务。"""
from contextlib import contextmanager
from threading import get_ident
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence import run_index
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    _clean_supervision_state,
    _local_active,
    _occupancy,
    _projection,
)
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    test_t81_terminal_runs_settle_and_stale_nonterminal_run_is_surfaced_not_released as assert_owner_sweep,
)
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    unsupervised_project as _owner_project_fixture,
)

owner_project_fixture = _owner_project_fixture


def test_owner_sweep_prepares_before_writer_and_stages_capacity_atomically(owner_project_fixture, monkeypatch, caplog):
    case = owner_project_fixture
    manager = case.manager
    workspace = manager.persistence.run_index.workspace
    index_class = run_index.SubagentRunIndex
    original_transaction = index_class._tracked_transaction
    original_prepare = index_class._prepare_projection
    original_stage = oc.stage_capacity_changes
    original_dumps = run_index.json.dumps
    observer_thread = get_ident()
    current_tx = None
    preparing_id = None
    preparation = []
    encoding = []
    staged = []

    @contextmanager
    def tracked(self, *, immediate):
        nonlocal current_tx
        observe = immediate and self.workspace == workspace and get_ident() == observer_thread
        try:
            with original_transaction(self, immediate=immediate) as db:
                if observe:
                    assert db.in_transaction
                    current_tx = db
                yield db
        finally:
            if observe:
                current_tx = None

    def prepare(self, task):
        nonlocal preparing_id
        if self.workspace != workspace or get_ident() != observer_thread:
            return original_prepare(self, task)
        preparing_id = task.id
        preparation.append((task.id, current_tx is not None and current_tx.in_transaction))
        try:
            return original_prepare(self, task)
        finally:
            preparing_id = None

    def dumps(*args, **kwargs):
        if get_ident() == observer_thread and preparing_id is not None:
            encoding.append((preparing_id, current_tx is not None and current_tx.in_transaction))
        return original_dumps(*args, **kwargs)

    def stage(index, local, changes):
        if index.workspace != workspace or get_ident() != observer_thread:
            return original_stage(index, local, changes)
        assert local is None and (current_tx is None or not current_tx.in_transaction)
        [(run_id, row)] = changes.items()
        assert row == (0,)
        assert _local_active(manager, run_id) == (1,)
        assert _occupancy(manager, run_id) == (1, None)
        intent = original_stage(index, local, changes)
        active, token = _occupancy(manager, run_id)
        assert active == 1 and token and intent is not None
        staged.append(run_id)
        return intent

    monkeypatch.setattr(index_class, "_tracked_transaction", tracked)
    monkeypatch.setattr(index_class, "_prepare_projection", prepare)
    monkeypatch.setattr(run_index, "json", SimpleNamespace(dumps=dumps))
    monkeypatch.setattr(oc, "stage_capacity_changes", stage)

    assert_owner_sweep(case, caplog)

    assert set(staged) == {case.done, case.cancelled}
    assert (sorted(preparation), encoding) == (
        sorted([(case.done, False), (case.cancelled, False)]),
        [(case.done, False)],
    )


def test_owner_settlement_recovers_intent_after_local_commit(owner_project_fixture, monkeypatch):
    case = owner_project_fixture
    manager = case.manager
    service = manager.persistence
    projection = _projection(manager)
    run_id = case.done

    class InterruptedSettlement(RuntimeError):
        """模拟本地提交已完成，owner 阶段尚未开始。"""

    def interrupt_settlement(intent):
        assert intent[-1] == {run_id: (0,)}
        assert _local_active(manager, run_id) == (0,)
        active, token = _occupancy(manager, run_id)
        assert active == 1 and token
        raise InterruptedSettlement

    with monkeypatch.context() as patches:
        patches.setattr(oc, "settle_capacity_changes", interrupt_settlement)
        with pytest.raises(InterruptedSettlement):
            oc._settle_or_classify_run(service, run_id, now=0)

    # 原库存写序处理已提交终态及残余意图，重放也不再次扣减仍活跃的名额。
    for _ in range(2):
        oc._seed_project_capacity(projection, service.run_index)
        assert _local_active(manager, run_id) == (0,)
        assert _occupancy(manager, run_id) == (0, None)
        assert _occupancy(manager, case.stuck) == (1, None)
