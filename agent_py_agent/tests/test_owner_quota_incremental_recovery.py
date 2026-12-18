# LLM: 只在临时owner执行真实配额锁、扫描与文件变更；禁用旧整树入口来证明冷启动不阻塞。
# 模块用途: 验证增量配额的预算、预留、异常结算和崩溃恢复。
import errno
import json
import os
import shutil
import stat
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.user_space import owner_quota as quota


# LLM: API缺失用功能断言失败，不以ImportError冒充业务红测。
# 函数用途: 取得真实分片对账入口。
def _reconcile(root, **options):
    operation = getattr(quota, 'reconcile_owner_quota_slice', None)
    assert callable(operation), 'bounded quota reconciliation is missing'
    return operation(root, **options)


@pytest.mark.parametrize('empty', [False, True])
def test_declared_directory_retirement_keeps_exact_large_owner_baseline(tmp_path, empty):
    retired = tmp_path / 'retired'
    retired.mkdir()
    leaf = retired / 'old.json'
    if not empty:
        leaf.write_bytes(b'old-data')
    for number in range(160):
        (tmp_path / f'payload-{number}').write_bytes(b'x')
    for _ in range(16):
        report = _reconcile(tmp_path, max_entries=128, max_ms=1000)
        if report['complete']:
            break
    assert report['complete']
    target = tmp_path / 'next'
    enforcer = quota.OwnerQuotaEnforcer(tmp_path, max_bytes=1024 * 1024)
    with enforcer.admission() as admission:
        changes = [quota.OwnerQuotaChange(retired, 0, append=True)]
        if not empty:
            changes.append(quota.OwnerQuotaChange(leaf, 0, append=True))
        admission.check(changes)
        if not empty:
            leaf.unlink()
        retired.rmdir()
        admission.check([quota.OwnerQuotaChange(target, 4)])
        target.write_bytes(b'next')
    ledger = quota._read_quota_ledger(tmp_path)
    assert ledger['usage_authoritative'] and ledger['dirty_since'] is None
    assert ledger['used_bytes'] == 164 and ledger['inode_count'] == 161
    assert 'retired' not in ledger['reconcile_cursor']['dir_stamps']
    assert quota.owner_logical_usage_bytes(tmp_path, exact=True) == 164


def test_declaring_directory_alone_does_not_hide_undeclared_child_deletions(tmp_path):
    retired = tmp_path / 'retired'
    retired.mkdir()
    leaf = retired / 'undeclared.json'
    leaf.write_bytes(b'old-data')
    for number in range(160):
        (tmp_path / f'payload-{number}').write_bytes(b'x')
    for _ in range(16):
        report = _reconcile(tmp_path, max_entries=128, max_ms=1000)
        if report['complete']:
            break
    assert report['complete']
    enforcer = quota.OwnerQuotaEnforcer(tmp_path, max_bytes=1024 * 1024)
    with enforcer.admission() as admission:
        admission.check([quota.OwnerQuotaChange(retired, 0, append=True)])
        leaf.unlink()
        retired.rmdir()
        with pytest.raises(quota.OwnerQuotaUnavailable):
            admission.check([quota.OwnerQuotaChange(tmp_path / 'next', 4)])
    ledger = quota._read_quota_ledger(tmp_path)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor']['ledger_revision'] < ledger['revision']
    with pytest.raises(quota.OwnerQuotaUnavailable):
        with enforcer.reserve([quota.OwnerQuotaChange(tmp_path / 'next', 4)]):
            pytest.fail('未声明删除不能使下一次增长获得准入')
    assert not (tmp_path / 'next').exists()


# LLM: 最多两项预算必须多拍完成，硬链接按路径计费且不跟随外部链接。
# 函数用途: 验证有界扫描与持久游标及最终统计。
def test_quota_reconcile_is_bounded_and_persistent(tmp_path):
    (tmp_path / 'nested').mkdir()
    for n in range(7):
        (tmp_path / 'nested' / str(n)).write_bytes(b'abc')
    (tmp_path / 'outside').symlink_to('/dev/null')
    reports = [_reconcile(tmp_path, max_entries=2, max_ms=1000)]
    for _ in range(30):
        if reports[-1]['complete']:
            break
        reports.append(_reconcile(tmp_path, max_entries=2, max_ms=1000))
    assert reports[0]['complete'] is False
    assert all(row['scanned_entries'] <= 2 for row in reports)
    assert reports[-1]['complete'] and reports[-1]['used_bytes'] == 21
    ledger = json.loads((tmp_path / '.owner-quota-ledger.json').read_text())
    assert ledger['inode_count'] == 7 and ledger['schema_generation'] == 1
    assert ledger['reconcile_cursor']['complete'] is True


# LLM: 旧整树扫描被禁止；小owner仍能真实写入并结算准确字节。
# 函数用途: 证明准入不再调用os.walk/native find热入口。
def test_quota_cold_write_never_calls_full_tree_usage(tmp_path, monkeypatch):
    target = tmp_path / 'new'
    with quota.OwnerQuotaEnforcer(tmp_path, max_bytes=10).reserve([quota.OwnerQuotaChange(target, 8)]):
        ledger = json.loads((tmp_path / '.owner-quota-ledger.json').read_text())
        assert ledger['reserved_bytes'] == 8 and ledger['reservations']
        target.write_bytes(b'12345678')
    ledger = json.loads((tmp_path / '.owner-quota-ledger.json').read_text())
    assert ledger['used_bytes'] == 8 and ledger['reserved_bytes'] == 0 and not ledger['reservations']


# LLM: 失败可能已完成部分落盘，不能只按异常把预留当作零副作用撤销。
# 函数用途: 验证异常后按实际字节commit_delta。
def test_quota_partial_write_exception_settles_actual_delta(tmp_path):
    target = tmp_path / 'partial'
    with pytest.raises(OSError):
        with quota.OwnerQuotaEnforcer(tmp_path, max_bytes=20).reserve([quota.OwnerQuotaChange(target, 10)]):
            target.write_bytes(b'123')
            raise OSError('after partial write')
    ledger = json.loads((tmp_path / '.owner-quota-ledger.json').read_text())
    assert ledger['used_bytes'] == 3 and ledger['reserved_bytes'] == 0


# LLM: 超预算目录的未知用量不得授予增长；非增长修复仍有出口。
# 函数用途: 验证大冷目录快速拒绝与过额缩减。
def test_quota_large_cold_owner_refuses_growth_without_full_scan(tmp_path, monkeypatch):
    for n in range(160):
        (tmp_path / str(n)).write_bytes(b'x')
    enforcer = quota.OwnerQuotaEnforcer(tmp_path, max_bytes=10000)
    with pytest.raises(quota.OwnerQuotaUnavailable):
        with enforcer.reserve([quota.OwnerQuotaChange(tmp_path / 'new', 1)]):
            pytest.fail('unknown usage permitted growth')
    with enforcer.reserve([quota.OwnerQuotaChange(tmp_path / '0', 0)]):
        (tmp_path / '0').write_bytes(b'')


# LLM: 更高代际账本不得覆盖；损坏账本也不能重置为零。
# 函数用途: 验证持久账本的R1与损坏关闭式拒绝。
@pytest.mark.parametrize('raw', ['{"schema_generation":2}', '{broken'])
def test_quota_invalid_ledger_is_not_reset(tmp_path, raw):
    path = tmp_path / '.owner-quota-ledger.json'
    path.write_text(raw)
    with pytest.raises((quota.OwnerQuotaUnavailable, RuntimeError, ValueError)):
        _reconcile(tmp_path, max_entries=2, max_ms=10)
    assert path.read_text() == raw


# LLM: 显式结算后退出context不可再计一次差额。
# 函数用途: 验证commit_delta可重入调用的幂等性。
def test_quota_explicit_settlement_is_idempotent(tmp_path):
    target = tmp_path / 'a'
    with quota.OwnerQuotaEnforcer(tmp_path, max_bytes=20).admission() as admission:
        admission.check([quota.OwnerQuotaChange(target, 5)])
        target.write_bytes(b'12345')
        admission.commit_delta()
    assert json.loads((tmp_path / '.owner-quota-ledger.json').read_text())['used_bytes'] == 5


# LLM: 多次检查必须以最后鲜活快照为账本基线，不能重复加前次已写字节。
# 函数用途: 验证同一准入里分阶段写入的最终准确计数。
def test_quota_repeated_check_does_not_double_count(tmp_path):
    first, second = tmp_path / 'a', tmp_path / 'b'
    with quota.OwnerQuotaEnforcer(tmp_path, max_bytes=20).admission() as admission:
        admission.check([quota.OwnerQuotaChange(first, 3)])
        first.write_bytes(b'123')
        admission.check([quota.OwnerQuotaChange(second, 4)])
        second.write_bytes(b'1234')
    assert json.loads((tmp_path / '.owner-quota-ledger.json').read_text())['used_bytes'] == 7


# LLM: 配额控制账不是用户可用的免费payload写口。
# 函数用途: 验证结构化用户写入不能覆盖账本或原配额锁。
@pytest.mark.parametrize('name', ['.owner-quota-ledger.json', '.owner-quota.lock'])
def test_quota_control_metadata_is_not_a_payload_target(tmp_path, name):
    with pytest.raises((ValueError, quota.OwnerQuotaUnavailable)):
        with quota.OwnerQuotaEnforcer(tmp_path, max_bytes=20).reserve([quota.OwnerQuotaChange(tmp_path / name, 5)]):
            pytest.fail('quota metadata permitted as free payload')


# LLM: 清理过期预留前必须完成新扫描；进程重启无法复用旧生成器。
# 函数用途: 验证遗留预留与游标丢失后的重新扫描、字节回收。
def test_quota_orphan_reservation_recovered_only_after_complete_scan(tmp_path):
    (tmp_path / 'data').write_bytes(b'hello')
    _reconcile(tmp_path, max_entries=1, max_ms=1000)
    path = tmp_path / '.owner-quota-ledger.json'
    ledger = json.loads(path.read_text())
    ledger.update(reservations={'dead': {'bytes': 100, 'expires_at': 1}}, reserved_bytes=100)
    path.write_text(json.dumps(ledger))
    for value in quota._QUOTA_SCANS.values():
        value['iterator'].close()
    quota._QUOTA_SCANS.clear()
    result = _reconcile(tmp_path, max_entries=1, max_ms=1000)
    assert result['complete'] is False
    assert json.loads(path.read_text())['reserved_bytes'] == 100
    for _ in range(20):
        result = _reconcile(tmp_path, max_entries=1, max_ms=1000)
        if result['complete']:
            break
    assert result['complete'] and result['used_bytes'] == 5
    assert json.loads(path.read_text())['reserved_bytes'] == 0


# LLM: inode_count必须在commit时更新，不能把上次扫描计数冒充当前账。
# 函数用途: 验证新增和删除文件的即时inode结算。
def test_quota_inode_count_tracks_committed_creation_and_removal(tmp_path):
    target = tmp_path / 'a'
    enforcer = quota.OwnerQuotaEnforcer(tmp_path, max_bytes=20)
    with enforcer.reserve([quota.OwnerQuotaChange(target, 3)]):
        target.write_bytes(b'123')
    ledger = tmp_path / '.owner-quota-ledger.json'
    assert json.loads(ledger.read_text())['inode_count'] == 1
    with enforcer.reserve([quota.OwnerQuotaChange(target, None)]):
        target.unlink()
    assert json.loads(ledger.read_text())['inode_count'] == 0


# LLM: 硬链接逐路径计费但原地扩写会影响多个别名，不允许只预留一个路径的增量。
# 函数用途: 验证多链接目标增长被明确拒绝。
def test_quota_hardlinked_growth_does_not_underreserve(tmp_path, monkeypatch):
    import os
    target = tmp_path / 'a'
    target.write_bytes(b'12')
    original = type(target).stat

    # LLM: 本机link系统调用明确EPERM；只替换目标的nlink元数据，不替换配额判定或结算。
    # 函数用途: 为拒绝分支提供双链接文件元数据，真实硬链接行为仍需外部车道复核。
    def linked_stat(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if path == target:
            fields = list(info)
            fields[3] = 2
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(type(target), 'stat', linked_stat)
    with pytest.raises(quota.OwnerQuotaUnavailable):
        with quota.OwnerQuotaEnforcer(tmp_path, max_bytes=9).reserve([quota.OwnerQuotaChange(target, 5)]):
            pytest.fail('hardlink aliases were not charged')


# LLM: 多owner缓存必须有界且按LRU关闭淘汰迭代器；两个owner不能相互淘汰。
# 函数用途: 验证配置容量加一个owner到来后最早扫描栈被关闭。
@pytest.mark.parametrize("capacity", [16, 24])
def test_quota_scan_cache_evicts_and_closes_previous_stack(tmp_path, monkeypatch, capacity):
    # 隔离原容量配置而非替换扫描器；验证默认下限与并发owner扩容都按真实LRU关闭。
    monkeypatch.setattr(quota.cache_capacity, "_SLOTS", dict(quota.cache_capacity._SLOTS))
    quota.cache_capacity.configure_from_config(SimpleNamespace(gateway_owner_inflight_limit=capacity))
    for value in quota._QUOTA_SCANS.values():
        value['iterator'].close()
    quota._QUOTA_SCANS.clear()
    first, second = tmp_path / 'one', tmp_path / 'two'
    for root in (first, second):
        (root / 'nested' / 'deep').mkdir(parents=True)
        (root / 'nested' / 'deep' / 'data').write_bytes(b'abc')
    _reconcile(first, max_entries=1, max_ms=1000)
    old = next(value['iterator'] for key, value in quota._QUOTA_SCANS.items() if key[1] == str(first))
    _reconcile(second, max_entries=1, max_ms=1000)
    assert old.gi_frame is not None
    for index in range(capacity - 1):
        root = tmp_path / f'extra-{index}'
        root.mkdir()
        (root / 'data').write_bytes(b'x')
        _reconcile(root, max_entries=1, max_ms=1000)
    assert len(quota._QUOTA_SCANS) == capacity
    assert old.gi_frame is None


# LLM: 深度截断仍关闭式失败；子目录打开/列目录故障按 12-18 自愈合同跳过该子树、记 quota_unlistable，
#   但本轮不是完整测量：总量保持脏、旧预留不回收；扫描栈都须释放，故障消失后下一轮量到真实大小。
# 函数用途: 验证不完整对账不发布干净总量、不清除旧预留。
@pytest.mark.parametrize('failure', ['depth', 'open', 'list'])
def test_quota_scan_error_keeps_reservation_and_closes_stack(tmp_path, monkeypatch, failure):
    _reconcile(tmp_path, max_entries=1, max_ms=1000)
    path = tmp_path / '.owner-quota-ledger.json'
    ledger = json.loads(path.read_text())
    ledger.update(reservations={'dead': {'bytes': 5, 'expires_at': 1}}, reserved_bytes=5,
                  revision=ledger['revision'] + 1)
    path.write_text(json.dumps(ledger))
    if failure == 'depth':
        directory = tmp_path
        for _ in range(66):
            directory = directory / 'd'
            directory.mkdir()
        (directory / 'data').write_bytes(b'abc')
        with pytest.raises((quota.OwnerQuotaUnavailable, PermissionError)):
            _reconcile(tmp_path, max_entries=1000, max_ms=1000)
        assert json.loads(path.read_text()) == ledger
        assert all(key[1] != str(tmp_path) for key in quota._QUOTA_SCANS)
        return
    (tmp_path / 'top.bin').write_bytes(b'abc')
    (tmp_path / 'bad').mkdir()
    (tmp_path / 'bad' / 'inside.bin').write_bytes(b'x' * 7)
    if failure == 'open':
        original = quota.open_directory_beneath

        # LLM: 只在真实遍历将进入子目录时注入EACCES，不替换扫描结果或账本。
        # 函数用途: 模拟中途权限故障。
        def denied(root, parts, **kwargs):
            if parts == ('bad',):
                raise PermissionError(errno.EACCES, 'directory denied')
            return original(root, parts, **kwargs)

        monkeypatch.setattr(quota, 'open_directory_beneath', denied)
        code = 'EACCES'
    else:
        original = quota._quota_scandir
        bad = (tmp_path / 'bad').stat()

        # 函数用途: 目录能打开、但读目录项时报EIO（坏盘块），只对 bad 注入。
        def unreadable(descriptor):
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) == (bad.st_dev, bad.st_ino):
                raise OSError(errno.EIO, 'directory read failed')
            return original(descriptor)

        monkeypatch.setattr(quota, '_quota_scandir', unreadable)
        code = 'EIO'
    result = _reconcile(tmp_path, max_entries=1000, max_ms=1000)
    after = json.loads(path.read_text())
    assert result['complete'] is True
    assert result['cursor']['unlistable'] == [{'path': 'bad', 'reason': f'quota_unlistable:{code}'}]
    assert after['reconcile_cursor']['unlistable'] == result['cursor']['unlistable']
    assert after['reservations'] == ledger['reservations'] and after['reserved_bytes'] == ledger['reserved_bytes']
    assert all(key[1] != str(tmp_path) for key in quota._QUOTA_SCANS)
    assert after['reconcile_cursor']['metadata_invalidated'] is True
    assert after['reconcile_cursor']['metadata_complete'] is False
    assert after['dirty_since'] is not None and after['usage_authoritative'] is False
    assert after['used_bytes'] == 3
    monkeypatch.undo()
    healed = _reconcile(tmp_path, max_entries=1000, max_ms=1000)
    final = json.loads(path.read_text())
    assert healed['complete'] is True and 'unlistable' not in healed['cursor']
    assert healed['used_bytes'] == final['used_bytes'] == 10
    assert final['dirty_since'] is None and final['usage_authoritative'] is True
    assert final['reservations'] == {} and final['reserved_bytes'] == 0


# LLM: 宿主子树（compact/、data/governance_reviews/）照常计费、只是不建目录行；它列不了时本轮同样少计，
#   不能因“宿主子树不作废目录表”而把少计的总量发布成干净权威值，也不能回收旧预留。
# 函数用途: 复现宿主子树不可列时整轮完成即发布干净总量的少计。
@pytest.mark.parametrize('host_parts', [('compact',), ('data', 'governance_reviews')])
def test_unlistable_host_subtree_keeps_total_dirty_until_measured(tmp_path, monkeypatch, host_parts):
    host = tmp_path.joinpath(*host_parts)
    host.mkdir(parents=True)
    host.joinpath('kept.bin').write_bytes(b'h' * 8)
    (tmp_path / 'top.bin').write_bytes(b'ab')
    first = _reconcile(tmp_path, max_entries=1000, max_ms=1000)
    assert first['complete'] is True and first['used_bytes'] == 10
    path = tmp_path / '.owner-quota-ledger.json'
    ledger = json.loads(path.read_text())
    ledger.update(reservations={'dead': {'bytes': 5, 'expires_at': 1}}, reserved_bytes=5,
                  revision=ledger['revision'] + 1)
    path.write_text(json.dumps(ledger))
    original = quota.open_directory_beneath

    # 函数用途: 只对宿主子树目录注入EACCES。
    def denied(root, parts, **kwargs):
        if parts == host_parts:
            raise PermissionError(errno.EACCES, 'directory denied')
        return original(root, parts, **kwargs)

    monkeypatch.setattr(quota, 'open_directory_beneath', denied)
    result = _reconcile(tmp_path, max_entries=1000, max_ms=1000)
    after = json.loads(path.read_text())
    assert result['complete'] is True
    assert result['cursor']['unlistable'] == [{'path': '/'.join(host_parts), 'reason': 'quota_unlistable:EACCES'}]
    assert after['used_bytes'] == 2
    assert after['dirty_since'] is not None and after['usage_authoritative'] is False
    assert after['reservations'] == ledger['reservations'] and after['reserved_bytes'] == ledger['reserved_bytes']
    assert all(key[1] != str(tmp_path) for key in quota._QUOTA_SCANS)
    monkeypatch.undo()
    healed = _reconcile(tmp_path, max_entries=1000, max_ms=1000)
    final = json.loads(path.read_text())
    assert healed['complete'] is True and 'unlistable' not in healed['cursor']
    assert final['used_bytes'] == 10
    assert final['dirty_since'] is None and final['usage_authoritative'] is True
    assert final['reservations'] == {}


# LLM: 发布前漂移清点补扫走过之后才出现的子树；其中宿主子树列不了时少计，补扫结果不能当作完整子树并入总量。
# 函数用途: 验证补扫遇到不可列的宿主子树返回None（本轮置脏），故障消失后补扫量到真实大小。
def test_drift_subtree_with_unlistable_host_dir_is_not_complete(tmp_path, monkeypatch):
    host = tmp_path / 'data' / 'governance_reviews'
    host.mkdir(parents=True)
    host.joinpath('kept.bin').write_bytes(b'h' * 8)
    (tmp_path / 'data' / 'plain.bin').write_bytes(b'ab')

    def drain(iterator):
        while True:
            try:
                next(iterator)
            except StopIteration as stop:
                return stop.value

    original = quota.open_directory_beneath

    # 函数用途: 只对宿主子树目录注入EACCES。
    def denied(root, parts, **kwargs):
        if parts == ('data', 'governance_reviews'):
            raise PermissionError(errno.EACCES, 'directory denied')
        return original(root, parts, **kwargs)

    monkeypatch.setattr(quota, 'open_directory_beneath', denied)
    assert drain(quota._scan_new_quota_subtree(tmp_path, 'data')) is None
    monkeypatch.undo()
    used, inodes, _rows = drain(quota._scan_new_quota_subtree(tmp_path, 'data'))
    assert (used, inodes) == (10, 2)


