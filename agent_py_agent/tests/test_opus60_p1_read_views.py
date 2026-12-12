"""60-TUI 1.1/1.2/1.3/1.8 回归：纯读快照视图、读纯度拦截器、无锁展示读、3.14t 热路径。

现场：/status 与名册读取在请求线程里同步扫目录、取独占锁并建 .lock 旁车，121/128 个 HTTP 工人被拖住；
刷新被卡住时读者必须拿到旧快照（state=stale）而不是排队。
"""

from __future__ import annotations

import builtins
import io
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.concurrency import lock_order
from agent_py_agent.agent.gateway_parts import business_api, read_views, status_rendering
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts.read_views import ReadView, directory_stamp
from agent_py_agent.tests._gateway_status_sampling import running_status_reader
from agent_py_agent.tests.gateway_projections import publish_inline
from agent_py_agent.tests.test_gateway_admission_wait import _paths

fcntl = pytest.importorskip("fcntl")


def test_view_publication_can_advance_during_worker_start(tmp_path, monkeypatch):
    view = ReadView("start-handshake", refresh_interval_seconds=2)
    start_entered = threading.Event()
    finish_start = threading.Event()
    published = threading.Event()
    real_start = threading.Thread.start

    def start(thread):
        if thread.name == "read-view-start-handshake":
            start_entered.set()
            assert finish_start.wait(5)
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    receipts = []
    submit = threading.Thread(target=lambda: receipts.append(view.submit_owner_read("owner", lambda: "ready")))

    def publish():
        view.note_scope_write("scope", owner="owner", reference="accepted")
        published.set()

    writer = threading.Thread(target=publish)
    submit.start()
    try:
        assert start_entered.wait(2)
        writer.start()
        assert published.wait(2)
        assert view.write_references("owner", "scope")[1] == ("accepted",)
    finally:
        finish_start.set()
        submit.join(5)
        if writer.ident is not None:
            writer.join(5)
    assert receipts[0].result(timeout=2) == "ready"


# 类用途: 读纯度拦截器——只记录调用线程上的写打开、改名/删除/建目录、独占 flock 与 SQLite 打开。
class PurityRecorder:
    _WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def __init__(self, monkeypatch):
        self.events: list[tuple[str, str]] = []
        self.thread = threading.get_ident()
        self._active = False
        real_os_open, real_io_open, real_flock = os.open, io.open, fcntl.flock

        def os_open(path, flags, *args, **kwargs):
            if flags & self._WRITE_FLAGS:
                self._note("open-write", path)
            return real_os_open(path, flags, *args, **kwargs)

        def io_open(file, mode="r", *args, **kwargs):
            if isinstance(mode, str) and any(flag in mode for flag in "wax+"):
                self._note("open-write", file)
            return real_io_open(file, mode, *args, **kwargs)

        def flock(fd, operation):
            if operation & fcntl.LOCK_EX:
                self._note("flock-ex", fd)
            return real_flock(fd, operation)

        monkeypatch.setattr(os, "open", os_open)
        monkeypatch.setattr(io, "open", io_open)
        monkeypatch.setattr(builtins, "open", io_open)
        monkeypatch.setattr(fcntl, "flock", flock)
        for name in ("replace", "rename", "unlink", "mkdir", "rmdir"):
            monkeypatch.setattr(os, name, self._wrap(name, getattr(os, name)))
        real_connect = sqlite3.connect
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: (self._note("sqlite-connect", a[0] if a else ""),
                                                                 real_connect(*a, **k))[1])

    def _wrap(self, name, real):
        def wrapper(*args, **kwargs):
            self._note(name, args[0] if args else "")
            return real(*args, **kwargs)
        return wrapper

    def _note(self, kind, target):
        if self._active and threading.get_ident() == self.thread:
            self.events.append((kind, str(target)))

    def __enter__(self):
        self.events.clear()
        self._active = True
        return self

    def __exit__(self, *exc):
        self._active = False


@pytest.fixture
def purity(monkeypatch):
    return PurityRecorder(monkeypatch)


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ---------------------------------------------------------------------------- ReadView 核心


def test_ready_then_stale_while_refresher_is_blocked(tmp_path):
    view = ReadView("t", refresh_interval_seconds=60.0)
    marker = tmp_path / "src"
    marker.mkdir()
    state = {"value": 1}
    gate = threading.Event()
    gate.set()

    def build():
        gate.wait(10)
        return dict(state), "complete"

    snap, meta = view.read("s", build, stamp=lambda: directory_stamp(marker))
    assert snap.data == {"value": 1} and meta["state"] == "ready" and meta["generation"] >= 1
    gate.clear()  # 刷新线程从此卡死
    state["value"] = 2
    (marker / "new").write_text("x")
    started = time.monotonic()
    snap, meta = view.read("s", build, stamp=lambda: directory_stamp(marker))
    elapsed = time.monotonic() - started
    assert elapsed < 0.25, f"刷新卡死时读者等了 {elapsed:.3f}s"
    assert snap.data == {"value": 1} and meta["state"] == "stale"
    gate.set()
    assert _wait_until(lambda: view.read("s", build, stamp=lambda: directory_stamp(marker))[0].data == {"value": 2})


