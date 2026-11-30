"""事件叫回半环:多 owner 唤醒消费(断裂A)+ 叫回产出投真渠道(断裂B)。

覆盖修复:
- 断裂A:scoped owner 的子代理把唤醒写进各自 owner 的 conversation_store,原后台调度器只 tick base
  → 永远消费不到。修复=后台值守按共享活跃登记表逐 owner tick。
- 断裂B:叫回后主代理产出以前塞 FakeDeliveryService + 路由到 internal → 发不到飞书。修复=统一
  DeliveryService + 路由把 internal 唤醒升级成对会话已绑飞书通道的主动外呼(open_id)。
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.contracts.error_taxonomy import error_contract
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    ConversationStore,
)
from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.conversation.models import (
    ChannelBinding,
    ConversationThread,
    ProgressPolicy,
    WakeSignal,
)
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentScheduler,
    BackgroundRunRequest,
    _resolve_delivery_route,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import (
    ChannelCapabilities,
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
    build_default_channel_registry,
)
from agent_py_agent.agent.owner_scoped_pool import shared_active_owner_registry
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.support.sqlite_lease_assertions import (
    sqlite_cache_room as sqlite_cache_room,
)


class _CapturingBackend:
    name = "capturing"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def generate(self, prompt: str, on_chunk=None, **_kwargs: object) -> ModelResponse:
        self.prompts.append(prompt)
        return ModelResponse(text="子代理跑完了，这是主代理的整合汇总。", backend=self.name)


class _RecordingFeishuAdapter:
    supports_frozen_attachment_content = True

    """替身飞书 adapter:记录文本与原生媒体发送,不发网络。"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.files: list[tuple[str, Path]] = []
        self.images: list[tuple[str, Path]] = []

    def send_message(self, user_id: str, message) -> bool:
        self.sent.append((user_id, str(getattr(message, "content", "") or "")))
        return True

    # LLM: 原Delivery版本/owner核验负责读bytes，替身只消费其typed结果，不能通过Path回读绕过门。
    # 函数用途: 记录原媒体路由，让真实投递测试继续验证文件和图片入口。
    def send_attachment_content(self, user_id, content, *, idempotency_key="", as_image=False) -> bool:
        target = self.images if as_image else self.files
        target.append((user_id, Path(content.attachment.path)))
        return True


def _feishu_thread() -> ConversationThread:
    binding = ChannelBinding(
        channel="feishu",
        channel_conversation_id="chat-1",
        channel_user_id="ou_open_id_1",
        canonical_user_id="u1",
        thread_id="t1",
        last_active_at=5.0,
    )
    return ConversationThread(thread_id="t1", canonical_user_id="u1", channel_bindings=(binding,))


# ---------- 路由升级(断裂B 的路由半边) ----------

def test_internal_wake_upgrades_to_feishu_open_id() -> None:
    # 子代理完成走 internal 路由;会话绑过飞书 → 升级成对该飞书用户 open_id 的主动外呼。
    channel, target = _resolve_delivery_route(_feishu_thread(), BackgroundRunRequest(thread_id="t1", route_channel="internal"))
    assert channel == "feishu"
    assert target == "ou_open_id_1"  # 飞书 send 用 receive_id_type=open_id → 取 channel_user_id


def test_explicit_feishu_route_is_preserved() -> None:
    # 进度策略显式配了 feishu+目标 → 原样保留(不改既有语义)。
    channel, target = _resolve_delivery_route(
        _feishu_thread(), BackgroundRunRequest(thread_id="t1", route_channel="feishu", route_target="chat-1")
    )
    assert channel == "feishu"
    assert target == "chat-1"


def test_internal_thread_without_pushable_binding_stays_internal() -> None:
    binding = ChannelBinding(
        channel="internal", channel_conversation_id="thread-1", channel_user_id="u1",
        canonical_user_id="u1", thread_id="t1", last_active_at=1.0,
    )
    thread = ConversationThread(thread_id="t1", canonical_user_id="u1", channel_bindings=(binding,))
    channel, target = _resolve_delivery_route(thread, BackgroundRunRequest(thread_id="t1", route_channel="internal"))
    assert channel == "internal"  # 无可外呼绑定 → 行为不变(单机/CLI 不受影响)
    assert target == "thread-1"


def test_internal_wake_uses_registered_second_im_proactive_capability() -> None:
    binding = ChannelBinding(
        channel="second-im", channel_conversation_id="room-1", channel_user_id="user-1",
        canonical_user_id="u1", thread_id="t1", last_active_at=2.0,
    )
    thread = ConversationThread(thread_id="t1", canonical_user_id="u1", channel_bindings=(binding,))

    channel, target = _resolve_delivery_route(
        thread,
        BackgroundRunRequest(thread_id="t1", route_channel="internal"),
        supports_proactive=lambda name: name == "second-im",
    )

    assert (channel, target) == ("second-im", "user-1")


# ---------- 统一 DeliveryService(断裂B 的投递半边) ----------

def _service() -> DeliveryService:
    return DeliveryService(build_default_channel_registry(AgentConfig(feishu_app_id="", feishu_app_secret="")))


