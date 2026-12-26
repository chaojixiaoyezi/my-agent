"""从归档启动真实网关，收集整进程文件调用，按相同位置比较两个历史规模。"""

import json
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import traceback
from contextlib import ExitStack
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.history_gate import make_home
from scripts.history_gate.compare import write_comparison
from scripts.history_gate.counter import CounterFile, compile_counter
from scripts.history_gate.gateway import gateway, isolate
from scripts.history_gate.seed import answered, check_log, check_tools, people

# 静下来的标准与验收线相同：连续一分钟，每秒不到 50 次文件调用。
_REST_CALLS_PER_MINUTE = 3000
# 整理旧资料的时间上限（秒）。到点照样往下量，还没停手的位置会在空闲窗口的增量里现形。
_REST_LIMIT_SECONDS = 1800


# 函数用途: 合成旧家第一次要转换和整理，等这些只做一次的活做完，空闲窗口才代表平时。
def settle(calls):
    start = time.monotonic()
    minutes = []
    while time.monotonic() - start < _REST_LIMIT_SECONDS:
        before = calls.so_far()
        threading.Event().wait(60)
        minutes.append(calls.so_far() - before)
        if minutes[-1] <= _REST_CALLS_PER_MINUTE:
            print(f"旧资料整理完，用时 {time.monotonic() - start:.0f} 秒，每分钟次数 {minutes}", file=sys.stderr)
            return
    print(f"{_REST_LIMIT_SECONDS} 秒后仍未静下来，每分钟次数 {minutes}", file=sys.stderr)


# 函数用途: 启动、预热及保护期独立归因，正式窗口不交叠，最后另测飞书首问。
def windows(stack, root, calls):
    from agent_py_agent.cli.gateway_loops import STARTUP_GRACE_WINDOW_SECONDS

    durations = {}
    requests = {}
    boot = time.monotonic()
    with calls.phase("warm"):
        client = stack.enter_context(gateway(root, calls.env))
        answered(client.ask(), 0)
        client.control("/new")
        threading.Event().wait(STARTUP_GRACE_WINDOW_SECONDS)
        settle(calls)
    durations["warm"] = time.monotonic() - boot
    start = time.monotonic()
    with calls.phase("idle"):
        threading.Event().wait(60)
    durations["idle"] = time.monotonic() - start
    for name, operation, tools in (
        ("plain", client.ask, 0),
        ("tool", lambda: client.ask(("read_file", {"path": "notes.txt"})), 1),
        ("terminal", client.terminal, 0),
        ("feishu", lambda: client.ask(user=people()[0]), 0),
    ):
        start = time.monotonic()
        with calls.phase(name):
            response = operation()
        durations[name] = time.monotonic() - start
        requests[name] = answered(response, tools)
    if len(set(requests.values())) != len(requests):
        raise ValueError(f"测量窗口复用了请求，拒绝比较 {requests}")
    return durations, requests


# 函数用途: 只在网关进程加载原生库，保存未重复计数的总数、原生线程和完整位置明细。
def measure(tree, cache, count):
    with make_home.workspace(cache, count) as work:
        root = work / "run"
        isolate(tree, root)
        manifest = make_home.unpack(root, cache / f"history-{count}.tar", count)
        print(f"已解包 {count} 个会话，启动 {tree} 的网关", file=sys.stderr)
        log = cache / f"gateway-{count}.log"
        with CounterFile(root, compile_counter(root)) as calls:
            try:
                with ExitStack() as stack:
                    durations, requests = windows(stack, root, calls)
            finally:
                if (root / "gateway.log").is_file():
                    shutil.copyfile(root / "gateway.log", log)
            rows = calls.rows()
            result = {"conversations": count, "tree": str(tree), "home": manifest, "requests": requests,
                      "seconds": durations, "totals": calls.totals, "warm": rows.pop("warm"),
                      "feishu": rows.pop("feishu"), "counts": rows, "detail": calls.detail}
        path = cache / f"profile-{count}.json"
        scratch = cache / f"pending-{count}.json"
        scratch.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        check_log(log)
        check_tools(root / "home/owners/local/main", {requests["tool"]: "read_file"})
        scratch.replace(path)
        print(f"{count} 个会话，调用总数 {dict(calls.totals)}，明细见 {path}", file=sys.stderr)
        return result


# 函数用途: 各规模缺包才生成；两个家各用一个进程同时测，都完整结束后才打印同一张表。
def main():
    parser = make_home.options(__doc__)
    parser.add_argument("--one-home", action="store_true", help="只测 --conversations 这一个规模，由主进程分头调用")
    parser.add_argument("--max-extra-calls", type=int, default=32, help="各阶段每个位置和线程允许的绝对增量")
    args = parser.parse_args()
    if args.max_extra_calls < 0:
        parser.error("--max-extra-calls 必须为非负整数")
    tree, cache = make_home.locations(args)
    if args.one_home:
        measure(tree, cache, args.conversations)
        return 0
    sizes = (args.conversations, 10 * args.conversations)
    for n in sizes:
        if not (cache / f"history-{n}.tar").exists():
            subprocess.run([sys.executable, "-I", "-B", make_home.__file__, "--tree", str(tree),
                            "--cache", str(cache), "--conversations", str(n)], check=True)
    runs = [subprocess.Popen([sys.executable, "-I", "-B", __file__, "--tree", str(tree), "--cache", str(cache),
                              "--conversations", str(n), "--one-home"]) for n in sizes]
    codes = [run.wait() for run in runs]
    if any(codes):
        raise RuntimeError(f"有一个规模没有测完，见 {cache} 里的日志")
    small, large = (json.loads((cache / f"profile-{n}.json").read_text(encoding="utf-8")) for n in sizes)
    return write_comparison(small, large, args.max_extra_calls, sys.stdout)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, KeyError, ImportError, RuntimeError, sqlite3.Error,
            tarfile.TarError, subprocess.SubprocessError):
        traceback.print_exc()
        raise SystemExit(2) from None
