"""g135 r2 回归测试：快照与运行事实进库后的压缩、保留期、1208 回退、同日升级与 read_file 直读。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from agent_py_agent.agent.memory_archive.compact_work_state.sources import read_scoped_task_state
from agent_py_agent.agent.memory_archive.runtime_fact_source import (
    RuntimeFactSourceRequest,
    write_runtime_fact_source,
)
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.run_intent import _MAX_FACT_FILES
from agent_py_agent.agent.run_intent_index import intent_candidates
from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool
from agent_py_agent.agent.user_space import kept_files, owner_maintenance
from agent_py_agent.agent.user_space.context_bundle import (
    MainContextBundleRequest,
    build_main_context_bundle,
    latest_main_context_bundle_path,
    read_context_bundle_markdown,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.turn_file_pack import read_turn_file
from agent_py_agent.cli import prepare_runtime_db_rollback


def test_compact_preserves_goal_next_actions_and_desired_outputs_without_disk_dir(tmp_path):
    with kept_files.writable_process_scope(True):
        home = ensure_my_agent_home(tmp_path / "home")
        owner_root = Path(home.owner_home_dir)
        req_id = "req-compact-nodir"
        write_runtime_fact_source(
            RuntimeFactSourceRequest(
                root=owner_root,
                request_id=req_id,
                run_id="run-compact",
                task_id="task-compact",
                user_prompt="Finish g135 snapshot migration cleanly",
                next_actions=["verify static gate", "publish report"],
                delivery_contract={"desired_outputs": ["reports/129a-fc-snapshots-r2.md"]},
                status="running",
                phase="started",
            )
        )
        req_dir = owner_root / "memory_archive" / "runtime_facts" / req_id
        assert not req_dir.exists()
        task_path = req_dir / "task.json"
        state = read_scoped_task_state(task_path, Path(home.owner_workspace_dir))
        assert state["goal"] == "Finish g135 snapshot migration cleanly"
        assert state["next_actions"] == ["verify static gate", "publish report"]
        assert state["delivery_contract"]["desired_outputs"] == ["reports/129a-fc-snapshots-r2.md"]


def test_db_retention_cleans_expired_rows_keeps_daily_last_snapshot_and_enforces_byte_budget(tmp_path):
    with kept_files.writable_process_scope(True):
        home = ensure_my_agent_home(tmp_path / "home")
        owner_root = Path(home.owner_home_dir)
        policy_path = Path(home.owner_retention_json)
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        policy["maintenance_interval_seconds"] = 1
        policy["daily_days"] = 7
        policy["completed_task_days"] = 7
        policy["tool_output_days_after_terminal"] = 7
        policy_path.write_text(json.dumps(policy), encoding="utf-8")

        old_ns = int((time.time() - 90 * 86400) * 1e9)
        day1 = owner_root / "memory_archive" / "snapshots" / "context_bundles" / "2025-01-01"
        day0 = owner_root / "memory_archive" / "snapshots" / "context_bundles" / "2024-12-31"
        snap_old = day1 / "context_bundle_01.json"
        snap_last = day1 / "context_bundle_02.json"
        snap_big = day0 / "context_bundle_big.json"
        snap_day0_last = day0 / "context_bundle_last.json"
        fact_old = owner_root / "memory_archive" / "runtime_facts" / "req-expired" / "task.json"
        manifest_old = owner_root / "memory_archive" / "snapshots" / "tool_manifests" / "expired.json"

        kept_files.write(snap_old, b'{"id":"old"}', mtime_ns=old_ns)
        kept_files.write(snap_last, b'{"id":"last"}', mtime_ns=old_ns + 10_000)
        # 9 MiB oversized expired row (> 8 MiB slice byte budget) + newer small last snapshot on same day.
        kept_files.write(snap_big, b'{"pad":"' + (b"x" * (9 * 1024 * 1024)) + b'"}', mtime_ns=old_ns)
        kept_files.write(snap_day0_last, b'{"id":"day0-last"}', mtime_ns=old_ns + 20_000)
        kept_files.write(
            fact_old,
            json.dumps(
                {
                    "source": "runtime_fact_source",
                    "request_id": "req-expired",
                    "runtime_progress": {"phase": "final"},
                }
            ).encode(),
            mtime_ns=old_ns,
        )
        kept_files.write(manifest_old, b'{"tool":"read_file"}', mtime_ns=old_ns)

        now = time.time() + 120
        for step in range(20):
            owner_maintenance.run_owner_retention_if_due(home, now=now + step * 5)
            if (
                not kept_files.exists(snap_old)
                and not kept_files.exists(snap_big)
                and not kept_files.exists(fact_old)
                and not kept_files.exists(manifest_old)
            ):
                break

        assert not kept_files.exists(snap_old)
        assert kept_files.exists(snap_last)
        assert not kept_files.exists(snap_big)
        assert kept_files.exists(snap_day0_last)
        assert not kept_files.exists(fact_old)
        assert not kept_files.exists(manifest_old)


def test_rollback_cli_exports_locator_and_1208_reads_latest_intent(tmp_path):
    with kept_files.writable_process_scope(True):
        home = ensure_my_agent_home(tmp_path / "home")
        owner_root = Path(home.owner_home_dir)
        for idx in range(14):
            write_runtime_fact_source(
                RuntimeFactSourceRequest(
                    root=owner_root,
                    request_id=f"req-{idx:03d}",
                    run_id=f"run-{idx:03d}",
                    task_id=f"task-{idx:03d}",
                    user_prompt=f"goal number {idx}",
                    delivery_contract={"desired_outputs": [f"out-{idx:03d}.md"]},
                    response_text="ok",
                    status="ok",
                    phase="final",
                )
            )
        # Create a cold task-call segment backed only by runtime.db (no standalone task_calls.sqlite3).
        inspector = TaskCallInspector(owner_root, owner_id="local/main")
        inspector.upsert_task_call({"task_id": "task-cold-001", "started_at": 1})
        assert not (owner_root / "data" / "telemetry" / "task_calls.sqlite3").exists()

        gateway_root = tmp_path / "gateway"
        gateway_root.mkdir(mode=0o700)
        rc = prepare_runtime_db_rollback.main(
            ["--owner-home", str(owner_root), "--gateway-root", str(gateway_root), "--apply"]
        )
        assert rc == 0

    facts_dir = owner_root / "memory_archive" / "runtime_facts"
    locator_path = owner_root / "memory_archive" / ".runtime_facts.latest-run-intent.json"
    assert locator_path.is_file()
    locator = json.loads(locator_path.read_text(encoding="utf-8"))
    assert "req-013" in json.dumps(locator)

    with kept_files.writable_process_scope(False):
        candidates, errors = intent_candidates(facts_dir, limit=_MAX_FACT_FILES)
        assert not errors
        assert candidates and candidates[0].parent.name == "req-013"

    src_1208 = os.environ.get("MY_AGENT_RELEASE_1208_EXPORT", "").strip()
    if src_1208 and Path(src_1208).is_dir():
        env = dict(os.environ, PYTHONPATH=src_1208)
        code = (
            "from pathlib import Path; "
            "from agent_py_agent.agent.run_intent import _MAX_FACT_FILES; "
            "from agent_py_agent.agent.run_intent_index import intent_candidates; "
            f"c, errs = intent_candidates(Path({str(facts_dir)!r}), limit=_MAX_FACT_FILES); "
            "assert not errs and c and c[0].parent.name == 'req-013', (c, errs)"
        )
        proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr or proc.stdout


def test_same_day_upgrade_returns_newer_db_turn_over_stale_disk_latest(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    workspace = Path(home.owner_workspace_dir)

    with kept_files.writable_process_scope(False):
        old_res = build_main_context_bundle(
            MainContextBundleRequest(
                root=workspace,
                home_paths=home,
                user_prompt="stale legacy disk prompt",
                request_id="req-legacy-001",
                run_id="run-legacy-001",
                task_id="task-legacy-001",
                save=True,
            )
        )
        day_dir = Path(old_res.json_path).parent
        stale_md = day_dir / "latest_context_bundle.md"
        stale_json = day_dir / "latest_context_bundle.json"
        assert stale_md.is_file() and stale_json.is_file()

    time.sleep(0.02)
    with kept_files.writable_process_scope(True):
        new_res = build_main_context_bundle(
            MainContextBundleRequest(
                root=workspace,
                home_paths=home,
                user_prompt="fresh db upgraded prompt",
                request_id="req-db-002",
                run_id="run-db-002",
                task_id="task-db-002",
                save=True,
            )
        )
        latest = latest_main_context_bundle_path(home)
        assert latest is not None
        assert Path(latest).name == Path(new_res.json_path).name
        md_text = read_context_bundle_markdown(stale_md)
        assert "req-db-002" in md_text or Path(new_res.json_path).name in md_text
        turn_hit = read_turn_file(stale_json)
        assert turn_hit is not None
        assert "req-db-002" in turn_hit.data.decode("utf-8")


def test_read_file_reads_kept_bundle_and_task_json_without_disk_shadow_files(tmp_path):
    with kept_files.writable_process_scope(True):
        home = ensure_my_agent_home(tmp_path / "home")
        owner_root = Path(home.owner_home_dir)
        workspace = Path(home.owner_workspace_dir)

        bundle = build_main_context_bundle(
            MainContextBundleRequest(
                root=workspace,
                home_paths=home,
                user_prompt="read_file kept bundle check",
                request_id="req-rf-001",
                run_id="run-rf-001",
                task_id="task-rf-001",
                save=True,
            )
        )
        write_runtime_fact_source(
            RuntimeFactSourceRequest(
                root=owner_root,
                request_id="req-rf-001",
                run_id="run-rf-001",
                task_id="task-rf-001",
                user_prompt="read_file kept fact check",
                status="ok",
                phase="final",
            )
        )
        json_path = Path(bundle.json_path)
        md_path = Path(bundle.markdown_path)
        task_path = owner_root / "memory_archive" / "runtime_facts" / "req-rf-001" / "task.json"
        assert not json_path.exists() and not md_path.exists() and not task_path.exists()

        reader = ReadFileTool(owner_root, max_chars=100_000, workspace_roots=[owner_root])
        res_json = reader.execute({"path": str(json_path)})
        res_md = reader.execute({"path": str(md_path)})
        res_task = reader.execute({"path": str(task_path)})
        assert res_json.ok and "req-rf-001" in res_json.output
        assert res_md.ok and "Main Agent Context Bundle" in res_md.output
        assert res_task.ok and "read_file kept fact check" in res_task.output
        assert not json_path.exists() and not md_path.exists() and not task_path.exists()