def _register_recording_adapter(service: DeliveryService, adapter: _RecordingFeishuAdapter) -> None:
    service.registry.register_adapter(
        "feishu",
        adapter,
        capabilities=ChannelCapabilities(text=True, reply=True, proactive=True, files=True, images=True, frozen_attachment_content=True),
    )


def _deliver(service: DeliveryService, *, channel: str = "feishu", target: str = "ou_open_id_1", content: str = ""):
    return service.deliver(
        DeliveryContext(channel=channel, target=target, mode="proactive"),
        ReplyEnvelope(content=content),
    )


def test_hub_internal_channel_is_noop() -> None:
    service = _service()
    receipt = _deliver(service, channel="internal", target="x", content="hi")
    assert receipt.channel == "internal" and receipt.delivery_status == "not_applicable"
    assert service.registry.adapter_for("internal") is None


def test_hub_feishu_sends_via_adapter() -> None:
    service = _service()
    adapter = _RecordingFeishuAdapter()
    _register_recording_adapter(service, adapter)
    receipt = _deliver(service, content="汇总内容")
    assert adapter.sent == [("ou_open_id_1", "汇总内容")]
    assert receipt.delivery_status == "sent" and receipt.error_code == ""


def test_hub_feishu_without_credentials_is_noop() -> None:
    service = _service()  # 无飞书凭据 → 建不出 adapter
    receipt = _deliver(service, content="x")
    assert receipt.target == "ou_open_id_1"
    assert receipt.delivery_status == "unavailable"
    assert receipt.error_code == "CHANNEL_ADAPTER_UNAVAILABLE"
    assert service.registry.adapter_for("feishu") is None  # 缓存 None,不每次重试、不崩


def test_hub_empty_content_is_not_sent() -> None:
    service = _service()
    adapter = _RecordingFeishuAdapter()
    _register_recording_adapter(service, adapter)
    _deliver(service, content="   ")
    assert adapter.sent == []  # 空内容不外发


def test_hub_rejects_invalid_feishu_open_id_before_adapter_and_deduplicates_log(caplog) -> None:
    service = _service()
    adapter = _RecordingFeishuAdapter()
    _register_recording_adapter(service, adapter)

    with caplog.at_level("WARNING"):
        first = _deliver(service, target="mon2", content="进度")
        second = _deliver(service, target="mon2", content="进度2")

    assert adapter.sent == []
    assert first.delivery_status == second.delivery_status == "rejected"
    assert first.error_code == second.error_code == "CHANNEL_TARGET_INVALID"
    assert caplog.text.count("CHANNEL_TARGET_INVALID") == 1
    assert "mon2" not in caplog.text


def test_channel_delivery_error_codes_have_recovery_contracts() -> None:
    expected = {
        "CHANNEL_TARGET_INVALID": False,
        "CHANNEL_DELIVERY_MODE_INVALID": False,
        "CHANNEL_PROACTIVE_UNSUPPORTED": False,
        "CHANNEL_ADAPTER_UNAVAILABLE": False,
        "CHANNEL_SEND_FAILED": True,
        "CHANNEL_SEND_EXCEPTION": True,
    }
    for code, retryable in expected.items():
        contract = error_contract(code)
        assert contract.code == code
        assert contract.retryable is retryable


# ---------- 端到端:叫回产出真投飞书(断裂B 全链) ----------

def test_wake_summary_delivered_to_feishu(tmp_path) -> None:
    agent = SimpleAgent(AgentConfig(enable_tools=False, memory_path="memory.jsonl"), tmp_path)
    agent.backend = _CapturingBackend()
    store = ConversationStore(tmp_path / "conversations")
    service = DeliveryService(build_default_channel_registry(agent.config))
    adapter = _RecordingFeishuAdapter()
    _register_recording_adapter(service, adapter)
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=service)
    thread = store.threads.get_or_create(
        {"canonical_user_id": "u1", "channel": "feishu", "channel_conversation_id": "chat-1", "channel_user_id": "ou_open_id_1", "now": 10.0}
    )

    report = runtime.run_once({"thread_id": thread.thread_id, "reason": "subagent_runner_finished", "now": 20.0})

    assert report.route_channel == "feishu"
    assert report.route_target == "ou_open_id_1"
    assert adapter.sent and adapter.sent[0][0] == "ou_open_id_1"
    assert "整合汇总" in adapter.sent[0][1]


# ---------- 端到端:后台值守 tick scoped owner 并投递(断裂A + B) ----------

