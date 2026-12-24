"""在临时库上验证无出生时间平台的逻辑代际和两条维护通道。"""
from __future__ import annotations

import os
import random
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.common.runtime_launch_paths import RuntimeLayout
from agent_py_agent.agent.common.runtime_process_discovery import FenceResult
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.memory_store import retention_scan, retention_scan_budget
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state, owner_state
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_storage_enabled import _legacy_short_body


def _without_birth(monkeypatch, *targets):
    # 仅去掉目标的可选 stat 字段，不改变底层文件或其它元数据。
    stat, lstat = Path.stat, Path.lstat

    class View:
        def __init__(self, info):
            self.info = info

        def __getattr__(self, key):
            if key in ("st_birthtime_ns", "st_birthtime"):
                raise AttributeError(key)
            return getattr(self.info, key)

    def observe(path, **kw):
        info = stat(path, **kw)
        return View(info) if path in targets else info

    def observe_leaf(path):
        info = lstat(path)
        return View(info) if path in targets else info

    monkeypatch.setattr(Path, "stat", observe)
    monkeypatch.setattr(Path, "lstat", observe_leaf)
    for path in targets:
        for info in (path.stat(), path.lstat()):
            assert not hasattr(info, "st_birthtime") and not hasattr(info, "st_birthtime_ns")


def _owner(tmp_path, monkeypatch, feishu, *, publish=True):
    home = ensure_my_agent_home(tmp_path.resolve() / "sample")
    main = root = home.owner_home_dir
    if feishu:
        root = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "sample")).home_dir
    for folder in dict.fromkeys((main, root)):
        path = folder / "runtime.db"
        with RuntimeRepository(path).transaction():
            pass
        assert raise_storage_generation(path)
    if publish:
        path = root / core_state.MAINTENANCE.sources[0].pattern
        write_private_json_file_atomic(path, {"sample": 1})
        assert owner_state.activate(root, core_state.MAINTENANCE, ready=True).state == "imported"
    layout = RuntimeLayout(home.root / "runtime-example", home.root)

    def inventory(current, *, inventory_factory):
        assert current is layout and inventory_factory is bodies.HostInventory
        return FenceResult("ready")

    monkeypatch.setattr(bodies, "discover_runtime_processes", inventory)
    return root, layout


def _store(root, name):
    return LocalStore(root / f"workspace/runtime/workspaces/{name}/local_store/local.db")


def _row(store, i, status="done", **extra):
    row = store.upsert_record(source_type="gateway_request", source_id=f"s{i}", title=f"item{i}",
                              content=f"sample{i}", metadata={"run_id": f"g{i}", "status": status, **extra})
    return _legacy_short_body(store, row)[0]


def _source(root, item):
    thread = ConversationThread("sample", "sample", metadata={"source_ref": item.id})
    write_private_json_file_atomic(root / "conversations/threads/sample.json", thread.to_dict())


def _project(store, cutoff, refs=(), remove=0):
    for _ in range(64):
        page = store.prune_derived_records(before=cutoff, protected_refs=refs, max_scan=256, max_delete=remove)
        assert page["scanned"] <= 256
        yield page
        if not page["partial"]:
            assert page["cursor"]["phase"] == "complete"
            return
    pytest.fail("投影没有收敛")


@pytest.mark.parametrize("feishu", [False, True])
def test_reference_pages_keep_the_published_batch(tmp_path, monkeypatch, feishu):
    # 验证引用批次复用，分页由条目数触发，不让计时抢先截断。
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_MS", 60_000)
    # 真实核验仍执行，只在重验开始时先收一片条目预算，确保重新发布至少需要两片。
    verify = retention_scan._PinProjection._verify

    def paged(view):
        if view.published:
            yield view.budget.max_entries
        yield from verify(view)

    monkeypatch.setattr(retention_scan._PinProjection, "_verify", paged)
    for linux in (False, True):
        with monkeypatch.context() as step:
            root, layout = _owner(tmp_path / str(linux), step, feishu)
            store = _store(root, "one")
            eligible, pinned = _row(store, 0), _row(store, 1)
            _source(root, pinned)
            assert bodies.activate_workspace(root, store, layout=layout)["state"] == "active"
            if linux:
                _without_birth(step, root, root / "runtime.db", root / owner_state._FILE, store.db_path)
            # 热来源不允许跨调用使用，即使代际相同。两个分支等同一真实冷却窗口。
            time.sleep(cache_freshness.CACHE_TRUST_AGE_SECONDS + 0.1)
            now = datetime.now(UTC) + timedelta(days=8)
            ticket = store._short_body_ticket
            pending = ready = retired = 0
            for _ in range(24):
                work = bodies.WorkspacePass(layout=layout)
                if work.check(root) == "references_pending":
                    continue
                assert work.selected == store.db_path
                ready += 1
                ticket.pin_batch = work.batch
                result = bodies.retire_owner_short_bodies(root, store, now=now)
                pending += result["state"] == "references_pending"
                retired += result.get("counts", {}).get("retired", 0)
                if result["state"] == "complete":
                    break
            assert (ready, pending, retired) == (1, 0, 1)
            assert ticket.pin_batch is work.batch
            assert not store._content_file(eligible.id).exists() and store._content_file(pinned.id).is_file()


