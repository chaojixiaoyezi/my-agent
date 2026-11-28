"""容量维护只从该 owner 的真实容量库或项目子代理来源推进。"""

import sqlite3
from contextlib import closing
from functools import partial
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundCommitRefused,
    BackgroundShutdown,
    commit_transition_gate,
)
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


def _maintenance(home, prior, coordinator):
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    previous = {"storage_maintenance": prior} if prior else {}
    if coordinator:
        return run_owner_storage_maintenance_slice(
            home, previous, retention, now=200_000, coordinator=True,
            commit_transition=partial(commit_transition_gate, owner="local/main"),
        )
    with locked_json_path(home.owner_data_dir / "maintenance.json"):
        return run_owner_storage_maintenance_slice(home, previous, retention, now=200_000, state_locked=True)


def _legacy_source(home, project_name="old-project"):
    project = home.owner_workspace_dir / "runtime" / "workspaces" / project_name
    _write_flat_legacy_run(project, "legacy-run", "RUNNING")
    index = oc.SubagentRunIndex(project / "subagents")
    index.prepare_inventory()
    assert index.path.is_file()
    assert not oc.owner_capacity_dir(home).exists()
    return project / "subagents"


@pytest.mark.parametrize("coordinator", [False, True])
def test_plain_workspace_without_subagents_never_creates_capacity(home, coordinator):
    plain = home.owner_workspace_dir / "runtime" / "workspaces" / "plain-project" / "local_store"
    plain.mkdir(parents=True)
    with BackgroundShutdown().commit_scope():
        _maintenance(home, {}, coordinator)
    _wait_for_maintenance(home)
    assert not oc.owner_capacity_dir(home).exists()


def _assert_inventory_converges(home, source, coordinator, state):
    capacity = oc.owner_capacity_dir(home) / "capacity.sqlite3"
    for _ in range(8):
        state = _maintenance(home, state, coordinator)
        _wait_for_maintenance(home)
        if capacity.is_file():
            with closing(sqlite3.connect(capacity.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT complete FROM projects WHERE path=?", (str(source),)).fetchone()
                if row == (1,):
                    occupancy = db.execute("SELECT run_id,active FROM occupancy WHERE project=?", (str(source),))
                    assert occupancy.fetchall() == [("legacy-run", 1)]
                    return
    pytest.fail(f"旧项目容量未收敛，容量库存在={capacity.exists()}，续点={state.get('capacity_source_cursor')}")


@pytest.mark.parametrize("coordinator", [False, True])
def test_old_project_with_no_owner_capacity_converges_from_maintenance(home, coordinator):
    source = _legacy_source(home)
    with BackgroundShutdown().commit_scope():
        _assert_inventory_converges(home, source, coordinator, {})


def test_coordinator_carries_cold_source_cursor_to_later_page(home):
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
    with BackgroundShutdown().commit_scope():
        state = _maintenance(home, {}, True)
        assert state.get("capacity_source_cursor") and state["continuation_pending"]
        assert not oc.owner_capacity_dir(home).exists()
        _assert_inventory_converges(home, source, True, state)


@pytest.mark.parametrize("initialized", [False, True])
def test_revocation_after_source_discovery_preserves_capacity(home, monkeypatch, initialized):
    _legacy_source(home)
    directory = oc.owner_capacity_dir(home)
    if initialized:
        with oc._capacity_index(directory).connect() as db:
            initial = db.execute("SELECT * FROM coverage").fetchall()
            assert db.execute("SELECT count(*) FROM projects").fetchone() == (0,)
    control = BackgroundShutdown()
    discover = oc.owner_capacity_source_page
    found = []

    def revoke_after_read(*args, **kwargs):
        result = discover(*args, **kwargs)
        if result[0]:
            found.append(True)
            control.stop()
        return result

    monkeypatch.setattr(oc, "owner_capacity_source_page", revoke_after_read)
    with control.commit_scope(), pytest.raises(BackgroundCommitRefused):
        _maintenance(home, {}, True)
    _wait_for_maintenance(home)
    assert found == [True]
    if initialized:
        with oc._capacity_index(directory, read_only=True).committed() as db:
            assert db.execute("SELECT * FROM coverage").fetchall() == initial
            assert db.execute("SELECT count(*) FROM projects").fetchone() == (0,)
    else:
        assert not directory.exists()


def test_source_removed_after_discovery_preserves_continuation_without_new_database(home, monkeypatch):
    source = _legacy_source(home)
    discover = oc.owner_capacity_source_page

    def remove_after_read(*args, **kwargs):
        result = discover(*args, **kwargs)
        if result[0]:
            source.rename(source.with_name("retired"))
        return result

    monkeypatch.setattr(oc, "owner_capacity_source_page", remove_after_read)
    with BackgroundShutdown().commit_scope():
        state = _maintenance(home, {}, True)
    assert state["capacity_maintenance_deferred"] and state["continuation_pending"]
    _wait_for_maintenance(home)
    assert not oc.owner_capacity_dir(home).exists()
