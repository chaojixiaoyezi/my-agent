from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply
from agent_py_agent.agent.adapter.ingress import GatewayIngressStore
from agent_py_agent.agent.agent_core.model.context_calibration_carry import read_owner_ratio
from agent_py_agent.agent.conversation.models import (
    ChannelBinding,
    ConversationThread,
    WakeSignal,
)
from agent_py_agent.agent.conversation.session_tasks import SessionTask
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    gateway_input_receipt_path,
    read_gateway_input_receipt,
)
from agent_py_agent.agent.gateway_parts.io import (
    read_json_file_report,
    read_json_snapshot,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import observe_pending_request
from agent_py_agent.agent.gateway_parts.request_ready_index import (
    reconcile_ready_slice,
    select_ready_requests,
)
from agent_py_agent.agent.gateway_parts.response_renderer import (
    read_gateway_terminal_envelope_report,
    read_gateway_terminal_response_file,
)
from agent_py_agent.agent.run_intent import _runtime_fact_payload
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.context_bundle import read_context_bundle_markdown
from agent_py_agent.agent.user_space.context_bundle_tool_manifest import (
    load_bundle_tool_manifest,
)
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES
from agent_py_agent.agent.user_space.turn_file_pack import read_turn_file

DAMAGED_CASES: dict[str, bytes] = {
    "truncated_json": b'{"id": "bad", "broken":',
    "empty_file": b"",
    "non_utf8": b"\xff\xfe\x00\x80",
}

DAMAGED_CASE_NAMES = tuple(DAMAGED_CASES.keys())


def _user_root(base: Path) -> Path:
    root = base / "owners" / "providers" / "feishu" / "users" / "u1"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _gw_root(base: Path) -> Path:
    root = base / "gateway"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _normalize(value: Any, root: Path) -> Any:
    root_str = str(root)
    if isinstance(value, str):
        return value.replace(root_str, "<ROOT>")
    if isinstance(value, Path):
        return str(value).replace(root_str, "<ROOT>")
    if isinstance(value, bytes):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return (
            type(value).__name__,
            {f.name: _normalize(getattr(value, f.name), root) for f in fields(value) if f.compare},
        )
    if isinstance(value, dict):
        return {k: _normalize(v, root) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize(v, root) for v in value]
    if isinstance(value, tuple):
        return tuple(_normalize(v, root) for v in value)
    return value


def _capture_outcome(fn: Callable[[], Any], root: Path) -> tuple[str, Any]:
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001
        extra: dict[str, Any] = {}
        for attr in ("code", "reason_code", "field", "error_code"):
            val = getattr(exc, attr, None)
            if val is not None:
                extra[attr] = val
        return ("exc", (type(exc), extra))
    return ("ok", _normalize(result, root))


def _assert_same_outcome(
    *,
    db_fn: Callable[[], Any],
    db_root: Path,
    file_fn: Callable[[], Any],
    file_root: Path,
    label: str,
) -> None:
    db_outcome = _capture_outcome(db_fn, db_root)
    with kept_files.writable_process_scope(False):
        file_outcome = _capture_outcome(file_fn, file_root)
    assert db_outcome == file_outcome, (
        f"[{label}] DB mode and file mode disagreed!\n"
        f"  DB   mode: {db_outcome!r}\n"
        f"  File mode: {file_outcome!r}"
    )


def _migrate_user(user_root: Path, family_name: str) -> None:
    family = FAMILIES[family_name]
    with kept_files.writable_process_scope(True):
        kept_files.switch_family(user_root, family)
    assert kept_files.is_enabled(user_root, scope=family.scope)


def _migrate_gateway(gw_root: Path) -> None:
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(gw_root)
    assert kept_files.is_enabled(gw_root, scope="gateway")


def _make_thread(thread_id: str, ts: float) -> ConversationThread:
    return ConversationThread(
        thread_id=thread_id,
        canonical_user_id="feishu:user:u1",
        created_at=ts,
        updated_at=ts,
        channel_bindings=(
            ChannelBinding(
                channel="feishu",
                channel_conversation_id=f"chat-{thread_id}",
                channel_user_id="u1",
                canonical_user_id="feishu:user:u1",
                thread_id=thread_id,
                last_active_at=ts,
            ),
        ),
    )


def _make_session_task(task_id: str, ts: float) -> SessionTask:
    return SessionTask(
        task_id=task_id,
        sender_thread_id="thread-origin-01",
        target_thread_id="thread-target-01",
        goal=f"task {task_id}",
        status="accepted",
        summary="summary",
        created_at=ts,
        updated_at=ts,
    )


def _make_wake_signal(wake_id: str, *, urgency: str, ts: float) -> WakeSignal:
    return WakeSignal(
        wake_signal_id=wake_id,
        thread_id="thread-good-01",
        urgency=urgency,
        reason="agent_event",
        summary=f"wake {wake_id}",
        created_at=ts,
        status="pending",
    )


def _make_pending_request(req_id: str, ts: float) -> dict[str, Any]:
    return {
        "id": req_id,
        "request_id": req_id,
        "kind": "ask",
        "goal": f"hello {req_id}",
        "source": "cli",
        "user_id": "u1",
        "status": "pending",
        "created_at": ts,
        "updated_at": ts,
    }


def _make_delivery_record(stable_id: str, ts: float) -> dict[str, Any]:
    return PendingGatewayReply(
        request_id=stable_id,
        channel="feishu",
        user_id="u1",
        message_id=f"om_{stable_id}",
        conversation_id="oc_chat_1",
        created_at=ts,
    ).to_dict()


# ---------------------------------------------------------------------------
# 1. Single-record damaged parity tests (27 families x 3 damage types)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_conv_thread(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    thread_id = "thread-bad-01"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / "conversations" / "threads" / f"{thread_id}.json", bad)
    _migrate_user(db_root, "user_conv_thread")
    _write_bytes(file_root / "conversations" / "threads" / f"{thread_id}.json", bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        return store.threads.load_report(thread_id)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_conv_thread:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_conv_channel_bindings(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / "conversations" / "channel_bindings.json", bad)
    _migrate_user(db_root, "user_conv_channel_bindings")
    _write_bytes(file_root / "conversations" / "channel_bindings.json", bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        return store.threads.resolve_report(
            channel="feishu",
            channel_conversation_id="chat-1",
            channel_user_id="u1",
        )

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_conv_channel_bindings:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_conv_user_latest_threads(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / "conversations" / "user_latest_threads.json", bad)
    _migrate_user(db_root, "user_conv_user_latest_threads")
    _write_bytes(file_root / "conversations" / "user_latest_threads.json", bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        return store.threads.latest_for_user_report("feishu:user:u1")

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_conv_user_latest_threads:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_conv_session_task(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    task_id = "stask-bad-01"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / "conversations" / "session_tasks" / f"{task_id}.json", bad)
    _migrate_user(db_root, "user_conv_session_task")
    _write_bytes(file_root / "conversations" / "session_tasks" / f"{task_id}.json", bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        return store.session_tasks.load(task_id)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_conv_session_task:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_conv_session_task_dedupe(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    dedupe_key = "dedupe-bad-01"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    db_path = ConversationStore(db_root / "conversations", initialize=False).session_tasks._dedupe_path(dedupe_key)
    file_path = ConversationStore(file_root / "conversations", initialize=False).session_tasks._dedupe_path(dedupe_key)
    _write_bytes(db_path, bad)
    _migrate_user(db_root, "user_conv_session_task_dedupe")
    _write_bytes(file_path, bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        return store.session_tasks.find_by_dedupe_key(dedupe_key)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_conv_session_task_dedupe:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_conv_session_task_body(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    body_key = "body-bad-01"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    db_path = ConversationStore(db_root / "conversations", initialize=False).session_tasks._body_index_path(body_key)
    file_path = ConversationStore(file_root / "conversations", initialize=False).session_tasks._body_index_path(
        body_key
    )
    _write_bytes(db_path, bad)
    _migrate_user(db_root, "user_conv_session_task_body")
    _write_bytes(file_path, bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        return store.session_tasks.load_by_body_dedupe_key(body_key)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_conv_session_task_body:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_wake_urgent(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    wake_id = "wake-urgent-bad-01"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / "conversations" / "wake_queue" / "urgent" / f"{wake_id}.json", bad)
    _migrate_user(db_root, "user_wake_urgent")
    _write_bytes(file_root / "conversations" / "wake_queue" / "urgent" / f"{wake_id}.json", bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        one = store.wakes.pending_one(wake_id)
        items, errors = store.wakes.pending_report(limit=100, include_normal=False)
        return one, items, errors

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_wake_urgent:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_wake_normal(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    wake_id = "wake-normal-bad-01"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / "conversations" / "wake_queue" / "normal" / f"{wake_id}.json", bad)
    _migrate_user(db_root, "user_wake_normal")
    _write_bytes(file_root / "conversations" / "wake_queue" / "normal" / f"{wake_id}.json", bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        one = store.wakes.pending_one(wake_id)
        items, errors = store.wakes.pending_report(limit=100, include_normal=True)
        return one, items, errors

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_wake_normal:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_conv_background_claim(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    thread_id = "thread-claim-01"
    thread_bytes = json.dumps(_make_thread(thread_id, 1700000000.0).to_dict()).encode("utf-8")
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / "conversations" / "threads" / f"{thread_id}.json", thread_bytes)
    _write_bytes(db_root / "conversations" / "background_claims" / f"{thread_id}.json", bad)
    _migrate_user(db_root, "user_conv_thread")
    _migrate_user(db_root, "user_conv_background_claim")

    _write_bytes(file_root / "conversations" / "threads" / f"{thread_id}.json", thread_bytes)
    _write_bytes(file_root / "conversations" / "background_claims" / f"{thread_id}.json", bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        return store.claims.load_report(thread_id)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_conv_background_claim:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_guidance_dedupe(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    dedupe_key = "guidance-bad-01"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    db_path = ConversationStore(db_root / "conversations", initialize=False).storage.guidance_dedupe_path(dedupe_key)
    file_path = ConversationStore(file_root / "conversations", initialize=False).storage.guidance_dedupe_path(
        dedupe_key
    )
    _write_bytes(db_path, bad)
    _migrate_user(db_root, "user_guidance_dedupe")
    _write_bytes(file_path, bad)

    def _read(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        return store.guidance.receipt(dedupe_key)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_guidance_dedupe:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_context_bundle(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    rel = Path("memory_archive") / "snapshots" / "context_bundles" / "2026-12-24" / "bundle-bad.json"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_user(db_root, "user_context_bundle")
    _write_bytes(file_root / rel, bad)

    _assert_same_outcome(
        db_fn=lambda: read_context_bundle_markdown(db_root / rel),
        db_root=db_root,
        file_fn=lambda: read_context_bundle_markdown(file_root / rel),
        file_root=file_root,
        label=f"user_context_bundle.markdown:{damage}",
    )
    def _read_turn(root: Path):
        tf = read_turn_file(root / rel)
        if tf is None:
            return None
        return (tf.path, tf.data, tf.packed)

    _assert_same_outcome(
        db_fn=lambda: _read_turn(db_root),
        db_root=db_root,
        file_fn=lambda: _read_turn(file_root),
        file_root=file_root,
        label=f"user_context_bundle.read_turn_file:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_runtime_fact_task(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    rel = Path("memory_archive") / "runtime_facts" / "run-bad-01" / "task.json"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_user(db_root, "user_runtime_fact_task")
    _write_bytes(file_root / rel, bad)

    _assert_same_outcome(
        db_fn=lambda: _runtime_fact_payload(db_root / rel),
        db_root=db_root,
        file_fn=lambda: _runtime_fact_payload(file_root / rel),
        file_root=file_root,
        label=f"user_runtime_fact_task:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_tool_manifest(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    sha = hashlib.sha256(bad).hexdigest()
    manifest_rel = Path("memory_archive") / "snapshots" / "tool_manifests" / f"{sha}.json"
    snap_rel = Path("memory_archive") / "snapshots" / "context_bundles" / "2026-12-24" / "snap.json"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / manifest_rel, bad)
    _migrate_user(db_root, "user_tool_manifest")
    _write_bytes(file_root / manifest_rel, bad)

    bundle = {
        "tool_manifest_ref": {
            "schema_version": "context_bundle_tool_manifest_ref.v1",
            "sha256": sha,
            "path": f"memory_archive/snapshots/tool_manifests/{sha}.json",
            "tool_count": 1,
        }
    }

    _assert_same_outcome(
        db_fn=lambda: load_bundle_tool_manifest(bundle, snapshot_path=db_root / snap_rel),
        db_root=db_root,
        file_fn=lambda: load_bundle_tool_manifest(bundle, snapshot_path=file_root / snap_rel),
        file_root=file_root,
        label=f"user_tool_manifest:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_context_calibration(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    rel = Path("data") / "context" / "calibration.json"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_user(db_root, "user_context_calibration")
    _write_bytes(file_root / rel, bad)

    def _read(root: Path):
        agent = SimpleNamespace(home_paths=SimpleNamespace(owner_context_calibration_json=root / rel))
        return read_owner_ratio(agent, "k1")

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_context_calibration:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_channel_delivery_pending(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    key = hashlib.sha256(b"user-delivery-pending-01").hexdigest()
    rel = Path("data") / "channel-delivery" / "pending" / f"{key}.json"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_user(db_root, "user_channel_delivery_pending")
    _write_bytes(file_root / rel, bad)

    def _read(root: Path):
        store = GatewayReplyDeliveryStore(root / "data" / "channel-delivery")
        return store._read_pending(root / rel)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_channel_delivery_pending:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_user_channel_delivery_sent(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    stable_id = "user-delivery-sent-01"
    key = hashlib.sha256(stable_id.encode("utf-8")).hexdigest()
    rel = Path("data") / "channel-delivery" / "sent" / f"{key}.json"
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_user(db_root, "user_channel_delivery_sent")
    _write_bytes(file_root / rel, bad)

    def _read(root: Path):
        store = GatewayReplyDeliveryStore(root / "data" / "channel-delivery")
        return store.terminal_receipt(stable_id)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"user_channel_delivery_sent:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_request_pending(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    req_id = "gwreq-pending-bad-01"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / "requests" / "pending" / f"{req_id}.json", bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / "requests" / "pending" / f"{req_id}.json", bad)

    def _read_report(root: Path):
        paths = gateway_paths_from_root(root)
        return read_json_file_report(paths.inbox / f"{req_id}.json")

    def _observe(root: Path):
        paths = gateway_paths_from_root(root)
        return observe_pending_request(paths, req_id)

    _assert_same_outcome(
        db_fn=lambda: _read_report(db_root),
        db_root=db_root,
        file_fn=lambda: _read_report(file_root),
        file_root=file_root,
        label=f"gateway_request_pending.read_json_file_report:{damage}",
    )
    _assert_same_outcome(
        db_fn=lambda: _observe(db_root),
        db_root=db_root,
        file_fn=lambda: _observe(file_root),
        file_root=file_root,
        label=f"gateway_request_pending.observe_pending_request:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_request_processing(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    req_id = "gwreq-processing-bad-01"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / "requests" / "processing" / f"{req_id}.json", bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / "requests" / "processing" / f"{req_id}.json", bad)

    def _read(root: Path):
        paths = gateway_paths_from_root(root)
        p = paths.processing / f"{req_id}.json"
        return read_json_file_report(p), read_json_snapshot(p)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_request_processing:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_request_terminal(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    req_id = "gwreq-terminal-bad-01"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / "requests" / "terminal" / f"{req_id}.json", bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / "requests" / "terminal" / f"{req_id}.json", bad)

    def _read(root: Path):
        paths = gateway_paths_from_root(root)
        p = paths.terminal / f"{req_id}.json"
        env_report = read_gateway_terminal_envelope_report(p, request_id=req_id)
        resp = read_gateway_terminal_response_file(p, request_id=req_id)
        if isinstance(resp, dict) and isinstance(resp.get("ended_at"), float):
            resp = {**resp, "ended_at": "<TS>"}
        return env_report, resp

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_request_terminal:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_request_done(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    req_id = "gwreq-done-bad-01"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / "requests" / "done" / f"{req_id}.json", bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / "requests" / "done" / f"{req_id}.json", bad)

    def _read(root: Path):
        paths = gateway_paths_from_root(root)
        return read_json_file_report(paths.done / f"{req_id}.json")

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_request_done:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_request_failed(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    req_id = "gwreq-failed-bad-01"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / "requests" / "failed" / f"{req_id}.json", bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / "requests" / "failed" / f"{req_id}.json", bad)

    def _read(root: Path):
        paths = gateway_paths_from_root(root)
        return read_json_file_report(paths.failed / f"{req_id}.json")

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_request_failed:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_response(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    req_id = "gwreq-resp-bad-01"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / "responses" / f"{req_id}.json", bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / "responses" / f"{req_id}.json", bad)

    def _read(root: Path):
        paths = gateway_paths_from_root(root)
        p = paths.responses / f"{req_id}.json"
        return read_json_file_report(p), read_json_snapshot(p)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_response:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_input_receipt(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    req_id = "gwreq-receipt-bad-01"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(gateway_input_receipt_path(gateway_paths_from_root(db_root), req_id), bad)
    _migrate_gateway(db_root)
    _write_bytes(gateway_input_receipt_path(gateway_paths_from_root(file_root), req_id), bad)

    def _read(root: Path):
        return read_gateway_input_receipt(gateway_paths_from_root(root), req_id)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_input_receipt:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_channel_ingress_record(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    key = hashlib.sha256(b"gw-ingress-bad-01").hexdigest()
    rel = Path("channel-delivery") / "ingress" / "records" / f"{key}.json"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / rel, bad)

    def _read(root: Path):
        store = GatewayIngressStore(root / "channel-delivery")
        return store.records()

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_channel_ingress_record:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_channel_ingress_quarantine(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    key = hashlib.sha256(b"gw-ingress-q-bad-01").hexdigest()
    rel = Path("channel-delivery") / "ingress" / "quarantine" / f"{key}-0123456789abcdef.json"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / rel, bad)

    def _read(root: Path):
        store = GatewayIngressStore(root / "channel-delivery")
        return store.quarantine_records()

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_channel_ingress_quarantine:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_channel_delivery_pending(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    key = hashlib.sha256(b"gw-delivery-pending-bad-01").hexdigest()
    rel = Path("channel-delivery") / "pending" / f"{key}.json"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / rel, bad)

    def _read(root: Path):
        store = GatewayReplyDeliveryStore(root / "channel-delivery")
        return store._read_pending(root / rel)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_channel_delivery_pending:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_gateway_channel_delivery_sent(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    stable_id = "gw-delivery-sent-bad-01"
    key = hashlib.sha256(stable_id.encode("utf-8")).hexdigest()
    rel = Path("channel-delivery") / "sent" / f"{key}.json"
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")

    _write_bytes(db_root / rel, bad)
    _migrate_gateway(db_root)
    _write_bytes(file_root / rel, bad)

    def _read(root: Path):
        store = GatewayReplyDeliveryStore(root / "channel-delivery")
        return store.terminal_receipt(stable_id)

    _assert_same_outcome(
        db_fn=lambda: _read(db_root),
        db_root=db_root,
        file_fn=lambda: _read(file_root),
        file_root=file_root,
        label=f"gateway_channel_delivery_sent:{damage}",
    )


# ---------------------------------------------------------------------------
# 2. List / pagination parity with 10 items (9 valid + 1 damaged)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_list_threads_ten_with_one_damaged(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")
    base_ts = 1700000000.0

    for root in (db_root, file_root):
        for i in range(9):
            tid = f"thread-good-{i:02d}"
            payload = json.dumps(_make_thread(tid, base_ts + i).to_dict()).encode("utf-8")
            _write_bytes(root / "conversations" / "threads" / f"{tid}.json", payload)
        _write_bytes(root / "conversations" / "threads" / "thread-bad-99.json", bad)

    _migrate_user(db_root, "user_conv_thread")

    def _list(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        items, errors = store.threads.list_report(limit=100)
        return [t.thread_id for t in items], errors

    db_ids, db_errors = _list(db_root)
    assert len(db_ids) == 9
    assert len(db_errors) == 1

    _assert_same_outcome(
        db_fn=lambda: _list(db_root),
        db_root=db_root,
        file_fn=lambda: _list(file_root),
        file_root=file_root,
        label=f"list_threads:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_list_wakes_ten_with_one_damaged(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")
    base_ts = 1700000000.0

    for root in (db_root, file_root):
        for i in range(5):
            wid = f"wake-u-{i:02d}"
            payload = json.dumps(_make_wake_signal(wid, urgency="urgent", ts=base_ts + i).to_dict()).encode("utf-8")
            _write_bytes(root / "conversations" / "wake_queue" / "urgent" / f"{wid}.json", payload)
        for i in range(4):
            wid = f"wake-n-{i:02d}"
            payload = json.dumps(_make_wake_signal(wid, urgency="normal", ts=base_ts + 10 + i).to_dict()).encode(
                "utf-8"
            )
            _write_bytes(root / "conversations" / "wake_queue" / "normal" / f"{wid}.json", payload)
        _write_bytes(root / "conversations" / "wake_queue" / "urgent" / "wake-bad-99.json", bad)

    _migrate_user(db_root, "user_wake_urgent")
    _migrate_user(db_root, "user_wake_normal")

    def _list(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        items, errors = store.wakes.pending_report(limit=100, include_normal=True)
        return [w.wake_signal_id for w in items], errors

    db_ids, db_errors = _list(db_root)
    assert len(db_ids) == 9
    assert len(db_errors) == 1

    _assert_same_outcome(
        db_fn=lambda: _list(db_root),
        db_root=db_root,
        file_fn=lambda: _list(file_root),
        file_root=file_root,
        label=f"list_wakes:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_list_session_tasks_ten_with_one_damaged(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    db_root = _user_root(tmp_path / "db")
    file_root = _user_root(tmp_path / "file")
    base_ts = 1700000000.0

    for root in (db_root, file_root):
        for i in range(9):
            tid = f"stask-good-{i:02d}"
            payload = json.dumps(_make_session_task(tid, base_ts + i).to_dict()).encode("utf-8")
            _write_bytes(root / "conversations" / "session_tasks" / f"{tid}.json", payload)
        _write_bytes(root / "conversations" / "session_tasks" / "stask-bad-99.json", bad)

    _migrate_user(db_root, "user_conv_session_task")

    def _list_report(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        items, errors = store.session_tasks.list_report(limit=100)
        return [t.task_id for t in items], errors

    def _list_page(root: Path):
        store = ConversationStore(root / "conversations", initialize=False)
        page = store.session_tasks.list_page(limit=50, read_only=True)
        return sorted(t.task_id for t in page["items"]), page["load_errors"], page["coverage"]

    db_ids, db_errors = _list_report(db_root)
    assert len(db_ids) == 9
    assert len(db_errors) == 1

    _assert_same_outcome(
        db_fn=lambda: _list_report(db_root),
        db_root=db_root,
        file_fn=lambda: _list_report(file_root),
        file_root=file_root,
        label=f"list_session_tasks.list_report:{damage}",
    )
    _assert_same_outcome(
        db_fn=lambda: _list_page(db_root),
        db_root=db_root,
        file_fn=lambda: _list_page(file_root),
        file_root=file_root,
        label=f"list_session_tasks.list_page:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_list_pending_requests_ten_with_one_damaged(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")
    base_ts = 1700000000.0
    now_ts = time.time() + 60.0

    for root in (db_root, file_root):
        for i in range(9):
            rid = f"gwreq-good-{i:02d}"
            payload = json.dumps(_make_pending_request(rid, base_ts + i)).encode("utf-8")
            _write_bytes(root / "requests" / "pending" / f"{rid}.json", payload)
        _write_bytes(root / "requests" / "pending" / "gwreq-bad-99.json", bad)

    _migrate_gateway(db_root)

    with kept_files.writable_process_scope(False):
        reconcile_ready_slice(file_root / "requests" / "pending")

    def _select(root: Path):
        selection = select_ready_requests(root / "requests" / "pending", now=now_ts)
        good_ids = sorted(p.stem for p, doc in selection.candidates if doc.get("id") == p.stem)
        all_names = sorted(p.name for p, _ in selection.candidates)
        return good_ids, all_names

    db_good, _ = _select(db_root)
    assert len(db_good) == 9

    _assert_same_outcome(
        db_fn=lambda: _select(db_root),
        db_root=db_root,
        file_fn=lambda: _select(file_root),
        file_root=file_root,
        label=f"list_pending_requests:{damage}",
    )


@pytest.mark.parametrize("damage", DAMAGED_CASE_NAMES)
def test_g168_list_deliveries_ten_with_one_damaged(tmp_path: Path, damage: str) -> None:
    bad = DAMAGED_CASES[damage]
    db_root = _gw_root(tmp_path / "db")
    file_root = _gw_root(tmp_path / "file")
    base_ts = 1700000000.0

    for root in (db_root, file_root):
        for i in range(9):
            sid = f"delivery-good-{i:02d}"
            key = hashlib.sha256(sid.encode("utf-8")).hexdigest()
            payload = json.dumps(_make_delivery_record(sid, base_ts + i)).encode("utf-8")
            _write_bytes(root / "channel-delivery" / "pending" / f"{key}.json", payload)
        bad_key = hashlib.sha256(b"delivery-bad-99").hexdigest()
        _write_bytes(root / "channel-delivery" / "pending" / f"{bad_key}.json", bad)

    _migrate_gateway(db_root)

    def _list(root: Path):
        store = GatewayReplyDeliveryStore(root / "channel-delivery")
        store.maintain_pending()
        items, _cursor = store.pending_page(limit=128)
        return sorted(item.stable_id for item in items)

    db_ids = _list(db_root)
    assert len(db_ids) == 9

    _assert_same_outcome(
        db_fn=lambda: _list(db_root),
        db_root=db_root,
        file_fn=lambda: _list(file_root),
        file_root=file_root,
        label=f"list_deliveries:{damage}",
    )
