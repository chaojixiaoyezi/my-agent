# LLM: 只在pytest临时目录用真实checkpoint writer与线程CAS构造N代Compact；转录冷转被阻塞时已覆盖行留在热文件，
#   这正是长寿命线程的形状。compact_load（Gateway停泊首片，无外层SQLite作用域）的物理连接数不得随N增长，
#   覆盖索引也不得为每个热行重走一次根到叶；选择结果仍须逐ID精确。
# 模块用途: 约束 PROD-3 compact_load 热路径工作量（N=10 对 N=200），并核对批量覆盖判定与逐个成员判定等价。
from __future__ import annotations

import sqlite3
from functools import partial
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.context_compactor import RuntimeCompactPolicy
from agent_py_agent.agent.conversation import ConversationStore, history_projection
from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints
from agent_py_agent.agent.conversation.compact import load_conversation_compact_source
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.models import ConversationCompactCommit
from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope

# N=200 一侧每代覆盖的消息行数。两侧累计覆盖都超过 256 行近期窗口，窗口外覆盖行只能查封印索引：窗口装得下全部覆盖时
#   加载本来就不查索引，拿它作对比量不出随代次的增长。
_ROWS_PER_GENERATION_COUNT = 2
# N=10 一侧每代覆盖的消息行数。
_FEW_GENERATIONS_ROWS_COUNT = 30
# 最后一代之后追加、尚未压缩的热尾行数。
_TAIL_ROWS_COUNT = 20


# 函数用途: 在独立根目录建真实会话存储、线程与最小 agent，不触碰 live home。
def _case(root):
    store = ConversationStore(root / 'conversation')
    thread = store.threads.get_or_create({'canonical_user_id': 'owner', 'now': 1.0})
    agent = SimpleNamespace(
        conversation_store=store,
        home_paths=SimpleNamespace(owner_compact_dir=root / 'compact'),
        backend=SimpleNamespace(name='test', model_name='test-model', max_tokens=128),
        prompts=SimpleNamespace(build=lambda prompt, *_a, **_k: prompt),
        config=SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False),
    )
    policy = RuntimeCompactPolicy(
        context_window_tokens=1000, trigger_percent=90, trigger_tokens=900,
        recovery_target_percent=60, recovery_target_tokens=600,
        allow_persistent_apply=True, recent_tail_max_turns=4, recent_tail_tokens=100,
        failure_threshold=3, failure_cooldown_seconds=300.0,
    )
    return SimpleNamespace(store=store, thread_id=thread.thread_id, agent=agent, policy=policy, root=root)


# 函数用途: 以 Gateway 普通请求元数据追加一条用户行。
def _append(case, label):
    request_id = f'req-{label}'
    return case.store.messages.append({
        'thread_id': case.thread_id, 'role': 'user', 'content': f'turn {label}',
        'metadata': {'gateway_request_id': request_id, 'conversation_request_id': request_id},
    })


# LLM: 走真实 checkpoint writer 与线程 CAS（publish 视图）；固定字节游标不对应热文件，冷转按合同跳过，
#   已覆盖行留在热转录里，等同于被任务行阻塞冷转的长线程。提交与生产 CAS 阶段一样在 SQLite 作用域内执行。
# 函数用途: 提交一代覆盖本批行的 thread 范围 Compact。
def _commit_generation(case, rows):
    with sqlite_connection_scope(enabled=True):
        return _commit_generation_in_scope(case, rows)


# 函数用途: 在调用方作用域内写 checkpoint 并原子推进线程 Compact 头。
def _commit_generation_in_scope(case, rows):
    thread = case.store.threads.require(case.thread_id)
    generation = thread.compact_generation + 1
    summary = f'summary-{generation}'
    checkpoint_id = checkpoints.write_compact_checkpoint(
        case.agent,
        checkpoints.CompactCheckpointRequest(
            thread=thread, summary=summary, operation_evidence={'summary': summary},
            compact_rows=tuple(rows), retained_tail=(), source_end_byte_offset=100 * generation,
            projected_tokens_before=900, projected_tokens_after=300, policy=case.policy,
            forced=False, scope=THREAD_COMPACT_SCOPE,
        ),
    )
    return case.store.threads.update_compact_state(
        case.thread_id,
        commit=ConversationCompactCommit(
            summary=summary, operation_evidence={'summary': summary}, checkpoint_id=checkpoint_id,
            compacted_through_message_id=rows[-1].message_id, compacted_through_byte_offset=100 * generation,
            source_messages=thread.compact_source_messages + len(rows),
            source_tool_pairs=thread.compact_source_tool_pairs, publish_thread_view=True,
        ),
        expected_generation=thread.compact_generation, now=float(generation),
        compact_root=case.root / 'compact',
    )


