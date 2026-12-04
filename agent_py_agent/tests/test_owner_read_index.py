# LLM: 所有规范来源和派生数据库都位于pytest临时owner中，使用真实JSONL、SQLite与文件代次，不把投影当写权威。
# 模块用途: 验证owner读索引的有界推进、独立结果、坏源披露、代次失效与小批membership。
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
from agent_py_agent.agent.observability.telemetry_ledger import ToolCallRecord

PARTS = ('data', 'telemetry', 'tool_calls.jsonl')


# LLM: 复用真实遥测记录格式，构造与被测读取量分离，不通过索引写规范事实。
# 函数用途: 生成一条有稳定身份与时间排序字段的有效样本。
def row(index):
    return ToolCallRecord(call_id=f'call-{index}', tool_name='tool', run_id=f'run-{index}',
                          owner_id='owner', started_at=float(index + 1), ended_at=float(index + 1),
                          duration_ms=float(index)).to_dict()


# LLM: 测试只用临时owner下固定来源路径；每条物理LF记录一次编码。
# 函数用途: 准备规范来源，不预先创建cache或数据库。
def source(home, count=5):
    path = home.joinpath(*PARTS)
    path.parent.mkdir(parents=True)
    path.write_text(''.join(json.dumps(row(index)) + '\n' for index in range(count)))
    return path


# LLM: 首次不存在来源可解释为有效空，不得为一次只读空查询创建owner数据目录。
# 函数用途: 区分真实首次空源与坏文件的未知总数。
def test_owner_index_first_missing_source_is_complete_empty_without_writes(tmp_path):
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    view = index.advance('telemetry', PARTS)
    assert view['status'] == 'complete'
    result = index.query(view)
    assert result['rows'] == [] and result['total_count'] == 0
    assert not list(tmp_path.iterdir())


# LLM: 每拍最多两行，checkpoint与已投影行必须同事务；部分结果不能给伪精确总数。
# 函数用途: 从多次有界推进到完整查询，并核对真实唯一物理数据库。
def test_owner_index_budget_resume_and_page(tmp_path):
    path = source(tmp_path)
    original = path.read_bytes()
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    view = index.advance('telemetry', PARTS, max_rows=2)
    assert view['status'] == 'partial' and view['through'] > 0
    page = index.query(view)
    assert page['total_count'] is None and page['coverage']['status'] == 'partial'
    for _ in range(4):
        view = index.advance('telemetry', PARTS, max_rows=2)
        if view['status'] == 'complete':
            break
    assert view['status'] == 'complete'
    page = index.query(view, limit=2, offset=2)
    assert page['total_count'] == 5
    assert [item['call_id'] for item in page['rows']] == ['call-2', 'call-3']
    assert len(list((tmp_path / 'cache' / 'owner_read_index').glob('*.v2.sqlite3'))) == 1
    assert path.read_bytes() == original
    page['rows'][0]['args_summary']['changed'] = True
    assert not index.query(view, limit=1, offset=2)['rows'][0]['args_summary']


# LLM: warm查询和受信前缀后的追加不能再次解码旧行；源前缀复核的字节I/O不计为JSON解码。
# 函数用途: 以真实领域validator调用量而非耗时验证增量解析。
def test_owner_index_warm_and_append_decode_only_delta(tmp_path):
    path = source(tmp_path)
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    decoded = []

    # LLM: 旁听真实输入对象，并拒绝不支持的领域版本。
    # 函数用途: 计量到底重新解析了多少规范行。
    def validate(item):
        assert item['schema'] == 'tool_call_telemetry.v1'
        decoded.append(item['call_id'])

    first = index.advance('telemetry', PARTS, validator=validate)
    assert first['status'] == 'complete' and len(decoded) == 5
    assert index.advance('telemetry', PARTS, validator=validate)['status'] == 'complete'
    assert len(decoded) == 5
    with path.open('a') as handle:
        handle.write(json.dumps(row(5)) + '\n')
    latest = index.advance('telemetry', PARTS, validator=validate)
    assert latest['status'] == 'complete' and len(decoded) == 6
    assert index.query(first)['total_count'] == 5
    assert index.query(latest)['total_count'] == 6
    membership = index.membership(latest, ['call-1', 'absent'])
    assert membership['coverage']['status'] == 'complete'
    assert membership['ids'] == frozenset({'call-1'})


# LLM: 改写或删除使旧view失效，不能从派生库复活被撤掉的正文；新代必须反映新事实。
# 函数用途: 核对前缀同尺寸改写加追加不会被误认成可信纯追加。
def test_owner_index_rewrite_and_deletion_invalidate_old_view(tmp_path):
    path = source(tmp_path)
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    old = index.advance('telemetry', PARTS)
    assert old['status'] == 'complete'
    text = path.read_text().replace('call-0', 'call-X') + json.dumps(row(5)) + '\n'
    path.write_text(text)
    new = index.advance('telemetry', PARTS)
    assert new['status'] == 'complete'
    assert index.query(old)['coverage']['status'] != 'complete'
    assert index.query(new, filters={'call_id': 'call-0'})['total_count'] == 0
    assert index.query(new, filters={'call_id': 'call-X'})['total_count'] == 1
    path.unlink()
    report = index.query(new)
    assert report['coverage']['status'] == 'unavailable'
    assert report['total_count'] is None and report['rows'] == []


# LLM: 坏UTF8/JSON可能影响任意筛选，不能跳过后给有效零或complete；来源字节必须不变。
# 函数用途: 防止解析损坏被投影层伪装成没有数据。
def test_owner_index_corruption_is_not_zero(tmp_path):
    path = source(tmp_path)
    with path.open('ab') as handle:
        handle.write(b'\xff\n')
    before = path.read_bytes()
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    view = index.advance('telemetry', PARTS)
    report = index.query(view)
    assert view['status'] == 'unavailable'
    assert report['coverage']['status'] == 'unavailable' and report['total_count'] is None
    assert path.read_bytes() == before


