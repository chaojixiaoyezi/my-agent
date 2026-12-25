"""P1-01-COLD：私有发行离线升级冷 owner runtime.db 代际接管与跨版本封门回归测试。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS
from agent_py_agent.agent.runtime_db import offline_generation_adoption as adoption
from agent_py_agent.agent.runtime_db import schema as rt_schema
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)
from agent_py_agent.tests.test_private_release import _bundle
from scripts.private_release import installer

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UNFENCED_7E9_SHA = "7e9ce4b0bf716b2660b1253172584999dd9cc531"
_LEGACY_3DB_SHA = "3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c"
_ROLLBACK_SRC = Path(os.environ.get("MY_AGENT_ROLLBACK_SRC", "/private/tmp/upgrade_probe_astra/old_src"))
_UNFENCED_SRC = Path(os.environ.get("MY_AGENT_UNFENCED_SRC", "")) if os.environ.get("MY_AGENT_UNFENCED_SRC") else None

_BIG_OUTPUT = "W2冷owner验收-" * 900  # > 4,000 chars -> externalized
_INLINE_OUTPUT = "inline-only-ok"
_REDACTED_INPUT = {"path": "/workspace/cold.txt", "mode": "write"}
_ENVELOPE = {
    "schema": "synthetic.v1",
    "items": list(range(64)),
    "status": "settled",
    "redacted_input": dict(_REDACTED_INPUT),
}


def _git_commit_available(sha: str) -> bool:
    if not (_REPO_ROOT / ".git").exists():
        return False
    res = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(_REPO_ROOT), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return res.returncode == 0


def _extract_git_archive(sha: str, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(_REPO_ROOT), "archive", "--format=tar", sha],
        capture_output=True,
        timeout=60,
        check=True,
    )
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
        archive.extractall(dest, filter="data")
    return dest


@pytest.fixture(scope="module")
def unfenced_7e9_src(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if _UNFENCED_SRC is not None and (_UNFENCED_SRC / "agent_py_agent").is_dir():
        return _UNFENCED_SRC
    if not _git_commit_available(_UNFENCED_7E9_SHA):
        pytest.skip(f"7e9ce4b0b source commit not available in {_REPO_ROOT}")
    return _extract_git_archive(_UNFENCED_7E9_SHA, tmp_path_factory.mktemp("src_7e9"))


@pytest.fixture(scope="module")
def legacy_3db_src(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if (_ROLLBACK_SRC / "agent_py_agent").is_dir():
        return _ROLLBACK_SRC
    if not _git_commit_available(_LEGACY_3DB_SHA):
        pytest.skip(f"3db9d1300 legacy export not available at {_ROLLBACK_SRC}")
    return _extract_git_archive(_LEGACY_3DB_SHA, tmp_path_factory.mktemp("src_3db"))


def _subproc_env(isolated_dir: Path, source_root: Path) -> dict[str, str]:
    isolated_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = isolated_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHON_GIL", "HOME", "MY_AGENT_HOME", "TMPDIR"}
    }
    env["PYTHONPATH"] = str(source_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOME"] = str(isolated_dir)
    env["MY_AGENT_HOME"] = str(isolated_dir)
    env["TMPDIR"] = str(tmp_dir)
    return env


def _run_in_source(source_root: Path, script: str, *args: str, work_dir: Path) -> dict:
    py_args = [sys.executable, "-B"]
    if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled():
        py_args.extend(["-X", "gil=0"])
    proc = subprocess.run(
        [*py_args, "-c", script, str(source_root), *args],
        env=_subproc_env(work_dir, source_root),
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _seed_owner_with_source(source_root: Path, owner_home: Path, *, externalized: bool, work_dir: Path) -> dict:
    script = """
import hashlib, json, sys
from pathlib import Path

src_root = Path(sys.argv[1]).resolve()
sys.path[:] = [
    p for p in sys.path
    if p not in ("", ".") and not ((Path(p).resolve() / "agent_py_agent").is_dir() and Path(p).resolve() != src_root)
]
sys.path.insert(0, str(src_root))

import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(src_root), agent_py_agent.__file__

from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)

