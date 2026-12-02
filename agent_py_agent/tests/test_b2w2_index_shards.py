# LLM: 来源与派生库都在 pytest 临时 owner 下，使用真实 JSONL、SQLite 文件与 OwnerReadIndex 推进；不把分片当写权威。
# 模块用途: 验证 owner 读索引按来源分片：大旧卷不挤占其它领域且可完整查询、分片容量随来源派生并强制、forget 删除分片、换代整片重置。
from __future__ import annotations

import json
import os
from contextlib import nullcontext

from agent_py_agent.agent.local_storage import owner_read_index as ori
from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
from agent_py_agent.agent.observability.telemetry_ledger import ToolCallRecord

TELEMETRY = ('data', 'telemetry', 'tool_calls.jsonl')
AUDIT = ('data', 'audit_probe', 'audit.jsonl')


# LLM: 与 wave-1 探针同形（约 1.3 KB/行、37 个工具），投影约为来源 2.3 倍。
# 函数用途: 生成一条遥测 JSONL 物理行。
def _telemetry_line(n):
    row = ToolCallRecord(
        call_id=f'call-{n:08d}', tool_name=f'tool_{n % 37}', task_id=f'task-{n % 500}', run_id=f'run-{n // 20}',
        started_at=1_700_000_000.0 + n * 30, ended_at=1_700_000_000.0 + n * 30 + (n % 997) / 100,
        duration_ms=float((n % 997) * 10), status='ok' if n % 9 else 'error',
        error_code='' if n % 9 else 'E_SAMPLE', args_summary={'q': 'x' * 900}, output_bytes=n % 5000,
    ).to_dict()
    return (json.dumps(row, separators=(',', ':')) + '\n').encode()


# 函数用途: 写入不少于给定字节数的遥测旧卷，返回行数。
def _write_telemetry(home, minimum_bytes, parts=TELEMETRY):
    path = home.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines, size = [], 0
    while size < minimum_bytes:
        lines.append(_telemetry_line(len(lines)))
        size += len(lines[-1])
    path.write_bytes(b''.join(lines))
    return len(lines)


# 函数用途: 写入另一领域（审计）的有效来源。
def _write_audit(home, count):
    path = home.joinpath(*AUDIT)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps({
        'entry_id': f'e{i}', 'timestamp': 1_700_000_000.0 + i, 'action': 'login', 'user_id': 'u1',
        'channel': 'cli', 'target_type': 't', 'target_id': 'x', 'status': 'ok', 'details': {'note': 'y' * 900},
    }) + '\n' for i in range(count)))


# 函数用途: 返回某来源的分片文件路径。
def _shard(home, domain, parts):
    return home / 'cache' / 'owner_read_index' / (OwnerReadIndex(home)._source_id(domain, parts) + '.v2.sqlite3')


# LLM: 每次推进只受原单连接预算约束；以真实字节进展判停，不靠墙钟。
# 函数用途: 推进到非 partial 或不再前进为止。
def _advance_until_settled(index, domain, parts, calls=40):
    view = index.advance(domain, parts)
    for _ in range(calls):
        if view['status'] != 'partial':
            break
        before = view['through']
        view = index.advance(domain, parts)
        if view['through'] == before and view['status'] == 'partial':
            view = index.advance(domain, parts)
    return view


# LLM: 基线上 64 MiB 旧卷约 57.6 MB 处把共享 128 MiB 库写满（SQLITE_FULL），随后审计推进也失败。
# 函数用途: 60+ MB 旧遥测卷完整投影且可查询，同 owner 另一领域推进不受影响。
def test_large_legacy_volume_completes_and_does_not_block_another_domain(tmp_path):
    rows = _write_telemetry(tmp_path, 62 * 1024 * 1024)
    size = tmp_path.joinpath(*TELEMETRY).stat().st_size
    _write_audit(tmp_path, 3000)
    index = OwnerReadIndex(tmp_path)
    view = _advance_until_settled(index, 'telemetry', TELEMETRY)
    assert (view['status'], view['reason'], view['through']) == ('complete', 'covered', size)
    page = index.query(view, limit=1, descending=True)
    assert page['coverage']['status'] == 'complete' and page['total_count'] == rows
    assert page['rows'][0]['call_id'] == f'call-{rows - 1:08d}'
    other = index.advance('audit', AUDIT)
    assert (other['status'], other['reason']) == ('complete', 'covered')
    assert index.query(other, limit=1)['total_count'] == 3000


