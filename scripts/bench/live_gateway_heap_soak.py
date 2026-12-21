"""Darwin 私有真实 gateway 的 50 窗口基线。以 HEAP_LAB 的新子目录启动，观察器/假模型共用 PID。
控制端分三次 load 与两次 idle，分段写入 <lab>/control 管道；最后 stop。只输出合成数据的汇总。
"""

import argparse
from collections import Counter
from queue import SimpleQueue, Empty
import gc
from concurrent.futures import Future
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tracemalloc
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from agent_py_agent.__main__ import main as gateway_main
from agent_py_agent.agent.gateway_parts.local_client_token import load_local_client_credential
from scripts.bench.measure_gateway_http_heap import native_usage


def pair_observation():
    from agent_py_agent.agent.agent_core.orchestration.background.dispatch import (
        _legacy_thread_seam_patched,
    )
    from agent_py_agent.agent.common.capacity_profile import is_gateway_hosted

    return {
        "gil_enabled": bool(sys._is_gil_enabled()),
        "sample_monotonic_s": time.monotonic(),
        "gateway_hosted": is_gateway_hosted(),
        "dispatch_uses_test_thread_seam": _legacy_thread_seam_patched(),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--one-wave-trace", action="store_true")
    parser.add_argument("--shape", choices=("control", "history", "children", "output", "large-db"))
    parser.add_argument("--shaped-trace", action="store_true")
    parser.add_argument("--closed-loop-rate", action="store_true")
    parser.add_argument("--wide-file-reads", action="store_true")
    parser.add_argument("--stage-seconds", type=float, default=300)
    parser.add_argument("--idle-stage-seconds", type=float)
    parser.add_argument("--windows", type=int, default=50)
    parser.add_argument("--paired-port", type=int, help="固定两臂网关端口并保留产品原生线程派工")
    parser.add_argument("--delay-seed", type=int, help="固定对应逻辑模型调用的 1–3 秒服务时间")
    parser.add_argument("--trace-totals", action="store_true", help="只取 GIL=1 当前分配及跟踪器大小")
    args = parser.parse_args()
    if args.closed_loop_rate and not args.shape:
        parser.error("--closed-loop-rate needs a real shaped fixture")
    if args.closed_loop_rate:
        from scripts.bench.gateway_heap_rate import PacingSSE, Windows

    quick_trace, tracing = args.one_wave_trace, args.one_wave_trace or args.shaped_trace or args.trace_totals
    if tracing:
        if not sys._is_gil_enabled():
            raise ValueError("use -X gil=1 for Python allocation tracing")
        tracemalloc.start(1)
    shape = None
    if args.shape:
        from scripts.bench.gateway_heap_shape import Shape, native_sse, TAG
        from scripts.bench.gateway_heap_shape_metrics import (
            snapshot as shape_snapshot,
            trace_diff,
            trace_inventory,
            trace_top,
        )
    lab = Path(os.environ["HEAP_LAB"])
    home = Path(os.environ["MY_AGENT_HOME"])
    if (
        home != lab / "app"
        or Path(os.environ["HOME"]) != lab / "home"
        or Path(os.environ["TMPDIR"]) != lab / "tmp"
    ):
        raise ValueError("Set HOME, MY_AGENT_HOME and TMPDIR to fresh home/app/tmp directories in HEAP_LAB")
    if any(home.iterdir()):
        raise ValueError("A new synthetic gateway requires an empty MY_AGENT_HOME")
    metrics = lab / "facts.jsonl"

    def record(**row):
        with metrics.open("a") as fp:
            print(json.dumps(row, sort_keys=True), file=fp)

    def msg(data):
        return json.dumps(data).encode()

    events = SimpleQueue()
    births = Counter()
    max_gc_ns = cycles = 0
    gc_begins = {}

    def gc_cb(phase, info):
        nonlocal max_gc_ns, cycles
        key = (threading.get_ident(), info["generation"])
        if phase == "start":
            gc_begins[key] = time.monotonic_ns()
        elif key in gc_begins:
            max_gc_ns = max(max_gc_ns, time.monotonic_ns() - gc_begins.pop(key))
            cycles += 1

    original_start = threading.Thread.start

    def count_start(thread):
        original_start(thread)
        events.put(re.sub(r"[_-][0-9]+$", "", thread.name))

    if args.paired_port is None:
        threading.Thread.start = count_start
    gc.callbacks.append(gc_cb)

    def counts():
        while True:
            try:
                born = events.get_nowait()
            except Empty:
                break
            births[born] += 1
        alive = Counter(re.sub(r"[_-][0-9]+$", "", x.name) for x in threading.enumerate())
        return dict(births=dict(births) if args.paired_port is None else None, live=dict(alive), gc_max_ns=max_gc_ns, gc_cycles=cycles)

    tag = TAG if args.shape else "bench740-complete"

    class FixtureServer(HTTPServer):
        request_queue_size = 128  # 50 窗的假服务监听，两档并发用同一个接收深度。

    class Provider(BaseHTTPRequestHandler):
        calls = read_requests = child_request = child_accepted = child_calls = unclassified = 0
        offers = {}
        kinds = {}
        compact_responses = 0
        verified = {}
        tool_codes = Counter()

        def log_message(self, *_):
            pass

        @staticmethod
        def prepare(request):
            Provider.calls += 1
            messages = request.get("messages", [])
            names = {item["function"]["name"] for item in request.get("tools", [])}
            message, call = {"content": "fixture-no-verified-tools"}, None
            key = None
            shape_message = None
            texts = [
                str(m.get("content", ""))
                for m in messages
                if m.get("role") in ("user", "system", "developer")
            ]
            if not names and any(
                "Direct factual archival only:" in t
                or "user_requirements:" in t
                and "[compact-live-handoff.v2]" in t
                and "next_step:" in t
                for t in texts
            ):
                # 真实 gateway 发普通压缩请求；本地 fixture 只写此次试验的固定事实，不给未核实结果背书。
                message = {
                    "content": "[compact-live-handoff.v2]\nuser_requirements: Read this local synthetic work order."
                    "\nkey_files: The two files identified in the supplied work order."
                    "\nverified_results: Consult actual tool returns; this summary certifies none."
                    "\nerrors_and_side_effects: No new action is requested by this summary."
                    "\npending_user_requests: Finish the current synthetic work order."
                    "\ncurrent_work: The gateway is processing the local fixture."
                    "\nnext_step: Read the supplied work order and check both results."
                }
                Provider.compact_responses += 1
            elif names == {"my_agent_capability_probe"}:
                user_text = "\n".join(
                    m["content"]
                    for m in messages
                    if m.get("role") == "user" and isinstance(m.get("content"), str)
                )
                probe = re.search(
                    r"Call my_agent_capability_probe exactly once with nonce ([a-f0-9]+)\.", user_text
                )
                if probe:
                    args = {"nonce": probe[1]}
                    if "Pass these exact arguments:" in user_text:
                        args = json.JSONDecoder().raw_decode(
                            user_text.split("Pass these exact arguments: ", 1)[1]
                        )[0]
                    call = ("my_agent_capability_probe", args, "probe")
            elif shape is not None:
                shape_message = shape.dispatch(names, messages)
                if shape_message is not None:
                    message = shape_message
            else:
                user_text = [str(m.get("content", "")) for m in messages if m.get("role") == "user"]
                matches = [k for text in user_text for k in re.findall(r"heap740-turn=(\d+/\d+);", text)]
                key = matches[-1] if matches else None
                if key:
                    seen = Provider.verified.setdefault(key, set())
                    for block in messages:
                        if block.get("role") != "tool":
                            continue
                        ref = Provider.offers.get(block.get("tool_call_id"))
                        if not ref or ref[0] != key:
                            continue
                        kind, text = ref[1], str(block.get("content", ""))
                        if kind in ("a", "b"):
                            marker = note_value(key, kind)
                            if marker in text:
                                seen.add(kind)
                            else:
                                for code in re.findall(r"\b[A-Z][A-Z0-9_]{3,64}\b", text)[:3]:
                                    Provider.tool_codes[code] += 1
                        elif kind == "child" and '"created_run_ids"' in text and '"accepted"' in text:
                            if "child" not in seen:
                                Provider.child_accepted += 1
                            seen.add("child")
                    offered = Provider.kinds.setdefault(key, set())
                    if "read_file" in names and "a" not in offered:
                        call = ("read_file", {"path": str(note_path(key, "a"))}, "a")
                    elif "a" in seen and "read_file" in names and "b" not in offered:
                        call = ("read_file", {"path": str(note_path(key, "b"))}, "b")
                    elif seen >= {"a", "b"}:
                        message = {"content": tag + " " + key}
                        if (
                            key in ("0/0", "5/1", "10/2")
                            and "create_subagents" in names
                            and "child" not in offered
                        ):
                            call = (
                                "create_subagents",
                                {"items": [{"goal": "Heap740 child fixture: reply blue."}]},
                                "child",
                            )
                            Provider.child_request += 1
                elif any("Heap740 child fixture: reply blue." in t for t in user_text):
                    Provider.child_calls += 1
                    message = {"content": "blue"}
                else:
                    Provider.unclassified += 1
            reason = "tool_calls" if message.get("tool_calls") else "stop"
            if call:
                reason = "tool_calls"
                name, args, kind = call
                if key:
                    Provider.offers[f"call_740_{Provider.calls}"] = (key, kind)
                    offered.add(kind)
                    if kind in ("a", "b"):
                        Provider.read_requests += 1
                message = {
                    "tool_calls": [
                        {
                            "id": f"call_740_{Provider.calls}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ]
                }
            result = {
                "id": "bench",
                "model": "local-echo",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", **message}, "finish_reason": reason}
                ],
            }
            return result, message, reason

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            result, message, reason = self.prepare(request)
            if request.get("stream") and shape is not None:
                # 分帧按 TCP 写入；不靠人为 sleep 拉长业务。
                raw = [b"data: " + msg(event) + b"\n\n" for event in native_sse(message, reason)]
                raw.append(b"data: [DONE]\n\n")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(sum(map(len, raw))))
                self.end_headers()
                for frame in raw:
                    self.wfile.write(frame)
                return
            if request.get("stream"):
                if message.get("tool_calls"):
                    message["tool_calls"][0]["index"] = 0
                chunks = [
                    {"id": "bench", "choices": [{"index": 0, "delta": message, "finish_reason": reason}]}
                ]
                body = b"".join(b"data: " + msg(c) + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"
                ctype = "text/event-stream"
            else:
                body, ctype = msg(result), "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            body = msg({"object": "list", "data": [{"id": "local-echo", "object": "model"}]})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    if args.closed_loop_rate:
        provider = PacingSSE(Provider.prepare, delay_seed=args.delay_seed)
    else:
        provider = (FixtureServer if args.shape else HTTPServer)(("127.0.0.1", 0), Provider)
        pt = threading.Thread(target=provider.serve_forever, name="bench-fake-sse", daemon=True)
        pt.start()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", args.paired_port if args.paired_port is not None else 0))
        port = probe.getsockname()[1]
    cfg = lab / "config.yaml"
    config = {
        "my_agent_home": str(home),
        "gateway_port": port,
        "gateway_bind_host": "127.0.0.1",
        "model_backend": "openai_compatible",
        "api_base": f"http://127.0.0.1:{provider.server_port}/v1",
        "model_name": "local-echo",
        "api_key": "loopback-fixture",
        "gateway_workspace": str(lab / "queue"),
    }
    record(phase="starting", pid=os.getpid(), port=port, provider_port=provider.server_port)
    from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home, home_paths_with_owner
    from types import SimpleNamespace
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation

    owner = home_paths_with_owner(home_paths(home), ensure_owner_home(home))
    orders = owner.owner_workspace_dir / "heap740-work-orders"
    orders.mkdir()

    def note_path(key, kind):
        return orders / (key.replace("/", "-") + "-" + kind + ".txt")

    def note_value(key, kind):
        return "fixture-order-" + key.replace("/", "-") + "-" + kind + "-verified"

    if args.shape:
        workspace = owner.owner_workspace_dir
        conversation_workspace = workspace / "heap743-conversations"
        config["conversation_workspace"] = str(conversation_workspace)
        # 都用同一现有的显示预算，不改访问模式或宿主批准。只有阶梯长输出才发 shell。
        config["tool_shell_output_max_chars"] = 200000
        if args.wide_file_reads:
            # 默认 S3 实测 model 16,532 B；只在隔离对照使用公开的读回执大小，
            # 原有 32K 归档和权限不变。
            config["tool_read_max_chars"] = 200000
        shape = Shape(args.shape, args.windows, workspace)
        shape.seed_histories(conversation_workspace, owner)
        if args.shape == "large-db":
            seed = lab / "seed-runtime.db"
            if not seed.is_file():
                raise ValueError("large-db requires the measured native-schema synthetic seed")
            os.link(seed, owner.owner_home_dir / "runtime.db")
            seed.unlink()
            record(phase="seed_adopted", db_bytes=(owner.owner_home_dir / "runtime.db").stat().st_size)
        record(phase="shape_prepared", **shape.summary())
    cfg.write_text("".join(f"{k}: {json.dumps(v)}\n" for k, v in config.items()))
    setup = SimpleNamespace(home_paths=owner, config=AgentConfig(my_agent_home=str(home)))
    profile_id = "24f4fe17-ca9c-417f-b340-36a68520d84c"
    profile = {
        "model_backend": "openai_compatible",
        "model_name": "local-echo",
        "api_base": config["api_base"],
        "api_key": "loopback-fixture",
        "model_context_window_tokens": 262144 if args.shape else 200000,
    }
    execute_model_profile_operation(setup, "add", {"profile_id": profile_id, "profile": profile})
    execute_model_profile_operation(setup, "set_default", {"profile_id": profile_id})
    record(phase="synthetic_profile_selected")

    exit_event = threading.Event()
    observer_result = Future()

    def check():
        pid = os.getpid()

        def send_path(method, path, token, body=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                h = {"X-Gateway-Token": token, "Content-Type": "application/json"}
                c.request(method, path, None if body is None else msg(body), headers=h)
                resp = c.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                c.close()

        try:
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline and not exit_event.is_set():
                found = subprocess.run(
                    ["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"],
                    capture_output=True,
                    text=True,
                )
                if found.returncode == 0:
                    lines = found.stdout.splitlines()
                    if {x for x in lines if x.startswith("p")} != {f"p{pid}"} or {
                        x for x in lines if x.startswith("n")
                    } != {f"n127.0.0.1:{port}"}:
                        raise ValueError("test listener owner/address did not match")
                    break
                if found.returncode != 1:
                    raise RuntimeError(f"lsof exit {found.returncode}")
                exit_event.wait(0.4)
            else:
                raise TimeoutError("private gateway listener not ready before startup deadline")
            token = load_local_client_credential(home)
            status, snapshot = send_path("GET", "/status", token)
            record(phase="status", http=status, listener_owner_matches=True, **native_usage(pid))
            if status != 200:
                raise RuntimeError(f"status_http_{status}")
            windows = args.windows
            material = " yes" * 85000
            pending, accept, terminal, intermediate = {}, Counter(), Counter(), Counter()
            completed = verified_answers = skipped_busy = waves = attempted = 0
            start = time.monotonic()
            rate = Windows(windows) if args.closed_loop_rate else None
            rate_origin = None
            wire_minutes, wire_delays = Counter(), Counter()
            rate_first = rate_last = None
            phase_snapshots = []
            # 管道的每个命令只驱动一个 <= 5 min 段；网关本身跨段存活以保留分配器历史。
            control = lab / "control"
            os.mkfifo(control, 0o600)

            def start_rate_order(order, lane):
                nonlocal rate_first, rate_last
                key = f"{order}/{lane}"
                prompt = shape.make_order(order, lane)
                rate_last = time.monotonic()
                rate_first = rate_last if rate_first is None else rate_first
                code, reply = send_path(
                    "POST",
                    "/ask",
                    token,
                    {
                        "prompt": prompt,
                        "conversation_id": shape.conversation(lane),
                        "metadata": {"message_id": f"heap746-work-{key}"},
                        "delivery_intent": "queue",
                    },
                )
                rate.admitted(order, lane, code, reply)

            def rate_result(rid):
                return send_path("GET", "/result/" + rid, token)

            def poll_rate():
                for lane, (rid, _) in list(rate.pending.items()):
                    code, reply = rate_result(rid)
                    rate.observe(lane, code, reply, tag)

            def log_point(phase, **extra):
                if rate is not None:
                    if rate_origin is not None:
                        for minute, milliseconds in provider.sample_completions(rate_origin):
                            wire_minutes[minute] += 1
                            wire_delays[100 * (milliseconds // 100)] += 1
                    extra["rate"] = {
                        **provider.phases(),
                        "peak_foreground_inflight": rate.max_inflight,
                        "windows_admitted": len(rate.admitted_lanes),
                        "windows_ramped": len(rate.ramped),
                        "model_wire_completed_by_minute": dict(wire_minutes),
                        "model_wire_duration_ms_lower_bins": dict(wire_delays),
                        "first_to_last_submission_s": round(rate_last - rate_first, 4)
                        if rate_first is not None
                        else 0,
                        "foreground_result_reads": rate.result_reads,
                        "seen_background_handoffs": len(rate.deferred),
                    }
                if args.paired_port is not None:
                    extra.update(pair_observation(), first_submission_monotonic_s=rate_first,
                                 last_submission_monotonic_s=rate_last)
                if tracing:
                    extra["traced_bytes"], extra["traced_peak_bytes"] = tracemalloc.get_traced_memory()
                    extra["tracer_overhead_bytes"] = tracemalloc.get_tracemalloc_memory()
                footprint = native_usage(pid)
                if shape is not None:
                    extra.update(shape.summary())
                    extra.update(
                        shape_snapshot(
                            lab / "queue", trace=args.shaped_trace and phase in ("ready", "idle_end")
                        )
                    )
                    if args.shaped_trace and phase in ("ready", "load", "load_end", "idle_end"):
                        extra["tracemalloc_top20"] = trace_top()
                        if args.closed_loop_rate and phase in ("load", "load_end"):
                            absolute = time.monotonic()
                            if (
                                not phase_snapshots
                                or absolute - phase_snapshots[-1][0] >= 45
                                or phase == "load_end"
                            ):
                                base = trace_inventory()
                                if phase_snapshots:
                                    before, older = phase_snapshots[0]
                                    extra["trace_diff_since_first_active_s"] = round(absolute - before, 2)
                                    extra["tracemalloc_diff_top20"] = trace_diff(base, older)
                                    del older
                                if not phase_snapshots:
                                    phase_snapshots.append((absolute, base))
                                del base
                record(
                    phase=phase,
                    elapsed_s=round(time.monotonic() - start, 2),
                    waves=waves,
                    attempted=rate.attempts if rate is not None else attempted,
                    accepted=dict(rate.acceptance if rate is not None else accept),
                    states=dict(rate.closes if rate is not None else terminal),
                    observed_nonterminal=dict(rate.nonterminal if rate is not None else intermediate),
                    pending=len(rate.pending if rate is not None else pending),
                    skipped_busy=skipped_busy,
                    completed=sum(rate.closes.values()) if rate is not None else completed,
                    verified_answers=rate.verified if rate is not None else verified_answers,
                    reads_issued=Provider.read_requests,
                    two_tool_values_verified=sum(v >= {"a", "b"} for v in Provider.verified.values()),
                    a_verified=sum("a" in v for v in Provider.verified.values()),
                    b_verified=sum("b" in v for v in Provider.verified.values()),
                    tool_codes=dict(Provider.tool_codes),
                    model_requests=Provider.calls,
                    create_requested=Provider.child_request,
                    create_accepted=Provider.child_accepted,
                    child_model_calls=Provider.child_calls,
                    other_calls=Provider.unclassified,
                    compact_responses=Provider.compact_responses,
                    **counts(),
                    **footprint,
                    **extra,
                )

            def poll():
                nonlocal completed, verified_answers
                for lane, (rid, key) in list(pending.items()):
                    code, reply = send_path("GET", "/result/" + rid, token)
                    state = reply.get("status")
                    label = f"{code}:{state}:{reply.get('error_code') or ''}"
                    if state in ("done", "failed", "cancelled", "canceled", "interrupted", "stopped"):
                        terminal[label] += 1
                        completed += 1
                        verified_answers += state == "done" and (tag + " " + key) in json.dumps(reply)
                        del pending[lane]
                    else:
                        intermediate[label] += 1

            def emit_wave(wave):
                nonlocal attempted, skipped_busy
                for lane in range(windows):
                    if lane in pending:
                        skipped_busy += 1
                        continue
                    key = f"{wave}/{lane}"
                    if shape is not None:
                        prompt = shape.make_order(wave, lane)
                        conversation_id = shape.conversation(lane)
                    else:
                        for side in ("a", "b"):
                            with note_path(key, side).open("x") as f:
                                print(note_value(key, side), file=f)
                        prompt = (
                            f"heap740-turn={key}; Read both work-order files: "
                            f"{note_path(key, 'a')} and {note_path(key, 'b')}.\n" + material
                        )
                        conversation_id = f"heap740-c{lane}"
                    payload = {
                        "prompt": prompt,
                        "conversation_id": conversation_id,
                        "message_id": f"heap740-w{wave}-{lane}",
                        "channel": "chat",
                        "user_id": "local-agent",
                    }
                    status, ask = send_path("POST", "/ask", token, payload)
                    attempted += 1
                    accept[str(status) + ":" + str(ask.get("status") or ask.get("error_code"))] += 1
                    if status == 202 and ask.get("request_id"):
                        pending[lane] = ask["request_id"], key

            log_point(
                "ready",
                fixture_units=85000 if shape is None else 0,
                material_bytes=len(material) if shape is None else 0,
                ports_owned=True,
            )
            while True:
                with control.open() as fp:
                    command = fp.read().strip()
                if command == "stop":
                    if rate is None:
                        poll()
                        log_point("final_results")
                    else:
                        poll_rate()
                        dispositions, later_matches = rate.verify_deferred(rate_result, tag)
                        log_point(
                            "final_results",
                            rechecked_background=dispositions,
                            rechecked_background_now_matches=later_matches,
                        )
                    return
                if command not in ("load", "idle"):
                    raise ValueError("unknown fixture stage: " + command)
                # 对照只出一波，记录其短期活分配，不冒充十五分钟主基线。
                seconds = (
                    (25 if command == "load" else 15)
                    if quick_trace
                    else (
                        args.idle_stage_seconds
                        if command == "idle" and args.idle_stage_seconds is not None
                        else args.stage_seconds
                    )
                )
                until = time.monotonic() + seconds
                next_wave = next_sample = time.monotonic()
                if rate is not None:
                    if command == "load" and rate_origin is None:
                        rate_origin = time.monotonic()
                    next_result = time.monotonic()
                    while time.monotonic() < until:
                        now = time.monotonic()
                        if command == "load":
                            if now >= next_result:
                                poll_rate()
                                next_result = time.monotonic() + 0.35
                            while time.monotonic() < until:
                                nxt = rate.next_order(time.monotonic(), rate_origin, 0.12)
                                if nxt is None:
                                    break
                                start_rate_order(*nxt)
                        if now >= next_sample:
                            if command == "idle" and args.paired_port is not None:
                                poll_rate()
                            log_point(command)
                            next_sample += 60
                        wake = min(until, next_sample)
                        if command == "load":
                            start_due = rate.following_wake(time.monotonic(), rate_origin, 0.12)
                            wake = min(wake, next_result, start_due if start_due is not None else until)
                        exit_event.wait(max(0, wake - time.monotonic()))
                    if args.paired_port is not None:
                        poll_rate()
                    log_point(command + "_end")
                    continue
                while time.monotonic() < until:
                    now = time.monotonic()
                    if command == "load" and now >= next_wave:
                        poll()
                        emit_wave(waves)
                        waves += 1
                        next_wave += 30
                    if now >= next_sample:
                        log_point(command)
                        next_sample += 10
                    tick = (
                        min(until, next_sample, next_wave) if command == "load" else min(until, next_sample)
                    )
                    exit_event.wait(max(0, tick - time.monotonic()))
                log_point(command + "_end")
        except BaseException as exc:
            # 普通 CLI 的停机码不代替测试结果；主线程清理后原样重抛观察器错误。
            record(
                phase="observer_error",
                error_type=type(exc).__name__,
                reason_code=getattr(exc, "reason_code", None),
            )
            observer_result.set_exception(exc)
        finally:
            if not observer_result.done():
                observer_result.set_result(None)
            if not exit_event.is_set():
                os.kill(os.getpid(), signal.SIGTERM)

    ct = threading.Thread(target=check, name="bench-local-observer")
    ct.start()
    try:
        argv = ["--config", str(cfg), "gateway", "run"]
        if shape is not None:
            argv += ["--workspace-root", str(owner.owner_workspace_dir)]
        rc = gateway_main(argv)
        record(phase="cli_return", rc=rc, model_requests=Provider.calls)
    finally:
        exit_event.set()
        ct.join()
        if args.closed_loop_rate:
            provider.stop()
        else:
            provider.shutdown()
            pt.join()
            provider.server_close()
        if args.paired_port is None:
            threading.Thread.start = original_start
        gc.callbacks.remove(gc_cb)
    observer_result.result()
    if rc not in (0, None):
        raise SystemExit(rc)


if __name__ == "__main__":
    main()
