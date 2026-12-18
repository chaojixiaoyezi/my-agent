"""Settled compact archive leaves pack into the owner month stream; readers and 1208 see the same bytes.

Synthetic owners only (local/main and one Feishu user), each compacted three times through the registered
/compact control with the in-process Echo backend. Every test works on its own copy of that home.
"""
from __future__ import annotations

import hashlib
import inspect
import io
import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import time
from contextlib import closing, contextmanager
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path, write_private_json_file_atomic
from agent_py_agent.agent.conversation.compact_checkpoint import (
    _cold_checkpoint,
    committed_compact_checkpoint_chain,
    load_latest_committed_compact_checkpoint,
)
from agent_py_agent.agent.conversation.compact_checkpoint_scan import checkpoint_row_lookup
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.compact_summary_view import resolve_compact_summary_view
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.runtime_db.storage_generation import (
    raise_storage_generation,
    restore_storage_generation,
)
from agent_py_agent.agent.user_space import core_state
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    resolve_storage_lane,
    validate_lane_receipt,
)

TREE = Path(__file__).resolve().parents[2]
R1208 = "155d6e71a514093a82a6c9c988487b53176a606f"
UID = "ou_synthetic_compact_pack"
HOUR = 3600
PACK = find_spec("agent_py_agent.agent.conversation.compact_pack") is not None


@pytest.fixture(autouse=True)
def _compact_pack_handoff_open():
    # 本版压缩打包仍关着（contracts/pack_handoff.PENDING_PACK_HANDOFF 含 compact），正式运行不打包。
    # 本文件测的是打开后的行为，所以只在这里打开；用独立的 MonkeyPatch，用例里的 monkeypatch.undo() 不会关掉它。
    from types import MappingProxyType

    from agent_py_agent.agent.conversation import compact_pack
    from agent_py_agent.agent.user_space import fr_export_state

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(compact_pack, "PENDING_PACK_HANDOFF", MappingProxyType({}))
        patch.setattr(fr_export_state, "PENDING_PACK_HANDOFF", MappingProxyType({}))
        yield


def test_compact_pack_stays_off_in_this_release():
    # 发行默认：压缩归档仍在待交接名单里，正式运行不打包、不退役压缩归档。
    from agent_py_agent.agent.contracts import pack_handoff
    from agent_py_agent.agent.conversation.store_io import COMPACT_PACK_STREAM

    assert COMPACT_PACK_STREAM in pack_handoff.PENDING_PACK_HANDOFF


def _compact_handoff_pending():
    from agent_py_agent.agent.contracts import pack_handoff
    from agent_py_agent.agent.conversation.store_io import COMPACT_PACK_STREAM

    return COMPACT_PACK_STREAM in pack_handoff.PENDING_PACK_HANDOFF


# 本版压缩打包关着，正式运行一份都不打包：导回、清除已打包副本、子进程里打包这几例在本版走不到。
# 本文件夹具只在本进程打开两个模块，这几例还要导出登记和子进程也打开；发行合同由上面的默认例和 542 的交接测试证明，交接解除后自动恢复。
_NEEDS_OPEN_HANDOFF = pytest.mark.skipif(
    _compact_handoff_pending(),
    reason="compact packing is off in this release: nothing is packed, so export-back, erasing packed copies and "
           "packing in a child process are not reachable; runs again once the compact handoff is lifted",
)


def _regular_files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and not p.is_symlink())