# LLM: 冷续扫从持久续点逐层下钻；续点所在的子目录在两片之间变得打不开时，同样按 quota_unlistable 跳过整棵，
#   不能因续扫的逐层定位而让这一户每片都抛错直到游标过期。
# 函数用途: 验证冷续扫进入已不可列的子目录时本片照常完成、记原因并置脏，故障消失后量到真实大小。
def test_cold_resume_into_directory_that_became_unlistable(tmp_path, monkeypatch):
    for idx in range(6):
        sub = tmp_path / 'a' / f'b{idx}'
        sub.mkdir(parents=True)
        (sub / 'f.bin').write_bytes(b'x' * 3)
    (tmp_path / 'z.bin').write_bytes(b'zz')
    first = _reconcile(tmp_path, max_entries=4, max_ms=1000)
    assert not first['complete'] and first['cursor']['last_relpath'].startswith('a/b')
    _r7_clear_scans()
    original = quota.open_directory_beneath

    # 函数用途: 只对续点所在的子目录 a 注入EACCES。
    def denied(root, parts, **kwargs):
        if parts == ('a',):
            raise PermissionError(errno.EACCES, 'directory denied')
        return original(root, parts, **kwargs)

    monkeypatch.setattr(quota, 'open_directory_beneath', denied)
    result = _reconcile(tmp_path, max_entries=1000, max_ms=1000)
    ledger = _r7_ledger(tmp_path)
    assert result['complete'] is True
    assert result['cursor']['unlistable'] == [{'path': 'a', 'reason': 'quota_unlistable:EACCES'}]
    assert ledger['dirty_since'] is not None and ledger['usage_authoritative'] is False
    assert (os.getpid(), str(tmp_path.resolve())) not in quota._QUOTA_SCANS
    monkeypatch.undo()
    healed = _reconcile(tmp_path, max_entries=1000, max_ms=1000)
    assert healed['complete'] is True and 'unlistable' not in healed['cursor']
    assert healed['used_bytes'] == 20 and _r7_ledger(tmp_path)['dirty_since'] is None


# LLM: 两个真实owner交替不能重置epoch；清空缓存模拟新进程仍须恢复原持久路径与部分合计。
# 函数用途: 固定复现A/B各300字节在第二轮完成的收敛合同。
@pytest.mark.parametrize('clear_cache', [False, True])
def test_alternating_owners_resume_and_converge_second_round(tmp_path, clear_cache):
    roots = [tmp_path / name for name in ('A', 'B')]
    for root in roots:
        root.mkdir()
        for index in range(300):
            (root / f'{index:03d}').write_bytes(b'x')
    first = [_reconcile(root, max_entries=256, max_ms=1000) for root in roots]
    assert all(not row['complete'] for row in first)
    if clear_cache:
        for scan in quota._QUOTA_SCANS.values():
            scan['iterator'].close()
        quota._QUOTA_SCANS.clear()
    second = [_reconcile(root, max_entries=256, max_ms=1000) for root in roots]
    for before, result in zip(first, second, strict=True):
        assert result['complete'] is True
        assert result['used_bytes'] == result['inode_count'] == 300
        assert result['cursor']['epoch'] == before['cursor']['epoch']
        assert result['cursor']['scanned'] > before['cursor']['scanned']
        assert result['cursor']['last_relpath'] > before['cursor']['last_relpath']


# LLM: 相对路径顺序包含斜杠与目录同前缀文件，重启后不能重复累计或跳过同前缀子树。
# 函数用途: 验证嵌套目录的字典序恢复与持久部分合计。
def test_restart_cursor_tracks_nested_lexical_paths(tmp_path):
    for name in ('a', 'a-'):
        (tmp_path / name).mkdir()
        (tmp_path / name / 'inside').write_bytes(b'ab')
    (tmp_path / 'a.').write_bytes(b'xyz')
    result = _reconcile(tmp_path, max_entries=2, max_ms=1000)
    epoch = result['cursor']['epoch']
    for _ in range(20):
        if result['complete']:
            break
        for scan in quota._QUOTA_SCANS.values():
            scan['iterator'].close()
        quota._QUOTA_SCANS.clear()
        result = _reconcile(tmp_path, max_entries=2, max_ms=1000)
        assert result['cursor']['epoch'] == epoch
    assert result['complete']
    assert (result['used_bytes'], result['inode_count']) == (7, 3)


# LLM: 排序准备也必须可暂停，不能先枚举完整大目录再假称只扫描一个项；每次原始枚举都有预算。
# 函数用途: 统计真实scandir取项，复现小预算背后的无界排序工作。
def test_sort_preparation_is_budgeted_and_resumable(tmp_path, monkeypatch):
    for index in range(1400):
        (tmp_path / f'{index:04d}').write_bytes(b'x')
    original = quota._quota_scandir
    visited = []

    # LLM: 包装真实scandir且保留context退出关闭；不篡改顺序或扫描结果。
    # 类用途: 精确记录排序准备实际读取多少目录项。
    class CountingScan:
        # LLM: 只保存真实迭代器，关闭仍交原context负责。
        # 函数用途: 初始化取项计数器。
        def __init__(self, fd):
            self.scan = original(fd)

        # LLM: 返回惰性包装器，不预先枚举整个目录。
        # 函数用途: 进入真实扫描context。
        def __enter__(self):
            self.scan.__enter__()
            return self

        # LLM: 关闭真实scandir，异常也不能泄漏FD。
        # 函数用途: 退出扫描context。
        def __exit__(self, *args):
            return self.scan.__exit__(*args)

        # LLM: 迭代不创建任何额外目录内容。
        # 函数用途: 返回自身迭代协议。
        def __iter__(self):
            return self

        # LLM: 每次仅转发一个真实目录项并记账，不替换业务元数据。
        # 函数用途: 观察实际枚举工作量。
        def __next__(self):
            entry = next(self.scan)
            visited.append(entry.name)
            return entry

    monkeypatch.setattr(quota, '_quota_scandir', CountingScan)
    first = _reconcile(tmp_path, max_entries=1, max_ms=1000)
    assert len(visited) <= 1024
    assert first['complete'] is False and first['scanned_entries'] <= 1
    assert first['enumerated_entries'] == len(visited)
    second = _reconcile(tmp_path, max_entries=256, max_ms=1000)
    assert second['cursor']['epoch'] == first['cursor']['epoch']
    assert second['cursor']['scanned'] > first['cursor']['scanned']


# LLM: 大目录排序准备阶段若发生跨进程重启或LRU缓存淘汰，必须从持久prep状态有界继续推进并最终收敛。
# 函数用途: 覆盖1400文件每片清缓存（含透明scandir枚举预算守恒）及17个owner超过LRU容量的完整收敛合同。
@pytest.mark.parametrize("cookie_block", [None, 1363], ids=["native", "linux-buffered-cookie"])
def test_large_directory_sort_preparation_converges_across_cache_eviction(tmp_path, monkeypatch, cookie_block):
    if cookie_block is not None:
        _buffer_directory_cookies(monkeypatch, cookie_block)
    original_scandir = quota._quota_scandir
    raw_scandir_count = [0]

    class TransparentCountingScan:
        def __init__(self, fd):
            self.it = original_scandir(fd)

        def __enter__(self):
            self.it.__enter__()
            return self

        def __exit__(self, *args):
            return self.it.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.it)
            raw_scandir_count[0] += 1
            return entry

    monkeypatch.setattr(quota, '_quota_scandir', TransparentCountingScan)
    roots = [tmp_path / f'owner-{idx:02d}' for idx in range(2)]
    for root in roots:
        root.mkdir()
        assert _reconcile(root, max_entries=256, max_ms=1000)['complete']
        for index in range(1400):
            (root / f'{index:04d}').write_bytes(b'x')
    epochs, progress = {}, {}
    for _ in range(30):
        all_done = True
        for root in roots:
            for scan in quota._QUOTA_SCANS.values():
                scan['iterator'].close()
            quota._QUOTA_SCANS.clear()
            raw_scandir_count[0] = 0
            before = json.loads((root / '.owner-quota-ledger.json').read_text())['reconcile_cursor']
            skip = before.get('prep', {}).get('block_skip', 0)
            allowance = skip if skip >= 1024 else 0
            result = _reconcile(root, max_entries=256, max_ms=1000)
            assert raw_scandir_count[0] == result['enumerated_entries']
            assert raw_scandir_count[0] <= 1024 + allowance
            assert result['replay_allowance'] == allowance
            epochs.setdefault(root, result['cursor']['epoch'])
            assert result['cursor']['epoch'] == epochs[root]
            if not result['complete']:
                all_done = False
                cursor = result['cursor']
                point = (cursor['last_relpath'], cursor.get('prep', {}).get('enumerated', 0))
                assert root not in progress or point > progress[root]
                progress[root] = point
        if all_done:
            break
    for root in roots:
        ledger = json.loads((root / '.owner-quota-ledger.json').read_text())
        assert ledger['reconcile_cursor']['complete'] is True
        assert ledger['used_bytes'] == ledger['inode_count'] == 1400

    lru_roots = [tmp_path / f'lru-{idx:02d}' for idx in range(17)]
    for root in lru_roots:
        root.mkdir()
        assert _reconcile(root, max_entries=256, max_ms=1000)['complete']
        for index in range(1200):
            (root / f'{index:04d}').write_bytes(b'x')
    lru_epochs = {}
    for _ in range(25):
        all_done = True
        for root in lru_roots:
            raw_scandir_count[0] = 0
            before = json.loads((root / '.owner-quota-ledger.json').read_text())['reconcile_cursor']
            skip = before.get('prep', {}).get('block_skip', 0)
            allowance = skip if skip >= 1024 else 0
            result = _reconcile(root, max_entries=256, max_ms=1000)
            assert raw_scandir_count[0] == result['enumerated_entries']
            assert raw_scandir_count[0] <= 1024 + allowance
            lru_epochs.setdefault(root, result['cursor']['epoch'])
            assert result['cursor']['epoch'] == lru_epochs[root]
            if not result['complete']:
                all_done = False
        if all_done:
            break
    for root in lru_roots:
        ledger = json.loads((root / '.owner-quota-ledger.json').read_text())
        assert ledger['reconcile_cursor']['complete'] is True
        assert ledger['used_bytes'] == ledger['inode_count'] == 1200


@pytest.mark.parametrize("evict", [False, True], ids=["retained-control", "evicted-contract"])
@pytest.mark.parametrize("tick_seconds", [0.00004, 0.025], ids=["default-slice", "already-expired"])
def test_buffered_cookie_progress_with_default_time_slice(tmp_path, monkeypatch, evict, tick_seconds):
    from types import SimpleNamespace

    _buffer_directory_cookies(monkeypatch, 1363)
    root = tmp_path / "quota"
    root.mkdir()
    assert _reconcile(root, max_entries=256, max_ms=1000)["complete"]
    for index in range(1400):
        (root / f"{index:04d}").write_bytes(b"x")
    result = _reconcile(root, max_entries=256, max_ms=1000)
    assert result["cursor"]["prep"]["block_skip"] == 1024
    epoch = result["cursor"]["epoch"]
    real_time = quota.time
    ticks = [0.0]

    def monotonic():
        ticks[0] += tick_seconds
        return ticks[0]

    monkeypatch.setattr(quota, "time", SimpleNamespace(time=real_time.time, monotonic=monotonic))
    try:
        for _ in range(5):
            before = result["cursor"]
            point = (before["last_relpath"], before.get("prep", {}).get("enumerated", 0))
            skip = before.get("prep", {}).get("block_skip", 0) if evict else 0
            allowance = skip if skip >= 1024 else 0
            if evict:
                for current in quota._QUOTA_SCANS.values():
                    current["iterator"].close()
                quota._QUOTA_SCANS.clear()
            result = _reconcile(root)  # 不提高默认的 128 项 / 20ms 预算。
            cursor = result["cursor"]
            assert cursor["epoch"] == epoch
            assert (cursor["last_relpath"], cursor.get("prep", {}).get("enumerated", 0)) > point
            assert result["replay_allowance"] == allowance
            assert result["enumerated_entries"] <= 1024 + allowance
            assert result["scanned_entries"] <= 128
            persisted = json.loads((root / ".owner-quota-ledger.json").read_text())
            assert persisted["reconcile_cursor"] == cursor
            if result["complete"]:
                assert result["used_bytes"] == result["inode_count"] == 1400
                break
    finally:
        for current in quota._QUOTA_SCANS.values():
            current["iterator"].close()
        quota._QUOTA_SCANS.clear()


@pytest.mark.parametrize("block,files,replay_target", [(1363, 1400, 1024), (5000, 5200, 3072)])
def test_buffered_cookie_replay_gets_full_fresh_time_budget(tmp_path, monkeypatch, block, files, replay_target):
    from types import SimpleNamespace

    _buffer_directory_cookies(monkeypatch, block)
    root = tmp_path / "fresh-slice"
    root.mkdir()
    assert _reconcile(root, max_entries=256, max_ms=1000)["complete"]
    for index in range(files):
        (root / f"{index:05d}").write_bytes(b"x")
    result = _reconcile(root, max_entries=256, max_ms=1000)
    while result["cursor"]["prep"]["block_skip"] < replay_target:
        result = _reconcile(root, max_entries=256, max_ms=1000)
    before = result["cursor"]
    skip = before["prep"]["block_skip"]
    for scan in quota._QUOTA_SCANS.values():
        scan["iterator"].close()
    quota._QUOTA_SCANS.clear()
    original_scan, original_time = quota._quota_scandir, quota.time
    clock = [0.0]

    class TimedScan:
        def __init__(self, fd):
            self.scan = original_scan(fd)

        def __enter__(self):
            self.scan.__enter__()
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return self.scan.__exit__(exc_type, exc_val, exc_tb)

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.scan)
            clock[0] += 0.001  # 枚举本身消耗时间，不能只模拟 deadline 检查开销。
            return entry

    monkeypatch.setattr(quota, "_quota_scandir", TimedScan)
    monkeypatch.setattr(quota, "time", SimpleNamespace(time=original_time.time, monotonic=lambda: clock[0]))
    try:
        result = _reconcile(root, max_entries=256, max_ms=10)
        fresh = result["enumerated_entries"] - skip
        assert 5 <= fresh <= 11, (skip, fresh)
        assert result["enumerated_entries"] <= 1024 + result["replay_allowance"]
        assert result["scanned_entries"] <= 256
        cursor = result["cursor"]
        assert cursor["epoch"] == before["epoch"]
        assert cursor["prep"]["enumerated"] > before["prep"]["enumerated"]
        assert json.loads((root / ".owner-quota-ledger.json").read_text())["reconcile_cursor"] == cursor
    finally:
        for scan in quota._QUOTA_SCANS.values():
            scan["iterator"].close()
        quota._QUOTA_SCANS.clear()


