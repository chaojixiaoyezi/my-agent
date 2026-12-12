# LLM: 使用真实草稿、演进请求/候选、自动与用户提案writer，临时Owner内推进时间并注入并发。
# 模块用途: 验证资产辅助TTL通道不碰正式版本、blob、待发表证据和用户提案。
import gc
import json
import os
import subprocess
import sys
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import revision_history as history
from agent_py_agent.agent.assets.turn_extractor import (
    commit_extracted_assets,
    propose_assets_from_turns,
    save_evolution_draft,
)
from agent_py_agent.agent.common.directory_lock import locked_private_directory
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home, home_paths
from agent_py_agent.agent.user_space.owner_quota import owner_logical_usage_bytes
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_issues_w14_lane_wiring_e2e import _fd_count


# LLM: 真实初始化只落临时目录，策略和pin来源与生产格式一致。
# 函数用途: 返回测试Owner与本轮观察时刻。
@pytest.fixture
def setup(tmp_path):
    return ensure_my_agent_home(tmp_path / 'home'), datetime.now(timezone.utc)


# LLM: 辅助lane与引用投影各自的25ms片只读测试推进的单调时钟；条目/字节预算、pin来源、目录、锁与unlink仍真实执行。
#   宿主负载不能再让引用投影或lane片在观察点前到期；测试自行替换的片时钟（慢pin、空片）仍覆盖本时钟。
# 函数用途: 固定两处片预算时钟，只有测试显式推进时片才到期。
@pytest.fixture(autouse=True)
def slice_clock(monkeypatch):
    from agent_py_agent.agent.memory_store import retention_scan_budget
    from agent_py_agent.agent.user_space import storage_lanes

    clock = SimpleNamespace(now=1000.0)
    source = SimpleNamespace(monotonic=lambda: clock.now)
    monkeypatch.setattr(storage_lanes, 'time', source)
    monkeypatch.setattr(retention_scan_budget, 'time', source)
    return clock


# LLM: 参数为冻结调度DTO；每次调用重新建立预算，不保存模型侧隐形状态。
# 函数用途: 创建辅助通道请求。
def request(setup, *, cursor=None, items=128, now=None, commits=None, hold=False):
    home, instant = setup
    commit = None
    if commits is not None:
        # LLM: 只记录并原样执行领域变更，不伪造成功回执。
        # 函数用途: 观察run_write是否实际被调用。
        def commit(operation):
            commits.append(True)
            return operation()
    return StorageLaneRequest('asset_auxiliary', home, now or instant.timestamp(), cursor or {},
        StorageLaneBudget(items, None, None), hold, commits is not None, None, commit)


# LLM: 游标每片JSON往返，阶段和候选目录必须真实推进至完成。
# 函数用途: 模拟重启直至一轮辅助维护结束。
def drain(setup, *, cursor=None, items=128, now=None):
    rows = []
    for _ in range(100):
        result = history.maintain_asset_auxiliary_lane(request(setup, cursor=cursor, items=items, now=now))
        validate_lane_receipt(result)
        rows.append(result)
        if result['complete']:
            return rows
        cursor = json.loads(json.dumps(result['cursor']))
    pytest.fail('auxiliary lane did not complete: ' + repr(rows[-1]))


def write_evolution_json(home, parts, value):
    path = home.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def evolution_request(setup, name, *, processed=True, age=15):
    home, now = setup
    value = {'schema_version': 'asset_evolution_request.v1', 'run_id': name, 'evidence_tags': ['query_failed']}
    if processed:
        value['result'] = {'status': 'query_failed', 'notices': [], 'routes': []}
    value['created_at'] = (now - timedelta(days=age)).isoformat()
    parts = ('data', 'asset_evolution', 'requests', name + '.json')
    write_evolution_json(home.owner_home_dir, parts, value)
    return home.owner_home_dir.joinpath(*parts)


# 仿旧格式放置草稿，维护入口只应跳过它。
def draft(setup, name, *, age=15):
    home, now = setup
    value = {'schema_version': 'asset_draft.v1', 'kind': 'script', 'asset_id': name, 'payload_blob': 'a' * 64,
             'code_sha256': 'b' * 64, 'side_blobs': {}, 'base_version': None, 'fingerprint': 'c' * 64}
    value.update(created_at=(now - timedelta(days=age)).isoformat(), updated_at=(now - timedelta(days=age)).isoformat())
    parts = ('data', 'asset_evolution', 'drafts', 'script', name + '.json')
    write_evolution_json(home.owner_home_dir, parts, value)
    return home.owner_home_dir.joinpath(*parts)


