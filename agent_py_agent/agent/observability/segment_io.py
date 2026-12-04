"""冷段的物理帧与文件 I/O。调用者负责锁、提交和留存。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath


def segment_name(bucket: str, suffix: str, *, token: str | None = None) -> str:
    """在原分桶下使用随机标识，或保留索引分配的段序号。"""
    return f"{bucket}-{uuid.uuid4().hex if token is None else token}{suffix}"


def sha256_hex(raw: bytes | bytearray | memoryview) -> str:
    return hashlib.sha256(raw).hexdigest()


def encode_json_frame(
    fields: Mapping[str, object],
    *,
    raw: bytes | None = None,
    body_key: str = "raw",
    trailing_fields: Mapping[str, object] | None = None,
    allow_nan: bool = True,
) -> bytes:
    """按原字段顺序生成 ASCII JSONL，正文可嵌入或由调用者紧接段头写入。"""
    frame = dict(fields)
    if raw is not None:
        frame[body_key] = base64.b64encode(raw).decode("ascii")
    if trailing_fields is not None:
        frame.update(trailing_fields)
    return json.dumps(frame, separators=(",", ":"), allow_nan=allow_nan).encode("ascii") + b"\n"


def append_chunks(fd: int, offset: int, chunks: Iterable[bytes], *, short_write_error: OSError) -> None:
    """写入已核验的偏移，补齐短写。调用者可合并同段的刷盘操作。"""
    os.lseek(fd, offset, os.SEEK_SET)
    for chunk in chunks:
        view = memoryview(chunk)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise short_write_error
            view = view[count:]


def sync_directory(root: Path, parts: tuple[str, ...], *, require_dir_fd: bool = False) -> None:
    descriptor = open_directory_beneath(root, parts, require_dir_fd=require_dir_fd)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
