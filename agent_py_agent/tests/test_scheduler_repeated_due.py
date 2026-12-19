"""同一到期行的再次领取触发账本复核。发现页重访不算首次登记。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.gateway_loops import (
    _BackgroundMainSupervisor,
    _GatewaySchedulerDueController,
)
from agent_py_agent.tests.test_s2w4_due_wakeup import context_for
from agent_py_agent.tests.test_scheduler_policy import _job


class _Worker:
    """在测试时钟内推进真实修复页，提交和消费之间可以插入其它写者。"""

    def __init__(self):
        self.pages = []

    def submit(self, fn, root, **options):
        self.pages.append((fn, root, options))
        return self

    def done(self):
        return True

    def result(self):
        fn, root, options = self.pages.pop(0)
        return fn(root, **options)


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "sample")])
@pytest.mark.parametrize("mode", ["empty", "future", "replaced"])
def test_second_pickup_rechecks_only_the_unchanged_projection(tmp_path, identity, mode):
    context, _, index = context_for(tmp_path)
    home = resolve_owner_home(tmp_path, identity)
    repo = SchedulerRepository(
        home.scheduler_dir, owner_provider=identity.provider, owner_kind=identity.owner_kind,
        owner_id=home.owner_id, due_owner_id=identity.owner_id, due_index=index,
    )
    if mode != "empty":
        _job(repo, "test-thread", {})
    # 发布先于 owner 账本。模拟账本落盘前被中断，投影自身仍标为当前代。
    index.sync_owner(repo.due_owner, {"jobs": {}, "runs": {"pending": {"status": "queued", "dispatch_after": 100}}})
    controller = _GatewaySchedulerDueController(context)
    controller._legacy_repair_done = True
    worker = controller._projection_worker = _Worker()
    controller._projection_repair_at = None
    controller.tick(now=100)
    assert not worker.pages
    assert index.next_due_at(repo.due_owner) == 130
    controller.tick(now=130)
    assert len(worker.pages) == 1
    if mode == "replaced":
        index.sync_owner(repo.due_owner, {"runs": {}, "jobs": {"fresh": {"status": "active", "next_run_at": 500}}})
    controller.tick(now=131)
    assert not worker.pages
    assert index.next_due_at(repo.due_owner) == {"empty": None, "future": 1000, "replaced": 500}[mode]


def test_discovery_counts_new_members_and_promotions_but_still_touches_residents(capsys):
    supervisor = object.__new__(_BackgroundMainSupervisor)
    registry = supervisor._registry = ActiveOwnerRegistry()
    first = OwnerIdentity.provider_user("feishu", "first")
    second = OwnerIdentity.provider_user("feishu", "second")
    page = SimpleNamespace(hard_owners=(first,), soft_owners=(second,), next_cursor=None)
    ready = SimpleNamespace(result=lambda: page)

    def apply():
        supervisor._apply_owner_discovery(ready, None, 60)
        return capsys.readouterr().out.splitlines()

    assert apply() == ["[gateway-background-main] wake-pending owners seeded from disk: 2"]
    key = (first.provider, first.owner_kind, first.owner_id)
    before = registry._recorded_at[key]
    assert apply() == []
    assert registry._recorded_at[key] > before and key not in registry._activity_at
    page.hard_owners, page.soft_owners = (first, second), ()
    assert apply() == ["[gateway-background-main] wake-pending owners seeded from disk: 1"]
    assert apply() == []
    assert registry.discard_idle(key, registry._recorded_at[key])
    assert apply() == ["[gateway-background-main] wake-pending owners seeded from disk: 1"]
