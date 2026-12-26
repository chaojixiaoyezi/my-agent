from __future__ import annotations

import collections
import hashlib
import json
import os
import time

import pytest

from agent_py_agent.agent.user_space import storage_migration as sm


@pytest.fixture(autouse=True)
def _fresh_process_state(monkeypatch):
    monkeypatch.setattr(sm, "_STARTED", set())
    monkeypatch.setattr(sm, "_SOURCE_SIGNATURES", {})
    monkeypatch.setattr(sm, "_PAUSED", {})
    monkeypatch.setattr(sm, "_QUIET", {})
    monkeypatch.setattr(sm, "_MANIFEST_CACHE", {})
    monkeypatch.setattr(sm, "_CAUGHT_UP", {})
    monkeypatch.setattr(sm, "_FOREGROUND", {"active": 0, "arrivals": 0})
    monkeypatch.setattr(sm, "_OWNER_FACTS", collections.OrderedDict())
    monkeypatch.setattr(sm, "_RESUME", {})


def _write_segment(root, relative, records):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"".join(json.dumps({"payload": r, "source_offset": i}).encode() + b"\n" for i, r in enumerate(records))
    path.write_bytes(data)
    return {"relative_path": relative, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "rows": len(records),
            "period": "2026-11", "first_offset": 0, "end_offset": len(records)}


class _FakeSource:
    """Archives a list of records in fixed batches; mimics the §C domain step contract."""

    def __init__(self, root, domain, total, batch, generation="gen-1"):
        self.root, self.domain, self.total, self.batch, self.generation = root, domain, total, batch, generation
        self.calls = []

    def __call__(self, owner_root, *, state, max_rows, max_bytes, deadline, should_yield):
        self.calls.append(dict(state))
        start = state.get("source_highwater", 0) if state.get("source_generation") == self.generation else 0
        if should_yield():
            return {"source_generation": self.generation, "snapshot_end": self.total, "source_highwater": start,
                    "new_segments": [], "rows": 0, "bytes": 0, "yielded": True, "complete": False, "error": None}
        end = min(self.total, start + self.batch)
        segments = []
        if end > start:
            segments.append(_write_segment(self.root, f"data/{self.domain}/archive/2026-11/{start}-{end}.jsonl",
                                           [{"id": i} for i in range(start, end)]))
        return {"source_generation": self.generation, "snapshot_end": self.total, "source_highwater": end,
                "new_segments": segments, "rows": end - start, "bytes": 0, "yielded": False,
                "complete": end == self.total, "error": None}


def _run(root, **overrides):
    options = dict(max_rows=100, max_bytes=1 << 20, slice_seconds=1.0, cpu_budget=1.0)
    options.update(overrides)
    return sm.run_storage_migration_slice(root, **options)


def _run_on(root, domain, **overrides):
    """Point the cursor at one domain first (the orchestrator itself rotates after every stepped slice)."""
    sm.update_manifest(root, lambda data: data.update(cursor={"next_domain": domain}))
    return _run(root, **overrides)


def _stored_baseline(root, domain="runtime"):
    """The caught-up baseline lives in the per-owner checkpoint (B2-MIGRATION-03 checkpoint/catalog split)."""
    return ((sm._load_checkpoint(root)[0].get("domains") or {}).get(domain) or {}).get("caught_up")


def test_manifest_roundtrip_and_corrupt_manifest_fails_closed(tmp_path):
    assert sm.read_manifest(tmp_path)["domains"] == {}
    sm.update_manifest(tmp_path, lambda data: data["domains"].update(audit={"state": "detected"}))
    current = sm.read_manifest(tmp_path)
    assert current["revision"] == 1 and current["domains"]["audit"]["state"] == "detected"
    sm.manifest_path(tmp_path).write_text("{not json")
    with pytest.raises(sm.StorageMigrationError) as caught:
        sm.read_manifest(tmp_path)
    assert caught.value.code == "STORAGE_MIGRATION_MANIFEST_UNREADABLE"


def test_verify_segment_rejects_escape_missing_date_symlink_and_digest_mismatch(tmp_path):
    good = _write_segment(tmp_path, "data/audit/archive/2026-11/a.jsonl", [{"id": 1}, {"id": 2}])
    assert sm.verify_segment(tmp_path, good)["rows"] == 2
    undated = _write_segment(tmp_path, "data/audit/archive/a.jsonl", [{"id": 1}])
    for bad in ({**good, "relative_path": "../x/2026-11/a.jsonl"}, undated, {**good, "sha256": "0" * 64}):
        with pytest.raises(sm.StorageMigrationError):
            sm.verify_segment(tmp_path, bad)
    link = tmp_path / "data/audit/archive/2026-11/link.jsonl"
    os.symlink(tmp_path / good["relative_path"], link)
    with pytest.raises(sm.StorageMigrationError):
        sm.verify_segment(tmp_path, {**good, "relative_path": "data/audit/archive/2026-11/link.jsonl"})


def test_slices_archive_to_verified_and_resume_after_restart(tmp_path, monkeypatch):
    source = _FakeSource(tmp_path, "scheduler", total=250, batch=100)
    monkeypatch.setattr(sm, "_resolve", lambda domain: source if domain == "scheduler" else None)
    _run(tmp_path, max_bytes=1)
    first = sm.read_manifest(tmp_path)["domains"]["scheduler"]
    assert first["state"] == "copying" and first["source_highwater"] == 100 and len(first["sealed_segments"]) == 1
    for state in (sm._STARTED, sm._SOURCE_SIGNATURES, sm._PAUSED, sm._QUIET, sm._MANIFEST_CACHE, sm._CAUGHT_UP):
        state.clear()  # simulated process restart: the first slice records a resume receipt at the committed offset
    _run_on(tmp_path, "scheduler", max_bytes=1)
    second = sm.read_manifest(tmp_path)
    resumed = second["domains"]["scheduler"]
    assert resumed["last_resume"]["start_offset"] == 100 and resumed["source_highwater"] == 200
    assert second["contract_observations"]["restart_resume"]["resumes"] == 1
    _run_on(tmp_path, "scheduler", max_bytes=1)
    done = sm.read_manifest(tmp_path)["domains"]["scheduler"]
    assert done["state"] == "verified" and done["source_highwater"] == done["snapshot_end"] == 250
    assert sum(s["rows"] for s in done["sealed_segments"]) == 250
    assert sm.read_manifest(tmp_path)["cursor"]["next_domain"] == "runtime"


def test_foreground_activity_pauses_one_slice_then_resumes_within_cpu_budget(tmp_path, monkeypatch):
    source = _FakeSource(tmp_path, "scheduler", total=1000, batch=50)
    monkeypatch.setattr(sm, "_resolve", lambda domain: source if domain == "scheduler" else None)
    sm.note_foreground_start()
    assert _run(tmp_path, cpu_budget=0.5, max_bytes=1)["yielded"] is True
    assert source.calls == []  # paused before touching the source
    receipt = _run(tmp_path, cpu_budget=0.5, max_bytes=1)  # never two pauses in a row: progress under sustained load
    sm.note_foreground_end()
    # the request was already in progress when this slice started: a full slice, no yield inside it
    assert receipt["yielded"] is False and receipt["rows"] == 50
    _run_on(tmp_path, "scheduler", cpu_budget=0.5, max_bytes=1)
    observed = sm.read_manifest(tmp_path)["contract_observations"]["foreground_yield"]
    assert observed["foreground_arrivals"] >= 1 and observed["paused_slices"] >= 1
    assert observed["background_resume_count"] >= 1 and observed["effective_cpu_budget"] == 0.5
    assert observed["cpu_time_in_budget"] is True


def test_external_source_write_between_slices_counts_as_foreground_arrival(tmp_path, monkeypatch):
    history = tmp_path / "data" / "scheduler" / "history.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text('{"run_id": "a"}\n')
    source = _FakeSource(tmp_path, "scheduler", total=300, batch=100)
    monkeypatch.setattr(sm, "_resolve", lambda domain: source if domain == "scheduler" else None)
    _run(tmp_path, max_bytes=1)
    with history.open("a") as handle:
        handle.write('{"run_id": "b"}\n')
    assert _run_on(tmp_path, "scheduler", max_bytes=1)["yielded"] is True
    assert _run_on(tmp_path, "scheduler", max_bytes=1)["yielded"] is False
    observed = sm.read_manifest(tmp_path)["contract_observations"]["foreground_yield"]
    assert observed["foreground_arrivals"] == 1 and observed["background_resume_count"] == 1


def test_bad_segment_does_not_advance_highwater_and_missing_domain_is_reported(tmp_path, monkeypatch):
    source = _FakeSource(tmp_path, "scheduler", total=100, batch=100)

    def corrupting(owner_root, **options):
        result = source(owner_root, **options)
        result["new_segments"][0]["sha256"] = "f" * 64
        return result

    monkeypatch.setattr(sm, "_resolve", lambda domain: corrupting if domain == "scheduler" else None)
    assert _run(tmp_path)["error"] == "STORAGE_MIGRATION_SEGMENT_MISMATCH"
    entry = sm.read_manifest(tmp_path)["domains"]["scheduler"]
    assert int(entry.get("source_highwater") or 0) == 0 and entry["last_error"]["code"] == "STORAGE_MIGRATION_SEGMENT_MISMATCH"
    sm.update_manifest(tmp_path, lambda data: data.update(cursor={"next_domain": "runtime"}))
    assert _run(tmp_path)["error"] == "STORAGE_MIGRATION_DOMAIN_UNAVAILABLE"
    assert sm.read_manifest(tmp_path)["cursor"]["next_domain"] == "audit"


def test_page_reclaim_facts_accumulate_with_slice_maximum(tmp_path, monkeypatch):
    source = _FakeSource(tmp_path, "runtime", total=10, batch=10)

    def reclaiming(owner_root, **options):
        result = source(owner_root, **options)
        result["page_reclaim"] = {"eligible_freelist_before": 900, "pages_released": 256, "configured_page_limit": 256,
                                  "maximum_slice_pages": 256}
        return result

    monkeypatch.setattr(sm, "_resolve", lambda domain: reclaiming if domain == "runtime" else None)
    sm.update_manifest(tmp_path, lambda data: data.update(cursor={"next_domain": "runtime"}))
    _run(tmp_path)
    reclaim = sm.read_manifest(tmp_path)["contract_observations"]["runtime_page_reclaim"]
    assert reclaim["pages_released"] == 256 and reclaim["maximum_slice_pages"] <= reclaim["configured_page_limit"]


