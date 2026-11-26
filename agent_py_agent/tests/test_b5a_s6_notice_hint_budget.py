"""B5A-S6：通知提示不再为无人停泊的 owner 建主题、主题预算计入停泊容量、目标登记容得下 5,000 owner、分段布局的消息追加能唤醒停泊。

- T5A-04：publish_notice_hint 只发给已有订阅者的 ("notice", owner) 主题；hub_from_config 的主题预算加上停泊容量；
  NOTICE_HINT_TARGETS_MAX_COUNT 取 16384。
- T5A-25：有 manifest 的分段消息布局，唤醒观测改用 manifest 与 hot 文件身份对；原先按“未变”处理，只有追加消息时
  停泊要等到长轮询截止。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import request_event_hub
from agent_py_agent.agent.gateway_parts.idle_notice_page import capture_notice_watch
from agent_py_agent.agent.gateway_parts.request_event_hub import (
    RequestEventHub,
    bind_notice_target,
    hub_from_config,
    publish_notice_hint,
)

# 5,000 owner 目标规模下各自登记一个会话存储根。
_TARGET_OWNERS_COUNT = 5000


@pytest.fixture(autouse=True)
def _fresh_targets(monkeypatch):
    monkeypatch.setattr(request_event_hub, "_notice_targets", {})


def _hub():
    return RequestEventHub(ring_events=64, topic_capacity=64, subscribers_per_topic=8, idle_seconds=60)


def test_hint_without_a_parked_subscriber_creates_no_topic():
    hub = _hub()
    bind_notice_target("/roots/a", hub, "owner-a")
    publish_notice_hint("/roots/a", "message")
    assert ("notice", "owner-a") not in hub._topics
    subscription = hub.subscribe(("notice", "owner-a"))
    publish_notice_hint("/roots/a", "message")
    assert [event.kind for event in subscription.read()] == ["message"]
    subscription.close()
    assert not hub.has_subscribers(("notice", "owner-a"))
    hub.close()
    assert not hub.has_subscribers(("notice", "owner-a"))


def test_topic_budget_counts_parked_capacity():
    hub = hub_from_config(SimpleNamespace(
        gateway_event_hub_ring_events=8, gateway_global_inflight_limit=10, owner_agent_pool_max_agents=3,
        gateway_http_max_outstanding_requests=50, gateway_user_inflight_limit=4, owner_agent_idle_seconds=9))
    assert hub.topic_capacity == 10 + 3 * 3 + 50


def test_hint_targets_hold_the_five_thousand_owner_scale():
    hub = _hub()
    for index in range(_TARGET_OWNERS_COUNT):
        bind_notice_target(f"/roots/{index}", hub, f"owner-{index}")
    assert len(request_event_hub._notice_targets) == _TARGET_OWNERS_COUNT
    assert "/roots/0" in request_event_hub._notice_targets


def test_segmented_layout_append_changes_the_wake_stamp(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.get_or_create({"canonical_user_id": "owner-a", "channel": "chat"}).thread_id
    store.messages.append({"thread_id": thread_id, "role": "assistant", "content": "one"})
    path = store.storage.message_path(thread_id)
    manifest = path.with_suffix(".manifest.json")
    manifest.write_text("{}", encoding="utf-8")
    watch = capture_notice_watch(store, thread_id, None)
    assert watch._before[0] is not None, "分段布局也要有唤醒观测"
    assert not watch.changed(watch.read_stamp())
    # 写者对 hot 文件的追加（这里直接追加一行，只看文件身份，不经分段读写口）。
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"role": "assistant", "content": "two"}\n')
    assert watch.changed(watch.read_stamp()), "撤修复：分段布局按未变处理，追加消息只能等长轮询截止"
    later = capture_notice_watch(store, thread_id, None)
    manifest.write_text('{"segment_count": 1}', encoding="utf-8")
    assert later.changed(later.read_stamp()), "换段改写 manifest 同样算变化"
