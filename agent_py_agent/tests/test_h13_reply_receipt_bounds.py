"""验证宿主投递回执的内存所有权、卡片终态边界和旧回执回收。"""
from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import delivery
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply
from agent_py_agent.agent.delivery.registry import build_default_channel_registry
from agent_py_agent.agent.delivery.service import DeliveryService
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists, kept_json, put_kept


@pytest.fixture(params=(OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_h13")),
                ids=("local-main", "feishu-scoped"))
def owner_store(tmp_path, request):
    owner = request.param
    home = tmp_path / "home"
    config = SimpleNamespace(my_agent_home=str(home), my_agent_owner_provider=owner.provider,
                             my_agent_owner_kind=owner.owner_kind, my_agent_owner_id=owner.owner_id)
    service = DeliveryService(build_default_channel_registry(config))
    store = service._host_delivery_store
    assert store.root == resolve_owner_home(home, owner).data_dir / "channel-delivery"
    return store, owner.provider


def _card_draft():
    ids = [f"{index:0256x}" for index in range(4096)]
    return {
        "mode": "stream", "render_kind": "card", "content": "进" * 8000,
        "host_payload_sha256": hashlib.sha256(b"host envelope").hexdigest(),
        "step_id_hashes": [hashlib.sha256(key.encode()).hexdigest() for key in ids],
        "steps": [{"step_id": key, "tool_name": "t" * 96, "phase": "finished",
                   "label": "l" * 160, "ok": True, "handler_executed": True} for key in ids[-50:]],
        "truncation": {"observed_steps": len(ids)}, "source_revision": len(ids),
    }


def _claim(store, record):
    observed, created = store.put_if_absent(record)
    assert created and observed is not None
    claimed = store.claim(observed, owner="worker", now=1_000, ttl=120)
    assert claimed is not None
    return claimed


def _finish(store, claimed):
    assert store.mark_terminal_claimed(claimed, owner=claimed.claim_owner, epoch=claimed.claim_epoch,
                                       disposition="sent")


def test_durable_host_store_keeps_sent_ids_and_reads_receipts_from_disk(owner_store):
    store, channel = owner_store
    for stable_id in ("host-delivery:first", "host-delivery:second"):
        record = PendingGatewayReply(stable_id, channel, "target", "message", watch_kind="host_delivery",
                                     progress_draft={"host_payload_sha256": hashlib.sha256(stable_id.encode()).hexdigest()})
        _finish(store, _claim(store, record))
        assert store.was_sent(stable_id) and stable_id in store._volatile_sent
        reopened = GatewayReplyDeliveryStore(store.root)
        assert reopened.was_sent(stable_id)
        assert store.terminal_receipt(stable_id) == reopened.terminal_receipt(stable_id)
        assert reopened.terminal_receipt(stable_id)["progress_draft"] == record.progress_draft
        assert not store._volatile_receipts


def test_memory_only_store_keeps_terminal_proof():
    store = GatewayReplyDeliveryStore(None)
    record = PendingGatewayReply("memory", "local", "target", "message")
    _finish(store, _claim(store, record))
    assert store.was_sent(record.stable_id)
    assert store.terminal_receipt(record.stable_id)["disposition"] == "sent"


@pytest.mark.parametrize("interrupt", [False, True], ids=["sent", "interrupted"])
def test_full_card_keeps_only_terminal_progress_in_receipt(owner_store, interrupt):
    store, channel = owner_store
    draft = _card_draft()
    record = PendingGatewayReply("card", channel, "target", "message", conversation_id="conversation",
                                 progress_draft=draft)
    claimed = _claim(store, record)
    pending = kept_json(store._pending_path(record.stable_id))
    assert pending["progress_draft"]["step_id_hashes"] == draft["step_id_hashes"]
    assert len(draft["step_id_hashes"]) == 4096 and len(draft["steps"]) == 50
    if interrupt:
        assert store.discard_interrupted(record)
    else:
        _finish(store, claimed)
    raw = kept_bytes(store._sent_path(record.stable_id))
    terminal = GatewayReplyDeliveryStore(store.root).terminal_receipt(record.stable_id)
    assert terminal == json.loads(raw)
    assert terminal["disposition"] == ("discarded" if interrupt else "sent")
    assert terminal["progress_draft"] == {k: v for k, v in draft.items() if k != "step_id_hashes"}
    assert len(raw) < 64 * 1024


def test_retention_of_legacy_large_cards(owner_store):
    store, channel = owner_store
    now, old = 2_000_000, 2_000_000 - 8 * 86400
    draft = _card_draft()
    paths = {}
    original = {}
    modes = ("sent", "discarded", "control", "quarantined", "unknown", "pending", "cleanup", "young",
             "fresh_stamp", "wrong_identity")
    for mode in modes:
        operation = "control-operation" if mode == "control" else ""
        stable_id = operation or mode
        path = store._sent_path(stable_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": 8, "request_id": "different" if mode == "wrong_identity" else mode,
                   "operation_id": operation, "channel": channel, "progress_draft": draft,
                   "disposition": mode if mode in {"discarded", "quarantined", "unknown"} else "sent",
                   "sent_at": now if mode == "fresh_stamp" else old}
        if mode == "cleanup":
            payload.update(disposition="discarded", cleanup_status="pending")
        if mode == "pending":
            record = PendingGatewayReply(mode, channel, "target", "message", conversation_id="conversation")
            assert store.put_if_absent(record)[1]
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
        assert 64 * 1024 < len(raw) < 1024 * 1024
        path.write_bytes(raw)
        age = now if mode == "young" else old
        os.utime(path, (age, age))
        paths[mode], original[mode] = path, raw

    total_deleted = total_bytes = 0
    for _ in range(len(modes) + 2):
        result = store.maintain_sent_receipts(now=now, force=True)
        total_deleted += result["deleted"]
        total_bytes += result["freed_bytes"]
        if result["complete"]:
            break
    else:
        pytest.fail("回执维护未在连续切片内完成")
    removed = {"sent", "discarded", "control"}
    assert total_deleted == len(removed)
    assert total_bytes == sum(len(original[k]) for k in removed)
    for mode, path in paths.items():
        if mode in removed:
            assert not path.exists()
        else:
            assert path.read_bytes() == original[mode]


def test_changed_large_receipt_preserves_new_disposition(owner_store, monkeypatch):
    store, _channel = owner_store
    store._ensure_dirs()  # 第一次用要先建表，那会吃掉整片时间
    path = store._sent_path("race")
    payload = {"request_id": "race", "sent_at": 1, "disposition": "sent", "progress_draft": _card_draft()}
    old = json.dumps(payload).encode()
    replacement = json.dumps(dict(payload, disposition="quarantined")).encode()
    put_kept(path, old.ljust(len(replacement)), mtime_ns=1_000_000_000)
    load = json.loads

    def finish_read(raw):
        parsed = load(raw)
        if isinstance(parsed, dict) and parsed.get("request_id") == "race":
            # 同一条记录、相同字节数；读完后另一份处理结果已写入。
            put_kept(path, replacement, mtime_ns=2_000_000_000)
        return parsed

    monkeypatch.setattr(json, "loads", finish_read)
    result = store.maintain_sent_receipts(now=1_000_000, force=True)
    assert result["kept"] == {"identity_changed": 1}
    assert kept_bytes(path) == replacement


def test_file_beyond_receipt_limit_is_kept_without_opening(owner_store, monkeypatch):
    store, _channel = owner_store
    store._ensure_dirs()
    path = store._sent_path("large")
    put_kept(path, bytes(1024 * 1024 + 1), mtime_ns=1_000_000_000)
    clock = delivery.monotonic()
    window = delivery._sent_receipt_window

    def expire_after_selection(owner, deadline):
        nonlocal clock
        fresh = owner._sent_window is None
        selected = window(owner, deadline)
        assert selected == [path.name]
        if fresh:
            clock = deadline
        return selected

    def guard_body_read(native):
        def checked_read(candidate, **options):
            assert candidate != path, "超限的回执只能查大小，不能先读取正文"
            return native(candidate, **options)
        return checked_read

    monkeypatch.setattr(kept_files, "read_with_stat", guard_body_read(kept_files.read_with_stat))
    monkeypatch.setattr(kept_files, "read", guard_body_read(kept_files.read))
    monkeypatch.setattr(delivery, "monotonic", lambda: clock)
    monkeypatch.setattr(delivery, "_sent_receipt_window", expire_after_selection)
    # 第一拍刚选出名字就到期。下一拍按原调度继续处理同一窗口，无需强制扫描。
    first = store.maintain_sent_receipts(now=1_000_000, force=True)
    assert not first["complete"] and first["scanned"] == first["deleted"] == 0
    assert first["kept"] == {} and store._sent_window == [path.name] and kept_exists(path)
    report = store.maintain_sent_receipts(now=1_000_000)
    assert report["complete"] and report["scanned"] == 1
    assert report["deleted"] == report["freed_bytes"] == 0
    assert report["kept"] == {"oversized": 1} and kept_exists(path)
