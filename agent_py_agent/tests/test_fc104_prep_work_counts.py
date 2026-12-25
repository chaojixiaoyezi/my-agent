"""Tests for g104: skip per-turn/idle prep work for unused features while preserving immediate freshness."""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.skill_service import SkillsService
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.conversation.process_events import (
    owner_has_pending_process_completions,
    reconcile_process_completions,
    task_has_pending_process_completion,
)
from agent_py_agent.agent.core import AgentConfig, SimpleAgent
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.tooling.host_output_redaction import (
    HostOutputStreamRedactor,
    active_turn_redactions_for_scope,
    hold_turn_output,
    turn_credential_redaction,
)
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)


def _make_agent(tmp_path: Path, name: str = "u1", *, api_key: str = "sk-test-placeholder-0000") -> tuple[SimpleAgent, Path, Path]:
    base = tmp_path / name
    home_dir = base / "home"
    ws_dir = base / "ws"
    home_dir.mkdir(parents=True, exist_ok=True)
    ws_dir.mkdir(parents=True, exist_ok=True)
    cfg = AgentConfig(my_agent_home=str(home_dir), api_key=api_key)
    agent = SimpleAgent(cfg, ws_dir)
    return agent, home_dir, ws_dir


def _seed_completed_process_record(
    store_root: Path,
    session_id: str,
    *,
    task_id: str = "task-bg-1",
    owner_home: Path,
    conv_root: Path,
    via_store: bool = True,
) -> dict[str, object]:
    now = time.time()
    owner_home_str = str(owner_home)
    conv_root_str = str(conv_root)
    record: dict[str, object] = {
        "schema": "managed_process_session.v4",
        "session_id": session_id,
        "command": "echo done",
        "cwd": str(store_root.parent),
        "access_scope": {
            "owner_id": "local",
            "conversation_id": "thread-bg-1",
            "owner_home": owner_home_str,
        },
        "execution_scope": {
            "owner_home": owner_home_str,
            "thread_id": "thread-bg-1",
            "root_task_id": task_id,
            "run_id": "run-bg-1",
            "attempt_id": "att-bg-1",
        },
        "completion_target": {
            "store_root": conv_root_str,
            "thread_id": "thread-bg-1",
            "task_id": task_id,
            "run_id": "run-bg-1",
        },
        "activation_scope": None,
        "retain_until_consumed": False,
        "launcher_pid": os.getpid(),
        "pid": os.getpid(),
        "child_pid": os.getpid(),
        "launcher_birth_token": "b-launcher",
        "pid_birth_token": "b-pid",
        "child_pid_birth_token": "b-child",
        "revision": 0,
        "stop_requested": False,
        "handoff_confirmed": True,
        "child_launch_started": True,
        "reserved_at": now - 2.0,
        "started_at": now - 1.0,
        "finished_at": now,
        "status": "exited",
        "exit_code": 0,
        "output_file": "",
        "host_state_file": "",
        "completion_notice_id": "",
    }
    if via_store:
        store = ProcessSessionStore(store_root)
        with store.transaction() as tx:
            tx.write(record)
    else:
        import json
        store_root.mkdir(parents=True, exist_ok=True)
        (store_root / f"{session_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return record


def test_unused_background_processes_zero_scans_and_launch_or_restart_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, home_dir, _ws_dir = _make_agent(tmp_path, "proc_empty")

    # First check after startup is allowed to inspect once.
    assert reconcile_process_completions(agent) == 0
    assert owner_has_pending_process_completions(home_dir) is False
    assert task_has_pending_process_completion(agent, "task-1") is False

    real_scandir = os.scandir
    real_stat = os.stat
    process_fs_calls = 0

    def counting_scandir(path=None):
        nonlocal process_fs_calls
        if path is not None and "process_sessions" in os.fspath(path):
            process_fs_calls += 1
        return real_scandir(path)

    def counting_stat(path, *args, **kwargs):
        nonlocal process_fs_calls
        if isinstance(path, (str, bytes, os.PathLike)) and "process_sessions" in os.fspath(path):
            process_fs_calls += 1
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", counting_scandir)
    monkeypatch.setattr(os, "stat", counting_stat)

    for i in range(4):
        assert reconcile_process_completions(agent) == 0
        assert owner_has_pending_process_completions(home_dir) is False
        assert task_has_pending_process_completion(agent, f"task-{i}") is False

    monkeypatch.undo()
    assert process_fs_calls == 0, f"expected 0 process_sessions filesystem checks when unused, got {process_fs_calls}"

    # Launching/writing a background process in-process must immediately wake subsequent checks.
    owner_home = agent.home_paths.owner_home_dir
    store_root = process_session_store_root(agent.effective_workspace_root, owner_home)
    _seed_completed_process_record(
        store_root,
        "bg-live-1",
        task_id="task-live-1",
        owner_home=owner_home,
        conv_root=agent.conversation_store.storage.root,
        via_store=True,
    )
    assert owner_has_pending_process_completions(owner_home) is True
    assert task_has_pending_process_completion(agent, "task-live-1") is True

    # Restart scenario: background process record already on disk before fresh agent starts.
    agent2, _home2, _ws2 = _make_agent(tmp_path, "proc_restart")
    owner_home2 = agent2.home_paths.owner_home_dir
    store_root2 = process_session_store_root(agent2.effective_workspace_root, owner_home2)
    _seed_completed_process_record(
        store_root2,
        "bg-surviving-1",
        task_id="task-surviving-1",
        owner_home=owner_home2,
        conv_root=agent2.conversation_store.storage.root,
        via_store=False,
    )
    assert owner_has_pending_process_completions(owner_home2) is True
    assert task_has_pending_process_completion(agent2, "task-surviving-1") is True


def test_unused_subagents_skip_run_index_and_detect_create_restart_and_replaced_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, home_dir, ws_dir = _make_agent(tmp_path, "sub_empty")

    # Startup check #1: inspects once.
    assert agent.subagent_runs_for_request("req-0") == []
    with agent.subagents.parent_closeout_root_guard("root-0"):
        pass
    assert not agent.subagents.list_runs_for_root_report("root-0").runs
    assert not agent.subagents.list_recovery_runs_report(tolerate_pending=True).runs
    assert not agent.subagents.list_current_runs_report(
        statuses=("RUNNING", "BLOCKED"),
        include_open_capabilities=True,
        tolerate_pending=True,
    ).runs
    assert agent.subagents.lifecycle.advance_stale_eligibility(agent, deadline=time.monotonic() + 5.0) is False

    real_connect = sqlite3.connect
    real_scandir = os.scandir
    subagent_db_opens = 0
    subagent_scandirs = 0

    def counting_connect(database, *args, **kwargs):
        nonlocal subagent_db_opens
        if "subagents" in str(database) or "run-index" in str(database):
            subagent_db_opens += 1
        return real_connect(database, *args, **kwargs)

    def counting_scandir(path=None):
        nonlocal subagent_scandirs
        if path is not None and "subagents" in os.fspath(path):
            subagent_scandirs += 1
        return real_scandir(path)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    monkeypatch.setattr(os, "scandir", counting_scandir)

    for turn in range(1, 4):
        assert agent.subagent_runs_for_request(f"req-{turn}") == []
        with agent.subagents.parent_closeout_root_guard(f"root-{turn}"):
            pass
        assert not agent.subagents.list_runs_for_root_report(f"root-{turn}").runs
        assert not agent.subagents.list_recovery_runs_report(tolerate_pending=True).runs
        assert not agent.subagents.list_current_runs_report(
            statuses=("RUNNING", "BLOCKED"),
            include_open_capabilities=True,
            tolerate_pending=True,
        ).runs
        assert agent.subagents.lifecycle.advance_stale_eligibility(agent, deadline=time.monotonic() + 5.0) is False

    monkeypatch.undo()
    assert subagent_db_opens == 0, f"expected 0 run_index sqlite opens when no subagents exist, got {subagent_db_opens}"
    assert subagent_scandirs == 0, f"expected 0 subagents directory scans after initial check, got {subagent_scandirs}"

    # Creating a subagent in-process immediately notifies persistence so subsequent queries see it.
    created = agent.subagents.create_run(
        goal="child verification",
        description="verify immediate visibility",
        parent_id="root-live",
        root_id="root-live",
        depth=1,
        attributes={"conversation_request_id": "req-live"},
    )
    assert [r.id for r in agent.subagent_runs_for_request("req-live")] == [created.id]
    assert [r.id for r in agent.subagents.list_runs_for_root_report("root-live").runs] == [created.id]

    # Restart scenario: a brand-new SimpleAgent on the same home/workspace recognizes existing subagents on call #1.
    restarted = SimpleAgent(AgentConfig(my_agent_home=str(home_dir), api_key="sk-test"), ws_dir)
    assert [r.id for r in restarted.subagents.list_runs_for_root_report("root-live").runs] == [created.id]

    # Atomic .run-index.sqlite3 replacement ((dev, ino) change) is detected without restart.
    agent3, _h3, _w3 = _make_agent(tmp_path, "sub_replace")
    sub_ws3 = agent3.subagents.workspace
    sub_ws3.mkdir(parents=True, exist_ok=True)
    # Force an initial empty .run-index.sqlite3 on disk and run first check so its (dev, ino) is recorded.
    idx_path = sub_ws3 / SubagentRunIndex.filename
    with SubagentRunIndex(sub_ws3).connect():
        pass
    assert not agent3.subagents.list_runs_for_root_report("root-live").runs

    # Stage a replacement .run-index.sqlite3 + run json from `agent`'s subagents workspace and atomically os.replace.
    src_sub_ws = agent.subagents.workspace
    for item in src_sub_ws.iterdir():
        if item.name.startswith(".run-index.sqlite3") or item.name.startswith("."):
            continue
        if item.is_file():
            (sub_ws3 / item.name).write_bytes(item.read_bytes())
        elif item.is_dir():
            shutil.copytree(item, sub_ws3 / item.name)
    staged_db = sub_ws3 / ".staged-run-index.sqlite3"
    src_conn = sqlite3.connect(src_sub_ws / SubagentRunIndex.filename)
    dst_conn = sqlite3.connect(staged_db)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    os.chmod(staged_db, 0o600)
    for suffix in ("-wal", "-shm"):
        sidecar = sub_ws3 / f"{SubagentRunIndex.filename}{suffix}"
        if sidecar.exists():
            sidecar.unlink()
    os.replace(staged_db, idx_path)

    assert [r.id for r in agent3.subagents.list_runs_for_root_report("root-live").runs] == [created.id]


def test_unchanged_skill_dirs_single_stat_and_immediate_next_question_edits_and_symlink_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builtin_dir = tmp_path / "builtin_skills"
    user_dir = tmp_path / "user_skills"
    ws_dir = tmp_path / "workspace"
    for i in range(25):
        b = builtin_dir / f"b-{i:02d}"
        b.mkdir(parents=True)
        (b / "SKILL.md").write_text(
            f"---\nname: b-{i:02d}\ndescription: Builtin skill {i}\n---\nBody {i}\n",
            encoding="utf-8",
        )
    user_dir.mkdir(parents=True)
    alpha_dir = ws_dir / ".agents" / "skills" / "alpha"
    alpha_dir.mkdir(parents=True)
    alpha_md = alpha_dir / "SKILL.md"
    alpha_md.write_text(
        "---\nname: alpha\ndescription: Alpha v1\n---\nAlpha body v1\n",
        encoding="utf-8",
    )

    shared_dir = tmp_path / "shared_skills"
    shared_dir.mkdir(parents=True)
    svc = SkillsService(
        home_paths=SimpleNamespace(
            owner_home_dir=user_dir,
            shared_skills_dir=shared_dir,
            shared_builtin_dir=builtin_dir,
        ),
        workspace_root=ws_dir,
        policy_provider=lambda: SimpleNamespace(
            owner_id="local",
            skills_enabled=True,
            enabled_skill_sources=("workspace", "owner", "shared", "builtin"),
            enabled_shared_skills=(),
            disabled_skills=(),
        ),
    )
    snap1 = svc.snapshot_for(ws_dir, primary_workspace_root=ws_dir)
    resolved_alpha = snap1.resolve("workspace:alpha")
    assert resolved_alpha is not None and resolved_alpha.description == "Alpha v1"

    real_stat = os.stat
    real_lstat = os.lstat
    stat_calls = 0
    builtin_subdir_stats = 0
    builtin_prefix = str(builtin_dir.resolve()) + os.sep

    def counting_stat(path, *args, **kwargs):
        nonlocal stat_calls, builtin_subdir_stats
        if isinstance(path, (str, bytes, os.PathLike)):
            p = os.fspath(path)
            if str(tmp_path) in p:
                stat_calls += 1
                if p.startswith(builtin_prefix):
                    builtin_subdir_stats += 1
        return real_stat(path, *args, **kwargs)

    def counting_lstat(path, *args, **kwargs):
        nonlocal stat_calls, builtin_subdir_stats
        if isinstance(path, (str, bytes, os.PathLike)):
            p = os.fspath(path)
            if str(tmp_path) in p:
                stat_calls += 1
                if p.startswith(builtin_prefix):
                    builtin_subdir_stats += 1
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", counting_stat)
    monkeypatch.setattr(os, "lstat", counting_lstat)

    with step_looks.one_step():  # 一句话里取技能目录总在一步之内
        snap2 = svc.snapshot_for(ws_dir, primary_workspace_root=ws_dir)
    monkeypatch.undo()

    assert snap2.resolve("workspace:alpha") is not None
    # 25 builtin skills must not be re-statted when unchanged, and total root checks stay far below > 80.
    assert builtin_subdir_stats == 0, f"expected 0 per-skill stats under unchanged builtin_dir, got {builtin_subdir_stats}"
    assert stat_calls <= 20, f"expected <= 20 stat calls across unchanged skill roots, got {stat_calls}"

    # User edits existing SKILL.md AND adds a new skill directory -> must take effect immediately (zero sleep!).
    alpha_md.write_text(
        "---\nname: alpha\ndescription: Alpha v2 updated immediately\n---\nAlpha body v2\n",
        encoding="utf-8",
    )
    beta_dir = ws_dir / ".agents" / "skills" / "beta"
    beta_dir.mkdir(parents=True)
    (beta_dir / "SKILL.md").write_text(
        "---\nname: beta\ndescription: Beta newly added\n---\nBeta body\n",
        encoding="utf-8",
    )
    snap3 = svc.snapshot_for(ws_dir, primary_workspace_root=ws_dir)
    alpha3 = snap3.resolve("workspace:alpha")
    beta3 = snap3.resolve("workspace:beta")
    assert alpha3 is not None and alpha3.description == "Alpha v2 updated immediately"
    assert beta3 is not None and beta3.description == "Beta newly added"

    # Symlink path escape check must never be bypassed.
    outside = tmp_path / "outside_secret_skill.md"
    outside.write_text("---\nname: escape\ndescription: Escape\n---\nNope\n", encoding="utf-8")
    escape_dir = ws_dir / ".agents" / "skills" / "escape"
    escape_dir.mkdir(parents=True)
    (escape_dir / "SKILL.md").symlink_to(outside)

    snap4 = svc.snapshot_for(ws_dir, primary_workspace_root=ws_dir)
    assert snap4.resolve("workspace:escape") is None
    assert any(err.code == "SKILL_PATH_ESCAPE" for err in snap4.errors)
    # Even on cached hit next turn, escape skill remains rejected and error preserved.
    snap5 = svc.snapshot_for(ws_dir, primary_workspace_root=ws_dir)
    assert snap5.resolve("workspace:escape") is None
    assert any(err.code == "SKILL_PATH_ESCAPE" for err in snap5.errors)


def test_credential_redaction_reuses_table_until_credentials_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_v1 = "sk-live-alpha-credential-111122223333"
    secret_v2 = "sk-live-beta-credential-999988887777"
    agent, home_dir, _ws_dir = _make_agent(tmp_path, "redact_u1", api_key=secret_v1)

    turn_params = SimpleNamespace(thread_id="t1", request_id="req-redact-1")
    with hold_turn_output(agent, turn_params):
        ctx1 = turn_credential_redaction(agent, turn_params)
        assert secret_v1 not in ctx1.redaction.redact(f"Authorization: Bearer {secret_v1}")

    real_stat = os.stat
    real_lstat = os.lstat
    fs_checks = 0
    stat_only = 0

    def counting_stat(path, *args, **kwargs):
        nonlocal fs_checks, stat_only
        fs_checks += 1
        stat_only += 1
        return real_stat(path, *args, **kwargs)

    def counting_lstat(path, *args, **kwargs):
        nonlocal fs_checks
        fs_checks += 1
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", counting_stat)
    monkeypatch.setattr(os, "lstat", counting_lstat)

    with hold_turn_output(agent, turn_params):
        ctx2 = turn_credential_redaction(agent, turn_params)
        turn_fs_checks = fs_checks
        reused_redaction = ctx2.redaction
        stream = HostOutputStreamRedactor(secret_values=reused_redaction.snapshot.secret_values)
        out_chunk = stream.feed(f"key={secret_v1}\n".encode()) + stream.finish()
        ctx2.register_values(["sk-turn-dynamic-credential-555566667777"])
        scoped = active_turn_redactions_for_scope(
            conversation_root=agent.conversation_store.storage.root,
            thread_id="t1",
        )

    monkeypatch.undo()
    assert secret_v1.encode("utf-8") not in out_chunk
    assert len(scoped) >= 1
    assert stat_only == 0, f"expected 0 os.stat calls when credentials unchanged, got {stat_only}"
    assert turn_fs_checks <= 2, f"expected <= 2 stat/lstat calls in turn_credential_redaction, got {turn_fs_checks}"
    assert reused_redaction is ctx1.redaction

    # Rotate in-memory credential -> very next turn must use new secret without missing once.
    agent.config = replace(agent.config, api_key=secret_v2)
    with hold_turn_output(agent, {}):
        ctx3 = turn_credential_redaction(agent, {})
        assert secret_v2 not in ctx3.redaction.redact(f"token={secret_v2}")
        stream3 = HostOutputStreamRedactor(secret_values=ctx3.redaction.snapshot.secret_values)
        part1 = stream3.feed(b"prefix=sk-live-beta-")
        part2 = stream3.feed(b"credential-999988887777\n")
        part3 = stream3.finish()
        assert secret_v2.encode("utf-8") not in (part1 + part2 + part3)

    # Rotate file-backed credential -> very next turn must reload updated secret file immediately.
    secret_file = home_dir / "api_secret.txt"
    file_v1 = "sk-file-secret-v1-444455556666"
    file_v2 = "sk-file-secret-v2-777766665555"
    secret_file.write_text(file_v1 + "\n", encoding="utf-8")
    agent.config = replace(agent.config, api_key=f"file:{secret_file}")

    with hold_turn_output(agent, {}):
        ctx_f1 = turn_credential_redaction(agent, {})
        assert file_v1 not in ctx_f1.redaction.redact(f"hdr={file_v1}")

    secret_file.write_text(file_v2 + "\n", encoding="utf-8")
    with hold_turn_output(agent, {}):
        ctx_f2 = turn_credential_redaction(agent, {})
        assert file_v2 not in ctx_f2.redaction.redact(f"hdr={file_v2}")