def test_blocked_refresher_latency_p99(tmp_path):
    view = ReadView("p99", refresh_interval_seconds=0.0)  # 每次读都过期
    gate = threading.Event()
    gate.set()
    view.read("s", lambda: (gate.wait(30) and {"n": 1}, "complete"))
    gate.clear()
    samples = []
    for _ in range(200):
        started = time.monotonic()
        snap, meta = view.read("s", lambda: (gate.wait(30) and {"n": 1}, "complete"))
        samples.append(time.monotonic() - started)
        assert snap.data == {"n": 1} and meta["state"] == "stale"
    gate.set()
    samples.sort()
    assert samples[int(len(samples) * 0.99) - 1] <= 0.1, samples[-5:]


def test_read_your_writes_only_for_the_writer(tmp_path):
    view = ReadView("ryw", refresh_interval_seconds=60.0)
    state = {"rows": ["a"]}
    gate = threading.Event()
    gate.set()

    def build():
        gate.wait(10)
        return list(state["rows"]), "complete"

    view.read("p\x1fs", build)
    state["rows"] = ["a", "b"]
    view.note_write("p\x1f", writer="tui-1")
    snap, meta = view.read("p\x1fs", build, reader="tui-1")
    assert snap.data == ["a", "b"] and meta["state"] == "ready" and meta["applied_seq"] >= 1
    # 刷新卡死时，非写者读者不等；写者自己的那次读最多等 READ_VIEW_WRITE_WAIT_SECONDS 后返回旧快照。
    gate.clear()
    state["rows"] = ["a", "b", "c"]
    view.note_write("p\x1f", writer="tui-1")
    started = time.monotonic()
    snap, meta = view.read("p\x1fs", build, reader="tui-2")
    assert time.monotonic() - started < 0.25 and snap.data == ["a", "b"] and meta["state"] == "stale"
    started = time.monotonic()
    snap, meta = view.read("p\x1fs", build, reader="tui-1")
    waited = time.monotonic() - started
    assert read_views.READ_VIEW_WRITE_WAIT_SECONDS - 0.1 <= waited < read_views.READ_VIEW_WRITE_WAIT_SECONDS + 1.0
    assert snap.data == ["a", "b"] and meta["state"] == "stale"
    gate.set()


def test_write_during_build_requeues_until_converged():
    view = ReadView("conv", refresh_interval_seconds=60.0)
    calls = []
    entered, release = threading.Event(), threading.Event()

    def build():
        calls.append(1)
        if len(calls) == 2:
            entered.set()
            release.wait(10)
        return len(calls), "complete"

    view.read("s", build)
    view.note_write("s")
    worker = threading.Thread(target=view.read, args=("s", build))
    worker.start()
    assert entered.wait(5)
    view.note_write("s")  # 构建进行中又来一次写
    release.set()
    worker.join(5)
    assert _wait_until(lambda: view._scopes["s"].snapshot.applied_seq >= view._scopes["s"].write_seq)
    assert len(calls) >= 3


def test_older_build_never_replaces_newer_snapshot():
    view = ReadView("order", refresh_interval_seconds=60.0)
    entry = view._scope("s", lambda: ("new", "complete"))
    slow_started, release = threading.Event(), threading.Event()

    def slow():
        slow_started.set()
        release.wait(10)
        return "old", "complete"

    entry.build = slow
    worker = threading.Thread(target=view._build_and_publish, args=(entry,), kwargs={"raise_errors": False, "export": False})
    worker.start()
    assert slow_started.wait(5)
    assert publish_inline(view, "s", lambda: ("new", "complete")).data == "new"
    release.set()
    worker.join(5)
    assert entry.snapshot.data == "new"


def test_build_failure_keeps_snapshot_and_reports_error():
    view = ReadView("fail", refresh_interval_seconds=0.0)
    view.read("s", lambda: ({"ok": 1}, "complete"))

    def broken():
        raise sqlite3.OperationalError("database is locked")

    assert _wait_until(lambda: view.read("s", broken)[1].get("error") == "OperationalError")
    snap, meta = view.read("s", broken)
    assert snap.data == {"ok": 1} and meta["error"] == "OperationalError"
    cold = ReadView("fail-cold", refresh_interval_seconds=60.0)
    snap, meta = cold.read("s", broken)
    assert snap is None and meta["state"] == "unavailable" and meta["error"] == "OperationalError"
    with pytest.raises(sqlite3.OperationalError):
        publish_inline(cold, "s", broken)


