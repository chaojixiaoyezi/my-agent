"""S5-4b：进程内通知写者写后向 ("notice", owner_id) 发提示，停泊的通知长轮询不再等 2 s 分桶补查。

写者指消息账本追加和后台过程事件。S5-4 打开事件中心后，这两类写入都没有提示，停泊连接只能等 owner 分桶补查（p95 约 1.9 s）。
"事件中心正常时典型 <100 ms"要求它们写后发提示。

锁定：
- 已登记的会话存储根：普通追加、幂等追加（只在真正写入时）、展示检查点追加，各在写入可见之后发一条提示；未登记的根不发；
- 后台过程事件放开展示锁之后才发提示（锁内发提示时，reactor 的非阻塞水位读会撞锁、读空）；
- 登记有上限，满了淘汰最早登记的；同一个根重复登记会移到最新；事件中心已关闭或已回收时静默；
- reactor 只订阅 ("notice", owner_id)：请求生命周期的 ("owner", owner_id) 分块事件不再触发停泊来源的复核；
- 真实 Gateway（事件中心开、补查周期推到 60 s）：停泊的通知长轮询在进程内消息追加和过程事件之后立即返回。
"""
from __future__ import annotations

import gc
import threading
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_transcript
from agent_py_agent.agent.conversation.background_transcript import (
    TranscriptSource,
    append_background_transcript_event,
    peek_background_transcript_stamp,
)
from agent_py_agent.agent.conversation.display_checkpoint import display_checkpoint_metadata
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import http_lanes, request_event_hub
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_event_hub import (
    bind_notice_target,
    hub_for_paths,
    notice_hint_source,
    publish_notice_hint,
)
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
from agent_py_agent.tests.test_s5_4_parked_reactor import (
    _admitted,
    _Box,
    _Calls,
    _hub,
    _pair,
    _park,
    _response,
    _until,
)
from agent_py_agent.tests.test_s5_4_parked_reactor import harness as _harness_fixture
from agent_py_agent.tests.test_takeover_p1_notice_wire import (
    append,
    begin,
    bind,
    eventually,
    finish,
)

# pytest 按名字找夹具：别名导入后在模块级赋值（仓库惯例），参数名不与导入名重名。
harness = _harness_fixture

# 进程内写入到停泊请求返回的上限（秒）：提示路径通常是几十毫秒，留足负载余量；补查周期在用例里推到 60 s。
_HINTED_RESUME_SECONDS = 1.0


@pytest.fixture(autouse=True)
def _fresh_targets(monkeypatch):
    monkeypatch.setattr(request_event_hub, "_notice_targets", {})


@pytest.fixture
def bound_store(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "owner-a", "channel": "chat"})
    hub = _hub()
    bind_notice_target(store.storage.root, hub, "owner-a")
    return store, thread.thread_id, hub, hub.subscribe(("notice", "owner-a"))


def _kinds(subscription):
    return [event.kind for event in subscription.read()]


# 三种消息写者各在写入可见之后发一条提示；幂等追加命中去重时没有写入，也不发提示。
def test_each_message_writer_publishes_one_hint_after_the_write(bound_store):
    store, thread_id, hub, subscription = bound_store
    path = store.storage.message_path(thread_id)
    lines_at_publish = []
    publish = hub.publish

    def observing(topic, kind, request_id, ref):
        assert ref == {"notice_source": notice_hint_source(store.storage.root, thread_id)}
        lines_at_publish.append(path.read_bytes().count(b"\n"))
        return publish(topic, kind, request_id, ref)

    hub.publish = observing
    request = {"thread_id": thread_id, "role": "assistant", "content": "one"}
    store.messages.append(request)
    assert _kinds(subscription) == ["message"]
    once = store.messages.append_once({**request, "content": "two"}, dedupe_key="dedupe-4b")
    assert _kinds(subscription) == ["message"]
    assert store.messages.append_once({**request, "content": "two"}, dedupe_key="dedupe-4b") == once
    assert _kinds(subscription) == []
    metadata = display_checkpoint_metadata(
        thread_id=thread_id, task_id="task-4b", request_id=f"bg-main:{thread_id}:piece-1",
        gateway_request_id="gw-4b", kind="thinking_completed", phase="completed",
        block_id=f"bg-main:{thread_id}:piece-1:thinking:1", payload={"text": "visible"},
    )
    store.messages.append_display_checkpoint(thread_id, metadata)
    assert _kinds(subscription) == ["message"]
    assert lines_at_publish == [1, 2, 3]


