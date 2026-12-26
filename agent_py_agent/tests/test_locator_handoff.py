"""停服交接后，1208 可以直接解析遗留的定位提示。"""
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.artifacts import registry
from agent_py_agent.agent.artifacts import registry_locator as locator
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_artifact_locator_flush import _history, _ref, _request

KEPT_VIEW = False


@pytest.mark.parametrize("size", [45_000, 450_000])
def test_export_leaves_locator_database_closed(tmp_path, monkeypatch, capsys, size):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    for owner in (wiring.LOCAL, wiring.USER):
        home = ctx.home / "owners" / owner
        _history(home, 0, size)
        retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
        _empty_pointer(home, "leftover")
    opened = []
    connect = locator.connect_projection_sqlite

    def observe(path, *, timeout):
        opened.append(path)
        return connect(path, timeout=timeout)

    monkeypatch.setattr(locator, "connect_projection_sqlite", observe)
    listed = []
    names = locator.list_names_beneath

    def observe_listing(home, parts):
        if len(parts) == 5:
            listed.append((home, parts))
        return names(home, parts)

    monkeypatch.setattr(locator, "list_names_beneath", observe_listing)
    first = _export(capsys)
    assert len(listed) == 2
    listed.clear()
    again = _export(capsys)
    assert listed == []
    assert first["locator_cleanup"] == {"empty_pointers": 2, "empty_folders": 4}
    assert "locator_cleanup" not in again
    assert opened == []


@pytest.mark.parametrize("owner", [wiring.LOCAL, wiring.USER])
@pytest.mark.parametrize("cut", [b"", b"{", b"{}"])
def test_stopped_export_settles_only_empty_pointers(tmp_path, monkeypatch, capsys, owner, cut):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    home = ctx.home / "owners" / owner
    request = _request(home, owner, "late")
    record = registry.register_artifact(request)
    retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
    root = request.workspace_root
    locator.prepare_record(root, record)
    pointer = home.joinpath(*locator._pending_parts(record.artifact_id, root))
    other = _request(home, owner, "other")
    saved = registry.register_artifact(other)
    retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
    locator.prepare_record(other.workspace_root, saved)
    untouched = home.joinpath(*locator._pending_parts(saved.artifact_id, other.workspace_root))
    valid = untouched.read_bytes()
    pointer.write_bytes(cut)

    rc = wiring.main(["storage", "export-back", "--all", "--json"])
    steps = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert untouched.read_bytes() == valid
    if cut:
        assert rc == 1, steps
        assert "ARTIFACT_LOCATOR_PENDING" in steps[-1]["message"]
        assert pointer.read_bytes() == cut
    else:
        assert rc == 0, steps
        assert not pointer.exists()
        assert not pointer.parent.exists() and untouched.parent.exists()
        assert steps[-1]["reason"] == "ok" and steps[-1]["locator_cleanup"]["empty_pointers"] == 1
        assert all("没有待导回" not in step["message"] for step in steps)
        assert _ref(home, record.artifact_id)[1] == "late"
        assert registry.resolve_artifact_record(root, record.artifact_id) == record
        retire_parked_runtime_connections(home.joinpath(*locator._PARTS))


def _empty_pointer(home, key):
    pointer = home.joinpath(*locator._pending_parts(key, home / "runs" / key))
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.touch()
    return pointer


def _export(capsys):
    rc = wiring.main(["storage", "export-back", "--all", "--json"])
    steps = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rc == 0, steps
    return steps[-1]


def test_cleanup_counts_current_handoff_separately_from_history(tmp_path, monkeypatch, capsys):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    homes = []
    for owner, generation in ((wiring.LOCAL, None), (wiring.USER, "2")):
        wiring.seed(ctx.home, owner, generation)
        home = ctx.home / "owners" / owner
        retire_parked_runtime_connections(home / "runtime.db")
        homes.append(home)
        _empty_pointer(home, "first")
    wiring.finish(ctx)
    first = _export(capsys)
    assert first["reason"] == "ok" and first["locator_cleanup"]["empty_pointers"] == 2
    prior = _export(capsys)
    assert prior["reason"] == "handed_off" and "locator_cleanup" not in prior
    _empty_pointer(homes[-1], "next")
    current = _export(capsys)
    assert current["reason"] == "ok" and current["locator_cleanup"]["empty_pointers"] == 1
    assert "本次" in current["message"] and "上次" in current["message"]
    assert current["batch"] == prior["batch"] and current["at"] == prior["at"]
    assert _export(capsys) == prior


@pytest.mark.parametrize("owner", [wiring.LOCAL, wiring.USER])
def test_cleanup_keeps_new_pointer_and_unmanaged_folder(tmp_path, monkeypatch, capsys, owner):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    home = ctx.home / "owners" / owner
    request = replace(_request(home, owner, "current"), artifact_id="current")
    record = registry.register_artifact(request)
    retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
    locator.prepare_record(request.workspace_root, record)
    pointer = home.joinpath(*locator._pending_parts(record.artifact_id, request.workspace_root))
    valid = pointer.read_bytes()
    pointer.write_bytes(b"")
    unknown = pointer.parent.with_name("other")
    unknown.mkdir()
    old = _empty_pointer(home, "already_empty")
    old.unlink()
    unlink = locator.unlink_file_beneath

    def replace_after_removal(home, parts):
        removed = unlink(home, parts)
        assert removed and home.joinpath(*parts) == pointer
        pointer.write_bytes(valid)
        return removed

    monkeypatch.setattr(locator, "unlink_file_beneath", replace_after_removal)
    result = _export(capsys)
    assert not old.parent.exists()
    assert result["locator_cleanup"] == {"empty_pointers": 1, "empty_folders": 2}
    assert pointer.read_bytes() == valid and unknown.is_dir()
    assert "locator_cleanup" not in _export(capsys)
