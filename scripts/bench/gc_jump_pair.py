"""运行只属于本次测试的一对 Darwin/3.14t 子进程；交换臂序，分段读物理记账。"""

from __future__ import annotations

import argparse
import json
import os
import re
import selectors
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from agent_py_agent.agent.common.runtime_manifest import (
    _GATEWAY_MIMALLOC_DEFAULTS,
    apply_gateway_allocator_defaults,
)
from scripts.bench.gc_jump_worker import PHASES, phases_for
from scripts.bench.measure_gateway_http_heap import native_usage

VARIANTS = {"raw": ("omit", "notify"), "qsbr": ("detached", "pinned"), "heap": ("none", "full")}


def record(file, **row):
    print(json.dumps(row, sort_keys=True), file=file, flush=True)


def os_summary(pid, dest, stage):
    for tool, cmd in (
        ("foot", ["/usr/bin/footprint", "-f", "bytes", "--swapped", "-p", str(pid)]),
        ("vm", ["/usr/bin/vmmap", "-summary", "-pages", str(pid)]),
    ):
        # 不采地址、分配栈、路径或页内容；两份是顺序截面，不能相减当成同一时刻。
        t0 = time.monotonic_ns()
        run = subprocess.run(cmd, capture_output=True, text=True)
        t1 = time.monotonic_ns()
        if run.returncode:
            raise RuntimeError(
                f"{cmd} rc={run.returncode}: {run.stderr.strip()} {run.stdout[-300:]}"
            )
        if tool == "vm":
            keep = [
                s
                for s in run.stdout.splitlines()
                if re.match(r"^\s*(VIRTUAL|REGION TYPE|Memory Tag 240\b|TOTAL\s+\d)", s)
            ]
        else:
            keep = [
                s
                for s in run.stdout.splitlines()
                if re.search(
                    r"footprint:|reclaimable|memory tag 240|^\s*TOTAL\b|\bTOTAL\s*$", s, re.I
                )
            ]
        if not keep:
            raise ValueError(f"{tool} unexpected summary: {run.stdout[:500]}")
        with (dest / f"{stage}.{tool}").open("x") as out:
            out.write("\n".join(keep) + "\n")
        yield {"tool": tool, "beg_ns": t0, "end_ns": t1, "pid": pid}


