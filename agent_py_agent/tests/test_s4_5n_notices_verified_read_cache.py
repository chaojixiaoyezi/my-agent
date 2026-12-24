"""S4-5n：notices 读取的已核读结果复用——O(1) 复用、真实变化必重核、owner 不串、读前观测备忘只在一次读取内。"""
from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import agent_activity
from agent_py_agent.agent.gateway_parts import idle_notice_page
from agent_py_agent.agent.io import readonly_sqlite, verified_read_cache
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.local_storage.control_plane_models import AgentRunRecord
from agent_py_agent.agent.local_storage.store import LocalStore

_FS_NAMES = ("stat", "lstat", "fstat", "open")


@pytest.fixture(autouse=True)
def _clean_cache():
    verified_read_cache.clear_verified_read_cache()
    yield
    verified_read_cache.clear_verified_read_cache()


@pytest.fixture
def settled(monkeypatch):
    """把 2 秒粗粒度窗口视为已过（只替换复用判定用的谓词；窗口本身另有测试）。"""
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _mtime_ns: True)


@contextmanager
def _count_fs(_monkeypatch):
    """计数替身：os.stat/lstat/fstat/open、realpath 与 sqlite3.connect；替身登记进 supports_* 以保持 dir_fd 能力判断。
    替换只在本上下文内有效，退出时与 supports_* 登记一起还原。"""
    with pytest.MonkeyPatch.context() as monkeypatch:
        with _count_fs_patched(monkeypatch) as counts:
            yield counts


@contextmanager
def _count_fs_patched(monkeypatch):
    counts = dict.fromkeys((*_FS_NAMES, "realpath", "connect"), 0)
    added = []

    def wrap(module, attr, label):
        real = getattr(module, attr)

        def stand_in(*args, **kwargs):
            counts[label] += 1
            return real(*args, **kwargs)

        for capability in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
            if real in capability:
                capability.add(stand_in)
                added.append((capability, stand_in))
        monkeypatch.setattr(module, attr, stand_in)

    for name in _FS_NAMES:
        wrap(os, name, name)
    wrap(os.path, "realpath", "realpath")
    wrap(sqlite3, "connect", "connect")
    try:
        yield counts
    finally:
        for capability, stand_in in added:
            capability.discard(stand_in)


def _store(root: Path, roots: dict[str, int]) -> LocalStore:
    store = LocalStore(root / "local_store" / "local.db")
    for root_id, count in roots.items():
        for index in range(count):
            store.upsert_agent_run(AgentRunRecord(run_id=f"{root_id}-run-{index}", root_task_id=root_id,
                                                  parent_run_id=root_id, depth=1, status="DONE",
                                                  created_at=float(index + 1), updated_at=float(index + 1)))
    return store


def _ids(store: LocalStore, roots) -> list[str]:
    return agent_activity._indexed_related_run_ids(store.list_agent_tree, root_task_ids=set(roots),
                                                   parent_run_ids=set(roots), depth=1, projection_store=store)


def _hit_cost(monkeypatch, store, roots):
    _ids(store, roots)
    with _count_fs(monkeypatch) as counts:
        result = _ids(store, roots)
    return dict(counts), result


def test_repeated_index_read_is_constant_fs_work_independent_of_runs_and_roots(tmp_path, monkeypatch, settled):
    small = _store(tmp_path / "small", {"task-a": 2})
    large = _store(tmp_path / "large", {f"task-{n}": 30 for n in range(6)})
    small_cost, small_ids = _hit_cost(monkeypatch, small, {"task-a"})
    large_cost, large_ids = _hit_cost(monkeypatch, large, {f"task-{n}" for n in range(6)})
    assert small_ids == ["task-a-run-0", "task-a-run-1"]
    assert len(large_ids) == 180
    assert small_cost == large_cost
    assert small_cost["connect"] == 0 and small_cost["realpath"] == 0
    assert sum(small_cost.values()) <= 12


def test_new_run_and_changed_projection_are_seen_on_next_read(tmp_path, monkeypatch, settled):
    store = _store(tmp_path, {"task-a": 2})
    assert _ids(store, {"task-a"}) == ["task-a-run-0", "task-a-run-1"]
    store.upsert_agent_run(AgentRunRecord(run_id="task-a-run-new", root_task_id="task-a", parent_run_id="task-a",
                                          depth=1, created_at=9.0, updated_at=9.0))
    with _count_fs(monkeypatch) as counts:
        assert _ids(store, {"task-a"}) == ["task-a-run-0", "task-a-run-1", "task-a-run-new"]
    assert counts["connect"] >= 1
    store.upsert_agent_run(AgentRunRecord(run_id="task-a-run-new", root_task_id="task-a", parent_run_id="other",
                                          depth=1, created_at=9.0, updated_at=10.0))
    assert _ids(store, {"task-a"}) == ["task-a-run-0", "task-a-run-1"]


