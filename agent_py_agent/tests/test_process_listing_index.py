"""只操作单个临时 owner 的普通记录；不探测系统进程或联系外部服务。"""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import process_session_store as storage
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_process_session_store import _running


@pytest.fixture(params=["local", "feishu"])
def listing(tmp_path, request):
    identity = (OwnerIdentity.local_main() if request.param == "local"
                else OwnerIdentity.provider_user("feishu", "ou_fixture"))
    owner = resolve_owner_home(tmp_path, identity)
    home = owner.home_dir
    home.mkdir(parents=True, exist_ok=True)
    store = storage.ProcessSessionStore(storage.process_session_store_root(home, home))
    target = dict(store_root=str(home / "conversations"), thread_id="thread-a", task_id="one", run_id="run-a")
    done = dict(status="exited", finished_at=4.0, exit_code=0)

    def put(sid, **fields):
        record = _running(sid, **fields)
        record["execution_scope"]["owner_home"] = str(home)
        record["access_scope"].update(owner_home=str(home), owner_id=owner.owner_id)
        return store.write(record)

    put("bg-first", completion_target=target)
    put("bg-last", completion_target={**target, "task_id": "two"}, **done)
    put("bg-quiet", completion_target=target, completion_notice_id="delivered", **done)
    put("bg-plain", **done)
    return store, home, put


def _full(store):
    records, errors = storage.ProcessSessionTransaction(store.root).list_records()
    assert not errors
    return records


def _compare_pending(store):
    expected = [r for r in _full(store) if r["completion_target"] and not r["completion_notice_id"]]
    for task in ("", "one", "two", "unknown"):
        report = store.list_pending_completion_records_report(task_id=task)
        assert not report.load_errors
        assert report.records == [r for r in expected if not task or r["completion_target"]["task_id"] == task]


def test_pending_index_validates_candidates_without_listing(listing, monkeypatch):
    store, _, put = listing
    assert store.list_projection_current()
    assert store.list_records() == (_full(store), [])
    scans = []
    original = os.scandir

    def counted(root):
        scans.append(root)
        return original(root)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "os", SimpleNamespace(**{**vars(os), "scandir": counted}))
        for task, expected in (("", ["bg-first", "bg-last"]), ("one", ["bg-first"]), ("unknown", [])):
            report = store.list_pending_completion_records_report(task_id=task)
            assert not report.load_errors and [r["session_id"] for r in report.records] == expected
        assert not scans
    _compare_pending(store)
    put("bg-added", completion_target=_full(store)[0]["completion_target"])
    _compare_pending(store)
    # 普通记录原位更新不改变目录代次；摘要失配必须退回读取当前正文。
    path = store.record_path("bg-first")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["command"] = "updated"
    path.write_text(json.dumps(record), encoding="utf-8")
    _compare_pending(store)
    moved = path.rename(path.with_suffix(".saved"))
    _compare_pending(store)
    moved.rename(path)
    store.record_path("bg-last").unlink()
    _compare_pending(store)


def test_pending_defers_uninstalled_commit(listing):
    store, _, _ = listing
    marker = store.root / storage._REDO_FILE
    marker.write_text("{}", encoding="utf-8")
    report = store.list_pending_completion_records_report()
    assert not report.records and report.load_errors[0]["error_code"] == "PROCESS_SESSION_AUTHORITY_UNREADABLE"
    assert marker.exists()


def test_active_projection_only_copies_nonterminal_records(listing, monkeypatch):
    store, _, put = listing
    put("bg-second")
    old = time.time() - 10
    os.utime(store.root, (old, old))
    expected = [r for r in _full(store) if r["status"] not in storage.PROCESS_TERMINAL_STATUSES]
    copied, clone = [], storage.deepcopy

    def count(record):
        copied.append(record["session_id"])
        return clone(record)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "deepcopy", count)
        for _ in range(2):
            copied.clear()
            records, errors = store.list_records(active_only=True)
            assert not errors and records == expected
            assert copied == [r["session_id"] for r in expected]
            records[0]["execution_scope"]["run_id"] = "changed"
    assert store.list_records() == (_full(store), [])
    store.record_path("bg-first").unlink()
    assert store.list_records(active_only=True) == (expected[1:], [])