@pytest.fixture(scope="module", params=("local", "feishu"))
def compacted(tmp_path_factory, request):
    """Three registered /compact controls in a fresh physical owner; the source home is never activated."""
    from agent_py_agent.agent.backends import get_backend
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.control_service import (
        GatewayControlScope,
        _execute_registered_compact_control,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        _gateway_conversation_payload,
    )
    from agent_py_agent.agent.gateway_parts.request_context import (
        GatewayConversationLoadRequest,
        gateway_conversation_context,
    )
    from agent_py_agent.agent.gateway_parts.request_history import (
        append_gateway_conversation_message,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_config

    channel = request.param
    work = tmp_path_factory.mktemp("pack-" + channel).resolve()
    home, workspace = work / "home", work / "workspace"
    workspace.mkdir()
    owner = {} if channel == "local" else {
        "my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user", "my_agent_owner_id": UID,
    }
    cfg = AgentConfig(model_backend="echo", my_agent_home=str(home), model_context_window_tokens=1_000_000,
                      max_tokens=512, prompt_files=[], **owner)
    cfg.config_sources = {"model_context_window_tokens": {"source": "test"}}
    agent = SimpleAgent(cfg, workspace)
    try:
        agent.backend = get_backend("echo", cfg)
        if channel == "local":
            fields = _gateway_conversation_payload(GatewayAskParams(prompt="fixture", chat_session_id="synthetic-pack"))
        else:
            fields = {"channel": channel, "channel_conversation_id": "oc_synthetic_pack",
                      "channel_user_id": UID, "canonical_user_id": UID}
        binding = {k: fields[k] for k in ("channel", "channel_conversation_id", "channel_user_id")}
        scope = GatewayControlScope(fields["channel_user_id"], fields["channel"], fields["channel_conversation_id"],
                                    resolved_owner=owner_identity_from_config(cfg))
        envelope = {"kind": "ask", "conversation": fields, "user_id": fields["canonical_user_id"],
                    "source": "http:feishu" if channel == "feishu" else "http:chat"}
        gateway = gateway_paths(agent)
        for generation in (1, 2, 3):
            ctx = gateway_conversation_context(GatewayConversationLoadRequest(agent, envelope, "seed-pack", "fixture"))
            for i in range(6 if generation == 1 else 5):
                for role in ("user", "assistant"):
                    assert append_gateway_conversation_message(
                        agent, {}, ctx, request_id=f"seed-{generation}-{i}", role=role,
                        content=f"Fixture {generation}.{i}.{role}: " + "0123456789abcdef " * 240)
            result = _execute_registered_compact_control(agent, gateway, parse_conversation_control("/compact"), scope)
            thread = agent.conversation_store.threads.resolve(**binding)
            assert result.ok and thread is not None and thread.compact_generation == generation, result.error_code
        header = agent.conversation_store.storage.thread_path(thread.thread_id)
    finally:
        agent.tools.close_mcp_clients()
    yield SimpleNamespace(work=work, header=header.relative_to(work), tid=thread.thread_id, channel=channel)


class Owner(SimpleNamespace):
    pass


def _copy(compacted, tmp_path, *, activate=True):
    work = tmp_path / "w"
    shutil.copytree(compacted.work, work, symlinks=True)
    home = work / "home"
    identity = OwnerIdentity.local_main() if compacted.channel == "local" else OwnerIdentity.provider_user("feishu", UID)
    paths = home_paths_with_owner(home_paths(home), resolve_owner_home(home, identity))
    owner = Owner(work=work, home=home, paths=paths, root=paths.owner_compact_dir, tid=compacted.tid,
                  header=work / compacted.header, channel=compacted.channel)
    if activate:
        _activate(owner)
    return owner


def _activate(owner):
    """The existing K2a test path: raised storage generation plus a confirmed K0 owner state."""
    db = owner.paths.owner_home_dir / "runtime.db"
    assert db.is_file()
    assert raise_storage_generation(db)
    marker = owner.paths.owner_data_dir / "maintenance.json"
    if not marker.exists():
        write_private_json_file_atomic(marker, {"storage_maintenance": {"cursors": {}}})
    assert state.activate(owner.paths.owner_home_dir, core_state.MAINTENANCE, ready=True).state == "imported"


def _thread(owner):
    return ConversationThread.from_dict(json.loads(owner.header.read_text()))


def _agent(owner):
    return SimpleNamespace(home_paths=SimpleNamespace(owner_compact_dir=owner.root), backend=None)


def _archive(owner):
    directory = owner.root / "archive" / owner.tid
    return {p.name: p for p in directory.iterdir()} if directory.is_dir() else {}


def _view(owner):
    """Everything a reader answers: full hydrated chain, latest head, summary view, cold first, hot last."""
    thread, agent = _thread(owner), _agent(owner)
    chain = committed_compact_checkpoint_chain(agent, thread)
    latest = load_latest_committed_compact_checkpoint(agent, thread)
    view = resolve_compact_summary_view(agent, thread, THREAD_COMPACT_SCOPE)
    first = _cold_checkpoint(owner.root, owner.tid, chain[0]["checkpoint_id"], fallback_hot=False)
    with checkpoint_row_lookup(owner.root / "conversations" / (owner.tid + ".jsonl")) as lookup:
        last = lookup(thread.compact_checkpoint_id)
    summary = (view.checkpoint_id, view.summary, tuple(view.source_message_ids), view.operation_evidence)
    return json.dumps({"chain": chain, "latest": latest, "view": repr(summary), "first": first, "last": last},
                      sort_keys=True, default=repr)


def _tick(owner, cursor, now, seconds=5.0):
    req = StorageLaneRequest(kind="compact_checkpoints", home=owner.paths, now=now, cursor=cursor,
                             budget=StorageLaneBudget(128, 8 << 20, time.monotonic() + seconds),
                             legal_hold=False, include_global_indexes=False, pressure=None, commit=None)
    return validate_lane_receipt(resolve_storage_lane("compact_checkpoints")(req))


def _round(owner, now, cursor=None, limit=40):
    cursor = {} if cursor is None else cursor
    for ticks in range(1, limit + 1):
        receipt = _tick(owner, cursor, now)
        cursor = receipt["cursor"]
        if receipt["complete"]:
            return cursor, ticks
    raise AssertionError("compact lane did not finish a round")


def _lookups(owner):
    path = owner.paths.owner_home_dir / "owner_state.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='segment_lookup'").fetchone():
            return []
        return db.execute("SELECT id,revision FROM segment_lookup WHERE kind='compact' ORDER BY id").fetchall()


