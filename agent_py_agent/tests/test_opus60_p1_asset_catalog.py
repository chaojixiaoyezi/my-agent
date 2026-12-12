"""已提交资产目录的脱敏、失效与覆盖行为。"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from agent_py_agent.agent.assets import asset_root_lock
from agent_py_agent.agent.assets import workspace_assets as wa
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability import decision_candidates


def _clear_snapshots():
    with wa._CATALOG_LOCK:
        wa._CATALOG_SNAPSHOTS.clear()


@pytest.fixture(autouse=True)
def _fresh_memo():
    _clear_snapshots()
    yield
    _clear_snapshots()


def _home(tmp_path):
    home = tmp_path / "owner"
    home.mkdir()
    ScriptStore(home).save_script(AssetDescriptor("collect", "script", "collect"), "print('x')\n")
    return home


def _root_reads(monkeypatch):
    calls = []
    real = wa._read_lock

    def counting(root, parts):
        calls.append((str(root), tuple(parts)))
        return real(root, parts)

    monkeypatch.setattr(wa, "_read_lock", counting)
    return calls


def test_commit_publishes_redacted_catalog_and_reader_takes_no_lock(tmp_path, monkeypatch):
    home = _home(tmp_path)
    assert sorted(path.name for path in home.iterdir()) == [".asset-batch.lock", "data", "scripts"], \
        "目录只在进程内发布，owner 根不多出任何派生文件或闸门文件"
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    expected = [{key: value for key, value in row.items() if key not in wa._CATALOG_HIDDEN_FIELDS}
                for row in overlay.list_assets("script")]
    calls = _root_reads(monkeypatch)
    served = overlay.catalog_assets("script")
    assert not wa._CATALOG_HIDDEN_FIELDS.intersection(served[0])
    assert calls == [], "组提示读已发布目录时不能取资产锁"
    assert served == expected
    served[0]["tags"].append("mutated")
    served[0]["metadata"]["mutated"] = True
    assert overlay.catalog_assets("script") == expected, "返回行是独立副本，调用方改动不能污染共享快照"
    assert [row["id"] for row in decision_candidates._stored_method_descriptors(home)] == ["collect"]


def test_asset_disable_and_delete_are_visible_at_commit(tmp_path, monkeypatch):
    home = _home(tmp_path)
    store = ScriptStore(home)
    store.set_enabled("collect", False)
    calls = _root_reads(monkeypatch)
    rows = wa.WorkspaceAssetOverlay(owner_home=home).catalog_assets("script")
    assert calls == [] and rows[0]["enabled"] is False
    store.delete_script("collect")
    assert wa.WorkspaceAssetOverlay(owner_home=home).catalog_assets("script") == []
    assert calls == []


def test_unrelated_root_lock_commits_do_not_rebuild_catalog(tmp_path, monkeypatch):
    home = _home(tmp_path)
    before = wa._catalog_entry(home, "script")
    builds = []
    real = wa._store_records

    def counting(*args, **kwargs):
        builds.append(args[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(wa, "_store_records", counting)
    for _ in range(5):  # 调度每拍取根锁但不改脚本
        with asset_root_lock(home):
            pass
    assert builds == [] and wa._catalog_entry(home, "script") is before


def _await_catalog(overlay):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            return overlay.catalog_assets("script")
        except wa.AssetCatalogInitializing:
            time.sleep(.02)
    pytest.fail("background catalog did not publish")


def test_cold_prompt_has_no_storage_lock_and_background_publishes(tmp_path, monkeypatch):
    home = _home(tmp_path)
    _clear_snapshots()
    calls = []
    original = wa._read_lock

    def lock(root, parts):
        calls.append(threading.current_thread().name)
        return original(root, parts)

    monkeypatch.setattr(wa, "_read_lock", lock)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    with pytest.raises(wa.AssetCatalogInitializing):
        overlay.catalog_assets("script")
    first = _await_catalog(overlay)
    assert [row["id"] for row in first] == ["collect"]
    assert overlay.catalog_assets("script") == first
    assert calls == ["asset-catalog-refresh"]
    with pytest.raises(ValueError):
        overlay.catalog_assets("skill")


def test_out_of_band_change_refreshes_in_background(tmp_path):
    home = _home(tmp_path)
    (home / "scripts" / "stray").mkdir()
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    with pytest.raises(wa.AssetCatalogStale, match="ASSET_CATALOG_STALE"):
        overlay.catalog_assets("script")
    assert [row["id"] for row in _await_catalog(overlay)] == ["collect"]


def test_pending_batch_never_served_from_catalog(tmp_path, monkeypatch):
    home = _home(tmp_path)
    (home / wa._BATCH_FILE).write_text("{}", encoding="utf-8")
    calls = _root_reads(monkeypatch)
    with pytest.raises(ValueError, match="ASSET_BATCH_PENDING"):
        wa.WorkspaceAssetOverlay(owner_home=home).catalog_assets("script")
    assert calls == []
    os.unlink(home / wa._BATCH_FILE)


def test_warm_calls_never_scan_collection_and_prompt_projection_is_bounded(tmp_path, monkeypatch):
    home = _home(tmp_path)
    for i in range(4):
        ScriptStore(home).save_script(AssetDescriptor(f"entry-{i}", "script", "entry"), "pass")
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    monkeypatch.setattr(wa, "_CATALOG_PAGE_ROWS", 2)
    calls = _root_reads(monkeypatch)
    monkeypatch.setattr(wa.os, "scandir", lambda *_: pytest.fail("warm catalog scanned collection"))
    assert [row["id"] for row in overlay.catalog_assets("script")] == ["collect", "entry-0"]
    assert len(overlay.list_assets("script")) == 5
    assert calls == []


def test_cold_large_prompt_is_explicit_and_full_list_can_materialize(tmp_path, monkeypatch):
    home = _home(tmp_path)
    ScriptStore(home).save_script(AssetDescriptor("entry", "script", "entry"), "pass")
    _clear_snapshots()
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    monkeypatch.setattr(wa, "_CATALOG_PAGE_ROWS", 1)
    with pytest.raises(wa.AssetCatalogInitializing, match="ASSET_CATALOG_INITIALIZING"):
        overlay.catalog_assets("script")
    assert [row["id"] for row in _await_catalog(overlay)] == ["collect"]
    assert [row["id"] for row in overlay.list_assets("script")] == ["collect", "entry"]
    assert [row["id"] for row in overlay.catalog_assets("script")] == ["collect"]


def test_external_process_commit_invalidates_hot_snapshot(tmp_path):
    home = _home(tmp_path)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    assert overlay.catalog_assets("script")[0]["enabled"] is True
    subprocess.run(
        [sys.executable, "-B", "-c",
         "from agent_py_agent.agent.assets.script_store import ScriptStore; "
         "import sys; ScriptStore(sys.argv[1]).set_enabled('collect', False)", str(home)],
        check=True, timeout=20, capture_output=True,
    )
    assert _await_catalog(overlay)[0]["enabled"] is False
    assert overlay.list_assets("script")[0]["enabled"] is False


def test_expired_snapshot_observes_manually_removed_leaf(tmp_path, monkeypatch):
    home = _home(tmp_path)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    assert overlay.catalog_assets("script")[0]["id"] == "collect"
    (home / "scripts" / "collect" / "script.json").unlink()
    monkeypatch.setattr(wa, "_CATALOG_REVALIDATE_SECONDS", 0.0)
    assert overlay.list_assets("script") == []

@pytest.mark.skipif(os.name == "nt", reason="严格 dir_fd 替换时序仅在 POSIX 执行")
@pytest.mark.parametrize("unsafe", [False, True])
def test_full_list_monitor_snapshot_retries_only_safe_atomic_replacement(tmp_path, monkeypatch, unsafe):
    from agent_py_agent.agent.common import nofollow_fs

    home = _home(tmp_path)
    scheduler = home / "data" / "scheduler"
    scheduler.mkdir(exist_ok=True)
    target = scheduler / "store.json"
    target.write_text('{"jobs": {}}')
    replacement = scheduler / "replacement.json"
    if unsafe:
        outside = tmp_path / "outside.json"
        outside.write_text('{"jobs": {}}')
        replacement.symlink_to(outside)
    else:
        replacement.write_text('{"jobs": {},"new": true}')
    opens = []
    original = os.open

    def open_during_publish(name, flags, mode=0o777, **kwargs):
        if name == "store.json":
            opens.append(name)
            if len(opens) == 1:
                os.replace(replacement, target)
        return original(name, flags, mode, **kwargs)

    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {open_during_publish})
    monkeypatch.setattr(os, "open", open_during_publish)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    if unsafe:
        with pytest.raises((nofollow_fs.NoFollowPathError, OSError)):
            overlay.list_assets()
        assert len(opens) == 1
    else:
        assert [row["id"] for row in overlay.list_assets()] == ["collect"]
        assert len(opens) == 2


def test_active_writer_keeps_only_old_committed_view_until_exit(tmp_path, monkeypatch):
    home = _home(tmp_path)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    entered, release = threading.Event(), threading.Event()
    calls = _root_reads(monkeypatch)
    original = ScriptStore._put

    def staged(self, asset_id, filename, content):
        original(self, asset_id, filename, content)
        if asset_id == "next" and filename == self.filename:
            entered.set()
            assert release.wait(10)

    monkeypatch.setattr(ScriptStore, "_put", staged)
    writer = threading.Thread(target=lambda: ScriptStore(home).save_script(
        AssetDescriptor("next", "script", "next"), "pass"), daemon=True)
    writer.start()
    try:
        assert entered.wait(10)
        assert [row["id"] for row in overlay.catalog_assets("script")] == ["collect"]
        assert [row["id"] for row in overlay.list_assets("script")] == ["collect"]
        assert calls == []
    finally:
        release.set()
        writer.join(10)
    assert not writer.is_alive()
    assert [row["id"] for row in overlay.catalog_assets("script")] == ["collect", "next"]
    assert calls == []


def test_explicit_full_list_captures_multiple_pages_and_retries_changed_epoch(tmp_path, monkeypatch):
    home = _home(tmp_path)
    store = ScriptStore(home)
    for index in range(4):
        name = f"entry-{index}"
        store.save_script(AssetDescriptor(name, "script", name), "pass")
    _clear_snapshots()
    monkeypatch.setattr(wa, "_ASSET_LIST_CHUNK_ROWS", 2)
    captures = []
    original = wa._decode_store_texts

    def decode(root, kind, names, texts):
        captures.append(tuple(names))
        if len(captures) == 1:
            store.set_enabled("collect", False)
        return original(root, kind, names, texts)

    monkeypatch.setattr(wa, "_decode_store_texts", decode)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    rows = overlay.list_assets("script")
    assert [row["id"] for row in rows] == ["collect", "entry-0", "entry-1", "entry-2", "entry-3"]
    assert rows[0]["enabled"] is False
    assert [len(page) for page in captures] == [2, 2, 2, 1]
    calls = _root_reads(monkeypatch)
    assert overlay.list_assets("script") == rows
    assert calls == []


def test_cold_prompt_rejects_oversized_metadata_without_full_listing(tmp_path, monkeypatch):
    home = _home(tmp_path)
    _clear_snapshots()
    monkeypatch.setattr(wa, "_CATALOG_COLD_MAX_BYTES", 1)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    with pytest.raises(wa.AssetCatalogInitializing, match="ASSET_CATALOG_INITIALIZING"):
        overlay.catalog_assets("script")
    assert [row["id"] for row in overlay.list_assets("script")] == ["collect"]


def test_full_all_kinds_retries_generation_without_root_fallback(tmp_path, monkeypatch):
    home = _home(tmp_path)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    original = overlay._merged_catalog
    seen = []

    def merge(layers, kind):
        rows = original(layers, kind)
        if kind == "script":
            seen.append([row["id"] for row in rows])
            if len(seen) == 1:
                ScriptStore(home).save_script(AssetDescriptor("new", "script", "new"), "pass")
        return rows

    monkeypatch.setattr(overlay, "_merged_catalog", merge)
    calls = _root_reads(monkeypatch)
    assert [row["id"] for row in overlay.list_assets()] == ["collect", "new"]
    assert seen == [["collect"], ["collect", "new"]]
    assert calls == []


@pytest.mark.timeout(60)
def test_foreign_writer_blocks_only_background_and_never_projects_dirty_rows(tmp_path):
    home = _home(tmp_path)
    _clear_snapshots()
    signal, release = tmp_path / "entered", tmp_path / "release"
    program = """