@pytest.mark.parametrize(("keep_generation", "failure", "expected"), [
    # scheduler shape: the step could not even identify its source, so success fields are empty
    (False, {"code": "SCHEDULER_ARCHIVE_SLICE_FAILED", "message": "OSError"}, "SCHEDULER_ARCHIVE_SLICE_FAILED"),
    # audit/tools shape: success fields echo the previous coverage next to the error
    (True, {"code": "source_unreadable", "message": "PermissionError"}, "source_unreadable"),
    (True, "boom", "STORAGE_MIGRATION_STEP_INVALID"),
])
def test_domain_error_receipt_keeps_coverage_rotates_and_recovers(tmp_path, monkeypatch, keep_generation, failure,
                                                                  expected):
    source = _FakeSource(tmp_path, "scheduler", total=300, batch=100)
    armed = {"fault": False}

    def step(owner_root, **options):
        if not armed["fault"]:
            return source(owner_root, **options)
        armed["fault"] = False
        state = options["state"]
        generation = state["source_generation"] if keep_generation else ""
        highwater = state["source_highwater"] if keep_generation else 0
        return {"source_generation": generation, "snapshot_end": highwater, "source_highwater": highwater,
                "new_segments": [], "rows": 0, "bytes": 0, "yielded": False, "complete": False, "error": failure}

    monkeypatch.setattr(sm, "_resolve", lambda domain: step if domain == "scheduler" else None)
    _run(tmp_path, max_bytes=1)
    armed["fault"] = True
    receipt = _run_on(tmp_path, "scheduler", max_bytes=1)
    assert receipt["error"] == expected and receipt["rows"] == 0 and receipt["complete"] is False
    manifest = sm.read_manifest(tmp_path)
    entry = manifest["domains"]["scheduler"]
    assert entry["last_error"]["code"] == expected
    assert (entry["state"], entry["source_generation"], entry["source_highwater"]) == ("copying", "gen-1", 100)
    assert len(entry["sealed_segments"]) == 1 and manifest["cursor"]["next_domain"] == "runtime"
    retry = _run_on(tmp_path, "scheduler", max_bytes=1)
    entry = sm.read_manifest(tmp_path)["domains"]["scheduler"]
    assert retry["error"] is None and retry["rows"] == 100
    assert entry["last_error"] is None and entry["source_highwater"] == 200


def test_blocked_backlogged_or_failing_domain_never_starves_its_neighbours(tmp_path, monkeypatch):
    sources = {name: _FakeSource(tmp_path, name, total=1000, batch=100) for name in ("scheduler", "audit")}

    def blocked_runtime(owner_root, **options):  # stops before an unsettled first row: no rows, never complete
        return {"source_generation": "rt-1", "snapshot_end": 40, "source_highwater": 0, "new_segments": [], "rows": 0,
                "bytes": 0, "yielded": False, "complete": False, "error": None}

    def failing_tools(owner_root, **options):
        raise OSError(5, "Input/output error")

    steps = {**sources, "runtime": blocked_runtime, "tools": failing_tools}
    monkeypatch.setattr(sm, "_resolve", steps.get)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "telemetry").write_text("")  # the tools source path cannot even be stat'ed
    receipts = [_run(tmp_path, max_bytes=1) for _ in range(8)]
    assert [r["domain"] for r in receipts] == list(sm.DOMAIN_ORDER) * 2
    assert [r["rows"] for r in receipts] == [100, 0, 100, 0] * 2
    assert {r["error"] for r in receipts if r["domain"] == "tools"} == {"STORAGE_MIGRATION_SLICE_FAILED"}
    domains = sm.read_manifest(tmp_path)["domains"]
    assert domains["scheduler"]["source_highwater"] == domains["audit"]["source_highwater"] == 200
    # the blocked runtime domain sealed nothing: nothing of it is published (its progress waits in the checkpoint)
    assert domains.get("runtime", {}).get("source_highwater", 0) == 0 and domains.get("runtime", {}).get("last_error") is None
    assert "OSError" in domains["tools"]["last_error"]["message"] and "source_highwater" not in domains["tools"]


def test_domain_state_is_published_with_coverage_and_handed_back(tmp_path, monkeypatch):
    source = _FakeSource(tmp_path, "runtime", total=300, batch=100)
    seen = []
    replies = [{"pending": [3]}, None, "not-a-mapping"]

    def stateful(owner_root, **options):
        seen.append(options["state"].get("domain_state"))
        result = source(owner_root, **options)
        reply = replies[len(seen) - 1]
        if reply is not None:
            result["domain_state"] = reply
        return result

    monkeypatch.setattr(sm, "_resolve", lambda domain: stateful if domain == "runtime" else None)
    for _ in replies:
        _run_on(tmp_path, "runtime", max_bytes=1)
    entry = sm.read_manifest(tmp_path)["domains"]["runtime"]
    assert seen == [None, {"pending": [3]}, {"pending": [3]}]
    assert entry["domain_state"] == {"pending": [3]} and entry["source_highwater"] == 200
    assert entry["last_error"]["code"] == "STORAGE_MIGRATION_STEP_INVALID"


def test_resealing_a_published_path_with_different_bytes_is_refused(tmp_path, monkeypatch):
    calls = []

    def overwriting(owner_root, **options):  # a new generation that reuses an already published segment path
        calls.append(1)
        segment = _write_segment(tmp_path, "data/scheduler/archive/2026-11/history-0-1.jsonl", [{"id": len(calls)}])
        return {"source_generation": f"gen-{len(calls)}", "snapshot_end": 1, "source_highwater": 1,
                "new_segments": [segment], "rows": 1, "bytes": 0, "yielded": False, "complete": True, "error": None}

    monkeypatch.setattr(sm, "_resolve", lambda domain: overwriting if domain == "scheduler" else None)
    calls.append(0)  # a 78aee35b1 catalog published the step's own segment name
    legacy = _write_segment(tmp_path, "data/scheduler/archive/2026-11/history-0-1.jsonl", [{"id": 1}])
    sm.update_manifest(tmp_path, lambda data: data["domains"].update(scheduler={
        "state": "verified", "source_generation": "gen-1", "snapshot_end": 1, "source_highwater": 1,
        "verified_once": True, "sealed_segments": [{**legacy, "source_generation": "gen-1"}]}))
    first = sm.read_manifest(tmp_path)["domains"]["scheduler"]["sealed_segments"][0]["sha256"]
    later = time.time() + 40 * 86400  # the caught-up domain is stepped again at the next month
    assert _run_on(tmp_path, "scheduler", now=later)["error"] == "STORAGE_MIGRATION_SEGMENT_CONFLICT"
    entry = sm.read_manifest(tmp_path)["domains"]["scheduler"]
    assert entry["source_generation"] == "gen-1" and [item["sha256"] for item in entry["sealed_segments"]] == [first]


def test_quiet_passes_leave_the_manifest_untouched_and_a_later_append_still_resumes(tmp_path, monkeypatch):
    sources = {name: _FakeSource(tmp_path, name, total=200 if name == "scheduler" else 0, batch=100)
               for name in sm.DOMAIN_ORDER}
    monkeypatch.setattr(sm, "_resolve", sources.get)
    for _ in range(8):  # scheduler needs two slices; the empty domains verify on their first visit
        _run(tmp_path)
    path = sm.manifest_path(tmp_path)
    settled = sm.read_manifest(tmp_path)
    assert {entry["state"] for entry in settled["domains"].values()} == {"verified"}
    before = os.stat(path)
    writes, reads = [], []
    # 清单每次整份替换都走带落盘等待的私有写入，数清单要看这一个入口。
    real_write, real_read = sm.write_private_json_file_atomic_unlocked, sm.read_manifest
    monkeypatch.setattr(sm, "write_private_json_file_atomic_unlocked",
                        lambda *args: (writes.append(1) if args[0] == path else None, real_write(*args))[1])
    monkeypatch.setattr(sm, "read_manifest", lambda root: (reads.append(1), real_read(root))[1])
    receipts = [_run(tmp_path) for _ in range(3 * len(sm.DOMAIN_ORDER))]  # three idle passes over four domains
    after = os.stat(path)
    assert writes == [] and reads == []  # no replacement and no full re-parse of the catalog
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    assert [receipt["domain"] for receipt in receipts] == list(sm.DOMAIN_ORDER) * 3  # rotation kept in memory
    sources["scheduler"].total = 250  # an append arrives: the history file appears on disk
    history = tmp_path / "data" / "scheduler" / "history.jsonl"
    history.write_bytes(b'{"run_id": "late"}\n')
    resumed = [_run(tmp_path) for _ in range(len(sm.DOMAIN_ORDER))]  # one foreground pause, then the catch-up
    assert sum(receipt.get("rows", 0) for receipt in resumed) == 50 and len(writes) == 1
    manifest = sm.read_manifest(tmp_path)
    assert manifest["domains"]["scheduler"]["source_highwater"] == 250
    assert manifest["revision"] == settled["revision"] + 1
    folded, earlier = (data["contract_observations"]["foreground_yield"] for data in (manifest, settled))
    # the pause taken in memory before the catch-up is folded into that one write
    assert (folded["foreground_arrivals"], folded["paused_slices"]) == (
        earlier["foreground_arrivals"] + 1, earlier["paused_slices"] + 1)
    assert folded["slices"] > earlier["slices"]


def test_caught_up_domain_waits_for_a_full_slice_of_growth_a_new_month_or_a_replaced_source(tmp_path, monkeypatch):
    source = _FakeSource(tmp_path, "audit", total=10, batch=100)
    monkeypatch.setattr(sm, "_resolve", lambda domain: source if domain == "audit" else None)
    log = tmp_path / "logs" / "audit" / "audit.jsonl"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"x" * 10)
    january, february = 1_767_225_600.0, 1_769_904_000.0  # 2026-01-01 and 2026-02-01 UTC

    def visit(**overrides):
        sm._PAUSED.clear()  # isolate the catch-up rule from the foreground pause rule
        sm._SOURCE_SIGNATURES.clear()
        return _run_on(tmp_path, "audit", **{"max_bytes": 64, "now": january, **overrides})

    visit()
    calls = len(source.calls)
    with log.open("ab") as handle:
        handle.write(b"y" * 32)  # below one slice of bytes: the rows stay in the hot source
    assert visit()["rows"] == 0 and len(source.calls) == calls
    with log.open("ab") as handle:
        handle.write(b"z" * 32)  # 64 bytes of growth: a full slice is pending
    visit()
    assert len(source.calls) == calls + 1
    visit(now=february)  # a new month seals the tail even when it is small
    assert len(source.calls) == calls + 2
    visit(now=february)  # same month, no growth: nothing to do
    assert len(source.calls) == calls + 2
    replacement = log.with_name("audit.jsonl.new")
    replacement.write_bytes(log.read_bytes())
    os.replace(replacement, log)  # same size, new inode: a new source generation is stepped at once
    visit(now=february)
    assert len(source.calls) == calls + 3


