"""R5-w51 回归：ReadView 并发读、空长询到期复用快照、TUI 超时诚实文案与结构化诊断、守卫自洁。"""
from __future__ import annotations

import json
import threading
import time
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from agent_py_agent.agent.gateway_parts import conversation_status_view, http_handlers
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.notice_page_delivery import NoticePage, NoticePageDelivery
from agent_py_agent.agent.gateway_parts.read_views import ReadView, directory_stamp
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.admin_channel_identity import (
    bind_admin_channel_identity,
    remove_admin_channel_identity,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli.chat_client_context import post_gateway_json
from agent_py_agent.cli.chat_parts.tui_block_renderer import (
    TuiRenderContext,
    _background_sync_warning,
    render_tui_snapshot,
)
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_threading import (
    _BackgroundPollReport,
    _consume_background_notices,
    _transport_error_name,
)
from agent_py_agent.cli.chat_parts.tui_view_model import TuiSyncObservation
from agent_py_agent.tests import test_architecture_guardrails as guardrails
from agent_py_agent.tests import test_gateway_delegated_scope_contract as gateway_case
from agent_py_agent.tests.kept_helpers import use_every_family
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock
from agent_py_agent.tests.test_r4_parked_binding_delivery import (
    _begin as _begin_scoped,
)
from agent_py_agent.tests.test_r4_parked_binding_delivery import (
    _end as _end_scoped,
)
from agent_py_agent.tests.test_takeover_p1_notice_wire import (
    append,
    begin,
    bind,
    eventually,
    finish,
)
from agent_py_agent.tests.test_takeover_p1_notice_wire import gateway as gateway


def _idling(parked):
    """已读完首页、正等变化或到期的停泊连接数。首页还没读完时到期走的是另一条路，要先等到这里再推进时钟。"""
    with parked._lock:
        return sum(getattr(row.watch, "_watch", None) is not None for row in parked._waiting.values())


def test_read_view_60_concurrent_owner_reads_scale_and_preserve_single_flight_and_c20():
    """60 路并发 _CurrentRead 按有界工位并行提速，同 scope 单飞与 C20 watch_complete_after 不变。"""
    view = ReadView("conversation_status", refresh_interval_seconds=60.0, max_workers=8)
    assert view.max_workers == 8

    active = [0]
    peak = [0]
    lock = threading.Lock()
    worker_names: set[str] = set()
    # 前 56 次每 8 个必须同时在场才放行：串行或工位不足 8 个就永远凑不齐，不靠总耗时推断并行。
    together = threading.Barrier(8)

    def build_notice(index: int):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            worker_names.add(threading.current_thread().name)
        if index < 56:
            together.wait()
        with lock:
            active[0] -= 1
        return index

    futures = [view.submit_owner_read(f"owner-{idx}", partial(build_notice, idx)) for idx in range(60)]
    assert [future.result() for future in futures] == list(range(60))
    assert peak[0] == 8, f"应 8 路并发且不越过 max_workers=8，实测峰值 {peak[0]}"
    assert all(name.startswith("read-view-conversation_status-") for name in worker_names)

    # 验证同一 _Scope 严格单飞 + C20 watch_complete_after 正确触发。
    scope_active = [0]
    scope_peak = [0]
    scope_calls = [0]
    woken = threading.Event()
    enter_second = threading.Event()
    release_second = threading.Event()

    def build_scope():
        with lock:
            scope_active[0] += 1
            scope_peak[0] = max(scope_peak[0], scope_active[0])
            call_no = scope_calls[0] = scope_calls[0] + 1
        if call_no == 2:
            enter_second.set()
            assert release_second.wait(5)
        with lock:
            scope_active[0] -= 1
        return {"version": call_no}, "complete"

    first, meta = view.read("scope-a", build_scope, owner="owner-a", first_wait_seconds=60.0)
    assert first is not None and first.data == {"version": 1} and meta["state"] == "ready"
    unsub = view.watch_complete_after("scope-a", first, woken.set)
    try:
        view.note_scope_write("scope-a", owner="owner-a", reference="ref-1")
        # 多次并发踢同一 scope 只能有一个后台构建执行。
        for _ in range(5):
            view._kick(view._scopes["scope-a"])
        assert enter_second.wait(3)
        view.note_scope_write("scope-a", owner="owner-a", reference="ref-2")
        release_second.set()
        assert woken.wait(3)
        eventually(lambda: view.peek_published("scope-a").data["version"] >= 3)
        assert scope_peak[0] == 1
    finally:
        unsub()


def test_conversation_status_read_workers_derived_from_http_capacity_config(monkeypatch):
    """conversation_status 读视图并发数从现有 HTTP 容量配置与容量画像派生，无写死魔法常数。"""
    monkeypatch.setattr(conversation_status_view, "capacity_profile_status", lambda: None)
    low = SimpleNamespace(server=SimpleNamespace(_deferred=SimpleNamespace(resume_capacity=1), max_request_workers=4))
    mid = SimpleNamespace(server=SimpleNamespace(_deferred=SimpleNamespace(resume_capacity=4), max_request_workers=16))
    default_srv = SimpleNamespace(
        server=SimpleNamespace(_deferred=SimpleNamespace(resume_capacity=8), max_request_workers=32)
    )
    assert conversation_status_view._conversation_status_read_workers(low) == 1
    assert conversation_status_view._conversation_status_read_workers(mid) == 4
    assert conversation_status_view._conversation_status_read_workers(default_srv) == 8

    # 容量画像开启时受 gateway_ready_workers 派生上界约束，显式低配置仍受 http_budget 约束。
    monkeypatch.setattr(
        conversation_status_view,
        "capacity_profile_status",
        lambda: {"derived": {"gateway_ready_workers": {"value": 9}}},
    )
    high = SimpleNamespace(server=SimpleNamespace(_deferred=SimpleNamespace(resume_capacity=32), max_request_workers=128))
    assert conversation_status_view._conversation_status_read_workers(high) == 9
    assert conversation_status_view._conversation_status_read_workers(mid) == 4


def test_notice_page_idle_long_poll_timeout_reuses_snapshot_without_second_read(gateway, monkeypatch):
    """空长询自然到期且 owner/会话/线程/流/stamp/写水位均未变时，复用已有快照而不二次全读。"""
    server, agent, client = gateway
    thread = bind(agent, "idle-reuse")
    seed = client.request_background_notices("idle-reuse", after=0, cursor_thread_id=thread)
    assert seed["ok"] and seed["thread_id"] == thread

    kept_files.enable_gateway_on_startup(server.paths.root)
    use_every_family(agent.home_paths.owner_home_dir)
    calls = [0]
    original_read = http_handlers.read_gateway_client_notices

    def counted_read(*args, **kwargs):
        calls[0] += 1
        return original_read(*args, **kwargs)

    monkeypatch.setattr(http_handlers, "read_gateway_client_notices", counted_read)
    started = time.monotonic()
    page = client.request_background_notices(
        "idle-reuse",
        after=seed["cursor"],
        event_after=seed["event_cursor"],
        event_stream_id=seed["event_stream_id"],
        cursor_thread_id=thread,
        wait=0.25,
    )
    elapsed = time.monotonic() - started
    assert elapsed >= 0.2
    assert page["ok"] is True
    assert page["thread_id"] == thread
    assert page["cursor"] == seed["cursor"]
    assert page["event_cursor"] == seed["event_cursor"]
    assert page["event_stream_id"] == seed["event_stream_id"]
    assert not page["notices"] and not page["transcript_events"]
    assert calls[0] == 1, f"未变空长询到期应复用首读快照（1 次读），实际 {calls[0]} 次"
    eventually(lambda: server.server._deferred.counts() == (0, 0))


@pytest.mark.parametrize("trigger", ["new_message", "thread_rebind", "write_watermark", "uncertain_stamp"])
def test_notice_page_long_poll_falls_back_to_full_read_when_invariant_changes_or_uncertain(
    gateway, monkeypatch, trigger, request,
):
    """任何新事件、线程换绑、写水位推进或 stamp 不确定时，绝不误复用旧快照，必须回退完整读取。"""
    server, agent, client = gateway
    session = f"fallback-{trigger}"
    thread = agent.conversation_store.threads.get_or_create({
        "canonical_user_id": "local-agent",
        "channel": "chat",
        "channel_conversation_id": session,
        "channel_user_id": "local-agent",
        "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    }).thread_id
    seed = client.request_background_notices(session, after=0, cursor_thread_id=thread)
    assert seed["ok"] and seed["thread_id"] == thread

    calls = [0]
    original_read = http_handlers.read_gateway_client_notices

    def counted_read(*args, **kwargs):
        calls[0] += 1
        return original_read(*args, **kwargs)

    monkeypatch.setattr(http_handlers, "read_gateway_client_notices", counted_read)

    if trigger == "uncertain_stamp":
        from agent_py_agent.agent.gateway_parts import idle_notice_page

        original_stamp = idle_notice_page._NoticeWatch.read_stamp

        def uncertain_after_first(watch, *, pre_read=False):
            if pre_read:
                return original_stamp(watch, pre_read=True)
            return None, ()

        monkeypatch.setattr(idle_notice_page._NoticeWatch, "read_stamp", uncertain_after_first)
        result = client.request_background_notices(
            session,
            after=seed["cursor"],
            event_after=seed["event_cursor"],
            event_stream_id=seed["event_stream_id"],
            cursor_thread_id=thread,
            wait=0.25,
        )
        assert result["ok"] is True and result["thread_id"] == thread
        assert calls[0] == 2, f"stamp 不确定时不得复用旧快照，应回退完整重读（实际 {calls[0]} 次）"
        eventually(lambda: server.server._deferred.counts() == (0, 0))
        return

    product_clock = request.getfixturevalue("product_clock")
    with ExitStack() as stack:
        conn = begin(
            server,
            stack,
            session,
            thread,
            wait=0.6,
            cursor=seed["cursor"],
            stream=seed["event_stream_id"],
        )
        eventually(lambda: _idling(server.server._deferred) == 1 and calls[0] == 1)
        if trigger == "new_message":
            msg = append(agent, thread, "new-notice-during-wait")
        elif trigger == "thread_rebind":
            new_thread = agent.conversation_store.threads.succeed(thread).thread_id
        elif trigger == "write_watermark":
            from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
            from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

            scope = GatewayControlScope(
                "local-agent", "chat", session, resolved_owner=OwnerIdentity.local_main()
            )
            conversation_status_view.note_conversation_status_write(server.paths, scope, reference="manual-bump")

        product_clock.now += 0.7  # 变化先发生，长询随后才到期
        status, result = finish(conn)

    assert status == 200
    assert calls[0] >= 2, f"trigger={trigger} 不得复用旧快照，应回退完整重读"
    if trigger == "new_message":
        assert [row["message_id"] for row in result["notices"]] == [msg.message_id]
        assert result["cursor"] > seed["cursor"]
    elif trigger == "thread_rebind":
        assert result["cursor_reset"] is True
        assert result["cursor_reset_reason"] == "thread_changed"
        assert result["thread_id"] == new_thread
    else:
        assert result["ok"] is True and result["thread_id"] == thread
    eventually(lambda: server.server._deferred.counts() == (0, 0))


def test_notice_page_idle_reuse_still_enforces_private_revocation_on_expiry(tmp_path, monkeypatch, product_clock):
    """空长询期间外部解除管理员身份绑定，到期发送前仍严格拦截并返回 403。"""
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _):
        home = agent.home_paths.root
        bind_admin_channel_identity(home, "feishu", "alice")
        thread = agent.conversation_store.threads.get_or_create({
            "canonical_user_id": "alice",
            "channel": "feishu",
            "channel_user_id": "alice",
            "channel_conversation_id": "revoke-idle",
        }).thread_id
        base_body = {
            "conversation_id": "revoke-idle",
            "cursor_thread_id": thread,
            "metadata": {"channel_chat_type": "p2p"},
        }
        status, seed = gateway_case._post(
            server, agent, "/client/notices", base_body, user="alice", conversation="revoke-idle"
        )
        assert status == 200 and seed["ok"]

        from concurrent.futures import ThreadPoolExecutor

        wait_body = {
            **base_body,
            "after": seed["cursor"],
            "event_after": seed["event_cursor"],
            "event_stream_id": seed["event_stream_id"],
            "wait": 0.45,
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                gateway_case._post,
                server,
                agent,
                "/client/notices",
                wait_body,
                user="alice",
                conversation="revoke-idle",
            )
            eventually(lambda: _idling(server.server._deferred) == 1)
            assert remove_admin_channel_identity(home, "feishu", "alice")
            product_clock.now += 0.5  # 先解除身份，长询随后才到期
            code, denied = fut.result()
        assert code == 403 and denied["error_code"] == "NOTICE_WAIT_OWNER_UNAVAILABLE"
        eventually(lambda: server.server._deferred.counts() == (0, 0))


def test_notice_page_expiry_reuse_offloads_path_stat_off_source_deadline_caller(tmp_path):
    """ASTRA-A03 单元回归：source_deadline 严禁在调用线程（停泊 reactor）执行慢路径 stat，须卸载至 ReadView 并发工位。"""
    probe_file = tmp_path / "thread-probe.json"
    probe_file.write_text("{}", encoding="utf-8")
    initial_stamps = http_handlers._capture_notice_path_stamps((probe_file,))
    assert initial_stamps is not None

    view = ReadView("conversation_status", refresh_interval_seconds=60.0, max_workers=2)
    scope = GatewayControlScope("alice", "chat", "conv-offload")
    owner = OwnerIdentity.local_main()
    options = {"after": 0, "event_after": 0, "event_stream_id": "stream-a"}

    class _FastMatchingWatch:
        source_key = (str(tmp_path), 1)
        _before = ((1, 2), ())

        def read_stamp(self):
            return self._before

        def changed(self, stamp):
            return stamp != self._before

    check_entered = threading.Event()
    check_release = threading.Event()
    check_threads: list[str] = []
    build_calls = [0]
    wakes = threading.Semaphore(0)

    def slow_reuse_check() -> bool:
        check_threads.append(threading.current_thread().name)
        check_entered.set()
        check_release.wait()
        return http_handlers._capture_notice_path_stamps((probe_file,)) == initial_stamps

    def build_page(_owner, _version):
        build_calls[0] += 1
        return NoticePage.freeze(
            {
                "ok": True,
                "binding_state": "confirmed",
                "thread_id": "thread-a",
                "cursor": 0,
                "event_cursor": 0,
                "event_stream_id": "stream-a",
                "notices": [],
                "transcript_events": [],
            },
            owner_id="local/main",
            watch=_FastMatchingWatch(),
            options=options,
            binding=None,
            reuse_check=slow_reuse_check,
            reuse_binding=("store-marker", "thread-a"),
            reuse_watermark_check=lambda: True,
        )

    delivery = NoticePageDelivery(
        scope=scope,
        owner_key="local/main",
        owner=owner,
        publication=None,
        binding_version=None,
        resolve_binding=lambda _snap: (owner, "local/main"),
        shared_refresh=lambda: None,
        binding_view=view,
        view=view,
        build=build_page,
        seconds=0.2,
        source_timeout=2.0,
        hub=None,
    )
    delivery.start(lambda _future: wakes.release())
    wakes.acquire()
    assert delivery.changed({}) is False
    assert build_calls[0] == 1

    caller_thread = threading.current_thread().name
    started = time.monotonic()
    try:
        # 慢检查一直卡着，调用照样返回：它若在本线程里做，这里就回不来。
        next_deadline = delivery.source_deadline(started)
        assert next_deadline == pytest.approx(started + 2.0)
        check_entered.wait()
        assert check_threads and check_threads[0] != caller_thread
        assert check_threads[0].startswith("read-view-conversation_status-")
    finally:
        check_release.set()

    wakes.acquire()
    assert delivery.changed({}) is True
    code, page = delivery.response(scope)
    assert code == 200 and isinstance(page, NoticePage)
    assert page.thread_id == "thread-a"
    assert page.binding == ("store-marker", "thread-a")
    assert build_calls[0] == 1, f"未变空长询复用应保持 1 次构建，实际 {build_calls[0]} 次"


def test_notice_page_slow_expiry_stat_does_not_stall_shared_reactor_for_other_owner(tmp_path, monkeypatch, product_clock):
    """ASTRA-A03 实连交错回归：owner A 到期路径 stat 慢阻塞期间，健康 owner B 仍按预算送出、复用并回收。"""
    monkeypatch.setattr(
        gateway_case,
        "AgentConfig",
        partial(
            gateway_case.AgentConfig,
            gateway_http_max_request_workers=16,
            gateway_http_max_outstanding_requests=64,
            gateway_event_hub_ring_events=8,
            gateway_http_socket_timeout_seconds=6.0,
        ),
    )
    with gateway_case._gateway(tmp_path, monkeypatch, scoped=True) as (server, agent, _), ExitStack() as stack:
        home = agent.home_paths.root
        bind_admin_channel_identity(home, "feishu", "alice")
        thread_a = agent.conversation_store.threads.get_or_create({
            "canonical_user_id": "alice",
            "channel": "feishu",
            "channel_user_id": "alice",
            "channel_conversation_id": "conv-a",
        }).thread_id
        # 为独立隔离 owner bob 创建真实会话线程（不复用 alice 的 owner_home）。
        code_new_b, res_new_b = _end_scoped(
            _begin_scoped(
                stack,
                server,
                agent,
                "/control",
                "bob",
                "feishu",
                "conv-b",
                {
                    "command": "/new",
                    "conversation_id": "conv-b",
                    "metadata": {"channel_chat_type": "p2p", "message_id": "new-b-1"},
                },
            )
        )
        assert code_new_b == 200 and res_new_b["ok"] is True

        base_a = {"conversation_id": "conv-a", "cursor_thread_id": thread_a, "metadata": {"channel_chat_type": "p2p"}}
        base_b_probe = {"conversation_id": "conv-b", "cursor_thread_id": "", "metadata": {"channel_chat_type": "p2p"}}
        code_a0, seed_a = _end_scoped(_begin_scoped(stack, server, agent, "/client/notices", "alice", "feishu", "conv-a", base_a))
        code_b0, probe_b = _end_scoped(_begin_scoped(stack, server, agent, "/client/notices", "bob", "feishu", "conv-b", base_b_probe))
        assert code_a0 == 200 and seed_a["ok"] is True and seed_a["thread_id"] == thread_a
        assert code_b0 == 200 and probe_b["ok"] is True and probe_b["binding_state"] == "confirmed" and probe_b["thread_id"]
        thread_b = probe_b["thread_id"]
        assert thread_b != thread_a
        # 使用已锚定 thread_b 再次取种，拿到真实 event_stream_id，确保后续 bob 长询真正进入 idle 停泊。
        base_b = {"conversation_id": "conv-b", "cursor_thread_id": thread_b, "metadata": {"channel_chat_type": "p2p"}}
        code_b1, seed_b = _end_scoped(_begin_scoped(stack, server, agent, "/client/notices", "bob", "feishu", "conv-b", base_b))
        assert code_b1 == 200 and seed_b["ok"] is True and seed_b["thread_id"] == thread_b and seed_b["event_stream_id"]

        for owner_home in (agent.home_paths.owner_home_dir, home / "owners/providers/feishu/users/bob"):
            use_every_family(owner_home)
        read_calls = {"conv-a": 0, "conv-b": 0}
        original_read = http_handlers.read_gateway_client_notices

        def counted_read(*args, **kwargs):
            scope_arg = kwargs.get("scope")
            conv_id = getattr(scope_arg, "conversation_id", "")
            if conv_id in read_calls:
                read_calls[conv_id] += 1
            return original_read(*args, **kwargs)

        monkeypatch.setattr(http_handlers, "read_gateway_client_notices", counted_read)

        a_stat_count = [0]
        a_stat_lock = threading.Lock()
        a_stat_entered = threading.Event()
        a_stat_release = threading.Event()
        slow_stat_threads: list[str] = []
        original_stamp = http_handlers._notice_path_stamp

        def controlled_path_stamp(path):
            if path is not None and thread_a in str(path):
                with a_stat_lock:
                    a_stat_count[0] += 1
                    hit = a_stat_count[0]
                # 首读会采集读前/读后两次 stamp，第 3 次起才是到期 reuse_check 路径。
                if hit == 3:
                    slow_stat_threads.append(threading.current_thread().name)
                    a_stat_entered.set()
                    a_stat_release.wait()
            return original_stamp(path)

        monkeypatch.setattr(http_handlers, "_notice_path_stamp", controlled_path_stamp)

        wait_a = {
            **base_a,
            "after": seed_a["cursor"],
            "event_after": seed_a["event_cursor"],
            "event_stream_id": seed_a["event_stream_id"],
            "wait": 0.15,
        }
        wait_b = {
            **base_b,
            "after": seed_b["cursor"],
            "event_after": seed_b["event_cursor"],
            "event_stream_id": seed_b["event_stream_id"],
            "wait": 0.15,
        }
        wait_b_long = {**wait_b, "wait": 5.0}

        parked = server.server._deferred
        conn_a = _begin_scoped(stack, server, agent, "/client/notices", "alice", "feishu", "conv-a", wait_a)
        try:
            eventually(lambda: _idling(parked) == 1)
            product_clock.now += 0.2  # A 读完首页、停下来等之后才到期，到期检查卡在慢路径 stat 上
            a_stat_entered.wait()
            assert slow_stat_threads == [slow_stat_threads[0]]
            assert slow_stat_threads[0].startswith(("read-view-notice_page-", "read-view-conversation_status-")), slow_stat_threads
            assert "parked" not in slow_stat_threads[0]

            # 在 owner A 慢 stat 仍未返回期间，验证共享停泊 reactor 对健康 owner B 的停泊、断连回收与到期送出均不受阻滞。
            conn_b_drop = _begin_scoped(stack, server, agent, "/client/notices", "bob", "feishu", "conv-b", wait_b_long)
            eventually(lambda: parked.counts() == (2, 0))
            conn_b_drop.close()
            eventually(lambda: parked.counts() == (1, 0))

            before_b_reads = read_calls["conv-b"]
            conn_b = _begin_scoped(stack, server, agent, "/client/notices", "bob", "feishu", "conv-b", wait_b)
            eventually(lambda: _idling(parked) == 1)  # B 真的停下来等了，A 卡在到期检查里不算
            product_clock.now += 0.2
            code_b, res_b = _end_scoped(conn_b)
            assert not a_stat_release.is_set(), "健康 owner B 必须在 owner A 慢 stat 释放前按预算完成"
            assert code_b == 200 and res_b["ok"] is True and res_b["thread_id"] == thread_b
            assert read_calls["conv-b"] - before_b_reads == 1, "健康 owner B 也应命中 1 次读取的空长询快照复用"
            eventually(lambda: parked.counts() == (1, 0))
        finally:
            a_stat_release.set()

        code_a, res_a = _end_scoped(conn_a)
        assert code_a == 200 and res_a["ok"] is True and res_a["thread_id"] == thread_a
        assert read_calls["conv-a"] == 1, f"owner A 未变到期复用应保持 1 次读取，实际 {read_calls['conv-a']} 次"
        eventually(lambda: parked.counts() == (0, 0))


def test_tui_timeout_error_renders_honest_timeout_label_and_bounded_diagnostics(monkeypatch):
    """TimeoutError 诚实展示为'响应超时'，保留有界脱敏诊断记录与原游标/原画面，非超时仍展示'连接失败'。"""
    timeout_obs = TuiSyncObservation("transport", "/client/notices", 0, "TimeoutError", 5750, 0, "")
    conn_obs = TuiSyncObservation("transport", "/client/notices", 0, "ConnectionRefusedError", 12, 0, "")
    subagent_timeout = TuiSyncObservation("transport", "/client/agent-view", 0, "TimeoutError", 5002, 0, "selected_agent")

    assert _background_sync_warning(timeout_obs) == "  状态刷新失败（响应超时），正在重试"
    assert _background_sync_warning(conn_obs) == "  状态刷新失败（连接失败），正在重试"
    assert _background_sync_warning(subagent_timeout) == "  子代理详情刷新失败（响应超时），正在重试"
    assert _transport_error_name(URLError(TimeoutError("timed out"))) == "TimeoutError"
    assert _transport_error_name(URLError("plain reason")) == "URLError"

    # post_gateway_json 在 URLError(TimeoutError) 下精确保留 TimeoutError。
    def fake_urlopen(_req, timeout=None):
        raise URLError(TimeoutError("timed out"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    stub_agent = SimpleNamespace(
        config=SimpleNamespace(gateway_port=8420, my_agent_home=""),
        owner_identity=None,
    )
    monkeypatch.setattr(
        "agent_py_agent.cli.chat_client_context.owner_identity_from_config",
        lambda _cfg: SimpleNamespace(provider="local", owner_kind="main", owner_id="main"),
    )
    monkeypatch.setattr(
        "agent_py_agent.cli.chat_client_context.gateway_client_credentials",
        lambda _agent: SimpleNamespace(headers=lambda: {}),
    )
    status, body = post_gateway_json(stub_agent, "/client/notices", {"conversation_id": "s1"}, timeout=1.0)
    assert status == 0 and body["transport_error"] == "TimeoutError" and body["failure_kind"] == "transport_transient"

    # 端到端通过 _consume_background_notices 验证：失败时保留原游标、保留原显示帧、写入有界结构化诊断。
    runtime = TuiRuntime("session-w51")
    runtime.background_message_thread_id = "thread-1"
    runtime.background_message_cursor = 128
    runtime.background_event_stream_id = "stream-1"
    runtime.publish_background_response("已有画面内容", thread_id="thread-1", message_id="msg-1")
    prior_blocks = runtime.store.snapshot().stable_blocks
    runtime._foreground_request_refs = (threading.Lock(), [True], ["gwreq-msg-w51"])

    cursors = [5]
    seen: set[tuple[str, str]] = set()
    reports: list[_BackgroundPollReport] = []

    class _TimeoutAgent:
        supports_notice_thread_cursor = True

        def request_background_notices(self, *_args, **_kwargs):
            return {
                "ok": False,
                "binding_state": "unavailable",
                "failure_kind": "transport_transient",
                "transport_error": "TimeoutError",
                "http_status": 0,
            }

    for _ in range(250):
        ok = _consume_background_notices(
            _TimeoutAgent(), "session-w51", runtime, [None], seen, cursors, on_report=reports.append,
        )
        assert ok is False

    # 原游标与原画面 100% 保留。
    assert runtime.background_message_thread_id == "thread-1"
    assert runtime.background_message_cursor == 128
    assert runtime.background_event_stream_id == "stream-1"
    assert cursors == [5]
    assert runtime.store.snapshot().stable_blocks == prior_blocks

    # 诊断记录有界且保留精确结构化字段（250 次失败仍严格受 max_diagnostics 封顶）。
    diagnostics = list(runtime._background_sync_diagnostics)
    assert len(diagnostics) == runtime.store.reducer.max_diagnostics
    last = diagnostics[-1]
    assert last["route"] == "/client/notices"
    assert last["stage"] == "fetch"
    assert last["source"] == "transport"
    assert last["cause"] == "TimeoutError"
    assert last["http_status"] == 0
    assert last["session_id"] == "session-w51"
    assert last["thread_id"] == "thread-1"
    assert last["request_id"] == "gwreq-msg-w51"
    assert last["message_cursor"] == 128 and last["event_cursor"] == 5

    # 渲染底栏诚实展示“响应超时”而非“连接失败”。
    obs = reports[-1].observation()
    assert runtime.publish_background_sync_observation(obs)
    frame = render_tui_snapshot(
        runtime.store.snapshot(),
        TuiRenderContext(width=100, background_sync_failed=True, background_sync_observation=obs),
    )
    footer_text = "".join(fragment[1] for fragment in frame.footer)
    assert "响应超时" in footer_text
    assert "连接失败" not in footer_text


def test_slice2_allowlist_has_zero_vararg_guardrail_offenders_and_directory_stamp_contract(tmp_path):
    """白名单内所有生产模块均通过 *args/**kwargs 守卫，且 directory_stamp 同时兼容单路径与序列。"""
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    single = directory_stamp(dir_a)
    pair = directory_stamp((dir_a, dir_b))
    assert len(single) == 1 and single[0] is not None
    assert len(pair) == 2 and pair[0] == single[0] and pair[1] is not None

    allowlist = (
        "agent_py_agent/agent/gateway_parts/read_views.py",
        "agent_py_agent/agent/gateway_parts/conversation_status_view.py",
        "agent_py_agent/agent/gateway_parts/notice_page_delivery.py",
        "agent_py_agent/agent/gateway_parts/bounded_http_server.py",
        "agent_py_agent/agent/gateway_parts/http_lanes.py",
        "agent_py_agent/agent/gateway_parts/http_service.py",
        "agent_py_agent/agent/gateway_parts/http_handlers.py",
        "agent_py_agent/cli/chat_parts/tui_block_renderer.py",
        "agent_py_agent/cli/chat_parts/tui_threading.py",
        "agent_py_agent/cli/chat_client_context.py",
    )
    for rel in allowlist:
        path = Path(__file__).resolve().parents[2] / rel
        assert guardrails._var_parameter_offenders_in_path(
            path, rel, "args", guardrails.BUNDLE_VARARG_FUNCTION_EXEMPTIONS
        ) == [], rel
        assert guardrails._var_parameter_offenders_in_path(
            path, rel, "kwargs", guardrails.BUNDLE_KWARG_FUNCTION_EXEMPTIONS
        ) == [], rel
        assert json.dumps(rel)
