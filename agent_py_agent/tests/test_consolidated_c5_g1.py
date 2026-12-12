"""Wave 3 lossless consolidated tests (test_consolidated_c5_g1).

Sources:
- test_v13_w10_mfa.py: #83 定向测试：真实原生 TOTP、真实生成公私钥和 WebAuthn 签名。
- test_v13_w5_standalone_inventory.py: #52：临时假树核真实目录、文件锁及正常 stop→迁移，不启动服务。
- test_v13_w5_web_integrity_scope.py: W5：写普通脚本不能把整个 owner home 当作网站。
- test_v13_w6_curator_task_file_and_dedupe.py: SYNTHETIC_ONLY：任务指针关联、广播去重和增量规则的隔离回归。
- test_v13_w7_detection_lifecycle.py: 检测生命周期的真实 HTTP 往返、耐久事务、回放与异步回写回归。
- test_v13_w7_scripts.py: #73 固定脚本合同回归：原生资产、持久回执、真实 HTTP 与原审批门。
- test_v13_w7_simulation_sessions.py: W7 桌面推演的真实原生 HTTP 往返与持久状态回归。
"""

from __future__ import annotations

import base64
import builtins
import errno
import hashlib
import json
import os
import secrets
import stat
import struct
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock, get_ident
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from agent_py_agent.agent.assets.descriptor import AssetDescriptor, IOContract
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.contracts.tool_approval import (
    ToolApprovalDecision,
    build_tool_approval_request,
)
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.gateway_parts import (
    standalone_inventory as inventory,
)
from agent_py_agent.agent.gateway_parts import (
    standalone_stop_writer as stop,
)
from agent_py_agent.agent.gateway_parts.command_stream_protocol import command_approval_path
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.permission_bridge import (
    write_gateway_permission_decision,
)
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.gateway_parts.standalone_runtime_inventory import (
    StopInventoryBlocked,
)
from agent_py_agent.agent.gateway_parts.standalone_stop_writer import record_standalone_stop
from agent_py_agent.agent.local_storage.tool_operations import (
    ToolOperationClaimRequest,
    ToolOperationCompletionRequest,
    new_tool_operation_holder,
)
from agent_py_agent.agent.memory_store.candidate_models import (
    CandidateObservation,
    MemoryScope,
)
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.curator_commit import CuratorBatchCommitter
from agent_py_agent.agent.memory_store.curator_inputs import (
    CuratorMessageSource,
    CuratorToolReferenceSource,
    collect_curator_inputs,
)
from agent_py_agent.agent.memory_store.curator_models import (
    MemoryCuratorConfig,
    MemoryCuratorState,
)
from agent_py_agent.agent.memory_store.daily import DailyMemoryEvent, DailyMemoryStore
from agent_py_agent.agent.plugin_host.contracts import DomainResult
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.schemas import canonical_json
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.static_site import validator
from agent_py_agent.agent.tooling import web_project_integrity as web
from agent_py_agent.agent.tooling.process_session_store import process_session_store_root
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.agent.user_space.totp_sso_auth import _read, totp_code
from agent_py_agent.tests import (
    test_v13_w0_harness as harness,
)
from agent_py_agent.tests.test_gateway_standalone_migration import stopped_home
from agent_py_agent.tests.test_mega_business_api_actions import native_request
from agent_py_agent.tests.test_v13_w0_harness import v13_call, v13_seed, v13_space

v13_host = harness.v13_host


# === Source: agent_py_agent/tests/test_v13_w10_mfa.py ===



# LLM: 编码器只生成标准认证器测试字节，不替代产品解析器。
# 函数用途: 编码测试使用的 CBOR 主类型。
def cbor(value):
    # LLM: 长度选择按二进制范围，不走产品 CBOR 实现。
    # 函数用途: 构建 CBOR 头。
    def head(major, size):
        if size < 24:
            return bytes([major * 32 + size])
        if size <= 255:
            return bytes([major * 32 + 24, size])
        if size <= 65535:
            return bytes([major * 32 + 25]) + struct.pack(">H", size)
        return bytes([major * 32 + 26]) + struct.pack(">I", size)

    if type(value) is int:
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if type(value) is bytes:
        return head(2, len(value)) + value
    if type(value) is str:
        raw = value.encode()
        return head(3, len(raw)) + raw
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(cbor(item) for item in value)
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(key) + cbor(item) for key, item in value.items())
    raise TypeError("测试编码类型无效")


# LLM: 测试编码独立于产品 base64 实现。
# 函数用途: 编码浏览器 JSON 的二进制字段。
def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# LLM: 每次测试现场生成密钥，仓库不含真实或固定私钥。
# 函数用途: 创建 ES256/RS256 私钥与 COSE 公钥字节。
def keypair(algorithm):
    if algorithm == "ES256":
        key = ec.generate_private_key(ec.SECP256R1())
        numbers = key.public_key().public_numbers()
        cose = {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = key.public_key().public_numbers()
        cose = {1: 3, 3: -257, -1: numbers.n.to_bytes(256, "big"), -2: numbers.e.to_bytes(3, "big")}
    return key, cbor(cose)


# LLM: 使用密码库签出真实签名，不将 verified 布尔当作凭据。
# 函数用途: 为测试认证器签署 ES256/RS256 数据。
def sign(key, raw):
    if isinstance(key, ec.EllipticCurvePrivateKey):
        return key.sign(raw, ec.ECDSA(hashes.SHA256()))
    return key.sign(raw, padding.PKCS1v15(), hashes.SHA256())


# LLM: 模拟浏览器原始 clientDataJSON 字节，签名必须绑定这些准确字节。
# 函数用途: 构造创建或认证的客户端数据。
def client_data(ticket, purpose, *, origin="https://login.example.test", challenge=None):
    return json.dumps({"type": "webauthn.create" if purpose == "register" else "webauthn.get",
        "challenge": challenge or ticket["options"]["challenge"], "origin": origin}, separators=(",", ":")).encode()


# LLM: 标准 none 与 packed self-attestation 现场构造，产品负责真实解析校验。
# 函数用途: 生成注册凭证及其私钥上下文。
def registration(ticket, algorithm="ES256", fmt="none", *, count=0):
    key, cose = keypair(algorithm)
    identifier = secrets.token_bytes(24)
    client = client_data(ticket, "register")
    auth = hashlib.sha256(b"example.test").digest() + b"\x41" + struct.pack(">I", count)
    auth += bytes(16) + struct.pack(">H", len(identifier)) + identifier + cose
    statement = {} if fmt == "none" else {"alg": -7 if algorithm == "ES256" else -257,
        "sig": sign(key, auth + hashlib.sha256(client).digest())}
    credential = {"id": b64(identifier), "rawId": b64(identifier), "type": "public-key",
        "response": {"clientDataJSON": b64(client),
            "attestationObject": b64(cbor({"fmt": fmt, "authData": auth, "attStmt": statement}))}}
    return credential, key


# LLM: 签名覆盖实际 flags、RP hash、计数和 clientDataJSON，不固定通过值。
# 函数用途: 生成真实 WebAuthn 认证断言。
def assertion(ticket, credential_id, key, *, count=1, origin="https://login.example.test", challenge=None,
              rp="example.test", flags=1, subject="local/alice"):
    client = client_data(ticket, "authenticate", origin=origin, challenge=challenge)
    auth = hashlib.sha256(rp.encode()).digest() + bytes([flags]) + struct.pack(">I", count)
    return {"id": credential_id, "rawId": credential_id, "type": "public-key", "response": {
        "clientDataJSON": b64(client), "authenticatorData": b64(auth),
        "signature": b64(sign(key, auth + hashlib.sha256(client).digest())), "userHandle": b64(subject.encode())}}






# LLM: 只按稳定错误码和状态断言，不依赖自然语言消息。
# 函数用途: 检查准确业务拒绝。
def rejected(code, status, function, call):
    with pytest.raises((HostAPIError, BusinessError)) as failure:
        function(call)
    assert failure.value.code == code
    if isinstance(failure.value, HostAPIError):
        assert failure.value.status == status
















































# === Source: agent_py_agent/tests/test_v13_w5_standalone_inventory.py ===

@pytest.fixture
def paths(tmp_path):
    value = gateway_paths_from_root(tmp_path / "gateway")
    value.processing.mkdir(parents=True)
    return value


def _sources(paths):
    namespaces, files = {}, {}
    report = inventory._gateway_sources(paths, namespaces, files)
    return namespaces, files, report


def _local_tree(tmp_path):
    home = tmp_path / "home"
    resolve_owner_home(home).home_dir.mkdir(parents=True)
    for uid in ("qimiaokeju11..88", "real-test-a", "scale-proof"):
        owner = resolve_owner_home(home, OwnerIdentity.local_user(uid))
        owner.home_dir.mkdir()
        canonical = process_session_store_root(owner.home_dir, owner.home_dir)
        canonical.mkdir(parents=True)
        (canonical.parent / uid).mkdir()
    return home


def test_local_users_and_native_namespaces_are_bound(tmp_path):
    home = _local_tree(tmp_path)
    namespaces = {}
    owners = inventory._owners(home, namespaces)
    assert [owner.identity for owner in owners] == [OwnerIdentity.local_main()] + [
        OwnerIdentity.local_user(uid) for uid in ("qimiaokeju11..88", "real-test-a", "scale-proof")]
    inventory._native_namespaces(home, owners, namespaces)
    expected = {root.name for owner in owners[1:] for root in (
        process_session_store_root(owner.home_dir, owner.home_dir),
        process_session_store_root(owner.home_dir, owner.home_dir).parent / owner.identity.owner_id)}
    assert set(namespaces["owners/local/.my-agent-runtime/process_sessions"][1]) == expected


def test_exact_regular_ds_store_ignored_without_opening_nondirectories(tmp_path, monkeypatch):
    home = _local_tree(tmp_path)
    provider = home / "owners/providers/example/users/user-a"
    provider.mkdir(parents=True)
    for parts in ("owners", "owners/local", "owners/providers", "owners/providers/example",
                  "owners/providers/example/users"):
        (home / parts / ".DS_Store").write_bytes(b"finder metadata")
    original = inventory.open_directory_beneath

    def checked(root, parts, **kwargs):
        target = root.joinpath(*parts)
        if target.exists():
            assert stat.S_ISDIR(target.lstat().st_mode), parts
        return original(root, parts, **kwargs)

    monkeypatch.setattr(inventory, "open_directory_beneath", checked)
    namespaces = {}
    assert len(inventory._owners(home, namespaces)) == 5
    assert all(".DS_Store" not in value[1] for value in namespaces.values())


@pytest.mark.parametrize("place", ["owners", "owners/local", "owners/providers"])
@pytest.mark.parametrize("unsafe", ["symlink", "other-file", "invalid-uid", "regular-uid"])
def test_unknown_or_link_owner_entries_never_open_as_directory(tmp_path, monkeypatch, place, unsafe):
    home = _local_tree(tmp_path)
    parent = home / place
    parent.mkdir(exist_ok=True)
    if unsafe == "symlink":
        (parent / ".DS_Store").symlink_to(home / "owners/local/main", target_is_directory=True)
    elif unsafe == "invalid-uid":
        (parent / "-bad-").mkdir()
    else:
        (parent / (".DS_Store.extra" if unsafe == "other-file" else "looks-valid")).write_bytes(b"")
    original = inventory.open_directory_beneath

    def checked(root, parts, **kwargs):
        target = root.joinpath(*parts)
        if target.exists():
            assert stat.S_ISDIR(target.lstat().st_mode), parts
        return original(root, parts, **kwargs)

    monkeypatch.setattr(inventory, "open_directory_beneath", checked)
    with pytest.raises((StopInventoryBlocked, OSError, ValueError)):
        inventory._owners(home, {})


def _decision(paths, index=0, *, state="completed", decision="approved"):
    request_id, permission_id = f"gwreq-history-{index}", f"permission-{index}"
    request_hash = hashlib.sha256(request_id.encode()).hexdigest()[:24]
    permission_hash = hashlib.sha256(permission_id.encode()).hexdigest()[:24]
    path = paths.processing / ".approvals" / request_hash / (permission_hash + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {**ToolApprovalDecision(permission_id, decision).to_dict(), "request_id": request_id,
           "binding": {"tool_name": "synthetic", "run_id": "run-history", "operation_id": "op-history",
                       "idempotency_key": "key-history", "args_hash": "a" * 64}}
    if state is not None:
        row["state"] = state
    path.write_text(json.dumps(row))
    return path


def test_31_structurally_settled_approvals_remain_in_place(paths):
    decisions = [_decision(paths, i, decision=("approved", "denied", "cancelled")[i % 3]) for i in range(31)]
    before = {path: path.read_bytes() for path in decisions}
    namespaces, files, report = _sources(paths)
    assert len(files) == 31 and namespaces
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert _sources(paths) == (namespaces, files, report)


@pytest.mark.parametrize("damage", ["pending", "unknown", "no-decision", "text-only", "bad-binding", "wrong-id"])
def test_unconsumed_or_invalid_approvals_keep_blocking(paths, damage):
    target = _decision(paths, state=None if damage == "pending" else "completed")
    row = json.loads(target.read_text())
    if damage == "unknown":
        row["decision"] = "mystery"
    elif damage == "no-decision":
        del row["decision"]
    elif damage == "text-only":
        row.pop("state")
        row["feedback"] = "completed consumed 已完成"
    elif damage == "bad-binding":
        row["binding"] = {}
    elif damage == "wrong-id":
        row["permission_id"] = "other"
    target.write_text(json.dumps(row))
    with pytest.raises(StopInventoryBlocked, match="processing_auxiliary_unsettled"):
        _sources(paths)


def _orphan(paths, *, old=True):
    path = paths.processing / "gwreq-orphan.json.lock"
    path.write_bytes(b"")
    if old:
        os.utime(path, (time.time() - 90000,) * 2)
    return path


def test_orphan_lock_report_is_readonly_and_age_bounded(paths):
    lock = _orphan(paths)
    report = _sources(paths)[2]
    assert report["cleanable_locks"] == ["requests/processing/" + lock.name]
    assert lock.exists()
    os.utime(lock, None)
    assert _sources(paths)[2]["cleanable_locks"] == []
    os.utime(lock, (time.time() - 90000,) * 2)
    lock.with_suffix("").write_text("{}")
    with pytest.raises(StopInventoryBlocked, match="processing_request_present"):
        _sources(paths)


def test_normal_stop_cleans_only_unlocked_stale_orphan_then_migrates(tmp_path, monkeypatch):
    case = stopped_home(tmp_path, monkeypatch)
    case.configure()
    case.paths.processing.mkdir(parents=True, exist_ok=True)
    stale = _orphan(case.paths)
    fresh = case.paths.processing / "gwreq-fresh.json.lock"
    fresh.write_bytes(b"")
    # 普通预检不核 launcher 也不能删除；只有实际正常 stop 持锁上下文可清理。
    inventory.standalone_inventory(case.home, case.context.config, case.paths, check_launcher=False)
    assert stale.exists()
    cleanup = json.loads(case.paths.state.read_text())["standalone_stop"]["cleanup"]
    with standalone_lifecycle_guard(case.paths.root) as held:
        fact = record_standalone_stop(case.context, held, cleanup)
    assert fact["standalone_stop"]["blockers"] == []
    assert not stale.exists() and fresh.exists()


def test_occupied_stale_lock_not_deleted_on_stop(tmp_path, monkeypatch):
    case = stopped_home(tmp_path, monkeypatch)
    case.configure()
    case.paths.processing.mkdir(parents=True, exist_ok=True)
    lock = _orphan(case.paths)
    cleanup = json.loads(case.paths.state.read_text())["standalone_stop"]["cleanup"]
    with locked_json_path(lock.with_suffix("")):
        with standalone_lifecycle_guard(case.paths.root) as held:
            fact = record_standalone_stop(case.context, held, cleanup)
        assert lock.exists()
        assert fact["standalone_stop"]["blockers"]


def test_missing_fcntl_still_fails_closed(paths, monkeypatch):
    target = _decision(paths)
    target.unlink()
    lock = target.with_name(target.name + ".lock")
    lock.write_bytes(b"")
    original = builtins.__import__

    def without_fcntl(name, *args, **kwargs):
        if name == "fcntl":
            raise ImportError("synthetic platform")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_fcntl)
    with pytest.raises(StopInventoryBlocked, match="processing_approval_lock_unsettled"):
        _sources(paths)
    assert lock.exists()


def _legacy(paths, index=0, **overrides):
    operation_id = "gwctl-msg-" + f"{index:032x}"
    path = paths.root / "control_operations" / (operation_id + ".json")
    path.parent.mkdir(exist_ok=True)
    row = {"schema_version": "gateway_control_operation.v1", "operation_id": operation_id,
           "state": "completed", "result": {"ok": True}, **overrides}
    path.write_text(json.dumps(row))
    return path


def test_legacy_completed_receipts_are_versioned_in_place_with_archive_tolerated(paths):
    first, second = _legacy(paths), _legacy(paths, 1)
    before = {path: path.read_bytes() for path in (first, second)}
    archive = paths.root / "archive" / "old"
    archive.mkdir(parents=True)
    (archive / "anything.json").write_text("not active")
    report = _sources(paths)[2]
    assert len(report["legacy_completed"]) == 2
    assert all(row["schema_version"] == "gateway_control_operation.v1" for row in report["legacy_completed"])
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert sorted(p.name for p in archive.iterdir()) == ["anything.json"]


@pytest.mark.parametrize("row", [{}, [], {"state": "completed"}, {"state": "executing"},
                                {"state": "terminal_unknown"}, {"schema_version": "future.v99"},
                                {"dispatch": {}}, {"result": "completed"}, {"operation_id": "different"}])
def test_unknown_or_inflight_legacy_control_still_blocks(paths, row):
    target = _legacy(paths, **row) if isinstance(row, dict) and row else _legacy(paths)
    if not row or isinstance(row, list) or row == {"state": "completed"}:
        target.write_text(json.dumps(row))
    with pytest.raises((StopInventoryBlocked, ValueError), match="control_operation_unsettled"):
        _sources(paths)


def test_local_owner_full_inventory_uses_existing_runtime_only(tmp_path, monkeypatch):
    case = stopped_home(tmp_path, monkeypatch)
    user = resolve_owner_home(case.home, OwnerIdentity.local_user("real-test-a"))
    user.home_dir.mkdir()
    RuntimeRepository(runtime_db_path(user.home_dir))
    process_session_store_root(user.home_dir, user.home_dir).mkdir(parents=True, exist_ok=True)
    inventory.prepare_standalone_read_facilities(case.home)
    snapshot = inventory.standalone_inventory(case.home, case.config, case.paths)
    assert {row["owner_id"] for row in snapshot["owners"]} == {"main", "real-test-a"}
    assert user.owner_id in snapshot["databases"]


def test_literal_uid_native_namespace_is_inspected_not_just_allowed(tmp_path, monkeypatch):
    case = stopped_home(tmp_path, monkeypatch)
    user = resolve_owner_home(case.home, OwnerIdentity.local_user("real-test-a"))
    user.home_dir.mkdir()
    RuntimeRepository(runtime_db_path(user.home_dir))
    literal = process_session_store_root(user.home_dir, user.home_dir).parent / "real-test-a"
    literal.mkdir()
    inventory.prepare_standalone_read_facilities(case.home)
    inventory.standalone_inventory(case.home, case.config, case.paths)
    (literal / ".process-sessions.redo.json").write_text("{}")
    with pytest.raises(StopInventoryBlocked, match="native_redo_requires_recovery"):
        inventory.standalone_inventory(case.home, case.config, case.paths)


@pytest.mark.parametrize("damage", ["nonempty", "symlink", "json-present", "young"])
def test_stop_cleanup_does_not_delete_unproven_orphans(tmp_path, monkeypatch, damage):
    case = stopped_home(tmp_path, monkeypatch)
    case.configure()
    case.paths.processing.mkdir(parents=True, exist_ok=True)
    lock = _orphan(case.paths)
    if damage == "nonempty":
        lock.write_bytes(b"unsettled")
        os.utime(lock, (time.time() - 90000,) * 2)
    elif damage == "symlink":
        outside = case.home / "not-a-lock"
        outside.write_bytes(b"")
        lock.unlink()
        lock.symlink_to(outside)
    elif damage == "json-present":
        lock.with_suffix("").write_text("{}")
    else:
        os.utime(lock, None)
    cleanup = json.loads(case.paths.state.read_text())["standalone_stop"]["cleanup"]
    with standalone_lifecycle_guard(case.paths.root) as held:
        fact = record_standalone_stop(case.context, held, cleanup)
    assert lock.exists()
    if damage != "young":
        assert fact["standalone_stop"]["blockers"]


def test_data_file_appearing_before_unlink_prevents_cleanup(tmp_path, monkeypatch):
    case = stopped_home(tmp_path, monkeypatch)
    case.configure()
    case.paths.processing.mkdir(parents=True, exist_ok=True)
    lock = _orphan(case.paths)
    original = inventory._missing_leaf
    calls = []

    def published(parent, name):
        calls.append(name)
        if len(calls) == 2:
            lock.with_suffix("").write_text("{}")
        return original(parent, name)

    monkeypatch.setattr(inventory, "_missing_leaf", published)
    cleanup = json.loads(case.paths.state.read_text())["standalone_stop"]["cleanup"]
    with standalone_lifecycle_guard(case.paths.root) as held:
        fact = record_standalone_stop(case.context, held, cleanup)
    assert lock.exists() and lock.with_suffix("").exists()
    assert fact["standalone_stop"]["blockers"]


def test_corrupt_current_receipt_cannot_use_legacy_completed_bypass(paths):
    target = _legacy(paths, schema_version="gateway_control_operation.v2")
    with pytest.raises(StopInventoryBlocked, match="control_operation_unsettled"):
        _sources(paths)
    assert target.exists()


def test_later_bad_receipt_is_not_swallowed_after_legacy_completion(paths):
    _legacy(paths)
    bad = _legacy(paths, 1, state="executing")
    with pytest.raises(StopInventoryBlocked) as rejected:
        _sources(paths)
    assert rejected.value.reason == "control_operation_unsettled"
    assert rejected.value.ref == "control_operations/" + bad.name


def test_missing_fcntl_on_orphan_never_deletes(paths, monkeypatch):
    lock = _orphan(paths)
    original = builtins.__import__

    def without_fcntl(name, *args, **kwargs):
        if name == "fcntl":
            raise ImportError("synthetic platform")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_fcntl)
    with pytest.raises(StopInventoryBlocked, match="processing_approval_lock_unsettled"):
        _sources(paths)
    assert lock.exists()


