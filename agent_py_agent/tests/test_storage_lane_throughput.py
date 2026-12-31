"""仅在合成 owner 中让真正的引用核验跨片；盘点与工作区来自注册表测试。"""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.local_storage import LocalStore, records, short_body_inventory
from agent_py_agent.agent.local_storage.schema import _read_local_state
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import core_state, owner_state
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock
from agent_py_agent.tests.test_fr_storage_lane_watchdog import StorageVisit, drive_retirement
from agent_py_agent.tests.test_storage_enabled import _legacy_short_body, _seed
from agent_py_agent.tests.test_storage_enabled import home as home


def _large(root):
    store = LocalStore(root / "workspace/runtime/workspaces/ws/local_store/local.db")
    with store.connection_batch():
        for i in range(258):
            row = store.upsert_record(source_type="memory", source_id=f"synthetic-{i}", title="test",
                                      content="合成短件", metadata={})
    _, path = _legacy_short_body(store, row)
    return store, path


def _phase(store):
    with store._connection() as conn:
        return json.loads(_read_local_state(conn, "derived_scan_cursor") or "{}").get("phase")


def _controller(home):
    agent = SimpleNamespace(home_paths=home_paths(home), config=AgentConfig())
    ctrl = loops._GatewayOwnerMaintenanceController(SimpleNamespace(agent=agent))
    ctrl._startup_started_at -= loops.STARTUP_GRACE_WINDOW_SECONDS + 1
    return ctrl


def _publish_owner_witness(root):
    # 无 st_birthtime 的系统只凭正式发布的 owner 代次承接跨片引用批。
    assert owner_state.activate(root, core_state.MAINTENANCE, ready=True).state == "imported"


def test_incomplete_projection_never_borrows_a_pin_slice(home, monkeypatch):
    root = home / "owners/local/main"
    _large(root)
    calls = []
    original = bodies.current_retention_pins

    def observe(*args, **kwargs):
        calls.append(kwargs.get("batch"))
        return original(*args, **kwargs)

    monkeypatch.setattr(bodies, "current_retention_pins", observe)
    activation.Activation(home).tick()  # 先切换这个库，同样不取引用片
    assert bodies.WorkspacePass().check(root) == "LOCAL_STORE_PROJECTION_PENDING"
    assert not calls


