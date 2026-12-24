"""共享容量账本按页复核过期预留，覆盖普通 TUI 和飞书 owner。"""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_unlocked
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home


@pytest.fixture(params=[
    pytest.param(OwnerIdentity.local_main(), id="local-main"),
    pytest.param(OwnerIdentity.provider_user("feishu", "ou_wave_p"), id="feishu"),
])
def owner(tmp_path, request):
    return ensure_owner_home(tmp_path / "host", request.param)


def _project(owner, name):
    workspace = owner.workspace_dir / "runtime" / "workspaces" / name / "subagents"
    directory = oc.owner_capacity_dir(SimpleNamespace(owner_workspace_dir=owner.workspace_dir))
    index = SubagentRunIndex(workspace, capacity_directory=directory)
    index.prepare_inventory()
    with oc._capacity_index(directory).connect(write=True) as db:
        oc._register_project(db, str(workspace), oc._index_generation(index))
        db.execute("UPDATE projects SET complete=1 WHERE path=?", (str(workspace),))
        db.execute("UPDATE coverage SET complete=1")
    return SimpleNamespace(
        workspace=workspace,
        owner_workspace_dir=owner.workspace_dir,
        persistence=SimpleNamespace(run_index=index, open_subagent_stores=lambda: None),
    )


def _write_reservations(directory, reservations):
    with oc._owner_transaction(directory):
        ledger = oc._read_ledger(directory)
        ledger["reservations"] = reservations
        write_private_json_file_atomic_unlocked(directory / oc._LEDGER_NAME, ledger)


def test_expiry_reaches_later_reservations_at_capacity(owner):
    blocked = _project(owner, "blocked")
    request = _project(owner, "request")
    directory = oc.owner_capacity_dir(request)
    batch = oc._RECLAIM_BATCH
    reservations = {
        f"{i:04}": {
            "workspace": str(blocked.workspace),
            "count": 1,
            "expires_at": 1000,
            "run_ids": [f"run-{i:04}"],
            "published_pending_index": i < 2 * batch,
        }
        for i in range(2 * batch + 1)
    }
    _write_reservations(directory, reservations)
    args = {"count": 1, "run_ids": ["run-new"], "caps": {"owner_cap": len(reservations)}, "now": 1001}

    for _ in range(2):
        decision = oc.reserve_owner_batch(request, **args)
        assert decision is not None and not decision.admitted and decision.reclaimed == 0

    decision = oc.reserve_owner_batch(request, **args)
    assert decision is not None and decision.admitted and decision.reclaimed == 1
    assert decision.owner_active == decision.reserved == 2 * batch
    remaining = oc._read_ledger(directory)["reservations"]
    assert f"{2 * batch:04}" not in remaining
    assert all(f"{i:04}" in remaining for i in range(2 * batch))



def _reserve(project, run_ids):
    decision = oc.reserve_owner_batch(
        project, count=len(run_ids), run_ids=run_ids, caps={"owner_cap": 100}, now=1000,
    )
    assert decision is not None and decision.reservation is not None
    return decision.reservation.reservation_id