def test_export_is_atomic_bounded_and_seeds_a_cold_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(read_views, "READ_VIEW_EXPORT_MAX_FILES", 2)
    view = ReadView("exp", refresh_interval_seconds=60.0, export_dir=tmp_path)
    for index in range(4):
        assert _wait_until(lambda index=index: view.read(f"scope-{index}",
            lambda: ({"i": index}, "complete"))[0] is not None)
    assert not (tmp_path / "exp").exists()
    view.maintain(limit=4)
    export_dir = tmp_path / "exp"
    last = view._export_path("scope-3")
    assert _wait_until(lambda: last.is_file() and len(list(export_dir.glob("*.json"))) == 2)
    assert not list(export_dir.glob("*.tmp*"))
    payload = json.loads(last.read_bytes())
    assert payload["view"] == "exp" and payload["coverage"] == "complete" and "generation" in payload
    # 重启：新实例、刷新卡死，读者立刻拿到导出播种的旧快照。
    restarted = ReadView("exp", refresh_interval_seconds=60.0, export_dir=tmp_path)
    blocked = threading.Event()
    started = time.monotonic()
    snap, meta = restarted.read("scope-3", lambda: (blocked.wait(10), "complete"))
    assert time.monotonic() - started < 0.25
    assert snap.data == {"i": 3} and meta["state"] == "stale" and meta["coverage"] == "complete"
    blocked.set()


def test_corrupt_or_foreign_export_is_ignored(tmp_path):
    view = ReadView("bad", refresh_interval_seconds=60.0, export_dir=tmp_path)
    path = view._export_path("s")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{not json")
    gate = threading.Event()
    snap, meta = view.read("s", lambda: (gate.wait(10), "complete"))
    assert snap is None and meta["state"] == "initializing"
    gate.set()
    other = ReadView("bad", refresh_interval_seconds=60.0, export_dir=tmp_path)
    path.write_text(json.dumps({"view": "bad", "scope": "other", "data": 1}))
    gate2 = threading.Event()
    assert other.read("s", lambda: (gate2.wait(10), "complete"))[0] is None
    gate2.set()


# ---------------------------------------------------------------------------- /status 与读纯度


def test_status_counts_served_from_view_without_scanning_on_request_thread(tmp_path, monkeypatch, purity):
    paths = _paths(tmp_path)
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True)
    paths.state.write_text(json.dumps({"status": "running", "pid": os.getpid(), "started_at": time.time()}))
    (paths.inbox / "a.json").write_text("{}")
    sent = []
    handler = SimpleNamespace(_send_json=lambda status, body: sent.append((status, body)))
    server = SimpleNamespace(paths=paths)
    with running_status_reader(handler, server) as (refresh, read):
        def shows_count(count):
            read()
            body = sent[-1][1]
            return body["requests"].get("pending") == count and body["read_views"]["requests"]["state"] == "ready"

        assert _wait_until(lambda: shows_count(1))
        (paths.inbox / "b.json").write_text("{}")
        def applied():
            refresh()
            return shows_count(2)
        assert _wait_until(applied), "后台应发布新计数"
        scans = []
        real_scandir = os.scandir
        monkeypatch.setattr(os, "scandir", lambda path=".": (scans.append((threading.get_ident(), str(path))), real_scandir(path))[1])
        with purity:
            read()
        assert sent[-1][1]["requests"]["pending"] == 2
        assert not [scan for scan in scans if scan[0] == threading.get_ident() and "requests" in scan[1]]
        assert purity.events == [], purity.events


class _FakeStorage:
    def __init__(self, root):
        self.root = root
        self.threads_dir = root / "threads"
        self.session_tasks_dir = root / "session_tasks"
        self.background_claims_dir = root / "background_claims"
        self.guidance_dir = root / "guidance"
        self.wake_queue_dir = root / "wake_queue"
        self.wake_quarantine_dir = self.wake_queue_dir / "quarantine"
        for folder in (self.threads_dir, self.session_tasks_dir, self.background_claims_dir, self.guidance_dir,
                       self.wake_quarantine_dir):
            folder.mkdir(parents=True, exist_ok=True)


class _FakeService:
    def __init__(self, root):
        self.store = SimpleNamespace(storage=_FakeStorage(root), threads=self)
        self.revoked: set[str] = set()
        self.rows: list[dict] = []
        self.space_checks = []

    def current_roster_identity(self, agent_id, actor):
        return next((row for row in self.rows if row["agent_id"] == agent_id), None)

    def load_background_identity(self, thread_id, *, owner_id):
        assert owner_id == "owner-1"
        row = self.current_roster_identity(thread_id, None)
        return SimpleNamespace(space_id=row["space_id"]) if row else None

    def read_view_index_paths(self):
        return (self.store.storage.root / ".published-index",)

    def _space(self, space_id, actor):
        self.space_checks.append(space_id)
        if space_id in self.revoked:
            raise PermissionError("BUSINESS_ACCESS_DENIED")
        return {"space_id": space_id}


def _roster(tmp_path):
    service = _FakeService(tmp_path / "store")
    view = ReadView("business_roster", refresh_interval_seconds=60.0, export_dir=tmp_path / "gateway")
    services = SimpleNamespace(owner_id="owner-1", host=SimpleNamespace(business_read_view=view))
    service.services = services
    actor = SimpleNamespace(owner_id="owner-1", source_thread_id="tui-1")
    rows = [{"agent_id": "a1", "space_id": "sp-1"}, {"agent_id": "a2", "space_id": None}]
    service.rows = rows
    calls = []

    def call(params, projection_only):
        assert projection_only
        calls.append(1)
        return {"items": [dict(row) for row in rows], "next_cursor": None, "coverage": "complete", "quota": {}}
    return service, services, actor, rows, calls, call


