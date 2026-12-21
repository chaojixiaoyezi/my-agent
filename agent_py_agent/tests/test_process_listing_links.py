"""覆盖 local/main 与 Feishu owner 下符号链接、硬链接和重命名重建时的全调用方等价性与拒绝语义。"""
from __future__ import annotations

import json
import os
import stat
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import core as core_module
from agent_py_agent.agent.agent_core.runtime import guidance as guidance_module
from agent_py_agent.agent.agent_core.tool_loop import response_decision
from agent_py_agent.agent.conversation import background_process_view as view_module
from agent_py_agent.agent.conversation import process_events, task_follow_up
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import background_resource_report
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.tooling import process_session_store as storage
from agent_py_agent.agent.tooling.process_registry import ProcessSessionAuthorityError
from agent_py_agent.agent.tooling.process_session_records import (
    PROCESS_TERMINAL_STATUSES,
    validate_process_record,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_process_session_store import _running

pytestmark = pytest.mark.skipif(
    not hasattr(os, "symlink") or not hasattr(os, "link"),
    reason="requires POSIX symlink and hard-link support",
)


def _is_pending(record: dict[str, object]) -> bool:
    target = record.get("completion_target")
    return isinstance(target, dict) and bool(target) and not str(record.get("completion_notice_id") or "").strip()


def _full_dir_scan(root: Path) -> tuple[list[dict[str, object]], set[str]]:
    """独立全量目录扫描基线：强制普通单链接文件与文件名身份核验。"""
    records: list[dict[str, object]] = []
    refused: set[str] = set()
    with os.scandir(root) as entries:
        names = sorted(e.name for e in entries if e.name.startswith("bg-") and e.name.endswith(".json"))
    for name in names:
        sid = name[:-5]
        path = root / name
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ValueError("not regular single-link file")
            payload = json.loads(path.read_bytes().decode("utf-8"))
            record = validate_process_record(payload)
            if record["session_id"] != sid:
                raise ValueError("filename and session_id differ")
            records.append(record)
        except Exception:  # noqa: BLE001
            refused.add(sid)
    return records, refused


def _error_session_ids(errors: list[dict[str, object]]) -> set[str]:
    ids: set[str] = set()
    for err in errors:
        path = err.get("path")
        if isinstance(path, str) and Path(path).name.startswith("bg-") and Path(path).name.endswith(".json"):
            ids.add(Path(path).name[:-5])
        sid = err.get("session_id")
        if isinstance(sid, str) and sid:
            ids.add(sid)
    return ids


def _age_tree(root: Path, seconds: float = 10.0) -> None:
    old = time.time() - seconds
    for entry in os.scandir(root):
        if entry.name.startswith("bg-") and entry.name.endswith(".json"):
            os.utime(entry.path, (old, old))
    os.utime(root, (old, old))


def _make_record(home: Path, owner_id: str, sid: str, *, thread_id: str, **fields) -> dict[str, object]:
    record = _running(sid, **fields)
    record["execution_scope"]["owner_home"] = str(home)
    if record["execution_scope"].get("thread_id"):
        record["execution_scope"]["thread_id"] = thread_id
    record["access_scope"].update(owner_home=str(home), owner_id=owner_id, conversation_id=thread_id)
    return record


def _build_env(tmp_path: Path, owner_kind: str, monkeypatch: pytest.MonkeyPatch, *, include_pending: bool = True):
    identity = (
        OwnerIdentity.local_main()
        if owner_kind == "local"
        else OwnerIdentity.provider_user("feishu", "ou_links_fixture")
    )
    owner = resolve_owner_home(tmp_path, identity)
    home = owner.home_dir
    home.mkdir(parents=True, exist_ok=True)
    conv_store = ConversationStore(home / "conversations")
    thread = conv_store.threads.create(workspace_root=str(home), owner_id=owner.owner_id, owner_home=str(home))
    thread_id = thread.thread_id
    store = storage.ProcessSessionStore(storage.process_session_store_root(home, home))

    monkeypatch.setattr(process_events, "_managed_instance_still_live", lambda *_: True)
    monkeypatch.setattr(view_module, "_managed_instance_still_live", lambda *_: True)
    monkeypatch.setattr(process_events, "_completion_prune_due", lambda *_: False)
    view_module._clear_background_process_view_cache()

    def target_for(task_id: str, run_id: str) -> dict[str, str]:
        return {
            "store_root": str(conv_store.storage.root),
            "thread_id": thread_id,
            "task_id": task_id,
            "run_id": run_id,
        }

    def put(sid: str, **fields) -> dict[str, object]:
        return store.write(_make_record(home, owner.owner_id, sid, thread_id=thread_id, **fields))

    done = dict(status="exited", finished_at=4.0, exit_code=0)
    if include_pending:
        put(
            "bg-first",
            command="original-run",
            execution_scope={
                "owner_home": str(home),
                "thread_id": thread_id,
                "root_task_id": "one",
                "run_id": "run-a",
                "attempt_id": "attempt-a",
            },
            completion_target=target_for("one", "run-a"),
        )
        put(
            "bg-done",
            command="original-done",
            execution_scope={
                "owner_home": str(home),
                "thread_id": thread_id,
                "root_task_id": "two",
                "run_id": "run-b",
                "attempt_id": "attempt-b",
            },
            completion_target=target_for("two", "run-b"),
            **done,
        )
        put("bg-quiet", completion_target=target_for("one", "run-a"), completion_notice_id="delivered", **done)
    put("bg-plain", command="plain-done", **done)

    captured_scope: list[dict[str, object]] = []
    subagents = object.__new__(SubAgentManager)
    subagents.runtime_db = None

    def stop_freeze_selection_scope(**kwargs):
        captured_scope.append(kwargs)
        return nullcontext()

    agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=home),
        effective_workspace_root=home,
        conversation_store=conv_store,
        config=SimpleNamespace(background_process_notifications=True),
        subagents=subagents,
        stop_freeze_selection_scope=stop_freeze_selection_scope,
    )

    def make_params(task_id: str, run_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            context_scope="conversation",
            task_id=task_id,
            run_id=run_id,
            task_attributes={"conversation_thread_id": thread_id, "conversation_task_id": task_id},
        )

    return SimpleNamespace(
        owner=owner,
        home=home,
        thread_id=thread_id,
        store=store,
        conv_store=conv_store,
        agent=agent,
        captured_scope=captured_scope,
        put=put,
        target_for=target_for,
        make_params=make_params,
    )


