import hashlib
import json

import pytest

from agent_py_agent.agent.common import tool_output_paths as paths
from agent_py_agent.agent.memory_archive.artifact import reader


def test_sealed_source_precedes_history_discovery(tmp_path, monkeypatch):
    output = paths.tool_output_root(tmp_path)
    output.mkdir(parents=True)
    (tmp_path / "runs").mkdir()
    leaf = "index.sealed-20260101-20260101-000001.jsonl"
    body = b'{"run_id":"run","scoped_call_id":"run:call"}\n'
    (output / leaf).write_bytes(body)
    (output / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME).write_text(json.dumps(
        {"version": 1, "segments": [{"name": leaf, "sha256": hashlib.sha256(body).hexdigest()}]},
    ))
    opened = []
    real_records = reader._index_records
    real_scandir = paths.os.scandir

    def record_open(path, *args, **kwargs):
        opened.append(path.name)
        return real_records(path, *args, **kwargs)

    def expect_sealed_first(path):
        if str(path).endswith("/runs"):
            assert leaf in opened
        return real_scandir(path)

    monkeypatch.setattr(reader, "_index_records", record_open)
    monkeypatch.setattr(paths.os, "scandir", expect_sealed_first)
    result = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(tmp_path, "run:call"))
    assert result["error_code"] == "artifact_not_externalized"


def test_large_sealed_manifest_resumes_at_deadline(tmp_path, monkeypatch):
    manifest = tmp_path / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME
    def entry(seq):
        return {
            "name": f"index.sealed-20260101-20260101-{seq:06d}.jsonl",
            "sha256": f"{seq:064x}",
            "size_bytes": 512 * 1024,
            "rows": 2400,
            "first_day": "2026-01-01",
            "last_day": "2026-01-01",
        }

    last = 45_000
    manifest.write_text(json.dumps({"version": 1, "segments": [entry(seq) for seq in range(last)]}))
    assert manifest.stat().st_size > 8 * 1024 * 1024
    checks = 0

    def check():
        nonlocal checks
        checks += 1
        if checks == 85:
            raise paths.ToolOutputIndexLookupTimeout

    monkeypatch.setattr(paths, "check_tool_output_index_deadline", check)
    token = paths.TOOL_OUTPUT_INDEX_DEADLINE.set(float("inf"))
    try:
        with pytest.raises(paths.ToolOutputIndexLookupTimeout):
            paths.read_tool_output_index_manifest(tmp_path)
        payload = None
        for _ in range(6):
            checks = 0
            try:
                payload = paths.read_tool_output_index_manifest(tmp_path)
            except paths.ToolOutputIndexLookupTimeout:
                continue
            break
        assert payload is not None
        assert payload["segments"][-1] == entry(last - 1)
        assert paths.sealed_tool_output_manifest_digests(payload)[entry(last - 1)["name"]] == entry(last - 1)["sha256"]
    finally:
        paths.TOOL_OUTPUT_INDEX_DEADLINE.reset(token)


def test_historical_discovery_resumes_with_same_slice_budget(tmp_path, monkeypatch):
    group = tmp_path / "runs" / "history"
    for seq in range(240):
        (group / f"{seq:06d}" / "work" / "blobs" / "tool_outputs").mkdir(parents=True)
    checks = 0

    def check():
        nonlocal checks
        checks += 1
        if checks == 98:
            raise paths.ToolOutputIndexLookupTimeout

    monkeypatch.setattr(paths, "check_tool_output_index_deadline", check)
    token = paths.TOOL_OUTPUT_INDEX_DEADLINE.set(float("inf"))
    try:
        for _ in range(2):
            checks = 0
            with pytest.raises(paths.ToolOutputIndexLookupTimeout):
                paths.historical_tool_output_index_paths(tmp_path)
        checks = 0
        result = paths.historical_tool_output_index_paths(tmp_path)
        assert len(result) == 240
        assert result[-1] == group / "000239" / "work" / "blobs" / "tool_outputs" / "index.jsonl"
    finally:
        paths.TOOL_OUTPUT_INDEX_DEADLINE.reset(token)


def test_manifest_replacement_invalidates_partial_progress(tmp_path, monkeypatch):
    manifest = tmp_path / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME
    manifest.write_text('{"version":1,"segments":[' + " " * (256 * 1024) + "null]}")
    checks = 0

    def check():
        nonlocal checks
        checks += 1
        if checks == 4:
            raise paths.ToolOutputIndexLookupTimeout

    monkeypatch.setattr(paths, "check_tool_output_index_deadline", check)
    token = paths.TOOL_OUTPUT_INDEX_DEADLINE.set(float("inf"))
    try:
        with pytest.raises(paths.ToolOutputIndexLookupTimeout):
            paths.read_tool_output_index_manifest(tmp_path)
        replacement = tmp_path / "next"
        replacement.write_text('{"version":1,"segments":[]}')
        replacement.replace(manifest)
        assert paths.read_tool_output_index_manifest(tmp_path)["segments"] == []
    finally:
        paths.TOOL_OUTPUT_INDEX_DEADLINE.reset(token)


