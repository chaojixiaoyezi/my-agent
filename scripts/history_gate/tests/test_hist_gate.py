"""纯合成计数的普通功能测试；不启动产品，也不创建历史库。"""

import csv
from io import StringIO
from pathlib import Path

from scripts.history_gate.compare import main, write_comparison


# 函数用途: 构造两个规模均可使用的四阶段合成输入。
def profile(conversations, idle, plain):
    return {
        "conversations": conversations,
        "counts": {
            "idle": idle,
            "plain": plain,
            "tool": [["t1", "tools", 1]],
            "terminal": [["t2", "prompt", 0]],
        },
    }


# 函数用途: 检查分段求和、阶段隔离、增长正好等于容差，以及只出现在一侧的位置。
def test_sums_slices_without_mixing_phases():
    one = profile(200, [["t1", "scan", 2], ["t1", "scan", 1]], [["t1", "scan", 3]])
    ten = profile(2000, [["t1", "scan", 4]], [["t1", "new", 1]])
    out = StringIO()
    assert write_comparison(one, ten, 1, out) == 0
    lines = out.getvalue().splitlines()
    assert "idle\tscan\t合计\t\t3\t4\t1\t否" in lines
    assert "idle\tscan\t线程\tt1\t3\t4\t1\t否" in lines
    assert "plain\tscan\t合计\t\t3\t0\t-3\t否" in lines
    assert "plain\tnew\t合计\t\t0\t1\t1\t否" in lines


# 函数用途: 验证多个线程各自只增一次，仍能在同一位置的合计中看到超额。
def test_place_total_can_grow_across_threads():
    one = profile(200, [["t1", "scan", 2], ["t2", "scan", 3]], [["t1", "ask", 1]])
    ten = profile(2000, [["t1", "scan", 3], ["t2", "scan", 4]], [["t1", "ask", 1]])
    out = StringIO()
    assert write_comparison(one, ten, 1, out) == 1
    assert [row for row in out.getvalue().splitlines() if row.endswith("是")] == [
        "idle\tscan\t合计\t\t5\t7\t2\t是"
    ]


# 函数用途: 验证位置总数持平时，单线程增加不会被其他线程的下降抵消。
def test_thread_growth_is_not_hidden_by_the_total():
    one = profile(200, [["t1", "scan", 3], ["t2", "scan", 2]], [["t1", "ask", 1]])
    ten = profile(2000, [["t1", "scan", 5], ["t2", "scan", 0]], [["t1", "ask", 1]])
    out = StringIO()
    assert write_comparison(one, ten, 1, out) == 1
    assert [row for row in out.getvalue().splitlines() if row.endswith("是")] == [
        "idle\tscan\t线程\tt1\t3\t5\t2\t是"
    ]


# 函数用途: 从命令行入口读取随仓自造的两个 JSON 文件，不启动子进程。
def test_cli_reads_the_two_synthetic_examples(capsys):
    examples = Path(__file__).resolve().parents[1] / "examples"
    files = [str(examples / "one.json"), str(examples / "ten.json")]
    assert main([*files, "--max-extra-calls", "1"]) == 0
    assert "idle\tplace_a\t合计\t\t3\t4\t1\t否" in capsys.readouterr().out
    assert main([*files, "--max-extra-calls", "0"]) == 1
    assert "idle\tplace_a\t合计\t\t3\t4\t1\t是" in capsys.readouterr().out


# 函数用途: 核对简报的数量计划，只有装满的模型调用记录表不放大。
def test_history_size_plan_keeps_only_model_calls_fixed():
    source = Path(__file__).resolve().parents[1] / "history_sizes.tsv"
    with source.open(encoding="utf-8", newline="") as table:
        rows = {r["历史类别"]: (int(r["1×"]), int(r["10×"])) for r in csv.DictReader(table, delimiter="\t")}
    assert len(rows) == 14
    assert rows.pop("model_calls") == (50_000, 50_000)
    assert rows["conversations"] == (4500, 45_000)
    assert all(ten == 10 * one for one, ten in rows.values())
