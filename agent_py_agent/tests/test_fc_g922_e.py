"""g126 / 922-E: 会话 token 账（O16）进本人 runtime.db 验收测试。"""
from __future__ import annotations

import builtins
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import ModuleType

import pytest

from agent_py_agent.agent.common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.memory_archive import compact as archive_compact
from agent_py_agent.agent.memory_archive import tokens as archive_tokens
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.salvage import recover_runtime_database
from agent_py_agent.agent.runtime_db.schema import runtime_db_identity
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests._old_release_trees import release_1208

_TOKENS_1208_CORE = '''\
def materialize_session_token_ledger_json(root: str | Path, session_id: str) -> dict[str, Any]:
    """展开完整 JSON 账本，包含尚未导入的降级写入，保留原持久化数据。"""
    from ..common.nofollow_fs import open_readonly_file_beneath
    from ..io.sqlite_pool import open_budgeted_sqlite

    session_id = str(session_id)
    path = _token_ledger_path(root, session_id)
    database = path.with_suffix(".sqlite3")
    with locked_json_path(path):
        legacy = _read_token_ledger_json(path, session_id)
        try:
            os.close(open_readonly_file_beneath(database.parent, (database.name,)))
        except FileNotFoundError:
            return _full_legacy_token_ledger(legacy, session_id)
        uri = database.absolute().as_uri() + "?mode=ro"
        with closing(open_budgeted_sqlite(database, uri, uri=True)) as db, db:
            db.execute("BEGIN")
            if not db.execute("PRAGMA user_version").fetchone()[0]:
                return _full_legacy_token_ledger(legacy, session_id)
            summary = _read_token_summary(db, session_id)
            turns = [json.loads(payload) for (payload,) in db.execute(
                "SELECT payload FROM token_turns ORDER BY ordinal"
            )]
            if legacy != _token_projection(summary, turns[-1] if turns else None):
                for turn in _missing_token_turns(db, legacy):
                    _add_to_token_summary(summary, turn)
                    turns.append(turn)
            return {**summary, "turns": turns}
'''

_TOKENS_1208_COMMIT = '''\
def _commit_token_turn(path: Path, session_id: str, turn: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..common.nofollow_fs import open_private_lock_beneath_tightened
    from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
    from ..io.sqlite_pool import open_budgeted_sqlite

    database = path.with_suffix(".sqlite3")
    os.close(open_private_lock_beneath_tightened(database.parent, (database.name,)))
    uri = database.absolute().as_uri() + "?mode=rw"
    with closing(open_budgeted_sqlite(database, uri, uri=True)) as db, db:
        db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
        db.execute("PRAGMA synchronous=FULL")
        ready = db.execute("PRAGMA user_version").fetchone()[0]
        if not ready:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        db.execute("BEGIN IMMEDIATE")
        legacy = _read_token_ledger_json(path, session_id)
        if not ready:
            _migrate_token_ledger(db, _full_legacy_token_ledger(legacy, session_id))
        summary = _read_token_summary(db, session_id)
        original_count = summary["turn_count"]
        row = db.execute("SELECT payload FROM token_turns ORDER BY ordinal DESC LIMIT 1").fetchone()
        latest = json.loads(row[0]) if row is not None else None
        # 正常追加只核对两行读视图。1203 追加后才按原 turn_id 补录真实轮次。
        if ready and legacy != _token_projection(summary, latest):
            for missing in _missing_token_turns(db, legacy):
                _insert_token_turn(db, summary, missing)
                latest = missing
        # 旧账若已含重复 ID，原样保留历史和累计值，幂等重试固定命中第一条。
        previous = _first_token_total(db, turn["turn_id"])
        if previous is None:
            _insert_token_turn(db, summary, turn)
            latest = turn
            turn_total = turn["turn_total"]
        else:
            turn_total = int(previous[0])
        if summary["turn_count"] != original_count:
            db.execute("UPDATE token_summary SET turn_count = ?, cumulative_tokens = ?, created_at = ?",
                       (summary["turn_count"], str(summary["cumulative_tokens"]), summary["created_at"]))

    return turn_total, _token_projection(summary, latest)
'''