def test_store_preimage_is_verified_and_published_once(tmp_path, monkeypatch):
    source = _FakeSource(tmp_path, "scheduler", total=100, batch=100)
    monkeypatch.setattr(sm, "_resolve", lambda domain: source if domain == "scheduler" else None)
    preimage = tmp_path / "data" / "scheduler" / "store.preimage.json"
    preimage.parent.mkdir(parents=True, exist_ok=True)
    preimage.write_bytes(b'{"schema_version": 3}\n')
    digest = hashlib.sha256(preimage.read_bytes()).hexdigest()
    relative = "data/scheduler/store.preimage.json"
    receipts = [{"relative_path": relative, "sha256": "0" * 64}, {"relative_path": relative, "sha256": digest, "revision": 7}]
    calls = []

    def hook(owner_root):
        calls.append(owner_root)
        return receipts[len(calls) - 1]

    monkeypatch.setattr(sm, "_resolve_binding", lambda target: hook if target == sm.STORE_SNAPSHOT_BINDING else None)
    _run(tmp_path)  # a receipt that does not match the bytes is never published; the domain still advances
    manifest = sm.read_manifest(tmp_path)
    assert manifest["store_snapshot"] is None and manifest["domains"]["scheduler"]["source_highwater"] == 100
    assert manifest["store_snapshot_error"]["code"] == "STORAGE_MIGRATION_STORE_SNAPSHOT_FAILED"
    for _ in range(2):
        _run_on(tmp_path, "scheduler")
    manifest = sm.read_manifest(tmp_path)
    assert manifest["store_snapshot"]["sha256"] == digest and manifest["store_snapshot"]["relative_path"] == relative
    assert manifest["store_snapshot"]["revision"] == 7 and "store_snapshot_error" not in manifest
    assert len(calls) == 2  # published once, never asked again


def test_domain_bindings_resolve_to_the_slice_contract():
    import inspect

    for domain in sm.DOMAIN_ORDER:
        step = sm._resolve(domain)
        assert callable(step), domain
        parameters = inspect.signature(step).parameters
        assert next(iter(parameters)) == "owner_root"
        keyword_only = {name for name, parameter in parameters.items() if parameter.kind is parameter.KEYWORD_ONLY}
        assert keyword_only == {"state", "max_rows", "max_bytes", "deadline", "should_yield"}, domain
    assert callable(sm._resolve_binding(sm.STORE_SNAPSHOT_BINDING))


def test_gateway_controller_waits_for_ready_rotates_owners_and_idles_after_a_quiet_pass(tmp_path, monkeypatch):
    import threading
    from types import SimpleNamespace

    from agent_py_agent.agent.owner_wake_discovery import (
        OwnerHomeDiscoveryPage,
        OwnerHomeDiscoveryTarget,
    )
    from agent_py_agent.cli import gateway_loops

    owners = [tmp_path / "a", tmp_path / "b"]
    for owner in owners:
        owner.mkdir()
    pages = {None: (owners[0], "a"), "a": (owners[1], "b"), "b": (None, None)}

    def discover(owners_dir, *, limit, after_cursor):
        home, cursor = pages[after_cursor]
        targets = () if home is None else (OwnerHomeDiscoveryTarget(identity=cursor, home_dir=home),)
        return OwnerHomeDiscoveryPage(targets=targets, next_cursor=cursor, scanned=len(targets))

    work = {str(owners[0]): 2, str(owners[1]): 0}
    calls = []

    def fake_slice(owner_root, **options):
        calls.append(str(owner_root))
        remaining = work[str(owner_root)]
        if remaining:
            work[str(owner_root)] -= 1
            return {"domain": "scheduler", "yielded": False, "error": None, "segments": 1, "complete": False}
        return {"domain": "scheduler", "yielded": False, "error": None, "segments": 0, "complete": True}

    monkeypatch.setattr(gateway_loops, "discover_owner_home_page", discover)
    monkeypatch.setattr(sm, "run_storage_migration_slice", fake_slice)
    ready = threading.Event()
    config = SimpleNamespace(storage_migration_cpu_budget_percent=25, retention_scan_slice_entries=128,
                             retention_scan_slice_bytes=8 << 20, retention_scan_slice_ms=25,
                             owner_maintenance_scan_interval_seconds=60.0)
    agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owners_dir=tmp_path))
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda context: agent)
    controller = gateway_loops._GatewayStorageMigrationController(SimpleNamespace(cold_start_ready_event=ready))
    assert controller.cpu_budget == 0.25
    stop = threading.Event()
    stop.set()
    controller.run(stop)  # never ready: returns without touching any owner
    assert calls == []
    results = [controller.tick() for _ in range(18)]
    # 每个 owner 一轮只取四个域的片，有进展也消耗该 owner 的轮转机会。
    assert calls == ([str(owners[0])] * 4 + [str(owners[1])] * 4) * 2
    assert results == [True] * 17 + [False]
    config.storage_migration_cpu_budget_percent = 0
    assert gateway_loops._start_storage_migration_loop(SimpleNamespace(cold_start_ready_event=ready), stop) is None


def test_gateway_ready_idle_installs_legacy_indexes_on_both_owner_paths(tmp_path, monkeypatch):
    from threading import Event, Thread
    from types import SimpleNamespace

    from agent_py_agent.agent.runtime_db.operation_index_contract import (
        TOOL_OPERATION_CREATED_INDEX,
    )
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade
    from agent_py_agent.cli import gateway_loops

    owners = tmp_path / "owners"
    local = owners / "local/main"
    feishu = owners / "providers/feishu/users/ou_stage12_auto"
    repositories = {}
    installed = {home: Event() for home in (local, feishu)}
    for home in installed:
        home.mkdir(parents=True)
        repository = repositories[home] = RuntimeRepository(home / "runtime.db")
        with repository.transaction() as conn:
            conn.execute(f"DROP INDEX {TOOL_OPERATION_CREATED_INDEX}")

    def report(owner, operation, result):
        if operation == "runtime_index" and result["status"] == "installed":
            installed[owner].set()

    monkeypatch.setattr(AutomaticStorageUpgrade, "_report", staticmethod(report))
    monkeypatch.setattr(gateway_loops._GatewayStorageMigrationController, "_run_cold_slices",
                        lambda _controller, stop: stop.wait(10))
    agent = SimpleNamespace(
        config=AgentConfig(owner_maintenance_scan_interval_seconds=1, local_store_shadow_rebuild_budget_seconds=0),
        home_paths=SimpleNamespace(owners_dir=owners, owner_home_dir=local),
    )
    ready, stop = Event(), Event()
    context = SimpleNamespace(agent=agent, cold_start_ready_event=ready)
    controller = gateway_loops._GatewayStorageMigrationController(context)
    thread = Thread(target=controller.run, args=(stop,))
    thread.start()
    try:
        assert not installed[local].wait(0.05)
        with sm.foreground_activity():
            ready.set()
            assert not installed[local].wait(0.05)
        for home, done in installed.items():
            assert done.wait(8), home
            assert repositories[home].operations_created_page(start=0, end=1, limit=1) == []
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_automatic_upgrade_discovers_every_owner_and_store_beyond_old_cursor_limit(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from threading import Event, Thread
    from types import SimpleNamespace

    from agent_py_agent.agent.local_storage import shadow_rebuild
    from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade

    owners = tmp_path / "owners"
    expected = set()
    for number in range(129):
        owner = owners / f"providers/feishu/users/ou_upgrade_{number:03}"
        for period in ("data/local_store", "workspace/runtime/workspaces/current/local_store"):
            db = owner / period / "local.db"
            db.parent.mkdir(parents=True)
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE events(event_id TEXT)")
            expected.add(db)

    stop = Event()
    seen = []

    def observe_store(db, *, cursor, budget, is_idle, directory_page, may_delete):
        assert not cursor and budget.max_items > 0 and is_idle() and may_delete()
        seen.append(db)
        if set(seen) == expected:
            stop.set()
        if len(seen) > len(expected) * 2:
            stop.set()
        return {"removed": 0, "complete": True, "cursor": {}}

    monkeypatch.setattr(shadow_rebuild, "prune_expired_shadow_backups", observe_store)
    agent = SimpleNamespace(config=SimpleNamespace())
    worker = AutomaticStorageUpgrade(agent, owners, None, 0.001)
    thread = Thread(target=worker.run, args=(stop,))
    thread.start()
    try:
        assert stop.wait(30), (len(set(seen)), len(expected))
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive()
    assert len(seen) == len(expected) and set(seen) == expected


def test_automatic_upgrade_reclaims_expired_backup_in_the_same_store(tmp_path):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from agent_py_agent.agent.local_storage.shadow_rebuild import (
        SHADOW_REBUILD_BACKUP_RETENTION_DAYS,
    )
    from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade

    owner = tmp_path / "owner"
    db = owner / "data/local_store/local.db"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE retained(value TEXT)")
    expired = db.with_name(db.name + ".bak-1-" + "a" * 32)
    young = db.with_name(db.name + ".bak-2-" + "b" * 32)
    for backup in (expired, young):
        backup.write_bytes(db.read_bytes())
        backup.chmod(0o600)
    age = time.time() - (SHADOW_REBUILD_BACKUP_RETENTION_DAYS + 1) * 86400
    os.utime(expired, (age, age))
    worker = AutomaticStorageUpgrade(SimpleNamespace(config=SimpleNamespace()), tmp_path / "owners", None, 0.01)
    for _ in range(12):
        if worker._advance_owner(owner, lambda: True):
            break

    assert not expired.exists()
    assert young.read_bytes() == db.read_bytes()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT SQL FROM sqlite_master WHERE name='retained'").fetchone()


@pytest.mark.parametrize("owner_scope", ["local/main", "providers/feishu/users/ou_stage12_auto"])
def test_missing_database_frontend_bounds_recovery_and_keeps_background_cutover_window(
    tmp_path, monkeypatch, owner_scope,
):
    from types import SimpleNamespace

    from agent_py_agent.agent.local_storage import schema, shadow_rebuild
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.settings.defaults import MAX_GATEWAY_CONVERSATION_STATUS_WAIT_SECONDS
    from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade

    owners = tmp_path / "owners"
    owner = owners / owner_scope
    db = owner / "data/local_store/local.db"
    db.parent.mkdir(parents=True)
    journal = shadow_rebuild._journal(db)
    journal.write_bytes(b"pending recovery")
    configured_scan_ms = 75
    config = AgentConfig(
        retention_scan_slice_ms=configured_scan_ms,
        runtime_db_operation_index_budget_ms=0,
        local_store_shadow_rebuild_budget_seconds=60,
        local_store_shadow_rebuild_backoff_initial_seconds=32,
        local_store_shadow_rebuild_backoff_max_seconds=450,
        local_store_shadow_rebuild_owner_quiet_seconds=0,
    )
    worker = AutomaticStorageUpgrade(SimpleNamespace(config=config), owners, owners / "local/main", 0.01)
    measured = []

    def recover(path, *, deadline, switch_only=False):
        assert path == db
        measured.append(("recover", switch_only, deadline - time.monotonic()))
        outcome = "recovery_pending" if switch_only else "verified_candidate_pending"
        return {"outcome": outcome, "recovered": False}

    def rebuild(path, *, fence_window_seconds, **options):
        assert path == db and options["is_idle"]()
        assert options["owner_root"] == owner
        assert options["shadow_backoff_initial_seconds"] == 32
        assert options["shadow_backoff_max_seconds"] == 450
        assert options["shadow_owner_quiet_seconds"] == 0
        measured.append(("rebuild", False, fence_window_seconds))
        return {"status": "deferred"}

    monkeypatch.setattr(shadow_rebuild, "recover_interrupted_shadow_rebuild", recover)
    monkeypatch.setattr(shadow_rebuild, "automatic_shadow_rebuild_step", rebuild)
    monkeypatch.setattr(worker, "_advance_backup_expiration", lambda *_: None)
    assert not schema._recover_missing_shadow_source(db)
    assert journal.read_bytes() == b"pending recovery" and not db.exists()
    for _ in range(12):
        if worker._advance_owner(owner, lambda: True):
            break

    assert [(phase, switch_only) for phase, switch_only, _ in measured] == [
        ("recover", True), ("recover", False), ("rebuild", False),
    ]
    foreground = MAX_GATEWAY_CONVERSATION_STATUS_WAIT_SECONDS
    background = shadow_rebuild.SHADOW_REBUILD_AUTO_SWITCH_WINDOW_SECONDS
    assert foreground < 3 < background
    assert foreground - 0.5 < measured[0][2] <= foreground
    assert background - 0.5 < measured[1][2] <= background
    assert measured[2][2] == background


def test_gateway_controller_counts_only_sealed_progress_and_survives_slice_failures(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.owner_wake_discovery import (
        OwnerHomeDiscoveryPage,
        OwnerHomeDiscoveryTarget,
    )
    from agent_py_agent.cli import gateway_loops

    owners = [tmp_path / "a", tmp_path / "b"]
    for owner in owners:
        owner.mkdir()
    pages = {None: (owners[0], "a"), "a": (owners[1], "b"), "b": (None, None)}

    def discover(owners_dir, *, limit, after_cursor):
        home, cursor = pages[after_cursor]
        targets = () if home is None else (OwnerHomeDiscoveryTarget(identity=cursor, home_dir=home),)
        return OwnerHomeDiscoveryPage(targets=targets, next_cursor=cursor, scanned=len(targets))

    calls, printed = [], []
    # owner a: one foreground pause, then a runtime blocked on an unsettled row and three quiet domains
    script = [{"domain": "runtime", "yielded": True, "reason": "foreground"}] + [
        {"domain": domain, "yielded": domain == "audit", "error": None, "segments": 0, "rows": 0, "complete": False}
        for domain in ("runtime", "audit", "tools", "scheduler")]

    def fake_slice(owner_root, **options):
        calls.append(str(owner_root))
        if str(owner_root) == str(owners[1]):
            raise RuntimeError("manifest store failure")
        return script.pop(0)

    monkeypatch.setattr(gateway_loops, "discover_owner_home_page", discover)
    monkeypatch.setattr(sm, "run_storage_migration_slice", fake_slice)
    monkeypatch.setattr(gateway_loops, "_print_gateway_loop_error", lambda *args: printed.append(args[0]))
    config = SimpleNamespace(storage_migration_cpu_budget_percent=25, retention_scan_slice_entries=128,
                             retention_scan_slice_bytes=8 << 20, retention_scan_slice_ms=25,
                             owner_maintenance_scan_interval_seconds=60.0)
    agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owners_dir=tmp_path))
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda context: agent)
    controller = gateway_loops._GatewayStorageMigrationController(SimpleNamespace(cold_start_ready_event=None))
    results = [controller.tick() for _ in range(7)]
    # the pause is neutral, four zero-row slices move on, the failing owner is skipped once, and the quiet pass idles
    assert calls == [str(owners[0])] * 5 + [str(owners[1])]
    assert results == [True] * 6 + [False]
    assert printed == ["gateway_storage_migration.slice"]


