"""按阶段、线程和位置比较两份已经汇总的合成调用计数；不采集数据。"""

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path
from typing import TextIO

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.history_gate.counter import QUESTIONS


# 函数用途: 在各自阶段内累加每个位置和线程的合成计数，不读取路径或运行状态。
def _tally(profile: dict) -> tuple[int, Counter]:
    size = profile["conversations"]
    if type(size) is not int or size <= 0:
        raise ValueError(f"conversations 应为正整数，收到 {size!r}")
    phases = profile["counts"]
    legacy = {"idle", "plain", "tool", "terminal"}
    if set(phases) not in (legacy, legacy | {"first", "tools5"}):
        raise ValueError(f"提问或空闲采样窗口不全，收到 {list(phases)!r}")
    result = Counter()
    # 旧的离线四窗口输入仍独立可用。实测的飞书和预热明细不能只给一边。
    phases = dict(phases)
    if "first" in phases or "feishu" in profile or "warm" in profile:
        phases.update(feishu=profile["feishu"], warm=profile["warm"])
    for phase, rows in phases.items():
        if not rows:
            raise ValueError(f"{phase} 没有计数行；零次调用请显式填 0")
        for thread, place, calls in rows:
            if not isinstance(thread, str) or not thread or not isinstance(place, str) or not place:
                raise ValueError(f"{phase} 的线程和位置标签应是非空字符串，收到 {thread!r}、{place!r}")
            if type(calls) is not int or calls < 0:
                raise ValueError(f"{phase}/{thread}/{place} 调用次数应为非负整数，收到 {calls!r}")
            result[phase, place, "合计", ""] += calls
            result[phase, place, "线程", thread] += calls
    return size, result


# 函数用途: 并排写出两个规模的组计数；单个线程或位置合计的增量超过容差即返回 1。
def write_comparison(one: dict, ten: dict, max_extra_calls: int, out: TextIO) -> int:
    small_size, small = _tally(one)
    large_size, large = _tally(ten)
    if {key[0] for key in small} != {key[0] for key in large}:
        raise ValueError("两档的采样窗口不同，不能比较")
    if large_size != 10 * small_size:
        raise ValueError(f"第二份的 conversations 应是第一份的十倍，收到 {small_size} 和 {large_size}")
    if type(max_extra_calls) is not int or max_extra_calls < 0:
        raise ValueError(f"允许增加的次数应为非负整数，收到 {max_extra_calls!r}")
    writer = csv.writer(out, delimiter="\t", lineterminator="\n")
    writer.writerow(("阶段", "位置", "范围", "线程", "1×", "10×", "增量", "超额"))
    exceeded = False
    phases = ("idle", *QUESTIONS, "warm")

    # 函数用途: 同一窗口先看真实总量，再看增量最大的调用位置及各线程的明细。
    def order(key):
        return (phases.index(key[0]), key[1] != "(全部调用)", key[2], small[key] - large[key], key)

    for key in sorted(small.keys() | large.keys(), key=order):
        delta = large[key] - small[key]
        # 启动期包含首次建索引和迁移，单列在表尾，绝不并入稳态开销。
        if key[0] == "warm":
            writer.writerow((*key, small[key], large[key], delta, "仅观察"))
            continue
        over = delta > max_extra_calls
        writer.writerow((*key, small[key], large[key], delta, "是" if over else "否"))
        exceeded |= over
    if one.get("log_errors") or ten.get("log_errors"):
        print("网关日志有异常，比较只供定位。请核对两档的 log_errors 和网关日志。", file=sys.stderr)
        return 2
    return int(exceeded)


# 函数用途: 从指定的两个合成 JSON 文件读数，结果仅写到标准输出。
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("one", type=Path, help="1× 合成计数 JSON")
    parser.add_argument("ten", type=Path, help="10× 合成计数 JSON")
    parser.add_argument("--max-extra-calls", type=int, required=True, help="每个组允许多出的绝对次数")
    args = parser.parse_args(argv)
    one = json.loads(args.one.read_text(encoding="utf-8"))
    ten = json.loads(args.ten.read_text(encoding="utf-8"))
    return write_comparison(one, ten, args.max_extra_calls, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