# LLM: 只在tmp使用真实审批writer和RuntimeDB领取/结算，不给决定补写state/status。
# 函数用途: 建立可精确核run/op/identity的历史决定，或保留相同协议的在途决定。
def _writer_history(case, index=0, *, complete=True, kind="foreground"):
    run_id, operation_id = f"run-writer-{index}", f"operation-writer-{index}"
    ids = case.repo.record_run_creation(owner_id=case.owner.owner_id, run_id=run_id)
    call = SimpleNamespace(call_id=f"call-{index}", tool_name="synthetic", run_id=run_id,
                           operation_id=operation_id, idempotency_key=f"key-{index}",
                           args_hash="a" * 64, turn_id=f"turn-{index}")
    store = ManagedOperationStore(case.repo)
    claimed = store.claim_tool_operation(ToolOperationClaimRequest(
        owner_id=case.owner.owner_id, run_id=run_id, task_id=ids["task_id"],
        operation_id=operation_id, tool=call.tool_name, args_hash=call.args_hash,
        idempotency_key=call.idempotency_key, idempotency_scope="operation", idempotency_namespace="test",
        holder=new_tool_operation_holder(), lease_expires_at=time.time() + 300, attempt_id=ids["attempt_id"]))
    assert claimed.action == "execute"
    request = build_tool_approval_request(call, request_id=f"gwreq-writer-{index}", round_number=1,
                                         call_index=0, description="临时历史审批")
    chunk = (command_approval_path(case.paths, case.owner.identity, request.request_id)
             if kind == "host-command" else case.paths.processing / "unused.chunks.jsonl")
    target = write_gateway_permission_decision(chunk, request, ToolApprovalDecision(request.permission_id, "approved"))
    assert not {"state", "status"}.intersection(json.loads(target.read_text()))
    if complete:
        store.finish_tool_operation(ToolOperationCompletionRequest(
            owner_id=case.owner.owner_id, run_id=run_id, operation_id=operation_id,
            holder_id=claimed.record.holder_id, generation=claimed.record.generation,
            status="succeeded", result={"ok": True}))
        assert case.repo.settle_agent_run(agent_run_id=ids["agent_run_id"], attempt_id=ids["attempt_id"],
                                          status="done")["settled"]
        assert case.repo.settle_task_run_if_agent_tree_terminal(
            task_run_id=ids["task_run_id"], task_id=ids["task_id"])["settled"]
    return target, ids, operation_id


# LLM: 31条只是合成历史批量，不代表生产31条已取样；停止和迁移沿原入口。
# 函数用途: 验证真实writer无终态字段的决定被规范结算证据放行且原地保留。
def test_31_real_writer_settled_approvals_stop_then_migrate(tmp_path, monkeypatch):
    case = stopped_home(tmp_path, monkeypatch)
    targets = [_writer_history(case, i, kind="host-command" if i % 2 else "foreground")[0] for i in range(31)]
    before = {target: target.read_bytes() for target in targets}
    case.configure()
    cleanup = json.loads(case.paths.state.read_text())["standalone_stop"]["cleanup"]
    with standalone_lifecycle_guard(case.paths.root) as held:
        fact = record_standalone_stop(case.context, held, cleanup)
    assert fact["standalone_stop"]["blockers"] == []
    assert all(target.read_bytes() == raw for target, raw in before.items())


# LLM: 同一真实writer，只有权威结算/身份受损；不按文案、年龄或空目录放行。
# 函数用途: 覆盖未消费、缺证据、错误binding和未知/在途/坏库的失败关闭。
@pytest.mark.parametrize("damage", ["pending", "missing-op", "missing-db", "corrupt-db",
    "binding-run_id", "binding-operation_id", "binding-tool_name", "binding-idempotency_key", "binding-args_hash",
    "missing-binding", "unknown", "no-settled", "no-ended", "run-created", "attempt-pending", "no-closed",
    "owner", "generation", "broken-payload", "missing-payload-key", "wrong-command-owner", "explicit-pending"])
