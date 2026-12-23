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


@pytest.mark.parametrize("layout", ["local", "feishu"])
def test_retention_cleans_expired_handled_and_dedupe_rows_in_db_and_preserves_referenced(
    tmp_path: Path, layout: str,
) -> None:
    """库里过保留期的 handled/dedupe 行会被清掉；还被未处理唤醒引用的记录、子代理与会话任务绝不删。"""
    from agent_py_agent.agent.common.home_paths import home_paths
    from agent_py_agent.agent.conversation.session_task_report import result_report_key
    from agent_py_agent.agent.conversation.session_task_retention import _task_keep_reason
    from agent_py_agent.agent.conversation.session_tasks import SessionTask
    from agent_py_agent.agent.conversation.store_ledger_retention import (
        HANDLED_WAKE_RETENTION_DAYS,
        maintain_conversation_ledgers_lane,
    )
    from agent_py_agent.agent.subagents.services.persistence.locator_hygiene import (
        _collect_active_wake_ids,
        _covered_active_wake_ids,
        _has_parent_wake,
    )
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        home_paths_with_owner,
        resolve_owner_home,
    )
    from agent_py_agent.agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
    )
    from agent_py_agent.tests.kept_helpers import kept_exists, put_kept

    base = tmp_path / "ret_home"
    identity = (
        OwnerIdentity.local_main()
        if layout == "local"
        else OwnerIdentity.provider_user("feishu", "u_ret_feishu")
    )
    home = home_paths_with_owner(home_paths(base), resolve_owner_home(base, identity))
    owner_home = Path(home.owner_home_dir)
    store_root = (
        owner_home / "conversations"
        if layout == "local"
        else Path(home.owner_workspace_dir) / "runtime" / "workspaces" / "ws_ret" / "conversations"
    )

    t0 = 1_720_000_000.0
    expired_at = t0 + 10.0
    now = t0 + (HANDLED_WAKE_RETENTION_DAYS + 3) * 86400.0

    with kept_files.writable_process_scope(True):
        store = ConversationStore(store_root)
        _seed_thread(store, "th_ret")
        _seed_thread(store, "th_sender")

        # 1) 过期的普通带去重键唤醒（retain_handled=False）+ 过期的 session_task 唤醒：两者都应从库里清掉
        sig_exp = store.wakes.raise_signal(
            {
                "thread_id": "th_ret",
                "urgency": "normal",
                "reason": "scheduled_job_due",
                "dedupe_key": "scheduler-run:exp_1",
                "retain_handled": False,
                "now": expired_at,
            }
        )
        store.wakes.mark_handled(sig_exp.wake_signal_id, now=expired_at)
        exp_handled_path = store.storage.wake_handled_dir / f"{sig_exp.wake_signal_id}.json"
        exp_dedupe_path = store.storage.wake_dedupe_path("th_ret", "scheduler-run:exp_1")
        # 调整库内 mtime_ns 与 handled_at 对齐过期时间
        put_kept(exp_handled_path, kept_files.read(exp_handled_path), mtime_ns=int(expired_at * 1e9))
        put_kept(exp_dedupe_path, kept_files.read(exp_dedupe_path), mtime_ns=int(expired_at * 1e9))

        sig_stask_exp = store.wakes.raise_signal(
            {
                "thread_id": "th_ret",
                "urgency": "urgent",
                "reason": "session_task",
                "metadata": {"session_task_id": "stask_done_1"},
                "dedupe_key": "stask:done_1",
                "retain_handled": False,
                "now": expired_at,
            }
        )
        store.wakes.mark_handled(sig_stask_exp.wake_signal_id, now=expired_at)
        stask_exp_handled = store.storage.wake_handled_dir / f"{sig_stask_exp.wake_signal_id}.json"
        stask_exp_dedupe = store.storage.wake_dedupe_path("th_ret", "stask:done_1")
        put_kept(stask_exp_handled, kept_files.read(stask_exp_handled), mtime_ns=int(expired_at * 1e9))
        put_kept(stask_exp_dedupe, kept_files.read(stask_exp_dedupe), mtime_ns=int(expired_at * 1e9))

        # 2) 未过期的 handled/dedupe：不能删
        young_at = now - 3600.0
        sig_young = store.wakes.raise_signal(
            {
                "thread_id": "th_ret",
                "urgency": "normal",
                "reason": "scheduled_job_due",
                "dedupe_key": "scheduler-run:young_1",
                "retain_handled": False,
                "now": young_at,
            }
        )
        store.wakes.mark_handled(sig_young.wake_signal_id, now=young_at)
        young_handled_path = store.storage.wake_handled_dir / f"{sig_young.wake_signal_id}.json"
        young_dedupe_path = store.storage.wake_dedupe_path("th_ret", "scheduler-run:young_1")

        # 3) 上一代 handled 已过期，但同一个 dedupe_key 发布了新一代且【尚未处理】（pending）：
        #    旧代 handled 可以删，但被当前未处理唤醒引用着的 dedupe 和新 pending 唤醒绝不能删！
        sig_old_gen = store.wakes.raise_signal(
            {
                "thread_id": "th_ret",
                "urgency": "normal",
                "reason": "goal_check",
                "dedupe_key": "goal:active_key",
                "retain_handled": False,
                "now": expired_at,
            }
        )
        store.wakes.mark_handled(sig_old_gen.wake_signal_id, now=expired_at)
        old_gen_handled = store.storage.wake_handled_dir / f"{sig_old_gen.wake_signal_id}.json"
        put_kept(old_gen_handled, kept_files.read(old_gen_handled), mtime_ns=int(expired_at * 1e9))
        sig_live_gen = store.wakes.raise_signal(
            {
                "thread_id": "th_ret",
                "urgency": "normal",
                "reason": "goal_check",
                "root_task_id": "run_live_child",
                "source_agent_id": "run_live_child",
                "dedupe_key": "goal:active_key",
                "retain_handled": False,
                "now": now - 10.0,
            }
        )
        active_dedupe_path = store.storage.wake_dedupe_path("th_ret", "goal:active_key")
        live_pending_path = store.storage.wake_signal_path(sig_live_gen)

        # 4) 子代理投影与 SessionTask 仍被未处理唤醒引用时必须受保护
        assert _has_parent_wake(owner_home, "run_live_child", {"task_id": "run_live_child"}) is True
        active_refs = _collect_active_wake_ids(owner_home)
        assert active_refs is not None and "run_live_child" in active_refs
        covered_refs = _covered_active_wake_ids(owner_home, lambda: False)
        assert covered_refs is not None and "run_live_child" in covered_refs

        dummy_task = SessionTask(
            task_id="stask_ref_check",
            target_thread_id="th_ret",
            sender_thread_id="th_sender",
            goal="do",
            status="done",
            conversation_request_id="req_1",
            metadata={"task_learning_wake_id": sig_live_gen.wake_signal_id},
        )
        rep_key = result_report_key(dummy_task)
        rep_wake = store.wakes.raise_signal(
            {
                "thread_id": "th_sender",
                "urgency": "normal",
                "reason": "session_task_result",
                "dedupe_key": rep_key,
                "retain_handled": True,
                "now": now - 5.0,
            }
        )
        # 学习唤醒仍未处理 -> learning_pending
        assert _task_keep_reason(store.storage, dummy_task) == "learning_pending"

        # 跑保留期清理通道直到一轮完成
        cursor: dict = {}
        for _ in range(64):
            req = StorageLaneRequest(
                "conversation_ledgers",
                home,
                now,
                cursor,
                StorageLaneBudget(32, None, None),
                False,
                False,
                None,
                None,
            )
            rep = maintain_conversation_ledgers_lane(req)
            cursor = rep["cursor"]
            if rep.get("complete"):
                break

        # 过期的 handled 与 dedupe 已从库里清掉
        assert not kept_exists(exp_handled_path)
        assert not kept_exists(exp_dedupe_path)
        assert not kept_exists(stask_exp_handled)
        assert not kept_exists(stask_exp_dedupe)
        # 旧代 handled 已删，但当前未处理新一代的 pending 与 dedupe 完好保留
        assert not kept_exists(old_gen_handled)
        assert kept_exists(live_pending_path)
        assert kept_exists(active_dedupe_path)
        assert store.wakes.pending_one(sig_live_gen.wake_signal_id) is not None
        # 未到期的 handled/dedupe 完好保留
        assert kept_exists(young_handled_path)
        assert kept_exists(young_dedupe_path)

        # 学习唤醒结清但回报唤醒仍未结清 -> report_pending；两者都结清 -> 可清理 ("")
        store.wakes.mark_handled(sig_live_gen.wake_signal_id, now=now)
        assert _task_keep_reason(store.storage, dummy_task) == "report_pending"
        store.wakes.mark_handled(rep_wake.wake_signal_id, now=now)
        assert _task_keep_reason(store.storage, dummy_task) == ""


