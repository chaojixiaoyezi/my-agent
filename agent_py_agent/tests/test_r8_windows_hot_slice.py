"""热消息末尾核验只比较同源时钟，仍拒绝身份、权限及真实变更。"""
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import message_cursor_slice as slices
from agent_py_agent.agent.conversation import message_scan
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget


@pytest.fixture(scope='module')
def hot_source(tmp_path_factory):
    path = tmp_path_factory.mktemp('hot-slice-clocks') / 'messages.jsonl'
    path.write_bytes(b''.join((json.dumps({'message_id': f'msg-{i}', 'role': 'user',
        'content': 'synthetic', 'thread_id': 'thread'}) + '\n').encode() for i in range(20)))
    old = time.time() - 10
    os.utime(path, (old, old))
    time.sleep(2.05)  # 真实准备稳定年龄，不扩大被测25ms预算或伪造FD变更代次。
    return path


def _budget(seconds=.025):
    return RetentionScanBudget(4, 4096, time.monotonic() + seconds)


def _inject_after_row(monkeypatch, attribute, replacement):
    original = slices.cursor_io._tail_row

    def parse_row(*args):
        row = original(*args)
        monkeypatch.setattr(message_scan, attribute, replacement)
        return row

    monkeypatch.setattr(slices.cursor_io, '_tail_row', parse_row)
    monkeypatch.setattr(slices.cursor_io, '_save_positions', lambda *_args, **_kwargs: pytest.fail('published coverage'))


def test_distinct_path_creation_clock_does_not_discard_stable_fd_progress(hot_source, monkeypatch):
    original = Path.stat

    class CreationClock:
        def __init__(self, real):
            self.real = real

        def __getattr__(self, name):
            if name == 'st_ctime_ns':
                return self.real.st_ctime_ns - 100_000_000_000
            return getattr(self.real, name)

    def path_clock(path, *args, **kwargs):
        value = original(path, *args, **kwargs)
        # 模拟旧调用方path.stat的另一时钟；规范helper的内部快照仍取真实同源身份。
        return CreationClock(value) if path == hot_source and kwargs.get('follow_symlinks', True) else value

    monkeypatch.setattr(Path, 'stat', path_clock)
    first = slices.read_after_slice(hot_source, 'msg-9', 1, _budget())
    assert first.partial and first.continuation is not None
    assert first.continuation.phase == 'locate' and first.continuation.offset > 0
    for _ in range(10):
        result = slices.read_after_slice(hot_source, 'msg-9', 1, _budget())
        if result.rows:
            break
    assert not result.load_errors and result.rows[0]['message_id'] == 'msg-10'


@pytest.mark.parametrize('changed', ['st_dev', 'st_ino', 'st_mode', 'st_nlink', 'st_size',
                                   'st_mtime_ns', 'st_ctime_ns', 'native_change'])
