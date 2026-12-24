"""退件后，真实前台重开 LocalStore，不继承维护片的短件票。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.local_storage import LocalStore, short_body_export
from agent_py_agent.agent.user_space import kept_files, storage_control
from agent_py_agent.tests import test_local_short_body_domain as local
from agent_py_agent.tests import test_short_body_rollback as rollback
from agent_py_agent.tests import test_storage_export_rerun as rerun
from agent_py_agent.tests import test_storage_wiring as wiring


def _open(root):
    store = LocalStore(root / "workspace/runtime/workspaces/ws/local_store/local.db")
    assert not getattr(store, "_short_body_ticket", None)
    return store


@pytest.mark.parametrize("resume", [False, True])
def test_three_foreground_updates_before_export_all(tmp_path, monkeypatch, capsys, resume):
    with kept_files.writable_process_scope(False):
        _run_three_foreground_updates_before_export_all(tmp_path, monkeypatch, capsys, resume)


def _run_three_foreground_updates_before_export_all(tmp_path, monkeypatch, capsys, resume):
    cases = rollback._home(tmp_path, monkeypatch, False)
    home = tmp_path.resolve() / "data"
    store = _open(cases[1][0])
    updated = [rollback._write_legacy(store, f"sample{i}", f"新版 {i}") for i in range(3)]
    paths = cases[1][2]
    stamps = {paths[i]: rollback._stamp(paths[i]) for i in range(3)}
    assert [v[-1] for v in stamps.values()] == [row.content.encode() for row in updated]
    if resume:
        # 在原版遇到第一条不匹配的位置中断：批次已冻结，当前页尚未登记。
        restore = short_body_export._restore_page
        stops = []

        def previous(conn, owner, rows, *args):
            for row in rows:
                if row["id"] is not None and short_body_export.inventory.version(row) != row["version"]:
                    stops.append(row["rowid"])
                    raise ValueError("LOCAL_STORE_EXPORT_INVENTORY_CHANGED")
            return restore(conn, owner, rows, *args)

        with monkeypatch.context() as patch:
            patch.setattr(short_body_export, "_restore_page", previous)
            rc, steps = rerun._json(capsys)
            assert (rc, steps[-1]["reason"], stops) == (1, "export_failed", [1])
        assert storage_control.pending(home)
        assert "请" not in steps[-1]["message"]
    rc, steps = rerun._json(capsys)
    assert rc == 0 and [m["step"] for m in steps] == wiring.STEPS
    assert steps[2]["short_bodies"] == {
        "restored": 9, "skipped": {"reexternalized": 3}, "samples": {"reexternalized": [1, 2, 3]},
    }
    assert not storage_control.pending(home)
    for root, before, files, _ in cases:
        assert wiring.markers(root) == before
        wiring._cold_runtime(root)
        assert all(p.read_bytes() == b"abc" for p in files[:6] if p not in stamps)
        assert not any(p.exists() for p in files[6:])
    assert {p: rollback._stamp(p) for p in stamps} == stamps
    before = rerun._tree(home)
    rc, steps = rerun._json(capsys)
    assert (rc, steps[-1]["reason"], steps[-1]["owners"]) == (0, "handed_off", 2)
    assert rerun._tree(home) == before


def _retired(tmp_path, monkeypatch, *, feishu=False):
    env = local._fixture(tmp_path, monkeypatch, feishu=feishu)
    rows = [rollback._write_legacy(env.store, title) for title in ("leave", "update", "remove")]
    receipt = local._activate(env)
    assert local._complete(env)["retired"] == len(rows)
    fresh = LocalStore(env.store.db_path)
    assert not getattr(fresh, "_short_body_ticket", None)
    return fresh, rows, local._spec(env, receipt)


@pytest.mark.parametrize("feishu", [False, True])
def test_delete_highest_and_reuse_with_external_long_body(tmp_path, monkeypatch, feishu):
    store, rows, spec = _retired(tmp_path, monkeypatch, feishu=feishu)
    erased = local._path(store, rows[-1])
    assert store.delete_record(rows[-1].id)
    local._missing(erased)
    new = local._write(store, "replacement", "新" * 12001)
    with store._connection() as conn:
        assert conn.execute("SELECT rowid FROM records WHERE id=?", (new.id,)).fetchone()[0] == 3
    body = store.root / new.content_path
    stamp = rollback._stamp(body)
    assert local._export(spec) == 1
    assert rollback._stamp(body) == stamp and stamp[-1] == new.content.encode()
    local._missing(erased)
    assert all(local._path(store, row).read_bytes() == row.content.encode() for row in rows[:2])


def test_missing_rewrite_is_not_restored_from_a_stale_approval(tmp_path, monkeypatch):
    store, _, spec = _retired(tmp_path, monkeypatch)
    row = rollback._write_legacy(store, "update", "新短文")
    path = local._path(store, row)
    path.unlink()
    with pytest.raises(ValueError, match="LOCAL_STORE_EXPORT_INVENTORY_CHANGED") as error:
        local._export(spec)
    assert not path.exists()
    assert "系统" in str(error.value) and "核对工作区" not in str(error.value)


@pytest.mark.parametrize("vanished", [True, False])
def test_ticketless_reader_checks_own_missing_complete_preview(tmp_path, monkeypatch, vanished):
    from agent_py_agent.agent.local_storage.body_chunks import delete_stored_body_in

    store, rows, _ = _retired(tmp_path, monkeypatch)
    row = rows[0]
    with store._connection() as conn:
        delete_stored_body_in(conn, row.id)
        conn.commit()
    local._missing(local._path(store, row))
    original = store._open_content
    error = NoFollowPathError("synthetic")
    error.unlinked_during_open = vanished
    attempts = []

    def missing(stored):
        attempts.append(stored)
        if len(attempts) == 1:
            raise error
        return original(stored)

    monkeypatch.setattr(store, "_open_content", missing)
    if not vanished:
        with pytest.raises(NoFollowPathError):
            store.get_record(row.id)
        assert len(attempts) == 1
    else:
        read = store.get_record(row.id)
        assert read.content == row.content and not read.content_path
        assert len(attempts) == 2


@pytest.mark.parametrize("complete", [True, False])
def test_ticketless_matches_rechecks_managed_missing_preview(tmp_path, monkeypatch, complete):
    from agent_py_agent.agent.local_storage import LocalRecordInput
    from agent_py_agent.agent.local_storage.body_chunks import delete_stored_body_in

    store, rows, _ = _retired(tmp_path, monkeypatch)
    row = rows[0]
    with store._connection() as conn:
        delete_stored_body_in(conn, row.id)
        conn.commit()
    local._missing(local._path(store, row))
    replacement = LocalRecordInput(row.source_type, row.source_id, row.title, row.content,
                                   row.metadata, record_id=row.id)
    if not complete:
        # 合成旧行只保留前几字；哈希仍对应完整请求，不能用截断的预览解释本次异常。
        with store._connection() as db:
            db.execute("UPDATE records SET content_preview=? WHERE id=?", (row.content[:2], row.id))
            db.commit()
    original = store._open_content
    attempts = []

    def vanished(stored):
        attempts.append(stored)
        if len(attempts) == 1:
            failure = NoFollowPathError("synthetic")
            failure.unlinked_during_open = True
            raise failure
        return original(stored)

    monkeypatch.setattr(store, "_open_content", vanished)
    if complete:
        assert store.record_matches(replacement)
        assert len(attempts) == 2
    else:
        with pytest.raises(NoFollowPathError):
            store.record_matches(replacement)
        assert len(attempts) == 1
