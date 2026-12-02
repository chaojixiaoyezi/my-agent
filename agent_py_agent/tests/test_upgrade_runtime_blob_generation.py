"""P1-01 / R1：runtime.db 外置结果代际围栏（generation 2）行为测试。

覆盖：
- 首次成功 / 失败大结果结算原子提升 schema_generation -> '2' 并保留 prior/owner；
- 事务回滚 / CAS 失败 / 写盘回退内联时保持代际不升；
- 空库与纯内联库保持对 3db9d1300 可读可写；
- 接管已存在外置引用行但未打标的封版 7e9ce4b0b 库（含指纹已匹配与 existing_only 首写路径）；
- 读写并发与并发首次接管；
- 未知更高代际（> 2）统一拒绝为 STORE_SCHEMA_NEWER，且全局其它 store 仍守 supported=1；
- 真实 3db9d1300 子进程在代际 2 库上执行 / 重放收到 STORE_SCHEMA_NEWER（或保留该根因的结构化拒绝）且 handler 执行 0 次，新版读者完整还原 output / result_envelope / redacted_input。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.contracts.optimization_contracts import (
    StoreSchemaNewerError,
    require_schema_generation,
)
from agent_py_agent.agent.runtime_db import managed_operation_store as managed
from agent_py_agent.agent.runtime_db import schema as rt_schema
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeConflictError, RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)

_ROLLBACK_SRC = Path(os.environ.get("MY_AGENT_ROLLBACK_SRC", "/private/tmp/upgrade_probe_astra/old_src"))
_BIG_OUTPUT = "外置正文-" * 1200  # > 4,000 chars
_REDACTED_INPUT = {"path": "/workspace/output.txt", "mode": "write"}
_ENVELOPE = {
    "schema": "synthetic.v1",
    "items": list(range(80)),
    "status": "settled",
    "redacted_input": dict(_REDACTED_INPUT),
}


def _chain(tmp_path: Path, name: str = "home"):
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    repo = RuntimeRepository(home / "runtime.db")
    chain = repo.record_run_creation(
        owner_id="owner-r1",
        goal="r1-generation-fence",
        conversation_task_id="task-r1",
        thread_id="thread-r1",
        run_id="run-r1",
        role="assistant",
    )
    return home, repo, ManagedOperationStore(repo), str(chain["agent_run_id"]), str(chain["attempt_id"])


def _request(store: ManagedOperationStore, attempt_id: str, operation_id: str, invoke):
    return ToolOperationExecutionRequest(
        store=store,
        store_required=True,
        owner_id="owner-r1",
        run_id="run-r1",
        task_id="task-r1",
        operation_id=operation_id,
        tool_name="synthetic_write",
        args_hash="args-" + operation_id,
        idempotency_key="key-" + operation_id,
        idempotency_scope="operation",
        idempotency_namespace="ns-r1",
        timeout_seconds=30,
        invoke=invoke,
        attempt_id=attempt_id,
    )


def _metadata(db_path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT key, value FROM metadata").fetchall()
    return dict(rows)


def _blob_refs(db_path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT operation_id, blob_ref FROM tool_operation_result_blobs").fetchall()
    return dict(rows)


def _unexpected_handler():
    raise AssertionError("handler must not execute on replay or rejected store")


def _require_legacy_src() -> Path:
    if not (_ROLLBACK_SRC / "agent_py_agent").is_dir():
        pytest.skip(f"legacy 3db9d1300 export not available at {_ROLLBACK_SRC}")
    return _ROLLBACK_SRC


def _legacy_env(isolated_dir: Path) -> dict[str, str]:
    legacy_root = _require_legacy_src()
    isolated_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = isolated_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "HOME", "MY_AGENT_HOME", "TMPDIR"}
    }
    env["PYTHONPATH"] = str(legacy_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOME"] = str(isolated_dir)
    env["MY_AGENT_HOME"] = str(isolated_dir)
    env["TMPDIR"] = str(tmp_dir)
    return env


@pytest.mark.parametrize("outcome_ok", [True, False])
@pytest.mark.parametrize("initial_generation", [None, "0", "1"])
def test_first_blob_settlement_raises_generation_atomically(tmp_path, outcome_ok, initial_generation):
    home, repo, store, _agent_run_id, attempt_id = _chain(tmp_path)
    if initial_generation is not None:
        with closing(sqlite3.connect(repo.db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_generation', ?)",
                (initial_generation,),
            )
            conn.commit()
    else:
        assert "schema_generation" not in _metadata(repo.db_path)

    def invoke():
        return ToolHandlerOutcome(
            "synthetic_write",
            outcome_ok,
            _BIG_OUTPUT,
            error_code="" if outcome_ok else "SYNTHETIC_FAILURE",
            effect_outcome="" if outcome_ok else "failed",
            result_envelope=dict(_ENVELOPE),
        )

    first = execute_tool_operation(_request(store, attempt_id, "op-first", invoke))
    assert first.ok is outcome_ok
    assert _BIG_OUTPUT in first.output
    for key, val in _ENVELOPE.items():
        assert first.result_envelope[key] == val
    assert first.result_envelope["redacted_input"] == _REDACTED_INPUT
    reloaded = store.get_tool_operation(owner_id="owner-r1", run_id="run-r1", operation_id="op-first")
    assert reloaded is not None and _BIG_OUTPUT in reloaded.result["output"]
    assert reloaded.result["redacted_input"] == _REDACTED_INPUT
    for key, val in _ENVELOPE.items():
        assert reloaded.result["result_envelope"][key] == val

    meta = _metadata(repo.db_path)
    expected_prior = "absent" if initial_generation is None else initial_generation
    assert meta["schema_generation"] == "2"
    assert meta["tool_result_blob_generation_owner"] == "tool_result_blob.v1"
    assert meta["tool_result_blob_prior_schema_generation"] == expected_prior
    assert set(_blob_refs(repo.db_path)) == {"op-first"}

    # Second blob settlement keeps the exact initial prior header intact.
    second = execute_tool_operation(
        _request(
            store,
            attempt_id,
            "op-second",
            lambda: ToolHandlerOutcome("synthetic_write", True, _BIG_OUTPUT + "-2", result_envelope=dict(_ENVELOPE)),
        )
    )
    assert second.ok is True
    meta_after = _metadata(repo.db_path)
    assert meta_after["schema_generation"] == "2"
    assert meta_after["tool_result_blob_generation_owner"] == "tool_result_blob.v1"
    assert meta_after["tool_result_blob_prior_schema_generation"] == expected_prior
    assert set(_blob_refs(repo.db_path)) == {"op-first", "op-second"}


def test_rollback_and_failed_settle_leave_generation_unbumped(tmp_path, monkeypatch):
    home, repo, store, agent_run_id, attempt_id = _chain(tmp_path)
    _, blob = blobs.externalize_tool_result({"output": _BIG_OUTPUT}, min_chars=1)
    assert blob is not None
    blobs.write_tool_result_blob(home, blob)

    # 1. Explicit transaction rollback reverts metadata generation bump + blob ref atomically.
    with pytest.raises(RuntimeError, match="abort-tx"):
        with repo.transaction() as conn:
            blobs.commit_tool_result_blob(conn, home, "op-tx-abort", blob, shard_locked=True)
            raise RuntimeError("abort-tx")

    meta = _metadata(repo.db_path)
    assert "schema_generation" not in meta
    assert "tool_result_blob_generation_owner" not in meta
    assert "tool_result_blob_prior_schema_generation" not in meta
    assert _blob_refs(repo.db_path) == {}

    # 2. Failed settlement CAS (wrong holder) rolls back without bumping generation.
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute(
            "INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id, attempt_generation, "
            "tool_operation_generation, operation_type, status, handler_started_at, settled_at, outcome_json, "
            "created_at, updated_at) VALUES('op-cas', ?, ?, 1, 1, 'synthetic_write', 'EXECUTING', 1, 0, ?, 1, 1)",
            (agent_run_id, attempt_id, json.dumps({"holder": {"holder_id": "real-holder"}, "workspace_epoch": 1})),
        )
        conn.commit()
    with pytest.raises(RuntimeConflictError):
        managed._settle_operation_via_repo(
            repo,
            "op-cas",
            outcome="SUCCEEDED",
            details={"_holder_id": "wrong-holder", "_result_blob": blob, "result": {"ok": True}},
        )
    meta = _metadata(repo.db_path)
    assert "schema_generation" not in meta
    assert _blob_refs(repo.db_path) == {}

    # 3. Blob write failure falls back to inline without raising generation.
    monkeypatch.setattr(managed, "write_tool_result_blob", lambda *_args: (_ for _ in ()).throw(OSError(28, "full")))
    inline_fallback = execute_tool_operation(
        _request(store, attempt_id, "op-fallback", lambda: ToolHandlerOutcome("synthetic_write", True, _BIG_OUTPUT))
    )
    assert inline_fallback.ok is True and inline_fallback.output == _BIG_OUTPUT
    meta = _metadata(repo.db_path)
    assert "schema_generation" not in meta
    assert _blob_refs(repo.db_path) == {}


def test_empty_and_inline_only_dbs_stay_readable_and_writable_by_legacy_3db9d1300(tmp_path):
    legacy_root = _require_legacy_src()
    home, repo, store, _agent_run_id, attempt_id = _chain(tmp_path, "inline_home")

    # Empty DB does not publish generation 2.
    empty_meta = _metadata(repo.db_path)
    assert "schema_generation" not in empty_meta

    # Inline-only DB (<4,000 chars) stays at legacy-compatible generation.
    small = execute_tool_operation(
        _request(store, attempt_id, "op-inline", lambda: ToolHandlerOutcome("synthetic_write", True, "inline-small"))
    )
    assert small.ok is True and small.output == "inline-small"
    assert "schema_generation" not in _metadata(repo.db_path)
    assert _blob_refs(repo.db_path) == {}

    script = """
