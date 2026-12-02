"""B2W2 logs A11：规范 owner 安全审计由生产写者按原合同轮转（字节边界 + 跨日 + 有效尾行），坏首行只隔离一次，清理处理
封存卷；轮转发生在存储迁移积压期间（含轮转中途崩溃与重启）时，原有每一行仍在热文件 ∪ 清单列出的已封段里。"""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.audit import logger as audit_logger
from agent_py_agent.agent.audit.query import AuditQuery
from agent_py_agent.agent.audit.records import AuditAction, LogParams
from agent_py_agent.agent.user_space import storage_migration as sm
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

_OLD = 1_704_067_200.0  # 2024-01-01T00:00:00Z
_DAY = 86_400
_DATE = re.compile(r'\d{4}-\d\d(?:-\d\d)?')


# 类用途: 模拟写者在轮转回执落盘之后、改名之前中断。
class _CrashAfterReceipt(Exception):
    pass


# 函数用途: 每个测试都从全新进程状态开始（共享写者缓存与协调器进程内状态）。
@pytest.fixture(autouse=True)
def _fresh_process_state(monkeypatch):
    monkeypatch.setattr(audit_logger, '_SHARED_LOGGERS', {})
    for name, value in (('_STARTED', set()), ('_SOURCE_SIGNATURES', {}), ('_PAUSED', {}), ('_QUIET', {}),
                        ('_MANIFEST_CACHE', {}), ('_CAUGHT_UP', {})):
        monkeypatch.setattr(sm, name, value)
    monkeypatch.setattr(sm, '_FOREGROUND', {'active': 0, 'arrivals': 0})


# 函数用途: 建一个真实 owner home，返回 (owner 根, 与运行时注入同形的配置, 审计目录)。
def _owner(tmp_path):
    home = ensure_my_agent_home(tmp_path.resolve() / 'home')
    audit = runtime_paths_for_agent(None, home.owner_home_dir, home)['audit_log_path']
    config = SimpleNamespace(my_agent_home=str(home.root), audit_log_path=str(audit))
    return Path(home.owner_home_dir), config, Path(home.owner_home_dir) / 'logs' / 'audit'


# 函数用途: 生成旧版本形状的审计行（同一天、逐行递增时间戳）。
def _rows(count, stamp, pad=0):
    return [json.dumps({'entry_id': f'legacy-{n:06d}', 'timestamp': stamp + n, 'action': 'DISPATCH', 'user_id': 'u',
                        'channel': 'internal', 'details': {'n': n, 'pad': 'x' * pad}}).encode() + b'\n'
            for n in range(count)]


# 函数用途: 以私有权限写入旧热文件。
def _seed(audit, data):
    audit.mkdir(parents=True, exist_ok=True)
    (audit / 'audit.jsonl').write_bytes(data)
    (audit / 'audit.jsonl').chmod(0o600)


# 函数用途: 经生产入口 shared_audit_logger 写一条审计。
def _log(config, number):
    return audit_logger.shared_audit_logger(config).log(LogParams(
        action=AuditAction.DISPATCH, user_id='u', channel='internal', target_type='task', target_id=f'task-{number}'))


# 函数用途: 按轮转回执账顺序返回 (卷名, dev, ino, 字节数)。
def _receipts(audit):
    journal = audit / '.audit-rotations.jsonl'
    rows = [json.loads(line) for line in journal.read_bytes().splitlines()] if journal.exists() else []
    return [(row['volume'], row['dev'], row['ino'], row['bytes']) for row in rows]


