"""合成单户大引用图构建完成后立刻从常驻字典摘除并释放内存对象。"""
from __future__ import annotations

import gc
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common import runtime_process_discovery as fence
from agent_py_agent.agent.conversation import background_shutdown
from agent_py_agent.agent.io import readonly_sqlite, sqlite_scope
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.memory_store import candidate_pin_index, generation_manifest
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store import retention_scan_budget as budgets
from agent_py_agent.agent.memory_store.candidate_ledger import PlannedIndex, manifest_text
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload
from agent_py_agent.tests.test_memory_candidates import candidate as build_candidate

_PRELOADED = (
    background_shutdown, readonly_sqlite, sqlite_scope, candidate_pin_index, generation_manifest, health_metrics,
)
MAIN = "local/main"
SHORT = state.LOCAL_STORE_SHORT_BODY
THREAD_COUNT = 1200
TASK_COUNT = 500
CANDIDATE_COUNT = 400


class _Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return time.monotonic()


@pytest.fixture(autouse=True)
def _clean_pin_registries(monkeypatch):
    monkeypatch.setattr(budgets, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(
        scan.reference_pins,
        "time",
        SimpleNamespace(time_ns=lambda: time.time_ns() + 60_000_000_000),
    )
    yield
    with scan._PIN_BUILDS_LOCK:
        builds = [
            *scan._PIN_BUILDS.values(),
            *scan._CURRENT_PIN_BUILDS.values(),
            *scan._PARKED_PIN_BUILDS.values(),
        ]
        for registry in (
            scan._PIN_BUILDS,
            scan._CURRENT_PIN_BUILDS,
            scan._PARKED_PIN_BUILDS,
            scan._EXECUTION_PLANS,
            scan._CANDIDATE_NODE_MARKS,
        ):
            registry.clear()
    for build in {id(item): item for item in builds}.values():
        build.close()


def _write_private_bytes(path: Path, raw: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)


def _setup_synthetic_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    threads: int,
    tasks: int,
    candidates: int,
):
    ensured = ensure_my_agent_home(tmp_path.resolve() / "data")
    home = ensured.root
    root = home / "owners" / MAIN
    with RuntimeRepository(root / "runtime.db").transaction() as db:
        db.execute("INSERT INTO metadata VALUES('schema_generation','1')")
    for domain in core.DOMAINS:
        target = root / domain.sources[0].pattern
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        json_io.write_private_json_file_atomic(target, {"example": "synth"})

    view = owner_retention_view(root)
    json_io.write_private_json_file_atomic(view.owner_retention_json, default_retention_payload())

    threads_dir = root / "conversations" / "threads"
    threads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for idx in range(threads):
        tid = f"t-{idx:05d}"
        record = {
            "thread_id": tid,
            "canonical_user_id": "synth-user",
            "created_at": 1_700_000_000.0,
            "updated_at": 1_700_000_000.0,
            "metadata": {"source_refs": [f"thread-ref-{idx}-a", f"thread-ref-{idx}-b"]},
        }
        _write_private_bytes(
            threads_dir / f"{tid}.json",
            json.dumps(record, separators=(",", ":")).encode("utf-8"),
        )

    tasks_day = view.owner_tasks_dir / "2026-01-01"
    tasks_day.mkdir(parents=True, exist_ok=True, mode=0o700)
    for idx in range(tasks):
        work_dir = tasks_day / f"task-{idx:05d}" / "work"
        work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        task_record = {
            "task_id": f"task-{idx:05d}",
            "status": "RUNNING",
            "updated_at": 1_700_000_000.0,
            "source_refs": [f"task-ref-{idx}-a", f"task-ref-{idx}-b"],
        }
        _write_private_bytes(
            work_dir / "state.json",
            json.dumps(task_record, separators=(",", ":")).encode("utf-8"),
        )

    if candidates > 0:
        cand_path = view.owner_memory_candidates_jsonl
        cand_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        planner = PlannedIndex(cand_path)
        trie_root = None
        for idx in range(candidates):
            row = build_candidate(idx)
            trie_root = planner.put(
                trie_root,
                "row/" + row.candidate_id,
                {"position": idx, "record": planner.save_row(row)},
            )
            trie_root = planner.put(trie_root, f"pos/{idx}", row.candidate_id)
        writes, _cleanup = planner.finish(trie_root)
        records_dir = cand_path.parent / (cand_path.name + ".records")
        records_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name, raw in writes.items():
            _write_private_bytes(records_dir / name, raw)
        _write_private_bytes(cand_path, manifest_text(trie_root, candidates).encode("utf-8"))

    store = LocalStore(root / "workspace/runtime/workspaces/ws-synth/local_store/local.db")
    body_paths = []
    for idx in range(4):
        item = store.upsert_record(
            source_type="gateway_request",
            source_id=f"req-{idx}",
            title=f"synth-{idx}",
            content=f"synthetic short body {idx}",
            metadata={"status": "done"},
        )
        body_paths.append(store._content_file(item.id))

    layout = fence.RuntimeLayout(home / "runtime-synth", home)
    proc = fence.RuntimeProcess(os.getpid(), 123, Path(layout.target.name), "target", "exec_path")

    def observe(current, *, inventory_factory):
        assert current == layout and inventory_factory is fence.HostInventory
        return fence.FenceResult("ready", targets=(proc,))

    clock = _Clock()
    monkeypatch.setattr(activation, "time", clock)
    monkeypatch.setattr(activation, "current_layout", lambda: layout)
    monkeypatch.setattr(fence, "discover_runtime_processes", observe)
    monkeypatch.setattr(bodies, "discover_runtime_processes", observe)
    retire = bodies.retire_owner_short_bodies
    later = datetime.now(UTC) + timedelta(days=8)
    monkeypatch.setattr(
        bodies,
        "retire_owner_short_bodies",
        lambda owner_root, local_store, *, now: retire(owner_root, local_store, now=later),
    )
    return home, root, body_paths, clock