def test_business_list_view_is_pure_revalidates_access_and_copies(tmp_path, purity):
    service, services, actor, rows, calls, call = _roster(tmp_path)
    params = {"limit": 50}
    first = business_api._business_view_call(services, service, "background_agents.list", params, actor, call)
    assert [row["agent_id"] for row in first["items"]] == ["a1", "a2"] and calls == [1]
    first["items"].clear()  # 调用方改返回值不能污染快照
    with purity:
        again = business_api._business_view_call(services, service, "background_agents.list", params, actor, call)
    assert [row["agent_id"] for row in again["items"]] == ["a1", "a2"] and calls == [1]
    assert purity.events == [], purity.events
    service.revoked.add("sp-1")
    with purity, pytest.raises(PermissionError):
        business_api._business_view_call(services, service, "background_agents.list", params, actor, call)
    assert purity.events == []
    # 外来游标不能越过发生范围/查询/快照世代核验。
    with pytest.raises(business_api.BusinessError, match="CURSOR_EXPIRED"):
        business_api._business_view_call(services, service, "background_agents.list", {"cursor": "c1"}, actor, call)
    assert calls == [1]
    assert not (service.store.storage.root / "read_views").exists(), "名册视图不往 owner 目录导出（配额计费）"


def test_scoped_roster_checks_the_same_space_once_and_rechecks_on_next_read(tmp_path, purity):
    service, services, actor, rows, _, call = _roster(tmp_path)
    rows[1]["space_id"] = "sp-1"
    params = {"limit": 50, "space_id": "sp-1"}
    with purity:
        current = business_api._business_view_call(services, service, "background_agents.list", params, actor, call)
    assert len(current["items"]) == 2
    assert service.space_checks == ["sp-1"]
    service.revoked.add("sp-1")
    with purity, pytest.raises(PermissionError):
        business_api._business_view_call(services, service, "background_agents.list", params, actor, call)
    assert service.space_checks == ["sp-1", "sp-1"]
    assert purity.events == []


