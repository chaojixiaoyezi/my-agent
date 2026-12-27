"""Matrix tests for damaged legacy files across all 57 kept_file_families,
all 8 self-table stores (adopt_tables), and 4 known lead-fixing issues.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import (
    message_scan,
    store_wake_publication,
    usage_index,
)
from agent_py_agent.agent.conversation.guidance_pending_index import GuidancePendingIndex
from agent_py_agent.agent.conversation.models import (
    GuidanceEntry,
    ObservationEvent,
    ThreadModelUsageEvent,
    WakeSignal,
)
from agent_py_agent.agent.conversation.observation_index import ObservationIndex
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.conversation.store_layout import ConversationStorage
from agent_py_agent.agent.gateway_parts import history_ledger
from agent_py_agent.agent.memory_archive import tokens
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES, KeptFileFamily

_FIXED_SINGLE_FILE_FAMILIES = frozenset(
    name
    for name, fam in FAMILIES.items()
    if fam.wildcard_count == 0 and not fam.filename_suffix.startswith(".")
)

_WEIRD_PREFIX = "怪名 空格@#!(1)"


@pytest.fixture(autouse=True)
def _writable_process_and_cleanup():
    with kept_files.writable_process_scope(True):
        yield
    kept_files.close_connections()


def _family_dir(root: Path, family: KeptFileFamily, wildcards: tuple[str, ...] = ()) -> Path:
    parts: list[str] = []
    w_iter = iter(wildcards)
    for seg in family.relative_dir:
        parts.append(next(w_iter) if seg == "*" else seg)
    return root.joinpath(*parts)


def _wildcards_for(family: KeptFileFamily, tag: str) -> tuple[str, ...]:
    return tuple(f"{tag}_{idx}" for idx in range(family.wildcard_count))


def _filename_for(family: KeptFileFamily, stem: str) -> str:
    if family.filename_suffix.startswith("."):
        return f"{stem}{family.filename_suffix}"
    return family.filename_suffix


def _valid_payload(family: KeptFileFamily, idx: int) -> bytes:
    if family.filename_suffix == ".chunks.jsonl":
        row = {"seq": idx, "chunk": f"ok-{family.name}-{idx}"}
        return (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    if family.filename_suffix == ".transition":
        return json.dumps({"state": "ready", "seq": idx}, sort_keys=True).encode("utf-8")
    if family.name == "gateway_input_receipt":
        return json.dumps({"request_id": f"req-{idx}", "state": "consumed", "status": "delivered"}).encode("utf-8")
    if family.name in ("gateway_request_pending", "gateway_request_processing", "gateway_request_terminal"):
        return json.dumps(
            {
                "request_id": f"req-{idx}",
                "owner_key": "local:u1",
                "status": "pending",
                "created_at": 1700000000.0 + idx,
            },
            sort_keys=True,
        ).encode("utf-8")
    return json.dumps({"family": family.name, "idx": idx, "ok": True}, sort_keys=True).encode("utf-8")


def _other_family_path(root: Path, family: KeptFileFamily) -> Path:
    if family.scope == "user":
        other = FAMILIES["user_tool_manifest"] if family.name != "user_tool_manifest" else FAMILIES["user_token_ledger"]
    else:
        other = (
            FAMILIES["gateway_response"]
            if family.name != "gateway_response"
            else FAMILIES["gateway_channel_delivery_sent"]
        )
    target_dir = _family_dir(root, other, _wildcards_for(other, "probe"))
    return target_dir / _filename_for(other, "probe_writable")


def _make_root(tmp_path: Path, family: KeptFileFamily, suffix: str) -> Path:
    if family.scope == "user":
        root = tmp_path / "owners" / "local" / f"u_{family.name}_{suffix}"
    else:
        root = tmp_path / f"gw_{family.name}_{suffix}"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _place_file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _damaged_content_variants() -> list[tuple[str, bytes]]:
    return [
        ("empty", b""),
        ("half_json", b'{"id": "half", "truncated": '),
        ("non_json", b"\xff\xfe\x00not-json\x80"),
        ("wrong_type_list", b'["wrong", "type"]'),
        ("wrong_type_str_num", b'{"id": 123, "count": "not-a-number", "created_at": "bad"}'),
    ]


# ---------------------------------------------------------------------------
# Part 1: All 57 FAMILIES programmatic damaged-file matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("family_name", list(FAMILIES))
def test_kept_family_damaged_matrix(
    family_name: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    family = FAMILIES[family_name]
    is_root_user = hasattr(os, "geteuid") and os.geteuid() == 0
    outside_target = tmp_path / f"outside_target_{family_name}.txt"
    outside_bytes = f"EXTERNAL_SECRET_{family_name}".encode()
    outside_target.write_bytes(outside_bytes)

    chmod_restore: list[Path] = []
    caplog.set_level(logging.WARNING)

    try:
        if family_name in _FIXED_SINGLE_FILE_FAMILIES:
            # Non-wildcard fixed-filename families can only hold 1 matching filename per owner dir.
            # Test 3 valid files across 3 owner roots, plus each damaged variant in its own root.
            valid_entries: list[tuple[Path, Path, bytes]] = []
            for idx in range(1, 4):
                r = _make_root(tmp_path, family, f"ok{idx}")
                p = _place_file(_family_dir(r, family) / family.filename_suffix, _valid_payload(family, idx))
                # Also place a non-matching weird-name sibling in the same folder.
                weird_sib = _place_file(_family_dir(r, family) / f"{_WEIRD_PREFIX}.txt", b"weird-sibling")
                valid_entries.append((r, p, p.read_bytes()))
                kept_files.switch_family(r, family)
                assert not p.exists()
                assert kept_files.read(p) == valid_entries[-1][2]
                assert weird_sib.exists()

            # Test each damaged content variant in its own isolated root.
            for tag, raw in _damaged_content_variants():
                r = _make_root(tmp_path, family, f"bad_{tag}")
                p = _place_file(_family_dir(r, family) / family.filename_suffix, raw)
                kept_files.switch_family(r, family)
                if p.exists():
                    assert not kept_files.exists(p)
                else:
                    assert kept_files.read(p) == raw

            # External symlink occupying the fixed filename.
            r_sym = _make_root(tmp_path, family, "bad_sym")
            sym_path = _family_dir(r_sym, family) / family.filename_suffix
            sym_path.parent.mkdir(parents=True, exist_ok=True)
            sym_path.symlink_to(outside_target)
            kept_files.switch_family(r_sym, family)
            assert sym_path.is_symlink()
            assert not kept_files.exists(sym_path)
            assert outside_target.exists() and outside_target.read_bytes() == outside_bytes

            # Directory occupying the fixed filename.
            r_dir = _make_root(tmp_path, family, "bad_dir")
            dir_path = _family_dir(r_dir, family) / family.filename_suffix
            dir_path.mkdir(parents=True, exist_ok=True)
            kept_files.switch_family(r_dir, family)
            assert dir_path.is_dir()
            assert not kept_files.exists(dir_path)

            # Unreadable file (chmod 0o000) when not running as root.
            if not is_root_user:
                r_perm = _make_root(tmp_path, family, "bad_perm")
                perm_path = _place_file(_family_dir(r_perm, family) / family.filename_suffix, b'{"perm": true}')
                os.chmod(perm_path, 0o000)
                chmod_restore.append(perm_path)
                caplog.clear()
                kept_files.switch_family(r_perm, family)
                assert perm_path.exists()
                assert not kept_files.exists(perm_path)
                assert "OLDER_SOURCE_HELD" in caplog.text

            # Other family in same scope remains writable; restart keeps valid rows intact.
            primary_root, primary_path, primary_bytes = valid_entries[0]
            probe = _other_family_path(primary_root, family)
            kept_files.write(probe, b'{"probe": "ok"}')
            assert kept_files.read(probe) == b'{"probe": "ok"}'

            kept_files.close_connections(primary_root, scope=family.scope)
            assert kept_files.read(primary_path) == primary_bytes
            kept_files.close_connections(r_sym, scope=family.scope)
            assert sym_path.is_symlink() and not kept_files.exists(sym_path)
            assert outside_target.read_bytes() == outside_bytes
            return

        # Standard path: all 3 valid files + all 8 damaged variants in the SAME root.
        root = _make_root(tmp_path, family, "matrix")
        is_fixed_wildcard = not family.filename_suffix.startswith(".")

        valid_files: list[tuple[Path, bytes]] = []
        for idx in range(1, 4):
            w = _wildcards_for(family, f"ok{idx}") if is_fixed_wildcard else _wildcards_for(family, "shared")
            p = _family_dir(root, family, w) / _filename_for(family, f"valid_{idx}")
            data = _valid_payload(family, idx)
            _place_file(p, data)
            valid_files.append((p, data))

        damaged_content_files: list[tuple[str, Path, bytes]] = []
        for tag, raw in _damaged_content_variants():
            w = _wildcards_for(family, f"bad_{tag}") if is_fixed_wildcard else _wildcards_for(family, "shared")
            p = _family_dir(root, family, w) / _filename_for(family, f"bad_{tag}")
            _place_file(p, raw)
            damaged_content_files.append((tag, p, raw))

        # Weird-character filename (or weird-character wildcard dir for fixed-name wildcard families).
        if is_fixed_wildcard:
            w_weird = tuple(f"{_WEIRD_PREFIX}_{i}" for i in range(family.wildcard_count))
            weird_path = _family_dir(root, family, w_weird) / family.filename_suffix
        else:
            w_weird = _wildcards_for(family, "shared")
            weird_path = _family_dir(root, family, w_weird) / _filename_for(family, _WEIRD_PREFIX)
        weird_bytes = _valid_payload(family, 99)
        _place_file(weird_path, weird_bytes)

        # External symlink.
        w_sym = _wildcards_for(family, "bad_sym") if is_fixed_wildcard else _wildcards_for(family, "shared")
        sym_path = _family_dir(root, family, w_sym) / _filename_for(family, "bad_symlink")
        sym_path.parent.mkdir(parents=True, exist_ok=True)
        sym_path.symlink_to(outside_target)

        # Directory occupying a matching filename.
        w_dir = _wildcards_for(family, "bad_dir") if is_fixed_wildcard else _wildcards_for(family, "shared")
        dir_path = _family_dir(root, family, w_dir) / _filename_for(family, "bad_dir_occupy")
        dir_path.mkdir(parents=True, exist_ok=True)

        # Unreadable file (chmod 0o000) when not running as root.
        perm_path: Path | None = None
        if not is_root_user:
            w_perm = _wildcards_for(family, "bad_perm") if is_fixed_wildcard else _wildcards_for(family, "shared")
            perm_path = _family_dir(root, family, w_perm) / _filename_for(family, "bad_unreadable")
            _place_file(perm_path, b'{"unreadable": true}')
            os.chmod(perm_path, 0o000)
            chmod_restore.append(perm_path)

        # Trigger first adoption.
        caplog.clear()
        kept_files.switch_family(root, family)

        # 1. All 3 valid files are in DB byte-for-byte and retired from disk.
        for vp, vbytes in valid_files:
            assert kept_files.read(vp) == vbytes, f"{family_name}: valid file mismatch for {vp.name}"
            assert not vp.exists(), f"{family_name}: valid legacy file not retired: {vp}"

        # 2. Weird-character filename was handled cleanly (imported byte-for-byte without error).
        assert kept_files.read(weird_path) == weird_bytes
        assert not weird_path.exists()

        # 3. Symlink not imported, symlink still on disk, external target untouched.
        assert sym_path.is_symlink()
        assert not kept_files.exists(sym_path)
        assert outside_target.exists() and outside_target.read_bytes() == outside_bytes

        # 4. Directory occupying matching filename not imported and still on disk.
        assert dir_path.is_dir()
        assert not kept_files.exists(dir_path)

        # 5. Unreadable file held on disk with OLDER_SOURCE_HELD log.
        if perm_path is not None:
            assert perm_path.exists()
            assert not kept_files.exists(perm_path)
            assert "OLDER_SOURCE_HELD" in caplog.text

        # 6. Damaged-content variants: zero data loss (either held on disk with log OR preserved byte-for-byte in DB).
        for _tag, bp, braw in damaged_content_files:
            if bp.exists():
                assert not kept_files.exists(bp)
            else:
                assert kept_files.read(bp) == braw

        # 7. Another family in the same scope can still write & read.
        probe = _other_family_path(root, family)
        kept_files.write(probe, b'{"probe": "ok"}')
        assert kept_files.read(probe) == b'{"probe": "ok"}'

        # 8. Simulate restart (close connections & clear checked caches) and re-verify.
        kept_files.close_connections(root, scope=family.scope)
        for vp, vbytes in valid_files:
            assert kept_files.read(vp) == vbytes
        assert kept_files.read(weird_path) == weird_bytes
        assert sym_path.is_symlink() and not kept_files.exists(sym_path)
        assert dir_path.is_dir() and not kept_files.exists(dir_path)
        assert outside_target.exists() and outside_target.read_bytes() == outside_bytes
        if perm_path is not None:
            assert perm_path.exists() and not kept_files.exists(perm_path)
    finally:
        for p in chmod_restore:
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Part 2: All 8 self-table stores (adopt_tables) with damaged + healthy siblings
# ---------------------------------------------------------------------------


def _make_owner(tmp_path: Path, name: str) -> Path:
    owner = tmp_path / "owners" / "local" / name
    owner.mkdir(parents=True, exist_ok=True)
    return owner


def _session_json_reader(path: Path) -> tuple[dict, str | None]:
    raw = kept_files.read(path) if kept_files.active_ref(path) is not None else path.read_bytes()
    return json.loads(raw.decode("utf-8")), None


def test_self_table_01_session_list_index(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    owner = _make_owner(tmp_path, "st_session_list")
    root = owner / "conversations" / "session_tasks"
    root.mkdir(parents=True, exist_ok=True)
    now = 1700000100.0
    for idx in (1, 2):
        (root / f"st_{idx}.json").write_text(
            json.dumps(
                {
                    "task_id": f"st_{idx}",
                    "thread_id": f"th_{idx}",
                    "status": "running",
                    "created_at": now + idx,
                    "updated_at": now + idx,
                }
            ),
            encoding="utf-8",
        )
    corrupt_db = owner / "conversations" / ".session_tasks-session_task-list.sqlite3"
    corrupt_db.write_bytes(b"NOT A SQLITE DATABASE HEADER")

    caplog.set_level(logging.WARNING)
    idx_obj = SessionListIndex(root, kind="session_task", reader=_session_json_reader)
    page = idx_obj.page(limit=10)
    ids = {item["task_id"] for item in page["items"]}
    assert ids == {"st_1", "st_2"}
    assert "SESSION_TASK_LIST_OLDER_INDEX_SKIPPED" in caplog.text or "OLDER_SOURCE_HELD" in caplog.text

    kept_files.close_connections(owner, scope="user")
    page_after = SessionListIndex(root, kind="session_task", reader=_session_json_reader).page(limit=10)
    assert {item["task_id"] for item in page_after["items"]} == {"st_1", "st_2"}


def _create_legacy_dedupe_db(path: Path, slot: object, key: bytes, digest: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE dedupe_head (id INTEGER PRIMARY KEY, slot INTEGER, source TEXT)")
        conn.execute(
            "CREATE TABLE dedupe_rows (slot INTEGER, key BLOB, start INTEGER, size INTEGER, digest BLOB)"
        )
        conn.execute("INSERT INTO dedupe_head(id, slot, source) VALUES (1, ?, ?)", (slot, "legacy"))
        conn.execute(
            "INSERT INTO dedupe_rows(slot, key, start, size, digest) VALUES (?, ?, ?, ?, ?)",
            (slot, key, 0, 16, digest),
        )


def test_self_table_02_message_dedupe(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    owner = _make_owner(tmp_path, "st_msg_dedupe")
    msg_dir = owner / "conversations" / "messages"
    ok1 = msg_dir / ".th_ok1.jsonl.dedupe.sqlite3"
    ok2 = msg_dir / ".th_ok2.jsonl.dedupe.sqlite3"
    bad = msg_dir / ".th_bad.jsonl.dedupe.sqlite3"
    _create_legacy_dedupe_db(ok1, 1, b"k1", b"d1")
    _create_legacy_dedupe_db(ok2, 1, b"k2", b"d2")
    bad.write_bytes(b"corrupt-sqlite-bytes")

    caplog.set_level(logging.WARNING)
    assert message_scan.ensure_owner_message_dedupe(owner, None) is True

    expected = {"conversations/messages/th_ok1.jsonl", "conversations/messages/th_ok2.jsonl"}
    with kept_files.read_connection(owner, scope="user") as conn:
        states = {
            r[0]
            for r in conn.execute("SELECT transcript_key FROM message_dedupe_state").fetchall()
        }
    assert expected <= states
    assert "conversations/messages/th_bad.jsonl" not in states
    assert not ok1.exists() and not ok2.exists()
    assert "TRANSCRIPT_LEGACY_DEDUPE_SKIPPED" in caplog.text or "OLDER_SOURCE_HELD" in caplog.text

    kept_files.close_connections(owner, scope="user")
    assert message_scan.ensure_owner_message_dedupe(owner, None) is True
    with kept_files.read_connection(owner, scope="user") as conn:
        states_after = {
            r[0]
            for r in conn.execute("SELECT transcript_key FROM message_dedupe_state").fetchall()
        }
    assert expected <= states_after
    assert "conversations/messages/th_bad.jsonl" not in states_after


def test_self_table_03_usage_ledger(tmp_path: Path) -> None:
    owner = _make_owner(tmp_path, "st_usage")
    usage_dir = owner / "conversations" / "model_usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2):
        ev = ThreadModelUsageEvent(
            event_id=f"ev_{idx}",
            thread_id=f"th_ok_{idx}",
            request_id=f"req_{idx}",
            run_id=f"run_{idx}",
            task_id=f"task_{idx}",
            source="main",
            model_calls={
                "schema": "model_call_summary.v1",
                "total_calls": 1,
                "input_tokens": 10 * idx,
                "output_tokens": 5 * idx,
            },
            created_at=1700000200.0 + idx,
        )
        (usage_dir / f"th_ok_{idx}.jsonl").write_bytes(usage_index.serialize_usage_event_line(ev))

    # Corrupt archive manifest for a bad stem + corrupt legacy owner usage DB.
    bad_arch = usage_dir / "archive" / "th_bad"
    bad_arch.mkdir(parents=True, exist_ok=True)
    bad_manifest = bad_arch / "manifest.json"
    bad_manifest.write_bytes(b"{broken-manifest")
    bad_old_db = usage_dir / ".owner-usage-index.sqlite3"
    bad_old_db.write_bytes(b"not-a-sqlite-db")

    scope_fn = lambda _d: ("default",)  # noqa: E731
    identity_fn = lambda ev: {"event_id": ev.event_id, "thread_id": ev.thread_id}  # noqa: E731

    res = usage_index.switch_usage_space(
        owner,
        "conversations/model_usage",
        usage_dir,
        scope_fn=scope_fn,
        identity_fn=identity_fn,
    )
    assert res["imported"] == 2
    assert not (usage_dir / "th_ok_1.jsonl").exists()
    assert not (usage_dir / "th_ok_2.jsonl").exists()
    assert bad_manifest.exists()
    assert bad_old_db.exists()

    with kept_files.read_connection(owner, scope="user") as conn:
        tids = {
            r[0]
            for r in conn.execute("SELECT DISTINCT thread_id FROM model_usage_events").fetchall()
        }
        issues = {
            (r[0], r[1])
            for r in conn.execute("SELECT stem, reason FROM model_usage_source_issues").fetchall()
        }
    assert tids == {"th_ok_1", "th_ok_2"}
    assert any(stem == "th_bad" for stem, _ in issues)
    assert any(stem == "" for stem, _ in issues)

    kept_files.close_connections(owner, scope="user")
    usage_index.switch_usage_space(
        owner,
        "conversations/model_usage",
        usage_dir,
        scope_fn=scope_fn,
        identity_fn=identity_fn,
    )
    assert bad_manifest.exists() and bad_old_db.exists()
    with kept_files.read_connection(owner, scope="user") as conn:
        tids_after = {
            r[0]
            for r in conn.execute("SELECT DISTINCT thread_id FROM model_usage_events").fetchall()
        }
    assert tids_after == {"th_ok_1", "th_ok_2"}


def test_self_table_04_wake_locator(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    owner = _make_owner(tmp_path, "st_wake")
    storage = ConversationStorage(owner / "conversations", initialize=False)
    urgent_dir = storage.wake_queue_dir / "urgent"
    normal_dir = storage.wake_queue_dir / "normal"
    urgent_dir.mkdir(parents=True, exist_ok=True)
    normal_dir.mkdir(parents=True, exist_ok=True)

    for idx in (1, 2):
        sig = WakeSignal(
            wake_signal_id=f"wake_ok_{idx}",
            thread_id=f"th_{idx}",
            reason="session_task",
            urgency="urgent",
            status="pending",
            created_at=1700000300.0 + idx,
            metadata={"session_task_id": f"task_{idx}"},
        )
        (urgent_dir / f"{sig.wake_signal_id}.json").write_text(
            json.dumps(sig.to_dict()), encoding="utf-8"
        )
    # Corrupt wake signal + corrupt legacy wake locator SQLite DB.
    (normal_dir / "wake_bad.json").write_bytes(b"{truncated")
    storage.wake_task_index_path.write_bytes(b"not-a-sqlite-db")

    caplog.set_level(logging.WARNING)
    store_wake_publication.initialize_task_responsibility_index(storage)

    with kept_files.read_connection(owner, scope="user") as conn:
        indexed = {
            r[0]
            for r in conn.execute("SELECT wake_id FROM wake_locators").fetchall()
        }
        cov = conn.execute(
            "SELECT value FROM wake_meta WHERE key='coverage'"
        ).fetchone()
    assert indexed == {"wake_ok_1", "wake_ok_2"}
    assert cov is not None and cov[0] == "unknown"
    assert storage.wake_task_index_path.exists()
    assert caplog.records

    kept_files.close_connections(owner, scope="user")
    store_wake_publication.initialize_task_responsibility_index(storage)
    assert storage.wake_task_index_path.exists()
    with kept_files.read_connection(owner, scope="user") as conn:
        indexed_after = {
            r[0]
            for r in conn.execute("SELECT wake_id FROM wake_locators").fetchall()
        }
    assert indexed_after == {"wake_ok_1", "wake_ok_2"}


def _create_legacy_gateway_history_db(path: Path, req_id: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE coverage(thread TEXT PRIMARY KEY, identity TEXT, cursor INTEGER, stamp TEXT)"
        )
        conn.execute(
            "CREATE TABLE coverage_revision(thread TEXT PRIMARY KEY, revision TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE facts("
            "thread TEXT, request TEXT, role TEXT, part TEXT, attempt TEXT, reason TEXT, channel_message TEXT, "
            "PRIMARY KEY(thread,request,role,part,attempt,reason,channel_message))"
        )
        conn.execute(
            "CREATE TABLE repairs("
            "id INTEGER PRIMARY KEY, source TEXT UNIQUE, thread TEXT NOT NULL, request TEXT NOT NULL, "
            "final INTEGER NOT NULL, queued INTEGER NOT NULL, payload TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO coverage(thread, identity, cursor, stamp) VALUES ('th1', 'id1', 10, 's1')"
        )
        conn.execute("INSERT INTO coverage_revision(thread, revision) VALUES ('th1', 'rev1')")
        conn.execute(
            "INSERT INTO facts(thread, request, role, part, attempt, reason, channel_message) "
            "VALUES ('th1', ?, 'assistant', 'final', 'a1', 'done', 'm1')",
            (req_id,),
        )


def test_self_table_05_gateway_history(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    owner = _make_owner(tmp_path, "st_gw_hist")
    ok_main = owner / "conversations" / ".gateway-history.sqlite3"
    ok_ws = owner / "workspace" / "runtime" / "workspaces" / "ws1" / "conversations" / ".gateway-history.sqlite3"
    bad_ws = owner / "workspace" / "runtime" / "workspaces" / "ws_bad" / "conversations" / ".gateway-history.sqlite3"
    _create_legacy_gateway_history_db(ok_main, "req_main_1")
    _create_legacy_gateway_history_db(ok_ws, "req_ws_1")
    bad_ws.parent.mkdir(parents=True, exist_ok=True)
    bad_ws.write_bytes(b"corrupt-gateway-history-db")

    caplog.set_level(logging.WARNING)
    assert history_ledger.ensure_owner_gateway_history(owner) is True

    with kept_files.read_connection(owner, scope="user") as conn:
        req_ids = {
            r[0]
            for r in conn.execute("SELECT request FROM gateway_history_facts").fetchall()
        }
    assert req_ids == {"req_main_1", "req_ws_1"}
    assert not ok_main.exists() and not ok_ws.exists()
    assert bad_ws.exists()
    assert "OLDER_SOURCE_HELD" in caplog.text

    kept_files.close_connections(owner, scope="user")
    assert history_ledger.ensure_owner_gateway_history(owner) is True
    assert bad_ws.exists()
    with kept_files.read_connection(owner, scope="user") as conn:
        req_ids_after = {
            r[0]
            for r in conn.execute("SELECT request FROM gateway_history_facts").fetchall()
        }
    assert req_ids_after == {"req_main_1", "req_ws_1"}


def _create_legacy_token_db(path: Path, turn_id: str, total: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE token_summary ("
            "turn_count INTEGER NOT NULL, cumulative_tokens TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE token_turns ("
            "ordinal INTEGER PRIMARY KEY, turn_id TEXT NOT NULL, "
            "turn_total TEXT NOT NULL, payload TEXT NOT NULL)"
        )
        conn.execute("CREATE INDEX token_turn_by_id ON token_turns (turn_id, ordinal)")
        conn.execute(
            "INSERT INTO token_summary(turn_count, cumulative_tokens, created_at) "
            "VALUES (1, ?, '2026-01-01T00:00:00Z')",
            (str(total),),
        )
        payload = json.dumps(
            {
                "turn_id": turn_id,
                "created_at": "2026-01-01T00:00:00Z",
                "input_tokens": total,
                "output_tokens": 0,
                "tool_tokens": 0,
                "turn_total": total,
            }
        )
        conn.execute(
            "INSERT INTO token_turns(ordinal, turn_id, turn_total, payload) VALUES (1, ?, ?, ?)",
            (turn_id, str(total), payload),
        )
        conn.execute("PRAGMA user_version=1")


def test_self_table_06_tokens(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    owner = _make_owner(tmp_path, "st_tokens")
    tok_dir = owner / "memory_archive" / "tokens"
    ok1 = tok_dir / "sess_ok_1.sqlite3"
    ok2 = tok_dir / "sess_ok_2.sqlite3"
    bad = tok_dir / "sess_bad.sqlite3"
    _create_legacy_token_db(ok1, "turn_1", 100)
    _create_legacy_token_db(ok2, "turn_2", 200)
    bad.write_bytes(b"corrupt-token-sqlite")

    caplog.set_level(logging.WARNING)
    tokens._ensure_token_turns_active(owner, "memory_archive/tokens", tok_dir)

    with kept_files.read_connection(owner, scope="user") as conn:
        sids = {r[0] for r in conn.execute("SELECT session_id FROM tok_summary").fetchall()}
    assert sids == {"sess_ok_1", "sess_ok_2"}
    assert not ok1.exists() and not ok2.exists()
    assert bad.exists()
    assert "OLDER_SOURCE_HELD" in caplog.text

    kept_files.close_connections(owner, scope="user")
    tokens._ensure_token_turns_active(owner, "memory_archive/tokens", tok_dir)
    assert bad.exists()
    with kept_files.read_connection(owner, scope="user") as conn:
        sids_after = {r[0] for r in conn.execute("SELECT session_id FROM tok_summary").fetchall()}
    assert sids_after == {"sess_ok_1", "sess_ok_2"}


def test_self_table_07_observation_index(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    owner = _make_owner(tmp_path, "st_obs")
    storage = ConversationStorage(owner / "conversations")
    obs_dir = storage.observations_dir
    obs_dir.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2):
        ev = ObservationEvent(
            observation_id=f"obs_ok_{idx}",
            thread_id=f"th_ok_{idx}",
            event_type="test_event",
            summary=f"ok {idx}",
            observed_at=1700000600.0 + idx,
        )
        (obs_dir / f"th_ok_{idx}.jsonl").write_text(
            json.dumps(ev.to_dict()) + "\n", encoding="utf-8"
        )
    # Bad archived thread: directory occupying manifest.json causes _unfinished_legacy_segments to hold it with OLDER_SOURCE_HELD.
    bad_arch_dir = obs_dir / "archive" / "th_bad"
    bad_manifest = bad_arch_dir / "manifest.json"
    bad_manifest.mkdir(parents=True, exist_ok=True)
    bad_hot = obs_dir / "th_bad.jsonl"
    bad_hot.write_text('{"observation_id": "obs_bad"}\n', encoding="utf-8")

    caplog.set_level(logging.WARNING)
    res = ObservationIndex(storage).switch_obs_to_runtime_db()
    assert res["imported"] == 2
    assert not (obs_dir / "th_ok_1.jsonl").exists()
    assert not (obs_dir / "th_ok_2.jsonl").exists()
    assert bad_hot.exists() and bad_manifest.exists()
    assert "OLDER_SOURCE_HELD" in caplog.text

    with kept_files.read_connection(owner, scope="user") as conn:
        obs_ids = {
            r[0]
            for r in conn.execute("SELECT observation_id FROM conversation_observations").fetchall()
        }
    assert obs_ids == {"obs_ok_1", "obs_ok_2"}

    kept_files.close_connections(owner, scope="user")
    ObservationIndex(storage).switch_obs_to_runtime_db()
    assert bad_hot.exists() and bad_manifest.exists()
    with kept_files.read_connection(owner, scope="user") as conn:
        obs_ids_after = {
            r[0]
            for r in conn.execute("SELECT observation_id FROM conversation_observations").fetchall()
        }
    assert obs_ids_after == {"obs_ok_1", "obs_ok_2"}


def test_self_table_08_guidance_pending_index(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    owner = _make_owner(tmp_path, "st_guidance")
    storage = ConversationStorage(owner / "conversations")
    storage.guidance_dir.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2):
        entry = GuidanceEntry(
            guidance_id=f"g_ok_{idx}",
            target_type="thread",
            target_id=f"th_ok_{idx}",
            message=f"hello {idx}",
            created_at=1700000700.0 + idx,
        )
        qpath = storage.guidance_path("thread", f"th_ok_{idx}")
        qpath.write_text(json.dumps(entry.to_dict()) + "\n", encoding="utf-8")
    # Corrupt guidance_reply_obligations.sqlite3.
    bad_replies = storage.guidance_reply_obligations_path
    bad_replies.write_bytes(b"corrupt-replies-sqlite")

    caplog.set_level(logging.WARNING)
    idx_obj = GuidancePendingIndex(storage, ledger=None)
    res = idx_obj.switch_to_runtime_db()
    assert res["imported"] == 2
    assert not storage.guidance_path("thread", "th_ok_1").exists()
    assert not storage.guidance_path("thread", "th_ok_2").exists()
    assert bad_replies.exists()
    assert "OLDER_SOURCE_HELD" in caplog.text

    with kept_files.read_connection(owner, scope="user") as conn:
        gids = {
            r[0]
            for r in conn.execute("SELECT guidance_id FROM conversation_guidance_entries").fetchall()
        }
    assert gids == {"g_ok_1", "g_ok_2"}

    kept_files.close_connections(owner, scope="user")
    GuidancePendingIndex(storage, ledger=None).switch_to_runtime_db()
    assert bad_replies.exists()
    with kept_files.read_connection(owner, scope="user") as conn:
        gids_after = {
            r[0]
            for r in conn.execute("SELECT guidance_id FROM conversation_guidance_entries").fetchall()
        }
    assert gids_after == {"g_ok_1", "g_ok_2"}


# ---------------------------------------------------------------------------
# Part 3: a damaged small index, a failed removal and a database that appears later
# ---------------------------------------------------------------------------


# 列表小库坏了：会话记录照样进库，列表从记录重建，一条不少。
def test_a_damaged_list_index_is_rebuilt_from_the_records(tmp_path: Path) -> None:
    owner = _make_owner(tmp_path, "known_1")
    root = owner / "conversations" / "session_tasks"
    root.mkdir(parents=True, exist_ok=True)
    rec = root / "st_1.json"
    rec.write_text(
        json.dumps(
            {
                "task_id": "st_1",
                "thread_id": "th_1",
                "status": "running",
                "created_at": 1700001000.0,
                "updated_at": 1700001000.0,
            }
        ),
        encoding="utf-8",
    )
    corrupt_list_db = owner / "conversations" / ".session_tasks-session_task-list.sqlite3"
    corrupt_list_db.write_bytes(b"corrupt-list-sqlite")

    page = SessionListIndex(root, kind="session_task", reader=_session_json_reader).page(limit=10)
    assert "st_1" in json.dumps(page, default=str)
    assert json.loads(kept_files.read(rec))["task_id"] == "st_1"


# 去重索引只是聊天原文的索引：值认不得的那一份丢掉，用到时从原文重建；别的聊天照常接。
def test_a_dedupe_index_with_a_wrong_type_does_not_block_its_neighbours(tmp_path: Path) -> None:
    owner = _make_owner(tmp_path, "known_2")
    msg_dir = owner / "conversations" / "messages"
    bad_type = msg_dir / ".a_bad_type.jsonl.dedupe.sqlite3"
    ok_sibling = msg_dir / ".z_ok_sibling.jsonl.dedupe.sqlite3"
    _create_legacy_dedupe_db(bad_type, "not_an_int", b"kb", b"db")
    _create_legacy_dedupe_db(ok_sibling, 1, b"ko", b"do")

    message_scan.ensure_owner_message_dedupe(owner, None)

    with kept_files.read_connection(owner, scope="user") as conn:
        states = {
            r[0]
            for r in conn.execute("SELECT transcript_key FROM message_dedupe_state").fetchall()
        }
    assert "conversations/messages/z_ok_sibling.jsonl" in states
    assert "conversations/messages/a_bad_type.jsonl" not in states


def test_the_background_remover_survives_an_io_error() -> None:
    remover = kept_files._OlderRemover()
    ran_second = threading.Event()

    def failing_io_job() -> None:
        raise OSError(errno.EIO, "simulated io error")

    remover.later(failing_io_job)
    time.sleep(0.1)
    remover.later(ran_second.set)
    assert ran_second.wait(timeout=1.5), "_OlderRemover worker thread died after OSError(EIO)"


def test_a_database_that_appears_later_is_not_removed(tmp_path: Path) -> None:
    db_path = tmp_path / "later_created.sqlite3"
    older = kept_files.OlderFiles()
    older.drop_database(db_path)
    assert not db_path.exists()

    # A brand-new database appears at that path after drop_database was registered.
    db_path.write_bytes(b"newly-created-db")
    older.retire()
    assert db_path.exists()