def test_pin_builds_released_and_objects_collected_after_owner_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, root, body_paths, clock = _setup_synthetic_home(
        tmp_path,
        monkeypatch,
        threads=THREAD_COUNT,
        tasks=TASK_COUNT,
        candidates=CANDIDATE_COUNT,
    )
    runner = activation.Activation(home)
    with control.ledger(home):
        pass

    gc.collect()
    gc.collect()
    before_objects = len(gc.get_objects())
    mid_objects = before_objects

    completed = False
    for _ in range(512):
        runner.tick()
        with scan._PIN_BUILDS_LOCK:
            in_flight = (
                scan._CURRENT_PIN_BUILDS.get(root)
                or scan._PIN_BUILDS.get(root)
                or scan._PARKED_PIN_BUILDS.get(root)
            )
            in_flight_units = len(in_flight.units) if in_flight is not None else 0
            has_cand_index = in_flight is not None and in_flight.candidate_index is not None
        if in_flight_units >= 1500 and has_cand_index and mid_objects == before_objects:
            gc.collect()
            mid_objects = len(gc.get_objects())
        domain_status = control.status(home, owner=MAIN)["domains"].get(SHORT.name, {})
        if domain_status.get("state") == "activated" and domain_status.get("reason") == "ready":
            completed = True
            break
        if runner.idle:
            clock.now = max(clock.now + 60.0, runner._wake_at + 1.0)

    assert completed, f"owner maintenance did not reach complete: {control.status(home, owner=MAIN)}"
    assert all(not path.exists() for path in body_paths)
    assert mid_objects - before_objects >= 10_000, (
        f"synthetic pin graph too small: before={before_objects}, mid={mid_objects}"
    )

    gc.collect()
    gc.collect()
    after_objects = len(gc.get_objects())
    print(f"\n[pin_builds_gc] before={before_objects} mid={mid_objects} after={after_objects}")

    with scan._PIN_BUILDS_LOCK:
        resident_keys = (
            root in scan._CURRENT_PIN_BUILDS,
            root in scan._PIN_BUILDS,
            root in scan._PARKED_PIN_BUILDS,
        )
    within_band = abs(after_objects - before_objects) <= before_objects * 0.05
    assert resident_keys == (False, False, False) and within_band, (
        f"resident={resident_keys} gc_objects=(before={before_objects}, mid={mid_objects}, after={after_objects})"
    )
