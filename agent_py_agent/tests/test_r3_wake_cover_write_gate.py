"""协调车道覆盖队列时，只有实际写入属于协调器短写门。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import ContextVar
from dataclasses import replace
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.owner_write_errors import ToolWriteContextUnavailable
from agent_py_agent.agent.io import sqlite_scope
from agent_py_agent.agent.subagents.services.persistence import locator_hygiene as hygiene
from agent_py_agent.agent.user_space import directory_paging, kept_files
from agent_py_agent.agent.user_space.storage_lanes import validate_lane_receipt
from agent_py_agent.tests.kept_helpers import kept_exists, put_kept
from agent_py_agent.tests.test_conveyor_m45_locator_lane_retirement import _dedupe_queue
from agent_py_agent.tests.test_nw2_w8_subagent_supervision_and_hygiene import (
    _home_fixture,
    _lane_request,
    _write_projection,
)


def _fixture(tmp_path, commit, *, phase="prepared"):
    home, now = _home_fixture(tmp_path)
    run = _write_projection(home.owner_home_dir, tmp_path, now, run_id="other-run-00000")
    queue = _dedupe_queue(home, 1, phase=phase)
    request = replace(
        _lane_request(home, now, cursor={"wake_pending": True}, max_items=256),
        include_global_indexes=True,
        commit=commit,
        config=SimpleNamespace(retention_scan_slice_ms=30_000),
    )
    return request, run, queue, home.owner_home_dir / "data" / "subagent_wake_cover.sqlite3"


def test_cold_owner_cover_writes_in_short_gate_scan_stays_outside(tmp_path, monkeypatch):
    held = ContextVar("cover_write_held", default=False)
    gate = Lock()

    def commit(operation):
        with gate:
            assert not held.get()
            token = held.set(True)
            try:
                return operation()
            finally:
                held.reset(token)

    request, run, queue, cover = _fixture(tmp_path, commit)
    assert not cover.exists()
    births, sql, pages, sources = [], [], [], []
    original_birth, original_connect = sqlite_scope.ensure_private_sqlite_birth, sqlite3.connect
    original_page, original_read = directory_paging.directory_page, hygiene.read_projection_object
    original_kept_page = kept_files.listing_page
    reading, release = Event(), Event()

    def birth(path, *args, **kwargs):
        created = original_birth(path, *args, **kwargs)
        if path == cover and created:
            births.append(held.get())
        return created

    def connect(target, *args, **kwargs):
        conn = original_connect(target, *args, **kwargs)
        if cover.name in str(target):

            def trace(statement):
                first = statement.lstrip().split(maxsplit=1)[0].upper()
                if first in {"INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP", "REPLACE"}:
                    sql.append((first, held.get()))

            conn.set_trace_callback(trace)
        return conn

    def page(root, parts, *args, **kwargs):
        if root == request.home.owner_home_dir and tuple(parts)[-2:] == ("wake_queue", "dedupe"):
            pages.append(held.get())
        return original_page(root, parts, *args, **kwargs)

    def kept_page(directory, *args, **kwargs):
        if directory == queue:
            pages.append(held.get())
        return original_kept_page(directory, *args, **kwargs)

    def read(path, *args, **kwargs):
        if path.parent == queue:
            sources.append(held.get())
            reading.set()
            assert release.wait(20)
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(sqlite_scope, "ensure_private_sqlite_birth", birth)
    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(directory_paging, "directory_page", page)
    monkeypatch.setattr(kept_files, "listing_page", kept_page)
    monkeypatch.setattr(hygiene, "read_projection_object", read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        scan = pool.submit(hygiene.maintain_subagents_lane, request)
        try:
            assert reading.wait(10)
            assert gate.acquire(blocking=False), "原生 JSON 读取占据了协调器写门"
            gate.release()
            competing = validate_lane_receipt(
                pool.submit(hygiene.maintain_subagents_lane, request).result(timeout=4)
            )
            assert competing["cursor"].get("wake_pending") is True
            assert competing["deleted_items"] == 0 and run.is_dir()
        finally:
            release.set()
        receipt = validate_lane_receipt(scan.result(timeout=10))
    assert receipt["deleted_items"] == 0 and run.is_dir()
    assert pages and sources and not any(pages + sources)
    assert births == [True]
    assert {kind for kind, _ in sql} >= {"CREATE", "INSERT", "UPDATE"}
    assert all(active for _, active in sql), sql
    with closing(original_connect(cover.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT 1 FROM wake_cover_refs WHERE ref=?", (run.name,)).fetchone() == (
            1,
        )


def test_rejected_write_cannot_create_cover_or_retire_referenced_run(tmp_path):
    revoked = ToolWriteContextUnavailable("写入上下文已撤回")

    def reject(_operation):
        raise revoked

    request, run, _, cover = _fixture(tmp_path, reject)
    with pytest.raises(ToolWriteContextUnavailable) as caught:
        hygiene.maintain_subagents_lane(request)
    assert caught.value is revoked
    assert not cover.exists()
    assert run.is_dir()


def test_wake_arriving_after_initial_classification_defers_retirement_without_json_in_gate(
    tmp_path, monkeypatch
):
    held = ContextVar("final_recheck_gate", default=False)

    def commit(operation):
        assert not held.get()
        token = held.set(True)
        try:
            return operation()
        finally:
            held.reset(token)

    request, run, queue, _ = _fixture(tmp_path, commit, phase="published")
    new_wake = queue / "thread.late.json"
    classified, read = hygiene._classify, hygiene.read_projection_object
    sources = []

    def classify(*args, **kwargs):
        result = classified(*args, **kwargs)
        if not kept_exists(new_wake) and result["classification"] in {
            "terminal_slim_candidate",
            "terminal_archive_candidate",
        }:
            assert not held.get()
            put_kept(
                new_wake,
                json.dumps(
                    {
                        "schema_version": "wake_publication.v2",
                        "phase": "prepared",
                        "signal": {"source_agent_id": run.name, "status": "pending"},
                    }
                ).encode("utf-8"),
            )
        return result

    def read_new(path, *args, **kwargs):
        if path == new_wake:
            sources.append(held.get())
        return read(path, *args, **kwargs)

    monkeypatch.setattr(hygiene, "_classify", classify)
    monkeypatch.setattr(hygiene, "read_projection_object", read_new)
    for _ in range(2):
        receipt = validate_lane_receipt(hygiene.maintain_subagents_lane(request))
        assert receipt["deleted_items"] == 0 and (run / "tmp" / "scratch").is_file()
    assert kept_exists(new_wake)
    assert sources and not any(sources), sources