def test_roster_space_gate_uses_canonical_space_and_both_original_acl_checks(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.business_access import BusinessActor, BusinessError
    from agent_py_agent.agent.conversation.business_spaces import BusinessSpaceService

    home = tmp_path / "owner"
    home.mkdir()
    spaces = BusinessSpaceService(home, owner_id="current-owner", enabled=True)
    owner = BusinessActor("current-owner", "current-session", spaces, lambda *_: True)
    space_id = spaces.create({"name": "原规范空间"}, actor=owner, idempotency_key="fixture-space-create")['space_id']
    space_views = []
    original_view = spaces.space_view

    def view(row, *, actor):
        space_views.append(row['space_id'])
        return original_view(row, actor=actor)

    monkeypatch.setattr(spaces, 'space_view', view)
    checked = []

    def authorize(action, facts):
        checked.append((action, facts))
        return True

    actor = BusinessActor("current-owner", "current-session", spaces, authorize)
    original = spaces.state_path.read_bytes()
    assert spaces.require_active_space_access(space_id, actor=actor) is None
    assert checked == [('spaces.get', {'owner_id': 'current-owner', 'space_id': space_id})] * 2
    assert space_views == []
    assert spaces.get(space_id, actor=owner)['space']['space_id'] == space_id
    assert space_views == [space_id, space_id], '原空间详情仍由自己的公开投影构建'

    decisions = iter((True, False))
    revoked = BusinessActor("current-owner", "current-session", spaces, lambda *_: next(decisions))
    foreign = BusinessActor("foreign-owner", "current-session", spaces, lambda *_: True)
    with pytest.raises(BusinessError, match='BUSINESS_ACCESS_DENIED'):
        spaces.require_active_space_access(space_id, actor=revoked)
    with pytest.raises(BusinessError, match='SPACE_SCOPE_MISMATCH'):
        spaces.require_active_space_access(space_id, actor=foreign)
    with pytest.raises(BusinessError, match='SPACE_NOT_FOUND'):
        spaces.require_active_space_access('missing-space', actor=owner)
    assert spaces.state_path.read_bytes() == original

    catalog = json.loads(spaces.state_path.read_bytes())
    catalog['spaces'][space_id]['state'] = 'archived'
    gateway_io.write_json_file_atomic(spaces.state_path, catalog)
    with pytest.raises(BusinessError, match='RESOURCE_NOT_FOUND'):
        spaces.require_active_space_access(space_id, actor=owner)

    spaces.state_path.write_text('{', encoding='utf-8')
    with pytest.raises(BusinessError, match='STORE_UNAVAILABLE'):
        spaces.require_active_space_access(space_id, actor=owner)
    assert spaces.state_path.read_bytes() == b'{'


def test_background_identity_checks_canonical_replacement_and_deletion_without_mutation(tmp_path, purity):
    from dataclasses import replace

    from agent_py_agent.agent.conversation.background_team_lifecycle import BACKGROUND_IDENTITY_KEY
    from agent_py_agent.agent.conversation.business_contracts import BackgroundAgentIdentity
    from agent_py_agent.agent.conversation.models import ConversationThread
    from agent_py_agent.agent.conversation.store_layout import ConversationStorage
    from agent_py_agent.agent.conversation.store_threads import ThreadStore

    store = ThreadStore(ConversationStorage(tmp_path / "owner"))
    identity = BackgroundAgentIdentity("agent-1", None, "space-old", None, "available", "reuse", 1)
    thread = ConversationThread("agent-1", "owner-1", owner_id="owner-1",
                                metadata={BACKGROUND_IDENTITY_KEY: identity.to_dict()})
    path = store.storage.thread_path(thread.thread_id)

    def replace_canonical(record):
        gateway_io.write_json_file_atomic(path, record.to_dict())

    def get_identity(owner="owner-1"):
        with purity:
            return store.load_background_identity("agent-1", owner_id=owner)

    replace_canonical(thread)
    assert get_identity() == identity
    assert get_identity("wrong-owner") is None

    moved = replace(identity, space_id="space-new", identity_revision=2)
    replace_canonical(replace(thread, metadata={BACKGROUND_IDENTITY_KEY: moved.to_dict()}))
    assert get_identity() == moved

    replace_canonical(replace(thread, metadata={BACKGROUND_IDENTITY_KEY: moved.to_dict(),
                                                "predecessor_thread_id": "unpublished-predecessor"}))
    assert get_identity() is None
    replace_canonical(replace(thread, owner_id="replaced-owner"))
    assert get_identity() is None
    path.unlink()
    assert get_identity() is None
    assert purity.events == []


def test_business_view_read_your_writes_and_stale_when_refresher_blocked(tmp_path):
    service, services, actor, rows, calls, call = _roster(tmp_path)
    params = {"limit": 50}
    business_api._business_view_call(services, service, "background_agents.list", params, actor, call)
    rows.append({"agent_id": "a3", "space_id": None})
    business_api._note_business_write(service, actor, action='background_agents.create')
    fresh = business_api._business_view_call(services, service, "background_agents.list", params, actor, call)
    assert [row["agent_id"] for row in fresh["items"]] == ["a1", "a2", "a3"]
    gate, refresh_started = threading.Event(), threading.Event()

    def blocked_call(params, projection_only):
        refresh_started.set()
        gate.wait(10)
        return call(params, projection_only)

    other = SimpleNamespace(owner_id="owner-1", source_thread_id="tui-2")
    assert _wait_until(lambda: len(
        business_api._business_view_call(services, service, "background_agents.list", params, other, call)["items"]) == 3)
    view = services.host.business_read_view
    assert _wait_until(lambda: all(not entry.building and not entry.queued for entry in tuple(view._scopes.values())))
    rows.append({"agent_id": "a4", "space_id": None})
    (service.store.storage.threads_dir / "a4.json").write_text("{}")
    started = time.monotonic()
    stale = business_api._business_view_call(services, service, "background_agents.list", params, other, blocked_call)
    assert time.monotonic() - started < 0.25
    try:
        assert stale["read_view"]["state"] == "stale"
        assert [row["agent_id"] for row in stale["items"]] == ["a1", "a2", "a3"]
        assert refresh_started.wait(5)
    finally:
        gate.set()


def test_business_view_build_error_surfaces_real_error(tmp_path):
    service, services, actor, rows, calls, call = _roster(tmp_path)

    def denied(params, projection_only):
        raise PermissionError("OWNER_MISMATCH")

    with pytest.raises(business_api.BusinessError, match="READ_VIEW_UNAVAILABLE"):
        business_api._business_view_call(services, service, "background_agents.get", {"agent_id": "a1"}, actor, denied)


# ---------------------------------------------------------------------------- 1.3 无锁展示读


def test_snapshot_reads_10k_records_create_no_lock_files(tmp_path):
    folder = tmp_path / "records"
    folder.mkdir()
    for index in range(10_000):
        (folder / f"r{index}.json").write_bytes(json.dumps({"id": index}).encode())
    for index in range(10_000):
        report = gateway_io.read_json_snapshot(folder / f"r{index}.json")
        assert report.load_error is None and report.payload == {"id": index}
    assert not [name for name in os.listdir(folder) if not name.endswith(".json")]


def test_snapshot_read_errors_and_missing_use_no_repair(tmp_path, monkeypatch):
    bad = tmp_path / "bad.json"
    bad.write_bytes(b"{oops")
    assert gateway_io.read_json_snapshot(bad).load_error is not None
    bad.write_bytes(b"[1]")
    assert gateway_io.read_json_snapshot(bad).load_error is not None
    seen = []
    monkeypatch.setattr(gateway_io, "lookup_gateway_receipt_bytes", lambda path, **kw: seen.append(kw) or None)
    report = gateway_io.read_json_snapshot(tmp_path / "missing.json")
    assert report.payload == {} and report.load_error is None and seen == [{"no_repair": True}]
    assert sorted(os.listdir(tmp_path)) == ["bad.json"]


def test_snapshot_read_with_corrupt_archive_index_reports_error_without_repair(tmp_path):
    root = tmp_path / "gateway"
    (root / "responses").mkdir(parents=True)
    archive = root / "archive"
    archive.mkdir()
    (archive / "receipts-manifest.json").write_text("{}", encoding="utf-8")
    (archive / "receipts-index.sqlite3").write_bytes(b"not a sqlite database" * 64)
    before = sorted((path.name, path.read_bytes()) for path in archive.iterdir())
    report = gateway_io.read_json_snapshot(root / "responses" / "gone.json")
    assert report.payload == {} and report.load_error is not None, "损坏归档索引不能洗成不存在，也不能抛出"
    assert sorted((path.name, path.read_bytes()) for path in archive.iterdir()) == before, "读路径不隔离、不重建"


def test_status_display_reads_create_no_sidecars(tmp_path, purity):
    paths = _paths(tmp_path)
    for index in range(3):
        gateway_io.write_json_file_atomic(paths.processing / f"r{index}.json", {"id": f"r{index}", "status": "running"})
    for lock in paths.processing.glob("*.lock"):
        lock.unlink()
    with purity:
        active, errors, _count = status_rendering._processing_request_facts(paths, time.time())
    assert not errors and len(active) == 3
    assert purity.events == [] and not list(paths.processing.glob("*.lock"))


# ---------------------------------------------------------------------------- 1.8 3.14t 热路径


def test_binary_text_encoding_matches_text_mode(tmp_path):
    content = "a\nb\udcff\n"
    assert json_io._encode_text(content, newline="", errors="surrogateescape") == content.encode("utf-8", "surrogateescape")
    assert json_io._encode_text("x\ny", newline="\r\n") == b"x\r\ny"
    assert json_io._encode_text("x\ny") == ("x\ny".replace("\n", os.linesep)).encode()
    target = tmp_path / "t.txt"
    json_io.write_private_text_file_atomic_unlocked(target, "q\udcfe\n", preserve_bytes=True)
    assert target.read_bytes() == "q\udcfe\n".encode("utf-8", "surrogateescape")


def test_lock_open_handles_are_binary(tmp_path):
    handle = gateway_io._open_lock_handle(tmp_path / "x.json")
    try:
        assert "b" in handle.mode and not isinstance(handle, io.TextIOWrapper)
    finally:
        handle.close()


def test_per_thread_lock_counters_fold_into_snapshot():
    lock_order.reset_for_tests()
    base = lock_order.lockdep_snapshot()["acquisitions"]

    def work():
        for _ in range(100):
            lock_order.note_acquired(None, id(work), try_acquire=True)
            lock_order.note_released(id(work))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    snap = lock_order.lockdep_snapshot()
    assert snap["acquisitions"] - base == 800 and snap["tries"] >= 800 and snap["uncategorised"] >= 800
    assert all(ref() is None or ref().is_alive() for ref, _ in lock_order._THREAD_COUNTERS)
    lock_order.reset_for_tests()
    assert lock_order.lockdep_snapshot()["acquisitions"] == 0


def test_scopes_are_bounded_lru_and_evicted_scope_rebuilds(monkeypatch):
    monkeypatch.setattr(read_views, "READ_VIEW_SCOPE_MAX_ENTRIES", 3)
    view = ReadView("bounded", refresh_interval_seconds=60)
    builds = []

    def builder(key):
        return lambda: (builds.append(key) or {"key": key}, "complete")

    for key in ("a", "b", "c"):
        publish_inline(view, key, builder(key))
    assert view.read("a", builder("a"))[0].data == {"key": "a"}  # a 变成最近读
    publish_inline(view, "d", builder("d"))
    assert list(view._scopes) == ["c", "a", "d"], "超上限淘汰最久未读的 b"
    snapshot = publish_inline(view, "b", builder("b"))  # 被淘汰的 scope 按冷 scope 重建
    assert snapshot.data == {"key": "b"} and builds.count("b") == 2
    assert list(view._scopes) == ["a", "d", "b"]


def test_read_view_constants_follow_unit_suffix_rule():
    for name in dir(read_views):
        if name.startswith("READ_VIEW_"):
            assert name.endswith(("_SECONDS", "_FILES", "_ENTRIES", "_BYTES")), name
    assert isinstance(Path, type)


def test_business_cold_restart_keeps_export_stale_and_owner_deleted_is_explicit(tmp_path, purity):
    import shutil

    service, services, actor, rows, calls, call = _roster(tmp_path)
    params = {"limit": 50}
    business_api._business_view_call(services, service, "background_agents.list", params, actor, call)
    view = services.host.business_read_view
    scope = next(iter(view._scopes))
    exported = view._export_path(scope, owner=services.owner_id)
    view.maintain(limit=1)
    assert _wait_until(exported.exists)

    restarted = ReadView("business_roster", refresh_interval_seconds=60.0, export_dir=tmp_path / "gateway")
    services.host.business_read_view = restarted
    rows.append({"agent_id": "a3", "space_id": None})
    gate = threading.Event()

    def blocked(params, projection_only):
        gate.wait(5)
        return call(params, projection_only)

    try:
        with purity:
            cold = business_api._business_view_call(services, service, "background_agents.list", params, actor, blocked)
        assert [row["agent_id"] for row in cold["items"]] == ["a1", "a2"]
        assert cold["read_view"]["state"] == "stale"
        assert purity.events == []
        assert not (service.store.storage.root / "read_views").exists()
        shutil.rmtree(service.store.storage.root)
        with pytest.raises(business_api.BusinessError, match="RESOURCE_NOT_FOUND"):
            business_api._business_view_call(services, service, "background_agents.list", params, actor, blocked)
    finally:
        gate.set()


def test_snapshot_data_cannot_be_mutated_by_reader(monkeypatch):
    monkeypatch.setattr(read_views, "READ_VIEW_OWNER_MAX_BYTES", 64)
    monkeypatch.setattr(read_views, "READ_VIEW_MAX_BYTES", 128)
    view = ReadView("bounded", refresh_interval_seconds=60.0)
    published, metadata = view.read("owner-a", lambda: ({"items": [{"id": "a"}]}, "complete"), owner="a")
    assert metadata["state"] == "ready"
    published.data["items"][0]["id"] = "tampered"
    assert published.data["items"][0]["id"] == "a"

    missing, metadata = view.read("too-large", lambda: ({"body": "x" * 128}, "complete"), owner="a")
    assert missing is None
    assert metadata["state"] == "unavailable"
    assert metadata["error"] == "READ_VIEW_BYTE_LIMIT"


def test_deferred_export_requires_explicit_maintenance(tmp_path):
    view = ReadView("deferred", refresh_interval_seconds=60.0, export_dir=tmp_path)
    snapshot, meta = view.read("first", lambda: ({"state": 1}, "complete"))
    assert snapshot.data == {"state": 1} and meta["state"] == "ready"
    path = view._export_path("first")
    assert not path.exists()
    view.maintain(limit=1)
    assert json.loads(path.read_text())["data"] == {"state": 1}
    assert not list(path.parent.glob("*.lock"))


def test_view_export_busy_stays_dirty_for_next_maintenance(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import json_io

    view = ReadView("busy-export", refresh_interval_seconds=60.0, export_dir=tmp_path)
    def build():
        return {"state": 1}, "complete"

    assert _wait_until(lambda: view.read("first", build, wait_first=False)[1]["state"] == "ready")
    attempts = []

    def busy(path, payload, *, replace_once):
        attempts.append(path)
        assert replace_once
        raise BlockingIOError("held")

    with monkeypatch.context() as patcher:
        patcher.setattr(json_io, "write_private_text_file_atomic_unlocked", busy)
        view.maintain(limit=1)
    path = view._export_path("first")
    assert attempts == [path]
    assert not path.exists()
    view.maintain(limit=1)
    assert json.loads(path.read_text())["data"] == {"state": 1}
    assert not list(path.parent.glob("*.lock"))


def test_read_view_refresh_rotates_owners_when_one_has_backlog():
    view = ReadView("fair", refresh_interval_seconds=60.0)
    reached, release = threading.Event(), threading.Event()
    order = []

    def build(key):
        order.append(key)
        if key == "a-first":
            reached.set()
            release.wait(5)
        return {"name": key}, "complete"

    def register(key, owner):
        view.read(key, lambda: build(key), owner=owner, wait_first=False)

    register("a-first", "owner-a")
    try:
        assert reached.wait(5)
        register("a-second", "owner-a")
        register("a-third", "owner-a")
        register("b-first", "owner-b")
    finally:
        release.set()
    assert _wait_until(lambda: len(order) == 4)
    assert order == ["a-first", "a-second", "b-first", "a-third"]


def test_read_view_export_cannot_evict_another_owner_for_owner_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(read_views, "READ_VIEW_EXPORT_OWNER_MAX_BYTES", 300)
    view = ReadView("owner-budget", refresh_interval_seconds=60.0, export_dir=tmp_path)

    for key, owner in (("b", "owner-b"), ("a-old", "owner-a"), ("a-latest", "owner-a")):
        def snapshot_present(key=key, owner=owner):
            return view.read(key, lambda: ({"name": "x" * 80}, "complete"), owner=owner)[0] is not None
        assert _wait_until(snapshot_present)
        view.maintain(limit=1)
    assert view._export_path("b", owner="owner-b").is_file()
    assert not view._export_path("a-old", owner="owner-a").exists()
    assert view._export_path("a-latest", owner="owner-a").is_file()


def test_roster_view_rebuilds_when_projection_advances_without_canonical_write(tmp_path):
    service, services, actor, rows, calls, _ = _roster(tmp_path)
    published, = service.read_view_index_paths()

    def projected(_params, projection_only):
        assert projection_only
        calls.append(1)
        return {"items": list(rows), "next_cursor": None,
                "coverage": "complete" if published.exists() else "stale"}

    def query():
        return business_api._business_view_call(services, service, "background_agents.list", {"limit": 50}, actor, projected)

    assert _wait_until(lambda: query()["read_view"]["state"] == "stale")
    published.write_bytes(b"published")
    assert _wait_until(lambda: query()["read_view"]["state"] == "ready")
    assert len(calls) == 2


def test_status_adapter_facts_serve_atomic_state_while_writer_is_held(tmp_path):
    from agent_py_agent.agent.gateway_parts.channel_health import adapter_process_facts
    from agent_py_agent.agent.gateway_parts.io import locked_file_transition, write_json_file_atomic

    paths = _paths(tmp_path)
    path = paths.root / "adapter_state.json"
    write_json_file_atomic(path, {"state": "running"})
    reached = threading.Event()
    facts = []

    def read():
        facts.append(adapter_process_facts(paths))
        reached.set()

    with locked_file_transition(path):
        worker = threading.Thread(target=read)
        worker.start()
        assert reached.wait(5)
    worker.join(5)
    assert not worker.is_alive()
    assert facts[0]["adapter_state"] == "running"


def test_read_your_writes_waits_past_stale_in_flight_build_completion(monkeypatch):
    # 1) 旧在途构建（seq=1）在写者等待 seq=2 期间成功完成时，不能打断写者等待；
    #    若 seq=2 构建卡住，写者仍须等满 READ_VIEW_WRITE_WAIT_SECONDS。
    view = ReadView("ryw-stale-inflight", refresh_interval_seconds=60.0)
    state = {"rows": ["a"]}
    calls = 0
    build2_entered = threading.Event()
    build2_release = threading.Event()
    build3_entered = threading.Event()
    gate = threading.Event()
    gate.set()

    def build():
        nonlocal calls
        calls += 1
        current = calls
        if current == 2:
            build2_entered.set()
            assert build2_release.wait(5)
            return ["a", "b"], "complete"
        if current == 3:
            build3_entered.set()
        gate.wait(10)
        return list(state["rows"]), "complete"

    assert _wait_until(lambda: view.read("p\x1fs", build)[0] is not None)
    state["rows"] = ["a", "b"]
    view.note_write("p\x1f", writer="other")
    view.read("p\x1fs", build, reader="non-writer")
    assert build2_entered.wait(5)

    gate.clear()
    state["rows"] = ["a", "b", "c"]
    view.note_write("p\x1f", writer="tui-1")

    real_kick = view._kick

    def kick_and_release_stale(*args, **kwargs):
        result = real_kick(*args, **kwargs)
        build2_release.set()
        return result

    monkeypatch.setattr(view, "_kick", kick_and_release_stale)
    try:
        started = time.monotonic()
        snap, meta = view.read("p\x1fs", build, reader="tui-1")
        waited = time.monotonic() - started
    finally:
        build2_release.set()
        gate.set()

    assert build3_entered.wait(5), "旧构建完成后必须自动重排 seq=2 的新构建"
    assert read_views.READ_VIEW_WRITE_WAIT_SECONDS - 0.1 <= waited < read_views.READ_VIEW_WRITE_WAIT_SECONDS + 1.0
    assert snap is not None and snap.data == ["a", "b"] and meta["state"] == "stale"

    # 2) 若 seq=2 构建未卡住，写者一次 read() 就应跨过旧在途构建拿到 seq=2 的 ready 快照。
    view2 = ReadView("ryw-stale-inflight-ready", refresh_interval_seconds=60.0)
    calls2 = 0
    stale_entered = threading.Event()
    stale_release = threading.Event()

    def build_fast():
        nonlocal calls2
        calls2 += 1
        current = calls2
        if current == 2:
            stale_entered.set()
            assert stale_release.wait(5)
            return ["a", "b"], "complete"
        return list(state["rows"]), "complete"

    state["rows"] = ["a"]
    assert _wait_until(lambda: view2.read("p\x1fs", build_fast)[0] is not None)
    state["rows"] = ["a", "b"]
    view2.note_write("p\x1f", writer="other")
    view2.read("p\x1fs", build_fast, reader="non-writer")
    assert stale_entered.wait(5)

    state["rows"] = ["a", "b", "c"]
    view2.note_write("p\x1f", writer="tui-1")
    real_kick2 = view2._kick

    def kick_and_release_stale2(*args, **kwargs):
        result = real_kick2(*args, **kwargs)
        stale_release.set()
        return result

    monkeypatch.setattr(view2, "_kick", kick_and_release_stale2)
    snap2, meta2 = view2.read("p\x1fs", build_fast, reader="tui-1")
    assert snap2 is not None and snap2.data == ["a", "b", "c"] and meta2["state"] == "ready" and meta2["applied_seq"] >= 2


def test_kick_and_wait_skips_redundant_build_when_snapshot_already_satisfies_done():
    view = ReadView("skip-done", refresh_interval_seconds=60.0)
    calls = 0

    def build():
        nonlocal calls
        calls += 1
        return {"calls": calls}, "complete"

    assert _wait_until(lambda: view.read("s", build)[0] is not None)
    entry = view._scopes["s"]
    assert _wait_until(lambda: not entry.building and not entry.queued)
    before = calls
    snap = view._kick_and_wait(entry, lambda current: current.applied_seq >= 0, 1.0)
    assert snap is entry.snapshot
    assert not entry.queued and not entry.building
    assert calls == before