def test_six_owners_resume_manifest_discovery_and_lookup_in_round_robin(tmp_path, monkeypatch):
    requests = {}
    for seq in range(6):
        owner = tmp_path / ("local/main" if seq == 0 else f"feishu/owner-{seq}")
        output = paths.tool_output_root(owner)
        output.mkdir(parents=True)
        manifest = output / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME
        manifest.write_text('{"version":1,"segments":[' + " " * (9 * 1024 * 1024) + "]}")
        group = owner / "runs" / "history"
        group.mkdir(parents=True)
        for attempt in range(1024):
            (group / f"{attempt:06d}").mkdir()
        source = paths.tool_output_root(group / "001023" / "work") / "index.jsonl"
        source.parent.mkdir(parents=True)
        source.write_text(json.dumps({
            "run_id": "run", "scoped_call_id": "run:call", "source_input": str(seq),
        }) + "\n")
        requests[seq] = reader.ReadToolOutputArtifactRequest(owner, "run:call", index_lookup_timeout_ms=10_000)

    discovery_checks = scan_checks = 0
    original_refresh = reader._ArtifactSourceScan.refresh

    def slice_discovery():
        nonlocal discovery_checks
        discovery_checks += 1
        if discovery_checks == 130:
            raise paths.ToolOutputIndexLookupTimeout

    def slice_scan(self, root, trusted_root, path, *, packed_map=None, packed_error=""):
        nonlocal scan_checks
        scan_checks += 1
        if scan_checks == 130:
            raise paths.ToolOutputIndexLookupTimeout
        return original_refresh(self, root, trusted_root, path, packed_map=packed_map, packed_error=packed_error)

    monkeypatch.setattr(paths, "check_tool_output_index_deadline", slice_discovery)
    monkeypatch.setattr(reader._ArtifactSourceScan, "refresh", slice_scan)
    unfinished = requests.copy()
    for round_number in range(32):
        for seq, request in tuple(unfinished.items()):
            discovery_checks = scan_checks = 0
            plan = reader.prepare_tool_output_artifact_read(request)
            if plan.record is None:
                assert plan.index_state == "lookup_incomplete"
            else:
                assert round_number > 0
                assert plan.record["source_input"] == str(seq)
                unfinished.pop(seq)
        if not unfinished:
            break
    assert not unfinished


def test_historical_lookup_advances_while_manifest_rotates_and_old_source_is_replaced(tmp_path, monkeypatch):
    primary = paths.tool_output_root(tmp_path) / "index.jsonl"
    primary.parent.mkdir(parents=True)
    primary.touch()
    manifest = primary.parent / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME
    entries = []

    def rotate_manifest(seq):
        leaf = f"index.sealed-20260101-20260101-{seq:06d}.jsonl"
        body = json.dumps({"run_id": "other", "scoped_call_id": f"other:sealed-{seq}"}).encode() + b"\n"
        (primary.parent / leaf).write_bytes(body)
        entries.append({"name": leaf, "sha256": hashlib.sha256(body).hexdigest()})
        replacement = manifest.with_suffix(".replacement")
        replacement.write_text(json.dumps({"version": 1, "segments": entries}))
        replacement.replace(manifest)

    rotate_manifest(0)
    group = tmp_path / "runs" / "history"
    indexes = []
    for seq in range(16):
        index = paths.tool_output_root(group / f"{seq:06d}" / "work") / "index.jsonl"
        index.parent.mkdir(parents=True)
        index.write_text(json.dumps({
            "run_id": "run", "scoped_call_id": "run:call", "source_input": f"source-{seq}",
        }) + "\n" if seq in {1, 4} else "")
        indexes.append(index)
    real_refresh = reader._ArtifactSourceScan.refresh
    real_records = reader._index_records
    opened_seals = []
    calls = 0

    def sliced_refresh(self, root, trusted_root, path, *, packed_map=None, packed_error=""):
        nonlocal calls
        if path in indexes:
            calls += 1
            if calls == 6:
                raise paths.ToolOutputIndexLookupTimeout
        return real_refresh(self, root, trusted_root, path, packed_map=packed_map, packed_error=packed_error)

    def record_open(path, *args, **kwargs):
        if paths.TOOL_OUTPUT_SEALED_SEGMENT_RE.fullmatch(path.name):
            opened_seals.append(path.name)
        return real_records(path, *args, **kwargs)

    monkeypatch.setattr(reader._ArtifactSourceScan, "refresh", sliced_refresh)
    monkeypatch.setattr(reader, "_index_records", record_open)
    request = reader.ReadToolOutputArtifactRequest(tmp_path, "run:call", index_lookup_timeout_ms=10_000)
    first = reader.prepare_tool_output_artifact_read(request)
    assert first.index_state == "lookup_incomplete"
    replacement = indexes[4].with_suffix(".replacement")
    replacement.write_text("")
    replacement.replace(indexes[4])
    for seq in range(1, 13):
        rotate_manifest(seq)
        with primary.open("a") as handle:
            handle.write(json.dumps({"run_id": "other", "scoped_call_id": f"other:{seq}"}) + "\n")
        calls = 0
        result = reader.prepare_tool_output_artifact_read(request)
        if result.record is not None:
            break
    assert result.record["source_input"] == "source-1"
    assert opened_seals == [entry["name"] for entry in entries]


