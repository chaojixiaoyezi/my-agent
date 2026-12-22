# 同一 owner 的全部会话（TUI 多窗口、飞书群里的多个话题、子代理）共写一个 Compact 段库。段库用回滚日志，提交时独占
#   索引直到落盘，读者只能忙等。这里约束压缩写入和会话加载碰这把锁的次数；一律数真实文件或真实连接，不断言耗时。
# 模块用途: 回归 compact_load 在同 owner 并发压缩下的等待，并用不经产品选择器的逐行重放核对模型历史逐字节不变。
from __future__ import annotations

import json
import os
import random
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation import compact as compact_module
from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints
from agent_py_agent.agent.conversation import store_io, transcript_generation
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_index_lifecycle import index_transaction
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.history_projection import history_row_selected
from agent_py_agent.agent.conversation.immutable_node_store import ImmutableNodeStore
from agent_py_agent.agent.conversation.message_replay import message_rows_iterator
from agent_py_agent.agent.conversation.models import ConversationCompactCommit, MessageLogEntry
from agent_py_agent.agent.conversation.native_history import (
    iter_provider_history_messages_from_rows,
)
from agent_py_agent.tests.test_compact_load_incremental_cache_perf import (
    _LAYOUTS,
    _append_rows,
    _append_turn,
    _commit_generation,
    _gateway_load,
    _row,
    _signature,
    _uncached_load,
    open_case,
)


@pytest.fixture(params=_LAYOUTS)
def windows(request, tmp_path, monkeypatch):
    """在同一 owner（飞书群或本机 TUI）下按名字开会话；文件写完即视为稳定，不靠等待跨过 2 秒窗口。"""
    monkeypatch.setattr(cache_freshness, 'CACHE_TRUST_AGE_SECONDS', 0.0)
    compact_module.clear_compact_load_cache()

    def opened(name, *, generations=0, rows=0, tail=6):
        case = open_case(tmp_path / 'home', request.param)
        case.thread_id = case.store.threads.get_or_create({
            'canonical_user_id': 'window-user', 'owner_id': case.owner_id, 'owner_home': str(case.owner_home),
            'channel': 'chat', 'channel_conversation_id': name, 'channel_user_id': 'window-user',
        }).thread_id
        rng = random.Random(name)
        for generation in range(generations):
            label = f'{name}-g{generation}'
            _commit_generation(case, _append_rows(
                case, [_row(case.thread_id, label, index, rng) for index in range(rows)]), 200)
        _append_rows(case, [_row(case.thread_id, f'{name}-tail', index, rng) for index in range(tail)])
        return case

    return opened


def _index(case):
    return case.compact_root / 'segments' / 'index.sqlite3'


@contextmanager
def _another_window_is_committing(case):
    """段库此刻的状态与别的会话提交落盘期间相同：索引被独占，读者只能等。"""
    with closing(sqlite3.connect(_index(case), isolation_level=None)) as writer:
        writer.execute('BEGIN EXCLUSIVE')
        yield writer


def _copy_in_place(source, target):
    """用 SQLite 自带的备份接口把一份库就地盖到另一份上：目标文件不换，只换内容。"""
    with closing(sqlite3.connect(source)) as reader, closing(sqlite3.connect(target)) as writer:
        reader.backup(writer)


def _index_commits(case):
    """SQLite 文件头的变更计数：回滚日志模式下每个改动了数据的提交恰好加一。"""
    with _index(case).open('rb') as handle:
        return int.from_bytes(handle.read(28)[24:28], 'big')