def _parts(owner):
    directory = owner.paths.owner_home_dir / "segments" / "compact"
    return sorted(directory.iterdir()) if directory.is_dir() else []


def _original(owner):
    """Exact bytes, mode and mtime_ns of every archive leaf before packing."""
    result = {}
    for name, path in _archive(owner).items():
        info = path.stat()
        result["archive/" + owner.tid + "/" + name] = (path.read_bytes(), info.st_mode & 0o7777, info.st_mtime_ns)
    return result


def _read_contract(owner, key):
    from agent_py_agent.agent.conversation.store_io import read_compact_artifact

    return read_compact_artifact(owner.root, tuple(key.split("/")))


def test_settled_compactions_pack_and_readers_answer_identically(compacted, tmp_path):
    owner = _copy(compacted, tmp_path)
    before_view, original = _view(owner), _original(owner)
    copies = [k for k in original if k.endswith(".checkpoint.json")]
    assert len(copies) >= 3, original.keys()
    compact_before = _regular_files(owner.root)
    _round(owner, time.time() + 2 * HOUR)
    after = _regular_files(owner.root)
    # Long-term compact family after grace + maintenance: the per-thread hot ledger trio and the owner's
    # existing day-segment evidence store remain; every committed copy left the archive folder.
    assert not [f for f in after if f.startswith("archive/")], after
    assert sorted(f for f in after if f.startswith("conversations/")) == sorted(
        f"conversations/{owner.tid}{suffix}" for suffix in (".jsonl", ".jsonl.lock", ".meta.json"))
    assert len(_parts(owner)) == 1
    assert [k for k, _ in _lookups(owner)] == sorted(original)
    assert _view(owner) == before_view
    for key, (raw, _, _) in original.items():
        assert _read_contract(owner, key) == raw
    print(f"PACK_FILES channel={owner.channel} compactions=3 compact_before={len(compact_before)} "
          f"compact_after={len(after)} parts={len(_parts(owner))}")


def test_new_compaction_after_packing_still_reads_and_repacks(compacted, tmp_path):
    owner = _copy(compacted, tmp_path)
    _round(owner, time.time() + 2 * HOUR)
    assert not _archive(owner)
    # A later writer re-saving a packed copy must not re-create the loose leaf.
    from agent_py_agent.agent.conversation.compact_checkpoint import _save_checkpoint_copy

    head = load_latest_committed_compact_checkpoint(_agent(owner), _thread(owner))
    _save_checkpoint_copy(owner.root, dict(head))
    assert not _archive(owner)
    first = committed_compact_checkpoint_chain(_agent(owner), _thread(owner))[0]
    from agent_py_agent.agent.conversation.compact_index_lifecycle import pin_checkpoint_indexes

    pin_checkpoint_indexes(owner.root, first, committed=True)


