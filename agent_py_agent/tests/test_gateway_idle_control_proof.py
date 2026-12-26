"""控制回执按目录证明跳过静置历史，超时及单条损坏各自续核。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_s4_5g_idle_floor import DAY, _full_pass, _receipt, _settle_directory


def test_resume_entry_interrupted_after_read(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path)
    now = 100 * DAY
    path = _receipt(paths, "young", updated_at=now)
    _settle_directory(paths)
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(ops, "time", SimpleNamespace(monotonic=lambda: clock.value))
    reads = []
    original = ops._control_retention_raw

    def read(root, name):
        reads.append(name)
        clock.value = 1.0
        return original(root, name)

    monkeypatch.setattr(ops, "_control_retention_raw", read)
    first = ops.prune_terminal_control_operations(paths, now=now, retention_days=7, max_ms=25)
    assert first["budget_exhausted"] and paths.root not in ops._CONTROL_RETENTION_PROOFS
    # 已读完的年轻终态本片就登记，下片只接续列名，不再开同一回执。
    assert _full_pass(paths, now=now)["examined"] == 0
    assert reads == [path.name]
    assert paths.root in ops._CONTROL_RETENTION_PROOFS
    assert _full_pass(paths, now=now)["examined"] == 0


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_demo")])
def test_corruption_is_isolated_and_in_place_repair_rechecked(tmp_path, monkeypatch, owner):
    paths = gateway_paths_from_root(tmp_path)
    now = 100 * DAY
    good = _receipt(paths, "young", updated_at=now, owner=owner)
    broken = _receipt(paths, "broken", updated_at=now - 8 * DAY, owner=owner)
    saved = broken.read_bytes()
    broken.write_bytes(b"{")
    _settle_directory(paths)
    _full_pass(paths, now=now, max_entries=1)
    assert paths.root in ops._CONTROL_RETENTION_PROOFS
    reads = []
    original = ops._control_retention_raw

    def read(root, name):
        reads.append(name)
        return original(root, name)

    monkeypatch.setattr(ops, "_control_retention_raw", read)
    _full_pass(paths, now=now)
    assert reads == [] and broken.exists()
    broken.write_bytes(saved)
    _full_pass(paths, now=now)
    assert not broken.exists() and good.exists()


def test_busy_retirement_retries_only_outstanding_receipt(tmp_path, monkeypatch):
    from contextlib import nullcontext

    paths = gateway_paths_from_root(tmp_path)
    now = 100 * DAY
    young = _receipt(paths, "young", updated_at=now)
    old = _receipt(paths, "contended", updated_at=now - 8 * DAY)
    _settle_directory(paths)
    with monkeypatch.context() as blocked:
        blocked.setattr(ops, "try_gateway_control_operation_transition", lambda *a: nullcontext(False))
        _full_pass(paths, now=now)
    assert old.exists()
    reads = []
    original = ops._control_retention_raw

    def read(root, name):
        reads.append(name)
        return original(root, name)

    monkeypatch.setattr(ops, "_control_retention_raw", read)
    _full_pass(paths, now=now)
    assert young.name not in reads
    assert reads == [old.name, old.name] and not old.exists()
