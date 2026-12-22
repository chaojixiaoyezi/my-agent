"""多 store 交错不能因目录缓存淘汰永久失去续点。"""
import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_unlocked as write
from agent_py_agent.agent.conversation import claim_activity_projection as view
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.tests.support.slice_clock import slice_clock


@pytest.mark.parametrize("portable,count", [(False, 6), (True, 12)])
def test_six_large_stores_round_robin_converge(tmp_path, monkeypatch, portable, count):
    # 只数每片做了多少、续点有没有丢；25毫秒片限按逻辑钟不到期，轮数才与机器快慢无关。
    slice_clock(monkeypatch, view)
    # 只在支持目录FD的平台启用原生cookie；Windows同时覆盖6/12个store的实际后端。
    monkeypatch.setattr(view, "_NATIVE", view._NATIVE and not portable)
    stores = []
    for number in range(count):
        store = ConversationStore(tmp_path / str(number))
        thread = store.threads.create()
        for item in range(300):
            write(store.storage.background_claims_dir / f'{item}.json',
                  {'status': 'finished', 'thread_id': thread.thread_id})
        stores.append((store, thread.thread_id))
    reads, work = [], []
    original = view._read_claim_report
    monkeypatch.setattr(view, '_read_claim_report', lambda path: (reads.append(path), original(path))[1])
    probe, page = view._small_proof, view._page
    def observed_probe(*args):
        result = probe(*args)
        work.append(result[1])
        return result
    def observed_page(*args):
        work.append(1)
        return page(*args)
    monkeypatch.setattr(view, '_small_proof', observed_probe)
    monkeypatch.setattr(view, '_page', observed_page)
    complete = set()
    for _ in range(30):
        for number, (store, thread_id) in enumerate(stores):
            reads.clear()
            work.clear()
            state = view.claim_activity_state(store.storage, thread_id)
            assert len(reads) <= 128 and sum(work) <= 128
            if state == '':
                complete.add(number)
        if len(complete) == len(stores):
            break
    assert len(complete) == len(stores), '交错轮询必须保留每个store的扫描续点'


def test_completed_cache_never_hides_bad_claim_or_deleted_directory(tmp_path):
    store = ConversationStore(tmp_path / 'store')
    directory = store.storage.background_claims_dir
    path = directory / 'bad.json'
    path.write_text('{broken', encoding='utf-8')
    assert view.claim_activity_state(store.storage, 'thread') == 'activity_unknown'
    path.unlink()
    assert view.claim_activity_state(store.storage, 'thread') == ''
    directory.rmdir()
    assert view.claim_activity_state(store.storage, 'thread') == ''
    directory.mkdir()
    write(directory / 'new.json', {'status': 'running', 'thread_id': 'thread'})
    assert view.claim_activity_state(store.storage, 'thread') == 'foreground_active'


def test_cache_sqlite_memory_and_scan_descriptors_are_fixed():
    with view._LOCK:
        conn = view._connection()
        assert conn.execute('PRAGMA cache_size').fetchone()[0] == -256
        assert conn.execute('PRAGMA mmap_size').fetchone()[0] == 0
        assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'memory'
        assert conn.execute('PRAGMA synchronous').fetchone()[0] == 0
        assert len(view._PORTABLE) <= 8


def test_projection_transaction_failure_never_signs_idle(tmp_path, monkeypatch):
    import sqlite3
    store = ConversationStore(tmp_path / 'failure')
    original = view._cleanup
    def fail(conn):
        original(conn)
        raise sqlite3.OperationalError('temporary projection failure')
    monkeypatch.setattr(view, '_cleanup', fail)
    assert view.claim_activity_state(store.storage, 'thread') == 'activity_unknown'
    monkeypatch.setattr(view, '_cleanup', original)
    assert view.claim_activity_state(store.storage, 'thread') == ''


@pytest.mark.skipif(not hasattr(__import__('os'), 'fork'), reason='requires POSIX fork')
def test_child_rebuild_keeps_parent_cache_directory(tmp_path):
    import os
    from pathlib import Path
    store = ConversationStore(tmp_path / 'fork')
    assert view.claim_activity_state(store.storage, 'thread') == ''
    parent_directory = Path(view._CACHE[1].name)
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            assert view._CACHE is None and not view._PORTABLE
            assert view.claim_activity_state(store.storage, 'thread') == ''
            assert Path(view._CACHE[1].name) != parent_directory
            view._CACHE[1].cleanup()
            os.write(write_fd, b'ok')
        finally:
            os._exit(0)
    os.close(write_fd)
    result = os.read(read_fd, 2)
    os.close(read_fd)
    _, status = os.waitpid(pid, 0)
    assert status == 0 and result == b'ok'
    assert parent_directory.is_dir()
    assert view.claim_activity_state(store.storage, 'thread') == ''