def test_replaced_database_inode_runs_full_verification(tmp_path, monkeypatch, settled):
    store = _store(tmp_path / "live", {"task-a": 1})
    other = _store(tmp_path / "other", {"task-a": 3})
    assert _ids(store, {"task-a"}) == ["task-a-run-0"]
    for suffix in ("-wal", "-shm"):
        Path(str(store.db_path) + suffix).unlink(missing_ok=True)
    replacement = store.db_path.with_name("replacement.db")
    with sqlite3.connect(other.db_path) as source, sqlite3.connect(replacement) as target:
        source.backup(target)
    os.chmod(replacement, 0o600)
    os.replace(replacement, store.db_path)
    calls = []
    real = readonly_sqlite._projection_directory
    monkeypatch.setattr(readonly_sqlite, "_projection_directory", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    assert _ids(store, {"task-a"}) == ["task-a-run-0", "task-a-run-1", "task-a-run-2"]
    assert calls


@pytest.mark.parametrize("same_object", [True, False])
def test_symlink_swapped_into_chain_is_rejected_on_next_read(tmp_path, monkeypatch, settled, same_object):
    base = tmp_path / "owner"
    store = _store(base, {"task-a": 2})
    assert _ids(store, {"task-a"}) == ["task-a-run-0", "task-a-run-1"]
    moved = tmp_path / "moved"
    if same_object:
        os.rename(base, moved)  # 同一库对象，经链接仍可达：只有父链真实位置变了
    else:
        shutil.copytree(base, moved)
        shutil.rmtree(base)
    os.symlink(moved, base)
    with pytest.raises(ProjectionReadUnavailableError):
        _ids(store, {"task-a"})


def test_caches_never_cross_owners(tmp_path, monkeypatch, settled):
    owner_a = _store(tmp_path / "a", {"task-x": 1})
    owner_b = _store(tmp_path / "b", {"task-x": 2})
    for _ in range(3):
        assert _ids(owner_a, {"task-x"}) == ["task-x-run-0"]
        assert _ids(owner_b, {"task-x"}) == ["task-x-run-0", "task-x-run-1"]
    shutil.rmtree(tmp_path / "b")
    rebuilt = _store(tmp_path / "b", {"task-x": 0})
    rebuilt.upsert_agent_run(AgentRunRecord(run_id="fresh", root_task_id="task-x", parent_run_id="task-x", depth=1,
                                            created_at=1.0, updated_at=1.0))
    assert _ids(rebuilt, {"task-x"}) == ["fresh"]
    assert _ids(owner_a, {"task-x"}) == ["task-x-run-0"]


def test_young_projection_is_never_reused(tmp_path, monkeypatch):
    store = _store(tmp_path, {"task-a": 1})
    _ids(store, {"task-a"})
    with _count_fs(monkeypatch) as counts:
        _ids(store, {"task-a"})
        _ids(store, {"task-a"})
    assert counts["connect"] >= 2


def test_reuse_age_cap_forces_full_verification(tmp_path, monkeypatch, settled):
    store = _store(tmp_path, {"task-a": 1})
    monkeypatch.setattr(verified_read_cache, "VERIFIED_READ_REUSE_MAX_SECONDS", 0.0)
    _ids(store, {"task-a"})
    with _count_fs(monkeypatch) as counts:
        _ids(store, {"task-a"})
    assert counts["connect"] >= 1


def test_substituted_reader_is_never_cached(tmp_path, monkeypatch, settled):
    store = _store(tmp_path, {"task-a": 1})
    calls = []

    def reader(root_id):
        calls.append(root_id)
        return store.list_agent_tree(root_id)

    for _ in range(3):
        assert agent_activity._indexed_related_run_ids(reader, root_task_ids={"task-a"}, parent_run_ids={"task-a"},
                                                       depth=1, projection_store=store) == ["task-a-run-0"]
    assert calls == ["task-a"] * 3


def test_resolve_directory_cached_matches_resolve_and_follows_retargeted_link(tmp_path, monkeypatch):
    first, second, link = tmp_path / "first", tmp_path / "second", tmp_path / "link"
    first.mkdir()
    second.mkdir()
    os.symlink(first, link)
    expected_first, expected_second = first.resolve(), second.resolve()
    assert verified_read_cache.resolve_directory_cached(link) == expected_first
    with _count_fs(monkeypatch) as counts:
        assert verified_read_cache.resolve_directory_cached(link) == expected_first
    assert counts["realpath"] == 0 and sum(counts[name] for name in _FS_NAMES) <= 4
    link.unlink()
    os.symlink(second, link)
    assert verified_read_cache.resolve_directory_cached(link) == expected_second
    assert verified_read_cache.resolve_directory_cached(tmp_path / "missing") == (tmp_path / "missing").resolve()


def test_resolve_directory_cached_re_resolves_when_a_parent_becomes_a_link(tmp_path):
    """父目录搬走后原位置换成指向它的链接：目录还是同一对象，但规范路径已变，命中必须重新解析。"""
    parent = tmp_path / "parent"
    home = parent / "home"
    home.mkdir(parents=True)
    assert verified_read_cache.resolve_directory_cached(home) == home.resolve()
    moved = tmp_path / "moved"
    os.rename(parent, moved)
    os.symlink(moved, parent)
    assert verified_read_cache.resolve_directory_cached(home) == home.resolve() == (moved / "home").resolve()


def test_pre_read_source_stamp_is_shared_only_inside_one_read(monkeypatch):
    calls = []
    monkeypatch.setattr(idle_notice_page, "_plain_message_source_stamp",
                        lambda store, thread_id: (calls.append(thread_id), (1, 2, 3, (0, 0, len(calls))))[1])
    store = SimpleNamespace(storage=SimpleNamespace(root="/nonexistent-root"))
    with idle_notice_page.notice_pre_read_stamps():
        assert idle_notice_page.notice_cursor_reset(store, "t1", "t1", 1) == ""
        watch = idle_notice_page.capture_notice_watch(store, "t1", None)
        assert len(calls) == 1
        assert watch.read_stamp()[0] == (0, 0, 2)
        assert watch.changed(watch.read_stamp())
    assert len(calls) == 3
    idle_notice_page.notice_cursor_reset(store, "t1", "t1", 1)
    idle_notice_page.notice_cursor_reset(store, "t1", "t1", 1)
    assert len(calls) == 5


def test_write_during_full_read_is_returned_but_not_cached(tmp_path, monkeypatch, settled):
    store = _store(tmp_path, {"task-a": 1})
    real_rows = agent_activity._tree_run_rows
    writes = []

    def rows_then_write(tree):
        rows = real_rows(tree)
        if not writes:
            writes.append(1)
            store.upsert_agent_run(AgentRunRecord(run_id="task-a-run-late", root_task_id="task-a",
                                                  parent_run_id="task-a", depth=1, created_at=5.0, updated_at=5.0))
        return rows

    monkeypatch.setattr(agent_activity, "_tree_run_rows", rows_then_write)
    assert _ids(store, {"task-a"}) == ["task-a-run-0"]
    assert _ids(store, {"task-a"}) == ["task-a-run-0", "task-a-run-late"]


def test_result_read_under_a_young_stamp_is_never_stored(tmp_path, monkeypatch):
    """同一时间片里的再次写入可能不改戳：窗口内观测到的戳读出的结果之后即使变“老”也不能命中。"""
    stamp = ((1, 2, 0o040000, 0o700, os.geteuid()), b"/fake", ((0o100000, 0o600, 1, 0, 1, 3, 10, 5, 5),))
    monkeypatch.setattr(verified_read_cache, "projection_file_stamp", lambda _path: stamp)
    trusted = [False]
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: trusted[0])
    calls = []
    read = lambda: verified_read_cache.read_verified_projection_keys(  # noqa: E731
        tmp_path / "x.db", ["k"], lambda key: (calls.append(key), ("rows", len(calls)))[1])
    assert read() == {"k": ("rows", 1)}
    trusted[0] = True
    assert read() == {"k": ("rows", 2)}
    assert read() == {"k": ("rows", 2)}
    assert calls == ["k", "k"]


