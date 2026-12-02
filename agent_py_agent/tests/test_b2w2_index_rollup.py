# LLM: 遥测来源与分片都在 pytest 临时 owner 下。精确参照有两种：测试从写入的 JSONL 独立计算（nearest-rank 秩、fsum 均值），
#   以及撤销聚合水位后同一 view 回退的原逐行窗口查询。调用数、成功数、错误码、最近调用、最大值与均值逐值相等；
#   p50/p95 与精确值的相对误差不超过 1%，且逐工具标记 percentiles_approximate。
# 模块用途: 验证遥测工具统计由持久化按日对数分桶聚合得出：32k+ 样本完成且分位在 1% 内、与原查询除分位外逐值相等、
#   窗口边缘与 view 之后新发布行补算、聚合滞后显式 partial、每日桶数受桶号范围限制、统计读取量不随样本数增长、旧版分片不阻塞。
from __future__ import annotations

import json
import math
import random
import sqlite3
from contextlib import contextmanager

from agent_py_agent.agent.local_storage import owner_read_index as ori
from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
from agent_py_agent.agent.observability.telemetry_ledger import ToolCallRecord, ToolTelemetryLedger

PARTS = ('data', 'telemetry', 'tool_calls.jsonl')
DAY = 86400
T0 = 1_700_000_000.0
PERCENTILES = ('p50_duration_ms', 'p95_duration_ms')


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


