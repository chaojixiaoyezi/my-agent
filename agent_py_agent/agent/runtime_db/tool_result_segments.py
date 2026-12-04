"""工具结果段的自描述帧格式与路径校验。"""

from __future__ import annotations

import json
import math
import os
import re

ROOT = ("data", "tool_operation_results")
SEGMENTS = (*ROOT, "segments")
# 外置工具结果段的默认体积上限。
MAX_BYTES = 50 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SEGMENT = re.compile(r"(?:day|week)-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9a-f]{32}\.pack")


class DamagedFrame(ValueError):
    """段中有不可完整校验的记录。"""


def legacy_parts(digest):
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("工具结果 SHA-256 无效")
    return (*ROOT, digest[:2], digest + ".json")


def _header(digest, length, now):
    return {"original_relpath": "/".join(legacy_parts(digest)), "sha256": digest, "length": length,
            "packed_at": now}


def _read_header(stream):
    raw = stream.readline(1025)
    if not raw:
        return None
    try:
        hdr = json.loads(raw)
        if not raw.endswith(b"\n") or len(raw) > 1024 or not isinstance(hdr, dict):
            raise ValueError
        if type(hdr["length"]) is not int or hdr["length"] < 0 or type(hdr["packed_at"]) not in (int, float):
            raise ValueError
        if not math.isfinite(hdr["packed_at"]) or hdr != _header(hdr["sha256"], hdr["length"], hdr["packed_at"]):
            raise ValueError
        if hdr["length"] > os.fstat(stream.fileno()).st_size - stream.tell():
            raise ValueError
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise DamagedFrame("工具结果段头或正文长度损坏") from exc
    return hdr


def _segment_parts(name):
    if not isinstance(name, str) or not _SEGMENT.fullmatch(name):
        raise DamagedFrame("工具结果段名无效")
    return (*SEGMENTS, name)
