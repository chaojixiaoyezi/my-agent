"""562: read-side evidence only. No pack, retention, scheduler, delivery or runtime bootstrap."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.conversation.store_layout import ConversationStorage
from agent_py_agent.agent.user_space import directory_paging
from agent_py_agent.agent.user_space import wake_ledger_pack as pack

OWNER_LAYOUTS = ("local/main", "providers/feishu/users/ou_synthetic_562")
WORKSPACES = ("workspace", "runtime", "workspaces")
HANDLED_DIR = ("conversations", "wake_queue", "handled")
THREAD, RUN, WAKE = "thread-562", "run-562", "wake-562"
KEY = f"scheduler-run:{RUN}"

# Real release readers differ (1117 does not have published_signal). Check reference
# files before import; child additionally verifies the origin of all three modules.
RELEASES = (
    ("MY_AGENT_RELEASE_1208_EXPORT", "1d2c984eff52842f061639ba1f715c6fee330db1492b2df5b362bfbc3411d2fd",
     "9dd10bbdc19ffa63fb83b521481d83bbb428de640e019b55114bddab07c6902e"),
    ("MY_AGENT_B2_LEGACY_EXPORT", "0046d3c61fb2277eb3480104b69ec2ce33cc7b5273bb0987bfe7f84d161a73a7",
     "d70ae6e5b2737ed0d8417101ad5f226774dee5efe36f98c910261f40b043ca02"),
)
LAYOUT_SHA = "c62afac639e0dc188bb7f4dae8d40acb4623535840b349390f50cb9dc5f9bbe3"


def _base(owner, scope):
    return owner.joinpath(*WORKSPACES, scope) if scope else owner


def _loose_fixture(owner):
    """Three ordinary same-owner stores, each with the same key and a different value."""
    rows = []
    for scope in ("", "alpha", "beta"):
        store = ConversationStorage(_base(owner, scope) / "conversations", initialize=False)
        marker = scope or "owner"
        signal = WakeSignal(WAKE, THREAD, status="handled", handled_at=12, created_at=10, urgency="normal",
                            reason="scheduled_job_due", root_task_id=RUN, dedupe_key=KEY, summary=marker)
        # These are the ordinary business record formats, not a runtime witness or an archive.
        envelope = signal.to_dict()
        receipt = {"schema_version": "wake_dedupe.v2", "phase": "published", "retain_handled": False,
                   "thread_id": THREAD, "dedupe_key": KEY, "wake_signal_id": WAKE, "observation": None,
                   "signal": {**envelope, "status": "pending", "handled_at": 0.0}, "updated_at": 12}
        handled = store.wake_handled_dir / f"{WAKE}.json"
        dedupe = store.wake_dedupe_path(THREAD, KEY)
        original = {}
        for path, value in ((handled, envelope), (dedupe, receipt)):
            path.parent.mkdir(parents=True)
            original[path] = json.dumps(value, sort_keys=True).encode()
            path.write_bytes(original[path])
        rows.append((store, marker, original))
    return rows


@pytest.mark.parametrize("layout", OWNER_LAYOUTS)
def test_same_owner_same_key_in_three_stores_keeps_full_relative_identity(tmp_path, layout):
    owner = tmp_path / "owners" / layout
    rows = _loose_fixture(owner)
    ids = set()
    for store, marker, original in rows:
        assert publication.publication_receipt(store, THREAD, KEY) == "handled"
        assert publication.published_signal(store, THREAD, KEY).summary == marker
        for path, data in original.items():
            located = pack._locate(path)
            assert located == (owner, path.relative_to(owner).as_posix())
            ids.add(located)
            assert path.read_bytes() == data
    assert len(ids) == 2 * len(rows)


def _populate(owner, scope, count):
    directory = _base(owner, scope).joinpath(*HANDLED_DIR)
    directory.mkdir(parents=True)
    # Neutral names are enumerated but are never eligible for handling or packing.
    names = {f"sample-{n:03d}.txt" for n in range(count)}
    for name in names:
        (directory / name).touch()
    return names


def _step(owner, cursor):
    # The existing clock budget is spent; finish the current batch and save a real cursor.
    page = pack._Page(owner, now=0, deadline=0, activated_ns=None, held=())
    cursor, complete = pack._discover(page, cursor)
    assert not page.items and not page.orphans
    # Exercise a real JSON round trip, not a retained native iterator supplied by the test.
    return json.loads(json.dumps(cursor)), complete


def _finish_sweep(owner, cursor):
    for _ in range(64):
        cursor, complete = _step(owner, cursor)
        if complete:
            assert cursor == {}
            return
    pytest.fail("bounded ordinary directory fixture did not finish its sweep")


@pytest.mark.parametrize("layout", OWNER_LAYOUTS)
def test_workspace_boundary_removal_addition_then_complete_stable_sweep(tmp_path, monkeypatch, layout):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        owner = tmp_path / "owners" / layout
        population = {scope: _populate(owner, scope, count) for scope, count in (("", 1), ("alpha", 69), ("beta", 68))}
        visits = Counter()
        actual_page = directory_paging.directory_page

        def record_page(root, parts, *args, **kwargs):
            result = actual_page(root, parts, *args, **kwargs)
            if tuple(parts[-3:]) == HANDLED_DIR:
                for name in result[0]:
                    if name.startswith("sample-"):
                        visits[(Path(*parts).as_posix(), name)] += 1
            return result

        monkeypatch.setattr(directory_paging, "directory_page", record_page)
        cursor, complete = _step(owner, {})
        assert not complete and cursor["space"] in ("alpha", "beta") and "at" not in cursor
        selected = cursor["space"]
        # Move an ordinary directory aside; no files, paid work, or ledgers are removed.
        _base(owner, selected).rename(tmp_path / "preserved-workspace")
        population.pop(selected)
        population["new-scope"] = _populate(owner, "new-scope", 65)
        _finish_sweep(owner, cursor)  # a directory listing is not an atomic snapshot of additions
        visits.clear()
        _finish_sweep(owner, {})
        expected = {(str(_base(owner, scope).joinpath(*HANDLED_DIR).relative_to(owner)), name): 1
                    for scope, names in population.items() for name in names}
        assert visits == expected


_READ_ONLY = r"""
import json, sys
from pathlib import Path
from agent_py_agent.agent.conversation import models, store_layout, store_wake_publication as reader
old = Path.cwd().resolve() / "agent_py_agent/agent/conversation"
for module in (models, store_layout, reader):
    assert Path(module.__file__).resolve() == old / (module.__name__.split(".")[-1] + ".py")
