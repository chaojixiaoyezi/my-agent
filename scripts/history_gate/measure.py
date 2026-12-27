"""从归档启动真实网关，收集整进程文件调用，按相同位置比较两个历史规模。"""

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import traceback
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.history_gate import make_home
from scripts.history_gate.compare import check_limits, read_limits, write_comparison
from scripts.history_gate.counter import QUESTIONS, CounterFile, compile_counter
from scripts.history_gate.gateway import READ_FILES, gateway, isolate
from scripts.history_gate.seed import answered, check_tools, gateway_errors, people


@contextmanager
def recorded_gateway(root, calls, log, name, errors):
    """每代都单独核验停机证明，合并时保留失败那一代的日志。"""
    path = root / f"{name}.log"
    try:
        with gateway(root, calls.env, log_name=path.name) as client:
            yield client
    finally:
        if path.is_file():
            with path.open("rb") as source:
                shutil.copyfileobj(source, log)
    # 未完整停机立即停止。已退出的网关若有业务错误，保留错误并收齐其余诊断窗口，整轮仍判异常。
    if findings := gateway_errors(path):
        errors[name] = findings
        print(f"{name} 网关日志异常，本轮只供定位，见 {log.name}，错误行 {findings}", file=sys.stderr)


def windows(root, calls, log, grace_seconds):
    durations = {}
    requests = {}
    errors = {}

    def ask(name, operation, tools):
        start = time.monotonic()
        with calls.phase(name):
            response = operation()
        durations[name] = time.monotonic() - start
        requests[name] = answered(response, tools)

    with ExitStack() as stack:
        boot = time.monotonic()
        with calls.phase("warm"):
            client = stack.enter_context(recorded_gateway(root, calls, log, "gateway", errors))
            answered(client.ask(), 0)
            client.control("/new")
            # 主用户有一直无法交接的待办，保护期结束后照常测量，维护调用也要计入。
            before = calls.so_far()
            Event().wait(grace_seconds)
            print(f"启动保护期静置 {grace_seconds} 秒，网关调用 {calls.so_far() - before} 次", file=sys.stderr)
        durations["warm"] = time.monotonic() - boot
        reads = [("read_file", {"path": path}) for path in READ_FILES]
        questions = (
            ("plain", client.ask, 0),
            ("tool", lambda: client.ask(reads[:1]), 1),
            ("tools5", lambda: client.ask(reads), 5),
            ("terminal", client.terminal, 0),
            ("feishu", lambda: client.ask(user=people()[0]), 0),
        )
        # 用原有空闲窗口隔开两轮，避免同一轮后台整理同时落进两次相邻采样。
        for n in (1, 2):
            if n == 2:
                start = time.monotonic()
                with calls.phase("idle"):
                    Event().wait(60)
                durations["idle"] = time.monotonic() - start
            for name, operation, tools in questions:
                ask(f"{name}.{n}", operation, tools)

    # 两次首问必须各自重启，等就绪后整整 20 秒不发请求。
    for name in ("first.1", "first.2"):
        with recorded_gateway(root, calls, log, name, errors) as client:
            Event().wait(20)
            ask(name, client.ask, 0)
    if len(set(requests.values())) != len(requests):
        raise ValueError(f"测量窗口复用了请求，拒绝比较 {requests}")
    return durations, requests, errors


def select_samples(totals):
    """整次选取较小窗口，线程和函数只用同一次提问的明细。"""
    chosen = {"warm": "warm", "idle": "idle"}
    for name in QUESTIONS:
        samples = (f"{name}.1", f"{name}.2")
        best = min(samples, key=totals.__getitem__)
        if totals[best] <= 0:
            raise ValueError(f"{best} 未采集到问答调用，拒绝比较")
        chosen[name] = best
    return chosen


