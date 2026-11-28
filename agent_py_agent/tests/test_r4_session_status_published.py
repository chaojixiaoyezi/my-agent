"""真实 /control /status 热查询的受理线程不能回读当前目录、SQLite 或后台刷新条件。"""
import builtins
import os
import sqlite3
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from functools import wraps

from agent_py_agent.agent.gateway_parts import conversation_status_view
from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPHandler
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post


def test_hot_session_status_uses_published_frame_without_source_access(tmp_path, monkeypatch, record_property):
    in_status = ContextVar("http_session_status_handler", default=None)
    active = threading.Event()
    reads = []
    original_read = GatewayHTTPHandler.do_POST

    @wraps(original_read)
    def observe_handler(*args, **kwargs):
        token = in_status.set(threading.get_ident())
        try:
            return original_read(*args, **kwargs)
        finally:
            in_status.reset(token)

    def observe(module, name):
        original = getattr(module, name)

        @wraps(original)
        def checked(*args, **kwargs):
            if active.is_set() and threading.get_ident() == in_status.get():
                reads.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, checked)
        if module is os:
            for attr in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks"):
                functions = getattr(os, attr)
                if original in functions:
                    monkeypatch.setattr(os, attr, functions | {checked})

    monkeypatch.setattr(GatewayHTTPHandler, "do_POST", observe_handler)
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        from types import SimpleNamespace

        from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
        from agent_py_agent.tests.test_gateway_ask_control_parity import _wire

        case = SimpleNamespace(server=server, owner=OwnerIdentity.local_user("u1"))
        query = {"command": "/status", "conversation_id": "view-wire"}

        def poll():
            return _wire(case, "POST", "/control", query, actor="u1")

        deadline = time.monotonic() + 5
        while True:
            status, page = poll()
            assert status == 200, page
            if page.get("read_view", {}).get("generation", 0) > 0:
                break
            assert time.monotonic() < deadline, page
            time.sleep(0.01)
        # 整个 HTTP 请求都在观测范围内。后台构建与发请求的测试客户端独立计量。
        for fn in ("stat", "lstat", "open"):
            observe(os, fn)
        observe(builtins, "open")
        observe(sqlite3, "connect")
        observe(sqlite3.dbapi2, "connect")
        if os.name == "posix":
            import fcntl

            observe(fcntl, "flock")
        entered, release = threading.Event(), threading.Event()
        source = conversation_status_view.build_gateway_status_snapshot

        def paused(*args):
            entered.set()
            assert release.wait(10)
            return source(*args)

        def timed(_):
            started = time.perf_counter()
            result = poll()
            return result, time.perf_counter() - started

        monkeypatch.setattr(conversation_status_view, "build_gateway_status_snapshot", paused)
        # 确保第二次正式构建在读取规范状态前停住；请求只能返回第一份已确认帧。
        paths.inbox.mkdir(parents=True, exist_ok=True)
        (paths.inbox / ".test-refresh").touch()
        server.conversation_status_read_view.maintain(limit=1)
        try:
            assert entered.wait(5)
            active.set()
            with server.conversation_status_read_view._lock, ThreadPoolExecutor(max_workers=6) as readers:
                results = list(readers.map(timed, range(12)))
        finally:
            release.set()
            active.clear()
        assert all(code == 200 and body["read_view"]["generation"] == page["read_view"]["generation"]
                   for (code, body), _elapsed in results)
        assert not reads, reads
        durations = sorted(t for _result, t in results)
        record_property("clients", 6)
        record_property("requests", len(durations))
        record_property("max_ms", round(durations[-1] * 1000, 3))
        record_property("p95_ms", round(statistics.quantiles(durations, n=100, method="inclusive")[94] * 1000, 3))
        assert durations[-1] < 0.1, durations


