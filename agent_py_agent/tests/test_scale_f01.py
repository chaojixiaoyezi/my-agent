"""V13 历史增长、回执重放与提交点恢复的实际文件 I/O 回归。"""
from __future__ import annotations

import errno
import hashlib
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store


def _historical_states(home, count):
    for collection in ('script_runs', 'async_jobs', 'audit_log'):
        records = {f'old-{index:05}': {'id': f'old-{index:05}', 'state': 'completed'}
                   for index in range(count)}
        receipts = {hashlib.sha256(str(index).encode()).hexdigest():
                    {'fingerprint': 'a' * 64, 'result': {'index': index}}
                    for index in range(count)} if collection != 'audit_log' else {}
        yield {'schema_version': 'business-v13.v1', 'owner_id': home.name,
               'collection': collection, 'revision': count, 'records': records, 'receipts': receipts}






# LLM: 使用真实 FD fstat，目录采样器自身先关闭；不存在的描述符不计入快照。
# 函数用途: 证明每次热事务后没有遗留打开的文件。
def _fds():
    directory = next(path for path in (Path('/proc/self/fd'), Path('/dev/fd')) if path.is_dir())
    with os.scandir(directory) as entries:
        numbers = [int(entry.name) for entry in entries if entry.name.isdecimal()]
    result = set()
    for number in numbers:
        try:
            os.fstat(number)
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
        else:
            result.add(number)
    return result


# LLM: 故障夹具在准入外移动文件会使原quota基线失效，须显式跑原有界对账后再测迁移。
# 函数用途: 恢复准确磁盘计费观察，不改写或豁免quota账本。
def _finish_quota_reconcile(home):
    from agent_py_agent.agent.user_space.owner_quota import reconcile_owner_quota_slice

    for _attempt in range(32):
        if reconcile_owner_quota_slice(home, max_entries=128, max_ms=1000)['complete']:
            return
    pytest.fail('quota reconciliation did not converge within bounded fixture setup')








# LLM: 两个独立句柄实持同 owner 文件锁；回执参数与 CAS 保持原合同。
# 函数用途: 核对并发重放一致、不同参数冲突和原地编辑均耐久。
def test_row_replay_concurrent_and_cas(tmp_path):
    home = tmp_path / 'owner'

    def request(index):
        store = V13Store(home, action='run')
        return store.transaction('async_jobs', lambda rows: rows.update(job={'state': 'accepted'}) or {'first': index},
                                 idempotency_key='same', params_digest='same', expected_revision=0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(request, range(2)))
    assert results[0] == results[1]
    store = V13Store(home, action='run')
    assert store.revision('async_jobs') == 1
    with pytest.raises(BusinessError, match='IDEMPOTENCY_CONFLICT'):
        store.transaction('async_jobs', lambda rows: {}, idempotency_key='same', params_digest='different')
    with pytest.raises(BusinessError, match='REVISION_CONFLICT'):
        store.transaction('async_jobs', lambda rows: {}, idempotency_key='other', params_digest='same', expected_revision=0)


# LLM: 子进程在唯一 journal 发布后直接退出，不经过 Python finally；恢复必须沿同一文件入口。
# 函数用途: 检查真实进程中断不会丢失回执、重复业务变更或产生半笔多集合视图。
def test_process_exit_after_journal_recovers_once(tmp_path):
    home = tmp_path / 'owner'
    program = '''
import os, sys
from agent_py_agent.agent.user_space import owner_policy as storage
original = storage.write_bytes_atomic_beneath
def write(root, parts, raw):
    if parts[-1] == 'projects.json':
        os._exit(23)
    return original(root, parts, raw)
storage.write_bytes_atomic_beneath = write
store = storage.OwnerServiceStore(sys.argv[1], action='multi')
def mutate(rows):
    rows['projects']['target'] = {'value': 1}
    rows['script_runs']['run'] = {'state': 'completed'}
    return {'committed': True}
store.transaction_many(('projects', 'script_runs'), mutate, idempotency_key='once', params_digest='once')
'''
    result = subprocess.run([sys.executable, '-c', program, str(home)], check=False, timeout=30)
    assert result.returncode == 23
    store = V13Store(home, action='multi')
    assert store.get('projects', 'target') == {'value': 1}
    assert store.get('script_runs', 'run') == {'state': 'completed'}

    def never(rows):
        raise AssertionError('recovery repeated the business mutation')

    for _index in range(2):
        assert store.transaction_many(('projects', 'script_runs'), never,
                                      idempotency_key='once', params_digest='once') == {'committed': True}
        assert store.revision('projects') == store.revision('script_runs') == 1
        assert len(store.list('audit_log')) == 2






# LLM: transaction_many 原协议允许整体替换映射；前像不能来自 mutate 后的缓存。
# 函数用途: 原地编辑、插入和删除后再转 dict，三个变化都必须耐久。
def test_replaced_mapping_preserves_original_before_values(tmp_path):
    store = V13Store(tmp_path / 'owner', action='replace')
    store.transaction('script_runs', lambda rows: rows.update(
        run={'state': 'running'}, removed={'state': 'running'}) or {},
        idempotency_key='seed', params_digest='seed')

    def mutate(tables):
        rows = tables['script_runs']
        rows.get('run')['state'] = 'completed'
        rows['added'] = {'state': 'completed'}
        del rows['removed']
        tables['script_runs'] = dict(rows)
        return {'done': True}

    assert store.transaction_many(('script_runs',), mutate,
                                  idempotency_key='replace', params_digest='replace') == {'done': True}
    assert store.get('script_runs', 'run') == {'state': 'completed'}
    assert store.get('script_runs', 'added') == {'state': 'completed'}
    assert store.get('script_runs', 'removed') is None
    assert store.revision('script_runs') == 2


# LLM: 完整替换仍服从记录只能是非空字符串键到字典值的原校验，不把坏值伪装成删除。
# 函数用途: 非法替换必须回滚，不能留下成功回执或修订。
@pytest.mark.parametrize('replacement', [{'bad': None}, {'bad': 7}, {'': {}}])
def test_replaced_mapping_rejects_invalid_records(tmp_path, replacement):
    store = V13Store(tmp_path / 'owner')

    def mutate(tables):
        tables['script_runs'] = replacement
        return {'done': True}

    with pytest.raises(BusinessError, match='DOMAIN_RESULT_INVALID'):
        store.transaction_many(('script_runs',), mutate, idempotency_key='invalid', params_digest='invalid')
    assert store.revision('script_runs') == 0






# LLM: 旧行回执不能代替目标与修订，丢失canonical元数据不属于首次初始化。
# 函数用途: 元数据缺失时读取和重放都必须拒绝。
def test_missing_snapshot_with_persistent_rows_fails_closed(tmp_path):
    home = tmp_path / 'owner'
    store = V13Store(home)
    store.transaction('async_jobs', lambda rows: rows.update(job={'state': 'completed'}) or {'done': True},
                      idempotency_key='once', params_digest='once')
    (home / 'data/business_v13/async_jobs.json').rename(tmp_path / 'saved-snapshot.json')
    with pytest.raises(BusinessError, match='STORE_UNAVAILABLE'):
        store.get('async_jobs', 'job')
    with pytest.raises(BusinessError, match='STORE_UNAVAILABLE'):
        store.transaction('async_jobs', lambda rows: pytest.fail('missing snapshot mutated'),
                          idempotency_key='once', params_digest='once')