owner_home = Path(sys.argv[2])
externalized = sys.argv[3] == "1"
owner_home.mkdir(parents=True, exist_ok=True)
repo = RuntimeRepository(owner_home / "runtime.db")
chain = repo.record_run_creation(
    owner_id="owner-cold",
    goal="cold-owner-seed",
    conversation_task_id="task-cold",
    thread_id="thread-cold",
    run_id="run-cold",
    role="assistant",
)
attempt_id = str(chain["attempt_id"])
store = ManagedOperationStore(repo)

ops = [("op-ok", True), ("op-fail", False)] if externalized else [("op-inline", True)]
seeded = {}
for op_id, ok_flag in ops:
    body = (("W2冷owner-" + op_id + " ") * 900) if externalized else "inline-only-ok"
    res = execute_tool_operation(ToolOperationExecutionRequest(
        store=store,
        store_required=True,
        owner_id="owner-cold",
        run_id="run-cold",
        task_id="task-cold",
        operation_id=op_id,
        tool_name="synthetic_write",
        args_hash=f"args-{op_id}",
        idempotency_key=f"key-{op_id}",
        idempotency_scope="operation",
        idempotency_namespace="ns-cold",
        timeout_seconds=30,
        invoke=lambda b=body, s=ok_flag, oid=op_id: ToolHandlerOutcome(
            "synthetic_write",
            s,
            b,
            error_code="" if s else "SYNTHETIC_FAIL",
            effect_outcome="" if s else "failed",
            effect_source_ref="test://" + oid,
            result_envelope={"rows": list(range(32)), "op": oid} if externalized else {"op": oid},
        ),
        attempt_id=attempt_id,
        redacted_input={"name": op_id},
    ))
    seeded[op_id] = {
        "ok": res.ok,
        "output_len": len(res.output),
        "output_sha256": hashlib.sha256(res.output.encode("utf-8")).hexdigest(),
    }

print(json.dumps({"attempt_id": attempt_id, "ops": seeded}, ensure_ascii=False))
"""
    return _run_in_source(source_root, script, str(owner_home), "1" if externalized else "0", work_dir=work_dir)


def _probe_legacy_3db(
    legacy_root: Path,
    owner_home: Path,
    attempt_id: str,
    op_id: str,
    *,
    action: str,
    mode: str,
    work_dir: Path,
) -> dict:
    script = """
import hashlib, json, sys
from pathlib import Path

src_root = Path(sys.argv[1]).resolve()
sys.path[:] = [
    p for p in sys.path
    if p not in ("", ".") and not ((Path(p).resolve() / "agent_py_agent").is_dir() and Path(p).resolve() != src_root)
]
sys.path.insert(0, str(src_root))

import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(src_root), agent_py_agent.__file__

from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)

owner_home = Path(sys.argv[2])
attempt_id = sys.argv[3]
op_id = sys.argv[4]
action = sys.argv[5]
mode = sys.argv[6]

handler_calls = 0
def never_run():
    global handler_calls
    handler_calls += 1
    return ToolHandlerOutcome("synthetic_write", True, "unexpected")

try:
    if mode == "ro":
        repo = RuntimeRepository(owner_home / "runtime.db", read_only=True)
    elif mode == "existing_only":
        repo = RuntimeRepository(owner_home / "runtime.db", existing_only=True)
    else:
        repo = RuntimeRepository(owner_home / "runtime.db")
    store = ManagedOperationStore(repo)
    if action == "read":
        rec = store.get_tool_operation(owner_id="owner-cold", run_id="run-cold", operation_id=op_id)
        out_text = "" if rec is None else str(rec.result.get("output") or "")
        print(json.dumps({
            "kind": "ok",
            "found": rec is not None,
            "output_len": len(out_text),
            "output_sha256": hashlib.sha256(out_text.encode("utf-8")).hexdigest(),
            "handler_calls": handler_calls,
        }))
    else:
        out = execute_tool_operation(ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-cold",
            run_id="run-cold",
            task_id="task-cold",
            operation_id=op_id,
            tool_name="synthetic_write",
            args_hash=f"args-{op_id}",
            idempotency_key=f"key-{op_id}",
            idempotency_scope="operation",
            idempotency_namespace="ns-cold",
            timeout_seconds=30,
            invoke=never_run,
            attempt_id=attempt_id,
            redacted_input={"name": op_id},
        ))
        print(json.dumps({
            "kind": "replay_result",
            "ok": out.ok,
            "error_code": out.error_code,
            "output": out.output,
            "output_sha256": hashlib.sha256(out.output.encode("utf-8")).hexdigest(),
            "result_envelope": out.result_envelope,
            "handler_executed": out.handler_executed,
            "handler_calls": handler_calls,
        }, ensure_ascii=False))