def test_projection_commit_failure_overrides_idle_result(tmp_path, monkeypatch):
    import sqlite3
    store = ConversationStore(tmp_path / 'commit-failure')
    original = view._connection
    conn = original()
    class FailedCommit:
        def __enter__(self):
            conn.__enter__()
            return self
        def __exit__(self, *_args):
            conn.rollback()
            raise sqlite3.OperationalError('cache commit failed')
        def __getattr__(self, name):
            return getattr(conn, name)
    monkeypatch.setattr(view, '_connection', lambda: FailedCommit())
    assert view.claim_activity_state(store.storage, 'thread') == 'activity_unknown'
    monkeypatch.setattr(view, '_connection', original)
    assert view.claim_activity_state(store.storage, 'thread') == ''


@pytest.mark.skipif(not hasattr(__import__('os'), 'fork'), reason='requires POSIX fork')
def test_fork_waits_for_other_thread_sql_and_keeps_parent_cache(tmp_path, monkeypatch):
    import os
    import threading
    from pathlib import Path

    store = ConversationStore(tmp_path / 'concurrent-fork')
    assert view.claim_activity_state(store.storage, 'thread') == ''
    parent_directory = Path(view._CACHE[1].name)
    sql_entered, release_sql = threading.Event(), threading.Event()
    fork_requested, fork_returned = threading.Event(), threading.Event()
    errors, children = [], []
    original = view._cleanup

    def wait_in_sql():
        sql_entered.set()
        if not release_sql.wait(3):
            raise RuntimeError('test did not release SQL')
        return 1

    def cleanup(conn):
        original(conn)
        conn.create_function('claim_fork_wait', 0, wait_in_sql)
        conn.execute('SELECT claim_fork_wait()').fetchone()

    def read():
        try:
            view.claim_activity_state(store.storage, 'thread')
        except BaseException as error:
            errors.append(error)

    def fork():
        try:
            fork_requested.set()
            pid = os.fork()
            if pid == 0:
                # 再次 fork 也要读 child 当前锁，而不是注册时绑定的父锁。
                nested = os.fork()
                if nested == 0:
                    os._exit(0)
                _, status = os.waitpid(nested, 0)
                os._exit(0 if status == 0 and view._CACHE is None else 1)
            children.append(pid)
            fork_returned.set()
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(view, '_cleanup', cleanup)
    reader = threading.Thread(target=read, daemon=True)
    forker = threading.Thread(target=fork, daemon=True)
    reader.start()
    assert sql_entered.wait(2)
    forker.start()
    try:
        assert fork_requested.wait(2)
        assert not fork_returned.wait(.1), 'fork must wait until module SQL leaves its lock'
    finally:
        release_sql.set()
        reader.join(3)
        forker.join(3)
    assert not reader.is_alive() and not forker.is_alive() and not errors
    assert fork_returned.is_set()
    for pid in children:
        _, status = os.waitpid(pid, 0)
        assert status == 0
    monkeypatch.setattr(view, '_cleanup', original)
    assert parent_directory.is_dir()
    assert view.claim_activity_state(store.storage, 'thread') == ''


@pytest.mark.parametrize('change', ['append', 'replace', 'delete_bad'])
def test_small_directory_same_stat_never_reuses_old_activity(tmp_path, monkeypatch, change):
    store = ConversationStore(tmp_path / change)
    directory = store.storage.background_claims_dir
    path = directory / 'old.json'
    if change == 'delete_bad':
        path.write_text('{broken', encoding='utf-8')
    else:
        write(path, {'status': 'finished', 'thread_id': 'thread'})
    signature = view._signature(directory)
    monkeypatch.setattr(view, '_signature', lambda _path: signature)
    assert view.claim_activity_state(store.storage, 'thread') == ('activity_unknown' if change == 'delete_bad' else '')
    if change == 'delete_bad':
        path.unlink()
        expected = ''
    else:
        write(path if change == 'replace' else directory / 'new.json',
              {'status': 'running', 'thread_id': 'thread'})
        expected = 'foreground_active'
    assert view.claim_activity_state(store.storage, 'thread') == expected


