"""g169: 防回潮预算测试——用真实网关部件跑飞书用户和本机用户各 5 句（前 3 句预热，量第 4、5 句取大），
守住 5 条防线：
1. 留下的文件必须在显式白名单里；
2. runtime.db / gateway_state.sqlite3 每句话提交次数与写入页数（直接解析 -wal 帧头）；
3. 每句话新开 SQLite 连接数（热句必须为 0，首句在预算内）；
4. 每句话测试家目录内的 Python os.* 文件调用次数（超限打印前 20 调用位置）；
5. kept_files.FAMILIES 登记小文件在热句里不得再对旧磁盘路径做 open/stat/lstat。
"""
from __future__ import annotations

import collections
import contextlib
import math
import os
import re
import struct
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.gateway_parts.paths import GatewayPaths, gateway_paths
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_worker import (
    GatewayInboxScanGate,
    _process_gateway_requests,
    wait_for_gateway_response,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES, resolve_kept_path
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

# ---------------------------------------------------------------------------
# 进程级 audit hook 分发器（sys.addaudithook 注册后不可卸载，用线程局部回调隔离单测）
# ---------------------------------------------------------------------------
_AUDIT_LOCAL = threading.local()
_AUDIT_HOOK_INSTALLED = False


def _audit_dispatcher(event: str, args: tuple[Any, ...]) -> None:
    callback: Callable[[str, tuple[Any, ...]], None] | None = getattr(_AUDIT_LOCAL, "callback", None)
    if callback is not None:
        callback(event, args)


def _ensure_audit_hook() -> None:
    global _AUDIT_HOOK_INSTALLED
    if not _AUDIT_HOOK_INSTALLED:
        sys.addaudithook(_audit_dispatcher)
        _AUDIT_HOOK_INSTALLED = True


@contextlib.contextmanager
def _audit_scope(callback: Callable[[str, tuple[Any, ...]], None]) -> Iterator[None]:
    _ensure_audit_hook()
    prev = getattr(_AUDIT_LOCAL, "callback", None)
    _AUDIT_LOCAL.callback = callback
    try:
        yield
    finally:
        _AUDIT_LOCAL.callback = prev


# ---------------------------------------------------------------------------
# SQLite WAL 帧头直接解析（不改产品代码，不打开主 .db 文件）
# ---------------------------------------------------------------------------
_WAL_HEADER_SIZE = 32
_WAL_FRAME_HEADER_SIZE = 24
_WAL_MAGIC_VALUES = (0x377F0682, 0x377F0683)


@dataclass(frozen=True)
class WalSnapshot:
    exists: bool
    checkpoint_seq: int
    salt1: int
    salt2: int
    valid_frames: int
    commit_count: int


def _snapshot_wal(db_path: Path) -> WalSnapshot:
    wal_path = Path(f"{db_path}-wal")
    if not wal_path.exists():
        return WalSnapshot(False, 0, 0, 0, 0, 0)
    data = wal_path.read_bytes()
    if len(data) < _WAL_HEADER_SIZE:
        return WalSnapshot(True, 0, 0, 0, 0, 0)
    magic, _fmt, page_size, checkpoint_seq, salt1, salt2 = struct.unpack(">IIIIII", data[:24])
    if magic not in _WAL_MAGIC_VALUES or page_size < 512:
        return WalSnapshot(True, checkpoint_seq, salt1, salt2, 0, 0)
    frame_stride = _WAL_FRAME_HEADER_SIZE + page_size
    offset = _WAL_HEADER_SIZE
    valid_frames = 0
    commit_count = 0
    total_len = len(data)
    while offset + frame_stride <= total_len:
        _page_no, db_size_pages, f_salt1, f_salt2 = struct.unpack(
            ">IIII", data[offset : offset + 16]
        )
        if f_salt1 != salt1 or f_salt2 != salt2:
            break
        valid_frames += 1
        if db_size_pages != 0:
            commit_count += 1
        offset += frame_stride
    return WalSnapshot(True, checkpoint_seq, salt1, salt2, valid_frames, commit_count)


def _wal_delta(before: WalSnapshot, after: WalSnapshot) -> tuple[int, int]:
    """返回 (commits, pages_written)。若本句期间发生 WAL 重置，按新盐下的有效帧计。"""
    if not after.exists:
        return 0, 0
    if before.exists and before.salt1 == after.salt1 and before.salt2 == after.salt2:
        return (
            max(0, after.commit_count - before.commit_count),
            max(0, after.valid_frames - before.valid_frames),
        )
    return after.commit_count, after.valid_frames


# ---------------------------------------------------------------------------
# Python os.* 文件调用拦截 + sqlite3.connect / 登记小文件旧路径检查
# ---------------------------------------------------------------------------
_TRACKED_OS_FUNCS = (
    "open",
    "stat",
    "lstat",
    "fstat",
    "scandir",
    "listdir",
    "mkdir",
    "unlink",
    "rename",
    "fsync",
)
_SELF_FILE = os.path.abspath(__file__)


@dataclass
class TurnMetrics:
    runtime_commits: int = 0
    runtime_pages: int = 0
    gateway_commits: int = 0
    gateway_pages: int = 0
    sqlite_connects: int = 0
    sqlite_connect_targets: list[str] = field(default_factory=list)
    os_file_calls: int = 0
    os_calls_by_func: collections.Counter[str] = field(default_factory=collections.Counter)
    os_calls_by_site: collections.Counter[str] = field(default_factory=collections.Counter)
    kept_legacy_touches: collections.Counter[tuple[str, str, str]] = field(
        default_factory=collections.Counter
    )


def _format_top_sites(sites: collections.Counter[str], limit: int = 20) -> str:
    lines = [f"  {site}:{count}" for site, count in sites.most_common(limit)]
    return "\n".join(lines) if lines else "  (无)"


def _caller_site() -> str:
    frame = sys._getframe(2)
    fallback: str | None = None
    while frame is not None:
        co_filename = frame.f_code.co_filename
        if co_filename and not co_filename.startswith("<"):
            filename = os.path.abspath(co_filename)
            if filename != _SELF_FILE:
                site = f"{os.path.basename(filename)}:{frame.f_code.co_name}"
                if fallback is None:
                    fallback = site
                if "agent_py_agent" in filename and "tests" not in Path(filename).parts:
                    return site
        frame = frame.f_back
    return fallback or "<unknown>:<unknown>"


class _TurnTracer:
    """单句测量器：包 os.* 10 个函数 + audit hook 记 sqlite3.connect 与 builtins.open。"""

    def __init__(self, root: Path) -> None:
        self._root_str = os.path.abspath(os.fspath(root))
        self._root_prefix = self._root_str + os.sep
        self._orig: dict[str, Any] = {}
        self._orig_readlink = os.readlink
        self.metrics = TurnMetrics()

    def _in_root(self, path_str: str) -> bool:
        return path_str == self._root_str or path_str.startswith(self._root_prefix)

    def _resolve_fd(self, fd: int) -> str | None:
        try:
            target = self._orig_readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return None
        if target.startswith("/proc/self/fd/"):
            return None
        return target

    def _resolve_path_arg(self, arg: Any, dir_fd: int | None = None) -> str | None:
        if isinstance(arg, int):
            return self._resolve_fd(arg)
        try:
            raw = os.fspath(arg)
        except TypeError:
            return None
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not raw or raw.startswith("/proc/self/fd/"):
            return None
        if os.path.isabs(raw):
            return os.path.normpath(raw)
        if dir_fd is not None:
            base = self._resolve_fd(dir_fd)
            if base is not None:
                return os.path.normpath(os.path.join(base, raw))
        return os.path.abspath(raw)

    def _record_kept_touch(self, op: str, path_str: str) -> None:
        ref = resolve_kept_path(Path(path_str), families=FAMILIES)
        if ref is not None:
            self.metrics.kept_legacy_touches[(ref.family.name, op, _caller_site())] += 1

    def _record_os_call(self, func_name: str, path_str: str | None) -> None:
        if path_str is None or path_str.startswith("/proc/self/fd/"):
            return
        if not self._in_root(path_str):
            return
        self.metrics.os_file_calls += 1
        self.metrics.os_calls_by_func[func_name] += 1
        self.metrics.os_calls_by_site[_caller_site()] += 1
        if func_name in ("open", "stat", "lstat"):
            self._record_kept_touch(func_name, path_str)

    def _on_audit(self, event: str, args: tuple[Any, ...]) -> None:
        if event == "sqlite3.connect":
            self.metrics.sqlite_connects += 1
            target = str(args[0]) if args else ""
            self.metrics.sqlite_connect_targets.append(target)
        elif event == "open" and args:
            target = args[0]
            if isinstance(target, (str, bytes)):
                path_str = os.fsdecode(target) if isinstance(target, bytes) else target
                if not path_str.startswith("/proc/self/fd/"):
                    abs_path = os.path.normpath(path_str) if os.path.isabs(path_str) else os.path.abspath(path_str)
                    if self._in_root(abs_path):
                        self._record_kept_touch("builtins.open", abs_path)

    def _make_wrapper(self, func_name: str, orig: Any) -> Callable[..., Any]:
        if func_name == "rename":
            def _wrapped_rename(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
                src_dir_fd = kwargs.get("src_dir_fd")
                dst_dir_fd = kwargs.get("dst_dir_fd")
                src_p = self._resolve_path_arg(src, src_dir_fd)
                dst_p = self._resolve_path_arg(dst, dst_dir_fd)
                chosen = src_p if (src_p and self._in_root(src_p)) else dst_p
                self._record_os_call("rename", chosen)
                return orig(src, dst, *args, **kwargs)
            return _wrapped_rename

        if func_name in ("fstat", "fsync"):
            def _wrapped_fd(fd: int, *args: Any, **kwargs: Any) -> Any:
                self._record_os_call(func_name, self._resolve_fd(fd))
                return orig(fd, *args, **kwargs)
            return _wrapped_fd

        def _wrapped_path(*args: Any, **kwargs: Any) -> Any:
            if args:
                dir_fd = kwargs.get("dir_fd")
                self._record_os_call(func_name, self._resolve_path_arg(args[0], dir_fd))
            return orig(*args, **kwargs)

        return _wrapped_path

    @contextlib.contextmanager
    def capture(self) -> Iterator[TurnMetrics]:
        for name in _TRACKED_OS_FUNCS:
            orig = getattr(os, name)
            self._orig[name] = orig
            setattr(os, name, self._make_wrapper(name, orig))
        try:
            with _audit_scope(self._on_audit):
                yield self.metrics
        finally:
            for name, orig in self._orig.items():
                setattr(os, name, orig)
            self._orig.clear()


# ---------------------------------------------------------------------------
# 真实网关 5 句驱动（3 句预热 + 第 4、5 句量测取大）
# ---------------------------------------------------------------------------
@dataclass
class BudgetRunResult:
    user_kind: str
    home_root: Path
    owner_home: Path
    gw_paths: GatewayPaths
    turn_metrics: list[TurnMetrics]
    user_files: set[str]
    gateway_files: set[str]

    @property
    def first_turn(self) -> TurnMetrics:
        return self.turn_metrics[0]

    @property
    def hot_turns(self) -> tuple[TurnMetrics, TurnMetrics]:
        return self.turn_metrics[3], self.turn_metrics[4]


def _list_relative_files(root: Path) -> set[str]:
    if not root.exists():
        return set()
    found: set[str] = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in filenames:
            rel = Path(dirpath, fname).relative_to(root).as_posix()
            found.add(rel)
    return found


@contextlib.contextmanager
def _inject_echo_for_scoped_owners() -> Iterator[None]:
    orig = request_worker._resolve_request_agent_for_owner

    def _wrapped(agent: Any, owner: Any, lease_stack: Any = None) -> Any:
        resolved = orig(agent, owner, lease_stack)
        if resolved is not None and not getattr(resolved, "_g169_echo_injected", False):
            # 有 Home 时目录未选模型即未配置；构造后显式注入的 echo 后端才在 Gateway/后台模型作用域里保留。
            resolved.backend = get_backend("echo", resolved.config)
            resolved._g169_echo_injected = True
        return resolved

    request_worker._resolve_request_agent_for_owner = _wrapped
    try:
        yield
    finally:
        request_worker._resolve_request_agent_for_owner = orig


def _run_five_gateway_turns(tmp_path: Path, *, user_kind: str) -> BudgetRunResult:
    home_root = tmp_path
    ws_root = tmp_path / "ws"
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
    # 有 Home 时目录未选模型即未配置；构造后显式注入的 echo 后端才在 Gateway/后台模型作用域里保留。
    base_agent.backend = get_backend("echo", base_agent.config)
    gw_paths = gateway_paths(base_agent)
    kept_files.enable_gateway_on_startup(gw_paths.root)
    scan_gate = GatewayInboxScanGate()

    if user_kind == "feishu":
        owner_identity = OwnerIdentity.provider_user("feishu", "u_budget")
        owner_home = resolve_owner_home(home_root, owner_identity).home_dir
        ask_kwargs: dict[str, Any] = {
            "channel": "feishu",
            "channel_user_id": "u_budget",
            "canonical_user_id": "u_budget",
            "chat_session_id": "chat-feishu-budget",
            "channel_chat_type": "p2p",
            "channel_chat_id": "chat-feishu-budget",
        }
    elif user_kind == "local":
        owner_identity = OwnerIdentity.local_main()
        owner_home = resolve_owner_home(home_root, owner_identity).home_dir
        ask_kwargs = {
            "channel": "local",
            "channel_user_id": "local-agent",
            "canonical_user_id": "local-agent",
            "chat_session_id": "chat-local-budget",
        }
    else:
        raise ValueError(f"unsupported user_kind: {user_kind}")

    runtime_db = owner_home / "runtime.db"
    gateway_db = gw_paths.root / "gateway_state.sqlite3"
    turn_metrics: list[TurnMetrics] = []

    try:
        with _inject_echo_for_scoped_owners():
            for idx in range(1, 6):
                rt_before = _snapshot_wal(runtime_db)
                gw_before = _snapshot_wal(gateway_db)
                tracer = _TurnTracer(home_root)
                with tracer.capture():
                    request_id, _req_path, _resp_path = submit_gateway_ask(
                        gw_paths,
                        params=GatewayAskParams(
                            prompt=f"预算测试第 {idx} 句（{user_kind}）",
                            **ask_kwargs,
                        ),
                    )
                    processed = _process_gateway_requests(
                        base_agent,
                        gw_paths,
                        worker_id="gw-budget-worker",
                        scan_gate=scan_gate,
                    )
                    assert processed == 1, f"第 {idx} 句未被网关处理: processed={processed}"
                    terminal = wait_for_gateway_response(gw_paths, request_id, timeout=2.0)
                    assert terminal.get("ok") is True, f"第 {idx} 句终态失败: {terminal}"
                rt_after = _snapshot_wal(runtime_db)
                gw_after = _snapshot_wal(gateway_db)
                tracer.metrics.runtime_commits, tracer.metrics.runtime_pages = _wal_delta(rt_before, rt_after)
                tracer.metrics.gateway_commits, tracer.metrics.gateway_pages = _wal_delta(gw_before, gw_after)
                turn_metrics.append(tracer.metrics)

        user_files = _list_relative_files(owner_home)
        gateway_files = _list_relative_files(gw_paths.root)
    finally:
        kept_files.close_connections(owner_home, scope="user")
        kept_files.close_connections(gw_paths.root, scope="gateway")

    return BudgetRunResult(
        user_kind=user_kind,
        home_root=home_root,
        owner_home=owner_home,
        gw_paths=gw_paths,
        turn_metrics=turn_metrics,
        user_files=user_files,
        gateway_files=gateway_files,
    )


# ---------------------------------------------------------------------------
# 路径规范化（只替换动态会话 ID / 日期 / 工作区哈希，不掩盖任何新增文件名）
# ---------------------------------------------------------------------------
_RE_THREAD_ID = re.compile(r"thread-[0-9a-f]{16}")
_RE_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RE_WS_KEY = re.compile(r"(workspace/runtime/workspaces/)(?:u_budget|main)-[0-9a-f]+/")


def _normalize_rel_path(rel_path: str) -> str:
    s = _RE_THREAD_ID.sub("thread-<ID>", rel_path)
    s = _RE_ISO_DATE.sub("<DATE>", s)
    s = _RE_WS_KEY.sub(r"\1<WS_KEY>/", s)
    return s


# ---------------------------------------------------------------------------
# 防线 1：留下的文件硬编码白名单（每项注明用途及创建代码）
# ---------------------------------------------------------------------------
_GATEWAY_ALLOWED_FILES: dict[str, str] = {
    "gateway_state.sqlite3": "网关状态 SQLite 主库（gateway_parts/state_store.py:_connect）",
    "gateway_state.sqlite3-shm": "网关状态 SQLite WAL 共享内存索引（SQLite WAL 模式自动生成）",
    "gateway_state.sqlite3-wal": "网关状态 SQLite WAL 日志（SQLite WAL 模式自动生成）",
}

_USER_COMMON_ALLOWED_FILES: dict[str, str] = {
    "AGENTS.md": "用户级代理说明文件（core.py / agent_home 初始化脚手架）",
    "SOUL.md": "用户级人格设定文件（persona/store.py 初始化）",
    "SOUL.md.lock": "SOUL.md 并发文件锁（file_lock / persona/store.py）",
    "USER.md": "用户画像文件（persona/store.py 初始化）",
    "USER.md.lock": "USER.md 并发文件锁（file_lock / persona/store.py）",
    "audit/<DATE>.jsonl": "按日切分的审计事件流（audit/logger.py）",
    "audit/<DATE>.jsonl.lock": "审计事件流写入锁（audit/logger.py）",
    "data/decision/reach_counts.json": "决策触达计数快照（decision/reach_store.py）",
    "data/decision/reach_counts.json.lock": "决策触达计数文件锁（decision/reach_store.py）",
    "data/scheduler/history.index.v2.sqlite3": "调度历史索引库（scheduler/history_index.py）",
    "data/telemetry/.telemetry.lock": "遥测写入进程锁（telemetry/store.py）",
    "data/telemetry/task_calls_segments/day-<DATE>-0000000000000001.jsonl": "按日分段的任务调用遥测日志（telemetry/task_calls.py）",
    "memory-hot.md": "热记忆摘要文件（memory/store.py 初始化）",
    "memory.md": "主记忆文件（memory/store.py 初始化）",
    "memory/candidates.jsonl": "待提炼记忆候选日志（memory/candidates.py）",
    "memory/long_term/memory.jsonl": "长期记忆条目日志（memory/long_term.py）",
    "memory/ops.jsonl": "记忆操作流水日志（memory/ops.py）",
    "memory/routing/INDEX.md": "记忆路由索引（memory/routing.py）",
    "memory_policy.json": "记忆策略配置（settings/policies.py 初始化）",
    "permissions.json": "权限策略配置（settings/policies.py 初始化）",
    "persona/thread_prefix.lock.lock": "会话前缀目录级锁（persona/thread_prefix.py）",
    "persona/thread_prefix/thread-<ID>.json": "单会话人格前缀缓存（persona/thread_prefix.py）",
    "persona/thread_prefix/thread-<ID>.json.lock": "单会话人格前缀写入锁（persona/thread_prefix.py）",
    "quota.json": "配额策略配置（settings/policies.py 初始化）",
    "retention.json": "数据保留策略配置（settings/policies.py 初始化）",
    "runtime.db": "用户主库 SQLite（user_space/runtime_db.py / kept_files.py）",
    "runtime.db-shm": "用户主库 SQLite WAL 共享内存索引（SQLite WAL 模式自动生成）",
    "runtime.db-wal": "用户主库 SQLite WAL 日志（SQLite WAL 模式自动生成）",
    "runtime.db.generation.lock": "用户主库 schema 代际迁移锁（user_space/runtime_db.py）",
    "skill_policy.json": "技能策略配置（settings/policies.py 初始化）",
    "tool_policy.json": "工具策略配置（settings/policies.py 初始化）",
    "workspace/runtime/workspaces/<WS_KEY>/conversations/messages/thread-<ID>.jsonl": "会话消息追加日志（conversations/store.py）",
    "workspace/runtime/workspaces/<WS_KEY>/local_store/local.db": "工作区本地 SQLite 存储（local_store/db.py）",
    "workspace/runtime/workspaces/<WS_KEY>/local_store/local.db-shm": "工作区本地 SQLite WAL 共享内存索引（连接未关闭时由 SQLite 自动保留）",
    "workspace/runtime/workspaces/<WS_KEY>/local_store/local.db-wal": "工作区本地 SQLite WAL 日志（连接未关闭时由 SQLite 自动保留）",
    "workspace/runtime/workspaces/<WS_KEY>/local_store/local.db.generation.lock": "工作区本地库代际锁（local_store/db.py）",
    "workspace/runtime/workspaces/<WS_KEY>/subagents/.create-subagents.guard.lock": "子代理创建并发保护锁（subagents/manager.py）",
}

_LOCAL_MAIN_EXTRA_ALLOWED_FILES: dict[str, str] = {
    "audit_log.jsonl": "本机主用户兼容审计日志（core.py / audit_log.jsonl）",
    "workspace/runtime/services/gateway/gateway_state.sqlite3": "本机主用户家目录内嵌的网关主库（gateway_parts/paths.py）",
    "workspace/runtime/services/gateway/gateway_state.sqlite3-shm": "内嵌网关主库 WAL 共享内存索引（SQLite WAL 自动生成）",
    "workspace/runtime/services/gateway/gateway_state.sqlite3-wal": "内嵌网关主库 WAL 日志（SQLite WAL 自动生成）",
}


def _allowed_user_files(user_kind: str) -> dict[str, str]:
    if user_kind == "local":
        return {**_USER_COMMON_ALLOWED_FILES, **_LOCAL_MAIN_EXTRA_ALLOWED_FILES}
    return dict(_USER_COMMON_ALLOWED_FILES)


# ---------------------------------------------------------------------------
# 防线 2/3/4 实测基线与 +20% 上限
# 测量日期：2026-12-24；环境：Linux tpu-v5e1（run-tests.sh，基线提交 9bcf5130b）；
# 测量方法：真实网关部件（submit_gateway_ask -> _process_gateway_requests -> wait_for_gateway_response）
# 跑 5 句 echo 问答，前 3 句预热，取第 4、5 句的较大值；上限 = ceil(实测值 * 1.2)。
# ---------------------------------------------------------------------------
_BUDGETS: dict[str, dict[str, int]] = {
    "feishu": {
        # 2026-12-24 真实网关 5 句（取第 4、5 句大者），measured: runtime.db 14 commits -> ceil(14*1.2)=17
        "runtime_commits_max": math.ceil(14 * 1.2),
        # 2026-12-24 真实网关 5 句（取第 4、5 句大者），measured: runtime.db 114 pages -> ceil(114*1.2)=137
        "runtime_pages_max": math.ceil(114 * 1.2),
        # 2026-12-24 真实网关 5 句（取第 4、5 句大者），measured: gateway_state.sqlite3 8 commits -> ceil(8*1.2)=10
        "gateway_commits_max": math.ceil(8 * 1.2),
        # 2026-12-24 真实网关 5 句（取第 4、5 句大者），measured: gateway_state.sqlite3 62 pages -> ceil(62*1.2)=75
        "gateway_pages_max": math.ceil(62 * 1.2),
        # 2026-12-24 真实网关首句（第 1 句），measured: 9 sqlite3.connect -> ceil(9*1.2)=11
        "first_turn_sqlite_connects_max": math.ceil(9 * 1.2),
        # 2026-12-24 真实网关热句（第 4、5 句），measured: 0 sqlite3.connect -> 强制 0
        "hot_turn_sqlite_connects_max": 0,
        # 2026-12-24 真实网关 5 句（第 4 句 756、第 5 句 755，取大 756），measured: 756 -> ceil(756*1.2)=908
        "hot_turn_os_calls_max": math.ceil(756 * 1.2),
    },
    "local": {
        # 2026-12-24 真实网关 5 句（取第 4、5 句大者），measured: runtime.db 14 commits -> ceil(14*1.2)=17
        "runtime_commits_max": math.ceil(14 * 1.2),
        # 2026-12-24 真实网关 5 句（取第 4、5 句大者），measured: runtime.db 114 pages -> ceil(114*1.2)=137
        "runtime_pages_max": math.ceil(114 * 1.2),
        # 2026-12-24 真实网关 5 句（取第 4、5 句大者），measured: gateway_state.sqlite3 8 commits -> ceil(8*1.2)=10
        "gateway_commits_max": math.ceil(8 * 1.2),
        # 2026-12-24 真实网关 5 句（取第 4、5 句大者），measured: gateway_state.sqlite3 60 pages -> ceil(60*1.2)=72
        "gateway_pages_max": math.ceil(60 * 1.2),
        # 2026-12-24 真实网关首句（第 1 句），measured: 2 sqlite3.connect -> ceil(2*1.2)=3
        "first_turn_sqlite_connects_max": math.ceil(2 * 1.2),
        # 2026-12-24 真实网关热句（第 4、5 句），measured: 0 sqlite3.connect -> 强制 0
        "hot_turn_sqlite_connects_max": 0,
        # 2026-12-24 真实网关 5 句（第 4 句 653、第 5 句 654，取大 654），measured: 654 -> ceil(654*1.2)=785
        "hot_turn_os_calls_max": math.ceil(654 * 1.2),
    },
}

# ---------------------------------------------------------------------------
# 防线 5：kept_files.FAMILIES 热句旧磁盘路径触碰的现有产品例外清单（每句上限次数）
# 任何不在下表里的家族/操作/调用点，或单句次数超限，立即判红。
# ---------------------------------------------------------------------------
_KEPT_LEGACY_KNOWN_EXCEPTIONS: dict[str, dict[tuple[str, str, str], int]] = {
    "feishu": {
        # turn_file_pack.py / turn_file_source.py 读取 user_context_bundle 时仍对旧磁盘路径做一次 stat 检查 mtime
        ("user_context_bundle", "stat", "turn_file_pack.py:read_packed_turn_files"): 1,
        ("user_context_bundle", "stat", "turn_file_source.py:mtime_ns"): 1,
        # recovery.py:_legacy_terminal_diagnostics (line 4485) 对 requests/done/<id>.chunks.jsonl 调 target.is_symlink() 触发 lstat
        ("gateway_chunk_done", "lstat", "recovery.py:_legacy_terminal_diagnostics"): 1,
    },
    "local": {
        # turn_file_pack.py / turn_file_source.py 读取 user_context_bundle 时仍对旧磁盘路径做一次 stat 检查 mtime
        ("user_context_bundle", "stat", "turn_file_pack.py:read_packed_turn_files"): 1,
        ("user_context_bundle", "stat", "turn_file_source.py:mtime_ns"): 1,
    },
}


# ---------------------------------------------------------------------------
# 5 条独立可跑的防回潮测试（每条分别覆盖飞书用户与本机用户）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_guard_1_leftover_files_within_allowlist(tmp_path: Path, user_kind: str) -> None:
    """防线 1：用户家目录和网关目录留下的每个文件都必须在硬编码白名单里。"""
    result = _run_five_gateway_turns(tmp_path / user_kind, user_kind=user_kind)

    allowed_user = _allowed_user_files(user_kind)
    unexpected_user = sorted(
        f"{raw} (norm={_normalize_rel_path(raw)})"
        for raw in result.user_files
        if _normalize_rel_path(raw) not in allowed_user
    )
    unexpected_gateway = sorted(
        raw for raw in result.gateway_files if raw not in _GATEWAY_ALLOWED_FILES
    )

    assert not unexpected_user and not unexpected_gateway, (
        f"[{user_kind}] 发现未登记的残留文件：\n"
        f"  用户家目录多余文件 ({len(unexpected_user)}): {unexpected_user}\n"
        f"  网关目录多余文件 ({len(unexpected_gateway)}): {unexpected_gateway}"
    )


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_guard_2_sqlite_wal_commits_and_pages_within_budget(
    tmp_path: Path, user_kind: str
) -> None:
    """防线 2：直接解析 -wal 帧头统计 runtime.db 与 gateway_state.sqlite3 的提交数和写入页数。"""
    result = _run_five_gateway_turns(tmp_path / user_kind, user_kind=user_kind)
    h4, h5 = result.hot_turns
    budget = _BUDGETS[user_kind]

    rt_commits = max(h4.runtime_commits, h5.runtime_commits)
    rt_pages = max(h4.runtime_pages, h5.runtime_pages)
    gw_commits = max(h4.gateway_commits, h5.gateway_commits)
    gw_pages = max(h4.gateway_pages, h5.gateway_pages)

    assert rt_commits <= budget["runtime_commits_max"], (
        f"[{user_kind}] runtime.db 热句提交数超限: "
        f"max={rt_commits} (t4={h4.runtime_commits}, t5={h5.runtime_commits}) "
        f"> 上限 {budget['runtime_commits_max']}"
    )
    assert rt_pages <= budget["runtime_pages_max"], (
        f"[{user_kind}] runtime.db 热句写入页数超限: "
        f"max={rt_pages} (t4={h4.runtime_pages}, t5={h5.runtime_pages}) "
        f"> 上限 {budget['runtime_pages_max']}"
    )
    assert gw_commits <= budget["gateway_commits_max"], (
        f"[{user_kind}] gateway_state.sqlite3 热句提交数超限: "
        f"max={gw_commits} (t4={h4.gateway_commits}, t5={h5.gateway_commits}) "
        f"> 上限 {budget['gateway_commits_max']}"
    )
    assert gw_pages <= budget["gateway_pages_max"], (
        f"[{user_kind}] gateway_state.sqlite3 热句写入页数超限: "
        f"max={gw_pages} (t4={h4.gateway_pages}, t5={h5.gateway_pages}) "
        f"> 上限 {budget['gateway_pages_max']}"
    )


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_guard_3_sqlite_connects_zero_hot_and_bounded_first(
    tmp_path: Path, user_kind: str
) -> None:
    """防线 3：sys.addaudithook 统计 sqlite3.connect，热句必须 0 次，首句在预算内。"""
    result = _run_five_gateway_turns(tmp_path / user_kind, user_kind=user_kind)
    first = result.first_turn
    h4, h5 = result.hot_turns
    budget = _BUDGETS[user_kind]

    assert first.sqlite_connects <= budget["first_turn_sqlite_connects_max"], (
        f"[{user_kind}] 首句新开 SQLite 连接数超限: "
        f"{first.sqlite_connects} > 上限 {budget['first_turn_sqlite_connects_max']}, "
        f"targets={first.sqlite_connect_targets}"
    )
    assert h4.sqlite_connects <= budget["hot_turn_sqlite_connects_max"], (
        f"[{user_kind}] 第 4 句（热句）不应新开 SQLite 连接: "
        f"got {h4.sqlite_connects}, targets={h4.sqlite_connect_targets}"
    )
    assert h5.sqlite_connects <= budget["hot_turn_sqlite_connects_max"], (
        f"[{user_kind}] 第 5 句（热句）不应新开 SQLite 连接: "
        f"got {h5.sqlite_connects}, targets={h5.sqlite_connect_targets}"
    )


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_guard_4_python_os_file_calls_within_budget(tmp_path: Path, user_kind: str) -> None:
    """防线 4：热句测试家目录内 os.* 文件调用总数在预算内，超限打印前 20 调用位置。"""
    result = _run_five_gateway_turns(tmp_path / user_kind, user_kind=user_kind)
    h4, h5 = result.hot_turns
    peak = h4 if h4.os_file_calls >= h5.os_file_calls else h5
    peak_turn = 4 if h4.os_file_calls >= h5.os_file_calls else 5
    budget = _BUDGETS[user_kind]["hot_turn_os_calls_max"]

    assert peak.os_file_calls <= budget, (
        f"[{user_kind}] 第 {peak_turn} 句（热句峰值）os.* 文件调用数超限: "
        f"{peak.os_file_calls} (t4={h4.os_file_calls}, t5={h5.os_file_calls}) > 上限 {budget}\n"
        f"按函数分布: {dict(peak.os_calls_by_func.most_common())}\n"
        f"前 20 调用位置（文件名:函数名:次数）:\n{_format_top_sites(peak.os_calls_by_site, 20)}"
    )


@pytest.mark.parametrize("user_kind", ["feishu", "local"])
def test_guard_5_kept_families_no_legacy_disk_touch_on_hot_turn(
    tmp_path: Path, user_kind: str
) -> None:
    """防线 5：kept_files.FAMILIES 登记小文件在热句中不得再对旧磁盘路径做 open/stat/lstat。"""
    result = _run_five_gateway_turns(tmp_path / user_kind, user_kind=user_kind)
    known = _KEPT_LEGACY_KNOWN_EXCEPTIONS[user_kind]

    violations: list[str] = []
    for turn_no, metrics in ((4, result.turn_metrics[3]), (5, result.turn_metrics[4])):
        for key, count in sorted(metrics.kept_legacy_touches.items()):
            allowed_count = known.get(key, 0)
            if count > allowed_count:
                family_name, op, site = key
                violations.append(
                    f"turn={turn_no} family={family_name} op={op} site={site} "
                    f"count={count} (allowed={allowed_count})"
                )

    assert not violations, (
        f"[{user_kind}] 热句中发现登记小文件触碰旧磁盘路径（超出已知例外）：\n"
        + "\n".join(f"  {v}" for v in violations)
    )