def test_private_admin_status_requires_a_new_binding_observation_after_logout(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space.admin_channel_identity import (
        bind_admin_channel_identity,
        remove_admin_channel_identity,
    )

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        home = agent.home_paths.root
        bind_admin_channel_identity(home, "feishu", "alice")
        body = {"command": "/status", "conversation_id": "same-dialog", "metadata": {"channel_chat_type": "p2p"}}

        def role(actor):
            status, result = _post(server, agent, "/control", body, user=actor, conversation="same-dialog")
            assert status == 200 and result["ok"], result
            assert result["read_view"]["version"] == result["read_view"]["generation"]
            assert result["read_view"]["captured_at"] > 0
            return result["task_status"]["user_role"]

        assert role("alice") == "管理员"
        assert role("bob") == "普通用户"
        assert remove_admin_channel_identity(home, "feishu", "alice")
        assert role("alice") == "普通用户"


def test_private_status_rechecks_owner_before_releasing_the_parked_response(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import bounded_http_server
    from agent_py_agent.agent.user_space.admin_channel_identity import (
        bind_admin_channel_identity,
        remove_admin_channel_identity,
    )

    at_delivery, release = threading.Event(), threading.Event()
    read_ticket = bounded_http_server.current_deferred_watch

    def before_status_delivery():
        ticket = read_ticket()
        if isinstance(ticket, conversation_status_view._StatusWatch) and ticket.entry.snapshot is not None:
            at_delivery.set()
            assert release.wait(5)
        return ticket

    monkeypatch.setattr(bounded_http_server, "current_deferred_watch", before_status_delivery)
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        home = agent.home_paths.root
        bind_admin_channel_identity(home, "feishu", "alice")
        body = {"command": "/status", "conversation_id": "scope-change", "metadata": {"channel_chat_type": "p2p"}}

        def query():
            return _post(server, agent, "/control", body, user="alice", conversation="scope-change")

        with ThreadPoolExecutor(max_workers=1) as reader:
            response = reader.submit(query)
            try:
                assert at_delivery.wait(5)
                assert remove_admin_channel_identity(home, "feishu", "alice")
            finally:
                release.set()
            status, result = response.result(timeout=5)
        assert status == 200 and result["error_code"] == "CONVERSATION_STATUS_SCOPE_UNAVAILABLE", result
        assert result["effect_outcome"] == "not_started" and "task_status" not in result
        status, result = query()
        assert status == 200 and result["task_status"]["user_role"] == "普通用户", result


def test_new_session_invalidates_the_published_current_thread(tmp_path, monkeypatch):
    from dataclasses import replace

    from agent_py_agent.tests import test_conveyor_m21_turn_stop as m21

    with _gateway(tmp_path, monkeypatch) as (server, agent, paths):
        gateway = agent, paths, server
        thread = m21._thread(gateway)
        threads = agent.conversation_store.threads
        threads.update_atomic(thread.thread_id, lambda row: replace(row, compact_generation=17))
        code, before = m21._control(gateway, "/status", "before")
        assert code == 200 and before["task_status"]["compact_generation"] == 17, before
        # 即使 TTL 从未到期，已确认切换的原写口仍须推进同一窗口的读水位。
        monkeypatch.setattr(server.conversation_status_read_view, "refresh_interval_seconds", float("inf"))
        code, switched = m21._control(gateway, "/new", "successor")
        assert code == 200 and switched["details"]["binding_confirmed"], switched
        successor = threads.require(switched["details"]["thread_id"])
        assert successor.thread_id != thread.thread_id and successor.compact_generation != 17
        code, after = m21._control(gateway, "/status", "after")
        assert code == 200 and after["task_status"]["compact_generation"] == successor.compact_generation, after
        assert after["read_view"]["applied_seq"] > before["read_view"]["applied_seq"]


def test_unobservable_binding_reuses_only_business_data_and_rechecks_original_socket(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import bounded_http_server
    from agent_py_agent.agent.user_space.admin_channel_identity import (
        bind_admin_channel_identity,
        remove_admin_channel_identity,
    )

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        home = agent.home_paths.root
        publication = server.admin_binding_publication
        monkeypatch.setattr(publication, "_can_observe", False)
        monkeypatch.setattr(publication, "_observable", False)
        assert bind_admin_channel_identity(home, "feishu", "alice")
        body = {"command": "/status", "conversation_id": "local-binding", "metadata": {"channel_chat_type": "p2p"}}

        def query():
            return _post(server, agent, "/control", body, user="alice", conversation="local-binding")

        final_check = publication.delivery_check
        at_delivery, release = threading.Event(), threading.Event()
        tickets = []
        pause = False

        def verify(expected):
            ticket = bounded_http_server.current_deferred_watch()
            assert isinstance(ticket, conversation_status_view._StatusWatch)
            tickets.append(ticket)
            if pause:
                at_delivery.set()
                assert release.wait(5)
            return final_check(expected)

        monkeypatch.setattr(publication, "delivery_check", verify)
        code, first = query()
        assert code == 200 and first["task_status"]["user_role"] == "管理员", first
        view = server.conversation_status_read_view
        monkeypatch.setattr(view, "refresh_interval_seconds", float("inf"))
        original_build = conversation_status_view.build_gateway_status_snapshot
        with monkeypatch.context() as patch:
            def unexpected_build(*args):
                raise AssertionError("稳定授权只能重核绑定，不应重建业务帧")

            patch.setattr(conversation_status_view, "build_gateway_status_snapshot", unexpected_build)
            code, warm = query()
            assert code == 200 and warm["task_status"] == first["task_status"], warm
            assert warm["read_view"]["captured_at"] == first["read_view"]["captured_at"]
            pause = True
            with ThreadPoolExecutor(max_workers=1) as reader:
                future = reader.submit(query)
                try:
                    assert at_delivery.wait(5)
                    assert remove_admin_channel_identity(home, "feishu", "alice")
                finally:
                    release.set()
                code, denied = future.result(timeout=5)
        assert code == 200 and denied["error_code"] == "CONVERSATION_STATUS_SCOPE_UNAVAILABLE", denied
        assert denied["effect_outcome"] == "not_started" and "task_status" not in denied
        assert len(tickets) == 3 and len({id(ticket) for ticket in tickets}) == 3
        assert conversation_status_view.build_gateway_status_snapshot is original_build
        code, current = query()
        assert code == 200 and current["task_status"]["user_role"] == "普通用户", current
