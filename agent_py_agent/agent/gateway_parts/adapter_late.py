from __future__ import annotations

from ..common.json_io import append_private_text

"""late gateway responses for file adapter requests."""

import json
import time

from .logging import _report_gateway_side_effect_error
from .paths import AdapterPaths


def _record_late_pending(paths: AdapterPaths, request_id: str, original_timeout: float) -> None:
    late_path = paths.root / "late_pending.jsonl"
    entry = {
        "request_id": request_id,
        "timeout_at": time.time(),
        "original_timeout": original_timeout,
        "checked": False,
    }
    try:
        # 迟到请求登记含请求正文元数据，追加走私有原语：新文件出生 0600、已有宽权限文件先收紧、
        # 缺失目录按 0700 建；序列化格式与原来逐字节一致（ensure_ascii=False、行尾换行）。
        append_private_text(late_path, json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        _report_gateway_side_effect_error("record_late_pending", request_id, exc)