@pytest.mark.skipif(not storage._STAT_BY_DIR_FD, reason="requires directory-relative metadata")
def test_single_listing_fd_and_view_equivalence(listing, monkeypatch):
    from agent_py_agent.agent.conversation import background_process_view as view

    store, home, _ = listing
    monkeypatch.setattr(view, "_managed_instance_still_live", lambda *_: True)
    expected = _full(store)
    original, observed = os.stat, []

    def count(path, *args, **kwargs):
        if str(path).endswith(".json") and kwargs.get("dir_fd") is not None:
            observed.append((kwargs["dir_fd"], kwargs.get("follow_symlinks")))
        return original(path, *args, **kwargs)

    def check():
        assert len(observed) >= len(expected)
        assert len({fd for fd, _ in observed}) == 1 and all(follow is False for _, follow in observed)
        observed.clear()

    proxy = SimpleNamespace(**{**vars(os), "stat": count})
    monkeypatch.setattr(storage, "os", proxy)
    monkeypatch.setattr(view, "os", proxy)
    assert store.list_records() == (expected, [])
    check()
    for _ in range(2):
        result = view.list_background_processes(home, active_only=True)
        assert result["projection_ok"] and result["total"] == len(expected)
        assert [row["session_id"] for row in result["items"]] == ["bg-first", "bg-last"]
        check()


