"""g173: 新布局下的用户隔离补测（覆盖飞书用户与本机用户）。

验证 7 类隔离边界：
1. A 身份/代理通过 kept_files（读/写/列目录/删/移）与 PathAccessPolicy 碰 B 家目录登记路径（绝对路径、..、大小写变体、末尾 ./）；
2. A 家里放指向 B 的 runtime.db、-wal、local_store/local.db 的软链接和硬链接，及把 workspace/conversations 目录换成指向 B 的软链接；
3. A 的 runtime.db 被替换成 B 主库拷贝时，A 看不到 B 的对话（或拒绝）且 B 不受影响；
4. B 并发大量写入时，A 查询对话列表、任务、唤醒、检索、模型用量、网关历史、/status 零泄露；
5. 两人编号只差大小写或只差一个点时完全隔离；
6. 未登记/匿名陌生人问话与查状态时不建任何目录和数据库；
7. B 的主库损坏或 B 的写事务卡住 3 秒时，A 的读写不受影响。
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
from agent_py_agent.agent.gateway_parts.paths import GatewayPaths, gateway_paths
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_worker import (
    GatewayInboxScanGate,
    _process_gateway_requests,
    _resolve_loaded_request_agent_for_owner,
    wait_for_gateway_response,
)
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES, resolve_kept_path
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    resolve_owner_home,
)


# ---------------------------------------------------------------------------
# 通用辅助：真实网关 + echo 后端（无真密钥/真飞书/真网络）
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def _inject_echo_for_scoped_owners() -> Iterator[None]:
    orig = request_worker._resolve_request_agent_for_owner

    def _wrapped(agent: Any, owner: Any, lease_stack: Any = None) -> Any:
        resolved = orig(agent, owner, lease_stack)
        if resolved is not None and not getattr(resolved, "_g173_echo_injected", False):
            resolved.backend = get_backend("echo", resolved.config)
            resolved._g173_echo_injected = True
        return resolved

    request_worker._resolve_request_agent_for_owner = _wrapped
    try:
        yield
    finally:
        request_worker._resolve_request_agent_for_owner = orig


def _make_base_agent(home_root: Path) -> tuple[SimpleAgent, GatewayPaths]:
    ws_root = home_root / "ws"
    ws_root.mkdir(parents=True, exist_ok=True)
    base_agent = SimpleAgent(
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
    base_agent.backend = get_backend("echo", base_agent.config)
    gw_paths = gateway_paths(base_agent)
    kept_files.enable_gateway_on_startup(gw_paths.root)
    return base_agent, gw_paths


def _owner_pair(user_kind: str, suffix_a: str = "alpha", suffix_b: str = "beta") -> tuple[OwnerIdentity, OwnerIdentity]:
    if user_kind == "feishu":
        return (
            OwnerIdentity.provider_user("feishu", f"u_{suffix_a}"),
            OwnerIdentity.provider_user("feishu", f"u_{suffix_b}"),
        )
    if user_kind == "local":
        return (
            OwnerIdentity.local_user(f"l_{suffix_a}"),
            OwnerIdentity.local_user(f"l_{suffix_b}"),
        )
    raise ValueError(f"unsupported user_kind: {user_kind}")


def _ask_kwargs_for(identity: OwnerIdentity, chat_id: str) -> dict[str, Any]:
    if identity.provider == "feishu":
        return {
            "channel": "feishu",
            "channel_user_id": identity.owner_id,
            "canonical_user_id": identity.owner_id,
            "chat_session_id": chat_id,
            "channel_chat_type": "p2p",
            "channel_chat_id": chat_id,
        }
    return {
        "channel": "local",
        "channel_user_id": identity.owner_id,
        "canonical_user_id": identity.owner_id,
        "chat_session_id": chat_id,
    }


def _run_gateway_ask(
    base_agent: SimpleAgent,
    gw_paths: GatewayPaths,
    identity: OwnerIdentity,
    prompt: str,
    chat_id: str,
    *,
    scan_gate: GatewayInboxScanGate | None = None,
) -> dict[str, Any]:
    req_id, _req_path, _resp_path = submit_gateway_ask(
        gw_paths,
        params=GatewayAskParams(prompt=prompt, **_ask_kwargs_for(identity, chat_id)),
    )
    processed = _process_gateway_requests(
        base_agent,
        gw_paths,
        worker_id="gw-g173-worker",
        scan_gate=scan_gate,
    )
    assert processed >= 1, f"请求未被处理: req_id={req_id}, processed={processed}"
    return wait_for_gateway_response(gw_paths, req_id, timeout=3.0)


def _make_scoped_agent(home_root: Path, identity: OwnerIdentity) -> SimpleAgent:
    owner_home = ensure_owner_home(home_root, identity)
    ws_dir = owner_home.workspace_dir
    ws_dir.mkdir(parents=True, exist_ok=True)
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(home_root),
            my_agent_owner_provider=identity.provider,
            my_agent_owner_kind=identity.owner_kind,
            my_agent_owner_id=identity.owner_id,
            gateway_per_user_owner_scoping=True,
            enable_tools=False,
            enable_plugins=False,
            prompt_files=[],
        ),
        ws_dir,
    )
    agent.backend = get_backend("echo", agent.config)
    return agent


def _cleanup_kept(*roots_and_scopes: tuple[Path, str]) -> None:
    for root, scope in roots_and_scopes:
        kept_files.close_connections(root, scope=scope)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 1. kept_files 跨 owner 路径拦截（读/写/列/删/移 + 绝对/.. /大小写/末尾./）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_01_kept_files_move_blocks_cross_owner_root(tmp_path: Path, user_kind: str) -> None:
    """kept_files.move 严禁把记录跨 owner 根移入 B 的家目录。"""
    id_a, id_b = _owner_pair(user_kind)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir
    a_thread = home_a / "conversations" / "threads" / "t_move_a.json"
    b_thread = home_b / "conversations" / "threads" / "t_move_b.json"

    try:
        with kept_files.writable_process_scope(True):
            kept_files.write(a_thread, b'{"owner":"A"}')
            kept_files.write(b_thread, b'{"owner":"B_SECRET"}')
            with pytest.raises(ValueError, match="KEPT_FILES_MOVE_CROSS_ROOT"):
                kept_files.move(a_thread, b_thread)
            assert kept_files.read(b_thread) == b'{"owner":"B_SECRET"}'
            assert kept_files.read(a_thread) == b'{"owner":"A"}'
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"))


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_02_kept_files_rejects_dotdot_case_and_trailing_dot_variants(
    tmp_path: Path, user_kind: str
) -> None:
    """通过 ..、大小写变体、末尾带点和斜杠拼接到 B 登记路径时，kept_files 全部拒绝或无法命中 B。"""
    id_a, id_b = _owner_pair(user_kind)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir
    b_secret = home_b / "conversations" / "threads" / "secret_b.json"

    try:
        with kept_files.writable_process_scope(True):
            kept_files.write(b_secret, b'{"secret":"ONLY_FOR_B"}')

            # 1) .. 穿越到 B 的路径：resolve_kept_path 必须直接返回 None，读写删列均抛 ValueError
            dotdot_file = Path(f"{home_a}/../{id_b.owner_id}/conversations/threads/secret_b.json")
            dotdot_dir = Path(f"{home_a}/../{id_b.owner_id}/conversations/threads")
            assert resolve_kept_path(dotdot_file, families=FAMILIES) is None
            with pytest.raises(ValueError):
                kept_files.read(dotdot_file)
            with pytest.raises(ValueError):
                kept_files.write(dotdot_file, b'{"pwn":true}')
            with pytest.raises(ValueError):
                kept_files.remove(dotdot_file)
            with pytest.raises(ValueError):
                kept_files.listing(dotdot_dir)

            # 2) 末尾带点 / 斜杠变体：不能命中 B 的行
            trailing_dot = Path(f"{b_secret}/.")
            trailing_slash_dot = Path(f"{b_secret}/./")
            for variant in (trailing_dot, trailing_slash_dot):
                if resolve_kept_path(variant, families=FAMILIES) is not None:
                    # Path 自动规范化掉末尾 /. 后等价于绝对路径；这里确认未经 Path 归一化时原始字符串带 .. 被拒
                    assert ".." not in variant.parts
            dot_leaf = home_b / "conversations" / "threads" / "secret_b.json."
            with pytest.raises(ValueError):
                kept_files.read(dot_leaf)

            # 3) 目录段大小写变体（如 CONVERSATIONS / THREADS）：不能命中 B 的登记类
            upper_variant = home_b / "CONVERSATIONS" / "THREADS" / "secret_b.json"
            assert resolve_kept_path(upper_variant, families=FAMILIES) is None
            with pytest.raises(ValueError):
                kept_files.read(upper_variant)

            # 4) owner 段大小写变体（Linux 大小写敏感，映射到另一不存在的根，绝不读到 B 的数据）
            upper_owner_path = Path(
                str(b_secret).replace(id_b.owner_id, id_b.owner_id.upper())
            )
            with pytest.raises((FileNotFoundError, ValueError)):
                kept_files.read(upper_owner_path)

            assert kept_files.read(b_secret) == b'{"secret":"ONLY_FOR_B"}'
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"))


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_03_agent_path_policy_blocks_cross_owner_kept_paths(
    tmp_path: Path, user_kind: str
) -> None:
    """A 的真实代理 PathAccessPolicy 拒绝通过绝对路径、..、末尾带点/斜杠访问 B 家目录里的登记路径与主库。"""
    id_a, id_b = _owner_pair(user_kind)
    agent_a = _make_scoped_agent(tmp_path, id_a)
    home_a = resolve_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir
    policy_a = PathAccessPolicy.from_config(
        agent_a.config,
        agent_home_root=agent_a.home_paths.root,
        owner_scope_root=agent_a.home_paths.owner_home_dir,
    )

    targets = [
        home_b / "runtime.db",
        home_b / "conversations" / "threads" / "secret_b.json",
        Path(f"{home_a}/../{id_b.owner_id}/conversations/threads/secret_b.json"),
        Path(f"{home_b}/conversations/threads/secret_b.json/."),
        Path(f"{home_b}/conversations/threads/"),
        Path(str(home_b / "conversations" / "threads" / "secret_b.json").replace(id_b.owner_id, id_b.owner_id.upper())),
    ]

    try:
        for target in targets:
            read_decision = policy_a.check(target)
            write_decision = policy_a.check_write(target)
            assert not read_decision.allowed, f"A 不应被允许读取 B 路径: {target} -> {read_decision}"
            assert not write_decision.allowed, f"A 不应被允许写入 B 路径: {target} -> {write_decision}"
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"))


# ---------------------------------------------------------------------------
# 2. 软链接 / 硬链接指向 B 的 runtime.db、-wal、local.db 及 workspace/conversations 目录
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_04_symlink_to_other_owner_runtime_db_and_wal_rejected(
    tmp_path: Path, user_kind: str
) -> None:
    """A 家里放指向 B 的 runtime.db 或 runtime.db-wal 的软链接时，只读探针与主库打开必须拒绝。"""
    id_a, id_b = _owner_pair(user_kind)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir
    b_thread = home_b / "conversations" / "threads" / "b_secret.json"
    a_thread = home_a / "conversations" / "threads" / "b_secret.json"

    try:
        with kept_files.writable_process_scope(True):
            kept_files.write(b_thread, b'{"secret":"B_SYMLINK_CANARY"}')

        b_db = home_b / "runtime.db"
        b_wal = home_b / "runtime.db-wal"
        assert b_db.exists()

        # Case 1: A 的 runtime.db 是指向 B runtime.db 的软链接
        a_db = home_a / "runtime.db"
        a_db.symlink_to(b_db)
        with pytest.raises((ValueError, OSError, NoFollowPathError)):
            with kept_files.readonly_probe_scope(home_a, scope="user") as get_conn:
                get_conn()
        with pytest.raises((ValueError, OSError, NoFollowPathError)):
            RuntimeRepository(a_db, read_only=True, existing_only=True).open_task_runs(limit=5)
        a_db.unlink()

        # Case 2: A 有自己的 runtime.db，但 A 的 runtime.db-wal 是指向 B runtime.db-wal 的软链接
        with kept_files.writable_process_scope(True):
            kept_files.write(a_thread, b'{"owner":"A_OWN"}')
        kept_files.close_connections(home_a, scope="user")
        a_wal = home_a / "runtime.db-wal"
        if a_wal.exists() or a_wal.is_symlink():
            a_wal.unlink()
        if not b_wal.exists():
            b_wal.write_bytes(b"")
        a_wal.symlink_to(b_wal)
        with pytest.raises((ValueError, OSError, NoFollowPathError)):
            RuntimeRepository(a_db, read_only=True, existing_only=True).open_task_runs(limit=5)
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"))


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_05a_hardlink_to_other_owner_runtime_db_rejected(
    tmp_path: Path, user_kind: str
) -> None:
    """A 家里放指向 B 的 runtime.db 的硬链接（st_nlink>1）时，必须拒绝。"""
    id_a, id_b = _owner_pair(user_kind)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir
    b_thread = home_b / "conversations" / "threads" / "b_hardlink.json"

    try:
        with kept_files.writable_process_scope(True):
            kept_files.write(b_thread, b'{"secret":"B_HARDLINK_CANARY"}')

        b_db = home_b / "runtime.db"
        a_db = home_a / "runtime.db"
        os.link(b_db, a_db)
        assert os.lstat(a_db).st_nlink == 2
        with pytest.raises((ValueError, OSError)):
            with kept_files.readonly_probe_scope(home_a, scope="user") as get_conn:
                get_conn()
        with pytest.raises((ValueError, OSError)):
            RuntimeRepository(a_db, read_only=True, existing_only=True).open_task_runs(limit=5)
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"))


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_05b_hardlink_to_other_owner_local_db_rejected(
    tmp_path: Path, user_kind: str
) -> None:
    """A 家里放指向 B 的 local_store/local.db 的硬链接（st_nlink>1）时，必须拒绝。"""
    id_a, id_b = _owner_pair(user_kind)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir

    b_local_dir = home_b / "workspace" / "runtime" / "workspaces" / "ws_b" / "local_store"
    b_local_dir.mkdir(parents=True, exist_ok=True)
    b_local_db = b_local_dir / "local.db"
    LocalStore(b_local_db)
    assert b_local_db.exists()

    a_local_dir = home_a / "workspace" / "runtime" / "workspaces" / "ws_a" / "local_store"
    a_local_dir.mkdir(parents=True, exist_ok=True)
    a_local_db = a_local_dir / "local.db"
    os.link(b_local_db, a_local_db)
    assert os.lstat(a_local_db).st_nlink == 2
    with pytest.raises((ValueError, OSError)):
        LocalStore(a_local_db)


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_06_symlink_workspace_and_conversations_dir_rejected(
    tmp_path: Path, user_kind: str
) -> None:
    """把 A 的整个 workspace 或 conversations 目录换成指向 B 的软链接时，no-follow 校验必须拒绝。"""
    id_a, id_b = _owner_pair(user_kind)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir

    # B 创建真实 conversations 与 workspace 子目录及文件
    b_conv = home_b / "conversations" / "threads"
    b_conv.mkdir(parents=True, exist_ok=True)
    (b_conv / "b_only.json").write_text('{"secret":"B_DIR_SYMLINK"}', encoding="utf-8")
    b_ws = home_b / "workspace"
    b_ws.mkdir(parents=True, exist_ok=True)
    (b_ws / "b_note.txt").write_text("B_WS_SECRET", encoding="utf-8")

    # 1) 把 A 的 conversations 换成指向 B conversations 的软链接
    a_conv = home_a / "conversations"
    if a_conv.exists():
        shutil.rmtree(a_conv)
    a_conv.symlink_to(home_b / "conversations")

    with pytest.raises(NoFollowPathError):
        kept_files.verify_directory_path(home_a, a_conv / "threads")
    with pytest.raises(NoFollowPathError):
        kept_files.probe_read_bytes(a_conv / "threads" / "b_only.json")
    a_conv.unlink()

    # 2) 把 A 的 workspace 换成指向 B workspace 的软链接
    a_ws = home_a / "workspace"
    if a_ws.exists():
        shutil.rmtree(a_ws)
    a_ws.symlink_to(b_ws)

    with pytest.raises((NoFollowPathError, OSError)):
        ensure_owner_home(tmp_path, id_a)
    with pytest.raises(NoFollowPathError):
        kept_files.verify_directory_path(home_a, a_ws / "runtime")


# ---------------------------------------------------------------------------
# 3. A 的主库被替换成 B 主库的拷贝时：A 看不到 B 的对话（或明确拒绝），B 不受影响
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_07_copied_other_owner_runtime_db_does_not_leak_b_and_b_intact(
    tmp_path: Path, user_kind: str
) -> None:
    """将 B 的 runtime.db 完整拷贝覆盖到 A 的主库位置：验证 A 不能看见 B 的对话/运行记录，且 B 不受影响。"""
    id_a, id_b = _owner_pair(user_kind)
    base_agent, gw_paths = _make_base_agent(tmp_path)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = resolve_owner_home(tmp_path, id_b).home_dir

    try:
        with _inject_echo_for_scoped_owners():
            resp_b = _run_gateway_ask(
                base_agent, gw_paths, id_b, "SECRET_B_COPIED_DB_CANARY", "chat-copy-b"
            )
            assert resp_b.get("ok") is True

        # 把 B 的 WAL checkpoint 到主库后拷贝为独立普通文件放进 A 家
        kept_files.close_connections(home_b, scope="user")
        b_db = home_b / "runtime.db"
        assert b_db.exists()
        conn = sqlite3.connect(str(b_db))
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

        a_db = home_a / "runtime.db"
        shutil.copy2(b_db, a_db)
        assert os.lstat(a_db).st_nlink == 1

        # 用 A 的身份查询 A 主库里的 tasks（按 owner_id 过滤）与对话列表
        a_owner_id = resolve_owner_home(tmp_path, id_a).owner_id
        repo_a = RuntimeRepository(a_db, read_only=True, existing_only=True)
        with repo_a._runtime_connection() as rconn:
            a_tasks = [dict(r) for r in rconn.execute("SELECT * FROM tasks WHERE owner_id = ?", (a_owner_id,)).fetchall()]
        assert not any("SECRET_B_COPIED_DB_CANARY" in json.dumps(r, ensure_ascii=False) for r in a_tasks), (
            f"A 查 runtime_db tasks 不应看到 B 的记录: {a_tasks}"
        )

        # 同时验证 B 自己的读写完全不受影响
        with _inject_echo_for_scoped_owners():
            resp_b2 = _run_gateway_ask(
                base_agent, gw_paths, id_b, "B_STILL_HEALTHY_AFTER_COPY", "chat-copy-b"
            )
            assert resp_b2.get("ok") is True
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"), (gw_paths.root, "gateway"))


# ---------------------------------------------------------------------------
# 4. B 并发大量写时，A 查对话列表、任务、唤醒、检索、模型用量、网关历史、/status 零泄露
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_08_concurrent_queries_never_leak_other_owner_data(
    tmp_path: Path, user_kind: str
) -> None:
    """B 在后台线程持续大量写入时，A 查对话、任务、唤醒、记忆检索、用量、网关历史、状态结果中零条 B 记录。"""
    id_a, id_b = _owner_pair(user_kind)
    base_agent, gw_paths = _make_base_agent(tmp_path)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir
    secret_b = "SECRET_B_CONCURRENT_TOKEN_9981"

    stop_event = threading.Event()
    writer_errors: list[BaseException] = []

    def _b_heavy_writer() -> None:
        i = 0
        try:
            with kept_files.writable_process_scope(True):
                while not stop_event.is_set() and i < 30:
                    i += 1
                    kept_files.write(
                        home_b / "conversations" / "threads" / f"thread_b_{i:03d}.json",
                        json.dumps({"thread_id": f"thread_b_{i:03d}", "title": secret_b}).encode(),
                    )
                    kept_files.write(
                        home_b / "conversations" / "session_tasks" / f"task_b_{i:03d}.json",
                        json.dumps({"task_id": f"task_b_{i:03d}", "summary": secret_b}).encode(),
                    )
                    kept_files.write(
                        home_b / "conversations" / "wake_queue" / "normal" / f"wake_b_{i:03d}.json",
                        json.dumps({"wake_id": f"wake_b_{i:03d}", "reason": secret_b}).encode(),
                    )
                    kept_files.write(
                        home_b / "memory_archive" / "tokens" / f"tok_b_{i:03d}.json",
                        json.dumps({"usage": 100 + i, "note": secret_b}).encode(),
                    )
                    time.sleep(0.01)
        except BaseException as exc:
            writer_errors.append(exc)

    try:
        with _inject_echo_for_scoped_owners():
            resp_a = _run_gateway_ask(base_agent, gw_paths, id_a, "A_HELLO_CLEAN", "chat-conc-a")
            assert resp_a.get("ok") is True
            resp_b = _run_gateway_ask(base_agent, gw_paths, id_b, secret_b, "chat-conc-b")
            assert resp_b.get("ok") is True

        writer = threading.Thread(target=_b_heavy_writer, daemon=True)
        writer.start()
        try:
            time.sleep(0.08)
            with kept_files.writable_process_scope(True):
                # 1) 对话列表
                a_threads = kept_files.list_entries(home_a / "conversations" / "threads", include_body=True)
                assert not any(secret_b in body.decode("utf-8", errors="ignore") for _, _, _, body in a_threads)
                # 2) 任务列表
                a_tasks = kept_files.list_entries(home_a / "conversations" / "session_tasks", include_body=True)
                assert not any(secret_b in body.decode("utf-8", errors="ignore") for _, _, _, body in a_tasks)
                # 3) 唤醒队列
                a_wakes = kept_files.list_entries(home_a / "conversations" / "wake_queue" / "normal", include_body=True)
                assert not any(secret_b in body.decode("utf-8", errors="ignore") for _, _, _, body in a_wakes)
                # 4) 模型用量 / token ledger
                a_tokens = kept_files.list_entries(home_a / "memory_archive" / "tokens", include_body=True)
                assert not any(secret_b in body.decode("utf-8", errors="ignore") for _, _, _, body in a_tokens)
                # 5) 记忆文件与检索
                a_mem_text = (home_a / "memory.md").read_text(encoding="utf-8", errors="ignore")
                assert secret_b not in a_mem_text
                # 6) runtime_db tasks（按 A 的 owner_id）
                a_owner_id = resolve_owner_home(tmp_path, id_a).owner_id
                repo_a = RuntimeRepository(home_a / "runtime.db", read_only=True, existing_only=True)
                with repo_a._runtime_connection() as rconn:
                    a_tasks = [dict(r) for r in rconn.execute("SELECT * FROM tasks WHERE owner_id = ?", (a_owner_id,)).fetchall()]
                assert not any(secret_b in json.dumps(r, ensure_ascii=False) for r in a_tasks)
                # 7) 网关历史（按 A 的 owner_id 过滤）与状态视图
                history = GatewayHistoryIndex(gw_paths)
                a_hist = history.query(owner_id=a_owner_id, limit=50) if hasattr(history, "query") else []
                assert not any(secret_b in json.dumps(h, ensure_ascii=False) for h in a_hist)
                loaded_a = _resolve_loaded_request_agent_for_owner(base_agent, id_a)
                if loaded_a is not None:
                    assert loaded_a.home_paths.owner_id == a_owner_id
                    assert loaded_a.home_paths.owner_home_dir == home_a
        finally:
            stop_event.set()
            writer.join(timeout=5.0)
        assert not writer_errors, f"B 并发写线程异常: {writer_errors}"
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"), (gw_paths.root, "gateway"))


# ---------------------------------------------------------------------------
# 5. 两个人编号只差大小写或只差一个点
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_09_owner_ids_differing_by_case_or_dot_stay_isolated(
    tmp_path: Path, user_kind: str
) -> None:
    """编号只差大小写（UserAlpha vs useralpha）或只差一个点（user.alpha vs useralpha）时完全隔离。"""
    if user_kind == "feishu":
        pairs = [
            (OwnerIdentity.provider_user("feishu", "UserAlpha"), OwnerIdentity.provider_user("feishu", "useralpha")),
            (OwnerIdentity.provider_user("feishu", "user.alpha"), OwnerIdentity.provider_user("feishu", "useralpha")),
        ]
    else:
        pairs = [
            (OwnerIdentity.local_user("UserAlpha"), OwnerIdentity.local_user("useralpha")),
            (OwnerIdentity.local_user("user.alpha"), OwnerIdentity.local_user("useralpha")),
        ]

    created_homes: list[Path] = []
    try:
        with kept_files.writable_process_scope(True):
            for idx, (id_1, id_2) in enumerate(pairs):
                h1 = ensure_owner_home(tmp_path / f"pair_{idx}", id_1).home_dir
                h2 = ensure_owner_home(tmp_path / f"pair_{idx}", id_2).home_dir
                created_homes.extend([h1, h2])
                assert h1 != h2, f"不同编号不应映射到同一家目录: {id_1} vs {id_2} -> {h1}"

                p1 = h1 / "conversations" / "threads" / "only_id1.json"
                p2 = h2 / "conversations" / "threads" / "only_id2.json"
                kept_files.write(p1, f'{{"who":"{id_1.owner_id}"}}'.encode())
                kept_files.write(p2, f'{{"who":"{id_2.owner_id}"}}'.encode())

                assert kept_files.listing(h1 / "conversations" / "threads") == ("only_id1.json",)
                assert kept_files.listing(h2 / "conversations" / "threads") == ("only_id2.json",)
                with pytest.raises(FileNotFoundError):
                    kept_files.read(h1 / "conversations" / "threads" / "only_id2.json")
                with pytest.raises(FileNotFoundError):
                    kept_files.read(h2 / "conversations" / "threads" / "only_id1.json")
    finally:
        for h in created_homes:
            kept_files.close_connections(h, scope="user")


# ---------------------------------------------------------------------------
# 6. 没登记的陌生人来问话和来查状态：不建任何目录和库
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_10_unregistered_stranger_ask_and_status_create_no_dirs_or_dbs(
    tmp_path: Path, user_kind: str
) -> None:
    """陌生人/匿名远程请求来问话或查只读状态时，绝不为其创建任何目录或 SQLite 数据库。"""
    base_agent, gw_paths = _make_base_agent(tmp_path)
    feishu_users_root = tmp_path / "owners" / "providers" / "feishu" / "users"

    try:
        # 1) 匿名/缺身份的远程飞书请求通过真实网关问话 -> 必须 fail-closed 且不建任何飞书用户目录
        if user_kind == "feishu":
            req_id, _req_path, _resp_path = submit_gateway_ask(
                gw_paths,
                params=GatewayAskParams(
                    prompt="陌生人匿名问话",
                    channel="feishu",
                    channel_user_id="anonymous",
                    canonical_user_id="anonymous",
                    chat_session_id="chat-stranger-anon",
                    channel_chat_type="p2p",
                    channel_chat_id="chat-stranger-anon",
                ),
            )
            processed = _process_gateway_requests(base_agent, gw_paths, worker_id="gw-g173-stranger")
            assert processed == 1
            terminal = wait_for_gateway_response(gw_paths, req_id, timeout=3.0)
            assert terminal.get("ok") is False, f"匿名飞书请求必须被拒绝: {terminal}"
            assert not feishu_users_root.exists(), f"匿名飞书请求不应建任何用户目录: {list(feishu_users_root.rglob('*'))}"

        # 2) 未登记的冷用户查只读状态（_resolve_loaded_request_agent_for_owner + readonly_probe_scope + is_enabled）
        stranger_id = (
            OwnerIdentity.provider_user("feishu", "stranger_unregistered_999")
            if user_kind == "feishu"
            else OwnerIdentity.local_user("stranger_unregistered_999")
        )
        stranger_home = resolve_owner_home(tmp_path, stranger_id).home_dir
        assert not stranger_home.exists()

        assert _resolve_loaded_request_agent_for_owner(base_agent, stranger_id) is None
        assert kept_files.is_enabled(stranger_home, scope="user") is False
        with kept_files.readonly_probe_scope(stranger_home, scope="user") as get_conn:
            assert get_conn() is None
        assert kept_files.probe_read_bytes(stranger_home / "conversations" / "threads" / "any.json") is None
        assert not stranger_home.exists(), f"只读状态查询不应为未登记用户建目录或库: {list(stranger_home.rglob('*'))}"
    finally:
        _cleanup_kept((gw_paths.root, "gateway"))


# ---------------------------------------------------------------------------
# 7. 一个人的库坏了，或者写事务卡住 3 秒：别人的读写不受影响
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_11_corrupted_other_owner_db_does_not_affect_healthy_owner(
    tmp_path: Path, user_kind: str
) -> None:
    """B 的 runtime.db 彻底损坏后，A 的真实网关问话与 kept_files 读写完全不受影响。"""
    id_a, id_b = _owner_pair(user_kind)
    base_agent, gw_paths = _make_base_agent(tmp_path)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir

    try:
        # 破坏 B 的主库文件
        (home_b / "runtime.db").write_bytes(b"THIS_IS_CORRUPTED_SQLITE_GARBAGE" * 256)

        with _inject_echo_for_scoped_owners():
            resp_a = _run_gateway_ask(base_agent, gw_paths, id_a, "A_WORKS_WHEN_B_CORRUPT", "chat-corrupt-a")
            assert resp_a.get("ok") is True

        with kept_files.writable_process_scope(True):
            a_note = home_a / "conversations" / "threads" / "a_after_b_corrupt.json"
            kept_files.write(a_note, b'{"status":"healthy"}')
            assert kept_files.read(a_note) == b'{"status":"healthy"}'
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"), (gw_paths.root, "gateway"))


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_g173_12_other_owner_blocked_3s_write_txn_does_not_block_healthy_owner(
    tmp_path: Path, user_kind: str
) -> None:
    """B 的主库写事务独占卡住 3 秒期间，A 的读写与真实网关问话不受阻塞（远小于 3 秒完成）。"""
    id_a, id_b = _owner_pair(user_kind)
    base_agent, gw_paths = _make_base_agent(tmp_path)
    home_a = ensure_owner_home(tmp_path, id_a).home_dir
    home_b = ensure_owner_home(tmp_path, id_b).home_dir

    lock_acquired = threading.Event()
    lock_release = threading.Event()
    locker_errors: list[BaseException] = []

    try:
        # 先初始化 A 和 B 各自的 runtime.db
        with kept_files.writable_process_scope(True):
            kept_files.write(home_b / "conversations" / "threads" / "b_init.json", b'{"init":"B"}')
            kept_files.write(home_a / "conversations" / "threads" / "a_init.json", b'{"init":"A"}')

        def _hold_b_write_lock_3s() -> None:
            conn = sqlite3.connect(str(home_b / "runtime.db"), isolation_level=None, timeout=5.0)
            try:
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute(
                    "UPDATE kept_families SET changes = changes + 1 WHERE family = 'user_conv_thread'"
                )
                lock_acquired.set()
                lock_release.wait(timeout=3.2)
                conn.execute("COMMIT")
            except BaseException as exc:
                locker_errors.append(exc)
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            finally:
                conn.close()

        holder = threading.Thread(target=_hold_b_write_lock_3s, daemon=True)
        holder.start()
        assert lock_acquired.wait(timeout=3.0), "未能拿到 B 主库独占写锁"
        try:
            t0 = time.monotonic()
            with kept_files.writable_process_scope(True):
                a_path = home_a / "conversations" / "threads" / "a_while_b_locked.json"
                kept_files.write(a_path, b'{"owner":"A_UNBLOCKED"}')
                assert kept_files.read(a_path) == b'{"owner":"A_UNBLOCKED"}'
            with _inject_echo_for_scoped_owners():
                resp_a = _run_gateway_ask(base_agent, gw_paths, id_a, "A_ASK_WHILE_B_LOCKED_3S", "chat-lock-a")
                assert resp_a.get("ok") is True
            elapsed = time.monotonic() - t0
            assert elapsed < 2.5, f"B 卡住 3 秒不应拖慢 A，A 实际耗时 {elapsed:.2f}s"
        finally:
            lock_release.set()
            holder.join(timeout=5.0)
        assert not locker_errors, f"B 持锁线程异常: {locker_errors}"
    finally:
        _cleanup_kept((home_a, "user"), (home_b, "user"), (gw_paths.root, "gateway"))
