import json
import sqlite3
import time
from threading import Event, Thread

import pytest

from agent_py_agent.agent.conversation import ConversationStore, session_list_index
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft, SessionTaskUpdate
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget


def budget(entries=128):
    return RetentionScanBudget(entries, 8 * 1024 * 1024, time.monotonic() + 10)


def inventory(directory):
    return {str(path.relative_to(directory)): path.stat().st_mtime_ns for path in directory.rglob("*")}


def task(store, n, target="target"):
    return store.create(SessionTaskDraft("origin", target, str(n)), now=n)


def test_cold_and_published_reads_have_no_fs_writes(tmp_path):
    directory = tmp_path / "store"
    store = ConversationStore(directory).session_tasks
    before = inventory(tmp_path)
    assert store.list_page(projection_only=True)["coverage"] == "initializing"
    assert inventory(tmp_path) == before

    original = task(store, 10)
    index = store._list_index()
    # 旧 WAL 库即使 mode=ro 也会建旁车。读方在第一条 SQL 前识别并等待写方显式迁移。
    before = inventory(tmp_path)
    assert store.list_first_pages(["target"], projection_only=True)["target"]["coverage"] == "initializing"
    assert inventory(tmp_path) == before
    assert store.refresh_list_index(budget=budget())["coverage"] == "complete"

    before = inventory(tmp_path)
    page = store.list_first_pages(["target", "other"], projection_only=True)
    assert page["target"]["items"] == [original]
    assert page["other"]["items"] == []
    assert inventory(tmp_path) == before
    assert not index.path.with_name(index.path.name + "-shm").exists()


def test_backfill_makes_progress_with_known_writes_and_fresh_wrappers(tmp_path):
    directory = tmp_path / "store"
    store = ConversationStore(directory).session_tasks
    expected = {task(store, n).task_id for n in range(8)}
    index = store._list_index()
    index.path.unlink()
    state = []
    for n in range(8, 28):
        store = ConversationStore(directory).session_tasks
        expected.add(task(store, n).task_id)
        result = store.refresh_list_index(budget=budget(2))
        state.append(result["generation"])
        if result["coverage"] == "complete":
            break
    assert len(state) > 2 and len(set(state)) == 1
    assert result["coverage"] == "complete"
    page = store.list_page(limit=50, projection_only=True)
    assert {item.task_id for item in page["items"]} == expected


def test_forward_pages_exclude_new_births_across_reopen_and_expire(tmp_path, monkeypatch):
    directory = tmp_path / "store"
    store = ConversationStore(directory).session_tasks
    original = [task(store, n) for n in (10, 20, 30, 40, 50, 60)]
    store.refresh_list_index(budget=budget())
    first = store.list_page(limit=2, target_thread_id="target", projection_only=True)
    assert [item.created_at for item in first["items"]] == [60, 50]
    store = ConversationStore(directory).session_tasks
    task(store, 35)
    store.bind_execution(original[2].task_id, task_run_id="run", target_thread_id="target")
    second = store.list_page(limit=2, target_thread_id="target", projection_only=True, cursor=first["next_cursor"])
    assert [item.created_at for item in second["items"]] == [40, 30]
    third = store.list_page(limit=2, target_thread_id="target", projection_only=True, cursor=second["next_cursor"])
    assert [item.created_at for item in third["items"]] == [20, 10]
    assert third["next_cursor"] is None
    assert first["generation"] == third["generation"]
    assert third["publication_position"] > first["publication_position"]
    assert store.list_page(limit=2, target_thread_id="other", projection_only=True,
                           cursor=first["next_cursor"])["coverage"] == "expired"
    now = time.time()
    with monkeypatch.context() as scoped:
        scoped.setattr(session_list_index.time, "time", lambda: now + 121)
        assert store.list_page(limit=2, target_thread_id="target", projection_only=True,
                               cursor=first["next_cursor"])["coverage"] == "expired"


def test_untracked_delete_stale_then_publishes_tombstone(tmp_path):
    directory = tmp_path / "store"
    store = ConversationStore(directory).session_tasks
    keep, removed = task(store, 1), task(store, 2)
    store.refresh_list_index(budget=budget())
    original = store.list_page(projection_only=True)
    store._path(removed.task_id).unlink()
    stale = store.list_page(projection_only=True)
    assert stale["coverage"] in ("stale", "partial")
    assert [item.task_id for item in stale["items"]] == [keep.task_id]
    assert store.refresh_list_index(budget=budget())["coverage"] == "complete"
    read = store.list_page(projection_only=True)
    assert read["publication_position"] > original["publication_position"]
    assert [item.task_id for item in read["items"]] == [keep.task_id]
    conn = sqlite3.connect(store._list_index().path)
    try:
        assert conn.execute("SELECT deleted FROM task_list_publications WHERE path=?",
                            (store._path(removed.task_id).name,)).fetchone() == (1,)
        assert conn.execute("SELECT 1 FROM task_changes WHERE path=?",
                            (store._path(removed.task_id).name,)).fetchone() is None
    finally:
        conn.close()


