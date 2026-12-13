"""合成双端：用真实的发现、登记、冷准入、策展采集和提交；不启动网关或模型。"""
from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import owner_scoped_pool
from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.memory_store import curator
from agent_py_agent.agent.memory_store.curator_lease import release_curator_lease
from agent_py_agent.agent.memory_store.curator_state import MemoryCuratorStateStore
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, discovery_record_scope
from agent_py_agent.agent.settings.model_profiles import model_profiles_path
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_memory_curator_v2 import (
    _conversation,
    _FailingBackend,
    _service,
    _StaticStructuredBackend,
    _valid_output,
)

MAIN = OwnerIdentity.local_main()
IM = OwnerIdentity.provider_user("feishu", "synthetic-user")


def _submit(fn, *args):
    result = fn(*args)
    return NS(done=lambda: True, result=lambda: result, exception=lambda: None, cancelled=lambda: False)


class _Lane:
    def __init__(self, root, patch, *, model="off", asynchronous=True):
        self.clock = 0
        self.start = datetime(2026, 1, 2, 12, tzinfo=timezone.utc).timestamp()
        self.root, self.model = root, model
        self.count = {owner: Counter() for owner in (MAIN, IM)}
        self.owners = {}
        clock = NS(time=lambda: self.start + self.clock, monotonic=lambda: 1000 + self.clock,
                   perf_counter=time.perf_counter)
        patch.setattr(loops, "time", clock)
        patch.setattr(wake, "time", clock)
        patch.setattr(owner_scoped_pool, "time", clock)
        patch.setattr(curator, "utc_now_iso", lambda: self.now().isoformat())
        for owner in (MAIN, IM):
            home = resolve_owner_home(root, owner).home_dir
            store, thread, message = _conversation(home, message_at=self.start - 1)
            state = MemoryCuratorStateStore(home / "memory/curator/state.json")
            state.request("task_complete", requested_at=self.now().isoformat())
            self.owners[owner] = NS(
                state=state, store=store, thread=thread, home=home,
                output=_valid_output(thread.thread_id, message.message_id, message.content),
            )
        self.config = NS(memory_curator_enabled=True, memory_curator_workers=2,
                         memory_curator_model_profile="" if model == "off" else "synthetic",
                         owner_maintenance_scan_interval_seconds=60, curator_daily_quota=0, timezone="UTC")
        supervisor = object.__new__(loops._BackgroundMainSupervisor)
        supervisor._registry = ActiveOwnerRegistry(max_owners=2)
        supervisor._base_agent = self.agent(MAIN)
        supervisor._owner_pool = NS(get=lambda owner, hard: self.agent(owner), peek=lambda _: None)
        supervisor._managed_owner_pool = NS()
        supervisor._curator_async_enabled = asynchronous
        supervisor._curator_inflight = {}
        supervisor._curator_owner_inflight = {}
        supervisor._curator_active_owners = {}
        supervisor._next_curator_run_at = 0.0
        supervisor._curator_quota_date = ""
        supervisor._curator_quota_path = None
        supervisor._get_curator_executor = supervisor._get_owner_warmup_executor = lambda: NS(submit=_submit)
        self.supervisor = supervisor

    def now(self):
        return datetime.fromtimestamp(self.start + self.clock, timezone.utc)

    def agent(self, owner):
        data, count = self.owners[owner], self.count[owner]
        if owner != MAIN:
            count["build"] += 1
        service = _service(data.home, _StaticStructuredBackend(data.output), data.store, timezone_name="UTC")
        run, collect, maintain = service.run_if_due, service._collect, service.run_maintenance_if_due

        def run_if_due():
            count["run"] += 1
            service.backend = _FailingBackend() if self.model == "down" else _StaticStructuredBackend(data.output)
            return run(now=self.now())

        def measure(*args, **kwargs):
            count["collect"] += 1
            return collect(*args, **kwargs)

        def maintenance(**kwargs):
            count["maintain"] += 1
            return maintain(**kwargs)

        service.run_if_due, service._collect, service.run_maintenance_if_due = run_if_due, measure, maintenance
        paths = NS(owner_home_dir=data.home, root=self.root, config_dir=self.root / "config",
                   owner_provider=owner.provider, owner_kind=owner.owner_kind, owner_id=owner.owner_id)
        return NS(config=self.config, home_paths=paths, memory_curator=service, owner_id=owner.owner_id)

    def page(self):
        with discovery_record_scope():
            result = wake.seed_registry_page_from_disk(self.supervisor._registry, self.root / "owners", limit=8)
        self.count[IM]["register"] += result.seeded
        return result.seeded

    def tick(self, offset):
        self.clock = offset
        self.page()
        self.supervisor._run_due_curators()