# 2027-01-15 UTC; the fixture operations are 400 days older (past both runtime retention windows).
_RUNTIME_NOW = 1_800_000_000.0
_DAY = 86400.0


# 函数用途: 建一个带真实运行库的私有 owner：若干已结算的旧工具操作，可选一条一直停在 UNKNOWN 的操作。
def _runtime_owner(tmp_path, *, rows=40, stuck=0):
    import sqlite3

    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.user_space.home_layout import home_paths

    home = home_paths(tmp_path / "home")
    home.owner_home_dir.mkdir(parents=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8")
    RuntimeRepository(home.owner_home_dir / "runtime.db")
    conn = sqlite3.connect(home.owner_home_dir / "runtime.db")
    task_columns = {row[1]: "" for row in conn.execute("PRAGMA table_info(tasks)") if row[3] and row[4] is None}
    task_columns.update(task_id="task", owner_id=home.owner_id, thread_id="")
    conn.execute(f"INSERT INTO tasks({','.join(task_columns)}) VALUES({','.join('?' * len(task_columns))})",
                 tuple(task_columns.values()))
    for suffix, status in (("", "done"), ("2", "failed")):
        conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES(?,?,?,1,2)",
                     (f"tr{suffix}", "task", status))
        conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at)"
                     " VALUES(?,?,?,?,1,2)", (f"run{suffix}", f"tr{suffix}", status, f"attempt-run{suffix}"))
        conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at)"
                     " VALUES(?,?,1,?,1,2)", (f"attempt-run{suffix}", f"run{suffix}", status))
    _add_operations(conn, 1, rows, created=_RUNTIME_NOW - 400 * _DAY, stuck=stuck)
    return home, conn


# 函数用途: 追加若干工具操作（编号 start 起），stuck 号那一条停在 UNKNOWN、未结算。
def _add_operations(conn, start, count, *, created, stuck=0, output_bytes=6000):
    for index in range(start, start + count):
        held = index == stuck
        outcome = json.dumps({"schema": "managed_operation.v1", "args_hash": f"h{index}", "result": {
            "ok": True, "output": "x" * output_bytes, "effect_outcome": "confirmed"}})
        conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                     "tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,"
                     "outcome_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (f"op-{index:04d}", "run2" if held else "run", "attempt-run2" if held else "attempt-run", 1,
                      index, "shell", "", "UNKNOWN" if held else "SUCCEEDED", created + index,
                      0.0 if held else created + index + 1, outcome, created + index, created + index + 2))
    conn.commit()
    return start + count


# 函数用途: 读出清单里运行域已发布封存段中的全部操作号。
def _sealed_operation_ids(owner_root, entry):
    found = set()
    for segment in entry.get("sealed_segments", []):
        for line in (owner_root / segment["relative_path"]).read_bytes().splitlines():
            record = json.loads(line)
            found.add(record.get("payload", record)["operation_id"])
    return found


# LLM: B2-MIGRATION-04 (1)：没有 Gateway 的宿主只有 CLI 维护入口；它必须为本 owner 推进迁移，否则保留期门（无清单即覆盖为 0）
#   永远关着、tool_operations 无界增长。推进之后保留通道照常移出旧行，且每一行仍在热库或已发布的封存段里（无损）。
# 函数用途: 验证 CLI 维护入口推进迁移，运行库保留期随之重新打开且无损。
def test_cli_maintenance_migrates_so_runtime_retention_reopens_without_a_gateway(tmp_path):
    from pathlib import Path
    from types import SimpleNamespace

    from agent_py_agent.agent.runtime_db import history_retention as retention
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

    home, conn = _runtime_owner(tmp_path)
    expected = {row[0] for row in conn.execute("SELECT operation_id FROM tool_operations")}
    fields = AgentConfig.__dataclass_fields__
    config = SimpleNamespace(**{key: fields[key].default for key in (
        "storage_migration_cpu_budget_percent", "retention_scan_slice_entries", "retention_scan_slice_bytes",
        "retention_scan_slice_ms")})
    assert config.storage_migration_cpu_budget_percent > 0  # the packaged default keeps the retention gate closed
    agent = SimpleNamespace(home_paths=home, config=config)
    for _ in range(2 * len(sm.DOMAIN_ORDER)):
        owner_maintenance.maybe_run_cli_owner_maintenance(agent, now=_RUNTIME_NOW)
    owner_root = Path(home.owner_home_dir)
    runtime = sm.read_manifest(owner_root)["domains"]["runtime"]
    assert runtime["state"] == "verified" and runtime["source_highwater"] == runtime["snapshot_end"] > 0
    for _ in range(40):
        retention.maintain_runtime_history_lane(StorageLaneRequest(
            kind="runtime_history", home=home, now=_RUNTIME_NOW, cursor={}, budget=StorageLaneBudget(None, None, None),
            legal_hold=False, include_global_indexes=False, pressure=None, commit=None, config=config))
    hot = {row[0] for row in conn.execute("SELECT operation_id FROM tool_operations")}
    assert len(hot) <= 1  # the aged rows left the hot table (the table tail may stay)
    assert expected <= hot | _sealed_operation_ids(owner_root, runtime)  # and every one of them is still readable
    conn.close()


# 函数用途: 验证份额为 0 时 CLI 维护入口不推进迁移，也不留下迁移目录。
def test_cli_maintenance_leaves_the_migration_off_when_the_budget_is_zero(tmp_path):
    from pathlib import Path
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import owner_maintenance

    home, conn = _runtime_owner(tmp_path, rows=3)
    conn.close()
    agent = SimpleNamespace(home_paths=home, config=SimpleNamespace(storage_migration_cpu_budget_percent=0))
    owner_maintenance.maybe_run_cli_owner_maintenance(agent, now=_RUNTIME_NOW)
    assert not (Path(home.owner_home_dir) / "data" / "storage-migration").exists()


