"""每次指挥私有基线的一段，另一个进程只采样，不生成模型、用户或工具流量。"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from .measure_gateway_http_heap import native_usage


def check_cli_return(outcome):
    rc = outcome["rc"]
    if rc:
        print(f"private gateway CLI returned {rc}; see its gateway.log", file=sys.stderr)
        raise SystemExit(rc)


def run(lab, command, label, interval=10):
    pid = int((lab / "pid").read_text())
    facts = lab / "facts.jsonl"

    def endings():
        rows = (json.loads(line) for line in facts.read_text().splitlines() if line.endswith("}"))
        return [row for row in rows if row["phase"] == end_phase]

    def check_owner():
        result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
        expected = result.stdout.strip().split()
        module = ["-m", "scripts.bench.live_gateway_heap_soak"]
        if result.returncode:
            return False
        return any(expected[i : i + 2] == module for i in range(1, len(expected)))

    def sample(i, detailed):
        base = lab / "external" / f"{label}-{i:02}"
        data = {"monotonic_s": time.monotonic(), "pid": pid, "index": i, **native_usage(pid)}
        for tool, cmd in (
            ("footprint", ["/usr/bin/footprint", "-f", "bytes", "-p", str(pid)]),
            ("vmmap", ["/usr/bin/vmmap", "-summary", "-pages", str(pid)]),
        ):
            if tool == "vmmap" and not detailed:
                continue
            with base.with_suffix("." + tool).open("xb") as fp:
                subprocess.run(cmd, stdout=fp, stderr=subprocess.STDOUT, check=True)
        with (lab / "external" / (label + ".jsonl")).open("a") as out:
            print(json.dumps(data), file=out)

    if not check_owner():
        raise RuntimeError("private baseline PID/command does not match")
    end_phase = "cli_return" if command == "stop" else command + "_end"
    before = len(endings())
    if command != "stop":
        sample(0, True)
    with (lab / "control").open("w") as control:
        print(command, file=control)
    started = time.monotonic()
    index = 1
    while len(finished := endings()) == before:
        if not check_owner():
            raise RuntimeError("private baseline exited before " + end_phase)
        now = time.monotonic()
        if command != "stop" and now >= started + index * interval:
            sample(index, index % max(1, 150 // interval) == 0)
            index += 1
        time.sleep(0.5)
    if command != "stop":
        sample(index, True)
    else:
        # S2 已写 cli_return=0，但 liveness 仍见本 PID 在清理夹具；下档只在本进程实退后起。
        while check_owner():
            time.sleep(0.1)
    print(
        json.dumps(
            {
                "label": label,
                "command": command,
                "elapsed_s": round(time.monotonic() - started, 2),
                "phase": end_phase,
                "external_samples": index + 1 if command != "stop" else 0,
            }
        ),
        flush=True,
    )

    if command == "stop":
        check_cli_return(finished[-1])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", type=Path)
    parser.add_argument("command", choices=("load", "idle", "stop"))
    parser.add_argument("label")
    parser.add_argument("--interval", type=int, choices=(10, 60), default=10)
    opt = parser.parse_args()
    run(opt.lab, opt.command, opt.label, opt.interval)
