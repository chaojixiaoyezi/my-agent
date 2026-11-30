"""Idle sockets and incomplete request bodies must not starve the control lane."""
from __future__ import annotations

import concurrent.futures
import socket
import time
from urllib.parse import urlsplit

import pytest

from .load import durable_receipt, json_request, open_loop, wait_until
from .report import percentile, require_target


# LLM: Saturation uses actual connected sockets, never patches the production executor or limits.
# 函数用途: Exercise status and durable ask acceptance while general HTTP workers are occupied.
def run_cliff(scenario_id, gateway, slo_data, slo_report, *, slow_body):
    base = gateway.base_url
    scenario = next(row for row in slo_data["scenarios"] if row["id"] == scenario_id)
    profile = scenario["load_profile"]
    bounds = slo_data["fixture"]
    timeout = profile["timeout_ms"] / 1000
    endpoint = urlsplit(base)
    headers = gateway.headers()

    def worker_count():
        status, body = json_request(base, "/status", headers=headers, timeout=bounds["probe_seconds"])
        assert status == 200, body
        http = body.get("health", {}).get("http", {})
        return http.get("lanes", {}).get("lanes", {}).get("general", {}).get("workers")

    workers = wait_until(worker_count, bounds["startup_seconds"], bounds["poll_seconds"])
    assert workers == scenario["config"]["gateway_http_max_request_workers"]

    def submit_measured(session, timings):
        def submit(_arrival):
            status, body = json_request(base, "/ask", {"prompt": "cliff-fixture", "conversation_id": session,
                "metadata": {"message_id": session}, "delivery_intent": "queue"}, headers=headers,
                timeout=timeout, timings=timings)
            return status, body, durable_receipt(body)
        return open_loop(profile, submit)

    paths = gateway.paths()

    def measure_idle(session, timings):
        samples = submit_measured(session, timings)
        settled = []
        for sample in samples:
            if sample.accepted_at is None:
                continue
            name = f"{sample.request_id}.json"
            try:
                wait_until(lambda: (paths.terminal / name).is_file() and not (paths.processing / name).exists(),
                           bounds["condition_seconds"], bounds["poll_seconds"])
            except AssertionError:
                continue
            sample.completed = True
            settled.append(sample.request_id)
        return {"samples": len(samples), "p99_ms": percentile([sample.latency_ms() for sample in samples], 0.99),
                "observations": [sample.as_dict() for sample in samples], "settled_requests": settled}

    warmup_timings, baseline_timings, ask_timings, status_timings = {}, {}, {}, {}
    # 冷启动后的首次持久输入单独核验，让两份测量都从已就绪的同一进程开始。
    warmup = measure_idle(f"{scenario_id}-w", warmup_timings)
    baseline = measure_idle(f"{scenario_id}-b", baseline_timings)
    sockets = []
    try:
        for _ in range(workers + profile["extra_connections"]):
            sock = socket.create_connection((endpoint.hostname, endpoint.port), timeout=timeout)
            sockets.append(sock)
            if slow_body:
                wire = f"POST /ask HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: {profile['slow_body_bytes']}\r\n"
                wire += "".join(f"{key}: {value}\r\n" for key, value in headers.items())
                sock.sendall((wire + "\r\n{").encode())
        with concurrent.futures.ThreadPoolExecutor() as executor:
            # LLM: Control latency ends at its own response, not when the concurrent ask finishes.
            # 函数用途: Timestamp the status probe independently on the common monotonic clock.
            def status_probe():
                before = time.monotonic()
                status, body = json_request(base, "/status", headers=headers, timeout=timeout, timings=status_timings)
                return status, body, (time.monotonic() - before) * 1000
            status_future = executor.submit(status_probe)
            samples = submit_measured(scenario_id, ask_timings)
            try:
                status_code, status_body, status_ms = status_future.result()
            except (TimeoutError, OSError):
                status_code, status_body, status_ms = 0, {}, profile["timeout_ms"]
        # §7 用同一 Gateway 的单用户空载回执作对照，完整耗时仍保留在原分位数和逐条观测中。
        added_p99 = percentile([sample.latency_ms() for sample in samples], 0.99) - baseline["p99_ms"]
        report = slo_report(scenario_id, profile, samples,
            warmup=warmup, baseline=baseline,
            acceptance_added_p99_ms=added_p99, control_status={"status": status_code,
            "code": status_body.get("error_code"), "latency_ms": status_ms},
            connected_sockets=len(sockets), max_request_workers=workers,
            transport_stages={"ask": ask_timings, "baseline_ask": baseline_timings, "warmup_ask": warmup_timings,
                "status": status_timings,
                # queued disposition证明已入账；现有响应没有服务端提交起止，不能用客户端等待冒充fsync。
                "server_receipt_commit_ms": None,
                "server_receipt_commit_coverage": "unavailable_no_server_commit_span",
                "sent_to_headers_coverage": "combined_server_queue_handler_commit_and_transport"})
    finally:
        for sock in sockets:
            sock.close()
    require_target(report["failures"]["count"] == 0, report)
    for idle in (warmup, baseline):
        require_target(len(idle["settled_requests"]) == idle["samples"] == len(samples), report)
    request_ids = warmup["settled_requests"] + baseline["settled_requests"] + [sample.request_id for sample in samples]
    require_target(len(set(request_ids)) == len(request_ids), report)
    require_target(status_code == 200 and status_ms <= scenario["targets"]["p99_ms"], report)
    require_target(added_p99 <= scenario["targets"]["p99_ms"], report)


# LLM: The Stage 1 key is read from scenario data by the isolated subprocess fixture.
# 函数用途: Reproduce the idle-connection cliff through real HTTP requests.
@pytest.mark.slo
@pytest.mark.parametrize("isolated_gateway", ["cliff_idle"], indirect=True)
def test_idle_connections(isolated_gateway, request, slo_data, slo_report):
    run_cliff("cliff_idle", request.node._slo_gateway, slo_data, slo_report, slow_body=False)


# LLM: Incomplete bodies occupy real general handlers and preserve authentication boundaries.
# 函数用途: Verify slow handlers cannot consume control-lane capacity.
@pytest.mark.slo
@pytest.mark.parametrize("isolated_gateway", ["cliff_slow_handler"], indirect=True)
def test_slow_handlers(isolated_gateway, request, slo_data, slo_report):
    run_cliff("cliff_slow_handler", request.node._slo_gateway, slo_data, slo_report, slow_body=True)