# LLM: B2-MIGRATION-04：CLI 推进者与 Gateway 线程可能同时到同一 owner；第二个推进者（这里用另一个描述符持锁模拟另一进程）
#   必须让出：不调用域入口、不读写清单；锁释放后照常推进。
# 函数用途: 验证 owner 级推进锁让第二个推进者立即让出。
def test_a_second_runner_on_the_same_owner_yields_without_stepping(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    source = _FakeSource(tmp_path, "scheduler", total=10, batch=10)
    monkeypatch.setattr(sm, "_resolve", lambda domain: source if domain == "scheduler" else None)
    lock_path = tmp_path / "data" / "storage-migration" / "runner.lock"
    lock_path.parent.mkdir(parents=True)
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        receipt = _run(tmp_path)
        assert receipt.get("reason") == "busy" and receipt["rows"] == 0 and receipt["segments"] == 0
        assert source.calls == [] and not sm.manifest_path(tmp_path).exists()
    finally:
        os.close(descriptor)
    assert _run(tmp_path)["rows"] == 10 and len(source.calls) == 1


# LLM: B2-MIGRATION-04 (2)：owner 发现在片调用的守卫之外；一次发现失败（EIO）不能让迁移线程退出，线程记一次错误、
#   等一拍后继续发现并推进，只随 stop 退出。
# 函数用途: 验证迁移线程在 owner 发现出错后仍存活并继续推进。
def test_gateway_runner_survives_a_discovery_error_and_keeps_stepping(tmp_path, monkeypatch):
    import errno
    import threading
    from types import SimpleNamespace

    from agent_py_agent.agent.owner_wake_discovery import (
        OwnerHomeDiscoveryPage,
        OwnerHomeDiscoveryTarget,
    )
    from agent_py_agent.cli import gateway_loops

    owner = tmp_path / "a"
    owner.mkdir()
    discovered, slices, printed = [], [], []
    stepped = threading.Event()

    def discover(owners_dir, *, limit, after_cursor):
        discovered.append(after_cursor)
        if len(discovered) == 1:
            raise OSError(errno.EIO, "owner directory read failed")
        if after_cursor is None:
            return OwnerHomeDiscoveryPage(targets=(OwnerHomeDiscoveryTarget(identity="a", home_dir=owner),),
                                          next_cursor="a", scanned=1)
        return OwnerHomeDiscoveryPage(targets=(), next_cursor=None, scanned=0)

    def fake_slice(owner_root, **options):
        slices.append(str(owner_root))
        if len(slices) >= 2:
            stepped.set()
        return {"domain": "scheduler", "yielded": False, "error": None, "segments": 0, "rows": 0, "complete": True}

    monkeypatch.setattr(gateway_loops, "discover_owner_home_page", discover)
    monkeypatch.setattr(sm, "run_storage_migration_slice", fake_slice)
    monkeypatch.setattr(gateway_loops, "_print_gateway_loop_error", lambda *args: printed.append(args[0]))
    monkeypatch.setattr(gateway_loops, "_wait_after_loop_error", lambda backoff, interval: 0.01)
    config = SimpleNamespace(storage_migration_cpu_budget_percent=25, retention_scan_slice_entries=128,
                             retention_scan_slice_bytes=8 << 20, retention_scan_slice_ms=25,
                             owner_maintenance_scan_interval_seconds=60.0)
    agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owners_dir=tmp_path))
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda context: agent)
    controller = gateway_loops._GatewayStorageMigrationController(SimpleNamespace(cold_start_ready_event=None))
    errors_before = gateway_loops.loop_health.snapshot()["loop_error_counts"].get("storage-migration", 0)
    stop = threading.Event()
    thread = threading.Thread(target=controller.run, args=(stop,), daemon=True)
    thread.start()
    try:
        assert stepped.wait(5.0)  # discovery ran again after the error and the owner was stepped
        assert thread.is_alive()
    finally:
        stop.set()
        thread.join(5.0)
    assert not thread.is_alive()
    assert discovered[:2] == [None, None] and slices[:2] == [str(owner)] * 2
    assert printed == ["gateway_storage_migration.tick"]
    errors = gateway_loops.loop_health.snapshot()["loop_error_counts"].get("storage-migration", 0)
    assert errors == errors_before + 1


# LLM: B2-MIGRATION-03 追补：运行域高水位之下有一条一直未定的操作时，域入口如实报 complete=False、状态停在 copying；
#   “已追平”须按覆盖（续点到快照末尾）判断，否则每次唤醒都为几行新结算的操作封一个新段并整份重写清单。
#   追平后只在尾部够一片字节预算或跨月时才封存，未定行在每次尾部封存时复查。
# 函数用途: 验证带未定行的运行域追平后，少量新行不再逐次封段与重写清单，跨月才封一次尾部。
def test_runtime_domain_with_a_pending_row_batches_its_tail_like_a_verified_domain(tmp_path):
    from pathlib import Path

    home, conn = _runtime_owner(tmp_path, stuck=3)
    owner_root = Path(home.owner_home_dir)
    archive = owner_root / "data" / "runtime" / "archive"

    def segment_files():
        return sum(1 for _ in archive.rglob("*.jsonl")) if archive.exists() else 0

    for _ in range(2 * len(sm.DOMAIN_ORDER)):  # the backlog: one runtime slice holds all 40 rows
        _run(owner_root, now=_RUNTIME_NOW)
    settled = sm.read_manifest(owner_root)
    runtime = settled["domains"]["runtime"]
    assert runtime["state"] == "copying" and runtime["source_highwater"] == runtime["snapshot_end"]
    assert runtime["domain_state"]["pending_rowids"]  # the UNKNOWN operation stays hot and pending
    segments, next_id = segment_files(), 41
    for _ in range(10):  # ten wakes, three newly settled operations each
        next_id = _add_operations(conn, next_id, 3, created=_RUNTIME_NOW, output_bytes=600)
        for _ in range(len(sm.DOMAIN_ORDER)):
            _run(owner_root, now=_RUNTIME_NOW)
    assert segment_files() == segments
    assert sm.read_manifest(owner_root)["revision"] == settled["revision"]
    for _ in range(len(sm.DOMAIN_ORDER)):  # a new month seals the small tail once and re-checks the pending row
        _run(owner_root, now=_RUNTIME_NOW + 40 * _DAY)
    sealed = sm.read_manifest(owner_root)["domains"]["runtime"]
    assert segment_files() == segments + 1
    assert sealed["source_highwater"] == sealed["snapshot_end"] and sealed["domain_state"]["pending_rowids"]
    assert {f"op-{index:04d}" for index in range(41, next_id)} <= _sealed_operation_ids(owner_root, sealed)
    conn.close()


# LLM: Fable WAL 往返：SQLite 在最后一个连接关闭时删掉 runtime.db-wal，下次写入再建新 inode；前台连接按空闲节拍开合时
#   WAL 每轮来去一次。只有主源被替换或截短才让追平的域立即推进；WAL 只计字节增长（缺失按 0），否则每轮都封一个新段。
# 函数用途: 验证 WAL 在各轮写入之间来去不被当作源被替换，跨月才封一次尾部。
def test_runtime_wal_coming_and_going_between_bursts_is_not_a_replaced_source(tmp_path):
    import sqlite3
    from pathlib import Path

    home, conn = _runtime_owner(tmp_path)
    conn.close()
    owner_root = Path(home.owner_home_dir)
    database = owner_root / "runtime.db"
    wal = database.with_name(database.name + "-wal")
    archive = owner_root / "data" / "runtime" / "archive"

    def segment_files():
        return sum(1 for _ in archive.rglob("*.jsonl")) if archive.exists() else 0

    def wake(now=_RUNTIME_NOW):
        for _ in range(len(sm.DOMAIN_ORDER)):
            _run(owner_root, now=now)

    wake()  # the backlog
    wake()  # a quiet pass: the caught-up baseline
    settled = sm.read_manifest(owner_root)
    assert settled["domains"]["runtime"]["state"] == "verified"
    segments, next_id, inodes, removed = segment_files(), 41, set(), 0
    for burst in range(10):  # ten bursts of three settled operations through a writer opened for the burst
        writer = sqlite3.connect(database)
        next_id = _add_operations(writer, next_id, 3, created=_RUNTIME_NOW, output_bytes=600)
        inodes.add(os.stat(wal).st_ino)
        wake()  # the wake after the burst still sees the writer's WAL
        writer.close()
        removed += not wal.exists()  # the last connection closed: SQLite removed the WAL
        # ext4 immediately reuses the just-unlinked WAL inode; pin it with a sibling file so the next WAL gets a new inode
        (owner_root / f".wal-inode-pin-{burst}").write_bytes(b"")
        wake()  # the next wake sees no WAL
    assert len(inodes) > 1 and removed == 10  # the WAL really came and went, with new inodes
    assert segment_files() == segments
    assert sm.read_manifest(owner_root)["revision"] == settled["revision"]
    wake(now=_RUNTIME_NOW + 40 * _DAY)  # a new month seals the small tail once
    tail = sm.read_manifest(owner_root)["domains"]["runtime"]
    assert segment_files() == segments + 1 and tail["state"] == "verified"
    assert {f"op-{index:04d}" for index in range(41, next_id)} <= _sealed_operation_ids(owner_root, tail)


# LLM: owner 发现只列 provider 与其他 local 用户、跳过 local/main；Gateway 自己的基础 owner 必须由迁移线程单独照顾，
#   否则它永远没有清单，运行库保留期门一直关着。每轮先推进基础 owner，空闲后再按发现游标推进其他 owner。
# 函数用途: 验证迁移线程每轮先推进 Gateway 基础 owner，再推进发现的 owner，整轮空闲才报告无进展。
def test_gateway_runner_serves_its_base_owner_before_discovered_owners(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.owner_wake_discovery import (
        OwnerHomeDiscoveryPage,
        OwnerHomeDiscoveryTarget,
    )
    from agent_py_agent.cli import gateway_loops

    base = tmp_path / "owners" / "local" / "main"
    base.mkdir(parents=True)
    other = tmp_path / "owners" / "providers" / "feishu" / "groups" / "g"
    other.mkdir(parents=True)
    pages = {None: (other, "g"), "g": (None, None)}

    def discover(owners_dir, *, limit, after_cursor):
        home, cursor = pages[after_cursor]
        targets = () if home is None else (OwnerHomeDiscoveryTarget(identity=cursor, home_dir=home),)
        return OwnerHomeDiscoveryPage(targets=targets, next_cursor=cursor, scanned=len(targets))

    work, calls = {str(base): 1, str(other): 1}, []

    def fake_slice(owner_root, **options):
        calls.append(str(owner_root))
        sealed = work[str(owner_root)]
        work[str(owner_root)] = 0
        return {"domain": "runtime", "yielded": False, "error": None, "segments": sealed, "rows": sealed,
                "complete": not sealed}

    monkeypatch.setattr(gateway_loops, "discover_owner_home_page", discover)
    monkeypatch.setattr(sm, "run_storage_migration_slice", fake_slice)
    config = SimpleNamespace(storage_migration_cpu_budget_percent=25, retention_scan_slice_entries=128,
                             retention_scan_slice_bytes=8 << 20, retention_scan_slice_ms=25,
                             owner_maintenance_scan_interval_seconds=60.0)
    agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owners_dir=tmp_path / "owners",
                                                                      owner_home_dir=base))
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda context: agent)
    controller = gateway_loops._GatewayStorageMigrationController(SimpleNamespace(cold_start_ready_event=None))
    results = [controller.tick() for _ in range(18)]
    # 一轮长度与封存数量无关，本机和发现的 owner 依次获得各自轮次。
    assert calls == ([str(base)] * 4 + [str(other)] * 4) * 2
    assert results == [True] * 17 + [False]


