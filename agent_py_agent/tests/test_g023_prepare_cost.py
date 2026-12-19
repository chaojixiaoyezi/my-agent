from __future__ import annotations

import builtins
import copy
import io
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.execution import prepare_execution
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
    scheduler_tick_deadline,
)
from agent_py_agent.agent.scheduler.service import (
    _SCHEDULER_WAKE_REASON,
    SchedulerService,
    _wake_metadata,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

# 常数档位：小（10 作业、100 历史）vs 大（500 作业：20 在用 / 80 暂停 / 400 已删，30,000 历史）。
_SMALL_SCALE = {"active": 10, "paused": 0, "deleted": 0, "history": 100}
_LARGE_SCALE = {"active": 20, "paused": 80, "deleted": 400, "history": 30_000}

# 允许两档之间因数字位数/短 ID 差异产生的常数级字节波动（不含按作业/历史线性增长的成本）。
_CONSTANT_BYTES_SLACK = 4096


@dataclass
class PrepareCostCounts:
    sqlite_executes: int = 0
    open_calls: int = 0
    stat_calls: int = 0
    scandir_calls: int = 0
    bytes_read: int = 0
    bytes_written: int = 0
    sql_statements: list[str] = field(default_factory=list)


class _CountingCursor(sqlite3.Cursor):
    _counter: PrepareCostCounts

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        self._counter.sqlite_executes += 1
        self._counter.sql_statements.append(" ".join(str(sql).split()))
        return super().execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters: Any, /) -> sqlite3.Cursor:
        self._counter.sqlite_executes += 1
        self._counter.sql_statements.append(" ".join(str(sql).split()))
        return super().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        self._counter.sqlite_executes += 1
        self._counter.sql_statements.append(" ".join(str(sql_script).split()))
        return super().executescript(sql_script)


