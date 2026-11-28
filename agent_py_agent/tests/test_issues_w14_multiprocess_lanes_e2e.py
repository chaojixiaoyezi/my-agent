"""W14：真实协调维护入口、逐写 transition、空 owner 成本与失效来源拒绝。"""
from __future__ import annotations

import gc
import hashlib
import io
import json
import os
import sqlite3
import threading
import time
import traceback
from functools import wraps

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.request_execution_ports import RequestExecutionContextUnavailable
from agent_py_agent.agent.contracts.optimization_contracts import StoreSchemaNewerError
from agent_py_agent.agent.memory_store import candidates as memory_candidates
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.memory_store.retention_scan import file_fingerprint
from agent_py_agent.agent.memory_store.retention_transition import RetentionPolicyChangedError
from agent_py_agent.agent.user_space import owner_maintenance, storage_lanes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance_transition import run_with_transition
from agent_py_agent.agent.user_space.owner_quota import owner_logical_usage_bytes
from agent_py_agent.agent.user_space.storage_lanes import LANE_BINDINGS, StorageLaneRequest
from agent_py_agent.tests.test_issues_w14_lane_wiring_e2e import (
    _assert_live,
    _assert_retired,
    _expire_idle_sqlite_connections,
    _fd_count,
    _lane_service_clock,
    _observe_state,
    _settled_fd_delta,
)
from agent_py_agent.tests.test_issues_w14_lane_wiring_e2e import lane_world as lane_world


class _RecordingTransition:
    """复制原协调测试的同步短门；仅记录调用并执行 operation，不伪造维护结果。"""

    def __init__(self, home, *, revoke_after=None):
        self.home = home
        self.active = False
        self.commits = []
        self.revoke_after = revoke_after
        self.revoked = RequestExecutionContextUnavailable('fixture transition revoked')

    def __call__(self, operation):
        if self.revoke_after is not None and len(self.commits) >= self.revoke_after:
            raise self.revoked
        assert not self.active
        path = self.home.owner_data_dir / 'maintenance.json'
        before = path.read_bytes() if path.exists() else None
        self.active = True
        try:
            result = operation()
        finally:
            self.active = False
        after = path.read_bytes() if path.exists() else None
        self.commits.append('state' if before != after else 'domain')
        return result


