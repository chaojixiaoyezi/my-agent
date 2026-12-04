"""B2 compact：冷转安全前缀合同不变而覆盖判定一次批量求交；head检查点按持久地址寻址；提交批量查覆盖。"""

from __future__ import annotations

import hashlib
import json
from functools import partial
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import (
    compact_checkpoint_scan,
    history_projection,
    message_scan,
    message_selection,
    store_io,
)
from agent_py_agent.agent.conversation.compact import load_conversation_compact_source
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex
from agent_py_agent.agent.conversation.transcript_coverage_proof import (
    PROOF_NAME,
    seal_coverage_proof,
)
from agent_py_agent.tests.test_cat3_transcript_safe_prefix_rotation import _append_rows, _commit
from agent_py_agent.tests.test_compact_scoped_checkpoint import compact_case as _compact_case

compact_case = _compact_case


def _packed_proof(case):
    return store_io.read_packed(
        case.root / 'compact', ('evidence', case.thread_id, PROOF_NAME),
        max_bytes=message_scan.TRANSCRIPT_MAX_SEGMENT_BYTES,
    )


def _replace_packed_proof(case, raw=None):
    # 故障注入只改确切段行。同步段摘要，让证明本身的验证负责拒绝错误偏移。
    root = case.root / 'compact'
    path = f'evidence/{case.thread_id}/{PROOF_NAME}'
    with store_io._database(root, write=True) as db:
        volume, old_sha, _ = store_io._head(db, path)
        if raw is None:
            store_io._drop_version(db, root, path, old_sha)
            return
        alias = store_io._attach(db, root, volume)
        digest = hashlib.sha256(raw).hexdigest()
        assert db.execute(
            f'UPDATE {alias}.records SET raw=?, sha256=?, size=? WHERE original_relpath=? AND sha256=? AND span IS NULL',
            (raw, digest, len(raw), path, old_sha),
        ).rowcount == 1
        db.execute('UPDATE items SET sha=?, size=? WHERE path=? AND sha=?', (digest, len(raw), path, old_sha))
        db.execute('UPDATE heads SET sha=? WHERE path=? AND sha=?', (digest, path, old_sha))


@pytest.fixture
def rotations(monkeypatch):
    """只旁观真实轮转，并统计轮转期间覆盖索引的逐键/批量查询次数。"""
    results, active = [], [False]
    counts = {'get': 0, 'get_many': 0, 'get_many_keys': 0}
    original = message_scan.rotate_committed_transcript
    real_get, real_get_many = ImmutableJsonIndex.get, ImmutableJsonIndex.get_many

    def observe(*args, **kwargs):
        active[0] = True
        try:
            result = original(*args, **kwargs)
        finally:
            active[0] = False
        results.append(result)
        return result

    def get(self, *args, **kwargs):
        counts['get'] += active[0]
        return real_get(self, *args, **kwargs)

    def get_many(self, reference, keys, **kwargs):
        keys = tuple(keys)
        counts['get_many'] += active[0]
        counts['get_many_keys'] += len(keys) if active[0] else 0
        return real_get_many(self, reference, keys, **kwargs)

    monkeypatch.setattr(message_scan, 'rotate_committed_transcript', observe)
    monkeypatch.setattr(ImmutableJsonIndex, 'get', get)
    monkeypatch.setattr(ImmutableJsonIndex, 'get_many', get_many)
    return results, counts


def test_uncovered_task_row_still_pins_its_suffix(compact_case, rotations):
    case = compact_case
    results, _counts = rotations
    case.store.tasks.bind({'thread_id': case.thread_id, 'task_id': 'long-task', 'status': 'active'})
    rows = _append_rows(case, 136, metadata_by_row={128: {'task_id': 'long-task'}})
    thread = _commit(case, rows, omitted=(128,))
    assert results[-1] == {
        'rotated_rows': 128, 'blocked': {'reason_code': 'task_pin', 'position': 128, 'task_id': 'long-task'},
    }
    assert thread.metadata['compact_transcript_maintenance']['status'] == 'blocked'


def test_rotation_decides_coverage_with_one_batched_lookup(compact_case, rotations):
    case = compact_case
    results, counts = rotations
    rows = _append_rows(case, 400)
    _commit(case, rows)
    assert results[-1] == {'rotated_rows': 398, 'blocked': None}
    # 256条近期窗口外的覆盖行不再逐行根到叶查询：一次共享前缀批量查询覆盖全部窗口外候选。
    assert counts['get'] == 0
    assert counts['get_many'] == 1 and counts['get_many_keys'] == 399 - 256


