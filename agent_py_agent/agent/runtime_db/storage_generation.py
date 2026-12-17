"""保存将来交还给旧布局的完整代际头；首次外置与引用行在同一事务内推进它。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import schema
from .repository import RuntimeRepository
from .schema import has_live_tool_result_blobs

_STORAGE_PRIOR_KEY = schema.STORAGE_LAYOUT_PRIOR_KEY
EXPORT_TOKEN_KEY = schema.STORAGE_LAYOUT_EXPORT_TOKEN_KEY
_STORAGE_GENERATION = str(schema.RUNTIME_DB_SCHEMA_GENERATION_STORAGE)
_BLOB_GENERATION = str(schema.RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS)
storage_headers = schema.storage_headers


def _transition(db_path: Path, *, restore: bool, export_token=None, expected_prior=None) -> bool:
    # transaction 使用独立物理连接和 RuntimeWriteFence。既有库模式不建库、不跑迁移。
    with RuntimeRepository(db_path, existing_only=True).transaction() as conn:
        before = schema.storage_header_state(conn)
        conn.execute("BEGIN IMMEDIATE")
        headers, record = schema.storage_header_state(conn)
        if restore:
            marker = conn.execute("SELECT value FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()
            marker = tuple(marker) if marker is not None else None
            if marker != ((export_token,) if export_token is not None else None):
                raise RuntimeError("STORAGE_FENCE_EXPORT_CONFLICT: 导出批次不符，需核对原批次。")
            if export_token is not None:
                if not export_token or storage_headers(conn) != (expected_prior, True):
                    raise RuntimeError("STORAGE_FENCE_HEADER_CHANGED: 导出时记录的原代际已变化。")
        # 栅栏可能在首写时接管无标记的旧 blob；不得把接管后的值当成切换前的原值。
        if (headers, record) != before:
            raise RuntimeError("STORAGE_FENCE_HEADER_CHANGED: 代际已变化，撤销本次操作，待稳定后重试。")
        if headers["schema_generation"] == _STORAGE_GENERATION:
            prior = schema.recorded_storage_prior(record)
            if not restore:
                return False
            needs_blob = prior["schema_generation"] != _BLOB_GENERATION and has_live_tool_result_blobs(conn)
            # 旧版漏记的首写只由已核实批次、冻结前像的导出者补记；交还和消费票仍同事务。
            if needs_blob and isinstance(export_token, str) and re.fullmatch("[0-9a-f]{64}", export_token):
                prior = schema.save_storage_blob_prior(conn, record, prior)
            if needs_blob and prior["schema_generation"] != _BLOB_GENERATION:
                raise RuntimeError("STORAGE_FENCE_EXPORT_REQUIRED: 仍有外置工具结果，需先完成反向导出。")
            if export_token is not None:
                conn.execute("DELETE FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,))
            for key, value in prior.items():
                if value is None:
                    conn.execute("DELETE FROM metadata WHERE key=?", (key,))
                else:
                    conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                 (key, value))
            conn.execute("DELETE FROM metadata WHERE key=?", (_STORAGE_PRIOR_KEY,))
        else:
            schema.checked_storage_prior(headers)
            if record is not None:
                raise ValueError("STORAGE_FENCE_STALE_PRIOR: 切换记录与当前代际不符，保留原值，等待恢复。")
            if restore:
                return False
            conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                         (_STORAGE_PRIOR_KEY, json.dumps(headers, sort_keys=True)))
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES ('schema_generation', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_STORAGE_GENERATION,),
            )
        return True


def raise_storage_generation(db_path: Path) -> bool:
    """仅在部署门及域门均通过后调用；返回这次是否升代。不随创建、读取、启动触发。"""
    return _transition(db_path, restore=False)


def restore_storage_generation(db_path: Path, *, export_token: str | None = None, expected_prior=None) -> bool:
    """仅在所有域已导回后调用；返回这次是否复原。不能替代导出或排空旧进程。"""
    return _transition(db_path, restore=True, export_token=export_token, expected_prior=expected_prior)