def _load_1208_tokens_module() -> ModuleType:
    # 每次都和 1208 原样源码逐字核对
    host_file = release_1208() / "agent_py_agent/agent/memory_archive/tokens.py"
    host_src = host_file.read_text(encoding="utf-8")
    assert _TOKENS_1208_CORE in host_src
    assert _TOKENS_1208_COMMIT in host_src
    header = """
from __future__ import annotations
import json, os
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from ..common.json_io import locked_json_path, write_private_text_file_if_changed_unlocked
from .tokens import (
    TurnTokenUsage,
    _TOKEN_CARRY_TURN_ID,
    _add_to_token_summary,
    _first_token_total,
    _full_legacy_token_ledger,
    _insert_token_turn,
    _is_token_carry,
    _migrate_token_ledger,
    _missing_token_turns,
    _read_token_summary,
    _token_ledger_path,
    _token_projection,
    _token_turn_row,
    _turn_total,
    token_ledger_dir,
)

def _read_token_ledger_json(path: Path, session_id: str) -> dict[str, Any]:
    from ..common.nofollow_fs import read_text_beneath
    content = read_text_beneath(path.parent, (path.name,))
    return json.loads(content) if content is not None else {}

def append_session_token_usage(root: str | Path, *, usage: TurnTokenUsage) -> dict[str, Any]:
    session_id = str(usage.session_id)
    path = _token_ledger_path(root, session_id)
    turn = {
        "turn_id": str(usage.turn_id),
        "created_at": str(usage.created_at),
        "input_tokens": max(0, int(usage.input_tokens)),
        "output_tokens": max(0, int(usage.output_tokens)),
        "tool_tokens": max(0, int(usage.tool_tokens)),
    }
    turn["turn_total"] = turn["input_tokens"] + turn["output_tokens"] + turn["tool_tokens"]
    with locked_json_path(path):
        turn_total, summary = _commit_token_turn(path, session_id, turn)
        write_private_text_file_if_changed_unlocked(
            path, json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True)
        )
    return {
        "path": str(path),
        "session_id": session_id,
        "turn_id": turn["turn_id"],
        "turn_total": turn_total,
        "cumulative_tokens": summary["cumulative_tokens"],
        "turn_count": summary["turn_count"],
    }
"""
    source = chr(10).join((header, _TOKENS_1208_CORE, _TOKENS_1208_COMMIT))
    mod = ModuleType("agent_py_agent.agent.memory_archive._tokens_1208")
    mod.__package__ = "agent_py_agent.agent.memory_archive"
    exec(compile(source, "1208:tokens.py", "exec"), vars(mod))
    return mod


@pytest.fixture(
    params=[
        "owners/local/main",
        "owners/providers/feishu/users/ou_fc126_tokens",
    ],
    ids=["tui", "feishu"],
)
def owner_root(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    root = tmp_path / "home" / Path(request.param)
    root.mkdir(parents=True, exist_ok=True)
    yield root
    kept_files.close_connections(root, scope="user")


def test_zero_new_files_locks_and_no_session_sqlite(owner_root: Path):
    r1 = archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("myagent", "turn-1", 120, 80, 50, "2026-12-23T01:00:00Z"),
    )
    r2 = archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("myagent", "turn-2", 200, 100, 0, "2026-12-23T01:01:00Z"),
    )
    r_other = archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("sub-sess", "turn-1", 40, 10, 0, "2026-12-23T01:02:00Z"),
    )
    assert (r1["turn_count"], r1["cumulative_tokens"]) == (1, 250)
    assert (r2["turn_count"], r2["cumulative_tokens"]) == (2, 550)
    assert (r_other["turn_count"], r_other["cumulative_tokens"]) == (1, 50)

    # 磁盘上不产生 memory_archive/tokens 目录、不产生任何 .sqlite3 / .json / .lock
    tok_dir = owner_root / "memory_archive" / "tokens"
    assert not tok_dir.exists()

    full_main = archive_tokens.materialize_session_token_ledger_json(owner_root, "myagent")
    assert full_main["turn_count"] == 2
    assert full_main["cumulative_tokens"] == 550
    assert [t["turn_id"] for t in full_main["turns"]] == ["turn-1", "turn-2"]

    plan = archive_compact.build_memory_compact_plan(
        owner_root, archive_compact.MemoryCompactPlanOptions(source_mode="historical")
    )
    assert plan["tokens"]["ledger_count"] == 2
    assert plan["tokens"]["cumulative_tokens"] == 600