# 函数用途: 以Gateway选择器加载一次thread范围Compact来源，统计选择器调用、批量覆盖键、节点读取及热前缀hash字节。
def _measure_load(case, monkeypatch):
    counts = {'selector': 0, 'keys': 0, 'nodes': 0, 'prefix_bytes': 0, 'ledger_scans': 0}
    real_load, real_get_many = ImmutableJsonIndex._load, ImmutableJsonIndex.get_many
    real_prefix, real_scan = message_selection._prefix_hasher, compact_checkpoint_scan._scan_index

    def ledger_scan(*args, **kwargs):
        counts['ledger_scans'] += 1
        return real_scan(*args, **kwargs)

    def node_load(self, *args, **kwargs):
        counts['nodes'] += 1
        return real_load(self, *args, **kwargs)

    def get_many(self, reference, keys, **kwargs):
        keys = tuple(keys)
        counts['keys'] += len(keys)
        return real_get_many(self, reference, keys, **kwargs)

    def prefix_hasher(handle, through):
        counts['prefix_bytes'] += through
        return real_prefix(handle, through)

    def selector_factory(_positions):
        inner = partial(history_projection.history_row_selected, current_request_id='current')

        def predicate(row):
            counts['selector'] += 1
            return inner(row)
        return predicate

    with monkeypatch.context() as patch:
        patch.setattr(ImmutableJsonIndex, '_load', node_load)
        patch.setattr(ImmutableJsonIndex, 'get_many', get_many)
        patch.setattr(message_selection, '_prefix_hasher', prefix_hasher)
        patch.setattr(compact_checkpoint_scan, '_scan_index', ledger_scan)
        thread = case.store.threads.require(case.thread_id)
        source = load_conversation_compact_source(case.agent, case.store, thread, exclude_request_id='current',
                                                  scope=THREAD_COMPACT_SCOPE, selector_factory=selector_factory)
    return counts, tuple(source.messages.addresses)


def test_pinned_thread_load_and_commit_skip_ledger_rescans_and_per_row_lookups(compact_case, monkeypatch):
    case = compact_case
    case.agent.conversation_store = case.store
    case.agent.backend.max_tokens = 128
    case.agent.prompts = SimpleNamespace(build=lambda prompt, *_a, **_k: prompt)
    case.agent.config = SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False)
    case.store.tasks.bind({'thread_id': case.thread_id, 'task_id': 'long-task', 'status': 'active'})
    per_generation, measured, commit_gets = 24, {}, []
    path = case.store.storage.message_path(case.thread_id)
    rows = []
    real_get = ImmutableJsonIndex.get
    for generation in range(1, 13):
        metadata = {0: {'task_id': 'long-task'}} if generation == 1 else {}
        rows = [*rows, *_append_rows(case, per_generation, metadata_by_row=metadata)]
        gets = [0]

        def counted_get(self, *args, gets=gets, **kwargs):
            gets[0] += 1
            return real_get(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(ImmutableJsonIndex, 'get', counted_get)
            thread = _commit(case, rows)
        commit_gets.append(gets[0])
        if generation in (3, 12):
            measured[generation] = _measure_load(case, monkeypatch)
    assert _packed_proof(case)
    _replace_packed_proof(case)
    measured['no_proof'] = _measure_load(case, monkeypatch)
    print('B2_COMPACT_LOAD_MEASUREMENT', measured, 'commit_gets', commit_gets)
    # 活动任务pin仍按原合同冻结其后缀（不冷转）。
    assert thread.metadata['compact_transcript_maintenance']['error_type'] == 'task_pin'
    hot_rows = path.read_bytes().count(b'\n')
    assert hot_rows == 12 * per_generation
    (small, small_rows), (large, large_rows) = measured[3], measured[12]
    full, full_rows = measured['no_proof']
    # 覆盖证明只省工作不改结果：与删除证明后的完整选择逐地址相同。
    assert len(large_rows) == 1 and large_rows == full_rows
    # 选择器、覆盖批量键只随未覆盖行与新尾增长，不随被pin冻结的已覆盖热历史增长；无证明时回到逐行全量。
    assert large['selector'] <= per_generation and large['keys'] <= per_generation, measured
    assert full['selector'] == hot_rows, measured
    # head检查点按提交时以同一校验器发表的持久地址寻址，加载不再全量重扫并重核热账本。
    assert small['ledger_scans'] == large['ledger_scans'] == 0, measured
    # 提交路径对本代来源ID批量查询覆盖索引，逐键查询次数不随每代行数或热区增长。
    assert max(commit_gets) < per_generation // 2, commit_gets


def test_ledger_archive_highwater_is_monotonic_when_only_active_rows_are_refreshed(compact_case, monkeypatch):
    import json

    from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints

    case = compact_case
    monkeypatch.setattr(checkpoints, '_ACTIVE_CHECKPOINT_HIGH_WATER_COUNT', 4)
    monkeypatch.setattr(checkpoints, 'MAX_ACTIVE_COMPACT_CHECKPOINTS', 2)
    root = case.agent.home_paths.owner_compact_dir
    meta_path = root / 'conversations' / f'{case.thread_id}.meta.json'
    rows, floors = [], []
    for _generation in range(10):
        rows = [*rows, *_append_rows(case, 2)]
        _commit(case, rows)
        archived = [int(item.name.split('-')[2]) for item in (root / 'archive' / case.thread_id).glob('gen-*.jsonl')]
        floor = json.loads(meta_path.read_text())['archived_up_to_generation']
        # 冷段文件是归档事实；元数据水位须等于已封存的最高代次，只刷新活动文件时不得回落为0。
        assert floor == max(archived, default=0), (floors, floor, archived)
        floors.append(floor)
    assert floors == sorted(floors) and floors[-1] > 0


def test_batched_coverage_lookup_honours_an_interrupt_during_the_batch(compact_case, monkeypatch):
    case = compact_case
    case.agent.conversation_store = case.store
    case.agent.backend.max_tokens = 128
    case.agent.prompts = SimpleNamespace(build=lambda prompt, *_a, **_k: prompt)
    case.agent.config = SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False)
    case.store.tasks.bind({'thread_id': case.thread_id, 'task_id': 'long-task', 'status': 'active'})
    # 首行活动任务pin冻结冷转，400条已覆盖行留热，近期窗口外的覆盖判定只能走批量索引下降。
    _commit(case, _append_rows(case, 400, metadata_by_row={0: {'task_id': 'long-task'}}))
    interrupted, loads_after_interrupt = [False], [0]
    real_get_many, real_load = ImmutableJsonIndex.get_many, ImmutableJsonIndex._load

    def get_many(self, reference, keys, **kwargs):
        interrupted[0] = True
        return real_get_many(self, reference, keys, **kwargs)

    def node_load(self, *args, **kwargs):
        loads_after_interrupt[0] += interrupted[0]
        return real_load(self, *args, **kwargs)

    monkeypatch.setattr(ImmutableJsonIndex, 'get_many', get_many)
    monkeypatch.setattr(ImmutableJsonIndex, '_load', node_load)
    thread = case.store.threads.require(case.thread_id)
    with pytest.raises(InterruptedError):
        load_conversation_compact_source(case.agent, case.store, thread, exclude_request_id='current',
                                         scope=THREAD_COMPACT_SCOPE, interrupt_check=lambda: interrupted[0])
    # 中断在批量下降读第一个节点前生效，不把窗口外候选全部查完。
    assert interrupted[0] and loads_after_interrupt[0] == 0