def test_result_is_not_stored_when_the_stamp_settles_only_during_the_read(tmp_path, monkeypatch):
    """读开始时戳还在窗口内、读完时已变“老”：读期间的同片写入可能不改戳，这次结果同样不能写入。"""
    stamp = ((1, 2, 0o040000, 0o700, os.geteuid()), b"/fake", ((0o100000, 0o600, 1, 0, 1, 3, 10, 5, 5),))
    monkeypatch.setattr(verified_read_cache, "projection_file_stamp", lambda _path: stamp)
    answers = iter([False])
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: next(answers, True))
    calls = []
    read = lambda: verified_read_cache.read_verified_projection_keys(  # noqa: E731
        tmp_path / "x.db", ["k"], lambda key: (calls.append(key), ("rows", len(calls)))[1])
    assert read() == {"k": ("rows", 1)}
    assert read() == {"k": ("rows", 2)}
    assert read() == {"k": ("rows", 2)}
    assert calls == ["k", "k"]



def test_result_read_while_the_stamp_changed_is_never_stored(tmp_path, monkeypatch, settled):
    """读期间戳变了（提交、换库、侧车变化）：这次结果只返回不写入，之后观测到的戳即使又与读前相同也不命中它。"""
    first = ((1, 2, 0o040000, 0o700, os.geteuid()), b"/fake", ((0o100000, 0o600, 1, 0, 1, 3, 10, 5, 5),))
    second = ((1, 2, 0o040000, 0o700, os.geteuid()), b"/fake", ((0o100000, 0o600, 1, 0, 1, 3, 11, 6, 6),))
    stamps = iter([first, second])
    monkeypatch.setattr(verified_read_cache, "projection_file_stamp", lambda _path: next(stamps, first))
    calls = []
    read = lambda: verified_read_cache.read_verified_projection_keys(  # noqa: E731
        tmp_path / "x.db", ["k"], lambda key: (calls.append(key), ("rows", len(calls)))[1])
    assert read() == {"k": ("rows", 1)}
    assert read() == {"k": ("rows", 2)}
    assert read() == {"k": ("rows", 2)}
    assert calls == ["k", "k"]


