"""P3 性能与锁域归因回归测试：RecoveryPendingIndex 零冗余写、投影 settle 预算、压缩窄锁及锁域分类。"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.concurrency import lock_order
from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints
from agent_py_agent.agent.conversation import compact_index_lifecycle, message_scan
from agent_py_agent.agent.conversation.models import ConversationCompactCommit
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts.io import (
    gateway_cleanup_deadline,
    write_gateway_request,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
    projection_file_stamp,
)
from agent_py_agent.tests.test_compact_scoped_checkpoint import compact_case as _compact_case

compact_case = _compact_case


def _make_gateway_paths(tmp_path: Path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in (
        paths.root,
        paths.inbox,
        paths.processing,
        paths.responses,
        paths.terminal,
        paths.done,
        paths.failed,
        paths.root / "input_receipts",
        paths.root / "projection_state",
    ):
        folder.mkdir(parents=True, exist_ok=True)
    return paths


def test_recovery_pending_index_no_change_refresh_skips_write_transactions_at_scale(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        directory = tmp_path / "input_receipts"
        directory.mkdir(parents=True)
        count = 2400
        index = RecoveryPendingIndex(tmp_path)
        for idx in range(count):
            req_id = f"gwreq-scale-{idx:05d}"
            path = directory / f"{req_id}.json"
            path.write_text('{"id":"%s"}' % req_id, encoding="utf-8")
            version = index.begin("receipt", req_id)
            assert index.acknowledge("receipt", req_id, version, projection_file_stamp(path))

        # 跑完目录发现页直到 settled（无未读新文件），后续稳态 refresh 必须零写事务。
        for _ in range(30):
            index.refresh("receipt", directory)
            if index.settled("receipt", directory):
                break
        assert index.settled("receipt", directory)

        write_connections: list[bool] = []
        read_connections: list[bool] = []
        original_connect = pending.private_projection_connection

        @contextmanager
        def observe(path, *, blocking=True, deadline=None, read_only=False, existing_parent=False):
            if read_only:
                read_connections.append(True)
            else:
                write_connections.append(True)
            with original_connect(
                path, blocking=blocking, deadline=deadline, read_only=read_only, existing_parent=existing_parent
            ) as db:
                yield db

        monkeypatch.setattr(pending, "private_projection_connection", observe)

        started = time.monotonic()
        seen_audited: set[str] = set()
        for _ in range(20):
            audited = index.refresh("receipt", directory)
            assert 1 <= len(audited) <= 128
            seen_audited.update(key for key, _ver, _pend in audited)
        elapsed = time.monotonic() - started

        assert write_connections == [], f"稳态无变更刷新不应打开写连接: {len(write_connections)}"
        assert len(read_connections) == 20
        assert len(seen_audited) == 2400, "进程内审计游标仍应跨页轮转覆盖全部已知条目"
        assert elapsed < 3.0

        # 同进程新增走真实写前登记，不能等待全量重扫；离线补入的另一份文件须在定时兜底中发现。
        registered = directory / "gwreq-scale-registered.json"
        write_json_file_atomic(registered, {"id": registered.stem})
        assert any(key == registered.stem for key, _v in index.page("receipt"))

        added = directory / "gwreq-scale-new.json"
        added.write_text('{"id":"gwreq-scale-new"}', encoding="utf-8")
        due = time.time() + pending._RECOVERY_FULL_AUDIT_SECONDS + 1
        with monkeypatch.context() as clock:
            clock.setattr(pending, "time", SimpleNamespace(**{**vars(time), "time": lambda: due}))
            for _ in range(25):
                index.refresh("receipt", directory)
                if any(key == "gwreq-scale-new" for key, _v in index.page("receipt")):
                    break
        assert any(key == "gwreq-scale-new" for key, _v in index.page("receipt"))

        # 删除已索引文件后，待核审计到达该页时可触发状态变更唤醒或移除。
        target = directory / "gwreq-scale-00000.json"
        target.unlink()
        woke = False
        for _ in range(25):
            index.refresh("receipt", directory)
            if any(key == "gwreq-scale-00000" for key, _v in index.page("receipt")):
                woke = True
                break
        assert woke


def test_repair_terminal_projections_enforces_tight_settle_deadline_without_2s_linger(tmp_path, monkeypatch):
    paths = _make_gateway_paths(tmp_path)
    canonicals = []
    for idx in range(6):
        req_id = f"req-tight-{idx:02d}"
        queued = write_gateway_request(paths, {"id": req_id, "kind": "ask", "prompt": "终态投影测试"})
        claim = claim_request(paths, queued)
        assert claim is not None
        canonical = recovery.terminalize_gateway_request_file(
            paths, claim.path, paths.done, req_id,
            terminal_response={"id": req_id, "status": "done", "ok": True},
        )
        (paths.done / canonical.name).unlink()
        canonicals.append(canonical)
    original_canonicals = [path.read_bytes() for path in canonicals]
    index = RecoveryPendingIndex(paths.root)
    index.refresh("terminal", paths.terminal, force=True)
    original_pending = index.page("terminal")
    assert [request_id for request_id, _ in original_pending] == [path.stem for path in canonicals]

    started = time.monotonic()
    clock_now = [started]
    # 恢复、JSON 读取和 SQLite 连接必须用同一个单调时钟核对截止点。
    monkeypatch.setattr(time, "monotonic", lambda: clock_now[0])
    settle_calls: list[str] = []
    real_settle = recovery._settle_committed_terminal

    def slow_busy_settle(_paths, canonical, _payload, _context):
        settle_calls.append(canonical.stem)
        assert gateway_cleanup_deadline() == started + 0.025
        # 每次耗时 30ms（超过 slice_ms=25ms，但远小于旧的 +2.0s 冗余）；修复后不得继续跑完 6 条。
        clock_now[0] += 0.030
        return ""

    monkeypatch.setattr(recovery, "_settle_committed_terminal", slow_busy_settle)

    page = {}
    projected, errors = recovery.repair_gateway_terminal_projections(
        paths, agent=None, limit=16, slice_ms=25, full_scan=True, page_report=page,
    )
    assert projected == 0 and errors == []
    assert settle_calls == [canonicals[0].stem]
    assert clock_now[0] - started < 0.1
    assert page["budget_exhausted"] and page["scan_pending"]
    assert index.page("terminal") == original_pending
    assert not list(paths.done.glob("*.json"))

    # 健康后继按原入口落盘，首条保留准确待核代次，等退避结束再补齐。
    settle_calls.clear()

    def fast_settle(paths, canonical, payload, context):
        settle_calls.append(canonical.stem)
        clock_now[0] += 0.004
        return real_settle(paths, canonical, payload, context)

    monkeypatch.setattr(recovery, "_settle_committed_terminal", fast_settle)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=16, slice_ms=25) == (5, [])
    assert settle_calls == [path.stem for path in canonicals[1:]]
    assert index.page("terminal") == original_pending[:1]
    assert {path.name for path in paths.done.glob("*.json")} == {path.name for path in canonicals[1:]}

    clock_now[0] += 1.0
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=16, slice_ms=25) == (1, [])
    assert settle_calls[-1] == canonicals[0].stem
    assert not index.page("terminal")
    assert {path.name for path in paths.done.glob("*.json")} == {path.name for path in canonicals}
    for path in canonicals:
        response = json.loads((paths.responses / path.name).read_bytes())
        assert response["id"] == path.stem and response["status"] == "done" and response["ok"] is True
    assert [path.read_bytes() for path in canonicals] == original_canonicals


def test_compact_commit_releases_message_lock_before_index_checkpoint_and_allows_concurrent_append(
    compact_case, monkeypatch
):
    case = compact_case
    rows = [
        case.store.messages.append({
            "thread_id": case.thread_id,
            "role": "user" if idx % 2 == 0 else "assistant",
            "content": "载荷消息-" + ("x" * 2048),
            "now": case.clock[0],
        })
        for idx in range(140)
    ]
    before = case.store.threads.require(case.thread_id)
    boundary = rows[-2]
    through = case.store.messages.byte_offset_after(case.thread_id, boundary.message_id)
    compact_rows = tuple(rows[:-1])
    summary = "并发冷转与索引提交测试摘要"
    checkpoint_id = checkpoints.write_compact_checkpoint(
        case.agent,
        checkpoints.CompactCheckpointRequest(
            thread=before,
            summary=summary,
            operation_evidence={},
            compact_rows=compact_rows,
            retained_tail=(rows[-1],),
            source_end_byte_offset=through,
            projected_tokens_before=4000,
            projected_tokens_after=600,
            policy=case.policy,
            forced=False,
        ),
    )

    msg_path = case.store.storage.message_path(case.thread_id)
    entered_ckpt = threading.Event()
    release_ckpt = threading.Event()
    msg_lock_free_during_ckpt: list[bool] = []
    original_ckpt = compact_index_lifecycle.commit_index_checkpoint

    def slow_checkpoint(root, thread):
        try:
            with locked_json_path(msg_path, blocking=False):
                msg_lock_free_during_ckpt.append(True)
        except BlockingIOError:
            msg_lock_free_during_ckpt.append(False)
        entered_ckpt.set()
        assert release_ckpt.wait(5)
        return original_ckpt(root, thread)

    monkeypatch.setattr(compact_index_lifecycle, "commit_index_checkpoint", slow_checkpoint)

    def run_compact():
        return case.store.threads.update_compact_state(
            case.thread_id,
            commit=ConversationCompactCommit(
                summary=summary,
                operation_evidence={},
                checkpoint_id=checkpoint_id,
                compacted_through_message_id=boundary.message_id,
                compacted_through_byte_offset=through,
                source_messages=len(compact_rows),
                source_tool_pairs=0,
            ),
            expected_generation=before.compact_generation,
            now=case.clock[0],
            compact_root=case.agent.home_paths.owner_compact_dir,
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(run_compact)
        assert entered_ckpt.wait(5)
        # 索引检查点运行期间，并发写者应能立即向同会话追加新消息而不被外层消息锁阻塞。
        concurrent_msg = case.store.messages.append({
            "thread_id": case.thread_id,
            "role": "user",
            "content": "并发追加消息",
            "now": case.clock[0] + 1.0,
        })
        release_ckpt.set()
        updated = fut.result(timeout=10)

    assert msg_lock_free_during_ckpt == [True]
    assert updated.compact_checkpoint_id == checkpoint_id
    assert "compact_transcript_maintenance" not in updated.metadata
    assert "compact_index_maintenance" not in updated.metadata
    with message_scan.TranscriptReader(msg_path) as reader:
        full_bytes = reader.read()
    assert concurrent_msg.message_id.encode("utf-8") in full_bytes
    assert rows[-1].message_id.encode("utf-8") in full_bytes


def test_lock_order_domain_classification_and_string_labels_preserve_hierarchy(tmp_path, monkeypatch):
    lock_order.reset_for_tests()
    lock_order.configure(strict=True)
    monkeypatch.setattr(lock_order, "_TIMING_SAMPLE_STRIDE", 1)
    try:
        paths = [
            tmp_path / "gateway" / "requests" / "terminal" / "req-secret-1.json",
            tmp_path / "gateway" / "input_receipts" / "rcpt-secret-2.json",
            tmp_path / "conversations" / "threads" / "thread-secret-3.json",
            tmp_path / "conversations" / "thread-secret-3.jsonl",
            tmp_path / "gateway" / "projection_state" / "recovery_pending.sqlite3",
        ]
        for p in paths:
            p.parent.mkdir(parents=True, exist_ok=True)
            with json_io.locked_json_path(p):
                pass

        # 显式字符串标签必须保留到 timing 且不破坏 HeldLock.level 数值等级比较。
        custom_lock = threading.Lock()
        with lock_order.ordered_lock("CUSTOM_DOMAIN", custom_lock) as acquired:
            assert acquired
            held = lock_order.held_locks()
            assert len(held) == 1 and held[0].level is None

        # LockLevel 严格序仍强制执行（M -> T 必须报 LockOrderViolation）。
        with lock_order.ordered_lock(lock_order.LockLevel.M, threading.Lock()):
            with pytest.raises(lock_order.LockOrderViolation):
                with lock_order.ordered_lock(lock_order.LockLevel.T, threading.Lock()):
                    pytest.fail("held M must still reject blocking T")

        # 过多动态字符串标签应被分片上限折叠到 OTHER，防止字典无限膨胀。
        for idx in range(lock_order._MAX_TIMING_KEYS_PER_SHARD_COUNT + 16):
            lock_order.record_lock_timing(f"DYN_{idx}", "thread", time.monotonic_ns(), time.monotonic_ns())

        snapshot = lock_order.lockdep_snapshot()
        levels = {row["level"] for row in snapshot["timing"]["rows"]}
        assert {
            "DOMAIN:GW_TERMINAL",
            "DOMAIN:INPUT_RECEIPT",
            "DOMAIN:CONV_THREAD",
            "DOMAIN:CONV_TRANSCRIPT",
            "DOMAIN:SQLITE_PROJECTION",
            "CUSTOM_DOMAIN",
            "OTHER",
        }.issubset(levels)
        assert "UNCATEGORISED" not in levels
        serialized = json.dumps(snapshot["timing"])
        for secret in ("req-secret-1", "rcpt-secret-2", "thread-secret-3", "recovery_pending.sqlite3"):
            assert secret not in serialized
    finally:
        lock_order.reset_for_tests()
