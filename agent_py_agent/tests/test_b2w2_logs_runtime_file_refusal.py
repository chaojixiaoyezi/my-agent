"""B2W2 logs R3：一条在本版本不可归档的输入回执（3db9d1300 v3）按带码诊断保留，不再永久阻断 client_outbox 阶段。"""
from __future__ import annotations

import errno
import json

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as retention
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent


# 函数用途: 建一个真实 owner home，返回 home 与其 Gateway 运行时路径。
def _home(tmp_path):
    home = ensure_my_agent_home(tmp_path / 'home')
    return home, gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])


# 函数用途: 写一条已消费的旧回执；legacy 时改成 3db9d1300 多进程时代的 v3 形状（本版本拒读）。
def _receipt(paths, key, *, legacy=False):
    prepared = {'id': key, 'kind': 'ask', 'goal': 'old input', 'metadata': {'client_input_digest': 'digest-' + key}}
    row = delivery.GatewayInputReceipt(key, 'digest-' + key, key, 'consumed', prepared,
                                       delivery._prepared_payload_digest(prepared), key, updated_at=1)
    payload = row.to_dict()
    if legacy:
        payload['schema_version'] = 'gateway_input_receipt.v3'
        payload['transport'] = {'schema_version': 'gateway_input_transport.v1',
                                'route': {'c_run_id': 'crun-1', 'worker': 'C'}}
    path = delivery.gateway_input_receipt_path(paths, key)
    write_json_file_atomic(path, payload)
    if kept_files.active_ref(path) is not None:
        kept_files.write(path, kept_files.read(path), mtime_ns=1_000_000_000)
    return path


# 函数用途: 读取 input_receipts 原始字节，兼容 kept_files 与松散文件。
def _read_receipt_bytes(path):
    if kept_files.active_ref(path) is not None:
        return kept_files.read(path)
    return path.read_bytes()


# 函数用途: 检查 input_receipts 是否仍存在，兼容 kept_files 与松散文件。
def _receipt_exists(path):
    if kept_files.active_ref(path) is not None:
        return kept_files.exists(path)
    return path.exists()


# 函数用途: 写一份规范空集合的客户端 outbox（可移走的终态）。
def _outbox(paths, key):
    path = paths.root / 'client_outbox' / f'{key}.json'
    write_json_file_atomic(path, {'schema_version': 'tui_active_input_outbox.v3', 'entries': {}, 'updated_at': 1})
    return path


# 函数用途: 记录每次运行时文件切片的目录与报告，便于按轮核对错误与诊断。
def _recording(monkeypatch):
    reports = []
    real = retention.archive_terminal_slice

    def recording(paths, *, directory, **options):
        report = real(paths, directory=directory, **options)
        reports.append((directory, report))
        return report

    monkeypatch.setattr(retention, 'archive_terminal_slice', recording)
    return reports


# 函数用途: 按维护节拍推进 owner 维护，返回最后一次持久化状态。
def _ticks(home, count, start=2_000_000):
    state = {}
    for tick in range(count):
        run_owner_retention_if_due(home, now=start + tick * 10, include_global_indexes=False,
                                   quota_max_entries=4096, quota_max_ms=1000)
        state = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
        if not state.get('maintenance_partial'):
            break
    return state


def test_undecodable_v3_receipt_is_kept_and_the_phase_advances_to_client_outbox(tmp_path, monkeypatch):
    home, paths = _home(tmp_path)
    normal = _receipt(paths, 'input-normal')
    legacy = _receipt(paths, 'input-legacy', legacy=True)
    outbox = _outbox(paths, 'empty')
    legacy_bytes, normal_bytes = _read_receipt_bytes(legacy), _read_receipt_bytes(normal)
    reports = _recording(monkeypatch)

    # 旧代码：v3 回执每轮记一条 DataCorruptionError，input_receipts 永不推进到 client_outbox，维护永远 partial。
    state = _ticks(home, 20)

    assert not state['maintenance_partial']
    assert not any(report['errors'] for _directory, report in reports)
    assert not _receipt_exists(normal)
    assert (paths.root / 'archive/input_receipts/197001/input-normal.json').read_bytes() == normal_bytes
    assert [directory for directory, _report in reports].count('client_outbox') >= 1
    assert not outbox.exists() and (paths.root / 'archive/client_outbox/197001/empty.json').exists()
    assert _read_receipt_bytes(legacy) == legacy_bytes
    assert not (paths.root / 'archive/input_receipts/197001/input-legacy.json').exists()
    diagnostics = [report['kept'] for _directory, report in reports if 'kept' in report]
    assert diagnostics == [{'directory': 'input_receipts', 'code': 'INPUT_RECEIPT_SCHEMA_UNSUPPORTED',
                            'name': 'input-legacy.json', 'error_type': 'DataCorruptionError', 'entries': 1}]
    assert state['storage_maintenance']['cursors']['gateway_terminal']['kept'] == diagnostics[0]


def test_retryable_io_error_still_blocks_the_runtime_files_phase(tmp_path, monkeypatch):
    home, paths = _home(tmp_path)
    normal = _receipt(paths, 'input-normal')
    outbox = _outbox(paths, 'empty')
    reports = _recording(monkeypatch)
    real_write = retention.write_bytes_atomic_beneath

    def failing_write(root, parts, payload):
        if parts[:2] == ('archive', 'input_receipts'):
            raise OSError(errno.EIO, 'injected archive write failure')
        return real_write(root, parts, payload)

    monkeypatch.setattr(retention, 'write_bytes_atomic_beneath', failing_write)
    state = _ticks(home, 8)

    # 真实可重试错误仍阻断阶段：不越过 input_receipts、不移走 outbox、维护保持 partial。
    assert state['maintenance_partial']
    assert any(error['error_type'] == 'OSError' for _directory, report in reports for error in report['errors'])
    assert not any(report.get('kept_entries') for _directory, report in reports)
    assert 'client_outbox' not in {directory for directory, _report in reports}
    assert _receipt_exists(normal) and outbox.exists()

    monkeypatch.setattr(retention, 'write_bytes_atomic_beneath', real_write)
    state = _ticks(home, 20, start=2_001_000)
    assert not state['maintenance_partial']
    assert not _receipt_exists(normal) and not outbox.exists()