# LLM: SQLite及来源均不可借链接越出当前owner；拒绝必须发生在对foreign数据库做任何更改之前。
# 函数用途: 保护固定派生库路径的no-follow边界。
def test_owner_index_refuses_linked_database_without_touching_target(tmp_path):
    home = tmp_path / 'owner'
    home.mkdir()
    source(home)
    (home / 'cache' / 'owner_read_index').mkdir(mode=0o700, parents=True)
    (home / 'cache').chmod(0o700)
    foreign = tmp_path / 'foreign.sqlite3'
    foreign.write_bytes(b'foreign-owner-content')
    index = OwnerReadIndex(home, owner_id='owner')
    (home / 'cache' / 'owner_read_index' / (index._source_id('telemetry', PARTS) + '.v2.sqlite3')).symlink_to(foreign)
    view = index.advance('telemetry', PARTS)
    assert view['status'] == 'unavailable'
    assert foreign.read_bytes() == b'foreign-owner-content'
    assert index.query(view)['total_count'] is None


def test_owner_index_accepts_existing_readable_cache_without_chmod(tmp_path):
    import stat

    source(tmp_path)
    cache = tmp_path / 'cache'
    cache.mkdir()
    cache.chmod(0o755)
    index = OwnerReadIndex(tmp_path)
    view = index.advance('telemetry', PARTS)
    assert view['status'] == 'complete'
    assert index.query(view)['total_count'] == 5
    assert stat.S_IMODE(cache.stat().st_mode) == 0o755
    database, = (cache / 'owner_read_index').glob('*.v2.sqlite3')
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    database.chmod(0o644)
    refused = OwnerReadIndex(tmp_path).advance('telemetry', PARTS)
    assert refused['status'] == 'unavailable'
    assert refused['reason'] == 'unsafe_cache_permissions'


@pytest.mark.parametrize('mode', [0o775, 0o777])
def test_owner_index_still_refuses_cache_writable_by_others(tmp_path, mode):
    import stat

    source(tmp_path)
    cache = tmp_path / 'cache'
    cache.mkdir()
    cache.chmod(mode)
    view = OwnerReadIndex(tmp_path).advance('telemetry', PARTS)
    assert view['status'] == 'unavailable'
    assert view['reason'] == 'unsafe_cache_permissions'
    assert stat.S_IMODE(cache.stat().st_mode) == mode
    assert not (cache / 'owner_read_index.sqlite3').exists()
    assert not (cache / 'owner_read_index').exists()


# LLM: 临时store原路径是owner根推导，不用runtime配置或真实用户数据。
# 函数用途: 创建未写盘的使用统计存储。
def _usage_store(home):
    from agent_py_agent.agent.capability.skill_learning_store import SkillLearningStore

    return SkillLearningStore(home / 'data' / 'skill_learning', home / 'skills')


# LLM: 原summary仍是lifetime权威，缓存删除和裁剪明细均不能降低累计计数。
# 函数用途: 验证索引只投影summary而不重建丢失历史。
def test_indexed_usage_preserves_lifetime_after_detail_trim(tmp_path):
    from agent_py_agent.agent.capability import skill_usage_ledger as module

    assert callable(getattr(module, 'load_skill_usage_summary_report', None))
    store = _usage_store(tmp_path)
    module.record_skill_usage_event(store, event='manual_get', skill_id='builtin:lifetime', source='test')
    ledger, summary_path = store.directory / 'usage_ledger.jsonl', store.directory / 'usage_summary.json'
    item, summary = json.loads(ledger.read_text()), json.loads(summary_path.read_text())
    for counts in (summary['totals'], summary['by_skill']['builtin:lifetime']):
        counts['manual_get'] = counts['effective_uses'] = 5000
    summary['last_sequence'] = 5000
    summary['daily_history'][item['date']]['manual_get'] = 5000
    summary_path.write_text(json.dumps(summary))
    ledger.write_text(''.join(json.dumps({**item, 'sequence': seq}) + '\n' for seq in (4999, 5000)))
    before = summary_path.read_bytes(), ledger.read_bytes()
    report = module.load_skill_usage_summary_report(store)
    assert report['coverage']['status'] == 'complete'
    assert report['summary']['totals']['effective_uses'] == 5000
    assert report['coverage']['detail_history']['status'] == 'partial'
    assert (summary_path.read_bytes(), ledger.read_bytes()) == before
    import shutil

    shutil.rmtree(tmp_path / 'cache' / 'owner_read_index')
    assert module.load_skill_usage_summary(store)['last_sequence'] == 5000


# LLM: 缺summary且明细已经裁剪，不能据最近事件补造lifetime；旧接口也不应返回空计数。
# 函数用途: 验证生命周期权威缺失的结构化未知。
def test_indexed_usage_missing_summary_does_not_rebuild_trimmed_lifetime(tmp_path):
    import pytest

    from agent_py_agent.agent.capability import skill_usage_ledger as module

    assert callable(getattr(module, 'load_skill_usage_summary_report', None))
    store = _usage_store(tmp_path)
    module.record_skill_usage_event(store, event='manual_get', skill_id='builtin:missing', source='test')
    ledger = store.directory / 'usage_ledger.jsonl'
    item = json.loads(ledger.read_text())
    ledger.write_text(json.dumps({**item, 'sequence': 1001}) + '\n')
    (store.directory / 'usage_summary.json').unlink()
    before = ledger.read_bytes()
    report = module.load_skill_usage_summary_report(store)
    assert report['summary'] is None and report['coverage']['status'] == 'unavailable'
    with pytest.raises(ValueError) as caught:
        module.load_skill_usage_summary(store)
    assert caught.value.coverage['status'] == 'unavailable'
    assert ledger.read_bytes() == before and not (store.directory / 'usage_summary.json').exists()


