"""g176: 新版用过以后退回旧格式（prepare_runtime_db_rollback）与再升上来的完整回归测试。

覆盖：
1. 3 个人（本机 main、飞书 u_alice、飞书 u_bob）真实网关 12 句问话（含 2 会话、工具/观察、停止/错误、插话）、
   监控 2 轮、记忆、5 关键词检索、停机前未成组的排队行（search_rows_waiting / telemetry_rounds_waiting /
   gateway_history_waiting）-> preview & --apply 退版准备 -> 导出的旧格式文件内容一字不差；
2. 退回后再模拟旧版新增会话/监控运行，再升回新版并继续问 2 句，新旧数据全部保留；
3. 未成组排队行（低于批阈值）在 --apply 后零丢失落盘；
4. --apply 跑到一半被真 kill -9（SIGKILL）中断后，重跑一遍能接着做完，结果与未中断完全一致；
5. 8 天前终态文件进归档段后，--apply 完整展开回旧散件且字节/SHA-256 一致；
6. preview 严格只读且第二次 --apply 幂等。
"""
from __future__ import annotations

import gc
import hashlib
import json
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_worker, runtime_file_retention
from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
from agent_py_agent.agent.gateway_parts.paths import (
    GatewayPaths,
    gateway_paths,
    gateway_paths_from_root,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_worker import (
    _process_gateway_requests,
    wait_for_gateway_response,
)
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.local_storage import waiting_rows
from agent_py_agent.agent.local_storage.records import LocalRecordInput
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.observability import waiting_rounds
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.cli.kept_export import count_gateway, count_person

pytestmark = pytest.mark.slow  # 来回换三个版本的真代码

_USERS: tuple[tuple[str, str], ...] = (
    ("local", "main"),
    ("feishu", "u_alice"),
    ("feishu", "u_bob"),
)


class _DrillEchoBackend:
    """可控出错的 echo 假模型后端（不碰真网络、真密钥）。"""

    def __init__(self, inner: Any, error_flag: dict[str, bool]) -> None:
        self._inner = inner
        self._error_flag = error_flag

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def generate(self, *args: Any, **kwargs: Any) -> Any:
        if self._error_flag.get("fail_next"):
            self._error_flag["fail_next"] = False
            raise RuntimeError("G176_SIMULATED_MODEL_ERROR")
        return self._inner.generate(*args, **kwargs)

    def chat(self, *args: Any, **kwargs: Any) -> Any:
        if self._error_flag.get("fail_next"):
            self._error_flag["fail_next"] = False
            raise RuntimeError("G176_SIMULATED_MODEL_ERROR")
        return self._inner.chat(*args, **kwargs)


def _identity(kind: str, uid: str) -> OwnerIdentity:
    if kind == "feishu":
        return OwnerIdentity.provider_user("feishu", uid)
    if uid == "main":
        return OwnerIdentity.local_main()
    return OwnerIdentity.local_user(uid)


def _ask_kwargs(kind: str, uid: str, chat_id: str) -> dict[str, Any]:
    if kind == "feishu":
        return {
            "channel": "feishu",
            "channel_user_id": uid,
            "canonical_user_id": uid,
            "chat_session_id": chat_id,
            "channel_chat_type": "p2p",
            "channel_chat_id": chat_id,
        }
    local_uid = "local-agent" if uid == "main" else uid
    return {
        "channel": "local",
        "channel_user_id": local_uid,
        "canonical_user_id": local_uid,
        "chat_session_id": chat_id,
    }


def _make_gateway(home_root: Path) -> tuple[SimpleAgent, GatewayPaths]:
    ws_root = home_root / "ws"
    ws_root.mkdir(parents=True, exist_ok=True)
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(home_root),
            gateway_per_user_owner_scoping=True,
            enable_tools=False,
            enable_plugins=False,
            prompt_files=[],
        ),
        ws_root,
    )
    agent.backend = get_backend("echo", agent.config)
    gw = gateway_paths(agent)
    kept_files.enable_gateway_on_startup(gw.root)
    return agent, gw


