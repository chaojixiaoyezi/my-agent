# LLM: 复现并验证 Wave 2 Round 3 P1-02（换名前冷覆盖校验与可恢复义务）与 P1-03（策略与规范 pin 保护所有封存段退休路径）。
#   全部夹具使用真实 RuntimeRepository、真实 MemoryRetentionPolicy、真实 current_retention_pins/ReferencePinSnapshot
#   与真实 tool_outputs 通道；包含 >=100 MiB 生产门槛夹具及锁作用域/切片工作量实测。
# 模块用途: 回归保护主工具索引封存发布完整性与封存段退休策略/引用安全门。
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.common.tool_output_paths import (
    read_tool_output_index_manifest,
    tool_output_index_paths_for_lookup,
)
from agent_py_agent.agent.memory_archive import tool_output_index_segments as segments
from agent_py_agent.agent.memory_archive import tool_output_retention as retention
from agent_py_agent.agent.memory_archive.compact_tool_output_refs import carried_tool_call_records
from agent_py_agent.agent.memory_archive.tool_output_externalizer import _append_index_with_witness
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.reference_pins import ReferencePinScanPending
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
    StorageLaneBudget,
    StorageLaneRequest,
    owner_conversation_roots,
    validate_lane_receipt,
)

_SMALL_THRESHOLD = 64 * 1024


# 函数用途: 构造真实 settled attempt 与 task_id，返回 (home, repo, now, chain, task_id)。
def _init_owner_with_settled_task(tmp_path: Path, *, run_id: str = 'run-1', age_days: int = 70):
    home = ensure_my_agent_home(tmp_path / 'home')
    owner = home.owner_home_dir
    repo = RuntimeRepository(runtime_db_path(owner))
    now = datetime.now(timezone.utc)
    chain = repo.record_run_creation(owner_id=home.owner_id, run_id=run_id, goal='w2r3 archive safety')
    repo.settle_agent_attempt(
        agent_run_id=chain['agent_run_id'],
        attempt_id=chain['attempt_id'],
        now=(now - timedelta(days=age_days)).timestamp(),
    )
    with sqlite3.connect(runtime_db_path(owner)) as conn:
        task_id = conn.execute(
            'SELECT tr.task_id FROM task_runs tr JOIN agent_runs ar USING(task_run_id) WHERE ar.agent_run_id=?',
            (chain['agent_run_id'],),
        ).fetchone()[0]
    return home, repo, now, chain, task_id


# 函数用途: 写入批量冷行到 owner index.jsonl，返回 (directory, source_path, source_bytes, lines)。
def _write_cold_index(
    owner: Path,
    now: datetime,
    *,
    attempt_id: str,
    count: int,
    payload_len: int,
    task_id: str | None = None,
    age_days: int = 60,
    prefix: str = 'call',
) -> tuple[Path, Path, int, list[str]]:
    directory = owner / 'blobs' / 'tool_outputs'
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / 'index.jsonl'
    pad = 'x' * payload_len
    created_iso = (now - timedelta(days=age_days)).isoformat()
    lines: list[str] = []
    with source.open('w', encoding='utf-8') as handle:
        for i in range(count):
            row = {
                'kind': 'tool_call',
                'tool': 'sample',
                'call_id': f'{prefix}-{i}',
                'conversation_request_id': f'request-{i}',
                'request_id': f'request-{i}',
                'attempt_id': attempt_id,
                'path': '',
                'parameters': {'q': pad},
                'created_at': created_iso,
            }
            if task_id is not None:
                row['task_id'] = task_id
            line = json.dumps(row, sort_keys=True) + '\n'
            lines.append(line)
            handle.write(line)
    return directory, source, source.stat().st_size, lines


# 函数用途: 统计主索引和全部已登记封存段（以及在途待合入段）的物理行集合。
def _all_live_rows(directory: Path) -> list[str]:
    rows: list[str] = []
    primary = directory / 'index.jsonl'
    if primary.exists():
        rows.extend(primary.read_text(encoding='utf-8').splitlines(keepends=True))
    manifest = read_tool_output_index_manifest(directory) or {}
    pending = manifest.get('pending')
    if pending:
        # 仅在主索引已替换（不再是 pending['src']）时读取 pending['segments']，与读者规则一致。
        try:
            info = os.lstat(primary)
            use_pending = [info.st_dev, info.st_ino] != pending['src']
        except OSError:
            use_pending = True
        if use_pending:
            for seg in pending.get('segments') or []:
                path = directory / seg['name']
                if path.exists():
                    rows.extend(path.read_text(encoding='utf-8').splitlines(keepends=True))
    for seg in manifest.get('segments') or []:
        path = directory / seg['name']
        if path.exists():
            rows.extend(path.read_text(encoding='utf-8').splitlines(keepends=True))
    return rows


