"""同一到期点确实无人可派发才复核。发现页重访不算首次登记。"""
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.scheduler.repository import (
    SchedulerRepository,
    _check_scheduler_write_budget,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.gateway_loops import (
    _BackgroundMainSupervisor,
    _GatewaySchedulerDueController,
)
from agent_py_agent.tests.test_s2w4_due_wakeup import context_for
from agent_py_agent.tests.test_scheduler_policy import _job


class _Page(Future):
    """真实 Future；修复页到收取时才执行，提交和消费之间可以插入其它写者。"""

    def __init__(self, worker):
        super().__init__()
        self.worker = worker

    def done(self):
        return True

    def exception(self, timeout=None):
        fn, root, options = self.worker.pages.pop(0)
        try:
            self.set_result(fn(root, **options))
        except Exception as error:
            self.set_exception(error)
        return super().exception(timeout)


class _Worker:
    """在测试时钟内推进真实修复页。"""

    def __init__(self):
        self.pages = []

    def submit(self, fn, root, **options):
        self.pages.append((fn, root, options))
        return _Page(self)


def _tick_owner(service, now):
    for _ in range(200):
        service.prepare_tick_slice(now=now, deadline=time.monotonic() + 10, limit=16)
        if not service.tick_slice_pending():
            return
    pytest.fail("owner 未完成本轮空闲核验")


def _service(tmp_path, repo, registry):
    service = SchedulerService(repo, conversation_store=ConversationStore(tmp_path / "conversations"))
    service._gateway_due_registry = registry
    return service


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "sample")])
@pytest.mark.parametrize("mode", ["empty", "future", "replaced"])
def test_second_pickup_rechecks_only_the_unchanged_projection(tmp_path, identity, mode):
    context, registry, index = context_for(tmp_path)
    home = resolve_owner_home(tmp_path, identity)
    repo = SchedulerRepository(
        home.scheduler_dir, owner_provider=identity.provider, owner_kind=identity.owner_kind,
        owner_id=home.owner_id, due_owner_id=identity.owner_id, due_index=index,
    )
    if mode != "empty":
        _job(repo, "test-thread", {})
    service = _service(tmp_path, repo, registry)
    # 发布先于 owner 账本。模拟账本落盘前被中断，投影自身仍标为当前代。
    index.sync_owner(repo.due_owner, {"jobs": {}, "runs": {"pending": {"status": "queued", "dispatch_after": 100}}})
    controller = _GatewaySchedulerDueController(context)
    controller._legacy_repair_done = True
    worker = controller._projection_worker = _Worker()
    controller._projection_repair_at = None
    controller.tick(now=100)
    assert not worker.pages
    assert index.next_due_at(repo.due_owner) == 130
    _tick_owner(service, 100)
    controller.tick(now=130)
    assert len(worker.pages) == 1
    if mode == "replaced":
        index.sync_owner(repo.due_owner, {"runs": {}, "jobs": {"fresh": {"status": "active", "next_run_at": 500}}})
    controller.tick(now=131)
    assert not worker.pages
    assert index.next_due_at(repo.due_owner) == {"empty": None, "future": 1000, "replaced": 500}[mode]


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "sample")])
def test_preparing_backlog_across_leases_never_requests_projection_repair(tmp_path, monkeypatch, identity):
    from agent_py_agent.agent.scheduler import execution

    context, registry, index = context_for(tmp_path)
    home = resolve_owner_home(tmp_path, identity)
    repo = SchedulerRepository(
        home.scheduler_dir, owner_provider=identity.provider, owner_kind=identity.owner_kind,
        owner_id=home.owner_id, due_owner_id=identity.owner_id, due_index=index,
    )
    job = _job(repo, "thread-work", {})
    with repo._mutation_scope() as (store, admission):
        for i in range(469):
            key = f"job_history_{i}"
            status = "deleted" if i < 368 else "paused" if i < 460 else "active"
            store["jobs"][key] = {**job, "job_id": key, "status": status,
                                  "next_run_at": 2000 if status == "active" else 0}
        repo._write_store_unlocked(store, admission)
    service = _service(tmp_path, repo, registry)
    run, = repo.reserve_due_runs(now=1000)
    controller = _GatewaySchedulerDueController(context)
    controller._legacy_repair_done = True
    worker = controller._projection_worker = _Worker()
    controller._projection_repair_at = None
    attempts = []

    def exhaust(service, prepared, *, now, admitted_job, page):
        assert page.after.prepared is prepared
        assert page.after.phase == "prepare"
        assert admitted_job["job_id"] == job["job_id"] and prepared["run_id"] == run["run_id"]
        attempts.append(now)
        _check_scheduler_write_budget(0)

    monkeypatch.setattr(execution, "prepare_execution", exhaust)
    for now in range(1000, 1211, 30):
        controller.tick(now=now)
        assert not worker.pages
        assert index.next_due_at(repo.due_owner) == now + 30
        for _ in range(200):
            service.prepare_tick_slice(now=now, deadline=time.monotonic() + 10, limit=16)
            if attempts and attempts[-1] == now:
                break
        assert attempts[-1:] == [now]
        assert service.tick_slice_pending()
        assert service._tick_progress.after["dispatch"].phase == "prepare"
    assert len(attempts) == 8
    assert not service.conversation_store.wakes.pending()
    with index._read_connection() as conn:
        assert conn.execute("SELECT count(*) FROM scheduler_due_owners WHERE projection_at IS NOT updated_at").fetchone()[0] == 0


