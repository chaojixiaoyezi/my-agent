"""Owner-local, synthetic supply events using a fake store and delivery sink."""
from functools import partial
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.conversation import background_delivery, runtime
from agent_py_agent.agent.conversation import background_supply_backoff as supply


@pytest.fixture(params=["tui", "feishu"])
def chat(request, monkeypatch, tmp_path):
    channel = request.param
    owner = "local/main" if channel == "tui" else "feishu/user/demo"
    threads = {key: NS(thread_id=key, owner_id=owner) for key in ("a", "b", "c")}
    names = {"a": "早报", "b": "天气", "c": "路况"}
    sent = []
    store = NS(storage=NS(supply_episodes_path=tmp_path / "supply_episodes.json"),
               tasks=NS(link_report=lambda tid, task: (NS(work_name=names[task]), None)))
    agent = NS(home_paths=NS(owner_id=owner), conversation_store=store)
    scheduler = NS(runtime=NS(agent=agent, channels=object()), store=store)

    def route(agent, job, *, decision):
        thread = threads.get(job["thread_id"])
        return (thread, channel, "inbox", "inbox") if thread and decision else None

    def deliver(store, service, thread, context, text, metadata):
        sent.append((context.target, context.thread_id, context.task_id, text, context.idempotency_key))
        return "sent"

    monkeypatch.setattr(background_delivery, "attention_route", route)
    monkeypatch.setattr(background_delivery, "deliver_thread_attention", deliver)
    monkeypatch.setattr(runtime, "_has_other_supply_route", lambda *a: False)
    notify = partial(runtime._send_supply_notice, scheduler)
    state = NS(threads=threads, names=names, sent=sent, notify=notify,
               restart=lambda: runtime._supply_backoff_from_agent(agent))
    state.backoff = state.restart()

    def fail(index, key):
        state.backoff.record_failure(key, 100 + index * 900, task_id=key, route_key="route", notify=state.notify)

    state.fail = fail
    return state


def test_missing_first_member_keeps_original_recipient(chat):
    chat.fail(0, "a")
    for i in range(1, 5):
        chat.fail(i, "b")
    del chat.threads["a"]
    chat.fail(5, "b")
    assert len(chat.sent) == 1 and chat.sent[0][:3] == ("inbox", "b", "b")
    assert "天气" in chat.sent[0][3] and "早报" not in chat.sent[0][3]
    chat.backoff = chat.restart()
    chat.backoff.recover_route("route", chat.notify)
    assert len(chat.sent) == 2 and chat.sent[1][:3] == ("inbox", "b", "b")
    assert "已恢复" in chat.sent[1][3]


def test_lost_snapshot_allows_new_member_after_restart(chat):
    original = chat.notify
    chat.notify = lambda notice: ""
    for i in range(6):
        chat.fail(i, "a")
    chat.notify = original
    del chat.threads["a"]
    chat.fail(6, "b")
    chat.backoff = chat.restart()
    chat.fail(7, "b")
    assert len(chat.sent) == 1 and chat.sent[0][:3] == ("inbox", "b", "b")
    assert "早报" not in chat.sent[0][3]
