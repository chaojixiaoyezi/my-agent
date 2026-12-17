"""Dormant K0 extension: synthetic owners only; child releases are exact local Git objects."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_control

ROOT = Path(__file__).resolve().parents[2]
OWNERS = ("local/main", "providers/feishu/users/synthetic_r0")
BASE = "c43cce1cd8a6ccb5dd994e8761a3722be240376f"
OLD = ("155d6e71a514093a82a6c9c988487b53176a606f", "1c0e8c325dd6332915bf5089c6e300bef8e35d44")
DOCS = ({"schema_generation": 1, "maintenance_epoch": 7, "extra": ["样本", None]},
        {"example": {"after": "a"}}, {"schema": "decision-reach-counts.v1", "hours": {}})
FR_TABLES = {"fr_schema", "fr_namespace", "fr_entity", "fr_staging", "fr_intent", "fr_segment", "fr_watermark"}


def _sql(root, sql, args=()):
    with closing(sqlite3.connect((root / "owner_state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, args).fetchall()


def _names(root):
    return {r[0] for r in _sql(root, "SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'fr_*'")}


def _sources(root):
    return tuple(root / d.sources[0].pattern for d in core.DOMAINS)


def _seed(root):
    root.mkdir(mode=0o700, parents=True)
    database = root / "runtime.db"
    ensure_private_sqlite_birth(database)
    RuntimeRepository(database)
    assert raise_storage_generation(database)
    for domain, path, doc in zip(core.DOMAINS, _sources(root), DOCS, strict=True):
        json_io.write_private_json_file_atomic(path, doc)
        assert state.activate(root, domain, ready=True).state == "imported"
    return root


@pytest.fixture(params=OWNERS)
def root(tmp_path, request):
    return _seed(tmp_path.resolve() / "owners" / request.param)


def _api():
    assert hasattr(state, "install_file_row_schema"), "K0 has no stamped file-row schema step"
    from agent_py_agent.agent.user_space.owner_state_rows import FileRows

    return FileRows


def _repo(root, **override):
    return _api().open(root, **({"workspace": "ws", "incarnation": "birth-one", "domain": "turn_rows"} | override))


def _put(repo, key, value=b"v", expected=0):
    token = repo.prepare(key, expected_rev=expected, value=value, source_signature=b"source:" + key.encode(), ready=True)
    return repo.commit(token, ready=True)


def _child(tree, script, *args, home=None, check=True):
    env = dict(os.environ, PYTHONPATH=str(tree))
    if home:
        env["MY_AGENT_HOME"] = str(home)
    return subprocess.run([sys.executable, "-X", "gil=0", "-c", script, *map(str, args)],
                          check=check, cwd=tree, env=env, timeout=90)


@pytest.fixture(scope="module")
def archive(tmp_path_factory):
    exported = {}

    def tree(commit):
        if commit in exported:
            return exported[commit]
        if not (ROOT / ".git").exists():
            pytest.skip("release object verification requires a Git working tree")
        probe = subprocess.run(["git", "cat-file", "-e", commit + "^{commit}"], cwd=ROOT, capture_output=True)
        if probe.returncode:
            pytest.skip(f"local Git object {commit} unavailable")
        target = tmp_path_factory.mktemp("archive-" + commit[:9])
        bundle = target / "runtime.tar"
        with bundle.open("wb") as out:
            subprocess.run(["git", "archive", "--format=tar", commit, "agent_py_agent/__init__.py",
                            "agent_py_agent/agent", "agent_py_agent/cli", "agent_py_agent/config",
                            "agent_py_agent/vendor", "pyproject.toml"],
                           cwd=ROOT, check=True, stdout=out)
        with tarfile.open(bundle, mode="r:") as src:
            src.extractall(target, filter="data")
        bundle.unlink()
        exported[commit] = target
        return target

    return tree


_LEGACY_SEED = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state as core, owner_state as state
assert Path(state.__file__).resolve().is_relative_to(Path.cwd())
root = Path(sys.argv[1]); root.mkdir(mode=0o700, parents=True)
db = root / 'runtime.db'
ensure_private_sqlite_birth(db)
RuntimeRepository(db)
assert raise_storage_generation(db)
for domain, doc in zip(core.DOMAINS, json.loads(sys.argv[2]), strict=True):
    json_io.write_private_json_file_atomic(root / domain.sources[0].pattern, doc)
    assert state.activate(root, domain, ready=True).state == 'imported'
"""