def test_path_snapshot_mismatch_keeps_all_rows_and_coverage_unpublished(hot_source, monkeypatch, changed):
    original = message_scan.file_identity_snapshot

    def mismatch(path):
        info, native = original(path)
        if changed == 'native_change':
            return info, native + 1
        values = {name: getattr(info, name) for name in (
            'st_dev', 'st_ino', 'st_mode', 'st_nlink', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}
        values[changed] += 1
        return SimpleNamespace(**values), native

    _inject_after_row(monkeypatch, 'file_identity_snapshot', mismatch)
    result = slices.read_after_slice(hot_source, '', 1, _budget())
    assert result.partial and result.reason == 'source_changed'
    assert not result.rows and result.continuation is None


@pytest.mark.parametrize('after_row', [False, True], ids=['opening', 'finalizing'])
def test_unavailable_native_change_remains_unknown(hot_source, monkeypatch, after_row):
    def unavailable(*_args):
        return None

    if after_row:
        _inject_after_row(monkeypatch, 'file_descriptor_change_ns', unavailable)
    else:
        monkeypatch.setattr(message_scan, 'file_descriptor_change_ns', unavailable)
    result = slices.read_after_slice(hot_source, '', 1, _budget())
    assert result.partial and result.reason == 'source_identity_unavailable'
    assert not result.rows and result.continuation is None


def test_write_after_path_snapshot_is_still_seen_by_final_native_probe(hot_source, tmp_path, monkeypatch):
    path = tmp_path / hot_source.name
    path.write_bytes(hot_source.read_bytes())
    original = message_scan.file_identity_snapshot

    def rewrite_after_snapshot(path):
        captured = original(path)
        before = path.stat()
        path.write_bytes(path.read_bytes().replace(b'synthetic', b'Synthetic', 1))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        return captured

    _inject_after_row(monkeypatch, 'file_identity_snapshot', rewrite_after_snapshot)
    # 注入的改写本身要读写整个文件；慢速 CI 机器上 25ms 时限会先到，切片按预算停下（partial、无 reason），
    # 末次核验根本没跑。此处只验证源变化识别，时限放宽到 5s，条数/字节预算不变。
    result = slices.read_after_slice(path, '', 1, _budget(seconds=5))
    assert result.partial and result.reason == 'source_changed'
    assert not result.rows and result.continuation is None


# LLM: 模拟NTFS粗时钟：同一刻度内的等长改写并还原mtime后，FD与路径的ctime/变更代次读数都不变；不伪造正文或FD身份。
# 函数用途: 核对变更时钟未沉淀时末次核验复读已消费热字节，拒绝同刻度改写，未改写的新鲜源照常出行。
@pytest.mark.parametrize('rewrite', [True, False], ids=['same-granule-rewrite', 'unchanged'])
def test_same_granule_rewrite_is_rejected_while_change_clock_is_unsettled(hot_source, tmp_path, monkeypatch, rewrite):
    path = tmp_path / hot_source.name
    path.write_bytes(hot_source.read_bytes())
    granule = path.stat().st_ctime_ns
    real_fstat = os.fstat

    class Granule:
        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            return granule if name == 'st_ctime_ns' else getattr(self.info, name)

    def path_snapshot(target):
        info = Granule(Path(target).lstat())
        return info, info.st_ctime_ns

    monkeypatch.setattr(message_scan, 'os', SimpleNamespace(**{**vars(os), 'fstat': lambda fd: Granule(real_fstat(fd))}))
    monkeypatch.setattr(message_scan, 'file_descriptor_change_ns', lambda _fd, info: info.st_ctime_ns)
    monkeypatch.setattr(message_scan, 'file_identity_snapshot', path_snapshot)
    budget = RetentionScanBudget(4, 4096, time.monotonic() + 5)  # 只核同刻度改写，不测25ms预算
    if not rewrite:
        result = slices.read_after_slice(path, '', 1, budget)
        assert not result.partial and [row['message_id'] for row in result.rows] == ['msg-0']
        return

    def rewrite_after_snapshot(target):
        captured = path_snapshot(target)
        before = target.stat()
        target.write_bytes(target.read_bytes().replace(b'synthetic', b'Synthetic', 1))
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        return captured

    _inject_after_row(monkeypatch, 'file_identity_snapshot', rewrite_after_snapshot)
    result = slices.read_after_slice(path, '', 1, budget)
    assert result.partial and result.reason == 'source_changed'
    assert not result.rows and result.continuation is None


@pytest.mark.parametrize('late_change, reason', [(True, 'source_changed'), (False, 'source_identity_unavailable')])
def test_final_native_probe_is_required_even_when_all_stat_fields_match(hot_source, monkeypatch, late_change, reason):
    original = message_scan.file_identity_snapshot

    def move_native_clock_after_snapshot(path):
        info, changed_ns = original(path)
        monkeypatch.setattr(message_scan, 'file_descriptor_change_ns',
                            lambda *_args: changed_ns + 1 if late_change else None)
        return info, changed_ns

    _inject_after_row(monkeypatch, 'file_identity_snapshot', move_native_clock_after_snapshot)
    result = slices.read_after_slice(hot_source, '', 1, _budget())
    assert result.partial and result.reason == reason
    assert not result.rows and result.continuation is None
