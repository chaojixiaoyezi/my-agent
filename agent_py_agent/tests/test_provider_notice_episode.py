"""Owner-local synthetic outages; no provider, adapter or gateway."""
from functools import partial
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import model_request_selection as selection
from agent_py_agent.agent.backends.errors import ProviderTimeoutError, ProviderTransientError
from agent_py_agent.agent.conversation import ConversationStore, background_delivery, runtime
from agent_py_agent.agent.conversation import background_supply_backoff as supply
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.settings import model_profiles, model_scope


@pytest.fixture(params=["tui", "feishu"])
def case(request, tmp_path, monkeypatch):
    channel = request.param
    owner = "local/main" if channel == "tui" else "feishu/user/synthetic"
    store = ConversationStore(tmp_path / channel)
    agent = NS(conversation_store=store, home_paths=NS(owner_id=owner),
               config=NS(model_backend="echo", model_name="demo", api_base=""))
    scheduler = NS(runtime=NS(agent=agent, channels=object()), store=store)
    model = NS(selection_source="thread", resolved_profile_id="primary", revision=1)
    sent, lookups = [], []
    names = {str(i): "简报" + str(i) for i in range(8)}
    threads = {str(i): NS(thread_id=str(i), owner_id=owner, title="", metadata={}) for i in range(8)}
    chats = {key: "chat-a" if key != "7" else "chat-b" for key in threads}

    def route(agent, job, *, decision):
        key = job["thread_id"]
        return threads[key], channel, chats[key], chats[key]

    def deliver(store, service, thread, context, text, metadata):
        sent.append((context.target, text, context.idempotency_key))
        return "sent"

    def profiles(agent, operation, payload, **kwargs):
        lookups.append(kwargs["thread_id"])
        return {"selected": "primary", "profiles": []}

    monkeypatch.setattr(model_scope, "current_model_selection", lambda agent: model)
    monkeypatch.setattr(model_profiles, "execute_model_profile_operation", profiles)
    monkeypatch.setattr(background_delivery, "attention_route", route)
    monkeypatch.setattr(background_delivery, "resolve_delivery_channels", lambda *a: object())
    monkeypatch.setattr(background_delivery, "deliver_thread_attention", deliver)
    monkeypatch.setattr(store.threads, "load", threads.get)
    monkeypatch.setattr(store.tasks, "link_report", lambda thread, task: (NS(work_name=names.get(task, "")), None))
    monkeypatch.setattr(supply, "time", NS(monotonic=lambda: 0.0))
    notify = partial(runtime._send_supply_notice, scheduler)
    params = NS(source="background_main_agent")
    state = NS(agent=agent, model=model, sent=sent, notify=notify, threads=threads, lookups=lookups,
               scheduler=scheduler, restart=lambda: runtime._supply_backoff_from_agent(agent))
    state.backoff = state.restart()

    def fail(index, thread="0", error=None):
        def sample():
            exc = error or ProviderTransientError("synthetic", status_code=503)
            selection.record_background_outage(agent, params, exc)
            raise exc

        supply.consume_with_supply_guard(state.backoff, thread, 100 + index * 900, sample,
                                         task_id=thread, notify=state.notify)

    def settle(index, *, sampled=False):
        def run():
            if sampled:
                selection.record_background_success(agent, params)
            return NS(reason="completed")

        supply.consume_with_supply_guard(state.backoff, "0", 100 + index * 900, run, notify=state.notify)

    state.fail, state.settle = fail, settle
    return state


def test_only_accepted_sample_on_failed_route_recovers(case):
    for i in range(6):
        case.fail(i)
    assert len(case.sent) == 1
    case.settle(6)
    assert len(case.sent) == 1
    case.model.resolved_profile_id = "alternate"
    case.settle(7, sampled=True)
    assert len(case.sent) == 1
    case.model.resolved_profile_id = "primary"
    case.settle(8, sampled=True)
    assert len(case.sent) == 2 and "已恢复" in case.sent[1][1]
    for i in range(9, 15):
        case.fail(i)
    assert len(case.sent) == 3 and case.sent[0][2] != case.sent[2][2]


def test_chat_local_names_and_single_claim_even_during_delivery(case):
    for i in range(5):
        case.fail(i, str(i))
    original = case.notify

    def interleaved(notice):
        case.notify = original
        case.fail(5, "5")
        return original(notice)

    case.notify = interleaved
    case.fail(5, "0")
    case.fail(6, "6")
    case.fail(7, "7")
    assert len(case.sent) == 2
    a, b = case.sent
    assert a[0] == "chat-a" and all("简报" + str(i) in a[1] for i in range(3))
    assert "等 5 项" in a[1] and "简报3" not in a[1] and "简报7" not in a[1]
    assert b[0] == "chat-b" and "简报7" in b[1] and "简报0" not in b[1] and b[2] != a[2]
    case.settle(8, sampled=True)
    assert sorted(row[0] for row in case.sent[2:] if "已恢复" in row[1]) == ["chat-a", "chat-b"]


