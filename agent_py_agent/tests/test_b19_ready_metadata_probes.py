"""通过真实就绪查找与对账核对叶子探针和原子换代。"""

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import io, request_ready_index, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield


def _enqueue(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request_worker.ensure_gateway_folders(paths)
    payload = {
        "id": "one", "kind": "ask", "status": "pending", "user_id": "owner",
        "created_at": 1.0, "goal": "alpha",
    }
    target = io.write_gateway_request(paths, payload)
    return paths, target, payload


def _capture_leaf_probes(monkeypatch, target):
    probes = []
    original = Path.lstat

    def record(path):
        info = original(path)
        if path == target:
            probes.append(info.st_ino)
        return info

    monkeypatch.setattr(Path, "lstat", record)
    return probes


def _replace_canonical(target, payload):
    staged = target.with_suffix(".staged")
    staged.write_text(json.dumps(payload), encoding="utf-8")
    staged.replace(target)


def test_ready_selection_checks_leaf_once_on_each_side_of_read(tmp_path, monkeypatch):
    paths, target, payload = _enqueue(tmp_path)
    probes = _capture_leaf_probes(monkeypatch, target)

    selection = request_ready_index.select_ready_requests(paths.inbox)

    assert selection.candidates == ((target, payload),)
    assert not selection.stale_names
    assert len(probes) == 2, f"selected leaf stamp probes={len(probes)}"
    assert probes[0] == probes[1]


def test_changed_known_leaf_rechecks_before_catalog_publication(tmp_path, monkeypatch):
    paths, target, payload = _enqueue(tmp_path)
    updated = dict(payload, goal="bravo")
    _replace_canonical(target, updated)
    probes = _capture_leaf_probes(monkeypatch, target)

    request_ready_index.reconcile_ready_slice(paths.inbox, stale_names=(target.name,))

    assert len(probes) == 3, f"reconciled leaf stamp probes={len(probes)}"
    assert len(set(probes)) == 1
    assert request_ready_index.select_ready_requests(paths.inbox).candidates == ((target, updated),)


@pytest.mark.parametrize("replace_before_read", [True, False], ids=["before-read", "after-read"])
def test_selection_rejects_atomic_generation_change_until_reconciled(tmp_path, monkeypatch, replace_before_read):
    paths, target, payload = _enqueue(tmp_path)
    updated = dict(payload, goal="bravo")
    old_inode = target.lstat().st_ino
    read = io.read_json_snapshot
    reads = []

    def read_with_swap(path, **options):
        if path != target or reads:
            return read(path, **options)
        reads.append(path)
        if replace_before_read:
            _replace_canonical(target, updated)
        report = read(path, **options)
        if not replace_before_read:
            _replace_canonical(target, updated)
        return report

    with monkeypatch.context() as injection:
        injection.setattr(io, "read_json_snapshot", read_with_swap)
        selection = request_ready_index.select_ready_requests(paths.inbox)

    assert reads == [target]
    assert target.lstat().st_ino != old_inode
    assert selection.candidates == ()
    assert selection.stale_names == (target.name,)
    assert json.loads(target.read_text()) == updated
    request_ready_index.reconcile_ready_slice(paths.inbox, stale_names=selection.stale_names)
    ready = request_ready_index.select_ready_requests(paths.inbox)
    assert ready.candidates == ((target, updated),)
    claim = request_worker.claim_request(paths, ready.candidates[0][0], admission_snapshot=ready.candidates[0][1])
    assert claim is not None and claim.request_id == target.stem
    assert json.loads(claim.path.read_text())["goal"] == "bravo"
    assert not target.exists()
