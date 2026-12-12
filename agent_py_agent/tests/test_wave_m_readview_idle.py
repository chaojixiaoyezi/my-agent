"""会话状态读视图的空闲退役、停泊订阅、写水位与导出回归。"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import read_views
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.conversation_status_view import (
    _private_scope_key,
    _scope_key,
    _StatusWatch,
    note_accepted_conversation_status_input,
    note_conversation_status_write,
)
from agent_py_agent.agent.gateway_parts.read_views import ReadView
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.gateway_projections import publish_inline


@pytest.fixture(params=[
    ("chat", OwnerIdentity.local_main()),
    ("feishu", OwnerIdentity.provider_user("feishu", "status-reader")),
], ids=["local-main", "feishu-scoped"])
def view_key(request):
    channel, owner = request.param
    return _scope_key(GatewayControlScope("status-reader", channel, "status-session"), owner)


@pytest.fixture
def view_clock(monkeypatch):
    clock = SimpleNamespace(offset=0.0, time=time.time)
    clock.monotonic = lambda: time.monotonic() + clock.offset
    monkeypatch.setattr(read_views, "time", clock)
    return clock


def _await_publication(view, key, predicate):
    with view._published:
        assert view._published.wait_for(
            lambda: (snapshot := view.peek_published(key)) is not None and predicate(snapshot),
            timeout=5,
        )
        return view.peek_published(key)


def test_idle_scope_stops_sampling_and_reconnects(view_key, view_clock, monkeypatch):
    owner, key = view_key
    view = ReadView("conversation_status", refresh_interval_seconds=2.0)
    samples, stamps = [], []
    idle = threading.Event()
    original_wait = view._work.wait

    def idle_wait(timeout=None):
        idle.set()
        return original_wait(timeout)

    monkeypatch.setattr(view._work, "wait", idle_wait)

    def build():
        samples.append(view_clock.monotonic())
        return {"owner": owner, "sample": len(samples)}, "complete"

    def stamp():
        stamps.append(view_clock.monotonic())
        return 0

    entry = view.request_published(key, build, owner=owner, stamp=stamp)
    first = _await_publication(view, key, lambda snapshot: snapshot.data["sample"] == 1)
    assert idle.wait(5)
    with view._work:
        worker = view._thread
        view_clock.offset += read_views.READ_VIEW_IDLE_WAKE_SECONDS + 1
        view._work.notify_all()
    worker.join(5)
    assert not worker.is_alive()

    for _ in range(3):
        view.maintain(limit=1)
    assert key not in view._maintenance
    assert view.peek_published(key) is first
    assert len(samples) == len(stamps) == 1
    assert not view._workers

    assert view.request_published(key, build, owner=owner, stamp=stamp) is entry
    second = _await_publication(view, key, lambda snapshot: snapshot is not first)
    assert second.data == {"owner": owner, "sample": 2}
    assert key in view._maintenance


def test_status_watch_reactivates_an_idle_scope_until_cancelled(view_key, view_clock):
    owner, key = view_key
    view = ReadView("conversation_status", refresh_interval_seconds=2.0)

    def build():
        return {"owner": owner}, "complete"

    first, _ = view.read(key, build, owner=owner, first_wait_seconds=5)
    assert first is not None
    view.submit_owner_read(owner, lambda: None).result(timeout=5)
    view_clock.offset += read_views.READ_VIEW_IDLE_WAKE_SECONDS + 1
    view.maintain(limit=1)
    assert key not in view._maintenance

    changed = threading.Event()
    watch = _StatusWatch(key, view._scopes[key], view, view_clock.monotonic(), 0)
    try:
        with ThreadPoolExecutor(max_workers=1) as reactor, view._lock:
            reactor.submit(watch.start, lambda _: changed.set()).result(timeout=5)
        assert key in view._maintenance and not changed.is_set()
        view.maintain(limit=1)
        assert changed.wait(5)
        assert watch.changed(watch.read_stamp())
        retained = view.peek_published(key)
        assert retained is not first
    finally:
        watch.cancel_pending()
    view.submit_owner_read(owner, lambda: None).result(timeout=5)
    view.maintain(limit=1)
    assert key not in view._maintenance
    assert view.peek_published(key) is retained


def test_idle_scope_drains_dirty_export_and_new_write_watermarks(view_key, view_clock, tmp_path, monkeypatch):
    owner, key = view_key
    view = ReadView("export", refresh_interval_seconds=2.0, export_dir=tmp_path)
    entered, release = threading.Event(), threading.Event()
    samples = []

    def build():
        samples.append(len(samples) + 1)
        if samples[-1] == 2:
            entered.set()
            assert release.wait(5)
        return {"owner": owner, "sample": samples[-1]}, "complete"

    first, _ = view.read(key, build, owner=owner, first_wait_seconds=5)
    assert first is not None and key in view._dirty
    view.submit_owner_read(owner, lambda: None).result(timeout=5)
    view_clock.offset += read_views.READ_VIEW_IDLE_WAKE_SECONDS + 1
    with monkeypatch.context() as patcher:
        patcher.setattr(view, "_export", lambda *_: False)
        view.maintain(limit=1)
    assert key not in view._maintenance
    assert key in view._dirty
    view.maintain(limit=1)
    path = view._export_path(key, owner=owner)
    assert json.loads(path.read_bytes())["data"] == first.data
    assert samples == [1]

    view.note_scope_write(key, owner=owner, reference="accepted-input")
    try:
        view.maintain(limit=1)
        assert entered.wait(5)
        view.note_write(key, writer=key, owner=owner, reference="accepted-write-during-build")
        required = view.scope_write_watermark(key, owner=owner)
    finally:
        release.set()
    latest = _await_publication(view, key, lambda snapshot: snapshot.applied_seq == required)
    assert samples == [1, 2, 3]
    view.submit_owner_read(owner, lambda: None).result(timeout=5)
    view.maintain(limit=1)
    assert key not in view._maintenance and key not in view._dirty
    exported = json.loads(path.read_bytes())
    assert exported["applied_seq"] == required and exported["data"] == latest.data


def test_scope_capacity_keeps_pending_exports_writes_and_subscribers(view_key, tmp_path, monkeypatch):
    owner, key = view_key
    monkeypatch.setattr(read_views, "READ_VIEW_SCOPE_MAX_ENTRIES", 3)
    view = ReadView("export", refresh_interval_seconds=60.0, export_dir=tmp_path)
    dirty_key, watched_key, written_key = (f"{key}:{label}" for label in ("dirty", "watched", "written"))

    def build():
        return {"owner": owner}, "complete"

    first, _ = view.read(dirty_key, build, owner=owner, first_wait_seconds=5)
    assert first is not None and dirty_key in view._dirty
    view.submit_owner_read(owner, lambda: None).result(timeout=5)
    assert publish_inline(view, watched_key, build) is not None
    assert publish_inline(view, written_key, build) is not None
    watch = _StatusWatch(watched_key, view._scopes[watched_key], view, float("inf"), 0)
    watch.start(lambda _: None)
    view.note_scope_write(written_key, owner=owner, reference="accepted")

    try:
        denied, meta = view.read(key, build, owner=owner, wait_first=False)
        assert denied is None and meta["state"] == "initializing"
        assert set(view._scopes) == {dirty_key, watched_key, written_key}
    finally:
        watch.cancel_pending()
    accepted, _ = view.read(key, build, owner=owner, first_wait_seconds=5)
    assert accepted is not None
    assert set(view._scopes) == {dirty_key, written_key, key}


@pytest.mark.parametrize("accepted_input", [True, False], ids=["accepted-input", "confirmed-control"])
def test_private_status_write_reactivates_only_the_exact_feishu_scope(view_clock, tmp_path, accepted_input):
    owner = OwnerIdentity.provider_user("feishu", "status-reader")
    scope = GatewayControlScope(
        "status-reader", "feishu", "private-session", {"channel_chat_type": "p2p"}, resolved_owner=owner,
    )
    actual_owner, actual_key = _scope_key(scope, owner)
    private_owner, private_key = _private_scope_key(scope)
    other_owner, other_key = _private_scope_key(GatewayControlScope(
        scope.user_id, scope.channel, "unrelated-private-session",
    ))
    paths = SimpleNamespace(root=tmp_path)
    view = read_views.register_gateway_read_view(paths, ReadView("conversation_status", refresh_interval_seconds=2.0))
    server = SimpleNamespace(paths=paths, conversation_status_read_view=view)

    def build():
        return {"writer": view.write_references(actual_owner, actual_key)}, "complete"

    original, _ = view.read(private_key, build, owner=private_owner, first_wait_seconds=5)
    unchanged, _ = view.read(other_key, lambda: ({"unrelated": True}, "complete"), owner=other_owner, first_wait_seconds=5)
    assert original is not None and unchanged is not None
    view.submit_owner_read(other_owner, lambda: None).result(timeout=5)
    first, other = view._scopes[private_key], view._scopes[other_key]
    view_clock.offset += read_views.READ_VIEW_IDLE_WAKE_SECONDS + 1
    view.maintain(limit=2)
    assert not view._maintenance

    if accepted_input:
        request_id = "accepted-status-input"
        note_accepted_conversation_status_input(server, {
            "kind": "ask", "id": request_id, "user_id": scope.user_id,
            "metadata": {"channel": scope.channel, **scope.metadata},
            "conversation": {
                "channel": scope.channel, "channel_user_id": scope.user_id,
                "channel_conversation_id": scope.conversation_id,
            },
            REQUEST_OWNER_KEY: asdict(owner),
        })
        reference = f"input:{request_id}"
    else:
        reference = "confirmed-stop"
        note_conversation_status_write(paths, scope, reference=reference)

    required = view.published_sequence(actual_owner, actual_key)
    assert required > original.applied_seq
    assert first.write_seq == required and other.write_seq == 0
    assert view.published_sequence(private_owner, private_key) == 0
    assert list(view._maintenance) == [private_key]
    view.maintain(limit=2)
    published = _await_publication(view, private_key, lambda snapshot: snapshot.applied_seq == required)
    assert published.data == {"writer": [required, [reference]]}
    assert view.peek_published(other_key) is unchanged
