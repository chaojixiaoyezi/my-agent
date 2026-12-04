"""验证 Compact 对同一规范代次复用位置和覆盖证明，并按原顺序读取未覆盖尾段。"""

from types import SimpleNamespace

from agent_py_agent.agent.conversation import message_selection, transcript_coverage_proof
from agent_py_agent.agent.conversation.compact import load_conversation_compact_source
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.transcript_position_index import positions_name
from agent_py_agent.tests.test_cat3_transcript_safe_prefix_rotation import _append_rows, _commit
from agent_py_agent.tests.test_compact_scoped_checkpoint import compact_case as _compact_case

compact_case = _compact_case


def test_pinned_compact_warm_selection_reuses_verified_prefix(compact_case, monkeypatch):
    case = compact_case
    case.agent.conversation_store = case.store
    case.agent.backend.max_tokens = 128
    case.agent.config = SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False)
    case.store.tasks.bind({'thread_id': case.thread_id, 'task_id': 'active-pin', 'status': 'active'})
    rows = _append_rows(case, 144, metadata_by_row={0: {'task_id': 'active-pin'}})
    thread = _commit(case, rows, omitted=(70,))
    tail = case.store.messages.append({'thread_id': case.thread_id, 'role': 'user', 'content': 'new turn'})
    position_maps = []

    def selector_factory(positions):
        position_maps.append(positions)
        return lambda _row: True

    def load():
        source = load_conversation_compact_source(
            case.agent, case.store, thread, scope=THREAD_COMPACT_SCOPE,
            selector_factory=selector_factory,
        )
        return tuple(row.message_id for row in source.messages)

    initial = load()
    assert rows[70].message_id in initial
    assert initial[-1] == tail.message_id
    assert len(initial) < len(rows) // 2

    def unexpected_reverification(*_args):
        raise AssertionError('已验证的相同原始代次不应重新遍历覆盖证明或重建位置索引')

    with monkeypatch.context() as patch:
        patch.setattr(message_selection, '_position_line', unexpected_reverification)
        patch.setattr(transcript_coverage_proof, '_verify_proof_bytes', unexpected_reverification)
        assert load() == initial
    assert position_maps[-1] is position_maps[-2]

    new = case.store.messages.append({'thread_id': case.thread_id, 'role': 'user', 'content': 'next turn'})
    assert load() == (*initial, new.message_id)
    assert new.message_id in position_maps[-1]
    assert new.message_id not in position_maps[-2]


def test_compact_foreground_reads_existing_files_without_publishing_positions(compact_case, monkeypatch):
    case = compact_case
    case.agent.conversation_store = case.store
    case.agent.backend.max_tokens = 128
    case.agent.config = SimpleNamespace(model_context_window_tokens=200_000, memory_compact_remote_enabled=False)
    row = case.store.messages.append({'thread_id': case.thread_id, 'role': 'user', 'content': 'current conversation'})
    thread = case.store.threads.require(case.thread_id)
    path = case.store.storage.message_path(case.thread_id)
    projection = path.with_name(positions_name(path))
    monkeypatch.setattr(message_selection, 'TRANSCRIPT_ROTATE_BYTES', 1)

    source = load_conversation_compact_source(case.agent, case.store, thread, scope=THREAD_COMPACT_SCOPE)
    assert [item.message_id for item in source.messages] == [row.message_id]
    assert not projection.exists()

    published = message_selection.select_message_snapshot(case.store.messages, thread.thread_id)
    assert published.addresses == source.messages.addresses
    assert projection.exists()