def _buffer_directory_cookies(monkeypatch, block_size):
    """真实 DirEntry/统计不变，仅模拟 glibc 整块预读期间保持不变的目录 cookie。"""
    import stat

    real_scan, real_open, real_seek = quota._quota_scandir, quota.open_directory_beneath, quota.os.lseek
    states = {}
    cookie_base = 9030876314358498251

    def open_dir(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        states[fd] = {"cookie": 0}
        return fd

    def seek(fd, offset, whence):
        if fd not in states or not stat.S_ISDIR(quota.os.fstat(fd).st_mode):
            return real_seek(fd, offset, whence)
        if whence == quota.os.SEEK_SET:
            assert offset == 0 or offset >= cookie_base
            states[fd]["cookie"] = offset
        else:
            assert whence == quota.os.SEEK_CUR and offset == 0
        return states[fd]["cookie"]

    class BufferedScan:
        def __init__(self, fd):
            with real_scan(fd) as rows:
                self.rows = sorted(rows, key=lambda row: row.name)
            self.state = states[fd]
            cookie = self.state["cookie"]
            self.index = 0 if cookie == 0 else cookie - cookie_base

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            return self

        def __next__(self):
            if self.index >= len(self.rows):
                raise StopIteration
            row = self.rows[self.index]
            self.index += 1
            end = min(((self.index - 1) // block_size + 1) * block_size, len(self.rows))
            self.state["cookie"] = cookie_base + end
            return row

    def scan(fd):
        return BufferedScan(fd) if fd in states else real_scan(fd)

    monkeypatch.setattr(quota, 'open_directory_beneath', open_dir)
    monkeypatch.setattr(quota.os, 'lseek', seek)
    monkeypatch.setattr(quota, '_quota_scandir', scan)


@pytest.mark.parametrize('files', [256, 512, 1024, 2048, 4096])
@pytest.mark.parametrize('clear_cache', [False, True])
def test_reconciliation_enumerates_flat_directory_once(tmp_path, files, clear_cache, monkeypatch):
    for index in range(files):
        (tmp_path / f'{index:05d}').write_bytes(b'x')
    original = quota._quota_scandir
    enumerated = [0]

    class CountingScan:
        def __init__(self, fd):
            self.scan = original(fd)

        def __enter__(self):
            self.scan.__enter__()
            return self

        def __exit__(self, *args):
            return self.scan.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.scan)
            enumerated[0] += 1
            return entry

        def __getattr__(self, name):
            return getattr(self.scan, name)

    monkeypatch.setattr(quota, '_quota_scandir', CountingScan)
    reports = []
    for _ in range(150):
        if clear_cache:
            for current in quota._QUOTA_SCANS.values():
                current['iterator'].close()
            quota._QUOTA_SCANS.clear()
        reports.append(_reconcile(tmp_path, max_entries=128, max_ms=20))
        assert reports[-1]['scanned_entries'] <= 128
        if reports[-1]['complete']:
            break
    assert reports[-1]['complete'], reports[-1]
    assert reports[-1]['used_bytes'] == reports[-1]['inode_count'] == files
    assert enumerated[0] == sum(row['enumerated_entries'] for row in reports)
    assert enumerated[0] <= files + 5, (files, enumerated[0])


@pytest.mark.parametrize("append_after_checkpoint", [False, True])
def test_cold_quota_resume_does_not_enumerate_again_after_final_name(tmp_path, monkeypatch, append_after_checkpoint):
    for index in range(1024):
        (tmp_path / f"{index:05d}").write_bytes(b"x")
    original = quota._capture_quota_metadata
    clock = [0.0]

    def capture(state, parts, info, name=None):
        original(state, parts, info, name)
        if not parts and name == "01023" and clock[0] == 0.0:
            clock[0] = 0.021

    # 在末项已经计费而生成器尚未到达目录尾部时，触发原 20ms 检查。
    monkeypatch.setattr(quota, "_capture_quota_metadata", capture)
    monkeypatch.setattr(quota, "time", SimpleNamespace(
        time=time.time, sleep=time.sleep, monotonic=lambda: clock[0],
    ))
    reports = []
    appended = False
    try:
        for _ in range(150):
            # 新增文件情形只强制目标冷恢复，后续清点允许按原预算在热迭代器续扫。
            if not appended or reports[-1]["cursor"].get("settling") is not True:
                _r7_clear_scans()
            reports.append(_reconcile(tmp_path, max_entries=128, max_ms=20))
            if reports[-1]["complete"]:
                break
            if append_after_checkpoint and not appended and reports[-1]["cursor"]["last_relpath"] == "01023":
                (tmp_path / "late-file").write_bytes(b"x")
                appended = True
    finally:
        _r7_clear_scans()
    assert any(row["cursor"]["last_relpath"] == "01023" and not row["complete"] for row in reports)
    assert len({row["cursor"]["epoch"] for row in reports}) == 1
    assert reports[-1]["complete"]
    assert appended is append_after_checkpoint
    expected = 1025 if appended else 1024
    assert reports[-1]["used_bytes"] == reports[-1]["inode_count"] == expected
    assert sum(row["enumerated_entries"] for row in reports) <= 1029


@pytest.mark.parametrize('clear_cache', [False, True])
def test_reconcile_many_subdirectories_keeps_only_live_batches_and_converges(tmp_path, clear_cache):
    for index in range(100):
        directory = tmp_path / f'd{index:03d}'
        directory.mkdir()
        for name in ('a', 'b'):
            (directory / name).write_bytes(b'x')
    epoch = None
    for turn in range(10):
        if clear_cache:
            for scan in quota._QUOTA_SCANS.values():
                scan['iterator'].close()
            quota._QUOTA_SCANS.clear()
        result = _reconcile(tmp_path, max_entries=128, max_ms=1000)
        cursor = result['cursor']
        epoch = epoch or cursor['epoch']
        assert cursor['epoch'] == epoch
        batches = cursor.get('dir_batch', {})
        assert len(batches) <= 65
        for rel, batch in batches.items():
            assert not rel or cursor['last_relpath'].startswith(rel + '/')
            if not batch['names']:
                # 空窗口必须是当前路径上已经枚举到尾部且从未溢出的证明。
                assert batch['overflow'] is False
                assert len(batch['dir_id']) == 4 and '/'.join(batch['parts']) == rel
        if result['complete']:
            break
    assert result['complete'] and turn + 1 <= 4
    assert result['used_bytes'] == result['inode_count'] == 200
    assert result['cursor']['metadata_complete'] is True


def test_reconcile_long_filenames_cold_eviction_stays_within_ledger_cap(tmp_path, monkeypatch):
    for index in range(5000):
        (tmp_path / (f'{index:05d}-' + 'a' * 179)).write_bytes(b'')
    original_checkpoint = quota._QuotaDirectoryStream.checkpoint
    checkpoints = []

    def checkpoint(stream):
        checkpoints.append(True)
        return original_checkpoint(stream)

    monkeypatch.setattr(quota._QuotaDirectoryStream, 'checkpoint', checkpoint)
    point, epoch = (-1, '', -1), None
    for _ in range(6):
        for scan in quota._QUOTA_SCANS.values():
            scan['iterator'].close()
        quota._QUOTA_SCANS.clear()
        checkpoints.clear()
        result = _reconcile(tmp_path, max_entries=256, max_ms=1000)
        cursor = result['cursor']
        epoch = epoch or cursor['epoch']
        assert cursor['epoch'] == epoch
        assert (tmp_path / '.owner-quota-ledger.json').stat().st_size < 512 * 1024
        # 排序准备也受预算约束：前几片推进枚举续点，准备完成后才推进计费路径。
        current = (cursor['scanned'], cursor['last_relpath'], cursor.get('prep', {}).get('enumerated', 0))
        assert current > point
        point = current
        assert len(checkpoints) <= 1
        names = cursor.get('prep', {}).get('names', [])
        names += [name for batch in cursor.get('dir_batch', {}).values() for name in batch['names']]
        assert len(names) <= 4096
        assert sum(len(name.encode('utf-8')) for name in names) <= 196608
    assert cursor['scanned'] > 0 and cursor['last_relpath']


@pytest.mark.parametrize('nested', [False, True])
def test_bounded_name_windows_finish_after_overflow_and_cold_truncation(tmp_path, nested):
    roots = [tmp_path]
    if nested:
        child = tmp_path / '!child'
        child.mkdir()
        roots.append(child)
    for root in roots:
        for index in range(1200):
            (root / (f'{index:05d}-' + '汉' * 70)).write_bytes(b'x')
    for _ in range(60):
        for scan in quota._QUOTA_SCANS.values():
            scan['iterator'].close()
        quota._QUOTA_SCANS.clear()
        result = _reconcile(tmp_path, max_entries=256, max_ms=1000)
        assert (tmp_path / '.owner-quota-ledger.json').stat().st_size < 1_048_576
        if result['complete']:
            break
    assert result['complete']
    assert result['used_bytes'] == result['inode_count'] == 1200 * len(roots)
    assert quota._verify_quota_metadata(tmp_path, result['cursor'])


def test_reconcile_thirty_thousand_files_uses_compact_metadata(tmp_path):
    for index in range(30000):
        (tmp_path / f'{index:05d}').write_bytes(b'x')
    for _ in range(80):
        for scan in quota._QUOTA_SCANS.values():
            scan['iterator'].close()
        quota._QUOTA_SCANS.clear()
        result = _reconcile(tmp_path, max_entries=4096, max_ms=1000)
        assert (tmp_path / '.owner-quota-ledger.json').stat().st_size < 512 * 1024
        if result['complete']:
            break
    assert result['complete'] and result['used_bytes'] == result['inode_count'] == 30000
    assert result['cursor']['metadata_complete'] is True
    assert set(result['cursor']['dir_stamps']) == {''}
    assert 'file_stamps' not in result['cursor'] and 'dir_names' not in result['cursor']
    assert quota._verify_quota_metadata(tmp_path, result['cursor'])


def test_legacy_partial_metadata_is_rebuilt_without_trusting_four_field_stamps(tmp_path):
    for index in range(160):
        (tmp_path / f'{index:04d}').write_bytes(b'x')
    result = _reconcile(tmp_path, max_entries=32, max_ms=1000)
    assert not result['complete']
    path = tmp_path / '.owner-quota-ledger.json'
    ledger = json.loads(path.read_text())
    cursor = ledger['reconcile_cursor']
    cursor['dir_stamps'] = {rel: stamp[:4] for rel, stamp in cursor['dir_stamps'].items()}
    cursor.update(file_stamps={}, dir_names={'': {}})
    path.write_text(json.dumps(ledger))
    for scan in quota._QUOTA_SCANS.values():
        scan['iterator'].close()
    quota._QUOTA_SCANS.clear()
    for _ in range(10):
        result = _reconcile(tmp_path, max_entries=32, max_ms=1000)
        if result['complete']:
            break
    assert result['complete'] and result['used_bytes'] == result['inode_count'] == 160
    assert result['cursor']['metadata_complete'] is True
    assert quota._verify_quota_metadata(tmp_path, result['cursor'])


# LLM: 每个用例从空的进程内扫描缓存开始，别的用例留下的热扫描器不能影响续扫路径。
# 函数用途: 关闭并清空进程内配额扫描器。
def _r7_clear_scans():
    for scan in quota._QUOTA_SCANS.values():
        scan['iterator'].close()
    quota._QUOTA_SCANS.clear()


# 函数用途: 用给定额度把对账推进到完成并返回最后一片回执。
def _r7_finish(root, *, max_entries=4096, max_ms=5000):
    for _ in range(500):
        report = quota.reconcile_owner_quota_slice(root, max_entries=max_entries, max_ms=max_ms)
        if report['complete']:
            return report
    pytest.fail('quota reconciliation did not finish')


# LLM: 走真实reserve与原文件追加；超额与对账待定分别返回，便于断言被拦下的原因。
# 函数用途: 受控追加一个字节并返回ok/exceeded/refused。
def _r7_grow(root, name='managed', *, max_bytes=1 << 30):
    enforcer = quota.OwnerQuotaEnforcer(root, max_bytes=max_bytes)
    try:
        with enforcer.reserve([quota.OwnerQuotaChange(root / name, 1, append=True)]):
            with (root / name).open('ab') as stream:
                stream.write(b'y')
    except quota.OwnerQuotaExceeded:
        return 'exceeded'
    except quota.OwnerQuotaUnavailable:
        return 'refused'
    return 'ok'


# 函数用途: 读取持久配额账。
def _r7_ledger(root):
    return json.loads((root / '.owner-quota-ledger.json').read_text())


# LLM: 只包装os.scandir返回的目录项，统计逐项lstat次数；目录项与结果都来自真实系统调用。
# 函数用途: 安装逐项stat计数器并返回计数字典。
def _r7_count_entry_stats(monkeypatch):
    counts = {'stat': 0}
    raw = os.scandir

    # 类用途: 转发目录项并统计stat调用。
    class Entry:
        def __init__(self, entry):
            self.entry = entry

        def __getattr__(self, key):
            return getattr(self.entry, key)

        def stat(self, **kwargs):
            counts['stat'] += 1
            return self.entry.stat(**kwargs)

    # 类用途: 转发目录流，逐项包装。
    class Scan:
        def __init__(self, scan):
            self.scan = scan

        def __enter__(self):
            self.scan.__enter__()
            return self

        def __exit__(self, *args):
            return self.scan.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            return Entry(next(self.scan))

        def close(self):
            self.scan.close()

    monkeypatch.setattr(os, 'scandir', lambda *args, **kwargs: Scan(raw(*args, **kwargs)))
    return counts


# LLM: R6-QUOTA-01：5000个空锁不计费但都是物理目录项；1字节追加的前台lstat不得随空锁数增长。
# 函数用途: 验证基线已记录大量空锁名时，准入与结算的逐项stat不超过一份核验额度。
@pytest.mark.parametrize('where', ['root', 'subdir'])
def test_empty_lock_names_keep_foreground_stat_work_bounded(tmp_path, monkeypatch, where):
    _r7_clear_scans()
    base = tmp_path if where == 'root' else tmp_path / 'locks'
    base.mkdir(exist_ok=True)
    for index in range(200):
        (base / f'p-{index:04d}').write_bytes(b'x')
    for index in range(5000):
        (base / f'{index:05d}.lock').touch()
    _r7_finish(tmp_path)
    counts = _r7_count_entry_stats(monkeypatch)
    assert _r7_grow(tmp_path, str((base / 'p-0000').relative_to(tmp_path))) == 'ok'
    assert counts['stat'] <= quota._QUOTA_VERIFY_BUDGET_ENTRIES
    ledger = _r7_ledger(tmp_path)
    assert ledger['dirty_since'] is None
    assert (ledger['used_bytes'], ledger['inode_count']) == (201, 200)


# LLM: 基线记录时目录还小，之后准入外堆进5000个空锁：前台逐项核验数到额度即停，转名字计数核计费项，不扫完全部目录项。
# 函数用途: 验证前台在扫描中发现物理项超额时立即停下且不误判脏账。
def test_lock_names_added_after_baseline_stop_foreground_scan_at_budget(tmp_path, monkeypatch):
    _r7_clear_scans()
    for index in range(200):
        (tmp_path / f'p-{index:04d}').write_bytes(b'x')
    _r7_finish(tmp_path)
    for index in range(5000):
        (tmp_path / f'{index:05d}.lock').touch()
    counts = _r7_count_entry_stats(monkeypatch)
    assert _r7_grow(tmp_path, 'p-0000') == 'ok'
    assert counts['stat'] <= quota._QUOTA_VERIFY_BUDGET_ENTRIES
    assert _r7_ledger(tmp_path)['dirty_since'] is None
    monkeypatch.undo()
    _r7_clear_scans()
    report = _r7_finish(tmp_path)
    assert (report['used_bytes'], report['inode_count']) == (201, 200)


# LLM: R6-QUOTA-02：结算的inode增减必须与扫描同一排除口径（0字节*.lock不计、有内容即计）。
# 函数用途: 验证三种锁文件转变后结算账与随后完整对账一致。
@pytest.mark.parametrize('transition', ['empty_to_nonempty', 'nonempty_to_empty', 'create_empty'])
@pytest.mark.parametrize('nested', [False, True])
def test_lock_file_settlement_matches_reconcile(tmp_path, transition, nested):
    _r7_clear_scans()
    for index in range(200):
        (tmp_path / f'p-{index:04d}').write_bytes(b'x')
    target = tmp_path / 'sub' / 'target.lock' if nested else tmp_path / 'target.lock'
    target.parent.mkdir(exist_ok=True)
    if transition == 'empty_to_nonempty':
        target.write_bytes(b'')
    elif transition == 'nonempty_to_empty':
        target.write_bytes(b'abc')
    _r7_finish(tmp_path)
    payload = b'hello' if transition == 'empty_to_nonempty' else b''
    with quota.OwnerQuotaEnforcer(tmp_path, max_bytes=1 << 30).reserve([quota.OwnerQuotaChange(target, len(payload))]):
        target.write_bytes(payload)
    settled = _r7_ledger(tmp_path)
    assert (settled['used_bytes'], settled['inode_count']) == (200 + len(payload), 200 + bool(payload))
    assert settled['dirty_since'] is None
    _r7_clear_scans()
    report = _r7_finish(tmp_path)
    assert (report['used_bytes'], report['inode_count']) == (settled['used_bytes'], settled['inode_count'])


# LLM: 新owner前台快照保持128项硬上限；有限墙钟预算须容纳CI调度暂停，不改变后台分片或显式小预算。
# 函数用途: 验证前台全新快照使用128项/2500ms额度。
def test_fresh_owner_snapshot_budget_is_128_entries_2500_ms(tmp_path, monkeypatch):
    calls = []
    original = quota._bounded_quota_snapshot

    # 函数用途: 记录额度并调用原快照。
    def recorded(root, *, max_entries, max_ms):
        calls.append((max_entries, max_ms))
        return original(root, max_entries=max_entries, max_ms=max_ms)

    monkeypatch.setattr(quota, '_bounded_quota_snapshot', recorded)
    assert _r7_grow(tmp_path) == 'ok'
    assert calls == [(128, 2500.0)]


# LLM: R6-Q2：超过256项的大目录里准入外新建文件，目录戳变化加名字计数在下一次增长时就能发现。
# 函数用途: 验证大目录（root或子目录）准入外新建文件被下一次增长拦下并置脏，完整对账后计入。
@pytest.mark.parametrize('where', ['root', 'subdir'])
def test_out_of_band_file_in_large_directory_is_caught_on_next_growth(tmp_path, where):
    _r7_clear_scans()
    big = tmp_path if where == 'root' else tmp_path / 'big'
    big.mkdir(exist_ok=True)
    for index in range(301):
        (big / f'{index:05d}').write_bytes(b'x')
    _r7_finish(tmp_path)
    assert _r7_grow(tmp_path) == 'ok'
    (big / 'oob.bin').write_bytes(b'z' * 4096)
    assert _r7_grow(tmp_path) == 'refused'
    assert _r7_ledger(tmp_path)['dirty_since'] is not None
    report = _r7_finish(tmp_path)
    assert report['used_bytes'] == quota.owner_logical_usage_bytes(tmp_path, exact=True) == 301 + 1 + 4096


# LLM: 大目录里锁侧车的增删只改目录戳不改计费项数；名字计数核对相符即采纳新目录戳，不能误判脏账。
# 函数用途: 验证大目录空锁侧车变动与受控新建文件不触发误报。
def test_lock_sidecar_churn_in_large_directory_keeps_baseline_clean(tmp_path):
    _r7_clear_scans()
    big = tmp_path / 'big'
    big.mkdir()
    for index in range(301):
        (big / f'{index:05d}').write_bytes(b'x')
    _r7_finish(tmp_path)
    (big / 'store.json.lock').touch()
    (big / 'other.lock').touch()
    (big / 'other.lock').unlink()
    assert _r7_grow(tmp_path, 'big/managed') == 'ok'
    assert _r7_grow(tmp_path, 'big/managed') == 'ok'
    ledger = _r7_ledger(tmp_path)
    assert ledger['dirty_since'] is None and ledger['used_bytes'] == 303


# LLM: R6-Q2：对账进行中（游标未完成、账本干净）仍按旧行与本轮新行核验；被写目录的准入外新文件当次拦下，
#   已走过目录的准入外新文件在本轮发布前的漂移清点里补正，未走到的目录由本轮扫描计入，三者完成后都与实际一致。
# 函数用途: 验证对账进行中准入外写入的发现与补正。
@pytest.mark.parametrize('target', ['touched', 'scanned', 'unscanned'])
def test_out_of_band_write_during_active_pass(tmp_path, target):
    _r7_clear_scans()
    for number in range(40):
        directory = tmp_path / f'd{number:03d}'
        directory.mkdir()
        for index in range(10):
            (directory / f'{index:02d}').write_bytes(b'x')
    _r7_finish(tmp_path)
    started = quota.reconcile_owner_quota_slice(tmp_path, max_entries=64, max_ms=5000)
    assert not started['complete'] and 'd005/' < started['cursor']['last_relpath'] < 'd030'
    oob = {'touched': 'd039', 'scanned': 'd000', 'unscanned': 'd030'}[target]
    (tmp_path / oob / 'oob.bin').write_bytes(b'z' * 4096)
    grown = _r7_grow(tmp_path, 'd039/managed')
    if target == 'touched':
        assert grown == 'refused' and _r7_ledger(tmp_path)['dirty_since'] is not None
    finished = _r7_finish(tmp_path, max_entries=64)
    assert finished['cursor']['epoch'] == started['cursor']['epoch']
    assert finished['used_bytes'] == quota.owner_logical_usage_bytes(tmp_path, exact=True) == 400 + 4096 + (grown == 'ok')
    assert _r7_ledger(tmp_path)['dirty_since'] is None
    assert quota._verify_quota_metadata(tmp_path, finished['cursor'])


# LLM: 已走过区域里整棵子树被删除或新建，漂移清点要减去旧子树行并有界补扫新子树，发布的总量与目录表都与实际一致。
# 函数用途: 验证对账走过之后的子树增删在本轮完成时被补正。
def test_subtree_removed_or_created_after_scan_is_settled(tmp_path):
    _r7_clear_scans()
    for number in range(40):
        directory = tmp_path / f'd{number:03d}'
        directory.mkdir()
        for index in range(10):
            (directory / f'{index:02d}').write_bytes(b'x')
    _r7_finish(tmp_path)
    started = quota.reconcile_owner_quota_slice(tmp_path, max_entries=64, max_ms=5000)
    assert started['cursor']['last_relpath'] > 'd003/'
    shutil.rmtree(tmp_path / 'd001')
    (tmp_path / 'd002' / 'new' / 'deeper').mkdir(parents=True)
    (tmp_path / 'd002' / 'new' / 'deeper' / 'f').write_bytes(b'n' * 7)
    (tmp_path / 'c000').mkdir()
    (tmp_path / 'c000' / 'f').write_bytes(b'c' * 11)
    finished = _r7_finish(tmp_path, max_entries=64)
    actual = quota.owner_logical_usage_bytes(tmp_path, exact=True)
    assert finished['used_bytes'] == actual == 390 + 7 + 11
    assert finished['inode_count'] == 392
    assert {'c000', 'd002/new', 'd002/new/deeper'} <= set(finished['cursor']['dir_stamps'])
    assert 'd001' not in finished['cursor']['dir_stamps']
    assert quota._verify_quota_metadata(tmp_path, finished['cursor'])


# LLM: R6-Q1：存活期按最后一次推进计，持续推进的一轮总耗时远超期限也不重来；真正闲置超期的游标才作废。
# 函数用途: 验证游标闲置期限而非整轮年龄决定是否重扫。
def test_progressing_pass_outlives_cursor_ttl_but_idle_cursor_restarts(tmp_path, monkeypatch):
    _r7_clear_scans()
    for number in range(30):
        directory = tmp_path / f'd{number:03d}'
        directory.mkdir()
        for index in range(10):
            (directory / f'{index:02d}').write_bytes(b'x')
    fake = [time.time()]
    monkeypatch.setattr(quota, 'time', SimpleNamespace(time=lambda: fake[0], monotonic=time.monotonic))
    monkeypatch.setattr(quota, '_QUOTA_SCAN_CURSOR_TTL_SECONDS', 120)
    epochs, ticks = set(), 0
    for ticks in range(1, 200):
        report = quota.reconcile_owner_quota_slice(tmp_path, max_entries=16, max_ms=5000)
        epochs.add(report['cursor']['epoch'])
        fake[0] += 60
        if report['complete']:
            break
    assert report['complete'] and len(epochs) == 1 and ticks * 60 > 120
    assert report['used_bytes'] == 300
    first = quota.reconcile_owner_quota_slice(tmp_path, max_entries=16, max_ms=5000)
    fake[0] += 121
    second = quota.reconcile_owner_quota_slice(tmp_path, max_entries=16, max_ms=5000)
    assert second['cursor']['epoch'] != first['cursor']['epoch']


# LLM: R6-Q1：每片吞吐由逐目录打开次数决定；子目录打开一次即供排序准备与首个窗口共用，整轮打开数不随文件数增长。
# 函数用途: 验证嵌套树一整轮的目录打开次数低于目录项数且不超过目录数的两倍。
def test_nested_tree_pass_opens_each_directory_about_once(tmp_path, monkeypatch):
    _r7_clear_scans()
    for top in range(3):
        for middle in range(40):
            leaf = tmp_path / 'w' / f'a{top:03d}' / f'b{middle:03d}' / 'c'
            leaf.mkdir(parents=True)
            for index in range(3):
                (leaf / f'f{index}').write_bytes(b'x')
    directories = sum(1 for path in tmp_path.rglob('*') if path.is_dir()) + 1
    entries = sum(1 for _ in tmp_path.rglob('*'))
    opens = [0]
    original = quota.open_directory_beneath

    # 函数用途: 计数后调用原nofollow逐层打开。
    def counted(*args, **kwargs):
        opens[0] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(quota, 'open_directory_beneath', counted)
    report = _r7_finish(tmp_path, max_entries=256, max_ms=5000)
    assert report['used_bytes'] == 360
    assert opens[0] <= 2 * directories < entries


# LLM: 账本缺失、脏或一轮未走完时维护默认额度升到追赶档；账干净且上一轮已走完回到稳态档；调用方显式额度原样使用。
# 函数用途: 验证维护入口的配额对账额度选择。
def test_maintenance_quota_budget_catches_up_until_pass_completes(tmp_path):
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / 'home')
    catch_up = (maintenance._QUOTA_CATCH_UP_MAX_ENTRIES, maintenance._QUOTA_CATCH_UP_MAX_MS)
    steady = (maintenance._QUOTA_STEADY_MAX_ENTRIES, maintenance._QUOTA_STEADY_MAX_MS)
    assert catch_up[0] >= 1024 and catch_up[1] >= 40 and steady == (256, 10)
    assert maintenance._quota_maintenance_budget(home, None, None) == steady
    quota.OwnerQuotaEnforcer(home.owner_home_dir, max_bytes=1 << 30)
    assert maintenance._quota_maintenance_budget(home, None, None) == catch_up
    quota.reconcile_owner_quota_slice(home.owner_home_dir, max_entries=1, max_ms=5000)
    assert maintenance._quota_maintenance_budget(home, None, None) == catch_up
    _r7_finish(home.owner_home_dir)
    assert maintenance._quota_maintenance_budget(home, None, None) == steady
    assert maintenance._quota_maintenance_budget(home, 7, 1000) == (7, 1000)
    path = home.owner_home_dir / '.owner-quota-ledger.json'
    ledger = json.loads(path.read_text())
    ledger['dirty_since'] = 1.0
    path.write_text(json.dumps(ledger))
    assert maintenance._quota_maintenance_budget(home, None, None) == catch_up
    with pytest.raises(ValueError, match='invalid_quota_maintenance_budget'):
        maintenance._quota_maintenance_budget(home, 0, None)


# LLM: R6-Q1：配额对账只写配额账、不删内容，保留策略加载失败或被拒时仍推进一片并回报；一轮未完成保留待续。
# 函数用途: 验证保留不安全的延期路径仍执行配额对账。
@pytest.mark.parametrize('reason', ['load_errors', 'refused'])
def test_quota_reconcile_runs_when_retention_is_not_safe(tmp_path, reason):
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / 'home')
    policy = SimpleNamespace(load_errors=['bad'] if reason == 'load_errors' else [],
                             applied=reason != 'refused', legal_hold=False)
    partial = maintenance.run_owner_storage_maintenance_slice(home, {}, policy, now=2_000_000,
                                                              quota_max_entries=1, quota_max_ms=5000, state_locked=True)
    assert partial['quota_reconciliation']['complete'] is False and partial['continuation_pending'] is True
    result = partial
    for _ in range(64):
        result = maintenance.run_owner_storage_maintenance_slice(
            home, {"storage_maintenance": result}, policy, now=2_000_000,
            quota_max_ms=5000, state_locked=True)
        assert not result["errors"]
        if not result["continuation_pending"]:
            break
    else:
        pytest.fail("纯投影和配额的原预算续片未完成")
    assert result['deferred_reason'] == 'retention_not_safe' and result['deletion_enabled'] is False
    assert result['quota_reconciliation']['complete'] is True and result['continuation_pending'] is False
    assert 'cursor' not in result['quota_reconciliation']
    assert json.loads((home.owner_home_dir / '.owner-quota-ledger.json').read_text())['dirty_since'] is None


