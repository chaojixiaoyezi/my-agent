"""单席 GIL=1 诊断：按分配栈看正常工作增量，强制 GC 仅为区别尚未收集与仍分配，不是修复。"""
from __future__ import annotations

import asyncio
import gc
import json
import os
import sys
import threading
import tracemalloc
from pathlib import Path

from .gateway_heap_target import Target
from .measure_gateway_http_heap import echo, native_usage, turn


def stats():
    return tracemalloc.take_snapshot().statistics("traceback")


def numbers(rows):
    return sum(x.size for x in rows), sum(x.count for x in rows)


def rows_since(rows, base):
    initial = {tuple(x.traceback): x.size for x in base}
    diff = [(x.size - initial.get(tuple(x.traceback), 0), x) for x in rows]
    items = []
    for delta, stat in sorted(diff, key=lambda pair: -pair[0])[:12]:
        frames = []
        for loc in stat.traceback:
            path = Path(loc.filename)
            if path.is_relative_to(Path.cwd()):
                frame = str(path.relative_to(Path.cwd()))
            else:
                frame = "/".join(path.parts[-2:])
            frames.append(f"{frame}:{loc.lineno}")
        items.append({"delta_bytes": delta, "live_blocks": stat.count, "frames": frames})
    return items


async def main():
    if not sys._is_gil_enabled():
        raise ValueError("请用 -X gil=1 进行分配快照对照")
    tracemalloc.start(6)
    async with await asyncio.start_server(echo, "127.0.0.1", 0) as provider:
        target = Target(provider.sockets[0].getsockname()[1], 0, False)
        port = target.http.server_port
        material = "abc d012" * (85000 // 8)
        try:
            await turn(port, 0, -1, material)
            gc.collect()
            warm = stats()
            print(json.dumps({"phase": "warm", "traced": numbers(warm)}), flush=True)
            for bank in range(2):
                for wave in range(bank * 3, bank * 3 + 3):
                    await asyncio.gather(*(turn(port, seq, wave, material) for seq in range(50)))
                pending = stats()
                print(json.dumps({"phase": f"{bank}-drained", "traced": numbers(pending),
                                  "since_warm": rows_since(pending, warm)}), flush=True)
                del pending
                collected = gc.collect()
                after = stats()
                print(json.dumps({"phase": f"{bank}-collected", "traced": numbers(after), "gc_collected": collected,
                                  "since_warm": rows_since(after, warm)}), flush=True)
                del after
            owned = [thread for thread in threading.enumerate() if thread.name.startswith(
                ("gateway-http", "my-agent-model-pool", "my-agent-tool-wait-pool", "bench-listener"))]
            print(json.dumps({"rounds_verified": 300, "sse_verified": 600, "tools_verified": 300}), flush=True)
        finally:
            target.close()
        for thread in owned:
            thread.join()
        del owned
        gc.collect()
        closed = stats()
        print(json.dumps({"phase": "shutdown", "traced": numbers(closed), "since_warm": rows_since(closed, warm)}),
              flush=True)


def bare_threads(*, trace, wave=0):
    if trace and not sys._is_gil_enabled():
        raise ValueError("请用 -X gil=1")
    if trace:
        tracemalloc.start(6)
    warm = stats() if trace else []
    print(json.dumps({"phase": "before", "wave": wave, **native_usage(os.getpid())}), flush=True)
    fence, release = threading.Barrier(51), threading.Event()

    def park():
        fence.wait()
        release.wait()

    group = [threading.Thread(target=park) for _ in range(50)]
    for thread in group:
        thread.start()
    fence.wait()
    for phase in ("parked", "joined"):
        if phase == "joined":
            release.set()
            for thread in group:
                thread.join()
            group.clear()
            gc.collect()
        now = stats() if trace else []
        print(json.dumps({"phase": phase, "wave": wave, "traced": numbers(now) if trace else None, **native_usage(os.getpid()),
                          "since_warm": rows_since(now, warm) if trace else None}), flush=True)
        del now


if __name__ == "__main__":
    if sys.argv[1:] in (["--bare-threads"], ["--bare-footprint"]):
        bare_threads(trace=sys.argv[1] == "--bare-threads")
    elif sys.argv[1:] == ["--bare-waves"]:
        for wave in range(10):
            bare_threads(trace=False, wave=wave)
    else:
        asyncio.run(main())
