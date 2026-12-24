"""从既有规范导出和确认终态有界重建 Gateway 历史投影。"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from ..common.nofollow_fs import open_readonly_file_beneath
from .recovery_pending_index import directory_page

_RESTORE_KEY = "history_restore.v1"
_FRAGMENT_TABLE = "history_restore_fragments"
_EXPORT_NAME = re.compile(r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[a-f0-9]{64})\.jsonl")
_TERMINAL_NAME = re.compile(r"[a-zA-Z0-9_-]+\.json")
# 每次增量恢复历史索引可读取的来源数据字节预算。
_BYTE_LIMIT = 256 * 1024
# 每次增量恢复历史索引可访问的分段文件数上限。
_FILE_LIMIT = 16


def history_restore_supported() -> bool:
    return sys.platform == "darwin" or sys.platform.startswith("linux")


def _advance_source(cursor):
    cursor.clear()
    cursor.update(stage=1, cookie="", names=[])


def _advance_terminal(cursor):
    cursor.clear()
    cursor.update(stage=2, cookie="", names=[])


def _next_source_page(index, cursor) -> bool:
    from ..user_space import kept_files

    stage = cursor["stage"]
    directory = index.paths.root / "history_segments" if stage == 0 else index.paths.terminal
    mask = _EXPORT_NAME if stage == 0 else _TERMINAL_NAME
    if stage == 1 and kept_files.active_dir(directory, for_write=False) is not None:
        names, cookie, eof = kept_files.listing_page(directory, "*.json", after=cursor["cookie"], limit=_FILE_LIMIT)
    else:
        try:
            names, cookie, eof = directory_page(directory, cursor["cookie"])
        except FileNotFoundError:
            names, cookie, eof = (), "", True
    cursor["cookie"] = cookie
    cursor["names"] = [name for name in names if mask.fullmatch(name)]
    cursor["eof"] = eof
    return bool(names) or not eof


def _read_segment_rows(index, conn, cursor, name, cutoff, byte_limit):

    try:
        descriptor = open_readonly_file_beneath(index.paths.root, ("history_segments", name))
    except FileNotFoundError:
        conn.execute(f"DELETE FROM {_FRAGMENT_TABLE}")
        return 0, 0, True
    consumed = rows = 0
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        identity = f"{info.st_dev}:{info.st_ino}"
        offset = cursor.get("offset", 0)
        if identity != cursor.get("file_identity") or offset > info.st_size:
            conn.execute(f"DELETE FROM {_FRAGMENT_TABLE}")
            offset = 0
        cursor["file_identity"] = identity
        stream.seek(offset)
        while consumed < byte_limit and rows < 128:
            start = stream.tell()
            content = stream.readline(byte_limit - consumed)
            if not content:
                break
            consumed += len(content)
            if not content.endswith(b"\n"):
                # 每片只追加一次原字节；整行结束前不解释中间片段。
                conn.execute(f"INSERT INTO {_FRAGMENT_TABLE} (body) VALUES (?)", (content,))
                continue
            rows += 1
            previous = conn.execute(f"SELECT body FROM {_FRAGMENT_TABLE} ORDER BY rowid").fetchall()
            if previous:
                start -= sum(len(row[0]) for row in previous)
                content = b"".join([*(bytes(row[0]) for row in previous), content])
                conn.execute(f"DELETE FROM {_FRAGMENT_TABLE}")
            try:
                payload = json.loads(content)
            except (UnicodeDecodeError, ValueError):
                cursor["invalid_rows"] = cursor.get("invalid_rows", 0) + 1
                continue
            if isinstance(payload, dict):
                index._restore_export_row(conn, name, start, payload, cutoff=cutoff)
            else:
                cursor["invalid_rows"] = cursor.get("invalid_rows", 0) + 1
        cursor["offset"] = stream.tell()
        complete = cursor["offset"] >= info.st_size
        if complete:
            if conn.execute(f"SELECT 1 FROM {_FRAGMENT_TABLE} LIMIT 1").fetchone():
                cursor["invalid_rows"] = cursor.get("invalid_rows", 0) + 1
            conn.execute(f"DELETE FROM {_FRAGMENT_TABLE}")
    return consumed, rows, complete


def restore_history_slice(index, conn, *, cutoff=None) -> dict:
    """目录 cookie、文件 offset 与投影行同事务提交。热 append 不调用。"""
    if not history_restore_supported():
        return {"items": 0, "bytes": 0, "complete": True, "coverage": "unsupported_platform"}
    encoded = index._meta(conn, _RESTORE_KEY)
    cursor = json.loads(encoded) if encoded else {"stage": 0, "cookie": "", "names": []}
    if cursor["stage"] >= 2:
        return {"items": 0, "bytes": 0, "complete": True, "invalid_rows": cursor.get("invalid_rows", 0)}
    conn.execute(f"CREATE TABLE IF NOT EXISTS {_FRAGMENT_TABLE} (body BLOB NOT NULL)")
    items = byte_count = scanned = 0
    offsets = {}
    while scanned < _FILE_LIMIT and byte_count < _BYTE_LIMIT and cursor["stage"] < 2:
        if not cursor["names"]:
            if cursor.get("eof") or not _next_source_page(index, cursor):
                invalid_rows = cursor.get("invalid_rows", 0)
                (_advance_source if cursor["stage"] == 0 else _advance_terminal)(cursor)
                cursor["invalid_rows"] = invalid_rows
                continue
            if not cursor["names"]:
                break
        name = cursor["names"][0]
        scanned += 1
        if cursor["stage"] == 0:
            used, restored, complete = _read_segment_rows(index, conn, cursor, name, cutoff, _BYTE_LIMIT - byte_count)
            items += restored
            byte_count += used
            if not complete:
                break
            cursor.pop("file_identity", None)
            cursor.pop("offset", None)
        else:
            from .response_renderer import read_gateway_terminal_envelope_report

            path = index.paths.terminal / name
            report = read_gateway_terminal_envelope_report(path, request_id=Path(name).stem)
            if report.load_error is not None or report.durability_pending:
                cursor["invalid_rows"] = cursor.get("invalid_rows", 0) + 1
            elif response := report.payload.get("terminal_response"):
                index._restore_terminal_row(conn, response, offsets, cutoff=cutoff)
                items += 1
        cursor["names"].pop(0)
    index._set_meta(conn, _RESTORE_KEY, json.dumps(cursor, separators=(",", ":")))
    return {"items": items, "bytes": byte_count, "complete": cursor["stage"] >= 2,
            "invalid_rows": cursor.get("invalid_rows", 0)}