import json, sys
import agent_py_agent
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)

db_path, attempt_id = sys.argv[1], sys.argv[2]
repo = RuntimeRepository(db_path)
store = ManagedOperationStore(repo)
read_rec = store.get_tool_operation(owner_id="owner-r1", run_id="run-r1", operation_id="op-inline")

def replay_fail():
    raise AssertionError("legacy replay must not re-run handler")

replay = execute_tool_operation(ToolOperationExecutionRequest(
    store=store, store_required=True, owner_id="owner-r1", run_id="run-r1", task_id="task-r1",
    operation_id="op-inline", tool_name="synthetic_write", args_hash="args-op-inline",
    idempotency_key="key-op-inline", idempotency_scope="operation", idempotency_namespace="ns-r1",
    timeout_seconds=30, invoke=replay_fail, attempt_id=attempt_id,
))

calls = [0]
def legacy_invoke():
    calls[0] += 1
    return ToolHandlerOutcome("synthetic_write", True, "written-by-legacy")

created = execute_tool_operation(ToolOperationExecutionRequest(
    store=store, store_required=True, owner_id="owner-r1", run_id="run-r1", task_id="task-r1",
    operation_id="op-legacy-new", tool_name="synthetic_write", args_hash="args-op-legacy-new",
    idempotency_key="key-op-legacy-new", idempotency_scope="operation", idempotency_namespace="ns-r1",
    timeout_seconds=30, invoke=legacy_invoke, attempt_id=attempt_id,
))