def _legacy(tree, root):
    import json

    _child(tree, _LEGACY_SEED, root, json.dumps(DOCS))
    assert not _names(root)
    return root


def test_new_k0_keeps_registry_and_legacy_sources(root):
    assert _names(root) == FR_TABLES
    assert storage_control.domains() == (*core.DOMAINS, state.LOCAL_STORE_SHORT_BODY)
    for name in FR_TABLES - {"fr_schema"}:
        assert _sql(root, f"SELECT COUNT(*) FROM {name}") == [(0,)]
    for domain, path, doc in zip(core.DOMAINS, _sources(root), DOCS, strict=True):
        assert core.Snapshot(*state.read_snapshot(root, domain)).payload(domain) == doc
        assert path.is_file()


@pytest.mark.parametrize("kind", OWNERS)
def test_step_stamp_and_constant_work_reinstall(tmp_path, archive, monkeypatch, kind):
    _api()
    root = _legacy(archive(BASE), tmp_path.resolve() / "owners" / kind)
    snapshot = [state.read_snapshot(root, d) for d in core.DOMAINS]
    # A foreground K1a CAS does not run the new maintenance DDL on an existing old owner.
    assert state.write_rows(root, core.CURSOR, (), expected_rev=snapshot[1][0], ready=True) == snapshot[1][0]
    assert not _names(root)
    sources = [p.read_bytes() for p in _sources(root)]
    with closing(sqlite3.connect((root / "runtime.db").as_uri() + "?mode=ro", uri=True)) as db:
        runtime = tuple(db.iterdump())
    assert state.install_file_row_schema(root) is True
    assert _names(root) == FR_TABLES
    assert [state.read_snapshot(root, d) for d in core.DOMAINS] == snapshot
    assert [p.read_bytes() for p in _sources(root)] == sources
    with closing(sqlite3.connect((root / "runtime.db").as_uri() + "?mode=ro", uri=True)) as db:
        assert tuple(db.iterdump()) == runtime
    stamp, = _sql(root, "SELECT step,fingerprint FROM fr_schema")
    assert stamp == (1, state._FR_FINGERPRINT) and len(stamp[1]) == 64
    with monkeypatch.context() as patch:
        patch.setattr(state, "_state", lambda *a, **k: pytest.fail("repeat opened a write connection"))
        patch.setattr(state, "_read_all", lambda *a, **k: pytest.fail("history was scanned"))
        assert state.install_file_row_schema(root) is False
        # An incompatible build must not silently restamp the still valid fixture.
        patch.setattr(state, "_FR_FINGERPRINT", "0" * 64)
        with pytest.raises(state.OwnerStateError, match="FR_SCHEMA_MISMATCH"):
            state.install_file_row_schema(root)


@pytest.mark.parametrize("kind", OWNERS)
def test_interrupted_schema_step_reopens_without_partial_ddl(tmp_path, archive, kind):
    _api()
    root = _legacy(archive(BASE), tmp_path.resolve() / "owners" / kind)
    before = [state.read_snapshot(root, d) for d in core.DOMAINS]
    script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.user_space import owner_state as state
def interrupt(db):
    for statement in state._FR_DDL[:2]:
        db.execute(statement)
    os._exit(79)