# 函数用途: 按给定耗时序列写入同一 owner 的记录（工具与距首个 UTC 整日起点的秒数由调用方给出）。
def _write_durations(home, durations, *, tool=lambda n: 'tool_0', offset=float):
    start = (T0 // DAY + 1) * DAY
    path = home.joinpath(*PARTS)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as handle:
        for n, duration in enumerate(durations):
            started = start + offset(n)
            handle.write(json.dumps(ToolCallRecord(
                call_id=f'call-{n:07d}', tool_name=tool(n), owner_id='owner-a', started_at=started,
                ended_at=started + 1.0, duration_ms=duration, status='ok', args_summary={},
            ).to_dict(), separators=(',', ':')) + '\n')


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
    return home / 'cache' / 'owner_read_index' / (OwnerReadIndex(home)._source_id('telemetry', PARTS) + '.v2.sqlite3')


# LLM: 参照只读来源 JSONL，不经投影或聚合代码；until 为闭区间，与统计过滤口径一致。
# 函数用途: 由来源独立计算每个工具的精确统计（nearest-rank 分位、fsum 均值、最大值、计数、错误码、最近调用）。
def _exact(home, *, since=None, until=None, owner=None):
    tools = {}
    for line in home.joinpath(*PARTS).read_text().splitlines():
        row = json.loads(line)
        if ((since is None or row['started_at'] >= since) and (until is None or row['started_at'] <= until)
                and (owner is None or row['owner_id'] == owner)):
            tools.setdefault(row['tool_name'], []).append(row)
    result = {}
    for name, rows in tools.items():
        durations = sorted(float(row['duration_ms']) for row in rows)
        count = len(durations)
        codes = {}
        for row in rows:
            if row['error_code']:
                codes[row['error_code']] = codes.get(row['error_code'], 0) + 1
        result[name] = {
            'calls': count, 'succeeded': sum(row['status'] == 'ok' for row in rows),
            'p50_duration_ms': durations[(count + 1) // 2 - 1], 'p95_duration_ms': durations[(95 * count + 99) // 100 - 1],
            'max_duration_ms': durations[-1], 'avg_duration_ms': math.fsum(durations) / count,
            'last_called_at': max(row['started_at'] for row in rows), 'error_codes': codes,
        }
    return result


# 函数用途: 断言分位与精确值的相对误差不超过 1%（另留浮点舍入余量）。
def _assert_percentiles_close(got, expected, label):
    for key in PERCENTILES:
        assert abs(got[key] - expected[key]) <= 0.01 * (1 + 1e-9) * expected[key], (label, key, got[key], expected[key])


# 函数用途: 断言聚合统计相对独立精确参照：分位在 1% 内并标记近似，其余字段逐值相等。
def _assert_matches_exact(tools, exact):
    assert tools.keys() == exact.keys()
    for name, expected in exact.items():
        assert tools[name]['percentiles_approximate'] is True
        _assert_percentiles_close(tools[name], expected, name)
        assert {key: tools[name][key] for key in expected if key not in PERCENTILES} == {
            key: value for key, value in expected.items() if key not in PERCENTILES}


# 函数用途: 断言聚合结果与原逐行查询参照除分位外逐值相等，分位在 1% 内且只有聚合侧标记近似。
def _assert_matches_reference(got, expected):
    assert got['coverage']['status'] == expected['coverage']['status'] == 'complete'
    assert got['value']['total_calls'] == expected['value']['total_calls']
    assert got['value']['tools'].keys() == expected['value']['tools'].keys()
    skipped = (*PERCENTILES, 'percentiles_approximate')
    for name, tool in got['value']['tools'].items():
        reference = expected['value']['tools'][name]
        assert (tool['percentiles_approximate'], reference['percentiles_approximate']) == (True, False)
        _assert_percentiles_close(tool, reference, name)
        assert ({key: value for key, value in tool.items() if key not in skipped}
                == {key: value for key, value in reference.items() if key not in skipped})


# LLM: 撤销聚合水位后同一 view 走原逐行窗口查询（中等规模内可完成），作为第二参照。
# 函数用途: 计算原查询参照结果。
def _reference(home, index, view, filters_list):
    with sqlite3.connect(_shard(home)) as connection:
        connection.execute("DELETE FROM ori_meta WHERE key LIKE 'aggregate:%'")
    return [index.telemetry_rollup(view, filters=filters) for filters in filters_list]


# LLM: 换下连接预算处理器只为计数（SQLite 按语句计步，粒度 1 才能数到小语句），读路径与 SQL 不变。
# 函数用途: 返回一次遥测统计的结果与读连接 VM 指令数。
def _rollup_steps(monkeypatch, index, view):
    steps = [0]
    original = OwnerReadIndex._database

    @contextmanager
    def counted(self, **kwargs):
        with original(self, **kwargs) as connection:
            if not kwargs.get('write'):
                def handler():
                    steps[0] += 1
                    return 0
                connection.set_progress_handler(handler, 1)
            yield connection

    monkeypatch.setattr(OwnerReadIndex, '_database', counted)
    try:
        result = index.telemetry_rollup(view)
    finally:
        monkeypatch.setattr(OwnerReadIndex, '_database', original)
    return result, steps[0]


# LLM: 基线逐值窗口函数查询对 32k 样本需约 627 万 VM 步，超出 200 万连接预算报告 partial/sqlite_budget。
# 函数用途: 32k+ 样本统计完整返回、标记近似且分位在精确值 1% 内。
def test_rollup_on_32k_samples_completes_without_sqlite_budget(tmp_path):
    _write(tmp_path, 32_053, spacing=30)
    ledger = ToolTelemetryLedger(tmp_path)
    view = _complete(ledger._read_index)
    report = ledger.aggregate_tool_stats_report(view=view)
    assert (report['coverage']['status'], report['coverage']['reason']) == ('complete', 'covered')
    assert report['value']['total_calls'] == 32_053 and len(report['value']['tools']) == 11
    _assert_matches_exact(report['value']['tools'], _exact(tmp_path))


# LLM: 含无 LF 尾行、两个 owner、错误码与两端不完整日；除分位外与原查询逐值相等（含均值），分位在 1% 内。
# 函数用途: 中等规模卷上聚合统计与原逐行窗口查询一致。
def test_rollup_matches_the_row_query_reference_on_a_mid_size_volume(tmp_path):
    _write(tmp_path, 6_000, spacing=61.7, tail_without_lf=True)
    index = OwnerReadIndex(tmp_path)
    view = _complete(index)
    filters_list = [None, {'owner_id': 'owner-a'}, {'since': T0 + 0.6 * DAY, 'until': T0 + 2.3 * DAY},
                    {'since': T0 + DAY - T0 % DAY, 'until': T0 + 3 * DAY - T0 % DAY, 'owner_id': 'owner-b'}]
    merged = [index.telemetry_rollup(view, filters=filters) for filters in filters_list]
    reference = _reference(tmp_path, index, view, filters_list)
    for got, expected in zip(merged, reference):
        _assert_matches_reference(got, expected)
    assert merged[0]['value']['total_calls'] == 6_000


# LLM: view 捕获后又发布了新行（含已有最后一日与新一日），聚合已领先 view；该日改由可见行补算并同样分桶。
# 函数用途: 窗口边缘不完整日与 view 之后新发布行均与参照一致。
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
        _assert_matches_reference(got, expected)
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


# LLM: 同一 owner/工具/UTC 日 12,003 个样本：近唯一 0.5–500 ms，外加零耗时、低于下限与高于上限各一；
#   持久化桶数受桶号范围限制（约 350 个），与样本数无关；零桶与两端夹取生效，分位在 1% 内、最大值精确。
# 函数用途: 每个 owner/工具/日的桶数有界。
def test_bucket_count_per_day_is_bounded_by_the_bucket_range(tmp_path):
    rng = random.Random(5)
    durations = [round(math.exp(rng.uniform(math.log(0.5), math.log(500))), 3) for _ in range(12_000)]
    _write_durations(tmp_path, [*durations, 0.0, 1e-6, 5e9])
    index = OwnerReadIndex(tmp_path)
    view = _complete(index)
    with sqlite3.connect(_shard(tmp_path)) as connection:
        rows = connection.execute('SELECT calls,buckets FROM ori_telemetry_agg_days').fetchall()
    assert len(rows) == 1 and rows[0][0] == 12_003
    pairs = json.loads(rows[0][1])
    span = ori._duration_bucket(500) - ori._duration_bucket(0.5) + 1
    assert len(pairs) <= span + 3 <= ori._DURATION_BUCKET_HIGH - ori._DURATION_BUCKET_LOW + 2
    assert sum(amount for _bucket, amount in pairs) == 12_003
    keys = {bucket for bucket, _amount in pairs}
    assert {ori._DURATION_ZERO_BUCKET, ori._DURATION_BUCKET_LOW, ori._DURATION_BUCKET_HIGH} <= keys
    result = index.telemetry_rollup(view)
    assert result['coverage']['status'] == 'complete'
    _assert_matches_exact(result['value']['tools'], _exact(tmp_path))
    assert result['value']['tools']['tool_0']['max_duration_ms'] == 5e9


# LLM: 两个卷同为 2 工具 × 3 日 = 6 个 owner×工具×日行、各 18,000 样本：近唯一耗时与全同耗时；统计读取量只随行数增长
#   （实测两者均约 290 条 VM 指令）。a647066 的逐值频次表每个不同耗时一条，近唯一卷需十万条量级。
# 函数用途: 统计工作量以按日行数为界，全落一个桶的聚集分布不比分散分布更贵。
def test_rollup_work_is_bounded_by_day_rows_not_samples(tmp_path, monkeypatch):
    steps, results = {}, {}
    for shape in ('spread', 'clustered'):
        rng = random.Random(3)
        durations = [42.0 if shape == 'clustered' else round(rng.lognormvariate(5, 1.2), 3) for _ in range(18_000)]
        _write_durations(tmp_path / shape, durations, tool=lambda n: f'tool_{n % 2}',
                         offset=lambda n: n // 6_000 * DAY + n % 6_000 * 10.0)
        index = OwnerReadIndex(tmp_path / shape)
        results[shape], steps[shape] = _rollup_steps(monkeypatch, index, _complete(index))
    rows = 2 * 3
    assert steps['spread'] <= 1_000 + 100 * rows
    assert steps['clustered'] <= steps['spread']
    for shape, result in results.items():
        assert result['coverage']['status'] == 'complete' and result['value']['total_calls'] == 18_000
        _assert_matches_exact(result['value']['tools'], _exact(tmp_path / shape))


# LLM: 预置 d2ab3ae 形态的 v1 遥测分片（逐值频次表 schema）；本版不读不转换，建 v2 分片时删除旧文件并按原分轮重建，
#   forget 同时删除两版文件。
# 函数用途: 旧版分片不阻塞推进与统计，且被清理。
def test_old_frequency_table_shard_is_dropped_and_rebuilt(tmp_path):
    _write(tmp_path, 2_000, spacing=97.3)
    index = OwnerReadIndex(tmp_path)
    directory = tmp_path / 'cache' / 'owner_read_index'
    directory.parent.mkdir(mode=0o700)
    directory.mkdir(mode=0o700)
    stale = directory / (index._source_id('telemetry', PARTS) + '.v1.sqlite3')

    # 函数用途: 写一个旧版逐值频次表 schema 的分片文件（0600）。
    def plant():
        with sqlite3.connect(stale) as connection:
            connection.executescript(
                "CREATE TABLE ori_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "INSERT INTO ori_meta VALUES ('schema','owner_read_index.shard.v1');"
                "CREATE TABLE ori_telemetry_agg_durations (tool_name TEXT NOT NULL, duration_ms REAL NOT NULL, "
                "day INTEGER NOT NULL, owner_id TEXT NOT NULL, amount INTEGER NOT NULL, "
                "PRIMARY KEY (tool_name, duration_ms, day, owner_id)) WITHOUT ROWID;"
                "INSERT INTO ori_telemetry_agg_durations VALUES ('tool_0', 1.0, 19676, 'owner-a', 3);"
            )
        stale.chmod(0o600)

    plant()
    view = _complete(index)
    assert not stale.exists() and _shard(tmp_path).is_file()
    result = index.telemetry_rollup(view)
    assert result['coverage']['status'] == 'complete'
    _assert_matches_exact(result['value']['tools'], _exact(tmp_path))
    plant()
    assert index.forget('telemetry', PARTS) is True
    assert not stale.exists() and not _shard(tmp_path).exists()