print(json.dumps({
    "agent_file": agent_py_agent.__file__,
    "read_output": read_rec.result.get("output"),
    "replay_ok": replay.ok,
    "replay_output": replay.output,
    "replay_executed": replay.handler_executed,
    "created_ok": created.ok,
    "created_output": created.output,
    "legacy_calls": calls[0],
}))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(repo.db_path), attempt_id],
        env=_legacy_env(tmp_path / "legacy_inline_box"),
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["agent_file"].startswith(str(legacy_root))
    assert payload["read_output"] == "inline-small"
    assert payload["replay_ok"] is True and payload["replay_output"] == "inline-small"
    assert payload["replay_executed"] is False
    assert payload["created_ok"] is True and payload["created_output"] == "written-by-legacy"
    assert payload["legacy_calls"] == 1

    # New reader still reads the legacy-written operation cleanly.
    new_rec = store.get_tool_operation(owner_id="owner-r1", run_id="run-r1", operation_id="op-legacy-new")
    assert new_rec is not None and new_rec.result["output"] == "written-by-legacy"


@pytest.mark.parametrize("open_mode", ["init", "existing_only_write"])
@pytest.mark.parametrize("prior_header", [None, "1"])
def test_adopts_sealed_wave2_db_with_unfenced_blobs_even_when_fingerprint_matches(
    tmp_path, open_mode, prior_header
):
    home, repo, store, _agent_run_id, attempt_id = _chain(tmp_path, f"sealed_{open_mode}_{prior_header}")
    settled = execute_tool_operation(
        _request(
            store,
            attempt_id,
            "op-sealed",
            lambda: ToolHandlerOutcome("synthetic_write", True, _BIG_OUTPUT, result_envelope=dict(_ENVELOPE)),
        )
    )
    assert settled.ok is True

    # Simulate sealed 7e9ce4b0b DB: current DDL fingerprint + live blob row, but no generation-2 fence.
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute(
            "DELETE FROM metadata WHERE key IN ('schema_generation', ?, ?)",
            (rt_schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, rt_schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY),
        )
        if prior_header is not None:
            conn.execute("INSERT INTO metadata(key, value) VALUES('schema_generation', ?)", (prior_header,))
        conn.commit()
    fingerprint_before = _metadata(repo.db_path)["sqlite_schema_fingerprint"]

    if open_mode == "init":
        adopted_repo = RuntimeRepository(repo.db_path)
        assert adopted_repo.get_task("missing") is None
    else:
        existing_repo = RuntimeRepository(repo.db_path, existing_only=True)
        # Read-only query does not need to take a write lock; first write fence adopts atomically.
        assert existing_repo.get_task("missing") is None
        existing_repo.create_task(owner_id="owner-r1", task_id="task-adopt-write")

    meta = _metadata(repo.db_path)
    assert meta["sqlite_schema_fingerprint"] == fingerprint_before
    assert meta["schema_generation"] == "2"
    assert meta["tool_result_blob_generation_owner"] == "tool_result_blob.v1"
    assert meta["tool_result_blob_prior_schema_generation"] == ("absent" if prior_header is None else prior_header)