# 函数用途: 用真实通道请求推进 index 压缩/校验到结束（无 pending）。
def _run_index_slices(home, now: datetime, *, days: int = 30, audit_days: int = 180,
                      max_entries: int = STORAGE_LANE_SLICE_ENTRIES,
                      max_bytes: int = STORAGE_LANE_SLICE_BYTES,
                      slice_ms: float = STORAGE_LANE_SLICE_MS,
                      limit: int = 1200) -> list[dict]:
    reports = []
    for _ in range(limit):
        budget = StorageLaneBudget(max_entries, max_bytes, time.monotonic() + slice_ms / 1000.0)
        request = StorageLaneRequest('tool_outputs', home, now.timestamp(), {}, budget, False, False, None, None)
        report = segments.maintain_tool_output_index(request, days=days, audit_days=audit_days, budget=budget)
        reports.append(report)
        manifest = read_tool_output_index_manifest(home.owner_home_dir / 'blobs' / 'tool_outputs') or {}
        if not report['pending'] and not manifest.get('pending'):
            return reports
    pytest.fail(f'index maintenance did not converge within {limit} slices: last={reports[-1]}')


# ---------------------------------------------------------------------------
# P1-02 (IC-R2-COVERAGE): 换名前冷覆盖校验、故障拦截、恢复与并发/锁作用域测试
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('fault_kind', ['missing', 'truncated', 'replaced'])
def test_p1_02_large_fixture_pending_segment_fault_preserves_rows_and_rebuilds(tmp_path: Path, fault_kind: str):
    """移植 probe_tool_segment_availability 场景（>=100 MiB）：单段缺失/截短/同长篡改必须拦截换名、报错并可从完好主索引重建收敛。"""
    home, _, now, chain, _ = _init_owner_with_settled_task(tmp_path)
    owner = home.owner_home_dir
    count = 14_000
    directory, source, source_bytes, _ = _write_cold_index(
        owner, now, attempt_id=chain['attempt_id'], count=count, payload_len=8192,
    )
    assert source_bytes >= 100 << 20
    assert len(carried_tool_call_records(owner, {'conversation_request_id': 'request-0'})) == 1

    fault_injected = False
    reports: list[dict] = []
    target_path: Path | None = None
    for _ in range(2000):
        budget = StorageLaneBudget(STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_BYTES, time.monotonic() + 0.025)
        request = StorageLaneRequest('tool_outputs', home, now.timestamp(), {}, budget, False, False, None, None)
        report = segments.maintain_tool_output_index(request, days=30, audit_days=180, budget=budget)
        reports.append(report)
        manifest = read_tool_output_index_manifest(directory) or {}
        pending = manifest.get('pending')
        if not fault_injected and pending and pending['segments'] and pending['offset'] < source_bytes:
            first = pending['segments'][0]
            target_path = directory / first['name']
            if fault_kind == 'missing':
                target_path.unlink()
            elif fault_kind == 'truncated':
                with target_path.open('r+b') as handle:
                    handle.truncate(max(1, first['size_bytes'] // 2))
            else:
                # 同长度改写并回写原 mtime，验证仅靠文件大小/mtime 无法蒙混。
                st = target_path.stat()
                payload = bytearray(target_path.read_bytes())
                payload[10] = ord('Z') if payload[10] != ord('Z') else ord('Y')
                target_path.write_bytes(bytes(payload))
                os.utime(target_path, ns=(st.st_atime_ns, st.st_mtime_ns))
            fault_injected = True
            continue
        if fault_injected and not pending:
            break
    else:
        pytest.fail('compaction did not reach fault recovery convergence')

    expected_code = 'STORAGE_MIGRATION_SEGMENT_MISSING' if fault_kind == 'missing' else 'STORAGE_MIGRATION_SEGMENT_MISMATCH'
    all_errors = [err['code'] for r in reports for err in r['errors']]
    assert expected_code in all_errors
    # 主索引完好保留全部行，公开读取仍可见。
    assert source.stat().st_size == source_bytes
    assert sum(1 for _ in source.open('rb')) == count
    assert len(carried_tool_call_records(owner, {'conversation_request_id': 'request-0'})) == 1

    # 故障后继续维护：从完好主索引自动重建新封存段并收敛。
    rebuild_reports = _run_index_slices(home, now, slice_ms=100.0)
    assert not any(r['errors'] for r in rebuild_reports)
    manifest = read_tool_output_index_manifest(directory)
    assert manifest and manifest['segments'] and 'pending' not in manifest
    surviving = _all_live_rows(directory)
    assert len(surviving) == count
    assert len(carried_tool_call_records(owner, {'conversation_request_id': 'request-0'})) == 1
    assert len(carried_tool_call_records(owner, {'conversation_request_id': f'request-{count - 1}'})) == 1


def test_p1_02_fault_detected_during_validation_resumes_after_restoration_and_restart(tmp_path: Path):
    """校验阶段发现段缺失后保留恢复义务；模拟进程重启并恢复该段后可无缝续跑完成发布，零丢行。"""
    home, _, now, chain, _ = _init_owner_with_settled_task(tmp_path)
    owner = home.owner_home_dir
    count = 14_000
    directory, source, source_bytes, lines = _write_cold_index(
        owner, now, attempt_id=chain['attempt_id'], count=count, payload_len=8192,
    )
    assert source_bytes >= 100 << 20

    # 先跑到 copy_done=True 或分段校验刚开始。
    removed_bytes: bytes | None = None
    removed_path: Path | None = None
    for _ in range(2000):
        budget = StorageLaneBudget(STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_BYTES, time.monotonic() + 0.05)
        request = StorageLaneRequest('tool_outputs', home, now.timestamp(), {}, budget, False, False, None, None)
        segments.maintain_tool_output_index(request, days=30, audit_days=180, budget=budget)
        manifest = read_tool_output_index_manifest(directory) or {}
        pending = manifest.get('pending')
        if pending and pending.get('copy_done') and pending.get('segments'):
            removed_path = directory / pending['segments'][0]['name']
            removed_bytes = removed_path.read_bytes()
            removed_path.unlink()
            break
    assert removed_path is not None and removed_bytes is not None

    # 下一片必须报错并保留 pending 与完整主索引（不换名）。
    budget = StorageLaneBudget(STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_BYTES, time.monotonic() + 0.05)
    request = StorageLaneRequest('tool_outputs', home, now.timestamp(), {}, budget, False, False, None, None)
    fault_report = segments.maintain_tool_output_index(request, days=30, audit_days=180, budget=budget)
    assert any(err['code'] == 'STORAGE_MIGRATION_SEGMENT_MISSING' for err in fault_report['errors'])
    assert fault_report['pending'] is True
    assert source.stat().st_size == source_bytes
    assert len(carried_tool_call_records(owner, {'conversation_request_id': 'request-0'})) == 1

    # 模拟进程重启并恢复被删段。
    with segments._VERIFY_HASHERS_LOCK:
        segments._VERIFY_HASHERS.clear()
    removed_path.write_bytes(removed_bytes)

    resumed = _run_index_slices(home, now, slice_ms=100.0)
    assert not any(r['errors'] for r in resumed)
    manifest = read_tool_output_index_manifest(directory)
    assert manifest and manifest['segments'] and 'pending' not in manifest
    assert sorted(_all_live_rows(directory)) == sorted(lines)
    assert len(carried_tool_call_records(owner, {'conversation_request_id': 'request-0'})) == 1


def test_p1_02_resumable_validation_bounded_outside_writer_lock_and_concurrent_append(tmp_path: Path, monkeypatch):
    """验证段摘要校验可跨重启断点续跑、受切片字节预算约束、绝不在 canonical index.jsonl 写者锁内执行，且不丢并发追加。"""
    monkeypatch.setattr(segments, 'ARTIFACT_OFFSET_MIN_BYTES', _SMALL_THRESHOLD)
    monkeypatch.setattr(segments, 'ARTIFACT_OFFSET_SCAN_CHUNK_BYTES', 32 * 1024)
    monkeypatch.setattr(segments, '_SEGMENT_VERIFY_CHUNK_BYTES', 32 * 1024)
    home, _, now, chain, _ = _init_owner_with_settled_task(tmp_path)
    owner = home.owner_home_dir
    directory, source, _, lines = _write_cold_index(
        owner, now, attempt_id=chain['attempt_id'], count=320, payload_len=600,
    )

    from agent_py_agent.agent.common import json_io
    writer_lock_held = threading.local()
    real_locked = json_io.locked_json_path
    hash_in_lock = []

    from contextlib import contextmanager

    @contextmanager
    def tracked_lock(path, *args, **kwargs):
        with real_locked(path, *args, **kwargs):
            is_primary = Path(path).name == 'index.jsonl'
            if is_primary:
                writer_lock_held.active = True
            try:
                yield
            finally:
                if is_primary:
                    writer_lock_held.active = False

    real_validate = segments._validate_pending_segments

    def checked_validate(*args, **kwargs):
        if getattr(writer_lock_held, 'active', False):
            hash_in_lock.append(True)
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(json_io, 'locked_json_path', tracked_lock)
    monkeypatch.setattr(segments, '_validate_pending_segments', checked_validate)

    # 用小字节预算推进直到进入校验阶段且尚未完成 proof。
    saw_partial_proof = False
    for _ in range(200):
        budget = StorageLaneBudget(128, 64 * 1024, time.monotonic() + 1.0)
        request = StorageLaneRequest('tool_outputs', home, now.timestamp(), {}, budget, False, False, None, None)
        report = segments.maintain_tool_output_index(request, days=30, audit_days=180, budget=budget)
        assert report['bytes'] <= 128 * 1024
        manifest = read_tool_output_index_manifest(directory) or {}
        pending = manifest.get('pending')
        if pending and pending.get('proof') and not pending['proof'].get('complete'):
            saw_partial_proof = True
            # 模拟进程重启：清空进程内 hasher 缓存。
            with segments._VERIFY_HASHERS_LOCK:
                segments._VERIFY_HASHERS.clear()
            break
    assert saw_partial_proof

    # 校验过程中并发追加一行热记录。
    extra = {
        'kind': 'tool_call',
        'tool': 'sample',
        'call_id': 'concurrent-late',
        'conversation_request_id': 'request-concurrent-late',
        'request_id': 'request-concurrent-late',
        'attempt_id': 'a-live',
        'path': '',
        'created_at': now.isoformat(),
    }
    _append_index_with_witness(source, extra)
    expected_lines = [*lines, json.dumps(extra, ensure_ascii=False, sort_keys=True) + '\n']

    final_reports = _run_index_slices(home, now, max_bytes=64 * 1024, slice_ms=1000.0)
    assert not hash_in_lock
    assert not any(r['errors'] for r in final_reports)
    assert sorted(_all_live_rows(directory)) == sorted(expected_lines)
    assert len(carried_tool_call_records(owner, {'conversation_request_id': 'request-concurrent-late'})) == 1


def test_p1_02_swap_boundary_revalidation_and_source_generation_change(tmp_path: Path, monkeypatch):
    """验证锁外校验通过后、锁内换名前一刻段缺失或源代次改变时，_swap 均拒绝替换主索引。"""
    monkeypatch.setattr(segments, 'ARTIFACT_OFFSET_MIN_BYTES', _SMALL_THRESHOLD)
    home, _, now, chain, _ = _init_owner_with_settled_task(tmp_path)
    owner = home.owner_home_dir
    directory, source, source_bytes, lines = _write_cold_index(
        owner, now, attempt_id=chain['attempt_id'], count=240, payload_len=600,
    )

    real_swap = segments._swap

    def unlink_before_swap(dir_fd, primary_path, manifest):
        seg_name = manifest['pending']['segments'][0]['name']
        os.unlink(seg_name, dir_fd=dir_fd)
        return real_swap(dir_fd, primary_path, manifest)

    monkeypatch.setattr(segments, '_swap', unlink_before_swap)
    saw_swap_fault = False
    for _ in range(50):
        budget = StorageLaneBudget(128, 8 << 20, time.monotonic() + 1.0)
        request = StorageLaneRequest('tool_outputs', home, now.timestamp(), {}, budget, False, False, None, None)
        report = segments.maintain_tool_output_index(request, days=30, audit_days=180, budget=budget)
        if any(err['code'] == 'STORAGE_MIGRATION_SEGMENT_MISSING' for err in report['errors']):
            saw_swap_fault = True
            break
    assert saw_swap_fault
    assert source.stat().st_size == source_bytes
    monkeypatch.setattr(segments, '_swap', real_swap)
    _run_index_slices(home, now, slice_ms=1000.0)
    assert sorted(_all_live_rows(directory)) == sorted(lines)

    # 源主索引被外部替换（source generation 变化）时，_swap 必须拒绝并保留新主索引。
    _, source2, _, _ = _write_cold_index(
        owner, now, attempt_id=chain['attempt_id'], count=240, payload_len=600, prefix='gen2',
    )
    # 重置已封存段状态以开启新一轮。
    (directory / 'index.sealed.manifest').unlink(missing_ok=True)
    for old_seg in directory.glob('index.sealed-*.jsonl'):
        old_seg.unlink()
    replacement_row = json.dumps({'kind': 'tool_call', 'call_id': 'fresh-primary', 'created_at': now.isoformat()}) + '\n'

    def replace_source_before_swap(dir_fd, primary_path, manifest):
        tmp_new = source2.with_name('new_primary.tmp')
        tmp_new.write_text(replacement_row, encoding='utf-8')
        os.replace(tmp_new, source2)
        return real_swap(dir_fd, primary_path, manifest)

    monkeypatch.setattr(segments, '_swap', replace_source_before_swap)
    _run_index_slices(home, now, slice_ms=1000.0)
    assert source2.read_text(encoding='utf-8') == replacement_row


def test_p1_02_post_replacement_recovery_requires_available_segments(tmp_path: Path):
    """换名已完成（primary == pending['dst']）但尚未写清 pending 的重启恢复：缺失段保留义务，恢复后收尾成功。"""
    home, _, now, chain, _ = _init_owner_with_settled_task(tmp_path)
    owner = home.owner_home_dir
    directory = owner / 'blobs' / 'tool_outputs'
    directory.mkdir(parents=True, exist_ok=True)
    seg_name = 'index.sealed-20260101-20260102-000001.jsonl'
    seg_data = (json.dumps({'kind': 'tool_call', 'call_id': 'c1', 'attempt_id': chain['attempt_id'],
                            'created_at': (now - timedelta(days=60)).isoformat()}) + '\n').encode('utf-8')
    seg_path = directory / seg_name
    seg_path.write_bytes(seg_data)
    primary = directory / 'index.jsonl'
    primary.write_bytes(b'')
    p_info = os.stat(primary)
    manifest = {
        'version': 1,
        'segments': [],
        'next_seq': 2,
        'compacted_bytes': 0,
        'pending': {
            'gen': 1,
            'src': [p_info.st_dev, p_info.st_ino + 999999],
            'dst': [p_info.st_dev, p_info.st_ino],
            'offset': len(seg_data),
            'hot_bytes': 0,
            'cold_bytes': 0,
            'cold_rows': 0,
            'total_cold_rows': 1,
            'total_cold_bytes': len(seg_data),
            'cold_first': '',
            'cold_last': '',
            'copy_done': True,
            'segments': [{
                'name': seg_name,
                'sha256': hashlib.sha256(seg_data).hexdigest(),
                'size_bytes': len(seg_data),
                'rows': 1,
                'first_day': '2026-01-01',
                'last_day': '2026-01-02',
            }],
        },
    }
    (directory / 'index.sealed.manifest').write_text(json.dumps(manifest), encoding='utf-8')

    # 模拟缺失待转正段：绝不能误完成收尾，必须报错并保留 pending。
    seg_path.unlink()
    budget = StorageLaneBudget(128, 8 << 20, time.monotonic() + 1.0)
    request = StorageLaneRequest('tool_outputs', home, now.timestamp(), {}, budget, False, False, None, None)
    report1 = segments.maintain_tool_output_index(request, days=30, audit_days=180, budget=budget)
    assert any(err['code'] == 'STORAGE_MIGRATION_SEGMENT_MISSING' for err in report1['errors'])
    assert report1['pending'] is True
    assert (read_tool_output_index_manifest(directory) or {}).get('pending') is not None

    # 恢复段后，重启续跑必须完成转正并保持公开可读。
    seg_path.write_bytes(seg_data)
    report2 = segments.maintain_tool_output_index(request, days=30, audit_days=180, budget=budget)
    assert not report2['errors'] and not report2['pending']
    after = read_tool_output_index_manifest(directory)
    assert after and 'pending' not in after and [s['name'] for s in after['segments']] == [seg_name]


# ---------------------------------------------------------------------------
# P1-03 (IC-R2-PROTECTION): 策略（legal_hold / task hold / audit_days）与规范 pin 保护
# ---------------------------------------------------------------------------


def test_p1_03_large_fixture_task_hold_and_canonical_pins_then_release(tmp_path: Path):
    """移植 probe_tool_segment_task_hold 场景（>=100 MiB）：任务 hold + 规范 source_refs 在休息片完整保留全段，释放后可退休。"""
    home, _, now, chain, task_id = _init_owner_with_settled_task(tmp_path, run_id='held-run')
    owner = home.owner_home_dir
    count = 14_000
    directory, _, source_bytes, _ = _write_cold_index(
        owner, now, attempt_id=chain['attempt_id'], count=count, payload_len=8192, task_id=task_id,
    )
    assert source_bytes >= 100 << 20

    reports = _run_index_slices(home, now, slice_ms=100.0)
    assert not any(r['errors'] for r in reports)
    manifest = read_tool_output_index_manifest(directory)
    sealed_before = len(manifest['segments'])
    assert sealed_before > 0
    assert sum(item['rows'] for item in manifest['segments']) == count

    policy = MemoryRetentionPolicy(legal_hold_task_ids=(task_id,))
    home.owner_retention_json.write_text(json.dumps(policy.to_dict()), encoding='utf-8')
    later = (now + timedelta(days=400)).timestamp()
    held_state = home.owner_runs_dir / '2026-10-03' / 'held-run' / 'work' / 'state.json'
    held_state.parent.mkdir(parents=True)
    segment_paths = [directory / item['name'] for item in manifest['segments']]
    held_state.write_text(json.dumps({
        'task_id': task_id, 'run_id': 'held-run', 'status': 'DONE',
        'updated_at': 1, 'source_refs': [str(path) for path in segment_paths],
    }), encoding='utf-8')

    # 休息片：必须完整保留全部封存段，零删除，零错误。
    budget = StorageLaneBudget(STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_BYTES, time.monotonic() + 1.0)
    request = StorageLaneRequest('tool_outputs', home, later, {'next_pass_at': later + 3600}, budget,
                                 False, False, None, None)
    receipt = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert not receipt.get('errors')
    assert receipt.get('deleted_items', 0) == 0
    after_manifest = read_tool_output_index_manifest(directory)
    assert len(after_manifest['segments']) == sealed_before
    assert all(path.exists() for path in segment_paths)
    assert len(carried_tool_call_records(owner, {'conversation_request_id': 'request-0'})) == 1

    # 解除 task hold 与 source_refs pin 后，到期段正常退休（若 pin 扫描分片则续跑至完成）。
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding='utf-8')
    held_state.unlink()
    deleted_after_release = 0
    for _ in range(50):
        receipt2 = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
        deleted_after_release += receipt2.get('deleted_items', 0)
        if receipt2['complete'] and not read_tool_output_index_manifest(directory)['segments']:
            break
    assert deleted_after_release == sealed_before
    assert read_tool_output_index_manifest(directory)['segments'] == []
    assert not any(path.exists() for path in segment_paths)


def test_p1_03_task_hold_via_attempt_linkage_without_row_task_id_and_mixed_unrelated(tmp_path: Path, monkeypatch):
    """行上不带 task_id（仅 attempt_id）时通过 runtime.db 链路识别任务 hold；混合段保留而无关合格段照常退休。"""
    monkeypatch.setattr(segments, 'ARTIFACT_OFFSET_MIN_BYTES', _SMALL_THRESHOLD)
    home, repo, now, held_chain, held_task = _init_owner_with_settled_task(tmp_path, run_id='held-only')
    owner = home.owner_home_dir
    free_chain = repo.record_run_creation(owner_id=home.owner_id, run_id='free-run', goal='free')
    repo.settle_agent_attempt(
        agent_run_id=free_chain['agent_run_id'],
        attempt_id=free_chain['attempt_id'],
        now=(now - timedelta(days=70)).timestamp(),
    )

    directory = owner / 'blobs' / 'tool_outputs'
    directory.mkdir(parents=True, exist_ok=True)
    seg_mixed = 'index.sealed-20260101-20260102-000001.jsonl'
    seg_free = 'index.sealed-20260101-20260102-000002.jsonl'
    mixed_rows = [
        json.dumps({'kind': 'tool_call', 'tool': 'sample', 'call_id': 'held-call',
                    'attempt_id': held_chain['attempt_id'], 'conversation_request_id': 'req-held',
                    'request_id': 'req-held', 'created_at': (now - timedelta(days=60)).isoformat()}) + '\n',
        json.dumps({'kind': 'tool_call', 'tool': 'sample', 'call_id': 'free-in-mixed',
                    'attempt_id': free_chain['attempt_id'], 'conversation_request_id': 'req-free-mixed',
                    'request_id': 'req-free-mixed', 'created_at': (now - timedelta(days=60)).isoformat()}) + '\n',
    ]
    free_rows = [
        json.dumps({'kind': 'tool_call', 'tool': 'sample', 'call_id': 'free-only',
                    'attempt_id': free_chain['attempt_id'], 'conversation_request_id': 'req-free-only',
                    'request_id': 'req-free-only', 'created_at': (now - timedelta(days=60)).isoformat()}) + '\n',
    ]
    for name, content in ((seg_mixed, ''.join(mixed_rows).encode()), (seg_free, ''.join(free_rows).encode())):
        (directory / name).write_bytes(content)
    manifest = {
        'version': 1,
        'next_seq': 3,
        'compacted_bytes': 0,
        'segments': [
            {
                'name': seg_mixed,
                'sha256': hashlib.sha256(''.join(mixed_rows).encode()).hexdigest(),
                'size_bytes': len(''.join(mixed_rows).encode()),
                'rows': 2,
                'first_day': '2026-01-01',
                'last_day': '2026-01-02',
            },
            {
                'name': seg_free,
                'sha256': hashlib.sha256(''.join(free_rows).encode()).hexdigest(),
                'size_bytes': len(''.join(free_rows).encode()),
                'rows': 1,
                'first_day': '2026-01-01',
                'last_day': '2026-01-02',
            },
        ],
    }
    (directory / 'index.sealed.manifest').write_text(json.dumps(manifest), encoding='utf-8')
    home.owner_retention_json.write_text(
        json.dumps(MemoryRetentionPolicy(legal_hold_task_ids=(held_task,)).to_dict()), encoding='utf-8',
    )

    later = (now + timedelta(days=400)).timestamp()
    request = StorageLaneRequest('tool_outputs', home, later, {'next_pass_at': later + 3600},
                                 StorageLaneBudget(128, 8 << 20, time.monotonic() + 1.0), False, False, None, None)
    receipt = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert not receipt.get('errors')
    assert receipt.get('deleted_items') == 1
    assert not (directory / seg_free).exists()
    assert (directory / seg_mixed).exists()
    assert [s['name'] for s in read_tool_output_index_manifest(directory)['segments']] == [seg_mixed]
    assert len(carried_tool_call_records(owner, {'conversation_request_id': 'req-held'})) == 1

    # 解除 hold 后混合段也正常退休。
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding='utf-8')
    deleted_after = 0
    for _ in range(50):
        receipt2 = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
        deleted_after += receipt2.get('deleted_items', 0)
        if receipt2['complete'] and not read_tool_output_index_manifest(directory)['segments']:
            break
    assert deleted_after == 1
    assert not (directory / seg_mixed).exists()


