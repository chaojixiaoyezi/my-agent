"""Exercise the compact maintenance entry point only in newly generated local and provider homes."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from agent_py_agent.agent.user_space import core_state, owner_state
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home, home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    resolve_storage_lane,
    validate_lane_receipt,
)

_FOLDERS = ("by_task", "by_run", "by_agent")
# Lead 12-17: the 25 ms page cap is measured in the timed pairs, not here. Under host load a 25 ms page
# can end before its first name, so these tests give each page a generous time cap and let the name cap
# bound it. Child processes get the same cap through _PAGE_PATCH.
_PAGE_SECONDS = 5.0
_PAGE_PATCH = (
    "from importlib.util import find_spec\n"
    "if find_spec('agent_py_agent.agent.conversation.compact_legacy_pointers'):\n"
    "    from agent_py_agent.agent.conversation import compact_legacy_pointers as _clp\n"
    "    _clp._COMPACT_POINTER_PAGE_MS = 5_000\n"
)


@pytest.fixture(autouse=True)
def _generous_page_time(monkeypatch):
    from importlib.util import find_spec

    if find_spec("agent_py_agent.agent.conversation.compact_legacy_pointers"):
        from agent_py_agent.agent.conversation import compact_legacy_pointers

        monkeypatch.setattr(compact_legacy_pointers, "_COMPACT_POINTER_PAGE_MS", 5_000)


def _owner(root, channel, *, new):
    identity = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user("feishu", "ou_synthetic_435")
    base = ensure_my_agent_home(root) if new else home_paths(root)
    result = ensure_owner_home(root, identity) if new else resolve_owner_home(root, identity)
    return home_paths_with_owner(base, result)


def _row(group, i):
    p = {"schema_version": "owner-compact-index.v1", "task_id": f"task-{i}", "task_workspace": "fixture",
         "rollup_json": "rollup.json", "compact_package": "package.json",
         "status": "done", "child_count": 2, "updated_at": "2026-06-03"}
    if group != "by_task":
        p["run_id"] = f"run-{i}"
    return p


def _seed(home, count):
    for group in _FOLDERS:
        directory = home.owner_compact_dir / group
        directory.mkdir()
        for i in range(count):
            obj = _row(group, i)
            key = obj["task_id" if group == "by_task" else "run_id"]
            (directory / (key + ".json")).write_text(json.dumps(obj))


def _files(home):
    return sum(sum(1 for _ in directory.iterdir())
               for group in _FOLDERS if (directory := home.owner_compact_dir / group).is_dir())


def _tick(home, cursor):
    req = StorageLaneRequest(kind="compact_checkpoints", home=home, now=1_730_000_000, cursor=cursor,
                             budget=StorageLaneBudget(128, 8 << 20, time.monotonic() + _PAGE_SECONDS),
                             legal_hold=False, include_global_indexes=False, pressure=None, commit=None)
    receipt = validate_lane_receipt(resolve_storage_lane("compact_checkpoints")(req))
    assert 0 <= receipt["items"] <= 128 and 0 <= receipt["bytes"] <= 8 << 20
    return receipt


def _activate_marker(home):
    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    dbfile = home.owner_home_dir / "runtime.db"
    if not dbfile.is_file():
        ensure_private_sqlite_birth(dbfile)
    with RuntimeRepository(dbfile).transaction() as db:
        db.execute("SELECT COUNT(*) FROM metadata").fetchone()
    marker = home.owner_data_dir / "maintenance.json"
    json_io.write_private_json_file_atomic(marker, {"storage_maintenance": {"cursors": {}}})
    assert owner_state.activate(home.owner_home_dir, core_state.MAINTENANCE, ready=True).state == "imported"


def _one_persisted(home):
    # Persist this real domain's returned cursor via the same K0 facility as the coordinator.
    # The coordinator owns publication; the compact worker should return one bounded cursor.
    marker = home.owner_data_dir / "maintenance.json"
    io = core_state.route(marker, core_state.MAINTENANCE)
    initial = io.snapshot()
    state = initial.payload(core_state.MAINTENANCE)
    cursor = state["storage_maintenance"]["cursors"].get("compact_checkpoints", {})
    r = _tick(home, cursor)
    state["storage_maintenance"]["cursors"]["compact_checkpoints"] = r["cursor"]
    io.publish(state)
    return r


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_3000_proven_v1_pointers_retire_in_bounded_pages(tmp_path, channel):
    home = _owner(tmp_path / "fixture", channel, new=True)
    _seed(home, 1000)
    _activate_marker(home)
    for _ in range(240):
        if (r := _one_persisted(home))["complete"]:
            break
    assert _files(home) == 0, "the product lane finished its cycle with derived v1 pointers still present"
    assert not any((home.owner_compact_dir / g).exists() for g in _FOLDERS)
    health = r["cursor"]["legacy_pointers"]
    assert health["complete"] and health["removed"] == 3000 and not health["kept"]


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_fresh_process_resumes_k0_cursor_and_finishes(tmp_path, channel):
    root = tmp_path / "fixture"
    home = _owner(root, channel, new=True)
    _seed(home, 150)
    _activate_marker(home)
    # Stop at a durable page boundary; the independent crash test covers an unpublished unlink.
    for _ in range(5):
        step = _one_persisted(home)
        if step["complete"] or _files(home) < 450:
            break
    mid = _files(home)
    # Always execute a fresh child, even when the baseline's first cycle makes zero progress.
    code = _PAGE_PATCH + (
        "from pathlib import Path; import sys; "
        "from agent_py_agent.tests.test_fr_compact_legacy_pointers import _owner, _one_persisted, _files; "
        "h=_owner(Path(sys.argv[1]),sys.argv[2],new=False); "
        "done=any(_one_persisted(h)['complete'] for _ in range(240)); print(_files(h),int(done))"
    )
    out = subprocess.run([sys.executable, "-X", "gil=0", "-c", code, str(root), channel],
                         check=True, capture_output=True, text=True, timeout=50)
    left, done = map(int, out.stdout.splitlines()[-1].split())
    assert 0 < mid < 450 and (left, done) == (0, 1), (mid, left, done)


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_unproven_entries_are_unchanged(tmp_path, channel):
    h = _owner(tmp_path / "fixture", channel, new=True)
    group = h.owner_compact_dir / "by_task"
    group.mkdir()
    valid = _row("by_task", 1)
    cases = {
        "future.json": json.dumps({**valid, "schema_version": "unreleased"}).encode(),
        "extra.json": json.dumps({**valid, "other": 1}).encode(), "list.json": b"[]", "bad.json": b"{",
        "big.json": b" " * 65537, "linked.json": json.dumps(valid).encode(),
        "wrong-id.json": json.dumps(valid).encode(), "missing.json": b'{"schema_version":"owner-compact-index.v1"}',
        "ordinary.txt": b"unchanged", "duplicate.json": b'{"schema_version":"other","schema_version":"owner-compact-index.v1"}',
    }
    for name, payload in cases.items():
        (group / name).write_bytes(payload)
    (group / "subfolder").mkdir()
    (group / "subfolder" / "task-1.json").write_text(json.dumps(valid))
    (group / "alias.json").symlink_to("ordinary.txt")
    os.link(group / "linked.json", group / "linked-again.json")
    before = {p.name: (p.lstat().st_ino, p.lstat().st_mtime_ns) for p in group.iterdir()}
    r = _finish(h)
    assert {p.name: (p.lstat().st_ino, p.lstat().st_mtime_ns) for p in group.iterdir()} == before
    assert all((group / k).read_bytes() == v for k, v in cases.items())
    assert (group / "alias.json").is_symlink() and (group / "linked.json").stat().st_nlink == 2
    assert (group / "subfolder" / "task-1.json").is_file()
    # A baseline lacking the feature still satisfies pure preservation.
    if "legacy_pointers" in r["cursor"]:
        assert r["cursor"]["legacy_pointers"]["kept"] == {
            "not_regular": 5, "too_large": 1, "unparsable": 2, "unknown_schema": 4, "extra_keys": 1,
        }


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_neighbor_families_stay_byte_identical(tmp_path, channel):
    h = _owner(tmp_path / "fixture", channel, new=True)
    paths = []
    for family in ("archive", "evidence", "conversations"):
        folder = h.owner_compact_dir / family
        folder.mkdir(exist_ok=True)
        f = folder / "unchanged.bin"
        f.write_bytes(family.encode())
        paths.append(f)
    _tick(h, {})
    assert [p.read_bytes() for p in paths] == [b"archive", b"evidence", b"conversations"]

def _finish(home, cursor=None):
    for _ in range(500):
        result = _tick(home, cursor or {})
        cursor = result["cursor"]
        if result["complete"]:
            return result
    raise AssertionError("compact lane did not finish")


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_absent_folders_do_not_create_anything(tmp_path, channel):
    h = _owner(tmp_path / "fixture", channel, new=True)
    before = {p.relative_to(h.owner_home_dir) for p in h.owner_home_dir.rglob("*")}
    r = _finish(h)
    assert before == {p.relative_to(h.owner_home_dir) for p in h.owner_home_dir.rglob("*")}
    assert "legacy_pointers" not in r["cursor"]


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_final_identity_veto_preserves_the_named_leaf(tmp_path, channel, monkeypatch):
    # A changed decision at the final identity gate; no filesystem replacement or interleaving.
    from importlib.util import find_spec

    h = _owner(tmp_path / "fixture", channel, new=True)
    _seed(h, 3)
    target = h.owner_compact_dir / "by_run/run-1.json"
    raw = target.read_bytes()
    module = "agent_py_agent.agent.conversation.compact_legacy_pointers"
    if find_spec(module):
        from agent_py_agent.agent.conversation import compact_legacy_pointers as old
        original = old._final_match
        def changed(fd, name, expected):
            return name != "run-1.json" and original(fd, name, expected)
        monkeypatch.setattr(old, "_final_match", changed)
    r = _finish(h)
    assert target.read_bytes() == raw
    assert _files(h) == 2 and r["cursor"]["legacy_pointers"]["kept"] == {"changed": 2}
    assert r["cursor"]["legacy_pointers"]["removed"] == 7


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_crash_after_unlink_recovers_one_exact_retirement(tmp_path, channel):
    # Terminate only this disposable child, after its own successful ordinary unlink.
    root = tmp_path / "fixture"
    h = _owner(root, channel, new=True)
    _seed(h, 14)
    _activate_marker(h)
    code = _PAGE_PATCH + """