def _watch_state_commits(monkeypatch, home):
    """观察原 canonical 状态写者，重复同字节写也必须分别计数。"""
    writes = []
    original = owner_maintenance.write_json_file_atomic_unlocked

    @wraps(original)
    def write(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == home.owner_data_dir / 'maintenance.json':
            writes.append(path)
        return result

    monkeypatch.setattr(owner_maintenance, 'write_json_file_atomic_unlocked', write)
    return writes


# LLM: 观察器只归因安装时的当前线程及后续新线程；保留原系统调用与写门校验。
# 函数用途: 排除既存外部线程后记录真实未受门保护的写入。
def _watch_mutations(monkeypatch, transition):
    """透明观察真实文件变更、SQLite 写语句及车道写门；不替换任何领域算法。"""
    unfenced, lane_writes = [], set()
    foreign = set(threading.enumerate()) - {threading.current_thread()}

    def record(entry):
        # 保留线程对象，不按可能被新线程复用的 ident 排除写入。
        if threading.current_thread() not in foreign:
            unfenced.append(entry)

    def install(name, original, observer):
        monkeypatch.setattr(os, name, observer)
        # nofollow 按 callable 身份检查能力；观察器仍透传原 dir_fd/follow_symlinks 参数和系统调用。
        for attribute in ('supports_dir_fd', 'supports_fd', 'supports_follow_symlinks'):
            supported = getattr(os, attribute)
            if original in supported:
                monkeypatch.setattr(os, attribute, supported | {observer})

    def watch(name):
        original = getattr(os, name)

        @wraps(original)
        def called(*args, **kwargs):
            result = original(*args, **kwargs)
            if not transition.active:
                record((name, str(args[0])))
            return result

        install(name, original, called)

    for name in ('unlink', 'remove', 'rename', 'replace', 'rmdir', 'mkdir', 'chmod', 'truncate'):
        watch(name)

    original_open = io.open

    class ObservedFile:
        """r+b 打开既有锁不等于写入；只在真实 write/truncate 时记录副作用。"""

        def __init__(self, handle):
            self.handle = handle

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def __iter__(self):
            return iter(self.handle)

        def write(self, *args):
            if not transition.active:
                record(('write', str(self.handle.name)))
            return self.handle.write(*args)

        def truncate(self, *args):
            if not transition.active:
                record(('truncate', str(self.handle.name)))
            return self.handle.truncate(*args)

        def writelines(self, *args):
            if not transition.active:
                record(('writelines', str(self.handle.name)))
            return self.handle.writelines(*args)

    @wraps(original_open)
    def opened(file, mode='r', *args, **kwargs):
        handle = original_open(file, mode, *args, **kwargs)
        if any(flag in mode for flag in 'wx') and not transition.active:
            record(('io.open:' + mode, str(file)))
        return ObservedFile(handle) if any(flag in mode for flag in 'wax+') else handle

    monkeypatch.setattr(io, 'open', opened)
    original_os_open = os.open

    @wraps(original_os_open)
    def descriptor(path, flags, *args, **kwargs):
        try:
            os.stat(path, dir_fd=kwargs.get('dir_fd'), follow_symlinks=False)
            exists = True
        except FileNotFoundError:
            exists = False
        creates = flags & os.O_CREAT and not exists
        fd = original_os_open(path, flags, *args, **kwargs)
        if (creates or flags & os.O_TRUNC) and not transition.active:
            callers = ' -> '.join(f'{frame.filename}:{frame.lineno}#{frame.name}'
                for frame in traceback.extract_stack(limit=32)[:-1])
            record(('os.open:write', str(path), callers))
        return fd

    install('open', original_os_open, descriptor)
    original_connect = sqlite3.connect

    @wraps(original_connect)
    def connected(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        pending_write = False

        def trace(statement):
            nonlocal pending_write
            kind = statement.lstrip().split(None, 1)[0].upper()
            if kind in {'INSERT', 'UPDATE', 'DELETE', 'CREATE', 'DROP', 'ALTER', 'REPLACE', 'VACUUM'}:
                pending_write = True
                if not transition.active:
                    record('sqlite:' + kind)
            elif kind in {'COMMIT', 'END', 'ROLLBACK'}:
                if kind != 'ROLLBACK' and pending_write and not transition.active:
                    record('sqlite:COMMIT')
                pending_write = False

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(sqlite3, 'connect', connected)
    original_write = StorageLaneRequest.run_write

    def lane_write(request, operation):
        assert request.coordinator and request.commit is not None

        def entered():
            assert transition.active
            lane_writes.add(request.kind)
            return operation()

        return original_write(request, entered)

    monkeypatch.setattr(StorageLaneRequest, 'run_write', lane_write)
    return unfenced, lane_writes


# LLM: 用既存线程的真实文件写入和 FD 关闭验证观察范围；维护仍经过原 transition。
# 函数用途: 防止把其他线程的写入与资源释放误算到本次维护。
def test_foreign_thread_io_is_not_attributed_to_transition(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / 'foreign')
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    stop, ready, installed = threading.Event(), threading.Event(), threading.Event()
    wrote_after_install, close_requested, closed = threading.Event(), threading.Event(), threading.Event()
    descriptor_lock = threading.Lock()
    held, errors = [], []

    def close_held():
        with descriptor_lock:
            if held:
                os.close(held.pop())

    def foreign_writer():
        try:
            with descriptor_lock:
                held.append(os.open(tmp_path / 'held.txt', os.O_WRONLY | os.O_CREAT, 0o600))
            while not stop.is_set():
                with descriptor_lock:
                    observed = installed.is_set()
                    (tmp_path / 'foreign.txt').write_text('foreign writer\n', encoding='utf-8')
                    ready.set()
                    if observed:
                        wrote_after_install.set()
                if close_requested.is_set():
                    close_held()
                    closed.set()
                stop.wait(0.01)
        except Exception as exc:
            errors.append(exc)
        finally:
            close_held()

    thread = threading.Thread(target=foreign_writer, daemon=True)
    thread.start()
    try:
        assert ready.wait(5), '外部写线程没有准备完成'
        gc.collect()
        # 只在写入句柄关闭后取同目录范围基准，目录外持有的 FD 不归因于维护。
        with descriptor_lock:
            before_fds = _fd_count(root=home.root)
        transition = _RecordingTransition(home)
        with monkeypatch.context() as patch:
            unfenced, _ = _watch_mutations(patch, transition)
            installed.set()
            assert wrote_after_install.wait(5), '安装观察器后没有发生真实外部写入'
            close_requested.set()
            assert closed.wait(5), '外部线程没有关闭持有的 FD'
            now = time.time()
            for tick in range(128):
                assert owner_maintenance.owner_maintenance_due(home.owner_home_dir, now=now + tick)
                result = run_with_transition(home, now + tick, transition)
                marker = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
                if marker.get('maintenance_partial') is False:
                    assert marker['storage_maintenance']['quota_reconciliation']['complete'] is True
                    break
                # 原配额分片可持一个扫描目录；未完成必须仍到期，不能把它当完成后的泄漏。
            else:
                pytest.fail(f'原维护入口未在有界续片内完成：{marker}')
    finally:
        stop.set()
        thread.join(5)
        close_held()
        assert not thread.is_alive(), '外部写线程未退出'
    assert errors == []
    assert result.ran
    assert unfenced == [], f'foreign descriptor delta: {_fd_count(root=home.root) - before_fds}'
    assert _settled_fd_delta(before_fds, root=home.root) <= 0


# LLM: 所有登记车道与配额扫描都必须真实收敛；跨片生成器可合法持一个目录 FD，不能在仍有配额欠账时测泄漏。
# 函数用途: 沿同一 transition 排空领域和配额工作后，核对逐写受门、双周期及 FD 零增长。
# 显式要求配额续扫，避免未启用配额的夹具在全部车道完成后按日周期退出；两档预算均保持真实分片。
@pytest.mark.parametrize('quota_entries', [None, 32])
def test_transition_wires_all_lanes_and_fences_real_mutations(lane_world, monkeypatch, quota_entries):
    world = lane_world
    import shutil
    from pathlib import Path

    from agent_py_agent.agent.gateway_parts import input_delivery_service
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.observability.telemetry_ledger import (
        ToolCallRecord,
        ToolTelemetryLedger,
    )
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    from agent_py_agent.tests.test_r8_input_turn_retention import _case

    # 新登记的输入引用车道也应有真实过期可退役样本；缺源通道本应纯读。
    seeded_paths, receipt, seeded_ref = _case(world.home.root / 'expired-input-fixture')
    gateway_root = Path(runtime_paths_for_agent(None, world.home.owner_home_dir, world.home)['gateway_workspace'])
    shutil.copytree(seeded_paths.root, gateway_root, dirs_exist_ok=True)
    retired_ref = gateway_root / seeded_ref.relative_to(seeded_paths.root)
    assert input_delivery_service.read_gateway_input_receipt(
        gateway_paths_from_root(gateway_root), receipt.request_id) is not None
    # 遥测投影车道也需真实来源；空目录应零写，不能依赖多跑一轮偶然建索引来证明写门。
    telemetry = ToolTelemetryLedger(world.home.owner_home_dir, owner_id=world.home.owner_id)
    telemetry.record_tool_call(ToolCallRecord(call_id='lane-wiring-call', tool_name='read_file',
        owner_id=world.home.owner_id, task_id='unsettled-telemetry-task', started_at=world.now, ended_at=world.now))
    telemetry_path = world.home.owner_home_dir / 'data/telemetry/tool_calls.jsonl'
    telemetry_raw = telemetry_path.read_bytes()
    transition = _RecordingTransition(world.home)
    before = owner_logical_usage_bytes(world.home.owner_home_dir, exact=True)
    seen, revisited = set(), set()
    first_round_complete = repeated_all = False
    wall_clock = _lane_service_clock(monkeypatch)
    gc.collect()
    _expire_idle_sqlite_connections()
    before_fds = _fd_count(root=world.home.root)
    with monkeypatch.context() as patch:
        unfenced, lane_writes = _watch_mutations(patch, transition)
        state_writes = _watch_state_commits(patch, world.home)
        now = world.now
        deadline = wall_clock() + 20.0
        for tick in range(128):
            result = run_with_transition(world.home, now, transition,
                quota_max_entries=quota_entries, quota_max_ms=owner_maintenance._QUOTA_STEADY_MAX_MS)
            assert result.ran and result.apply_outcome == 'applied'
            marker, kinds = _observe_state(world.home, coordinator=True)
            # 协调模式的配额回执独立于各车道 cursor，由原扫描器实际完成后发布。
            quota_complete = marker['storage_maintenance']['quota_reconciliation']['complete'] is True
            if first_round_complete:
                revisited.update(kinds)
            seen.update(kinds)
            if tick == 0:
                assert world.orphan.exists(), '七天宽限期前不能清扫旧索引节点'
            if not marker['maintenance_partial'] and quota_complete:
                if first_round_complete:
                    repeated_all = revisited == set(LANE_BINDINGS)
                elif seen == set(LANE_BINDINGS):
                    first_round_complete = True
            if not marker['maintenance_partial'] and quota_complete and not world.orphan.exists() and repeated_all:
                break
            assert wall_clock() < deadline, f'协调维护排空超时：{marker["storage_maintenance"]}'
            # 沿原维护入口续扫，不直接关闭/清掉生产扫描器，也不跳到新日周期重开一轮配额扫描。
            now += 7 * 86400 if tick == 0 else (1 if marker['maintenance_partial'] or not quota_complete else
                MemoryRetentionPolicy().maintenance_interval_seconds)
        else:
            pytest.fail(f'协调维护未在有界拍数内排空配额、消费宽限证明并重新走完全部登记车道：{marker}')
    _expire_idle_sqlite_connections()
    assert _settled_fd_delta(before_fds, root=world.home.root) <= 0
    assert seen == revisited == set(LANE_BINDINGS)
    assert repeated_all
    # LocalStore 经 global_write_commit_scope 使用相同原写门；含真实过期历史的其余车道均经 run_write。
    assert lane_writes == set(LANE_BINDINGS) - {'local_events'}
    assert telemetry_path.read_bytes() == telemetry_raw
    assert not retired_ref.exists()
    assert transition.commits.count('state') == tick + 1
    assert len(state_writes) == tick + 1
    _assert_retired(world)
    assert owner_logical_usage_bytes(world.home.owner_home_dir, exact=True) < before
    assert unfenced == []


def test_empty_owner_has_one_state_commit_and_no_lane_commits(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / 'empty')
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    transition = _RecordingTransition(home)
    writes = []
    original_write = StorageLaneRequest.run_write

    def write(request, operation):
        writes.append(request.kind)
        return original_write(request, operation)

    monkeypatch.setattr(StorageLaneRequest, 'run_write', write)
    state_writes = _watch_state_commits(monkeypatch, home)
    result = run_with_transition(home, time.time(), transition)
    assert result.ran and result.apply_outcome == 'applied'
    assert transition.commits.count('state') == 1
    assert len(state_writes) == 1
    assert writes == []
    marker, kinds = _observe_state(home, coordinator=True)
    assert kinds == set(LANE_BINDINGS) and marker['maintenance_epoch'] == 1
    # 与原缺失通道的保留回退路径对照：辅助锁出生及配额对账成本不误算成新增车道写入。
    baseline = ensure_my_agent_home(tmp_path / 'without-lanes')
    baseline.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    baseline_transition = _RecordingTransition(baseline)
    with monkeypatch.context() as patch:
        patch.setattr(storage_lanes, 'LANE_BINDINGS', dict.fromkeys(LANE_BINDINGS, 'nonexistent_issue_lane_module:x'))
        run_with_transition(baseline, time.time(), baseline_transition)
    assert transition.commits == baseline_transition.commits
    assert writes == []


@pytest.mark.parametrize('source,error,reason', [
    ('state', ValueError, 'original_maintenance_source_changed'),
    ('policy', RetentionPolicyChangedError, 'original_retention_source_changed_before_plan'),
    ('generation', StoreSchemaNewerError, 'STORE_SCHEMA_NEWER'),
    ('epoch', ValueError, 'MAINTENANCE_EPOCH_INVALID'),
])
def test_stale_maintenance_source_is_rejected_before_transition(tmp_path, source, error, reason):
    home = ensure_my_agent_home(tmp_path / source)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    path = home.owner_data_dir / 'maintenance.json'
    marker = {'schema_generation': 1, 'maintenance_epoch': 1}
    if source == 'generation':
        marker['schema_generation'] = 2
    if source == 'epoch':
        marker['maintenance_epoch'] = -1
    path.write_text(json.dumps(marker))
    before = path.read_bytes()
    transition = _RecordingTransition(home)
    options = {'expected_state_fingerprint': hashlib.sha256(before).hexdigest(),
               'expected_policy_fingerprint': file_fingerprint(home.owner_retention_json)}
    if source == 'state':
        options['expected_state_fingerprint'] = 'stale'
    if source == 'policy':
        options['expected_policy_fingerprint'] = 'stale'
    with pytest.raises(error, match='^' + reason + '$'):
        run_with_transition(home, time.time(), transition, **options)
    assert path.read_bytes() == before and transition.commits == []


def test_transition_revocation_propagates_without_late_mutations(lane_world):
    world = lane_world
    # 允许原 runtime 安全清理一笔，随后撤销同一个短门，不能回退到无门执行领域删除。
    transition = _RecordingTransition(world.home, revoke_after=1)
    with pytest.raises(RequestExecutionContextUnavailable) as caught:
        run_with_transition(world.home, world.now, transition)
    assert caught.value is transition.revoked
    assert transition.commits == ['domain']
    assert not (world.home.owner_data_dir / 'maintenance.json').exists()
    assert world.orphan.exists() and world.output.exists() and world.evolution.exists()
    assert world.log.exists() and world.retired_tree.exists()
    assert world.live.store.session_tasks.require(world.task.task_id).goal == world.task.goal
    _assert_live(world.live)
    _assert_live(world.second)


# LLM: 冷真实入口沿不可变候选快照读取，不预创建锁或替代领域算法。
# 函数用途: 验证候选只读来源不创建写锁，且读取始终留在短写门外。
def test_candidate_lock_birth_is_fenced_but_reads_and_flock_stay_outside(tmp_path, monkeypatch):
    """冷 owner 的候选快照不需要写锁；有限续片中的真实读取留在门外。"""
    home = ensure_my_agent_home(tmp_path / 'candidate-cold')
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    lock = home.owner_memory_candidates_jsonl.with_suffix('.jsonl.lock')
    assert not lock.exists()
    transition = _RecordingTransition(home)
    births, flocks, reads = [], [], []
    original_open = json_io._open_private_lock_descriptor
    original_flock = json_io._flock_descriptor
    original_read = retention_scan._PinProjection._candidate_rows

    # LLM: 保留原open返回和异常，只记录当前真实短门是否活跃。
    # 函数用途: 观察准确候选锁FD的出生窗口。
    def opened(path):
        if path == lock:
            births.append((path, transition.active))
        return original_open(path)

    # LLM: 以设备及inode匹配真实候选FD，原flock及其阻塞行为保持。
    # 函数用途: 记录候选读锁等待是否占用短门。
    def flocked(descriptor, *, blocking=True):
        if lock.exists():
            actual, target = os.fstat(descriptor), lock.stat()
            if (actual.st_dev, actual.st_ino) == (target.st_dev, target.st_ino):
                flocks.append(transition.active)
        return original_flock(descriptor, blocking=blocking)

    # LLM: 透传原只读借用入口，不伪造缓存或返回行。
    # 函数用途: 观察真实候选解析时的门状态。
    def scanned(projection, path):
        if path == home.owner_memory_candidates_jsonl:
            reads.append(transition.active)
        yield from original_read(projection, path)

    monkeypatch.setattr(json_io, '_open_private_lock_descriptor', opened)
    monkeypatch.setattr(json_io, '_flock_descriptor', flocked)
    monkeypatch.setattr(retention_scan._PinProjection, '_candidate_rows', scanned)
    for tick in range(128):
        result = run_with_transition(home, time.time() + tick, transition)
        if reads:
            break
    assert result.ran and result.apply_outcome == 'applied'
    assert births == flocks == [], '不可变候选快照读取不应创建或等待写锁'
    assert reads and not any(reads), '候选读取必须留在短写门外'
    assert not lock.exists()
    assert transition.commits.count('state') == tick + 1


# LLM: 在当前候选快照入口撤回同一来源，原异常身份和canonical状态均须核对。
# 函数用途: 保证撤权后不创建候选锁，也不发表新的维护状态。
def test_revocation_at_candidate_scan_prevents_lock_birth(tmp_path, monkeypatch):
    """在真实候选规划入口撤权，缺失锁不得先创建再等后续状态提交拒绝。"""
    home = ensure_my_agent_home(tmp_path / 'candidate-revoked')
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    lock = home.owner_memory_candidates_jsonl.with_suffix('.jsonl.lock')
    assert not lock.exists()
    transition = _RecordingTransition(home)
    original = retention_scan._PinProjection._candidate_rows

    # LLM: 仅改变真实录制门的撤权时刻，原候选读链仍完整执行。
    # 函数用途: 在锁出生前撤销本次transition。
    def revoked(projection, path):
        transition.revoke_after = len(transition.commits)
        yield from original(projection, path)

    monkeypatch.setattr(retention_scan._PinProjection, '_candidate_rows', revoked)
    state_path = home.owner_data_dir / 'maintenance.json'
    for tick in range(128):
        before = state_path.read_bytes() if state_path.exists() else None
        try:
            run_with_transition(home, time.time() + tick, transition)
        except RequestExecutionContextUnavailable as caught:
            assert caught is transition.revoked
            break
    else:
        pytest.fail('有限候选来源未进入真实快照读取')
    assert (state_path.read_bytes() if state_path.exists() else None) == before
    assert not lock.exists()


# LLM: 使用真实候选writer与删除CAS；不重入门、准确删除回执和实际清空均须满足。
# 函数用途: 验证新增协调读锁接线未破坏到期候选的嵌套删除。
def test_due_candidate_retirement_reuses_transition_without_reentry(tmp_path, monkeypatch):
    """真实候选删除仍需写门；候选锁/raw写嵌套在已有短窗口中，不能二次取得原门。"""
    home = ensure_my_agent_home(tmp_path / 'candidate-due')
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    candidates = memory_candidates.CandidateService(home.owner_memory_candidates_jsonl)
    candidate = candidates.observe(memory_candidates.CandidateObservation(candidate_type='lesson',
        content='到期候选正文', subject_key='w14.candidate-retire', origin='model_inferred',
        scope=memory_candidates.MemoryScope('personal', 'personal'), promotion_target='lesson'))
    candidates.transition(candidate.candidate_id, 'rejected', reviewer='fixture')
    assert len(candidates.list()) == 1
    transition = _RecordingTransition(home)
    with monkeypatch.context() as patch:
        unfenced, _ = _watch_mutations(patch, transition)
        result = run_with_transition(home, time.time() + 40 * 86400, transition)
    assert result.ran and result.apply_outcome == 'applied'
    assert candidates.list() == []
    assert result.retention.ok
    assert [(action.record_id, action.status) for action in result.retention.actions
            if action.operation == 'candidate_delete'] == [(candidate.candidate_id, 'deleted')]
    assert transition.commits.count('state') == 1
    assert unfenced == []
