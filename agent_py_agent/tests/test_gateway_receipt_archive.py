# LLM: 只用临时Gateway目录与真实原终态/投影合同，不触碰生产队列；缺实现先以断言失败。
# 模块用途: 验证终态分段可回读、欠账保护、预算和提交前原件保留。
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from threading import Event

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention as archive
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import (
    _terminal_gateway_request_payload,
    mark_gateway_terminal_projection_complete,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions


# LLM: 缺失API是明确功能红测，不通过ImportError掩盖无效夹具。
# 函数用途: 取得唯一分段维护入口。
def _sealer():
    operation = getattr(archive, 'seal_gateway_receipts_slice', None)
    assert callable(operation), 'bounded terminal receipt sealing is not implemented'
    return operation


# LLM: 终态、投影和结算marker均由原产品builder构造；附带真实旧chunk文件。
# 函数用途: 在临时目录准备一个已完成并可复核的请求。
def _settled(paths, key='request-a', *, completed_at=1, pending=False, sealed_chunk_replay=False,
             status='done', output='answer', owner_id=None):
    from agent_py_agent.agent.gateway_parts.recovery import gateway_terminal_projection_folder

    response = {'id': key, 'ok': status == 'done', 'status': status, 'ended_at': completed_at, 'output': output}
    if status == 'work_pending':
        response['turn_phase'] = 'closed'
    submitted = {'id': key, 'user_id': 'alice', 'prompt': 'hello'}
    if owner_id is not None:
        submitted['owner_id'] = owner_id
    if sealed_chunk_replay:
        submitted.update(GatewayAskExecutionOptions(sealed_chunk_replay=True).to_payload())
    payload = _terminal_gateway_request_payload(key, submitted, response)
    write_json_file_atomic(paths.terminal / f'{key}.json', payload)
    folder = gateway_terminal_projection_folder(paths, response)
    write_json_file_atomic(folder / f'{key}.json', payload)
    write_json_file_atomic(paths.responses / f'{key}.json', response)
    mark_gateway_terminal_projection_complete(paths, key, response, settlement_pending=pending)
    chunk = folder / f'{key}.chunks.jsonl'
    chunk.write_bytes(b'{"event":"delta","text":"answer"}\n')
    return payload, response, chunk


@pytest.fixture
def replayable_receipts():
    from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

    with ExitStack() as leases:
        def bind(paths):
            # 原客户端已声明能读封存流，物理清理还需证明上一代写者已经退出。
            _, identity = _old_birth(True)
            _write_stop_fact(paths, identity=identity)
            lifecycle = leases.enter_context(standalone_lifecycle_guard(paths.root))
            assert leases.enter_context(gateway_lock_retirement_scope(paths, lifecycle))
            return partial(_settled, paths, sealed_chunk_replay=True)

        yield bind


# LLM: 原件删除前须可从同一规范读口准确回读；不允许为每个ID留下locator文件。
# 函数用途: 验证多文件合段、物理移除和原JSON读取fallback。
def test_gateway_receipt_archive_seals_and_reads_original_paths(tmp_path, replayable_receipts):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    settled = replayable_receipts(paths)
    payload, response, chunk = settled()
    report = _sealer()(paths, before=100, max_entries=4, max_ms=1000)
    assert report['sealed_requests'] == 1 and report['errors'] == []
    assert not (paths.terminal / 'request-a.json').exists()
    assert not (paths.responses / 'request-a.json').exists() and not chunk.exists()
    assert read_json_file(paths.terminal / 'request-a.json') == payload
    assert read_json_file(paths.responses / 'request-a.json') == response
    segments = list((paths.root / 'archive').glob('receipts-seg-*.jsonl'))
    assert len(segments) == 1
    rows = [json.loads(line) for line in segments[0].read_text().splitlines()]
    assert len(rows) >= 4
    assert not list((paths.root / 'archive').glob('request-a*'))


def test_legacy_chunk_reader_can_reopen_after_seal_and_retirement(tmp_path, replayable_receipts):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    settled = replayable_receipts(paths)
    _, _, chunk = settled(sealed_chunk_replay=False)
    first, second = b'{"text":"one"}\n', b'{"text":"two"}\n'
    chunk.write_bytes(first + second)
    opened, resume = Event(), Event()

    def read_loose():
        with chunk.open('rb') as stream:
            assert stream.readline() == first
            opened.set()
            assert resume.wait(5)
            assert stream.readline() == second
        return chunk.read_bytes()

    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(read_loose)
        try:
            assert opened.wait(5)
            report = _sealer()(paths, before=100, max_entries=1, max_ms=1000)
            assert report['sealed_requests'] == 1 and report['errors'] == []
            assert [row['reason'] for row in report['deferred_requests']] == ['chunk_reader_drain_unconfirmed']
            assert not (paths.terminal / 'request-a.json').exists()
            assert archive.lookup_sealed_receipt(paths, chunk.relative_to(paths.root).as_posix()) == first + second
            retired = archive.retire_archived_gateway_turn_locks_slice(paths, before=100, max_entries=1, max_ms=1000)
            assert retired['errors'] == [] and retired['retired_chunks'] == 0
        finally:
            resume.set()
        assert reader.result(timeout=5) == first + second


# LLM: 年轻、未结算、活跃processing和明确未知结果不能被终态目录名洗成安全回收对象。
# 函数用途: 验证不同保护事实均保留原件且不生成假封存回执。
@pytest.mark.parametrize('protection', ['young', 'settlement', 'processing', 'unknown'])
def test_gateway_receipt_archive_protects_unsettled_or_active(tmp_path, protection):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths, completed_at=1000 if protection == 'young' else 1, pending=protection == 'settlement')
    if protection == 'processing':
        write_json_file_atomic(paths.processing / 'request-a.json', {'id': 'request-a', 'status': 'processing'})
    if protection == 'unknown':
        row = read_json_file(paths.terminal / 'request-a.json')
        row['execution_unknown'] = True
        write_json_file_atomic(paths.terminal / 'request-a.json', row)
    report = _sealer()(paths, before=100, max_entries=4, max_ms=1000)
    assert report['sealed_requests'] == 0
    assert (paths.terminal / 'request-a.json').exists()


