"""RF-W8：owner 容量维护核查无人监管的活跃占用——终态经正常 settle 结清，非终态且 runner 已过期的只标记、
告警并在 status 列出，绝不自动释放名额。"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.contracts.owner_capacity_residual import read_unsupervised_residual
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.subagents.services.persistence.service import (
    _canonical_state_ref_from_payload,
    _read_state_payload,
)
from agent_py_agent.cli import local_status_snapshot

_STALE_AGE_SECONDS = 1000


def _manager(tmp_path, project: str) -> SubAgentManager:
    """同一 owner home 下按项目分开的子代理工作区（与真实布局一致）。"""
    home = tmp_path / "owner-home"
    (tmp_path / project).mkdir(exist_ok=True)
    workspace = home / "workspace" / "runtime" / "workspaces" / project / "subagents"
    return SubAgentManager(workspace, workspace_root=tmp_path / project, owner_home_dir=str(home),
                           execution_mode="local_unmanaged")


def _projection(manager):
    return oc._capacity_index(oc.owner_capacity_dir(manager))


def _status_agent(manager):
    """status 侧只看 owner 工作区路径（与 GatewayClientContext.home_paths 同形）。"""
    return SimpleNamespace(home_paths=SimpleNamespace(owner_workspace_dir=oc.owner_capacity_dir(manager).parents[2]))


def _residual(manager):
    with _projection(manager).committed() as db:
        return read_unsupervised_residual(db)


def _status_coverage(manager):
    coverage = {}
    local_status_snapshot._capacity_residual(_status_agent(manager), coverage)
    return coverage


def _occupancy(manager, run_id):
    with _projection(manager).committed() as db:
        return db.execute("SELECT active,intent FROM occupancy WHERE project=? AND run_id=?",
                          (oc._workspace_key(manager.workspace), run_id)).fetchone()


def _project_row(manager):
    with _projection(manager).committed() as db:
        return db.execute("SELECT complete,issue FROM projects WHERE path=?",
                          (oc._workspace_key(manager.workspace),)).fetchone()


def _local_active(manager, run_id):
    with manager.persistence.run_index.committed() as db:
        return db.execute("SELECT active FROM runs WHERE run_id=?", (run_id,)).fetchone()


def _end_canonical_without_index(manager, run_id, status="DONE"):
    """只改权威记录为终态、不经索引与投影：复现进程在规范写入后、索引提交前退出留下的活跃占用。"""
    locator = manager.workspace / run_id / "task.json"
    payload = _read_state_payload(locator)
    payload["status"] = status
    write_private_json_file_atomic(Path(_canonical_state_ref_from_payload(payload)), payload)


def _age_index(manager, seconds=_STALE_AGE_SECONDS):
    """把项目运行索引（含 WAL）的最后写入时间推回到 seconds 秒前，模拟这段时间里无人写过。"""
    index = manager.workspace / SubagentRunIndex.filename
    moment = time.time() - seconds
    for surface in (index, index.with_name(index.name + "-wal")):
        if surface.exists():
            os.utime(surface, (moment, moment))


def _observed_for(monkeypatch, manager, seconds=_STALE_AGE_SECONDS):
    monkeypatch.setitem(oc._SUPERVISION_SINCE, _projection(manager).workspace, time.monotonic() - seconds)


def _sweep(manager):
    projection = _projection(manager)
    after = ""
    while True:
        after, _pending = oc._maintenance_pass(projection, after)
        if not after:
            return


def _fresh_session(manager, run_id):
    now = time.time()
    assert manager.save_runner_session(run_id, {"status": "running", "heartbeat_at": now,
                                                "session_id": f"session-{run_id}"}, now=now)


@pytest.fixture(autouse=True)
def _clean_supervision_state():
    oc._SUPERVISION_CHECKED.clear()
    yield
    oc._SUPERVISION_CHECKED.clear()
    oc._SUPERVISION_SINCE.clear()


@pytest.fixture
def unsupervised_project(tmp_path, monkeypatch):
    manager = _manager(tmp_path, "pytest-left-behind")
    done = manager.create_run(goal="已完成但占用未结清", root_id="root", parent_id="root")
    stuck = manager.create_run(goal="宿主已退出的运行", root_id="root", parent_id="root")
    cancelled = manager.create_run(goal="已取消但占用未结清", root_id="root", parent_id="root")
    for run in (done, stuck, cancelled):
        assert _occupancy(manager, run.id) == (1, None)
    assert _project_row(manager) == (1, "")
    _end_canonical_without_index(manager, done.id)
    _end_canonical_without_index(manager, cancelled.id, status="CANCELLED")
    assert _local_active(manager, done.id) == (1,) and _occupancy(manager, done.id) == (1, None)
    _age_index(manager)
    _observed_for(monkeypatch, manager)
    return SimpleNamespace(manager=manager, done=done.id, stuck=stuck.id, cancelled=cancelled.id)


def test_t81_terminal_runs_settle_and_stale_nonterminal_run_is_surfaced_not_released(unsupervised_project, caplog):
    case = unsupervised_project
    manager = case.manager
    with caplog.at_level(logging.INFO, logger=oc.__name__):
        _sweep(manager)

    for run_id in (case.done, case.cancelled):
        assert _occupancy(manager, run_id) == (0, None), "终态运行经正常 settle 路径结清"
        assert _local_active(manager, run_id) == (0,), "本地索引同步成终态"
    assert _occupancy(manager, case.stuck) == (1, None), "非终态且 runner 过期：保留占用，不自动释放"
    assert _local_active(manager, case.stuck) == (1,)
    assert _project_row(manager) == (1, "unsupervised_active_runs")
    assert oc.owner_active_count(manager) == 1, "owner 名额只剩那个无人监管的运行"

    warnings = [record.getMessage() for record in caplog.records
                if record.getMessage().startswith("CAPACITY_RESIDUAL_UNSUPERVISED ")]
    assert len(warnings) == 1
    assert "reason_code=capacity_residual_unsupervised project=pytest-left-behind unsupervised=1 " in warnings[0]
    assert f"run_ids={case.stuck} " in warnings[0] and "effect=occupancy_kept_not_released" in warnings[0]
    assert any("CAPACITY_RESIDUAL_SETTLED project=pytest-left-behind settled=2" in record.getMessage()
               for record in caplog.records)

    residual = _residual(manager)
    assert residual == {"projects": 1, "active_runs": 1, "run_ids": [f"pytest-left-behind/{case.stuck}"]}
    entry = _status_coverage(manager)["capacity_residual_unsupervised"]
    assert (entry["status"], entry["error_code"], entry["active_runs"]) == (
        "partial", "CAPACITY_RESIDUAL_UNSUPERVISED", 1)
    assert entry["run_ids"] == residual["run_ids"] and "不会自动释放" in entry["next_action"]


def test_t81_unchanged_project_is_not_reread_and_marking_is_idempotent(unsupervised_project, monkeypatch, caplog):
    manager = unsupervised_project.manager
    _sweep(manager)
    projection = _projection(manager)
    with projection.connect() as db:
        changes = db.total_changes
    reads = []
    original = oc._settle_or_classify_run
    monkeypatch.setattr(oc, "_settle_or_classify_run", lambda *args: reads.append(args[1]) or original(*args))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=oc.__name__):
        _sweep(manager)
        _sweep(manager)
    assert reads == [], "源戳未变的已标记项目不重读规范记录（自身结清写入不算有人监管）"
    with projection.connect() as db:
        assert db.total_changes == changes
    assert not [record for record in caplog.records if "CAPACITY_RESIDUAL_UNSUPERVISED" in record.getMessage()]


def test_t81_revived_runner_clears_the_mark(unsupervised_project):
    case = unsupervised_project
    manager = case.manager
    _sweep(manager)
    assert _project_row(manager) == (1, "unsupervised_active_runs")
    _fresh_session(manager, case.stuck)  # 监管方接管：写心跳即写运行索引，源戳随之变化
    _sweep(manager)
    assert _project_row(manager) == (1, "")
    assert _occupancy(manager, case.stuck) == (1, None), "仍在跑的运行照常占名额"
    assert _residual(manager) == {"projects": 0, "active_runs": 0, "run_ids": []}
    assert _status_coverage(manager) == {}


def test_t81_fresh_runner_session_is_not_unsupervised(tmp_path, monkeypatch):
    manager = _manager(tmp_path, "live-project")
    live = manager.create_run(goal="仍有存活 runner", root_id="root", parent_id="root")
    _fresh_session(manager, live.id)
    _age_index(manager)  # 索引静默但会话心跳仍新鲜（心跳间隔很长时可能出现）
    _observed_for(monkeypatch, manager)
    _sweep(manager)
    assert _project_row(manager) == (1, "") and _occupancy(manager, live.id) == (1, None)


def test_t81_no_judgement_before_one_threshold_of_observation_or_while_index_is_fresh(unsupervised_project,
                                                                                       monkeypatch):
    case = unsupervised_project
    manager = case.manager
    monkeypatch.setitem(oc._SUPERVISION_SINCE, _projection(manager).workspace, time.monotonic())
    _sweep(manager)
    assert _occupancy(manager, case.done) == (1, None) and _project_row(manager) == (1, ""), "进程刚开始维护不下结论"

    _observed_for(monkeypatch, manager)
    _age_index(manager, seconds=10)
    _sweep(manager)
    assert _occupancy(manager, case.done) == (1, None) and _project_row(manager) == (1, ""), "索引近期有人写过"


def test_t81_gateway_host_threshold_reuses_the_deployment_key(unsupervised_project, tmp_path):
    case = unsupervised_project
    manager = case.manager
    root = tmp_path / "owner-home"
    host = oc.resume_owner_capacity_maintenance(root, stale_after_seconds=_STALE_AGE_SECONDS * 2)
    try:
        assert host.stale_after_seconds == _STALE_AGE_SECONDS * 2
        _sweep(manager)
        assert _project_row(manager) == (1, ""), "部署阈值更长时静默时长不够，不判无人监管"
        host.stale_after_seconds = _STALE_AGE_SECONDS // 2
        oc._SUPERVISION_CHECKED.clear()
        _sweep(manager)
        assert _project_row(manager) == (1, "unsupervised_active_runs")
    finally:
        assert oc.shutdown_owner_capacity_maintenance(root, host=host, fence=True)


def test_t81_gateway_configuration_passes_lease_stale_without_heartbeat_seconds(tmp_path):
    from agent_py_agent.cli import gateway_process

    root = tmp_path / "home-root"
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=root),
                            config=SimpleNamespace(lease_stale_without_heartbeat_seconds=777))
    context = SimpleNamespace(agent=agent)
    assert gateway_process._configure_owner_capacity_maintenance(context, running=True)
    try:
        assert agent._owner_capacity_maintenance_host.stale_after_seconds == 777
    finally:
        assert gateway_process._configure_owner_capacity_maintenance(context, running=False)


def test_t81_status_reads_projection_without_loading_subagent_persistence(unsupervised_project, tmp_path):
    import subprocess
    import sys

    case = unsupervised_project
    _sweep(case.manager)
    workspace = oc.owner_capacity_dir(case.manager).parents[2]
    probe = (
        "import json, sys\n"
        "from types import SimpleNamespace\n"
        "from agent_py_agent.cli import local_status_snapshot as s\n"
        "coverage = {}\n"
        "s._capacity_residual(SimpleNamespace(home_paths=SimpleNamespace(owner_workspace_dir=sys.argv[1])), coverage)\n"
        "print(json.dumps({'coverage': coverage, 'heavy': sorted(m for m in sys.modules\n"
        "    if m.startswith('agent_py_agent.agent.subagents'))}))\n"
    )
    root = Path(local_status_snapshot.__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in (str(root), os.environ.get("PYTHONPATH", "")) if p)}
    done = subprocess.run([sys.executable, "-c", probe, str(workspace)], env=env, capture_output=True, text=True,
                          timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-4000:]
    import json

    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["heavy"] == [], "status 不加载子代理持久化栈"
    entry = result["coverage"]["capacity_residual_unsupervised"]
    assert entry["run_ids"] == [f"pytest-left-behind/{case.stuck}"] and entry["active_runs"] == 1


def test_t81_status_reports_unreadable_or_missing_capacity_projection(tmp_path):
    workspace = tmp_path / "owner-workspace"
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_workspace_dir=workspace))
    coverage = {}
    local_status_snapshot._capacity_residual(agent, coverage)
    assert coverage == {} and not workspace.exists(), "容量库未建时不展示、也不建库"

    database = workspace / "runtime" / "services" / "subagent_capacity" / "capacity.sqlite3"
    database.parent.mkdir(parents=True, mode=0o700)
    os.chmod(workspace, 0o700)
    database.write_bytes(b"not a sqlite database" * 64)
    os.chmod(database, 0o600)
    local_status_snapshot._capacity_residual(agent, coverage)
    entry = coverage["capacity_residual_unsupervised"]
    assert (entry["status"], entry["error_code"]) == ("unavailable", "STATUS_CAPACITY_RESIDUAL_UNAVAILABLE")
    assert entry["source"] == str(database) and entry["load_error"]["error_type"]
