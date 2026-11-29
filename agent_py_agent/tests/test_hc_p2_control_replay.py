"""经真实 thin client 检查原插话重放与窗口接续。"""

import hashlib
import json
from time import monotonic
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPServer
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver
from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import (
    _FREE,
    _HELD,
    _START_SECONDS,
    _WAIT_SECONDS,
    _gateway,
    _until,
)


def _control_status(client, owner, operation, *, timeout=5):
    observer = NetworkGatewayObserver(SimpleNamespace(
        config=SimpleNamespace(gateway_request_timeout=timeout),
        gateway_request_identity=lambda: {"user_id": owner, "channel": "feishu"},
        gateway_network_headers=lambda: {"X-Gateway-Token": client.token, "X-Conversation-Id": owner},
    ), f"http://127.0.0.1:{client.port}")
    return observer.request_json("GET", f"/control-status/{operation}")


def _bind_stop_lane_like_gateway_process(monkeypatch):
    # 与 gateway_process.py:701-704 对齐：HTTP 启动后把停止车道路由器写入 context.stop_lane_binding。
    orig_context = gateway_loops.GatewayRunContext
    orig_start = GatewayHTTPServer.start
    pending = []

    def create_context(*args, **kwargs):
        context = orig_context(*args, **kwargs)
        pending.append(context)
        return context

    def start_and_bind(server):
        result = orig_start(server)
        router = getattr(getattr(server, "server", None), "_lanes", None)
        bound = router if router and router._stop_executor else None
        for context in pending:
            if not context.stop_lane_binding.done():
                context.stop_lane_binding.set_result(bound)
        pending.clear()
        return result

    monkeypatch.setattr(gateway_loops, "GatewayRunContext", create_context)
    monkeypatch.setattr(GatewayHTTPServer, "start", start_and_bind)


def _control(client, owner, command, message_id, *, expected_turn_id=None, expect_ok=True):
    start = monotonic()
    metadata = {"message_id": message_id}
    if expected_turn_id:
        metadata["expected_turn_id"] = expected_turn_id
    code, result = client.request(owner, "POST", "/control", {
        "command": command, "conversation_id": owner, "metadata": metadata,
    }, timeout=18)
    if code == 202 and result.get("control_state") != "completed":
        operation = result["operation_id"]

        def settled():
            remaining = 18 - (monotonic() - start)
            if remaining <= 0:
                return None
            status, observed = _control_status(client, owner, operation, timeout=remaining)
            return (status, observed) if status == 200 and observed.get("control_state") == "completed" else None

        code, result = _until(settled, message_id, seconds=max(0, 18 - (monotonic() - start)))
    elapsed = monotonic() - start
    print(json.dumps({"stage": message_id, "seconds": elapsed, "http": code}))
    assert elapsed <= 18
    assert code in (200, 202) and result["ok"] is expect_ok, (code, result)
    return result