def test_concurrent_writers_readers_and_adoption(tmp_path):
    # Part A: concurrent writers settling large blobs and concurrent readers rehydrating them.
    home, repo, store, _agent_run_id, attempt_id = _chain(tmp_path, "concurrent_rw")
    count = 8

    def write_op(idx: int):
        local_repo = RuntimeRepository(repo.db_path)
        local_store = ManagedOperationStore(local_repo)
        body = f"payload-{idx}-" + _BIG_OUTPUT
        res = execute_tool_operation(
            _request(
                local_store,
                attempt_id,
                f"op-conc-{idx}",
                lambda: ToolHandlerOutcome("synthetic_write", True, body, result_envelope={"idx": idx}),
            )
        )
        return res.ok, res.output

    def read_op(idx: int):
        ro_repo = RuntimeRepository(repo.db_path, read_only=True)
        ro_store = ManagedOperationStore(ro_repo)
        rec = ro_store.get_tool_operation(owner_id="owner-r1", run_id="run-r1", operation_id=f"op-conc-{idx}")
        return rec.result["output"] if rec is not None else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        write_futures = [pool.submit(write_op, idx) for idx in range(count)]
        results = [fut.result(timeout=30) for fut in write_futures]
        assert all(ok and out.startswith(f"payload-{idx}-") for idx, (ok, out) in enumerate(results))
        read_futures = [pool.submit(read_op, idx) for idx in range(count)]
        read_outputs = [fut.result(timeout=30) for fut in read_futures]
        assert all(out == f"payload-{idx}-" + _BIG_OUTPUT for idx, out in enumerate(read_outputs))

    meta = _metadata(repo.db_path)
    assert meta["schema_generation"] == "2"
    assert meta["tool_result_blob_prior_schema_generation"] == "absent"

    # Part B: concurrent adoption of an un-fenced sealed 7e9ce4b0b DB.
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute(
            "DELETE FROM metadata WHERE key IN ('schema_generation', ?, ?)",
            (rt_schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, rt_schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY),
        )
        conn.execute("INSERT INTO metadata(key, value) VALUES('schema_generation', '1')")
        conn.commit()

    with ThreadPoolExecutor(max_workers=6) as pool:
        adopt_futures = [pool.submit(lambda: RuntimeRepository(repo.db_path).get_task("missing")) for _ in range(6)]
        for fut in adopt_futures:
            assert fut.result(timeout=30) is None

    adopted_meta = _metadata(repo.db_path)
    assert adopted_meta["schema_generation"] == "2"
    assert adopted_meta["tool_result_blob_generation_owner"] == "tool_result_blob.v1"
    assert adopted_meta["tool_result_blob_prior_schema_generation"] == "1"