def test_no_ticket_never_reuses_an_unstamped_root(tmp_path, monkeypatch):
    root, _ = _owner(tmp_path, monkeypatch, False, publish=False)
    _without_birth(monkeypatch, root)
    assert bodies._pin_batch(root) is not bodies._pin_batch(root)


def test_owner_writes_advance_without_changing_generation(tmp_path, monkeypatch):
    root, _ = _owner(tmp_path, monkeypatch, False)
    _without_birth(monkeypatch, root)
    token = bodies._pin_batch(root)
    path = root / core_state.MAINTENANCE.sources[0].pattern
    core_state.route(path, core_state.MAINTENANCE).publish({"sample": 2})
    write_private_json_file_atomic(root / "sample.json", {"sample": 2})
    assert bodies._pin_batch(root) is token


def test_same_physical_keys_need_logical_continuity(tmp_path, monkeypatch):
    # 两个正常发布的户和两次正常提交提供快照；只将读到的逻辑代际送入同一内存比较。
    root, _ = _owner(tmp_path / "one", monkeypatch, False)
    other, _ = _owner(tmp_path / "two", monkeypatch, False)
    _without_birth(monkeypatch, root)
    first = bodies._pin_batch(root)
    assert bodies._pin_batch(root) is first
    earlier = bodies._pin_owner_stamp(root)
    path = root / core_state.MAINTENANCE.sources[0].pattern
    core_state.route(path, core_state.MAINTENANCE).publish({"sample": 2})
    later = bodies._pin_owner_stamp(root)
    different = bodies._pin_owner_stamp(other)
    assert earlier[0] == later[0] != different[0] and earlier[1] < later[1]
    assert bodies._pin_batch(root) is first
    for stamp in (earlier, different, None, None):
        monkeypatch.setattr(bodies, "_pin_owner_stamp", lambda *args: stamp)
        current = bodies._pin_batch(root)
        assert current is not first
        first = current


@pytest.mark.parametrize("linux", [False, True])
@pytest.mark.parametrize("change", ["pid", "thread"])
def test_lifetime_change_forgets_both_views(tmp_path, monkeypatch, linux, change):
    root, _ = _owner(tmp_path, monkeypatch, False)
    store = _store(root, "one")
    _row(store, 0)
    if linux:
        _without_birth(monkeypatch, root, store.db_path)
    token = bodies._pin_batch(root)
    list(_project(store, time.time()))
    assert bodies._pin_batch(root) is token and store.db_path in records._derived_windows.by_db
    if change == "thread":
        monkeypatch.setattr(bodies, "_PIN_BATCHES", SimpleNamespace())
        monkeypatch.setattr(records, "_derived_windows", SimpleNamespace())
    else:
        class NextProcess:
            getpid = staticmethod(lambda: os.getpid() + 1)

            def __getattr__(self, name):
                return getattr(os, name)

        for module in (bodies, records):
            monkeypatch.setattr(module, "os", NextProcess())
    assert bodies._pin_batch(root) is not token
    result = store.prune_derived_records(before=time.time() + 60, max_scan=1, max_delete=0, protected_refs=())
    assert result["cursor"]["phase"] == "reset"


class _Rows(list):
    """只读查询结果替身：可逐行迭代，也可 fetchone。"""

    def fetchone(self):
        return self[0] if self else None


class _Snapshot:
    """纯内存只读标量；不改写已发表的元数据、游标、触发器或脏队列。"""

    def __init__(self, *, db="a" * 32, local="1", schema=1, epoch=3, dirty=False):
        self.values = {"events_db_identity": db, "local_db_epoch": local, "derived_scan_epoch": str(epoch)}
        self.schema, self.dirty = schema, dirty

    def execute(self, sql, args=()):
        if sql == "PRAGMA schema_version":
            row = (self.schema,)
        elif "sqlite_schema" in sql:
            # 488 起 K2a 布局按 main.sqlite_schema 逐行核对；替身库没有任何 K2a 对象（空布局）。
            return _Rows()
        elif "FROM maintenance_derived_dirty" in sql:
            row = (1,) if self.dirty else None
        else:
            assert sql.startswith("SELECT value FROM metadata")
            row = (self.values[args[0] if args else "derived_scan_epoch"],)
        return SimpleNamespace(fetchone=lambda: row)