# LLM: Fable 每条命令一个进程：CLI 维护每次都在新解释器里跑一次。安静片的轮转游标与追平基准原先只在进程里，清单游标
#   停在第一个安静的域上，运行库积压从此不再推进（保留期门又关上）；新进程也会把每个已追平的域当作到期推进一次。
#   这里每次调用前清空全部进程内状态，等同于一个新解释器。
# 函数用途: 验证每次都是新进程的 CLI 维护调用推进完整积压，追平后不再封段、不再写清单。
def test_one_shot_cli_processes_archive_the_backlog_and_stay_quiet_once_caught_up(tmp_path):
    from pathlib import Path
    from types import SimpleNamespace

    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space import owner_maintenance

    home, conn = _runtime_owner(tmp_path, rows=300)
    conn.close()
    fields = AgentConfig.__dataclass_fields__
    config = SimpleNamespace(**{key: fields[key].default for key in (
        "storage_migration_cpu_budget_percent", "retention_scan_slice_entries", "retention_scan_slice_bytes",
        "retention_scan_slice_ms")})
    assert config.retention_scan_slice_entries < 300  # the runtime backlog needs several slices
    agent = SimpleNamespace(home_paths=home, config=config)
    owner_root = Path(home.owner_home_dir)
    archive = owner_root / "data" / "runtime" / "archive"

    def one_shot_command():
        for state in (sm._STARTED, sm._SOURCE_SIGNATURES, sm._PAUSED, sm._QUIET, sm._MANIFEST_CACHE, sm._CAUGHT_UP):
            state.clear()  # a new interpreter: no process-local cursor, checkpoint or caught-up baseline
        owner_maintenance.maybe_run_cli_owner_maintenance(agent, now=_RUNTIME_NOW)

    for _ in range(6):
        one_shot_command()
    manifest = sm.read_manifest(owner_root)
    runtime = manifest["domains"]["runtime"]
    assert runtime["state"] == "verified" and runtime["source_highwater"] == runtime["snapshot_end"]
    assert sum(segment["rows"] for segment in runtime["sealed_segments"]) == 300
    assert {entry["state"] for entry in manifest["domains"].values()} == {"verified"}
    segments = sum(1 for _ in archive.rglob("*.jsonl"))
    for _ in range(6):  # caught up: later commands neither seal a segment nor rewrite the manifest
        one_shot_command()
    assert sum(1 for _ in archive.rglob("*.jsonl")) == segments
    assert sm.read_manifest(owner_root)["revision"] == manifest["revision"]


# LLM: 页回收只在运行域入口里做，每片至多一片页数；追平后的域按到期才推进。保留期删掉大量旧行后，若回收一片就算追平，
#   剩下的空闲页要等跨月才再回收一片。入口报告仍待回收（回收未完或库忙延期）时本域不算追平，下次到访照常推进；到期再推进
#   而回收未完时撤掉落盘的追平基准，否则 WAL 检查点截短之后新进程按旧基准判为未到期，剩下的页又要等到跨月。
# 函数用途: 验证运行域在空闲页回收完之前每次到访都推进，回收完才安静；回收未完时不留可让新进程安静的旧基准。
def test_caught_up_runtime_keeps_stepping_until_its_freed_pages_are_released(tmp_path, monkeypatch):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    freelist, calls = {"pages": 2500}, []
    wal = tmp_path / "runtime.db-wal"
    RuntimeRepository(tmp_path / "runtime.db")
    wal.write_bytes(b"")

    def runtime_step(owner_root, *, state, max_rows, max_bytes, deadline, should_yield):
        calls.append(freelist["pages"])
        before = freelist["pages"]
        busy = len(calls) == 2  # the second visit finds the database busy
        released = 0 if busy else min(before, 1024)
        freelist["pages"] = before - released
        facts = {"eligible_freelist_before": before, "pages_released": released, "configured_page_limit": 2048,
                 "maximum_slice_pages": 1024, **({"deferred_reason": "busy"} if busy else {})}
        return {"source_generation": "g", "snapshot_end": 10, "source_highwater": 10, "new_segments": [], "rows": 0,
                "bytes": 0, "yielded": False, "complete": True, "error": None, "page_reclaim": facts,
                "reclaim_pending": before > released}

    def new_process():
        for state in (sm._STARTED, sm._SOURCE_SIGNATURES, sm._PAUSED, sm._QUIET, sm._MANIFEST_CACHE, sm._CAUGHT_UP):
            state.clear()

    monkeypatch.setattr(sm, "_resolve", lambda domain: runtime_step if domain == "runtime" else None)
    for _ in range(5):
        _run_on(tmp_path, "runtime", now=_RUNTIME_NOW)
    # 2500 -> 1476 (busy: nothing released) -> 1476 -> 452 -> 0; caught up only after the last release
    assert calls == [2500, 1476, 1476, 452]
    record = sm.read_manifest(tmp_path)["domains"]["runtime"]
    assert record["state"] == "verified" and _stored_baseline(tmp_path) is not None
    new_process()  # a new process uses the stored baseline and stays quiet
    _run_on(tmp_path, "runtime", now=_RUNTIME_NOW)
    assert calls == [2500, 1476, 1476, 452]
    freelist["pages"] = 1500  # retention freed more pages while the WAL grew by a full slice
    wal.write_bytes(b"\0" * (1 << 20))
    new_process()
    _run_on(tmp_path, "runtime", now=_RUNTIME_NOW)
    assert calls[4:] == [1500] and _stored_baseline(tmp_path) is None
    wal.write_bytes(b"")  # a checkpoint truncated the WAL: measured from the old baseline nothing grew
    new_process()
    for _ in range(3):
        _run_on(tmp_path, "runtime", now=_RUNTIME_NOW)
    assert calls[4:] == [1500, 476] and _stored_baseline(tmp_path) is not None


# 函数用途: 运行库里建一张临时表再删掉，给库留下空闲页（不动 tool_operations），返回空闲页数。
def _free_runtime_pages(conn, pages):
    conn.execute("CREATE TABLE scratch_pages(body BLOB)")
    conn.executemany("INSERT INTO scratch_pages VALUES(?)", [(b"\1" * 3000,) for _ in range(pages)])
    conn.commit()
    conn.execute("DROP TABLE scratch_pages")
    conn.commit()
    return conn.execute("PRAGMA freelist_count").fetchone()[0]