def test_future_generation_greater_than_2_rejected_and_other_stores_stay_at_1(tmp_path):
    # Global non-runtime stores keep supported=1 unchanged.
    with pytest.raises(StoreSchemaNewerError) as global_err:
        require_schema_generation({"schema_generation": 2})
    assert global_err.value.code == "STORE_SCHEMA_NEWER"

    home, repo, _, _agent_run_id, _ = _chain(tmp_path, "future")
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_generation', '3')")
        conn.commit()

    with pytest.raises(StoreSchemaNewerError) as err:
        RuntimeRepository(repo.db_path)
    assert err.value.code == "STORE_SCHEMA_NEWER"
    for kwargs in ({"read_only": True}, {"existing_only": True}):
        with pytest.raises(StoreSchemaNewerError) as err:
            RuntimeRepository(repo.db_path, **kwargs).get_task("missing")
        assert err.value.code == "STORE_SCHEMA_NEWER"

    # Direct commit_tool_result_blob also refuses > 2 without overwriting header.
    _, blob = blobs.externalize_tool_result({"output": _BIG_OUTPUT}, min_chars=1)
    with closing(sqlite3.connect(repo.db_path)) as raw:
        with pytest.raises(StoreSchemaNewerError) as blob_err:
            blobs.commit_tool_result_blob(raw, home, "op-future", blob, shard_locked=True)
        assert blob_err.value.code == "STORE_SCHEMA_NEWER"
    assert _metadata(repo.db_path)["schema_generation"] == "3"

    # Write fence catches mid-borrow upgrade to 3 before committing.
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_generation', '2')")
        conn.commit()
    open_repo = RuntimeRepository(repo.db_path)
    with pytest.raises(StoreSchemaNewerError) as fence_err:
        with open_repo._runtime_connection() as conn:
            with closing(sqlite3.connect(repo.db_path)) as other:
                other.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_generation', '3')")
                other.commit()
            conn.execute("INSERT INTO tasks(task_id, owner_id, created_at, updated_at) VALUES('t-3', 'o', 1, 1)")
    assert fence_err.value.code == "STORE_SCHEMA_NEWER"

    # Invalid non-decimal generation fails closed as STORE_SCHEMA_INVALID.
    with closing(sqlite3.connect(repo.db_path)) as conn:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_generation', 'bad')")
        conn.commit()
    with pytest.raises(ValueError, match="STORE_SCHEMA_INVALID"):
        RuntimeRepository(repo.db_path)