def test_multislice_verification_cannot_starve_projection(home, monkeypatch):
    root = home / "owners/local/main"
    # 先让空库发现页和 K1 正常完成。只在库存变脏后重新入队；
    # 否则一次无本户的发现页会改变两个消费者交替拿片的相位。
    ctrl = _controller(home)
    for _ in range(12):
        ctrl._tick_storage()
        if ctrl._storage_pass.idle:
            break
    assert ctrl._storage_pass.idle
    store, body = _large(root)
    ctrl._storage_pass.notify("local/main")
    now = datetime.now(UTC)
    for _ in range(5):
        if not store.prune_derived_records(now=now, protected_refs=(), max_scan=512)["partial"]:
            break
    store.prune_derived_records(now=now, protected_refs=(), max_scan=1)
    assert body.exists() and _phase(store) == "reset"
    verify = scan._PinProjection._verify
    pauses = []
    sweeps = []
    sweep = scan._PinProjection._batch_sweep

    def two_slices(self):
        # 只额外收取一片的查验成本，不替代来源读取、发布或提交扫。
        if self.published:
            pauses.append(True)
            yield self.budget.max_entries
        yield from verify(self)

    def observed(self):
        sweeps.append(self.verified_batch)
        return sweep(self)

    def prune(current, reports, deadline):
        if not ready:
            result = maintenance._prune_local_store_derived_records(root, now=now)
            if result.get("executed"):
                with store._connection() as conn:
                    if records._projection_ready(conn, None):
                        ready.append(current)
            # 正常维护会转发真实已提交的提示；替换维护回调时也须把它转给同一调度入口。
            ctrl._notify_projection(SimpleNamespace(target=str(root), **maintenance._projection_signals(result)), root)

    monkeypatch.setattr(scan._PinProjection, "_verify", two_slices)
    monkeypatch.setattr(scan._PinProjection, "_batch_sweep", observed)
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(
        time=lambda: time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS + 1))
    # 收窄到本测试涉及的两条真实通道，隔离其他留存任务。
    monkeypatch.setattr(ctrl, "_maintain_base_owner_isolated", prune)
    monkeypatch.setattr(ctrl, "_advance_base_scheduler_history", lambda: None)
    monkeypatch.setattr(ctrl, "_advance_global_index_compaction", lambda current: None)
    # 只建立一个真实已发布并在重验中的断点；不设置任何返回值或投影字段。
    time.sleep(cache_freshness.CACHE_TRUST_AGE_SECONDS + 0.1)
    view = bodies.owner_retention_view(root)
    errors = []
    for _ in range(30):
        _, complete = scan.current_retention_pins(view, (), errors, now=now)
        if complete:
            break
    assert complete and not errors
    assert not scan.current_retention_pins(view, (), errors, now=now)[1] and pauses
    ready = []
    with store._passive_connection() as db:
        rows, last = db.execute("SELECT count(*), max(rowid) FROM records").fetchone()
    assert rows == last == 258  # fixed cohort, contiguous rowids, no subsequent inserts
    start = wall = time.time()
    # ctrl.tick(now=...) does not advance the activation ledger's due clock. Keep real per-slice deadlines.
    monkeypatch.setattr(activation, "time", SimpleNamespace(time=lambda: wall, monotonic=time.monotonic))

    def visit(tick):
        nonlocal wall
        wall = start + tick * 60
        ctrl.tick(now=wall)
        with store._passive_connection() as db:
            job = json.loads(_read_local_state(db, "derived_scan_cursor") or "{}")
            cursor = json.loads(_read_local_state(db, records.SHORT_BODY_CURSOR) or "{}")
            published = bool(ready) and records._projection_ready(db, None)
        index_position = rows if published else job["position"] if job.get("phase") == "scan" else 0
        complete = cursor.get("complete") is True and cursor.get("pending") is None and "pending_version" not in cursor
        return StorageVisit(index_position, published, cursor.get("after") or 0, cursor.get("entries", 0),
                            complete, ctrl._storage_pass.idle, body.exists(), body.with_name(body.name + ".lock").exists())

    # b5c94056b 把索引预建拆为有界切片；索引发布后还须等真实正文游标走完，不能拿固定总拍数代替退件。
    drive_retirement(rows, visit)
    assert ready and sweeps and all(batch is not None for batch in sweeps)
    with store._passive_connection() as db:
        row = db.execute("SELECT rowid,* FROM records WHERE id=?", (body.stem,)).fetchone()
        inventory = db.execute("SELECT version FROM maintenance_short_bodies WHERE rid=?", (last,)).fetchone()
        assert row is not None and row["rowid"] == last
        assert inventory is not None and inventory[0] == short_body_inventory.version(row)
        assert db.execute("SELECT count(*) FROM maintenance_short_bodies").fetchone()[0] == rows
    assert store.get_record(body.stem).content == "合成短件"


def test_sample_batch_tracks_each_owner_and_rechecks_new_reference(home, monkeypatch):
    from agent_py_agent.agent.conversation.models import ConversationThread
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

    main = home / "owners/local/main"
    peer = ensure_owner_home(home, OwnerIdentity.provider_user("feishu", "example")).home_dir
    _seed(peer)
    for root in (main, peer):
        _publish_owner_witness(root)
    stores = {root: LocalStore(root / "workspace/runtime/workspaces/ws/local_store/local.db")
              for root in (main, peer)}
    row = stores[main].upsert_record(source_type="memory", source_id="r", title="item", content="short")
    path = main / "conversations/threads/sample.json"
    write_private_json_file_atomic(path, ConversationThread("sample", "example").to_dict())
    checked = []
    original = scan.current_retention_pins

    def observe(*args, **kwargs):
        view, complete = original(*args, **kwargs)
        checked.append((kwargs.get("batch"), complete, row.id in view.ids))
        return view, complete

    monkeypatch.setattr(scan, "current_retention_pins", observe)
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(
        time=lambda: time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS + 1))
    now = datetime.now(UTC)
    for root in (main, peer, main):
        maintenance.sample_owner_short_bodies(root, stores[root], now=now)
    assert checked[0][0] is not None and checked[0][0] is checked[2][0] and checked[0][0] is not checked[1][0]
    write_private_json_file_atomic(path, ConversationThread("sample", "example", metadata={"source_ref": row.id}).to_dict())
    for _ in range(12):
        maintenance.sample_owner_short_bodies(main, stores[main], now=now)
        if checked[-1][1]:
            break
    assert checked[-1][1:] == (True, True)


