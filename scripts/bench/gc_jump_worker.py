"""Darwin 3.14t 合成内存对照的私有子进程。以 stdin/stdout 逐阶段交接，不建监听。"""

from __future__ import annotations

import argparse
import ctypes
import gc
import json
import mmap
import os
import sys
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

from .measure_gateway_http_heap import native_usage

MIB = 1024**2
BLOCK = 4096
BOX_BYTES = 65536
STAT_KEYS = (
    "deferred_count_since_advance",
    "deferred_bytes_since_advance",
    "deferred_page_bytes",
    "qsbr_write_seq",
    "qsbr_read_seq",
    "current_thread_free_queue_nonempty",
    "owned_used_slot_bytes",
    "owned_capacity_slot_bytes",
    "owned_pages",
)


PHASES = {
    "heap": [
        "ready",
        "fill",
        "live_gc",
        "free",
        "refill",
        "reuse_gc",
        "free_again",
        "empty_gc",
        "idle",
    ],
    "raw": [
        "ready",
        "fill",
        "reusable",
        "reuse_notice",
        "rewrite",
        "idle",
        "verify",
        "late_notice",
        "unmap",
    ],
    "qsbr": ["ready", "fill", "hold", "enqueue_drop", "permit", "post_permit", "full_gc", "idle"],
}


def phases_for(kind, drive_while_held):
    selected = PHASES[kind].copy()
    if drive_while_held:
        selected.insert(selected.index("permit"), "drive_held")
    return selected


class Native:
    def __init__(self, library):
        self.attached = ctypes.PyDLL(library, use_errno=True)
        self.detached = ctypes.CDLL(library, use_errno=True)
        self.attached.lab_current.argtypes = [ctypes.POINTER(ctypes.c_uint64)]
        self.attached.lab_current.restype = None
        self.attached.lab_defer.argtypes = [ctypes.py_object]
        self.attached.lab_defer.restype = None
        for lib in (self.attached, self.detached):
            lib.lab_hold.argtypes = [ctypes.c_int, ctypes.c_int]
            lib.lab_hold.restype = ctypes.c_int

    def current(self):
        out = (ctypes.c_uint64 * len(STAT_KEYS))()
        self.attached.lab_current(out)
        return dict(zip(STAT_KEYS, out, strict=True))


class HeapLane:
    def __init__(self, row_count, salt, native):
        self.n, self.salt, self.native = row_count, salt, native
        self.rows = []
        self.work_bytes = self.work_items = self.known = self.signature = 0

    def step(self, phase):
        if phase in {"fill", "refill"}:
            salt = self.salt + (phase == "refill")
            self.rows = [
                {
                    "blob": bytes([1 + (i + salt) % 251]) * BLOCK,
                    "name": f"{i + salt:016x}" * 4,
                    "pin": [],
                }
                for i in range(self.n)
            ]
            row = self.rows[0]
            self.known = sys.getsizeof(self.rows) + self.n * (
                sys.getsizeof(row) + sum(sys.getsizeof(x) for x in row.values())
            )
            self.signature += sum(
                record["blob"][0] + record["blob"][-1] + int(record["name"][:16], 16)
                for record in self.rows
            )
            self.work_items += self.n
            self.work_bytes += self.n * BLOCK
        elif phase in {"free", "free_again"}:
            self.rows.clear()
            self.known = 0
        # 每条 name 等长、字典等宽，pin 是各自的空 list；共享键常量、解释器不计入 known。
        return {
            "live_blobs": len(self.rows),
            "logical_payload_bytes": len(self.rows) * BLOCK,
            "known_owned_objects_bytes": self.known,
            "rows_written": self.work_items,
            "work_signature": self.signature,
            "bytes_written": self.work_bytes,
            "native": self.native.current(),
        }


class Box:
    __slots__ = ("__weakref__", "data")

    def __init__(self, seed):
        self.data = bytes([1 + seed % 251]) * BOX_BYTES


def weak_count(refs):
    return sum(ref() is not None for ref in refs)


def input_commands():
    for line in sys.stdin:
        yield line.strip()