def test_legacy_3db9d1300_refuses_generation_2_db_with_zero_handler_calls(tmp_path):
    legacy_root = _require_legacy_src()
    home, repo, store, _agent_run_id, attempt_id = _chain(tmp_path, "fence_home")

    # Start a pre-opened legacy 3db9d1300 process BEFORE generation bumps to 2, to also verify
    # mid-flight write-fence rejection when an already-open legacy writer invokes execute_tool_operation.
    sentinel = tmp_path / "legacy_handler_calls.log"
    preopen_script = """
import json, sys
from pathlib import Path
import agent_py_agent
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)

db_path, attempt_id, sentinel_path = sys.argv[1], sys.argv[2], Path(sys.argv[3])
repo = RuntimeRepository(db_path)
store = ManagedOperationStore(repo)
print("READY", flush=True)
line = sys.stdin.readline()
assert line.strip() == "GO"

def counted_handler():
    sentinel_path.write_text("EXECUTED\\n", encoding="utf-8")
    return ToolHandlerOutcome("synthetic_write", True, "legacy-ran")

results = []
for op_id in ("op-big", "op-new-after-fence"):
    res = execute_tool_operation(ToolOperationExecutionRequest(
        store=store, store_required=True, owner_id="owner-r1", run_id="run-r1", task_id="task-r1",
        operation_id=op_id, tool_name="synthetic_write", args_hash="args-" + op_id,
        idempotency_key="key-" + op_id, idempotency_scope="operation", idempotency_namespace="ns-r1",
        timeout_seconds=30, invoke=counted_handler, attempt_id=attempt_id,
    ))
    results.append({
        "op_id": op_id,
        "ok": res.ok,
        "error_code": res.error_code,
        "handler_executed": res.handler_executed,
        "output": res.output,
        "result_envelope": res.result_envelope,
        "host_error": res.host_error,
    })

print(json.dumps({"agent_file": agent_py_agent.__file__, "results": results}), flush=True)
"""
    preopen_proc = subprocess.Popen(
        [sys.executable, "-c", preopen_script, str(repo.db_path), attempt_id, str(sentinel)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_legacy_env(tmp_path / "legacy_preopen_box"),
        cwd=str(tmp_path),
    )
    try:
        assert preopen_proc.stdout is not None and preopen_proc.stdin is not None
        ready = preopen_proc.stdout.readline().strip()
        assert ready == "READY", preopen_proc.stderr.read() if preopen_proc.stderr else ready

        # New coordinator settles >4,000 char result with output, result_envelope, and redacted_input.
        settled = execute_tool_operation(
            _request(
                store,
                attempt_id,
                "op-big",
                lambda: ToolHandlerOutcome("synthetic_write", True, _BIG_OUTPUT, result_envelope=dict(_ENVELOPE)),
            )
        )
        assert settled.ok is True
        assert settled.output == _BIG_OUTPUT
        for key, val in _ENVELOPE.items():
            assert settled.result_envelope[key] == val
        assert settled.result_envelope["redacted_input"] == _REDACTED_INPUT
        assert _metadata(repo.db_path)["schema_generation"] == "2"

        # Tell pre-opened legacy process to try execute_tool_operation (replay + new op).
        preopen_proc.stdin.write("GO\n")
        preopen_proc.stdin.flush()
        out_line = preopen_proc.stdout.readline()
        stderr_tail = preopen_proc.stderr.read() if preopen_proc.stderr else ""
        assert preopen_proc.wait(timeout=60) == 0, stderr_tail
        preopen_payload = json.loads(out_line)
        assert preopen_payload["agent_file"].startswith(str(legacy_root))
        for item in preopen_payload["results"]:
            assert item["ok"] is False
            assert item["handler_executed"] is False
            assert item["error_code"] == "TOOL_OPERATION_STORE_UNAVAILABLE"
            assert (
                item["result_envelope"]["tool_operation"]["diagnostic"] == "StoreSchemaNewerError"
                or "STORE_SCHEMA_NEWER" in json.dumps(item, ensure_ascii=False)
            )
        assert not sentinel.exists(), "legacy handler must have 0 executions"
    finally:
        if preopen_proc.poll() is None:
            preopen_proc.kill()
            preopen_proc.wait(timeout=5)

    # Fresh legacy 3db9d1300 subprocess opening generation-2 DB (rw, ro, existing_only) gets STORE_SCHEMA_NEWER
    # (or structured rejection preserving STORE_SCHEMA_NEWER) and 0 handler calls.
    fresh_script = """
import json, sys
from pathlib import Path
import agent_py_agent
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)

db_path, attempt_id, sentinel_path = sys.argv[1], sys.argv[2], Path(sys.argv[3])
outcomes = []
try:
    RuntimeRepository(db_path)
    outcomes.append({"mode": "rw", "unexpected_success": True})
except Exception as exc:
    outcomes.append({"mode": "rw", "type": type(exc).__name__, "code": getattr(exc, "code", None), "msg": str(exc)})

try:
    ro_store = ManagedOperationStore(RuntimeRepository(db_path, read_only=True))
    ro_store.get_tool_operation(owner_id="owner-r1", run_id="run-r1", operation_id="op-big")
    outcomes.append({"mode": "ro", "unexpected_success": True})
except Exception as exc:
    outcomes.append({"mode": "ro", "type": type(exc).__name__, "code": getattr(exc, "code", None), "msg": str(exc)})

ex_store = ManagedOperationStore(RuntimeRepository(db_path, existing_only=True))
res = execute_tool_operation(ToolOperationExecutionRequest(
    store=ex_store, store_required=True, owner_id="owner-r1", run_id="run-r1", task_id="task-r1",
    operation_id="op-big", tool_name="synthetic_write", args_hash="args-op-big",
    idempotency_key="key-op-big", idempotency_scope="operation", idempotency_namespace="ns-r1",
    timeout_seconds=30,
    invoke=lambda: (sentinel_path.write_text("EXECUTED"), ToolHandlerOutcome("synthetic_write", True, "x"))[1],
    attempt_id=attempt_id,
))
outcomes.append({
    "mode": "existing_only",
    "ok": res.ok,
    "error_code": res.error_code,
    "handler_executed": res.handler_executed,
    "result_envelope": res.result_envelope,
    "host_error": res.host_error,
})

print(json.dumps({"agent_file": agent_py_agent.__file__, "outcomes": outcomes}))
"""
    fresh = subprocess.run(
        [sys.executable, "-c", fresh_script, str(repo.db_path), attempt_id, str(sentinel)],
        env=_legacy_env(tmp_path / "legacy_fresh_box"),
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert fresh.returncode == 0, fresh.stderr
    fresh_payload = json.loads(fresh.stdout.strip().splitlines()[-1])
    assert fresh_payload["agent_file"].startswith(str(legacy_root))
    by_mode = {item["mode"]: item for item in fresh_payload["outcomes"]}
    assert by_mode["rw"]["code"] == "STORE_SCHEMA_NEWER" and by_mode["rw"]["msg"] == "STORE_SCHEMA_NEWER"
    assert by_mode["ro"]["code"] == "STORE_SCHEMA_NEWER" and by_mode["ro"]["msg"] == "STORE_SCHEMA_NEWER"
    assert by_mode["existing_only"]["ok"] is False
    assert by_mode["existing_only"]["handler_executed"] is False
    assert by_mode["existing_only"]["error_code"] == "TOOL_OPERATION_STORE_UNAVAILABLE"
    assert (
        by_mode["existing_only"]["result_envelope"]["tool_operation"]["diagnostic"] == "StoreSchemaNewerError"
        or "STORE_SCHEMA_NEWER" in json.dumps(by_mode["existing_only"], ensure_ascii=False)
    )
    assert not sentinel.exists(), "fresh legacy open must have 0 handler executions"

    # New reader returns full output, result_envelope, and redacted_input intact with 0 handler calls.
    ro_store = ManagedOperationStore(RuntimeRepository(repo.db_path, read_only=True))
    for reader_store in (store, ro_store):
        rec = reader_store.get_tool_operation(owner_id="owner-r1", run_id="run-r1", operation_id="op-big")
        assert rec is not None
        assert rec.result["output"] == _BIG_OUTPUT
        for key, val in _ENVELOPE.items():
            assert rec.result["result_envelope"][key] == val
        assert rec.result["redacted_input"] == _REDACTED_INPUT
    replayed = execute_tool_operation(_request(store, attempt_id, "op-big", _unexpected_handler))
    assert replayed.ok is True and replayed.handler_executed is False
    assert replayed.output == _BIG_OUTPUT
    for key, val in _ENVELOPE.items():
        assert replayed.result_envelope[key] == val
    assert replayed.result_envelope["redacted_input"] == _REDACTED_INPUT