def test_p1_03_owner_hold_audit_zero_pin_only_incomplete_pins_and_commit_recheck(tmp_path: Path, monkeypatch):
    """覆盖 owner legal_hold、audit_days=0、仅 ID pin 保护、pin 扫描未完成延后、以及规划到删除间隙策略变更拒删。"""
    home, _, now, chain, _ = _init_owner_with_settled_task(tmp_path, run_id='pin-only-run')
    owner = home.owner_home_dir
    directory = owner / 'blobs' / 'tool_outputs'
    directory.mkdir(parents=True, exist_ok=True)
    seg_name = 'index.sealed-20260101-20260102-000001.jsonl'
    raw = (json.dumps({'kind': 'tool_call', 'call_id': 'pinned-call-id', 'attempt_id': chain['attempt_id'],
                       'created_at': (now - timedelta(days=60)).isoformat()}) + '\n').encode('utf-8')
    (directory / seg_name).write_bytes(raw)
    manifest = {
        'version': 1,
        'next_seq': 2,
        'compacted_bytes': 0,
        'segments': [{
            'name': seg_name,
            'sha256': hashlib.sha256(raw).hexdigest(),
            'size_bytes': len(raw),
            'rows': 1,
            'first_day': '2026-01-01',
            'last_day': '2026-01-02',
        }],
    }
    (directory / 'index.sealed.manifest').write_text(json.dumps(manifest), encoding='utf-8')
    later = (now + timedelta(days=400)).timestamp()

    # 1) owner 级 legal_hold（来自策略文件）必须零删除。
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(legal_hold=True).to_dict()), encoding='utf-8')
    request = StorageLaneRequest('tool_outputs', home, later, {'next_pass_at': later + 3600},
                                 StorageLaneBudget(128, 8 << 20, time.monotonic() + 1.0), False, False, None, None)
    r_hold = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert r_hold.get('deferred_reason') == 'legal_hold' and (directory / seg_name).exists()

    # 2) audit_days=0 即使直接调用 maintain_tool_output_index(audit_days=180) 也必须保留。
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(audit_days=0).to_dict()), encoding='utf-8')
    r_zero = segments.maintain_tool_output_index(
        request, days=30, audit_days=180, budget=StorageLaneBudget(128, 8 << 20, time.monotonic() + 1.0),
    )
    assert r_zero['deleted_items'] == 0 and (directory / seg_name).exists()

    # 3) 仅由引用 pin 保护（无 legal_hold_task_ids）：通过活跃任务 state.json 的 source_refs 引用 call_id。
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding='utf-8')
    pin_state = home.owner_runs_dir / '2026-10-03' / 'pin-only-run' / 'work' / 'state.json'
    pin_state.parent.mkdir(parents=True)
    pin_state.write_text(json.dumps({
        'task_id': 'unheld-task', 'run_id': 'pin-only-run', 'status': 'RUNNING',
        'updated_at': later, 'source_refs': ['pinned-call-id'],
    }), encoding='utf-8')
    r_pin = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert r_pin.get('deleted_items', 0) == 0 and (directory / seg_name).exists()

    # 4) pin 扫描未完成：必须延后并报告 MEMORY_RETENTION_PIN_SCAN_PENDING，不能删段。
    pin_state.unlink()
    real_pins = retention_scan.current_retention_pins
    calls = []

    def pending_once(h, roots, errs, **kw):
        calls.append(True)
        if len(calls) == 1:
            return retention_scan._RetentionPins(Path(h.owner_home_dir), complete=False), False
        return real_pins(h, roots, errs, **kw)

    monkeypatch.setattr(retention_scan, 'current_retention_pins', pending_once)
    r_pending = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert not r_pending['complete']
    assert r_pending.get('deferred_reason') == ReferencePinScanPending.code
    assert (directory / seg_name).exists()
    monkeypatch.setattr(retention_scan, 'current_retention_pins', real_pins)

    # 5) 规划完成后、提交删除前策略突变为 legal_hold=True：复核必须拦住并保留段。
    real_load = retention_scan._load_policy
    load_count = [0]

    def flip_policy_on_recheck(path):
        load_count[0] += 1
        if load_count[0] == 2:
            path.write_text(json.dumps(MemoryRetentionPolicy(legal_hold=True).to_dict()), encoding='utf-8')
        return real_load(path)

    monkeypatch.setattr(retention_scan, '_load_policy', flip_policy_on_recheck)
    r_race = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert r_race.get('deleted_items', 0) == 0 and (directory / seg_name).exists()
    monkeypatch.setattr(retention_scan, '_load_policy', real_load)

    # 解除 hold 后，最终正常退休。
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding='utf-8')
    deleted_final = 0
    for _ in range(50):
        r_final = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
        deleted_final += r_final.get('deleted_items', 0)
        if r_final['complete'] and not (directory / seg_name).exists():
            break
    assert deleted_final == 1 and not (directory / seg_name).exists()


