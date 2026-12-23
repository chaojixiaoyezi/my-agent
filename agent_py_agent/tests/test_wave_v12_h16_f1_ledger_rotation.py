"""真实双 owner transcript、compact CAS 和 Gateway 历史覆盖的回归。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.context_compactor import RuntimeCompactPolicy
from agent_py_agent.agent.conversation import compact_checkpoint, message_scan
from agent_py_agent.agent.conversation.models import ConversationCompactCommit
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent

_REPO = Path(__file__).resolve().parents[2]
_1203 = "ab49748e153dcd5cbbd1cb1086f8eb0d6393ae2e"
_LEGACY_READ = """
import hashlib
import json
import os
import sys
from pathlib import Path

source, root, thread, expect_no_gil = sys.argv[1:]
if expect_no_gil == "1":
    assert not sys._is_gil_enabled()
sys.path.insert(0, source)
from agent_py_agent.agent.conversation import message_scan, store
from agent_py_agent.agent.gateway_parts import history_ledger

for module in (message_scan, store, history_ledger):
    assert Path(module.__file__).resolve().is_relative_to(Path(source).resolve())
if expect_no_gil == "1":
    assert not sys._is_gil_enabled()
conversations = store.ConversationStore(root, initialize=False)
path = conversations.storage.message_path(thread)
ledger = history_ledger.GatewayHistoryLedger(conversations)
fd_root = "/proc/self/fd" if Path("/proc/self/fd").is_dir() else "/dev/fd"
before = len(os.listdir(fd_root))
for _ in range(2):
    with message_scan.TranscriptReader(path) as reader:
        digest = hashlib.sha256(reader.read()).hexdigest()
        segments = reader.manifest["segment_count"]
    identity, end, stamp = ledger._snapshot(thread)
    with ledger.read_connection() as conn:
        assert conn is not None
        coverage = conn.execute(
            "SELECT identity,cursor,stamp FROM coverage WHERE thread=?", (thread,)
        ).fetchone()
        assert tuple(coverage) == (identity, end, stamp)
        assert ledger.covered_revision(conn, thread, coverage) == json.dumps(
            conversations.messages.history_revision(thread)
        )
        count = conn.execute("SELECT COUNT(*) FROM facts WHERE thread=?", (thread,)).fetchone()[0]
print(json.dumps({"digest": digest, "segments": segments, "count": count,
                  "fd_delta": len(os.listdir(fd_root)) - before}))