@pytest.fixture
def isolated_portable_projection(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(view, '_CACHE', None)
    monkeypatch.setattr(view, '_PORTABLE', {})
    monkeypatch.setattr(view, '_NATIVE', False)
    monkeypatch.setattr(view, '_supports_dir_fd', lambda: False)
    now = [1000.0]
    monkeypatch.setattr(view, 'time', SimpleNamespace(
        monotonic=lambda: now[0], monotonic_ns=lambda: int(now[0] * 1e9)))
    read = view._read_claim_report
    def slow_read(path):
        now[0] += .006
        return read(path)
    monkeypatch.setattr(view, '_read_claim_report', slow_read)
    yield now
    for stream, _accessed in view._PORTABLE.values():
        stream.close()
    if view._CACHE is not None:
        view._CACHE[2].close()
        view._CACHE[1].cleanup()


def _occupy_portable_slots(tmp_path):
    stores = []
    for number in range(8):
        store = ConversationStore(tmp_path / f'resident-{number}')
        for item in range(17):
            write(store.storage.background_claims_dir / f'{item}.json',
                  {'status': 'finished', 'thread_id': 'thread'})
        assert view.claim_activity_state(store.storage, 'thread') == 'activity_unknown'
        stores.append(store)
    assert len(view._PORTABLE) == 8
    return stores


def test_small_portable_directory_does_not_wait_for_unrelated_streams(tmp_path, isolated_portable_projection):
    _occupy_portable_slots(tmp_path)
    store = ConversationStore(tmp_path / 'small')
    assert view.claim_activity_state(store.storage, 'thread') == ''
    write(store.storage.background_claims_dir / 'live.json', {'status': 'running', 'thread_id': 'thread'})
    assert view.claim_activity_state(store.storage, 'thread') == 'foreground_active'
    assert len(view._PORTABLE) <= 8


def test_portable_waiter_advances_residents_even_when_they_are_not_polled(tmp_path, isolated_portable_projection):
    _occupy_portable_slots(tmp_path)
    store = ConversationStore(tmp_path / 'waiting')
    for item in range(17):
        write(store.storage.background_claims_dir / f'{item}.json',
              {'status': 'finished', 'thread_id': 'thread'})
    for _ in range(30):
        state = view.claim_activity_state(store.storage, 'thread')
        assert len(view._PORTABLE) <= 8
        if state == '':
            break
    assert state == '', '等待者须帮助已有有界流推进，不能依赖驻留owner再次被调用'


def test_portable_budget_yield_preserves_already_observed_busy_proof(tmp_path, isolated_portable_projection):
    store = ConversationStore(tmp_path / 'busy')
    for item in range(17):
        write(store.storage.background_claims_dir / f'{item}.json',
              {'status': 'running', 'thread_id': 'thread'})
    # 本片没核完，但已经看到这个会话在运行：当片就答，证明也留给后面的片。
    assert view.claim_activity_state(store.storage, 'thread') == 'foreground_active'
    assert view.claim_activity_state(store.storage, 'other') == 'activity_unknown'
    key = str(store.storage.background_claims_dir.absolute())
    with view._LOCK:
        conn = view._connection()
        assert conn.execute('SELECT 1 FROM scans WHERE store=? AND complete=0', (key,)).fetchone()
        assert conn.execute('SELECT 1 FROM busy WHERE store=? AND thread=?', (key, 'thread')).fetchone()
    for _ in range(10):
        assert view.claim_activity_state(store.storage, 'thread') == 'foreground_active'


@pytest.mark.parametrize('record,expected', [
    ('{"status": "running", "thread_id": "thread"}', 'foreground_active'), ('{broken', 'activity_unknown')])
def test_unfinished_answer_never_covers_activity_or_damage(tmp_path, isolated_portable_projection, record, expected):
    """调用方只能替换“还没核完”的答案；看到活动、坏记录都照实返回。"""
    store = ConversationStore(tmp_path / 'started')
    directory = store.storage.background_claims_dir
    for item in range(40):
        write(directory / f'{item}.json', {'status': 'finished', 'thread_id': 'other'})
    (directory / 'last.json').write_text(record, encoding='utf-8')
    seen = []
    while not seen or seen[-1] == '':
        seen.append(view.claim_activity_state(store.storage, 'thread', ''))
    assert seen[-1] == expected
    # 换一个会话从头核：默认答案仍是未知，不会把没核完说成空闲。
    fresh = ConversationStore(tmp_path / 'fresh')
    for item in range(40):
        write(fresh.storage.background_claims_dir / f'{item}.json', {'status': 'finished', 'thread_id': 'other'})
    assert view.claim_activity_state(fresh.storage, 'thread') == 'activity_unknown'


@pytest.mark.parametrize('wait_seconds', [0, 6])
def test_small_directory_is_answered_in_one_call_on_a_slow_machine(
    tmp_path, monkeypatch, isolated_portable_projection, wait_seconds,
):
    store = ConversationStore(tmp_path / 'slow-small')
    for number in range(16):
        write(store.storage.background_claims_dir / f'{number}.json', {'status': 'finished', 'thread_id': 'thread'})
    read = view._read_claim_report
    bodies = []
    def very_slow(path):
        bodies.append(path)
        isolated_portable_projection[0] += .026
        return read(path)
    monkeypatch.setattr(view, '_read_claim_report', very_slow)
    # 每个文件都比一片还慢。至多16项由条数封顶，当次就要给出结论，不能让慢机器每次都是“未知”。
    assert view.claim_activity_state(store.storage, 'thread') == ''
    isolated_portable_projection[0] += wait_seconds
    assert view.claim_activity_state(store.storage, 'thread') == ''
    # 5秒内沿用已核结果；过期必须重读canonical。
    assert len(bodies) == (32 if wait_seconds else 16)