def run_pair(args, number, log):
    label = f"p{number}"
    names = ("A", "B") if number % 2 else ("B", "A")
    children, dirs = {}, {}
    variants = VARIANTS[args.kind] if args.option is None else ("auto", "auto")
    with ExitStack() as stack:
        for side in names:
            dest = args.out / f"{label}-{side}"
            dest.mkdir()
            dirs[side] = dest
            for path in ("home", "app", "tmp"):
                (dest / path).mkdir()
            env = apply_gateway_allocator_defaults(
                {
                    "HOME": str(dest / "home"),
                    "MY_AGENT_HOME": str(dest / "app"),
                    "TMPDIR": str(dest / "tmp"),
                    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                    "LC_ALL": "C",
                    "PYTHONHASHSEED": str(args.seed),
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
            )
            if args.option and side == "B":
                key, val = args.option
                env[key] = val
            argv = [
                sys.executable,
                "-B",
                "-X",
                "gil=0",
                "-m",
                "scripts.bench.gc_jump_worker",
                args.kind,
                variants[side == "B"],
                str(args.mib),
                str(args.seed),
                str(args.idle),
                str(args.library),
            ]
            if args.drive_while_held:
                argv.append("--drive-while-held")
            err = stack.enter_context((dest / "worker.stderr").open("xb"))
            child = stack.enter_context(
                subprocess.Popen(
                    argv,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=err,
                    bufsize=0,
                )
            )
            children[side] = child
            stack.callback(child.stdin.close)
            record(
                log,
                pair=label,
                side=side,
                launch=argv,
                pid=child.pid,
                allocator={k: env[k] for k in _GATEWAY_MIMALLOC_DEFAULTS},
            )
        for phase in phases_for(args.kind, args.drive_while_held):
            phase_rows = {}
            with selectors.DefaultSelector() as sel:
                for side in names:
                    ch = children[side]
                    if ch.stdin.write(f"{phase}\n".encode()) != len(phase) + 1:
                        raise OSError(f"{side} partial phase write: {phase}")
                    sel.register(ch.stdout, selectors.EVENT_READ, data=side)
                while sel.get_map():
                    for side, ch in children.items():
                        record(
                            log,
                            pair=label,
                            side=side,
                            phase=phase,
                            sample_ns=time.monotonic_ns(),
                            usage=native_usage(ch.pid),
                        )
                    # 1.5 秒线上 GC 报告：目标分辨率 20 ms；实际最大采样间隔从时间戳复算。
                    for key, _ in sel.select(0.02):
                        side = key.data
                        buf = key.fileobj.readline()
                        if not buf:
                            raise RuntimeError(
                                f"{label}/{side}:{phase} EOF rc={children[side].poll()} see {dirs[side]}/worker.stderr"
                            )
                        row = json.loads(buf)
                        if row["pid"] != children[side].pid or row["phase"] != phase or row["gid"]:
                            raise ValueError(f"{label}/{side}:{phase} identity/mode mismatch")
                        phase_rows[side] = row
                        record(log, pair=label, side=side, worker=row)
                        sel.unregister(key.fileobj)
            work_keys = ("work_rows", "work_bytes", "workload_signature")
            if any(phase_rows["A"][k] != phase_rows["B"][k] for k in work_keys):
                raise ValueError(f"completed work differs at {label}/{phase}")
            if phase in args.snapshots:
                for side in names:
                    for result in os_summary(children[side].pid, dirs[side], phase):
                        record(log, pair=label, side=side, phase=phase, external=result)
        for child in children.values():
            child.stdin.write(b"stop\n")
        for side, ch in children.items():
            code = ch.wait()
            record(log, pair=label, side=side, exit=code, pid=ch.pid, end_ns=time.monotonic_ns())
            if code:
                raise RuntimeError(f"{label}/{side} exit {code}: {dirs[side]}/worker.stderr")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("kind", choices=PHASES)
    p.add_argument("out", type=Path)
    p.add_argument("library", type=Path)
    p.add_argument("--mib", type=int, required=True, help="each arm, payload bytes before overhead")
    p.add_argument(
        "--pairs", type=int, required=True, help="fresh pairs; every second pair swaps order"
    )
    p.add_argument("--idle", type=float, required=True)
    p.add_argument("--seed", type=int, default=776)
    p.add_argument("--snapshots", nargs="+", help="default: every phase")
    p.add_argument(
        "--option",
        nargs=2,
        metavar=("EXISTING_VAR", "VALUE"),
        help="one existing allocator key; both arms use default auto GC",
    )
    p.add_argument(
        "--drive-while-held",
        action="store_true",
        help="QSBR 两臂都在放开控制线程前再做同样的推进工作",
    )
    args = p.parse_args()
    if args.drive_while_held and args.kind != "qsbr":
        p.error("drive-while-held requires qsbr")
    if args.option and (args.kind != "heap" or args.option[0] not in _GATEWAY_MIMALLOC_DEFAULTS):
        p.error("option comparisons require heap and one existing allocator variable")
    if args.mib <= 0 or args.pairs <= 0 or args.idle < 0:
        p.error("mib/pairs must be positive; idle must be nonnegative")
    args.out = args.out.resolve()
    args.library = args.library.resolve(strict=True)
    args.out.mkdir()
    phases = phases_for(args.kind, args.drive_while_held)
    args.snapshots = set(args.snapshots or phases)
    if not args.snapshots.issubset(phases):
        p.error("snapshot phases must exist in selected experiment")
    with (args.out / "events.jsonl").open("x") as log:
        record(
            log,
            start_ns=time.monotonic_ns(),
            version=sys.version,
            executable=sys.executable,
            page_bytes=os.sysconf("SC_PAGE_SIZE"),
            argv=sys.argv,
            load=os.getloadavg(),
        )
        for number in range(1, args.pairs + 1):
            run_pair(args, number, log)
        record(log, end_ns=time.monotonic_ns(), load=os.getloadavg())
    print(
        f"{args.kind} completed_pairs={args.pairs} completed_arms={2 * args.pairs} mib_each={args.mib} exits=0"
    )


if __name__ == "__main__":
    main()
