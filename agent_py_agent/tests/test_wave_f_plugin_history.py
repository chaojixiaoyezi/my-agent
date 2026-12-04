"""定向核验 1203 原消息、规范冷段与空闲 SSE 游标。"""
from __future__ import annotations

import hashlib
import io
import json
import os

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.conversation import message_scan, transcript_generation
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex, immutable_node_path
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.plugin_host import history, streams
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.schemas import thaw
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_plugin_host_v2_conversations import Harness


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou-wave-f")],
                ids=["local-main", "feishu-scoped"])
def scope(request, tmp_path, monkeypatch):
    case = Harness(tmp_path, monkeypatch)
    home = resolve_owner_home(tmp_path, request.param)
    case.homes[home.identity.owner_id] = home
    store = ConversationStore(home.data_dir / "conversations")
    case.stores[home.identity.owner_id] = store
    tid = case.create(owner=home.identity.owner_id)["thread_id"]
    return case, home, store, tid


def _old_rows(tid, provider, count, size):
    # 1203 ab49748e1 的 MessageLogEntry.to_dict 与 append_private_jsonl_records_unlocked
    # 直接落盘字段、键顺序、UTF-8 与物理 LF。此处没有调用当前 MessageLogEntry 生成旧夹具。
    return [dict(thread_id=tid, message_id=f"message-old-{i:05}", role="user", content=f"{i:05}正文" + "A" * size,
                 channel="feishu" if provider == "feishu" else "internal", channel_message_id="",
                 created_at=1796256000.0, metadata={}) for i in range(count)]


def _jsonl(rows):
    return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows).encode()


def _get_page(scope, cursor=None):
    case, home, _, tid = scope
    payload = {"thread_id": tid, "limit": 7, "max_content_bytes": 20}
    if cursor is not None:
        payload["cursor"] = cursor
    return thaw(case.call("messages.list", payload, owner=home.identity.owner_id).data)


def test_1203_hot_history_seeks_and_idle_sse_advances(scope, monkeypatch):
    _, home, store, tid = scope
    path = store.storage.message_path(tid)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 只登记本次真实纯追加，旧文件内容及字节布局仍来自 1203 写入格式。
    with transcript_generation.published_append(path):
        path.write_bytes(_jsonl(_old_rows(tid, home.identity.provider, 2048, 512)))
    first = _get_page(scope)
    assert [row["seq"] for row in first["items"]] == list(range(1, 8))
    assert first["items"][0]["content"].startswith("00000正文")
    decoded = []
    original = history._entry

    def observe(raw, thread_id):
        decoded.append(len(raw))
        return original(raw, thread_id)

    monkeypatch.setattr(history, "_entry", observe)
    second = _get_page(scope, first["next_cursor"])
    assert [row["seq"] for row in second["items"]] == list(range(8, 15))
    assert second["snapshot_id"] == first["snapshot_id"]
    assert len(decoded) == 8

    fact = {"thread_id": tid, "request_id": "gwreq-wave-f", "state": "running", "terminal": None}
    paths = gateway_paths_from_root(home.data_dir / "gateway")
    position = {}
    assert streams._next_request_event(paths, store, fact, position)[0] == "status"
    assert position["reply"]["offset"] == path.stat().st_size
    decoded.clear()
    assert streams._next_request_event(paths, store, fact, position) is None
    assert decoded == []

    store.messages.append({"thread_id": tid, "role": "assistant", "content": "迟到的回复",
                           "metadata": {"turn_id": fact["request_id"]}})
    event = streams._next_request_event(paths, store, fact, position)
    assert event[:2] == ("assistant_delta", {
        "message_id": event[1]["message_id"], "part": "final", "offset_bytes": 0, "text": "迟到的回复",
    })
    assert len(decoded) <= 2
    decoded.clear()
    assert streams._next_request_event(paths, store, fact, position) is None
    assert decoded == []