"""


@pytest.fixture(scope="module")
def archive_1203(tmp_path_factory):
    source = tmp_path_factory.mktemp("wave-v12-source-1203")
    archive = source / "source.tar"
    subprocess.run(
        ["git", "archive", "--format=tar", "-o", str(archive), _1203,
         "agent_py_agent/__init__.py", "agent_py_agent/agent", "agent_py_agent/config"],
        cwd=_REPO, check=True, timeout=90,
    )
    with tarfile.open(archive) as exported:
        exported.extractall(source, filter="data")
    archive.unlink()
    return source


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_v12_owner")],
                ids=["tui", "feishu"])
def owner_case(tmp_path, request):
    identity = request.param
    owner = resolve_owner_home(tmp_path, identity)
    scoped_home = SimpleNamespace(
        owner_home_dir=owner.home_dir, owner_workspace_dir=owner.workspace_dir, owner_compact_dir=owner.compact_dir,
    )
    paths = resolve_runtime_paths_for_agent(SimpleNamespace(), owner.home_dir, scoped_home).paths
    store = ConversationStore(paths["conversation_workspace"], compact_root=owner.compact_dir)
    thread = store.threads.get_or_create({"canonical_user_id": owner.owner_id})
    agent = SimpleNamespace(
        home_paths=scoped_home,
        backend=SimpleNamespace(name="test", model_name="test-model"),
    )
    policy = RuntimeCompactPolicy(
        context_window_tokens=1000, trigger_percent=90, trigger_tokens=900,
        recovery_target_percent=60, recovery_target_tokens=600,
        allow_persistent_apply=True, recent_tail_max_turns=4, recent_tail_tokens=100,
        failure_threshold=3, failure_cooldown_seconds=300.0,
    )
    return SimpleNamespace(
        store=store, thread=thread.thread_id, agent=agent, policy=policy, compact_root=owner.compact_dir,
        path=store.storage.message_path(thread.thread_id), ledger=GatewayHistoryLedger(store),
    )


def _append(case, start, count):
    return [
        case.store.messages.append({
            "thread_id": case.thread, "role": "user" if index % 2 == 0 else "assistant",
            "content": f"内容 {index}", "metadata": {"gateway_request_id": f"req-{index}"},
        })
        for index in range(start, start + count)
    ]


def _compact(case, rows):
    thread = case.store.threads.require(case.thread)
    boundary = rows[-2]
    through = case.store.messages.byte_offset_after(case.thread, boundary.message_id)
    summary = f"摘要代次 {thread.compact_generation + 1}"
    checkpoint_id = compact_checkpoint.write_compact_checkpoint(
        case.agent, compact_checkpoint.CompactCheckpointRequest(
            thread=thread, summary=summary, operation_evidence={}, compact_rows=tuple(rows[:-1]),
            retained_tail=(rows[-1],), source_end_byte_offset=through,
            projected_tokens_before=900, projected_tokens_after=300, policy=case.policy, forced=False,
        ),
    )
    updated = case.store.threads.update_compact_state(
        case.thread, commit=ConversationCompactCommit(
            summary=summary, operation_evidence={}, checkpoint_id=checkpoint_id,
            compacted_through_message_id=boundary.message_id, compacted_through_byte_offset=through,
            source_messages=thread.compact_source_messages + len(rows) - 1, source_tool_pairs=0,
        ), expected_generation=thread.compact_generation,
        compact_root=case.compact_root,
    )
    assert "compact_transcript_maintenance" not in updated.metadata, updated.metadata
    manifest = message_scan.transcript_manifest(case.path)
    assert manifest["generation"] == updated.compact_generation
    return manifest


def _coverage(conn, thread):
    return conn.execute("SELECT identity,cursor,stamp FROM coverage WHERE thread=?", (thread,)).fetchone()


def _fact_count(conn, thread):
    return conn.execute("SELECT COUNT(*) FROM facts WHERE thread=?", (thread,)).fetchone()[0]


def _populate(case):
    # 既有账本达到正常 500 条重置边界，避免小样本只走单批删除。
    count = 2 * 500 + 2
    rows = _append(case, 0, count)
    with case.ledger.connection() as conn:
        for _ in range(3):
            if case.ledger.catch_up(conn, case.thread):
                break
        else:
            pytest.fail("初始历史账本未覆盖完整原文")
        assert _fact_count(conn, case.thread) == count
    return rows


def _rebind(case, operation, expected_count, *, pure_rotation=False):
    with case.ledger.connection() as conn:
        previous = _coverage(conn, case.thread)
        prev_count = _fact_count(conn, case.thread)
        progress = {}
        begin = time.perf_counter()
        assert operation(conn, case.thread, progress=progress), progress
        duration = time.perf_counter() - begin
        assert duration < 0.50, f"历史重绑耗时 {duration * 1000:.2f} ms"
        updated = _coverage(conn, case.thread)
        assert updated[0] != previous[0]
        assert progress["cursor_before"] == previous[1] and progress["reset_removed"] == 0
        assert updated[1] == progress["cursor_after"] == progress["source_end"]
        assert (updated[1] == previous[1]) == pure_rotation
        assert _fact_count(conn, case.thread) == expected_count
        if not pure_rotation:
            assert expected_count > prev_count
        assert case.ledger.matches(
            conn, case.thread, role="user", request_id="req-0", channel_message_id="", assistant_part_id="",
        )
        assert case.ledger.covered_revision(conn, case.thread, updated) == json.dumps(
            case.store.messages.history_revision(case.thread)
        )
    return duration


def test_rotations_preserve_covered_facts_and_1203_readers(owner_case, archive_1203, record_property):
    case = owner_case
    rows = _populate(case)
    total = len(rows)
    manifest = _compact(case, rows)
    assert manifest["segment_count"] == 1
    durations = [_rebind(case, case.ledger.append_index_ready, total, pure_rotation=True)]

    # 前 10 次逐次追平，后 3 次跨代追平，均使用生产轮转大小门。
    for rotation in range(2, 14):
        new = _append(case, total, message_scan.TRANSCRIPT_ROTATE_ROWS)
        total += len(new)
        rows = rows[-2:] + new
        manifest = _compact(case, rows)
        assert manifest["segment_count"] == rotation
        if rotation <= 10 or rotation == 13:
            operation = case.ledger.catch_up if rotation % 2 == 0 else case.ledger.append_index_ready
            durations.append(_rebind(case, operation, total))

    record_property("history_rebind_max_ms", round(max(durations) * 1000, 3))
    with message_scan.TranscriptReader(case.path) as reader:
        digest = hashlib.sha256(reader.read()).hexdigest()
    manifest_path = case.path.with_suffix(".manifest.json")
    originals = {path: path.read_bytes() for path in (case.path, manifest_path, case.ledger.path)}
    no_gil = not sys._is_gil_enabled()
    cmd = [sys.executable, "-I", "-B"]
    if no_gil:
        cmd.extend(["-X", "gil=0"])
    cmd.extend([
        "-c", _LEGACY_READ, str(archive_1203),
        str(case.store.storage.root), case.thread, "1" if no_gil else "0",
    ])
    legacy = subprocess.run(
        cmd,
        cwd=archive_1203, check=False, capture_output=True, text=True, timeout=40,
    )
    assert legacy.returncode == 0, legacy.stderr
    assert json.loads(legacy.stdout) == {"digest": digest, "segments": 13, "count": total, "fd_delta": 0}
    assert all(path.read_bytes() == content for path, content in originals.items())


@pytest.mark.parametrize("damage", ["replace", "rewrite", "truncate", "rewrite_before_rotation", "lineage", "cold"])
def test_unverified_history_still_resets(owner_case, damage):
    case = owner_case
    rows = _populate(case)
    previous_identity, _, previous_stamp = case.ledger._snapshot(case.thread)
    if damage in {"lineage", "cold"}:
        _compact(case, rows)
        if damage == "lineage":
            from agent_py_agent.agent.conversation.transcript_position_index import (
                resolve_transcript_owner_dedupe,
            )
            from agent_py_agent.agent.user_space import kept_files

            owner_root, tkey = resolve_transcript_owner_dedupe(case.path)
            with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
                assert conn.execute(
                    "UPDATE message_dedupe_rotations SET old_identity='corrupt' WHERE transcript_key=?",
                    (tkey,),
                ).rowcount == 1
        else:
            [cold] = (case.path.parent / "archive" / case.thread).glob("seg-*.jsonl")
            original = cold.read_bytes()
            cold.write_bytes(original.replace(b"req-0", b"bad-0", 1))
            assert cold.read_bytes() != original
    else:
        original = case.path.read_bytes()
        overwritten = original.replace(b"req-0\"", b"bad-0\"", 1)
        assert overwritten != original and len(overwritten) == len(original)
        if damage == "replace":
            replacement = case.path.with_suffix(".replacement")
            replacement.write_bytes(overwritten)
            os.replace(replacement, case.path)
        elif damage in {"rewrite", "rewrite_before_rotation"}:
            case.path.write_bytes(overwritten)
            if damage == "rewrite_before_rotation":
                _compact(case, rows)
        else:
            case.path.write_bytes(original[:original.index(b"\n") + 1])

    current_identity = case.ledger._snapshot(case.thread)[0]
    assert not message_scan.is_verified_transcript_rotation_predecessor(
        case.path, previous_identity, current_identity, old_stamp=previous_stamp,
    )
    _assert_reset(case, len(rows))


def _assert_reset(case, fact_count):
    with case.ledger.connection() as conn:
        previous = _coverage(conn, case.thread)
        assert not case.ledger.append_index_ready(conn, case.thread, read_only=True)
        assert not case.ledger.append_index_ready(conn, case.thread)
        assert _coverage(conn, case.thread) == previous
        assert _fact_count(conn, case.thread) == fact_count
        progress = {}
        assert not case.ledger.catch_up(conn, case.thread, progress=progress)
        assert progress["reset_removed"] == 500 and progress["cursor_before"] == progress["cursor_after"] == 0
        assert _coverage(conn, case.thread) == ("reset", 0, "")
        assert _fact_count(conn, case.thread) == fact_count - 500


@pytest.mark.parametrize("rewrite", [False, True], ids=["canonical", "rewrite-before-append"])
def test_intermediate_covered_append_watermark(owner_case, rewrite):
    case = owner_case
    rows = _populate(case)
    total = len(rows)
    _compact(case, rows)
    _rebind(case, case.ledger.append_index_ready, total, pure_rotation=True)

    # A 是下一次轮转前的合法追加，水位必须落在本布局出生点与下一次轮转之间。
    first = _append(case, total, message_scan.TRANSCRIPT_ROTATE_ROWS - 1)
    with case.ledger.connection() as conn:
        assert case.ledger.catch_up(conn, case.thread)
        covered = _coverage(conn, case.thread)
        assert _fact_count(conn, case.thread) == total + len(first)

    if rewrite:
        original = case.path.read_bytes()
        overwritten = original.replace(f'"req-{total}"'.encode(), f'"bad-{total}"'.encode(), 1)
        assert original != overwritten and len(original) == len(overwritten)
        case.path.write_bytes(overwritten)

    # B 走同一规范写入口，但轮转前不再让 Gateway 追平。
    last = _append(case, total + len(first), 1)
    manifest = _compact(case, rows[-2:] + first + last)
    assert manifest["segment_count"] == 2
    if rewrite:
        _assert_reset(case, total + len(first))
    else:
        with message_scan.TranscriptReader(case.path) as reader:
            reader.seek(covered[1])
            tail = json.loads(reader.readline())
            assert tail["message_id"] == last[0].message_id
            assert reader.tell() == reader.end
        _rebind(case, case.ledger.append_index_ready, total + len(first) + len(last))
