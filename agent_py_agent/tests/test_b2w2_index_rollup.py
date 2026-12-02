# LLM: 遥测来源与分片都在 pytest 临时 owner 下；参照值来自原逐行窗口查询（撤销聚合水位后同一 view 回退原 SQL）。
# 模块用途: 验证遥测工具统计由持久化按日可合并聚合得出：32k+ 样本不再触发 VM 预算中断、与原查询逐值相等、
#   窗口边缘不完整日与 view 之后新发布行精确补算、聚合滞后显式 partial。
from __future__ import annotations

import json
import random
import sqlite3

from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
from agent_py_agent.agent.observability.telemetry_ledger import ToolCallRecord, ToolTelemetryLedger

PARTS = ('data', 'telemetry', 'tool_calls.jsonl')
DAY = 86400
T0 = 1_700_000_000.0


# LLM: 近唯一浮点耗时（三位小数，同写者 round 口径），多工具、多 owner、错误码与跨 UTC 日时间。
# 函数用途: 生成一条遥测 JSONL 记录。
def _line(n, rng, *, spacing, owners=('owner-a', 'owner-b')):
    duration = round(rng.lognormvariate(5, 1.2), 3)
    failed = n % 7 == 0
    return json.dumps(ToolCallRecord(
        call_id=f'call-{n:07d}', tool_name=f'tool_{n % 11}', owner_id=owners[n % len(owners)],
        started_at=T0 + n * spacing, ended_at=T0 + n * spacing + duration / 1000, duration_ms=duration,
        status='error' if failed else 'ok', error_code=f'E_{n % 3}' if failed else '',
        args_summary={'q': 'x' * 16},
    ).to_dict(), separators=(',', ':'))


# 函数用途: 写入 count 条记录（可选最后一行不带 LF），返回来源路径。
def _write(home, count, *, spacing, seed=7, first=0, tail_without_lf=False):
    rng = random.Random(seed)
    path = home.joinpath(*PARTS)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [_line(n, rng, spacing=spacing) for n in range(first, first + count)]
    text = '\n'.join(lines) + ('' if tail_without_lf else '\n')
    with path.open('a') as handle:
        handle.write(text)
    return path


# 函数用途: 推进到完整投影。
def _complete(index):
    for _ in range(40):
        view = index.advance('telemetry', PARTS)
        if view['status'] != 'partial':
            break
    assert (view['status'], view['reason']) == ('complete', 'covered'), view['reason']
    return view


# 函数用途: 返回遥测分片路径。
def _shard(home):
    return home / 'cache' / 'owner_read_index' / (OwnerReadIndex(home)._source_id('telemetry', PARTS) + '.v1.sqlite3')


# LLM: 撤销聚合水位后同一 view 走原逐行窗口查询（中等规模内可完成），作为逐值相等的参照。
# 函数用途: 计算原查询参照结果。
def _reference(home, index, view, filters_list):
    with sqlite3.connect(_shard(home)) as connection:
        connection.execute("DELETE FROM ori_meta WHERE key LIKE 'aggregate:%'")
    return [index.telemetry_rollup(view, filters=filters) for filters in filters_list]


# LLM: 基线窗口函数查询对 32k 样本需约 627 万 VM 步，超出 200 万连接预算报告 partial/sqlite_budget。
# 函数用途: 32k+ 样本统计完整返回且不触发预算中断。
def test_rollup_on_32k_samples_completes_without_sqlite_budget(tmp_path):
    _write(tmp_path, 32_053, spacing=30)
    ledger = ToolTelemetryLedger(tmp_path)
    view = _complete(ledger._read_index)
    report = ledger.aggregate_tool_stats_report(view=view)
    assert (report['coverage']['status'], report['coverage']['reason']) == ('complete', 'covered')
    assert report['value']['total_calls'] == 32_053 and len(report['value']['tools']) == 11
    tool = report['value']['tools']['tool_0']
    assert tool['calls'] == 2914 and tool['p50_duration_ms'] <= tool['p95_duration_ms'] <= tool['max_duration_ms']


# LLM: 含无 LF 尾行、两个 owner、错误码与两端不完整日；聚合结果必须与原查询逐值相等（含均值与 nearest-rank 分位）。
# 函数用途: 中等规模卷上聚合统计等于原逐行窗口查询。
def test_rollup_equals_the_row_query_reference_on_a_mid_size_volume(tmp_path):
    _write(tmp_path, 6_000, spacing=61.7, tail_without_lf=True)
    index = OwnerReadIndex(tmp_path)
    view = _complete(index)
    filters_list = [None, {'owner_id': 'owner-a'}, {'since': T0 + 0.6 * DAY, 'until': T0 + 2.3 * DAY},
                    {'since': T0 + DAY - T0 % DAY, 'until': T0 + 3 * DAY - T0 % DAY, 'owner_id': 'owner-b'}]
    merged = [index.telemetry_rollup(view, filters=filters) for filters in filters_list]
    reference = _reference(tmp_path, index, view, filters_list)
    for got, expected in zip(merged, reference):
        assert got['coverage']['status'] == expected['coverage']['status'] == 'complete'
        assert got['value'] == expected['value']
    assert merged[0]['value']['total_calls'] == 6_000


# LLM: view 捕获后又发布了新行（含已有最后一日与新一日），聚合已领先 view；该日改由可见行精确补算。
# 函数用途: 窗口边缘不完整日与 view 之后新发布行均精确。
def test_rollup_is_exact_for_edge_days_and_rows_published_after_the_view(tmp_path):
    _write(tmp_path, 3_000, spacing=97.3)
    index = OwnerReadIndex(tmp_path)
    old_view = _complete(index)
    _write(tmp_path, 900, spacing=97.3, seed=11, first=3_000)
    new_view = _complete(index)
    assert new_view['through'] > old_view['through']
    filters_list = [None, {'since': T0 + 0.37 * DAY, 'until': T0 + 3.71 * DAY}, {'until': T0 + 1.5 * DAY}]
    merged = [index.telemetry_rollup(old_view, filters=filters) for filters in filters_list]
    reference = _reference(tmp_path, index, old_view, filters_list)
    for got, expected in zip(merged, reference):
        assert got['coverage']['status'] == expected['coverage']['status'] == 'complete'
        assert got['value'] == expected['value']
    assert merged[0]['value']['total_calls'] == 3_000


# 函数用途: 聚合水位落后于检查点时显式 partial，不给数值。
def test_lagging_aggregate_reports_partial(tmp_path):
    _write(tmp_path, 500, spacing=600)
    index = OwnerReadIndex(tmp_path)
    view = _complete(index)
    assert index.telemetry_rollup(view)['coverage']['status'] == 'complete'
    with sqlite3.connect(_shard(tmp_path)) as connection:
        key, value = connection.execute("SELECT key,value FROM ori_meta WHERE key LIKE 'aggregate:%'").fetchone()
        generation, sealed = json.loads(value)
        connection.execute('UPDATE ori_meta SET value=? WHERE key=?', (json.dumps([generation, sealed - 1]), key))
    lagging = index.telemetry_rollup(view)
    assert lagging['value'] is None
    assert (lagging['coverage']['status'], lagging['coverage']['reason']) == ('partial', 'aggregate_lag')