def _assert_all_callers_match_full_scan(
    env,
    *,
    tasks: tuple[str, ...] = ("one", "two", "three"),
    check_reconcile_task: str | None = None,
) -> None:
    """断言 BRIEF_procscan.md "Why" 全部 7 类调用方与全量目录扫描严格一致。"""
    valid_records, refused_ids = _full_dir_scan(env.store.root)
    store_root_str = str(env.conv_store.storage.root)
    valid_pending = [r for r in valid_records if _is_pending(r)]
    valid_active = [r for r in valid_records if r["status"] not in PROCESS_TERMINAL_STATUSES]

    # 1. 待通知底层报告（guidance / response_decision / task_follow_up / owner_wake_discovery 共用）
    report = env.store.list_pending_completion_records_report()
    assert report.records == valid_pending
    assert not ({r["session_id"] for r in report.records} & refused_ids)
    assert bool(report.load_errors) == bool(refused_ids)
    assert refused_ids <= _error_session_ids(report.load_errors)

    # 2 & 3. turn closeout (response_decision:1479) 与 task follow-up (task_follow_up:205)
    for task_id in tasks:
        task_report = env.store.list_pending_completion_records_report(task_id=task_id)
        expected_task_pending = [
            r for r in valid_pending if str(r["completion_target"].get("task_id") or "").strip() == task_id
        ]
        unscoped_refused_ids = {
            sid
            for sid in refused_ids
            if not process_events._record_owned_elsewhere(
                {"path": str(env.store.root / f"{sid}.json")}, task_id, store_root_str
            )
        }
        assert task_report.records == expected_task_pending
        assert not ({r["session_id"] for r in task_report.records} & refused_ids)
        assert unscoped_refused_ids <= _error_session_ids(task_report.load_errors)

        params = env.make_params(task_id, f"run-{task_id}")
        has_valid_closeout = any(
            not r.get("stop_requested")
            and r.get("status") != "unknown"
            and r["completion_target"].get("store_root") == store_root_str
            and r["completion_target"].get("thread_id") == env.thread_id
            and r["completion_target"].get("task_id") == task_id
            for r in valid_pending
        )
        unscoped_refused = bool(unscoped_refused_ids)
        expected_closeout = has_valid_closeout or unscoped_refused
        assert response_decision._task_progress_has_process_wake(env.agent, params, task_id) is expected_closeout

        has_valid_followup = any(
            r.get("activation_scope") is None
            and r.get("status") != "unknown"
            and r["completion_target"].get("store_root") == store_root_str
            and r["completion_target"].get("task_id") == task_id
            for r in valid_pending
        )
        if has_valid_followup:
            assert task_follow_up._has_pending_process(env.agent, task_id) is True
        elif unscoped_refused:
            with pytest.raises(ProcessSessionAuthorityError):
                task_follow_up._has_pending_process(env.agent, task_id)
        else:
            assert task_follow_up._has_pending_process(env.agent, task_id) is False

    # 4. owner wake sweeps (owner_wake_discovery:1610 -> owner_has_pending_process_completions)
    expected_owner_wake = (
        any(r.get("activation_scope") is None and r.get("status") != "unknown" for r in valid_pending)
        or bool(refused_ids)
    )
    assert process_events.owner_has_pending_process_completions(env.home) is expected_owner_wake

    # 5. subagent lineage checks (core.py:1069 -> _prepare_stop_selection_scope)
    env.captured_scope.clear()
    with core_module._prepare_stop_selection_scope(env.agent, identities=("run-root",)):
        pass
    if refused_ids:
        assert not env.captured_scope
    else:
        assert len(env.captured_scope) == 1
        expected_runs = {
            str(r["execution_scope"]["run_id"]).strip()
            for r in valid_active
            if r.get("activation_scope") is None and str(r["execution_scope"].get("run_id") or "").strip()
        }
        assert expected_runs <= set(env.captured_scope[0]["extra_run_ids"])
        # 确保被替换掉的旧 run_id 不再残留
        if "run-a" not in expected_runs:
            assert "run-a" not in set(env.captured_scope[0]["extra_run_ids"])

    # 6. stop convergence & shutdown (background_resource_report.py:317)
    running, stop_errors = background_resource_report.list_running_background_processes(env.store.root)
    assert [row["session_id"] for row in running] == [r["session_id"] for r in valid_active]
    assert [row["run_id"] for row in running] == [r["execution_scope"]["run_id"] for r in valid_active]
    assert not ({row["session_id"] for row in running} & refused_ids)
    assert bool(stop_errors) == bool(refused_ids)
    assert refused_ids <= _error_session_ids(stop_errors)

    # 7. control & compact checks (background_process_view.py:138)
    expected_view_ids = [
        r["session_id"]
        for r in valid_records
        if (r["status"] not in PROCESS_TERMINAL_STATUSES)
        or (r["status"] == "exited" and _is_pending(r) and not r.get("stop_requested"))
    ]
    expected_view_cmds = {r["session_id"]: r["command"] for r in valid_records}
    for kwargs in (
        {"active_only": True, "expected_owner_id": env.owner.owner_id},
        {"thread_id": env.thread_id, "active_only": True},
    ):
        projected = view_module.list_background_processes(env.home, **kwargs)
        assert [item["session_id"] for item in projected["items"]] == expected_view_ids
        assert {item["session_id"]: item["command"] for item in projected["items"]} == {
            sid: expected_view_cmds[sid] for sid in expected_view_ids
        }
        assert not ({item["session_id"] for item in projected["items"]} & refused_ids)
        assert projected["projection_ok"] is (not refused_ids)
        if refused_ids:
            assert refused_ids <= {err["session_id"] for err in projected["errors"]}

    # 8. safe-point (guidance.py:1016 -> process_events.reconcile_process_completions)
    if check_reconcile_task is not None:
        events = guidance_module._pending_task_events(
            env.agent, env.make_params(check_reconcile_task, f"run-{check_reconcile_task}")
        )
        expected_notified = [
            r
            for r in valid_pending
            if r["status"] == "exited"
            and not r.get("stop_requested")
            and r["completion_target"].get("task_id") == check_reconcile_task
        ]
        assert [e.metadata["process_completion"]["session_id"] for e in events] == [
            r["session_id"] for r in expected_notified
        ]
        assert [e.metadata["process_completion"]["exit_code"] for e in events] == [
            r["exit_code"] for r in expected_notified
        ]
        assert not ({e.metadata["process_completion"]["session_id"] for e in events} & refused_ids)