locations, blank, thread, key, wake = json.load(sys.stdin)
out = []
for location in locations:
    storage = store_layout.ConversationStorage(location, initialize=False)
    out.append([reader.publication_receipt(storage, thread, key),
                reader._read_existing_identity(storage, wake).summary])
missing = store_layout.ConversationStorage(blank, initialize=False)
print(json.dumps([out, reader.publication_receipt(missing, thread, key)]))
"""


@pytest.mark.parametrize("export_var,reader_sha,models_sha", RELEASES, ids=("1208", "1117"))
def test_reference_readers_keep_loose_pairs_and_report_missing_without_writes(tmp_path, export_var, reader_sha, models_sha):
    supplied = os.environ.get(export_var)
    if not supplied:
        pytest.skip(f"{export_var}: signed-off reference export was not supplied")
    tree = Path(supplied).resolve()
    for rel, expected in (("store_wake_publication", reader_sha), ("store_layout", LAYOUT_SHA), ("models", models_sha)):
        path = tree / "agent_py_agent/agent/conversation" / f"{rel}.py"
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected
    # Each owner lives in its own toy fixture. No reads are requested across owners.
    for layout in OWNER_LAYOUTS:
        owner = tmp_path / "owners" / layout
        rows = _loose_fixture(owner)
        blank = _base(owner, "never-created") / "conversations"
        stdin = [[str(store.root) for store, _, _ in rows], str(blank), THREAD, KEY, WAKE]
        # An export can have pre-existing pyc files: -B prevents writes, an empty prefix prevents reads.
        empty_cache = tmp_path / "reference-no-bytecode"
        assert not empty_cache.exists()
        child = subprocess.run([sys.executable, "-B", "-X", f"pycache_prefix={empty_cache}", "-X", "gil=0",
                                "-c", _READ_ONLY], cwd=tree,
                               env={k: os.environ[k] for k in ("PATH", "HOME", "MY_AGENT_HOME", "TMPDIR")} |
                                   {"PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1"},
                               input=json.dumps(stdin), text=True, capture_output=True, timeout=45)
        assert child.returncode == 0, child.stderr
        assert json.loads(child.stdout) == [[["handled", marker] for _, marker, _ in rows], ""]
        assert not blank.exists() and not empty_cache.exists()
        for _, _, original in rows:
            assert all(path.read_bytes() == data for path, data in original.items())
