"""仅在测试临时根上用真实的小域、代际、回导和两种工作区；不盘点宿主或启动服务。"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.session_search_tool import SessionSearchTool
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.common.runtime_launch_paths import RuntimeLayout
from agent_py_agent.agent.common.runtime_process_discovery import FenceResult, RuntimeProcess
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.local_storage import LocalRecordInput, LocalStore, short_body_export
from agent_py_agent.agent.local_storage.body_chunks import delete_stored_body_in
from agent_py_agent.agent.memory_store import retention_scan, retention_scan_budget
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import local_store_short_body as domain
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.agent.user_space.storage_migration import foreground_activity


def _seed(root):
    db = root / "runtime.db"
    with RuntimeRepository(db).transaction() as conn:
        conn.execute("INSERT INTO metadata VALUES('schema_generation','1')")


def _witness(root):
    def decode(key, raw):
        return (state.Row(key, 1, raw),)

    anchor = root / "toy.json"
    anchor.write_bytes(b"{}")
    anchor.chmod(0o600)
    anchor.with_suffix(".json.lock").touch(mode=0o600)
    toy = state.Domain("toy", 1, (state.Source("toy.json"),), decode,
                       lambda key, raw: state.canonical_digest(decode(key, raw)),
                       lambda rows: ((r.key, r.value) for r in rows), lambda rows: ())
    result = state.activate(root, toy, ready=True)
    assert result.state == "imported"
    return export.Grant(toy, result.rev, ("toy.json",))


def _fixture(tmp_path, monkeypatch, *, feishu=False, raised=True, main_raised=True, witness=True):
    home = ensure_my_agent_home(tmp_path.resolve() / "demo")
    main = home.owner_home_dir
    root = main
    if feishu:
        root = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "example")).home_dir
        _seed(main)
        if main_raised:
            assert raise_storage_generation(main / "runtime.db")
    _seed(root)
    if raised:
        assert raise_storage_generation(root / "runtime.db")
    toy = _witness(root) if witness else None
    store = LocalStore(root / "workspace/runtime/workspaces/ws-one/local_store/local.db")
    layout = RuntimeLayout(home.root / "runtime-toy", home.root)
    env = SimpleNamespace(root=root, store=store, layout=layout, discovery=FenceResult("ready"),
                          toy=toy, now=datetime.fromtimestamp(time.time() + 8 * 86400, timezone.utc))

    def observe(target, *, inventory_factory):
        assert target is layout and inventory_factory is domain.HostInventory
        return env.discovery

    monkeypatch.setattr(domain, "discover_runtime_processes", observe)
    return env


def _activate(env, store=None):
    return domain.activate_workspace(env.root, store or env.store, layout=env.layout)


def _materialize_legacy(store, row):
    path = store._content_file(row.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(row.content.encode("utf-8"))
    path.chmod(0o600)
    lock = path.with_suffix(".txt.lock")
    lock.write_bytes(b"")
    lock.chmod(0o600)
    stored = store._stored_path(path)
    with store._connection() as conn:
        delete_stored_body_in(conn, row.id)
        if row.content_path and row.content_path != stored:
            digest_file = store.root / row.content_path
            if digest_file.exists():
                digest_file.unlink()
        conn.execute("UPDATE records SET content_path=? WHERE id=?", (stored, row.id))
        if conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='maintenance_short_bodies'"
        ).fetchone():
            rid = conn.execute("SELECT rowid FROM records WHERE id=?", (row.id,)).fetchone()[0]
            if conn.execute("DELETE FROM maintenance_short_bodies WHERE rid=?", (rid,)).rowcount:
                raw = conn.execute("SELECT value FROM metadata WHERE key=?", (domain.records.SHORT_BODY_CURSOR,)).fetchone()
                if raw is not None:
                    cursor = json.loads(raw[0])
                    cursor["entries"] = conn.execute("SELECT count(*) FROM maintenance_short_bodies").fetchone()[0]
                    conn.execute(
                        "UPDATE metadata SET value=? WHERE key=?",
                        (json.dumps(cursor, sort_keys=True), domain.records.SHORT_BODY_CURSOR),
                    )
        conn.commit()
    return store.get_record(row.id)


def _write(store, source, content="needle 正文", status="done", *, legacy=True, **extra):
    row = store.upsert_record(source_type="gateway_request", source_id=source, title=source, content=content,
                              metadata={"status": status, **extra})
    return _materialize_legacy(store, row) if legacy else row


def _path(store, row):
    return store._content_file(row.id)


def _missing(path):
    assert not path.exists() and not path.with_suffix(".txt.lock").exists()


def _read(store, row):
    item = store.get_record(row.id)
    assert item.content == row.content and not item.content_path
    assert store.record_matches(LocalRecordInput(item.source_type, item.source_id, item.title, item.content,
                                                item.metadata, record_id=item.id))
    assert store.search("needle")[0].content == row.content
    reply = SessionSearchTool(SimpleNamespace(local_store=store)).execute({"mode": "search", "query": "needle"})
    assert reply.ok and json.loads(reply.output)["count"] == 1


def _retire(env):
    return domain.retire_owner_short_bodies(env.root, env.store, now=env.now)


def _complete(env):
    totals = {}
    for _ in range(64):
        result = _retire(env)
        assert result["state"] in {"complete", "more", "references_pending", "yielded"}, result
        for reason, count in result.get("counts", {}).items():
            totals[reason] = totals.get(reason, 0) + count
        if result["state"] == "complete":
            return totals
    pytest.fail(f"未完成：{result}")


def _spec(env, *receipts):
    last = receipts[-1]
    grant = export.Grant(state.LOCAL_STORE_SHORT_BODY, last["rev"],
                         tuple(sorted(r["workspace"] for r in receipts)))
    return export.OwnerExport(env.root, last["epoch"], (env.toy, grant))


def _export(spec):
    me = RuntimeProcess(os.getpid(), 123, Path("runtime-toy"), "target", "exec_path")

    def observe():
        return export.ExportObservation(FenceResult("ready", targets=(me,)), True, time.monotonic_ns())

    return export.export_back((spec,), sealed=True, fence=export.ExportFence(me, observe))


@pytest.mark.parametrize(("options", "reason"), [
    ({"raised": False, "witness": False}, "LOCAL_STORE_OWNER_GENERATION_REQUIRED"),
    ({"witness": False}, "LOCAL_STORE_OWNER_WITNESS_REQUIRED"),
    ({"feishu": True, "main_raised": False}, "LOCAL_STORE_MAIN_GENERATION_REQUIRED"),
    ({}, "LOCAL_STORE_FENCE_NOT_READY"),
])
def test_not_activated_keeps_old_files(tmp_path, monkeypatch, options, reason):
    env = _fixture(tmp_path, monkeypatch, **options)
    if not options:
        env.discovery = FenceResult("inventory_gap")
    assert _activate(env) == {"state": "dormant", "reason": reason}
    row = _write(env.store, "first")
    path = _path(env.store, row)
    assert path.read_bytes() == row.content.encode() and path.with_suffix(".txt.lock").is_file()
    assert _retire(env)["reason"] == "LOCAL_STORE_NOT_ACTIVATED"


@pytest.mark.parametrize("feishu", [False, True])
def test_born_short_grows_and_old_body_is_rewritten(tmp_path, monkeypatch, feishu):
    env = _fixture(tmp_path, monkeypatch, feishu=feishu)
    store = env.store
    previous = _write(store, "existing", "original")
    assert _activate(env)["state"] == "active"
    item = _write(store, "new", "needle" + "文" * 11994, legacy=False)
    _missing(_path(store, item))
    _read(store, item)
    assert store.missing_content_files() == []
    longer = _write(store, "new", item.content + "长", legacy=False)
    long_path = store.root / longer.content_path
    assert longer.id == item.id and long_path.read_bytes() == longer.content.encode()
    assert not long_path.with_suffix(".txt.lock").exists()
    for source in ("new", "existing"):
        updated = _write(store, source, "another 短文", legacy=False)
        assert not updated.content_path and store.get_record(updated.id).content == "another 短文"
    assert store.get_record(previous.id).content == "another 短文"


@pytest.mark.parametrize("feishu", [False, True])
@pytest.mark.parametrize("flat", [False, True])
def test_retire_erase_and_rebuild(tmp_path, monkeypatch, feishu, flat):
    env = _fixture(tmp_path, monkeypatch, feishu=feishu)
    store = env.store
    row = _write(store, "existing")
    path = _path(store, row)
    if flat:
        flat_path = store._legacy_content_file(row.id)
        path.rename(flat_path)
        path.with_suffix(".txt.lock").rename(flat_path.with_suffix(".txt.lock"))
        with store._connection() as conn:
            conn.execute("UPDATE records SET content_path=? WHERE id=?", (store._stored_path(flat_path), row.id))
            conn.commit()
        path = flat_path
    assert _activate(env)["state"] == "active"
    with foreground_activity():
        assert _retire(env)["state"] == "foreground"
    assert _complete(env) == {"bodies": 1, "locks": 1, "retired": 1}
    _missing(path)
    _read(store, row)
    assert _retire(env) == {"state": "complete", "checked": 0}
    born = _write(store, "born", "unforgettable", legacy=False)
    with store._connection() as conn:
        snap = conn.execute("SELECT * FROM records WHERE id=?", (row.id,)).fetchone()
    assert store.delete_record(row.id) and store.delete_record(born.id)
    assert store._row_to_result(snap) is None
    _missing(path)
    _missing(_path(store, born))
    assert store.rebuild_fts() == 0
    assert store.get_record(row.id) is None and not store.search("needle") and not store.search("unforgettable")
    with store._connection() as conn:
        assert conn.execute("SELECT count(*) FROM records_fts").fetchone()[0] == 0


def test_retire_skips_unproven_and_current_records(tmp_path, monkeypatch):
    env = _fixture(tmp_path, monkeypatch)
    store = env.store
    good = _write(store, "ok")
    old = [_write(store, "long", "文" * 12001), _write(store, "running", status="running"),
           _write(store, "group", root_id="bundle"), _write(store, "busy", status="running", root_id="bundle"),
           _write(store, "space", "edge "), _write(store, "nul", "x\x00y"), _write(store, "cr", "x\ry"),
           _write(store, "replacement", "x\ufffd"), _write(store, "mismatch"), _write(store, "recent")]
    _path(store, old[-2]).write_bytes(b"different")
    recent = env.now.timestamp() - 3600
    os.utime(_path(store, old[-1]), (recent, recent))
    assert _activate(env)["state"] == "active"
    counts = _complete(env)
    assert counts == dict(bodies=1, locks=1, retired=1, open_run=2, protected_group=1, long_or_hash_mismatch=1,
                          nul=1, cr=1, whitespace=1, replacement=1, mismatch=1, recent=1)
    _missing(_path(store, good))
    assert all(_path(store, item).is_file() for item in old)


@pytest.mark.parametrize("activated", [False, True])
@pytest.mark.parametrize("job", [False, True])
def test_unfinished_fts_or_metadata_registration_holds_each_pass(tmp_path, monkeypatch, activated, job):
    env = _fixture(tmp_path, monkeypatch)
    store = env.store
    old = _write(store, "existing")
    _write(store, "other")
    if activated:
        assert _activate(env)["state"] == "active"
    if job:
        assert store.rebuild_fts_step(max_rows=1, start_new=True)["status"] != "complete"
    else:
        # 仅一个空的保留键，无原像或旧工具调用。
        with store._connection() as conn:
            conn.execute("INSERT INTO metadata VALUES ('fts_prepare_1117_flat','')")
            conn.commit()
    assert (_retire(env) if activated else _activate(env))["reason"] == "LOCAL_STORE_FTS_DOWNGRADE_PENDING"
    assert _path(store, old).read_bytes() == old.content.encode()


def test_export_retires_erase_ticket_before_body_access(tmp_path, monkeypatch):
    env = _fixture(tmp_path, monkeypatch)
    result = _activate(env)
    row = _write(env.store, "born", legacy=False)
    assert _export(_spec(env, result)) == 1
    path = _path(env.store, row)
    assert path.read_bytes() == row.content.encode()

    def no_wipe(*args):
        pytest.fail("回导后旧句柄不能擦正文")

    monkeypatch.setattr(env.store, "_wipe_record_bodies", no_wipe)
    with pytest.raises(state.OwnerStateError, match="LOCAL_STORE_WORKSPACE_CHANGED"):
        env.store.delete_record(row.id)
    # 362：回导补回私有空旁锁；被拒的旧句柄删除不动它。
    lock = path.with_suffix(".txt.lock").stat()
    assert lock.st_size == 0 and lock.st_mode & 0o777 == 0o600
    assert LocalStore(env.store.db_path).get_record(row.id).content == row.content


def test_cooperative_yield_keeps_committed_prefix_and_resumes_next_row(tmp_path, monkeypatch):
    env = _fixture(tmp_path, monkeypatch)
    items = [_write(env.store, f"item{i}") for i in range(2)]
    assert _activate(env)["state"] == "active"
    # 旁锁仍按真实单调钟取锁，给它留足余量。片内只在第二行的断点提交后拨钟。
    clock = time.monotonic() + 60
    timer = SimpleNamespace(monotonic=lambda: clock)
    monkeypatch.setattr(retention_scan_budget, "time", timer)
    monkeypatch.setattr(domain, "monotonic", timer.monotonic)
    publish = domain._publish_pending

    def pause_after_checkpoint(page, pending):
        nonlocal clock
        publish(page, pending)
        if page.counts["retired"] == 1:
            clock = page.budget.deadline
            raise BlockingIOError("synthetic cooperative yield")

    with monkeypatch.context() as step:
        step.setattr(domain, "_publish_pending", pause_after_checkpoint)
        for _ in range(32):
            result = _retire(env)
            if result.get("counts"):
                break
    expected = {"bodies": 1, "locks": 1, "retired": 1}
    assert result["state"] == "yielded" and result["checked"] == 1 and result["counts"] == expected
    _missing(_path(env.store, items[0]))
    assert _path(env.store, items[1]).is_file()
    assert _complete(env) == expected
    _missing(_path(env.store, items[1]))


@pytest.mark.parametrize("boundary", ["proof", "checkpoint", "reserve", "entries", "bytes", "foreground"])
def test_slice_progress_and_stop_boundary(tmp_path, monkeypatch, boundary):
    env = _fixture(tmp_path, monkeypatch)
    items = [_write(env.store, f"row{i}") for i in range(2)]
    assert _activate(env)["state"] == "active"
    # 只控制本页的时钟，不让主机负载、真实睡眠或本进程其他 SQLite 时钟决定断言。
    clock = time.monotonic()
    make_budget = domain.RetentionScanBudget
    prove, publish = domain._proof, domain._publish_pending

    def after_proof(*args):
        proof = prove(*args)
        if boundary == "proof":
            budget.deadline = 0.0
        elif boundary == "entries":
            budget.entries = budget.max_entries - 1
        elif boundary == "bytes":
            budget.size = budget.max_bytes
        return proof

    def after_publish(page, pending):
        nonlocal clock
        publish(page, pending)
        if boundary == "checkpoint":
            budget.deadline = 0.0
        elif boundary == "reserve":
            clock += 16
        elif boundary == "foreground":
            with foreground_activity():
                pass

    with monkeypatch.context() as step:
        step.setattr(domain, "RetentionScanBudget", SimpleNamespace(default=lambda: budget))
        step.setattr(domain, "monotonic", lambda: clock, raising=False)
        step.setattr(domain, "_proof", after_proof)
        step.setattr(domain, "_publish_pending", after_publish)
        for _ in range(32):
            budget = make_budget(128, 8 * 1024 * 1024, clock + 30)
            result = _retire(env)
            if result["state"] != "references_pending":
                break
    finished = int(boundary not in {"bytes", "foreground"})
    assert result["checked"] == finished
    assert result["counts"].get("retired", 0) == finished
    for item in items[:finished]:
        _missing(_path(env.store, item))
    for item in items[finished:]:
        path = _path(env.store, item)
        assert path.is_file() and path.with_suffix(".txt.lock").is_file()
    assert _complete(env) == dict.fromkeys(("bodies", "locks", "retired"), 2 - finished)


@pytest.mark.parametrize("feishu", [False, True])
def test_pin_budget_cannot_starve_a_verified_slice(tmp_path, monkeypatch, feishu):
    env = _fixture(tmp_path, monkeypatch, feishu=feishu)
    item = _write(env.store, "old")
    assert _activate(env)["state"] == "active"
    current = domain.current_retention_pins

    def last_entry(*args, scan_budget, **kwargs):
        pins, complete = current(*args, scan_budget=scan_budget, **kwargs)
        if complete:
            # 真实投影在提交扫完成时恰好用完本片，不能再给正文消耗同一份余额。
            scan_budget.charge(entries=scan_budget.max_entries - scan_budget.entries,
                               size=scan_budget.max_bytes - scan_budget.size)
            scan_budget.deadline = 0
        return pins, complete

    monkeypatch.setattr(domain, "current_retention_pins", last_entry)
    for _ in range(32):
        result = _retire(env)
        if result["state"] != "references_pending":
            break
    assert result["state"] == "complete" and result["checked"] == 1
    assert result["bytes"] == len(item.content.encode())
    _missing(_path(env.store, item))


def test_reused_view_must_recheck_new_reference(tmp_path, monkeypatch):
    env = _fixture(tmp_path, monkeypatch)
    first, second = [_write(env.store, key) for key in ("one", "two")]
    source = env.root / "conversations" / "threads" / "demo.json"
    write_private_json_file_atomic(source, ConversationThread("demo", "sample").to_dict())
    assert _activate(env)["state"] == "active"
    scan, sweep = domain._scan, retention_scan._PinProjection._batch_sweep
    observations = []

    def one(store, ticket, conn, pins, plan, budget, idle):
        budget.max_entries = budget.entries + 1
        return scan(store, ticket, conn, pins, plan, budget, idle)

    def observe(snapshot):
        result = sweep(snapshot)
        observations.append(result)
        return result

    monkeypatch.setattr(domain, "_scan", one)
    monkeypatch.setattr(retention_scan._PinProjection, "_batch_sweep", observe)
    for _ in range(32):
        result = _retire(env)
        if result.get("checked"):
            break
    assert result.get("checked") == 1
    _missing(_path(env.store, first))
    updated = ConversationThread("demo", "sample", metadata={"source_ref": second.id})
    write_private_json_file_atomic(source, updated.to_dict())
    assert _retire(env)["state"] == "references_pending"
    assert observations == [False]
    assert _complete(env) == {"pinned": 1}
    assert _path(env.store, second).read_bytes() == second.content.encode()


@pytest.mark.parametrize("retryable", [False, True])
def test_projection_refusal_never_advances_cursor(tmp_path, monkeypatch, caplog, retryable):
    env = _fixture(tmp_path, monkeypatch)
    item = _write(env.store, "old")
    assert _activate(env)["state"] == "active"

    def unavailable():
        reason = "projection_generation_changed" if retryable else "projection_path_unverified"
        raise ProjectionReadUnavailableError("omit-this-detail", reason=reason, retryable=retryable)

    with monkeypatch.context() as step, caplog.at_level(logging.INFO, logger=domain.__name__):
        step.setattr(env.store, "_passive_connection", unavailable)
        result = _retire(env)
    assert result["state"] == ("yielded" if retryable else "dormant")
    assert "ProjectionReadUnavailableError" in caplog.text and "omit-this-detail" not in caplog.text
    assert _path(env.store, item).is_file()
    assert _complete(env)["retired"] == 1


class _Pause(Exception):
    pass


@pytest.mark.parametrize("after_body", [False, True])
def test_retire_checkpoint_resumes(tmp_path, monkeypatch, after_body):
    env = _fixture(tmp_path, monkeypatch)
    old = _write(env.store, "existing")
    assert _activate(env)["state"] == "active"
    original = domain._unlink

    def pause(fd, name):
        if after_body:
            original(fd, name)
        raise _Pause

    with monkeypatch.context() as step, pytest.raises(_Pause):
        step.setattr(domain, "_unlink", pause)
        _complete(env)
    env.store = LocalStore(env.store.db_path)
    assert _activate(env)["state"] == "active"
    _complete(env)
    _missing(_path(env.store, old))
    _read(env.store, old)


@pytest.mark.parametrize("feishu", [False, True])
@pytest.mark.parametrize("operation", ["_stage", "_link", "_finish", "restore_storage_generation"])
def test_two_workspaces_export_resumes_before_generations(tmp_path, monkeypatch, feishu, operation):
    env = _fixture(tmp_path, monkeypatch, feishu=feishu)
    store = env.store
    old = _write(store, "stock")
    first = _activate(env)
    assert first["state"] == "active"
    _complete(env)
    new = _write(store, "new", "new 文", legacy=False)
    erased = _write(store, "erase", "erase 文", legacy=False)
    assert store.delete_record(erased.id)
    second = LocalStore(env.root / "workspace/runtime/workspaces/ws-two/local_store/local.db")
    two = _activate(env, second)
    assert two["state"] == "active"
    extra = _write(second, "additional", legacy=False)
    spec = _spec(env, first, two)
    module = export if operation == "restore_storage_generation" else short_body_export
    original = getattr(module, operation)

    def pause(*args, **kwargs):
        if operation in {"_stage", "_link"}:
            original(*args, **kwargs)
        raise _Pause

    with monkeypatch.context() as step, pytest.raises(_Pause):
        step.setattr(module, operation, pause)
        _export(spec)
    with RuntimeRepository(env.root / "runtime.db", existing_only=True).transaction() as conn:
        assert dict(conn.execute("SELECT key,value FROM metadata"))["schema_generation"] == "3"
    assert _export(spec) == 1
    assert _export(spec) == 1
    for owner_store, row in ((store, old), (store, new), (second, extra)):
        path = _path(owner_store, row)
        lock = path.with_suffix(".txt.lock").stat()
        assert path.read_bytes() == row.content.encode() and lock.st_size == 0 and lock.st_mode & 0o777 == 0o600
        assert not list(path.parent.glob(".export-local-*"))
        assert LocalStore(owner_store.db_path).get_record(row.id).content == row.content
    _missing(_path(store, erased))
    assert raise_storage_generation(env.root / "runtime.db")
    store = env.store = LocalStore(store.db_path)
    assert _activate(env)["state"] == "active"
    # 362：回导补回私有空旁锁；重新升代从头经过完整的存量范围，回导的正文再次退役。
    counts = _complete(env)
    assert counts.get("no_empty_lock") is None
    assert counts.get("retired") == 2


@pytest.mark.parametrize("feishu", [False, True])
@pytest.mark.parametrize(("kind", "metadata"), [
    ("conversation_message", {"thread_id": "t", "message_id": "m", "role": "assistant",
                              "operation_verification": {"schema": "operation_verification.public.v1"}}),
    ("daily_event", {"date": "2025-01-02", "event_id": "event", "refs": {"message_refs": []}}),
    ("memory", {"attributes": {"scope": "sample"}}),
])
def test_verified_projection_body_retires_and_follows_existing_writer(tmp_path, monkeypatch, feishu, kind, metadata):
    env = _fixture(tmp_path, monkeypatch, feishu=feishu)
    store = env.store

    def write(key, body, *, legacy=False):
        row = store.upsert_record(source_type=kind, source_id=key, title=key, content=body, metadata=metadata)
        return _materialize_legacy(store, row) if legacy else row

    keep = write("keep", "needle" + "文" * 11994, legacy=True)
    grow = write("grow", "before", legacy=True)
    erase = write("erase", "disappearing", legacy=True)
    activation = _activate(env)
    assert activation["state"] == "active"
    assert _complete(env) == dict(bodies=3, locks=3, retired=3)
    for record in (keep, grow, erase):
        _missing(_path(store, record))
        item = store.get_record(record.id)
        assert item.content == record.content and not item.content_path
        assert store.record_matches(LocalRecordInput(kind, record.source_id, record.title, item.content,
                                                   metadata, record_id=record.id))
    assert store.search("needle")[0].content == keep.content
    assert store.delete_record(erase.id)
    assert store.get_record(erase.id) is None and not store.search("disappearing")
    _missing(_path(store, erase))
    assert write("grow", "updated").id == grow.id
    assert store.get_record(grow.id).content == "updated"
    _missing(_path(store, grow))
    long_body = "长" * 12001
    grown = write("grow", long_body)
    assert grown.id == grow.id
    long_path = store.root / grown.content_path
    assert long_path.read_bytes() == long_body.encode()
    assert not long_path.with_suffix(".txt.lock").exists()
    assert _export(_spec(env, activation)) == 1
    assert _path(store, keep).read_bytes() == keep.content.encode()
    _missing(_path(store, erase))
    again = env.store = LocalStore(store.db_path)
    assert _activate(env) == {"state": "dormant", "reason": "LOCAL_STORE_OWNER_GENERATION_REQUIRED"}
    assert raise_storage_generation(env.root / "runtime.db")
    assert _activate(env)["state"] == "active"
    # 362：回导补回旁锁，重新升代再次退役回导的短正文；内容寻址长文仍跳过。
    assert _complete(env) == dict(bodies=1, locks=1, retired=1, unmanaged=1)
    _missing(_path(again, keep))
    assert not _path(again, keep).with_suffix(".txt.lock").exists()


def test_projection_pins_protect_paths_and_structured_identities(tmp_path, monkeypatch):
    env = _fixture(tmp_path, monkeypatch)
    store = env.store

    def add(key, **fields):
        row = store.upsert_record(source_type="daily_event", source_id=key, title=key, content=key, metadata=fields)
        return _materialize_legacy(store, row)

    body, lock, relative = [add(key) for key in ("full", "lock", "relative")]
    kept = [body, lock, relative, add("by-source"), add("by-event", event_id="held-event"),
            add("by-message", refs={"message_refs": [{"message_id": "held-message"}]}),
            add("by-run", run_id="busy")]
    active = _write(store, "busy", status="running")
    old_task = _write(store, "late", completed_at=env.now.timestamp() - 60)
    control = add("control")
    source = env.root / "conversations" / "threads" / "demo.json"
    refs = [str(_path(store, body)), str(_path(store, lock)) + ".lock", relative.content_path,
            "by-source", "held-event", "held-message"]
    write_private_json_file_atomic(source, ConversationThread("demo", "sample", metadata={"source_ref": refs}).to_dict())
    assert _activate(env)["state"] == "active"
    assert _complete(env) == dict(bodies=1, locks=1, retired=1, pinned=6, protected_group=1, open_run=1, recent_run=1)
    for item in (*kept, active, old_task):
        assert _path(store, item).read_bytes() == item.content.encode()
        assert _path(store, item).with_suffix(".txt.lock").is_file()
    _missing(_path(store, control))


def test_projection_keeps_shared_recent_and_unverified_rows(tmp_path, monkeypatch):
    env = _fixture(tmp_path, monkeypatch)
    store = env.store

    def write(key, content="same", kind="daily_event"):
        row = store.upsert_record(source_type=kind, source_id=key, title=key, content=content)
        return _materialize_legacy(store, row)

    first, other, recent, touched, mismatch = [write(name) for name in ("one", "two", "new", "touched", "mismatch")]
    kept = [first, other, recent, touched, mismatch, write("long", "文" * 12001), write("edges", " leading"),
            write("nul", "x\0y"), write("cr", "x\ry"), write("replacement", "x\ufffd"),
            write("action", kind="subagent_action_apply"), write("unknown", kind="other")]
    cutoff = env.now.timestamp() - 7 * 86400
    with store._connection() as conn:
        conn.execute("UPDATE records SET content_path=? WHERE id=?", (first.content_path, other.id))
        conn.execute("UPDATE records SET updated_at=? WHERE id=?", (cutoff, recent.id))
        conn.commit()
    os.utime(_path(store, touched), (cutoff + 1, cutoff + 1))
    _path(store, mismatch).write_bytes(b"diff")
    assert _activate(env)["state"] == "active"
    assert _complete(env) == dict(shared_path=1, unmanaged=1, recent=2, mismatch=1, long_or_hash_mismatch=1,
                                  whitespace=1, nul=1, cr=1, replacement=1, out_of_scope=2)
    assert all(_path(store, item).is_file() for item in kept)


@pytest.mark.parametrize("reproject", [False, True])
def test_large_projection_needs_a_current_path_index(tmp_path, monkeypatch, reproject):
    # 只检验路径投影是否有效，不让计时抢先截断。
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_MS", 60_000)
    env = _fixture(tmp_path, monkeypatch)
    store = env.store
    with store.connection_batch():
        items = [store.upsert_record(source_type="daily_event", source_id=str(i), title="event", content="short")
                 for i in range(257)]
    items = [_materialize_legacy(store, item) for item in items]
    assert _activate(env)["state"] == "active"

    def hold():
        for _ in range(32):
            attempt = _retire(env)
            if attempt["state"] != "references_pending":
                break
        assert attempt["state"] == "yielded" and not attempt.get("checked")
        assert all(_path(store, item).is_file() for item in items)

    def project():
        for _ in range(16):
            result = store.prune_derived_records(now=env.now, max_scan=128, protected_refs=())
            assert not result["deleted_ids"]
            if not result["partial"]:
                return
        pytest.fail("大库路径投影未完成")

    hold()
    project()
    with store._connection() as conn:
        conn.execute("UPDATE records SET content_path=? WHERE id=?", (items[0].content_path, items[1].id))
        conn.commit()
    if reproject:
        project()
    # 投影闭合后的新变更只作排除集（304）：未重建时脏行现指的路径本片保留，重建后按共享路径保留。
    held = dict(shared_path=1) if reproject else dict(projection_dirty=1)
    assert _complete(env) == dict(held, unmanaged=1, bodies=255, locks=255, retired=255)
    assert _path(store, items[0]).read_bytes() == b"short"
    assert all(not _path(store, item).exists() for item in items[2:])
