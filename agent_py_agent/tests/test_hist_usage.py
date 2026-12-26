"""历史量翻十倍，使用账清理和目录复核只处理到期或变化的记录。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

from agent_py_agent.agent.assets import monitor_adapter
from agent_py_agent.agent.assets import usage_store as usage
from agent_py_agent.agent.assets import workspace_assets as catalog
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionReport
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


# 函数用途: 在隔离根分别走本地和飞书的正规用户目录。
def _home(root, provider):
    local = ensure_my_agent_home(root)
    if provider == "local":
        return local
    return home_paths_with_owner(home_paths(root), ensure_owner_home(root, OwnerIdentity("feishu", "user", "ou_hist")))


# 函数用途: 一半已清过明细的同秒轮次，一半新轮次，所有镜像均在保留期内。
def _seed_usage(home, count, now):
    with usage.usage_connection(home.owner_home_dir) as db:
        older = now - 40 * 86400
        db.execute("""
            WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?)
            INSERT INTO usage_rounds SELECT printf('srun_%032x',i),'job','','done',0,?,
                CASE WHEN i<=? THEN ? ELSE ? END,1,0,0,0,0,0,0,0,'complete',?,'v1','' FROM n
        """, (count, older - 1, count // 2, older, now, now))
        db.execute("""INSERT INTO run_asset_usage SELECT 'summary:'||run_id,'script','fixed','runner',
                      '','',1,0,'done',ended_at,'' FROM usage_rounds""")
        db.execute("""INSERT INTO usage_skill_events SELECT rowid,ended_at,'skill','executed',run_id,run_id,''
                      FROM usage_rounds""")
        db.execute("""INSERT INTO usage_skill_outcomes SELECT 'skill',run_id,'helped',ended_at FROM usage_rounds""")
        usage._save_state(db, "prune", {"ended_at": older, "run_id": f"srun_{count // 2:032x}"})


# 函数用途: 只数实际清理语句的 SQLite 虚拟机指令，再检查原样执行的语句计划。
def _measure_prune(db, now):
    statements = []
    steps = 0

    # 函数用途: 每条虚拟机指令加一，不中断查询。
    def step():
        nonlocal steps
        steps += 1
        return 0

    db.set_trace_callback(statements.append)
    db.set_progress_handler(step, 1)
    try:
        assert usage.prune_usage(db, now=now) == 0
    finally:
        db.set_progress_handler(None, 0)
        db.set_trace_callback(None)
    plans = [row[3] for sql in statements if sql.startswith(("SELECT", "DELETE"))
             for row in db.execute("EXPLAIN QUERY PLAN " + sql)]
    return steps, plans


# 函数用途: 模拟旧库、续点和别的进程补入过期记录，验证空转开销和保留边界。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_prune_seeks_past_finished_rounds(tmp_path, provider):
    counts, roots = [], []
    now = time.time()
    for size in (5000, 50000):
        home = _home(tmp_path / str(size), provider)
        root = home.owner_home_dir
        roots.append(root)
        _seed_usage(home, size, now)
        with usage.usage_connection(root) as db:
            db.executescript("""
                DROP INDEX IF EXISTS usage_rounds_expiry;
                DROP INDEX IF EXISTS run_asset_summary_expiry;
                DROP INDEX IF EXISTS usage_skill_events_expiry;
                DROP INDEX IF EXISTS usage_skill_outcomes_expiry;
            """)
        with usage.usage_connection(root) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
            steps, plans = _measure_prune(db, now)
            counts.append(steps)
        subprocess.run([sys.executable, "-I", "-c", """
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    cut = float(sys.argv[2]) - 92 * 86400
    db.execute("INSERT INTO usage_skill_events VALUES(-1,?,'s','executed','t','t','')", (cut-1,))
    db.execute("INSERT INTO usage_skill_outcomes VALUES('s','t','helped',?)", (cut-1,))
    db.execute("INSERT INTO run_asset_usage VALUES('summary:x','script','a','runner','','',1,0,'done',?,'')", (cut-1,))
    db.execute("INSERT INTO run_asset_usage VALUES('summary:y','script','a','runner','','',1,0,'done',?,'')", (cut,))
    db.execute("UPDATE usage_rounds SET ended_at=? WHERE rowid=1", (cut-1,))
    db.execute("INSERT INTO usage_state VALUES('lookup_retry:srun_00000000000000000000000000000001','{')")