def _window(snapshot, *, birth=None, job=None):
    stamp = SimpleNamespace(st_dev=2, st_ino=17)
    if birth is not None:
        stamp.st_birthtime_ns = birth
    store = SimpleNamespace(db_path=SimpleNamespace(stat=lambda: stamp))
    return records._derived_window(store, snapshot, job or {"epoch": 3, "position": 20})


@pytest.mark.parametrize("value", [None, "", "0", "-1", "one", "01", "1.0"])
def test_no_local_epoch_no_witness(value):
    assert not _window(_Snapshot(local=value)).identity


@pytest.mark.parametrize("birth", [None, 17])
def test_logical_db_and_older_cursor_are_checked_even_with_same_stat(birth):
    first = _window(_Snapshot(), birth=birth)
    assert first.identity
    for change in ({"db": "b" * 32}, {"db": ""}, {"schema": 2}, {"epoch": 2}, {"epoch": 4}):
        db = _Snapshot(**change)
        assert not _window(db, birth=birth).continues(first, first.cursor, db)
    previous = {"epoch": 3, "position": 19}
    db = _Snapshot()
    assert not _window(db, birth=birth, job=previous).continues(first, previous, db)
    assert not _window(db, birth=18).continues(first, first.cursor, db)
    if birth is None:
        assert not _window(_Snapshot(local="2")).continues(first, first.cursor, db)
    changed = _Snapshot(epoch=4, dirty=True)
    assert _window(changed, birth=birth).continues(first, first.cursor, changed)


def _populate(store, count):
    with store.connection_batch():
        for i in range(count):
            store.upsert_record(source_type="note", source_id=f"pad{i}", title="sample", content="padding")


def test_large_window_reopens_then_expires_or_loses_cutoff_progress(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "local.db")
    _without_birth(monkeypatch, store.db_path)
    _populate(store, 257)
    start = time.time()
    list(_project(store, start))
    _row(store, 1)
    assert list(_project(store, start + 60))[0]["cursor"]["phase"] == "delete"
    for cutoff in (start + 60, start, start + 31 * 86400):
        assert list(_project(store, cutoff))[0]["cursor"]["phase"] == "reset"


@pytest.mark.parametrize("seed", range(32))
def test_linux_reused_decisions_remain_a_subset(tmp_path, monkeypatch, seed):
    root, layout = _owner(tmp_path, monkeypatch, bool(seed % 2))
    stores = _store(root, "one"), _store(root, "two")
    _without_birth(monkeypatch, root, *(store.db_path for store in stores))
    cutoff = time.time() + 86400
    rows = []
    for store in stores:
        with store.connection_batch():
            rows.append([_row(store, i, "running" if i in (1, 3) else "done") for i in range(10)])
        _populate(store, 257)
    list(_project(stores[0], cutoff, [rows[0][7].id]))
    pinned = rows[0][6]
    _source(root, pinned)
    changes = random.Random(seed)
    updates = [(i, changes.choice(["running", "done"]), f"g{changes.randrange(1, 10)}") for i in range(8, 10)]
    retired, deleted = [], []
    for store, items in zip(stores, rows, strict=True):
        _row(store, 1)
        _row(store, 2, "running")
        _row(store, 4, task_id="g3")
        for i, status, parent in updates:
            _row(store, i, status, parent_id=parent)
        pages = list(_project(store, cutoff + 60, [pinned.id]))
        assert pages[0]["cursor"]["phase"] == ("delete" if store is stores[0] else "scan")
        assert bodies.activate_workspace(root, store, layout=layout)["state"] == "active"
        for _ in range(64):
            result = bodies.retire_owner_short_bodies(root, store, now=datetime.now(UTC) + timedelta(days=8))
            if result["state"] == "complete":
                break
        assert result["state"] == "complete"
        retired.append({row.id for row in items if not store._content_file(row.id).exists()})
        pages = list(_project(store, cutoff + 120, [pinned.id], remove=256))
        assert all(page["cursor"]["phase"] not in {"reset", "scan"} for page in pages)
        removed = {key for page in pages for key in page["deleted_ids"]}
        assert removed == {row.id for row in items if store.get_record(row.id) is None}
        deleted.append(removed)
    for actual, fresh in (retired, deleted):
        assert rows[0][0].id in actual and actual <= fresh
        assert actual.isdisjoint(rows[0][i].id for i in (1, 2, 3, 4, 6, 7))
