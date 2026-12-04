"""沿会话已有冷热段协议扩增并重建虚拟字节地址。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .remap import Remap


def _encode(raw: bytes, replica: int, remap: Remap):
    doc = remap.document(json.loads(raw), replica, historical=True)
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def scale_segmented_transcript(source: Path, target: Path, replica: int, remap: Remap):
    from agent_py_agent.agent.conversation.message_scan import (
        TRANSCRIPT_MAX_SEGMENT_BYTES,
        TranscriptReader,
        _save_transcript_segment,
        _transcript_frontier,
        _transcript_rotation_id,
    )
    from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex

    target.parent.mkdir(parents=True, exist_ok=True)
    with TranscriptReader(source, root=source.parent) as reader:
        old = reader.manifest
        if old is None:
            return None
        new = remap.document(old, replica)
        # 转写本重建字节证据；旧提交权威单独保存，不能归给被重写的消息流。
        for key in ("checkpoint_id", "boundary_message_id", "summary_sha256"):
            new.pop(key, None)
        if new["thread_id"] != target.stem:
            raise ValueError("冷热会话清单 thread_id 与目标文件名不一致")
        new.update(index=None, segment_count=0, cold_message_count=0, chain_sha256=hashlib.sha256(b"").hexdigest())
        index = ImmutableJsonIndex(target.parent, ("archive", target.stem, "index"))
        offset = 0
        for sequence in range(1, old["segment_count"] + 1):
            descriptor = reader.index.get(old["index"], f"segment:{sequence}")
            if not isinstance(descriptor, dict) or reader.tell() != descriptor["start"]:
                raise ValueError("会话源冷热段不连续")
            chunk = bytearray()
            while reader.tell() < descriptor["end"]:
                line = reader.readline()
                raw = _encode(line, replica, remap) if line.strip() else line
                if len(raw) > TRANSCRIPT_MAX_SEGMENT_BYTES:
                    raise ValueError("身份转换后的单条消息超过冷段上限")
                if len(chunk) + len(raw) > TRANSCRIPT_MAX_SEGMENT_BYTES:
                    _save_transcript_segment(target, new, index, offset, bytes(chunk))
                    offset += len(chunk)
                    chunk.clear()
                chunk.extend(raw)
            if chunk:
                _save_transcript_segment(target, new, index, offset, bytes(chunk))
                offset += len(chunk)
        if reader.tell() != reader.base or new["cold_message_count"] != old["cold_message_count"]:
            raise ValueError("会话冷热分界或冷消息数量不一致")
        hot_rows = 0
        with target.open("x+b") as output:
            while line := reader.readline():
                output.write(_encode(line, replica, remap) if line.strip() else line)
                hot_rows += 1
            output.flush()
            new.update(hot_base=offset, hot_frontier=_transcript_frontier(output, output.tell()))
        info = target.stat()
        new["hot_identity"] = [info.st_dev, info.st_ino]
        new["rotation_id"] = _transcript_rotation_id(new)
        with target.with_suffix(".manifest.json").open("x", encoding="utf-8") as output:
            json.dump(new, output, separators=(",", ":"), sort_keys=True)
            output.write("\n")
    with TranscriptReader(target, root=target.parent) as verify:
        observed_hot = 0
        while line := verify.readline():
            if line.strip():
                doc = json.loads(line)
                if doc.get("thread_id") != target.stem:
                    raise ValueError("冷热消息行的 thread_id 与目标文件名不一致")
            if verify.tell() > verify.base:
                observed_hot += 1
        if verify.manifest["cold_message_count"] != old["cold_message_count"] or observed_hot != hot_rows:
            raise ValueError("冷热转录回读数量与源会话不一致")
    return {"cold_rows": new["cold_message_count"], "hot_rows": hot_rows, "segments": new["segment_count"]}


def verify_captured_compact(compact: Path, conversation_roots, budget):
    """经原读取链核对隔离副本的实际提交头，证据仅返回计数。"""
    from collections import Counter
    from contextlib import closing
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.compact_checkpoint import (
        iter_committed_compact_checkpoints,
        load_latest_committed_compact_checkpoint,
    )
    from agent_py_agent.agent.conversation.compact_summary_view import _validate_summary
    from agent_py_agent.agent.conversation.models import ConversationThread

    from .snapshot import ScanBudgetExceeded, bounded_names

    evidence = {
        "observed_heads": 0, "verified_heads": 0, "verified_chain_rows": 0, "failed_heads": 0,
        "authority_captured": compact.is_dir(),
    }
    failures: Counter = Counter()
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_compact_dir=compact))
    for conversation in conversation_roots:
        threads = conversation / "threads"
        if not threads.is_dir():
            continue
        for name in bounded_names(threads, budget):
            if not name.endswith(".json"):
                continue
            path = threads / name
            try:
                with path.open("rb") as handle:
                    raw = handle.read(4 * 1024 * 1024 + 1)
                if len(raw) > 4 * 1024 * 1024:
                    raise ValueError("thread record exceeds fixture proof cap")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("thread record is not an object")
            except (ValueError, OSError, UnicodeError) as error:
                failures[type(error).__name__] += 1
                continue
            if not payload.get("compact_checkpoint_id") and not payload.get("compact_generation"):
                continue
            evidence["observed_heads"] += 1
            try:
                thread = ConversationThread.from_dict(payload)
                if thread.thread_id != path.stem:
                    raise ValueError("thread path and internal id mismatch")
                load_latest_committed_compact_checkpoint(agent, thread)
                checked = 0
                with closing(iter_committed_compact_checkpoints(agent, thread)) as chain:
                    for row in chain:
                        budget.visit()
                        _validate_summary(row)
                        checked += 1
                evidence["verified_heads"] += 1
                evidence["verified_chain_rows"] += checked
            except ScanBudgetExceeded:
                raise
            except (OSError, ValueError, TypeError, KeyError) as error:
                evidence["failed_heads"] += 1
                failures[type(error).__name__] += 1
    return evidence | {"read_failures_by_type": dict(failures)}
