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
    def unavailable(notice):
        raise supply.SupplyNoticeUnroutable()

    chat.notify = unavailable
    for i in range(6):
        chat.fail(i, "a")
    chat.notify = original
    del chat.threads["a"]
    chat.fail(6, "b")
    chat.backoff = chat.restart()
    chat.fail(7, "b")
    assert len(chat.sent) == 1 and chat.sent[0][:3] == ("inbox", "b", "b")
    assert "早报" not in chat.sent[0][3]


def test_route_retention_survives_reload(tmp_path):
    import json

    path = tmp_path / "supply_episodes.json"
    store = NS(storage=NS(supply_episodes_path=path))
    backoff = supply.ProviderSupplyBackoff(store=store)
    for index in range(32):
        backoff.record_failure("a", index, route_key=f"r{index}", notify=lambda notice: "")
    backoff.record_failure("a", 100, route_key="r0", notify=lambda notice: "")
    backoff = supply.ProviderSupplyBackoff(store=store)
    backoff.record_failure("a", 101, route_key="r32", notify=lambda notice: "")
    rows = json.loads(path.read_text())
    assert len(rows) == 32 and "r1" not in rows and "r0" in rows and "r32" in rows


def test_member_retention_before_threshold(tmp_path):
    import json

    path = tmp_path / "supply_episodes.json"
    store = NS(storage=NS(supply_episodes_path=path))
    backoff = supply.ProviderSupplyBackoff(store=store)
    notices = []
    for i in range(70):
        backoff.record_failure("a", i, task_id=str(i), route_key="route", notify=notices.append)
    assert len(json.loads(path.read_text())["route"]["chats"]["a"]["members"]) == 64
    backoff = supply.ProviderSupplyBackoff(store=store)
    backoff.record_failure("a", 1801, task_id="1", route_key="route", notify=notices.append)
    assert len(notices) == 1 and len(notices[0].members) == 64 and notices[0].members_truncated


def test_chat_retention_before_threshold():
    backoff = supply.ProviderSupplyBackoff()
    for i in range(70):
        backoff.record_failure(str(i), i, route_key="route", notify=lambda notice: "")
    assert len(backoff._episodes["route"].chats) == 64


def test_old_oversized_episode_trims_on_restore(tmp_path):
    import json

    path = tmp_path / "supply_episodes.json"
    store = NS(storage=NS(supply_episodes_path=path))
    group = {"members": [["a", str(i)] for i in range(70)], "notice": None, "label": ""}
    row = {"first_failure_at": 1, "outage_id": "demo", "failures": 70, "chats": {"a": group}}
    path.write_text(json.dumps({"route": row}))
    backoff = supply.ProviderSupplyBackoff(store=store)
    assert len(json.loads(path.read_text())["route"]["chats"]["a"]["members"]) == 64
    backoff.record_failure("a", 1802, task_id="1", route_key="route", notify=lambda notice: "部分任务")
    sent = []
    supply.ProviderSupplyBackoff(store=store).recover_route("route", sent.append)
    assert len(sent) == 1 and sent[0].recovered and sent[0].members_truncated


@pytest.mark.parametrize("name", ["", "简报"])
def test_duplicate_task_labels_keep_count(chat, name):
    chat.names.update(a=name, b=name)
    for i in range(6):
        chat.fail(i, "a" if i == 0 else "b")
    text = chat.sent[0][3]
    assert "2 项" in text and "停止哪一项" in text
    assert text.count("简报") == bool(name)
    assert "一项后台任务、一项后台任务" not in text


def test_absent_route_only_records_cooldown():
    backoff = supply.ProviderSupplyBackoff()
    sent = []
    for index in range(6):
        backoff.record_failure("thread", 900 * index, notify=sent.append)
    assert not sent and not backoff.should_attempt("thread", 4501)