# LLM: 容量 = 原 owner 上限 + 来源字节 x (原库上限 / 单次读取上限)；缩小底数后满分片只让本来源失败。
# 函数用途: 分片上限按来源派生、落到 max_page_count 并被强制执行，且只影响本来源。
def test_shard_cap_derives_from_source_and_is_enforced_per_shard(tmp_path, monkeypatch):
    index = OwnerReadIndex(tmp_path)
    sid = index._source_id('telemetry', TELEMETRY)
    ratio = ori._OWNER_INDEX_MAX_DB_BYTES // ori._OWNER_INDEX_MAX_READ_BYTES
    assert index._target(sid, 10_000_000)[2] == ori._OWNER_INDEX_MAX_DB_BYTES + 10_000_000 * ratio
    assert index._target(sid, None)[2] == ori._OWNER_INDEX_MAX_DB_BYTES
    floor = 256 * 1024
    monkeypatch.setattr(ori, '_OWNER_INDEX_MAX_DB_BYTES', floor)
    _write_telemetry(tmp_path, 2 * 1024 * 1024)
    _write_audit(tmp_path, 20)
    view = _advance_until_settled(index, 'telemetry', TELEMETRY)
    assert (view['status'], view['reason']) == ('unavailable', 'sqlite_error')
    shard = _shard(tmp_path, 'telemetry', TELEMETRY)
    assert shard.stat().st_size <= floor
    other = index.advance('audit', AUDIT)
    assert (other['status'], other['reason']) == ('complete', 'covered')
    assert _shard(tmp_path, 'audit', AUDIT).stat().st_size <= floor


# 函数用途: forget 删除来源分片文件，重复 forget 为 False。
def test_forget_removes_the_source_shard(tmp_path):
    _write_telemetry(tmp_path, 64 * 1024)
    index = OwnerReadIndex(tmp_path)
    assert index.advance('telemetry', TELEMETRY)['status'] == 'complete'
    shard = _shard(tmp_path, 'telemetry', TELEMETRY)
    assert shard.is_file()
    assert index.forget('telemetry', TELEMETRY) is True
    assert not shard.exists()
    assert index.forget('telemetry', TELEMETRY) is False


# LLM: 旧单体活动卷封口后新活动卷很小：旧分片超出新来源容量，写者整片重置后从零发布，不卡在 cache_size_limit。
# 函数用途: 来源轮换后超额旧分片被重置，新卷完整可查。
def test_rotated_volume_resets_oversized_shard(tmp_path, monkeypatch):
    _write_telemetry(tmp_path, 512 * 1024)
    index = OwnerReadIndex(tmp_path)
    assert _advance_until_settled(index, 'telemetry', TELEMETRY)['status'] == 'complete'
    shard = _shard(tmp_path, 'telemetry', TELEMETRY)
    before = shard.stat()
    floor = 256 * 1024
    assert before.st_size > floor
    monkeypatch.setattr(ori, '_OWNER_INDEX_MAX_DB_BYTES', floor)
    path = tmp_path.joinpath(*TELEMETRY)
    path.rename(path.with_name('tool_calls.0000000000000000001.jsonl'))
    path.write_bytes(_telemetry_line(0))
    # POSIX 下在重置窗口保有一个只读 FD，防止 ext4 在 unlink 后立刻把同一 inode 分给新建分片。
    with (shard.open('rb') if os.name != 'nt' else nullcontext()):
        view = index.advance('telemetry', TELEMETRY)
    assert (view['status'], view['through']) == ('complete', path.stat().st_size)
    after = shard.stat()
    assert after.st_ino != before.st_ino and after.st_size <= floor
    assert index.query(view)['total_count'] == 1
