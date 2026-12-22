# 同一 owner 的全部会话（TUI 多窗口、飞书群里的多个话题、子代理）共写一个 Compact 段库。段库用回滚日志，提交时独占
#   索引直到落盘，读者只能忙等。这里约束压缩写入和会话加载碰这把锁的次数；一律数真实文件或真实连接，不断言耗时。
# 模块用途: 回归 compact_load 在同 owner 并发压缩下的等待。
from __future__ import annotations

import random
import sqlite3
from contextlib import closing, contextmanager

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation import compact as compact_module
from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints
from agent_py_agent.agent.conversation import store_io
from agent_py_agent.agent.conversation.compact_index_lifecycle import index_transaction
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.immutable_node_store import ImmutableNodeStore
from agent_py_agent.agent.conversation.models import ConversationCompactCommit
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
        yield
        writer.execute('ROLLBACK')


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
