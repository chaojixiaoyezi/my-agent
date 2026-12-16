"""差量只能折入已经见到的完整 JSON；没有可核对的来源时不交接。"""
from __future__ import annotations

import json
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation import decision_reach_counts as counts
from agent_py_agent.tests import test_storage_second_rollback as cycle


@pytest.mark.parametrize("change", ["absent", "replace_all", "changed_again"])
def test_pending_source_must_be_confirmed_before_handoff(tmp_path, monkeypatch, change):
    ctx = cycle._home(tmp_path, monkeypatch)
    root = ctx.roots[0]
    domain = cycle.core.MAINTENANCE
    path = cycle._file(root, domain)
    confirm = cycle.state._confirm
    writes = [{"example": 2}]

    def write_then_confirm(owner, entry, *args):
        if entry is domain and owner.path.parent == root:
            cycle.json_io.write_private_json_file_atomic(path, writes.pop())
        return confirm(owner, entry, *args)

    with monkeypatch.context() as step:
        step.setattr(cycle.state, "_confirm", write_then_confirm)
        ctx.runner.tick()
    assert not writes and cycle._phases(root)[domain.name] == "delta_pending"
    with monkeypatch.context() as step:
        if change == "absent":
            path.unlink()
        elif change == "replace_all":
            # 库行仍等于原快照，完整替换可以连最后一个旧键也不保留。
            cycle.json_io.write_private_json_file_atomic(path, {"other": 3})
            cycle._export(ctx)
            assert cycle._phases(root)[domain.name] == "exported"
            assert json.loads(path.read_bytes()) == {"other": 3}
            return
        else:
            writes.append({"example": 3})
            step.setattr(cycle.state, "_confirm", write_then_confirm)
        assert cycle.wiring.main(["storage", "export-back", "--all"]) == 1
    assert not writes and cycle._phases(root)[domain.name] == "delta_pending"
    assert cycle.activation._raised(root) and not cycle.control.pending(ctx.home)
    if change == "absent":
        assert not path.exists()
    else:
        assert json.loads(path.read_bytes()) == {"example": 3}
    latest = {"example": 4, "other": 3}
    cycle.json_io.write_private_json_file_atomic(path, latest)
    cycle._export(ctx)
    assert json.loads(path.read_bytes()) == latest


def _race_file_replacement(ctx, monkeypatch, domain):
    root = ctx.roots[0]
    path = cycle._file(root, domain)
    hour = int(time.time() // 3600) * 3600
    if domain is cycle.core.DECISION:
        expired = str(hour - counts._RETAIN_SECONDS - 3600)
        old = {"schema": counts.SCHEMA, "hours": {expired: {"planning": {"called": 1}}}}
        latest = {"schema": counts.SCHEMA, "hours": {str(hour): {"planning": {"called": 2}}}}
    else:
        old, latest = {"obsolete": 1, "keep": 2}, {"keep": 3}
    cycle.json_io.write_private_json_file_atomic(path, old)
    snapshots = cycle.state._snapshots
    landed = []

    def replace_before_commit(owner, entry, *, check_only=False):
        image = snapshots(owner, entry, check_only=check_only)
        if owner == root and entry is domain and not check_only and not landed:
            assert not cycle.core.route(path, domain).require_route()
            if domain is cycle.core.DECISION:
                counts._merge_file(path, {(hour, "planning", "called"): 2})
            else:
                cycle._foreground(root, domain, latest, moved=False)
            landed.append(json.loads(path.read_bytes()))
        return image

    with monkeypatch.context() as step:
        step.setattr(cycle.state, "_snapshots", replace_before_commit)
        ctx.runner.tick()
    assert landed == [latest] and cycle._phases(root)[domain.name] == "delta_pending"
    with pytest.raises(cycle.state.OwnerStateError, match="OWNER_STATE_DELTA_PENDING"):
        cycle.core.route(path, domain).snapshot()
    return root, path, latest


@pytest.mark.parametrize("domain", cycle.core.DOMAINS, ids=lambda d: d.name)
@pytest.mark.parametrize("forward", [True, False], ids=["foreground", "freeze"])
def test_complete_delta_removes_old_keys_and_can_be_exported(tmp_path, monkeypatch, domain, forward):
    ctx = cycle._home(tmp_path, monkeypatch)
    root, path, latest = _race_file_replacement(ctx, monkeypatch, domain)
    if forward:
        assert cycle.state.activate(root, domain, ready=True).state == "imported"
        with cycle.core.writer(path, domain) as current:
            assert current.require_route() and current.snapshot().payload(domain) == latest
            current.update(lambda payload: {**payload, "next": 4})
        latest["next"] = 4
        assert cycle.core.route(path, domain).snapshot().payload(domain) == latest
    cycle._export(ctx)
    assert json.loads(path.read_bytes()) == latest


@pytest.mark.parametrize("diverged", [True, False], ids=["changed_table", "partial_domain"])
def test_replacement_requires_both_whole_file_contract_and_unchanged_rows(tmp_path, monkeypatch, diverged):
    ctx = cycle._home(tmp_path, monkeypatch)
    root = ctx.roots[0]
    domain = cycle.core.CURSOR if diverged else replace(cycle.core.CURSOR, whole_file_after_export=False)
    path = cycle._file(root, domain)
    assert cycle.activation.raise_storage_generation(root / "runtime.db")
    assert cycle.state.activate(root, domain, ready=True).state == "imported"
    if diverged:
        cycle._foreground(root, domain, {"example": 2, "new": True}, moved=True)
    before = cycle.state.read_snapshot(root, domain)
    incoming = {"example": 3} if diverged else {"replacement": 4}
    cycle.json_io.write_private_json_file_atomic(path, incoming)
    code = "CORE_STATE_SOURCE_CONFLICT" if diverged else "OWNER_STATE_DELETE_UNCONFIRMED"
    with pytest.raises(cycle.state.OwnerStateError, match=code):
        cycle.state.activate(root, domain, ready=True)
    assert cycle.state.read_snapshot(root, domain) == before
    assert json.loads(path.read_bytes()) == incoming
