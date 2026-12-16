"""三个无行版本域在临时户上的真实 K0 交接；不用已安装的运行时。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import decision_reach_counts as counts
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.memory_store import retention_scan_budget as scans
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_export
from agent_py_agent.tests.test_owner_state_import import _marks
from agent_py_agent.tests.test_storage_export_back import _toy_fence

KINDS = ("local/main", "providers/feishu/users/toy", "providers/feishu/groups/room")
EXT = {"空/字段": [None, True, {}, 0.25], "": "a.b"}
M, C, D = core.DOMAINS


def _path(root, domain):
    return root / domain.sources[0].pattern


def _physical(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _proof(root, domain):
    # 仅测试夹具为自己已封口、由私有写者实际发布的版本提供授权。
    source = domain.sources[0].pattern
    path = root / source
    parents = tuple(_physical(root.joinpath(*Path(source).parts[:n]))[:2] for n in range(len(Path(source).parts)))
    stamp = (*_physical(path), hashlib.sha256(path.read_bytes()).hexdigest())
    return state.RetireProof(root, domain.name, 1, _marks(root)["owner_state_epoch"], source, parents,
                             stamp, _physical(path.with_name(path.name + ".lock")))


def _activate(root):
    result = core.activate_core_state(root, ready=True, deadline_s=time.monotonic() + 60,
                                      proof_for=lambda domain: _proof(root, domain))
    for domain in core.DOMAINS:
        imported, retired = result[domain.name]
        assert imported.state == "imported"
        if imported.retained:
            assert retired == state.RetireResult("retired", 2)
        assert state.domain_moved(root, domain)
        path = _path(root, domain)
        assert not path.exists() and not path.with_name(path.name + ".lock").exists()


def _doc(root, domain):
    return core.Snapshot(*state.read_snapshot(root, domain)).payload(domain)


def _hour():
    return int(time.time() // 3600) * 3600


def _home(root):
    return SimpleNamespace(owner_data_dir=root / "data", owner_decision_reach_counts_json=_path(root, D))


def _fixtures(hour):
    return (
        {"schema_version": "owner-maintenance.v1", "schema_generation": 1, "maintenance_epoch": 8,
         "storage_maintenance": {"schema_generation": 1, "maintenance_epoch": 8, "cursors": {"q": EXT},
                                 "extra": EXT}, "extra": EXT},
        {"conversation:example": {"after": "first"}, "extra": EXT},
        {"schema": counts.SCHEMA, "hours": {str(hour): {"planning": {"called": 2}}},
         "extra": EXT, "batch_ids": ["first"]},
    )


@pytest.fixture(params=KINDS)
def root(tmp_path, request):
    owner = tmp_path.resolve() / "owners" / request.param
    owner.mkdir(mode=0o700, parents=True)
    runtime = owner / "runtime.db"
    ensure_private_sqlite_birth(runtime)
    RuntimeRepository(runtime)
    assert raise_storage_generation(runtime)
    for domain, data in zip(core.DOMAINS, _fixtures(_hour())):
        json_io.write_private_json_file_atomic(_path(owner, domain), data)
    return owner


def _write_projection(root):
    path = _path(root, M)
    with core.writer(path, M):
        old = maintenance._read_fts_maintenance_state(path)
        return maintenance._write_local_fts_projection(path, old, {"cursor": "second", "next_at": 500})


def _write_cursor(root):
    home = _home(root)
    with scans.cursor_pass(home):
        cursor = scans.load_scan_cursor(home)
        cursor.pop("conversation:example")
        cursor["candidate:immutable_nodes"] = {"status": "partial"}
        scans.save_scan_cursor(home, cursor)


def _read_legacy(root, expected):
    assert maintenance._read_fts_maintenance_state(_path(root, M)) == expected[0]
    assert scans.load_scan_cursor(_home(root)) == expected[1]
    assert counts._read_hours(_path(root, D)) == {int(k): v for k, v in expected[2]["hours"].items()}


def test_unmoved_original_io_and_fence(root):
    result = core.activate_core_state(root, ready=False, deadline_s=0,
                                      proof_for=lambda _: pytest.fail("未放行不申请退源"))
    assert all(imported.state == "fenced" and retired is None for imported, retired in result.values())
    before = [json.loads(_path(root, domain).read_bytes()) for domain in core.DOMAINS]
    _read_legacy(root, before)
    assert _write_projection(root).ran
    _write_cursor(root)
    hour = int(next(iter(before[2]["hours"])))
    counts._merge_file(_path(root, D), {(hour, "planning", "called"): 1})
    before[0].update(maintenance_epoch=9, local_store_fts_upgrade={"cursor": "second", "next_at": 500})
    before[0]["storage_maintenance"]["maintenance_epoch"] = 9
    before[1].pop("conversation:example")
    before[1]["candidate:immutable_nodes"] = {"status": "partial"}
    before[2] = {"schema": counts.SCHEMA, "hours": {str(hour): {"planning": {"called": 3}}}}
    for domain, doc in zip(core.DOMAINS, before):
        assert _path(root, domain).read_bytes() == (json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()
    assert not (root / "owner_state.sqlite3").exists()


def test_real_writers_export_reimport(root, tmp_path, monkeypatch):
    _activate(root)
    initial = [state.read_snapshot(root, domain) for domain in core.DOMAINS]
    assert [len(rows) for _, rows, _ in initial] == [10, 2, 5]
    probes, changed = [], []
    moved, write = state.domain_moved, state.write_rows

    def counted(owner, domain):
        probes.append(domain.name)
        return moved(owner, domain)

    def record(owner, domain, rows, **options):
        changed.append((domain, len(rows), len(options["removed"])))
        return write(owner, domain, rows, **options)

    with monkeypatch.context() as patch:
        patch.setattr(state, "domain_moved", counted)
        patch.setattr(state, "write_rows", record)
        assert _write_projection(root).ran
        _write_cursor(root)
        hour = int(next(iter(_doc(root, D)["hours"])))
        counts._merge_file(_path(root, D), {(hour, "planning", "called"): 1})
    assert probes == [M.name, C.name, D.name]
    assert changed == [(M, 3, 0), (C, 1, 1), (D, 3, 0)]
    expected = [_doc(root, domain) for domain in core.DOMAINS]
    assert all(doc["extra"] == EXT for doc in expected)
    assert expected[0]["storage_maintenance"]["cursors"]["q"] == EXT
    assert expected[0]["storage_maintenance"]["maintenance_epoch"] == expected[0]["maintenance_epoch"] == 9
    assert expected[1] == {"candidate:immutable_nodes": {"status": "partial"}, "extra": EXT}
    assert expected[2]["batch_ids"] == ["first"]
    assert expected[2]["hours"][str(hour)]["planning"]["called"] == 3
    _read_legacy(root, expected)
    grants, rows = [], []
    for domain in core.DOMAINS:
        path = _path(root, domain)
        assert not path.exists() and not path.with_name(path.name + ".lock").exists()
        rev, actual, _ = state.read_snapshot(root, domain)
        grants.append(storage_export.Grant(domain, rev, (domain.sources[0].pattern,)))
        rows.append(actual)
    epoch = _marks(root)["owner_state_epoch"]
    spec = storage_export.OwnerExport(root, epoch, tuple(grants))
    assert storage_export.export_back((spec,), sealed=True, fence=_toy_fence()) == 1
    legacy = tmp_path / "legacy" / "owners" / "local" / "main"
    for domain, doc in zip(core.DOMAINS, expected):
        data = _path(root, domain).read_bytes()
        assert data == (json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()
        path = _path(legacy, domain)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    _read_legacy(legacy, expected)
    assert raise_storage_generation(root / "runtime.db")
    for domain, saved in zip(core.DOMAINS, rows):
        assert state.activate(root, domain, ready=True).state == "imported"
        assert state.read_snapshot(root, domain)[1] == saved


def test_reappeared_files_delta_once(root, tmp_path):
    _activate(root)
    # 老布局从空文件创建一轮投影。先用无状态库的独立合成户走原写者。
    scratch = tmp_path / "legacy"
    assert _write_projection(scratch).ran
    fresh = json.loads(_path(scratch, M).read_bytes())
    hour = next(iter(_doc(root, D)["hours"]))
    for domain, payload in zip(core.DOMAINS, (fresh, {"other": {"after": "new"}},
            {"schema": counts.SCHEMA, "hours": {hour: {"planning": {"called": 3}}}})):
        json_io.write_private_json_file_atomic(_path(root, domain), payload)
    _activate(root)
    _activate(root)
    assert _doc(root, M)["maintenance_epoch"] == 8
    assert _doc(root, M)["local_store_fts_upgrade"] == fresh["local_store_fts_upgrade"]
    assert _doc(root, C)["other"]["after"] == "new"
    assert _doc(root, D)["hours"][hour]["planning"]["called"] == 5
    assert all(_doc(root, domain)["extra"] == EXT for domain in core.DOMAINS)


def _concurrent_writer(root, index):
    domain = core.DOMAINS[index]
    if domain is D:
        hour = int(next(iter(_doc(root, D)["hours"])))
        counts._merge_file(_path(root, D), {(hour, "planning", "called"): 2})
        return
    with core.writer(_path(root, domain), domain) as current:
        assert current.moved
        current.update(lambda doc: {**doc, "concurrent": index})


@pytest.mark.parametrize("index", range(3))
def test_two_process_cas_replays_only_patch(root, index, monkeypatch):
    _activate(root)
    domain = core.DOMAINS[index]
    original = state.write_rows
    calls = []

    def intervene(owner, current, rows, **options):
        calls.append(options["expected_rev"])
        if len(calls) == 1:
            command = [sys.executable, "-X", "gil=0", "-c",
                       "import sys; from pathlib import Path; "
                       "from agent_py_agent.tests.test_core_state import _concurrent_writer; "
                       "_concurrent_writer(Path(sys.argv[1]), int(sys.argv[2]))", str(root), str(index)]
            subprocess.run(command, check=True, timeout=60)
        return original(owner, current, rows, **options)

    monkeypatch.setattr(state, "write_rows", intervene)
    if domain is M:
        assert _write_projection(root).ran
        assert _doc(root, M)["maintenance_epoch"] == 9
    elif domain is C:
        _write_cursor(root)
        assert "conversation:example" not in _doc(root, C)
    else:
        hour = int(next(iter(_doc(root, D)["hours"])))
        counts._merge_file(_path(root, D), {(hour, "planning", "called"): 1})
        assert _doc(root, D)["hours"][str(hour)]["planning"]["called"] == 5
    assert calls == [1, 2]
    if domain is not D:
        assert _doc(root, domain)["concurrent"] == index


def test_repeated_conflict_and_stale_business_fence(root, monkeypatch):
    _activate(root)
    seen = []

    def collide(*args, **options):
        seen.append(True)
        raise state.OwnerStateError("OWNER_STATE_REV_CONFLICT")

    with monkeypatch.context() as patch:
        patch.setattr(state, "write_rows", collide)
        with pytest.raises(core.CoreConflict, match="CORE_STATE_CAS_RETRY_EXHAUSTED.*重新读取"):
            _write_projection(root)
    assert len(seen) == 2 and _doc(root, M)["maintenance_epoch"] == 8
    with core.writer(_path(root, M), M) as current:
        initial = current.snapshot()
        current.update(lambda doc: {**doc, "maintenance_epoch": 9})
        current.first = initial
        with pytest.raises(ValueError, match="MAINTENANCE_FENCE_CONFLICT"):
            from agent_py_agent.agent.user_space.home_retention import require_maintenance_fence

            current.publish({"maintenance_epoch": 10}, validate=lambda doc: require_maintenance_fence(doc, (1, 8)))
    assert _doc(root, M)["maintenance_epoch"] == 9


def test_decision_lost_ack_is_not_recounted(root, monkeypatch):
    _activate(root)
    hour = int(next(iter(_doc(root, D)["hours"])))
    path = str(_path(root, D))
    original = state.write_rows
    monkeypatch.setattr(counts, "_PENDING", {path: {(hour, "planning", "called"): 1}})
    monkeypatch.setattr(counts, "_UNCONFIRMED", {})
    monkeypatch.setattr(counts, "_LAST_FLUSH", {})

    def lose_ack(*args, **options):
        original(*args, **options)
        raise OSError("ack interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(state, "write_rows", lose_ack)
        counts.flush_decision_reach_counts()
    assert counts._UNCONFIRMED[path]
    assert counts.decision_reach_summary(_home(root), since=0)["points"]["planning"]["called"] == 3
    counts._PENDING[path] = {(hour, "planning", "called"): 2}
    counts.flush_decision_reach_counts()
    assert not counts._UNCONFIRMED
    assert _doc(root, D)["hours"][str(hour)]["planning"]["called"] == 5


def test_reappeared_ambiguous_cursor_is_not_retired(root):
    _activate(root)
    path = _path(root, C)
    json_io.write_private_json_file_atomic(path, {"extra": "different"})
    original = path.read_bytes()
    with pytest.raises(core.CoreConflict, match="CORE_STATE_SOURCE_CONFLICT"):
        state.activate(root, C, ready=True)
    assert path.read_bytes() == original and _doc(root, C)["extra"] == EXT


def test_bad_source_is_not_coerced(root):
    path = _path(root, M)
    path.write_bytes(b'{"a":1,"a":2}')
    path.chmod(0o600)
    with pytest.raises(state.OwnerStateError, match="CORE_STATE_DUPLICATE_FIELD"):
        state.activate(root, M, ready=True)
    assert not (root / "owner_state.sqlite3").exists()


@pytest.mark.parametrize("kind", KINDS)
def test_full_maintenance_entry_uses_one_route_per_moved_domain(tmp_path, kind, monkeypatch):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        ensure_owner_home,
        home_paths_with_owner,
    )

    home = ensure_my_agent_home(tmp_path.resolve() / "scope")
    if kind != "local/main":
        make = OwnerIdentity.provider_group if "groups" in kind else OwnerIdentity.provider_user
        home = home_paths_with_owner(home, ensure_owner_home(home.root, make("feishu", kind.split("/")[-1])))
    owner = home.owner_home_dir
    ensure_private_sqlite_birth(owner / "runtime.db")
    RuntimeRepository(owner / "runtime.db")
    assert raise_storage_generation(owner / "runtime.db")
    for domain, payload in zip(core.DOMAINS, _fixtures(_hour())):
        json_io.write_private_json_file_atomic(_path(owner, domain), payload)
    _activate(owner)
    probes = []
    original = state.domain_moved

    def instrument(root, domain):
        probes.append(domain.name)
        return original(root, domain)

    monkeypatch.setattr(state, "domain_moved", instrument)
    assert maintenance.run_owner_retention_if_due(home, now=200000, include_global_indexes=False).ran
    assert probes.count(M.name) == 1 and probes.count(C.name) == 1
    assert _doc(owner, M)["maintenance_epoch"] == 9
    assert _doc(owner, M)["extra"] == EXT and _doc(owner, C)["extra"] == EXT
    assert all(not _path(owner, domain).exists() for domain in core.DOMAINS)


def test_standalone_cursor_does_not_overwrite_another_scan(root):
    _activate(root)
    home = _home(root)
    first, second = scans.load_scan_cursor(home), scans.load_scan_cursor(home)
    first["conversation:example"] = {"after": "changed"}
    scans.save_scan_cursor(home, first)
    second["conversation:example"] = {"after": "stale"}
    with pytest.raises(core.CoreConflict, match="CORE_STATE_EDIT_CONFLICT"):
        scans.save_scan_cursor(home, second)
    assert scans.load_scan_cursor(home)["conversation:example"] == {"after": "changed"}


@pytest.mark.parametrize("order", ["io", "consumer", "discovery"])
def test_cold_import_and_unmoved_route_are_independent(tmp_path, order):
    # 每个顺序使用干净解释器；不修改 sys.modules，也不安装 import hook。
    script = """