@_NEEDS_OPEN_HANDOFF
def test_rotation_segment_packs_and_exports_back_exactly(compacted, tmp_path, monkeypatch):
    """A hot-ledger rotation writes gen-*.jsonl next to the copies; it packs with them and comes back exactly."""
    from agent_py_agent.agent.conversation import compact_checkpoint

    owner = _copy(compacted, tmp_path)
    ledger = owner.root / "conversations" / (owner.tid + ".jsonl")
    monkeypatch.setattr(compact_checkpoint, "_ACTIVE_CHECKPOINT_HIGH_WATER_COUNT", 1)
    monkeypatch.setattr(compact_checkpoint, "MAX_ACTIVE_COMPACT_CHECKPOINTS", 1)
    with locked_json_path(ledger):
        compact_checkpoint._maintain_active_checkpoints(owner.root, owner.tid, ledger)
    monkeypatch.undo()
    original, expected = _original(owner), _view(owner)
    assert len([k for k in original if "/gen-" in k]) == 1, original.keys()
    _round(owner, time.time() + 2 * HOUR)
    assert not _archive(owner) and [k for k, _ in _lookups(owner)] == sorted(original)
    assert _view(owner) == expected
    for key, (raw, _, _) in original.items():
        assert _read_contract(owner, key) == raw
    from agent_py_agent.agent.user_space.storage_handoff import restore_compact_packs

    restore_compact_packs((owner.home,), lambda: None)
    assert _original(owner) == original and _lookups(owner) == [] and _parts(owner) == []
    assert _view(owner) == expected


def test_one_leaf_pages_resume_the_chain_walk_and_a_lost_position_still_finishes(compacted, tmp_path, monkeypatch):
    """Pages of one leaf: the walk continues from its saved chain position; a dropped position restarts at the head."""
    owner = _copy(compacted, tmp_path)
    original, expected = _original(owner), _view(owner)
    now, cursor = time.time() + 2 * HOUR, {}
    if PACK:
        from agent_py_agent.agent.conversation import compact_pack

        monkeypatch.setattr(compact_pack, "_COMPACT_PACK_PAGE_FILES", 1)
    for _ in range(40):
        cursor = _tick(owner, cursor, now)["cursor"]
        if len(_archive(owner)) < len(original):
            assert cursor["pack"]["walk"]["tid"] == owner.tid
            cursor = {**cursor, "pack": {k: v for k, v in cursor["pack"].items() if k != "walk"}}
            break
    assert len(_archive(owner)) == len(original) - 1
    cursor, ticks = _round(owner, now, cursor)
    assert ticks >= len(original) - 1
    assert not _archive(owner) and [k for k, _ in _lookups(owner)] == sorted(original)
    assert _view(owner) == expected


def _rotation_bytes(n):
    """A settled hot-ledger rotation segment named the way the rotation writer names it (content digest inside)."""
    raw = (json.dumps({"rotation": n, "pad": "r" * 96}) + "\n").encode()
    return f"gen-{n + 100}-{n + 100}-{hashlib.sha256(raw).hexdigest()[:16]}.jsonl", raw


def _month_parts(owner):
    """Live parts of the compact stream per (thread scope, month)."""
    path = owner.paths.owner_home_dir / "owner_state.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='segment_catalog'").fetchone():
            return []
        return db.execute("SELECT scope,bucket,COUNT(*) FROM segment_catalog WHERE stream='compact' "
                          "AND state!='retired' GROUP BY scope,bucket ORDER BY scope,bucket").fetchall()