# LLM: 即使目录中有积压，每拍只观察指定数量的原候选，不用list/glob全量装入内存。
# 函数用途: 验证小预算多拍能够继续并减少多个松散请求。
def test_gateway_receipt_archive_small_budget_progresses(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    for key in ('one', 'two', 'three'):
        _settled(paths, key)
    totals = []
    for _ in range(6):
        report = _sealer()(paths, before=100, max_entries=1, max_ms=1000)
        assert report['scanned_entries'] <= 1
        totals.append(report['sealed_requests'])
    assert sum(totals) == 3
    assert all(read_json_file(paths.responses / f'{key}.json')['id'] == key for key in ('one', 'two', 'three'))


# LLM: 发布段失败时原件与投影必须保留，不能先unlink再尝试写归档。
# 函数用途: 验证备份/索引未成功提交前无破坏性删除。
def test_gateway_receipt_archive_failed_segment_write_keeps_loose(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths)
    sealer = _sealer()

    # LLM: 注入真实段发布口的失败，不替换原读口或清理结果。
    # 函数用途: 模拟磁盘故障发生于第一份不可变段发布。
    def fail(*args, **kwargs):
        raise OSError('segment disk full')

    monkeypatch.setattr(archive, 'write_bytes_atomic_beneath', fail)
    report = sealer(paths, before=100, max_entries=4, max_ms=1000)
    assert report['errors'] and report['sealed_requests'] == 0
    assert (paths.terminal / 'request-a.json').exists() and (paths.responses / 'request-a.json').exists()


# LLM: 发布段成功、manifest回执失败会留下可验证孤儿段；重试不能永久卡死或删除未索引原件。
# 函数用途: 验证中途崩溃后同一批前像可安全重试。
def test_gateway_receipt_archive_recovers_segment_publish_interruption(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths)
    original = archive.write_bytes_atomic_beneath

    # LLM: 只中断manifest写一次，保留真实已发布段与全部原件。
    # 函数用途: 模拟段发布之后进程未完成manifest。
    def fail_manifest(root, parts, data, **kwargs):
        if parts[-1] == 'receipts-manifest.json':
            raise OSError('manifest failed')
        return original(root, parts, data, **kwargs)

    monkeypatch.setattr(archive, 'write_bytes_atomic_beneath', fail_manifest)
    assert _sealer()(paths, before=100, max_ms=1000)['errors']
    assert (paths.terminal / 'request-a.json').exists()
    monkeypatch.setattr(archive, 'write_bytes_atomic_beneath', original)
    result = _sealer()(paths, before=100, max_ms=1000)
    assert result['sealed_requests'] == 1 and result['errors'] == []
    assert read_json_file(paths.responses / 'request-a.json')['output'] == 'answer'


# LLM: 发布时捕获的旧前像不能掩盖随后出现的processing或结算欠账；拿回原T后必须重核。
# 函数用途: 验证发布与删除之间重新活跃的请求仍保留全部热文件。
def test_gateway_receipt_archive_rechecks_active_after_publication(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths)
    publish = archive._publish_receipt_segment

    # LLM: 发布后模拟同请求恢复变活，不更改归档或删除逻辑。
    # 函数用途: 在两个T窗口之间注入真实在途文件。
    def reactivate(*args):
        publish(*args)
        write_json_file_atomic(paths.processing / 'request-a.json', {'id': 'request-a'})

    monkeypatch.setattr(archive, '_publish_receipt_segment', reactivate)
    result = _sealer()(paths, before=100, max_ms=1000)
    assert result['sealed_requests'] == 0
    assert (paths.terminal / 'request-a.json').exists()
    assert (paths.responses / 'request-a.json').exists()


def test_gateway_receipt_archive_rejects_staged_publication_after_a_newer_seal(tmp_path, monkeypatch):
    import time

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths, output='older')
    capture = archive._capture_receipt_bundle
    now = time.monotonic()

    def capture_then_expire(*args):
        nonlocal now
        result = capture(*args)
        now += 0.026
        return result

    with monkeypatch.context() as scope:
        scope.setattr(time, 'monotonic', lambda: now)
        scope.setattr(archive, '_capture_receipt_bundle', capture_then_expire)
        staged = _sealer()(paths, before=100, max_ms=25)
    assert staged['archived_requests'] == 0 and not staged['complete']
    root = str(paths.root.absolute())
    original_scan = archive._RECEIPT_SCANS.pop(root)
    _settled(paths, output='newer')
    newest = (paths.responses / 'request-a.json').read_bytes()
    replacement = _sealer()(paths, before=100, max_ms=1000)
    assert replacement['sealed_requests'] == 1 and not replacement['errors']

    archive._RECEIPT_SCANS[root] = original_scan
    resumed = _sealer()(paths, before=100, max_ms=25)
    assert resumed['archived_requests'] == 0 and resumed['errors'] == []
    assert archive.lookup_sealed_receipt(paths, 'responses/request-a.json') == newest


def _settled_show_prompt(paths, request_id, compiled_prompt, estimate):
    from agent_py_agent.agent.agent_core.models import AgentRunResult
    from agent_py_agent.agent.gateway_parts.request_execution import _update_response_from_result

    submitted = {'id': request_id, 'user_id': 'alice', 'prompt': 'Summarize', 'include_prompt': True}
    final = 'x' * 2048
    result = AgentRunResult(compiled_prompt, final, 'fixture-model', 0, model_response=final,
                            prompt_token_estimate=estimate, model_output_tokens=683)
    response = {'id': request_id, 'ok': True, 'status': 'done', 'ended_at': 1}
    _update_response_from_result(response, result, submitted)
    assert response['prompt'] == compiled_prompt
    terminal = _terminal_gateway_request_payload(request_id, submitted, response)
    members = (paths.terminal / f'{request_id}.json', paths.done / f'{request_id}.json',
               paths.responses / f'{request_id}.json')
    for path, body in zip(members, (terminal, terminal, response), strict=True):
        write_json_file_atomic(path, body)
    mark_gateway_terminal_projection_complete(paths, request_id, response)
    return (*members, archive._optional_receipt_paths(paths, members[0])[3])


