"""P1-01：tool_result_blob.v1 离线主键分页可逆转换与原 3db9d1300 运行时兼容性回归测试。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db import rollback_tool_results as rollback
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)

_WORKTREE_ROOT = Path(__file__).resolve().parents[2]
_ROLLBACK_SRC = Path(os.environ.get("MY_AGENT_ROLLBACK_SRC", "/private/tmp/upgrade_probe_astra/old_src"))
_CLI_PATH = _WORKTREE_ROOT / "scripts" / "prepare_runtime_db_rollback.py"
_RECEIPT_KEYS = (
    "state",
    "owner",
    "prior_generation",
    "checked",
    "converted",
    "remaining",
    "cursor",
    "error_code",
    "effect_outcome",
    "next_action",
    "gateway_projections",
)


def _isolated_env(base_dir: Path, *, home_name: str = "subproc_home", pythonpath: Path | None = None) -> dict[str, str]:
    sub_home = base_dir / home_name
    sub_tmp = base_dir / f"{home_name}_tmp"
    sub_home.mkdir(parents=True, exist_ok=True)
    sub_tmp.mkdir(parents=True, exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHON_GIL", "HOME", "MY_AGENT_HOME", "TMPDIR"}
    }
    env["HOME"] = str(sub_home)
    env["MY_AGENT_HOME"] = str(sub_home)
    env["TMPDIR"] = str(sub_tmp)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    return env


def _legacy_probe(owner_home: Path, attempt_id: str, operation_id: str, *, mode: str = "replay") -> dict:
    if not (_ROLLBACK_SRC / "agent_py_agent").is_dir():
        pytest.skip(f"MY_AGENT_ROLLBACK_SRC 不可用: {_ROLLBACK_SRC}")
    script = """
import json, sys
from pathlib import Path

rollback_src = Path(sys.argv[5]).resolve()
sys.path[:] = [
    p for p in sys.path
    if p not in ("", ".") and not ((Path(p).resolve() / "agent_py_agent").is_dir() and Path(p).resolve() != rollback_src)
]
sys.path.insert(0, str(rollback_src))

import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(rollback_src), (
    f"agent_py_agent shadowed: {agent_py_agent.__file__} != {rollback_src}"
)

from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest, execute_tool_operation,
)

owner_home = Path(sys.argv[1])
attempt_id = sys.argv[2]
operation_id = sys.argv[3]
mode = sys.argv[4]

handler_calls = 0
def fail_if_invoked():
    global handler_calls
    handler_calls += 1
    raise AssertionError("legacy replay must never invoke tool handler")

try:
    repo = RuntimeRepository(owner_home / "runtime.db")
    store = ManagedOperationStore(repo)
    if mode == "get":
        rec = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id=operation_id)
        print(json.dumps({
            "kind": "ok",
            "status": rec.status,
            "result": rec.result,
            "error_code": rec.error_code,
            "handler_calls": handler_calls,
        }, ensure_ascii=False))
    else:
        rec = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id=operation_id)
        out = execute_tool_operation(ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-a",
            run_id="run-a",
            task_id="task-a",
            operation_id=operation_id,
            tool_name="synthetic_write",
            args_hash=f"args-{operation_id}",
            idempotency_key=f"key-{operation_id}",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            timeout_seconds=30,
            invoke=fail_if_invoked,
            attempt_id=attempt_id,
            redacted_input=rec.result.get("redacted_input"),
        ))
        print(json.dumps({
            "kind": "ok",
            "ok": out.ok,
            "output": out.output,
            "result_envelope": out.result_envelope,
            "redacted_input": rec.result.get("redacted_input"),
            "error_code": out.error_code,
            "effect_outcome": out.effect_outcome,
            "effect_source_ref": out.effect_source_ref,
            "handler_executed": out.handler_executed,
            "handler_calls": handler_calls,
            "stored_status": rec.status,
        }, ensure_ascii=False))
