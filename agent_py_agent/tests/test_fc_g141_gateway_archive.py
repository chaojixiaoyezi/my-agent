"""G141 网关记录满 7 天归档封存、CAS 删行、索引性能与 1208 导出回归测试。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import ExitStack

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention as archive
from agent_py_agent.agent.gateway_parts import runtime_file_retention as runtime_retention
from agent_py_agent.agent.gateway_parts.io import (
    gateway_lock_retirement_scope,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import (
    _terminal_gateway_request_payload,
    gateway_terminal_projection_folder,
    mark_gateway_terminal_projection_complete,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import kept_export
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact


def _seed_settled_request(
    paths,
    key: str,
    *,
    ended_at: float,
    settlement_pending: bool = False,
    with_input_receipt: bool = True,
    with_chunk: bool = True,
    sealed_chunk_replay: bool = True,
):
    response = {
        "id": key,
        "ok": True,
        "status": "done",
        "ended_at": ended_at,
        "output": f"answer-{key}",
    }
    submitted = {"id": key, "user_id": "u-g141", "prompt": f"hello-{key}"}
    if sealed_chunk_replay:
        submitted.update(GatewayAskExecutionOptions(sealed_chunk_replay=True).to_payload())
    payload = _terminal_gateway_request_payload(key, submitted, response)
    write_json_file_atomic(paths.terminal / f"{key}.json", payload)
    folder = gateway_terminal_projection_folder(paths, response)
    write_json_file_atomic(folder / f"{key}.json", payload)
    write_json_file_atomic(paths.responses / f"{key}.json", response)
    mark_gateway_terminal_projection_complete(paths, key, response, settlement_pending=settlement_pending)
    chunk_bytes = b'{"event":"delta","text":"chunk-line"}\n'
    if with_chunk:
        kept_files.write(folder / f"{key}.chunks.jsonl", chunk_bytes, mtime_ns=int(ended_at * 1_000_000_000))
    input_receipt = None
    if with_input_receipt:
        input_receipt = {
            "request_id": key,
            "client_input_digest": f"digest-{key}",
            "client_message_id": f"msg-{key}",
            "state": "consumed",
            "updated_at": ended_at,
            "reconcile_error": "",
        }
        write_json_file_atomic(paths.root / "input_receipts" / f"{key}.json", input_receipt)
    return payload, response, input_receipt, chunk_bytes


def _enable_chunk_retirement(leases: ExitStack, paths) -> None:
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    lifecycle = leases.enter_context(standalone_lifecycle_guard(paths.root))
    assert leases.enter_context(gateway_lock_retirement_scope(paths, lifecycle))


@pytest.mark.parametrize("owner_rel", ["owners/local/main", "owners/providers/feishu/users/u-feishu"])
def test_local_and_feishu_aged_requests_seal_to_segment_and_remain_readable(tmp_path, owner_rel):
    """① 终端和飞书各一个请求满 7 天后行没了、分段里有、/result/<id> 读口还答得出。"""
    now = 1_800_000_000.0
    aged = now - 8 * 86400
    root = tmp_path / owner_rel / "workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)
    key = "req-aged-1"
    with ExitStack() as leases:
        _enable_chunk_retirement(leases, paths)
        payload, response, input_receipt, chunk_bytes = _seed_settled_request(paths, key, ended_at=aged)
        report = archive.seal_gateway_receipts_slice(
            paths, before=now - 7 * 86400, max_entries=16, max_ms=5000,
        )
    assert report["errors"] == []
    assert report["archived_requests"] == 1
    assert report["sealed_requests"] == 1
    assert report["complete"] is True
    # DB 行已全部删掉
    for path in (
        paths.terminal / f"{key}.json",
        paths.done / f"{key}.json",
        paths.responses / f"{key}.json",
        paths.root / "projection_state/terminal_complete" / f"{key}.json",
        paths.root / "input_receipts" / f"{key}.json",
        paths.done / f"{key}.chunks.jsonl",
    ):
        assert not kept_files.exists(path), f"row should be deleted: {path}"
    # 分段文件与定位库已落盘
    segments = list((paths.root / "archive").glob("receipts-seg-*.jsonl"))
    assert len(segments) == 1
    assert (paths.root / "archive" / "receipts-manifest.json").is_file()
    assert (paths.root / "archive" / "receipts-index.sqlite3").is_file()
    # /result/<id> 及全部原读口仍答得出
    assert archive.gateway_terminal_exists(paths, f"{key}.json") is True
    assert read_json_file(paths.terminal / f"{key}.json") == payload
    assert read_json_file(paths.responses / f"{key}.json") == response
    packed_ir = runtime_retention.lookup_runtime_file(paths, "input_receipts", f"{key}.json")
    assert packed_ir is not None and json.loads(packed_ir.read_bytes()) == input_receipt
    assert archive.lookup_sealed_receipt(paths, f"requests/done/{key}.chunks.jsonl") == chunk_bytes


def test_crash_after_segment_write_before_row_delete_is_idempotent(tmp_path, monkeypatch):
    """② 写完分段、删行之前被杀，再跑一次结果一样。"""
    now = 1_800_000_000.0
    aged = now - 8 * 86400
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)
    key = "req-crash-1"
    with ExitStack() as leases:
        _enable_chunk_retirement(leases, paths)
        payload, response, _, _ = _seed_settled_request(paths, key, ended_at=aged)
        real_delete = kept_files.delete_batch_cas

        def crash_delete(*args, **kwargs):
            raise RuntimeError("simulated_kill_before_row_delete")

        monkeypatch.setattr(kept_files, "delete_batch_cas", crash_delete)
        with pytest.raises(RuntimeError, match="simulated_kill_before_row_delete"):
            archive.seal_gateway_receipts_slice(paths, before=now - 7 * 86400, max_entries=16, max_ms=5000)

        # 分段已写完，行尚未删除
        assert len(list((paths.root / "archive").glob("receipts-seg-*.jsonl"))) == 1
        assert kept_files.exists(paths.terminal / f"{key}.json")

        # 恢复后再跑一次：不重复写段，清理掉全部行，读口结果一致
        monkeypatch.setattr(kept_files, "delete_batch_cas", real_delete)
        report = archive.seal_gateway_receipts_slice(paths, before=now - 7 * 86400, max_entries=16, max_ms=5000)

    assert report["errors"] == []
    assert report["archived_requests"] == 0
    assert report["sealed_requests"] == 1
    assert len(list((paths.root / "archive").glob("receipts-seg-*.jsonl"))) == 1
    assert not kept_files.exists(paths.terminal / f"{key}.json")
    assert not kept_files.exists(paths.responses / f"{key}.json")
    assert read_json_file(paths.terminal / f"{key}.json") == payload
    assert read_json_file(paths.responses / f"{key}.json") == response


def test_row_modified_during_packing_is_not_deleted_by_cas(tmp_path, monkeypatch):
    """③ 打包时行被改过的不删。"""
    now = 1_800_000_000.0
    aged = now - 8 * 86400
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)
    key = "req-cas-1"
    with ExitStack() as leases:
        _enable_chunk_retirement(leases, paths)
        _seed_settled_request(paths, key, ended_at=aged)
        real_publish = archive._publish_receipt_segment
        modified_response = {"id": key, "ok": True, "status": "done", "ended_at": aged, "output": "modified-mid-seal"}

        def publish_then_modify(*args, **kwargs):
            out = real_publish(*args, **kwargs)
            write_json_file_atomic(paths.responses / f"{key}.json", modified_response)
            return out

        monkeypatch.setattr(archive, "_publish_receipt_segment", publish_then_modify)
        report = archive.seal_gateway_receipts_slice(paths, before=now - 7 * 86400, max_entries=16, max_ms=5000)

    assert report["errors"] == []
    assert report["archived_requests"] == 1
    # 被并发修改过的 response 行版本已变化，CAS 必须保留它
    assert kept_files.exists(paths.responses / f"{key}.json")
    assert read_json_file(paths.responses / f"{key}.json") == modified_response
    # 未被修改的 terminal 行已安全删除
    assert not kept_files.exists(paths.terminal / f"{key}.json")


def test_young_and_unfinished_requests_are_untouched(tmp_path):
    """④ 没满 7 天和没结束的不动。"""
    now = 1_800_000_000.0
    aged = now - 8 * 86400
    young = now - 1 * 86400
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)

    # 1. 没满 7 天的已结束请求
    _seed_settled_request(paths, "req-young", ended_at=young)
    # 2. 满 7 天但结算未完成（settlement_pending=True）
    _seed_settled_request(paths, "req-unsettled", ended_at=aged, settlement_pending=True)
    # 3. 满 7 天但仍有 processing 活跃行
    _seed_settled_request(paths, "req-inflight", ended_at=aged)
    write_json_file_atomic(
        paths.processing / "req-inflight.json",
        {"id": "req-inflight", "status": "processing", "user_id": "u-g141", "prompt": "busy"},
    )
    # 4. 仍在 pending 队列中的未结束请求
    write_json_file_atomic(
        paths.inbox / "req-pending.json",
        {"id": "req-pending", "status": "pending", "user_id": "u-g141", "prompt": "wait"},
    )

    report = archive.seal_gateway_receipts_slice(paths, before=now - 7 * 86400, max_entries=32, max_ms=5000)
    assert report["errors"] == []
    assert report["archived_requests"] == 0
    assert report["sealed_requests"] == 0
    assert kept_files.exists(paths.terminal / "req-young.json")
    assert kept_files.exists(paths.terminal / "req-unsettled.json")
    assert kept_files.exists(paths.terminal / "req-inflight.json")
    assert kept_files.exists(paths.processing / "req-inflight.json")
    assert kept_files.exists(paths.inbox / "req-pending.json")


def _seed_bulk_rows(paths, *, total_rows: int, aged_count: int, now: float) -> None:
    aged_ts = now - 8 * 86400
    young_ts = now - 1 * 86400
    aged_ns = int(aged_ts * 1_000_000_000)
    young_ns = int(young_ts * 1_000_000_000)
    # 先写一条走正常初始化路径以建表建索引
    _seed_settled_request(paths, "aged-00000", ended_at=aged_ts, with_input_receipt=False, with_chunk=False)
    rows = []
    for idx in range(1, aged_count):
        key = f"aged-{idx:05d}"
        resp = {"id": key, "ok": True, "status": "done", "ended_at": aged_ts, "output": "ok"}
        term = _terminal_gateway_request_payload(key, {"id": key, "user_id": "u", "prompt": "p"}, resp)
        t_bytes = json.dumps(term, sort_keys=True, separators=(",", ":")).encode()
        r_bytes = json.dumps(resp, sort_keys=True, separators=(",", ":")).encode()
        marker = {
            "schema_version": "gateway_terminal_projection_complete.v1",
            "display_derivation_version": 1,
            "settlement_pending": False,
            "capability_closeout_pending": False,
            "request_id": key,
            "projection_folder": "done",
            "canonical_stamp": {"size": len(t_bytes), "mtime_ns": aged_ns},
            "projection_stamp": {"size": len(t_bytes), "mtime_ns": aged_ns},
            "response_stamp": {"size": len(r_bytes), "mtime_ns": aged_ns},
        }
        m_bytes = json.dumps(marker, sort_keys=True, separators=(",", ":")).encode()
        fname = f"{key}.json"
        rows.append(("gateway_request_terminal", fname, t_bytes, aged_ns, 1, 0))
        rows.append(("gateway_request_done", fname, t_bytes, aged_ns, 1, 0))
        rows.append(("gateway_response", fname, r_bytes, aged_ns, 1, 0))
        rows.append(("gateway_terminal_complete", fname, m_bytes, aged_ns, 1, 0))
    for idx in range(total_rows - aged_count):
        fname = f"young-{idx:05d}.json"
        rows.append(("gateway_request_terminal", fname, b'{"id":"y"}', young_ns, 1, 0))
    with kept_files.transaction(paths.root, scope="gateway", durable=False) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO kept_files(family, key, body, mtime_ns, revision, pending) VALUES (?,?,?,?,?,?)",
            rows,
        )


def test_ten_thousand_rows_sql_statement_count_does_not_grow_with_total(tmp_path):
    """⑤ 1 万行时一轮的语句数不随总数增长，且挑行查询走 idx_kept_files_family_mtime 索引。"""
    now = 1_800_000_000.0
    counts = {}
    for label, total in (("small", 50), ("large", 10_000)):
        root = tmp_path / label / "owners/local/main/workspace/runtime/services/gateway"
        root.mkdir(parents=True, mode=0o700)
        paths = gateway_paths_from_root(root)
        _seed_bulk_rows(paths, total_rows=total, aged_count=16, now=now)
        kept_files.close_connections(paths.root)

        sql_count = 0
        orig_borrow = kept_files._borrow_read_connection
        orig_tx = kept_files.transaction

        def _counting_trace(_stmt):
            nonlocal sql_count
            sql_count += 1

        from contextlib import contextmanager

        @contextmanager
        def traced_borrow(*args, **kwargs):
            with orig_borrow(*args, **kwargs) as conn:
                conn.set_trace_callback(_counting_trace)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        @contextmanager
        def traced_tx(*args, **kwargs):
            with orig_tx(*args, **kwargs) as conn:
                conn.set_trace_callback(_counting_trace)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        kept_files._borrow_read_connection = traced_borrow
        kept_files.transaction = traced_tx
        try:
            report = archive.seal_gateway_receipts_slice(
                paths, before=now - 7 * 86400, max_entries=16, max_ms=5000,
            )
        finally:
            kept_files._borrow_read_connection = orig_borrow
            kept_files.transaction = orig_tx

        assert report["errors"] == []
        assert report["sealed_requests"] == 16
        counts[label] = sql_count

        # 核验查询计划确实走 idx_kept_files_family_mtime
        if label == "large":
            db = sqlite3.connect(kept_files.db_path_for_root(paths.root, "gateway"))
            try:
                plan = db.execute(
                    f"EXPLAIN QUERY PLAN SELECT key, mtime_ns, revision FROM kept_files "
                    f"WHERE {kept_files._MTIME_INDEX_WHERE} AND family=? AND mtime_ns < ? "
                    f"ORDER BY mtime_ns, key LIMIT ?",
                    ("gateway_request_terminal", int((now - 7 * 86400) * 1_000_000_000), 17),
                ).fetchall()
            finally:
                db.close()
            plan_text = " ".join(str(row) for row in plan)
            assert "idx_kept_files_family_mtime" in plan_text, plan_text

    assert counts["large"] <= counts["small"] + 5, counts


def test_export_to_1208_after_sealing_preserves_segments_and_exports_live_rows(tmp_path):
    """⑥ 打包后导出回 1208 读得出：未归档行导出为散文件，已打包分段保持不动且可读。"""
    now = 1_800_000_000.0
    aged = now - 8 * 86400
    young = now - 1 * 86400
    root = tmp_path / "owners/local/main/workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)
    with ExitStack() as leases:
        _enable_chunk_retirement(leases, paths)
        aged_payload, aged_response, _, _ = _seed_settled_request(paths, "req-aged-exp", ended_at=aged)
        young_payload, young_response, _, _ = _seed_settled_request(paths, "req-young-exp", ended_at=young)
        report = archive.seal_gateway_receipts_slice(
            paths, before=now - 7 * 86400, max_entries=16, max_ms=5000,
        )
    assert report["sealed_requests"] == 1 and report["errors"] == []

    exported = kept_export.export_gateway(paths.root)
    assert exported
    # 仍在库里的未满 7 天记录已导出成 1208 散文件
    assert (paths.terminal / "req-young-exp.json").is_file()
    assert json.loads((paths.terminal / "req-young-exp.json").read_text()) == young_payload
    assert json.loads((paths.responses / "req-young-exp.json").read_text()) == young_response
    # 已归档分段未被破坏，仍可按 1208 读口读出
    assert not (paths.terminal / "req-aged-exp.json").exists()
    assert len(list((paths.root / "archive").glob("receipts-seg-*.jsonl"))) == 1
    assert read_json_file(paths.terminal / "req-aged-exp.json") == aged_payload
    assert read_json_file(paths.responses / "req-aged-exp.json") == aged_response
