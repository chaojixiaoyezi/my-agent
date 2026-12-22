"""macOS 回环实验。默认把造压器、合成 SSE 服务与被测进程分开；--inline 仅用于单席冒烟。"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import struct
import subprocess
import sys
import time
from pathlib import Path


async def read_packet(reader):
    first = await reader.readline()
    headers = {}
    while True:
        line = await reader.readline()
        if line in (b"\r\n", b""):
            break
        name, value = line.decode("ascii").split(":", 1)
        headers[name.lower()] = value.strip()
    return first, await reader.readexactly(int(headers["content-length"]))


async def echo(reader, writer):
    try:
        first, body = await read_packet(reader)
        payload = json.loads(body)
        if not first.startswith(b"POST /v1/chat/completions ") or not payload["stream"]:
            raise ValueError("expected local streaming chat request")
        content = payload["messages"][-1]["content"]
        if isinstance(content, list):
            content = "".join(item["text"] for item in content)
        tag, *args = content.split("\n", 1)[0].split(":")
        if tag == "sum":
            a, b = map(int, args)
            call = {"index": 0, "id": "bench", "type": "function", "function": {
                "name": "bench_sum", "arguments": json.dumps({"a": a, "b": b})}}
            delta, finish = {"tool_calls": [call]}, "tool_calls"
        elif tag == "total":
            n, = map(int, args)
            delta, finish = {"content": f"sum={n}"}, "stop"
        else:
            raise ValueError(f"unexpected synthetic packet type {tag!r}")
        event = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        sse = b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                     + f"Content-Length: {len(sse)}\r\n\r\n".encode() + sse)
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def turn(port, seq, wave, material):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        body = json.dumps([seq, wave, material]).encode()
        writer.write(b"POST /ask HTTP/1.0\r\nHost: 127.0.0.1\r\n"
                     + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await writer.drain()
        first, result = await read_packet(reader)
        if b" 200 " not in first or json.loads(result) != [seq, wave, seq + wave]:
            raise ValueError(f"unexpected synthetic reply: {first!r} {result[:160]!r}")
    finally:
        writer.close()
        await writer.wait_closed()


def native_usage(pid):
    if sys.platform == "linux":
        facts = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines())
        size = {key: int(facts[key].split()[0]) * 1024 for key in ("VmRSS", "VmHWM")}
        return {"rss_bytes": size["VmRSS"], "phys_bytes": size["VmRSS"], "lifetime_peak_phys_bytes": size["VmHWM"],
                "native_threads": int(facts["Threads"])}
    # Darwin SDK sys/resource.h:rusage_info_v4 / sys/proc_info.h:proc_taskinfo。
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    ru = ctypes.create_string_buffer(16 + 35 * 8)
    if lib.proc_pid_rusage(pid, 4, ctypes.byref(ru)):
        raise OSError(ctypes.get_errno(), "proc_pid_rusage")
    rss, physical = struct.unpack_from("=QQ", ru.raw, 16 + 6 * 8)
    peak, = struct.unpack_from("=Q", ru.raw, 16 + 28 * 8)
    ti = ctypes.create_string_buffer(96)
    got = lib.proc_pidinfo(pid, 4, 0, ctypes.byref(ti), len(ti))
    if got != len(ti):
        raise OSError(ctypes.get_errno(), f"proc_pidinfo(PROC_PIDTASKINFO) returned {got}")
    threads, = struct.unpack_from("=i", ti.raw, 6 * 8 + 9 * 4)
    return {"rss_bytes": rss, "phys_bytes": physical, "lifetime_peak_phys_bytes": peak, "native_threads": threads}


async def raw_tool(path, *cmd):
    with path.open("xb") as raw:
        # macOS 上 asyncio 的子进程监视器每次创建一个 waitpid 线程，会把采样器自身的线程出生算进单席实验。
        proc = await asyncio.to_thread(subprocess.run, cmd, stdout=raw, stderr=subprocess.STDOUT)
        return proc.returncode


async def run(args):
    args.out.mkdir()
    async with await asyncio.start_server(echo, "127.0.0.1", 0) as provider:
        provider_port = provider.sockets[0].getsockname()[1]
        child = target = None
        if args.inline:
            from .gateway_heap_target import Target
            target = Target(provider_port, args.port, args.trace)
            first = target.snapshot()
        else:
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-X", f"gil={int(sys._is_gil_enabled())}", "-m", "scripts.bench.gateway_heap_target",
                str(provider_port), str(args.port), str(int(args.trace)),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            first = json.loads(await child.stdout.readline())
        t0, phase, rows = time.monotonic(), "before", []
        pid, port = first["pid"], first["port"]
        print(json.dumps({"pid": pid, "port": port, "provider_port": provider_port, "inline": args.inline}), flush=True)

        async def sample(label=None, vm=False):
            if child is not None:
                child.stdin.write(b"sample\n")
                await child.stdin.drain()
                report = json.loads(await child.stdout.readline())
            else:
                report = target.snapshot()
            label = phase if label is None else label
            row = {"elapsed_s": round(time.monotonic() - t0, 4), "phase": label, **native_usage(pid), **report}
            tag = f"{len(rows):04}-{label}"
            row["footprint_rc"] = await raw_tool(args.out / (tag + "-footprint.txt"),
                                                  "/usr/bin/footprint", "-f", "bytes", "-p", str(pid))
            if vm:
                row["vmmap_rc"] = await raw_tool(args.out / (tag + "-vmmap.txt"),
                                                  "/usr/bin/vmmap", "-summary", "-pages", str(pid))
            rows.append(row)
            with (args.out / "samples.jsonl").open("a") as dest:
                print(json.dumps(row, sort_keys=True), file=dest)

        wake = asyncio.Event()
        async def sampler():
            when = time.monotonic() + 10
            while True:
                try:
                    await asyncio.wait_for(wake.wait(), max(0, when - time.monotonic()))
                    return
                except TimeoutError:
                    await sample()
                    when += 10

        try:
            await sample("before", vm=True)
            material = "abc d012" * (args.payload // 8)
            await turn(port, 0, -1, material)
            await sample("warm", vm=True)
            counts = []
            phase = "load"
            pulse = asyncio.create_task(sampler())
            try:
                for wave in range(args.waves):
                    start = time.monotonic()
                    await asyncio.gather(*(turn(port, seq, wave, material) for seq in range(args.windows)))
                    counts.append(round(time.monotonic() - start, 4))
                    if wave + 1 < args.waves:
                        await asyncio.sleep(max(0, args.period - counts[-1]))
            finally:
                wake.set()
                await pulse
            await sample("drained", vm=True)
            phase, wake = "idle", asyncio.Event()
            pulse = asyncio.create_task(sampler())
            try:
                await asyncio.sleep(args.idle)
            finally:
                wake.set()
                await pulse
            await sample("end", vm=True)
            print(json.dumps({"warmup_turns": 1, "payload_bytes": len(material), "turns_verified": args.windows * args.waves,
                              "model_sse_verified": args.windows * args.waves * 2,
                              "tools_verified": args.windows * args.waves, "wave_elapsed_s": counts,
                              "idle_s": args.idle, "measured_pid": pid, "inline": args.inline}), flush=True)
        finally:
            if child is not None:
                if child.returncode is None:
                    child.stdin.write(b"stop\n")
                    await child.stdin.drain()
                rc = await child.wait()
                if rc != 0:
                    raise RuntimeError(f"target exited {rc}")
            else:
                target.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("--windows", type=int, default=8)
    p.add_argument("--waves", type=int, default=3)
    p.add_argument("--period", type=float, default=1)
    p.add_argument("--idle", type=float, default=2)
    p.add_argument("--payload", type=int, default=85_000)
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--trace", action="store_true")
    p.add_argument("--inline", action="store_true")
    asyncio.run(run(p.parse_args()))
