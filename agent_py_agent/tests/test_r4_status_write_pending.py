"""确认写与本地会话状态读交错时，只能返回已发表事实或明确的待刷新状态。"""

import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Event
from weakref import ref

from agent_py_agent.agent.gateway_parts.read_views import ReadView, maintain_gateway_read_views
from agent_py_agent.tests.gateway_projections import publish_inline
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post


def test_chat_status_receipt_does_not_wait_for_view_lock_after_accepted_input(tmp_path, monkeypatch, record_property):
    session = "local-status"
    goal = "核对原请求的会话状态"
    with _gateway(tmp_path, monkeypatch) as (server, agent, paths), ThreadPoolExecutor(max_workers=1) as client:
        def post(route, **body):
            return _post(server, agent, route, {"conversation_id": session, **body},
                         user="alice", channel="chat", conversation=session)

        def read_while_locked(label):
            started = Event()

            def request():
                started.set()
                return post("/control", command="/status")

            with view._lock:
                result = client.submit(request)
                assert started.wait(5)
                before = time.monotonic()
                code, page = result.result(timeout=2)
                record_property(f"{label}_while_locked_ms", round((time.monotonic() - before) * 1000, 3))
                assert code == 200
                return page

        code, initial = post("/control", command="/status")
        assert code == 200 and initial["ok"] and initial["task_status"]["state"] == "idle"
        view = server.conversation_status_read_view
        clean = read_while_locked("unchanged")
        assert clean == initial

        code, accepted = post("/ask", goal=goal, metadata={"message_id": "confirmed-write"})
        assert code == 202, accepted
        request = paths.inbox / (accepted["request_id"] + ".json")
        original = request.read_bytes(), request.stat().st_mtime_ns
        entry, = view._scopes.values()
        required = view.published_sequence(entry.owner, entry.key)
        assert required > initial["read_view"]["applied_seq"]
        pending = read_while_locked("write_pending")
        assert not pending["ok"] and pending["error_code"] == "CONVERSATION_STATUS_WRITE_PENDING"
        assert pending["read_view"]["applied_seq"] == initial["read_view"]["applied_seq"]
        assert "task_status" not in pending

        # 释放后仅推进一次正式后台维护；等待观察原发布，不靠客户端轮询自行修好视图。
        maintain_gateway_read_views(paths, limit=3)
        with view._published:
            assert view._published.wait_for(lambda: entry.snapshot.applied_seq >= required, timeout=5)
        code, current = post("/control", command="/status")
        assert code == 200 and current["ok"] and current["task_status"]["state"] == "queued", current
        assert current["task_status"]["task"] == goal
        assert current["read_view"]["generation"] > clean["read_view"]["generation"]
        assert current["read_view"]["applied_seq"] == required
        assert (request.read_bytes(), request.stat().st_mtime_ns) == original


def test_background_refresh_never_retains_the_context_of_the_first_caller():
    tag = ContextVar("status_request")

    class Request:
        pass

    request = Request()
    retained = ref(request)
    token = tag.set(request)
    view = ReadView("context-test", refresh_interval_seconds=10)
    try:
        frame, _ = view.read("key", lambda: (tag.get(None) is None, "complete"), first_wait_seconds=5)
        assert frame is not None and frame.data is True
    finally:
        tag.reset(token)
    del token, request
    assert view._thread.is_alive() and retained() is None


def test_exact_scope_wakes_for_later_watermark_and_drops_cancelled_subscription():
    first, release, caught_up = Event(), Event(), Event()
    view = ReadView("waiting", refresh_interval_seconds=10)
    observed = []

    def build():
        if not first.is_set():
            first.set()
            assert release.wait(5)
        return True, "complete"

    entry = view.request_published("mine", build, owner="owner", stamp=None)
    try:
        assert entry is not None and first.wait(5)
        view.note_scope_write("mine", owner="owner")

        def wake(_):
            # 业务回调可以注销自己或交还停泊名额；两个发布锁都须先释放。
            for lock in (view._lock, entry._watch_lock):
                assert lock.acquire(False)
                lock.release()
            observed.append(entry.snapshot.applied_seq)
            if observed[-1] == entry.write_seq:
                caught_up.set()

        entry.subscribe_published(wake)
        publish_inline(view, "other", lambda: (False, "complete"))
        assert observed == []
    finally:
        release.set()
    assert caught_up.wait(5) and observed == [0, entry.write_seq]
    entry.unsubscribe_published(wake)
    publish_inline(view, "mine", lambda: (False, "complete"))
    assert observed == [0, entry.write_seq]


def test_failure_wakes_exact_watch_and_unsubscribing_releases_its_callback(monkeypatch):
    from agent_py_agent.agent.gateway_parts import read_views

    view = ReadView("error", refresh_interval_seconds=10)
    publish_inline(view, "mine", lambda: (1, "complete"))
    entry = view._scopes["mine"]
    errors = []

    class Watch:
        def __call__(self, _):
            errors.append(entry.last_error)

    watch = Watch()
    retained = ref(watch)
    entry.subscribe_published(watch)

    def broken():
        raise PermissionError("fixture")

    import pytest

    with pytest.raises(PermissionError):
        publish_inline(view, "mine", broken)
    monkeypatch.setattr(read_views, "READ_VIEW_MAX_BYTES", 1)
    assert publish_inline(view, "mine", lambda: ("too large", "complete")) is None
    assert errors == ["PermissionError", "READ_VIEW_BYTE_LIMIT"]
    entry.unsubscribe_published(watch)
    del watch
    assert retained() is None
