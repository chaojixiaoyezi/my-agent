"""真实分卷后，核对两种账户的热消息、封印覆盖、追加和跨进程换件。"""
import json
import os
import random

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints
from agent_py_agent.agent.conversation import message_scan, store_io
from agent_py_agent.agent.conversation.compact import select_compact_source
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.message_replay import message_rows_iterator
from agent_py_agent.agent.conversation.models import ConversationCompactCommit
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_compact_load_incremental_cache_perf import (
    _LAYOUTS,
    _append_rows,
    _row,
    open_case,
)
from agent_py_agent.tests.test_hist_question import _other_writer


def _rotate(case, size):
    store = case.store
    before = store.threads.get_or_create({
        "canonical_user_id": "reader", "owner_id": case.owner_id, "owner_home": str(case.owner_home),
        "channel": "chat" if case.layout == "tui_main" else "feishu",
    })
    case.thread_id = tid = before.thread_id
    ledger = GatewayHistoryLedger(store)
    root, scope = ledger._owner_scope
    with kept_files.transaction(root, scope="user") as db:
        db.execute("WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?) "
                   "INSERT INTO gateway_history_facts SELECT ?, 'closed-'||i, 'gwreq-msg-'||printf('%032x',i), "
                   "'assistant','final','','','' FROM n", (size, scope))
    rng = random.Random(41)
    messages = _append_rows(case, [_row(tid, "archived", i, rng) for i in range(140)])
    head, tail = messages[:-3], messages[-3:]
    boundary = store.messages.byte_offset_after(tid, head[-1].message_id)
    checkpoint = checkpoints.write_compact_checkpoint(case.agent, checkpoints.CompactCheckpointRequest(
        thread=before, summary="归档前的对话", operation_evidence={}, compact_rows=tuple(head),
        retained_tail=tuple(tail), source_end_byte_offset=boundary, projected_tokens_before=180000,
        projected_tokens_after=6000, policy=case.policy, forced=False, scope=THREAD_COMPACT_SCOPE,
    ))
    thread = store.threads.update_compact_state(tid, commit=ConversationCompactCommit(
        summary="归档前的对话", operation_evidence={}, checkpoint_id=checkpoint,
        compacted_through_message_id=head[-1].message_id, compacted_through_byte_offset=boundary,
        source_messages=len(head), source_tool_pairs=0, publish_thread_view=True,
    ), expected_generation=0, compact_root=case.compact_root)
    path = store.storage.message_path(tid)
    assert len(path.read_bytes().splitlines()) == 4
    return ledger, thread, path, tail


@pytest.mark.parametrize("layout", _LAYOUTS)
@pytest.mark.parametrize("size", [4500, 45000])
def test_coverage_and_append(tmp_path, monkeypatch, layout, size):
    with kept_files.writable_process_scope(), sqlite_connection_scope(True):
        case = open_case(tmp_path / "home", layout)
        try:
            _exercise(case, size, monkeypatch)
        finally:
            kept_files.close_connections(case.owner_home)


def _exercise(case, size, monkeypatch):
    ledger, thread, path, tail = _rotate(case, size)
    store, tid = case.store, thread.thread_id
    manifest = path.with_suffix(".manifest.json")
    expected = manifest.read_bytes()
    reads, native = [], os.read

    def measured(fd, size):
        data = native(fd, size)
        reads.append(len(data))
        return data

    with monkeypatch.context() as counter:
        counter.setattr(os, "read", measured)
        assert message_scan._read_local_manifest_bytes(path) == expected
        counter.setattr(os, "read", lambda fd, count: native(fd, min(count, 83)))
        assert message_scan._read_local_manifest_bytes(path) == expected
    proof_reads, manifests = [], []
    read, raw = store_io.read_evidence, message_scan._read_local_manifest_bytes

    def evidence(root, parts, **options):
        proof_reads.append(parts)
        return read(root, parts, **options)

    def observe(target):
        manifests.append(target)
        return raw(target)

    def selected():
        _, view, snapshot = select_compact_source(case.agent, store, thread, THREAD_COMPACT_SCOPE)
        assert view.source_message_ids.complete
        with message_rows_iterator(snapshot) as rows:
            return [row.message_id for row in rows]

    with step_looks.one_step(), monkeypatch.context() as counter:
        counter.setattr(store_io, "read_evidence", evidence)
        assert selected() == [row.message_id for row in tail]
    with ledger.connection() as db:
        assert ledger.catch_up(db, tid)
    with step_looks.one_step():
        with monkeypatch.context() as counter:
            counter.setattr(message_scan, "_read_local_manifest_bytes", observe)
            extra = store.messages.append(dict(thread_id=tid, role="assistant", content="下一条"),
                                          after_append_in_tx=ledger.record_appended_entry_in_tx)
        assert selected() == [row.message_id for row in (*tail, extra)]
        assert store.messages.history_revision(tid, once_per_step=True)[1][2] == path.stat().st_size
    original = manifest.read_bytes()
    broken = dict(json.loads(original), thread_id="different-thread")
    _other_writer(manifest, json.dumps(broken).encode())
    with step_looks.one_step(), pytest.raises(DataCorruptionError):
        store.messages.append(dict(thread_id=tid, role="assistant", content="不能写"))
    _other_writer(manifest, original)
    with step_looks.one_step():
        assert selected()[-1] == extra.message_id
    print(case.layout, size, "证明、清单、单次清单读取", len(proof_reads), len(manifests), len(reads))
    assert (len(proof_reads), len(manifests), len(reads)) == (0, 1, 1)
