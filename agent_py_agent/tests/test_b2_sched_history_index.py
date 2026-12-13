"""B2 sched: append-aware resumable history index, versioned derived file, paced slices, rollback-safe store.json."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.scheduler import history_index as history_index_module
from agent_py_agent.agent.scheduler import monitor_state
from agent_py_agent.agent.scheduler import repository as repository_module
from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository

_OWNER = dict(owner_provider="feishu", owner_kind="user", owner_id="b2-sched", default_timezone="UTC")
# 3db9d1300 的规则白名单：定义字段 + 当时的运行字段；旧版本拒绝其余任何规则键。
_LEGACY_RULE_KEYS = frozenset({
    "id", "name", "enabled", "schedule", "use_llm", "prompt", "tool", "execution", "execution_target", "policy",
    "precheck", "delivery", "depends_on", "condition", "next_run_at", "last_run_at", "last_run_status",
    "last_error_code", "run_count", "consecutive_failures", "backoff_until", "precheck_checkpoint", "result",
    "definition_generation",
})
_LEGACY_POLICY_KEYS = frozenset({"misfire", "queue_timeout_seconds", "failure_pause_after", "failure_backoff_seconds"})


def _write_history(path: Path, count: int, *, start: int = 0, pad: int = 2000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for index in range(start, start + count):
            handle.write(json.dumps({"run_id": f"hist-{index}", "job_id": "j-old", "status": "done",
                                     "ended_at": 500 + index, "pad": "p" * pad}) + "\n")


def _index(path: Path) -> SchedulerHistoryIndex:
    return SchedulerHistoryIndex(path, {"provider": "feishu", "kind": "user", "id": "b2-sched"},
                                 lambda raw, terminal=True: (None, ""))


def _state(index: SchedulerHistoryIndex) -> dict:
    with closing(index._connect()) as conn:
        return index._state(conn)


def _drain(index: SchedulerHistoryIndex, **budget) -> int:
    rounds = 0
    while not index.backfill(**budget)["complete"]:
        rounds += 1
        assert rounds < 10_000
    return rounds


def test_foreign_append_resumes_from_cursor_without_reset(tmp_path, monkeypatch):
    source = tmp_path / "scheduler" / "history.jsonl"
    _write_history(source, 60)
    index = _index(source)
    puts = []
    original = SchedulerHistoryIndex._put_record
    monkeypatch.setattr(SchedulerHistoryIndex, "_put_record",
                        lambda self, conn, state, raw, position, length, line=None: (
                            puts.append(raw["run_id"]), original(self, conn, state, raw, position, length, line)))
    index.backfill(max_rows=8)
    generation, cursor = _state(index)["generation"], _state(index)["cursor"]
    assert 0 < cursor < source.stat().st_size
    for extra in range(5):  # 外部写者每轮之间追加一行：旧实现每次都从0重放并换代。
        _write_history(source, 1, start=1000 + extra)
        result = index.backfill(max_rows=8)
        state = _state(index)
        assert state["generation"] == generation
        assert state["cursor"] >= cursor + result["bytes"] - 1 and result["bytes"] > 0
        cursor = state["cursor"]
    _drain(index, max_rows=8)
    assert _state(index)["generation"] == generation
    # 工作量只随行数增长：每行恰好回放一次，与外部追加次数无关。
    assert len(puts) == 65 and len(set(puts)) == 65


def test_rewrite_resets_and_purges_stale_generation_rows(tmp_path):
    source = tmp_path / "scheduler" / "history.jsonl"
    _write_history(source, 40)
    index = _index(source)
    _drain(index)
    first = _state(index)["generation"]
    replacement = source.with_name("history.jsonl.new")
    _write_history(replacement, 30, start=500)
    os.replace(replacement, source)  # 新inode：真实改写，必须退代重放。
    _drain(index, max_rows=16)
    for _ in range(8):
        if not index.backfill(max_rows=16)["purged"]:
            break
    state = _state(index)
    assert state["generation"] == first + 1 and not state.get("stale")
    with closing(sqlite3.connect(index.path)) as conn:
        for table in ("history_effects", "history_line_versions"):
            assert conn.execute(f"SELECT COUNT(*), COUNT(DISTINCT generation), MIN(generation) FROM {table}").fetchone() \
                == (30, 1, first + 1)


def test_repository_construction_runs_no_backfill(tmp_path, monkeypatch):
    root = tmp_path / "scheduler"
    _write_history(root / "history.jsonl", 50)
    calls = []
    monkeypatch.setattr(SchedulerHistoryIndex, "backfill", lambda self, **kw: calls.append(kw) or {})
    SchedulerRepository(root, **_OWNER)
    assert calls == []


def test_maintenance_slice_reuses_one_connection_within_byte_budget(tmp_path, monkeypatch):
    root = tmp_path / "scheduler"
    _write_history(root / "history.jsonl", 400)  # ~0.8 MB: needs several 256 KiB rounds
    repo = SchedulerRepository(root, **_OWNER)
    connects = []
    original = sqlite_pool.open_budgeted_sqlite
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite",
                        lambda path, *a, **k: (connects.append(Path(path).name), original(path, *a, **k))[1])
    monkeypatch.setattr(repository_module, "STORAGE_LANE_SLICE_BYTES", 600_000)
    monkeypatch.setattr(repository_module, "STORAGE_LANE_SLICE_MS", 60_000)
    result = repo._advance_history_index_slice()
    assert result["rounds"] >= 3 and 600_000 <= result["bytes"] < 600_000 + 262_144
    assert connects.count(repo._history_index.path.name) == 1
    assert repo.maintain_history_index()["rounds"] == 1  # 显式维护入口仍是恰好一批


def test_incomplete_index_membership_scans_only_uncovered_tail(tmp_path, monkeypatch):
    root = tmp_path / "scheduler"
    source = root / "history.jsonl"
    _write_history(source, 300)
    repo = SchedulerRepository(root, **_OWNER)
    for _ in range(3):
        repo._history_index.backfill(max_rows=32)
    _write_history(source, 1, start=9000)  # 外部追加后仍可续用已覆盖前缀
    state = _state(repo._history_index)
    start = state["cursor"] - len(bytes.fromhex(state.get("pending") or ""))
    scans = []
    original = repository_module._history_membership_fallback
    monkeypatch.setattr(repository_module, "_history_membership_fallback",
                        lambda path, requested, **kw: (scans.append((set(requested), kw.get("start", 0))),
                                                       original(path, requested, **kw))[1])
    found = repo._history_membership_unlocked(frozenset({"hist-3", "hist-250", "hist-9000", "missing"}))
    assert found == {"hist-3", "hist-250", "hist-9000"}
    # 已覆盖前缀内的命中由索引核验，尾段只从未覆盖起点顺扫一次。
    assert scans == [({"hist-250", "hist-9000", "missing"}, start)] and 0 < start < source.stat().st_size


def _legacy_writer_insert(legacy: Path, history: Path) -> None:
    """3db9d1300 的写法：6列表、按位置 6 值 INSERT。"""
    with closing(sqlite3.connect(legacy)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS history_rows(generation INTEGER, run_id TEXT, job_id TEXT,"
                     "ended_at REAL,payload TEXT,position INTEGER,PRIMARY KEY(generation,run_id))")
        conn.execute("INSERT OR REPLACE INTO history_rows VALUES (?,?,?,?,?,?)",
                     (1, "srun_legacy", "job_legacy", 1.0, "{}", history.stat().st_size))


def test_versioned_index_never_alters_legacy_and_retires_only_rejected_shape(tmp_path):
    root = tmp_path / "scheduler"
    source = root / "history.jsonl"
    _write_history(source, 20)
    legacy = source.with_suffix(".index.sqlite3")
    _legacy_writer_insert(legacy, source)
    before = legacy.read_bytes()
    repo = SchedulerRepository(root, **_OWNER)
    assert repo._history_index.path.name == "history.index.v2.sqlite3"
    while not repo.maintain_history_index()["complete"]:
        pass
    repo.maintain_history_index()
    # 旧版可写的6列库原样保留给回滚，旧写者仍可继续写。
    assert legacy.read_bytes() == before
    _legacy_writer_insert(legacy, source)

    # 已被原地加列的旧库(旧写者会报 10 columns but 6 values)及其派生备份在v2完整后退役。
    with closing(sqlite3.connect(legacy)) as conn, conn:
        conn.execute("ALTER TABLE history_rows ADD COLUMN line_offset INTEGER")
    backup = root / "history.index.sqlite3.b4a.bak"
    backup.write_bytes(b"derived backup")
    _write_history(source, 1, start=777)  # 外部写者出现，完成后重新核对旧派生遗留
    retired = []
    for _ in range(16):
        result = repo.maintain_history_index()
        retired += result.get("retired", [])
        if result["complete"] and not legacy.exists():
            break
    assert {"history.index.sqlite3", "history.index.sqlite3.b4a.bak"} <= set(retired)
    assert not legacy.exists() and not backup.exists() and source.exists()
    _legacy_writer_insert(legacy, source)  # 回滚后的旧写者在新建的6列库上不再崩溃
    assert repo._history_index._complete(_state(repo._history_index),
                                         history_index_module._snapshot(source))


def test_store_json_keeps_rule_runtime_counters_out_of_rule_definitions(tmp_path):
    root = tmp_path / "scheduler"
    repo = SchedulerRepository(root, **_OWNER)
    jobs = [repo.create_job(SchedulerJobCreateRequest(
        name=name, prompt="x", thread_id=f"thread-{name}", source_task_id=f"task-{name}",
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000.0, "timezone": "UTC"},
        skill_refs=[], source_request_id=f"req:{name}", now=900.0))[0] for name in ("m", "single")]
    job_id, single_id = (str(job["job_id"]) for job in jobs)
    streak = {"count": 2, "investigation_status": "none"}
    with repo._mutation_scope() as (store, admission):
        monitor = monitor_state.update_monitor(dict(store["jobs"][job_id]), {}, 950.0)
        monitor["rules"][0]["failure_streak"] = streak
        store["jobs"][job_id] = monitor
        repo._write_store_unlocked(store, admission)
    disk = json.loads((root / "store.json").read_text(encoding="utf-8"))["jobs"]
    persisted = disk[job_id]
    for rule in persisted["rules"]:
        assert set(rule) <= _LEGACY_RULE_KEYS
        assert set(rule["policy"]) <= _LEGACY_POLICY_KEYS
    assert set(disk[single_id]["policy"]) <= _LEGACY_POLICY_KEYS
    assert repo.get_job(single_id)["policy"]["on_failure"] is None
    assert persisted["rule_failure_streaks"] == {"rule1": streak}
    loaded = repo.get_job(job_id)
    assert loaded["rules"][0]["failure_streak"] == streak
    assert loaded["rules"][0]["postcheck"] is None and loaded["rules"][0]["policy"]["on_failure"] is None
    assert "rule_failure_streaks" not in loaded


def test_construction_on_complete_index_takes_no_write_lock_and_builds_nothing(tmp_path, monkeypatch):
    root = tmp_path / "scheduler"
    _write_history(root / "history.jsonl", 5)
    SchedulerRepository(root, **_OWNER)
    statements, opens = [], []
    # 原来只拦截写连接池，遗漏了走独立只读预算的 SQLite 连接。
    original = sqlite3.connect

    def traced(database, *args, **kwargs):
        conn = original(database, *args, **kwargs)
        if "history.index" in Path(str(database).partition("?")[0]).name:
            opens.append(str(database))
            conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    SchedulerRepository(root, **_OWNER)
    assert opens and all("mode=ro" in uri for uri in opens)
    assert any("sqlite_master" in sql and "history_job_status_trigger_time" in sql for sql in statements)
    assert not [s for s in statements if "BEGIN IMMEDIATE" in s or "CREATE" in s.upper()]


def test_restored_history_rechecks_schema_and_never_trusts_progress_after_table_loss(tmp_path):
    source = tmp_path / "scheduler" / "history.jsonl"
    _write_history(source, 3)
    index = _index(source)
    _drain(index)
    for missing in ("INDEX history_job_status_trigger_time", "TABLE history_state", "TABLE history_effects"):
        previous = index.checkpoint()
        assert previous.complete
        replacement = index.path.with_suffix(".restore")
        with closing(sqlite3.connect(index.path)) as old, closing(sqlite3.connect(replacement)) as restored:
            old.backup(restored)
            restored.execute(f"DROP {missing}")
        replacement.chmod(0o600)
        os.replace(replacement, index.path)
        assert not index.checkpoint().complete
        index = _index(source)
        if missing.startswith("TABLE"):
            assert not index.checkpoint().complete
            _drain(index)
            assert index.checkpoint().generation > previous.generation
        else:
            assert index.checkpoint() == previous
        with closing(sqlite3.connect(index.path)) as conn:
            assert conn.execute("SELECT count(*) FROM history_effects WHERE generation=?",
                                (index.checkpoint().generation,)).fetchone()[0] == 3
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (missing.split()[1],)).fetchone()


def test_index_keeps_locators_and_digests_instead_of_payload_copies(tmp_path):
    root = tmp_path / "scheduler"
    repo = SchedulerRepository(root, **_OWNER)
    job, _created = repo.create_job(SchedulerJobCreateRequest(
        name="size", prompt="x", thread_id="thread-size", source_task_id="task-size",
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000.0, "timezone": "UTC"},
        skill_refs=[], source_request_id="req:size", now=900.0))
    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
    for run in repo.reserve_due_runs(now=1000.0):
        claim = repo.claim_run(str(run["run_id"]), lease_seconds=60, now=1001.0)
        repo.mark_run_running(str(claim["run_id"]), str(claim["claim_id"]), now=1002.0)
        repo.finish_run(str(claim["run_id"]), str(claim["claim_id"]),
                        SchedulerRunFinish(status="done", response="r" * 4000, now=1003.0))
    template = json.loads(repo.history_path.read_text(encoding="utf-8").splitlines()[-1])
    with repo.history_path.open("a", encoding="utf-8") as handle:
        for index in range(200):
            handle.write(json.dumps({**template, "run_id": f"srun_{index:032x}", "ended_at": 2000.0 + index},
                                    ensure_ascii=False, sort_keys=True) + "\n")
    while not repo.maintain_history_index()["complete"]:
        pass
    with closing(sqlite3.connect(repo._history_index.path)) as conn:
        stored = sum(conn.execute(f"SELECT COALESCE(SUM(LENGTH(payload)),0) FROM {table}").fetchone()[0]
                     for table in ("history_rows", "history_effects"))
        rows = conn.execute("SELECT COUNT(*) FROM history_rows").fetchone()[0]
    assert rows == 201 and stored <= 64 * rows  # 只有每行一个SHA-256，与行长无关
    page, errors = repo.history(limit=3)
    assert not errors and [row["run_id"] for row in page] == [f"srun_{index:032x}" for index in (199, 198, 197)]
    assert page[0]["response"] == "r" * 4000
    proof = repo._history_index.terminal_run_proof(page[0]["run_id"], thread_id=page[0]["thread_id"], cutoff=1e12)
    assert proof["status"] == "settled" or proof["reason"] != "SCHEDULER_PROOF_SOURCE_CHANGED"


def test_canonical_append_is_the_commit_point_of_history_append(tmp_path, monkeypatch):
    source = tmp_path / "scheduler" / "history.jsonl"
    _write_history(source, 3)
    index = _index(source)
    _drain(index)
    before = source.read_bytes()

    def broken_put(self, *args, **kwargs):
        raise OSError("projection insert failed")

    # 提交点之前的投影失败：操作报错且规范账本一行未写。
    with monkeypatch.context() as patch:
        patch.setattr(SchedulerHistoryIndex, "_put_record", broken_put)
        try:
            index.append([{"run_id": "srun_before", "status": "done"}])
        except OSError:
            pass
        else:
            raise AssertionError("projection failure before the canonical append must raise")
    assert source.read_bytes() == before

    def broken_save(self, conn, state):
        raise sqlite3.OperationalError("disk I/O error")

    # 提交点之后的进度失败：规范行已写，操作不报失败；投影滞后由维护片续跑补齐。
    with monkeypatch.context() as patch:
        patch.setattr(SchedulerHistoryIndex, "_save", broken_save)
        index.append([{"run_id": "srun_after", "status": "done"}])
    assert source.read_bytes().startswith(before) and b"srun_after" in source.read_bytes()[len(before):]
    assert "SCHEDULER_HISTORY_INDEX_INCOMPLETE" in index.read(run_id="srun_after")[1]
    _drain(index)
    rows, errors = index.read(run_id="srun_after")
    assert [row["run_id"] for row in rows] == ["srun_after"] and not errors