def _warm_all_caches(env) -> None:
    env.store.list_records()
    env.store.list_pending_completion_records_report()
    view_module.list_background_processes(env.home, active_only=True, expected_owner_id=env.owner.owner_id)
    view_module.list_background_processes(env.home, thread_id=env.thread_id, active_only=True)


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
@pytest.mark.parametrize("subject", ["pending", "settled"])
def test_symlink_replacement_matches_full_scan(tmp_path, monkeypatch, owner_kind, subject):
    env = _build_env(tmp_path, owner_kind, monkeypatch, include_pending=(subject == "pending"))
    _age_tree(env.store.root)
    _warm_all_caches(env)

    sid = "bg-first" if subject == "pending" else "bg-plain"
    target_path = env.store.record_path(sid)
    outside = tmp_path / f"outside-{sid}.json"
    outside.write_bytes(target_path.read_bytes())
    target_path.unlink()
    target_path.symlink_to(outside)

    _assert_all_callers_match_full_scan(env, check_reconcile_task="one" if subject == "pending" else "two")


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_symlink_reusing_settled_inode_matches_full_scan(tmp_path, monkeypatch, owner_kind):
    """复现 Linux ext4/tmpfs unlink 后立即 symlink 复用同一 st_ino 时，待通知免核路径不得跳过符号链接拒绝。"""
    env = _build_env(tmp_path, owner_kind, monkeypatch, include_pending=False)
    _age_tree(env.store.root)
    _warm_all_caches(env)

    target_path = env.store.record_path("bg-plain")
    outside = tmp_path / "outside-bg-plain.json"
    outside.write_bytes(target_path.read_bytes())
    target_path.unlink()
    target_path.symlink_to(outside)
    symlink_ino = target_path.lstat().st_ino

    with os.scandir(env.store.root) as entries:
        symlink_entry = next(entry for entry in entries if entry.name == "bg-plain.json")
        assert storage._listed_inode(symlink_entry) is None

    # 模拟 Linux 文件系统将刚释放的已结清普通文件 inode 原号分配给新建符号链接。
    files = storage._process_record_files(env.store.root)
    old_sig, old_val = files.entries["bg-plain.json"]
    reused_sig = (old_sig[0], symlink_ino, *old_sig[2:])
    storage._store_process_record_files(
        env.store.root,
        storage._ProcessRecordFiles({**files.entries, "bg-plain.json": (reused_sig, old_val)}, files.validated_at, files.pending),
    )

    _assert_all_callers_match_full_scan(env, check_reconcile_task="two")
    report = env.store.list_pending_completion_records_report()
    assert any("not a regular single-link file" in str(err.get("message") or "") for err in report.load_errors)


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
@pytest.mark.parametrize("subject", ["pending", "settled"])
def test_second_hard_link_matches_full_scan(tmp_path, monkeypatch, owner_kind, subject):
    now = [time.time()]
    monkeypatch.setattr(storage, "time", SimpleNamespace(**{**vars(time), "time": lambda: now[0]}))
    env = _build_env(tmp_path, owner_kind, monkeypatch, include_pending=(subject == "pending"))
    # 保持 root 处于刚写入的当前 SQLite 代次，同时预热文件缓存与视图缓存。
    _warm_all_caches(env)

    sid = "bg-done" if subject == "pending" else "bg-plain"
    target_path = env.store.record_path(sid)
    alias = tmp_path / f"hardlink-{sid}.json"
    os.link(target_path, alias)

    if subject == "settled":
        # 非待通知文件外部硬链接不改变目录代次：索引期内待通知记录立即与全扫一致，
        # 越过 60 秒全量复核上限后所有调用方（含 load_errors 与 owner wake）完全对齐全扫。
        valid_records, refused_ids = _full_dir_scan(env.store.root)
        valid_pending = [r for r in valid_records if _is_pending(r)]
        assert refused_ids == {"bg-plain"}
        assert storage._process_record_files(env.store.root).fresh(now[0])

        immediate = env.store.list_pending_completion_records_report()
        assert immediate.records == valid_pending
        assert not ({r["session_id"] for r in immediate.records} & refused_ids)
        for task_id in ("one", "two", "three"):
            task_report = env.store.list_pending_completion_records_report(task_id=task_id)
            assert task_report.records == []
            assert response_decision._task_progress_has_process_wake(
                env.agent, env.make_params(task_id, f"run-{task_id}"), task_id
            ) is False
            assert task_follow_up._has_pending_process(env.agent, task_id) is False
        assert guidance_module._pending_task_events(env.agent, env.make_params("two", "run-two")) == []
        assert storage._process_record_files(env.store.root).fresh(now[0])

        now[0] += storage._PROCESS_RECORDS_PROJECTION_FULL_READ_INTERVAL_SECONDS
        assert not storage._process_record_files(env.store.root).fresh(now[0])

    _assert_all_callers_match_full_scan(env, check_reconcile_task="two")


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_rename_and_recreate_matches_full_scan(tmp_path, monkeypatch, owner_kind):
    env = _build_env(tmp_path, owner_kind, monkeypatch, include_pending=True)
    _age_tree(env.store.root)
    _warm_all_caches(env)

    # 场景 A：原记录改名移出，在原文件名下新建内容不同的新记录。
    first_path = env.store.record_path("bg-first")
    first_path.rename(first_path.with_suffix(".saved"))
    new_first = _make_record(
        env.home,
        env.owner.owner_id,
        "bg-first",
        thread_id=env.thread_id,
        command="replacement-run",
        execution_scope={
            "owner_home": str(env.home),
            "thread_id": env.thread_id,
            "root_task_id": "three",
            "run_id": "run-replaced",
            "attempt_id": "attempt-replaced",
        },
        completion_target=env.target_for("three", "run-replaced"),
    )
    first_path.write_text(json.dumps(new_first), encoding="utf-8")

    done_path = env.store.record_path("bg-done")
    done_path.rename(done_path.with_suffix(".saved"))
    new_done = _make_record(
        env.home,
        env.owner.owner_id,
        "bg-done",
        thread_id=env.thread_id,
        command="replacement-done",
        status="exited",
        finished_at=8.0,
        exit_code=7,
        execution_scope={
            "owner_home": str(env.home),
            "thread_id": env.thread_id,
            "root_task_id": "two",
            "run_id": "run-b-new",
            "attempt_id": "attempt-b-new",
        },
        completion_target=env.target_for("two", "run-b-new"),
    )
    done_path.write_text(json.dumps(new_done), encoding="utf-8")

    _assert_all_callers_match_full_scan(env, check_reconcile_task="two")

    # 场景 B：原记录改名为另一条 bg-*.json（文件名与 session_id 不一致，必须拒绝）并在原名新建记录。
    plain_path = env.store.record_path("bg-plain")
    plain_path.rename(env.store.root / "bg-mismatched.json")
    new_plain = _make_record(
        env.home,
        env.owner.owner_id,
        "bg-plain",
        thread_id=env.thread_id,
        command="plain-recreated",
        status="exited",
        finished_at=9.0,
        exit_code=0,
    )
    plain_path.write_text(json.dumps(new_plain), encoding="utf-8")

    _assert_all_callers_match_full_scan(env, check_reconcile_task="one")
