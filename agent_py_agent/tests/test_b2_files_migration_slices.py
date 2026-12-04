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


@pytest.mark.parametrize('step,parts,id_field,time_field', _CASES)
def test_remount_preserves_legacy_segment_namespace(tmp_path, step, parts, id_field, time_field):
    source = tmp_path.joinpath(*parts)
    original = _write_source(source, id_field, time_field, 0, 70)
    _, state = _drive(step, tmp_path, {})
    dev, generation_tail = state['source_generation'].split(':', 1)
    old_generation = f'{int(dev) + 1}:{generation_tail}'
    old_tag = hashlib.sha256(old_generation.encode()).hexdigest()
    new_tag = hashlib.sha256(state['source_generation'].encode()).hexdigest()
    for segment in state['sealed_segments']:
        current = tmp_path / segment['relative_path']
        legacy = current.with_name(current.name.replace(new_tag, old_tag))
        current.rename(legacy)
        segment['relative_path'] = legacy.relative_to(tmp_path).as_posix()
    state['source_generation'] = old_generation
    previous_end = state['source_highwater']
    appends = _write_source(source, id_field, time_field, 70, 14)
    receipts, state = _drive(step, tmp_path, state)
    assert state['source_generation'] == old_generation
    assert receipts[0]['new_segments'][0]['first_offset'] == previous_end
    assert all(old_tag in segment['relative_path'] for segment in state['sealed_segments'])
    assert _restore(tmp_path, state['sealed_segments']) == original + appends


@pytest.mark.parametrize('resume_pending_volume', [False, True])
def test_audit_remount_continues_rotated_volume(tmp_path, resume_pending_volume):
    source = tmp_path.joinpath(*slices._AUDIT_SOURCE)
    first_rows = _write_source(source, 'entry_id', 'timestamp', 0, 75)
    step = slices.advance_audit_archive_slice

    def advance(state, max_rows):
        result = step(tmp_path, state=state, max_rows=max_rows, max_bytes=1 << 20,
                      deadline=time.monotonic() + 5, should_yield=lambda: False)
        assert result['error'] is None
        return result

    before = advance({}, 25)
    info = source.stat()
    volume = source.with_name('audit-rotated.jsonl')
    source.rename(volume)
    more_rows = _write_source(source, 'entry_id', 'timestamp', 75, 50)
    receipt = {'schema': 'audit_rotation.v1', 'volume': volume.name,
               'dev': info.st_dev, 'ino': info.st_ino, 'bytes': info.st_size}
    journal = tmp_path.joinpath(*slices._AUDIT_ROTATIONS)
    journal.write_text(json.dumps(receipt) + '\n')
    prior_segments = list(before['new_segments'])
    if resume_pending_volume:
        before = advance(before, 25)
        prior_segments.extend(before['new_segments'])
        rotation = before['domain_state']['rotation']
        rotation['volumes'][0][1] += 1
        rotation['tail'][0] += 1
    receipt['dev'] += 1
    journal.write_text(json.dumps(receipt) + '\n')
    dev, generation_tail = before['source_generation'].split(':', 1)
    before['source_generation'] = f'{int(dev) + 1}:{generation_tail}'
    after = advance(before, 1_000)
    assert after['complete'] and after['source_generation'] == before['source_generation']
    assert after['new_segments'][0]['first_offset'] == before['source_highwater']
    assert after['domain_state']['rotation']['skipped'] == 0
    assert _restore(tmp_path, prior_segments + after['new_segments']) == first_rows + more_rows


# 函数用途: 生成同一月份、逐行等长的记录行（mark 区分内容，pad 控制总长）。
def _same_month_rows(id_field, time_field, mark, count, pad=10):
    return [json.dumps({id_field: f'{mark}-{n:03d}', time_field: 1_764_547_200.0, 'pad': 'x' * pad}).encode() + b'\n'
            for n in range(count)]


# LLM: 替换后的新代与旧代偏移区间、月份完全相同；旧代已回执的段必须仍按原回执复核通过（协调器按 relative_path 去重）。
@pytest.mark.parametrize('step,parts,id_field,time_field', _CASES)
def test_replaced_source_with_identical_ranges_keeps_old_segments(tmp_path, step, parts, id_field, time_field):
    owner = tmp_path / 'owner'
    source = owner.joinpath(*parts)
    source.parent.mkdir(parents=True)
    old = _same_month_rows(id_field, time_field, 'A', 5)
    source.write_bytes(b''.join(old))
    _, state = _drive(step, owner, {})
    old_segments = list(state['sealed_segments'])
    replacement = source.with_name('replacement.tmp')
    new = _same_month_rows(id_field, time_field, 'B', 5)
    replacement.write_bytes(b''.join(new))
    os.replace(replacement, source)
    receipts, state = _drive(step, owner, state)
    new_segments = [item for result in receipts for item in result['new_segments']]
    assert _restore(owner, old_segments) == old
    assert _restore(owner, new_segments) == new


# LLM: 模拟协调器未记下上一片（崩溃重放）且热源在头部之后被原地改写：同代同区间重放不得覆盖已封段，报冲突且不前进。
@pytest.mark.parametrize('step,parts,id_field,time_field', _CASES)
def test_replay_over_rewritten_range_reports_conflict_without_overwrite(tmp_path, step, parts, id_field, time_field):
    owner = tmp_path / 'owner'
    source = owner.joinpath(*parts)
    source.parent.mkdir(parents=True)
    rows = _same_month_rows(id_field, time_field, 'A', 60, pad=100)
    source.write_bytes(b''.join(rows))
    assert source.stat().st_size > 2 * slices._GENERATION_HEAD_BYTES
    first = step(owner, state={}, max_rows=1000, max_bytes=1 << 20, deadline=time.monotonic() + 5,
                 should_yield=lambda: False)
    assert first['complete'] and len(first['new_segments']) == 1
    data = source.read_bytes()
    position = data.index(b'x', slices._GENERATION_HEAD_BYTES + 100)
    with open(source, 'r+b') as handle:
        handle.seek(position)
        handle.write(b'y')
    replay = step(owner, state={}, max_rows=1000, max_bytes=1 << 20, deadline=time.monotonic() + 5,
                  should_yield=lambda: False)
    assert replay['source_generation'] == first['source_generation']
    assert (replay['error'] or {}).get('code') == 'segment_conflict'
    assert replay['source_highwater'] == 0 and replay['new_segments'] == [] and replay['rows'] == 0
    assert not replay['complete']
    assert _restore(owner, first['new_segments']) == rows