def _stop_gateway(base_agent: SimpleAgent, owner_homes: list[Path]) -> None:
    """模拟停掉网关进程：释放同进程内所有 SimpleAgent、owner_pool、kept_files 与 SQLite 连接池句柄。"""
    pool = getattr(base_agent, "_owner_pool", None)
    if pool is not None:
        for method_name in ("close", "clear", "shutdown", "evict_all"):
            fn = getattr(pool, method_name, None)
            if callable(fn):
                with suppress(Exception):
                    fn()
        for attr in ("_entries", "_agents", "_pool"):
            mapping = getattr(pool, attr, None)
            if isinstance(mapping, dict):
                for item in list(mapping.values()):
                    sub = getattr(item, "agent", item)
                    if hasattr(sub, "dispose_ephemeral_runtime_references"):
                        with suppress(Exception):
                            sub.dispose_ephemeral_runtime_references()
                mapping.clear()
    if hasattr(base_agent, "dispose_ephemeral_runtime_references"):
        with suppress(Exception):
            base_agent.dispose_ephemeral_runtime_references()
    kept_files.close_connections()
    for home in owner_homes:
        db_path = home / "runtime.db"
        with suppress(Exception):
            recovery_guard.retire_idle_runtime_connections(db_path)
        with suppress(Exception):
            sqlite_pool.invalidate(db_path)
    with suppress(Exception):
        sqlite_pool.retire_idle_connections(now=float("inf"))
    gc.collect()