# 函数用途: 构造 N 代已提交 Compact 加固定未压缩热尾，返回已覆盖行 ID 与尾行 ID。
def _build(case, generations, rows_per_generation=_ROWS_PER_GENERATION_COUNT):
    covered = []
    for generation in range(generations):
        rows = [_append(case, f'{generation}-{row}') for row in range(rows_per_generation)]
        _commit_generation(case, rows)
        covered.extend(row.message_id for row in rows)
    return covered, [_append(case, f'tail-{row}').message_id for row in range(_TAIL_ROWS_COUNT)]


# LLM: 计数包住真实实现，不替换返回值；无外层SQLite作用域，与停泊的Gateway首片相同。
# 函数用途: 测一次 Gateway 形状的 compact_load：物理连接数、索引节点读取及覆盖根被读次数。
def _measure_load(case, monkeypatch):
    thread = case.store.threads.require(case.thread_id)
    head = checkpoints.load_latest_committed_compact_checkpoint(case.agent, thread)
    coverage_root = head['carried_view']['messages']['ref']['ref']
    connects, loads = [], []
    original_connect, original_load = sqlite3.connect, ImmutableJsonIndex._load

    # 函数用途: 记录每次物理 SQLite 打开。
    def counted_connect(*args, **kwargs):
        connects.append(str(args[0]) if args else '')
        return original_connect(*args, **kwargs)

    # 函数用途: 记录每次真实索引节点读取的引用名。
    def counted_load(self, reference, **kwargs):
        loads.append(reference['ref']['ref'] if isinstance(reference, dict) else '')
        return original_load(self, reference, **kwargs)

    # 函数用途: 复用 Gateway 唯一的历史行选择规则。
    def selector_factory(_positions):
        return partial(history_projection.history_row_selected, current_request_id='req-current')

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', counted_connect)
        patch.setattr(ImmutableJsonIndex, '_load', counted_load)
        source = load_conversation_compact_source(
            case.agent, case.store, thread, exclude_request_id='req-current',
            scope=THREAD_COMPACT_SCOPE, selector_factory=selector_factory,
        )
    return SimpleNamespace(source=source, connects=len(connects), loads=len(loads),
                           root_loads=loads.count(coverage_root))


# LLM: 同一组 N=10/N=200 真实线程同时核对：选择结果逐ID精确、批量交集与逐个成员判定等价、热路径工作量不随N增长。
# 函数用途: N=10 对 N=200 比较一次 compact_load 的物理连接与索引节点读取，并核对选择正确性。
# 210 次真实持久化提交（逐次落盘）约需 70 s，单独放宽本用例时限。
@pytest.mark.slow
@pytest.mark.timeout(240)
def test_compact_load_work_does_not_grow_with_compact_generations(tmp_path, monkeypatch):
    small, large = _case(tmp_path / 'n10'), _case(tmp_path / 'n200')
    small_covered, small_tail = _build(small, 10, _FEW_GENERATIONS_ROWS_COUNT)
    large_covered, large_tail = _build(large, 200)
    first = _measure_load(small, monkeypatch)
    second = _measure_load(large, monkeypatch)
    for case, measured, generations, covered, tail in ((small, first, 10, small_covered, small_tail),
                                                       (large, second, 200, large_covered, large_tail)):
        assert case.store.threads.require(case.thread_id).compact_generation == generations
        view = measured.source.compact_context.view
        assert view.generation == generations
        assert len(view.source_message_ids) == len(covered) > 256
        assert [row.message_id for row in measured.source.messages] == tail
    coverage = second.source.compact_context.view.source_message_ids
    candidates = [*large_covered[:10], *large_covered[-10:], *large_tail[:5], 'missing-id', 7]
    expected = frozenset(item for item in candidates if item in coverage)
    assert expected == frozenset([*large_covered[:10], *large_covered[-10:]])
    assert coverage & frozenset(candidates) == expected
    assert frozenset(candidates) & coverage == expected
    hot_rows = 200 * _ROWS_PER_GENERATION_COUNT + _TAIL_ROWS_COUNT
    measurements = {'n10': (first.connects, first.loads, first.root_loads),
                    'n200': (second.connects, second.loads, second.root_loads)}
    print('COMPACT_LOAD_MEASUREMENT (connects, node_loads, root_loads) ' + repr(measurements))
    # 物理连接只按触达的库计，不随代次、热行或索引深度增长（基线 b4a17f0ad：每个节点读取各开一条连接）。
    assert second.connects <= first.connects + 1 and second.connects <= 8, measurements
    # 覆盖根在一次加载里至多读一次：热行不再各自从根走到叶（基线：每个窗口外热行读一次根）。
    assert second.root_loads <= 1, measurements
    assert second.loads < hot_rows // 2, measurements
