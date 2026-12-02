# LLM: 用真实 RuntimeRepository、真实索引写者与 tool_outputs 通道验证主索引冷行封存；只把封段/触发门槛缩小以控制夹具体积。
# 模块用途: 覆盖主工具索引有界压缩、行守恒、热行保留、续跑、并发追加、隐式读者透明与封存段按 audit_days 退休。
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.common import tool_output_paths
from agent_py_agent.agent.memory_archive import tool_output_index_segments as segments
from agent_py_agent.agent.memory_archive import tool_output_retention as retention
from agent_py_agent.agent.memory_archive.compact_tool_output_refs import carried_tool_call_records
from agent_py_agent.agent.memory_archive.tool_output_externalizer import _append_index_with_witness
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)

_THRESHOLD = 64 * 1024


# LLM: 夹具：2 个 70 天前结束的 attempt 与 1 个运行中 attempt；行按 1..90 天均匀分布并带约 1 KB 参数。
# 函数用途: 构造真实 owner 布局、权威库与超过（缩小后）压缩门槛的主索引。
@pytest.fixture
def aged(tmp_path, monkeypatch):
    monkeypatch.setattr(segments, 'ARTIFACT_OFFSET_MIN_BYTES', _THRESHOLD)
    home = ensure_my_agent_home(tmp_path / 'home')
    owner = home.owner_home_dir
    owner.mkdir(parents=True, exist_ok=True)
    (owner / 'AGENTS.md').write_text('agents')
    (owner / 'SOUL.md').write_text('soul')
    repo = RuntimeRepository(runtime_db_path(owner))
    now = datetime.now(timezone.utc)
    ended = []
    for i in range(2):
        chain = repo.record_run_creation(owner_id=home.owner_id, run_id=f'run-old-{i}', goal='fixture')
        repo.settle_agent_attempt(agent_run_id=chain['agent_run_id'], attempt_id=chain['attempt_id'],
                                  now=(now - timedelta(days=70)).timestamp())
        ended.append(chain['attempt_id'])
    active = repo.record_run_creation(owner_id=home.owner_id, run_id='run-active', goal='fixture')['attempt_id']
    directory = owner / 'blobs' / 'tool_outputs'
    directory.mkdir(parents=True, exist_ok=True)
    lines = []
    for number in range(600):
        externalized = number % 5 == 0
        name = f'sample-c{number}-{number:012x}.json'
        if externalized and number % 25 == 0:
            (directory / name).write_text('{}')
        row = {'kind': 'tool_output' if externalized else 'tool_call', 'tool': 'sample', 'call_id': f'c{number}',
               'conversation_request_id': f'req-{number}', 'request_id': f'req-{number}', 'run_id': 'run',
               'attempt_id': active if number % 50 == 0 else ended[number % 2], 'turn_id': 't', 'task_id': '',
               'parameters': {'q': 'p' * 900}, 'path': str(directory / name) if externalized else '',
               'created_at': (now - timedelta(days=90 - number % 90)).isoformat()}
        lines.append(json.dumps(row, sort_keys=True) + '\n')
    lines.insert(7, 'not json\n')
    (directory / 'index.jsonl').write_text(''.join(lines))
    return home, now, directory, lines, active


# 函数用途: 构造一次新预算的通道请求。
def _request(home, now, cursor):
    return StorageLaneRequest('tool_outputs', home, now.timestamp(), cursor, StorageLaneBudget(128, None, None),
                              False, False, None, None)


# LLM: 每片重建请求并 JSON 往返游标模拟重启；返回所有回执，休息期回执完成即停。
# 函数用途: 驱动通道直到正文一轮完成且主索引压缩结束。
def _drain(home, now, cursor=None, *, limit=400):
    cursor, receipts = cursor or {}, []
    for _ in range(limit):
        resting = cursor.get('next_pass_at', 0) > now.timestamp()
        receipt = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(_request(home, now, cursor)))
        receipts.append(receipt)
        cursor = json.loads(json.dumps(receipt['cursor']))
        if resting and receipt['complete']:
            return receipts, cursor
    pytest.fail('index compaction did not finish in bounded slices')


