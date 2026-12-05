"""在 SQLite 所有权移交前注入故障，直接检查物理连接、额度和进程 FD。"""

import gc
import os
import sqlite3
from contextlib import closing, contextmanager

import pytest

from agent_py_agent.agent.assets import datasource_store
from agent_py_agent.agent.business_spaces import gap158_w1_llm_records
from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.memory_archive import tool_output_index_segments
from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex
from agent_py_agent.agent.memory_store.storage_tombstone_index import StorageTombstoneIndex
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex
from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.settings.defaults import default_agent_config
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent


class _Interrupted(BaseException):
    pass


class _OpeningConnection:
    def __init__(self, physical, phase, primary):
        self.physical = physical
        self.phase = phase
        self.primary = primary
        self.close_calls = 0
        self.sqlite_error = None

    @property
    def row_factory(self):
        return self.physical.row_factory

    @row_factory.setter
    def row_factory(self, value):
        if self.phase == "row_factory":
            raise self.primary
        self.physical.row_factory = value

    def execute(self, sql, parameters=()):
        if sql == self.phase:
            raise self.primary
        try:
            return self.physical.execute(sql, parameters)
        except sqlite3.Error as error:
            self.sqlite_error = error
            raise

    def close(self):
        self.close_calls += 1
        self.physical.close()
        # 模拟操作系统已归还资源，但清理仍报告错误。调用方必须保留原始失败。
        raise sqlite3.OperationalError("secondary close failure")


def _collected():
    sqlite_pool.drain_collected_releases()
    return health_metrics.SQLITE_ADMISSION.snapshot().get("budgeted_collected_unclosed", 0)


def _fd_count():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        count = wintypes.DWORD()
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.GetProcessHandleCount.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        assert kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(count))
        return count.value
    return len(os.listdir("/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"))


@contextmanager
def _check_failed_open(monkeypatch, phase, primary, *, prepare_sql=None):
    original = sqlite_pool.open_budgeted_sqlite
    opened = []

    def tracked_open(path, target=None, *, timeout=5.0, uri=False, before_connect=None, factory=sqlite3.Connection):
        physical = original(path, target, timeout=timeout, uri=uri, before_connect=before_connect, factory=factory)
        probe = _OpeningConnection(physical, phase, primary)
        opened.append(probe)
        assert physical._capacity_ticket.state == "open"
        if prepare_sql:
            physical.execute(prepare_sql)
        return probe

    gc.collect()
    collected_before = _collected()
    budget_before = sqlite_pool._CAPACITY.snapshot()
    fds_before = _fd_count()
    try:
        with monkeypatch.context() as opening:
            opening.setattr(sqlite_pool, "open_budgeted_sqlite", tracked_open)
            yield opened
        probe, = opened
        # 持有强引用，先检查物理关闭和 FD，GC 无法让遗漏 close 的实现通过。
        assert probe.close_calls == 1
        assert sqlite_pool.physical_sqlite_close_confirmed(probe.physical)
        assert probe.physical._capacity_ticket is None
        assert not probe.physical._capacity_finalizer.alive
        assert sqlite_pool._CAPACITY.snapshot() == budget_before
        assert _fd_count() == fds_before
        assert _collected() == collected_before
    finally:
        for probe in opened:
            if not sqlite_pool.physical_sqlite_close_confirmed(probe.physical):
                probe.physical.close()


@pytest.mark.parametrize("identity", [
    OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_v7"),
    OwnerIdentity.provider_group("feishu", "oc_v7"),
], ids=["tui", "feishu-user", "feishu-group"])
@pytest.mark.parametrize("error_type", [sqlite3.OperationalError, _Interrupted])
def test_receipt_index_create_error_releases_connection(tmp_path, monkeypatch, identity, error_type):
    owner = resolve_owner_home_location(tmp_path, identity)
    workspace = runtime_paths_for_agent(default_agent_config(), tmp_path, owner)["gateway_workspace"]
    paths = gateway_paths_from_root(workspace)
    assert paths.root.is_relative_to(owner.owner_home_dir)
    (paths.root / "archive").mkdir(parents=True)
    primary = error_type("receipt table")
    with _check_failed_open(monkeypatch, owner_retention._RECEIPT_TABLE_SQL, primary):
        with pytest.raises(error_type) as caught:
            owner_retention._receipt_index(paths, writable=True)
        assert caught.value is primary


@pytest.mark.parametrize("phase", ["PRAGMA query_only=ON", "BEGIN"])
@pytest.mark.parametrize("error_type", [sqlite3.OperationalError, _Interrupted])
def test_retire_snapshot_errors_release_connection(tmp_path, monkeypatch, phase, error_type):
    with closing(sqlite3.connect(runtime_db_path(tmp_path))) as db:
        db.execute("CREATE TABLE source(id INTEGER PRIMARY KEY)")
    primary = error_type(phase)
    with _check_failed_open(monkeypatch, phase, primary):
        if error_type is _Interrupted:
            with pytest.raises(_Interrupted) as caught:
                tool_output_index_segments._open_retire_runtime_db(tmp_path)
            assert caught.value is primary
        else:
            assert tool_output_index_segments._open_retire_runtime_db(tmp_path) == (None, True)