except BaseException as exc:
    print(json.dumps({
        "kind": "error",
        "exc_type": type(exc).__name__,
        "code": getattr(exc, "code", ""),
        "detail": str(exc)[:280],
        "handler_calls": handler_calls,
    }, ensure_ascii=False))
"""
    return _run_in_source(legacy_root, script, str(owner_home), attempt_id, op_id, action, mode, work_dir=work_dir)


def _metadata(db_path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return dict(conn.execute("SELECT key, value FROM metadata").fetchall())


def _blob_count(db_path: Path) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM tool_operation_result_blobs").fetchone()[0])


def _seed_local_externalized_owner(owner_home: Path, *, prior_header: str | None = None) -> tuple[str, dict[str, str]]:
    owner_home.mkdir(parents=True, exist_ok=True)
    repo = RuntimeRepository(owner_home / "runtime.db")
    chain = repo.record_run_creation(
        owner_id="owner-r1",
        goal="offline-adoption-test",
        conversation_task_id="task-r1",
        thread_id="thread-r1",
        run_id="run-r1",
        role="assistant",
    )
    attempt_id = str(chain["attempt_id"])
    store = ManagedOperationStore(repo)
    res = execute_tool_operation(
        ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-r1",
            run_id="run-r1",
            task_id="task-r1",
            operation_id="op-ext",
            tool_name="synthetic_write",
            args_hash="args-op-ext",
            idempotency_key="key-op-ext",
            idempotency_scope="operation",
            idempotency_namespace="ns-r1",
            timeout_seconds=30,
            invoke=lambda: ToolHandlerOutcome(
                "synthetic_write",
                True,
                _BIG_OUTPUT,
                result_envelope=dict(_ENVELOPE),
            ),
            attempt_id=attempt_id,
            redacted_input=dict(_REDACTED_INPUT),
        )
    )
    assert res.ok is True
    # 还原为未打标 7e9 形态（含可选 prior_header='0'/'1' 或 absent）
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute(
            "DELETE FROM metadata WHERE key IN ('schema_generation', ?, ?)",
            (rt_schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, rt_schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY),
        )
        if prior_header is not None:
            conn.execute("INSERT INTO metadata(key, value) VALUES('schema_generation', ?)", (prior_header,))
        conn.commit()
    return attempt_id, {"output_sha256": hashlib.sha256(res.output.encode("utf-8")).hexdigest()}


def _seed_local_inline_owner(owner_home: Path, *, header: str | None = None) -> str:
    owner_home.mkdir(parents=True, exist_ok=True)
    repo = RuntimeRepository(owner_home / "runtime.db")
    chain = repo.record_run_creation(
        owner_id="owner-inline",
        goal="inline-test",
        conversation_task_id="task-inline",
        thread_id="thread-inline",
        run_id="run-inline",
        role="assistant",
    )
    attempt_id = str(chain["attempt_id"])
    store = ManagedOperationStore(repo)
    res = execute_tool_operation(
        ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-inline",
            run_id="run-inline",
            task_id="task-inline",
            operation_id="op-inline",
            tool_name="synthetic_write",
            args_hash="args-op-inline",
            idempotency_key="key-op-inline",
            idempotency_scope="operation",
            idempotency_namespace="ns-inline",
            timeout_seconds=30,
            invoke=lambda: ToolHandlerOutcome("synthetic_write", True, _INLINE_OUTPUT),
            attempt_id=attempt_id,
        )
    )
    assert res.ok is True
    if header is not None:
        with closing(sqlite3.connect(repo.db_path)) as conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_generation', ?)", (header,))
            conn.commit()
    return attempt_id


def test_cross_version_7e9_cold_owners_fenced_before_current_and_rejected_by_3db9d1300(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unfenced_7e9_src: Path, legacy_3db_src: Path
) -> None:
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "bundle-pre", "wave2-pre"), prefix)

    # 覆盖多类 owner：local user、provider user、provider group、inline-only 对照、空库、缺库 owner
    alice_home = prefix / "data/owners/local/alice"
    cold_user_home = prefix / "data/owners/providers/feishu/users/cold-u1"
    cold_group_home = prefix / "data/owners/providers/feishu/groups/cold-g1"
    inline_home = prefix / "data/owners/providers/test/users/inline-only"
    empty_home = prefix / "data/owners/local/bob"
    missing_home = prefix / "data/owners/local/charlie"
    missing_home.mkdir(parents=True, exist_ok=True)
    RuntimeRepository(empty_home / "runtime.db")

    seed_alice = _seed_owner_with_source(
        unfenced_7e9_src, alice_home, externalized=True, work_dir=tmp_path / "box_alice"
    )
    seed_cold_u1 = _seed_owner_with_source(
        unfenced_7e9_src, cold_user_home, externalized=True, work_dir=tmp_path / "box_u1"
    )
    seed_cold_g1 = _seed_owner_with_source(
        unfenced_7e9_src, cold_group_home, externalized=True, work_dir=tmp_path / "box_g1"
    )
    seed_inline = _seed_owner_with_source(
        unfenced_7e9_src, inline_home, externalized=False, work_dir=tmp_path / "box_inline"
    )

    # 确认 7e9ce4b0b 确实写了外置引用且没有代际头
    for home in (alice_home, cold_user_home, cold_group_home):
        assert _blob_count(home / "runtime.db") == 2
        assert "schema_generation" not in _metadata(home / "runtime.db")
    assert _blob_count(inline_home / "runtime.db") == 0
    assert "schema_generation" not in _metadata(inline_home / "runtime.db")

    # 模拟冷 owner 有显式 prior='1' 的情形（cold-g1）
    with closing(sqlite3.connect(cold_group_home / "runtime.db")) as conn:
        conn.execute("INSERT INTO metadata(key, value) VALUES('schema_generation', '1')")
        conn.commit()

    # 正式安装切换至候选版本
    result = installer.install(_bundle(tmp_path / "bundle-e5", "wave2-e5"), prefix)
    assert (prefix / "current").resolve() == prefix / "releases/wave2-e5"
    receipt = result["runtime_db_generation_adoption"]
    assert receipt["state"] == "completed"
    assert receipt["effect_outcome"] == "committed"
    assert receipt["counts"]["adopted"] == 3
    assert receipt["counts"]["refused"] == 0

    by_owner = {row["owner"]: row for row in receipt["owners"]}
    assert by_owner["local/alice"]["status"] == "adopted"
    assert by_owner["local/alice"]["prior_generation"] == "absent"
    assert by_owner["local/alice"]["generation"] == 2
    assert by_owner["providers/feishu/users/cold-u1"]["status"] == "adopted"
    assert by_owner["providers/feishu/groups/cold-g1"]["status"] == "adopted"
    assert by_owner["providers/feishu/groups/cold-g1"]["prior_generation"] == "1"
    assert by_owner["providers/test/users/inline-only"]["status"] == "verified"
    assert by_owner["providers/test/users/inline-only"]["effect_outcome"] == "not_started"
    assert by_owner["local/bob"]["status"] == "verified"
    assert by_owner["local/bob"]["effect_outcome"] == "not_started"
    assert by_owner["local/charlie"]["status"] == "missing"

    # 验证冷 owner 在零业务写的情况下，空库与纯内联库保持原格式（无 schema_generation）
    assert "schema_generation" not in _metadata(inline_home / "runtime.db")
    assert "schema_generation" not in _metadata(empty_home / "runtime.db")

    # 候选版只读历史读取冷 owner 完整还原原文，且不依赖读时写盘
    ro_store = ManagedOperationStore(RuntimeRepository(cold_user_home / "runtime.db", read_only=True))
    rec = ro_store.get_tool_operation(owner_id="owner-cold", run_id="run-cold", operation_id="op-ok")
    assert rec is not None
    assert len(rec.result["output"]) == seed_cold_u1["ops"]["op-ok"]["output_len"]
    assert hashlib.sha256(rec.result["output"].encode("utf-8")).hexdigest() == seed_cold_u1["ops"]["op-ok"]["output_sha256"]

    # 直接用原装 3db9d1300 分别测试读和重放：必须结构化拒绝且 handler 0 次
    for label, home, seed in (
        ("alice", alice_home, seed_alice),
        ("cold_u1", cold_user_home, seed_cold_u1),
        ("cold_g1", cold_group_home, seed_cold_g1),
    ):
        for mode in ("rw", "ro"):
            read_res = _probe_legacy_3db(
                legacy_3db_src,
                home,
                seed["attempt_id"],
                "op-ok",
                action="read",
                mode=mode,
                work_dir=tmp_path / f"legacy_read_{label}_{mode}",
            )
            assert read_res["kind"] == "error"
            assert read_res["code"] == "STORE_SCHEMA_NEWER"
            assert read_res["handler_calls"] == 0

        replay_rw = _probe_legacy_3db(
            legacy_3db_src,
            home,
            seed["attempt_id"],
            "op-ok",
            action="replay",
            mode="rw",
            work_dir=tmp_path / f"legacy_replay_rw_{label}",
        )
        assert replay_rw["kind"] == "error"
        assert replay_rw["code"] == "STORE_SCHEMA_NEWER"
        assert replay_rw["handler_calls"] == 0

        replay_ex = _probe_legacy_3db(
            legacy_3db_src,
            home,
            seed["attempt_id"],
            "op-ok",
            action="replay",
            mode="existing_only",
            work_dir=tmp_path / f"legacy_replay_ex_{label}",
        )
        assert replay_ex["kind"] == "replay_result"
        assert replay_ex["ok"] is False
        assert replay_ex["handler_executed"] is False
        assert replay_ex["handler_calls"] == 0
        assert replay_ex["error_code"] == "TOOL_OPERATION_STORE_UNAVAILABLE"
        assert (
            replay_ex["result_envelope"]["tool_operation"]["diagnostic"] == "StoreSchemaNewerError"
            or "STORE_SCHEMA_NEWER" in json.dumps(replay_ex, ensure_ascii=False)
        )

    # 对照：仅含内联结果的 owner 仍可被 3db9d1300 正常读取与重放（handler 0 次）
    inline_read = _probe_legacy_3db(
        legacy_3db_src,
        inline_home,
        seed_inline["attempt_id"],
        "op-inline",
        action="read",
        mode="ro",
        work_dir=tmp_path / "legacy_inline_read",
    )
    assert inline_read["kind"] == "ok" and inline_read["found"] is True
    assert inline_read["output_sha256"] == seed_inline["ops"]["op-inline"]["output_sha256"]
    inline_replay = _probe_legacy_3db(
        legacy_3db_src,
        inline_home,
        seed_inline["attempt_id"],
        "op-inline",
        action="replay",
        mode="rw",
        work_dir=tmp_path / "legacy_inline_replay",
    )
    assert inline_replay["kind"] == "replay_result" and inline_replay["ok"] is True
    assert inline_replay["handler_calls"] == 0
    assert inline_replay["output_sha256"] == seed_inline["ops"]["op-inline"]["output_sha256"]


@pytest.mark.parametrize("prior_header", [None, "0", "1"])
def test_preserves_prior_header_and_covers_all_owner_and_base_db_layouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prior_header: str | None
) -> None:
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "pre", "v1"), prefix)

    # 覆盖基础根目录库、本地普通用户、旧 local/users、旧 providers/local/users、data/runtime.db 与 workspace runtime.db
    base_db_home = prefix / "data"
    local_user = prefix / "data/owners/local/u-local"
    legacy_local_users = prefix / "data/owners/local/users/u-leg-local"
    legacy_provider_local = prefix / "data/owners/providers/local/users/u-prov-local"
    group_owner = prefix / "data/owners/providers/feishu/groups/g-1"
    data_sub_owner = prefix / "data/owners/local/u-data/data"
    ws_owner = prefix / "data/owners/local/u-ws/workspace/runtime/workspaces/ws-a"
    inline_owner = prefix / "data/owners/local/u-inline"

    for home in (base_db_home, local_user, legacy_local_users, legacy_provider_local, group_owner, data_sub_owner, ws_owner):
        _seed_local_externalized_owner(home, prior_header=prior_header)
    _seed_local_inline_owner(inline_owner, header=prior_header)

    res = installer.install(_bundle(tmp_path / "next", "v2"), prefix)
    receipt = res["runtime_db_generation_adoption"]
    assert receipt["state"] == "completed"
    assert receipt["counts"]["adopted"] == 7
    assert receipt["counts"]["refused"] == 0

    expected_prior = "absent" if prior_header is None else prior_header
    for home in (base_db_home, local_user, legacy_local_users, legacy_provider_local, group_owner, data_sub_owner, ws_owner):
        meta = _metadata(home / "runtime.db")
        assert meta["schema_generation"] == "2"
        assert meta[rt_schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY] == rt_schema.TOOL_RESULT_BLOB_GENERATION_OWNER
        assert meta[rt_schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY] == expected_prior

    inline_meta = _metadata(inline_owner / "runtime.db")
    if prior_header is None:
        assert "schema_generation" not in inline_meta
    else:
        assert inline_meta["schema_generation"] == prior_header


def test_busy_owner_and_future_generation_block_switch_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "pre", "v1"), prefix)

    cold_a = prefix / "data/owners/local/alice"
    cold_b = prefix / "data/owners/providers/feishu/users/bob"
    _seed_local_externalized_owner(cold_a)
    _seed_local_externalized_owner(cold_b)

    # 场景 1：单个 owner 被活跃读写者锁住 -> 整次升级在 Phase 1 拒绝，cold-a 也不得被提前修改，current 不切
    with runtime_db_generation_guard(cold_b / "runtime.db", exclusive=False):
        with pytest.raises(adoption.RuntimeGenerationAdoptionError) as busy_err:
            installer.install(_bundle(tmp_path / "v2", "v2"), prefix)
        assert busy_err.value.error_code == "RUNTIME_DB_RECOVERY_DEFERRED"
        assert busy_err.value.error_code in ERROR_CONTRACTS
        assert busy_err.value.half_adopted is False
        assert busy_err.value.receipt["effect_outcome"] == "not_started"

    assert (prefix / "current").resolve() == prefix / "releases/v1"
    assert "schema_generation" not in _metadata(cold_a / "runtime.db")
    assert "schema_generation" not in _metadata(cold_b / "runtime.db")

    # 场景 2：某个 owner 存在这一版不认识的代际 (> 3) -> 拒绝，current 不切，zero mutation
    with closing(sqlite3.connect(cold_b / "runtime.db")) as conn:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_generation', '4')")
        conn.commit()
    with pytest.raises(adoption.RuntimeGenerationAdoptionError) as future_err:
        installer.install(_bundle(tmp_path / "v2b", "v2b"), prefix)
    assert future_err.value.error_code == "STORE_SCHEMA_NEWER"
    assert future_err.value.error_code in ERROR_CONTRACTS
    assert future_err.value.half_adopted is False
    assert (prefix / "current").resolve() == prefix / "releases/v1"
    assert "schema_generation" not in _metadata(cold_a / "runtime.db")

    # 恢复 bob 到正常未打标状态后重试同一升级 -> 全部完成并切换 current
    with closing(sqlite3.connect(cold_b / "runtime.db")) as conn:
        conn.execute("DELETE FROM metadata WHERE key='schema_generation'")
        conn.commit()
    ok = installer.install(_bundle(tmp_path / "v2c", "v2"), prefix)
    assert (prefix / "current").resolve() == prefix / "releases/v2"
    assert ok["runtime_db_generation_adoption"]["state"] == "completed"
    assert _metadata(cold_a / "runtime.db")["schema_generation"] == "2"
    assert _metadata(cold_b / "runtime.db")["schema_generation"] == "2"


def test_owners_already_on_the_new_layout_do_not_block_the_next_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-25 用真的安装包演练：换到新存储布局（代际 3）以后，下一次更新、重装同一版都被这里拒绝。"""
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "pre", "v1"), prefix)
    switched, cold = prefix / "data/owners/local/alice", prefix / "data/owners/providers/feishu/users/bob"
    _seed_local_externalized_owner(switched)
    _seed_local_externalized_owner(cold)
    with closing(sqlite3.connect(switched / "runtime.db")) as conn:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_generation', '3')")
        conn.commit()
    before = _metadata(switched / "runtime.db")

    done = installer.install(_bundle(tmp_path / "v2", "v2"), prefix)["runtime_db_generation_adoption"]
    assert (prefix / "current").resolve() == prefix / "releases/v2" and done["state"] == "completed"
    assert {row["owner"]: (row["status"], row["reason"]) for row in done["owners"] if row["status"] != "missing"} == {
        "local/alice": ("verified", "already_storage_layout"), "providers/feishu/users/bob": ("adopted", "adopted_tool_result_blob_v1")}
    assert _metadata(switched / "runtime.db") == before


