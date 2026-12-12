from __future__ import annotations

from pathlib import Path


def test_global_index_can_read_latest_owner_and_task_refs(tmp_path: Path) -> None:
    from agent_py_agent.agent.user_space.home_indexes import (
        AgentIndexRef,
        RunIndexRef,
        TaskIndexRef,
        dangling_index_refs,
        register_agent_ref,
        register_owner_ref,
        register_run_ref,
        register_task_ref,
    )
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
    from agent_py_agent.tests.support.home_records import index_rows

    home = ensure_my_agent_home(tmp_path)
    owner = ensure_owner_home(tmp_path, OwnerIdentity.provider_user("feishu", "ou_1"))
    register_owner_ref(home, owner)
    task_path = owner.tasks_dir / "task-1"
    run_path = task_path / "work"
    run_path.mkdir(parents=True)
    register_task_ref(home, TaskIndexRef(owner_id=owner.owner_id, task_id="task-1", task_path=task_path, status="running", title="分析项目"))
    register_run_ref(home, RunIndexRef(owner_id=owner.owner_id, task_id="task-1", run_id="run-1", run_path=run_path, status="running"))
    register_agent_ref(home, AgentIndexRef(owner_id=owner.owner_id, task_id="task-1", agent_id="agent-1", run_path=run_path, status="running"))

    owners = index_rows(home.global_index_owners_jsonl)
    tasks = index_rows(home.global_index_active_tasks_jsonl, owner_id=owner.owner_id)
    runs = index_rows(home.global_index_active_runs_jsonl, owner_id=owner.owner_id, task_id="task-1")
    agents = index_rows(home.global_index_active_agents_jsonl, owner_id=owner.owner_id, task_id="task-1")

    assert owners[0]["owner_id"] == "providers/feishu/users/ou_1"
    assert tasks[0]["task_id"] == "task-1"
    assert tasks[0]["title"] == "分析项目"
    assert runs[0]["run_id"] == "run-1"
    assert agents[0]["agent_id"] == "agent-1"
    assert dangling_index_refs(home) == []


def test_home_backup_snapshot_report_preserves_bad_manifest(tmp_path: Path) -> None:
    from agent_py_agent.agent.user_space.home_backup import (
        latest_home_backup_snapshots_report,
    )
    from agent_py_agent.agent.user_space.home_doctor import build_home_doctor_report
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / "home")
    good = home.system_backups_dir / "backup_20260602T000000Z" / "manifest.json"
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_text('{"mode":"snapshot","reason":"good"}', encoding="utf-8")
    bad_manifest = home.system_backups_dir / "backup_20260601T000000Z" / "manifest.json"
    bad_manifest.parent.mkdir(parents=True, exist_ok=True)
    bad_manifest.write_text("{bad-json}\n", encoding="utf-8")

    report = latest_home_backup_snapshots_report(home)
    doctor = build_home_doctor_report(home)

    assert report.snapshots[0]["manifest_path"] == str(good)
    assert report.load_errors
    assert report.load_errors[0]["context"] == "home_backup.manifest"
    assert report.load_errors[0]["path"] == str(bad_manifest)
    assert doctor["backup"]["load_errors"] == report.load_errors