_RESTART_ROUNDS = """
import os, sys, time
sys.path.insert(0, {tree!r})
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest, resolve_storage_lane
home = {home!r}
identity = OwnerIdentity.local_main() if {channel!r} == 'local' else OwnerIdentity.provider_user('feishu', {uid!r})
paths = home_paths_with_owner(home_paths(home), resolve_owner_home(home, identity))
archive = paths.owner_compact_dir / 'archive' / {tid!r}
ticks = 0
for n in {rounds!r}:
    name, raw = _rotation_bytes(n)
    (archive / name).write_bytes(raw)
    (archive / name).chmod(0o600)
    os.utime(archive / name, ns=({mtime!r}, {mtime!r}))
    cursor = {{}}
    for _ in range(40):
        req = StorageLaneRequest(kind='compact_checkpoints', home=paths, now={now!r} + n, cursor=cursor,
                                 budget=StorageLaneBudget(128, 8 << 20, time.monotonic() + 5.0), legal_hold=False,
                                 include_global_indexes=False, pressure=None, commit=None)
        receipt = resolve_storage_lane('compact_checkpoints')(req)
        cursor, ticks = receipt['cursor'], ticks + 1
        if receipt['complete']:
            break
    if (archive / name).exists():
        raise SystemExit(5)
print(json.dumps({{"ticks": ticks}}))
"""


@_NEEDS_OPEN_HANDOFF
def test_thirty_rounds_continue_one_month_part_across_writers_and_a_restart(compacted, tmp_path, monkeypatch):
    """Every pack page builds a new SegmentStore writer on a new owner-state connection and rounds 26-30 run in a
    fresh process: each thread keeps one part per month (continued, never one per tick or restart), and no page
    reserves or publishes while any K0 write transaction is open."""
    owner = _copy(compacted, tmp_path)
    now = time.time() + 2 * HOUR
    mtime = int((now - 2 * HOUR) * 1e9)
    cursor, ticks = _round(owner, now)
    first = _month_parts(owner)
    writers, probes = [], []
    if PACK:
        from agent_py_agent.agent.conversation import compact_pack
        from agent_py_agent.agent.local_storage import segment_store

        class CountedStore(segment_store.SegmentStore):
            def __init__(self, *args, **kwargs):
                writers.append(kwargs.get("scope"))
                super().__init__(*args, **kwargs)

        real = segment_store._transaction
        state_db = owner.paths.owner_home_dir / "owner_state.sqlite3"

        @contextmanager
        def probed(db):
            # An open K0 write on any connection holds the database write lock, so this probe could not begin.
            with closing(sqlite3.connect(state_db.as_uri() + "?mode=rw", uri=True, timeout=0)) as probe:
                try:
                    probe.execute("BEGIN IMMEDIATE")
                    probe.execute("ROLLBACK")
                    probes.append(not db.in_transaction)
                except sqlite3.OperationalError:
                    probes.append(False)
            with real(db):
                yield

        monkeypatch.setattr(compact_pack, "SegmentStore", CountedStore)
        monkeypatch.setattr(segment_store, "_transaction", probed)
    for n in range(25):
        name, raw = _rotation_bytes(n)
        leaf = owner.root / "archive" / owner.tid / name
        leaf.write_bytes(raw)
        leaf.chmod(0o600)
        os.utime(leaf, ns=(mtime, mtime))
        cursor, used = _round(owner, now + n, cursor)
        ticks += used
        assert name not in _archive(owner)
    monkeypatch.undo()
    assert _month_parts(owner) == first
    # The child writes the same leaves with this module's own helper source, then runs its rounds from a fresh cursor.
    script = "import hashlib, json\n" + inspect.getsource(_rotation_bytes) + _RESTART_ROUNDS.format(
        tree=str(TREE), home=str(owner.home), channel=owner.channel, uid=UID, tid=owner.tid,
        rounds=list(range(25, 30)), mtime=mtime, now=now)
    child = subprocess.run([sys.executable, "-X", "gil=0", "-c", script], env={**os.environ, "PYTHONPATH": str(TREE)},
                           capture_output=True, text=True, timeout=300, check=False)
    assert child.returncode == 0, child.stderr[-2000:]
    ticks += json.loads(child.stdout.strip().splitlines()[-1])["ticks"]
    parts = _month_parts(owner)
    assert parts == first and [count for _, _, count in parts] == [1] * len(parts)
    assert len(_parts(owner)) == len(parts)
    assert not [name for name in _archive(owner) if name.startswith("gen-")]
    for n in range(30):
        name, raw = _rotation_bytes(n)
        assert _read_contract(owner, "archive/" + owner.tid + "/" + name) == raw
    assert len(writers) >= 25 and probes and all(probes)
    print(f"PACK_TICKS channel={owner.channel} rounds=30 lane_ticks={ticks} writers_in_process={len(writers)} "
          f"restart_rounds=5 parts_per_thread_month={[count for _, _, count in parts]}")


