"""入站投影空闲写入、崩溃恢复与热调度容量回归。"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.ingress import (
    GatewayIngressAdvance,
    GatewayIngressStore,
    _write_private_json,
    build_gateway_ingress_record,
    ingress_lane,
)
from agent_py_agent.agent.adapter.manager import ChannelManager, configure_gateway_client
from agent_py_agent.agent.gateway_parts.local_client_token import ensure_local_client_credential
from agent_py_agent.agent.settings import live_switches
from agent_py_agent.agent.settings.config import load_config

_OWNER_SCOPES = [("feishu", "channel/feishu/ou-scope"), ("local", "local/main")]


def _record(channel, owner_id, marker, *, state="prepared", content="继续任务", now=None):
    return build_gateway_ingress_record(
        channel=channel, user_id=f"user-{marker}", conversation_id=f"chat-{marker}",
        provider_message_id=f"message-{marker}", content=content,
        metadata={"owner_id": owner_id}, timestamp=1.0, now=now, state=state,
    )


@pytest.mark.parametrize(("channel", "owner_id"), _OWNER_SCOPES)
def test_ingress_idle_and_unchanged_audit_commit_nothing(tmp_path, monkeypatch, channel, owner_id):
    store = GatewayIngressStore(tmp_path)
    now = time.time()
    rows = sorted(
        (_record(channel, owner_id, n, state="completed", now=now - 86400) for n in range(1025)),
        key=lambda row: row.ingress_id,
    )
    active = replace(rows[0], state="prepared")
    store.put_if_absent(active)
    for row in rows[1:]:
        store.put_if_absent(row)
    awaiting_auth = _record(channel, owner_id, "auth", state="pending_auth", now=now)
    store.put_if_absent(awaiting_auth, auth_limits=(10, 100))
    index = store._index
    assert index is not None
    with index.connect() as db:
        assert db.execute("SELECT count(*) FROM ingress").fetchone() == (len(rows),)
    commits = []
    canonical_reads = []
    original_connect = index.connect
    original_read = store._read_record

    @contextmanager
    def trace_connection(**kwargs):
        with original_connect(**kwargs) as db:
            db.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
            # 保留回调直到结束原事务，测试结束关闭本库的缓存连接。
            yield db

    def read_record(path):
        canonical_reads.append(path.stem)
        return original_read(path)

    monkeypatch.setattr(index, "connect", trace_connection)
    monkeypatch.setattr(store, "_read_record", read_record)
    for _ in range(4):
        store.maintenance()
        store.prune_terminal_records(now=now)
    assert commits == canonical_reads == []

    store.audit_slice_ms = 2000
    store._audit_due_at = 0
    store.maintenance()
    assert canonical_reads == [active.ingress_id, awaiting_auth.ingress_id]
    assert commits == []

    with original_connect() as db:
        db.execute("DELETE FROM ingress_correlation WHERE ingress_id = ?", (active.ingress_id,))
        db.execute("UPDATE ingress_auth SET user_id = ? WHERE ingress_id = ?", ("drift", awaiting_auth.ingress_id))
    commits.clear()
    canonical_reads.clear()
    store._audit_due_at = 0
    store._audit_cursors[False] = ""
    store.maintenance()
    assert canonical_reads == [active.ingress_id, awaiting_auth.ingress_id]
    assert commits == ["COMMIT", "COMMIT"]
    with original_connect() as db:
        assert db.execute("SELECT owner_id FROM ingress_correlation WHERE ingress_id = ?", (
            active.ingress_id,
        )).fetchone() == (owner_id,)
        assert db.execute("SELECT user_id FROM ingress_auth WHERE ingress_id = ?", (
            awaiting_auth.ingress_id,
        )).fetchone() == (awaiting_auth.user_id,)
    store.close()

    recovered = GatewayIngressStore(tmp_path)
    recovered.maintenance()
    assert recovered._index.get("cookie_records")
    original_connect = recovered._index.connect
    monkeypatch.setattr(recovered._index, "connect", trace_connection)
    commits.clear()
    for _ in range(4):
        recovered.maintenance()
        recovered.prune_terminal_records(now=now)
    assert commits == []
    recovered.close()


@pytest.mark.parametrize(("channel", "owner_id"), _OWNER_SCOPES)
def test_ingress_restart_repairs_intent_before_discovery(tmp_path, monkeypatch, channel, owner_id):
    store = GatewayIngressStore(tmp_path)
    store._ensure_dirs()
    index = store._index
    assert index is not None
    row = _record(channel, owner_id, "interrupted")

    def fail_settle(*args, **kwargs):
        raise OSError("canonical 已发布，投影提交中断")

    monkeypatch.setattr(index, "settle", fail_settle)
    with pytest.raises(OSError, match="投影提交中断"):
        store.put_if_absent(row)
    store.close()

    recovered = GatewayIngressStore(tmp_path)
    monkeypatch.setattr(recovered, "_scan_batch", lambda kind: None)
    recovered.maintenance()
    assert recovered.pending() == [row]
    assert recovered.due_lane_heads(time.time(), urgent=False, limit=4) == [row]
    assert recovered._index.audit_ids(intents=True) == []
    recovered.close()


@pytest.mark.parametrize(("channel", "owner_id"), _OWNER_SCOPES)
def test_hourly_directory_sample_finds_external_record_masked_by_native_write(tmp_path, channel, owner_id):
    store = GatewayIngressStore(tmp_path)
    store._ensure_dirs()
    external = _record(channel, owner_id, "external")
    native = _record(channel, owner_id, "native")
    _write_private_json(store._record_path(external.ingress_id), external.to_dict())
    store.put_if_absent(native)
    assert store.pending() == [native]
    store.maintenance()
    assert store.pending() == [native]
    store.audit_slice_ms = 2000
    store._audit_due_at = 0
    store.maintenance()
    assert store.pending() == [external, native]

    directory = store._record_path(native.ingress_id).parent
    store._index.set("dir_records", store._directory_stamp(directory))
    with store._index.connect() as db:
        db.execute("DELETE FROM ingress WHERE ingress_id = ?", (external.ingress_id,))
    assert store.pending() == [native]
    # 原生目录游标下一页先确认 EOF，随后一轮从头找到丢失的投影。
    store._audit_due_at = 0
    store.maintenance()
    assert not store._discovery_cursor
    assert store.pending() == [native]
    store._audit_due_at = 0
    store.maintenance()
    assert store.pending() == [external, native]
    store.close()


def test_ingress_manager_hot_capacity_drain_keeps_control_slot(tmp_path, monkeypatch):
    path = tmp_path / "agent_config.yaml"
    path.write_text("im_ingress_stage_workers: 1\n", encoding="utf-8")
    host = SimpleNamespace(config=load_config(path), home_paths=SimpleNamespace(root=tmp_path / "home"))
    ensure_local_client_credential(host.home_paths.root)
    manager = ChannelManager(delivery_state_dir=tmp_path / "delivery", delivery_poll_interval=0.02)
    configure_gateway_client(manager, host)
    worker = manager._delivery_worker
    assert worker._runtime_config() is host.config
    clock_offset = 0.0
    monkeypatch.setattr(live_switches, "_monotonic", lambda: time.monotonic() + clock_offset)

    records = {
        key: _record(
            channel, owner_id, key,
            content="/stop" if key == "control" else "继续任务", now=time.time() - 5 + position,
        )
        for position, (key, (channel, owner_id)) in enumerate(zip(
            ("first", "second", "third", "control"), _OWNER_SCOPES * 2, strict=True,
        ))
    }
    by_id = {record.ingress_id: key for key, record in records.items()}
    started = {key: threading.Event() for key in records}
    release = {key: threading.Event() for key in ("first", "second")}
    gated_pass = threading.Event()
    config_seen = threading.Condition()
    observed_slots = None
    original_wait = worker._wake.wait

    def prepare(record):
        key = by_id[record.ingress_id]
        started[key].set()
        if key in release:
            assert release[key].wait(5)
        return {"request": key}

    def observe_dispatch_pass(timeout):
        nonlocal observed_slots
        with config_seen:
            observed_slots = host.config.im_ingress_stage_workers
            config_seen.notify_all()
        if release["first"].is_set() and not release["second"].is_set():
            if all(row.ingress_id != records["first"].ingress_id or not row.claim_owner
                   for row in worker.store.records()):
                gated_pass.set()
        return original_wait(timeout)

    def resize(slots):
        nonlocal clock_offset
        path.write_text(f"im_ingress_stage_workers: {slots}\n", encoding="utf-8")
        clock_offset += 2 * live_switches.LIVE_CONFIG_MAX_STALENESS_SECONDS
        worker.wake()
        with config_seen:
            assert config_seen.wait_for(lambda: observed_slots == slots, timeout=5)

    monkeypatch.setattr(worker, "_prepare_payload", prepare)
    monkeypatch.setattr(worker, "_submit_payload", lambda record: {"request_id": record.ingress_id})
    monkeypatch.setattr(worker, "_advance_submission", lambda record: GatewayIngressAdvance("completed"))
    monkeypatch.setattr(worker._wake, "wait", observe_dispatch_pass)
    assert ingress_lane(records["control"])[1]
    worker.enqueue(records["first"])
    worker.enqueue(records["second"])
    worker.start()
    try:
        assert started["first"].wait(5)
        assert not started["second"].is_set()
        resize(2)
        assert started["second"].wait(5)
        resize(1)
        worker.enqueue(records["third"])
        worker.enqueue(records["control"])
        assert started["control"].wait(5)
        assert not started["third"].is_set()
        release["first"].set()
        assert gated_pass.wait(5)
        assert not started["third"].is_set()
        release["second"].set()
        assert started["third"].wait(5)
    finally:
        for event in release.values():
            event.set()
        worker.stop()