# 函数用途: 读取清单登记的全部封存段行。
def _sealed_lines(directory):
    manifest = tool_output_paths.read_tool_output_index_manifest(directory)
    lines = []
    for item in manifest['segments']:
        data = (directory / item['name']).read_bytes()
        assert hashlib.sha256(data).hexdigest() == item['sha256'] and len(data) == item['size_bytes']
        lines.extend(data.decode().splitlines(keepends=True))
    return manifest, lines


def test_lane_seals_cold_rows_and_keeps_hot_rows_in_primary(aged):
    home, now, directory, lines, active = aged
    receipts, _ = _drain(home, now)
    primary = (directory / 'index.jsonl').read_text().splitlines(keepends=True)
    manifest, sealed = _sealed_lines(directory)
    # 行守恒：主索引热行与封存冷行合起来恰是原索引（多重集合），没有丢行或重复。
    assert sorted(primary + sealed) == sorted(lines)
    assert manifest['segments'] and 'pending' not in manifest
    assert len((directory / 'index.jsonl').read_bytes()) < sum(map(len, lines)) // 2
    cutoff = now - timedelta(days=retention.OWNER_TOOL_OUTPUT_RETENTION_DAYS)
    for line in sealed:
        row = json.loads(line)
        assert datetime.fromisoformat(row['created_at']) <= cutoff and row['attempt_id'] != active
        assert not row['path'] or not Path(row['path']).exists()
    # 坏行、近期行、活跃 attempt 行、存活正文行一律留在主索引。
    assert 'not json\n' in primary
    for line in primary:
        if line == 'not json\n':
            continue
        row = json.loads(line)
        assert (datetime.fromisoformat(row['created_at']) >= cutoff or row['attempt_id'] == active
                or (row['path'] and Path(row['path']).exists()))
    # 每片读取量受通道字节预算约束，与历史总量无关。
    assert max(item['bytes'] for item in receipts) <= STORAGE_LANE_SLICE_BYTES
    # 受保护文件与存活正文不被触碰。
    owner = home.owner_home_dir
    assert (owner / 'AGENTS.md').read_text() == 'agents' and (owner / 'SOUL.md').read_text() == 'soul'
    assert len(list(directory.glob('sample-*.json'))) == 24
    assert not list(directory.glob('.index.*.tmp'))


def test_implicit_readers_see_sealed_rows_transparently(aged):
    home, now, directory, lines, _ = aged
    _drain(home, now)
    owner = home.owner_home_dir
    paths = tool_output_paths.tool_output_index_paths_for_lookup(owner)
    assert paths[-1].name == 'index.jsonl' and len(paths) > 1
    # 显式来源（回合标记/自动 Compact 窗口）不展开封存段。
    explicit = tool_output_paths.tool_output_index_paths_for_lookup(owner, index_paths=(directory / 'index.jsonl',))
    assert [path.name for path in explicit] == ['index.jsonl']
    _, sealed = _sealed_lines(directory)
    old = json.loads(sealed[0])
    found = carried_tool_call_records(owner, {'conversation_request_id': old['conversation_request_id']})
    assert [item.get('call_id') for item in found] == [old['call_id']]


