"""60-TUI 1.5 回归：资产写提交时把脱敏目录发布进本进程快照表，组提示无锁读取；指纹失配/未提交批量时退回原锁读。

现场：组提示每次都在各资产根取共享锁重读解析脚本/工作流，连续读者把调度写者饿死；调度每拍取根锁又让列表缓存反复失效。
目录不在 owner 根落盘：根内派生文件会被配额计费且写在准入之外，破坏配额基线与前台扫描口径。
"""

from __future__ import annotations

import os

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
    with wa._LIST_CACHE_LOCK:
        wa._LIST_CACHE.clear()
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
    fingerprint, rows = wa._catalog_entry(home, "script")
    assert fingerprint == wa._collection_fingerprint(home, "script")
    assert [row["id"] for row in rows] == ["collect"]
    assert not {"code", "entrypoint_path", "steps", "body_markdown"} & set(rows[0])
    assert sorted(path.name for path in home.iterdir()) == [".asset-batch.lock", "data", "scripts"], \
        "目录只在进程内发布，owner 根不多出任何派生文件或闸门文件"
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    expected = [{key: value for key, value in row.items() if key not in wa._CATALOG_HIDDEN_FIELDS}
                for row in overlay.list_assets("script")]
    calls = _root_reads(monkeypatch)
    served = overlay.catalog_assets("script")
    assert calls == [], "组提示读已发布目录时不能取资产锁"
    assert served == expected
    served[0]["tags"].append("mutated")
    served[0]["metadata"]["mutated"] = True
    assert overlay.catalog_assets("script") == expected, "返回行是独立副本，调用方改动不能污染共享快照"
    assert [row["id"] for row in decision_candidates._stored_method_descriptors(home)] == ["collect"]


def test_revocation_is_visible_at_the_next_commit(tmp_path, monkeypatch):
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
    with pytest.raises(ValueError):
        wa.WorkspaceAssetOverlay(owner_home=home).catalog_assets("script")
    assert calls
    os.unlink(home / wa._BATCH_FILE)
