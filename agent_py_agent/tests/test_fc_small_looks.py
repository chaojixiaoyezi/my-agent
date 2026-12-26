"""每句话、每几秒都要问一遍的小事：没变过就不再重看，变了仍然马上看得出来。"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent import path_access_policy
from agent_py_agent.agent.assets import workspace_assets as wa
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.common import settled_files
from agent_py_agent.agent.conversation import ConversationStore, store_io
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.owner_scoped_pool import shared_active_owner_registry
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli import gateway_loops

# ---- 空的脚本目录 ----

@pytest.fixture
def scripts(tmp_path, monkeypatch):
    home = tmp_path / "owner"
    (home / "scripts").mkdir(parents=True)
    monkeypatch.setattr(wa, "cache_entry_trustworthy", lambda _mtime: True)
    with wa._CATALOG_LOCK:
        wa._CATALOG_SNAPSHOTS.clear()
    yield home
    with wa._CATALOG_LOCK:
        wa._CATALOG_SNAPSHOTS.clear()


def _ask(home):
    rows, complete = wa.WorkspaceAssetOverlay(owner_home=home).committed_catalog_view("script")
    worker = wa._CATALOG_REFRESH_WORKER
    if worker is not None:
        worker.join(10)
    return [row["id"] for row in rows], complete


def _asked_again(home, monkeypatch):
    asked = []
    monkeypatch.setattr(wa, "_request_catalog_refresh", lambda root, kind: asked.append(kind))
    return _ask(home), asked


def test_an_empty_script_folder_is_not_read_again_until_something_is_put_in(scripts, monkeypatch):
    assert _ask(scripts) == ([], False)
    monkeypatch.setattr(wa, "_CATALOG_REVALIDATE_SECONDS", 0.0)
    with monkeypatch.context() as patch:
        assert _asked_again(scripts, patch) == (([], True), [])
    # 有人直接把一个脚本文件夹放进来，没有经过产品的写法。
    other = scripts.parent / "other"
    other.mkdir()
    ScriptStore(other).save_script(AssetDescriptor("collect", "script", "collect"), "print('x')\n")
    os.rename(other / "scripts" / "collect", scripts / "scripts" / "collect")
    with monkeypatch.context() as patch:
        assert _asked_again(scripts, patch)[1] == ["script"]
    monkeypatch.setattr(wa, "_CATALOG_REVALIDATE_SECONDS", 5.0)
    _ask(scripts)
    assert _ask(scripts) == (["collect"], True)


def test_a_script_folder_with_something_in_it_is_still_read_again_in_time(scripts, monkeypatch):
    assert _ask(scripts) == ([], False)
    # 空的时候记下的“一直有效”不能传给后来存进来的脚本。
    ScriptStore(scripts).save_script(AssetDescriptor("collect", "script", "collect"), "print('x')\n")
    assert _ask(scripts) == (["collect"], True)
    monkeypatch.setattr(wa, "_CATALOG_REVALIDATE_SECONDS", 0.0)
    assert _asked_again(scripts, monkeypatch) == ((["collect"], True), ["script"])


# ---- 压缩段库的身份 ----

@pytest.fixture
def segments(tmp_path, monkeypatch):
    monkeypatch.setattr(settled_files, "_was_settled", lambda _signature, _looked_at: True)
    monkeypatch.setattr(store_io, "own_lineage", lambda _path: 0)
    folder = tmp_path / "compact" / "segments"
    folder.mkdir(parents=True)
    (folder / "a.cepack").write_bytes(b"one")
    return folder


def _listings(monkeypatch):
    seen, real = [], os.scandir
    monkeypatch.setattr(store_io.os, "scandir", lambda path: seen.append(str(path)) or real(path))
    return seen


def test_unchanged_segments_are_listed_once(segments, monkeypatch):
    seen = _listings(monkeypatch)
    first = store_io.segment_identity(segments.parent)
    assert store_io.segment_identity(segments.parent) == first
    assert seen == [str(segments)]


def test_a_replaced_segment_changes_the_identity(segments):
    first = store_io.segment_identity(segments.parent)
    time.sleep(0.02)
    (segments / "new").write_bytes(b"two")
    os.replace(segments / "new", segments / "a.cepack")
    assert store_io.segment_identity(segments.parent) != first


def test_segments_behind_a_link_are_followed(segments, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "segments").symlink_to(segments)
    first = store_io.segment_identity(other)
    time.sleep(0.02)
    (segments / "b.parts").write_bytes(b"two")
    assert store_io.segment_identity(other) != first


def test_no_segments_folder_has_no_identity(tmp_path):
    assert store_io.segment_identity(tmp_path) is None


# ---- 旧版建的运行库 ----

def test_a_database_without_the_family_table_has_nothing_moved_in(tmp_path):
    home = tmp_path / "owners" / "local" / "alice"
    home.mkdir(parents=True)
    RuntimeRepository(runtime_db_path(home))
    kept_files.close_connections(home)
    with sqlite3.connect(runtime_db_path(home)) as conn:
        conn.execute("DROP TABLE kept_families")
    conn.close()
    kept_files.release_readonly_probe(home, scope="user")
    folder = home / "workspace" / "runtime" / "workspaces" / "w" / "conversations" / "wake_queue" / "urgent"
    assert kept_files.probe_dir_generation(folder) is None


# ---- 旧任务检查 ----

@pytest.mark.skipif(not path_access_policy.NAME_ONLY, reason="只有 Linux 能一次证明整条路没有链接")
def test_the_unfinished_task_look_proves_each_folder_in_one_step(tmp_path, monkeypatch):
    home = tmp_path / "home"
    tasks = home / "workspace" / "runtime" / "workspaces" / "w" / "conversations" / "tasks"
    tasks.mkdir(parents=True)
    (home / "tasks" / "2026-12-24").mkdir(parents=True)

    def step_by_step(path, *, strict=False):
        pytest.fail(f"又从根目录一级一级查：{path}")

    monkeypatch.setattr(type(home), "resolve", step_by_step)
    found = discovery.unfinished_task_ids_slice(home, entry_limit=500, time_budget=5.0, conversation_tasks_dir=tasks)
    assert found.complete and found.task_ids == ()


# 函数用途: 指向户外的工作区不能充当空目录证明，换回本人目录后可以重新完成核对。
def test_the_unfinished_task_look_refuses_a_linked_folder(tmp_path):
    home, real = tmp_path / "home", tmp_path / "real"
    (real / "w" / "conversations" / "tasks").mkdir(parents=True)
    (home / "workspace" / "runtime").mkdir(parents=True)
    workspaces = home / "workspace" / "runtime" / "workspaces"
    workspaces.symlink_to(real)
    refused = discovery.unfinished_task_ids_slice(home, entry_limit=500, time_budget=5.0)
    assert not refused.complete and refused.stop_reason == "source_unreadable"
    assert refused.cursor is None and refused.task_ids == ()
    workspaces.unlink()
    real.rename(workspaces)
    found = discovery.unfinished_task_ids_slice(home, entry_limit=500, time_budget=5.0)
    assert found.complete and found.task_ids == ()


# ---- 会话任务名单 ----

@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_a")],
                         ids=["tui", "feishu"])
def test_a_list_kept_in_the_database_is_not_visited_after_every_question(tmp_path, monkeypatch, identity):
    home = home_paths(tmp_path / "home")
    owner = resolve_owner_home_location(home.root, identity)
    store = ConversationStore(runtime_paths_for_agent(None, owner.owner_home_dir, owner)["conversation_workspace"])
    agent = SimpleNamespace(home_paths=home, conversation_store=None, config=SimpleNamespace(retention_scan_slice_ms=250))
    views = gateway_loops._GatewayViewMaintenance(SimpleNamespace(agent=agent), gateway_paths_from_root(tmp_path / "gateway"))
    registry, stop = shared_active_owner_registry(agent), threading.Event()
    try:
        store.session_tasks.create(SessionTaskDraft("source", "target", "first"))
        registry.record(identity)
        assert views._take_hint() == identity, "没有证明齐全之前，说一句话就来看一趟"
        assert any(views._visit(identity, stop) for _ in range(8))
        registry.record(identity)
        assert views._take_hint() is None
        # 轮转照旧来；看到不齐，就又回到每句话看一趟。
        monkeypatch.setattr(views, "_view_marks", {})
        assert views._visit(identity, stop) is False
        views._owner_retry.clear()
        registry.record(identity)
        assert views._take_hint() == identity
    finally:
        kept_files.close_connections(owner.owner_home_dir, scope="user")