""", str(usage.usage_db_path(root)), str(now)], check=True)
        with usage.usage_connection(root) as db:
            assert usage.prune_usage(db, now=now, limit=1) == 4
            assert not db.execute("SELECT 1 FROM usage_state WHERE key LIKE 'lookup_retry:%'").fetchone()
            assert db.execute("SELECT run_id FROM run_asset_usage WHERE ended_at<=?", (now - 92 * 86400,)).fetchone()[0] == "summary:y"
            assert usage.prune_usage(db, now=now) == 0
    print(provider, "prune VM", counts, plans)
    assert counts[1] <= counts[0] + 20 and max(counts) < 500, (counts, plans)
    assert not any("SCAN " in plan or "TEMP B-TREE" in plan for plan in plans)
    assert sum("expiry" in plan for plan in plans) == 5
    for root in roots:
        with usage.usage_connection(root) as db:
            usage._save_state(db, "prune", {})
            db.execute("""INSERT INTO run_asset_usage SELECT run_id,'fingerprint','v','script',
                          '','',1,0,'done',ended_at,'' FROM usage_rounds WHERE rowid IN (2,3)""")
            assert usage.prune_usage(db, now=now, limit=1) == 1
            assert usage._state(db, "prune", {})["run_id"] == f"srun_{2:032x}"
        with usage.usage_connection(root) as db:
            assert usage.prune_usage(db, now=now, limit=1) == 1
            assert usage._state(db, "prune", {})["run_id"] == f"srun_{3:032x}"


# 函数用途: 同一留存周期持续分片，在下一周期才再次运行使用账，续片保留上次回执。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_usage_once_per_daily_pass(tmp_path, provider, monkeypatch):
    now = time.time()
    calls = []
    original = usage.run_owner_usage_maintenance_isolated

    # 函数用途: 统计真实使用账入口的调用。
    def maintain(home, *, now):
        calls.append(now)
        return original(home, now=now)

    # 函数用途: 用连续推进的留存游标稳定触发续片。
    def retain(home, *, now, config, scan_budget):
        return MemoryRetentionReport(True, (), scan_partial=True, scan_cursor={"step": now.timestamp()})

    monkeypatch.setattr(usage, "run_owner_usage_maintenance_isolated", maintain)
    monkeypatch.setattr(maintenance, "apply_owner_retention", retain)
    counts = []
    for size in (200, 2000):
        home = _home(tmp_path / str(size), provider)
        _seed_usage(home, size, now)
        calls.clear()
        for offset in (0, 1, 2, 86401):
            assert maintenance.run_owner_retention_if_due(home, now=now + offset, include_global_indexes=False).ran
            receipt = json.loads((home.owner_data_dir / "maintenance.json").read_text(encoding="utf-8"))
            assert receipt["asset_usage"]["executed"]
        counts.append(len(calls))
    print(provider, "usage passes", counts)
    assert counts == [2, 2] and calls == [now, now + 86401]


# 函数用途: 按已有资产的目录格式生成独立文件，每个脚本内容各不相同。
def _assets(root, kind, size):
    directory = root / ("data/monitors" if kind == "monitor" else kind + "s")
    directory.mkdir(parents=True, exist_ok=True)
    template = AssetDescriptor("task", kind, "task").to_dict()
    if kind == "script":
        template.update(entrypoint="main.py", interpreter="python3", timeout_seconds=120)
    elif kind == "workflow":
        template.update(steps=[], edges=[])
    for index in range(size):
        name = f"item{index:05}"
        if kind == "monitor":
            path = directory / (name + ".json")
            data = {"id": name, "name": name}
        else:
            folder = directory / name
            folder.mkdir()
            path = folder / (kind + ".json")
            data = dict(template, id=name, name=name)
            if kind == "script":
                (folder / "main.py").write_text(f"print({index})\n", encoding="utf-8")
        path.write_text(json.dumps(data), encoding="utf-8")
    return directory


# 函数用途: 等本次后台读取器退场，检查确实发布了新核验结果。
def _refresh(root, kind):
    previous = catalog._catalog_entry(root, kind)
    catalog._request_catalog_refresh(root, kind)
    with catalog._CATALOG_LOCK:
        worker = catalog._CATALOG_REFRESH_WORKER
    if worker is not None:
        worker.join(20)
        assert not worker.is_alive()
    current = catalog._catalog_entry(root, kind)
    assert current is not None and current is not previous
    return current[1]


# 函数用途: 数实际读过的资产叶和目录枚举，包含按目录句柄相对打开的叶。
def _measure_catalog(root, kind):
    with (patch.object(catalog, "read_bytes_beneath", wraps=catalog.read_bytes_beneath) as reads,
          patch.object(monitor_adapter, "_read_object", wraps=monitor_adapter._read_object) as objects,
          patch.object(os, "scandir", wraps=os.scandir) as listings,
          patch.object(monitor_adapter, "list_names_beneath", wraps=monitor_adapter.list_names_beneath) as inventory):
        rows = _refresh(root, kind)
    files = [call.args[1] for call in reads.call_args_list + objects.call_args_list]
    return rows, files, inventory.call_count + listings.call_count


# 函数用途: 不经本进程写口，分别执行同长度原地改写和原子替换，集合本身的戳可以不变。
def _external_edit(path, name, atomic):
    subprocess.run([sys.executable, "-I", "-c", """
