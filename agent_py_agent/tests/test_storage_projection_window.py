"""K2a 的跨库调度与派生投影续用。用真实合成库比较逐行删除与短正文退役集合。"""
from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.local_storage import LocalStore, records, short_body_export
from agent_py_agent.agent.local_storage.schema import _read_local_state
from agent_py_agent.agent.memory_store import retention_scan_budget
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.tests.test_local_short_body_domain import _activate, _complete, _fixture, _write
from agent_py_agent.tests.test_storage_activation_heal import _broken
from agent_py_agent.tests.test_storage_enabled import (
    MAIN,
    SHORT,
    _finish,
    _legacy_short_body,
    _store,
)
from agent_py_agent.tests.test_storage_enabled import home as home

_CUTOFF = 1_750_000_000
_PENDING = "LOCAL_STORE_PROJECTION_PENDING"


def _pad(store):
    # 权威记录仅作大库门槛填充，不参与候选和正文计数。真正比较的行全部经产品写入。
    with store._connection() as db:
        db.executemany(
            "INSERT INTO records (id,source_type,source_id,title,content_path,content_hash,created_at,updated_at) "
            "VALUES(?,'note',?,'padding',?,'',1,1)",
            ((f"pad-{i}", f"pad-{i}", f"files/pad-{i}.txt") for i in range(257)),
        )
        db.commit()


# 函数用途: 走到这几个库都切换完为止。一拍只切换一个，最后一个切换完就停，旧正文都还在。
def _switched(home, *stores):
    runner = activation.Activation(home)
    for _ in range(8):
        runner.tick()
        cursors = []
        for store in stores:
            with store._connection() as db:
                cursors.append(_read_local_state(db, records.SHORT_BODY_CURSOR))
        if all(cursors):
            return
    pytest.fail("没有切换完")


def _steps(store, cutoff=_CUTOFF, refs=(), *, remove=0, limit=256):
    for _ in range(50):
        result = store.prune_derived_records(before=cutoff, protected_refs=refs,
                                             max_scan=limit, max_delete=remove)
        assert result["scanned"] <= limit and len(result["deleted_ids"]) <= remove
        yield result
        if not result["partial"]:
            return
    pytest.fail(f"未收敛 {result['cursor']}")


def _phase(store):
    with store._connection() as db:
        return json.loads(_read_local_state(db, "derived_scan_cursor"))["phase"]


def test_ready_store_progresses_while_sibling_waits_and_does_not_complete_owner(home):
    root = home / "owners" / MAIN
    slow, slow_path, _ = _store(root, "a")
    ready, ready_path, _ = _store(root, "b")
    for store in (slow, ready):
        _pad(store)
    list(_steps(ready))
    runner = activation.Activation(home)
    for _ in range(24):
        runner.tick()
        with ready._connection() as db:
            cursor = json.loads(_read_local_state(db, records.SHORT_BODY_CURSOR) or "{}")
        if cursor.get("complete"):
            break
    assert cursor.get("complete") and cursor["after"] == cursor["through"]
    assert not ready_path.exists() and slow_path.is_file()
    assert not runner.idle
    assert control.status(home, owner=MAIN)["domains"][SHORT.name]["reason"] == _PENDING
    check = bodies.WorkspacePass()
    assert check.check(root) == _PENDING and check.selected is None
    assert check.projection_waits == {slow.db_path: _PENDING}
    list(_steps(slow))
    _finish(runner)
    assert not slow_path.exists()


def test_projection_wait_does_not_hide_or_extend_a_sibling_hold(home, monkeypatch):
    root = home / "owners" / MAIN
    slow, _, _ = _store(root, "a")
    broken, original, _ = _store(root, "b")
    _pad(slow)
    _switched(home, slow, broken)
    _broken(broken, True)
    initial = bodies.WorkspacePass()
    assert initial.check(root) == "LOCAL_STORE_ACTIVATION_HELD"
    assert initial.projection_waits == {slow.db_path: _PENDING}
    assert initial.plan.held[broken.db_path] == (2, 3, True)
    list(_steps(slow))
    following = bodies.WorkspacePass(plan=initial.plan)
    # 首次取引用发生在投影就绪后。只固定引用片时钟，不让主机耗时改变兄弟库的调度断言。
    now = retention_scan_budget.time.monotonic()
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: now))
    assert following.check(root) == "ready"
    assert following.selected == slow.db_path and original.is_file()
    assert following.plan.held[broken.db_path] == (2, 3, True)