def test_platform_without_a_real_path_api_never_reuses(tmp_path, monkeypatch, settled):
    """给不出已打开目录真实路径的平台（无 F_GETPATH、无 /proc/self/fd）：两份缓存都不复用，行为同原读口。"""
    monkeypatch.setattr(verified_read_cache, "_directory_real_path", lambda _descriptor: None)
    monkeypatch.setattr(verified_read_cache.step_looks, "step_is_real", lambda _path: False)
    store = _store(tmp_path / "owner", {"task-a": 1})
    assert _ids(store, {"task-a"}) == ["task-a-run-0"]
    with _count_fs(monkeypatch) as counts:
        assert _ids(store, {"task-a"}) == ["task-a-run-0"]
    assert counts["connect"] >= 1
    home = tmp_path / "home"
    home.mkdir()
    expected = home.resolve()
    assert verified_read_cache.resolve_directory_cached(home) == expected
    with _count_fs(monkeypatch) as counts:
        resolved = verified_read_cache.resolve_directory_cached(home)
    assert resolved == expected and counts["realpath"] >= 1

def test_reader_bound_to_another_store_is_never_cached(tmp_path, monkeypatch, settled):
    store = _store(tmp_path / "mine", {"task-a": 1})
    other = _store(tmp_path / "other", {"task-a": 2})
    read = lambda: agent_activity._indexed_related_run_ids(  # noqa: E731
        other.list_agent_tree, root_task_ids={"task-a"}, parent_run_ids={"task-a"}, depth=1, projection_store=store)
    assert read() == ["task-a-run-0", "task-a-run-1"]
    other.upsert_agent_run(AgentRunRecord(run_id="task-a-run-9", root_task_id="task-a", parent_run_id="task-a",
                                          depth=1, created_at=9.0, updated_at=9.0))
    assert read() == ["task-a-run-0", "task-a-run-1", "task-a-run-9"]


# LLM: 3.14t 线程会继承启动时的 Context；在读取段内复制的 Context 既不能复用备忘里的读前观测，段结束后也不能再借它
#   钉住 store（备忘已连同 owner 键清空，继承者无法再读写）。
# 函数用途: 验证读前观测备忘只对创建线程、只在段内有效，且不延长 store 的寿命。
def test_pre_read_memo_is_inert_in_inherited_contexts(monkeypatch):
    import contextvars
    import gc
    import threading
    import weakref

    from agent_py_agent.agent.gateway_parts import idle_notice_page as page

    calls = []
    monkeypatch.setattr(page, "_plain_message_source_stamp", lambda store, tid: calls.append(tid) or ("stamp", len(calls)))

    class _Store:
        pass

    store = _Store()
    ref = weakref.ref(store)
    seen = []
    with page.notice_pre_read_stamps():
        first = page._pre_read_source_stamp(store, "t")
        assert page._pre_read_source_stamp(store, "t") == first and len(calls) == 1
        inherited = contextvars.copy_context()
        worker = threading.Thread(target=lambda ctx, obj: seen.append(ctx.run(page._pre_read_source_stamp, obj, "t")),
                                  args=(inherited, store))
        worker.start()
        worker.join()
        del worker
        assert len(calls) == 2 and seen == [("stamp", 2)]
    assert inherited.run(page._pre_read_source_stamp, store, "t") == ("stamp", 3)
    assert inherited.run(page._pre_read_source_stamp, store, "t") == ("stamp", 4)
    del store
    gc.collect()
    assert ref() is None