def test_missing_project_reclaims_only_proven_unpublished_ids(owner, monkeypatch):
    project = _project(owner, "vanished")
    incomplete = _project(owner, "incomplete")
    directory = oc.owner_capacity_dir(project)
    projection = oc._capacity_index(directory)
    workspace = str(project.workspace)
    generation = oc._index_generation(project.persistence.run_index)
    with projection.connect(write=True) as db:
        db.execute("UPDATE projects SET complete=0,capacity_slots=1 WHERE path=?", (str(incomplete.workspace),))

    batch = _reserve(project, ["unpublished", "settled", "publishing"])
    pending = _reserve(project, ["pending-locator"])
    live = _reserve(project, ["creator-live"])
    stale = _reserve(project, ["different-project-generation"])
    rebuilt = _reserve(project, ["different-owner-inventory"])
    legacy = _reserve(project, ["legacy-pid-only"])
    unproven = _reserve(incomplete, ["no-complete-publication-basis"])
    reservations = oc._read_ledger(directory)["reservations"]
    assert "publication_basis" not in reservations[unproven]
    reservations[pending]["published_pending_index"] = True
    reservations[stale]["project_generation"] = "0:0"
    reservations[rebuilt]["publication_basis"] = [0, 0]
    for field in ("creator_domain", "creator_start_time", "project_generation", "publication_basis"):
        reservations[legacy].pop(field)

    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE,
    ) as creator:
        for token in (batch, pending, stale, rebuilt, legacy, unproven):
            reservations[token]["pid"] = creator.pid
            if token != legacy:
                reservations[token]["creator_start_time"] = oc.process_start_time(creator.pid)
        creator.communicate(input=b"x", timeout=5)

    _write_reservations(directory, reservations)
    project.workspace.rename(owner.root / "removed-project")
    incomplete.workspace.rename(owner.root / "removed-incomplete")
    with projection.connect(write=True) as db:
        oc._set_run_occupancy(db, workspace, generation, "settled", (1,))
    oc._verify_project_generations(projection)
    with projection.committed() as db:
        assert db.execute("SELECT complete FROM projects WHERE path=?", (workspace,)).fetchone() == (0,)

    verify_creator = oc._reservation_creator_gone
    staged = False

    def verify_and_publish(row):
        nonlocal staged
        gone = verify_creator(row)
        if gone and "publishing" in row["run_ids"] and not staged:
            # 旧目录在宿主交接时可滞后发表占位。让容量写者在回收证据核查前提交。
            with projection.connect(write=True) as db:
                db.execute(
                    "INSERT INTO occupancy(project,run_id,active,generation,intent) VALUES(?,?,0,?,?)",
                    (workspace, "publishing", generation, "concurrent-intent"),
                )
            staged = True
        return gone

    monkeypatch.setattr(oc, "_reservation_creator_gone", verify_and_publish)
    assert oc._reclaim_expired(directory, oc._read_ledger(directory), 1301) == 1
    remaining = oc._read_ledger(directory)["reservations"]
    assert batch not in remaining
    assert all(token in remaining for token in (pending, live, stale, rebuilt, legacy, unproven))
    assert any(row["run_ids"] == ["publishing"] and row["published_pending_index"] for row in remaining.values())
    assert staged and not project.workspace.exists() and not incomplete.workspace.exists()
    with projection.committed() as db:
        assert db.execute("SELECT value FROM active_total").fetchone() == (1,)



def test_recreated_project_reclaims_only_expired_reservation_with_gone_creator(owner):
    project = _project(owner, "recreated")
    directory = oc.owner_capacity_dir(project)
    generation = oc._index_generation(project.persistence.run_index)
    gone = _reserve(project, ["creator-gone"])
    live = _reserve(project, ["creator-live"])
    unknown = _reserve(project, ["creator-unknown"])
    reservations = oc._read_ledger(directory)["reservations"]
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE,
    ) as creator:
        reservations[gone]["pid"] = creator.pid
        reservations[gone]["creator_start_time"] = oc.process_start_time(creator.pid)
        creator.communicate(input=b"x", timeout=5)
    reservations[unknown]["creator_domain"] = "different-process-domain"
    reservations[unknown]["pid"] = reservations[gone]["pid"]
    reservations[unknown]["creator_start_time"] = reservations[gone]["creator_start_time"]
    _write_reservations(directory, reservations)

    project.workspace.rename(owner.root / "previous-project")
    replacement = _project(owner, "recreated")
    assert replacement.workspace == project.workspace
    assert oc._index_generation(replacement.persistence.run_index) != generation

    decision = oc.reserve_owner_batch(
        replacement, count=1, run_ids=["replacement-run"], caps={"owner_cap": 3}, now=1301,
    )
    assert decision is not None and decision.admitted and decision.reservation is not None
    assert decision.reclaimed == 1
    assert decision.owner_active == decision.reserved == 2
    remaining = oc._read_ledger(directory)["reservations"]
    assert set(remaining) == {live, unknown, decision.reservation.reservation_id}
    assert remaining[live] == reservations[live]
    assert remaining[unknown] == reservations[unknown]
