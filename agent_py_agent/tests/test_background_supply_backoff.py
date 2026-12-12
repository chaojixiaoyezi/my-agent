"""网关后台消费循环遇临时供应断供与额度墙的分流单测。

真机实锤场景:短期限流可退避自愈；套餐额度耗尽原地重试无效，必须只通知一次并等待人工恢复。

新行为(撤修复即 FAIL):
- 临时供应错按会话吸收，其他会话照常消费；信号留 pending 并指数退避；
- 套餐额度墙不进入自动退避，而由同一主代理通道发一次系统兜底并停止重打模型；
- 临时供应恢复后自动续跑；额度墙等待显式人工恢复；
- 非供应错(真程序 bug)照旧上抛,不掩盖。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.errors import (
    ProviderQuotaExhaustedError,
    ProviderTransientError,
)
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    ConversationStore,
    FakeDeliveryService,
)
from agent_py_agent.agent.conversation.background_supply_backoff import (
    ProviderSupplyBackoff,
    consume_with_supply_guard,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig


class _RateLimitedThenHealthyBackend:
    """前 fail_times 次调用抛 429(ProviderTransientError),之后返回正常响应。"""

    name = "rate-limited"

    def __init__(self, fail_times: int = 10**9):
        self.fail_times = fail_times
        self.calls = 0

    def generate(self, prompt: str, on_chunk=None, **_kwargs: object) -> ModelResponse:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ProviderTransientError('HTTP 429: rate_limit_error "已达到 Token Plan 用量上限"')
        return ModelResponse(text="供应已恢复,后台轮续跑并汇报了进展。", backend=self.name)


class _CrashingBackend:
    name = "crashing"

    def generate(self, prompt: str, on_chunk=None, **_kwargs: object) -> ModelResponse:
        raise RuntimeError("real programmer bug")


class _QuotaExhaustedThenHealthyBackend:
    """若系统错误地自动重试，第二次会成功，从而让测试立即暴露。"""

    name = "quota-exhausted-then-healthy"

    def __init__(self) -> None:
        self.calls = 0

    def generate(self, prompt: str, on_chunk=None, **_kwargs: object) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            raise ProviderQuotaExhaustedError("HTTP 429: insufficient_quota")
        return ModelResponse(text="切换供应后已继续。", backend=self.name)


@pytest.fixture(autouse=True)
def _no_auto_resume_delays(monkeypatch):
    """turn 内 auto_resume 短链不是本测试对象:清空延迟表让 429 直接上抛到消费循环。"""
    from agent_py_agent.agent.agent_core import provider_transient_auto_resume

    monkeypatch.setattr(
        provider_transient_auto_resume, "provider_transient_retry_delays", lambda _policy=None: ()
    )


@pytest.fixture
def _two_second_supply_outage(monkeypatch):
    """让供应守卫和唤醒记账跟随同一个由测试推进的单调时钟。"""
    from agent_py_agent.agent.conversation import background_supply_backoff, wake_attempt_tracking

    backend = _RateLimitedThenHealthyBackend(fail_times=1)
    generate = backend.generate
    elapsed = 0.0

    def generate_with_elapsed_time(*args, **kwargs):
        nonlocal elapsed
        try:
            return generate(*args, **kwargs)
        except ProviderTransientError:
            elapsed += 2.0
            raise

    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(backend, "generate", generate_with_elapsed_time)
    monkeypatch.setattr(background_supply_backoff, "time", clock)
    monkeypatch.setattr(wake_attempt_tracking, "time", clock)
    return backend


def _scheduler(tmp_path, backend):
    agent = SimpleAgent(AgentConfig(enable_tools=False, memory_path="memory.jsonl"), tmp_path)
    agent.backend = backend
    store = ConversationStore(tmp_path / "conversations")
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=FakeDeliveryService())
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store, "claim_ttl_seconds": 30})
    return store, scheduler


def _thread_with_wake_signal(store, *, user: str, conversation: str, now: float) -> str:
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": user,
            "channel": "internal",
            "channel_conversation_id": conversation,
            "channel_user_id": user,
            "now": now,
        }
    )
    observation = store.observations.append(
        {
            "thread_id": thread.thread_id,
            "event_type": "subagent_runner_finished",
            "summary": "子代理已完成,请整合。",
            "urgency": "normal",
            "requires_main_agent": False,
            "now": now,
        }
    )
    store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "observation": observation,
            "reason": "subagent_runner_finished",
            "now": now,
        }
    )
    return thread.thread_id


def test_supply_outage_does_not_break_tick_and_other_threads_still_consume(tmp_path, capsys) -> None:
    """撤修复即 FAIL:429 中断整个 tick,B 会话被队头阻塞、tick 直接抛异常。"""
    backend = _RateLimitedThenHealthyBackend(fail_times=1)
    store, scheduler = _scheduler(tmp_path, backend)
    thread_a = _thread_with_wake_signal(store, user="user-a", conversation="conv-a", now=10.0)
    thread_b = _thread_with_wake_signal(store, user="user-b", conversation="conv-b", now=11.0)

    reports = scheduler.tick(now=20.0)  # A 撞 429 被吸收;B 照常消费

    assert backend.calls == 2
    assert [report.thread_id for report in reports] == [thread_b]
    pending = {signal.thread_id for signal in store.wakes.pending()}
    assert thread_a in pending  # A 的信号留 pending,不被标记消费、不丢
    assert thread_b not in pending
    printed = capsys.readouterr().out
    assert "[gateway-supply-backoff]" in printed
    assert "provider_supply_backoff" in printed
    assert "ProviderTransientError" in printed


def test_supply_backoff_throttles_retry_then_auto_resumes_after_recovery(
    tmp_path, capsys, _two_second_supply_outage
) -> None:
    """断供期指数退避(不秒级猛打),供应恢复后到点自动续跑,全程无人肉干预。"""
    backend = _two_second_supply_outage
    store, scheduler = _scheduler(tmp_path, backend)
    thread_id = _thread_with_wake_signal(store, user="user-a", conversation="conv-a", now=10.0)

    assert scheduler.tick(now=100.0) == []  # 撞 429,进退避
    assert backend.calls == 1
    assert scheduler.ready_thread_ids(now=101.0) == ()  # 就绪扫描必须共享消费时登记的冷却
    assert scheduler.tick(now=101.0) == []  # 退避窗内(30s):不打模型
    assert backend.calls == 1
    assert store.wakes.pending()  # 信号还在等

    assert scheduler.ready_thread_ids(now=131.0) == ()  # 失败发生于 102，冷却到 132
    assert scheduler.ready_thread_ids(now=132.0) == (thread_id,)
    reports = scheduler.tick(now=132.0)  # 到点自动重试;供应已恢复 → 续跑

    assert backend.calls == 2
    assert [report.thread_id for report in reports] == [thread_id]
    assert store.wakes.pending() == []  # 消费完成
    printed = capsys.readouterr().out
    assert "provider_supply_resumed" in printed


def test_quota_exhaustion_sends_one_system_fallback_and_does_not_retry_model(
    tmp_path,
    capsys,
) -> None:
    backend = _QuotaExhaustedThenHealthyBackend()
    store, scheduler = _scheduler(tmp_path, backend)
    thread_id = _thread_with_wake_signal(
        store,
        user="quota-user",
        conversation="quota-conversation",
        now=10.0,
    )

    reports = scheduler.tick(now=100.0)
    assert backend.calls == 1
    assert len(reports) == 1
    assert reports[0].reason == "provider_quota_exhausted"
    assert reports[0].wake_handled is True
    assert "额度耗尽" in reports[0].response
    assert store.wakes.pending() == []

    assert scheduler.tick(now=101.0) == []
    assert backend.calls == 1
    assert scheduler.tick(now=131.0) == []
    assert backend.calls == 1
    printed = capsys.readouterr().out
    assert "provider_supply_backoff" not in printed
    assert reports[0].thread_id == thread_id


def test_due_progress_policy_survives_outage_and_resumes(
    tmp_path, _two_second_supply_outage
) -> None:
    """盯守判读走 progress policy 路(真机 1.9 冻死的主场景):断供期 policy 留 due,恢复后自动续跑。"""
    backend = _two_second_supply_outage
    store, scheduler = _scheduler(tmp_path, backend)
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "user-1",
            "channel": "internal",
            "channel_conversation_id": "conv-1",
            "channel_user_id": "user-1",
            "now": 10.0,
        }
    )
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-1", "goal": "盯守判读", "now": 11.0})
    store.progress.create(
        {"thread_id": thread.thread_id, "task_id": "task-1", "interval_seconds": 60, "now": 12.0}
    )

    assert scheduler.tick(now=80.0) == []  # 到点判读撞 429:吸收进退避,policy 不推进
    assert backend.calls == 1

    assert scheduler.tick(now=111.0) == []  # 失败发生于 82，冷却到 112
    assert backend.calls == 1
    reports = scheduler.tick(now=112.0)  # 退避到点重试,供应已恢复

    assert backend.calls == 2
    assert len(reports) == 1
    assert reports[0].thread_id == thread.thread_id


def test_non_supply_error_still_raises_out_of_tick(tmp_path) -> None:
    """不回归:真程序 bug 不吸收、照旧上抛走 [gateway-loop-error] 兜底,不掩盖。"""
    store, scheduler = _scheduler(tmp_path, _CrashingBackend())
    _thread_with_wake_signal(store, user="user-a", conversation="conv-a", now=10.0)

    with pytest.raises(RuntimeError, match="real programmer bug"):
        scheduler.tick(now=20.0)


def test_backoff_anchors_at_failure_time_not_tick_start(monkeypatch) -> None:
    """真机演练实锤回归锁:turn 内 auto_resume 短链自己要跑几分钟,退避若锚在 tick 起点,
    next_attempt_at 在 turn 结束时早已过期 → 退避形同虚设、下一 poll 立刻猛打。
    锚点必须=tick 时刻+turn 实际耗时。"""
    import agent_py_agent.agent.conversation.background_supply_backoff as supply_module

    clock = {"v": 1000.0}
    monkeypatch.setattr(supply_module.time, "monotonic", lambda: clock["v"])
    backoff = ProviderSupplyBackoff(base_seconds=30.0, max_seconds=900.0)

    def slow_failing_turn():
        clock["v"] += 100.0  # turn 实际耗时 100s(约等于 auto_resume 链长)
        raise ProviderTransientError("HTTP 429: rate_limit_error")

    assert consume_with_supply_guard(backoff, "t", 50.0, slow_failing_turn) is None

    # 失败锚点 = 50(tick 时刻)+100(turn 耗时)=150,next_attempt=180。
    assert backoff.should_attempt("t", now=179.0) is False  # 锚在 tick 起点的话这里已放行(50+30=80)
    assert backoff.should_attempt("t", now=180.0) is True


def test_provider_supply_backoff_delays_are_exponential_and_capped() -> None:
    """退避可核算:30→60→120→240→480→900 封顶;成功清零后从头开始。"""
    backoff = ProviderSupplyBackoff(base_seconds=30.0, max_seconds=900.0)

    delays = [backoff.record_failure("t", now=0.0)["retry_delay_seconds"] for _ in range(7)]
    assert delays == [30.0, 60.0, 120.0, 240.0, 480.0, 900.0, 900.0]
    assert backoff.should_attempt("t", now=899.0) is False
    assert backoff.should_attempt("t", now=900.0) is True
    assert backoff.should_attempt("other-thread", now=0.0) is True  # 按会话隔离

    assert backoff.clear_cooldown("t") == 7
    assert backoff.record_failure("t", now=0.0)["retry_delay_seconds"] == 30.0


def test_no_report_preserves_backoff_but_false_report_clears_it() -> None:
    backoff = ProviderSupplyBackoff()
    backoff.record_failure("t", now=0.0)

    assert consume_with_supply_guard(backoff, "t", 30.0, lambda: None) is None
    assert backoff.record_failure("t", now=30.0)["consecutive_failures"] == 2

    assert consume_with_supply_guard(backoff, "t", 90.0, lambda: False) is False
    assert backoff.record_failure("t", now=90.0)["consecutive_failures"] == 1


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_sustained_supply_outage_notifies_owner_once_then_recovers(tmp_path, monkeypatch, channel):
    from agent_py_agent.agent.conversation import background_supply_backoff
    from agent_py_agent.agent.conversation.message_stream import read_background_response_page
    from agent_py_agent.agent.scheduler.monitor_attention import clock_text
    from agent_py_agent.agent.settings import model_profiles

    monkeypatch.setattr(background_supply_backoff, "time", SimpleNamespace(monotonic=lambda: 0.0))
    local = channel == "tui"
    user = "main" if local else "ou_synthetic"
    config = AgentConfig(
        enable_tools=False, enable_plugins=False, model_backend="echo", my_agent_home=str(tmp_path / "home"),
        my_agent_owner_provider="local" if local else "feishu",
        my_agent_owner_kind="main" if local else "user", my_agent_owner_id=user,
    )
    agent = SimpleAgent(config, tmp_path)
    backend = _RateLimitedThenHealthyBackend(fail_times=7)
    agent.backend = backend
    channels = FakeDeliveryService()
    store = agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    thread = store.threads.get_or_create({
        "canonical_user_id": user, "channel": channel, "channel_user_id": user,
        "owner_id": agent.home_paths.owner_id, "channel_conversation_id": "conversation-test", "now": 1.0,
    })
    task_id = "task-synthetic"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "不应发出的内部目标",
                      "work_name": "每日简报", "now": 2.0})

    def routes(agent, operation, payload, **kwargs):
        assert operation == "list" and kwargs["read_only"] and kwargs["thread_id"] == thread.thread_id
        return {"selected": "current", "profiles": [
            {"id": "current", "available": True}, {"id": "second", "available": not local},
        ]}

    monkeypatch.setattr(model_profiles, "execute_model_profile_operation", routes)

    def wake(now):
        store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": task_id,
                                  "reason": "subagent_runner_finished", "now": now})

    def notices():
        if local:
            page, _, ok = read_background_response_page(store, thread.thread_id)
            assert ok
            return [row["content"] for row in page if "模型服务" in row["content"]]
        sent = channels.adapter(channel).sent_messages
        assert all(row.target == user and row.thread_id == thread.thread_id for row in sent)
        return [row.content for row in sent if "模型服务" in row.content]

    start = 1000.0
    wake(3.0)
    for delta in (0, 180, 400, 750, 1250):
        assert scheduler.tick(now=start + delta) == []
    assert backend.calls == 5 and notices() == []
    assert scheduler.tick(now=start + 1800) == []
    assert backend.calls == 6 and store.wakes.pending()
    assert len(notices()) == 1
    warning = notices()[0]
    assert "每日简报" in warning and clock_text(start) in warning
    assert "连接不上" in warning and "ProviderTransientError" not in warning and "HTTP" not in warning and "Token Plan" not in warning
    assert "内部目标" not in warning and "15 分钟" in warning and "自动重试" in warning
    assert "停止" in warning and "不用回复" in warning and ("切换" in warning) == (not local)

    assert scheduler.tick(now=start + 2699) == [] and backend.calls == 6
    assert scheduler.tick(now=start + 2700) == [] and backend.calls == 7
    assert notices() == [warning]
    assert len(scheduler.tick(now=start + 3600)) == 1 and backend.calls == 8
    assert not store.wakes.pending()
    assert len(notices()) == 2 and "已恢复" in notices()[1] and "每日简报" in notices()[1]
    assert scheduler.tick(now=start + 3601) == [] and len(notices()) == 2


def test_notice_thresholds_are_joint_and_reset_per_thread():
    backoff = ProviderSupplyBackoff()
    sent = []

    def notify(notice):
        sent.append(notice)
        return "测试任务"

    for tick in (0, 30, 90, 210, 450, 930):
        backoff.record_failure("fast", tick, route_key="route-fast", notify=notify)
    for tick in (0, 900, 1800, 2700, 3600):
        backoff.record_failure("slow", tick, route_key="route-slow", notify=notify)
    assert not sent  # 六次但不足半小时；或已过半小时但不足六次。
    backoff.recover_route("route-slow", notify)
    assert backoff.clear_cooldown("slow") == 5 and not sent
    backoff.record_failure("fast", 1830, route_key="route-fast", notify=notify)
    assert len(sent) == 1 and sent[0].first_failure_at == 0
    backoff.recover_route("route-fast", notify)
    assert backoff.clear_cooldown("fast") == 7
    assert len(sent) == 2 and sent[1].recovered_label == "测试任务"
    assert sent[0].outage_id == sent[1].outage_id
    for tick in (3000, 3400, 3800, 4200, 4600, 5100):
        backoff.record_failure("fast", tick, route_key="route-fast", notify=notify)
    assert len(sent) == 3 and sent[-1].first_failure_at == 3000
    assert not sent[-1].recovered and sent[-1].outage_id != sent[0].outage_id


def test_notice_failure_retries_same_key_without_breaking_cooldown_or_faking_recovery():
    backoff = ProviderSupplyBackoff()
    attempts = []

    def notify(notice):
        attempts.append(notice)
        if len(attempts) == 1:
            raise OSError("合成投递错误")
        return "测试任务"

    for tick in range(0, 5400, 900):
        backoff.record_failure("t", tick, task_id="original", route_key="route-t", notify=notify)
    assert len(attempts) == 1 and not backoff.should_attempt("t", 5399)
    backoff.record_failure("t", 5400, task_id="another", route_key="route-t", notify=notify)
    assert len(attempts) == 2 and attempts[0] == attempts[1] and attempts[1].task_id == "original"
    assert consume_with_supply_guard(backoff, "t", 6300, lambda: None, notify=notify) is None
    quota = SimpleNamespace(reason="provider_quota_exhausted")
    assert consume_with_supply_guard(backoff, "t", 6300, lambda: quota, notify=notify) is quota
    assert len(attempts) == 2  # 额度墙不是恢复。
    # 额度报告也不能丢掉先前已送达的断供事件；只有明确的模型成功才收尾。
    backoff.recover_route("route-t", notify)
    assert backoff.clear_cooldown("t") == 0
    assert len(attempts) == 3 and attempts[-1].recovered
    for tick in range(7200, 12600, 900):
        backoff.record_failure("t", tick, route_key="route-t", notify=lambda event: "")
    backoff.recover_route("route-t", notify)
    assert backoff.clear_cooldown("t") == 6 and len(attempts) == 3


def test_long_outage_does_not_overflow_or_repeat_notice():
    backoff = ProviderSupplyBackoff()
    sent = []

    def notify(notice):
        sent.append(notice)
        return "测试任务"

    for index in range(1100):
        payload = backoff.record_failure("t", index * 900.0, route_key="route-t", notify=notify)
    assert payload["consecutive_failures"] == 1100 and payload["retry_delay_seconds"] == 900
    assert len(sent) == 1