def _write_cold_layout(path, tid, rows):
    hot = _jsonl(rows[-128:])
    path.parent.mkdir(parents=True, exist_ok=True)
    with transcript_generation.published_append(path):
        path.write_bytes(hot)
    manifest = {"schema": "conversation_transcript_segments.v1", "thread_id": tid,
                "segment_count": 0, "cold_message_count": 0, "hot_base": 0, "index": None,
                "chain_sha256": hashlib.sha256(b"").hexdigest()}
    index = ImmutableJsonIndex(path.parent, ("archive", tid, "index"))
    cold = _jsonl(rows[:-128])
    with path.open("rb") as handle:
        manifest["hot_frontier"] = message_scan._transcript_frontier(handle, len(hot))
    with io.BytesIO(cold) as handle:
        message_scan._stage_transcript_segments(handle, path, manifest, index, 0, len(cold), None,
                                                message_scan._TRANSCRIPT_SEGMENT_BYTES)
    manifest["hot_base"] = len(cold)
    manifest["rotation_id"] = message_scan._transcript_rotation_id(manifest)
    path.with_suffix(".manifest.json").write_text(
        json.dumps(message_scan._manifest_chunk_witness(manifest, encode=True), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    assert manifest["segment_count"] >= 2


def test_cold_pages_reuse_verified_segments_and_still_reject_rewrite(scope, monkeypatch):
    _, home, store, tid = scope
    path = store.storage.message_path(tid)
    _write_cold_layout(path, tid, _old_rows(tid, home.identity.provider, 4096, 768))
    cold_reads = []
    old_read = nofollow_fs.read_bytes_beneath

    def observe_old(root, parts, **kwargs):
        if parts[-1].startswith("seg-"):
            cold_reads.append(parts[-1])
        return old_read(root, parts, **kwargs)

    monkeypatch.setattr(nofollow_fs, "read_bytes_beneath", observe_old)
    if hasattr(history, "HistorySnapshot"):
        from agent_py_agent.agent.plugin_host import history_snapshot

        original = history_snapshot.read_bytes_snapshot_beneath

        def observe(root, parts, **kwargs):
            cold_reads.append(parts[-1])
            return original(root, parts, **kwargs)

        monkeypatch.setattr(history_snapshot, "read_bytes_snapshot_beneath", observe)
        # 此夹具刚刚生成。工作量断言隔离两秒的粗时间保护，身份比对与正文校验仍使用真实文件。
        monkeypatch.setattr(history_snapshot, "source_stamp_is_trustworthy", lambda *_: True)
    first = _get_page(scope)
    assert len(cold_reads) >= 2
    cold_reads.clear()
    second = _get_page(scope, first["next_cursor"])
    assert second["items"][0]["seq"] == 8
    assert first["snapshot_id"] == second["snapshot_id"]
    assert cold_reads == []

    facts = {"thread_id": tid, "request_id": "gwreq-wave-f", "state": "running", "terminal": None}
    paths = gateway_paths_from_root(home.data_dir / "gateway")
    position = {}
    assert streams._next_request_event(paths, store, facts, position)[0] == "status"
    assert position["reply"]["offset"] == path.stat().st_size + message_scan.transcript_manifest(path)["hot_base"]
    cold_reads.clear()
    index_reads = []
    get = ImmutableJsonIndex.get

    def observe_index(index, reference, key, **kwargs):
        index_reads.append(key)
        return get(index, reference, key, **kwargs)

    monkeypatch.setattr(ImmutableJsonIndex, "get", observe_index)
    if hasattr(history, "HistorySnapshot"):
        history_snapshot._COLD.clear()
        history_snapshot._LAYOUTS.clear()
    assert streams._next_request_event(paths, store, facts, position) is None
    assert not index_reads and not cold_reads

    segment = path.parent / "archive" / tid / "seg-00000000000000000001.jsonl"
    replacement = segment.with_suffix(".replacement")
    replacement.write_bytes(segment.read_bytes())
    replacement.replace(segment)
    third = _get_page(scope, second["next_cursor"])
    assert third["snapshot_id"] == first["snapshot_id"]
    cold_reads.clear()

    index_name = message_scan.transcript_manifest(path)["index"]["ref"]["ref"]
    index_dir = segment.parent / "index"
    index_node = immutable_node_path(index_dir, index_name)
    if not index_node.exists():
        index_node = index_dir / index_name
    original_index = index_node.read_bytes()
    index_node.write_bytes(b"!" + original_index[1:])
    for cursor, expected in ((None, ("CORRUPT_HISTORY", 500)), (third["next_cursor"], ("CURSOR_EXPIRED", 409))):
        with pytest.raises(HostAPIError) as corrupt:
            _get_page(scope, cursor)
        assert (corrupt.value.code, corrupt.value.status) == expected
    assert not cold_reads
    index_node.write_bytes(original_index)

    before = segment.stat()
    with segment.open("r+b") as handle:
        middle = before.st_size // 2
        handle.seek(middle)
        old = handle.read(1)
        handle.seek(middle)
        handle.write(b"B" if old != b"B" else b"C")
    os.utime(segment, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(HostAPIError) as caught:
        _get_page(scope, third["next_cursor"])
    assert (caught.value.code, caught.value.status) == ("CURSOR_EXPIRED", 409)
    assert cold_reads == [segment.name]
