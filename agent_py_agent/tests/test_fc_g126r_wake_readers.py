"""g126r: 唤醒信号进库以后，把所有还在找老文件的读者改过来（先红后绿验收测试）。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.models import ConversationThread, WakeSignal
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.owner_wake_discovery import (
    OwnerRetirementState,
    _owner_fact_signature,
    _owner_proof_digest,
    discover_wake_pending_owners,
    owner_retirement_readiness,
    owner_wake_schedule,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.gateway_loops import _BackgroundOwnerPlannerMixin


def _owner_store_layout(tmp_path: Path, layout: str, slug: str) -> tuple[Path, Path, Path]:
    owners_dir = tmp_path / "owners"
    if layout == "local":
        owner_home = owners_dir / "local" / slug
        store_root = owner_home / "conversations"
    elif layout == "feishu":
        owner_home = owners_dir / "providers" / "feishu" / "users" / slug
        store_root = owner_home / "workspace" / "runtime" / "workspaces" / "ws_feishu" / "conversations"
    else:
        raise ValueError(f"unknown layout {layout!r}")
    owner_home.mkdir(parents=True, exist_ok=True)
    return owners_dir, owner_home, store_root


def _seed_thread(store: ConversationStore, thread_id: str = "th_1") -> ConversationThread:
    thread = ConversationThread(thread_id=thread_id, canonical_user_id="u1")
    store.threads.write(thread)
    return thread


@pytest.mark.parametrize("layout", ["local", "feishu"])
def test_cold_user_normal_wake_discovered_once_readonly_no_resident_handles(
    tmp_path: Path, layout: str,
) -> None:
    """冷用户库里有一条 normal 唤醒、进程刚启动从未打开过他的库：能发现，空冷用户不误判，单户开库<=1次、0常驻句柄。"""
    owners_dir, wake_home, wake_store_root = _owner_store_layout(tmp_path, layout, "u_has_wake")
    _, quiet_home, quiet_store_root = _owner_store_layout(tmp_path, layout, "u_no_wake")

    with kept_files.writable_process_scope(True):
        wake_store = ConversationStore(wake_store_root)
        _seed_thread(wake_store, "th_wake")
        sig = wake_store.wakes.raise_signal(
            {"thread_id": "th_wake", "urgency": "normal", "reason": "subagent_done", "summary": "done"}
        )
        assert not (wake_store_root / "wake_queue" / "normal" / f"{sig.wake_signal_id}.json").exists()

        quiet_store = ConversationStore(quiet_store_root)
        _seed_thread(quiet_store, "th_quiet")
        # 初始化 runtime.db 但没有任何待处理唤醒
        RuntimeRepository(runtime_db_path(quiet_home))
        kept_files.close_connections()

    probe_code = """
import json, os, sqlite3, sys
from pathlib import Path
from agent_py_agent.agent.owner_wake_discovery import discover_wake_pending_owners
from agent_py_agent.agent.user_space import kept_files

owners_dir = Path(sys.argv[1])
wake_db = str(Path(sys.argv[2]).resolve())
quiet_db = str(Path(sys.argv[3]).resolve())
kept_files.declare_writable_process()

counts = {wake_db: 0, quiet_db: 0}
real_connect = sqlite3.connect

def counting_connect(database, *args, **kwargs):
    text = str(database)
    for target in (wake_db, quiet_db):
        if target in text:
            counts[target] += 1
    return real_connect(database, *args, **kwargs)

sqlite3.connect = counting_connect
found = discover_wake_pending_owners(owners_dir, limit=64)
found_ids = [item.owner_id for item in found]

open_targets = []
if os.path.isdir("/dev/fd"):
    for entry in os.listdir("/dev/fd"):
        try:
            target = os.readlink(f"/dev/fd/{entry}")
        except OSError:
            continue
        if wake_db in target or quiet_db in target:
            open_targets.append(target)