def test_supervisor_ticks_scoped_owner_wake_and_delivers(tmp_path) -> None:
    from agent_py_agent.agent.gateway_parts.request_worker import _owner_pool
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor
    from agent_py_agent.cli.models import GatewayRunContext

    config = AgentConfig(
        enable_tools=False,
        memory_path="memory.jsonl",
        gateway_per_user_owner_scoping=True,
        my_agent_home=str(tmp_path / "home"),
    )
    base_agent = SimpleAgent(config, tmp_path)
    base_agent.backend = _CapturingBackend()

    # 用后台循环将复用的同一个池,预建 scoped owner 作用域 agent,并在其 store 造一个"子代理完成"唤醒。
    owner = OwnerIdentity.provider_user("feishu", "u1")
    scoped = _owner_pool(base_agent).get(owner)
    scoped.backend = _CapturingBackend()
    sthread = scoped.conversation_store.threads.get_or_create(
        {"canonical_user_id": "u1", "channel": "feishu", "channel_conversation_id": "chat-1", "channel_user_id": "ou_open_id_1", "now": 10.0}
    )
    observation = scoped.conversation_store.observations.append(
        {"thread_id": sthread.thread_id, "event_type": "subagent_runner_finished", "summary": "子代理已完成，请整合。", "urgency": "normal", "requires_main_agent": True, "now": 11.0}
    )
    scoped.conversation_store.wakes.raise_signal(
        {"thread_id": sthread.thread_id, "observation": observation, "reason": "subagent_runner_finished", "now": 11.0}
    )
    # 请求路会把活跃 owner 登记进共享表;这里手动模拟(context.agent 即 base_agent)。
    shared_active_owner_registry(base_agent).record(owner)

    context = GatewayRunContext(
        agent=base_agent,
        paths=SimpleNamespace(),
        config_path=tmp_path / "config.yaml",
    )

    assert scoped.conversation_store.wakes.pending()  # 修前:这条唤醒 base 调度器看不到
    supervisor = _BackgroundMainSupervisor(context)
    adapter = _RecordingFeishuAdapter()
    _register_recording_adapter(supervisor._channels, adapter)  # 替身,免真发飞书
    supervisor.tick()  # 提交 owner tick(整合已并行化:每 owner 的 tick 丢线程池异步跑,不阻塞)
    import concurrent.futures as _cf

    _cf.wait(list(supervisor._inflight.values()), timeout=15)  # 等后台 owner tick 真跑完(生产靠多轮 tick 异步收割)
    ran = supervisor.tick()  # 下一轮 tick 收割完成的 owner 整合报告

    assert ran is True  # 收割到 owner 整合报告
    assert not scoped.conversation_store.wakes.pending()  # 断裂A:scoped owner 唤醒被消费
    assert adapter.sent and adapter.sent[0][0] == "ou_open_id_1"  # 断裂B:汇总主动外呼到该飞书用户


def test_supervisor_single_owner_only_ticks_base(tmp_path) -> None:
    # 未开 scoping / 无活跃 scoped owner:登记表空 → 后台只 tick base,绝不建 owner 池(行为不变)。
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor
    from agent_py_agent.cli.models import GatewayRunContext

    base_agent = SimpleAgent(
        AgentConfig(enable_tools=False, memory_path="memory.jsonl"),
        tmp_path,
    )
    base_agent.backend = _CapturingBackend()
    context = GatewayRunContext(
        agent=base_agent,
        paths=SimpleNamespace(),
        config_path=tmp_path / "config.yaml",
    )
    supervisor = _BackgroundMainSupervisor(context)
    assert supervisor.tick() is False  # base 无 due 事件 → 无报告
    assert supervisor._owner_pool is None  # 从未触碰 owner 池
    assert supervisor._owner_schedulers == {}


def test_supervisor_periodically_recovers_base_and_active_owner_watches(
    tmp_path,
    monkeypatch,
) -> None:
    from agent_py_agent.cli import gateway_loops

    base_home = tmp_path / "owners" / "local" / "main"
    scoped_home = tmp_path / "owners" / "providers" / "feishu" / "users" / "u1"
    base = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=base_home))
    scoped = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=scoped_home))

    class Pool:
        @staticmethod
        def hard_agents():
            return [scoped, scoped]

    recovered: list[object] = []
    monkeypatch.setattr(
        gateway_loops,
        "recover_active_audit_harvesters",
        lambda agent: recovered.append(agent) or 1,
    )
    supervisor = object.__new__(gateway_loops._BackgroundMainSupervisor)
    supervisor._base_agent = base
    supervisor._owner_pool = Pool()
    supervisor._watch_recovery_interval = 15.0
    supervisor._next_watch_recovery_at = 0.0

    assert supervisor._recover_active_watch_harvesters(now=100.0) == 2
    assert recovered == [base, scoped]
    assert supervisor._recover_active_watch_harvesters(now=114.9) == 0
    assert supervisor._recover_active_watch_harvesters(now=115.0) == 2


