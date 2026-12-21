"""只测 Gateway HTTP 入口、模型/工具等待池及 Chat SSE；不启动业务调度或读取用户配置。"""
from __future__ import annotations

import gc
import json
import os
import re
import sys
import threading
import time
import tracemalloc
from collections import Counter
from concurrent.futures import Future
from contextvars import copy_context
from http.server import BaseHTTPRequestHandler
from queue import Empty, SimpleQueue

from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.common.capacity_profile import initialize_capacity_profile
from agent_py_agent.agent.concurrency.daemon_executor import apply_core_resident_threads
from agent_py_agent.agent.concurrency.work_item_pool import MODEL_CALL_POOL, TOOL_WAIT_POOL, gateway_work_item_retirement
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.settings.config import AgentConfig

TOOL = {"name": "bench_sum", "description": "Add synthetic integers",
        "input_schema": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                         "required": ["a", "b"]}}


def pooled(pool, fn):
    result = Future()

    def run():
        try:
            result.set_result(fn())
        except BaseException as exc:
            result.set_exception(exc)  # 在发起本次工作项的 HTTP 线程原样抛回，不能把出错当成空答复。

    handle = pool.submit(run, context=copy_context())
    handle.join()
    return result.result()


class EchoTurn(BaseHTTPRequestHandler):
    def log_message(self, *_):
        return

    def do_POST(self):
        self.server.activity.put(1)
        try:
            self.echo_turn()
        finally:
            self.server.activity.put(-1)

    def echo_turn(self):
        seq, turn, material = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        backend = self.server.backend
        asked = pooled(MODEL_CALL_POOL, lambda: backend.generate(
            f"sum:{seq}:{turn}\n{material}", tools=[TOOL]))
        block, = asked.tool_use_blocks
        args = block["input"]
        if block["name"] != TOOL["name"] or args != {"a": seq, "b": turn}:
            raise ValueError("synthetic tool frame did not match its request")
        total = pooled(TOOL_WAIT_POOL, lambda: args["a"] + args["b"])
        final = pooled(MODEL_CALL_POOL, lambda: backend.generate(f"total:{total}\n{material}"))
        if final.text != f"sum={total}":
            raise ValueError("synthetic final response did not match the tool result")
        body = json.dumps([seq, turn, total]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def family(name):
    return re.sub(r"[_-][0-9]+$", "", name)


class Target:
    def __init__(self, provider_port, port, trace):
        self.events = SimpleQueue()
        self.activity = SimpleQueue()
        self.births = Counter()
        self.in_service = self.peak_in_service = 0
        self.gc_start = {}
        self.gc_count = 0
        self.gc_max_ns = 0
        self.original_start = threading.Thread.start

        def count_start(thread):
            self.original_start(thread)
            self.events.put(family(thread.name))

        if trace:
            if not sys._is_gil_enabled():
                raise ValueError("tracemalloc 对照只在 -X gil=1 运行")
            tracemalloc.start(1)
        threading.Thread.start = count_start
        gc.callbacks.append(self.on_gc)
        profile = initialize_capacity_profile()
        self.core = profile["derived"]["core_resident_threads"]["value"]
        apply_core_resident_threads(self.core)
        cfg = AgentConfig()
        self.retirement = gateway_work_item_retirement(cfg)
        self.retirement.__enter__()
        self.http = GatewayBoundedHTTPServer(("127.0.0.1", port), EchoTurn, config=cfg,
                                             control_lane_workers=cfg.gateway_http_control_lane_workers)
        self.http.activity = self.activity
        self.http.backend = OpenAICompatibleBackend(BackendOptions(
            api_base=f"http://127.0.0.1:{provider_port}/v1", api_key="loopback-fixture", model_name="local-echo"))
        self.listener = threading.Thread(target=self.http.serve_forever, name="bench-listener")
        self.listener.start()

    def on_gc(self, phase, info):
        key = (threading.get_ident(), info["generation"])
        if phase == "start":
            self.gc_start[key] = time.perf_counter_ns()
        elif key in self.gc_start:
            delta = time.perf_counter_ns() - self.gc_start.pop(key)
            self.gc_max_ns = max(self.gc_max_ns, delta)
            self.gc_count += 1

    def snapshot(self):
        while True:
            try:
                name = self.events.get_nowait()
            except Empty:
                break
            self.births[name] += 1
        while True:
            try:
                self.in_service += self.activity.get_nowait()
            except Empty:
                break
            self.peak_in_service = max(self.peak_in_service, self.in_service)
        return {"pid": os.getpid(), "port": self.http.server_port, "core": self.core,
                "handlers_in_service": self.in_service, "handlers_peak": self.peak_in_service,
                "http_capacity": self.http.max_request_workers, "gil": sys._is_gil_enabled(),
                "live": dict(Counter(family(t.name) for t in threading.enumerate())),
                "births": dict(self.births), "gc_cycles": self.gc_count, "gc_max_ns": self.gc_max_ns,
                "traced": tracemalloc.get_traced_memory() if tracemalloc.is_tracing() else None,
                "tracer_overhead": tracemalloc.get_tracemalloc_memory() if tracemalloc.is_tracing() else None}

    def close(self):
        self.http.shutdown()
        self.listener.join()
        self.http.server_close()
        for pool in (MODEL_CALL_POOL, TOOL_WAIT_POOL):
            pool._executor.shutdown(wait=True)
        self.retirement.__exit__(None, None, None)
        threading.Thread.start = self.original_start
        gc.callbacks.remove(self.on_gc)


def main():
    target = Target(int(sys.argv[1]), int(sys.argv[2]), bool(int(sys.argv[3])))
    try:
        print(json.dumps(target.snapshot()), flush=True)
        for command in sys.stdin:
            if command.rstrip() == "stop":
                break
            if command.rstrip() != "sample":
                raise ValueError(command)
            print(json.dumps(target.snapshot()), flush=True)
    finally:
        target.close()


if __name__ == "__main__":
    main()
