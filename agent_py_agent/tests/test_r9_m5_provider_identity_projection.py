from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.user_space import provider_identity_projection as projection

_PARTS = "identity/provider_identity/feishu.jsonl"


def _record(subject="ou_One", name="同名", **extra):
    return {
        "schema_version": "provider-identity.v1", "provider": "feishu",
        "provider_subject_id": subject, "owner_kind": "user", "owner_id": subject,
        "display_name": name, **extra,
    }


def _encode(row):
    return json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n"


def _ledger(root, data):
    path = root / _PARTS
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _append(path, data):
    with path.open("ab") as handle:
        handle.write(data)


def _read(root: Path):
    return projection.read_provider_identity_projection(root, "feishu")


def test_large_ledger_incremental_append_and_unchanged_snapshot(tmp_path, monkeypatch):
    payload = {"extension": {"segments": ["😀" * 120, {"key": "literal"}]}}
    rows = [_record(f"ou_{index:05}", **payload) for index in range(5000)]
    initial = b"".join(map(_encode, rows))
    assert len(initial) > 2 * 1024 * 1024
    path = _ledger(tmp_path, initial)
    real_read = os.read
    read_sizes = []

    def measured(descriptor, size):
        block = real_read(descriptor, size)
        read_sizes.append(len(block))
        return block

    monkeypatch.setattr(projection.os, "read", measured)
    original = _read(tmp_path)
    assert sum(read_sizes) == len(initial)
    assert max(read_sizes) <= projection._READ_BYTES
    assert tuple(original.latest_rows()) and len(original.subjects_for_display_name("同名")) == 5000
    assert projection.provider_identity_row_to_dict(original.latest("ou_00000")) == rows[0]
    assert original.errors == ()
    read_sizes.clear()
    assert _read(tmp_path) is original
    assert sum(read_sizes) == 2 * projection._ANCHOR_BYTES

    suffix = _encode(_record("ou_00000", "新名字", owner_id="ou_other"))
    read_sizes.clear()
    _append(path, suffix)
    updated = _read(tmp_path)
    assert sum(read_sizes) == len(suffix) + 2 * projection._ANCHOR_BYTES
    assert updated.subjects_for_display_name("新名字") == ("ou_00000",)
    assert len(updated.subjects_for_display_name("同名")) == 4999
    assert updated.subjects_for_owner_id("ou_00000") == ()
    assert updated.subjects_for_owner_id("ou_other") == ("ou_00000",)
    assert original.latest("ou_00000")["display_name"] == "同名"
    assert sum(left is not right for left, right in zip(
        original._subjects.chunks, updated._subjects.chunks,
    )) == 1


def test_latest_subject_per_tenant_and_literal_payload_are_immutable(tmp_path):
    first = _record(tenant_or_app_key="t.1", extension={"objects": [1, {"escaped": True}]})
    second = _record(tenant_or_app_key="t.2", name="历史", status="disabled")
    newest = {**first, "display_name": "最新"}
    other = _record("ou_one", "最新", tenant_or_app_key="t.3")
    _ledger(tmp_path, b"\n".join(_encode(row) for row in (first, second, newest, other)))
    view = _read(tmp_path)
    assert view.errors == ()
    assert view.latest("ou_One") is view.tenant_rows("ou_One")["t.1"]
    assert view.tenant_rows("ou_One")["t.2"]["status"] == "disabled"
    assert view.subjects_for_display_name("最新") == ("ou_One", "ou_one")
    assert view.subjects_for_display_name("历史") == ()
    assert view.subjects_for_normalized_id("ou_ONE") == ("ou_One", "ou_one")
    assert view.subjects_for_owner_id("ou_One") == ("ou_One",)
    assert projection.provider_identity_row_to_dict(view.latest("ou_One")) == newest
    with pytest.raises(TypeError):
        view.tenant_rows("ou_One")["t.2"]["status"] = "active"
    with pytest.raises(TypeError):
        view.latest("ou_One")["extension"]["objects"][1]["escaped"] = False