def test_blocked_base_tick_does_not_starve_scoped_owner_tick() -> None:
    """A long local/main goal cannot stop an IM owner from starting work."""
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor

    base_started = threading.Event()
    release_base = threading.Event()
    owner_ran = threading.Event()
    preparation_modes: list[bool] = []

    class BlockingBaseScheduler:
        # 仅线程编排替身：显式提供原公开runtime.agent协议；无claim/RuntimeDB，不构造产品Agent。
        runtime = SimpleNamespace(agent=SimpleNamespace(subagents=None))

        def prepare_tick(self, *, now=None, include_orphan_supervision=True, deadline=None):
            preparation_modes.append(include_orphan_supervision)
            return None

        def ready_thread_ids(self, *, now=None, limit=0, deadline=None):
            return ("thread-base",)

        def tick_thread(self, thread_id, *, now=None):
            base_started.set()
            release_base.wait(5)
            return []

    class OwnerScheduler:
        # 仅线程编排替身：显式提供原公开runtime.agent协议；无claim/RuntimeDB，不构造产品Agent。
        runtime = SimpleNamespace(agent=SimpleNamespace(subagents=None))

        def prepare_tick(self, *, now=None, include_orphan_supervision=True, deadline=None):
            preparation_modes.append(include_orphan_supervision)
            return None

        def ready_thread_ids(self, *, now=None, limit=0, deadline=None):
            return ("thread-owner",)

        def tick_thread(self, thread_id, *, now=None):
            owner_ran.set()
            return []

    supervisor = object.__new__(_BackgroundMainSupervisor)
    # 绕过真实构造器的夹具也要绑定本实例原停止控制，不在生产补None兜底。
    supervisor._shutdown_control = BackgroundShutdown()
    supervisor._shutdown_control.bind(supervisor)
    supervisor._base_agent = SimpleNamespace(
        config=SimpleNamespace(
            background_owner_workers=2,
            owner_maintenance_scan_interval_seconds=60,
        ),
    )
    supervisor._base_scheduler = BlockingBaseScheduler()
    from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry
    supervisor._lane_retry = BackgroundLaneRetry()
    supervisor._owner_schedulers = {1: OwnerScheduler()}
    supervisor._executor = None
    supervisor._inflight = {}
    supervisor._next_curator_run_at = 0.0
    supervisor._curator_inflight = {}
    supervisor._heartbeat_path = None
    supervisor._next_heartbeat_at = 0.0
    # 空闲 owner 回收合同：无 owner 池时回收为 no-op，这里只测 tick 编排。
    supervisor._owner_pool = None
    supervisor._next_owner_retire_at = 0.0
    supervisor._maybe_seed_wake_pending_owners = lambda: None
    supervisor._sync_owner_schedulers = lambda: None
    supervisor._recover_active_watch_harvesters = lambda: None
    supervisor._run_due_curators = lambda: None  # curator 调度独立单测覆盖,这里只测 tick 编排

    try:
        assert supervisor.tick() is False
        assert base_started.wait(1)
        assert owner_ran.wait(1)
        assert ("base", "thread-base") in supervisor._inflight
        assert (1, "thread-owner") in supervisor._inflight
        assert preparation_modes == [False, False]
    finally:
        release_base.set()
        supervisor.shutdown()


def test_blocked_thread_does_not_starve_sibling_thread_for_same_owner() -> None:
    """One long TUI continuation cannot hold every local/main conversation."""
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor

    long_started = threading.Event()
    release_long = threading.Event()
    sibling_ran = threading.Event()

    class TwoThreadScheduler:
        # 仅线程编排替身：显式提供原公开runtime.agent协议；无claim/RuntimeDB，不构造产品Agent。
        runtime = SimpleNamespace(agent=SimpleNamespace(subagents=None))

        def prepare_tick(self, *, now=None, include_orphan_supervision=True, deadline=None):
            assert include_orphan_supervision is False
            return None

        def ready_thread_ids(self, *, now=None, limit=0, deadline=None):
            return ("thread-long", "thread-child-finished")

        def tick_thread(self, thread_id, *, now=None):
            if thread_id == "thread-long":
                long_started.set()
                release_long.wait(5)
            else:
                sibling_ran.set()
            return []

    supervisor = object.__new__(_BackgroundMainSupervisor)
    # 绕过真实构造器的夹具也要绑定本实例原停止控制，不在生产补None兜底。
    supervisor._shutdown_control = BackgroundShutdown()
    supervisor._shutdown_control.bind(supervisor)
    supervisor._base_agent = SimpleNamespace(
        config=SimpleNamespace(
            background_owner_workers=2,
            background_threads_per_owner=2,
            owner_maintenance_scan_interval_seconds=60,
        ),
    )
    supervisor._base_scheduler = TwoThreadScheduler()
    from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry
    supervisor._lane_retry = BackgroundLaneRetry()
    supervisor._owner_schedulers = {}
    supervisor._executor = None
    supervisor._inflight = {}
    supervisor._next_curator_run_at = 0.0
    supervisor._curator_inflight = {}
    supervisor._heartbeat_path = None
    supervisor._next_heartbeat_at = 0.0
    # 空闲 owner 回收合同：无 owner 池时回收为 no-op，这里只测 tick 编排。
    supervisor._owner_pool = None
    supervisor._next_owner_retire_at = 0.0
    supervisor._maybe_seed_wake_pending_owners = lambda: None
    supervisor._sync_owner_schedulers = lambda: None
    supervisor._recover_active_watch_harvesters = lambda: None
    supervisor._run_due_curators = lambda: None

    try:
        assert supervisor.tick() is False
        assert long_started.wait(1)
        assert sibling_ran.wait(1)
        assert ("base", "thread-long") in supervisor._inflight
        assert ("base", "thread-child-finished") in supervisor._inflight
    finally:
        release_long.set()
        supervisor.shutdown()


