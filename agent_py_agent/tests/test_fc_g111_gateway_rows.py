"""g111: 网关十类小文件入库、chunks 流式文件与终态回收、pending 索引、保留期与量化验证。"""
from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import (
    inbox_fairness,
    progress_reader,
    recovery_pending_index,
    request_audit_records,
    request_ready_index,
    runtime_file_retention,
    stream_writer,
    terminal_closeout_intent,
)
from agent_py_agent.agent.gateway_parts import (
    io as gw_io,
)
from agent_py_agent.agent.gateway_parts import (
    paths as gw_paths,
)
from agent_py_agent.agent.plugin_host import requests as plugin_requests
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES


def _make_request_payload(request_id: str, *, state: str = "queued", owner_id: str = "owner-1") -> dict:
    return {
        "id": request_id,
        "request_id": request_id,
        "kind": "ask",
        "goal": f"goal-{request_id}",
        "state": state,
        "owner_id": owner_id,
        "thread_id": "thread-1",
        "session_id": "session-1",
        "execution_attempt_id": f"attempt-{request_id}",
        "created_at": 1700000000.0,
        "updated_at": 1700000001.0,
    }


def test_all_ten_gateway_families_pending_index_and_move_changes(tmp_path):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    try:
        gateway_fams = [f for f in FAMILIES.values() if f.scope == "gateway"]
        assert len(gateway_fams) >= 10

        # pending 判定与部分索引查询
        receipt_pending = root / "input_receipts" / "req-p1.json"
        receipt_done = root / "input_receipts" / "req-d1.json"
        kept_files.write(receipt_pending, json.dumps({"request_id": "req-p1", "state": "queued"}).encode("utf-8"))
        kept_files.write(receipt_done, json.dumps({"request_id": "req-d1", "state": "consumed"}).encode("utf-8"))

        counts = kept_files.pending_counts(root)
        assert counts.get("gateway_input_receipt") == 1
        page = kept_files.pending_page(root, "gateway_input_receipt", limit=10)
        assert [name for name, _m, _r, _b in page] == ["req-p1.json"]
        rev = page[0][2]

        # CAS 翻转 pending 标志与删除
        assert kept_files.set_pending_cas(receipt_pending, 0, expected_revision=rev + 999) is False
        assert kept_files.set_pending_cas(receipt_pending, 0, expected_revision=rev) is True
        assert kept_files.pending_counts(root).get("gateway_input_receipt", 0) == 0

        # move 同时递增源类与目标类的 changes
        src = root / "requests" / "pending" / "req-m1.json"
        dst = root / "requests" / "processing" / "req-m1.json"
        kept_files.write(src, json.dumps(_make_request_payload("req-m1", state="pending")).encode("utf-8"))
        before_src = kept_files.change_token(src.parent)
        before_dst = kept_files.change_token(dst.parent)
        kept_files.move(src, dst)
        after_src = kept_files.change_token(src.parent)
        after_dst = kept_files.change_token(dst.parent)
        assert after_src == before_src + 1
        assert after_dst == before_dst + 1
        assert not kept_files.exists(src)
        assert kept_files.exists(dst)
        assert kept_files.delete_row_cas(dst, expected_revision=kept_files.stat_file(dst).revision) is True
        assert not kept_files.exists(dst)
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_chunks_streaming_cross_process_resume_large_and_closeout_ingest(tmp_path):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    paths = gw_paths.gateway_paths_from_root(root)
    req_id = "req-stream-large"
    proc_req = paths.processing / f"{req_id}.json"
    proc_chunks = paths.processing / f"{req_id}.chunks.jsonl"
    done_req = paths.done / f"{req_id}.json"
    done_chunks = paths.done / f"{req_id}.chunks.jsonl"
    resp_path = paths.responses / f"{req_id}.json"
    try:
        gw_io.write_json_file_atomic(proc_req, _make_request_payload(req_id, state="processing"))
        stream_writer.open_chunk_stream(proc_chunks)
        stream_writer.write_chunk_event(proc_chunks, {"type": "text", "text": "hello "})
        stream_writer.write_chunk_event(proc_chunks, {"type": "text", "text": "world"})

        # 流式期间文件存在、无 .lock 伴随文件
        assert proc_chunks.is_file()
        assert not (paths.processing / f"{req_id}.chunks.jsonl.lock").exists()

        # 另一个进程按字节偏移读取（模拟跨进程 CLI / client 续读）
        reader_script = """
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
data = p.read_bytes()
lines = [json.loads(line) for line in data.splitlines() if line.strip()]
print(json.dumps({"offset": len(data), "count": len(lines), "texts": [l["text"] for l in lines]}))
"""
        proc = subprocess.run(
            [sys.executable, "-c", reader_script, str(proc_chunks)],
            capture_output=True,
            text=True,
            check=True,
        )
        first_read = json.loads(proc.stdout)
        assert first_read["count"] == 2
        assert first_read["texts"] == ["hello ", "world"]
        resume_offset = int(first_read["offset"])

        # 断开重连后写入超过 8 MiB 的长输出，按旧偏移续读
        big_piece = "X" * (128 * 1024)
        for _ in range(66):  # > 8.25 MiB
            stream_writer.write_chunk_event(proc_chunks, {"type": "text", "text": big_piece})
        stream_writer.close_chunk_stream(proc_chunks)
        assert proc_chunks.stat().st_size > 8 * 1024 * 1024

        with proc_chunks.open("rb") as fh:
            fh.seek(resume_offset)
            resumed_lines = [json.loads(line) for line in fh.read().splitlines() if line.strip()]
        assert len(resumed_lines) == 66
        assert resumed_lines[0]["text"] == big_piece

        # 终态提交：把整段 chunks.jsonl 吞入 kept_files 并在 after_commit 删掉松散文件
        raw_chunks = proc_chunks.read_bytes()
        with kept_files.transaction(root, scope="gateway", durable=True):
            kept_files.write(done_chunks, raw_chunks)
            kept_files.write(resp_path, json.dumps({"request_id": req_id, "ok": True}).encode("utf-8"))
            kept_files.move(proc_req, done_req)
            kept_files.after_commit(root, lambda p=proc_chunks: p.unlink(missing_ok=True), scope="gateway")

        assert not proc_chunks.exists()
        assert kept_files.read(done_chunks) == raw_chunks
        assert kept_files.exists(done_req)
        assert not kept_files.exists(proc_req)
        # 终态后仍可通过 progress_reader 从库里读到完整 chunks
        reloaded_chunks, _ = progress_reader.read_progress_lines(done_chunks, 0, limit=200)
        assert len(reloaded_chunks) == 68
    finally:
        stream_writer.close_all_chunk_streams(root)
        kept_files.close_connections(root, scope="gateway")