def test_steer_closeout_and_new_thread_continue_through_http(tmp_path, monkeypatch):
    owner = "wire-a"
    initializing = monotonic()
    _bind_stop_lane_like_gateway_process(monkeypatch)
    with _gateway(tmp_path, monkeypatch) as (client, backend):
        print(json.dumps({"stage": "gateway_and_profiles_ready", "seconds": monotonic() - initializing}))
        turn = client.ask(owner, _HELD, timeout=18)
        assert backend.entered.wait(_START_SECONDS)
        steer = _control(client, owner, "/btw p2-original-steer", "p2-steer", expected_turn_id=turn)
        original = client.processing(turn)
        thread = original["conversation_claim"]["thread_id"]
        dedupe_key = steer["guidance_dedupe_key"]
        assert dedupe_key
        replay_id = "steer-replay-" + hashlib.sha256(
            f"steer_closeout_replay|{thread}|{dedupe_key}".encode(),
        ).hexdigest()[:24]

        stop_start = monotonic()
        stop_code, stop_res = client.request(owner, "POST", "/control", {
            "command": "/stop", "conversation_id": owner,
            "metadata": {"message_id": "p2-stop", "expected_turn_id": turn},
        }, timeout=18)
        assert stop_code in (200, 202) and stop_res.get("ok") is True, (stop_code, stop_res)
        assert stop_res.get("control_state") != "completed", stop_res
        stop_op = stop_res["operation_id"]

        def pending_on_held_turn():
            status, observed = _control_status(client, owner, stop_op, timeout=5)
            if status != 200 or observed.get("control_state") != "stop_convergence_pending":
                return None
            pending = observed.get("details", {}).get("convergence", {}).get("pending", [])
            return observed if any(item.get("kind") == "request" and item.get("id") == turn for item in pending) else None

        _until(pending_on_held_turn, "p2-stop-pending-on-held-turn", seconds=5)
        backend.allow_followup.set()
        backend.release_endpoint("p2-stop-accepted")

        def stop_settled():
            remaining = 18 - (monotonic() - stop_start)
            if remaining <= 0:
                return None
            status, observed = _control_status(client, owner, stop_op, timeout=remaining)
            return (status, observed) if status == 200 and observed.get("control_state") == "completed" else None

        done_code, done_res = _until(stop_settled, "p2-stop", seconds=max(0, 18 - (monotonic() - stop_start)))
        assert done_code == 200 and done_res["ok"] is True, (done_code, done_res)
        proofs = done_res.get("details", {}).get("convergence", {}).get("proofs", {})
        assert all(proofs.get(name) is True for name in (
            "cancel_delivered", "physical_exit", "terminal_committed", "capacity_released",
        )), done_res
        result = client.wait_result(owner, turn)
        assert result["status"] == "interrupted", result

        replay = client.wait_result(owner, replay_id, seconds=_WAIT_SECONDS)
        assert replay["ok"] and replay.get("kind") == "steer_closeout_replay", replay
        assert client.request("wire-b", "GET", f"/result/{replay_id}")[0] in (403, 404)

        new = _control(client, owner, "/new", "p2-new")
        assert new["details"]["binding_confirmed"], new
        assert new["details"]["thread_id"] != thread, new
        backend.entered.clear()
        backend.release.clear()
        backend.allow_followup.clear()
        next_turn = client.ask(owner, _FREE, timeout=18)
        assert backend.entered.wait(_START_SECONDS)
        late = _control(client, owner, "/stop", "p2-late-stop", expected_turn_id=turn, expect_ok=False)
        assert late["error_code"] == "EXECUTION_TARGET_CHANGED", late
        assert not client.processing(next_turn).get("cancel_requested")
        backend.release_endpoint("p2-late-stop-rejected")
        assert client.wait_result(owner, next_turn)["ok"]
        next_record = json.loads((client.paths.terminal / f"{next_turn}.json").read_bytes())
        assert next_record["conversation_claim"]["thread_id"] == new["details"]["thread_id"]
        assert not client.processing(turn) and not client.processing(replay_id)
        ledger = client.paths.root / "input_receipts" / f"{replay_id}.json"
        _until(lambda: ledger.exists() and json.loads(ledger.read_bytes())["state"] == "consumed",
               "原重放入口回执")


def _run_replay_gateway(path, base, ready, shutdown, *, crash_after_queue):
    import os

    import pytest

    from agent_py_agent.agent.gateway_parts import input_delivery_service
    from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import (
        _agent,
        _limit_physical_pool,
        _serve_gateway,
    )

    os.environ["HOME"] = os.environ["MY_AGENT_HOME"] = str(path / "home")
    agent = _agent(path, base, setup_profiles=crash_after_queue, lease_timeout=5)
    with pytest.MonkeyPatch.context() as patch:
        _limit_physical_pool(patch)
        if crash_after_queue:
            queue = input_delivery_service.queue_steer_replay

            def die_at_durable_queue(*args, **kwargs):
                persisted = queue(*args, **kwargs)
                if persisted == "queued":
                    os._exit(73)
                return persisted

            patch.setattr(input_delivery_service, "queue_steer_replay", die_at_durable_queue)
        with _serve_gateway(agent, path) as client:
            ready.send((client.port, client.token, client.paths))
            shutdown.poll(360)