state._create_file_row_tables = interrupt
state.install_file_row_schema(Path(sys.argv[1]))
"""
    assert _child(ROOT, script, root, check=False).returncode == 79
    assert not _names(root)
    assert state.install_file_row_schema(root) and not state.install_file_row_schema(root)
    assert _names(root) == FR_TABLES
    assert [state.read_snapshot(root, d) for d in core.DOMAINS] == before


def test_prepare_is_invisible_and_replayable_across_reopen(root):
    repo = _repo(root)
    with pytest.raises(state.OwnerStateError, match="FENCED"):
        repo.prepare("key", expected_rev=0, value=b"one", source_signature=b"s")
    first = repo.prepare("key", expected_rev=0, value=b"one", source_signature=b"s", ready=True)
    other = _repo(root)
    assert other.get("key") is None and other.page(limit=2).rows == ()
    assert other.prepare("key", expected_rev=0, value=b"one", source_signature=b"s", ready=True) == first
    with pytest.raises(state.OwnerStateError, match="PREPARE_CONFLICT"):
        other.prepare("key", expected_rev=0, value=b"different", source_signature=b"s", ready=True)
    assert other.commit(first, ready=True) == 1
    assert repo.commit(first, ready=True) == 1  # Lost response; same durable publication, not another revision.
    second = repo.prepare("key", expected_rev=1, value=b"two", source_signature=b"new", ready=True)
    assert (other.get("key").revision, other.get("key").value) == (1, b"one")
    assert other.commit(second, ready=True) == 2
    head = _repo(root).get("key")
    assert (head.revision, head.value, head.source_signature) == (2, b"two", b"new")
    with pytest.raises(state.OwnerStateError, match="REV_CONFLICT"):
        repo.commit(first, ready=True)


def test_recover_prepared_after_lost_token_or_changed_source(root):
    repo = _repo(root)
    assert _put(repo, "item", b"authoritative") == 1
    lost = repo.prepare("item", expected_rev=1, value=b"staged", source_signature=b"old-source", ready=True)
    reopened = _repo(root)
    token, signature, value = reopened.pending("item", expected_rev=1, ready=True)
    assert (token, signature, value) == (lost, b"old-source", b"staged")
    assert reopened.discard(token, ready=True)
    assert reopened.pending("item", expected_rev=1, ready=True) is None
    replacement = repo.prepare("item", expected_rev=1, value=b"new", source_signature=b"new-source", ready=True)
    with pytest.raises(state.OwnerStateError, match="PREPARE"):
        reopened.discard(lost, ready=True)
    assert reopened.get("item").value == b"authoritative" and repo.commit(replacement, ready=True) == 2


def test_stale_compare_and_swap_and_tombstones(root):
    repo = _repo(root)
    assert _put(repo, "key") == 1
    with pytest.raises(state.OwnerStateError, match="REV_CONFLICT") as caught:
        repo.prepare("key", expected_rev=0, value=b"late", source_signature=b"old", ready=True)
    assert caught.value.code == "OWNER_STATE_FR_REV_CONFLICT"
    assert repo.get("key", expected_rev=1).revision == 1
    with pytest.raises(state.OwnerStateError, match="REV_CONFLICT"):
        repo.get("key", expected_rev=0)
    staged = repo.prepare("key", expected_rev=1, value=b"old", source_signature=b"s", ready=True)
    assert repo.tombstone("key", expected_rev=1, ready=True) == 2
    with pytest.raises(state.OwnerStateError, match="REV_CONFLICT|TOMBSTONED"):
        repo.commit(staged, ready=True)
    for rev in (0, 1, 2):
        with pytest.raises(state.OwnerStateError, match="REV_CONFLICT|TOMBSTONED"):
            repo.prepare("key", expected_rev=rev, value=b"old", source_signature=b"s", ready=True)
    assert repo.tombstone("unseen", expected_rev=0, ready=True) == 1
    assert repo.get("unseen") is None and repo.get("key") is None and repo.page(limit=1).rows == ()
    assert (repo.head("key").revision, repo.head("key").deleted, repo.head("key").value) == (2, True, None)
    assert repo.tombstone("key", expected_rev=2, ready=True) == 2


def test_keyset_ignores_later_inserts_and_checks_namespace(root):
    repo = _repo(root)
    for key in ("b", "d", "f", "h"):
        _put(repo, key)
    page = repo.page(limit=2)
    assert [r.key for r in page.rows] == ["b", "d"] and page.cursor is not None
    # A different process publishes on both sides of the lexical cursor while paging is in progress.
    script = """
import sys
from pathlib import Path
from agent_py_agent.tests.test_fr_owner_state_schema import _repo, _put
repo = _repo(Path(sys.argv[1]))
for key in ('a', 'e', 'z'):
    assert _put(repo, key) == 1
