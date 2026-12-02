from __future__ import annotations

import hashlib
import json
import os

import pytest

from agent_py_agent.agent.user_space import storage_migration as sm


@pytest.fixture(autouse=True)
def _fresh_process_state(monkeypatch):
    monkeypatch.setattr(sm, "_STARTED", set())
    monkeypatch.setattr(sm, "_SOURCE_SIGNATURES", {})
    monkeypatch.setattr(sm, "_PAUSED", {})
    monkeypatch.setattr(sm, "_FOREGROUND", {"active": 0, "arrivals": 0})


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
    _run(tmp_path)
    first = sm.read_manifest(tmp_path)["domains"]["scheduler"]
    assert first["state"] == "copying" and first["source_highwater"] == 100 and len(first["sealed_segments"]) == 1
    sm._STARTED.clear()  # simulated process restart: the first slice records a resume receipt at the committed offset
    sm._SOURCE_SIGNATURES.clear()
    _run(tmp_path)
    second = sm.read_manifest(tmp_path)
    resumed = second["domains"]["scheduler"]
    assert resumed["last_resume"]["start_offset"] == 100 and resumed["source_highwater"] == 200
    assert second["contract_observations"]["restart_resume"]["resumes"] == 1
    _run(tmp_path)
    done = sm.read_manifest(tmp_path)["domains"]["scheduler"]
    assert done["state"] == "verified" and done["source_highwater"] == done["snapshot_end"] == 250
    assert sum(s["rows"] for s in done["sealed_segments"]) == 250
    assert sm.read_manifest(tmp_path)["cursor"]["next_domain"] == "runtime"


def test_foreground_activity_pauses_one_slice_then_resumes_within_cpu_budget(tmp_path, monkeypatch):
    source = _FakeSource(tmp_path, "scheduler", total=1000, batch=50)
    monkeypatch.setattr(sm, "_resolve", lambda domain: source if domain == "scheduler" else None)
    sm.note_foreground_start()
    assert _run(tmp_path, cpu_budget=0.5)["yielded"] is True
    assert source.calls == []  # paused before touching the source
    receipt = _run(tmp_path, cpu_budget=0.5)  # never two pauses in a row: progress under sustained load
    sm.note_foreground_end()
    assert receipt["yielded"] is True  # the step itself saw the foreground and stopped early
    _run(tmp_path, cpu_budget=0.5)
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
    _run(tmp_path)
    with history.open("a") as handle:
        handle.write('{"run_id": "b"}\n')
    assert _run(tmp_path)["yielded"] is True
    assert _run(tmp_path)["yielded"] is False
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