def test_historical_nested_group_mutation_refreshes_only_affected_group(tmp_path, monkeypatch):
    stable = tmp_path / "runs" / "stable"
    changed = tmp_path / "runs" / "changed"
    for group in (stable, changed):
        paths.tool_output_root(group / "000001" / "work").mkdir(parents=True)
    observed = []
    original = paths._historical_group_roots

    def inspect(group):
        observed.append(group)
        return original(group)

    monkeypatch.setattr(paths, "_historical_group_roots", inspect)
    original_paths = paths.historical_tool_output_index_paths(tmp_path)
    assert set(observed) == {stable, changed}
    observed.clear()
    new_output = paths.tool_output_root(changed / "000002" / "work")
    new_output.mkdir(parents=True)
    found = paths.revalidate_historical_tool_output_index_paths(original_paths)
    assert set(found) == {*original_paths, new_output / "index.jsonl"}
    assert observed == [changed]


def test_changed_manifest_digest_rejects_warm_sealed_offset_page(tmp_path):
    from agent_py_agent.tests.test_b2w2_artifact_offset_pages import (
        _lane_slice,
        _read,
        _sealed_owner,
    )

    home, owner, (segment,) = _sealed_owner(tmp_path, segments=1)
    assert not _lane_slice(home, 3)["errors"]
    assert _read(owner, "run:call-100005")["error_code"] == "artifact_not_externalized"
    manifest = segment.parent / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME
    changed = json.loads(manifest.read_bytes())
    changed["segments"][0]["sha256"] = "0" * 64
    replacement = manifest.with_suffix(".replacement")
    replacement.write_text(json.dumps(changed))
    replacement.replace(manifest)
    assert _read(owner, "run:call-100005")["error_code"] == "artifact_unreadable"


def test_manifest_replacement_rechecks_sealed_candidate_during_lookup_resume(tmp_path, monkeypatch):
    output = paths.tool_output_root(tmp_path)
    output.mkdir(parents=True)
    leaf = "index.sealed-20260101-20260101-000001.jsonl"
    body = b'{"run_id":"run","scoped_call_id":"run:call"}\n'
    (output / leaf).write_bytes(body)
    manifest = output / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME
    payload = {"version": 1, "segments": [{"name": leaf, "sha256": hashlib.sha256(body).hexdigest()}]}
    manifest.write_text(json.dumps(payload))
    original = reader.historical_tool_output_index_paths

    def rotate_after_sealed_scan(root):
        replacement = manifest.with_suffix(".replacement")
        payload["segments"][0]["sha256"] = "0" * 64
        replacement.write_text(json.dumps(payload))
        replacement.replace(manifest)
        monkeypatch.setattr(reader, "historical_tool_output_index_paths", original)
        raise paths.ToolOutputIndexLookupTimeout

    monkeypatch.setattr(reader, "historical_tool_output_index_paths", rotate_after_sealed_scan)
    request = reader.ReadToolOutputArtifactRequest(tmp_path, "run:call")
    first = reader.prepare_tool_output_artifact_read(request)
    assert first.record is None and first.index_state == "lookup_incomplete"
    resumed = reader.prepare_tool_output_artifact_read(request)
    assert resumed.record is None and resumed.index_state == "lookup_incomplete"
    assert "摘要" in resumed.read_error