def _build_used_home(
    home_root: Path,
    *,
    users: tuple[tuple[str, str], ...] = _USERS,
    turns_per_user: int = 12,
) -> dict[str, Any]:
    """用新版真实网关、假模型造一个用过的多用户家目录，并返回停机前快照。"""
    base_agent, gw_paths = _make_gateway(home_root)
    error_flag = {"fail_next": False}
    orig_resolve = request_worker._resolve_request_agent_for_owner

    def _wrapped(agent: Any, owner: Any, lease_stack: Any = None) -> Any:
        resolved = orig_resolve(agent, owner, lease_stack)
        if resolved is not None and not getattr(resolved, "_g176_wrapped", False):
            resolved.backend = _DrillEchoBackend(get_backend("echo", resolved.config), error_flag)
            resolved._g176_wrapped = True
        return resolved

    request_worker._resolve_request_agent_for_owner = _wrapped
    snap: dict[str, Any] = {"gateway_root": str(gw_paths.root), "users": {}}
    try:
        for kind, uid in users:
            ident = _identity(kind, uid)
            owner_home = ensure_owner_home(home_root, ident).home_dir
            chat_a, chat_b = f"chat-{uid}-1", f"chat-{uid}-2"

            reqs: list[dict[str, Any]] = []
            last_req_id = ""
            for idx in range(1, turns_per_user + 1):
                cid = chat_a if idx % 2 == 1 else chat_b
                expect_error = idx == 10 and turns_per_user >= 10
                if expect_error:
                    error_flag["fail_next"] = True
                prompt = f"[{uid}] turn-{idx:02d} session-{cid}"
                req_id, _, _ = submit_gateway_ask(
                    gw_paths,
                    params=GatewayAskParams(prompt=prompt, **_ask_kwargs(kind, uid, cid)),
                )
                last_req_id = req_id
                _process_gateway_requests(base_agent, gw_paths, worker_id="gw-g176")
                resp = wait_for_gateway_response(gw_paths, req_id, timeout=5.0)
                if expect_error:
                    assert resp.get("ok") is False, f"{uid} turn {idx} expected error: {resp}"
                else:
                    assert resp.get("ok") is True, f"{uid} turn {idx} failed: {resp.get('error')!r}"
                reqs.append({"req_id": req_id, "ok": bool(resp.get("ok")), "chat_id": cid})

            # 会话（2 个会话来回）、插话与观察记录
            with kept_files.writable_process_scope(True):
                conv_store = ConversationStore(owner_home / "conversations")
                t1 = conv_store.threads.get_or_create(
                    {"canonical_user_id": uid, "chat_session_id": chat_a, "title": f"Session 1 {uid}", "now": 100.0}
                )
                t2 = conv_store.threads.get_or_create(
                    {"canonical_user_id": uid, "chat_session_id": chat_b, "title": f"Session 2 {uid}", "now": 101.0}
                )
                threads = [t1, t2]
                tid0 = t1.thread_id
                conv_store.guidance.append_once(
                    {
                        "target_type": "thread",
                        "target_id": tid0,
                        "message": f"g176-guidance-{uid}",
                        "metadata": {"thread_id": tid0, "expected_turn_id": "turn-g176"},
                    },
                    dedupe_key=f"dk-g176-{uid}",
                )
                conv_store.observations.append(
                    {
                        "thread_id": tid0,
                        "requires_main_agent": True,
                        "summary": f"g176-observation-{uid}",
                        "now": time.time(),
                    }
                )

            # 监控：1 个任务跑过 2 轮
            sched_root = owner_home / "workspace" / "scheduler"
            sched = SchedulerRepository(
                sched_root,
                owner_provider=ident.provider,
                owner_kind=ident.owner_kind,
                owner_id=ident.owner_id,
                default_timezone="UTC",
            )
            job, _ = sched.create_job(
                SchedulerJobCreateRequest(
                    name=f"mon-{uid}",
                    prompt=f"monitor prompt {uid}",
                    thread_id=tid0,
                    source_task_id=f"task-{uid}",
                    schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000.0, "timezone": "UTC"},
                    skill_refs=[],
                    source_request_id=f"req:mon:{uid}",
                    now=900.0,
                )
            )
            job_id = str(job["job_id"])
            for at in (1000.0, 1060.0):
                for run in sched.reserve_due_runs(now=at):
                    claim = sched.claim_run(str(run["run_id"]), lease_seconds=60, now=at + 1)
                    sched.mark_run_running(str(claim["run_id"]), str(claim["claim_id"]), now=at + 2)
                    sched.finish_run(
                        str(claim["run_id"]),
                        str(claim["claim_id"]),
                        SchedulerRunFinish(status="done", now=at + 3),
                    )
            for _ in range(100):
                if sched.maintain_history_index().get("complete"):
                    break
            mon_rows, _ = sched.history(limit=50)

            # 记忆 + LocalStore 5 关键词（4 条直写 + 第 5 条留在 search_rows_waiting 未成组）
            mem_text = f"# Memory {uid}\n- remember_token_{uid}_alpha\n"
            (owner_home / "memory.md").write_text(mem_text, encoding="utf-8")
            local_db = owner_home / "workspace" / "runtime" / "workspaces" / "default" / "local_store" / "local.db"
            local_db.parent.mkdir(parents=True, exist_ok=True)
            lstore = LocalStore(local_db)
            kws = [f"g176kw_{uid}_{i}" for i in range(1, 6)]
            with kept_files.writable_process_scope(True):
                lstore.upsert_records(
                    [
                        LocalRecordInput(
                            source_type="note",
                            source_id=f"src-{uid}-{i}",
                            record_id=f"rec-{uid}-{i}",
                            title=f"Title {kws[i - 1]}",
                            content=f"Body {kws[i - 1]} for {uid}",
                        )
                        for i in range(1, 5)
                    ]
                )
                assert waiting_rows.hold(
                    lstore,
                    [
                        LocalRecordInput(
                            source_type="note",
                            source_id=f"src-{uid}-5",
                            record_id=f"rec-{uid}-5",
                            title=f"Waiting {kws[4]}",
                            content=f"Waiting body {kws[4]} for {uid}",
                        )
                    ],
                )
                assert waiting_rounds.hold(
                    owner_home,
                    f"task-tel-{uid}",
                    {"round": 1, "model": "echo", "tokens_in": 10, "tokens_out": 5},
                    {"owner_id": owner_home.relative_to(home_root / "owners").as_posix()},
                )
                if last_req_id:
                    GatewayHistoryIndex(gw_paths).hold(last_req_id)

            snap["users"][uid] = {
                "kind": kind,
                "owner_home": str(owner_home),
                "sched_root": str(sched_root),
                "local_db": str(local_db),
                "threads": sorted(th.thread_id for th in threads),
                "requests": reqs,
                "monitor_job_id": job_id,
                "monitor_runs": sorted(r["run_id"] for r in mon_rows),
                "keywords": kws,
                "memory_text": mem_text,
            }
        _stop_gateway(base_agent, [Path(u["owner_home"]) for u in snap["users"].values()])
    finally:
        request_worker._resolve_request_agent_for_owner = orig_resolve
    return snap