# LLM: Escort #3：真实运行域入口在页回收遇到库忙（另一连接持写锁、维护连接零等待）时照样带回收事实并报告仍待回收；
#   让本域追平的那一片若回收被延期，本域不算追平，写锁释放后的下一次到访照常推进并回收，回收完才落盘追平基准。
# 函数用途: 用真实运行域入口与真实写锁验证库忙延期的页回收不会让运行域提前追平。
def test_busy_page_reclaim_on_the_covering_slice_keeps_the_runtime_domain_stepping(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    home, conn = _runtime_owner(tmp_path)
    owner_root = Path(home.owner_home_dir)
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    freed = _free_runtime_pages(conn, 64)
    assert freed > 0
    real_resolve, receipts = sm._resolve, []

    def recording(domain):
        step = real_resolve(domain)
        if domain != "runtime" or step is None:
            return step

        def runtime_step(root, **options):
            receipts.append(step(root, **options))
            return receipts[-1]
        return runtime_step

    monkeypatch.setattr(sm, "_resolve", recording)
    with closing(sqlite3.connect(owner_root / "runtime.db", timeout=0)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        assert _run_on(owner_root, "runtime", now=_RUNTIME_NOW)["rows"] == 40
        record = sm.read_manifest(owner_root)["domains"]["runtime"]
        assert record["source_highwater"] == record["snapshot_end"] and _stored_baseline(owner_root) is None
        assert "runtime_page_reclaim" not in sm.read_manifest(owner_root).get("contract_observations", {})
        busy = receipts[-1]
        assert busy["error"] is None and busy.get("reclaim_pending") is True
        assert busy["page_reclaim"]["deferred_reason"] == "busy" and busy["page_reclaim"]["pages_released"] == 0
        assert busy["page_reclaim"]["eligible_freelist_before"] == freed
        blocker.rollback()
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == freed
    _run_on(owner_root, "runtime", now=_RUNTIME_NOW)  # the lock is gone: the next visit still steps and reclaims
    released = receipts[-1]
    assert len(receipts) == 2 and released.get("reclaim_pending") is False
    assert released["page_reclaim"]["pages_released"] == freed and "deferred_reason" not in released["page_reclaim"]
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
    manifest = sm.read_manifest(owner_root)
    assert _stored_baseline(owner_root) is not None
    assert manifest["contract_observations"]["runtime_page_reclaim"]["pages_released"] == freed
    _run_on(owner_root, "runtime", now=_RUNTIME_NOW)  # caught up now: quiet
    assert len(receipts) == 2
    conn.close()


# LLM: 让步或到时而没做页回收的片按读快照里的可回收空闲页回报：库里有空闲页就仍待回收，已覆盖的运行域因此不会在这样一片上
#   追平；没有空闲页时不待回收，不为此多推进一次。
# 函数用途: 验证真实运行域入口在已覆盖的状态下让步或到时，只在库里有空闲页时报告仍待回收，且不带回收事实。
@pytest.mark.parametrize("skipped_by", ["yield", "deadline"])
def test_covered_runtime_slice_that_skips_page_reclaim_reports_free_pages_pending(tmp_path, skipped_by):
    from agent_py_agent.agent.runtime_db import runtime_archive

    home, conn = _runtime_owner(tmp_path, rows=3)

    def step(state, *, skip):
        return runtime_archive.advance_runtime_archive_slice(
            home.owner_home_dir, state=state, max_rows=100, max_bytes=1 << 20,
            deadline=time.monotonic() + (-1 if skip and skipped_by == "deadline" else 60),
            should_yield=(lambda: True) if skip and skipped_by == "yield" else (lambda: False))

    first = step({}, skip=False)
    assert first["error"] is None and first["rows"] == 3 and first["complete"] and first.get("reclaim_pending") is False
    state = {key: first[key] for key in ("source_generation", "snapshot_end", "source_highwater", "domain_state")}
    quiet = step(state, skip=True)  # nothing is free: nothing to reclaim later
    assert quiet["error"] is None and quiet["source_highwater"] == quiet["snapshot_end"] == 3
    assert quiet.get("reclaim_pending") is False and "page_reclaim" not in quiet
    assert _free_runtime_pages(conn, 8) > 0
    skipped = step(state, skip=True)
    assert skipped["error"] is None and skipped["source_highwater"] == skipped["snapshot_end"] == 3
    assert skipped.get("reclaim_pending") is True and "page_reclaim" not in skipped
    conn.close()


# LLM: auto_vacuum=0 的旧库不能分片回收（需离线重建），有空闲页也从不待回收：回收片不带回收事实，让步或到时的片同样不待回收。
# 函数用途: 验证真实运行域入口在非增量模式的库上从不报告仍待回收。
def test_runtime_step_on_a_database_without_incremental_vacuum_never_reports_reclaim_pending(tmp_path):
    from agent_py_agent.agent.runtime_db import runtime_archive

    home, conn = _runtime_owner(tmp_path, rows=3)
    conn.execute("PRAGMA auto_vacuum=NONE")
    conn.execute("VACUUM")
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0 and _free_runtime_pages(conn, 8) > 0
    state = {}
    for deadline in (60, 60, -1):
        receipt = runtime_archive.advance_runtime_archive_slice(
            home.owner_home_dir, state=state, max_rows=100, max_bytes=1 << 20, deadline=time.monotonic() + deadline,
            should_yield=lambda: False)
        assert receipt["error"] is None and receipt.get("reclaim_pending") is False and "page_reclaim" not in receipt
        state = {key: receipt[key] for key in ("source_generation", "snapshot_end", "source_highwater", "domain_state")}
    assert state["source_highwater"] == state["snapshot_end"] == 3
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0
    conn.close()


# LLM: B2-MIGRATION-06：请求工作者在整个请求期间（包括停泊）持有前台标记，计数是进程级的。片内让步按电平触发时，长请求期间
#   运行域、调度域每片零行，审计与工具每片封一个一行段并整份重写清单。按边沿触发：已在进行的请求只让片首暂停一片，其后一片
#   照常按预算推进；本片开始后新到的前台仍让本片让步，下一片又是完整的一片。
# 函数用途: 用四个真实域入口验证持有前台标记期间各域按片的规模封存并全部推进完，新到的前台仍让本片让步。
def test_held_foreground_marker_lets_every_domain_advance_in_full_slices(tmp_path, monkeypatch):
    from pathlib import Path

    home, conn = _runtime_owner(tmp_path, rows=240)
    conn.close()
    owner_root = Path(home.owner_home_dir)
    aged = _RUNTIME_NOW - 400 * _DAY
    for parts, field in ((("data", "scheduler", "history.jsonl"), "ended_at"),
                         (("logs", "audit", "audit.jsonl"), "timestamp"),
                         (("data", "telemetry", "tool_calls.jsonl"), "started_at")):
        source = owner_root.joinpath(*parts)
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("".join(json.dumps({"run_id": f"r{index}", field: aged + index}) + "\n" for index in range(240)))
    real_resolve, runtime_receipts = sm._resolve, []

    def resolve(domain):
        step = real_resolve(domain)
        if domain != "runtime":
            return step

        def runtime_step(root, **options):
            if not runtime_receipts:
                sm.note_foreground_start()  # a second request arrives while the first runtime slice runs
            runtime_receipts.append(step(root, **options))
            return runtime_receipts[-1]
        return runtime_step

    monkeypatch.setattr(sm, "_resolve", resolve)
    with sm.foreground_activity():  # one long request holds the marker for the whole run
        for _ in range(48):
            _run(owner_root, now=_RUNTIME_NOW)
        sm.note_foreground_end()
    # the new arrival is honoured only after the first batch (B2-MIGRATION-06 follow-up): a full first batch, not 0 rows
    assert runtime_receipts[0]["rows"] == 100
    assert not runtime_receipts[1]["yielded"] and runtime_receipts[1]["rows"] == 100  # the next slice is full
    manifest = sm.read_manifest(owner_root)
    for domain in sm.DOMAIN_ORDER:
        entry = manifest["domains"][domain]
        rows = sorted(segment["rows"] for segment in entry["sealed_segments"])
        # three slices per domain, consolidated up to the 1 MiB byte target: runtime rows carry ~6.5 KB outputs, so its first
        #   two slices (1.3 MB) seal one segment and the tail another; the small JSONL lines fit one segment
        expected = [40, 200] if domain == "runtime" else [240]
        assert (domain, entry["state"], rows) == (domain, "verified", expected)


def _legacy_pack_context(tmp_path, config):
    from threading import Event
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli.models import GatewayRunContext

    owners = tmp_path / "owners"
    base = owners / "local/main"
    base.mkdir(parents=True)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.terminal.mkdir(parents=True)
    agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owners_dir=owners, owner_home_dir=base))
    context = GatewayRunContext(agent=agent, paths=paths, config_path=tmp_path / "agent.yaml")
    object.__setattr__(context, "cold_start_ready_event", Event())
    return context, owners, base


def _make_legacy_pack_roots(home):
    for relative in ("compact/evidence", "data/tool_operation_results", "data/telemetry/task_calls"):
        (home / relative).mkdir(parents=True)


def test_gateway_pack_round_robin_retains_preparing_cursor_and_busy_base_cannot_starve_scoped(tmp_path, monkeypatch):
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.cli import gateway_loops

    context, owners, base = _legacy_pack_context(tmp_path, AgentConfig(cold_segment_max_bytes=8192))
    _make_legacy_pack_roots(base)
    scoped = [owners / "providers/feishu/users" / f"ou-{index:03d}" for index in range(130)]
    for home in scoped:
        _make_legacy_pack_roots(home)
    calls, empty_cursors = [], []
    discover = gateway_loops.discover_owner_home_page

    def observe_page(*args, **kwargs):
        page = discover(*args, **kwargs)
        if not page.targets:
            empty_cursors.append((kwargs["after_cursor"], page.next_cursor))
        return page

    def old_slice(owner, *, max_rows, max_bytes, slice_seconds, cpu_budget, cold_segment_period, cold_segment_max_bytes):
        calls.append(("archive", owner))
        return {"rows": 1}  # 每次都忙，本地也必须把车道交给末尾的 owner。

    def pack(kind, source, options, *, still_idle):
        assert still_idle() and options["period"] == "day" and options["max_bytes"] == 8192
        calls.append((kind, source))
        return {"packed": 1, "unlinked": 0, "complete": True}

    monkeypatch.setattr(gateway_loops, "discover_owner_home_page", observe_page)
    monkeypatch.setattr(sm, "run_storage_migration_slice", old_slice)
    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", pack)
    context.cold_start_ready_event.set()
    controller = gateway_loops._GatewayStorageMigrationController(context)
    turn_length = len(sm.DOMAIN_ORDER) + 2
    for _ in range((len(scoped) + 1) * turn_length + 8):
        controller.tick()
        if ("tool_result_blobs", scoped[-1]) in calls:
            break
    else:
        pytest.fail("末尾 scoped owner 未取得合包轮次")

    assert (None, ("", "", "")) in empty_cursors
    assert [kind for kind, source in calls if source == base or source == base / "compact"] == [
        *["archive"] * len(sm.DOMAIN_ORDER), "compact_evidence", "tool_result_blobs",
    ]
    assert [source for kind, source in calls if kind == "tool_result_blobs"] == [base, *scoped]
    assert all(kind != "task_calls" for kind, _ in calls)
    assert [(kind, source) for kind, source in calls if kind == "gateway_terminal"] == [
        ("gateway_terminal", context.paths),
    ]


