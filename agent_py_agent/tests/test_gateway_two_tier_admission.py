# LLM: 使用临时队列与替身worker校验准入容量和公平性，不启动真实Gateway；显式配置不被默认值覆盖。
# 模块用途: 回归同会话串行、单用户与全局容量及配置缺省。
"""三层准入(同会话顺序 + 每用户小坑 + 全局大坑)及派发公平性。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from agent.gateway_parts import request_worker as rw
from agent.gateway_parts.paths import GatewayPaths
from agent.settings.defaults import default_agent_config


def _paths(tmp_path: Path) -> GatewayPaths:
    root = tmp_path / "gw"
    return GatewayPaths(
        root=root,
        pid=root / "gateway.pid",
        adapter_pid=root / "adapter.pid",
        state=root / "gateway_state.json",
        heartbeat=root / "gateway_heartbeat.json",
        stop_request=root / "gateway_stop.request",
        log=root / "gateway.log",
        inbox=root / "requests" / "pending",
        processing=root / "requests" / "processing",
        done=root / "requests" / "done",
        failed=root / "requests" / "failed",
        responses=root / "responses",
        history=root / "history.jsonl",
    )


@pytest.fixture()
def fresh_admission(monkeypatch):
    admission = rw.GatewayAdmission()
    monkeypatch.setattr(rw, "admission", admission)
    return admission


def _enqueue(
    paths: GatewayPaths,
    request_id: str,
    user: str,
    created_at: float,
    *,
    conversation_id: str = "",
) -> None:
    paths.inbox.mkdir(parents=True, exist_ok=True)
    payload = {"id": request_id, "kind": "ask", "goal": "g", "user_id": user, "created_at": created_at}
    if conversation_id:
        payload["conversation"] = {
            "canonical_user_id": user,
            "channel": "feishu",
            "channel_conversation_id": conversation_id,
            "channel_user_id": user,
        }
    (paths.inbox / f"{request_id}.json").write_text(json.dumps(payload), encoding="utf-8")


class TestAdmissionAccounting:
    def test_user_and_global_caps_and_release(self, fresh_admission):
        admission = fresh_admission
        assert all(admission.try_acquire("u1", 2, 3) for _ in range(2))
        assert not admission.try_acquire("u1", 2, 3)  # 小坑满
        assert admission.try_acquire("u2", 2, 3)
        assert not admission.try_acquire("u3", 2, 3)  # 大坑满
        assert admission.snapshot() == {
            "total": 3,
            "per_user": {"u1": 2, "u2": 1},
            "per_conversation": {},
        }
        admission.release("u1")
        assert admission.try_acquire("u3", 2, 3)  # 释放即补位
        admission.release("u9")  # 异常路径的多余释放不改账
        assert admission.snapshot()["total"] == 3

    def test_same_conversation_serialized_but_other_conversation_can_run(self, fresh_admission):
        admission = fresh_admission
        assert admission.try_acquire("u1", 8, 500, conversation_key="u1/chat/a")
        assert not admission.try_acquire("u1", 8, 500, conversation_key="u1/chat/a")
        assert admission.try_acquire("u1", 8, 500, conversation_key="u1/chat/b")
        admission.release("u1", conversation_key="u1/chat/a")
        assert admission.try_acquire("u1", 8, 500, conversation_key="u1/chat/a")

    def test_request_user_key_extraction(self):
        assert rw.request_user_key({"user_id": "u-a"}) == "u-a"
        assert rw.request_user_key({"conversation": {"canonical_user_id": "u-b"}}) == "u-b"
        assert rw.request_user_key({}) == "anonymous"
        assert rw.request_user_key({"user_id": "", "conversation": {}}) == "anonymous"
        payload = {
            "conversation": {
                "canonical_user_id": "u-b",
                "channel": "feishu",
                "channel_conversation_id": "oc-chat",
            }
        }
        assert rw.request_conversation_key(payload) == "u-b\x1ffeishu\x1foc-chat"
        assert rw.request_conversation_key({}) == ""


# LLM: 使用替身worker验证原准入两级容量，不启动真实服务；默认提升不覆盖显式小值。
# 类用途: 覆盖队列调度、Owner公平与配置回退。
class TestDispatchPending:
    def test_per_user_cap_queues_excess_and_serves_other_users(self, tmp_path, fresh_admission):
        paths = _paths(tmp_path)
        base = time.time() - 100
        for index in range(12):  # 用户 A 猛甩 12 个(都比 B 早)
            _enqueue(paths, f"a{index:02d}", "user-a", base + index)
        for index in range(2):
            _enqueue(paths, f"b{index}", "user-b", base + 50 + index)
        submitted: list[tuple[str, str]] = []
        limits = rw.AdmissionLimits(user_inflight=8, global_inflight=500)
        claimed = rw.dispatch_pending_requests(
            paths, limits, lambda p, u, _c: submitted.append((p.stem, u))
        )
        assert claimed == 10  # A 只占到小坑 8,B 的 2 个不被 A 的积压饿死
        users = [user for _rid, user in submitted]
        assert users.count("user-a") == 8 and users.count("user-b") == 2
        assert len(list(paths.inbox.glob("*.json"))) == 4  # A 超限的 4 个留在 pending 排队
        assert len(list(paths.processing.glob("*.json"))) == 10

        # 坑释放后,下一轮扫描按顺序补位
        fresh_admission.release("user-a")
        fresh_admission.release("user-a")
        claimed_again = rw.dispatch_pending_requests(
            paths, limits, lambda p, u, _c: submitted.append((p.stem, u))
        )
        assert claimed_again == 2
        assert len(list(paths.inbox.glob("*.json"))) == 2  # 还有 2 个等下一批坑

    def test_global_cap_binds(self, tmp_path, fresh_admission):
        paths = _paths(tmp_path)
        for index in range(5):
            _enqueue(paths, f"r{index}", f"user-{index}", time.time() - 10 + index)
        limits = rw.AdmissionLimits(user_inflight=8, global_inflight=3)
        claimed = rw.dispatch_pending_requests(paths, limits, lambda p, u, c: None)
        assert claimed == 3
        assert fresh_admission.snapshot()["total"] == 3

    def test_blocked_requests_force_rescan_despite_unchanged_inbox(self, tmp_path, fresh_admission):
        paths = _paths(tmp_path)
        _enqueue(paths, "r0", "user-a", time.time() - 5)
        _enqueue(paths, "r1", "user-a", time.time() - 4)
        gate = rw.GatewayInboxScanGate()
        limits = rw.AdmissionLimits(user_inflight=1, global_inflight=10)
        assert rw.dispatch_pending_requests(paths, limits, lambda p, u, c: None, scan_gate=gate) == 1
        time.sleep(0.05)
        # inbox 没有新写入,但还有被限流的请求在排队:扫描门必须放行(否则排队永久卡死)
        assert gate.should_scan(paths.inbox) is True
        fresh_admission.release("user-a")
        assert rw.dispatch_pending_requests(paths, limits, lambda p, u, c: None, scan_gate=gate) == 1

    def test_submit_failure_releases_slot(self, tmp_path, fresh_admission):
        paths = _paths(tmp_path)
        _enqueue(paths, "r0", "user-a", time.time() - 5)

        def boom(_path, _user, _conversation):
            raise RuntimeError("executor down")

        with pytest.raises(RuntimeError):
            rw.dispatch_pending_requests(paths, rw.AdmissionLimits(8, 500), boom)
        assert fresh_admission.snapshot()["total"] == 0  # 提交失败不漏坑

    # 12-22：进程数到顶、系统不给新线程时执行池收不下已认领的请求。处理租约跟着进程走不会过期，不放回待办这条消息就永远没有回答。
    def test_request_the_executor_did_not_take_goes_back_to_the_queue(self, tmp_path, fresh_admission, monkeypatch):
        paths = _paths(tmp_path)
        _enqueue(paths, "r0", "user-a", time.time() - 5, conversation_id="oc-a")
        original = json.loads((paths.inbox / "r0.json").read_text(encoding="utf-8"))

        def no_thread(*_args):
            raise RuntimeError("can't start new thread")

        limits = rw.AdmissionLimits(8, 500)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            rw.dispatch_pending_requests(paths, limits, no_thread)
        assert not list(paths.processing.glob("*.json"))
        waiting = json.loads((paths.inbox / "r0.json").read_text(encoding="utf-8"))
        assert waiting["status"] == "pending" and waiting["deferred_reason"] == "executor_unavailable"
        assert {key: waiting[key] for key in original} == original

        now, taken = time.time(), []
        monkeypatch.setattr(rw.time, "time", lambda: now + 2)
        assert rw.dispatch_pending_requests(paths, limits, lambda claim, *_: taken.append(claim)) == 1
        assert [(claim.request_id, claim.lease_epoch) for claim in taken] == [("r0", 2)]

    def test_same_conversation_stays_pending_until_previous_finishes(self, tmp_path, fresh_admission):
        paths = _paths(tmp_path)
        base = time.time() - 10
        _enqueue(paths, "r0", "user-a", base, conversation_id="oc-a")
        _enqueue(paths, "r1", "user-a", base + 1, conversation_id="oc-a")
        _enqueue(paths, "r2", "user-a", base + 2, conversation_id="oc-b")
        submitted: list[tuple[str, str]] = []

        def submit(path, _user, conversation):
            submitted.append((path.stem, conversation))

        limits = rw.AdmissionLimits(user_inflight=8, global_inflight=500)
        assert rw.dispatch_pending_requests(paths, limits, submit) == 2
        assert [request_id for request_id, _key in submitted] == ["r0", "r2"]
        assert (paths.inbox / "r1.json").exists()

        user_key = "user-a"
        first_conversation = submitted[0][1]
        fresh_admission.release(user_key, conversation_key=first_conversation)
        assert rw.dispatch_pending_requests(paths, limits, submit) == 1
        assert submitted[-1][0] == "r1"

    def test_limits_from_config_defaults_and_bad_values(self):
        class Cfg:
            gateway_user_inflight_limit = 8
            gateway_global_inflight_limit = 500

        limits = rw.AdmissionLimits.from_config(Cfg())
        assert (limits.user_inflight, limits.global_inflight) == (8, 500)

        class Bad:
            gateway_user_inflight_limit = "x"
            gateway_global_inflight_limit = 0

        fallback = rw.AdmissionLimits.from_config(Bad())
        defaults = default_agent_config()
        assert (fallback.user_inflight, fallback.global_inflight) == (
            defaults.gateway_user_inflight_limit, defaults.gateway_global_inflight_limit
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