def test_replaced_primary_is_checked_after_history_discovery(tmp_path, monkeypatch):
    primary = paths.tool_output_root(tmp_path) / "index.jsonl"
    primary.parent.mkdir(parents=True)
    primary.touch()
    original = reader.historical_tool_output_index_paths

    def replace_primary(root):
        replacement = primary.with_suffix(".replacement")
        replacement.write_text('{"run_id":"run","scoped_call_id":"run:call","source_input":"new-primary"}\n')
        replacement.replace(primary)
        monkeypatch.setattr(reader, "historical_tool_output_index_paths", original)
        return original(root)

    monkeypatch.setattr(reader, "historical_tool_output_index_paths", replace_primary)
    request = reader.ReadToolOutputArtifactRequest(tmp_path, "run:call")
    first = reader.prepare_tool_output_artifact_read(request)
    assert first.record is None and first.index_state == "lookup_incomplete"
    second = reader.prepare_tool_output_artifact_read(request)
    assert second.record["source_input"] == "new-primary"


def test_direct_source_timeout_schedules_verified_page_build(tmp_path, monkeypatch):
    index = paths.tool_output_root(tmp_path / "runs" / "group" / "attempt" / "work") / "index.jsonl"
    index.parent.mkdir(parents=True)
    row = json.dumps({"run_id": "run", "scoped_call_id": "run:other", "text": "a" * 1024}) + "\n"
    index.write_text(row * 300)
    scheduled = []
    original = reader.iter_decoded_tool_index_objects

    def deadline_during_direct_parse(*args, **kwargs):
        if args and isinstance(args[0], reader._OpenArtifactIndex):
            raise paths.ToolOutputIndexLookupTimeout
        return original(*args, **kwargs)

    monkeypatch.setattr(reader, "iter_decoded_tool_index_objects", deadline_during_direct_parse)
    monkeypatch.setattr(reader._ARTIFACT_PAGES, "schedule", lambda source, stat: scheduled.append((source.path, stat.st_ino)))
    result = reader.prepare_tool_output_artifact_read(reader.ReadToolOutputArtifactRequest(tmp_path, "run:absent"))
    assert result.index_state == "lookup_incomplete" and result.retry_after_ms is not None
    assert scheduled == [(index, index.stat().st_ino)]


@pytest.mark.parametrize("call_id", ("part/call.blob", r"part\call.blob"))
def test_sealed_scoped_pathlike_literal_resumes_history_under_same_budget(tmp_path, monkeypatch, call_id):
    output = paths.tool_output_root(tmp_path)
    output.mkdir(parents=True)
    artifact_ref = f"run:{call_id}"
    leaf = "index.sealed-20260101-20260101-000001.jsonl"
    body = json.dumps({"run_id": "run", "scoped_call_id": artifact_ref}).encode() + b"\n"
    (output / leaf).write_bytes(body)
    (output / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME).write_text(json.dumps({
        "version": 1, "segments": [{"name": leaf, "sha256": hashlib.sha256(body).hexdigest()}],
    }))
    group = tmp_path / "runs" / "history"
    for seq in range(32):
        paths.tool_output_root(group / f"{seq:06d}" / "work").mkdir(parents=True)
    original = reader._index_records
    opened = []

    def observe(path, *args, **kwargs):
        opened.append(path.name)
        return original(path, *args, **kwargs)

    checks = 0

    def slice_history():
        nonlocal checks
        checks += 1
        if checks == 16:
            raise paths.ToolOutputIndexLookupTimeout

    monkeypatch.setattr(reader, "_index_records", observe)
    monkeypatch.setattr(paths, "check_tool_output_index_deadline", slice_history)
    request = reader.ReadToolOutputArtifactRequest(tmp_path, artifact_ref)
    first = reader.read_tool_output_artifact(request)
    assert first["index_state"] == "lookup_incomplete"
    assert leaf in opened
    for _ in range(8):
        checks = 0
        result = reader.read_tool_output_artifact(request)
        if result["error_code"] == "artifact_not_externalized":
            break
    assert result["error_code"] == "artifact_not_externalized"
    assert opened.count(leaf) == 1


def test_first_historical_index_publish_after_initial_scan_is_detected(tmp_path, monkeypatch):
    group = tmp_path / "runs" / "history"
    attempt = group / "000001"
    attempt.mkdir(parents=True)
    output = paths.tool_output_root(attempt / "work")
    index = output / "index.jsonl"
    before = group.stat().st_mtime_ns
    original = reader._ArtifactSourceScan.validate

    def publish_after_initial_scan(scan, root, trusted_root):
        assert index in scan.observations
        assert scan.observations[index] == (None, None)
        output.mkdir(parents=True)
        index.write_text('{"run_id":"run","scoped_call_id":"run:call","source_input":"first-publication"}\n')
        assert group.stat().st_mtime_ns == before
        return original(scan, root, trusted_root)

    monkeypatch.setattr(reader._ArtifactSourceScan, "validate", publish_after_initial_scan)
    request = reader.ReadToolOutputArtifactRequest(tmp_path, "run:call")
    result = reader.prepare_tool_output_artifact_read(request)
    assert result.record["source_input"] == "first-publication"