except BaseException as exc:
    print(json.dumps({
        "kind": "error",
        "error_type": type(exc).__name__,
        "code": getattr(exc, "code", ""),
        "detail": str(exc),
        "handler_calls": handler_calls,
    }, ensure_ascii=False))
"""
    env = _isolated_env(owner_home.parent, home_name=f"legacy_{uuid.uuid4().hex[:6]}", pythonpath=_ROLLBACK_SRC)
    py_args = [sys.executable]
    if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled():
        py_args.extend(["-X", "gil=0"])
    proc = subprocess.run(
        [*py_args, "-c", script, str(owner_home), attempt_id, operation_id, mode, str(_ROLLBACK_SRC)],
        capture_output=True,
        text=True,
        cwd=str(owner_home),
        env=env,
        timeout=30,
        check=True,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def _seed_owner(base: Path, name: str = "owner_a", *, prior_gen: str | None = "absent") -> tuple[Path, RuntimeRepository, ManagedOperationStore, str]:
    owner_home = base / name
    owner_home.mkdir(parents=True, exist_ok=True)
    repo = RuntimeRepository(owner_home / "runtime.db")
    if prior_gen in {"0", "1"}:
        with repo._runtime_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES ('schema_generation', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (prior_gen,),
            )
            conn.commit()
    chain = repo.record_run_creation(
        owner_id="owner-a",
        goal="p1-01-rollback",
        conversation_task_id="task-a",
        thread_id="thread-a",
        run_id="run-a",
        role="assistant",
    )
    return owner_home, repo, ManagedOperationStore(repo), str(chain["attempt_id"])


def _run_big_op(
    store: ManagedOperationStore,
    attempt_id: str,
    operation_id: str,
    *,
    output: str,
    result_envelope: dict,
    redacted_input: dict,
    ok: bool = True,
    effect_outcome: str = "",
    effect_source_ref: str = "ref://source/1",
) -> None:
    def invoke():
        return ToolHandlerOutcome(
            tool="synthetic_write",
            ok=ok,
            output=output,
            result_envelope=dict(result_envelope),
            effect_outcome=effect_outcome,
            effect_source_ref=effect_source_ref,
            error_code="" if ok else "TOOL_FAILED",
        )

    res = execute_tool_operation(
        ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-a",
            run_id="run-a",
            task_id="task-a",
            operation_id=operation_id,
            tool_name="synthetic_write",
            args_hash=f"args-{operation_id}",
            idempotency_key=f"key-{operation_id}",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            timeout_seconds=30,
            invoke=invoke,
            attempt_id=attempt_id,
            redacted_input=dict(redacted_input),
            resource_scopes=("workspace:/tmp/file.txt",),
        )
    )
    assert res.ok is ok


def _apply_r1_fence(db_path: Path, *, prior: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('tool_result_blob_prior_schema_generation', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (prior,),
        )
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('tool_result_blob_generation_owner', 'tool_result_blob.v1') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('schema_generation', '2') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        conn.commit()


def _read_metadata(db_path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT key, value FROM metadata WHERE key IN "
            "('schema_generation', 'tool_result_blob_generation_owner', 'tool_result_blob_prior_schema_generation')"
        ).fetchall()
        return {str(k): str(v) for k, v in rows}


def _checkpoint_wal(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


@pytest.mark.parametrize("prior_gen", ["absent", "0", "1"])
def test_preview_apply_and_legacy_3db9d1300_full_field_equality(tmp_path, prior_gen):
    owner_home, repo, store, attempt = _seed_owner(tmp_path, f"owner_{prior_gen}", prior_gen=prior_gen)
    big_output = "正文内容-" * 3000
    orig_envelope = {"rows": list(range(120)), "nested": {"tag": "v1", "items": ["a", "b"]}}
    orig_redacted = {"path": "docs/spec.md", "token": "[REDACTED]", "mode": "write"}

    _run_big_op(
        store,
        attempt,
        "op-big-1",
        output=big_output,
        result_envelope=orig_envelope,
        redacted_input=orig_redacted,
        effect_source_ref="tx://write/101",
    )
    expected_wave2_rec = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id="op-big-1")
    expected_envelope = expected_wave2_rec.result["result_envelope"]
    for key, val in orig_envelope.items():
        assert expected_envelope[key] == val
    _apply_r1_fence(repo.db_path, prior=prior_gen)
    _checkpoint_wal(repo.db_path)

    # 未转换前，真实 3db9d1300 运行时必须因代际 2 拒绝读取。
    blocked = _legacy_probe(owner_home, attempt, "op-big-1", mode="replay")
    assert blocked["kind"] == "error" and blocked["code"] == "STORE_SCHEMA_NEWER"
    assert blocked["handler_calls"] == 0

    # 此副本只有 owner，预览和执行都显式限定同一范围。默认预览不得改动 runtime.db。
    owner_cmd = [sys.executable, str(_CLI_PATH), "--owner-home", str(owner_home), "--skip-gateway"]
    before_bytes = repo.db_path.read_bytes()
    preview_proc = subprocess.run(
        owner_cmd,
        capture_output=True,
        text=True,
        env=_isolated_env(tmp_path, home_name="cli_preview", pythonpath=_WORKTREE_ROOT),
        timeout=30,
        check=True,
    )
    preview = json.loads(preview_proc.stdout)
    assert tuple(preview.keys()) == _RECEIPT_KEYS
    assert preview["gateway_projections"] == {"root": None, "checked": [], "state": "skipped"}
    assert preview["state"] == "preview"
    assert preview["prior_generation"] == prior_gen
    assert preview["checked"] == 1
    assert preview["converted"] == 0
    assert preview["remaining"] == 1
    assert preview["effect_outcome"] == "not_started"
    assert preview["error_code"] == ""
    assert repo.db_path.read_bytes() == before_bytes

    # 执行 --apply 转换。
    apply_proc = subprocess.run(
        [*owner_cmd, "--apply"],
        capture_output=True,
        text=True,
        env=_isolated_env(tmp_path, home_name="cli_apply", pythonpath=_WORKTREE_ROOT),
        timeout=30,
        check=True,
    )
    applied = json.loads(apply_proc.stdout)
    assert tuple(applied.keys()) == _RECEIPT_KEYS
    assert applied["gateway_projections"] == preview["gateway_projections"]
    assert applied["state"] == "ready"
    assert applied["prior_generation"] == prior_gen
    assert applied["converted"] == 1
    assert applied["remaining"] == 0
    assert applied["cursor"] == ""
    assert applied["effect_outcome"] == "committed"
    assert applied["error_code"] == ""

    meta = _read_metadata(repo.db_path)
    if prior_gen == "absent":
        assert "schema_generation" not in meta
    else:
        assert meta.get("schema_generation") == prior_gen
    assert "tool_result_blob_generation_owner" not in meta
    assert "tool_result_blob_prior_schema_generation" not in meta

    # 共享/底层 blob 文件安全保留在盘上。
    with closing(sqlite3.connect(blobs.tool_result_blob_root(owner_home) / "segments/index.sqlite3")) as index:
        ((digest,),) = index.execute("SELECT sha256 FROM blobs").fetchall()
    assert json.loads(blobs.read_tool_result_body(owner_home, digest))["output"] == big_output

    # 真实 3db9d1300 子进程读取与重放：三字段完全相等且 handler 调用次数为 0。
    got = _legacy_probe(owner_home, attempt, "op-big-1", mode="get")
    assert got["kind"] == "ok" and got["handler_calls"] == 0
    assert got["result"]["output"] == big_output
    assert got["result"]["result_envelope"] == expected_envelope
    assert got["result"]["redacted_input"] == orig_redacted
    assert got["result"]["effect_source_ref"] == "tx://write/101"
    assert "externalized" not in got["result"]

    replayed = _legacy_probe(owner_home, attempt, "op-big-1", mode="replay")
    assert replayed["kind"] == "ok" and replayed["ok"] is True
    assert replayed["handler_calls"] == 0
    assert replayed["handler_executed"] is False
    assert replayed["output"] == big_output
    assert replayed["redacted_input"] == orig_redacted
    assert replayed["effect_source_ref"] == "tx://write/101"
    # replay_completed_tool_operation 只更新 tool_operation.action 为 replay，其余字段与 Wave 2 原结果全等。
    replayed_env = dict(replayed["result_envelope"])
    assert replayed_env["tool_operation"]["action"] == "replay"
    assert replayed_env["tool_operation"]["replayed"] is True
    replayed_env.pop("tool_operation", None)
    base_expected_env = dict(expected_envelope)
    base_expected_env.pop("tool_operation", None)
    assert replayed_env == base_expected_env

    # Wave 2 新版读回同一数据也必须保持一致。
    new_rec = store.get_tool_operation(owner_id="owner-a", run_id="run-a", operation_id="op-big-1")
    assert new_rec.result["output"] == big_output
    assert new_rec.result["result_envelope"] == expected_envelope
    assert new_rec.result["redacted_input"] == orig_redacted
    assert new_rec.status == expected_wave2_rec.status
    assert new_rec.idempotency_scope == expected_wave2_rec.idempotency_scope
    assert new_rec.idempotency_key == expected_wave2_rec.idempotency_key


def test_unfenced_7e9ce4b0b_snapshot_establishes_fence_on_partial_and_restores_on_finish(tmp_path):
    owner_home, repo, store, attempt = _seed_owner(tmp_path, "unfenced", prior_gen="1")
    for idx in range(3):
        _run_big_op(
            store,
            attempt,
            f"op-u-{idx}",
            output=f"payload-{idx}-" * 1500,
            result_envelope={"idx": idx, "data": list(range(50))},
            redacted_input={"idx": idx},
        )
    assert _read_metadata(repo.db_path)["schema_generation"] == "2"
    # Strip R1 fence metadata to simulate an unfenced pre-R1 7e9ce4b0b snapshot.
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM metadata WHERE key IN "
            "('tool_result_blob_generation_owner', 'tool_result_blob_prior_schema_generation')"
        )
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('schema_generation', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        conn.commit()
    _checkpoint_wal(repo.db_path)
    # 模拟未打标的 7e9ce4b0b 副本：schema_generation 仍是 '1'，无 owner 键。
    assert _read_metadata(repo.db_path) == {"schema_generation": "1"}

    partial = rollback.prepare_runtime_db_rollback(
        owner_home, budget={"page_size": 1, "max_pages": 1}, apply=True
    )
    assert partial["state"] == "partial"
    assert partial["prior_generation"] == "1"
    assert partial["converted"] == 1
    assert partial["remaining"] == 2
    assert partial["effect_outcome"] == "partial"
    # 部分转换期间必须已建立 R1 代际保护，旧版无法误读！
    assert _read_metadata(repo.db_path) == {
        "schema_generation": "2",
        "tool_result_blob_generation_owner": "tool_result_blob.v1",
        "tool_result_blob_prior_schema_generation": "1",
    }
    blocked = _legacy_probe(owner_home, attempt, "op-u-2", mode="replay")
    assert blocked["kind"] == "error" and blocked["code"] == "STORE_SCHEMA_NEWER"

    finished = rollback.prepare_runtime_db_rollback(owner_home, budget={"page_size": 2}, apply=True)
    assert finished["state"] == "ready"
    assert finished["converted"] == 2
    assert finished["remaining"] == 0
    assert finished["prior_generation"] == "1"
    assert finished["effect_outcome"] == "committed"
    assert _read_metadata(repo.db_path) == {"schema_generation": "1"}

    for idx in range(3):
        replayed = _legacy_probe(owner_home, attempt, f"op-u-{idx}", mode="replay")
        assert replayed["kind"] == "ok" and replayed["handler_calls"] == 0
        assert replayed["output"] == f"payload-{idx}-" * 1500


def test_two_owner_isolation_and_multi_ref_shared_blob(tmp_path):
    home_a, repo_a, store_a, attempt_a = _seed_owner(tmp_path, "owner_a", prior_gen="0")
    home_b, repo_b, store_b, attempt_b = _seed_owner(tmp_path, "owner_b", prior_gen="0")

    shared_out = "shared-body-" * 2000
    shared_env = {"shared": True, "arr": list(range(80))}
    shared_in = {"secret_key": "[REDACTED]"}
    shared_result = {
        "schema_version": "tool_execution_result.v1",
        "tool": "synthetic_write",
        "ok": True,
        "handler_executed": True,
        "output": shared_out,
        "result_envelope": shared_env,
        "redacted_input": shared_in,
        "effect_outcome": "",
        "effect_source_ref": "tx://shared/1",
    }
    slim_shared, shared_blob = blobs.externalize_tool_result(shared_result, min_chars=1)
    assert shared_blob is not None
    blobs.write_tool_result_blob(home_a, shared_blob)
    with repo_a.transaction() as conn:
        run_row = conn.execute(
            "SELECT agent_run_id FROM agent_attempts WHERE attempt_id=?",
            (attempt_a,),
        ).fetchone()
        agent_run_a = str(run_row["agent_run_id"])
        for gen_idx, op_id in enumerate(("op-shared-1", "op-shared-2"), start=1):
            outcome = {
                "schema": "managed_operation.v1",
                "args_hash": f"args-{op_id}",
                "idempotency_key": f"key-{op_id}",
                "idempotency_scope": "operation",
                "idempotency_namespace": "ns",
                "task_id": "task-a",
                "workspace_epoch": 1,
                "result": slim_shared,
                "error_code": "",
                "unknown_reason": "",
            }
            conn.execute(
                "INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id, attempt_generation, "
                "tool_operation_generation, operation_type, canonical_scope, status, handler_started_at, "
                "settled_at, outcome_json, created_at, updated_at) VALUES (?, ?, ?, 1, ?, 'synthetic_write', '', 'SUCCEEDED', 1, 2, ?, 1, 2)",
                (op_id, agent_run_a, attempt_a, gen_idx, json.dumps(outcome, ensure_ascii=False)),
            )
            blobs.commit_tool_result_blob(conn, home_a, op_id, shared_blob)
    _run_big_op(store_b, attempt_b, "op-other-1", output="owner-b-" * 2000, result_envelope={"b": 1}, redacted_input={"b": 2})

    _apply_r1_fence(repo_a.db_path, prior="0")
    _apply_r1_fence(repo_b.db_path, prior="0")
    _checkpoint_wal(repo_a.db_path)
    _checkpoint_wal(repo_b.db_path)
    b_before = repo_b.db_path.read_bytes()

    # 共享同一 blob：先转第 1 条，第 2 条仍依赖同一底层 blob 文件。
    step1 = rollback.prepare_runtime_db_rollback(home_a, budget={"page_size": 1, "max_pages": 1}, apply=True)
    assert step1["state"] == "partial" and step1["converted"] == 1 and step1["remaining"] == 1
    assert blobs.read_tool_result_body(home_a, shared_blob.digest) == shared_blob.data

    step2 = rollback.prepare_runtime_db_rollback(home_a, budget={"page_size": 1}, apply=True)
    assert step2["state"] == "ready" and step2["converted"] == 1 and step2["remaining"] == 0
    assert blobs.read_tool_result_body(home_a, shared_blob.digest) == shared_blob.data

    for op_id in ("op-shared-1", "op-shared-2"):
        replayed = _legacy_probe(home_a, attempt_a, op_id, mode="replay")
        assert replayed["kind"] == "ok" and replayed["output"] == shared_out and replayed["handler_calls"] == 0

    # owner_b 完全不受影响。
    assert repo_b.db_path.read_bytes() == b_before
    assert _read_metadata(repo_b.db_path)["schema_generation"] == "2"


def test_multipage_resumption_after_interruption_and_idempotent_rerun(tmp_path, monkeypatch):
    owner_home, repo, store, attempt = _seed_owner(tmp_path, "resume_owner", prior_gen="absent")
    for idx in range(5):
        _run_big_op(
            store,
            attempt,
            f"op-page-{idx:02d}",
            output=f"page-{idx}-" * 1500,
            result_envelope={"seq": idx},
            redacted_input={"seq": idx},
        )
    _apply_r1_fence(repo.db_path, prior="absent")
    _checkpoint_wal(repo.db_path)

    # 模拟第 2 页时中断（磁盘满/临时 I/O 异常）。
    real_rehydrate = rollback.rehydrate_tool_result
    seen = []

    def flaky_rehydrate(result, home):
        seen.append(result["externalized"]["ref"])
        if len(seen) == 3:
            raise OSError(28, "No space left on device")
        return real_rehydrate(result, home)

    monkeypatch.setattr(rollback, "rehydrate_tool_result", flaky_rehydrate)
    interrupted = rollback.prepare_runtime_db_rollback(owner_home, budget={"page_size": 2}, apply=True)
    assert interrupted["state"] == "refused"
    assert interrupted["error_code"] == "IO_ERROR"
    assert interrupted["converted"] == 2
    assert interrupted["remaining"] == 3
    assert interrupted["effect_outcome"] == "partial"
    assert _read_metadata(repo.db_path)["schema_generation"] == "2"

    # 恢复后直接重跑，无需人工传游标即可从第 3 条续传完成。
    monkeypatch.setattr(rollback, "rehydrate_tool_result", real_rehydrate)
    resumed = rollback.prepare_runtime_db_rollback(owner_home, budget={"page_size": 2}, apply=True)
    assert resumed["state"] == "ready"
    assert resumed["converted"] == 3
    assert resumed["remaining"] == 0
    assert resumed["effect_outcome"] == "committed"
    assert "schema_generation" not in _read_metadata(repo.db_path)

    # 幂等重跑（apply=True 与 preview）：零修改、ready。
    rerun = rollback.prepare_runtime_db_rollback(owner_home, apply=True)
    assert rerun["state"] == "ready"
    assert rerun["converted"] == 0
    assert rerun["remaining"] == 0
    assert rerun["effect_outcome"] == "not_started"

    rerun_preview = rollback.prepare_runtime_db_rollback(owner_home, apply=False)
    assert rerun_preview["state"] == "ready"
    assert rerun_preview["converted"] == 0
    assert rerun_preview["remaining"] == 0
    assert rerun_preview["effect_outcome"] == "not_started"


@pytest.mark.parametrize("damage", ["missing", "corrupt", "ref_mismatch", "orphan_envelope"])
def test_missing_corrupt_mismatch_and_orphan_refusals_preserve_fence(tmp_path, damage):
    owner_home, repo, store, attempt = _seed_owner(tmp_path, f"bad_{damage}", prior_gen="0")
    _run_big_op(
        store,
        attempt,
        "op-bad",
        output="bad-case-" * 1500,
        result_envelope={"bad": damage},
        redacted_input={"k": "v"},
    )
    _apply_r1_fence(repo.db_path, prior="0")
    _checkpoint_wal(repo.db_path)

    with closing(sqlite3.connect(repo.db_path)) as conn:
        blob_ref = conn.execute(
            "SELECT blob_ref FROM tool_operation_result_blobs WHERE operation_id='op-bad'"
        ).fetchone()[0]
    digest = blob_ref.removeprefix("sha256:")
    segment_dir = blobs.tool_result_blob_root(owner_home) / "segments"
    with closing(sqlite3.connect(segment_dir / "index.sqlite3")) as index:
        segment, offset = index.execute("SELECT segment,offset FROM blobs WHERE sha256=?", (digest,)).fetchone()
    blob_path = segment_dir / segment

    if damage == "missing":
        blob_path.unlink()
        expected_code = "BLOB_REHYDRATE_FAILED"
    elif damage == "corrupt":
        with blob_path.open("r+b") as stream:
            stream.seek(offset)
            stream.write(b"!")
        expected_code = "BLOB_REHYDRATE_FAILED"
    elif damage == "ref_mismatch":
        with closing(sqlite3.connect(repo.db_path)) as conn:
            conn.execute(
                "UPDATE tool_operation_result_blobs SET blob_ref='sha256:" + ("0" * 64) + "' WHERE operation_id='op-bad'"
            )
            conn.commit()
        expected_code = "BLOB_REF_MISMATCH"
    else:
        with closing(sqlite3.connect(repo.db_path)) as conn:
            conn.execute("DELETE FROM tool_operation_result_blobs WHERE operation_id='op-bad'")
            conn.commit()
        expected_code = "ORPHAN_EXTERNALIZED_ENVELOPE"

    res = rollback.prepare_runtime_db_rollback(owner_home, apply=True)
    assert res["state"] == "refused"
    assert res["error_code"] == expected_code
    assert res["converted"] == 0
    assert res["remaining"] == 1
    assert res["effect_outcome"] == "not_started"
    # 必须保留代际 2 与 externalized 标记！
    assert _read_metadata(repo.db_path)["schema_generation"] == "2"
    with closing(sqlite3.connect(repo.db_path)) as conn:
        raw_out = json.loads(
            conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id='op-bad'").fetchone()[0]
        )
        assert "externalized" in raw_out["result"]

    blocked = _legacy_probe(owner_home, attempt, "op-bad", mode="replay")
    assert blocked["kind"] == "error" and blocked["code"] == "STORE_SCHEMA_NEWER"


def test_unknown_generation_and_foreign_owner_refusal(tmp_path):
    # 未知代际 > 2
    home_future, repo_future, _s1, _a1 = _seed_owner(tmp_path, "future_gen", prior_gen="1")
    with closing(sqlite3.connect(repo_future.db_path)) as conn:
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('schema_generation', '3') "
            "ON CONFLICT(key) DO UPDATE SET value='3'"
        )
        conn.commit()
    _checkpoint_wal(repo_future.db_path)
    before = repo_future.db_path.read_bytes()
    res_future = rollback.prepare_runtime_db_rollback(home_future, apply=True)
    assert res_future["state"] == "refused"
    assert res_future["error_code"] == "STORE_SCHEMA_NEWER"
    assert res_future["effect_outcome"] == "not_started"
    assert repo_future.db_path.read_bytes() == before

    # 代际 2 但由其他特性持有（非 tool_result_blob.v1）
    home_foreign, repo_foreign, _s2, _a2 = _seed_owner(tmp_path, "foreign_owner", prior_gen="1")
    with closing(sqlite3.connect(repo_foreign.db_path)) as conn:
        conn.execute("UPDATE metadata SET value='2' WHERE key='schema_generation'")
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('tool_result_blob_generation_owner', 'future_feature.v9')"
        )
        conn.commit()
    _checkpoint_wal(repo_foreign.db_path)
    before_foreign = repo_foreign.db_path.read_bytes()
    res_foreign = rollback.prepare_runtime_db_rollback(home_foreign, apply=True)
    assert res_foreign["state"] == "refused"
    assert res_foreign["error_code"] == "SCHEMA_GENERATION_OWNER_MISMATCH"
    assert res_foreign["effect_outcome"] == "not_started"
    assert repo_foreign.db_path.read_bytes() == before_foreign


def test_active_writer_and_symlink_refusal(tmp_path):
    owner_home, repo, store, attempt = _seed_owner(tmp_path, "active_owner", prior_gen="absent")
    _run_big_op(
        store,
        attempt,
        "op-live",
        output="live-" * 1500,
        result_envelope={"live": True},
        redacted_input={"live": True},
    )
    _apply_r1_fence(repo.db_path, prior="absent")
    _checkpoint_wal(repo.db_path)

    # 1. 同进程/托管代次锁占用
    with runtime_db_generation_guard(repo.db_path, exclusive=False, create_intent=False):
        refused = rollback.prepare_runtime_db_rollback(owner_home, apply=True)
        assert refused["state"] == "refused"
        assert refused["error_code"] == "ACTIVE_WRITER_PRESENT"
        assert refused["effect_outcome"] == "not_started"

    # 2. 外部进程持有 WAL BEGIN IMMEDIATE 写事务
    lock_holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE'); print('READY', flush=True); time.sleep(10)",
            str(repo.db_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert lock_holder.stdout is not None
        assert lock_holder.stdout.readline().strip() == "READY"
        refused_ext = rollback.prepare_runtime_db_rollback(owner_home, apply=True)
        assert refused_ext["state"] == "refused"
        assert refused_ext["error_code"] == "ACTIVE_WRITER_PRESENT"
        assert refused_ext["effect_outcome"] == "not_started"
    finally:
        lock_holder.terminate()
        lock_holder.wait(timeout=10)

    # 3. 符号链接 owner 目录必须被 no-follow 拒绝
    symlink_home = tmp_path / "symlink_owner"
    symlink_home.symlink_to(owner_home, target_is_directory=True)
    refused_link = rollback.prepare_runtime_db_rollback(symlink_home, apply=True)
    assert refused_link["state"] == "refused"
    assert refused_link["error_code"] == "UNSAFE_PATH_SYMLINK"
    assert refused_link["effect_outcome"] == "not_started"


def test_over_100mb_capacity_rollback_and_legacy_read(tmp_path):
    owner_home, repo, store, attempt = _seed_owner(tmp_path, "large_db_owner", prior_gen="0")
    # 写入若干真实外置操作 + >100 MB 内联历史行，确保容量、分页转换与全表终检在合理时间内完成。
    expected_outputs = {}
    for idx in range(6):
        out_text = f"big-op-{idx}-" + ("数据块" * 2000)
        expected_outputs[f"op-cap-{idx:02d}"] = out_text
        _run_big_op(
            store,
            attempt,
            f"op-cap-{idx:02d}",
            output=out_text,
            result_envelope={"cap_idx": idx, "items": list(range(40))},
            redacted_input={"cap_idx": idx},
        )
    _apply_r1_fence(repo.db_path, prior="0")

    pad_json = json.dumps(
        {"schema": "managed_operation.v1", "result": {"schema_version": "tool_execution_result.v1", "tool": "pad", "ok": True, "output": "x" * 1_500_000, "handler_executed": True}},
        ensure_ascii=False,
    )
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id, attempt_generation, "
            "tool_operation_generation, operation_type, canonical_scope, status, handler_started_at, "
            "settled_at, outcome_json, created_at, updated_at) VALUES (?, 'ar', ?, 1, ?, 'pad', '', 'SUCCEEDED', 1, 2, ?, 1, 2)",
            [(f"op-pad-{i:04d}", attempt, 100 + i, pad_json) for i in range(72)],
        )
        conn.commit()
    _checkpoint_wal(repo.db_path)

    size_before = repo.db_path.stat().st_size
    assert size_before > 100 * 1024 * 1024
    free_before = shutil.disk_usage(owner_home).free

    res = rollback.prepare_runtime_db_rollback(owner_home, budget={"page_size": 2}, apply=True)
    size_after = repo.db_path.stat().st_size
    free_after = shutil.disk_usage(owner_home).free
    assert res["state"] == "ready"
    assert res["converted"] == 6
    assert res["remaining"] == 0
    assert res["checked"] >= 78
    assert res["effect_outcome"] == "committed"
    assert free_before > 0 and free_after >= 0 and size_after >= size_before * 0.9

    last_read = _legacy_probe(owner_home, attempt, "op-cap-05", mode="replay")
    assert last_read["kind"] == "ok" and last_read["handler_calls"] == 0
    assert last_read["output"] == expected_outputs["op-cap-05"]
    assert last_read["redacted_input"] == {"cap_idx": 5}