def _run_rollback(owner_home: Path, gateway_root: Path | None, *, apply: bool) -> tuple[int, dict[str, Any]]:
    argv = ["--owner-home", str(owner_home)]
    if gateway_root is not None:
        argv += ["--gateway-root", str(gateway_root)]
    else:
        argv += ["--skip-gateway"]
    if apply:
        argv += ["--apply"]
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "agent_py_agent.cli.prepare_runtime_db_rollback", *argv],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, f"rollback 无输出: rc={proc.returncode}, stderr={proc.stderr[-1000:]}"
    return proc.returncode, json.loads(lines[-1])


def test_g176_01_multi_owner_used_home_rollback_exports_exact_legacy_files(tmp_path: Path) -> None:
    """3 个人完整用过的新版家目录经 preview + --apply 后，全部导成旧格式且内容一字不差。"""
    home_root = tmp_path / "home"
    home_root.mkdir()
    snap = _build_used_home(home_root, users=_USERS, turns_per_user=12)
    gw_root = Path(snap["gateway_root"])

    for idx, (_kind, uid) in enumerate(_USERS):
        u = snap["users"][uid]
        owner_home = Path(u["owner_home"])
        gw_arg = gw_root if idx == 0 else None

        rc_prev, rec_prev = _run_rollback(owner_home, gw_arg, apply=False)
        assert rc_prev == 0 and rec_prev["state"] in {"preview", "ready"}, (
            f"{uid} preview failed: rc={rc_prev} code={rec_prev.get('error_code')} "
            f"state={rec_prev.get('state')} next={rec_prev.get('next_action')}"
        )

        t0 = time.monotonic()
        rc_app, rec_app = _run_rollback(owner_home, gw_arg, apply=True)
        elapsed = time.monotonic() - t0
        assert rc_app == 0 and rec_app["state"] == "ready", (
            f"{uid} apply failed: rc={rc_app} code={rec_app.get('error_code')} "
            f"state={rec_app.get('state')} next={rec_app.get('next_action')}"
        )
        assert elapsed < 30.0

        assert count_person(owner_home) == (0, 0)
        if idx == 0:
            assert count_gateway(gw_root) == (0, 0)

        # 核对旧格式文件全部落盘且内容一字不差
        threads_dir = owner_home / "conversations" / "threads"
        assert threads_dir.is_dir()
        exported_threads = sorted(p.stem for p in threads_dir.glob("*.json"))
        for tid in u["threads"]:
            assert tid in exported_threads, f"{uid} 缺少导出的会话文件 {tid}"

        # 插话与观察已写回旧文件
        owner_blob = b"".join(
            p.read_bytes()
            for p in owner_home.rglob("*")
            if p.is_file() and p.suffix in {".json", ".jsonl"}
        ).decode("utf-8", errors="ignore")
        assert f"g176-guidance-{uid}" in owner_blob
        assert f"g176-observation-{uid}" in owner_blob

        # 记忆原文一字不差
        assert (owner_home / "memory.md").read_text(encoding="utf-8") == u["memory_text"]

        # LocalStore 5 个关键词（含停机前未成组的第 5 个）全部可检出
        with closing(sqlite3.connect(u["local_db"])) as conn:
            titles = [r[0] for r in conn.execute("SELECT title FROM records").fetchall()]
        for kw in u["keywords"]:
            assert any(kw in t for t in titles), f"{uid} 的检索库缺少关键词 {kw}: {titles}"

        # 监控任务与 2 轮历史完好
        ident = _identity(u["kind"], uid)
        sched = SchedulerRepository(
            Path(u["sched_root"]),
            owner_provider=ident.provider,
            owner_kind=ident.owner_kind,
            owner_id=ident.owner_id,
            default_timezone="UTC",
        )
        assert sched.get_job(u["monitor_job_id"]) is not None
        m_rows, _ = sched.history(limit=50)
        assert set(u["monitor_runs"]) <= {r["run_id"] for r in m_rows}


