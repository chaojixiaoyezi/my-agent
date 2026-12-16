"""逐库记录切换前的完整代际头；只供域激活和完成反向导出后的最后一步使用。"""

from __future__ import annotations

import json
from pathlib import Path

from ..common.strict_json import load_strict_json
from .repository import RuntimeRepository
from .schema import (
    RUNTIME_DB_SCHEMA_GENERATION_STORAGE,
    TOOL_RESULT_BLOB_GENERATION_OWNER_KEY,
    TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY,
    has_live_tool_result_blobs,
)

_STORAGE_PRIOR_KEY = "storage_layout_prior_headers.v1"
EXPORT_TOKEN_KEY = "storage_layout_export.v1"
_HEADER_KEYS = ("schema_generation", TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY)
_STORAGE_GENERATION = str(RUNTIME_DB_SCHEMA_GENERATION_STORAGE)


def _state(conn):
    """只读四个确定的键；不存在与文本值（包括 blob 的 absent 标记）分开保存。"""
    rows = dict(conn.execute(
        "SELECT key, value FROM metadata WHERE key IN (?, ?, ?, ?)",
        (*_HEADER_KEYS, _STORAGE_PRIOR_KEY),
    ))
    return {key: rows.get(key) for key in _HEADER_KEYS}, rows.get(_STORAGE_PRIOR_KEY)


def _checked_prior(headers):
    if (not isinstance(headers, dict) or headers.keys() != set(_HEADER_KEYS)
            or any(value is not None and not isinstance(value, str) for value in headers.values())
            or headers["schema_generation"] not in (None, "0", "1", "2")):
        raise ValueError("STORAGE_FENCE_INVALID_PRIOR: 原代际记录不完整，保留当前布局，等待恢复。")
    return headers


def storage_headers(conn):
    """当前旧代头，或第三代记录的原始头；不接受推测值。"""
    headers, record = _state(conn)
    if headers["schema_generation"] == _STORAGE_GENERATION:
        if not isinstance(record, str):
            raise ValueError("STORAGE_FENCE_MISSING_PRIOR")
        return _checked_prior(load_strict_json(record)), True
    if record is not None:
        raise ValueError("STORAGE_FENCE_STALE_PRIOR")
    return _checked_prior(headers), False


def _transition(db_path: Path, *, restore: bool, export_token=None, expected_prior=None) -> bool:
    # transaction 使用独立物理连接和 RuntimeWriteFence。既有库模式不建库、不跑迁移。
    with RuntimeRepository(db_path, existing_only=True).transaction() as conn:
        before = _state(conn)
        conn.execute("BEGIN IMMEDIATE")
        headers, record = _state(conn)
        if restore:
            marker = conn.execute("SELECT value FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()
            marker = tuple(marker) if marker is not None else None
            if marker != ((export_token,) if export_token is not None else None):
                raise RuntimeError("STORAGE_FENCE_EXPORT_CONFLICT: 导出批次不符，需核对原批次。")
            if export_token is not None:
                if not export_token or storage_headers(conn) != (expected_prior, True):
                    raise RuntimeError("STORAGE_FENCE_HEADER_CHANGED: 导出时记录的原代际已变化。")
                conn.execute("DELETE FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,))
        # 栅栏可能在首写时接管无标记的旧 blob；不得把接管后的值当成切换前的原值。
        if (headers, record) != before:
            raise RuntimeError("STORAGE_FENCE_HEADER_CHANGED: 代际已变化，撤销本次操作，待稳定后重试。")
        if headers["schema_generation"] == _STORAGE_GENERATION:
            if not isinstance(record, str):
                raise ValueError("STORAGE_FENCE_MISSING_PRIOR: 缺少原代际记录，不能回退。")
            prior = _checked_prior(load_strict_json(record))
            if not restore:
                return False
            if prior["schema_generation"] != "2" and has_live_tool_result_blobs(conn):
                raise RuntimeError("STORAGE_FENCE_EXPORT_REQUIRED: 仍有外置工具结果，需先完成反向导出。")
            for key, value in prior.items():
                if value is None:
                    conn.execute("DELETE FROM metadata WHERE key=?", (key,))
                else:
                    conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                 (key, value))
            conn.execute("DELETE FROM metadata WHERE key=?", (_STORAGE_PRIOR_KEY,))
        else:
            _checked_prior(headers)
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
