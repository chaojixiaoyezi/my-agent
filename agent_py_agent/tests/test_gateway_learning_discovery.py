"""原FIFO和无FIFO自主维护同一registry来源；显式临时home，不调用真实模型。"""

from __future__ import annotations

import os
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.skill_learning import SkillLearningService
from agent_py_agent.tests.test_skill_learning import _ctx, _runtime


# LLM: 原store锁和writer生成真实registry，只有时钟事实被设为到期；不创建虚构学习request。
# 函数用途: 准备一个到期但FIFO为空的原登记表。
def due_registry(context):
    with context.store.state_lock():
        context.store.save_registry(context.store.load_registry())
    os.utime(context.store.registry_path, (1, 1))
    return context.store.registry_path


def test_original_pending_requests_remains_fifo_source(tmp_path):
    context = _runtime(tmp_path)
    context.service.enqueue_from_finalize(_ctx("first"))
    context.service.enqueue_from_finalize(_ctx("second"))
    assert context.service.has_pending()
    first, second = context.store.pending_requests()
    assert context.store.read_request(first)["run_id"] == "first"
    assert context.store.read_request(second)["run_id"] == "second"



@pytest.mark.parametrize(
    "mode,enabled,due,expected",
    [
        ("autonomous", True, True, 1),
        ("observe", True, True, 0),
        ("autonomous", False, True, 0),
        ("autonomous", True, False, 0),
    ],
)
# LLM: 到期事实来自registry.last_maintenance_at；mtime保留给原运输代次测试，不作为维护时钟。
# 函数用途: 覆盖原策略开关与冷热维护来源，不创建虚构FIFO。
def test_registry_maintenance_is_discovered_without_synthetic_fifo(
    tmp_path, mode, enabled, due, expected
):
    context = _runtime(tmp_path)
    path = due_registry(context)
    if not due:
        with context.store.state_lock():
            context.store.save_registry(replace(context.store.load_registry(), last_maintenance_at=time.time()))
    before = path.read_bytes()
    config = SimpleNamespace(enable_self_learning=enabled, self_learning_maintenance_mode=mode)
    context.service.runtime = replace(context.service.runtime, config_provider=lambda: config)
    assert context.service.has_maintenance_work() is bool(expected)
    assert context.store.pending_requests() == [] and path.read_bytes() == before


def test_maintenance_only_never_consumes_later_fifo_or_calls_model(tmp_path):
    context = _runtime(tmp_path)
    due_registry(context)
    service = SkillLearningService(
        context.store,
        replace(context.service.settings, maintenance_mode="autonomous"),
        context.service.runtime,
    )
    assert service.has_pending()
    service.enqueue_from_finalize(_ctx("later"))
    [path] = context.store.pending_requests()
    before = path.read_bytes()
    result = service.run_pending(maintenance_only=True)
    assert result.status == "idle" and context.backend.prompts == []
    assert path.read_bytes() == before and context.store.pending_requests() == [path]
    assert context.store.registry_path.stat().st_mtime > time.time() - 60


def test_registry_source_rejects_links_and_corruption(tmp_path):
    context = _runtime(tmp_path)
    path = due_registry(context)
    original = path.read_bytes()
    path.unlink()
    other = path.with_name("other.json")
    other.write_bytes(original)
    path.symlink_to(other)
    from agent_py_agent.agent.capability.skill_learning_store import SkillLearningStoreError
    with pytest.raises(SkillLearningStoreError):
        context.store.load_registry()
    path.unlink()
    path.write_text('{"schema_version":"wrong"}')
    with pytest.raises(SkillLearningStoreError):
        context.store.load_registry()
    assert other.read_bytes() == original and context.store.pending_requests() == []


@pytest.mark.parametrize("age,expected", [(86399.999, False), (86400, True), (86400.001, True)])
def test_shared_due_boundary_is_exact_and_recomputed(age, expected):
    from agent_py_agent.agent.capability.skill_learning_maintenance import learning_reconcile_due

    assert learning_reconcile_due(100000.0 - age, 100000.0, interval_seconds=86400) is expected
    assert learning_reconcile_due(100000.0 - age, 100002.0, interval_seconds=86400)