def test_quota_reconcile_defers_without_maintenance_state_lock(tmp_path, monkeypatch):
    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    policy = SimpleNamespace(load_errors=['damaged'], applied=False, legal_hold=False)
    home = ensure_my_agent_home(tmp_path / 'home')
    written = []
    write_bytes = quota.write_bytes_atomic_beneath

    def observe_write(root, parts, payload, **kwargs):
        if parts == (quota._QUOTA_LEDGER,):
            written.append(root)
        return write_bytes(root, parts, payload, **kwargs)

    monkeypatch.setattr(quota, 'write_bytes_atomic_beneath', observe_write)
    deferred = maintenance.run_owner_storage_maintenance_slice(home, {}, policy, now=2_000_000)
    assert deferred['quota_reconciliation'] == {'complete': False, 'deferred_reason': 'retention_not_safe'}
    assert not deferred['continuation_pending'] and not written
    assert not (home.owner_home_dir / quota._QUOTA_LEDGER).exists()
    with locked_json_path(home.owner_data_dir / 'maintenance.json'):
        result = maintenance.run_owner_storage_maintenance_slice(home, {}, policy, now=2_000_000,
                                                                 state_locked=True, quota_max_ms=5000)
    assert result['quota_reconciliation']['complete'] is True
    assert written and set(written) == {home.owner_home_dir}
    assert json.loads((home.owner_home_dir / quota._QUOTA_LEDGER).read_text())['dirty_since'] is None


# LLM: 上一版目录行（含七整数旧行）不能当本版表核验，也不能接着累加；受控写按代次维持，下一轮重建本版表。
# 函数用途: 验证旧格式目录表的完整游标与进行中游标都安全过渡。
def test_previous_row_format_is_rebuilt_not_trusted(tmp_path):
    _r7_clear_scans()
    for index in range(160):
        (tmp_path / f'{index:04d}').write_bytes(b'x')
    _r7_finish(tmp_path)
    path = tmp_path / '.owner-quota-ledger.json'
    ledger = json.loads(path.read_text())
    cursor = ledger['reconcile_cursor']
    cursor['dir_stamps'] = {rel: row[:7] for rel, row in cursor['dir_stamps'].items()}
    cursor.pop('row_format')
    path.write_text(json.dumps(ledger))
    assert _r7_grow(tmp_path) == 'ok'
    assert _r7_ledger(tmp_path)['dirty_since'] is None
    started = quota.reconcile_owner_quota_slice(tmp_path, max_entries=32, max_ms=5000)
    ledger = json.loads(path.read_text())
    ledger['reconcile_cursor']['scan_rows'] = {rel: row[:7] for rel, row in started['cursor']['scan_rows'].items()}
    path.write_text(json.dumps(ledger))
    _r7_clear_scans()
    restarted = quota.reconcile_owner_quota_slice(tmp_path, max_entries=32, max_ms=5000)
    assert restarted['cursor']['epoch'] != started['cursor']['epoch']
    report = _r7_finish(tmp_path)
    assert report['used_bytes'] == report['inode_count'] == 161
    assert report['cursor']['row_format'] == quota._QUOTA_ROW_SCHEMA_VERSION
    assert quota._verify_quota_metadata(tmp_path, report['cursor'])


# LLM: 上一轮目录表恰在字节上限时，新一轮的扫描行与同目录旧行短暂并存不能把表挤爆；走完后仍发布完整的本版目录表。
# 函数用途: 验证滚动基线下目录表字节按目录去重计数。
def test_table_at_byte_cap_survives_next_pass(tmp_path, monkeypatch):
    _r7_clear_scans()
    for number in range(40):
        directory = tmp_path / f'd{number:03d}'
        directory.mkdir()
        for index in range(3):
            (directory / f'{index:02d}').write_bytes(b'x')
    first = _r7_finish(tmp_path)
    monkeypatch.setattr(quota, '_QUOTA_MAX_METADATA_BYTES',
                        sum(quota._quota_row_bytes(rel) for rel in first['cursor']['dir_stamps']))
    second = _r7_finish(tmp_path, max_entries=16)
    assert second['cursor']['epoch'] != first['cursor']['epoch']
    assert second['cursor']['metadata_complete'] is True
    assert set(second['cursor']['dir_stamps']) == set(first['cursor']['dir_stamps'])
    assert quota._verify_quota_metadata(tmp_path, second['cursor'])


# LLM: R7-Q1：真实owner布局下的宿主状态（运行库WAL、审计日志、维护状态原子替换、对话压缩子树增删）在准入外写入，
#   不让目录摘要失效：下一次受控增长照常放行且账本干净，全量核验通过；字节仍计费，下一轮对账与实际一致。
# 函数用途: 验证宿主状态写入不破坏可信目录基线。
@pytest.mark.parametrize('action', ['runtime_db', 'audit_log', 'maintenance_json', 'compact'])
def test_r8_host_state_writes_keep_directory_baseline_clean(tmp_path, action):
    import sqlite3

    from agent_py_agent.agent.common.json_io import write_json_file_atomic_unlocked

    _r7_clear_scans()
    pad = tmp_path / 'workspace' / 'pad'
    pad.mkdir(parents=True)
    for index in range(300):
        (pad / f'{index:05d}').write_bytes(b'x')
    database = sqlite3.connect(tmp_path / 'runtime.db')
    database.execute('PRAGMA journal_mode=WAL')
    database.execute('CREATE TABLE runs (id INTEGER PRIMARY KEY, body TEXT)')
    database.commit()
    (tmp_path / 'audit_log.jsonl').write_text('{"seed": 1}\n')
    (tmp_path / 'data').mkdir()
    write_json_file_atomic_unlocked(tmp_path / 'data' / 'maintenance.json', {'epoch': 0})
    (tmp_path / 'compact' / 'conversations').mkdir(parents=True)
    (tmp_path / 'compact' / 'conversations' / 't.jsonl').write_text('{}\n')
    _r7_finish(tmp_path)
    assert _r7_grow(tmp_path, 'workspace/managed') == 'ok'
    if action == 'runtime_db':
        database.execute("INSERT INTO runs (body) VALUES ('host run record')")
        database.commit()
        database.close()
    elif action == 'audit_log':
        with (tmp_path / 'audit_log.jsonl').open('a') as stream:
            stream.write('{"event": "host audit"}\n')
    elif action == 'maintenance_json':
        write_json_file_atomic_unlocked(tmp_path / 'data' / 'maintenance.json', {'epoch': 1, 'pad': 'm' * 64})
    else:
        shutil.rmtree(tmp_path / 'compact' / 'conversations')
        (tmp_path / 'compact' / 'by_task').mkdir()
        (tmp_path / 'compact' / 'by_task' / 'x.jsonl').write_text('{"turn": 1}\n')
    for _ in range(3):
        assert _r7_grow(tmp_path, 'workspace/managed') == 'ok'
    ledger = _r7_ledger(tmp_path)
    assert ledger['dirty_since'] is None
    assert quota._verify_quota_metadata(tmp_path, ledger['reconcile_cursor'])
    if action != 'runtime_db':
        database.close()
    _r7_clear_scans()
    report = _r7_finish(tmp_path)
    assert report['used_bytes'] == quota.owner_logical_usage_bytes(tmp_path, exact=True)
    assert not any(rel.split('/')[0] == 'compact' for rel in report['cursor']['dir_stamps'])


# LLM: R7-Q1反向与R8-Q1：模型/用户可写目录（含owner根目录下的.*.tmp文件与目录）仍关闭式核验；
#   准入外新文件、带内容的新子目录、宿主状态同名但不在宿主位置的文件、以及根目录下的.audit_log.jsonl.*.tmp与.runtime.db*.*.tmp
#   都在下一次增长时拒绝并置脏；仅宿主只读目录data/下的.maintenance.json.*.tmp豁免；准入外新建的空目录按0字节采纳，
#   之后往里写准入外内容同样被拦下。
# 函数用途: 验证非宿主路径与根目录临时名的准入外增删仍被前台关闭式拦截。
@pytest.mark.parametrize('change', [
    'file', 'nonempty_dir', 'host_name_elsewhere', 'empty_dir_then_file',
    'root_plain_file', 'root_audit_tmp_file', 'root_runtime_tmp_file',
    'root_wal_tmp_file', 'root_audit_tmp_dir', 'data_maint_tmp_file',
])
def test_r8_agent_writable_out_of_band_changes_stay_fail_closed(tmp_path, change):
    _r7_clear_scans()
    notes = tmp_path / 'workspace' / 'notes'
    notes.mkdir(parents=True)
    (tmp_path / 'data').mkdir(exist_ok=True)
    for index in range(3):
        (notes / f'{index}.md').write_bytes(b'n')
    for index in range(200):
        (tmp_path / 'workspace' / f'pad-{index:03d}').write_bytes(b'x')
    _r7_finish(tmp_path)
    assert _r7_grow(tmp_path, 'workspace/notes/managed') == 'ok'
    if change == 'file':
        (notes / 'oob.bin').write_bytes(b'z' * 4096)
    elif change == 'nonempty_dir':
        (notes / 'sub').mkdir()
        (notes / 'sub' / 'oob.bin').write_bytes(b'z' * 4096)
    elif change == 'host_name_elsewhere':
        (notes / 'maintenance.json').write_bytes(b'z' * 4096)
    elif change == 'root_plain_file':
        (tmp_path / 'plain.bin').write_bytes(b'z' * 4096)
    elif change == 'root_audit_tmp_file':
        (tmp_path / '.audit_log.jsonl.deadbeef.tmp').write_bytes(b'z' * 4096)
    elif change == 'root_runtime_tmp_file':
        (tmp_path / '.runtime.db.deadbeef.tmp').write_bytes(b'z' * 4096)
    elif change == 'root_wal_tmp_file':
        (tmp_path / '.runtime.db-wal.cafe01.tmp').write_bytes(b'z' * 4096)
    elif change == 'root_audit_tmp_dir':
        (tmp_path / '.audit_log.jsonl.d0.tmp').mkdir()
        (tmp_path / '.audit_log.jsonl.d0.tmp' / 'big').write_bytes(b'z' * 4096)
    elif change == 'data_maint_tmp_file':
        (tmp_path / 'data' / '.maintenance.json.deadbeef.tmp').write_bytes(b'z' * 4096)
        assert _r7_grow(tmp_path, 'workspace/notes/managed') == 'ok'
        assert _r7_ledger(tmp_path)['dirty_since'] is None
        return
    else:
        (notes / 'sub').mkdir()
        assert _r7_grow(tmp_path, 'workspace/notes/managed') == 'ok'
        assert _r7_ledger(tmp_path)['dirty_since'] is None
        assert 'workspace/notes/sub' in _r7_ledger(tmp_path)['reconcile_cursor']['dir_stamps']
        (notes / 'sub' / 'oob.bin').write_bytes(b'z' * 4096)
        assert _r7_grow(tmp_path, 'workspace/notes/sub/managed') == 'refused'
        assert _r7_ledger(tmp_path)['dirty_since'] is not None
        return
    assert _r7_grow(tmp_path, 'workspace/notes/managed') == 'refused'
    assert _r7_ledger(tmp_path)['dirty_since'] is not None
    report = _r7_finish(tmp_path)
    assert report['used_bytes'] == quota.owner_logical_usage_bytes(tmp_path, exact=True)


# LLM: R7-Q1：维护写完状态后在不阻塞的配额锁下刷新所在目录行：干净完整的表核过后写回当前目录戳；无账不建锁文件、
#   脏账不改账。首拍可因预算合法分片，必须完成原维护续作后再核日周期；账脏时仍下一拍续作，不等整天。
# 函数用途: 验证宿主行刷新与待对账触发维护。
@pytest.mark.parametrize('quota_max_entries', [None, 1], ids=['default-budget', 'partial-first-slice'])
def test_r8_maintenance_refreshes_host_rows_and_runs_while_quota_dirty(tmp_path, quota_max_entries, monkeypatch):
    from agent_py_agent.agent.common.json_io import write_json_file_atomic_unlocked
    from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    _r7_clear_scans()
    fresh = tmp_path / 'fresh'
    fresh.mkdir()
    assert quota.refresh_owner_quota_host_rows(fresh, ('data', '')) is False
    assert not (fresh / '.owner-quota.lock').exists()
    home = ensure_my_agent_home(tmp_path / 'home')
    owner = home.owner_home_dir
    quota.OwnerQuotaEnforcer(owner, max_bytes=1 << 30)
    with monkeypatch.context() as first:
        if quota_max_entries == 1:
            # 首片发出后被换出，让真实留存服务留下独立于配额的扫描责任。
            original_budget = RetentionScanBudget.default

            def expired_budget(config=None):
                budget = original_budget(config)
                budget.deadline = time.monotonic() - 1
                return budget

            first.setattr(RetentionScanBudget, 'default', staticmethod(expired_budget))
        assert maintenance.run_owner_retention_if_due(
            home, now=3_000_000_000, quota_max_entries=quota_max_entries).ran
    _r7_finish(owner)
    state_path = owner / 'data' / 'maintenance.json'
    if quota_max_entries == 1:
        assert _r7_ledger(owner)['dirty_since'] is None
        assert _r7_ledger(owner)['reconcile_cursor']['complete'] is True
        assert json.loads(state_path.read_text())['maintenance_partial'] is True
        assert json.loads(state_path.read_text())['retention_scan_partial'] is True
        assert maintenance.owner_maintenance_due(owner, now=3_000_000_060)
    # 单项/时间预算都可能留下维护续作；只清配额账不会清除原维护状态里的这份责任。
    for _ in range(100):
        state = json.loads(state_path.read_text())
        if state['maintenance_partial'] is False:
            break
        continued = maintenance.run_owner_retention_if_due(
            home, now=3_000_000_000, quota_max_entries=4096, quota_max_ms=5000)
        assert continued.ran
        if state['retention_scan_partial']:
            # 配额已经对齐也不能清除留存的独立义务；下一拍须沿原留存服务推进。
            assert continued.retention is not None and continued.retention.applied
            assert json.loads(state_path.read_text())['retention_scan_partial'] is continued.retention.scan_partial
        else:
            assert continued.retention is None
    else:
        pytest.fail(f'owner maintenance did not finish: {state}')
    _r7_finish(owner)
    assert json.loads(state_path.read_text())['maintenance_partial'] is False
    assert not maintenance.owner_maintenance_due(owner, now=3_000_000_060)
    write_json_file_atomic_unlocked(owner / 'data' / 'maintenance.json',
                                    {**json.loads((owner / 'data' / 'maintenance.json').read_text()), 'pad': 'p' * 64})
    info = (owner / 'data').stat()
    assert _r7_ledger(owner)['reconcile_cursor']['dir_stamps']['data'][2:4] != [info.st_mtime_ns, info.st_ctime_ns]
    assert quota.refresh_owner_quota_host_rows(owner, ('data', '')) is True
    rows = _r7_ledger(owner)['reconcile_cursor']['dir_stamps']
    assert rows['data'][2:4] == [info.st_mtime_ns, info.st_ctime_ns]
    assert quota._verify_quota_metadata(owner, _r7_ledger(owner)['reconcile_cursor'])
    ledger = _r7_ledger(owner)
    ledger['dirty_since'] = 1.0
    (owner / '.owner-quota-ledger.json').write_text(json.dumps(ledger))
    assert quota.refresh_owner_quota_host_rows(owner, ('data', '')) is False
    assert maintenance.owner_maintenance_due(owner, now=3_000_000_060)
    (owner / '.owner-quota-ledger.json').write_text('{"corrupt": true}')
    assert not maintenance.owner_maintenance_due(owner, now=3_000_000_060)
    (owner / '.owner-quota-ledger.json').unlink()
    assert not maintenance.owner_maintenance_due(owner, now=3_000_000_060)


# LLM: R7-QUOTA-01：大目录需lstat定性的锁名超过额度且行里记有计费锁时，名字计数无法在额度内证明计费项数未变，
#   目录戳一变就关闭式拒绝；准入外新的普通文件按名字即可发现。
# 函数用途: 验证超过256个计费锁名的大目录不再被区间判断放行。
@pytest.mark.parametrize('placement', ['root', 'subdir'])
def test_r8_large_directory_with_unclassified_billed_locks_fails_closed(tmp_path, placement):
    _r7_clear_scans()
    directory = tmp_path if placement == 'root' else tmp_path / 'locks'
    directory.mkdir(exist_ok=True)
    for index in range(300):
        (directory / f'{index:04d}.lock').write_bytes(b'1')
    (tmp_path / 'other').mkdir()
    _r7_finish(tmp_path)
    assert _r7_grow(tmp_path, 'other/managed') == 'ok'
    assert _r7_ledger(tmp_path)['dirty_since'] is None
    (directory / 'oob-new.bin').write_bytes(b'z' * (2 << 20))
    name = 'other/managed' if placement == 'root' else 'locks/managed'
    assert _r7_grow(tmp_path, name, max_bytes=1 << 20) == 'refused'
    assert _r7_ledger(tmp_path)['dirty_since'] is not None


# LLM: R7-QUOTA-01：空锁名再多也只lstat额度个；行里没有计费锁时抽查全不计费且名字可定性项数相符才放行，
#   准入外新的普通文件因名字计数不符被拦下，新增空锁侧车仍放行。
# 函数用途: 验证空锁密集大目录的放行与拦截都只靠有界lstat。
def test_r8_empty_lock_heavy_directory_uses_bounded_lock_stats(tmp_path, monkeypatch):
    _r7_clear_scans()
    for index in range(1000):
        (tmp_path / f'{index:05d}.lock').touch()
    for index in range(200):
        (tmp_path / f'payload-{index:04d}.bin').write_bytes(b'x')
    _r7_finish(tmp_path)
    calls = {'lock_stat': 0}
    original = os.stat

    # 函数用途: 统计按名字对锁文件的lstat。
    def counted(path, *args, **kwargs):
        if isinstance(path, str) and path.endswith('.lock') and kwargs.get('dir_fd') is not None:
            calls['lock_stat'] += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'stat': counted}))
    assert _r7_grow(tmp_path) == 'ok'
    assert calls['lock_stat'] <= quota._QUOTA_VERIFY_BUDGET_ENTRIES
    (tmp_path / 'new-sidecar.lock').touch()
    calls['lock_stat'] = 0
    assert _r7_grow(tmp_path) == 'ok'
    assert calls['lock_stat'] <= quota._QUOTA_VERIFY_BUDGET_ENTRIES
    assert _r7_ledger(tmp_path)['dirty_since'] is None
    (tmp_path / 'oob.bin').write_bytes(b'z')
    assert _r7_grow(tmp_path) == 'refused'