def test_sqlite_readonly_ddl_preserves_native_error(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    (paths.root / "archive").mkdir(parents=True)
    with _check_failed_open(monkeypatch, None, None, prepare_sql="PRAGMA query_only=ON") as opened:
        with pytest.raises(sqlite3.OperationalError) as caught:
            owner_retention._receipt_index(paths, writable=True)
        assert caught.value is opened[0].sqlite_error
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
    with closing(owner_retention._receipt_index(paths, writable=True)) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (0,)


def test_sqlite_duplicate_begin_preserves_unreadable_result(tmp_path, monkeypatch):
    runtime_db_path(tmp_path).touch()
    with _check_failed_open(monkeypatch, None, None, prepare_sql="BEGIN") as opened:
        assert tool_output_index_segments._open_retire_runtime_db(tmp_path) == (None, True)
        assert opened[0].sqlite_error.sqlite_errorcode == sqlite3.SQLITE_ERROR
        assert "within a transaction" in str(opened[0].sqlite_error)
    db, unreadable = tool_output_index_segments._open_retire_runtime_db(tmp_path)
    assert not unreadable
    with closing(db):
        assert db.in_transaction


def _open_rows(tmp_path, store):
    memory = tmp_path / "memory.jsonl"
    if store == "tombstone":
        index = StorageTombstoneIndex(memory, "local/main")
    elif store == "memory_read":
        index = MemoryReadIndex(memory)
    elif store == "scheduler_history":
        index = SchedulerHistoryIndex(tmp_path / "history.jsonl", {}, None, read_only=True)
    elif store == "owner_activity":
        return OwnerActivityIndex(tmp_path / "activity.sqlite3")._connect
    elif store == "session_lock":
        path = tmp_path / "session.sqlite3"
        path.touch()
        return SessionLockStore(path, read_only=True)._connect
    else:
        assert store == "llm_records"

        def enter_database():
            with gap158_w1_llm_records._database(tmp_path):
                pytest.fail("初始化失败后仍移交了连接")
        return enter_database
    index.path.touch(mode=0o600)
    return index._connect


@pytest.mark.parametrize("store", [
    pytest.param("tombstone", marks=pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="需要 dir_fd")),
    "memory_read", "scheduler_history", "owner_activity", "session_lock", "llm_records",
])
def test_row_factory_interruption_releases_connection(tmp_path, monkeypatch, store):
    open_rows = _open_rows(tmp_path, store)
    primary = _Interrupted(store)
    with _check_failed_open(monkeypatch, "row_factory", primary):
        with pytest.raises(_Interrupted) as caught:
            open_rows()
        assert caught.value is primary


@pytest.mark.skipif(os.name == "nt", reason="验证 POSIX 父目录描述符关闭失败")
@pytest.mark.parametrize("store", ["tombstone", "datasource"])
@pytest.mark.parametrize("first_failure", ["descriptor", "initialization"])
def test_parent_fd_error_before_handoff_releases_connection(tmp_path, monkeypatch, store, first_failure):
    interrupted = _Interrupted("initialization")
    if store == "tombstone":
        from agent_py_agent.agent.memory_store import storage_tombstone_index as module
        opener = _open_rows(tmp_path, store)
    else:
        module = datasource_store
        path = tmp_path / "source.sqlite3"
        path.touch(mode=0o600)
        spec = module.DatasourceConnectionSpec("source", "sqlite", "source", database_path=str(path))
        def opener():
            return module.open_sqlite(spec)

        if first_failure == "initialization":
            initial_state = module._sqlite_directory_state
            checked = False

            def interrupt_recheck(path):
                nonlocal checked
                if checked:
                    raise interrupted
                checked = True
                return initial_state(path)

            monkeypatch.setattr(module, "_sqlite_directory_state", interrupt_recheck)

    directory_fd = None
    acquire, release = module.open_directory_beneath, os.close
    close_error = OSError("release verification descriptor")

    def capture_directory(root, parts, *, require_dir_fd=False):
        nonlocal directory_fd
        fd = acquire(root, parts, require_dir_fd=require_dir_fd)
        if require_dir_fd:
            directory_fd = fd
        return fd

    def fail_directory_close(fd):
        nonlocal directory_fd
        release(fd)
        if fd == directory_fd:
            directory_fd = None
            raise close_error

    monkeypatch.setattr(module, "open_directory_beneath", capture_directory)
    monkeypatch.setattr(os, "close", fail_directory_close)
    phase = "row_factory" if first_failure == "initialization" and store == "tombstone" else None
    primary = interrupted if first_failure == "initialization" else close_error
    with _check_failed_open(monkeypatch, phase, interrupted):
        with pytest.raises(type(primary)) as caught:
            opener()
        assert caught.value is primary
        assert directory_fd is None


def test_successful_handoff_keeps_both_connections_usable(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    (paths.root / "archive").mkdir(parents=True)
    with closing(owner_retention._receipt_index(paths, writable=True)) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (0,)
    assert tool_output_index_segments._open_retire_runtime_db(tmp_path) == (None, False)
    runtime_db_path(tmp_path).touch()
    db, unreadable = tool_output_index_segments._open_retire_runtime_db(tmp_path)
    assert not unreadable
    with closing(db):
        assert db.in_transaction and db.execute("PRAGMA query_only").fetchone() == (1,)