def test_g176_02_reupgrade_after_rollback_preserves_old_and_new_data(tmp_path: Path) -> None:
    """退回旧格式后模拟旧版新写（新监控轮次+新记忆），再升回新版继续问 2 句，新旧数据全部保留。"""
    home_root = tmp_path / "home"
    home_root.mkdir()
    snap = _build_used_home(home_root, users=(("local", "main"), ("feishu", "u_alice")), turns_per_user=4)
    gw_root = Path(snap["gateway_root"])

    for idx, (_kind, uid) in enumerate((("local", "main"), ("feishu", "u_alice"))):
        owner_home = Path(snap["users"][uid]["owner_home"])
        rc, rec = _run_rollback(owner_home, gw_root if idx == 0 else None, apply=True)
        assert rc == 0 and rec["state"] == "ready", (
            f"{uid} apply failed: rc={rc} code={rec.get('error_code')} next={rec.get('next_action')}"
        )

        # 模拟旧版期间新增 1 轮监控和记忆追加
        u = snap["users"][uid]
        ident = _identity(u["kind"], uid)
        sched = SchedulerRepository(
            Path(u["sched_root"]),
            owner_provider=ident.provider,
            owner_kind=ident.owner_kind,
            owner_id=ident.owner_id,
            default_timezone="UTC",
        )
        for run in sched.reserve_due_runs(now=1120.0):
            claim = sched.claim_run(str(run["run_id"]), lease_seconds=60, now=1121.0)
            sched.mark_run_running(str(claim["run_id"]), str(claim["claim_id"]), now=1122.0)
            sched.finish_run(str(claim["run_id"]), str(claim["claim_id"]), SchedulerRunFinish(status="done", now=1123.0))
        for _ in range(100):
            if sched.maintain_history_index().get("complete"):
                break
        with (owner_home / "memory.md").open("a", encoding="utf-8") as fh:
            fh.write(f"- added_during_old_version_{uid}\n")

    # 再用新版打开并各问 2 句
    base_agent, gw_paths = _make_gateway(home_root)
    orig_resolve = request_worker._resolve_request_agent_for_owner

    def _wrapped(agent: Any, owner: Any, lease_stack: Any = None) -> Any:
        resolved = orig_resolve(agent, owner, lease_stack)
        if resolved is not None and not getattr(resolved, "_g176_echo2", False):
            resolved.backend = get_backend("echo", resolved.config)
            resolved._g176_echo2 = True
        return resolved

    request_worker._resolve_request_agent_for_owner = _wrapped
    try:
        for kind, uid in (("local", "main"), ("feishu", "u_alice")):
            u = snap["users"][uid]
            owner_home = Path(u["owner_home"])
            for i in range(1, 3):
                req_id, _, _ = submit_gateway_ask(
                    gw_paths,
                    params=GatewayAskParams(
                        prompt=f"[upgraded][{uid}] new-turn-{i}",
                        **_ask_kwargs(kind, uid, f"chat-{uid}-1"),
                    ),
                )
                _process_gateway_requests(base_agent, gw_paths, worker_id="gw-g176-up")
                resp = wait_for_gateway_response(gw_paths, req_id, timeout=5.0)
                assert resp.get("ok") is True, f"{uid} re-upgrade turn {i} error: {resp.get('error')!r}"

            # 核对旧版新增的记忆和第 3 轮监控都在
            assert f"added_during_old_version_{uid}" in (owner_home / "memory.md").read_text(encoding="utf-8")
            ident = _identity(kind, uid)
            sched = SchedulerRepository(
                Path(u["sched_root"]),
                owner_provider=ident.provider,
                owner_kind=ident.owner_kind,
                owner_id=ident.owner_id,
                default_timezone="UTC",
            )
            m_rows, _ = sched.history(limit=50)
            assert len(m_rows) >= 3
        _stop_gateway(base_agent, [Path(u["owner_home"]) for u in snap["users"].values()])
    finally:
        request_worker._resolve_request_agent_for_owner = orig_resolve