def test_valid_legacy_tail_and_torn_tail_follow_same_offset(tmp_path):
    first = _encode(_record(name="第一行"))
    second = _encode(_record("ou_Two", name="第二行"))
    torn = _encode(_record("ou_Three", name="恢复"))
    cut = len(torn) - 8
    path = _ledger(tmp_path, first + second[:-1])
    original = _read(tmp_path)
    assert original.latest("ou_Two")["display_name"] == "第二行"
    assert original.errors == ()
    _append(path, b"\n" + torn[:cut])
    incomplete = _read(tmp_path)
    assert incomplete.latest("ou_Two") is not None
    assert incomplete.latest("ou_Three") is None
    assert incomplete.errors[0]["line_number"] == 3
    assert incomplete.errors[0]["byte_offset"] == len(first + second)
    _append(path, torn[cut:] + b" \t\r")
    complete = _read(tmp_path)
    assert complete.latest("ou_Three")["display_name"] == "恢复"
    assert complete.errors == () and complete.unterminated_blank_tail
    _append(path, b"\n")
    assert not _read(tmp_path).unterminated_blank_tail
    assert incomplete.errors and original.errors == ()


def test_diagnostics_are_strict_bounded_and_recover_next_valid_line(tmp_path, monkeypatch):
    monkeypatch.setattr(projection, "PROVIDER_IDENTITY_MAX_RECORD_BYTES", 384)
    monkeypatch.setattr(projection, "_READ_BYTES", 29)
    data = (
        b'{"provider":"feishu","provider":"local"}\n'
        b'[1]\r\n'
        b'\xff\n'
        + _encode(_record(tenant_or_app_key=None))
        + _encode(_record("ou_invalid/path"))
        + _encode(_record(display_name=3))
        + _encode(_record(extension={"bad": float("inf")}))
        + b"z" * 1024 + b"\n"
        + _encode(_record("ou_Valid", provider="local", owner_id="main", owner_kind="main"))
    )
    _ledger(tmp_path, data)
    view = _read(tmp_path)
    assert view.latest("ou_Valid")["provider"] == "local"
    assert [issue["code"] for issue in view.errors] == [
        "duplicate_json_key", "invalid_identity_record", "invalid_json", "invalid_identity_record",
        "invalid_identity_record", "invalid_identity_record", "non_finite_json_number", "record_too_large",
    ]
    assert [issue["line_number"] for issue in view.errors] == list(range(1, 9))
    with pytest.raises(TypeError):
        view.errors[0]["code"] = "fake"


def test_same_size_rewrite_shrink_anchor_break_growth_and_new_inode(tmp_path):
    path = _ledger(tmp_path, _encode(_record(name="before")))
    previous = _read(tmp_path)
    inode = path.stat().st_ino
    path.write_bytes(_encode(_record(name="change")))
    assert path.stat().st_ino == inode
    changed = _read(tmp_path)
    assert changed.latest("ou_One")["display_name"] == "change"
    assert previous.latest("ou_One")["display_name"] == "before"

    with path.open("r+b") as handle:
        handle.write(_encode(_record(name="mutate")) + _encode(_record("ou_New", "new")))
    grown = _read(tmp_path)
    assert grown.latest("ou_One")["display_name"] == "mutate"
    assert grown.latest("ou_New") is not None

    path.write_bytes(_encode(_record("ou_Short", "x")))
    assert _read(tmp_path).latest("ou_New") is None
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(_encode(_record("ou_Replacement")))
    os.replace(replacement, path)
    rotated = _read(tmp_path)
    assert rotated.latest("ou_Short") is None
    assert rotated.latest("ou_Replacement") is not None


def test_equal_metadata_rewrite_does_not_reuse_stale_projection(tmp_path, monkeypatch):
    path = _ledger(tmp_path, _encode(_record(name="before")))
    original_stat = path.stat()
    make_generation = projection._generation

    def same_file_timestamp(info, parents, changed_ns):
        generation = make_generation(info, parents, changed_ns)
        return replace(generation, mtime_ns=original_stat.st_mtime_ns, ctime_ns=original_stat.st_ctime_ns)

    monkeypatch.setattr(projection, "_generation", same_file_timestamp)
    previous = _read(tmp_path)
    path.write_bytes(_encode(_record(name="change")))
    assert (path.stat().st_ino, path.stat().st_size) == (original_stat.st_ino, original_stat.st_size)
    assert _read(tmp_path).latest("ou_One")["display_name"] == "change"
    assert previous.latest("ou_One")["display_name"] == "before"


