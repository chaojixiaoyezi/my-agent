"""只用临时户，旧文件可有组/其它读权限；新状态库和回导文件仍是私有件。"""
from __future__ import annotations

import stat
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_export
from agent_py_agent.tests.test_core_state import KINDS, M, _path, _proof, _write_projection
from agent_py_agent.tests.test_storage_export_back import _toy_fence

_DENIED = "OWNER_STATE_PERMISSION_DENIED"


def _create(base, kind):
    root = base.resolve() / "owners" / kind
    root.mkdir(mode=0o700, parents=True)
    db = root / "runtime.db"
    ensure_private_sqlite_birth(db)
    RuntimeRepository(db)
    assert raise_storage_generation(db)
    path = _path(root, M)
    write_private_json_file_atomic(path, {"schema_generation": 1, "maintenance_epoch": 1, "unknown": 3})
    return root


def _paths(root):
    path = _path(root, M)
    return root, path.parent, path, path.with_name(path.name + ".lock"), root / "runtime.db"


def _modes(root):
    return tuple(stat.S_IMODE(p.lstat().st_mode) for p in _paths(root))


def _public(root):
    for p, mode in zip(_paths(root), (0o755, 0o755, 0o644, 0o644, 0o644)):
        p.chmod(mode)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("index", range(5), ids=["owner", "parent", "source", "sidecar", "runtime"])
def test_legacy_modes_import_without_repair(tmp_path, kind, index):
    root = _create(tmp_path, kind)
    _paths(root)[index].chmod(0o755 if index < 2 else 0o644)
    before = _modes(root)
    assert core.route(_path(root, M), M).routed() is False
    assert state.activate(root, M, ready=True) == state.Result("imported", 1, True, 1)
    assert core.route(_path(root, M), M).routed() is True
    assert _write_projection(root).ran
    assert core.Snapshot(*state.read_snapshot(root, M)).payload(M)["unknown"] == 3
    assert _modes(root) == before
    assert stat.S_IMODE((root / "owner_state.sqlite3").stat().st_mode) == 0o600
    for side in root.glob("owner_state.sqlite3-*"):
        assert stat.S_IMODE(side.stat().st_mode) == 0o600


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("retire", [False, True])
def test_all_legacy_modes_retire_and_export(tmp_path, kind, retire):
    root = _create(tmp_path, kind)
    _public(root)
    assert _write_projection(root).ran
    assert _modes(root) == (0o755, 0o755, 0o644, 0o644, 0o644)
    path = _path(root, M)
    expected = path.read_bytes()
    assert state.activate(root, M, ready=True).state == "imported"
    if retire:
        assert state.retire_source(root, M, ready=True, proof=_proof(root, M),
                                   deadline_s=time.monotonic() + 30) == state.RetireResult("retired", 2)
    rev, _, epoch = state.read_snapshot(root, M)
    grant = storage_export.Grant(M, rev, (M.sources[0].pattern,))
    spec = storage_export.OwnerExport(root, epoch, (grant,))
    assert storage_export.export_back((spec,), sealed=True, fence=_toy_fence()) == 1
    assert not state.domain_moved(root, M)
    assert path.read_bytes() == expected and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(root.stat().st_mode) == stat.S_IMODE(path.parent.stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "runtime.db").stat().st_mode) == 0o644


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("index", range(5), ids=["owner", "parent", "source", "sidecar", "runtime"])
def test_permission_refusal_is_not_a_json_route(tmp_path, kind, index):
    root = _create(tmp_path, kind)
    _paths(root)[index].chmod(0o775 if index < 2 else 0o664)
    path = _path(root, M)
    before = _modes(root), path.read_bytes()
    assert state.activate(root, M, ready=True) == state.Result(_DENIED)
    refusal = state.domain_moved(root, M)
    assert refusal == state.Refusal(_DENIED)
    with pytest.raises(state.AccessDenied, match=_DENIED):
        bool(refusal)
    assert core.route(path, M).routed() == refusal
    with pytest.raises(state.AccessDenied, match=_DENIED):
        _write_projection(root)
    home = SimpleNamespace(owner_home_dir=root)
    result = maintenance.run_owner_retention_if_due(home, now=20, include_global_indexes=False)
    assert not result.ran and result.status == _DENIED
    assert not maintenance.owner_maintenance_due(root, now=20)
    assert (_modes(root), path.read_bytes()) == before
    assert not (root / "owner_state.sqlite3").exists()


def test_permission_refusal_does_not_abort_page_or_overwrite_moved(tmp_path):
    first = _create(tmp_path, KINDS[0])
    second = _create(tmp_path, KINDS[1])
    assert state.activate(first, M, ready=True).changed and state.domain_moved(first, M)
    proof = _proof(first, M)
    before = _path(first, M).read_bytes()
    first.chmod(0o775)
    owners = tmp_path.resolve() / "owners"
    cursor, results = state.advance_slice(owners, M, cursor=state.Cursor(), limit=3, ready=True)
    assert cursor.done and results == (state.Result(_DENIED), state.Result("imported", 1, True, 1))
    assert state.retire_source(first, M, proof=proof, ready=True,
                               deadline_s=time.monotonic() + 30) == state.RetireResult(_DENIED)
    assert state.domain_moved(first, M) == state.Refusal(_DENIED)
    with pytest.raises(state.AccessDenied, match=_DENIED):
        _write_projection(first)
    assert _path(first, M).read_bytes() == before and _write_projection(second).ran