def test_coverage_proof_is_ignored_when_a_proven_row_changes_in_place(compact_case, monkeypatch):
    case = compact_case
    case.agent.conversation_store = case.store
    case.agent.backend.max_tokens = 128
    case.agent.prompts = SimpleNamespace(build=lambda prompt, *_a, **_k: prompt)
    case.agent.config = SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False)
    case.store.tasks.bind({'thread_id': case.thread_id, 'task_id': 'long-task', 'status': 'active'})
    rows = _append_rows(case, 40, metadata_by_row={0: {'task_id': 'long-task'}})
    _commit(case, rows)
    path = case.store.storage.message_path(case.thread_id)
    proven, _ = _measure_load(case, monkeypatch)
    lines = path.read_bytes().splitlines(keepends=True)
    content = json.loads(lines[5])['content']
    for encoded in (json.dumps(content, ensure_ascii=False).encode(), json.dumps(content).encode()):
        if encoded in lines[5]:
            # 同长度原位改写一条已证覆盖行：文件身份不变，但逐行摘要链不再相符。
            lines[5] = lines[5].replace(encoded, json.dumps('x' * (len(encoded) - 2)).encode())
            break
    with path.open('r+b') as handle:
        handle.write(b''.join(lines))
    changed, selected = _measure_load(case, monkeypatch)
    assert proven['selector'] == 1
    assert changed['selector'] == 40 and len(selected) == 1