def test_p1_03_resumable_segment_retire_scan_and_tool_output_days_override(tmp_path: Path, monkeypatch):
    """验证存在 legal_hold_task_ids 时，封存段逐行扫描受切片预算约束且可跨重启断点续扫，并尊重 tool_output_days 覆盖。"""
    monkeypatch.setattr(segments, 'ARTIFACT_OFFSET_MIN_BYTES', _SMALL_THRESHOLD)
    monkeypatch.setattr(segments, '_SEGMENT_VERIFY_CHUNK_BYTES', 32 * 1024)
    home, _, now, chain, _ = _init_owner_with_settled_task(tmp_path, run_id='override-run')
    owner = home.owner_home_dir
    # 设置 tool_output_days=10 与一个无关任务的 legal_hold_task_ids，强制退休阶段分块扫描段正文。
    policy = {**MemoryRetentionPolicy(legal_hold_task_ids=('unrelated-held-task',)).to_dict(), 'tool_output_days': 10}
    home.owner_retention_json.write_text(json.dumps(policy), encoding='utf-8')

    # 行年龄为 15 天（< 默认 30 天，但 > 覆盖 10 天），必须能按 tool_output_days=10 封存。
    directory, _, _, _ = _write_cold_index(
        owner, now, attempt_id=chain['attempt_id'], count=260, payload_len=600, age_days=15,
    )
    cursor = {}
    for _ in range(400):
        resting = cursor.get('next_pass_at', 0) > now.timestamp()
        budget = StorageLaneBudget(128, 8 << 20, time.monotonic() + 1.0)
        request = StorageLaneRequest('tool_outputs', home, now.timestamp(), cursor, budget, False, False, None, None)
        receipt = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
        cursor = json.loads(json.dumps(receipt['cursor']))
        if resting and receipt['complete']:
            break
    manifest = read_tool_output_index_manifest(directory)
    assert manifest and manifest['segments'] and (directory / 'index.jsonl').stat().st_size == 0

    # 到期后以极小字节预算（32 KiB）分片退休，必须产出可重启的 retire_scan 断点并最终退休。
    later = (now + timedelta(days=400)).timestamp()
    saw_retire_scan = False
    retired = False
    for _ in range(100):
        budget = StorageLaneBudget(128, 32 * 1024, time.monotonic() + 1.0)
        request = StorageLaneRequest('tool_outputs', home, later, {'next_pass_at': later + 3600},
                                     budget, False, False, None, None)
        receipt = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
        manifest = read_tool_output_index_manifest(directory) or {}
        if manifest.get('retire_scan'):
            saw_retire_scan = True
        if not manifest.get('segments'):
            retired = True
            assert receipt.get('deleted_items', 0) >= 1
            break
    assert saw_retire_scan and retired