def test_readonly_process_does_not_switch_legacy_session_sqlite(tmp_path: Path):
    owner = tmp_path / "home" / "owners" / "local" / "ro_user"
    tok_dir = owner / "memory_archive" / "tokens"
    tok_dir.mkdir(parents=True, exist_ok=True)
    db_file = tok_dir / "s1.sqlite3"
    with closing(sqlite3.connect(db_file)) as db, db:
        db.execute("CREATE TABLE token_turns (ordinal INTEGER PRIMARY KEY, turn_id TEXT NOT NULL, turn_total TEXT NOT NULL, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE token_summary (turn_count INTEGER NOT NULL, cumulative_tokens TEXT NOT NULL, created_at TEXT NOT NULL)")
        t1 = {"turn_id": "t1", "turn_total": 100, "created_at": "2026-12-01"}
        t2 = {"turn_id": "t2", "turn_total": 200, "created_at": "2026-12-02"}
        db.execute("INSERT INTO token_turns VALUES (1, 't1', '100', ?)", (json.dumps(t1),))
        db.execute("INSERT INTO token_turns VALUES (2, 't2', '200', ?)", (json.dumps(t2),))
        db.execute("INSERT INTO token_summary VALUES (2, '300', '2026-12-02')")
        db.execute("PRAGMA user_version=1")
    (tok_dir / "s1.json").write_text(json.dumps({
        "session_id": "s1",
        "turn_count": 2,
        "cumulative_tokens": 300,
        "created_at": "2026-12-02",
        "turns": [{"turn_id": "__sqlite_carry__", "synthetic_carry": True, "turn_total": 100}, t2],
    }), encoding="utf-8")

    with kept_files.writable_process_scope(False):
        full = archive_tokens.materialize_session_token_ledger_json(owner, "s1")
        assert full["cumulative_tokens"] == 300
        assert [t["turn_id"] for t in full["turns"]] == ["t1", "t2"]
        assert db_file.is_file() and (tok_dir / "s1.json").is_file()
        assert not (owner / "runtime.db").exists()


def test_token_ledger_call_budget_single_transaction(owner_root: Path, monkeypatch: pytest.MonkeyPatch):
    archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("myagent", "t-warm", 10, 10, 0, "2026-12-23T00:00:00Z"),
    )
    repo = RuntimeRepository(owner_root / "runtime.db")

    calls: list[str] = []
    real_open = builtins.open
    real_os_open = os.open
    real_stat = os.stat
    real_lstat = os.lstat
    real_scandir = os.scandir

    def wrap(name, fn):
        def wrapped(*a, **kw):
            target = str(a[0]) if a else ""
            if str(owner_root) in target:
                calls.append(f"{name}:{Path(target).name}")
            return fn(*a, **kw)
        return wrapped

    with sqlite_connection_scope(True):
        with repo._runtime_connection():
            pass
        _ = archive_tokens.materialize_session_token_ledger_json(owner_root, "myagent")
        # 预热本回合写连接
        archive_tokens.append_session_token_usage(
            owner_root,
            usage=archive_tokens.TurnTokenUsage("myagent", "t-warm2", 5, 5, 0, "2026-12-23T00:00:01Z"),
        )

        with monkeypatch.context() as mp:
            mp.setattr(builtins, "open", wrap("open", real_open))
            mp.setattr(os, "open", wrap("os.open", real_os_open))
            mp.setattr(os, "stat", wrap("stat", real_stat))
            mp.setattr(os, "lstat", wrap("lstat", real_lstat))
            mp.setattr(os, "scandir", wrap("scandir", real_scandir))

            # 同一回合内重复读取展开全账：0 次文件调用
            full = archive_tokens.materialize_session_token_ledger_json(owner_root, "myagent")
            assert full["turn_count"] == 2
            assert calls == [], f"expected 0 file calls on repeat materialize, got {calls}"

            # 单次回合收尾写账（tok_turns + tok_summary + kept_files JSON 同事务）：<= 3 次文件调用，0 个新文件
            receipt = archive_tokens.append_session_token_usage(
                owner_root,
                usage=archive_tokens.TurnTokenUsage("myagent", "t-turn3", 30, 20, 10, "2026-12-23T00:00:02Z"),
            )
            assert receipt["cumulative_tokens"] == 90
            assert len(calls) <= 3, f"expected <= 3 file calls for single-tx token write, got {calls}"