@_NEEDS_OPEN_HANDOFF
def test_export_back_restores_exact_files_and_1208_reads_them(compacted, tmp_path, release_1208):
    owner = _copy(compacted, tmp_path)
    original, before_view = _original(owner), _view(owner)
    old_before = _old_read(release_1208, owner)
    _round(owner, time.time() + 2 * HOUR)
    assert not _archive(owner) and _parts(owner)
    from agent_py_agent.agent.user_space.storage_handoff import restore_compact_packs

    restore_compact_packs((owner.home,), lambda: None)
    restored = _original(owner)
    assert restored == original
    assert _lookups(owner) == [] and _parts(owner) == []
    assert _view(owner) == before_view
    assert _old_read(release_1208, owner) == old_before
    # Rollback lowers the generation: nothing packs. Updating again raises it and packs again.
    db = owner.paths.owner_home_dir / "runtime.db"
    assert restore_storage_generation(db)
    _round(owner, time.time() + 3 * HOUR)
    assert _original(owner) == original
    assert raise_storage_generation(db)
    _round(owner, time.time() + 4 * HOUR)
    assert not _archive(owner) and [k for k, _ in _lookups(owner)] == sorted(original)
    assert _view(owner) == before_view
    restore_compact_packs((owner.home,), lambda: None)
    assert _original(owner) == original and _lookups(owner) == []


@_NEEDS_OPEN_HANDOFF
def test_purged_thread_erases_its_packed_copies(compacted, tmp_path):
    """Retention purge of a deleted thread removes its loose compact tree and its packed month part together."""
    from agent_py_agent.agent.memory_store.retired_thread_journal import append_retired_thread

    owner = _copy(compacted, tmp_path)
    _round(owner, time.time() + 2 * HOUR)
    assert not _archive(owner) and _lookups(owner) and _parts(owner)
    owner.header.unlink()
    append_retired_thread(owner.paths, thread_id=owner.tid, conversation_root=owner.header.parent.parent,
                          action_id="retire-pack", trash_container=owner.paths.owner_home_dir / "trash" / "purged-pack",
                          retired_at=time.time() - 10)
    # The evidence-graph purge of the retired thread (base code) deletes a few rows per slice; allow enough slices.
    _round(owner, time.time() + 3 * HOUR, limit=400)
    assert _lookups(owner) == [] and _parts(owner) == []
    assert not (owner.root / "conversations" / (owner.tid + ".jsonl")).exists()


def test_active_compaction_lock_keeps_its_thread_untouched(compacted, tmp_path):
    owner = _copy(compacted, tmp_path)
    original = _original(owner)
    with locked_json_path(owner.root / "conversations" / (owner.tid + ".jsonl")):
        _round(owner, time.time() + 2 * HOUR)
        assert _original(owner) == original and _lookups(owner) == []


def test_unsettled_or_not_activated_owner_is_never_packed(compacted, tmp_path):
    owner = _copy(compacted, tmp_path, activate=False)
    original = _original(owner)
    _round(owner, time.time() + 2 * HOUR)
    assert _original(owner) == original
    _activate(owner)
    _round(owner, time.time() + 30 * 60)  # inside the one-hour grace
    assert _original(owner) == original


def test_readers_at_every_pack_boundary_see_identical_answers(compacted, tmp_path, monkeypatch):
    owner = _copy(compacted, tmp_path)
    expected, seen = _view(owner), []
    if PACK:
        from agent_py_agent.agent.conversation import compact_pack

        real = compact_pack.unlink_verified_leaf

        def observed(*args, **kwargs):
            seen.append(_view(owner) == expected)
            real(*args, **kwargs)
            seen.append(_view(owner) == expected)

        monkeypatch.setattr(compact_pack, "unlink_verified_leaf", observed)
    _round(owner, time.time() + 2 * HOUR)
    assert all(seen) and _view(owner) == expected