# LLM: R7-Q2：行在上限内的大目录按名字核对至多读上限+1项，超过即关闭式拒绝；行记录已超过上限的目录前台不枚举、
#   留给后台对账（披露残留），下一轮扫描补正总量。两种情形持锁时间都不随单目录规模增长。
# 函数用途: 验证名字枚举在上限处停止，以及超上限目录交后台补正。
@pytest.mark.parametrize('row_over_limit', [False, True])
def test_r8_large_directory_name_enumeration_is_bounded(tmp_path, monkeypatch, row_over_limit):
    _r7_clear_scans()
    for index in range(400):
        (tmp_path / f'{index:05d}').write_bytes(b'x')
    _r7_finish(tmp_path)
    limit = 300 if row_over_limit else 450
    monkeypatch.setattr(quota, '_QUOTA_LARGE_DIR_MAX_ENTRIES', limit)
    raw = os.scandir
    seen = [0]

    # 类用途: 转发真实目录流并统计读出的目录项。
    class Counting:
        def __init__(self, *args):
            self.inner = raw(*args)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.inner.__exit__(*args)

        def __iter__(self):
            for entry in self.inner:
                seen[0] += 1
                yield entry

    for index in range(100):
        (tmp_path / f'oob-{index:03d}.bin').write_bytes(b'z' * 1024)
    monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'scandir': Counting}))
    if not row_over_limit:
        assert _r7_grow(tmp_path) == 'refused'
        assert seen[0] <= limit + 1
        return
    assert _r7_grow(tmp_path) == 'ok'
    assert seen[0] == 0
    monkeypatch.setattr(quota, 'os', os)
    report = _r7_finish(tmp_path)
    assert report['used_bytes'] == 400 + 100 * 1024 + 1
    assert _r7_ledger(tmp_path)['dirty_since'] is None


# LLM: R7-QUOTA-02：发布前的漂移清点每轮只建一次，逐项交还对账片，单片清点项数受本片额度约束；热续扫跨片走完后
#   总量含走过之后新增的内容、账本干净、目录表全量核验通过。
# 函数用途: 验证漂移清点的真实目录项额度与跨片续作。
def test_r8_drift_settlement_is_budgeted_across_slices(tmp_path, monkeypatch):
    _r7_clear_scans()
    for number in range(40):
        directory = tmp_path / f'd{number:03d}'
        directory.mkdir()
        for index in range(10):
            (directory / f'{index:04d}.bin').write_bytes(b'x')
    _r7_finish(tmp_path)
    assert not quota.reconcile_owner_quota_slice(tmp_path, max_entries=64, max_ms=5000)['complete']
    for index in range(3000):
        (tmp_path / 'd000' / f'new-{index:05d}.bin').write_bytes(b'x')
    original = quota._settle_quota_pass_drift
    sweeps = []

    # 函数用途: 记录每轮建立清点的次数。
    def counted(root, scan):
        sweeps.append(root)
        return original(root, scan)

    monkeypatch.setattr(quota, '_settle_quota_pass_drift', counted)
    reports = []
    for _ in range(200):
        reports.append(quota.reconcile_owner_quota_slice(tmp_path, max_entries=64, max_ms=5000))
        if reports[-1]['complete']:
            break
    assert reports[-1]['complete'] and len(sweeps) == 1
    budget = max(1024, 64 * 4)
    assert all(row['enumerated_entries'] + row['settled_entries'] <= budget for row in reports)
    assert sum(row['settled_entries'] for row in reports) >= 3010
    assert reports[-1]['used_bytes'] == quota.owner_logical_usage_bytes(tmp_path, exact=True) == 3400
    assert _r7_ledger(tmp_path)['dirty_since'] is None
    assert quota._verify_quota_metadata(tmp_path, reports[-1]['cursor'])


# LLM: R7-QUOTA-02：重扫到一半遇冷恢复（缓存淘汰、重启或其它写入）的目录不从头重扫，本轮照常发布但置脏，
#   反复冷恢复也能走完；下一轮正常扫描补正后账本恢复干净。
# 函数用途: 验证漂移清点在每片冷恢复时不活锁。
def test_r8_drift_settlement_converges_under_cold_resumes(tmp_path):
    _r7_clear_scans()
    for number in range(40):
        directory = tmp_path / f'd{number:03d}'
        directory.mkdir()
        for index in range(10):
            (directory / f'{index:04d}.bin').write_bytes(b'x')
    _r7_finish(tmp_path)
    assert not quota.reconcile_owner_quota_slice(tmp_path, max_entries=64, max_ms=5000)['complete']
    for index in range(3000):
        (tmp_path / 'd000' / f'new-{index:05d}.bin').write_bytes(b'x')
    for _ in range(200):
        _r7_clear_scans()
        report = quota.reconcile_owner_quota_slice(tmp_path, max_entries=64, max_ms=5000)
        if report['complete']:
            break
    assert report['complete'] and _r7_ledger(tmp_path)['dirty_since'] is not None
    assert _r7_grow(tmp_path, 'd001/managed') == 'refused'
    report = _r7_finish(tmp_path, max_entries=64)
    assert report['used_bytes'] == quota.owner_logical_usage_bytes(tmp_path, exact=True) == 3400
    assert _r7_ledger(tmp_path)['dirty_since'] is None


# LLM: R7-QUOTA-02：root只在本轮连续推进中证明只被本进程写账本改动时才免于重扫；对账进行中root里的准入外新文件
#   仍在发布前补正进总量与root行。
# 函数用途: 验证root连续性判断不漏掉对账期间root的准入外增删。
def test_r8_root_out_of_band_change_during_pass_is_settled(tmp_path):
    _r7_clear_scans()
    for number in range(40):
        directory = tmp_path / f'd{number:03d}'
        directory.mkdir()
        for index in range(10):
            (directory / f'{index:04d}.bin').write_bytes(b'x')
    _r7_finish(tmp_path)
    assert not quota.reconcile_owner_quota_slice(tmp_path, max_entries=64, max_ms=5000)['complete']
    (tmp_path / 'oob.bin').write_bytes(b'z' * 4096)
    report = _r7_finish(tmp_path, max_entries=64)
    assert report['used_bytes'] == quota.owner_logical_usage_bytes(tmp_path, exact=True) == 400 + 4096
    assert quota._verify_quota_metadata(tmp_path, report['cursor'])


def test_r8_public_maintenance_forwards_explicit_quota_budget(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / 'home')
    original = quota.reconcile_owner_quota_slice
    calls = []

    # 函数用途: 记录对账片额度并调用原实现。
    def recorded(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(quota, 'reconcile_owner_quota_slice', recorded)
    result = maintenance.run_owner_retention_if_due(
        home, now=2_000_000_000, include_global_indexes=False,
        quota_max_entries=7, quota_max_ms=5)
    assert result.ran and len(calls) == 1
    assert calls[0]['max_entries'] == 7 and calls[0]['max_ms'] <= 5


# LLM: R7-Q4：保留发现完成后，配额开关与load_errors均不得重复日维护；配额关闭不产生配额欠账。
#   领域通道可按真实预算续片；配额开启时追赶也只续轻量片，不重置日节拍。
# LLM: 调度仓库的真实索引在维护前初始化；不能在干净基线后新增未受控文件，再要求配额放过增长。
# 函数用途: 验证配额关闭与配额开启在正常路径与延期路径下的维护节拍与保留调用次数。
@pytest.mark.parametrize('quota_enabled', [False, True])
@pytest.mark.parametrize('load_error', [False, True])
def test_r8_quota_disabled_and_enabled_continuation_cadence(tmp_path, monkeypatch, quota_enabled, load_error):
    import dataclasses

    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionError
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    # 本例核配额续片的日节拍，不要求真实文件系统在25ms内完成保留发现。
    # 默认deadline暂停及保留续片义务由下方独立用例验证，条目/字节预算仍真实生效。
    monkeypatch.setattr(time, 'monotonic', lambda: 0.0)
    _r7_clear_scans()
    home = ensure_my_agent_home(tmp_path / 'home')
    owner = home.owner_home_dir
    for d in range(300):
        sub = owner / 'workspace' / 'tree' / f'a{d // 50:02d}' / f'b{d:04d}'
        sub.mkdir(parents=True, exist_ok=True)
        for f in range(5):
            (sub / f'f{f}').write_bytes(b'x')
    if quota_enabled:
        quota_payload = json.loads((owner / 'quota.json').read_text())
        quota_payload['max_disk_mb'] = 1024
        (owner / 'quota.json').write_text(json.dumps(quota_payload))
        from agent_py_agent.agent.scheduler.repository import (
            SchedulerJobCreateRequest,
            SchedulerRepository,
        )

        enforcer = quota.owner_quota_enforcer_from_policy(owner)
        repository = SchedulerRepository(owner / 'data' / 'scheduler', owner_provider='feishu', owner_kind='user',
                                         owner_id='u-1', default_timezone='Asia/Shanghai', quota_enforcer=enforcer)
    real_apply = maintenance.apply_owner_retention
    retention_calls = [0]

    # 函数用途: 统计apply_owner_retention调用次数并按参数注入加载错误。
    def counted_apply(*args, **kwargs):
        retention_calls[0] += 1
        plan = real_apply(*args, **kwargs)
        if not load_error:
            return plan
        error = MemoryRetentionError('MEMORY_RETENTION_PIN_SOURCE_UNREADABLE', 'memory/x.jsonl', 'OSError')
        return dataclasses.replace(plan, errors=(*plan.errors, error))

    monkeypatch.setattr(maintenance, 'apply_owner_retention', counted_apply)
    start = 3_000_000_000

    def daily_runs(day):
        runs, full_runs = [], []
        for tick in range(30):
            path = owner / 'data' / 'maintenance.json'
            before = json.loads(path.read_text()) if path.exists() else {}
            result = maintenance.run_owner_retention_if_due(home, now=day + tick * 60)
            if not result.ran:
                continue
            runs.append(tick)
            if result.retention is not None:
                full_runs.append(tick)
            else:
                # 通道的真实墙钟预算也可产生续片；它必须继承原欠账与日节拍，不能另跑日维护。
                assert tick > 0
                assert before['maintenance_partial'] is True or quota_enabled
                after = json.loads(path.read_text())
                assert before['last_attempt_at'] == after['last_attempt_at'] == day
        assert full_runs == [0]
        return runs

    day1_runs = daily_runs(start)
    state = json.loads((owner / 'data' / 'maintenance.json').read_text())
    if not quota_enabled:
        assert day1_runs[0] == 0
        assert retention_calls[0] == 1
        assert state['maintenance_partial'] is False
    else:
        assert len(day1_runs) > 1
        assert retention_calls[0] == 1
        assert state['maintenance_partial'] is False
        ledger = json.loads((owner / '.owner-quota-ledger.json').read_text())
        assert ledger['dirty_since'] is None and ledger['reconcile_cursor']['complete'] is True
    day2_runs = daily_runs(start + 86400)
    assert retention_calls[0] == 2
    if not quota_enabled:
        assert day2_runs[0] == 0
    else:
        maint_cursor = state['storage_maintenance'].get('cursors', {}).get('cache_tmp_trash') or {}
        assert not any(
            k in maint_cursor
            for k in ('dir_stamps', 'base_rows', 'scan_rows', 'dir_batch', 'prep', 'orphans')
        )
        created, reused = repository.create_job(SchedulerJobCreateRequest(
            name='job-1', prompt='execute 1', thread_id='thread-1', source_task_id='task-1',
            schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': 1_000}, misfire_grace_seconds=None,
            skill_refs=[], source_request_id='request:1', now=901))
        assert reused is False and created['name'] == 'job-1'
        assert _r7_ledger(owner)['dirty_since'] is None
        assert (
            quota.parse_owner_quota_disk_mb('1') == 1
            and quota.parse_owner_quota_disk_mb(True) is None
            and quota.parse_owner_quota_disk_mb(float('inf')) is None
        )


def test_quota_continuation_reenters_partial_retention_before_daily_cadence(tmp_path, monkeypatch):
    from dataclasses import replace

    from agent_py_agent.agent.memory_store import retention_scan_budget as budgets
    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionError
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / 'home')
    policy = json.loads((home.owner_home_dir / 'quota.json').read_text())
    policy['max_disk_mb'] = 1024
    (home.owner_home_dir / 'quota.json').write_text(json.dumps(policy))
    original = maintenance.apply_owner_retention
    plans = []

    def counted(*args, **kwargs):
        clock = [0.0]

        def monotonic():
            clock[0] += .03
            return clock[0]

        # 两次真实默认deadline暂停，再允许按原条目/字节预算完成。
        with monkeypatch.context() as patch:
            patch.setattr(budgets, 'time', SimpleNamespace(
                monotonic=monotonic if len(plans) < 2 else lambda: 0.0))
            plan = original(*args, **kwargs)
        plans.append(plan)
        return replace(plan, errors=(*plan.errors, MemoryRetentionError(
            'MEMORY_RETENTION_PIN_SOURCE_UNREADABLE', 'memory/x.jsonl', 'OSError')))

    monkeypatch.setattr(maintenance, 'apply_owner_retention', counted)
    start = 3_000_000_000
    for tick in range(30):
        maintenance.run_owner_retention_if_due(home, now=start + tick * 60)
        state = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
        if tick < 2:
            assert len(plans) == tick + 1 and plans[-1].scan_partial is True
            assert state['retention_scan_partial'] is True and state['maintenance_partial'] is True
    assert [plan.scan_partial for plan in plans] == [True, True, False]
    assert state['retention_scan_partial'] is False and state['maintenance_partial'] is False
    ledger = _r7_ledger(home.owner_home_dir)
    assert ledger['dirty_since'] is None and ledger['reconcile_cursor']['complete'] is True


# LLM: R8-QUOTA-01/02：漂移补扫期间发生真实文件删除竞态或异常时必须保留dirty并拒绝增长；已有大目录漂移补扫的真实scandir迭代必须逐项受单片预算上限约束。
# 函数用途: 验证漂移补扫异常不发布干净旧账本且已有大目录真实枚举严格遵守切片预算。
def test_r8_settlement_oserror_keeps_dirty_and_large_dir_rescan_obeys_raw_scandir_budget(tmp_path, monkeypatch):
    _r7_clear_scans()
    race_root = tmp_path / 'race_owner'
    race_root.mkdir()
    for name, count in (('a', 10), ('z', 200)):
        sub = race_root / name
        sub.mkdir()
        for idx in range(count):
            (sub / f'{idx:05d}.bin').write_bytes(b'x')
    assert _r7_finish(race_root)['used_bytes'] == 210
    partial = quota.reconcile_owner_quota_slice(race_root, max_entries=64, max_ms=5000)
    assert not partial['complete'] and partial['cursor']['dir_stamps']['a'][7] == 10
    (race_root / 'a' / 'new-big.bin').write_bytes(b'y' * (2 * 1024 * 1024))
    victim = race_root / 'a' / '00000.bin'
    deleted = [False]
    real_scandir = os.scandir

    # 类用途: 在目标目录项stat前触发一次真实文件删除以复现漂移补扫竞态。
    class _DeleteBeforeStat:
        def __init__(self, entry):
            self.entry = entry

        def __getattr__(self, attr):
            return getattr(self.entry, attr)

        def stat(self, **kwargs):
            if self.entry.name == victim.name and not deleted[0]:
                victim.unlink()
                deleted[0] = True
            return self.entry.stat(**kwargs)

    # 类用途: 包装os.scandir迭代器以注入真实删除竞态。
    class _DeleteRaceScandir:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            self.inner.__enter__()
            return self

        def __exit__(self, *args):
            return self.inner.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            return _DeleteBeforeStat(next(self.inner))

        def close(self):
            self.inner.close()

    monkeypatch.setattr(quota, 'os', SimpleNamespace(**{
        **vars(os), 'scandir': lambda *args, **kwargs: _DeleteRaceScandir(real_scandir(*args, **kwargs))
    }))
    _r7_finish(race_root)
    monkeypatch.setattr(quota, 'os', os)
    assert deleted[0] is True
    assert _r7_ledger(race_root)['dirty_since'] is not None
    with pytest.raises((quota.OwnerQuotaUnavailable, quota.OwnerQuotaExceeded)):
        with quota.OwnerQuotaEnforcer(race_root, max_bytes=1024 * 1024).reserve(
            [quota.OwnerQuotaChange(race_root / 'z' / 'managed', 1)]
        ):
            (race_root / 'z' / 'managed').write_bytes(b'z')
    recovered = _r7_finish(race_root)
    assert recovered['complete'] and recovered['used_bytes'] == 2 * 1024 * 1024 + 209
    assert _r7_ledger(race_root)['dirty_since'] is None

    _r7_clear_scans()
    budget_root = tmp_path / 'budget_owner'
    budget_root.mkdir()
    for name, count in (('a', 4096), ('z', 600)):
        sub = budget_root / name
        sub.mkdir()
        for idx in range(count):
            (sub / f'{idx:05d}.bin').write_bytes(b'x')
    assert _r7_finish(budget_root, max_entries=10000)['used_bytes'] == 4696
    partial_large = quota.reconcile_owner_quota_slice(budget_root, max_entries=4200, max_ms=5000)
    assert not partial_large['complete'] and partial_large['cursor']['dir_stamps']['a'][7] == 4096
    (budget_root / 'a' / 'new.bin').write_bytes(b'y')
    scandir_count = [0]

    # 类用途: 统计真实os.scandir迭代返回的目录项数。
    class _ScandirCounter:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            self.inner.__enter__()
            return self

        def __exit__(self, *args):
            return self.inner.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            item = next(self.inner)
            scandir_count[0] += 1
            return item

        def close(self):
            self.inner.close()

    monkeypatch.setattr(quota, 'os', SimpleNamespace(**{
        **vars(os), 'scandir': lambda *args, **kwargs: _ScandirCounter(real_scandir(*args, **kwargs))
    }))
    for _ in range(40):
        before = scandir_count[0]
        report = quota.reconcile_owner_quota_slice(budget_root, max_entries=64, max_ms=5000)
        assert scandir_count[0] - before <= 1024
        if report['complete']:
            break
    monkeypatch.setattr(quota, 'os', os)
    assert report['complete'] and report['used_bytes'] == 4697


# LLM: R10-QUOTA-01：主枚举期间未消费普通文件删除、续点子目录消失或递归子目录消失均标记metadata_invalidated与dirty，
#   中间片、强制冷恢复与完成片均拒绝超额受控增长，下一轮无异常对账恢复准确字节与干净状态；容量上限降级仍允许正常受控写。
# 函数用途: 验证主枚举观察失效与容量降级的语义分离及跨片/冷恢复安全闭环。
@pytest.mark.parametrize('delete', [False, True])
@pytest.mark.parametrize('cold_after_invalidation', [False, True])
def test_r10_main_scan_deletion_and_subdir_disappearance_preserve_invalidation(
    tmp_path, delete, cold_after_invalidation
):
    _r7_clear_scans()
    root = tmp_path / f'owner_{int(delete)}_{int(cold_after_invalidation)}'
    root.mkdir()
    for dirname, count in (('a', 10), ('z', 200)):
        directory = root / dirname
        directory.mkdir()
        for idx in range(count):
            (directory / f'{idx:05d}.bin').write_bytes(b'x')
    first = _r7_finish(root)
    assert first['used_bytes'] == 210
    partial = quota.reconcile_owner_quota_slice(root, max_entries=64, max_ms=5000)
    assert not partial['complete']
    assert partial['cursor']['dir_stamps']['a'][7] == 10
    assert partial['cursor']['last_relpath'] < 'z/00060.bin'
    (root / 'a' / 'new-big.bin').write_bytes(b'y' * (2 * 1024 * 1024))
    if delete:
        (root / 'z' / '00060.bin').unlink()
    mid = quota.reconcile_owner_quota_slice(root, max_entries=64, max_ms=5000)
    assert not mid['complete']
    if delete:
        assert mid['cursor']['metadata_complete'] is False
        assert mid['cursor'].get('metadata_invalidated') is True
        assert _r7_ledger(root)['dirty_since'] is not None
        with pytest.raises((quota.OwnerQuotaUnavailable, quota.OwnerQuotaExceeded)):
            with quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024).reserve(
                [quota.OwnerQuotaChange(root / 'z' / 'mid_managed', 1)]
            ):
                (root / 'z' / 'mid_managed').write_bytes(b'z')
    if cold_after_invalidation:
        _r7_clear_scans()
    report = _r7_finish(root)
    ledger = _r7_ledger(root)
    actual_before = quota.owner_logical_usage_bytes(root, exact=True)
    with pytest.raises((quota.OwnerQuotaUnavailable, quota.OwnerQuotaExceeded)):
        with quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024).reserve(
            [quota.OwnerQuotaChange(root / 'z' / 'managed', 1)]
        ):
            (root / 'z' / 'managed').write_bytes(b'z')
    assert (ledger['dirty_since'] is not None) or (ledger['used_bytes'] == actual_before)
    recovered = _r7_finish(root)
    recovered_ledger = _r7_ledger(root)
    assert recovered['complete'] and recovered['used_bytes'] == actual_before
    assert recovered_ledger['dirty_since'] is None
    assert recovered_ledger['reconcile_cursor'].get('metadata_complete') is True
    assert not recovered_ledger['reconcile_cursor'].get('metadata_invalidated')

    # 续点子目录在冷恢复前消失：同样标记metadata_invalidated与dirty并拒绝超额受控增长。
    if delete and cold_after_invalidation:
        _r7_clear_scans()
        sub_root = tmp_path / 'subdir_vanish'
        sub_root.mkdir()
        for name, count in (('a', 10), ('m_sub', 80), ('z', 80)):
            d = sub_root / name
            d.mkdir()
            for idx in range(count):
                (d / f'{idx:05d}.bin').write_bytes(b'x')
        assert _r7_finish(sub_root)['used_bytes'] == 170
        p1 = quota.reconcile_owner_quota_slice(sub_root, max_entries=64, max_ms=5000)
        assert not p1['complete'] and p1['cursor']['last_relpath'].startswith('m_sub/')
        (sub_root / 'a' / 'big.bin').write_bytes(b'y' * (2 * 1024 * 1024))
        for item in (sub_root / 'm_sub').iterdir():
            item.unlink()
        (sub_root / 'm_sub').rmdir()
        _r7_clear_scans()
        done = _r7_finish(sub_root)
        assert done['complete']
        assert _r7_ledger(sub_root)['dirty_since'] is not None
        assert done['cursor'].get('metadata_invalidated') is True
        with pytest.raises((quota.OwnerQuotaUnavailable, quota.OwnerQuotaExceeded)):
            with quota.OwnerQuotaEnforcer(sub_root, max_bytes=1024 * 1024).reserve(
                [quota.OwnerQuotaChange(sub_root / 'z' / 'managed', 1)]
            ):
                (sub_root / 'z' / 'managed').write_bytes(b'z')
        rec = _r7_finish(sub_root)
        assert rec['used_bytes'] == quota.owner_logical_usage_bytes(sub_root, exact=True)
        assert _r7_ledger(sub_root)['dirty_since'] is None