def worker(args):
    if sys.platform != "darwin" or sys._is_gil_enabled():
        raise RuntimeError("requires macOS and -X gil=0")
    native = Native(args.library)
    size = args.mib * MIB
    phases = phases_for(args.kind, args.drive_while_held)
    if args.variant != "auto":
        gc.disable()  # 受控组的完整收集只在标定阶段由 gc.collect 显式触发。
    cycles = []
    starts = {}

    def gc_cb(event, info):
        key = info["generation"]
        if event == "start":
            starts[key] = time.monotonic_ns()
        elif key in starts:
            cycles.append([starts.pop(key), time.monotonic_ns(), key, info["collected"]])

    gc.callbacks.append(gc_cb)
    page = os.sysconf("SC_PAGE_SIZE")
    region = None
    held = None
    boxes, refs = [], []
    rows_written = bytes_written = live = known = signature = deferred = 0
    with ExitStack() as stack:
        if args.kind == "heap":
            actors = [
                (
                    stack.enter_context(ThreadPoolExecutor(1)),
                    HeapLane(size // (2 * BLOCK), args.seed + idx * (size // (2 * BLOCK)), native),
                )
                for idx in range(2)
            ]
        elif args.kind == "qsbr":
            holder = stack.enter_context(ThreadPoolExecutor(1))
            ready_r, ready_w = os.pipe()
            release_r, release_w = os.pipe()
            for fd in (ready_r, ready_w, release_r, release_w):
                stack.callback(os.close, fd)

        def release_reader():
            nonlocal held
            if held is not None:
                os.write(release_w, b"r")
                ret = held.result()
                held = None
                if ret != 0:
                    raise RuntimeError(f"native hold pipe returned {ret}")

        try:
            for expected, phase in zip(phases, input_commands()):
                if expected != phase:
                    raise ValueError(f"phase {phase!r}, expected {expected!r}")
                t0 = time.monotonic_ns()
                outcome = {}
                if args.kind == "heap":
                    if phase in {"live_gc", "reuse_gc", "empty_gc"}:
                        outcome["before_gc_point"] = native_usage(os.getpid())
                        cb0 = len(cycles)
                        if args.variant == "full":
                            outcome["collected"] = gc.collect()
                        outcome["explicit_gc_intervals"] = cycles[cb0:]
                        outcome["after_gc_point"] = native_usage(os.getpid())
                    jobs = [pool.submit(lane.step, phase) for pool, lane in actors]
                    outcome["lanes"] = [job.result() for job in jobs]
                    rows_written, bytes_written, live, known, signature = (
                        sum(r[k] for r in outcome["lanes"])
                        for k in (
                            "rows_written",
                            "bytes_written",
                            "logical_payload_bytes",
                            "known_owned_objects_bytes",
                            "work_signature",
                        )
                    )
                elif args.kind == "raw":
                    if phase == "fill":
                        region = mmap.mmap(-1, size, flags=mmap.MAP_ANON | mmap.MAP_PRIVATE)
                        region[::page] = b"\x19" * (size // page)
                        rows_written += size // page
                        bytes_written += size // page
                        live = size
                    elif phase == "reusable":
                        region.madvise(7)  # Darwin sys/mman.h: MADV_FREE_REUSABLE
                        live = 0
                    elif phase == "reuse_notice" and args.variant == "notify":
                        region.madvise(8)  # MADV_FREE_REUSE；不改内容或映射长度。
                    elif phase == "rewrite":
                        region[::page] = b"\x3b" * (size // page)
                        rows_written += size // page
                        bytes_written += size // page
                        live = size
                    elif phase == "verify":
                        marks = region[::page]
                        outcome["page_checksum"] = sum(marks)
                        outcome["pages_checked"] = len(marks)
                        outcome["pages_with_wrong_value"] = len(marks) - marks.count(b"\x3b")
                    elif phase == "late_notice":
                        # 两臂都以同一 VM 操作收尾；只有此前省略通知的一臂应补记。
                        region.madvise(8)
                    elif phase == "unmap":
                        region.close()
                        live = 0
                else:
                    if phase == "fill":
                        boxes = [Box(args.seed + i) for i in range(size // BOX_BYTES)]
                        refs = [weakref.ref(box) for box in boxes]
                        rows_written = len(boxes)
                        bytes_written = size
                    elif phase == "hold":
                        lib = native.attached if args.variant == "pinned" else native.detached
                        held = holder.submit(lib.lab_hold, ready_w, release_r)
                        if os.read(ready_r, 1) != b"1":
                            raise RuntimeError("native hold failed before becoming ready")
                    elif phase == "enqueue_drop":
                        native.attached.lab_defer(boxes)
                        deferred += len(boxes)
                        boxes.clear()
                    elif phase == "permit":
                        release_reader()
                    elif phase in {"drive_held", "post_permit"}:
                        # 两臂等量真实延迟递减，推动普通处理检查，不调用私有清队列函数。
                        for i in range(8):
                            batch = [Box(args.seed + i)] * 512
                            native.attached.lab_defer(batch)
                            deferred += len(batch)
                            batch.clear()
                            rows_written += 1
                            bytes_written += BOX_BYTES
                    elif phase == "full_gc":
                        cb0 = len(cycles)
                        outcome["collected"] = gc.collect()
                        outcome["explicit_gc_intervals"] = cycles[cb0:]
                    outcome["defer_calls"] = deferred
                    outcome["weak_alive"] = weak_count(refs)
                    live = outcome["weak_alive"] * BOX_BYTES
                if phase == "idle":
                    time.sleep(args.idle)  # 预先指定无新操作窗口；不采帧，不在间隔内唤醒目标。
                t1 = time.monotonic_ns()
                outcome.update(
                    phase=phase,
                    pid=os.getpid(),
                    gid=sys._is_gil_enabled(),
                    start_ns=t0,
                    end_ns=t1,
                    physical=native_usage(os.getpid()),
                    main_native=native.current(),
                    gc_count=len(cycles),
                    gc_total_ns=sum(e - s for s, e, _, _ in cycles),
                    logical_live_bytes=live,
                    known_owned_objects_bytes=known,
                    workload_signature=signature,
                    work_rows=rows_written,
                    work_bytes=bytes_written,
                )
                print(json.dumps(outcome), flush=True)
            stop = sys.stdin.readline().strip()
            if stop not in ("stop", ""):
                raise ValueError(f"expected stop, got {stop!r}")
        finally:
            if args.kind == "qsbr":
                release_reader()
            if region is not None and not region.closed:
                region.close()
            gc.callbacks.remove(gc_cb)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("kind", choices=["heap", "raw", "qsbr"])
    p.add_argument(
        "variant", choices=["none", "full", "auto", "notify", "omit", "pinned", "detached"]
    )
    p.add_argument("mib", type=int)
    p.add_argument("seed", type=int)
    p.add_argument("idle", type=float)
    p.add_argument("library")
    p.add_argument("--drive-while-held", action="store_true")
    worker(p.parse_args())