import sys
import time
from pathlib import Path
from agent_py_agent.agent.assets.script_store import ScriptStore
home, signal, release = map(Path, sys.argv[1:4])
original = ScriptStore._put
def pause(self, asset_id, filename, content):
    original(self, asset_id, filename, content)
    if filename == self.filename:
        signal.touch()
        deadline = time.monotonic() + 45
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(.01)
ScriptStore._put = pause
ScriptStore(home).set_enabled("collect", False)
"""
    with subprocess.Popen([sys.executable, "-B", "-c", program, str(home), str(signal), str(release)]) as writer:
        try:
            deadline = time.monotonic() + 35
            while not signal.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert signal.exists()
            overlay = wa.WorkspaceAssetOverlay(owner_home=home)
            with pytest.raises(wa.AssetCatalogInitializing):
                overlay.catalog_assets("script")
            assert wa._catalog_entry(home, "script") is None
        finally:
            release.touch()
        assert writer.wait(timeout=15) == 0
    assert _await_catalog(overlay)[0]["enabled"] is False


@pytest.mark.timeout(60)
def test_process_restart_discovers_static_assets_without_creating_locks(tmp_path):
    home = _home(tmp_path)
    (home / ".asset-batch.lock").unlink()
    (home / "scripts" / ".assets.lock").unlink()
    program = """