# 未登记的根不发；事件中心已关闭或已被回收时静默，消息照常写入。
def test_unbound_root_and_closed_or_collected_hub_stay_silent(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.get_or_create({"canonical_user_id": "owner-a", "channel": "chat"}).thread_id
    request = {"thread_id": thread_id, "role": "assistant", "content": "x"}
    hub = _hub()
    subscription = hub.subscribe(("notice", "owner-a"))
    store.messages.append(request)
    assert subscription.read() == ()
    bind_notice_target(store.storage.root, None, "owner-a")
    bind_notice_target(store.storage.root, hub, "")
    assert request_event_hub._notice_targets == {}
    bind_notice_target(store.storage.root, hub, "owner-a")
    hub.close()
    store.messages.append(request)
    collected = _hub()
    bind_notice_target(store.storage.root, collected, "owner-a")
    del collected
    gc.collect()
    store.messages.append(request)
    assert len(store.messages.recent(thread_id)) == 3


# 过程事件放开展示锁之后才发提示：此时 reactor 的非阻塞水位读能读到新序号。
def test_transcript_hint_is_published_after_the_display_lock_is_released(bound_store):
    store, thread_id, hub, subscription = bound_store
    agent = SimpleNamespace(conversation_store=store)
    seen = []
    publish = hub.publish

    def observing(topic, kind, request_id, ref):
        assert ref == {"notice_source": notice_hint_source(store.storage.root, thread_id)}
        lock = getattr(agent, background_transcript._TRANSCRIPT_LOCK_ATTR)
        seen.append((topic, kind, lock.locked(), peek_background_transcript_stamp(agent, thread_id)))
        return publish(topic, kind, request_id, ref)

    hub.publish = observing
    seq = append_background_transcript_event(
        agent, source=TranscriptSource(thread_id, "task-4b", "request-4b"),
        kind="thinking_completed", phase="completed", block_id="one", payload={"text": "过程"})
    assert seq > 0
    assert [(topic, kind, locked) for topic, kind, locked, _stamp in seen] == [(("notice", "owner-a"), "transcript", False)]
    assert seen[0][3] is not None and seen[0][3][1] == seq
    assert _kinds(subscription) == ["transcript"]


# 登记有上限：满了淘汰最早登记的；同一个根重复登记移到最新。
def test_targets_are_capped_and_rebinding_moves_to_newest(monkeypatch):
    monkeypatch.setattr(request_event_hub, "NOTICE_HINT_TARGETS_MAX_COUNT", 2)
    hub = _hub()
    subscriptions = {owner: hub.subscribe(("notice", owner)) for owner in ("a", "b", "c")}
    bind_notice_target("/roots/a", hub, "a")
    bind_notice_target("/roots/b", hub, "b")
    bind_notice_target("/roots/a", hub, "a")
    bind_notice_target("/roots/c", hub, "c")
    for root in ("/roots/a", "/roots/b", "/roots/c"):
        publish_notice_hint(root, "message")
    assert {owner: len(subscription.read()) for owner, subscription in subscriptions.items()} == {"a": 1, "b": 0, "c": 1}


# reactor 只订阅通知提示主题：请求生命周期的 owner 分块事件不再复核停泊来源，通知提示才复核。
def test_request_chunk_events_no_longer_recheck_parked_notice_sources(harness, monkeypatch):
    monkeypatch.setattr(http_lanes, "PARKED_RECHECK_PERIOD_SECONDS", 60.0)
    hub = _hub()
    server, deferred = harness.build()
    calls = _Calls()
    a = _park(deferred, _response(_pair(harness)[0], owner="owner-a", thread="ta", box=_Box(), calls=calls, hub=hub))
    b = _park(deferred, _response(_pair(harness)[0], owner="owner-b", thread="tb", box=_Box(), calls=calls, hub=hub))
    _until(lambda: _admitted(deferred, a, b) and calls.count() == 2)
    _until(lambda: not deferred._hint_pending)
    for _ in range(20):
        hub.publish(("owner", "owner-a"), "chunk", "req-1", {})
    # 屏障：owner-b 的通知提示被处理时，之前的任何唤醒都已收集过。
    hub.publish(("notice", "owner-b"), "message", "", {})
    _until(lambda: calls.count(lambda row: row[0] == "src-tb") == 2)
    _until(lambda: not deferred._hint_pending)
    assert calls.count(lambda row: row[0] == "src-ta") == 1
    hub.publish(("notice", "owner-a"), "transcript", "", {})
    _until(lambda: calls.count(lambda row: row[0] == "src-ta") == 2)
    assert server.resumed.count() == 0 and deferred.parked_count() == 2


def test_thread_hint_rechecks_only_its_canonical_source_under_80_session_load(harness, monkeypatch):
    # 此处只驱动事件中心，补查定时器由其他用例覆盖。
    monkeypatch.setattr(http_lanes._DeferredHTTPResponses, "_reschedule", lambda *_args: None)
    hub = _hub()
    server, deferred = harness.build()
    calls = _Calls()
    owner_id = "local-main"
    root = "/roots/one"
    other_root = "/roots/two"
    bind_notice_target(root, hub, owner_id)
    bind_notice_target(other_root, hub, owner_id)
    responses = []
    clients = []
    for index in range(80):
        thread_id = f"thread-{index}"
        connection, client = _pair(harness)
        response = _response(connection, owner=owner_id, thread=f"session-{index}", calls=calls, hub=hub)
        canonical = notice_hint_source(root, thread_id)
        response.watch.notice_source = canonical
        responses.append(_park(deferred, response))
        clients.append(client)

    connection, _client = _pair(harness)
    coincident = _response(connection, owner=owner_id, thread="same-thread-other-root", calls=calls, hub=hub)
    coincident.watch.notice_source = notice_hint_source(other_root, "thread-37")
    responses.append(_park(deferred, coincident))
    connection, _client = _pair(harness)
    broad = _park(deferred, _response(connection, owner=owner_id, thread="older-watch", calls=calls, hub=hub))
    responses.append(broad)
    _until(lambda: calls.count() == len(responses))
    owner = deferred._hub_owners[id(hub), owner_id]
    _until(lambda: len(owner.notice_connections) == len(responses))

    before = health_metrics.PARKED_NOTICE_HINTS.snapshot()
    publish_notice_hint(root, "message", thread_id="thread-37")
    _until(lambda: calls.count() >= len(responses) + 2)
    assert {source for source, _ in calls.snapshot()[len(responses):]} == {"src-session-37", "src-older-watch"}
    assert calls.count() == len(responses) + 2
    assert health_metrics.PARKED_NOTICE_HINTS.snapshot()["thread_batches"] == before.get("thread_batches", 0) + 1
    assert server.resumed.count() == 0

    # 旧写方不携带线程时仍复查同 owner 的全部来源。
    publish_notice_hint(root, "message")
    _until(lambda: calls.count() >= 2 * len(responses) + 2)
    assert calls.count() == 2 * len(responses) + 2
    assert health_metrics.PARKED_NOTICE_HINTS.snapshot()["owner_batches"] == before.get("owner_batches", 0) + 1

    # 写者在消费者继续前超过有限环长度，真实 overflow Gap 必须走 owner 补查。
    reading, release = threading.Event(), threading.Event()
    read = owner.subscription.read

    def read_after_overflow():
        reading.set()
        assert release.wait(5)
        return read()

    monkeypatch.setattr(owner.subscription, "read", read_after_overflow)
    publish_notice_hint(root, "message", thread_id="thread-37")
    try:
        assert reading.wait(5)
        for _ in range(hub.ring_events + 1):
            publish_notice_hint(root, "message", thread_id="thread-37")
    finally:
        release.set()
    _until(lambda: calls.count() >= 3 * len(responses) + 2)
    assert calls.count() == 3 * len(responses) + 2
    assert health_metrics.PARKED_NOTICE_HINTS.snapshot()["owner_batches"] == before.get("owner_batches", 0) + 2

    clients[37].close()
    _until(lambda: notice_hint_source(root, "thread-37") not in owner.notice_connections)
    assert notice_hint_source(other_root, "thread-37") in owner.notice_connections
    deferred.close()
    assert deferred.parked_count() == 0 and deferred._hub_owners == {}


@pytest.fixture
def hub_gateway(tmp_path, monkeypatch):
    # 补查周期推到很远：停泊请求只能被提示及时唤醒。
    monkeypatch.setattr(http_lanes, "PARKED_RECHECK_PERIOD_SECONDS", 60.0)
    config = AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home'),
        gateway_per_user_owner_scoping=False, gateway_http_max_request_workers=4,
        gateway_http_max_outstanding_requests=96, gateway_event_hub_ring_events=128)
    agent = SimpleAgent(config, tmp_path / 'workspace')
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
        params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        assert hub_for_paths(server.paths) is not None
        client = object.__new__(GatewayChatClientAgent)
        client.config = config
        client.home_paths = agent.home_paths
        config.gateway_port = server.server.server_port
        yield server, agent, client
    finally:
        server.stop()