def test_crash_mid_switch_and_pitfalls_e1_e2_e3(owner_root: Path, monkeypatch: pytest.MonkeyPatch):
    tok_dir = owner_root / "memory_archive" / "tokens"
    tok_dir.mkdir(parents=True, exist_ok=True)
    huge_base = 10**30  # 坑②：远超 64 位整数上限的十进制总额
    dup_t1 = {"turn_id": "dup-id", "turn_total": 31, "created_at": "2026-12-01T01:00:00Z"}
    dup_t2 = {"turn_id": "dup-id", "turn_total": 43, "created_at": "2026-12-01T02:00:00Z"}
    huge_t3 = {"turn_id": "huge-3", "turn_total": huge_base, "created_at": "2026-12-01T03:00:00Z"}
    extra_1203 = {"turn_id": "extra-from-1203", "turn_total": 100, "created_at": "2026-12-01T04:00:00Z"}

    db_file = tok_dir / "s_legacy.sqlite3"
    with closing(sqlite3.connect(db_file)) as db, db:
        db.execute("CREATE TABLE token_turns (ordinal INTEGER PRIMARY KEY, turn_id TEXT NOT NULL, turn_total TEXT NOT NULL, payload TEXT NOT NULL)")
        db.execute("CREATE INDEX token_turn_by_id ON token_turns (turn_id, ordinal)")
        db.execute("CREATE TABLE token_summary (turn_count INTEGER NOT NULL, cumulative_tokens TEXT NOT NULL, created_at TEXT NOT NULL)")
        # 坑①：重复 turn_id 的两条历史 ordinal 1, 2
        db.execute("INSERT INTO token_turns VALUES (1, 'dup-id', '31', ?)", (json.dumps(dup_t1),))
        db.execute("INSERT INTO token_turns VALUES (2, 'dup-id', '43', ?)", (json.dumps(dup_t2),))
        db.execute("INSERT INTO token_turns VALUES (3, 'huge-3', ?, ?)", (str(huge_base), json.dumps(huge_t3)))
        db.execute("INSERT INTO token_summary VALUES (3, ?, '2026-12-01T03:00:00Z')", (str(74 + huge_base),))
        db.execute("PRAGMA user_version=1")

    # 模拟旧版 1203 在 JSON 上额外追加了一轮 extra-from-1203（含 synthetic_carry 行）
    (tok_dir / "s_legacy.json").write_text(json.dumps({
        "session_id": "s_legacy",
        "turn_count": 3,
        "cumulative_tokens": 74 + huge_base + 100,
        "turns": [
            {"turn_id": "__sqlite_carry__", "synthetic_carry": True, "turn_total": 74},
            huge_t3,
            extra_1203,
        ],
    }), encoding="utf-8")

    # 模拟强杀：在切换过程中（提交前 / 删文件前）子进程 os._exit(99)
    repo_root = Path(__file__).resolve().parents[2]
    for step in ("before_commit", "before_unlink"):
        code = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.memory_archive import tokens
from agent_py_agent.agent.user_space import kept_files

owner = Path(sys.argv[1])
step = sys.argv[2]
kept_files.declare_writable_process()
if step == "before_commit":
    orig = tokens._upsert_runtime_token_summary
    def boom(*a, **kw):
        orig(*a, **kw)
        os._exit(99)
    tokens._upsert_runtime_token_summary = boom
else:
    kept_files.OlderFiles.retire = lambda _self: os._exit(99)