def test_compaction_resumes_after_crash_tail_and_concurrent_append(aged):
    home, now, directory, lines, _ = aged
    cursor = {}
    while 'next_pass_at' not in cursor:
        cursor = retention.maintain_owner_tool_outputs_lane(_request(home, now, cursor))['cursor']
    budget = StorageLaneBudget(128, 256 * 1024, None)
    request = StorageLaneRequest('tool_outputs', home, now.timestamp(), cursor, budget, False, False, None, None)
    report = segments.maintain_tool_output_index(request, days=30, audit_days=180, budget=budget)
    assert report['pending']
    manifest = tool_output_paths.read_tool_output_index_manifest(directory)
    assert 0 < manifest['pending']['offset'] < (directory / 'index.jsonl').stat().st_size
    # 模拟崩溃：临时叶多出未登记的尾巴；续跑必须按清单长度截断。
    with open(directory / '.index.compact.tmp', 'ab') as handle:
        handle.write(b'{"garbage": true}\n')
    extra = {'kind': 'tool_call', 'tool': 'sample', 'call_id': 'late', 'conversation_request_id': 'req-late', 'request_id': 'req-late',
             'attempt_id': 'a-late', 'path': '', 'created_at': now.isoformat()}
    _append_index_with_witness(directory / 'index.jsonl', extra)
    _drain(home, now, cursor)
    primary = (directory / 'index.jsonl').read_text().splitlines(keepends=True)
    _, sealed = _sealed_lines(directory)
    assert '"garbage"' not in ''.join(primary)
    assert sorted(primary + sealed) == sorted([*lines, json.dumps(extra, ensure_ascii=False, sort_keys=True) + '\n'])
    assert json.loads(primary[-1])['call_id'] == 'late'


def test_sealed_segments_retire_by_audit_days_only(aged):
    home, now, directory, lines, _ = aged
    _drain(home, now)
    manifest, _ = _sealed_lines(directory)
    names = [item['name'] for item in manifest['segments']]
    later = now + timedelta(days=400)
    request = StorageLaneRequest('tool_outputs', home, later.timestamp(), {'next_pass_at': later.timestamp() + 1},
                                 StorageLaneBudget(128, None, None), False, False, None, None)
    receipt = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert receipt['deleted_items'] == len(names) and receipt['freed_bytes'] > 0
    current = [item['name'] for item in tool_output_paths.read_tool_output_index_manifest(directory)['segments']]
    assert not set(names) & set(current)
    assert not any((directory / name).exists() for name in names)
    owner = home.owner_home_dir
    assert (owner / 'AGENTS.md').exists() and (owner / 'SOUL.md').exists()
    assert len(list(directory.glob('sample-*.json'))) == 24 and (directory / 'index.jsonl').exists()


def test_one_short_write_keeps_every_row(aged, monkeypatch):
    home, now, directory, lines, _ = aged
    real_write, state = os.write, {'short': 0}

    # LLM: 只让第一次大块写短 1000 字节并如实返回短计数，之后透传；模拟内核短写而不伪造失败。
    # 函数用途: 注入一次真实语义的短写。
    def short_write(descriptor, data):
        if not state['short'] and len(data) > 4096:
            state['short'] = len(data) - 1000
            return real_write(descriptor, bytes(data[:state['short']]))
        return real_write(descriptor, data)

    monkeypatch.setattr(os, 'write', short_write)
    _drain(home, now)
    monkeypatch.setattr(os, 'write', real_write)
    assert state['short']
    primary = (directory / 'index.jsonl').read_text().splitlines(keepends=True)
    _, sealed = _sealed_lines(directory)
    assert '\x00' not in ''.join(primary)
    assert sorted(primary + sealed) == sorted(lines)


def test_audit_days_zero_disables_segment_retirement(aged):
    home, now, directory, _, _ = aged
    _drain(home, now)
    names = [item['name'] for item in _sealed_lines(directory)[0]['segments']]
    Path(home.owner_retention_json).parent.mkdir(parents=True, exist_ok=True)
    Path(home.owner_retention_json).write_text(json.dumps({'audit_days': 0}))
    later = now + timedelta(days=400)
    request = StorageLaneRequest('tool_outputs', home, later.timestamp(), {'next_pass_at': later.timestamp() + 1},
                                 StorageLaneBudget(128, None, None), False, False, None, None)
    receipt = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert not receipt.get('deleted_items')
    current = [item['name'] for item in _sealed_lines(directory)[0]['segments']]
    assert set(names) <= set(current)
    assert all((directory / name).exists() for name in names)


