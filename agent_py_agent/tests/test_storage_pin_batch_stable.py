"""只用临时 owner；引用扫描、代际、来源变更和正文退役走原入口。"""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store import retention_scan_budget
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.tests.test_local_short_body_domain import (
    _activate,
    _complete,
    _fixture,
    _path,
    _retire,
    _write,
)
from agent_py_agent.tests.test_storage_enabled import _legacy_short_body


def _replaced(root):
    write_private_json_file_atomic(root / ".example-ledger.json", {"example": 1})


@pytest.mark.parametrize("feishu", [False, True])
@pytest.mark.parametrize("witness", [False, True])
def test_replacing_ledger_keeps_only_a_witnessed_root_batch(tmp_path, monkeypatch, feishu, witness):
    root = _fixture(tmp_path, monkeypatch, feishu=feishu, witness=witness).root
    first = bodies._pin_batch(root)
    _replaced(root)
    stamp = root.lstat()
    witnessed = witness or bool(getattr(stamp, "st_birthtime_ns", None) or getattr(stamp, "st_birthtime", None))
    assert (bodies._pin_batch(root) is first) == witnessed


@pytest.mark.parametrize("kind", ["ns", "float", "none"])
def test_recreated_directory_with_same_inode_never_reuses_a_batch(tmp_path, monkeypatch, kind):
    root = tmp_path / "example"
    root.mkdir()
    original = Path.lstat
    birth = 1000

    def identity(path):
        info = original(path)
        if path != root:
            return info
        # 平台差异仅模拟返回的根元数据；新旧目录实际分别创建，故意复现同一 inode 数字。
        fields = {"ns": {"st_birthtime_ns": birth}, "float": {"st_birthtime": birth / 10}, "none": {}}
        return SimpleNamespace(st_dev=info.st_dev, st_ino=17, st_ctime_ns=100, **fields[kind])

    monkeypatch.setattr(Path, "lstat", identity)
    first = bodies._pin_batch(root)
    assert (bodies._pin_batch(root) is first) == (kind != "none")
    root.rmdir()
    root.mkdir()
    birth += 1
    assert bodies._pin_batch(root) is not first


@pytest.mark.parametrize("feishu", [False, True])
def test_reference_budget_begins_after_setup_and_pause_preserves_batch(tmp_path, monkeypatch, feishu):
    env = _fixture(tmp_path, monkeypatch, feishu=feishu)
    item, _ = _legacy_short_body(env.store, _write(env.store, "one"))
    assert _activate(env)["state"] == "active"
    ticket = env.store._short_body_ticket
    ticket.pin_batch = bodies._pin_batch(env.root)
    view, read_pins = bodies.owner_retention_view, bodies.current_retention_pins
    now = time.monotonic()
    seen = []

    def late(root):
        nonlocal now
        context = view(root)
        now += 0.1
        return context

    def out_of_budget(*args, scan_budget, batch, **kwargs):
        seen.append((batch, scan_budget.deadline - now))
        scan_budget.charge(entries=scan_budget.max_entries)
        return read_pins(*args, scan_budget=scan_budget, batch=batch, **kwargs)

    with monkeypatch.context() as step:
        step.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: now))
        step.setattr(bodies, "owner_retention_view", late)
        step.setattr(bodies, "current_retention_pins", out_of_budget)
        for _ in range(2):
            _replaced(env.root)
            assert _retire(env)["state"] == "references_pending"
            assert _path(env.store, item).is_file()
        assert all(seconds == pytest.approx(0.075) for _, seconds in seen)
        if getattr(env.root.lstat(), "st_birthtime", None):
            assert seen[0][0] is seen[1][0] is ticket.pin_batch
    assert _complete(env)["retired"] == 1


def test_outer_limit_still_covers_setup_and_bounds_both_slices(tmp_path, monkeypatch):
    env = _fixture(tmp_path, monkeypatch)
    item, _ = _legacy_short_body(env.store, _write(env.store, "old"))
    assert _activate(env)["state"] == "active"
    ticket = env.store._short_body_ticket
    now = time.monotonic()
    monkeypatch.setattr(bodies, "monotonic", lambda: now)
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: now))
    view, read_pins, scan = bodies.owner_retention_view, bodies.current_retention_pins, bodies._scan
    seen = []

    def late(root):
        nonlocal now
        context = view(root)
        now += 0.1
        return context

    def observe(*args, scan_budget, **kwargs):
        seen.append(("pins", scan_budget.deadline))
        return read_pins(*args, scan_budget=scan_budget, **kwargs)

    def checked(store, ticket, conn, pins, plan, budget, idle):
        seen.append(("body", budget.deadline))
        return scan(store, ticket, conn, pins, plan, budget, idle)

    monkeypatch.setattr(bodies, "owner_retention_view", late)
    monkeypatch.setattr(bodies, "current_retention_pins", observe)
    monkeypatch.setattr(bodies, "_scan", checked)
    ticket.deadline_s = now + 0.05
    assert _retire(env)["state"] == "yielded"
    assert not seen and _path(env.store, item).is_file()
    for _ in range(32):
        ticket.deadline_s = now + 0.14
        outcome = _retire(env)
        assert seen[-1][1] == ticket.deadline_s
        if outcome["state"] == "complete":
            break
    assert seen[-2:] == [("pins", ticket.deadline_s), ("body", ticket.deadline_s)]
    assert outcome["counts"]["retired"] == 1


@pytest.mark.parametrize("feishu", [False, True])
def test_published_source_change_rechecks_before_retiring(tmp_path, monkeypatch, feishu):
    env = _fixture(tmp_path, monkeypatch, feishu=feishu)
    row, _ = _legacy_short_body(env.store, _write(env.store, "one"))
    source = env.root / "conversations/threads/demo.json"
    write_private_json_file_atomic(source, ConversationThread("demo", "example").to_dict())
    assert _activate(env)["state"] == "active"
    work = bodies.WorkspacePass()
    for _ in range(32):
        if work.check(env.root) == "ready":
            break
    else:
        pytest.fail("合成来源未发布")
    ticket = env.store._short_body_ticket
    ticket.pin_batch = work.batch
    _replaced(env.root)
    thread = ConversationThread("demo", "example", metadata={"source_ref": row.id})
    write_private_json_file_atomic(source, thread.to_dict())
    result = _retire(env)
    if getattr(env.root.lstat(), "st_birthtime", None):
        assert result["state"] == "references_pending"
    assert ticket.pin_batch is not work.batch
    counts = result.get("counts", {}) if result["state"] == "complete" else _complete(env)
    assert counts == {"pinned": 1}
    assert _path(env.store, row).read_bytes() == row.content.encode()
