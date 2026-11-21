"""已提交资产目录的脱敏、失效与覆盖行为。"""

from __future__ import annotations

import os
import subprocess
import sys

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


def test_cold_process_rebuilds_once_under_shared_lock(tmp_path, monkeypatch):
    home = _home(tmp_path)
    _clear_snapshots()  # 新进程，或别的进程写入后本进程尚无该根快照
    calls = _root_reads(monkeypatch)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    first = overlay.catalog_assets("script")
    assert len(calls) == 1 and [row["id"] for row in first] == ["collect"]
    assert overlay.catalog_assets("script") == first
    assert len(calls) == 1, "锁读后读者在锁内重新发布快照，此后无锁"
    with pytest.raises(ValueError):
        overlay.catalog_assets("skill")


def test_out_of_band_change_falls_back_to_locked_read(tmp_path, monkeypatch):
    home = _home(tmp_path)
    (home / "scripts" / "stray").mkdir()  # 绕过写口的改动：集合指纹变化，快照失效
    calls = _root_reads(monkeypatch)
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    try:
        rows = overlay.catalog_assets("script")
    except ValueError:
        rows = None  # 原锁读对坏条目的既有判定保持不变
    assert calls, "快照失效时必须退回原根共享锁读"
    if rows is not None:
        assert [row["id"] for row in rows] == ["collect"]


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
    assert overlay.catalog_assets("script")[0]["enabled"] is False
    assert overlay.list_assets("script")[0]["enabled"] is False