@pytest.mark.parametrize("layout", ["local", "feishu"])
def test_poison_pill_quarantine_and_replay_from_db_consumes_at_most_once(
    tmp_path: Path, layout: str,
) -> None:
    """信号在库里时：毒丸被隔离后从库里移除不再被消费，重放回库后只消费一次。"""
    from agent_py_agent.agent.conversation.store_wake_attempts import (
        WAKE_REPLAY_NOT_FOUND,
        WakeAttemptStart,
    )
    from agent_py_agent.agent.conversation.wake_poison import (
        WAKE_POISON_SAME_CAUSE_LIMIT_COUNT,
        WAKE_STATUS_FAILED_PERMANENTLY,
        WAKE_VERDICT_FAILURE,
        WakeAttemptVerdict,
    )
    from agent_py_agent.tests.kept_helpers import kept_exists

    _owners_dir, _owner_home, store_root = _owner_store_layout(tmp_path, layout, "u_poison")
    verdict = WakeAttemptVerdict(WAKE_VERDICT_FAILURE, "error:SYNTHETIC_POISON_CAUSE")

    with kept_files.writable_process_scope(True):
        store = ConversationStore(store_root)
        _seed_thread(store, "th_poison")
        signal = store.wakes.raise_signal(
            {
                "thread_id": "th_poison",
                "urgency": "normal",
                "reason": "session_task",
                "metadata": {"session_task_id": "stask_poison_1"},
                "dedupe_key": "stask:poison_1",
                "now": 100.0,
            }
        )
        pending_path = store.storage.wake_signal_path(signal)
        assert kept_exists(pending_path)
        assert not pending_path.exists()

        outcome = None
        for idx in range(WAKE_POISON_SAME_CAUSE_LIMIT_COUNT):
            store.wakes.attempts.begin(signal, WakeAttemptStart(f"claim_{idx}"), now=200.0 + idx)
            outcome = store.wakes.attempts.record(
                signal, verdict, now=200.5 + idx, error=RuntimeError("boom"),
            )
        assert outcome is not None and outcome.decision is not None

        rev_before_q = store.wakes.planning_revision()
        q_res = store.wakes.attempts.quarantine(signal.wake_signal_id, outcome.decision, now=300.0)
        assert q_res.settled is not None and q_res.settled.status == WAKE_STATUS_FAILED_PERMANENTLY
        assert q_res.source_unreadable is False
        # 原件必须已从库里删掉，不再出现在 pending 中，也不能被消费
        assert not kept_exists(pending_path)
        assert store.wakes.pending_one(signal.wake_signal_id) is None
        assert store.wakes.pending(limit=0) == []
        assert store.wakes.mark_handled(signal.wake_signal_id, now=301.0) is None
        assert store.wakes.planning_revision() != rev_before_q

        # 人工重放：原信号写回库内 pending，且只消费一次
        rev_before_r = store.wakes.planning_revision()
        r_res = store.wakes.attempts.replay(signal.wake_signal_id, now=400.0)
        assert r_res.ok is True and r_res.signal is not None
        assert kept_exists(pending_path)
        assert not pending_path.exists()
        assert store.wakes.planning_revision() != rev_before_r
        assert [w.wake_signal_id for w in store.wakes.pending(limit=0)] == [signal.wake_signal_id]

        # 第一次消费成功，第二次消费为空，再次重放为 NOT_FOUND
        handled_once = store.wakes.mark_handled(signal.wake_signal_id, now=405.0)
        assert handled_once is not None and handled_once.status == "handled"
        assert not kept_exists(pending_path)
        assert store.wakes.pending(limit=0) == []
        assert store.wakes.mark_handled(signal.wake_signal_id, now=406.0) is None
        r_again = store.wakes.attempts.replay(signal.wake_signal_id, now=410.0)
        assert r_again.ok is False and r_again.error_code == WAKE_REPLAY_NOT_FOUND

