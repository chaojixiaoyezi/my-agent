"""同一会话回收前核对仍待处理的责任；任何读不到的依据都不是结清证明。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..conversation.session_task_retention import _task_keep_reason
from ..conversation.session_tasks import has_open_obligation, session_task_pages
from ..conversation.usage_index import family_name_for_space, resolve_usage_space
from ..user_space import kept_files
from .retention_scan_budget import RETENTION_SCAN_SLICE_BYTES, RETENTION_SCAN_SLICE_ENTRIES


@dataclass(frozen=True)
class ConversationRowFamily:
    scope_column: str
    identity_column: str
    ownership: str


# Ownership inventory, not a list of DELETE targets: neither references nor shared receipts imply ownership.
CONVERSATION_TABLES = {
    "model_usage_events": ConversationRowFamily("space", "thread_id", "exact usage directory and thread"),
    "model_usage_totals": ConversationRowFamily("space", "thread_id", "running sums of the same thread's events"),
    "model_usage_legacy_retirements": ConversationRowFamily("space", "thread_id", "same usage directory and thread"),
    "conversation_guidance_entries": ConversationRowFamily("conv_scope", "target_id", "only target_type='thread'"),
    "conversation_guidance_delivered": ConversationRowFamily("conv_scope", "guidance_id", "join the exact guidance entry"),
    "conversation_guidance_errors": ConversationRowFamily("conv_scope", "queue_name", "only a proven private thread queue"),
    "conversation_guidance_replies": ConversationRowFamily("conv_scope", "thread_id", "uncommitted delivery remains open"),
    "conversation_observations": ConversationRowFamily("conv_scope", "thread_id", "unhandled observations remain open"),
    "conversation_observation_acks": ConversationRowFamily("conv_scope", "observation_id", "join only an unambiguous event"),
    "message_dedupe": ConversationRowFamily("transcript_key", "transcript_key", "whole owner-relative transcript path"),
    "message_dedupe_state": ConversationRowFamily("transcript_key", "transcript_key", "same transcript; rotation may be open"),
    "message_dedupe_rotations": ConversationRowFamily("transcript_key", "transcript_key", "same transcript and its rotation chain"),
    "gateway_history_repairs": ConversationRowFamily("conv_scope", "thread", "pending delivery is not expendable"),
    "gateway_history_coverage": ConversationRowFamily("conv_scope", "thread", "exact conversation history coverage"),
    "gateway_history_coverage_revision": ConversationRowFamily("conv_scope", "thread", "exact conversation history revision"),
    "gateway_history_facts": ConversationRowFamily("conv_scope", "thread", "exact conversation history facts"),
    "threadlist_entries": ConversationRowFamily("conv_scope", "path", "exact authority filename, not the task list"),
    "kept_files": ConversationRowFamily("family", "key", "original writer and content; no filename-prefix ownership"),
}

NON_CONVERSATION_TABLES = {
    "tasks": "task authority; a conversation reference is not its lifetime",
    "thread_stop_fences": "stop acknowledgement belongs to an execution attempt",
    "wake_queue": "scheduler work, including other outstanding task and run obligations",
    "llm_call_records": "owner-wide call accounting with separate retention",
    "wake_locators": "locator for a task's wake and its receipt",
    "wake_root_locators": "owner-level wake locator; a thread id is not a delivery receipt",
}


@dataclass(frozen=True)
class ConversationHold:
    code: str
    detail: str = ""


def open_session_task_parties(store):
    """每个会话根的一次完整分页；终态但回报或学习仍欠账的任务也保护两端。"""
    parties = set()
    for tasks in session_task_pages(store.session_tasks, read_only=True):
        for task in tasks:
            if has_open_obligation(task.to_dict()) or _task_keep_reason(store.storage, task):
                parties.update((task.sender_thread_id, task.target_thread_id))
    return parties


def conversation_hold(store, thread, session_parties):
    from ..gateway_parts.request_context import _ledger_read_state

    if thread.pending_host_notices:
        return ConversationHold("pending_host_notice")
    source = "observation"
    tid = thread.thread_id
    try:
        checks = (
            ("observation", lambda: store.observations.unhandled_requiring_main_report(tid, limit=1)),
            ("guidance", lambda: store.guidance.pending_report("thread", tid, limit=1)),
            ("wake", lambda: store.wakes.pending_report(limit=1, thread_id=tid)),
        )
        for source, read in checks:
            pending, errors = read()
            if errors:
                return ConversationHold(source + "_unreadable", f"{len(errors)} load errors")
            if pending:
                return ConversationHold("pending_" + source)
        source = "history_repair"
        pending, _ = _ledger_read_state(store.storage.root / ".gateway-history.sqlite3", tid, retry=False)
        if pending:
            return ConversationHold("pending_history_repair")
        source = "session_task"
        if tid in session_parties():
            return ConversationHold("pending_session_task")
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError) as exc:  # keep: 未能核实的责任记录按来源、异常种类计数，不能据此回收会话。
        return ConversationHold(source + "_unreadable", type(exc).__name__)
    return None

def _usage_witness(conn, space, tid):
    """A short, complete ordered view, including exact original bytes, not just counts/tail offsets."""
    if not kept_files._query_family_enabled_in_db(conn, family_name_for_space(space), "user"):
        return {"state": "usage_authority_not_switched"}
    if conn.execute(
        "SELECT 1 FROM model_usage_legacy_retirements WHERE space=? AND thread_id=?", (space, tid),
    ).fetchone() is not None:
        return {"state": "legacy_retirement_receipt_unverified"}
    work = conn.execute(
        "SELECT byte_offset,event_id,scope_key,created_at,row_kind,length(raw_line),"
        "CASE WHEN length(raw_line)<=? THEN raw_line END FROM model_usage_events "
        "WHERE space=? AND thread_id=? ORDER BY byte_offset LIMIT ?",
        (RETENTION_SCAN_SLICE_BYTES, space, tid, RETENTION_SCAN_SLICE_ENTRIES + 1),
    )
    size = count = 0
    digest = hashlib.sha256()
    try:
        for offset, event_id, scope_key, created_at, kind, length, raw in work:
            count += 1
            size += length
            # Existing maintenance byte/entry budgets bound a single atomic purge. Larger sets need a durable cursor.
            if count > RETENTION_SCAN_SLICE_ENTRIES or size > RETENTION_SCAN_SLICE_BYTES:
                return {"state": "usage_requires_resumable_purge_receipt"}
            if kind != 0:
                return {"state": "usage_row_not_normal"}
            header = json.dumps([offset, event_id, scope_key, created_at, kind, length],
                                ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()
            digest.update(header + b"\n")
            digest.update(raw)
    finally:
        work.close()
    return {"state": "witnessed", "space": space, "thread_id": tid, "count": count, "sha256": digest.hexdigest()}


def usage_at_retirement(home, root, tid):
    """Freeze only an already authoritative personal-ledger view, without switching it or moving its rows."""
    resolved = resolve_usage_space(root / "model_usage")
    if resolved is None or resolved[0] != Path(home.owner_home_dir):
        return {"state": "conversation_row_scope_not_verified"}
    owner, space = resolved
    with kept_files.readonly_probe_scope(owner) as connection:
        conn = connection()
        if conn is None:
            return {"state": "usage_store_not_present"}
        return _usage_witness(conn, space, tid)


@dataclass(frozen=True)
class _PurgingUsage:
    retired: dict
    proof: dict
    thread: Path


def usage_purge_case(home, container, meta, thread):
    """Called with the original conversation locks and an eligible, intact container, before its removal."""
    from ..common.nofollow_fs import read_bytes_beneath
    from .retention_scan import (
        _retired_conversation_matches,
        _timestamp,
        file_fingerprint,
        valid_fingerprint,
    )
    from .retired_thread_journal import retired_thread_row

    owner = Path(home.owner_home_dir)
    proof = meta.get("usage_rows")
    if not isinstance(proof, dict):
        return ConversationHold("retirement_has_no_usage_row_witness")
    state = proof.get("state")
    if state != "witnessed":
        if state in ("usage_authority_not_switched", "legacy_retirement_receipt_unverified",
                     "usage_requires_resumable_purge_receipt", "usage_row_not_normal",
                     "conversation_row_scope_not_verified", "usage_store_not_present"):
            return ConversationHold(state)
        return ConversationHold("usage_witness_state_unrecognized")
    if not thread.is_relative_to(owner) or container.parent != Path(home.owner_trash_dir) / "retention/conversation":
        return ConversationHold("conversation_row_scope_not_verified")
    resolved = resolve_usage_space(thread.parent.parent / "model_usage")
    if (resolved != (owner, proof.get("space")) or proof.get("thread_id") != thread.stem
            or type(proof.get("count")) is not int or not valid_fingerprint(proof.get("sha256"))):
        return ConversationHold("conversation_row_witness_scope_mismatch")
    retired = retired_thread_row(home, thread_id=thread.stem, conversation_root=thread.parent.parent,
                                action_id=meta["action_id"], trash_container=container, retired_at=_timestamp(meta["moved_at"]))
    if not _retired_conversation_matches(owner, retired, container, meta) or "restore" in meta:
        return ConversationHold("active_or_changed_retirement")
    relative = Path("threads") / thread.name
    members = meta.get("members")
    if not isinstance(members, dict) or not valid_fingerprint(members.get(str(relative))):
        return ConversationHold("archived_thread_not_witnessed")
    raw = read_bytes_beneath(container, ("payload", "threads", thread.name))
    if raw is None or hashlib.sha256(raw).hexdigest() != members[str(relative)]:
        return ConversationHold("archived_thread_changed")
    archived = json.loads(raw)
    if not isinstance(archived, dict) or archived.get("thread_id") != thread.stem:
        return ConversationHold("archived_thread_identity_unverified")
    if file_fingerprint(thread) != "missing":
        return ConversationHold("thread_restored_or_unreadable")
    if not proof["count"]:
        return ConversationHold("no_usage_rows_witnessed")
    for peer in container.parent.iterdir():
        if peer == container:
            continue
        if peer.is_symlink():
            return ConversationHold("other_retirement_not_verified")
        if not peer.is_dir():
            continue
        raw = read_bytes_beneath(container.parent, (peer.name, "tombstone.json"))
        if raw is None:
            return ConversationHold("other_retirement_not_verified")
        peer_meta = json.loads(raw)
        if not isinstance(peer_meta, dict) or not isinstance(peer_meta.get("source_path"), str):
            return ConversationHold("other_retirement_not_verified")
        other = Path(peer_meta["source_path"])
        if (not other.is_absolute() or ".." in other.parts or other.suffix != ".json"
                or other.parent.name != "threads"):
            return ConversationHold("other_retirement_not_verified")
        if other.stem == thread.stem:
            other_space = resolve_usage_space(other.parent.parent / "model_usage")
            if other == thread or other_space == resolved or other_space is None or other_space[0] != owner:
                return ConversationHold("another_recoverable_thread_container")
    return _PurgingUsage(retired, proof, thread)


def finish_usage_purge(home, case):
    """After successful rmdir, retire only the exact byte-identical usage rows from that one witnessed thread."""
    from ..user_space.kept_file_families import resolve_kept_path
    from .retired_thread_journal import retired_thread_state

    if isinstance(case, ConversationHold):
        return 0, case
    owner = Path(home.owner_home_dir)
    ref = resolve_kept_path(case.thread)
    if ref is None or ref.root != owner:
        return 0, ConversationHold("conversation_row_scope_not_verified")
    if retired_thread_state(home, case.retired) != "purged":
        return 0, ConversationHold("thread_not_proven_permanently_purged")
    if kept_files.open_transaction(kept_files.db_path_for_root(owner, "user")) is not None:
        return 0, ConversationHold("outer_usage_transaction_not_committed")
    space, tid = case.proof["space"], case.retired["thread_id"]
    with kept_files.transaction(owner, scope="user", durable=True, wait_ms=0) as conn:
        if conn.execute("SELECT 1 FROM kept_files WHERE family=? AND key=?", (ref.family.name, ref.key)).fetchone():
            return 0, ConversationHold("thread_restored")
        if _usage_witness(conn, space, tid) != case.proof:
            return 0, ConversationHold("usage_rows_changed_since_retirement")
        removed = conn.execute(
            "DELETE FROM model_usage_events WHERE space=? AND thread_id=?", (space, tid),
        ).rowcount
        if removed != case.proof["count"]:
            raise ValueError("retired usage row count differs from its witnessed count")
        kept_files._bump_family_changes_in_tx(conn, family_name_for_space(space))
    # Other tables may share delivery/learning responsibilities. A usage witness never authorizes their removal.
    return removed, ConversationHold("other_row_families_not_witnessed")