resident_repos = [k for k in kept_files._USER_REPOS if wake_db in k or quiet_db in k]
print(json.dumps({
    "found_ids": found_ids,
    "counts": counts,
    "open_targets": open_targets,
    "resident_repos": resident_repos,
}))
"""
    repo_root = Path(__file__).resolve().parents[2]
    env = dict(
        os.environ,
        PYTHONPATH=f"{repo_root}:{repo_root / 'agent_py_agent'}",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            probe_code,
            str(owners_dir),
            str(runtime_db_path(wake_home)),
            str(runtime_db_path(quiet_home)),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["found_ids"] == ["u_has_wake"], result
    assert result["counts"][str(runtime_db_path(wake_home).resolve())] == 1, result
    assert result["counts"][str(runtime_db_path(quiet_home).resolve())] <= 1, result
    assert result["open_targets"] == [], result
    assert result["resident_repos"] == [], result


@pytest.mark.parametrize("layout", ["local", "feishu"])
def test_corrupt_runtime_db_isolated_per_owner(
    tmp_path: Path, layout: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """一个用户的 runtime.db 损坏只记他自己的错，同页别的用户照常被发现。"""
    owners_dir, bad_home, bad_store_root = _owner_store_layout(tmp_path, layout, "a_corrupt")
    _, good_home, good_store_root = _owner_store_layout(tmp_path, layout, "b_healthy")

    with kept_files.writable_process_scope(True):
        bad_store = ConversationStore(bad_store_root)
        _seed_thread(bad_store, "th_bad")
        bad_store.wakes.raise_signal({"thread_id": "th_bad", "urgency": "normal", "reason": "r1"})

        good_store = ConversationStore(good_store_root)
        _seed_thread(good_store, "th_good")
        good_store.wakes.raise_signal({"thread_id": "th_good", "urgency": "normal", "reason": "r2"})
        kept_files.close_connections()

    bad_db = runtime_db_path(bad_home)
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{bad_db}{suffix}").unlink(missing_ok=True)
    bad_db.write_bytes(b"corrupted-not-a-sqlite-header" * 16)

    found = discover_wake_pending_owners(owners_dir, limit=64)
    found_ids = [item.owner_id for item in found]
    assert "b_healthy" in found_ids
    assert "a_corrupt" not in found_ids
    assert any("a_corrupt" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("layout", ["local", "feishu"])
def test_legacy_file_and_coexisting_db_both_counted_in_discovery_schedule_and_retirement(
    tmp_path: Path, layout: str,
) -> None:
    """没切换的老用户照旧认磁盘文件；库与磁盘两边都有时两边都算，签名、日程与退役判断均覆盖。"""
    owners_dir, legacy_home, legacy_store_root = _owner_store_layout(tmp_path, layout, "u_legacy")
    _, dual_home, dual_store_root = _owner_store_layout(tmp_path, layout, "u_dual")

    # 1) 未切换老用户：只有磁盘 wake_queue/normal/*.json，无 runtime.db
    legacy_wake_dir = legacy_store_root / "wake_queue" / "normal"
    legacy_wake_dir.mkdir(parents=True, exist_ok=True)
    legacy_sig = WakeSignal(
        wake_signal_id="wake_legacy_1",
        thread_id="th_legacy",
        observation_id="",
        urgency="normal",
        severity="",
        reason="legacy_event",
        source_agent_id="",
        parent_agent_id="",
        root_task_id="",
        summary="legacy",
        evidence_refs=(),
        created_at=time.time(),
    )
    (legacy_wake_dir / "wake_legacy_1.json").write_text(
        json.dumps(legacy_sig.to_dict()), encoding="utf-8",
    )
    assert not runtime_db_path(legacy_home).exists()

    # 2) 两边都有的用户：库里有一条处于退避期（未来才到点）的 normal 唤醒，同时磁盘上又出现一条立即可跑的 normal 唤醒
    with kept_files.writable_process_scope(True):
        dual_store = ConversationStore(dual_store_root)
        _seed_thread(dual_store, "th_dual")
        sig_before_fact = _owner_fact_signature(dual_home)
        sig_before_proof = _owner_proof_digest(dual_home)
        db_wake = dual_store.wakes.raise_signal(
            {"thread_id": "th_dual", "urgency": "normal", "reason": "db_event", "summary": "in_db"}
        )
        sig_after_fact = _owner_fact_signature(dual_home)
        sig_after_proof = _owner_proof_digest(dual_home)
        assert sig_after_fact != sig_before_fact
        assert sig_after_proof != sig_before_proof
        kept_files.close_connections()

    # 先验证仅库里有唤醒时：日程报告有待办，退役判定为 PRESENT
    owner_id = f"local/u_dual" if layout == "local" else "providers/feishu/users/u_dual"
    complete, has_signals, _due = owner_wake_schedule(dual_home, owner_id, dual_store_root)
    assert complete is True and has_signals is True
    assert owner_retirement_readiness(dual_home) == OwnerRetirementState.PRESENT

    # 给库里的唤醒挂上 3600 秒退避，此时仅看库它是未到点；再在磁盘放一条立即可处理的唤醒，验证两边都算
    attempts_dir = dual_store_root / "wake_queue" / "attempts"
    attempts_dir.mkdir(parents=True, exist_ok=True)
    future_due = time.time() + 3600.0
    (attempts_dir / f"{db_wake.wake_signal_id}.json").write_text(
        json.dumps(
            {
                "wake_signal_id": db_wake.wake_signal_id,
                "in_flight": False,
                "state": {
                    "failure_count": 1,
                    "next_attempt_at": future_due,
                    "environment_pause_reason": "",
                },
            }
        ),
        encoding="utf-8",
    )
    disk_wake_dir = dual_store_root / "wake_queue" / "normal"
    disk_wake_dir.mkdir(parents=True, exist_ok=True)
    disk_sig = replace_id_wake(legacy_sig, "wake_disk_2", "th_dual")
    (disk_wake_dir / "wake_disk_2.json").write_text(
        json.dumps(disk_sig.to_dict()), encoding="utf-8",
    )

    found = discover_wake_pending_owners(owners_dir, limit=64)
    found_ids = sorted(item.owner_id for item in found)
    assert found_ids == ["u_dual", "u_legacy"]

    complete2, has_signals2, _due2 = owner_wake_schedule(dual_home, owner_id, dual_store_root)
    assert complete2 is True and has_signals2 is True
    assert owner_retirement_readiness(dual_home) == OwnerRetirementState.PRESENT


def replace_id_wake(base: WakeSignal, wake_id: str, thread_id: str) -> WakeSignal:
    payload = base.to_dict()
    payload["wake_signal_id"] = wake_id
    payload["thread_id"] = thread_id
    return WakeSignal.from_dict(payload)


class _DummyPlannerLoop(_BackgroundOwnerPlannerMixin):
    def __init__(self) -> None:
        self._base_agent = SimpleNamespace(
            config=SimpleNamespace(background_idle_owner_max_backoff_seconds=30.0),
        )
        self._registry = None
        self._wake_event = None
        self._lane_retry = SimpleNamespace(snapshot=lambda _key: {})


@pytest.mark.parametrize("layout", ["local", "feishu"])
def test_gateway_loops_planner_signature_changes_when_wake_enters_db(
    tmp_path: Path, layout: str,
) -> None:
    """新唤醒进库后（同进程与跨进程），gateway_loops._owner_planner_signature 立即变化，热用户下一拍可见。"""
    _owners_dir, owner_home, store_root = _owner_store_layout(tmp_path, layout, "main" if layout == "local" else "u_hot")

    with kept_files.writable_process_scope(True):
        store = ConversationStore(store_root)
        _seed_thread(store, "th_hot")
        db_file = runtime_db_path(owner_home)
        RuntimeRepository(db_file)

        scheduler = SimpleNamespace(
            store=store,
            runtime=SimpleNamespace(
                agent=SimpleNamespace(
                    config=SimpleNamespace(),
                    subagents=None,
                    store=None,
                ),
            ),
            scheduler_service=None,
            collaboration_store=None,
        )
        loop = _DummyPlannerLoop()
        sig0 = loop._owner_planner_signature(scheduler)
        assert sig0 is not None
        # 模拟热用户已进入空闲退避
        loop._owner_plan_signatures = {"owner_k": sig0}
        loop._owner_idle_streaks = {"owner_k": 3}
        loop._owner_next_check_at = {"owner_k": time.monotonic() + 25.0}

        # 同进程新唤醒进库（磁盘 urgent/normal 目录根本不存在）
        store.wakes.raise_signal(
            {"thread_id": "th_hot", "urgency": "normal", "reason": "timer_due", "summary": "tick"}
        )
        assert not (store_root / "wake_queue" / "normal").exists()

        sig1 = loop._owner_planner_signature(scheduler)
        assert sig1 is not None and sig1 != sig0
        wait, _cap, new_sig, reset = loop._owner_plan_backoff_state("owner_k", scheduler, active=False)
        assert wait is False and reset is True and new_sig == sig1

        # 跨进程写入一条新唤醒进 runtime.db，即使本进程内计数器未动，签名也必须变化
        loop._owner_plan_signatures["owner_k"] = sig1
        loop._owner_idle_streaks["owner_k"] = 3
        loop._owner_next_check_at["owner_k"] = time.monotonic() + 25.0
        repo_root = Path(__file__).resolve().parents[2]
        writer_code = """
import sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import kept_files
kept_files.declare_writable_process()
s = ConversationStore(Path(sys.argv[1]))
s.wakes.raise_signal({"thread_id": "th_hot", "urgency": "urgent", "reason": "external_proc"})
kept_files.close_connections()
"""
        subprocess.run(
            [sys.executable, "-c", writer_code, str(store_root)],
            env=dict(os.environ, PYTHONPATH=f"{repo_root}:{repo_root / 'agent_py_agent'}"),
            check=True,
        )
        sig2 = loop._owner_planner_signature(scheduler)
        assert sig2 is not None and sig2 != sig1
        wait2, _cap2, _new_sig2, reset2 = loop._owner_plan_backoff_state("owner_k", scheduler, active=False)
        assert wait2 is False and reset2 is True
