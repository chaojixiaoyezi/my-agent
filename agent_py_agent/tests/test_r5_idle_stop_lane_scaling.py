"""r5：停止收敛车道空载时的核证次数随变化而不随未结停止数增长；新停止与有新事实的停止仍立即收敛。"""
from __future__ import annotations

import json
import time
from collections import Counter
from http.client import HTTPConnection

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _hold_queued_settlement,
    _obligations,
    _receipt_path,
    _settled,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway

# 模拟空载窗口：早于 120 s 收敛期限，窗口内没有任何事实变化。
_IDLE_WINDOW_SECONDS = 100.0
# 稳态段从这里开始计数：此时每条义务的复查间隔已退到兜底节拍。
_STEADY_FROM_SECONDS = 40.0


class _Clock:
    """只替换停止义务账的墙钟，其余 time 函数照常。"""

    def __init__(self):
        self.now = time.time()

    def __getattr__(self, name):
        return getattr(time, name)

    def time(self):
        return self.now


def _post_stop(gateway, user, conversation, message_id):
    agent, _, server = gateway
    headers = {"Content-Type": "application/json", "X-User-Id": user, "X-Channel": "feishu",
               "X-Conversation-Id": conversation, **GatewayClientCredentials(agent.home_paths.root).headers()}
    body = json.dumps({"conversation_id": conversation, "message_id": message_id}).encode()
    connection = HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=10)
    try:
        connection.request("POST", "/client/turn-stop", body, headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _queued_for(gateway, user, conversation, request_id):
    agent, paths, _ = gateway
    thread = agent.conversation_store.threads.get_or_create({
        "channel": "feishu", "channel_conversation_id": conversation, "channel_user_id": user,
        "canonical_user_id": user, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    path = paths.inbox / f"{request_id}.json"
    write_json_file_atomic(path, {
        "id": request_id, "kind": "ask", "status": "pending", "goal": "synthetic queued turn",
        "user_id": user, "conversation_thread_id": thread.thread_id,
        "conversation": {"channel": "feishu", "channel_conversation_id": conversation,
                         "channel_user_id": user, "canonical_user_id": user},
    })
    return path


def _pending_stops(gateway, count):
    """count 个合成用户各有一条排队请求与一条只等证明的停止（排队终态暂不发表）。"""
    stops = {}
    for number in range(count):
        user, conversation = f"u-syn-{number}", f"c-syn-{number}"
        path = _queued_for(gateway, user, conversation, f"q-syn-{number}")
        code, body = _post_stop(gateway, user, conversation, f"stop-syn-{number}")
        # 宿主繁忙时首个 POST 可能把首送交给车道（executing）；之后由车道按原清单推进到只等证明。
        assert code == 202 and body["control_state"] in {"executing", "stop_convergence_pending"}, body
        stops[body["operation_id"]] = path
    assert _obligations(gateway) == sorted(stops)
    return stops


def _counted_proofs(monkeypatch):
    """按回执计数完整核证（每次都要解析 owner、读运行库与任务链接）。"""
    counts = Counter()
    original = operations._continue_stop_operation_locked

    def counted(agent, paths, receipt, **options):
        counts[receipt.operation_id] += 1
        return original(agent, paths, receipt, **options)

    monkeypatch.setattr(operations, "_continue_stop_operation_locked", counted)
    return counts


def _run_lane(agent, paths, clock, until):
    """按车道返回的等待推进假时钟，逐步跑停止收敛，直到 until。"""
    steps = 0
    while clock.now < until:
        wait = operations.drain_stop_obligations(agent, paths)
        steps += 1
        assert steps < 5000, "车道没有退避"
        if wait is None:
            break
        clock.now = min(until, clock.now + max(wait, 0.01))


@pytest.mark.parametrize("open_stops", [2, 12])
def test_idle_lane_reproves_unchanged_stops_on_a_paced_net_not_every_tick(gateway, monkeypatch, open_stops):
    agent, paths, _ = gateway
    _hold_queued_settlement(monkeypatch)
    stops = _pending_stops(gateway, open_stops)
    clock = _Clock()
    monkeypatch.setattr(stop_convergence, "time", clock)
    counts = _counted_proofs(monkeypatch)
    started = clock.now
    _run_lane(agent, paths, clock, started + _STEADY_FROM_SECONDS)
    warmup = sum(counts.values())
    counts.clear()
    _run_lane(agent, paths, clock, started + _IDLE_WINDOW_SECONDS)
    steady = dict(counts)
    # 空载一分钟里没有任何事实变化：每条停止至多被兜底复查两次，原来每 2 秒一次（约 30 次）。
    assert sum(steady.values()) <= 2 * open_stops, (open_stops, warmup, steady)
    assert all(count <= 2 for count in steady.values()), steady
    # 复查没有放过任何一条，也没有改写结论：全部仍是只等证明的进行中停止。
    assert _obligations(gateway) == sorted(stops)
    for operation_id in stops:
        stored = read_json_file(_receipt_path(gateway, operation_id))
        assert stored["state"] == "stop_convergence_pending", stored["state"]


def test_new_stop_converges_at_once_and_a_quiet_stop_on_its_terminal(gateway, monkeypatch):
    agent, paths, _ = gateway
    # 新停止：排队目标在首个 POST 内结清，四证齐全，不留义务。
    path = _queued_for(gateway, "u-new", "c-new", "q-new")
    code, body = _post_stop(gateway, "u-new", "c-new", "stop-new")
    assert code == 200 and body["control_state"] == "completed", body
    assert _settled(gateway, path) and _obligations(gateway) == []

    # 只等证明的停止先在空载中退到兜底节拍。
    release = _hold_queued_settlement(monkeypatch)
    (operation_id, queued), = _pending_stops(gateway, 1).items()
    lane_woken = []
    unregister = stop_convergence.register_stop_obligation_waker(paths, lambda: lane_woken.append(True))
    try:
        clock = _Clock()
        monkeypatch.setattr(stop_convergence, "time", clock)
        _run_lane(agent, paths, clock, clock.now + _STEADY_FROM_SECONDS)
        assert operations.drain_stop_obligations(agent, paths) > stop_convergence._STOP_CHECK_MAX_SECONDS

        # 原排队目标由领取路径发表终态（不经停止车道）：终态写入唤醒车道，下一拍即核证并确认。
        release()
        from agent_py_agent.agent.gateway_parts.io import try_gateway_turn_transition
        from agent_py_agent.agent.gateway_parts.queue_service import settle_pending_stop_locked

        with try_gateway_turn_transition(paths, queued.stem) as acquired:
            assert acquired
            assert settle_pending_stop_locked(paths, queued, read_json_file(queued))
        assert lane_woken, "终态写入没有唤醒停止车道"
        wait = operations.drain_stop_obligations(agent, paths)
        assert wait is not None and wait <= stop_convergence._STOP_CHECK_BASE_SECONDS
        clock.now += wait
        operations.drain_stop_obligations(agent, paths)
    finally:
        unregister()
    stored = read_json_file(_receipt_path(gateway, operation_id))
    assert stored["state"] == "completed", stored["result"]
    assert stored["result"]["details"]["convergence"]["proofs"] == _ALL_PROVEN
    assert _settled(gateway, queued) and _obligations(gateway) == []


def test_cleanup_outcome_rouses_a_quiet_stop(gateway, monkeypatch):
    agent, paths, _ = gateway
    _hold_queued_settlement(monkeypatch)
    queued, = _pending_stops(gateway, 1).values()
    clock = _Clock()
    monkeypatch.setattr(stop_convergence, "time", clock)
    _run_lane(agent, paths, clock, clock.now + _STEADY_FROM_SECONDS)
    assert operations.drain_stop_obligations(agent, paths) > stop_convergence._STOP_CHECK_MAX_SECONDS
    # 无关清理不唤醒；原目标的本进程资源清理出了结果，车道下一拍提前复查。
    stop_convergence.note_cleanup_started("synthetic-root")
    stop_convergence.run_tracked_cleanup("synthetic-root", lambda: {"main": {"status": "not_selected"},
                                                                     "children": {"ok": True}})
    assert operations.drain_stop_obligations(agent, paths) > stop_convergence._STOP_CHECK_MAX_SECONDS
    stop_convergence.note_cleanup_started(queued.stem)
    stop_convergence.run_tracked_cleanup(queued.stem, lambda: (True, True))
    assert operations.drain_stop_obligations(agent, paths) <= stop_convergence._STOP_CHECK_BASE_SECONDS


def test_lane_rechecks_do_not_count_as_owner_activity(gateway, monkeypatch):
    agent, paths, _ = gateway
    registry = ActiveOwnerRegistry()
    owner = OwnerIdentity.provider_user("feishu", "ou-syn-activity")
    key = (owner.provider, owner.owner_kind, owner.owner_id)
    registry.record(owner)  # 真实入站
    inbound = registry._activity_at[key]
    time.sleep(0.01)

    def advance(_agent, _paths, _operation_id):
        # 车道核证解析原 owner 时与 _resolve_request_agent_for_owner 一样登记该身份。
        registry.record(owner)
        return True

    monkeypatch.setattr(operations, "_advance_stop_obligation", advance)
    assert stop_convergence.note_stop_obligation(paths, "gwctl-msg-" + "a" * 32)
    operations.drain_stop_obligations(agent, paths)
    # 身份仍在表内且登记时刻已刷新，但后台规划器看的活动时刻不被车道复核推进。
    assert registry._recorded_at[key] > inbound and registry._activity_at[key] == inbound