import json, os, sys
from pathlib import Path
p = Path(sys.argv[1])
value = json.loads(p.read_text(encoding='utf-8'))
value['name'] = sys.argv[2]
dest = p.with_suffix('.new') if sys.argv[3]=='replace' else p
dest.write_text(json.dumps(value), encoding='utf-8')
if dest != p:
    os.replace(dest, p)
""", str(path), name, "replace" if atomic else "write"], check=True)


# 函数用途: 冷建后重复复核、跨进程修改、删项补位、冷启动都必须得到相同的有序目录。
@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.parametrize("kind", ["script", "workflow", "monitor"])
def test_catalog_rereads_only_changed_entries(tmp_path, provider, kind, monkeypatch):
    monkeypatch.setattr(catalog, "cache_entry_trustworthy", lambda ns: True)
    counts, file_calls, homes = [], [], []
    # 固定展示同样多的条目，只增加页外历史；记录不产生 open 审计事件的戳检查。
    for size in (256, 2560):
        root = _home(tmp_path / str(size), provider).owner_home_dir
        directory = _assets(root, kind, size)
        homes.append((root, directory, size))
        first = _refresh(root, kind)
        assert len(first) == min(size, catalog._CATALOG_PAGE_ROWS)
        display = first.display_row(0)
        display["tags"].append("changed")
        assert first.display_row(0)["tags"] == first.display_row(1)["tags"] == []
        if kind != "monitor" and size == catalog._CATALOG_PAGE_ROWS:
            overlay = catalog.WorkspaceAssetOverlay(owner_home=root)
            full = overlay.list_assets(kind)
            full[0]["metadata"]["changed"] = True
            assert "changed" not in full[1]["metadata"] and "changed" not in overlay.list_assets(kind)[0]["metadata"]
        reader = "_monitor_catalog_stamp" if kind == "monitor" else "_catalog_stamp"
        with (patch.object(catalog, reader, wraps=getattr(catalog, reader)) as stamps,
              patch.object(os, "lstat", wraps=os.lstat) as links,
              patch.object(os, "stat", wraps=os.stat) as stats,
              patch.object(os, "fstat", wraps=os.fstat) as fstats,
              patch.object(os, "open", wraps=os.open) as opens):
            same, files, scans = _measure_catalog(root, kind)
        file_calls.append((links.call_count, stats.call_count, fstats.call_count, opens.call_count))
        assert first == same
        changed = []
        for index in (0, 1):
            key = first[index]["id"]
            path = (directory / (key + ".json") if kind == "monitor" else directory / key / (kind + ".json"))
            _external_edit(path, "new000000", atomic=bool(index))
            rows, touched, _scans = _measure_catalog(root, kind)
            assert rows[index]["name"] == "new000000"
            assert rows[-1] == first[-1]
            changed.append(len(touched))
        counts.append((stamps.call_count, len(files), scans, *changed))
        path.unlink()
        if kind != "monitor":
            if kind == "script":
                (path.parent / "main.py").unlink()
            path.parent.rmdir()
        after = _refresh(root, kind)
        assert after[1]["id"] == "item00002"
        assert len(after) == min(size - 1, catalog._CATALOG_PAGE_ROWS)
        with catalog._CATALOG_LOCK:
            del catalog._CATALOG_SNAPSHOTS[root, kind]
        assert _refresh(root, kind) == after
    print(provider, kind, "lstat, stat, fstat, open", file_calls)
    print(provider, kind, "store stamps, unchanged reads, listings, edit, replace", counts)
    assert counts == [(1, 0, 0, 1, 1) if kind == "monitor" else (1, 0, 0, 2, 2)] * 2
    assert sum(file_calls[1]) <= sum(file_calls[0]) + 4
    for root, directory, size in homes:
        if kind == "monitor":
            _check_monitor_job(root, size)
        elif kind == "script":
            _check_damaged_asset(root, directory)


# 函数用途: 调度文件换代只重算变动的任务，删除态优先于旧绑定。
def _check_monitor_job(root, size):
    path = root / "data" / "scheduler" / "store.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    jobs = {f"item{i:05}": {"job_id": f"item{i:05}", "status": "active"} for i in range(size)}
    path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
    assert _refresh(root, "monitor")[0]["enabled"]
    assert not _measure_catalog(root, "monitor")[1]
    jobs["item00000"]["status"] = "deleted"
    jobs["item00002"]["run_count"] = 43
    path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
    rows, files, _scans = _measure_catalog(root, "monitor")
    assert rows[0]["id"] == "item00001"
    assert rows[1]["runtime_summary"]["run_count"] == 43
    assert len(files) <= 4  # 两份共享定义、一条变动、一条补页。


# 函数用途: 损坏一项时仍能更新邻项；待提交事务或链接不能成为新的目录快照。
def _check_damaged_asset(root, directory):
    broken = directory / "item00000" / "script.json"
    good = directory / "item00002" / "script.json"
    original = broken.read_bytes()
    broken.write_text("{", encoding="utf-8")
    _external_edit(good, "updated", atomic=True)
    with patch.object(catalog, "_CATALOG_REVALIDATE_SECONDS", 0):
        rows = _refresh(root, "script")
    assert rows[0]["name"] == "updated" and rows[0]["id"] == "item00002"
    assert not catalog._catalog_entry(root, "script")[3]
    broken.write_bytes(original)
    marker = broken.with_name(catalog.TRANSACTION_FILE)
    marker.write_text("{}", encoding="utf-8")
    with pytest.raises(catalog.AssetCatalogPending):
        list(catalog._read_background_catalog(root, "script"))
    marker.unlink()
    broken.unlink()
    broken.symlink_to(good)
    with pytest.raises(NoFollowPathError):
        list(catalog._read_background_catalog(root, "script"))
    broken.unlink()
    broken.write_bytes(original)
    with patch.object(catalog, "cache_entry_trustworthy", return_value=False):
        assert _refresh(root, "script")[0]["id"] == "item00000"
    # 刚读时戳还没放稳，即使这次已经放稳也不能把旧戳直接当证据。
    assert _measure_catalog(root, "script")[1]
    assert not _measure_catalog(root, "script")[1]
