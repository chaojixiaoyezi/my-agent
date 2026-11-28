"""真实 Feishu 私聊认证后的状态热读及独立 CLI 解绑交付栅栏。"""

import builtins
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
from http.client import HTTPConnection
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import bounded_http_server, conversation_status_view
from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPHandler
from agent_py_agent.agent.user_space.admin_binding_publication import AdminBindingPublication
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post

_ACTOR = "ou_r4_c10_synthetic"
_PRIVATE_GENERATION = 40731
_IN_HANDLER = ContextVar("c10_private_status_handler", default=None)
_IN_GENERAL_EXECUTOR = ContextVar("c10_general_request_executor", default=None)


def _private_status(server, agent, conversation):
    body = {"command": "/status", "conversation_id": conversation, "metadata": {"channel_chat_type": "p2p"}}
    return _post(server, agent, "/control", body, user=_ACTOR, channel="feishu", conversation=conversation)


# 只给真实 handler 及其重放标记。客户端准备凭据、后台采集和其他线程的文件读写不计入。
@contextmanager
def _observe_handler_source_access(monkeypatch):
    reads = []
    original_handler = GatewayHTTPHandler.do_POST

    @wraps(original_handler)
    def handler(*args, **kwargs):
        token = _IN_HANDLER.set(threading.get_ident())
        try:
            return original_handler(*args, **kwargs)
        finally:
            _IN_HANDLER.reset(token)

    def observe(patch, module, name):
        original = getattr(module, name)

        @wraps(original)
        def checked(*args, **kwargs):
            ident = threading.get_ident()
            if ident in (_IN_HANDLER.get(), _IN_GENERAL_EXECUTOR.get()):
                reads.append(f"{module.__name__}.{name}")
            return original(*args, **kwargs)

        patch.setattr(module, name, checked)
        if module is os:
            for attr in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks"):
                functions = getattr(os, attr)
                if original in functions:
                    patch.setattr(os, attr, functions | {checked})

    with monkeypatch.context() as patch:
        patch.setattr(GatewayHTTPHandler, "do_POST", handler)
        for name in ("stat", "lstat", "open", "scandir", "listdir"):
            observe(patch, os, name)
        observe(patch, builtins, "open")
        observe(patch, sqlite3, "connect")
        observe(patch, sqlite3.dbapi2, "connect")
        if os.name == "posix":
            import fcntl

            observe(patch, fcntl, "flock")
        yield reads


def _timed_status(query):
    start = time.perf_counter()
    try:
        code, payload = query()
    except OSError as error:
        code, payload = None, {"transport_error": type(error).__name__}
    return (time.perf_counter() - start) * 1000, code, payload


def _record_status_observations(record_property, phase, observations, reads):
    durations = sorted(elapsed for elapsed, _, _ in observations)
    results = [
        {
            "http": code,
            "error": payload.get("error_code"),
            "transport_error": payload.get("transport_error"),
            "role": payload.get("task_status", {}).get("user_role"),
            "generation": payload.get("read_view", {}).get("generation"),
        }
        for _, code, payload in observations
    ]
    record_property(f"{phase}_requests", len(durations))
    record_property(f"{phase}_max_ms", round(durations[-1], 3))
    record_property(f"{phase}_p95_ms", round(statistics.quantiles(durations, n=100, method="inclusive")[94], 3))
    record_property(f"{phase}_handler_source_calls", json.dumps(reads))
    record_property(f"{phase}_wire_results", json.dumps(results, ensure_ascii=False))


def _assert_admin_hot(observations, reads):
    assert all(
        code == 200 and payload["ok"] and payload["task_status"]["user_role"] == "管理员"
        and payload["read_view"]["generation"] > 0
        for _, code, payload in observations
    ), observations
    assert not reads, reads
    assert max(elapsed for elapsed, _, _ in observations) < 100, observations


