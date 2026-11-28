"""S2-2c：线程读索引重建在目录持续变化时续扫走完一轮，不从头重来。

线程写者原子替换后只发布单条记录，目录戳随每次写入变化。旧实现每次变化都把游标清零，
活线程持续改写时一轮永远走不完、thread_index 通道永远完不成。
"""
import json
from types import SimpleNamespace

import pytest
from agent.conversation import session_list_index
from agent.conversation.models import ConversationThread
from agent.conversation.store_layout import ConversationStorage
from agent.conversation.store_threads import ThreadStore
from agent.conversation.thread_read_index import ThreadReadIndex, maintain_thread_index_lane
from agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest


def _store(tmp_path):
    return ThreadStore(ConversationStorage(tmp_path / 'conversations'))


def _put(threads, thread_id, stamp):
    threads.write(ConversationThread(canonical_user_id='test', thread_id=thread_id, updated_at=stamp,
                                     created_at=stamp))


def _legacy(threads, count, *, prefix='thread-legacy', stamp=0):
    # 不经 ThreadStore.write：没有写后发布，只有目录扫描能发现。
    names = []
    for value in range(count):
        row = ConversationThread(canonical_user_id='test', thread_id=f'{prefix}-{value:03}', updated_at=stamp + value)
        path = threads.storage.thread_path(row.thread_id)
        path.write_text(json.dumps(row.to_dict()))
        names.append(path.name)
    return names


def _indexed(index):
    with index._connection() as conn:
        return {row[0]: row[1] for row in conn.execute('SELECT path, generation FROM entries')}


def _meta(index, key):
    with index._connection() as conn:
        return index._meta(conn, key)


@pytest.fixture
def hidden(monkeypatch):
    # 模拟原子替换把同名目录项换到游标之后、或新文件落在游标之后：本轮遍历看不到这些名字。
    names = set()
    original = session_list_index.directory_page

    def page(*args, **kwargs):
        found, cursor, done = original(*args, **kwargs)
        return [name for name in found if name not in names], cursor, done

    monkeypatch.setattr(session_list_index, 'directory_page', page)
    return names


def test_pass_finishes_in_bounded_slices_under_continuous_writes(tmp_path):
    threads = _store(tmp_path)
    legacy = _legacy(threads, 300)
    index = ThreadReadIndex(threads)
    outcomes = []
    for tick in range(4):
        outcomes.append(index.maintain())
        _put(threads, 'thread-hot', 1000 + tick)
    # 每片 128 个目录项，300 个文件三片走完；片间每次写入都改目录戳，覆盖如实保持 partial。
    assert [outcome['coverage'] for outcome in outcomes] == ['partial'] * 4
    assert [outcome.get('pass_complete', False) for outcome in outcomes] == [False, False, True, False]
    assert _meta(index, 'passes_completed') == '1'
    indexed = _indexed(index)
    assert set(legacy) <= indexed.keys()
    assert threads.storage.thread_path('thread-hot').name in indexed
    _, errors = threads.list_report(limit=1)
    assert any(error.get('error_code') == 'THREAD_INDEX_PARTIAL' for error in errors)


def test_unpublished_file_behind_the_cursor_is_caught_by_the_next_pass(tmp_path, hidden):
    threads = _store(tmp_path)
    _legacy(threads, 300)
    index = ThreadReadIndex(threads)
    index.maintain()
    late = _legacy(threads, 1, prefix='thread-late', stamp=10_000)
    hidden.update(late)
    ended = [index.maintain() for _ in range(2)]
    assert ended[-1].get('pass_complete') is True
    assert late[0] not in _indexed(index)
    hidden.clear()
    for _ in range(4):
        if index.maintain()['coverage'] == 'complete':
            break
    else:
        raise AssertionError('the pass after a dirty pass did not settle once writes stopped')
    assert late[0] in _indexed(index)
    rows, errors = threads.list_report(limit=1)
    assert not errors
    assert [row.thread_id for row in rows] == ['thread-late-000']


def test_dirty_pass_end_rerecords_unvisited_files_and_drops_missing(tmp_path, hidden):
    threads = _store(tmp_path)
    _legacy(threads, 200)
    _put(threads, 'thread-moved', 5000)
    moved = threads.storage.thread_path('thread-moved').name
    index = ThreadReadIndex(threads)
    with index._connection() as conn:
        assert index._meta(conn, 'generation', '0') == '0'
        conn.execute("INSERT INTO entries VALUES('thread-gone.json', 0, '', 'missing', 0)")
    hidden.add(moved)
    assert index.maintain().get('pass_complete') is None
    generation = int(_meta(index, 'generation'))
    _put(threads, 'thread-other', 6000)
    assert index.maintain().get('pass_complete') is True
    indexed = _indexed(index)
    # 本轮遍历没看到、但仍是常规文件：按本轮代数重记，不当作已删除；文件不在的旧行删除。
    assert indexed[moved] == generation
    assert 'thread-gone.json' not in indexed
    rows, _ = threads.list_report(limit=1)
    assert [row.thread_id for row in rows] == ['thread-other']


def test_clean_pass_still_completes_and_counts_no_extra_pass(tmp_path):
    threads = _store(tmp_path)
    _legacy(threads, 150)
    index = ThreadReadIndex(threads)
    outcomes = [index.maintain() for _ in range(2)]
    assert [outcome['coverage'] for outcome in outcomes] == ['partial', 'complete']
    assert all('pass_complete' not in outcome for outcome in outcomes)
    assert _meta(index, 'passes_completed') == ''
    assert _meta(index, 'pass_dirty') == '0'
    # 完成后再写：一轮重新开始，走完且期间没有写入就回到 complete。
    _put(threads, 'thread-after', 9000)
    outcomes = [index.maintain() for _ in range(2)]
    assert [outcome['coverage'] for outcome in outcomes] == ['partial', 'complete']


def test_lane_completes_while_threads_keep_changing(tmp_path):
    threads = _store(tmp_path)
    _legacy(threads, 300)
    home = SimpleNamespace(owner_home_dir=tmp_path, owner_workspace_dir=tmp_path / 'workspace')
    cursor, receipts = {}, []
    for tick in range(8):
        request = StorageLaneRequest(kind='thread_index', home=home, now=0, cursor=cursor,
                                     budget=StorageLaneBudget(128, None, None), legal_hold=False,
                                     include_global_indexes=False, pressure=None, commit=None)
        receipts.append(maintain_thread_index_lane(request))
        cursor = receipts[-1]['cursor']
        if receipts[-1]['complete']:
            break
        _put(threads, 'thread-hot', 1000 + tick)
    else:
        raise AssertionError('thread_index lane never completed under continuous writes')
    # 三片走完 conversations 一轮后通道换到工作区发现，第四片完成。
    assert [receipt['complete'] for receipt in receipts] == [False, False, False, True]
    assert all(receipt['items'] <= 128 for receipt in receipts)
