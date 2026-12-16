"""差量只能折入已经见到的完整 JSON；没有可核对的来源时不交接。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.tests import test_storage_second_rollback as cycle


@pytest.mark.parametrize("change", ["absent", "ambiguous", "changed_again"])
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
        elif change == "ambiguous":
            cycle.json_io.write_private_json_file_atomic(path, {"other": 3})
        else:
            writes.append({"example": 3})
            step.setattr(cycle.state, "_confirm", write_then_confirm)
        assert cycle.wiring.main(["storage", "export-back", "--all"]) == 1
    assert not writes and cycle._phases(root)[domain.name] == "delta_pending"
    assert cycle.activation._raised(root) and not cycle.control.pending(ctx.home)
    if change == "absent":
        assert not path.exists()
    else:
        expected = {"other": 3} if change == "ambiguous" else {"example": 3}
        assert json.loads(path.read_bytes()) == expected
    latest = {"example": 4, "other": 3}
    cycle.json_io.write_private_json_file_atomic(path, latest)
    cycle._export(ctx)
    assert json.loads(path.read_bytes()) == latest