@pytest.mark.skipif(sys.platform != "darwin", reason="私聊热读依赖 Darwin 原生 vnode 通知")
def test_authenticated_feishu_dm_status_stays_hot_with_source_and_view_gate_held(
    tmp_path, monkeypatch, record_property,
):
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, paths):
        assert bind_admin_channel_identity(agent.home_paths.root, "feishu", _ACTOR)

        def query():
            return _private_status(server, agent, "r4-c10-private-hot")

        code, warm = query()
        assert code == 200 and warm["task_status"]["user_role"] == "管理员", warm
        assert warm["read_view"]["generation"] > 0
        with _observe_handler_source_access(monkeypatch) as reads:
            steady = [_timed_status(query) for _ in range(5)]
        _record_status_observations(record_property, "steady", steady, reads)

        entered = threading.Event()
        release = threading.Event()
        source = conversation_status_view.build_gateway_status_snapshot

        def paused(*args, **kwargs):
            entered.set()
            assert release.wait(45), "状态采集测试未释放后台来源"
            return source(*args, **kwargs)

        barrier = threading.Barrier(6)

        def client(_):
            barrier.wait(timeout=5)
            return [_timed_status(query), _timed_status(query)]

        view = server.conversation_status_read_view
        with monkeypatch.context() as patch:
            patch.setattr(conversation_status_view, "build_gateway_status_snapshot", paused)
            paths.inbox.mkdir(parents=True, exist_ok=True)
            (paths.inbox / ".c10-test-refresh").touch()
            view.maintain(limit=1)
            try:
                assert entered.wait(5), "状态刷新未进入真实后台构建"
                with (_observe_handler_source_access(monkeypatch) as blocked_reads,
                      view._lock, ThreadPoolExecutor(max_workers=6) as readers):
                    blocked = [observation for group in readers.map(client, range(6)) for observation in group]
            finally:
                release.set()
        assert len(blocked) == 12
        record_property("blocked_clients", 6)
        _record_status_observations(record_property, "blocked", blocked, blocked_reads)
        _assert_admin_hot(steady, reads)
        _assert_admin_hot(blocked, blocked_reads)
        assert len({payload["read_view"]["generation"] for _, _, payload in blocked}) == 1


def _force_portable_admin_binding(monkeypatch):
    initialize = AdminBindingPublication.__init__

    def portable(instance, *args, **kwargs):
        initialize(instance, *args, **kwargs)
        instance._can_observe = instance._observable = False

    monkeypatch.setattr(AdminBindingPublication, "__init__", portable)