def test_scheduler_plans_each_pending_conversation_as_an_independent_lane() -> None:
    """Durable wakes from one owner retain both thread identities before submission."""

    class Store:
        def __init__(self):
            # 夹具补全：就绪扫描会查唤醒的毒丸尝试账（没有账就放行）；替身也得有这个属性，断言不动。
            self.wakes = SimpleNamespace(
                pending=self._fake_wakes_pending, attempts=SimpleNamespace(has_ledger=lambda _wake_id: False)
            )
            self.observations = SimpleNamespace(
                unhandled_requiring_main=self._fake_observations_unhandled_requiring_main
            )
            self.progress = SimpleNamespace(list_report=self._fake_progress_list_report)

        @staticmethod
        def _fake_wakes_pending(limit=0):
            return [
                WakeSignal(wake_signal_id="wake-a", thread_id="thread-a", reason="manual"),
                WakeSignal(wake_signal_id="wake-b", thread_id="thread-b", reason="manual"),
            ]

        @staticmethod
        def _fake_observations_unhandled_requiring_main(limit=0):
            return []

        @staticmethod
        def _fake_progress_list_report(enabled_only=True):
            return [], []

    scheduler = BackgroundMainAgentScheduler(
        {
            "runtime": SimpleNamespace(agent=SimpleNamespace(config=AgentConfig())),
            "store": Store(),
        }
    )

    assert scheduler.ready_thread_ids(now=20.0) == ("thread-a", "thread-b")


def test_prepare_tick_can_skip_inline_orphan_supervision(monkeypatch) -> None:
    """Gateway planning never waits for the independent reconciler's scan."""
    from agent_py_agent.agent.conversation import runtime

    scheduler = object.__new__(BackgroundMainAgentScheduler)
    scheduler.runtime = SimpleNamespace(agent=SimpleNamespace())
    scheduler._maybe_gc_ledger = lambda *, now: None
    scheduler._process_collaboration_cases = lambda *, now: None
    scheduler._enqueue_scheduler_runs = lambda *, now: None
    scheduler._reclaim_orphaned_attempts = lambda *, now: None
    scheduler._enqueue_unfinished_task_resume_wakes = lambda *, now: None
    calls: list[float] = []
    monkeypatch.setattr(
        runtime,
        "_maybe_supervise_orphans",
        lambda _scheduler, now: calls.append(now),
    )

    scheduler.prepare_tick(now=20.0, include_orphan_supervision=False)
    assert calls == []

    scheduler.prepare_tick(now=21.0)
    assert calls == [21.0]


def test_scheduler_does_not_plan_removed_polling_policy_as_a_thread_lane() -> None:
    """Retired model-poll policies cannot repeatedly occupy per-owner slots."""

    class Store:
        def __init__(self):
            # 夹具补全：就绪扫描会查唤醒的毒丸尝试账（没有账就放行）；替身也得有这个属性，断言不动。
            self.wakes = SimpleNamespace(
                pending=self._fake_wakes_pending, attempts=SimpleNamespace(has_ledger=lambda _wake_id: False)
            )
            self.observations = SimpleNamespace(
                unhandled_requiring_main=self._fake_observations_unhandled_requiring_main
            )
            self.progress = SimpleNamespace(list_report=self._fake_progress_list_report)

        @staticmethod
        def _fake_wakes_pending(limit=0):
            return []

        @staticmethod
        def _fake_observations_unhandled_requiring_main(limit=0):
            return []

        @staticmethod
        def _fake_progress_list_report(enabled_only=True):
            return [
                ProgressPolicy(
                    policy_id="removed-poll",
                    thread_id="thread-stale",
                    task_id="task-stale",
                    interval_seconds=30,
                    next_due_at=1.0,
                    metadata={"tool": "dispatch_supervision_auto"},
                )
            ], []

    scheduler = BackgroundMainAgentScheduler(
        {
            "runtime": SimpleNamespace(agent=SimpleNamespace(config=AgentConfig())),
            "store": Store(),
        }
    )

    assert scheduler.ready_thread_ids(now=20.0) == ()


def test_real_scheduler_runs_two_background_threads_for_same_owner(tmp_path) -> None:
    """The actual scheduler starts a sibling wake while the first model call is blocked."""
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor
    from agent_py_agent.cli.models import GatewayRunContext

    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()

    class BlockingFirstBackend:
        name = "blocking-first"

        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._calls = 0

        def generate(self, prompt: str, on_chunk=None, **_kwargs: object) -> ModelResponse:
            with self._lock:
                self._calls += 1
                call = self._calls
            if call == 1:
                first_started.set()
                release_first.wait(5)
            else:
                second_started.set()
            return ModelResponse(text=f"background-{call}", backend=self.name)

    agent = SimpleAgent(
        AgentConfig(
            enable_tools=False,
            memory_path="memory.jsonl",
            background_owner_workers=2,
            background_threads_per_owner=2,
        ),
        tmp_path,
    )
    agent.backend = BlockingFirstBackend()
    store = agent.conversation_store
    for suffix in ("a", "b"):
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": "local",
                "channel": "cli_chat",
                "channel_conversation_id": f"room-{suffix}",
                "channel_user_id": "local",
                "now": 10.0,
            }
        )
        observation = store.observations.append(
            {
                "thread_id": thread.thread_id,
                "event_type": "manual_wake",
                "summary": f"wake-{suffix}",
                "requires_main_agent": True,
                "now": 11.0,
            }
        )
        store.wakes.raise_signal(
            {
                "thread_id": thread.thread_id,
                "observation": observation,
                "reason": "manual_wake",
                "now": 11.0,
            }
        )

    supervisor = _BackgroundMainSupervisor(
        GatewayRunContext(
            agent=agent,
            paths=SimpleNamespace(),
            config_path=tmp_path / "config.yaml",
        )
    )
    supervisor._maybe_seed_wake_pending_owners = lambda: None
    supervisor._sync_owner_schedulers = lambda: None
    supervisor._recover_active_watch_harvesters = lambda: None
    supervisor._run_due_curators = lambda: None
    try:
        assert supervisor.tick() is False
        assert first_started.wait(1)
        assert second_started.wait(1)
        assert len(supervisor._active_threads_for_owner("base")) == 2
    finally:
        release_first.set()
        supervisor.shutdown()


