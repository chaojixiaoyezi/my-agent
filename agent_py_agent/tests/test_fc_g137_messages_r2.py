"""#137（128a-fc-messages-r2）消息写口统一边界、封尾保护、补交落盘与单事务提交回归测试。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import (
    ConversationStore,
    message_scan,
    store_messages,
    store_threads,
)
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.models import ConversationCompactCommit, MessageLogEntry
from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex
from agent_py_agent.agent.gateway_parts import request_context, request_history
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.kept_helpers import kept_json


def _make_owner_conv(tmp_path: Path, kind: str) -> tuple[Path, Path, str]:
    """创建本地、飞书或非 owner 的会话目录，返回 (owner_or_root, conv_root, compact_root)。"""
    if kind == "local":
        home = ensure_my_agent_home(tmp_path / "home")
        owner_root = home.owner_home_dir
        return owner_root, owner_root / "conversations", str(owner_root / "compact")
    if kind == "feishu":
        home = ensure_my_agent_home(tmp_path / "home")
        feishu_home = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "ou_r2_user"))
        owner_root = feishu_home.home_dir
        return owner_root, owner_root / "conversations", str(owner_root / "compact")
    conv_root = tmp_path / "standalone_conversations"
    return conv_root, conv_root, str(tmp_path / "standalone_compact")


def _prepare_rotatable_thread(
    store: ConversationStore,
    compact_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    seed_rows: int = 4,
) -> tuple[object, Path, list[MessageLogEntry]]:
    """构造已提交冷检查点且满足换档阈值的会话，返回 (thread, transcript_path, seed_entries)。"""
    monkeypatch.setattr(message_scan, "TRANSCRIPT_ROTATE_ROWS", 2)
    monkeypatch.setattr(message_scan, "TRANSCRIPT_ROTATE_BYTES", 1024 * 1024)
    thread = store.threads.create(canonical_user_id="u-rot")
    entries: list[MessageLogEntry] = []
    for idx in range(seed_rows):
        entry = store.messages.append_once(
            {
                "thread_id": thread.thread_id,
                "role": "user" if idx % 2 == 0 else "assistant",
                "content": f"seed-row-{idx}-" + ("x" * 64),
            },
            dedupe_key=f"seed-rot-{idx}",
        )
        entries.append(entry)

    from agent_py_agent.agent.conversation.compact_checkpoint import (
        CompactCheckpointRequest,
        write_compact_checkpoint,
    )

    path = store.storage.message_path(thread.thread_id)
    boundary_entry = entries[-1]
    through_offset = store.messages.byte_offset_after(thread.thread_id, boundary_entry.message_id)
    summary = "compact summary for rotation test"
    fake_agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_compact_dir=str(compact_root)),
        backend=None,
        config=None,
    )
    fake_policy = SimpleNamespace(
        context_window_tokens=100000,
        trigger_percent=80,
        trigger_tokens=80000,
        recovery_target_tokens=40000,
    )
    checkpoint_id = write_compact_checkpoint(
        fake_agent,
        CompactCheckpointRequest(
            thread=thread,
            summary=summary,
            operation_evidence={},
            compact_rows=entries,
            retained_tail=(),
            source_end_byte_offset=through_offset,
            projected_tokens_before=1000,
            projected_tokens_after=200,
            policy=fake_policy,
            forced=False,
            scope=THREAD_COMPACT_SCOPE,
        ),
    )

    # 仅提交 thread 元数据（publish_thread_view=True 但先拦截 rotate_committed_transcript 以便测试主动触发）
    with patch.object(message_scan, "rotate_committed_transcript", return_value={"rotated_rows": 0, "blocked": None}):
        thread = store.threads.update_compact_state(
            thread.thread_id,
            commit=ConversationCompactCommit(
                summary=summary,
                compacted_through_message_id=boundary_entry.message_id,
                compacted_through_byte_offset=through_offset,
                source_messages=len(entries),
                source_tool_pairs=0,
                checkpoint_id=checkpoint_id,
                operation_evidence={},
                publish_thread_view=True,
            ),
            expected_generation=0,
            compact_root=compact_root,
        )
    return thread, path, entries


@pytest.mark.parametrize("kind", ["local", "feishu", "non_owner"])
def test_cross_process_append_during_rotation_between_check_and_replace_is_never_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """① 跨进程换档在末次检查与替换热文件之间并发追加一行：该行可读且仅出现一次，绝不丢失。"""
    _owner_root, conv_root, compact_str = _make_owner_conv(tmp_path, kind)
    compact_root = Path(compact_str)
    store = ConversationStore(conv_root, initialize=False)
    try:
        thread, path, seed_entries = _prepare_rotatable_thread(store, compact_root, monkeypatch)
        real_replace = message_scan.os.replace
        child_procs: list[subprocess.Popen] = []

        worker_code = (
            "import sys; from pathlib import Path; "
            "from agent_py_agent.agent.conversation import ConversationStore; "
            "from agent_py_agent.agent.user_space import kept_files; "
            "kept_files.declare_writable_process(); "
            "s = ConversationStore(Path(sys.argv[1]), initialize=False); "
            "e = s.messages.append({'thread_id': sys.argv[2], 'role': 'user', 'content': 'IN_FLIGHT_DURING_ROTATE'}); "
            "print(e.message_id)"
        )

        def hooked_replace(src, dst, *args, **kwargs):
            if str(dst) == path.name and not child_procs:
                proc = subprocess.Popen(
                    [sys.executable, "-c", worker_code, str(conv_root), thread.thread_id],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                child_procs.append(proc)
                # 若无跨进程写边界，子进程会在 1.5s 内写完并被随后的 os.replace 覆盖丢失；
                # 有统一写边界时，子进程在此阻塞直到本事务提交，超时后父进程继续完成替换。
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    pass
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(message_scan.os, "replace", hooked_replace)
        rot = message_scan.rotate_committed_transcript(store.storage, thread, compact_root=compact_root)
        assert rot["rotated_rows"] > 0
        assert len(child_procs) == 1
        out, err = child_procs[0].communicate(timeout=30)
        assert child_procs[0].returncode == 0, err
        in_flight_id = out.strip()
        assert in_flight_id

        rows, errors = store.messages.recent_report(thread.thread_id, limit=0)
        assert errors == []
        ids = [r.message_id for r in rows]
        assert ids.count(in_flight_id) == 1, f"并发追加行丢失或重复: {ids}"
        assert len(rows) == len(seed_entries) + 1
        assert any(r.content == "IN_FLIGHT_DURING_ROTATE" for r in rows)
    finally:
        kept_files.close_connections()


@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_same_process_concurrent_append_and_rotate_200_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """② 同进程双线程 200 次并发追加与换档：无异常、行数精确一致、每条消息恰好出现一次。"""
    _owner_root, conv_root, compact_str = _make_owner_conv(tmp_path, kind)
    compact_root = Path(compact_str)
    store = ConversationStore(conv_root, initialize=False)
    try:
        thread, _path, seed_entries = _prepare_rotatable_thread(store, compact_root, monkeypatch)
        errors: list[BaseException] = []
        appended_ids: list[str] = []
        start_barrier = threading.Barrier(2)

        def append_worker() -> None:
            try:
                start_barrier.wait(timeout=10)
                for idx in range(200):
                    entry = store.messages.append(
                        {"thread_id": thread.thread_id, "role": "user", "content": f"t-msg-{idx}"}
                    )
                    appended_ids.append(entry.message_id)
            except BaseException as exc:
                errors.append(exc)

        def rotate_worker() -> None:
            try:
                start_barrier.wait(timeout=10)
                for _ in range(200):
                    message_scan.rotate_committed_transcript(
                        store.storage, thread, compact_root=compact_root
                    )
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=append_worker)
        t2 = threading.Thread(target=rotate_worker)
        t1.start()
        t2.start()
        t1.join(timeout=60)
        t2.join(timeout=60)
        assert not errors, errors
        assert len(appended_ids) == 200

        rows, read_errors = store.messages.recent_report(thread.thread_id, limit=0)
        assert read_errors == []
        assert len(rows) == len(seed_entries) + 200
        row_ids = [r.message_id for r in rows]
        assert len(set(row_ids)) == len(row_ids)
        assert set(appended_ids).issubset(set(row_ids))
    finally:
        kept_files.close_connections()


@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_cross_process_seal_torn_tail_preserves_concurrent_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """③ 跨进程封尾与并发追加：一进程封尾期间另一进程追加新行，新行绝不被封尾裁剪掉。"""
    _owner_root, conv_root, _compact_str = _make_owner_conv(tmp_path, kind)
    store = ConversationStore(conv_root, initialize=False)
    try:
        thread = store.threads.create(canonical_user_id="u-seal")
        first = store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "首句完整"})
        path = store.storage.message_path(thread.thread_id)
        # 制造一条残尾半行
        with path.open("ab") as fh:
            fh.write(b'{"message_id": "torn-half", "content": "unterminated')

        real_quarantine = store_messages._quarantine_torn_tail
        child_procs: list[subprocess.Popen] = []

        worker_code = (
            "import sys; from pathlib import Path; "
            "from agent_py_agent.agent.conversation import ConversationStore; "
            "from agent_py_agent.agent.user_space import kept_files; "
            "kept_files.declare_writable_process(); "
            "s = ConversationStore(Path(sys.argv[1]), initialize=False); "
            "e = s.messages.append({'thread_id': sys.argv[2], 'role': 'user', 'content': 'APPEND_DURING_SEAL'}); "
            "print(e.message_id)"
        )

        def hooked_quarantine(target: Path, tail: bytes) -> Path:
            sidecar = real_quarantine(target, tail)
            if target == path and not child_procs:
                proc = subprocess.Popen(
                    [sys.executable, "-c", worker_code, str(conv_root), thread.thread_id],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                child_procs.append(proc)
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    pass
            return sidecar

        monkeypatch.setattr(store_messages, "_quarantine_torn_tail", hooked_quarantine)
        action = store.messages.seal_torn_tail(thread.thread_id)
        assert action == "quarantined"
        assert len(child_procs) == 1
        out, err = child_procs[0].communicate(timeout=30)
        assert child_procs[0].returncode == 0, err
        concurrent_id = out.strip()
        assert concurrent_id

        rows, errors = store.messages.recent_report(thread.thread_id, limit=0)
        assert errors == []
        ids = [r.message_id for r in rows]
        assert ids == [first.message_id, concurrent_id]
        assert rows[-1].content == "APPEND_DURING_SEAL"
    finally:
        kept_files.close_connections()


@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_repair_path_fsyncs_transcript_before_deleting_repair_row_and_normal_path_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """④ 补交路径必须在删 repairs 行前 fsync 正文（失败时保留 repairs 行）；普通追加 0 次正文 fsync。"""
    owner_root, conv_root, _compact_str = _make_owner_conv(tmp_path, kind)
    store = ConversationStore(conv_root, initialize=False)
    try:
        thread = store.threads.create(canonical_user_id="u-repair-fsync")
        path = store.storage.message_path(thread.thread_id)

        # 1) 普通追加：正文 fd 不应触发 fsync
        normal_fsync_fds: list[int] = []
        real_fsync = os.fsync

        def count_normal_fsync(fd: int) -> None:
            normal_fsync_fds.append(fd)
            return real_fsync(fd)

        with patch.object(os, "fsync", side_effect=count_normal_fsync):
            store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "普通首句"})
        assert normal_fsync_fds == [], f"普通追加不应调用 os.fsync: {normal_fsync_fds}"

        # 2) 在 gateway_history_repairs 中放入待补交记录
        ledger = GatewayHistoryLedger(store)
        repair_payload = {
            "thread_id": thread.thread_id,
            "role": "assistant",
            "content": "待补交的最后一份副本",
            "channel": "feishu" if kind == "feishu" else "chat",
            "channel_message_id": "",
            "metadata": {
                "conversation_request_id": "req-rep-dur",
                "gateway_request_id": "req-rep-dur",
                "assistant_part_id": "final",
                "repair": True,
                "gateway_repair_queued_at_ns": 123456,
            },
        }
        with ledger.connection() as conn:
            ledger.import_repair(conn, "rep-dur.json", repair_payload, 123456)
            conn.commit()

        # 3) 注入正文 fsync 故障：repairs 行绝不可被删除
        transcript_ino = path.stat().st_ino
        fsync_hit_transcript = False

        def failing_transcript_fsync(fd: int) -> None:
            nonlocal fsync_hit_transcript
            if os.fstat(fd).st_ino == transcript_ino:
                fsync_hit_transcript = True
                raise OSError("simulated fsync failure on transcript")
            return real_fsync(fd)

        errs: list[dict] = []
        progress: dict = {}
        with patch.object(os, "fsync", side_effect=failing_transcript_fsync):
            request_history.repair_gateway_conversation_messages(store, thread.thread_id, errs, progress=progress)

        assert fsync_hit_transcript, "补交路径未对正文文件执行 os.fsync"
        assert progress.get("repair_error") is True
        with ledger.read_connection() as ro_conn:
            still_queued = ro_conn.execute(
                "SELECT COUNT(*) FROM repairs WHERE thread=?", (thread.thread_id,)
            ).fetchone()[0]
        assert still_queued == 1, "正文 fsync 失败时 repairs 行不得被删除"

        # 4) 故障解除后重试补交：正文 fsync 成功后再删 repairs 行，消息仅存 1 份
        fsync_success_hit = False

        def tracking_transcript_fsync(fd: int) -> None:
            nonlocal fsync_success_hit
            if os.fstat(fd).st_ino == transcript_ino:
                fsync_success_hit = True
            return real_fsync(fd)

        errs2: list[dict] = []
        progress2: dict = {}
        with patch.object(os, "fsync", side_effect=tracking_transcript_fsync):
            request_history.repair_gateway_conversation_messages(store, thread.thread_id, errs2, progress=progress2)

        assert fsync_success_hit, "重放补交（含幂等命中分支）也必须确保正文先 fsync 再删 repairs"
        assert not errs2 and progress2.get("repairs_remaining") is False
        with ledger.read_connection() as ro_conn:
            remaining = ro_conn.execute(
                "SELECT COUNT(*) FROM repairs WHERE thread=?", (thread.thread_id,)
            ).fetchone()[0]
        assert remaining == 0
        rows = store.messages.recent(thread.thread_id, limit=10)
        assert [r.content for r in rows] == ["普通首句", "待补交的最后一份副本"]
    finally:
        kept_files.close_connections()


@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_cold_user_pending_repairs_after_restart_repaired_before_context_read(
    tmp_path: Path, kind: str
) -> None:
    """⑤ 重启后冷用户仍有未补交 repairs：首条消息必先完成补交再读上下文，且上下文包含补交行。"""
    owner_root, conv_root, _compact_str = _make_owner_conv(tmp_path, kind)
    store = ConversationStore(conv_root, initialize=False)
    try:
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": "u-cold",
                "owner_id": "u-cold",
                "owner_home": str(owner_root),
                "channel": "feishu" if kind == "feishu" else "chat",
                "channel_conversation_id": f"chat-cold-{kind}",
                "channel_user_id": "u-cold",
                "title": "cold-restart",
            }
        )
        store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "重启前的提问"})
        ledger = GatewayHistoryLedger(store)
        repair_payload = {
            "thread_id": thread.thread_id,
            "role": "assistant",
            "content": "重启前未补交的回复",
            "channel": "feishu" if kind == "feishu" else "chat",
            "channel_message_id": "",
            "metadata": {
                "conversation_request_id": "req-before-restart",
                "gateway_request_id": "req-before-restart",
                "assistant_part_id": "final",
                "repair": True,
                "gateway_repair_queued_at_ns": 9999,
            },
        }
        with ledger.connection() as conn:
            ledger.import_repair(conn, "rep-cold.json", repair_payload, 9999)
            conn.commit()

        # 模拟进程重启：关闭所有连接并清空内存队列与缓存
        kept_files.close_connections()
        store_threads._clear_cached_threads()
        with request_context._HISTORY_REPAIR_LOCK:
            request_context._HISTORY_REPAIR_QUEUE.clear()
            request_context._HISTORY_REPAIR_FAILURES.clear()
            request_context._HISTORY_LEGACY_VERIFIED.clear()

        reopened_store = ConversationStore(conv_root, initialize=False)
        local = LocalStore(owner_root / "local.db", enable_fts=False)
        agent = SimpleNamespace(
            conversation_store=reopened_store,
            local_store=local,
            home_paths=SimpleNamespace(
                owner_id="u-cold",
                owner_home_dir=owner_root,
                owner_compact_dir=owner_root / "compact",
                owner_runs_dir=owner_root / "runs",
                owner_kind="user",
            ),
            config=SimpleNamespace(gateway_workspace=None),
        )
        req = {
            "id": "req-after-restart",
            "conversation": {"thread_id": thread.thread_id, "channel": "feishu" if kind == "feishu" else "chat"},
        }
        rev_before = reopened_store.messages.history_revision(thread.thread_id)
        ctx_before = SimpleNamespace(
            thread_id=thread.thread_id,
            history_revision=rev_before,
            history_repair_progress={},
            learning_source=None,
        )
        # 冷用户首条消息检查必须拦截（GatewayHistoryPreparationPending），不会跳过补交直接读上下文
        with pytest.raises(GatewayHistoryPreparationPending) as exc_info:
            request_history.verify_gateway_history_preparation(agent, req, ctx_before)
        assert exc_info.value.progress.get("history_repair_cause") == "queued_repairs_pending"
        assert exc_info.value.progress.get("history_repair_enqueued") is True

        # 执行被调度的前台修复
        for _ in range(8):
            if request_context.maintain_gateway_history_repairs(limit=4) == 0:
                break

        # 修复完成后再次核验准备就绪，且读到的会话正文已包含补交消息
        rev_after = reopened_store.messages.history_revision(thread.thread_id)
        ctx_after = SimpleNamespace(
            thread_id=thread.thread_id,
            history_revision=rev_after,
            history_repair_progress={},
            learning_source=None,
        )
        ready = request_history.verify_gateway_history_preparation(agent, req, ctx_after)
        assert ready["status"] == "ready"
        rows = reopened_store.messages.recent(thread.thread_id, limit=10)
        assert [r.content for r in rows] == ["重启前的提问", "重启前未补交的回复"]
    finally:
        kept_files.close_connections()


@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_append_once_existing_row_backfills_missing_thread_activity_without_overwriting_newer(
    tmp_path: Path, kind: str
) -> None:
    """⑥ append_once 命中已有行时幂等补全缺失的会话活动，且绝不覆盖更新的活动。"""
    _owner_root, conv_root, _compact_str = _make_owner_conv(tmp_path, kind)
    store = ConversationStore(conv_root, initialize=False)
    try:
        thread = store.threads.create(canonical_user_id="u-backfill")
        req_old = {
            "thread_id": thread.thread_id,
            "role": "user",
            "content": "首条幂等消息",
            "now": 2000.0,
            "metadata": {"conversation_request_id": "req-old"},
        }
        first = store.messages.append_once(req_old, dedupe_key="dk-backfill-1")

        # 模拟正文落盘后、线程活动尚未更新就崩溃的状态
        store.threads.write(
            replace(thread, updated_at=1000.0, last_user_message_id="", last_user_request_id="")
        )
        stale = store.threads.require(thread.thread_id)
        assert stale.updated_at == 1000.0 and stale.last_user_message_id == "" and stale.last_user_request_id == ""

        # 再次调用 append_once 命中已有行：应补全 updated_at / last_user_message_id / last_user_request_id
        hit = store.messages.append_once(req_old, dedupe_key="dk-backfill-1")
        assert hit.message_id == first.message_id
        backfilled = store.threads.require(thread.thread_id)
        assert backfilled.updated_at >= first.created_at
        assert backfilled.last_user_message_id == first.message_id
        assert backfilled.last_user_request_id == "req-old"

        # 之后又来了一条更新的用户消息
        newer = store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": "user",
                "content": "更新的一条",
                "now": 3000.0,
                "metadata": {"conversation_request_id": "req-newer"},
            }
        )
        # 重放旧 dedupe_key：绝不能把更新的会话活动覆盖回旧值
        hit_again = store.messages.append_once(req_old, dedupe_key="dk-backfill-1")
        assert hit_again.message_id == first.message_id
        after_old_replay = store.threads.require(thread.thread_id)
        assert after_old_replay.updated_at == 3000.0
        assert after_old_replay.last_user_message_id == newer.message_id
        assert after_old_replay.last_user_request_id == "req-newer"
    finally:
        kept_files.close_connections()


@pytest.mark.parametrize("kind", ["local", "feishu"])
def test_append_and_thread_update_commit_in_single_transaction_and_cleanup_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """⑦ 追加正文与更新会话同事务一次提交，且 _THREAD_OVERLAYS_LOCK 与 _RuntimeDedupeAdapter 已移除。"""
    assert not hasattr(store_threads, "_THREAD_OVERLAYS_LOCK")
    assert not hasattr(message_scan, "_RuntimeDedupeAdapter")

    _owner_root, conv_root, _compact_str = _make_owner_conv(tmp_path, kind)
    store = ConversationStore(conv_root, initialize=False)
    try:
        thread = store.threads.create(canonical_user_id="u-single-tx")
        # 预热一次使 owner dedupe 标记就绪
        store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "warmup"})

        commits = 0
        orig_tx = kept_files.transaction

        @contextmanager
        def counting_tx(root: Path, *, scope: str = "gateway", durable: bool = False, wait_ms: int | None = None):
            nonlocal commits
            db_key = str(kept_files.db_path_for_root(Path(root), scope))  # type: ignore[arg-type]
            outermost = kept_files._LOCAL.txn_depth.get(db_key, 0) == 0
            with orig_tx(root, scope=scope, durable=durable, wait_ms=wait_ms) as conn:  # type: ignore[arg-type]
                yield conn
            if outermost:
                commits += 1

        monkeypatch.setattr(kept_files, "transaction", counting_tx)

        # user append: 1 次提交
        commits = 0
        u_entry = store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": "user",
                "content": "单事务用户消息",
                "metadata": {"conversation_request_id": "req-tx-1"},
            }
        )
        assert commits == 1
        assert kept_json(store.storage.thread_path(thread.thread_id))["last_user_message_id"] == u_entry.message_id

        # assistant append: 1 次提交
        commits = 0
        store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": "单事务助手消息"})
        assert commits == 1

        # append_once 新插入: 1 次提交
        commits = 0
        o_entry = store.messages.append_once(
            {
                "thread_id": thread.thread_id,
                "role": "user",
                "content": "单事务幂等消息",
                "metadata": {"conversation_request_id": "req-tx-2"},
            },
            dedupe_key="dk-single-tx",
        )
        assert commits == 1
        assert kept_json(store.storage.thread_path(thread.thread_id))["last_user_message_id"] == o_entry.message_id
    finally:
        kept_files.close_connections()