# 真实 Gateway、事件中心开：停泊的通知长轮询在进程内消息追加和过程事件之后立即返回，不等补查周期。
def test_parked_notice_long_poll_wakes_on_in_process_writes(hub_gateway):
    server, agent, client = hub_gateway
    thread = bind(agent, 'session-a')
    page = client.request_background_notices('session-a', after=0, cursor_thread_id=thread)
    transport = server.server
    with ExitStack() as stack:
        conn = begin(server, stack, 'session-a', thread, stream=page['event_stream_id'])
        eventually(lambda: transport._deferred.counts() == (1, 0))
        started = time.monotonic()
        message = append(agent, thread, '进程内追加')
        status, result = finish(conn)
        assert time.monotonic() - started < _HINTED_RESUME_SECONDS
        assert status == 200 and [row['message_id'] for row in result['notices']] == [message.message_id]
        eventually(lambda: transport._deferred.counts() == (0, 0))
    page = client.request_background_notices('session-a', after=result['cursor'], cursor_thread_id=thread)
    assert page['ok'] and not page['notices'] and not page['transcript_events']
    with ExitStack() as stack:
        conn = begin(server, stack, 'session-a', thread, cursor=page['cursor'], stream=page['event_stream_id'])
        eventually(lambda: transport._deferred.counts() == (1, 0))
        started = time.monotonic()
        seq = append_background_transcript_event(agent, source=TranscriptSource(thread, 'task-id', 'request-id'),
            kind='thinking_completed', phase='completed', block_id='one', payload={'text': '过程'})
        status, result = finish(conn)
        assert time.monotonic() - started < _HINTED_RESUME_SECONDS
        assert status == 200 and seq > 0 and [row['seq'] for row in result['transcript_events']] == [seq]
        eventually(lambda: transport._deferred.counts() == (0, 0))