# 40 行全在 256 行近期窗口内；300 行的窗口外覆盖只能查段库里的封印索引。
@pytest.mark.parametrize('covered', [40, 300])
def test_append_turn_needs_no_segment_store_while_another_window_compacts(windows, covered):
    mine, other = windows('mine', generations=2, rows=covered // 2), windows('other', generations=1, rows=4)
    assert _gateway_load(mine, 'req-first').timing['compact_cache_mode'] == 'fill'
    _commit_generation(other, _append_rows(
        other, [_row(other.thread_id, 'other-next', index, random.Random(1)) for index in range(4)]), 200)
    request_id = _append_turn(mine, 'next', assistant=True)
    with _another_window_is_committing(other):
        loaded = _gateway_load(mine, request_id)
    assert loaded.timing['compact_cache_mode'] == 'delta'
    assert _signature(loaded.result) == _signature(_uncached_load(mine, request_id, base_reader=True).result)


def test_replaced_segment_store_still_drops_the_verified_load(windows):
    mine = windows('mine', generations=2, rows=20)
    assert _gateway_load(mine, 'req-first').timing['compact_cache_mode'] == 'fill'
    assert _gateway_load(mine, 'req-first').timing['compact_cache_mode'] == 'hit'
    restored = _index(mine).with_name('restored')
    restored.write_bytes(_index(mine).read_bytes())
    restored.replace(_index(mine))
    assert _gateway_load(mine, 'req-first').timing['compact_cache_mode'] == 'fill'
    # 手工删掉段卷：不拿内存里的旧结果顶替，仍由原读取路径判定（派生压缩头重置，回到完整原文）。
    next(_index(mine).parent.glob('*.cepack')).unlink()
    healed = _gateway_load(mine, 'req-first')
    assert healed.timing['compact_cache_mode'] == 'fill'
    assert not mine.store.threads.require(mine.thread_id).compact_checkpoint_id
    assert len(healed.result[1]) == 46


def test_index_restored_in_place_drops_the_verified_load(windows, tmp_path):
    mine = windows('mine', generations=1, rows=20, tail=0)
    _copy_in_place(_index(mine), tmp_path / 'earlier.sqlite3')
    _commit_generation(mine, _append_rows(
        mine, [_row(mine.thread_id, 'second', index, random.Random(5)) for index in range(20)]), 200)
    _append_rows(mine, [_row(mine.thread_id, 'tail', index, random.Random(6)) for index in range(6)])
    loaded = [_gateway_load(mine, 'req-first') for _ in range(2)]
    assert [(item.timing['compact_cache_mode'], len(item.result[1])) for item in loaded] == [('fill', 6), ('hit', 6)]
    inode = _index(mine).stat().st_ino
    _copy_in_place(tmp_path / 'earlier.sqlite3', _index(mine))
    assert _index(mine).stat().st_ino == inode
    # 第二代的证据已随恢复消失：不拿内存里的旧结果顶替，由原读取路径重置压缩头，读回完整原文。
    healed = _gateway_load(mine, 'req-first')
    assert (healed.timing['compact_cache_mode'], len(healed.result[1])) == ('fill', 46)
    assert not mine.store.threads.require(mine.thread_id).compact_checkpoint_id


def test_only_this_process_can_change_the_index_without_dropping_the_verified_load(windows):
    mine = windows('mine', generations=2, rows=20)
    index = _index(mine)

    def mode():
        return _gateway_load(mine, 'req-first').timing['compact_cache_mode']

    assert [mode(), mode()] == ['fill', 'hit']
    with transcript_generation.own_transaction(index):
        os.utime(index, ns=(1, 1))  # 提交先改文件、最后才放锁；此刻文件已变、还没登记
        assert mode() == 'hit'
        with transcript_generation.own_transaction(index):  # 锁已交给下一个写者，上一个还没来得及登记
            os.utime(index, ns=(2, 2))
            assert mode() == 'hit'
    assert mode() == 'hit'
    os.utime(index, ns=(3, 3))  # 同样的变化，但不是本进程的写事务做的
    assert [mode(), mode()] == ['fill', 'hit']


def test_first_load_reads_only_what_the_sealed_head_does_not_carry(windows, monkeypatch):
    case = windows('mine', generations=3, rows=20)
    opened, real = [], store_io._database

    @contextmanager
    def counted(root, name=store_io._INDEX, **options):
        opened.append(name)
        with real(root, name, **options) as db:
            yield db

    monkeypatch.setattr(store_io, '_database', counted)
    monkeypatch.setattr(checkpoints, '_database', counted)
    loaded = _gateway_load(case, 'req-first')
    assert loaded.timing['compact_cache_mode'] == 'fill'
    # 只剩两次：选中检查点的操作证据，和热文件的覆盖证明。覆盖 ID 全在封印窗口里，头部就是最新一代，都不必再查。
    assert opened.count(store_io._INDEX) == 2, opened
    assert _signature(loaded.result) == _signature(_uncached_load(case, 'req-first', base_reader=True).result)


@pytest.mark.parametrize('sealed', [True, False], ids=['sealed_copy', 'other_copy'])
def test_first_load_does_not_queue_for_bytes_the_thread_head_already_holds(windows, monkeypatch, sealed):
    case = windows('mine', generations=2, rows=20)
    expected = _signature(_uncached_load(case, 'req-first', base_reader=True).result)
    if not sealed:
        case.store.threads.update_atomic(case.thread_id, lambda row: replace(row, compact_operation_evidence={'summary': '别的内容'}))
    real, timeouts = checkpoints.read_evidence, []

    def reader(*args, timeout=5.0, **options):
        timeouts.append(timeout)
        if timeout:
            writer.execute('ROLLBACK')  # 排队的读取等到了那次提交结束
        return real(*args, timeout=timeout, **options)

    monkeypatch.setattr(checkpoints, 'read_evidence', reader)
    with _another_window_is_committing(case) as writer:
        loaded = _gateway_load(case, 'req-first')
    assert loaded.timing['compact_cache_mode'] == 'fill'
    # 线程头里的载荷与封印摘要相同才顶替；不相同的一份从不采用，照旧等段库。
    assert timeouts == ([0] if sealed else [0, 5.0])
    assert loaded.result[5].view.operation_evidence == {'summary': 'g2'}
    actual = _signature(loaded.result)
    assert all(actual[key] == expected[key] for key in ('snapshot', 'rows', 'evidence', 'view'))


def test_first_load_still_reports_an_index_that_is_broken_rather_than_busy(windows, tmp_path):
    case = windows('mine', generations=2, rows=20)
    # 结构完好、但还没有建表的一份库就地盖在索引上：没有人在写，线程头里也有同封印的载荷，错误仍要让用户看到。
    _copy_in_place(tmp_path / 'no-tables.sqlite3', _index(case))
    with pytest.raises(ConversationCompactError) as failure:
        _gateway_load(case, 'req-first')
    assert isinstance(failure.value.__cause__, sqlite3.OperationalError) and 'no such table' in str(failure.value.__cause__)


def test_one_compaction_commits_the_shared_index_four_times(windows):
    case = windows('mine', generations=2, rows=20, tail=0)
    rows = _append_rows(case, [_row(case.thread_id, 'next', index, random.Random(2)) for index in range(20)])
    # 字节边界对准最后一条来源行，提交后的覆盖证明也会发布。
    boundary = case.store.messages.byte_offset_after(case.thread_id, rows[-1].message_id)
    thread = case.store.threads.require(case.thread_id)
    before = _index_commits(case)
    evidence = {'counts': {'succeeded': 1}}
    checkpoint_id = checkpoints.write_compact_checkpoint(case.agent, checkpoints.CompactCheckpointRequest(
        thread=thread, summary='第三代', operation_evidence=evidence, compact_rows=tuple(rows), retained_tail=(),
        source_end_byte_offset=boundary, projected_tokens_before=900, projected_tokens_after=300,
        policy=case.policy, forced=False, scope=THREAD_COMPACT_SCOPE,
    ))
    published = _index_commits(case)
    updated = case.store.threads.update_compact_state(
        case.thread_id, expected_generation=thread.compact_generation, compact_root=case.compact_root,
        commit=ConversationCompactCommit(
            summary='第三代', operation_evidence=evidence, checkpoint_id=checkpoint_id,
            compacted_through_message_id=rows[-1].message_id, compacted_through_byte_offset=boundary,
            source_messages=60, source_tool_pairs=0, publish_thread_view=True,
        ))
    # 节点与证据、候选 pin 各一次；确认 pin、覆盖证明各一次。
    assert (published - before, _index_commits(case) - published) == (2, 2)
    assert 'compact_index_maintenance' not in updated.metadata
    for namespace in ('indexes', 'timeline'):
        store = store_io.evidence_node_store(case.compact_root, ('evidence', case.thread_id, namespace))
        assert store.state('sealed_head') == checkpoint_id
    loaded = _gateway_load(case, 'req-after')
    assert loaded.result[5].view.checkpoint_id == checkpoint_id and loaded.result[5].view.operation_evidence == evidence


def test_failed_pin_leaves_no_partial_candidate_in_the_shared_index(windows, monkeypatch):
    case = windows('mine', generations=1, rows=4)
    rows = _append_rows(case, [_row(case.thread_id, 'next', index, random.Random(3)) for index in range(4)])
    monkeypatch.setattr(store_io._SegmentGraph, 'set_state', lambda *_args: pytest.fail('候选未提交不得推进 sealed_head'))
    real, calls = store_io._SegmentGraph.pin, []

    def second_pin_fails(self, *args, **options):
        calls.append(self.scope)
        if len(calls) == 2:
            raise OSError('timeline pin interrupted')
        return real(self, *args, **options)

    monkeypatch.setattr(store_io._SegmentGraph, 'pin', second_pin_fails)
    with closing(sqlite3.connect(_index(case))) as db:
        before = db.execute('SELECT count(*) FROM pins').fetchone()
    with pytest.raises(OSError, match='timeline pin interrupted'):
        _commit_generation(case, rows, 200)
    with closing(sqlite3.connect(_index(case))) as db:
        assert db.execute('SELECT count(*) FROM pins').fetchone() == before
    monkeypatch.undo()
    assert _commit_generation(case, rows, 200).compact_generation == 2


def test_legacy_node_store_registers_without_holding_the_shared_index(windows):
    case = windows('legacy', generations=1, rows=4)
    for namespace in ('indexes', 'timeline'):
        ImmutableNodeStore(case.compact_root, ('evidence', case.thread_id, namespace)).set_state('sealed_head', '')
    # 回收先锁旧节点仓再锁段库；登记若反过来先占段库，两边会互等到超时。
    with index_transaction(case.compact_root, case.thread_id), _another_window_is_committing(case):
        pass
    rows = _append_rows(case, [_row(case.thread_id, 'next', index, random.Random(4)) for index in range(4)])
    assert _commit_generation(case, rows, 200).compact_generation == 2
    assert _gateway_load(case, 'req-after').result[5].view.generation == 2


def _stopped_turn(case, label):
    """用户中途停止的一轮：用户行已写入，助手行只有半截正文和一次没有结果的工具调用。"""
    request_id = f'req-{label}'
    metadata = {'gateway_request_id': request_id, 'conversation_request_id': request_id}
    case.store.messages.append({'thread_id': case.thread_id, 'role': 'user', 'content': f'做一半 {label}', 'metadata': metadata})
    case.store.messages.append({
        'thread_id': case.thread_id, 'role': 'assistant', 'content': '我先看一下',
        'metadata': {**metadata, 'turn_end_reason': 'aborted', 'canonical_native_messages': {
            'schema': 'conversation_native_messages.v1', 'messages': [
                {'role': 'assistant', 'content': [{'type': 'text', 'text': '我先看一下'}]}]}},
    })


def _history(name, windows):
    case = windows(name, **{
        'plain': {'tail': 0}, 'tool_results': {'tail': 24}, 'stopped': {'tail': 4},
        'compacted': {'generations': 3, 'rows': 20}, 'long_compacted': {'generations': 3, 'rows': 120},
    }[name])
    if name == 'plain':
        for index in range(4):
            _append_turn(case, f'plain{index}')
    if name == 'stopped':
        _stopped_turn(case, 'halted')
    return case


def _plain_replay(case, request_id):
    """不经产品的选择器和索引：逐行读原账本，去掉各代检查点封印的来源行和本请求自己的行。"""
    thread = case.store.threads.require(case.thread_id)
    covered = {identity for row in checkpoints.committed_compact_checkpoint_chain(case.agent, thread)
               for identity in row['source_message_ids']}
    path = case.store.storage.message_path(case.thread_id)
    rows = [MessageLogEntry.from_dict(json.loads(line)) for line in path.read_bytes().splitlines()]
    return [row for row in rows if row.message_id not in covered and history_row_selected(row, current_request_id=request_id)]


@pytest.mark.parametrize('name', ['plain', 'tool_results', 'stopped', 'compacted', 'long_compacted'])
def test_model_history_is_the_plain_replay_on_every_load_path(windows, name):
    case = _history(name, windows)

    def check(request_id):
        loaded = _gateway_load(case, request_id)
        plain = _plain_replay(case, request_id)
        with message_rows_iterator(loaded.result[1]) as rows:
            assert [row.to_dict() for row in rows] == [row.to_dict() for row in plain] != []
        wire, expected = (json.dumps(list(iter_provider_history_messages_from_rows(items)), ensure_ascii=False)
                          for items in (loaded.result[1], plain))
        assert wire == expected
        return loaded.timing['compact_cache_mode']

    assert [check('req-first'), check('req-first')] == ['fill', 'hit']
    assert [check(_append_turn(case, 'later', assistant=True)), check('req-after')] == ['delta', 'hit']