# LLM: R11-QUOTA-01：小owner前台有界快照(_bounded_quota_snapshot)遇到并发删除触发metadata_invalidated时，
#   严禁回退到旧干净账本放行超额增长，必须立即将dirty与metadata_invalidated持久化到账本/游标并同步到热续扫状态；
#   非增长修复仍允许执行且保持dirty，下一轮对账收敛后恢复正常准入。
# 函数用途: 验证前台快照观察失效不回退旧账本、热续扫同步与非增长修复语义。
@pytest.mark.parametrize('invalidate', [False, True])
def test_r11_foreground_snapshot_invalidation_never_falls_back_to_stale_ledger(
    tmp_path, monkeypatch, invalidate
):
    _r7_clear_scans()
    root = tmp_path / f'fg_owner_{int(invalidate)}'
    root.mkdir()
    for idx in range(22):
        d = root / f'a{idx:02d}'
        d.mkdir()
        (d / '0.bin').write_bytes(b'x')
    first = _r7_finish(root)
    assert first['used_bytes'] == 22
    assert _r7_ledger(root)['dirty_since'] is None

    if invalidate:
        real_scandir = os.scandir
        triggered = [False]

        class _FgRaceEntry:
            def __init__(self, entry, parent_fd):
                self._entry = entry
                self._parent_fd = parent_fd

            def __getattr__(self, name):
                return getattr(self._entry, name)

            def stat(self, **kwargs):
                if not triggered[0] and self._entry.name == '0.bin':
                    try:
                        parent_info = os.fstat(self._parent_fd)
                        target_info = (root / 'a16').stat()
                        if (parent_info.st_dev, parent_info.st_ino) == (
                            target_info.st_dev,
                            target_info.st_ino,
                        ):
                            triggered[0] = True
                            (root / 'a12' / 'big.bin').write_bytes(b'y' * (2 * 1024 * 1024))
                            (root / 'a16' / '0.bin').unlink()
                    except OSError:
                        pass
                return self._entry.stat(**kwargs)

        class _FgRaceScandir:
            def __init__(self, inner, fd_arg):
                self._inner = inner
                self._fd_arg = fd_arg if isinstance(fd_arg, int) else -1

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def __iter__(self):
                return self

            def __next__(self):
                return _FgRaceEntry(next(self._inner), self._fd_arg)

            def close(self):
                self._inner.close()

        monkeypatch.setattr(
            quota,
            'os',
            SimpleNamespace(
                **{
                    **vars(os),
                    'scandir': lambda fd, *a, **kw: _FgRaceScandir(real_scandir(fd, *a, **kw), fd),
                }
            ),
        )

    target = root / 'a21' / 'new.bin'
    enforcer = quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024)
    if not invalidate:
        with enforcer.reserve([quota.OwnerQuotaChange(target, 1)]):
            target.write_bytes(b'z')
        assert _r7_ledger(root)['used_bytes'] == 23
        assert _r7_ledger(root)['dirty_since'] is None
        return

    with pytest.raises(quota.OwnerQuotaUnavailable):
        with enforcer.reserve([quota.OwnerQuotaChange(target, 1)]):
            target.write_bytes(b'z')
    assert not target.exists()
    ledger = _r7_ledger(root)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_complete') is False
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True

    # 快照未完成/失效期间，非增长修复仍允许执行，且保持dirty与metadata_invalidated。
    (root / 'a17' / 'tmp.bin').write_bytes(b'x')
    triggered[0] = False
    orig_stat = _FgRaceEntry.stat

    def _stat_unlink_tmp(self, **kwargs):
        if not triggered[0] and self._entry.name == 'tmp.bin':
            triggered[0] = True
            try:
                (root / 'a17' / 'tmp.bin').unlink()
            except OSError:
                pass
        return orig_stat(self, **kwargs)

    _FgRaceEntry.stat = _stat_unlink_tmp
    existing = root / 'a00' / '0.bin'
    with enforcer.reserve([quota.OwnerQuotaChange(existing, 1)]):
        existing.write_bytes(b'w')
    monkeypatch.setattr(quota, 'os', os)
    ledger_after_repair = _r7_ledger(root)
    assert ledger_after_repair['dirty_since'] is not None
    assert ledger_after_repair['reconcile_cursor'].get('metadata_invalidated') is True

    # 下一轮完整对账恢复精确用量并清除dirty。
    recovered = _r7_finish(root)
    assert recovered['used_bytes'] == 2 * 1024 * 1024 + 21
    assert _r7_ledger(root)['dirty_since'] is None
    assert _r7_ledger(root)['reconcile_cursor'].get('metadata_complete') is True
    assert not _r7_ledger(root)['reconcile_cursor'].get('metadata_invalidated')


# LLM: 前台快照观察到失效后必须先持久化dirty与metadata_invalidated检查点，再执行上阶段结算或前像读取。
# 函数用途: 回归测试R12-QUOTA-01前像读取异常与分阶段结算异常均不会丢失已观察到的快照失效状态。
@pytest.mark.parametrize('failure_mode', ['preimage_stat_error', 'prior_stage_settlement_error'])
def test_r12_invalidated_preimage_and_staged_settlement_errors_preserve_dirty_state(
    tmp_path,
    monkeypatch,
    failure_mode,
):
    root = tmp_path / 'owner'
    root.mkdir()
    for idx in range(22):
        sub = root / f'a{idx:02d}'
        sub.mkdir()
        (sub / '0.bin').write_bytes(b'x')
    assert _r7_finish(root)['used_bytes'] == 22

    real_scandir = os.scandir
    target_info = (root / 'a16').stat()
    triggered = [False]

    class _Entry:
        def __init__(self, entry, fd_arg):
            self._entry = entry
            self._fd_arg = fd_arg

        def __getattr__(self, name: str):
            return getattr(self._entry, name)

        def stat(self, **kwargs):
            info = os.fstat(self._fd_arg)
            if (
                not triggered[0]
                and self._entry.name == '0.bin'
                and (info.st_dev, info.st_ino) == (target_info.st_dev, target_info.st_ino)
            ):
                triggered[0] = True
                (root / 'a12' / 'large.bin').write_bytes(b'y' * (2 * 1024 * 1024))
                (root / 'a16' / '0.bin').unlink()
            return self._entry.stat(**kwargs)

    class _Scandir:
        def __init__(self, fd_arg):
            self._fd_arg = fd_arg
            self._inner = real_scandir(fd_arg)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            return _Entry(next(self._inner), self._fd_arg)

        def close(self):
            self._inner.close()

    enforcer = quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024)
    if failure_mode == 'preimage_stat_error':
        existing = root / 'a00' / '0.bin'
        monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'scandir': _Scandir}))
        monkeypatch.setattr(quota, 'time', SimpleNamespace(**{**vars(quota.time), 'monotonic': lambda: 0.0}))

        def _fail_stat(*_a, **_kw):
            raise OSError('transient preimage read error')

        monkeypatch.setattr(quota, '_quota_sorted_stat', _fail_stat)
        with pytest.raises(OSError, match='transient preimage'):
            with enforcer.reserve([quota.OwnerQuotaChange(existing, 1)]):
                raise AssertionError('should not enter body')
        monkeypatch.undo()
    else:
        staged = root / 'a00' / 'stage.bin'
        target = root / 'a21' / 'new.bin'
        orig_commit = quota.OwnerQuotaAdmission.commit_delta
        failed = [False]

        def _transient_settlement_error(admission, **options):
            if not failed[0] and admission._before:
                failed[0] = True
                raise OSError('transient settlement read error')
            return orig_commit(admission, **options)

        with pytest.raises(OSError, match='transient settlement'):
            with enforcer.admission() as admission:
                admission.check([quota.OwnerQuotaChange(staged, 3)])
                staged.write_bytes(b'abc')
                monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'scandir': _Scandir}))
                monkeypatch.setattr(quota, 'time', SimpleNamespace(**{**vars(quota.time), 'monotonic': lambda: 0.0}))
                monkeypatch.setattr(quota.OwnerQuotaAdmission, 'commit_delta', _transient_settlement_error)
                admission.check([quota.OwnerQuotaChange(target, 1)])
        monkeypatch.undo()
        assert failed[0]
        assert not target.exists()
        assert _r7_ledger(root)['used_bytes'] == 25

    assert triggered[0]
    ledger = _r7_ledger(root)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reconcile_cursor'].get('metadata_complete') is False
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']

    # 显式选10ms故障预算，20ms延迟仍强制截断；不得依赖生产默认值制造脏账拒绝分支。
    monkeypatch.setattr(quota, '_FOREGROUND_SCAN_MAX_MS', 10.0)
    # 后续增长请求即使前台快照超时，也必须因已持久化的dirty_since与metadata_invalidated被拒绝。
    real_entries = quota._quota_entries
    delayed = [False]

    def _delayed_entries(owner, parts=()):
        for item in real_entries(owner, parts):
            if not delayed[0]:
                delayed[0] = True
                quota.time.sleep(0.02)
            yield item

    retry_target = root / 'a21' / 'retry.bin'
    monkeypatch.setattr(quota, '_quota_entries', _delayed_entries)
    with pytest.raises(quota.OwnerQuotaUnavailable):
        with enforcer.reserve([quota.OwnerQuotaChange(retry_target, 1)]):
            retry_target.write_bytes(b'z')
    monkeypatch.setattr(quota, '_quota_entries', real_entries)
    assert not retry_target.exists()


@pytest.mark.parametrize(
    'scenario',
    [
        'fg_scan_error_unstaged',
        'fg_scan_error_staged',
        'fg_checkpoint_error_unstaged',
        'fg_checkpoint_error_staged',
        'bg_new_pass_read_error',
        'bg_hot_read_error',
        'bg_new_pass_checkpoint_error',
        'bg_hot_checkpoint_error',
        'bg_new_pass_rename_error_cold',
        'bg_hot_rename_error_cold',
    ],
)
def test_r13_scan_and_checkpoint_exceptions_preserve_observed_invalidation(
    tmp_path,
    monkeypatch,
    scenario,
):
    """R13-QUOTA-01 & R14-QUOTA-01: 前台快照或后台切片观察到目录失效后若在后续目录读取、最终checkpoint或底层rename抛异常，仍须保留dirty_since与metadata_invalidated。"""
    _r7_clear_scans()
    root = tmp_path / 'owner'
    root.mkdir()
    for idx in range(22):
        sub = root / f'a{idx:02d}'
        sub.mkdir()
        (sub / '0.bin').write_bytes(b'x')
    _r7_finish(root)
    assert _r7_ledger(root)['used_bytes'] == 22

    enforcer = quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024)
    target_info = (root / 'a16').stat()
    events = []

    if scenario.startswith('fg_'):
        staged = scenario.endswith('_staged')
        mode = 'scan_error' if 'scan_error' in scenario else 'checkpoint_error'
        existing = root / 'a00' / '0.bin'
        stage = root / 'a00' / 'stage.bin'
        real_scandir = os.scandir
        real_write = quota._write_quota_ledger

        class _Entry:
            def __init__(self, entry, fd_arg):
                self._entry = entry
                self._fd_arg = fd_arg

            def __getattr__(self, name):
                return getattr(self._entry, name)

            def stat(self, **kwargs):
                info = os.fstat(self._fd_arg)
                if (
                    not events
                    and self._entry.name == '0.bin'
                    and (info.st_dev, info.st_ino) == (target_info.st_dev, target_info.st_ino)
                ):
                    events.append('filesystem_change')
                    (root / 'a12' / 'large.bin').write_bytes(b'y' * (2 * 1024 * 1024))
                    (root / 'a16' / '0.bin').unlink()
                return self._entry.stat(**kwargs)

        class _Entries:
            def __init__(self, fd_arg):
                self._fd_arg = fd_arg
                self._inner = real_scandir(fd_arg)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def __iter__(self):
                return self

            def __next__(self):
                if (
                    mode == 'scan_error'
                    and events == ['filesystem_change']
                    and (quota._QUOTA_SNAPSHOT_STATE.get() or {}).get('metadata_invalidated')
                ):
                    events.append('readdir_error_after_observed_invalidation')
                    raise OSError('transient next directory read error')
                return _Entry(next(self._inner), self._fd_arg)

            def close(self):
                self._inner.close()

        def _write(root_arg, data):
            if (
                mode == 'checkpoint_error'
                and events == ['filesystem_change']
                and data.get('dirty_since') is not None
                and data.get('reconcile_cursor', {}).get('metadata_invalidated')
            ):
                events.append('checkpoint_error_before_atomic_replacement')
                raise OSError('transient ledger checkpoint error')
            return real_write(root_arg, data)

        with pytest.raises(OSError, match='transient'):
            with enforcer.admission() as admission:
                if staged:
                    admission.check([quota.OwnerQuotaChange(stage, 3)])
                    stage.write_bytes(b'abc')
                monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'scandir': _Entries}))
                monkeypatch.setattr(quota, 'time', SimpleNamespace(**{**vars(quota.time), 'monotonic': lambda: 0.0}))
                monkeypatch.setattr(quota, '_write_quota_ledger', _write)
                try:
                    admission.check([quota.OwnerQuotaChange(existing, 1)])
                finally:
                    monkeypatch.undo()
    else:
        from agent_py_agent.agent.common import nofollow_fs as nf

        hot = '_hot_' in scenario
        if hot:
            active = quota.reconcile_owner_quota_slice(root, max_entries=8, max_ms=5000)
            assert not active['complete']
        fail_info = (root / 'a17').stat()
        orig_stat = os.stat
        orig_write = quota._write_quota_ledger
        orig_rename = os.rename
        failed = [False]

        def _stat_func(path_arg, *pos, **kw):
            fd_arg = kw.get('dir_fd')
            if fd_arg is not None and path_arg == '0.bin':
                at = os.fstat(fd_arg)
                if not events and (at.st_dev, at.st_ino) == (target_info.st_dev, target_info.st_ino):
                    events.append('filesystem_change')
                    (root / 'a12' / 'large.bin').write_bytes(b'y' * (2 * 1024 * 1024))
                    (root / 'a16' / '0.bin').unlink()
                if (
                    'read_error' in scenario
                    and events
                    and not failed[0]
                    and (at.st_dev, at.st_ino) == (fail_info.st_dev, fail_info.st_ino)
                ):
                    failed[0] = True
                    raise OSError('transient background stat failure')
            return orig_stat(path_arg, *pos, **kw)

        def _bg_write(owner_arg, ledger_arg):
            if (
                'checkpoint_error' in scenario
                and not failed[0]
                and ledger_arg.get('dirty_since') is not None
                and ledger_arg.get('reconcile_cursor', {}).get('metadata_invalidated')
            ):
                failed[0] = True
                raise OSError('transient background checkpoint failure')
            return orig_write(owner_arg, ledger_arg)

        def _bg_rename(src_arg, dst_arg, **kw):
            if 'rename_error' in scenario and events and not failed[0] and dst_arg == quota._QUOTA_LEDGER:
                failed[0] = True
                raise OSError('transient background rename failure')
            return orig_rename(src_arg, dst_arg, **kw)

        nf_os = SimpleNamespace(**{**vars(os), 'rename': _bg_rename, 'supports_dir_fd': os.supports_dir_fd | {_bg_rename}})
        monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'stat': _stat_func}))
        monkeypatch.setattr(quota, '_write_quota_ledger', _bg_write)
        monkeypatch.setattr(nf, 'os', nf_os)
        with pytest.raises(OSError, match='transient background'):
            quota.reconcile_owner_quota_slice(root, max_entries=100, max_ms=5000)
        monkeypatch.undo()
        assert failed[0]
        assert (os.getpid(), str(root)) not in quota._QUOTA_SCANS

    ledger = _r7_ledger(root)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reconcile_cursor'].get('metadata_complete') is False
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']

    retry_target = root / 'a21' / 'retry.bin'
    if scenario.endswith('_cold'):
        import subprocess
        import sys

        _r7_clear_scans()
        repo_root = str(quota.Path(quota.__file__).resolve().parents[3])
        child_code = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_py_agent.agent.user_space import owner_quota as q
root = Path(sys.argv[2]); target = root / 'a21' / 'retry.bin'
q._FOREGROUND_SCAN_MAX_MS = 10.0  # 显式故障预算，保留冷进程截断和原异常断言。
orig_entries = q._quota_entries
delayed = [False]
def _entries(owner, parts=()):
    for item in orig_entries(owner, parts):
        if not delayed[0]:
            delayed[0] = True
            time.sleep(0.02)
        yield item
q._quota_entries = _entries
try:
    with q.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024).reserve([q.OwnerQuotaChange(target, 1)]):
        target.write_bytes(b'z')
    print(json.dumps({'error': None}))
except (q.OwnerQuotaUnavailable, q.OwnerQuotaExceeded) as exc:
    print(json.dumps({'error': type(exc).__name__}))