def test_deadline_keeps_verified_files_not_partial_projection(listing, monkeypatch):
    store, _, _ = listing
    expected = _full(store)
    old = time.time() - 10
    for record in expected:
        os.utime(store.record_path(record["session_id"]), (old, old))
    os.utime(store.root, (old, old))
    clock, reads = [0.0], []
    original = storage.read_process_record

    def read(root, sid):
        clock[0] += 0.02
        reads.append(sid)
        return original(root, sid)

    monkeypatch.setattr(storage, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(storage, "read_process_record", read)
    for count in range(1, len(expected) + 1):
        rows, errors = store._scan_records_projection(scan_budget={"max_ms": 10})
        assert not rows and errors[0]["reason"] == "deadline"
        assert storage._lookup_process_records_projection(store.root) is None
        saved = storage._process_record_files(store.root)
        assert saved.validated_at == 0 and len(saved.entries) == count
    assert store._scan_records_projection(scan_budget={"max_ms": 10}) == (expected, [])
    assert reads == [r["session_id"] for r in expected]
    assert storage._process_record_files(store.root).validated_at > 0


def test_pending_commit_defers_all_projected_reads_without_installation(listing):
    from agent_py_agent.agent.tooling import process_session_commit as commits

    store, _, _ = listing
    before = _full(store)[0]
    entry = {"before_digest": commits._record_digest(before),
             "record": {**before, "revision": before["revision"] + 1, "stop_requested": True}}
    redo = {"schema": commits._REDO_SCHEMA, "transaction_id": "a" * 32, "entries": [entry]}
    marker = store.root / storage._REDO_FILE
    marker.write_text(json.dumps(redo), encoding="utf-8")
    for task in ("", "one"):
        report = store.list_pending_completion_records_report(task_id=task)
        assert not report.records and report.load_errors[0]["transaction_id"] == redo["transaction_id"]
    for active_only in (False, True):
        rows, errors = store.list_records(active_only=active_only)
        assert not rows and errors[0]["transaction_id"] == redo["transaction_id"]
    assert json.loads(marker.read_text(encoding="utf-8")) == redo
    assert _full(store)[0] == before


@pytest.mark.parametrize("change", ["unpublished", "inplace", "deferred"])
def test_pending_index_validation_horizon(listing, monkeypatch, change):
    store, _, put = listing
    running = put("bg-new")
    stamp = storage._process_list_stamp(store.root)
    monkeypatch.setattr(storage, "_process_list_stamp", lambda root: stamp)
    now = [time.time()]
    monkeypatch.setattr(storage, "time", SimpleNamespace(**{**vars(time), "time": lambda: now[0]}))
    records, errors = store.list_records()
    assert not errors and store.list_projection_current()
    target = records[0]["completion_target"]
    if change == "inplace":
        record = dict(running, completion_target=target, status="exited", finished_at=4.0, exit_code=0)
        store.record_path("bg-new").write_text(json.dumps(record), encoding="utf-8")
    else:
        def defer(*args, **kwargs):
            if change == "deferred":
                raise storage.sqlite3.OperationalError("publication deferred")

        monkeypatch.setattr(storage, "publish_process_list", defer)
        put("bg-added", completion_target=target)
    if change != "deferred":
        now[0] += 59.0
        store.list_pending_completion_records_report()
        now[0] += 1.0
    # 过期后首读和后续按任务过滤都不能再信漏项的旧索引；已知发表失败则不等超时。
    _compare_pending(store)
    assert storage._process_record_files(store.root).validated_at == now[0]


def test_pending_index_requires_initial_validation(listing, monkeypatch):
    store, _, _ = listing
    scans = []

    def counted(root):
        scans.append(root)
        return os.scandir(root)

    monkeypatch.setattr(storage, "os", SimpleNamespace(**{**vars(os), "scandir": counted}))
    for _ in range(2):
        report = store.list_pending_completion_records_report()
        assert not report.load_errors and len(report.records) == 2
    assert scans == [store.root]


@pytest.mark.parametrize("changed", ["bg-first", "bg-last"])
def test_deadline_carries_only_unvisited_tail(listing, monkeypatch, changed):
    store, _, _ = listing
    old = time.time() - 10
    for record in _full(store):
        os.utime(store.record_path(record["session_id"]), (old, old))
    assert not store.list_records()[1]
    previous = storage._process_record_files(store.root)
    path = store.record_path(changed)
    assert path.name in previous.entries
    path.write_text("broken", encoding="utf-8")
    clock = [0.0]
    original = storage.read_process_record

    def read(root, sid):
        if sid == changed:
            clock[0] += 0.02
        return original(root, sid)

    monkeypatch.setattr(storage, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(storage, "read_process_record", read)
    rows, errors = store._scan_records_projection(scan_budget={"max_ms": 10})
    assert not rows and errors[0]["reason"] == "deadline"
    saved = storage._process_record_files(store.root)
    assert saved.validated_at == previous.validated_at
    assert saved.entries == {k: v for k, v in previous.entries.items() if k != path.name}


def test_pending_warm_projection_without_current_index(listing, monkeypatch):
    store, _, _ = listing
    old = time.time() - 10
    os.utime(store.root, (old, old))
    assert not store.list_projection_current()
    rows, errors = store.list_records()
    assert not errors
    expected = [r for r in rows if storage._completion_pending(r)]
    scans = []

    def counted(root):
        scans.append(root)
        return os.scandir(root)

    monkeypatch.setattr(storage, "os", SimpleNamespace(**{**vars(os), "scandir": counted}))
    for _ in range(2):
        report = store.list_pending_completion_records_report()
        assert not report.load_errors and report.records == expected
        report.records[0]["completion_target"].clear()
    assert not scans
    assert store._load_records_projection_cached(pending_only=True)[0] == tuple(expected)


@pytest.mark.skipif(not storage._STAT_BY_DIR_FD, reason="requires directory-relative metadata")
@pytest.mark.parametrize("cut", [False, True])
def test_discard_unmatched_directory_metadata(listing, monkeypatch, cut):
    store, _, _ = listing
    old = time.time() - 10
    for record in _full(store):
        os.utime(store.record_path(record["session_id"]), (old, old))
    clock = [0.0]
    original = storage.read_process_record

    def read(root, sid):
        if cut:
            clock[0] += 0.02
        return original(root, sid)

    # 仅模拟 fstat 返回不一致的元数据，目录和文件始终不变。
    mismatch = SimpleNamespace(st_dev=-1, st_ino=-1)
    monkeypatch.setattr(storage, "os", SimpleNamespace(**{**vars(os), "fstat": lambda _: mismatch}))
    monkeypatch.setattr(storage, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(storage, "read_process_record", read)
    rows, errors = store._scan_records_projection(scan_budget={"max_ms": 10})
    assert str(store.root) not in storage._PROCESS_RECORD_FILES_CACHE
    assert not rows and errors[0]["reason"] == ("deadline" if cut else "directory_changed")