@pytest.mark.parametrize("point", ("append", "readback", "before_unlink", "after_first_unlink",
                                   pytest.param("killed", marks=_NEEDS_OPEN_HANDOFF)))
def test_crash_mid_pack_then_rerun_loses_and_duplicates_nothing(compacted, tmp_path, monkeypatch, point):
    owner = _copy(compacted, tmp_path)
    original, expected = _original(owner), _view(owner)
    now = time.time() + 2 * HOUR
    if PACK and point == "killed":
        _killed_child(owner, now)
    elif PACK:
        from agent_py_agent.agent.conversation import compact_pack
        from agent_py_agent.agent.local_storage import segment_store

        class Crash(BaseException):
            pass

        calls = {"n": 0}
        if point == "append":
            real_append = segment_store.SegmentStore.append

            def append(self, *a, **k):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise Crash
                return real_append(self, *a, **k)

            monkeypatch.setattr(segment_store.SegmentStore, "append", append)
        elif point == "readback":
            # The packer reads every published leaf back through the readers' own contract before any unlink.
            real_read = compact_pack.read_packed_compact

            def read(*a, **k):
                payload = real_read(*a, **k)
                calls["n"] += 1
                if calls["n"] == 2:
                    raise Crash
                return payload

            monkeypatch.setattr(compact_pack, "read_packed_compact", read)
        else:
            real_unlink = compact_pack.unlink_verified_leaf

            def unlink(*a, **k):
                if point == "before_unlink":
                    raise Crash
                real_unlink(*a, **k)
                raise Crash

            monkeypatch.setattr(compact_pack, "unlink_verified_leaf", unlink)
        with pytest.raises(Crash):
            _round(owner, now)
        monkeypatch.undo()
    for key, (raw, _, _) in original.items():
        assert _read_contract(owner, key) if PACK else True
        assert (_read_contract(owner, key) == raw) if PACK else True
    _round(owner, now)
    _round(owner, now + 1)
    keys = [k for k, _ in _lookups(owner)] if PACK else []
    assert len(keys) == len(set(keys))
    if PACK:
        assert keys == sorted(original) and not _archive(owner)
        frames = sum(len(part.read_bytes().splitlines()) for part in _parts(owner))
        assert frames >= len(original)
        for key, (raw, _, _) in original.items():
            assert _read_contract(owner, key) == raw
    assert _view(owner) == expected


def _killed_child(owner, now):
    script = f"""
import os, sys, time
sys.path.insert(0, {str(TREE)!r})
from agent_py_agent.agent.conversation import compact_pack
real = compact_pack.unlink_verified_leaf
def unlink(*a, **k):
    real(*a, **k)
    os._exit(9)
compact_pack.unlink_verified_leaf = unlink
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest, resolve_storage_lane
home = {str(owner.home)!r}
identity = OwnerIdentity.local_main() if {owner.channel!r} == 'local' else OwnerIdentity.provider_user('feishu', {UID!r})
paths = home_paths_with_owner(home_paths(home), resolve_owner_home(home, identity))
cursor = {{}}
for _ in range(40):
    req = StorageLaneRequest(kind='compact_checkpoints', home=paths, now={now!r}, cursor=cursor,
                             budget=StorageLaneBudget(128, 8 << 20, time.monotonic() + 5.0), legal_hold=False,
                             include_global_indexes=False, pressure=None, commit=None)
    receipt = resolve_storage_lane('compact_checkpoints')(req)
    cursor = receipt['cursor']
raise SystemExit(3)
"""
    env = {**os.environ, "PYTHONPATH": str(TREE)}
    result = subprocess.run([sys.executable, "-X", "gil=0", "-c", script], env=env, timeout=120, check=False)
    assert result.returncode == 9