"""
        proc = subprocess.run([sys.executable, '-c', child_code, repo_root, str(root)], check=True, capture_output=True, text=True)
        assert json.loads(proc.stdout)['error'] == 'OwnerQuotaUnavailable'
    else:
        monkeypatch.setattr(quota, '_FOREGROUND_SCAN_MAX_MS', 10.0)
        real_entries = quota._quota_entries
        delayed = [False]

        def _delayed_entries(owner, parts=()):
            for item in real_entries(owner, parts):
                if not delayed[0]:
                    delayed[0] = True
                    quota.time.sleep(0.02)
                yield item

        monkeypatch.setattr(quota, '_quota_entries', _delayed_entries)
        with pytest.raises(quota.OwnerQuotaUnavailable):
            with enforcer.reserve([quota.OwnerQuotaChange(retry_target, 1)]):
                retry_target.write_bytes(b'z')
        monkeypatch.setattr(quota, '_quota_entries', real_entries)
    assert not retry_target.exists()

    for _ in range(3):
        recovered = _r7_finish(root)
        if _r7_ledger(root)['dirty_since'] is None:
            break
    assert _r7_ledger(root)['dirty_since'] is None
    assert recovered['used_bytes'] == quota.owner_logical_usage_bytes(root, exact=True)


@pytest.mark.parametrize('stage_operation', ['create', 'delete'])
@pytest.mark.parametrize('inject', [False, True])
def test_r14_settlement_retry_persistence_is_idempotent_across_outer_exit(
    tmp_path,
    monkeypatch,
    stage_operation,
    inject,
):
    """R14-QUOTA-02: 前台结算写入单次失败后由finally重试落盘成功时，必须清空已消费前像，避免外层退出再次结算同一差额。"""
    _r7_clear_scans()
    root = tmp_path / 'owner'
    root.mkdir()
    for idx in range(22):
        sub = root / f'a{idx:02d}'
        sub.mkdir()
        (sub / '0.bin').write_bytes(b'x')
    _r7_finish(root)
    assert _r7_ledger(root)['used_bytes'] == 22

    enforcer = quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024)
    stage = root / 'a00' / ('stage.bin' if stage_operation == 'create' else '0.bin')
    target = root / 'a01' / '0.bin'
    expected_bytes = 25 if stage_operation == 'create' else 21
    expected_inodes = 23 if stage_operation == 'create' else 21
    victim_info = (root / 'a16').stat()
    orig_scandir = os.scandir
    orig_write = quota._write_quota_ledger
    events = []
    failed = [False]

    class _Entry:
        def __init__(self, entry, fd_arg):
            self._entry = entry
            self._fd_arg = fd_arg

        def __getattr__(self, name):
            return getattr(self._entry, name)

        def stat(self, **kwargs):
            info = os.fstat(self._fd_arg)
            if (
                not events
                and self._entry.name == '0.bin'
                and (info.st_dev, info.st_ino) == (victim_info.st_dev, victim_info.st_ino)
            ):
                events.append('filesystem_change')
                (root / 'a12' / 'large.bin').write_bytes(b'y' * (2 * 1024 * 1024))
                (root / 'a16' / '0.bin').unlink()
            return self._entry.stat(**kwargs)

    class _Entries:
        def __init__(self, fd_arg):
            self._fd_arg = fd_arg
            self._inner = orig_scandir(fd_arg)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            return _Entry(next(self._inner), self._fd_arg)

        def close(self):
            self._inner.close()

    # 中间结算写以计入上阶段差额识别（R17起它保留本准入0字节预留标记，不能再按预留为空识别）。
    def _write(root_arg, data):
        observed = bool(data.get('reconcile_cursor', {}).get('metadata_invalidated'))
        if inject and not failed[0] and observed and data['used_bytes'] == expected_bytes:
            failed[0] = True
            events.append('settlement_checkpoint_error')
            raise OSError('transient settlement checkpoint error')
        return orig_write(root_arg, data)

    error = None
    try:
        with enforcer.admission() as admission:
            admission.check([quota.OwnerQuotaChange(stage, 3 if stage_operation == 'create' else None)])
            if stage_operation == 'create':
                stage.write_bytes(b'abc')
            else:
                stage.unlink()
            monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'scandir': _Entries}))
            monkeypatch.setattr(quota, 'time', SimpleNamespace(**{**vars(quota.time), 'monotonic': lambda: 0.0}))
            monkeypatch.setattr(quota, '_write_quota_ledger', _write)
            try:
                admission.check([quota.OwnerQuotaChange(target, 1)])
            finally:
                monkeypatch.undo()
    except OSError as exc:
        error = str(exc)

    assert bool(error) == inject
    ledger = _r7_ledger(root)
    assert ledger['used_bytes'] == expected_bytes
    assert ledger['inode_count'] == expected_inodes
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']


# LLM: 只包装nofollow_fs对owner根目录下账本的真实rename与父目录fsync：'post'让rename真实发布后fsync报错，
#   'pre'在rename前报错，None照常；布防后按账本发布次序消费计划，作用域由调用方覆盖到外层退出。
# 函数用途: 安装账本发布故障计划并返回布防开关与已注入事件。
@contextmanager
def _r15_ledger_publication_faults(root, plan):
    identity = root.stat()
    state = {'armed': False, 'attempt': 0, 'fail_fsync': False, 'events': []}
    real_rename, real_fsync = os.rename, os.fsync

    def _is_root(fd):
        info = os.fstat(fd)
        return stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino)

    def _rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        kind = None
        if state['armed'] and dst == '.owner-quota-ledger.json' and dst_dir_fd is not None and _is_root(dst_dir_fd):
            kind = plan[state['attempt']] if state['attempt'] < len(plan) else None
            state['attempt'] += 1
            if kind == 'pre':
                state['events'].append('pre')
                raise OSError(errno.EIO, 'ledger rename failed before publication')
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        state['fail_fsync'] = kind == 'post'

    def _fsync(fd):
        if state['fail_fsync'] and _is_root(fd):
            state['fail_fsync'] = False
            state['events'].append('post')
            raise OSError(errno.EIO, 'parent directory fsync failed after ledger rename')
        return real_fsync(fd)

    original = nofollow_fs.os
    # 包装仍执行真实dir_fd rename，特性探测保持原结果。
    nofollow_fs.os = SimpleNamespace(**{**vars(os), 'rename': _rename, 'fsync': _fsync,
                                        'supports_dir_fd': os.supports_dir_fd | {_rename}})
    try:
        yield state
    finally:
        nofollow_fs.os = original


# 函数用途: 建立16目录×10个1字节文件的owner并由后台对账完成干净基线。
def _r15_owner(tmp_path):
    _r7_clear_scans()
    root = tmp_path / 'owner'
    for d in range(16):
        sub = root / f'a{d:02d}'
        sub.mkdir(parents=True)
        for f in range(10):
            (sub / f'{f}.bin').write_bytes(b'x')
    _r7_finish(root)
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (160, 160, None)
    return root


# LLM: 首个check准入并真实改动阶段文件，布防后第二个check触发上阶段结算；异常与外层退出都在注入作用域内。
# 函数用途: 跑一次两阶段准入并返回捕获的OSError（无则None）。
def _r15_two_stage(root, faults, stage_operation, *, on_error=None):
    stage = root / 'a00' / ('stage.bin' if stage_operation == 'create' else '0.bin')
    target = root / 'a01' / '0.bin'
    try:
        with quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024).admission() as admission:
            admission.check([quota.OwnerQuotaChange(stage, 3 if stage_operation == 'create' else None)])
            if stage_operation == 'create':
                stage.write_bytes(b'abc')
            else:
                stage.unlink()
            faults['armed'] = True
            try:
                admission.check([quota.OwnerQuotaChange(target, 1)])
            except OSError:
                if on_error is not None:
                    on_error(admission)
                raise
            target.write_bytes(b'z')
    except OSError as exc:
        return exc
    return None


@pytest.mark.parametrize('plan', [(), ('post',), ('post', 'post'), ('post', 'post', 'post'),
                                  ('pre', 'pre'), ('post', 'pre'), ('pre', 'post')])
@pytest.mark.parametrize('stage_operation', ['create', 'delete'])
def test_r15_unconfirmed_settlement_publication_is_applied_exactly_once(tmp_path, stage_operation, plan):
    """R15-QUOTA-01: 结算账本替换前或替换后连续报错、外层退出再结算时，同一阶段差额只计一次，可信账本准确且冷进程不越额放行。"""
    root = _r15_owner(tmp_path)
    expected = (163, 161) if stage_operation == 'create' else (159, 159)
    with _r15_ledger_publication_faults(root, plan) as faults:
        error = _r15_two_stage(root, faults, stage_operation)
    assert faults['events'] == list(plan)
    assert (error is not None) == bool(plan)
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == expected
    assert quota.owner_logical_usage_bytes(root, exact=True) == expected[0]
    assert ledger['dirty_since'] is None
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    if plan == ('post', 'post'):
        import subprocess
        import sys

        _r7_clear_scans()
        repo_root = str(quota.Path(quota.__file__).resolve().parents[3])
        child_code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_py_agent.agent.user_space import owner_quota as q
root = Path(sys.argv[2]); target = root / 'a02' / 'cold.bin'
try:
    with q.OwnerQuotaEnforcer(root, max_bytes=int(sys.argv[3])).reserve([q.OwnerQuotaChange(target, 1)]):
        target.write_bytes(b'c')
    print(json.dumps({'error': None}))
except (q.OwnerQuotaUnavailable, q.OwnerQuotaExceeded) as exc:
    print(json.dumps({'error': type(exc).__name__}))
"""
        proc = subprocess.run([sys.executable, '-c', child_code, repo_root, str(root), str(expected[0])],
                              check=True, capture_output=True, text=True)
        assert json.loads(proc.stdout)['error'] == 'OwnerQuotaExceeded'
    # 可信账即准确账：用量恰为上限时不得再放行增长。
    assert _r7_grow(root, 'a02/cold.bin', max_bytes=expected[0]) == 'exceeded'


@pytest.mark.parametrize('stage_operation', ['create', 'delete'])
def test_r15_settlement_that_never_publishes_keeps_growth_refused_until_reconcile(tmp_path, stage_operation):
    """R15-QUOTA-01: 结算与外层退出的写入全在替换前失败时，旧账保留本准入预留行，冷准入拒绝增长，后台对账后恢复准确。"""
    root = _r15_owner(tmp_path)
    with _r15_ledger_publication_faults(root, ('pre',) * 4) as faults:
        error = _r15_two_stage(root, faults, stage_operation)
    assert error is not None and faults['events'] == ['pre'] * 4
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (160, 160)
    assert len(ledger['reservations']) == 1
    assert _r7_grow(root, 'a02/cold.bin') == 'refused'
    _r7_finish(root)
    ledger = _r7_ledger(root)
    expected = (163, 161) if stage_operation == 'create' else (159, 159)
    assert (ledger['used_bytes'], ledger['inode_count']) == expected
    assert ledger['dirty_since'] is None and not ledger['reservations']


@pytest.mark.parametrize('stage_operation', ['create', 'delete'])
def test_r15_unconfirmed_settlement_keeps_observed_invalidation(tmp_path, monkeypatch, stage_operation):
    """R15-QUOTA-01: 阶段结算前已有前台观察失效、结算替换后又连续报错时，外层退出只确认一次，dirty与失效标记照常落盘并可收敛。"""
    _r7_clear_scans()
    root = tmp_path / 'owner'
    for idx in range(22):
        (root / f'a{idx:02d}').mkdir(parents=True)
        (root / f'a{idx:02d}' / '0.bin').write_bytes(b'x')
    _r7_finish(root)
    stage = root / 'a00' / ('stage.bin' if stage_operation == 'create' else '0.bin')
    target = root / 'a01' / '0.bin'
    victim = (root / 'a16').stat()
    orig_scandir = os.scandir
    raced = []

    class _Entry:
        def __init__(self, entry, fd_arg):
            self._entry = entry
            self._fd_arg = fd_arg

        def __getattr__(self, name):
            return getattr(self._entry, name)

        def stat(self, **kwargs):
            info = os.fstat(self._fd_arg)
            if not raced and self._entry.name == '0.bin' and (info.st_dev, info.st_ino) == (victim.st_dev, victim.st_ino):
                raced.append('deleted')
                (root / 'a16' / '0.bin').unlink()
            return self._entry.stat(**kwargs)

    class _Entries:
        def __init__(self, fd_arg):
            self._fd_arg = fd_arg
            self._inner = orig_scandir(fd_arg)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            return _Entry(next(self._inner), self._fd_arg)

        def close(self):
            self._inner.close()

    error = None
    # 第一次布防后的账本发布是前台失效标记，照常落盘；随后的结算写入与finally重试都在替换后报错。
    with _r15_ledger_publication_faults(root, (None, 'post', 'post')) as faults:
        try:
            with quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024).admission() as admission:
                admission.check([quota.OwnerQuotaChange(stage, 3 if stage_operation == 'create' else None)])
                if stage_operation == 'create':
                    stage.write_bytes(b'abc')
                else:
                    stage.unlink()
                faults['armed'] = True
                monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'scandir': _Entries}))
                monkeypatch.setattr(quota, 'time', SimpleNamespace(**{**vars(quota.time), 'monotonic': lambda: 0.0}))
                try:
                    admission.check([quota.OwnerQuotaChange(target, 1)])
                finally:
                    monkeypatch.undo()
        except OSError as exc:
            error = exc
    assert raced and error is not None and faults['events'] == ['post', 'post']
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == ((25, 23) if stage_operation == 'create' else (21, 21))
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    # 小owner的全新快照本可完整放行；显式10ms故障预算配合20ms延迟强制截断，脏旧账仍必须拒绝增长。
    monkeypatch.setattr(quota, '_FOREGROUND_SCAN_MAX_MS', 10.0)
    real_entries = quota._quota_entries
    delayed = [False]

    def _delayed_entries(owner, parts=()):
        for item in real_entries(owner, parts):
            if not delayed[0]:
                delayed[0] = True
                quota.time.sleep(0.02)
            yield item

    monkeypatch.setattr(quota, '_quota_entries', _delayed_entries)
    assert _r7_grow(root, 'a02/cold.bin') == 'refused'
    monkeypatch.setattr(quota, '_quota_entries', real_entries)
    for _ in range(3):
        _r7_finish(root)
        if _r7_ledger(root)['dirty_since'] is None:
            break
    ledger = _r7_ledger(root)
    assert ledger['dirty_since'] is None
    assert ledger['used_bytes'] == quota.owner_logical_usage_bytes(root, exact=True)


def test_r15_change_after_unconfirmed_publication_is_invalidated_not_guessed(tmp_path):
    """R15-QUOTA-01: 已发布未确认的结算之后业务又回滚了阶段文件，差额无法归属时不重算叠加，改置脏与失效交后台对账。"""
    root = _r15_owner(tmp_path)
    stage = root / 'a00' / 'stage.bin'
    with _r15_ledger_publication_faults(root, ('post', 'post')) as faults:
        error = _r15_two_stage(root, faults, 'create', on_error=lambda admission: stage.unlink())
    assert error is not None and faults['events'] == ['post', 'post']
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (163, 161)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    assert _r7_grow(root, 'a02/cold.bin') == 'refused'
    for _ in range(3):
        _r7_finish(root)
        if _r7_ledger(root)['dirty_since'] is None:
            break
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (160, 160, None)


def test_r15_retried_check_confirms_published_settlement_once(tmp_path):
    """R15-QUOTA-01: 结算替换后连续报错时，同一准入内重试check先读回确认已发布的后像，不再叠加，后续阶段照常结算。"""
    root = _r15_owner(tmp_path)
    stage = root / 'a00' / 'stage.bin'
    target = root / 'a01' / '0.bin'
    with _r15_ledger_publication_faults(root, ('post', 'post')) as faults:
        with quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024).admission() as admission:
            admission.check([quota.OwnerQuotaChange(stage, 3)])
            stage.write_bytes(b'abc')
            faults['armed'] = True
            with pytest.raises(OSError):
                admission.check([quota.OwnerQuotaChange(target, 1)])
            admission.check([quota.OwnerQuotaChange(target, 2)])
            target.write_bytes(b'zz')
    assert faults['events'] == ['post', 'post']
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (164, 161)
    assert ledger['dirty_since'] is None
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']


def test_r15_pending_settlement_survives_readback_failure_until_outer_exit(tmp_path, monkeypatch):
    """R15-QUOTA-01: 待确认结算读回失败时保留待确认状态与前像，外层退出再读回确认，不漏记也不重记。"""
    root = _r15_owner(tmp_path)
    real_read = quota._read_quota_ledger

    def _confirm_fails_then_exit(admission):
        def _unreadable(root_arg):
            raise quota.OwnerQuotaUnavailable('quota ledger temporarily unreadable')
        monkeypatch.setattr(quota, '_read_quota_ledger', _unreadable)
        try:
            with pytest.raises(quota.OwnerQuotaUnavailable):
                admission.commit_delta()
        finally:
            monkeypatch.setattr(quota, '_read_quota_ledger', real_read)

    with _r15_ledger_publication_faults(root, ('post', 'post')) as faults:
        error = _r15_two_stage(root, faults, 'delete', on_error=_confirm_fails_then_exit)
    assert error is not None and faults['events'] == ['post', 'post']
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (159, 159)
    assert ledger['dirty_since'] is None
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    assert _r7_grow(root, 'a02/cold.bin', max_bytes=159) == 'exceeded'


# LLM: 在R15账本发布故障的同一os替身上再包装真实os.read：布防且已注入的发布故障数达到read_after后，
#   下一次读取当前账本文件的fd报EIO一次；读取本身仍走nofollow_fs的真实打开与读取路径。
# 函数用途: 安装账本发布与读回故障计划并返回状态。
@contextmanager
def _r16_ledger_faults(root, plan, *, read_after=None):
    ledger_path = root / '.owner-quota-ledger.json'
    real_read = os.read
    with _r15_ledger_publication_faults(root, plan) as state:
        state['read_failed'] = False

        def _read(fd, size):
            if (read_after is not None and state['armed'] and not state['read_failed']
                    and len(state['events']) >= read_after):
                info, current = os.fstat(fd), os.stat(ledger_path)
                if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (current.st_dev, current.st_ino):
                    state['read_failed'] = True
                    state['events'].append('read')
                    raise OSError(errno.EIO, 'ledger read failed')
            return real_read(fd, size)

        nofollow_fs.os.read = _read
        yield state


# LLM: 冷子进程只走真实准入；delay时拖慢首个目录项让10ms有界快照读不完，增长只能回落到持久账。
# 函数用途: 在全新进程里按给定上限申请写1字节，返回拒绝异常名，已放行写入则返回None。
def _r16_cold_grow(root, rel, max_bytes, *, delay=False):
    import subprocess
    import sys

    _r7_clear_scans()
    repo_root = str(quota.Path(quota.__file__).resolve().parents[3])
    child_code = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_py_agent.agent.user_space import owner_quota as q
root = Path(sys.argv[2]); target = root / sys.argv[3]
if sys.argv[5] == '1':
    q._FOREGROUND_SCAN_MAX_MS = 10.0  # 仅故障注入分支缩小预算，正常冷启动仍用生产默认值。
    real_entries = q._quota_entries
    delayed = [False]
    def _entries(owner, parts=()):
        for item in real_entries(owner, parts):
            if not delayed[0]:
                delayed[0] = True
                time.sleep(0.02)
            yield item
    q._quota_entries = _entries
try:
    with q.OwnerQuotaEnforcer(root, max_bytes=int(sys.argv[4])).reserve([q.OwnerQuotaChange(target, 1)]):
        target.write_bytes(b'c')
    print(json.dumps({'error': None}))
except (q.OwnerQuotaUnavailable, q.OwnerQuotaExceeded) as exc:
    print(json.dumps({'error': type(exc).__name__}))