tokens.materialize_session_token_ledger_json(owner, "s_legacy")
"""
        proc = subprocess.run([sys.executable, "-c", code, str(owner_root), step], cwd=repo_root, check=False)
        assert proc.returncode == 99

    # 恢复后完整读出：4 轮（carry 不算真实业务轮，重复 dup-id 两条均保留，10**30 精度无损，旧 .sqlite3 已清理）
    full = archive_tokens.materialize_session_token_ledger_json(owner_root, "s_legacy")
    assert not db_file.exists() and not (tok_dir / "s_legacy.json").exists()
    assert full["turn_count"] == 4
    assert full["cumulative_tokens"] == 74 + huge_base + 100
    assert [(t["turn_id"], t["turn_total"]) for t in full["turns"]] == [
        ("dup-id", 31),
        ("dup-id", 43),
        ("huge-3", huge_base),
        ("extra-from-1203", 100),
    ]

    # 坑① 幂等重试：传 dup-id 固定返回首条 31，不重复记账
    retry = archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("s_legacy", "dup-id", 999, 0, 0, "2026-12-23T05:00:00Z"),
    )
    assert retry["turn_total"] == 31
    assert retry["turn_count"] == 4
    assert retry["cumulative_tokens"] == 74 + huge_base + 100

    # 坑③：SQL 已提交而 JSON 投影发布失败时 SAVEPOINT 保留已提交轮次，重试同 turn_id 修复 JSON 且不重复计账
    json_path = tok_dir / "s_legacy.json"
    old_proj_bytes = kept_files.read(json_path)

    def fail_proj(*_a, **_kw):
        raise OSError("simulated projection error")

    with monkeypatch.context() as mp:
        mp.setattr(archive_tokens, "write_private_text_file_if_changed_unlocked", fail_proj)
        with pytest.raises(OSError, match="TOKEN_LEDGER_PROJECTION_FAILED"):
            archive_tokens.append_session_token_usage(
                owner_root,
                usage=archive_tokens.TurnTokenUsage("s_legacy", "turn-5", 25, 25, 0, "2026-12-23T06:00:00Z"),
            )
    assert kept_files.read(json_path) == old_proj_bytes
    repaired = archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("s_legacy", "turn-5", 25, 25, 0, "2026-12-23T06:00:00Z"),
    )
    assert repaired["turn_count"] == 5
    assert repaired["cumulative_tokens"] == 74 + huge_base + 150
    assert json.loads(kept_files.read(json_path))["cumulative_tokens"] == 74 + huge_base + 150


def test_export_1208_readback_append_and_reupgrade(owner_root: Path):
    from agent_py_agent.agent.user_space import fr_export_fc_e

    _ = _load_1208_tokens_module()  # 先和 1208 原样源码逐字核对
    huge_val = 10**25 + 7
    archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("myagent", "t1", huge_val, 0, 0, "2026-12-23T01:00:00Z"),
    )
    archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("myagent", "t2", 300, 200, 0, "2026-12-23T01:01:00Z"),
    )
    assert fr_export_fc_e.count_token_ledger_state(owner_root) == (1, 2)

    written = fr_export_fc_e.export_token_ledgers_to_1208(owner_root)
    assert len(written) == 2
    assert fr_export_fc_e.count_token_ledger_state(owner_root) == (0, 0)
    assert (owner_root / "memory_archive" / "tokens" / "myagent.sqlite3").is_file()
    assert (owner_root / "memory_archive" / "tokens" / "myagent.json").is_file()

    repo_root = Path(__file__).resolve().parents[2]
    sub_1208 = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_fc_g922_e import _load_1208_tokens_module

owner = Path(sys.argv[1])
tokens_1208 = _load_1208_tokens_module()
with kept_files.writable_process_scope(False):
    before = tokens_1208.materialize_session_token_ledger_json(owner, "myagent")
    added = tokens_1208.append_session_token_usage(
        owner,
        usage=tokens_1208.TurnTokenUsage("myagent", "t3-from-1208", 400, 100, 0, "2026-12-23T02:00:00Z"),
    )
    after = tokens_1208.materialize_session_token_ledger_json(owner, "myagent")
print(json.dumps({
    "before_ids": [t["turn_id"] for t in before["turns"]],
    "before_total": str(before["cumulative_tokens"]),
    "added_count": added["turn_count"],
    "after_ids": [t["turn_id"] for t in after["turns"]],
    "after_total": str(after["cumulative_tokens"]),
}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", sub_1208, str(owner_root)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["before_ids"] == ["t1", "t2"]
    assert int(out["before_total"]) == huge_val + 500
    assert out["added_count"] == 3
    assert out["after_ids"] == ["t1", "t2", "t3-from-1208"]
    assert int(out["after_total"]) == huge_val + 1000

    # 重新升级回当前版本：1208 期间写入的 t3-from-1208 自动并入 runtime.db 并删掉磁盘 .sqlite3/.json
    re_add = archive_tokens.append_session_token_usage(
        owner_root,
        usage=archive_tokens.TurnTokenUsage("myagent", "t4-reupgraded", 50, 50, 0, "2026-12-23T03:00:00Z"),
    )
    assert re_add["turn_count"] == 4
    assert re_add["cumulative_tokens"] == huge_val + 1100
    assert not (owner_root / "memory_archive" / "tokens" / "myagent.sqlite3").exists()
    assert not (owner_root / "memory_archive" / "tokens" / "myagent.json").exists()
    full_re = archive_tokens.materialize_session_token_ledger_json(owner_root, "myagent")
    assert [t["turn_id"] for t in full_re["turns"]] == ["t1", "t2", "t3-from-1208", "t4-reupgraded"]


def test_two_processes_concurrent_append_cas_conflict_and_salvage(owner_root: Path):
    repo_root = Path(__file__).resolve().parents[2]
    worker_code = """