# 函数用途: 只在网关进程加载原生库，保存未重复计数的总数、原生线程和完整位置明细。
def measure(tree, cache, count, scale):
    started = time.monotonic()
    with make_home.workspace(cache, count) as work:
        root = work / "run"
        isolate(tree, root)
        manifest = make_home.unpack(root, cache / f"history-{count}.tar", count, scale)
        print(f"解包 {count} 个会话耗时 {time.monotonic() - started:.2f} 秒，启动 {tree} 的网关", file=sys.stderr)
        log = cache / f"gateway-{count}.log"
        with CounterFile(root, compile_counter(root)) as calls:
            from agent_py_agent.cli.gateway_loops import STARTUP_GRACE_WINDOW_SECONDS

            with log.open("wb") as output:
                durations, requests, errors = windows(root, calls, output, STARTUP_GRACE_WINDOW_SECONDS)
            samples = calls.rows()
            chosen = select_samples(calls.totals)
            rows = {name: samples[key] for name, key in chosen.items()}
            totals = {name: calls.totals[key] for name, key in chosen.items()}
            result = {"conversations": count, "tree": str(tree), "home": manifest,
                      "log_errors": errors,
                      "requests": {name: requests[chosen[name]] for name in QUESTIONS},
                      "seconds": {name: durations[key] for name, key in chosen.items()},
                      "samples": {"chosen": chosen, "totals": calls.totals, "seconds": durations, "requests": requests},
                      "totals": totals, "warm": rows.pop("warm"),
                      "feishu": rows.pop("feishu"), "counts": rows, "detail": calls.detail}
        path = cache / f"profile-{count}.json"
        scratch = cache / f"pending-{count}.json"
        scratch.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        check_tools(root / "home/owners/local/main",
                    {requests[f"{name}.{n}"]: ["read_file"] * number
                     for name, number in (("tool", 1), ("tools5", 5)) for n in (1, 2)})
        scratch.replace(path)
    print(f"{count} 个会话测量耗时 {time.monotonic() - started:.2f} 秒，调用总数 {totals}，"
          f"每多一个工具 {(totals['tools5'] - totals['tool']) / 4:g} 次，明细见 {path}", file=sys.stderr)
    return result


def main():
    parser = make_home.options(__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--one-home", action="store_true", help="只建并测基准档，检查七个调用上限")
    mode.add_argument("--collect", type=int, choices=(1, 10), help=argparse.SUPPRESS)
    parser.add_argument("--max-extra-calls", type=int, default=32, help="各阶段每个位置和线程允许的绝对增量")
    args = parser.parse_args()
    if args.max_extra_calls < 0:
        parser.error("--max-extra-calls 必须为非负整数")
    tree, cache = make_home.locations(args)
    common = ["--tree", str(tree), "--cache", str(cache), "--conversations", str(args.conversations)]
    python = [sys.executable, "-I", "-B"]
    if args.collect:
        count = args.conversations * args.collect
        if not (cache / f"history-{count}.tar").exists():
            flags = ["--tenfold"] if args.collect == 10 else []
            subprocess.run([*python, make_home.__file__, *common, *flags], check=True)
        measure(tree, cache, count, args.collect)
        return 0
    limits = read_limits(Path(__file__).with_name("limits.tsv"))

    # 每档进程退出后才启动下一档。基准档超限仍要完整采集十倍档，不能遮住增量。
    def collect(scale):
        subprocess.run([*python, __file__, *common, "--collect", str(scale)], check=True)
        profile = cache / f"profile-{args.conversations * scale}.json"
        return json.loads(profile.read_text(encoding="utf-8"))

    small = collect(1)
    exceeded = check_limits(small["totals"], limits, sys.stderr)
    if not args.one_home:
        return max(exceeded, write_comparison(small, collect(10), args.max_extra_calls, sys.stdout))
    return 2 if small["log_errors"] else exceeded


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, KeyError, ImportError, RuntimeError, sqlite3.Error,
            tarfile.TarError, subprocess.SubprocessError):
        traceback.print_exc()
        raise SystemExit(2) from None