def test_second_projection_check_can_only_defer_its_own_store(home, monkeypatch):
    root = home / "owners" / MAIN
    slow, original, _ = _store(root, "a")
    ready, _, _ = _store(root, "b")
    for store in (slow, ready):
        _pad(store)
        list(_steps(store))
    _switched(home, slow, ready)
    original_pins = bodies.current_retention_pins

    def change(*args, **kwargs):
        result = original_pins(*args, **kwargs)
        # 资格预检后，真实写入使一个库超过同步脏行上限。
        with slow._connection() as db:
            db.execute("UPDATE records SET title='changed'")
            db.commit()
        return result

    monkeypatch.setattr(bodies, "current_retention_pins", change)
    check = bodies.WorkspacePass()
    assert check.check(root) == "ready"
    assert check.selected == ready.db_path and original.is_file()
    assert check.projection_waits == {slow.db_path: _PENDING}
    with slow._connection() as db:
        db.execute("INSERT INTO metadata VALUES(?, '')", (short_body_export._STATE_KEY,))
        db.commit()
    assert bodies.WorkspacePass().check(root) == short_body_export.FTS_PENDING


def _birth_probe(root, born):
    # 只给本件临时库的身份读取补一项平台字段；事务、实际 inode/设备、游标和触发器仍由产品核对。
    observe = records._derived_window

    def probe(store, conn, job):
        assert store.db_path.is_relative_to(root)
        info = store.db_path.stat()
        identity = SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino, st_birthtime_ns=born)
        return observe(SimpleNamespace(db_path=SimpleNamespace(stat=lambda: identity)), conn, job)

    return probe


def test_rebuild_without_birth_evidence(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "local.db")
    _pad(store)
    # 先以出生戳见证，再切换到逻辑身份。两种身份不能接续同一见证。
    with monkeypatch.context() as first:
        first.setattr(records, "_derived_window", _birth_probe(tmp_path, 1_700_000_000_000_000_000))
        list(_steps(store))
    monkeypatch.setattr(records, "_derived_window", _birth_probe(tmp_path, None))
    assert next(_steps(store, _CUTOFF + 60))["cursor"]["phase"] == "reset"


def test_next_pass_reopens_the_delete_window_and_ages_out_conservative_groups(tmp_path):
    store = LocalStore(tmp_path / "local.db")
    held = _write(store, "held", status="running")
    expired = _write(store, "old")
    _pad(store)
    list(_steps(store))
    _write(store, "held", status="done")
    with store._connection() as db:
        db.execute("UPDATE records SET created_at=?,updated_at=? WHERE source_type='gateway_request'",
                   (_CUTOFF - 50, _CUTOFF - 50))
        db.commit()
    results = list(_steps(LocalStore(store.db_path), _CUTOFF + 60, remove=256))
    assert results[0]["cursor"]["phase"] not in {"reset", "scan"}
    assert {key for r in results for key in r["deleted_ids"]} == {expired.id}
    assert _phase(store) == "complete"
    released = list(_steps(store, _CUTOFF + 31 * 86400, remove=256))
    assert released[0]["cursor"]["phase"] == "reset"
    assert {key for r in released for key in r["deleted_ids"]} == {held.id}


@pytest.mark.parametrize("reason", ["fixed", "back", "schema", "epoch", "revision", "moved", "restart", "pid"])
def test_rebuild_when_witness_or_time_progress_is_lost(tmp_path, reason, monkeypatch):
    store = LocalStore(tmp_path / "local.db")
    _pad(store)
    list(_steps(store))
    with store._connection() as db:
        if reason == "schema":
            db.execute("CREATE INDEX synthetic_index ON records(title)")
        elif reason == "epoch":
            db.execute("UPDATE metadata SET value='1000' WHERE key='derived_scan_epoch'")
        elif reason == "revision":
            db.execute("UPDATE metadata SET value='1' WHERE key='derived_projection_revision'")
        db.commit()
    if reason == "restart":
        monkeypatch.setattr(records, "_derived_windows", SimpleNamespace())
    elif reason == "pid":
        # 模拟新进程拿到同库的旧见证，只替换内存见证，不动解释器或其他进程。
        prior = records._derived_windows.by_db[store.db_path]
        prior.identity = (-1, *prior.identity[1:])
    elif reason == "moved":
        other = LocalStore(tmp_path / "other/local.db")
        with store._connection() as source, other._connection() as destination:
            source.backup(destination)
        store = other
    cutoff = _CUTOFF + {"fixed": 0, "back": -1}.get(reason, 60)
    assert next(_steps(store, cutoff))["cursor"]["phase"] == "reset"


def _legacy(store, key, **extra):
    return _legacy_short_body(store, _write(store, key, **extra))[0]


def _branch(store, seed):
    randomizer = random.Random(seed)
    with store.connection_batch():
        rows = [_legacy(store, f"run-{i}", status="running" if i in (1, 3) else "done",
                        run_id=f"group-{i}") for i in range(16)]
    _pad(store)
    return rows, randomizer