def test_gateway_legacy_packing_requires_ready_and_reloads_grace_without_overriding_zero_segment_size(tmp_path, monkeypatch):
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.settings.live_switches import live_config_write_scope
    from agent_py_agent.cli import gateway_loops

    path = tmp_path / "agent.yaml"
    settings = (
        "cold_segment_period: week\ncold_segment_max_bytes: 0\nretention_scan_slice_entries: 9\n"
        "gateway_terminal_loose_grace_seconds: 42.0\n"
    )
    path.write_text(settings + "legacy_segment_unlink_grace_days: 7\n", encoding="utf-8")
    context, _, base = _legacy_pack_context(tmp_path, load_config(path))
    _make_legacy_pack_roots(base)
    calls = []
    unlink_guards = []

    def pack(kind, source, options, *, still_idle):
        options = options.copy()
        guard = options.pop("unlink_guard")
        unlink_guards.append(guard)
        with guard(None) as allowed:
            assert not allowed
        calls.append((kind, source, options))
        return {"complete": True}

    def quiet_archive(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(sm, "run_storage_migration_slice", quiet_archive)
    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", pack)
    controller = gateway_loops._GatewayStorageMigrationController(context)
    assert controller.tick()
    assert not calls
    context.cold_start_ready_event.set()
    assert controller.tick()
    assert calls == [
        ("gateway_terminal", context.paths, {
            "period": "week", "max_entries": 9, "max_ms": 75, "unlink_grace_seconds": 7 * 86400,
            "allow_unlink": False, "loose_grace_seconds": 42.0,
        }),
    ]
    with unlink_guards[0](None) as allow_unlink:
        assert allow_unlink is False

    with live_config_write_scope([path]):
        path.write_text(settings + "legacy_segment_unlink_grace_days: 0\n", encoding="utf-8")
    for _ in range(len(sm.DOMAIN_ORDER) + 1):
        controller.tick()
        if len(calls) > 1:
            break
    assert calls[1:] == [
        ("compact_evidence", base / "compact", {
            "period": "week", "max_entries": 9, "max_ms": 75, "unlink_grace_seconds": 0,
            "allow_unlink": False,
        }),
    ]
    with unlink_guards[1](None) as allow_unlink:
        assert allow_unlink is False


def test_gateway_legacy_pack_waits_for_idle_without_stalling_archive_and_pays_cpu_debt(tmp_path, monkeypatch):
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.cli import gateway_loops
    from agent_py_agent.tests.support.slice_clock import module_clock

    context, _, base = _legacy_pack_context(tmp_path, AgentConfig(
        storage_migration_cpu_budget_percent=25, retention_scan_slice_entries=16,
    ))
    context.cold_start_ready_event.set()
    controller = gateway_loops._GatewayStorageMigrationController(context)
    call_options, archive_calls = [], []
    clocks = {"wall": 100.0, "cpu": 0.0}

    def archive(owner, **options):
        archive_calls.append((owner, sm.foreground_active()))
        return {"rows": 1}

    def pack(kind, source, options, *, still_idle):
        call_options.append((kind, source, options))
        clocks["wall"] += 0.05
        clocks["cpu"] += 0.04
        return {"packed": 1, "complete": False}

    monkeypatch.setattr(sm, "run_storage_migration_slice", archive)
    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", pack)
    monkeypatch.setattr(gateway_loops, "_thread_time", lambda: clocks["cpu"])
    module_clock(monkeypatch, gateway_loops, monotonic=lambda: clocks["wall"])
    with sm.foreground_activity():
        assert controller.tick()
        assert not call_options and archive_calls == [(base, True)]
    clocks["wall"] += controller._idle_seconds
    assert controller.tick()

    assert call_options[0][0:2] == ("gateway_terminal", context.paths)
    assert call_options[0][2]["max_entries"] == 16
    assert controller._pack_pause == pytest.approx(0.11)


def test_gateway_pack_abandons_retired_owner_without_recreating_directories(tmp_path, monkeypatch):
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.cli import gateway_loops

    context, owners, base = _legacy_pack_context(tmp_path, AgentConfig())
    context.paths.terminal.rmdir()
    scoped = owners / "providers/feishu/users/ou-still-present"
    scoped.mkdir(parents=True)
    calls = []

    def archive(owner, **options):
        calls.append(owner)
        return {"rows": 1}

    monkeypatch.setattr(sm, "run_storage_migration_slice", archive)
    context.cold_start_ready_event.set()
    controller = gateway_loops._GatewayStorageMigrationController(context)
    assert controller.tick() and calls == [base]
    base.rmdir()
    assert controller.tick() and calls == [base]
    assert controller.tick() and calls == [base, scoped]
    assert not base.exists()
    assert not context.paths.receipt_archive.exists()


def test_gateway_legacy_pack_paces_scan_continuation_and_exposes_single_fault(tmp_path, monkeypatch, caplog):
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.cli import gateway_loops

    context, _, base = _legacy_pack_context(tmp_path, AgentConfig())
    controller = gateway_loops._GatewayStorageMigrationController(context)
    receipts = iter([
        {"scanned": 0, "complete": False},
        {"scanned": 2, "complete": False},
        {"scanned": 2, "complete": False, "error": {
            "code": "TOOL_RESULT_PACK_INDEX_UNAVAILABLE", "reason": "/private/fixture",
        }},
    ])
    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", lambda *args, **kwargs: next(receipts))

    assert controller._pack_slice("tool_result_blobs", base) is False
    assert controller._end_pass() is False
    assert controller._pack_slice("tool_result_blobs", base) is True
    assert controller._end_pass() is False and controller._pack_pause >= 0.075
    assert controller._pack_slice("tool_result_blobs", base) is False
    assert controller._end_pass() is False
    assert "TOOL_RESULT_PACK_INDEX_UNAVAILABLE" in caplog.text
    assert "/private/fixture" not in caplog.text


@pytest.mark.parametrize("lane", ["tool", "compact", "terminal"])
@pytest.mark.parametrize("relative", ["local/main", "providers/feishu/users/idle"])
def test_idle_legacy_no_sqlite_writes_and_source_changes_resume(tmp_path, monkeypatch, relative, lane):
    import sqlite3

    from agent_py_agent.agent.conversation import store_io
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
        compact_legacy_gateway_terminal_slice,
    )
    from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs

    home = tmp_path / "owners" / relative
    raw = b'{"output":"idle"}'
    digest = hashlib.sha256(raw).hexdigest()
    if lane == "tool":
        source = home.joinpath(*blobs.legacy_parts(digest))
        pack, root = blobs.compact_legacy_tool_result_blobs_slice, home
    elif lane == "compact":
        root = home / "compact"
        source = root / "evidence" / "thread" / (digest + ".json")
        pack = store_io.compact_legacy_compact_evidence_slice
    else:
        root = gateway_paths_from_root(home / "workspace/runtime/services/gateway")
        source = root.terminal / ".ignored"
        pack = compact_legacy_gateway_terminal_slice
    source.parent.mkdir(parents=True)
    if lane != "terminal":
        source.write_bytes(raw)

    def step(now):
        receipt = pack(root, max_ms=2000, now=now, unlink_grace_seconds=100)
        assert receipt["complete"] and not receipt.get("errors") and not receipt.get("error"), receipt
        return receipt

    assert step(1000)["packed"] == int(lane != "terminal")
    statements = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", trace)
    assert step(1001)["unlinked"] == 0
    assert not [sql for sql in statements if sql.startswith(("INSERT", "UPDATE", "DELETE", "BEGIN IMMEDIATE"))]
    if lane != "terminal":
        statements.clear()
        assert step(1002)["unlinked"] == 0 and not statements
        assert step(1100)["unlinked"] == 1 and not source.exists()
        step(1101)
        source.write_bytes(raw)
        assert step(1102)["visited" if lane == "compact" else "scanned"] > 0
        assert step(1202)["unlinked"] == 1


def test_idle_upgrade_paces_owners_and_rechecks_changed_index(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.runtime_db import operation_index_maintenance as indexes
    from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade

    owners = tmp_path / "owners"
    local, scoped = owners / "local/main", owners / "providers/feishu/users/idle"
    for owner in (local, scoped):
        owner.mkdir(parents=True)
        (owner / "runtime.db").touch()
    worker = AutomaticStorageUpgrade(SimpleNamespace(config=SimpleNamespace(runtime_db_operation_index_budget_ms=20)),
                                     owners, local, 60)
    calls, waits = [], []

    def inspect(owner, config, *, is_idle):
        calls.append(owner)
        return {"status": "already_present"}

    def wait(delay):
        waits.append(delay)
        return delay >= 60 or len(waits) > 10

    monkeypatch.setattr(indexes, "advance_owner_operation_created_index", inspect)
    monkeypatch.setattr(worker, "_next_owner", iter([local, scoped, None]).__next__)
    worker.run(SimpleNamespace(wait=wait, is_set=lambda: bool(waits and waits[-1] >= 60)))
    assert calls == [local, scoped] and 0 < waits[0] < 60
    for owner in (local, scoped):
        worker._store_progress.clear()
        assert worker._advance_owner(owner, lambda: True)
        assert calls == [local, scoped]
    (scoped / "runtime.db-wal").touch()
    worker._store_progress.clear()
    assert worker._advance_owner(scoped, lambda: True)
    assert calls == [local, scoped], "an index that is in the file stays there, however often the file is written"
    (scoped / "runtime.db.new").touch()
    os.replace(scoped / "runtime.db.new", scoped / "runtime.db")
    worker._store_progress.clear()
    assert worker._advance_owner(scoped, lambda: True)
    assert calls == [local, scoped, scoped], "another file has to be looked at again"


def test_idle_shadow_rechecks_on_wal_and_audit_but_keeps_backup_expiration(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.local_storage import shadow_rebuild
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade

    owner = tmp_path / "owners/providers/feishu/users/idle"
    database = owner / "data/local_store/local.db"
    database.parent.mkdir(parents=True)
    database.touch()
    config = AgentConfig(runtime_db_operation_index_budget_ms=0, local_store_shadow_rebuild_budget_seconds=1)
    worker = AutomaticStorageUpgrade(SimpleNamespace(config=config), tmp_path / "owners", None, 60)
    calls, expiration = [], []
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def shadow(db, **kwargs):
        calls.append(db)
        return {"status": "not_started", "performed": False, "reason": "shadow_background_below_size"}

    monkeypatch.setattr(shadow_rebuild, "automatic_shadow_rebuild_step", shadow)
    monkeypatch.setattr(worker, "_advance_backup_expiration", lambda *args: expiration.append(args[1]))
    for i in range(4):
        if i == 2:
            database.with_name("local.db-wal").touch()
        if i == 3:
            clock[0] += 3601
        worker._store_progress.clear()
        for _ in range(4):
            if worker._advance_owner(owner, lambda: True):
                break
        else:
            pytest.fail("本地库发现未到轮尾")
    assert expiration == [database] * 4
    assert calls == [database] * 3


@pytest.mark.parametrize("relative", ["local/main", "providers/feishu/users/ou-due"])
def test_due_legacy_tool_result_is_unlinked_while_grace_scan_is_mid_cycle(tmp_path, relative):
    from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs

    home = tmp_path / "owners" / relative

    def write(text):
        raw = json.dumps({"output": text}).encode()
        source = home.joinpath(*blobs.legacy_parts(hashlib.sha256(raw).hexdigest()))
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(raw)
        return source

    def run(now):
        receipt = blobs.compact_legacy_tool_result_blobs_slice(
            home, max_entries=16, max_ms=5000, now=now, unlink_grace_seconds=600)
        assert not receipt.get("error"), receipt
        return receipt

    def settle(now):
        for _ in range(100):
            if run(now)["complete"]:
                return
        raise AssertionError("pack cycle did not finish")

    due = write("due")
    settle(500)
    in_grace = [write(f"grace-{index}") for index in range(300)]
    settle(1000)
    assert due.exists()
    # 300 个冷静期旧件约需 19 片才扫完一轮；已到期的那一件不能等整轮发现结束（K=1 片）。
    receipts = [run(1100) for _ in range(2)]
    assert not due.exists() and sum(receipt["unlinked"] for receipt in receipts) == 1
    assert not any(receipt["complete"] for receipt in receipts)
    assert all(path.exists() for path in in_grace)


def test_idle_scan_proof_cache_keeps_string_paths_under_total_bound(tmp_path):
    import threading

    from agent_py_agent.agent.local_storage import cold_segment_engine as engine

    def fill(out):
        limit = engine.IdleStorageScan
        for key in range(limit.max_proofs + 8):
            owner = tmp_path / f"owner-{key}"
            scan = engine.IdleStorageScan(owner / "index.sqlite3", (1, owner))
            assert not scan.unchanged(1.0)
            for name in range(limit.max_proof_paths - 3):
                scan.watch(owner / f"source-{name}")
            scan.remember()
        state = vars(engine._idle_scans)
        stored = [path for _, _, stamps in state["entries"].values() for path, _ in stamps]
        kinds = {type(path) for path in stored} | {type(part) for key in state["entries"] for part in (key[0], *key[1])}
        hits = [engine.IdleStorageScan(tmp_path / f"owner-{key}" / "index.sqlite3", (1, tmp_path / f"owner-{key}"))
                .unchanged(1.0) for key in (0, limit.max_proofs + 7)]
        out.append((state["paths"], len(stored), len(state["entries"]), kinds, hits))

    out = []
    worker = threading.Thread(target=fill, args=(out,))
    worker.start()
    worker.join()
    paths, stored, proofs, kinds, hits = out[0]
    # 总路径封顶（字符串键，约数 MB），满载不挤掉仍在复查期内的证明，轮转访问保住已有命中。
    assert paths == stored <= engine.IdleStorageScan.max_paths and proofs <= engine.IdleStorageScan.max_proofs
    assert kinds <= {str, int} and str in kinds and hits == [True, False]