class _CountingConnection(sqlite3.Connection):
    _counter: PrepareCostCounts

    def cursor(self, factory: Any = None) -> sqlite3.Cursor:
        if factory is None:
            cursor = super().cursor(_CountingCursor)
            cursor._counter = self._counter
            return cursor
        return super().cursor(factory)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        cursor = self.cursor()
        return cursor.execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters: Any, /) -> sqlite3.Cursor:
        cursor = self.cursor()
        return cursor.executemany(sql, seq_of_parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        cursor = self.cursor()
        return cursor.executescript(sql_script)


class _CountingFileProxy:
    def __init__(self, inner: Any, counter: PrepareCostCounts) -> None:
        self._inner = inner
        self._counter = counter

    def _record_read(self, data: Any) -> Any:
        if isinstance(data, bytes):
            self._counter.bytes_read += len(data)
        elif isinstance(data, str):
            self._counter.bytes_read += len(data.encode("utf-8"))
        return data

    def read(self, *args: Any, **kwargs: Any) -> Any:
        return self._record_read(self._inner.read(*args, **kwargs))

    def readline(self, *args: Any, **kwargs: Any) -> Any:
        return self._record_read(self._inner.readline(*args, **kwargs))

    def readlines(self, *args: Any, **kwargs: Any) -> Any:
        lines = self._inner.readlines(*args, **kwargs)
        for line in lines:
            self._record_read(line)
        return lines

    def write(self, data: Any) -> Any:
        result = self._inner.write(data)
        if isinstance(data, (bytes, bytearray, memoryview)):
            self._counter.bytes_written += len(data)
        elif isinstance(data, str):
            self._counter.bytes_written += len(data.encode("utf-8"))
        return result

    def __iter__(self) -> _CountingFileProxy:
        return self

    def __next__(self) -> Any:
        return self._record_read(next(self._inner))

    def __enter__(self) -> _CountingFileProxy:
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        return self._inner.__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@contextmanager
def _count_io_and_sql(scope_root: Path):
    counts = PrepareCostCounts()
    raw_abs = os.path.abspath(os.fspath(scope_root))
    raw_real = os.path.realpath(os.fspath(scope_root))
    roots = tuple(dict.fromkeys((raw_real, raw_abs)))
    tracked_fds: set[int] = set()

    def _in_scope(target: Any, dir_fd: int | None = None) -> bool:
        if dir_fd is not None and dir_fd in tracked_fds:
            return True
        if isinstance(target, int):
            return target in tracked_fds
        if isinstance(target, bytes):
            try:
                target = os.fsdecode(target)
            except Exception:
                return False
        if isinstance(target, (str, os.PathLike)):
            text = os.fspath(target)
            if isinstance(text, bytes):
                text = os.fsdecode(text)
            if text.startswith("file:"):
                return any(root_str in text for root_str in roots)
            abs_path = os.path.abspath(text)
            return any(
                abs_path == root_str or abs_path.startswith(root_str + os.sep)
                for root_str in roots
            )
        return False

    orig_connect = sqlite3.connect
    orig_builtin_open = builtins.open
    orig_io_open = io.open
    orig_os_open = os.open
    orig_os_close = os.close
    orig_os_read = os.read
    orig_os_write = os.write
    orig_os_stat = os.stat
    orig_os_lstat = os.lstat
    orig_os_scandir = os.scandir

    def wrapped_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        in_scope = _in_scope(database)
        if in_scope:
            kwargs.setdefault("factory", _CountingConnection)
        conn = orig_connect(database, *args, **kwargs)
        if in_scope and isinstance(conn, _CountingConnection):
            conn._counter = counts
        return conn

    def wrapped_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        in_scope = _in_scope(file)
        if in_scope:
            counts.open_calls += 1
        handle = orig_builtin_open(file, *args, **kwargs)
        return _CountingFileProxy(handle, counts) if in_scope else handle

    def wrapped_os_open(path: Any, *args: Any, **kwargs: Any) -> int:
        dir_fd = kwargs.get("dir_fd")
        in_scope = _in_scope(path, dir_fd=dir_fd)
        fd = orig_os_open(path, *args, **kwargs)
        if in_scope:
            counts.open_calls += 1
            tracked_fds.add(fd)
        return fd

    def wrapped_os_close(fd: int) -> None:
        tracked_fds.discard(fd)
        orig_os_close(fd)

    def wrapped_os_read(fd: int, n: int) -> bytes:
        data = orig_os_read(fd, n)
        if fd in tracked_fds:
            counts.bytes_read += len(data)
        return data

    def wrapped_os_write(fd: int, data: Any) -> int:
        written = orig_os_write(fd, data)
        if fd in tracked_fds:
            counts.bytes_written += int(written)
        return written

    def wrapped_os_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        dir_fd = kwargs.get("dir_fd")
        if _in_scope(path, dir_fd=dir_fd):
            counts.stat_calls += 1
        return orig_os_stat(path, *args, **kwargs)

    def wrapped_os_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        dir_fd = kwargs.get("dir_fd")
        if _in_scope(path, dir_fd=dir_fd):
            counts.stat_calls += 1
        return orig_os_lstat(path, *args, **kwargs)

    def wrapped_os_scandir(path: Any = ".", *args: Any, **kwargs: Any) -> Any:
        if _in_scope(path):
            counts.scandir_calls += 1
        return orig_os_scandir(path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sqlite3, "connect", wrapped_connect)
        mp.setattr(builtins, "open", wrapped_open)
        if orig_io_open is not orig_builtin_open:
            mp.setattr(io, "open", wrapped_open)
        mp.setattr(os, "open", wrapped_os_open)
        mp.setattr(os, "close", wrapped_os_close)
        mp.setattr(os, "read", wrapped_os_read)
        mp.setattr(os, "write", wrapped_os_write)
        mp.setattr(os, "stat", wrapped_os_stat)
        mp.setattr(os, "lstat", wrapped_os_lstat)
        mp.setattr(os, "scandir", wrapped_os_scandir)
        yield counts


def _owner_identity(channel: str) -> tuple[OwnerIdentity, str, str]:
    if channel == "tui":
        return OwnerIdentity.local_main(), "cli", "local_user"
    if channel == "feishu":
        return OwnerIdentity.provider_user("feishu", "ou_g023"), "feishu", "ou_g023"
    raise ValueError(f"unsupported channel: {channel}")


def _populate_owner(
    root: Path,
    channel: str,
    *,
    active: int,
    paused: int,
    deleted: int,
    history: int,
) -> tuple[SchedulerService, SchedulerRepository, ConversationStore, Any]:
    identity, thread_channel, user_id = _owner_identity(channel)
    base = ensure_my_agent_home(root / "home")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.get_or_create(
        {
            "channel": thread_channel,
            "channel_conversation_id": f"chat-{channel}",
            "channel_user_id": user_id,
            "canonical_user_id": user_id,
            "now": 900,
        }
    )

    # 在独立临时模板目录生成合法 schema 样本，再写入目标 owner 的 store.json 与 history.jsonl。
    tpl_base = ensure_my_agent_home(root / "_tpl")
    tpl_home = home_paths_with_owner(tpl_base, ensure_owner_home(tpl_base.root, identity))
    setup_repo = SchedulerRepository(
        tpl_home.owner_scheduler_dir,
        owner_provider=home.owner_provider,
        owner_kind=home.owner_kind,
        owner_id=home.owner_id,
        conversation_store=store,
    )

    due_job = setup_repo.create_job(
        SchedulerJobCreateRequest(
            name="due-target",
            prompt="run due target",
            thread_id=thread.thread_id,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 1000, "timezone": "UTC"},
            execution={"mode": "followup"},
            now=900,
        )
    )[0]
    future_template = setup_repo.create_job(
        SchedulerJobCreateRequest(
            name="active-template",
            prompt="future active job",
            thread_id=thread.thread_id,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 9000, "timezone": "UTC"},
            execution={"mode": "followup"},
            now=900,
        )
    )[0]
    paused_template = setup_repo.create_job(
        SchedulerJobCreateRequest(
            name="paused-template",
            prompt="paused job",
            thread_id=thread.thread_id,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 9000, "timezone": "UTC"},
            execution={"mode": "followup"},
            now=900,
        )
    )[0]
    setup_repo.pause_job(
        paused_template["job_id"],
        expected_version=paused_template["version"],
        now=910,
    )
    deleted_template = setup_repo.create_job(
        SchedulerJobCreateRequest(
            name="deleted-template",
            prompt="deleted job",
            thread_id=thread.thread_id,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 9000, "timezone": "UTC"},
            execution={"mode": "followup"},
            now=900,
        )
    )[0]
    setup_repo.delete_job(
        deleted_template["job_id"],
        expected_version=deleted_template["version"],
        now=920,
    )

    # 用真实 finish_run 生成一条合法终态历史行，作为克隆 100 / 30,000 条历史的模板。
    history_seed_job = setup_repo.create_job(
        SchedulerJobCreateRequest(
            name="history-seed",
            prompt="seed terminal history row",
            thread_id=thread.thread_id,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 800, "timezone": "UTC"},
            execution={"mode": "followup"},
            now=750,
        )
    )[0]
    seed_run = setup_repo.reserve_due_runs(now=800)[0]
    seed_claim = setup_repo.claim_run(seed_run["run_id"], lease_seconds=60, now=801)
    setup_repo.mark_run_running(seed_run["run_id"], seed_claim["claim_id"], now=802)
    setup_repo.finish_run(
        seed_run["run_id"],
        seed_claim["claim_id"],
        SchedulerRunFinish(status="done", now=803),
    )
    history_template = json.loads(
        setup_repo.history_path.read_text(encoding="utf-8").splitlines()[0]
    )
    setup_repo.delete_job(
        history_seed_job["job_id"],
        expected_version=setup_repo.get_job(history_seed_job["job_id"])["version"],
        now=850,
    )

    payload = json.loads(setup_repo.store_path.read_text(encoding="utf-8"))
    due_raw = payload["jobs"][due_job["job_id"]]
    active_raw = payload["jobs"][future_template["job_id"]]
    paused_raw = payload["jobs"][paused_template["job_id"]]
    deleted_raw = payload["jobs"][deleted_template["job_id"]]

    jobs: dict[str, dict[str, Any]] = {due_raw["job_id"]: due_raw}
    seq = 1

    def _clone(template: dict[str, Any], prefix: str) -> None:
        nonlocal seq
        job_id = f"job_00000000000040008000{seq:012x}"
        row = copy.deepcopy(template)
        row["job_id"] = job_id
        row["alias"] = f"{prefix}{seq}"
        row["name"] = f"{prefix}-{seq}"
        jobs[job_id] = row
        seq += 1

    for _ in range(max(active - 1, 0)):
        _clone(active_raw, "act")
    for _ in range(paused):
        _clone(paused_raw, "pau")
    for _ in range(deleted):
        _clone(deleted_raw, "del")

    payload["jobs"] = jobs
    home.owner_scheduler_dir.mkdir(parents=True, exist_ok=True)
    (home.owner_scheduler_dir / "store.json").write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    if history > 0:
        template_row = copy.deepcopy(history_template)
        template_row["job_id"] = due_raw["job_id"]
        lines = []
        for idx in range(history):
            template_row["run_id"] = f"srun_00000000000040008000{idx:012x}"
            template_row["scheduled_for"] = 500 + idx
            template_row["created_at"] = 500 + idx
            template_row["ended_at"] = 501 + idx
            lines.append(json.dumps(template_row, ensure_ascii=False, sort_keys=True))
        (home.owner_scheduler_dir / "history.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )

    # 模拟网关调度主循环进入 prepare 前的稳态：初始化仓库、历史索引追平、reserve_due_runs、admit_run_dispatch。
    repo = SchedulerRepository(
        home.owner_scheduler_dir,
        owner_provider=home.owner_provider,
        owner_kind=home.owner_kind,
        owner_id=home.owner_id,
        conversation_store=store,
    )
    if history > 0:
        while not repo._history_index.backfill(
            max_rows=50_000, max_bytes=64 * 1024 * 1024
        )["complete"]:
            pass
    service = SchedulerService(
        repo,
        conversation_store=store,
        cancellation_handler=lambda run: None,
    )
    reserved = repo.reserve_due_runs(now=1000)
    assert len(reserved) == 1
    with scheduler_tick_deadline(time.monotonic() + 60.0):
        admitted = repo.admit_run_dispatch(
            reserved[0]["run_id"],
            now=1000,
            expected_queued=reserved[0],
        )
    assert admitted.run is not None and admitted.job is not None
    return service, repo, store, admitted


def _run_prepare_execution(
    root: Path,
    channel: str,
    scale: dict[str, int],
) -> PrepareCostCounts:
    service, _repo, _store, admitted = _populate_owner(root, channel, **scale)
    try:
        with _count_io_and_sql(root / "home") as counts:
            with scheduler_tick_deadline(time.monotonic() + 60.0):
                prepared = prepare_execution(
                    service,
                    admitted.run,
                    now=1000,
                    admitted_job=admitted.job,
                )
        assert prepared is not None
        return counts
    finally:
        service.monitor_pool.shutdown()


def _run_full_prepare_stage(
    root: Path,
    channel: str,
    scale: dict[str, int],
) -> PrepareCostCounts:
    service, repo, store, admitted = _populate_owner(root, channel, **scale)
    try:
        with _count_io_and_sql(root / "home") as counts:
            with scheduler_tick_deadline(time.monotonic() + 60.0):
                prepared = prepare_execution(
                    service,
                    admitted.run,
                    now=1000,
                    admitted_job=admitted.job,
                )
                assert prepared is not None
                wake_key = f"scheduler-run:{prepared['run_id']}"
                signal = store.wakes.raise_signal(
                    {
                        "thread_id": str(prepared["thread_id"]),
                        "root_task_id": str(prepared["run_id"]),
                        "urgency": "normal",
                        "reason": _SCHEDULER_WAKE_REASON,
                        "summary": f"Scheduled job is ready: {prepared['name']}",
                        "dedupe_key": wake_key,
                        "metadata": _wake_metadata({**prepared, "skill_refs": []}),
                        "now": 1000,
                    }
                )
                wake_id = str(getattr(signal, "wake_signal_id", "") or "")
                assert wake_id
                repo.attach_wake_signal(str(prepared["run_id"]), wake_id)
        active = repo.get_active_run(str(prepared["run_id"]))
        assert active is not None and active.get("wake_signal_id") == wake_id
        return counts
    finally:
        service.monitor_pool.shutdown()


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_g023_prepare_execution_cost_constant_across_scale(
    tmp_path: Path,
    channel: str,
) -> None:
    small = _run_prepare_execution(tmp_path / f"{channel}_small", channel, _SMALL_SCALE)
    large = _run_prepare_execution(tmp_path / f"{channel}_large", channel, _LARGE_SCALE)

    assert large.sqlite_executes == small.sqlite_executes, (
        f"[{channel}] prepare_execution sqlite executes grew: small={small.sqlite_executes}, large={large.sqlite_executes}"
    )
    assert large.open_calls == small.open_calls, (
        f"[{channel}] prepare_execution open calls grew: small={small.open_calls}, large={large.open_calls}"
    )
    assert large.stat_calls == small.stat_calls, (
        f"[{channel}] prepare_execution stat calls grew: small={small.stat_calls}, large={large.stat_calls}"
    )
    assert large.scandir_calls == small.scandir_calls, (
        f"[{channel}] prepare_execution scandir calls grew: small={small.scandir_calls}, large={large.scandir_calls}"
    )
    assert large.bytes_read <= small.bytes_read + _CONSTANT_BYTES_SLACK, (
        f"[{channel}] prepare_execution bytes_read grew with scale: "
        f"small={small.bytes_read} B, large={large.bytes_read} B "
        f"(ratio={large.bytes_read / max(small.bytes_read, 1):.1f}x)"
    )


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_g023_prepare_stage_full_cost_constant_across_scale(
    tmp_path: Path,
    channel: str,
) -> None:
    small = _run_full_prepare_stage(tmp_path / f"{channel}_small", channel, _SMALL_SCALE)
    large = _run_full_prepare_stage(tmp_path / f"{channel}_large", channel, _LARGE_SCALE)

    assert large.sqlite_executes == small.sqlite_executes, (
        f"[{channel}] prepare stage sqlite executes grew: small={small.sqlite_executes}, large={large.sqlite_executes}"
    )
    assert large.open_calls == small.open_calls, (
        f"[{channel}] prepare stage open calls grew: small={small.open_calls}, large={large.open_calls}"
    )
    assert large.stat_calls == small.stat_calls, (
        f"[{channel}] prepare stage stat calls grew: small={small.stat_calls}, large={large.stat_calls}"
    )
    assert large.scandir_calls == small.scandir_calls, (
        f"[{channel}] prepare stage scandir calls grew: small={small.scandir_calls}, large={large.scandir_calls}"
    )
    assert large.bytes_read <= small.bytes_read + _CONSTANT_BYTES_SLACK, (
        f"[{channel}] prepare stage bytes_read grew with scale: "
        f"small={small.bytes_read} B, large={large.bytes_read} B "
        f"(ratio={large.bytes_read / max(small.bytes_read, 1):.1f}x)"
    )