def test_derived_prune_reuses_batch_not_burst_or_new_deadline(home, monkeypatch, product_clock):
    from agent_py_agent.agent.local_storage.fts_upgrade import (
        current_tick_budget,
        fts_upgrade_tick_scope,
    )

    root = home / "owners/local/main"
    _publish_owner_witness(root)
    store, _ = _large(root)
    checked = []
    original = scan.current_retention_pins

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        checked.append((kwargs.get("batch"), result[1], current_tick_budget()))
        return result

    monkeypatch.setattr(scan, "current_retention_pins", observe)
    time.sleep(cache_freshness.CACHE_TRUST_AGE_SECONDS + 0.1)
    now = datetime.now(UTC)
    # b5c94056b 让每拍扫描行数服从共同截止时间；原合同是一拍只索取一片引用，并非固定 256+2 行。
    for visit in range(1, 101):
        deadline = product_clock.now + 10
        with fts_upgrade_tick_scope(deadline=deadline) as outer:
            result = maintenance._prune_local_store_derived_records(root, now=now)
        assert len(checked) == visit and checked[-1][2] is outer and outer.deadline == deadline
        assert not result.get("deleted_ids")
        with store._connection() as conn:
            published = records._projection_ready(conn, None)
        if published:
            assert checked[-1][1]
            break
        assert result["partial"]
    else:
        pytest.fail("derived projection did not publish within 100 regular maintenance visits")
    maintenance.sample_owner_short_bodies(root, store, now=now)
    activation.Activation(home).tick()  # 先切换这个库，不取引用片
    work = bodies.WorkspacePass()
    assert work.check(root) == "ready"
    assert len(checked) == visit + 1 and work.batch is not None and checked[-1][1]
    assert all(batch is work.batch for batch, _, _ in checked)


def test_batch_identity_without_birthtime_only_tracks_directory_changes():
    def stamp(ctime, **extra):
        return SimpleNamespace(st_dev=2, st_ino=17, st_ctime_ns=ctime, **extra)

    identity = bodies._pin_file_identity
    assert identity(stamp(1), owner_root=True) != identity(stamp(2), owner_root=True)
    assert identity(stamp(1), owner_root=False) == identity(stamp(2), owner_root=False)
    assert identity(stamp(1, st_birthtime_ns=7), owner_root=True) == identity(
        stamp(2, st_birthtime_ns=7), owner_root=True)


@pytest.mark.parametrize("fail", [False, True])
def test_partial_pin_diagnostic_matches_original_contract(tmp_path, monkeypatch, fail):
    def pending(view, roots, errors, **options):
        if fail:
            raise ValueError("合成来源暂不可读")
        errors.append(SimpleNamespace(error_code="SAMPLE_BUSY", message="合成来源暂不可读"))
        return None, False

    monkeypatch.setattr(scan, "current_retention_pins", pending)
    now = datetime.now(UTC)
    with pytest.raises(OSError) as original:
        scan.owner_protected_ref_ids(tmp_path, now.timestamp())
    with pytest.raises(OSError) as batched:
        maintenance._derived_refs(tmp_path, now, object())
    assert str(batched.value) == str(original.value)
    assert type(batched.value.__cause__) is type(original.value.__cause__)