import sys
import time
from pathlib import Path
from agent_py_agent.agent.assets.workspace_assets import AssetCatalogInitializing, WorkspaceAssetOverlay
overlay = WorkspaceAssetOverlay(owner_home=Path(sys.argv[1]))
try:
    overlay.catalog_assets("script")
except AssetCatalogInitializing:
    pass
else:
    raise AssertionError("cold read must not wait for storage")
deadline = time.monotonic() + 35
while time.monotonic() < deadline:
    try:
        assert [r["id"] for r in overlay.catalog_assets("script")] == ["collect"]
        break
    except AssetCatalogInitializing:
        time.sleep(.02)
else:
    raise AssertionError("cold static asset remained undiscovered")
"""
    subprocess.run([sys.executable, "-B", "-c", program, str(home)], check=True, timeout=55)
    assert not (home / ".asset-batch.lock").exists()
    assert not (home / "scripts" / ".assets.lock").exists()


def test_background_catalog_bounds_257_roots_without_evicting_active(tmp_path, monkeypatch):
    starter, resume = threading.Event(), threading.Event()
    first = tmp_path / "first"
    calls = []

    def background(root, kind):
        calls.append((root, kind))
        if root == first:
            starter.set()
            assert resume.wait(10)
        yield
        return (), (None, None, None), True

    monkeypatch.setattr(wa, "_read_background_catalog", background)
    wa._request_catalog_refresh(first, "script")
    try:
        assert starter.wait(5)
        for index in range(wa._LIST_CACHE_MAX_ENTRIES):
            wa._request_catalog_refresh(tmp_path / str(index), "script")
        with wa._CATALOG_LOCK:
            assert len(wa._CATALOG_REFRESH_PENDING) == wa._LIST_CACHE_MAX_ENTRIES
            assert (first, "script") in wa._CATALOG_REFRESH_PENDING
            worker = wa._CATALOG_REFRESH_WORKER
    finally:
        resume.set()
    worker.join(15)
    assert not worker.is_alive()
    assert calls[0] == (first, "script")
    assert len(calls) == wa._LIST_CACHE_MAX_ENTRIES


def test_pinned_monitor_badges_never_lock_or_repair_asset_history(tmp_path, monkeypatch):
    from agent_py_agent.agent.assets import monitor_adapter
    from agent_py_agent.agent.assets.script_store import ScriptStore

    home = _home(tmp_path)
    bindings = home / "data" / "monitors"
    bindings.mkdir()
    (bindings / "watch.json").write_text(
        '{"id":"watch","name":"watch","metadata":{"base_target":{"kind":"script","asset_id":"collect"},'
        '"pinned_version":1}}', encoding="utf-8",
    )

    def forbidden(*args):
        pytest.fail("a prompt badge must not read or repair asset history or open the asset itself")

    monkeypatch.setattr(monitor_adapter, "latest_version", forbidden)
    monkeypatch.setattr(ScriptStore, "get_script", forbidden)
    calls = []
    original = wa._read_lock

    def lock(root, parts):
        calls.append(threading.current_thread().name)
        return original(root, parts)

    monkeypatch.setattr(wa, "_read_lock", lock)
    with pytest.raises(wa.AssetCatalogInitializing):
        monitor_adapter.list_monitor_badges(home)
    deadline = time.monotonic() + 10
    rows = []
    while time.monotonic() < deadline:
        try:
            rows = monitor_adapter.list_monitor_badges(home)
            break
        except wa.AssetCatalogInitializing:
            time.sleep(.02)
    assert [row["id"] for row in rows] == ["watch"]
    assert rows[0]["metadata"]["version_projection"] == "script:collect"
    assert calls and set(calls) == {"asset-catalog-refresh"}
    (home / wa._BATCH_FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(wa.AssetCatalogPending):
        monitor_adapter.list_monitor_badges(home)
    assert (home / wa._BATCH_FILE).read_text(encoding="utf-8") == "{}"

def test_catalog_worker_abnormal_exit_releases_suspended_generator(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()

    def scan(root, kind):
        if root == first:
            entered.set()
            assert release.wait(10)
            yield
            raise SystemExit()
        try:
            yield
        finally:
            closed.set()

    monkeypatch.setattr(wa, "_read_background_catalog", scan)
    wa._request_catalog_refresh(first, "script")
    try:
        assert entered.wait(5)
        wa._request_catalog_refresh(second, "script")
        with wa._CATALOG_LOCK:
            worker = wa._CATALOG_REFRESH_WORKER
    finally:
        release.set()
    worker.join(10)
    assert not worker.is_alive() and closed.is_set()
    with wa._CATALOG_LOCK:
        assert not wa._CATALOG_REFRESH_PENDING
        assert wa._CATALOG_REFRESH_WORKER is None


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_first_turn_reuses_committed_recommendation_rows(tmp_path, monkeypatch, provider):
    from agent_py_agent.agent.capability.turn_recommendations import build_recommendation_index
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    identity = OwnerIdentity.local_main() if provider == "local" else OwnerIdentity.provider_user(provider, "tester")
    home = resolve_owner_home(tmp_path, identity).home_dir
    (home / "scripts").mkdir(parents=True)
    (home / "data" / "monitors").mkdir(parents=True)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    scripts = tuple({"kind": "script", "id": f"s{i}", "name": f"s{i}", "metadata": {}, "code": "pass"}
                    for i in range(1024))
    badges = tuple({"kind": "monitor", "id": f"m{i}", "name": f"m{i}", "metadata": {"alias": f"watch{i}"},
                    "refs": [{"kind": "script", "id": f"s{i}"}]} for i in range(1024))
    wa._remember_catalog(home, "script", wa._catalog_stamp(home, "script"), scripts)
    wa._remember_catalog(home, "monitor", wa._monitor_catalog_stamp(home), badges)

    def inventory():
        rows, complete = overlay.committed_catalog_view("script")
        assert complete and len(rows) == wa._CATALOG_PAGE_ROWS and "code" not in rows[0]
        return rows, wa.committed_monitor_badges(home, allow_stale=True)

    calls = [0, 0]
    project, decode = wa._catalog_row, AssetDescriptor.from_dict

    def counted_project(row):
        calls[0] += 1
        return project(row)

    def counted_decode(raw):
        calls[1] += 1
        return decode(raw)

    monkeypatch.setattr(wa, "_catalog_row", counted_project)
    monkeypatch.setattr(AssetDescriptor, "from_dict", staticmethod(counted_decode))
    rows, monitors = inventory()
    mounted = build_recommendation_index(rows, monitors=monitors)
    assert mounted.match("watch0")[0]["id"] == "s0"
    monitors[0]["metadata"]["alias"] = "changed"
    cold_calls = calls[:]
    calls[:] = [0, 0]
    fresh, badges = inventory()
    assert build_recommendation_index(fresh, monitors=badges) is mounted
    assert calls == [0, 0], "同一已提交页不应在首轮挂载和推荐间重复脱敏和解码"
    assert max(cold_calls) <= len(rows) + len(monitors), "已校验的节点连边不需要重建描述符"
    updated = build_recommendation_index(rows, monitors=monitors)
    assert updated.match("changed")[0]["id"] == "s0" and not updated.match("watch0")
    assert mounted.match("watch0")[0]["id"] == "s0"