import sys
from pathlib import Path
from types import SimpleNamespace

order, base = sys.argv[1:]
owners = Path(base).resolve() / 'owners'
home = owners / 'local/main'
home.mkdir(mode=0o700, parents=True)
if order == 'consumer':
    from agent_py_agent.agent.memory_store.retention_scan_budget import load_scan_cursor
elif order == 'discovery':
    from agent_py_agent.agent.owner_wake_discovery import discover_owner_home_page
    assert 'agent_py_agent.agent.user_space.core_state' not in sys.modules
from agent_py_agent.agent.user_space import CoreStateIO, owner_state
path = home / 'data/maintenance.json'
assert not CoreStateIO.maintenance.route(path).routed()
if order == 'io':
    def empty_page(root, *, after_cursor, limit):
        assert root == owners and after_cursor is None and limit == 1
        return SimpleNamespace(incomplete=False, targets=(), next_cursor=None)
    cursor, result = owner_state.advance_slice(
        owners, CoreStateIO.maintenance.domain, cursor=owner_state.Cursor(main_checked=True),
        limit=1, ready=True, discover_page=empty_page)
    assert cursor.done and not result
    for suffix in ('owner_wake_discovery', 'owner_maintenance', 'retention_scan_budget', 'decision_reach_counts'):
        assert not any(name.endswith('.' + suffix) for name in sys.modules), suffix
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.memory_store.retention_scan_budget import load_scan_cursor
from agent_py_agent.agent.conversation.decision_reach_counts import _read_hours
assert owner_maintenance._read_fts_maintenance_state(path) == {}
assert load_scan_cursor(SimpleNamespace(owner_data_dir=home / 'data')) == {}
assert _read_hours(home / 'data/decision/reach_counts.json') == {}
assert not list(home.iterdir())
"""
    subprocess.run([sys.executable, "-X", "gil=0", "-c", script, order, str(tmp_path)], timeout=60, check=True)