# LLM: 提案正文通过既有校验器，不启动脚本或模型。
# 函数用途: 生成自动演进草稿。
def automatic(setup, *, family='a' * 64, age=15):
    home, now = setup
    script = {'script_id': 'automatic-' + family[:4], 'title': '自动草稿', 'language': 'python',
        'entry_source': 'def main(inputs):\n return {}\n', 'input_schema': {'properties': {}}, 'output_schema': {'properties': {}}}
    value = save_evolution_draft(home.owner_home_dir, family, script, run_id='auto-run', thread_id='auto-thread',
        created_at=(now - timedelta(days=age)).isoformat())
    return home.owner_home_dir / 'data' / 'asset_extractions' / (value['proposal_id'] + '.json')


# 已退役的候选只读保留，不进入提炼草稿的 TTL 清理。
# 函数用途: 创建到期候选并回填测试时间。
def candidate(setup, name='candidate', *, age=31):
    home, now = setup
    value = {'schema_version': 'asset_evolution_candidate.v1', 'candidate_id': 'legacy'}
    value['created_at'] = (now - timedelta(days=age)).isoformat()
    parts = ('data', 'asset_evolution', 'candidates', 'script', name, value['candidate_id'] + '.json')
    write_evolution_json(home.owner_home_dir, parts, value)
    return home.owner_home_dir.joinpath(*parts)


# LLM: 用户草稿来自真实会话，不携带自动族/到期字段；提交使用原确认入口。
# 函数用途: 保存一个用户草稿或已正式提交的提案。
def user_proposal(setup, name, *, committed=False):
    home, _ = setup
    store = ConversationStore(home.owner_home_dir / 'conversations')
    thread = store.threads.get_or_create({'channel': 'tui', 'channel_conversation_id': name})
    message = store.messages.append({'thread_id': thread.thread_id, 'role': 'user', 'content': name})
    value = propose_assets_from_turns(store, owner_home=home.owner_home_dir,
        turn_refs=[{'thread_id': thread.thread_id, 'message_id': message.message_id}], target_types=('script',))
    if committed:
        assert commit_extracted_assets(home.owner_home_dir, proposal_id=value['proposal_id'])['ok']
    return home.owner_home_dir / 'data' / 'asset_extractions' / (value['proposal_id'] + '.json')


# LLM: 线程持有与生产相同的请求锁或记录集合锁，事件保证测试观察点准确；给出sidecar时记录持有者所持锁文件inode。
# 函数用途: 构造可重复的原领域锁竞争，released事件确认锁已在上下文退出后真实释放。
@contextmanager
def held_lock(lock, sidecar=None):
    ready, release, released = threading.Event(), threading.Event(), threading.Event()
    holder = SimpleNamespace(inode=None, released=released)
    # LLM: 上下文退出才释放锁，不用sleep猜测锁已获得。
    # 函数用途: 持有真实领域锁。
    def worker():
        with lock:
            if sidecar is not None:
                holder.inode = os.stat(sidecar).st_ino
            ready.set()
            assert release.wait(10)
        released.set()
    thread = threading.Thread(target=worker)
    thread.start()
    assert ready.wait(5)
    try:
        yield holder
    finally:
        release.set()
        thread.join(5)
        assert not thread.is_alive() and released.is_set()


# 子进程经生产锁入口持有同一规范OS锁；只打印锁文件inode与释放回执作握手，不写任何领域记录。
_LOCK_HOLDER_PROGRAM = '''
import os
import sys
from pathlib import Path

target = Path(sys.argv[2])
if sys.argv[1] == 'json':
    from agent_py_agent.agent.common.json_io import locked_json_path

    lock, sidecar = locked_json_path(target), target.with_name(target.name + '.lock')
else:
    from agent_py_agent.agent.common.directory_lock import locked_private_directory

    lock = locked_private_directory(target, relative_parts=('data', 'asset_extractions'), lock_name='.records.lock')
    sidecar = target / 'data' / 'asset_extractions' / '.records.lock'
with lock:
    print('held', os.stat(sidecar).st_ino, flush=True)
    sys.stdin.readline()
print('released', flush=True)
'''