def test_p1_03_unreadable_evidence_and_pin_change_before_commit_fail_closed(tmp_path: Path, monkeypatch):
    """覆盖坏策略/坏运行库/不可读 pin 来源与提交前 pin 突变：全部 fail-closed 保留段并报告结构化错误。"""
    home, _, now, chain, _ = _init_owner_with_settled_task(tmp_path, run_id='unreadable-run')
    owner = home.owner_home_dir
    directory = owner / 'blobs' / 'tool_outputs'
    directory.mkdir(parents=True, exist_ok=True)
    seg_name = 'index.sealed-20260101-20260102-000001.jsonl'
    raw = (json.dumps({'kind': 'tool_call', 'tool': 'sample', 'call_id': 'c1', 'attempt_id': chain['attempt_id'],
                       'created_at': (now - timedelta(days=60)).isoformat()}) + '\n').encode('utf-8')
    (directory / seg_name).write_bytes(raw)
    manifest = {
        'version': 1,
        'next_seq': 2,
        'compacted_bytes': 0,
        'segments': [{
            'name': seg_name,
            'sha256': hashlib.sha256(raw).hexdigest(),
            'size_bytes': len(raw),
            'rows': 1,
            'first_day': '2026-01-01',
            'last_day': '2026-01-02',
        }],
    }
    (directory / 'index.sealed.manifest').write_text(json.dumps(manifest), encoding='utf-8')
    later = (now + timedelta(days=400)).timestamp()
    request = StorageLaneRequest('tool_outputs', home, later, {'next_pass_at': later + 3600},
                                 StorageLaneBudget(128, 8 << 20, time.monotonic() + 1.0), False, False, None, None)

    # 1) 损坏 retention.json：绝不删段且报 MEMORY_RETENTION_POLICY_UNREADABLE。
    saved_policy = home.owner_retention_json.read_text(encoding='utf-8')
    home.owner_retention_json.write_text('{corrupt', encoding='utf-8')
    r_bad_policy = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert any(e['code'] == 'MEMORY_RETENTION_POLICY_UNREADABLE' for e in r_bad_policy['errors'])
    assert (directory / seg_name).exists()

    # 2) 存在 legal_hold_task_ids 且 runtime.db 损坏：fail-closed 保留段并报 runtime_db_unreadable。
    home.owner_retention_json.write_text(
        json.dumps(MemoryRetentionPolicy(legal_hold_task_ids=('other-task',)).to_dict()), encoding='utf-8',
    )
    db_path = runtime_db_path(owner)
    db_bytes = db_path.read_bytes()
    db_path.write_bytes(b'not sqlite')
    r_bad_db = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert any(e['code'] == 'runtime_db_unreadable' for e in r_bad_db['errors'])
    assert (directory / seg_name).exists()
    db_path.write_bytes(db_bytes)

    # 3) 规划时无 pin，但删除前瞬间新增 canonical pin：复核必须发现代次变化并保住段。
    home.owner_retention_json.write_text(saved_policy, encoding='utf-8')
    real_pins = retention_scan.current_retention_pins
    call_num = [0]

    def add_pin_on_recheck(h, roots, errs, **kw):
        call_num[0] += 1
        if call_num[0] == 2:
            state = home.owner_runs_dir / '2026-10-03' / 'late-pin' / 'work' / 'state.json'
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps({
                'task_id': 't-late', 'run_id': 'late-pin', 'status': 'RUNNING',
                'updated_at': later, 'source_refs': [str(directory / seg_name)],
            }), encoding='utf-8')
        return real_pins(h, roots, errs, **kw)

    monkeypatch.setattr(retention_scan, 'current_retention_pins', add_pin_on_recheck)
    r_pin_race = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert r_pin_race.get('deleted_items', 0) == 0 and (directory / seg_name).exists()
    monkeypatch.setattr(retention_scan, 'current_retention_pins', real_pins)
    # 只要 pin 仍在，后续休息片继续保留该段。
    r_pinned = validate_lane_receipt(retention.maintain_owner_tool_outputs_lane(request))
    assert r_pinned.get('deleted_items', 0) == 0 and (directory / seg_name).exists()