def test_chunks_mid_reply_kill_9_preserves_stream_file_for_resume(tmp_path):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    kept_files.close_connections(root, scope="gateway")
    proc_chunks = root / "requests" / "processing" / "req-kill9.chunks.jsonl"

    kill_script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts import stream_writer
from agent_py_agent.agent.user_space import kept_files

root = Path(sys.argv[1])
kept_files.enable_root(root, scope="gateway")
chunk_path = root / "requests" / "processing" / "req-kill9.chunks.jsonl"
stream_writer.open_chunk_stream(chunk_path)
stream_writer.write_chunk_event(chunk_path, {"type": "text", "text": "part-1"})
stream_writer.write_chunk_event(chunk_path, {"type": "text", "text": "part-2"})
os._exit(99)
"""
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-c", kill_script, str(root)],
        cwd=repo_root,
        check=False,
    )
    assert proc.returncode == 99
    assert proc_chunks.is_file()
    lines = [json.loads(line) for line in proc_chunks.read_bytes().splitlines() if line.strip()]
    assert [line["text"] for line in lines] == ["part-1", "part-2"]


def test_closeout_enospc_rollback_preserves_processing_and_stream_file(tmp_path):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    paths = gw_paths.gateway_paths_from_root(root)
    req_id = "req-enospc"
    proc_req = paths.processing / f"{req_id}.json"
    proc_chunks = paths.processing / f"{req_id}.chunks.jsonl"
    done_req = paths.done / f"{req_id}.json"
    done_chunks = paths.done / f"{req_id}.chunks.jsonl"
    try:
        gw_io.write_json_file_atomic(proc_req, _make_request_payload(req_id, state="processing"))
        stream_writer.open_chunk_stream(proc_chunks)
        stream_writer.write_chunk_event(proc_chunks, {"type": "text", "text": "still-here"})
        stream_writer.close_chunk_stream(proc_chunks)

        with pytest.raises(OSError, match="No space left on device"):
            with kept_files.transaction(root, scope="gateway", durable=True):
                kept_files.write(done_chunks, proc_chunks.read_bytes())
                kept_files.move(proc_req, done_req)
                kept_files.after_commit(root, lambda p=proc_chunks: p.unlink(missing_ok=True), scope="gateway")
                raise OSError(28, "No space left on device")

        # 事务回滚：processing 仍在，done 不存在，松散 chunks 文件未被删
        assert kept_files.exists(proc_req)
        assert not kept_files.exists(done_req)
        assert not kept_files.exists(done_chunks)
        assert proc_chunks.is_file()
    finally:
        stream_writer.close_all_chunk_streams(root)
        kept_files.close_connections(root, scope="gateway")


def test_no_redundant_small_dbs_or_transition_locks_created(tmp_path):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    paths = gw_paths.gateway_paths_from_root(root)
    try:
        # 触发入箱准入、就绪索引、恢复待办索引与终态意图
        req_payload = _make_request_payload("req-fair-1", state="pending")
        req_path = paths.inbox / "req-fair-1.json"
        gw_io.write_json_file_atomic(req_path, req_payload)
        assert inbox_fairness.track_gateway_inbox_requeue(paths, req_payload) is True
        assert inbox_fairness.release_gateway_inbox(paths, "req-fair-1") is True

        ready_payload = _make_request_payload("req-ready-1", state="pending")
        ready_path = paths.inbox / "req-ready-1.json"
        gw_io.write_json_file_atomic(ready_path, ready_payload)
        with request_ready_index.pending_ready_change(ready_path, ready_payload):
            pass
        selection = request_ready_index.select_ready_requests(paths.inbox)
        assert len(selection.candidates) >= 1

        idx = recovery_pending_index.RecoveryPendingIndex(root)
        assert idx.page("receipt") == ()
        assert idx.page("terminal") == ()

        intent_req = {
            **_make_request_payload("req-intent-1", state="processing"),
            "status": "processing",
            "lease_epoch": 1,
            "lease_owner": "worker-1",
            "conversation_id": "conv-1",
        }
        intent_resp = {"id": "req-intent-1", "request_id": "req-intent-1", "status": "done", "answer": "ok"}
        terminal_closeout_intent.retain_terminal_closeout(paths, intent_req, intent_resp)
        assert terminal_closeout_intent.read_terminal_closeout(paths, intent_req) is not None
        terminal_closeout_intent.reap_terminal_closeout(paths, intent_req)

        # 三个旧小库与松散目录、锁文件均不应存在
        assert not (root / "inbox-admission.sqlite3").exists()
        assert not (root / "recovery_pending.sqlite3").exists()
        assert not (root / "request-ready.sqlite3").exists()
        assert not (root / "terminal_closeout_intents").exists()
        assert list(root.rglob("*.transition.lock")) == []
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_plugin_host_audit_and_retention_read_and_purge_kept_files(tmp_path):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    paths = gw_paths.gateway_paths_from_root(root)
    try:
        # 1. plugin_host/requests.py 读库行
        req_done = paths.done / "req-plug-1.json"
        payload = _make_request_payload("req-plug-1", state="done", owner_id="owner-1")
        kept_files.write(req_done, json.dumps(payload).encode("utf-8"))
        record = plugin_requests._read_record(paths, ("requests", "done", "req-plug-1.json"))
        assert record is not None
        assert record["id"] == "req-plug-1"

        # 2. request_audit_records.py 读库行
        canon, _stamp, _source = request_audit_records._canonical_payload(paths, "req-plug-1")
        assert canon is not None and canon.get("id") == "req-plug-1"

        # 3. 7 天保留期清理：旧终态被清，新终态与 processing/pending 保留，不建 archive/terminal-segments.sqlite3
        old_ns = int((time.time() - 10 * 86400) * 1_000_000_000)
        fresh_ns = int(time.time() * 1_000_000_000)
        old_done = paths.done / "req-old-1.json"
        fresh_done = paths.done / "req-fresh-1.json"
        old_proc = paths.processing / "req-old-proc.json"
        kept_files.write(old_done, json.dumps(_make_request_payload("req-old-1", state="done")).encode("utf-8"), mtime_ns=old_ns)
        kept_files.write(fresh_done, json.dumps(_make_request_payload("req-fresh-1", state="done")).encode("utf-8"), mtime_ns=fresh_ns)
        kept_files.write(old_proc, json.dumps(_make_request_payload("req-old-proc", state="processing")).encode("utf-8"), mtime_ns=old_ns)

        runtime_file_retention.compact_legacy_gateway_terminal_slice(
            paths,
            max_entries=50,
            unlink_grace_seconds=7 * 86400,
            now=time.time(),
        )
        assert not kept_files.exists(old_done)
        assert kept_files.exists(fresh_done)
        assert kept_files.exists(old_proc)
        assert not (root / "archive" / "terminal-segments.sqlite3").exists()
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_export_all_roundtrip_requests_chunks_and_responses(tmp_path):
    root = tmp_path / "gw"
    exported = tmp_path / "exported_gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    paths = gw_paths.gateway_paths_from_root(root)
    try:
        done_req = paths.done / "req-exp-1.json"
        done_chunks = paths.done / "req-exp-1.chunks.jsonl"
        resp = paths.responses / "req-exp-1.json"
        req_bytes = json.dumps(_make_request_payload("req-exp-1", state="done"), sort_keys=True).encode("utf-8")
        chunk_bytes = b'{"type":"text","text":"answer"}\n'
        resp_bytes = json.dumps({"request_id": "req-exp-1", "reply": "answer"}, sort_keys=True).encode("utf-8")
        kept_files.write(done_req, req_bytes)
        kept_files.write(done_chunks, chunk_bytes)
        kept_files.write(resp, resp_bytes)

        written = kept_files.export_all(root, scope="gateway", target_root=exported)
        assert len(written) == 3
        assert (exported / "requests" / "done" / "req-exp-1.json").read_bytes() == req_bytes
        assert (exported / "requests" / "done" / "req-exp-1.chunks.jsonl").read_bytes() == chunk_bytes
        assert (exported / "responses" / "req-exp-1.json").read_bytes() == resp_bytes
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_single_question_lifecycle_zero_files_and_commit_and_syscall_budgets(tmp_path, monkeypatch):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    paths = gw_paths.gateway_paths_from_root(root)
    req_id = "req-budget-1"
    try:
        # 预热连接
        _ = kept_files.pending_counts(root)

        before_files = {
            p for p in root.rglob("*")
            if p.is_file() and not p.name.startswith("gateway_state.sqlite3")
        }

        gw_calls = {"count": 0}
        commits = {"count": 0}
        root_str = str(root.resolve())

        def _is_gw_path(arg) -> bool:
            try:
                s = os.fspath(arg)
                if isinstance(s, bytes):
                    s = s.decode("utf-8", errors="ignore")
                return root_str in s
            except TypeError:
                return False

        real_open = builtins.open
        real_os_open = os.open
        real_lstat = os.lstat
        real_stat = os.stat
        real_tx = kept_files.transaction

        def counted_open(file, *args, **kwargs):
            if _is_gw_path(file):
                gw_calls["count"] += 1
            return real_open(file, *args, **kwargs)

        def counted_os_open(path, *args, **kwargs):
            if _is_gw_path(path):
                gw_calls["count"] += 1
            return real_os_open(path, *args, **kwargs)

        def counted_lstat(path, *args, **kwargs):
            if _is_gw_path(path):
                gw_calls["count"] += 1
            return real_lstat(path, *args, **kwargs)

        def counted_stat(path, *args, **kwargs):
            if _is_gw_path(path):
                gw_calls["count"] += 1
            return real_stat(path, *args, **kwargs)

        tx_depth = {"n": 0}

        @contextmanager
        def counted_tx(r, *, scope="gateway", durable=None):
            tx_depth["n"] += 1
            try:
                with real_tx(r, scope=scope, durable=durable) as conn:
                    yield conn
            finally:
                tx_depth["n"] -= 1
            if tx_depth["n"] == 0:
                commits["count"] += 1

        monkeypatch.setattr(builtins, "open", counted_open)
        monkeypatch.setattr(os, "open", counted_os_open)
        monkeypatch.setattr(os, "lstat", counted_lstat)
        monkeypatch.setattr(os, "stat", counted_stat)
        monkeypatch.setattr(kept_files, "transaction", counted_tx)

        # Commit 1: 入队 (input_receipt + requests/pending)
        with kept_files.transaction(root, scope="gateway", durable=True):
            kept_files.write(
                root / "input_receipts" / f"{req_id}.json",
                json.dumps({"request_id": req_id, "state": "queued"}).encode("utf-8"),
            )
            kept_files.write(
                paths.inbox / f"{req_id}.json",
                json.dumps(_make_request_payload(req_id, state="pending")).encode("utf-8"),
            )

        # Commit 2: 认领 (pending -> processing)
        with kept_files.transaction(root, scope="gateway"):
            kept_files.move(paths.inbox / f"{req_id}.json", paths.processing / f"{req_id}.json")

        # 流式写 chunks（不走库提交，单句柄直写）
        proc_chunks = paths.processing / f"{req_id}.chunks.jsonl"
        stream_writer.open_chunk_stream(proc_chunks)
        for idx in range(5):
            stream_writer.write_chunk_event(proc_chunks, {"type": "text", "text": f"tok-{idx}"})
        stream_writer.close_chunk_stream(proc_chunks)

        # Commit 3: 终态结算 (processing -> done + chunks 入库 + response + receipt consumed + after_commit 删松散 chunks)
        raw_chunks = proc_chunks.read_bytes()
        with kept_files.transaction(root, scope="gateway", durable=True):
            kept_files.write(paths.done / f"{req_id}.chunks.jsonl", raw_chunks)
            kept_files.write(paths.responses / f"{req_id}.json", json.dumps({"request_id": req_id, "ok": True}).encode("utf-8"))
            kept_files.write(
                root / "input_receipts" / f"{req_id}.json",
                json.dumps({"request_id": req_id, "state": "consumed"}).encode("utf-8"),
            )
            kept_files.move(paths.processing / f"{req_id}.json", paths.done / f"{req_id}.json")
            kept_files.after_commit(root, lambda p=proc_chunks: p.unlink(missing_ok=True), scope="gateway")

        after_files = {
            p for p in root.rglob("*")
            if p.is_file() and not p.name.startswith("gateway_state.sqlite3")
        }
        assert (after_files - before_files) == set()
        assert commits["count"] <= 4
        assert gw_calls["count"] <= 60
    finally:
        stream_writer.close_all_chunk_streams(root)
        kept_files.close_connections(root, scope="gateway")