def test_internal_signal_not_pushed_to_user():
    """唤醒多次时，运行态和子代理信号不能被当消息主动外呼给用户。"""
    from agent_py_agent.agent.conversation import leads_with_internal_signal
    assert leads_with_internal_signal("[RUN_TOOL_EVIDENCE_BLOCKED] {...}") is True
    assert leads_with_internal_signal("[RUN_NONBLOCKING_YIELD]\n{...}") is True
    assert leads_with_internal_signal("  [SUBAGENT_WAITING]") is True
    assert leads_with_internal_signal("① 13×17=221 ② √256=16 汇总给你") is False
    assert leads_with_internal_signal("好的,已经帮你处理完了") is False


def test_gateway_channel_hub_sends_registered_attachment_with_native_file_api(tmp_path) -> None:
    """结构化附件不降级成服务器路径文字，而是调用飞书原生文件接口。"""
    from agent_py_agent.agent.conversation import ChannelAttachment

    artifact = tmp_path / "report.xlsx"
    artifact.write_bytes(b"xlsx")
    service = DeliveryService(build_default_channel_registry(SimpleNamespace()))
    adapter = _RecordingFeishuAdapter()
    _register_recording_adapter(service, adapter)

    receipt = service.deliver(
        DeliveryContext(channel="feishu", target="ou_open_id_1", mode="proactive"),
        ReplyEnvelope(
            attachments=(
                ChannelAttachment(
                    artifact_id="weekly_report",
                    path=str(artifact),
                    name=artifact.name,
                    kind="xlsx",
                    sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                    size_bytes=artifact.stat().st_size,
                    owner_root=str(tmp_path),
                ),
            ),
        )
    )

    assert receipt.delivery_status == "sent"
    assert receipt.attachment_ids == ("weekly_report",)
    assert adapter.sent == []
    assert adapter.files == [("ou_open_id_1", artifact)]


# ---------- 断裂A 硬护栏:请求路(worker)与后台值守(supervisor)对同一 owner 必须解析到同一磁盘会话库 ----------

def test_worker_and_supervisor_pools_resolve_identical_conversation_store_root(tmp_path) -> None:
    """真机 KeyError('unknown conversation thread') 的第一嫌疑是「两路 base agent 各建 owner 池 →
    同一 owner 的 conversation_store 落到不同磁盘目录」。这里用**两个独立 base agent**(生产实况:
    worker 与 supervisor 各自 make_agent、各自 owner 池)证明:同一 owner 解析出的会话库根**完全一致**,
    supervisor 池看得见 worker 建的线程,且跨池 claim→renew 全程无 KeyError。锁住这条一致性不许回退。"""
    from agent_py_agent.agent.gateway_parts.request_worker import _owner_pool

    def base_config() -> AgentConfig:
        return AgentConfig(
            enable_tools=False, memory_path="memory.jsonl",
            gateway_per_user_owner_scoping=True, my_agent_home=str(tmp_path / "home"),
        )

    root = tmp_path / "ws"
    owner = OwnerIdentity.provider_user("feishu", "u1")

    # 两个独立 base agent + 各自独立 owner 池(等价于生产里 worker 线程与 supervisor 线程各建各的)。
    base_worker = SimpleAgent(base_config(), root)
    base_super = SimpleAgent(base_config(), root)
    scoped_worker = _owner_pool(base_worker).get(owner)
    scoped_super = _owner_pool(base_super).get(owner)

    assert scoped_worker is not scoped_super  # 不同实例(线程隔离)
    worker_root = Path(scoped_worker.conversation_store.storage.root).resolve()
    super_root = Path(scoped_super.conversation_store.storage.root).resolve()
    assert worker_root == super_root  # 同一磁盘会话库

    # worker 建线程 + claim;supervisor 池(独立实例、同磁盘根)看得见并能跨池续租,全程无 KeyError。
    worker_store = scoped_worker.conversation_store
    super_store = scoped_super.conversation_store
    thread = worker_store.threads.get_or_create(
        {"canonical_user_id": "u1", "channel": "feishu", "channel_conversation_id": "chat-1", "channel_user_id": "ou_open_id_1", "now": 10.0}
    )
    assert super_store.threads.load(thread.thread_id) is not None
    claim = super_store.claims.acquire({"thread_id": thread.thread_id, "reason": "wake_signal", "lease_seconds": 30, "now": 20.0})
    assert claim is not None
    renewed = super_store.claims.renew({"thread_id": thread.thread_id, "claim_id": claim["claim_id"], "lease_seconds": 30, "now": 21.0})
    assert renewed is not None