def test_reopens_exact_parent_chain_during_concurrent_atomic_replace(tmp_path, monkeypatch):
    path = _ledger(tmp_path, _encode(_record(name="旧代")))
    replacement = path.parent.with_name("provider_identity_replacement")
    replacement.mkdir()
    (replacement / path.name).write_bytes(_encode(_record(name="新代")))
    reader_at_old_file = Event()
    publish_replacement = Event()
    real_read = os.read
    calls = []

    def pause_first_read(descriptor, size):
        if not calls:
            calls.append(descriptor)
            reader_at_old_file.set()
            assert publish_replacement.wait(5)
        return real_read(descriptor, size)

    monkeypatch.setattr(projection.os, "read", pause_first_read)
    with ThreadPoolExecutor(max_workers=2) as executor:
        try:
            first_read = executor.submit(_read, tmp_path)
            assert reader_at_old_file.wait(5)
            concurrent_read = executor.submit(_read, tmp_path)
            path.parent.rename(path.parent.with_name("retired"))
            replacement.rename(path.parent)
        finally:
            publish_replacement.set()
        first = first_read.result(timeout=5)
        assert first is concurrent_read.result(timeout=5)
    assert first.latest("ou_One")["display_name"] == "新代"


def test_missing_and_unsafe_ledgers_do_not_return_stale_or_create_paths(tmp_path):
    missing = _read(tmp_path)
    assert missing.errors == () and not list(missing.latest_rows())
    assert not (tmp_path / "identity").exists()

    path = _ledger(tmp_path, _encode(_record()))
    assert _read(tmp_path).latest("ou_One") is not None
    target = path.with_name("existing-outside-ledger.jsonl")
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(NoFollowPathError):
        _read(tmp_path)
    path.unlink()
    os.link(target, path)
    with pytest.raises(NoFollowPathError):
        _read(tmp_path)
    path.unlink()
    path.parent.rename(tmp_path / "other_parent")
    path.parent.symlink_to(tmp_path / "other_parent", target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        _read(tmp_path)
    path.parent.unlink()
    assert _read(tmp_path) is missing


def test_portable_generation_uses_verified_path_and_actual_read_handle(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import nofollow_fs

    monkeypatch.setattr(projection, "_WINDOWS", True)
    monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    assert not list(_read(tmp_path).latest_rows())
    path = _ledger(tmp_path, _encode(_record(name="初始")))
    first = _read(tmp_path)
    assert _read(tmp_path) is first
    _append(path, _encode(_record(name="追加")))
    assert _read(tmp_path).latest("ou_One")["display_name"] == "追加"

    original_inspect = projection.inspect_file_snapshot_beneath
    next_path = path.with_suffix(".next")
    next_path.write_bytes(_encode(_record(name="轮换")))
    replaced = []

    def replace_after_inspection(*args):
        snapshot = original_inspect(*args)
        if not replaced:
            os.replace(next_path, path)
            replaced.append(True)
        return snapshot

    monkeypatch.setattr(projection, "inspect_file_snapshot_beneath", replace_after_inspection)
    assert _read(tmp_path).latest("ou_One")["display_name"] == "轮换"
    assert replaced

    target = path.with_suffix(".target")
    path.rename(target)
    os.link(target, path)
    with pytest.raises(NoFollowPathError):
        _read(tmp_path)


def test_tenant_row_order_and_qualified_legacy_owner(tmp_path):
    first = _record("ou_first", "原始", tenant_or_app_key="tenant-one")
    second = _record("ou_second", "第二位", tenant_or_app_key="tenant-two", owner_id="local/legacy")
    third = _record("ou_first", "其它租户", tenant_or_app_key="tenant-three")
    latest = {**first, "display_name": "最新"}
    path = _ledger(tmp_path, b"".join(map(_encode, (first, second, third))))
    original = _read(tmp_path)
    _append(path, _encode(latest))
    view = _read(tmp_path)
    assert list(original.tenant_rows_in_ledger_order()) == [first, second, third]
    assert list(view.tenant_rows_in_ledger_order()) == [latest, second, third]
    assert view.subjects_for_owner_id("local/legacy") == ("ou_second",)