def test_parseable_coverage_proof_corruption_falls_back_to_ordered_full_selection(compact_case, monkeypatch):
    case = compact_case
    case.agent.conversation_store = case.store
    case.agent.backend.max_tokens = 128
    case.agent.prompts = SimpleNamespace(build=lambda prompt, *_a, **_k: prompt)
    case.agent.config = SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False)
    case.store.tasks.bind({'thread_id': case.thread_id, 'task_id': 'long-task', 'status': 'active'})
    rows = _append_rows(case, 40, metadata_by_row={0: {'task_id': 'long-task'}})
    _commit(case, rows, omitted=(20,))
    intact = json.loads(_packed_proof(case))
    offset = intact['uncovered'][0]
    lines = case.store.storage.message_path(case.thread_id).read_bytes().splitlines(keepends=True)
    starts = [sum(len(line) for line in lines[:number]) for number in range(len(lines))]
    following = starts[starts.index(offset) + 1]
    healthy = _measure_load(case, monkeypatch)

    # 函数用途: 写入一份可解析的损坏证明；reseal为真时模拟封印自洽但偏移越界的写方缺陷。
    def corrupted(uncovered, reseal):
        proof = dict(intact, uncovered=uncovered)
        if reseal:
            body = {key: value for key, value in proof.items() if key != 'seal'}
            proof['seal'] = seal_coverage_proof(body)
        raw = (json.dumps(proof, sort_keys=True, separators=(',', ':')) + '\n').encode()
        _replace_packed_proof(case, raw)
        assert _packed_proof(case) == raw
        return _measure_load(case, monkeypatch)

    # 单比特翻转（不再是行起点）、改指另一合法行起点、封印自洽但指向非行起点：三者都须整份作废。
    variants = {'bit_flip': corrupted([offset ^ 1], False), 'other_row': corrupted([following], False),
                'resealed_misaligned': corrupted([offset ^ 1], True)}
    _replace_packed_proof(case)
    absent = _measure_load(case, monkeypatch)
    assert healthy[1] == absent[1] and len(absent[1]) == 2
    assert healthy[0]['selector'] == 2 and absent[0]['selector'] == 40
    for name, (counts, selected) in variants.items():
        assert selected == absent[1], name
        assert counts['selector'] == absent[0]['selector'], name


def test_commit_extends_the_previous_coverage_proof_with_new_rows_only(compact_case, monkeypatch):
    from agent_py_agent.agent.conversation import compact_summary_view, transcript_coverage_proof
    from agent_py_agent.agent.conversation.message_selection import message_position_index

    case = compact_case
    case.agent.conversation_store = case.store
    case.agent.backend.max_tokens = 128
    case.agent.prompts = SimpleNamespace(build=lambda prompt, *_a, **_k: prompt)
    case.agent.config = SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False)
    case.store.tasks.bind({'thread_id': case.thread_id, 'task_id': 'long-task', 'status': 'active'})
    per_generation, examined, rows, active = 24, [], [], [False]
    real_publish = transcript_coverage_proof.publish_coverage_proof
    real_subset = compact_summary_view._IndexedMessageCoverage.covered_subset

    def publish(*args, **kwargs):
        active[0] = True
        try:
            return real_publish(*args, **kwargs)
        finally:
            active[0] = False

    def covered_subset(self, candidates, **kwargs):
        candidates = tuple(candidates)
        examined[-1] += len(candidates) if active[0] else 0
        return real_subset(self, candidates, **kwargs)

    monkeypatch.setattr(transcript_coverage_proof, 'publish_coverage_proof', publish)
    monkeypatch.setattr(compact_summary_view._IndexedMessageCoverage, 'covered_subset', covered_subset)
    for generation in range(1, 9):
        metadata = {0: {'task_id': 'long-task'}} if generation == 1 else {}
        rows = [*rows, *_append_rows(case, per_generation, metadata_by_row=metadata)]
        if generation == 7:
            # 可解析的单比特损坏：写方续接前同样完整校验，拒绝后对全部热行完整复核。
            damaged = json.loads(_packed_proof(case))
            damaged['uncovered'] = [damaged['uncovered'][0] ^ 1, *damaged['uncovered'][1:]]
            _replace_packed_proof(case, (json.dumps(damaged, sort_keys=True, separators=(',', ':')) + '\n').encode())
        examined.append(0)
        thread = _commit(case, rows, omitted=(5,))
    assert thread.metadata['compact_transcript_maintenance']['error_type'] == 'task_pin'
    proof = json.loads(_packed_proof(case))
    index = message_position_index(case.store.storage.message_path(case.thread_id), proof['through'])
    source = load_conversation_compact_source(case.agent, case.store, thread, exclude_request_id='current',
                                              scope=THREAD_COMPACT_SCOPE)
    coverage = source.compact_context.view.source_message_ids
    # 续接得到的未覆盖分类与逐行精确 `in` 判定完全一致（被省略的第5行始终在列）。
    expected = [entry.address.offset for entry in index.entries
                if not entry.is_display and entry.message_id not in coverage]
    assert proof['uncovered'] == expected and len(expected) == 1
    # 稳态每次提交只复核新行与先前未覆盖行，不随被pin冻结的热历史增长；坏证明之后那一次完整复核。
    assert max(examined[:6] + examined[7:]) <= per_generation + 1, examined
    assert examined[6] > 6 * per_generation, examined