# LLM: 派生缓存故障不影响原writer、配额、锁和双文件提交。
# 函数用途: 验证写账不依赖读索引成功。
def test_indexed_usage_writer_remains_independent_of_cache(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability import skill_usage_ledger as module

    assert callable(getattr(module, 'load_skill_usage_summary_report', None))
    store = _usage_store(tmp_path)

    # LLM: 只替换读投影边界，原writer仍执行真实事务。
    # 函数用途: 注入派生缓存故障。
    def fail(*args, **kwargs):
        raise OSError('injected cache failure')

    monkeypatch.setattr(module.OwnerReadIndex, 'advance', fail)
    module.record_skill_usage_event(store, event='manual_get', skill_id='builtin:independent', source='test')
    saved = json.loads((store.directory / 'usage_summary.json').read_text())
    assert saved['totals']['effective_uses'] == 1
    report = module.load_skill_usage_summary_report(store)
    assert report['summary'] is None and report['coverage']['status'] == 'unavailable'


# LLM: 首次缺源有效零而坏summary未知，两个状态均不应由读取修改事实。
# 函数用途: 验证首次只读及坏汇总结构异常。
def test_indexed_usage_absence_and_bad_summary_are_distinct(tmp_path):
    import pytest

    from agent_py_agent.agent.capability import skill_usage_ledger as module

    assert callable(getattr(module, 'load_skill_usage_summary_report', None))
    store = _usage_store(tmp_path)
    empty = module.load_skill_usage_summary_report(store)
    assert empty['coverage']['status'] == 'complete' and empty['summary']['last_sequence'] == 0
    assert not list(tmp_path.iterdir())
    module.record_skill_usage_event(store, event='manual_get', skill_id='builtin:bad', source='test')
    path = store.directory / 'usage_summary.json'
    path.write_text('{broken')
    report = module.load_skill_usage_summary_report(store)
    assert report['summary'] is None and report['coverage']['status'] == 'unavailable'
    with pytest.raises(ValueError) as caught:
        module.load_skill_usage_summary(store)
    assert caught.value.coverage['status'] == 'unavailable'
    assert path.read_text() == '{broken'


# LLM: 真实并发重建只改派生代次不改规范源；检查点与查询必须同一事务，不能给假complete零。
# 函数用途: 在检查点观察后让另一实例实际重建同源缓存。
def test_owner_index_read_transaction_keeps_checkpoint_count_and_page_together(tmp_path, monkeypatch):
    source(tmp_path)
    index, other = OwnerReadIndex(tmp_path), OwnerReadIndex(tmp_path)
    view = index.advance('telemetry', PARTS)
    original, triggered, attempted = index._checkpoint, [], []

    # LLM: validator不同促使真实重建，不写原JSONL也不伪造查询结果。
    # 函数用途: 创建新的投影格式版本。
    def revalidate(item):
        assert item['schema'] == 'tool_call_telemetry.v1'

    # LLM: 只在本次读已取得检查点后插入第二实例真实事务，不吞SQL异常或伪造返回。
    # 函数用途: 稳定复现检查点和样本之间的并发窗口。
    def checkpoint(connection, sid, domain, parts):
        result = original(connection, sid, domain, parts)
        if not triggered:
            triggered.append(True)
            attempted.append(other.advance('telemetry', PARTS, validator=revalidate))
        return result

    monkeypatch.setattr(index, '_checkpoint', checkpoint)
    result = index.query(view)
    assert triggered and attempted
    assert result['coverage']['status'] != 'complete' or result['total_count'] == 5
    if result['coverage']['status'] == 'complete':
        assert len(result['rows']) == 5


# LLM: 来源跟踪与撤销仅存小键也必须有硬界；耗尽时拒绝新增来源，不能遗忘后把删除说成首次空。
# 函数用途: 真实多源与重复重写验证元数据上限和fail-closed状态。
def test_owner_index_tracking_is_bounded_without_forgetting_deletion(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage import owner_read_index as module

    monkeypatch.setattr(module, '_MAX_TRACKED_SOURCES', 4, raising=False)
    index = OwnerReadIndex(tmp_path)
    paths = []
    for number in range(6):
        path = tmp_path / f'{number}.jsonl'
        path.write_text(json.dumps(row(number)) + '\n')
        paths.append(path)
        index.advance('telemetry', (path.name,))
    assert len(index._seen) <= 4
    paths[-1].unlink()
    deleted = index.advance('telemetry', (paths[-1].name,))
    assert deleted['status'] != 'complete'
    for number in range(8):
        paths[0].write_text(json.dumps(row(number)) + '\n')
        index.advance('telemetry', (paths[0].name,))
    assert len(index._revoked) <= 4


# LLM: 每次重试都重建对象，预算只能读前缀一部分，必须共享受代次约束的真实证明进度。
# 函数用途: 防止跨请求前缀验证永远停留在同一检查点。
def test_r1_new_instances_resume_prefix_proof(tmp_path):
    path = source(tmp_path, 30)
    first = OwnerReadIndex(tmp_path).advance('telemetry', PARTS)
    with path.open('a') as stream:
        stream.write(json.dumps(row(30)) + '\n')
    for _ in range(40):
        index = OwnerReadIndex(tmp_path)
        view = index.advance('telemetry', PARTS, max_bytes=1024)
        if view['status'] == 'complete':
            break
    assert view['status'] == 'complete', view
    assert view['generation'] == first['generation']
    assert index.query(view)['total_count'] == 31


# LLM: 清空进程缓存模拟冷重启，已核实完整分块的持久位置不可回退到零。
# 函数用途: 检验磁盘分块证明续点可以逐拍追平。
def test_r1_persistent_prefix_progress_survives_memo_loss(tmp_path):
    from agent_py_agent.agent.local_storage import owner_read_index as module

    path = source(tmp_path, 50)
    assert OwnerReadIndex(tmp_path).advance('telemetry', PARTS)['status'] == 'complete'
    with path.open('a') as stream:
        stream.write(json.dumps(row(50)) + '\n')
    for _ in range(40):
        module._PROCESS_MEMOS.clear()
        index = OwnerReadIndex(tmp_path)
        view = index.advance('telemetry', PARTS, max_bytes=4096)
        if view['status'] == 'complete':
            break
    assert view['status'] == 'complete', view
    assert index.query(view)['total_count'] == 51


# LLM: 改写位置远离尾窗，必须重新证明旧前缀而不能凭长度增长宣称追加。
# 函数用途: 保留大源前缀改写及同尺寸改写的世代失效保证。
def test_r1_rewrite_outside_tail_window_is_not_append(tmp_path):
    path = source(tmp_path, 500)
    index = OwnerReadIndex(tmp_path)
    old = index.advance('telemetry', PARTS)
    path.write_bytes(path.read_bytes().replace(b'call-0', b'call-X', 1))
    with path.open('a') as stream:
        stream.write(json.dumps(row(500)) + '\n')
    new = index.advance('telemetry', PARTS)
    assert new['status'] == 'complete'
    assert new['generation'] != old['generation']
    assert index.query(old)['coverage']['status'] == 'unavailable'
    assert index.query(new, filters={'call_id': 'call-X'})['total_count'] == 1
    same_size = new
    path.write_bytes(path.read_bytes().replace(b'call-X', b'call-Y', 1))
    rewritten = index.advance('telemetry', PARTS)
    assert rewritten['status'] == 'complete'
    assert rewritten['generation'] != same_size['generation']


# LLM: 坏字段类型及超范围整数必须收口为未知，不能漏出绑定异常或精确零。
# 函数用途: 覆盖历史遥测和使用明细的投影准入。
def test_r1_projection_rejects_bad_types_and_int64(tmp_path):
    cases = [('telemetry', {**row(0), 'status': []}),
             ('telemetry', {**row(0), 'output_bytes': 2**63}),
             ('usage', {'event': [], 'skill_id': 's', 'at': '', 'date': '', 'source': ''}),
             ('usage', {'event': 'adopted', 'skill_id': 's', 'at': '', 'date': '', 'source': '', 'chars': 2**63})]
    for number, (domain, item) in enumerate(cases):
        home = tmp_path / str(number)
        home.mkdir()
        (home / 'source.jsonl').write_text(json.dumps(item) + '\n')
        index = OwnerReadIndex(home)
        view = index.advance(domain, ('source.jsonl',))
        assert view['status'] == 'unavailable'
        assert view['reason'] in {'invalid_schema', 'integer_out_of_range'}
        page = index.query(view)
        assert page['total_count'] is None and page['coverage']['status'] == 'unavailable'


# LLM: 真线程同时推进同源，允许明确冲突但最终结果不可丢行或伪造完整零。
# 函数用途: 覆盖共享证明与检查点发布的并发安全。
def test_r1_concurrent_advance_is_safe(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = source(tmp_path, 50)
    assert OwnerReadIndex(tmp_path).advance('telemetry', PARTS)['status'] == 'complete'
    with path.open('a') as stream:
        stream.write(json.dumps(row(50)) + '\n')
    # LLM: 每个工作线程都用独立实例，真实竞争同一个派生数据库。
    # 函数用途: 执行一拍预算内推进。
    def advance(_number):
        return OwnerReadIndex(tmp_path).advance('telemetry', PARTS, max_bytes=1024)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(advance, range(64)))
    assert all(item['status'] in {'complete', 'partial', 'unavailable'} for item in results)
    index = OwnerReadIndex(tmp_path)
    view = index.advance('telemetry', PARTS)
    assert view['status'] == 'complete', view
    assert index.query(view)['total_count'] == 51


# LLM: 旁听实际SQL而不替换结果，验证续页真正使用seek且完整固定view只计数一次。
# 函数用途: 比较游标和旧offset并检查绑定、总数缓存及查询计划形状。
def test_r1_keyset_seek_and_count_cache(tmp_path, monkeypatch):
    from contextlib import contextmanager

    source(tmp_path, 9)
    index = OwnerReadIndex(tmp_path)
    view = index.advance('telemetry', PARTS)
    original, statements = index._database, []
    # LLM: 真实连接只加trace回调，SQL和事务保持原样。
    # 函数用途: 收集本测试执行的分页语句。
    @contextmanager
    def traced(**kwargs):
        with original(**kwargs) as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(index, '_database', traced)
    first = index.query(view, limit=3)
    second = index.query(view, limit=3, after_cursor=first['next_cursor'])
    third = index.query(view, limit=3, after_cursor=second['next_cursor'])
    assert [r['call_id'] for r in first['rows'] + second['rows'] + third['rows']] == [f'call-{i}' for i in range(9)]
    assert first['total_count'] == second['total_count'] == third['total_count'] == 9
    assert third['next_cursor'] is None
    assert sum('SELECT COUNT(*)' in sql for sql in statements) == 1
    assert all(' OFFSET ' not in sql for sql in statements if 'SELECT r.payload' in sql)
    assert index.query(view, limit=3, offset=3)['rows'] == second['rows']
    mismatched = index.query(view, limit=3, filters={'status': 'ok'}, after_cursor=first['next_cursor'])
    assert mismatched['coverage']['reason'] == 'invalid_cursor'
    assert mismatched['total_count'] is None
    changed = {**first['next_cursor'], 'keys': [0]}
    assert index.query(view, after_cursor=changed)['coverage']['reason'] == 'invalid_cursor'


# LLM: 每拍独立Python进程，没有可复用hasher或模块缓存，仅依赖SQLite完整分块续点。
# 函数用途: 验证真实冷进程在有界预算下单调追平。
def test_r1_cold_process_prefix_resume(tmp_path):
    import subprocess
    import sys

    path = source(tmp_path, 30)
    assert OwnerReadIndex(tmp_path).advance('telemetry', PARTS)['status'] == 'complete'
    with path.open('a') as stream:
        stream.write(json.dumps(row(30)) + '\n')
    script = '''import json,sys
from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
i=OwnerReadIndex(sys.argv[1])
v=i.advance('telemetry',('data','telemetry','tool_calls.jsonl'),max_bytes=4096)
print(json.dumps(v))
'''
    observations = []
    for _ in range(12):
        result = subprocess.run([sys.executable, '-B', '-c', script, str(tmp_path)],
                                check=True, capture_output=True, text=True, timeout=30)
        observations.append(json.loads(result.stdout))
        if observations[-1]['status'] == 'complete':
            break
    assert observations[-1]['status'] == 'complete', observations
    assert len(observations) > 1


# LLM: 审计时间并列时的位置必须升序，倒序时间不是把所有排序键一起反转。
# 函数用途: 验证混合方向seek与旧offset在全部页上的等价性。
def test_r1_audit_keyset_equal_timestamps(tmp_path):
    records = [dict(entry_id=str(n), timestamp=float(n // 3), action='read', user_id='u',
                    channel='c', target_type='t', target_id='x', status='ok') for n in range(9)]
    (tmp_path / 'audit.jsonl').write_text(''.join(json.dumps(item) + '\n' for item in records))
    index = OwnerReadIndex(tmp_path)
    view = index.advance('audit', ('audit.jsonl',))
    for descending in (False, True):
        expected = index.query(view, limit=100, descending=descending)['rows']
        actual, cursor = [], None
        for _ in range(6):
            page = index.query(view, limit=2, descending=descending, after_cursor=cursor)
            assert page['coverage']['status'] == 'complete'
            actual.extend(page['rows'])
            cursor = page['next_cursor']
            if cursor is None:
                break
        assert actual == expected


# LLM: 坏历史数据既不能导致旧公开列表裸崩，也不能转换成成功空列表。
# 函数用途: 检验读索引错误通过遥测兼容接口携带coverage。
def test_r1_historical_overflow_is_structured_for_public_list(tmp_path):
    import pytest

    from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadUnavailable
    from agent_py_agent.agent.observability.telemetry_ledger import ToolTelemetryLedger

    path = source(tmp_path, 1)
    path.write_text(json.dumps({**row(0), 'output_bytes': 2**63}) + '\n')
    ledger = ToolTelemetryLedger(tmp_path)
    page = ledger.query_tool_calls_page()
    assert page['coverage']['reason'] == 'integer_out_of_range'
    assert page['total_count'] is None
    with pytest.raises(OwnerReadUnavailable) as caught:
        ledger.query_tool_calls()
    assert caught.value.coverage['reason'] == 'integer_out_of_range'


# LLM: 在遥测writer进入领域锁后、实际追加写入前的精确窗口内等长改写历史前缀，读索引不得免验跳过。
# 函数用途: 实测追加窗口内等长前缀改写触发旧generation失效与完整重投影。
def test_r2_equal_length_prefix_rewrite_during_telemetry_append_invalidates_generation(tmp_path, monkeypatch):
    from agent_py_agent.agent.observability import telemetry_ledger as telemetry_mod
    from agent_py_agent.agent.observability.telemetry_ledger import ToolTelemetryLedger

    ledger = ToolTelemetryLedger(tmp_path)
    for idx in range(10):
        ledger.record_tool_call(dict(call_id=f'call-{idx}', tool_name='read'))
    old_page = ledger.query_tool_calls_page()
    old_view = old_page['view']
    assert old_view['status'] == 'complete' and old_page['total_count'] == 10

    real_append = telemetry_mod.append_text_beneath
    path = tmp_path / 'data' / 'telemetry' / 'tool_calls.jsonl'

    def corrupting_append(home, parts, line):
        raw = path.read_bytes()
        assert b'"call-0"' in raw
        path.write_bytes(raw.replace(b'"call-0"', b'"call-X"', 1))
        return real_append(home, parts, line)

    monkeypatch.setattr(telemetry_mod, 'append_text_beneath', corrupting_append)
    ledger.record_tool_call(dict(call_id='call-10', tool_name='read'))
    monkeypatch.undo()

    new_page = ledger.query_tool_calls_page()
    new_view = new_page['view']
    assert new_view['status'] == 'complete'
    assert new_view['generation'] != old_view['generation']
    assert ledger.query_tool_calls_page(view=old_view)['coverage']['status'] == 'unavailable'
    assert len(ledger.query_tool_calls(tool_name='read')) == 11
    assert ledger.get_tool_call('call-X') is not None


# LLM: 升级前已存在的64KiB单条大span在冷进程4096字节预算下必须通过可序列化摘要状态逐拍推进完成。
# 函数用途: 验证旧版大span在无进程内memo的独立子进程小预算下仍能收敛至complete。
def test_r2_cold_process_oversized_legacy_span_resume(tmp_path):
    import hashlib
    import sqlite3
    import subprocess
    import sys

    path = source(tmp_path, 60)
    first = OwnerReadIndex(tmp_path).advance('telemetry', PARTS)
    assert first['status'] == 'complete' and first['through'] > 16384
    raw_prefix = path.read_bytes()[:first['through']]
    db_path, = (tmp_path / 'cache' / 'owner_read_index').glob('*.v2.sqlite3')
    with sqlite3.connect(db_path) as conn:
        sid, gen = conn.execute('SELECT sid, generation FROM ori_sources').fetchone()
        conn.execute('DELETE FROM ori_spans WHERE sid=? AND generation=?', (sid, gen))
        conn.execute(
            'INSERT INTO ori_spans(sid,generation,start,stop,digest) VALUES (?,?,?,?,?)',
            (sid, gen, 0, len(raw_prefix), hashlib.sha256(raw_prefix).hexdigest()),
        )
        conn.execute('DELETE FROM ori_meta WHERE key=?', ('proof:' + sid,))
        conn.commit()
    with path.open('a') as stream:
        stream.write(json.dumps(row(60)) + '\n')
    script = '''import json,sys
from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
i=OwnerReadIndex(sys.argv[1])
v=i.advance('telemetry',('data','telemetry','tool_calls.jsonl'),max_bytes=4096)
c=i.query(v)['total_count'] if v['status']=='complete' else None
print(json.dumps({'status':v['status'],'reason':v['reason'],'through':v['through'],'total_count':c}))
'''
    observations = []
    for _ in range(15):
        result = subprocess.run([sys.executable, '-B', '-c', script, str(tmp_path)],
                                check=True, capture_output=True, text=True, timeout=30)
        observations.append(json.loads(result.stdout))
        if observations[-1]['status'] == 'complete':
            break
    assert observations[-1]['status'] == 'complete', observations
    assert len(observations) > 2
    assert observations[-1]['total_count'] == 61


# LLM: 旧版无前缀摘要的4字段追加见证在升级后不得免验跳过，必须回退分块重验并发现历史前缀等长改写。
# 函数用途: 验证残留4字段旧追加见证不会把等长篡改前缀后的过期投影报告为complete。
def test_r3_legacy_four_field_append_witness_requires_prefix_reverification(tmp_path):
    from agent_py_agent.agent.local_storage import owner_read_index as ori_mod
    from agent_py_agent.agent.observability.telemetry_ledger import ToolTelemetryLedger

    for name, keep_legacy_witness in (('control', False), ('legacy_four_field', True)):
        owner_dir = tmp_path / name
        owner_dir.mkdir(parents=True, exist_ok=True)
        ledger = ToolTelemetryLedger(owner_dir)
        for idx in range(4):
            ledger.record_tool_call(dict(call_id=f'call-{idx}', tool_name='read'))
        old_page = ledger.query_tool_calls_page()
        old_view = old_page['view']
        assert old_view['status'] == 'complete' and old_page['total_count'] == 4

        path = owner_dir / 'data' / 'telemetry' / 'tool_calls.jsonl'
        raw = path.read_bytes()
        assert b'"call-0"' in raw
        path.write_bytes(raw.replace(b'"call-0"', b'"call-X"', 1))
        ledger.record_tool_call(dict(call_id='call-4', tool_name='read'))
        observed_stamp = list(ori_mod._stamp(path.lstat()))

        idx_obj = ori_mod.OwnerReadIndex(owner_dir)
        with idx_obj._database(write=True, shard=idx_obj._source_id('telemetry', ('data', 'telemetry', 'tool_calls.jsonl'))) as conn:
            conn.execute('BEGIN IMMEDIATE')
            sid, gen, through, raw_stamp = conn.execute(
                'SELECT sid, generation, through, stamp FROM ori_sources'
            ).fetchone()
            checkpoint_stamp = json.loads(raw_stamp)
            if keep_legacy_witness:
                legacy_proof = json.dumps([gen, int(through), checkpoint_stamp, observed_stamp])
                conn.execute(
                    'INSERT INTO ori_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    ('append:' + sid, legacy_proof),
                )
            else:
                conn.execute('DELETE FROM ori_meta WHERE key=?', ('append:' + sid,))
            conn.commit()

        with ori_mod._PROCESS_MEMO_LOCK:
            ori_mod._PROCESS_MEMOS.clear()
            ori_mod._PROCESS_APPENDS.clear()

        fresh_ledger = ToolTelemetryLedger(owner_dir)
        new_page = fresh_ledger.query_tool_calls_page()
        new_view = new_page['view']
        assert new_view['status'] == 'complete'
        assert new_view['generation'] != old_view['generation']
        assert fresh_ledger.query_tool_calls_page(view=old_view)['coverage']['status'] == 'unavailable'
        assert fresh_ledger.get_tool_call('call-0') is None
        assert fresh_ledger.get_tool_call('call-X') is not None
        assert new_page['total_count'] == 5



# 函数用途: 验证 ori_usage 新增版本与正文字节字段在写入、查询与分位统计中完整保留，并可对旧表惰性扩容。
def test_w2_ori_usage_projected_fields_and_lazy_column_upgrade(tmp_path):
    import sqlite3

    usage_parts = ('data', 'skill_learning', 'usage_ledger.jsonl')
    src_path = tmp_path.joinpath(*usage_parts)
    src_path.parent.mkdir(parents=True, exist_ok=True)
    row_bound = {
        'sequence': 1,
        'date': '2026-11-10',
        'at': '2026-11-10T01:00:00+00:00',
        'event': 'manual_get',
        'kind': 'skill',
        'skill_id': 'owner:alpha',
        'source': 'owner',
        'chars': 120,
        'body_chars': 120,
        'content_sha256': 'a' * 64,
        'task_key': 'task:t-1',
        'incarnation_id': 'inc-1',
        'activation_id': 'act-1',
        'strike_epoch': 0,
    }
    row_ref_only = {
        'sequence': 2,
        'date': '2026-11-10',
        'at': '2026-11-10T02:00:00+00:00',
        'event': 'host_injected',
        'kind': 'skill',
        'skill_id': 'owner:alpha',
        'source': 'owner',
        'chars': 80,
        'body_chars': 0,
        'content_sha256': 'a' * 64,
        'task_key': 'task:t-2',
        'incarnation_id': 'inc-1',
        'activation_id': 'act-1',
        'strike_epoch': 1,
    }

    # 先让 OwnerReadIndex 建立合法私有缓存库，再将 ori_usage 降回旧版 9 个字段列，验证首次 advance 时惰性 ALTER TABLE 升级。
    src_path.write_text(json.dumps(row_bound) + '\n', encoding='utf-8')
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    sid = index._source_id('usage', usage_parts)
    with index._database(create=True, write=True, shard=sid):
        pass
    db_path = tmp_path / 'cache' / 'owner_read_index' / (sid + '.v2.sqlite3')
    conn = sqlite3.connect(db_path)
    try:
        conn.execute('DROP TABLE IF EXISTS ori_usage')
        conn.execute(
            'CREATE TABLE ori_usage ('
            'sid TEXT NOT NULL, generation TEXT NOT NULL, '
            'pos INTEGER NOT NULL, stop INTEGER NOT NULL, payload TEXT NOT NULL, '
            'record_type TEXT, skill_id TEXT, event TEXT, kind TEXT, '
            'source TEXT, date TEXT, at TEXT, sequence INTEGER, chars INTEGER, '
            'PRIMARY KEY (sid, generation, pos, stop))'
        )
        conn.commit()
        old_cols = {row[1] for row in conn.execute('PRAGMA table_info(ori_usage)').fetchall()}
        assert 'body_chars' not in old_cols
        assert 'content_sha256' not in old_cols
    finally:
        conn.close()

    src_path.write_text(json.dumps(row_bound) + '\n' + json.dumps(row_ref_only) + '\n', encoding='utf-8')
    view = index.advance('usage', usage_parts)
    assert view['status'] == 'complete'

    conn = sqlite3.connect(db_path)
    try:
        new_cols = {row[1] for row in conn.execute('PRAGMA table_info(ori_usage)').fetchall()}
        assert {'body_chars', 'strike_epoch', 'content_sha256', 'task_key', 'incarnation_id', 'activation_id'} <= new_cols
    finally:
        conn.close()

    queried = index.query(view, limit=10)
    assert len(queried['rows']) == 2
    assert queried['rows'][0]['body_chars'] == 120
    assert queried['rows'][0]['content_sha256'] == 'a' * 64
    assert queried['rows'][0]['task_key'] == 'task:t-1'
    assert queried['rows'][0]['incarnation_id'] == 'inc-1'
    assert queried['rows'][0]['activation_id'] == 'act-1'
    assert queried['rows'][0]['strike_epoch'] == 0
    assert queried['rows'][1]['body_chars'] == 0
    assert queried['rows'][1]['strike_epoch'] == 1

    quant = index.quantiles(view, field='body_chars', probabilities=(0.5,))
    assert quant['total_count'] == 2
    assert quant['values']['0.5'] == 0


def _rewrite_owner_binding(database, transform):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(database)) as connection, connection:
        binding = json.loads(connection.execute(
            "SELECT value FROM ori_meta WHERE key='binding'"
        ).fetchone()[0])
        transform(binding)
        connection.execute(
            "UPDATE ori_meta SET value=? WHERE key='binding'",
            (json.dumps(binding, ensure_ascii=False, sort_keys=True, separators=(',', ':')),),
        )


@pytest.mark.parametrize(('owner_home', 'owner_id'), [
    ('local/main', 'local/main'),
    ('feishu/scoped-owner', 'owner'),
])
def test_owner_index_reseeds_base_and_shard_after_device_rebind(tmp_path, owner_home, owner_id):
    home = tmp_path / owner_home
    path = source(home)
    path.write_text(''.join(json.dumps({**row(i), 'owner_id': owner_id}) + '\n' for i in range(5)))
    original = path.read_bytes()
    index = OwnerReadIndex(home, owner_id=owner_id)
    old = index.advance('telemetry', PARTS)
    assert old['status'] == 'complete'
    receipt = {'complete': True, 'generation': 'initial'}
    rows = [('thread', 'subagent', 12.0, 'source-ref')]
    assert index.write_pending_wakes(None, receipt, ['source-ref'], rows)

    _, shard_parts, _, _ = index._target(old['source_id'])
    base = home / 'cache' / 'owner_read_index.sqlite3'
    shard = home.joinpath(*shard_parts)
    for database in (base, shard):
        _rewrite_owner_binding(database, lambda binding: binding['root'].__setitem__(0, binding['root'][0] + 1))
    stale_bytes = (base.read_bytes(), shard.read_bytes())
    assert index.capture_view('telemetry', PARTS)['reason'] == 'cache_binding_mismatch'
    assert index.pending_wake_summary() == (None, False, None)
    assert (base.read_bytes(), shard.read_bytes()) == stale_bytes

    new = index.advance('telemetry', PARTS)
    assert new['status'] == 'complete'
    assert new['generation'] != old['generation']
    assert index.query(old)['coverage']['status'] == 'unavailable'
    assert index.query(new)['total_count'] == 5
    rebuilt = {'complete': True, 'generation': 'rebuilt'}
    assert index.write_pending_wakes(None, rebuilt, ['source-ref'], rows)
    assert index.pending_wake_summary() == (rebuilt, True, 12.0)
    assert path.read_bytes() == original
    assert all(not database.with_name(database.name + suffix).exists()
               for database in (base, shard) for suffix in ('-journal', '-wal', '-shm'))


@pytest.mark.parametrize('change', ['inode', 'foreign-home', 'foreign-shard', 'sidefile'])
def test_owner_index_rebind_rejects_other_identity_changes(tmp_path, change):
    home = tmp_path / 'owner'
    path = source(home)
    index = OwnerReadIndex(home, owner_id='owner')
    old = index.advance('telemetry', PARTS)
    assert old['status'] == 'complete'
    _, shard_parts, _, _ = index._target(old['source_id'])
    database = home.joinpath(*shard_parts)

    def mutate(binding):
        if change == 'inode':
            binding['root'][1] += 1
            return
        binding['root'][0] += 1
        if change == 'foreign-home':
            binding['home'] = str(tmp_path / 'other-owner')
        if change == 'foreign-shard':
            binding['shard'] = '0' * 64

    _rewrite_owner_binding(database, mutate)
    sidefile = database.with_name(database.name + '-wal')
    if change == 'sidefile':
        sidefile.touch(mode=0o600)
    before = (path.read_bytes(), database.read_bytes(), database.stat().st_ino)
    view = index.advance('telemetry', PARTS)
    assert view['status'] == 'unavailable'
    assert view['reason'] == ('sqlite_sidefile_present' if change == 'sidefile' else 'cache_binding_mismatch')
    assert (path.read_bytes(), database.read_bytes(), database.stat().st_ino) == before
    if change == 'sidefile':
        assert sidefile.is_file()


@pytest.mark.parametrize('parent', ['cache', 'shard'])
def test_owner_index_rebind_checks_directory_replacement_before_unlink(tmp_path, monkeypatch, parent):
    home = tmp_path / 'owner'
    path = source(home)
    index = OwnerReadIndex(home, owner_id='owner')
    old = index.advance('telemetry', PARTS)
    assert old['status'] == 'complete'
    _, shard_parts, _, _ = index._target(old['source_id'])
    database = home.joinpath(*shard_parts)
    _rewrite_owner_binding(database, lambda binding: binding['root'].__setitem__(0, binding['root'][0] + 1))
    before = (path.read_bytes(), database.read_bytes())
    directory = database.parent if parent == 'shard' else database.parent.parent
    detached = tmp_path / 'detached-cache'
    original_discard = index._discard_cache

    def replace_then_discard(*args):
        directory.rename(detached)
        directory.symlink_to(detached, target_is_directory=True)
        original_discard(*args)

    monkeypatch.setattr(index, '_discard_cache', replace_then_discard)
    view = index.advance('telemetry', PARTS)
    assert view['status'] == 'unavailable'
    assert directory.is_symlink()
    assert (path.read_bytes(), (detached / database.relative_to(directory)).read_bytes()) == before


@pytest.mark.parametrize(('owner_home', 'owner_id'), [
    ('local/main', 'local/main'),
    ('feishu/scoped-owner', 'owner'),
])
def test_owner_index_rebind_on_existing_only_maintenance_writes(tmp_path, monkeypatch, owner_home, owner_id):
    from agent_py_agent.agent.local_storage.owner_read_index import _stamp

    home = tmp_path / owner_home
    path = source(home)
    path.write_text(''.join(json.dumps({**row(i), 'owner_id': owner_id}) + '\n' for i in range(5)))
    index = OwnerReadIndex(home, owner_id=owner_id)
    before = _stamp(path.stat())
    with path.open('a') as stream:
        stream.write(json.dumps({**row(5), 'owner_id': owner_id}) + '\n')
    after = _stamp(path.stat())
    with pytest.raises(FileNotFoundError):
        index._record_append_witness(PARTS, before, after, raw_after=path.read_bytes())
    assert not index.forget('telemetry', PARTS)
    assert not (home / 'cache').exists()

    old = index.advance('telemetry', PARTS)
    assert old['status'] == 'complete'
    assert index.write_pending_wakes(None, {'complete': True, 'generation': 'initial'}, [], [])
    directories = index._directories

    def changed_owner_device(parts, **kwargs):
        root, *cache = directories(parts, **kwargs)
        # owner 根设备号变了，单独挂载的 cache 继续使用自己的设备号。
        return ((root[0] + 1, *root[1:]), *cache)

    monkeypatch.setattr(index, '_directories', changed_owner_device)
    assert index.capture_view('telemetry', PARTS)['reason'] == 'cache_binding_mismatch'
    before = _stamp(path.stat())
    with path.open('a') as stream:
        stream.write(json.dumps({**row(6), 'owner_id': owner_id}) + '\n')
    canonical = path.read_bytes()
    after = _stamp(path.stat())
    # 见证本身没有旧检查点可以更新，但已经安全重建了派生分片。
    assert not index._record_append_witness(PARTS, before, after, raw_after=canonical)
    assert index.capture_view('telemetry', PARTS)['reason'] == 'index_missing'
    recovered = index.advance('telemetry', PARTS)
    assert recovered['status'] == 'complete'
    assert index.query(recovered)['total_count'] == 7

    base = home / 'cache' / 'owner_read_index.sqlite3'
    assert index.forget('telemetry', PARTS)
    assert index.capture_view('telemetry', PARTS)['reason'] == 'index_missing'
    with index._database() as connection:
        binding = json.loads(connection.execute(
            "SELECT value FROM ori_meta WHERE key='binding'"
        ).fetchone()[0])
    assert binding['root'] == list(changed_owner_device(())[0][:2])
    assert base.is_file() and path.read_bytes() == canonical


def test_owner_index_forget_validates_main_binding_before_removing_shard(tmp_path):
    from agent_py_agent.agent.local_storage.owner_read_index import _Issue

    path = source(tmp_path)
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    old = index.advance('telemetry', PARTS)
    assert old['status'] == 'complete'
    assert index.write_pending_wakes(None, {'complete': True, 'generation': 'initial'}, [], [])
    base = tmp_path / 'cache' / 'owner_read_index.sqlite3'
    _rewrite_owner_binding(base, lambda binding: binding['root'].__setitem__(1, binding['root'][1] + 1))
    _, shard_parts, _, _ = index._target(old['source_id'])
    shard = tmp_path.joinpath(*shard_parts)
    before = (path.read_bytes(), shard.read_bytes(), base.read_bytes())
    with pytest.raises(_Issue, match='cache_binding_mismatch'):
        index.forget('telemetry', PARTS)
    assert (path.read_bytes(), shard.read_bytes(), base.read_bytes()) == before


@pytest.mark.parametrize('oversized_for_stale_source', [False, True])
def test_owner_index_stale_reset_does_not_delete_new_generation(tmp_path, monkeypatch, oversized_for_stale_source):
    from agent_py_agent.agent.local_storage.owner_read_index import _Issue

    path = source(tmp_path)
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    old = index.advance('telemetry', PARTS)
    assert old['status'] == 'complete'
    path.write_text(path.read_text().replace('call-0', 'call-X'))
    new = index.advance('telemetry', PARTS)
    assert new['status'] == 'complete' and new['generation'] != old['generation']

    stale_source_bytes = old['source_size']
    if oversized_for_stale_source:
        target = index._target
        _, shard_parts, _, _ = target(old['source_id'])
        shard_bytes = tmp_path.joinpath(*shard_parts).stat().st_size
        stale_source_bytes -= 1

        def target_for_source(shard=None, source_bytes=None):
            directory, parts, cap, schema = target(shard, source_bytes)
            if source_bytes == stale_source_bytes:
                cap = shard_bytes - 1
            return directory, parts, cap, schema

        monkeypatch.setattr(index, '_target', target_for_source)

    with pytest.raises(_Issue, match='stale_generation'), index._database(
        create=True, write=True, shard=old['source_id'], reset=old['generation'],
        source_bytes=stale_source_bytes,
    ):
        pytest.fail('stale reset opened the replacement shard')
    assert index.query(new)['total_count'] == 5


def test_owner_index_only_requires_os_file_lock_when_reseeding(tmp_path, monkeypatch):
    import builtins

    source(tmp_path)
    index = OwnerReadIndex(tmp_path, owner_id='owner')
    import_module = builtins.__import__

    def without_fcntl(name, *args, **kwargs):
        if name == 'fcntl':
            raise ImportError(name)
        return import_module(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', without_fcntl)
    old = index.advance('telemetry', PARTS)
    assert old['status'] == 'complete'
    _, shard_parts, _, _ = index._target(old['source_id'])
    shard = tmp_path.joinpath(*shard_parts)
    _rewrite_owner_binding(shard, lambda binding: binding['root'].__setitem__(0, binding['root'][0] + 1))
    stale = shard.read_bytes()
    assert index.advance('telemetry', PARTS)['reason'] == 'cache_reseed_lock_unavailable'
    assert shard.read_bytes() == stale