def test_quiet_index_seals_rows_once_they_age_without_repeated_passes(aged):
    home, now, directory, lines, _ = aged
    _, cursor = _drain(home, now)
    first = (directory / 'index.jsonl').read_text().splitlines(keepends=True)
    manifest = tool_output_paths.read_tool_output_index_manifest(directory)
    assert min(int(key) for key in manifest['due_bytes']) <= (now + timedelta(days=2)).timestamp()
    later = now + timedelta(days=40)
    _, cursor = _drain(home, later, cursor)
    second = (directory / 'index.jsonl').read_text().splitlines(keepends=True)
    _, sealed = _sealed_lines(directory)
    assert len(second) < len(first) // 2
    assert sorted(second + sealed) == sorted(lines)
    # 剩余热行都受保护或仍未到期：同一时刻再跑不再触发整轮读取。
    receipts, _ = _drain(home, later, cursor)
    assert len(receipts) == 1 and receipts[0]['bytes'] == 0


def test_rows_of_active_attempt_seal_after_later_settlement_without_appends(aged):
    home, now, directory, _, active = aged
    owner = home.owner_home_dir
    rows = [json.dumps({'kind': 'tool_call', 'tool': 'sample', 'call_id': f'a{number}', 'attempt_id': active,
                        'conversation_request_id': f'req-a{number}', 'parameters': {'q': 'p' * 900}, 'path': '',
                        'created_at': (now - timedelta(days=60 + number % 20)).isoformat()}, sort_keys=True) + '\n'
            for number in range(600)]
    (directory / 'index.jsonl').write_text(''.join(rows))
    _, cursor = _drain(home, now)
    assert tool_output_paths.read_tool_output_index_manifest(directory)['segments'] == []
    # 扫描时 attempt 仍活跃：行被保留；一天后经正常入口结束 attempt，此后没有任何新追加。
    with sqlite3.connect(runtime_db_path(owner)) as conn:
        agent_run_id = conn.execute('SELECT agent_run_id FROM agent_attempts WHERE attempt_id=?', (active,)).fetchone()[0]
    RuntimeRepository(runtime_db_path(owner)).settle_agent_attempt(
        agent_run_id=agent_run_id, attempt_id=active, now=(now + timedelta(days=1)).timestamp())
    _, cursor = _drain(home, now + timedelta(days=20), cursor)
    assert tool_output_paths.read_tool_output_index_manifest(directory)['segments'] == []
    _drain(home, now + timedelta(days=45), cursor)
    _, sealed = _sealed_lines(directory)
    assert sorted(sealed) == sorted(rows) and (directory / 'index.jsonl').read_text() == ''


def test_concurrent_writer_rows_survive_compaction(aged):
    import threading

    home, now, directory, lines, _ = aged
    appended, stop = [], threading.Event()

    # LLM: 真实写者在另一线程持原索引锁追加；与通道压缩/换名并发，验证换名在同一锁内补尾不丢行。
    # 函数用途: 持续追加新行直到压缩结束。
    def writer():
        number = 0
        while not stop.is_set() and number < 400:
            row = {'kind': 'tool_call', 'tool': 'sample', 'call_id': f'w{number}', 'attempt_id': 'a-live',
                   'conversation_request_id': f'req-w{number}', 'path': '', 'created_at': now.isoformat()}
            _append_index_with_witness(directory / 'index.jsonl', row)
            appended.append(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n')
            number += 1

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        _drain(home, now)
    finally:
        stop.set()
        thread.join(10)
    _drain(home, now, {'next_pass_at': now.timestamp() + 1})
    primary = (directory / 'index.jsonl').read_text().splitlines(keepends=True)
    _, sealed = _sealed_lines(directory)
    assert appended and sorted(primary + sealed) == sorted([*lines, *appended])