def test_incomplete_enumeration_blocks_upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "pre", "v1"), prefix)

    cold_a = prefix / "data/owners/local/alice"
    _seed_local_externalized_owner(cold_a)

    # 子场景 1：owners 下存在符号链接条目
    escape_target = tmp_path / "outside"
    escape_target.mkdir()
    link_owner = prefix / "data/owners/local/symlinked"
    link_owner.symlink_to(escape_target, target_is_directory=True)

    with pytest.raises(adoption.RuntimeGenerationAdoptionError) as sym_err:
        installer.install(_bundle(tmp_path / "v2_sym", "v2"), prefix)
    assert sym_err.value.error_code == "PATH_SYMLINK_ESCAPE_BLOCKED"
    assert sym_err.value.error_code in ERROR_CONTRACTS
    assert (prefix / "current").resolve() == prefix / "releases/v1"
    assert "schema_generation" not in _metadata(cold_a / "runtime.db")
    link_owner.unlink()

    # 子场景 2：owners/providers 下存在未知结构 / 非目录项导致枚举不完整
    stray = prefix / "data/owners/unexpected-bucket"
    stray.mkdir(parents=True)
    with pytest.raises(adoption.RuntimeGenerationAdoptionError) as enum_err:
        installer.install(_bundle(tmp_path / "v2_stray", "v2"), prefix)
    assert enum_err.value.error_code == "OWNER_SCOPE_UNAVAILABLE"
    assert enum_err.value.error_code in ERROR_CONTRACTS
    assert (prefix / "current").resolve() == prefix / "releases/v1"
    shutil.rmtree(stray)

    # 子场景 3：无 root 时不可读目录也应阻断
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        locked_dir = prefix / "data/owners/providers/feishu/users"
        locked_dir.mkdir(parents=True)
        locked_dir.chmod(0o000)
        try:
            with pytest.raises(adoption.RuntimeGenerationAdoptionError) as perm_err:
                installer.install(_bundle(tmp_path / "v2_perm", "v2"), prefix)
            assert perm_err.value.error_code == "OWNER_SCOPE_UNAVAILABLE"
            assert (prefix / "current").resolve() == prefix / "releases/v1"
        finally:
            locked_dir.chmod(0o700)


