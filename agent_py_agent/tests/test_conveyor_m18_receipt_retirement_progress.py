from __future__ import annotations

import os
from dataclasses import replace

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

DAY = 86400
NOW = 20 * DAY


def _receipt(paths, name, *, state="completed", updated_at=DAY):
    owner = OwnerIdentity("local", "user", "main")
    scope = GatewayControlScope("main", "local", "chat", {"message_id": name}, resolved_owner=owner)
    operation, digest = ops.gateway_control_operation_identity(scope, "/stop")
    receipt = ops._new_control_operation_receipt(scope, "stop", "/stop", operation, digest)
    receipt = replace(receipt, state=state, updated_at=updated_at,
                      result={"kind": "stop", "ok": True, "message": "done"} if state == "completed" else {})
    path = ops.gateway_control_operation_path(paths, operation)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 走生产回执写者，读回同样走生产读者，保证退役对象与真实产物同形。
    ops._write_control_operation_json(path, receipt.to_dict())
    assert ops.read_gateway_control_operation(paths, operation) == receipt
    return path


def _prune(paths, **budget):
    return ops.prune_terminal_control_operations(paths, now=NOW, retention_days=7, **budget)


def test_standalone_service_retires_expired_receipts(tmp_path):
    paths = gateway_paths_from_root(tmp_path.resolve())
    expired = _receipt(paths, "expired")
    recent = _receipt(paths, "recent", updated_at=NOW - DAY)
    pending = _receipt(paths, "pending", state="executing")
    sidecar = expired.with_name(expired.name + ".lock")
    sidecar.touch(mode=0o600)
    with standalone_lifecycle_guard(paths.root):
        result = _prune(paths, max_ms=500)
    assert result == dict(examined=3, removed=1, kept_nonterminal=1, kept_referenced=0, budget_exhausted=False)
    assert not expired.exists() and recent.exists() and pending.exists() and sidecar.exists()


def test_retirement_without_dir_fd_verifies_paths_and_keeps_ambiguous_objects(tmp_path, monkeypatch):
    monkeypatch.setattr(ops.nofollow_fs, "_DIR_FD_SUPPORTED", False)
    paths = gateway_paths_from_root(tmp_path.resolve() / "gateway")
    expired = _receipt(paths, "expired")
    recent = _receipt(paths, "recent", updated_at=NOW - DAY)
    pending = _receipt(paths, "pending", state="executing")
    linked = _receipt(paths, "linked")
    os.link(linked, tmp_path / "second-link.json")
    sidecar = expired.with_name(expired.name + ".lock")
    sidecar.touch(mode=0o600)
    outside = _receipt(gateway_paths_from_root(tmp_path.resolve() / "elsewhere"), "outside")
    alias = expired.parent / outside.name
    if os.name != "nt":
        alias.symlink_to(outside)
    zero = ops.prune_terminal_control_operations(paths, now=NOW, retention_days=0)
    assert zero["examined"] == zero["removed"] == 0 and not list(paths.root.glob("*.lock"))
    with standalone_lifecycle_guard(paths.root):
        result = _prune(paths, max_ms=500)
    assert result["kept_nonterminal"] == 1 and not result["budget_exhausted"]
    assert recent.exists() and pending.exists() and linked.exists() and sidecar.exists() and outside.exists()
    assert os.name == "nt" or alias.is_symlink()
    assert result["removed"] == 1 and result["kept_referenced"] == 0 and not expired.exists()
    assert ops.read_gateway_control_operation(paths, recent.stem).operation_id == recent.stem




def test_retirement_keeps_a_receipt_which_changes_before_unlink(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path.resolve() / "gateway")
    path = _receipt(paths, "racing")
    from contextlib import contextmanager

    original = ops.try_gateway_control_operation_transition
    calls = []

    @contextmanager
    def changed(root, operation):
        if operation == path.stem and not calls:
            calls.append(operation)
            _receipt(paths, "racing", state="executing")
        with original(root, operation) as acquired:
            yield acquired
    monkeypatch.setattr(ops, "try_gateway_control_operation_transition", changed)
    with standalone_lifecycle_guard(paths.root):
        result = _prune(paths, max_ms=500)
    assert len(calls) == 1 and not result["removed"] and path.exists()