# 函数用途: 与验收 oracle 同口径的行身份：(entry_id, 排序紧凑 JSON 的 SHA-256)。
def _key(row):
    return str(row['entry_id']), hashlib.sha256(
        json.dumps(row, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).digest()


# LLM: 复制验收 oracle 的 verify 循环（不导入 bench）：热文件逐行 + 清单 audit 域已封段（路径在 owner 内、含日期目录、
#   全文 SHA-256 一致）的 payload；同身份不同签名记冲突；返回缺失行数、冲突与域记录。
# 函数用途: 核对期望行全部出现在热文件 ∪ 已封段里。
def _oracle(owner, expected):
    manifest = json.loads((owner / 'data' / 'storage-migration' / 'manifest.json').read_text())
    domain = manifest['domains']['audit']
    found, errors = {}, []

    def add(row):
        identity, signature = _key(row)
        if found.setdefault(identity, signature) != signature:
            errors.append('conflicting canonical versions ' + identity)

    hot = owner / 'logs' / 'audit' / 'audit.jsonl'
    if hot.is_file():
        for line in hot.read_bytes().splitlines():
            if line.strip():
                add(json.loads(line))
    for segment in domain.get('sealed_segments', []):
        path = (owner / segment['relative_path']).resolve()
        if (not path.is_relative_to(owner.resolve()) or not path.is_file()
                or not any(_DATE.fullmatch(part) for part in path.relative_to(owner.resolve()).parts)):
            errors.append('invalid segment')
            continue
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != segment['sha256']:
            errors.append('segment hash')
        for raw in data.splitlines():
            row = json.loads(raw)
            add(row.get('payload', row))
    missing = sum(1 for identity, signature in expected.items() if found.get(identity) != signature)
    return missing, errors, domain


# 函数用途: 只推进 audit 域若干片（真实协调器 + 真实 audit 步骤），返回最后的域记录。
def _migrate(owner, slices):
    for _ in range(slices):
        sm.update_manifest(owner, lambda data: data.update(cursor={'next_domain': 'audit'}))
        sm.run_storage_migration_slice(owner, max_rows=128, max_bytes=64 * 1024, slice_seconds=600, cpu_budget=1.0)
    return sm.read_manifest(owner)['domains'].get('audit', {})


# 函数用途: 推进 audit 域直到报告 verified 且覆盖到快照末尾。
def _until_verified(owner):
    for _ in range(400):
        domain = _migrate(owner, 1)
        if domain.get('state') == 'verified' and domain.get('source_highwater') == domain.get('snapshot_end'):
            return domain
    raise AssertionError(f'audit domain never verified: {domain}')


# LLM: 只在两类回执写入期间按计划注入：'short' 只写一半（正数短写），'fail' 抛 ENOSPC；计划用完后照常写。
# 函数用途: 给首行隔离回执（q）与轮转回执（r）的写入安装短写/失败计划。
def _receipt_write_faults(monkeypatch, plans):
    active = [None]
    real_write = os.write
    for name, kind in (('_quarantine_first_line', 'q'), ('_append_rotation_receipt', 'r')):
        real = getattr(audit_logger.AuditLogger, name)

        def wrapper(self, *args, _real=real, _kind=kind):
            active[0] = _kind
            try:
                return _real(self, *args)
            finally:
                active[0] = None

        monkeypatch.setattr(audit_logger.AuditLogger, name, wrapper)

    def faulty_write(descriptor, data):
        plan = plans.get(active[0]) if active[0] else None
        action = plan.pop(0) if plan else None
        if action == 'short':
            return real_write(descriptor, bytes(data)[:max(1, len(data) // 2)])
        if action == 'fail':
            raise OSError(errno.ENOSPC, 'injected: no space for the rest of the receipt')
        return real_write(descriptor, data)

    monkeypatch.setattr(audit_logger.os, 'write', faulty_write)


# 函数用途: 模拟进程重启：丢弃进程内共享写者与协调器的进程内状态。
def _restart():
    audit_logger._SHARED_LOGGERS.clear()
    for state in (sm._STARTED, sm._SOURCE_SIGNATURES, sm._PAUSED, sm._QUIET, sm._MANIFEST_CACHE, sm._CAUGHT_UP):
        state.clear()


def test_production_writer_rotates_a_previous_day_file_past_a_bad_first_line(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_BYTES', 1024)  # 字节边界按比例缩小
    owner, config, audit = _owner(tmp_path)
    legacy = b'{torn first line\n' + b''.join(_rows(20, _OLD))
    _seed(audit, legacy)
    info = (audit / 'audit.jsonl').stat()

    entry = _log(config, 1)

    # 旧代码：生产写者不带根，轮转不可达；即使带根，坏首行也永远挡住轮转。
    assert (audit / 'audit-2024-01-01.jsonl').read_bytes() == legacy
    assert [json.loads(line)['entry_id'] for line in (audit / 'audit.jsonl').read_bytes().splitlines()] == [entry.entry_id]
    assert _receipts(audit) == [('audit-2024-01-01.jsonl', info.st_dev, info.st_ino, len(legacy))]
    [quarantine] = (audit / '.audit-quarantine').iterdir()
    receipt = json.loads(quarantine.read_text())
    assert base64.b64decode(receipt['raw_b64']) == b'{torn first line'
    assert (receipt['dev'], receipt['ino'], receipt['offset']) == (info.st_dev, info.st_ino, 0)


def test_bad_first_line_is_quarantined_once_and_rotation_proceeds(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_BYTES', 1024)
    owner, config, audit = _owner(tmp_path)
    legacy = b'not json\n' + b''.join(_rows(20, _OLD))
    _seed(audit, legacy)
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_ENTRIES', 0)  # 暂无空闲卷名：轮转到不了改名
    for number in range(3):
        audit_logger._SHARED_LOGGERS.clear()  # 每次都像新进程一样重读首行
        _log(config, number)
    assert len(list((audit / '.audit-quarantine').iterdir())) == 1
    assert (audit / 'audit.jsonl').read_bytes().startswith(legacy) and _receipts(audit) == []
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_ENTRIES', 128)
    audit_logger._SHARED_LOGGERS.clear()
    _log(config, 3)
    # 同一文件身份仍只有一份隔离回执；原字节不改写，随轮转原样进入封存卷。
    assert len(list((audit / '.audit-quarantine').iterdir())) == 1
    [(name, _dev, _ino, _size)] = _receipts(audit)
    assert (audit / name).read_bytes().startswith(legacy)


def test_root_level_audit_file_rotates_without_waiting_on_its_own_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_BYTES', 1024)
    root = tmp_path.resolve()
    writer = audit_logger.AuditLogger(SimpleNamespace(audit_log_path='audit_log.jsonl', audit_enabled=True), root=root)
    legacy = b''.join(_rows(20, _OLD))
    writer._audit_file.write_bytes(legacy)
    writer._audit_file.chmod(0o600)
    done = []
    worker = threading.Thread(target=lambda: done.append(writer.log(LogParams(
        action=AuditAction.DISPATCH, user_id='u', channel='internal', target_type='task', target_id='t'))), daemon=True)
    worker.start()
    worker.join(10)
    # 6c673e7：根目录审计文件持有的就是同名 .lock，轮转再阻塞加同一把锁会在写路径上永久等待。
    assert done, 'audit write is still waiting on its own lock'
    assert (root / 'audit_log-2024-01-01.jsonl').read_bytes() == legacy


def test_cleanup_deletes_an_expired_volume_after_a_large_legacy_file_rotates(tmp_path):
    owner, config, audit = _owner(tmp_path)
    _seed(audit, b''.join(_rows(17 * 1024, _OLD, pad=960)))
    assert (audit / 'audit.jsonl').stat().st_size > 16 * 1024 * 1024
    entry = _log(config, 1)

    query = AuditQuery(config, root=owner, runtime_audit_path=config.audit_log_path)
    # 旧代码：热文件不轮转，清理拒绝超过 16 MiB 的活动文件（OSError: audit retention byte budget exceeded）。
    assert query.cleanup_old_entries(days=30) == 1
    assert not (audit / 'audit-2024-01-01.jsonl').exists()
    assert [json.loads(line)['entry_id'] for line in (audit / 'audit.jsonl').read_bytes().splitlines()] == [entry.entry_id]


def test_rotations_during_the_backlog_keep_every_row_in_hot_or_sealed_across_a_crash_mid_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_BYTES', 16 * 1024)  # 字节边界按比例缩小
    clock = [datetime(2026, 11, 10, 12, tzinfo=timezone.utc).timestamp()]
    monkeypatch.setattr(audit_logger.time, 'time', lambda: clock[0])
    owner, config, audit = _owner(tmp_path)
    legacy = _rows(4000, _OLD, pad=200)  # 50+ MB 旧单体的缩比：约 1.4 MB、4000 行
    _seed(audit, b''.join(legacy))
    expected = dict(_key(json.loads(line)) for line in legacy)
    numbers = iter(range(10_000))

    # 函数用途: 写满一天（超过字节边界）并穿插迁移片；下一天的首写即按原合同轮转。
    def one_day(count=70):
        for index in range(count):
            expected.update([_key(_log(config, next(numbers)).to_dict())])
            if index % 25 == 0:
                _migrate(owner, 1)
        clock[0] += _DAY

    # 积压封到一部分后写者开始轮转：首写封存整份旧文件，之后每跨一天轮转一次，期间迁移继续推进。
    domain = _migrate(owner, 3)
    assert domain['state'] == 'copying' and 0 < domain['source_highwater'] < len(b''.join(legacy))
    for _day in range(3):
        one_day()
    expected.update([_key(_log(config, next(numbers)).to_dict())])
    assert len(_receipts(audit)) == 4
    domain = _until_verified(owner)
    missing, errors, domain = _oracle(owner, expected)
    assert (missing, errors) == (0, [])
    generation = domain['source_generation']

    # 写者在回执落盘后、改名前崩溃；重启后迁移先跑（回执未兑现，热文件仍是原 inode，照常续封）。
    one_day()
    real = audit_logger.AuditLogger._append_rotation_receipt

    def crash_after_receipt(self, parent_fd, segment, info):
        real(self, parent_fd, segment, info)
        raise _CrashAfterReceipt()

    monkeypatch.setattr(audit_logger.AuditLogger, '_append_rotation_receipt', crash_after_receipt)
    before = len(_receipts(audit))
    with pytest.raises(_CrashAfterReceipt):
        _log(config, next(numbers))
    assert len(_receipts(audit)) == before + 1
    monkeypatch.setattr(audit_logger.AuditLogger, '_append_rotation_receipt', real)
    _restart()
    domain = _until_verified(owner)
    missing, errors, domain = _oracle(owner, expected)
    assert (missing, errors) == (0, []) and domain['source_generation'] == generation

    # 写者重启后重做这次轮转（同一前任的第二条回执），迁移接续到 verified：代次不变，旧行与新行都在。
    one_day(20)
    assert len(_receipts(audit)) == before + 2
    domain = _until_verified(owner)
    missing, errors, domain = _oracle(owner, expected)
    assert (missing, errors) == (0, []) and domain['source_generation'] == generation
    assert not domain.get('last_error')


def test_a_volume_rotated_before_the_first_migration_slice_is_sealed_by_the_audit_step(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_BYTES', 16 * 1024)
    owner, config, audit = _owner(tmp_path)
    legacy = _rows(2000, _OLD, pad=200)
    _seed(audit, b''.join(legacy))
    expected = dict(_key(json.loads(line)) for line in legacy)
    # 升级后首写先于迁移首片：整份旧文件已改名为卷，热文件里只剩新行。
    expected.update([_key(_log(config, number).to_dict()) for number in range(5)])
    assert len(_receipts(audit)) == 1

    _until_verified(owner)
    # 6c673e7：本域首片从回执账尾开始，卷里的 2000 行既不在热文件也不在已封段。
    missing, errors, _domain = _oracle(owner, expected)
    assert (missing, errors) == (0, [])


def test_short_receipt_writes_are_completed_and_an_incomplete_receipt_never_renames(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_BYTES', 1024)
    owner, config, audit = _owner(tmp_path)
    legacy = b'{torn first line\n' + b''.join(_rows(20, _OLD))
    _seed(audit, legacy)
    _receipt_write_faults(monkeypatch, {'q': ['short', 'fail', 'short'], 'r': ['short', 'fail', 'short']})
    quarantine = audit / '.audit-quarantine'

    # 第 1 次：隔离回执写一半后失败 -> 残缺文件删除、不改名。
    _log(config, 1)
    assert list(quarantine.iterdir()) == [] and _receipts(audit) == [] and not list(audit.glob('audit-*.jsonl'))
    # 第 2 次：隔离回执短写后续写完整；轮转回执写一半后失败 -> 账截回原长度、不改名。
    _log(config, 2)
    [receipt] = quarantine.iterdir()
    assert base64.b64decode(json.loads(receipt.read_text())['raw_b64']) == b'{torn first line'
    assert (audit / '.audit-rotations.jsonl').read_bytes() == b'' and not list(audit.glob('audit-*.jsonl'))
    # 第 3 次：轮转回执短写后续写完整，然后才改名。bce31b8：短写被忽略，半行回执也照样改名。
    info = (audit / 'audit.jsonl').stat()
    _log(config, 3)
    [(name, dev, ino, size)] = _receipts(audit)
    assert (dev, ino, size) == (info.st_dev, info.st_ino, info.st_size)
    assert (audit / name).read_bytes().startswith(legacy) and len(list(quarantine.iterdir())) == 1


def test_a_failed_rotation_receipt_keeps_every_row_in_hot_or_sealed_also_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_logger, 'STORAGE_LANE_SLICE_BYTES', 16 * 1024)
    owner, config, audit = _owner(tmp_path)
    legacy = _rows(1200, _OLD, pad=200)
    _seed(audit, b''.join(legacy))
    expected = dict(_key(json.loads(line)) for line in legacy)
    _receipt_write_faults(monkeypatch, {'r': ['short', 'fail']})
    _migrate(owner, 2)

    expected.update([_key(_log(config, 0).to_dict())])
    # 轮转回执没写完整：不改名，旧文件仍是活动文件（bce31b8：半行回执被读端丢弃，卷却已改名）。
    assert _receipts(audit) == [] and not list(audit.glob('audit-*.jsonl'))
    expected.update([_key(_log(config, 1).to_dict())])
    assert len(_receipts(audit)) == 1
    _until_verified(owner)
    assert _oracle(owner, expected)[:2] == (0, [])
    _restart()
    _until_verified(owner)
    assert _oracle(owner, expected)[:2] == (0, [])