def test_portable_private_status_does_not_hold_general_http_workers(tmp_path, monkeypatch, record_property):
    _force_portable_admin_binding(monkeypatch)
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        assert not server.admin_binding_publication.supports_hot_reads
        assert bind_admin_channel_identity(agent.home_paths.root, "feishu", _ACTOR)

        def private():
            return _private_status(server, agent, "r4-c10b-private")

        def ordinary():
            conversation = "r4-c10b-ordinary"
            return _post(server, agent, "/control", {"command": "/status", "conversation_id": conversation},
                         user=_ACTOR, channel="feishu", conversation=conversation)

        code, frame = private()
        assert code == 200 and frame["task_status"]["user_role"] == "管理员", frame
        code, frame = ordinary()
        assert code == 200 and frame["task_status"]["user_role"] == "普通用户", frame
        executor = server.server._request_executor
        submit = executor.submit
        routes = []

        def observed_submit(callback, *args, **kwargs):
            def run():
                token = _IN_GENERAL_EXECUTOR.set(threading.get_ident())
                routes.append((getattr(callback, "__name__", type(callback).__name__), threading.get_ident()))
                try:
                    return callback(*args, **kwargs)
                finally:
                    _IN_GENERAL_EXECUTOR.reset(token)

            return submit(run)

        checks = []
        authority = server.admin_binding_publication
        verify = authority.delivery_check
        entered, release = threading.Event(), threading.Event()

        def observed_check(version):
            ident = threading.get_ident()
            checks.append((_IN_GENERAL_EXECUTOR.get() == ident, _IN_HANDLER.get() == ident, ident))
            if hold.is_set():
                entered.set()
                assert release.wait(5), "测试未释放最终授权核验"
            return verify(version)

        hold = threading.Event()
        barrier = threading.Barrier(6)

        def client(_):
            barrier.wait(timeout=5)
            return _timed_status(private)

        with monkeypatch.context() as patch:
            patch.setattr(executor, "submit", observed_submit)
            patch.setattr(authority, "delivery_check", observed_check)
            with _observe_handler_source_access(monkeypatch) as reads, ThreadPoolExecutor(max_workers=6) as readers:
                stable = list(readers.map(client, range(6)))
                with server.conversation_status_read_view._lock:
                    business_elapsed, business_code, business_body = _timed_status(private)
                hold.set()
                pending = readers.submit(private)
                try:
                    assert entered.wait(4), "未到达原 socket 的最终授权核验"
                    assert not pending.done()
                    elapsed, other_code, other_body = _timed_status(ordinary)
                    assert not pending.done()
                finally:
                    release.set()
                code, resumed = pending.result(timeout=6)
        _record_status_observations(record_property, "portable_stable", stable, reads)
        record_property("general_executor_dispatches", json.dumps(routes))
        record_property("final_checks", json.dumps(checks))
        record_property("unrelated_status_ms", round(elapsed, 3))
        record_property("business_gate_ms", round(business_elapsed, 3))
        record_property("business_gate_wire", json.dumps({
            "http": business_code, "error": business_body.get("error_code"),
            "role": business_body.get("task_status", {}).get("user_role"),
            "generation": business_body.get("read_view", {}).get("generation"),
        }, ensure_ascii=False))
        assert len(checks) >= 8, checks
        assert all(not general and not handler for general, handler, _ in checks), checks
        assert not reads, reads
        assert all(code == 200 and body["task_status"]["user_role"] == "管理员"
                   for _, code, body in stable), stable
        assert business_code == 200 and business_body["task_status"]["user_role"] == "管理员", business_body
        assert business_body["read_view"]["generation"] == stable[-1][2]["read_view"]["generation"], business_body
        assert code == 200 and resumed["task_status"]["user_role"] == "管理员", resumed
        assert elapsed < 100 and other_code == 200 and other_body["task_status"]["user_role"] == "普通用户", other_body


@pytest.mark.parametrize("portable", [False, True], ids=["native-or-platform", "forced-portable"])
def test_independent_cli_unbind_cannot_deliver_already_parked_admin_status(tmp_path, monkeypatch, portable):
    if portable:
        _force_portable_admin_binding(monkeypatch)
    at_delivery = threading.Event()
    release = threading.Event()
    private_frame = []
    original_watch = bounded_http_server.current_deferred_watch

    def before_delivery():
        ticket = original_watch()
        if isinstance(ticket, conversation_status_view._StatusWatch) and ticket.entry.snapshot is not None:
            private_frame.append(ticket.entry.snapshot.data["result"])
            at_delivery.set()
            assert release.wait(12), "测试未释放已停泊响应"
        return ticket

    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        home = agent.home_paths.root
        conversation = "r4-c10-private-revoke"
        assert bind_admin_channel_identity(home, "feishu", _ACTOR)
        threads = agent.conversation_store.threads
        thread = threads.get_or_create({
            "canonical_user_id": _ACTOR,
            "channel": "feishu",
            "channel_user_id": _ACTOR,
            "channel_conversation_id": conversation,
            "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir),
        })
        threads.update_atomic(thread.thread_id, lambda row: replace(row, compact_generation=_PRIVATE_GENERATION))
        config = tmp_path / "c10-admin-cli.yaml"
        config.write_text(f"my_agent_home: {json.dumps(str(home))}\n", encoding="utf-8")
        repo = Path(__file__).resolve().parents[2]
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPATH": os.pathsep.join(filter(None, (str(repo), os.environ.get("PYTHONPATH"))))}
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as reader:
            if portable:
                code, old_frame = _private_status(server, agent, conversation)
                assert code == 200 and old_frame["task_status"]["user_role"] == "管理员", old_frame
                private_frame.append(old_frame)
                publication = server.admin_binding_publication
                verify = publication.delivery_check

                def before_portable_delivery(version):
                    at_delivery.set()
                    assert release.wait(12), "测试未释放可移植交付核验"
                    return verify(version)

                patch.setattr(publication, "delivery_check", before_portable_delivery)
            else:
                patch.setattr(bounded_http_server, "current_deferred_watch", before_delivery)
            response = reader.submit(_private_status, server, agent, conversation)
            try:
                assert at_delivery.wait(5), "已认证的冷私聊没有停泊并等待管理员帧"
                assert private_frame[0]["task_status"]["user_role"] == "管理员", private_frame
                assert private_frame[0]["task_status"]["compact_generation"] == _PRIVATE_GENERATION, private_frame
                cli = subprocess.run(
                    [sys.executable, "-B", "-m", "agent_py_agent", "--config", str(config),
                     "admin-identities", "remove", f"feishu:{_ACTOR}"],
                    cwd=tmp_path, env=env, capture_output=True, text=True, timeout=8, check=False,
                )
                assert cli.returncode == 0, (cli.stdout, cli.stderr)
                assert f"已解除 feishu:{_ACTOR} 的管理员身份。" in cli.stdout
            finally:
                release.set()
            code, withheld = response.result(timeout=6)
        assert code == 200 and withheld["error_code"] == "CONVERSATION_STATUS_SCOPE_UNAVAILABLE", withheld
        assert withheld["effect_outcome"] == "not_started" and "task_status" not in withheld
        assert str(_PRIVATE_GENERATION) not in json.dumps(withheld)
        code, ordinary = _private_status(server, agent, conversation)
        assert code == 200 and ordinary["task_status"]["user_role"] == "普通用户", ordinary
        assert ordinary["task_status"].get("compact_generation") != _PRIVATE_GENERATION, ordinary