def test_gateway_receipt_archive_converges_at_25ms_for_show_prompt_backlog(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    expected = {}
    bundle_sizes = []
    compiled = 'abc' * (750 * 1024 // 3)
    for index in range(1000):
        key = f'request-{index:04d}'
        if index % 100 == 99:
            members = _settled_show_prompt(paths, key, compiled, 256_000)
            raw = {path.relative_to(paths.root).as_posix(): path.read_bytes() for path in members}
            assert all(len(body) < archive._RECEIPT_MAX_FILE_BYTES for body in raw.values())
            bundle_sizes.append(sum(map(len, raw.values())))
            expected.update(raw)
        else:
            _settled(paths, key)
    assert all(2_300_000 < size < 2_400_000 for size in bundle_sizes)

    cursor, sealed = '', 0
    for ticks in range(1, 2501):
        report = _sealer()(paths, before=100, max_ms=25, resume_after=cursor)
        assert report['errors'] == []
        sealed += report['sealed_requests']
        cursor = report['resume_after']
        if report['complete']:
            break
    assert report['complete'] and sealed == 1000, (ticks, sealed, report)
    assert not list(paths.terminal.glob('*.json'))
    assert all(not (paths.root / relative).exists() and archive.lookup_sealed_receipt(paths, relative) == body
               for relative, body in expected.items())
    print(f'{sealed} original bundles retired in {ticks} 25ms slices; large bundle sizes {bundle_sizes}')


@pytest.mark.parametrize('transition',
                         ['steady', 'restart', 'manifest', 'segment', 'locator', 'source', 'new_member', 'processing'])
def test_gateway_receipt_archive_reuses_only_current_generation_proofs(tmp_path, monkeypatch, transition):
    import os
    import time

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.gateway_parts.io import try_gateway_turn_transition

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    members = _settled_show_prompt(paths, 'show-prompt', 'abc' * (750 * 1024 // 3), 256_000)
    kept = {path: path.read_bytes() for path in members}
    published = _sealer()(paths, before=100, max_ms=1000, remove_loose=False)
    assert published['archived_requests'] == 1 and published['complete'] and published['errors'] == []
    now = time.monotonic()
    monkeypatch.setattr(time, 'monotonic', lambda: now)
    original_verify = archive._read_sealed_receipt_row
    verified = []

    def verify_then_expire(paths, relative, row, *, deadline):
        nonlocal now
        value = original_verify(paths, relative, row, deadline=deadline)
        if row is not None:
            verified.append(relative)
            now += 0.026
        return value

    monkeypatch.setattr(archive, '_read_sealed_receipt_row', verify_then_expire)
    report = _sealer()(paths, before=100, max_ms=25)
    assert report['archived_requests'] == 0 and report['sealed_requests'] == 0 and report['errors'] == []
    assert not report['complete'] and len(verified) == 1
    with locked_json_path(paths.root / 'archive' / 'receipts-maintenance', blocking=False):
        with try_gateway_turn_transition(paths, 'show-prompt') as acquired:
            assert acquired
    assert all(path.read_bytes() == body for path, body in kept.items())

    if transition == 'restart':
        archive._RECEIPT_SCANS.pop(str(paths.root.absolute())).close()
    elif transition in {'manifest', 'segment', 'locator'}:
        directory = paths.root / 'archive'
        if transition == 'segment':
            replaced = next(directory.glob('receipts-seg-*.jsonl'))
        else:
            replaced = directory / ('receipts-manifest.json' if transition == 'manifest' else 'receipts-index.sqlite3')
        replacement = replaced.with_suffix('.replacement')
        replacement.write_bytes(replaced.read_bytes())
        os.replace(replacement, replaced)
    elif transition == 'new_member':
        paths.failed.mkdir(exist_ok=True)
        (paths.failed / 'show-prompt.chunks.jsonl').write_bytes(b'{"text": "late"}\n')
    elif transition == 'source':
        canonical = members[0]
        original_stat = canonical.stat()
        replacement = canonical.with_suffix('.replacement')
        replacement.write_bytes(kept[canonical])
        os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        os.replace(replacement, canonical)
    elif transition == 'processing':
        write_json_file_atomic(paths.processing / 'show-prompt.json', {'id': 'show-prompt'})

    sealed = 0
    for _ in range(12):
        report = _sealer()(paths, before=100, max_ms=25, resume_after=report['resume_after'])
        assert report['errors'] == []
        sealed += report['sealed_requests']
        if report['complete']:
            break
    assert report['complete']
    canonical_rel = members[0].relative_to(paths.root).as_posix()
    if transition in {'source', 'new_member', 'processing'}:
        assert sealed == 0 and verified == [canonical_rel]
        assert all(path.read_bytes() == body for path, body in kept.items())
    else:
        assert sealed == 1 and all(not path.exists() for path in kept)
        assert verified.count(canonical_rel) == (1 if transition == 'steady' else 2)


def test_gateway_receipt_archive_resumes_after_follower_unlink_interruption(tmp_path, monkeypatch):
    import os

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    members = _settled_show_prompt(paths, 'show-prompt', 'abc' * (750 * 1024 // 3), 256_000)
    originals = {path: path.read_bytes() for path in members}
    original_unlink = os.unlink
    response_directory = (paths.responses.stat().st_dev, paths.responses.stat().st_ino)

    def interrupt(name, *, dir_fd=None):
        if name == 'show-prompt.json' and dir_fd is not None:
            parent = os.fstat(dir_fd)
            if (parent.st_dev, parent.st_ino) == response_directory:
                raise OSError('injected follower unlink interruption')
        return original_unlink(name, dir_fd=dir_fd)

    with monkeypatch.context() as scope:
        scope.setattr(os, 'unlink', interrupt)
        interrupted = _sealer()(paths, before=100, max_ms=1000)
    assert interrupted['archived_requests'] == 1 and interrupted['sealed_requests'] == 0
    assert [error['error_type'] for error in interrupted['errors']] == ['OSError']
    assert not members[1].exists()
    assert all(path.read_bytes() == originals[path] for path in (members[0], *members[2:]))
    assert all(archive.lookup_sealed_receipt(paths, path.relative_to(paths.root).as_posix()) == body
               for path, body in originals.items())

    # 冷启动仅见原段、locator 与持久意图。活跃保护在下一次获取原 T 后仍然生效。
    processing = paths.processing / 'show-prompt.json'
    _settled(paths, 'unrelated')
    write_json_file_atomic(processing, {'id': 'show-prompt'})
    for _ in range(20):
        protected = _sealer()(paths, before=100, max_ms=25)
        assert protected['errors'] == []
        if protected['complete']:
            break
    assert protected['complete']
    assert not (paths.terminal / 'unrelated.json').exists()
    assert members[0].read_bytes() == originals[members[0]]
    processing.unlink()

    retired = 0
    for _ in range(20):
        resumed = _sealer()(paths, before=100, max_ms=25)
        assert resumed['archived_requests'] == 0 and resumed['errors'] == []
        retired += resumed['sealed_requests']
        if resumed['complete']:
            break
    assert resumed['complete'] and retired == 1
    assert all(not path.exists() and archive.lookup_sealed_receipt(paths, path.relative_to(paths.root).as_posix()) == body
               for path, body in originals.items())


@pytest.fixture
def isolated_owner_retention_projections(monkeypatch):
    from agent_py_agent.agent.memory_store import retention_scan

    # 临时 owner 目录留下的未完成投影不能占据本用例的进程级槽位。
    registries = (retention_scan._PIN_BUILDS, retention_scan._CURRENT_PIN_BUILDS,
                  retention_scan._PARKED_PIN_BUILDS)
    names = ('_PIN_BUILDS', '_CURRENT_PIN_BUILDS', '_PARKED_PIN_BUILDS')
    isolated = [type(registry)() for registry in registries]
    for name, registry in zip(names, isolated, strict=True):
        monkeypatch.setattr(retention_scan, name, registry)
    yield
    with retention_scan._PIN_BUILDS_LOCK:
        snapshots = {snapshot for registry in isolated for snapshot in registry.values()}
        for registry in isolated:
            registry.clear()
    for snapshot in snapshots:
        snapshot.close()


def _owner_maintenance_slices(home, now, **budget):
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.agent.user_space.storage_lanes import LANE_BINDINGS

    # 先推进原留存证明，再观察目标通道回执，保留原单拍时间预算。
    for tick in range(len(LANE_BINDINGS)):
        current = now + tick
        assert run_owner_retention_if_due(home, now=current, include_global_indexes=False, **budget).ran
        yield json.loads((home.owner_data_dir / 'maintenance.json').read_text()), current


# LLM: 从真实默认owner维护入口观察账本与归档；读口切换已闭合：非legal_hold封存后删除原件，legal_hold不封存也不删除。
# 函数用途: 验证生产维护调用真实适配器并持久化同一份游标。
@pytest.mark.parametrize('hold', [False, True])
def test_default_owner_maintenance_runs_protected_storage_adapters(tmp_path, hold, isolated_owner_retention_projections):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    home = ensure_my_agent_home(tmp_path / 'home')
    root = runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace']
    paths = gateway_paths_from_root(root)
    _settled(paths)
    policy = json.loads(home.owner_retention_json.read_text())
    policy['legal_hold'] = hold
    home.owner_retention_json.write_text(json.dumps(policy))
    for marker, _ in _owner_maintenance_slices(home, 2_000_000):
        storage = marker['storage_maintenance']
        receipt = storage['cursors'].get('gateway_terminal', {})
        assert not receipt.get('errors')
        if hold or (receipt.get('complete') and 'cache_tmp_trash' in storage['cursors']):
            break
    else:
        pytest.fail(f'归档与配额未到达预期阶段，待续通道 {storage["pending_kinds"]}')
    if hold:
        # 法律保留只推进无删除投影与配额观察，不能为满足旧游标形状调用封存写者。
        assert storage['retention_deletion_safe'] is False
        assert storage['deferred_reason'] == 'retention_not_safe'
        assert 'gateway_terminal' not in storage.get('cursors', {})
        assert 'quota_reconciliation' in storage
    else:
        assert {'gateway_terminal', 'cache_tmp_trash'} <= set(storage.get('cursors', {}))
        assert storage['unbound_kinds'] == []
        assert 'global_indexes' in storage['pending_kinds']
        assert storage['cursors']['global_indexes'] == {}
    assert (home.owner_home_dir / '.owner-quota-ledger.json').is_file()
    assert bool(list((paths.root / 'archive').glob('receipts-seg-*.jsonl'))) is not hold
    assert (paths.terminal / 'request-a.json').exists() is hold
    assert (paths.responses / 'request-a.json').exists() is hold
    assert archive.gateway_terminal_exists(paths, 'request-a.json')


# LLM: 配额首次扫描用显式有界预算推进，完成后仍核归档幂等和原周期不忙循环。
# 函数用途: 验证真实维护可收敛且下一周期不会重复发布同一终态副本。
def test_default_maintenance_archive_is_idempotent_without_busy_partial(tmp_path, isolated_owner_retention_projections):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import owner_maintenance_due
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    _settled(paths)

    def cycle(start):
        for state, now in _owner_maintenance_slices(home, start, quota_max_ms=1000, quota_max_entries=4096):
            if not state['maintenance_partial']:
                return state, now
        pytest.fail(f'留存及投影未收敛，留存待续 {state["retention_scan_partial"]}，'
                    f'存储待续 {state["storage_maintenance"]["pending_kinds"]}')

    state, first_completed_at = cycle(2_000_000)
    assert state['maintenance_partial'] is False
    assert state['storage_maintenance']['continuation_pending'] is False
    manifest_path = paths.root / 'archive' / 'receipts-manifest.json'
    assert json.loads(manifest_path.read_text())['segment_count'] == 1
    policy = json.loads(home.owner_retention_json.read_text())
    state, completed_at = cycle(first_completed_at + policy['maintenance_interval_seconds'])
    manifest = json.loads(manifest_path.read_text())
    assert manifest['segment_count'] == 1
    assert state['storage_maintenance']['partial'] is True
    assert state['maintenance_partial'] is False
    assert state['storage_maintenance']['cursors']['gateway_terminal']['archived_requests'] == 0
    assert state['storage_maintenance']['continuation_pending'] is False
    assert not owner_maintenance_due(home.owner_home_dir, now=completed_at + 1)


# 函数用途: 验证延期路径不调用新领域写者，且不伪报全部完成。
def test_storage_maintenance_defers_when_retention_policy_is_damaged(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import owner_quota
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import (
        run_owner_storage_maintenance_slice,
    )

    home = ensure_my_agent_home(tmp_path / 'home')
    monkeypatch.setattr(owner_quota, 'reconcile_owner_quota_slice', lambda *a, **kw: pytest.fail('unauthorized quota write'))
    monkeypatch.setattr(archive, 'seal_gateway_receipts_slice', lambda *a, **kw: pytest.fail('unauthorized receipt write'))
    policy = SimpleNamespace(load_errors=['bad'], applied=True, legal_hold=False)
    result = run_owner_storage_maintenance_slice(home, {}, policy, now=2_000_000)
    assert result['partial'] and result['unbound_kinds']
    assert result['continuation_pending'] is False and result['deletion_enabled'] is False
    assert not (home.owner_home_dir / '.owner-quota-ledger.json').exists()


def test_default_maintenance_small_quota_budget_reports_partial(
    tmp_path, monkeypatch, isolated_owner_retention_projections,
):
    from agent_py_agent.agent.user_space import owner_quota
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / 'home')
    reconcile = owner_quota.reconcile_owner_quota_slice
    scans = []

    def observe_quota(*args, **kwargs):
        report = reconcile(*args, **kwargs)
        scans.append(report['scanned_entries'])
        return report

    monkeypatch.setattr(owner_quota, 'reconcile_owner_quota_slice', observe_quota)
    # 续作先推进真实引用证明。必须在可删除的正规车道观察一次对账。
    scan_count = 0
    for state, _ in _owner_maintenance_slices(home, 2_000_000, quota_max_entries=1, quota_max_ms=1000):
        storage = state['storage_maintenance']
        if storage['retention_deletion_safe'] and 'cache_tmp_trash' in storage['cursors']:
            assert scans[scan_count:] == [1]
            break
        scan_count = len(scans)
    else:
        pytest.fail('真实留存证明续拍后仍未进入 cache_tmp_trash 配额通道')

    assert state['maintenance_partial'] is True
    assert storage['continuation_pending'] is True
    assert storage['cursors']['cache_tmp_trash']['complete'] is False
    assert 'cache_tmp_trash' in storage['pending_kinds']


def test_default_maintenance_small_quota_budget_reports_preservation_partial(
    tmp_path, isolated_owner_retention_projections,
):
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    _settled(paths)
    # 冷引用证明只走一条，保持真实删除门且不改变墙钟预算。
    config = SimpleNamespace(retention_scan_slice_entries=1)
    assert run_owner_retention_if_due(home, now=2_000_000, include_global_indexes=False,
        quota_max_entries=1, quota_max_ms=1000, config=config).ran
    state = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
    storage = state['storage_maintenance']
    assert state['retention_scan_partial'] is True and state['maintenance_partial'] is True
    assert storage['retention_deletion_safe'] is False and storage['continuation_pending'] is True
    receipt = storage['quota_reconciliation']
    assert receipt['complete'] is False and receipt['scanned_entries'] == 1
    assert not {'cache_tmp_trash', 'gateway_terminal'} & storage['cursors'].keys()
    assert (paths.terminal / 'request-a.json').is_file()
    assert (paths.responses / 'request-a.json').is_file()
    assert not (paths.root / 'archive' / 'receipts-manifest.json').exists()


def _write_oversized_chunk(chunk_path, target_bytes: int) -> int:
    line = b'{"kind":"progress","text":"' + b'x' * 2000 + b'"}\n'
    repeats = target_bytes // len(line) + 1
    with chunk_path.open('wb') as handle:
        handle.write(line * repeats)
    return chunk_path.stat().st_size


def test_gateway_receipt_archive_defers_oversized_chunk_and_seals_followers(tmp_path, monkeypatch, replayable_receipts):
    import os

    from agent_py_agent.agent.gateway_parts.io import read_json_file

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    settled = replayable_receipts(paths)
    large_payload, large_response, large_chunk = settled('oversize-first')
    chunk_bytes = _write_oversized_chunk(large_chunk, 100 * 1024 * 1024)
    assert chunk_bytes > 100 * 1024 * 1024
    followers = {f'tail-{idx:04d}': settled(f'tail-{idx:04d}') for idx in range(20)}

    def ordered_entries(folder):
        with os.scandir(folder) as stream:
            rows = sorted(stream, key=lambda entry: (entry.name != 'oversize-first.json', entry.name))
        yield from rows

    monkeypatch.setattr(archive, '_receipt_scan_entries', ordered_entries)
    try:
        report = _sealer()(paths, before=100, max_entries=128, max_ms=5000)
    finally:
        for it in archive._RECEIPT_SCANS.values():
            it.close()
        archive._RECEIPT_SCANS.clear()

    assert report['complete'] is True
    assert report['errors'] == []
    assert report['resume_after'] == ''
    assert report['sealed_requests'] == 20
    assert report['deferred_requests'] == [{
        'request_id': 'oversize-first',
        'entry': 'oversize-first.json',
        'path': 'requests/done/oversize-first.chunks.jsonl',
        'reason': 'source_exceeds_read_limit',
    }]
    assert (paths.terminal / 'oversize-first.json').exists()
    assert (paths.done / 'oversize-first.json').exists()
    assert (paths.responses / 'oversize-first.json').exists()
    assert large_chunk.stat().st_size == chunk_bytes
    assert read_json_file(paths.terminal / 'oversize-first.json') == large_payload
    assert read_json_file(paths.responses / 'oversize-first.json') == large_response
    for key, (payload, response, chunk) in followers.items():
        assert not (paths.terminal / f'{key}.json').exists()
        assert not chunk.exists()
        assert archive.gateway_terminal_exists(paths, f'{key}.json')
        assert read_json_file(paths.terminal / f'{key}.json') == payload
        assert read_json_file(paths.responses / f'{key}.json') == response

    # 对照：仅将超大流缩回 1 MiB 以内后，下一拍可干净封存该请求。
    large_chunk.write_bytes(b'{"event":"delta","text":"answer"}\n')
    followup = _sealer()(paths, before=100, max_entries=128, max_ms=1000)
    assert followup['complete'] is True
    assert followup['errors'] == []
    assert followup['deferred_requests'] == []
    assert followup['sealed_requests'] == 1
    assert not large_chunk.exists()
    assert read_json_file(paths.responses / 'oversize-first.json') == large_response


def test_gateway_receipt_archive_defers_oversized_bundle_but_pauses_on_small_byte_budget(tmp_path, monkeypatch, replayable_receipts):
    import os

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    settled = replayable_receipts(paths)
    settled('bundle-big')
    payload_chunk = b'{"x":"' + b'y' * (archive._RECEIPT_MAX_FILE_BYTES - 16) + b'"}\n'
    assert len(payload_chunk) <= archive._RECEIPT_MAX_FILE_BYTES
    paths.failed.mkdir(parents=True, exist_ok=True)
    for folder in (paths.done, paths.failed, paths.responses):
        (folder / 'bundle-big.chunks.jsonl').write_bytes(payload_chunk)
    (paths.failed / 'bundle-big.json').write_bytes(payload_chunk)
    settled('tail-0')

    def ordered_entries(folder):
        with os.scandir(folder) as stream:
            rows = sorted(stream, key=lambda entry: (entry.name != 'bundle-big.json', entry.name))
        yield from rows

    monkeypatch.setattr(archive, '_receipt_scan_entries', ordered_entries)
    try:
        report = _sealer()(paths, before=100, max_entries=16, max_ms=1000)
    finally:
        for it in archive._RECEIPT_SCANS.values():
            it.close()
        archive._RECEIPT_SCANS.clear()

    assert report['complete'] is True and report['errors'] == []
    assert report['sealed_requests'] == 1
    assert [item['request_id'] for item in report['deferred_requests']] == ['bundle-big']
    assert report['deferred_requests'][0]['reason'] == 'bundle_exceeds_segment_budget'
    assert (paths.terminal / 'bundle-big.json').exists()
    assert not (paths.terminal / 'tail-0.json').exists()

    # 小于单条正常记录的 slice max_bytes 属于预算耗尽，不应错当成 source deferral 跳过。
    small_paths = gateway_paths_from_root(tmp_path / 'gateway-small')
    _settled(small_paths, 'ordinary-small')
    paused = _sealer()(small_paths, before=100, max_entries=16, max_bytes=100, max_ms=1000)
    assert paused['complete'] is False
    assert paused['sealed_requests'] == 0
    assert paused['deferred_requests'] == []
    assert (small_paths.terminal / 'ordinary-small.json').exists()


@pytest.mark.parametrize('protection', ['young', 'settlement', 'processing', 'unknown'])
def test_gateway_receipt_archive_protects_oversized_unsettled_or_active(tmp_path, protection):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _, _, chunk = _settled(paths, completed_at=1000 if protection == 'young' else 1, pending=protection == 'settlement')
    _write_oversized_chunk(chunk, archive._RECEIPT_MAX_FILE_BYTES + 4096)
    if protection == 'processing':
        write_json_file_atomic(paths.processing / 'request-a.json', {'id': 'request-a', 'status': 'processing'})
    if protection == 'unknown':
        row = read_json_file(paths.terminal / 'request-a.json')
        row['execution_unknown'] = True
        write_json_file_atomic(paths.terminal / 'request-a.json', row)
    report = _sealer()(paths, before=100, max_entries=4, max_ms=1000)
    assert report['complete'] is True and report['errors'] == []
    assert report['sealed_requests'] == 0 and report['deferred_requests'] == []
    assert (paths.terminal / 'request-a.json').exists() and chunk.exists()


@pytest.mark.parametrize('fail_target', ['segment', 'manifest'])
def test_gateway_receipt_archive_publish_error_preserves_all_with_deferred_present(tmp_path, monkeypatch, fail_target):
    import os

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _, _, large_chunk = _settled(paths, 'oversize-first')
    _write_oversized_chunk(large_chunk, archive._RECEIPT_MAX_FILE_BYTES + 4096)
    for idx in range(5):
        _settled(paths, f'tail-{idx:02d}')

    def ordered_entries(folder):
        with os.scandir(folder) as stream:
            rows = sorted(stream, key=lambda entry: (entry.name != 'oversize-first.json', entry.name))
        yield from rows

    original_write = archive.write_bytes_atomic_beneath

    def fail_write(root, parts, data, **kwargs):
        if fail_target == 'segment' and parts[-1].startswith('receipts-seg-'):
            raise OSError('simulated segment publish error')
        if fail_target == 'manifest' and parts[-1] == 'receipts-manifest.json':
            raise OSError('simulated manifest publish error')
        return original_write(root, parts, data, **kwargs)

    monkeypatch.setattr(archive, '_receipt_scan_entries', ordered_entries)
    monkeypatch.setattr(archive, 'write_bytes_atomic_beneath', fail_write)
    try:
        report = _sealer()(paths, before=100, max_entries=32, max_ms=1000)
    finally:
        for it in archive._RECEIPT_SCANS.values():
            it.close()
        archive._RECEIPT_SCANS.clear()

    assert report['complete'] is False
    assert report['sealed_requests'] == 0
    assert report['resume_after'] == ''
    assert len(report['errors']) == 1 and report['errors'][0]['error_type'] == 'OSError'
    assert report['errors'][0]['side_effects_unknown'] is True
    assert (paths.terminal / 'oversize-first.json').exists() and large_chunk.exists()
    for idx in range(5):
        assert (paths.terminal / f'tail-{idx:02d}.json').exists()
        assert (paths.responses / f'tail-{idx:02d}.json').exists()


def test_owner_maintenance_advances_runtime_phases_past_deferred_oversized_receipt(tmp_path, monkeypatch):
    import os
    import time

    from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import (
        owner_maintenance_due,
        run_owner_retention_if_due,
    )
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    _, _, large_chunk = _settled(paths, 'oversize-first')
    chunk_size = _write_oversized_chunk(large_chunk, archive._RECEIPT_MAX_FILE_BYTES + 4096)
    followers = [f'tail-{idx:04d}' for idx in range(20)]
    for key in followers:
        _settled(paths, key)

    prepared = {'id': 'input-a', 'kind': 'ask', 'goal': 'bounded input',
                'metadata': {'client_input_digest': 'digest-input-a'}}
    input_row = inputs.GatewayInputReceipt('input-a', 'digest-input-a', 'input-a', 'consumed', prepared,
        inputs._prepared_payload_digest(prepared), 'input-a', updated_at=1)
    input_path = inputs.gateway_input_receipt_path(paths, 'input-a')
    write_json_file_atomic(input_path, input_row.to_dict())
    outbox_path = paths.root / 'client_outbox' / 'empty.json'
    write_json_file_atomic(outbox_path, {'schema_version': 'tui_active_input_outbox.v3', 'entries': {}, 'updated_at': 1})

    def ordered_entries(folder):
        with os.scandir(folder) as stream:
            rows = sorted(stream, key=lambda entry: (entry.name != 'oversize-first.json', entry.name))
        yield from rows

    monkeypatch.setattr(archive, '_receipt_scan_entries', ordered_entries)
    # 此处核对 owner 车道顺序与状态收口。真实 25 ms 吞吐另由千条回执用例覆盖。
    tick_clock = time.monotonic()
    monkeypatch.setattr(time, 'monotonic', lambda: tick_clock)
    state = {}
    # 同一绝对截止可能把定位提交与原件复核拆在两拍。每条各给两拍，
    # 另外保留超大件、两个运行时目录与最终结算的原有拍数。
    for tick in range(2 * len(followers) + 4):
        result = run_owner_retention_if_due(home, now=2_000_000 + tick, include_global_indexes=False,
                                            quota_max_entries=4096, quota_max_ms=1000)
        assert result.ran
        state = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
        if not state['maintenance_partial']:
            break

    assert state['maintenance_partial'] is False
    assert state['storage_maintenance']['errors'] == []
    assert state['storage_maintenance']['continuation_pending'] is False
    gt_cursor = state['storage_maintenance']['cursors']['gateway_terminal']
    assert gt_cursor['complete'] is True
    # 超大原件须重试，普通旧客户端的 JSON 已封存，流文件仍可按原路径读取。
    expected = [('oversize-first', 'source_exceeds_read_limit')]
    expected.extend((key, 'chunk_reader_drain_unconfirmed') for key in followers)
    assert [(item['request_id'], item['reason']) for item in gt_cursor['deferred_requests']] == expected
    assert all((paths.done / f'{key}.chunks.jsonl').is_file() for key in followers)
    assert not owner_maintenance_due(home.owner_home_dir, now=2_000_100)
    assert (paths.terminal / 'oversize-first.json').exists() and large_chunk.stat().st_size == chunk_size
    assert all(not (paths.terminal / f'{key}.json').exists() for key in followers)
    assert all(archive.gateway_terminal_exists(paths, f'{key}.json') for key in followers)
    assert not input_path.exists() and (paths.root / 'archive/input_receipts/197001/input-a.json').is_file()
    assert not outbox_path.exists() and (paths.root / 'archive/client_outbox/197001/empty.json').is_file()


def test_owner_maintenance_fatal_publish_error_still_blocks_runtime_phases(
    tmp_path, monkeypatch, isolated_owner_retention_projections,
):
    from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    _settled(paths, 'ordinary-a')
    prepared = {'id': 'input-a', 'kind': 'ask', 'goal': 'bounded input',
                'metadata': {'client_input_digest': 'digest-input-a'}}
    input_row = inputs.GatewayInputReceipt('input-a', 'digest-input-a', 'input-a', 'consumed', prepared,
        inputs._prepared_payload_digest(prepared), 'input-a', updated_at=1)
    input_path = inputs.gateway_input_receipt_path(paths, 'input-a')
    write_json_file_atomic(input_path, input_row.to_dict())
    outbox_path = paths.root / 'client_outbox' / 'empty.json'
    write_json_file_atomic(outbox_path, {'schema_version': 'tui_active_input_outbox.v3', 'entries': {}, 'updated_at': 1})

    publish_attempts = 0

    def fail_publish(*args, **kwargs):
        nonlocal publish_attempts
        publish_attempts += 1
        raise OSError('publish fail')

    monkeypatch.setattr(archive, '_publish_receipt_segment', fail_publish)
    for state, _ in _owner_maintenance_slices(home, 2_000_000, quota_max_entries=4096, quota_max_ms=1000):
        assert input_path.exists() and outbox_path.exists()
        if publish_attempts:
            break
    else:
        pytest.fail('保留证明续拍后仍未到达归档发布口')
    assert publish_attempts == 1
    gt_cursor = state['storage_maintenance']['cursors']['gateway_terminal']
    assert gt_cursor['complete'] is False
    assert gt_cursor['errors'] and gt_cursor['errors'][0]['error_type'] == 'OSError'
    assert 'runtime_directory' not in gt_cursor
    assert state['maintenance_partial'] is True
    assert (paths.terminal / 'ordinary-a.json').exists()
    assert input_path.exists() and outbox_path.exists()


def test_legacy_flat_receipt_rebuild_resumes_within_large_record(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths, output='original answer ' * 500)
    assert _sealer()(paths, before=100, max_ms=1000)['sealed_requests'] == 1
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    segment = index.parent / 'receipts-seg-000000000001.jsonl'
    raw = archive.lookup_sealed_receipt(paths, 'responses/request-a.json')
    frozen = segment.read_bytes()
    index.unlink()
    read_offsets = []
    read = archive._append_rebuilt_segment

    def observe_reads(connection, *args, **kwargs):
        assert not connection.in_transaction
        stage = connection.execute('PRAGMA database_list').fetchone()[2]
        with closing(sqlite3.connect(stage, timeout=0)) as contender:
            contender.execute('BEGIN IMMEDIATE')
            contender.rollback()
        read_offsets.append(kwargs['offset'])
        return read(connection, *args, **kwargs)

    monkeypatch.setattr(archive, '_append_rebuilt_segment', observe_reads)
    for _ in range(128):
        try:
            _sealer()(paths, before=100, max_entries=1, max_bytes=1024, max_ms=1000, rebuild_only=True)
            break
        except archive.GatewayArchiveCoveragePending as pending:
            assert not index.exists()
            assert 0 < pending.consumed_bytes <= 1024
    else:
        pytest.fail('legacy locator rebuild did not finish')
    assert len(read_offsets) > 3 and read_offsets == sorted(set(read_offsets))
    assert archive.lookup_sealed_receipt(paths, 'responses/request-a.json') == raw
    assert segment.read_bytes() == frozen


@pytest.mark.parametrize('sealed,protection', [
    (False, ''), (True, ''),
    (False, 'delivery_pending'),
    (False, 'other_owner'), (True, 'other_owner'),
    (False, 'active_input'), (True, 'active_input'),
])
def test_closed_work_pending_ref_uses_original_receipt_protections(tmp_path, sealed, protection):
    import time

    from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
    from agent_py_agent.agent.gateway_parts.owner_retention import lookup_sealed_receipt
    from agent_py_agent.tests.test_r8_input_turn_retention import _case, _sweep

    paths, receipt, ref = _case(tmp_path, terminal=False)
    key = receipt.target_turn_id
    canonical = paths.terminal / (key + '.json')
    row, response, _ = _settled(
        paths, key, status='work_pending', completed_at=time.time() - 10 * 86400,
        owner_id='local/another' if protection == 'other_owner' else None,
    )
    if protection == 'delivery_pending':
        row['delivery_pending'] = True
        write_json_file_atomic(canonical, row)
    if protection == 'active_input':
        write_json_file_atomic(paths.processing / (receipt.request_id + '.json'), {'id': receipt.request_id})
    original = canonical.read_bytes()
    if sealed:
        report = _sealer()(paths, before=time.time() - 7 * 86400, max_ms=1000)
        assert report['sealed_requests'] == 1 and not canonical.exists()
        assert lookup_sealed_receipt(paths, canonical.relative_to(paths.root).as_posix()) == original
    _sweep(paths)
    assert ref.exists() == bool(protection)
    assert ref.with_name(ref.name + '.lock').exists() == bool(protection)
    assert read_gateway_input_receipt(paths, receipt.request_id) == receipt
    assert response['status'] == 'work_pending' and response['ok'] is False


def test_input_reconcile_expired_after_settle_keeps_version_pending(tmp_path, monkeypatch):
    import time

    from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
    from agent_py_agent.tests.test_pp1118_w2_receipt_diagnostics import _valid_receipt_dict

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    key = 'input-budget-proof'
    receipt = delivery.gateway_input_receipt_path(paths, key)
    write_json_file_atomic(receipt, _valid_receipt_dict(key))
    canonical_bytes = receipt.read_bytes()
    recovery = RecoveryPendingIndex(paths.root)
    recovery.refresh('receipt', receipt.parent)
    pending = recovery.page('receipt')
    assert [request_id for request_id, _ in pending] == [key]
    actual_settle = delivery._reconcile_receipt_path
    now = time.monotonic()

    def settle_then_expire(*args, **kwargs):
        nonlocal now
        result = actual_settle(*args, **kwargs)
        now += 0.027
        return result

    with monkeypatch.context() as scope:
        # 仅在源处理后推进时间，批尾原子写和下一片确认使用各自新的截止点。
        scope.setattr(time, 'monotonic', lambda: now)
        with monkeypatch.context() as first_slice:
            first_slice.setattr(delivery, '_reconcile_receipt_path', settle_then_expire)
            report = delivery.reconcile_gateway_input_receipts(paths, object(), deadline=now + 0.025)
        assert report['checked'] == report['consumed'] == report['pending_ack'] == 1
        assert report['yielded'] and report['deferred_busy'] == report['errors'] == 0
        assert recovery.page('receipt') == pending
        assert receipt.read_bytes() == canonical_bytes
        cursor = paths.root / 'input_receipts' / 'state' / 'reconcile_cursor.json'
        assert json.loads(cursor.read_bytes())['last_name'] == f'{key}.json'
        resumed = delivery.reconcile_gateway_input_receipts(paths, object(), deadline=now + 0.025)
    assert resumed['checked'] == 1 and resumed['pending_ack'] == 0 and recovery.page('receipt') == ()
    assert receipt.read_bytes() == canonical_bytes
