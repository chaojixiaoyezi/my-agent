"""容量维护只从该 owner 的真实容量库或项目子代理来源推进。"""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import run_owner_storage_maintenance_slice
from agent_py_agent.tests.test_hc65_owner_capacity_migration import (
    _wait_for_maintenance,
    _write_flat_legacy_run,
)


@pytest.fixture
def home(tmp_path):
    paths = ensure_my_agent_home(tmp_path / "home")
    try:
        yield paths
    finally:
        assert oc.shutdown_owner_capacity_maintenance(paths.root)


def _maintenance(home, prior):
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    previous = {"storage_maintenance": prior} if prior else {}
    with locked_json_path(home.owner_data_dir / "maintenance.json"):
        return run_owner_storage_maintenance_slice(home, previous, retention, now=200_000, state_locked=True)


def _legacy_source(home, project_name="old-project"):
    project = home.owner_workspace_dir / "runtime" / "workspaces" / project_name
    _write_flat_legacy_run(project, "legacy-run", "RUNNING")
    index = oc.SubagentRunIndex(project / "subagents")
    index.prepare_inventory()
    assert index.coverage()["inventory_ready"] is True
    assert not oc.owner_capacity_dir(home).exists()
    assert not oc._is_cap_family_marked(home.owner_home_dir)
    return project / "subagents"


def test_plain_workspace_without_subagents_never_creates_capacity(home):
    plain = home.owner_workspace_dir / "runtime" / "workspaces" / "plain-project" / "local_store"
    plain.mkdir(parents=True)
    _maintenance(home, {})
    _wait_for_maintenance(home)
    assert not oc.owner_capacity_dir(home).exists()
    assert not oc._is_cap_family_marked(home.owner_home_dir)


def _assert_inventory_converges(home, source, state):
    directory = oc.owner_capacity_dir(home)
    for _ in range(8):
        state = _maintenance(home, state)
        _wait_for_maintenance(home)
        if oc._is_cap_family_marked(home.owner_home_dir):
            with oc._capacity_index(directory, read_only=True).committed() as db:
                row = db.execute("SELECT complete FROM cap_projects WHERE path=?", (str(source),)).fetchone()
                if row is not None and tuple(row) == (1,):
                    occupancy = db.execute("SELECT run_id,active FROM cap_occupancy WHERE project=?", (str(source),))
                    assert [tuple(r) for r in occupancy.fetchall()] == [("legacy-run", 1)]
                    return
    pytest.fail(f"旧项目容量未收敛，已标记={oc._is_cap_family_marked(home.owner_home_dir)}，续点={state.get('capacity_source_cursor')}")


def test_old_project_with_no_owner_capacity_converges_from_maintenance(home):
    source = _legacy_source(home)
    _assert_inventory_converges(home, source, {})


def test_maintenance_carries_cold_source_cursor_to_later_page(home):
    from agent_py_agent.agent.user_space.directory_paging import directory_page

    workspace = home.owner_workspace_dir
    parts = ("runtime", "workspaces")
    projects = {f"project-{index}" for index in range(oc._MIGRATION_PAGE + 8)}
    for name in projects:
        workspace.joinpath(*parts, name).mkdir(parents=True)
    # 目录迭代顺序随平台而异，选择确实不在第一页的项目安装旧源。
    early, _, complete = directory_page(workspace, parts, {}, oc._MIGRATION_PAGE, require_dir_fd=False)
    assert not complete
    source = _legacy_source(home, min(projects.difference(early)))
    state = _maintenance(home, {})
    assert state.get("capacity_source_cursor") and state["continuation_pending"]
    assert not oc.owner_capacity_dir(home).exists()
    _assert_inventory_converges(home, source, state)


@pytest.mark.parametrize("initialized", [False, True])
def test_revocation_after_source_discovery_preserves_capacity(home, monkeypatch, initialized):
    _legacy_source(home)
    directory = oc.owner_capacity_dir(home)
    if initialized:
        with oc._capacity_index(directory).connect() as db:
            initial = [tuple(r) for r in db.execute("SELECT * FROM cap_coverage").fetchall()]
            assert tuple(db.execute("SELECT count(*) FROM cap_projects").fetchone()) == (0,)
    host = oc.resume_owner_capacity_maintenance(home.root)
    discover = oc.owner_capacity_source_page
    found = []

    def revoke_after_read(*args, **kwargs):
        result = discover(*args, **kwargs)
        if result[0]:
            found.append(True)
            assert oc.shutdown_owner_capacity_maintenance(home.root, host=host, fence=True)
        return result

    monkeypatch.setattr(oc, "owner_capacity_source_page", revoke_after_read)
    _maintenance(home, {})
    _wait_for_maintenance(home)
    assert found == [True]
    if initialized:
        with oc._capacity_index(directory, read_only=True).committed() as db:
            assert [tuple(r) for r in db.execute("SELECT * FROM cap_coverage").fetchall()] == initial
            assert tuple(db.execute("SELECT count(*) FROM cap_projects").fetchone()) == (0,)
    else:
        assert not oc._is_cap_family_marked(home.owner_home_dir)
        assert not directory.exists()


@pytest.mark.parametrize("remove_workspace", [False, True])
def test_source_removed_after_discovery_never_imports_vanished_project(home, monkeypatch, remove_workspace):
    source = _legacy_source(home)
    retired = source.parent.parent if remove_workspace else source
    discover = oc.owner_capacity_source_page

    def remove_after_read(*args, **kwargs):
        result = discover(*args, **kwargs)
        if result[0]:
            retired.rename(retired.with_name("retired"))
        return result

    monkeypatch.setattr(oc, "owner_capacity_source_page", remove_after_read)
    _maintenance(home, {})
    _wait_for_maintenance(home)
    directory = oc.owner_capacity_dir(home)
    if remove_workspace:
        assert not oc._is_cap_family_marked(home.owner_home_dir)
        assert not directory.exists()
    elif oc._is_cap_family_marked(home.owner_home_dir):
        with oc._capacity_index(directory, read_only=True).committed() as db:
            assert tuple(db.execute("SELECT count(*) FROM cap_occupancy").fetchone()) == (0,)
            assert not db.execute("SELECT 1 FROM cap_projects WHERE path=?", (str(source),)).fetchall()
    assert not source.exists() and retired.with_name("retired").is_dir()