def test_replay_recovers_after_gateway_dies_between_queue_and_guidance_mark(tmp_path):
    import multiprocessing
    from contextlib import contextmanager

    from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import (
        _PROCESS_READY_SECONDS,
        _GatewayWire,
        _prepare_real_owner_context,
        _provider,
    )

    ctx = multiprocessing.get_context("spawn")

    @contextmanager
    def launch(base, *, crash):
        started = monotonic()
        reader, writer = ctx.Pipe(duplex=False)
        stopping, shutdown = ctx.Pipe(duplex=False)
        host = ctx.Process(target=_run_replay_gateway, args=(tmp_path, base, writer, stopping),
                           kwargs={"crash_after_queue": crash})
        host.start()
        writer.close()
        stopping.close()
        try:
            assert reader.poll(_PROCESS_READY_SECONDS), host.exitcode
            client = _GatewayWire(*reader.recv())
            print(json.dumps({"stage": "gateway_listening", "seconds": monotonic() - started, "restart": not crash}))
            yield client, host
        finally:
            reader.close()
            shutdown.close()
            host.join(timeout=12)
            if host.is_alive():
                host.kill()
                host.join(timeout=5)
            assert not host.is_alive()

    owner, message = "wire-a", "p2-replay-crash-edge"
    with _provider(tmp_path) as (base, backend):
        with launch(base, crash=True) as (client, host):
            _prepare_real_owner_context(client, backend)
            original = client.ask(owner, _HELD, timeout=18)
            assert backend.entered.wait(_START_SECONDS)
            processing = client.processing(original)
            thread = processing["conversation_claim"]["thread_id"]
            steer = _control(client, owner, f"/btw {message}", "p2-crash-steer", expected_turn_id=original)
            replay_id = "steer-replay-" + hashlib.sha256(
                f"steer_closeout_replay|{thread}|{steer['guidance_dedupe_key']}".encode(),
            ).hexdigest()[:24]
            # S1-4（D-4）：首次 stop POST 在 HTTP 期限内等待退出证明收敛；本例注入的崩溃点（重放入队）正落在这段
            #   等待里，应答可能随进程一起丢失（code 0）。停止回执与停止义务在执行前已落盘，不影响下面的重放恢复。
            code, stopped = client.request(owner, "POST", "/control", {
                "command": "/stop", "conversation_id": owner,
                "metadata": {"message_id": "p2-crash-stop", "expected_turn_id": original},
            }, timeout=18)
            assert code in (0, 200, 202), (code, stopped)
            backend.allow_followup.set()
            backend.release_endpoint("p2-crash-stop-accepted")
            host.join(timeout=_START_SECONDS)
            assert host.exitcode == 73
            ingress = client.paths.root / "input_receipts" / f"{replay_id}.json"
            saved = json.loads(ingress.read_bytes())
            assert saved["state"] == "queued"
            assert saved["prepared_request"]["metadata"]["steer_closeout_source"] == {
                "request_id": original, "execution_attempt_id": processing["execution_attempt_id"],
                "lease_epoch": processing["lease_epoch"],
            }

        with launch(base, crash=False) as (client, _host):
            result = client.wait_result(owner, replay_id, seconds=_START_SECONDS)
            assert result["ok"] and result["kind"] == "steer_closeout_replay", result
            assert client.wait_result(owner, replay_id) == result
            _until(lambda: json.loads(ingress.read_bytes())["state"] == "consumed", "重放消费回执")
            assert not client.processing(replay_id)
            with backend.lock:
                matching = [payload for _, payload in backend.prompts if message in json.dumps(payload)]
            assert len(matching) == 1