import sys
from pathlib import Path
from agent_py_agent.agent.memory_archive import tokens
from agent_py_agent.agent.user_space import kept_files

kept_files.declare_writable_process()
owner = Path(sys.argv[1])
tag = sys.argv[2]
for i in range(5):
    tokens.append_session_token_usage(
        owner,
        usage=tokens.TurnTokenUsage("shared", f"{tag}-{i}", 10, 0, 0, "2026-12-23T04:00:00Z"),
    )
# 同时与另一进程争抢同一个幂等 turn_id
tokens.append_session_token_usage(
    owner,
    usage=tokens.TurnTokenUsage("shared", "common-turn", 25, 0, 0, "2026-12-23T04:01:00Z"),
)
kept_files.close_connections()
"""
    p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(owner_root), "p1"], cwd=repo_root)
    p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(owner_root), "p2"], cwd=repo_root)
    assert p1.wait(timeout=20) == 0
    assert p2.wait(timeout=20) == 0

    full = archive_tokens.materialize_session_token_ledger_json(owner_root, "shared")
    assert full["turn_count"] == 11
    assert full["cumulative_tokens"] == 10 * 10 + 25

    # 两个进程同时在 locked_json_path 修改该会话投影：后者触发 revision CAS BlockingIOError
    json_path = owner_root / "memory_archive" / "tokens" / "shared.json"
    with locked_json_path(json_path):
        cur = read_json_object_report(json_path).payload
        assert cur["turn_count"] == 11
        sub_edit = """
import sys
from pathlib import Path
from agent_py_agent.agent.common.json_io import locked_json_path, read_json_object_report, write_json_file_atomic_unlocked
from agent_py_agent.agent.user_space import kept_files

kept_files.declare_writable_process()
p = Path(sys.argv[1])
with locked_json_path(p):
    d = read_json_object_report(p).payload
    d["created_at"] = "2026-12-23T99:99:99Z"
    write_json_file_atomic_unlocked(p, d)
kept_files.close_connections()
"""
        subprocess.run([sys.executable, "-c", sub_edit, str(json_path)], cwd=repo_root, check=True)
        with pytest.raises(BlockingIOError):
            write_json_file_atomic_unlocked(json_path, cur)

    # runtime.db 损坏按 rowid 抢救后，tok_turns 与 tok_summary 完整幸存
    db_path = owner_root / "runtime.db"
    kept_files.close_connections(owner_root, scope="user")
    raw_conn = sqlite3.connect(db_path)
    try:
        raw_conn.execute("INSERT INTO tasks(task_id, owner_id, created_at, updated_at) VALUES ('tk2','u2',1.0,1.0)")
        raw_conn.commit()
        raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        idx_page = raw_conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE type='index' AND sql IS NOT NULL LIMIT 1"
        ).fetchone()[0]
        page_size = raw_conn.execute("PRAGMA page_size").fetchone()[0]
    finally:
        raw_conn.close()
    buf = bytearray(db_path.read_bytes())
    off = (int(idx_page) - 1) * int(page_size)
    buf[off:off + 64] = b"\xff" * 64
    db_path.write_bytes(bytes(buf))

    report = recover_runtime_database(db_path, expected_identity=runtime_db_identity(db_path))
    assert report["status"] in {"recovered", "healthy"}
    after_salvage = archive_tokens.materialize_session_token_ledger_json(owner_root, "shared")
    assert after_salvage["turn_count"] == 11
    assert after_salvage["cumulative_tokens"] == 125