def test_real_writer_unproven_history_still_blocks(tmp_path, monkeypatch, damage):
    case = stopped_home(tmp_path, monkeypatch)
    target, ids, op = _writer_history(case, complete=damage != "pending", kind="host-command"
                                     if damage == "wrong-command-owner" else "foreground")
    inventory.prepare_standalone_read_facilities(case.home)
    if damage != "pending":
        assert inventory.standalone_inventory(case.home, case.config, case.paths)
    if damage.startswith("binding-") or damage in {"missing-binding", "explicit-pending"}:
        row = json.loads(target.read_text())
        if damage == "missing-binding":
            del row["binding"]
        elif damage == "explicit-pending":
            row["state"] = "pending"
        else:
            row["binding"][damage.removeprefix("binding-")] = "wrong"
        target.write_text(json.dumps(row))
    elif damage == "missing-db":
        runtime_db_path(case.owner.home_dir).unlink()
    elif damage == "corrupt-db":
        runtime_db_path(case.owner.home_dir).write_bytes(b"not sqlite")
    elif damage == "wrong-command-owner":
        bucket = target.parents[3]
        wrong = bucket.with_name("0" * 64) / target.relative_to(bucket)
        wrong.parent.mkdir(parents=True)
        target.rename(wrong)
    elif damage != "pending":
        with case.repo._runtime_connection() as conn:
            if damage == "missing-op":
                conn.execute("DELETE FROM tool_operations WHERE operation_id=?", (op,))
            elif damage in {"unknown", "no-settled", "generation", "broken-payload", "missing-payload-key"}:
                if damage == "missing-payload-key":
                    payload = json.loads(conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id=?", (op,)).fetchone()[0])
                    del payload["idempotency_key"]
                    conn.execute("UPDATE tool_operations SET outcome_json=? WHERE operation_id=?", (json.dumps(payload), op))
                else:
                    column, value = {"unknown": ("status", "UNKNOWN"), "no-settled": ("settled_at", 0),
                        "generation": ("attempt_generation", 99), "broken-payload": ("outcome_json", "{")}[damage]
                    conn.execute(f"UPDATE tool_operations SET {column}=? WHERE operation_id=?", (value, op))
            elif damage in {"no-ended", "attempt-pending"}:
                column, value = ("ended_at", 0) if damage == "no-ended" else ("status", "pending")
                conn.execute(f"UPDATE agent_attempts SET {column}=? WHERE attempt_id=?", (value, ids["attempt_id"]))
            elif damage == "run-created":
                conn.execute("UPDATE agent_runs SET status='created' WHERE agent_run_id=?", (ids["agent_run_id"],))
            elif damage == "no-closed":
                conn.execute("UPDATE task_runs SET closed_at=0 WHERE task_run_id=?", (ids["task_run_id"],))
            elif damage == "owner":
                conn.execute("UPDATE tasks SET owner_id='other' WHERE task_id=?", (ids["task_id"],))
            conn.commit()
        # 写连接关闭可能回收WAL设施；由原准备口恢复，避免反例只测到sidecar缺失。
        inventory.prepare_standalone_read_facilities(case.home)
    with pytest.raises((StopInventoryBlocked, OSError, ValueError)) as rejected:
        inventory.standalone_inventory(case.home, case.config, case.paths)
    if damage not in {"corrupt-db", "broken-payload"}:
        assert rejected.value.reason == "processing_auxiliary_unsettled"


# LLM: 原runtime digest未含outcome_json/closed_at；新增读取事实必须进入原stop摘要比较。
# 函数用途: 保持合法终态，仅改变新读取责任，验证后继拒绝旧停止回执。
@pytest.mark.parametrize("change", ["payload", "closed-at"])
def test_real_writer_new_evidence_is_in_stable_stop_digest(tmp_path, monkeypatch, change):
    case = stopped_home(tmp_path, monkeypatch)
    _target, ids, op = _writer_history(case)
    case.configure()
    cleanup = json.loads(case.paths.state.read_text())["standalone_stop"]["cleanup"]
    with standalone_lifecycle_guard(case.paths.root) as held:
        fact = record_standalone_stop(case.context, held, cleanup)
    assert fact["standalone_stop"]["blockers"] == []
    before = inventory.standalone_inventory(case.home, case.config, case.paths)
    with case.repo._runtime_connection() as conn:
        if change == "payload":
            row = json.loads(conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id=?", (op,)).fetchone()[0])
            row["history_revision"] = 2
            conn.execute("UPDATE tool_operations SET outcome_json=? WHERE operation_id=?", (json.dumps(row), op))
        else:
            conn.execute("UPDATE task_runs SET closed_at=closed_at+1 WHERE task_run_id=?", (ids["task_run_id"],))
        conn.commit()
    inventory.prepare_standalone_read_facilities(case.home)
    assert inventory.standalone_inventory(case.home, case.config, case.paths) != before


# LLM: 前后完整文件字节核对，仓储仍是真实实现，只观察连接参数，不替换读结果。
# 函数用途: 验证新证据读取仅使用existing/readonly，不改审批、DB或已有文件。
def test_real_writer_evidence_inventory_is_readonly(tmp_path, monkeypatch):
    case = stopped_home(tmp_path, monkeypatch)
    _writer_history(case)
    inventory.prepare_standalone_read_facilities(case.home)
    original, calls = inventory.RuntimeRepository, []

    # LLM: 仅记录构造参数并调用原类，任何读写模式漂移都直接失败。
    # 函数用途: 确认审批库存连接不初始化或迁移现存库。
    def observed(path, **kwargs):
        assert kwargs == {"read_only": True, "existing_only": True}
        calls.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(inventory, "RuntimeRepository", observed)
    before = {str(path.relative_to(case.home)): path.read_bytes()
              for path in case.home.rglob("*") if path.is_file()}
    assert inventory.standalone_inventory(case.home, case.config, case.paths)
    assert calls == [runtime_db_path(case.owner.home_dir)]
    after = {str(path.relative_to(case.home)): path.read_bytes()
             for path in case.home.rglob("*") if path.is_file()}
    assert after == before


# LLM: 在原stop双读的准确中间观察点修改新证据；不是按mtime猜测变化。
# 函数用途: 新读取责任在首末采样间漂移时必须拒绝签发无blocker停止回执。
def test_real_writer_evidence_change_between_stop_samples_is_rejected(tmp_path, monkeypatch):
    case = stopped_home(tmp_path, monkeypatch)
    _target, _ids, op = _writer_history(case)
    case.configure()
    cleanup = json.loads(case.paths.state.read_text())["standalone_stop"]["cleanup"]

    # LLM: 真实SQL提交后由原准备口恢复读设施，只改变责任不伪造停止结果。
    # 函数用途: 在两次库存之间确定性发表另一合法终态payload。
    def between_samples():
        with case.repo._runtime_connection() as conn:
            row = json.loads(conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id=?", (op,)).fetchone()[0])
            row["history_revision"] = 2
            conn.execute("UPDATE tool_operations SET outcome_json=? WHERE operation_id=?", (json.dumps(row), op))
            conn.commit()
        inventory.prepare_standalone_read_facilities(case.home)
        return ()

    monkeypatch.setattr(stop, "model_call_drain_snapshot", between_samples)
    with standalone_lifecycle_guard(case.paths.root) as held:
        fact = record_standalone_stop(case.context, held, cleanup)
    assert fact["standalone_stop"]["sources"] is None
    assert fact["standalone_stop"]["blockers"] == [{"reason": "stop_sources_changed", "ref": ""}]


@pytest.mark.parametrize("current_state", ["settled", "running", "missing-ended", "bad-generation"])
# LLM: 真API换代保留旧终态操作；历史身份与当前执行权不能混为一谈。
# 函数用途: 合法后继已结算可迁移，在途或当前身份缺证据仍拒绝。
def test_settled_writer_history_survives_later_attempt(tmp_path, monkeypatch, current_state):
    case = stopped_home(tmp_path, monkeypatch)
    target, ids, _operation_id = _writer_history(case)
    before = target.read_bytes()
    current = case.repo.create_attempt(ids["agent_run_id"])
    assert current["attempt_id"] != ids["attempt_id"]
    if current_state != "running":
        assert case.repo.settle_agent_run(agent_run_id=ids["agent_run_id"], attempt_id=current["attempt_id"],
                                          status="done")["settled"]
        assert case.repo.settle_task_run_if_agent_tree_terminal(
            task_run_id=ids["task_run_id"], task_id=ids["task_id"])["settled"]
        if current_state != "settled":
            with case.repo._runtime_connection() as conn:
                if current_state == "missing-ended":
                    conn.execute("UPDATE agent_attempts SET ended_at=0 WHERE attempt_id=?", (current["attempt_id"],))
                else:
                    conn.execute("UPDATE agent_attempts SET attempt_generation=99 WHERE attempt_id=?",
                                 (current["attempt_id"],))
                conn.commit()
    inventory.prepare_standalone_read_facilities(case.home)
    if current_state != "settled":
        with pytest.raises(StopInventoryBlocked, match="processing_auxiliary_unsettled"):
            inventory.standalone_inventory(case.home, case.config, case.paths)
        return
    assert inventory.standalone_inventory(case.home, case.config, case.paths)
    case.configure()
    cleanup = json.loads(case.paths.state.read_text())["standalone_stop"]["cleanup"]
    with standalone_lifecycle_guard(case.paths.root) as held:
        fact = record_standalone_stop(case.context, held, cleanup)
    assert fact["standalone_stop"]["blockers"] == []
    assert target.read_bytes() == before


# === Source: agent_py_agent/tests/test_v13_w5_web_integrity_scope.py ===

@pytest.mark.parametrize("marker", ["runtime.db", "sessions", "workspace/runtime"])
def test_host_root_never_becomes_site_root(tmp_path, marker):
    marker_path = tmp_path / marker
    if marker == "runtime.db":
        marker_path.write_text("")
    else:
        marker_path.mkdir(parents=True)
    (tmp_path / "poster.html").write_text("<html>old poster</html>")
    script = tmp_path / "tasks/x/tmp/test.js"
    script.parent.mkdir(parents=True)
    script.write_text("console.log(1)")
    assert web._nearest_site_root(script, tmp_path) is None


def test_cjs_without_index_does_not_scan(tmp_path, monkeypatch):
    (tmp_path / "poster.html").write_text("<html>old poster</html>")
    script = tmp_path / "tasks/x/tmp/test.cjs"
    script.parent.mkdir(parents=True)
    script.write_text("console.log(1)")
    calls = []
    from agent_py_agent.agent.contracts import static_site_check as static_site
    monkeypatch.setattr(static_site, "check_static_site", lambda *args: calls.append(args))
    result = web.check_web_project_post_write(script, tmp_path)
    assert result.ok is True
    assert calls == []


def test_cjs_next_to_or_below_index_is_checked(tmp_path, monkeypatch):
    site = tmp_path / "site"
    script = site / "scripts/test.cjs"
    script.parent.mkdir(parents=True)
    script.write_text("console.log(1)")
    (site / "index.html").write_text("<html>website</html>")
    calls = []
    from agent_py_agent.agent.contracts import static_site_check as static_site

    def check(*args):
        calls.append(args)
        return static_site.StaticSiteCheckOutcome(static_site.StaticSiteCheckResult(str(site)), True, "")

    monkeypatch.setattr(static_site, "check_static_site", check)
    result = web.check_web_project_post_write(script, tmp_path)
    assert result.kind == "web_project"
    assert calls[0][0]["site_root"] == "site"


def test_workspace_boundary_cannot_be_crossed_for_index(tmp_path):
    (tmp_path / "index.html").write_text("<html>outside</html>")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = workspace / "test.cjs"
    script.write_text("")
    assert web._nearest_site_root(script, workspace) is None


def test_static_site_prunes_runtime_before_scandir(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<html><body>hello</body></html>")
    for name in ("local_store", "compact", "runs", "sessions", ".git", "__pycache__", "node_modules", "workspace/runtime"):
        root = tmp_path / name
        root.mkdir(parents=True)
        (root / "hidden.html").write_text("<a href='#'>ignored</a>")
    noise = tmp_path / "local_store"
    for number in range(10000):
        (noise / f"{number}.html").write_text("")
    original = os.scandir
    visited = []

    def observe(path):
        visited.append(Path(path).relative_to(tmp_path).as_posix())
        return original(path)

    monkeypatch.setattr(os, "scandir", observe)
    record = validator.run_static_site_check({"site_root": "."}, tmp_path)
    assert record.passed is True
    assert record.validation_result["checked_files"] == ["index.html"]
    assert set(visited) <= {".", "workspace"}


def test_static_site_excludes_runtime_even_in_explicit_scope(tmp_path):
    hidden = tmp_path / "sessions/hidden.html"
    hidden.parent.mkdir()
    hidden.write_text("<a href='#'>not part of site</a>")
    (tmp_path / "index.html").write_text("<html>site</html>")
    record = validator.run_static_site_check({"site_root": ".", "html_files": ["sessions/hidden.html"]}, tmp_path)
    assert "sessions/hidden.html" not in record.validation_result["checked_files"]


def test_static_site_reports_truncation_and_never_passes_partial_scan(tmp_path):
    for number in range(3):
        (tmp_path / f"{number}.html").write_text("<html><body>ok</body></html>")
    record = validator.run_static_site_check({"site_root": ".", "max_files": 1}, tmp_path)
    assert record.validation_result["scan_incomplete"] is True
    assert record.passed is False
    assert len(record.validation_result["checked_files"]) == 1


def test_canonical_workspace_alias_still_locates_site(tmp_path):
    root = tmp_path / "real"
    site = root / "site"
    site.mkdir(parents=True)
    (site / "index.html").write_text("<html>ok</html>")
    script = site / "test.cjs"
    script.write_text("")
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    assert web._nearest_site_root(alias / "site/test.cjs", alias) == site


@pytest.mark.parametrize("owner_kind", ["users", "groups"])
def test_canonical_provider_owner_without_markers_is_not_site(tmp_path, owner_kind):
    owner = tmp_path / "owners/providers/demo" / owner_kind / "one"
    script = owner / "tasks/x/tmp/test.js"
    script.parent.mkdir(parents=True)
    script.write_text("")
    (owner / "poster.html").write_text("<html>poster</html>")
    assert web._nearest_site_root(script, owner) is None


@pytest.mark.parametrize("root", ["sessions", "runs/nested", "workspace/runtime", "workspace/runtime/site"])
@pytest.mark.parametrize("explicit", [False, True])
def test_runtime_directory_cannot_become_site_root(tmp_path, monkeypatch, root, explicit):
    site = tmp_path / root
    site.mkdir(parents=True)
    (site / "hidden.html").write_text("<html><body>hidden</body></html>")
    visited = []
    original = os.scandir

    def observe(path):
        visited.append(Path(path))
        return original(path)

    monkeypatch.setattr(os, "scandir", observe)
    request = {"site_root": root}
    if explicit:
        request["html_files"] = ["hidden.html"]
    record = validator.run_static_site_check(request, tmp_path)
    assert record.passed is False
    assert record.validation_result["checked_files"] == []
    assert not visited


@pytest.mark.parametrize("scope", ["missing.html", "sessions/hidden.html", "../outside.html", "wrong.txt"])
def test_invalid_explicit_html_never_passes_as_empty_scope(tmp_path, scope):
    hidden = tmp_path / "sessions/hidden.html"
    hidden.parent.mkdir()
    hidden.write_text("<html>not site</html>")
    (tmp_path / "wrong.txt").write_text("not html")
    record = validator.run_static_site_check({"site_root": ".", "html_files": [scope]}, tmp_path)
    assert record.validation_result["checked_files"] == []
    assert record.validation_result["scan_incomplete"] is True
    assert record.passed is False


# === Source: agent_py_agent/tests/test_v13_w6_curator_task_file_and_dedupe.py ===

def _config(**changes):
    return replace(MemoryCuratorConfig(), **changes)


def _store_messages(root, count=1, *, text='SYNTHETIC_ONLY_RULE', channel='tui', created_at=6000.0):
    store = ConversationStore(root / 'conversations')
    messages = []
    for i in range(count):
        thread = store.threads.get_or_create({'canonical_user_id': 'SYNTHETIC_ONLY_USER', 'channel': channel,
            'channel_conversation_id': f'SYNTHETIC_ONLY_CHAT_{i}', 'channel_user_id': 'SYNTHETIC_ONLY_USER', 'now': created_at})
        messages.append(store.messages.append({'thread_id': thread.thread_id, 'role': 'user', 'channel': channel,
            'content': text, 'now': created_at + i, 'metadata': {'request_id': f'SYNTHETIC_ONLY_REQ_{i}',
            'dedupe_key': f'SYNTHETIC_ONLY_BROADCAST:{i}'}}))
    return store, messages


def _collect(root, store, *, tool_source=None, config=None):
    return collect_curator_inputs(message_source=CuratorMessageSource(store), audit_dir=root / 'audit',
        state=MemoryCuratorState(), config=config or _config(), tool_reference_source=tool_source)


def _artifact(root, message, path, *, ok=True, request_id=None, tool='read_file', body=None):
    output = body or ('SYNTHETIC_ONLY任务规则：重要改动独立复核。\n' * 500)
    digest = hashlib.sha256(output.encode()).hexdigest()
    call = 'SYNTHETIC_ONLY_CALL'
    request_id = request_id or message.metadata['request_id']
    artifact = root / 'frozen' / 'SYNTHETIC_ONLY_READ.json'
    artifact.parent.mkdir(parents=True, exist_ok=True)
    payload = {'kind': 'tool_output', 'tool': tool, 'call_id': call, 'run_id': 'SYNTHETIC_ONLY_RUN',
        'request_id': request_id, 'ok': ok, 'parameters': {'path': str(path)}, 'content': output,
        'sha256': digest, 'size_bytes': len(output.encode())}
    artifact.write_text(json.dumps(payload))
    audit = {'event_id': 'SYNTHETIC_ONLY_AUDIT', 'event_type': 'tool_call', 'tool': tool, 'tool_call_id': call,
        'tool_success': ok, 'status': 'ok' if ok else 'failed', 'effect_outcome': 'confirmed' if ok else 'failed',
        'thread_id': message.thread_id, 'request_id': request_id, 'run_id': 'SYNTHETIC_ONLY_RUN',
        'created_at': '1970-01-01T01:40:30+00:00'}
    audit_dir = root / 'audit'
    audit_dir.mkdir(exist_ok=True)
    (audit_dir / '1970-01-01.jsonl').write_text(json.dumps(audit) + '\n')
    row = {**payload, 'path': str(artifact)}
    source = CuratorToolReferenceSource(root, lambda owner, runs, limit: {'ok': True,
        'tool_outputs_by_run': {'SYNTHETIC_ONLY_RUN': [row]}})
    return source, artifact, digest


def test_task_file_evidence_attached_bounded(tmp_path):
    path = tmp_path / 'SYNTHETIC_ONLY_policy.md'
    path.write_text('已经变化的文件不该被策展器重新读取')
    store, messages = _store_messages(tmp_path, text=f'请完整阅读 `{path}` 并照做。')
    source, _, digest = _artifact(tmp_path, messages[0], path)
    batch = _collect(tmp_path, store, tool_source=source)
    evidence = getattr(batch.messages[0], 'referenced_files', ())
    assert len(evidence) == 1
    item = evidence[0]
    assert item['path'] == str(path.resolve()) and item['sha256'] == digest
    assert len(item['excerpt']) == 4000 and item['tool_call_id'] == 'SYNTHETIC_ONLY_CALL'
    assert '已经变化' not in item['excerpt']
    assert item['origin'] == 'user_referenced_file'
    assert batch.to_model_payload()['messages'][0]['referenced_files'] == list(evidence)


@pytest.mark.parametrize('mode', ['wrong_path', 'failed', 'other_request', 'other_tool', 'tampered', 'outside_owner'])
def test_unmatched_failed_or_untrusted_read_has_no_evidence(tmp_path, mode):
    path = tmp_path / 'SYNTHETIC_ONLY_policy.md'
    store, messages = _store_messages(tmp_path, text=f'完整阅读 `{path}`。')
    read_path = path.with_name('SYNTHETIC_ONLY_other.md') if mode == 'wrong_path' else path
    source, artifact, _ = _artifact(tmp_path, messages[0], read_path, ok=mode != 'failed',
        request_id='SYNTHETIC_ONLY_OTHER_REQ' if mode == 'other_request' else None,
        tool='run_command' if mode == 'other_tool' else 'read_file')
    if mode == 'tampered':
        payload = json.loads(artifact.read_text())
        payload['content'] += 'SYNTHETIC_ONLY_TAMPER'
        artifact.write_text(json.dumps(payload))
    if mode == 'outside_owner':
        source = replace(source, owner_root=tmp_path / 'SYNTHETIC_ONLY_OTHER_OWNER')
    batch = _collect(tmp_path, store, tool_source=source)
    assert not getattr(batch.messages[0], 'referenced_files', ())


def test_task_file_custom_budget_and_overall_budget(tmp_path):
    path = tmp_path / 'SYNTHETIC_ONLY_policy.md'
    store, messages = _store_messages(tmp_path, text=f'完整阅读 {path} 并照做。')
    source, _, _ = _artifact(tmp_path, messages[0], path)
    batch = _collect(tmp_path, store, tool_source=source, config=_config(task_file_evidence_max_chars=71))
    assert len(getattr(batch.messages[0], 'referenced_files', ())) == 1
    assert len(batch.messages[0].referenced_files[0]['excerpt']) == 71
    assert len(json.dumps(batch.to_model_payload(), ensure_ascii=False)) <= 40000


# 走真实配置快照和收集入口，不能靠给测试替身临时加属性绕过配置接线。
@pytest.mark.parametrize('budget', [0, 71, 40000])
def test_agent_config_file_evidence_budget_reaches_collect(tmp_path, budget):
    path = tmp_path / 'SYNTHETIC_ONLY_policy.md'
    store, messages = _store_messages(tmp_path, text=f'完整阅读 `{path}` 并照做。')
    body = 'SYNTHETIC_ONLY_FROZEN_RULE\n' * 500
    source, _, digest = _artifact(tmp_path, messages[0], path, body=body)
    config = MemoryCuratorConfig.from_agent_config(AgentConfig(
        memory_curator_task_file_evidence_max_chars=budget))
    batch = _collect(tmp_path, store, tool_source=source, config=config)
    assert len(batch.messages) == 1
    evidence = batch.messages[0].referenced_files
    if budget == 0:
        assert evidence == ()
    else:
        assert len(evidence) == 1
        assert evidence[0]['excerpt'] == body[:budget]
        assert evidence[0]['sha256'] == digest
    assert config.task_file_evidence_max_chars == budget


@pytest.mark.parametrize(('window', 'created_at', 'model_messages'), [
    (0, 6059.0, 2), (60, 6059.0, 2), (600, 6059.0, 1), (86400, 6599.0, 1),
])
def test_agent_config_dedupe_window_reaches_collect(tmp_path, window, created_at, model_messages):
    # 6059/6060 跨60秒桶，但仍处于同一个600秒桶；原始消息与游标必须始终保留两条。
    store, messages = _store_messages(tmp_path, 2, created_at=created_at)
    config = MemoryCuratorConfig.from_agent_config(AgentConfig(
        memory_curator_cross_thread_dedupe_window_seconds=window))
    batch = _collect(tmp_path, store, config=config)
    assert {message.message_id for message in batch.messages} == {message.message_id for message in messages}
    assert len(batch.to_model_payload()['messages']) == model_messages
    if window == 0:
        assert all(not message.broadcast for message in batch.messages)
    assert getattr(config, 'cross_thread_dedupe_window_seconds', 600) == window


def test_agent_config_default_revision_preserves_legacy_state():
    # 修复前真实默认快照的摘要；新默认字段不能使既有state误判为配置切换。
    assert MemoryCuratorConfig().revision() == 'curator-config-2a1d051db3fe348b'
    assert MemoryCuratorConfig.from_agent_config(AgentConfig()).revision() == MemoryCuratorConfig().revision()


@pytest.mark.parametrize(('field', 'value', 'default'), [
    ('task_file_evidence_max_chars', 0, 4000), ('task_file_evidence_max_chars', 71, 4000),
    ('cross_thread_dedupe_window_seconds', 0, 600), ('cross_thread_dedupe_window_seconds', 60, 600),
])
def test_agent_config_nondefault_revision_changes_and_restores(field, value, default):
    config = MemoryCuratorConfig.from_agent_config(AgentConfig(**{f'memory_curator_{field}': value}))
    assert config.revision() != MemoryCuratorConfig().revision()
    assert replace(config, **{field: default}).revision() == MemoryCuratorConfig().revision()


def test_real_tool_archive_and_control_plane_feed_task_evidence(tmp_path):
    from agent_py_agent.agent.memory_archive.control_plane import query_tool_output_refs_for_runs
    from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
        ExternalizeToolOutputRequest,
        externalize_tool_output_record,
    )

    path = tmp_path / 'SYNTHETIC_ONLY_rule.md'
    body = 'SYNTHETIC_ONLY正式规则：独立复核。'
    store, messages = _store_messages(tmp_path, text=f'请读 `{path}` 并照做。')
    message = messages[0]
    call, run = 'SYNTHETIC_ONLY_REAL_CALL', 'SYNTHETIC_ONLY_REAL_RUN'
    record = externalize_tool_output_record(ExternalizeToolOutputRequest(root=tmp_path, tool='read_file',
        call_id=call, output=body, ok=True, request_id=message.metadata['request_id'], run_id=run,
        parameters={'path': str(path), 'start_line': 1, 'end_line': 1}, force_externalize=True))
    audit = {'event_id': 'SYNTHETIC_ONLY_REAL_AUDIT', 'event_type': 'tool_call', 'tool': 'read_file',
        'tool_call_id': call, 'tool_success': True, 'status': 'ok', 'effect_outcome': 'confirmed',
        'thread_id': message.thread_id, 'request_id': message.metadata['request_id'], 'run_id': run,
        'created_at': '1970-01-01T01:40:30+00:00'}
    (tmp_path / 'audit').mkdir()
    (tmp_path / 'audit' / '1970-01-01.jsonl').write_text(json.dumps(audit) + '\n')
    source = CuratorToolReferenceSource(tmp_path, lambda owner, runs, limit:
        query_tool_output_refs_for_runs(owner, run_ids=runs, limit_per_run=limit))
    batch = _collect(tmp_path, store, tool_source=source)
    [evidence] = batch.messages[0].referenced_files
    assert evidence['excerpt'] == body and evidence['tool_call_id'] == call
    assert evidence['artifact_ref'] == record['artifact_ref']
    assert evidence['sha256'] == hashlib.sha256(body.encode()).hexdigest()
    assert evidence['hash_scope'] == 'verified_read_output'


def test_broadcast_actual_curator_runs_commit_one_daily_candidate_and_all_cursors(tmp_path, monkeypatch):
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.tests.curator_slice_test_support import expire_first_thread_read
    from agent_py_agent.tests.test_curator_observation_identity import _candidate, _output, _service

    store, messages = _store_messages(tmp_path, 12)
    by_id = {item.message_id: item for item in messages}

    class Backend:
        name = 'actual-batch-broadcast'
        calls = 0
        batches = []

        def generate_structured(self, prompt, *, response_schema):
            # 正式输入可能为任意合法短页；模型只回显当拍实际提供的结构化来源。
            payload = json.loads(prompt.rsplit('待提炼经历 JSON：\n', 1)[1])
            ids = [source['message_id'] for row in payload['messages']
                   for source in row.get('broadcast_sources', [row])]
            assert ids and len(ids) <= 6 and all(mid in by_id for mid in ids)
            self.calls += 1
            self.batches.append(ids)
            refs = [{'message_id': mid} for mid in ids]
            first = by_id[ids[0]]
            candidate = _candidate(first.message_id, 'SYNTHETIC_ONLY_RULE', 'SYNTHETIC_ONLY_SUBJECT')
            candidate.update(candidate_type='user_preference', source_message_refs=refs, promotion_target='user')
            output = _output(first, [candidate])
            output['processed_message_refs'] = refs
            output['daily_events'] = [{'event_type': 'decision', 'summary': 'SYNTHETIC_ONLY_RULE',
                'actor': 'user', 'origin': 'user_explicit', 'message_refs': refs, 'tool_refs': [],
                'artifact_refs': [], 'decisions': [], 'lessons': [], 'next_actions': []}]
            return ModelResponse(text=json.dumps(output), backend=self.name)

    backend = Backend()
    service = _service(tmp_path, backend, store)
    service.config = replace(service.config, batch_message_limit=6)
    fired = expire_first_thread_read(monkeypatch, store)
    expected = {item.thread_id: item.message_id for item in messages}
    results = []
    for _ in range(32):
        result = service.run(reason='admin')
        results.append(result)
        assert result.status in {'succeeded', 'busy'} and not result.failure_code, result
        assert 0 <= result.processed_messages <= 6, result
        if service.state_store.load().per_thread_cursors == expected:
            break
        assert result.processed_messages or 'message_scan_partial' in result.warnings, result
    else:
        pytest.fail(f'12条广播未在32片内全部提交: {results!r}')
    assert fired and 'message_scan_partial' in results[0].warnings
    [event] = service.daily_store.list(day='1970-01-01')
    [candidate] = service.candidate_service.list()
    assert event.sequence == 1 and not event.previous_event_id and len(event.message_refs) == 12
    assert candidate.occurrence_count == 1 and len(candidate.source_message_refs) == 12
    assert service.state_store.load().per_thread_cursors == expected
    assert sum(result.processed_messages for result in results) == 12
    assert {mid for batch in backend.batches for mid in batch} == set(by_id)
    assert backend.calls >= 2


def test_broadcast_interleaved_unprocessed_message_stops_contiguous_cursor(tmp_path):
    from agent_py_agent.agent.memory_store.curator_models import CuratorExtraction
    from agent_py_agent.agent.memory_store.curator_validation import (
        next_cursors,
        validate_extraction,
    )

    store, originals = _store_messages(tmp_path, 2)
    middle = store.messages.append({'thread_id': originals[0].thread_id, 'role': 'user', 'channel': 'tui',
        'content': 'SYNTHETIC_ONLY_UNRELATED', 'now': 6002})
    last = store.messages.append({'thread_id': originals[0].thread_id, 'role': 'user', 'channel': 'tui',
        'content': originals[0].content, 'now': 6003})
    batch = _collect(tmp_path, store)
    processed = tuple({'message_id': item.message_id} for item in (*originals, last))
    extraction = CuratorExtraction((), (), processed, (), (), (), {})
    validated = validate_extraction(extraction, batch, owner_id='SYNTHETIC_ONLY_OWNER')
    cursors = next_cursors({}, '', batch, validated)
    assert cursors.per_thread_cursors[originals[0].thread_id] == originals[0].message_id
    assert cursors.per_thread_cursors[originals[1].thread_id] == originals[1].message_id
    assert middle.message_id not in cursors.per_thread_cursors.values() and cursors.processed_messages == 2


def test_rule_notice_exact_budget_does_not_read_next_notice(tmp_path):
    from agent_py_agent.agent.memory_store.rule_notices import RuleNoticeStore

    store = RuleNoticeStore(tmp_path)
    first, second = 'SYNTHETIC_ONLY_A', 'SYNTHETIC_ONLY_B'
    for index, text in enumerate((first, second)):
        store.publish(memory_id=f'SYNTHETIC_ONLY_RULE_{index}', version=1, text=text)
    assert store.take('SYNTHETIC_ONLY_THREAD', max_chars=len(first)) == first
    assert store.take('SYNTHETIC_ONLY_THREAD', max_chars=len(second)) == second
    assert store.take('SYNTHETIC_ONLY_THREAD') == ''


def test_rule_notice_large_valid_publications_remain_self_readable(tmp_path):
    from agent_py_agent.agent.memory_store.rule_notices import RuleNoticeStore

    store = RuleNoticeStore(tmp_path)
    text = 'SYNTHETIC_ONLY_' + '界' * (40000 - len('SYNTHETIC_ONLY_'))
    for index in range(64):
        store.publish(memory_id=f'SYNTHETIC_ONLY_RULE_{index}', version=1, text=text, max_chars=40000)
    assert store.path.stat().st_size <= 2_097_152
    rows = store._read(store.path)['notices']
    assert rows and rows[-1]['memory_id'] == 'SYNTHETIC_ONLY_RULE_63'
    assert all(len(row['text']) == 40000 for row in rows)
    assert len(store.take('SYNTHETIC_ONLY_THREAD', max_chars=40000)) == 40000


def _persist_candidate_observations(committer, observations):
    changes, committed = committer._candidate_changes(SimpleNamespace(candidate_observations=tuple(observations),
        rejected_target_bindings=()))
    from agent_py_agent.agent.common.json_io import write_private_text_file_atomic_unlocked

    # 真实增量计划先建/写节点再发表唯一头，目录由正式私有writer建立。
    for path, text in changes.items():
        write_private_text_file_atomic_unlocked(path, text)
    return committed


def test_broadcast_12_threads_two_runs_one_daily(tmp_path):
    store, _ = _store_messages(tmp_path, 12)
    batch = _collect(tmp_path, store)
    # 游标仍保留全部原消息，提炼视图才聚合，不丢任何线程的处理身份。
    assert len(batch.messages) == 12
    payload = batch.to_model_payload()
    assert len(payload['messages']) == 1
    assert len(payload['messages'][0]['broadcast_sources']) == 12
    daily = DailyMemoryStore(tmp_path / 'memory' / 'daily')
    committer = object.__new__(CuratorBatchCommitter)
    committer.candidates = CandidateService(tmp_path / 'memory' / 'candidates.jsonl')
    for run, group in enumerate((batch.messages[:6], batch.messages[6:], batch.messages)):
        observations = []
        for message in group:
            ref = {**message.ref(), 'quote': message.full_content}
            daily.append(DailyMemoryEvent('decision', 'SYNTHETIC_ONLY_RULE', 'user', origin='user_explicit',
                message_refs=(ref,), created_at='1970-01-01T01:40:00+00:00', curator_run_id=f'SYNTHETIC_ONLY_RUN_{run}'))
            observations.append(CandidateObservation('user_preference', 'SYNTHETIC_ONLY_RULE', 'SYNTHETIC_ONLY_SUBJECT',
                MemoryScope('personal', 'personal'), 'user_explicit', source_message_refs=(ref,), evidence_refs=(ref,),
                observed_at='1970-01-01T01:40:00+00:00', promotion_target='user'))
        _persist_candidate_observations(committer, observations)
    events = daily.list(day='1970-01-01')
    assert len(events) == 1 and events[0].sequence == 1 and not events[0].previous_event_id
    rows = committer.candidates.readonly_rows()
    assert len(rows) == 1 and rows[0].occurrence_count == 1
    assert len(rows[0].source_message_refs) == 12
    assert len(events[0].message_refs) == 12


def test_different_windows_and_nonuser_sources_are_not_broadcast(tmp_path):
    store, _ = _store_messages(tmp_path, 2, channel='scheduler')
    batch = _collect(tmp_path, store)
    assert len(batch.to_model_payload()['messages']) == 2
    assert all('broadcast_hash' not in message.ref() for message in batch.messages)


def test_broadcast_does_not_collapse_semantic_whitespace(tmp_path):
    store, messages = _store_messages(tmp_path, 2, text="SYNTHETIC_ONLY printf 'a  b'")
    store.messages.append({'thread_id': messages[1].thread_id, 'role': 'user', 'channel': 'tui',
        'content': "SYNTHETIC_ONLY printf 'a b'", 'now': 6003})
    payload = _collect(tmp_path, store).to_model_payload()
    assert len(payload['messages']) == 2
    assert {row['content_preview'] for row in payload['messages']} == {
        "SYNTHETIC_ONLY printf 'a  b'", "SYNTHETIC_ONLY printf 'a b'"}


def test_broadcast_preserves_each_frozen_file_source(tmp_path):
    from agent_py_agent.agent.memory_store.curator_inputs import _with_broadcast_identity

    store, _ = _store_messages(tmp_path, 2)
    batch = _collect(tmp_path, store)
    messages = tuple(replace(message, referenced_files=({'path': '/SYNTHETIC_ONLY_rule.md',
        'sha256': 'a' * 64, 'excerpt': 'SYNTHETIC_ONLY_SAME_RULE',
        'tool_call_id': f'SYNTHETIC_ONLY_CALL_{index}'},)) for index, message in enumerate(batch.messages))
    batch = replace(batch, messages=_with_broadcast_identity(messages))
    view = batch.to_model_payload()['messages']
    assert len(view) == 1
    assert {source['referenced_files'][0]['tool_call_id'] for source in view[0]['broadcast_sources']} == {
        'SYNTHETIC_ONLY_CALL_0', 'SYNTHETIC_ONLY_CALL_1'}
    changed = replace(messages[1], referenced_files=({**messages[1].referenced_files[0], 'sha256': 'b' * 64,
        'excerpt': 'SYNTHETIC_ONLY_CHANGED_RULE'},))
    batch = replace(batch, messages=_with_broadcast_identity((messages[0], changed)))
    assert len(batch.to_model_payload()['messages']) == 2


def _record_instruction(committer, daily, message):
    ref = {**message.ref(), 'quote': message.full_content}
    daily.append(DailyMemoryEvent('decision', 'SYNTHETIC_ONLY_RULE', 'user', origin='user_explicit',
        message_refs=(ref,), created_at='1970-01-01T01:40:00+00:00'))
    observation = CandidateObservation('user_preference', 'SYNTHETIC_ONLY_RULE', 'SYNTHETIC_ONLY_SUBJECT',
        MemoryScope('personal', 'personal'), 'user_explicit', source_message_refs=(ref,), evidence_refs=(ref,),
        observed_at='1970-01-01T01:40:00+00:00', promotion_target='user')
    _persist_candidate_observations(committer, [observation])


def test_broadcast_single_message_batches_are_still_one_observation(tmp_path):
    store, _ = _store_messages(tmp_path, 2)
    config = _config(batch_message_limit=1)
    first = _collect(tmp_path, store, config=config)
    assert len(first.messages) == 1
    second = collect_curator_inputs(message_source=CuratorMessageSource(store), audit_dir=tmp_path / 'audit',
        state=MemoryCuratorState(per_thread_cursors={first.messages[0].thread_id: first.messages[0].message_id}), config=config)
    assert len(second.messages) == 1 and first.messages[0].thread_id != second.messages[0].thread_id
    committer = object.__new__(CuratorBatchCommitter)
    committer.candidates = CandidateService(tmp_path / 'memory' / 'candidates.jsonl')
    daily = DailyMemoryStore(tmp_path / 'memory' / 'daily')
    for message in (*first.messages, *second.messages, *first.messages, *second.messages):
        _record_instruction(committer, daily, message)
    events = daily.list(day='1970-01-01')
    rows = committer.candidates.readonly_rows()
    assert len(events) == 1 and len(events[0].message_refs) == 2
    assert len(rows) == 1 and rows[0].occurrence_count == 1 and len(rows[0].source_message_refs) == 2


def test_same_thread_repetition_is_not_a_cross_thread_broadcast(tmp_path):
    store, original = _store_messages(tmp_path)
    store.messages.append({'thread_id': original[0].thread_id, 'role': 'user', 'channel': 'tui',
        'content': original[0].content, 'now': 6001})
    batch = _collect(tmp_path, store)
    assert len(batch.to_model_payload()['messages']) == 2
    committer = object.__new__(CuratorBatchCommitter)
    committer.candidates = CandidateService(tmp_path / 'memory' / 'candidates.jsonl')
    daily = DailyMemoryStore(tmp_path / 'memory' / 'daily')
    for message in batch.messages:
        _record_instruction(committer, daily, message)
    assert len(daily.list(day='1970-01-01')) == 2
    assert committer.candidates.readonly_rows()[0].occurrence_count == 2


def test_current_symlink_cannot_prove_historical_file_binding(tmp_path):
    alias = tmp_path / 'SYNTHETIC_ONLY_alias.md'
    target = tmp_path / 'SYNTHETIC_ONLY_target.md'
    target.write_text('SYNTHETIC_ONLY_CURRENT_TARGET')
    alias.symlink_to(target)
    store, messages = _store_messages(tmp_path, text=f'请读 `{alias}`。')
    source, _, _ = _artifact(tmp_path, messages[0], target)
    batch = _collect(tmp_path, store, tool_source=source)
    assert not batch.messages[0].referenced_files


def test_broadcast_metadata_still_respects_whole_input_budget(tmp_path):
    store, original = _store_messages(tmp_path, text='SYNTHETIC_ONLY_RULE_' + 'x' * 300)
    for index in range(10):
        store.messages.append({'thread_id': original[0].thread_id, 'role': 'user', 'channel': 'tui',
            'content': f'SYNTHETIC_ONLY_RULE_{index}_' + 'x' * 300, 'now': 6001 + index})
    batch = _collect(tmp_path, store, config=_config(max_input_chars=2000))
    assert batch.messages
    assert len(json.dumps(batch.to_model_payload(), ensure_ascii=False)) <= 2000


@pytest.mark.parametrize('mode', ['missing', 'oversized', 'blob', 'input_budget'])
def test_missing_or_oversized_file_archive_degrades_without_fabricating_evidence(tmp_path, mode):
    path = tmp_path / 'SYNTHETIC_ONLY_policy.md'
    store, messages = _store_messages(tmp_path, text=f'请读 `{path}`。')
    source, artifact, _ = _artifact(tmp_path, messages[0], path)
    payload = json.loads(artifact.read_text())
    if mode == 'missing':
        artifact.rename(artifact.with_suffix('.SYNTHETIC_ONLY_missing'))
    elif mode == 'oversized':
        payload['SYNTHETIC_ONLY_padding'] = 'x' * 1_048_576
        artifact.write_text(json.dumps(payload))
    elif mode == 'blob':
        payload.pop('content')
        payload['blob_v1'] = {'path': '/SYNTHETIC_ONLY_unverified'}
        artifact.write_text(json.dumps(payload))
    config = _config(max_input_chars=2000) if mode == 'input_budget' else _config()
    batch = _collect(tmp_path, store, tool_source=source, config=config)
    assert len(batch.messages) == 1 and batch.messages[0].message_id == messages[0].message_id
    assert not batch.messages[0].referenced_files
    assert not batch.load_errors


def test_rule_notice_tail_once(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.runtime import loop_support
    from agent_py_agent.agent.prompting_parts.memory_context import memory_context_text
    from agent_py_agent.tests.memory_confirmation_fixtures import confirm_candidate
    from agent_py_agent.tests.test_ctxopt_loop_support import _record
    from agent_py_agent.tests.test_memory_promotion_v2 import _explicit, _runtime

    service, conversations, thread = _runtime(tmp_path)
    owner = service.persona.owner_home
    frozen = [_record('SYNTHETIC_ONLY_FROZEN', content='SYNTHETIC_ONLY_SYSTEM_PREFIX')]
    monkeypatch.setattr(loop_support, '_tool_snapshots_for_run', lambda *_: (None, None))
    monkeypatch.setattr(loop_support, '_routed_memory_context_for_request', lambda *a, **kw: SimpleNamespace(injected_sections=[]))
    monkeypatch.setattr(loop_support, '_formal_memories_for_request', lambda *a, **kw: frozen)
    monkeypatch.setattr(loop_support, '_resume_context_for_request', lambda *a, **kw: (SimpleNamespace(injected=False), ''))
    monkeypatch.setattr(loop_support, 'build_runtime_main_context_bundle', lambda *a, **kw: None)
    agent = SimpleNamespace(config=SimpleNamespace(memory_top_k=2, memory_rule_notices_enabled=True,
        memory_rule_notices_max_chars=1200), memory=service.long_term, home_paths=SimpleNamespace(owner_home_dir=owner))
    request = SimpleNamespace(context_scope='default', user_prompt='SYNTHETIC_ONLY_REQUEST', task_id='',
        task_attributes={'conversation_thread_id': 'SYNTHETIC_ONLY_THREAD_B'}, inject=['SYNTHETIC_ONLY_EXISTING_TAIL'])
    before = loop_support._prepare_runtime_context(agent, request)
    prefix = memory_context_text(before.memories).encode()
    candidate = _explicit(service, conversations, thread, content='SYNTHETIC_ONLY_RULE_NOTICE',
        candidate_type='working_agreement', subject_key='SYNTHETIC_ONLY_RULE')
    assert confirm_candidate(service, candidate.candidate_id).promoted
    notice_path = owner / 'memory' / 'rule_notices.json'
    assert notice_path.exists()
    stored = json.loads(notice_path.read_text())['notices']
    assert len(stored) == 1 and stored[0]['version'] == 1
    after = loop_support._prepare_runtime_context(agent, request)
    again = loop_support._prepare_runtime_context(agent, request)
    assert memory_context_text(after.memories).encode() == prefix == memory_context_text(again.memories).encode()
    assert after.runtime_injections[:-1] == before.runtime_injections
    assert after.runtime_injections[-1].count('SYNTHETIC_ONLY_RULE_NOTICE') == 1
    assert again.runtime_injections == before.runtime_injections
    # 同一正式条目换版本必须再通知一次，重复回执不能生成新通知。
    entry_id = service.long_term.all()[0].entry_id
    update = _explicit(service, conversations, thread, content='SYNTHETIC_ONLY_UPDATED_RULE',
        candidate_type='working_agreement', subject_key='SYNTHETIC_ONLY_RULE',
        proposed_action='replace', target_entry_id=entry_id)
    assert confirm_candidate(service, update.candidate_id).promoted
    newer = loop_support._prepare_runtime_context(agent, request)
    assert 'SYNTHETIC_ONLY_UPDATED_RULE' in newer.runtime_injections[-1]
    assert 'SYNTHETIC_ONLY_RULE_NOTICE' not in newer.runtime_injections[-1]
    assert loop_support._prepare_runtime_context(agent, request).runtime_injections == before.runtime_injections


def test_rule_notice_disabled_and_isolated_do_not_consume(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.runtime import loop_support
    from agent_py_agent.tests.memory_confirmation_fixtures import confirm_candidate
    from agent_py_agent.tests.test_memory_promotion_v2 import _explicit, _runtime

    service, conversations, thread = _runtime(tmp_path)
    candidate = _explicit(service, conversations, thread, content='SYNTHETIC_ONLY_PENDING_RULE',
        candidate_type='working_agreement', subject_key='SYNTHETIC_ONLY_SCOPE_RULE')
    assert confirm_candidate(service, candidate.candidate_id).promoted
    path = service.persona.owner_home / 'memory' / 'rule_notices.json'
    assert path.exists()
    # 只接管无关召回/恢复依赖，通知消费本身走生产实现。
    monkeypatch.setattr(loop_support, '_tool_snapshots_for_run', lambda *_: (None, None))
    monkeypatch.setattr(loop_support, '_routed_memory_context_for_request', lambda *a, **kw: SimpleNamespace(injected_sections=[]))
    monkeypatch.setattr(loop_support, '_formal_memories_for_request', lambda *a, **kw: [])
    monkeypatch.setattr(loop_support, '_resume_context_for_request', lambda *a, **kw: (SimpleNamespace(injected=False), ''))
    monkeypatch.setattr(loop_support, 'build_runtime_main_context_bundle', lambda *a, **kw: None)
    agent = SimpleNamespace(config=SimpleNamespace(memory_top_k=1, memory_rule_notices_enabled=False),
        memory=service.long_term, home_paths=SimpleNamespace(owner_home_dir=service.persona.owner_home))
    request = SimpleNamespace(context_scope='default', user_prompt='SYNTHETIC_ONLY_INPUT', task_id='',
        task_attributes={'conversation_thread_id': 'SYNTHETIC_ONLY_THREAD_B'}, inject=[])
    assert not loop_support._prepare_runtime_context(agent, request).runtime_injections
    agent.config.memory_rule_notices_enabled = True
    request.context_scope = 'task_local'
    assert not loop_support._prepare_runtime_context(agent, request).runtime_injections
    request.context_scope = 'default'
    assert 'SYNTHETIC_ONLY_PENDING_RULE' in loop_support._prepare_runtime_context(agent, request).runtime_injections[-1]


def test_user_notice_uses_formal_entry_and_late_callback_cannot_revive_old_rule(tmp_path):
    from agent_py_agent.agent.memory_store.rule_notices import (
        RuleNoticeStore,
        publish_promoted_rule,
    )
    from agent_py_agent.tests.test_memory_promotion_v2 import _runtime

    service, _, _ = _runtime(tmp_path)
    persona = service.persona
    path = persona.path_for('user')
    persona.versions_path.parent.mkdir(parents=True, exist_ok=True)
    old, new = 'SYNTHETIC_ONLY_OLD_RULE', 'SYNTHETIC_ONLY_NEW_RULE'
    ledger = []

    def formal_snapshot(text, version):
        # 隔离夹具构造已提交文档/版本；生产通知仍使用原仓库读取，不声称验证了正式写入事务。
        raw = '# USER\n\n- ' + text + '\n'
        path.write_text(raw)
        ledger.append({'target': 'user', 'sha256': hashlib.sha256(raw.encode()).hexdigest(), 'version': version})
        persona.versions_path.write_text(''.join(json.dumps(row) + '\n' for row in ledger))
        snapshot = persona.list_entries('user')
        assert snapshot['version'] == version
        return snapshot['entries'][0]['entry_id']

    first_id = formal_snapshot(old, 1)
    candidate = SimpleNamespace(candidate_type='user_preference', content=old, proposed_action='add',
        target_entry_id='', source_message_refs=(), scope={'scope_type': 'personal', 'scope_key': 'personal'})
    publish_promoted_rule(service, candidate, f'USER.md#{first_id}')
    new_id = formal_snapshot(new, 2)
    update = SimpleNamespace(**{**vars(candidate), 'content': new, 'proposed_action': 'replace', 'target_entry_id': first_id})
    publish_promoted_rule(service, update, f'USER.md#{new_id}')
    # 旧晋升的收尾晚到，也不能把旧条目/旧正文挂到新文档版本上。
    assert publish_promoted_rule(service, candidate, f'USER.md#{first_id}') is None
    store = RuleNoticeStore(persona.owner_home)
    [notice] = store._read(store.path)['notices']
    assert notice['text'] == new and notice['version'] == 2
    assert store.take('SYNTHETIC_ONLY_READER') == new


def test_hot_notice_reads_exact_formal_rule_not_delayed_candidate_body(tmp_path):
    from agent_py_agent.agent.memory_store.lessons import (
        HOT_SCHEMA_VERSION,
        HotRuleRecord,
        _render_hot,
    )
    from agent_py_agent.agent.memory_store.rule_notices import (
        RuleNoticeStore,
        publish_promoted_rule,
    )
    from agent_py_agent.tests.test_memory_promotion_v2 import _runtime

    service, _, _ = _runtime(tmp_path)
    rule = HotRuleRecord(HOT_SCHEMA_VERSION, 'SYNTHETIC_ONLY_HOT', 'SYNTHETIC_ONLY_CANDIDATE',
        'SYNTHETIC_ONLY_LESSON', 'SYNTHETIC_ONLY_LESSON_REF', 'SYNTHETIC_ONLY_FORMAL_RULE',
        3, ('SYNTHETIC_ONLY_EVIDENCE',), '2026-11-02T00:00:00+00:00')
    service.hot.path.write_text(_render_hot([rule]))
    candidate = SimpleNamespace(candidate_type='hot_rule', content='SYNTHETIC_ONLY_STALE_BODY',
        proposed_action='add', target_entry_id='', source_message_refs=(), scope={})
    reference = 'memory-hot.md#SYNTHETIC_ONLY_HOT'
    notice = publish_promoted_rule(service, candidate, reference)
    assert notice['text'] == rule.rule
    service.hot.path.write_text(_render_hot([]))
    assert publish_promoted_rule(service, candidate, reference) is None
    # 已发布提醒不是正式权威；这个反例只核验晚到收尾不会新增一条已离开HOT的规则。
    store = RuleNoticeStore(service.persona.owner_home)
    assert len(store._read(store.path)['notices']) == 1


# === Source: agent_py_agent/tests/test_v13_w7_detection_lifecycle.py ===

# LLM: 每次都由真实鉴权 HTTP 消费请求，再验证标准信封。
# 函数用途: 发送业务请求并核验成功或失败状态。
def _send(native, action, params, *, key=None, revision=None, user='business-alice', status=200):
    code, body = harness.v13_call(native, action, params, user=user,
        idempotency_key=key, expected_revision=revision)
    assert code == status, body
    assert body['state'] == ('accepted' if status == 202 else 'completed' if status == 200 else 'failed'), body
    if status in {200, 202}:
        assert body['error'] is None, body
    else:
        assert body['data'] == {}, body
    return body


# LLM: 空间由冻结真实入口创建，不预置虚构业务空间。
# 函数用途: 创建当前 HTTP 用户的测试空间。
def _space_w7_detection(native):
    token = uuid.uuid4().hex
    return _send(native, 'spaces.create', {'name': '检测空间-' + token},
                 key='lifecycle-space-' + token)['data']['space_id']


# LLM: 测试草案是输入，不是替代服务器返回的假响应。
# 函数用途: 组装合法的规则草案。
def _draft():
    return {'name': '固定规则', 'severity': 'medium', 'query': {'language': 'nl', 'text': '固定查询'}}


# LLM: 原生入口必须实际保存 pending 提案。
# 函数用途: 创建可继续评审的提案。
def _proposal(native, sid, *, key=None):
    data = _send(native, 'detection_proposals.create',
        {'space_id': sid, 'title': '检测提案', 'rule': _draft(), 'mitre_techniques': ['T1059']},
        key=key or 'proposal-create-' + uuid.uuid4().hex)['data']
    return data['proposal']


# LLM: 规则由 monitors 原生创建，测试不通过手写 JSON 绕过其领域检查。
# 函数用途: 创建可供调优与基线关联的规则。
def _rule(native, sid, *, scheduled=False):
    params = {**_draft(), 'space_id': sid}
    if scheduled:
        params.update(enabled=True, schedule={'kind': 'every', 'every_seconds': 60})
    return _send(native, 'monitors.rules.create', params,
                 key='monitor-create-' + uuid.uuid4().hex)['data']['rule']


# LLM: owner 路径从已真实解析的 HTTP 服务中取，不按用户名拼路径。
# 函数用途: 取得本测试唯一调用者的 owner Store。
def _store(native):
    services = list(native[0]._business_services.values())
    assert len(services) == 1
    return V13Store(services[0].owner_home, owner_id=services[0].owner_id)


# LLM: W8 种子完整使用真实字段名和规范实体结构。
# 函数用途: 生成一条可被聚合的规范告警。
def _alert(owner, sid, rule_id, alert_id, *, value='host-a', at='2026-10-01T01:00:00+00:00'):
    return {'alert_id': alert_id, 'owner_id': owner, 'space_id': sid, 'rule_id': rule_id,
        'title': '检测事件', 'description': '', 'severity': 'medium', 'status': 'new',
        'verdict': 'true_positive', 'ai_confidence': None, 'disposition': None, 'source': 'monitor',
        'external_ref': None, 'entities': [{'type': 'host', 'value': value}], 'techniques': ['T1059'],
        'assignee': None, 'case_id': None, 'tags': [], 'evidence_refs': [], 'acknowledged_at': None,
        'resolved_at': None, 'revision': 1, 'created_at': at, 'updated_at': at}


# LLM: 唯一可控信号是 override_verdict，不增加虚构 verdict 或 entity 字段。
# 函数用途: 生成一条真实 W8 形状反馈。
def _feedback(alert, override_id, *, verdict='false_positive', at='2026-10-01T02:00:00+00:00'):
    return {'override_id': override_id, 'alert_id': alert['alert_id'], 'owner_id': alert['owner_id'],
        'space_id': alert['space_id'], 'rule_id': alert['rule_id'], 'original_verdict': 'true_positive',
        'override_verdict': verdict, 'reason': '分析师复核', 'analyst': 'analyst-a', 'source': 'override',
        'created_at': at, 'updated_at': at, 'revision': 1}


# LLM: 使用真实 Store 事务种子，不手写底座文件或回执。
# 函数用途: 保存告警和反馈以驱动 HTTP 调优。
def _seed_feedback(native, sid, rule_id, *, count=2):
    store = _store(native)
    alerts = [_alert(store.owner_id, sid, rule_id, 'alert-' + str(index), value='host-' + str(index))
              for index in range(count)]
    harness.v13_seed(store.owner_home, 'soc_alerts', {row['alert_id']: row for row in alerts})
    facts = [_feedback(row, 'override-' + str(index)) for index, row in enumerate(alerts)]
    harness.v13_seed(store.owner_home, 'soc_feedback', {row['override_id']: row for row in facts})
    return alerts




# LLM: 原 issue 示例无需默认空间解析，也不许空成功掩盖未保存提案。
# 函数用途: 验证 pending 列表、过滤、分页游标及失效条件。
def test_list_example_status_pending_without_space_id(v13_native):
    sid = _space_w7_detection(v13_native)
    first = _proposal(v13_native, sid)
    _proposal(v13_native, sid)
    data = _send(v13_native, 'detection_proposals.list', {'status': 'pending', 'limit': 1})['data']
    assert len(data['items']) == 1 and data['next_cursor'] is not None
    second = _send(v13_native, 'detection_proposals.list',
        {'status': 'pending', 'limit': 1, 'cursor': data['next_cursor']})['data']
    assert len(second['items']) == 1 and data['items'] != second['items']
    assert first in data['items'] + second['items']
    failure = _send(v13_native, 'detection_proposals.list',
        {'status': 'approved', 'cursor': data['next_cursor']}, status=410)
    assert failure['error']['code'] == 'CURSOR_EXPIRED'


# LLM: 同键等参回放必须保持完整业务结果，换参必须明确冲突。
# 函数用途: 验证创建状态和幂等冲突。
def test_create_starts_pending(v13_native):
    sid = _space_w7_detection(v13_native)
    first = _proposal(v13_native, sid, key='proposal-fixed-create-key')
    assert first['status'] == 'pending' and first['promoted_rule_id'] is None
    assert _proposal(v13_native, sid, key='proposal-fixed-create-key') == first
    bad = _send(v13_native, 'detection_proposals.create',
        {'space_id': sid, 'title': '其它提案', 'rule': _draft()}, key='proposal-fixed-create-key', status=409)
    assert bad['error']['code'] == 'IDEMPOTENCY_CONFLICT'


# LLM: 缺省只能选择当前 owner 唯一活动空间，零个和多个候选都不能猜测。
# 函数用途: 经真实 HTTP 验证可选空间创建的明确解析策略。
@pytest.mark.parametrize('count,status,code', [(0, 404, 'RESOURCE_NOT_FOUND'), (1, 200, None), (2, 409, 'STATE_CONFLICT')])
def test_create_optional_space_uses_unique_active_space(v13_native, count, status, code):
    spaces = [_space_w7_detection(v13_native) for _index in range(count)]
    result = _send(v13_native, 'detection_proposals.create', {'title': '缺省空间提案', 'rule': _draft()},
        key='default-space-create-key', status=status)
    if status == 200:
        assert result['data']['proposal']['space_id'] == spaces[0]
    else:
        assert result['error']['code'] == code


# LLM: 缺记录与跨 owner 都是 404，不泄露提案存在性。
# 函数用途: 验证 get 的可见性边界。
def test_get_and_404(v13_native):
    row = _proposal(v13_native, _space_w7_detection(v13_native))
    assert _send(v13_native, 'detection_proposals.get', {'proposal_id': row['proposal_id']})['data']['proposal'] == row
    for proposal_id, user in [('absent', 'business-alice'), (row['proposal_id'], 'business-bob')]:
        body = _send(v13_native, 'detection_proposals.get', {'proposal_id': proposal_id}, user=user, status=404)
        assert body['error']['code'] == 'RESOURCE_NOT_FOUND'


# LLM: 同键重放不得增加第二条评论或改写 author。
# 函数用途: 验证评论原子追加与作者绑定。
def test_comment_appends_with_author(v13_native):
    row = _proposal(v13_native, _space_w7_detection(v13_native))
    params = {'proposal_id': row['proposal_id'], 'text': '已核对数据源'}
    data = _send(v13_native, 'detection_proposals.comment', params, key='proposal-comment-key')['data']
    assert data['proposal']['comments'][0]['author'] == row['author']
    assert len(data['proposal']['comments']) == 1
    assert _send(v13_native, 'detection_proposals.comment', params, key='proposal-comment-key')['data'] == data


# LLM: 记录 CAS 不得与集合版本混淆；其它提案写入不能使本记录 CAS 失效。
# 函数用途: 验证评审转换、旧版本拒绝与 rejected 终态。
def test_decide_transitions_and_terminal_conflict(v13_native):
    sid = _space_w7_detection(v13_native)
    row = _proposal(v13_native, sid)
    _proposal(v13_native, sid)
    params = {'proposal_id': row['proposal_id'], 'decision': 'request_changes'}
    first = _send(v13_native, 'detection_proposals.decide', params,
        key='proposal-decide-changes', revision=row['revision'])['data']['proposal']
    assert first['status'] == 'changes_requested'
    stale = _send(v13_native, 'detection_proposals.decide', params,
        key='proposal-decide-stale', revision=row['revision'], status=409)
    assert stale['error']['code'] == 'REVISION_CONFLICT'
    rejected = _send(v13_native, 'detection_proposals.decide', {**params, 'decision': 'reject'},
        key='proposal-decide-reject', revision=first['revision'])['data']['proposal']
    failed = _send(v13_native, 'detection_proposals.decide', {**params, 'decision': 'approve'},
        key='proposal-decide-terminal', revision=rejected['revision'], status=409)
    assert failed['error']['code'] == 'STATE_CONFLICT'


# LLM: 晋升必须创建原生可读规则，且同键回放不能重复创建。
# 函数用途: 验证批准前门禁、origin、CAS 和正式晋升。
def test_promote_requires_approved_and_creates_monitor_rule_once(v13_native):
    sid = _space_w7_detection(v13_native)
    row = _proposal(v13_native, sid)
    params = {'proposal_id': row['proposal_id']}
    failed = _send(v13_native, 'detection_proposals.promote', params,
        key='promotion-unapproved-key', revision=row['revision'], status=409)
    assert failed['error']['code'] == 'STATE_CONFLICT'
    approved = _send(v13_native, 'detection_proposals.decide', {**params, 'decision': 'approve'},
        key='promotion-approve-key', revision=row['revision'])['data']['proposal']
    result = _send(v13_native, 'detection_proposals.promote', params,
        key='promotion-success-key', revision=approved['revision'])['data']
    assert result['proposal']['status'] == 'promoted'
    assert result['rule']['origin'] == 'proposal'
    assert result['proposal']['promoted_rule_id'] == result['rule']['rule_id']
    assert _send(v13_native, 'detection_proposals.promote', params,
        key='promotion-success-key', revision=approved['revision'])['data'] == result
    listed = _send(v13_native, 'monitors.rules.list', {'space_id': sid})['data']['items']
    assert listed == [result['rule']]


# LLM: 只按 override_verdict 和规范 entities 推导建议，不采信展示 verdict。
# 函数用途: 验证真实误报证据、最新改判去重及稳定编号。
def test_tuning_suggestions_derive_from_false_positive_feedback(v13_native):
    sid = _space_w7_detection(v13_native)
    rule = _rule(v13_native, sid)
    alerts = _seed_feedback(v13_native, sid, rule['rule_id'])
    first = _send(v13_native, 'detection_tuning.list', {'rule_id': rule['rule_id']})['data']
    assert len(first['items']) == 2
    assert {row['field'] for row in first['items']} == {'host'}
    assert {row['value'] for row in first['items']} == {'host-0', 'host-1'}
    assert all(row['false_positive_count'] == 1 for row in first['items'])
    store = _store(v13_native)
    before = store.revision('detection_tuning')
    assert _send(v13_native, 'detection_tuning.list', {'rule_id': rule['rule_id']})['data'] == first
    assert store.revision('detection_tuning') == before
    later = _feedback(alerts[0], 'override-later', verdict='true_positive', at='2026-10-02T01:00:00+00:00')
    harness.v13_seed(store.owner_home, 'soc_feedback', {later['override_id']: later})
    second = _send(v13_native, 'detection_tuning.list', {'rule_id': rule['rule_id']})['data']['items']
    assert len(second) == 1 and second[0]['value'] == 'host-1'


# LLM: 摘要计数来自当前真实建议，预计降噪没有回测分母时必须为 null。
# 函数用途: 验证建议统计不编造降噪效果。
def test_tuning_summary_counts(v13_native):
    sid = _space_w7_detection(v13_native)
    rule = _rule(v13_native, sid)
    _seed_feedback(v13_native, sid, rule['rule_id'])
    summary = _send(v13_native, 'detection_tuning.summary', {'space_id': sid})['data']
    assert summary == {'rules_with_suggestions': 1, 'open': 2, 'applied': 0, 'dismissed': 0,
                       'estimated_alert_reduction': None, 'coverage': 'complete'}


# LLM: stale CAS 不能附加排除项；成功后规则和建议通过同一 HTTP 入口回读。
# 函数用途: 验证调优记录 CAS、source、原子状态和幂等重放。
def test_apply_adds_exclusion_with_rule_cas(v13_native):
    sid = _space_w7_detection(v13_native)
    rule = _rule(v13_native, sid)
    _seed_feedback(v13_native, sid, rule['rule_id'], count=1)
    suggestion = _send(v13_native, 'detection_tuning.list', {'rule_id': rule['rule_id']})['data']['items'][0]
    params = {'rule_id': rule['rule_id'], 'suggestion_id': suggestion['suggestion_id']}
    stale = _send(v13_native, 'detection_tuning.apply', params, key='tuning-apply-stale-key',
                  revision=rule['revision'] + 1, status=409)
    assert stale['error']['code'] == 'REVISION_CONFLICT'
    first = _send(v13_native, 'detection_tuning.apply', params, key='tuning-apply-success',
                  revision=rule['revision'])['data']
    assert first['suggestion']['status'] == 'applied'
    assert len(first['rule']['exclusions']) == 1
    assert first['rule']['exclusions'][0]['source'] == 'tuning'
    assert first['rule']['exclusions'][0]['value'] == suggestion['value']
    assert _send(v13_native, 'detection_tuning.apply', params, key='tuning-apply-success',
                 revision=rule['revision'])['data'] == first
    assert _send(v13_native, 'monitors.rules.get', {'rule_id': rule['rule_id']})['data']['rule'] == first['rule']


# LLM: 调优后的原生调度必须包含排除项，不能只改 monitor_rules JSON 让执行仍用旧提示词。
# 函数用途: 经真实 HTTP 和 SchedulerRepository 验证调优原生镜像重绘。
def test_apply_rerenders_native_scheduler_instruction(v13_native):
    from agent_py_agent.agent.assets.script_store_support import delivery_scheduler
    sid = _space_w7_detection(v13_native)
    rule = _rule(v13_native, sid, scheduled=True)
    assert rule['scheduler_job_id'] is not None
    _seed_feedback(v13_native, sid, rule['rule_id'], count=1)
    row = _send(v13_native, 'detection_tuning.list', {'rule_id': rule['rule_id']})['data']['items'][0]
    store = _store(v13_native)
    scheduler = delivery_scheduler(store.owner_home, store.owner_id)
    before = scheduler.get_job(rule['scheduler_job_id'])
    result = _send(v13_native, 'detection_tuning.apply',
        {'rule_id': rule['rule_id'], 'suggestion_id': row['suggestion_id']},
        key='tuning-scheduler-instruction', revision=rule['revision'])['data']
    after = scheduler.get_job(rule['scheduler_job_id'])
    assert after['job_id'] == result['rule']['scheduler_job_id']
    assert after['version'] > before['version']
    assert json.loads(after['prompt'].partition('\n')[2])['exclusions'] == result['rule']['exclusions']


# LLM: 后续新增同实体证据也不能使 dismissed 重开。
# 函数用途: 验证 sticky dismissed、无重复读写及禁止再次应用。
def test_dismiss_is_sticky(v13_native):
    sid = _space_w7_detection(v13_native)
    rule = _rule(v13_native, sid)
    alerts = _seed_feedback(v13_native, sid, rule['rule_id'], count=1)
    row = _send(v13_native, 'detection_tuning.list', {'rule_id': rule['rule_id']})['data']['items'][0]
    params = {'rule_id': rule['rule_id'], 'suggestion_id': row['suggestion_id'], 'reason': '已确认业务用途'}
    first = _send(v13_native, 'detection_tuning.dismiss', params, key='tuning-dismiss-key')['data']
    assert first['suggestion']['status'] == 'dismissed'
    store = _store(v13_native)
    new_alert = {**alerts[0], 'alert_id': 'alert-new'}
    new_feedback = _feedback(new_alert, 'override-new')
    harness.v13_seed(store.owner_home, 'soc_alerts', {'alert-new': new_alert})
    harness.v13_seed(store.owner_home, 'soc_feedback', {'override-new': new_feedback})
    revision = store.revision('detection_tuning')
    rows = _send(v13_native, 'detection_tuning.list', {'rule_id': rule['rule_id']})['data']['items']
    assert rows == [first['suggestion']]
    assert store.revision('detection_tuning') == revision
    failed = _send(v13_native, 'detection_tuning.apply',
        {'rule_id': rule['rule_id'], 'suggestion_id': row['suggestion_id']}, key='tuning-dismissed-apply',
        revision=rule['revision'], status=409)
    assert failed['error']['code'] == 'STATE_CONFLICT'


# LLM: 预览必须在建议尚未物化时也零写，不仅仅比较规则字段。
# 函数用途: 验证 auto_tune 全量应用与 dry_run 的全部业务文件零变化。
def test_auto_tune_applies_all_open_exclusions_or_previews(v13_native):
    sid = _space_w7_detection(v13_native)
    rule = _rule(v13_native, sid)
    _seed_feedback(v13_native, sid, rule['rule_id'])
    store = _store(v13_native)
    root = store.owner_home / 'data' / 'business_v13'
    before = {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}
    params = {'rule_id': rule['rule_id'], 'dry_run': True}
    preview = _send(v13_native, 'detection_tuning.auto_tune', params, key='auto-tune-preview-key',
        revision=rule['revision'])['data']
    assert preview['dry_run'] and preview['rule'] is None and len(preview['applied']) == 2
    after = {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}
    assert after == before
    first = _send(v13_native, 'detection_tuning.auto_tune', {**params, 'dry_run': False},
        key='auto-tune-apply-key', revision=rule['revision'])['data']
    assert len(first['applied']) == 2 and all(row['status'] == 'applied' for row in first['applied'])
    assert len(first['rule']['exclusions']) == 2
    assert {row['source'] for row in first['rule']['exclusions']} == {'auto_tune'}
    assert _send(v13_native, 'detection_tuning.auto_tune', {**params, 'dry_run': False},
        key='auto-tune-apply-key', revision=rule['revision'])['data'] == first


# LLM: 基线必须使用准确窗口与真实分母，缺失反馈不能被解释为零误报。
# 函数用途: 验证实算基线、坏数据排除及反馈最新改判去重。
def test_baselines_list_and_create(v13_native):
    sid = _space_w7_detection(v13_native)
    rule = _rule(v13_native, sid)
    alerts = _seed_feedback(v13_native, sid, rule['rule_id'])
    store = _store(v13_native)
    broken = {**alerts[0], 'alert_id': 'broken', 'created_at': None}
    harness.v13_seed(store.owner_home, 'soc_alerts', {'broken': broken, 'duplicate': alerts[0]})
    last = _feedback(alerts[1], 'override-final', verdict='true_positive', at='2026-10-01T03:00:00+00:00')
    harness.v13_seed(store.owner_home, 'soc_feedback', {'override-final': last})
    window = {'since': '2026-10-01T00:00:00+00:00', 'until': '2026-10-03T00:00:00+00:00'}
    params = {'space_id': sid, 'rule_id': rule['rule_id'], 'window': window, 'metric': 'alerts_per_day'}
    first = _send(v13_native, 'detection_proposals.baselines.create', params, key='baseline-alert-rate')['data']['baseline']
    assert first['value'] == 1.0
    ratio = _send(v13_native, 'detection_proposals.baselines.create', {**params, 'metric': 'fp_ratio'},
        key='baseline-fp-ratio')['data']['baseline']
    assert ratio['value'] == 0.5
    assert _send(v13_native, 'detection_proposals.baselines.create', params,
        key='baseline-alert-rate')['data']['baseline'] == first
    listed = _send(v13_native, 'detection_proposals.baselines.list', {'space_id': sid})['data']['items']
    assert len(listed) == 2 and first in listed and ratio in listed
    bad = _send(v13_native, 'detection_proposals.baselines.create',
        {**params, 'window': {'since': window['until'], 'until': window['since']}}, key='baseline-bad-window', status=400)
    assert bad['error']['code'] == 'INVALID_SCHEMA'










# LLM: 原规则和最多 200 建议共享同一 CAS 事务；重放不能再改 revision 或追加排除项。
# 函数用途: 经真实 HTTP 验证自动调优超过旧 100 条限制及 200 条契约边界。
@pytest.mark.parametrize('count', [101, 200])
def test_auto_tune_full_contract_batch_is_atomic_and_replay_safe(v13_native, count):
    sid = _space_w7_detection(v13_native)
    rule = _rule(v13_native, sid)
    _seed_feedback(v13_native, sid, rule['rule_id'], count=count)
    params = {'rule_id': rule['rule_id'], 'dry_run': False}
    first = _send(v13_native, 'detection_tuning.auto_tune', params,
        key='full-contract-batch-key', revision=rule['revision'])['data']
    assert len(first['applied']) == count
    saved = _store(v13_native).get('monitor_rules', rule['rule_id'])
    assert len(saved['exclusions']) == count and saved['revision'] == rule['revision'] + 1
    suggestions = _store(v13_native).list('detection_tuning')
    assert len(suggestions) == count and all(row['status'] == 'applied' for row in suggestions)
    assert _send(v13_native, 'detection_tuning.auto_tune', params,
        key='full-contract-batch-key', revision=rule['revision'])['data'] == first
    assert _store(v13_native).get('monitor_rules', rule['rule_id']) == saved










# LLM: 只种入规范已持久化终态，真实 HTTP get 必须触发 W0 注册观察器并更新提案。
# 函数用途: 验证终态重读恢复路径，而非只直接调用 complete_evaluation。
@pytest.mark.parametrize('state', ['completed', 'failed'])
def test_async_jobs_get_writes_bound_proposal_through_http(v13_native, state):
    sid = _space_w7_detection(v13_native)
    public = _proposal(v13_native, sid)
    store = _store(v13_native)
    proposal = store.get('detection_proposals', public['proposal_id'])
    job_id, at = 'job-http-terminal-observation', proposal['created_at']
    proposal.update(status='evaluating', revision=proposal['revision'] + 1, evaluations=[{
        'job_id': job_id, 'mode': 'eval', 'state': 'accepted', 'summary': None, 'at': at}])
    result = {'proposal_id': proposal['proposal_id'], 'mode': 'eval', 'matches': None,
              'estimated_false_positive_ratio': None, 'findings': ['缺少可回测证据'], 'coverage': 'unknown'}
    job = {'job_id': job_id, 'owner_id': store.owner_id, 'kind': 'detection_proposal_evaluation',
        'action': 'detection_proposals.evaluate', 'subject_id': public['author'], 'space_id': sid,
        'agent_id': 'agent-terminal-fixture', 'task_id': 'task-terminal-fixture',
        'operation_id': 'operation-terminal-fixture', 'state': state,
        'result': result if state == 'completed' else None,
        'error': None if state == 'completed' else {'code': 'JOB_TASK_FAILED', 'message': '任务失败'},
        'revision': 1, 'created_at': at, 'updated_at': at}
    harness.v13_seed(store.owner_home, 'detection_proposals', {proposal['proposal_id']: proposal})
    harness.v13_seed(store.owner_home, 'async_jobs', {job_id: job})
    observed = _send(v13_native, 'async_jobs.get', {'job_id': job_id})['data']
    current = _send(v13_native, 'detection_proposals.get', {'proposal_id': proposal['proposal_id']})['data']['proposal']
    assert observed['state'] == state and observed['result'] == job['result']
    assert current['status'] == 'pending' and current['evaluations'][0]['summary'] == job['result']
    assert current['evaluations'][0]['state'] == state and len(current['evaluations']) == 1
    assert _send(v13_native, 'async_jobs.get', {'job_id': job_id})['data'] == observed
    assert _send(v13_native, 'detection_proposals.get', {'proposal_id': proposal['proposal_id']})['data']['proposal'] == current








# LLM: 参数闭合、缺 CAS 和未知动作须在领域写入前拒绝。
# 函数用途: 经真实 HTTP 验证错误信封。
@pytest.mark.parametrize('action,params,key,revision,code', [
    ('detection_proposals.create', {'title': 'test', 'rule': _draft(), 'unknown': True}, 'schema-error-key', None, 'INVALID_SCHEMA'),
    ('detection_proposals.decide', {'proposal_id': 'missing', 'decision': 'approve'}, 'missing-cas-key', None, 'INVALID_SCHEMA'),
    ('detection_proposals.unknown', {}, None, None, 'UNSUPPORTED_ACTION'),
])
def test_w7_detection_envelopes(v13_native, action, params, key, revision, code):
    body = _send(v13_native, action, params, key=key, revision=revision, status=400)
    assert body['error']['code'] == code


# LLM: 别名只映射规范动作，不建立另一套提案状态或授权路径。
# 函数用途: 经真实 HTTP 验证 monitors.proposals 别名和发现映射。
def test_monitors_proposals_aliases_resolve_to_detection_proposals(v13_native):
    sid = _space_w7_detection(v13_native)
    row = _proposal(v13_native, sid)
    assert _send(v13_native, 'monitors.proposals.get', {'proposal_id': row['proposal_id']})['data']['proposal'] == row
    assert _send(v13_native, 'monitors.proposals.list', {'status': 'pending'})['data']['items'] == [row]
















# === Source: agent_py_agent/tests/test_v13_w7_scripts.py ===

_native_gateway = harness.v13_native


# LLM: 原生审批读口要求真实队列目录已初始化；只补测试服务器启动条件，不创建票据或替换 reader。
# 函数用途: 在原 HTTP 服务器上初始化待处理目录，让审批读取具备真实来源。
@pytest.fixture
def v13_native(_native_gateway):
    server, agent = _native_gateway
    server.paths.processing.mkdir(parents=True, exist_ok=True)
    return server, agent








# LLM: 每个错误都核对真实运输状态、闭合失败信封和准确错误码。
# 函数用途: 断言正式业务失败响应。
def assert_error(result, status, code):
    actual, body = result
    assert actual == status, body
    assert body['state'] == 'failed' and body['data'] == {}, body
    assert body['error']['code'] == code, body






















# LLM: Gateway/owner/dispatcher/runner 全链路真实运行，不用手写 JSON 代替服务端响应。
# 函数用途: 验证 #73-1/6/7/10 的真实 HTTP 往返与跨 owner 隔离。
def test_http_crud_run_and_owner_isolation(v13_native):
    space_id = v13_space(v13_native)
    params = {'space_id': space_id, 'script_id': 'http-collect', 'name': 'HTTP采集', 'code': 'print(\'{"wire":true}\')'}
    status, body = v13_call(v13_native, 'scripts.create', params, user='business-alice',
        idempotency_key='http-create-script-key-0001')
    assert status == 200 and body['error'] is None, body
    status, body = v13_call(v13_native, 'scripts.list', {'space_id': space_id}, user='business-alice')
    assert status == 200 and body['data']['items'][0]['script_id'] == 'http-collect', body
    assert_error(v13_call(v13_native, 'scripts.get', {'script_id': 'http-collect'}, user='business-bob'),
        404, 'RESOURCE_NOT_FOUND')
    status, body = v13_call(v13_native, 'scripts.run', {'script_id': 'http-collect', 'space_id': space_id},
        user='business-alice', idempotency_key='http-run-script-key-0001')
    assert status == 200 and body['state'] == 'completed' and body['error'] is None, body
    run = body['data']['run']
    assert run['ok'] is True and run['output'] == {'wire': True}, run
    status, result = v13_call(v13_native, 'scripts.runs.get', {'execution_id': run['execution_id']}, user='business-alice')
    assert status == 200 and result['data']['run'] == run, result
    assert_error(v13_call(v13_native, 'scripts.runs.get', {'execution_id': run['execution_id']}, user='business-bob'),
        404, 'RESOURCE_NOT_FOUND')


# LLM: 发现走正式扩展目录，冻结目录不被脚本动作污染，未知动作仍使用原错误码。
# 函数用途: 验证 #73-9 路由对应动作发现与 #73-10 信封。
def test_route_map_actions_are_discoverable_in_extensions(v13_native):
    status, body = v13_call(v13_native, 'system.capabilities.extensions', {}, user='business-alice')
    assert status == 200 and body['error'] is None, body
    expected = {'scripts.list', 'scripts.get', 'scripts.create', 'scripts.update',
        'scripts.delete', 'scripts.run', 'scripts.runs.get'}
    assert expected <= set(body['data']['supported_actions'])
    assert_error(v13_call(v13_native, 'scripts.unregistered', {}, user='business-alice'), 400, 'UNSUPPORTED_ACTION')
    assert_error(v13_call(v13_native, 'scripts.run', {'script_id': 'absent', 'query': 'free-form'},
        user='business-alice', idempotency_key='http-invalid-schema-key-01'), 400, 'INVALID_SCHEMA')




# LLM: 合成无效 ticket 只是拒绝反例；跨 owner 读口为 partial 时不能把未知缺口判成不存在。
# 函数用途: 独立验证冻结审批读取与模型业务请求不能决定人工票据。
def test_http_approval_decision_is_human_only(v13_native):
    status, body = v13_call(v13_native, 'approvals.list', {}, user='business-alice')
    assert status == 200 and body['error'] is None and isinstance(body['data']['items'], list), body
    assert_error(v13_call(v13_native, 'approvals.get', {'approval_id': 'synthetic-absent-ticket'},
        user='business-alice'), 503, 'HOST_NOT_READY')
    assert_error(v13_call(v13_native, 'approvals.decide', {'approval_id': 'synthetic-absent-ticket',
        'decision': 'approved', 'response_ticket': 'synthetic-invalid-ticket'}, user='business-alice',
        idempotency_key='forbidden-approval-key-0002', expected_revision=0), 403, 'CAPABILITY_DENIED')




# LLM: 真实 ScriptsTool 的 runtime_policy 交给原 ActionPolicy，不能以 metadata 绕过 ask 门。
# 函数用途: 验证高风险派工所依赖的原生工具审批策略不被 W7 改写。
def test_native_scripts_tool_requires_approval_in_ask_mode(tmp_path):
    from agent_py_agent.agent.tooling.action_policy import ActionPolicy, ActionPolicyRequest
    from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
    from agent_py_agent.tests._tool_runtime_harness import (
        canonical_test_call,
        runtime_snapshot_for_tools,
    )
    native = ScriptsTool(tmp_path)
    snapshot = runtime_snapshot_for_tools({'scripts': native})
    call = canonical_test_call(snapshot, 'scripts', {'action': 'run', 'script_id': 'registered', 'inputs': {}})
    decision = ActionPolicy().decide(ActionPolicyRequest(call, snapshot, tmp_path, approval_mode='ask'))
    assert decision.status == 'ask'
    assert not list(tmp_path.glob('**/main.py'))




















# LLM: 原生目录操作使用 POSIX 描述符；枚举结束后再 fstat，排除采样器自身的临时目录 FD。
# 函数用途: 取得当前进程真实打开的描述符身份，不引入额外测试依赖。
def _script_fd_snapshot():
    directory = next(path for path in (Path('/proc/self/fd'), Path('/dev/fd')) if path.is_dir())
    with os.scandir(directory) as entries:
        numbers = [int(entry.name) for entry in entries if entry.name.isdecimal()]
    result = {}
    for number in numbers:
        try:
            status = os.fstat(number)
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
        else:
            result[number] = (status.st_dev, status.st_ino, status.st_mode)
    return result






def _script_delete_proof(directory, script_id):
    matches = [json.loads(path.read_text()) for path in directory.glob('*.json')]
    matches = [row for row in matches if row.get('schema_version') == 'script-config-proof.v1'
               and row.get('action') == 'scripts.delete' and row.get('script_id') == script_id]
    assert len(matches) == 1, matches
    return matches[0]














# LLM: 此组只验证已准入记录的消费，不代替上面的真实派工测试；规范任务创建不发布 wake。
# 函数用途: 在受限环境也能覆盖真实 managed 结算、观察与脚本终态恢复。









# === Source: agent_py_agent/tests/test_v13_w7_simulation_sessions.py ===







# LLM: 测试通过真实鉴权运输层，不替产品绕过 schema 或 owner 门。
# 函数用途: 发起原生业务请求并读取信封。
def _call(host, action, params=None, *, key=None, revision=None, user='business-alice'):
    request = {'action': action, 'request_id': 'w7-' + uuid.uuid4().hex, 'params': params or {}}
    if key is not None:
        request['idempotency_key'] = key
    if revision is not None:
        request['expected_revision'] = revision
    status, _, raw = native_request(host, 'POST', '/client/business', request, user=user)
    return status, json.loads(raw)


# LLM: 空间由冻结接口真实创建，测试不能假定一个预置空间存在。
# 函数用途: 准备本次会话所属空间。
def _space_w7_simulation(host):
    status, body = _call(host, 'spaces.create', {'name': 'W7演练空间'}, key='w7-simulation-space-create')
    assert status == 200, body
    return body['data']['space_id']


# LLM: 辅助函数只组装有效请求，不替被测对象生成业务结果。
# 函数用途: 创建一个可继续验证的会话。
def _session(host):
    sid = _space_w7_simulation(host)
    params = {'space_id': sid, 'scenario': 'service_recovery', 'title': '服务恢复桌面推演'}
    status, body = _call(host, 'purple_team.tabletop.create', params, key='w7-simulation-session-create')
    assert status == 200, body
    return body['data']['session']