# LLM: 使用临时owner的真实进程与会话存储，只合成持久记录，不启动、查询或停止主机真实任务。
# 函数用途: 给巡检性能回归提供准确收件地址和可验证的完成回执。
def _completion_churn_case(tmp_path, status='exited'):
    from agent_py_agent.agent.conversation import process_events
    from agent_py_agent.agent.tooling.process_registry import BackgroundProcess
    from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope
    from agent_py_agent.agent.tooling.process_session_records import (
        LEGACY_PROCESS_SESSION_SCHEMA,
        PROCESS_SESSION_SCHEMA,
    )
    from agent_py_agent.agent.tooling.process_session_store import (
        ProcessSessionStore,
        process_session_store_root,
    )

    owner = tmp_path / 'owner'
    store = ConversationStore(owner / 'conversations')
    thread = store.threads.get_or_create({'canonical_user_id': 'local', 'channel': 'tui', 'channel_conversation_id': 'room'})
    agent = SimpleNamespace(conversation_store=store, home_paths=SimpleNamespace(owner_home_dir=owner), config=AgentConfig())
    target = {'store_root': str(store.storage.root), 'thread_id': thread.thread_id, 'task_id': 'task-churn', 'run_id': 'run-churn'}
    root = process_session_store_root(owner, owner)
    record = BackgroundProcess('bg-churn', 'synthetic', 99999999, 1.0, status=status, exit_code=0, pid_birth_token='synthetic',
        access_scope=ProcessAccessScope('local', thread.thread_id, str(owner)), completion_target=target,
        output_file=str(tmp_path / 'process.log'))
    record.persisted_snapshot = {'schema': LEGACY_PROCESS_SESSION_SCHEMA}
    authority = ProcessSessionStore(root)
    payload = record.to_record()
    if status == 'unknown':
        payload.update(schema=PROCESS_SESSION_SCHEMA, revision=0, activation_scope=None, retain_until_consumed=False,
            execution_scope={'owner_home': str(owner), 'thread_id': thread.thread_id, 'root_task_id': 'task-churn',
                'run_id': 'run-churn', 'attempt_id': 'attempt-churn'},
            launcher_pid=99999997, launcher_birth_token='synthetic-launcher', child_pid=99999998,
            child_pid_birth_token='synthetic-child', reserved_at=1.0, child_launch_started=True,
            handoff_confirmed=True, stop_requested=False, exit_code=None, finished_at=None)
    authority.write(payload)
    return process_events, agent, authority


def test_persisted_unknown_process_does_not_refresh_status_each_tick(tmp_path, monkeypatch):
    events, agent, authority = _completion_churn_case(tmp_path, 'unknown')
    calls = []
    registry = SimpleNamespace(status=lambda session_id, **kwargs: calls.append(session_id) or {'status': 'unknown'})
    monkeypatch.setattr(events, 'process_registry', registry)
    assert events.reconcile_process_completions(agent) == 0
    assert events.reconcile_process_completions(agent) == 0
    assert calls == []
    assert authority.load('bg-churn').record['status'] == 'unknown'
    assert not agent.conversation_store.wakes.pending(limit=0)


