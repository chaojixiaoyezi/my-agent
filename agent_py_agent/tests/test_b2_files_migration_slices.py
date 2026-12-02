# LLM: 按协调器合同驱动 audit / tools 域步骤：续跑、换代、追加追平、让步与无损往返；段按协调器同样的规则独立复核。
# 模块用途: 覆盖存储迁移 audit 与 tools 两个域步骤的无损封存合同。
import base64
import hashlib
import json
import os
import re
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.audit import migration_slices as slices

_DATE = re.compile(r'\d{4}-\d\d(?:-\d\d)?')
_CASES = (
    (slices.advance_audit_archive_slice, ('logs', 'audit', 'audit.jsonl'), 'entry_id', 'timestamp'),
    (slices.advance_tools_archive_slice, ('data', 'telemetry', 'tool_calls.jsonl'), 'call_id', 'started_at'),
)


# 函数用途: 写入跨两个月份的源记录（含一行坏 JSON），返回原始行列表。
def _write_source(path, id_field, time_field, start, count):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for number in range(start, start + count):
        stamp = 1_761_955_200.0 + number * 86400 * 3  # 2025-11-01 起，每行隔 3 天，跨月
        lines.append(json.dumps({id_field: f'id-{number:05d}', time_field: stamp, 'detail': {'n': number, 'text': '中文'}},
                                ensure_ascii=False).encode() + b'\n')
    if start == 0:
        lines.insert(3, b'{not json\n')
    with open(path, 'ab') as handle:
        handle.write(b''.join(lines))
    return lines


# LLM: 与协调器 verify_segment 同口径：路径含日期目录、普通文件、全文 SHA-256、换行数与字节数一致。
# 函数用途: 复核一个段回执并返回其中各行解析结果。
def _verify(owner, segment):
    relative = Path(segment['relative_path'])
    assert any(_DATE.fullmatch(part) for part in relative.parts[:-1])
    path = owner / relative
    assert path.is_file() and not path.is_symlink()
    data = path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == segment['sha256']
    assert len(data) == segment['bytes'] and data.count(b'\n') == segment['rows']
    return [json.loads(line) for line in data.splitlines()]


# 函数用途: 以协调器方式驱动步骤直到完成，返回全部回执与最终状态。
def _drive(step, owner, state, *, max_rows=7, should_yield=lambda: False, limit=200):
    receipts = []
    for _ in range(limit):
        result = step(owner, state=state, max_rows=max_rows, max_bytes=1 << 20,
                      deadline=time.monotonic() + 5, should_yield=should_yield)
        assert result['error'] is None and result['source_highwater'] <= result['snapshot_end']
        if state.get('source_generation') == result['source_generation']:
            assert result['source_highwater'] >= state['source_highwater']
        receipts.append(result)
        state = {'source_generation': result['source_generation'], 'snapshot_end': result['snapshot_end'],
                 'source_highwater': result['source_highwater'],
                 'sealed_segments': [*state.get('sealed_segments', []), *result['new_segments']]}
        if result['complete']:
            return receipts, state
    pytest.fail('archive step did not complete')


# 函数用途: 把段内容还原成原始行字节，并按原偏移排序。
def _restore(owner, segments):
    rows = []
    for segment in segments:
        for item in _verify(owner, segment):
            raw = (base64.b64decode(item['raw_b64']) if item['payload'] is None
                   else json.dumps(item['payload'], ensure_ascii=False).encode())
            rows.append((item['source_offset'], raw + b'\n'))
    return [raw for _, raw in sorted(rows)]


@pytest.mark.parametrize('step,parts,id_field,time_field', _CASES)
def test_lossless_resume_catch_up_and_yield(tmp_path, step, parts, id_field, time_field):
    owner = tmp_path / 'owner'
    source = owner.joinpath(*parts)
    original = _write_source(source, id_field, time_field, 0, 40)
    yields = iter([False, True])
    receipts, state = _drive(step, owner, {}, should_yield=lambda: next(yields, False))
    assert any(item['yielded'] for item in receipts)
    assert len(receipts) > 2  # 预算分片 + 续跑
    # 追加后同代追平：只封新增区间。
    before = state['source_highwater']
    appended = _write_source(source, id_field, time_field, 40, 9)
    more, state = _drive(step, owner, state)
    assert more[0]['source_generation'] == receipts[-1]['source_generation']
    assert min(item['first_offset'] for item in more[0]['new_segments']) == before
    assert _restore(owner, state['sealed_segments']) == original + appended
    assert source.read_bytes() == b''.join(original + appended)  # 热源从未被改写
    periods = {item['period'] for item in state['sealed_segments']}
    assert len(periods) > 1 and all(Path(item['relative_path']).parts[-2] == item['period']
                                    for item in state['sealed_segments'])


@pytest.mark.parametrize('step,parts,id_field,time_field', _CASES)
def test_generation_change_restarts_and_partial_tail_waits(tmp_path, step, parts, id_field, time_field):
    owner = tmp_path / 'owner'
    source = owner.joinpath(*parts)
    _write_source(source, id_field, time_field, 0, 10)
    _, state = _drive(step, owner, {})
    old_generation = state['source_generation']
    replacement = source.with_name('replacement.tmp')
    rows = _write_source(replacement, id_field, time_field, 100, 5)
    with open(replacement, 'ab') as handle:
        handle.write(b'{"partial": ')
    os.replace(replacement, source)
    receipts, fresh = _drive(step, owner, state)
    assert receipts[0]['source_generation'] != old_generation
    assert min(item['first_offset'] for item in receipts[0]['new_segments']) == 0
    new_segments = [item for result in receipts for item in result['new_segments']]
    assert _restore(owner, new_segments) == rows
    assert fresh['snapshot_end'] == len(b''.join(rows)) < source.stat().st_size


def test_absent_source_is_complete_without_segments(tmp_path):
    for step, _, _, _ in _CASES:
        result = step(tmp_path / 'owner', state={}, max_rows=10, max_bytes=1024,
                      deadline=time.monotonic() + 1, should_yield=lambda: False)
        assert result['complete'] and result['new_segments'] == [] and result['source_generation']