@dataclass
class _StatusWakeSample:
    conversation: str
    order: str
    build_allowed: threading.Event = field(default_factory=threading.Event)
    published: threading.Event = field(default_factory=threading.Event)
    probed: threading.Event = field(default_factory=threading.Event)
    disconnected: threading.Event = field(default_factory=threading.Event)
    notifications: list = field(default_factory=list)
    timings: list = field(default_factory=list)
    response: object = None
    http_ms: float = 0.0


def test_portable_status_publish_wakes_the_original_reactor_ticket(tmp_path, monkeypatch, record_property):
    from agent_py_agent.agent.gateway_parts import http_lanes
    from agent_py_agent.agent.gateway_parts.read_views import ReadView
    from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

    assert http_lanes.PARKED_RECHECK_TICK_SECONDS == 0.125
    _force_portable_admin_binding(monkeypatch)
    with _gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _paths):
        assert not server.admin_binding_publication.supports_hot_reads
        assert bind_admin_channel_identity(agent.home_paths.root, "feishu", _ACTOR)
        reactor = server.server._deferred
        build_publish = ReadView._build_and_publish
        admit, probe, ready = reactor._admit, reactor._probe, reactor._mark_ready
        release, source_completed = reactor._release, reactor._source_completed
        samples = {}

        def lookup(response):
            watch = response.watch
            if isinstance(watch, conversation_status_view._StatusWatch):
                return samples.get(json.loads(watch.key)[-1])
            return None

        def published(view, entry, *args, **kwargs):
            sample = samples.get(json.loads(entry.key)[-1]) if view.name == "conversation_status" else None
            if sample is not None:
                assert sample.build_allowed.wait(5), sample.order
            snapshot = build_publish(view, entry, *args, **kwargs)
            if sample is not None and snapshot is not None:
                sample.published.set()
            return snapshot

        def admitted(response, now):
            if sample := lookup(response):
                sample.response = response
                if sample.order == "before-register":
                    sample.build_allowed.set()
                    assert sample.published.wait(4), sample.order
                    assert response.watch.entry.snapshot is not None
            return admit(response, now)

        def probed(waiting, now, queue):
            responses = tuple(waiting)
            result = probe(responses, now, queue)
            for response in responses:
                sample = lookup(response)
                if sample is not None and not response.ready and not sample.probed.is_set():
                    sample.probed.set()
                    if sample.order == "after-register":
                        sample.build_allowed.set()
            return result

        def marked_ready(response, queue):
            if sample := lookup(response):
                snapshot = response.watch.entry.snapshot
                assert snapshot is not None, sample.order
                sample.timings.append((time.monotonic() - snapshot.published_monotonic) * 1000)
            return ready(response, queue)

        def disconnected(response):
            result = release(response)
            if sample := lookup(response):
                sample.disconnected.set()
            return result

        def notified(response_ref, future):
            response = response_ref()
            if response is not None and (sample := lookup(response)):
                sample.notifications.append(time.monotonic())
            return source_completed(response_ref, future)

        warm_conversation = "r4-c10c-warm"
        code, initial = _private_status(server, agent, warm_conversation)
        assert code == 200 and initial["task_status"]["user_role"] == "管理员", initial
        generation = initial["read_view"]["generation"]
        with monkeypatch.context() as patch, _observe_handler_source_access(monkeypatch) as reads:
            patch.setattr(ReadView, "_build_and_publish", published)
            patch.setattr(reactor, "_admit", admitted)
            patch.setattr(reactor, "_probe", probed)
            patch.setattr(reactor, "_mark_ready", marked_ready)
            patch.setattr(reactor, "_release", disconnected)
            patch.setattr(reactor, "_source_completed", notified)
            warm_samples = []
            for _ in range(5):
                sample = samples[warm_conversation] = _StatusWakeSample(warm_conversation, "after-register")
                sample.http_ms, code, body = _timed_status(lambda: _private_status(server, agent, warm_conversation))
                assert code == 200 and body["task_status"]["user_role"] == "管理员", body
                assert body["read_view"]["generation"] == generation, body
                warm_samples.append(sample)
                del samples[warm_conversation]

            cold_samples = []
            for order in ("before-register", "after-register"):
                conversation = f"r4-c10c-cold-{order}"
                sample = samples[conversation] = _StatusWakeSample(conversation, order)
                sample.http_ms, code, body = _timed_status(lambda: _private_status(server, agent, conversation))
                assert code == 200 and body["task_status"]["user_role"] == "管理员", body
                assert body["read_view"]["generation"] > 0, body
                cold_samples.append(sample)

            conversation = "r4-c10c-disconnected"
            dropped = samples[conversation] = _StatusWakeSample(conversation, "disconnect")
            headers = {"Content-Type": "application/json", "X-User-Id": _ACTOR, "X-Channel": "feishu",
                       "X-Conversation-Id": conversation, **authenticated_headers(agent.home_paths.root)}
            connection = HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=5)
            try:
                connection.request("POST", "/control", json.dumps({
                    "command": "/status", "conversation_id": conversation, "metadata": {"channel_chat_type": "p2p"},
                }), headers)
                assert dropped.probed.wait(4)
                connection.close()
                assert dropped.disconnected.wait(4)
                assert getattr(dropped.response.watch, "_wake", None) is None
            finally:
                connection.close()
                dropped.build_allowed.set()
            assert dropped.published.wait(4)

        all_samples = warm_samples + cold_samples
        record_property("warm_publish_to_reactor_ms", json.dumps([sample.timings for sample in warm_samples]))
        record_property("cold_publish_to_reactor_ms", json.dumps({sample.order: sample.timings for sample in cold_samples}))
        record_property("warm_http_wall_ms", json.dumps([sample.http_ms for sample in warm_samples]))
        record_property("cold_http_wall_ms", json.dumps({sample.order: sample.http_ms for sample in cold_samples}))
        record_property("notified_counts", json.dumps([len(sample.notifications) for sample in all_samples]))
        record_property("handler_source_calls", json.dumps(reads))
        record_property("disconnected_notifications", len(dropped.notifications))
        assert not dropped.notifications and not dropped.timings
        assert not reads, reads
        assert all(len(sample.timings) == 1 and 0 <= sample.timings[0] < 10 for sample in all_samples), [
            (sample.order, sample.timings) for sample in all_samples
        ]
        assert all(sample.notifications for sample in all_samples)
