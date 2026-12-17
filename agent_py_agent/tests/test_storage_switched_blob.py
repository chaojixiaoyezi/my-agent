"""切换后的外置结果、历史低头和同一冻结批次；只用本次临时户和合成盘点。"""

from contextlib import contextmanager

import pytest

from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.runtime_db import storage_generation as generation
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import (
    owner_state,
    storage_control,
    storage_export,
    storage_handoff,
)
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_storage_export_back import _metadata, _query, _toy_fence


def _switched(base, patch, prior):
    ctx = wiring.setup_toy(base.resolve(), patch)
    roots = []
    for owner in (wiring.LOCAL, wiring.USER):
        wiring.seed(ctx.home, owner, prior)
        root = ctx.home / "owners" / owner
        # 第二户两个键都已存在（含空字符串），原版 INSERT OR IGNORE 必须逐键保留。
        if owner == wiring.USER:
            with RuntimeRepository(root / "runtime.db").transaction() as db:
                db.executemany("INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                               zip(wiring.HEADERS[1:], ("", "absent")))
        roots.append(root)
    before = [wiring.markers(root) for root in roots]
    wiring.finish(ctx)
    assert all(wiring.markers(root)[0] == "3" for root in roots)
    return ctx.home, roots, before


def _put(root, *, operation="synthetic", marker="x"):
    _, blob = blobs.externalize_tool_result({"output": marker * 8192}, min_chars=1024)
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        blobs.commit_tool_result_blob(conn, root, operation, blob)
    return blob


def _references(root):
    return _query(root / "runtime.db", "SELECT blob_ref FROM tool_operation_result_blobs")


def _native(base, prior):
    with RuntimeRepository(base / "runtime.db").transaction() as conn:
        conn.executemany("INSERT INTO metadata VALUES (?, ?)",
                         [(k, v) for k, v in zip(wiring.HEADERS, prior) if v is not None])
        schema.ensure_tool_result_blob_schema_generation(conn)
    return wiring.markers(base)


def _handoff(home, **options):
    saved, specs = storage_handoff.freeze((home,))
    fence = _toy_fence()
    assert storage_export.export_back(specs, sealed=True, fence=fence, **options) == len(specs)
    # 已降代未交接也能续原票，不能以新头重签。
    assert storage_handoff.freeze((home,)) == (saved, specs)
    assert storage_export.export_back(specs, sealed=True, fence=fence) == len(specs)
    storage_handoff.handoff((home,), saved, fence)
    assert not storage_control.pending(home)


@pytest.mark.parametrize("prior", [None, "0", "1", "2"])
@pytest.mark.parametrize("write", [False, True])
def test_frozen_export_returns_exact_native_headers(tmp_path, monkeypatch, prior, write):
    home, roots, before = _switched(tmp_path, monkeypatch, prior)
    expected = []
    for i, (root, headers) in enumerate(zip(roots, before)):
        wanted = _native(tmp_path / f"native-{i}", headers) if write else headers
        expected.append(wanted)
        old = _metadata(root)
        if write:
            blob = _put(root)
            assert _references(root) == [(blob.ref,)]
        with RuntimeRepository(root / "runtime.db").transaction() as conn:
            assert generation.storage_headers(conn) == (dict(zip(wiring.HEADERS, wanted)), True)
            if wanted[0] == "2":
                assert not schema.ensure_tool_result_blob_schema_generation(conn)
            assert not conn.in_transaction
        if not write or prior == "2":
            assert _metadata(root) == old
        assert wiring.markers(root) == ("3", *headers[1:])
    _handoff(home)
    assert [wiring.markers(root) for root in roots] == expected


def _old_settlement(root):
    # 复现旧版已经正常提交外置引用、却仍保存低头的历史库。
    record = _metadata(root)[generation._STORAGE_PRIOR_KEY]
    blob = _put(root)
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        conn.execute("UPDATE metadata SET value=? WHERE key=?", (record, generation._STORAGE_PRIOR_KEY))
    return blob


@pytest.mark.parametrize("prior", [None, "0", "1"])
def test_historical_reference_only_heals_during_verified_export(tmp_path, monkeypatch, prior):
    home, roots, before = _switched(tmp_path, monkeypatch, prior)
    expected = [_native(tmp_path / f"native-{i}", headers) for i, headers in enumerate(before)]
    for root in roots:
        blob = _old_settlement(root)
        old = _metadata(root)
        with pytest.raises(RuntimeError, match="STORAGE_FENCE_EXPORT_REQUIRED"):
            generation.restore_storage_generation(root / "runtime.db")
        assert _metadata(root) == old and _references(root) == [(blob.ref,)]
    _handoff(home)
    assert [wiring.markers(root) for root in roots] == expected
    assert all(_references(root) == [(blob.ref,)] for root in roots)


def test_first_reference_rolled_back_with_header(tmp_path, monkeypatch):
    _, roots, _ = _switched(tmp_path, monkeypatch, "1")
    root = roots[0]
    before = _metadata(root)
    _, blob = blobs.externalize_tool_result({"output": "test"}, min_chars=1)
    with pytest.raises(InterruptedError), blobs.locked_tool_result_blob_commit(root, blob):
        with RuntimeRepository(root / "runtime.db").transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            blobs.commit_tool_result_blob(conn, root, "synthetic", blob, shard_locked=True)
            assert generation.storage_headers(conn)[0]["schema_generation"] == "2"
            assert _metadata(root) == before and not _references(root)
            raise InterruptedError
    assert _metadata(root) == before and not _references(root)


def test_first_reference_after_freeze_cannot_reuse_old_authority(tmp_path, monkeypatch):
    home, roots, _ = _switched(tmp_path, monkeypatch, "0")
    root = roots[0]
    _, specs = storage_handoff.freeze((home,))
    _put(root)
    with pytest.raises(owner_state.OwnerStateError, match="HEADER_CHANGED"):
        storage_export.export_back(specs, sealed=True, fence=_toy_fence())
    assert wiring.markers(root)[0] == "3" and storage_control.pending(home)


def test_first_reference_after_claim_settles_without_changing_frozen_header(tmp_path, monkeypatch):
    home, roots, before = _switched(tmp_path, monkeypatch, "1")
    expected = [_native(tmp_path / f"native-{i}", headers) for i, headers in enumerate(before)]

    def overlap():
        for root in roots:
            old = _metadata(root)
            assert len(old[generation.EXPORT_TOKEN_KEY]) == 64
            blob = _put(root)
            assert _metadata(root) == old and _references(root) == [(blob.ref,)]
            with pytest.raises(RuntimeError, match="STORAGE_FENCE_EXPORT_CONFLICT"):
                generation.restore_storage_generation(root / "runtime.db")
            assert _metadata(root) == old and _references(root) == [(blob.ref,)]

    _handoff(home, before_restore=overlap)
    assert [wiring.markers(root) for root in roots] == expected
    assert all(len(_references(root)) == 1 for root in roots)


def test_abandoned_export_allows_more_results_then_resumes(tmp_path, monkeypatch):
    home, roots, before = _switched(tmp_path, monkeypatch, None)
    expected = [_native(tmp_path / f"native-{i}", headers) for i, headers in enumerate(before)]
    frozen = storage_handoff.freeze((home,))

    def pause():
        raise InterruptedError("synthetic export interruption before restore")

    with pytest.raises(InterruptedError, match="synthetic export interruption"):
        storage_export.export_back(frozen[1], sealed=True, fence=_toy_fence(), before_restore=pause)

    saved_refs = []
    for root in roots:
        old = _metadata(root)
        assert len(old[generation.EXPORT_TOKEN_KEY]) == 64
        assert not _references(root)
        first = _put(root)
        assert _metadata(root) == old and _references(root) == [(first.ref,)]
        second = _put(root, operation="synthetic-followup", marker="y")
        refs = {(first.ref,), (second.ref,)}
        assert len(refs) == 2 and set(_references(root)) == refs
        assert _metadata(root) == old
        saved_refs.append(refs)

    assert storage_handoff.freeze((home,)) == frozen
    _handoff(home)
    assert [wiring.markers(root) for root in roots] == expected
    assert [set(_references(root)) for root in roots] == saved_refs


def test_failed_restore_preserves_record_and_ticket_then_resumes(tmp_path, monkeypatch):
    home, roots, before = _switched(tmp_path, monkeypatch, "0")
    root = roots[0]
    _old_settlement(root)
    path = root / "runtime.db"
    saved, specs = storage_handoff.freeze((home,))
    ticket = {}
    transaction = RuntimeRepository.transaction

    @contextmanager
    def interrupted(repo):
        with transaction(repo) as conn:
            yield conn
            if repo.db_path == path and generation.storage_headers(conn)[1] is False:
                rows = dict(conn.execute("SELECT key,value FROM metadata"))
                assert generation.EXPORT_TOKEN_KEY not in rows and generation._STORAGE_PRIOR_KEY not in rows
                assert rows["schema_generation"] == "2"
                raise InterruptedError

    def pause():
        ticket.update(_metadata(root))
        token = ticket[generation.EXPORT_TOKEN_KEY]
        with pytest.raises(RuntimeError, match="EXPORT_CONFLICT"):
            generation.restore_storage_generation(path, export_token="wrong")
        with pytest.raises(RuntimeError, match="HEADER_CHANGED"):
            generation.restore_storage_generation(path, export_token=token,
                                                  expected_prior=dict(zip(wiring.HEADERS, ("1", None, None))))
        assert _metadata(root) == ticket
        patch.setattr(RuntimeRepository, "transaction", interrupted)

    with monkeypatch.context() as patch:
        with pytest.raises(InterruptedError):
            storage_export.export_back(specs, sealed=True, fence=_toy_fence(), before_restore=pause)
    assert _metadata(root) == ticket
    assert storage_handoff.freeze((home,)) == (saved, specs)
    _handoff(home)
    assert wiring.markers(root) == _native(tmp_path / "native", before[0])


@pytest.mark.parametrize("record", ['{}', '{"schema_generation":"1","schema_generation":"0"}'])
def test_invalid_prior_never_replaced_on_publish(tmp_path, monkeypatch, record):
    _, roots, _ = _switched(tmp_path, monkeypatch, "1")
    root = roots[0]
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        conn.execute("UPDATE metadata SET value=? WHERE key=?", (record, generation._STORAGE_PRIOR_KEY))
    old = _metadata(root)
    with pytest.raises(ValueError):
        _put(root)
    assert _metadata(root) == old and not _references(root)