def test_projection_read_does_not_wait_on_publication_mutex(tmp_path):
    store = ConversationStore(tmp_path / "store").session_tasks
    assert task(store, 1)
    store.refresh_list_index(budget=budget())
    index = store._list_index()
    entered, release, read = Event(), Event(), Event()
    pages = []

    def hold():
        with session_list_index.locked_json_path(index.path):
            entered.set()
            assert release.wait(10)

    def fetch():
        pages.append(store.list_page(projection_only=True))
        read.set()

    writer = Thread(target=hold)
    writer.start()
    reader = Thread(target=fetch)
    try:
        assert entered.wait(5)
        reader.start()
        assert read.wait(2)
        assert pages[0]["coverage"] == "complete"
    finally:
        release.set()
        writer.join(5)
        if reader.ident is not None:
            reader.join(5)

def test_corrupt_projection_does_not_block_refresh_of_other_roots(tmp_path, monkeypatch):
    from agent_py_agent.agent.io import sqlite_recovery
    from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_recovery_pending

    a = ConversationStore(tmp_path / "owner-a").session_tasks
    b = ConversationStore(tmp_path / "owner-b").session_tasks
    task(a, 1)
    good = task(b, 2)
    assert a.refresh_list_index(budget=budget())["coverage"] == "complete"
    broken = a._list_index().path
    broken.write_bytes(b"damaged projection, canonical tasks are untouched")

    def unexpected_repair(*args, **kwargs):
        pytest.fail("explicit owner refresh entered synchronous recovery")

    monkeypatch.setattr(sqlite_recovery, "recover_sqlite_database", unexpected_repair)
    with pytest.raises(sqlite3.DatabaseError):
        a.refresh_list_index(budget=budget())
    assert runtime_db_recovery_pending(broken)
    assert b.refresh_list_index(budget=budget())["coverage"] == "complete"
    assert b.list_page(projection_only=True)["items"] == [good]


@pytest.mark.parametrize("configured_ms", [pytest.param(None, id="default-75ms"), pytest.param(25, id="explicit-25ms")])
def test_default_budget_advances_pending_after_slow_sqlite_preparation(tmp_path, monkeypatch, configured_ms):
    from types import SimpleNamespace

    from agent_py_agent.agent.memory_store import retention_scan_budget

    directory = tmp_path / "store"
    store = ConversationStore(directory).session_tasks
    old = [task(store, n).task_id for n in range(3)]
    store._list_index().path.unlink()

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: clock.now))
    config = None if configured_ms is None else SimpleNamespace(retention_scan_slice_ms=configured_ms)
    slice_seconds = (75 if configured_ms is None else configured_ms) / 1000
    preparation_seconds = slice_seconds + 0.001
    open_projection = session_list_index.SessionListIndex._open_projection
    directory_page = session_list_index.directory_page
    first_cell = True

    def slow_first_enumeration(*args, **kwargs):
        nonlocal first_cell
        result = directory_page(*args, **kwargs)
        if first_cell:
            first_cell = False
            # 第一片枚举完已有记录才耗尽预算，落盘真实待处理页。
            clock.now += preparation_seconds
        return result

    def slowly_connect(self, **kwargs):
        conn = open_projection(self, **kwargs)
        if kwargs.get("projection_page") and not first_cell:
            # 后续每次 SQLite 准备都耗尽本例所用的预算。
            clock.now += preparation_seconds
        return conn

    monkeypatch.setattr(session_list_index, "directory_page", slow_first_enumeration)
    monkeypatch.setattr(session_list_index.SessionListIndex, "_open_projection", slowly_connect)
    expected = set(old)
    generations, progress, pending_sizes = [], [], []
    for n in range(3, 22):
        store = ConversationStore(directory).session_tasks
        if n == 3:
            expected.add(task(store, n).task_id)
        else:
            store.advance(old[0], SessionTaskUpdate(status="queued", summary=str(n)), now=n)
        meter = RetentionScanBudget.default(config)
        assert meter.deadline == pytest.approx(clock.now + slice_seconds)
        result = store.refresh_list_index(budget=meter)
        generations.append(result["generation"])
        index = store._list_index()
        with index._connection() as conn:
            progress.append(int(index._meta(conn, "offset")))
            cursor = json.loads(index._meta(conn, "directory_cursor"))
            pending_sizes.append(len(cursor.get("list_pending", [])))
        assert meter.entries == 1, (progress, pending_sizes)
        assert meter.size <= meter.max_bytes
        if result["coverage"] == "complete":
            break
    assert len(generations) > 2 and len(set(generations)) == 1
    assert progress == list(range(1, len(progress) + 1))
    assert pending_sizes == list(range(pending_sizes[0], -1, -1))
    assert result["coverage"] == "complete", (progress, pending_sizes)
    assert {item.task_id for item in store.list_page(projection_only=True)["items"]} == expected