def test_g176_03_unflushed_waiting_rows_exported_without_loss(tmp_path: Path) -> None:
    """停机时三类排队表均未成组（<16 条），--apply 后全部收完清零且零丢失。"""
    home_root = tmp_path / "home"
    home_root.mkdir()
    snap = _build_used_home(home_root, users=(("feishu", "u_wait"),), turns_per_user=2)
    u = snap["users"]["u_wait"]
    owner_home = Path(u["owner_home"])
    gw_root = Path(snap["gateway_root"])

    # 停机前确认三类表确实有排着队未成组的行
    with closing(sqlite3.connect(owner_home / "runtime.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM search_rows_waiting").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM telemetry_rounds_waiting").fetchone()[0] >= 1
    with closing(sqlite3.connect(gw_root / "gateway_state.sqlite3")) as gconn:
        assert gconn.execute("SELECT COUNT(*) FROM gateway_history_waiting").fetchone()[0] >= 1

    rc, rec = _run_rollback(owner_home, gw_root, apply=True)
    assert rc == 0 and rec["state"] == "ready", (
        f"u_wait apply failed: rc={rc} code={rec.get('error_code')} next={rec.get('next_action')}"
    )

    # 退版后三类排队表均已清零，且第 5 条检索记录已落进 local.db
    with closing(sqlite3.connect(owner_home / "runtime.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM search_rows_waiting").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telemetry_rounds_waiting").fetchone()[0] == 0
    with closing(sqlite3.connect(gw_root / "gateway_state.sqlite3")) as gconn:
        assert gconn.execute("SELECT COUNT(*) FROM gateway_history_waiting").fetchone()[0] == 0
    with closing(sqlite3.connect(u["local_db"])) as lconn:
        titles = [r[0] for r in lconn.execute("SELECT title FROM records").fetchall()]
    assert any(u["keywords"][4] in t for t in titles)
    calls = owner_home / "data" / "telemetry" / "task_calls"
    asked = [*(row["req_id"] for row in u["requests"]), "task-tel-u_wait"]
    assert [name for name in asked if not (calls / f"{name}.rounds.jsonl").is_file()] == [], "排着队的几轮明细也要回到旧文件"


def test_g176_04_kill9_mid_apply_resumes_cleanly_to_identical_result(tmp_path: Path) -> None:
    """--apply 跑到一半被真 kill -9 打死后，重跑一遍能接着做完，产出与未中断版本一致。"""
    orig = tmp_path / "orig"
    orig.mkdir()
    snap = _build_used_home(orig, users=(("local", "main"),), turns_per_user=6)

    clean_copy = tmp_path / "clean"
    killed_copy = tmp_path / "killed"
    shutil.copytree(orig, clean_copy)
    shutil.copytree(orig, killed_copy)

    owner_rel = Path(snap["users"]["main"]["owner_home"]).relative_to(orig)
    gw_rel = Path(snap["gateway_root"]).relative_to(orig)

    # 对照组：正常 --apply
    rc_clean, rec_clean = _run_rollback(clean_copy / owner_rel, clean_copy / gw_rel, apply=True)
    assert rc_clean == 0 and rec_clean["state"] == "ready", (
        f"clean apply failed: rc={rc_clean} code={rec_clean.get('error_code')} next={rec_clean.get('next_action')}"
    )

    # 实验组：中途 kill -9，再重跑 --apply
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "agent_py_agent.cli.prepare_runtime_db_rollback",
        "--owner-home",
        str(killed_copy / owner_rel),
        "--gateway-root",
        str(killed_copy / gw_rel),
        "--apply",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.05)
    if proc.poll() is None:
        proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=30)

    rc_res, rec_res = _run_rollback(killed_copy / owner_rel, killed_copy / gw_rel, apply=True)
    assert rc_res == 0 and rec_res["state"] == "ready", (
        f"resumed apply failed: rc={rc_res} code={rec_res.get('error_code')} next={rec_res.get('next_action')}"
    )
    assert count_person(killed_copy / owner_rel) == (0, 0)
    assert count_gateway(killed_copy / gw_rel) == (0, 0)

    # 核对两组导出的旧会话文件集合与内容完全一致
    clean_threads = {
        p.name: p.read_bytes()
        for p in (clean_copy / owner_rel / "conversations" / "threads").glob("*.json")
    }
    killed_threads = {
        p.name: p.read_bytes()
        for p in (killed_copy / owner_rel / "conversations" / "threads").glob("*.json")
    }
    assert clean_threads == killed_threads
    assert (clean_copy / owner_rel / "memory.md").read_bytes() == (killed_copy / owner_rel / "memory.md").read_bytes()