def test_native_process_completion_refresh_never_reads_log_tail(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import process_registry as registry_module

    events, agent, authority = _completion_churn_case(tmp_path)
    monkeypatch.setattr(events, 'process_registry', registry_module.ProcessRegistry())
    tail_reads = []
    monkeypatch.setattr(registry_module, '_read_log_tail', lambda *args:
        tail_reads.append(args) or registry_module.ProcessLogTail())
    assert events.reconcile_process_completions(agent) == 1
    assert events.reconcile_process_completions(agent) == 0
    assert tail_reads == []
    signals = agent.conversation_store.wakes.pending(limit=0)
    assert len(signals) == 1
    assert authority.load('bg-churn').record['completion_notice_id'] == signals[0].wake_signal_id


@pytest.mark.parametrize('replacement', ['instance', 'class', 'stub'])
def test_process_completion_preserves_patched_status_contract(tmp_path, monkeypatch, replacement):
    from agent_py_agent.agent.tooling.process_registry import ProcessRegistry

    events, agent, _authority = _completion_churn_case(tmp_path)
    state = {'status': 'running'}
    calls = []

    # LLM: 有意让status与盘上exited不同，以检测产品是否绕开替身合同。
    # 函数用途: 验证实例、类方法和外部替身三种status替换都继续被调用。
    def status(*args, **kwargs):
        calls.append(args[-1])
        return dict(state)

    registry = ProcessRegistry()
    if replacement == 'instance':
        monkeypatch.setattr(registry, 'status', status)
    elif replacement == 'class':
        monkeypatch.setattr(ProcessRegistry, 'status', status)
    else:
        registry = SimpleNamespace(status=status)
    monkeypatch.setattr(events, 'process_registry', registry)
    assert events.reconcile_process_completions(agent) == 0
    assert not agent.conversation_store.wakes.pending(limit=0)
    state['status'] = 'exited'
    assert events.reconcile_process_completions(agent) == 1
    assert calls == ['bg-churn', 'bg-churn']


# LLM: 规划连接按owner跨拍复用，但提交前必须解除Context；异常隔离、关闭开关和停机均不能泄漏物理连接。
# 函数用途: 验证连续两拍只建每owner一条连接，直到停机或禁用复用才关闭。
@pytest.mark.usefixtures("sqlite_cache_room")
@pytest.mark.parametrize('failure_stage', ['', 'prepare', 'ready'])
def test_thread_tick_planning_reuses_sqlite_and_releases_scope(tmp_path, failure_stage):
    from agent_py_agent.agent.io import sqlite_scope
    from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor

    database = tmp_path / 'runtime.db'
    initial = sqlite3.connect(database)
    initial.execute('PRAGMA journal_mode=WAL').fetchone()
    initial.close()
    connections, failures, submitted_scopes = [], [], []

    # LLM: 真实SQLite物理连接计数，不替换产品scope；只读SELECT不改业务数据。
    # 函数用途: 为一次规划中的多次短查询提供可复核的连接开关计数。
    def connect():
        connection = sqlite3.connect(database, factory=sqlite_scope.sqlite_connection_factory())
        connections.append(connection)
        return connection

    # LLM: 复用产品scoped_connection借用协议，所有游标与连接由原实现关闭。
    # 函数用途: 模拟规划阶段相邻的十一条真实SQLite查询。
    def queries():
        for _ in range(11):
            with sqlite_scope.scoped_connection(database, False, connect) as connection:
                assert connection.execute('SELECT 1').fetchone()[0] == 1

    # LLM: 只有规划业务是替身，数据库与scope均为真实实现；第一owner可在任一阶段失败。
    # 类用途: 捕获作用域缺失和异常后owner隔离，不启动后台模型线程。
    class Scheduler:
        # LLM: 初始化规划测试调度器替身并记录是否在第一 owner 注入异常。
        # 函数用途: 构造可控失败阶段的 Scheduler 替身。
        def __init__(self, fail=False):
            self.fail = fail

        # LLM: 模拟 prepare_tick 阶段的十一次数据库查询并按 failure_stage 抛出异常。
        # 函数用途: 验证 prepare_tick 处于连接复用作用域且异常不泄漏作用域。
        def prepare_tick(self, *, now, include_orphan_supervision, deadline=None):
            assert include_orphan_supervision is False
            queries()
            if self.fail and failure_stage == 'prepare':
                failures.append('prepare')
                raise ValueError('synthetic planning failure')

        # LLM: 模拟 ready_thread_ids 阶段的十一次数据库查询并按 failure_stage 抛出异常。
        # 函数用途: 验证与 prepare_tick 共享同一连接作用域。
        def ready_thread_ids(self, **kwargs):
            queries()
            if self.fail and failure_stage == 'ready':
                failures.append('ready')
                raise ValueError('synthetic ready failure')
            return ()

    supervisor = object.__new__(_BackgroundMainSupervisor)
    supervisor._base_agent = SimpleNamespace(
        config=SimpleNamespace(
            background_owner_workers=2,
            background_threads_per_owner=2,
        )
    )
    supervisor._base_scheduler = Scheduler(fail=True)
    supervisor._owner_schedulers = {'other': Scheduler()}
    supervisor._inflight = {}
    supervisor._lane_retry = BackgroundLaneRetry()
    supervisor._submit_thread_candidates = lambda *args, **kwargs: submitted_scopes.append(sqlite_scope._SQLITE_ACTIVE_SCOPE.get())
    supervisor._submit_ready_thread_ticks()
    assert len(connections) == 2
    assert submitted_scopes == [None]
    assert sqlite_scope._SQLITE_ACTIVE_SCOPE.get() is None
    supervisor._submit_ready_thread_ticks()
    assert len(connections) == 2
    assert submitted_scopes == [None, None]
    assert failures == ([failure_stage, failure_stage] if failure_stage else [])
    retained = list(connections)
    for connection in retained:
        assert connection.execute('SELECT 1').fetchone()[0] == 1
    supervisor._shutdown_control = SimpleNamespace(stop=lambda: None, wait=lambda: None)
    supervisor._executor = supervisor._curator_executor = None
    supervisor.shutdown()
    for connection in retained:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute('SELECT 1')


def test_process_completion_status_patch_before_import_is_not_bypassed():
    import subprocess
    import sys

    code = '''
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.tooling.process_registry import ProcessRegistry
calls = []
def status(self, session_id, **kwargs):
    calls.append(session_id)
    return {"status": "running"}
ProcessRegistry.status = status
name = "agent_py_agent.agent.conversation.process_events"
sys.modules.pop(name, None)
events = importlib.import_module(name)
events.process_registry = ProcessRegistry()
events.process_registry.get = lambda *args, **kwargs: SimpleNamespace(status="exited")
result = events._process_completion_status("bg-preimport", Path.cwd())
assert result == {"status": "running"}, (result, calls)
assert calls == ["bg-preimport"], calls
'''
    result = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