def test_restart_before_and_after_notice(case):
    from agent_py_agent.agent.scheduler.monitor_attention import clock_text

    for i in range(5):
        case.fail(i)
    case.backoff = case.restart()
    case.model.revision += 1
    case.fail(5)
    assert len(case.sent) == 1 and clock_text(100) in case.sent[0][1]
    case.backoff = case.restart()
    for i in range(6, 13):
        case.fail(i)
    assert len(case.sent) == 1
    case.backoff = case.restart()
    case.settle(13, sampled=True)
    assert len(case.sent) == 2 and "已恢复" in case.sent[1][1]
    case.backoff = case.restart()
    case.settle(14, sampled=True)
    assert len(case.sent) == 2


def test_typed_timeout_compaction_and_conflict(case):
    from agent_py_agent.agent.backends.errors import (
        ProviderConnectionError,
        ProviderQueueTimeoutError,
    )

    with pytest.raises(ProviderConnectionError):
        case.fail(0, error=ProviderConnectionError("configuration"))
    assert not case.sent
    for i in range(6):
        case.fail(i, error=ProviderTransientError("conflict", status_code=409))
    assert not supply.is_supply_outage(ProviderQueueTimeoutError("queue"))
    conflict = ConversationCompactError("conflict", code="COMPACT_TRANSIENT_FAILURE")
    conflict.__cause__ = ProviderTransientError("conflict", status_code=409)
    assert not supply.is_supply_outage(conflict)
    assert not case.sent
    for i in range(6, 11):
        case.fail(i, error=ProviderTimeoutError("timeout"))
    assert not case.sent
    compact = ConversationCompactError("compact", code="COMPACT_TRANSIENT_FAILURE")
    compact.__cause__ = ProviderTransientError("unavailable", status_code=530)
    case.fail(11, error=compact)
    assert len(case.sent) == 1


def test_session_wake_public_link_and_origin(case, monkeypatch):
    from agent_py_agent.agent.conversation import execution_threads

    signal = NS(root_task_id="", thread_id="0", reason="session_task", wake_signal_id="w",
                metadata={"session_task_id": "3"})
    captured = []
    monkeypatch.setattr(runtime, "_batched_wake_signal", lambda batch: signal)
    monkeypatch.setattr(runtime, "current_slice_stopping", lambda: True)
    monkeypatch.setattr(runtime, "consume_with_supply_guard", lambda *a, **kw: captured.append(kw["task_id"]))
    case.scheduler._supply_backoff = case.backoff
    case.scheduler._run_wake_signal = lambda *a: None
    runtime._consume_wake_signal_batch(case.scheduler, signal, (signal,), [], set(), set(), set(), 0)
    assert captured == ["3"]
    monkeypatch.setattr(execution_threads, "execution_origin_thread", lambda load, thread: case.threads["1"])
    notice = supply.SupplyNotice("0", captured[0], 100, "ProviderTransientError", 900, "example")
    assert "简报3" in case.notify(notice)
    assert case.lookups == ["1"]
    unnamed = supply.SupplyNotice("0", "", 100, "ProviderTransientError", 900, "other")
    assert case.notify(unnamed) == "一项后台任务"


def test_plain_notice(case):
    for i in range(6):
        case.fail(i)
    text = case.sent[0][1]
    assert "连接不上" in text and "Provider" not in text and "503" not in text
    case.model.resolved_profile_id = "second"
    for i in range(6, 12):
        case.fail(i, error=ProviderTimeoutError("timeout"))
    assert len(case.sent) == 2 and "一直没有响应" in case.sent[1][1]


def test_recovery_during_notification_follows_the_original_notice(case):
    original = case.notify

    def in_flight(notice):
        case.notify = original
        case.settle(6, sampled=True)
        return original(notice)

    case.notify = in_flight
    for i in range(6):
        case.fail(i)
    assert len(case.sent) == 2 and "已恢复" in case.sent[1][1]
    assert case.sent[0][2].removesuffix(":outage") == case.sent[1][2].removesuffix(":recovered")
    case.backoff = case.restart()
    case.settle(7, sampled=True)
    assert len(case.sent) == 2