"""
    proc = subprocess.run([sys.executable, '-c', child_code, repo_root, str(root), rel, str(max_bytes),
                           '1' if delay else '0'], check=True, capture_output=True, text=True)
    return json.loads(proc.stdout)['error']


# 函数用途: 建立给定目录数×10个1字节文件的owner并由后台对账完成干净基线。
def _r16_owner(tmp_path, dirs):
    _r7_clear_scans()
    root = tmp_path / 'owner'
    for d in range(dirs):
        sub = root / f'a{d:02d}'
        sub.mkdir(parents=True)
        for f in range(10):
            (sub / f'{f}.bin').write_bytes(b'x')
    _r7_finish(root)
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (dirs * 10, dirs * 10, None)
    return root


# 函数用途: 后台对账直到账本恢复干净并返回最终账本。
def _r16_converge(root):
    for _ in range(3):
        _r7_finish(root)
        if _r7_ledger(root)['dirty_since'] is None:
            break
    return _r7_ledger(root)


@pytest.mark.parametrize('layer', ['pre', 'post'])
@pytest.mark.parametrize('phase', ['new', 'hot', 'complete'])
def test_r16_background_checkpoint_fallback_read_failure_keeps_observed_invalidation(tmp_path, monkeypatch, phase, layer):
    """R16-QUOTA-01: 后台切片观察到失效后最终checkpoint在替换前或替换后报错、恢复读账本又报EIO时，仍以锁内前像（保留原预留）落盘dirty与失效，冷进程拒绝增长并可收敛。"""
    root = _r16_owner(tmp_path, 22)
    if phase == 'complete':
        # 崩溃准入遗留的孤儿预留：完成的一轮在内存里清空它，回退前像必须原样保留。
        ledger = quota._read_quota_ledger(root)
        ledger['reservations'] = {'orphan': {'bytes': 5, 'expires_at': time.time() + 300, 'paths': []}}
        ledger['reserved_bytes'] = 5
        quota._write_quota_ledger(root, ledger)
    elif phase == 'hot':
        assert not quota.reconcile_owner_quota_slice(root, max_entries=8, max_ms=5000)['complete']
    before = _r7_ledger(root)
    victim = (root / 'a05').stat()
    raced, written = [], []
    real_stat, real_write = os.stat, quota._write_quota_ledger

    # 已扫过的目录写入2 MiB、正被读取的目录项被删：生产扫描真实观察到失效。
    def _stat(path_arg, *pos, **kw):
        fd_arg = kw.get('dir_fd')
        if not raced and fd_arg is not None and path_arg == '0.bin':
            at = os.fstat(fd_arg)
            if (at.st_dev, at.st_ino) == (victim.st_dev, victim.st_ino):
                raced.append('changed')
                (root / 'a02' / 'large.bin').write_bytes(b'y' * (2 * 1024 * 1024))
                (root / 'a05' / '0.bin').unlink()
        return real_stat(path_arg, *pos, **kw)

    def _capture(root_arg, ledger_arg):
        written.append((ledger_arg['reconcile_cursor'].get('complete'), dict(ledger_arg['reservations'])))
        return real_write(root_arg, ledger_arg)

    monkeypatch.setattr(quota, 'os', SimpleNamespace(**{**vars(os), 'stat': _stat}))
    monkeypatch.setattr(quota, '_write_quota_ledger', _capture)
    with _r16_ledger_faults(root, (layer,), read_after=1) as faults:
        faults['armed'] = True
        with pytest.raises(OSError):
            quota.reconcile_owner_quota_slice(root, max_entries=4096 if phase == 'complete' else 100, max_ms=5000)
    monkeypatch.undo()
    assert raced and faults['events'] == [layer, 'read']
    assert (os.getpid(), str(root)) not in quota._QUOTA_SCANS
    # 失败的checkpoint确是本片结果（完成的一轮已在内存清空孤儿预留），回退写入的是前像预留。
    assert written[0] == ((True, {}) if phase == 'complete' else (False, before['reservations']))
    assert written[-1][1] == before['reservations']
    ledger = _r7_ledger(root)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reconcile_cursor'].get('metadata_complete') is False
    assert ledger['reservations'] == before['reservations']
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['revision']) == (
        before['used_bytes'], before['inode_count'], before['revision'])
    assert _r16_cold_grow(root, 'a21/cold.bin', 1024 * 1024) == 'OwnerQuotaUnavailable'
    assert not (root / 'a21' / 'cold.bin').exists()
    ledger = _r16_converge(root)
    assert ledger['dirty_since'] is None and not ledger['reservations']
    assert ledger['used_bytes'] == quota.owner_logical_usage_bytes(root, exact=True)


@pytest.mark.parametrize('rollback, confirm', [(True, None), (True, 'pre'), (True, 'post'), (False, 'pre')])
def test_r16_final_exit_confirmation_failure_persists_invalidation(tmp_path, rollback, confirm):
    """R16-QUOTA-02: 已发布未确认的结算之后业务回滚、外层退出是最后一次结算时，失效确认写的首次失败就在本次退出重发同一份dirty/失效确认，不再叠加差额。"""
    root = _r16_owner(tmp_path, 16)
    stage = root / 'a00' / '0.bin'
    plan = ('post', 'post') + ((confirm,) if confirm else ())
    with _r15_ledger_publication_faults(root, plan) as faults:
        error = _r15_two_stage(root, faults, 'delete',
                               on_error=(lambda admission: stage.write_bytes(b'x')) if rollback else None)
    assert error is not None and faults['events'] == list(plan)
    actual = quota.owner_logical_usage_bytes(root, exact=True)
    assert actual == (160 if rollback else 159)
    ledger = _r7_ledger(root)
    # 盘上始终是已发布的后像，差额只计一次。
    assert (ledger['used_bytes'], ledger['inode_count']) == (159, 159)
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    if rollback:
        assert ledger['dirty_since'] is not None
        assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
        assert _r16_cold_grow(root, 'a02/cold.bin', actual) == 'OwnerQuotaUnavailable'
        ledger = _r16_converge(root)
        assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (160, 160, None)
    else:
        assert ledger['dirty_since'] is None
        assert _r16_cold_grow(root, 'a02/cold.bin', actual) == 'OwnerQuotaExceeded'
    assert not (root / 'a02' / 'cold.bin').exists()


def test_r16_final_exit_readback_failure_after_rollback_persists_invalidation(tmp_path):
    """R16-QUOTA-02: 已发布未确认的结算之后业务回滚、最后一次退出读回账本又报EIO时，无法判定发布也不信任盘上旧后像：以本次结算后像落盘dirty/失效。"""
    root = _r16_owner(tmp_path, 16)
    stage = root / 'a00' / '0.bin'
    with _r16_ledger_faults(root, ('post', 'post'), read_after=2) as faults:
        error = _r15_two_stage(root, faults, 'delete', on_error=lambda admission: stage.write_bytes(b'x'))
    assert error is not None and faults['events'] == ['post', 'post', 'read']
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (159, 159)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    assert _r16_cold_grow(root, 'a02/cold.bin', 160) == 'OwnerQuotaUnavailable'
    ledger = _r16_converge(root)
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (160, 160, None)


# LLM: 8目录×10个1字节文件共88项，冻结单调时钟让前台有界快照必定读完，两次check都走完整快照路径。
# 函数用途: 跑一次“首个check后建3 B文件、第二个check完整快照”的准入并返回捕获的OSError（无则None）。
def _r16_snapshot_two_stage(root, faults, *, retry=False):
    stage = root / 'a00' / 'stage.bin'
    try:
        with quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024).admission() as admission:
            admission.check([quota.OwnerQuotaChange(stage, 3)])
            stage.write_bytes(b'abc')
            faults['armed'] = True
            try:
                admission.check([quota.OwnerQuotaChange(root / 'a01' / '0.bin', 1)])
            except OSError:
                if not retry:
                    raise
                late = root / 'a01' / 'late.bin'
                admission.check([quota.OwnerQuotaChange(late, 1)])
                late.write_bytes(b'n')
    except OSError as exc:
        return exc
    return None


@pytest.mark.parametrize('plan, expected, reservations', [
    ((), (83, 81), 0),
    (('pre',), (83, 81), 0),
    (('post',), (83, 81), 0),
    (('post', 'post', 'post'), (83, 81), 0),
    (('pre', 'pre', 'pre'), (80, 80), 1),
    (('post', 'pre', 'pre'), (83, 81), 1),
])
def test_r16_unconfirmed_complete_snapshot_consumes_preimage_only_when_published(
        tmp_path, monkeypatch, plan, expected, reservations):
    """R16-QUOTA-03: 第二个check的完整快照与新预留在替换前失败时保留上阶段前像，外层退出按80 B基准补记3 B；替换后才报错时以已发布快照为基准不重记；结算再失败时盘上保留预留行拒绝增长。"""
    root = _r16_owner(tmp_path, 8)
    monkeypatch.setattr(quota, 'time', SimpleNamespace(**{**vars(quota.time), 'monotonic': lambda: 0.0}))
    with _r15_ledger_publication_faults(root, plan) as faults:
        error = _r16_snapshot_two_stage(root, faults)
    monkeypatch.undo()
    assert faults['events'] == list(plan)
    assert (error is not None) == bool(plan)
    assert quota.owner_logical_usage_bytes(root, exact=True) == 83
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == expected
    assert len(ledger['reservations']) == reservations
    if ledger['dirty_since'] is None and not ledger['reservations']:
        assert expected == (83, 81)
    # 有界快照读不完时增长只能回落到持久账：可信账即准确账，用量恰为上限时不得放行。
    assert _r16_cold_grow(root, 'a02/cold.bin', 83, delay=True) is not None
    assert not (root / 'a02' / 'cold.bin').exists()
    ledger = _r16_converge(root)
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (83, 81, None)
    assert not ledger['reservations']


@pytest.mark.parametrize('first', ['pre', 'post'])
def test_r16_retried_check_after_unconfirmed_snapshot_settles_once(tmp_path, monkeypatch, first):
    """R16-QUOTA-03: 完整快照写入报错后同一准入重试check，先按读回修订判定上次快照是否已发布，再以新快照为基准，后续阶段只计一次。"""
    root = _r16_owner(tmp_path, 8)
    monkeypatch.setattr(quota, 'time', SimpleNamespace(**{**vars(quota.time), 'monotonic': lambda: 0.0}))
    with _r15_ledger_publication_faults(root, (first,)) as faults:
        error = _r16_snapshot_two_stage(root, faults, retry=True)
    monkeypatch.undo()
    assert error is None and faults['events'] == [first]
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (84, 82)
    assert ledger['dirty_since'] is None
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']


@pytest.mark.parametrize('settle, snapshot', [(('post', 'post'), 'pre'), (('pre', 'pre'), 'post'), (('pre', 'pre'), 'pre')])
def test_r16_snapshot_after_pending_settlement_resolves_both_by_revision(tmp_path, monkeypatch, settle, snapshot):
    """R16-QUOTA-03: 待确认结算之后又有未确认的完整快照（两者可能指向同一修订）时，外层退出先判定快照、再判定结算，差额只计一次且不留孤儿预留。"""
    root = _r16_owner(tmp_path, 8)
    clock = {'now': 0.0}
    monkeypatch.setattr(quota, 'time', SimpleNamespace(**{**vars(quota.time), 'monotonic': lambda: clock['now']}))
    stage = root / 'a00' / 'stage.bin'
    target = root / 'a01' / '0.bin'
    error = None
    with _r15_ledger_publication_faults(root, settle + (snapshot,)) as faults:
        try:
            with quota.OwnerQuotaEnforcer(root, max_bytes=1024 * 1024).admission() as admission:
                admission.check([quota.OwnerQuotaChange(stage, 3)])
                stage.write_bytes(b'abc')
                faults['armed'] = True
                # 时钟到期：有界快照读不完，先结算上阶段，结算写入与finally重试都报错。
                clock['now'] = float('inf')
                with pytest.raises(OSError):
                    admission.check([quota.OwnerQuotaChange(target, 1)])
                clock['now'] = 0.0
                admission.check([quota.OwnerQuotaChange(target, 1)])
        except OSError as exc:
            error = exc
    monkeypatch.undo()
    assert error is not None and faults['events'] == list(settle) + [snapshot]
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (83, 81)
    assert quota.owner_logical_usage_bytes(root, exact=True) == 83
    assert ledger['dirty_since'] is None
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']


# LLM: R17两条恢复路径的共同前置——160个1 B文件，删除一个后第二个check的中间结算与其finally重试都在真实rename后
#   父目录fsync报错（已发布未确认），调用方按异常恢复原1 B文件；外层admission()退出即最后一次结算。
#   stat_when给定时，条件成立后对阶段文件的下一次stat报一次模拟EIO；全部模拟I/O错误在冷进程前撤销。
# 函数用途: 跑一次“中间结算已发布未确认后业务回滚”的准入，返回(外层异常, 故障状态, 阶段stat是否已报错)。
def _r17_rollback_after_unconfirmed_settlement(root, monkeypatch, plan, *, read_after=None, stat_when=None,
                                               rollback=True):
    stage = root / 'a00' / '0.bin'
    target = root / 'a01' / '0.bin'
    stat_failed = []
    real_stat = os.stat
    error = None
    with _r16_ledger_faults(root, plan, read_after=read_after) as faults:
        def _stat(path_arg, *pos, **kw):
            if stat_when is not None and not stat_failed and path_arg == stage and stat_when(faults):
                stat_failed.append(True)
                faults['events'].append('stage-stat')
                raise OSError(errno.EIO, 'stage metadata read failed')
            return real_stat(path_arg, *pos, **kw)

        monkeypatch.setattr(os, 'stat', _stat)
        try:
            with quota.OwnerQuotaEnforcer(root, max_bytes=160).admission() as admission:
                admission.check([quota.OwnerQuotaChange(stage, None)])
                stage.unlink()
                faults['armed'] = True
                try:
                    admission.check([quota.OwnerQuotaChange(target, 1)])
                except OSError:
                    if rollback:
                        stage.write_bytes(b'x')
                    raise
        except OSError as exc:
            error = exc
        finally:
            monkeypatch.setattr(os, 'stat', real_stat)
    return error, faults, bool(stat_failed)


@pytest.mark.parametrize('confirm', [('pre',), ('pre', 'pre'), ('pre', 'post'), ('post', 'pre')],
                         ids=['pre-once', 'pre-twice', 'pre-then-post', 'post-then-pre'])
def test_r17_final_exit_confirmation_failures_never_leave_clean_undercounted_ledger(tmp_path, monkeypatch, confirm):
    """R16-QUOTA-02 路径B：中间结算已发布未确认、业务回滚后，外层最后一次确认写及其重试无论在替换前或替换后报错，盘上都不留干净偏低账；两次都在替换前失败时本准入0字节预留标记仍在，冷进程拒绝增长并可收敛。"""
    root = _r16_owner(tmp_path, 16)
    plan = ('post', 'post') + confirm
    error, faults, _ = _r17_rollback_after_unconfirmed_settlement(root, monkeypatch, plan)
    assert error is not None and faults['events'] == list(plan)
    assert quota.owner_logical_usage_bytes(root, exact=True) == 160
    ledger = _r7_ledger(root)
    # 差额只计一次：盘上是已发布的159 B后像。
    assert (ledger['used_bytes'], ledger['inode_count']) == (159, 159)
    invalidated = (ledger['dirty_since'] is not None
                   and ledger['reconcile_cursor'].get('metadata_invalidated') is True)
    if confirm == ('pre', 'pre'):
        assert not invalidated
        assert len(ledger['reservations']) == 1
        assert [row['bytes'] for row in ledger['reservations'].values()] == [0]
        assert ledger['reserved_bytes'] == 0
    else:
        assert invalidated and not ledger['reservations'] and ledger['reserved_bytes'] == 0
    assert _r16_cold_grow(root, 'a02/cold.bin', 160) == 'OwnerQuotaUnavailable'
    assert not (root / 'a02' / 'cold.bin').exists()
    ledger = _r16_converge(root)
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (160, 160, None)
    assert not ledger['reservations']


@pytest.mark.parametrize('stat_error', [False, True], ids=['readback-only', 'readback-then-stage-stat'])
def test_r17_final_exit_readback_and_stage_stat_failures_persist_invalidation(tmp_path, monkeypatch, stat_error):
    """R16-QUOTA-02 路径A：外层最后一次退出读回账本报EIO后，恢复分支对阶段文件的大小/inode对照又报错时按无法确认处理：dirty与失效照常落盘、清除本准入预留，再传播原读回异常。"""
    root = _r16_owner(tmp_path, 16)
    error, faults, stat_failed = _r17_rollback_after_unconfirmed_settlement(
        root, monkeypatch, ('post', 'post'), read_after=2,
        stat_when=(lambda state: state['read_failed']) if stat_error else None)
    assert stat_failed is stat_error
    assert faults['events'] == ['post', 'post', 'read'] + (['stage-stat'] if stat_error else [])
    assert 'ledger read failed' in str(error)
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (159, 159)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    assert _r16_cold_grow(root, 'a02/cold.bin', 160) == 'OwnerQuotaUnavailable'
    assert not (root / 'a02' / 'cold.bin').exists()
    ledger = _r16_converge(root)
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (160, 160, None)


@pytest.mark.parametrize('rollback', [False, True], ids=['no-rollback', 'rollback'])
def test_r17_published_settlement_comparison_stat_failure_persists_invalidation(tmp_path, monkeypatch, rollback):
    """R16-QUOTA-02 路径A（已发布分支）：外层退出读回成功、判定中间结算已发布后，阶段文件大小/inode对照报错同样无法确认：dirty与失效随确认一并落盘，不再叠加差额。"""
    root = _r16_owner(tmp_path, 16)
    error, faults, stat_failed = _r17_rollback_after_unconfirmed_settlement(
        root, monkeypatch, ('post', 'post'), stat_when=lambda state: len(state['events']) >= 2, rollback=rollback)
    assert error is not None and stat_failed
    assert faults['events'] == ['post', 'post', 'stage-stat']
    actual = quota.owner_logical_usage_bytes(root, exact=True)
    assert actual == (160 if rollback else 159)
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (159, 159)
    assert ledger['dirty_since'] is not None
    assert ledger['reconcile_cursor'].get('metadata_invalidated') is True
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    assert _r16_cold_grow(root, 'a02/cold.bin', actual) == 'OwnerQuotaUnavailable'
    ledger = _r16_converge(root)
    assert (ledger['used_bytes'], ledger['inode_count'], ledger['dirty_since']) == (actual, actual, None)


@pytest.mark.parametrize('confirm', [('pre', 'pre'), ('pre',)], ids=['pre-twice', 'pre-once'])
def test_r17_no_rollback_final_exit_keeps_exact_counts(tmp_path, monkeypatch, confirm):
    """R16-QUOTA-02 路径B 对照：未回滚时盘上后像与真实用量一致；最后一次确认两次都在替换前失败只多留0字节标记（冷进程拒绝），一次失败由重试清除标记，均不重复计差额。"""
    root = _r16_owner(tmp_path, 16)
    plan = ('post', 'post') + confirm
    error, faults, _ = _r17_rollback_after_unconfirmed_settlement(root, monkeypatch, plan, rollback=False)
    assert error is not None and faults['events'] == list(plan)
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (159, 159)
    assert quota.owner_logical_usage_bytes(root, exact=True) == 159
    assert ledger['dirty_since'] is None and ledger['reserved_bytes'] == 0
    assert bool(ledger['reservations']) is (confirm == ('pre', 'pre'))
    assert _r16_cold_grow(root, 'a02/cold.bin', 160) == (
        'OwnerQuotaUnavailable' if confirm == ('pre', 'pre') else None)
    ledger = _r16_converge(root)
    assert ledger['dirty_since'] is None and not ledger['reservations']
    assert ledger['used_bytes'] == quota.owner_logical_usage_bytes(root, exact=True)


def test_r17_intermediate_settlement_keeps_zero_byte_marker_until_final_exit(tmp_path, monkeypatch):
    """R16-QUOTA-02 路径B 生命周期：check()内中间结算把本准入预留降为0字节标记留在盘上，基线目录表仍随受控写前进；本准入后续阶段照常按已核验基线准入增长，退出的最后一次结算才清除标记，账本干净且准确。"""
    root = _r16_owner(tmp_path, 16)
    stage = root / 'a00' / '0.bin'
    grown = root / 'a01' / 'grown.bin'
    written = []
    real_write = quota._write_quota_ledger

    def _capture(root_arg, ledger_arg):
        written.append(json.loads(json.dumps(ledger_arg)))
        return real_write(root_arg, ledger_arg)

    monkeypatch.setattr(quota, '_write_quota_ledger', _capture)
    with quota.OwnerQuotaEnforcer(root, max_bytes=1024).admission() as admission:
        admission.check([quota.OwnerQuotaChange(stage, None)])
        stage.unlink()
        # max_bytes只有1024：若0字节标记让基线核验失败，used会按上限计并超额。
        projection = admission.check([quota.OwnerQuotaChange(grown, 3)])
        grown.write_bytes(b'abc')
    monkeypatch.undo()
    assert projection.used_bytes == 159 and projection.projected_bytes == 162
    own = admission._reservation
    assert len(written) == 4
    settlement = written[1]
    assert (settlement['used_bytes'], settlement['inode_count']) == (159, 159)
    assert list(settlement['reservations']) == [own] and settlement['reservations'][own]['bytes'] == 0
    assert settlement['reserved_bytes'] == 0 and settlement['dirty_since'] is None
    assert settlement['reconcile_cursor']['ledger_revision'] == settlement['revision']
    assert written[2]['reservations'][own]['bytes'] == 3
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (162, 160)
    assert ledger['dirty_since'] is None and ledger['reserved_bytes'] == 0 and not ledger['reservations']
    assert ledger['reconcile_cursor']['ledger_revision'] == ledger['revision']
    assert ledger['used_bytes'] == quota.owner_logical_usage_bytes(root, exact=True)
    assert quota._verified_quota_baseline(root, ledger)


@pytest.mark.parametrize('refusal', ['exceeded', 'unavailable'])
def test_r17_final_exit_clears_marker_when_later_check_refuses(tmp_path, monkeypatch, refusal):
    """R16-QUOTA-02 路径B 生命周期：中间结算之后本阶段check被拒（超额或基线无法核验），前像已清空时外层退出仍清除本准入0字节标记，不留遗留预留。"""
    root = _r16_owner(tmp_path, 16)
    stage = root / 'a00' / '0.bin'
    grown = root / 'a01' / 'grown.bin'
    if refusal == 'unavailable':
        monkeypatch.setattr(quota, '_verified_quota_baseline', lambda *_a, **_kw: False)
    expected = quota.OwnerQuotaExceeded if refusal == 'exceeded' else quota.OwnerQuotaUnavailable
    with pytest.raises(expected):
        with quota.OwnerQuotaEnforcer(root, max_bytes=160).admission() as admission:
            admission.check([quota.OwnerQuotaChange(stage, None)])
            stage.unlink()
            admission.check([quota.OwnerQuotaChange(grown, 5)])
    monkeypatch.undo()
    assert not grown.exists()
    ledger = _r7_ledger(root)
    assert (ledger['used_bytes'], ledger['inode_count']) == (159, 159)
    assert ledger['reserved_bytes'] == 0 and not ledger['reservations']
    assert (ledger['dirty_since'] is None) is (refusal == 'exceeded')


def test_r17_own_marker_is_excluded_only_for_the_owning_admission(tmp_path):
    """R16-QUOTA-02 路径B：基线核验只为持同一owner锁的本准入排除它自己的0字节标记；冷进程（不传reservation）或存在其它预留时一律拒绝。"""
    root = _r16_owner(tmp_path, 16)
    ledger = quota._read_quota_ledger(root)
    assert quota._verified_quota_baseline(root, ledger)
    marker = {'bytes': 0, 'expires_at': time.time() + 300, 'paths': ['a00/0.bin']}
    ledger['reservations'] = {'own': dict(marker)}
    assert not quota._verified_quota_baseline(root, ledger)
    assert quota._verified_quota_baseline(root, ledger, reservation='own')
    ledger['reservations']['other'] = dict(marker)
    assert not quota._verified_quota_baseline(root, ledger, reservation='own')
