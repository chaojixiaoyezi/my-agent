"""Lab: two gateways, same code and synthetic load at once, only MIMALLOC_PURGE_DELAY differs.
usage: purge_delay_pair.py <out dir> <seed db> <windows> <load s> <idle s> <ms of arm 1> <ms of arm 2>"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from agent_py_agent.agent.common.runtime_manifest import apply_gateway_allocator_defaults
from scripts.bench.measure_gateway_http_heap import native_usage

out, seed, windows, load, idle, *delays = sys.argv[1:]
out, tree, kids = Path(out), Path.cwd(), {}


def phase(name, key):
    facts = out / name / "facts.jsonl"
    rows = [json.loads(x) for x in facts.read_text().splitlines() if x.endswith("}")] if facts.exists() else []
    return [x for x in rows if x.get("phase") == key]


def cpu_seconds(pid):
    if sys.platform != "linux":
        return None
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return round((int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"), 1)


def wait(key, limit):
    until, peak = time.monotonic() + limit, {}
    while not all(phase(n, key) for n in kids):
        for n, kid in kids.items():
            if kid.poll() is not None or phase(n, "observer_error"):
                raise RuntimeError(f"{n} rc={kid.returncode} {phase(n, 'observer_error')}")
        if time.monotonic() > until:
            raise TimeoutError(key)
        time.sleep(0.5)
    return peak


def tell(command):
    for n in kids:
        with (out / n / "control").open("w", buffering=1) as fifo:
            fifo.write(command + "\n")


def facts(label):
    for n, kid in kids.items():
        use = native_usage(kid.pid)
        end = phase(n, label)[-1]
        print(json.dumps({"arm": n, "at": label, "rss_mib": use["rss_bytes"] >> 20, "peak_mib": use["lifetime_peak_phys_bytes"] >> 20,
                          "threads": use["native_threads"], "cpu_s": cpu_seconds(kid.pid),
                          "answers": end["rate"]["stream_ready_counts"].get("sse_finished", 0), "turns": end["states"].get("done", 0),
                          "states": end["states"], "accepted": end.get("accept"), "stream": end["rate"]["stream_ready_counts"]}), flush=True)


out.mkdir(parents=True)
try:
    for i, ms in enumerate(delays):
        name = f"d{ms}-{i}"
        lab = out / name
        for part in ("home", "app", "tmp"):
            (lab / part).mkdir(parents=True)
        shutil.copyfile(seed, lab / "seed-runtime.db")
        env = {"HOME": str(lab / "home"), "MY_AGENT_HOME": str(lab / "app"), "TMPDIR": str(lab / "tmp"), "HEAP_LAB": str(lab),
               "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONPATH": str(tree), "PYTHONHASHSEED": "759",
               "NO_PROXY": "127.0.0.1,localhost", "LC_ALL": "C.UTF-8", "TZ": "UTC", "PYTHONDONTWRITEBYTECODE": "1", "MIMALLOC_PURGE_DELAY": ms}
        apply_gateway_allocator_defaults(env)
        argv = [sys.executable, "-X", "gil=0", "-m", "scripts.bench.live_gateway_heap_soak", "--closed-loop-rate", "--shape", "large-db", "--wide-file-reads",
                "--windows", windows, "--stage-seconds", load, "--idle-stage-seconds", idle, "--paired-port", str(int(os.environ.get("PAIR_PORT", "36431")) + i), "--delay-seed", "759"]
        kids[name] = subprocess.Popen(argv, cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=(lab / "cli-private.log").open("xb"), stderr=subprocess.STDOUT)
    wait("ready", 240)
    print("READY", os.cpu_count(), "cores load", os.getloadavg(), flush=True)
    tell("load")
    wait("load_end", float(load) + 90)
    facts("load_end")
    print("LOADAVG", os.getloadavg(), flush=True)
    tell("idle")
    wait("idle_end", float(idle) + 90)
    facts("idle_end")
    tell("stop")
    for kid in kids.values():
        kid.wait(timeout=90)
    print("PAIR_DONE", {n: k.returncode for n, k in kids.items()}, flush=True)
finally:
    for kid in kids.values():
        if kid.poll() is None:
            kid.kill()
    for name in kids:
        shutil.rmtree(out / name / "app", ignore_errors=True)