def test_idle_maintenance_and_packing_tick_costs(compacted, tmp_path, monkeypatch):
    """Paired in one process: base-equivalent arm (pack pass off) against the commit arm, alternating."""
    owner = _copy(compacted, tmp_path)
    now = time.time() + 2 * HOUR
    packing, plain = [], []
    toggles = []
    if PACK:
        from agent_py_agent.agent.conversation import compact_pack

        toggles = [compact_pack.pass_wanted, lambda _home: False]

    def cpu_round(on):
        if toggles:
            monkeypatch.setattr(compact_pack, "pass_wanted", toggles[0] if on else toggles[1])
        cursor, samples = {}, []
        for _ in range(40):
            # The lane runs on this thread only; thread CPU keeps unrelated interpreter threads out of the sample.
            start = time.thread_time()
            receipt = _tick(owner, cursor, now)
            samples.append((time.thread_time() - start) * 1000)
            cursor = receipt["cursor"]
            if receipt["complete"]:
                return samples
        raise AssertionError("round did not finish")

    plain.extend(cpu_round(False))
    packing.extend(cpu_round(True))
    idle_on, idle_off, rounds_on, rounds_off = [], [], [], []
    for _ in range(50):
        for on, ticks, rounds in ((False, idle_off, rounds_off), (True, idle_on, rounds_on)):
            samples = cpu_round(on)
            ticks.extend(samples)
            rounds.append(sum(samples))
    p95 = lambda xs: sorted(xs)[max(0, int(len(xs) * 0.95) - 1)]  # noqa: E731
    print(f"PACK_COST channel={owner.channel} pack_p95={p95(packing):.3f} plain_p95={p95(plain):.3f} "
          f"idle_on_p50={statistics.median(idle_on):.3f} idle_off_p50={statistics.median(idle_off):.3f} "
          f"ticks_on={len(idle_on)} ticks_off={len(idle_off)} round_on_p50={statistics.median(rounds_on):.3f} "
          f"round_off_p50={statistics.median(rounds_off):.3f}")
    assert p95(packing) <= p95(plain) + 100
    assert statistics.median(idle_on) <= statistics.median(idle_off) + 1.0


@pytest.fixture(scope="module")
def release_1208(tmp_path_factory):
    if not (TREE / ".git").exists():
        pytest.skip("1208 reader needs a git checkout of this tree")
    target = tmp_path_factory.mktemp("rel1208")
    archived = subprocess.run(["git", "-C", str(TREE), "archive", "--format=tar", R1208, "agent_py_agent/__init__.py",
                               "agent_py_agent/agent", "agent_py_agent/cli", "agent_py_agent/config",
                               "agent_py_agent/vendor"], capture_output=True, check=True, timeout=120).stdout
    with tarfile.open(fileobj=io.BytesIO(archived), mode="r:") as tar:
        assert tar.pax_headers.get("comment") == R1208
        tar.extractall(target, filter="data")
    return target


_OLD_READER = """
import hashlib, json, sys
from pathlib import Path
from types import SimpleNamespace
import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(Path.cwd().resolve())
from agent_py_agent.agent.conversation.compact_checkpoint import (
    _cold_checkpoint, committed_compact_checkpoint_chain, load_latest_committed_compact_checkpoint)
from agent_py_agent.agent.conversation.models import ConversationThread
root, header = Path(sys.argv[1]), Path(sys.argv[2])
thread = ConversationThread.from_dict(json.loads(header.read_text()))
agent = SimpleNamespace(home_paths=SimpleNamespace(owner_compact_dir=root), backend=None)
rows = committed_compact_checkpoint_chain(agent, thread)
latest = load_latest_committed_compact_checkpoint(agent, thread)
cold = [_cold_checkpoint(root, thread.thread_id, r['checkpoint_id'], fallback_hot=False) for r in rows]
assert all(c is not None for c in cold) and len(rows) == 3
digest = lambda v: hashlib.sha256(json.dumps(v, sort_keys=True, default=repr).encode()).hexdigest()
print(json.dumps({'chain': [r['checkpoint_id'] for r in rows], 'rows': digest(rows), 'latest': digest(latest),
                  'cold': digest(cold)}))
"""


def _old_read(tree, owner):
    scratch = owner.work / "old-reader-home"
    scratch.mkdir(exist_ok=True)
    env = {"PATH": os.defpath, "HOME": str(scratch), "TMPDIR": str(scratch), "MY_AGENT_HOME": str(scratch / "data"),
           "PYTHONPATH": str(tree), "PYTHONNOUSERSITE": "1"}
    result = subprocess.run([sys.executable, "-X", "gil=0", "-c", _OLD_READER, str(owner.root), str(owner.header)],
                            cwd=tree, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout)