def _change(store, rows, randomizer):
    _legacy(store, "run-1", status="done", run_id="group-1")
    _legacy(store, "run-2", status="running", run_id="group-2")
    _legacy(store, "bridge", run_id="group-3", task_id="group-4")
    alias = _legacy_short_body(
        store, store.upsert_record(source_type="memory", source_id="shared", title="alias", content="alias")
    )[0]
    for i in range(9, 16):
        _legacy(store, f"run-{i}", status=randomizer.choice(["running", "done"]),
                run_id=f"group-{i}", parent_id=f"group-{randomizer.randrange(1, 16)}")
    with store._connection() as db:
        db.execute("UPDATE records SET content_path=? WHERE id=?", (rows[5].content_path, alias.id))
        db.execute("UPDATE records SET created_at=?,updated_at=? WHERE source_type!='note'",
                   (_CUTOFF - 50, _CUTOFF - 50))
        db.commit()


@pytest.mark.parametrize("seed", range(32))
def test_reused_decisions_are_subset_of_fresh_projection(tmp_path, monkeypatch, seed):
    env = _fixture(tmp_path, monkeypatch, feishu=bool(seed % 2))
    rebuilt = LocalStore(env.root / "workspace/runtime/workspaces/ws-two/local_store/local.db")
    stores = (env.store, rebuilt)
    # 对照库从未有过投影，直接用相同的最终数据和新引用从零建图。
    pairs = [_branch(store, seed) for store in stores]
    rows = pairs[0][0]
    list(_steps(env.store, refs={rows[7].id}))
    ref = (rows[6].id, rows[6].content_path, "group-6")[seed % 3]
    pin = env.root / "conversations/threads/synthetic.json"
    write_private_json_file_atomic(pin, ConversationThread("synthetic", "example", metadata={"source_ref": ref}).to_dict())
    for store, (source, rng) in zip(stores, pairs, strict=True):
        _change(store, source, rng)
    before = []
    for store in stores:
        with store._connection() as db:
            before.append([tuple(row) for row in db.execute("SELECT * FROM records ORDER BY id")])
    assert before[0] == before[1]
    retired = []
    deleted = []
    for store in stores:
        work = list(_steps(store, _CUTOFF + 60, {ref}))
        if store is env.store:
            assert work[0]["cursor"]["phase"] not in {"reset", "scan"}
        else:
            assert work[0]["cursor"]["phase"] == "scan"
        assert _activate(env, store)["state"] == "active"
        _complete(SimpleNamespace(**{**vars(env), "store": store}))
        retired.append({row.id for row in rows if not store._content_file(row.id).exists()})
        removed = set()
        for result in _steps(store, _CUTOFF + 120, {ref}, remove=256):
            assert result["cursor"]["phase"] not in {"reset", "scan"}
            removed.update(result["deleted_ids"])
            if result["cursor"]["phase"] == "complete":
                break
        with store._connection() as db:
            remaining = {row[0] for row in db.execute("SELECT id FROM records")}
            assert removed == {row[0] for row in before[0]} - remaining
            pending = records._derived_pending_files(db)
            assert bool(pending) == (rows[5].id in removed) == result["partial"]
            if pending:
                assert [(entry["id"], entry["content_path"]) for entry in pending] == [(rows[5].id, rows[5].content_path)]
                shared = store._content_file(rows[5].id)
                alias_id = store.make_record_id("memory", "shared")
                assert shared.is_file()
                assert db.execute("SELECT content_path FROM records WHERE id=?", (alias_id,)).fetchone()[0] == rows[5].content_path
                db.execute("UPDATE records SET content_path=? WHERE id=?",
                           (store._stored_path(store._content_file(alias_id)), alias_id))
                db.commit()
        if pending:
            settled = list(_steps(store, _CUTOFF + 180, {ref}))
            assert not shared.exists() and settled[-1]["pending_files"] == 0
        deleted.append(removed)
    for actual, fresh in (retired, deleted):
        assert rows[0].id in actual
        assert actual <= fresh, (seed, actual - fresh)
        assert not actual.intersection({rows[i].id for i in (1, 2, 3, 4, 6, 7)})
    assert rows[5].id not in retired[0]


def test_single_slice_rebuild_restarts_age_instead_of_adding_two_absolute_dates(tmp_path):
    store = LocalStore(tmp_path / "local.db")
    held = _legacy(store, "late", status="running")
    list(_steps(store))
    # 两行投影（一路径、一组）在单片内清空并重建，不经过下一次 reset 调用。
    assert list(_steps(store))[0]["cursor"]["phase"] == "delete"
    _legacy(store, "late", status="done")
    with store._connection() as db:
        db.execute("UPDATE records SET created_at=?,updated_at=?", (_CUTOFF - 50, _CUTOFF - 50))
        db.commit()
    early = list(_steps(store, _CUTOFF + 60, remove=256))
    assert not any(item["deleted_ids"] for item in early) and store.get_record(held.id) is not None
    released = list(_steps(store, _CUTOFF + 31 * 86400, remove=256))
    assert [key for item in released for key in item["deleted_ids"]] == [held.id]
    assert store.get_record(held.id) is None and not store._content_file(held.id).exists()