@pytest.mark.parametrize("asynchronous", [True, False])
@pytest.mark.parametrize("model", ["off", "down"])
def test_ten_minute_pending_then_recover(tmp_path, monkeypatch, model, asynchronous):
    lane = _Lane(tmp_path, monkeypatch, model=model, asynchronous=asynchronous)
    for second in range(0, 600, 10):
        lane.tick(second)
    assert lane.count[IM]["register"] == lane.count[IM]["build"] == 1, lane.count
    assert lane.count[MAIN]["register"] == lane.count[MAIN]["build"] == 0
    for owner, data in lane.owners.items():
        assert lane.count[owner]["collect"] == int(model == "down"), lane.count
        assert lane.count[owner]["maintain"] <= 1, lane.count
        assert data.state.load().pending_reasons == ["task_complete"]
        assert not wake._has_pending_memory_curator_work(data.home), lane.count
    # 清空进程投影，退避仍来自落盘事实；到期不需新入站即可再次消费。
    lane.supervisor._registry = ActiveOwnerRegistry(max_owners=2)
    assert lane.page() == 0
    lane.model = lane.config.memory_curator_model_profile = "synthetic"
    lane.tick(600)
    for owner, data in lane.owners.items():
        assert not data.state.load().pending_reasons, lane.count
        assert data.state.load().processed_count == 1
        assert lane.count[owner]["collect"] == int(model == "down") + 1


@pytest.mark.parametrize("change", ["same_reason", "reason", "message", "model", "lease"])
def test_next_page_wakes_new_revision_without_waiting_for_old_ticket(tmp_path, monkeypatch, change):
    lane = _Lane(tmp_path, monkeypatch)
    lane.tick(0)
    assert not lane.page(), lane.count
    data = lane.owners[IM]
    if change in {"reason", "same_reason"}:
        data.state.request("pre_compact" if change == "reason" else "task_complete")
    elif change == "message":
        data.store.messages.append({"thread_id": data.thread.thread_id, "role": "user", "content": "新输入"})
    elif change == "model":
        profile = model_profiles_path(NS(config_dir=tmp_path / "config", owner_provider="feishu",
                                         owner_kind="user", owner_id=IM.owner_id))
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text("{}")
    else:
        _, lease = data.state.acquire(reason="task_complete", config_revision="synthetic",
                                      lease_seconds=30, now=lane.now())
        release_curator_lease(data.state, lease["lease_id"])
    assert lane.page() == 1
    assert lane.supervisor._registry.curator_page(1000, 1)[0][2] == IM
    assert lane.page() == 0


def test_duplicate_page_before_worker_does_not_modify_registry_or_resurrect_stale_ticket(tmp_path, monkeypatch):
    lane = _Lane(tmp_path, monkeypatch)
    registry = lane.supervisor._registry
    assert lane.page() == 1
    key, ticket, *_ = registry.curator_page(1000, 1)[0]
    assert lane.page() == 0
    assert registry.defer_curator(key, ticket, 1600)
    assert lane.page() == 0
    lane.owners[IM].state.request("pre_compact")
    assert lane.page() == 1
    assert registry.curator_page(1000, 1)[0][1] != ticket
    assert not registry.defer_curator(key, ticket, 1900)
    assert registry.record(IM)
    assert registry.hard_snapshot() == [IM]
    assert registry.discard_idle(key, float("inf"))
    assert lane.page() == 1