def test_midway_failure_prevents_old_service_resume_and_resumes_cleanly_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "install"
    installer.install(_bundle(tmp_path / "pre", "v1"), prefix)

    cold_a = prefix / "data/owners/local/alice"
    cold_b = prefix / "data/owners/local/bob"
    _seed_local_externalized_owner(cold_a)
    _seed_local_externalized_owner(cold_b)

    service_calls: list[str] = []
    monkeypatch.setattr(installer, "resolve_install_prefix", lambda _req: prefix)
    monkeypatch.setattr(installer, "assert_interactive_processes_exited", lambda _p: None)
    monkeypatch.setattr(installer, "skill_link_preflight", lambda _p: [])
    monkeypatch.setattr(installer, "_update_service_paths", lambda _p: SimpleNamespace(root=tmp_path / "svc"))
    monkeypatch.setattr(installer, "_supervisor_unit_name", lambda _r: "my-agent-gw-supervisor.service")
    monkeypatch.setattr(
        installer,
        "plan_supervisor_unit_reconcile",
        lambda _p, _u: {"unit": _u, "unit_path": tmp_path / "missing.service", "unit_before": None, "unit_after": None},
    )
    monkeypatch.setattr(installer, "apply_supervisor_unit_reconcile", lambda _plan, restore=False: None)
    monkeypatch.setattr(installer, "_linux_bwrap_preflight", lambda _p: None)

    def fake_update_services(_p: Path, *, restore=None):
        service_calls.append("restore" if restore is not None else "stop")
        return ("services",)

    monkeypatch.setattr(installer, "update_services", fake_update_services)

    # 1. Phase 1 预检阻断（零 owner 改动）时，旧服务可以安全恢复
    bundle_v2 = _bundle(tmp_path / "v2", "v2")
    monkeypatch.setattr(installer, "__file__", str(bundle_v2 / "installer.py"))
    monkeypatch.setattr(sys, "argv", ["installer", "--update"])
    with runtime_db_generation_guard(cold_b / "runtime.db", exclusive=False):
        assert installer.main() == 1
    assert service_calls == ["stop", "restore"]
    assert (prefix / "current").resolve() == prefix / "releases/v1"
    assert "schema_generation" not in _metadata(cold_a / "runtime.db")

    # 2. Phase 2 中途失败（alice 已采用 gen=2，bob 突发占用）-> 必须阻止旧服务重启在半采用状态下接流
    service_calls.clear()
    real_adopt = adoption.adopt_offline_runtime_db_generations
    held_guard: list[object] = []

    def fail_on_bob(roots, **kwargs):
        def before_each(target):
            if target.owner == "local/bob" and not held_guard:
                g = runtime_db_generation_guard(target.db_path, exclusive=False)
                g.__enter__()
                held_guard.append(g)

        return real_adopt(roots, on_before_adopt=before_each, **kwargs)

    monkeypatch.setattr(adoption, "adopt_offline_runtime_db_generations", fail_on_bob)
    try:
        assert installer.main() == 1
    finally:
        for g in held_guard:
            g.__exit__(None, None, None)

    assert service_calls == ["stop"]  # 严禁 restore 旧服务！
    assert (prefix / "current").resolve() == prefix / "releases/v1"
    assert _metadata(cold_a / "runtime.db")["schema_generation"] == "2"
    assert "schema_generation" not in _metadata(cold_b / "runtime.db")

    receipt = adoption.load_adoption_receipt(prefix / adoption.ADOPTION_RECEIPT_FILENAME)
    assert receipt is not None
    assert receipt["state"] == "partial"
    assert receipt["effect_outcome"] == "partial"

    # 3. 修复/释放后重试更新 -> 幂等跳过 alice、接管 bob、切换 current 并恢复启动新服务
    service_calls.clear()
    monkeypatch.setattr(adoption, "adopt_offline_runtime_db_generations", real_adopt)
    assert installer.main() == 0
    assert service_calls == ["stop", "restore"]
    assert (prefix / "current").resolve() == prefix / "releases/v2"
    assert _metadata(cold_a / "runtime.db")["schema_generation"] == "2"
    assert _metadata(cold_b / "runtime.db")["schema_generation"] == "2"
    final_receipt = adoption.load_adoption_receipt(prefix / adoption.ADOPTION_RECEIPT_FILENAME)
    assert final_receipt is not None and final_receipt["state"] == "completed"


def test_readonly_query_preserves_lazy_semantics_outside_upgrade(tmp_path: Path) -> None:
    cold = tmp_path / "owners/local/alice"
    _seed_local_externalized_owner(cold)
    db_path = cold / "runtime.db"

    ro_repo = RuntimeRepository(db_path, read_only=True)
    ro_store = ManagedOperationStore(ro_repo)
    rec = ro_store.get_tool_operation(owner_id="owner-r1", run_id="run-r1", operation_id="op-ext")
    assert rec is not None and rec.result["output"] == _BIG_OUTPUT
    # 普通只读历史查询不偷偷写盘或修改代际头
    assert "schema_generation" not in _metadata(db_path)

    ex_repo = RuntimeRepository(db_path, existing_only=True)
    assert ex_repo.get_task("missing") is None
    assert "schema_generation" not in _metadata(db_path)