"""
    _child(ROOT, script, root)
    for override in ({"workspace": "other"}, {"incarnation": "next"}, {"domain": "events"}):
        separate = _repo(root, **override)
        assert separate.get("b") is None
        with pytest.raises(state.OwnerStateError, match="CURSOR"):
            separate.page(limit=2, cursor=page.cursor)
    plan = _sql(root, "EXPLAIN QUERY PLAN SELECT birth FROM fr_entity INDEXED BY fr_visible_keyset WHERE ns=? AND deleted=0 "
                      "AND birth>? AND birth<=? ORDER BY birth LIMIT ?", (1, 2, 4, 3))
    assert any("fr_visible_keyset" in row[-1] for row in plan)
    last = _repo(root).page(limit=2, cursor=page.cursor)
    assert [r.key for r in last.rows] == ["f", "h"] and last.cursor is None
    assert {r.key for r in repo.page(limit=10).rows} == set("bdfhaez")


def test_caps_and_read_failures_are_not_empty(root, monkeypatch):
    repo = _repo(root)
    cap = state._OWNER_STATE_MAX_BYTES
    with pytest.raises(state.OwnerStateError, match="LIMIT"):
        _put(repo, "large", b"x" * (cap + 1))
    for key in ("a", "b"):
        assert _put(repo, key, b"x" * (cap // 2)) == 1
    page = repo.page(limit=2)
    assert len(page.rows) == 1 and page.cursor and len(repo.page(limit=2, cursor=page.cursor).rows) == 1
    with pytest.raises((ValueError, state.OwnerStateError), match="LIMIT"):
        repo.page(limit=state._OWNER_STATE_MAX_ROWS + 1)
    for error in (state._ReadBusy(), sqlite3.DatabaseError("fixture read failure")):
        def unavailable(*_):
            raise error
        with monkeypatch.context() as patch:
            patch.setattr(state, "_read_ticket", unavailable)
            with pytest.raises(type(error)):
                repo.get("absent")
            with pytest.raises(type(error)):
                repo.page(limit=1)


@pytest.mark.parametrize("kind", OWNERS)
def test_reading_an_uninitialized_owner_creates_nothing(tmp_path, kind):
    rows = _api()
    owner = tmp_path.resolve() / "owners" / kind
    owner.mkdir(mode=0o700, parents=True)
    with pytest.raises(state.OwnerStateError, match="NOT_CONFIRMED"):
        rows.open(owner, workspace="w", incarnation="one", domain="turn_rows")
    assert list(owner.iterdir()) == []


_OLD_READ_WRITE = """
import sys
from pathlib import Path
from agent_py_agent.agent.user_space import owner_maintenance as old
from agent_py_agent.agent.common.json_io import locked_json_path
assert Path(old.__file__).resolve().is_relative_to(Path.cwd())
path = Path(sys.argv[1]); pass_number = int(sys.argv[2])
data = old._read_fts_maintenance_state(path)
assert data['extra'] == ['样本', None] and data['maintenance_epoch'] == 7 + pass_number
if pass_number == 0:
    with locked_json_path(path):
        assert old._write_local_fts_projection(path, data, {'cursor': 'old-again', 'next_at': 500}).ran
else:
    assert data['local_store_fts_upgrade'] == {'cursor': 'old-again', 'next_at': 500}
"""


@pytest.mark.parametrize("release", OLD, ids=("1208", "1217.1"))
def test_unchanged_cli_handoff_then_exact_old_runtime_both_owners(tmp_path, monkeypatch, archive, release):
    _api()
    from agent_py_agent.agent.user_space import local_store_short_body as bodies
    from agent_py_agent.tests import test_storage_wiring as wiring

    tree = archive(release)
    entries = storage_control.ENABLED
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    monkeypatch.setattr(storage_control, "ENABLED", entries)
    monkeypatch.setattr(bodies, "discover_runtime_processes", wiring.fence.discover_runtime_processes)
    roots = [_seed(ctx.home / "owners" / kind) for kind in OWNERS]
    old_bytes = {root: [p.read_bytes() for p in _sources(root)] for root in roots}
    assert all(_names(root) == FR_TABLES for root in roots)
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert not storage_control.pending(ctx.home)
    for root in roots:
        assert _names(root) == FR_TABLES and [p.read_bytes() for p in _sources(root)] == old_bytes[root]
        for n in (0, 1):  # Old code updates, exits, and reopens its own synthetic home.
            _child(tree, _OLD_READ_WRITE, _sources(root)[0], n, home=ctx.home)
        assert _names(root) == FR_TABLES