from importlib.util import find_spec
import os, sys
from pathlib import Path
from agent_py_agent.tests.test_fr_compact_legacy_pointers import _owner, _one_persisted
h = _owner(Path(sys.argv[1]), sys.argv[2], new=False)
if find_spec('agent_py_agent.agent.conversation.compact_legacy_pointers'):
    from agent_py_agent.agent.conversation import compact_legacy_pointers as old
    real = old._unlink_checked
    def crash(*args):
        result = real(*args)
        if result == 'removed':
            os._exit(86)
        return result
    old._unlink_checked = crash
for _ in range(40):
    if _one_persisted(h)['complete']:
        break
"""
    child = subprocess.run([sys.executable, "-X", "gil=0", "-c", code, str(root), channel],
                           capture_output=True, text=True, timeout=60)
    assert child.returncode == 86 and _files(h) == 41, (child.returncode, child.stderr[-500:])
    for _ in range(120):
        if (r := _one_persisted(h))["complete"]:
            break
    status = r["cursor"]["legacy_pointers"]
    assert status["complete"] and status["removed"] == 42 and _files(h) == 0
    assert status["absent_after_intent"] == 1
    assert not any((h.owner_compact_dir / g).exists() for g in _FOLDERS)


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_legal_hold_does_not_consume_a_prepared_page(tmp_path, channel):
    from dataclasses import replace

    h = _owner(tmp_path / "fixture", channel, new=True)
    _seed(h, 4)
    r = _tick(h, {})
    req = StorageLaneRequest(kind="compact_checkpoints", home=h, now=1_730_000_000,
                             cursor=r["cursor"], budget=StorageLaneBudget(128, 8 << 20, None),
                             legal_hold=True, include_global_indexes=False, pressure=None, commit=None)
    guarded = validate_lane_receipt(resolve_storage_lane("compact_checkpoints")(req))
    assert _files(h) == 12 and guarded["cursor"] == r["cursor"]
    assert guarded.get("deferred_reason") == "legal_hold"
    zero = validate_lane_receipt(resolve_storage_lane("compact_checkpoints")(
        replace(req, legal_hold=False, budget=StorageLaneBudget(0, 0, None))))
    assert not zero["complete"] and _files(h) == 12