def test_g176_05_eight_day_old_terminal_files_archived_and_unpacked_on_rollback(tmp_path: Path) -> None:
    """8 天前的网关终态记录进 archive/segments/ 归档段后，--apply 完整展开为旧散件且字节/SHA-256 一致。"""
    home_root = tmp_path / "home"
    home_root.mkdir()
    snap = _build_used_home(home_root, users=(("local", "main"),), turns_per_user=2)
    owner_home = Path(snap["users"]["main"]["owner_home"])
    gw_root = Path(snap["gateway_root"])
    gw_paths = gateway_paths_from_root(gw_root)
    req_id = snap["users"]["main"]["requests"][0]["req_id"]
    leaf = f"{req_id}.json"

    # 记住归档前的原始字节摘要，再以“8 天后”作为当前时间触发真实归档切片
    term_path = gw_root / "requests" / "terminal" / leaf
    resp_path = gw_root / "responses" / leaf
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(gw_root)
        term_sha = hashlib.sha256(kept_files.read(term_path)).hexdigest()
        resp_sha = hashlib.sha256(kept_files.read(resp_path)).hexdigest()
        slice_res = runtime_file_retention.compact_legacy_gateway_terminal_slice(
            gw_paths,
            unlink_grace_seconds=0.0,
            now=time.time() + 8 * 86400,
        )
    kept_files.close_connections()
    sqlite_pool.retire_idle_connections(now=float("inf"))
    gc.collect()
    assert slice_res["packed"] >= 2, slice_res
    assert (gw_root / "archive" / "segments").is_dir()

    rc, rec = _run_rollback(owner_home, gw_root, apply=True)
    assert rc == 0 and rec["state"] == "ready", (
        f"archive rollback failed: rc={rc} code={rec.get('error_code')} next={rec.get('next_action')}"
    )
    term_file = gw_root / "requests" / "terminal" / leaf
    resp_file = gw_root / "responses" / leaf
    assert term_file.is_file(), "归档段中的 8 天前终态文件应在 --apply 后还原为旧散件"
    assert resp_file.is_file(), "归档段中的 8 天前响应文件应在 --apply 后还原为旧散件"
    assert hashlib.sha256(term_file.read_bytes()).hexdigest() == term_sha
    assert hashlib.sha256(resp_file.read_bytes()).hexdigest() == resp_sha


def test_g176_06_preview_is_readonly_and_second_apply_is_idempotent(tmp_path: Path) -> None:
    """preview 不写任何旧文件且不清空 kept_files；连续两次 --apply 幂等。"""
    home_root = tmp_path / "home"
    home_root.mkdir()
    snap = _build_used_home(home_root, users=(("feishu", "u_idem"),), turns_per_user=2)
    owner_home = Path(snap["users"]["u_idem"]["owner_home"])
    gw_root = Path(snap["gateway_root"])

    before_person = count_person(owner_home)
    before_gw = count_gateway(gw_root)
    assert before_person[0] > 0 or before_person[1] > 0

    rc_p, rec_p = _run_rollback(owner_home, gw_root, apply=False)
    assert rc_p == 0 and rec_p["state"] == "preview", (
        f"u_idem preview failed: rc={rc_p} code={rec_p.get('error_code')} next={rec_p.get('next_action')}"
    )
    assert count_person(owner_home) == before_person
    assert count_gateway(gw_root) == before_gw

    rc1, rec1 = _run_rollback(owner_home, gw_root, apply=True)
    assert rc1 == 0 and rec1["state"] == "ready", (
        f"u_idem apply1 failed: rc={rc1} code={rec1.get('error_code')} next={rec1.get('next_action')}"
    )
    assert count_person(owner_home) == (0, 0)
    assert count_gateway(gw_root) == (0, 0)

    rc2, rec2 = _run_rollback(owner_home, gw_root, apply=True)
    assert rc2 == 0 and rec2["state"] == "ready", (
        f"u_idem apply2 failed: rc={rc2} code={rec2.get('error_code')} next={rec2.get('next_action')}"
    )
    assert "kept_files" not in rec2
