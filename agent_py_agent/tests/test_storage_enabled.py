"""正式注册表在私有合成安装上的逐户迁移；盘点只返回测试自己的发布标记。"""
from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common import runtime_process_discovery as fence
from agent_py_agent.agent.local_storage import LocalStore, short_body_export
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

SHORT = state.LOCAL_STORE_SHORT_BODY
MAIN = "local/main"


def _legacy_short_body(store, row):
    """将短正文还原为 fc-117 前的磁盘 txt+lock 布局，供测试旧短正文退役与导出契约。"""
    path = store._content_file(row.id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(row.content.encode("utf-8"))
    path.chmod(0o600)
    lock = path.with_name(path.name + ".lock")
    lock.touch(mode=0o600)
    lock.chmod(0o600)
    rel = store._stored_path(path)
    with store._connection() as db:
        db.execute("UPDATE records SET content_path=? WHERE id=?", (rel, row.id))
        for table in ("ls_body", "ls_body_revision"):
            db.execute(f"DELETE FROM {table} WHERE record_id=?", (row.id,))
        db.commit()
    return replace(row, content_path=rel), path


def _seed(root):
    with RuntimeRepository(root / "runtime.db").transaction() as db:
        db.execute("INSERT INTO metadata VALUES('schema_generation','1')")
    retire_parked_runtime_connections(root / "runtime.db")
    for domain in core.DOMAINS:
        path = root / domain.sources[0].pattern
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        json_io.write_private_json_file_atomic(path, {"example": "来源"})


def _store(root, name):
    store = LocalStore(root / f"workspace/runtime/workspaces/{name}/local_store/local.db")
    item = store.upsert_record(source_type="gateway_request", source_id="example", title=name,
                               content="合成短文", metadata={"status": "done"})
    item, path = _legacy_short_body(store, item)
    return store, path, item.id


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = ensure_my_agent_home(tmp_path.resolve() / "data").root
    _seed(root / "owners" / MAIN)
    layout = fence.RuntimeLayout(root / "runtime-sample", root)
    proc = fence.RuntimeProcess(os.getpid(), 123, Path(layout.target.name), "target", "exec_path")

    def observe(current, *, inventory_factory):
        assert current == layout and inventory_factory is fence.HostInventory
        return fence.FenceResult("ready", targets=(proc,))

    monkeypatch.setattr(activation, "current_layout", lambda: layout)
    monkeypatch.setattr(fence, "discover_runtime_processes", observe)
    monkeypatch.setattr(bodies, "discover_runtime_processes", observe)
    # 仅推进维护所用的时钟；原写入时间、引用检查和正文年龄门保持不变。
    retire = bodies.retire_owner_short_bodies
    later = datetime.now(UTC) + timedelta(days=8)
    monkeypatch.setattr(bodies, "retire_owner_short_bodies", lambda root, store, *, now: retire(root, store, now=later))
    return root


def _finish(runner):
    for _ in range(36):
        runner.tick()
        if runner.idle:
            return
    pytest.fail("未收敛")


def test_registered_both_kinds_and_workspaces(home):
    user = ensure_owner_home(home, OwnerIdentity.provider_user("feishu", "example"))
    _seed(user.home_dir)
    roots = [home / "owners" / MAIN, user.home_dir]
    stores = [_store(root, name) for root in roots for name in ("one", "two")]
    runner = activation.Activation(home)
    _finish(runner)
    assert control.domains() == (*core.DOMAINS, SHORT)
    for root in roots:
        for domain in core.DOMAINS:
            path = root / domain.sources[0].pattern
            assert not path.exists() and not Path(str(path) + ".lock").exists()
            assert core.Snapshot(*state.read_snapshot(root, domain)).payload(domain) == {"example": "来源"}
        assert state.domain_moved_exact(root, SHORT)
        facts = control.status(home, owner=root.relative_to(home / "owners").as_posix())
        assert all(facts["domains"][d.name]["reason"] == "ready" for d in control.domains())
    for store, path, key in stores:
        assert not path.exists() and not Path(str(path) + ".lock").exists()
        assert store.get_record(key).content == "合成短文"


def test_existing_import_and_exact_replay(home):
    root = home / "owners" / MAIN
    domain = core.MAINTENANCE
    assert state.activate(root, domain, ready=True).state == "imported"
    entry = control.ENABLED[0]
    proof = entry.proof_for(root, domain, None)
    assert proof == entry.proof_for(root, domain, proof.binding())
    path = root / domain.sources[0].pattern
    json_io.write_private_json_file_atomic(path, {"example": "来源", "extra": 2})
    with pytest.raises(state.OwnerStateError, match="RETIRE_SOURCE_CHANGED"):
        entry.proof_for(root, domain, None)
    assert path.exists()
    _finish(activation.Activation(home))
    assert not path.exists()
    assert core.Snapshot(*state.read_snapshot(root, domain)).payload(domain)["extra"] == 2


def test_downgrade_gates_owner_and_recovers(home):
    root = home / "owners" / MAIN
    _, first, _ = _store(root, "one")
    store, second, _ = _store(root, "two")
    with store._connection() as db:
        db.execute("INSERT INTO metadata(key,value) VALUES(?,?)", (short_body_export._STATE_KEY, ""))
        db.commit()
    runner = activation.Activation(home)
    runner.tick()
    assert first.exists() and second.exists() and not state.domain_moved_exact(root, SHORT)
    assert control.ENABLED[1].eligible(root) is False
    report = control.status(home, owner=MAIN)["domains"]
    assert report[SHORT.name]["reason"] == short_body_export.FTS_PENDING
    assert report[core.MAINTENANCE.name]["reason"] == "ready"
    with store._connection() as db:
        db.execute("DELETE FROM metadata WHERE key=?", (short_body_export._STATE_KEY,))
        db.commit()
    runner.notify(MAIN)
    _finish(runner)
    assert not first.exists() and not second.exists()


def test_incomplete_reference_view_keeps_body(home, monkeypatch):
    root = home / "owners" / MAIN
    _, path, _ = _store(root, "one")
    # 另一条线程正在清点同一户：这一拍拿不到完整清单。
    busy = SimpleNamespace(deferred_reason="pin_lock_busy")
    monkeypatch.setattr(bodies, "current_retention_pins", lambda *a, **kw: (busy, False))
    runner = activation.Activation(home)
    for _ in range(4):
        runner.tick()
    # 切换只管以后新写的短正文，不等清点；旧正文在清点完之前一个也不删。
    assert path.exists() and state.domain_moved_exact(root, SHORT)
    assert control.ENABLED[1].eligible(root) is False
    line = control.status(home, owner=MAIN)["domains"][SHORT.name]
    assert (line["state"], line["reason"]) == ("activated", "references_pending")
    assert line["message"].startswith("旧正文还在整理。")


def test_large_store_needs_complete_projection(home):
    root = home / "owners" / MAIN
    store, path, _ = _store(root, "one")
    for n in range(256):
        store.upsert_record(source_type="gateway_request", source_id=str(n), title="example",
                            content="合成短文", metadata={"status": "done"})
    for _ in range(5):
        activation.Activation(home).tick()
    # 索引还没建好：切换照做，旧正文留着。
    assert path.exists() and state.domain_moved_exact(root, SHORT)
    line = control.status(home, owner=MAIN)["domains"][SHORT.name]
    assert (line["state"], line["reason"]) == ("activated", "LOCAL_STORE_PROJECTION_PENDING")


def test_original_intent_resumes_after_yield_without_new_authority(home, monkeypatch):
    root = home / "owners" / MAIN
    domain = core.MAINTENANCE
    move = state._rename_aside

    def yield_once(fd, name, aside):
        move(fd, name, aside)
        if name == "maintenance.json":
            raise BlockingIOError

    with monkeypatch.context() as step:
        step.setattr(state, "_rename_aside", yield_once)
        activation.Activation(home).tick()
    assert control.status(home)["domains"][domain.name]["reason"] == "RETIRE_LOCK_BUSY"
    original = control.ENABLED[0].proof_for(root, domain, None)
    assert control.ENABLED[0].proof_for(root, domain, original.binding()) == original
    _finish(activation.Activation(home))
    assert control.status(home)["domains"][domain.name]["reason"] == "ready"
    assert not list((root / "data").glob("maintenance.json*"))


def test_status_owner_scope_and_gateway_maintenance(home):
    from agent_py_agent.agent.conversation.control_commands import (
        ConversationTaskStatus,
        render_conversation_task_status,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space import owner_storage_status
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
    from agent_py_agent.cli.gateway_loops import _GatewayOwnerMaintenanceController

    user = ensure_owner_home(home, OwnerIdentity.provider_user("feishu", "example"))
    _seed(user.home_dir)
    main = resolve_owner_home(home)
    _store(main.home_dir, "one")
    agent = SimpleNamespace(home_paths=main, config=AgentConfig())
    controller = _GatewayOwnerMaintenanceController(SimpleNamespace(agent=agent))
    for _ in range(24):
        controller._tick_storage()
        if controller._storage_pass.idle:
            break
    assert controller._storage_pass.idle
    status = ConversationTaskStatus(active_mcp_subprocess_count=0)
    old = render_conversation_task_status(status)
    for owner, expected in ((main, "已激活"), (user, "待处理")):
        storage = owner_storage_status(owner)
        rendered = render_conversation_task_status(status, storage_status=storage)
        assert rendered == render_conversation_task_status(status, storage_status=storage, local_host=False)
        assert rendered.startswith(old + "\n")
        assert rendered.count("存储 · ") == 4
        assert f"本地短正文：{expected}" in rendered and "example" not in rendered
        assert "维护状态：已激活" in rendered


def test_disabled_constant_and_real_fence_refusal_keep_old_layout(home, monkeypatch):
    root = home / "owners" / MAIN
    _, path, _ = _store(root, "one")
    with monkeypatch.context() as step:
        step.setattr(control, "ENABLED", ())
        activation.Activation(home).tick()
        assert control.status(home)["reason"] == "disabled"
    monkeypatch.setattr(fence, "discover_runtime_processes",
                        lambda *a, **kw: fence.FenceResult("inventory_gap"))
    activation.Activation(home).tick()
    assert not activation._raised(root)
    assert all((root / domain.sources[0].pattern).exists() for domain in core.DOMAINS)
    assert path.exists()
    assert all(entry["reason"] == "inventory_gap" for entry in control.status(home)["domains"].values())