@pytest.mark.parametrize("operation, retryable", [("open", True), ("query", True), ("budget", True), ("open", False)])
def test_projection_read_contention_defers_with_evidence_only_for_transient_errors(
    tmp_path, monkeypatch, caplog, capsys, operation, retryable,
):
    context, _, index = context_for(tmp_path)
    controller = _GatewaySchedulerDueController(context)
    controller._legacy_repair_done = True
    worker = controller._projection_worker = _Worker()
    calls = []

    def unavailable(*, deadline):
        calls.append(deadline)
        if operation == "budget":
            raise BlockingIOError("slice ended")
        raise ProjectionReadUnavailableError(
            "read blocked", reason="projection_read_deadline", retryable=retryable,
            effect_outcome="not_started" if operation == "open" else "started",
            database=index.path.name, operation=operation,
        )

    controller.tick(now=100)
    assert len(worker.pages) == 1
    monkeypatch.setattr(index, "_read_connection", unavailable)
    monkeypatch.setattr(index, "claim_due_owners", lambda **kwargs: [])
    controller.tick(now=101)
    assert len(calls) == 1 and not worker.pages
    assert controller._projection_repair_at == 101 + controller._lease_seconds
    assert ("gateway-loop-error" in capsys.readouterr().err) is not retryable
    assert ("GATEWAY_SCHEDULER_DUE_REPAIR_DEFERRED" in caplog.text) is retryable
    if retryable:
        reason = "index_busy" if operation == "budget" else "projection_read_deadline"
        assert f"reason={reason}" in caplog.text and "cursor_preserved=true" in caplog.text


def test_expired_observation_cannot_authorize_another_lease_or_publication(tmp_path):
    context, registry, index = context_for(tmp_path)
    identity = OwnerIdentity.local_main()
    home = resolve_owner_home(tmp_path, identity)
    repo = SchedulerRepository(home.scheduler_dir, owner_provider="local", owner_kind="main",
                               owner_id=home.owner_id, due_owner_id="main", due_index=index)
    service = _service(tmp_path, repo, registry)
    controller = _GatewaySchedulerDueController(context)
    controller._legacy_repair_done = True
    worker = controller._projection_worker = _Worker()
    controller._projection_repair_at = None
    index.publish_due(repo.due_owner, 100, now=99)
    controller.tick(now=100)
    controller.tick(now=130)  # 从未获得车道也不能凭重复领取判空。
    assert not worker.pages
    _tick_owner(service, 130)
    index.publish_due(repo.due_owner, 100, now=150)
    controller.tick(now=160)
    assert not worker.pages
    _tick_owner(service, 160)
    controller.tick(now=190)
    assert len(worker.pages) == 1
    controller.tick(now=191)
    assert index.next_due_at(repo.due_owner) is None


def test_discovery_counts_new_members_and_promotions_but_still_touches_residents(capsys):
    supervisor = object.__new__(_BackgroundMainSupervisor)
    registry = supervisor._registry = ActiveOwnerRegistry()
    first = OwnerIdentity.provider_user("feishu", "first")
    second = OwnerIdentity.provider_user("feishu", "second")
    page = SimpleNamespace(hard_owners=(first,), soft_owners=(second,), next_cursor=None)
    ready = Future()
    ready.set_result(page)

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