# LLM: 另一进程只占OS锁层，本进程线程锁层保持空闲；握手行由读线程转为事件，所有等待有界并断言。
# 函数用途: 构造跨进程的同一规范锁竞争，退出时确认子进程已释放并正常结束。
@contextmanager
def held_lock_in_process(kind, target):
    child = subprocess.Popen([sys.executable, '-c', _LOCK_HOLDER_PROGRAM, kind, str(target)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        cwd=Path(__file__).resolve().parents[2])
    lines, ready, released = [], threading.Event(), threading.Event()
    # LLM: 只把子进程输出转成握手事件并留作失败诊断。
    # 函数用途: 读取持锁与释放回执。
    def read():
        for line in child.stdout:
            lines.append(line.rstrip('\n'))
            if line.startswith('held '):
                ready.set()
            elif line.startswith('released'):
                released.set()
    reader = threading.Thread(target=read)
    reader.start()
    try:
        assert ready.wait(30), lines
        inode = int(next(line for line in lines if line.startswith('held ')).split()[1])
        yield SimpleNamespace(inode=inode, released=released)
    finally:
        child.stdin.close()
        try:
            code = child.wait(30)
        except subprocess.TimeoutExpired:
            child.kill()
            code = child.wait(5)
        reader.join(5)
        assert code == 0 and released.is_set() and not reader.is_alive(), lines


# LLM: 原锁入口与异常原样执行；只记录尝试时的成员名、锁文件inode、本片剩余时间与已计读取字节。
# 函数用途: 进入一个领域锁并登记取得或忙碌的观察点。
@contextmanager
def _observed_lock(manager, name, sidecar, attempts, attempted):
    meter = history._AUXILIARY_READ_METER.get()
    fact = {'name': name, 'inode': sidecar.stat().st_ino if sidecar.exists() else None,
            'remaining_ms': None if meter is None else meter['budget'].remaining_ms(),
            'read_bytes': None if meter is None else meter['bytes']}
    with ExitStack() as stack:
        try:
            stack.enter_context(manager)
        except BlockingIOError:
            attempts.append({**fact, 'outcome': 'busy'})
            attempted.set()
            raise
        attempts.append({**fact, 'outcome': 'acquired'})
        yield


# LLM: 显式镜像两个生产锁入口的签名，不用宽泛参数吞掉新增关键字；锁仍由原实现取得。
# 函数用途: 观察辅助lane对请求叶锁和提炼集合锁的实际尝试，attempted事件标记本片已撞上忙锁。
def observe_member_locks(monkeypatch):
    from agent_py_agent.agent.assets import turn_extractor

    attempts, attempted = [], threading.Event()
    records_lock = turn_extractor.locked_private_directory

    def observed_records(root, *, lock_name, relative_parts=(), wait_check=None):
        return _observed_lock(records_lock(root, lock_name=lock_name, relative_parts=relative_parts,
            wait_check=wait_check), lock_name, Path(root).joinpath(*relative_parts, lock_name), attempts, attempted)

    monkeypatch.setattr(turn_extractor, 'locked_private_directory', observed_records)
    return attempts, attempted


# LLM: 混合真实writer样本验证所有phase；计量比较精确逻辑用量，blob和正式版本逐字保留。
# 函数用途: 覆盖TTL矩阵、保护对象、释放计量和阶段推进。
def test_real_writers_ttl_matrix_and_exact_usage(setup):
    home, _ = setup
    root = home.owner_home_dir
    expired = [automatic(setup)]
    retained = [evolution_request(setup, 'processed'), draft(setup, 'old-draft', age=15), candidate(setup),
        evolution_request(setup, 'pending', processed=False), draft(setup, 'new-draft', age=0),
        draft(setup, 'near-ttl-draft', age=13), automatic(setup, family='b' * 64, age=0),
        user_proposal(setup, 'user-draft'), user_proposal(setup, 'committed', committed=True)]
    from agent_py_agent.tests.legacy_asset_records import legacy_versions
    legacy_versions(root, 'script', 'published', 101)
    evolution = root / 'data' / 'asset_evolution'
    protected = {path: path.read_bytes() for folder in ('versions', 'blobs') for path in (evolution / folder).rglob('*') if path.is_file()}
    before = owner_logical_usage_bytes(root, exact=True)
    expected_freed = sum(path.stat().st_size for path in expired)
    rows = []
    # 引用投影未完时本轮只保留；按原一小时轮次继续，直到同一批到期记录真正退休。
    for cycle in range(8):
        rows.extend(drain(setup, now=setup[1].timestamp() + cycle * 3601))
        if all(not path.exists() for path in expired):
            break
    after = owner_logical_usage_bytes(root, exact=True)
    assert sum(row['deleted_items'] for row in rows) == 1
    assert sum(row['freed_bytes'] for row in rows) == expected_freed == before - after
    assert all(not path.exists() for path in expired)
    assert all(path.exists() for path in retained)
    assert all(path.read_bytes() == value for path, value in protected.items())
# LLM: 自动草稿与用户确认共用原.records.lock，竞争后保留精确提案续点；事件依次固定已持同一锁、本片已尝试该成员、锁已释放。
# 函数用途: 在进程内或另一进程持锁下验证集合锁有界等待、只读一次与释放后重试。
def _extraction_records_lock_busy(setup, monkeypatch, holder):
    home, _ = setup
    path = automatic(setup)
    size = path.stat().st_size
    cursor = {'phase': 'extractions', 'kind': 'script', 'after': ''}
    sidecar = path.parent / '.records.lock'
    attempts, attempted = observe_member_locks(monkeypatch)
    lock = (held_lock(locked_private_directory(home.owner_home_dir, relative_parts=('data', 'asset_extractions'),
                                               lock_name='.records.lock'), sidecar)
            if holder == 'thread' else held_lock_in_process('records', home.owner_home_dir))
    with lock as held:
        result = history.maintain_asset_auxiliary_lane(request(setup, cursor=cursor))
        assert result['skipped']['lock_busy'] == 1 and not result['complete'] and path.exists()
        assert attempted.is_set() and [(item['name'], item['outcome']) for item in attempts] == [('.records.lock', 'busy')]
        assert attempts[0]['inode'] == held.inode == sidecar.stat().st_ino and attempts[0]['remaining_ms'] > 0
        # 锁侧车计入访问数；唯一正文只读一次，未决提案仍留在续点之后。
        assert attempts[0]['read_bytes'] == result['bytes'] == size
        assert result['items'] == len(list(path.parent.iterdir()))
        assert result['skipped'] == {'lock_busy': 1} and result['deleted_items'] == 0
        assert all(result['cursor'][key] == value for key, value in cursor.items())
    assert held.released.is_set()
    assert sum(row['deleted_items'] for row in drain(setup, cursor=result['cursor'])) == 1
    assert path.parent.joinpath('.records.lock').exists()


# LLM: 本进程线程持有集合锁，进程内互斥与OS锁同时被占。
# 函数用途: 验证集合锁有界等待与重试。
def test_extraction_records_lock_busy(setup, monkeypatch):
    _extraction_records_lock_busy(setup, monkeypatch, 'thread')


# LLM: 另一进程只占同一.records.lock的OS锁，本进程互斥空闲；有界轮询到期后仍按锁忙保留。
# 函数用途: 验证跨进程持锁时集合锁有界等待与重试。
def test_extraction_records_lock_busy_out_of_process_holder(setup, monkeypatch):
    _extraction_records_lock_busy(setup, monkeypatch, 'process')


def test_small_budget_restart_progress(setup):
    paths = [automatic(setup, family=str(i) * 64) for i in range(3)]
    rows = drain(setup, items=1)
    assert all(row['items'] <= 1 for row in rows)
    assert len(rows) > len(paths) and sum(row['deleted_items'] for row in rows) == len(paths)
    assert all(not path.exists() for path in paths)
    next_pass = history.maintain_asset_auxiliary_lane(request(setup, cursor=rows[-1]['cursor']))
    assert next_pass['items'] == 0 and next_pass['complete']


# LLM: 不先初始化冷Owner；无data目录不能通过写门或锁创建存储。
# 函数用途: 验证冷路径、legal_hold和pass gate均零写。
def test_cold_hold_and_pass_gate_zero_write(tmp_path, setup):
    home = home_paths(tmp_path / 'cold')
    calls = []
    result = history.maintain_asset_auxiliary_lane(request((home, setup[1]), commits=calls))
    assert result['complete'] and calls == [] and not home.owner_home_dir.exists()
    path = evolution_request(setup, 'held')
    result = history.maintain_asset_auxiliary_lane(request(setup, hold=True, commits=calls))
    assert result['deferred_reason'] == 'legal_hold' and path.exists() and calls == []
    result = history.maintain_asset_auxiliary_lane(request(setup, cursor={'next_pass_at': setup[1].timestamp() + 1}, commits=calls))
    assert result['items'] == 0 and calls == []


# LLM: 一个异常候选目录项只能被保守跳过，不应卡住其它候选和提炼阶段。
# 函数用途: 复现并约束异常首项导致cursor不推进的实现。
def test_candidate_non_directory_does_not_starve_following_phases(setup):
    path = candidate(setup, 'zzz-valid')
    (path.parent.parent / 'aaa').write_text('not a directory')
    extraction = automatic(setup)
    rows = drain(setup, cursor={'phase': 'candidates', 'kind': 'script', 'after': ''})
    assert sum(row['deleted_items'] for row in rows) == 1
    assert path.exists() and not extraction.exists()


# LLM: 小于单个JSON的预算不能先整读再报超限；坏JSON的实际读取也不能被报告为零。
# 函数用途: 覆盖辅助记录的实际字节预算和解析失败计量。
@pytest.mark.parametrize('invalid', [False, True])
def test_auxiliary_read_budget_and_invalid_json_accounting(setup, invalid):
    path = automatic(setup)
    if invalid:
        path.write_bytes(b'{' * 31)
    dto = replace(request(setup), budget=StorageLaneBudget(128, 64, None))
    result = history.maintain_asset_auxiliary_lane(dto)
    assert path.exists() and result['bytes'] <= 64
    if invalid:
        assert result['bytes'] == 31 and result['skipped']['unknown_schema'] == 1
    assert result['deleted_items'] == 0


# LLM: 预算假钟只在真实pins处推进，不替换引用视图；每个有到期候选的片必须前进，空集合仍走原阶段切换。
# 函数用途: 验证慢扫描下辅助候选最终清完、完整轮结束、字节计量及FD观察都准确。
def test_slow_pin_snapshot_still_retires_due_auxiliary_files(setup, monkeypatch, record_property):
    from types import SimpleNamespace

    from agent_py_agent.agent.memory_store import retention_scan
    from agent_py_agent.agent.user_space import storage_lanes
    from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_MS

    paths = [automatic(setup, family=str(i) * 64) for i in range(3)]
    expected_bytes = sum(path.stat().st_size for path in paths)
    blobs = setup[0].owner_home_dir / 'data/asset_evolution/blobs'
    preserved = {path: path.read_bytes() for path in blobs.rglob('*') if path.is_file()}
    original = retention_scan.current_retention_pins
    pin_calls, commits = [], []
    clock = [0.0]

    def slow_pins(*args, **kwargs):
        pin_calls.append(True)
        clock[0] += 2 * STORAGE_LANE_SLICE_MS / 1000
        return original(*args, **kwargs)

    monkeypatch.setattr(retention_scan, 'current_retention_pins', slow_pins)
    # 只模拟pin超时，避免宿主目录/JSON读取抢先耗尽本测试的25ms预算。
    monkeypatch.setattr(storage_lanes, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    gc.collect()
    before = _fd_count(root=setup[0].root)
    cursor, rows = {'phase': 'candidates', 'kind': 'script', 'after': ''}, []
    for _ in range(8):
        pending = any(path.exists() for path in paths)
        pins_before, commits_before = len(pin_calls), len(commits)
        row = history.maintain_asset_auxiliary_lane(request(setup, cursor=cursor, commits=commits))
        validate_lane_receipt(row)
        rows.append(row)
        assert len(pin_calls) - pins_before <= 1
        if pending:
            assert row['deleted_items'] == 1
            assert len(pin_calls) - pins_before == len(commits) - commits_before == 1
        else:
            # candidates穷尽后仍须经过原extractions空阶段；无工作不取得写门，不伪称做了删除。
            assert row['deleted_items'] == 0 and len(commits) == commits_before
        if row['complete']:
            break
        assert row['cursor'] != cursor
        cursor = json.loads(json.dumps(row['cursor']))
    assert rows[-1]['complete'] is True and all(not path.exists() for path in paths)
    assert sum(row['deleted_items'] for row in rows) == len(paths)
    assert sum(row['freed_bytes'] for row in rows) == expected_bytes
    assert all(path.read_bytes() == body for path, body in preserved.items())
    assert history._AUXILIARY_READ_METER.get() is None
    gc.collect()
    delta = _fd_count(root=setup[0].root) - before
    record_property('fd_delta', delta)
    record_property('pin_calls', len(pin_calls))
    assert delta == 0


@pytest.mark.parametrize('empty_slices', [0, 2])
@pytest.mark.parametrize('condition', ['lock_busy', 'unlink_failure'])
def test_auxiliary_failure_paths_close_descriptors(setup, monkeypatch, record_property, condition, empty_slices):
    import os
    from contextlib import nullcontext
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import storage_lanes
    from agent_py_agent.agent.user_space.directory_paging import directory_page

    path = automatic(setup)
    original, failed = os.unlink, []
    clock, delayed = [0.0], []
    original_directory = storage_lanes._real_directory

    # LLM: 只给预算时钟注入有限扫描延迟，真实目录、记录、锁、pin与unlink保持不变。
    # 函数用途: 制造合法零候选片，确保错误路径测试不依赖25毫秒内到达unlink。
    def directory_scan(*args, **kwargs):
        result = original_directory(*args, **kwargs)
        if len(delayed) < empty_slices:
            delayed.append(True)
            clock[0] += storage_lanes.STORAGE_LANE_SLICE_MS / 1000 + 1
        return result

    if empty_slices:
        monkeypatch.setattr(storage_lanes, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
        monkeypatch.setattr(storage_lanes, '_real_directory', directory_scan)

    # LLM: 能力检查保留，仅在实际目标父FD的unlink处报错，不吞其它文件操作。
    # 函数用途: 证明到达了真实删除观察点，而非把预算延期当删除失败。
    def fail_unlink(name, *args, **kwargs):
        if name == path.name and kwargs.get('dir_fd') is not None:
            failed.append(True)
            raise OSError('simulated unlink failure')
        return original(name, *args, **kwargs)

    if condition == 'unlink_failure':
        monkeypatch.setattr(os, 'unlink', fail_unlink)
        # 能力不变，错误必须发生在实际unlink观察点而非平台能力检查阶段。
        monkeypatch.setattr(os, 'supports_dir_fd', os.supports_dir_fd | {fail_unlink})
    sidecar = path.parent / '.records.lock'
    attempts, attempted = observe_member_locks(monkeypatch)
    lock = held_lock(locked_private_directory(setup[0].owner_home_dir, relative_parts=('data', 'asset_extractions'),
                                             lock_name='.records.lock'), sidecar) if condition == 'lock_busy' else nullcontext()
    with lock as holder:
        gc.collect()
        before = _fd_count(root=setup[0].root)
        cursor, rows = {}, []
        for _ in range(100):
            row = history.maintain_asset_auxiliary_lane(request(setup, cursor=cursor))
            validate_lane_receipt(row)
            rows.append(row)
            gc.collect()
            delta = _fd_count(root=setup[0].root) - before
            assert delta == 0 and path.exists() and row['deleted_items'] == 0
            assert not row['complete'] and row['cursor']['after'] == ''
            assert history._AUXILIARY_READ_METER.get() is None
            if row['skipped'].get('lock_busy') or failed:
                break
            # 没到故障点只能是扫描预算耗尽；不能静默接受其它跳过原因或错误。
            assert row['items'] == 0 and not row['errors'] and not row['skipped']
            cursor = json.loads(json.dumps(row['cursor']))
        else:
            pytest.fail(f'auxiliary failure observation never reached: {rows!r}')
        record_property('fd_delta', delta)
        assert [r['items'] for r in rows[:empty_slices]] == [0] * empty_slices
        # 片时钟只在注入的空片推进：观察点必定落在第empty_slices+1片，引用投影不会先行到期。
        assert len(rows) == empty_slices + 1
        if condition == 'lock_busy':
            assert row['skipped']['lock_busy'] == 1
            assert attempted.is_set() and [(item['name'], item['outcome']) for item in attempts] == [('.records.lock', 'busy')]
            assert attempts[0]['inode'] == holder.inode == sidecar.stat().st_ino and attempts[0]['remaining_ms'] > 0
            assert attempts[0]['read_bytes'] == row['bytes'] == path.stat().st_size
            assert row['items'] >= 1
            assert row['skipped'] == {'lock_busy': 1}
            owner = setup[0].owner_home_dir
            upcoming, _, _ = directory_page(owner, path.parent.relative_to(owner).parts,
                                             row['cursor'].get('directory', {}), 128)
            assert path.name in upcoming
        else:
            assert failed and row['errors']
            assert [(item['name'], item['outcome']) for item in attempts] == [('.records.lock', 'acquired')]
    if condition == 'lock_busy':
        assert holder.released.is_set()
    monkeypatch.setattr(os, 'unlink', original)
    assert sum(item['deleted_items'] for item in drain(setup, cursor=row['cursor'])) == 1
    assert not path.exists()


# LLM: 使用真实域外关闭与域内持有验证计数边界，不允许 scoped 观察把真正泄漏也忽略。
# 函数用途: 证明无关 FD 清理不扰动基线，而夹具内多留一个 FD 仍可检出。
def test_auxiliary_fd_observation_ignores_foreign_cleanup_but_detects_growth(setup, tmp_path):
    root = setup[0].root
    with (tmp_path / 'outside.txt').open('w') as foreign:
        before = _fd_count(root=root)
        foreign.close()
        assert _fd_count(root=root) == before
        with (root / 'held.txt').open('w'):
            assert _fd_count(root=root) == before + 1
    assert _fd_count(root=root) == before


# LLM: 原unlink先删后同步；目录同步失败时仍要把已确认删除量记入回执，并报告同步错误。
# 函数用途: 验证辅助请求删除后发生fsync错误的实际计量。
def test_auxiliary_unlink_fsync_failure_counts_deleted_bytes(setup, monkeypatch):
    import os
    import stat

    path = automatic(setup)
    expected = path.stat().st_size
    original = os.fsync
    # LLM: 仅拒绝目录同步，所有JSON仍来自真实writer。
    # 函数用途: 注入unlink后目录同步错误。
    def fail_directory_fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError('directory sync failure')
        return original(descriptor)
    monkeypatch.setattr(os, 'fsync', fail_directory_fsync)
    result = history.maintain_asset_auxiliary_lane(request(setup))
    assert not path.exists() and result['freed_bytes'] == expected and result['deleted_items'] == 1
    assert result['errors']


# LLM: 同时钩住旧bytes入口和新snapshot入口，均在真实读后发布新COMMITTED代次；不允许解析旧值配新身份。
# 函数用途: 验证提炼退休读后替换不能删除新状态。
def test_extraction_read_identity_cannot_delete_replacement(setup, monkeypatch):
    from agent_py_agent.agent.assets import turn_extractor as extractor

    home, now = setup
    path = automatic(setup)
    original_value = json.loads(path.read_text())
    replacement = dict(original_value, status='COMMITTED', revision=original_value['revision'] + 1)
    parts = ('data', 'asset_extractions', path.name)
    original_bytes = extractor.read_bytes_beneath
    original_snapshot = history._auxiliary_snapshot
    changed = []
    # LLM: 用真实原子writer发表替代叶，不修改被读FD或伪造其身份。
    # 函数用途: 在读后查用间隙替换当前记录。
    def publish_new():
        changed.append(True)
        write_evolution_json(home.owner_home_dir, parts, replacement)
    # LLM: 旧实现的实际bytes观察点，供反例适用于旧入口。
    # 函数用途: 读取旧正文后原子发表新状态。
    def bytes_then_replace(*args, **kwargs):
        raw = original_bytes(*args, **kwargs)
        publish_new()
        return raw
    # LLM: 新实现必须将同一FD的值和身份一起交给删除复核。
    # 函数用途: 读取快照后发表另一个真实inode。
    def snapshot_then_replace(*args, **kwargs):
        result = original_snapshot(*args, **kwargs)
        publish_new()
        return result
    monkeypatch.setattr(extractor, 'read_bytes_beneath', bytes_then_replace)
    monkeypatch.setattr(history, '_auxiliary_snapshot', snapshot_then_replace)
    freed = extractor.retire_expired_extraction_draft(home.owner_home_dir, path.stem,
        now=now, expected_revision=original_value['revision'])
    assert changed == [True] and freed == 0 and json.loads(path.read_text()) == replacement


# LLM: 扫描与提交复读都是真实FD读取，同一片累计不得超过总预算；不足时下一片只准备一个名字并重核。
# 函数用途: 验证完整读取计量和小预算下的持续推进。
def test_auxiliary_commit_rereads_share_budget_and_resume(setup):
    paths = [automatic(setup, family=str(i) * 64) for i in range(3)]
    sizes = [path.stat().st_size for path in paths]
    calls = []
    budget = sum(sizes)
    first = history.maintain_asset_auxiliary_lane(replace(request(setup, commits=calls),
        budget=StorageLaneBudget(128, budget, None)))
    assert first['bytes'] == budget and calls == [] and not first['complete']
    assert first['deferred_reason'] == 'budget_exhausted' and all(path.exists() for path in paths)
    total = first['freed_bytes']
    cursor = first['cursor']
    for _ in range(20):
        row = history.maintain_asset_auxiliary_lane(replace(request(setup, cursor=cursor),
            budget=StorageLaneBudget(128, budget, None)))
        assert row['bytes'] <= budget
        total += row['freed_bytes']
        cursor = json.loads(json.dumps(row['cursor']))
        if row['complete']:
            break
    assert row['complete'] and total == sum(sizes) and all(not path.exists() for path in paths)
    assert history._AUXILIARY_READ_METER.get() is None


@pytest.mark.parametrize("legacy", [False, True])
def test_first_extraction_page_keeps_retry_at_directory_start(setup, legacy):
    home, now = setup
    paths = []
    for index in range(3):
        draft = save_evolution_draft(home.owner_home_dir, f"{index:x}" * 64, {
            "script_id": f"large-{index}", "title": "Large draft",
            "language": "python", "entry_source": "# " + "x" * 3_200_000 + "\ndef main(inputs):\n    return {}\n",
            "input_schema": {"properties": {}}, "output_schema": {"properties": {}},
        }, run_id="run", thread_id="thread", created_at=(now - timedelta(days=15)).isoformat())
        paths.append(home.owner_home_dir / "data" / "asset_extractions" / (draft["proposal_id"] + ".json"))
    first = history.maintain_asset_auxiliary_lane(request(setup, cursor={"phase": "extractions"}))
    assert first["deleted_items"] == 0 and first["deferred_reason"] == "budget_exhausted"
    retry = json.loads(json.dumps(first["cursor"]))
    assert retry["retry_name"] and retry["directory"]["directory_identity"]
    if legacy:
        retry.pop("directory")
    second = history.maintain_asset_auxiliary_lane(request(setup, cursor=retry))
    assert second["deleted_items"] == 1
    drain(setup, cursor=second["cursor"])
    assert not any(path.exists() for path in paths)


# LLM: pending存在就是保留依据，包括巨大的损坏JSON；不应为了决定保留而整读未知载荷。
# 函数用途: 验证pending探测不消耗未申报的JSON读取量。
def test_large_invalid_pending_is_protected_without_reading(setup):
    home, _ = setup
    path = draft(setup, 'large-pending')
    pending = home.owner_home_dir / 'data' / 'asset_evolution' / 'pending' / 'script' / path.name
    pending.parent.mkdir(parents=True)
    pending.write_bytes(b'{' * 4096)
    size = path.stat().st_size
    result = history.maintain_asset_auxiliary_lane(replace(request(setup,
        cursor={'phase': 'drafts', 'kind': 'script', 'after': ''}), budget=StorageLaneBudget(128, size * 2, None)))
    assert path.exists() and pending.stat().st_size == 4096
    assert result['bytes'] == result['protected'] == result['deleted_items'] == 0


# 函数用途: 模拟没有原生目录流/dir_fd 的宿主（如 Windows），替换两个谓词在所有已加载模块里的绑定。
def _without_native_directory_streams(monkeypatch):
    from agent_py_agent.agent.common import nofollow_fs
    from agent_py_agent.agent.user_space import directory_paging

    originals = {
        '_supports_dir_fd': nofollow_fs._supports_dir_fd,
        '_native_directory_supported': directory_paging._native_directory_supported,
    }
    for module in list(sys.modules.values()):
        if not getattr(module, '__name__', '').startswith('agent_py_agent'):
            continue
        for name, original in originals.items():
            if getattr(module, name, None) is original:
                monkeypatch.setattr(module, name, lambda: False)


def test_auxiliary_lane_completes_without_native_directory_streams(setup, monkeypatch):
    # 便携枚举必须走完全部阶段；单叶读取/删除仍是严格dir_fd路径，在此类宿主上只能保留（fail-closed）。
    files = [draft(setup, 'portable-old-draft', age=15), draft(setup, 'portable-new-draft', age=0),
             candidate(setup, 'portable-candidate')]
    _without_native_directory_streams(monkeypatch)
    rows = drain(setup)
    assert [error for row in rows for error in row['errors']] == []
    assert rows[-1]['complete'] is True and rows[-1]['cycle_generation'] == 1
    assert sum(row['items'] for row in rows) == 0
    assert sum(row['deleted_items'] for row in rows) == 0
    assert all(path.exists() for path in files)
